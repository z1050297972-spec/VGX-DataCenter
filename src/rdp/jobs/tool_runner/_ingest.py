"""零内容校验的工具产物同根入库（worker 领域层，ADR 0008 / ADR 0012 / ADR 0013）。

完全信任工具退出码 0：不跑视频解码或 Parquet 全量质检；仅检查目标路径与数据集名不冲突、
在同一可写存储根上 O(1) 原子改名（复用 NFSv3 兼容回退），然后复用 M1 导航写入流水线
创建按任务/按格式入口与 `来源.json` 血缘记录。
"""

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from rdp.infra.actors import ActorRef
from rdp.infra.config import StorageRootConfig
from rdp.infra.diagnostics import ConflictError, InputError
from rdp.infra.fs_readonly import read_bytes_limited
from rdp.jobs._dataset_profile import ProfileOptions, extract_dataset_profile
from rdp.jobs._download_receipt import (
    DownloadReceipt,
    build_download_lineage,
    format_receipt_source_note,
    read_download_receipt,
)
from rdp.jobs._staged_ingest import metadata_fields, rename_noreplace
from rdp.jobs.datasets._readonly import refresh_directory_cache
from rdp.jobs.datasets.catalog import FORMAT_DIRECTORIES
from rdp.jobs.datasets.types import JsonObject
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite import _ingest_creation as shared
from rdp.jobs.navwrite._create_read import Target
from rdp.jobs.navwrite.create_models import (
    INFORMATION_FIELD_NAMES,
    DatasetInformation,
    DatasetPreviewParameters,
    FirstLink,
    FormatEntrySelection,
    validate_entry_name,
)
from rdp.jobs.navwrite.models import NavPreview
from rdp.jobs.navwrite.pipeline import (
    NavWriteDependencies,
    reindex_after_write,
    submit_sizing_jobs,
    write_plan_locked,
)
from rdp.jobs.navwrite.provenance import ActorStamp, LineageRecord
from rdp.jobs.tool_runner._runtime import utc_iso
from rdp.jobs.tool_runner.parameters import validate_relative_target_dir
from rdp.jobs.tool_runner.state import StagedItem, ToolRunState

# 读取可选 meta/info.json 的字节上限（4 MiB），读取失败不阻断入库（ADR 0013）。
_MAX_INFO_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class IngestOutcome:
    """单项工具产物入库后的结果记录。

    Attributes:
        item: 更新后的 StagedItem（ingested / conflict / failed）。
        dataset_id: 成功入库时的永久数据集编号，否则为 None。
    """

    item: StagedItem
    dataset_id: str | None


@dataclass(frozen=True)
class IngestTarget:
    """单项工具产物入库所需的显式参数包。

    Attributes:
        state: 对应工具运行状态。
        item: 待入库的暂存条目。
        dataset_name: 最终入库数据集名称。
        target_dir: 正式目录相对路径（位于可写存储根下）。
        actor: 入库操作人身份快照。
        data_origin: 继承自源数据集的数据来源标签。
    """

    state: ToolRunState
    item: StagedItem
    dataset_name: str
    target_dir: str
    actor: ActorRef
    data_origin: str


@dataclass(frozen=True)
class _NavBuildInput:
    """构造导航创建计划所需的紧凑上下文。

    Attributes:
        state: 工具运行状态快照。
        final_path: 移入正式区后的绝对路径。
        dataset_name: 目标数据集名。
        metadata: 可选 meta/info.json 内容。
        data_origin: 数据来源标签。
        now_iso: 当前 UTC ISO 秒级时刻文本。
    """

    state: ToolRunState
    source_path: Path
    final_path: Path
    dataset_name: str
    metadata: JsonObject
    receipt: DownloadReceipt | None
    data_origin: str
    now_iso: str


def ingest_single_staged_item(
    context: ExecutionContext,
    deps: NavWriteDependencies,
    target: IngestTarget,
) -> IngestOutcome:
    """将暂存区中的一项产物 O(1) 改名移入正式目录并写入导航层入口与血缘。"""
    state, item = target.state, target.item
    if state.output_root is None:
        return IngestOutcome(
            item.model_copy(
                update={"status": "failed", "error": "该无输出模式未使用可写存储根，无法入库"}
            ),
            None,
        )
    root = _find_root(deps, state.output_root)
    source_path = _source_path(state, item.relative_name)
    if source_path.is_symlink() or not source_path.is_dir():
        return IngestOutcome(
            item.model_copy(update={"status": "failed", "error": f"暂存目录不存在：{source_path}"}),
            None,
        )
    safe_name = validate_entry_name(target.dataset_name)
    target_parts = validate_relative_target_dir(target.target_dir)
    final_path = root.path.joinpath(*target_parts, safe_name)
    if os.path.lexists(deps.rescan.nav_root / "按任务" / safe_name):
        return IngestOutcome(
            item.model_copy(
                update={"status": "conflict", "error": f"导航层已存在同名数据集：{safe_name}"}
            ),
            None,
        )
    if os.path.lexists(final_path):
        return IngestOutcome(
            item.model_copy(
                update={"status": "conflict", "error": f"目标路径已存在：{final_path}"}
            ),
            None,
        )
    metadata = _read_optional_meta_info(source_path)
    receipt = read_download_receipt(source_path)
    now = context.clock.now()
    build = _build_nav_creation(
        deps,
        context,
        _NavBuildInput(
            state=state,
            source_path=source_path,
            final_path=final_path,
            dataset_name=safe_name,
            metadata=metadata,
            receipt=receipt,
            data_origin=target.data_origin,
            now_iso=utc_iso(now),
        ),
    )
    final_path.parent.mkdir(parents=True, exist_ok=True)
    rename_noreplace(source_path, final_path)
    try:
        preview = NavPreview(
            preview_job_id=context.job_id,
            created_at=now,
            parameters=build.parameters,
            plan=build.plan,
            report=build.report,
        )
        locked = write_plan_locked(context, deps, preview, target.actor)
    except BaseException:
        # 导航层未提交时尽最大努力把目录退回暂存区，防止正式区留孤儿目录。
        if os.path.lexists(final_path) and not os.path.lexists(source_path):
            source_path.parent.mkdir(parents=True, exist_ok=True)
            rename_noreplace(final_path, source_path)
        raise
    dataset_ids = locked.preview.plan.dataset_ids
    reindex_after_write(context, deps.rescan, dataset_ids)
    submit_sizing_jobs(deps.service, dataset_ids, now=context.clock.now())
    dataset_id = dataset_ids[0]
    return IngestOutcome(
        item.model_copy(
            update={
                "status": "ingested",
                "suggested_name": safe_name,
                "dataset_id": dataset_id,
                "entry_path": f"按任务/{safe_name}",
                "target_path": str(final_path),
                "error": None,
            }
        ),
        dataset_id,
    )


def _find_root(deps: NavWriteDependencies, root_name: str) -> StorageRootConfig:
    """从 worker 依赖中实时查找输出可写根配置，并拒绝在纯模型权重根上入库数据集。"""
    from rdp.storage_access.models import StorageUsageKind
    from rdp.storage_access.provider import StorageRootProvider

    provider = StorageRootProvider(deps.rescan.engine, fallback_roots=deps.rescan.resolved_roots())
    matched = next((item for item in provider.to_config_roots() if item.name == root_name), None)
    if matched is None or not matched.writable:
        raise ConflictError(())
    dyn_root = provider.get(root_name)
    if dyn_root is not None and dyn_root.usage_kind is StorageUsageKind.MODEL_WEIGHTS:
        raise InputError(())
    return matched


def _source_path(state: ToolRunState, relative_name: str) -> Path:
    """定位暂存输出中某一项的实际源目录。"""
    out_dir = Path(state.staging_dir) / "out"
    refresh_directory_cache(out_dir)
    return out_dir if relative_name == "." else out_dir / relative_name


def _reject_json_constant(token: str) -> object:
    """拒绝可选 meta/info.json 中的 NaN / Infinity 非标浮点常量。"""
    raise ValueError(f"非法 JSON 常量：{token}")


def _read_optional_meta_info(directory: Path) -> JsonObject:
    """尽最大努力读取 meta/info.json 提取版本与摘要字段；缺失、软链或格式不符不阻断入库。"""
    meta_dir = directory / "meta"
    info_path = meta_dir / "info.json"
    if meta_dir.is_symlink() or info_path.is_symlink():
        return {}
    refresh_directory_cache(meta_dir)
    try:
        if info_path.is_symlink() or not info_path.is_file():
            return {}
        raw = read_bytes_limited(info_path, max_bytes=_MAX_INFO_BYTES)
        loaded = cast(
            object,
            json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_json_constant),
        )
        return cast(JsonObject, loaded) if isinstance(loaded, dict) else {}
    except (OSError, UnicodeDecodeError, ValueError):
        return {}


def _resolve_versions(
    metadata: JsonObject,
    has_versions: bool,
    fallback_version: str | None,
) -> tuple[str, str | None]:
    """优先取顶层 meta/info.json 版本，缺失时回退清单/参数声明版本，再回退 3.0。"""
    raw_version = metadata.get("codebase_version")
    if isinstance(raw_version, str) and raw_version:
        codebase_version = raw_version
    elif fallback_version:
        cleaned = fallback_version.removeprefix("v")
        codebase_version = f"v{cleaned}"
    else:
        codebase_version = "unknown"
    if not has_versions:
        return codebase_version, None
    candidate = codebase_version.removeprefix("v") if codebase_version != "unknown" else "3.0"
    try:
        format_version = validate_entry_name(candidate)
    except ValueError:
        format_version = "3.0"
    return codebase_version, format_version


def _build_nav_creation(
    deps: NavWriteDependencies,
    context: ExecutionContext,
    spec: _NavBuildInput,
) -> shared.PreviewBuild:
    """构造复用 M1 导航写入流水线的创建计划与 `来源.json` 血缘（支持下载回执自动识别）。"""
    state, final_path, dataset_name = spec.state, spec.final_path, spec.dataset_name
    metadata, receipt, now_iso = spec.metadata, spec.receipt, spec.now_iso
    data_origin = (
        "开源下载" if receipt is not None and spec.data_origin == "未知" else spec.data_origin
    )
    format_key = state.output_format
    format_def = next(item for item in FORMAT_DIRECTORIES if item.format == format_key)
    fallback_version = (
        receipt.lerobot_version
        if receipt is not None and receipt.lerobot_version is not None
        else state.output_version
    )
    codebase_version, format_version = _resolve_versions(
        metadata, format_def.has_versions, fallback_version
    )
    profile = extract_dataset_profile(
        (spec.source_path,),
        dataset_name=dataset_name,
        now_iso=now_iso,
        options=ProfileOptions(
            display_paths=(str(final_path),),
            detected_format_kind=format_key,
            detected_version=codebase_version,
            receipt_override=receipt,
            checkpoint=context.reporter.check_cancelled,
        ),
    )
    fields: dict[str, str] = (
        metadata_fields(metadata, receipt.total_bytes if receipt is not None else 0)
        if metadata
        else dict.fromkeys(INFORMATION_FIELD_NAMES, "")
    )
    for fname, fval in profile.fields.items():
        if fname != "数据大小" and fval:
            fields[fname] = fval
    fields["数据集标识"] = profile.fields.get("数据集标识") or dataset_name
    fields["地址"] = profile.fields.get("地址") or str(final_path)
    tool_trace: dict[str, str | None] = {
        "name": state.tool.tool_id,
        "version": state.tool.version,
        "commit": state.tool.git_commit,
        "executable_sha256": state.tool.executable_sha256,
    }
    if receipt is not None:
        fields["信息来源与核验日期"] = format_receipt_source_note(receipt, now_iso=now_iso)
        if not fields["数据大小"] and receipt.total_bytes > 0:
            fields["数据大小"] = f"{receipt.total_bytes} bytes"
        lineage = build_download_lineage(
            receipt,
            codebase_version=codebase_version,
            now_iso=now_iso,
            job_id=state.job_id,
            command_line=state.command_line,
            tool_trace=tool_trace,
        )
        link_name = "下载数据"
        # 非 LeRobot 下载仓（无 meta/info.json 且回执无 LeRobot 版本）只入按任务视图，不误归类到 lerobot/3.0。
        has_confirmed_lerobot = bool(metadata) or receipt.lerobot_version is not None
        format_entries = (
            (FormatEntrySelection(format=format_key, version=format_version),)
            if format_key != "lerobot" or has_confirmed_lerobot
            else ()
        )
    else:
        fields["信息来源与核验日期"] = (
            f"工具 {state.tool.name} ({state.tool.version}) 转换入库，{now_iso[:10]}"
        )
        inputs: tuple[dict[str, str], ...] = ()
        if state.input_dataset_id is not None:
            entry: dict[str, str] = {"dataset_id": state.input_dataset_id}
            if state.input_source_id is not None:
                entry["source_id"] = state.input_source_id
            inputs = (entry,)
        lineage_params: dict[str, str | int | float | bool | None] = {
            "tool_run_job_id": state.job_id,
            "ingest_job_id": context.job_id,
            "command": state.command_line,
            "input_path": state.input_path,
        }
        if state.mode_id is not None:
            lineage_params["mode"] = state.mode_id
        lineage = LineageRecord(
            record_id=1,
            kind="转换",
            status="完整",
            note=f"由独立工具 {state.tool.name} 生成，平台按退出码 0 零内容校验入库（ADR 0013）",
            inputs=inputs,
            outputs=({"codebase_version": codebase_version},),
            tool=tool_trace,
            config=None,
            robot_profile=None,
            parameters=lineage_params,
            job_id=state.job_id,
            started_at=state.updated_at,
            finished_at=now_iso,
            ingest_check={
                "checked_at": now_iso,
                "result": "信任工具退出码 0，未执行平台二次内容校验",
            },
            recorded_by=ActorStamp(kind="worker", account_id=None, account_name=None, at=now_iso),
        )
        link_name = "转换产物"
        format_entries = (FormatEntrySelection(format=format_key, version=format_version),)
    structured_info = (
        DatasetInformation(
            robot_model=profile.robot_model,
            scene=profile.scene,
            tasks=profile.tasks,
            fps=profile.fps,
        )
        if (profile.robot_model or profile.scene or profile.tasks or profile.fps is not None)
        else None
    )
    creation = DatasetPreviewParameters(
        dataset_name=dataset_name,
        data_origin=data_origin,
        link=FirstLink(name=link_name, target_path=str(final_path)),
        information=structured_info,
        format_entries=format_entries,
    )
    return shared.build_creation(
        deps,
        creation,
        shared.CreationFacts(
            target=Target(
                str(final_path),
                "directory",
                format_key if format_entries else None,
                format_version if format_entries else None,
                "meta_info" if metadata else "selected_format",
            ),
            fields=fields,
            lineage=lineage,
            codebase_version=codebase_version,
            check_detail="信任工具退出码 0、输出非空且目标不冲突（ADR 0013）",
            source_output=True,
            subtask_notes=profile.subtask_notes,
        ),
        context.reporter.check_cancelled,
    )


def map_ingest_error(item: StagedItem, error: Exception) -> StagedItem:
    """将入库阶段捕获的冲突或输入错误映射回条目状态，不影响同批其他条目。"""
    if isinstance(error, (ConflictError, InputError)):
        detail = error.diagnostics[0].actual if error.diagnostics else str(error)
        status = "conflict" if isinstance(error, ConflictError) else "failed"
        return item.model_copy(update={"status": status, "error": detail})
    return item.model_copy(update={"status": "failed", "error": str(error)})

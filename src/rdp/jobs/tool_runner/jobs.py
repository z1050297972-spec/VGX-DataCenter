"""极简外部工具作业定义与执行器（领域层，ADR 0013）。

统一登记五个通用作业类型：tool_preflight、tool_run、tool_run_gpu、tool_ingest、tool_cleanup。
新增或修改任何独立工具均无需改动本模块或重启服务；所有工具均通过普通受控子进程执行，
实时流式输出 stdout/stderr 到作业日志。
"""

import shlex
import shutil
import tempfile
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from rdp.accounts.types import Role
from rdp.infra.actors import ActorRef
from rdp.infra.config import StorageRootConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import (
    ConflictError,
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
)
from rdp.infra.hf_token import read_hf_token
from rdp.jobs._download_receipt import derive_repo_dataset_name, read_download_receipt
from rdp.jobs.errors import JobInputError
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.processes import ToolCommand
from rdp.jobs.records import find_job
from rdp.jobs.registry import JobDefinition
from rdp.jobs.tool_runner._in_place_refresh import refresh_in_place_dataset_signature
from rdp.jobs.tool_runner._ingest import IngestTarget, ingest_single_staged_item, map_ingest_error
from rdp.jobs.tool_runner._runtime import (
    ResolvedInput,
    cleanup_run_dirs,
    collect_tool_trace,
    prepare_run_dirs,
    prepare_scratch_only_run_dirs,
    remove_if_empty,
    require_writable_root,
    resolve_input_source,
    scan_staged_items,
    utc_iso,
)
from rdp.jobs.tool_runner.manifest import (
    DiscoveredTool,
    IngestMode,
    ParamValue,
    ResolvedToolMode,
    ToolContext,
    build_command_argv,
    find_tool,
    normalize_params,
    resolve_output_version,
    resolve_tool_mode,
)
from rdp.jobs.tool_runner.parameters import (
    TOOL_CLEANUP_NAME,
    TOOL_CLEANUP_TYPE,
    TOOL_INGEST_NAME,
    TOOL_INGEST_TYPE,
    TOOL_PREFLIGHT_NAME,
    TOOL_PREFLIGHT_TYPE,
    TOOL_RUN_GPU_NAME,
    TOOL_RUN_GPU_TYPE,
    TOOL_RUN_NAME,
    TOOL_RUN_TYPE,
    ToolCleanupParameters,
    ToolIngestItem,
    ToolIngestParameters,
    ToolPreflightParameters,
    ToolRunParameters,
)
from rdp.jobs.tool_runner.state import StagedItem, ToolRunState, read_run_state, write_run_state
from rdp.jobs.types import JobProgress, RecoveryMode


@dataclass(frozen=True)
class ToolRunnerDependencies:
    """工具执行作业的 worker 依赖，仅由 worker 入口装配，Web 侧传 None。

    Attributes:
        nav_write: 导航写入与存储扫描依赖，提供引擎、导航根、存储根、作业提交与状态路径。
    """

    nav_write: NavWriteDependencies


def build_tool_definitions(
    dependencies: ToolRunnerDependencies | None,
) -> tuple[JobDefinition, ...]:
    """构造五个通用工具作业定义，供 production_registry 一次性登记。

    Args:
        dependencies: worker 侧装配的 ToolRunnerDependencies；Web 侧传 None（仅用于参数校验）。

    Returns:
        包含 tool_preflight、tool_run、tool_run_gpu、tool_ingest、tool_cleanup 的五元组。

    Raises:
        无。

    Side Effects:
        无（只构造静态定义对象，不扫描工具目录或访问磁盘）。

    Time Semantics:
        启动时调用一次。
    """
    return (
        JobDefinition(
            TOOL_PREFLIGHT_TYPE,
            TOOL_PREFLIGHT_NAME,
            ToolPreflightParameters,
            RecoveryMode.INTERRUPT,
            partial(_execute_preflight, dependencies),
            submission_role=Role.MEMBER,
        ),
        JobDefinition(
            TOOL_RUN_TYPE,
            TOOL_RUN_NAME,
            ToolRunParameters,
            RecoveryMode.INTERRUPT,
            partial(_execute_run, dependencies),
            submission_role=Role.MEMBER,
        ),
        JobDefinition(
            TOOL_RUN_GPU_TYPE,
            TOOL_RUN_GPU_NAME,
            ToolRunParameters,
            RecoveryMode.INTERRUPT,
            partial(_execute_run, dependencies),
            requires_gpu=True,
            submission_role=Role.MEMBER,
        ),
        JobDefinition(
            TOOL_INGEST_TYPE,
            TOOL_INGEST_NAME,
            ToolIngestParameters,
            RecoveryMode.INTERRUPT,
            partial(_execute_ingest, dependencies),
            writes_navigation=True,
            submission_role=Role.MEMBER,
        ),
        JobDefinition(
            TOOL_CLEANUP_TYPE,
            TOOL_CLEANUP_NAME,
            ToolCleanupParameters,
            RecoveryMode.INTERRUPT,
            partial(_execute_cleanup, dependencies),
            submission_role=Role.MEMBER,
        ),
    )


def _execute_preflight(
    dependencies: ToolRunnerDependencies | None, context: ExecutionContext
) -> None:
    """只读执行工具自带预检命令并流式记录 stdout/stderr，不写正式区或导航层。"""
    if dependencies is None or not isinstance(context.parameters, ToolPreflightParameters):
        raise DefectError()
    rescan = dependencies.nav_write.rescan
    params = context.parameters
    tool = find_tool(rescan.nav_root, params.tool_id)
    if tool.manifest is None or tool.tool_dir is None:
        raise DefectError()
    resolved_mode = resolve_tool_mode(tool.manifest, params.mode)
    normalized = normalize_params(tool.manifest, params.params, mode_id=resolved_mode.mode_id)
    submitter_scopes = _resolve_submitter_root_scopes(rescan.engine, context.job_id)
    resolved = _resolve_mode_input(
        rescan,
        tool=tool,
        resolved_mode=resolved_mode,
        params=params,
        normalized_params=normalized,
        checkpoint=context.reporter.check_cancelled,
        submitter_scopes=submitter_scopes,
        require_writable_input=False,
    )
    trace = collect_tool_trace(tool)
    context.log.write_line(
        f"工具溯源 tool={trace.tool_id} version={trace.version} "
        f"git_commit={trace.git_commit or 'none'} sha256={trace.executable_sha256 or 'unknown'}",
        now=context.clock.now(),
    )
    scratch_base = dependencies.nav_write.paths.tool_scratch
    try:
        scratch_base.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise ExternalError(
            (
                Diagnostic(
                    level=DiagnosticLevel.ERROR,
                    category=DiagnosticCategory.EXTERNAL,
                    stage="工具预检",
                    source="平台",
                    objects=(DiagnosticObject(key="path", value=str(scratch_base)),),
                    rule="TOOL_PREFLIGHT_SCRATCH",
                    actual=f"创建工具预检本机临时根目录失败：{error}",
                    expected="平台状态目录下 tool-scratch 可创建并写入",
                    consequence="本次只读预检未执行",
                    next_step="检查状态目录权限与剩余磁盘空间后重试",
                ),
            )
        ) from error
    with tempfile.TemporaryDirectory(
        prefix=f"rdp-preflight-{context.job_id}-",
        dir=scratch_base,
    ) as temp_root:
        temp_path = Path(temp_root)
        argv = build_command_argv(
            ToolContext(
                tool,
                resolved.input_path,
                temp_path / "out",
                temp_path / "scratch",
                normalized,
                mode_id=resolved_mode.mode_id,
            ),
            mode="preflight",
        )
        _log_command(context, argv)
        context.reporter.report(
            JobProgress(
                stage_index=1,
                stage_count=1,
                stage_name="执行只读预检",
                done=0,
                total=1,
                unit="命令",
                total_items=0,
                failed_items=0,
                warning_count=0,
            )
        )
        timeout = (
            resolved_mode.preflight.timeout_s
            if resolved_mode.preflight and resolved_mode.preflight.timeout_s
            else resolved_mode.timeout_s
        )
        context.run_process(
            ToolCommand(
                tool_name=tool.manifest.id,
                argv=argv,
                cwd=tool.tool_dir,
                timeout_s=float(timeout),
                env_overrides=_subprocess_env(
                    tool,
                    temp_path / "out",
                    temp_path / "scratch",
                    state_root=dependencies.nav_write.paths.root,
                ),
            )
        )
    context.reporter.report(
        JobProgress(
            stage_index=1,
            stage_count=1,
            stage_name="执行只读预检",
            done=1,
            total=1,
            unit="命令",
            total_items=1,
            failed_items=0,
            warning_count=0,
        )
    )


def _execute_run(dependencies: ToolRunnerDependencies | None, context: ExecutionContext) -> None:
    """以受控子进程运行工具，流式写日志，退出码 0 时按登记方式整包入库或保留暂存。"""
    if dependencies is None or not isinstance(context.parameters, ToolRunParameters):
        raise DefectError()
    nav_write = dependencies.nav_write
    rescan = nav_write.rescan
    params = context.parameters
    tool = find_tool(rescan.nav_root, params.tool_id)
    if tool.manifest is None or tool.tool_dir is None:
        raise DefectError()
    resolved_mode = resolve_tool_mode(tool.manifest, params.mode)
    normalized = normalize_params(tool.manifest, params.params, mode_id=resolved_mode.mode_id)
    submitter_scopes = _resolve_submitter_root_scopes(rescan.engine, context.job_id)
    resolved = _resolve_mode_input(
        rescan,
        tool=tool,
        resolved_mode=resolved_mode,
        params=params,
        normalized_params=normalized,
        checkpoint=context.reporter.check_cancelled,
        submitter_scopes=submitter_scopes,
        require_writable_input=resolved_mode.modifies_input or params.modifies_input,
    )
    ingest_mode = _effective_ingest_mode(params)
    is_model_download = (
        tool.manifest.id == "rdp-dl"
        and normalized.get("repo_type") == "model"
        and ingest_mode == "none"
    )
    needs_output_root = resolved_mode.uses_output_dir or ingest_mode == "new_dataset"
    run_dir_id, previous_items = _resolve_resume_dir(nav_write, params, context.job_id)
    if params.output_root is not None:
        root: StorageRootConfig | None = require_writable_root(
            rescan,
            params.output_root,
            context.reporter.check_cancelled,
            require_dataset_usage=not is_model_download,
        )
        staging_dir, output_dir, scratch_dir = prepare_run_dirs(root, nav_write.paths, run_dir_id)
    elif not needs_output_root:
        root = None
        staging_dir, output_dir, scratch_dir = prepare_scratch_only_run_dirs(
            nav_write.paths, run_dir_id
        )
    else:
        raise JobInputError(
            invalid_field(
                "output_root", "需要输出目录或入库的工具模式必须指定可写存储根"
            ).diagnostics
        )
    phase = "resume" if params.resume_from_job_id is not None else "run"
    argv = build_command_argv(
        ToolContext(
            tool,
            resolved.input_path,
            output_dir,
            scratch_dir,
            normalized,
            mode_id=resolved_mode.mode_id,
        ),
        mode=phase,
    )
    state = ToolRunState(
        job_id=context.job_id,
        run_dir_id=run_dir_id,
        tool=collect_tool_trace(tool),
        mode_id=resolved_mode.mode_id,
        mode_label=resolved_mode.label,
        argv=argv,
        command_line=shlex.join(argv),
        input_dataset_id=resolved.dataset_id,
        input_source_id=resolved.source_id,
        input_path=None if resolved.input_path is None else str(resolved.input_path),
        output_root=None if root is None else root.name,
        target_dir=params.target_dir,
        output_format=resolved_mode.output_format,
        output_version=resolve_output_version(resolved_mode, normalized),
        output_layout=tool.manifest.output_layout,
        ingest_mode=ingest_mode,
        staging_dir=str(staging_dir),
        scratch_dir=str(scratch_dir),
        staging_cleaned=False,
        items=previous_items,
        updated_at=utc_iso(context.clock.now()),
    )
    write_run_state(nav_write.paths, state)
    _log_run_start(context, state.tool, argv, output_dir)
    cmd_spec = (
        resolved_mode.resume if phase == "resume" and resolved_mode.resume else resolved_mode.run
    )
    timeout = cmd_spec.timeout_s or resolved_mode.timeout_s
    default_single = params.dataset_name or (
        f"{resolved.default_name}_{tool.manifest.id}"
        if resolved_mode.requires_input
        else resolved.default_name
    )
    active_exception: BaseException | None = None
    try:
        context.run_process(
            ToolCommand(
                tool_name=tool.manifest.id,
                argv=argv,
                cwd=tool.tool_dir,
                timeout_s=float(timeout),
                env_overrides=_subprocess_env(
                    tool,
                    output_dir,
                    scratch_dir,
                    state_root=nav_write.paths.root,
                ),
            )
        )
    except BaseException as error:
        active_exception = error
        raise
    finally:
        if is_model_download and not scratch_dir.is_symlink() and scratch_dir.exists():
            shutil.rmtree(scratch_dir, ignore_errors=True)
        try:
            # 无论成功、失败或取消，都扫描暂存中的整包输出与一级子目录概览，方便续跑或手动登记。
            discovered = scan_staged_items(
                output_dir,
                layout=tool.manifest.output_layout,
                default_single_name=default_single,
                previous_items=state.items,
            )
            state = state.model_copy(
                update={"items": discovered, "updated_at": utc_iso(context.clock.now())}
            )
            write_run_state(nav_write.paths, state)
        except (OSError, ExternalError) as state_error:
            if active_exception is None:
                raise
            active_exception.add_note(f"收尾写工具运行状态失败：{state_error}")
    _finalize_run_output(
        nav_write,
        root,
        context,
        state,
        resolved_mode,
        modifies_input=resolved_mode.modifies_input or params.modifies_input,
    )


def _execute_ingest(dependencies: ToolRunnerDependencies | None, context: ExecutionContext) -> None:
    """将工具暂存产物 O(1) 改名移入正式目录并建导航层入口与血缘。"""
    if dependencies is None or not isinstance(context.parameters, ToolIngestParameters):
        raise DefectError()
    nav_write = dependencies.nav_write
    params = context.parameters
    state = read_run_state(nav_write.paths, params.run_job_id)
    if state is None:
        raise DefectError()
    selected = _select_ingest_targets(state, params.items)
    upfront_total = max(1, len(selected))
    context.reporter.report(
        JobProgress(
            stage_index=1,
            stage_count=1,
            stage_name="准备分派逐项入库" if len(selected) > 1 else "准备产物入库",
            done=0,
            total=upfront_total,
            unit="产物",
            total_items=0,
            failed_items=0,
            warning_count=0,
        )
    )
    if state.output_root is None:
        raise JobInputError(
            invalid_field("run_job_id", "该无输出模式未使用可写存储根，没有可入库产物").diagnostics
        )
    root = require_writable_root(
        nav_write.rescan,
        state.output_root,
        context.reporter.check_cancelled,
        require_dataset_usage=True,
    )
    if not selected:
        context.reporter.report(
            JobProgress(
                stage_index=1,
                stage_count=1,
                stage_name="无待入库产物",
                done=1,
                total=1,
                unit="产物",
                total_items=0,
                failed_items=0,
                warning_count=0,
            )
        )
        return
    if len(selected) > 1:
        # 多产物时为每个条目提交独立的单条入库作业，确保每条变更记录与导航回滚互相隔离。
        for item, custom_name in selected:
            context.reporter.check_cancelled()
            nav_write.service.submit_system(
                TOOL_INGEST_TYPE,
                {
                    "run_job_id": state.job_id,
                    "items": [{"relative_name": item.relative_name, "dataset_name": custom_name}],
                    "target_dir": params.target_dir,
                },
                now=context.clock.now(),
            )
        context.reporter.report(
            JobProgress(
                stage_index=1,
                stage_count=1,
                stage_name="分派逐项入库",
                done=len(selected),
                total=len(selected),
                unit="产物",
                total_items=len(selected),
                failed_items=0,
                warning_count=0,
            )
        )
        return
    item, custom_name = selected[0]
    actor, data_origin = _load_ingest_context(
        nav_write, context.job_id, state, checkpoint=context.reporter.check_cancelled
    )
    target_dir = params.target_dir or state.target_dir
    try:
        outcome = ingest_single_staged_item(
            context,
            nav_write,
            IngestTarget(
                state=state,
                item=item,
                dataset_name=custom_name or item.suggested_name,
                target_dir=target_dir,
                actor=actor,
                data_origin=data_origin,
            ),
        )
        updated_item = outcome.item
    except Exception as error:
        updated_item = map_ingest_error(item, error)
        _update_state_item(nav_write, state, updated_item, context)
        raise
    new_state = _update_state_item(nav_write, state, updated_item, context)
    if updated_item.status == "ingested":
        _maybe_auto_cleanup(nav_write, root, new_state, context)
    else:
        context.reporter.diagnostic(
            Diagnostic(
                level=DiagnosticLevel.WARNING,
                category=DiagnosticCategory.CONFLICT,
                stage="工具产物入库",
                source="平台",
                objects=(DiagnosticObject(key="item", value=updated_item.relative_name),),
                rule="TOOL_INGEST_CONFLICT",
                actual=updated_item.error or "目标名称或路径冲突",
                expected="不覆盖已有数据集或目录",
                consequence="该产物保留在暂存区，未入库",
                next_step="在工具运行作业详情页修改名称后重新点入库",
            )
        )
    context.reporter.report(
        JobProgress(
            stage_index=1,
            stage_count=1,
            stage_name="产物入库",
            done=1,
            total=1,
            unit="产物",
            total_items=1,
            failed_items=0,
            warning_count=0 if updated_item.status == "ingested" else 1,
        )
    )


def _execute_cleanup(
    dependencies: ToolRunnerDependencies | None, context: ExecutionContext
) -> None:
    """手动清理指定工具运行留下的暂存目录和本机临时目录。"""
    if dependencies is None or not isinstance(context.parameters, ToolCleanupParameters):
        raise DefectError()
    context.reporter.report(
        JobProgress(
            stage_index=1,
            stage_count=1,
            stage_name="准备清理暂存",
            done=0,
            total=1,
            unit="目录",
            total_items=0,
            failed_items=0,
            warning_count=0,
        )
    )
    nav_write = dependencies.nav_write
    state = read_run_state(nav_write.paths, context.parameters.run_job_id)
    if state is None:
        context.reporter.report(
            JobProgress(
                stage_index=1,
                stage_count=1,
                stage_name="暂存状态已不存在",
                done=1,
                total=1,
                unit="目录",
                total_items=0,
                failed_items=0,
                warning_count=0,
            )
        )
        return
    root: StorageRootConfig | None = (
        require_writable_root(nav_write.rescan, state.output_root, context.reporter.check_cancelled)
        if state.output_root is not None
        else None
    )
    cleanup_run_dirs(
        root,
        nav_write.paths,
        state.run_dir_id,
        checkpoint=context.reporter.check_cancelled,
    )
    write_run_state(
        nav_write.paths,
        state.model_copy(
            update={"staging_cleaned": True, "updated_at": utc_iso(context.clock.now())}
        ),
    )
    context.reporter.report(
        JobProgress(
            stage_index=1,
            stage_count=1,
            stage_name="清理暂存",
            done=1,
            total=1,
            unit="目录",
            total_items=1,
            failed_items=0,
            warning_count=0,
        )
    )


def _resolve_resume_dir(
    nav_write: NavWriteDependencies, params: ToolRunParameters, current_job_id: int
) -> tuple[str, tuple[StagedItem, ...]]:
    """续跑时复用原作业暂存目录编号与已入库记录，首次运行使用当前作业编号。"""
    if params.resume_from_job_id is None:
        return str(current_job_id), ()
    previous = read_run_state(nav_write.paths, params.resume_from_job_id)
    if previous is None or previous.staging_cleaned:
        return str(current_job_id), ()
    return previous.run_dir_id, previous.items


def _resolve_submitter_root_scopes(
    engine: object, job_id: int
) -> tuple[frozenset[str] | None, frozenset[str] | None]:
    """查询当前工具作业提交人在动态存储根隔离下的可读/可写存储根集合；管理员或未启用隔离时返回 (None, None)。"""
    from sqlalchemy import Engine

    from rdp.storage_access.acl import (
        is_acl_enforced_for_member,
        readable_root_names,
        writable_root_names,
    )

    if not isinstance(engine, Engine):
        return None, None
    with session_scope(engine, read_only=True) as session:
        try:
            record = find_job(session, job_id)
        except Exception:
            return None, None
        submitter_id = record.submitted_by.account_id
        if submitter_id is None:
            return None, None
        if not is_acl_enforced_for_member(session, account_id=submitter_id):
            return None, None
        return (
            readable_root_names(session, account_id=submitter_id),
            writable_root_names(session, account_id=submitter_id),
        )


def _resolve_mode_input(
    rescan: object,
    *,
    tool: DiscoveredTool,
    resolved_mode: ResolvedToolMode,
    params: ToolPreflightParameters | ToolRunParameters,
    normalized_params: dict[str, ParamValue],
    checkpoint: object,
    submitter_scopes: tuple[frozenset[str] | None, frozenset[str] | None] = (None, None),
    require_writable_input: bool = False,
) -> ResolvedInput:
    """依据当前模式是否需要本地输入解析来源，无输入模式自动派生默认产物名。"""
    from rdp.jobs.datasets.rescan import RescanDependencies

    if not isinstance(rescan, RescanDependencies) or tool.manifest is None:
        raise DefectError()
    readable_roots, writable_roots = submitter_scopes
    if resolved_mode.requires_input:
        return resolve_input_source(
            rescan,
            dataset_id=params.dataset_id,
            link_name=params.link_name,
            input_path=params.input_path,
            checkpoint=checkpoint,
            readable_roots=readable_roots,
            writable_roots=writable_roots,
            require_writable_input=require_writable_input,
        )
    repo_val = normalized_params.get("repo")
    subdir_val = normalized_params.get("subdir")
    strip_val = normalized_params.get("strip_subdir")
    if isinstance(repo_val, str) and repo_val.strip():
        default_name = derive_repo_dataset_name(
            repo_val,
            subdir_val if isinstance(subdir_val, str) else None,
            strip_subdir=strip_val if isinstance(strip_val, bool) else None,
        )
    else:
        default_name = tool.manifest.id
    return ResolvedInput(
        input_path=None,
        dataset_id=None,
        source_id=None,
        default_name=default_name,
        data_origin="未知",
    )


def _subprocess_env(
    tool: DiscoveredTool,
    output_dir: Path,
    scratch_dir: Path,
    *,
    state_root: Path | None = None,
) -> tuple[tuple[str, str], ...]:
    """注入流式无缓冲、路径变量、默认离线开关及联网工具可选 HF_TOKEN（绝不写入日志）。"""
    if tool.manifest is None:
        raise DefectError()
    pairs: list[tuple[str, str]] = [
        ("PYTHONUNBUFFERED", "1"),
        ("RDP_OUTPUT_DIR", str(output_dir)),
        ("RDP_SCRATCH_DIR", str(scratch_dir)),
    ]
    if not tool.manifest.allow_network:
        pairs.extend(
            (
                ("HF_HUB_OFFLINE", "1"),
                ("TRANSFORMERS_OFFLINE", "1"),
                ("DATASETS_OFFLINE", "1"),
            )
        )
    elif state_root is not None:
        token = read_hf_token(state_root)
        if token is not None:
            pairs.append(("HF_TOKEN", token))
    return tuple(pairs)


def _effective_ingest_mode(params: ToolRunParameters) -> IngestMode:
    """解析作业参数中生效的登记方式，兼容仅有 auto_ingest 的历史作业记录。"""
    if params.ingest_mode is not None:
        return params.ingest_mode
    return "new_dataset" if params.auto_ingest else "none"


def _log_run_start(
    context: ExecutionContext,
    trace: object,
    argv: tuple[str, ...],
    output_dir: Path,
) -> None:
    """在运行子进程前写入工具溯源、完整命令与初始阶段进度。"""
    from rdp.jobs.tool_runner.state import ToolTrace

    if not isinstance(trace, ToolTrace):
        raise DefectError()
    context.log.write_line(
        f"工具溯源 tool={trace.tool_id} version={trace.version} "
        f"git_commit={trace.git_commit or 'none'} sha256={trace.executable_sha256 or 'unknown'}",
        now=context.clock.now(),
    )
    _log_command(context, argv)
    context.reporter.artifact(str(output_dir))
    context.reporter.report(
        JobProgress(
            stage_index=1,
            stage_count=2,
            stage_name="运行独立工具",
            done=0,
            total=None,
            unit="阶段",
            total_items=0,
            failed_items=0,
            warning_count=0,
        )
    )


def _finalize_run_output(
    nav_write: NavWriteDependencies,
    root: StorageRootConfig | None,
    context: ExecutionContext,
    state: ToolRunState,
    resolved_mode: ResolvedToolMode,
    *,
    modifies_input: bool = False,
) -> None:
    """工具退出码为 0 后，按登记方式自动整包提交入库、原位刷新签名或清理只读空暂存。"""
    pending = tuple(item for item in state.items if item.status == "pending")
    warning_count = 0
    if not pending:
        # 只读检查/信息类或原位修改模式本身不写 {output_dir}，输出目录为空属正常情况，直接清理空暂存且不报警告。
        if (not resolved_mode.uses_output_dir or modifies_input) and state.ingest_mode == "none":
            if remove_if_empty(
                root,
                nav_write.paths,
                state.run_dir_id,
                checkpoint=context.reporter.check_cancelled,
            ):
                write_run_state(
                    nav_write.paths,
                    state.model_copy(
                        update={
                            "staging_cleaned": True,
                            "updated_at": utc_iso(context.clock.now()),
                        }
                    ),
                )
        else:
            warning_count = 1
            context.reporter.diagnostic(
                Diagnostic(
                    level=DiagnosticLevel.WARNING,
                    category=DiagnosticCategory.INPUT,
                    stage="扫描产物",
                    source=state.tool.tool_id,
                    objects=(DiagnosticObject(key="output_dir", value=f"{state.staging_dir}/out"),),
                    rule="TOOL_EMPTY_OUTPUT",
                    actual="工具正常退出（退出码 0），但暂存输出目录为空",
                    expected="至少产出一个非空结果目录",
                    consequence="本次未创建新的数据集入口",
                    next_step="检查作业日志确认工具参数与输入数据",
                )
            )
    elif state.ingest_mode == "new_dataset":
        _submit_auto_ingest_jobs(nav_write, context, state, pending)
    if (
        modifies_input
        and state.ingest_mode == "none"
        and (state.input_dataset_id is not None or state.input_path is not None)
    ):
        try:
            refresh_in_place_dataset_signature(context, nav_write, state)
        except (ConflictError, ExternalError) as refresh_error:
            warning_count += 1
            refresh_object = (
                DiagnosticObject(key="dataset_id", value=state.input_dataset_id)
                if state.input_dataset_id is not None
                else DiagnosticObject(key="input_path", value=state.input_path or "")
            )
            context.reporter.diagnostic(
                Diagnostic(
                    level=DiagnosticLevel.WARNING,
                    category=DiagnosticCategory.EXTERNAL,
                    stage="原位刷新签名",
                    source=state.tool.tool_id,
                    objects=(refresh_object,),
                    rule="TOOL_IN_PLACE_REFRESH_FAILED",
                    actual=f"原位工具已成功，但自动刷新数据集信息版本/签名失败：{refresh_error}",
                    expected="成功更新数据集信息.json 版本并刷新单数据集索引签名",
                    consequence="模型准入矩阵暂未自动翻为 stale_data",
                    next_step="稍后对该数据集执行一次重新扫描以刷新 data_signature",
                )
            )
    context.reporter.report(
        JobProgress(
            stage_index=2,
            stage_count=2,
            stage_name="完成并登记暂存产物",
            done=len(pending),
            total=len(pending),
            unit="产物",
            total_items=max(1, len(pending)),
            failed_items=0,
            warning_count=warning_count,
        )
    )


def _log_command(context: ExecutionContext, argv: tuple[str, ...]) -> None:
    """在执行工具前输出可直接复制到终端复现的完整命令。"""
    context.log.write_line(f"执行命令：{shlex.join(argv)}", now=context.clock.now())


def _submit_auto_ingest_jobs(
    nav_write: NavWriteDependencies,
    context: ExecutionContext,
    state: ToolRunState,
    pending: tuple[StagedItem, ...],
) -> None:
    """为每个待入库暂存项提交独立的单条入库作业并写入日志。"""
    for item in pending:
        context.reporter.check_cancelled()
        record = nav_write.service.submit_system(
            TOOL_INGEST_TYPE,
            {
                "run_job_id": state.job_id,
                "items": [{"relative_name": item.relative_name, "dataset_name": None}],
                "target_dir": state.target_dir,
            },
            now=context.clock.now(),
        )
        context.log.write_line(
            f"已提交自动入库作业 #{record.job_id}（{item.suggested_name}）",
            now=context.clock.now(),
        )


def _select_ingest_targets(
    state: ToolRunState, requested: tuple[ToolIngestItem, ...]
) -> list[tuple[StagedItem, str | None]]:
    """筛选待入库条目；requested 为空时自动选取全部未入库条目。"""
    by_rel = {item.relative_name: item for item in state.items}
    if not requested:
        return [(item, None) for item in state.items if item.status != "ingested"]
    selected: list[tuple[StagedItem, str | None]] = []
    for req in requested:
        matched = by_rel.get(req.relative_name)
        if matched is not None and matched.status != "ingested":
            selected.append((matched, req.dataset_name))
    return selected


def _load_ingest_context(
    nav_write: NavWriteDependencies,
    job_id: int,
    state: ToolRunState,
    *,
    checkpoint: Callable[[], None] = lambda: None,
) -> tuple[ActorRef, str]:
    """读取当前入库作业提交人与源数据集数据来源。"""
    checkpoint()
    with session_scope(nav_write.rescan.engine, read_only=True) as session:
        record = find_job(session, job_id)
    actor = record.submitted_by
    origin = "未知"
    if state.input_dataset_id is not None:
        from rdp.jobs.datasets.reading import discover_entries, read_entry
        from rdp.jobs.datasets.types import View

        for loc in discover_entries(nav_write.rescan.nav_root).entries:
            checkpoint()
            if loc.view is View.TASK:
                snap = read_entry(nav_write.rescan.nav_root, loc, checkpoint=checkpoint)
                if snap.dataset_id == state.input_dataset_id and snap.data_origin:
                    origin = snap.data_origin
                    break
    elif read_download_receipt(Path(state.staging_dir) / "out") is not None:
        origin = "开源下载"
    return actor, origin


def _update_state_item(
    nav_write: NavWriteDependencies,
    state: ToolRunState,
    updated: StagedItem,
    context: ExecutionContext,
) -> ToolRunState:
    """把更新后的单个暂存项原子写回工具运行状态文件。"""
    latest = read_run_state(nav_write.paths, state.job_id) or state
    items = tuple(
        updated if item.relative_name == updated.relative_name else item for item in latest.items
    )
    new_state = latest.model_copy(
        update={"items": items, "updated_at": utc_iso(context.clock.now())}
    )
    write_run_state(nav_write.paths, new_state)
    return new_state


def _maybe_auto_cleanup(
    nav_write: NavWriteDependencies,
    root: StorageRootConfig,
    state: ToolRunState,
    context: ExecutionContext,
) -> None:
    """仅当父工具运行作业已成功结束且暂存全部移空时自动清理暂存与本机临时目录。"""
    # 若父运行作业失败或被取消，用户可能先入库已完成子目录再点“原地续跑”；此时绝不能删除 scratch 断点目录。
    if not _parent_run_succeeded(nav_write, state.job_id):
        return
    if remove_if_empty(
        root,
        nav_write.paths,
        state.run_dir_id,
        checkpoint=context.reporter.check_cancelled,
    ):
        write_run_state(
            nav_write.paths,
            state.model_copy(
                update={"staging_cleaned": True, "updated_at": utc_iso(context.clock.now())}
            ),
        )


def _parent_run_succeeded(nav_write: NavWriteDependencies, run_job_id: int) -> bool:
    """检查父工具运行作业是否正常成功（含带警告成功）。"""
    with session_scope(nav_write.rescan.engine, read_only=True) as session:
        record = find_job(session, run_job_id)
    return record.summary is not None and record.summary.outcome in {
        JobOutcome.SUCCEEDED,
        JobOutcome.SUCCEEDED_WITH_WARNINGS,
    }

"""极简外部工具作业定义与执行器（领域层，ADR 0013）。

统一登记五个通用作业类型：tool_preflight、tool_run、tool_run_gpu、tool_ingest、tool_cleanup。
新增或修改任何独立工具均无需改动本模块或重启服务；所有工具均通过普通受控子进程执行，
实时流式输出 stdout/stderr 到作业日志。
"""

import shlex
import tempfile
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from rdp.accounts.types import Role
from rdp.infra.actors import ActorRef
from rdp.infra.config import StorageRootConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import (
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
)
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.processes import ToolCommand
from rdp.jobs.records import find_job
from rdp.jobs.registry import JobDefinition
from rdp.jobs.tool_runner._ingest import IngestTarget, ingest_single_staged_item, map_ingest_error
from rdp.jobs.tool_runner._runtime import (
    cleanup_run_dirs,
    collect_tool_trace,
    prepare_run_dirs,
    remove_if_empty,
    require_writable_root,
    resolve_input_source,
    scan_staged_items,
    utc_iso,
)
from rdp.jobs.tool_runner.manifest import (
    DiscoveredTool,
    ToolContext,
    build_command_argv,
    find_tool,
    normalize_params,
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
    normalized = normalize_params(tool.manifest, params.params)
    resolved = resolve_input_source(
        rescan,
        dataset_id=params.dataset_id,
        link_name=params.link_name,
        input_path=params.input_path,
        checkpoint=context.reporter.check_cancelled,
    )
    trace = collect_tool_trace(tool)
    context.log.write_line(
        f"工具溯源 tool={trace.tool_id} version={trace.version} "
        f"git_commit={trace.git_commit or 'none'} sha256={trace.executable_sha256 or 'unknown'}",
        now=context.clock.now(),
    )
    with tempfile.TemporaryDirectory(prefix=f"rdp-preflight-{context.job_id}-") as temp_root:
        temp_path = Path(temp_root)
        argv = build_command_argv(
            ToolContext(
                tool, resolved.input_path, temp_path / "out", temp_path / "scratch", normalized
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
                total_items=1,
                failed_items=0,
                warning_count=0,
            )
        )
        timeout = (
            tool.manifest.preflight.timeout_s
            if tool.manifest.preflight and tool.manifest.preflight.timeout_s
            else tool.manifest.timeout_s
        )
        context.run_process(
            ToolCommand(
                tool_name=tool.manifest.id,
                argv=argv,
                cwd=tool.tool_dir,
                timeout_s=float(timeout),
                env_overrides=_subprocess_env(tool, temp_path / "out", temp_path / "scratch"),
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
    """以受控子进程运行工具，流式写日志，结束或失败均扫描暂存，退出码 0 且开启自动入库时提交入库作业。"""
    if dependencies is None or not isinstance(context.parameters, ToolRunParameters):
        raise DefectError()
    nav_write = dependencies.nav_write
    rescan = nav_write.rescan
    params = context.parameters
    tool = find_tool(rescan.nav_root, params.tool_id)
    if tool.manifest is None or tool.tool_dir is None:
        raise DefectError()
    normalized = normalize_params(tool.manifest, params.params)
    resolved = resolve_input_source(
        rescan,
        dataset_id=params.dataset_id,
        link_name=params.link_name,
        input_path=params.input_path,
        checkpoint=context.reporter.check_cancelled,
    )
    root = require_writable_root(rescan, params.output_root, context.reporter.check_cancelled)
    run_dir_id, previous_items = _resolve_resume_dir(nav_write, params, context.job_id)
    staging_dir, output_dir, scratch_dir = prepare_run_dirs(root, nav_write.paths, run_dir_id)
    trace = collect_tool_trace(tool)
    mode = "resume" if params.resume_from_job_id is not None else "run"
    argv = build_command_argv(
        ToolContext(tool, resolved.input_path, output_dir, scratch_dir, normalized),
        mode=mode,
    )
    command_line = shlex.join(argv)
    default_single = params.dataset_name or f"{resolved.default_name}_{tool.manifest.id}"
    state = ToolRunState(
        job_id=context.job_id,
        run_dir_id=run_dir_id,
        tool=trace,
        argv=argv,
        command_line=command_line,
        input_dataset_id=resolved.dataset_id,
        input_source_id=resolved.source_id,
        input_path=str(resolved.input_path),
        output_root=root.name,
        target_dir=params.target_dir,
        output_format=tool.manifest.output_format,
        output_layout=tool.manifest.output_layout,
        staging_dir=str(staging_dir),
        scratch_dir=str(scratch_dir),
        staging_cleaned=False,
        items=previous_items,
        updated_at=utc_iso(context.clock.now()),
    )
    write_run_state(nav_write.paths, state)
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
            total_items=1,
            failed_items=0,
            warning_count=0,
        )
    )
    timeout = tool.manifest.run.timeout_s or tool.manifest.timeout_s
    try:
        context.run_process(
            ToolCommand(
                tool_name=tool.manifest.id,
                argv=argv,
                cwd=tool.tool_dir,
                timeout_s=float(timeout),
                env_overrides=_subprocess_env(tool, output_dir, scratch_dir),
            )
        )
    finally:
        # 无论成功、失败或取消，都立即扫描暂存中已产出的子目录，方便在 /jobs/{id} 续跑或部分入库。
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
    pending = tuple(item for item in state.items if item.status == "pending")
    if not pending:
        context.reporter.diagnostic(
            Diagnostic(
                level=DiagnosticLevel.WARNING,
                category=DiagnosticCategory.INPUT,
                stage="扫描产物",
                source=tool.manifest.id,
                objects=(DiagnosticObject(key="output_dir", value=str(output_dir)),),
                rule="TOOL_EMPTY_OUTPUT",
                actual="工具正常退出（退出码 0），但暂存输出目录为空",
                expected="至少产出一个非空结果目录",
                consequence="本次未创建新的数据集入口",
                next_step="检查作业日志确认工具参数与输入数据",
            )
        )
    elif params.auto_ingest:
        _submit_auto_ingest_jobs(nav_write, context, state, pending)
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
            warning_count=0 if pending else 1,
        )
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
    root = require_writable_root(
        nav_write.rescan, state.output_root, context.reporter.check_cancelled
    )
    selected = _select_ingest_targets(state, params.items)
    if not selected:
        return
    if len(selected) > 1:
        # 多产物时为每个条目提交独立的单条入库作业，确保每条变更记录与导航回滚互相隔离。
        for item, custom_name in selected:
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
    actor, data_origin = _load_ingest_context(nav_write, context.job_id, state)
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
    nav_write = dependencies.nav_write
    state = read_run_state(nav_write.paths, context.parameters.run_job_id)
    if state is None:
        return
    root = require_writable_root(
        nav_write.rescan, state.output_root, context.reporter.check_cancelled
    )
    cleanup_run_dirs(root, nav_write.paths, state.run_dir_id)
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


def _subprocess_env(
    tool: DiscoveredTool, output_dir: Path, scratch_dir: Path
) -> tuple[tuple[str, str], ...]:
    """注入流式无缓冲、路径变量及默认离线开关（不改父进程环境）。"""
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
    return tuple(pairs)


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
    nav_write: NavWriteDependencies, job_id: int, state: ToolRunState
) -> tuple[ActorRef, str]:
    """读取当前入库作业提交人与源数据集数据来源。"""
    with session_scope(nav_write.rescan.engine, read_only=True) as session:
        record = find_job(session, job_id)
    actor = record.submitted_by
    origin = "未知"
    if state.input_dataset_id is not None:
        from rdp.jobs.datasets.reading import discover_entries, read_entry
        from rdp.jobs.datasets.types import View

        for loc in discover_entries(nav_write.rescan.nav_root).entries:
            if loc.view is View.TASK:
                snap = read_entry(nav_write.rescan.nav_root, loc, checkpoint=lambda: None)
                if snap.dataset_id == state.input_dataset_id and snap.data_origin:
                    origin = snap.data_origin
                    break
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
    if remove_if_empty(root, nav_write.paths, state.run_dir_id):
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

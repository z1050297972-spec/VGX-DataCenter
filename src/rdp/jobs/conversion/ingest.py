"""转换检查与入库 worker 作业；复用 M1 预览、写入事务和 M2 不覆盖移动恢复。

检查只写报告和预览，自动触发由作业终态事务完成；确认作业持暂存锁执行已保存计划。
"""

import gzip
import json
import logging
import shutil
from functools import partial
from pathlib import Path
from typing import cast

from rdp.accounts.types import Role
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import DefectError
from rdp.jobs.conversion import _ingest_build, _ingest_read
from rdp.jobs.conversion._output_storage import staging_job_id
from rdp.jobs.conversion.check_models import CheckReport, IngestCheckResult
from rdp.jobs.conversion.ingest_models import APPLY_TYPE, CHECK_TYPE, ConversionIngestParameters
from rdp.jobs.datasets.types import JsonObject
from rdp.jobs.downloads._ingest_access import access, check_root
from rdp.jobs.downloads._ingest_receipt import atomic_bytes, atomic_json
from rdp.jobs.downloads.coordination import download_guard
from rdp.jobs.downloads.ingest import _rollback_move  # pyright: ignore[reportPrivateUsage] # 理由：复用M2已提交判定与回滚失败保留记录的恢复语义。
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite._ingest_creation import with_ingest_date
from rdp.jobs.navwrite.errors import nav_input_error
from rdp.jobs.navwrite.jobs import NavApplyParameters, PreviewBuild, run_preview
from rdp.jobs.navwrite.models import NavOperation, NavPreview
from rdp.jobs.navwrite.pipeline import NavWriteDependencies, run_write_plan
from rdp.jobs.navwrite.preview_state import diff_preview_state
from rdp.jobs.navwrite.previews import preview_path, read_preview
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.records import find_job
from rdp.jobs.registry import JobDefinition
from rdp.jobs.types import JobProgress, JobState, RecoveryMode

logger = logging.getLogger(__name__)


def _execute_check(deps: NavWriteDependencies | None, context: ExecutionContext) -> None:
    """RESTART 重跑四层检查和预览；所有成功收尾使用同一份报告。"""
    if deps is None or not isinstance(context.parameters, ConversionIngestParameters):
        raise DefectError()
    parameters = context.parameters
    with download_guard(deps.paths.root, context):
        value = _ingest_read.conversion(deps, parameters.conversion_job_id)
        if value.record.type_name == "agibot_g2_task":
            raise nav_input_error("CONVERSION_INGEST", "使用该任务自身冻结的入库检查")
        if deps.rescan.storage is None:
            raise DefectError()
        check_root(value.root, deps.rescan.storage, context.reporter.check_cancelled)
        _guard_workflow(deps, value, parameters)
        facts = _ingest_read.inspect(value)
        facts["checked_at"] = context.clock.now().strftime("%Y-%m-%dT%H:%M:%SZ")
        report = CheckReport.model_validate(facts["report"])
        _report(context, facts, report, ready=False)
        ready = False
        if report.result != "不通过":
            if value.record.type_name == "convert_agibot_workflow_task":
                preview = run_preview(
                    context,
                    deps,
                    lambda checkpoint: _build_alpha_preview(
                        deps, parameters, value, facts, checkpoint
                    ),
                )
            else:
                preview = run_preview(
                    context,
                    deps,
                    lambda checkpoint: _ingest_build.build(
                        deps, parameters, value, facts, checkpoint
                    ),
                )
            # 四层检查无硬错误（通过或仅有非阻断警告）且目标空闲时默认自动入库，警告仍完整落盘；硬错误继续拦截。
            ready = parameters.automatic and not preview.parameters["default_occupied"]
        _report(context, facts, report, ready=ready)


def _report(
    context: ExecutionContext, facts: JsonObject, report: CheckReport, *, ready: bool
) -> None:
    """报告独立于导航预览是否成功；自动就绪只在计划保存后发布。"""
    if not isinstance(context.parameters, ConversionIngestParameters):
        raise DefectError()
    context.reporter.report(
        JobProgress(
            stage_index=1,
            stage_count=1,
            stage_name="入库检查",
            done=1,
            total=1,
            unit="产物",
            warning_count=report.warning_count,
            failed_items=int(report.result == "不通过"),
            total_items=1,
            ingest_check=IngestCheckResult(
                conversion_job_id=context.parameters.conversion_job_id,
                report=report,
                size_bytes=int(str(facts["size_bytes"]))
                if facts["size_bytes"] is not None
                else None,
                automatic_ready=ready,
            ),
        )
    )


def _execute_apply(deps: NavWriteDependencies | None, context: ExecutionContext) -> None:
    """在暂存锁内复核已确认预览，以M2持久移动记录覆盖整个导航事务。"""
    if deps is None or not isinstance(context.parameters, NavApplyParameters):
        raise DefectError()
    with download_guard(deps.paths.root, context):
        identifier = context.parameters.preview_job_id
        preview = read_preview(deps.paths, identifier)
        with session_scope(deps.rescan.engine, read_only=True) as session:
            record = find_job(session, identifier)
        if (
            record.type_name not in (CHECK_TYPE, "agibot_g2_task")
            or record.state is not JobState.COMPLETED
            or record.summary is None
            or record.summary.outcome
            not in (JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS)
        ):
            raise nav_input_error("CONVERSION_INGEST", "请先完成通过或有警告的入库预览")
        if CheckReport.model_validate(preview.parameters["check"]).result == "不通过":
            raise nav_input_error("CONVERSION_INGEST", "检查不通过，不能入库")
        parameters = ConversionIngestParameters.model_validate(preview.parameters["input"])
        value = _ingest_read.conversion(deps, parameters.conversion_job_id)
        _guard_workflow(deps, value, parameters)
        if value.record.type_name == "convert_agibot_workflow_task":
            preview = _allocate_workflow_id(deps, context, value, preview)
        elif record.type_name == "agibot_g2_task":
            from rdp.jobs.agibot_g2 import _task

            preview = _task.prepare_ingest(deps, context, value, preview)
        _apply_plan(deps, context, value, preview)


def _alpha_batch_target(
    deps: NavWriteDependencies, value: _ingest_read.Conversion
) -> _ingest_build.BatchTarget:
    """读取 Alpha 子任务所属批次的共享派生数据集上下文。"""
    from rdp.jobs.agibot_workflow import _record

    params = value.record.parameters
    preview_id = int(str(params["preview_job_id"]))
    task_id = str(params["task_id"])
    display_name = str(params["dataset_name"])
    with session_scope(deps.rescan.engine, read_only=True) as session:
        existing_id = _record.batch_dataset_id(session, preview_id)
    return _ingest_build.BatchTarget(
        preview_id=preview_id,
        task_key=f"task_{task_id}",
        task_display_name=display_name,
        existing_dataset_id=existing_id,
    )


def _build_alpha_preview(
    deps: NavWriteDependencies,
    parameters: ConversionIngestParameters,
    value: _ingest_read.Conversion,
    facts: JsonObject,
    checkpoint: object,
) -> PreviewBuild:
    """为 Alpha 子任务构造整批共享派生数据集的创建或追加计划。"""
    from collections.abc import Callable

    batch = _alpha_batch_target(deps, value)
    return _ingest_build.build_batch(
        deps, parameters, (value, facts), batch, cast(Callable[[], None], checkpoint)
    )


def _allocate_workflow_id(
    deps: NavWriteDependencies,
    context: ExecutionContext,
    value: _ingest_read.Conversion,
    preview: NavPreview,
) -> NavPreview:
    """同批 Alpha 任务共用单一派生数据集；先有兄弟入库时自动切换为追加，否则按需重算编号。"""
    from sqlalchemy.orm import Session

    from rdp.jobs.agibot_workflow import _record

    checkpoint = context.reporter.check_cancelled
    batch = _alpha_batch_target(deps, value)
    changes = diff_preview_state(deps.rescan.nav_root, preview.plan.state, checkpoint=checkpoint)
    existing_id = batch.existing_dataset_id
    needs_rebuild = (
        "batch_source_id" not in preview.parameters
        or (
            existing_id is not None
            and (
                preview.plan.operation is not NavOperation.CONSOLIDATE_TASK_DATASETS
                or preview.plan.dataset_ids != (existing_id,)
                or bool(changes)
            )
        )
        or (existing_id is None and bool(changes))
    )
    if needs_rebuild:
        parameters = ConversionIngestParameters.model_validate(preview.parameters["input"])
        facts = _ingest_read.inspect(value)
        facts["checked_at"] = preview.created_at.strftime("%Y-%m-%dT%H:%M:%SZ")
        current = _ingest_build.build_batch(deps, parameters, (value, facts), batch, checkpoint)
        if any(current.parameters[k] != preview.parameters[k] for k in ("move", "input", "check")):
            raise nav_input_error("ALPHA_HANDOFF", "入库检查或落点已变化，请重新预览")
        preview = preview.model_copy(
            update={
                "plan": current.plan,
                "report": current.report,
                "parameters": {
                    **preview.parameters,
                    "fields": current.parameters["fields"],
                    "batch_source_id": current.parameters["batch_source_id"],
                    "batch_dataset_id": current.parameters["batch_dataset_id"],
                    "batch_dataset_name": current.parameters["batch_dataset_name"],
                },
            }
        )
    dataset_id = preview.plan.dataset_ids[0]
    source_id = str(preview.parameters["batch_source_id"])

    def saved(session: Session) -> None:
        _record.record_ingested(
            session, batch.preview_id, value.record.job_id, dataset_id, source_id
        )

    context.save_on_success(saved)
    return preview


def _apply_plan(
    deps: NavWriteDependencies,
    context: ExecutionContext,
    value: _ingest_read.Conversion,
    preview: NavPreview,
) -> None:
    """先持久化移动意图，失败复用导航提交事实决定退回还是保留。"""
    if deps.rescan.storage is None or not isinstance(context.parameters, NavApplyParameters):
        raise DefectError()
    check_root(value.root, deps.rescan.storage, context.reporter.check_cancelled)
    move = cast(JsonObject, preview.parameters["move"])
    stage, target = str(move["stage"]), str(move["target"])
    expected_stage = _ingest_read.staging_relative(value)
    if move["storage_root"] != value.root.name or stage != expected_stage:
        raise nav_input_error("CONVERSION_INGEST", "预览位置与转换实际存储根不一致，请重新预览")
    facts = access("probe", value.root, stage, target, deps.paths.root)
    if facts["target_exists"] or (facts["dev"], facts["ino"]) != (move["dev"], move["ino"]):
        raise nav_input_error("CONVERSION_INGEST", "目标已占用或暂存目录被替换，请重新预览")
    marker = deps.paths.root / "download-ingest-moves" / f"{context.job_id}.json"
    atomic_json(marker, json.dumps(move))
    try:
        if not _ingest_read.move_pika(value, target, move):
            access("move", value.root, stage, target, marker)
        identifier = context.parameters.preview_job_id
        finalized = with_ingest_date(preview, context.clock.now())
        atomic_bytes(
            preview_path(deps.paths, identifier),
            gzip.compress(finalized.model_dump_json().encode(), mtime=0),
        )
        run_write_plan(context, deps, identifier)
    except BaseException:
        _rollback_move(deps, context.job_id, (value.root, stage, target), marker)
        raise
    marker.unlink()
    _cleanup_intermediate(deps, value)


def _remove_staging_dir(root_path: Path, parent_rel: str, leaf: str) -> None:
    """只删除可写存储根内固定暂存层级下的普通数字目录，绝不跟随软链接或影响正式产物。"""
    if not leaf.isdigit():
        return
    parent = root_path / parent_rel
    target = parent / leaf
    try:
        if not target.exists() or target.is_symlink() or target.resolve() != target:
            return
        if target.parent != parent:
            return
        shutil.rmtree(target)
    except OSError as error:
        logger.warning("入库后清理暂存目录失败 path=%s error=%s", target, error)


def _preview_root_path(deps: NavWriteDependencies, preview_job_id: int, fallback: Path) -> Path:
    """按预览作业记录的 output_root 定位预览工作区所在存储根。"""
    from rdp.jobs.conversion._output_storage import select_root
    from rdp.jobs.models import JobRow

    with session_scope(deps.rescan.engine, read_only=True) as session:
        row = session.get(JobRow, preview_job_id)
        raw_root = row.parameters.get("output_root") if row is not None else None
    if isinstance(raw_root, str) and raw_root:
        try:
            return select_root(deps.rescan.roots, raw_root).path
        except Exception:
            return fallback
    return fallback


def _cleanup_intermediate(deps: NavWriteDependencies, value: _ingest_read.Conversion) -> None:
    """AgiBot 工作流入库成功后清理本任务转换暂存；整批可执行任务均入库后再清理预览中间目录。"""
    kind = value.record.type_name
    if kind not in ("convert_agibot_workflow_task", "agibot_g2_task"):
        # 非 AgiBot 托管转换（如 MCAP 清洗入库）保留原暂存目录，不破坏既有契约。
        return
    _remove_staging_dir(value.root.path, "暂存/转换", str(staging_job_id(value.record)))
    if kind == "convert_agibot_workflow_task":
        from rdp.jobs.agibot_workflow import _record
        from rdp.jobs.agibot_workflow.tasks import task_status

        preview_id = int(str(value.record.parameters["preview_job_id"]))
        current_task = str(value.record.parameters["task_id"])
        with session_scope(deps.rescan.engine, read_only=True) as session:
            report, _ = _record.read(session, preview_id)
            children = _record.children(session, preview_id)
            all_done = bool(report.executable_ids) and all(
                tid == current_task
                or (
                    tid in children
                    and task_status(session, report, tid, children[tid]).status == "ingested"
                )
                for tid in report.executable_ids
            )
        if all_done:
            root_path = _preview_root_path(deps, preview_id, value.root.path)
            _remove_staging_dir(root_path, "暂存/工作流", str(preview_id))
    elif kind == "agibot_g2_task":
        from rdp.jobs.agibot_g2 import _execution
        from rdp.jobs.agibot_g2.report import TaskJob

        preview_id = int(str(value.record.parameters["preview_id"]))
        with session_scope(deps.rescan.engine, read_only=True) as session:
            state = _execution.task_state(
                session,
                TaskJob.model_validate(value.record.parameters),
                value.record.job_id,
                seed=False,
            )
            children = state.children or {}
            executable = [t.task_key for t in state.tasks if t.executable]
            all_done = bool(executable) and all(
                children.get(key) == value.record.job_id
                or (key in children and str(children[key]) in state.datasets)
                for key in executable
            )
        if all_done:
            root_path = _preview_root_path(deps, preview_id, value.root.path)
            _remove_staging_dir(root_path, "暂存/G2", str(preview_id))


def build_ingest_definitions(
    dependencies: NavWriteDependencies | None,
) -> tuple[JobDefinition, ...]:
    """登记转换入库检查与确认作业。

    Args:
        dependencies: worker 导航和存储能力；Web 仅校验参数时传 None。

    Returns:
        检查 RESTART、入库 INTERRUPT 两个类型，入库受导航写门禁保护。

    Raises:
        无。

    Side Effects:
        只构造类型定义，不访问存储或提交作业。

    Time Semantics:
        启动期调用；检查限时300秒，移动和恢复各限时30秒。
    """
    return (
        JobDefinition(
            CHECK_TYPE,
            "转换入库检查",
            ConversionIngestParameters,
            RecoveryMode.RESTART,
            partial(_execute_check, dependencies),
            submission_role=Role.MEMBER,
        ),
        JobDefinition(
            APPLY_TYPE,
            "转换入库",
            NavApplyParameters,
            RecoveryMode.INTERRUPT,
            partial(_execute_apply, dependencies),
            submission_role=Role.ADMINISTRATOR,
            writes_navigation=True,
        ),
    )


def _guard_workflow(
    deps: NavWriteDependencies,
    value: _ingest_read.Conversion,
    parameters: ConversionIngestParameters,
) -> None:
    """Alpha 的四层检查与实际移动分别重读精确验证回执，不允许另选拟名或目标。"""
    if value.record.type_name != "convert_agibot_workflow_task":
        return
    from rdp.jobs.agibot_workflow.freeze import ReportRef
    from rdp.jobs.agibot_workflow.tasks import handoff_task_ingest

    p = value.record.parameters
    raw_subdir = p.get("target_subdir")
    expected_subdir = (
        raw_subdir
        if isinstance(raw_subdir, str) and raw_subdir
        else "转换/" + str(p["dataset_name"])
    )
    if parameters.dataset_name != p["dataset_name"] or parameters.target_subdir != expected_subdir:
        raise nav_input_error("ALPHA_HANDOFF", "目标与冻结拟名不一致")
    handoff_task_ingest(
        deps,
        ReportRef(int(str(p["preview_job_id"])), str(p["report_sha256"])),
        str(p["task_id"]),
        value.record.job_id,
    )

"""转换检查与入库 worker 作业；复用 M1 预览、写入事务和 M2 不覆盖移动恢复。

检查只写报告和预览，自动触发由作业终态事务完成；确认作业持暂存锁执行已保存计划。
"""

import gzip
import json
from functools import partial
from typing import cast

from rdp.accounts.types import Role
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import DefectError
from rdp.jobs.conversion import _ingest_build, _ingest_read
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
from rdp.jobs.navwrite.jobs import NavApplyParameters, run_preview
from rdp.jobs.navwrite.models import NavPreview
from rdp.jobs.navwrite.pipeline import NavWriteDependencies, run_write_plan
from rdp.jobs.navwrite.preview_state import diff_preview_state
from rdp.jobs.navwrite.previews import preview_path, read_preview
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.records import find_job
from rdp.jobs.registry import JobDefinition
from rdp.jobs.types import JobProgress, JobState, RecoveryMode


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
            preview = run_preview(
                context,
                deps,
                lambda checkpoint: _ingest_build.build(deps, parameters, value, facts, checkpoint),
            )
            ready = (
                parameters.automatic
                and report.result == "通过"
                and not preview.parameters["default_occupied"]
            )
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


def _allocate_workflow_id(
    deps: NavWriteDependencies,
    context: ExecutionContext,
    value: _ingest_read.Conversion,
    preview: NavPreview,
) -> NavPreview:
    """同批任务可先各自完成检查；兄弟先入库时只允许重新分配平台编号。"""
    checkpoint = context.reporter.check_cancelled
    changes = diff_preview_state(deps.rescan.nav_root, preview.plan.state, checkpoint=checkpoint)
    if [change.kind for change in changes] != ["max_number_changed"]:
        return preview
    # 仅刷新导航创建计划，仍受全套指纹、四层结论、移动身份、目标未占用和写锁核验约束。
    parameters = ConversionIngestParameters.model_validate(preview.parameters["input"])
    facts = _ingest_read.inspect(value)
    facts["checked_at"] = preview.created_at.strftime("%Y-%m-%dT%H:%M:%SZ")
    current = _ingest_build.build(deps, parameters, value, facts, checkpoint)
    if current.parameters != preview.parameters:
        raise nav_input_error("ALPHA_HANDOFF", "入库检查或落点已变化，请重新预览")
    return preview.model_copy(update={"plan": current.plan})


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
    expected_stage = f"暂存/转换/{value.record.job_id}/{_ingest_read.output_name(value)}"
    if move["storage_root"] != value.root.name or stage != expected_stage:
        raise nav_input_error("CONVERSION_INGEST", "预览位置与转换实际存储根不一致，请重新预览")
    facts = access("probe", value.root, stage, target, deps.paths.root)
    if facts["target_exists"] or (facts["dev"], facts["ino"]) != (move["dev"], move["ino"]):
        raise nav_input_error("CONVERSION_INGEST", "目标已占用或暂存目录被替换，请重新预览")
    marker = deps.paths.root / "download-ingest-moves" / f"{context.job_id}.json"
    atomic_json(marker, json.dumps(move))
    try:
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
    if parameters.dataset_name != p["dataset_name"] or parameters.target_subdir != "转换/" + str(
        p["dataset_name"]
    ):
        raise nav_input_error("ALPHA_HANDOFF", "目标与冻结拟名不一致")
    handoff_task_ingest(
        deps,
        ReportRef(int(str(p["preview_job_id"])), str(p["report_sha256"])),
        str(p["task_id"]),
        value.record.job_id,
    )

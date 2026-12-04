"""逐任务对接受控转换入库；复用已有检查报告及警告确认，不在工具中 publish。"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from typing import Literal, cast

from pydantic import TypeAdapter
from sqlalchemy import select
from sqlalchemy.orm import Session

from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import Diagnostic
from rdp.jobs.agibot_alpha import _host
from rdp.jobs.agibot_workflow import _identity, _jobs, _publication, _record
from rdp.jobs.agibot_workflow.freeze import ReportRef, revalidate_report
from rdp.jobs.agibot_workflow.report import WorkflowReport
from rdp.jobs.cleaning.records import CleaningPreviewRow
from rdp.jobs.conversion._output_storage import record_root, select_root
from rdp.jobs.conversion.check_models import CheckReport
from rdp.jobs.conversion.ingest_models import APPLY_TYPE, CHECK_TYPE
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.conversion.staging import related_batch
from rdp.jobs.datasets.models import DatasetRow, SourceRow
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite.errors import nav_conflict_error
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.records import find_job, find_jobs
from rdp.jobs.registry import StorageUse
from rdp.jobs.storage import check_storage_before_job
from rdp.jobs.types import JobProgress, JobRecord

_PROGRESS_ADAPTER = TypeAdapter(JobProgress)


@dataclass(frozen=True)
class TaskOutcome:
    """展示任务的真实终态或等待状态；只有已发布且血缘落盘才算成功。

    Attributes:
        task_id: 全报告中的源任务编号。
        status: 阻断、运行失败、检查入库排队中、待警告确认或已入库，彼此互斥。
        conversion_job_id: 该任务独占的转换子作业，预览已阻断时为空。
        check: 此任务独立的结构、计数、视频、内容四层报告；未到达检查时为空。
        ingest_job_id: 本任务受控入库关联作业，未发起为空。
        output_source_id: 已成功创建的独立产物来源，未入库为空。
        diagnostics: 此任务的阻断、失败或警告原因。
        check_job_id: 实际四层检查作业的十进制编号；单独确认警告使用此引用。
    """

    task_id: str
    status: Literal["blocked", "failed", "ingest_pending", "awaiting_warning", "ingested"]
    conversion_job_id: int | None
    check: CheckReport | None
    ingest_job_id: int | None
    output_source_id: str | None
    diagnostics: tuple[Diagnostic, ...]
    check_job_id: str | None = None


def execute_confirmed(
    deps: ConversionDependencies,
    context: ExecutionContext,
    ref: ReportRef,
    output_root: str | None = None,
    target_dir: str | None = None,
) -> tuple[TaskOutcome, ...]:
    """在 worker 内执行整份有效确认，按任务隔离转换、检查、入库与失败证据。

    Args:
        deps: worker 专有的登记、引擎与存储根访问器。
        context: 当前 worker 作业、取消、日志与受控导航写入能力。
        ref: 服务端已确认引用；必须先通过执行关口的整份身份复核。
        output_root: 可选目标可写存储根名称；省略时使用首个登记可写根。
        target_dir: 可选目标根目录（所选存储根内相对路径）；省略时默认「转换」。

    Returns:
        按报告顺序的一任务一结果；阻断不启动，单任务失败不阻止兄弟任务。

    Raises:
        ConflictError: 整份确认已过期或缺失，在任何任务执行前拒绝。

    Side Effects:
        为每个可执行任务关联独立转换作业及暂存 out，失败留证；按报告、任务 ID 幂等提交。
        精确产物核验后逐任务走现有四层检查及入库作业，不共用父作业的单一 out。
        警告另走现有人工确认；worker 只新建不覆盖，按来源记录格式追加登记源和原集映射、
        工具配置规则、报告与计划引用、深度动作、任务结果和时间，不调用工具发布或清理源。

    Time Semantics:
        使用实际作业 UTC 起止时间；全阻断不可确认，等待入库警告确认不算已发布。
    """
    with session_scope(deps.engine, read_only=True) as session:
        previous, _ = _record.read(session, ref.preview_job_id)
    report = revalidate_report(deps, ref, previous.source, "confirm")
    selected = select_root(deps.roots, output_root)
    if deps.storage is not None:
        check_storage_before_job(
            (StorageUse(selected.name, True),),
            checker=deps.storage,
            checkpoint=context.reporter.check_cancelled,
        )
    run = _host.Run(
        deps, context, report.source, report.depth, _identity.base(deps, ref.preview_job_id)
    )
    with _publication.locked(run.base):
        mark = run.base / "confirmed"
        if mark.exists() and (mark.is_symlink() or mark.read_text() != ref.report_sha256):
            problem = nav_conflict_error("ALPHA_CONFIRM", "已存在其他摘要的确认")
            raise problem
        (run.base / f"confirm-{ref.report_sha256}.pending").write_text(ref.report_sha256)
    context.save_on_success(
        partial(
            _jobs.enqueue,
            run=run,
            ref=ref,
            report=report,
            destination=(output_root, target_dir),
        )
    )
    return tuple(
        TaskOutcome(
            t.task_id,
            "blocked" if t.blockers else "ingest_pending",
            None,
            None,
            None,
            None,
            t.blockers,
        )
        for t in report.tasks
    )


def handoff_task_ingest(
    deps: NavWriteDependencies, ref: ReportRef, task_id: str, conversion_job_id: int
) -> TaskOutcome:
    """将一个子转换回执接到现有入库检查与血缘流程，而不是把整批当一个数据集。

    Args:
        deps: worker 的受控入库依赖，含存储根、作业服务和导航流水线。
        ref: 已确认的整份报告引用，不是独立入库警告的确认凭据。
        task_id: 报告中的可执行任务编号，必须与子转换回执相符。
        conversion_job_id: 已验证源帧映射和产物内容的独立转换作业正编号。

    Returns:
        本任务的实际状态，只有收到独立发布与血缘回执才可标为 ingested。

    Raises:
        ConflictError: 子作业未成功、归属/拟名/计划摘要不符或任务产物身份变化。

    Side Effects:
        通过现有 conversion_ingest_preview/apply 作业衔接；检查失败仅留暂存，警告等待
        现有单独确认。复用既有来源记录格式，只追加本任务的输入、配置、计划、产物与时间。

    Time Semantics:
        分别记录实际检查、确认和发布时间；重试按同一报告、任务和转换编号幂等关联。
    """
    try:
        return _guard(deps, ref, task_id, conversion_job_id)
    except (OSError, ValueError, KeyError) as error:
        failure = nav_conflict_error("ALPHA_HANDOFF", str(error))
        raise failure from error


def _guard(deps: NavWriteDependencies, ref: ReportRef, task: str, job_id: int) -> TaskOutcome:
    """检查授权关联、实际转换回执及暂存产物身份。"""
    with session_scope(deps.rescan.engine, read_only=True) as session:
        report, digest = _record.read(session, ref.preview_job_id)
        if (
            _record.children(session, ref.preview_job_id).get(task) != job_id
            or ref.report_sha256 != digest
            or task not in report.executable_ids
        ):
            raise ValueError("该转换不属于已确认任务")
        job = find_job(session, job_id)
        if (
            job.summary is None
            or job.summary.aborted
            or job.tool_exit_code != 0
            or not job.progress
            or not job.progress.conversion
        ):
            raise ValueError("转换未成功收尾")
        result = job.progress.conversion
        outcome = task_status(session, report, task, job_id)
        if outcome.status == "ingested":
            return outcome
        output = record_root(deps.rescan.roots, job).path / "暂存/转换" / str(job_id) / "out"
        path = output.parent / "转换回执.json"
        if _identity.file_digest(path) != result.receipt_sha256:
            raise ValueError("转换回执已变化")
        receipt = json.loads(path.read_bytes())["workflow"]
    if (
        receipt["product_sha256"]
        != _identity.manifest({"out": output}, legacy=report.manifest_version == 1)[0]
    ):
        raise ValueError("已验证产物被替换")
    return outcome


def _resolve_ingested_sources_batch(
    session: Session, report: WorkflowReport, targets: list[tuple[str, int]]
) -> dict[tuple[str, int], str | None]:
    """批量解析已完成入库作业对应的产物 source_id，兼容整批共享数据集与历史逐任务入口。"""
    if not targets:
        return {}
    preview_row = session.get(CleaningPreviewRow, int(report.preview_job_id))
    raw_mapping = preview_row.report.get("ingested_sources") if preview_row is not None else None
    mapping = cast(dict[str, object], raw_mapping) if isinstance(raw_mapping, dict) else {}
    output_dirs = {t.task_id: t.output_dir for t in report.tasks}

    recorded_by_target: dict[tuple[str, int], tuple[str, str]] = {}
    legacy_paths: dict[tuple[str, int], str] = {}
    for task_id, job_id in targets:
        raw_item = mapping.get(str(job_id))
        item = cast(dict[str, object], raw_item) if isinstance(raw_item, dict) else None
        dataset_id = item.get("dataset_id") if item is not None else None
        saved_source_id = item.get("source_id") if item is not None else None
        if (
            isinstance(dataset_id, str)
            and dataset_id
            and isinstance(saved_source_id, str)
            and saved_source_id
        ):
            recorded_by_target[(task_id, job_id)] = (dataset_id, saved_source_id)
        elif task_id in output_dirs:
            legacy_paths[(task_id, job_id)] = f"按任务/{output_dirs[task_id]}"

    existing_pairs: set[tuple[str, str]] = set()
    canonical_paths: dict[str, str] = {}
    if recorded_by_target:
        batch_ids = {pair[0] for pair in recorded_by_target.values()}
        canonical_paths = {
            dataset_id: entry_path
            for dataset_id, entry_path in session.execute(
                select(DatasetRow.dataset_id, DatasetRow.canonical_entry_path).where(
                    DatasetRow.dataset_id.in_(batch_ids),
                    DatasetRow.canonical_entry_path.is_not(None),
                )
            )
            if entry_path is not None
        }
        if canonical_paths:
            source_ids = {pair[1] for pair in recorded_by_target.values()}
            existing_pairs = {
                (entry_path, source_id)
                for entry_path, source_id in session.execute(
                    select(SourceRow.entry_path, SourceRow.source_id).where(
                        SourceRow.entry_path.in_(set(canonical_paths.values())),
                        SourceRow.source_id.in_(source_ids),
                    )
                )
            }

    legacy_sources: dict[str, str] = {}
    if legacy_paths:
        for entry_path, source_id in session.execute(
            select(SourceRow.entry_path, SourceRow.source_id)
            .where(SourceRow.entry_path.in_(set(legacy_paths.values())))
            .order_by(SourceRow.ordinal)
        ):
            legacy_sources.setdefault(entry_path, source_id)

    resolved: dict[tuple[str, int], str | None] = {}
    for key in targets:
        if key in recorded_by_target:
            batch_id, saved_source_id = recorded_by_target[key]
            entry_path = canonical_paths.get(batch_id)
            resolved[key] = (
                saved_source_id
                if entry_path is not None and (entry_path, saved_source_id) in existing_pairs
                else None
            )
        else:
            path = legacy_paths.get(key)
            resolved[key] = legacy_sources.get(path) if path is not None else None
    return resolved


def _build_task_outcome(
    task_id: str,
    job: JobRecord,
    related_rows: tuple[object, ...],
    succeeded_source_id: str | None,
) -> TaskOutcome:
    """用已预取的子作业及后继入库链组装单任务展示结果。"""
    from rdp.jobs.models import JobRow

    check: CheckReport | None = None
    status: Literal["failed", "ingest_pending", "awaiting_warning", "ingested"] = "ingest_pending"
    source_id = None
    ingest_id = None
    check_id = None
    for raw_row in related_rows:
        row = cast(JobRow, raw_row)
        if row.type_name == CHECK_TYPE and row.progress:
            result = _PROGRESS_ADAPTER.validate_python(row.progress).ingest_check
            if result:
                check_id = str(row.job_id)
                check = result.report
                if not result.automatic_ready and check.result != "不通过":
                    status = "awaiting_warning"
        if row.type_name == APPLY_TYPE:
            ingest_id = row.job_id
            if row.outcome in ("succeeded", "succeeded_with_warnings") and succeeded_source_id:
                source_id = succeeded_source_id
                status = "ingested"
        if row.outcome == "failed" or row.state in ("cancelled", "interrupted"):
            status = "failed"
    if (
        job.state.value in ("cancelled", "interrupted")
        or (check and check.result == "不通过")
        or (job.summary and job.summary.outcome == JobOutcome.FAILED)
    ):
        status = "failed"
    return TaskOutcome(
        task_id,
        status,
        job.job_id,
        check,
        ingest_id,
        source_id,
        tuple(d for g in job.diagnostics for d in g.samples),
        check_id,
    )


def task_statuses(
    session: Session, report: WorkflowReport, children: Mapping[str, int]
) -> dict[str, TaskOutcome]:
    """批量读取报告内全部已授权子任务的检查、诊断及入库终态，消除逐任务循环单查。"""
    if not children:
        return {}
    child_ids = tuple(children.values())
    jobs = find_jobs(session, child_ids)
    related_map = related_batch(session, child_ids)
    ingested_candidates = [
        (task_id, job_id)
        for task_id, job_id in children.items()
        if any(
            row.type_name == APPLY_TYPE and row.outcome in ("succeeded", "succeeded_with_warnings")
            for row in related_map.get(job_id, ())
        )
    ]
    resolved_sources = _resolve_ingested_sources_batch(session, report, ingested_candidates)
    return {
        task_id: _build_task_outcome(
            task_id,
            jobs[job_id],
            related_map.get(job_id, ()),
            resolved_sources.get((task_id, job_id)),
        )
        for task_id, job_id in children.items()
    }


def task_status(session: Session, report: WorkflowReport, task_id: str, job_id: int) -> TaskOutcome:
    """展示终态以真实检查及入库作业为准；仅有确认或路径存在不算入库。

    Args:
        session: 当前只读事务。
        report: 子作业关联的整份冻结报告。
        task_id: 原生任务的十进制编号。
        job_id: 已授权转换子作业的正编号。

    Returns:
        当前任务关联的检查、诊断及发布状态。

    Raises:
        JobNotFoundError: 关联的转换作业不存在。

    Side Effects:
        无，只读取关联作业与导航索引。

    Time Semantics:
        返回当前事务的观察值，处于队列中的作业仍可变化。
    """
    return task_statuses(session, report, {task_id: job_id})[task_id]

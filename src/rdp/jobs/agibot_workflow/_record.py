"""受管报告的数据库投影；复用成功清洗报告表，用独立种类避免旧单型号读取器误用。"""

import hashlib
from datetime import datetime
from typing import cast

from pydantic import TypeAdapter
from sqlalchemy.orm import Session

from rdp.infra.db.validation import invalid_field
from rdp.jobs.agibot_workflow import _identity
from rdp.jobs.agibot_workflow.report import WorkflowReport
from rdp.jobs.cleaning.records import CleaningPreviewRow
from rdp.jobs.errors import JobNotFoundError
from rdp.jobs.navwrite.errors import nav_conflict_error
from rdp.jobs.records import find_job
from rdp.jobs.types import JobState

PREVIEW = "agibot_workflow_preview"
EDIT = "agibot_workflow_edit"
CONFIRM = "agibot_workflow_confirm"
CHILD = "convert_agibot_workflow_task"
REPORT = TypeAdapter(WorkflowReport)


def save(session: Session, report: WorkflowReport, digest: str, now: datetime) -> None:
    """实际原生计划仍留在暂存，只有展示投影进入作业成功事务。"""
    session.add(
        CleaningPreviewRow(
            job_id=int(report.preview_job_id),
            dataset_id=report.source.dataset_id,
            tool_name=report.tool_name,
            robot_model="逐任务自动匹配",
            binary_sha256=report.launcher_sha256,
            config_sha256=hashlib.sha256(
                _identity.canonical([t.config_sha256 for t in report.tasks])
            ).hexdigest(),
            rules_sha256=hashlib.sha256(
                _identity.canonical([t.rules_sha256 for t in report.tasks])
            ).hexdigest(),
            report={
                "kind": PREVIEW,
                "sha256": digest,
                "value": REPORT.dump_python(report, mode="json"),
            },
            created_at=now,
        )
    )


def read(session: Session, identifier: int) -> tuple[WorkflowReport, str]:
    """只读已完成作业绑定的标记变体；客户端不能提交替代该记录的计划。"""
    job = find_job(session, identifier)
    row = session.get(CleaningPreviewRow, identifier)
    if (
        job.type_name != PREVIEW
        or job.state != JobState.COMPLETED
        or row is None
        or row.report.get("kind") != PREVIEW
    ):
        raise JobNotFoundError(
            invalid_field("preview_job_id", "已成功封存的工作流报告").diagnostics
        )
    data = row.report["value"]
    digest = hashlib.sha256(_identity.canonical(data)).hexdigest()
    if digest != row.report["sha256"]:
        raise nav_conflict_error("ALPHA_REPORT", "服务端报告摘要不符，请重新预览")
    return REPORT.validate_python(data), digest


def children(session: Session, identifier: int) -> dict[str, int]:
    """授权表随确认事务发布，不能用客户端作业参数反推子作业归属。"""
    row = session.get(CleaningPreviewRow, identifier)
    return cast(dict[str, int], row.report.get("children", {})) if row else {}


def confirmed(session: Session, identifier: int) -> bool:
    """确认状态仅由数据库投影提供给 Web；worker 同时核验磁盘标记。"""
    row = session.get(CleaningPreviewRow, identifier)
    return row is not None and ("children" in row.report or "confirmed" in row.report)


def reserve(session: Session, preview: int, digest: str, job: int) -> None:
    """同一预览的编辑和确认共用一个操作名额；终态作业的名额可以直接重用。"""
    _, current = read(session, preview)
    row = session.get(CleaningPreviewRow, preview)
    if row is None or current != digest:
        raise nav_conflict_error("ALPHA_EXPIRED", "冻结报告已变化，请刷新")
    owner = row.report.get("operation")
    if (
        isinstance(owner, int)
        and owner != job
        and find_job(session, owner).state
        in {
            JobState.QUEUED,
            JobState.RUNNING,
            JobState.CANCELLING,
        }
    ):
        raise nav_conflict_error("ALPHA_BUSY", "同一报告正在编辑或确认，请等待作业完成")
    row.report = {**row.report, "operation": job}

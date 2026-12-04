"""通用导航与下载流水线的原子后继提交；只在作业唯一终态事务里追加队列和审计。

复用已有作业表和审计，不另建去重表；事务回滚连同前驱终态回滚，重启不会漏提或重复提交。
"""

from datetime import datetime

from sqlalchemy.orm import Session

from rdp.audit.types import (
    AuditContext,
    AuditValues,
    OperationDetails,
    OperationEvent,
    OperationResult,
    OperationType,
)
from rdp.infra.actors import SYSTEM_ACTOR, ActorRef
from rdp.jobs import _audit
from rdp.jobs.downloads.ingest_models import INGEST_APPLY_TYPE, INGEST_PREVIEW_TYPE
from rdp.jobs.navwrite.policy import NAV_APPLY_TYPE
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.records import NewJob, insert_job
from rdp.jobs.registry import JobDefinition, JobRegistry
from rdp.jobs.types import JobRecord, JobState

_NAV_PREVIEW_TYPES = frozenset(
    {
        "nav_fields_preview",
        "nav_create_dataset_preview",
        "nav_create_link_preview",
        "nav_repoint_preview",
        "nav_classification_remove_preview",
        "nav_classification_rename_preview",
        "nav_lineage_preview",
    }
)


def _followup_target(
    record: JobRecord,
) -> tuple[str, dict[str, object], ActorRef] | None:
    """根据前驱作业类型与自动标志决定后继作业及审计提交人。"""
    if record.type_name in _NAV_PREVIEW_TYPES and bool(record.parameters.get("auto_apply")):
        return NAV_APPLY_TYPE, {"preview_job_id": record.job_id}, record.submitted_by
    if (
        record.type_name == "download"
        and record.parameters.get("repo_type") == "dataset"
        and bool(record.parameters.get("auto_ingest"))
    ):
        return (
            INGEST_PREVIEW_TYPE,
            {"download_job_id": record.job_id, "auto_apply": True},
            record.submitted_by,
        )
    if record.type_name == INGEST_PREVIEW_TYPE and bool(record.parameters.get("auto_apply")):
        return INGEST_APPLY_TYPE, {"preview_job_id": record.job_id}, record.submitted_by
    return None


def submit_followup(
    session: Session, registry: JobRegistry, record: JobRecord, now: datetime
) -> None:
    """在终态事务内原子提交后继作业；只有成功终态且满足自动标志时触发。"""
    if (
        record.state is not JobState.COMPLETED
        or record.summary is None
        or record.summary.outcome not in (JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS)
    ):
        return
    resolved = _followup_target(record)
    if resolved is None:
        return
    name, parameters, actor = resolved
    definition = registry.lookup(name)
    if definition is None:
        return
    enqueue_followup(session, definition, parameters, now, actor=actor)


def enqueue_followup(
    session: Session,
    definition: JobDefinition,
    parameters: dict[str, object],
    now: datetime,
    *,
    actor: ActorRef = SYSTEM_ACTOR,
) -> JobRecord:
    """在已有终态事务内同时新增后继作业和审计，并返回实际作业编号。"""
    checked = definition.parameters_model.model_validate(parameters).model_dump(mode="json")
    event = OperationEvent(
        now,
        actor,
        OperationType.SUBMIT_JOB,
        _audit.target(None),
        OperationResult.SUCCESS,
        None,
        AuditContext(None, None),
        OperationDetails(before=AuditValues(), after=AuditValues()),
    )
    followup = insert_job(session, NewJob(definition, checked, actor, now, None))
    _audit.finish(session, event, followup)
    return followup

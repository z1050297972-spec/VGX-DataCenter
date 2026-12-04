"""转换流水线的原子后继提交；只在作业唯一终态事务里追加队列和审计。

复用已有作业表和审计，不另建去重表；事务回滚连同前驱终态回滚，重启不会漏提或重复提交。
"""

from datetime import datetime
from typing import cast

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
from rdp.jobs.cleaning.models import CleaningReport
from rdp.jobs.cleaning.records import CleaningPreviewRow
from rdp.jobs.conversion.ingest_models import APPLY_TYPE, CHECK_TYPE
from rdp.jobs.conversion.parameters import conversion_type_name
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


def _auto_convert_target(
    session: Session, record: JobRecord
) -> tuple[str, dict[str, object]] | None:
    """清洗预览开启 auto_convert 且存在默认保留集时，生成对应转换作业参数。"""
    row = session.get(CleaningPreviewRow, record.job_id)
    if row is None:
        return None
    report = CleaningReport.model_validate(row.report)
    excluded_files = [item.file_index for item in report.files if item.default_excluded]
    excluded_file_set = set(excluded_files)
    excluded_episodes = [
        {"file_index": ep.file_index, "segment_index": ep.segment_index}
        for ep in report.episodes
        if ep.default_action == "exclude"
    ]
    kept = sum(
        1
        for ep in report.episodes
        if ep.file_index not in excluded_file_set and ep.default_action != "exclude"
    )
    if kept <= 0:
        return None
    raw_sources = record.parameters.get("source_ids")
    source_ids: list[object] = (
        list(cast(list[object], raw_sources)) if isinstance(raw_sources, list) else []
    )
    params: dict[str, object] = {
        "dataset_id": row.dataset_id,
        "source_ids": source_ids,
        "robot_model": row.robot_model,
        "cleaning_preview_job_id": record.job_id,
        "excluded_files": excluded_files,
        "excluded_episodes": excluded_episodes,
    }
    output_root = record.parameters.get("output_root")
    if isinstance(output_root, str) and output_root:
        params["output_root"] = output_root
    output_format = record.parameters.get("output_format")
    if isinstance(output_format, str) and output_format:
        params["output_format"] = output_format
    return conversion_type_name(row.tool_name), params


def _alpha_auto_confirm_target(
    session: Session, record: JobRecord
) -> tuple[str, dict[str, object]] | None:
    """Alpha 预览开启 auto_confirm 且有可执行任务时，自动入队整份确认作业。"""
    row = session.get(CleaningPreviewRow, record.job_id)
    if row is None or row.report.get("kind") != "agibot_workflow_preview":
        return None
    sha256 = row.report.get("sha256")
    value = row.report.get("value")
    executable_ids: object = (
        cast(dict[str, object], value).get("executable_ids") if isinstance(value, dict) else None
    )
    if not isinstance(sha256, str) or not isinstance(executable_ids, list) or not executable_ids:
        return None
    params: dict[str, object] = {
        "preview_job_id": record.job_id,
        "report_sha256": sha256,
    }
    output_root = record.parameters.get("output_root")
    if isinstance(output_root, str) and output_root:
        params["output_root"] = output_root
    target_dir = record.parameters.get("target_dir")
    if isinstance(target_dir, str) and target_dir:
        params["target_dir"] = target_dir
    return "agibot_workflow_confirm", params


def _followup_target(
    session: Session, record: JobRecord
) -> tuple[str, dict[str, object], ActorRef] | None:
    """根据前驱作业类型与自动标志决定后继作业及审计提交人。"""
    if record.type_name.startswith("convert_"):
        return _conversion_check_target(record)
    if record.type_name == CHECK_TYPE and bool(record.parameters.get("auto_apply")):
        return APPLY_TYPE, {"preview_job_id": record.job_id}, record.submitted_by
    if (
        record.type_name in (CHECK_TYPE, "agibot_g2_task")
        and record.progress is not None
        and record.progress.ingest_check is not None
        and record.progress.ingest_check.automatic_ready
    ):
        return APPLY_TYPE, {"preview_job_id": record.job_id}, SYSTEM_ACTOR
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
    return _cleaning_or_alpha_followup(session, record)


def _conversion_check_target(record: JobRecord) -> tuple[str, dict[str, object], ActorRef]:
    """构造转换完成后的自动入库检查后继参数。"""
    parameters: dict[str, object] = {"conversion_job_id": record.job_id, "automatic": True}
    if record.type_name == "convert_agibot_workflow_task":
        raw_subdir = record.parameters.get("target_subdir")
        target_subdir = (
            raw_subdir
            if isinstance(raw_subdir, str) and raw_subdir
            else "转换/" + str(record.parameters["dataset_name"])
        )
        parameters.update(
            dataset_name=record.parameters["dataset_name"],
            target_subdir=target_subdir,
        )
    return CHECK_TYPE, parameters, SYSTEM_ACTOR


def _cleaning_or_alpha_followup(
    session: Session, record: JobRecord
) -> tuple[str, dict[str, object], ActorRef] | None:
    """处理清洗预览 auto_convert 与 Alpha 预览 auto_confirm 后继。"""
    if record.type_name.startswith("cleaning_preview_") and bool(
        record.parameters.get("auto_convert")
    ):
        target = _auto_convert_target(session, record)
        if target is not None:
            return target[0], target[1], record.submitted_by
    if record.type_name == "agibot_workflow_preview" and bool(
        record.parameters.get("auto_confirm")
    ):
        target = _alpha_auto_confirm_target(session, record)
        if target is not None:
            return target[0], target[1], record.submitted_by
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
    resolved = _followup_target(session, record)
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


enqueue_system = enqueue_followup

"""用既有永久作业报告库承载版本化信封；Web 只访问 SQL 投影与 PNG 副本，不解析存储路径。"""

import base64
import hashlib
import json
import re
from datetime import datetime
from pathlib import Path

from pydantic import TypeAdapter
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import ConflictError, DiagnosticCategory
from rdp.jobs.agibot_g2 import _execution, _freeze, _scope
from rdp.jobs.agibot_g2._io import diagnostic
from rdp.jobs.agibot_g2.evidence import FrozenEvidence, ToolIdentity
from rdp.jobs.agibot_g2.report import FrozenReport, G2Latest, G2TaskSummary, TaskPlan, TaskResult
from rdp.jobs.cleaning.records import CleaningPreviewRow
from rdp.jobs.conversion.ingest_models import APPLY_TYPE
from rdp.jobs.datasets.models import DatasetRow
from rdp.jobs.errors import JobInputError, JobNotFoundError
from rdp.jobs.models import JobRow
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.records import find_job, find_jobs
from rdp.jobs.types import JobRecord, JobState

PREVIEW = _execution.PREVIEW
EDIT = "agibot_g2_edit"
CONFIRM = "agibot_g2_confirm"
EXECUTE = _execution.EXECUTE
TASK = "agibot_g2_task"
PROTOCOL = _execution.PROTOCOL
_SHEET_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_SHEET_ENTRY = TypeAdapter(tuple[str, str])
_SHEET_MAP = TypeAdapter(dict[str, tuple[str, str]])


missing = _execution.missing


def row(session: Session, identifier: int) -> CleaningPreviewRow:
    """只有专用预览类型且信封版本一致才允许取数。"""
    item = session.get(CleaningPreviewRow, identifier)
    if (
        item is None
        or item.report.get("protocol") != PROTOCOL
        or find_job(session, identifier).type_name != PREVIEW
    ):
        raise missing()
    return item


def report(item: CleaningPreviewRow) -> FrozenReport:
    """只返回预存公开模型，不投影私有工件路径。"""
    try:
        return FrozenReport.model_validate_json(json.dumps(item.report["projection"]))
    except (ValueError, KeyError) as error:
        raise ConflictError(
            (diagnostic("报告投影失效，请重新预览", DiagnosticCategory.CONFLICT),)
        ) from error


def projection(session: Session, preview_id: int) -> FrozenReport:
    """显式查看或确认报告时只读取公开投影，仍用完整冻结模型严格核验。"""
    value = session.execute(
        select(func.json_extract(CleaningPreviewRow.report, "$.projection"))
        .join(JobRow, JobRow.job_id == CleaningPreviewRow.job_id)
        .where(
            CleaningPreviewRow.job_id == preview_id,
            JobRow.type_name == PREVIEW,
            func.json_extract(CleaningPreviewRow.report, "$.protocol") == PROTOCOL,
        )
    ).one_or_none()
    if value is None:
        raise missing()
    try:
        return FrozenReport.model_validate_json(value[0])
    except ValueError as error:
        raise ConflictError(
            (diagnostic("报告投影失效，请重新预览", DiagnosticCategory.CONFLICT),)
        ) from error


def evidence(item: CleaningPreviewRow) -> FrozenEvidence:
    """页面投影、服务端执行信封和真实作业编号必须属于同一冻结操作。"""
    try:
        value = _freeze.CODEC.validate_json(str(item.report["evidence"]))
        if value.report != report(item) or value.report.preview_id != str(item.job_id):
            raise ValueError("报告身份或展示计划变化")
    except (ValueError, KeyError) as error:
        raise ConflictError(
            (diagnostic("报告失效，请重新预览", DiagnosticCategory.CONFLICT),)
        ) from error
    return value


def validate(session: Session, preview_id: int, digest: str) -> None:
    """整份报告有可执行任务且尚未生效才允许确认。"""
    from rdp.infra.diagnostics import Diagnostic, DiagnosticCategory, DiagnosticLevel

    if session.scalar(select(JobRow.type_name).where(JobRow.job_id == preview_id)) != PREVIEW:
        raise missing()
    authorized = _execution.authorized(session, preview_id)
    if authorized is None:
        header = session.scalar(
            select(
                func.json_extract(
                    CleaningPreviewRow.report,
                    "$.protocol",
                    "$.projection.digest",
                    "$.confirmation",
                    "$.execution",
                )
            ).where(CleaningPreviewRow.job_id == preview_id)
        )
        if header is None:
            raise missing()
        protocol, current, confirmation, execution = json.loads(header)
        if protocol != PROTOCOL:
            raise missing()
        if current == digest and confirmation is None and execution is None:
            view = projection(session, preview_id)
            if not any(task.executable for task in view.tasks):
                raise JobInputError(invalid_field("preview_id", "至少一个可执行任务").diagnostics)
            return
    raise ConflictError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.CONFLICT,
                stage="确认 G2 报告",
                source="平台",
                objects=(),
                rule="g2.confirm",
                actual="摘要变化或已确认",
                expected="尚未确认的原报告",
                consequence="拒绝执行",
                next_step="重新预览",
            ),
        )
    )


def _decode_sheet_bytes(expected: str, stored: str) -> bytes:
    """读取已落盘或内联 base64 的拼图 PNG 字节，并核验 SHA-256 摘要。"""
    if stored.startswith("file:"):
        disk_path = Path(stored.removeprefix("file:"))
        if not disk_path.is_file():
            raise missing()
        out = disk_path.read_bytes()
    else:
        if len(stored) > 6 * 1024 * 1024:
            raise missing()
        out = base64.b64decode(stored, validate=True)
    if hashlib.sha256(out).hexdigest() != expected:
        raise missing()
    return out


def read_sheet(session: Session, preview_id: int, digest: str, identifier: str) -> bytes:
    """通过主键与 json_extract 定向提取目标拼图映射，避免每次 PNG 请求将数十 MB 报告全量载入内存重校验。"""
    if _SHEET_ID_RE.fullmatch(identifier) is None:
        raise missing()
    extracted = session.scalar(
        select(
            func.json_extract(
                CleaningPreviewRow.report,
                "$.protocol",
                "$.projection.digest",
                f'$.images."{identifier}"',
            )
        )
        .join(JobRow, JobRow.job_id == CleaningPreviewRow.job_id)
        .where(
            CleaningPreviewRow.job_id == preview_id,
            JobRow.type_name == PREVIEW,
        )
    )
    if extracted is None:
        raise missing()
    protocol, current_digest, raw_entry = json.loads(extracted)
    if protocol != PROTOCOL or current_digest != digest or raw_entry is None:
        raise missing()
    try:
        expected, stored = _SHEET_ENTRY.validate_python(raw_entry)
    except ValueError:
        raise missing() from None
    return _decode_sheet_bytes(expected, stored)


def sheet(item: CleaningPreviewRow, digest: str, identifier: str) -> bytes:
    """只从库中复制内容，先检查成员再复算实际字节摘要。"""
    view = report(item)
    if view.digest != digest or not any(
        i.sheet_id == identifier
        for t in view.tasks
        for s in t.subsets
        for e in s.episodes
        for i in e.intervals
    ):
        raise missing()
    images = _SHEET_MAP.validate_python(item.report["images"])
    if identifier not in images:
        raise missing()
    expected, stored = images[identifier]
    return _decode_sheet_bytes(expected, stored)


def _needs_apply_lookup(state: _execution.ExecutionState, check: JobRecord) -> bool:
    """判断已完成但尚未落盘数据集的任务是否还需查询后继入库作业。"""
    if check.ended_at is None or isinstance(state.datasets.get(str(check.job_id)), str):
        return False
    return not (
        retryable(check)
        or not check.progress
        or not check.progress.ingest_check
        or check.progress.ingest_check.report.result == "不通过"
        or (check.summary and check.summary.aborted)
    )


def results(session: Session, job_id: int) -> tuple[TaskResult, ...]:
    """只读取真正获得授权的执行编号；即使载荷相同也不借出其他任务结果。"""
    job = find_job(session, job_id)
    if job.type_name != EXECUTE:
        raise missing()
    state = _execution.read(session, int(str(job.parameters["preview_id"])), job_id)
    tasks: list[TaskResult] = []
    ids = state.children or {}
    target_ids = tuple(
        ids[task.task_key] for task in state.tasks if task.executable and task.task_key in ids
    )
    checks = find_jobs(session, target_ids)
    need_apply_ids = {
        identifier for identifier in target_ids if _needs_apply_lookup(state, checks[identifier])
    }
    latest_applies: dict[int, JobRow] = {}
    if need_apply_ids:
        for apply_row in session.scalars(
            select(JobRow)
            .where(
                JobRow.type_name == APPLY_TYPE,
                JobRow.parameters["preview_job_id"].as_integer().in_(need_apply_ids),
            )
            .order_by(JobRow.job_id.desc())
        ):
            raw_pid = apply_row.parameters.get("preview_job_id")
            if isinstance(raw_pid, (int, str)) and not isinstance(raw_pid, bool):
                try:
                    pid = int(raw_pid)
                except ValueError:
                    continue
                if pid in need_apply_ids and pid not in latest_applies:
                    latest_applies[pid] = apply_row
    for task in state.tasks:
        if not task.executable:
            tasks.append(blocked(task))
        elif task.task_key in ids:
            identifier = ids[task.task_key]
            result = _result(
                state,
                task,
                checks[identifier],
                latest_applies.get(identifier),
            )
            if result:
                tasks.append(result)
    return tuple(tasks)


def blocked(t: TaskPlan | _execution.TaskSummary) -> TaskResult:
    """预阻断任务始终没有执行作业。"""
    return TaskResult(
        task_key=t.task_key,
        status="blocked",
        checks=(),
        ingest_preview_id=None,
        dataset_id=None,
        diagnostics=t.diagnostics,
    )


def recheckable(job: JobRecord) -> bool:
    """仅允许重新检查已经启动、失败或中断的 G2 任务，不在 Web 访问存储。"""
    return (
        job.type_name == TASK
        and job.started_at is not None
        and (
            job.state is JobState.INTERRUPTED
            or (
                job.state is JobState.COMPLETED
                and job.summary is not None
                and job.summary.outcome is JobOutcome.FAILED
            )
        )
    )


def retryable(job: JobRecord) -> bool:
    """冻结预览提供输入，排队时即被取消的 G2 单任务也能重新清洗。"""
    return job.type_name == TASK and (
        job.state in (JobState.CANCELLED, JobState.INTERRUPTED)
        or (
            job.state is JobState.COMPLETED
            and job.summary is not None
            and job.summary.outcome is JobOutcome.FAILED
        )
    )


def _result(
    state: _execution.ExecutionState,
    t: _execution.TaskSummary,
    check: JobRecord,
    apply: JobRow | None,
) -> TaskResult | None:
    """从检查和写入的真实终态读取；排队中的自动入库不报成功。"""
    identifier = check.job_id
    base = TaskResult(
        task_key=t.task_key,
        status="failed",
        checks=state.checks.get(str(identifier), ()),
        ingest_preview_id=str(identifier),
        dataset_id=None,
        diagnostics=(),
    )
    if check.ended_at is None:
        return None
    saved = state.datasets.get(str(identifier))
    if isinstance(saved, str):
        return base.model_copy(update={"status": "ingested", "dataset_id": saved})
    can_retry = retryable(check)
    if (
        can_retry
        or not check.progress
        or not check.progress.ingest_check
        or check.progress.ingest_check.report.result == "不通过"
        or (check.summary and check.summary.aborted)
    ):
        return base.model_copy(
            update={
                "retry_job_id": str(identifier) if can_retry else None,
                "recheck_job_id": str(identifier) if recheckable(check) else None,
                "diagnostics": tuple(d for g in check.diagnostics for d in g.samples)
                or (diagnostic("任务检查失败"),),
            }
        )
    if apply is not None and apply.ended_at is not None:
        return base.model_copy(
            update={"diagnostics": (diagnostic("入库写入失败，请查看作业记录"),)}
        )
    if apply is None and not check.progress.ingest_check.automatic_ready:
        return base.model_copy(update={"status": "awaiting_warning"})
    return None


def store_sheets(
    sheets_dir: Path, preview_id: str, images: dict[str, bytes]
) -> dict[str, tuple[str, str]]:
    """把 G2 预览拼图 PNG 落盘到状态目录，返回 (sha256, file:<path>) 映射。"""
    target_dir = sheets_dir / preview_id
    target_dir.mkdir(parents=True, exist_ok=True)
    stored: dict[str, tuple[str, str]] = {}
    for key, raw in images.items():
        png_path = target_dir / f"{key}.png"
        png_path.write_bytes(raw)
        stored[key] = (hashlib.sha256(raw).hexdigest(), f"file:{png_path}")
    return stored


def save(
    session: Session,
    frozen: FrozenEvidence,
    tool: ToolIdentity,
    images: dict[str, bytes] | dict[str, tuple[str, str]],
    now: datetime,
) -> None:
    """保存冻结报告；支持传入已落盘的 (sha256, file:<path>) 映射或原始字节。"""
    view = frozen.report
    stored_images: dict[str, tuple[str, str]] = {}
    for key, value in images.items():
        if isinstance(value, bytes):
            stored_images[key] = (
                hashlib.sha256(value).hexdigest(),
                base64.b64encode(value).decode("ascii"),
            )
        else:
            stored_images[key] = value
    payload = dict(
        protocol=PROTOCOL,
        projection=view.model_dump(mode="json"),
        evidence=_freeze.CODEC.dump_json(frozen).decode(),
        images=stored_images,
    )
    session.add(
        CleaningPreviewRow(
            job_id=int(view.preview_id),
            dataset_id=view.dataset_id,
            tool_name="agibot2lerobot-2026",
            robot_model="g2a",
            binary_sha256=tool.launcher_sha256,
            config_sha256=tool.config_sha256,
            rules_sha256=tool.rules_sha256,
            report=payload,
            created_at=now,
        )
    )


def task_list(session: Session, dataset_id: str) -> tuple[G2TaskSummary, ...]:
    """按任务稳定排序并累计规范入口中的登记格式及行数。"""
    try:
        rows = _scope.rows(session, dataset_id)
    except ValueError as error:
        raise JobNotFoundError(
            invalid_field("dataset_id", "有规范入口的登记数据集").diagnostics
        ) from error
    groups: dict[str, list[str | None]] = {}
    for entry, relative in rows:
        if key := _scope.key(relative):
            groups.setdefault(key, []).append(entry.format)
    return tuple(
        G2TaskSummary(
            task_key=k,
            label=k.rsplit("/", 1)[-1],
            source_count=len(formats),
            formats=tuple(sorted({f for f in formats if f})),
        )
        for k, formats in sorted(groups.items())
    )


def latest(session: Session, dataset_id: str) -> G2Latest:
    """排队中的意向按关联载荷读取，执行号只取报告库中已经授权的值。"""
    if session.get(DatasetRow, dataset_id) is None:
        raise JobNotFoundError(invalid_field("dataset_id", "已登记数据集").diagnostics)
    previews = (
        select(JobRow.job_id, JobRow.state)
        .where(
            JobRow.type_name == PREVIEW, JobRow.parameters["dataset_id"].as_string() == dataset_id
        )
        .order_by(JobRow.job_id.desc())
        .limit(1)
    )
    newest = session.execute(previews).one_or_none()
    if newest is None:
        return G2Latest(preview_id=None, edit_id=None, confirmation_id=None, execution_id=None)
    preview, state = newest
    execution = _execution.authorized(session, preview)
    if state == JobState.CANCELLED.value and execution is None:
        # 尚未确认的冻结预览也可恢复。只投影主键判断是否已发布，避免读入逐集报告。
        frozen = session.scalar(
            select(CleaningPreviewRow.job_id).where(CleaningPreviewRow.job_id == preview)
        )
        if frozen is None:
            previous = session.scalar(previews.where(JobRow.state != JobState.CANCELLED.value))
            if previous is not None:
                preview = previous
                execution = _execution.authorized(session, preview)

    def last(kind: str) -> str | None:
        found = session.scalar(
            select(JobRow.job_id)
            .where(
                JobRow.type_name == kind, JobRow.parameters["preview_id"].as_integer() == preview
            )
            .order_by(JobRow.job_id.desc())
            .limit(1)
        )
        return str(found) if found is not None else None

    return G2Latest(
        preview_id=str(preview),
        edit_id=last(EDIT),
        confirmation_id=last(CONFIRM),
        execution_id=str(execution) if execution is not None else None,
    )

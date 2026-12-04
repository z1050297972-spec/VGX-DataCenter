"""受管报告的数据库投影与磁盘冻结件发布协调；复用成功清洗报告表并避免旧单型号读取器误用。"""

import fcntl
import hashlib
import json
import os
from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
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


def batch_dataset_id(session: Session, identifier: int) -> str | None:
    """读取本批次此前已创建的共享派生数据集永久编号；首个任务入库前为 None。"""
    row = session.get(CleaningPreviewRow, identifier)
    if row is None:
        return None
    raw = row.report.get("batch_dataset_id")
    return raw if isinstance(raw, str) and raw else None


def ingested_source(
    session: Session, preview_job_id: int, conversion_job_id: int
) -> tuple[str, str] | None:
    """读取某子转换作业在批次派生数据集里已登记的 (dataset_id, source_id)。"""
    row = session.get(CleaningPreviewRow, preview_job_id)
    if row is None:
        return None
    raw_mapping = row.report.get("ingested_sources")
    if not isinstance(raw_mapping, dict):
        return None
    mapping = cast(dict[str, object], raw_mapping)
    raw_item = mapping.get(str(conversion_job_id))
    if not isinstance(raw_item, dict):
        return None
    item = cast(dict[str, object], raw_item)
    dataset_id, source_id = item.get("dataset_id"), item.get("source_id")
    if isinstance(dataset_id, str) and dataset_id and isinstance(source_id, str) and source_id:
        return dataset_id, source_id
    return None


def record_ingested(
    session: Session,
    preview_job_id: int,
    conversion_job_id: int,
    dataset_id: str,
    source_id: str,
) -> None:
    """在入库成功事务内持久化本批次共享派生数据集编号与单任务 source_id 映射。"""
    row = session.get(CleaningPreviewRow, preview_job_id)
    if row is None:
        return
    raw_existing = row.report.get("ingested_sources")
    existing = dict(cast(dict[str, object], raw_existing)) if isinstance(raw_existing, dict) else {}
    existing[str(conversion_job_id)] = {"dataset_id": dataset_id, "source_id": source_id}
    row.report = {
        **row.report,
        "batch_dataset_id": row.report.get("batch_dataset_id") or dataset_id,
        "ingested_sources": existing,
    }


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


@contextmanager
def locked(base: Path) -> Generator[None, None, None]:
    """同一预览的重验、确认与发布共享排他锁，进程退出自动释放。"""
    with (base / ".report.lock").open("ab") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def recover(base: Path, digest: str) -> None:
    """在锁内按已提交的数据库摘要恢复中断的多文件替换；可重复执行。"""
    marker = base / ".publishing"
    if not marker.exists():
        return
    intent = json.loads(marker.read_bytes())
    if digest == intent["old"]:
        # 数据库仍引用旧版本，取消或回滚无需改动任何冻结件。
        return
    if digest != intent["new"]:
        raise ValueError("编辑恢复记录与数据库报告不符")
    stage = base / "work" / f"edit-{int(intent['job'])}"
    # 候选文件保留到发布完成；每次 replace 均可在进程退出后安全重放。
    files = [Path("plans") / f"{_task(task)}.json" for task in intent["tasks"]]
    for relative in [*files, Path("manifest.jsonl"), Path("report.json")]:
        temp = stage / "publish.tmp"
        temp.unlink(missing_ok=True)
        os.link(stage / relative, temp)
        temp.replace(base / relative)
    marker.unlink()


def finish_confirmation(base: Path, digest: str) -> None:
    """只在数据库确认已提交且持锁时发布标记，也能补全提交后进程退出的窗口。"""
    mark = base / "confirmed"
    if not mark.exists():
        pending = base / f"confirm-{digest}.pending"
        if not pending.is_file() or pending.is_symlink() or pending.read_text() != digest:
            raise ValueError("没有对应冻结摘要的确认凭据")
        pending.replace(mark)
    if mark.is_symlink() or mark.read_text() != digest:
        raise ValueError("已确认标记与报告摘要不符")


def _task(value: str) -> str:
    """仅接受原始十进制组件，保留合法的前导零。"""
    if not value.isascii() or not value.isdecimal():
        raise ValueError("编辑恢复记录含无效任务号")
    return value

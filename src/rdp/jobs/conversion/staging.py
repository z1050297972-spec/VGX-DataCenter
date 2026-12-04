"""转换暂存的数据库投影；Web 只读作业及本机提交记录，worker 删除前再次核对。

复用已有作业与 M1 永久提交记录，不另建容易与导航事务失步的入库状态表。
"""

from collections.abc import Collection
from typing import Literal

from pydantic import BaseModel, TypeAdapter
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from rdp.infra.db.connection import session_scope
from rdp.infra.state import StatePaths
from rdp.jobs.conversion.check_models import CheckReport
from rdp.jobs.conversion.ingest_models import APPLY_TYPE, CHECK_TYPE, DELETE_TYPE
from rdp.jobs.datasets.models import DatasetRow
from rdp.jobs.downloads._ingest_access import committed
from rdp.jobs.models import JobRow
from rdp.jobs.types import JobProgress

# 每页50项只读取本页关联作业；编号游标避免新转换插入时翻页重复。
STAGING_PAGE_SIZE = 50
_PROGRESS_ADAPTER = TypeAdapter(JobProgress)
# ASCII '_' (0x5F) 的下一个字符为 '`' (0x60)，闭开区间可命中 ix_jobs_type_id 索引范围扫描。
_CONVERT_PREFIX_LOWER = "convert_"
_CONVERT_PREFIX_UPPER = "convert`"


class StagingItem(BaseModel):
    """转换及其最新检查、入库状态；大小是最近一次worker检查时的字节数。"""

    job_id: str
    input_dataset: str
    tool: str
    output_format: str
    size_bytes: int | None
    check: CheckReport | None
    status: Literal["待检查", "待确认", "已入库", "不通过", "失败"]
    in_use: bool
    deleted: bool


class StagingPage(BaseModel):
    """按转换编号倒序的暂存页，next_before为空表示已到底。"""

    items: tuple[StagingItem, ...]
    next_before: str | None


def _param_int(parameters: dict[str, object], key: str) -> int | None:
    """提取作业参数中的整数引用，兼容整数与十进制字符串表示。"""
    value = parameters.get(key)
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


def related_batch(session: Session, identifiers: Collection[int]) -> dict[int, tuple[JobRow, ...]]:
    """按转换编号集合批量查询关联的检查、复验、删除与入库作业，命中 ix_jobs_type_id 避免逐条全表扫描。"""
    targets = tuple(dict.fromkeys(identifiers))
    if not targets:
        return {}
    grouped: dict[int, dict[int, JobRow]] = {identifier: {} for identifier in targets}
    preview_owners: dict[int, set[int]] = {}
    direct_rows = session.scalars(
        select(JobRow)
        .where(
            (
                JobRow.type_name.in_((CHECK_TYPE, DELETE_TYPE))
                & JobRow.parameters["conversion_job_id"].as_integer().in_(targets)
            )
            | (
                (JobRow.type_name == "agibot_g2_task")
                & JobRow.parameters["reuse_staging_from"].as_integer().in_(targets)
            )
        )
        .order_by(JobRow.job_id)
    )
    for row in direct_rows:
        if row.type_name in (CHECK_TYPE, DELETE_TYPE):
            owner = _param_int(row.parameters, "conversion_job_id")
            if owner in grouped:
                grouped[owner][row.job_id] = row
                if row.type_name == CHECK_TYPE:
                    preview_owners.setdefault(row.job_id, set()).add(owner)
        elif row.type_name == "agibot_g2_task":
            # 恢复用的还是原目录；恢复和后继入库都应被删除作业视为该目录正在使用。
            owner = _param_int(row.parameters, "reuse_staging_from")
            if owner in grouped:
                grouped[owner][row.job_id] = row
                preview_owners.setdefault(row.job_id, set()).add(owner)
    if preview_owners:
        apply_rows = session.scalars(
            select(JobRow)
            .where(
                JobRow.type_name == APPLY_TYPE,
                JobRow.parameters["preview_job_id"].as_integer().in_(preview_owners),
            )
            .order_by(JobRow.job_id)
        )
        for row in apply_rows:
            preview_id = _param_int(row.parameters, "preview_job_id")
            if preview_id is not None:
                for owner in preview_owners.get(preview_id, ()):
                    grouped[owner][row.job_id] = row
    return {
        identifier: tuple(grouped[identifier][jid] for jid in sorted(grouped[identifier]))
        for identifier in targets
    }


def related(session: Session, identifier: int) -> tuple[JobRow, ...]:
    """读取转换的检查、删除及由检查产生的入库作业，用于展示和执行前核对。

    Args:
        session: 调用方管理的只读数据库事务。
        identifier: 正整数转换编号。

    Returns:
        编号升序的关联作业行，仅在当前事务使用。

    Raises:
        ExternalError: 数据库不可用，由会话边界转换。

    Side Effects:
        只读作业表，无存储访问。

    Time Semantics:
        当前事务快照，不等待关联作业完成。
    """
    return related_batch(session, (identifier,)).get(identifier, ())


def _build_item(
    paths: StatePaths, row: JobRow, jobs: tuple[JobRow, ...], dataset_name: str | None
) -> StagingItem:
    """用已预取的关联作业和数据集名称组装单条暂存展示项。"""
    checks = [job for job in jobs if job.type_name == CHECK_TYPE and job.progress is not None]
    progress = _PROGRESS_ADAPTER.validate_python(checks[-1].progress) if checks else None
    result = progress.ingest_check if progress else None
    applied = any(job.type_name == APPLY_TYPE and committed(paths, job.job_id) for job in jobs)
    deleted = any(job.type_name == DELETE_TYPE and job.outcome == "succeeded" for job in jobs)
    active = {"queued", "running", "cancelling"}
    busy = row.state in active or any(
        job.state in active for job in jobs if job.type_name != DELETE_TYPE
    )
    fallback_id = str(row.parameters["dataset_id"])
    status = _status(row, result.report if result else None, applied)
    return StagingItem(
        job_id=str(row.job_id),
        input_dataset=dataset_name if dataset_name is not None else fallback_id,
        tool=row.type_name.removeprefix("convert_"),
        output_format=str(row.parameters.get("output_format", "")),
        size_bytes=result.size_bytes if result else None,
        check=result.report if result else None,
        status=status,
        in_use=busy,
        deleted=deleted,
    )


def item(session: Session, paths: StatePaths, row: JobRow) -> StagingItem:
    """将转换与后继作业合成展示状态，永久导航提交事实优先于作业收尾状态。

    Args:
        session: 当前只读事务。
        paths: 本机状态目录，不包含任意存储根访问能力。
        row: 当前转换作业行。

    Returns:
        展示行；in_use防止在活跃转换、检查或入库期间删除。

    Raises:
        ExternalError: 数据库或永久提交记录读取失败。

    Side Effects:
        只读数据库和本机M1变更记录。

    Time Semantics:
        返回当前快照；删除执行时必须在暂存锁内重新读取。
    """
    jobs = related(session, row.job_id)
    dataset_name = session.scalar(
        select(DatasetRow.name).where(DatasetRow.dataset_id == str(row.parameters["dataset_id"]))
    )
    return _build_item(paths, row, jobs, dataset_name)


def _status(
    row: JobRow, report: CheckReport | None, applied: bool
) -> Literal["待检查", "待确认", "已入库", "不通过", "失败"]:
    """已提交优先；警告和通过但未入库都保留人工入口。"""
    if applied:
        return "已入库"
    if row.state in ("cancelled", "interrupted") or row.outcome == "failed":
        return "失败"
    if report is None:
        return "待检查"
    return "不通过" if report.result == "不通过" else "待确认"


def read_staging(engine: Engine, paths: StatePaths, before: int | None) -> StagingPage:
    """按游标读取转换暂存列表，删除成功的条目不再显示。

    Args:
        engine: 受管数据库引擎。
        paths: 本机平台状态目录。
        before: 可选正整数上界，首次读取为None。

    Returns:
        至多50条转换及下一页游标；已入库记录保留但不可删除。

    Raises:
        ExternalError: 数据库或提交记录不可读。

    Side Effects:
        无写入；不枚举存储根，不创建扫描作业。

    Time Semantics:
        当前请求快照；大小和报告沿用最近worker检查，不宣称实时文件统计。
    """
    with session_scope(engine, read_only=True) as session:
        query = select(JobRow).where(
            JobRow.type_name >= _CONVERT_PREFIX_LOWER,
            JobRow.type_name < _CONVERT_PREFIX_UPPER,
        )
        if before is not None:
            query = query.where(JobRow.job_id < before)
        rows = tuple(session.scalars(query.order_by(JobRow.job_id.desc()).limit(STAGING_PAGE_SIZE)))
        if not rows:
            return StagingPage(items=(), next_before=None)
        related_map = related_batch(session, tuple(row.job_id for row in rows))
        dataset_ids = {
            str(row.parameters["dataset_id"]) for row in rows if "dataset_id" in row.parameters
        }
        dataset_names = (
            {
                dataset_id: name
                for dataset_id, name in session.execute(
                    select(DatasetRow.dataset_id, DatasetRow.name).where(
                        DatasetRow.dataset_id.in_(dataset_ids)
                    )
                )
            }
            if dataset_ids
            else {}
        )
        items = tuple(
            _build_item(
                paths,
                row,
                related_map.get(row.job_id, ()),
                dataset_names.get(str(row.parameters["dataset_id"])),
            )
            for row in rows
        )
        return StagingPage(
            items=tuple(value for value in items if not value.deleted),
            next_before=str(rows[-1].job_id) if len(rows) == STAGING_PAGE_SIZE else None,
        )

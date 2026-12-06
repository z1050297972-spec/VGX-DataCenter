"""存储根一键扫描与同步的 Web 侧领域服务（只读与作业提交，Platform v2 F1）。

严禁导入 rdp.jobs.storage_sync.apply 或任何导航层写入执行模块，保证 Web 进程只具备
查询报告与提交管理员作业的能力，不持有写导航层或扫描数据盘的能力。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from sqlalchemy import Engine, select

from rdp.accounts.service import authorize_job_actor
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import InputError
from rdp.infra.state import StatePaths
from rdp.jobs.errors import JobNotFoundError
from rdp.jobs.models import JobRow
from rdp.jobs.navwrite.errors import nav_input_error
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.service import JobRequest, JobService
from rdp.jobs.storage_sync.models import (
    STORAGE_SYNC_APPLY_TYPE,
    STORAGE_SYNC_SCAN_TYPE,
    SYNC_REPORT_RETENTION_DAYS,
    ApplyItemSelection,
    StorageSyncApplyParams,
    StorageSyncPreviewReport,
    StorageSyncScanParams,
)
from rdp.jobs.storage_sync.store import read_scan_report
from rdp.jobs.types import JobRecord, JobState
from rdp.storage_access.provider import StorageRootProvider

_RULE = "STORAGE_SYNC"


@dataclass(frozen=True)
class StorageSyncScanView:
    """返回给 HTTP API 的单次扫描作业状态与可选预览报告组合视图。"""

    job: JobRecord | None
    report: StorageSyncPreviewReport | None
    report_available: bool
    report_error: str | None = None


def submit_storage_sync_scan(
    jobs: JobService,
    request: JobRequest,
    params: StorageSyncScanParams,
) -> JobRecord:
    """管理员提交存储根一键扫描作业；若指定 root_names 则先核对均已登记。"""
    if params.root_names is not None:
        provider = StorageRootProvider(jobs.engine)
        with session_scope(jobs.engine, read_only=True) as session:
            authorize_job_actor(session, request.identity, now=request.now, admin=True)
            snapshot = provider.snapshot(session)
            for name in params.root_names:
                if snapshot.get(name) is None:
                    raise nav_input_error(
                        _RULE,
                        f"指定的存储根未登记：{name}",
                        objects=(("storage_root", name),),
                    )
    payload: dict[str, object] = {}
    if params.root_names is not None:
        payload["root_names"] = list(params.root_names)
    return jobs.submit(request, STORAGE_SYNC_SCAN_TYPE, payload)


def get_latest_storage_sync_scan(
    jobs: JobService,
    paths: StatePaths,
    request: JobRequest,
) -> StorageSyncScanView:
    """管理员查询最近一次存储根扫描作业的状态、进度与预览报告。"""
    with session_scope(jobs.engine, read_only=True) as session:
        authorize_job_actor(session, request.identity, now=request.now, admin=True)
        latest_id = session.scalar(
            select(JobRow.job_id)
            .where(JobRow.type_name == STORAGE_SYNC_SCAN_TYPE)
            .order_by(JobRow.job_id.desc())
            .limit(1)
        )
    if latest_id is None:
        return StorageSyncScanView(job=None, report=None, report_available=False, report_error=None)
    return get_storage_sync_scan(jobs, paths, request, latest_id)


def get_storage_sync_scan(
    jobs: JobService,
    paths: StatePaths,
    request: JobRequest,
    job_id: int,
) -> StorageSyncScanView:
    """管理员按 job_id 查询指定存储根扫描作业的状态、进度与预览报告。"""
    with session_scope(jobs.engine, read_only=True) as session:
        authorize_job_actor(session, request.identity, now=request.now, admin=True)
    record = jobs.get(request, job_id)
    if record.type_name != STORAGE_SYNC_SCAN_TYPE:
        raise nav_input_error(
            _RULE,
            "指定作业不是存储根扫描作业",
            objects=(("job_id", str(job_id)), ("type_name", record.type_name)),
        )
    if (
        record.state is not JobState.COMPLETED
        or record.summary is None
        or record.summary.outcome not in (JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS)
    ):
        return StorageSyncScanView(
            job=record, report=None, report_available=False, report_error=None
        )
    try:
        report = read_scan_report(paths, record.job_id)
    except InputError as error:
        detail = error.diagnostics[0].actual if error.diagnostics else "扫描报告不可用"
        return StorageSyncScanView(
            job=record, report=None, report_available=False, report_error=detail
        )
    return StorageSyncScanView(job=record, report=report, report_available=True, report_error=None)


def submit_storage_sync_apply(
    jobs: JobService,
    paths: StatePaths,
    request: JobRequest,
    params: StorageSyncApplyParams,
    *,
    nav_root: Path | None = None,
) -> JobRecord:
    """管理员校验扫描报告有效性及勾选项后提交 storage_sync_apply 作业。"""
    with session_scope(jobs.engine, read_only=True) as session:
        authorize_job_actor(session, request.identity, now=request.now, admin=True)
    try:
        scan_job = jobs.get(request, params.scan_job_id)
    except JobNotFoundError as error:
        raise nav_input_error(
            _RULE,
            "指定的扫描作业不存在",
            objects=(("scan_job_id", str(params.scan_job_id)),),
        ) from error
    if (
        scan_job.type_name != STORAGE_SYNC_SCAN_TYPE
        or scan_job.state is not JobState.COMPLETED
        or scan_job.summary is None
        or scan_job.summary.outcome
        not in (JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS)
    ):
        raise nav_input_error(
            _RULE,
            "扫描作业尚未成功完成，无法提交同步应用",
            objects=(("scan_job_id", str(params.scan_job_id)),),
        )
    report = read_scan_report(paths, params.scan_job_id)
    if nav_root is not None and report.nav_root != str(nav_root):
        raise nav_input_error(
            _RULE,
            "扫描报告属于另一个导航根，拒绝提交应用",
            objects=(("scan_job_id", str(params.scan_job_id)),),
        )
    if max(timedelta(), request.now - report.created_at) > timedelta(
        days=SYNC_REPORT_RETENTION_DAYS
    ):
        raise nav_input_error(
            _RULE,
            "扫描报告已超过保留期，请重新发起扫描",
            objects=(("scan_job_id", str(params.scan_job_id)),),
        )
    _validate_items_exist(report, params.items)
    return jobs.submit(
        request,
        STORAGE_SYNC_APPLY_TYPE,
        params.model_dump(mode="json", exclude_none=True),
    )


def _validate_items_exist(
    report: StorageSyncPreviewReport, items: tuple[ApplyItemSelection, ...]
) -> None:
    """确认每一条勾选 (item_id, kind) 均归属该扫描报告的对应分组。"""
    buckets: dict[str, set[str]] = {
        "new_dataset": {item.item_id for item in report.new_datasets},
        "rename_or_replacement": {item.item_id for item in report.renames_or_replacements},
        "existing_update": {item.item_id for item in report.existing_updates},
        "suspected_removal": {item.item_id for item in report.suspected_removals},
        "path_migration": {item.item_id for item in report.path_migrations},
        "unregistered_nav_entry": {
            item.item_id for item in (report.unregistered_nav_entries or ())
        },
    }
    for selection in items:
        if selection.item_id not in buckets[selection.kind]:
            raise nav_input_error(
                _RULE,
                f"勾选项在扫描报告中不存在或分类不符：{selection.item_id}",
                objects=(("item_id", selection.item_id), ("kind", selection.kind)),
            )


def ensure_storage_sync_engine(engine: Engine | None) -> Engine:
    """供测试和装配核对受管引擎非空。"""
    if engine is None:
        raise nav_input_error(_RULE, "数据库未启用")
    return engine

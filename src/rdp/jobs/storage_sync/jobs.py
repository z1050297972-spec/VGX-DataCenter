"""存储根一键扫描与动态同步作业类型登记（领域层，Platform v2 F1）。

登记两个仅管理员可提交的作业类型：
- `storage_sync_scan`（RecoveryMode.RESTART，只读，不持导航写锁）
- `storage_sync_apply`（RecoveryMode.INTERRUPT，writes_navigation=True，经跨进程写锁与 nav-journal 原子写入）
"""

from __future__ import annotations

from functools import partial

from rdp.accounts.types import Role
from rdp.infra.diagnostics import DefectError
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.policy import JOB_TEXT_MAX_CHARS
from rdp.jobs.registry import JobDefinition
from rdp.jobs.storage_sync.apply import execute_storage_sync_apply
from rdp.jobs.storage_sync.models import (
    STORAGE_SYNC_APPLY_NAME,
    STORAGE_SYNC_APPLY_TYPE,
    STORAGE_SYNC_SCAN_NAME,
    STORAGE_SYNC_SCAN_TYPE,
    StorageSyncApplyParams,
    StorageSyncScanParams,
)
from rdp.jobs.storage_sync.scanner import scan_storage_roots
from rdp.jobs.storage_sync.store import write_scan_report
from rdp.jobs.types import ExecutionMode, JobProgress, RecoveryMode


def build_storage_sync_definitions(
    dependencies: NavWriteDependencies | None,
) -> tuple[JobDefinition, ...]:
    """构造存储同步扫描与应用两个管理员作业定义，供 production_registry 登记。

    Web 侧传 None（仅用于参数模型校验与权限声明）；Worker 侧传入完整 NavWriteDependencies。
    """
    if dependencies is not None and not dependencies.rescan.nav_root.is_absolute():
        raise DefectError()
    return (
        JobDefinition(
            STORAGE_SYNC_SCAN_TYPE,
            STORAGE_SYNC_SCAN_NAME,
            StorageSyncScanParams,
            RecoveryMode.RESTART,
            partial(_execute_scan, dependencies),
            writes_navigation=False,
            submission_role=Role.ADMINISTRATOR,
        ),
        JobDefinition(
            STORAGE_SYNC_APPLY_TYPE,
            STORAGE_SYNC_APPLY_NAME,
            StorageSyncApplyParams,
            RecoveryMode.INTERRUPT,
            partial(_execute_apply, dependencies),
            writes_navigation=True,
            submission_role=Role.ADMINISTRATOR,
        ),
    )


def _execute_scan(dependencies: NavWriteDependencies | None, context: ExecutionContext) -> None:
    """执行只读存储根扫描并将结构化预览报告持久化到状态目录。"""
    if (
        dependencies is None
        or not isinstance(context.parameters, StorageSyncScanParams)
        or context.mode not in {ExecutionMode.FRESH, ExecutionMode.RESTART}
    ):
        raise DefectError()
    context.reporter.check_cancelled()
    context.reporter.report(
        JobProgress(
            stage_index=1,
            stage_count=3,
            stage_name="核对存储根在线状态与既有导航层数据集",
            done=0,
            total=1,
            unit="阶段",
            total_items=0,
            failed_items=0,
            warning_count=0,
        )
    )

    max_total_items = 0

    def _report_progress(
        stage_index: int, done: int, total: int, unit: str, stage_name: str
    ) -> None:
        nonlocal max_total_items
        safe_total = max(1, done, total)
        # progress._validate_advance 要求跨阶段 total_items 单调不减。
        max_total_items = max(max_total_items, safe_total)
        clamped_name = (stage_name.strip() or "扫描中")[:JOB_TEXT_MAX_CHARS]
        clamped_unit = (unit.strip() or "项")[:JOB_TEXT_MAX_CHARS]
        context.reporter.report(
            JobProgress(
                stage_index=stage_index,
                stage_count=3,
                stage_name=clamped_name,
                done=done,
                total=safe_total,
                unit=clamped_unit,
                total_items=max_total_items,
                failed_items=0,
                warning_count=0,
            )
        )

    report = scan_storage_roots(
        dependencies.rescan,
        context.parameters,
        scan_job_id=context.job_id,
        now=context.clock.now(),
        checkpoint=context.reporter.check_cancelled,
        on_progress=_report_progress,
    )
    context.reporter.check_cancelled()
    write_scan_report(dependencies.paths, report)
    summary = report.summary
    total_findings = (
        summary.new_dataset_count
        + summary.rename_count
        + summary.existing_update_count
        + summary.suspected_removal_count
        + summary.path_migration_count
    )
    warning_count = (
        summary.offline_root_count + summary.permission_denied_count + summary.incomplete_count
    )
    context.reporter.report(
        JobProgress(
            stage_index=3,
            stage_count=3,
            stage_name=(
                f"扫描完成：{summary.new_dataset_count} 新增、"
                f"{summary.rename_count} 改名、{summary.existing_update_count} 更新、"
                f"{summary.path_migration_count} 迁移、{summary.suspected_removal_count} 疑似移除"
            )[:JOB_TEXT_MAX_CHARS],
            done=1,
            total=1,
            unit="阶段",
            total_items=max(1, max_total_items, total_findings),
            failed_items=0,
            warning_count=warning_count,
        )
    )


def _execute_apply(dependencies: NavWriteDependencies | None, context: ExecutionContext) -> None:
    """执行管理员确认的存储同步写入作业（仅 FRESH 模式，中断后按写入日志自动回滚）。"""
    if (
        dependencies is None
        or not isinstance(context.parameters, StorageSyncApplyParams)
        or context.mode is not ExecutionMode.FRESH
    ):
        raise DefectError()
    execute_storage_sync_apply(context, dependencies, context.parameters)

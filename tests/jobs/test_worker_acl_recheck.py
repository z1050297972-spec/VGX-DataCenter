"""Worker 领取执行前存储根 ACL 与账号状态二次复验测试。

验证排队后撤权、账号停用、管理员降级以及级联预览撤权均在执行函数与磁盘探测之前被结构化五段诊断拦截，
同时验证系统定时作业与管理员作业不受普通成员 ACL 限制。
"""

from __future__ import annotations

import time
from datetime import timedelta
from pathlib import Path
from threading import Event, Lock

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine

from rdp.accounts.models import AccountRow
from rdp.accounts.types import Role
from rdp.infra.actors import SYSTEM_ACTOR
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import DiagnosticCategory, DiagnosticLevel
from rdp.infra.state import StatePaths
from rdp.jobs.datasets.models import DatasetRow, DatasetScanRow, EntryRow, LinkRow
from rdp.jobs.execution import (
    ExecutionContext,
    ExecutionWork,
    ExecutorDependencies,
    execute_job,
)
from rdp.jobs.models import JobRow
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.progress import ExecutionMonitor, ExecutionSignals
from rdp.jobs.records import claim_job
from rdp.jobs.registry import JobDefinition, JobRegistry
from rdp.jobs.types import ExecutionMode, JobClock, JobState, RecoveryMode
from rdp.storage_access.acl import set_account_permissions
from rdp.storage_access.models import (
    StoragePermission,
    StorageRootPermissionRow,
    StorageRootRow,
    StorageUsageKind,
)
from tests.accounts.accounts_support import model_row
from tests.jobs.jobs_storage_support import NOW, job_database
from tests.jobs.scheduling.jobs_scheduling_support import claim_fixture, resources_fixture

T1 = NOW
T2 = NOW + timedelta(minutes=1)


class _DownloadLikeParameters(BaseModel):
    """用于测试 Worker 执行前写权限复验的最小下载参数模型。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    storage_root: str = Field(min_length=1)


class _DatasetLikeParameters(BaseModel):
    """用于测试 Worker 执行前数据集可见性复验的最小参数模型。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    dataset_id: str = Field(min_length=1)


class _ApplyLikeParameters(BaseModel):
    """用于测试 nav_write_apply 级联追查预览作业 ACL 复验的参数模型。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    preview_job_id: int = Field(strict=True, ge=1)


def _seed_accounts_and_roots(engine: Engine) -> None:
    """初始化管理员、成员、两个动态存储根（root_pub/root_work）以及两个索引数据集。"""
    with session_scope(engine) as session:
        session.add_all(
            [
                model_row("admin", account_id=1, role="administrator", display_name="管理员"),
                model_row("member", account_id=2, role="member", display_name="成员"),
                StorageRootRow(
                    name="root_pub",
                    path="/srv/fake_storage/pub",
                    writable=False,
                    usage_kind=StorageUsageKind.DATASET.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=T1,
                    updated_at=T1,
                ),
                StorageRootRow(
                    name="root_work",
                    path="/srv/fake_storage/work",
                    writable=True,
                    usage_kind=StorageUsageKind.MIXED.value,
                    default_member_permission=StoragePermission.NONE.value,
                    created_at=T1,
                    updated_at=T1,
                ),
            ]
        )
        session.flush()
        session.add_all(
            [
                StorageRootPermissionRow(
                    account_id=2,
                    storage_root_name="root_pub",
                    permission=StoragePermission.READ.value,
                    updated_at=T1,
                    updated_by_account_id=1,
                ),
                StorageRootPermissionRow(
                    account_id=2,
                    storage_root_name="root_work",
                    permission=StoragePermission.READ_WRITE.value,
                    updated_at=T1,
                    updated_by_account_id=1,
                ),
            ]
        )
        session.add(
            DatasetScanRow(
                scan_id=1,
                job_id=None,
                scope="all",
                requested_dataset_id=None,
                started_at=T1,
                navigation_finished_at=T1,
                committed_at=T1,
                navigation_elapsed_s=0.1,
                lock_held_s=0.05,
                storage_stage="completed",
                is_current=True,
            )
        )
        session.flush()
        session.add(
            DatasetRow(
                dataset_id="ds-pub",
                name="ds_pub",
                canonical_entry_path="数据集/ds_pub",
                scan_id=1,
                fingerprint={},
                data_origin="real",
            )
        )
        session.flush()
        session.add(
            EntryRow(
                path="数据集/ds_pub",
                dataset_id="ds-pub",
                scan_id=1,
                view="dataset",
                format=None,
                version=None,
                name="ds_pub",
                dataset_roots=["/srv/fake_storage/pub/ds_pub"],
                provenance_present=False,
                fingerprint={},
            )
        )
        session.flush()
        session.add(
            LinkRow(
                entry_path="数据集/ds_pub",
                ordinal=0,
                name="data",
                source_path="/srv/fake_storage/pub/ds_pub/raw",
                source_type="directory",
                derived_entry_path="数据集/ds_pub/data",
                observed_target="/srv/fake_storage/pub/ds_pub/raw",
                storage_root_name="root_pub",
                status="available",
                checked_at=T1,
            )
        )


def _insert_queued_job(
    engine: Engine,
    *,
    job_id: int,
    type_name: str,
    display_name: str,
    parameters: dict[str, object],
    submitter_id: int | None,
    submitter_name: str,
) -> None:
    """写入一条待领取作业记录，模拟入队后等待 Worker 领取的场景。"""
    with session_scope(engine) as session:
        session.add(
            JobRow(
                job_id=job_id,
                type_name=type_name,
                display_name=display_name,
                parameters=parameters,
                submitter_id=submitter_id,
                submitter_name=submitter_name,
                submitted_at=T1,
                resubmitted_from=None,
                state=JobState.QUEUED.value,
                recovery_mode=RecoveryMode.INTERRUPT.value,
                recovery_count=0,
                started_at=None,
                ended_at=None,
                outcome=None,
                total_items=0,
                failed_items=0,
                warning_count=0,
                aborted=False,
                progress=None,
                progress_at=None,
                elapsed_s=0.0,
                artifacts=[],
                log_path=None,
                diagnostics=[],
                summary=None,
                tool_exit_code=None,
            )
        )


def _run_claimed_job(engine: Engine, paths: StatePaths, registry: JobRegistry, job_id: int):
    """通过真实 claim_job 与 execute_job 执行单条作业并返回最终 JobRecord。"""
    with session_scope(engine) as session:
        record = claim_job(session, job_id, now=T2, paths=paths, gpu_index=None)
    signals = ExecutionSignals(Event(), Event(), ExecutionMonitor([], None, Lock()))
    dependencies = ExecutorDependencies(
        engine,
        registry,
        paths,
        JobClock(lambda: T2, time.monotonic),
        resources=resources_fixture(registry),
        storage=None,
    )
    work = ExecutionWork(
        record, ExecutionMode.FRESH, None, claim=claim_fixture(record, dependencies)
    )
    try:
        return execute_job(work, dependencies, signals)
    finally:
        if dependencies.resources is not None:
            for claim in dependencies.resources.pool.claims():
                dependencies.resources.pool.release(claim)


def test_worker_blocks_member_job_when_permission_revoked_after_queueing(tmp_path: Path) -> None:
    """契约：成员入队后被管理员降权/撤权，Worker 执行前以结构化五段诊断失败终止且绝不调用 execute。"""
    executed: list[int] = []

    def _run(context: ExecutionContext) -> None:
        executed.append(context.job_id)

    with job_database(tmp_path) as (engine, paths):
        _seed_accounts_and_roots(engine)
        registry = JobRegistry()
        registry.register(
            JobDefinition(
                "download",
                "下载",
                _DownloadLikeParameters,
                RecoveryMode.INTERRUPT,
                _run,
                submission_role=Role.MEMBER,
            )
        )
        _insert_queued_job(
            engine,
            job_id=101,
            type_name="download",
            display_name="下载",
            parameters={"storage_root": "root_work"},
            submitter_id=2,
            submitter_name="成员",
        )
        # 排队后管理员将成员对 root_work 由 read_write 降为 read。
        with session_scope(engine) as session:
            set_account_permissions(
                session,
                account_id=2,
                permissions={"root_work": StoragePermission.READ},
                updated_by_account_id=1,
                now=T2,
            )

        result = _run_claimed_job(engine, paths, registry, 101)
        assert executed == []
        assert result is not None
        assert result.state is JobState.COMPLETED
        assert result.summary is not None
        assert result.summary.outcome is JobOutcome.FAILED
        assert result.summary.aborted is True
        samples = [sample for group in result.diagnostics for sample in group.samples]
        assert any(
            sample.rule == "WORKER_ACL_RECHECK"
            and sample.stage == "作业执行前权限复验"
            and sample.category is DiagnosticCategory.INPUT
            and sample.level is DiagnosticLevel.ERROR
            and "root_work" in sample.actual
            for sample in samples
        )


def test_worker_blocks_member_job_when_account_disabled_after_queueing(tmp_path: Path) -> None:
    """契约：成员入队后账号被停用，Worker 执行前拦截终止且不执行业务逻辑。"""
    executed: list[int] = []

    def _run(context: ExecutionContext) -> None:
        executed.append(context.job_id)

    with job_database(tmp_path) as (engine, paths):
        _seed_accounts_and_roots(engine)
        registry = JobRegistry()
        registry.register(
            JobDefinition(
                "download",
                "下载",
                _DownloadLikeParameters,
                RecoveryMode.INTERRUPT,
                _run,
                submission_role=Role.MEMBER,
            )
        )
        _insert_queued_job(
            engine,
            job_id=102,
            type_name="download",
            display_name="下载",
            parameters={"storage_root": "root_work"},
            submitter_id=2,
            submitter_name="成员",
        )
        with session_scope(engine) as session:
            account = session.get(AccountRow, 2)
            assert account is not None
            account.status = "disabled"

        result = _run_claimed_job(engine, paths, registry, 102)
        assert executed == []
        assert result is not None
        assert result.summary is not None and result.summary.outcome is JobOutcome.FAILED
        samples = [sample for group in result.diagnostics for sample in group.samples]
        assert any(
            sample.rule == "WORKER_ACL_RECHECK" and "停用" in sample.actual for sample in samples
        )


def test_worker_blocks_demoted_admin_running_admin_only_job(tmp_path: Path) -> None:
    """契约：管理员提交管理员专用作业后在执行前被降级为普通成员，Worker 执行前拦截。"""
    executed: list[int] = []

    def _run(context: ExecutionContext) -> None:
        executed.append(context.job_id)

    with job_database(tmp_path) as (engine, paths):
        _seed_accounts_and_roots(engine)
        registry = JobRegistry()
        registry.register(
            JobDefinition(
                "download_staging_delete",
                "删除下载暂存",
                _DownloadLikeParameters,
                RecoveryMode.INTERRUPT,
                _run,
                submission_role=Role.ADMINISTRATOR,
                writes_navigation=False,
            )
        )
        _insert_queued_job(
            engine,
            job_id=103,
            type_name="download_staging_delete",
            display_name="删除下载暂存",
            parameters={"storage_root": "root_work"},
            submitter_id=1,
            submitter_name="管理员",
        )
        with session_scope(engine) as session:
            admin = session.get(AccountRow, 1)
            assert admin is not None
            admin.role = "member"

        result = _run_claimed_job(engine, paths, registry, 103)
        assert executed == []
        assert result is not None
        assert result.summary is not None and result.summary.outcome is JobOutcome.FAILED
        samples = [sample for group in result.diagnostics for sample in group.samples]
        assert any(
            sample.rule == "WORKER_ACL_RECHECK" and "普通成员" in sample.actual
            for sample in samples
        )


def test_worker_blocks_chained_nav_write_apply_when_preview_dataset_revoked(tmp_path: Path) -> None:
    """契约：nav_write_apply 通过 preview_job_id 级联追查目标数据集，撤权后 Worker 执行前拦截。"""
    executed: list[int] = []

    def _run(context: ExecutionContext) -> None:
        executed.append(context.job_id)

    with job_database(tmp_path) as (engine, paths):
        _seed_accounts_and_roots(engine)
        registry = JobRegistry()
        registry.register(
            JobDefinition(
                "nav_fields_preview",
                "预览编辑字段",
                _DatasetLikeParameters,
                RecoveryMode.INTERRUPT,
                _run,
                submission_role=Role.MEMBER,
            )
        )
        registry.register(
            JobDefinition(
                "nav_write_apply",
                "写导航层",
                _ApplyLikeParameters,
                RecoveryMode.INTERRUPT,
                _run,
                submission_role=Role.ADMINISTRATOR,
                writes_navigation=True,
            )
        )
        _insert_queued_job(
            engine,
            job_id=200,
            type_name="nav_fields_preview",
            display_name="预览编辑字段",
            parameters={"dataset_id": "ds-pub"},
            submitter_id=2,
            submitter_name="成员",
        )
        _insert_queued_job(
            engine,
            job_id=201,
            type_name="nav_write_apply",
            display_name="写导航层",
            parameters={"preview_job_id": 200},
            submitter_id=2,
            submitter_name="成员",
        )
        # 撤销成员对 root_pub 的读权限。
        with session_scope(engine) as session:
            set_account_permissions(
                session,
                account_id=2,
                permissions={"root_pub": StoragePermission.NONE},
                updated_by_account_id=1,
                now=T2,
            )

        result = _run_claimed_job(engine, paths, registry, 201)
        assert executed == []
        assert result is not None
        assert result.summary is not None and result.summary.outcome is JobOutcome.FAILED
        samples = [sample for group in result.diagnostics for sample in group.samples]
        assert any(
            sample.rule == "WORKER_ACL_RECHECK" and "ds-pub" in sample.actual for sample in samples
        )


def test_worker_allows_system_and_admin_jobs_under_strict_acl(tmp_path: Path) -> None:
    """契约：系统定时作业（无提交人）与管理员提交的作业不受成员 ACL 限制，正常执行成功。"""
    executed: list[int] = []

    def _run(context: ExecutionContext) -> None:
        executed.append(context.job_id)

    with job_database(tmp_path) as (engine, paths):
        _seed_accounts_and_roots(engine)
        # 将成员全部权限撤为 none，验证系统作业与管理员作业均免受拦截。
        with session_scope(engine) as session:
            set_account_permissions(
                session,
                account_id=2,
                permissions={
                    "root_pub": StoragePermission.NONE,
                    "root_work": StoragePermission.NONE,
                },
                updated_by_account_id=1,
                now=T2,
            )
        registry = JobRegistry()
        registry.register(
            JobDefinition(
                "download",
                "下载",
                _DownloadLikeParameters,
                RecoveryMode.INTERRUPT,
                _run,
                submission_role=Role.MEMBER,
            )
        )
        _insert_queued_job(
            engine,
            job_id=301,
            type_name="download",
            display_name="下载",
            parameters={"storage_root": "root_work"},
            submitter_id=SYSTEM_ACTOR.account_id,
            submitter_name=SYSTEM_ACTOR.name,
        )
        _insert_queued_job(
            engine,
            job_id=302,
            type_name="download",
            display_name="下载",
            parameters={"storage_root": "root_work"},
            submitter_id=1,
            submitter_name="管理员",
        )

        sys_result = _run_claimed_job(engine, paths, registry, 301)
        admin_result = _run_claimed_job(engine, paths, registry, 302)
        assert executed == [301, 302]
        assert sys_result is not None and sys_result.summary is not None
        assert sys_result.summary.outcome is JobOutcome.SUCCEEDED
        assert admin_result is not None and admin_result.summary is not None
        assert admin_result.summary.outcome is JobOutcome.SUCCEEDED

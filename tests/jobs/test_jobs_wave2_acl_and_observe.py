"""Wave 2 作业日志跨账号 ACL 缓存隔离、列表零 N+1 与轻量取消轮询契约测试。"""

from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr
from sqlalchemy import event, text

import rdp.api.jobs as jobs_api
from rdp.accounts.types import Role
from rdp.infra.db.connection import session_scope
from rdp.jobs.datasets.models import DatasetRow, DatasetScanRow, EntryRow, SourceRow
from rdp.jobs.logs import LogTail
from rdp.jobs.records import find_job_state, save_progress
from rdp.jobs.types import ExecutionSnapshot, JobProgress, JobState
from rdp.storage_access.acl import REDACTED_PATH_LABEL
from rdp.storage_access.models import (
    StoragePermission,
    StorageRootPermissionRow,
    StorageRootRow,
    StorageUsageKind,
)
from tests.accounts.account_api_support import add_actor
from tests.accounts.accounts_support import NOW
from tests.jobs.jobs_api_support import job_api_case
from tests.jobs.jobs_storage_support import job_database, job_row

MEMBER_SECRET = SecretStr("member-updated-value")


def test_log_tail_cache_never_leaks_authorized_paths_across_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：_LOG_TAIL_CACHE 只缓存未按账号脱敏的角色通用尾部，成员 A 命中缓存后绝不向成员 B 泄露可读根路径。"""
    alpha_dir = tmp_path / "storage" / "alpha_zone"
    beta_dir = tmp_path / "storage" / "beta_zone"
    alpha_dir.mkdir(parents=True)
    beta_dir.mkdir(parents=True)
    state_dir = tmp_path / "state"

    with job_api_case(state_dir) as case:
        alice = add_actor(case, name="alice", role=Role.MEMBER)
        bob = add_actor(case, name="bob", role=Role.MEMBER)

        rel_log = "logs/扫描数据集/2026-11-27_120000_000.log"
        full_log = state_dir / rel_log
        full_log.parent.mkdir(parents=True, exist_ok=True)
        full_log.write_text(
            f"2026-11-27T12:00:00Z 发现文件 {alpha_dir}/secret_alpha.parquet "
            f"与 {beta_dir}/secret_beta.parquet\n",
            encoding="utf-8",
        )

        with session_scope(case.engine) as session:
            session.add_all(
                [
                    StorageRootRow(
                        name="alpha_root",
                        path=str(alpha_dir),
                        mount_point=None,
                        uuid=None,
                        nfs_export=None,
                        writable=False,
                        usage_kind=StorageUsageKind.DATASET.value,
                        default_member_permission=StoragePermission.NONE.value,
                        created_at=NOW,
                        updated_at=NOW,
                    ),
                    StorageRootRow(
                        name="beta_root",
                        path=str(beta_dir),
                        mount_point=None,
                        uuid=None,
                        nfs_export=None,
                        writable=False,
                        usage_kind=StorageUsageKind.DATASET.value,
                        default_member_permission=StoragePermission.NONE.value,
                        created_at=NOW,
                        updated_at=NOW,
                    ),
                ]
            )
            session.flush()
            session.add_all(
                [
                    StorageRootPermissionRow(
                        account_id=alice.identity.account.account_id,
                        storage_root_name="alpha_root",
                        permission=StoragePermission.READ.value,
                        updated_at=NOW,
                        updated_by_account_id=1,
                    ),
                    StorageRootPermissionRow(
                        account_id=bob.identity.account.account_id,
                        storage_root_name="beta_root",
                        permission=StoragePermission.READ.value,
                        updated_at=NOW,
                        updated_by_account_id=1,
                    ),
                ]
            )
            row = job_row(JobState.COMPLETED, job_id=501)
            row.type_name = "dataset_rescan"
            row.display_name = "扫描数据集"
            row.parameters = {}
            row.log_path = rel_log
            session.add(row)

        disk_reads = 0
        real_read_tail = jobs_api.read_log_tail

        def counted_read_tail(paths: Any, relative_path: str) -> LogTail:
            nonlocal disk_reads
            disk_reads += 1
            return real_read_tail(paths, relative_path)

        monkeypatch.setattr(jobs_api, "read_log_tail", counted_read_tail)

        assert case.login("alice", MEMBER_SECRET).status_code == 200
        alice_resp = case.client.get("/api/jobs/501/log")
        assert alice_resp.status_code == 200, alice_resp.text
        alice_lines: list[str] = alice_resp.json()["tail"]["lines"]
        alice_text = "\n".join(alice_lines)
        assert "secret_alpha.parquet" in alice_text
        assert "secret_beta.parquet" not in alice_text
        assert REDACTED_PATH_LABEL in alice_text
        assert disk_reads == 1

        # 成员 B 在日志文件未变动时命中共享缓存（零额外磁盘读取），但绝不能看到成员 A 的可读路径，且必须正常看到自身可读路径。
        assert case.login("bob", MEMBER_SECRET).status_code == 200
        bob_resp = case.client.get("/api/jobs/501/log")
        assert bob_resp.status_code == 200, bob_resp.text
        bob_lines: list[str] = bob_resp.json()["tail"]["lines"]
        bob_text = "\n".join(bob_lines)
        assert disk_reads == 1
        assert "secret_alpha.parquet" not in bob_text
        assert "secret_beta.parquet" in bob_text
        assert REDACTED_PATH_LABEL in bob_text


def test_member_list_jobs_batches_acl_and_denied_paths_without_n_plus_1(tmp_path: Path) -> None:
    """验证契约：成员查询多条作业列表时预取一次禁访根路径与 ACL 快照，不产生逐行 session_scope 与 SQL 风暴。"""
    pub_dir = tmp_path / "storage" / "pub_zone"
    sec_dir = tmp_path / "storage" / "sec_zone"
    pub_dir.mkdir(parents=True)
    sec_dir.mkdir(parents=True)

    with job_api_case(tmp_path / "state") as case:
        add_actor(case, name="alice", role=Role.MEMBER)
        with session_scope(case.engine) as session:
            session.add_all(
                [
                    StorageRootRow(
                        name="pub_root",
                        path=str(pub_dir),
                        mount_point=None,
                        uuid=None,
                        nfs_export=None,
                        writable=False,
                        usage_kind=StorageUsageKind.DATASET.value,
                        default_member_permission=StoragePermission.READ.value,
                        created_at=NOW,
                        updated_at=NOW,
                    ),
                    StorageRootRow(
                        name="sec_root",
                        path=str(sec_dir),
                        mount_point=None,
                        uuid=None,
                        nfs_export=None,
                        writable=False,
                        usage_kind=StorageUsageKind.DATASET.value,
                        default_member_permission=StoragePermission.NONE.value,
                        created_at=NOW,
                        updated_at=NOW,
                    ),
                    DatasetScanRow(
                        scan_id=1,
                        job_id=None,
                        scope="all",
                        requested_dataset_id=None,
                        started_at=NOW,
                        navigation_finished_at=NOW,
                        committed_at=NOW,
                        navigation_elapsed_s=0.1,
                        lock_held_s=0.05,
                        storage_stage="completed",
                        is_current=True,
                    ),
                ]
            )
            session.flush()
            for ds_id, root_name, root_dir in (
                ("ds-pub", "pub_root", pub_dir),
                ("ds-sec", "sec_root", sec_dir),
            ):
                ep = f"数据集/{ds_id}"
                session.add(
                    DatasetRow(
                        dataset_id=ds_id,
                        name=ds_id,
                        canonical_entry_path=ep,
                        scan_id=1,
                        fingerprint={"entries": []},
                        data_origin="real",
                        recorded_size_bytes=None,
                        size_bytes=1024,
                        size_checked_at=NOW,
                        scene=[],
                        tasks=[],
                        robot_model=None,
                        fps=None,
                        data_signature="sig",
                    )
                )
                session.flush()
                session.add(
                    EntryRow(
                        path=ep,
                        dataset_id=ds_id,
                        scan_id=1,
                        view="dataset",
                        format=None,
                        version=None,
                        name=ds_id,
                        dataset_roots=[str(root_dir / ds_id)],
                        provenance_present=False,
                        fingerprint={"path": ep, "links": []},
                        recorded_size_bytes=None,
                        size_bytes=1024,
                        size_checked_at=NOW,
                        aria2_count=0,
                        incomplete_count=0,
                    )
                )
                session.flush()
                session.add(
                    SourceRow(
                        entry_path=ep,
                        ordinal=0,
                        source_id=f"{ds_id}-0",
                        original_path=str(root_dir / ds_id),
                        direct_path=str(root_dir / ds_id),
                        derived_entry_path=str(root_dir / ds_id),
                        format="lerobot",
                        version="2.1",
                        validation_status=None,
                        storage_root_name=root_name,
                        status="available",
                        checked_at=NOW,
                        robot_type=None,
                        fps=None,
                        fps_rounded=None,
                        codebase_version=None,
                        meta_checked_at=None,
                    )
                )

            for idx in range(40):
                row = job_row(JobState.COMPLETED, job_id=700 + idx)
                row.type_name = "dataset_sizing"
                row.display_name = "统计数据集大小"
                row.parameters = {"dataset_id": "ds-pub" if idx % 2 == 0 else "ds-sec"}
                session.add(row)

        assert case.login("alice", MEMBER_SECRET).status_code == 200
        begins = 0
        selects = 0

        def count_sql(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            nonlocal begins, selects
            upper = statement.lstrip().upper()
            if upper.startswith("BEGIN"):
                begins += 1
            elif upper.startswith("SELECT"):
                selects += 1

        event.listen(case.engine, "before_cursor_execute", count_sql)
        try:
            resp = case.client.get("/api/jobs?limit=25")
        finally:
            event.remove(case.engine, "before_cursor_execute", count_sql)

        assert resp.status_code == 200, resp.text
        items = resp.json()["items"]
        assert len(items) == 20
        assert all(item["parameters"] == {"dataset_id": "ds-pub"} for item in items)
        # 认证只读事务 + 列表只读事务 + 单次禁访根预取只读事务 <= 4 次事务，总 SELECT 远低于逐行 N+1。
        assert begins <= 4
        assert selects <= 18


def test_find_job_state_and_save_progress_skip_parameters_column(tmp_path: Path) -> None:
    """验证契约：find_job_state 与 save_progress 仅查询轻量状态列，不读取或反序列化大体积 parameters JSON。"""
    with job_database(tmp_path) as (engine, _paths):
        with session_scope(engine) as session:
            row = job_row(JobState.RUNNING, job_id=801)
            row.parameters = {"blob": "x" * 200_000}
            session.add(row)

        statements: list[str] = []

        def capture_sql(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            if statement.lstrip().upper().startswith("SELECT"):
                statements.append(statement)

        event.listen(engine, "before_cursor_execute", capture_sql)
        try:
            with session_scope(engine, read_only=True) as session:
                assert find_job_state(session, 801) is JobState.RUNNING
            with session_scope(engine) as session:
                save_progress(
                    session,
                    801,
                    ExecutionSnapshot(
                        progress=JobProgress(
                            stage_name="扫描中",
                            stage_index=1,
                            stage_count=2,
                            done=3,
                            total=10,
                            unit="项",
                            total_items=3,
                            failed_items=0,
                            warning_count=0,
                        ),
                        diagnostics=(),
                        artifacts=(),
                        tool_exit_code=None,
                        elapsed_s=1.2,
                    ),
                    now=NOW,
                )
        finally:
            event.remove(engine, "before_cursor_execute", capture_sql)

        assert len(statements) == 2
        assert all("parameters" not in stmt for stmt in statements)

        # 进一步验证即使底层 parameters 列损坏，轻量状态读取仍不触发整行 JSON 反序列化。
        with session_scope(engine) as session:
            session.execute(
                text(
                    "UPDATE jobs SET state = 'cancelling', parameters = '{broken' WHERE job_id = 801"
                )
            )
        with session_scope(engine, read_only=True) as session:
            assert find_job_state(session, 801) is JobState.CANCELLING

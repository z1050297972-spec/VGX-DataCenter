"""存储根管理、活跃作业与模型引用硬阻断、高危确认、双入口权限同步与监控 ACL 过滤测试。

所有测试基于临时 SQLite 数据库与 FastAPI TestClient，不触碰真实磁盘挂载点或宿主服务。
"""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import cast

import pytest
from httpx import Client
from pydantic import SecretStr
from sqlalchemy import select, text

from rdp.api import create_app
from rdp.api.jobs import configure_jobs
from rdp.api.storage import configure_storage
from rdp.audit.models import OperationLogRow
from rdp.audit.types import OperationType
from rdp.infra.config import PlatformConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.state import initialize_state, state_paths
from rdp.infra.storage import DeviceNumber, MountInspector, ProbeSystemAdapter
from rdp.jobs.datasets.models import DatasetRow, DatasetScanRow, EntryRow, LinkRow
from rdp.jobs.models import JobRow
from rdp.jobs.registry import production_registry
from rdp.jobs.schedules import ScheduleRegistry
from rdp.jobs.scheduling import resolve_scheduling
from rdp.jobs.scheduling_types import SchedulingCatalog
from rdp.models.models import ModelArchitectureRow, ModelWeightRow
from rdp.monitoring.resources import DiskSpace, StorageSpace, WorkerResourceSnapshot
from rdp.storage_access import (
    StoragePermission,
    StorageRootPathMigrationRow,
    StorageRootProvider,
    StorageRootRow,
    StorageUsageKind,
)
from tests.accounts.account_api_support import ApiCase, add_actor, api_case
from tests.accounts.accounts_support import NOW
from tests.support.http_client import TestClient

UUID_DISK = "11111111-2222-3333-4444-555555555555"


def _mount_line(
    mp: Path, *, device: str = "8:16", fs: str = "ext4", source: str = "/dev/sdb1", opts: str = "rw"
) -> str:
    """构造测试挂载表行。"""
    return f"20 1 {device} / {mp} {opts} shared:1 - {fs} {source} {opts}\n"


@contextmanager
def _mgmt_case(
    tmp_path: Path,
    *,
    mountinfo_lines: list[str] | None = None,
    device_uuids: dict[DeviceNumber, str] | None = None,
) -> Generator[tuple[ApiCase, Path, Path]]:
    """装配带动态 StorageRootProvider、JobService 与 nav_root 的完整测试应用。"""
    lines = mountinfo_lines if mountinfo_lines is not None else []
    uuids = device_uuids if device_uuids is not None else {}
    nav_root = tmp_path / "nav"
    nav_root.mkdir(parents=True, exist_ok=True)
    state_dir = tmp_path / "state"
    config = PlatformConfig(state_dir=state_dir, nav_root=nav_root)

    with api_case(state_dir) as base:
        paths = state_paths(config, ())
        initialize_state(paths)
        provider = StorageRootProvider(base.engine)
        inspector = MountInspector(
            (),
            lambda: "".join(lines),
            lambda u: next((dev for dev, val in uuids.items() if val == u), None),
            base.clock,
            roots_provider=provider.to_config_roots,
        )
        probe_adapter = ProbeSystemAdapter(
            read_mountinfo=lambda: "".join(lines),
            device_uuid_map=lambda: uuids,
        )
        app = create_app(None, database=base.engine, clock=base.clock)
        app.state.account_service = base.service
        registry = production_registry()
        from zoneinfo import ZoneInfo

        scheduling = SchedulingCatalog(
            resolve_scheduling(config.jobs, registry),
            ScheduleRegistry((), registry),
            ZoneInfo("UTC"),
        )
        configure_jobs(app, paths, registry, scheduling=scheduling)
        configure_storage(
            app,
            inspector=inspector,
            engine=base.engine,
            nav_root=nav_root,
            job_service=app.state.job_service,
            monitoring_request_path=paths.monitoring_resource_request,
            probe_adapter=probe_adapter,
        )
        with TestClient(
            app, raise_server_exceptions=False, headers={"Origin": "http://testserver"}
        ) as client:
            yield (
                replace(base, app=app, client=cast(Client, client)),
                nav_root,
                paths.monitoring_resource_request,
            )


def test_storage_root_crud_high_risk_confirm_downgrade_migration_and_audit(tmp_path: Path) -> None:
    """契约：完整 CRUD、自动触发重扫与监控唤醒、高危确认、切只读自动降权、链式路径迁移合并与审计日志。"""
    disk_a = tmp_path / "storage" / "disk_a"
    disk_b = tmp_path / "storage" / "disk_b"
    disk_c = tmp_path / "storage" / "disk_c"
    for directory in (disk_a, disk_b, disk_c):
        directory.mkdir(parents=True)
    sentinel = disk_c / "keep_real_data.txt"
    sentinel.write_text("must never be deleted", encoding="utf-8")

    mount_lines = [
        _mount_line(disk_a, device="8:16", fs="ext4", source="/dev/sdb1"),
        _mount_line(disk_b, device="8:16", fs="ext4", source="/dev/sdb1"),
        _mount_line(disk_c, device="8:16", fs="ext4", source="/dev/sdb1"),
    ]
    with _mgmt_case(
        tmp_path, mountinfo_lines=mount_lines, device_uuids={DeviceNumber(8, 16): UUID_DISK}
    ) as (case, nav_root, wake_file):
        member = add_actor(case, name="alice")
        member_id = member.identity.account.account_id
        assert case.login().status_code == 200

        # 1. 宿主挂载列表与 5 项探针均对管理员可用，并返回指纹字段。
        hm_resp = case.client.get("/api/storage-roots/host-mounts")
        assert hm_resp.status_code == 200
        assert any(item["uuid"] == UUID_DISK for item in hm_resp.json()["items"])

        probe_resp = case.client.post(
            "/api/storage-roots/probe", json={"path": str(disk_a), "writable": True}
        )
        assert probe_resp.status_code == 200
        assert probe_resp.json()["overall_status"] == "pass"
        assert probe_resp.json()["uuid"] == UUID_DISK

        # 2. 禁止登记导航层目录。
        bad_nav = case.client.post(
            "/api/storage-roots",
            json={"name": "bad_nav", "path": str(nav_root / "sub"), "writable": False},
        )
        assert bad_nav.status_code == 422

        # 3. 新增可写存储根 + 指定成员覆盖为 read_write，触发 dataset_rescan 与监控唤醒。
        created = case.client.post(
            "/api/storage-roots",
            json={
                "name": "disk_main",
                "path": str(disk_a),
                "uuid": UUID_DISK,
                "writable": True,
                "usage_kind": "mixed",
                "default_member_permission": "read",
                "member_permissions": {str(member_id): "read_write"},
            },
        )
        assert created.status_code == 201, created.text
        created_body = created.json()
        assert created_body["root"]["name"] == "disk_main"
        assert created_body["root"]["online"] is True
        assert created_body["root"]["mount_kind"] == "ext4"
        assert created_body["rescan_job_id"] is not None
        assert wake_file.is_file()
        # GET /api/storage-roots 仍绝不暴露原始 UUID。
        listed = case.client.get("/api/storage-roots")
        assert listed.status_code == 200
        assert UUID_DISK not in listed.text
        assert listed.json()["items"][0]["usage_kind"] == "mixed"

        # 4. 清空自动提交的 rescan 活跃作业以便后续验证改路径/切只读/删盘（实际由 worker 跑完）。
        def _finish_queued_jobs() -> None:
            with session_scope(case.engine) as session:
                for row in session.scalars(select(JobRow).where(JobRow.state == "queued")):
                    row.state = "completed"
                    row.outcome = "succeeded"
                    row.started_at = NOW
                    row.ended_at = NOW
                    row.log_path = f"logs/rescan/{row.job_id}.log"
                    row.summary = {"outcome": "succeeded", "artifacts": []}

        _finish_queued_jobs()

        # 5. 高危操作（改路径）缺少 confirm_root_name 必须 422 拒绝。
        no_confirm = case.client.patch(
            "/api/storage-roots/disk_main",
            json={"path": str(disk_b)},
        )
        assert no_confirm.status_code == 422

        # 6. 连续改路径 A -> B -> C，迁移单自动合并为单一 pending A -> C。
        mv1 = case.client.patch(
            "/api/storage-roots/disk_main",
            json={"path": str(disk_b), "confirm_root_name": "disk_main"},
        )
        assert mv1.status_code == 200, mv1.text
        assert mv1.json()["pending_migration"]["old_path"] == str(disk_a)
        assert mv1.json()["pending_migration"]["new_path"] == str(disk_b)

        _finish_queued_jobs()

        mv2 = case.client.patch(
            "/api/storage-roots/disk_main",
            json={"path": str(disk_c), "confirm_root_name": "disk_main"},
        )
        assert mv2.status_code == 200, mv2.text
        assert mv2.json()["pending_migration"]["old_path"] == str(disk_a)
        assert mv2.json()["pending_migration"]["new_path"] == str(disk_c)

        # 关闭待处理迁移提醒。
        dismissed = case.client.post("/api/storage-roots/disk_main/path-migration/dismiss")
        assert dismissed.status_code == 200
        assert dismissed.json()["status"] == "dismissed"
        with session_scope(case.engine, read_only=True) as session:
            migs = tuple(session.scalars(select(StorageRootPathMigrationRow)))
            assert len(migs) == 1 and migs[0].status == "dismissed"

        # 7. 可写切只读自动把 member 的 read_write 降级为 read。
        _finish_queued_jobs()

        ro_resp = case.client.patch("/api/storage-roots/disk_main", json={"writable": False})
        assert ro_resp.status_code == 200, ro_resp.text
        assert ro_resp.json()["downgraded_member_count"] == 1
        perms = case.client.get("/api/storage-roots/disk_main/permissions").json()["items"]
        alice_perm = next(item for item in perms if item["account_id"] == str(member_id))
        assert alice_perm["permission"] == "read"

        # 8. 只读改可写属于高危操作，必须 confirm_root_name。
        _finish_queued_jobs()
        assert (
            case.client.patch("/api/storage-roots/disk_main", json={"writable": True}).status_code
            == 422
        )
        assert (
            case.client.patch(
                "/api/storage-roots/disk_main",
                json={"writable": True, "confirm_root_name": "disk_main"},
            ).status_code
            == 200
        )

        # 9. 解绑存储根强校验 confirm_name，且绝不删除磁盘真实文件。
        _finish_queued_jobs()
        assert case.client.delete("/api/storage-roots/disk_main").status_code == 422
        deleted = case.client.delete("/api/storage-roots/disk_main?confirm_name=disk_main")
        assert deleted.status_code == 200
        assert deleted.json()["deleted_name"] == "disk_main"
        assert sentinel.read_text(encoding="utf-8") == "must never be deleted"

        # 10. 核对操作审计日志完整记录了新增、更新、关闭迁移与删除。
        with session_scope(case.engine, read_only=True) as session:
            ops = {row.operation for row in session.scalars(select(OperationLogRow))}
            assert {
                OperationType.CREATE_STORAGE_ROOT.value,
                OperationType.UPDATE_STORAGE_ROOT.value,
                OperationType.DISMISS_STORAGE_PATH_MIGRATION.value,
                OperationType.DELETE_STORAGE_ROOT.value,
            } <= ops


def test_active_jobs_and_model_references_hard_block_and_impact(tmp_path: Path) -> None:
    """契约：活跃作业占用硬阻断删/改路径/改用途/切只读并列出作业号；模型引用硬阻断删/改为 dataset。"""
    root_dir = tmp_path / "nas_models"
    root_dir.mkdir()
    other_dir = tmp_path / "nas_moved"
    other_dir.mkdir()

    with _mgmt_case(tmp_path) as (case, _, _):
        assert case.login().status_code == 200
        with session_scope(case.engine) as session:
            session.add(
                StorageRootRow(
                    name="nas_models",
                    path=str(root_dir),
                    mount_point=str(root_dir),
                    nfs_export="10.0.0.10:/models",
                    writable=True,
                    usage_kind=StorageUsageKind.MIXED.value,
                    default_member_permission=StoragePermission.READ_WRITE.value,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
            session.flush()
            # 写入受影响数据集记录。
            session.add(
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
                )
            )
            session.flush()
            session.add(
                DatasetRow(
                    dataset_id="ds-impact-1",
                    name="ds-impact-1",
                    canonical_entry_path="数据集/ds-impact-1",
                    scan_id=1,
                    fingerprint={},
                    data_origin="real",
                )
            )
            session.flush()
            session.add(
                EntryRow(
                    path="数据集/ds-impact-1",
                    dataset_id="ds-impact-1",
                    scan_id=1,
                    view="dataset",
                    format=None,
                    version=None,
                    name="ds-impact-1",
                    dataset_roots=[str(root_dir / "ds1")],
                    provenance_present=False,
                    fingerprint={},
                )
            )
            session.flush()
            session.add(
                LinkRow(
                    entry_path="数据集/ds-impact-1",
                    ordinal=0,
                    name="raw",
                    source_path=str(root_dir / "ds1/raw"),
                    source_type="dir",
                    derived_entry_path="数据集/ds-impact-1/raw",
                    observed_target=str(root_dir / "ds1/raw"),
                    storage_root_name="nas_models",
                    status="available",
                    checked_at=NOW,
                )
            )
            # 写入一个排队中的下载作业占用该根。
            session.add(
                JobRow(
                    job_id=77,
                    type_name="download",
                    display_name="下载测试",
                    parameters={"storage_root": "nas_models"},
                    submitter_id=1,
                    submitter_name="管理员",
                    submitted_at=NOW,
                    state="running",
                    recovery_mode="resume",
                    recovery_count=0,
                    started_at=NOW,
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
                    log_path="jobs/77.log",
                    diagnostics=[],
                    summary=None,
                    tool_exit_code=None,
                    platform_version="0.1.0",
                )
            )

        # 影响评估应完整列出活跃作业、受影响数据集与管理员挂载指纹。
        impact = case.client.get("/api/storage-roots/nas_models/impact")
        assert impact.status_code == 200, impact.text
        data = impact.json()
        assert data["nfs_export"] == "10.0.0.10:/models"
        assert data["affected_dataset_ids"] == ["ds-impact-1"]
        assert [j["job_id"] for j in data["active_jobs"]] == ["77"]
        assert data["can_delete"] is False

        # 活跃作业阻断删除、改路径、改用途、切只读，并在诊断中给出 #77。
        for resp in (
            case.client.delete("/api/storage-roots/nas_models?confirm_name=nas_models"),
            case.client.patch(
                "/api/storage-roots/nas_models",
                json={"path": str(other_dir), "confirm_root_name": "nas_models"},
            ),
            case.client.patch(
                "/api/storage-roots/nas_models",
                json={"usage_kind": "dataset", "confirm_root_name": "nas_models"},
            ),
            case.client.patch("/api/storage-roots/nas_models", json={"writable": False}),
        ):
            assert resp.status_code == 409, resp.text
            assert "#77" in resp.text

        # 作业结束后，写入模型架构与权重引用 -> 硬阻断删除与 usage_kind 改为 dataset。
        with session_scope(case.engine) as session:
            job = session.get(JobRow, 77)
            assert job is not None
            job.state = "completed"
            job.outcome = "succeeded"
            job.ended_at = NOW + timedelta(seconds=10)
            job.summary = {"outcome": "succeeded", "artifacts": []}
            arch = ModelArchitectureRow(
                slug="pi0_test",
                name="Pi0 测试",
                storage_root_name="nas_models",
                base_rel_dir="_models",
                weights_rel_dir="pi0_test",
                dir_status="ready",
                check_spec_json={},
                spec_version=1,
                status="active",
                created_by_id=1,
                created_by_name="管理员",
                created_at=NOW,
                updated_by_id=1,
                updated_by_name="管理员",
                updated_at=NOW,
            )
            session.add(arch)
            session.flush()
            session.add(
                ModelWeightRow(
                    arch_id=arch.arch_id,
                    name="ckpt_v1",
                    storage_root_name="nas_models",
                    base_rel_dir="_models",
                    storage_rel_path="pi0_test/ckpt_v1",
                    weight_kind="base",
                    dataset_ids_json=[],
                    disk_status="present",
                    status="active",
                    created_by_id=1,
                    created_by_name="管理员",
                    created_at=NOW,
                    updated_by_id=1,
                    updated_by_name="管理员",
                    updated_at=NOW,
                )
            )

        impact_model = case.client.get("/api/storage-roots/nas_models/impact").json()
        assert impact_model["can_delete"] is False
        assert len(impact_model["model_architectures"]) == 1
        assert len(impact_model["model_weights"]) == 1

        del_blocked = case.client.delete("/api/storage-roots/nas_models?confirm_name=nas_models")
        assert del_blocked.status_code == 409
        assert "pi0_test" in del_blocked.text

        usage_blocked = case.client.patch(
            "/api/storage-roots/nas_models",
            json={"usage_kind": "dataset", "confirm_root_name": "nas_models"},
        )
        assert usage_blocked.status_code == 409


def test_dual_permissions_sync_account_creation_ignores_and_rbac(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：按盘/按人权限双向同步、建号同事务初始化权限、扫描忽略项管理、成员 403 边界与监控 ACL 过滤。"""
    pub_dir = tmp_path / "pub"
    sec_dir = tmp_path / "sec"
    pub_dir.mkdir()
    sec_dir.mkdir()

    mount_lines = [
        _mount_line(pub_dir, device="8:20", fs="ext4", source="/dev/sdc1"),
        _mount_line(sec_dir, device="0:55", fs="nfs4", source="10.0.0.11:/sec"),
    ]
    with _mgmt_case(
        tmp_path,
        mountinfo_lines=mount_lines,
        device_uuids={DeviceNumber(8, 20): UUID_DISK},
    ) as (case, _, _):
        assert case.login().status_code == 200
        with session_scope(case.engine) as session:
            session.add_all(
                [
                    StorageRootRow(
                        name="root_pub",
                        path=str(pub_dir),
                        mount_point=str(pub_dir),
                        uuid=UUID_DISK,
                        writable=False,
                        usage_kind=StorageUsageKind.DATASET.value,
                        default_member_permission=StoragePermission.READ.value,
                        created_at=NOW,
                        updated_at=NOW,
                    ),
                    StorageRootRow(
                        name="root_sec",
                        path=str(sec_dir),
                        mount_point=str(sec_dir),
                        nfs_export="10.0.0.11:/sec",
                        writable=True,
                        usage_kind=StorageUsageKind.MIXED.value,
                        default_member_permission=StoragePermission.NONE.value,
                        created_at=NOW,
                        updated_at=NOW,
                    ),
                ]
            )

        # 1. 新建 member 账号带 initial_storage_permissions 覆盖，同事务初始化并写审计日志。
        # 非法覆盖（只读根赋 read_write）须整事务回滚，不留孤儿账号。
        bad_create = case.client.post(
            "/api/accounts",
            json={
                "login_name": "bob_bad",
                "display_name": "测试回滚",
                "role": "member",
                "password": "initial-password-123",
                "initial_storage_permissions": {"root_pub": "read_write"},
            },
        )
        assert bad_create.status_code == 422

        created_acc = case.client.post(
            "/api/accounts",
            json={
                "login_name": "bob_member",
                "display_name": "成员鲍勃",
                "role": "member",
                "password": "initial-password-123",
                "initial_storage_permissions": {"root_sec": "read_write"},
            },
        )
        assert created_acc.status_code == 201, created_acc.text
        bob_id = created_acc.json()["account_id"]

        # 验证回滚账号不存在。
        all_accounts = case.client.get("/api/accounts").json()["items"]
        assert all(item["login_name"] != "bob_bad" for item in all_accounts)

        # 2. 按人查权限 & 按盘查权限一致。
        by_acc = case.client.get(f"/api/accounts/{bob_id}/storage-permissions")
        assert by_acc.status_code == 200
        acc_map = {item["storage_root_name"]: item["permission"] for item in by_acc.json()["items"]}
        assert acc_map == {"root_pub": "read", "root_sec": "read_write"}

        # 拒绝修改管理员账号（account_id=1）的存储权限。
        assert (
            case.client.put(
                "/api/accounts/1/storage-permissions",
                json={"permissions": {"root_sec": "none"}},
            ).status_code
            == 422
        )

        # 通过按人接口撤回 root_sec，验证按盘接口实时同步。
        put_acc = case.client.put(
            f"/api/accounts/{bob_id}/storage-permissions",
            json={"permissions": {"root_sec": "none"}},
        )
        assert put_acc.status_code == 200
        by_root = case.client.get("/api/storage-roots/root_sec/permissions").json()["items"]
        bob_entry = next(item for item in by_root if item["account_id"] == bob_id)
        assert bob_entry["permission"] == "none"

        # 3. 扫描忽略项 CRUD 与审计。
        add_ig = case.client.post(
            "/api/storage-roots/root_pub/scan-ignores", json={"rel_path": "./tmp/cache/"}
        )
        assert add_ig.status_code == 201
        ignore_id = add_ig.json()["ignore_id"]
        assert add_ig.json()["rel_path"] == "tmp/cache"
        assert (
            case.client.post(
                "/api/storage-roots/root_pub/scan-ignores", json={"rel_path": "tmp/cache"}
            ).status_code
            == 409
        )
        assert len(case.client.get("/api/storage-roots/root_pub/scan-ignores").json()["items"]) == 1
        assert (
            case.client.delete(f"/api/storage-roots/root_pub/scan-ignores/{ignore_id}").status_code
            == 204
        )

        # 4. 切换普通成员登录：GET /api/storage-roots 彻底隐藏 root_sec，且所有管理接口 403。
        case.client.cookies.clear()
        assert case.login("bob_member", SecretStr("initial-password-123")).status_code == 200
        member_roots = case.client.get("/api/storage-roots")
        assert member_roots.status_code == 200
        assert [item["name"] for item in member_roots.json()["items"]] == ["root_pub"]
        assert "root_sec" not in member_roots.text
        assert UUID_DISK not in member_roots.text

        # 普通成员访问所有管理员管理与权限接口均返回 403。
        assert case.client.get("/api/storage-roots/host-mounts").status_code == 403
        assert (
            case.client.post(
                "/api/storage-roots/probe", json={"path": str(pub_dir), "writable": False}
            ).status_code
            == 403
        )
        assert (
            case.client.post(
                "/api/storage-roots", json={"name": "hack", "path": str(tmp_path / "x")}
            ).status_code
            == 403
        )
        assert case.client.get("/api/storage-roots/root_pub/impact").status_code == 403
        assert (
            case.client.patch("/api/storage-roots/root_pub", json={"writable": True}).status_code
            == 403
        )
        assert (
            case.client.delete("/api/storage-roots/root_pub?confirm_name=root_pub").status_code
            == 403
        )
        assert case.client.get("/api/storage-roots/root_pub/permissions").status_code == 403
        assert (
            case.client.put(
                "/api/storage-roots/root_pub/permissions", json={"permissions": {}}
            ).status_code
            == 403
        )
        assert case.client.get("/api/storage-roots/root_pub/scan-ignores").status_code == 403
        assert case.client.get(f"/api/accounts/{bob_id}/storage-permissions").status_code == 403

        # 5. 监控快照磁盘容量按成员可读根过滤（隐藏 root_sec）。
        proc = tmp_path / "proc"
        (proc / "net").mkdir(parents=True)
        (proc / "net" / "dev").write_text("eth0: 1000 0 0 0 0 0 0 0 2000 0 0 0 0 0 0 0\n")
        (proc / "stat").write_text("cpu  100 0 50 850 0 0 0 0\n")
        (proc / "meminfo").write_text(
            "MemTotal: 1000 kB\nMemAvailable: 400 kB\nSwapTotal: 200 kB\nSwapFree: 150 kB\n"
        )
        monkeypatch.setattr("rdp.api.monitoring.PROC_ROOT", proc)
        snapshot = WorkerResourceSnapshot(
            checked_at=NOW,
            system=DiskSpace(total_bytes=1000, free_bytes=500),
            storage=[
                StorageSpace(name="root_pub", total_bytes=100, free_bytes=50),
                StorageSpace(name="root_sec", total_bytes=200, free_bytes=100),
            ],
            gpu=[],
        )
        with case.engine.begin() as conn:
            conn.execute(
                text("INSERT INTO monitoring_resources (id, snapshot) VALUES (1, :snap)"),
                {"snap": snapshot.model_dump_json()},
            )
        mon_member = case.client.get("/api/monitoring/resources")
        assert mon_member.status_code == 200
        assert [s["name"] for s in mon_member.json()["worker"]["storage"]] == ["root_pub"]

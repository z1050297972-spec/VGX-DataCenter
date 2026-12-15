"""模型架构与 NAS 权重仓库 HTTP 接口端到端测试（M2-B）。

所有测试基于临时 SQLite 数据库、临时模拟存储根目录与 FastAPI TestClient，
不触碰真实存储挂载点或宿主服务。
"""

import os
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event, Lock
from typing import cast
from zoneinfo import ZoneInfo

from httpx import Client
from pydantic import SecretStr

from rdp.api import create_app
from rdp.api.jobs import configure_jobs
from rdp.api.models import configure_models
from rdp.api.storage import configure_storage
from rdp.infra.config import PlatformConfig, StorageConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.state import StatePaths, initialize_state, state_paths
from rdp.infra.storage import (
    DeviceNumber,
    MountInspector,
    StorageAccessChecker,
    read_storage_root,
)
from rdp.jobs.execution import ExecutionWork, ExecutorDependencies, execute_job
from rdp.jobs.model_registry import ModelRegistryDependencies
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.progress import ExecutionMonitor, ExecutionSignals
from rdp.jobs.records import claim_job
from rdp.jobs.registry import JobRegistry, production_registry
from rdp.jobs.schedules import ScheduleRegistry
from rdp.jobs.scheduling import resolve_scheduling
from rdp.jobs.scheduling_types import SchedulingCatalog
from rdp.jobs.types import ExecutionMode, JobClock
from rdp.storage_access import (
    StoragePermission,
    StorageRootPermissionRow,
    StorageRootProvider,
    StorageRootRow,
    StorageUsageKind,
)
from tests.accounts.account_api_support import ApiCase, add_actor, api_case
from tests.accounts.accounts_support import NOW
from tests.jobs.validator_support import install_validator
from tests.models.test_model_jobs import insert_indexed_ds
from tests.support.http_client import TestClient

UUID_W_PUB = "aaaa1111-1111-4111-8111-111111111111"
UUID_W_SEC = "bbbb2222-2222-4222-8222-222222222222"
UUID_D_PUB = "cccc3333-3333-4333-8333-333333333333"
UUID_D_SEC = "dddd4444-4444-4444-8444-444444444444"
_MEMBER_SECRET = SecretStr("member-updated-value")


class _WorkerClock(JobClock):
    """复用测试主时钟的作业时钟适配。"""

    def __init__(self, base: ApiCase) -> None:
        self._base = base
        self._mono = 100.0

    def now(self) -> datetime:
        return self._base.clock()

    def monotonic(self) -> float:
        self._mono += 0.01
        return self._mono


@dataclass(frozen=True)
class _ModelApiEnv:
    """封装完整模型 API 与 Worker 联合测试环境。"""

    case: ApiCase
    paths: StatePaths
    registry: JobRegistry
    storage: StorageAccessChecker
    weights_pub: Path
    weights_sec: Path
    data_pub: Path
    data_sec: Path

    def run_job(self, job_id: int | str) -> JobOutcome | None:
        """在测试进程内以生产执行路径同步跑完指定作业。"""
        numeric_id = int(job_id)
        clock = _WorkerClock(self.case)
        with session_scope(self.case.engine) as session:
            claimed = claim_job(
                session,
                numeric_id,
                now=clock.now(),
                paths=self.paths,
                gpu_index=None,
            )
        deps = ExecutorDependencies(
            engine=self.case.engine,
            registry=self.registry,
            paths=self.paths,
            clock=clock,
            resources=None,
            storage=self.storage,
        )
        signals = ExecutionSignals(Event(), Event(), ExecutionMonitor([], None, Lock()))
        result = execute_job(
            ExecutionWork(claimed, ExecutionMode.FRESH, None, claim=None),
            deps,
            signals,
        )
        assert result is not None and result.summary is not None
        return result.summary.outcome


def _mount_line(
    mp: Path, *, device: str, fs: str = "ext4", source: str = "/dev/sdb1", opts: str = "rw"
) -> str:
    return f"20 1 {device} / {mp} {opts} shared:1 - {fs} {source} {opts}\n"


@contextmanager
def _model_api_env(tmp_path: Path) -> Generator[_ModelApiEnv]:
    """装配含 4 个测试存储根（权重公开/涉密 + 数据公开/涉密）与模型作业执行器的完整 FastAPI 环境。"""
    weights_pub = tmp_path / "storage" / "weights_pub"
    weights_sec = tmp_path / "storage" / "weights_sec"
    data_pub = tmp_path / "storage" / "data_pub"
    data_sec = tmp_path / "storage" / "data_sec"
    for directory in (weights_pub, weights_sec, data_pub, data_sec):
        directory.mkdir(parents=True, exist_ok=True)
    nav_root = tmp_path / "nav"
    nav_root.mkdir(parents=True, exist_ok=True)
    state_dir = tmp_path / "state"
    config = PlatformConfig(state_dir=state_dir, nav_root=nav_root)

    mount_lines = "".join(
        [
            _mount_line(weights_pub, device="8:1"),
            _mount_line(weights_sec, device="8:2"),
            _mount_line(data_pub, device="8:3"),
            _mount_line(data_sec, device="8:4"),
        ]
    )
    uuids = {
        DeviceNumber(8, 1): UUID_W_PUB,
        DeviceNumber(8, 2): UUID_W_SEC,
        DeviceNumber(8, 3): UUID_D_PUB,
        DeviceNumber(8, 4): UUID_D_SEC,
    }

    with api_case(state_dir) as base:
        base_registry = production_registry()
        paths = state_paths(
            config, tuple(item.display_name for item in base_registry.definitions())
        )
        initialize_state(paths)
        with session_scope(base.engine) as session:
            session.add_all(
                [
                    StorageRootRow(
                        name="weights_pub",
                        path=str(weights_pub),
                        mount_point=str(weights_pub),
                        uuid=UUID_W_PUB,
                        nfs_export=None,
                        writable=True,
                        usage_kind=StorageUsageKind.MODEL_WEIGHTS.value,
                        default_member_permission=StoragePermission.READ.value,
                        created_at=NOW,
                        updated_at=NOW,
                    ),
                    StorageRootRow(
                        name="weights_sec",
                        path=str(weights_sec),
                        mount_point=str(weights_sec),
                        uuid=UUID_W_SEC,
                        nfs_export=None,
                        writable=True,
                        usage_kind=StorageUsageKind.MODEL_WEIGHTS.value,
                        default_member_permission=StoragePermission.NONE.value,
                        created_at=NOW,
                        updated_at=NOW,
                    ),
                    StorageRootRow(
                        name="data_pub",
                        path=str(data_pub),
                        mount_point=str(data_pub),
                        uuid=UUID_D_PUB,
                        nfs_export=None,
                        writable=False,
                        usage_kind=StorageUsageKind.DATASET.value,
                        default_member_permission=StoragePermission.READ.value,
                        created_at=NOW,
                        updated_at=NOW,
                    ),
                    StorageRootRow(
                        name="data_sec",
                        path=str(data_sec),
                        mount_point=str(data_sec),
                        uuid=UUID_D_SEC,
                        nfs_export=None,
                        writable=False,
                        usage_kind=StorageUsageKind.DATASET.value,
                        default_member_permission=StoragePermission.NONE.value,
                        created_at=NOW,
                        updated_at=NOW,
                    ),
                ]
            )
        provider = StorageRootProvider(base.engine)
        inspector = MountInspector(
            (),
            lambda: mount_lines,
            lambda u: next((dev for dev, val in uuids.items() if val == u), None),
            base.clock,
            roots_provider=provider.to_config_roots,
        )
        checker = StorageAccessChecker(
            inspector,
            StorageConfig(access_timeout_s=2.0),
            read_storage_root,
            roots_provider=provider.to_config_roots,
        )
        model_deps = ModelRegistryDependencies(
            engine=base.engine,
            storage=checker,
            paths=paths,
            nav_root=install_validator(nav_root),
            transferring_grace_s=60.0,
        )
        registry = production_registry(model_registry_dependencies=model_deps)
        scheduling = SchedulingCatalog(
            resolve_scheduling(config.jobs, registry),
            ScheduleRegistry((), registry),
            ZoneInfo("UTC"),
        )

        app = create_app(None, database=base.engine, clock=base.clock)
        app.state.account_service = base.service
        configure_jobs(app, paths, registry, scheduling=scheduling)
        configure_models(
            app,
            engine=base.engine,
            job_service=app.state.job_service,
            paths=paths,
        )
        configure_storage(
            app,
            inspector=inspector,
            engine=base.engine,
            nav_root=nav_root,
            job_service=app.state.job_service,
            monitoring_request_path=paths.monitoring_resource_request,
        )

        with TestClient(
            app, raise_server_exceptions=False, headers={"Origin": "http://testserver"}
        ) as client:
            env = _ModelApiEnv(
                case=replace(base, app=app, client=cast(Client, client)),
                paths=paths,
                registry=registry,
                storage=checker,
                weights_pub=weights_pub,
                weights_sec=weights_sec,
                data_pub=data_pub,
                data_sec=data_sec,
            )
            yield env


def test_model_api_templates_settings_architecture_and_weights_lifecycle(tmp_path: Path) -> None:
    """契约：模板/设置/架构 CRUD、ensure-dir、权重扫描与最新候选快照、权重台账 CRUD 与无物理删盘接口。"""
    with _model_api_env(tmp_path) as env:
        alice = add_actor(env.case, name="alice")
        alice_id = alice.identity.account.account_id
        assert env.case.login().status_code == 200

        # 1. 预置模板列表包含 LingBot-VLA v2 及 LeRobot 各档位。
        tpl_resp = env.case.client.get("/api/models/templates")
        assert tpl_resp.status_code == 200
        tpl_ids = {item["template_id"] for item in tpl_resp.json()["items"]}
        assert {
            "lingbot_vla_v2",
            "lerobot_0_3",
            "lerobot_0_4",
            "lerobot_0_5",
            "lerobot_0_6_plus",
            "blank",
        } <= tpl_ids

        # 2. 更新全局默认权重根。
        put_settings = env.case.client.put(
            "/api/models/settings",
            json={"default_storage_root_name": "weights_pub", "default_base_rel_dir": "models"},
        )
        assert put_settings.status_code == 200
        assert put_settings.json()["default_storage_root_name"] == "weights_pub"

        # 3. 从 LingBot-VLA v2 模板创建架构，自动继承默认权重根与 models/lingbot_vla_v2。
        create_arch = env.case.client.post(
            "/api/models/architectures",
            json={
                "slug": "lingbot_vla_v2",
                "name": "LingBot-VLA v2",
                "template_id": "lingbot_vla_v2",
            },
        )
        assert create_arch.status_code == 201
        arch_data = create_arch.json()
        arch_id = arch_data["arch_id"]
        assert arch_data["storage_root_name"] == "weights_pub"
        assert arch_data["base_rel_dir"] == "models/lingbot_vla_v2"
        assert arch_data["dir_status"] == "pending_create"
        assert arch_data["spec_version"] == 1

        # 4. 提交 ensure-dir 作业并执行，目录建好且 dir_status 变为 ready。
        ensure_resp = env.case.client.post(f"/api/models/architectures/{arch_id}/ensure-dir")
        assert ensure_resp.status_code == 202
        ensure_outcome = env.run_job(ensure_resp.json()["job_id"])
        assert ensure_outcome == JobOutcome.SUCCEEDED
        weights_dir = env.weights_pub / "models/lingbot_vla_v2"
        assert weights_dir.is_dir()
        assert (
            env.case.client.get(f"/api/models/architectures/{arch_id}").json()["dir_status"]
            == "ready"
        )

        # 5. 在权重目录下写入两个一级目录（其中第一个含二级 checkpoint，不得被拆分）。
        old_ts = (NOW - timedelta(minutes=10)).timestamp()
        run_a = weights_dir / "run_alpha"
        ckpt = run_a / "checkpoint-1000"
        ckpt.mkdir(parents=True)
        model_a = ckpt / "model.safetensors"
        model_a.write_bytes(b"a" * 2048)

        run_b = weights_dir / "run_beta"
        run_b.mkdir()
        model_b = run_b / "weights.bin"
        model_b.write_bytes(b"b" * 1024)

        for target_path in (model_a, ckpt, run_a, model_b, run_b):
            os.utime(target_path, (old_ts, old_ts))

        # 6. 手动登记 run_alpha，验证返回完整落盘路径且严格精简字段（无 weight_format/source_note）。
        create_w = env.case.client.post(
            "/api/models/weights",
            json={
                "arch_id": arch_id,
                "name": "Alpha SFT",
                "storage_rel_path": "run_alpha",
                "weight_kind": "posttrain",
                "dataset_ids": ["ds_public"],
            },
        )
        assert create_w.status_code == 201
        w_data = create_w.json()
        weight_id = w_data["weight_id"]
        assert w_data["full_disk_path"] == str(run_a)
        assert "weight_format" not in w_data
        assert "source_note" not in w_data

        # 确认平台绝不提供 DELETE /api/models/weights/{weight_id} 物理删盘接口。
        delete_w = env.case.client.delete(f"/api/models/weights/{weight_id}")
        assert delete_w.status_code == 405

        # 7. 提交权重扫描作业（auto_register=False），执行后通过 scan/latest 看到 run_beta 候选。
        scan_resp = env.case.client.post(
            f"/api/models/architectures/{arch_id}/weights/scan",
            json={"auto_register": False},
        )
        assert scan_resp.status_code == 202
        assert env.run_job(scan_resp.json()["job_id"]) in {
            JobOutcome.SUCCEEDED,
            JobOutcome.SUCCEEDED_WITH_WARNINGS,
        }

        latest_resp = env.case.client.get(
            f"/api/models/architectures/{arch_id}/weights/scan/latest"
        )
        assert latest_resp.status_code == 200
        latest = latest_resp.json()
        assert latest["job"]["state"] == "completed"
        candidates = latest["snapshot"]["unregistered_candidates"]
        assert [c["storage_rel_path"] for c in candidates] == ["run_beta"]
        assert candidates[0]["size_bytes"] == 1024

        # 校验已登记权重 run_alpha 已更新磁盘大小且文件数仅统计其子树。
        w_list = env.case.client.get("/api/models/weights", params={"arch_id": arch_id})
        assert w_list.status_code == 200
        assert w_list.json()["total_count"] == 1
        assert w_list.json()["total_size_bytes"] == 2048
        assert w_list.json()["items"][0]["disk_status"] == "present"

        # 8. 更新权重与归档/恢复（绝不删除磁盘目录）。
        patch_w = env.case.client.patch(
            f"/api/models/weights/{weight_id}",
            json={"name": "Alpha SFT v2", "weight_kind": "teacher"},
        )
        assert patch_w.status_code == 200
        assert patch_w.json()["name"] == "Alpha SFT v2"
        status_w = env.case.client.post(
            f"/api/models/weights/{weight_id}/status",
            json={"status": "archived"},
        )
        assert status_w.status_code == 200
        assert status_w.json()["status"] == "archived"
        assert (ckpt / "model.safetensors").exists()

        # 9. 修改架构检测规范使 spec_version 递增；停用与恢复不删目录。
        new_spec = dict(arch_data["check_spec"])
        new_spec["manual_checklist"] = []
        patch_arch = env.case.client.patch(
            f"/api/models/architectures/{arch_id}",
            json={"name": "LingBot-VLA v2.1", "check_spec": new_spec},
        )
        assert patch_arch.status_code == 200
        assert patch_arch.json()["spec_version"] == 2

        assert (
            env.case.client.post(f"/api/models/architectures/{arch_id}/retire").json()["status"]
            == "retired"
        )
        assert (
            env.case.client.post(f"/api/models/architectures/{arch_id}/reactivate").json()["status"]
            == "active"
        )
        assert weights_dir.is_dir()

        # 10. 切普通成员账号：管理员路由全部 403，read 权限允许只读扫描但禁止 auto_register 与 ensure-dir。
        assert env.case.login("alice", _MEMBER_SECRET).status_code == 200
        assert env.case.client.get("/api/models/settings").status_code == 200
        assert (
            env.case.client.put(
                "/api/models/settings", json={"default_storage_root_name": None}
            ).status_code
            == 403
        )
        assert (
            env.case.client.post(
                "/api/models/architectures", json={"slug": "x", "name": "X"}
            ).status_code
            == 403
        )
        assert (
            env.case.client.patch(
                f"/api/models/architectures/{arch_id}", json={"name": "Hack"}
            ).status_code
            == 403
        )
        assert (
            env.case.client.post(f"/api/models/architectures/{arch_id}/retire").status_code == 403
        )
        assert (
            env.case.client.post(f"/api/models/architectures/{arch_id}/ensure-dir").status_code
            == 403
        )
        assert (
            env.case.client.post(
                f"/api/models/architectures/{arch_id}/weights/scan",
                json={"auto_register": True},
            ).status_code
            == 403
        )
        assert (
            env.case.client.post(
                f"/api/models/architectures/{arch_id}/weights/scan",
                json={"auto_register": False},
            ).status_code
            == 202
        )

        # 授予 alice 对 weights_pub 的 read_write 后即可执行 ensure-dir 与登记权重。
        with session_scope(env.case.engine) as session:
            session.add(
                StorageRootPermissionRow(
                    account_id=alice_id,
                    storage_root_name="weights_pub",
                    permission=StoragePermission.READ_WRITE.value,
                    updated_by_account_id=1,
                    updated_at=NOW,
                )
            )
        assert (
            env.case.client.post(f"/api/models/architectures/{arch_id}/ensure-dir").status_code
            == 202
        )
        assert (
            env.case.client.post(
                "/api/models/weights",
                json={
                    "arch_id": arch_id,
                    "name": "Beta Pretrain",
                    "storage_rel_path": "run_beta",
                    "weight_kind": "pretrain",
                },
            ).status_code
            == 201
        )


def test_standalone_weights_arch_detach_scan_and_arch_delete(tmp_path: Path) -> None:
    """契约：独立通用模型（Qwen/FLUX/SAM 等）可不绑定架构登记与扫描；误建架构须先解绑权重方可安全删除且绝不删盘。"""
    with _model_api_env(tmp_path) as env:
        assert env.case.login().status_code == 200

        # 1. 模拟历史误建的「Qwen 系列」占位架构及关联权重，物理文件已存在于 weights_pub/qwen/...
        qwen_vl_dir = env.weights_pub / "qwen" / "Qwen3-VL-4B-Instruct"
        qwen_vl_dir.mkdir(parents=True, exist_ok=True)
        weight_bin = qwen_vl_dir / "model.safetensors"
        weight_bin.write_bytes(b"qwen-weights-payload")

        qwen_edit_dir = env.weights_pub / "qwen" / "Qwen-Image-Edit-2511"
        qwen_edit_dir.mkdir(parents=True, exist_ok=True)
        (qwen_edit_dir / "config.json").write_text('{"model_type":"qwen_edit"}', encoding="utf-8")
        os.utime(weight_bin, (1_700_000_000, 1_700_000_000))
        os.utime(qwen_vl_dir, (1_700_000_000, 1_700_000_000))
        os.utime(qwen_edit_dir / "config.json", (1_700_000_000, 1_700_000_000))
        os.utime(qwen_edit_dir, (1_700_000_000, 1_700_000_000))

        fake_arch = env.case.client.post(
            "/api/models/architectures",
            json={
                "slug": "qwen",
                "name": "Qwen 系列",
                "storage_root_name": "weights_pub",
                "base_rel_dir": "qwen",
            },
        )
        assert fake_arch.status_code == 201
        fake_arch_id = int(fake_arch.json()["arch_id"])

        bound_w = env.case.client.post(
            "/api/models/weights",
            json={
                "arch_id": fake_arch_id,
                "name": "Qwen3-VL-4B-Instruct",
                "storage_rel_path": "Qwen3-VL-4B-Instruct",
                "weight_kind": "base",
            },
        )
        assert bound_w.status_code == 201
        w_id = int(bound_w.json()["weight_id"])

        # 2. 仍有关联权重时删除架构必须返回 409 Conflict，防止孤儿或级联误删。
        blocked_del = env.case.client.delete(f"/api/models/architectures/{fake_arch_id}")
        assert blocked_del.status_code == 409
        assert (
            blocked_del.json()["diagnostics"][0]["rule"] == "model_architecture.has_bound_weights"
        )

        # 3. 将权重解绑为独立模型（arch_id=None），物理路径保持不变；随后安全删除误建架构且磁盘文件完好。
        detached = env.case.client.patch(
            f"/api/models/weights/{w_id}",
            json={"arch_id": None, "description": "VLM 通用基座模型"},
        )
        assert detached.status_code == 200, detached.text
        detached_body = detached.json()
        assert detached_body["arch_id"] is None
        assert detached_body["arch_name"] is None
        assert detached_body["arch_slug"] is None
        assert detached_body["full_disk_path"] == str(qwen_vl_dir)

        del_ok = env.case.client.delete(f"/api/models/architectures/{fake_arch_id}")
        assert del_ok.status_code == 200, del_ok.text
        assert del_ok.json()["slug"] == "qwen"
        assert weight_bin.is_file()
        assert env.case.client.get(f"/api/models/architectures/{fake_arch_id}").status_code == 404

        # 4. 独立模型目录一级扫描：自动刷新已解绑权重大小，并发现未登记的 Qwen-Image-Edit-2511 供一键预填登记。
        scan_resp = env.case.client.post(
            "/api/models/weights/scan",
            json={"storage_root_name": "weights_pub", "base_rel_dir": "qwen"},
        )
        assert scan_resp.status_code == 202, scan_resp.text
        assert env.run_job(scan_resp.json()["job_id"]) == JobOutcome.SUCCEEDED

        latest_scan = env.case.client.get(
            "/api/models/weights/scan/latest",
            params={"storage_root_name": "weights_pub", "base_rel_dir": "qwen"},
        )
        assert latest_scan.status_code == 200
        snap = latest_scan.json()["snapshot"]
        assert snap["arch_id"] is None
        assert snap["existing_updated"] == 1
        assert [c["storage_rel_path"] for c in snap["unregistered_candidates"]] == [
            "Qwen-Image-Edit-2511"
        ]

        created_standalone = env.case.client.post(
            "/api/models/weights",
            json={
                "arch_id": None,
                "storage_root_name": "weights_pub",
                "base_rel_dir": "qwen",
                "name": "Qwen-Image-Edit-2511",
                "storage_rel_path": "Qwen-Image-Edit-2511",
                "weight_kind": "base",
            },
        )
        assert created_standalone.status_code == 201, created_standalone.text
        assert created_standalone.json()["disk_status"] == "present"
        assert created_standalone.json()["arch_id"] is None

        # 5. 独立模型重名拦截（409）与 standalone_only=true 筛选。
        dup_standalone = env.case.client.post(
            "/api/models/weights",
            json={
                "arch_id": None,
                "storage_root_name": "weights_pub",
                "base_rel_dir": "sam",
                "name": "Qwen3-VL-4B-Instruct",
                "storage_rel_path": "sam2_tiny",
            },
        )
        assert dup_standalone.status_code == 409

        standalone_list = env.case.client.get(
            "/api/models/weights", params={"standalone_only": "true"}
        )
        assert standalone_list.status_code == 200
        assert {item["name"] for item in standalone_list.json()["items"]} == {
            "Qwen3-VL-4B-Instruct",
            "Qwen-Image-Edit-2511",
        }


def test_dataset_validation_readonly_root_vs_member_acl_errors(tmp_path: Path) -> None:
    """验证契约：只读盘提交或执行检查均给出终端/迁移引导，可写盘缺读写权仍引导管理员授权。"""
    with _model_api_env(tmp_path) as env:
        alice = add_actor(env.case, name="alice")
        alice_id = alice.identity.account.account_id

        ro_dir = env.data_pub / "libero_object"
        (ro_dir / "meta").mkdir(parents=True)
        (ro_dir / "data").mkdir()
        (ro_dir / "meta/info.json").write_text("{}", encoding="utf-8")
        insert_indexed_ds(
            env.case.engine,
            dataset_id="dataset-ro",
            name="libero_object",
            data_signature="sig-ro-api",
            sources=(("原始数据", "data_pub", ro_dir),),
        )

        # 构造挂在可写存储根（weights_pub，member 默认只有 read）上的数据集。
        rw_dir = env.weights_pub / "lerobot_writable_root"
        (rw_dir / "meta").mkdir(parents=True)
        (rw_dir / "data").mkdir()
        (rw_dir / "meta/info.json").write_text("{}", encoding="utf-8")
        insert_indexed_ds(
            env.case.engine,
            dataset_id="dataset-rw",
            name="lerobot_writable_root",
            data_signature="sig-rw-api",
            sources=(("原始数据", "weights_pub", rw_dir),),
        )

        # 1. 普通成员对只读存储盘提交检查：同步 403 且明确提示只读盘无法写入，给出终端与迁移引导。
        assert env.case.login("alice", _MEMBER_SECRET).status_code == 200
        member_ro_resp = env.case.client.post(
            "/api/jobs",
            json={
                "type_name": "dataset_validation",
                "parameters": {"dataset_id": "dataset-ro", "rate_tol": 0.001},
            },
        )
        assert member_ro_resp.status_code == 403
        member_ro_diag = member_ro_resp.json()["diagnostics"][0]
        assert member_ro_diag["rule"] == "dataset_validation.readonly_root"
        assert "只读" in member_ro_diag["actual"]
        assert f"rdp inspect-lerobot --deep {ro_dir} --rate-tol" in member_ro_diag["next_step"]
        assert "nas_platform" in member_ro_diag["next_step"]
        assert "联系管理员" not in member_ro_diag["next_step"]

        # 2. 普通成员对可写盘但自身仅 read 权限的数据集提交检查：保留联系管理员授权引导。
        member_rw_resp = env.case.client.post(
            "/api/jobs",
            json={
                "type_name": "dataset_validation",
                "parameters": {"dataset_id": "dataset-rw", "rate_tol": 0.001},
            },
        )
        assert member_rw_resp.status_code == 403
        member_rw_diag = member_rw_resp.json()["diagnostics"][0]
        assert member_rw_diag["rule"] == "STORAGE_ROOT_ACL"
        assert "请联系管理员在存储根或账号权限页面授权" in member_rw_diag["next_step"]

        # 3. 管理员对只读盘提交并运行作业：作业失败诊断同样明确给出只读原因与终端/迁移引导。
        assert env.case.login().status_code == 200
        admin_ro_resp = env.case.client.post(
            "/api/jobs",
            json={
                "type_name": "dataset_validation",
                "parameters": {"dataset_id": "dataset-ro", "rate_tol": 0.001},
            },
        )
        assert admin_ro_resp.status_code == 201
        job_id = admin_ro_resp.json()["job_id"]
        assert env.run_job(job_id) == JobOutcome.FAILED
        job_detail = env.case.client.get(f"/api/jobs/{job_id}").json()
        admin_diag = job_detail["diagnostics"][0]["samples"][0]
        assert admin_diag["rule"] == "dataset_validation.readonly_root"
        assert f"rdp inspect-lerobot --deep {ro_dir} --rate-tol" in admin_diag["next_step"]
        assert "联系管理员" not in admin_diag["next_step"]
        assert alice_id > 0


def test_dataset_validation_api_rate_tol_validation_and_debug_diagnostics(tmp_path: Path) -> None:
    """验证契约：接口提交 dataset_validation 必填 rate_tol，运行态不落盘，致命退出保留完整诊断。"""
    import sys

    with _model_api_env(tmp_path) as env:
        assert env.case.login().status_code == 200
        ds_dir = env.weights_pub / "api_val_ds"
        (ds_dir / "meta").mkdir(parents=True)
        (ds_dir / "data").mkdir()
        (ds_dir / "meta/info.json").write_text("{}", encoding="utf-8")
        insert_indexed_ds(
            env.case.engine,
            dataset_id="dataset-api-val",
            name="api_val_ds",
            data_signature="sig-api-val",
            sources=(("原始数据", "weights_pub", ds_dir),),
        )

        # 缺少或非法 rate_tol 必须在提交入口即被 422 拒绝，禁止默认填 0.001。
        for bad_params in (
            {"dataset_id": "dataset-api-val"},
            {"dataset_id": "dataset-api-val", "rate_tol": -0.001},
            {"dataset_id": "dataset-api-val", "rate_tol": 1.0},
            {"dataset_id": "dataset-api-val", "rate_tol": "0.001"},
            {"dataset_id": "dataset-api-val", "rate_tol": True},
        ):
            bad_resp = env.case.client.post(
                "/api/jobs",
                json={"type_name": "dataset_validation", "parameters": bad_params},
            )
            assert bad_resp.status_code == 422

        # 合法参数提交后处于 queued，尚未写入任何 report.json。
        ok_resp = env.case.client.post(
            "/api/jobs",
            json={
                "type_name": "dataset_validation",
                "parameters": {"dataset_id": "dataset-api-val", "rate_tol": 0.003},
            },
        )
        assert ok_resp.status_code == 201
        ok_job = ok_resp.json()
        assert ok_job["state"] == "queued"
        assert ok_job["parameters"]["rate_tol"] == 0.003
        assert not (ds_dir / "report.json").exists()

        # 模拟工具非零退出并输出错误堆栈到 stderr，验证接口返回的 job.diagnostics 完整保留 Debug 信息。
        tool_bin = tmp_path / "nav/工具/lerobot_validator/bin/lerobot_validator"
        tool_bin.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "sys.stderr.write('lerobot_validator: error: simulated fatal error\\n')\n"
            "sys.exit(2)\n",
            encoding="utf-8",
        )
        assert env.run_job(ok_job["job_id"]) == JobOutcome.FAILED
        assert not (ds_dir / "report.json").exists()
        detail = env.case.client.get(f"/api/jobs/{ok_job['job_id']}").json()
        diag = detail["diagnostics"][0]["samples"][0]
        objs = {item["key"]: item["value"] for item in diag["objects"]}
        assert objs["returncode"] == "2"
        assert objs["directory"] == str(ds_dir)
        assert "--rate-tol 0.003" in objs["command"]
        assert "simulated fatal error" in objs["stderr_tail"]

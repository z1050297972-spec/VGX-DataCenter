"""模型架构准入检测与 NAS 权重仓库 HTTP 接口端到端测试（M2-B）。

所有测试基于临时 SQLite 数据库、临时模拟存储根目录与 FastAPI TestClient，
不触碰真实存储挂载点或宿主服务。
"""

import json
import math
import os
import stat
import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from importlib import import_module
from pathlib import Path
from threading import Event, Lock
from typing import Any, cast
from zoneinfo import ZoneInfo

from httpx import Client
from pydantic import SecretStr
from sqlalchemy import select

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
from rdp.jobs.datasets.models import DatasetRow, DatasetScanRow, EntryRow, SourceRow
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


def _make_fake_ffprobe(tmp_path: Path) -> str:
    """构造测试用模拟 ffprobe 可执行脚本，返回 0 B-frames h264 640x480 流。"""
    script = tmp_path / "fake_ffprobe_api.py"
    payload = {
        "streams": [
            {
                "codec_name": "h264",
                "width": 640,
                "height": 480,
                "has_b_frames": 0,
                "duration": "2.0",
            }
        ],
        "format": {"duration": "2.0"},
    }
    script.write_text(
        f"#!{sys.executable}\nimport json\nprint(json.dumps({payload!r}))\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(script)


def _write_lerobot_subset(root: Path, *, codebase_version: str = "v2.1") -> Path:
    """构造可通过 LingBot-VLA v2 准入检测的最小 LeRobot 数据子集。"""
    pa = import_module("pyarrow")
    pq = import_module("pyarrow.parquet")
    (root / "meta").mkdir(parents=True, exist_ok=True)
    features: dict[str, Any] = {
        "observation.state": {"dtype": "float32", "shape": [4], "names": ["s0", "s1", "s2", "s3"]},
        "action": {"dtype": "float32", "shape": [4], "names": ["a0", "a1", "a2", "a3"]},
    }
    for idx in range(3):
        features[f"observation.images.cam_{idx}"] = {
            "dtype": "video",
            "shape": [480, 640, 3],
            "names": ["height", "width", "channels"],
            "info": {"video.codec": "h264", "video.fps": 30.0, "video.is_depth_map": False},
        }
    info = {
        "codebase_version": codebase_version,
        "robot_type": "r1lite",
        "fps": 30.0,
        "total_episodes": 2,
        "total_frames": 120,
        "total_tasks": 1,
        "chunks_size": 1000,
        "data_path": "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet",
        "video_path": "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4",
        "features": features,
    }
    (root / "meta/info.json").write_text(json.dumps(info), encoding="utf-8")
    (root / "meta/tasks.jsonl").write_text(
        json.dumps({"task_index": 0, "task": "pick mug"}) + "\n", encoding="utf-8"
    )
    episodes: list[str] = []
    for ep in range(2):
        episodes.append(json.dumps({"episode_index": ep, "tasks": ["pick mug"], "length": 60}))
        states = [[math.sin((ep * 60 + f) * 0.1) + 0.1 * d for d in range(4)] for f in range(60)]
        actions = [
            [math.sin((ep * 60 + f) * 0.1) + 0.5 + 0.1 * d for d in range(4)] for f in range(60)
        ]
        parquet_path = root / f"data/chunk-000/episode_{ep:06d}.parquet"
        parquet_path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(
            pa.table(
                {
                    "episode_index": [ep] * 60,
                    "frame_index": list(range(60)),
                    "timestamp": [f / 30.0 for f in range(60)],
                    "task_index": [0] * 60,
                    "observation.state": states,
                    "action": actions,
                }
            ),
            parquet_path,
        )
        for idx in range(3):
            vf = root / f"videos/chunk-000/observation.images.cam_{idx}/episode_{ep:06d}.mp4"
            vf.parent.mkdir(parents=True, exist_ok=True)
            vf.write_bytes(b"mp4")
    (root / "meta/episodes.jsonl").write_text("\n".join(episodes) + "\n", encoding="utf-8")
    (root / "meta/stats.json").write_text(json.dumps({"action": {"mean": [0.0]}}), encoding="utf-8")
    return root


def _seed_dataset(
    env: _ModelApiEnv,
    dataset_id: str,
    *,
    sources: list[tuple[str, Path]],
    signature: str = "sig-v1",
) -> None:
    """在测试库内写入数据集、入口与来源路径（模拟已完成一次扫描）。"""
    with session_scope(env.case.engine) as session:
        scan = session.scalar(select(DatasetScanRow).limit(1))
        if scan is None:
            scan = DatasetScanRow(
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
            session.add(scan)
            session.flush()
        ep = f"数据集/{dataset_id}"
        session.add(
            DatasetRow(
                dataset_id=dataset_id,
                name=dataset_id,
                canonical_entry_path=ep,
                scan_id=scan.scan_id,
                fingerprint={"entries": []},
                data_origin="real",
                recorded_size_bytes=None,
                size_bytes=2048,
                size_checked_at=NOW,
                scene=[],
                tasks=[],
                robot_model="r1lite",
                fps=30,
                data_signature=signature,
            )
        )
        session.flush()
        session.add(
            EntryRow(
                path=ep,
                dataset_id=dataset_id,
                scan_id=scan.scan_id,
                view="dataset",
                format=None,
                version=None,
                name=dataset_id,
                dataset_roots=[str(path) for _, path in sources],
                provenance_present=False,
                fingerprint={"path": ep, "links": []},
                recorded_size_bytes=None,
                size_bytes=2048,
                size_checked_at=NOW,
                aria2_count=0,
                incomplete_count=0,
            )
        )
        session.flush()
        for ordinal, (root_name, path) in enumerate(sources):
            session.add(
                SourceRow(
                    entry_path=ep,
                    ordinal=ordinal,
                    source_id=f"{dataset_id}-src-{ordinal}",
                    original_path=str(path),
                    direct_path=str(path),
                    derived_entry_path=str(path),
                    format="lerobot",
                    version="2.1",
                    validation_status=None,
                    storage_root_name=root_name,
                    status="available",
                    checked_at=NOW,
                    robot_type="r1lite",
                    fps=30.0,
                    fps_rounded=30,
                    codebase_version="v2.1",
                    meta_checked_at=NOW,
                )
            )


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
    ffprobe_bin = _make_fake_ffprobe(tmp_path)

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
            ffprobe_bin=ffprobe_bin,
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
        new_spec["min_cameras_warn"] = 4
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


def test_model_api_admission_matrix_review_manifest_acl_and_dataset_summary(tmp_path: Path) -> None:
    """契约：准入检测端到端、人工复核、ACL 跨根子集裁剪清单导出、涉密数据集/权重 403 与数据集详情穿透摘要。"""
    with _model_api_env(tmp_path) as env:
        add_actor(env.case, name="alice")
        assert env.case.login().status_code == 200

        # 准备三类数据集：公开、涉密、跨根混合（一个公开子集 + 一个涉密子集）。
        pub_dir = _write_lerobot_subset(env.data_pub / "ds_pub")
        sec_dir = _write_lerobot_subset(env.data_sec / "ds_sec")
        mixed_pub_dir = _write_lerobot_subset(env.data_pub / "ds_mixed_pub")
        mixed_sec_dir = _write_lerobot_subset(env.data_sec / "ds_mixed_sec")

        _seed_dataset(env, "ds_pub", sources=[("data_pub", pub_dir)])
        _seed_dataset(env, "ds_sec", sources=[("data_sec", sec_dir)])
        _seed_dataset(
            env,
            "ds_mixed",
            sources=[("data_pub", mixed_pub_dir), ("data_sec", mixed_sec_dir)],
        )

        # 创建两个架构：公开权重根上的 lingbot 与涉密权重根上的 secret_arch。
        arch_pub_id = env.case.client.post(
            "/api/models/architectures",
            json={
                "slug": "lingbot_pub",
                "name": "LingBot Public",
                "storage_root_name": "weights_pub",
                "base_rel_dir": "lingbot_pub",
                "template_id": "lingbot_vla_v2",
            },
        ).json()["arch_id"]
        arch_sec_id = env.case.client.post(
            "/api/models/architectures",
            json={
                "slug": "secret_arch",
                "name": "Secret Arch",
                "storage_root_name": "weights_sec",
                "base_rel_dir": "secret_arch",
                "template_id": "lingbot_vla_v2",
            },
        ).json()["arch_id"]

        # 分别在公开根与涉密根登记关联 ds_pub 的权重。
        w_pub_id = env.case.client.post(
            "/api/models/weights",
            json={
                "arch_id": arch_pub_id,
                "name": "Pub Weight",
                "storage_rel_path": "w_pub",
                "dataset_ids": ["ds_pub"],
            },
        ).json()["weight_id"]
        w_sec_id = env.case.client.post(
            "/api/models/weights",
            json={
                "arch_id": arch_sec_id,
                "name": "Sec Weight",
                "storage_rel_path": "w_sec",
                "dataset_ids": ["ds_pub"],
            },
        ).json()["weight_id"]

        # 管理员触发 3 个数据集的自动准入检测并同步执行。
        check_job = env.case.client.post(
            f"/api/models/architectures/{arch_pub_id}/checks",
            json={"dataset_ids": ["ds_pub", "ds_sec", "ds_mixed"], "deep": False},
        )
        assert check_job.status_code == 202
        assert env.run_job(check_job.json()["job_id"]) == JobOutcome.SUCCEEDED

        # 管理员读取准入矩阵：看到全部 3 个 fresh pass 数据集。
        admin_matrix = env.case.client.get(
            f"/api/models/architectures/{arch_pub_id}/admission-matrix"
        )
        assert admin_matrix.status_code == 200
        admin_items = {row["dataset_id"]: row for row in admin_matrix.json()["items"]}
        assert set(admin_items) == {"ds_pub", "ds_sec", "ds_mixed"}
        assert admin_items["ds_pub"]["freshness"] == "fresh"
        assert admin_items["ds_pub"]["auto_verdict"] == "pass"

        # 管理员保存 ds_pub 人工复核放行。
        review_resp = env.case.client.put(
            f"/api/models/architectures/{arch_pub_id}/checks/ds_pub/review",
            json={
                "pipeline_decision": "ready",
                "decision_note": "视觉与关节维度复核无误",
                "manual_checklist": [
                    {"key": "joint_semantics", "status": "pass", "note": "r1lite 4D"},
                ],
            },
        )
        assert review_resp.status_code == 200
        assert review_resp.json()["pipeline_decision"] == "ready"

        # 管理员导出通过清单：ds_mixed 包含公开和涉密 2 个子集。
        admin_manifest = env.case.client.get(f"/api/models/architectures/{arch_pub_id}/manifest")
        assert admin_manifest.status_code == 200
        admin_ds = {d["dataset_id"]: d for d in admin_manifest.json()["datasets"]}
        assert set(admin_ds) == {"ds_pub", "ds_sec", "ds_mixed"}
        assert len(admin_ds["ds_mixed"]["passed_subsets"]) == 2

        # 切到普通成员 alice（无权访问 data_sec 和 weights_sec）。
        assert env.case.login("alice", _MEMBER_SECRET).status_code == 200

        # 1. 成员查准入矩阵：彻底看不见 ds_sec，仅见 ds_pub 与 ds_mixed。
        member_matrix = env.case.client.get(
            f"/api/models/architectures/{arch_pub_id}/admission-matrix"
        )
        assert member_matrix.status_code == 200
        assert {row["dataset_id"] for row in member_matrix.json()["items"]} == {
            "ds_pub",
            "ds_mixed",
        }

        # 2. 成员直接查/提交/审核 ds_sec 一律 403。
        assert (
            env.case.client.get(
                f"/api/models/architectures/{arch_pub_id}/checks/ds_sec"
            ).status_code
            == 403
        )
        assert (
            env.case.client.post(
                f"/api/models/architectures/{arch_pub_id}/checks",
                json={"dataset_ids": ["ds_sec"]},
            ).status_code
            == 403
        )
        assert (
            env.case.client.put(
                f"/api/models/architectures/{arch_pub_id}/checks/ds_sec/review",
                json={"pipeline_decision": "rejected"},
            ).status_code
            == 403
        )
        assert env.case.client.get("/api/models/datasets/ds_sec/summary").status_code == 403

        # 3. 成员查跨根 ds_mixed 检测详情与清单导出：涉密根侧子集被彻底裁剪，绝不泄露路径。
        mixed_detail = env.case.client.get(
            f"/api/models/architectures/{arch_pub_id}/checks/ds_mixed"
        )
        assert mixed_detail.status_code == 200
        subset_roots = {
            s["storage_root_name"] for s in mixed_detail.json()["auto_report"]["subsets"]
        }
        assert subset_roots == {"data_pub"}

        member_manifest = env.case.client.get(f"/api/models/architectures/{arch_pub_id}/manifest")
        assert member_manifest.status_code == 200
        m_ds = {d["dataset_id"]: d for d in member_manifest.json()["datasets"]}
        assert set(m_ds) == {"ds_pub", "ds_mixed"}
        assert [s["storage_root_name"] for s in m_ds["ds_mixed"]["passed_subsets"]] == ["data_pub"]

        # 4. 成员查涉密权重详情 403；查架构列表屏蔽 secret_arch 路径；查 ds_pub 摘要仅见公开权重。
        assert env.case.client.get(f"/api/models/weights/{w_sec_id}").status_code == 403
        assert env.case.client.get(f"/api/models/weights/{w_pub_id}").status_code == 200
        assert (
            env.case.client.get(
                f"/api/models/architectures/{arch_sec_id}/weights/scan/latest"
            ).status_code
            == 403
        )

        member_archs = {
            a["arch_id"]: a
            for a in env.case.client.get("/api/models/architectures").json()["items"]
        }
        assert member_archs[arch_sec_id]["storage_root_name"] is None
        assert member_archs[arch_sec_id]["weight_count"] == 0

        summary = env.case.client.get("/api/models/datasets/ds_pub/summary")
        assert summary.status_code == 200
        summary_body = summary.json()
        assert [w["weight_id"] for w in summary_body["weights"]] == [w_pub_id]
        assert any(
            c["arch_id"] == arch_pub_id and c["pipeline_decision"] == "ready"
            for c in summary_body["checks"]
        )


def test_model_api_manifest_enhanced_fields_save_acl_and_prune(tmp_path: Path) -> None:
    """契约：GET /manifest 支持新旧筛选参数与增强字段，POST /manifest/save 原子落盘、严格遵守 ACL 并保留最新 50 份。"""
    with _model_api_env(tmp_path) as env:
        add_actor(env.case, name="alice")
        assert env.case.login().status_code == 200

        pub_dir = _write_lerobot_subset(env.data_pub / "libero_v3" / "libero_10")
        sec_dir = _write_lerobot_subset(env.data_sec / "ds_sec")
        mixed_pub_dir = _write_lerobot_subset(env.data_pub / "mixed_pub")
        mixed_sec_dir = _write_lerobot_subset(env.data_sec / "mixed_sec")

        _seed_dataset(env, "ds_pub", sources=[("data_pub", pub_dir)])
        _seed_dataset(env, "ds_sec", sources=[("data_sec", sec_dir)])
        _seed_dataset(
            env,
            "ds_mixed",
            sources=[("data_pub", mixed_pub_dir), ("data_sec", mixed_sec_dir)],
        )

        arch_id = env.case.client.post(
            "/api/models/architectures",
            json={
                "slug": "lingbot_export",
                "name": "LingBot Export",
                "storage_root_name": "weights_pub",
                "base_rel_dir": "lingbot_export",
                "template_id": "lingbot_vla_v2",
            },
        ).json()["arch_id"]

        check_job = env.case.client.post(
            f"/api/models/architectures/{arch_id}/checks",
            json={"dataset_ids": ["ds_pub", "ds_sec", "ds_mixed"], "deep": False},
        )
        assert check_job.status_code == 202
        assert env.run_job(check_job.json()["job_id"]) == JobOutcome.SUCCEEDED

        review_resp = env.case.client.put(
            f"/api/models/architectures/{arch_id}/checks/ds_pub/review",
            json={"pipeline_decision": "ready", "decision_note": "可入训"},
        )
        assert review_resp.status_code == 200

        # 1. GET /manifest 增强字段与新旧筛选参数兼容。
        full_resp = env.case.client.get(f"/api/models/architectures/{arch_id}/manifest")
        assert full_resp.status_code == 200
        full_body = full_resp.json()
        assert full_body["schema_version"] == "1.0"
        assert full_body["export_filters"] == {
            "include_warn": True,
            "only_ready": False,
            "exclude_stale": False,
            "dataset_ids": [],
            "subset_paths": [],
        }
        full_by_id = {d["dataset_id"]: d for d in full_body["datasets"]}
        assert full_by_id["ds_pub"]["robot_model"] == "r1lite"
        pub_sub = full_by_id["ds_pub"]["passed_subsets"][0]
        assert pub_sub["state_dim"] == 4
        assert pub_sub["action_dim"] == 4
        assert pub_sub["subset_rel_path"] == "libero_v3/libero_10"

        ready_new = env.case.client.get(
            f"/api/models/architectures/{arch_id}/manifest",
            params={"only_ready": "true", "exclude_stale": "true"},
        )
        assert ready_new.status_code == 200
        assert [d["dataset_id"] for d in ready_new.json()["datasets"]] == ["ds_pub"]
        assert ready_new.json()["export_filters"] == {
            "include_warn": True,
            "only_ready": True,
            "exclude_stale": True,
            "dataset_ids": [],
            "subset_paths": [],
        }
        ready_legacy = env.case.client.get(
            f"/api/models/architectures/{arch_id}/manifest",
            params={"only_ready_decision": "true", "only_fresh": "true"},
        )
        assert ready_legacy.status_code == 200
        assert ready_legacy.json()["datasets"] == ready_new.json()["datasets"]
        assert ready_legacy.json()["export_filters"] == ready_new.json()["export_filters"]

        # 2. 管理员调用 POST /manifest/save：原子落盘并返回可直读文件路径。
        saved_admin = env.case.client.post(
            f"/api/models/architectures/{arch_id}/manifest/save",
            json={"include_warn": True, "only_ready": True, "exclude_stale": True},
        )
        assert saved_admin.status_code == 200, saved_admin.text
        admin_body = saved_admin.json()
        admin_file = Path(admin_body["file_path"])
        assert admin_file.parent == env.paths.root / "model-manifests"
        assert admin_file.name == admin_body["filename"]
        assert admin_file.name.startswith("lingbot_export-") and admin_file.name.endswith(".json")
        assert admin_file.is_file()
        assert admin_file.stat().st_size == admin_body["size_bytes"]
        assert json.loads(admin_file.read_text(encoding="utf-8")) == admin_body["manifest"]

        # 3. 成员调用 POST /manifest/save：严格遵守 ACL 隔离，落盘 JSON 不含涉密根或 ds_sec。
        assert env.case.login("alice", _MEMBER_SECRET).status_code == 200
        saved_member = env.case.client.post(
            f"/api/models/architectures/{arch_id}/manifest/save",
            json={"include_warn": True, "only_ready": False, "exclude_stale": False},
        )
        assert saved_member.status_code == 200, saved_member.text
        member_file = Path(saved_member.json()["file_path"])
        member_text = member_file.read_text(encoding="utf-8")
        assert str(env.data_sec) not in member_text
        assert "ds_sec" not in member_text
        member_json = json.loads(member_text)
        assert {d["dataset_id"] for d in member_json["datasets"]} == {"ds_pub", "ds_mixed"}
        assert [
            s["storage_root_name"]
            for d in member_json["datasets"]
            if d["dataset_id"] == "ds_mixed"
            for s in d["passed_subsets"]
        ] == ["data_pub"]

        # 3b. 成员调用 POST /checks/auto-review：仅初审可见且仍处于 pending_review 的 ds_mixed。
        _assert_member_auto_review(env, arch_id)

        # 4. 历史导出文件超过 50 个时按修改时间自动清理最旧文件，始终保留最新文件。
        manifests_dir = env.paths.root / "model-manifests"
        oldest = manifests_dir / "legacy-20250101T000000Z-00000000.json"
        for idx in range(52):
            old_file = manifests_dir / f"legacy-20250101T000000Z-{idx:08x}.json"
            old_file.write_text("{}", encoding="utf-8")
            ts = 1_700_000_000 + idx
            os.utime(old_file, (ts, ts))
        pruned_resp = env.case.client.post(
            f"/api/models/architectures/{arch_id}/manifest/save", json={}
        )
        assert pruned_resp.status_code == 200
        assert Path(pruned_resp.json()["file_path"]).is_file()
        assert not oldest.exists()
        assert len(list(manifests_dir.glob("*.json"))) == 50

        # 5. 支持按勾选 dataset_ids 与 subset_paths 切片导出并重算 dataset_count/subset_count，且严格遵守 ACL。
        assert env.case.login().status_code == 200
        sliced_get = env.case.client.get(
            f"/api/models/architectures/{arch_id}/manifest",
            params=[
                ("dataset_ids", "ds_mixed"),
                ("subset_paths", str(mixed_pub_dir)),
            ],
        )
        assert sliced_get.status_code == 200, sliced_get.text
        sliced_body = sliced_get.json()
        assert sliced_body["dataset_count"] == 1
        assert sliced_body["subset_count"] == 1
        assert [d["dataset_id"] for d in sliced_body["datasets"]] == ["ds_mixed"]
        assert [s["subset_path"] for s in sliced_body["datasets"][0]["passed_subsets"]] == [
            str(mixed_pub_dir)
        ]
        assert sliced_body["export_filters"]["dataset_ids"] == ["ds_mixed"]
        assert sliced_body["export_filters"]["subset_paths"] == [str(mixed_pub_dir)]

        sliced_save = env.case.client.post(
            f"/api/models/architectures/{arch_id}/manifest/save",
            json={
                "include_warn": True,
                "only_ready": False,
                "exclude_stale": False,
                "dataset_ids": ["ds_mixed"],
                "subset_paths": [str(mixed_pub_dir)],
            },
        )
        assert sliced_save.status_code == 200, sliced_save.text
        assert sliced_save.json()["manifest"]["dataset_count"] == 1
        assert sliced_save.json()["manifest"]["subset_count"] == 1

        # 成员即便显式传入禁访数据集或涉密子集路径，也绝不泄露。
        assert env.case.login("alice", _MEMBER_SECRET).status_code == 200
        member_sliced = env.case.client.get(
            f"/api/models/architectures/{arch_id}/manifest",
            params=[
                ("dataset_ids", "ds_sec"),
                ("dataset_ids", "ds_mixed"),
                ("subset_paths", str(mixed_sec_dir)),
            ],
        )
        assert member_sliced.status_code == 200
        assert member_sliced.json()["dataset_count"] == 0
        assert member_sliced.json()["subset_count"] == 0

        # 6. 权重列表直接返回 ACL 过滤后的 dataset_names，避免前端 N+1 查询且绝不泄露禁访数据集名称。
        assert env.case.login().status_code == 200
        w_resp = env.case.client.post(
            "/api/models/weights",
            json={
                "arch_id": arch_id,
                "name": "ckpt_with_names",
                "storage_rel_path": "ckpt_with_names",
                "weight_kind": "base",
                "dataset_ids": ["ds_pub", "ds_sec"],
            },
        )
        assert w_resp.status_code == 201, w_resp.text
        admin_weights = env.case.client.get("/api/models/weights").json()["items"]
        assert admin_weights[0]["dataset_names"] == {
            "ds_pub": "ds_pub",
            "ds_sec": "ds_sec",
        }
        assert env.case.login("alice", _MEMBER_SECRET).status_code == 200
        member_weights = env.case.client.get("/api/models/weights").json()["items"]
        assert member_weights[0]["dataset_ids"] == ["ds_pub"]
        assert member_weights[0]["dataset_names"] == {"ds_pub": "ds_pub"}


def _assert_member_auto_review(env: Any, arch_id: int) -> None:
    """验证成员调用智能初审严格遵守存储根 ACL 且不覆盖既有人工审核备注。"""
    auto_rev = env.case.client.post(
        f"/api/models/architectures/{arch_id}/checks/auto-review", json={}
    )
    assert auto_rev.status_code == 200, auto_rev.text
    auto_body = auto_rev.json()
    assert auto_body["reviewed_count"] == 1
    assert auto_body["ready_count"] == 1
    assert auto_body["needs_adaptation_count"] == 0
    pub_detail = env.case.client.get(f"/api/models/architectures/{arch_id}/checks/ds_pub").json()
    assert pub_detail["decision_note"] == "可入训"
    mixed_detail = env.case.client.get(
        f"/api/models/architectures/{arch_id}/checks/ds_mixed"
    ).json()
    assert mixed_detail["pipeline_decision"] == "ready"


def test_save_manifest_state_dir_fallback_and_unconfigured_error(tmp_path: Path) -> None:
    """契约：未传 state_dir 时回退取 app.state.paths.root；两者均缺失时返回结构化 502 且不影响其他接口。"""
    state_dir = tmp_path / "fallback_state"
    nav_root = tmp_path / "nav"
    nav_root.mkdir(parents=True, exist_ok=True)
    with api_case(state_dir) as base:
        paths = state_paths(PlatformConfig(state_dir=state_dir, nav_root=nav_root), ())
        initialize_state(paths)

        # 1. 未装配 state_dir / paths 时 POST /manifest/save 报结构化 502，其他接口仍正常。
        app_no_state = create_app(None, database=base.engine, clock=base.clock)
        app_no_state.state.account_service = base.service
        configure_models(app_no_state, engine=base.engine)
        with TestClient(
            app_no_state, raise_server_exceptions=False, headers={"Origin": "http://testserver"}
        ) as client_no_state:
            case_no_state = replace(base, app=app_no_state, client=cast(Client, client_no_state))
            assert case_no_state.login().status_code == 200
            arch_resp = case_no_state.client.post(
                "/api/models/architectures",
                json={
                    "slug": "no_state_arch",
                    "name": "No State Arch",
                    "inherit_default_storage": False,
                },
            )
            assert arch_resp.status_code == 201
            arch_id = int(arch_resp.json()["arch_id"])
            save_err = case_no_state.client.post(
                f"/api/models/architectures/{arch_id}/manifest/save", json={}
            )
            assert save_err.status_code == 502
            assert save_err.json()["diagnostics"][0]["rule"] == "models.configuration"

        # 2. 未显式传 state_dir 但设置 app.state.paths 时，回退写入 app.state.paths.root/model-manifests/。
        app_paths_only = create_app(None, database=base.engine, clock=base.clock)
        app_paths_only.state.account_service = base.service
        app_paths_only.state.paths = paths
        configure_models(app_paths_only, engine=base.engine)
        with TestClient(
            app_paths_only, raise_server_exceptions=False, headers={"Origin": "http://testserver"}
        ) as client_paths:
            case_paths = replace(base, app=app_paths_only, client=cast(Client, client_paths))
            assert case_paths.login().status_code == 200
            save_ok = case_paths.client.post(
                f"/api/models/architectures/{arch_id}/manifest/save", json={}
            )
            assert save_ok.status_code == 200, save_ok.text
            saved_file = Path(str(save_ok.json()["file_path"]))
            assert saved_file.parent == paths.root / "model-manifests"
            assert saved_file.is_file()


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

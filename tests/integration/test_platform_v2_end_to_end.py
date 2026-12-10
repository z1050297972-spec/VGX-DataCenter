"""Platform v2 跨功能端到端联调测试（F1 存储同步、F2 模型架构与权重、F3 动态存储根与 ACL）。

在统一装配的 Web（FastAPI）+ Worker（真实作业执行器）+ 临时导航层 + 动态存储根提供器环境中，
不触碰宿主真实存储目录，全面验证 4 条跨功能契约链路：
1. F3 动态改根路径（A -> B）→ F1 路径迁移精准折叠与勾选应用（100% 保留人工标注并收口迁移单）；
2. F2 混合根建架构目录并登记权重 → F1 第 2 层动态排除（weight_dir 诊断）+ F3 删根/改用途硬阻断；
3. F1 同步入库 → data_signature 驱动 F2 准入新鲜度（fresh / stale_data / stale_both / dataset_removed）
   + 索引重建永久表持久性 + 安全移入 已移除/；
4. F3 彻底隔离 ACL → F1 全端点 403、F2 矩阵/权重/跨根清单严格裁剪与 Worker 撤权前复验中止。
"""

from __future__ import annotations

import json
import math
import shutil
import stat
import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from importlib import import_module
from pathlib import Path
from threading import Event, Lock
from typing import Any, cast
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from httpx import Client
from pydantic import SecretStr
from sqlalchemy import select

from rdp.api import create_app
from rdp.api.datasets import configure_datasets
from rdp.api.jobs import configure_jobs
from rdp.api.models import configure_models
from rdp.api.storage import configure_storage
from rdp.api.storage_sync import configure_storage_sync
from rdp.infra.config import PlatformConfig, StorageConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.state import StatePaths, initialize_state, state_paths
from rdp.infra.storage import (
    DeviceNumber,
    MountInspector,
    ProbeSystemAdapter,
    StorageAccessChecker,
    read_storage_root,
)
from rdp.jobs.dataset_browser.service import DatasetBrowserService
from rdp.jobs.datasets.index import replace_index
from rdp.jobs.datasets.models import DatasetRow, SourceRow
from rdp.jobs.datasets.rebuild import clear_index, plan_rebuild
from rdp.jobs.datasets.rescan import RescanDependencies
from rdp.jobs.datasets.types import JsonObject
from rdp.jobs.execution import ExecutionWork, ExecutorDependencies, execute_job
from rdp.jobs.model_registry import ModelRegistryDependencies
from rdp.jobs.models import JobRow
from rdp.jobs.navwrite.jsonio import dump_navigation_json
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.progress import ExecutionMonitor, ExecutionSignals
from rdp.jobs.records import claim_job
from rdp.jobs.registry import JobRegistry, production_registry
from rdp.jobs.schedules import ScheduleRegistry
from rdp.jobs.scheduling import resolve_scheduling
from rdp.jobs.scheduling_types import SchedulingCatalog
from rdp.jobs.service import JobService
from rdp.jobs.storage_sync.models import StorageSyncPreviewReport
from rdp.jobs.storage_sync.store import read_scan_report
from rdp.jobs.types import ExecutionMode, JobClock, JobRecord
from rdp.models.models import DatasetArchitectureCheckRow, ModelWeightRow
from rdp.storage_access import (
    PathMigrationStatus,
    StorageRootPathMigrationRow,
    StorageRootProvider,
)
from tests.accounts.account_api_support import ApiCase, add_actor, api_case
from tests.jobs.scheduling.jobs_scheduling_support import claim_fixture, resources_fixture
from tests.storage_sync.test_scanner import create_nav_dataset

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
_MEMBER_SECRET = SecretStr("member-updated-value")
_UUID_MIG = "10000000-1111-4111-8111-111111111111"
_UUID_MIXED = "20000000-2222-4222-8222-222222222222"
_UUID_CHAIN3 = "30000000-3333-4333-8333-333333333333"
_UUID_ROOT_A = "40000000-4444-4444-8444-444444444444"
_UUID_ROOT_B = "50000000-5555-4555-8555-555555555555"


class _EnvClock(JobClock):
    """复用测试主时钟的确定性作业时钟。"""

    def __init__(self, base: ApiCase) -> None:
        self._base = base
        self._mono = 100.0

    def now(self) -> datetime:
        return self._base.clock()

    def monotonic(self) -> float:
        self._mono += 0.01
        return self._mono


@dataclass
class PlatformV2Env:
    """统一装配 F1/F2/F3/数据集浏览与真实 Worker 执行器的全栈端到端环境。"""

    api: ApiCase
    paths: StatePaths
    nav_root: Path
    storage_base: Path
    rescan: RescanDependencies
    checker: StorageAccessChecker
    worker_registry: JobRegistry
    mount_lines: list[str]
    device_uuids: dict[DeviceNumber, str]
    clock: _EnvClock

    def register_mount(
        self,
        path: Path,
        *,
        major: int,
        minor: int,
        uuid: str,
        fs: str = "ext4",
        source: str = "/dev/sdb1",
    ) -> Path:
        """在临时目录中建好模拟存储根路径并向假挂载表登记其设备号与 UUID。"""
        path.mkdir(parents=True, exist_ok=True)
        self.mount_lines.append(f"20 1 {major}:{minor} / {path} rw shared:1 - {fs} {source} rw\n")
        self.device_uuids[DeviceNumber(major, minor)] = uuid
        return path

    def run_queued_job(self, job_id: int | str) -> JobRecord:
        """通过真实 Worker 执行链路领取并跑完单个排队作业，返回落库结果。"""
        numeric_id = int(job_id)
        with session_scope(self.api.engine) as session:
            record = claim_job(
                session, numeric_id, now=self.clock.now(), paths=self.paths, gpu_index=None
            )
        deps = ExecutorDependencies(
            engine=self.api.engine,
            registry=self.worker_registry,
            paths=self.paths,
            clock=self.clock,
            resources=resources_fixture(self.worker_registry),
            storage=self.checker,
        )
        work = ExecutionWork(record, ExecutionMode.FRESH, None, claim=claim_fixture(record, deps))
        result = execute_job(
            work,
            deps,
            ExecutionSignals(Event(), Event(), ExecutionMonitor([], None, Lock())),
        )
        assert result is not None
        return result

    def drain_queued_jobs(self) -> list[JobRecord]:
        """按提交顺序跑完当前数据库中的全部 queued 作业（如 F3 变更触发的重扫与大小统计）。"""
        completed: list[JobRecord] = []
        while True:
            with session_scope(self.api.engine, read_only=True) as session:
                next_id = session.scalar(
                    select(JobRow.job_id)
                    .where(JobRow.state == "queued")
                    .order_by(JobRow.job_id)
                    .limit(1)
                )
            if next_id is None:
                break
            completed.append(self.run_queued_job(next_id))
        return completed

    def create_storage_root(
        self,
        *,
        name: str,
        path: Path,
        uuid: str,
        writable: bool,
        usage_kind: str,
        default_member_permission: str = "read",
    ) -> dict[str, Any]:
        """经 F3 HTTP 接口动态新增存储根，并经真实 Worker 跑完其自动触发的重扫作业。"""
        resp = self.api.client.post(
            "/api/storage-roots",
            json={
                "name": name,
                "path": str(path),
                "mount_point": str(path),
                "uuid": uuid,
                "writable": writable,
                "usage_kind": usage_kind,
                "default_member_permission": default_member_permission,
            },
        )
        assert resp.status_code == 201, resp.text
        payload = cast(dict[str, Any], resp.json())
        if payload.get("rescan_job_id") is not None:
            rec = self.run_queued_job(str(payload["rescan_job_id"]))
            assert rec.summary is not None
            assert rec.summary.outcome in {
                JobOutcome.SUCCEEDED,
                JobOutcome.SUCCEEDED_WITH_WARNINGS,
            }
        return payload

    def run_sync_scan(
        self, root_names: list[str] | None = None
    ) -> tuple[int, StorageSyncPreviewReport]:
        """经 F1 HTTP 接口提交存储同步扫描并在真实 Worker 跑完，返回 (scan_job_id, 报告)。"""
        body: dict[str, object] = {} if root_names is None else {"root_names": root_names}
        resp = self.api.client.post("/api/storage-sync/scan", json=body)
        assert resp.status_code == 201, resp.text
        job_id = int(resp.json()["job_id"])
        rec = self.run_queued_job(job_id)
        assert rec.summary is not None
        assert rec.summary.outcome in {
            JobOutcome.SUCCEEDED,
            JobOutcome.SUCCEEDED_WITH_WARNINGS,
        }
        return job_id, read_scan_report(self.paths, job_id)

    def run_sync_apply(
        self,
        scan_job_id: int,
        items: list[dict[str, object]],
        *,
        batch_data_origin: str | None = None,
    ) -> JobRecord:
        """经 F1 HTTP 接口提交同步应用并在真实 Worker 跑完，返回最终作业记录。"""
        body: dict[str, object] = {"scan_job_id": str(scan_job_id), "items": items}
        if batch_data_origin is not None:
            body["batch_data_origin"] = batch_data_origin
        resp = self.api.client.post("/api/storage-sync/apply", json=body)
        assert resp.status_code == 201, resp.text
        rec = self.run_queued_job(int(resp.json()["job_id"]))
        assert rec.summary is not None
        assert rec.summary.outcome is JobOutcome.SUCCEEDED, rec.diagnostics
        return rec


def _make_fake_ffprobe(tmp_path: Path) -> str:
    """构造返回 0 B-frames h264 640x480 视频流信息的测试用模拟 ffprobe。"""
    script = tmp_path / "fake_ffprobe_e2e.py"
    payload = {
        "streams": [
            {
                "codec_name": "h264",
                "width": 640,
                "height": 480,
                "has_b_frames": 0,
                "duration": "6.0",
            }
        ],
        "format": {"duration": "6.0"},
    }
    script.write_text(
        f"#!{sys.executable}\nimport json\nprint(json.dumps({payload!r}))\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(script)


def _write_parquet(path: Path, columns: dict[str, list[Any]]) -> None:
    """用项目已批准的 pyarrow 写出测试用 parquet 文件。"""
    pa = import_module("pyarrow")
    pq = import_module("pyarrow.parquet")
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(columns), path)


def _build_lerobot_v3_subset(
    target_dir: Path,
    *,
    robot_type: str = "r1lite",
    task_text: str = "pick mug",
) -> Path:
    """构造同时满足 F1 LeRobot v3.0 浅层识别与 F2 LingBot-VLA v2 准入全通过标准的真实子集。"""
    (target_dir / "meta").mkdir(parents=True, exist_ok=True)
    num_episodes = 3
    frames_per_ep = 60
    features: dict[str, Any] = {
        "observation.state": {"dtype": "float32", "shape": [4], "names": ["s0", "s1", "s2", "s3"]},
        "action": {"dtype": "float32", "shape": [4], "names": ["a0", "a1", "a2", "a3"]},
    }
    for cam_idx in range(3):
        features[f"observation.images.cam_{cam_idx}"] = {
            "dtype": "video",
            "shape": [480, 640, 3],
            "names": ["height", "width", "channels"],
            "info": {"video.codec": "h264", "video.fps": 30.0, "video.is_depth_map": False},
        }
    info = {
        "codebase_version": "v3.0",
        "robot_type": robot_type,
        "fps": 30.0,
        "total_episodes": num_episodes,
        "total_frames": num_episodes * frames_per_ep,
        "total_tasks": 1,
        "chunks_size": 1000,
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
        "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
        "features": features,
    }
    (target_dir / "meta/info.json").write_text(json.dumps(info), encoding="utf-8")
    (target_dir / "meta/stats.json").write_text(
        json.dumps({"action": {"mean": [0.0, 0.0, 0.0, 0.0]}}), encoding="utf-8"
    )
    # 符合 LeRobot v3.0 规范：任务文本放在字符串索引列 __index_level_0__，满足 LingBot-VLA v2 准入检查。
    _write_parquet(
        target_dir / "meta/tasks.parquet",
        {"__index_level_0__": [task_text], "task_index": [0]},
    )
    ep_dur = frames_per_ep / 30.0
    _write_parquet(
        target_dir / "meta/episodes/chunk-000/file-000.parquet",
        {
            "episode_index": list(range(num_episodes)),
            "length": [frames_per_ep] * num_episodes,
            "data/chunk_index": [0] * num_episodes,
            "data/file_index": [0] * num_episodes,
            "dataset_from_index": [ep * frames_per_ep for ep in range(num_episodes)],
            "dataset_to_index": [(ep + 1) * frames_per_ep for ep in range(num_episodes)],
            "videos/observation.images.cam_0/chunk_index": [0] * num_episodes,
            "videos/observation.images.cam_0/file_index": [0] * num_episodes,
            "videos/observation.images.cam_0/from_timestamp": [
                ep * ep_dur for ep in range(num_episodes)
            ],
            "videos/observation.images.cam_0/to_timestamp": [
                (ep + 1) * ep_dur for ep in range(num_episodes)
            ],
            "videos/observation.images.cam_1/chunk_index": [0] * num_episodes,
            "videos/observation.images.cam_1/file_index": [0] * num_episodes,
            "videos/observation.images.cam_1/from_timestamp": [
                ep * ep_dur for ep in range(num_episodes)
            ],
            "videos/observation.images.cam_1/to_timestamp": [
                (ep + 1) * ep_dur for ep in range(num_episodes)
            ],
            "videos/observation.images.cam_2/chunk_index": [0] * num_episodes,
            "videos/observation.images.cam_2/file_index": [0] * num_episodes,
            "videos/observation.images.cam_2/from_timestamp": [
                ep * ep_dur for ep in range(num_episodes)
            ],
            "videos/observation.images.cam_2/to_timestamp": [
                (ep + 1) * ep_dur for ep in range(num_episodes)
            ],
        },
    )
    ep_col: list[int] = []
    frame_col: list[int] = []
    ts_col: list[float] = []
    task_col: list[int] = []
    states: list[list[float]] = []
    actions: list[list[float]] = []
    for ep in range(num_episodes):
        for frame in range(frames_per_ep):
            phase = (ep * frames_per_ep + frame) * 0.12
            ep_col.append(ep)
            frame_col.append(frame)
            ts_col.append(frame / 30.0)
            task_col.append(0)
            states.append([math.sin(phase) + 0.1 * d for d in range(4)])
            actions.append([math.sin(phase) + 0.5 + 0.1 * d for d in range(4)])
    _write_parquet(
        target_dir / "data/chunk-000/file-000.parquet",
        {
            "episode_index": ep_col,
            "frame_index": frame_col,
            "timestamp": ts_col,
            "task_index": task_col,
            "observation.state": states,
            "action": actions,
        },
    )
    for cam_idx in range(3):
        video_file = target_dir / f"videos/observation.images.cam_{cam_idx}/chunk-000/file-000.mp4"
        video_file.parent.mkdir(parents=True, exist_ok=True)
        video_file.write_bytes(b"v3-mp4-stream")
    return target_dir


def _read_json(path: Path) -> JsonObject:
    """读取 UTF-8 JSON 对象文件并返回字典。"""
    return cast(JsonObject, json.loads(path.read_text(encoding="utf-8")))


def _annotate_manual_fields(nav_root: Path, dataset_name: str) -> dict[str, Any]:
    """向按任务规范入口写入完整人工标注字段与来源标记，用于校验同步后 100% 保留。"""
    expected: dict[str, Any] = {
        "robot_model": "autolife_dual_arm_v2",
        "scene": ["kitchen", "dining_room"],
        "tasks": ["pour_water", "wipe_table"],
        "data_origin": "真机采集",
        "collection": "2026-Q4-实验室精选",
        "notes": "跨根路径迁移前人工补录的完整业务备注",
        "x_custom_ext": {"reviewer": "qa-lead", "priority": 1},
        "field0_markdown": "人工编写的第一项字段说明",
        "provenance_marker": "manual-provenance-untouched",
    }
    info_path = nav_root / "按任务" / dataset_name / "数据集信息.json"
    info_doc = _read_json(info_path)
    info_doc["robot_model"] = expected["robot_model"]
    info_doc["scene"] = expected["scene"]
    info_doc["tasks"] = expected["tasks"]
    info_doc["data_origin"] = expected["data_origin"]
    info_doc["collection"] = expected["collection"]
    info_doc["notes"] = expected["notes"]
    info_doc["x_custom_ext"] = expected["x_custom_ext"]
    fields = cast(list[dict[str, object]], info_doc["fields"])
    fields[0]["value_markdown"] = expected["field0_markdown"]
    info_path.write_bytes(dump_navigation_json(info_doc))

    prov_path = nav_root / "按任务" / dataset_name / "来源.json"
    prov_doc = _read_json(prov_path)
    prov_doc["manual_marker"] = expected["provenance_marker"]
    prov_path.write_bytes(dump_navigation_json(prov_doc))
    return expected


def _assert_manual_fields_preserved(
    nav_root: Path, dataset_name: str, expected: dict[str, Any]
) -> None:
    """核对同步写入后数据集信息与来源文档中的全部人工标注字段 100% 原样保留。"""
    live_info = _read_json(nav_root / "按任务" / dataset_name / "数据集信息.json")
    assert live_info["robot_model"] == expected["robot_model"]
    assert live_info["scene"] == expected["scene"]
    assert live_info["tasks"] == expected["tasks"]
    assert live_info["data_origin"] == expected["data_origin"]
    assert live_info["collection"] == expected["collection"]
    assert live_info["notes"] == expected["notes"]
    assert live_info["x_custom_ext"] == expected["x_custom_ext"]
    live_fields = cast(list[dict[str, object]], live_info["fields"])
    assert live_fields[0]["value_markdown"] == expected["field0_markdown"]
    live_prov = _read_json(nav_root / "按任务" / dataset_name / "来源.json")
    assert live_prov["manual_marker"] == expected["provenance_marker"]


@contextmanager
def _platform_v2_env(tmp_path: Path) -> Generator[PlatformV2Env]:
    """按生产装配拓扑构造完整 Platform v2 Web + Worker 联合测试环境。"""
    nav_root = tmp_path / "nav"
    (nav_root / "按任务").mkdir(parents=True)
    (nav_root / "按格式").mkdir(parents=True)
    storage_base = tmp_path / "srv_storage"
    storage_base.mkdir(parents=True)
    state_dir = tmp_path / "state"
    config = PlatformConfig(state_dir=state_dir, nav_root=nav_root)
    ffprobe_bin = _make_fake_ffprobe(tmp_path)

    mount_lines: list[str] = []
    device_uuids: dict[DeviceNumber, str] = {}

    with api_case(state_dir) as base:
        base_clock = _EnvClock(base)
        provider = StorageRootProvider(base.engine)
        inspector = MountInspector(
            (),
            lambda: "".join(mount_lines),
            lambda u: next((dev for dev, val in device_uuids.items() if val == u), None),
            base.clock,
            roots_provider=provider.to_config_roots,
        )
        probe_adapter = ProbeSystemAdapter(
            read_mountinfo=lambda: "".join(mount_lines),
            device_uuid_map=lambda: dict(device_uuids),
        )
        checker = StorageAccessChecker(
            inspector,
            StorageConfig(access_timeout_s=2.0),
            read_storage_root,
            roots_provider=provider.to_config_roots,
        )
        web_registry = production_registry()
        paths = state_paths(config, tuple(item.display_name for item in web_registry.definitions()))
        initialize_state(paths)

        rescan = RescanDependencies(base.engine, nav_root, (), checker)
        worker_service = JobService(base.engine, production_registry(rescan))
        nav_write = NavWriteDependencies(rescan=rescan, paths=paths, service=worker_service)
        model_deps = ModelRegistryDependencies(
            engine=base.engine,
            storage=checker,
            paths=paths,
            ffprobe_bin=ffprobe_bin,
            transferring_grace_s=60.0,
        )
        worker_registry = production_registry(
            rescan, nav_write, model_registry_dependencies=model_deps
        )
        scheduling = SchedulingCatalog(
            resolve_scheduling(config.jobs, web_registry),
            ScheduleRegistry((), web_registry),
            ZoneInfo("UTC"),
        )

        app = create_app(None, database=base.engine, clock=base.clock)
        app.state.account_service = base.service
        configure_jobs(app, paths, web_registry, scheduling=scheduling)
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
            probe_adapter=probe_adapter,
        )
        configure_storage_sync(app, nav_root=nav_root)
        configure_datasets(app, DatasetBrowserService(base.engine, nav_root, app.state.job_service))

        with TestClient(
            app, raise_server_exceptions=False, headers={"Origin": "http://testserver"}
        ) as client:
            yield PlatformV2Env(
                api=replace(base, app=app, client=cast(Client, client)),
                paths=paths,
                nav_root=nav_root,
                storage_base=storage_base,
                rescan=rescan,
                checker=checker,
                worker_registry=worker_registry,
                mount_lines=mount_lines,
                device_uuids=device_uuids,
                clock=base_clock,
            )


def test_chain1_f3_path_migration_folding_and_f1_apply(tmp_path: Path) -> None:
    """链路 1 契约：F3 改存储根路径（A -> B）产生单一 pending 迁移单，F1 扫描折叠为 path_migrations，
    应用后导航软链前缀切到 B、全部人工标注 100% 原样保留且迁移单状态转为 applied。
    """
    with _platform_v2_env(tmp_path) as env:
        assert env.api.login().status_code == 200

        # 1. 准备 A、B 两套模拟挂载目录，经 F3 动态创建存储根并经 F1 入库一个 LeRobot v3.0 数据集。
        path_a = env.register_mount(
            env.storage_base / "nas_slot_a", major=8, minor=11, uuid=_UUID_MIG
        )
        path_b = env.register_mount(
            env.storage_base / "nas_slot_b", major=8, minor=11, uuid=_UUID_MIG
        )
        _build_lerobot_v3_subset(path_a / "kitchen_demo")

        env.create_storage_root(
            name="nas_mig",
            path=path_a,
            uuid=_UUID_MIG,
            writable=False,
            usage_kind="dataset",
        )
        init_scan_id, init_report = env.run_sync_scan(["nas_mig"])
        assert [item.rel_path for item in init_report.new_datasets] == ["kitchen_demo"]
        env.run_sync_apply(
            init_scan_id,
            [{"item_id": init_report.new_datasets[0].item_id, "kind": "new_dataset"}],
        )
        env.drain_queued_jobs()
        # 校验 F1 同步后自动提交的 dataset_sizing 能在免重启 F3 动态根上算出真实字节大小。
        with session_scope(env.api.engine, read_only=True) as session:
            initial_ds = session.scalar(select(DatasetRow))
            assert initial_ds is not None and (initial_ds.size_bytes or 0) > 0

        # 补充人工标注字段与来源标记，确保迁移同步过程绝不覆盖任何主观业务信息。
        expected_manual = _annotate_manual_fields(env.nav_root, "kitchen_demo")

        # 2. 在磁盘上把数据整体迁移至 B（A 下不再存在），并通过 F3 PATCH 将根路径从 A 改为 B。
        shutil.move(str(path_a / "kitchen_demo"), str(path_b / "kitchen_demo"))
        patch_resp = env.api.client.patch(
            "/api/storage-roots/nas_mig",
            json={
                "path": str(path_b),
                "mount_point": str(path_b),
                "confirm_root_name": "nas_mig",
            },
        )
        assert patch_resp.status_code == 200, patch_resp.text
        patch_body = patch_resp.json()
        assert patch_body["pending_migration"]["old_path"] == str(path_a)
        assert patch_body["pending_migration"]["new_path"] == str(path_b)
        assert patch_body["pending_migration"]["status"] == "pending"
        env.drain_queued_jobs()

        # 校验 F3 影响评估与数据库 storage_root_path_migrations 中存在唯一一条 pending 记录。
        impact_before = env.api.client.get("/api/storage-roots/nas_mig/impact")
        assert impact_before.status_code == 200, impact_before.text
        assert impact_before.json()["pending_migration"]["status"] == "pending"
        with session_scope(env.api.engine, read_only=True) as session:
            migs = list(session.scalars(select(StorageRootPathMigrationRow)))
            assert len(migs) == 1
            mig_id = migs[0].migration_id
            assert migs[0].status == PathMigrationStatus.PENDING.value
            assert migs[0].old_path == str(path_a)
            assert migs[0].new_path == str(path_b)
            assert migs[0].resolved_at is None

        # 3. 运行 F1 storage_sync_scan：旧导航数据集必须精准折叠为 path_migrations，零误报“删除+新增”。
        mig_scan_id, mig_report = env.run_sync_scan(["nas_mig"])
        assert len(mig_report.path_migrations) == 1
        assert mig_report.new_datasets == ()
        assert mig_report.suspected_removals == ()
        assert mig_report.renames_or_replacements == ()
        mig_item = mig_report.path_migrations[0]
        assert mig_item.migration_id == mig_id
        assert mig_item.old_root_path == str(path_a)
        assert mig_item.new_root_path == str(path_b)
        assert mig_item.new_paths == (str(path_b / "kitchen_demo"),)
        assert mig_item.default_selected is True

        # 4. 勾选应用路径迁移：软链前缀切至 B、历史 original_path 保留、人工标注 100% 保留、迁移单转 applied。
        env.run_sync_apply(
            mig_scan_id,
            [{"item_id": mig_item.item_id, "kind": "path_migration"}],
        )

        canon_link = env.nav_root / "按任务" / "kitchen_demo" / "原始数据"
        fmt_link = env.nav_root / "按格式" / "lerobot" / "3.0" / "kitchen_demo" / "原始数据"
        assert str(canon_link.readlink()) == str(path_b / "kitchen_demo")
        assert str(fmt_link.readlink()) == str(path_b / "kitchen_demo")

        manifest = _read_json(env.nav_root / "按任务" / "kitchen_demo" / "原始路径.json")
        sources = cast(list[dict[str, object]], manifest["sources"])
        assert sources[0]["direct_path"] == str(path_b / "kitchen_demo")
        assert sources[0]["original_path"] == str(path_a / "kitchen_demo")
        assert manifest["dataset_roots"] == [str(path_b / "kitchen_demo")]
        _assert_manual_fields_preserved(env.nav_root, "kitchen_demo", expected_manual)

        with session_scope(env.api.engine, read_only=True) as session:
            persisted = session.get(StorageRootPathMigrationRow, mig_id)
            assert persisted is not None
            assert persisted.status == PathMigrationStatus.APPLIED.value
            assert persisted.resolved_at is not None
            indexed_src = session.scalar(select(SourceRow))
            assert indexed_src is not None
            assert indexed_src.direct_path == str(path_b / "kitchen_demo")
            assert indexed_src.storage_root_name == "nas_mig"

        impact_after = env.api.client.get("/api/storage-roots/nas_mig/impact")
        assert impact_after.status_code == 200, impact_after.text
        assert impact_after.json()["pending_migration"] is None


def test_chain2_f2_weight_dir_f1_mixed_exclusion_and_f3_hard_block(tmp_path: Path) -> None:
    """链路 2 契约：混合根上 F2 建架构目录并登记权重后，F1 扫描第 2 层动态排除该权重子树（weight_dir）
    且精准发现同根 LeRobot v3.0 数据集；F3 impact/DELETE/PATCH(usage_kind='dataset') 返回 409 硬阻断。
    """
    with _platform_v2_env(tmp_path) as env:
        assert env.api.login().status_code == 200

        # 1. 经 F3 创建 usage_kind="mixed" 可写存储根。
        mixed_dir = env.register_mount(
            env.storage_base / "nas_mixed", major=8, minor=21, uuid=_UUID_MIXED
        )
        env.create_storage_root(
            name="nas_mixed",
            path=mixed_dir,
            uuid=_UUID_MIXED,
            writable=True,
            usage_kind="mixed",
        )

        # 2. 经 F2 创建绑定该混合根的模型架构并执行 model_arch_ensure_dir 建目录。
        arch_resp = env.api.client.post(
            "/api/models/architectures",
            json={
                "slug": "lingbot_mixed",
                "name": "LingBot Mixed",
                "storage_root_name": "nas_mixed",
                "base_rel_dir": "models/lingbot_mixed",
                "template_id": "lingbot_vla_v2",
            },
        )
        assert arch_resp.status_code == 201, arch_resp.text
        arch_id = int(arch_resp.json()["arch_id"])

        ensure_resp = env.api.client.post(f"/api/models/architectures/{arch_id}/ensure-dir")
        assert ensure_resp.status_code == 202, ensure_resp.text
        ensure_rec = env.run_queued_job(ensure_resp.json()["job_id"])
        assert ensure_rec.summary is not None and ensure_rec.summary.outcome is JobOutcome.SUCCEEDED

        arch_dir = mixed_dir / "models" / "lingbot_mixed"
        assert arch_dir.is_dir()
        assert (
            env.api.client.get(f"/api/models/architectures/{arch_id}").json()["dir_status"]
            == "ready"
        )

        # 3. 在架构目录下放入一级权重子目录（刻意附带伪装 LeRobot 元数据以验证第 2 层绝对不被误扫），并登记权重。
        weight_dir = arch_dir / "run_sft_v1"
        _build_lerobot_v3_subset(weight_dir)
        (weight_dir / "model.safetensors").write_bytes(b"safetensors-payload")
        weight_resp = env.api.client.post(
            "/api/models/weights",
            json={
                "arch_id": arch_id,
                "name": "LingBot SFT v1",
                "storage_rel_path": "run_sft_v1",
                "weight_kind": "posttrain",
            },
        )
        assert weight_resp.status_code == 201, weight_resp.text
        assert weight_resp.json()["full_disk_path"] == str(weight_dir)

        # 同根放置一个合法的 LeRobot v3.0 数据集目录。
        _build_lerobot_v3_subset(mixed_dir / "mixed_lerobot_v3")

        # 4. 运行 F1 storage_sync_scan：架构/权重子树命中第 2 层 weight_dir 诊断，绝不误报新增；仅发现合法数据集。
        _scan_id, report = env.run_sync_scan(["nas_mixed"])
        assert [item.rel_path for item in report.new_datasets] == ["mixed_lerobot_v3"]
        assert report.new_datasets[0].detected_format.format_kind == "lerobot"
        assert report.new_datasets[0].detected_format.normalized_version == "3.0"

        latest_scan = env.api.client.get("/api/storage-sync/scans/latest")
        assert latest_scan.status_code == 200, latest_scan.text
        assert latest_scan.json()["report_available"] is True
        assert [item["rel_path"] for item in latest_scan.json()["report"]["new_datasets"]] == [
            "mixed_lerobot_v3"
        ]

        weight_diags = [
            diag
            for diag in report.diagnostics
            if diag.category == "weight_dir" and diag.storage_root_name == "nas_mixed"
        ]
        assert any(
            diag.rel_path == "models/lingbot_mixed" and diag.layer == "root_usage_policy"
            for diag in weight_diags
        )

        # 5. 验证 F3 impact、DELETE 与 PATCH(usage_kind="dataset") 模型引用硬阻断全部生效（409 且列出架构与权重数）。
        impact_resp = env.api.client.get("/api/storage-roots/nas_mixed/impact")
        assert impact_resp.status_code == 200, impact_resp.text
        impact = impact_resp.json()
        assert impact["can_delete"] is False
        assert len(impact["model_architectures"]) == 1
        assert impact["model_architectures"][0]["slug"] == "lingbot_mixed"
        assert len(impact["model_weights"]) == 1
        assert impact["model_weights"][0]["name"] == "LingBot SFT v1"
        assert impact["delete_block_reasons"]

        del_resp = env.api.client.delete("/api/storage-roots/nas_mixed?confirm_name=nas_mixed")
        assert del_resp.status_code == 409, del_resp.text
        assert "1 个模型架构" in del_resp.text
        assert "lingbot_mixed" in del_resp.text
        assert "1 个模型权重" in del_resp.text
        assert "LingBot SFT v1" in del_resp.text

        patch_usage_resp = env.api.client.patch(
            "/api/storage-roots/nas_mixed",
            json={"usage_kind": "dataset", "confirm_root_name": "nas_mixed"},
        )
        assert patch_usage_resp.status_code == 409, patch_usage_resp.text
        assert "1 个模型架构" in patch_usage_resp.text
        assert "1 个模型权重" in patch_usage_resp.text
        # 阻断操作后物理权重文件纹丝不动。
        assert (weight_dir / "model.safetensors").read_bytes() == b"safetensors-payload"


def _full_lingbot_manual_checklist() -> list[dict[str, str]]:
    """构造 LingBot-VLA v2 全部 5 项 L3 人工复核清单通过载荷。"""
    keys = (
        "state_action_semantics",
        "gripper_direction_range",
        "camera_views_resolution",
        "task_instruction_quality",
        "coordinate_unit_consistency",
    )
    return [{"key": key, "status": "pass", "note": f"{key} 已核验"} for key in keys]


def _matrix_row_for(
    env: PlatformV2Env,
    arch_id: int,
    dataset_id: str,
    *,
    include_removed: bool = False,
) -> dict[str, Any]:
    """查询指定架构准入矩阵并返回目标数据集对应行。"""
    params = {"include_removed": "true"} if include_removed else None
    resp = env.api.client.get(
        f"/api/models/architectures/{arch_id}/admission-matrix", params=params
    )
    assert resp.status_code == 200, resp.text
    items = cast(list[dict[str, Any]], resp.json()["items"])
    return next(row for row in items if row["dataset_id"] == dataset_id)


def _assert_permanent_model_tables_intact(
    env: PlatformV2Env,
    *,
    arch_id: int,
    dataset_id: str,
    weight_id: int,
    expected_checked_sig: str,
    expected_current_sig: str,
    expected_note: str,
) -> None:
    """校验索引清空重建后 data_signature 稳定，且两张模型永久表与 HTTP 视图完好无损。"""
    with session_scope(env.api.engine, read_only=True) as session:
        rebuilt_ds = session.get(DatasetRow, dataset_id)
        assert rebuilt_ds is not None
        assert rebuilt_ds.data_signature == expected_current_sig

        persisted_check = session.scalar(
            select(DatasetArchitectureCheckRow).where(
                DatasetArchitectureCheckRow.arch_id == arch_id,
                DatasetArchitectureCheckRow.dataset_id == dataset_id,
            )
        )
        assert persisted_check is not None
        assert persisted_check.auto_verdict == "pass"
        assert persisted_check.pipeline_decision == "ready"
        assert persisted_check.decision_note == expected_note
        assert persisted_check.checked_data_signature == expected_checked_sig

        persisted_weight = session.get(ModelWeightRow, weight_id)
        assert persisted_weight is not None
        assert persisted_weight.name == "LingBot C3 Weight"
        assert persisted_weight.dataset_ids_json == [dataset_id]

    rebuilt_row = _matrix_row_for(env, arch_id, dataset_id)
    assert rebuilt_row["freshness"] == "stale_both"
    assert rebuilt_row["pipeline_decision"] == "ready"
    weights_resp = env.api.client.get("/api/models/weights", params={"arch_id": arch_id})
    assert weights_resp.status_code == 200
    assert [row["weight_id"] for row in weights_resp.json()["items"]] == [weight_id]


def test_chain3_f1_sync_data_signature_f2_freshness_rebuild_and_safe_removal(
    tmp_path: Path,
) -> None:
    """链路 3 契约：F1 新增同步 -> F2 LingBot-VLA v2 准入通过(fresh)与 L3 审核 -> 盘上增子集经 F1 增量同步
    触发 data_signature 变更与 stale_data(保留人工审核) -> 改 check_spec 变 stale_both ->
    全量索引重建不损永久表 -> 删盘经 F1 扫描(default_selected=False)与安全移入 已移除/ 后报 dataset_removed。
    """
    with _platform_v2_env(tmp_path) as env:
        assert env.api.login().status_code == 200
        review_note = "L3 五项人工复核全部放行"

        # 1. 创建 mixed 可写根并放置含 2 个初始 LeRobot v3.0 子集的同构容器，经 F1 同步入库。
        root_dir = env.register_mount(
            env.storage_base / "disk_c3", major=8, minor=31, uuid=_UUID_CHAIN3
        )
        env.create_storage_root(
            name="disk_c3",
            path=root_dir,
            uuid=_UUID_CHAIN3,
            writable=True,
            usage_kind="mixed",
        )
        suite_dir = root_dir / "vla_suite"
        _build_lerobot_v3_subset(suite_dir / "sub_01", task_text="pick cup")
        _build_lerobot_v3_subset(suite_dir / "sub_02", task_text="place cup")

        scan1_id, report1 = env.run_sync_scan(["disk_c3"])
        assert [item.rel_path for item in report1.new_datasets] == ["vla_suite"]
        assert report1.new_datasets[0].is_container is True
        env.run_sync_apply(
            scan1_id,
            [
                {
                    "item_id": report1.new_datasets[0].item_id,
                    "kind": "new_dataset",
                    "container_mode": "merged",
                    "data_origin": "真机采集",
                }
            ],
        )
        env.drain_queued_jobs()

        with session_scope(env.api.engine, read_only=True) as session:
            ds_row = session.scalar(select(DatasetRow))
            assert ds_row is not None
            dataset_id = ds_row.dataset_id
            sig_v1 = ds_row.data_signature
            assert sig_v1 is not None and len(sig_v1) == 64

        # 2. 创建 LingBot-VLA v2 架构、建权重目录、登记 1 条关联权重，并运行 dataset_arch_check。
        arch_resp = env.api.client.post(
            "/api/models/architectures",
            json={
                "slug": "lingbot_c3",
                "name": "LingBot C3",
                "storage_root_name": "disk_c3",
                "base_rel_dir": "models/lingbot_c3",
                "template_id": "lingbot_vla_v2",
            },
        )
        assert arch_resp.status_code == 201, arch_resp.text
        arch_data = arch_resp.json()
        arch_id = int(arch_data["arch_id"])

        ensure_resp = env.api.client.post(f"/api/models/architectures/{arch_id}/ensure-dir")
        assert ensure_resp.status_code == 202
        assert env.run_queued_job(ensure_resp.json()["job_id"]).summary is not None
        (root_dir / "models" / "lingbot_c3" / "ckpt_v1").mkdir(parents=True, exist_ok=True)
        weight_resp = env.api.client.post(
            "/api/models/weights",
            json={
                "arch_id": arch_id,
                "name": "LingBot C3 Weight",
                "storage_rel_path": "ckpt_v1",
                "weight_kind": "posttrain",
                "dataset_ids": [dataset_id],
            },
        )
        assert weight_resp.status_code == 201, weight_resp.text
        weight_id = int(weight_resp.json()["weight_id"])

        check_resp = env.api.client.post(
            f"/api/models/architectures/{arch_id}/checks",
            json={"dataset_ids": [dataset_id], "deep": False},
        )
        assert check_resp.status_code == 202, check_resp.text
        check_rec = env.run_queued_job(check_resp.json()["job_id"])
        assert check_rec.summary is not None and check_rec.summary.outcome is JobOutcome.SUCCEEDED

        item1 = _matrix_row_for(env, arch_id, dataset_id)
        assert item1["auto_verdict"] == "pass"
        assert item1["subset_total"] == 2 and item1["subset_passed"] == 2
        assert item1["freshness"] == "fresh"
        assert item1["checked_data_signature"] == sig_v1

        # 提交 L3 人工审核（pipeline_decision="ready"）。
        review_resp = env.api.client.put(
            f"/api/models/architectures/{arch_id}/checks/{dataset_id}/review",
            json={
                "pipeline_decision": "ready",
                "decision_note": review_note,
                "manual_checklist": _full_lingbot_manual_checklist(),
            },
        )
        assert review_resp.status_code == 200, review_resp.text
        assert review_resp.json()["pipeline_decision"] == "ready"

        # 3. 盘上新增第 3 个子集目录并经 F1 增量同步：data_signature 变更、F2 立刻推导 stale_data 且保留人工审核。
        _build_lerobot_v3_subset(suite_dir / "sub_03", task_text="wipe table")
        scan2_id, report2 = env.run_sync_scan(["disk_c3"])
        upd_item = next(item for item in report2.existing_updates if item.dataset_id == dataset_id)
        assert "new_subsets" in upd_item.update_kinds
        env.run_sync_apply(scan2_id, [{"item_id": upd_item.item_id, "kind": "existing_update"}])
        env.drain_queued_jobs()

        with session_scope(env.api.engine, read_only=True) as session:
            ds_after_add = session.get(DatasetRow, dataset_id)
            assert ds_after_add is not None
            sig_v2 = ds_after_add.data_signature
            assert sig_v2 is not None and sig_v2 != sig_v1

        item2 = _matrix_row_for(env, arch_id, dataset_id)
        assert item2["freshness"] == "stale_data"
        assert item2["current_data_signature"] == sig_v2
        assert item2["checked_data_signature"] == sig_v1
        assert item2["pipeline_decision"] == "ready"
        assert item2["decision_note"] == review_note

        # 4. 修改架构 check_spec（spec_version 1 -> 2），验证 freshness 推导为 stale_both。
        updated_spec = dict(arch_data["check_spec"])
        updated_spec["min_cameras_warn"] = 4
        patch_arch = env.api.client.patch(
            f"/api/models/architectures/{arch_id}",
            json={"check_spec": updated_spec},
        )
        assert patch_arch.status_code == 200 and patch_arch.json()["spec_version"] == 2
        item3 = _matrix_row_for(env, arch_id, dataset_id)
        assert item3["freshness"] == "stale_both"
        assert item3["pipeline_decision"] == "ready"

        # 5. 触发一次全量数据集索引清空重建（clear_index + replace_index），验证两张永久表记录完好无损。
        rebuild_plan = plan_rebuild(env.rescan, clock=env.clock)
        with session_scope(env.api.engine) as session:
            clear_index(session)
            replace_index(session, rebuild_plan)
        _assert_permanent_model_tables_intact(
            env,
            arch_id=arch_id,
            dataset_id=dataset_id,
            weight_id=weight_id,
            expected_checked_sig=sig_v1,
            expected_current_sig=sig_v2,
            expected_note=review_note,
        )

        # 6. 删除 tmp_path 内盘上数据集目录 -> F1 扫描报 suspected_removals(default_selected=False)
        #    -> 显式勾选应用安全移入 已移除/<dataset_id>_<name>/ -> F2 准入矩阵报告 dataset_removed。
        shutil.rmtree(suite_dir)
        scan3_id, report3 = env.run_sync_scan(["disk_c3"])
        rem_item = next(
            item for item in report3.suspected_removals if item.dataset_id == dataset_id
        )
        assert rem_item.default_selected is False
        env.run_sync_apply(scan3_id, [{"item_id": rem_item.item_id, "kind": "suspected_removal"}])

        assert not (env.nav_root / "按任务" / "vla_suite").exists()
        assert (env.nav_root / "已移除" / f"{dataset_id}_vla_suite" / "原始路径.json").is_file()
        assert (
            env.nav_root / "已移除" / f"{dataset_id}_vla_suite__格式_1" / "原始路径.json"
        ).is_file()

        item4 = _matrix_row_for(env, arch_id, dataset_id, include_removed=True)
        assert item4["freshness"] == "dataset_removed"
        assert item4["dataset_removed"] is True
        assert item4["pipeline_decision"] == "ready"

        detail_removed = env.api.client.get(
            f"/api/models/architectures/{arch_id}/checks/{dataset_id}"
        )
        assert detail_removed.status_code == 200
        assert detail_removed.json()["freshness"] == "dataset_removed"
        assert detail_removed.json()["current_data_signature"] is None
        assert detail_removed.json()["pipeline_decision"] == "ready"


def _assert_member_storage_sync_forbidden(env: PlatformV2Env, scan_id: int) -> None:
    """验证普通成员调用全部 4 个 /api/storage-sync/* 端点一律返回 403，且作业列表不可见同步作业。"""
    assert env.api.client.post("/api/storage-sync/scan", json={}).status_code == 403
    assert env.api.client.get("/api/storage-sync/scans/latest").status_code == 403
    assert env.api.client.get(f"/api/storage-sync/scans/{scan_id}").status_code == 403
    assert (
        env.api.client.post(
            "/api/storage-sync/apply",
            json={"scan_job_id": str(scan_id), "items": []},
        ).status_code
        == 403
    )
    jobs_resp = env.api.client.get("/api/jobs")
    assert jobs_resp.status_code == 200, jobs_resp.text
    visible_types = {item["type_name"] for item in jobs_resp.json()["items"]}
    assert "storage_sync_scan" not in visible_types
    assert "storage_sync_apply" not in visible_types
    assert "dataset_arch_check" not in visible_types


def test_chain4_f3_acl_isolation_across_f1_f2_manifest_and_worker_recheck(
    tmp_path: Path,
) -> None:
    """链路 4 契约：F3 配置成员 root_a=read / root_b=none 后，成员调用全部 /api/storage-sync/* 均 403；
    F2 准入矩阵与权重列表严格隔离 root_b；跨 root_a+root_b 数据集清单导出仅保留 root_a 侧子集并携带
    data_signature 与 UTC exported_at；成员排队 dataset_arch_check 后被撤权时 Worker 执行前复验拦截中止。
    """
    with _platform_v2_env(tmp_path) as env:
        alice = add_actor(env.api, name="alice")
        alice_id = alice.identity.account.account_id
        assert env.api.login().status_code == 200

        # 1. 创建 root_a / root_b 两个可写混合根，并经 F3 权限接口配置 alice: root_a=read, root_b=none。
        root_a_dir = env.register_mount(
            env.storage_base / "root_a", major=8, minor=41, uuid=_UUID_ROOT_A
        )
        root_b_dir = env.register_mount(
            env.storage_base / "root_b", major=8, minor=42, uuid=_UUID_ROOT_B
        )
        env.create_storage_root(
            name="root_a",
            path=root_a_dir,
            uuid=_UUID_ROOT_A,
            writable=True,
            usage_kind="mixed",
            default_member_permission="none",
        )
        env.create_storage_root(
            name="root_b",
            path=root_b_dir,
            uuid=_UUID_ROOT_B,
            writable=True,
            usage_kind="mixed",
            default_member_permission="none",
        )
        perm_a = env.api.client.put(
            "/api/storage-roots/root_a/permissions",
            json={"permissions": {str(alice_id): "read"}},
        )
        assert perm_a.status_code == 200, perm_a.text
        perm_b = env.api.client.put(
            "/api/storage-roots/root_b/permissions",
            json={"permissions": {str(alice_id): "none"}},
        )
        assert perm_b.status_code == 200, perm_b.text

        # 2. 准备三类数据集：仅 root_a、仅 root_b（经 F1 同步入库），以及跨 root_a + root_b 多子集数据集。
        _build_lerobot_v3_subset(root_a_dir / "ds_only_a", task_text="task on root a")
        _build_lerobot_v3_subset(root_b_dir / "ds_only_b", task_text="task on root b")
        cross_sub_a = _build_lerobot_v3_subset(root_a_dir / "cross_sub_a", task_text="cross a")
        cross_sub_b = _build_lerobot_v3_subset(root_b_dir / "cross_sub_b", task_text="cross b")

        # 先建立跨根导航数据集 CrossAB，使 F1 扫描只新增 ds_only_a 与 ds_only_b，再统一索引。
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-99",
            name="CrossAB",
            links={"sub_a": cross_sub_a, "sub_b": cross_sub_b},
            sources=[
                {
                    "source_id": "src_cross_a",
                    "original_path": str(cross_sub_a),
                    "direct_path": str(cross_sub_a),
                    "format": "lerobot",
                    "version": "3.0",
                    "validation_status": "path_exists_only",
                    "source_role": "data",
                },
                {
                    "source_id": "src_cross_b",
                    "original_path": str(cross_sub_b),
                    "direct_path": str(cross_sub_b),
                    "format": "lerobot",
                    "version": "3.0",
                    "validation_status": "path_exists_only",
                    "source_role": "data",
                },
            ],
        )

        scan_id, report = env.run_sync_scan(["root_a", "root_b"])
        by_name = {item.suggested_name: item for item in report.new_datasets}
        assert set(by_name) == {"ds_only_a", "ds_only_b"}
        env.run_sync_apply(
            scan_id,
            [
                {"item_id": by_name["ds_only_a"].item_id, "kind": "new_dataset"},
                {"item_id": by_name["ds_only_b"].item_id, "kind": "new_dataset"},
            ],
        )
        env.drain_queued_jobs()

        # 触发全量重扫确保 CrossAB 也在索引中计算真实 data_signature 与 storage_root_name。
        rescan_resp = env.api.client.post(
            "/api/jobs", json={"type_name": "dataset_rescan", "parameters": {}}
        )
        assert rescan_resp.status_code == 201, rescan_resp.text
        rescan_rec = env.run_queued_job(rescan_resp.json()["job_id"])
        assert rescan_rec.summary is not None
        assert rescan_rec.summary.outcome is JobOutcome.SUCCEEDED

        with session_scope(env.api.engine, read_only=True) as session:
            rows_by_name = {row.name: row for row in session.scalars(select(DatasetRow))}
            ds_a_id = rows_by_name["ds_only_a"].dataset_id
            ds_b_id = rows_by_name["ds_only_b"].dataset_id
            ds_cross_id = rows_by_name["CrossAB"].dataset_id
            cross_sig = rows_by_name["CrossAB"].data_signature
            assert cross_sig is not None and len(cross_sig) == 64

        # 3. 分别在 root_a 与 root_b 上创建 F2 模型架构并登记权重，并由管理员跑完 3 个数据集的准入检测。
        arch_a_id = int(
            env.api.client.post(
                "/api/models/architectures",
                json={
                    "slug": "arch_root_a",
                    "name": "Arch Root A",
                    "storage_root_name": "root_a",
                    "base_rel_dir": "models/arch_root_a",
                    "template_id": "lingbot_vla_v2",
                },
            ).json()["arch_id"]
        )
        arch_b_id = int(
            env.api.client.post(
                "/api/models/architectures",
                json={
                    "slug": "arch_root_b",
                    "name": "Arch Root B",
                    "storage_root_name": "root_b",
                    "base_rel_dir": "models/arch_root_b",
                    "template_id": "lingbot_vla_v2",
                },
            ).json()["arch_id"]
        )
        weight_a_id = int(
            env.api.client.post(
                "/api/models/weights",
                json={
                    "arch_id": arch_a_id,
                    "name": "Weight On Root A",
                    "storage_rel_path": "w_a",
                    "dataset_ids": [ds_a_id],
                },
            ).json()["weight_id"]
        )
        weight_b_id = int(
            env.api.client.post(
                "/api/models/weights",
                json={
                    "arch_id": arch_b_id,
                    "name": "Weight On Root B",
                    "storage_rel_path": "w_b",
                    "dataset_ids": [ds_b_id],
                },
            ).json()["weight_id"]
        )

        admin_check = env.api.client.post(
            f"/api/models/architectures/{arch_a_id}/checks",
            json={"dataset_ids": [ds_a_id, ds_b_id, ds_cross_id], "deep": False},
        )
        assert admin_check.status_code == 202
        admin_check_rec = env.run_queued_job(admin_check.json()["job_id"])
        assert admin_check_rec.summary is not None
        assert admin_check_rec.summary.outcome is JobOutcome.SUCCEEDED

        # 4. 切到普通成员 alice 验证 F1 & F2 全部 ACL 隔离边界。
        assert env.api.login("alice", _MEMBER_SECRET).status_code == 200

        # 4a. 全部 /api/storage-sync/* 端点均返回 403，且作业列表隐藏管理员同步与含禁访数据集的检测作业。
        _assert_member_storage_sync_forbidden(env, scan_id)

        # 4b. F2 准入矩阵仅见含 root_a 数据的条目（绝不见 root_b 专属数据集）；权重列表仅见 root_a 权重。
        member_matrix = env.api.client.get(
            f"/api/models/architectures/{arch_a_id}/admission-matrix"
        )
        assert member_matrix.status_code == 200, member_matrix.text
        matrix_ids = {row["dataset_id"] for row in member_matrix.json()["items"]}
        assert matrix_ids == {ds_a_id, ds_cross_id}
        assert ds_b_id not in matrix_ids
        assert (
            env.api.client.get(
                f"/api/models/architectures/{arch_a_id}/checks/{ds_b_id}"
            ).status_code
            == 403
        )
        assert (
            env.api.client.post(
                f"/api/models/architectures/{arch_a_id}/checks",
                json={"dataset_ids": [ds_b_id], "deep": False},
            ).status_code
            == 403
        )
        cross_detail = env.api.client.get(
            f"/api/models/architectures/{arch_a_id}/checks/{ds_cross_id}"
        )
        assert cross_detail.status_code == 200, cross_detail.text
        assert {
            sub["storage_root_name"] for sub in cross_detail.json()["auto_report"]["subsets"]
        } == {"root_a"}
        assert "cross_sub_b" not in cross_detail.text

        member_weights = env.api.client.get("/api/models/weights")
        assert member_weights.status_code == 200, member_weights.text
        assert [row["weight_id"] for row in member_weights.json()["items"]] == [weight_a_id]
        assert env.api.client.get(f"/api/models/weights/{weight_b_id}").status_code == 403

        # 4c. 跨 root_a + root_b 导出 manifest：严密剔除 root_b 路径，保留 root_a 通过子集、data_signature 与 UTC exported_at。
        manifest_resp = env.api.client.get(f"/api/models/architectures/{arch_a_id}/manifest")
        assert manifest_resp.status_code == 200, manifest_resp.text
        assert str(root_b_dir) not in manifest_resp.text
        assert "cross_sub_b" not in manifest_resp.text
        manifest_body = manifest_resp.json()
        exported_at_raw = str(manifest_body["exported_at"])
        exported_dt = datetime.fromisoformat(exported_at_raw.replace("Z", "+00:00"))
        assert exported_dt.tzinfo == UTC

        exported_by_id = {entry["dataset_id"]: entry for entry in manifest_body["datasets"]}
        assert set(exported_by_id) == {ds_a_id, ds_cross_id}
        cross_entry = exported_by_id[ds_cross_id]
        assert cross_entry["data_signature"] == cross_sig
        assert len(cross_entry["passed_subsets"]) == 1
        assert cross_entry["passed_subsets"][0]["storage_root_name"] == "root_a"
        assert cross_entry["passed_subsets"][0]["subset_path"] == str(cross_sub_a)

        # 4d. 成员排队提交 dataset_arch_check 后被管理员撤权为 none -> Worker 执行前复验以结构化诊断拦截中止。
        member_check_resp = env.api.client.post(
            f"/api/models/architectures/{arch_a_id}/checks",
            json={"dataset_ids": [ds_a_id], "deep": False},
        )
        assert member_check_resp.status_code == 202, member_check_resp.text
        revoked_job_id = int(member_check_resp.json()["job_id"])

        with session_scope(env.api.engine, read_only=True) as session:
            before_check = session.scalar(
                select(DatasetArchitectureCheckRow).where(
                    DatasetArchitectureCheckRow.arch_id == arch_a_id,
                    DatasetArchitectureCheckRow.dataset_id == ds_a_id,
                )
            )
            assert before_check is not None
            before_job_id = before_check.last_job_id

        # 管理员撤销 alice 对 root_a 的全部权限（read -> none）。
        assert env.api.login().status_code == 200
        revoke_resp = env.api.client.put(
            "/api/storage-roots/root_a/permissions",
            json={"permissions": {str(alice_id): "none"}},
        )
        assert revoke_resp.status_code == 200, revoke_resp.text

        # Worker 领取排队作业并在执行前复验阶段以结构化权限诊断拦截终止，且不覆写历史检测记录。
        blocked_rec = env.run_queued_job(revoked_job_id)
        assert blocked_rec.summary is not None
        assert blocked_rec.summary.outcome is JobOutcome.FAILED
        acl_samples = [
            sample
            for group in blocked_rec.diagnostics
            if group.rule == "WORKER_ACL_RECHECK"
            for sample in group.samples
        ]
        assert acl_samples
        assert any(
            sample.stage == "作业执行前权限复验"
            and ds_a_id in sample.actual
            and bool(sample.next_step)
            for sample in acl_samples
        )
        with session_scope(env.api.engine, read_only=True) as session:
            after_check = session.scalar(
                select(DatasetArchitectureCheckRow).where(
                    DatasetArchitectureCheckRow.arch_id == arch_a_id,
                    DatasetArchitectureCheckRow.dataset_id == ds_a_id,
                )
            )
            assert after_check is not None
            assert after_check.last_job_id == before_job_id

"""存储根两阶段同步应用（apply）、锁内并发核对与 HTTP API 端到端测试（Platform v2 F1）。

覆盖：
1. 两阶段预览 → 勾选/覆盖 → 原子应用：新增默认 data_origin="未知"、顶部批量来源覆盖、单条覆盖、
   同构容器 merged 与 split 两种模式、扩展格式（hdf5/zarr）仅建按任务入口、批前快照、索引重算
   （datasets.data_signature）、定向 dataset_sizing 提交与 SYNC_STORAGE_DATASETS 审计日志；
2. 锁内 prepare_locked 增量刷新：对既有更新、同根改名与路径迁移 100% 保留人工标注（含 14 项 Markdown、
   未知扩展键与 来源.json）、无关数据集发生大小同步不触发冲突、勾选目标客观链接漂移触发 ConflictError；
3. 安全移除与改名拆分：移入 已移除/<dataset_id>_<name>/ 且磁盘原数据纹丝不动、不复用已移除编号、
   跳过已移除数据集的大小统计；F3 路径迁移单自动收口为 applied + resolved_at；
4. HTTP API 4 个端点仅管理员鉴权（未登录 401、普通成员 403）、完整两阶段请求流、非法输入拒绝、
   Worker ACL 降权复验拦截及 root_usage 占用识别。
所有测试路径均位于 tmp_path，不触碰真实宿主挂载目录。
"""

from __future__ import annotations

import json
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock
from typing import cast
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from httpx import Client
from pydantic import SecretStr
from sqlalchemy import select

from rdp.accounts.models import AccountRow
from rdp.api import create_app
from rdp.api.jobs import configure_jobs
from rdp.api.storage import configure_storage
from rdp.api.storage_sync import configure_storage_sync
from rdp.audit.models import OperationLogRow
from rdp.audit.types import OperationType
from rdp.infra.config import PlatformConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.state import StatePaths, initialize_state, state_paths
from rdp.infra.storage import MountInspector, ProbeSystemAdapter
from rdp.jobs.datasets.models import DatasetRow
from rdp.jobs.datasets.rescan import RescanDependencies
from rdp.jobs.datasets.types import JsonObject
from rdp.jobs.execution import ExecutionWork, ExecutorDependencies, execute_job
from rdp.jobs.models import JobRow
from rdp.jobs.navwrite.allocation import scan_max_dataset_number
from rdp.jobs.navwrite.jsonio import dump_navigation_json
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.progress import ExecutionMonitor, ExecutionSignals
from rdp.jobs.records import claim_job
from rdp.jobs.registry import JobRegistry, production_registry
from rdp.jobs.root_usage import active_jobs_using_root
from rdp.jobs.schedules import ScheduleRegistry
from rdp.jobs.scheduling import resolve_scheduling
from rdp.jobs.scheduling_types import SchedulingCatalog
from rdp.jobs.service import JobService
from rdp.jobs.storage_sync.models import (
    STORAGE_SYNC_APPLY_TYPE,
    STORAGE_SYNC_SCAN_TYPE,
    StorageSyncPreviewReport,
)
from rdp.jobs.storage_sync.store import read_scan_report
from rdp.jobs.types import ExecutionMode, JobClock, JobRecord
from rdp.storage_access import (
    PathMigrationStatus,
    StoragePermission,
    StorageRootPathMigrationRow,
    StorageRootProvider,
    StorageRootRow,
    StorageUsageKind,
)
from tests.accounts.account_api_support import ApiCase, add_actor, api_case
from tests.jobs.scheduling.jobs_scheduling_support import claim_fixture, resources_fixture
from tests.storage_sync.test_scanner import create_nav_dataset, make_lerobot_dir

NOW = datetime(2026, 12, 5, 11, 0, tzinfo=UTC)


@dataclass
class SyncApiEnv:
    """完整的 Web + Worker 同库测试夹具（含动态存储根、假导航层、账号与作业服务）。"""

    api: ApiCase
    paths: StatePaths
    nav_root: Path
    storage_base: Path
    rescan: RescanDependencies
    nav_write: NavWriteDependencies
    worker_registry: JobRegistry

    def make_root(
        self,
        name: str,
        *,
        usage_kind: StorageUsageKind = StorageUsageKind.DATASET,
        path_override: Path | None = None,
    ) -> Path:
        """创建临时目录并在 storage_roots 表登记动态存储根。"""
        root_dir = path_override if path_override is not None else (self.storage_base / name)
        root_dir.mkdir(parents=True, exist_ok=True)
        with session_scope(self.api.engine) as session:
            session.add(
                StorageRootRow(
                    name=name,
                    path=str(root_dir),
                    mount_point=None,
                    uuid=None,
                    nfs_export=None,
                    writable=False,
                    usage_kind=usage_kind.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
        return root_dir

    def run_queued_job(self, job_id: int) -> JobRecord:
        """以真实 Worker 领取并执行一个已排队作业，返回落库后的最终作业记录。"""
        with session_scope(self.api.engine) as session:
            record = claim_job(session, job_id, now=NOW, paths=self.paths, gpu_index=None)
        deps = ExecutorDependencies(
            self.api.engine,
            self.worker_registry,
            self.paths,
            JobClock(lambda: NOW, time.monotonic),
            resources=resources_fixture(self.worker_registry),
            storage=None,
        )
        work = ExecutionWork(record, ExecutionMode.FRESH, None, claim=claim_fixture(record, deps))
        result = execute_job(
            work,
            deps,
            ExecutionSignals(Event(), Event(), ExecutionMonitor([], None, Lock())),
        )
        assert result is not None
        return result


@contextmanager
def sync_api_env(tmp_path: Path) -> Generator[SyncApiEnv]:
    """装配带 storage_sync 路由、Worker 执行依赖与临时导航层的完整测试环境。"""
    nav_root = tmp_path / "nav"
    (nav_root / "按任务").mkdir(parents=True)
    (nav_root / "按格式").mkdir(parents=True)
    storage_base = tmp_path / "srv_storage"
    storage_base.mkdir(parents=True)
    state_dir = tmp_path / "state"
    config = PlatformConfig(state_dir=state_dir, nav_root=nav_root)

    with api_case(state_dir) as base:
        paths = state_paths(config, ())
        initialize_state(paths)
        provider = StorageRootProvider(base.engine)
        inspector = MountInspector(
            (),
            lambda: "",
            lambda _u: None,
            base.clock,
            roots_provider=provider.to_config_roots,
        )
        probe_adapter = ProbeSystemAdapter(read_mountinfo=lambda: "", device_uuid_map=dict)

        app = create_app(None, database=base.engine, clock=base.clock)
        app.state.account_service = base.service
        web_registry = production_registry()
        scheduling = SchedulingCatalog(
            resolve_scheduling(config.jobs, web_registry),
            ScheduleRegistry((), web_registry),
            ZoneInfo("UTC"),
        )
        configure_jobs(app, paths, web_registry, scheduling=scheduling)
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

        rescan = RescanDependencies(base.engine, nav_root, (), None)
        worker_service = JobService(base.engine, production_registry(rescan))
        nav_write = NavWriteDependencies(rescan=rescan, paths=paths, service=worker_service)
        worker_registry = production_registry(rescan, nav_write)

        with TestClient(
            app, raise_server_exceptions=False, headers={"Origin": "http://testserver"}
        ) as client:
            yield SyncApiEnv(
                api=replace(base, app=app, client=cast(Client, client)),
                paths=paths,
                nav_root=nav_root,
                storage_base=storage_base,
                rescan=rescan,
                nav_write=nav_write,
                worker_registry=worker_registry,
            )


def _read_json(path: Path) -> JsonObject:
    """读取 JSON 对象文件并返回字典。"""
    return cast(JsonObject, json.loads(path.read_text(encoding="utf-8")))


def _run_scan_via_api(
    env: SyncApiEnv, root_names: list[str] | None = None
) -> tuple[int, StorageSyncPreviewReport]:
    """通过管理员 HTTP 接口发起扫描并在 Worker 跑完，返回 (scan_job_id, 报告)。"""
    body: dict[str, object] = {} if root_names is None else {"root_names": root_names}
    resp = env.api.client.post("/api/storage-sync/scan", json=body)
    assert resp.status_code == 201, resp.text
    job_id = int(resp.json()["job_id"])
    result = env.run_queued_job(job_id)
    assert result.summary is not None
    assert result.summary.outcome in (JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS)
    return job_id, read_scan_report(env.paths, job_id)


def test_end_to_end_new_datasets_defaults_batch_override_and_split_vs_merged(
    tmp_path: Path,
) -> None:
    """契约：新增默认 data_origin='未知'、支持批量与单条覆盖、容器支持整合并入与拆分独立入库、生成快照与审计。"""
    with sync_api_env(tmp_path) as env:
        assert env.api.login().status_code == 200
        root = env.make_root("disk_new")

        make_lerobot_dir(root / "default_lr", codebase_version="v2.1")
        hdf5_dir = root / "batch_hdf5"
        hdf5_dir.mkdir()
        (hdf5_dir / "ep_0.hdf5").write_bytes(b"\x89HDF")
        mcap_dir = root / "override_mcap"
        mcap_dir.mkdir()
        (mcap_dir / "rec_0.mcap").write_bytes(b"MCAP0")

        for sub in ("spatial", "object"):
            make_lerobot_dir(root / "merged_suite" / sub, codebase_version="v3.0")
            make_lerobot_dir(root / "split_suite" / sub, codebase_version="v2.1")

        # 第一阶段：扫描发现 5 个新增候选（含 2 个容器）。
        scan_id, report = _run_scan_via_api(env)
        by_rel = {item.rel_path: item for item in report.new_datasets}
        assert set(by_rel) == {
            "default_lr",
            "batch_hdf5",
            "override_mcap",
            "merged_suite",
            "split_suite",
        }

        # 第一批先仅应用 default_lr（不设 batch_data_origin，验证默认 data_origin == "未知"）。
        apply_default = env.api.client.post(
            "/api/storage-sync/apply",
            json={
                "scan_job_id": str(scan_id),
                "items": [{"item_id": by_rel["default_lr"].item_id, "kind": "new_dataset"}],
            },
        )
        assert apply_default.status_code == 201, apply_default.text
        rec1 = env.run_queued_job(int(apply_default.json()["job_id"]))
        assert rec1.summary is not None and rec1.summary.outcome is JobOutcome.SUCCEEDED

        default_info = _read_json(env.nav_root / "按任务" / "default_lr" / "数据集信息.json")
        assert default_info["data_origin"] == "未知"
        assert (
            env.nav_root / "按格式" / "lerobot" / "2.1" / "default_lr" / "原始路径.json"
        ).exists()

        # 第二批应用剩余 4 项：batch_data_origin="开源下载"，单条覆盖 override_mcap，merged_suite 整合，split_suite 拆分。
        apply_batch = env.api.client.post(
            "/api/storage-sync/apply",
            json={
                "scan_job_id": str(scan_id),
                "batch_data_origin": "开源下载",
                "items": [
                    {"item_id": by_rel["batch_hdf5"].item_id, "kind": "new_dataset"},
                    {
                        "item_id": by_rel["override_mcap"].item_id,
                        "kind": "new_dataset",
                        "dataset_name": "CustomMcap",
                        "data_origin": "真机采集",
                        "robot_model": "franka",
                        "scene": ["lab"],
                        "tasks": ["grasp"],
                    },
                    {
                        "item_id": by_rel["merged_suite"].item_id,
                        "kind": "new_dataset",
                        "container_mode": "merged",
                    },
                    {
                        "item_id": by_rel["split_suite"].item_id,
                        "kind": "new_dataset",
                        "container_mode": "split",
                    },
                ],
            },
        )
        assert apply_batch.status_code == 201, apply_batch.text
        apply_job_id = int(apply_batch.json()["job_id"])
        rec2 = env.run_queued_job(apply_job_id)
        assert rec2.summary is not None and rec2.summary.outcome is JobOutcome.SUCCEEDED

        # 1. HDF5 继承 batch_data_origin="开源下载"，仅建按任务入口（不违反按格式 CHECK 约束）。
        hdf5_info = _read_json(env.nav_root / "按任务" / "batch_hdf5" / "数据集信息.json")
        assert hdf5_info["data_origin"] == "开源下载"
        hdf5_manifest = _read_json(env.nav_root / "按任务" / "batch_hdf5" / "原始路径.json")
        hdf5_sources = cast(list[dict[str, object]], hdf5_manifest["sources"])
        assert hdf5_sources[0]["format"] == "hdf5"
        assert not (env.nav_root / "按格式" / "hdf5").exists()

        # 2. MCAP 单条覆盖优先生效，且同步生成 按格式/mcap/CustomMcap。
        mcap_info = _read_json(env.nav_root / "按任务" / "CustomMcap" / "数据集信息.json")
        assert mcap_info["data_origin"] == "真机采集"
        assert mcap_info["robot_model"] == "franka"
        assert mcap_info["tasks"] == ["grasp"]
        assert mcap_info["scene"] == ["lab"]
        assert (env.nav_root / "按格式" / "mcap" / "CustomMcap" / "原始路径.json").exists()

        # 3. merged_suite 归并为 1 个数据集且含 2 个 sources；split_suite 拆分为 2 个独立数据集。
        merged_manifest = _read_json(env.nav_root / "按任务" / "merged_suite" / "原始路径.json")
        assert len(cast(list[object], merged_manifest["sources"])) == 2
        assert (env.nav_root / "按任务" / "spatial" / "原始路径.json").exists()
        assert (env.nav_root / "按任务" / "object" / "原始路径.json").exists()

        # 4. 批前快照、DB 索引 data_signature、定向 dataset_sizing 作业与审计日志均已落盘。
        snapshots_dir = env.paths.root / "nav-snapshots"
        assert snapshots_dir.is_dir() and any(snapshots_dir.iterdir())
        with session_scope(env.api.engine, read_only=True) as session:
            db_datasets = list(session.scalars(select(DatasetRow)))
            assert len(db_datasets) == 6
            assert all(row.data_signature for row in db_datasets)
            sizing_jobs = list(
                session.scalars(
                    select(JobRow)
                    .where(JobRow.type_name == "dataset_sizing")
                    .order_by(JobRow.job_id)
                )
            )
            # 第一批 1 个数据集提交 1 条单集统计，第二批 5 个数据集（>3）自动合并为 1 条批量统计（共覆盖全部 6 个数据集）。
            assert len(sizing_jobs) == 2
            assert sizing_jobs[0].parameters.get("dataset_id") is not None
            batch_ids = sizing_jobs[1].parameters.get("dataset_ids")
            assert isinstance(batch_ids, list) and len(cast(list[object], batch_ids)) == 5
            audit_rows = list(
                session.scalars(
                    select(OperationLogRow).where(
                        OperationLogRow.operation == OperationType.SYNC_STORAGE_DATASETS.value
                    )
                )
            )
            assert len(audit_rows) == 2
            assert all(row.result == "success" for row in audit_rows)


def test_existing_update_rename_migration_removal_preserve_manual_fields_and_ignore_unrelated(
    tmp_path: Path,
) -> None:
    """契约：更新/改名/迁移 100% 保留扫后人工标注与来源.json、无关变动零冲突、移除入已移除/且不复用编号。"""
    with sync_api_env(tmp_path) as env:
        assert env.api.login().status_code == 200
        root = env.make_root("disk_main")

        # 1. 无关数据集（dataset-0001）：扫描后模拟自动大小统计修改，不得触发冲突。
        unrelated_dir = make_lerobot_dir(root / "unrelated_ds", codebase_version="v2.1")
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-0001",
            name="UnrelatedDS",
            links={"原始数据": unrelated_dir},
        )

        # 2. 既有容器增量新增子集（dataset-0002）。
        container_dir = root / "robomind_v1"
        sub_a = make_lerobot_dir(container_dir / "sub_a", codebase_version="v2.1")
        make_lerobot_dir(container_dir / "sub_b", codebase_version="v2.1")
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-0002",
            name="RoboMindV1",
            links={"原始数据": container_dir},
            sources=[
                {
                    "source_id": "src_000000000002",
                    "original_path": str(sub_a),
                    "direct_path": str(sub_a),
                    "format": "lerobot",
                    "version": "2.1",
                    "validation_status": "path_exists_only",
                    "source_role": "data",
                }
            ],
            format_entry_rel="按格式/lerobot/2.1/RoboMindV1",
        )

        # 3. 同根改名（dataset-0003）：libero_old 消失，同根出现 libero_old_v3（含两个同构子集）。
        old_libero = root / "libero_old"
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-0003",
            name="LiberoOld",
            links={"原始数据": old_libero},
            sources=[
                {
                    "source_id": "src_000000000003",
                    "original_path": str(old_libero / "spatial"),
                    "direct_path": str(old_libero / "spatial"),
                    "format": "lerobot",
                    "version": "2.1",
                    "validation_status": "path_exists_only",
                    "source_role": "data",
                },
                {
                    "source_id": "src_00000000003b",
                    "original_path": str(old_libero / "object"),
                    "direct_path": str(old_libero / "object"),
                    "format": "lerobot",
                    "version": "2.1",
                    "validation_status": "path_exists_only",
                    "source_role": "data",
                },
            ],
            format_entry_rel="按格式/lerobot/2.1/LiberoOld",
        )
        new_libero = make_lerobot_dir(root / "libero_old_v3" / "spatial", codebase_version="v3.0")
        make_lerobot_dir(root / "libero_old_v3" / "object", codebase_version="v3.0")

        # 4. F3 路径迁移（dataset-0004）：nas_old -> nas_new。
        old_mount = env.storage_base / "nas_old"
        new_mount = env.make_root("nas_mig", path_override=env.storage_base / "nas_new")
        migrated_target = make_lerobot_dir(new_mount / "mig_ds", codebase_version="v2.1")
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-0004",
            name="MigratedDS",
            links={"原始数据": old_mount / "mig_ds"},
            format_entry_rel="按格式/lerobot/2.1/MigratedDS",
        )
        with session_scope(env.api.engine) as session:
            mig_row = StorageRootPathMigrationRow(
                storage_root_name="nas_mig",
                old_path=str(old_mount),
                new_path=str(new_mount),
                status=PathMigrationStatus.PENDING.value,
                created_at=NOW,
                resolved_at=None,
            )
            session.add(mig_row)
            session.flush()
            migration_id = mig_row.migration_id

        # 5. 疑似整库移除（dataset-0005）：链接确认不存在，带按格式副本；盘上其余文件纹丝不动。
        decoy_file = root / "keep_untouched.txt"
        decoy_file.write_text("do-not-touch", encoding="utf-8")
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-0005",
            name="GoneDS",
            links={"原始数据": root / "completely_gone_dir"},
            format_entry_rel="按格式/lerobot/2.1/GoneDS",
        )

        # 第一阶段：执行扫描。
        scan_id, report = _run_scan_via_api(env)
        upd_item = next(u for u in report.existing_updates if u.dataset_id == "dataset-0002")
        ren_item = next(r for r in report.renames_or_replacements if r.dataset_id == "dataset-0003")
        mig_item = next(m for m in report.path_migrations if m.dataset_id == "dataset-0004")
        rem_item = next(r for r in report.suspected_removals if r.dataset_id == "dataset-0005")
        assert rem_item.default_selected is False

        # 扫描后、应用前：
        # (a) 修改无关数据集（模拟 nav_size_sync 更新大小）。
        unrel_info_path = env.nav_root / "按任务" / "UnrelatedDS" / "数据集信息.json"
        unrel_info = _read_json(unrel_info_path)
        unrel_info["size_synced_after_scan"] = "12.3 GiB"
        unrel_info_path.write_bytes(dump_navigation_json(unrel_info))

        # (b) 修改 3 个即将被勾选应用的既有数据集的全部人工标注、未知扩展键与 来源.json。
        for ds_name in ("RoboMindV1", "LiberoOld", "MigratedDS"):
            info_path = env.nav_root / "按任务" / ds_name / "数据集信息.json"
            info_doc = _read_json(info_path)
            info_doc["robot_model"] = "custom_humanoid_v2"
            info_doc["scene"] = ["kitchen", "office"]
            info_doc["tasks"] = ["fold_cloth"]
            info_doc["data_origin"] = "真机采集"
            info_doc["collection"] = "2026-Q4-精选"
            info_doc["notes"] = "扫描后人工补充说明"
            info_doc["x_custom_ext"] = {"author": "qa", "score": 99}
            fields = cast(list[dict[str, object]], info_doc["fields"])
            fields[0]["value_markdown"] = "人工填写的第一项 Markdown"
            info_path.write_bytes(dump_navigation_json(info_doc))

            prov_path = env.nav_root / "按任务" / ds_name / "来源.json"
            prov_doc = _read_json(prov_path)
            prov_doc["manual_provenance_marker"] = f"keep-{ds_name}"
            prov_path.write_bytes(dump_navigation_json(prov_doc))

        # 第二阶段：勾选应用全部 4 项。
        resp = env.api.client.post(
            "/api/storage-sync/apply",
            json={
                "scan_job_id": str(scan_id),
                "items": [
                    {"item_id": upd_item.item_id, "kind": "existing_update"},
                    {"item_id": ren_item.item_id, "kind": "rename_or_replacement"},
                    {"item_id": mig_item.item_id, "kind": "path_migration"},
                    {"item_id": rem_item.item_id, "kind": "suspected_removal"},
                ],
            },
        )
        assert resp.status_code == 201, resp.text
        apply_rec = env.run_queued_job(int(resp.json()["job_id"]))
        assert apply_rec.summary is not None and apply_rec.summary.outcome is JobOutcome.SUCCEEDED

        # 核对 3 个保留数据集的人工标注、未知扩展键与 来源.json 100% 原样保留！
        for ds_name in ("RoboMindV1", "LiberoOld", "MigratedDS"):
            live_info = _read_json(env.nav_root / "按任务" / ds_name / "数据集信息.json")
            assert live_info["robot_model"] == "custom_humanoid_v2"
            assert live_info["scene"] == ["kitchen", "office"]
            assert live_info["tasks"] == ["fold_cloth"]
            assert live_info["data_origin"] == "真机采集"
            assert live_info["collection"] == "2026-Q4-精选"
            assert live_info["notes"] == "扫描后人工补充说明"
            assert live_info["x_custom_ext"] == {"author": "qa", "score": 99}
            live_fields = cast(list[dict[str, object]], live_info["fields"])
            assert live_fields[0]["value_markdown"] == "人工填写的第一项 Markdown"
            live_prov = _read_json(env.nav_root / "按任务" / ds_name / "来源.json")
            assert live_prov["manual_provenance_marker"] == f"keep-{ds_name}"

        # 核对 RoboMindV1 客观 sources 已纳入 sub_b。
        rm_manifest = _read_json(env.nav_root / "按任务" / "RoboMindV1" / "原始路径.json")
        rm_directs = {
            str(src["direct_path"]) for src in cast(list[dict[str, object]], rm_manifest["sources"])
        }
        assert str(container_dir / "sub_b") in rm_directs

        # 核对 LiberoOld 锁定原 dataset-0003 且软链改指向 libero_old_v3。
        lib_link = env.nav_root / "按任务" / "LiberoOld" / "原始数据"
        assert str(lib_link.readlink()) == str(new_libero.parent)
        lib_manifest = _read_json(env.nav_root / "按任务" / "LiberoOld" / "原始路径.json")
        assert lib_manifest["dataset_id"] == "dataset-0003"

        # 核对 MigratedDS 软链与 direct_path 指向新位置、original_path 保持旧路径、迁移单标为 applied。
        mig_link = env.nav_root / "按任务" / "MigratedDS" / "原始数据"
        assert str(mig_link.readlink()) == str(migrated_target)
        mig_manifest = _read_json(env.nav_root / "按任务" / "MigratedDS" / "原始路径.json")
        mig_src = cast(list[dict[str, object]], mig_manifest["sources"])[0]
        assert mig_src["direct_path"] == str(migrated_target)
        assert mig_src["original_path"] == str(old_mount / "mig_ds")
        with session_scope(env.api.engine, read_only=True) as session:
            persisted_mig = session.get(StorageRootPathMigrationRow, migration_id)
            assert persisted_mig is not None
            assert persisted_mig.status == PathMigrationStatus.APPLIED.value
            assert persisted_mig.resolved_at is not None

        # 核对 GoneDS 安全移入 已移除/dataset-0005_GoneDS（含格式副本），磁盘无损，编号不再复用且跳过大小统计。
        assert not (env.nav_root / "按任务" / "GoneDS").exists()
        assert (env.nav_root / "已移除" / "dataset-0005_GoneDS" / "原始路径.json").exists()
        assert (env.nav_root / "已移除" / "dataset-0005_GoneDS__格式_1" / "原始路径.json").exists()
        assert decoy_file.read_text(encoding="utf-8") == "do-not-touch"
        assert scan_max_dataset_number(env.nav_root) == 5

        with session_scope(env.api.engine, read_only=True) as session:
            sizing_targets = {
                str(row.parameters.get("dataset_id"))
                for row in session.scalars(
                    select(JobRow).where(JobRow.type_name == "dataset_sizing")
                )
            }
            assert "dataset-0005" not in sizing_targets
            assert {"dataset-0002", "dataset-0003", "dataset-0004"} <= sizing_targets


def test_selected_dataset_link_drift_conflicts_and_rename_split_mode(tmp_path: Path) -> None:
    """契约：勾选数据集客观链接并发漂移时 ConflictError 且零落盘；改名切回 split_new_and_remove 原子拆分。"""
    with sync_api_env(tmp_path) as env:
        assert env.api.login().status_code == 200
        root = env.make_root("disk_conflict")

        # 准备 1 个同根改名候选（dataset-0001）。
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-0001",
            name="OldTask",
            links={"原始数据": root / "old_task_dir"},
        )
        new_task_dir = make_lerobot_dir(root / "old_task_dir_v2", codebase_version="v2.1")

        scan_id, report = _run_scan_via_api(env)
        assert len(report.renames_or_replacements) == 1
        ren = report.renames_or_replacements[0]

        # 1. 扫描后人为改写已勾选数据集的客观软链目标 -> 锁内检测到客观漂移，作业失败且导航层零变更。
        link_path = env.nav_root / "按任务" / "OldTask" / "原始数据"
        orig_target = str(link_path.readlink())
        link_path.unlink()
        link_path.symlink_to(root / "someone_else_repointed")

        bad_apply = env.api.client.post(
            "/api/storage-sync/apply",
            json={
                "scan_job_id": str(scan_id),
                "items": [{"item_id": ren.item_id, "kind": "rename_or_replacement"}],
            },
        )
        assert bad_apply.status_code == 201
        failed_rec = env.run_queued_job(int(bad_apply.json()["job_id"]))
        assert failed_rec.summary is not None and failed_rec.summary.outcome is JobOutcome.FAILED
        # 确认未被移入 已移除/。
        assert (env.nav_root / "按任务" / "OldTask").exists()

        # 2. 恢复软链后以 split_new_and_remove 模式执行：旧库进 已移除/dataset-0001_OldTask，新库分配 dataset-02（不复用 1 号）。
        link_path.unlink()
        link_path.symlink_to(orig_target)
        split_apply = env.api.client.post(
            "/api/storage-sync/apply",
            json={
                "scan_job_id": str(scan_id),
                "batch_data_origin": "开源下载",
                "items": [
                    {
                        "item_id": ren.item_id,
                        "kind": "rename_or_replacement",
                        "rename_mode": "split_new_and_remove",
                    }
                ],
            },
        )
        assert split_apply.status_code == 201
        ok_rec = env.run_queued_job(int(split_apply.json()["job_id"]))
        assert ok_rec.summary is not None and ok_rec.summary.outcome is JobOutcome.SUCCEEDED
        assert (env.nav_root / "已移除" / "dataset-0001_OldTask" / "原始路径.json").exists()
        new_manifest = _read_json(env.nav_root / "按任务" / new_task_dir.name / "原始路径.json")
        assert new_manifest["dataset_id"] == "dataset-02"


def test_http_api_admin_auth_validation_root_usage_and_worker_acl_demotion(tmp_path: Path) -> None:
    """契约：4 个端点严控管理员权限（401/403）、校验非法请求、作业占位阻断根删除、降权后 Worker ACL 拦截。"""
    with sync_api_env(tmp_path) as env:
        root = env.make_root("disk_api")
        make_lerobot_dir(root / "api_ds", codebase_version="v2.1")
        add_actor(env.api, name="alice")

        # 1. 未登录：全部 4 个端点返回 401。
        assert env.api.client.post("/api/storage-sync/scan", json={}).status_code == 401
        assert env.api.client.get("/api/storage-sync/scans/latest").status_code == 401
        assert env.api.client.get("/api/storage-sync/scans/1").status_code == 401
        assert env.api.client.post("/api/storage-sync/apply", json={}).status_code == 401

        # 2. 普通成员登录：全部 4 个端点返回 403（即使请求体无效也先被权限门禁拦截）。
        member_secret = SecretStr("member-updated-value")
        assert env.api.login("alice", member_secret).status_code == 200
        assert env.api.client.post("/api/storage-sync/scan", json={}).status_code == 403
        assert env.api.client.get("/api/storage-sync/scans/latest").status_code == 403
        assert env.api.client.get("/api/storage-sync/scans/1").status_code == 403
        assert env.api.client.post("/api/storage-sync/apply", json={"bad": 1}).status_code == 403

        # 3. 管理员登录：首次查询 latest 为空；未知存储根拒绝；合法扫描排队并占用存储根。
        assert env.api.login().status_code == 200
        empty_latest = env.api.client.get("/api/storage-sync/scans/latest")
        assert empty_latest.status_code == 200
        assert empty_latest.json()["job"] is None
        assert empty_latest.json()["report_available"] is False

        unknown_root = env.api.client.post(
            "/api/storage-sync/scan", json={"root_names": ["nonexistent_root"]}
        )
        assert unknown_root.status_code == 400

        queued_scan_resp = env.api.client.post("/api/storage-sync/scan", json={})
        assert queued_scan_resp.status_code == 201
        scan_job_id = int(queued_scan_resp.json()["job_id"])
        assert queued_scan_resp.json()["type_name"] == STORAGE_SYNC_SCAN_TYPE

        # 排队期间：未完成扫描不能提交 apply；root_usage 正确报告该全根扫描占用 disk_api。
        early_apply = env.api.client.post(
            "/api/storage-sync/apply",
            json={
                "scan_job_id": str(scan_job_id),
                "items": [{"item_id": "new:fake", "kind": "new_dataset"}],
            },
        )
        assert early_apply.status_code == 400
        with session_scope(env.api.engine, read_only=True) as session:
            blockers = active_jobs_using_root(session, "disk_api", root_path=str(root))
            assert any(item.job_id == scan_job_id for item in blockers)

        # 执行扫描后，latest 与 /{job_id} 均可返回完整预览报告。
        scan_rec = env.run_queued_job(scan_job_id)
        assert scan_rec.summary is not None and scan_rec.summary.outcome is JobOutcome.SUCCEEDED
        latest_resp = env.api.client.get("/api/storage-sync/scans/latest")
        by_id_resp = env.api.client.get(f"/api/storage-sync/scans/{scan_job_id}")
        assert latest_resp.status_code == 200 and by_id_resp.status_code == 200
        assert latest_resp.json()["report_available"] is True
        assert by_id_resp.json()["report"]["scan_job_id"] == scan_job_id
        new_item_id = by_id_resp.json()["report"]["new_datasets"][0]["item_id"]

        # 不存在的 item_id 被拒绝（400）。
        bad_item = env.api.client.post(
            "/api/storage-sync/apply",
            json={
                "scan_job_id": str(scan_job_id),
                "items": [{"item_id": "new:does-not-exist", "kind": "new_dataset"}],
            },
        )
        assert bad_item.status_code == 400

        # 合法提交 apply：排队时占用存储根；且普通成员在作业列表中看不到 storage_sync_* 作业。
        apply_resp = env.api.client.post(
            "/api/storage-sync/apply",
            json={
                "scan_job_id": str(scan_job_id),
                "items": [{"item_id": new_item_id, "kind": "new_dataset"}],
            },
        )
        assert apply_resp.status_code == 201
        apply_job_id = int(apply_resp.json()["job_id"])
        assert apply_resp.json()["type_name"] == STORAGE_SYNC_APPLY_TYPE

        with session_scope(env.api.engine, read_only=True) as session:
            apply_blockers = active_jobs_using_root(session, "disk_api", root_path=str(root))
            assert any(item.job_id == apply_job_id for item in apply_blockers)

        assert env.api.login("alice", member_secret).status_code == 200
        member_jobs = env.api.client.get("/api/jobs")
        assert member_jobs.status_code == 200
        member_job_types = {item["type_name"] for item in member_jobs.json()["items"]}
        assert STORAGE_SYNC_SCAN_TYPE not in member_job_types
        assert STORAGE_SYNC_APPLY_TYPE not in member_job_types

        # 4. 模拟管理员提交 apply 后在排队期间被降权为普通成员：Worker ACL 复核必须拦截并令作业失败！
        with session_scope(env.api.engine) as session:
            admin_row = session.scalar(select(AccountRow).where(AccountRow.login_name == "admin"))
            assert admin_row is not None
            admin_row.role = "member"

        blocked_rec = env.run_queued_job(apply_job_id)
        assert blocked_rec.summary is not None and blocked_rec.summary.outcome is JobOutcome.FAILED
        assert not (env.nav_root / "按任务" / "api_ds").exists()

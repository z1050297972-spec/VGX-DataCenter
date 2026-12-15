"""模型仓库与数据集检查 Worker 作业测试（M2-B）。

覆盖：
1. model_arch_ensure_dir：安全逐层建目录、软链逃逸拦截、离线根标记 offline、审计日志；
2. model_weights_scan：放法 1 严格只扫第 1 层一级子目录（忽略第 2 层拆分但递归统计总大小/文件数）、
   transferring 临时文件与近 60 秒 mtime 防呆、缺失/离线保留原大小、auto_register 自动入账；
3. Worker 执行前 ACL 二次复验（recheck_worker_job_acl）与 F3 活跃作业占用识别（active_jobs_using_root）。
"""

import json
import math
import os
import sys
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from threading import Event, Lock
from typing import Any

import pytest
from sqlalchemy import Engine, select

from rdp.accounts.errors import AuthorizationError
from rdp.accounts.models import AccountRow
from rdp.audit.types import AuditContext
from rdp.infra.actors import ActorRef
from rdp.infra.config import PlatformConfig, StorageConfig
from rdp.infra.db.connection import create_database_engine, session_scope
from rdp.infra.db.migration import migrate
from rdp.infra.state import StatePaths, initialize_state, state_paths
from rdp.infra.storage import (
    DeviceNumber,
    MountInspector,
    StorageAccessChecker,
    read_storage_root,
)
from rdp.jobs import _acl
from rdp.jobs.datasets.models import DatasetRow, DatasetScanRow, EntryRow, LinkRow, SourceRow
from rdp.jobs.execution import ExecutionWork, ExecutorDependencies, execute_job
from rdp.jobs.model_registry import (
    DATASET_VALIDATION_TYPE,
    MODEL_ARCH_ENSURE_DIR_TYPE,
    MODEL_WEIGHTS_SCAN_TYPE,
    ModelRegistryDependencies,
    read_weights_scan_snapshot,
)
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.progress import ExecutionMonitor, ExecutionSignals
from rdp.jobs.records import NewJob, StateChange, claim_job, find_job, insert_job, transition_job
from rdp.jobs.registry import production_registry
from rdp.jobs.root_usage import active_jobs_using_root
from rdp.jobs.types import ExecutionMode, JobClock, JobState
from rdp.models import (
    CreateArchitectureInput,
    CreateWeightInput,
    ModelArchitectureRow,
    ModelWeightRow,
    WriteContext,
    create_architecture,
    create_weight,
)
from rdp.storage_access import (
    StoragePermission,
    StorageRootPermissionRow,
    StorageRootProvider,
    StorageRootRow,
    StorageUsageKind,
)
from tests.jobs.validator_support import install_validator, tiny_mp4

T1 = datetime(2026, 12, 5, 11, 0, 0, tzinfo=UTC)
AUDIT = AuditContext(source_ip="127.0.0.1", request_id="223e4567e89b42d3a456426614174000")
ADMIN = ActorRef(1, "管理员")
MEMBER = ActorRef(2, "研究员")
UUID_W = "11111111-1111-4111-8111-111111111111"
UUID_D1 = "22222222-2222-4222-8222-222222222222"
UUID_D2 = "33333333-3333-4333-8333-333333333333"
_DUMMY_DIGEST_1 = "digest-placeholder-1"
_DUMMY_DIGEST_2 = "digest-placeholder-2"


class FakeClock(JobClock):
    """确定性测试时钟。"""

    def __init__(self, start: datetime) -> None:
        self._now = start
        self._mono = 100.0

    def now(self) -> datetime:
        return self._now

    def monotonic(self) -> float:
        self._mono += 0.01
        return self._mono

    def advance(self, seconds: float) -> None:
        self._now += timedelta(seconds=seconds)


def _write_parquet(path: Path, columns: dict[str, list[Any]]) -> None:
    """使用 pyarrow 写测试 parquet 文件。"""
    pa = import_module("pyarrow")
    pq = import_module("pyarrow.parquet")
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(pa.table(columns), path)


def _build_lerobot_v2(
    root: Path,
    *,
    codebase_version: str = "v2.1",
    num_episodes: int = 3,
    frames_per_ep: int = 60,
    nan_frame: bool = False,
) -> Path:
    """构造 LeRobot v2.0 / v2.1 测试子集。"""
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
        "total_episodes": num_episodes,
        "total_frames": num_episodes * frames_per_ep,
        "splits": {"train": f"0:{num_episodes}"},
        "total_tasks": 1,
        "chunks_size": 1000,
        "data_path": "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet",
        "video_path": "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4",
        "features": features,
    }
    (root / "meta/info.json").write_text(json.dumps(info), encoding="utf-8")
    (root / "meta/tasks.jsonl").write_text(
        json.dumps({"task_index": 0, "task": "pick cube"}) + "\n", encoding="utf-8"
    )
    ep_lines: list[str] = []
    for ep in range(num_episodes):
        ep_lines.append(
            json.dumps({"episode_index": ep, "tasks": ["pick cube"], "length": frames_per_ep})
        )
        states: list[list[float]] = []
        actions: list[list[float]] = []
        for frame in range(frames_per_ep):
            v = math.sin((ep * frames_per_ep + frame) * 0.15)
            s = [v + 0.1 * d for d in range(4)]
            a = [v + 0.4 + 0.1 * d for d in range(4)]
            if nan_frame and ep == 0 and frame == 0:
                s[0] = float("nan")
            states.append(s)
            actions.append(a)
        _write_parquet(
            root / f"data/chunk-000/episode_{ep:06d}.parquet",
            {
                "episode_index": [ep] * frames_per_ep,
                "frame_index": list(range(frames_per_ep)),
                "index": list(range(ep * frames_per_ep, (ep + 1) * frames_per_ep)),
                "timestamp": [frame / 30.0 for frame in range(frames_per_ep)],
                "task_index": [0] * frames_per_ep,
                "observation.state": states,
                "action": actions,
            },
        )
        for idx in range(3):
            vf = root / f"videos/chunk-000/observation.images.cam_{idx}/episode_{ep:06d}.mp4"
            vf.parent.mkdir(parents=True, exist_ok=True)
            vf.write_bytes(tiny_mp4())
    (root / "meta/episodes.jsonl").write_text("\n".join(ep_lines) + "\n", encoding="utf-8")
    (root / "meta/stats.json").write_text(json.dumps({"action": {"mean": [0.0]}}), encoding="utf-8")
    return root


def _setup_worker_env(
    tmp_path: Path,
    *,
    online_roots: set[str] | None = None,
    writable_data: bool = False,
    transferring_grace_s: float = 60.0,
) -> tuple[Engine, StatePaths, FakeClock, ModelRegistryDependencies, dict[str, Path]]:
    """构造含动态存储根、受控挂载检查器与模型依赖的隔离 Worker 环境。"""
    weights_dir = tmp_path / "storage" / "weights_root"
    ds1_dir = tmp_path / "storage" / "ds_root_1"
    ds2_dir = tmp_path / "storage" / "ds_root_2"
    for directory in (weights_dir, ds1_dir, ds2_dir):
        directory.mkdir(parents=True, exist_ok=True)

    root_dirs = {"weights_root": weights_dir, "ds_root_1": ds1_dir, "ds_root_2": ds2_dir}
    online = online_roots if online_roots is not None else set(root_dirs)

    state_dir = tmp_path / "state"
    cfg = PlatformConfig(state_dir=state_dir)
    base_registry = production_registry()
    paths = state_paths(cfg, tuple(item.display_name for item in base_registry.definitions()))
    initialize_state(paths)
    migrate(paths, now=T1)
    engine = create_database_engine(paths.database)

    with session_scope(engine) as session:
        session.add_all(
            [
                AccountRow(
                    account_id=1,
                    login_name="admin",
                    display_name="管理员",
                    role="administrator",
                    status="enabled",
                    password_hash=_DUMMY_DIGEST_1,
                    must_change_password=False,
                    failed_attempts=0,
                    created_at=T1,
                    updated_at=T1,
                    created_by_id=None,
                    created_by_name="ops",
                    updated_by_id=None,
                    updated_by_name="ops",
                ),
                AccountRow(
                    account_id=2,
                    login_name="member",
                    display_name="研究员",
                    role="member",
                    status="enabled",
                    password_hash=_DUMMY_DIGEST_2,
                    must_change_password=False,
                    failed_attempts=0,
                    created_at=T1,
                    updated_at=T1,
                    created_by_id=1,
                    created_by_name="管理员",
                    updated_by_id=1,
                    updated_by_name="管理员",
                ),
                StorageRootRow(
                    name="weights_root",
                    path=str(weights_dir),
                    mount_point=str(weights_dir),
                    uuid=UUID_W,
                    nfs_export=None,
                    writable=True,
                    usage_kind=StorageUsageKind.MODEL_WEIGHTS.value,
                    default_member_permission=StoragePermission.READ_WRITE.value,
                    created_at=T1,
                    updated_at=T1,
                ),
                StorageRootRow(
                    name="ds_root_1",
                    path=str(ds1_dir),
                    mount_point=str(ds1_dir),
                    uuid=UUID_D1,
                    nfs_export=None,
                    writable=writable_data,
                    usage_kind=StorageUsageKind.DATASET.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=T1,
                    updated_at=T1,
                ),
                StorageRootRow(
                    name="ds_root_2",
                    path=str(ds2_dir),
                    mount_point=str(ds2_dir),
                    uuid=UUID_D2,
                    nfs_export=None,
                    writable=writable_data,
                    usage_kind=StorageUsageKind.DATASET.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=T1,
                    updated_at=T1,
                ),
            ]
        )

    clock = FakeClock(T1)
    uuid_map = {
        UUID_W: DeviceNumber(8, 1),
        UUID_D1: DeviceNumber(8, 2),
        UUID_D2: DeviceNumber(8, 3),
    }

    def _read_mountinfo() -> str:
        mode = "rw" if writable_data else "ro"
        lines: list[str] = []
        if "weights_root" in online:
            lines.append(f"20 1 8:1 / {weights_dir} rw - ext4 /dev/sdb1 rw\n")
        if "ds_root_1" in online:
            lines.append(f"21 1 8:2 / {ds1_dir} {mode} - ext4 /dev/sdc1 {mode}\n")
        if "ds_root_2" in online:
            lines.append(f"22 1 8:3 / {ds2_dir} {mode} - ext4 /dev/sdd1 {mode}\n")
        return "".join(lines)

    provider = StorageRootProvider(engine)
    inspector = MountInspector(
        (),
        _read_mountinfo,
        lambda u: uuid_map.get(u),
        clock.now,
        roots_provider=provider.to_config_roots,
    )
    checker = StorageAccessChecker(
        inspector,
        StorageConfig(access_timeout_s=2.0),
        read_storage_root,
        roots_provider=provider.to_config_roots,
    )
    model_deps = ModelRegistryDependencies(
        engine=engine,
        storage=checker,
        paths=paths,
        transferring_grace_s=transferring_grace_s,
        nav_root=install_validator(tmp_path / "nav"),
    )
    return engine, paths, clock, model_deps, root_dirs


def _run_model_job(
    engine: Engine,
    paths: StatePaths,
    clock: FakeClock,
    model_deps: ModelRegistryDependencies,
    *,
    type_name: str,
    parameters: dict[str, object],
    actor: ActorRef = ADMIN,
) -> tuple[int, JobOutcome | None]:
    """插入并经真实 execute_job 边界运行一条模型作业，返回 (job_id, outcome)。"""
    registry = production_registry(model_registry_dependencies=model_deps)
    definition = registry.lookup(type_name)
    assert definition is not None
    with session_scope(engine) as session:
        rec = insert_job(session, NewJob(definition, parameters, actor, clock.now(), None))
        job_id = rec.job_id
        claimed = claim_job(
            session,
            job_id,
            now=clock.now(),
            paths=paths,
            gpu_index=None,
        )
    deps = ExecutorDependencies(
        engine=engine,
        registry=registry,
        paths=paths,
        clock=clock,
        resources=None,
        storage=model_deps.storage,
    )
    signals = ExecutionSignals(Event(), Event(), ExecutionMonitor([], None, Lock()))
    result = execute_job(
        ExecutionWork(claimed, ExecutionMode.FRESH, None, claim=None), deps, signals
    )
    assert result is not None and result.summary is not None
    return job_id, result.summary.outcome


build_lerobot_v2 = _build_lerobot_v2
setup_worker_env = _setup_worker_env
run_model_job = _run_model_job


def test_ensure_dir_success_symlink_reject_and_offline(tmp_path: Path) -> None:
    """契约：model_arch_ensure_dir 安全创建多级目录更新 ready，遇软链逃逸拒绝，离线标 offline。"""
    online: set[str] = {"weights_root"}
    engine, paths, clock, model_deps, root_dirs = _setup_worker_env(tmp_path, online_roots=online)
    try:
        admin_ctx = WriteContext(actor=ADMIN, audit=AUDIT, now=T1, role="administrator")
        with session_scope(engine) as session:
            arch = create_architecture(
                session,
                CreateArchitectureInput(
                    slug="lingbot_vla_v2",
                    name="LingBot-VLA v2",
                    storage_root_name="weights_root",
                    base_rel_dir="_models/lingbot",
                    weights_rel_dir="runs",
                ),
                ctx=admin_ctx,
            )

        # 1. 在线创建成功。
        _, outcome = _run_model_job(
            engine,
            paths,
            clock,
            model_deps,
            type_name=MODEL_ARCH_ENSURE_DIR_TYPE,
            parameters={"arch_id": arch.arch_id},
        )
        assert outcome is JobOutcome.SUCCEEDED
        assert (root_dirs["weights_root"] / "_models/lingbot/runs").is_dir()
        with session_scope(engine, read_only=True) as session:
            row = session.get(ModelArchitectureRow, arch.arch_id)
            assert row is not None and row.dir_status == "ready"

        # 2. 软链逃逸必须失败拦截。
        outside = tmp_path / "outside_dir"
        outside.mkdir()
        (root_dirs["weights_root"] / "escape_link").symlink_to(outside)
        with session_scope(engine) as session:
            arch_sym = create_architecture(
                session,
                CreateArchitectureInput(
                    slug="sym_arch",
                    name="软链测试架构",
                    storage_root_name="weights_root",
                    base_rel_dir="escape_link/sub",
                ),
                ctx=admin_ctx,
            )
        _, sym_outcome = _run_model_job(
            engine,
            paths,
            clock,
            model_deps,
            type_name=MODEL_ARCH_ENSURE_DIR_TYPE,
            parameters={"arch_id": arch_sym.arch_id},
        )
        assert sym_outcome is JobOutcome.FAILED
        assert not (outside / "sub").exists()

        # 3. 存储根离线时标记 dir_status='offline' 并失败退出。
        online.clear()
        _, off_outcome = _run_model_job(
            engine,
            paths,
            clock,
            model_deps,
            type_name=MODEL_ARCH_ENSURE_DIR_TYPE,
            parameters={"arch_id": arch.arch_id},
        )
        assert off_outcome is JobOutcome.FAILED
        with session_scope(engine, read_only=True) as session:
            row = session.get(ModelArchitectureRow, arch.arch_id)
            assert row is not None and row.dir_status == "offline"
    finally:
        engine.dispose()


def test_weights_scan_first_level_only_transferring_and_offline_preserves_size(
    tmp_path: Path,
) -> None:
    """契约：严格只扫第 1 层一级目录（不拆第 2 层）、transferring 防呆、离线保原大小、auto_register。"""
    online: set[str] = {"weights_root"}
    engine, paths, clock, model_deps, root_dirs = _setup_worker_env(
        tmp_path, online_roots=online, transferring_grace_s=60.0
    )
    try:
        admin_ctx = WriteContext(actor=ADMIN, audit=AUDIT, now=T1, role="administrator")
        with session_scope(engine) as session:
            arch = create_architecture(
                session,
                CreateArchitectureInput(
                    slug="vla_weights",
                    name="VLA 权重测试",
                    storage_root_name="weights_root",
                    base_rel_dir="vla_weights",
                ),
                ctx=admin_ctx,
            )
            w_registered = create_weight(
                session,
                CreateWeightInput(
                    arch_id=arch.arch_id,
                    name="exp-registered",
                    storage_rel_path="exp-registered",
                    weight_kind="posttrain",
                ),
                ctx=admin_ctx,
            )
            w_missing = create_weight(
                session,
                CreateWeightInput(
                    arch_id=arch.arch_id,
                    name="exp-gone",
                    storage_rel_path="exp-gone",
                    weight_kind="base",
                ),
                ctx=admin_ctx,
            )

        base = root_dirs["weights_root"] / "vla_weights"
        # 一级目录 1（已登记）：内含两层 checkpoint 子目录，必须合并统计且绝不拆分第 2 层！
        reg_dir = base / "exp-registered"
        (reg_dir / "checkpoint-1000").mkdir(parents=True)
        (reg_dir / "checkpoint-2000").mkdir(parents=True)
        f1 = reg_dir / "checkpoint-1000/model.safetensors"
        f2 = reg_dir / "checkpoint-2000/model.safetensors"
        f1.write_bytes(b"A" * 120)
        f2.write_bytes(b"B" * 280)

        # 一级目录 2（未登记、已稳定）
        new_dir = base / "exp-new-stable"
        (new_dir / "step-500").mkdir(parents=True)
        f3 = new_dir / "step-500/weights.bin"
        f3.write_bytes(b"C" * 500)

        # 一级目录 3（未登记、含临时传输文件 .tmp -> transferring）
        tmp_dir = base / "exp-copying-tmp"
        tmp_dir.mkdir(parents=True)
        f4 = tmp_dir / "shard.safetensors.tmp"
        f4.write_bytes(b"D" * 64)

        # 一级目录 4（未登记、刚修改 <60s -> transferring）
        recent_dir = base / "exp-recent-mtime"
        recent_dir.mkdir(parents=True)
        f5 = recent_dir / "model.bin"
        f5.write_bytes(b"E" * 90)

        # 裸文件（不建权重条目，只记告警计数）
        (base / "README.txt").write_text("note", encoding="utf-8")

        # 把稳定目录的 mtime 调回 5 分钟前，把 recent 目录设为刚修改（now - 5s）。
        old_ts = (T1 - timedelta(minutes=5)).timestamp()
        recent_ts = (T1 - timedelta(seconds=5)).timestamp()
        for p in (
            reg_dir,
            reg_dir / "checkpoint-1000",
            reg_dir / "checkpoint-2000",
            f1,
            f2,
            new_dir,
            new_dir / "step-500",
            f3,
            tmp_dir,
            f4,
        ):
            os.utime(p, (old_ts, old_ts))
        os.utime(recent_dir, (recent_ts, recent_ts))
        os.utime(f5, (recent_ts, recent_ts))

        job_id, outcome = _run_model_job(
            engine,
            paths,
            clock,
            model_deps,
            type_name=MODEL_WEIGHTS_SCAN_TYPE,
            parameters={"arch_id": arch.arch_id, "auto_register": False},
        )
        assert outcome in {JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS}

        snap = read_weights_scan_snapshot(paths, job_id)
        assert snap is not None
        assert snap.root_online is True
        assert snap.dir_exists is True
        assert snap.bare_file_count == 1
        assert snap.existing_updated == 1
        assert snap.missing_marked == 1
        assert snap.transferring_count == 2
        # 严格只扫第 1 层：仅 3 个未登记一级目录，不含 checkpoint-1000 / step-500！
        cand_map = {c.storage_rel_path: c for c in snap.unregistered_candidates}
        assert set(cand_map) == {"exp-new-stable", "exp-copying-tmp", "exp-recent-mtime"}
        assert cand_map["exp-new-stable"].disk_status == "present"
        assert cand_map["exp-new-stable"].size_bytes == 500
        assert cand_map["exp-new-stable"].file_count == 1
        assert cand_map["exp-copying-tmp"].disk_status == "transferring"
        assert cand_map["exp-recent-mtime"].disk_status == "transferring"

        with session_scope(engine, read_only=True) as session:
            r_reg = session.get(ModelWeightRow, w_registered.weight_id)
            r_miss = session.get(ModelWeightRow, w_missing.weight_id)
            assert r_reg is not None
            assert r_reg.disk_status == "present"
            assert r_reg.size_bytes == 400
            assert r_reg.file_count == 2
            assert r_miss is not None and r_miss.disk_status == "missing"

        # 离线扫描：必须标记 offline 并保留原 size_bytes == 400 / file_count == 2！
        online.clear()
        off_job_id, off_outcome = _run_model_job(
            engine,
            paths,
            clock,
            model_deps,
            type_name=MODEL_WEIGHTS_SCAN_TYPE,
            parameters={"arch_id": arch.arch_id, "auto_register": False},
        )
        assert off_outcome is JobOutcome.SUCCEEDED_WITH_WARNINGS
        off_snap = read_weights_scan_snapshot(paths, off_job_id)
        assert off_snap is not None and off_snap.root_online is False
        with session_scope(engine, read_only=True) as session:
            r_reg = session.get(ModelWeightRow, w_registered.weight_id)
            assert r_reg is not None
            assert r_reg.disk_status == "offline"
            assert r_reg.size_bytes == 400
            assert r_reg.file_count == 2

        # 恢复在线并开启 auto_register=True：自动入账 3 条一级目录！
        online.add("weights_root")
        auto_job_id, _ = _run_model_job(
            engine,
            paths,
            clock,
            model_deps,
            type_name=MODEL_WEIGHTS_SCAN_TYPE,
            parameters={
                "arch_id": arch.arch_id,
                "auto_register": True,
                "default_weight_kind": "pretrain",
            },
        )
        auto_snap = read_weights_scan_snapshot(paths, auto_job_id)
        assert auto_snap is not None and auto_snap.auto_registered_count == 3
        with session_scope(engine, read_only=True) as session:
            all_rels = set(
                session.scalars(
                    select(ModelWeightRow.storage_rel_path).where(
                        ModelWeightRow.arch_id == arch.arch_id
                    )
                )
            )
            assert {
                "exp-registered",
                "exp-gone",
                "exp-new-stable",
                "exp-copying-tmp",
                "exp-recent-mtime",
            } == all_rels
    finally:
        engine.dispose()


def _insert_indexed_ds(
    engine: Engine,
    *,
    dataset_id: str,
    name: str,
    data_signature: str,
    sources: tuple[tuple[str, str, Path], ...],
) -> None:
    """为作业测试向可重建索引表插入数据集与数据块来源。"""
    with session_scope(engine) as session:
        scan = session.scalar(select(DatasetScanRow).limit(1))
        if scan is None:
            scan = DatasetScanRow(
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
            session.add(scan)
            session.flush()
        ep = f"数据集/{name}"
        session.add(
            DatasetRow(
                dataset_id=dataset_id,
                name=name,
                canonical_entry_path=ep,
                scan_id=scan.scan_id,
                fingerprint={"entries": []},
                data_origin="real",
                recorded_size_bytes=None,
                size_bytes=1024,
                size_checked_at=T1,
                scene=[],
                tasks=[],
                robot_model="r1lite",
                fps=30,
                data_signature=data_signature,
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
                name=name,
                dataset_roots=[str(path) for _, _, path in sources],
                provenance_present=False,
                fingerprint={"path": ep, "links": []},
                recorded_size_bytes=None,
                size_bytes=1024,
                size_checked_at=T1,
                aria2_count=0,
                incomplete_count=0,
            )
        )
        session.flush()
        for ordinal, (src_id, root_name, path) in enumerate(sources):
            session.add(
                LinkRow(
                    entry_path=ep,
                    ordinal=ordinal,
                    name=src_id,
                    source_path=str(path),
                    source_type="directory",
                    derived_entry_path=f"{ep}/{src_id}",
                    observed_target=str(path),
                    storage_root_name=root_name,
                    status="available",
                    checked_at=T1,
                )
            )
            session.add(
                SourceRow(
                    entry_path=ep,
                    ordinal=ordinal,
                    source_id=src_id,
                    original_path=str(path),
                    direct_path=str(path),
                    derived_entry_path=str(path),
                    format="lerobot",
                    version="2.1",
                    validation_status=None,
                    storage_root_name=root_name,
                    status="available",
                    checked_at=T1,
                    robot_type="r1lite",
                    fps=30.0,
                    fps_rounded=30,
                    codebase_version="v2.1",
                    meta_checked_at=T1,
                )
            )


insert_indexed_ds = _insert_indexed_ds


def test_worker_acl_recheck_and_root_usage_blocking(tmp_path: Path) -> None:
    """契约：Worker 执行前复验拦截撤权成员的 3 个模型作业；活跃模型作业被 F3 active_jobs_using_root 识别。"""
    engine, paths, _clock, model_deps, root_dirs = _setup_worker_env(tmp_path)
    try:
        admin_ctx = WriteContext(actor=ADMIN, audit=AUDIT, now=T1, role="administrator")
        _insert_indexed_ds(
            engine,
            dataset_id="id-ds1",
            name="ds1",
            data_signature="sig1",
            sources=(("s1", "ds_root_1", root_dirs["ds_root_1"] / "d1"),),
        )
        with session_scope(engine) as session:
            arch = create_architecture(
                session,
                CreateArchitectureInput(
                    slug="acl_arch",
                    name="ACL 架构",
                    storage_root_name="weights_root",
                    base_rel_dir="acl_arch",
                ),
                ctx=admin_ctx,
            )
            # 撤销普通成员对 weights_root 的写权限（降至 read），并撤销对 ds_root_1 的读权限（降至 none）。
            session.add_all(
                [
                    StorageRootPermissionRow(
                        account_id=2,
                        storage_root_name="weights_root",
                        permission=StoragePermission.READ.value,
                        updated_at=T1,
                        updated_by_account_id=1,
                    ),
                    StorageRootPermissionRow(
                        account_id=2,
                        storage_root_name="ds_root_1",
                        permission=StoragePermission.NONE.value,
                        updated_at=T1,
                        updated_by_account_id=1,
                    ),
                ]
            )

        registry = production_registry(model_registry_dependencies=model_deps)
        with session_scope(engine) as session:
            ensure_def = registry.lookup(MODEL_ARCH_ENSURE_DIR_TYPE)
            scan_def = registry.lookup(MODEL_WEIGHTS_SCAN_TYPE)
            check_def = registry.lookup(DATASET_VALIDATION_TYPE)
            assert ensure_def is not None and scan_def is not None and check_def is not None

            j_ensure = insert_job(
                session, NewJob(ensure_def, {"arch_id": arch.arch_id}, MEMBER, T1, None)
            )
            j_scan_auto = insert_job(
                session,
                NewJob(
                    scan_def,
                    {"arch_id": arch.arch_id, "auto_register": True},
                    MEMBER,
                    T1,
                    None,
                ),
            )
            j_scan_ro = insert_job(
                session,
                NewJob(
                    scan_def,
                    {"arch_id": arch.arch_id, "auto_register": False},
                    MEMBER,
                    T1,
                    None,
                ),
            )
            j_check = insert_job(
                session,
                NewJob(
                    check_def,
                    {"dataset_id": "id-ds1", "rate_tol": 0.001},
                    MEMBER,
                    T1,
                    None,
                ),
            )

            # F3 active_jobs_using_root 必须识别出占用 weights_root 和 ds_root_1 的活跃模型作业。
            w_jobs = {item.job_type for item in active_jobs_using_root(session, "weights_root")}
            assert {
                MODEL_ARCH_ENSURE_DIR_TYPE,
                MODEL_WEIGHTS_SCAN_TYPE,
            } <= w_jobs
            d_jobs = {item.job_type for item in active_jobs_using_root(session, "ds_root_1")}
            assert DATASET_VALIDATION_TYPE in d_jobs

        # 逐一验证 Worker 二次复验：ensure_dir(需写)、scan auto_register(需写)、dataset_validation(禁访数据集) 均拦 403；只读 scan 放行。
        with pytest.raises(AuthorizationError):
            _acl.recheck_worker_job_acl(engine, paths, j_ensure, ensure_def)
        with pytest.raises(AuthorizationError):
            _acl.recheck_worker_job_acl(engine, paths, j_scan_auto, scan_def)
        with pytest.raises(AuthorizationError):
            _acl.recheck_worker_job_acl(engine, paths, j_check, check_def)
        _acl.recheck_worker_job_acl(engine, paths, j_scan_ro, scan_def)

        # 验证 transition_job 收尾后不再阻断（保持引用使用）。
        with session_scope(engine) as session:
            for rec in (j_ensure, j_scan_auto, j_scan_ro, j_check):
                transition_job(
                    session, rec.job_id, StateChange(JobState.QUEUED, JobState.CANCELLED, T1)
                )
            assert active_jobs_using_root(session, "weights_root") == ()
    finally:
        engine.dispose()


@pytest.mark.parametrize("writable", [True, False])
def test_validation_publishes_raw_reports_only_on_writable_roots(
    tmp_path: Path, writable: bool
) -> None:
    """检查只写可写根的报告，保留未知字段与空白，工具崩溃留下的临时内容不能覆盖旧文件。"""
    engine, paths, clock, deps, roots = setup_worker_env(tmp_path, writable_data=writable)
    try:
        directory = roots["ds_root_1"] / "sample"
        (directory / "data").mkdir(parents=True)
        (directory / "meta").mkdir()
        original = directory / "meta/info.json"
        original.write_bytes(b"{}")
        insert_indexed_ds(
            engine,
            dataset_id="ds-1",
            name="sample",
            data_signature="sig",
            sources=(("source", "ds_root_1", directory),),
        )
        entry = deps.nav_root / "工具/lerobot_validator/bin/lerobot_validator"
        payload = '{  "unknown": "保留原文", "verdict": "fail" }\n'.encode()
        entry.write_text(
            f"#!{sys.executable}\nfrom pathlib import Path\nimport sys\nPath(sys.argv[-1]).write_bytes({payload!r})\n"
        )

        def run() -> JobOutcome | None:
            return run_model_job(
                engine,
                paths,
                clock,
                deps,
                type_name=DATASET_VALIDATION_TYPE,
                parameters={"dataset_id": "ds-1", "rate_tol": 0.001},
            )[1]

        report = directory / "report.json"
        if not writable:
            assert run() == JobOutcome.FAILED
            assert not report.exists()
            return
        assert run() == JobOutcome.SUCCEEDED
        assert report.read_bytes() == payload
        entry.write_text(
            f"#!{sys.executable}\nfrom pathlib import Path\nimport sys\nPath(sys.argv[-1]).write_bytes(b'partial')\nsys.exit(7)\n"
        )
        assert run() == JobOutcome.FAILED
        assert report.read_bytes() == payload
        assert original.read_bytes() == b"{}"
    finally:
        engine.dispose()


def test_validation_partial_failure_only_lists_current_reports(tmp_path: Path) -> None:
    """一个子集的工具失败后继续检查其他子集，不把磁盘上的旧报告当本次产物。"""
    from rdp.jobs.model_registry.dataset_validation import report_locations

    engine, paths, clock, deps, roots = setup_worker_env(tmp_path, writable_data=True)
    try:
        root = roots["ds_root_1"] / "container"
        for name in ("a", "b"):
            (root / name / "meta").mkdir(parents=True)
            (root / name / "data").mkdir()
        (root / "a/report.json").write_text("old")
        insert_indexed_ds(
            engine,
            dataset_id="ds-1",
            name="suite",
            data_signature="sig",
            sources=(("suite", "ds_root_1", root),),
        )
        entry = deps.nav_root / "工具/lerobot_validator/bin/lerobot_validator"
        entry.write_text(
            f"#!{sys.executable}\nfrom pathlib import Path\nimport sys\nif Path(sys.argv[1]).name=='a': sys.exit(2)\nPath(sys.argv[-1]).write_text('{{}}')\n"
        )
        job_id, outcome = run_model_job(
            engine,
            paths,
            clock,
            deps,
            type_name=DATASET_VALIDATION_TYPE,
            parameters={"dataset_id": "ds-1", "rate_tol": 0.001},
        )
        assert outcome == JobOutcome.PARTIALLY_SUCCEEDED
        assert (root / "a/report.json").read_text() == "old"
        assert (root / "b/report.json").read_text() == "{}"
        assert report_locations(paths, job_id, frozenset({"ds_root_1"})) == ["suite/b/report.json"]
    finally:
        engine.dispose()


def test_validation_distinguishes_readonly_root_from_missing_member_permission(
    tmp_path: Path,
) -> None:
    """验证契约：存储盘登记为只读时明确提示改用终端或迁移，仅在可写盘无权时引导联系管理员授权。"""
    # 1. 存储盘本身只读（writable=False）：管理员执行也无法写 report.json，不得引导联系管理员授权。
    engine_ro, paths_ro, clock_ro, deps_ro, roots_ro = setup_worker_env(
        tmp_path / "ro", writable_data=False
    )
    try:
        ro_dir = roots_ro["ds_root_1"] / "libero_object"
        (ro_dir / "meta").mkdir(parents=True)
        (ro_dir / "data").mkdir()
        (ro_dir / "meta/info.json").write_bytes(b"{}")
        insert_indexed_ds(
            engine_ro,
            dataset_id="ds-ro",
            name="libero_object",
            data_signature="sig-ro",
            sources=(("原始数据", "ds_root_1", ro_dir),),
        )
        ro_job_id, ro_outcome = run_model_job(
            engine_ro,
            paths_ro,
            clock_ro,
            deps_ro,
            type_name=DATASET_VALIDATION_TYPE,
            parameters={"dataset_id": "ds-ro", "rate_tol": 0.001},
            actor=ADMIN,
        )
        assert ro_outcome == JobOutcome.FAILED
        with session_scope(engine_ro, read_only=True) as session:
            ro_job = find_job(session, ro_job_id)
        assert ro_job is not None and ro_job.diagnostics
        ro_diag = ro_job.diagnostics[0].samples[0]
        assert ro_diag.rule == "dataset_validation.readonly_root"
        assert "只读" in ro_diag.actual and "report.json" in ro_diag.actual
        assert f"rdp inspect-lerobot --deep {ro_dir} --rate-tol" in ro_diag.next_step
        assert "RDP_CONFIG" in ro_diag.next_step
        assert "nas_platform" in ro_diag.next_step
        assert "联系管理员" not in ro_diag.next_step
    finally:
        engine_ro.dispose()

    # 2. 存储盘可写（writable=True）但普通成员仅 read 权限：保留原有的权限不足与授权引导。
    engine_rw, paths_rw, clock_rw, deps_rw, roots_rw = setup_worker_env(
        tmp_path / "rw", writable_data=True
    )
    try:
        rw_dir_writable = roots_rw["ds_root_2"] / "libero_rw_writable"
        rw_dir_readonly_perm = roots_rw["ds_root_1"] / "libero_rw_perm"
        for d in (rw_dir_writable, rw_dir_readonly_perm):
            (d / "meta").mkdir(parents=True)
            (d / "data").mkdir()
            (d / "meta/info.json").write_bytes(b"{}")
        # 赋予成员对 ds_root_2 的读写权，使其通过作业级 ACL 入口并在执行器中触达仅 read 的 ds_root_1 链接。
        with session_scope(engine_rw) as session:
            session.add(
                StorageRootPermissionRow(
                    account_id=2,
                    storage_root_name="ds_root_2",
                    permission=StoragePermission.READ_WRITE.value,
                    updated_at=T1,
                    updated_by_account_id=1,
                )
            )
        insert_indexed_ds(
            engine_rw,
            dataset_id="ds-rw",
            name="libero_rw",
            data_signature="sig-rw",
            sources=(
                ("可写链接", "ds_root_2", rw_dir_writable),
                ("原始数据", "ds_root_1", rw_dir_readonly_perm),
            ),
        )
        rw_job_id, rw_outcome = run_model_job(
            engine_rw,
            paths_rw,
            clock_rw,
            deps_rw,
            type_name=DATASET_VALIDATION_TYPE,
            parameters={"dataset_id": "ds-rw", "rate_tol": 0.001},
            actor=MEMBER,
        )
        assert rw_outcome == JobOutcome.FAILED
        with session_scope(engine_rw, read_only=True) as session:
            rw_job = find_job(session, rw_job_id)
        assert rw_job is not None and rw_job.diagnostics
        rw_diag = rw_job.diagnostics[0].samples[0]
        assert rw_diag.rule == "STORAGE_ROOT_ACL"
        assert "数据链接 原始数据 不可写" in rw_diag.actual
        assert "请联系管理员在存储根或账号权限页面授权" in rw_diag.next_step
    finally:
        engine_rw.dispose()


def test_validation_requires_explicit_rate_tol_and_passes_to_tool(tmp_path: Path) -> None:
    """验证契约：DatasetValidationParameters 必填 rate_tol（无默认 0.001），并按 --rate-tol 透传工具且落盘前不写 report.json。"""
    from pydantic import ValidationError

    from rdp.jobs.lerobot_validator import ValidatorRun
    from rdp.jobs.model_registry.dataset_validation import DatasetValidationParameters

    with pytest.raises(ValidationError):
        DatasetValidationParameters.model_validate({"dataset_id": "ds-1"})
    for bad_tol in (-0.01, 1.0, 1.5, math.nan, math.inf, True, "0.001"):
        with pytest.raises(ValidationError):
            DatasetValidationParameters.model_validate({"dataset_id": "ds-1", "rate_tol": bad_tol})
    valid_zero = DatasetValidationParameters.model_validate({"dataset_id": "ds-1", "rate_tol": 0})
    assert valid_zero.rate_tol == 0.0

    with pytest.raises(ValueError, match="rate_tol"):
        ValidatorRun(tmp_path).inspect(tmp_path, rate_tol=-0.1)

    engine, paths, clock, deps, roots = setup_worker_env(tmp_path / "env", writable_data=True)
    try:
        subset = roots["ds_root_1"] / "tol_subset"
        (subset / "meta").mkdir(parents=True)
        (subset / "data").mkdir()
        (subset / "meta/info.json").write_text("{}", encoding="utf-8")
        insert_indexed_ds(
            engine,
            dataset_id="ds-tol",
            name="tol_subset",
            data_signature="sig-tol",
            sources=(("src", "ds_root_1", subset),),
        )
        observed_args = tmp_path / "observed_args.json"
        entry = deps.nav_root / "工具/lerobot_validator/bin/lerobot_validator"
        # 工具运行期间验证数据集目录尚无 report.json 预占位，并记录收到的真实 argv。
        entry.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "from pathlib import Path\n"
            "target = Path(sys.argv[1])\n"
            "assert not (target / 'report.json').exists(), '落盘前不应预写 report.json'\n"
            f"Path({str(observed_args)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
            "Path(sys.argv[-1]).write_text(json.dumps({'status': 'warn', 'verdict': 'warn'}), encoding='utf-8')\n",
            encoding="utf-8",
        )
        job_id, outcome = run_model_job(
            engine,
            paths,
            clock,
            deps,
            type_name=DATASET_VALIDATION_TYPE,
            parameters={"dataset_id": "ds-tol", "rate_tol": 0.005},
        )
        assert outcome == JobOutcome.SUCCEEDED
        argv = json.loads(observed_args.read_text(encoding="utf-8"))
        tol_idx = argv.index("--rate-tol")
        assert argv[tol_idx + 1] == "0.005"
        assert json.loads((subset / "report.json").read_text(encoding="utf-8"))["verdict"] == "warn"
        with session_scope(engine, read_only=True) as session:
            rec = find_job(session, job_id)
            assert rec.parameters["rate_tol"] == 0.005
    finally:
        engine.dispose()


def test_validation_fatal_errors_expose_debug_details_and_bound_stderr(tmp_path: Path) -> None:
    """验证契约：工具非零退出与 IO 异常在 job.diagnostics 保留退出码、命令行、子集路径与有界 stderr 堆栈。"""
    from rdp.jobs.lerobot_validator import VALIDATOR_DIAGNOSTIC_STDERR_MAX_CHARS

    engine, paths, clock, deps, roots = setup_worker_env(tmp_path / "fatal", writable_data=True)
    try:
        container = roots["ds_root_1"] / "fatal_suite"
        sub_err = container / "sub_err"
        sub_long = container / "sub_long"
        for sub in (sub_err, sub_long):
            (sub / "meta").mkdir(parents=True)
            (sub / "data").mkdir()
            (sub / "meta/info.json").write_text("{}", encoding="utf-8")
        insert_indexed_ds(
            engine,
            dataset_id="ds-fatal",
            name="fatal_suite",
            data_signature="sig-fatal",
            sources=(("suite", "ds_root_1", container),),
        )
        entry = deps.nav_root / "工具/lerobot_validator/bin/lerobot_validator"
        entry.write_text(
            f"#!{sys.executable}\n"
            "import sys\n"
            "from pathlib import Path\n"
            "target = Path(sys.argv[1])\n"
            "if target.name == 'sub_err':\n"
            "    sys.stderr.write('Traceback (most recent call last):\\n')\n"
            "    sys.stderr.write('  File \"validator.py\", line 88, in run\\n')\n"
            "    sys.stderr.write('PermissionError: [Errno 13] denied on info.json\\n')\n"
            "    sys.exit(2)\n"
            "sys.stderr.write('HEAD_MARKER ' + ('x' * 12000) + '\\nROOT_CAUSE_TAIL\\n')\n"
            "sys.exit(9)\n",
            encoding="utf-8",
        )
        job_id, outcome = run_model_job(
            engine,
            paths,
            clock,
            deps,
            type_name=DATASET_VALIDATION_TYPE,
            parameters={"dataset_id": "ds-fatal", "rate_tol": 0.002},
        )
        assert outcome == JobOutcome.FAILED
        assert not (sub_err / "report.json").exists()
        assert not (sub_long / "report.json").exists()
        with session_scope(engine, read_only=True) as session:
            rec = find_job(session, job_id)
        samples = [sample for group in rec.diagnostics for sample in group.samples]
        assert len(samples) == 2

        by_dir = {
            next(obj.value for obj in sample.objects if obj.key == "directory"): sample
            for sample in samples
        }
        err_sample = by_dir[str(sub_err)]
        err_objs = {obj.key: obj.value for obj in err_sample.objects}
        assert err_objs["returncode"] == "2"
        assert "--rate-tol 0.002" in err_objs["command"]
        assert "PermissionError: [Errno 13] denied on info.json" in err_objs["stderr_tail"]
        assert "退出码 2" in err_sample.actual
        assert str(sub_err) in err_sample.actual

        long_sample = by_dir[str(sub_long)]
        long_objs = {obj.key: obj.value for obj in long_sample.objects}
        assert long_objs["returncode"] == "9"
        assert len(long_objs["stderr_tail"]) <= VALIDATOR_DIAGNOSTIC_STDERR_MAX_CHARS
        assert "HEAD_MARKER" in long_objs["stderr_tail"]
        assert "ROOT_CAUSE_TAIL" in long_objs["stderr_tail"]
        assert "已截断" in long_objs["stderr_tail"]
    finally:
        engine.dispose()

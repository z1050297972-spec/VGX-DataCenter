"""模型仓库与多版本架构准入 Worker 作业测试（M2-B）。

覆盖：
1. model_arch_ensure_dir：安全逐层建目录、软链逃逸拦截、离线根标记 offline、审计日志；
2. model_weights_scan：放法 1 严格只扫第 1 层一级子目录（忽略第 2 层拆分但递归统计总大小/文件数）、
   transferring 临时文件与近 60 秒 mtime 防呆、缺失/离线保留原大小、auto_register 自动入账；
3. dataset_arch_check：多版本 LeRobot（v2.0/v2.1/v3.0/0.6.x+ language）夹具检测、
   多子集 partial_pass、部分离线根 subset_skipped_offline 且不覆写已有有效 checked_data_signature、
   重跑保留人工审核结论；
4. Worker 执行前 ACL 二次复验（recheck_worker_job_acl）与 F3 活跃作业占用识别（active_jobs_using_root）。
"""

import json
import math
import os
import shlex
from datetime import UTC, datetime, timedelta
from importlib import import_module
from pathlib import Path
from threading import Event, Lock
from typing import Any, cast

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
from rdp.jobs.datasets.models import DatasetRow, DatasetScanRow, EntryRow, SourceRow
from rdp.jobs.execution import ExecutionWork, ExecutorDependencies, execute_job
from rdp.jobs.model_registry import (
    DATASET_ARCH_CHECK_TYPE,
    MODEL_ARCH_ENSURE_DIR_TYPE,
    MODEL_WEIGHTS_SCAN_TYPE,
    ModelRegistryDependencies,
    read_weights_scan_snapshot,
)
from rdp.jobs.models import JobRow
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.progress import ExecutionMonitor, ExecutionSignals
from rdp.jobs.records import NewJob, StateChange, claim_job, insert_job, transition_job
from rdp.jobs.registry import production_registry
from rdp.jobs.root_usage import active_jobs_using_root
from rdp.jobs.types import ExecutionMode, JobClock, JobState
from rdp.models import (
    CheckSpec,
    CreateArchitectureInput,
    CreateWeightInput,
    DatasetArchitectureCheckRow,
    ManualChecklistAnswer,
    ManualReviewInput,
    ModelArchitectureRow,
    ModelWeightRow,
    WriteContext,
    auto_review_pending_checks,
    create_architecture,
    create_weight,
    save_manual_review,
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


def _build_lerobot_v3(root: Path, *, with_06_language: bool = False) -> Path:
    """构造 LeRobot v3.0 / 0.6.x+（含 language dtype 与 tools）测试子集。"""
    (root / "meta").mkdir(parents=True, exist_ok=True)
    num_episodes = 3
    frames_per_ep = 60
    features: dict[str, Any] = {
        "observation.state": {"dtype": "float32", "shape": [2], "names": ["x", "y"]},
        "action": {"dtype": "float32", "shape": [2], "names": ["dx", "dy"]},
    }
    for idx in range(3):
        features[f"observation.images.cam_{idx}"] = {
            "dtype": "video",
            "shape": [480, 640, 3],
            "names": ["height", "width", "channels"],
            "info": {"video.codec": "h264", "video.fps": 30.0, "video.is_depth_map": False},
        }
    if with_06_language:
        features["observation.language"] = {"dtype": "language", "shape": [1]}
    info: dict[str, Any] = {
        "codebase_version": "v3.0",
        "robot_type": "autolife",
        "fps": 30.0,
        "total_episodes": num_episodes,
        "total_frames": num_episodes * frames_per_ep,
        "splits": {"train": f"0:{num_episodes}"},
        "total_tasks": 1,
        "chunks_size": 1000,
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
        "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
        "features": features,
    }
    if with_06_language:
        info["tools"] = [{"name": "gripper"}]
    (root / "meta/info.json").write_text(json.dumps(info), encoding="utf-8")
    (root / "meta/stats.json").write_text(
        json.dumps({"action": {"mean": [0.0, 0.0]}}), encoding="utf-8"
    )
    _write_parquet(root / "meta/tasks.parquet", {"task": ["fold cloth"], "task_index": [0]})
    ep_dur = frames_per_ep / 30.0
    _write_parquet(
        root / "meta/episodes/chunk-000/file-000.parquet",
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
            v = math.sin((ep * frames_per_ep + frame) * 0.2)
            ep_col.append(ep)
            frame_col.append(frame)
            ts_col.append(frame / 30.0)
            task_col.append(0)
            states.append([v, v + 0.1])
            actions.append([v + 0.4, v + 0.5])
    _write_parquet(
        root / "data/chunk-000/file-000.parquet",
        {
            "episode_index": ep_col,
            "frame_index": frame_col,
            "index": list(range(len(frame_col))),
            "timestamp": ts_col,
            "task_index": task_col,
            "observation.state": states,
            "action": actions,
        },
    )
    for idx in range(3):
        vf = root / f"videos/observation.images.cam_{idx}/chunk-000/file-000.mp4"
        vf.parent.mkdir(parents=True, exist_ok=True)
        vf.write_bytes(tiny_mp4())
    return root


def _setup_worker_env(
    tmp_path: Path,
    *,
    online_roots: set[str] | None = None,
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
                    writable=False,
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
                    writable=False,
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
        lines: list[str] = []
        if "weights_root" in online:
            lines.append(f"20 1 8:1 / {weights_dir} rw - ext4 /dev/sdb1 rw\n")
        if "ds_root_1" in online:
            lines.append(f"21 1 8:2 / {ds1_dir} ro - ext4 /dev/sdc1 ro\n")
        if "ds_root_2" in online:
            lines.append(f"22 1 8:3 / {ds2_dir} ro - ext4 /dev/sdd1 ro\n")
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


def test_dataset_arch_check_multiversion_partial_pass_offline_and_preserves_review(
    tmp_path: Path,
) -> None:
    """契约：覆盖 v2.0/v2.1/v3.0/0.6.x、partial_pass、部分离线不覆写有效签名及保留人工审核结论。"""
    online: set[str] = {"weights_root", "ds_root_1", "ds_root_2"}
    engine, paths, clock, model_deps, root_dirs = _setup_worker_env(tmp_path, online_roots=online)
    try:
        ds1 = root_dirs["ds_root_1"]
        ds2 = root_dirs["ds_root_2"]

        # 构造 4 个 LeRobot 版本夹具 + 1 个有传输残留的子集。
        dir_v20 = _build_lerobot_v2(ds1 / "ds_v20", codebase_version="v2.0")
        dir_v21 = _build_lerobot_v2(ds1 / "ds_v21", codebase_version="v2.1")
        dir_v30 = _build_lerobot_v3(ds1 / "ds_v30", with_06_language=False)
        dir_06 = _build_lerobot_v3(ds1 / "ds_06", with_06_language=True)
        # 多子集容器目录：1 个通过 + 1 个有残留失败 -> partial_pass！
        container = ds1 / "ds_multi"
        _build_lerobot_v2(container / "subset_good", codebase_version="v2.1")
        _build_lerobot_v2(container / "subset_bad", codebase_version="v2.1", nan_frame=True)
        (container / "subset_bad" / "copy.part").write_bytes(b"x")
        # 跨根数据集：子集 A 在 ds_root_1，子集 B 在 ds_root_2（后续离线测试）。
        cross_a = _build_lerobot_v2(ds1 / "cross_a", codebase_version="v2.1")
        cross_b = _build_lerobot_v2(ds2 / "cross_b", codebase_version="v2.1")

        _insert_indexed_ds(
            engine,
            dataset_id="id-v20",
            name="ds_v20",
            data_signature="sig-v20",
            sources=(("s0", "ds_root_1", dir_v20),),
        )
        _insert_indexed_ds(
            engine,
            dataset_id="id-v21",
            name="ds_v21",
            data_signature="sig-v21",
            sources=(("s1", "ds_root_1", dir_v21),),
        )
        _insert_indexed_ds(
            engine,
            dataset_id="id-v30",
            name="ds_v30",
            data_signature="sig-v30",
            sources=(("s2", "ds_root_1", dir_v30),),
        )
        _insert_indexed_ds(
            engine,
            dataset_id="id-06",
            name="ds_06",
            data_signature="sig-06",
            sources=(("s3", "ds_root_1", dir_06),),
        )
        _insert_indexed_ds(
            engine,
            dataset_id="id-multi",
            name="ds_multi",
            data_signature="sig-multi",
            sources=(("s4", "ds_root_1", container),),
        )
        _insert_indexed_ds(
            engine,
            dataset_id="id-cross",
            name="ds_cross",
            data_signature="sig-cross-valid",
            sources=(("sa", "ds_root_1", cross_a), ("sb", "ds_root_2", cross_b)),
        )

        admin_ctx = WriteContext(actor=ADMIN, audit=AUDIT, now=T1, role="administrator")
        with session_scope(engine) as session:
            # 允许 2.0/2.1/3.0 的通用架构。
            arch = create_architecture(
                session,
                CreateArchitectureInput(
                    slug="multi_ver",
                    name="全版本兼容架构",
                    check_spec=CheckSpec(allowed_versions=("2.0", "2.1", "3.0")),
                    inherit_default_storage=False,
                ),
                ctx=admin_ctx,
            )

        # 1. 一次批量检测全部 6 个数据集（全部存储根在线）。
        job_id, outcome = _run_model_job(
            engine,
            paths,
            clock,
            model_deps,
            type_name=DATASET_ARCH_CHECK_TYPE,
            parameters={
                "arch_id": arch.arch_id,
                "dataset_ids": ["id-v20", "id-v21", "id-v30", "id-06", "id-multi", "id-cross"],
                "deep": False,
            },
        )
        assert outcome in {JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS}

        with session_scope(engine) as session:
            # 同一作业仅记录一份溯源，逐子集命令可以独立复制，不依赖已经回收的临时目录。
            job = session.get(JobRow, job_id)
            assert job and job.log_path
            log = (paths.root / job.log_path).read_text()
            assert log.count("executable_sha256") == 1
            commands = [
                shlex.split(line.split("执行命令：", 1)[1])
                for line in log.splitlines()
                if "执行命令：" in line
            ]
            assert len(commands) == 8
            assert all(len(command) == 2 and Path(command[1]).is_dir() for command in commands)
            for ok_id in ("id-v20", "id-v21", "id-v30", "id-cross"):
                row = session.scalar(
                    select(DatasetArchitectureCheckRow).where(
                        DatasetArchitectureCheckRow.dataset_id == ok_id,
                        DatasetArchitectureCheckRow.arch_id == arch.arch_id,
                    )
                )
                assert row is not None, ok_id
                assert row.auto_verdict == "pass", (ok_id, row.auto_report_json)
                assert row.subset_failed == 0
                assert row.subset_skipped_offline == 0

            # 0.6.x 特征保留在摘要中，不改变结论。
            r06 = session.scalar(
                select(DatasetArchitectureCheckRow).where(
                    DatasetArchitectureCheckRow.dataset_id == "id-06"
                )
            )
            assert r06 is not None and r06.auto_report_json is not None
            assert r06.auto_verdict == "pass"
            assert r06.subset_failed == 0
            assert r06.subset_warned == 0
            subsets06 = cast(list[dict[str, Any]], r06.auto_report_json["subsets"])
            first_sub = subsets06[0]
            shallow06 = cast(dict[str, Any], first_sub["shallow"])
            assert shallow06["has_lerobot_06_features"] is True
            assert first_sub["l2_checks"] == []

            # 多子集容器 -> partial_pass（1 pass + 1 fail）。
            rmulti = session.scalar(
                select(DatasetArchitectureCheckRow).where(
                    DatasetArchitectureCheckRow.dataset_id == "id-multi"
                )
            )
            assert rmulti is not None
            assert rmulti.auto_verdict == "partial_pass"
            assert rmulti.subset_total == 2
            assert rmulti.subset_passed == 1
            assert rmulti.subset_failed == 1

            # 为 id-cross 写入人工审核结论，验证后续重跑保留人工字段。
            save_manual_review(
                session,
                arch.arch_id,
                "id-cross",
                ManualReviewInput(
                    manual_checklist=(
                        ManualChecklistAnswer(
                            key="state_action_semantics", status="pass", note="核验通过"
                        ),
                    ),
                    pipeline_decision="ready",
                    decision_note="保留我",
                ),
                ctx=admin_ctx,
            )

            # 模拟数据集 data_signature 变更，同时令 ds_root_2 离线。
            ds_cross_row = session.get(DatasetRow, "id-cross")
            assert ds_cross_row is not None
            ds_cross_row.data_signature = "sig-cross-new"

        online.remove("ds_root_2")
        _, off_outcome = _run_model_job(
            engine,
            paths,
            clock,
            model_deps,
            type_name=DATASET_ARCH_CHECK_TYPE,
            parameters={"arch_id": arch.arch_id, "dataset_ids": ["id-cross"], "deep": True},
        )
        assert off_outcome in {JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS}

        with session_scope(engine, read_only=True) as session:
            rcross = session.scalar(
                select(DatasetArchitectureCheckRow).where(
                    DatasetArchitectureCheckRow.dataset_id == "id-cross",
                    DatasetArchitectureCheckRow.arch_id == arch.arch_id,
                )
            )
            assert rcross is not None
            assert rcross.subset_total == 2
            assert rcross.subset_passed == 1
            assert rcross.subset_failed == 0
            assert rcross.subset_skipped_offline == 1
            assert rcross.auto_verdict == "partial_pass"
            # 关键不变量 1：存在离线跳过时绝不覆写已有有效 checked_data_signature！
            assert rcross.checked_data_signature == "sig-cross-valid"
            # 关键不变量 2：严格保留人工审核结论！
            assert rcross.pipeline_decision == "ready"
            assert rcross.decision_note == "保留我"
            assert rcross.reviewed_by_name == "管理员"
    finally:
        engine.dispose()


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
            check_def = registry.lookup(DATASET_ARCH_CHECK_TYPE)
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
                    {"arch_id": arch.arch_id, "dataset_ids": ["id-ds1"], "deep": False},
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
                DATASET_ARCH_CHECK_TYPE,
            } <= w_jobs
            d_jobs = {item.job_type for item in active_jobs_using_root(session, "ds_root_1")}
            assert DATASET_ARCH_CHECK_TYPE in d_jobs

        # 逐一验证 Worker 二次复验：ensure_dir(需写)、scan auto_register(需写)、arch_check(禁访数据集) 均拦 403；只读 scan 放行。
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


def test_same_result_across_architectures_and_failed_recheck(tmp_path: Path) -> None:
    """两种架构使用同一 11 项报告，重检时缺失或崩溃的工具必须留下 error，与不合格区分。"""

    engine, paths, clock, deps, roots = _setup_worker_env(tmp_path)
    try:
        subset = _build_lerobot_v3(roots["ds_root_1"] / "no action")
        _insert_indexed_ds(
            engine,
            dataset_id="ds",
            name="common",
            data_signature="v1",
            sources=(("source", "ds_root_1", subset),),
        )
        ctx = WriteContext(actor=ADMIN, audit=AUDIT, now=T1, role="administrator")
        with session_scope(engine) as session:
            arches = [
                create_architecture(
                    session,
                    CreateArchitectureInput(
                        slug=name, name=name, template_id=name, inherit_default_storage=False
                    ),
                    ctx=ctx,
                )
                for name in ("lingbot_vla_v2", "lerobot_0_3")
            ]

        def run(arch_id: int) -> DatasetArchitectureCheckRow:
            _run_model_job(
                engine,
                paths,
                clock,
                deps,
                type_name=DATASET_ARCH_CHECK_TYPE,
                parameters={"arch_id": arch_id, "dataset_ids": ["ds"]},
            )
            with session_scope(engine, read_only=True) as session:
                row = session.scalar(
                    select(DatasetArchitectureCheckRow).where(
                        DatasetArchitectureCheckRow.arch_id == arch_id
                    )
                )
                assert row and row.auto_report_json
                session.expunge(row)
                return row

        reports: list[object] = []
        for arch in arches:
            row = run(arch.arch_id)
            assert row.auto_verdict == "pass" and row.auto_report_json
            reports.append(row.auto_report_json["subsets"])
        # 加入旧版同帧告警不应改变统一结果，初审也不再打开数据目录。
        with session_scope(engine) as session:
            first = session.scalar(
                select(DatasetArchitectureCheckRow).where(
                    DatasetArchitectureCheckRow.arch_id == arches[0].arch_id
                )
            )
            assert first and first.auto_report_json
            report = dict(first.auto_report_json)
            subsets = cast(list[dict[str, object]], report["subsets"])
            report["subsets"] = [
                {
                    **subsets[0],
                    "l2_checks": [
                        {
                            "code": "same_frame_copy",
                            "status": "warn",
                            "evidence": {"overall_ratio": 1.0},
                        }
                    ],
                }
            ]
            first.auto_report_json = report
            session.flush()
            assert auto_review_pending_checks(session, arches[0].arch_id, ctx=ctx).ready_count == 1
        assert reports[0] == reports[1]
        executable = deps.nav_root / "工具/lerobot_validator/bin/lerobot_validator"
        for body in ("exit 7", "echo '{' > \"$3\"", None):
            if body is None:
                executable.unlink()
            else:
                executable.write_text(f"#!/bin/sh\n{body}\n")
            result = run(arches[1].arch_id)
            assert result.auto_verdict == "error" and result.subset_failed == 0
            assert "lerobot_validator" in str(result.auto_report_json)
        with session_scope(engine) as session:
            assert (
                auto_review_pending_checks(session, arches[1].arch_id, ctx=ctx).skipped_count == 1
            )
    finally:
        engine.dispose()


def test_sampled_and_offline_datasets_are_not_cleared(tmp_path: Path) -> None:
    """抽样全部成功也只算部分通过，整库离线时不启动工具，初审继续保留待审。"""
    online = {"ds_root_1"}
    engine, paths, clock, deps, roots = _setup_worker_env(tmp_path, online_roots=online)
    try:
        folder = roots["ds_root_1"] / "many"
        for i in range(33):
            _build_lerobot_v2(folder / f"subset-{i:02d}", num_episodes=1, frames_per_ep=2)
        _insert_indexed_ds(
            engine,
            dataset_id="many",
            name="many",
            data_signature="v1",
            sources=(("s", "ds_root_1", folder),),
        )
        ctx = WriteContext(actor=ADMIN, audit=AUDIT, now=T1, role="administrator")
        with session_scope(engine) as session:
            arch = create_architecture(
                session,
                CreateArchitectureInput(
                    slug="sample", name="sample", inherit_default_storage=False
                ),
                ctx=ctx,
            )
        for expected in ("partial_pass", "error"):
            job_id, _ = _run_model_job(
                engine,
                paths,
                clock,
                deps,
                type_name=DATASET_ARCH_CHECK_TYPE,
                parameters={"arch_id": arch.arch_id, "dataset_ids": ["many"]},
            )
            with session_scope(engine) as session:
                check = session.scalar(select(DatasetArchitectureCheckRow))
                assert check and check.auto_report_json and check.auto_verdict == expected
                result = auto_review_pending_checks(session, arch.arch_id, ctx=ctx)
                assert result.skipped_count == 1 and check.pipeline_decision == "pending_review"
                if online:
                    assert check.subset_passed == 12 and check.auto_report_json["sampled_subsets"]
                    assert check.auto_report_json["coverage"] == "sampled"
                    assert result.sampled_subset_dataset_ids == ("many",)
                else:
                    assert check.auto_report_json["coverage"] == "incomplete"
                    assert check.subset_skipped_offline == 1
                    job = session.get(JobRow, job_id)
                    assert job and job.log_path
                    assert "executable_sha256" not in (paths.root / job.log_path).read_text()
            online.clear()
    finally:
        engine.dispose()

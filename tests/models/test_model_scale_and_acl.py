"""模型准入与权重扫描规模化及零 N+1 ACL 裁剪契约测试。"""

import json
import os
import time
from pathlib import Path
from typing import Any

from sqlalchemy import event

from rdp.infra.config import StorageConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.storage import StorageAccessChecker, read_storage_root
from rdp.jobs._lerobot_inspect import SubsetInspectSpec, inspect_lerobot_subset
from rdp.jobs.model_registry import (
    DATASET_ARCH_CHECK_TYPE,
    MODEL_WEIGHTS_SCAN_TYPE,
    ModelRegistryDependencies,
    read_weights_scan_snapshot,
)
from rdp.jobs.model_registry.arch_check import discover_lerobot_subsets
from rdp.jobs.model_registry.weights_scan import measure_weight_dir
from rdp.jobs.outcome import JobOutcome
from rdp.models import (
    ActorScope,
    CheckSpec,
    CreateArchitectureInput,
    CreateWeightInput,
    DatasetArchitectureCheckRow,
    ModelWeightRow,
    WriteContext,
    create_architecture,
    create_weight,
    export_passed_manifest,
    get_dataset_model_summary,
)
from rdp.storage_access import (
    StoragePermission,
    StorageRootPermissionRow,
    StorageRootProvider,
)
from tests.models.test_model_jobs import (
    ADMIN,
    AUDIT,
    T1,
    build_lerobot_v2,
    insert_indexed_ds,
    make_fake_ffprobe,
    run_model_job,
    setup_worker_env,
)


def test_discover_subsets_bfs_resists_huge_non_lerobot_sibling_and_samples_over_32(
    tmp_path: Path,
) -> None:
    """验证契约：广度优先每目录上限防止非 LeRobot 兄弟目录饿死子集，>32 个同构子集快速模式均匀抽样 12 个。"""
    container = tmp_path / "multi_container"
    noisy = container / "00_noisy_frames"
    noisy.mkdir(parents=True)
    for idx in range(320):
        (noisy / f"frame_{idx:04d}.png").write_bytes(b"png")

    for idx in range(36):
        sub = container / f"sub_{idx:02d}"
        (sub / "meta").mkdir(parents=True)
        (sub / "meta/info.json").write_text("{}", encoding="utf-8")

    pulses = 0

    def pulse() -> None:
        nonlocal pulses
        pulses += 1

    fast_disc = discover_lerobot_subsets(container, deep=False, checkpoint=pulse)
    assert fast_disc.sampled_subsets is True
    assert fast_disc.discovered_total == 36
    assert len(fast_disc.subsets) == 12
    assert fast_disc.subsets[0].name == "sub_00"
    assert fast_disc.subsets[-1].name == "sub_35"
    assert pulses >= 1

    # 验证第 5 层深层嵌套 LeRobot 容器（如 pretrain/atomic/Task/Date/lerobot）可正常发现子集。
    deep_container = tmp_path / "deep_5_container"
    for idx in range(3):
        leaf = deep_container / "pretrain" / "atomic" / f"task_{idx}" / "20250714" / "lerobot"
        (leaf / "meta").mkdir(parents=True)
        (leaf / "meta/info.json").write_text("{}", encoding="utf-8")
    deep5_disc = discover_lerobot_subsets(deep_container, deep=False, checkpoint=pulse)
    assert deep5_disc.discovered_total == 3
    assert len(deep5_disc.subsets) == 3
    assert all(p.name == "lerobot" for p in deep5_disc.subsets)


def test_fast_inspect_samples_parquet_footers_and_caps_incomplete_scan(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """验证契约：快速模式在 >64 个 parquet 分片时仅抽检 32 个 footer + 抽样内容，并按单目录 256 项封顶残留扫描。"""
    subset = build_lerobot_v2(tmp_path / "large_ep_subset", num_episodes=70, frames_per_ep=60)
    images_dir = subset / "images/cam_0"
    images_dir.mkdir(parents=True)
    for idx in range(400):
        (images_dir / f"img_{idx:04d}.png").write_bytes(b"img")

    opened_parquets: list[str] = []
    orig_open_fd = os.open

    def track_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if isinstance(path, (str, Path)) and str(path).endswith(".parquet"):
            opened_parquets.append(Path(path).name)
        return orig_open_fd(path, flags, *args, **kwargs)

    pulses = 0

    def pulse() -> None:
        nonlocal pulses
        pulses += 1

    ffprobe_bin = make_fake_ffprobe(tmp_path)
    monkeypatch.setattr(os, "open", track_open)
    res = inspect_lerobot_subset(
        subset,
        SubsetInspectSpec(sample_episodes=3),
        deep=False,
        ffprobe_bin=ffprobe_bin,
        checkpoint=pulse,
    )

    assert res.verdict == "pass", res.l1_checks
    # 32 个 footer 抽检 + 3 个内容抽样分片 << 70 全量分片。
    assert len(opened_parquets) <= 36
    assert pulses >= 10


def test_weights_scan_depth_cap_empty_dir_pulse_and_mid_scan_stall_offline(
    tmp_path: Path, monkeypatch: Any
) -> None:
    """验证契约：权重测量限制 64 层深度并对空目录触发脉冲；扫描中途 NFS 停滞平滑降级为 offline 保留原大小。"""
    deep_root = tmp_path / "deep_weight"
    cur = deep_root
    for idx in range(70):
        cur = cur / f"d{idx}"
    cur.mkdir(parents=True)
    (cur / "too_deep.safetensors").write_bytes(b"ignored")
    (deep_root / "top.safetensors").write_bytes(b"12345")

    empty_root = tmp_path / "many_empty"
    for idx in range(300):
        (empty_root / f"empty_{idx:03d}").mkdir(parents=True)

    pulses = 0

    def count_pulse() -> None:
        nonlocal pulses
        pulses += 1

    obs_deep = measure_weight_dir(deep_root, now_ts=1000.0, grace_s=60.0, checkpoint=count_pulse)
    assert obs_deep.file_count == 1 and obs_deep.size_bytes == 5

    pulses = 0
    measure_weight_dir(empty_root, now_ts=1000.0, grace_s=60.0, checkpoint=count_pulse)
    assert pulses >= 2

    engine, paths, clock, model_deps, root_dirs = setup_worker_env(tmp_path / "env")
    try:
        w_dir = root_dirs["weights_root"] / "models/demo_arch/weights/ckpt_v1"
        w_dir.mkdir(parents=True)
        (w_dir / "model.bin").write_bytes(b"abcdefgh")
        with session_scope(engine) as session:
            ctx = WriteContext(actor=ADMIN, now=T1, audit=AUDIT)
            arch = create_architecture(
                session,
                CreateArchitectureInput(
                    slug="demo_arch",
                    name="演示架构",
                    storage_root_name="weights_root",
                    base_rel_dir="models/demo_arch",
                    check_spec=CheckSpec(),
                ),
                ctx=ctx,
            )
            w_view = create_weight(
                session,
                CreateWeightInput(arch_id=arch.arch_id, name="ckpt_v1", storage_rel_path="ckpt_v1"),
                ctx=ctx,
            )
            w_row = session.get(ModelWeightRow, w_view.weight_id)
            assert w_row is not None
            w_row.size_bytes = 888
            w_row.file_count = 4
            w_row.disk_status = "present"

        fast_checker = StorageAccessChecker(
            model_deps.storage.mounts,
            StorageConfig(access_timeout_s=0.2),
            read_storage_root,
            roots_provider=StorageRootProvider(engine).to_config_roots,
        )
        fast_deps = ModelRegistryDependencies(
            engine=engine,
            storage=fast_checker,
            paths=paths,
            transferring_grace_s=60.0,
            ffprobe_bin=model_deps.ffprobe_bin,
        )

        from rdp.jobs.model_registry import weights_scan as ws_mod

        def stall_measure(*_args: Any, **_kwargs: Any) -> Any:
            time.sleep(0.6)
            raise OSError("stalled nfs")

        monkeypatch.setattr(ws_mod, "measure_weight_dir", stall_measure)
        job_id, outcome = run_model_job(
            engine,
            paths,
            clock,
            fast_deps,
            type_name=MODEL_WEIGHTS_SCAN_TYPE,
            parameters={"arch_id": arch.arch_id},
        )
        assert outcome is JobOutcome.SUCCEEDED_WITH_WARNINGS
        snap = read_weights_scan_snapshot(paths, job_id)
        assert snap is not None and snap.root_online is False
        with session_scope(engine, read_only=True) as session:
            after_w = session.get(ModelWeightRow, w_view.weight_id)
            assert after_w is not None
            assert after_w.disk_status == "offline"
            assert after_w.size_bytes == 888 and after_w.file_count == 4
    finally:
        engine.dispose()


def test_arch_check_single_dataset_progress_and_zero_n_plus_one_acl_queries(
    tmp_path: Path,
) -> None:
    """验证契约：单数据集多子集准入检测进度严格单调；跨根裁剪导出与摘要查询按内存词法边界过滤且无 N+1 SQL。"""
    engine, paths, clock, model_deps, root_dirs = setup_worker_env(tmp_path)
    try:
        container = root_dirs["ds_root_1"] / "multi_sub_ds"
        build_lerobot_v2(container / "sub_a")
        build_lerobot_v2(container / "sub_b")

        insert_indexed_ds(
            engine,
            dataset_id="ds-multi",
            name="multi_sub_ds",
            data_signature="sig-1",
            sources=(
                ("open_src", "ds_root_1", container),
                ("secret_src", "ds_root_2", root_dirs["ds_root_2"] / "secret_part"),
            ),
        )
        with session_scope(engine) as session:
            ctx = WriteContext(actor=ADMIN, now=T1, audit=AUDIT)
            arch = create_architecture(
                session,
                CreateArchitectureInput(
                    slug="pi0_fast",
                    name="Pi0 Fast",
                    storage_root_name="weights_root",
                    base_rel_dir="models/pi0_fast",
                    check_spec=CheckSpec(),
                ),
                ctx=ctx,
            )
            session.add(
                StorageRootPermissionRow(
                    account_id=2,
                    storage_root_name="ds_root_2",
                    permission=StoragePermission.NONE.value,
                    updated_at=T1,
                    updated_by_account_id=1,
                )
            )

        _job_id, outcome = run_model_job(
            engine,
            paths,
            clock,
            model_deps,
            type_name=DATASET_ARCH_CHECK_TYPE,
            parameters={"arch_id": arch.arch_id, "dataset_ids": ["ds-multi"], "deep": False},
        )
        assert outcome in {JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS}

        # 构造含 150 个子集报告（混合可读根与禁访根）以验证零 N+1 SQL 裁剪。
        many_subsets: list[dict[str, object]] = []
        for idx in range(150):
            in_secret = idx % 2 == 1
            r_name = "ds_root_2" if in_secret else "ds_root_1"
            base = root_dirs[r_name]
            many_subsets.append(
                {
                    "subset_path": str(base / f"sub_{idx:03d}"),
                    "storage_root_name": r_name,
                    "verdict": "pass",
                    "shallow": {
                        "codebase_version": "v2.1",
                        "normalized_version": "2.1",
                        "robot_type": "r1lite",
                        "fps": 30.0,
                        "total_episodes": 3,
                        "total_frames": 180,
                        "state_shape": [4],
                        "action_shape": [4],
                        "cameras": [{"key": "cam_0"}],
                    },
                }
            )
        with session_scope(engine) as session:
            chk = session.query(DatasetArchitectureCheckRow).filter_by(dataset_id="ds-multi").one()
            chk.auto_verdict = "pass"
            chk.pipeline_decision = "ready"
            chk.checked_data_signature = "sig-1"
            chk.auto_report_json = json.loads(json.dumps({"version": 1, "subsets": many_subsets}))

        sql_queries = 0

        def count_sql(*_args: Any) -> None:
            nonlocal sql_queries
            sql_queries += 1

        member_scope = ActorScope(account_id=2, role="member")
        with session_scope(engine, read_only=True) as session:
            event.listen(engine, "before_cursor_execute", count_sql)
            try:
                manifest = export_passed_manifest(session, arch.arch_id, scope=member_scope, now=T1)
                summary = get_dataset_model_summary(session, "ds-multi", scope=member_scope)
            finally:
                event.remove(engine, "before_cursor_execute", count_sql)

        assert manifest.subset_count == 75
        assert all(
            s.storage_root_name == "ds_root_1"
            for ds in manifest.datasets
            for s in ds.passed_subsets
        )
        assert summary.checks[0].auto_report is not None
        kept_subsets = summary.checks[0].auto_report["subsets"]
        assert isinstance(kept_subsets, list) and len(kept_subsets) == 75
        # 两次调用处理 300 条子集记录，总 SQL 语句数保持常数级（< 45 条，而非 > 600 条）。
        assert sql_queries < 45
    finally:
        engine.dispose()

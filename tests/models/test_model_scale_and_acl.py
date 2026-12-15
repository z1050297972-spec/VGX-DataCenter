"""子集全量发现、真实工具与权重扫描规模测试。"""

import json
import time
from pathlib import Path
from typing import Any

from rdp.infra.config import StorageConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.storage import StorageAccessChecker, read_storage_root
from rdp.jobs.lerobot_validator import ValidatorRun
from rdp.jobs.model_registry import (
    MODEL_WEIGHTS_SCAN_TYPE,
    ModelRegistryDependencies,
    read_weights_scan_snapshot,
)
from rdp.jobs.model_registry.dataset_validation import discover_lerobot_subsets
from rdp.jobs.model_registry.weights_scan import measure_weight_dir
from rdp.jobs.outcome import JobOutcome
from rdp.models import (
    CheckSpec,
    CreateArchitectureInput,
    CreateWeightInput,
    ModelWeightRow,
    WriteContext,
    create_architecture,
    create_weight,
)
from rdp.storage_access import (
    StorageRootProvider,
)
from tests.jobs.validator_support import install_validator
from tests.models.test_model_jobs import (
    ADMIN,
    AUDIT,
    T1,
    build_lerobot_v2,
    run_model_job,
    setup_worker_env,
)


def test_discover_all_subsets_without_sampling(
    tmp_path: Path,
) -> None:
    """验证契约：深层和超过 32 个的子集均全部发现。"""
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

    assert len(list(discover_lerobot_subsets(container, pulse))) == 36
    assert pulses >= 1

    # 验证第 5 层深层嵌套 LeRobot 容器（如 pretrain/atomic/Task/Date/lerobot）可正常发现子集。
    deep_container = tmp_path / "deep_5_container"
    for idx in range(3):
        leaf = deep_container / "pretrain" / "atomic" / f"task_{idx}" / "20250714" / "lerobot"
        (leaf / "meta").mkdir(parents=True)
        (leaf / "meta/info.json").write_text("{}", encoding="utf-8")
    deep = list(discover_lerobot_subsets(deep_container, pulse))
    assert len(deep) == 3 and all(p.name == "lerobot" for p in deep)


def test_validator_checks_late_shard_and_residue(tmp_path: Path) -> None:
    """大目录的后段残留和非抽样分片也必须被检出。"""
    subset = build_lerobot_v2(tmp_path / "large", num_episodes=70, frames_per_ep=2)
    images = subset / "images"
    images.mkdir()
    for idx in range(400):
        (images / f"frame{idx}").write_bytes(b"x")
    (images / "last.tmp").write_bytes(b"x")
    (subset / "data/chunk-000/episode_000059.parquet").write_bytes(b"truncated")
    res = json.loads(
        ValidatorRun(install_validator(tmp_path / "nav")).inspect(subset, rate_tol=0.001)
    )
    assert res["verdict"] == "warn"
    assert "last.tmp" in res["l1_checks"][1]["detail"]
    assert "000059" in res["l1_checks"][2]["detail"]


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
            nav_root=model_deps.nav_root,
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


def test_discover_incomplete_layout_and_skip_staging(tmp_path: Path) -> None:
    """混合容器不能静默漏掉丢失 info 的同级子集，仍跳过隐藏的归档暂存目录。"""
    for name in ("normal", "missing", ".incoming-copy", ".rdp-staging"):
        (tmp_path / name / "meta").mkdir(parents=True)
        (tmp_path / name / "data").mkdir()
        if name != "missing":
            (tmp_path / name / "meta/info.json").write_text("{}")
    found = discover_lerobot_subsets(tmp_path, checkpoint=lambda: None)
    assert {p.name for p in found} == {"normal", "missing"}

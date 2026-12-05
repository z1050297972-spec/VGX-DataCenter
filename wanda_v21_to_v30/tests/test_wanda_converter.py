"""Unit & smoke tests for wanda_v21_to_v30."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pytest

TOOL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOL_DIR))

import convert_wanda_v21_to_v30 as conv  # noqa: E402


def test_running_feature_stats_matches_numpy():
    rng = np.random.default_rng(0)
    a = rng.normal(loc=2.5, scale=4.0, size=(123, 5)).astype(np.float64)
    b = rng.normal(loc=-1.0, scale=0.5, size=(77, 5)).astype(np.float64)
    c = rng.normal(loc=10.0, scale=2.0, size=(50, 5)).astype(np.float64)
    acc = conv.RunningFeatureStats(5)
    ep_a = acc.update(a)
    acc.update(b)
    acc.update(c)
    full = np.concatenate([a, b, c], axis=0)
    out = acc.finalize()

    np.testing.assert_allclose(ep_a["mean"], a.mean(axis=0), rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(ep_a["std"], a.std(axis=0, ddof=0), rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(out["min"], full.min(axis=0), rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(out["max"], full.max(axis=0), rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(out["mean"], full.mean(axis=0), rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(out["std"], full.std(axis=0, ddof=0), rtol=1e-12, atol=1e-12)
    assert out["count"] == [len(full)]


def test_tmpfs_guard_blocks_full_conversion():
    with pytest.raises(RuntimeError, match="tmpfs"):
        conv.check_work_dir_not_tmpfs(Path("/tmp/wanda_test"), max_episodes=None)
    # Allowed for small smoke tests
    conv.check_work_dir_not_tmpfs(Path("/tmp/wanda_test"), max_episodes=5)


def test_wanda_20d_names_and_robot_config_consistency():
    assert len(conv.WANDA_AGIBOT_G1_20D_NAMES) == 20
    assert conv.WANDA_AGIBOT_G1_20D_NAMES[0:2] == ["base_linear_vel_x", "base_angular_vel_z"]
    assert conv.WANDA_AGIBOT_G1_20D_NAMES[2:9] == [f"left_arm_joint_{i}" for i in range(1, 8)]
    assert conv.WANDA_AGIBOT_G1_20D_NAMES[9:16] == [f"right_arm_joint_{i}" for i in range(1, 8)]
    assert conv.WANDA_AGIBOT_G1_20D_NAMES[16:18] == ["left_gripper", "right_gripper"]
    assert conv.WANDA_AGIBOT_G1_20D_NAMES[18:20] == ["waist_pitch", "waist_lift"]

    cfg_path = TOOL_DIR / "lingbot_wanda_drop_trash.yaml"
    assert cfg_path.is_file()
    text = cfg_path.read_text(encoding="utf-8")
    assert "observation.images.camera_top" in text
    assert "observation.images.rgb.head" in text
    assert "subtract_state: false" in text


@pytest.mark.skipif(
    not Path("/mnt/nas_platform/hotel_table_cleanup_extra/LeCAR-Lab/Wanda/drop_trash/meta/info.json").is_file(),
    reason="Wanda drop_trash NAS source not mounted",
)
def test_discover_source_wanda_prefix():
    src = Path("/mnt/nas_platform/hotel_table_cleanup_extra/LeCAR-Lab/Wanda/drop_trash")
    info, unique_tasks, old_to_new, eps = conv.discover_source_dataset(src, max_episodes=3)
    assert info["codebase_version"] == "v2.1"
    assert len(unique_tasks) == 1
    assert old_to_new == {51: 0, 52: 0, 53: 0, 54: 0}
    assert [e.new_index for e in eps] == [0, 1, 2]
    assert [e.old_index for e in eps] == [510010, 510020, 510030]


def test_resolve_convert_paths_validation(tmp_path: Path):
    src = tmp_path / "drop_trash"
    src.mkdir()
    dst = tmp_path / "drop_trash_v30"

    # Normal mode
    r_src, r_dst, staging, backup = conv.resolve_convert_paths(
        src, dst, in_place=False, keep_backup=False, max_episodes=5
    )
    assert r_src == src.resolve()
    assert r_dst == dst.resolve()
    assert staging == dst.with_name(".drop_trash_v30.incoming")
    assert backup is None

    # Normal mode errors
    with pytest.raises(ValueError, match="dst_root is required"):
        conv.resolve_convert_paths(src, None, in_place=False, keep_backup=False, max_episodes=None)
    with pytest.raises(ValueError, match="--in-place"):
        conv.resolve_convert_paths(src, src, in_place=False, keep_backup=False, max_episodes=None)
    with pytest.raises(ValueError, match="--keep-backup"):
        conv.resolve_convert_paths(src, dst, in_place=False, keep_backup=True, max_episodes=None)

    # In-place mode
    r_src, r_dst, staging, backup = conv.resolve_convert_paths(
        src, None, in_place=True, keep_backup=False, max_episodes=None
    )
    assert r_src == r_dst == src.resolve()
    assert staging == src.with_name(".drop_trash.v30.incoming")
    assert backup == src.with_name(".drop_trash.v21.old")

    # Passing identical dst with --in-place is allowed
    assert conv.resolve_convert_paths(src, src, in_place=True, keep_backup=True, max_episodes=None)[1] == src.resolve()

    # In-place safety guards
    with pytest.raises(ValueError, match="--max-episodes"):
        conv.resolve_convert_paths(src, None, in_place=True, keep_backup=False, max_episodes=5)
    with pytest.raises(ValueError, match="omitted or equal"):
        conv.resolve_convert_paths(src, dst, in_place=True, keep_backup=False, max_episodes=None)


def _make_fake_dataset_dir(root: Path, version: str, total_episodes: int) -> None:
    (root / "meta").mkdir(parents=True, exist_ok=True)
    (root / "meta/info.json").write_text(
        json.dumps({"codebase_version": version, "total_episodes": total_episodes}),
        encoding="utf-8",
    )


def test_publish_in_place_swaps_and_cleans_backup(tmp_path: Path):
    src = tmp_path / "drop_trash"
    staging = tmp_path / ".drop_trash.v30.incoming"
    backup = tmp_path / ".drop_trash.v21.old"
    _make_fake_dataset_dir(src, "v2.1", 3)
    _make_fake_dataset_dir(staging, "v3.0", 3)

    conv.publish_in_place(src, staging, backup, expected_episodes=3, keep_backup=False)

    assert sorted(p.name for p in tmp_path.iterdir()) == ["drop_trash"]
    live = json.loads((src / "meta/info.json").read_text(encoding="utf-8"))
    assert live == {"codebase_version": "v3.0", "total_episodes": 3}


def test_publish_in_place_keep_backup(tmp_path: Path):
    src = tmp_path / "drop_trash"
    staging = tmp_path / ".drop_trash.v30.incoming"
    backup = tmp_path / ".drop_trash.v21.old"
    _make_fake_dataset_dir(src, "v2.1", 3)
    _make_fake_dataset_dir(staging, "v3.0", 3)

    conv.publish_in_place(src, staging, backup, expected_episodes=3, keep_backup=True)

    assert sorted(p.name for p in tmp_path.iterdir()) == [".drop_trash.v21.old", "drop_trash"]
    assert json.loads((src / "meta/info.json").read_text(encoding="utf-8"))["codebase_version"] == "v3.0"
    assert json.loads((backup / "meta/info.json").read_text(encoding="utf-8"))["codebase_version"] == "v2.1"


def test_publish_in_place_rolls_back_on_promotion_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    src = tmp_path / "drop_trash"
    staging = tmp_path / ".drop_trash.v30.incoming"
    backup = tmp_path / ".drop_trash.v21.old"
    _make_fake_dataset_dir(src, "v2.1", 3)
    _make_fake_dataset_dir(staging, "v3.0", 3)

    real_rename = conv.os.rename
    calls = {"n": 0}

    def flaky_rename(a, b):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("simulated rename failure")
        return real_rename(a, b)

    monkeypatch.setattr(conv.os, "rename", flaky_rename)

    with pytest.raises(OSError, match="simulated rename failure"):
        conv.publish_in_place(src, staging, backup, expected_episodes=3, keep_backup=False)

    # Source must be rolled back intact as v2.1, staging untouched, backup gone
    assert json.loads((src / "meta/info.json").read_text(encoding="utf-8"))["codebase_version"] == "v2.1"
    assert staging.is_dir()
    assert not backup.exists()

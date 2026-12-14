"""Unit tests for robocoin_v21_to_v30."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pyarrow as pa
import pytest
import yaml

TOOL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOL_DIR))

import convert_robocoin_v21_to_v30 as conv  # noqa: E402


def test_running_feature_stats_matches_numpy():
    rng = np.random.default_rng(7)
    a = rng.normal(loc=1.5, scale=3.0, size=(100, 4)).astype(np.float64)
    b = rng.normal(loc=-2.0, scale=0.8, size=(60, 4)).astype(np.float64)
    acc = conv.RunningFeatureStats(4)
    ep_a = acc.update(a)
    acc.update(b)
    full = np.concatenate([a, b], axis=0)
    out = acc.finalize()

    np.testing.assert_allclose(ep_a["mean"], a.mean(axis=0), rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(out["mean"], full.mean(axis=0), rtol=1e-12, atol=1e-12)
    np.testing.assert_allclose(out["std"], full.std(axis=0, ddof=0), rtol=1e-12, atol=1e-12)
    assert out["count"] == [len(full)]


def test_build_data_arrow_schema_preserves_mixed_dtypes():
    schema = conv.build_data_arrow_schema([
        ("observation.state", 28, "float32"),
        ("subtask_annotation", 5, "int32"),
        ("scene_annotation", 1, "int32"),
    ])
    assert schema.field("observation.state").type == pa.list_(pa.float32())
    assert schema.field("subtask_annotation").type == pa.list_(pa.int32())
    assert schema.field("scene_annotation").type == pa.int32()
    assert schema.field("timestamp").type == pa.float32()
    assert schema.field("task_index").type == pa.int64()


def test_tmpfs_guard_blocks_full_conversion():
    with pytest.raises(RuntimeError, match="tmpfs"):
        conv.check_work_dir_not_tmpfs(Path("/tmp/robocoin_test"), max_episodes=None)
    conv.check_work_dir_not_tmpfs(Path("/tmp/robocoin_test"), max_episodes=5)


def test_robot_configs_valid_structure():
    for fname, arm_slices in [
        ("lingbot_robocoin_cobot_magic_desktop_org.yaml", [(0, 6), (13, 19)]),
        ("lingbot_robocoin_rmc_aida_l_desktop_org.yaml", [(14, 21), (0, 7)]),
    ]:
        cfg = yaml.safe_load((TOOL_DIR / fname).read_text(encoding="utf-8"))
        arm_cfg = cfg["states"][0]["observation.state.arm.position"]["origin_keys"]
        got = [(x["observation.state"]["start"], x["observation.state"]["end"]) for x in arm_cfg]
        assert got == arm_slices
        act_arm = cfg["actions"][0]["action.arm.position"]
        assert act_arm["convert_from_state"] is True
        assert act_arm["subtract_state"] is True
        assert act_arm["relative_type"] == "linear"
        act_eff = cfg["actions"][1]["action.effector.position"]
        assert act_eff["convert_from_state"] is True
        assert act_eff["subtract_state"] is False


def test_publish_in_place_rolls_back_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    src = tmp_path / "ds"
    staging = tmp_path / ".ds.v30.incoming"
    backup = tmp_path / ".ds.v21.old"
    for d, ver in [(src, "v2.1"), (staging, "v3.0")]:
        (d / "meta").mkdir(parents=True)
        (d / "meta/info.json").write_text(json.dumps({"codebase_version": ver, "total_episodes": 2}))

    real_rename = conv.os.rename
    calls = {"n": 0}

    def flaky_rename(a, b):
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("boom")
        return real_rename(a, b)

    monkeypatch.setattr(conv.os, "rename", flaky_rename)
    with pytest.raises(OSError, match="boom"):
        conv.publish_in_place(src, staging, backup, expected_episodes=2, keep_backup=False)
    assert json.loads((src / "meta/info.json").read_text())["codebase_version"] == "v2.1"
    assert staging.is_dir()
    assert not backup.exists()

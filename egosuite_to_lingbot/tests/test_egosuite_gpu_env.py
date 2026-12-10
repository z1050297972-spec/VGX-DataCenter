"""Unit tests for EgoSuite repacker CUDA_VISIBLE_DEVICES inheritance."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

TOOL_DIR = Path(__file__).resolve().parent.parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

import repack_egosuite_lingbot as ego  # noqa: E402


def test_resolve_gpu_targets_inherits_process_env() -> None:
    env_single = {"PATH": "/usr/bin", "CUDA_VISIBLE_DEVICES": "1"}
    targets = ego.resolve_gpu_targets("auto", base_env=env_single)
    assert targets == [None]
    assert ego.make_gpu_env(targets[0], base_env=env_single)["CUDA_VISIBLE_DEVICES"] == "1"

    env_multi = {"PATH": "/usr/bin", "CUDA_VISIBLE_DEVICES": "0,1"}
    targets_multi = ego.resolve_gpu_targets("auto", base_env=env_multi)
    assert targets_multi == ["0", "1"]
    assert ego.make_gpu_env(targets_multi[0], base_env=env_multi)["CUDA_VISIBLE_DEVICES"] == "0"
    assert ego.make_gpu_env(targets_multi[1], base_env=env_multi)["CUDA_VISIBLE_DEVICES"] == "1"

    env_unset = {"PATH": "/usr/bin"}
    targets_unset = ego.resolve_gpu_targets("auto", base_env=env_unset)
    assert targets_unset == [None]
    assert "CUDA_VISIBLE_DEVICES" not in ego.make_gpu_env(targets_unset[0], base_env=env_unset)


def test_resolve_gpu_targets_explicit_and_cli_default() -> None:
    assert ego.resolve_gpu_targets("0,1") == ["0", "1"]
    args = ego.parse_args(["--out-root", "/tmp/out"])
    assert args.gpus == "auto"

    with pytest.raises(ValueError, match="Invalid --gpus"):
        ego.resolve_gpu_targets("bad")

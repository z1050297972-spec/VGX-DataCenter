"""Unit tests for HIW-500 cleaner CUDA_VISIBLE_DEVICES inheritance."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

TOOL_DIR = Path(__file__).resolve().parent.parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

import process_hiw500_inplace as hiw  # noqa: E402


def test_resolve_gpu_targets_inherits_process_env() -> None:
    # Single worker-assigned GPU -> [None] so subprocess inherits CUDA_VISIBLE_DEVICES="1"
    env_single = {"PATH": "/usr/bin", "CUDA_VISIBLE_DEVICES": "1"}
    targets = hiw.resolve_gpu_targets("auto", base_env=env_single)
    assert targets == [None]
    assert hiw.make_gpu_env(targets[0], base_env=env_single)["CUDA_VISIBLE_DEVICES"] == "1"

    # Multi-GPU worker allocation -> round-robin across assigned GPUs only
    env_multi = {"PATH": "/usr/bin", "CUDA_VISIBLE_DEVICES": "1,3"}
    targets_multi = hiw.resolve_gpu_targets("auto", base_env=env_multi)
    assert targets_multi == ["1", "3"]
    assert hiw.make_gpu_env(targets_multi[0], base_env=env_multi)["CUDA_VISIBLE_DEVICES"] == "1"
    assert hiw.make_gpu_env(targets_multi[1], base_env=env_multi)["CUDA_VISIBLE_DEVICES"] == "3"

    # Unset CUDA_VISIBLE_DEVICES -> remains unset
    env_unset = {"PATH": "/usr/bin"}
    targets_unset = hiw.resolve_gpu_targets(None, base_env=env_unset)
    assert targets_unset == [None]
    assert "CUDA_VISIBLE_DEVICES" not in hiw.make_gpu_env(targets_unset[0], base_env=env_unset)


def test_resolve_gpu_targets_explicit_and_cli_default() -> None:
    assert hiw.resolve_gpu_targets("0,1") == ["0", "1"]
    assert hiw.resolve_gpu_targets("1") == ["1"]
    assert hiw.build_parser().parse_args([]).gpus == "auto"

    with pytest.raises(ValueError, match="Invalid --gpus"):
        hiw.resolve_gpu_targets("gpu0")

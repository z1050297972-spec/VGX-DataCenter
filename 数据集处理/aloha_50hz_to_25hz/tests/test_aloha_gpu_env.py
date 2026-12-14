"""Unit tests for ALOHA 25Hz CUDA_VISIBLE_DEVICES inheritance & manifest hygiene."""

from __future__ import annotations

from pathlib import Path
import sys

import pytest

TOOL_DIR = Path(__file__).resolve().parent.parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

import convert_aloha_25hz as aloha  # noqa: E402


def test_make_nvenc_env_inherits_cuda_visible_devices_when_auto_or_none() -> None:
    base = {"PATH": "/usr/bin", "CUDA_VISIBLE_DEVICES": "1"}
    assert aloha.make_nvenc_env(None, base_env=base)["CUDA_VISIBLE_DEVICES"] == "1"
    assert aloha.make_nvenc_env("auto", base_env=base)["CUDA_VISIBLE_DEVICES"] == "1"
    assert aloha.make_nvenc_env("AUTO", base_env=base)["CUDA_VISIBLE_DEVICES"] == "1"

    base_unset = {"PATH": "/usr/bin"}
    assert "CUDA_VISIBLE_DEVICES" not in aloha.make_nvenc_env(None, base_env=base_unset)
    assert "CUDA_VISIBLE_DEVICES" not in aloha.make_nvenc_env("auto", base_env=base_unset)


def test_make_nvenc_env_respects_explicit_gpu_and_rejects_invalid() -> None:
    base = {"PATH": "/usr/bin", "CUDA_VISIBLE_DEVICES": "1"}
    assert aloha.make_nvenc_env("0", base_env=base)["CUDA_VISIBLE_DEVICES"] == "0"
    assert aloha.make_nvenc_env(0, base_env=base)["CUDA_VISIBLE_DEVICES"] == "0"
    assert aloha.make_nvenc_env("2", base_env=base)["CUDA_VISIBLE_DEVICES"] == "2"

    with pytest.raises(ValueError, match="Invalid --gpu"):
        aloha.normalize_gpu_spec("-1")
    with pytest.raises(ValueError, match="Invalid --gpu"):
        aloha.normalize_gpu_spec("bad")


def test_cli_default_gpu_is_auto() -> None:
    args = aloha.build_parser().parse_args([])
    assert args.gpu == "auto"
    assert aloha.normalize_gpu_spec(args.gpu) is None

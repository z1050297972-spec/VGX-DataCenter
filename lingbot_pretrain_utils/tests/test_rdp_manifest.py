"""Unit tests for rdp_manifest.py (LingBot .txt & RDP 8601 PassedManifestExport JSON bridge)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

TOOL_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TOOL_DIR))

from rdp_manifest import load_dataset_paths  # noqa: E402


def test_load_txt_manifest_filters_and_deduplicates(tmp_path: Path) -> None:
    txt = tmp_path / "pretrain.txt"
    txt.write_text(
        "# comment\n"
        "aloha_25hz /mnt/dataset1/aloha_25hz/a\n"
        "droid_franka_15hz /mnt/dataset1/droid_100_clean\n"
        "aloha_25hz /mnt/dataset1/aloha_25hz/a\n"
        "aloha_25hz /mnt/dataset1/aloha_25hz/b\n",
        encoding="utf-8",
    )
    paths = load_dataset_paths(txt, robot_name="aloha_25hz")
    assert paths == ["/mnt/dataset1/aloha_25hz/a", "/mnt/dataset1/aloha_25hz/b"]


def test_load_rdp_json_manifest_verdict_and_dataset_filter(tmp_path: Path) -> None:
    export = {
        "arch_id": 1,
        "arch_slug": "lingbot_vla_v2",
        "arch_name": "LingBot-VLA v2",
        "spec_version": 1,
        "exported_at": "2026-12-05T07:00:00Z",
        "dataset_count": 2,
        "subset_count": 3,
        "datasets": [
            {
                "dataset_id": "ds_001",
                "dataset_name": "Dataset One",
                "data_signature": "sig1",
                "freshness": "fresh",
                "auto_verdict": "partial_pass",
                "pipeline_decision": "ready",
                "passed_subsets": [
                    {"subset_path": "/mnt/nas/ds1/sub_a", "verdict": "pass", "robot_type": "r1_lite"},
                    {"subset_path": "/mnt/nas/ds1/sub_b", "verdict": "warn", "robot_type": "r1_lite"},
                ],
            },
            {
                "dataset_id": "ds_002",
                "dataset_name": "Dataset Two",
                "data_signature": "sig2",
                "freshness": "fresh",
                "auto_verdict": "pass",
                "pipeline_decision": "ready",
                "passed_subsets": [
                    {"subset_path": "/mnt/nas/ds2/sub_c", "verdict": "pass", "robot_type": "g1"},
                    {"subset_path": "/mnt/nas/ds1/sub_a", "verdict": "pass", "robot_type": "r1_lite"},
                ],
            },
        ],
    }
    jf = tmp_path / "passed_manifest.json"
    jf.write_text(json.dumps(export), encoding="utf-8")

    assert load_dataset_paths(jf, robot_name="ignored") == [
        "/mnt/nas/ds1/sub_a",
        "/mnt/nas/ds1/sub_b",
        "/mnt/nas/ds2/sub_c",
    ]
    assert load_dataset_paths(jf, robot_name="ignored", include_warn=False) == [
        "/mnt/nas/ds1/sub_a",
        "/mnt/nas/ds2/sub_c",
    ]
    assert load_dataset_paths(jf, robot_name="ignored", dataset_ids={"ds_001"}, include_warn=False) == [
        "/mnt/nas/ds1/sub_a",
    ]
    assert load_dataset_paths(jf, robot_name="ignored", robot_types={"g1"}) == [
        "/mnt/nas/ds2/sub_c",
    ]


def test_export_txt_cli_roundtrip(tmp_path: Path) -> None:
    jf = tmp_path / "export.json"
    jf.write_text(
        json.dumps(
            {
                "datasets": [
                    {
                        "dataset_id": "ds_x",
                        "passed_subsets": [
                            {"subset_path": "/mnt/data/sub1", "verdict": "pass"},
                            {"subset_path": "/mnt/data/sub2", "verdict": "warn"},
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    out_txt = tmp_path / "out.txt"
    subprocess.run(
        [
            str(TOOL_DIR / "bin/lingbot_pretrain_utils"),
            "export-txt",
            "--input",
            str(jf),
            "--robot-name",
            "rw_rl_r1lite_30hz",
            "--output",
            str(out_txt),
            "--pass-only",
        ],
        check=True,
    )
    assert out_txt.read_text(encoding="utf-8") == "rw_rl_r1lite_30hz /mnt/data/sub1\n"


def test_rejects_whitespace_subset_path(tmp_path: Path) -> None:
    jf = tmp_path / "bad.json"
    jf.write_text(
        json.dumps({"datasets": [{"dataset_id": "bad", "passed_subsets": [{"subset_path": "/mnt/bad path", "verdict": "pass"}]}]}),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Invalid subset_path"):
        load_dataset_paths(jf, robot_name="any")

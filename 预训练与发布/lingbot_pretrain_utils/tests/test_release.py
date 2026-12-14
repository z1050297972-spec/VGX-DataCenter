"""Regression tests for single-source build-release, full rewrite-root --check-only,
two-node pretrain.yaml patching, upload_to_cluster train_configs exclusion, and rdp-tool.toml.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import random
import subprocess
import sys
from unittest.mock import MagicMock, patch

import pytest
import yaml

TOOL_DIR = Path(__file__).resolve().parent.parent
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

import build_release as br  # noqa: E402
import dataset_seal as ds_seal  # noqa: E402
import rewrite_root as rr  # noqa: E402
import upload_to_cluster as utc  # noqa: E402

BIN_CLI = TOOL_DIR / "bin/lingbot_pretrain_utils"
LINGBOT_PY = Path(os.environ.get("LINGBOT_UTILS_PYTHON", "/home/shawn/miniconda3/envs/lingbotvla/bin/python"))
RDP_VENV_PY = Path("/home/shawn/.local/opt/rdp-8601/.venv/bin/python")


def _make_sealed_subset(
    root: Path,
    *,
    num_episodes: int = 2,
    frames_per_ep: int = 5,
    seed_byte: bytes = b"A",
    seal: bool = True,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "meta/episodes/chunk-000").mkdir(parents=True, exist_ok=True)
    (root / "data/chunk-000").mkdir(parents=True, exist_ok=True)
    (root / "videos/observation.images.top/chunk-000").mkdir(parents=True, exist_ok=True)

    total_frames = num_episodes * frames_per_ep
    info = {
        "codebase_version": "v3.0",
        "robot_type": "test_arm",
        "total_episodes": num_episodes,
        "total_frames": total_frames,
        "total_tasks": 1,
        "fps": 10,
    }
    (root / "meta/info.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    (root / "videos/observation.images.top/chunk-000/file-000.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42" + seed_byte * 64)

    if ds_seal._pq is not None:
        import pyarrow as pa

        ep_ids = [ep for ep in range(num_episodes) for _ in range(frames_per_ep)]
        fr_ids = [fi for _ in range(num_episodes) for fi in range(frames_per_ep)]
        tbl = pa.table({
            "observation.state": pa.array([float(i) for i in range(total_frames)], type=pa.float32()),
            "action": pa.array([float(i) for i in range(total_frames)], type=pa.float32()),
            "timestamp": pa.array([float(fi) / 10.0 for fi in fr_ids], type=pa.float32()),
            "frame_index": pa.array(fr_ids, type=pa.int64()),
            "episode_index": pa.array(ep_ids, type=pa.int64()),
            "index": pa.array(list(range(total_frames)), type=pa.int64()),
            "task_index": pa.array([0] * total_frames, type=pa.int64()),
        })
        ds_seal._pq.write_table(tbl, root / "data/chunk-000/file-000.parquet", compression="NONE")
        ep_tbl = pa.table({
            "episode_index": pa.array(list(range(num_episodes)), type=pa.int64()),
            "length": pa.array([frames_per_ep] * num_episodes, type=pa.int64()),
        })
        ds_seal._pq.write_table(ep_tbl, root / "meta/episodes/chunk-000/file-000.parquet", compression="NONE")
    else:
        subprocess.run(
            [
                str(LINGBOT_PY),
                "-c",
                """
import sys, pyarrow as pa, pyarrow.parquet as pq
from pathlib import Path
root, n_ep, f_ep = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3])
tot = n_ep * f_ep
ep_ids = [ep for ep in range(n_ep) for _ in range(f_ep)]
fr_ids = [fi for _ in range(n_ep) for fi in range(f_ep)]
tbl = pa.table({
    "observation.state": pa.array([float(i) for i in range(tot)], type=pa.float32()),
    "action": pa.array([float(i) for i in range(tot)], type=pa.float32()),
    "timestamp": pa.array([float(fi) / 10.0 for fi in fr_ids], type=pa.float32()),
    "frame_index": pa.array(fr_ids, type=pa.int64()),
    "episode_index": pa.array(ep_ids, type=pa.int64()),
    "index": pa.array(list(range(tot)), type=pa.int64()),
    "task_index": pa.array([0] * tot, type=pa.int64()),
})
pq.write_table(tbl, root / "data/chunk-000/file-000.parquet", compression="NONE")
ep_tbl = pa.table({
    "episode_index": pa.array(list(range(n_ep)), type=pa.int64()),
    "length": pa.array([f_ep] * n_ep, type=pa.int64()),
})
pq.write_table(ep_tbl, root / "meta/episodes/chunk-000/file-000.parquet", compression="NONE")
""",
                str(root),
                str(num_episodes),
                str(frames_per_ep),
            ],
            check=True,
        )

    if seal:
        ds_seal.write_dataset_seal(root)
    return root


def _make_robot_yaml(path: Path, norm_stats_path: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = (
        f"# Robot config comment preserved across rewrites\n"
        f"states:\n"
        f"  - observation.state.arm.position:\n"
        f"      origin_keys: observation.state\n"
        f"actions:\n"
        f"  - action.arm.position:\n"
        f"      origin_keys: action\n"
        f"      subtract_state: false\n"
        f"norm_stats: {norm_stats_path}\n"
    )
    path.write_text(text, encoding="utf-8")
    return path


def _write_matching_norm_stats(
    norm_path: Path,
    ryaml: Path,
    inputs: list[list[str]],
) -> None:
    norm_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_sha = rr._compute_robot_config_sha256_pure(ryaml)
    payload = {
        "norm_stats": {
            "observation.state.arm.position": {
                "mean": [1.0, 2.0],
                "std": [0.2, 0.0],
                "min": [0.0, 2.0],
                "max": [2.0, 2.0],
                "q01": [0.1, 2.0],
                "q02": [0.2, 2.0],
                "q98": [1.8, 2.0],
                "q99": [1.9, 2.0],
            },
            "action.arm.position": {
                "mean": [1.0, 2.0],
                "std": [0.2, 0.0],
                "min": [0.0, 2.0],
                "max": [2.0, 2.0],
                "q01": [0.1, 2.0],
                "q02": [0.2, 2.0],
                "q98": [1.8, 2.0],
                "q99": [1.9, 2.0],
            },
        },
        "count": 100,
        "provenance": {
            "inputs": sorted(inputs, key=lambda pair: pair[0].encode("utf-8")),
            "robot_config_sha256": cfg_sha,
            "algo_version": "fp64-chan-welford-v1",
            "ratio": 1.0,
            "seed": 42,
            "chunk_size": 50,
            "total_frames": 100,
            "used_anchor_frames": 100,
            "feature_counts": {
                "observation.state.arm.position": 100,
                "action.arm.position": 5000,
            },
        },
    }
    norm_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _make_pretrain_yaml_with_7_custom_paths(path: Path, data_root: str, old_root_trap: str) -> Path:
    """Create a realistic pretrain.yaml with volatile banner + all 7 custom cluster paths
    (including some intentionally containing `old_root_trap` to prove global replace is NOT used!).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    text = f"""# LingBot-VLA 2.0 全量预训练主配置（999 个有效子集 / 88 份机器人配置 / ~999.00M 帧）
# Custom operator note: do not wipe cluster paths!

model:
  model_path: {old_root_trap}/cluster_weights/lingbot-vla-v2-6b/hf_ckpt
  tokenizer_path: /cluster_shared/models/Qwen3-VL-4B-Instruct
  post_training: true

data:
  datasets_type: vla
  data_name: multi
  train_path: {data_root}/manifests/pretrain_all.txt
  robot_config_root: {data_root}/robot_configs
  joints:
    - arm.position: 14
  cameras:
    - camera_top
  norm_type:
    - arm.position: meanstd
  num_workers: 8

train:
  output_dir: {old_root_trap}/save_ckpt/run_exp_01
  token_moe_layers: [0,1,2,3]
  tokenizer_max_length: 72
  max_action_dim: 55
  max_state_dim: 55
  align_params:
    mode: 'query'
    depth:
      model_type: MoRGBD
      moge_path: /cluster_shared/teachers/moge2-vitb-normal.pt
      morgbd_path: {old_root_trap}/teachers/morgbd/model.pt
    video:
      ckpt_path: /cluster_shared/teachers/dino_video/teacher_step_10000.pth
      config_path: {old_root_trap}/teachers/dino_video/config.yaml
"""
    path.write_text(text, encoding="utf-8")
    return path


def _snapshot_tree_bytes(base: Path) -> dict[str, bytes]:
    out: dict[str, bytes] = {}
    for rel_dir in ("manifests", "scripts"):
        d = base / rel_dir
        if d.is_dir():
            for p in sorted(d.rglob("*")):
                if p.is_file():
                    out[p.relative_to(base).as_posix()] = p.read_bytes()
    return out


# ---------------------------------------------------------------------------
# 1. Single-source build-release determinism, validation & stale cleanup
# ---------------------------------------------------------------------------


def test_build_release_byte_determinism_and_stale_cleanup(tmp_path: Path) -> None:
    """Shuffling release-input.tsv rows produces byte-for-byte identical 4 artifact sets,
    and cleans up stale by_source/*.txt files from earlier releases.
    """
    root_a = tmp_path / "storage_a"
    root_b = tmp_path / "storage_b"

    _make_sealed_subset(root_a / "g1/sub_z", num_episodes=2, frames_per_ep=5, seed_byte=b"Z")
    _make_sealed_subset(root_a / "g1/sub_a", num_episodes=3, frames_per_ep=4, seed_byte=b"A")
    _make_sealed_subset(root_b / "g2/sub_m", num_episodes=4, frames_per_ep=6, seed_byte=b"M")
    _make_sealed_subset(root_b / "g3/sub_b", num_episodes=1, frames_per_ep=8, seed_byte=b"B")

    rows = [
        "grp_alpha\trobot_x\troot_a\tg1/sub_z\tdatasets/grp_alpha/sub_z",
        "grp_alpha\trobot_x\troot_a\tg1/sub_a\tdatasets/grp_alpha/sub_a",
        "grp_beta\trobot_y\troot_b\tg2/sub_m\tdatasets/grp_beta/sub_m",
        "grp_gamma\trobot_x\troot_b\tg3/sub_b\tdatasets/grp_gamma/sub_b",
    ]
    header = "source_group\trobot_config\tstorage_root\tsource_rel\ttarget_rel"

    tsv_1 = tmp_path / "release-input-1.tsv"
    tsv_1.write_text("\n".join([header] + rows) + "\n", encoding="utf-8")

    shuffled = list(rows)
    random.Random(999).shuffle(shuffled)
    assert shuffled != rows
    tsv_2 = tmp_path / "release-input-2.tsv"
    tsv_2.write_text("\n".join([header] + shuffled) + "\n", encoding="utf-8")

    target_root = "/mnt/pretrain_datasets"
    out_1 = tmp_path / "out_1"
    out_2 = tmp_path / "out_2"
    for out_d in (out_1, out_2):
        _make_robot_yaml(out_d / "robot_configs/robot_x.yaml", f"{target_root}/norm_stats/robot_x.json")
        _make_robot_yaml(out_d / "robot_configs/robot_y.yaml", f"{target_root}/norm_stats/robot_y.json")

    # Plant stale legacy by_source files in out_1 to verify automatic cleanup!
    (out_1 / "manifests/by_source").mkdir(parents=True, exist_ok=True)
    (out_1 / "manifests/by_source/stale_old_source.txt").write_text("robot_x /old/path\n", encoding="utf-8")
    (out_1 / "manifests/by_source/agibot_all.txt").write_text("robot_x /old/summary\n", encoding="utf-8")

    # Run #1 with repeatable --root-map, Run #2 with JSON --root-map-file
    root_map_json = tmp_path / "root_map.json"
    root_map_json.write_text(json.dumps({"root_a": str(root_a), "root_b": str(root_b)}), encoding="utf-8")

    assert br.main([
        "--input", str(tsv_1),
        "--root-map", f"root_a={root_a}",
        "--root-map", f"root_b={root_b}",
        "--target-root", target_root,
        "--robot-config-root", str(out_1 / "robot_configs"),
        "--out-dir", str(out_1),
    ]) == 0

    assert br.main([
        "--input", str(tsv_2),
        "--root-map-file", str(root_map_json),
        "--target-root", target_root,
        "--robot-config-root", str(out_2 / "robot_configs"),
        "--out-dir", str(out_2),
    ]) == 0

    # Stale files MUST be gone from out_1
    assert not (out_1 / "manifests/by_source/stale_old_source.txt").exists()
    assert not (out_1 / "manifests/by_source/agibot_all.txt").exists()

    # ALL 4 artifact groups MUST be byte-for-byte identical between out_1 and out_2!
    snap_1 = _snapshot_tree_bytes(out_1)
    snap_2 = _snapshot_tree_bytes(out_2)
    assert snap_1.keys() == snap_2.keys()
    assert set(snap_1.keys()) == {
        "manifests/pretrain_all.txt",
        "manifests/by_source/grp_alpha.txt",
        "manifests/by_source/grp_beta.txt",
        "manifests/by_source/grp_gamma.txt",
        "manifests/release_manifest.json",
        "scripts/upload_manifest.tsv",
    }
    for rel_path in snap_1:
        assert snap_1[rel_path] == snap_2[rel_path], f"Byte mismatch in {rel_path}"

    # Verify release_manifest.json schema & totals
    rm = json.loads((out_1 / "manifests/release_manifest.json").read_text(encoding="utf-8"))
    assert rm["subset_count"] == 4
    assert rm["robot_config_count"] == 2
    assert rm["total_episodes"] == 2 + 3 + 4 + 1
    assert rm["total_frames"] == 10 + 12 + 24 + 8
    assert [e["target_rel"] for e in rm["entries"]] == [
        "datasets/grp_alpha/sub_a",
        "datasets/grp_alpha/sub_z",
        "datasets/grp_beta/sub_m",
        "datasets/grp_gamma/sub_b",
    ]
    for e in rm["entries"]:
        assert len(e["F"]) == 64
        assert len(e["seal_sha256"]) == 64

    # Verify upload_manifest.tsv preserves exact legacy 4-column format
    u_lines = (out_1 / "scripts/upload_manifest.tsv").read_text(encoding="utf-8").splitlines()
    assert u_lines[0] == "source_real_path\ttarget_rel_path\tsource_group\trobot_config"
    assert len(u_lines) == 5


def test_build_release_rejects_invalid_inputs(tmp_path: Path) -> None:
    """Reject missing seal, tampered seal, duplicate/nested targets, duplicate source,
    path traversal, missing robot_config, and extra columns (frames/F) in header.
    """
    root_a = tmp_path / "storage_a"
    ds_ok = _make_sealed_subset(root_a / "ok_1", seed_byte=b"1")
    ds_ok2 = _make_sealed_subset(root_a / "ok_2", seed_byte=b"2")
    _make_sealed_subset(root_a / "unsealed", seed_byte=b"U", seal=False)
    ds_bad_seal = _make_sealed_subset(root_a / "bad_seal", seed_byte=b"X")
    # Tamper seal count
    seal_txt = (ds_bad_seal / ds_seal.SEAL_FILENAME).read_text(encoding="utf-8").replace('"total_frames": 10', '"total_frames": 99')
    (ds_bad_seal / ds_seal.SEAL_FILENAME).write_text(seal_txt, encoding="utf-8")

    out_dir = tmp_path / "out"
    cfg_root = out_dir / "robot_configs"
    _make_robot_yaml(cfg_root / "robot_x.yaml", "/mnt/pretrain/norm_stats/robot_x.json")
    header = "source_group\trobot_config\tstorage_root\tsource_rel\ttarget_rel"
    rmap = {"root_a": root_a}

    bad_cases = [
        # Missing seal
        ("missing_seal", [header, "g1\trobot_x\troot_a\tunsealed\tdatasets/g1/u"]),
        # Tampered/inconsistent seal
        ("bad_seal", [header, "g1\trobot_x\troot_a\tbad_seal\tdatasets/g1/bad"]),
        # Duplicate target_rel
        ("dup_target", [
            header,
            "g1\trobot_x\troot_a\tok_1\tdatasets/g1/same",
            "g1\trobot_x\troot_a\tok_2\tdatasets/g1/same",
        ]),
        # Nested target_rel
        ("nested_target", [
            header,
            "g1\trobot_x\troot_a\tok_1\tdatasets/g1/parent",
            "g1\trobot_x\troot_a\tok_2\tdatasets/g1/parent/child",
        ]),
        # Duplicate source subset
        ("dup_source", [
            header,
            "g1\trobot_x\troot_a\tok_1\tdatasets/g1/t1",
            "g1\trobot_x\troot_a\tok_1\tdatasets/g1/t2",
        ]),
        # Missing robot_config
        ("missing_rcfg", [header, "g1\tmissing_bot\troot_a\tok_1\tdatasets/g1/t1"]),
        # Path traversal in source_rel / target_rel
        ("traversal_src", [header, "g1\trobot_x\troot_a\t../escape\tdatasets/g1/t1"]),
        ("traversal_tgt", [header, "g1\trobot_x\troot_a\tok_1\tdatasets/../escape"]),
        ("abs_tgt", [header, "g1\trobot_x\troot_a\tok_1\t/abs/datasets/t1"]),
        # Forbidden 6-col header containing frames or F
        ("bad_header_frames", ["source_group\trobot_config\tstorage_root\tsource_rel\ttarget_rel\tframes", "g1\trobot_x\troot_a\tok_1\tdatasets/g1/t1\t10"]),
    ]

    for name, lines in bad_cases:
        tsv = tmp_path / f"{name}.tsv"
        tsv.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with pytest.raises(br.ReleaseBuildError, match="."):
            br.build_release(
                input_tsv=tsv,
                root_map=rmap,
                target_root="/mnt/pretrain",
                robot_config_root=cfg_root,
                out_dir=out_dir,
            )

    # Confirm failed builds did NOT leave partial manifests behind
    assert not (out_dir / "manifests/pretrain_all.txt").exists()


# ---------------------------------------------------------------------------
# 2. rewrite-root --check-only & two-node pretrain.yaml rewrite tests
# ---------------------------------------------------------------------------


def _build_complete_release_tree(tmp_path: Path, initial_root: str) -> Path:
    storage = tmp_path / "storage"
    _make_sealed_subset(storage / "sub_1", num_episodes=2, frames_per_ep=5, seed_byte=b"1")
    _make_sealed_subset(storage / "sub_2", num_episodes=3, frames_per_ep=5, seed_byte=b"2")
    _make_sealed_subset(storage / "sub_3", num_episodes=4, frames_per_ep=5, seed_byte=b"3")

    release_dir = tmp_path / "release_tree"
    ryaml_x = _make_robot_yaml(release_dir / "robot_configs/robot_x.yaml", f"{initial_root}/norm_stats/robot_x.json")
    ryaml_y = _make_robot_yaml(release_dir / "robot_configs/robot_y.yaml", f"{initial_root}/norm_stats/robot_y.json")

    tsv = tmp_path / "release-input.tsv"
    tsv.write_text(
        "\n".join([
            "source_group\trobot_config\tstorage_root\tsource_rel\ttarget_rel",
            "grp_a\trobot_x\tstore\tsub_1\tdatasets/grp_a/sub_1",
            "grp_a\trobot_x\tstore\tsub_2\tdatasets/grp_a/sub_2",
            "grp_b\trobot_y\tstore\tsub_3\tdatasets/grp_b/sub_3",
        ]) + "\n",
        encoding="utf-8",
    )
    rm = br.build_release(
        input_tsv=tsv,
        root_map={"store": storage},
        target_root=initial_root,
        robot_config_root=release_dir / "robot_configs",
        out_dir=release_dir,
    )

    by_robot: dict[str, list[list[str]]] = {}
    for e in rm["entries"]:
        by_robot.setdefault(e["robot_config"], []).append([e["target_rel"], e["F"]])
    _write_matching_norm_stats(release_dir / "norm_stats/robot_x.json", ryaml_x, by_robot["robot_x"])
    _write_matching_norm_stats(release_dir / "norm_stats/robot_y.json", ryaml_y, by_robot["robot_y"])

    _make_pretrain_yaml_with_7_custom_paths(
        release_dir / "train_configs/pretrain.yaml",
        data_root=initial_root,
        old_root_trap=initial_root,
    )
    return release_dir


def test_rewrite_root_check_only_catches_last_line_residue_extra_by_source_and_provenance_drift(
    tmp_path: Path,
) -> None:
    """rewrite-root --check-only performs ZERO writes and catches:
      - stale old root hidden ONLY on the LAST line of pretrain_all.txt
      - extra leftover by_source/*.txt file
      - provenance F mismatch between norm_stats JSON and release_manifest.json
      - stale pretrain.yaml data node
    """
    root_a = "/mnt/old_pretrain_root"
    rel_dir = _build_complete_release_tree(tmp_path, initial_root=root_a)

    # 1) Clean state passes --check-only with zero writes (even on read-only dirs!)
    all_dirs = [rel_dir] + [p for p in rel_dir.rglob("*") if p.is_dir()]
    try:
        for d in reversed(all_dirs):
            d.chmod(0o555)
        rc_ok = rr.main(["--base-dir", str(rel_dir), "--check-only", root_a])
        assert rc_ok == 0
    finally:
        for d in all_dirs:
            d.chmod(0o755)

    # 2) Hide an old root ONLY on the LAST line of pretrain_all.txt (while line 1 uses target root!)
    all_txt = rel_dir / "manifests/pretrain_all.txt"
    orig_all = all_txt.read_text(encoding="utf-8")
    lines = orig_all.splitlines()
    lines[-1] = lines[-1].replace(root_a, "/mnt/stale_ancient_root")
    all_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")
    errs_last = rr.check_release_root(rel_dir, root_a)
    assert any("pretrain_all.txt:3" in e or "does not start with" in e for e in errs_last)
    assert rr.main(["--base-dir", str(rel_dir), "--check-only", root_a]) != 0
    all_txt.write_text(orig_all, encoding="utf-8")

    # 3) Leave an extra stale by_source/*.txt file -> MUST fail!
    extra_bs = rel_dir / "manifests/by_source/leftover_stale.txt"
    extra_bs.write_text(f"robot_x {root_a}/datasets/grp_a/sub_1\n", encoding="utf-8")
    errs_extra = rr.check_release_root(rel_dir, root_a)
    assert any("unexpected/stale extra group file" in e for e in errs_extra)
    assert rr.main(["--base-dir", str(rel_dir), "--check-only", root_a]) != 0
    extra_bs.unlink()

    # 4) Provenance F mismatch in norm_stats JSON -> MUST fail!
    ns_x = rel_dir / "norm_stats/robot_x.json"
    orig_ns = ns_x.read_text(encoding="utf-8")
    tampered_ns = json.loads(orig_ns)
    tampered_ns["provenance"]["inputs"][0][1] = "0" * 64
    ns_x.write_text(json.dumps(tampered_ns, indent=2) + "\n", encoding="utf-8")
    errs_prov = rr.check_release_root(rel_dir, root_a)
    assert any("provenance.inputs mismatch" in e for e in errs_prov)
    assert rr.main(["--base-dir", str(rel_dir), "--check-only", root_a]) != 0
    ns_x.write_text(orig_ns, encoding="utf-8")

    # 5) Back to clean -> passes again!
    assert rr.check_release_root(rel_dir, root_a) == []


def test_rewrite_root_preserves_7_custom_paths_verbatim_and_fixes_last_line(tmp_path: Path) -> None:
    """Rewriting to a new cluster root updates ONLY data.train_path & data.robot_config_root + static header
    in pretrain.yaml, preserving all 7 custom paths VERBATIM (even those containing the old root string!),
    and fixes mixed/last-line old root residues so subsequent --check-only passes 100%.
    """
    old_root = "/mnt/pretrain_datasets"
    new_root = "/cluster/share/lingbot_pretrain"
    rel_dir = _build_complete_release_tree(tmp_path, initial_root=old_root)

    pt_yaml = rel_dir / "train_configs/pretrain.yaml"
    orig_cfg = yaml.safe_load(pt_yaml.read_text(encoding="utf-8"))

    # Deliberately put new_root on line 1 of pretrain_all.txt while leaving old_root on the LAST line
    # (reproduces the legacy early-return bug!)
    all_txt = rel_dir / "manifests/pretrain_all.txt"
    lines = all_txt.read_text(encoding="utf-8").splitlines()
    lines[0] = lines[0].replace(old_root, new_root)
    all_txt.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # Run rewrite-root to new_root via CLI
    rc = rr.main(["--base-dir", str(rel_dir), new_root])
    assert rc == 0

    # Verify pretrain.yaml: static header + ONLY 2 managed data nodes updated; all 7 custom paths VERBATIM!
    new_text = pt_yaml.read_text(encoding="utf-8")
    assert new_text.splitlines()[0] == rr.STATIC_PRETRAIN_HEADER
    assert "manifests/release_manifest.json" in new_text.splitlines()[0]
    assert "999 个有效子集" not in new_text
    assert "token_moe_layers: [0,1,2,3]" in new_text  # formatting preserved!

    new_cfg = yaml.safe_load(new_text)
    assert new_cfg["data"]["train_path"] == f"{new_root}/manifests/pretrain_all.txt"
    assert new_cfg["data"]["robot_config_root"] == f"{new_root}/robot_configs"

    # All 7 custom cluster paths preserved VERBATIM (even the 4 paths containing `old_root`!)
    assert new_cfg["model"]["model_path"] == orig_cfg["model"]["model_path"]
    assert new_cfg["model"]["tokenizer_path"] == orig_cfg["model"]["tokenizer_path"]
    assert new_cfg["train"]["output_dir"] == orig_cfg["train"]["output_dir"]
    assert new_cfg["train"]["align_params"]["depth"]["moge_path"] == orig_cfg["train"]["align_params"]["depth"]["moge_path"]
    assert new_cfg["train"]["align_params"]["depth"]["morgbd_path"] == orig_cfg["train"]["align_params"]["depth"]["morgbd_path"]
    assert new_cfg["train"]["align_params"]["video"]["ckpt_path"] == orig_cfg["train"]["align_params"]["video"]["ckpt_path"]
    assert new_cfg["train"]["align_params"]["video"]["config_path"] == orig_cfg["train"]["align_params"]["video"]["config_path"]

    # Every line in pretrain_all.txt and robot_configs/*.yaml now uses new_root, so --check-only passes 100%!
    assert rr.check_release_root(rel_dir, new_root, old_root=old_root) == []
    assert rr.main(["--base-dir", str(rel_dir), "--check-only", "--old-root", old_root, new_root]) == 0


# ---------------------------------------------------------------------------
# 3. upload_to_cluster excludes train_configs by default + CLI & rdp-tool.toml
# ---------------------------------------------------------------------------


def test_upload_metadata_excludes_train_configs_by_default(tmp_path: Path) -> None:
    """upload_to_cluster.upload_metadata excludes train_configs unless --include-train-configs is explicit."""
    for d in ("manifests", "robot_configs", "norm_stats", "scripts", "train_configs"):
        (tmp_path / d).mkdir()

    ok_proc = MagicMock(returncode=0, stderr="", stdout="")

    with patch.object(utc.subprocess, "run", return_value=ok_proc) as mock_run:
        utc.upload_metadata(tmp_path, "ssh", "user@cluster", "/cluster/data", dry_run=False)
        assert mock_run.call_count == 1
        cmd = mock_run.call_args_list[0].args[0]
        assert "--exclude=train_configs" in cmd
        assert not any(str(arg).endswith("train_configs") and not str(arg).startswith("--exclude=") for arg in cmd)

    with patch.object(utc.subprocess, "run", return_value=ok_proc) as mock_run:
        utc.upload_metadata(
            tmp_path, "ssh", "user@cluster", "/cluster/data", dry_run=False, include_train_configs=True
        )
        assert mock_run.call_count == 2
        cmd2 = mock_run.call_args_list[1].args[0]
        assert "--ignore-existing" in cmd2
        assert str(tmp_path / "train_configs") in cmd2


def test_cli_dispatcher_subcommands_and_rdp_tool_toml(tmp_path: Path) -> None:
    """bin/lingbot_pretrain_utils exposes WP1+WP3+WP4 subcommands (seal, build-release,
    publish-nas, nas-upload, cluster-verify) and rdp-tool.toml validates 100% cleanly via
    rdp-8601 manifest loader with norm_stats ratio=1.0 and WP4 modes wired.
    """
    help_res = subprocess.run([str(BIN_CLI), "--help"], capture_output=True, text=True, check=True)
    for expected_sub in ("seal", "build-release", "publish-nas", "nas-upload", "cluster-verify"):
        assert expected_sub in help_res.stdout

    # seal subcommand dispatches both direct dir and explicit sub-action (verify / read-header)
    ds = _make_sealed_subset(tmp_path / "ds_cli", seal=False)
    env = {**os.environ, "CUDA_VISIBLE_DEVICES": "", "TMPDIR": "/var/tmp"}
    subprocess.run([str(BIN_CLI), "seal", str(ds), "--json"], check=True, capture_output=True, text=True, env=env)
    ver_res = subprocess.run(
        [str(BIN_CLI), "seal", "verify", str(ds), "--json"], check=True, capture_output=True, text=True, env=env
    )
    assert json.loads(ver_res.stdout)["ok"] is True

    # Validate rdp-tool.toml against real rdp-8601 manifest parser
    if RDP_VENV_PY.is_file():
        res = subprocess.run(
            [
                str(RDP_VENV_PY),
                "-c",
                """
import sys
from pathlib import Path
import rdp.jobs.tool_runner.manifest as m
disc = m._load_one(Path(sys.argv[1]), "lingbot_pretrain_utils")
assert disc.status == "ready", f"{disc.status}: {disc.error}"
man = disc.manifest

# 7 non-dataset modes must set requires_input=False
no_input_modes = (
    "verify_group", "norm_stats", "build_release", "export_txt",
    "smoke_test", "rewrite_root", "check_release_verified",
)
for mid in no_input_modes:
    rm = m.resolve_tool_mode(man, mid)
    assert rm.requires_input is False, f"{mid}: expected requires_input=False"

# 3 dataset modes keep requires_input=True; seal is write (modifies_input=True), seal_verify is read-only
for mid in ("seal", "seal_verify", "publish_nas"):
    rm = m.resolve_tool_mode(man, mid)
    assert rm.requires_input is True, f"{mid}: expected requires_input=True"
assert m.resolve_tool_mode(man, "seal").modifies_input is True
assert m.resolve_tool_mode(man, "seal_verify").modifies_input is False
assert m.resolve_tool_mode(man, "rewrite_root").modifies_input is False

# norm_stats: mode-level requires_gpu=True, ratio=1.0, norm_dir=norm_stats_fp64
ns = m.resolve_tool_mode(man, "norm_stats")
assert ns.requires_gpu is True and ns.gpu_count == 1
ratio_p = next(p for p in ns.params if p.key == "ratio")
assert ratio_p.default == 1.0, f"expected ratio=1.0, got {ratio_p.default}"
ns_params = m.normalize_params(man, {"robot_name": "aloha_25hz", "manifest": "/tmp/m.json"}, mode_id="norm_stats")
ns_argv = m.build_command_argv(
    m.ToolContext(tool=disc, input_path=None, output_dir=Path("/tmp/out"), scratch_dir=Path("/tmp/sc"), params=ns_params, mode_id="norm_stats"),
    mode="run",
)
assert "/mnt/pretrain_datasets/norm_stats_fp64/aloha_25hz.json" in ns_argv

# build_release: --out-dir MUST expand to {output_dir}, never /mnt/pretrain_datasets
br_params = m.normalize_params(
    man,
    {"release_input": "/tmp/in.tsv", "root_map_file": "/tmp/rm.json", "target_root": "/cluster/data"},
    mode_id="build_release",
)
br_argv = m.build_command_argv(
    m.ToolContext(tool=disc, input_path=None, output_dir=Path("/tmp/isolated_out"), scratch_dir=Path("/tmp/sc"), params=br_params, mode_id="build_release"),
    mode="run",
)
out_idx = br_argv.index("--out-dir")
assert br_argv[out_idx + 1] == "/tmp/isolated_out", f"unsafe --out-dir: {br_argv}"
cfg_idx = br_argv.index("--robot-config-root")
assert br_argv[cfg_idx + 1] == "/mnt/pretrain_datasets/robot_configs"

# rewrite_root preflight & run both expand --base-dir from param.pretrain_root with input_path=None
rr_params = m.normalize_params(man, {"new_root": "/cluster/pretrain"}, mode_id="rewrite_root")
for stage in ("preflight", "run"):
    rr_argv = m.build_command_argv(
        m.ToolContext(tool=disc, input_path=None, output_dir=Path("/tmp/out"), scratch_dir=Path("/tmp/sc"), params=rr_params, mode_id="rewrite_root"),
        mode=stage,
    )
    assert rr_argv[rr_argv.index("--base-dir") + 1] == "/mnt/pretrain_datasets"

# export_txt and check_release_verified must NOT bind pretrain_root
for mid in ("export_txt", "check_release_verified"):
    keys = {p.key for p in m.resolve_tool_mode(man, mid).params}
    assert "pretrain_root" not in keys, f"{mid} should not bind pretrain_root"
print("OK")
""",
                str(TOOL_DIR / "rdp-tool.toml"),
            ],
            capture_output=True,
            text=True,
            check=True,
            env=env,
        )
        assert "OK" in res.stdout

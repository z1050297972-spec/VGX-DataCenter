"""End-to-end tests for normalize_lerobot_v3.py & all 14 tool-ensemble manifests.

Runs cleanly under `/home/shawn/.local/opt/rdp-8601/.venv/bin/python -m pytest` (without
requiring pyarrow/pandas in the pytest interpreter itself) by building small synthetic
fixtures in `/tmp` via the adapter's lingbotvla Python environment and invoking the real
`bin/lerobot_lingbot_adapters` launcher.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tomllib
from typing import Any

import pytest

TOOL_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = TOOL_DIR.parent
BIN_ADAPTER = TOOL_DIR / "bin/lerobot_lingbot_adapters"
LINGBOT_PY = Path(os.environ.get("LINGBOT_ADAPTER_PYTHON", "/home/shawn/miniconda3/envs/lingbotvla/bin/python"))


def _run_lingbot_py(code: str, *args: str) -> str:
    res = subprocess.run(
        [str(LINGBOT_PY), "-c", code, *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout


def _make_mp4(path: Path, *, frames: int, fps: int = 10, bframes: int = 0) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    dur = frames / float(fps)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"testsrc2=size=64x48:rate={fps}:duration={dur:.4f}",
        "-frames:v", str(frames),
        "-c:v", "libx264", "-preset", "ultrafast", "-bf", str(bframes),
        "-pix_fmt", "yuv420p", "-g", "10",
        str(path),
    ]
    subprocess.run(cmd, check=True)


def _create_v21_fixture(
    root: Path,
    *,
    num_episodes: int = 2,
    frames_per_ep: int = 10,
    fps: int = 10,
    missing_video_eps: tuple[int, ...] = (),
    bframes: int = 2,
    eight_digit: bool = True,
) -> Path:
    """Create a synthetic LeRobot v2.1 fixture with blank/'valid' tasks, shape:[1], struct, depth cam & receipt."""
    root.mkdir(parents=True, exist_ok=True)
    pad = 8 if eight_digit else 6
    data_tmpl = f"data/chunk-{{episode_chunk:03d}}/episode_{{episode_index:0{pad}d}}.parquet"
    vid_tmpl = f"videos/chunk-{{episode_chunk:03d}}/{{video_key}}/episode_{{episode_index:0{pad}d}}.mp4"

    info = {
        "codebase_version": "v2.1",
        "robot_type": "test_arm_v2",
        "total_episodes": num_episodes,
        "total_frames": num_episodes * frames_per_ep,
        "total_tasks": 2,
        "chunks_size": 1000,
        "fps": fps,
        "data_path": data_tmpl,
        "video_path": vid_tmpl,
        "features": {
            "observation.state": {"dtype": "float32", "shape": [4], "names": ["j0", "j1", "j2", "j3"]},
            "observation.state.gripper": {"dtype": "float32", "shape": [1], "names": ["grip"]},
            "action": {"dtype": "float32", "shape": [4], "names": ["a0", "a1", "a2", "a3"]},
            "observation.ee_pose": {"dtype": "struct", "shape": [1]},
            "observation.images.top": {"dtype": "video", "shape": [48, 64, 3]},
            "observation.images.depth": {"dtype": "video", "shape": [48, 64, 3]},
            "timestamp": {"dtype": "float32", "shape": [1]},
            "frame_index": {"dtype": "int64", "shape": [1]},
            "episode_index": {"dtype": "int64", "shape": [1]},
            "index": {"dtype": "int64", "shape": [1]},
            "task_index": {"dtype": "int64", "shape": [1]},
        },
    }
    (root / "meta").mkdir(parents=True, exist_ok=True)
    (root / "meta/info.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    (root / ".download_receipt.json").write_text(json.dumps({"repo_id": "test/v21_sample"}), encoding="utf-8")

    # Intentionally include blank and "valid" non-task markers
    (root / "meta/tasks.jsonl").write_text(
        json.dumps({"task_index": 0, "task": "   "}) + "\n"
        + json.dumps({"task_index": 1, "task": "valid"}) + "\n",
        encoding="utf-8",
    )
    ep_lines = [
        json.dumps({"episode_index": ep, "tasks": ["valid" if ep % 2 else "  "], "length": frames_per_ep})
        for ep in range(num_episodes)
    ]
    (root / "meta/episodes.jsonl").write_text("\n".join(ep_lines) + "\n", encoding="utf-8")

    # Build parquets in one lingbotvla Python call
    _run_lingbot_py(
        """
import sys, numpy as np, pyarrow as pa, pyarrow.parquet as pq
from pathlib import Path
root, n_eps, n_fr, fps, pad = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), int(sys.argv[5])
(root / "data/chunk-000").mkdir(parents=True, exist_ok=True)
g = 0
for ep in range(n_eps):
    state = np.ones((n_fr, 4), dtype=np.float32) * (ep + 1)
    grip = pa.array([[float(i) * 0.1] for i in range(n_fr)], type=pa.list_(pa.float32()))
    act = np.ones((n_fr, 4), dtype=np.float32) * (ep + 0.5)
    ee = pa.array([{"x": float(i), "y": 0.0} for i in range(n_fr)], type=pa.struct([("x", pa.float32()), ("y", pa.float32())]))
    tbl = pa.table({
        "observation.state": pa.FixedSizeListArray.from_arrays(pa.array(state.reshape(-1), pa.float32()), 4),
        "observation.state.gripper": grip,
        "action": pa.FixedSizeListArray.from_arrays(pa.array(act.reshape(-1), pa.float32()), 4),
        "observation.ee_pose": ee,
        "timestamp": pa.array(np.arange(n_fr, dtype=np.float32) / float(fps), pa.float32()),
        "frame_index": pa.array(np.arange(n_fr, dtype=np.int64), pa.int64()),
        "episode_index": pa.array(np.full(n_fr, ep, dtype=np.int64), pa.int64()),
        "index": pa.array(np.arange(g, g + n_fr, dtype=np.int64), pa.int64()),
        "task_index": pa.array(np.full(n_fr, ep % 2, dtype=np.int64), pa.int64()),
    })
    g += n_fr
    pq.write_table(tbl, root / f"data/chunk-000/episode_{ep:0{pad}d}.parquet")
""",
        str(root), str(num_episodes), str(frames_per_ep), str(fps), str(pad),
    )

    # Generate one sample MP4 and copy for speed across episodes
    sample_mp4 = root / ".tmp_sample.mp4"
    _make_mp4(sample_mp4, frames=frames_per_ep, fps=fps, bframes=bframes)
    for ep in range(num_episodes):
        if ep not in missing_video_eps:
            dst_top = root / f"videos/chunk-000/observation.images.top/episode_{ep:0{pad}d}.mp4"
            dst_top.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sample_mp4, dst_top)
        dst_depth = root / f"videos/chunk-000/observation.images.depth/episode_{ep:0{pad}d}.mp4"
        dst_depth.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(sample_mp4, dst_depth)
    sample_mp4.unlink()
    return root


def _create_v30_fixture(
    root: Path,
    *,
    num_episodes: int = 2,
    frames_per_ep: int = 10,
    fps: int = 10,
    bframes: int = 2,
    missing_second_shard_video: bool = False,
) -> Path:
    """Create a synthetic LeRobot v3.0 fixture with task index bug, blank/'valid' tasks, shape:[1] lists & struct."""
    root.mkdir(parents=True, exist_ok=True)
    info = {
        "codebase_version": "v3.0",
        "robot_type": "test_arm_v3",
        "total_episodes": num_episodes,
        "total_frames": num_episodes * frames_per_ep,
        "total_tasks": 2,
        "chunks_size": 1000,
        "fps": fps,
        "splits": {"train": f"0:{num_episodes}"},
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
        "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
        "features": {
            "observation.state": {"dtype": "float32", "shape": [4], "names": ["j0", "j1", "j2", "j3"]},
            "observation.state.gripper": {"dtype": "float32", "shape": [1], "names": ["grip"]},
            "action": {"dtype": "float32", "shape": [4], "names": ["a0", "a1", "a2", "a3"]},
            "extra_struct": {"dtype": "struct", "shape": [1]},
            "observation.images.top": {"dtype": "video", "shape": [48, 64, 3], "info": {"video.fps": fps, "video.codec": "h264", "video.pix_fmt": "yuv420p"}},
            "observation.images.wrist": {"dtype": "video", "shape": [48, 64, 3], "info": {"video.fps": fps, "video.codec": "h264", "video.pix_fmt": "yuv420p"}},
            "timestamp": {"dtype": "float32", "shape": [1]},
            "frame_index": {"dtype": "int64", "shape": [1]},
            "episode_index": {"dtype": "int64", "shape": [1]},
            "index": {"dtype": "int64", "shape": [1]},
            "task_index": {"dtype": "int64", "shape": [1]},
        },
    }
    (root / "meta/episodes/chunk-000").mkdir(parents=True, exist_ok=True)
    (root / "meta/info.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    (root / "meta/stats.json").write_text(
        json.dumps({"observation.state": {"count": [20]}, "extra_struct": {"count": [20]}, "observation.images.wrist": {"count": [20]}}),
        encoding="utf-8",
    )
    (root / ".download_receipt.json").write_text(json.dumps({"repo_id": "test/v30_sample"}), encoding="utf-8")

    _run_lingbot_py(
        """
import sys, numpy as np, pandas as pd, pyarrow as pa, pyarrow.parquet as pq
from pathlib import Path
root, n_eps, n_fr, fps = Path(sys.argv[1]), int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4])
# Buggy tasks.parquet: "task" stored as column instead of index, with blank + "valid"
pd.DataFrame({"task": ["", "valid"], "task_index": np.array([0, 1], dtype=np.int64)}).to_parquet(root / "meta/tasks.parquet")

ep_rows = []
(root / "data/chunk-000").mkdir(parents=True, exist_ok=True)
for ep in range(n_eps):
    state = np.ones((n_fr, 4), dtype=np.float32) * (ep + 1)
    act = np.ones((n_fr, 4), dtype=np.float32) * (ep + 0.5)
    # shape:[1] list columns to test flattening!
    grip = pa.array([[float(i) * 0.2] for i in range(n_fr)], type=pa.list_(pa.float32()))
    ts_list = pa.array([[float(i) / float(fps)] for i in range(n_fr)], type=pa.list_(pa.float32()))
    struct_col = pa.array([{"a": int(i)} for i in range(n_fr)], type=pa.struct([("a", pa.int64())]))
    g0 = ep * n_fr
    tbl = pa.table({
        "observation.state": pa.FixedSizeListArray.from_arrays(pa.array(state.reshape(-1), pa.float32()), 4),
        "observation.state.gripper": grip,
        "action": pa.FixedSizeListArray.from_arrays(pa.array(act.reshape(-1), pa.float32()), 4),
        "extra_struct": struct_col,
        "timestamp": ts_list,
        "frame_index": pa.array(np.arange(n_fr, dtype=np.int64), pa.int64()),
        "episode_index": pa.array(np.full(n_fr, ep, dtype=np.int64), pa.int64()),
        "index": pa.array(np.arange(g0, g0 + n_fr, dtype=np.int64), pa.int64()),
        "task_index": pa.array(np.full(n_fr, ep % 2, dtype=np.int64), pa.int64()),
    })
    pq.write_table(tbl, root / f"data/chunk-000/file-{ep:03d}.parquet")
    ep_rows.append({
        "episode_index": ep,
        "tasks": ["valid" if ep % 2 else "   "],
        "length": n_fr,
        "data/chunk_index": 0,
        "data/file_index": ep,
        "dataset_from_index": g0,
        "dataset_to_index": g0 + n_fr,
        "meta/episodes/chunk_index": 0,
        "meta/episodes/file_index": 0,
        "videos/observation.images.top/chunk_index": 0,
        "videos/observation.images.top/file_index": ep,
        "videos/observation.images.top/from_timestamp": 0.0,
        "videos/observation.images.top/to_timestamp": float(n_fr) / float(fps),
        "videos/observation.images.wrist/chunk_index": 0,
        "videos/observation.images.wrist/file_index": ep,
        "videos/observation.images.wrist/from_timestamp": 0.0,
        "videos/observation.images.wrist/to_timestamp": float(n_fr) / float(fps),
    })
pd.DataFrame(ep_rows).to_parquet(root / "meta/episodes/chunk-000/file-000.parquet")
""",
        str(root), str(num_episodes), str(frames_per_ep), str(fps),
    )

    sample_mp4 = root / ".tmp_sample.mp4"
    _make_mp4(sample_mp4, frames=frames_per_ep, fps=fps, bframes=bframes)
    for ep in range(num_episodes):
        if missing_second_shard_video and ep == 1:
            continue
        for cam in ("observation.images.top", "observation.images.wrist"):
            dst_v = root / f"videos/{cam}/chunk-000/file-{ep:03d}.mp4"
            dst_v.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(sample_mp4, dst_v)
    sample_mp4.unlink()
    return root


def _inspect_parquet_and_tasks(ds_dir: Path) -> dict[str, Any]:
    out = _run_lingbot_py(
        """
import json, sys, pandas as pd, pyarrow as pa, pyarrow.parquet as pq
from pathlib import Path
ds = Path(sys.argv[1])
tdf = pd.read_parquet(ds / "meta/tasks.parquet")
pqs = sorted((ds / "data").glob("chunk-*/*.parquet"))
sch = pq.read_schema(pqs[0])
tbl = pa.concat_tables([pq.read_table(p) for p in pqs])
ep_df = pd.concat([pd.read_parquet(p) for p in sorted((ds / "meta/episodes").glob("chunk-*/*.parquet"))], ignore_index=True)
print(json.dumps({
    "tasks_index": [str(x) for x in tdf.index.tolist()],
    "tasks_index_name": tdf.index.name,
    "tasks_cols": list(tdf.columns),
    "tasks_dtype": str(tdf["task_index"].dtype) if "task_index" in tdf.columns else "",
    "pq_cols": sch.names,
    "pq_types": {f.name: str(f.type) for f in sch},
    "pq_rows": tbl.num_rows,
    "pq_ep_ids": sorted(set(tbl["episode_index"].to_pylist())),
    "pq_task_ids": sorted(set(tbl["task_index"].to_pylist())),
    "ep_count": len(ep_df),
    "ep_cols": list(ep_df.columns),
    "ep_tasks": [list(x) for x in ep_df["tasks"].tolist()],
}))
""",
        str(ds_dir),
    )
    return json.loads(out)


def _ffprobe_bframes_and_tb(mp4: Path) -> dict[str, Any]:
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name,pix_fmt,nb_frames,has_b_frames,time_base",
            "-of", "json", str(mp4),
        ],
        text=True,
    )
    return json.loads(out)["streams"][0]


def test_cli_help_and_legacy_routing() -> None:
    res = subprocess.run([str(BIN_ADAPTER), "--help"], capture_output=True, text=True, check=True)
    for sub in ("inspect", "normalize", "habit", "molmoact2", "rw-rl", "fix-scalar"):
        assert sub in res.stdout
    for sub in ("inspect", "normalize", "habit", "molmoact2", "rw-rl", "fix-scalar"):
        r2 = subprocess.run([str(BIN_ADAPTER), sub, "--help"], capture_output=True, text=True)
        assert r2.returncode == 0, f"{sub} --help failed: {r2.stderr}"


def test_v21_inspect_normalize_output_and_inplace(tmp_path: Path) -> None:
    src = _create_v21_fixture(tmp_path / "pick_place_v21", num_episodes=2, frames_per_ep=10, bframes=2, eight_digit=True)
    src_before = sorted(str(p.relative_to(src)) for p in src.rglob("*") if p.is_file())

    # 1. Read-only inspect
    res_ins = subprocess.run([str(BIN_ADAPTER), "inspect", str(src), "--json"], capture_output=True, text=True, check=True)
    rep = json.loads(res_ins.stdout)
    assert rep["codebase_version"] == "v2.1"
    assert rep["cameras_kept"] == ["observation.images.top"]
    assert "observation.images.depth" in rep["cameras_dropped"]
    assert rep["complete_episodes"] == 2
    assert rep["orphan_count"] == 0
    assert rep["blank_or_non_task_count"] > 0
    assert "observation.state.gripper" in rep["shape1_list_cols"]
    assert "observation.ee_pose" in rep["struct_or_non_numeric_cols"]
    assert rep["video_summary"]["observation.images.top"]["bframe_samples"] > 0
    assert rep["preflight_ok"] is True

    # 2. Non-destructive normalize --output
    out_dir = tmp_path / "out_v30"
    out_dir.mkdir()  # Simulate rdp-8601 pre-created empty output_dir
    subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(src), "--output", str(out_dir), "--gpus", "none", "--workers", "2"],
        check=True,
    )
    # Source completely untouched
    src_after = sorted(str(p.relative_to(src)) for p in src.rglob("*") if p.is_file())
    assert src_after == src_before

    # Verify v3.0 output + preserved receipt + sanitized tasks + flattened shape:[1] + dropped struct/depth + bf=0
    assert (out_dir / ".download_receipt.json").is_file()
    info = json.loads((out_dir / "meta/info.json").read_text(encoding="utf-8"))
    assert info["codebase_version"] == "v3.0"
    assert info["total_episodes"] == 2
    assert info["total_frames"] == 20
    assert "observation.images.depth" not in info["features"]
    assert "observation.ee_pose" not in info["features"]

    pq_rep = _inspect_parquet_and_tasks(out_dir)
    assert pq_rep["tasks_index_name"] is None
    assert pq_rep["tasks_cols"] == ["task_index"]
    assert all(t.strip() and t.lower() != "valid" for t in pq_rep["tasks_index"])
    assert "observation.ee_pose" not in pq_rep["pq_cols"]
    assert pq_rep["pq_types"]["observation.state.gripper"] == "float"
    assert pq_rep["pq_rows"] == 20

    st_v = _ffprobe_bframes_and_tb(out_dir / "videos/observation.images.top/chunk-000/file-000.mp4")
    assert st_v["codec_name"] == "h264"
    assert int(st_v["has_b_frames"]) == 0
    assert int(st_v["nb_frames"]) == 20
    assert st_v["time_base"] == "1/30000"

    # Re-inspecting output should report already_compliant
    rep_out = json.loads(
        subprocess.check_output([str(BIN_ADAPTER), "inspect", str(out_dir), "--json"], text=True)
    )
    assert rep_out["recommended_mode"].startswith("already_compliant")

    # 3. In-place mode on a fresh copy
    inpl = tmp_path / "inplace_v21"
    shutil.copytree(src, inpl)
    subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(inpl), "--in-place", "--gpus", "none", "--workers", "2"],
        check=True,
    )
    assert (inpl / ".download_receipt.json").is_file()
    assert json.loads((inpl / "meta/info.json").read_text(encoding="utf-8"))["codebase_version"] == "v3.0"
    assert not list((inpl / "data").rglob("episode_*.parquet"))
    assert (inpl / "data/chunk-000/file-000.parquet").is_file()


def test_v21_orphan_preflight_blocks_and_allows_under_threshold(tmp_path: Path) -> None:
    # Case A: 1/2 orphan (50%) -> blocked both without AND with --drop-orphans
    bad = _create_v21_fixture(tmp_path / "v21_50pct_orphan", num_episodes=2, frames_per_ep=6, missing_video_eps=(1,), bframes=0)
    before = sorted(str(p.relative_to(bad)) for p in bad.rglob("*") if p.is_file())

    r_ins = subprocess.run([str(BIN_ADAPTER), "inspect", str(bad), "--strict"], capture_output=True, text=True)
    assert r_ins.returncode == 1
    assert "BLOCKED" in r_ins.stdout

    r_block1 = subprocess.run([str(BIN_ADAPTER), "normalize", str(bad), "--in-place", "--gpus", "none"], capture_output=True, text=True)
    assert r_block1.returncode != 0
    assert sorted(str(p.relative_to(bad)) for p in bad.rglob("*") if p.is_file()) == before

    r_block2 = subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(bad), "--in-place", "--drop-orphans", "--gpus", "none"],
        capture_output=True, text=True,
    )
    assert r_block2.returncode != 0
    assert sorted(str(p.relative_to(bad)) for p in bad.rglob("*") if p.is_file()) == before

    # Case B: 1/20 orphan (5.0% <= 5.0% default threshold) -> blocked without --drop-orphans, succeeds WITH --drop-orphans
    ok20 = _create_v21_fixture(tmp_path / "v21_5pct_orphan", num_episodes=20, frames_per_ep=4, missing_video_eps=(7,), bframes=0)
    r_need_flag = subprocess.run([str(BIN_ADAPTER), "normalize", str(ok20), "--in-place", "--gpus", "none"], capture_output=True, text=True)
    assert r_need_flag.returncode != 0
    assert (ok20 / "data/chunk-000/episode_00000000.parquet").is_file()  # untouched

    subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(ok20), "--in-place", "--drop-orphans", "--gpus", "none", "--workers", "2"],
        check=True,
    )
    info = json.loads((ok20 / "meta/info.json").read_text(encoding="utf-8"))
    assert info["total_episodes"] == 19
    assert info["total_frames"] == 76
    pq_rep = _inspect_parquet_and_tasks(ok20)
    assert pq_rep["pq_ep_ids"] == list(range(19))


def test_v30_meta_only_output_recipe_and_orphan_gate(tmp_path: Path) -> None:
    src = _create_v30_fixture(tmp_path / "v30_dirty", num_episodes=2, frames_per_ep=10, bframes=2)

    # 1. Inspect detects all v3 issues
    rep = json.loads(subprocess.check_output([str(BIN_ADAPTER), "inspect", str(src), "--json"], text=True))
    assert rep["is_v3"] is True
    assert rep["tasks_index_bug"] is True
    assert rep["blank_or_non_task_count"] > 0
    assert "observation.state.gripper" in rep["shape1_list_cols"]
    assert "timestamp" in rep["shape1_list_cols"]
    assert "extra_struct" in rep["struct_or_non_numeric_cols"]
    assert rep["video_summary"]["observation.images.top"]["bframe_samples"] > 0

    # 2. --meta-only in-place fixes metadata & parquets WITHOUT touching MP4s
    meta_copy = tmp_path / "v30_meta_only"
    shutil.copytree(src, meta_copy)
    mp4_path = meta_copy / "videos/observation.images.top/chunk-000/file-000.mp4"
    orig_stat = mp4_path.stat()
    orig_bytes = mp4_path.read_bytes()

    subprocess.run([str(BIN_ADAPTER), "normalize", str(meta_copy), "--in-place", "--meta-only"], check=True)
    assert mp4_path.read_bytes() == orig_bytes
    assert mp4_path.stat().st_mtime_ns == orig_stat.st_mtime_ns

    pq_m = _inspect_parquet_and_tasks(meta_copy)
    assert pq_m["tasks_index_name"] is None
    assert pq_m["tasks_cols"] == ["task_index"]
    assert all(t.strip() and t.lower() != "valid" for t in pq_m["tasks_index"])
    assert all(all(t.strip() and t.lower() != "valid" for t in row) for row in pq_m["ep_tasks"])
    assert "extra_struct" not in pq_m["pq_cols"]
    assert pq_m["pq_types"]["observation.state.gripper"] == "float"
    assert pq_m["pq_types"]["timestamp"] == "float"
    stats_m = json.loads((meta_copy / "meta/stats.json").read_text(encoding="utf-8"))
    assert "extra_struct" not in stats_m

    # 3. Full --output with --drop-cameras + lightweight --recipe
    recipe_file = tmp_path / "custom.toml"
    recipe_file.write_text(
        'override_task = "pick up the red block"\n'
        'robot_type = "custom_dual_arm"\n',
        encoding="utf-8",
    )
    out_dir = tmp_path / "v30_clean_out"
    subprocess.run(
        [
            str(BIN_ADAPTER), "normalize", str(src),
            "--output", str(out_dir),
            "--gpus", "none",
            "--drop-cameras", "observation.images.wrist",
            "--recipe", str(recipe_file),
        ],
        check=True,
    )
    assert (out_dir / ".download_receipt.json").is_file()
    assert not (out_dir / "videos/observation.images.wrist").exists()
    out_info = json.loads((out_dir / "meta/info.json").read_text(encoding="utf-8"))
    assert out_info["robot_type"] == "custom_dual_arm"
    assert "observation.images.wrist" not in out_info["features"]
    pq_o = _inspect_parquet_and_tasks(out_dir)
    assert pq_o["tasks_index"] == ["pick up the red block"]
    assert pq_o["pq_task_ids"] == [0]
    assert all("wrist" not in c for c in pq_o["ep_cols"])
    st_o = _ffprobe_bframes_and_tb(out_dir / "videos/observation.images.top/chunk-000/file-000.mp4")
    assert int(st_o["has_b_frames"]) == 0
    assert st_o["time_base"] == "1/30000"

    # 4. v3.0 orphan preflight gate
    v3_orph = _create_v30_fixture(tmp_path / "v30_orphan", num_episodes=2, frames_per_ep=6, bframes=0, missing_second_shard_video=True)
    r_v3_blk = subprocess.run([str(BIN_ADAPTER), "normalize", str(v3_orph), "--in-place", "--gpus", "none"], capture_output=True, text=True)
    assert r_v3_blk.returncode != 0
    subprocess.run(
        [
            str(BIN_ADAPTER), "normalize", str(v3_orph),
            "--in-place", "--drop-orphans", "--max-orphan-ratio", "0.6", "--gpus", "none",
        ],
        check=True,
    )
    assert json.loads((v3_orph / "meta/info.json").read_text(encoding="utf-8"))["total_episodes"] == 1


def test_meta_only_rejects_v21_cleanly(tmp_path: Path) -> None:
    src = _create_v21_fixture(tmp_path / "v21_meta_only_reject", num_episodes=1, frames_per_ep=6, bframes=0)
    res = subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(src), "--in-place", "--meta-only"],
        capture_output=True, text=True,
    )
    assert res.returncode != 0
    assert "--meta-only" in res.stderr


def test_root_level_meta_and_container_dir(tmp_path: Path) -> None:
    container = tmp_path / "multi_container"
    sub_a = _create_v21_fixture(container / "sub_a", num_episodes=1, frames_per_ep=6, bframes=0)
    # Move meta/*.json* to sub_a root to simulate root-level info.json layout
    for fn in ("info.json", "episodes.jsonl", "tasks.jsonl"):
        os.replace(sub_a / "meta" / fn, sub_a / fn)
    shutil.rmtree(sub_a / "meta")
    _create_v30_fixture(container / "sub_b", num_episodes=1, frames_per_ep=6, bframes=0)
    (container / ".download_receipt.json").write_text(json.dumps({"repo_id": "test/container"}), encoding="utf-8")

    # Inspect must stay strictly read-only (sub_a still has root info.json, no meta/ created)
    ins_out = subprocess.check_output([str(BIN_ADAPTER), "inspect", str(container), "--json"], text=True)
    reps = json.loads(ins_out)
    assert len(reps) == 2
    assert any(r["root_meta_layout"] is True for r in reps)
    assert (sub_a / "info.json").is_file() and not (sub_a / "meta").exists()

    # Non-destructive normalize --output normalizes both sub-datasets and keeps source untouched
    out_root = tmp_path / "multi_out"
    subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(container), "--output", str(out_root), "--gpus", "none", "--workers", "2"],
        check=True,
    )
    assert (sub_a / "info.json").is_file() and not (sub_a / "meta").exists()
    assert (out_root / ".download_receipt.json").is_file()
    assert json.loads((out_root / "sub_a/meta/info.json").read_text(encoding="utf-8"))["codebase_version"] == "v3.0"
    assert json.loads((out_root / "sub_b/meta/info.json").read_text(encoding="utf-8"))["codebase_version"] == "v3.0"


def test_all_14_manifests_pass_rdp_8601_schema_and_contract_c1() -> None:
    """Validate every manifest in the worktree against real rdp-8601 manifest.py (extra='forbid')."""
    manifest_mod = pytest.importorskip("rdp.jobs.tool_runner.manifest")

    builtin_manifests = sorted(REPO_ROOT.glob("*/rdp-tool.toml"))
    ext_manifests = sorted((REPO_ROOT / "_manifests").glob("*.toml"))
    all_manifests = builtin_manifests + ext_manifests
    assert len(all_manifests) == 14, f"Expected 14 manifests, found {len(all_manifests)}: {all_manifests}"

    # Contract C1: strictly forbid category / gpu_count before F1 upgrade
    for mp in all_manifests:
        raw = tomllib.loads(mp.read_text(encoding="utf-8"))
        assert "category" not in raw, f"C1 violation: 'category' found in {mp}"
        assert "gpu_count" not in raw, f"C1 violation: 'gpu_count' found in {mp}"
        for m in raw.get("modes", []):
            assert "category" not in m, f"C1 violation: mode 'category' in {mp}"
            assert "gpu_count" not in m, f"C1 violation: mode 'gpu_count' in {mp}"

        fallback_id = mp.parent.name if mp.name == "rdp-tool.toml" else mp.stem
        dt = manifest_mod._load_one(mp, fallback_id)
        assert dt.manifest is not None, f"Manifest schema invalid for {mp}: {dt.error}"
        assert dt.status != "invalid", f"Invalid manifest {mp}: {dt.error}"
        if dt.tool_id == "mcap2lerobot":
            # Independent upstream repo not inside tool-ensemble worktree; check deployed binary path on host
            host_bin = Path("/mnt/datasets/工具/mcap2lerobot/target/release/mcap2lerobot")
            assert host_bin.is_file() and os.access(host_bin, os.X_OK), f"Missing host binary {host_bin}"
        else:
            assert dt.status == "ready", f"Tool {dt.tool_id} ({mp}) not ready: status={dt.status} err={dt.error}"

            # Exercise resolve_tool_mode + normalize_params + build_command_argv for every mode
            modes_to_check = [m.id for m in dt.manifest.modes] if dt.manifest.modes else [None]
            for mid in modes_to_check:
                resolved = manifest_mod.resolve_tool_mode(dt.manifest, mid)
                sample_raw: dict[str, Any] = {}
                for p in resolved.params:
                    if p.required and p.default is None:
                        sample_raw[p.key] = p.options[0] if p.options else "sample_val"
                norm_p = manifest_mod.normalize_params(dt.manifest, sample_raw, mode_id=mid)
                ctx = manifest_mod.ToolContext(
                    tool=dt,
                    input_path=Path("/tmp/in") if resolved.requires_input else None,
                    output_dir=Path("/tmp/out"),
                    scratch_dir=Path("/tmp/scratch"),
                    params=norm_p,
                    mode_id=mid,
                )
                argv = manifest_mod.build_command_argv(ctx, mode="run")
                assert argv and argv[0] == str(dt.executable_path)
                if resolved.preflight is not None:
                    pf_argv = manifest_mod.build_command_argv(ctx, mode="preflight")
                    assert pf_argv and pf_argv[0] == str(dt.executable_path)

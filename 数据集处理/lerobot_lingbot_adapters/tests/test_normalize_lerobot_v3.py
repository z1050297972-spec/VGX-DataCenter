"""End-to-end tests for normalize_lerobot_v3.py & all tool-ensemble manifests.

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
import sys
import tomllib
from typing import Any

import pytest

TOOL_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = TOOL_DIR.parent
for _pretrain_candidate in (
    REPO_ROOT / "lingbot_pretrain_utils",
    *sorted(
        p
        for p in REPO_ROOT.parent.glob("*/lingbot_pretrain_utils")
        if not p.parent.name.startswith(".") and p.parent.name != "实验"
    ),
):
    if _pretrain_candidate.is_dir():
        if str(_pretrain_candidate) not in sys.path:
            sys.path.insert(0, str(_pretrain_candidate))
        break
import dataset_seal as ds_seal  # noqa: E402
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
    """Validate every manifest in the tools root against real rdp-8601 manifest.py (extra='forbid')."""
    manifest_mod = pytest.importorskip("rdp.jobs.tool_runner.manifest")

    tools_base = REPO_ROOT.parent
    grouped_manifests = sorted(
        mp
        for mp in tools_base.glob("*/*/rdp-tool.toml")
        if not any(part.startswith(".") or part == "实验" for part in mp.relative_to(tools_base).parts)
    )
    is_grouped_host = not (REPO_ROOT / "_manifests").is_dir() and bool(grouped_manifests)
    if is_grouped_host:
        all_manifests = grouped_manifests
        assert len(all_manifests) >= 15, f"Expected >= 15 grouped manifests, found {len(all_manifests)}: {all_manifests}"
    else:
        builtin_manifests = sorted(REPO_ROOT.glob("*/rdp-tool.toml"))
        ext_manifests = sorted((REPO_ROOT / "_manifests").glob("*.toml"))
        all_manifests = builtin_manifests + ext_manifests
        assert len(all_manifests) == 14, f"Expected 14 manifests, found {len(all_manifests)}: {all_manifests}"

    # Contract C1 (post-F1 / dynamic categories upgrade): every manifest declares a valid single category
    valid_legacy_categories = {"native_ingest", "format_convert", "cleaning_adapt", "l4_download", "archive"}
    for mp in all_manifests:
        raw = tomllib.loads(mp.read_text(encoding="utf-8"))
        if is_grouped_host:
            assert manifest_mod.validate_tool_category(str(raw.get("category") or "")), f"Invalid category in {mp}"
        else:
            assert raw.get("category") in valid_legacy_categories, f"Missing/invalid category in {mp}: {raw.get('category')!r}"

        fallback_id = mp.parent.name if mp.name == "rdp-tool.toml" else mp.stem
        dt = manifest_mod._load_one(mp, fallback_id)
        assert dt.manifest is not None, f"Manifest schema invalid for {mp}: {dt.error}"
        assert dt.status != "invalid", f"Invalid manifest {mp}: {dt.error}"
        if dt.tool_id == "mcap2lerobot":
            # Independent upstream repo not inside tool-ensemble worktree; check deployed binary path on host
            host_bin = next(
                (
                    p
                    for p in Path("/mnt/datasets/工具").rglob("mcap2lerobot/target/release/mcap2lerobot")
                    if "实验" not in p.parts
                ),
                Path("/mnt/datasets/工具/数据集处理/mcap2lerobot/target/release/mcap2lerobot"),
            )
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


# -------------------- WP1 Regression & Contract C6 Tests -------------------- #


def _make_mp4_float_fps(path: Path, *, frames: int, fps: float, bframes: int = 0) -> None:
    """Create a CFR MP4 with arbitrary float fps (e.g. 15.5 fps) via PyAV in lingbotvla env."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _run_lingbot_py(
        """
import sys
from fractions import Fraction
import av, numpy as np
from pathlib import Path

out_p, n_fr, fps_f, bf = Path(sys.argv[1]), int(sys.argv[2]), float(sys.argv[3]), int(sys.argv[4])
rate = Fraction(fps_f).limit_denominator(1000)
with av.open(str(out_p), mode="w") as container:
    stream = container.add_stream("libx264", rate=rate)
    stream.width = 64
    stream.height = 48
    stream.pix_fmt = "yuv420p"
    stream.options = {"preset": "ultrafast", "bf": str(bf)}
    for i in range(n_fr):
        img = np.full((48, 64, 3), (i * 17) % 255, dtype=np.uint8)
        fr = av.VideoFrame.from_ndarray(img, format="rgb24")
        for pkt in stream.encode(fr):
            container.mux(pkt)
    for pkt in stream.encode():
        container.mux(pkt)
""",
        str(path), str(frames), repr(float(fps)), str(bframes),
    )


def _make_mp4_custom_pts(path: Path, *, pts_seconds: list[float], total_duration_s: float) -> None:
    """Create an MP4 with explicit per-frame PTS (seconds) and exact total stream duration via PyAV."""
    path.parent.mkdir(parents=True, exist_ok=True)
    _run_lingbot_py(
        """
import json, sys
from fractions import Fraction
import av, numpy as np
from pathlib import Path

out_p = Path(sys.argv[1])
pts_list = json.loads(sys.argv[2])
total_dur = float(sys.argv[3])
tb = Fraction(1, 1000)
pts_ticks = [int(round(p * 1000.0)) for p in pts_list]
end_tick = int(round(total_dur * 1000.0))
with av.open(str(out_p), mode="w") as container:
    stream = container.add_stream("libx264", rate=10)
    stream.width = 64
    stream.height = 48
    stream.pix_fmt = "yuv420p"
    stream.codec_context.time_base = tb
    stream.time_base = tb
    stream.options = {"preset": "ultrafast", "bf": "0"}
    packets = []
    for i, pt in enumerate(pts_ticks):
        img = np.full((48, 64, 3), (i * 23) % 255, dtype=np.uint8)
        fr = av.VideoFrame.from_ndarray(img, format="rgb24")
        fr.pts = pt
        fr.time_base = tb
        packets.extend(stream.encode(fr))
    packets.extend(stream.encode())
    for i, pkt in enumerate(packets):
        pkt.pts = pts_ticks[i]
        pkt.dts = pts_ticks[i]
        pkt.time_base = tb
        if i + 1 < len(pts_ticks):
            pkt.duration = max(1, pts_ticks[i + 1] - pts_ticks[i])
        else:
            pkt.duration = max(1, end_tick - pts_ticks[-1])
        container.mux(pkt)
""",
        str(path), json.dumps(pts_seconds), repr(float(total_duration_s)),
    )


def _compute_independent_fp64_stats(ds_dir: Path, cols: list[str]) -> dict[str, Any]:
    out = _run_lingbot_py(
        """
import json, sys, numpy as np, pyarrow as pa, pyarrow.parquet as pq
from pathlib import Path

ds = Path(sys.argv[1])
cols = json.loads(sys.argv[2])
pqs = sorted((ds / "data").glob("chunk-*/*.parquet"))
tbl = pa.concat_tables([pq.read_table(p) for p in pqs])
res = {}
for c in cols:
    arr = np.asarray(tbl[c].to_pylist(), dtype=np.float64)
    if arr.ndim == 1:
        arr = arr[:, None]
    vmin = arr.min(axis=0)
    vmax = arr.max(axis=0)
    const = vmin == vmax
    mean = np.where(const, vmin, arr.mean(axis=0))
    std = np.where(const, 0.0, arr.std(axis=0, ddof=0))
    qs = np.quantile(arr, [0.01, 0.02, 0.98, 0.99], axis=0)
    res[c] = {
        "min": vmin.tolist(),
        "max": vmax.tolist(),
        "mean": mean.tolist(),
        "std": std.tolist(),
        "q01": np.where(const, vmin, qs[0]).tolist(),
        "q02": np.where(const, vmin, qs[1]).tolist(),
        "q98": np.where(const, vmin, qs[2]).tolist(),
        "q99": np.where(const, vmin, qs[3]).tolist(),
        "count": [int(arr.shape[0])],
    }
print(json.dumps(res))
""",
        str(ds_dir), json.dumps(cols),
    )
    return json.loads(out)


def test_mid_dataset_4x_clock_mismatch_blocks_before_writes(tmp_path: Path) -> None:
    """Regression #1: mid-dataset 62Hz Parquet vs 15.5fps video (4x clock mismatch) fails before ANY write."""
    src = tmp_path / "v21_mid_4x_mismatch"
    (src / "meta").mkdir(parents=True)
    (src / "data/chunk-000").mkdir(parents=True)
    cam = "observation.images.top"
    declared_fps = 15.5

    # Episode 0 & 2: normal 15.5Hz Parquet (16 frames) + 15.5fps video (16 frames)
    # Episode 1 (middle!): 62Hz Parquet (62 frames over ~0.984s) vs 15.5fps video (16 frames over ~1.032s) -> 4x mismatch!
    ep_specs = [
        (0, 16, 15.5, 16, 15.5),
        (1, 62, 62.0, 16, 15.5),
        (2, 16, 15.5, 16, 15.5),
    ]
    info = {
        "codebase_version": "v2.1",
        "robot_type": "clock_test_arm",
        "total_episodes": len(ep_specs),
        "total_frames": sum(s[1] for s in ep_specs),
        "total_tasks": 1,
        "chunks_size": 1000,
        "fps": declared_fps,
        "data_path": "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet",
        "video_path": "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4",
        "features": {
            "observation.state": {"dtype": "float32", "shape": [2]},
            "action": {"dtype": "float32", "shape": [2]},
            cam: {"dtype": "video", "shape": [48, 64, 3]},
            "timestamp": {"dtype": "float32", "shape": [1]},
            "frame_index": {"dtype": "int64", "shape": [1]},
            "episode_index": {"dtype": "int64", "shape": [1]},
            "index": {"dtype": "int64", "shape": [1]},
            "task_index": {"dtype": "int64", "shape": [1]},
        },
    }
    (src / "meta/info.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    (src / "meta/tasks.jsonl").write_text(json.dumps({"task_index": 0, "task": "pick cube"}) + "\n", encoding="utf-8")
    (src / "meta/episodes.jsonl").write_text(
        "\n".join(json.dumps({"episode_index": ep, "tasks": ["pick cube"], "length": n_pq}) for ep, n_pq, *_ in ep_specs) + "\n",
        encoding="utf-8",
    )

    _run_lingbot_py(
        """
import json, sys, numpy as np, pyarrow as pa, pyarrow.parquet as pq
from pathlib import Path
root = Path(sys.argv[1])
specs = json.loads(sys.argv[2])
g = 0
for ep, n_pq, pq_hz, _, _ in specs:
    st = np.ones((n_pq, 2), dtype=np.float32) * (ep + 1)
    ac = np.ones((n_pq, 2), dtype=np.float32) * (ep + 0.5)
    tbl = pa.table({
        "observation.state": pa.FixedSizeListArray.from_arrays(pa.array(st.reshape(-1), pa.float32()), 2),
        "action": pa.FixedSizeListArray.from_arrays(pa.array(ac.reshape(-1), pa.float32()), 2),
        "timestamp": pa.array(np.arange(n_pq, dtype=np.float32) / float(pq_hz), pa.float32()),
        "frame_index": pa.array(np.arange(n_pq, dtype=np.int64), pa.int64()),
        "episode_index": pa.array(np.full(n_pq, ep, dtype=np.int64), pa.int64()),
        "index": pa.array(np.arange(g, g + n_pq, dtype=np.int64), pa.int64()),
        "task_index": pa.array(np.zeros(n_pq, dtype=np.int64), pa.int64()),
    })
    g += n_pq
    pq.write_table(tbl, root / f"data/chunk-000/episode_{ep:06d}.parquet")
""",
        str(src), json.dumps(ep_specs),
    )

    for ep, _, _, n_vid, vid_fps in ep_specs:
        _make_mp4_float_fps(src / f"videos/chunk-000/{cam}/episode_{ep:06d}.mp4", frames=n_vid, fps=vid_fps, bframes=0)

    # 1. inspect --strict MUST fail non-zero and print exact episode_index/camera/measured clock diagnostics
    r_ins = subprocess.run([str(BIN_ADAPTER), "inspect", str(src), "--strict"], capture_output=True, text=True)
    assert r_ins.returncode != 0
    for token in (
        "episode_index=1",
        f"camera={cam}",
        "parquet_dt_median=",
        "parquet_span=",
        "video_duration=",
        "nb_frames=16",
        "declared_fps=15.5",
    ):
        assert token in r_ins.stdout, f"Missing {token!r} in inspect stdout:\n{r_ins.stdout}"

    # 2. normalize --output MUST fail non-zero BEFORE writing anything (target directory zero pollution)
    out_dir = tmp_path / "out_4x_blocked"
    out_dir.mkdir()
    r_norm = subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(src), "--output", str(out_dir), "--gpus", "none", "--workers", "2"],
        capture_output=True, text=True,
    )
    assert r_norm.returncode != 0
    assert list(out_dir.iterdir()) == [], f"Output dir polluted after Tier-2 block: {list(out_dir.iterdir())}"
    for token in ("episode_index=1", f"camera={cam}", "parquet_dt_median=", "nb_frames=16", "declared_fps=15.5"):
        assert token in r_norm.stderr, f"Missing {token!r} in normalize stderr:\n{r_norm.stderr}"


def test_two_tier_tail_delta_boundaries_and_count_frames_fallback(tmp_path: Path) -> None:
    """Regression #2: Tier 1 (+1/-2 clean prefix PTS) passes & records adjustments; bad PTS/+3/single-frame fail."""
    cam = "observation.images.top"

    # Case A: ep 0 has Δ=+1 (N=10, M=11) and ep 1 has Δ=-2 (N=10, M=8), clean prefix PTS -> PASS!
    src_t1 = _create_v21_fixture(tmp_path / "v21_tier1_ok", num_episodes=2, frames_per_ep=10, fps=10, bframes=0, eight_digit=False)
    _make_mp4(src_t1 / f"videos/chunk-000/{cam}/episode_000000.mp4", frames=11, fps=10, bframes=0)
    _make_mp4(src_t1 / f"videos/chunk-000/{cam}/episode_000001.mp4", frames=8, fps=10, bframes=0)

    ins_t1 = subprocess.run([str(BIN_ADAPTER), "inspect", str(src_t1), "--strict", "--json"], capture_output=True, text=True)
    assert ins_t1.returncode == 0, f"Tier-1 inspect unexpectedly failed: {ins_t1.stdout}\n{ins_t1.stderr}"
    rep_t1 = json.loads(ins_t1.stdout)
    assert rep_t1["preflight_ok"] is True
    assert rep_t1["max_frame_delta"] == 2
    assert len(rep_t1["tier1_adjustments"]) == 2

    out_t1 = tmp_path / "out_tier1_ok"
    r_t1 = subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(src_t1), "--output", str(out_t1), "--gpus", "none", "--workers", "2"],
        capture_output=True, text=True, check=True,
    )
    assert "[WARN][Tier-1 clock adjust]" in r_t1.stdout
    marker = json.loads((out_t1 / ".lingbot_adapted.json").read_text(encoding="utf-8"))
    assert marker["max_frame_delta"] == 2
    assert marker["adjusted_episodes"] == [
        {"episode_index": 0, "camera": cam, "N": 10, "M": 11, "delta": 1, "operation": "trim_tail"},
        {"episode_index": 1, "camera": cam, "N": 10, "M": 8, "delta": -2, "operation": "clone_last_frame"},
    ]
    st_out = _ffprobe_bframes_and_tb(out_t1 / f"videos/{cam}/chunk-000/file-000.mp4")
    assert int(st_out["nb_frames"]) == 20  # 10 + 10 exact!
    # Seal automatically written & passes verification
    ver_t1 = ds_seal.verify_dataset_seal(out_t1)
    assert ver_t1["F"] == marker["output_F"]

    # Case B: Δ=+1 (N=10, M=11) BUT prefix frame 5 PTS drifts by +0.7 frames (> 0.5) -> HARD FAIL!
    src_pts = _create_v21_fixture(tmp_path / "v21_tier1_bad_pts", num_episodes=1, frames_per_ep=10, fps=10, bframes=0, eight_digit=False)
    drifted_pts = [0.0, 0.1, 0.2, 0.3, 0.4, 0.57, 0.62, 0.71, 0.8, 0.9, 1.0]
    _make_mp4_custom_pts(src_pts / f"videos/chunk-000/{cam}/episode_000000.mp4", pts_seconds=drifted_pts, total_duration_s=1.1)
    r_bad_pts_ins = subprocess.run([str(BIN_ADAPTER), "inspect", str(src_pts), "--strict"], capture_output=True, text=True)
    assert r_bad_pts_ins.returncode != 0
    assert "tier1_prefix_pts_failed" in r_bad_pts_ins.stdout
    out_pts = tmp_path / "out_bad_pts"
    out_pts.mkdir()
    r_bad_pts_norm = subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(src_pts), "--output", str(out_pts), "--gpus", "none"],
        capture_output=True, text=True,
    )
    assert r_bad_pts_norm.returncode != 0
    assert list(out_pts.iterdir()) == []

    # Case C: Δ=+3 (N=10, M=13) -> HARD FAIL!
    src_d3 = _create_v21_fixture(tmp_path / "v21_delta3", num_episodes=1, frames_per_ep=10, fps=10, bframes=0, eight_digit=False)
    _make_mp4(src_d3 / f"videos/chunk-000/{cam}/episode_000000.mp4", frames=13, fps=10, bframes=0)
    r_d3 = subprocess.run([str(BIN_ADAPTER), "inspect", str(src_d3), "--strict"], capture_output=True, text=True)
    assert r_d3.returncode != 0
    assert "frame_delta_out_of_tier1" in r_d3.stdout

    # Case D: Single-frame episode N=1, M=2 (Δ=+1) -> HARD FAIL!
    src_n1 = _create_v21_fixture(tmp_path / "v21_n1_m2", num_episodes=1, frames_per_ep=1, fps=10, bframes=0, eight_digit=False)
    _make_mp4(src_n1 / f"videos/chunk-000/{cam}/episode_000000.mp4", frames=2, fps=10, bframes=0)
    r_n1 = subprocess.run([str(BIN_ADAPTER), "inspect", str(src_n1), "--strict"], capture_output=True, text=True)
    assert r_n1.returncode != 0
    assert "single_frame_episode_mismatch" in r_n1.stdout

    # Case E: Missing nb_frames triggers single-file ffprobe -count_frames fallback
    probe_out = _run_lingbot_py(
        """
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
import normalize_lerobot_v3 as nlv

mp4 = Path(sys.argv[2])
orig_probe = nlv.probe_video_stream
called_cf = []
orig_ffprobe = nlv.ffprobe_stream

def _fake_probe(p):
    d = orig_probe(p)
    d["nb_frames"] = "N/A"
    return d

def _spy_ffprobe(p, *, count_frames=False):
    if count_frames:
        called_cf.append(str(p))
    return orig_ffprobe(p, count_frames=count_frames)

nlv.probe_video_stream = _fake_probe
nlv.ffprobe_stream = _spy_ffprobe
st = nlv.probe_video_clock(mp4)
print(json.dumps({"nb": st["_nb_frames_int"], "cf_calls": len(called_cf)}))
""",
        str(TOOL_DIR), str(src_t1 / f"videos/chunk-000/{cam}/episode_000000.mp4"),
    )
    cf_res = json.loads(probe_out)
    assert cf_res["nb"] == 11
    assert cf_res["cf_calls"] == 1


def test_drop_episodes_fp64_stats_rebuild_and_reuse_invalidation(tmp_path: Path) -> None:
    """Regression #3: drop_episodes (fingerprint/ID validation), drop_orphans, --meta-only FP64 stats & reuse invalidation."""
    src = _create_v30_fixture(tmp_path / "v30_drop_fp64", num_episodes=3, frames_per_ep=10, fps=10, bframes=0)

    # Inject varied numeric values + a strictly constant dim (dim 3 == 0.3) + per-episode video stats in meta/episodes
    _run_lingbot_py(
        """
import json, sys, numpy as np, pandas as pd, pyarrow as pa, pyarrow.parquet as pq
from pathlib import Path
root = Path(sys.argv[1])
for ep in range(3):
    p = root / f"data/chunk-000/file-{ep:03d}.parquet"
    tbl = pq.read_table(p)
    rng = np.random.default_rng(100 + ep)
    st = rng.normal(loc=(ep + 1) * 5.0, scale=1.5 + ep, size=(10, 4)).astype(np.float32)
    st[:, 3] = np.float32(0.3)  # strictly constant dimension -> std MUST be 0.0
    ac = rng.normal(loc=-(ep + 1) * 2.0, scale=0.5, size=(10, 4)).astype(np.float32)
    idx_s = tbl.schema.get_field_index("observation.state")
    idx_a = tbl.schema.get_field_index("action")
    tbl = tbl.set_column(idx_s, "observation.state", pa.FixedSizeListArray.from_arrays(pa.array(st.reshape(-1), pa.float32()), 4))
    tbl = tbl.set_column(idx_a, "action", pa.FixedSizeListArray.from_arrays(pa.array(ac.reshape(-1), pa.float32()), 4))
    pq.write_table(tbl, p)

# Put intentionally stale global stats in meta/stats.json
stale = {
    "observation.state": {"min": [-999.0]*4, "max": [999.0]*4, "mean": [0.0]*4, "std": [123.0]*4, "count": [30]},
    "observation.images.top": {"min": [[[0.0]]]*3, "max": [[[1.0]]]*3, "mean": [[[0.5]]]*3, "std": [[[0.2]]]*3, "count": [30]},
    "observation.images.wrist": {"min": [[[0.0]]]*3, "max": [[[1.0]]]*3, "mean": [[[0.5]]]*3, "std": [[[0.2]]]*3, "count": [30]},
}
(root / "meta/stats.json").write_text(json.dumps(stale, indent=2), encoding="utf-8")

# Add mergeable per-episode video stats ONLY for observation.images.top (NOT wrist) to test both branches!
ep_p = root / "meta/episodes/chunk-000/file-000.parquet"
ep_df = pd.read_parquet(ep_p)
ep_df["stats/observation.images.top/min"] = [[[[0.1]], [[0.2]], [[0.3]]], [[[0.0]], [[0.1]], [[0.2]]], [[[0.2]], [[0.3]], [[0.4]]]]
ep_df["stats/observation.images.top/max"] = [[[[0.8]], [[0.9]], [[1.0]]], [[[0.9]], [[0.9]], [[0.9]]], [[[0.7]], [[0.8]], [[0.9]]]]
ep_df["stats/observation.images.top/mean"] = [[[[0.4]], [[0.5]], [[0.6]]], [[[0.9]], [[0.9]], [[0.9]]], [[[0.6]], [[0.7]], [[0.8]]]]
ep_df["stats/observation.images.top/std"] = [[[[0.1]], [[0.1]], [[0.1]]], [[[0.0]], [[0.0]], [[0.0]]], [[[0.1]], [[0.1]], [[0.1]]]]
ep_df["stats/observation.images.top/count"] = [[10], [10], [10]]
ep_df.to_parquet(ep_p)
""",
        str(src),
    )

    # 1. Forbidden recipe key resample_fps MUST fail
    bad_resample = tmp_path / "bad_resample.toml"
    bad_resample.write_text("resample_fps = 30\n", encoding="utf-8")
    r_bad_key = subprocess.run([str(BIN_ADAPTER), "inspect", str(src), "--recipe", str(bad_resample), "--strict"], capture_output=True, text=True)
    assert r_bad_key.returncode != 0
    assert "resample_fps" in r_bad_key.stderr

    # Obtain canonical source_fingerprint from inspect --json
    ins_src = json.loads(subprocess.check_output([str(BIN_ADAPTER), "inspect", str(src), "--json"], text=True))
    src_fp = ins_src["source_fingerprint"]
    assert len(src_fp) == 64

    # 2. Wrong source_fingerprint in [drop_episodes] MUST fail
    bad_fp_recipe = tmp_path / "bad_fp.toml"
    bad_fp_recipe.write_text(
        '[drop_episodes]\n'
        f'source_fingerprint = "{"0" * 64}"\n'
        'episode_indices = [1]\n'
        'reason = "corrupted episode 1"\n',
        encoding="utf-8",
    )
    r_bad_fp = subprocess.run([str(BIN_ADAPTER), "inspect", str(src), "--recipe", str(bad_fp_recipe), "--strict"], capture_output=True, text=True)
    assert r_bad_fp.returncode != 0
    assert "source_fingerprint mismatch" in r_bad_fp.stdout

    # 3. Missing episode_index in [drop_episodes] MUST fail
    bad_id_recipe = tmp_path / "bad_id.toml"
    bad_id_recipe.write_text(
        '[drop_episodes]\n'
        f'source_fingerprint = "{src_fp}"\n'
        'episode_indices = [99]\n'
        'reason = "non-existent episode"\n',
        encoding="utf-8",
    )
    r_bad_id = subprocess.run([str(BIN_ADAPTER), "inspect", str(src), "--recipe", str(bad_id_recipe), "--strict"], capture_output=True, text=True)
    assert r_bad_id.returncode != 0
    assert "not found" in r_bad_id.stdout

    # 4. Valid [drop_episodes] dropping episode 1 under --meta-only -> exact FP64 stats rebuild + seal + mapping
    good_recipe = tmp_path / "drop_ep1.toml"
    good_recipe.write_text(
        '[drop_episodes]\n'
        f'source_fingerprint = "{src_fp}"\n'
        'episode_indices = [1]\n'
        'reason = "bad sensor spike in ep 1"\n',
        encoding="utf-8",
    )
    out_meta = tmp_path / "out_v3_drop_meta"
    subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(src), "--output", str(out_meta), "--meta-only", "--recipe", str(good_recipe)],
        check=True,
    )

    info_m = json.loads((out_meta / "meta/info.json").read_text(encoding="utf-8"))
    assert info_m["total_episodes"] == 2
    assert info_m["total_frames"] == 20
    # Dropped episode's video shard must NOT be copied to output
    assert not (out_meta / "videos/observation.images.top/chunk-000/file-001.mp4").exists()

    # Check kept/dropped episode mapping & seal
    marker_m = json.loads((out_meta / ".lingbot_adapted.json").read_text(encoding="utf-8"))
    assert marker_m["dropped_episodes"] == 1
    assert marker_m["episode_mapping"]["kept"] == [
        {"old_episode_index": 0, "new_episode_index": 0},
        {"old_episode_index": 2, "new_episode_index": 1},
    ]
    assert marker_m["episode_mapping"]["dropped"] == [
        {"old_episode_index": 1, "reason": "recipe.drop_episodes: bad sensor spike in ep 1"}
    ]
    ver_m = ds_seal.verify_dataset_seal(out_meta)
    assert ver_m["F"] == marker_m["output_F"]

    # Assert rebuilt meta/stats.json matches independent FP64 computation on kept Parquets!
    rebuilt_stats = json.loads((out_meta / "meta/stats.json").read_text(encoding="utf-8"))
    expected_stats = _compute_independent_fp64_stats(
        out_meta,
        ["observation.state", "observation.state.gripper", "action", "timestamp", "frame_index", "episode_index", "index", "task_index"],
    )
    for col, exp in expected_stats.items():
        assert col in rebuilt_stats, f"Missing rebuilt stats column {col}"
        got = rebuilt_stats[col]
        assert got["count"] == exp["count"] == [20]
        for metric in ("min", "max", "mean", "std", "q01", "q02", "q98", "q99"):
            assert len(got[metric]) == len(exp[metric])
            for g_v, e_v in zip(got[metric], exp[metric]):
                assert abs(g_v - e_v) < 1e-12, f"{col}.{metric}: got={g_v} expected={e_v}"
    # Constant dim 3 MUST have strict 0.0 std!
    assert rebuilt_stats["observation.state"]["std"][3] == 0.0

    # Video pixel stats: top (had mergeable per-episode stats & untouched video) merged over kept eps 0 & 2 ONLY!
    assert "observation.images.top" in rebuilt_stats
    top_vs = rebuilt_stats["observation.images.top"]
    assert top_vs["count"] == [20]
    assert abs(top_vs["mean"][0][0][0] - 0.5) < 1e-12  # mean of 0.4 and 0.6 (ep 1 had 0.9 and was dropped!)
    # wrist had NO per-episode stats -> stale global video stats MUST NOT be reused!
    assert "observation.images.wrist" not in rebuilt_stats

    # 5. Reuse works when unchanged, and INVALIDATES immediately when recipe changes!
    r_skip = subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(src), "--output", str(out_meta), "--meta-only", "--recipe", str(good_recipe)],
        capture_output=True, text=True, check=True,
    )
    assert "[SKIP]" in r_skip.stdout

    changed_recipe = tmp_path / "drop_ep1_changed.toml"
    changed_recipe.write_text(
        'override_task = "pick up the blue cube"\n'
        '[drop_episodes]\n'
        f'source_fingerprint = "{src_fp}"\n'
        'episode_indices = [1]\n'
        'reason = "bad sensor spike in ep 1"\n',
        encoding="utf-8",
    )
    r_rerun = subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(src), "--output", str(out_meta), "--meta-only", "--recipe", str(changed_recipe)],
        capture_output=True, text=True, check=True,
    )
    assert "[SKIP]" not in r_rerun.stdout
    assert "[DONE]" in r_rerun.stdout
    pq_changed = _inspect_parquet_and_tasks(out_meta)
    assert pq_changed["tasks_index"] == ["pick up the blue cube"]
    marker_m2 = json.loads((out_meta / ".lingbot_adapted.json").read_text(encoding="utf-8"))
    assert marker_m2["effective_options_digest"] != marker_m["effective_options_digest"]
    assert marker_m2["output_F"] != marker_m["output_F"]
    assert ds_seal.verify_dataset_seal(out_meta)["F"] == marker_m2["output_F"]

    # 6. drop_orphans under --in-place --meta-only ALSO rebuilds FP64 meta/stats.json (never reuses stale stats)
    v3_orph = _create_v30_fixture(tmp_path / "v30_orph_meta_fp64", num_episodes=2, frames_per_ep=10, fps=10, bframes=0, missing_second_shard_video=True)
    subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(v3_orph), "--in-place", "--meta-only", "--drop-orphans", "--max-orphan-ratio", "0.6"],
        check=True,
    )
    orph_stats = json.loads((v3_orph / "meta/stats.json").read_text(encoding="utf-8"))
    orph_expected = _compute_independent_fp64_stats(v3_orph, ["observation.state", "action", "timestamp"])
    for col, exp in orph_expected.items():
        assert orph_stats[col]["count"] == [10]
        for metric in ("min", "max", "mean", "std", "q01", "q02", "q98", "q99"):
            for g_v, e_v in zip(orph_stats[col][metric], exp[metric]):
                assert abs(g_v - e_v) < 1e-12
    assert "observation.images.wrist" not in orph_stats  # stale global video stats dropped
    assert ds_seal.verify_dataset_seal(v3_orph)["ok"] is True


def test_v30_tier1_adjust_renames_and_inplace_reuse_invalidation(tmp_path: Path) -> None:
    """Verify v3.0 Tier-1 video tail repair, --meta-only guard, 1-to-1 renames, and in-place reuse invalidation."""
    src = _create_v30_fixture(tmp_path / "v30_tier1", num_episodes=2, frames_per_ep=10, fps=10, bframes=0)
    # Ep 0 top video: Δ=+1 (11 frames); Ep 1 top video: Δ=-2 (8 frames)
    _make_mp4(src / "videos/observation.images.top/chunk-000/file-000.mp4", frames=11, fps=10, bframes=0)
    _make_mp4(src / "videos/observation.images.top/chunk-000/file-001.mp4", frames=8, fps=10, bframes=0)

    # --meta-only MUST reject Tier-1 adjustments cleanly without mutating source
    r_mo = subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(src), "--in-place", "--meta-only"],
        capture_output=True, text=True,
    )
    assert r_mo.returncode != 0
    assert "Tier-1" in r_mo.stderr

    # Full normalize --output with explicit 1-to-1 camera & column renames succeeds
    ren_recipe = tmp_path / "rename.toml"
    ren_recipe.write_text(
        '[rename_cameras]\n'
        '"observation.images.top" = "observation.images.head"\n'
        '[rename_columns]\n'
        '"observation.state.gripper" = "observation.gripper"\n',
        encoding="utf-8",
    )
    out_dir = tmp_path / "v30_tier1_out"
    r_ok = subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(src), "--output", str(out_dir), "--gpus", "none", "--recipe", str(ren_recipe)],
        capture_output=True, text=True, check=True,
    )
    assert "[WARN][Tier-1 clock adjust]" in r_ok.stdout
    assert (out_dir / "videos/observation.images.head/chunk-000/file-000.mp4").is_file()
    assert int(_ffprobe_bframes_and_tb(out_dir / "videos/observation.images.head/chunk-000/file-000.mp4")["nb_frames"]) == 10
    assert int(_ffprobe_bframes_and_tb(out_dir / "videos/observation.images.head/chunk-000/file-001.mp4")["nb_frames"]) == 10
    pq_info = _inspect_parquet_and_tasks(out_dir)
    assert "observation.gripper" in pq_info["pq_cols"]
    assert "observation.state.gripper" not in pq_info["pq_cols"]
    marker = json.loads((out_dir / ".lingbot_adapted.json").read_text(encoding="utf-8"))
    assert marker["max_frame_delta"] == 2
    assert len(marker["adjusted_episodes"]) == 2
    assert ds_seal.verify_dataset_seal(out_dir)["F"] == marker["output_F"]

    # In-place re-run on already normalized v3.0 dataset:
    # 1) Same recipe -> [SKIP]
    inpl = tmp_path / "v30_inplace_reuse"
    shutil.copytree(out_dir, inpl)
    r_plain = subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(inpl), "--in-place", "--meta-only"],
        capture_output=True, text=True, check=True,
    )
    # Different options (no rename recipe + meta_only=True) -> MUST NOT skip!
    assert "[SKIP]" not in r_plain.stdout
    assert "[DONE]" in r_plain.stdout

    # Repeat exact same --in-place --meta-only -> MUST [SKIP]
    r_skip = subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(inpl), "--in-place", "--meta-only"],
        capture_output=True, text=True, check=True,
    )
    assert "[SKIP]" in r_skip.stdout

    # Mutate task recipe -> MUST NOT skip
    r2_file = tmp_path / "inplace_r2.toml"
    r2_file.write_text('override_task = "updated inplace task"\n', encoding="utf-8")
    r_inv = subprocess.run(
        [str(BIN_ADAPTER), "normalize", str(inpl), "--in-place", "--meta-only", "--recipe", str(r2_file)],
        capture_output=True, text=True, check=True,
    )
    assert "[SKIP]" not in r_inv.stdout
    assert _inspect_parquet_and_tasks(inpl)["tasks_index"] == ["updated inplace task"]
    assert ds_seal.verify_dataset_seal(inpl)["ok"] is True



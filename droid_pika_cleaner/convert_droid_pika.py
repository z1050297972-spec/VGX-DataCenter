#!/usr/bin/env python3
"""Reusable converter and verifier for droid_100_clean and pika_grab_tube_v30_lingbot.

CPU/disk-only, low-RAM (< 500 MB peak):
  - Task A (droid): Filters out empty-task episodes (task_index=5) from /mnt/dataset1/droid_100,
    re-indexes episode_index/index/task_index, trims & re-encodes the 3 AV1 videos into exact-frame
    H.264 CFR (bf=0, g=2, crf=20, 15fps, timescale=15360, +faststart) with 0.0000s timestamp drift,
    and writes valid LeRobot v3.0 metadata & stats to /mnt/dataset1/droid_100_clean.
  - Task B (pika): Drops the 2 embedded 16-bit TIFF depth columns from /mnt/dataset1/pika_grab_tube_v30,
    converts column-major 6D rotations to canonicalized unit quaternions xyzw (w >= 0) producing 16D
    float32 observation.state & action, hardlinks the 4 RGB H.264 MP4s unchanged, and writes valid
    LeRobot v3.0 metadata & stats to /mnt/dataset1/pika_grab_tube_v30_lingbot.
  - Verification (--verify): Runs end-to-end lingbot-vla-v2 VLADataset + FeatureTransform + Normalizer
    + pad_and_concat + unapply across first, middle, and last episodes of both datasets.
"""

from __future__ import annotations

import argparse
import copy
import errno
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

# Strictly CPU-only (GPUs reserved by sibling agents)
os.environ["CUDA_VISIBLE_DEVICES"] = ""

import av
import datasets
import numpy as np
import pandas as pd
import pyarrow.parquet as pq
import torch
import yaml
from lerobot.datasets.compute_stats import (
    aggregate_feature_stats,
    aggregate_stats,
    get_feature_stats,
)
from lerobot.datasets.lerobot_dataset import LeRobotDatasetMetadata
from lerobot.datasets.utils import (
    get_hf_features_from_features,
    load_stats,
    write_info,
    write_stats,
    write_tasks,
)
from scipy.spatial.transform import Rotation


DROID_VIDEO_KEYS = [
    "observation.images.exterior_image_1_left",
    "observation.images.exterior_image_2_left",
    "observation.images.wrist_image_left",
]

PIKA_VIDEO_KEYS = [
    "observation.images.pikaDepthCamera_l",
    "observation.images.pikaDepthCamera_r",
    "observation.images.pikaFisheyeCamera_l",
    "observation.images.pikaFisheyeCamera_r",
]

PIKA_DEPTH_KEYS = [
    "observation.depths.pikaDepthCamera_l",
    "observation.depths.pikaDepthCamera_r",
]

PIKA_16D_NAMES = [
    "localization.pose.pika_l.x",
    "localization.pose.pika_l.y",
    "localization.pose.pika_l.z",
    "localization.pose.pika_l.qx",
    "localization.pose.pika_l.qy",
    "localization.pose.pika_l.qz",
    "localization.pose.pika_l.qw",
    "localization.pose.pika_l.gripper_angle_rad",
    "localization.pose.pika_r.x",
    "localization.pose.pika_r.y",
    "localization.pose.pika_r.z",
    "localization.pose.pika_r.qx",
    "localization.pose.pika_r.qy",
    "localization.pose.pika_r.qz",
    "localization.pose.pika_r.qw",
    "localization.pose.pika_r.gripper_angle_rad",
]


def _features_with_tuple_shapes(features: dict) -> dict:
    """Convert JSON list shapes to tuples so lerobot get_hf_features_from_features treats (1,) as scalar."""
    out = copy.deepcopy(features)
    for ft in out.values():
        if "shape" in ft and isinstance(ft["shape"], list):
            ft["shape"] = tuple(ft["shape"])
    return out


def _basic_feature_stats(arr: np.ndarray) -> dict[str, np.ndarray]:
    """Compute LeRobot v3.0 basic stats (min, max, mean, std, count) matching droid_100 schema."""
    n = int(arr.shape[0])
    if arr.ndim == 1:
        arr_f = arr.astype(np.float64)
        min_v = np.array([arr.min()], dtype=arr.dtype)
        max_v = np.array([arr.max()], dtype=arr.dtype)
        mean_v = np.array([arr_f.mean()], dtype=np.float64)
        std_v = np.array([arr_f.std()], dtype=np.float64)
    else:
        arr_f = arr.astype(np.float64)
        min_v = arr.min(axis=0).astype(np.float64)
        max_v = arr.max(axis=0).astype(np.float64)
        mean_v = arr_f.mean(axis=0).astype(np.float64)
        std_v = arr_f.std(axis=0).astype(np.float64)
    return {
        "min": min_v,
        "max": max_v,
        "mean": mean_v,
        "std": std_v,
        "count": np.array([n], dtype=np.int64),
    }


def _probe_video(video_path: Path, count_frames: bool = True) -> dict:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
    ]
    if count_frames:
        cmd.append("-count_frames")
    cmd += [
        "-show_entries",
        "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,time_base,nb_frames,nb_read_frames,has_b_frames,pix_fmt,duration",
        "-of",
        "json",
        str(video_path),
    ]
    raw = subprocess.check_output(cmd, text=True)
    return json.loads(raw)["streams"][0]


def _reencode_droid_video(
    src_mp4: Path,
    dst_mp4: Path,
    keep_mask: np.ndarray,
    expected_src_frames: int,
    expected_dst_frames: int,
    fps: int = 15,
    threads: int = 4,
) -> dict:
    """Decode AV1 source sequentially and pipe exact kept yuv420p frames to libx264."""
    dst_mp4.parent.mkdir(parents=True, exist_ok=True)
    tmp_mp4 = dst_mp4.with_suffix(".tmp.mp4")
    if tmp_mp4.exists():
        tmp_mp4.unlink()

    with av.open(str(src_mp4)) as container:
        stream = container.streams.video[0]
        width, height = stream.width, stream.height
        expected_bytes = width * height * 3 // 2

        cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "yuv420p",
            "-s",
            f"{width}x{height}",
            "-r",
            str(fps),
            "-i",
            "pipe:0",
            "-c:v",
            "libx264",
            "-threads",
            str(threads),
            "-crf",
            "20",
            "-bf",
            "0",
            "-g",
            "2",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(fps),
            "-fps_mode",
            "cfr",
            "-video_track_timescale",
            "15360",
            "-movflags",
            "+faststart",
            "-an",
            str(tmp_mp4),
        ]
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
        assert proc.stdin is not None

        src_count = 0
        kept_count = 0
        sample_ref_frames: dict[int, np.ndarray] = {}
        sample_dst_indices = {0, expected_dst_frames // 2, expected_dst_frames - 1}

        try:
            for idx, frame in enumerate(container.decode(video=0)):
                assert abs(frame.time - idx / float(fps)) < 1e-4, (
                    f"Source PTS drift at frame {idx}: {frame.time} vs {idx / float(fps)}"
                )
                if keep_mask[idx]:
                    yuv = frame.to_ndarray(format="yuv420p")
                    raw_bytes = yuv.tobytes()
                    assert len(raw_bytes) == expected_bytes
                    proc.stdin.write(raw_bytes)
                    if kept_count in sample_dst_indices:
                        sample_ref_frames[kept_count] = frame.to_ndarray(format="rgb24")
                    kept_count += 1
                src_count += 1
        finally:
            proc.stdin.close()

        stderr_bytes = proc.stderr.read() if proc.stderr is not None else b""
        ret = proc.wait()
        if ret != 0:
            raise RuntimeError(f"ffmpeg failed ({ret}) for {dst_mp4}: {stderr_bytes.decode(errors='replace')}")

    assert src_count == expected_src_frames, f"{src_mp4}: decoded {src_count} != {expected_src_frames}"
    assert kept_count == expected_dst_frames, f"{dst_mp4}: wrote {kept_count} != {expected_dst_frames}"
    tmp_mp4.replace(dst_mp4)

    # Verify probe metadata and exact per-frame PTS drift == 0.0000s
    info = _probe_video(dst_mp4, count_frames=True)
    assert info["codec_name"] == "h264", f"Bad codec: {info}"
    assert int(info["nb_frames"]) == expected_dst_frames, f"Bad nb_frames: {info}"
    assert int(info["nb_read_frames"]) == expected_dst_frames, f"Bad nb_read_frames: {info}"
    assert int(info["has_b_frames"]) == 0, f"B-frames present: {info}"
    assert info["pix_fmt"] == "yuv420p", f"Bad pix_fmt: {info}"
    assert info["r_frame_rate"] == f"{fps}/1", f"Bad r_frame_rate: {info}"
    assert info["time_base"] == "1/15360", f"Bad time_base: {info}"

    max_pts_err = 0.0
    max_pixel_mae = 0.0
    with av.open(str(dst_mp4)) as out_c:
        out_n = 0
        for k, f in enumerate(out_c.decode(video=0)):
            err = abs(f.time - k / float(fps))
            if err > max_pts_err:
                max_pts_err = err
            if k in sample_ref_frames:
                got = f.to_ndarray(format="rgb24").astype(np.float32)
                ref = sample_ref_frames[k].astype(np.float32)
                mae = float(np.mean(np.abs(got - ref)))
                if mae > max_pixel_mae:
                    max_pixel_mae = mae
            out_n += 1
    assert out_n == expected_dst_frames, f"Decoded {out_n} != {expected_dst_frames}"
    assert max_pts_err < 1e-6, f"PTS drift {max_pts_err} >= 1e-6 for {dst_mp4}"
    assert max_pixel_mae < 8.0, f"Sampled frame mismatch MAE={max_pixel_mae:.2f} for {dst_mp4}"
    info["max_pts_err_s"] = max_pts_err
    info["sample_rgb_mae"] = max_pixel_mae
    return info


def convert_droid(src: Path, dst: Path, threads: int = 4) -> dict:
    """Task A: Filter empty-task episodes from droid_100 and re-encode H.264 CFR videos."""
    print(f"\n=== [Task A] Converting {src} -> {dst} ===", flush=True)
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)

    src_info = json.loads((src / "meta/info.json").read_text(encoding="utf-8"))
    fps = int(src_info["fps"])
    assert fps == 15

    # 1. Filter tasks (remove empty string "")
    src_tasks_df = pd.read_parquet(src / "meta/tasks.parquet")
    old_idx_to_task = {int(row["task_index"]): str(task_str) for task_str, row in src_tasks_df.iterrows()}
    kept_old_task_indices = [k for k in sorted(old_idx_to_task) if old_idx_to_task[k].strip() != ""]
    old_to_new_tidx = {old_k: new_k for new_k, old_k in enumerate(kept_old_task_indices)}
    new_task_strings = [old_idx_to_task[old_k] for old_k in kept_old_task_indices]
    assert len(new_task_strings) == 46, f"Expected 46 non-empty tasks, got {len(new_task_strings)}"

    new_tasks_df = pd.DataFrame(
        {"task_index": np.arange(len(new_task_strings), dtype=np.int64)},
        index=pd.Index(new_task_strings),
    )
    write_tasks(new_tasks_df, dst)

    # 2. Load source episodes & data, select kept episodes
    src_ep_rows = pq.read_table(src / "meta/episodes/chunk-000/file-000.parquet").to_pylist()
    src_data_tbl = pq.read_table(src / "data/chunk-000/file-000.parquet")
    src_data_df = src_data_tbl.to_pandas()
    src_total_frames = len(src_data_df)
    assert src_total_frames == int(src_info["total_frames"]) == 32212

    keep_mask = np.zeros(src_total_frames, dtype=bool)
    kept_ep_rows = []
    for row in src_ep_rows:
        ep_tasks = [str(t) for t in row["tasks"]]
        if all(t.strip() == "" for t in ep_tasks):
            continue
        assert len(ep_tasks) == 1 and ep_tasks[0].strip() != ""
        d_from = int(row["dataset_from_index"])
        d_to = int(row["dataset_to_index"])
        length = int(row["length"])
        assert d_to - d_from == length
        keep_mask[d_from:d_to] = True
        kept_ep_rows.append(row)

    n_kept_eps = len(kept_ep_rows)
    n_kept_frames = int(keep_mask.sum())
    assert n_kept_eps == 46, f"Expected 46 kept episodes, got {n_kept_eps}"
    assert n_kept_frames == 15898, f"Expected 15898 kept frames, got {n_kept_frames}"
    print(f"  Kept {n_kept_eps}/100 episodes ({n_kept_frames}/{src_total_frames} frames), {len(new_task_strings)}/47 tasks.", flush=True)

    # 3. Build re-indexed data arrays and per-episode metadata + stats
    out_states = np.empty((n_kept_frames, 7), dtype=np.float32)
    out_actions = np.empty((n_kept_frames, 7), dtype=np.float32)
    out_ts = np.empty(n_kept_frames, dtype=np.float32)
    out_ep_idx = np.empty(n_kept_frames, dtype=np.int64)
    out_frame_idx = np.empty(n_kept_frames, dtype=np.int64)
    out_reward = np.empty(n_kept_frames, dtype=np.float32)
    out_done = np.empty(n_kept_frames, dtype=bool)
    out_index = np.arange(n_kept_frames, dtype=np.int64)
    out_task_idx = np.empty(n_kept_frames, dtype=np.int64)

    ep_records: list[dict] = []
    ep_stats_list: list[dict] = []
    cursor = 0

    for new_ep, row in enumerate(kept_ep_rows):
        old_from = int(row["dataset_from_index"])
        old_to = int(row["dataset_to_index"])
        length = int(row["length"])
        new_from = cursor
        new_to = cursor + length
        cursor = new_to

        sub = src_data_df.iloc[old_from:old_to]
        st = np.vstack(sub["observation.state"].values).astype(np.float32)
        ac = np.vstack(sub["action"].values).astype(np.float32)
        fidx = np.arange(length, dtype=np.int64)
        ts = (fidx.astype(np.float64) / float(fps)).astype(np.float32)
        assert np.max(np.abs(ts - sub["timestamp"].values.astype(np.float32))) < 1e-5
        rew = sub["next.reward"].values.astype(np.float32)
        dn = sub["next.done"].values.astype(bool)
        old_tidxs = sub["task_index"].values.astype(np.int64)
        uniq_old_tidx = np.unique(old_tidxs)
        assert len(uniq_old_tidx) == 1 and int(uniq_old_tidx[0]) in old_to_new_tidx
        new_tidx = old_to_new_tidx[int(uniq_old_tidx[0])]
        task_str = new_task_strings[new_tidx]
        assert list(row["tasks"]) == [task_str]

        out_states[new_from:new_to] = st
        out_actions[new_from:new_to] = ac
        out_ts[new_from:new_to] = ts
        out_ep_idx[new_from:new_to] = new_ep
        out_frame_idx[new_from:new_to] = fidx
        out_reward[new_from:new_to] = rew
        out_done[new_from:new_to] = dn
        out_task_idx[new_from:new_to] = new_tidx

        ep_idx_arr = np.full(length, new_ep, dtype=np.int64)
        idx_arr = np.arange(new_from, new_to, dtype=np.int64)
        tidx_arr = np.full(length, new_tidx, dtype=np.int64)

        ep_stats: dict[str, dict[str, np.ndarray]] = {}
        # Preserve original per-episode video stats for kept episodes (same exact frames)
        for vkey in DROID_VIDEO_KEYS:
            ep_stats[vkey] = {
                "min": np.asarray(row[f"stats/{vkey}/min"], dtype=np.float64).reshape(3, 1, 1),
                "max": np.asarray(row[f"stats/{vkey}/max"], dtype=np.float64).reshape(3, 1, 1),
                "mean": np.asarray(row[f"stats/{vkey}/mean"], dtype=np.float64).reshape(3, 1, 1),
                "std": np.asarray(row[f"stats/{vkey}/std"], dtype=np.float64).reshape(3, 1, 1),
                "count": np.asarray(row[f"stats/{vkey}/count"], dtype=np.int64).reshape(1),
            }
        # Recompute exact per-episode tabular stats
        ep_stats["observation.state"] = _basic_feature_stats(st)
        ep_stats["action"] = _basic_feature_stats(ac)
        ep_stats["timestamp"] = _basic_feature_stats(ts)
        ep_stats["episode_index"] = _basic_feature_stats(ep_idx_arr)
        ep_stats["frame_index"] = _basic_feature_stats(fidx)
        ep_stats["next.reward"] = _basic_feature_stats(rew)
        ep_stats["next.done"] = _basic_feature_stats(dn)
        ep_stats["index"] = _basic_feature_stats(idx_arr)
        ep_stats["task_index"] = _basic_feature_stats(tidx_arr)
        ep_stats_list.append(ep_stats)

        rec: dict = {
            "episode_index": new_ep,
            "data/chunk_index": 0,
            "data/file_index": 0,
            "dataset_from_index": new_from,
            "dataset_to_index": new_to,
        }
        from_ts = float(new_from) / float(fps)
        to_ts = float(new_to) / float(fps)
        for vkey in DROID_VIDEO_KEYS:
            rec[f"videos/{vkey}/chunk_index"] = 0
            rec[f"videos/{vkey}/file_index"] = 0
            rec[f"videos/{vkey}/from_timestamp"] = from_ts
            rec[f"videos/{vkey}/to_timestamp"] = to_ts
        rec["tasks"] = [task_str]
        rec["length"] = length
        for fkey, fstat in ep_stats.items():
            for skey, sval in fstat.items():
                rec[f"stats/{fkey}/{skey}"] = sval.tolist()
        rec["meta/episodes/chunk_index"] = 0
        rec["meta/episodes/file_index"] = 0
        ep_records.append(rec)

    assert cursor == n_kept_frames
    assert np.isfinite(out_states).all() and np.isfinite(out_actions).all()

    # 4. Update & write meta/info.json
    new_info = copy.deepcopy(src_info)
    new_info["total_episodes"] = n_kept_eps
    new_info["total_frames"] = n_kept_frames
    new_info["total_tasks"] = len(new_task_strings)
    new_info["splits"] = {"train": f"0:{n_kept_eps}"}
    for vkey in DROID_VIDEO_KEYS:
        vinfo = new_info["features"][vkey].setdefault("video_info", {})
        vinfo["video.fps"] = float(fps)
        vinfo["video.codec"] = "h264"
        vinfo["video.pix_fmt"] = "yuv420p"
        vinfo["video.is_depth_map"] = False
        vinfo["has_audio"] = False
    write_info(new_info, dst)

    # 5. Write data/chunk-000/file-000.parquet with matching HF features schema
    hf_features = get_hf_features_from_features(_features_with_tuple_shapes(new_info["features"]))
    data_dict = {
        "observation.state": out_states,
        "action": out_actions,
        "timestamp": out_ts,
        "episode_index": out_ep_idx,
        "frame_index": out_frame_idx,
        "next.reward": out_reward,
        "next.done": out_done,
        "index": out_index,
        "task_index": out_task_idx,
    }
    data_path = dst / "data/chunk-000/file-000.parquet"
    data_path.parent.mkdir(parents=True, exist_ok=True)
    datasets.Dataset.from_dict(data_dict, features=hf_features).to_parquet(str(data_path))

    # 6. Write meta/episodes/chunk-000/file-000.parquet and meta/stats.json
    ep_ds = datasets.Dataset.from_list(ep_records)
    ep_path = dst / "meta/episodes/chunk-000/file-000.parquet"
    ep_path.parent.mkdir(parents=True, exist_ok=True)
    ep_ds.to_parquet(str(ep_path))

    agg_stats = aggregate_stats(ep_stats_list)
    write_stats(agg_stats, dst)

    # 7. Trim & re-encode all 3 videos
    video_reports = {}
    for vkey in DROID_VIDEO_KEYS:
        src_mp4 = src / "videos" / vkey / "chunk-000/file-000.mp4"
        dst_mp4 = dst / "videos" / vkey / "chunk-000/file-000.mp4"
        print(f"  Re-encoding {vkey} -> H.264 CFR 15fps ({n_kept_frames} frames)...", flush=True)
        rep = _reencode_droid_video(
            src_mp4,
            dst_mp4,
            keep_mask=keep_mask,
            expected_src_frames=src_total_frames,
            expected_dst_frames=n_kept_frames,
            fps=fps,
            threads=threads,
        )
        video_reports[vkey] = rep
        print(
            f"    OK: codec={rep['codec_name']} frames={rep['nb_frames']} bf={rep['has_b_frames']} "
            f"max_pts_err={rep['max_pts_err_s']:.9f}s sample_rgb_mae={rep['sample_rgb_mae']:.2f}",
            flush=True,
        )

    # Sanity-check via LeRobotDatasetMetadata
    meta = LeRobotDatasetMetadata(repo_id=dst.name, root=dst)
    assert meta.total_episodes == 46 and meta.total_frames == 15898 and len(meta.tasks) == 46
    for i in range(len(meta.tasks)):
        assert str(meta.tasks.iloc[i].name).strip() != ""
        assert int(meta.tasks.iloc[i]["task_index"]) == i

    return {
        "episodes": n_kept_eps,
        "frames": n_kept_frames,
        "tasks": len(new_task_strings),
        "videos": video_reports,
    }


def rot6d_colmajor_to_quat_xyzw(rot6d: np.ndarray) -> tuple[np.ndarray, float, float, float]:
    """Convert column-major 6D rotation [r00,r10,r20,r01,r11,r21] to canonical unit quat xyzw (w>=0).

    Returns (quat_f32, max_det_err, max_norm_err, max_roundtrip_R_err).
    """
    r6 = np.asarray(rot6d, dtype=np.float64)
    assert r6.ndim == 2 and r6.shape[1] == 6, f"Expected (N, 6), got {r6.shape}"
    assert np.isfinite(r6).all(), "Non-finite values in 6D rotation input"

    c0 = r6[:, 0:3]
    c0_norm = np.linalg.norm(c0, axis=-1, keepdims=True)
    assert np.all(c0_norm > 1e-6), "Degenerate first rotation column"
    b1 = c0 / c0_norm

    c1 = r6[:, 3:6]
    b2 = c1 - np.sum(b1 * c1, axis=-1, keepdims=True) * b1
    b2_norm = np.linalg.norm(b2, axis=-1, keepdims=True)
    assert np.all(b2_norm > 1e-6), "Degenerate second rotation column"
    b2 = b2 / b2_norm

    b3 = np.cross(b1, b2)
    # Column-major: columns are b1, b2, b3 -> R[:, i, j] = r_{ij}
    R = np.stack([b1, b2, b3], axis=-1)

    dets = np.linalg.det(R)
    max_det_err = float(np.max(np.abs(dets - 1.0)))
    assert max_det_err < 1e-5, f"Rotation det error too large: {max_det_err}"
    ortho_err = float(np.max(np.abs(R @ np.swapaxes(R, -1, -2) - np.eye(3))))
    assert ortho_err < 1e-5, f"Rotation orthogonality error too large: {ortho_err}"

    q64 = Rotation.from_matrix(R).as_quat(canonical=True)  # xyzw, canonical w >= 0
    neg = q64[:, 3] < 0.0
    if np.any(neg):
        q64[neg] *= -1.0
    q64 = q64 / np.linalg.norm(q64, axis=-1, keepdims=True)

    q32 = q64.astype(np.float32)
    q32 = np.where(q32 == 0.0, np.float32(0.0), q32)  # canonicalize -0.0 -> +0.0
    assert np.isfinite(q32).all(), "Non-finite values in output quaternion"
    assert bool(np.all(q32[:, 3] >= 0.0)), f"Negative w found: min={q32[:, 3].min()}"

    norms = np.linalg.norm(q32.astype(np.float64), axis=-1)
    max_norm_err = float(np.max(np.abs(norms - 1.0)))
    assert max_norm_err < 1e-5, f"Quaternion norm error too large: {max_norm_err}"

    R_rt = Rotation.from_quat(q32.astype(np.float64)).as_matrix()
    max_rt_err = float(np.max(np.abs(R_rt - R)))
    assert max_rt_err < 1e-5, f"Quaternion roundtrip rotation error too large: {max_rt_err}"
    return q32, max_det_err, max_norm_err, max_rt_err


def pose20_to_pose16(arr20: np.ndarray) -> tuple[np.ndarray, dict]:
    """Convert Pika 20D [L_xyz, L_rot6d, L_grip, R_xyz, R_rot6d, R_grip] -> 16D with xyzw quaternions."""
    assert arr20.ndim == 2 and arr20.shape[1] == 20
    assert np.isfinite(arr20).all()
    l_xyz = arr20[:, 0:3].astype(np.float32)
    l_q, l_det, l_nrm, l_rt = rot6d_colmajor_to_quat_xyzw(arr20[:, 3:9])
    l_grip = arr20[:, 9:10].astype(np.float32)

    r_xyz = arr20[:, 10:13].astype(np.float32)
    r_q, r_det, r_nrm, r_rt = rot6d_colmajor_to_quat_xyzw(arr20[:, 13:19])
    r_grip = arr20[:, 19:20].astype(np.float32)

    arr16 = np.concatenate([l_xyz, l_q, l_grip, r_xyz, r_q, r_grip], axis=-1).astype(np.float32)
    assert arr16.shape == (arr20.shape[0], 16)
    assert np.isfinite(arr16).all()
    metrics = {
        "max_det_err": max(l_det, r_det),
        "max_norm_err": max(l_nrm, r_nrm),
        "max_rt_err": max(l_rt, r_rt),
    }
    return arr16, metrics


def _hardlink_or_copy(src: Path, dst: Path) -> str:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    try:
        os.link(src, dst)
        return "hardlink"
    except OSError as e:
        if e.errno not in {errno.EXDEV, errno.EPERM, errno.EACCES, errno.EOPNOTSUPP}:
            raise
        shutil.copy2(src, dst)
        return "copy"


def convert_pika(src: Path, dst: Path) -> dict:
    """Task B: Drop 4.4 GB depth columns & convert 20D rot6d -> 16D unit quaternion xyzw."""
    print(f"\n=== [Task B] Converting {src} -> {dst} ===", flush=True)
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)

    src_info = json.loads((src / "meta/info.json").read_text(encoding="utf-8"))
    new_info = copy.deepcopy(src_info)
    for dkey in PIKA_DEPTH_KEYS:
        new_info["features"].pop(dkey, None)
    for vec_key in ("observation.state", "action"):
        new_info["features"][vec_key]["dtype"] = "float32"
        new_info["features"][vec_key]["shape"] = [16]
        new_info["features"][vec_key]["names"] = list(PIKA_16D_NAMES)
    write_info(new_info, dst)

    # Copy tasks.parquet unchanged
    (dst / "meta").mkdir(parents=True, exist_ok=True)
    shutil.copy2(src / "meta/tasks.parquet", dst / "meta/tasks.parquet")

    # Convert all data parquets (reading ONLY non-depth columns -> never touches 4.4 GB depth bytes!)
    hf_features = get_hf_features_from_features(_features_with_tuple_shapes(new_info["features"]))
    keep_cols = ["observation.state", "action", "timestamp", "frame_index", "episode_index", "index", "task_index"]
    src_pq_files = sorted((src / "data").glob("*/*.parquet"))
    assert len(src_pq_files) == 20, f"Expected 20 parquet files, got {len(src_pq_files)}"

    ep_state_stats: dict[int, dict[str, np.ndarray]] = {}
    ep_action_stats: dict[int, dict[str, np.ndarray]] = {}
    worst_metrics = {"max_det_err": 0.0, "max_norm_err": 0.0, "max_rt_err": 0.0}
    total_rows = 0

    for src_pq in src_pq_files:
        rel = src_pq.relative_to(src)
        dst_pq = dst / rel
        dst_pq.parent.mkdir(parents=True, exist_ok=True)

        tbl = pq.read_table(src_pq, columns=keep_cols)
        st20 = np.asarray(tbl["observation.state"].to_pylist(), dtype=np.float64)
        ac20 = np.asarray(tbl["action"].to_pylist(), dtype=np.float64)
        ts = tbl["timestamp"].to_numpy(zero_copy_only=False).astype(np.float32)
        fidx = tbl["frame_index"].to_numpy(zero_copy_only=False).astype(np.int64)
        eidx = tbl["episode_index"].to_numpy(zero_copy_only=False).astype(np.int64)
        idx = tbl["index"].to_numpy(zero_copy_only=False).astype(np.int64)
        tidx = tbl["task_index"].to_numpy(zero_copy_only=False).astype(np.int64)

        st16, m_st = pose20_to_pose16(st20)
        ac16, m_ac = pose20_to_pose16(ac20)
        for mk in worst_metrics:
            worst_metrics[mk] = max(worst_metrics[mk], m_st[mk], m_ac[mk])
        assert np.array_equal(st16, ac16), f"Expected same_step state==action in {src_pq}"

        datasets.Dataset.from_dict(
            {
                "observation.state": st16,
                "action": ac16,
                "timestamp": ts,
                "frame_index": fidx,
                "episode_index": eidx,
                "index": idx,
                "task_index": tidx,
            },
            features=hf_features,
        ).to_parquet(str(dst_pq))

        # Per-episode stats (handle single-episode or multi-episode shard cleanly)
        for ep in np.unique(eidx):
            ep_i = int(ep)
            mask = eidx == ep_i
            ep_state_stats[ep_i] = get_feature_stats(st16[mask].astype(np.float64), axis=0, keepdims=False)
            ep_action_stats[ep_i] = get_feature_stats(ac16[mask].astype(np.float64), axis=0, keepdims=False)
        total_rows += len(eidx)

    assert total_rows == int(new_info["total_frames"]) == 12025
    assert len(ep_state_stats) == int(new_info["total_episodes"]) == 20
    print(
        f"  Converted 20 parquets ({total_rows} frames, 20D->16D quat xyzw): "
        f"max_det_err={worst_metrics['max_det_err']:.2e} "
        f"max_norm_err={worst_metrics['max_norm_err']:.2e} "
        f"max_rt_err={worst_metrics['max_rt_err']:.2e}",
        flush=True,
    )

    # Update meta/episodes/chunk-000/file-000.parquet (drop depth stats, update state & action stats)
    src_ep_dict = pq.read_table(src / "meta/episodes/chunk-000/file-000.parquet").to_pydict()
    drop_cols = [
        c for c in src_ep_dict
        if any(c.startswith(f"stats/{dkey}/") for dkey in PIKA_DEPTH_KEYS)
    ]
    assert len(drop_cols) > 0, "Expected depth stat columns in meta/episodes"
    ep_out_dict = {k: v for k, v in src_ep_dict.items() if k not in drop_cols}

    # Replace state & action per-episode stats columns
    ep_order = [int(x) for x in ep_out_dict["episode_index"]]
    for feat_key, stats_map in [("observation.state", ep_state_stats), ("action", ep_action_stats)]:
        stat_names = list(stats_map[ep_order[0]].keys())
        for skey in stat_names:
            col_name = f"stats/{feat_key}/{skey}"
            ep_out_dict[col_name] = [stats_map[ep][skey].tolist() for ep in ep_order]

    ep_dst_path = dst / "meta/episodes/chunk-000/file-000.parquet"
    ep_dst_path.parent.mkdir(parents=True, exist_ok=True)
    datasets.Dataset.from_dict(ep_out_dict).to_parquet(str(ep_dst_path))

    # Update meta/stats.json
    orig_stats = load_stats(src)
    assert orig_stats is not None
    new_stats = {k: v for k, v in orig_stats.items() if k not in PIKA_DEPTH_KEYS}
    new_stats["observation.state"] = aggregate_feature_stats([ep_state_stats[ep] for ep in ep_order])
    new_stats["action"] = aggregate_feature_stats([ep_action_stats[ep] for ep in ep_order])
    for k in ("observation.state", "action"):
        for sk, sv in new_stats[k].items():
            assert np.isfinite(sv).all(), f"Non-finite in stats.json {k}.{sk}"
            if sk == "count":
                assert sv.shape == (1,) and int(sv[0]) == 12025
            else:
                assert sv.shape == (16,), f"Expected shape (16,) for {k}.{sk}, got {sv.shape}"
    write_stats(new_stats, dst)

    # Hardlink (or copy) the 4 RGB MP4s unchanged
    link_modes = {}
    for vkey in PIKA_VIDEO_KEYS:
        src_mp4 = src / "videos" / vkey / "chunk-000/file-000.mp4"
        dst_mp4 = dst / "videos" / vkey / "chunk-000/file-000.mp4"
        mode = _hardlink_or_copy(src_mp4, dst_mp4)
        link_modes[vkey] = mode
    print(f"  Linked 4 RGB MP4s: {link_modes}", flush=True)

    # Sanity-check via LeRobotDatasetMetadata
    meta = LeRobotDatasetMetadata(repo_id=dst.name, root=dst)
    assert meta.total_episodes == 20 and meta.total_frames == 12025 and len(meta.tasks) == 1
    assert all(dkey not in meta.features for dkey in PIKA_DEPTH_KEYS)
    assert tuple(meta.features["observation.state"]["shape"]) == (16,)
    assert tuple(meta.features["action"]["shape"]) == (16,)

    return {
        "episodes": 20,
        "frames": 12025,
        "tasks": 1,
        "quat_metrics": worst_metrics,
        "video_link_modes": link_modes,
    }


def verify_datasets(pretrain_root: Path, repo_root: Path) -> None:
    """End-to-end lingbot-vla-v2 smoke test across first, middle, and last episodes of both datasets."""
    print("\n=== [Verification] End-to-end lingbot-vla-v2 smoke test ===", flush=True)
    sys.path.insert(0, str(repo_root))
    from lingbotvla.data.vla_data.base_dataset import VLADataset
    from lingbotvla.data.vla_data.utils import FeatureTransform

    tcfg = yaml.safe_load((pretrain_root / "train_configs/pretrain.yaml").read_text(encoding="utf-8"))
    dcfg = SimpleNamespace(
        joints=[str(x) for x in tcfg["data"]["joints"]],
        cameras=tcfg["data"]["cameras"],
        norm_type=[str(x) for x in tcfg["data"]["norm_type"]],
        use_future_image=True,
    )
    mcfg = SimpleNamespace(max_state_dim=55, max_action_dim=55, tokenizer_max_length=72)

    cases = [
        (
            "droid_franka_15hz",
            pretrain_root / "datasets/droid_100_clean",
            46,
            15898,
            7,
            7,
        ),
        (
            "pika_bimanual_30hz",
            pretrain_root / "datasets/pika_grab_tube_v30",
            20,
            12025,
            16,
            16,
        ),
    ]

    for rname, ds_path, exp_eps, exp_frames, exp_state_mask, exp_action_mask in cases:
        ryaml = pretrain_root / "robot_configs" / f"{rname}.yaml"
        rcfg = yaml.safe_load(ryaml.read_text(encoding="utf-8"))
        norm_p = Path(rcfg["norm_stats"])
        assert norm_p.is_file(), f"Missing norm_stats JSON: {norm_p}"
        ns = json.loads(norm_p.read_text(encoding="utf-8"))["norm_stats"]
        for k, v in ns.items():
            for stat_k, arr in v.items():
                assert np.isfinite(np.asarray(arr, dtype=float)).all(), f"Non-finite in {norm_p}:{k}.{stat_k}"

        print(f"\n[VERIFY] {rname} <- {ds_path} (resolved: {ds_path.resolve()})", flush=True)

        # 1) Norm path
        ds_norm = VLADataset(
            repo_id=str(ds_path),
            data_name=rname,
            dataset_config=dcfg,
            robot_config_root=str(pretrain_root / "robot_configs"),
            config=None,
            processor=None,
            chunk_size=50,
            do_nomalize=False,
            return_item=True,
            disabled_image_features=True,
            use_future_image=False,
        )
        assert ds_norm.dataset.num_episodes == exp_eps
        assert ds_norm.dataset.num_frames == exp_frames

        # 2) Train path with real normalizer + video & future image decode
        ft = FeatureTransform(
            str(ryaml),
            dcfg,
            mcfg,
            processor=None,
            disabled_image_features=False,
            do_nomalize=True,
            chunk_size=50,
            return_item_befor_padding=False,
            use_depth_align=True,
            use_future_image=True,
        )
        ds_tr = VLADataset(
            repo_id=str(ds_path),
            data_name=rname,
            dataset_config=dcfg,
            robot_config_root=str(pretrain_root / "robot_configs"),
            config=mcfg,
            processor=None,
            chunk_size=50,
            do_nomalize=True,
            return_item=False,
            disabled_image_features=False,
            feature_transform=ft,
            use_depth_align=True,
            use_future_image=True,
        )

        # Pick sample indices from first, middle, and last episodes (start + near-end)
        ep_meta = ds_tr.dataset.meta.episodes
        test_eps = [0, exp_eps // 2, exp_eps - 1]
        for ep_i in test_eps:
            ep_row = ep_meta[ep_i]
            f_start = int(ep_row["dataset_from_index"])
            f_end = int(ep_row["dataset_to_index"])
            f_mid = (f_start + f_end) // 2
            f_last = f_end - 1
            for tag, idx in [("start", f_start), ("mid", f_mid), ("last", f_last)]:
                # Norm-path check
                item_raw = ds_norm.getitem(idx)
                for k in ds_norm.state_features + ds_norm.action_features:
                    assert torch.isfinite(item_raw[k]).all(), f"Non-finite norm item {k} at ep={ep_i} idx={idx}"

                # Train-path check matching smoke_test.py
                raw = ds_tr.check_lerobot_item(ds_tr.dataset[idx])
                prompt = str(raw["task"])
                assert prompt.strip() != "", f"Empty task prompt at ep={ep_i} idx={idx}"

                raw["action_is_pad"] = (
                    raw[f"{ft.org_features['actions'][0]}_is_pad"]
                    if not len(ft.actions_convert_from_state) > 0
                    else raw[f"{ft.org_features['states'][0]}_is_pad"][1:]
                )
                conv = ft.convert_features(raw, w_action=True)
                for af in ft.actions:
                    if ft.action_subtract_state[af]:
                        conv[af] = conv[af] - conv[af.replace("action.", "observation.state.")]
                normed = ft.normalizer.normalize(conv)
                padded = ft.pad_and_concat(normed, w_action=True)

                assert padded["state"].dtype == torch.float32 and padded["action"].dtype == torch.float32
                assert padded["state"].shape == (51,) and padded["action"].shape == (50, 51)
                assert torch.isfinite(padded["state"]).all() and torch.isfinite(padded["action"]).all()
                assert int(padded["state_joint_mask"].sum()) == exp_state_mask
                assert int(padded["action_joint_mask"].sum()) == exp_action_mask
                assert len(padded["image"]) == 3

                for cam_k in [
                    "observation.images.camera_top",
                    "observation.images.camera_wrist_left",
                    "observation.images.camera_wrist_right",
                ]:
                    img = padded["image"][cam_k]
                    assert img.dtype == torch.uint8 and int(img.max()) > 0, f"Black/bad {cam_k} at ep={ep_i} {tag}"
                top = padded["image"]["observation.images.camera_top"]
                fut = padded["future_image"]["observation.images.camera_top"]
                assert top.dtype == torch.uint8 and int(top.max()) > 0
                assert fut.dtype == torch.uint8 and int(fut.max()) > 0

                unapplied = ft.unapply(
                    {
                        "state": padded["state"],
                        "actions": padded["action"],
                        "state_joint_mask": padded["state_joint_mask"],
                        "action_joint_mask": padded["action_joint_mask"],
                    }
                )
                for uk, uv in unapplied.items():
                    if isinstance(uv, torch.Tensor):
                        assert torch.isfinite(uv).all(), f"Non-finite unapply {uk} at ep={ep_i} {tag}"

            print(
                f"  [PASS] ep={ep_i} (frames {f_start}..{f_end - 1}, len={f_end - f_start}) "
                f"prompt={prompt!r} state={tuple(padded['state'].shape)} action={tuple(padded['action'].shape)} "
                f"masks=({exp_state_mask},{exp_action_mask}) top_max={int(top.max())} fut_max={int(fut.max())}",
                flush=True,
            )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--task", choices=["droid", "pika", "all", "verify"], default="all")
    parser.add_argument("--droid-src", type=Path, default=Path("/mnt/dataset1/droid_100"))
    parser.add_argument("--droid-dst", type=Path, default=Path("/mnt/dataset1/droid_100_clean"))
    parser.add_argument("--pika-src", type=Path, default=Path("/mnt/dataset1/pika_grab_tube_v30"))
    parser.add_argument("--pika-dst", type=Path, default=Path("/mnt/dataset1/pika_grab_tube_v30_lingbot"))
    parser.add_argument("--pretrain-root", type=Path, default=Path("/mnt/pretrain_datasets"))
    parser.add_argument("--repo-root", type=Path, default=Path("/home/shawn/桌面/lingbot-vla-v2"))
    parser.add_argument("--ffmpeg-threads", type=int, default=4)
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()

    if args.task in ("droid", "all"):
        convert_droid(args.droid_src, args.droid_dst, threads=args.ffmpeg_threads)
    if args.task in ("pika", "all"):
        convert_pika(args.pika_src, args.pika_dst)
    if args.task == "verify" or args.verify:
        verify_datasets(args.pretrain_root, args.repo_root)


if __name__ == "__main__":
    main()

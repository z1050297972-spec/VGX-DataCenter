#!/usr/bin/env python3
"""Convert all 8 ALOHA LeRobot v3.0 subsets from 50 Hz to exact 25 Hz.

Features:
  - Exact 2x temporal downsampling keeping every even local frame (frame_index % 2 == 0).
  - Re-indexes frame_index (0..new_len-1), timestamp (frame_index / 25.0, float32),
    global index (0..new_total_frames-1), and next.done (True on last frame of each episode).
  - Re-encodes videos on GPU 0 using h264_nvenc (-preset p4 -rc vbr -cq 24 -g 2 -bf 0
    -pix_fmt yuv420p -video_track_timescale 12800 -movflags +faststart), max 3 concurrent
    NVENC workers, with strict ffprobe verification.
  - Auto-repairs upstream LeRobot v3 video file-boundary timestamp/file_index bugs
    (present in aloha_mobile_chair, aloha_mobile_wash_pan, aloha_mobile_wipe_wine)
    by matching episodes sequentially against verified per-file nb_frames.
  - Special cleanup for aloha_mobile_rigid_multi_pick:
      * Streams even-frame embedded PNGs from all 51 parquets into standard LeRobot v3.0 MP4s
        under videos/observation.images.{cam_high,cam_left_wrist,cam_right_wrist}/chunk-000/file-000.mp4.
      * Drops embedded image columns and consolidates into data/chunk-000/file-000.parquet.
      * Updates meta/info.json (dtype="video", shape=[480, 640, 3], flat names lists),
        meta/episodes/chunk-000/file-000.parquet (exact timestamps & stats), meta/stats.json,
        and rewrites meta/tasks.parquet to "Pick up rigid objects with the right arm.".

Usage:
  /home/shawn/miniconda3/envs/lingbotvla/bin/python /mnt/pretrain_datasets/scripts/convert_aloha_25hz.py
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
import gc
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

import av
import numpy as np
import pandas as pd
from PIL import Image
import pyarrow as pa
import pyarrow.parquet as pq

TARGET_FPS = 25
TIMESCALE = 12800

VIDEO_SUBSETS = [
    "aloha_mobile_cabinet",
    "aloha_mobile_chair",
    "aloha_mobile_elevator",
    "aloha_mobile_shrimp",
    "aloha_mobile_wash_pan",
    "aloha_mobile_wipe_wine",
    "aloha_static_towel",
]
RIGID_SUBSET = "aloha_mobile_rigid_multi_pick"
ALL_SUBSETS = VIDEO_SUBSETS + [RIGID_SUBSET]

RIGID_CAMERA_KEYS = [
    "observation.images.cam_high",
    "observation.images.cam_left_wrist",
    "observation.images.cam_right_wrist",
]
RIGID_NEW_TASK = "Pick up rigid objects with the right arm."


def ffprobe_video(path: Path) -> dict:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,nb_frames,duration,has_b_frames,pix_fmt,time_base",
        "-of",
        "json",
        str(path),
    ]
    out = subprocess.check_output(cmd).decode("utf-8")
    streams = json.loads(out).get("streams", [])
    assert streams, f"ffprobe found no video stream in {path}"
    return streams[0]


def verify_output_mp4(path: Path, expected_frames: int) -> dict:
    st = ffprobe_video(path)
    nb_frames = int(st["nb_frames"])
    has_b_frames = int(st["has_b_frames"])
    duration = float(st["duration"])
    expected_dur = expected_frames / float(TARGET_FPS)

    assert st["codec_name"] == "h264", f"{path}: expected h264, got {st['codec_name']}"
    assert st["pix_fmt"] == "yuv420p", f"{path}: expected yuv420p, got {st['pix_fmt']}"
    assert nb_frames == expected_frames, f"{path}: nb_frames={nb_frames} != expected {expected_frames}"
    assert has_b_frames == 0, f"{path}: has_b_frames={has_b_frames} != 0"
    assert st["r_frame_rate"] == f"{TARGET_FPS}/1", f"{path}: r_frame_rate={st['r_frame_rate']}"
    assert st["avg_frame_rate"] == f"{TARGET_FPS}/1", f"{path}: avg_frame_rate={st['avg_frame_rate']}"
    assert abs(duration - expected_dur) < 1e-4, f"{path}: duration={duration} != expected {expected_dur}"
    return st


def normalize_gpu_spec(gpu_id: int | str | None) -> str | None:
    """Return explicit CUDA_VISIBLE_DEVICES value, or None to inherit process env."""
    if gpu_id is None:
        return None
    if isinstance(gpu_id, bool):
        raise ValueError(f"Invalid --gpu value {gpu_id!r}: expected 'auto' or non-negative GPU index")
    if isinstance(gpu_id, int):
        if gpu_id < 0:
            raise ValueError(f"Invalid --gpu value {gpu_id!r}: expected 'auto' or non-negative GPU index")
        return str(gpu_id)
    cleaned = str(gpu_id).strip()
    if not cleaned or cleaned.lower() == "auto":
        return None
    if not cleaned.isdigit():
        raise ValueError(f"Invalid --gpu value {gpu_id!r}: expected 'auto' or non-negative GPU index")
    return cleaned


def make_nvenc_env(
    gpu_id: int | str | None = None,
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    explicit_gpu = normalize_gpu_spec(gpu_id)
    if explicit_gpu is not None:
        env["CUDA_VISIBLE_DEVICES"] = explicit_gpu
    return env


def build_video_info_dict(width: int, height: int) -> dict:
    return {
        "video.height": int(height),
        "video.width": int(width),
        "video.codec": "h264",
        "video.pix_fmt": "yuv420p",
        "video.is_depth_map": False,
        "video.fps": TARGET_FPS,
        "video.channels": 3,
        "video.g": 2,
        "has_audio": False,
    }


def downsample_video_file(
    src_mp4: Path,
    dst_mp4: Path,
    ep_orig_lengths: list[int],
    gpu_id: int | str | None = None,
) -> dict:
    """Downsample one MP4 2x (50 Hz -> 25 Hz) keeping local frame_index % 2 == 0 per episode."""
    dst_mp4.parent.mkdir(parents=True, exist_ok=True)
    tmp_mp4 = dst_mp4.with_suffix(".tmp.mp4")

    src_st = ffprobe_video(src_mp4)
    src_nb_frames = int(src_st["nb_frames"])
    assert sum(ep_orig_lengths) == src_nb_frames, (
        f"{src_mp4}: sum(ep_orig_lengths)={sum(ep_orig_lengths)} != src nb_frames={src_nb_frames}"
    )

    expected_new_frames = sum((L + 1) // 2 for L in ep_orig_lengths)
    all_even = all(L % 2 == 0 for L in ep_orig_lengths)
    if all_even:
        vf = f"select='not(mod(n,2))',setpts=N/({TARGET_FPS}*TB)"
    else:
        terms = []
        offset = 0
        for L in ep_orig_lengths:
            terms.append(f"between(n,{offset},{offset + L - 1})*not(mod(n-{offset},2))")
            offset += L
        expr = "+".join(terms)
        vf = f"select='{expr}',setpts=N/({TARGET_FPS}*TB)"

    env = make_nvenc_env(gpu_id)
    decoder_attempts = [["-c:v", "av1_cuvid"], []] if src_st.get("codec_name") == "av1" else [[]]

    last_err = ""
    for dec_args in decoder_attempts:
        if tmp_mp4.exists():
            tmp_mp4.unlink()
        cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            *dec_args,
            "-i",
            str(src_mp4),
            "-vf",
            vf,
            "-fps_mode",
            "cfr",
            "-r",
            str(TARGET_FPS),
            "-c:v",
            "h264_nvenc",
            "-preset",
            "p4",
            "-rc",
            "vbr",
            "-cq",
            "24",
            "-g",
            "2",
            "-bf",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-video_track_timescale",
            str(TIMESCALE),
            "-movflags",
            "+faststart",
            str(tmp_mp4),
        ]
        res = subprocess.run(cmd, env=env, capture_output=True, text=True)
        if res.returncode == 0:
            break
        last_err = res.stderr.strip()
    else:
        raise RuntimeError(f"ffmpeg failed for {src_mp4}: {last_err}")

    st = verify_output_mp4(tmp_mp4, expected_new_frames)
    os.replace(tmp_mp4, dst_mp4)
    return st


_U8_VALS = np.arange(256, dtype=np.float64) / 255.0
_U8_SQ = _U8_VALS * _U8_VALS


def _update_u8_hist(hist: np.ndarray, rgb_u8: np.ndarray) -> None:
    """Accumulate exact per-channel uint8 histograms (zero float64 frame allocation)."""
    for c in range(3):
        hist[c] += np.bincount(rgb_u8[:, :, c].ravel(), minlength=256)


def _finalize_u8_hist(hist: np.ndarray, n_frames: int) -> dict[str, list]:
    """Compute exact LeRobot (3, 1, 1) min/max/mean/std/count from per-channel uint8 histograms."""
    ch_min, ch_max, ch_mean, ch_std = [], [], [], []
    for c in range(3):
        h = hist[c]
        nz = np.flatnonzero(h)
        assert len(nz) > 0, "Empty image histogram"
        total = float(h.sum())
        c_min = float(_U8_VALS[nz[0]])
        c_max = float(_U8_VALS[nz[-1]])
        c_mean = float(np.dot(h, _U8_VALS) / total)
        c_var = max(float(np.dot(h, _U8_SQ) / total) - c_mean * c_mean, 0.0)
        ch_min.append([[c_min]])
        ch_max.append([[c_max]])
        ch_mean.append([[c_mean]])
        ch_std.append([[float(np.sqrt(c_var))]])
    return {
        "min": ch_min,
        "max": ch_max,
        "mean": ch_mean,
        "std": ch_std,
        "count": [int(n_frames)],
    }


def compute_video_file_episode_stats(
    mp4_path: Path,
    ep_specs: list[tuple[int, float, int]],
    n_samples: int = 16,
) -> dict[int, dict[str, list]]:
    """Sample frames from a 25 Hz g=2 H.264 MP4 and compute per-episode LeRobot image stats.

    ep_specs: list of (ep_idx, from_timestamp, ep_new_len) for episodes stored in mp4_path.
    Returns {ep_idx: {"min": [[[r]],[[g]],[[b]]], "max": ..., "mean": ..., "std": ..., "count": [k]}}.
    """
    out: dict[int, dict[str, list]] = {}
    with av.open(str(mp4_path)) as container:
        stream = container.streams.video[0]
        tb = float(stream.time_base)
        for ep_idx, from_ts, ep_len in ep_specs:
            k = min(ep_len, n_samples)
            local_idxs = np.linspace(0, ep_len - 1, k, dtype=np.int64)
            hist = np.zeros((3, 256), dtype=np.int64)
            got = 0

            for li in local_idxs:
                target_ts = from_ts + float(li) / float(TARGET_FPS)
                target_pts = int(round(target_ts / tb))
                container.seek(max(0, target_pts), stream=stream, backward=True)
                picked = None
                for frame in container.decode(stream):
                    if frame.pts is not None and frame.pts >= target_pts - 2:
                        picked = frame
                        break
                    picked = frame
                if picked is None:
                    continue
                _update_u8_hist(hist, picked.to_ndarray(format="rgb24"))
                got += 1

            assert got > 0, f"Failed to sample frames from {mp4_path} ep {ep_idx}"
            out[ep_idx] = _finalize_u8_hist(hist, got)
    return out


def col_slice_to_numpy(col: pa.ChunkedArray, start: int, end: int) -> np.ndarray:
    sub = col.slice(start, end - start)
    t = sub.type
    if pa.types.is_list(t) or pa.types.is_large_list(t) or pa.types.is_fixed_size_list(t):
        arr = np.vstack(sub.to_numpy(zero_copy_only=False))
        return arr
    return sub.to_numpy(zero_copy_only=False)


def compute_numeric_ep_stats(arr: np.ndarray, is_vector: bool, kind: str) -> dict[str, list]:
    """Compute LeRobot-format episode stats dict for a single column segment."""
    n = len(arr)
    if is_vector:
        a = arr.astype(np.float64)
        return {
            "min": [float(x) for x in a.min(axis=0)],
            "max": [float(x) for x in a.max(axis=0)],
            "mean": [float(x) for x in a.mean(axis=0)],
            "std": [float(x) for x in a.std(axis=0)],
            "count": [int(n)],
        }
    if kind == "bool":
        a = arr.astype(np.float64)
        return {
            "min": [bool(arr.min())],
            "max": [bool(arr.max())],
            "mean": [float(a.mean())],
            "std": [float(a.std())],
            "count": [int(n)],
        }
    if kind == "int":
        a = arr.astype(np.float64)
        return {
            "min": [int(arr.min())],
            "max": [int(arr.max())],
            "mean": [float(a.mean())],
            "std": [float(a.std())],
            "count": [int(n)],
        }
    a = arr.astype(np.float64)
    return {
        "min": [float(a.min())],
        "max": [float(a.max())],
        "mean": [float(a.mean())],
        "std": [float(a.std())],
        "count": [int(n)],
    }


def aggregate_feature_stats_list(stat_dicts: list[dict[str, list]], preserve_bool: bool = False, preserve_int: bool = False) -> dict[str, list]:
    """Exact pooled min/max/mean/std/count aggregation across episodes."""
    counts = np.array([int(s["count"][0]) for s in stat_dicts], dtype=np.int64)
    total_count = int(counts.sum())
    mins = np.stack([np.asarray(s["min"], dtype=np.float64) for s in stat_dicts], axis=0)
    maxs = np.stack([np.asarray(s["max"], dtype=np.float64) for s in stat_dicts], axis=0)
    means = np.stack([np.asarray(s["mean"], dtype=np.float64) for s in stat_dicts], axis=0)
    stds = np.stack([np.asarray(s["std"], dtype=np.float64) for s in stat_dicts], axis=0)

    w = counts.astype(np.float64)
    while w.ndim < means.ndim:
        w = w[..., None]

    agg_min = mins.min(axis=0)
    agg_max = maxs.max(axis=0)
    agg_mean = (means * w).sum(axis=0) / float(total_count)
    agg_var = ((np.square(stds) + np.square(means - agg_mean[None, ...])) * w).sum(axis=0) / float(total_count)
    agg_std = np.sqrt(np.maximum(agg_var, 0.0))

    if preserve_bool:
        min_out = [bool(x) for x in agg_min.tolist()]
        max_out = [bool(x) for x in agg_max.tolist()]
    elif preserve_int:
        min_out = [int(round(x)) for x in agg_min.tolist()]
        max_out = [int(round(x)) for x in agg_max.tolist()]
    else:
        min_out = agg_min.tolist()
        max_out = agg_max.tolist()

    return {
        "min": min_out,
        "max": max_out,
        "mean": agg_mean.tolist(),
        "std": agg_std.tolist(),
        "count": [total_count],
    }


def _parse_chunk_file(path: Path) -> tuple[int, int]:
    chunk_idx = int(path.parent.name.split("-")[1])
    file_idx = int(path.stem.split("-")[1])
    return chunk_idx, file_idx


def _assign_episodes_to_mp4s(mp4_files: list[Path], ep_orig_lengths: list[int]) -> list[tuple[Path, int, int, list[int], list[int]]]:
    """Sequentially assign episodes to sorted MP4 files using verified ffprobe nb_frames.

    Returns list of (mp4_path, chunk_idx, file_idx, ep_indices_in_file, ep_orig_lengths_in_file).
    """
    assignments = []
    ep_cursor = 0
    total_eps = len(ep_orig_lengths)
    for mp4 in sorted(mp4_files, key=_parse_chunk_file):
        c_idx, f_idx = _parse_chunk_file(mp4)
        st = ffprobe_video(mp4)
        nb = int(st["nb_frames"])
        acc = 0
        ep_idxs = []
        ep_lens = []
        while ep_cursor < total_eps and acc < nb:
            ep_idxs.append(ep_cursor)
            ep_lens.append(ep_orig_lengths[ep_cursor])
            acc += ep_orig_lengths[ep_cursor]
            ep_cursor += 1
        assert acc == nb, (
            f"{mp4}: episode lengths sum {acc} != mp4 nb_frames {nb} (ep_idxs={ep_idxs[:3]}..{ep_idxs[-3:]})"
        )
        assignments.append((mp4, c_idx, f_idx, ep_idxs, ep_lens))
    assert ep_cursor == total_eps, f"Unassigned episodes remaining: {ep_cursor} != {total_eps}"
    return assignments


def convert_video_subset(
    src_dir: Path,
    dst_dir: Path,
    gpu_id: int | str | None,
    max_workers: int,
    overwrite: bool,
) -> dict:
    subset = src_dir.name
    t0 = time.time()
    print(f"\n[{subset}] Starting 50 Hz -> 25 Hz conversion...", flush=True)

    if dst_dir.exists():
        if not overwrite:
            raise FileExistsError(f"Target exists (use --overwrite): {dst_dir}")
        shutil.rmtree(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)

    src_info = json.loads((src_dir / "meta/info.json").read_text(encoding="utf-8"))
    ep_files = sorted((src_dir / "meta/episodes").rglob("*.parquet"))
    ep_tbl = pa.concat_tables([pq.read_table(p) for p in ep_files])
    ep_orig_lengths = [int(x) for x in ep_tbl["length"].to_pylist()]
    num_eps = len(ep_orig_lengths)
    orig_total_frames = sum(ep_orig_lengths)
    odd_eps = [i for i, L in enumerate(ep_orig_lengths) if L % 2 != 0]
    ep_new_lengths = [(L + 1) // 2 for L in ep_orig_lengths]
    new_total_frames = sum(ep_new_lengths)

    print(
        f"[{subset}] episodes={num_eps}, orig_frames={orig_total_frames:,}, "
        f"new_frames={new_total_frames:,}, min_len={min(ep_orig_lengths)}, "
        f"max_len={max(ep_orig_lengths)}, odd_eps={len(odd_eps)}",
        flush=True,
    )

    # 1. Downsample data parquet(s)
    data_files = sorted((src_dir / "data").rglob("*.parquet"))
    src_data = pa.concat_tables([pq.read_table(p) for p in data_files])
    assert src_data.num_rows == orig_total_frames, (
        f"{subset}: data rows {src_data.num_rows} != {orig_total_frames}"
    )

    frame_idx_orig = src_data["frame_index"].to_numpy(zero_copy_only=False)
    keep_mask = pa.array((frame_idx_orig % 2) == 0)
    ds_data = src_data.filter(keep_mask)
    del src_data
    assert ds_data.num_rows == new_total_frames, (
        f"{subset}: filtered rows {ds_data.num_rows} != {new_total_frames}"
    )

    # Rebuild frame_index, timestamp (float32), index, next.done
    new_frame_idx = np.concatenate([np.arange(L, dtype=np.int64) for L in ep_new_lengths])
    new_timestamp = (new_frame_idx.astype(np.float64) / float(TARGET_FPS)).astype(np.float32)
    new_index = np.arange(new_total_frames, dtype=np.int64)
    new_ep_idx = ds_data["episode_index"].to_numpy(zero_copy_only=False)
    expected_ep_idx = np.concatenate([np.full(L, i, dtype=np.int64) for i, L in enumerate(ep_new_lengths)])
    assert np.array_equal(new_ep_idx, expected_ep_idx), f"{subset}: episode_index ordering mismatch"

    new_arrays = []
    new_fields = []
    for col_name in ds_data.column_names:
        field = ds_data.schema.field(col_name)
        if col_name == "frame_index":
            arr = pa.array(new_frame_idx, type=pa.int64())
        elif col_name == "timestamp":
            arr = pa.array(new_timestamp, type=pa.float32())
        elif col_name == "index":
            arr = pa.array(new_index, type=pa.int64())
        elif col_name == "next.done":
            nd = np.zeros(new_total_frames, dtype=bool)
            ends = np.cumsum(ep_new_lengths) - 1
            nd[ends] = True
            arr = pa.array(nd, type=pa.bool_())
        else:
            arr = ds_data[col_name]
        new_arrays.append(arr)
        new_fields.append(pa.field(col_name, arr.type))

    out_data_tbl = pa.Table.from_arrays(new_arrays, schema=pa.schema(new_fields))
    del ds_data
    out_data_path = dst_dir / "data/chunk-000/file-000.parquet"
    out_data_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(out_data_tbl, out_data_path)

    # 2. Downsample all camera videos (GPU 0, max 3 NVENC workers)
    video_keys = [k for k, ft in src_info["features"].items() if ft["dtype"] == "video"]
    cam_assignments: dict[str, list[tuple[Path, int, int, list[int], list[int]]]] = {}
    video_jobs: list[tuple[str, Path, Path, list[int]]] = []

    for vk in video_keys:
        src_mp4s = sorted((src_dir / "videos" / vk).rglob("*.mp4"))
        assert src_mp4s, f"{subset}: no mp4s found for {vk}"
        assigns = _assign_episodes_to_mp4s(src_mp4s, ep_orig_lengths)
        cam_assignments[vk] = assigns
        for src_mp4, c_idx, f_idx, ep_idxs, ep_lens in assigns:
            dst_mp4 = dst_dir / "videos" / vk / f"chunk-{c_idx:03d}" / f"file-{f_idx:03d}.mp4"
            video_jobs.append((vk, src_mp4, dst_mp4, ep_lens))

    workers = max(1, min(int(max_workers), 3))
    explicit_gpu = normalize_gpu_spec(gpu_id)
    gpu_label = explicit_gpu if explicit_gpu is not None else f"inherit({os.environ.get('CUDA_VISIBLE_DEVICES', 'default')})"
    print(f"[{subset}] Encoding {len(video_jobs)} MP4 files across {len(video_keys)} cameras (GPU {gpu_label}, workers={workers})...", flush=True)
    with ThreadPoolExecutor(max_workers=workers) as ex:
        fut_map = {
            ex.submit(downsample_video_file, src_mp4, dst_mp4, ep_lens, gpu_id): (vk, dst_mp4, ep_lens)
            for vk, src_mp4, dst_mp4, ep_lens in video_jobs
        }
        for fut in as_completed(fut_map):
            vk, dst_mp4, ep_lens = fut_map[fut]
            st = fut.result()
            print(
                f"  [{subset}] OK {dst_mp4.relative_to(dst_dir)}: "
                f"frames={st['nb_frames']} dur={st['duration']}s b_frames={st['has_b_frames']}",
                flush=True,
            )

    # Verify per-camera total frames == new_total_frames and compute per-episode video timestamps + image stats
    ep_video_meta: dict[str, dict[str, list]] = {}
    ep_image_stats: dict[str, list[dict[str, list]]] = {}
    video_dims: dict[str, tuple[int, int]] = {}

    for vk in video_keys:
        chunks_col = [0] * num_eps
        files_col = [0] * num_eps
        from_ts_col = [0.0] * num_eps
        to_ts_col = [0.0] * num_eps
        vk_stats_by_ep: dict[int, dict[str, list]] = {}
        cam_total_frames = 0

        for src_mp4, c_idx, f_idx, ep_idxs, ep_lens in cam_assignments[vk]:
            dst_mp4 = dst_dir / "videos" / vk / f"chunk-{c_idx:03d}" / f"file-{f_idx:03d}.mp4"
            st = ffprobe_video(dst_mp4)
            cam_total_frames += int(st["nb_frames"])
            video_dims[vk] = (int(st["width"]), int(st["height"]))

            cum_f = 0
            ep_specs = []
            for ep_i in ep_idxs:
                L_new = ep_new_lengths[ep_i]
                ft = cum_f / float(TARGET_FPS)
                tt = (cum_f + L_new) / float(TARGET_FPS)
                chunks_col[ep_i] = c_idx
                files_col[ep_i] = f_idx
                from_ts_col[ep_i] = ft
                to_ts_col[ep_i] = tt
                ep_specs.append((ep_i, ft, L_new))
                cum_f += L_new
            assert cum_f == int(st["nb_frames"]), f"{dst_mp4}: cum_f {cum_f} != nb_frames {st['nb_frames']}"
            vk_stats_by_ep.update(compute_video_file_episode_stats(dst_mp4, ep_specs))

        assert cam_total_frames == new_total_frames, (
            f"{subset}/{vk}: cam_total_frames {cam_total_frames} != {new_total_frames}"
        )
        ep_video_meta[vk] = {
            "chunk_index": chunks_col,
            "file_index": files_col,
            "from_timestamp": from_ts_col,
            "to_timestamp": to_ts_col,
        }
        ep_image_stats[vk] = [vk_stats_by_ep[i] for i in range(num_eps)]

    # 3. Compute per-episode numeric stats from out_data_tbl
    ep_from_indices = []
    ep_to_indices = []
    cur = 0
    for L in ep_new_lengths:
        ep_from_indices.append(cur)
        cur += L
        ep_to_indices.append(cur)

    numeric_cols = list(out_data_tbl.column_names)
    col_kinds: dict[str, tuple[bool, str]] = {}
    ep_num_stats: dict[str, list[dict[str, list]]] = {}
    for col_name in numeric_cols:
        ft = src_info["features"][col_name]
        is_vec = len(ft["shape"]) == 1 and ft["shape"][0] > 1
        dtype_s = ft["dtype"]
        kind = "bool" if dtype_s == "bool" else ("int" if "int" in dtype_s else "float")
        col_kinds[col_name] = (is_vec, kind)
        col_arrow = out_data_tbl[col_name]
        per_ep = []
        for s_idx, e_idx in zip(ep_from_indices, ep_to_indices):
            seg = col_slice_to_numpy(col_arrow, s_idx, e_idx)
            per_ep.append(compute_numeric_ep_stats(seg, is_vec, kind))
        ep_num_stats[col_name] = per_ep

    # 4. Update meta/episodes/chunk-000/file-000.parquet
    ep_cols_out: dict[str, pa.Array] = {}
    for col_name in ep_tbl.column_names:
        orig_type = ep_tbl.schema.field(col_name).type
        if col_name == "length":
            ep_cols_out[col_name] = pa.array(ep_new_lengths, type=pa.int64())
        elif col_name == "dataset_from_index":
            ep_cols_out[col_name] = pa.array(ep_from_indices, type=pa.int64())
        elif col_name == "dataset_to_index":
            ep_cols_out[col_name] = pa.array(ep_to_indices, type=pa.int64())
        elif col_name == "data/chunk_index":
            ep_cols_out[col_name] = pa.array([0] * num_eps, type=pa.int64())
        elif col_name == "data/file_index":
            ep_cols_out[col_name] = pa.array([0] * num_eps, type=pa.int64())
        elif col_name == "meta/episodes/chunk_index":
            ep_cols_out[col_name] = pa.array([0] * num_eps, type=pa.int64())
        elif col_name == "meta/episodes/file_index":
            ep_cols_out[col_name] = pa.array([0] * num_eps, type=pa.int64())
        elif col_name.startswith("videos/"):
            _, vk, field_k = col_name.split("/")
            ep_cols_out[col_name] = pa.array(ep_video_meta[vk][field_k], type=orig_type)
        elif col_name.startswith("stats/"):
            _, feat_k, stat_k = col_name.split("/")
            if feat_k in ep_image_stats:
                vals = [ep_image_stats[feat_k][i][stat_k] for i in range(num_eps)]
                ep_cols_out[col_name] = pa.array(vals, type=orig_type)
            elif feat_k in ep_num_stats:
                vals = [ep_num_stats[feat_k][i][stat_k] for i in range(num_eps)]
                ep_cols_out[col_name] = pa.array(vals, type=orig_type)
            else:
                ep_cols_out[col_name] = ep_tbl[col_name]
        elif col_name.endswith("_start_frames") or col_name.endswith("_end_frames"):
            # e.g., aloha_static_towel subtask frame boundaries: halve to match 25 Hz
            halved = [[int(v) // 2 for v in row] for row in ep_tbl[col_name].to_pylist()]
            ep_cols_out[col_name] = pa.array(halved, type=orig_type)
        else:
            ep_cols_out[col_name] = ep_tbl[col_name]

    out_ep_tbl = pa.table(ep_cols_out)
    out_ep_path = dst_dir / "meta/episodes/chunk-000/file-000.parquet"
    out_ep_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(out_ep_tbl, out_ep_path)

    # 5. Aggregate and write meta/stats.json
    dataset_stats = {}
    for col_name in numeric_cols:
        is_vec, kind = col_kinds[col_name]
        dataset_stats[col_name] = aggregate_feature_stats_list(
            ep_num_stats[col_name],
            preserve_bool=(not is_vec and kind == "bool"),
            preserve_int=(not is_vec and kind == "int"),
        )
    for vk in video_keys:
        dataset_stats[vk] = aggregate_feature_stats_list(ep_image_stats[vk])
    (dst_dir / "meta/stats.json").write_text(json.dumps(dataset_stats, indent=4), encoding="utf-8")

    # 6. Update and write meta/info.json
    out_info = json.loads(json.dumps(src_info))
    out_info["fps"] = TARGET_FPS
    out_info["total_frames"] = new_total_frames
    out_info["total_episodes"] = num_eps
    out_info["splits"] = {"train": f"0:{num_eps}"}
    for k, ft in out_info["features"].items():
        if ft["dtype"] == "video":
            w, h = video_dims[k]
            ft["shape"] = [h, w, 3]
            ft["names"] = ["height", "width", "channels"]
            ft.pop("video_info", None)
            ft.pop("fps", None)
            ft["info"] = build_video_info_dict(w, h)
        else:
            if "fps" in ft:
                ft["fps"] = TARGET_FPS
    (dst_dir / "meta/info.json").write_text(json.dumps(out_info, indent=4), encoding="utf-8")

    # 7. Copy meta/tasks.parquet and optional extra meta jsons
    shutil.copy2(src_dir / "meta/tasks.parquet", dst_dir / "meta/tasks.parquet")
    for extra_json in sorted((src_dir / "meta").glob("temporal_proportions_*.json")):
        shutil.copy2(extra_json, dst_dir / "meta" / extra_json.name)

    elapsed = time.time() - t0
    del out_data_tbl, ep_tbl, out_ep_tbl
    gc.collect()
    print(f"[{subset}] DONE in {elapsed:.1f}s.", flush=True)
    return {
        "subset": subset,
        "episodes": num_eps,
        "orig_frames": orig_total_frames,
        "new_frames": new_total_frames,
        "elapsed_s": round(elapsed, 1),
    }


def convert_rigid_multi_pick(
    src_dir: Path,
    dst_dir: Path,
    gpu_id: int | str | None,
    overwrite: bool,
) -> dict:
    """Convert aloha_mobile_rigid_multi_pick: PNG-in-Parquet 50 Hz -> standard MP4 LeRobot v3.0 25 Hz."""
    subset = src_dir.name
    t0 = time.time()
    print(f"\n[{subset}] Starting PNG->MP4 + 50 Hz -> 25 Hz cleanup...", flush=True)

    if dst_dir.exists():
        if not overwrite:
            raise FileExistsError(f"Target exists (use --overwrite): {dst_dir}")
        shutil.rmtree(dst_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)

    src_info = json.loads((src_dir / "meta/info.json").read_text(encoding="utf-8"))
    ep_files = sorted((src_dir / "meta/episodes").rglob("*.parquet"))
    ep_tbl = pa.concat_tables([pq.read_table(p) for p in ep_files])
    ep_orig_lengths = [int(x) for x in ep_tbl["length"].to_pylist()]
    num_eps = len(ep_orig_lengths)
    orig_total_frames = sum(ep_orig_lengths)
    odd_eps = [i for i, L in enumerate(ep_orig_lengths) if L % 2 != 0]
    ep_new_lengths = [(L + 1) // 2 for L in ep_orig_lengths]
    new_total_frames = sum(ep_new_lengths)

    print(
        f"[{subset}] episodes={num_eps}, orig_frames={orig_total_frames:,}, "
        f"new_frames={new_total_frames:,}, min_len={min(ep_orig_lengths)}, "
        f"max_len={max(ep_orig_lengths)}, odd_eps={len(odd_eps)}",
        flush=True,
    )

    # Start 3 concurrent GPU-0 NVENC rawvideo pipes (1 per camera, max 3 workers)
    env = make_nvenc_env(gpu_id)
    procs: dict[str, subprocess.Popen] = {}
    err_files: dict[str, tempfile.TemporaryFile] = {}
    tmp_mp4s: dict[str, Path] = {}
    dst_mp4s: dict[str, Path] = {}

    for vk in RIGID_CAMERA_KEYS:
        dst_mp4 = dst_dir / "videos" / vk / "chunk-000/file-000.mp4"
        dst_mp4.parent.mkdir(parents=True, exist_ok=True)
        tmp_mp4 = dst_mp4.with_suffix(".tmp.mp4")
        err_fp = tempfile.TemporaryFile(mode="w+b")
        cmd = [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "-s",
            "640x480",
            "-r",
            str(TARGET_FPS),
            "-i",
            "pipe:0",
            "-c:v",
            "h264_nvenc",
            "-preset",
            "p4",
            "-rc",
            "vbr",
            "-cq",
            "24",
            "-g",
            "2",
            "-bf",
            "0",
            "-pix_fmt",
            "yuv420p",
            "-r",
            str(TARGET_FPS),
            "-video_track_timescale",
            str(TIMESCALE),
            "-movflags",
            "+faststart",
            str(tmp_mp4),
        ]
        procs[vk] = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=err_fp, env=env)
        err_files[vk] = err_fp
        tmp_mp4s[vk] = tmp_mp4
        dst_mp4s[vk] = dst_mp4

    # Online per-episode exact image stats accumulators (uint8 histograms)
    img_hists: dict[str, list[np.ndarray]] = {
        vk: [np.zeros((3, 256), dtype=np.int64) for _ in range(num_eps)]
        for vk in RIGID_CAMERA_KEYS
    }
    img_counts: dict[str, list[int]] = {vk: [0] * num_eps for vk in RIGID_CAMERA_KEYS}

    def _stream_camera_shard(vk: str, img_structs: list[dict], ep_ids: np.ndarray) -> int:
        pipe = procs[vk].stdin
        assert pipe is not None
        hists = img_hists[vk]
        counts = img_counts[vk]
        written = 0
        for cell, ep_i in zip(img_structs, ep_ids):
            img = Image.open(io.BytesIO(cell["bytes"]))
            if img.mode != "RGB":
                img = img.convert("RGB")
            arr = np.asarray(img, dtype=np.uint8)
            assert arr.shape == (480, 640, 3), f"{subset}/{vk}: unexpected image shape {arr.shape}"
            pipe.write(arr.tobytes())
            ei = int(ep_i)
            _update_u8_hist(hists[ei], arr)
            counts[ei] += 1
            written += 1
        return written

    data_files = sorted((src_dir / "data").rglob("*.parquet"))
    numeric_tables: list[pa.Table] = []
    numeric_cols_keep = [
        "observation.state",
        "action",
        "observation.velocity",
        "observation.effort",
        "timestamp",
        "frame_index",
        "episode_index",
        "index",
        "task_index",
    ]
    streamed_frames = {vk: 0 for vk in RIGID_CAMERA_KEYS}

    try:
        with ThreadPoolExecutor(max_workers=3) as ex:
            for pf_idx, pf in enumerate(data_files, 1):
                tbl = pq.read_table(pf)
                fr = tbl["frame_index"].to_numpy(zero_copy_only=False)
                mask = pa.array((fr % 2) == 0)
                sub = tbl.filter(mask)
                del tbl
                if sub.num_rows == 0:
                    del sub
                    continue

                ep_ids = sub["episode_index"].to_numpy(zero_copy_only=False)
                futs = {
                    vk: ex.submit(_stream_camera_shard, vk, sub[vk].to_pylist(), ep_ids)
                    for vk in RIGID_CAMERA_KEYS
                }
                for vk, fut in futs.items():
                    streamed_frames[vk] += fut.result()

                # Keep only numeric columns (drop image columns and stale metadata)
                num_arrays = [sub[c] for c in numeric_cols_keep]
                num_fields = [pa.field(c, sub.schema.field(c).type) for c in numeric_cols_keep]
                numeric_tables.append(pa.Table.from_arrays(num_arrays, schema=pa.schema(num_fields)))
                del sub
                if pf_idx % 10 == 0 or pf_idx == len(data_files):
                    print(
                        f"  [{subset}] streamed shard {pf_idx}/{len(data_files)} "
                        f"({streamed_frames[RIGID_CAMERA_KEYS[0]]:,}/{new_total_frames:,} frames)",
                        flush=True,
                    )
                    gc.collect()
    finally:
        for vk in RIGID_CAMERA_KEYS:
            if procs[vk].stdin and not procs[vk].stdin.closed:
                procs[vk].stdin.close()

    # Wait and verify all 3 MP4s
    for vk in RIGID_CAMERA_KEYS:
        rc = procs[vk].wait()
        err_files[vk].seek(0)
        err_txt = err_files[vk].read().decode("utf-8", errors="replace").strip()
        err_files[vk].close()
        if rc != 0:
            raise RuntimeError(f"{subset}/{vk}: ffmpeg exited {rc}: {err_txt}")
        assert streamed_frames[vk] == new_total_frames, (
            f"{subset}/{vk}: streamed {streamed_frames[vk]} != {new_total_frames}"
        )
        st = verify_output_mp4(tmp_mp4s[vk], new_total_frames)
        os.replace(tmp_mp4s[vk], dst_mp4s[vk])
        print(
            f"  [{subset}] OK {dst_mp4s[vk].relative_to(dst_dir)}: "
            f"frames={st['nb_frames']} dur={st['duration']}s b_frames={st['has_b_frames']}",
            flush=True,
        )

    # Consolidate numeric data parquet
    cat_tbl = pa.concat_tables(numeric_tables)
    del numeric_tables
    assert cat_tbl.num_rows == new_total_frames, f"{subset}: rows {cat_tbl.num_rows} != {new_total_frames}"

    new_frame_idx = np.concatenate([np.arange(L, dtype=np.int64) for L in ep_new_lengths])
    new_timestamp = (new_frame_idx.astype(np.float64) / float(TARGET_FPS)).astype(np.float32)
    new_index = np.arange(new_total_frames, dtype=np.int64)
    expected_ep_idx = np.concatenate([np.full(L, i, dtype=np.int64) for i, L in enumerate(ep_new_lengths)])
    assert np.array_equal(cat_tbl["episode_index"].to_numpy(zero_copy_only=False), expected_ep_idx)

    out_arrays = []
    out_fields = []
    for col_name in numeric_cols_keep:
        if col_name == "frame_index":
            arr = pa.array(new_frame_idx, type=pa.int64())
        elif col_name == "timestamp":
            arr = pa.array(new_timestamp, type=pa.float32())
        elif col_name == "index":
            arr = pa.array(new_index, type=pa.int64())
        else:
            arr = cat_tbl[col_name]
        out_arrays.append(arr)
        out_fields.append(pa.field(col_name, arr.type))

    out_data_tbl = pa.Table.from_arrays(out_arrays, schema=pa.schema(out_fields))
    del cat_tbl
    out_data_path = dst_dir / "data/chunk-000/file-000.parquet"
    out_data_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(out_data_tbl, out_data_path)

    # Finalize exact per-episode image stats
    ep_image_stats: dict[str, list[dict[str, list]]] = {}
    for vk in RIGID_CAMERA_KEYS:
        vk_list = []
        for ep_i in range(num_eps):
            cnt = img_counts[vk][ep_i]
            assert cnt == ep_new_lengths[ep_i], f"{subset}/{vk} ep {ep_i}: count {cnt} != {ep_new_lengths[ep_i]}"
            vk_list.append(_finalize_u8_hist(img_hists[vk][ep_i], cnt))
        ep_image_stats[vk] = vk_list

    # Per-episode numeric stats
    ep_from_indices = []
    ep_to_indices = []
    cur = 0
    for L in ep_new_lengths:
        ep_from_indices.append(cur)
        cur += L
        ep_to_indices.append(cur)

    col_kinds: dict[str, tuple[bool, str]] = {}
    ep_num_stats: dict[str, list[dict[str, list]]] = {}
    for col_name in numeric_cols_keep:
        ft = src_info["features"][col_name]
        is_vec = len(ft["shape"]) == 1 and ft["shape"][0] > 1
        dtype_s = ft["dtype"]
        kind = "bool" if dtype_s == "bool" else ("int" if "int" in dtype_s else "float")
        col_kinds[col_name] = (is_vec, kind)
        col_arrow = out_data_tbl[col_name]
        ep_num_stats[col_name] = [
            compute_numeric_ep_stats(col_slice_to_numpy(col_arrow, s_i, e_i), is_vec, kind)
            for s_i, e_i in zip(ep_from_indices, ep_to_indices)
        ]

    # Build meta/episodes/chunk-000/file-000.parquet
    ep_cols: dict[str, pa.Array] = {
        "episode_index": pa.array(list(range(num_eps)), type=pa.int64()),
        "data/chunk_index": pa.array([0] * num_eps, type=pa.int64()),
        "data/file_index": pa.array([0] * num_eps, type=pa.int64()),
        "dataset_from_index": pa.array(ep_from_indices, type=pa.int64()),
        "dataset_to_index": pa.array(ep_to_indices, type=pa.int64()),
    }
    for vk in RIGID_CAMERA_KEYS:
        from_ts = [s_i / float(TARGET_FPS) for s_i in ep_from_indices]
        to_ts = [e_i / float(TARGET_FPS) for e_i in ep_to_indices]
        ep_cols[f"videos/{vk}/chunk_index"] = pa.array([0] * num_eps, type=pa.int64())
        ep_cols[f"videos/{vk}/file_index"] = pa.array([0] * num_eps, type=pa.int64())
        ep_cols[f"videos/{vk}/from_timestamp"] = pa.array(from_ts, type=pa.float64())
        ep_cols[f"videos/{vk}/to_timestamp"] = pa.array(to_ts, type=pa.float64())

    ep_cols["tasks"] = pa.array([[RIGID_NEW_TASK]] * num_eps, type=pa.list_(pa.string()))
    ep_cols["length"] = pa.array(ep_new_lengths, type=pa.int64())

    img_stat_type = pa.list_(pa.list_(pa.list_(pa.float64())))
    for vk in RIGID_CAMERA_KEYS:
        for sk in ("min", "max", "mean", "std"):
            ep_cols[f"stats/{vk}/{sk}"] = pa.array([ep_image_stats[vk][i][sk] for i in range(num_eps)], type=img_stat_type)
        ep_cols[f"stats/{vk}/count"] = pa.array([ep_image_stats[vk][i]["count"] for i in range(num_eps)], type=pa.list_(pa.int64()))

    for col_name in numeric_cols_keep:
        is_vec, kind = col_kinds[col_name]
        for sk in ("min", "max", "mean", "std"):
            if not is_vec and kind == "int" and sk in ("min", "max"):
                t = pa.list_(pa.int64())
            else:
                t = pa.list_(pa.float64())
            ep_cols[f"stats/{col_name}/{sk}"] = pa.array([ep_num_stats[col_name][i][sk] for i in range(num_eps)], type=t)
        ep_cols[f"stats/{col_name}/count"] = pa.array(
            [ep_num_stats[col_name][i]["count"] for i in range(num_eps)], type=pa.list_(pa.int64())
        )

    ep_cols["meta/episodes/chunk_index"] = pa.array([0] * num_eps, type=pa.int64())
    ep_cols["meta/episodes/file_index"] = pa.array([0] * num_eps, type=pa.int64())

    out_ep_tbl = pa.table(ep_cols)
    out_ep_path = dst_dir / "meta/episodes/chunk-000/file-000.parquet"
    out_ep_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(out_ep_tbl, out_ep_path)

    # Write meta/stats.json
    dataset_stats = {}
    for col_name in numeric_cols_keep:
        is_vec, kind = col_kinds[col_name]
        dataset_stats[col_name] = aggregate_feature_stats_list(
            ep_num_stats[col_name],
            preserve_bool=False,
            preserve_int=(not is_vec and kind == "int"),
        )
    for vk in RIGID_CAMERA_KEYS:
        dataset_stats[vk] = aggregate_feature_stats_list(ep_image_stats[vk])
    (dst_dir / "meta/stats.json").write_text(json.dumps(dataset_stats, indent=4), encoding="utf-8")

    # Write meta/tasks.parquet (LeRobot v3.0: DataFrame indexed by task string, column task_index: int64)
    tasks_df = pd.DataFrame(
        {"task_index": np.array([0], dtype=np.int64)},
        index=pd.Index([RIGID_NEW_TASK], name="task"),
    )
    tasks_df.to_parquet(dst_dir / "meta/tasks.parquet")

    # Write updated meta/info.json (dtype="video", shape=[480, 640, 3], flat names lists)
    out_info = json.loads(json.dumps(src_info))
    out_info["fps"] = TARGET_FPS
    out_info["total_frames"] = new_total_frames
    out_info["total_episodes"] = num_eps
    out_info["total_tasks"] = 1
    out_info["splits"] = {"train": f"0:{num_eps}"}

    for k, ft in out_info["features"].items():
        if k in RIGID_CAMERA_KEYS:
            ft["dtype"] = "video"
            ft["shape"] = [480, 640, 3]
            ft["names"] = ["height", "width", "channels"]
            ft.pop("fps", None)
            ft.pop("video_info", None)
            ft["info"] = build_video_info_dict(640, 480)
        else:
            if "fps" in ft:
                ft["fps"] = TARGET_FPS
            # Flatten nested names lists like [["left_waist", ...]] -> ["left_waist", ...]
            if isinstance(ft.get("names"), list) and len(ft["names"]) == 1 and isinstance(ft["names"][0], list):
                ft["names"] = list(ft["names"][0])
    (dst_dir / "meta/info.json").write_text(json.dumps(out_info, indent=4), encoding="utf-8")

    elapsed = time.time() - t0
    del out_data_tbl, ep_tbl, out_ep_tbl
    gc.collect()
    print(f"[{subset}] DONE in {elapsed:.1f}s.", flush=True)
    return {
        "subset": subset,
        "episodes": num_eps,
        "orig_frames": orig_total_frames,
        "new_frames": new_total_frames,
        "elapsed_s": round(elapsed, 1),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Convert ALOHA 50 Hz subsets to exact 25 Hz LeRobot v3.0.")
    parser.add_argument("--src-root", default="/mnt/dataset1/aloha")
    parser.add_argument("--dst-root", default="/mnt/dataset1/aloha_25hz")
    parser.add_argument("--subsets", nargs="*", default=ALL_SUBSETS, help="Subset names to convert")
    parser.add_argument(
        "--gpu",
        type=str,
        default="auto",
        help="CUDA GPU index for NVENC, or 'auto' to inherit CUDA_VISIBLE_DEVICES (default: auto)",
    )
    parser.add_argument("--workers", type=int, default=3, help="Max concurrent NVENC workers (capped at 3)")
    parser.add_argument("--overwrite", action="store_true", help="Overwrite existing target subset directory")
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    gpu_spec = normalize_gpu_spec(args.gpu)

    src_root = Path(args.src_root)
    dst_root = Path(args.dst_root)
    dst_root.mkdir(parents=True, exist_ok=True)

    t_all = time.time()
    summaries = []
    for subset in args.subsets:
        src_dir = src_root / subset
        dst_dir = dst_root / subset
        assert src_dir.is_dir(), f"Source subset not found: {src_dir}"
        if subset == RIGID_SUBSET:
            res = convert_rigid_multi_pick(src_dir, dst_dir, gpu_id=gpu_spec, overwrite=args.overwrite)
        else:
            res = convert_video_subset(
                src_dir,
                dst_dir,
                gpu_id=gpu_spec,
                max_workers=min(args.workers, 3),
                overwrite=args.overwrite,
            )
        summaries.append(res)

    print("\n================ CONVERSION SUMMARY ================", flush=True)
    for r in summaries:
        print(
            f"  {r['subset']:32s} | eps={r['episodes']:3d} | "
            f"frames: {r['orig_frames']:7,d} -> {r['new_frames']:7,d} | {r['elapsed_s']:5.1f}s",
            flush=True,
        )
    print(f"Total wall time: {time.time() - t_all:.1f}s", flush=True)


if __name__ == "__main__":
    main()

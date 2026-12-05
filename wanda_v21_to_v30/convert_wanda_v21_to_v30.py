#!/usr/bin/env python3
"""Convert LeCAR-Lab/Wanda LeRobot v2.1 datasets to canonical LeRobot v3.0.

Designed for direct ingestion into both LingBot-VLA 2.0 (lerobot 0.4.2 /
torchcodec 0.6.0 approximate seek) and LeRobot 0.6.2 (torchcodec 0.10.0).
Supports both non-destructive output to a new directory and crash-safe
transactional ``--in-place`` conversion (stage -> verify -> atomic swap ->
remove temporary backup so only one dataset directory remains).

Fixes all non-standard Wanda v2.1 schema & video issues:
1. Missing `total_chunks` and extra `metainfo_path`/`annotation_path` in info.json.
2. Non-contiguous `episode_index` (e.g. 510010..544960) -> contiguous 0..N-1.
3. Non-contiguous / duplicate `tasks.jsonl` entries -> deduplicated 0..K-1.
4. Missing `frame_index` column and per-episode resetting `index` column.
5. Scalar `shape: []` in info.json -> canonical `shape: [1]`, float32 timestamps.
6. HEVC B-frames (`has_b_frames=2`) breaking torchcodec 0.6.0 approximate seek
   -> re-encoded with `-bf 0 -g 4` (default `h264-nvenc`) for universal
   compatibility across torchcodec 0.6.0, torchcodec 0.10.0, pyav, and browsers.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import errno
import gc
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import av
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

LOGGER = logging.getLogger("wanda_v21_to_v30")

TRANSIENT_ERRNOS = {errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR}
RMTREE_TRANSIENT_ERRNOS = TRANSIENT_ERRNOS | {errno.ENOTEMPTY, errno.EBUSY}
RETRY_DELAYS = (0.15, 0.3, 0.6, 1.2, 2.0, 4.0, 6.0)
CHUNK_BYTES = 8 * 1024 * 1024  # 8 MiB sequential NFSv3 write chunks

DEFAULT_DATA_PATH = "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet"
DEFAULT_VIDEO_PATH = "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4"
DEFAULT_EPISODES_PATH = "meta/episodes/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet"
DEFAULT_CHUNKS_SIZE = 1000

DEFAULT_LINGBOT_PYTHON = "/home/shawn/miniconda3/envs/lingbotvla/bin/python"
DEFAULT_LEROBOT06_PYTHON = "/home/shawn/miniconda3/envs/lerobot/bin/python"
DEFAULT_LINGBOT_REPO = "/home/shawn/桌面/lingbot-vla-v2"

# Verified physically on Wanda/drop_trash (agibot_g1, 20D):
# - [0:2]   base linear vel x (m/s), angular vel z (rad/s)
# - [2:9]   left arm 7-DoF joints (rad)
# - [9:16]  right arm 7-DoF joints (rad)
# - [16:18] left/right gripper (note: state is raw encoder [0..120], action is [0..1])
# - [18:20] waist pitch, waist lift (cm, [0..35])
WANDA_AGIBOT_G1_20D_NAMES = [
    "base_linear_vel_x",
    "base_angular_vel_z",
    "left_arm_joint_1",
    "left_arm_joint_2",
    "left_arm_joint_3",
    "left_arm_joint_4",
    "left_arm_joint_5",
    "left_arm_joint_6",
    "left_arm_joint_7",
    "right_arm_joint_1",
    "right_arm_joint_2",
    "right_arm_joint_3",
    "right_arm_joint_4",
    "right_arm_joint_5",
    "right_arm_joint_6",
    "right_arm_joint_7",
    "left_gripper",
    "right_gripper",
    "waist_pitch",
    "waist_lift",
]

VIDEO_SIZE_MULTIPLIER = {
    "h264-nvenc": 3.8,
    "libx264": 3.0,
    "hevc-nvenc": 2.8,
    "copy": 1.0,
}

VIDEO_MODE_CODEC = {
    "h264-nvenc": "h264",
    "libx264": "h264",
    "hevc-nvenc": "hevc",
    "copy": None,  # inherit from source
}


@dataclass(frozen=True)
class SourceEpisode:
    new_index: int
    old_index: int
    task_dir: str
    parquet_path: Path
    video_paths: dict[str, Path]
    length: int
    tasks: list[str]
    source_meta: dict[str, Any] | None


def nfs_retry(fn, *args, **kwargs):
    """Retry transient NFSv3 operations (EACCES/ESTALE/EAGAIN/EINTR)."""
    last_exc: OSError | None = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            return fn(*args, **kwargs)
        except OSError as exc:
            if exc.errno not in TRANSIENT_ERRNOS or attempt == len(RETRY_DELAYS):
                raise
            last_exc = exc
            delay = RETRY_DELAYS[attempt]
            LOGGER.warning("Transient NFS error (%s), retrying in %.2fs...", exc, delay)
            time.sleep(delay)
    if last_exc is not None:
        raise last_exc


def check_nas_mount(path: Path) -> None:
    """Prevent writing to local root disk if /mnt/nas_platform is unmounted."""
    resolved = path.expanduser().resolve(strict=False)
    for prefix in (Path("/mnt/nas_platform"), Path("/mnt/dataset1"), Path("/mnt/dataset2")):
        if resolved == prefix or prefix in resolved.parents:
            if not os.path.ismount(str(prefix)):
                raise RuntimeError(f"Refusing to write to {resolved}: {prefix} is not mounted!")


def check_work_dir_not_tmpfs(work_dir: Path, max_episodes: int | None) -> None:
    """Block full conversions from staging into 16 GiB /tmp tmpfs."""
    if max_episodes is not None and max_episodes <= 50:
        return
    resolved = work_dir.expanduser().resolve(strict=False)
    if resolved == Path("/tmp") or Path("/tmp") in resolved.parents:
        raise RuntimeError(
            f"Refusing to use tmpfs work directory {resolved} for large conversion; "
            "pass --work-dir on NVMe (e.g. ~/.cache/wanda_v21_to_v30)."
        )


def nfs_safe_write_bytes(dst: Path, data: bytes) -> None:
    """Atomic write without chmod/copy2, safe on UGREEN NFSv3."""
    nfs_retry(dst.parent.mkdir, parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.part")
    def _write():
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, dst)
    nfs_retry(_write)


def nfs_safe_stream_copy(src: Path, dst: Path) -> None:
    """Copy a local file to NFS using 8 MiB sequential chunks + fsync + atomic rename."""
    expected_size = src.stat().st_size
    nfs_retry(dst.parent.mkdir, parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.part")

    def _copy():
        written = 0
        with open(src, "rb") as fin, open(tmp, "wb") as fout:
            while True:
                buf = fin.read(CHUNK_BYTES)
                if not buf:
                    break
                fout.write(buf)
                written += len(buf)
            fout.flush()
            os.fsync(fout.fileno())
        if written != expected_size or tmp.stat().st_size != expected_size:
            raise OSError(f"Size mismatch copying {src} -> {tmp}: {written} != {expected_size}")
        os.replace(tmp, dst)

    nfs_retry(_copy)


def nfs_safe_rmtree(path: Path) -> None:
    """Remove a directory tree with retries for transient NFSv3 errors."""
    if not path.exists() and not path.is_symlink():
        return
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            shutil.rmtree(path)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            if exc.errno not in RMTREE_TRANSIENT_ERRNOS or attempt == len(RETRY_DELAYS):
                raise
            delay = RETRY_DELAYS[attempt]
            LOGGER.warning("Transient NFS error removing %s (%s), retrying in %.2fs...", path, exc, delay)
            time.sleep(delay)


def resolve_convert_paths(
    src_root: Path,
    dst_root: Path | None,
    *,
    in_place: bool,
    keep_backup: bool,
    max_episodes: int | None,
) -> tuple[Path, Path, Path, Path | None]:
    """Validate and resolve (src_root, dst_root, staging_root, backup_root)."""
    src = src_root.expanduser().resolve()
    if in_place:
        if max_episodes is not None:
            raise ValueError(
                "Refusing to combine --in-place with --max-episodes to prevent accidentally truncating the source dataset."
            )
        if dst_root is not None:
            dst = dst_root.expanduser().resolve(strict=False)
            if dst != src:
                raise ValueError(
                    f"--in-place requires dst_root to be omitted or equal to src_root ({src}), got {dst}"
                )
        dst = src
        staging = src.with_name(f".{src.name}.v30.incoming")
        backup = src.with_name(f".{src.name}.v21.old")
        return src, dst, staging, backup

    if keep_backup:
        raise ValueError("--keep-backup can only be used together with --in-place")
    if dst_root is None:
        raise ValueError("dst_root is required unless --in-place is specified")
    dst = dst_root.expanduser().resolve(strict=False)
    if dst == src:
        raise ValueError(
            f"dst_root equals src_root ({src}); pass --in-place to convert directly on the original dataset."
        )
    staging = dst.with_name(f".{dst.name}.incoming")
    return src, dst, staging, None


def publish_in_place(
    src_root: Path,
    staging_root: Path,
    backup_root: Path,
    *,
    expected_episodes: int,
    keep_backup: bool,
) -> None:
    """Atomically swap verified staging_root into src_root with rollback protection."""
    staged_info = staging_root / "meta/info.json"
    if not staged_info.is_file():
        raise RuntimeError(f"Refusing in-place swap: missing staged {staged_info}")
    if backup_root.exists():
        raise FileExistsError(f"Backup path already exists before swap: {backup_root}")

    LOGGER.info("In-place swap: moving original v2.1 %s -> %s", src_root, backup_root)
    nfs_retry(os.rename, src_root, backup_root)
    try:
        LOGGER.info("In-place swap: promoting staged v3.0 %s -> %s", staging_root, src_root)
        nfs_retry(os.rename, staging_root, src_root)
    except Exception:
        LOGGER.error("In-place promotion failed! Rolling back %s -> %s", backup_root, src_root)
        if not src_root.exists() and backup_root.exists():
            nfs_retry(os.rename, backup_root, src_root)
        raise

    live_info = json.loads((src_root / "meta/info.json").read_text(encoding="utf-8"))
    if live_info.get("codebase_version") != "v3.0" or int(live_info.get("total_episodes", -1)) != expected_episodes:
        raise RuntimeError(
            f"Post-swap sanity check failed at {src_root}; keeping backup at {backup_root}: {live_info}"
        )

    if keep_backup:
        LOGGER.info("In-place swap complete. Original v2.1 backup retained at %s (--keep-backup)", backup_root)
    else:
        LOGGER.info("In-place swap verified. Removing temporary v2.1 backup %s ...", backup_root)
        nfs_safe_rmtree(backup_root)
        LOGGER.info("Removed temporary v2.1 backup %s; only %s remains.", backup_root, src_root)


def detect_nvidia_gpus() -> int:
    try:
        out = subprocess.check_output(["nvidia-smi", "-L"], text=True, stderr=subprocess.DEVNULL)
        lines = [line for line in out.splitlines() if line.strip().startswith("GPU ")]
        return len(lines)
    except Exception:
        return 0


def probe_video(path: Path) -> dict[str, Any]:
    """Probe exact frame count, codec, fps, dimensions, and has_b_frames via ffprobe."""
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=codec_name,width,height,pix_fmt,r_frame_rate,avg_frame_rate,nb_frames,has_b_frames,duration",
        "-of",
        "json",
        str(path),
    ]
    out = subprocess.check_output(cmd, text=True)
    streams = json.loads(out).get("streams", [])
    if not streams:
        raise RuntimeError(f"No video stream found in {path}")
    s = streams[0]
    nb_frames = int(s["nb_frames"]) if s.get("nb_frames") not in (None, "N/A", "") else None
    if nb_frames is None:
        with av.open(str(path)) as container:
            vstream = container.streams.video[0]
            nb_frames = vstream.frames or sum(1 for pkt in container.demux(vstream) if pkt.dts is not None)
    return {
        "codec_name": s.get("codec_name"),
        "width": int(s["width"]),
        "height": int(s["height"]),
        "pix_fmt": s.get("pix_fmt"),
        "avg_frame_rate": s.get("avg_frame_rate"),
        "nb_frames": int(nb_frames),
        "has_b_frames": int(s.get("has_b_frames") or 0),
    }


def fast_probe_frame_count(path: Path) -> tuple[int, int]:
    """Fast header-only frame count and byte size using PyAV."""
    def _open():
        size = path.stat().st_size
        with av.open(str(path)) as container:
            stream = container.streams.video[0]
            frames = stream.frames
            if not frames:
                frames = sum(1 for pkt in container.demux(stream) if pkt.dts is not None)
            return int(frames), int(size)
    return nfs_retry(_open)


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def discover_source_dataset(
    src_root: Path, max_episodes: int | None = None
) -> tuple[dict[str, Any], list[str], dict[int, int], list[SourceEpisode]]:
    """Load and validate a Wanda LeRobot v2.1 source directory."""
    info_path = src_root / "meta/info.json"
    if not info_path.is_file():
        raise FileNotFoundError(f"Missing {info_path}")
    info = json.loads(info_path.read_text(encoding="utf-8"))
    version = info.get("codebase_version")
    if version != "v2.1":
        raise ValueError(f"Expected codebase_version='v2.1', got {version!r} at {src_root}")

    fps = int(round(float(info["fps"])))
    if abs(float(info["fps"]) - fps) > 1e-6:
        raise ValueError(f"Non-integer FPS {info['fps']} is not supported cleanly.")

    video_keys = sorted(k for k, ft in info["features"].items() if ft["dtype"] == "video")
    if not video_keys:
        raise ValueError(f"No video features found in {info_path}")

    # Deduplicate tasks.jsonl into contiguous 0..K-1
    raw_tasks = load_jsonl(src_root / "meta/tasks.jsonl")
    unique_tasks: list[str] = []
    task_text_to_new_id: dict[str, int] = {}
    old_task_id_to_new_id: dict[int, int] = {}
    for row in sorted(raw_tasks, key=lambda r: int(r["task_index"])):
        text = str(row["task"]).strip()
        if not text:
            raise ValueError(f"Empty task string in tasks.jsonl: {row}")
        if text not in task_text_to_new_id:
            task_text_to_new_id[text] = len(unique_tasks)
            unique_tasks.append(text)
        old_task_id_to_new_id[int(row["task_index"])] = task_text_to_new_id[text]

    raw_episodes = sorted(load_jsonl(src_root / "meta/episodes.jsonl"), key=lambda r: int(r["episode_index"]))
    data_paths = sorted((src_root / "data").glob("*/*.parquet"))
    if len(data_paths) != len(raw_episodes):
        raise ValueError(f"Parquet count ({len(data_paths)}) != episodes.jsonl count ({len(raw_episodes)})")

    mapping_by_old_id: dict[int, dict[str, Any]] = {}
    mapping_path = src_root / "episode_mapping.json"
    if mapping_path.is_file():
        mapping_raw = json.loads(mapping_path.read_text(encoding="utf-8"))
        if isinstance(mapping_raw, list):
            for entry in mapping_raw:
                if isinstance(entry, dict) and "ep_idx" in entry:
                    mapping_by_old_id[int(entry["ep_idx"])] = entry

    # Pre-scan video directories once per (task_dir, video_key) instead of O(N) NFS stat RPCs
    video_dir_cache: dict[tuple[str, str], set[str]] = {}

    def _video_exists(task_dir: str, vk: str, filename: str) -> bool:
        key = (task_dir, vk)
        if key not in video_dir_cache:
            vdir = src_root / "videos" / task_dir / vk
            if not vdir.is_dir():
                video_dir_cache[key] = set()
            else:
                video_dir_cache[key] = nfs_retry(lambda: {entry.name for entry in os.scandir(vdir)})
        return filename in video_dir_cache[key]

    episodes: list[SourceEpisode] = []
    limit = len(data_paths) if max_episodes is None else min(len(data_paths), max_episodes)
    ep_re = re.compile(r"episode_(\d+)\.parquet$")

    for new_idx in range(limit):
        dp = data_paths[new_idx]
        ep_row = raw_episodes[new_idx]
        m = ep_re.search(dp.name)
        if not m:
            raise ValueError(f"Unexpected parquet filename: {dp}")
        file_ep_id = int(m.group(1))
        meta_ep_id = int(ep_row["episode_index"])
        if file_ep_id != meta_ep_id:
            raise ValueError(
                f"Episode ordering mismatch at index {new_idx}: file={file_ep_id} vs episodes.jsonl={meta_ep_id}"
            )
        task_dir = dp.parent.name
        vpaths: dict[str, Path] = {}
        mp4_name = f"{dp.stem}.mp4"
        for vk in video_keys:
            if not _video_exists(task_dir, vk, mp4_name):
                raise FileNotFoundError(f"Missing video file: {src_root / 'videos' / task_dir / vk / mp4_name}")
            vpaths[vk] = src_root / "videos" / task_dir / vk / mp4_name

        ep_tasks = [str(t).strip() for t in ep_row.get("tasks", []) if str(t).strip()]
        if not ep_tasks:
            raise ValueError(f"Episode {meta_ep_id} has empty tasks list")
        for t in ep_tasks:
            if t not in task_text_to_new_id:
                task_text_to_new_id[t] = len(unique_tasks)
                unique_tasks.append(t)

        episodes.append(
            SourceEpisode(
                new_index=new_idx,
                old_index=meta_ep_id,
                task_dir=task_dir,
                parquet_path=dp,
                video_paths=vpaths,
                length=int(ep_row["length"]),
                tasks=ep_tasks,
                source_meta=mapping_by_old_id.get(meta_ep_id),
            )
        )

    return info, unique_tasks, old_task_id_to_new_id, episodes


class RunningFeatureStats:
    """Exact float64 parallel accumulator for global feature statistics."""

    def __init__(self, dim: int):
        self.dim = dim
        self.count = 0
        self.mean = np.zeros(dim, dtype=np.float64)
        self.m2 = np.zeros(dim, dtype=np.float64)
        self.min_val = np.full(dim, np.inf, dtype=np.float64)
        self.max_val = np.full(dim, -np.inf, dtype=np.float64)

    def update(self, arr_2d: np.ndarray) -> dict[str, list]:
        """Update with (N, dim) float64 array and return per-episode stats dict."""
        x = np.asarray(arr_2d, dtype=np.float64)
        if x.ndim == 1:
            x = x[:, None]
        n = x.shape[0]
        if n == 0:
            raise ValueError("Empty episode array")
        ep_min = x.min(axis=0)
        ep_max = x.max(axis=0)
        ep_mean = x.mean(axis=0)
        ep_m2 = np.sum((x - ep_mean) ** 2, axis=0)
        ep_std = np.sqrt(np.maximum(0.0, ep_m2 / n))

        # Chan's parallel update for global mean & M2
        if self.count == 0:
            self.count = n
            self.mean = ep_mean.copy()
            self.m2 = ep_m2.copy()
            self.min_val = ep_min.copy()
            self.max_val = ep_max.copy()
        else:
            total = self.count + n
            delta = ep_mean - self.mean
            self.mean = self.mean + delta * (n / total)
            self.m2 = self.m2 + ep_m2 + (delta ** 2) * (self.count * n / total)
            self.count = total
            self.min_val = np.minimum(self.min_val, ep_min)
            self.max_val = np.maximum(self.max_val, ep_max)

        return {
            "min": ep_min.tolist(),
            "max": ep_max.tolist(),
            "mean": ep_mean.tolist(),
            "std": ep_std.tolist(),
            "count": [int(n)],
        }

    def finalize(self) -> dict[str, list]:
        std = np.sqrt(np.maximum(0.0, self.m2 / max(1, self.count)))
        return {
            "min": self.min_val.tolist(),
            "max": self.max_val.tolist(),
            "mean": self.mean.tolist(),
            "std": std.tolist(),
            "count": [int(self.count)],
        }


def build_data_arrow_schema(vector_features: list[tuple[str, int]]) -> pa.Schema:
    fields = [pa.field(name, pa.list_(pa.float32())) for name, _ in vector_features]
    fields.extend(
        [
            pa.field("timestamp", pa.float32()),
            pa.field("frame_index", pa.int64()),
            pa.field("episode_index", pa.int64()),
            pa.field("index", pa.int64()),
            pa.field("task_index", pa.int64()),
        ]
    )
    return pa.schema(fields)


def convert_data_shards(
    episodes: list[SourceEpisode],
    info: dict[str, Any],
    old_task_id_to_new_id: dict[int, int],
    task_text_to_new_id: dict[str, int],
    staging_root: Path,
    work_dir: Path,
    data_file_size_mb: int,
    resume: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, dict[str, list]]], dict[str, dict[str, list]]]:
    """Normalize parquets, rewrite indices, shard at data_file_size_mb, and compute stats."""
    fps = int(round(float(info["fps"])))
    scalar_names = {"timestamp", "frame_index", "episode_index", "index", "task_index"}
    vector_features: list[tuple[str, int]] = []
    for key, ft in info["features"].items():
        if ft["dtype"] == "video" or key in scalar_names:
            continue
        shape = ft.get("shape") or []
        if len(shape) != 1:
            raise ValueError(f"Unsupported non-1D feature {key}: {ft}")
        vector_features.append((key, int(shape[0])))

    arrow_schema = build_data_arrow_schema(vector_features)
    all_stat_features = [(k, d) for k, d in vector_features] + [
        ("timestamp", 1),
        ("frame_index", 1),
        ("episode_index", 1),
        ("index", 1),
        ("task_index", 1),
    ]
    global_stats = {name: RunningFeatureStats(dim) for name, dim in all_stat_features}

    episodes_data_meta: list[dict[str, Any]] = []
    per_episode_stats: list[dict[str, dict[str, list]]] = []

    chunk_idx = 0
    file_idx = 0
    global_frame_offset = 0
    acc_tables: list[pa.Table] = []
    acc_est_bytes = 0
    limit_bytes = data_file_size_mb * 1024 * 1024

    def _flush_shard(c_idx: int, f_idx: int, tables: list[pa.Table]) -> None:
        rel = DEFAULT_DATA_PATH.format(chunk_index=c_idx, file_index=f_idx)
        dst = staging_root / rel
        expected_rows = sum(t.num_rows for t in tables)
        if resume and dst.is_file():
            try:
                if pq.read_metadata(dst).num_rows == expected_rows:
                    LOGGER.info("Resume: skipping verified data shard %s (%d rows)", rel, expected_rows)
                    return
            except Exception:
                pass
        combined = pa.concat_tables(tables)
        local_tmp = work_dir / f"data_c{c_idx:03d}_f{f_idx:03d}.parquet"
        local_tmp.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(combined, local_tmp, compression="snappy")
        nfs_safe_stream_copy(local_tmp, dst)
        local_tmp.unlink(missing_ok=True)
        LOGGER.info("Wrote %s (%d rows, %.1f MB)", rel, combined.num_rows, dst.stat().st_size / 1e6)

    for ep in episodes:
        raw_table = nfs_retry(pq.read_table, ep.parquet_path)
        n = raw_table.num_rows
        if n != ep.length:
            raise ValueError(f"Row mismatch in {ep.parquet_path}: parquet={n} vs episodes.jsonl={ep.length}")

        # Validate timestamps strictly match frame_index / fps
        raw_ts = np.asarray(raw_table["timestamp"].to_numpy(zero_copy_only=False), dtype=np.float64)
        expected_ts_f64 = np.arange(n, dtype=np.float64) / float(fps)
        max_ts_err = float(np.abs(raw_ts - expected_ts_f64).max())
        if max_ts_err > 1e-4:
            raise ValueError(f"Timestamp drift {max_ts_err:.6f}s > 1e-4 in {ep.parquet_path}")

        ts_f32 = expected_ts_f64.astype(np.float32)
        frame_idx = np.arange(n, dtype=np.int64)
        ep_idx_col = np.full(n, ep.new_index, dtype=np.int64)
        global_idx_col = np.arange(global_frame_offset, global_frame_offset + n, dtype=np.int64)

        raw_tids = np.asarray(raw_table["task_index"].to_numpy(zero_copy_only=False), dtype=np.int64)
        fallback_tid = task_text_to_new_id[ep.tasks[0]]
        new_tids = np.array(
            [old_task_id_to_new_id.get(int(t), fallback_tid) for t in raw_tids],
            dtype=np.int64,
        )

        ep_stats: dict[str, dict[str, list]] = {}
        arrays: list[pa.Array] = []
        row_bytes_est = n * (4 + 8 * 4)

        for feat_name, dim in vector_features:
            arr_2d = np.asarray(raw_table[feat_name].to_pylist(), dtype=np.float32)
            if arr_2d.shape != (n, dim):
                raise ValueError(f"Unexpected shape for {feat_name} in {ep.parquet_path}: {arr_2d.shape} != {(n, dim)}")
            if np.isnan(arr_2d).any() or np.isinf(arr_2d).any():
                raise ValueError(f"NaN/Inf detected in {feat_name} of {ep.parquet_path}")
            ep_stats[feat_name] = global_stats[feat_name].update(arr_2d)
            flat = pa.array(arr_2d.reshape(-1), type=pa.float32())
            offsets = pa.array(np.arange(0, (n + 1) * dim, dim, dtype=np.int32), type=pa.int32())
            arrays.append(pa.ListArray.from_arrays(offsets, flat))
            row_bytes_est += n * dim * 4

        ep_stats["timestamp"] = global_stats["timestamp"].update(ts_f32)
        ep_stats["frame_index"] = global_stats["frame_index"].update(frame_idx)
        ep_stats["episode_index"] = global_stats["episode_index"].update(ep_idx_col)
        ep_stats["index"] = global_stats["index"].update(global_idx_col)
        ep_stats["task_index"] = global_stats["task_index"].update(new_tids)

        arrays.extend(
            [
                pa.array(ts_f32, type=pa.float32()),
                pa.array(frame_idx, type=pa.int64()),
                pa.array(ep_idx_col, type=pa.int64()),
                pa.array(global_idx_col, type=pa.int64()),
                pa.array(new_tids, type=pa.int64()),
            ]
        )
        ep_table = pa.Table.from_arrays(arrays, schema=arrow_schema)

        # Uncompressed parquet roughly compresses ~2.2x with snappy; use conservative 0.6x factor
        est_parquet_bytes = int(row_bytes_est * 0.6)
        if acc_tables and (acc_est_bytes + est_parquet_bytes >= limit_bytes):
            _flush_shard(chunk_idx, file_idx, acc_tables)
            file_idx += 1
            if file_idx >= DEFAULT_CHUNKS_SIZE:
                chunk_idx += 1
                file_idx = 0
            acc_tables = []
            acc_est_bytes = 0
            gc.collect()

        episodes_data_meta.append(
            {
                "episode_index": ep.new_index,
                "data/chunk_index": chunk_idx,
                "data/file_index": file_idx,
                "dataset_from_index": global_frame_offset,
                "dataset_to_index": global_frame_offset + n,
            }
        )
        per_episode_stats.append(ep_stats)
        acc_tables.append(ep_table)
        acc_est_bytes += est_parquet_bytes
        global_frame_offset += n

        if (ep.new_index + 1) % 500 == 0 or ep.new_index + 1 == len(episodes):
            LOGGER.info("Processed parquets: %d/%d episodes (%d frames)", ep.new_index + 1, len(episodes), global_frame_offset)

    if acc_tables:
        _flush_shard(chunk_idx, file_idx, acc_tables)
        acc_tables.clear()
        gc.collect()

    final_global_stats = {name: acc.finalize() for name, acc in global_stats.items()}
    return episodes_data_meta, per_episode_stats, final_global_stats


def _build_ffmpeg_video_args(video_mode: str, cq: int, gop: int, gpu_id: int) -> list[str]:
    if video_mode == "h264-nvenc":
        return [
            "-c:v", "h264_nvenc",
            "-gpu", str(gpu_id),
            "-preset", "p4",
            "-rc", "vbr",
            "-cq", str(cq),
            "-b:v", "0",
            "-bf", "0",
            "-g", str(gop),
            "-pix_fmt", "yuv420p",
        ]
    if video_mode == "hevc-nvenc":
        return [
            "-c:v", "hevc_nvenc",
            "-gpu", str(gpu_id),
            "-preset", "p4",
            "-rc", "vbr",
            "-cq", str(cq),
            "-b:v", "0",
            "-bf", "0",
            "-g", str(gop),
            "-pix_fmt", "yuv420p",
            "-tag:v", "hvc1",
        ]
    if video_mode == "libx264":
        return [
            "-c:v", "libx264",
            "-preset", "fast",
            "-crf", str(cq),
            "-bf", "0",
            "-g", str(gop),
            "-pix_fmt", "yuv420p",
        ]
    if video_mode == "copy":
        return ["-c:v", "copy"]
    raise ValueError(f"Unsupported video_mode: {video_mode}")


def convert_videos(
    episodes: list[SourceEpisode],
    info: dict[str, Any],
    staging_root: Path,
    work_dir: Path,
    video_file_size_mb: int,
    video_mode: str,
    cq: int,
    gop: int,
    workers: int,
    resume: bool,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Validate source video frame counts, shard, transcode/concat, and verify outputs."""
    fps = int(round(float(info["fps"])))
    video_keys = sorted(k for k, ft in info["features"].items() if ft["dtype"] == "video")

    # Resolve GPU availability
    num_gpus = detect_nvidia_gpus()
    if video_mode in ("h264-nvenc", "hevc-nvenc") and num_gpus == 0:
        LOGGER.warning("No NVIDIA GPU detected; falling back from %s to libx264", video_mode)
        video_mode = "libx264"
    if video_mode == "copy":
        LOGGER.warning(
            "Using --video-mode=copy: source Wanda HEVC B-frames are preserved. "
            "Compatible with lerobot 0.6.2 (torchcodec>=0.10) & pyav, "
            "NOT compatible with lingbotvla torchcodec 0.6.0 seek_mode='approximate'!"
        )

    # 1. Probe all source video frame counts and sizes in parallel
    LOGGER.info("Probing frame counts across %d episodes x %d cameras...", len(episodes), len(video_keys))
    probe_tasks: list[tuple[int, str, Path, int]] = []
    for ep in episodes:
        for vk in video_keys:
            probe_tasks.append((ep.new_index, vk, ep.video_paths[vk], ep.length))

    sizes_by_cam: dict[str, dict[int, int]] = {vk: {} for vk in video_keys}

    def _probe_one(item: tuple[int, str, Path, int]) -> tuple[int, str, int]:
        ep_i, vk, vp, expected_len = item
        nframes, nbytes = fast_probe_frame_count(vp)
        if nframes != expected_len:
            raise ValueError(f"Video frame count mismatch for ep {ep_i} {vp}: video={nframes} != parquet={expected_len}")
        return ep_i, vk, nbytes

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        for ep_i, vk, nbytes in pool.map(_probe_one, probe_tasks):
            sizes_by_cam[vk][ep_i] = nbytes

    LOGGER.info("All %d source videos matched parquet frame counts exactly!", len(probe_tasks))

    # 2. Plan video shards per camera
    limit_bytes = video_file_size_mb * 1024 * 1024
    mult = VIDEO_SIZE_MULTIPLIER[video_mode]
    shard_jobs: list[dict[str, Any]] = []
    ep_video_meta: list[dict[str, Any]] = [{"episode_index": ep.new_index} for ep in episodes]

    for vk in video_keys:
        chunk_idx = 0
        file_idx = 0
        acc_eps: list[SourceEpisode] = []
        acc_est_bytes = 0
        cum_frames = 0

        def _register_shard(c_idx: int, f_idx: int, eps_slice: list[SourceEpisode], total_frames: int) -> None:
            shard_jobs.append(
                {
                    "video_key": vk,
                    "chunk_index": c_idx,
                    "file_index": f_idx,
                    "video_paths": [e.video_paths[vk] for e in eps_slice],
                    "expected_frames": total_frames,
                    "rel_path": DEFAULT_VIDEO_PATH.format(video_key=vk, chunk_index=c_idx, file_index=f_idx),
                }
            )

        for ep in episodes:
            est_bytes = int(sizes_by_cam[vk][ep.new_index] * mult)
            if acc_eps and (acc_est_bytes + est_bytes >= limit_bytes):
                _register_shard(chunk_idx, file_idx, acc_eps, cum_frames)
                file_idx += 1
                if file_idx >= DEFAULT_CHUNKS_SIZE:
                    chunk_idx += 1
                    file_idx = 0
                acc_eps = []
                acc_est_bytes = 0
                cum_frames = 0

            from_ts = float(cum_frames) / float(fps)
            to_ts = float(cum_frames + ep.length) / float(fps)
            ep_video_meta[ep.new_index][f"videos/{vk}/chunk_index"] = chunk_idx
            ep_video_meta[ep.new_index][f"videos/{vk}/file_index"] = file_idx
            ep_video_meta[ep.new_index][f"videos/{vk}/from_timestamp"] = from_ts
            ep_video_meta[ep.new_index][f"videos/{vk}/to_timestamp"] = to_ts

            acc_eps.append(ep)
            acc_est_bytes += est_bytes
            cum_frames += ep.length

        if acc_eps:
            _register_shard(chunk_idx, file_idx, acc_eps, cum_frames)

    LOGGER.info(
        "Planned %d video shards across %d cameras (mode=%s, cq=%d, gop=%d, workers=%d, gpus=%d)",
        len(shard_jobs),
        len(video_keys),
        video_mode,
        cq,
        gop,
        workers,
        num_gpus,
    )

    # 3. Encode / concat shards in parallel (local NVMe temp -> verify -> stream copy to NAS)
    cam_probed_info: dict[str, dict[str, Any]] = {}

    def _run_shard(job_idx: int, job: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        vk = job["video_key"]
        rel_path = job["rel_path"]
        dst = staging_root / rel_path
        expected_frames = job["expected_frames"]

        if resume and dst.is_file():
            try:
                pinfo = probe_video(dst)
                if pinfo["nb_frames"] == expected_frames and (video_mode == "copy" or pinfo["has_b_frames"] == 0):
                    LOGGER.info("Resume: skipping verified video shard %s (%d frames)", rel_path, expected_frames)
                    return vk, pinfo
            except Exception:
                pass

        gpu_id = job_idx % max(1, num_gpus)
        vargs = _build_ffmpeg_video_args(video_mode, cq, gop, gpu_id)
        local_dir = work_dir / "video_shards"
        local_dir.mkdir(parents=True, exist_ok=True)
        stem = f"{vk.replace('.', '_')}_c{job['chunk_index']:03d}_f{job['file_index']:03d}"
        list_file = local_dir / f"{stem}.concat.txt"
        local_mp4 = local_dir / f"{stem}.mp4"

        t0 = time.time()
        try:
            with open(list_file, "w", encoding="utf-8") as lf:
                for vp in job["video_paths"]:
                    escaped = str(vp).replace("'", "'\\''")
                    lf.write(f"file '{escaped}'\n")

            cmd = [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_file),
                *vargs,
                "-an",
                "-movflags",
                "+faststart",
                str(local_mp4),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode != 0:
                raise RuntimeError(f"ffmpeg failed for {rel_path} (rc={res.returncode}): {res.stderr.strip()}")

            pinfo = probe_video(local_mp4)
            if pinfo["nb_frames"] != expected_frames:
                raise RuntimeError(
                    f"Output frame count mismatch for {rel_path}: got {pinfo['nb_frames']} != expected {expected_frames}"
                )
            if video_mode != "copy" and pinfo["has_b_frames"] != 0:
                raise RuntimeError(f"Output {rel_path} unexpectedly contains B-frames (has_b_frames={pinfo['has_b_frames']})")

            nfs_safe_stream_copy(local_mp4, dst)
            dt = time.time() - t0
            mb = local_mp4.stat().st_size / 1e6
            LOGGER.info(
                "[%d/%d] Wrote %s (%d frames, %.1f MB, %.1fs, %.0f fps, gpu=%d)",
                job_idx + 1,
                len(shard_jobs),
                rel_path,
                expected_frames,
                mb,
                dt,
                expected_frames / max(dt, 1e-3),
                gpu_id,
            )
            return vk, pinfo
        finally:
            list_file.unlink(missing_ok=True)
            local_mp4.unlink(missing_ok=True)

    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futs = [pool.submit(_run_shard, idx, job) for idx, job in enumerate(shard_jobs)]
        for fut in concurrent.futures.as_completed(futs):
            vk, pinfo = fut.result()
            if vk not in cam_probed_info:
                cam_probed_info[vk] = pinfo

    return ep_video_meta, cam_probed_info


def write_episodes_parquet(
    episodes: list[SourceEpisode],
    episodes_data_meta: list[dict[str, Any]],
    episodes_video_meta: list[dict[str, Any]],
    per_episode_stats: list[dict[str, dict[str, list]]],
    staging_root: Path,
    work_dir: Path,
) -> None:
    """Write canonical meta/episodes/chunk-000/file-000.parquet."""
    rows: list[dict[str, Any]] = []
    for i, ep in enumerate(episodes):
        row: dict[str, Any] = {}
        row.update(episodes_data_meta[i])
        row.update(episodes_video_meta[i])
        row["tasks"] = ep.tasks
        row["length"] = ep.length
        row["meta/episodes/chunk_index"] = 0
        row["meta/episodes/file_index"] = 0
        for feat_name, stat_dict in per_episode_stats[i].items():
            for stat_key, stat_val in stat_dict.items():
                row[f"stats/{feat_name}/{stat_key}"] = stat_val
        rows.append(row)

    # Build explicit PyArrow schema matching canonical LeRobot v3.0 episodes parquet
    sample = rows[0]
    fields = []
    columns = {}
    for col in sample.keys():
        vals = [r[col] for r in rows]
        if col == "tasks":
            fields.append(pa.field(col, pa.list_(pa.string())))
            columns[col] = pa.array(vals, type=pa.list_(pa.string()))
        elif col.endswith("/from_timestamp") or col.endswith("/to_timestamp"):
            fields.append(pa.field(col, pa.float64()))
            columns[col] = pa.array(vals, type=pa.float64())
        elif col.startswith("stats/") and col.endswith("/count"):
            fields.append(pa.field(col, pa.list_(pa.int64())))
            columns[col] = pa.array(vals, type=pa.list_(pa.int64()))
        elif col.startswith("stats/"):
            fields.append(pa.field(col, pa.list_(pa.float64())))
            columns[col] = pa.array(vals, type=pa.list_(pa.float64()))
        else:
            fields.append(pa.field(col, pa.int64()))
            columns[col] = pa.array(vals, type=pa.int64())

    table = pa.table(columns, schema=pa.schema(fields))
    local_tmp = work_dir / "episodes_c000_f000.parquet"
    local_tmp.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, local_tmp, compression="snappy")
    dst = staging_root / DEFAULT_EPISODES_PATH.format(chunk_index=0, file_index=0)
    nfs_safe_stream_copy(local_tmp, dst)
    local_tmp.unlink(missing_ok=True)
    LOGGER.info("Wrote %s (%d episodes)", dst.relative_to(staging_root), len(rows))


def build_v30_info(
    src_info: dict[str, Any],
    episodes: list[SourceEpisode],
    unique_tasks: list[str],
    cam_probed_info: dict[str, dict[str, Any]],
    data_file_size_mb: int,
    video_file_size_mb: int,
    video_mode: str,
    gop: int,
) -> dict[str, Any]:
    """Build clean canonical LeRobot v3.0 meta/info.json (zero unknown keys)."""
    fps = int(round(float(src_info["fps"])))
    robot_type = src_info.get("robot_type", "agibot_g1")
    total_episodes = len(episodes)
    total_frames = sum(ep.length for ep in episodes)

    features: dict[str, Any] = {}
    # 1. Video features
    for key, ft in src_info["features"].items():
        if ft["dtype"] != "video":
            continue
        pinfo = cam_probed_info[key]
        codec = VIDEO_MODE_CODEC[video_mode] or pinfo["codec_name"] or ft.get("info", {}).get("video.codec", "hevc")
        features[key] = {
            "dtype": "video",
            "shape": [int(pinfo["height"]), int(pinfo["width"]), 3],
            "names": ["height", "width", "channels"],
            "info": {
                "video.height": int(pinfo["height"]),
                "video.width": int(pinfo["width"]),
                "video.codec": codec,
                "video.pix_fmt": pinfo.get("pix_fmt") or "yuv420p",
                "video.is_depth_map": False,
                "video.fps": fps,
                "video.channels": 3,
                "has_audio": False,
            },
        }

    # 2. Vector features
    scalar_names = {"timestamp", "frame_index", "episode_index", "index", "task_index"}
    for key, ft in src_info["features"].items():
        if ft["dtype"] == "video" or key in scalar_names:
            continue
        shape = [int(x) for x in ft["shape"]]
        names = ft.get("names")
        if names is None and robot_type == "agibot_g1" and key in ("observation.state", "action") and shape == [20]:
            names = list(WANDA_AGIBOT_G1_20D_NAMES)
        features[key] = {
            "dtype": "float32",
            "shape": shape,
            "names": names,
            "fps": fps,
        }

    # 3. Canonical scalar bookkeeping features (shape: [1] required by lerobot 0.4/0.5/0.6)
    features["timestamp"] = {"dtype": "float32", "shape": [1], "names": None, "fps": fps}
    features["frame_index"] = {"dtype": "int64", "shape": [1], "names": None, "fps": fps}
    features["episode_index"] = {"dtype": "int64", "shape": [1], "names": None, "fps": fps}
    features["index"] = {"dtype": "int64", "shape": [1], "names": None, "fps": fps}
    features["task_index"] = {"dtype": "int64", "shape": [1], "names": None, "fps": fps}

    return {
        "codebase_version": "v3.0",
        "robot_type": robot_type,
        "total_episodes": total_episodes,
        "total_frames": total_frames,
        "total_tasks": len(unique_tasks),
        "chunks_size": DEFAULT_CHUNKS_SIZE,
        "data_files_size_in_mb": int(data_file_size_mb),
        "video_files_size_in_mb": int(video_file_size_mb),
        "fps": fps,
        "splits": {"train": f"0:{total_episodes}"},
        "data_path": DEFAULT_DATA_PATH,
        "video_path": DEFAULT_VIDEO_PATH,
        "features": features,
    }


def write_tasks_parquet(unique_tasks: list[str], staging_root: Path, work_dir: Path) -> None:
    df_tasks = pd.DataFrame(
        {"task_index": np.arange(len(unique_tasks), dtype=np.int64)},
        index=pd.Index(unique_tasks, name="task"),
    )
    local_tmp = work_dir / "tasks.parquet"
    local_tmp.parent.mkdir(parents=True, exist_ok=True)
    df_tasks.to_parquet(local_tmp)
    nfs_safe_stream_copy(local_tmp, staging_root / "meta/tasks.parquet")
    local_tmp.unlink(missing_ok=True)


def run_verify(
    dataset_root: Path,
    repo_id: str,
    lingbot_python: str | None,
    lerobot06_python: str | None,
    lingbot_repo: str | None,
    robot_config: Path | None,
    expect_torchcodec_06: bool = True,
) -> None:
    """Multi-environment end-to-end verification (structure + lerobot 0.6.2 + lingbot-vla-v2)."""
    info = json.loads((dataset_root / "meta/info.json").read_text(encoding="utf-8"))
    assert info["codebase_version"] == "v3.0", f"Expected v3.0, got {info['codebase_version']}"
    n_eps = int(info["total_episodes"])
    head_shape = info["features"]["observation.images.rgb.head"]["shape"]
    head_h, head_w = int(head_shape[0]), int(head_shape[1])
    sample_eps = sorted({0, n_eps // 2, max(0, n_eps - 1)})
    LOGGER.info("Verifying %s (total_episodes=%d, sample_eps=%s)...", dataset_root, n_eps, sample_eps)

    # 1. Verify on lerobot 0.6.2 (torchcodec 0.10.0)
    if lerobot06_python and Path(lerobot06_python).is_file():
        code_06 = f"""
import lerobot, torch
from lerobot.datasets.lerobot_dataset import LeRobotDataset
fps = {int(info['fps'])}
delta_ts = {{
    'action': [t / fps for t in range(50)],
    'observation.images.rgb.head': [0.0, 49.0 / fps],
    'observation.images.rgb.left_wrist': [0.0],
    'observation.images.rgb.right_wrist': [0.0],
}}
ds = LeRobotDataset({repo_id!r}, root={str(dataset_root)!r}, episodes={sample_eps!r}, delta_timestamps=delta_ts)
assert len(ds) > 0
for idx in sorted({{0, min(49, len(ds)-1), len(ds)-1}}):
    item = ds[idx]
    assert tuple(item['action'].shape) == (50, 20), item['action'].shape
    assert tuple(item['observation.state'].shape) == (20,), item['observation.state'].shape
    assert tuple(item['observation.images.rgb.head'].shape) == (2, 3, {head_h}, {head_w}), item['observation.images.rgb.head'].shape
    assert not torch.isnan(item['action']).any()
    assert not torch.isnan(item['observation.state']).any()
    assert isinstance(item['task'], str) and len(item['task']) > 0
print(f"PASS lerobot {{lerobot.__version__}} (sample_len={{len(ds)}})")
"""
        res = subprocess.run([lerobot06_python, "-c", code_06], capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"lerobot 0.6.2 verification FAILED:\n{res.stdout}\n{res.stderr}")
        LOGGER.info("[VERIFY 0.6.2] %s", res.stdout.strip().splitlines()[-1])

    # 2. Verify on lingbotvla (lerobot 0.4.2 + lingbot-vla-v2 LeRobotDataset + FeatureTransform)
    if lingbot_python and Path(lingbot_python).is_file() and lingbot_repo and Path(lingbot_repo).is_dir():
        backend = "torchcodec" if expect_torchcodec_06 else "pyav"
        robot_cfg_str = str(robot_config) if robot_config and robot_config.is_file() else ""
        code_lb = f"""
import sys, types, yaml, torch, lerobot
sys.path.insert(0, {lingbot_repo!r})
from lingbotvla.data.vla_data.base_dataset import LeRobotDataset as LBLeRobotDataset
from lingbotvla.data.vla_data.utils import FeatureTransform

fps = {int(info['fps'])}
delta_ts = {{
    'action': [t / fps for t in range(50)],
    'observation.images.rgb.head': [0.0, 49.0 / fps],
    'observation.images.rgb.left_wrist': [0.0, 49.0 / fps],
    'observation.images.rgb.right_wrist': [0.0, 49.0 / fps],
}}
ds = LBLeRobotDataset(
    repo_id={repo_id!r},
    root={str(dataset_root)!r},
    episodes={sample_eps!r},
    delta_timestamps=delta_ts,
    video_backend={backend!r},
    tolerance_s=1e-4,
)
assert len(ds) > 0
check_ids = sorted({{0, min(49, len(ds)-1), len(ds)//2, len(ds)-1}})
for idx in check_ids:
    item = ds[idx]
    assert tuple(item['action'].shape) == (50, 20), item['action'].shape
    assert tuple(item['observation.state'].shape) == (20,), item['observation.state'].shape
    assert tuple(item['observation.images.rgb.head'].shape) == (2, 3, {head_h}, {head_w}), item['observation.images.rgb.head'].shape
    assert item['observation.images.rgb.head'].dtype == torch.uint8
    assert isinstance(item['task'], str) and len(item['task']) > 0

robot_cfg_path = {robot_cfg_str!r}
if robot_cfg_path:
    real_cfg = yaml.safe_load(open({str(Path(lingbot_repo) / 'configs/vla/real_robot/real_robot.yaml')!r}))['data']
    real_cfg['joints'] = [str(d) for d in real_cfg['joints']]
    dc = types.SimpleNamespace(**real_cfg)
    ft = FeatureTransform(
        robot_config_path=robot_cfg_path,
        data_config=dc,
        model_config=None,
        processor=None,
        disabled_image_features=False,
        do_nomalize=False,
        chunk_size=50,
        return_item_befor_padding=True,
        use_future_image=True,
    )
    raw_rc = yaml.safe_load(open(robot_cfg_path))
    raw_rc.pop('norm_stats', None)
    ft.check_robot_config(raw_rc)
    out = ft.apply(ds[0])
    assert tuple(out['observation.state.arm.position'].shape) == (14,)
    assert tuple(out['action.arm.position'].shape) == (50, 14)
    assert tuple(out['observation.state.effector.position'].shape) == (2,)
    assert tuple(out['action.effector.position'].shape) == (50, 2)
    assert tuple(out['observation.state.waist.position'].shape) == (2,)
    assert tuple(out['action.waist.position'].shape) == (50, 2)
    assert tuple(out['observation.state.base.position'].shape) == (2,)
    assert tuple(out['action.base.position'].shape) == (50, 2)
    assert tuple(out['observation.images.camera_top'].shape) == (2, 3, {head_h}, {head_w})
    padded = ft.pad_and_concat(out, w_action=True)
    assert tuple(padded['state'].shape) == (51,), padded['state'].shape
    assert tuple(padded['action'].shape) == (50, 51), padded['action'].shape
    assert int(padded['action_joint_mask'].sum().item()) == 20
print(f"PASS lingbot-vla-v2 + lerobot {{lerobot.__version__}} backend={backend} (checked {{len(check_ids)}} frames + FeatureTransform 55D slot check)")
"""
        res = subprocess.run([lingbot_python, "-c", code_lb], capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"lingbot-vla-v2 verification FAILED:\n{res.stdout}\n{res.stderr}")
        LOGGER.info("[VERIFY lingbot-vla-v2] %s", res.stdout.strip().splitlines()[-1])


def cmd_inspect(args: argparse.Namespace) -> None:
    src_root = Path(args.src_root).expanduser().resolve()
    info, unique_tasks, _, episodes = discover_source_dataset(src_root, max_episodes=args.max_episodes)
    video_keys = sorted(k for k, ft in info["features"].items() if ft["dtype"] == "video")
    sample_vid = probe_video(episodes[0].video_paths[video_keys[0]])
    total_frames = sum(e.length for e in episodes)
    short_50 = sum(1 for e in episodes if e.length < 50)
    print(f"Source root      : {src_root}")
    print(f"Codebase version : {info.get('codebase_version')} | robot_type={info.get('robot_type')} | fps={info.get('fps')}")
    print(f"Episodes         : {len(episodes)} (old id range {episodes[0].old_index}..{episodes[-1].old_index})")
    print(f"Total frames     : {total_frames} (min={min(e.length for e in episodes)}, max={max(e.length for e in episodes)}, <50={short_50})")
    print(f"Unique tasks     : {len(unique_tasks)} -> {unique_tasks}")
    print(f"Video keys       : {video_keys}")
    print(f"Sample video[0]  : {sample_vid}")
    if sample_vid["has_b_frames"] > 0:
        print("WARNING: Source videos contain B-frames (has_b_frames > 0). Use --video-mode=h264-nvenc (default) for LingBot-VLA-V2 torchcodec 0.6.0 compatibility.")


def cmd_convert(args: argparse.Namespace) -> None:
    src_root, dst_root, staging_root, backup_root = resolve_convert_paths(
        Path(args.src_root),
        Path(args.dst_root) if args.dst_root is not None else None,
        in_place=args.in_place,
        keep_backup=args.keep_backup,
        max_episodes=args.max_episodes,
    )
    work_dir = Path(args.work_dir).expanduser().resolve(strict=False)

    check_nas_mount(dst_root)
    check_work_dir_not_tmpfs(work_dir, args.max_episodes)

    if args.in_place:
        assert backup_root is not None
        if backup_root.exists():
            if not args.overwrite:
                raise FileExistsError(
                    f"Existing backup directory found: {backup_root}. Inspect/remove it or pass --overwrite."
                )
            LOGGER.warning("Removing stale backup directory due to --overwrite: %s", backup_root)
            nfs_safe_rmtree(backup_root)
        if not args.verify:
            LOGGER.warning(
                "Running --in-place with --no-verify: skipping multi-env verification before replacing %s!",
                src_root,
            )
    elif dst_root.exists():
        if not args.overwrite:
            raise FileExistsError(f"Destination already exists: {dst_root} (pass --overwrite to replace)")
        LOGGER.warning("Removing existing destination due to --overwrite: %s", dst_root)
        nfs_safe_rmtree(dst_root)

    if staging_root.exists() and not args.resume:
        LOGGER.info("Clearing previous staging directory: %s", staging_root)
        nfs_safe_rmtree(staging_root)
    nfs_retry(staging_root.mkdir, parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    t_start = time.time()
    info, unique_tasks, old_task_id_to_new_id, episodes = discover_source_dataset(
        src_root, max_episodes=args.max_episodes
    )
    task_text_to_new_id = {t: i for i, t in enumerate(unique_tasks)}
    LOGGER.info(
        "Loaded %d episodes (%d frames, %d unique tasks) from %s",
        len(episodes),
        sum(e.length for e in episodes),
        len(unique_tasks),
        src_root,
    )

    # Step 1: tasks.parquet
    write_tasks_parquet(unique_tasks, staging_root, work_dir)

    # Step 2: data parquet shards + per-episode/global stats
    episodes_data_meta, per_episode_stats, global_stats = convert_data_shards(
        episodes=episodes,
        info=info,
        old_task_id_to_new_id=old_task_id_to_new_id,
        task_text_to_new_id=task_text_to_new_id,
        staging_root=staging_root,
        work_dir=work_dir,
        data_file_size_mb=args.data_file_size_mb,
        resume=args.resume,
    )

    # Step 3: videos
    episodes_video_meta, cam_probed_info = convert_videos(
        episodes=episodes,
        info=info,
        staging_root=staging_root,
        work_dir=work_dir,
        video_file_size_mb=args.video_file_size_mb,
        video_mode=args.video_mode,
        cq=args.cq,
        gop=args.gop,
        workers=args.workers,
        resume=args.resume,
    )

    # Step 4: meta/episodes parquet, meta/stats.json, meta/info.json
    write_episodes_parquet(
        episodes=episodes,
        episodes_data_meta=episodes_data_meta,
        episodes_video_meta=episodes_video_meta,
        per_episode_stats=per_episode_stats,
        staging_root=staging_root,
        work_dir=work_dir,
    )
    nfs_safe_write_bytes(
        staging_root / "meta/stats.json",
        (json.dumps(global_stats, indent=2) + "\n").encode("utf-8"),
    )
    v30_info = build_v30_info(
        src_info=info,
        episodes=episodes,
        unique_tasks=unique_tasks,
        cam_probed_info=cam_probed_info,
        data_file_size_mb=args.data_file_size_mb,
        video_file_size_mb=args.video_file_size_mb,
        video_mode=args.video_mode,
        gop=args.gop,
    )
    nfs_safe_write_bytes(
        staging_root / "meta/info.json",
        (json.dumps(v30_info, indent=4) + "\n").encode("utf-8"),
    )

    # Step 5: preserve original episode mapping as root sidecar (outside meta/)
    source_mapping = [
        {
            "episode_index": ep.new_index,
            "original_episode_index": ep.old_index,
            "original_task_dir": ep.task_dir,
            "length": ep.length,
            "source": (ep.source_meta or {}).get("source"),
            "original_name": (ep.source_meta or {}).get("original_name"),
        }
        for ep in episodes
    ]
    nfs_safe_write_bytes(
        staging_root / "source_episode_mapping.json",
        (json.dumps(source_mapping, indent=2) + "\n").encode("utf-8"),
    )

    # Step 6: verify staged output BEFORE atomic publish
    if args.verify:
        default_robot_cfg = Path(__file__).resolve().parent / "lingbot_wanda_drop_trash.yaml"
        run_verify(
            dataset_root=staging_root,
            repo_id=args.repo_id,
            lingbot_python=args.lingbot_python,
            lerobot06_python=args.lerobot06_python,
            lingbot_repo=args.lingbot_repo,
            robot_config=default_robot_cfg if default_robot_cfg.is_file() else None,
            expect_torchcodec_06=(args.video_mode != "copy"),
        )

    # Step 7: atomic publish (or crash-safe in-place swap)
    if args.in_place:
        assert backup_root is not None
        publish_in_place(
            src_root=src_root,
            staging_root=staging_root,
            backup_root=backup_root,
            expected_episodes=len(episodes),
            keep_backup=args.keep_backup,
        )
    else:
        nfs_retry(os.rename, staging_root, dst_root)
    LOGGER.info("DONE in %.1fs -> %s", time.time() - t_start, dst_root)


def cmd_verify(args: argparse.Namespace) -> None:
    dataset_root = Path(args.dataset_root).expanduser().resolve()
    default_robot_cfg = Path(__file__).resolve().parent / "lingbot_wanda_drop_trash.yaml"
    robot_cfg = Path(args.robot_config).expanduser().resolve() if args.robot_config else default_robot_cfg
    run_verify(
        dataset_root=dataset_root,
        repo_id=args.repo_id,
        lingbot_python=args.lingbot_python,
        lerobot06_python=args.lerobot06_python,
        lingbot_repo=args.lingbot_repo,
        robot_config=robot_cfg if robot_cfg.is_file() else None,
        expect_torchcodec_06=not args.allow_pyav_only,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Convert LeCAR-Lab/Wanda v2.1 datasets to canonical LeRobot v3.0.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ins = sub.add_parser("inspect", help="Read-only inspection of a Wanda v2.1 subset")
    p_ins.add_argument("src_root", help="Source Wanda subset directory (containing meta/, data/, videos/)")
    p_ins.add_argument("--max-episodes", type=int, default=None)
    p_ins.set_defaults(func=cmd_inspect)

    p_conv = sub.add_parser(
        "convert",
        help="Convert Wanda v2.1 to canonical LeRobot v3.0 (to a new dir, or transactionally with --in-place)",
    )
    p_conv.add_argument("src_root", help="Source Wanda subset directory (e.g. .../Wanda/drop_trash)")
    p_conv.add_argument(
        "dst_root",
        nargs="?",
        default=None,
        help="Destination v3.0 directory (omit when using --in-place)",
    )
    p_conv.add_argument(
        "--in-place",
        action="store_true",
        default=False,
        help="Stage into sibling .<name>.v30.incoming, verify, atomically swap into src_root, and remove temporary v2.1 backup.",
    )
    p_conv.add_argument(
        "--keep-backup",
        action="store_true",
        default=False,
        help="With --in-place, keep the moved original v2.1 directory at .<name>.v21.old instead of deleting it after verified swap.",
    )
    p_conv.add_argument("--repo-id", default="LeCAR-Lab/Wanda")
    p_conv.add_argument(
        "--video-mode",
        choices=("h264-nvenc", "hevc-nvenc", "libx264", "copy"),
        default="h264-nvenc",
        help="Default h264-nvenc strips B-frames (-bf 0 -g 4) for universal torchcodec 0.6.0/0.10.0 + browser compatibility.",
    )
    p_conv.add_argument("--cq", type=int, default=28, help="Quality level (CQ for NVENC, CRF for libx264)")
    p_conv.add_argument("--gop", type=int, default=4, help="Keyframe interval (GOP size)")
    p_conv.add_argument("--data-file-size-mb", type=int, default=100)
    p_conv.add_argument("--video-file-size-mb", type=int, default=500)
    p_conv.add_argument("--workers", type=int, default=2, help="Parallel video encoding workers (distributed across GPUs)")
    p_conv.add_argument("--work-dir", default=str(Path.home() / ".cache/wanda_v21_to_v30"))
    p_conv.add_argument("--max-episodes", type=int, default=None, help="Optional limit for smoke testing")
    p_conv.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    p_conv.add_argument("--verify", action=argparse.BooleanOptionalAction, default=True)
    p_conv.add_argument("--overwrite", action="store_true", default=False)
    p_conv.add_argument("--lingbot-python", default=DEFAULT_LINGBOT_PYTHON)
    p_conv.add_argument("--lerobot06-python", default=DEFAULT_LEROBOT06_PYTHON)
    p_conv.add_argument("--lingbot-repo", default=DEFAULT_LINGBOT_REPO)
    p_conv.set_defaults(func=cmd_convert)

    p_ver = sub.add_parser("verify", help="Verify an already-converted Wanda v3.0 dataset")
    p_ver.add_argument("dataset_root")
    p_ver.add_argument("--repo-id", default="LeCAR-Lab/Wanda")
    p_ver.add_argument("--robot-config", default=None)
    p_ver.add_argument("--allow-pyav-only", action="store_true", default=False)
    p_ver.add_argument("--lingbot-python", default=DEFAULT_LINGBOT_PYTHON)
    p_ver.add_argument("--lerobot06-python", default=DEFAULT_LEROBOT06_PYTHON)
    p_ver.add_argument("--lingbot-repo", default=DEFAULT_LINGBOT_REPO)
    p_ver.set_defaults(func=cmd_verify)

    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    parser = build_parser()
    args = parser.parse_args(argv)
    args.func(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

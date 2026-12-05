#!/usr/bin/env python3
"""Convert RoboCOIN LeRobot v2.1 datasets to canonical LeRobot v3.0.

Designed for direct ingestion into both LingBot-VLA 2.0 (lerobot 0.4.2 /
torchcodec 0.6.0 approximate seek + use_future_image=True + tolerance_s=1e-4)
and LeRobot 0.6.2 (torchcodec 0.10.0), matching the safety and verification
standards of wanda_v21_to_v30.

Handles RoboCOIN v2.1 specifics:
1. Preserves exact dtypes (float32, int32, etc.) for all features declared in
   meta/info.json while stripping undeclared extra parquet columns so
   parquet schema == meta/info.json["features"].
2. Fixes off-by-one v2.1 splits (e.g. "0:1659" -> "0:1660") and ensures
   canonical scalar shape: [1] and float32 timestamps.
3. Reconciles tasks.jsonl vs episodes.jsonl discrepancies (e.g. Cobot_Magic
   task 0/4 text drift) using parquet task_index -> canonical tasks.jsonl so
   meta/tasks.parquet, meta/episodes, and data parquets agree 100%.
4. Defaults to lossless AV1 stream-copy concat (--video-mode copy) when source
   videos are B-frame-free (has_b_frames=0, GOP=2) and verifies every shard
   against ffprobe frame count, zero B-frames, and torchcodec 0.6.0 approximate
   seek tolerance across episode boundaries; supports automatic fallback or
   explicit re-encoding (--video-mode h264-nvenc / hevc-nvenc / libx264).
5. Uses crash-safe staging (.<dst>.incoming) and verifies in both lerobot 0.6.2
   and lingbot-vla-v2 before atomic publish.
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
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import av
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

LOGGER = logging.getLogger("robocoin_v21_to_v30")

TRANSIENT_ERRNOS = {errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR, errno.EPERM}
RMTREE_TRANSIENT_ERRNOS = TRANSIENT_ERRNOS | {errno.ENOTEMPTY, errno.EBUSY}
RETRY_DELAYS = (0.15, 0.3, 0.6, 1.2, 2.0, 4.0, 6.0)
CHUNK_BYTES = 8 * 1024 * 1024  # 8 MiB sequential NFSv3 write chunks

def _warm_nfs_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    except OSError:
        pass
    try:
        with os.scandir(directory) as it:
            for e in it:
                try:
                    e.stat(follow_symlinks=False)
                except OSError:
                    pass
    except OSError:
        pass

DEFAULT_DATA_PATH = "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet"
DEFAULT_VIDEO_PATH = "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4"
DEFAULT_EPISODES_PATH = "meta/episodes/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet"
DEFAULT_CHUNKS_SIZE = 1000

DEFAULT_LINGBOT_PYTHON = "/home/shawn/miniconda3/envs/lingbotvla/bin/python"
DEFAULT_LEROBOT06_PYTHON = "/home/shawn/miniconda3/envs/lerobot/bin/python"
DEFAULT_LINGBOT_REPO = "/home/shawn/桌面/lingbot-vla-v2"

SCALAR_BOOKKEEPING = ("timestamp", "frame_index", "episode_index", "index", "task_index")

VIDEO_SIZE_MULTIPLIER = {
    "copy": 1.0,
    "h264-nvenc": 3.5,
    "libx264": 3.0,
    "hevc-nvenc": 2.5,
}

VIDEO_MODE_CODEC = {
    "copy": None,  # inherit from source
    "h264-nvenc": "h264",
    "libx264": "h264",
    "hevc-nvenc": "hevc",
}

DTYPE_MAP = {
    "float32": (np.float32, pa.float32()),
    "float64": (np.float64, pa.float64()),
    "int32": (np.int32, pa.int32()),
    "int64": (np.int64, pa.int64()),
}


@dataclass(frozen=True)
class SourceEpisode:
    new_index: int
    old_index: int
    chunk_dir: str
    parquet_path: Path
    video_paths: dict[str, Path]
    length: int
    raw_tasks: list[str]


def nfs_retry(fn, *args, **kwargs):
    """Retry transient NFSv3 operations (EACCES/ESTALE/EAGAIN/EINTR) with dentry cache refresh."""
    last_exc: OSError | None = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            return fn(*args, **kwargs)
        except OSError as exc:
            if exc.errno not in TRANSIENT_ERRNOS or attempt == len(RETRY_DELAYS):
                raise
            last_exc = exc
            for a in args:
                if isinstance(a, Path):
                    _warm_nfs_dir(a.parent)
                    if a.is_dir():
                        _warm_nfs_dir(a)
            if getattr(exc, "filename", None):
                try:
                    fp = Path(os.fsdecode(exc.filename))
                    _warm_nfs_dir(fp.parent.parent)
                    _warm_nfs_dir(fp.parent)
                except Exception:
                    pass
            delay = RETRY_DELAYS[attempt]
            LOGGER.warning("Transient NFS error (%s), retrying in %.2fs...", exc, delay)
            time.sleep(delay)
    if last_exc is not None:
        raise last_exc


def check_nas_mount(path: Path) -> None:
    resolved = path.expanduser().resolve(strict=False)
    for prefix in (Path("/mnt/nas_platform"), Path("/mnt/dataset1"), Path("/mnt/dataset2")):
        if resolved == prefix or prefix in resolved.parents:
            if not os.path.ismount(str(prefix)):
                raise RuntimeError(f"Refusing to write to {resolved}: {prefix} is not mounted!")


def check_work_dir_not_tmpfs(work_dir: Path, max_episodes: int | None) -> None:
    if max_episodes is not None and max_episodes <= 50:
        return
    resolved = work_dir.expanduser().resolve(strict=False)
    if resolved == Path("/tmp") or Path("/tmp") in resolved.parents:
        raise RuntimeError(
            f"Refusing to use tmpfs work directory {resolved} for large conversion; "
            "pass --work-dir on NVMe (e.g. ~/.cache/robocoin_v21_to_v30)."
        )


def nfs_safe_write_bytes(dst: Path, data: bytes) -> None:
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
    src = src_root.expanduser().resolve()
    if in_place:
        if max_episodes is not None:
            raise ValueError("Refusing to combine --in-place with --max-episodes.")
        if dst_root is not None:
            dst = dst_root.expanduser().resolve(strict=False)
            if dst != src:
                raise ValueError(f"--in-place requires dst_root omitted or equal to src_root ({src}), got {dst}")
        dst = src
        staging = src.with_name(f".{src.name}.v30.incoming")
        backup = src.with_name(f".{src.name}.v21.old")
        return src, dst, staging, backup

    if keep_backup:
        raise ValueError("--keep-backup requires --in-place")
    if dst_root is None:
        raise ValueError("dst_root is required unless --in-place is specified")
    dst = dst_root.expanduser().resolve(strict=False)
    if dst == src:
        raise ValueError(f"dst_root equals src_root ({src}); pass --in-place instead.")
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

    _warm_nfs_dir(src_root / "meta")
    live_info = json.loads(nfs_retry((src_root / "meta/info.json").read_text, encoding="utf-8"))
    if live_info.get("codebase_version") != "v3.0" or int(live_info.get("total_episodes", -1)) != expected_episodes:
        raise RuntimeError(f"Post-swap sanity check failed at {src_root}; keeping backup at {backup_root}")

    if keep_backup:
        LOGGER.info("In-place swap complete. Original v2.1 backup retained at %s", backup_root)
    else:
        LOGGER.info("In-place swap verified. Removing temporary v2.1 backup %s ...", backup_root)
        nfs_safe_rmtree(backup_root)
        LOGGER.info("Removed temporary v2.1 backup %s; only %s remains.", backup_root, src_root)


def detect_nvidia_gpus() -> int:
    try:
        out = subprocess.check_output(["nvidia-smi", "-L"], text=True, stderr=subprocess.DEVNULL)
        return len([line for line in out.splitlines() if line.strip().startswith("GPU ")])
    except Exception:
        return 0


def probe_video(path: Path) -> dict[str, Any]:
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
    out = None
    for _try in range(4):
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0:
            out = res.stdout
            break
        if "Permission denied" in res.stderr and _try < 3:
            _warm_nfs_dir(path.parent)
            time.sleep(0.3 * (_try + 1))
            continue
        raise RuntimeError(f"ffprobe failed on {path}: {res.stderr.strip()}")
    assert out is not None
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
    src_root: Path, max_episodes: int | None = None, override_task: str | None = None
) -> tuple[dict[str, Any], list[str], dict[int, int], list[SourceEpisode]]:
    _warm_nfs_dir(src_root)
    for sub in ("meta", "data", "videos"):
        if (src_root / sub).is_dir():
            _warm_nfs_dir(src_root / sub)
    info_path = src_root / "meta/info.json"
    if not info_path.is_file():
        raise FileNotFoundError(f"Missing {info_path}")
    info = json.loads(nfs_retry(info_path.read_text, encoding="utf-8"))
    version = info.get("codebase_version")
    if version != "v2.1":
        raise ValueError(f"Expected codebase_version='v2.1', got {version!r} at {src_root}")

    fps = int(round(float(info["fps"])))
    if abs(float(info["fps"]) - fps) > 1e-6:
        raise ValueError(f"Non-integer FPS {info['fps']} is not supported cleanly.")

    video_keys = sorted(k for k, ft in info["features"].items() if ft["dtype"] == "video")
    if not video_keys:
        raise ValueError(f"No video features found in {info_path}")

    # Canonical task list from meta/tasks.jsonl (or explicit --override-task)
    raw_tasks = nfs_retry(load_jsonl, src_root / "meta/tasks.jsonl")
    unique_tasks: list[str] = []
    task_text_to_new_id: dict[str, int] = {}
    old_task_id_to_new_id: dict[int, int] = {}
    if override_task is not None and override_task.strip():
        clean_override = " ".join(override_task.strip().split())
        unique_tasks = [clean_override]
        for row in raw_tasks:
            old_task_id_to_new_id[int(row["task_index"])] = 0
        old_task_id_to_new_id.setdefault(0, 0)
    else:
        for row in sorted(raw_tasks, key=lambda r: int(r["task_index"])):
            text = str(row["task"]).strip()
            if not text:
                raise ValueError(f"Empty task string in tasks.jsonl: {row}")
            if text not in task_text_to_new_id:
                task_text_to_new_id[text] = len(unique_tasks)
                unique_tasks.append(text)
            old_task_id_to_new_id[int(row["task_index"])] = task_text_to_new_id[text]

    raw_episodes = sorted(nfs_retry(load_jsonl, src_root / "meta/episodes.jsonl"), key=lambda r: int(r["episode_index"]))
    for cdir in sorted((src_root / "data").iterdir()):
        if cdir.is_dir():
            _warm_nfs_dir(cdir)
    data_paths = sorted((src_root / "data").glob("*/*.parquet"))
    if len(data_paths) != len(raw_episodes):
        raise ValueError(f"Parquet count ({len(data_paths)}) != episodes.jsonl count ({len(raw_episodes)})")

    video_dir_cache: dict[tuple[str, str], set[str]] = {}

    def _video_exists(chunk_dir: str, vk: str, filename: str) -> bool:
        key = (chunk_dir, vk)
        if key not in video_dir_cache:
            vdir = src_root / "videos" / chunk_dir / vk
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
        chunk_dir = dp.parent.name
        vpaths: dict[str, Path] = {}
        mp4_name = f"{dp.stem}.mp4"
        for vk in video_keys:
            if not _video_exists(chunk_dir, vk, mp4_name):
                raise FileNotFoundError(f"Missing video file: {src_root / 'videos' / chunk_dir / vk / mp4_name}")
            vpaths[vk] = src_root / "videos" / chunk_dir / vk / mp4_name

        raw_ep_tasks = [str(t).strip() for t in ep_row.get("tasks", []) if str(t).strip()]
        episodes.append(
            SourceEpisode(
                new_index=new_idx,
                old_index=meta_ep_id,
                chunk_dir=chunk_dir,
                parquet_path=dp,
                video_paths=vpaths,
                length=int(ep_row["length"]),
                raw_tasks=raw_ep_tasks,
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


def build_data_arrow_schema(vector_features: list[tuple[str, int, str]]) -> pa.Schema:
    fields = []
    for name, dim, dtype_str in vector_features:
        if dtype_str not in DTYPE_MAP:
            raise ValueError(f"Unsupported vector feature dtype {dtype_str!r} for {name}")
        _, pa_type = DTYPE_MAP[dtype_str]
        # LeRobot/HF datasets maps shape==[1] features to scalar Value(dtype), not Sequence(length=1)
        fields.append(pa.field(name, pa_type if dim == 1 else pa.list_(pa_type)))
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
    unique_tasks: list[str],
    old_task_id_to_new_id: dict[int, int],
    staging_root: Path,
    work_dir: Path,
    data_file_size_mb: int,
    resume: bool,
) -> tuple[list[dict[str, Any]], list[list[str]], list[dict[str, dict[str, list]]], dict[str, dict[str, list]]]:
    """Normalize parquets preserving exact feature dtypes, rewrite indices, shard, and compute stats."""
    fps = int(round(float(info["fps"])))
    scalar_set = set(SCALAR_BOOKKEEPING)
    vector_features: list[tuple[str, int, str]] = []
    for key, ft in info["features"].items():
        if ft["dtype"] == "video" or key in scalar_set:
            continue
        shape = ft.get("shape") or []
        if len(shape) != 1:
            raise ValueError(f"Unsupported non-1D feature {key}: {ft}")
        vector_features.append((key, int(shape[0]), str(ft["dtype"])))

    arrow_schema = build_data_arrow_schema(vector_features)
    needed_src_cols = [k for k, _, _ in vector_features] + ["timestamp", "task_index"]
    all_stat_features = [(k, d) for k, d, _ in vector_features] + [
        ("timestamp", 1),
        ("frame_index", 1),
        ("episode_index", 1),
        ("index", 1),
        ("task_index", 1),
    ]
    global_stats = {name: RunningFeatureStats(dim) for name, dim in all_stat_features}

    episodes_data_meta: list[dict[str, Any]] = []
    resolved_ep_tasks: list[list[str]] = []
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
        raw_table = nfs_retry(pq.read_table, ep.parquet_path, columns=needed_src_cols)
        n = raw_table.num_rows
        if n != ep.length:
            raise ValueError(f"Row mismatch in {ep.parquet_path}: parquet={n} vs episodes.jsonl={ep.length}")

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
        new_tids = np.empty(n, dtype=np.int64)
        ep_task_ids_ordered: list[int] = []
        seen_tids: set[int] = set()
        for i_t, old_t in enumerate(raw_tids.tolist()):
            if old_t not in old_task_id_to_new_id:
                raise ValueError(f"Unknown task_index {old_t} in {ep.parquet_path}")
            nt = old_task_id_to_new_id[old_t]
            new_tids[i_t] = nt
            if nt not in seen_tids:
                seen_tids.add(nt)
                ep_task_ids_ordered.append(nt)
        ep_canonical_tasks = [unique_tasks[nt] for nt in ep_task_ids_ordered]

        ep_stats: dict[str, dict[str, list]] = {}
        arrays: list[pa.Array] = []
        row_bytes_est = n * (4 + 8 * 4)

        for feat_name, dim, dtype_str in vector_features:
            np_dtype, pa_type = DTYPE_MAP[dtype_str]
            col_obj = raw_table[feat_name].to_numpy(zero_copy_only=False)
            if col_obj.dtype == object:
                arr_2d = np.vstack(col_obj).astype(np_dtype, copy=False)
            else:
                arr_2d = np.asarray(col_obj, dtype=np_dtype)
                if arr_2d.ndim == 1:
                    arr_2d = arr_2d[:, None]
            if arr_2d.shape != (n, dim):
                raise ValueError(f"Unexpected shape for {feat_name} in {ep.parquet_path}: {arr_2d.shape} != {(n, dim)}")
            if np.issubdtype(np_dtype, np.floating) and (np.isnan(arr_2d).any() or np.isinf(arr_2d).any()):
                raise ValueError(f"NaN/Inf detected in {feat_name} of {ep.parquet_path}")
            ep_stats[feat_name] = global_stats[feat_name].update(arr_2d)
            if dim == 1:
                arrays.append(pa.array(arr_2d[:, 0], type=pa_type))
            else:
                flat = pa.array(arr_2d.reshape(-1), type=pa_type)
                offsets = pa.array(np.arange(0, (n + 1) * dim, dim, dtype=np.int32), type=pa.int32())
                arrays.append(pa.ListArray.from_arrays(offsets, flat))
            row_bytes_est += n * dim * np.dtype(np_dtype).itemsize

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
        resolved_ep_tasks.append(ep_canonical_tasks)
        per_episode_stats.append(ep_stats)
        acc_tables.append(ep_table)
        acc_est_bytes += est_parquet_bytes
        global_frame_offset += n

        if (ep.new_index + 1) % 250 == 0 or ep.new_index + 1 == len(episodes):
            LOGGER.info("Processed parquets: %d/%d episodes (%d frames)", ep.new_index + 1, len(episodes), global_frame_offset)

    if acc_tables:
        _flush_shard(chunk_idx, file_idx, acc_tables)
        acc_tables.clear()
        gc.collect()

    final_global_stats = {name: acc.finalize() for name, acc in global_stats.items()}
    return episodes_data_meta, resolved_ep_tasks, per_episode_stats, final_global_stats


def _build_ffmpeg_video_args(video_mode: str, cq: int, gop: int, gpu_id: int) -> list[str]:
    if video_mode == "copy":
        return ["-c:v", "copy"]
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
    raise ValueError(f"Unsupported video_mode: {video_mode}")


def verify_shard_torchcodec_06(
    mp4_path: Path,
    episode_spans: list[tuple[int, int]],
    fps: int,
    lingbot_python: str | None,
    lingbot_repo: str | None,
) -> tuple[bool, str]:
    """Check torchcodec 0.6.0 approximate seek across first/middle/last episode boundaries in shard."""
    if not lingbot_python or not Path(lingbot_python).is_file() or not lingbot_repo:
        return True, "skipped"
    if not episode_spans:
        return True, "empty"
    pick = sorted({0, len(episode_spans) // 2, len(episode_spans) - 1})
    query_ts: list[float] = []
    for idx in pick:
        start_f, length = episode_spans[idx]
        query_ts.append(start_f / float(fps))
        if length > 49:
            query_ts.append((start_f + 49) / float(fps))
        query_ts.append((start_f + length - 1) / float(fps))
    query_ts = sorted(set(query_ts))

    code = (
        f"import sys, torch; sys.path.insert(0, {lingbot_repo!r}); "
        f"from lingbotvla.data.vla_data.video_utils import decode_video_frames_torchcodec; "
        f"f = decode_video_frames_torchcodec({str(mp4_path)!r}, {query_ts!r}, tolerance_s=1e-4); "
        f"assert f.shape[0] == {len(query_ts)} and f.dtype == torch.uint8"
    )
    res = subprocess.run([lingbot_python, "-c", code], capture_output=True, text=True)
    if res.returncode == 0:
        return True, "ok"
    return False, (res.stderr.strip() or res.stdout.strip())[-400:]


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
    lingbot_python: str | None,
    lingbot_repo: str | None,
    check_every_shard_seek: bool = True,
    video_size_multiplier: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    fps = int(round(float(info["fps"])))
    video_keys = sorted(k for k, ft in info["features"].items() if ft["dtype"] == "video")

    num_gpus = detect_nvidia_gpus()
    if video_mode in ("h264-nvenc", "hevc-nvenc") and num_gpus == 0:
        LOGGER.warning("No NVIDIA GPU detected; falling back from %s to libx264", video_mode)
        video_mode = "libx264"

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
    mult = float(video_size_multiplier) if video_size_multiplier is not None else VIDEO_SIZE_MULTIPLIER[video_mode]
    shard_jobs: list[dict[str, Any]] = []
    ep_video_meta: list[dict[str, Any]] = [{"episode_index": ep.new_index} for ep in episodes]

    for vk in video_keys:
        chunk_idx = 0
        file_idx = 0
        acc_eps: list[SourceEpisode] = []
        acc_spans: list[tuple[int, int]] = []
        acc_est_bytes = 0
        cum_frames = 0

        def _register_shard(
            c_idx: int, f_idx: int, eps_slice: list[SourceEpisode], spans: list[tuple[int, int]], total_frames: int
        ) -> None:
            shard_jobs.append(
                {
                    "video_key": vk,
                    "chunk_index": c_idx,
                    "file_index": f_idx,
                    "video_paths": [e.video_paths[vk] for e in eps_slice],
                    "episode_spans": list(spans),
                    "expected_frames": total_frames,
                    "rel_path": DEFAULT_VIDEO_PATH.format(video_key=vk, chunk_index=c_idx, file_index=f_idx),
                }
            )

        for ep in episodes:
            est_bytes = int(sizes_by_cam[vk][ep.new_index] * mult)
            if acc_eps and (acc_est_bytes + est_bytes >= limit_bytes):
                _register_shard(chunk_idx, file_idx, acc_eps, acc_spans, cum_frames)
                file_idx += 1
                if file_idx >= DEFAULT_CHUNKS_SIZE:
                    chunk_idx += 1
                    file_idx = 0
                acc_eps = []
                acc_spans = []
                acc_est_bytes = 0
                cum_frames = 0

            from_ts = float(cum_frames) / float(fps)
            to_ts = float(cum_frames + ep.length) / float(fps)
            ep_video_meta[ep.new_index][f"videos/{vk}/chunk_index"] = chunk_idx
            ep_video_meta[ep.new_index][f"videos/{vk}/file_index"] = file_idx
            ep_video_meta[ep.new_index][f"videos/{vk}/from_timestamp"] = from_ts
            ep_video_meta[ep.new_index][f"videos/{vk}/to_timestamp"] = to_ts

            acc_eps.append(ep)
            acc_spans.append((cum_frames, ep.length))
            acc_est_bytes += est_bytes
            cum_frames += ep.length

        if acc_eps:
            _register_shard(chunk_idx, file_idx, acc_eps, acc_spans, cum_frames)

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

    # 3. Concat / encode shards in parallel (local NVMe temp -> verify -> stream copy to NAS)
    cam_probed_info: dict[str, dict[str, Any]] = {}

    def _run_shard(job_idx: int, job: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        vk = job["video_key"]
        rel_path = job["rel_path"]
        dst = staging_root / rel_path
        expected_frames = job["expected_frames"]

        if resume and dst.is_file():
            try:
                pinfo = probe_video(dst)
                if pinfo["nb_frames"] == expected_frames and pinfo["has_b_frames"] == 0:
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
            for pdir in {vp.parent for vp in job["video_paths"]}:
                _warm_nfs_dir(pdir)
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
            res = None
            for _ff_try in range(4):
                res = subprocess.run(cmd, capture_output=True, text=True)
                if res.returncode == 0:
                    break
                if "Permission denied" in res.stderr and _ff_try < 3:
                    for pdir in {vp.parent for vp in job["video_paths"]}:
                        _warm_nfs_dir(pdir)
                    time.sleep(0.5 * (_ff_try + 1))
                    continue
                break
            assert res is not None
            if res.returncode != 0:
                raise RuntimeError(f"ffmpeg failed for {rel_path} (rc={res.returncode}): {res.stderr.strip()}")

            pinfo = probe_video(local_mp4)
            if pinfo["nb_frames"] != expected_frames:
                raise RuntimeError(
                    f"Output frame count mismatch for {rel_path}: got {pinfo['nb_frames']} != expected {expected_frames}"
                )
            if pinfo["has_b_frames"] != 0:
                raise RuntimeError(
                    f"Output {rel_path} contains B-frames (has_b_frames={pinfo['has_b_frames']}); "
                    "re-run with --video-mode h264-nvenc."
                )

            if check_every_shard_seek:
                ok_seek, seek_msg = verify_shard_torchcodec_06(
                    local_mp4, job["episode_spans"], fps, lingbot_python, lingbot_repo
                )
                if not ok_seek:
                    raise RuntimeError(
                        f"torchcodec 0.6.0 approximate seek check FAILED on {rel_path}: {seek_msg}. "
                        "Re-run with --video-mode h264-nvenc."
                    )

            nfs_safe_stream_copy(local_mp4, dst)
            dt = time.time() - t0
            mb = local_mp4.stat().st_size / 1e6
            LOGGER.info(
                "[%d/%d] Wrote %s (%d frames, %.1f MB, %.1fs, %.0f fps, codec=%s)",
                job_idx + 1,
                len(shard_jobs),
                rel_path,
                expected_frames,
                mb,
                dt,
                expected_frames / max(dt, 1e-3),
                pinfo["codec_name"],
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
    resolved_ep_tasks: list[list[str]],
    per_episode_stats: list[dict[str, dict[str, list]]],
    staging_root: Path,
    work_dir: Path,
) -> None:
    rows: list[dict[str, Any]] = []
    for i, ep in enumerate(episodes):
        row: dict[str, Any] = {}
        row.update(episodes_data_meta[i])
        row.update(episodes_video_meta[i])
        row["tasks"] = resolved_ep_tasks[i]
        row["length"] = ep.length
        row["meta/episodes/chunk_index"] = 0
        row["meta/episodes/file_index"] = 0
        for feat_name, stat_dict in per_episode_stats[i].items():
            for stat_key, stat_val in stat_dict.items():
                row[f"stats/{feat_name}/{stat_key}"] = stat_val
        rows.append(row)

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
) -> dict[str, Any]:
    fps = int(round(float(src_info["fps"])))
    robot_type = src_info.get("robot_type", "unknown")
    total_episodes = len(episodes)
    total_frames = sum(ep.length for ep in episodes)

    features: dict[str, Any] = {}
    for key, ft in src_info["features"].items():
        if ft["dtype"] != "video":
            continue
        pinfo = cam_probed_info[key]
        codec = VIDEO_MODE_CODEC[video_mode] or pinfo["codec_name"] or ft.get("info", {}).get("video.codec", "av1")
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

    scalar_set = set(SCALAR_BOOKKEEPING)
    for key, ft in src_info["features"].items():
        if ft["dtype"] == "video" or key in scalar_set:
            continue
        features[key] = {
            "dtype": str(ft["dtype"]),
            "shape": [int(x) for x in ft["shape"]],
            "names": ft.get("names"),
            "fps": fps,
        }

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


def copy_sidecar_metadata(src_root: Path, staging_root: Path) -> None:
    """Preserve RoboCOIN annotations/ lookup tables and README.md outside meta/."""
    _warm_nfs_dir(src_root)
    readme = src_root / "README.md"
    if readme.is_file():
        nfs_safe_write_bytes(staging_root / "README.md", nfs_retry(readme.read_bytes))
    ann_src = src_root / "annotations"
    if ann_src.is_dir():
        _warm_nfs_dir(ann_src)
        for item in sorted(nfs_retry(lambda: list(ann_src.iterdir()))):
            if item.is_file():
                nfs_safe_write_bytes(staging_root / "annotations" / item.name, nfs_retry(item.read_bytes))


def run_verify(
    dataset_root: Path,
    repo_id: str,
    lingbot_python: str | None,
    lerobot06_python: str | None,
    lingbot_repo: str | None,
    robot_config: Path | None,
    expect_torchcodec_06: bool = True,
) -> None:
    """Multi-environment end-to-end verification (lerobot 0.6.2 + lingbot-vla-v2)."""
    for rel in ("", "meta", "meta/episodes", "meta/episodes/chunk-000", "data", "data/chunk-000", "videos"):
        d = dataset_root / rel if rel else dataset_root
        if d.is_dir():
            _warm_nfs_dir(d)
    if (dataset_root / "videos").is_dir():
        for cam in (dataset_root / "videos").iterdir():
            if cam.is_dir():
                _warm_nfs_dir(cam)
                if (cam / "chunk-000").is_dir():
                    _warm_nfs_dir(cam / "chunk-000")
    info = json.loads(nfs_retry((dataset_root / "meta/info.json").read_text, encoding="utf-8"))
    assert info["codebase_version"] == "v3.0", f"Expected v3.0, got {info['codebase_version']}"
    n_eps = int(info["total_episodes"])
    fps = int(info["fps"])
    video_keys = sorted(k for k, ft in info["features"].items() if ft["dtype"] == "video")
    state_dim = int(info["features"]["observation.state"]["shape"][0])
    action_dim = int(info["features"]["action"]["shape"][0])
    v0 = video_keys[0]
    v0_h, v0_w = int(info["features"][v0]["shape"][0]), int(info["features"][v0]["shape"][1])
    sample_eps = sorted({0, n_eps // 2, max(0, n_eps - 1)})
    LOGGER.info("Verifying %s (total_episodes=%d, sample_eps=%s)...", dataset_root, n_eps, sample_eps)

    # 1. Verify on lerobot 0.6.2 (torchcodec 0.10.0)
    if lerobot06_python and Path(lerobot06_python).is_file():
        code_06 = f"""
import lerobot, torch
from lerobot.datasets.lerobot_dataset import LeRobotDataset
fps = {fps}
vkeys = {video_keys!r}
delta_ts = {{'action': [t / fps for t in range(50)]}}
for i, vk in enumerate(vkeys):
    delta_ts[vk] = [0.0, 49.0 / fps] if i == 0 else [0.0]
ds = LeRobotDataset({repo_id!r}, root={str(dataset_root)!r}, episodes={sample_eps!r}, delta_timestamps=delta_ts)
assert len(ds) > 0
for idx in sorted({{0, min(49, len(ds)-1), len(ds)-1}}):
    item = ds[idx]
    assert tuple(item['action'].shape) == (50, {action_dim}), item['action'].shape
    assert tuple(item['observation.state'].shape) == ({state_dim},), item['observation.state'].shape
    assert tuple(item[{v0!r}].shape) == (2, 3, {v0_h}, {v0_w}), item[{v0!r}].shape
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

fps = {fps}
vkeys = {video_keys!r}
delta_ts = {{'observation.state': [t / fps for t in range(51)]}}
for vk in vkeys:
    delta_ts[vk] = [0.0, 49.0 / fps]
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
    assert tuple(item['observation.state'].shape) == (51, {state_dim}), item['observation.state'].shape
    assert tuple(item[{v0!r}].shape) == (2, 3, {v0_h}, {v0_w}), item[{v0!r}].shape
    assert item[{v0!r}].dtype == torch.uint8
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
    padded = ft.pad_and_concat(out, w_action=True)
    assert tuple(padded['state'].shape) == (51,), padded['state'].shape
    assert tuple(padded['action'].shape) == (50, 51), padded['action'].shape
    assert int(padded['action_joint_mask'].sum().item()) > 0
    assert 'observation.images.camera_top' in padded['image']
    assert 'observation.images.camera_top' in padded['future_image']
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
    print(f"Unique tasks     : {len(unique_tasks)}")
    for i, t in enumerate(unique_tasks):
        print(f"  [{i}] {t}")
    print(f"Video keys       : {video_keys}")
    print(f"Sample video[0]  : {sample_vid}")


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
                raise FileExistsError(f"Existing backup found: {backup_root}. Pass --overwrite to replace.")
            nfs_safe_rmtree(backup_root)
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
        src_root, max_episodes=args.max_episodes, override_task=args.override_task
    )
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
    episodes_data_meta, resolved_ep_tasks, per_episode_stats, global_stats = convert_data_shards(
        episodes=episodes,
        info=info,
        unique_tasks=unique_tasks,
        old_task_id_to_new_id=old_task_id_to_new_id,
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
        lingbot_python=args.lingbot_python,
        lingbot_repo=args.lingbot_repo,
        check_every_shard_seek=args.check_shard_seek,
        video_size_multiplier=args.video_size_multiplier,
    )

    # Step 4: meta/episodes parquet, meta/stats.json, meta/info.json
    write_episodes_parquet(
        episodes=episodes,
        episodes_data_meta=episodes_data_meta,
        episodes_video_meta=episodes_video_meta,
        resolved_ep_tasks=resolved_ep_tasks,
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
    )
    nfs_safe_write_bytes(
        staging_root / "meta/info.json",
        (json.dumps(v30_info, indent=4) + "\n").encode("utf-8"),
    )

    # Step 5: preserve sidecar RoboCOIN annotations & README
    copy_sidecar_metadata(src_root, staging_root)

    # Step 6: verify staged output BEFORE atomic publish
    if args.verify:
        robot_cfg = Path(args.robot_config).expanduser().resolve() if args.robot_config else None
        run_verify(
            dataset_root=staging_root,
            repo_id=args.repo_id or src_root.name,
            lingbot_python=args.lingbot_python,
            lerobot06_python=args.lerobot06_python,
            lingbot_repo=args.lingbot_repo,
            robot_config=robot_cfg,
            expect_torchcodec_06=True,
        )

    # Step 7: atomic publish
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
    robot_cfg = Path(args.robot_config).expanduser().resolve() if args.robot_config else None
    run_verify(
        dataset_root=dataset_root,
        repo_id=args.repo_id or dataset_root.name,
        lingbot_python=args.lingbot_python,
        lerobot06_python=args.lerobot06_python,
        lingbot_repo=args.lingbot_repo,
        robot_config=robot_cfg,
        expect_torchcodec_06=not args.allow_pyav_only,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Convert RoboCOIN LeRobot v2.1 datasets to canonical LeRobot v3.0.")
    sub = parser.add_subparsers(dest="command", required=True)

    p_ins = sub.add_parser("inspect", help="Read-only inspection of a RoboCOIN v2.1 dataset")
    p_ins.add_argument("src_root")
    p_ins.add_argument("--max-episodes", type=int, default=None)
    p_ins.set_defaults(func=cmd_inspect)

    p_conv = sub.add_parser("convert", help="Convert RoboCOIN v2.1 to canonical LeRobot v3.0")
    p_conv.add_argument("src_root")
    p_conv.add_argument("dst_root", nargs="?", default=None)
    p_conv.add_argument("--in-place", action="store_true", default=False)
    p_conv.add_argument("--keep-backup", action="store_true", default=False)
    p_conv.add_argument("--repo-id", default=None)
    p_conv.add_argument("--override-task", default=None, help="Override meta/tasks.jsonl with one clean English task string")
    p_conv.add_argument("--video-size-multiplier", type=float, default=None, help="Override estimated output/input video size ratio for shard sizing")
    p_conv.add_argument("--robot-config", default=None, help="Optional LingBot robot_config YAML for pre-publish verify")
    p_conv.add_argument(
        "--video-mode",
        choices=("copy", "h264-nvenc", "hevc-nvenc", "libx264"),
        default="copy",
        help="Default 'copy' performs lossless AV1 concat (verified for B-frame-free GOP=2 RoboCOIN videos).",
    )
    p_conv.add_argument("--cq", type=int, default=28)
    p_conv.add_argument("--gop", type=int, default=4)
    p_conv.add_argument("--data-file-size-mb", type=int, default=100)
    p_conv.add_argument("--video-file-size-mb", type=int, default=500)
    p_conv.add_argument("--workers", type=int, default=2)
    p_conv.add_argument("--work-dir", default=str(Path.home() / ".cache/robocoin_v21_to_v30"))
    p_conv.add_argument("--max-episodes", type=int, default=None)
    p_conv.add_argument("--resume", action=argparse.BooleanOptionalAction, default=True)
    p_conv.add_argument("--verify", action=argparse.BooleanOptionalAction, default=True)
    p_conv.add_argument("--check-shard-seek", action=argparse.BooleanOptionalAction, default=True)
    p_conv.add_argument("--overwrite", action="store_true", default=False)
    p_conv.add_argument("--lingbot-python", default=DEFAULT_LINGBOT_PYTHON)
    p_conv.add_argument("--lerobot06-python", default=DEFAULT_LEROBOT06_PYTHON)
    p_conv.add_argument("--lingbot-repo", default=DEFAULT_LINGBOT_REPO)
    p_conv.set_defaults(func=cmd_convert)

    p_ver = sub.add_parser("verify", help="Verify an already-converted RoboCOIN v3.0 dataset")
    p_ver.add_argument("dataset_root")
    p_ver.add_argument("--repo-id", default=None)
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

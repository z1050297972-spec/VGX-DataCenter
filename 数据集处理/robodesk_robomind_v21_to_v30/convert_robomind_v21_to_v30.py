#!/usr/bin/env python3
"""Convert MeituanRobotics/RoboDesk RoboMIND v1.2 (LeRobot v2.1) tasks to LingBot-ready LeRobot v3.0.

Key guarantees for LingBot-VLA 2.0 (lerobot 0.4.2 + torchcodec 0.6.0 approximate seek,
tolerance_s=1e-4, use_future_image=True) and LeRobot 0.6.2:
1. Preserves all declared numeric vector features (observation.state, action,
   joint_position, cartesian_position, gripper_position) with exact dtypes, AND
   preserves RoboDesk string annotation features (global_instruction,
   global_instruction_dense, current_instruction, scene_description) as pa.string()
   (excluded from numeric stats.json / meta/episodes stats). Strips undeclared raw
   columns (e.g. Overall_Speed, Quality) so parquet schema == meta/info.json.
2. Rebuilds canonical meta/tasks.parquet from tasks.jsonl (fixing info.total_tasks=1
   drift), normalizes scalar bookkeeping columns (float32 timestamp, int64 indices),
   and computes exact float64 per-episode + global stats.
3. Re-encodes B-frame H.264 source episodes (has_b_frames=2) into B-frame-free,
   low-GOP H.264 MP4 shards via multi-GPU h264_nvenc (-bf 0 -g 4 -cq 23 -pix_fmt yuv420p),
   verifying exact nb_frames, has_b_frames==0, and torchcodec 0.6.0 approximate seek
   across episode boundaries on every shard.
4. Full transient-NFSv3 retry protection (EACCES/ESTALE/EAGAIN/EINTR) and atomic
   staging (.incoming -> final) for safe NAS publishing.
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
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import av
import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

LOGGER = logging.getLogger("robomind_v21_to_v30")

TRANSIENT_ERRNOS = {errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR}
RMTREE_TRANSIENT_ERRNOS = TRANSIENT_ERRNOS | {errno.ENOTEMPTY, errno.EBUSY}
RETRY_DELAYS = (0.15, 0.3, 0.6, 1.2, 2.0, 4.0, 6.0)
CHUNK_BYTES = 8 * 1024 * 1024

DEFAULT_DATA_PATH = "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet"
DEFAULT_VIDEO_PATH = "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4"
DEFAULT_EPISODES_PATH = "meta/episodes/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet"
DEFAULT_CHUNKS_SIZE = 1000

DEFAULT_LINGBOT_PYTHON = "/home/shawn/miniconda3/envs/lingbotvla/bin/python"
DEFAULT_LEROBOT06_PYTHON = "/home/shawn/miniconda3/envs/lerobot/bin/python"
DEFAULT_LINGBOT_REPO = "/home/shawn/桌面/lingbot-vla-v2"

SCALAR_BOOKKEEPING = ("timestamp", "frame_index", "episode_index", "index", "task_index")

VIDEO_SIZE_MULTIPLIER = {
    "h264-nvenc": 3.5,
    "libx264": 3.0,
    "hevc-nvenc": 2.5,
    "copy": 1.0,
}

VIDEO_MODE_CODEC = {
    "h264-nvenc": "h264",
    "libx264": "h264",
    "hevc-nvenc": "hevc",
    "copy": None,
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


def nfs_read_text(path: Path) -> str:
    return nfs_retry(path.read_text, encoding="utf-8")


def nfs_read_bytes(path: Path) -> bytes:
    return nfs_retry(path.read_bytes)


def check_nas_mount(path: Path) -> None:
    resolved = path.expanduser().resolve(strict=False)
    for prefix in (Path("/mnt/nas_platform"), Path("/mnt/dataset1"), Path("/mnt/dataset2")):
        if resolved == prefix or prefix in resolved.parents:
            if not os.path.ismount(str(prefix)):
                raise RuntimeError(f"Refusing to write to {resolved}: {prefix} is not mounted!")


def nfs_safe_write_bytes(dst: Path, data: bytes) -> None:
    nfs_retry(dst.parent.mkdir, parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.part")

    def _write():
        try:
            with open(tmp, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            try:
                os.chmod(tmp, 0o664)
            except OSError:
                pass
            os.replace(tmp, dst)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    nfs_retry(_write)


def nfs_safe_stream_copy(src: Path, dst: Path) -> None:
    expected_size = src.stat().st_size
    nfs_retry(dst.parent.mkdir, parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.part")

    def _copy():
        try:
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
            try:
                os.chmod(tmp, 0o664)
            except OSError:
                pass
            os.replace(tmp, dst)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise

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
    for attempt in range(len(RETRY_DELAYS) + 1):
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0 and res.stdout.strip():
            out = res.stdout
            break
        if attempt == len(RETRY_DELAYS):
            raise RuntimeError(f"ffprobe failed on {path}: {res.stderr.strip()}")
        time.sleep(RETRY_DELAYS[attempt])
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
    text = nfs_read_text(path)
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def discover_source_dataset(
    src_root: Path, max_episodes: int | None = None
) -> tuple[dict[str, Any], list[str], dict[int, int], list[SourceEpisode]]:
    info_path = src_root / "meta/info.json"
    if not info_path.is_file():
        raise FileNotFoundError(f"Missing {info_path}")
    info = json.loads(nfs_read_text(info_path))
    version = info.get("codebase_version")
    if version != "v2.1":
        raise ValueError(f"Expected codebase_version='v2.1', got {version!r} at {src_root}")

    fps = int(round(float(info["fps"])))
    if abs(float(info["fps"]) - fps) > 1e-6:
        raise ValueError(f"Non-integer FPS {info['fps']} is not supported cleanly.")

    video_keys = sorted(k for k, ft in info["features"].items() if ft["dtype"] == "video")
    if not video_keys:
        raise ValueError(f"No video features found in {info_path}")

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
    data_dir = src_root / "data"
    chunk_dirs = sorted(nfs_retry(lambda: [e.name for e in os.scandir(data_dir) if e.is_dir()]))
    data_paths: list[Path] = []
    for cdir in chunk_dirs:
        cpath = data_dir / cdir
        pfiles = sorted(nfs_retry(lambda p=cpath: [e.name for e in os.scandir(p) if e.name.endswith(".parquet")]))
        for pf in pfiles:
            data_paths.append(cpath / pf)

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
                video_dir_cache[key] = nfs_retry(lambda d=vdir: {entry.name for entry in os.scandir(d)})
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
            raise ValueError(f"Episode ordering mismatch at index {new_idx}: file={file_ep_id} vs episodes.jsonl={meta_ep_id}")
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


def build_data_arrow_schema(
    numeric_features: list[tuple[str, int, str]],
    string_features: list[str],
) -> pa.Schema:
    fields = []
    for name, dim, dtype_str in numeric_features:
        if dtype_str not in DTYPE_MAP:
            raise ValueError(f"Unsupported numeric feature dtype {dtype_str!r} for {name}")
        _, pa_type = DTYPE_MAP[dtype_str]
        fields.append(pa.field(name, pa_type if dim == 1 else pa.list_(pa_type)))
    for name in string_features:
        fields.append(pa.field(name, pa.string()))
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
    keep_string_features: bool = True,
) -> tuple[list[dict[str, Any]], list[list[str]], list[dict[str, dict[str, list]]], dict[str, dict[str, list]]]:
    fps = int(round(float(info["fps"])))
    scalar_set = set(SCALAR_BOOKKEEPING)
    numeric_features: list[tuple[str, int, str]] = []
    string_features: list[str] = []
    for key, ft in info["features"].items():
        if ft["dtype"] == "video" or key in scalar_set:
            continue
        if ft["dtype"] == "string":
            if keep_string_features:
                string_features.append(key)
            continue
        shape = ft.get("shape") or []
        if len(shape) != 1:
            raise ValueError(f"Unsupported non-1D feature {key}: {ft}")
        numeric_features.append((key, int(shape[0]), str(ft["dtype"])))

    # Synthesize contiguous 1D vector features `observation.state.joint_gripper` and
    # `action.joint_gripper` so single-arm robots (where gripper_position has shape [1],
    # which lerobot casts to a 0-D scalar that breaks LingBot's [..., start:end] slicer)
    # work seamlessly with LingBot-VLA 2.0 FeatureTransform and norm_stats.
    feat_dims = {k: d for k, d, _ in numeric_features}
    synth_pairs: list[tuple[str, str, str, int]] = []
    for prefix in ("observation.state", "action"):
        jk = f"{prefix}.joint_position"
        gk = f"{prefix}.gripper_position"
        outk = f"{prefix}.joint_gripper"
        if jk in feat_dims and gk in feat_dims and outk not in feat_dims:
            dim_jg = feat_dims[jk] + feat_dims[gk]
            numeric_features.append((outk, dim_jg, "float32"))
            synth_pairs.append((outk, jk, gk, dim_jg))

    synth_keys = {x[0] for x in synth_pairs}
    arrow_schema = build_data_arrow_schema(numeric_features, string_features)
    needed_src_cols = [k for k, _, _ in numeric_features if k not in synth_keys] + string_features + ["timestamp", "task_index"]
    all_stat_features = [(k, d) for k, d, _ in numeric_features] + [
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

    ts_warn_count = 0
    for ep in episodes:
        raw_table = nfs_retry(pq.read_table, ep.parquet_path, columns=needed_src_cols)
        n = raw_table.num_rows
        if n != ep.length:
            raise ValueError(f"Row mismatch in {ep.parquet_path}: parquet={n} vs episodes.jsonl={ep.length}")

        raw_ts = np.asarray(raw_table["timestamp"].to_numpy(zero_copy_only=False), dtype=np.float64)
        expected_ts_f64 = np.arange(n, dtype=np.float64) / float(fps)
        max_ts_err = float(np.abs(raw_ts - expected_ts_f64).max()) if n > 0 else 0.0
        if max_ts_err > 1e-3:
            ts_warn_count += 1
            if ts_warn_count <= 3:
                LOGGER.warning(
                    "Normalizing raw timestamp drift %.5fs -> exact %d Hz grid in %s",
                    max_ts_err, fps, ep.parquet_path.name,
                )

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
        parsed_arrays: dict[str, np.ndarray] = {}
        synth_map = {outk: (jk, gk) for outk, jk, gk, _ in synth_pairs}

        for feat_name, dim, dtype_str in numeric_features:
            np_dtype, pa_type = DTYPE_MAP[dtype_str]
            if feat_name in synth_map:
                jk, gk = synth_map[feat_name]
                arr_2d = np.concatenate([parsed_arrays[jk], parsed_arrays[gk]], axis=1).astype(np_dtype, copy=False)
            else:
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
            parsed_arrays[feat_name] = arr_2d
            ep_stats[feat_name] = global_stats[feat_name].update(arr_2d)
            if dim == 1:
                arrays.append(pa.array(arr_2d[:, 0], type=pa_type))
            else:
                flat = pa.array(arr_2d.reshape(-1), type=pa_type)
                offsets = pa.array(np.arange(0, (n + 1) * dim, dim, dtype=np.int32), type=pa.int32())
                arrays.append(pa.ListArray.from_arrays(offsets, flat))
            row_bytes_est += n * dim * np.dtype(np_dtype).itemsize

        for sname in string_features:
            vals = raw_table[sname].to_pylist()
            clean_vals = ["" if v is None else str(v) for v in vals]
            arrays.append(pa.array(clean_vals, type=pa.string()))
            row_bytes_est += sum(len(s) for s in clean_vals)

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

        est_parquet_bytes = int(row_bytes_est * 0.5)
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
    gpu_id_override: int | None,
    resume: bool,
    lingbot_python: str | None,
    lingbot_repo: str | None,
    check_every_shard_seek: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    fps = int(round(float(info["fps"])))
    video_keys = sorted(k for k, ft in info["features"].items() if ft["dtype"] == "video")

    num_gpus = detect_nvidia_gpus()
    if video_mode in ("h264-nvenc", "hevc-nvenc") and num_gpus == 0:
        LOGGER.warning("No NVIDIA GPU detected; falling back from %s to libx264", video_mode)
        video_mode = "libx264"

    # 1. Probe all source video frame counts and sizes in parallel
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

    # 2. Plan video shards per camera
    limit_bytes = video_file_size_mb * 1024 * 1024
    mult = VIDEO_SIZE_MULTIPLIER[video_mode]
    shard_jobs: list[dict[str, Any]] = []
    ep_video_meta: list[dict[str, Any]] = [{"episode_index": ep.new_index} for ep in episodes]

    for vk in video_keys:
        chunk_idx = 0
        file_idx = 0
        acc_eps: list[SourceEpisode] = []
        acc_spans: list[tuple[int, int]] = []
        acc_est_bytes = 0
        cum_frames = 0

        def _register_shard(c_idx, f_idx, eps_slice, spans, total_frames):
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
                    return vk, pinfo
            except Exception:
                pass

        gpu_id = gpu_id_override if gpu_id_override is not None else (job_idx % max(1, num_gpus))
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
                "-r",
                str(fps),
                "-an",
                "-movflags",
                "+faststart",
                str(local_mp4),
            ]
            # Retry ffmpeg once or twice on transient NFS EACCES reading input mp4s
            last_err = ""
            for att in range(4):
                res = subprocess.run(cmd, capture_output=True, text=True)
                if res.returncode == 0:
                    break
                last_err = res.stderr.strip()
                if att < 3 and ("Permission denied" in last_err or "Input/output error" in last_err or "Stale file handle" in last_err):
                    time.sleep(0.5 * (att + 1))
                    continue
                raise RuntimeError(f"ffmpeg failed for {rel_path} (rc={res.returncode}): {last_err}")

            pinfo = probe_video(local_mp4)
            if pinfo["nb_frames"] != expected_frames:
                raise RuntimeError(
                    f"Output frame count mismatch for {rel_path}: got {pinfo['nb_frames']} != expected {expected_frames}"
                )
            if pinfo["has_b_frames"] != 0:
                raise RuntimeError(f"Output {rel_path} contains B-frames (has_b_frames={pinfo['has_b_frames']})")

            if check_every_shard_seek:
                ok_seek, seek_msg = verify_shard_torchcodec_06(
                    local_mp4, job["episode_spans"], fps, lingbot_python, lingbot_repo
                )
                if not ok_seek:
                    raise RuntimeError(f"torchcodec 0.6.0 approximate seek FAILED on {rel_path}: {seek_msg}")

            nfs_safe_stream_copy(local_mp4, dst)
            dt = time.time() - t0
            mb = local_mp4.stat().st_size / 1e6
            LOGGER.info(
                "[%d/%d] Wrote %s (%d frames, %.1f MB, %.1fs, %.0f fps, gpu=%d, codec=%s)",
                job_idx + 1,
                len(shard_jobs),
                rel_path,
                expected_frames,
                mb,
                dt,
                expected_frames / max(dt, 1e-3),
                gpu_id,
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


def build_v30_info(
    src_info: dict[str, Any],
    episodes: list[SourceEpisode],
    unique_tasks: list[str],
    cam_probed_info: dict[str, dict[str, Any]],
    data_file_size_mb: int,
    video_file_size_mb: int,
    video_mode: str,
    keep_string_features: bool = True,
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
        codec = VIDEO_MODE_CODEC[video_mode] or pinfo["codec_name"] or "h264"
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
    string_keys: list[str] = []
    for key, ft in src_info["features"].items():
        if ft["dtype"] == "video" or key in scalar_set:
            continue
        if ft["dtype"] == "string":
            if keep_string_features:
                string_keys.append(key)
            continue
        features[key] = {
            "dtype": str(ft["dtype"]),
            "shape": [int(x) for x in ft["shape"]],
            "names": ft.get("names"),
            "fps": fps,
        }

    # Keep exact column order matching build_data_arrow_schema:
    # numeric features -> synthesized joint_gripper -> string features -> scalar bookkeeping
    for prefix in ("observation.state", "action"):
        jk = f"{prefix}.joint_position"
        gk = f"{prefix}.gripper_position"
        outk = f"{prefix}.joint_gripper"
        if jk in features and gk in features and outk not in features:
            dim_jg = int(features[jk]["shape"][0]) + int(features[gk]["shape"][0])
            features[outk] = {"dtype": "float32", "shape": [dim_jg], "names": None, "fps": fps}

    for key in string_keys:
        features[key] = {"dtype": "string", "shape": [1], "names": None, "fps": fps}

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
) -> None:
    info = json.loads(nfs_read_text(dataset_root / "meta/info.json"))
    assert info["codebase_version"] == "v3.0"
    n_eps = int(info["total_episodes"])
    fps = int(info["fps"])
    video_keys = sorted(k for k, ft in info["features"].items() if ft["dtype"] == "video")
    state_dim = int(info["features"]["observation.state"]["shape"][0])
    joint_dim = int(info["features"]["observation.state.joint_position"]["shape"][0])
    jg_dim = int(info["features"]["observation.state.joint_gripper"]["shape"][0])
    v0 = video_keys[0]
    v0_h, v0_w = int(info["features"][v0]["shape"][0]), int(info["features"][v0]["shape"][1])
    sample_eps = sorted({0, n_eps // 2, max(0, n_eps - 1)})

    if lingbot_python and Path(lingbot_python).is_file() and lingbot_repo and Path(lingbot_repo).is_dir():
        code_lb = f"""
import sys, torch, lerobot
from torch.utils.data import DataLoader
sys.path.insert(0, {lingbot_repo!r})
from lingbotvla.data.vla_data.base_dataset import LeRobotDataset as LBLeRobotDataset

fps = {fps}
vkeys = {video_keys!r}
delta_ts = {{'action.joint_gripper': [t / fps for t in range(50)]}}
for vk in vkeys:
    delta_ts[vk] = [0.0, 49.0 / fps]
ds = LBLeRobotDataset(
    repo_id={repo_id!r},
    root={str(dataset_root)!r},
    episodes={sample_eps!r},
    delta_timestamps=delta_ts,
    video_backend='torchcodec',
    tolerance_s=1e-4,
)
assert len(ds) > 0
for idx in sorted({{0, min(49, len(ds)-1), len(ds)-1}}):
    item = ds[idx]
    assert tuple(item['observation.state'].shape) == ({state_dim},), item['observation.state'].shape
    assert tuple(item['observation.state.joint_gripper'].shape) == ({jg_dim},), item['observation.state.joint_gripper'].shape
    assert tuple(item['action.joint_gripper'].shape) == (50, {jg_dim}), item['action.joint_gripper'].shape
    assert tuple(item[{v0!r}].shape) == (2, 3, {v0_h}, {v0_w}), item[{v0!r}].shape
    assert item[{v0!r}].dtype == torch.uint8
    assert isinstance(item['task'], str) and len(item['task']) > 0
# Also test PyTorch DataLoader batching (ensuring string columns collate cleanly!)
batch = next(iter(DataLoader(ds, batch_size=min(2, len(ds)), shuffle=False)))
assert batch['action.joint_gripper'].shape[1:] == (50, {jg_dim})
print(f"PASS lingbot-vla-v2 lerobot={{lerobot.__version__}} sample_len={{len(ds)}}")
"""
        res = subprocess.run([lingbot_python, "-c", code_lb], capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"lingbot-vla-v2 verify FAILED for {dataset_root}:\n{res.stdout}\n{res.stderr}")
        LOGGER.info("[VERIFY lingbot-vla-v2] %s", res.stdout.strip().splitlines()[-1])

    if lerobot06_python and Path(lerobot06_python).is_file():
        code_06 = f"""
import lerobot, torch
from lerobot.datasets.lerobot_dataset import LeRobotDataset
fps = {fps}
vkeys = {video_keys!r}
delta_ts = {{'action.joint_position': [t / fps for t in range(50)]}}
for i, vk in enumerate(vkeys):
    delta_ts[vk] = [0.0, 49.0 / fps] if i == 0 else [0.0]
ds = LeRobotDataset({repo_id!r}, root={str(dataset_root)!r}, episodes={sample_eps!r}, delta_timestamps=delta_ts)
item = ds[0]
assert tuple(item['action.joint_position'].shape) == (50, {joint_dim})
assert tuple(item[{v0!r}].shape) == (2, 3, {v0_h}, {v0_w})
assert isinstance(item['task'], str) and len(item['task']) > 0
print(f"PASS lerobot={{lerobot.__version__}} sample_len={{len(ds)}}")
"""
        res = subprocess.run([lerobot06_python, "-c", code_06], capture_output=True, text=True)
        if res.returncode != 0:
            raise RuntimeError(f"lerobot 0.6.2 verify FAILED for {dataset_root}:\n{res.stdout}\n{res.stderr}")
        LOGGER.info("[VERIFY lerobot 0.6.2] %s", res.stdout.strip().splitlines()[-1])


def convert_single_task(
    src_root: Path,
    dst_root: Path,
    *,
    work_dir: Path,
    video_mode: str = "h264-nvenc",
    cq: int = 28,
    gop: int = 4,
    data_file_size_mb: int = 100,
    video_file_size_mb: int = 500,
    workers: int = 3,
    gpu_id: int | None = None,
    resume: bool = True,
    verify: bool = True,
    verify_lerobot06: bool = False,
    check_shard_seek: bool = True,
    overwrite: bool = False,
    keep_string_features: bool = True,
    lingbot_python: str = DEFAULT_LINGBOT_PYTHON,
    lerobot06_python: str = DEFAULT_LEROBOT06_PYTHON,
    lingbot_repo: str = DEFAULT_LINGBOT_REPO,
) -> dict[str, Any]:
    src = src_root.expanduser().resolve()
    dst = dst_root.expanduser().resolve(strict=False)
    check_nas_mount(dst)

    if dst.exists():
        if not overwrite:
            raise FileExistsError(f"Destination already exists: {dst}")
        nfs_safe_rmtree(dst)

    staging = dst.with_name(f".{dst.name}.incoming")
    if staging.exists() and not resume:
        nfs_safe_rmtree(staging)
    nfs_retry(staging.mkdir, parents=True, exist_ok=True)
    work_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    info, unique_tasks, old_task_id_to_new_id, episodes = discover_source_dataset(src)
    write_tasks_parquet(unique_tasks, staging, work_dir)
    episodes_data_meta, resolved_ep_tasks, per_episode_stats, global_stats = convert_data_shards(
        episodes=episodes,
        info=info,
        unique_tasks=unique_tasks,
        old_task_id_to_new_id=old_task_id_to_new_id,
        staging_root=staging,
        work_dir=work_dir,
        data_file_size_mb=data_file_size_mb,
        resume=resume,
        keep_string_features=keep_string_features,
    )
    episodes_video_meta, cam_probed_info = convert_videos(
        episodes=episodes,
        info=info,
        staging_root=staging,
        work_dir=work_dir,
        video_file_size_mb=video_file_size_mb,
        video_mode=video_mode,
        cq=cq,
        gop=gop,
        workers=workers,
        gpu_id_override=gpu_id,
        resume=resume,
        lingbot_python=lingbot_python,
        lingbot_repo=lingbot_repo,
        check_every_shard_seek=check_shard_seek,
    )
    write_episodes_parquet(
        episodes=episodes,
        episodes_data_meta=episodes_data_meta,
        episodes_video_meta=episodes_video_meta,
        resolved_ep_tasks=resolved_ep_tasks,
        per_episode_stats=per_episode_stats,
        staging_root=staging,
        work_dir=work_dir,
    )
    nfs_safe_write_bytes(
        staging / "meta/stats.json",
        (json.dumps(global_stats, indent=2) + "\n").encode("utf-8"),
    )
    v30_info = build_v30_info(
        src_info=info,
        episodes=episodes,
        unique_tasks=unique_tasks,
        cam_probed_info=cam_probed_info,
        data_file_size_mb=data_file_size_mb,
        video_file_size_mb=video_file_size_mb,
        video_mode=video_mode,
        keep_string_features=keep_string_features,
    )
    nfs_safe_write_bytes(
        staging / "meta/info.json",
        (json.dumps(v30_info, indent=4) + "\n").encode("utf-8"),
    )

    if verify:
        run_verify(
            dataset_root=staging,
            repo_id=str(staging),
            lingbot_python=lingbot_python,
            lerobot06_python=lerobot06_python if verify_lerobot06 else None,
            lingbot_repo=lingbot_repo,
        )

    nfs_retry(os.rename, staging, dst)
    elapsed = round(time.time() - t0, 2)
    return {
        "src": str(src),
        "dst": str(dst),
        "episodes": len(episodes),
        "frames": int(v30_info["total_frames"]),
        "tasks": len(unique_tasks),
        "elapsed_s": elapsed,
    }


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    p = argparse.ArgumentParser(description="Convert a RoboDesk RoboMIND v2.1 task to LingBot-ready LeRobot v3.0")
    p.add_argument("src_root", type=Path)
    p.add_argument("dst_root", type=Path)
    p.add_argument("--work-dir", type=Path, default=Path.home() / ".cache/robodesk_robomind_v30")
    p.add_argument("--video-mode", choices=("h264-nvenc", "libx264", "hevc-nvenc", "copy"), default="h264-nvenc")
    p.add_argument("--cq", type=int, default=28)
    p.add_argument("--gop", type=int, default=4)
    p.add_argument("--workers", type=int, default=3)
    p.add_argument("--gpu-id", type=int, default=None)
    p.add_argument("--overwrite", action="store_true")
    p.add_argument("--verify-lerobot06", action="store_true")
    p.add_argument("--no-verify", action="store_true")
    p.add_argument("--no-string-features", action="store_true")
    args = p.parse_args()

    res = convert_single_task(
        args.src_root,
        args.dst_root,
        work_dir=args.work_dir,
        video_mode=args.video_mode,
        cq=args.cq,
        gop=args.gop,
        workers=args.workers,
        gpu_id=args.gpu_id,
        verify=not args.no_verify,
        verify_lerobot06=args.verify_lerobot06,
        overwrite=args.overwrite,
        keep_string_features=not args.no_string_features,
    )
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Production EgoSuite-LightWheel 3-Camera LeRobot v3.0 Repacker for LingBot-VLA 2.0.

Repacks per-episode EgoSuite-LightWheel LeRobot v3.0 directories from
`/mnt/nas_platform/EgoSuite-LightWheel` (EgoSuite-LightWheel ONLY) into merged,
shard-aligned LeRobot v3.0 dataset(s) grouped by integer FPS bucket:
  - egosuite_30hz (29.0 <= fps <= 31.0 -> exact 30 Hz)
  - egosuite_25hz (24.0 <= fps <= 26.0 -> exact 25 Hz)
  - egosuite_36hz (35.0 <= fps <= 37.0 -> exact 36 Hz)

Key properties:
  - 3 views ONLY: head_left (480x364), left_wrist (480x384), right_wrist (480x384),
    exact 1/4 downscale via GPU NVDEC (h264_cuvid) + scale_cuda + h264_nvenc
    (with CPU decode + NVENC and libx264 fallbacks on per-clip decode error).
  - Exact constant target_fps per shard with verified nb_frames == sum(ep_lens)
    and 0.0000s timestamp drift across concatenated episodes.
  - 21D float32 world-frame observation.state:
      [head_left_cam_xyz(3), head_left_cam_xyzw(4),
       left_wrist_xyz(3),    left_wrist_xyzw(4),
       right_wrist_xyz(3),   right_wrist_xyzw(4)]
    with wxyz -> xyzw conversion, unit-norm validation, and qw >= 0 canonicalization.
  - Per-frame pure-English prompts from annotation.json (active subtask description
    with fallback to episode_description, concise <72 tokens).
  - Resumable, shard-atomic checkpointing, NFSv3 cold-LOOKUP retry & page-cache
    eviction, multi-GPU worker scheduling, and bounded low RAM (<4 GB).
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import suppress
import ctypes
from dataclasses import dataclass
import errno
import gc
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
import threading
import time
from typing import Any, Callable, TypeVar

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

# ---------------------------------------------------------------------------
# Constants & Bucket Specifications
# ---------------------------------------------------------------------------

BUCKETS: dict[str, tuple[int, float, float]] = {
    "30hz": (30, 29.0, 31.0),
    "25hz": (25, 24.0, 26.0),
    "36hz": (36, 35.0, 37.0),
}

# Exact 1/4 resolutions of source cameras (1920x1456 -> 480x364, 1920x1536 -> 480x384)
CAMERAS: tuple[tuple[str, int, int], ...] = (
    ("observation.images.head_left", 480, 364),
    ("observation.images.left_wrist", 480, 384),
    ("observation.images.right_wrist", 480, 384),
)

STATE_FEATURE_NAMES: list[str] = [
    "head_left_cam_x", "head_left_cam_y", "head_left_cam_z",
    "head_left_cam_qx", "head_left_cam_qy", "head_left_cam_qz", "head_left_cam_qw",
    "left_wrist_x", "left_wrist_y", "left_wrist_z",
    "left_wrist_qx", "left_wrist_qy", "left_wrist_qz", "left_wrist_qw",
    "right_wrist_x", "right_wrist_y", "right_wrist_z",
    "right_wrist_qx", "right_wrist_qy", "right_wrist_qz", "right_wrist_qw",
]

SRC_PARQUET_COLS: list[str] = [
    "timestamp",
    "observation.state.head_left_camera_position",
    "observation.state.head_left_camera_rotation",
    "observation.state.hand_left_world",
    "observation.state.hand_left_world_rotation",
    "observation.state.hand_right_world",
    "observation.state.hand_right_world_rotation",
]

CHUNKS_SIZE = 1000
MAX_PROMPT_WORDS = 50
MAX_PROMPT_CHARS = 300

# ---------------------------------------------------------------------------
# NFSv3 Resilient I/O (adapted from egopro2lerobot/fsio.py)
# ---------------------------------------------------------------------------

_NOATIME = getattr(os, "O_NOATIME", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_FADV_DONTNEED = getattr(os, "POSIX_FADV_DONTNEED", None)

_TRANSIENT_ERRNOS = frozenset({errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR})
_REFRESH_ERRNOS = frozenset({errno.EACCES, errno.ESTALE})
_INFRA_ERRNOS = frozenset({
    errno.EACCES, errno.EPERM, errno.EIO, errno.ESTALE, errno.ENOSPC,
    errno.ENOTCONN, errno.ETIMEDOUT, errno.EHOSTUNREACH, errno.ENETUNREACH,
    errno.EAGAIN, errno.EROFS,
})
RETRY_DELAYS_S: tuple[float, ...] = (0.05, 0.2, 0.5, 1.5, 3.0, 4.0, 5.0)

_REFRESH_LOCK = threading.Lock()
_REFRESHED_AT: dict[Path, float] = {}
_T = TypeVar("_T")


class InfraIOError(RuntimeError):
    """Storage / NFS / disk-space infrastructure error that must halt the run."""


def is_infra_io_error(error: BaseException) -> bool:
    if isinstance(error, (InfraIOError, PermissionError)):
        return True
    if isinstance(error, OSError):
        return error.errno in _INFRA_ERRNOS
    return False


def evict_directory_cache(directory: Path) -> None:
    if _FADV_DONTNEED is None or not hasattr(os, "posix_fadvise"):
        return
    with suppress(OSError):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | _CLOEXEC)
        try:
            os.posix_fadvise(fd, 0, 0, _FADV_DONTNEED)
        finally:
            os.close(fd)


def evict_file_cache_path(path: Path) -> None:
    if _FADV_DONTNEED is None or not hasattr(os, "posix_fadvise"):
        return
    with suppress(OSError):
        fd = os.open(path, os.O_RDONLY | _CLOEXEC)
        try:
            os.posix_fadvise(fd, 0, 0, _FADV_DONTNEED)
        finally:
            os.close(fd)


def refresh_parent_cache(path: str | Path) -> None:
    """Evict parent dir page cache + scandir + lstat to clear UGREEN NAS NFSv3 0o000 cache."""
    target = Path(path)
    parent = target.parent
    if parent == target:
        return
    with _REFRESH_LOCK:
        now = time.monotonic()
        if now - _REFRESHED_AT.get(parent, 0.0) < 0.8:
            return
        evict_directory_cache(parent)
        with suppress(OSError), os.scandir(parent) as entries:
            for entry in entries:
                with suppress(OSError):
                    entry.stat(follow_symlinks=False)
        _REFRESHED_AT[parent] = time.monotonic()


def retry_nfs(
    op: Callable[[], _T],
    *,
    refresh_path: str | Path | None = None,
    delays: tuple[float, ...] = RETRY_DELAYS_S,
) -> _T:
    for attempt in range(len(delays) + 1):
        try:
            return op()
        except OSError as err:
            if err.errno not in _TRANSIENT_ERRNOS or attempt >= len(delays):
                raise
            if refresh_path is not None and err.errno in _REFRESH_ERRNOS:
                rp = Path(refresh_path)
                refresh_parent_cache(rp)
                if rp.parent != rp.parent.parent:
                    refresh_parent_cache(rp.parent)
            time.sleep(delays[attempt])
    raise AssertionError("unreachable")


def open_fd_ro(path: str | Path) -> int:
    flags = os.O_RDONLY | _CLOEXEC | _NOFOLLOW
    use_noatime = bool(_NOATIME)

    def _open() -> int:
        nonlocal use_noatime
        if use_noatime:
            try:
                return os.open(path, flags | _NOATIME)
            except OSError as err:
                if err.errno != errno.EPERM:
                    raise
                use_noatime = False
        return os.open(path, flags)

    return retry_nfs(_open, refresh_path=path)


def warm_nfs_file(path: Path) -> int:
    """Verify file is readable over NFSv3 (forces fresh LOOKUP attrs before external ffmpeg open)."""
    def _warm() -> int:
        fd = open_fd_ro(path)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Not a regular file: {path}")
            _ = os.pread(fd, 16, 0)
            return st.st_size
        finally:
            os.close(fd)

    return retry_nfs(_warm, refresh_path=path)


def read_text_nfs(path: Path) -> str:
    def _read() -> str:
        fd = open_fd_ro(path)
        try:
            with os.fdopen(fd, "rb") as fp:
                raw = fp.read()
            return raw.decode("utf-8")
        except BaseException:
            with suppress(OSError):
                os.close(fd)
            raise

    return retry_nfs(_read, refresh_path=path)


def read_parquet_nfs(path: Path, columns: list[str] | None = None) -> pa.Table:
    def _read() -> pa.Table:
        fd = open_fd_ro(path)
        try:
            with os.fdopen(fd, "rb") as fp:
                tbl = pq.read_table(fp, columns=columns)
            evict_file_cache_path(path)
            return tbl
        except BaseException:
            with suppress(OSError):
                os.close(fd)
            raise

    return retry_nfs(_read, refresh_path=path)


def write_json_atomic(path: Path, obj: Any, *, indent: int | None = 2) -> None:
    def _write() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(obj, f, indent=indent, ensure_ascii=False)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(path)
        except BaseException:
            with suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise

    retry_nfs(_write, refresh_path=path)


def write_parquet_atomic(path: Path, table: pa.Table) -> None:
    def _write() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            pq.write_table(table, tmp, compression="snappy")
            fd = os.open(tmp, os.O_RDONLY | _CLOEXEC)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            tmp.replace(path)
        except BaseException:
            with suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise

    retry_nfs(_write, refresh_path=path)


def trim_process_memory() -> None:
    with suppress(Exception):
        pa.default_memory_pool().release_unused()
    gc.collect()
    with suppress(Exception):
        ctypes.CDLL("libc.so.6").malloc_trim(0)


# ---------------------------------------------------------------------------
# Episode Discovery & Bucket Grouping
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EpisodeSpec:
    task: str
    uuid: str
    ep_dir: Path
    source_fps: float
    est_frames: int


def classify_bucket(fps: float) -> str | None:
    for bname, (_, lo, hi) in BUCKETS.items():
        if lo <= fps <= hi:
            return bname
    return None


def discover_episodes(
    src_root: Path,
    journal_path: Path | None,
    buckets: list[str],
    force_scan: bool = False,
) -> dict[str, list[EpisodeSpec]]:
    wanted = set(buckets)
    grouped: dict[str, list[EpisodeSpec]] = {b: [] for b in buckets}

    if not force_scan and journal_path is not None and journal_path.is_file():
        seen: dict[tuple[str, str], dict[str, Any]] = {}
        with journal_path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                if rec.get("op") != "complete":
                    continue
                seen[(rec["task"], rec["uuid"])] = rec

        for key in sorted(seen.keys()):
            rec = seen[key]
            fps = float(rec.get("fps", 0.0))
            bname = classify_bucket(fps)
            if bname not in wanted:
                continue
            task, uid = key
            grouped[bname].append(
                EpisodeSpec(
                    task=task,
                    uuid=uid,
                    ep_dir=src_root / task / uid,
                    source_fps=fps,
                    est_frames=int(rec.get("frames", 0)),
                )
            )
        return grouped

    # Fallback: scan src_root/<task>/<uuid>/meta/info.json
    task_names = sorted(
        e.name
        for e in retry_nfs(lambda: list(os.scandir(src_root)), refresh_path=src_root)
        if e.is_dir(follow_symlinks=False)
    )
    for task in task_names:
        tdir = src_root / task
        uuids = sorted(
            e.name
            for e in retry_nfs(lambda d=tdir: list(os.scandir(d)), refresh_path=tdir)
            if e.is_dir(follow_symlinks=False)
        )
        for uid in uuids:
            ep_dir = tdir / uid
            info_p = ep_dir / "meta/info.json"
            try:
                info = json.loads(read_text_nfs(info_p))
            except FileNotFoundError:
                continue
            fps = float(info.get("fps", 0.0))
            bname = classify_bucket(fps)
            if bname not in wanted:
                continue
            grouped[bname].append(
                EpisodeSpec(
                    task=task,
                    uuid=uid,
                    ep_dir=ep_dir,
                    source_fps=fps,
                    est_frames=int(info.get("total_frames", 0)),
                )
            )
    return grouped


# ---------------------------------------------------------------------------
# Prompt Cleaning & Per-Frame Subtask Mapping
# ---------------------------------------------------------------------------

_PUNCT_TRANSLATE = str.maketrans({
    "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\u2013": "-", "\u2014": "-", "\u00a0": " ",
})


def clean_english_prompt(text: str) -> str:
    if not text:
        return ""
    s = text.translate(_PUNCT_TRANSLATE)
    # Strip any non-ASCII artifacts to guarantee pure ASCII English
    s = s.encode("ascii", errors="ignore").decode("ascii")
    s = " ".join(s.split()).strip()
    if not s:
        return ""
    words = s.split(" ")
    if len(words) > MAX_PROMPT_WORDS:
        s = " ".join(words[:MAX_PROMPT_WORDS]).rstrip(",;:")
    if len(s) > MAX_PROMPT_CHARS:
        s = s[:MAX_PROMPT_CHARS].rsplit(" ", 1)[0].rstrip(",;:")
    return s


def build_per_frame_prompts(ep: EpisodeSpec, src_timestamps: np.ndarray) -> list[str]:
    n = len(src_timestamps)
    ann_path = ep.ep_dir / "annotation.json"
    ep_desc = ""
    subtasks: list[tuple[float, float, str]] = []

    if retry_nfs(lambda: ann_path.is_file(), refresh_path=ann_path):
        ann = json.loads(read_text_nfs(ann_path))
        ep_desc = clean_english_prompt(str(ann.get("episode_description") or ""))
        for sub in ann.get("subtask_annotations") or []:
            desc = clean_english_prompt(str(sub.get("description") or ""))
            if not desc:
                continue
            try:
                st = float(sub["start_time"])
                et = float(sub["end_time"])
            except (KeyError, TypeError, ValueError):
                continue
            if et > st:
                subtasks.append((st, et, desc))

    if not ep_desc:
        # Fallback to source meta/tasks.parquet (often already English-translated)
        tp = ep.ep_dir / "meta/tasks.parquet"
        if retry_nfs(lambda: tp.is_file(), refresh_path=tp):
            tdf = read_parquet_nfs(tp).to_pandas()
            if len(tdf) > 0:
                ep_desc = clean_english_prompt(str(tdf.index[0]))
    if not ep_desc:
        ep_desc = clean_english_prompt(ep.task) or "Complete the manipulation task."

    prompts = [ep_desc] * n
    if not subtasks:
        return prompts

    # Sort by start_time; assign active subtask where start_time <= t < end_time
    # (inclusive end_time for the final subtask boundary).
    subtasks.sort(key=lambda x: (x[0], x[1]))
    ts = np.asarray(src_timestamps, dtype=np.float64)
    last_idx = len(subtasks) - 1
    for s_i, (st, et, desc) in enumerate(subtasks):
        if s_i == last_idx:
            mask = (ts >= st - 1e-4) & (ts <= et + 1e-3)
        else:
            mask = (ts >= st - 1e-4) & (ts < et - 1e-4)
        for idx in np.flatnonzero(mask):
            prompts[int(idx)] = desc
    return prompts


# ---------------------------------------------------------------------------
# 21D State Extraction & Quaternion Canonicalization
# ---------------------------------------------------------------------------

def _arrow_fixed_to_np(col: pa.ChunkedArray, tail_shape: tuple[int, ...]) -> np.ndarray:
    arr = col.combine_chunks()
    n = len(arr)
    cur = arr
    expected = n
    for dim in tail_shape:
        if not pa.types.is_fixed_size_list(cur.type) or cur.type.list_size != dim:
            return np.asarray(col.to_pylist(), dtype=np.float32).reshape((n, *tail_shape))
        cur = cur.values
        expected *= dim
    flat = cur.to_numpy(zero_copy_only=False).astype(np.float32, copy=False)
    if flat.size != expected:
        return np.asarray(col.to_pylist(), dtype=np.float32).reshape((n, *tail_shape))
    return flat.reshape((n, *tail_shape))


def _wxyz_to_canonical_xyzw(q_wxyz: np.ndarray, name: str) -> np.ndarray:
    q = np.asarray(q_wxyz, dtype=np.float64)
    if not np.isfinite(q).all():
        raise ValueError(f"Non-finite values in {name}")
    q_xyzw = np.empty_like(q)
    q_xyzw[:, 0:3] = q[:, 1:4]
    q_xyzw[:, 3] = q[:, 0]
    norms = np.linalg.norm(q_xyzw, axis=-1, keepdims=True)
    min_norm = float(norms.min())
    if min_norm < 1e-5:
        raise ValueError(f"Near-zero quaternion norm ({min_norm:.3e}) in {name}")
    q_xyzw /= norms
    neg = q_xyzw[:, 3] < 0.0
    q_xyzw[neg] *= -1.0
    out = q_xyzw.astype(np.float32)
    # Double-check float32 unit norm and non-negative qw
    out_norms = np.linalg.norm(out, axis=-1)
    if not np.all(np.abs(out_norms - 1.0) < 1e-4):
        raise ValueError(f"Quaternion unit-norm check failed in {name}")
    if np.any(out[:, 3] < 0.0):
        raise ValueError(f"Quaternion canonicalization failed in {name}")
    return out


def extract_episode_state_and_prompts(
    ep: EpisodeSpec,
) -> tuple[np.ndarray, list[str]]:
    pq_path = ep.ep_dir / "data/chunk-000/file-000.parquet"
    tbl = read_parquet_nfs(pq_path, columns=SRC_PARQUET_COLS)
    n = tbl.num_rows
    if n <= 0:
        raise ValueError(f"Empty episode parquet: {pq_path}")

    src_ts = tbl["timestamp"].combine_chunks().to_numpy(zero_copy_only=False).astype(np.float64, copy=False)
    cam_pos = _arrow_fixed_to_np(tbl["observation.state.head_left_camera_position"], (3,))
    cam_rot_wxyz = _arrow_fixed_to_np(tbl["observation.state.head_left_camera_rotation"], (4,))
    hl_pos = _arrow_fixed_to_np(tbl["observation.state.hand_left_world"], (21, 3))[:, 0, :]
    hl_rot_wxyz = _arrow_fixed_to_np(tbl["observation.state.hand_left_world_rotation"], (21, 4))[:, 0, :]
    hr_pos = _arrow_fixed_to_np(tbl["observation.state.hand_right_world"], (21, 3))[:, 0, :]
    hr_rot_wxyz = _arrow_fixed_to_np(tbl["observation.state.hand_right_world_rotation"], (21, 4))[:, 0, :]

    for nm, arr in (("cam_pos", cam_pos), ("hl_pos", hl_pos), ("hr_pos", hr_pos)):
        if not np.isfinite(arr).all():
            raise ValueError(f"Non-finite position in {nm}")

    cam_xyzw = _wxyz_to_canonical_xyzw(cam_rot_wxyz, "head_left_camera_rotation")
    hl_xyzw = _wxyz_to_canonical_xyzw(hl_rot_wxyz, "hand_left_world_rotation[0]")
    hr_xyzw = _wxyz_to_canonical_xyzw(hr_rot_wxyz, "hand_right_world_rotation[0]")

    state = np.empty((n, 21), dtype=np.float32)
    state[:, 0:3] = cam_pos
    state[:, 3:7] = cam_xyzw
    state[:, 7:10] = hl_pos
    state[:, 10:14] = hl_xyzw
    state[:, 14:17] = hr_pos
    state[:, 17:21] = hr_xyzw

    if not np.isfinite(state).all():
        raise ValueError("Non-finite values in assembled 21D state")

    prompts = build_per_frame_prompts(ep, src_ts)
    return state, prompts


# ---------------------------------------------------------------------------
# GPU Video Transcoding & Exact-FPS Shard Concatenation
# ---------------------------------------------------------------------------

def probe_video_stream(path: Path) -> dict[str, Any]:
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "stream=codec_name,width,height,pix_fmt,r_frame_rate,avg_frame_rate,nb_frames,duration,time_base",
            "-of", "json", str(path),
        ],
        stderr=subprocess.PIPE,
    ).decode("utf-8")
    streams = json.loads(out).get("streams", [])
    if not streams:
        raise RuntimeError(f"No video stream in {path}")
    return streams[0]


def _run_ffmpeg_with_nfs_retry(
    cmd: list[str],
    src_path: Path | None,
    env: dict[str, str],
) -> tuple[bool, str]:
    for attempt in range(len(RETRY_DELAYS_S) + 1):
        proc = subprocess.run(cmd, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if proc.returncode == 0:
            return True, ""
        err_text = proc.stderr.decode("utf-8", errors="replace").strip()
        is_nfs_err = any(
            tok in err_text
            for tok in ("Permission denied", "Stale file handle", "Resource temporarily unavailable")
        )
        if src_path is not None and is_nfs_err and attempt < len(RETRY_DELAYS_S):
            refresh_parent_cache(src_path)
            if src_path.parent != src_path.parent.parent:
                refresh_parent_cache(src_path.parent)
            time.sleep(RETRY_DELAYS_S[attempt])
            with suppress(OSError):
                warm_nfs_file(src_path)
            continue
        return False, err_text
    return False, "exceeded NFS retries"


def resolve_gpu_targets(
    gpus_spec: str | None,
    *,
    base_env: Mapping[str, str] | None = None,
) -> list[str | None]:
    """Resolve explicit --gpus or inherit CUDA_VISIBLE_DEVICES when omitted/'auto'."""
    raw = "" if gpus_spec is None else str(gpus_spec).strip()
    if not raw or raw.lower() == "auto":
        env = os.environ if base_env is None else base_env
        env_val = env.get("CUDA_VISIBLE_DEVICES")
        if env_val is not None:
            tokens = [tok.strip() for tok in env_val.split(",") if tok.strip()]
            if len(tokens) > 1:
                return tokens
        return [None]
    tokens = [tok.strip() for tok in raw.split(",") if tok.strip()]
    if not tokens:
        raise ValueError("At least one GPU ID must be provided via --gpus (or use 'auto')")
    for tok in tokens:
        if not tok.isdigit():
            raise ValueError(
                f"Invalid --gpus value {gpus_spec!r}: expected 'auto' or comma-separated non-negative GPU IDs"
            )
    return tokens


def make_gpu_env(
    gpu_id: int | str | None,
    *,
    base_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    env = dict(os.environ if base_env is None else base_env)
    if gpu_id is not None:
        env["CUDA_VISIBLE_DEVICES"] = str(gpu_id)
    return env


def transcode_episode_clip(
    src_mp4: Path,
    dst_seg: Path,
    width: int,
    height: int,
    target_fps: int,
    expected_frames: int,
    gpu_id: int | str | None,
    preset: str,
    cq: int,
    gop: int,
    *,
    prefer_cpu_decode: bool = False,
    cpu_threads: int = 4,
) -> tuple[str, int]:
    """Transcode one episode camera mp4 to exact target_fps and WxH on pinned GPU.

    Returns (backend_used, nb_frames).
    """
    warm_nfs_file(src_mp4)
    dst_seg.parent.mkdir(parents=True, exist_ok=True)

    env = make_gpu_env(gpu_id)
    timescale = str(target_fps * 1000)

    cmd_gpu = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-hwaccel", "cuda", "-hwaccel_output_format", "cuda",
        "-c:v", "h264_cuvid",
        "-i", str(src_mp4),
        "-an", "-sn", "-dn",
        "-vf", f"scale_cuda={width}:{height}:format=nv12,settb=1/{target_fps},setpts=N",
        "-fps_mode", "cfr", "-r", str(target_fps),
        "-c:v", "h264_nvenc", "-profile:v", "main", "-preset", preset, "-rc", "vbr", "-cq", str(cq),
        "-g", str(gop), "-bf", "0",
        "-video_track_timescale", timescale,
        str(dst_seg),
    ]
    cmd_cpu_nvenc = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-threads", str(max(1, cpu_threads)),
        "-i", str(src_mp4),
        "-an", "-sn", "-dn",
        "-vf", f"scale={width}:{height}:flags=bilinear,format=nv12,settb=1/{target_fps},setpts=N",
        "-fps_mode", "cfr", "-r", str(target_fps),
        "-c:v", "h264_nvenc", "-profile:v", "main", "-preset", preset, "-rc", "vbr", "-cq", str(cq),
        "-g", str(gop), "-bf", "0",
        "-video_track_timescale", timescale,
        str(dst_seg),
    ]
    cmd_x264 = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-threads", str(max(2, cpu_threads)),
        "-i", str(src_mp4),
        "-an", "-sn", "-dn",
        "-vf", f"scale={width}:{height}:flags=bilinear,format=yuv420p,settb=1/{target_fps},setpts=N",
        "-fps_mode", "cfr", "-r", str(target_fps),
        "-c:v", "libx264", "-profile:v", "main", "-preset", "fast", "-crf", str(max(18, cq - 2)),
        "-g", str(gop), "-bf", "0",
        "-video_track_timescale", timescale,
        str(dst_seg),
    ]

    if prefer_cpu_decode:
        plan = [("cpu_nvenc", cmd_cpu_nvenc), ("cpu_x264", cmd_x264)]
    else:
        plan = [("nvdec_nvenc", cmd_gpu), ("cpu_nvenc", cmd_cpu_nvenc), ("cpu_x264", cmd_x264)]

    errs: list[str] = []
    backend = plan[0][0]
    ok = False
    for attempt_backend, cmd in plan:
        with suppress(OSError):
            dst_seg.unlink(missing_ok=True)
        ok, err_msg = _run_ffmpeg_with_nfs_retry(cmd, src_mp4, env)
        backend = attempt_backend
        if ok:
            break
        errs.append(f"{attempt_backend}=({err_msg})")

    if not ok:
        joined = " | ".join(errs)
        if any(tok in joined for tok in ("Permission denied", "Stale file handle", "Input/output error")):
            raise InfraIOError(f"NFS/IO error transcoding {src_mp4}: {joined}")
        raise RuntimeError(f"All transcode backends failed for {src_mp4}: {joined}")

    evict_file_cache_path(src_mp4)
    probe = probe_video_stream(dst_seg)
    nb_frames = int(probe["nb_frames"])
    if nb_frames != expected_frames:
        raise ValueError(
            f"Frame count mismatch on {src_mp4}: video nb_frames={nb_frames} != parquet rows={expected_frames}"
        )
    return backend, nb_frames


def concat_shard_videos_atomic(
    seg_paths: list[Path],
    dst_mp4: Path,
    work_dir: Path,
    width: int,
    height: int,
    target_fps: int,
    expected_total_frames: int,
    nfs_write_lock: threading.Lock | None = None,
) -> int:
    """Concatenate segments + faststart locally in work_dir, verify, then copy once to NAS."""
    dst_mp4.parent.mkdir(parents=True, exist_ok=True)
    tid = threading.get_ident()
    concat_txt = work_dir / f"concat_{dst_mp4.stem}_{tid}.txt"
    local_mp4 = work_dir / f"staged_{dst_mp4.stem}_{tid}.mp4"
    lines = []
    for p in seg_paths:
        escaped = str(p).replace("'", "'\\''")
        lines.append(f"file '{escaped}'\n")
    concat_txt.write_text("".join(lines), encoding="utf-8")

    tmp_mp4 = dst_mp4.with_name(f".{dst_mp4.name}.{os.getpid()}.{tid}.tmp.mp4")
    try:
        # 1) Local concat + faststart on NVMe/work_dir (avoids 3x NFS read/rewrite traffic)
        cmd = [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "concat", "-safe", "0", "-i", str(concat_txt),
            "-c", "copy",
            "-video_track_timescale", str(target_fps * 1000),
            "-movflags", "+faststart",
            str(local_mp4),
        ]
        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        if proc.returncode != 0:
            raise RuntimeError(
                f"ffmpeg concat failed for {dst_mp4}: {proc.stderr.decode('utf-8', errors='replace')}"
            )
        probe = probe_video_stream(local_mp4)
        got_frames = int(probe["nb_frames"])
        got_w = int(probe["width"])
        got_h = int(probe["height"])
        if got_frames != expected_total_frames or got_w != width or got_h != height:
            raise RuntimeError(
                f"Shard video verification failed for {dst_mp4}: "
                f"got ({got_frames} frames, {got_w}x{got_h}) != expected ({expected_total_frames}, {width}x{height})"
            )

        # Free input segment files now that staged local MP4 is verified
        for p in seg_paths:
            with suppress(OSError):
                p.unlink(missing_ok=True)

        # 2) Single sequential streaming copy to NAS + fsync + atomic rename
        def _copy_to_nfs() -> int:
            try:
                with local_mp4.open("rb") as fsrc, tmp_mp4.open("wb") as fdst:
                    shutil.copyfileobj(fsrc, fdst, length=4 * 1024 * 1024)
                    fdst.flush()
                    os.fsync(fdst.fileno())
                tmp_mp4.replace(dst_mp4)
                return dst_mp4.stat().st_size
            except BaseException:
                with suppress(OSError):
                    tmp_mp4.unlink(missing_ok=True)
                raise

        if nfs_write_lock is not None:
            with nfs_write_lock:
                final_size = retry_nfs(_copy_to_nfs, refresh_path=dst_mp4)
        else:
            final_size = retry_nfs(_copy_to_nfs, refresh_path=dst_mp4)
        evict_file_cache_path(local_mp4)
        return final_size
    except BaseException:
        with suppress(OSError):
            tmp_mp4.unlink(missing_ok=True)
        raise
    finally:
        with suppress(OSError):
            concat_txt.unlink(missing_ok=True)
        with suppress(OSError):
            local_mp4.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Running Feature Statistics Accumulator (for meta/stats.json)
# ---------------------------------------------------------------------------

def _shard_col_stats(arr: np.ndarray) -> dict[str, Any]:
    a = np.asarray(arr, dtype=np.float64)
    if a.ndim == 1:
        a = a[:, None]
    return {
        "count": int(a.shape[0]),
        "sum": a.sum(axis=0).tolist(),
        "sum_sq": np.square(a).sum(axis=0).tolist(),
        "min": a.min(axis=0).tolist(),
        "max": a.max(axis=0).tolist(),
    }


def _merge_col_stats(entries: list[dict[str, Any]]) -> dict[str, Any]:
    total_count = sum(int(e["count"]) for e in entries)
    sum_v = np.sum([np.asarray(e["sum"], dtype=np.float64) for e in entries], axis=0)
    sum_sq_v = np.sum([np.asarray(e["sum_sq"], dtype=np.float64) for e in entries], axis=0)
    min_v = np.minimum.reduce([np.asarray(e["min"], dtype=np.float64) for e in entries])
    max_v = np.maximum.reduce([np.asarray(e["max"], dtype=np.float64) for e in entries])
    mean_v = sum_v / max(1, total_count)
    var_v = np.maximum(0.0, (sum_sq_v / max(1, total_count)) - np.square(mean_v))
    std_v = np.sqrt(var_v)
    return {
        "min": min_v.tolist(),
        "max": max_v.tolist(),
        "mean": mean_v.tolist(),
        "std": std_v.tolist(),
        "count": [int(total_count)],
    }


# ---------------------------------------------------------------------------
# Shard Processing & Dataset Finalization
# ---------------------------------------------------------------------------

def _build_parquet_table(
    states: np.ndarray,
    timestamps: np.ndarray,
    frame_indices: np.ndarray,
    episode_indices: np.ndarray,
    global_indices: np.ndarray,
    task_indices: np.ndarray,
) -> pa.Table:
    n = len(timestamps)
    flat_state = pa.array(np.ascontiguousarray(states, dtype=np.float32).reshape(-1), type=pa.float32())
    state_arr = pa.FixedSizeListArray.from_arrays(flat_state, 21)
    schema = pa.schema([
        pa.field("observation.state", pa.list_(pa.float32(), 21)),
        pa.field("timestamp", pa.float32()),
        pa.field("frame_index", pa.int64()),
        pa.field("episode_index", pa.int64()),
        pa.field("index", pa.int64()),
        pa.field("task_index", pa.int64()),
    ])
    return pa.Table.from_arrays(
        [
            state_arr,
            pa.array(timestamps, type=pa.float32()),
            pa.array(frame_indices, type=pa.int64()),
            pa.array(episode_indices, type=pa.int64()),
            pa.array(global_indices, type=pa.int64()),
            pa.array(task_indices, type=pa.int64()),
        ],
        schema=schema,
    )


def _shard_outputs_exist(ds_root: Path, chunk_idx: int, file_idx: int) -> bool:
    pq_path = ds_root / f"data/chunk-{chunk_idx:03d}/file-{file_idx:03d}.parquet"
    if not retry_nfs(lambda: pq_path.is_file() and pq_path.stat().st_size > 0, refresh_path=pq_path):
        return False
    for cam_key, _, _ in CAMERAS:
        vp = ds_root / f"videos/{cam_key}/chunk-{chunk_idx:03d}/file-{file_idx:03d}.mp4"
        if not retry_nfs(lambda p=vp: p.is_file() and p.stat().st_size > 0, refresh_path=vp):
            return False
    return True


def finalize_dataset_metadata(
    ds_root: Path,
    target_fps: int,
    shard_records: list[dict[str, Any]],
    task_list: list[str],
) -> dict[str, Any]:
    # 1. meta/tasks.parquet
    tasks_df = pd.DataFrame(
        {"task_index": np.arange(len(task_list), dtype=np.int64)},
        index=pd.Index(task_list, name="task"),
    )
    tasks_path = ds_root / "meta/tasks.parquet"
    tasks_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_tasks = tasks_path.with_name(f".tasks.{os.getpid()}.tmp.parquet")
    try:
        tasks_df.to_parquet(tmp_tasks)
        fd = os.open(tmp_tasks, os.O_RDONLY | _CLOEXEC)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        retry_nfs(lambda: tmp_tasks.replace(tasks_path), refresh_path=tasks_path)
    except BaseException:
        with suppress(OSError):
            tmp_tasks.unlink(missing_ok=True)
        raise

    # 2. meta/episodes/chunk-000/file-000.parquet
    ep_rows: list[dict[str, Any]] = []
    for rec in shard_records:
        c_idx = int(rec["chunk_index"])
        f_idx = int(rec["file_index"])
        for ep in rec["episodes"]:
            row: dict[str, Any] = {
                "episode_index": int(ep["episode_index"]),
                "tasks": list(ep["tasks"]),
                "length": int(ep["length"]),
                "data/chunk_index": c_idx,
                "data/file_index": f_idx,
                "dataset_from_index": int(ep["dataset_from_index"]),
                "dataset_to_index": int(ep["dataset_to_index"]),
            }
            for cam_key, _, _ in CAMERAS:
                row[f"videos/{cam_key}/chunk_index"] = c_idx
                row[f"videos/{cam_key}/file_index"] = f_idx
                row[f"videos/{cam_key}/from_timestamp"] = float(ep["from_timestamp"])
                row[f"videos/{cam_key}/to_timestamp"] = float(ep["to_timestamp"])
            row["meta/episodes/chunk_index"] = 0
            row["meta/episodes/file_index"] = 0
            ep_rows.append(row)

    ep_table = pa.Table.from_pylist(ep_rows)
    ep_pq_path = ds_root / "meta/episodes/chunk-000/file-000.parquet"
    write_parquet_atomic(ep_pq_path, ep_table)

    # 3. meta/stats.json
    stat_cols = ["observation.state", "timestamp", "frame_index", "episode_index", "index", "task_index"]
    merged_stats = {
        col: _merge_col_stats([rec["stats_acc"][col] for rec in shard_records])
        for col in stat_cols
    }
    write_json_atomic(ds_root / "meta/stats.json", merged_stats)

    # 4. meta/info.json
    total_episodes = len(ep_rows)
    total_frames = sum(int(r["length"]) for r in ep_rows)
    features: dict[str, Any] = {
        "observation.state": {
            "dtype": "float32",
            "shape": [21],
            "names": STATE_FEATURE_NAMES,
        },
    }
    for cam_key, w, h in CAMERAS:
        features[cam_key] = {
            "dtype": "video",
            "shape": [h, w, 3],
            "names": ["height", "width", "rgb"],
            "info": {
                "video.fps": float(target_fps),
                "video.height": h,
                "video.width": w,
                "video.channels": 3,
                "video.codec": "h264",
                "video.pix_fmt": "yuv420p",
                "video.is_depth_map": False,
                "has_audio": False,
            },
        }
    for col, dtype in (
        ("timestamp", "float32"),
        ("frame_index", "int64"),
        ("episode_index", "int64"),
        ("index", "int64"),
        ("task_index", "int64"),
    ):
        features[col] = {"dtype": dtype, "shape": [1], "names": None}

    info = {
        "codebase_version": "v3.0",
        "robot_type": "egosuite_human",
        "total_episodes": total_episodes,
        "total_frames": total_frames,
        "total_tasks": len(task_list),
        "chunks_size": CHUNKS_SIZE,
        "data_files_size_in_mb": 100,
        "video_files_size_in_mb": 200,
        "fps": target_fps,
        "splits": {"train": f"0:{total_episodes}"},
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
        "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
        "features": features,
    }
    write_json_atomic(ds_root / "meta/info.json", info)
    return info


def process_bucket(
    bucket_name: str,
    episodes: list[EpisodeSpec],
    out_root: Path,
    work_root: Path,
    gpus: Sequence[int | str | None],
    workers: int,
    episodes_per_shard: int,
    preset: str,
    cq: int,
    gop_override: int | None,
    cpu_workers: int = 0,
    cpu_threads: int = 4,
) -> dict[str, Any]:
    target_fps, _, _ = BUCKETS[bucket_name]
    gop = gop_override if gop_override is not None else target_fps

    ds_root = out_root / f"egosuite_{bucket_name}"
    state_dir = out_root / ".repack_state" / f"egosuite_{bucket_name}"
    shards_dir = state_dir / "shards"
    skipped_log = state_dir / "skipped_episodes.jsonl"
    bucket_work = work_root / f"egosuite_{bucket_name}"

    ds_root.mkdir(parents=True, exist_ok=True)
    shards_dir.mkdir(parents=True, exist_ok=True)
    bucket_work.mkdir(parents=True, exist_ok=True)

    # Partition episodes deterministically into shards
    shard_batches: list[list[EpisodeSpec]] = [
        episodes[i : i + episodes_per_shard]
        for i in range(0, len(episodes), episodes_per_shard)
    ]

    # Resume scan: load contiguous completed shards
    shard_records: list[dict[str, Any]] = []
    task_list: list[str] = []
    task_to_idx: dict[str, int] = {}
    next_ep_idx = 0
    next_frame_idx = 0

    resume_shard_idx = 0
    refresh_parent_cache(shards_dir / "shard_00000.done.json")
    for s_idx in range(len(shard_batches)):
        ckpt = shards_dir / f"shard_{s_idx:05d}.done.json"
        if not retry_nfs(lambda p=ckpt: p.is_file(), refresh_path=ckpt):
            break
        rec = json.loads(read_text_nfs(ckpt))
        c_idx, f_idx = int(rec["chunk_index"]), int(rec["file_index"])
        if not _shard_outputs_exist(ds_root, c_idx, f_idx):
            break
        for t in rec["new_tasks"]:
            if t not in task_to_idx:
                task_to_idx[t] = len(task_list)
                task_list.append(t)
        shard_records.append(rec)
        next_ep_idx += int(rec["episode_count"])
        next_frame_idx += int(rec["frame_count"])
        resume_shard_idx = s_idx + 1

    print(
        f"[{bucket_name}] Total episodes={len(episodes):,} across {len(shard_batches)} shards "
        f"(resumed {resume_shard_idx}/{len(shard_batches)} shards, "
        f"eps={next_ep_idx:,}, frames={next_frame_idx:,}, gpus={gpus}, "
        f"nvdec_workers={workers}, cpu_workers={cpu_workers}x{cpu_threads}t)",
        flush=True,
    )

    t_bucket_start = time.perf_counter()
    new_eps_done = 0
    new_frames_done = 0
    new_bytes_done = 0
    backend_counts: dict[str, int] = {}

    for s_idx in range(resume_shard_idx, len(shard_batches)):
        batch = shard_batches[s_idx]
        chunk_idx = s_idx // CHUNKS_SIZE
        file_idx = s_idx % CHUNKS_SIZE
        shard_work = bucket_work / f"shard_{s_idx:05d}"
        if shard_work.exists():
            shutil.rmtree(shard_work, ignore_errors=True)
        shard_work.mkdir(parents=True, exist_ok=True)

        t_shard_start = time.perf_counter()

        # Phase 1: Extract 21D state + pure-English per-frame prompts (I/O-parallel)
        ep_payloads: list[tuple[int, EpisodeSpec, np.ndarray, list[str]]] = []
        skipped_in_shard: list[dict[str, Any]] = []

        def _load_one(local_i: int, ep: EpisodeSpec):
            state, prompts = extract_episode_state_and_prompts(ep)
            return local_i, ep, state, prompts

        io_threads = min(max(2, workers + cpu_workers), len(batch), 8)
        loaded_by_i: dict[int, tuple[EpisodeSpec, np.ndarray, list[str]]] = {}
        with ThreadPoolExecutor(max_workers=io_threads) as ex:
            futs = {ex.submit(_load_one, i, ep): (i, ep) for i, ep in enumerate(batch)}
            for fut in as_completed(futs):
                i, ep = futs[fut]
                try:
                    _, ep_ok, st_arr, pr_list = fut.result()
                    loaded_by_i[i] = (ep_ok, st_arr, pr_list)
                except Exception as exc:
                    if is_infra_io_error(exc):
                        raise
                    skipped_in_shard.append({
                        "task": ep.task, "uuid": ep.uuid, "stage": "parquet", "error": repr(exc),
                    })

        for i in range(len(batch)):
            if i in loaded_by_i:
                ep_ok, st_arr, pr_list = loaded_by_i[i]
                ep_payloads.append((i, ep_ok, st_arr, pr_list))
        del loaded_by_i

        if not ep_payloads:
            raise RuntimeError(f"[{bucket_name}] Shard {s_idx} had 0 valid episodes after parquet load!")

        # Phase 2: Transcode 3 cameras for all valid episodes in shard using LPT scheduling across GPUs
        jobs: list[tuple[int, int, EpisodeSpec, str, int, int, int, Path]] = []
        for local_i, ep, st_arr, _ in ep_payloads:
            ep_len = len(st_arr)
            for cam_key, w, h in CAMERAS:
                src_mp4 = ep.ep_dir / f"videos/{cam_key}/chunk-000/file-000.mp4"
                seg_mp4 = shard_work / cam_key / f"ep_{local_i:04d}.mp4"
                jobs.append((ep_len, local_i, ep, cam_key, w, h, ep_len, src_mp4, seg_mp4))  # type: ignore[arg-type]

        # Longest-Processing-Time (LPT) first minimizes tail wait across multi-GPU workers
        jobs.sort(key=lambda x: x[0], reverse=True)

        # Assign worker slots interleaved across NVDEC+NVENC and CPU-decode+NVENC across GPUs
        nvdec_slots = [(False, gpus[k % len(gpus)]) for k in range(workers)]
        cpu_slots = [(True, gpus[k % len(gpus)]) for k in range(cpu_workers)]
        worker_slots: list[tuple[bool, int | str | None]] = []
        for k in range(max(len(nvdec_slots), len(cpu_slots))):
            if k < len(nvdec_slots):
                worker_slots.append(nvdec_slots[k])
            if k < len(cpu_slots):
                worker_slots.append(cpu_slots[k])
        total_workers = len(worker_slots)
        slot_lock = threading.Lock()
        available_slots = list(worker_slots)

        def _run_clip_job(job_tuple):
            _, local_i, ep, cam_key, w, h, ep_len, src_mp4, seg_mp4 = job_tuple
            with slot_lock:
                prefer_cpu, gpu_id = available_slots.pop(0)
            try:
                backend, nb_frames = transcode_episode_clip(
                    src_mp4=src_mp4,
                    dst_seg=seg_mp4,
                    width=w,
                    height=h,
                    target_fps=target_fps,
                    expected_frames=ep_len,
                    gpu_id=gpu_id,
                    preset=preset,
                    cq=cq,
                    gop=gop,
                    prefer_cpu_decode=prefer_cpu,
                    cpu_threads=cpu_threads,
                )
                return local_i, cam_key, backend, nb_frames, seg_mp4
            finally:
                with slot_lock:
                    available_slots.append((prefer_cpu, gpu_id))

        failed_local_ids: set[int] = set()
        seg_map: dict[tuple[int, str], Path] = {}
        with ThreadPoolExecutor(max_workers=total_workers) as ex:
            futs = {ex.submit(_run_clip_job, j): j for j in jobs}
            for fut in as_completed(futs):
                j = futs[fut]
                local_i, ep, cam_key = j[1], j[2], j[3]
                try:
                    _, _, backend, _, seg_mp4 = fut.result()
                    seg_map[(local_i, cam_key)] = seg_mp4
                    backend_counts[backend] = backend_counts.get(backend, 0) + 1
                except Exception as exc:
                    if is_infra_io_error(exc):
                        raise
                    failed_local_ids.add(local_i)
                    skipped_in_shard.append({
                        "task": ep.task, "uuid": ep.uuid, "stage": f"video:{cam_key}", "error": repr(exc),
                    })

        if skipped_in_shard:
            def _append_skipped() -> None:
                with skipped_log.open("a", encoding="utf-8") as sf:
                    for row in skipped_in_shard:
                        sf.write(json.dumps(row, ensure_ascii=False) + "\n")

            retry_nfs(_append_skipped, refresh_path=skipped_log)

        valid_payloads = [p for p in ep_payloads if p[0] not in failed_local_ids]
        if not valid_payloads:
            raise RuntimeError(f"[{bucket_name}] Shard {s_idx} had 0 valid episodes after video transcode!")

        # Phase 3: Assemble shard parquet arrays & episode metadata with exact global indices
        shard_states_list: list[np.ndarray] = []
        shard_ts_list: list[np.ndarray] = []
        shard_fi_list: list[np.ndarray] = []
        shard_ei_list: list[np.ndarray] = []
        shard_gi_list: list[np.ndarray] = []
        shard_ti_list: list[np.ndarray] = []

        new_tasks_this_shard: list[str] = []
        shard_ep_meta: list[dict[str, Any]] = []

        cur_ep_idx = next_ep_idx
        cur_global_idx = next_frame_idx
        shard_frame_offset = 0

        for local_i, ep, st_arr, pr_list in valid_payloads:
            ep_len = len(st_arr)
            ep_task_indices = np.empty(ep_len, dtype=np.int64)
            ep_unique_tasks: list[str] = []
            ep_seen_tasks: set[str] = set()
            for k, p_str in enumerate(pr_list):
                t_idx = task_to_idx.get(p_str)
                if t_idx is None:
                    t_idx = len(task_list)
                    task_to_idx[p_str] = t_idx
                    task_list.append(p_str)
                    new_tasks_this_shard.append(p_str)
                ep_task_indices[k] = t_idx
                if p_str not in ep_seen_tasks:
                    ep_seen_tasks.add(p_str)
                    ep_unique_tasks.append(p_str)

            fi = np.arange(ep_len, dtype=np.int64)
            ts = (fi.astype(np.float64) / float(target_fps)).astype(np.float32)
            ei = np.full(ep_len, cur_ep_idx, dtype=np.int64)
            gi = np.arange(cur_global_idx, cur_global_idx + ep_len, dtype=np.int64)

            shard_states_list.append(st_arr)
            shard_ts_list.append(ts)
            shard_fi_list.append(fi)
            shard_ei_list.append(ei)
            shard_gi_list.append(gi)
            shard_ti_list.append(ep_task_indices)

            from_ts = float(shard_frame_offset) / float(target_fps)
            to_ts = float(shard_frame_offset + ep_len) / float(target_fps)
            shard_ep_meta.append({
                "episode_index": cur_ep_idx,
                "tasks": ep_unique_tasks,
                "length": ep_len,
                "dataset_from_index": cur_global_idx,
                "dataset_to_index": cur_global_idx + ep_len,
                "from_timestamp": from_ts,
                "to_timestamp": to_ts,
                "source_relpath": f"{ep.task}/{ep.uuid}",
            })
            cur_ep_idx += 1
            cur_global_idx += ep_len
            shard_frame_offset += ep_len

        shard_states = np.concatenate(shard_states_list, axis=0)
        shard_ts = np.concatenate(shard_ts_list, axis=0)
        shard_fi = np.concatenate(shard_fi_list, axis=0)
        shard_ei = np.concatenate(shard_ei_list, axis=0)
        shard_gi = np.concatenate(shard_gi_list, axis=0)
        shard_ti = np.concatenate(shard_ti_list, axis=0)
        del shard_states_list, shard_ts_list, shard_fi_list, shard_ei_list, shard_gi_list, shard_ti_list

        # Phase 4: Concatenate 3 camera videos locally (+faststart) & copy sequentially to NAS
        shard_video_bytes = 0
        nfs_write_lock = threading.Lock()
        with ThreadPoolExecutor(max_workers=len(CAMERAS)) as ex:
            cam_futs = {}
            for cam_key, w, h in CAMERAS:
                ordered_segs = [seg_map[(local_i, cam_key)] for local_i, _, _, _ in valid_payloads]
                dst_mp4 = ds_root / f"videos/{cam_key}/chunk-{chunk_idx:03d}/file-{file_idx:03d}.mp4"
                cam_futs[ex.submit(
                    concat_shard_videos_atomic,
                    ordered_segs, dst_mp4, shard_work, w, h, target_fps, shard_frame_offset, nfs_write_lock,
                )] = cam_key
            for fut in as_completed(cam_futs):
                shard_video_bytes += fut.result()

        # Phase 5: Write shard parquet atomically + verify row count
        pq_table = _build_parquet_table(shard_states, shard_ts, shard_fi, shard_ei, shard_gi, shard_ti)
        dst_pq = ds_root / f"data/chunk-{chunk_idx:03d}/file-{file_idx:03d}.parquet"
        write_parquet_atomic(dst_pq, pq_table)
        pq_bytes = retry_nfs(lambda: dst_pq.stat().st_size, refresh_path=dst_pq)
        del pq_table

        stats_acc = {
            "observation.state": _shard_col_stats(shard_states),
            "timestamp": _shard_col_stats(shard_ts),
            "frame_index": _shard_col_stats(shard_fi),
            "episode_index": _shard_col_stats(shard_ei),
            "index": _shard_col_stats(shard_gi),
            "task_index": _shard_col_stats(shard_ti),
        }
        del shard_states, shard_ts, shard_fi, shard_ei, shard_gi, shard_ti, valid_payloads, ep_payloads

        # Phase 6: Write atomic shard checkpoint & delete temp segments
        rec = {
            "shard_idx": s_idx,
            "chunk_index": chunk_idx,
            "file_index": file_idx,
            "target_fps": target_fps,
            "episode_start_idx": next_ep_idx,
            "episode_count": len(shard_ep_meta),
            "frame_start_idx": next_frame_idx,
            "frame_count": shard_frame_offset,
            "new_tasks": new_tasks_this_shard,
            "episodes": shard_ep_meta,
            "stats_acc": stats_acc,
            "video_bytes": shard_video_bytes,
            "parquet_bytes": pq_bytes,
        }
        write_json_atomic(shards_dir / f"shard_{s_idx:05d}.done.json", rec, indent=None)
        shutil.rmtree(shard_work, ignore_errors=True)

        shard_records.append(rec)
        next_ep_idx = cur_ep_idx
        next_frame_idx = cur_global_idx
        new_eps_done += len(shard_ep_meta)
        new_frames_done += shard_frame_offset
        new_bytes_done += shard_video_bytes + pq_bytes

        shard_elapsed = time.perf_counter() - t_shard_start
        total_elapsed = time.perf_counter() - t_bucket_start
        print(
            f"[{bucket_name}] shard {s_idx + 1}/{len(shard_batches)} DONE | "
            f"eps={len(shard_ep_meta)} ({next_ep_idx:,} total) | "
            f"frames={shard_frame_offset:,} ({next_frame_idx:,} total) | "
            f"size={(shard_video_bytes + pq_bytes)/1e6:.1f} MB | "
            f"shard_time={shard_elapsed:.1f}s ({shard_frame_offset/max(0.01, shard_elapsed):.0f} fps) | "
            f"avg_fps={new_frames_done/max(0.01, total_elapsed):.0f} | "
            f"backends={backend_counts}",
            flush=True,
        )
        trim_process_memory()

    # Finalize LeRobot v3.0 metadata files atomically
    info = finalize_dataset_metadata(ds_root, target_fps, shard_records, task_list)
    with suppress(OSError):
        if bucket_work.exists() and not any(bucket_work.iterdir()):
            bucket_work.rmdir()

    total_elapsed = time.perf_counter() - t_bucket_start
    total_bytes = sum(int(r.get("video_bytes", 0)) + int(r.get("parquet_bytes", 0)) for r in shard_records)
    summary = {
        "bucket": bucket_name,
        "dataset_dir": str(ds_root),
        "total_episodes": info["total_episodes"],
        "total_frames": info["total_frames"],
        "total_tasks": info["total_tasks"],
        "new_episodes": new_eps_done,
        "new_frames": new_frames_done,
        "elapsed_s": round(total_elapsed, 2),
        "frames_per_sec": round(new_frames_done / max(0.01, total_elapsed), 2),
        "episodes_per_min": round(new_eps_done / max(0.01, total_elapsed) * 60.0, 2),
        "total_bytes": total_bytes,
        "mb_per_episode": round((total_bytes / 1e6) / max(1, info["total_episodes"]), 3),
        "kb_per_frame": round((total_bytes / 1e3) / max(1, info["total_frames"]), 3),
        "backends": backend_counts,
    }
    print(f"[{bucket_name}] FINALIZED: {json.dumps(summary)}", flush=True)
    return summary


# ---------------------------------------------------------------------------
# Main CLI
# ---------------------------------------------------------------------------

def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="Repack EgoSuite-LightWheel (3-camera) to merged LeRobot v3.0 datasets for LingBot-VLA 2.0."
    )
    p.add_argument("--src-root", type=Path, default=Path("/mnt/nas_platform/EgoSuite-LightWheel"))
    p.add_argument("--journal", type=Path, default=Path.home() / ".cache/egopro2lerobot/journal.jsonl")
    p.add_argument("--scan-src", action="store_true", help="Ignore journal and scan src-root directly.")
    p.add_argument("--out-root", type=Path, required=True, help="Output root directory (creates egosuite_<bucket>/).")
    p.add_argument("--work-dir", type=Path, default=None, help="Temp work directory (default: <out-root>/.work).")
    p.add_argument("--buckets", type=str, default="30hz", help="Comma-separated buckets: 30hz,25hz,36hz.")
    p.add_argument(
        "--gpus",
        type=str,
        default="auto",
        help="Comma-separated physical GPU IDs for NVDEC/NVENC, or 'auto' to inherit CUDA_VISIBLE_DEVICES (default: auto).",
    )
    p.add_argument("--workers", type=int, default=4, help="Concurrent NVDEC+NVENC video transcode workers.")
    p.add_argument("--cpu-workers", type=int, default=0, help="Additional CPU-decode + GPU-NVENC workers.")
    p.add_argument("--cpu-threads", type=int, default=4, help="FFmpeg decoder threads per CPU-decode worker.")
    p.add_argument("--episodes-per-shard", type=int, default=50, help="Episodes per parquet/video shard.")
    p.add_argument("--limit-episodes", type=int, default=None, help="Optional cap on episodes per bucket (for pilot).")
    p.add_argument("--preset", type=str, default="p4", help="h264_nvenc preset (default: p4).")
    p.add_argument("--cq", type=int, default=26, help="h264_nvenc VBR CQ quality (default: 26).")
    p.add_argument("--gop", type=int, default=None, help="Keyframe interval (default: target_fps).")
    return p.parse_args(argv)


def main() -> None:
    args = parse_args()
    buckets = [b.strip() for b in args.buckets.split(",") if b.strip()]
    for b in buckets:
        if b not in BUCKETS:
            raise ValueError(f"Unknown bucket {b!r}; valid: {sorted(BUCKETS)}")
    gpus = resolve_gpu_targets(args.gpus)
    if args.workers < 0 or args.cpu_workers < 0 or (args.workers + args.cpu_workers) < 1:
        raise ValueError("workers + cpu_workers must be >= 1")

    args.out_root.mkdir(parents=True, exist_ok=True)
    work_root = args.work_dir if args.work_dir is not None else (args.out_root / ".work")
    work_root.mkdir(parents=True, exist_ok=True)

    grouped = discover_episodes(
        src_root=args.src_root,
        journal_path=args.journal,
        buckets=buckets,
        force_scan=args.scan_src,
    )

    summaries = []
    for b in buckets:
        eps = grouped[b]
        if args.limit_episodes is not None:
            eps = eps[: args.limit_episodes]
        if not eps:
            print(f"[{b}] No episodes found, skipping.", flush=True)
            continue
        summaries.append(
            process_bucket(
                bucket_name=b,
                episodes=eps,
                out_root=args.out_root,
                work_root=work_root,
                gpus=gpus,
                workers=args.workers,
                episodes_per_shard=args.episodes_per_shard,
                preset=args.preset,
                cq=args.cq,
                gop_override=args.gop,
                cpu_workers=args.cpu_workers,
                cpu_threads=args.cpu_threads,
            )
        )

    print("\n=== ALL BUCKETS SUMMARY ===")
    print(json.dumps(summaries, indent=2))


if __name__ == "__main__":
    main()

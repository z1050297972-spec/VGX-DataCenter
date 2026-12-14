#!/usr/bin/env python3
"""Universal LeRobot (v2.0/v2.1/v3.0) -> LingBot-VLA 2.0 (v3.0) normalizer & inspector.

Features:
  - Read-only `inspect` preflight reporting version, cameras, FPS, parquet/mp4 pairing
    completeness, blank/"valid" task instructions, shape:[1]/struct columns, B-frame
    status, >900s long shards, and recommended mode.
  - Non-destructive `normalize --output <dir>` (default) preserving `.download_receipt.json`,
    plus explicit `normalize --in-place` guarded by mandatory full read-only preflight
    before any file mutation or source deletion.
  - CPU-only `--meta-only` mode for v3.0 metadata & parquet cleanup without touching videos.
  - Optional lightweight TOML `--recipe` for edge-case camera/column pruning or task overrides.
  - Fast PyAV in-process probing, hybrid <5 MiB CPU libx264 / >=5 MiB NVENC transcoding,
    single-pass NVDEC+NVENC `-f segment` long-shard splitting (>900s -> <=600s), 16-thread
    single-pass cold-disk metadata reads, and arbitrary episode padding (6/8-digit) support.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import suppress
from dataclasses import dataclass, field
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from typing import Any

# Capture caller GPU allocation BEFORE disabling CUDA in Python/torchcodec so co-resident
# GPU jobs are unaffected and ffmpeg child processes still respect platform GPU assignment.
_ORIG_CUDA_VISIBLE_DEVICES = os.environ.get("CUDA_VISIBLE_DEVICES")
_SUBPROC_GPU_ENV = {k: v for k, v in os.environ.items() if k != "CUDA_VISIBLE_DEVICES"}
os.environ["CUDA_VISIBLE_DEVICES"] = ""

_ADAPTER_PARENT = Path(__file__).resolve().parent.parent
for _utils_candidate in (
    _ADAPTER_PARENT / "lingbot_pretrain_utils",
    *sorted(
        p
        for p in _ADAPTER_PARENT.parent.glob("*/lingbot_pretrain_utils")
        if not p.parent.name.startswith(".") and p.parent.name != "实验"
    ),
):
    if _utils_candidate.is_dir():
        if str(_utils_candidate) not in sys.path:
            sys.path.insert(0, str(_utils_candidate))
        break

import dataset_seal  # noqa: E402
import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import pyarrow as pa  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402
from torchcodec.decoders import VideoDecoder  # noqa: E402

try:
    import av  # type: ignore  # noqa: E402
except Exception:
    av = None

TOOL_VERSION = "0.3.0"
TIMESCALE = 30000
MAX_SHARD_DURATION_S = 600.0
LONG_SHARD_SPLIT_THRESHOLD_S = 900.0
DEFAULT_MAX_ORPHAN_RATIO = 0.05
CLOCK_DT_REL_TOL = 0.05
CLOCK_FRAME_ERR_TOL = 0.5
CLOCK_TIER1_MAX_DELTA = 2
EXACT_QUANTILE_MAX_ELEMS = 32_000_000
V3_NVENC_MIN_BYTES = 5 * 1024 * 1024  # <5 MiB short MP4s run faster on CPU libx264
V3_TMP_STAGE_MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024  # Stage faststart in /tmp when >=2 GiB free
BOOKKEEPING_COLS = ("timestamp", "frame_index", "episode_index", "index", "task_index")
RECEIPT_FILENAME = ".download_receipt.json"
ADAPTED_MARKER = ".lingbot_adapted.json"
SEAL_FILENAME = dataset_seal.SEAL_FILENAME
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
IGNORED_STAGE_DIRS = frozenset({".v30_stage", ".incoming", ".rdp-staging"})
_NON_TASK_MARKERS = frozenset({
    "valid", "invalid", "true", "false", "none", "null", "nan", "n/a", "na", "unknown",
})
_RECIPE_KEYS = frozenset({
    "keep_cameras",
    "drop_cameras",
    "drop_columns",
    "rename_cameras",
    "rename_columns",
    "default_task",
    "override_task",
    "robot_type",
    "max_orphan_ratio",
    "drop_orphans",
    "drop_episodes",
})


@dataclass(frozen=True)
class DropEpisodesConfig:
    source_fingerprint: str
    episode_indices: tuple[int, ...]
    reason: str


@dataclass(frozen=True)
class RecipeConfig:
    keep_cameras: tuple[str, ...] = ()
    drop_cameras: tuple[str, ...] = ()
    drop_columns: tuple[str, ...] = ()
    rename_cameras: tuple[tuple[str, str], ...] = ()
    rename_columns: tuple[tuple[str, str], ...] = ()
    default_task: str = ""
    override_task: str = ""
    robot_type: str = ""
    max_orphan_ratio: float | None = None
    drop_orphans: bool | None = None
    drop_episodes: DropEpisodesConfig | None = None

    @property
    def rename_cameras_map(self) -> dict[str, str]:
        return dict(self.rename_cameras)

    @property
    def rename_columns_map(self) -> dict[str, str]:
        return dict(self.rename_columns)


class NvencPool:
    """Thread-safe NVENC GPU round-robin dispatcher & concurrency limiter."""

    def __init__(self, gpus: tuple[int, ...]) -> None:
        self.gpus = gpus
        self._lock = threading.Lock()
        self._rr = 0
        self.sem = threading.Semaphore(max(2, len(gpus) * 5))
        self.subproc_env = _SUBPROC_GPU_ENV

    @property
    def enabled(self) -> bool:
        return bool(self.gpus)

    def next_gpu(self) -> int:
        with self._lock:
            g = self.gpus[self._rr % len(self.gpus)]
            self._rr += 1
            return g

    def build_h264_enc_args(
        self,
        gop: int,
        fps_str: str,
        ffmpeg_threads: int,
        use_nvenc: bool,
        *,
        nvenc_preset: str = "p4",
        x264_preset: str = "veryfast",
        x264_crf: str = "22",
    ) -> tuple[list[str], dict[str, str] | None]:
        if use_nvenc and self.gpus:
            gpu = self.next_gpu()
            args = [
                "-c:v", "h264_nvenc", "-gpu", str(gpu), "-preset", nvenc_preset, "-rc", "vbr", "-cq", "23",
                "-g", str(gop), "-bf", "0", "-pix_fmt", "yuv420p",
                "-vsync", "cfr", "-r", fps_str,
                "-video_track_timescale", str(TIMESCALE),
                "-movflags", "+faststart",
            ]
            return args, self.subproc_env
        args = [
            "-c:v", "libx264", "-preset", x264_preset, "-crf", x264_crf,
            "-g", str(gop), "-bf", "0", "-pix_fmt", "yuv420p",
            "-vsync", "cfr", "-r", fps_str,
            "-video_track_timescale", str(TIMESCALE),
            "-movflags", "+faststart",
            "-threads", str(ffmpeg_threads),
        ]
        return args, None


@dataclass
class NormalizeOptions:
    workers: int = 6
    ffmpeg_threads: int = 2
    shard_episodes: int = 40
    v3_mp4_workers: int = 0
    v3_split_workers: int = 0
    gpus: str = "auto"
    meta_only: bool = False
    drop_orphans: bool = False
    max_orphan_ratio: float = DEFAULT_MAX_ORPHAN_RATIO
    drop_cameras: tuple[str, ...] = ()
    recipe: RecipeConfig = field(default_factory=RecipeConfig)
    work_tmp: Path | None = None
    force: bool = False


def parse_camera_args(raw_list: list[str] | None) -> tuple[str, ...]:
    if not raw_list:
        return ()
    out: list[str] = []
    for item in raw_list:
        for tok in item.split(","):
            s = tok.strip()
            if s and s not in out:
                out.append(s)
    return tuple(out)


def load_recipe(path: Path | None) -> RecipeConfig:
    if path is None:
        return RecipeConfig()
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    unknown = sorted(set(data.keys()) - _RECIPE_KEYS)
    if unknown:
        raise ValueError(f"Unknown recipe keys in {path}: {', '.join(unknown)} (allowed: {sorted(_RECIPE_KEYS)})")

    def _str_tuple(key: str) -> tuple[str, ...]:
        val = data.get(key)
        if val is None:
            return ()
        if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
            raise ValueError(f"Recipe key '{key}' must be a list of strings")
        return tuple(x.strip() for x in val if x.strip())

    def _rename_pairs(key: str, *, forbid_keys: tuple[str, ...] = ()) -> tuple[tuple[str, str], ...]:
        val = data.get(key)
        if val is None:
            return ()
        if not isinstance(val, dict):
            raise ValueError(f"Recipe key '{key}' must be a table mapping source_name -> target_name")
        pairs: list[tuple[str, str]] = []
        seen_dst: set[str] = set()
        for raw_k, raw_v in sorted(val.items()):
            if not isinstance(raw_k, str) or not isinstance(raw_v, str):
                raise ValueError(f"Recipe key '{key}' entries must be string -> string")
            sk, dv = raw_k.strip(), raw_v.strip()
            if not sk or not dv:
                raise ValueError(f"Recipe key '{key}' contains empty source or target name")
            if sk in forbid_keys or dv in forbid_keys:
                raise ValueError(f"Recipe key '{key}' cannot rename bookkeeping column: {sk!r} -> {dv!r}")
            if dv in seen_dst:
                raise ValueError(f"Recipe key '{key}' is not 1-to-1: duplicate target {dv!r}")
            seen_dst.add(dv)
            if sk != dv:
                pairs.append((sk, dv))
        return tuple(pairs)

    max_ratio = data.get("max_orphan_ratio")
    if max_ratio is not None:
        if isinstance(max_ratio, bool) or not isinstance(max_ratio, (int, float)) or not (0.0 <= float(max_ratio) <= 1.0):
            raise ValueError("Recipe key 'max_orphan_ratio' must be a float in [0.0, 1.0]")
        max_ratio = float(max_ratio)

    drop_orphans = data.get("drop_orphans")
    if drop_orphans is not None and not isinstance(drop_orphans, bool):
        raise ValueError("Recipe key 'drop_orphans' must be a bool")

    drop_ep_cfg: DropEpisodesConfig | None = None
    raw_drop_ep = data.get("drop_episodes")
    if raw_drop_ep is not None:
        if not isinstance(raw_drop_ep, dict):
            raise ValueError("Recipe key 'drop_episodes' must be a table with source_fingerprint, episode_indices, reason")
        allowed_de = {"source_fingerprint", "episode_indices", "reason"}
        extra_de = sorted(set(raw_drop_ep.keys()) - allowed_de)
        missing_de = sorted(allowed_de - set(raw_drop_ep.keys()))
        if extra_de:
            raise ValueError(f"Unknown keys in recipe [drop_episodes]: {', '.join(extra_de)}")
        if missing_de:
            raise ValueError(f"Missing required keys in recipe [drop_episodes]: {', '.join(missing_de)}")
        sfp = raw_drop_ep["source_fingerprint"]
        if not isinstance(sfp, str) or not _HEX64_RE.match(sfp.strip()):
            raise ValueError("Recipe [drop_episodes].source_fingerprint must be a 64-char lowercase hex SHA-256 string")
        raw_ids = raw_drop_ep["episode_indices"]
        if not isinstance(raw_ids, list) or not raw_ids:
            raise ValueError("Recipe [drop_episodes].episode_indices must be a non-empty list of non-negative ints")
        seen_ids: set[int] = set()
        parsed_ids: list[int] = []
        for x in raw_ids:
            if isinstance(x, bool) or not isinstance(x, int) or x < 0:
                raise ValueError(f"Invalid episode_index in recipe [drop_episodes]: {x!r}")
            if x in seen_ids:
                raise ValueError(f"Duplicate episode_index in recipe [drop_episodes]: {x}")
            seen_ids.add(x)
            parsed_ids.append(x)
        reason = raw_drop_ep["reason"]
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Recipe [drop_episodes].reason must be a non-empty string")
        drop_ep_cfg = DropEpisodesConfig(
            source_fingerprint=sfp.strip(),
            episode_indices=tuple(sorted(parsed_ids)),
            reason=reason.strip(),
        )

    return RecipeConfig(
        keep_cameras=_str_tuple("keep_cameras"),
        drop_cameras=_str_tuple("drop_cameras"),
        drop_columns=_str_tuple("drop_columns"),
        rename_cameras=_rename_pairs("rename_cameras"),
        rename_columns=_rename_pairs("rename_columns", forbid_keys=BOOKKEEPING_COLS),
        default_task=str(data.get("default_task") or "").strip(),
        override_task=str(data.get("override_task") or "").strip(),
        robot_type=str(data.get("robot_type") or "").strip(),
        max_orphan_ratio=max_ratio,
        drop_orphans=drop_orphans,
        drop_episodes=drop_ep_cfg,
    )


def compute_effective_options_digest(opts: NormalizeOptions) -> str:
    """Compute a deterministic SHA-256 over all behavior-affecting options & recipe content."""
    effective_drop_orphans = opts.recipe.drop_orphans if opts.recipe.drop_orphans is not None else opts.drop_orphans
    effective_max_ratio = opts.recipe.max_orphan_ratio if opts.recipe.max_orphan_ratio is not None else opts.max_orphan_ratio
    payload = {
        "tool_version": TOOL_VERSION,
        "meta_only": bool(opts.meta_only),
        "shard_episodes": int(opts.shard_episodes),
        "drop_orphans": bool(effective_drop_orphans),
        "max_orphan_ratio": float(effective_max_ratio),
        "drop_cameras": sorted(set(opts.drop_cameras) | set(opts.recipe.drop_cameras)),
        "keep_cameras": list(opts.recipe.keep_cameras),
        "drop_columns": sorted(set(opts.recipe.drop_columns)),
        "rename_cameras": dict(sorted(opts.recipe.rename_cameras)),
        "rename_columns": dict(sorted(opts.recipe.rename_columns)),
        "default_task": opts.recipe.default_task,
        "override_task": opts.recipe.override_task,
        "robot_type": opts.recipe.robot_type,
        "drop_episodes": (
            None
            if opts.recipe.drop_episodes is None
            else {
                "source_fingerprint": opts.recipe.drop_episodes.source_fingerprint,
                "episode_indices": list(opts.recipe.drop_episodes.episode_indices),
                "reason": opts.recipe.drop_episodes.reason,
            }
        ),
    }
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_source_fingerprint(
    ds_dir: Path,
    *,
    expected_fingerprint: str | None = None,
    workers: int = 1,
) -> tuple[str, dict[str, str]]:
    """Compute read-only source fingerprint `F` and any verified video SHA-256 digests from prior seal."""
    root = ds_dir.resolve()
    seal_p = root / SEAL_FILENAME
    size_only_paths: set[str] | None = None
    if seal_p.is_file() and not seal_p.is_symlink():
        try:
            prior_entries = list(dataset_seal.iter_seal_files(seal_p))
            size_only_paths = {e.path for e in prior_entries if e.digest == "size-only"}
        except dataset_seal.SealError:
            size_only_paths = None

    if size_only_paths is not None:
        live = dataset_seal.compute_dataset_seal(
            root,
            size_only_paths=size_only_paths,
            strict_counts=False,
            allow_root_meta=True,
            workers=workers,
        )
        vid_digests = {
            e.path: e.digest[7:]
            for e in live["files"]
            if e.digest.startswith("sha256:") and dataset_seal.is_video_rel_path(e.path)
        }
        return str(live["F"]), vid_digests

    legacy = dataset_seal.compute_dataset_seal(
        root,
        legacy_size_only_videos=True,
        strict_counts=False,
        allow_root_meta=True,
        workers=workers,
    )
    if expected_fingerprint and str(legacy["F"]) != expected_fingerprint:
        full = dataset_seal.compute_dataset_seal(
            root,
            legacy_size_only_videos=False,
            strict_counts=False,
            allow_root_meta=True,
            workers=workers,
        )
        if str(full["F"]) == expected_fingerprint:
            vid_digests = {
                e.path: e.digest[7:]
                for e in full["files"]
                if e.digest.startswith("sha256:") and dataset_seal.is_video_rel_path(e.path)
            }
            return str(full["F"]), vid_digests
    return str(legacy["F"]), {}


def resolve_nvenc_gpus(gpus_spec: str) -> tuple[int, ...]:
    raw = (gpus_spec or "auto").strip()
    low = raw.lower()
    if low in {"", "none", "off", "cpu", "false"}:
        return ()
    if low == "auto":
        if _ORIG_CUDA_VISIBLE_DEVICES is not None:
            env_val = _ORIG_CUDA_VISIBLE_DEVICES.strip()
            if not env_val or env_val.lower() in {"none", "off", "-1"}:
                return ()
            parsed = tuple(int(x.strip()) for x in env_val.split(",") if x.strip().isdigit())
            return parsed
        try:
            res = subprocess.run(
                ["nvidia-smi", "--query-gpu=index", "--format=csv,noheader"],
                capture_output=True,
                text=True,
                timeout=3,
                env=_SUBPROC_GPU_ENV,
            )
            if res.returncode == 0:
                return tuple(int(ln.strip()) for ln in res.stdout.splitlines() if ln.strip().isdigit())
        except Exception:
            pass
        return ()
    out: list[int] = []
    for tok in raw.split(","):
        s = tok.strip()
        if not s:
            continue
        if not s.isdigit():
            raise ValueError(f"Invalid --gpus value {gpus_spec!r}: expected 'auto', 'none', or comma-separated GPU ids")
        out.append(int(s))
    return tuple(out)


# ----------------------------- FS & Video Helpers ----------------------------- #


def atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def atomic_write_parquet(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    if isinstance(obj, pd.DataFrame):
        obj.to_parquet(tmp)
    else:
        pq.write_table(obj, tmp)
    os.replace(tmp, path)


def copy_download_receipt(src_dir: Path, dst_dir: Path) -> bool:
    src_r = src_dir / RECEIPT_FILENAME
    if not src_r.is_file():
        return False
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_r = dst_dir / RECEIPT_FILENAME
    tmp = dst_r.with_name(dst_r.name + ".tmp")
    shutil.copy2(src_r, tmp)
    os.replace(tmp, dst_r)
    return True


def _is_ignored_dir_part(part: str) -> bool:
    return part in IGNORED_STAGE_DIRS or part.startswith(".incoming")


def get_meta_dir(ds_dir: Path) -> tuple[Path, bool]:
    """Return (meta_dir, is_root_meta_layout) strictly read-only."""
    if (ds_dir / "meta/info.json").is_file():
        return ds_dir / "meta", False
    if (ds_dir / "info.json").is_file():
        return ds_dir, True
    raise FileNotFoundError(f"No meta/info.json or root info.json found in {ds_dir}")


def normalize_root_meta_inplace(ds_dir: Path) -> None:
    """Move root-level info.json / meta files into meta/ (only called in --in-place mode)."""
    meta_dir = ds_dir / "meta"
    if (meta_dir / "info.json").is_file():
        return
    if (ds_dir / "info.json").is_file():
        meta_dir.mkdir(parents=True, exist_ok=True)
        for fn in ("info.json", "episodes.jsonl", "tasks.jsonl", "episodes_stats.jsonl", "stats.json", "modality.json"):
            src = ds_dir / fn
            if src.is_file() and not (meta_dir / fn).exists():
                os.replace(src, meta_dir / fn)


def discover_dataset_roots(input_path: Path) -> list[Path]:
    """Discover one or more LeRobot dataset roots under input_path (strictly read-only)."""
    root = input_path.resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Input directory does not exist: {root}")
    if (root / "meta/info.json").is_file() or (root / "info.json").is_file():
        return [root]

    found: dict[Path, None] = {}
    for p in sorted(root.rglob("info.json")):
        rel_parts = p.relative_to(root).parts
        if any(_is_ignored_dir_part(part) for part in rel_parts):
            continue
        if len(rel_parts) >= 2 and rel_parts[-2] == "meta":
            ds_root = p.parent.parent
        else:
            ds_root = p.parent
        found[ds_root] = None
    return sorted(found.keys())


def parse_fps_frac(s: str | None) -> float:
    if not s or "/" not in s:
        try:
            return float(s or 0)
        except ValueError:
            return 0.0
    a, b = s.split("/", 1)
    return float(a) / float(b) if float(b) else 0.0


def _parse_pos_int(val: Any) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        iv = int(str(val).strip())
        return iv if iv > 0 else None
    except (TypeError, ValueError):
        return None


def _parse_pos_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        fv = float(str(val).strip())
        return fv if math.isfinite(fv) and fv > 0.0 else None
    except (TypeError, ValueError):
        return None


def ffprobe_stream(mp4: Path, *, count_frames: bool = False) -> dict[str, Any]:
    cmd = ["ffprobe", "-v", "error"]
    if count_frames:
        cmd.append("-count_frames")
    cmd.extend([
        "-select_streams", "v:0",
        "-show_entries",
        "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,nb_frames,nb_read_frames,duration,has_b_frames,pix_fmt,time_base:format=duration",
        "-of", "json", str(mp4),
    ])
    out = subprocess.check_output(cmd, stderr=subprocess.PIPE).decode("utf-8")
    payload = json.loads(out)
    streams = payload.get("streams", [])
    assert streams, f"No video stream in {mp4}"
    st = dict(streams[0])
    if _parse_pos_float(st.get("duration")) is None:
        fmt_dur = _parse_pos_float((payload.get("format") or {}).get("duration"))
        if fmt_dur is not None:
            st["duration"] = f"{fmt_dur:.6f}"
    if count_frames and _parse_pos_int(st.get("nb_frames")) is None:
        nrf = _parse_pos_int(st.get("nb_read_frames"))
        if nrf is not None:
            st["nb_frames"] = str(nrf)
    return st


def probe_video_stream(mp4: Path) -> dict[str, Any]:
    """Fast in-process stream probe via PyAV (~0.3ms, zero subprocess), falling back to ffprobe."""
    if av is not None:
        try:
            with av.open(str(mp4)) as container:
                if container.streams.video:
                    s = container.streams.video[0]
                    cc = s.codec_context
                    if cc.name and cc.pix_fmt and s.width and s.height and s.frames and s.time_base:
                        avg_r = s.average_rate
                        r_r = s.guessed_rate or s.base_rate or avg_r
                        dur = (
                            float(s.duration * s.time_base)
                            if s.duration is not None
                            else (float(container.duration / 1_000_000.0) if container.duration is not None else 0.0)
                        )
                        return {
                            "codec_name": str(cc.name),
                            "width": int(s.width),
                            "height": int(s.height),
                            "r_frame_rate": f"{r_r.numerator}/{r_r.denominator}" if r_r else "0/1",
                            "avg_frame_rate": f"{avg_r.numerator}/{avg_r.denominator}" if avg_r else "0/1",
                            "nb_frames": str(int(s.frames)),
                            "duration": f"{dur:.6f}",
                            "has_b_frames": int(bool(cc.has_b_frames)),
                            "pix_fmt": str(cc.pix_fmt),
                            "time_base": f"{s.time_base.numerator}/{s.time_base.denominator}",
                        }
        except Exception:
            pass
    return ffprobe_stream(mp4)


def probe_video_clock(mp4: Path) -> dict[str, Any]:
    """Probe video stream clock metadata; if `nb_frames` is missing, fallback to `ffprobe -count_frames` for this file only."""
    st = probe_video_stream(mp4)
    nb_int = _parse_pos_int(st.get("nb_frames")) or _parse_pos_int(st.get("nb_read_frames"))
    dur_f = _parse_pos_float(st.get("duration"))
    if nb_int is None:
        st_cf = ffprobe_stream(mp4, count_frames=True)
        st = st_cf
        nb_int = _parse_pos_int(st.get("nb_read_frames")) or _parse_pos_int(st.get("nb_frames"))
        if dur_f is None:
            dur_f = _parse_pos_float(st.get("duration"))
    if nb_int is not None:
        st["nb_frames"] = str(nb_int)
    st["_nb_frames_int"] = nb_int
    st["_duration_float"] = dur_f
    return st


def extract_video_prefix_pts(mp4: Path, count: int) -> list[float]:
    """Decode presentation timestamps (seconds) of the first `count` displayed frames."""
    if count <= 0:
        return []
    if av is not None:
        try:
            pts: list[float] = []
            with av.open(str(mp4)) as container:
                if not container.streams.video:
                    raise RuntimeError(f"No video stream in {mp4}")
                stream = container.streams.video[0]
                default_tb = stream.time_base
                for frame in container.decode(video=0):
                    if frame.pts is None:
                        raise RuntimeError(f"Missing frame PTS at frame {len(pts)} in {mp4}")
                    tb = frame.time_base if frame.time_base is not None else default_tb
                    if tb is None:
                        raise RuntimeError(f"Missing time_base at frame {len(pts)} in {mp4}")
                    pts.append(float(frame.pts * tb))
                    if len(pts) >= count:
                        break
            return pts
        except Exception:
            pass

    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries", "frame=best_effort_timestamp_time,pts_time",
            "-of", "json", str(mp4),
        ],
        stderr=subprocess.PIPE,
    ).decode("utf-8")
    frames = json.loads(out).get("frames", [])
    pts_out: list[float] = []
    for fr in frames[:count]:
        raw = fr.get("best_effort_timestamp_time")
        if raw is None or raw == "N/A":
            raw = fr.get("pts_time")
        if raw is None or raw == "N/A":
            raise RuntimeError(f"Missing PTS in ffprobe frame output for {mp4}")
        pts_out.append(float(raw))
    return pts_out


def verify_prefix_pts(mp4: Path, prefix_len: int, fps: float) -> tuple[bool, str]:
    """Verify the common prefix `min(M, N)` frames have strictly increasing PTS within <=0.5 frame of nominal."""
    try:
        pts = extract_video_prefix_pts(mp4, prefix_len)
    except Exception as exc:
        return False, f"failed to read prefix PTS ({exc})"
    if len(pts) < prefix_len:
        return False, f"decoded only {len(pts)}/{prefix_len} prefix frames"
    arr = np.asarray(pts[:prefix_len], dtype=np.float64)
    if not np.all(np.isfinite(arr)):
        return False, "non-finite video PTS in prefix"
    if prefix_len >= 2 and not np.all(np.diff(arr) > 0.0):
        return False, "non-increasing video PTS in prefix"
    idx = np.arange(prefix_len, dtype=np.float64)
    max_err = float(np.max(np.abs(fps * arr - idx)))
    if max_err > CLOCK_FRAME_ERR_TOL:
        worst_i = int(np.argmax(np.abs(fps * arr - idx)))
        return (
            False,
            f"prefix PTS drift={max_err:.4f} frames > {CLOCK_FRAME_ERR_TOL} "
            f"(frame={worst_i}, pts={arr[worst_i]:.6f}s, nominal={worst_i / fps:.6f}s)",
        )
    return True, ""


def _arrow_scalar_col_to_1d(col: pa.ChunkedArray, dtype: Any) -> np.ndarray:
    comb = col.combine_chunks()
    t = comb.type
    if _is_list_arrow_type(t):
        if comb.null_count > 0:
            raise ValueError("Null entries in scalar/list column")
        flat = comb.flatten()
        if len(flat) != len(comb):
            raise ValueError(f"Expected 1 element per row in list column, got {len(flat)} for {len(comb)} rows")
        if flat.null_count > 0:
            if np.issubdtype(np.dtype(dtype), np.floating):
                return np.asarray([np.nan if x is None else x for x in flat.to_pylist()], dtype=dtype)
            raise ValueError("Null element inside list column")
        return flat.to_numpy(zero_copy_only=False).astype(dtype, copy=False)
    if comb.null_count > 0:
        if np.issubdtype(np.dtype(dtype), np.floating):
            return np.asarray([np.nan if x is None else x for x in comb.to_pylist()], dtype=dtype)
        raise ValueError("Null entries in integer column")
    return comb.to_numpy(zero_copy_only=False).astype(dtype, copy=False)


def check_parquet_episode_clock(
    frame_indices: np.ndarray,
    timestamps: np.ndarray,
    *,
    declared_length: int,
    fps: float,
    require_zero_start: bool = True,
) -> tuple[bool, str, dict[str, Any]]:
    """Validate source Parquet episode clock invariants (Contract C6)."""
    n = int(len(timestamps))
    metrics: dict[str, Any] = {
        "N": n,
        "parquet_dt_median": None,
        "parquet_span": None,
        "t0": None,
    }
    if n <= 0:
        return False, "empty episode parquet (N=0)", metrics
    if len(frame_indices) != n:
        return False, f"frame_index length {len(frame_indices)} != timestamp length {n}", metrics
    if n != declared_length:
        return False, f"parquet row count N={n} != declared episode length {declared_length}", metrics

    ts = np.asarray(timestamps, dtype=np.float64)
    if not np.all(np.isfinite(ts)):
        return False, "non-finite timestamp in parquet", metrics

    t0 = float(ts[0])
    metrics["t0"] = t0
    metrics["parquet_span"] = float(ts[-1] - ts[0]) if n >= 2 else 0.0
    if n >= 2:
        dts = np.diff(ts)
        metrics["parquet_dt_median"] = float(np.median(dts))

    fi = np.asarray(frame_indices, dtype=np.int64)
    if not np.array_equal(fi, np.arange(n, dtype=np.int64)):
        return False, f"frame_index is not contiguous 0..{n - 1}", metrics

    if n >= 2:
        dts = np.diff(ts)
        if not np.all(dts > 0.0):
            return False, f"timestamps not strictly increasing (min_dt={float(np.min(dts)):.6f})", metrics
        dt_med = float(metrics["parquet_dt_median"])
        dt_rel_err = abs(fps * dt_med - 1.0)
        if dt_rel_err > CLOCK_DT_REL_TOL:
            return (
                False,
                f"|f*median(dt)-1|={dt_rel_err:.4f} > {CLOCK_DT_REL_TOL} "
                f"(measured_hz={1.0 / dt_med:.3f} vs declared_fps={fps})",
                metrics,
            )
        idx = np.arange(n, dtype=np.float64)
        max_drift = float(np.max(np.abs(fps * (ts - t0) - idx)))
        if max_drift > CLOCK_FRAME_ERR_TOL:
            worst_i = int(np.argmax(np.abs(fps * (ts - t0) - idx)))
            return (
                False,
                f"per-frame parquet drift={max_drift:.4f} > {CLOCK_FRAME_ERR_TOL} frames "
                f"(i={worst_i}, t={ts[worst_i]:.6f}s, t0={t0:.6f}s)",
                metrics,
            )

    if require_zero_start and abs(fps * t0) > CLOCK_FRAME_ERR_TOL:
        return (
            False,
            f"episode timestamp does not start near 0: |f*t[0]|={abs(fps * t0):.4f} > {CLOCK_FRAME_ERR_TOL} (t[0]={t0:.6f}s)",
            metrics,
        )

    return True, "", metrics


def _format_clock_error(
    reason: str,
    *,
    episode_index: int,
    camera: str,
    parquet_dt_median: float | None,
    parquet_span: float | None,
    video_duration: float | None,
    nb_frames: int | None,
    declared_fps: float,
) -> str:
    dt_s = f"{parquet_dt_median:.6f}" if parquet_dt_median is not None else "None"
    span_s = f"{parquet_span:.6f}" if parquet_span is not None else "None"
    dur_s = f"{video_duration:.6f}" if video_duration is not None else "None"
    nf_s = str(nb_frames) if nb_frames is not None else "None"
    return (
        f"Source clock gate Tier-2 FAIL ({reason}): "
        f"episode_index={episode_index}, camera={camera}, "
        f"parquet_dt_median={dt_s}, parquet_span={span_s}, "
        f"video_duration={dur_s}, nb_frames={nf_s}, declared_fps={declared_fps}"
    )


def run_v2_source_clock_gate(
    ep_records: list[dict[str, Any]],
    kept_cams: list[str],
    fps: float,
    *,
    workers: int = 8,
) -> tuple[list[str], list[dict[str, Any]], int]:
    """Run full two-tier source clock gate across all kept v2 episodes and cameras."""
    if not ep_records or not kept_cams or fps <= 0:
        return [], [], 0

    def _check_one(item: dict[str, Any]) -> tuple[list[str], list[dict[str, Any]]]:
        ep_idx = int(item["episode_index"])
        decl_len = int(item["length"])
        pq_path = Path(item["src_pq"])
        src_vids: dict[str, Path] = {c: Path(item["src_vids"][c]) for c in kept_cams}

        pq_ok = False
        pq_err = ""
        metrics: dict[str, Any] = {"N": decl_len, "parquet_dt_median": None, "parquet_span": None, "t0": None}
        try:
            sch = pq.read_schema(pq_path)
            missing_cols = [c for c in ("frame_index", "timestamp") if c not in sch.names]
            if missing_cols:
                pq_err = f"missing required parquet columns: {missing_cols}"
            else:
                tbl = pq.read_table(pq_path, columns=["frame_index", "timestamp"])
                fi = _arrow_scalar_col_to_1d(tbl["frame_index"], np.int64)
                ts = _arrow_scalar_col_to_1d(tbl["timestamp"], np.float64)
                pq_ok, pq_err, metrics = check_parquet_episode_clock(
                    fi, ts, declared_length=decl_len, fps=fps, require_zero_start=True
                )
        except Exception as exc:
            pq_err = f"parquet read/parse error: {exc}"

        errs: list[str] = []
        adjs: list[dict[str, Any]] = []
        n_rows = int(metrics["N"])

        for cam in kept_cams:
            vp = src_vids[cam]
            m_frames: int | None = None
            vid_dur: float | None = None
            probe_err: str | None = None
            try:
                st = probe_video_clock(vp)
                m_frames = st.get("_nb_frames_int")
                vid_dur = st.get("_duration_float")
            except Exception as exc:
                probe_err = str(exc)

            if not pq_ok:
                errs.append(_format_clock_error(
                    f"parquet:{pq_err}",
                    episode_index=ep_idx,
                    camera=cam,
                    parquet_dt_median=metrics["parquet_dt_median"],
                    parquet_span=metrics["parquet_span"],
                    video_duration=vid_dur,
                    nb_frames=m_frames,
                    declared_fps=fps,
                ))
                break

            if probe_err is not None:
                errs.append(_format_clock_error(
                    f"video_probe_error:{probe_err}",
                    episode_index=ep_idx,
                    camera=cam,
                    parquet_dt_median=metrics["parquet_dt_median"],
                    parquet_span=metrics["parquet_span"],
                    video_duration=vid_dur,
                    nb_frames=m_frames,
                    declared_fps=fps,
                ))
                continue

            if m_frames is None or m_frames <= 0 or vid_dur is None or vid_dur <= 0.0:
                errs.append(_format_clock_error(
                    "insufficient_video_evidence: missing nb_frames or duration after ffprobe -count_frames",
                    episode_index=ep_idx,
                    camera=cam,
                    parquet_dt_median=metrics["parquet_dt_median"],
                    parquet_span=metrics["parquet_span"],
                    video_duration=vid_dur,
                    nb_frames=m_frames,
                    declared_fps=fps,
                ))
                continue

            dur_err = abs(fps * vid_dur - float(m_frames))
            if dur_err > CLOCK_FRAME_ERR_TOL:
                errs.append(_format_clock_error(
                    f"video_duration_mismatch: |f*D-M|={dur_err:.4f} > {CLOCK_FRAME_ERR_TOL}",
                    episode_index=ep_idx,
                    camera=cam,
                    parquet_dt_median=metrics["parquet_dt_median"],
                    parquet_span=metrics["parquet_span"],
                    video_duration=vid_dur,
                    nb_frames=m_frames,
                    declared_fps=fps,
                ))
                continue

            delta = m_frames - n_rows
            if n_rows == 1 and delta != 0:
                errs.append(_format_clock_error(
                    f"single_frame_episode_mismatch: N=1 only allows delta=0, got M={m_frames} (delta={delta})",
                    episode_index=ep_idx,
                    camera=cam,
                    parquet_dt_median=metrics["parquet_dt_median"],
                    parquet_span=metrics["parquet_span"],
                    video_duration=vid_dur,
                    nb_frames=m_frames,
                    declared_fps=fps,
                ))
                continue

            if abs(delta) > CLOCK_TIER1_MAX_DELTA:
                errs.append(_format_clock_error(
                    f"frame_delta_out_of_tier1: N={n_rows}, M={m_frames}, delta={delta} (|delta|>{CLOCK_TIER1_MAX_DELTA})",
                    episode_index=ep_idx,
                    camera=cam,
                    parquet_dt_median=metrics["parquet_dt_median"],
                    parquet_span=metrics["parquet_span"],
                    video_duration=vid_dur,
                    nb_frames=m_frames,
                    declared_fps=fps,
                ))
                continue

            if delta != 0:
                prefix_len = min(m_frames, n_rows)
                pts_ok, pts_err = verify_prefix_pts(vp, prefix_len, fps)
                if not pts_ok:
                    errs.append(_format_clock_error(
                        f"tier1_prefix_pts_failed: {pts_err}",
                        episode_index=ep_idx,
                        camera=cam,
                        parquet_dt_median=metrics["parquet_dt_median"],
                        parquet_span=metrics["parquet_span"],
                        video_duration=vid_dur,
                        nb_frames=m_frames,
                        declared_fps=fps,
                    ))
                    continue
                adjs.append({
                    "episode_index": ep_idx,
                    "camera": cam,
                    "N": n_rows,
                    "M": m_frames,
                    "delta": delta,
                    "operation": "trim_tail" if delta > 0 else "clone_last_frame",
                })
        return errs, adjs

    all_errs: list[str] = []
    all_adjs: list[dict[str, Any]] = []
    max_w = min(max(1, workers), len(ep_records), 16)
    if max_w > 1:
        with ThreadPoolExecutor(max_workers=max_w) as pool:
            for e_list, a_list in pool.map(_check_one, ep_records):
                all_errs.extend(e_list)
                all_adjs.extend(a_list)
    else:
        for item in ep_records:
            e_list, a_list = _check_one(item)
            all_errs.extend(e_list)
            all_adjs.extend(a_list)

    all_adjs.sort(key=lambda a: (int(a["episode_index"]), str(a["camera"])))
    max_delta = max((abs(int(a["delta"])) for a in all_adjs), default=0)
    return all_errs, all_adjs, max_delta


def run_v3_source_clock_gate(
    ds_dir: Path,
    ep_df_all: pd.DataFrame,
    kept_ep_df: pd.DataFrame,
    kept_cams: list[str],
    fps: float,
    *,
    workers: int = 8,
) -> tuple[list[str], list[dict[str, Any]], int, dict[tuple[str, int, int], tuple[int, int]]]:
    """Run full two-tier source clock gate across all kept v3 episodes and referenced video shards."""
    if kept_ep_df.empty or not kept_cams or fps <= 0:
        return [], [], 0, {}

    kept_ep_ids: set[int] = {int(x) for x in kept_ep_df["episode_index"].tolist()}
    decl_len_by_ep: dict[int, int] = {
        int(r["episode_index"]): int(r["length"])
        for r in kept_ep_df[["episode_index", "length"]].to_dict("records")
    }

    # 1. Read Parquet clock columns once per referenced data shard
    pq_paths_to_eps: dict[Path, list[int]] = {}
    has_data_cols = "data/chunk_index" in kept_ep_df.columns and "data/file_index" in kept_ep_df.columns
    if has_data_cols:
        for r in kept_ep_df[["episode_index", "data/chunk_index", "data/file_index"]].to_dict("records"):
            p = ds_dir / f"data/chunk-{int(r['data/chunk_index']):03d}/file-{int(r['data/file_index']):03d}.parquet"
            pq_paths_to_eps.setdefault(p, []).append(int(r["episode_index"]))
    else:
        for p in sorted((ds_dir / "data").glob("chunk-*/*.parquet")):
            pq_paths_to_eps[p] = []

    ep_pq_results: dict[int, tuple[bool, str, dict[str, Any]]] = {}

    def _check_pq_file(item: tuple[Path, list[int]]) -> dict[int, tuple[bool, str, dict[str, Any]]]:
        p, expected_eps = item
        out: dict[int, tuple[bool, str, dict[str, Any]]] = {}
        try:
            sch = pq.read_schema(p)
            missing = [c for c in ("episode_index", "frame_index", "timestamp") if c not in sch.names]
            if missing:
                for ep_id in expected_eps:
                    out[ep_id] = (
                        False,
                        f"missing required parquet columns {missing} in {p.name}",
                        {"N": 0, "parquet_dt_median": None, "parquet_span": None, "t0": None},
                    )
                return out
            tbl = pq.read_table(p, columns=["episode_index", "frame_index", "timestamp"])
            ep_arr = _arrow_scalar_col_to_1d(tbl["episode_index"], np.int64)
            fi_arr = _arrow_scalar_col_to_1d(tbl["frame_index"], np.int64)
            ts_arr = _arrow_scalar_col_to_1d(tbl["timestamp"], np.float64)
        except Exception as exc:
            for ep_id in expected_eps:
                out[ep_id] = (
                    False,
                    f"parquet read error in {p.name}: {exc}",
                    {"N": 0, "parquet_dt_median": None, "parquet_span": None, "t0": None},
                )
            return out

        target_eps = expected_eps if expected_eps else sorted({int(x) for x in ep_arr.tolist() if int(x) in kept_ep_ids})
        for ep_id in target_eps:
            mask = ep_arr == ep_id
            sub_fi = fi_arr[mask]
            sub_ts = ts_arr[mask]
            out[ep_id] = check_parquet_episode_clock(
                sub_fi,
                sub_ts,
                declared_length=decl_len_by_ep.get(ep_id, int(len(sub_ts))),
                fps=fps,
                require_zero_start=True,
            )
        return out

    pq_items = list(pq_paths_to_eps.items())
    max_w = min(max(1, workers), max(1, len(pq_items)), 16)
    if max_w > 1 and len(pq_items) > 1:
        with ThreadPoolExecutor(max_workers=max_w) as pool:
            for res_map in pool.map(_check_pq_file, pq_items):
                ep_pq_results.update(res_map)
    else:
        for it in pq_items:
            ep_pq_results.update(_check_pq_file(it))

    for ep_id in sorted(kept_ep_ids):
        if ep_id not in ep_pq_results:
            ep_pq_results[ep_id] = (
                False,
                "episode rows not found in data parquet files",
                {"N": 0, "parquet_dt_median": None, "parquet_span": None, "t0": None},
            )

    # 2. Check all referenced video shards across all kept cameras
    shard_tasks: list[tuple[str, int, int, list[dict[str, Any]], list[dict[str, Any]]]] = []
    for cam in kept_cams:
        c_col = f"videos/{cam}/chunk_index"
        f_col = f"videos/{cam}/file_index"
        t0_col = f"videos/{cam}/from_timestamp"
        t1_col = f"videos/{cam}/to_timestamp"
        if c_col not in ep_df_all.columns or f_col not in ep_df_all.columns:
            continue
        all_by_shard: dict[tuple[int, int], list[dict[str, Any]]] = {}
        for r in ep_df_all.to_dict("records"):
            key = (int(r[c_col]), int(r[f_col]))
            all_by_shard.setdefault(key, []).append(r)
        kept_by_shard: dict[tuple[int, int], list[dict[str, Any]]] = {}
        for r in kept_ep_df.to_dict("records"):
            key = (int(r[c_col]), int(r[f_col]))
            kept_by_shard.setdefault(key, []).append(r)
        for (vc, vf), kept_rows in sorted(kept_by_shard.items()):
            orig_rows = all_by_shard.get((vc, vf), kept_rows)
            if t0_col in ep_df_all.columns:
                orig_rows = sorted(orig_rows, key=lambda x: (float(x[t0_col]), int(x["episode_index"])))
                kept_rows = sorted(kept_rows, key=lambda x: (float(x[t0_col]), int(x["episode_index"])))
            shard_tasks.append((cam, vc, vf, orig_rows, kept_rows))

    def _check_shard(
        task: tuple[str, int, int, list[dict[str, Any]], list[dict[str, Any]]],
    ) -> tuple[list[str], list[dict[str, Any]], dict[tuple[str, int, int], tuple[int, int]]]:
        cam, vc, vf, orig_rows, kept_rows = task
        t0_col = f"videos/{cam}/from_timestamp"
        t1_col = f"videos/{cam}/to_timestamp"
        mp4 = ds_dir / f"videos/{cam}/chunk-{vc:03d}/file-{vf:03d}.mp4"
        errs: list[str] = []
        adjs: list[dict[str, Any]] = []
        shard_targets: dict[tuple[str, int, int], tuple[int, int]] = {}

        m_frames: int | None = None
        vid_dur: float | None = None
        probe_err: str | None = None
        try:
            st = probe_video_clock(mp4)
            m_frames = st.get("_nb_frames_int")
            vid_dur = st.get("_duration_float")
        except Exception as exc:
            probe_err = str(exc)

        # Report any Parquet failures on kept episodes in this shard with real video metrics
        any_pq_fail = False
        for r in kept_rows:
            ep_id = int(r["episode_index"])
            pq_ok, pq_err, metrics = ep_pq_results[ep_id]
            if not pq_ok:
                any_pq_fail = True
                errs.append(_format_clock_error(
                    f"parquet:{pq_err}",
                    episode_index=ep_id,
                    camera=cam,
                    parquet_dt_median=metrics["parquet_dt_median"],
                    parquet_span=metrics["parquet_span"],
                    video_duration=vid_dur,
                    nb_frames=m_frames,
                    declared_fps=fps,
                ))
        if any_pq_fail:
            return errs, adjs, shard_targets

        rep_ep = int(kept_rows[0]["episode_index"])
        rep_metrics = ep_pq_results[rep_ep][2]

        if probe_err is not None:
            errs.append(_format_clock_error(
                f"video_probe_error:{probe_err}",
                episode_index=rep_ep,
                camera=cam,
                parquet_dt_median=rep_metrics["parquet_dt_median"],
                parquet_span=rep_metrics["parquet_span"],
                video_duration=vid_dur,
                nb_frames=m_frames,
                declared_fps=fps,
            ))
            return errs, adjs, shard_targets

        if m_frames is None or m_frames <= 0 or vid_dur is None or vid_dur <= 0.0:
            errs.append(_format_clock_error(
                "insufficient_video_evidence: missing nb_frames or duration after ffprobe -count_frames",
                episode_index=rep_ep,
                camera=cam,
                parquet_dt_median=rep_metrics["parquet_dt_median"],
                parquet_span=rep_metrics["parquet_span"],
                video_duration=vid_dur,
                nb_frames=m_frames,
                declared_fps=fps,
            ))
            return errs, adjs, shard_targets

        dur_err = abs(fps * vid_dur - float(m_frames))
        if dur_err > CLOCK_FRAME_ERR_TOL:
            errs.append(_format_clock_error(
                f"video_duration_mismatch: |f*D-M|={dur_err:.4f} > {CLOCK_FRAME_ERR_TOL}",
                episode_index=rep_ep,
                camera=cam,
                parquet_dt_median=rep_metrics["parquet_dt_median"],
                parquet_span=rep_metrics["parquet_span"],
                video_duration=vid_dur,
                nb_frames=m_frames,
                declared_fps=fps,
            ))
            return errs, adjs, shard_targets

        # Validate each kept episode's declared video timestamp window
        for r in kept_rows:
            ep_id = int(r["episode_index"])
            n_ep = int(ep_pq_results[ep_id][2]["N"])
            ep_m = ep_pq_results[ep_id][2]
            if t0_col in r and t1_col in r:
                ft0, ft1 = float(r[t0_col]), float(r[t1_col])
                win_err = abs(fps * (ft1 - ft0) - float(n_ep))
                if not (math.isfinite(ft0) and math.isfinite(ft1)) or ft0 < -CLOCK_FRAME_ERR_TOL / fps or win_err > CLOCK_FRAME_ERR_TOL:
                    errs.append(_format_clock_error(
                        f"video_window_mismatch: from={ft0:.6f}, to={ft1:.6f}, |f*(to-from)-N|={win_err:.4f} > {CLOCK_FRAME_ERR_TOL}",
                        episode_index=ep_id,
                        camera=cam,
                        parquet_dt_median=ep_m["parquet_dt_median"],
                        parquet_span=ep_m["parquet_span"],
                        video_duration=vid_dur,
                        nb_frames=m_frames,
                        declared_fps=fps,
                    ))
                    return errs, adjs, shard_targets

        n_shard = sum(int(r["length"]) for r in orig_rows)
        delta = m_frames - n_shard
        tail_ep = int(orig_rows[-1]["episode_index"])
        tail_metrics = ep_pq_results.get(tail_ep, ep_pq_results[rep_ep])[2]

        if len(orig_rows) == 1 and n_shard == 1 and delta != 0:
            errs.append(_format_clock_error(
                f"single_frame_episode_mismatch: N=1 only allows delta=0, got M={m_frames} (delta={delta})",
                episode_index=rep_ep,
                camera=cam,
                parquet_dt_median=rep_metrics["parquet_dt_median"],
                parquet_span=rep_metrics["parquet_span"],
                video_duration=vid_dur,
                nb_frames=m_frames,
                declared_fps=fps,
            ))
            return errs, adjs, shard_targets

        if abs(delta) > CLOCK_TIER1_MAX_DELTA:
            errs.append(_format_clock_error(
                f"frame_delta_out_of_tier1: N_shard={n_shard}, M={m_frames}, delta={delta} (|delta|>{CLOCK_TIER1_MAX_DELTA})",
                episode_index=tail_ep if tail_ep in kept_ep_ids else rep_ep,
                camera=cam,
                parquet_dt_median=tail_metrics["parquet_dt_median"],
                parquet_span=tail_metrics["parquet_span"],
                video_duration=vid_dur,
                nb_frames=m_frames,
                declared_fps=fps,
            ))
            return errs, adjs, shard_targets

        if delta != 0:
            prefix_len = min(m_frames, n_shard)
            pts_ok, pts_err = verify_prefix_pts(mp4, prefix_len, fps)
            if not pts_ok:
                errs.append(_format_clock_error(
                    f"tier1_prefix_pts_failed: {pts_err}",
                    episode_index=tail_ep if tail_ep in kept_ep_ids else rep_ep,
                    camera=cam,
                    parquet_dt_median=tail_metrics["parquet_dt_median"],
                    parquet_span=tail_metrics["parquet_span"],
                    video_duration=vid_dur,
                    nb_frames=m_frames,
                    declared_fps=fps,
                ))
                return errs, adjs, shard_targets

            adj_ep = tail_ep if tail_ep in kept_ep_ids else rep_ep
            adjs.append({
                "episode_index": adj_ep,
                "camera": cam,
                "N": int(decl_len_by_ep.get(adj_ep, n_shard)) if len(orig_rows) == 1 else n_shard,
                "M": m_frames,
                "delta": delta,
                "operation": "trim_tail" if delta > 0 else "clone_last_frame",
            })
            shard_targets[(cam, vc, vf)] = (n_shard, m_frames)

        return errs, adjs, shard_targets

    all_errs: list[str] = []
    all_adjs: list[dict[str, Any]] = []
    all_shard_targets: dict[tuple[str, int, int], tuple[int, int]] = {}
    if shard_tasks:
        sh_w = min(max(1, workers), len(shard_tasks), 16)
        if sh_w > 1 and len(shard_tasks) > 1:
            with ThreadPoolExecutor(max_workers=sh_w) as pool:
                for e_list, a_list, st_map in pool.map(_check_shard, shard_tasks):
                    all_errs.extend(e_list)
                    all_adjs.extend(a_list)
                    all_shard_targets.update(st_map)
        else:
            for st_task in shard_tasks:
                e_list, a_list, st_map = _check_shard(st_task)
                all_errs.extend(e_list)
                all_adjs.extend(a_list)
                all_shard_targets.update(st_map)
    else:
        # Fallback if episode metadata lacks video chunk/file index columns: still report Parquet clock failures
        for ep_id in sorted(kept_ep_ids):
            pq_ok, pq_err, metrics = ep_pq_results[ep_id]
            if not pq_ok:
                all_errs.append(_format_clock_error(
                    f"parquet:{pq_err}",
                    episode_index=ep_id,
                    camera=kept_cams[0],
                    parquet_dt_median=metrics["parquet_dt_median"],
                    parquet_span=metrics["parquet_span"],
                    video_duration=None,
                    nb_frames=None,
                    declared_fps=fps,
                ))

    all_adjs.sort(key=lambda a: (int(a["episode_index"]), str(a["camera"])))
    max_delta = max((abs(int(a["delta"])) for a in all_adjs), default=0)
    return all_errs, all_adjs, max_delta, all_shard_targets


def _is_shard_mp4(p: Path) -> bool:
    return p.name.endswith(".mp4") and not p.name.endswith(".tmp.mp4") and not p.name.startswith(".split_")


def _matches_adapted_spec(st: dict[str, Any], fps: float) -> bool:
    avg_f = parse_fps_frac(st.get("avg_frame_rate"))
    r_f = parse_fps_frac(st.get("r_frame_rate"))
    return (
        st.get("codec_name") == "h264"
        and st.get("pix_fmt") == "yuv420p"
        and int(st.get("has_b_frames", 1)) == 0
        and st.get("time_base") == f"1/{TIMESCALE}"
        and int(st.get("nb_frames") or 0) > 0
        and abs(avg_f - fps) < 0.05
        and (r_f <= 0 or abs(r_f - avg_f) < 0.05)
    )


def _verify_sample_torchcodec(sample_mp4: Path, fps: float) -> bool:
    try:
        dec = VideoDecoder(str(sample_mp4), device="cpu", seek_mode="approximate")
        md = dec.metadata
        if not (md.num_frames > 0 and md.average_fps and abs(md.average_fps - fps) < 0.05):
            return False
        idxs = sorted({0, min(50, md.num_frames - 1), md.num_frames // 2, md.num_frames - 1})
        norm_ts_f32 = [float(np.float32(i / md.average_fps)) for i in idxs]
        batch = dec.get_frames_at(indices=idxs)
        pts = [p.item() for p in batch.pts_seconds]
        err = max(abs(a - b) for a, b in zip(norm_ts_f32, pts))
        return err < 1e-4
    except Exception:
        return False


def _can_stage_in_tmp() -> bool:
    try:
        tmp_p = Path("/tmp")
        return tmp_p.is_dir() and shutil.disk_usage(tmp_p).free >= V3_TMP_STAGE_MIN_FREE_BYTES
    except OSError:
        return False


def verify_mp4_torchcodec(mp4: Path, intervals: list[tuple[float, float]], fps: float, total_expected: int) -> None:
    st = ffprobe_stream(mp4)
    assert st.get("codec_name") == "h264", f"bad codec: {st}"
    assert st.get("pix_fmt") == "yuv420p", f"bad pix_fmt: {st}"
    assert int(st.get("has_b_frames", 1)) == 0, f"non-zero b-frames: {st}"
    nf = int(st.get("nb_frames") or 0)
    assert nf == total_expected, f"nb_frames {nf} != {total_expected}"

    dec = VideoDecoder(str(mp4), device="cpu", seek_mode="approximate")
    md = dec.metadata
    assert md.num_frames == total_expected, f"torchcodec num_frames {md.num_frames} != {total_expected}"
    check_idxs = sorted({0, len(intervals) // 2, len(intervals) - 1})
    for ci in check_idxs:
        t0, t1 = intervals[ci]
        q_ts = [t0, min(t0 + 49.0 / fps, max(t0, t1 - 1.0 / fps))]
        f_idxs = [max(0, min(round(ts * md.average_fps), md.num_frames - 1)) for ts in q_ts]
        norm_ts_f32 = [float(np.float32(fi / md.average_fps)) for fi in f_idxs]
        batch = dec.get_frames_at(indices=f_idxs)
        pts = [p.item() for p in batch.pts_seconds]
        err = max(abs(a - b) for a, b in zip(norm_ts_f32, pts))
        assert err < 1e-4, f"{mp4}: torchcodec float32 seek err={err:.6f} >= 1e-4 (ts={norm_ts_f32} pts={pts})"


def _run_raw_pipe_encode(
    src_mp4s: list[Path],
    expected_lengths: list[int],
    src_meta: list[dict[str, Any]],
    local_out: Path,
    fps: float,
    w: int,
    h: int,
    ffmpeg_threads: int,
    use_nvenc: bool,
    nvenc: NvencPool,
) -> None:
    fps_int = int(round(fps))
    fps_str = str(fps_int) if abs(fps - fps_int) < 1e-3 else f"{fps:.6g}"
    gop = max(2, min(30, fps_int))
    frame_bytes = w * h * 3 // 2
    enc_codec_args, enc_env = nvenc.build_h264_enc_args(gop, fps_str, ffmpeg_threads, use_nvenc)
    enc_cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{w}x{h}", "-r", fps_str,
        "-i", "pipe:0",
        *enc_codec_args,
        str(local_out),
    ]
    enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, env=enc_env)
    assert enc.stdin is not None
    try:
        for sp, elen, st in zip(src_mp4s, expected_lengths, src_meta):
            nf = int(st.get("nb_frames") or 0)
            need_bytes = elen * frame_bytes
            scale_part = f"scale={w}:{h}," if (int(st.get("width", 0)) != w or int(st.get("height", 0)) != h) else ""
            if nf == elen:
                vf = f"{scale_part}format=yuv420p"
            elif nf > elen:
                # Tier 1 exact tail trim (no fps resampling!)
                vf = f"{scale_part}format=yuv420p,trim=start_frame=0:end_frame={elen},setpts=N/({fps_str}*TB)"
            else:
                # Tier 1 exact tail clone of last frame (no fps resampling!)
                clone_n = elen - nf
                vf = f"{scale_part}format=yuv420p,tpad=stop_mode=clone:stop={clone_n},trim=start_frame=0:end_frame={elen},setpts=N/({fps_str}*TB)"
            dec_cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-i", str(sp), "-an", "-sn", "-dn",
                "-vf", vf,
                "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1",
            ]
            dec = subprocess.Popen(dec_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert dec.stdout is not None
            written = 0
            try:
                while written < need_bytes:
                    chunk = dec.stdout.read(min(4 * 1024 * 1024, need_bytes - written))
                    if not chunk:
                        break
                    enc.stdin.write(chunk)
                    written += len(chunk)
                while dec.stdout.read(1024 * 1024):
                    pass
                dec_err = dec.stderr.read().decode("utf-8", "replace") if dec.stderr else ""
                drc = dec.wait()
            except Exception:
                with suppress(Exception):
                    dec.kill()
                    dec.wait()
                raise
            if drc != 0 or written != need_bytes:
                raise RuntimeError(
                    f"Stream raw decode failed {sp}: rc={drc} written={written} need={need_bytes} err={dec_err.strip()}"
                )
        enc.stdin.close()
        err_out = enc.stderr.read().decode("utf-8", "replace") if enc.stderr else ""
        rc = enc.wait()
        if rc != 0:
            raise RuntimeError(f"h264 encode failed (nvenc={use_nvenc}) {local_out}: rc={rc} err={err_out.strip()}")
    except Exception:
        with suppress(Exception):
            enc.stdin.close()
        with suppress(Exception):
            enc.kill()
            enc.wait()
        raise


def encode_shard_via_raw_pipe(
    src_mp4s: list[Path],
    expected_lengths: list[int],
    src_meta: list[dict[str, Any]],
    local_out: Path,
    fps: float,
    w: int,
    h: int,
    ffmpeg_threads: int,
    nvenc: NvencPool,
) -> None:
    if nvenc.enabled:
        with nvenc.sem:
            try:
                _run_raw_pipe_encode(src_mp4s, expected_lengths, src_meta, local_out, fps, w, h, ffmpeg_threads, True, nvenc)
                return
            except Exception as nv_exc:
                print(f"  [NVENC-FALLBACK->CPU] {local_out.name}: {str(nv_exc)[:180]}", flush=True)
                with suppress(OSError):
                    local_out.unlink()
    _run_raw_pipe_encode(src_mp4s, expected_lengths, src_meta, local_out, fps, w, h, ffmpeg_threads, False, nvenc)


def concat_or_encode_shard_video(
    src_mp4s: list[Path],
    expected_lengths: list[int],
    dst_mp4: Path,
    work_tmp: Path,
    fps: float,
    ffmpeg_threads: int,
    nvenc: NvencPool,
) -> tuple[list[tuple[float, float]], int, int, str]:
    total_expected = sum(expected_lengths)
    work_tmp.mkdir(parents=True, exist_ok=True)
    local_out = work_tmp / f"{dst_mp4.stem}_{os.getpid()}_{id(src_mp4s)}.mp4"
    concat_txt = work_tmp / f"{dst_mp4.stem}_{os.getpid()}_{id(src_mp4s)}.txt"

    src_meta = [probe_video_clock(sp) for sp in src_mp4s]
    w = int(src_meta[0]["width"])
    h = int(src_meta[0]["height"])
    w = w - (w % 2)
    h = h - (h % 2)

    intervals: list[tuple[float, float]] = []
    cur_f = 0
    for elen in expected_lengths:
        intervals.append((cur_f / float(fps), (cur_f + elen) / float(fps)))
        cur_f += elen

    can_try_copy = all(
        st.get("codec_name") == "h264"
        and st.get("pix_fmt") == "yuv420p"
        and int(st.get("has_b_frames", 1)) == 0
        and int(st.get("width", 0)) == w
        and int(st.get("height", 0)) == h
        and int(st.get("nb_frames") or 0) == elen
        and abs(parse_fps_frac(st.get("avg_frame_rate")) - fps) < 0.05
        for st, elen in zip(src_meta, expected_lengths)
    )

    try:
        copied_ok = False
        if can_try_copy:
            lines = []
            for sp in src_mp4s:
                esc = str(sp).replace("'", "'\\''")
                lines.append(f"file '{esc}'\n")
            concat_txt.write_text("".join(lines), encoding="utf-8")
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", str(concat_txt),
                "-c", "copy", "-movflags", "+faststart", str(local_out),
            ]
            res = subprocess.run(cmd, capture_output=True, text=True)
            if res.returncode == 0 and local_out.is_file():
                try:
                    verify_mp4_torchcodec(local_out, intervals, fps, total_expected)
                    copied_ok = True
                except Exception as exc:
                    print(f"    [copy-concat fallback -> raw-pipe] {dst_mp4.name}: {exc}", flush=True)
                    with suppress(OSError):
                        local_out.unlink()

        if not copied_ok:
            encode_shard_via_raw_pipe(src_mp4s, expected_lengths, src_meta, local_out, fps, w, h, ffmpeg_threads, nvenc)
            verify_mp4_torchcodec(local_out, intervals, fps, total_expected)

        mp4_sha256 = dataset_seal.compute_file_sha256(local_out)
        dst_mp4.parent.mkdir(parents=True, exist_ok=True)
        part = dst_mp4.with_name(dst_mp4.name + ".part")
        shutil.copy2(local_out, part)
        os.replace(part, dst_mp4)
        return intervals, w, h, mp4_sha256
    finally:
        with suppress(OSError):
            concat_txt.unlink()
        with suppress(OSError):
            local_out.unlink()


# ----------------------------- Stats, Tasks & Schema ----------------------------- #


class _WelfordChanAccumulator:
    """Streaming FP64 Welford/Chan accumulator (population std = sqrt(M2/count), strict 0.0 on constants)."""

    def __init__(self, dim: int) -> None:
        self.dim = dim
        self.count = 0
        self.mean = np.zeros(dim, dtype=np.float64)
        self.m2 = np.zeros(dim, dtype=np.float64)
        self.vmin = np.full(dim, np.inf, dtype=np.float64)
        self.vmax = np.full(dim, -np.inf, dtype=np.float64)

    def update(self, batch: np.ndarray) -> None:
        x = np.asarray(batch, dtype=np.float64)
        if x.ndim == 1:
            x = x[:, None]
        m = int(x.shape[0])
        if m == 0:
            return
        if not np.all(np.isfinite(x)):
            raise ValueError("Non-finite value encountered while computing FP64 stats")
        b_min = np.min(x, axis=0)
        b_max = np.max(x, axis=0)
        b_mean = np.mean(x, axis=0, dtype=np.float64)
        b_m2 = np.sum((x - b_mean) ** 2, axis=0, dtype=np.float64)
        if self.count == 0:
            self.count = m
            self.mean = b_mean
            self.m2 = b_m2
            self.vmin = b_min
            self.vmax = b_max
        else:
            new_n = self.count + m
            delta = b_mean - self.mean
            self.mean = self.mean + delta * (m / float(new_n))
            self.m2 = self.m2 + b_m2 + (delta ** 2) * (float(self.count) * float(m) / float(new_n))
            self.count = new_n
            self.vmin = np.minimum(self.vmin, b_min)
            self.vmax = np.maximum(self.vmax, b_max)

    def finalize_moments(self) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        assert self.count > 0
        const_mask = self.vmin == self.vmax
        std = np.sqrt(np.maximum(self.m2 / float(self.count), 0.0))
        mean = np.where(const_mask, self.vmin, self.mean)
        std = np.where(const_mask, 0.0, std)
        return self.vmin, self.vmax, mean, std


def _arrow_array_to_2d_f64(arr: pa.Array) -> np.ndarray:
    """Convert one PyArrow batch Array (scalar, fixed_size_list, or list) to 2D float64 (M, D)."""
    n = len(arr)
    t = arr.type
    if pa.types.is_fixed_size_list(t) and arr.null_count == 0:
        vals = arr.values
        if vals.null_count == 0:
            return vals.to_numpy(zero_copy_only=False).astype(np.float64, copy=False).reshape(n, t.list_size)
    if (pa.types.is_list(t) or pa.types.is_large_list(t)) and arr.null_count == 0:
        vals = arr.values
        if vals.null_count == 0 and n > 0 and len(vals) % n == 0:
            d = len(vals) // n
            offs = arr.offsets.to_numpy(zero_copy_only=False)
            if np.all(np.diff(offs) == d):
                return vals.to_numpy(zero_copy_only=False).astype(np.float64, copy=False).reshape(n, d)
    if (pa.types.is_floating(t) or pa.types.is_integer(t) or pa.types.is_boolean(t)) and arr.null_count == 0:
        return arr.to_numpy(zero_copy_only=False).astype(np.float64, copy=False).reshape(n, 1)
    out = np.asarray(arr.to_pylist(), dtype=np.float64)
    if out.ndim == 1:
        out = out[:, None]
    return out


def compute_fp64_stats_from_parquets(
    pq_files: list[Path],
    *,
    columns: list[str] | None = None,
    batch_size: int = 65536,
) -> dict[str, Any]:
    """Stream final kept data Parquets in batches to compute FP64 Welford/Chan + quantiles stats."""
    if not pq_files:
        return {}
    first_sch = pq.read_schema(pq_files[0])
    if columns is None:
        target_cols: list[str] = []
        for field in first_sch:
            ok, _ = is_clean_numeric_column(field.type, None)
            if ok:
                target_cols.append(field.name)
    else:
        target_cols = [c for c in columns if c in first_sch.names]
    if not target_cols:
        return {}

    total_rows = sum(int(pq.ParquetFile(p).metadata.num_rows) for p in pq_files)
    if total_rows <= 0:
        return {}

    accs: dict[str, _WelfordChanAccumulator] = {}
    exact_bufs: dict[str, np.ndarray] = {}
    exact_offsets: dict[str, int] = {}
    large_cols: set[str] = set()

    for p in pq_files:
        pf = pq.ParquetFile(p)
        for batch in pf.iter_batches(batch_size=batch_size, columns=target_cols):
            if batch.num_rows == 0:
                continue
            for col in target_cols:
                mat = _arrow_array_to_2d_f64(batch.column(col))
                m, d = mat.shape
                if col not in accs:
                    accs[col] = _WelfordChanAccumulator(d)
                    if total_rows * d <= EXACT_QUANTILE_MAX_ELEMS:
                        exact_bufs[col] = np.empty((total_rows, d), dtype=np.float64)
                        exact_offsets[col] = 0
                    else:
                        large_cols.add(col)
                accs[col].update(mat)
                if col in exact_bufs:
                    off = exact_offsets[col]
                    exact_bufs[col][off : off + m] = mat
                    exact_offsets[col] = off + m

    # Compute exact quantiles from buffered FP64 arrays; for ultra-large columns, use high-res FP64 histogram
    quantiles_by_col: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
    for col, buf in exact_bufs.items():
        used = exact_offsets[col]
        arr = buf[:used]
        vmin, vmax, _, _ = accs[col].finalize_moments()
        const_mask = vmin == vmax
        qs = np.quantile(arr, [0.01, 0.02, 0.98, 0.99], axis=0)
        q01 = np.where(const_mask, vmin, qs[0])
        q02 = np.where(const_mask, vmin, qs[1])
        q98 = np.where(const_mask, vmin, qs[2])
        q99 = np.where(const_mask, vmin, qs[3])
        quantiles_by_col[col] = (q01, q02, q98, q99)

    if large_cols:
        n_bins = 100_000
        lcols_sorted = sorted(large_cols)
        hist_by_col: dict[str, np.ndarray] = {}
        bounds_by_col: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        for col in lcols_sorted:
            vmin, vmax, _, _ = accs[col].finalize_moments()
            bounds_by_col[col] = (vmin, vmax)
            hist_by_col[col] = np.zeros((accs[col].dim, n_bins), dtype=np.int64)
        for p in pq_files:
            pf = pq.ParquetFile(p)
            for batch in pf.iter_batches(batch_size=batch_size, columns=lcols_sorted):
                if batch.num_rows == 0:
                    continue
                for col in lcols_sorted:
                    mat = _arrow_array_to_2d_f64(batch.column(col))
                    vmin, vmax = bounds_by_col[col]
                    span = vmax - vmin
                    for di in range(mat.shape[1]):
                        if span[di] <= 0.0:
                            continue
                        scaled = (mat[:, di] - vmin[di]) / span[di] * (n_bins - 1)
                        bidx = np.clip(np.rint(scaled).astype(np.int64), 0, n_bins - 1)
                        hist_by_col[col][di] += np.bincount(bidx, minlength=n_bins)
        for col in lcols_sorted:
            vmin, vmax = bounds_by_col[col]
            span = vmax - vmin
            d = accs[col].dim
            tot_n = accs[col].count
            qs_out = [np.empty(d, dtype=np.float64) for _ in range(4)]
            probs = (0.01, 0.02, 0.98, 0.99)
            for di in range(d):
                if span[di] <= 0.0:
                    for qi in range(4):
                        qs_out[qi][di] = vmin[di]
                    continue
                cdf = np.cumsum(hist_by_col[col][di]) / float(tot_n)
                for qi, pr in enumerate(probs):
                    bi = int(np.searchsorted(cdf, pr))
                    bi = min(bi, n_bins - 1)
                    qs_out[qi][di] = vmin[di] + (bi / float(n_bins - 1)) * span[di]
            quantiles_by_col[col] = (qs_out[0], qs_out[1], qs_out[2], qs_out[3])

    out: dict[str, Any] = {}
    for col in target_cols:
        if col not in accs:
            continue
        vmin, vmax, mean, std = accs[col].finalize_moments()
        q01, q02, q98, q99 = quantiles_by_col[col]
        out[col] = {
            "min": vmin.tolist(),
            "max": vmax.tolist(),
            "mean": mean.tolist(),
            "std": std.tolist(),
            "q01": q01.tolist(),
            "q02": q02.tolist(),
            "q98": q98.tolist(),
            "q99": q99.tolist(),
            "count": [int(accs[col].count)],
        }
    return out


def _nested_to_f64_ndarray(val: Any) -> np.ndarray | None:
    if val is None:
        return None
    if isinstance(val, np.ndarray):
        if val.dtype != object:
            arr = val.astype(np.float64, copy=False)
            return arr if np.all(np.isfinite(arr)) else None
        children = [_nested_to_f64_ndarray(x) for x in val.tolist()]
        if not children or any(c is None for c in children):
            return None
        try:
            arr = np.stack(children, axis=0)  # type: ignore[arg-type]
            return arr if np.all(np.isfinite(arr)) else None
        except ValueError:
            return None
    if isinstance(val, (list, tuple)):
        children = [_nested_to_f64_ndarray(x) for x in val]
        if not children or any(c is None for c in children):
            return None
        try:
            arr = np.stack(children, axis=0)  # type: ignore[arg-type]
            return arr if np.all(np.isfinite(arr)) else None
        except ValueError:
            return None
    if isinstance(val, (int, float, np.number)) and not isinstance(val, bool):
        fv = float(val)
        return np.asarray(fv, dtype=np.float64) if math.isfinite(fv) else None
    return None


def merge_episode_video_stats_fp64(ep_df: pd.DataFrame, cam: str) -> dict[str, Any] | None:
    """Merge per-episode video pixel stats (min/max/mean/std/count) in FP64 using Chan's formula.

    Returns None if per-episode stats columns are missing or inconsistent (never reuses stale global video stats).
    """
    req = [f"stats/{cam}/{k}" for k in ("min", "max", "mean", "std", "count")]
    if ep_df is None or ep_df.empty or not all(c in ep_df.columns for c in req):
        return None

    mins: list[np.ndarray] = []
    maxs: list[np.ndarray] = []
    means: list[np.ndarray] = []
    stds: list[np.ndarray] = []
    counts: list[float] = []
    expected_shape: tuple[int, ...] | None = None

    for row in ep_df[req].to_dict("records"):
        c_arr = _nested_to_f64_ndarray(row[f"stats/{cam}/count"])
        if c_arr is None or c_arr.size != 1:
            return None
        c_val = float(c_arr.reshape(-1)[0])
        if c_val <= 0.0:
            return None
        a_min = _nested_to_f64_ndarray(row[f"stats/{cam}/min"])
        a_max = _nested_to_f64_ndarray(row[f"stats/{cam}/max"])
        a_mean = _nested_to_f64_ndarray(row[f"stats/{cam}/mean"])
        a_std = _nested_to_f64_ndarray(row[f"stats/{cam}/std"])
        if a_min is None or a_max is None or a_mean is None or a_std is None:
            return None
        if not (a_min.shape == a_max.shape == a_mean.shape == a_std.shape):
            return None
        if expected_shape is None:
            expected_shape = a_min.shape
        elif a_min.shape != expected_shape:
            return None
        mins.append(a_min)
        maxs.append(a_max)
        means.append(a_mean)
        stds.append(a_std)
        counts.append(c_val)

    if not counts:
        return None
    total_c = float(sum(counts))
    g_min = np.minimum.reduce(mins)
    g_max = np.maximum.reduce(maxs)
    g_mean = sum(c * m for c, m in zip(counts, means)) / total_c
    g_m2 = sum(c * (s ** 2 + (m - g_mean) ** 2) for c, m, s in zip(counts, means, stds))
    g_std = np.sqrt(np.maximum(g_m2 / total_c, 0.0))
    const_mask = g_min == g_max
    g_mean = np.where(const_mask, g_min, g_mean)
    g_std = np.where(const_mask, 0.0, g_std)
    return {
        "min": g_min.tolist(),
        "max": g_max.tolist(),
        "mean": g_mean.tolist(),
        "std": g_std.tolist(),
        "count": [int(round(total_c))],
    }


def compute_basic_stats(arr: np.ndarray) -> dict[str, Any]:
    a = np.asarray(arr, dtype=np.float64)
    if a.ndim == 1:
        a = a[:, None]
    vmin = a.min(axis=0)
    vmax = a.max(axis=0)
    const_mask = vmin == vmax
    mean = np.where(const_mask, vmin, a.mean(axis=0))
    std = np.where(const_mask, 0.0, a.std(axis=0))
    return {
        "min": vmin.tolist(),
        "max": vmax.tolist(),
        "mean": mean.tolist(),
        "std": std.tolist(),
        "count": [int(a.shape[0])],
    }


def aggregate_global_stats(all_eps: list[dict[str, Any]], cols: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for col in cols:
        counts = np.array([e["ep_stats"][col]["count"][0] for e in all_eps], dtype=np.float64)
        means = np.stack([np.asarray(e["ep_stats"][col]["mean"], dtype=np.float64) for e in all_eps], axis=0)
        stds = np.stack([np.asarray(e["ep_stats"][col]["std"], dtype=np.float64) for e in all_eps], axis=0)
        mins = np.stack([np.asarray(e["ep_stats"][col]["min"], dtype=np.float64) for e in all_eps], axis=0)
        maxs = np.stack([np.asarray(e["ep_stats"][col]["max"], dtype=np.float64) for e in all_eps], axis=0)
        tot_c = counts.sum()
        w = counts[:, None]
        mean = (means * w).sum(axis=0) / tot_c
        var = ((stds ** 2 + (means - mean[None, :]) ** 2) * w).sum(axis=0) / tot_c
        std = np.sqrt(np.maximum(var, 0.0))
        out[col] = {
            "min": mins.min(axis=0).tolist(),
            "max": maxs.max(axis=0).tolist(),
            "mean": mean.tolist(),
            "std": std.tolist(),
            "count": [int(tot_c)],
        }
    return out


def _clean_task_text(raw: Any) -> str:
    if raw is None or (isinstance(raw, float) and math.isnan(raw)):
        return ""
    s = str(raw).strip()
    if not s or s.lower() in {"nan", "none", "null"}:
        return ""
    return s


def _meaningful_task_text(raw: Any) -> str:
    s = _clean_task_text(raw)
    if not s or s.lower() in _NON_TASK_MARKERS:
        return ""
    return s


def _derive_fallback_task(ds_dir: Path, recipe: RecipeConfig) -> str:
    if recipe.override_task:
        return recipe.override_task
    if recipe.default_task:
        return recipe.default_task
    name = ds_dir.name
    if "." in name:
        name = name.rsplit(".", 1)[-1]
    name = re.sub(r"^task[-_]\d+[-_]*", "", name, flags=re.IGNORECASE)
    name = re.sub(r"[_-]+", " ", name)
    name = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", name)
    name = " ".join(name.strip().split()).lower()
    if len(name) >= 3 and any(ch.isalpha() for ch in name):
        return f"perform {name}"
    return "perform tabletop manipulation"


def _sanitize_ep_tasks_df(
    df: pd.DataFrame,
    fallback: str,
    *,
    override_task: str = "",
) -> tuple[pd.DataFrame, bool]:
    if "tasks" not in df.columns:
        return df, False
    changed = False
    new_col: list[list[str]] = []
    for val in df["tasks"].tolist():
        if val is None:
            items: list[Any] = []
        elif hasattr(val, "tolist"):
            raw_l = val.tolist()
            items = raw_l if isinstance(raw_l, list) else [raw_l]
        elif isinstance(val, (list, tuple)):
            items = list(val)
        else:
            items = [val]
        if override_task:
            cleaned = [override_task]
        else:
            cleaned = [mt for x in items if (mt := _meaningful_task_text(x))]
            if not cleaned:
                cleaned = [fallback]
        if len(cleaned) != len(items) or any(
            not isinstance(a, str) or a != b for a, b in zip(items, cleaned)
        ):
            changed = True
        new_col.append(cleaned)
    if not changed:
        return df, False
    out = df.copy()
    out["tasks"] = new_col
    return out, True


def is_clean_numeric_column(pa_type: pa.DataType, feat_meta: dict[str, Any] | None) -> tuple[bool, int]:
    """Return (is_numeric_1d_or_scalar, dim). Rejects structs, nested lists, strings, masks, depths."""
    if feat_meta:
        dt_str = str(feat_meta.get("dtype", "")).lower()
        if dt_str in ("video", "image", "struct", "string", "binary", "language"):
            return False, 0
    if pa.types.is_floating(pa_type) or pa.types.is_integer(pa_type) or pa.types.is_boolean(pa_type):
        return True, 1
    if pa.types.is_fixed_size_list(pa_type):
        vt = pa_type.value_type
        if pa.types.is_floating(vt) or pa.types.is_integer(vt):
            return True, pa_type.list_size
        return False, 0
    if pa.types.is_list(pa_type) or pa.types.is_large_list(pa_type):
        vt = pa_type.value_type
        if pa.types.is_floating(vt) or pa.types.is_integer(vt):
            shape = (feat_meta or {}).get("shape") or []
            dim = int(shape[0]) if isinstance(shape, list) and len(shape) == 1 and isinstance(shape[0], int) else -1
            return True, dim
        return False, 0
    return False, 0


def _filter_cameras(
    detected: list[str],
    drop_cameras: tuple[str, ...],
    recipe: RecipeConfig,
) -> list[str]:
    drop_set = set(drop_cameras) | set(recipe.drop_cameras)
    out = [c for c in detected if c not in drop_set]
    if recipe.keep_cameras:
        keep_set = set(recipe.keep_cameras)
        out = [c for c in out if c in keep_set]
    return out


def discover_v2_cameras_on_disk(
    ds_dir: Path,
    info: dict[str, Any],
    *,
    drop_cameras: tuple[str, ...] = (),
    recipe: RecipeConfig = RecipeConfig(),
) -> list[str]:
    found: set[str] = set()
    for vids_dir in (ds_dir / "videos", ds_dir / ".v30_stage/videos"):
        if not vids_dir.is_dir():
            continue
        for p in vids_dir.rglob("*.mp4"):
            for part in p.relative_to(vids_dir).parts[:-1]:
                if part.startswith("observation.images.") or part.startswith("video.") or part in info.get("features", {}):
                    if "depth" not in part.lower() and "mask" not in part.lower():
                        found.add(part)
    ordered = [k for k in info.get("features", {}) if k in found]
    for k in sorted(found):
        if k not in ordered:
            ordered.append(k)
    return _filter_cameras(ordered, drop_cameras, recipe)


def discover_v3_cameras_on_disk(
    ds_dir: Path,
    info: dict[str, Any],
    *,
    drop_cameras: tuple[str, ...] = (),
    recipe: RecipeConfig = RecipeConfig(),
) -> list[str]:
    feats = info.get("features", {})
    vids_root = ds_dir / "videos"
    detected = [
        k for k, v in feats.items()
        if isinstance(v, dict)
        and v.get("dtype") == "video"
        and (vids_root / k).is_dir()
        and any(_is_shard_mp4(p) for p in (vids_root / k).rglob("*.mp4"))
        and "depth" not in k.lower()
        and "mask" not in k.lower()
    ]
    return _filter_cameras(detected, drop_cameras, recipe)


def _arrow_numeric_col_to_f32(col_arr: pa.ChunkedArray, n_rows: int) -> np.ndarray:
    combined = col_arr.combine_chunks()
    t = combined.type
    if (pa.types.is_fixed_size_list(t) or pa.types.is_list(t) or pa.types.is_large_list(t)) and combined.null_count == 0:
        vals = combined.values
        if vals.null_count == 0 and n_rows > 0 and len(vals) % n_rows == 0:
            d = len(vals) // n_rows
            if pa.types.is_fixed_size_list(t):
                return vals.to_numpy(zero_copy_only=False).astype(np.float32, copy=False).reshape(n_rows, d)
            offs = combined.offsets.to_numpy(zero_copy_only=False)
            if np.all(np.diff(offs) == d):
                return vals.to_numpy(zero_copy_only=False).astype(np.float32, copy=False).reshape(n_rows, d)
    if (pa.types.is_floating(t) or pa.types.is_integer(t) or pa.types.is_boolean(t)) and combined.null_count == 0:
        return combined.to_numpy(zero_copy_only=False).astype(np.float32, copy=False)
    return np.asarray(col_arr.to_pylist(), dtype=np.float32)


def resolve_v2_data_path(
    ds_dir: Path,
    ep_idx: int,
    chunk_size: int,
    data_path_tmpl: str | None = None,
) -> Path | None:
    ch = ep_idx // chunk_size
    if data_path_tmpl:
        try:
            p0 = ds_dir / data_path_tmpl.format(
                episode_chunk=ch,
                chunk_index=ch,
                episode_index=ep_idx,
                file_index=ep_idx,
            )
            if p0.is_file():
                return p0
        except (KeyError, ValueError, IndexError):
            pass
    chunk_dirs = [f"chunk-{ch:03d}"] if ch == 0 else [f"chunk-{ch:03d}", "chunk-000"]
    for cdir in chunk_dirs:
        for width in (6, 8, 5, 4, 7):
            p = ds_dir / f"data/{cdir}/episode_{ep_idx:0{width}d}.parquet"
            if p.is_file():
                return p
        p_plain = ds_dir / f"data/{cdir}/episode_{ep_idx}.parquet"
        if p_plain.is_file():
            return p_plain
    return None


def resolve_v2_video_path(
    ds_dir: Path,
    cam: str,
    ep_idx: int,
    chunk_size: int,
    video_path_tmpl: str | None = None,
) -> Path | None:
    ch = ep_idx // chunk_size
    if video_path_tmpl:
        try:
            p0 = ds_dir / video_path_tmpl.format(
                episode_chunk=ch,
                chunk_index=ch,
                episode_index=ep_idx,
                file_index=ep_idx,
                video_key=cam,
            )
            if p0.is_file() and p0.stat().st_size > 0:
                return p0
        except (KeyError, ValueError, IndexError):
            pass
    chunk_dirs = [f"chunk-{ch:03d}"] if ch == 0 else [f"chunk-{ch:03d}", "chunk-000"]
    for cdir in chunk_dirs:
        for width in (6, 8, 5, 4, 7):
            for p in (
                ds_dir / f"videos/{cdir}/{cam}/episode_{ep_idx:0{width}d}.mp4",
                ds_dir / f"videos/{cam}/{cdir}/episode_{ep_idx:0{width}d}.mp4",
            ):
                if p.is_file() and p.stat().st_size > 0:
                    return p
        for p in (
            ds_dir / f"videos/{cdir}/{cam}/episode_{ep_idx}.mp4",
            ds_dir / f"videos/{cam}/{cdir}/episode_{ep_idx}.mp4",
        ):
            if p.is_file() and p.stat().st_size > 0:
                return p
    return None


def _is_list_arrow_type(t: pa.DataType) -> bool:
    return pa.types.is_list(t) or pa.types.is_large_list(t) or pa.types.is_fixed_size_list(t)


def _detect_schema_issues(first_pq: Path, feats: dict[str, Any]) -> tuple[list[str], list[str]]:
    """Return (shape1_list_cols, struct_or_non_numeric_cols) from first data parquet + info.json."""
    sch = pq.read_schema(first_pq)
    shape1_cols: list[str] = []
    struct_cols: list[str] = []

    for field in sch:
        name = field.name
        ft = feats.get(name) if isinstance(feats.get(name), dict) else None
        ft_dtype = str(ft.get("dtype", "")).lower() if ft else ""
        if (
            ft_dtype in ("struct", "string", "binary")
            or pa.types.is_struct(field.type)
            or (_is_list_arrow_type(field.type) and pa.types.is_struct(field.type.value_type))
        ):
            struct_cols.append(name)
            continue
        is_shape1_meta = bool(ft and ft_dtype not in ("video", "image") and ft.get("shape") in ([1], (1,)))
        is_fixed1 = pa.types.is_fixed_size_list(field.type) and field.type.list_size == 1
        if _is_list_arrow_type(field.type) and (is_shape1_meta or is_fixed1 or name in BOOKKEEPING_COLS):
            shape1_cols.append(name)

    return shape1_cols, struct_cols


# ----------------------------- Read-Only Inspect & Preflight ----------------------------- #


def inspect_dataset(
    ds_dir: Path,
    *,
    drop_cameras: tuple[str, ...] = (),
    recipe: RecipeConfig = RecipeConfig(),
    max_orphan_ratio: float = DEFAULT_MAX_ORPHAN_RATIO,
    drop_orphans: bool = False,
) -> dict[str, Any]:
    """Strictly read-only inspection of one LeRobot v2/v3 dataset directory (with full source clock gate)."""
    ds_dir = ds_dir.resolve()
    meta_dir, root_meta_layout = get_meta_dir(ds_dir)
    info = json.loads((meta_dir / "info.json").read_text(encoding="utf-8"))
    raw_ver = str(info.get("codebase_version", "")).strip()
    ver_num = raw_ver.lstrip("v")
    is_v3 = ver_num.startswith("3.")
    fps = float(info.get("fps") or 0.0)
    feats = info.get("features") or {}
    declared_video_cams = [
        k for k, v in feats.items()
        if isinstance(v, dict) and v.get("dtype") == "video"
    ]

    effective_max_ratio = recipe.max_orphan_ratio if recipe.max_orphan_ratio is not None else max_orphan_ratio
    effective_drop_orphans = recipe.drop_orphans if recipe.drop_orphans is not None else drop_orphans
    rename_cam_map = recipe.rename_cameras_map
    rename_col_map = recipe.rename_columns_map
    drop_ep_cfg = recipe.drop_episodes
    drop_ep_ids: set[int] = set(drop_ep_cfg.episode_indices) if drop_ep_cfg is not None else set()

    fatal_errors: list[str] = []
    if fps <= 0:
        fatal_errors.append(f"Invalid fps in info.json: {fps}")

    # Source dataset fingerprint (read-only) & version-bound drop_episodes validation
    source_F = ""
    try:
        source_F, _ = compute_source_fingerprint(
            ds_dir,
            expected_fingerprint=drop_ep_cfg.source_fingerprint if drop_ep_cfg is not None else None,
        )
    except dataset_seal.SealError as exc:
        fatal_errors.append(f"Source seal/hygiene check failed: {exc}")

    if drop_ep_cfg is not None and source_F and source_F != drop_ep_cfg.source_fingerprint:
        fatal_errors.append(
            f"recipe [drop_episodes].source_fingerprint mismatch: "
            f"recipe={drop_ep_cfg.source_fingerprint} actual={source_F}"
        )

    if is_v3:
        kept_cams = discover_v3_cameras_on_disk(ds_dir, info, drop_cameras=drop_cameras, recipe=recipe)
    else:
        kept_cams = discover_v2_cameras_on_disk(ds_dir, info, drop_cameras=drop_cameras, recipe=recipe)
    dropped_cams = [c for c in declared_video_cams if c not in kept_cams]
    if not kept_cams:
        fatal_errors.append("No kept RGB video cameras found on disk under videos/")

    if rename_cam_map:
        for src_c in rename_cam_map:
            if src_c not in kept_cams:
                fatal_errors.append(f"recipe [rename_cameras] source camera not found in kept cameras: {src_c!r}")
        out_cams = [rename_cam_map.get(c, c) for c in kept_cams]
        if len(set(out_cams)) != len(out_cams):
            fatal_errors.append(f"recipe [rename_cameras] produces duplicate output cameras: {out_cams}")

    # Pairing completeness & metadata checks
    declared_eps = int(info.get("total_episodes") or 0)
    on_disk_any = 0
    complete_eps = 0
    partial_missing_eps = 0
    orphans: list[tuple[int, str]] = []
    blank_tasks_count = 0
    tasks_index_bug = False
    long_shards_count = 0
    first_pq: Path | None = None
    cam_sample_mp4s: dict[str, list[Path]] = {c: [] for c in kept_cams}
    kept_v2_clock_records: list[dict[str, Any]] = []
    v3_ep_df_all: pd.DataFrame | None = None
    v3_kept_ep_df: pd.DataFrame | None = None

    if not is_v3:
        chunk_size = int(info.get("chunks_size") or 1000)
        data_path_tmpl = info.get("data_path") if isinstance(info.get("data_path"), str) else None
        video_path_tmpl = info.get("video_path") if isinstance(info.get("video_path"), str) else None

        tasks_jsonl = meta_dir / "tasks.jsonl"
        if tasks_jsonl.is_file():
            for ln in tasks_jsonl.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                obj = json.loads(ln)
                if not _meaningful_task_text(obj.get("task")):
                    blank_tasks_count += 1

        eps_jsonl = meta_dir / "episodes.jsonl"
        ep_indices: list[int] = []
        ep_decl_len: dict[int, int] = {}
        if eps_jsonl.is_file():
            for ln in eps_jsonl.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                e = json.loads(ln)
                ep_i = int(e["episode_index"])
                ep_indices.append(ep_i)
                if "length" in e:
                    ep_decl_len[ep_i] = int(e["length"])
                t_raw = e.get("tasks")
                vals = t_raw if isinstance(t_raw, list) else [t_raw]
                if not any(_meaningful_task_text(v) for v in vals):
                    blank_tasks_count += 1
        else:
            for pq_p in sorted((ds_dir / "data").glob("chunk-*/episode_*.parquet")):
                with suppress(ValueError):
                    ep_i = int(pq_p.stem.split("_")[-1])
                    ep_indices.append(ep_i)
                    ep_decl_len[ep_i] = int(pq.ParquetFile(pq_p).metadata.num_rows)
        ep_indices = sorted(set(ep_indices))
        declared_eps = max(declared_eps, len(ep_indices))

        if drop_ep_ids:
            missing_drop = sorted(drop_ep_ids - set(ep_indices))
            if missing_drop:
                fatal_errors.append(
                    f"recipe [drop_episodes].episode_indices not found in source episodes: {missing_drop}"
                )

        cam_all_found: dict[str, list[Path]] = {c: [] for c in kept_cams}
        for ep_idx in ep_indices:
            if ep_idx in drop_ep_ids:
                continue
            pq_p = resolve_v2_data_path(ds_dir, ep_idx, chunk_size, data_path_tmpl)
            has_pq = pq_p is not None and pq_p.stat().st_size > 0
            found_vids: dict[str, Path] = {}
            missing_cams: list[str] = []
            for cam in kept_cams:
                vp = resolve_v2_video_path(ds_dir, cam, ep_idx, chunk_size, video_path_tmpl)
                if vp is not None:
                    found_vids[cam] = vp
                else:
                    missing_cams.append(cam)
            has_any_vid = bool(found_vids)
            if not has_pq and not has_any_vid and pq_p is None:
                partial_missing_eps += 1
                continue
            on_disk_any += 1
            if not has_pq:
                reason = "empty_parquet" if pq_p is not None else "missing_parquet"
                orphans.append((ep_idx, reason))
                continue
            if first_pq is None:
                first_pq = pq_p
            if missing_cams:
                orphans.append((ep_idx, f"missing_video:{','.join(missing_cams)}"))
                continue
            complete_eps += 1
            decl_ln = ep_decl_len.get(ep_idx)
            if decl_ln is None:
                decl_ln = int(pq.ParquetFile(pq_p).metadata.num_rows)
            kept_v2_clock_records.append({
                "episode_index": ep_idx,
                "length": decl_ln,
                "src_pq": str(pq_p),
                "src_vids": {cam: str(vp) for cam, vp in found_vids.items()},
            })
            for cam, vp in found_vids.items():
                cam_all_found[cam].append(vp)

        for cam, vlist in cam_all_found.items():
            if vlist:
                idxs = sorted({0, len(vlist) // 2, len(vlist) - 1})
                cam_sample_mp4s[cam] = [vlist[i] for i in idxs]
    else:
        # v3.0 read-only inspection
        tasks_pq = meta_dir / "tasks.parquet"
        if tasks_pq.is_file():
            tdf = pd.read_parquet(tasks_pq)
            raw_t_strs = tdf["task"].tolist() if "task" in tdf.columns else list(tdf.index)
            blank_tasks_count += sum(1 for x in raw_t_strs if not _meaningful_task_text(x))
            if (
                "task" in tdf.columns
                or not isinstance(tdf.index, pd.Index)
                or tdf.index.dtype != object
                or tdf.index.name is not None
                or list(tdf.columns) != ["task_index"]
                or str(tdf["task_index"].dtype) != "int64"
            ):
                tasks_index_bug = True
        else:
            tasks_index_bug = True

        pq_files = sorted((ds_dir / "data").glob("chunk-*/*.parquet")) if (ds_dir / "data").is_dir() else []
        if pq_files:
            first_pq = pq_files[0]
        else:
            fatal_errors.append("No data parquet files found under data/")

        existing_data_pairs: set[tuple[int, int]] = set()
        for dp in pq_files:
            if dp.stat().st_size <= 0:
                continue
            with suppress(IndexError, ValueError):
                existing_data_pairs.add((int(dp.parent.name.split("-")[1]), int(dp.stem.split("-")[1])))

        existing_vid_pairs: dict[str, set[tuple[int, int]]] = {}
        for cam in kept_cams:
            cam_files = [
                p for p in sorted((ds_dir / "videos" / cam).glob("chunk-*/*.mp4"))
                if _is_shard_mp4(p) and p.stat().st_size > 0
            ]
            pairs: set[tuple[int, int]] = set()
            for vp in cam_files:
                with suppress(IndexError, ValueError):
                    pairs.add((int(vp.parent.name.split("-")[1]), int(vp.stem.split("-")[1])))
            existing_vid_pairs[cam] = pairs
            if cam_files:
                idxs = sorted({0, len(cam_files) // 2, len(cam_files) - 1})
                cam_sample_mp4s[cam] = [cam_files[i] for i in idxs]

        ep_meta_dir = meta_dir / "episodes"
        ep_meta_files = sorted(ep_meta_dir.glob("chunk-*/*.parquet")) if ep_meta_dir.is_dir() else []
        if not ep_meta_files:
            fatal_errors.append("Missing meta/episodes/chunk-*/*.parquet")
        else:
            if len(ep_meta_files) > 1:
                with ThreadPoolExecutor(max_workers=min(16, len(ep_meta_files))) as pool:
                    ep_dfs = list(pool.map(pd.read_parquet, ep_meta_files))
            else:
                ep_dfs = [pd.read_parquet(ep_meta_files[0])]
            ep_df = pd.concat(ep_dfs, ignore_index=True)
            v3_ep_df_all = ep_df
            declared_eps = max(declared_eps, len(ep_df))

            if drop_ep_ids:
                all_v3_ids = {int(x) for x in ep_df["episode_index"].tolist()} if "episode_index" in ep_df.columns else set()
                missing_drop = sorted(drop_ep_ids - all_v3_ids)
                if missing_drop:
                    fatal_errors.append(
                        f"recipe [drop_episodes].episode_indices not found in source episodes: {missing_drop}"
                    )

            if "tasks" in ep_df.columns:
                for val in ep_df["tasks"].tolist():
                    if val is None:
                        items = []
                    elif hasattr(val, "tolist"):
                        rl = val.tolist()
                        items = rl if isinstance(rl, list) else [rl]
                    elif isinstance(val, (list, tuple)):
                        items = list(val)
                    else:
                        items = [val]
                    if not any(_meaningful_task_text(x) for x in items):
                        blank_tasks_count += 1

            has_data_cols = "data/chunk_index" in ep_df.columns and "data/file_index" in ep_df.columns
            kept_row_indices: list[int] = []
            for row_i, row in enumerate(ep_df.to_dict("records")):
                ep_idx = int(row.get("episode_index", row_i))
                if ep_idx in drop_ep_ids:
                    continue
                has_data = (
                    (int(row["data/chunk_index"]), int(row["data/file_index"])) in existing_data_pairs
                    if has_data_cols
                    else bool(existing_data_pairs)
                )
                missing_cams: list[str] = []
                any_cam_present = False
                for cam in kept_cams:
                    c_col = f"videos/{cam}/chunk_index"
                    f_col = f"videos/{cam}/file_index"
                    if c_col in row and f_col in row:
                        pair = (int(row[c_col]), int(row[f_col]))
                        if pair in existing_vid_pairs[cam]:
                            any_cam_present = True
                        else:
                            missing_cams.append(cam)
                    elif existing_vid_pairs[cam]:
                        any_cam_present = True
                    else:
                        missing_cams.append(cam)

                if not has_data and not any_cam_present:
                    partial_missing_eps += 1
                    continue
                on_disk_any += 1
                if not has_data:
                    orphans.append((ep_idx, "missing_parquet"))
                elif missing_cams:
                    orphans.append((ep_idx, f"missing_video:{','.join(missing_cams)}"))
                else:
                    complete_eps += 1
                    kept_row_indices.append(row_i)

            v3_kept_ep_df = ep_df.iloc[kept_row_indices].copy() if kept_row_indices else ep_df.iloc[0:0].copy()

            for cam in kept_cams:
                c_col = f"videos/{cam}/chunk_index"
                f_col = f"videos/{cam}/file_index"
                t1_col = f"videos/{cam}/to_timestamp"
                if c_col in v3_kept_ep_df.columns and f_col in v3_kept_ep_df.columns and t1_col in v3_kept_ep_df.columns and not v3_kept_ep_df.empty:
                    grp_max = v3_kept_ep_df.groupby([c_col, f_col])[t1_col].max()
                    long_shards_count += int((grp_max > LONG_SHARD_SPLIT_THRESHOLD_S).sum())

    shape1_list_cols: list[str] = []
    struct_cols: list[str] = []
    if first_pq is not None:
        shape1_list_cols, struct_cols = _detect_schema_issues(first_pq, feats)
        sch = pq.read_schema(first_pq)
        drop_col_set = set(recipe.drop_columns)
        if rename_col_map:
            for src_col in rename_col_map:
                if src_col not in sch.names:
                    fatal_errors.append(f"recipe [rename_columns] source column not found in {first_pq.name}: {src_col!r}")
                elif src_col in drop_col_set:
                    fatal_errors.append(f"recipe [rename_columns] column {src_col!r} is also in drop_columns")
            rem_cols = [c for c in sch.names if c not in drop_col_set]
            renamed_cols = [rename_col_map.get(c, c) for c in rem_cols]
            if len(set(renamed_cols)) != len(renamed_cols):
                fatal_errors.append(f"recipe [rename_columns] produces duplicate output columns: {renamed_cols}")
        if not is_v3:
            keep_num = [
                rename_col_map.get(f.name, f.name) for f in sch
                if f.name not in BOOKKEEPING_COLS
                and f.name not in drop_col_set
                and is_clean_numeric_column(f.type, feats.get(f.name))[0]
                and (
                    rename_col_map.get(f.name, f.name).startswith("observation.state")
                    or rename_col_map.get(f.name, f.name).startswith("state.")
                    or rename_col_map.get(f.name, f.name) == "action"
                    or rename_col_map.get(f.name, f.name).startswith("action.")
                )
            ]
            if not any(c.startswith("observation.state") or c.startswith("state.") for c in keep_num):
                fatal_errors.append(f"No valid state column found in {first_pq.name}")
            if not any(c == "action" or c.startswith("action.") for c in keep_num):
                fatal_errors.append(f"No valid action column found in {first_pq.name}")
    else:
        fatal_errors.append("No readable data parquet found on disk")

    # Full two-tier source clock gate across ALL kept episodes & cameras
    clock_errors: list[str] = []
    tier1_adjustments: list[dict[str, Any]] = []
    max_frame_delta = 0
    if fps > 0 and kept_cams and complete_eps > 0:
        if not is_v3:
            clock_errors, tier1_adjustments, max_frame_delta = run_v2_source_clock_gate(
                kept_v2_clock_records, kept_cams, fps
            )
        elif v3_ep_df_all is not None and v3_kept_ep_df is not None and not v3_kept_ep_df.empty:
            clock_errors, tier1_adjustments, max_frame_delta, _ = run_v3_source_clock_gate(
                ds_dir, v3_ep_df_all, v3_kept_ep_df, kept_cams, fps
            )

    # Video codec / B-frame probe on sampled files per camera
    video_summary: dict[str, dict[str, Any]] = {}
    any_video_needs_transcode = bool(tier1_adjustments)
    for cam in kept_cams:
        samples = cam_sample_mp4s.get(cam) or []
        codecs: set[str] = set()
        pix_fmts: set[str] = set()
        bframe_files = 0
        fps_mismatch = 0
        for sp in samples:
            try:
                st = probe_video_stream(sp)
                codecs.add(str(st.get("codec_name") or "unknown"))
                pix_fmts.add(str(st.get("pix_fmt") or "unknown"))
                if int(st.get("has_b_frames", 1)) != 0:
                    bframe_files += 1
                if fps > 0 and abs(parse_fps_frac(st.get("avg_frame_rate")) - fps) >= 0.05:
                    fps_mismatch += 1
            except Exception as exc:
                codecs.add(f"probe_err:{exc}")
                bframe_files += 1
        needs_reenc = (
            bframe_files > 0
            or fps_mismatch > 0
            or any(c not in ("h264", "av1") for c in codecs)
            or any(pf != "yuv420p" for pf in pix_fmts)
            or any(a["camera"] == cam for a in tier1_adjustments)
        )
        if needs_reenc:
            any_video_needs_transcode = True
        video_summary[cam] = {
            "sampled": len(samples),
            "codecs": sorted(codecs),
            "pix_fmts": sorted(pix_fmts),
            "bframe_samples": bframe_files,
            "fps_mismatch_samples": fps_mismatch,
            "needs_transcode": needs_reenc,
        }

    orphan_count = len(orphans)
    orphan_ratio = (orphan_count / on_disk_any) if on_disk_any > 0 else 0.0
    if complete_eps == 0:
        fatal_errors.append("0 complete episodes (parquet + all kept camera MP4s) on disk")

    preflight_errors = list(fatal_errors)
    if orphan_count > 0:
        sample_str = ", ".join(f"ep={e}({r})" for e, r in orphans[:8])
        if not effective_drop_orphans:
            preflight_errors.append(
                f"Found {orphan_count}/{on_disk_any} ({orphan_ratio:.2%}) orphan episodes with missing parquet/video "
                f"(pass --drop-orphans to drop up to {effective_max_ratio:.0%}): {sample_str}"
            )
        elif orphan_ratio > effective_max_ratio:
            preflight_errors.append(
                f"Orphan ratio {orphan_count}/{on_disk_any} ({orphan_ratio:.2%}) exceeds threshold "
                f"{effective_max_ratio:.1%}: {sample_str}"
            )
    preflight_errors.extend(clock_errors)

    has_meta_issues = bool(
        blank_tasks_count > 0
        or tasks_index_bug
        or dropped_cams
        or shape1_list_cols
        or struct_cols
        or partial_missing_eps > 0
        or orphan_count > 0
        or root_meta_layout
        or recipe.drop_columns
        or recipe.override_task
        or recipe.drop_episodes is not None
        or bool(rename_cam_map)
        or bool(rename_col_map)
    )

    if not is_v3:
        recommended_mode = "normalize (v2 -> v3 full conversion)"
    elif any_video_needs_transcode or long_shards_count > 0:
        recommended_mode = "normalize (v3 video transcode/split + metadata)"
    elif has_meta_issues:
        recommended_mode = "normalize_meta (--meta-only, CPU-only, zero video touch)"
    else:
        recommended_mode = "already_compliant (no action needed)"

    return {
        "dataset_root": str(ds_dir),
        "codebase_version": raw_ver or "unknown",
        "is_v3": is_v3,
        "root_meta_layout": root_meta_layout,
        "robot_type": str(info.get("robot_type") or ds_dir.name),
        "fps": fps,
        "source_fingerprint": source_F,
        "has_download_receipt": (ds_dir / RECEIPT_FILENAME).is_file(),
        "already_adapted": (ds_dir / ADAPTED_MARKER).is_file(),
        "has_dataset_seal": (ds_dir / SEAL_FILENAME).is_file(),
        "cameras_kept": kept_cams,
        "cameras_dropped": dropped_cams,
        "declared_episodes": declared_eps,
        "on_disk_episodes": on_disk_any,
        "complete_episodes": complete_eps,
        "partial_unfetched_episodes": partial_missing_eps,
        "orphan_count": orphan_count,
        "orphan_ratio": round(orphan_ratio, 6),
        "orphan_sample": [f"ep={e}({r})" for e, r in orphans[:10]],
        "drop_episodes_configured": list(drop_ep_cfg.episode_indices) if drop_ep_cfg is not None else [],
        "blank_or_non_task_count": blank_tasks_count,
        "tasks_index_bug": tasks_index_bug,
        "shape1_list_cols": shape1_list_cols,
        "struct_or_non_numeric_cols": struct_cols,
        "long_shards_gt_900s": long_shards_count,
        "video_summary": video_summary,
        "clock_gate_ok": len(clock_errors) == 0,
        "clock_errors": clock_errors,
        "tier1_adjustments": tier1_adjustments,
        "max_frame_delta": max_frame_delta,
        "recommended_mode": recommended_mode,
        "fatal_errors": fatal_errors,
        "preflight_ok": len(preflight_errors) == 0,
        "preflight_errors": preflight_errors,
    }


def format_inspect_report(rep: dict[str, Any]) -> str:
    lines = [
        f"=== LeRobot Inspect: {rep['dataset_root']} ===",
        f"  Version / Robot : {rep['codebase_version']} | robot_type={rep['robot_type']} | fps={rep['fps']}"
        + (" [root-level info.json]" if rep["root_meta_layout"] else ""),
        f"  Source F        : {rep.get('source_fingerprint') or 'unavailable'}",
        f"  Cameras (kept)  : {rep['cameras_kept']}"
        + (f" | dropped={rep['cameras_dropped']}" if rep["cameras_dropped"] else ""),
        f"  Pairing         : complete={rep['complete_episodes']}/{rep['on_disk_episodes']} on-disk "
        f"(declared={rep['declared_episodes']}, partial_unfetched={rep['partial_unfetched_episodes']}, "
        f"orphans={rep['orphan_count']} [{rep['orphan_ratio']:.2%}])",
    ]
    if rep["orphan_sample"]:
        lines.append(f"  Orphan Sample   : {', '.join(rep['orphan_sample'])}")
    if rep.get("drop_episodes_configured"):
        lines.append(f"  Drop Episodes   : {rep['drop_episodes_configured']}")
    lines.append(
        f"  Metadata Issues : blank/invalid_tasks={rep['blank_or_non_task_count']} | "
        f"tasks_index_bug={rep['tasks_index_bug']} | "
        f"shape1_list_cols={rep['shape1_list_cols']} | "
        f"struct_cols={rep['struct_or_non_numeric_cols']}"
    )
    vid_parts = []
    for cam, vs in rep["video_summary"].items():
        vid_parts.append(
            f"{cam}[codecs={','.join(vs['codecs'])}, pix={','.join(vs['pix_fmts'])}, "
            f"bframes={vs['bframe_samples']}/{vs['sampled']}, transcode={vs['needs_transcode']}]"
        )
    lines.append(f"  Videos / B-frame: {'; '.join(vid_parts) if vid_parts else 'none'} | long_shards(>900s)={rep['long_shards_gt_900s']}")
    lines.append(
        f"  Source Clock    : {'PASS' if rep.get('clock_gate_ok', True) else 'FAIL'} | "
        f"tier1_adjustments={len(rep.get('tier1_adjustments') or [])} | max_frame_delta={rep.get('max_frame_delta', 0)}"
    )
    lines.append(
        f"  Receipt/Adapted : download_receipt={rep['has_download_receipt']} | adapted_marker={rep['already_adapted']} | seal={rep.get('has_dataset_seal', False)}"
    )
    lines.append(f"  Recommended Mode: {rep['recommended_mode']}")
    lines.append(f"  Preflight Gate  : {'PASS' if rep['preflight_ok'] else 'BLOCKED'}")
    for err in rep["preflight_errors"]:
        lines.append(f"    [BLOCK] {err}")
    return "\n".join(lines)


# ----------------------------- v2.x -> v3.0 Converter ----------------------------- #


def adapt_v2_to_v3(
    src_dir: Path,
    dst_dir: Path,
    *,
    in_place: bool,
    opts: NormalizeOptions,
    nvenc: NvencPool,
    tier1_adjustments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if in_place:
        normalize_root_meta_inplace(src_dir)
    meta_dir, _ = get_meta_dir(src_dir)
    info = json.loads((meta_dir / "info.json").read_text(encoding="utf-8"))
    fps = float(info["fps"])
    chunk_size = int(info.get("chunks_size") or 1000)
    data_path_tmpl = info.get("data_path") if isinstance(info.get("data_path"), str) else None
    video_path_tmpl = info.get("video_path") if isinstance(info.get("video_path"), str) else None
    keep_cams = discover_v2_cameras_on_disk(src_dir, info, drop_cameras=opts.drop_cameras, recipe=opts.recipe)
    assert keep_cams, f"No RGB video cameras found on disk in {src_dir}/videos"

    effective_max_ratio = opts.recipe.max_orphan_ratio if opts.recipe.max_orphan_ratio is not None else opts.max_orphan_ratio
    effective_drop_orphans = opts.recipe.drop_orphans if opts.recipe.drop_orphans is not None else opts.drop_orphans
    rename_cam_map = opts.recipe.rename_cameras_map
    rename_col_map = opts.recipe.rename_columns_map
    out_cam_for = lambda c: rename_cam_map.get(c, c)
    out_cams = [out_cam_for(c) for c in keep_cams]
    drop_ep_cfg = opts.recipe.drop_episodes
    drop_ep_ids: set[int] = set(drop_ep_cfg.episode_indices) if drop_ep_cfg is not None else set()

    tasks_by_idx: dict[int, str] = {}
    tasks_jsonl = meta_dir / "tasks.jsonl"
    if tasks_jsonl.is_file():
        for ln in tasks_jsonl.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            obj = json.loads(ln)
            t_val = _clean_task_text(obj.get("task"))
            if t_val:
                tasks_by_idx[int(obj["task_index"])] = t_val
    fallback_task = _derive_fallback_task(src_dir, opts.recipe)
    default_task = (
        opts.recipe.override_task
        or _meaningful_task_text(tasks_by_idx.get(0))
        or next((mt for t in tasks_by_idx.values() if (mt := _meaningful_task_text(t))), "")
        or fallback_task
    )

    eps_jsonl = meta_dir / "episodes.jsonl"
    raw_eps: list[dict[str, Any]] = []
    if eps_jsonl.is_file():
        for ln in eps_jsonl.read_text(encoding="utf-8").splitlines():
            if not ln.strip():
                continue
            e = json.loads(ln)
            ep_idx = int(e["episode_index"])
            if opts.recipe.override_task:
                t_str = opts.recipe.override_task
            else:
                t_raw = e.get("tasks")
                t_str = ""
                if isinstance(t_raw, list):
                    for cand in t_raw:
                        mt = _meaningful_task_text(cand)
                        if mt:
                            t_str = mt
                            break
                else:
                    t_str = _meaningful_task_text(t_raw)
                if not t_str:
                    t_str = default_task
            raw_eps.append({"old_episode_index": ep_idx, "length": int(e["length"]), "task_str": t_str})
    else:
        for pq_p in sorted((src_dir / "data").glob("chunk-*/episode_*.parquet")):
            ep_idx = int(pq_p.stem.split("_")[-1])
            pf = pq.ParquetFile(pq_p)
            raw_eps.append({"old_episode_index": ep_idx, "length": pf.metadata.num_rows, "task_str": default_task})

    raw_eps.sort(key=lambda x: x["old_episode_index"])
    source_total_episodes = len(raw_eps)
    explicitly_dropped: list[dict[str, Any]] = []
    if drop_ep_ids:
        avail_ids = {int(x["old_episode_index"]) for x in raw_eps}
        missing_drop = sorted(drop_ep_ids - avail_ids)
        if missing_drop:
            raise RuntimeError(f"recipe [drop_episodes].episode_indices not found in {src_dir}: {missing_drop}")
        assert drop_ep_cfg is not None
        explicitly_dropped = [
            {"old_episode_index": ep_id, "reason": f"recipe.drop_episodes: {drop_ep_cfg.reason}"}
            for ep_id in sorted(drop_ep_ids)
        ]
        raw_eps = [x for x in raw_eps if int(x["old_episode_index"]) not in drop_ep_ids]
        assert raw_eps, f"recipe [drop_episodes] dropped all episodes in {src_dir}"

    stage_dir = dst_dir / ".v30_stage"
    work_tmp = (
        (opts.work_tmp / f"{src_dir.name}_{os.getpid()}")
        if opts.work_tmp is not None
        else Path(tempfile.mkdtemp(prefix=f"lerobot_norm_{src_dir.name}_"))
    )
    ckpt_dir = stage_dir / "ckpt"

    existing_ckpts: dict[int, dict[str, Any]] = {}
    if ckpt_dir.is_dir():
        for cp in sorted(ckpt_dir.glob("shard_*.json")):
            try:
                si_k = int(cp.stem.split("_")[1])
                ck_obj = json.loads(cp.read_text(encoding="utf-8"))
                dp_ck = stage_dir / f"data/chunk-{si_k // 1000:03d}/file-{si_k % 1000:03d}.parquet"
                vids_ok = all(
                    (stage_dir / f"videos/{out_cam_for(cam)}/chunk-{si_k // 1000:03d}/file-{si_k % 1000:03d}.mp4").is_file()
                    and (stage_dir / f"videos/{out_cam_for(cam)}/chunk-{si_k // 1000:03d}/file-{si_k % 1000:03d}.mp4").stat().st_size > 0
                    for cam in keep_cams
                )
                if dp_ck.is_file() and dp_ck.stat().st_size > 0 and vids_ok and ck_obj.get("episodes"):
                    existing_ckpts[si_k] = ck_obj
                else:
                    with suppress(OSError):
                        cp.unlink()
            except Exception:
                with suppress(OSError):
                    cp.unlink()

    def _check_v2_ep_complete(item: dict[str, Any], pq_path: Path | None) -> tuple[bool, str]:
        if pq_path is None:
            return False, "missing_parquet"
        if pq_path.stat().st_size <= 0:
            return False, "empty_parquet"
        src_vids: dict[str, str] = {}
        ep_idx = item["old_episode_index"]
        for cam in keep_cams:
            vp = resolve_v2_video_path(src_dir, cam, ep_idx, chunk_size, video_path_tmpl)
            if vp is None:
                return False, f"missing_video:{cam}"
            src_vids[cam] = str(vp)
        item["src_pq"] = str(pq_path)
        item["src_vids"] = src_vids
        return True, ""

    max_sh_frames = max(1, int(MAX_SHARD_DURATION_S * fps))

    def _bucket_shards(eps_list: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
        out_shards: list[list[dict[str, Any]]] = []
        cur_sh: list[dict[str, Any]] = []
        cur_fr = 0
        for it in eps_list:
            elen = int(it["length"])
            if cur_sh and (len(cur_sh) >= opts.shard_episodes or (cur_fr + elen) > max_sh_frames):
                out_shards.append(cur_sh)
                cur_sh = []
                cur_fr = 0
            cur_sh.append(it)
            cur_fr += elen
        if cur_sh:
            out_shards.append(cur_sh)
        return out_shards

    unique_tasks: list[str] = []
    task_to_idx: dict[str, int] = {}
    task_lock = threading.Lock()
    dropped_orphans: list[tuple[int, str]] = []

    if not existing_ckpts:
        pq_present: list[tuple[dict[str, Any], Path | None]] = []
        for item in raw_eps:
            pq_path = resolve_v2_data_path(src_dir, item["old_episode_index"], chunk_size, data_path_tmpl)
            if pq_path is not None:
                pq_present.append((item, pq_path))
            else:
                any_v = any(
                    resolve_v2_video_path(src_dir, cam, item["old_episode_index"], chunk_size, video_path_tmpl) is not None
                    for cam in keep_cams
                )
                if any_v:
                    pq_present.append((item, None))
        if len(pq_present) < len(raw_eps):
            print(f"  [v2 partial subset] kept {len(pq_present)}/{len(raw_eps)} on-disk episodes", flush=True)
        assert pq_present, f"No on-disk episodes found in {src_dir}"

        present_eps: list[dict[str, Any]] = []
        for item, pq_path in pq_present:
            ok, reason = _check_v2_ep_complete(item, pq_path)
            if ok:
                present_eps.append(item)
            else:
                dropped_orphans.append((item["old_episode_index"], reason))

        if dropped_orphans:
            drop_ratio = len(dropped_orphans) / len(pq_present)
            sample = ", ".join(f"ep={e}({r})" for e, r in dropped_orphans[:10])
            if not effective_drop_orphans:
                raise RuntimeError(
                    f"Refusing to drop {len(dropped_orphans)}/{len(pq_present)} ({drop_ratio:.1%}) orphan v2 episodes "
                    f"without --drop-orphans in {src_dir}: {sample}"
                )
            if drop_ratio > effective_max_ratio:
                raise RuntimeError(
                    f"Refusing to drop {len(dropped_orphans)}/{len(pq_present)} ({drop_ratio:.1%} > "
                    f"{effective_max_ratio:.0%}) v2 episodes in {src_dir}: {sample}"
                )
            print(
                f"  [v2 orphan filter] dropped {len(dropped_orphans)}/{len(pq_present)} ({drop_ratio:.2%}) "
                f"orphan episodes: {sample}",
                flush=True,
            )

        raw_eps = present_eps
        assert raw_eps, f"No complete on-disk episodes found in {src_dir}"

        g_idx = 0
        for new_i, item in enumerate(raw_eps):
            t_str = item["task_str"]
            if t_str not in task_to_idx:
                task_to_idx[t_str] = len(unique_tasks)
                unique_tasks.append(t_str)
            item["new_episode_index"] = new_i
            item["dataset_from_index"] = g_idx
            g_idx += item["length"]

        shards = _bucket_shards(raw_eps)
        first_pq: Path | None = Path(raw_eps[0]["src_pq"])
    else:
        g_idx = 0
        for new_i, item in enumerate(raw_eps):
            t_str = item["task_str"]
            if t_str not in task_to_idx:
                task_to_idx[t_str] = len(unique_tasks)
                unique_tasks.append(t_str)
            item["new_episode_index"] = new_i
            item["dataset_from_index"] = g_idx
            g_idx += item["length"]

        shards = _bucket_shards(raw_eps)
        for si_k, ck_obj in existing_ckpts.items():
            if si_k >= len(shards):
                raise RuntimeError(f"Resume checkpoint shard_{si_k:04d}.json out of range in {dst_dir}")
            expected_ids = {int(it["new_episode_index"]) for it in shards[si_k]}
            ck_ids = {int(e["episode_index"]) for e in ck_obj["episodes"]}
            if not ck_ids.issubset(expected_ids):
                raise RuntimeError(f"Resume checkpoint shard_{si_k:04d}.json layout mismatch in {dst_dir}")
            for rec in ck_obj["episodes"]:
                for t_cand in rec.get("tasks") or []:
                    t_c = _clean_task_text(t_cand)
                    if t_c and t_c not in task_to_idx:
                        task_to_idx[t_c] = len(unique_tasks)
                        unique_tasks.append(t_c)

        for si in range(len(shards)):
            if si in existing_ckpts:
                continue
            valid_sh_eps: list[dict[str, Any]] = []
            for item in shards[si]:
                pq_path = resolve_v2_data_path(src_dir, item["old_episode_index"], chunk_size, data_path_tmpl)
                ok, reason = _check_v2_ep_complete(item, pq_path)
                if ok:
                    valid_sh_eps.append(item)
                else:
                    dropped_orphans.append((item["old_episode_index"], reason))
            shards[si] = valid_sh_eps

        if dropped_orphans:
            drop_ratio = len(dropped_orphans) / max(1, len(raw_eps))
            sample = ", ".join(f"ep={e}({r})" for e, r in dropped_orphans[:10])
            if not effective_drop_orphans or drop_ratio > effective_max_ratio:
                raise RuntimeError(
                    f"Refusing to drop {len(dropped_orphans)}/{len(raw_eps)} ({drop_ratio:.1%}) "
                    f"v2 episodes during resume in {src_dir}: {sample}"
                )
        rem_shards = sum(1 for si in range(len(shards)) if si not in existing_ckpts and shards[si])
        print(
            f"  [v2 resume] reusing {len(existing_ckpts)}/{len(shards)} completed shards, processing {rem_shards} remaining",
            flush=True,
        )
        first_pq = next(
            (Path(it["src_pq"]) for si, sh in enumerate(shards) if si not in existing_ckpts for it in sh if "src_pq" in it),
            None,
        )

    adjusted_episodes: list[dict[str, Any]] = list(tier1_adjustments or [])
    if not existing_ckpts and tier1_adjustments is None:
        clock_recs = [
            {
                "episode_index": int(it["old_episode_index"]),
                "length": int(it["length"]),
                "src_pq": it["src_pq"],
                "src_vids": it["src_vids"],
            }
            for it in raw_eps
        ]
        c_errs, adjusted_episodes, _ = run_v2_source_clock_gate(clock_recs, keep_cams, fps, workers=opts.workers)
        if c_errs:
            raise RuntimeError("Source clock gate blocked v2->v3 conversion:\n  - " + "\n  - ".join(c_errs))

    for adj in adjusted_episodes:
        print(
            f"  [WARN][Tier-1 clock adjust] ep={adj['episode_index']} cam={adj['camera']} "
            f"N={adj['N']} M={adj['M']} delta={adj['delta']:+d} op={adj['operation']}",
            flush=True,
        )

    sch: pa.Schema | None = None
    keep_numeric_cols: list[str] = []
    drop_col_set = set(opts.recipe.drop_columns)
    if first_pq is not None:
        sch = pq.read_schema(first_pq)
        for field in sch:
            name = field.name
            out_name = rename_col_map.get(name, name)
            if name in BOOKKEEPING_COLS or name in drop_col_set or name in (
                "next.done", "next.reward", "next.success", "is_first", "is_last", "is_terminal"
            ):
                continue
            if any(bad in name.lower() for bad in ("depth", "mask", "ee_pose", "object_pose", "image", "video", "language", "prompt")):
                if not (
                    out_name.startswith("observation.state")
                    or out_name.startswith("state.")
                    or out_name == "action"
                    or out_name.startswith("action.")
                ):
                    continue
            ok, _ = is_clean_numeric_column(field.type, info.get("features", {}).get(name))
            if ok and (
                out_name.startswith("observation.state")
                or out_name.startswith("state.")
                or out_name == "action"
                or out_name.startswith("action.")
            ):
                keep_numeric_cols.append(name)
        out_keep_names = [rename_col_map.get(c, c) for c in keep_numeric_cols]
        assert any(c.startswith("observation.state") or c.startswith("state.") for c in out_keep_names), (
            f"No state col in {first_pq}: {sch.names}"
        )
        assert any(c == "action" or c.startswith("action.") for c in out_keep_names), (
            f"No action col in {first_pq}: {sch.names}"
        )
    else:
        keep_numeric_cols = list(next(iter(existing_ckpts.values()))["actual_dims"].keys())

    dst_dir.mkdir(parents=True, exist_ok=True)
    stage_dir.mkdir(parents=True, exist_ok=True)
    work_tmp.mkdir(parents=True, exist_ok=True)
    cam_dims: dict[str, tuple[int, int]] = {}

    def _run_shard(si: int, sh_eps: list[dict[str, Any]]) -> dict[str, Any]:
        if si in existing_ckpts:
            return existing_ckpts[si]
        ckpt = stage_dir / f"ckpt/shard_{si:04d}.json"
        if ckpt.is_file():
            return json.loads(ckpt.read_text(encoding="utf-8"))

        assert sch is not None
        col_bufs: dict[str, list[np.ndarray]] = {c: [] for c in keep_numeric_cols + list(BOOKKEEPING_COLS)}
        ep_lengths: list[int] = []
        old_pqs: list[Path] = []
        old_vids: dict[str, list[Path]] = {c: [] for c in keep_cams}
        ep_recs: list[dict[str, Any]] = []

        for item in sh_eps:
            old_ep = item["old_episode_index"]
            new_ep = item["new_episode_index"]
            g_start = item["dataset_from_index"]
            src_pq = Path(item["src_pq"])
            tbl = pq.read_table(src_pq, columns=keep_numeric_cols + (["task_index"] if "task_index" in sch.names else []))
            n = tbl.num_rows
            ep_lengths.append(n)
            old_pqs.append(src_pq)
            src_vids_map = item.get("src_vids") or {}
            for cam in keep_cams:
                if cam in src_vids_map:
                    old_vids[cam].append(Path(src_vids_map[cam]))
                else:
                    vp = resolve_v2_video_path(src_dir, cam, old_ep, chunk_size, video_path_tmpl)
                    if vp is None:
                        raise FileNotFoundError(f"Missing video for cam={cam} ep={old_ep}")
                    old_vids[cam].append(vp)

            if opts.recipe.override_task:
                t_str = opts.recipe.override_task
            else:
                t_str = _meaningful_task_text(item["task_str"]) or default_task
                if "task_index" in tbl.column_names and tasks_by_idx:
                    raw_ti = tbl["task_index"].to_pylist()[0]
                    if isinstance(raw_ti, list):
                        raw_ti = raw_ti[0]
                    mapped = _meaningful_task_text(tasks_by_idx.get(int(raw_ti)))
                    if mapped:
                        t_str = mapped
                if not t_str.strip():
                    t_str = fallback_task
            with task_lock:
                if t_str not in task_to_idx:
                    task_to_idx[t_str] = len(unique_tasks)
                    unique_tasks.append(t_str)
                t_idx = task_to_idx[t_str]

            ep_stats: dict[str, Any] = {}
            for col in keep_numeric_cols:
                arr = _arrow_numeric_col_to_f32(tbl[col], n)
                assert np.isfinite(arr).all(), f"Non-finite values in {src_pq}:{col}"
                col_bufs[col].append(arr)
                ep_stats[col] = compute_basic_stats(arr)

            col_bufs["timestamp"].append((np.arange(n, dtype=np.float32) / float(fps)).astype(np.float32))
            col_bufs["frame_index"].append(np.arange(n, dtype=np.int64))
            col_bufs["episode_index"].append(np.full(n, new_ep, dtype=np.int64))
            col_bufs["index"].append(np.arange(g_start, g_start + n, dtype=np.int64))
            col_bufs["task_index"].append(np.full(n, t_idx, dtype=np.int64))

            ep_recs.append({
                "episode_index": new_ep,
                "old_episode_index": old_ep,
                "tasks": [t_str],
                "length": n,
                "data/chunk_index": si // 1000,
                "data/file_index": si % 1000,
                "dataset_from_index": g_start,
                "dataset_to_index": g_start + n,
                "meta/episodes/chunk_index": 0,
                "meta/episodes/file_index": 0,
                "ep_stats": ep_stats,
            })

        pa_arrays: dict[str, pa.Array] = {}
        actual_dims: dict[str, int] = {}
        mats_by_col: dict[str, np.ndarray] = {}
        for col in keep_numeric_cols:
            out_col = rename_col_map.get(col, col)
            mat = np.concatenate(col_bufs[col], axis=0).astype(np.float32, copy=False)
            mats_by_col[out_col] = mat
            if mat.ndim == 2 and mat.shape[1] > 1:
                d = mat.shape[1]
                actual_dims[out_col] = d
                pa_arrays[out_col] = pa.FixedSizeListArray.from_arrays(pa.array(mat.reshape(-1), type=pa.float32()), d)
            else:
                actual_dims[out_col] = 1
                pa_arrays[out_col] = pa.array(mat.reshape(-1), type=pa.float32())

        if "observation.state" not in pa_arrays and "state.joints" in mats_by_col:
            parts = [mats_by_col["state.joints"]]
            if "state.gripper" in mats_by_col:
                g = mats_by_col["state.gripper"]
                parts.append(g[:, [0, 2]] if g.ndim == 2 and g.shape[1] == 4 else (g[:, None] if g.ndim == 1 else g))
            st_mat = np.concatenate(parts, axis=1).astype(np.float32, copy=False)
            actual_dims["observation.state"] = st_mat.shape[1]
            pa_arrays["observation.state"] = pa.FixedSizeListArray.from_arrays(pa.array(st_mat.reshape(-1), type=pa.float32()), st_mat.shape[1])
            off = 0
            for rec, elen in zip(ep_recs, ep_lengths):
                rec["ep_stats"]["observation.state"] = compute_basic_stats(st_mat[off : off + elen])
                off += elen
        if "action" not in pa_arrays and "action.joints" in mats_by_col:
            parts = [mats_by_col["action.joints"]]
            if "action.gripper" in mats_by_col:
                g = mats_by_col["action.gripper"]
                parts.append(g[:, [0, 2]] if g.ndim == 2 and g.shape[1] == 4 else (g[:, None] if g.ndim == 1 else g))
            ac_mat = np.concatenate(parts, axis=1).astype(np.float32, copy=False)
            actual_dims["action"] = ac_mat.shape[1]
            pa_arrays["action"] = pa.FixedSizeListArray.from_arrays(pa.array(ac_mat.reshape(-1), type=pa.float32()), ac_mat.shape[1])
            off = 0
            for rec, elen in zip(ep_recs, ep_lengths):
                rec["ep_stats"]["action"] = compute_basic_stats(ac_mat[off : off + elen])
                off += elen

        pa_arrays["timestamp"] = pa.array(np.concatenate(col_bufs["timestamp"]), type=pa.float32())
        for bk in ("frame_index", "episode_index", "index", "task_index"):
            pa_arrays[bk] = pa.array(np.concatenate(col_bufs[bk]), type=pa.int64())

        out_pq = stage_dir / f"data/chunk-{si // 1000:03d}/file-{si % 1000:03d}.parquet"
        atomic_write_parquet(out_pq, pa.table(pa_arrays))

        shard_cam_dims: dict[str, list[int]] = {}
        shard_mp4_sha256: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=min(4, len(keep_cams))) as cam_pool:
            cam_futs = {
                cam_pool.submit(
                    concat_or_encode_shard_video,
                    old_vids[cam],
                    ep_lengths,
                    stage_dir / f"videos/{out_cam_for(cam)}/chunk-{si // 1000:03d}/file-{si % 1000:03d}.mp4",
                    work_tmp,
                    fps,
                    opts.ffmpeg_threads,
                    nvenc,
                ): cam
                for cam in keep_cams
            }
            for cfut in as_completed(cam_futs):
                cam = cam_futs[cfut]
                oc = out_cam_for(cam)
                intervals, w, h, mp4_sha = cfut.result()
                shard_cam_dims[oc] = [w, h]
                shard_mp4_sha256[f"videos/{oc}/chunk-{si // 1000:03d}/file-{si % 1000:03d}.mp4"] = mp4_sha
                for rec, (t0, t1) in zip(ep_recs, intervals):
                    rec[f"videos/{oc}/chunk_index"] = si // 1000
                    rec[f"videos/{oc}/file_index"] = si % 1000
                    rec[f"videos/{oc}/from_timestamp"] = float(t0)
                    rec[f"videos/{oc}/to_timestamp"] = float(t1)

        res_data = {
            "shard_idx": si,
            "episodes": ep_recs,
            "total_frames": sum(ep_lengths),
            "actual_dims": actual_dims,
            "cam_dims": shard_cam_dims,
            "mp4_sha256": shard_mp4_sha256,
        }
        atomic_write_json(ckpt, res_data)

        if in_place:
            for p in old_pqs:
                with suppress(OSError):
                    p.unlink()
            for cam in keep_cams:
                for p in old_vids[cam]:
                    with suppress(OSError):
                        p.unlink()
        return res_data

    shard_results: dict[int, dict[str, Any]] = {}
    active_shards = [(si, sh) for si, sh in enumerate(shards) if si in existing_ckpts or sh]
    with ThreadPoolExecutor(max_workers=opts.workers) as pool:
        futs = {pool.submit(_run_shard, si, sh): si for si, sh in active_shards}
        for fut in as_completed(futs):
            si = futs[fut]
            shard_results[si] = fut.result()

    all_eps: list[dict[str, Any]] = []
    for si in sorted(shard_results):
        all_eps.extend(shard_results[si]["episodes"])
    all_eps.sort(key=lambda x: x["episode_index"])
    assert all_eps, f"No episodes produced in {dst_dir}"
    first_res = shard_results[min(shard_results)]
    actual_dims = first_res["actual_dims"]
    for cam, (w, h) in first_res["cam_dims"].items():
        cam_dims[cam] = (w, h)

    need_pq_reindex_shards: set[int] = set()
    g_cur = 0
    for new_ep_i, e in enumerate(all_eps):
        ln = int(e["length"])
        if (
            int(e["episode_index"]) != new_ep_i
            or int(e["dataset_from_index"]) != g_cur
            or int(e["dataset_to_index"]) != g_cur + ln
        ):
            si = int(e["data/chunk_index"]) * 1000 + int(e["data/file_index"])
            need_pq_reindex_shards.add(si)
        e["episode_index"] = new_ep_i
        e["dataset_from_index"] = g_cur
        g_cur += ln
        e["dataset_to_index"] = g_cur
    total_frames = g_cur

    if need_pq_reindex_shards:
        def _reindex_staged_shard(si: int) -> None:
            sh_res = shard_results[si]
            sh_ep_recs = sh_res["episodes"]
            pq_p = stage_dir / f"data/chunk-{si // 1000:03d}/file-{si % 1000:03d}.parquet"
            tbl = pq.read_table(pq_p)
            old_ep_col = tbl["episode_index"].to_numpy(zero_copy_only=False)
            off = 0
            for rec in sh_ep_recs:
                ln = int(rec["length"])
                seg = old_ep_col[off : off + ln]
                assert len(seg) == ln and np.all(seg == seg[0]), (
                    f"Episode boundary mismatch while reindexing {pq_p} at off={off}"
                )
                off += ln
            assert off == tbl.num_rows, f"Staged parquet row mismatch in {pq_p}: rows={tbl.num_rows} expected={off}"
            ep_ids = np.concatenate([
                np.full(int(rec["length"]), int(rec["episode_index"]), dtype=np.int64)
                for rec in sh_ep_recs
            ])
            g_idxs = np.concatenate([
                np.arange(int(rec["dataset_from_index"]), int(rec["dataset_to_index"]), dtype=np.int64)
                for rec in sh_ep_recs
            ])
            cols = []
            fields = []
            for name in tbl.column_names:
                if name == "episode_index":
                    cols.append(pa.array(ep_ids, type=pa.int64()))
                    fields.append(pa.field(name, pa.int64()))
                elif name == "index":
                    cols.append(pa.array(g_idxs, type=pa.int64()))
                    fields.append(pa.field(name, pa.int64()))
                else:
                    cols.append(tbl[name])
                    fields.append(tbl.schema.field(name))
            atomic_write_parquet(pq_p, pa.Table.from_arrays(cols, schema=pa.schema(fields)))
            atomic_write_json(stage_dir / f"ckpt/shard_{si:04d}.json", sh_res)

        with ThreadPoolExecutor(max_workers=opts.workers) as rpool:
            list(rpool.map(_reindex_staged_shard, sorted(need_pq_reindex_shards)))

    ep_rows = [{k: v for k, v in e.items() if k not in ("ep_stats", "old_episode_index")} for e in all_eps]
    ep_df = pd.DataFrame(ep_rows)
    assert unique_tasks and all(isinstance(t, str) and t.strip() for t in unique_tasks), (
        f"Empty task instruction in unique_tasks: {unique_tasks}"
    )
    tasks_df = pd.DataFrame(
        {"task_index": np.arange(len(unique_tasks), dtype=np.int64)},
        index=pd.Index(unique_tasks),
    )
    all_out_numeric = list(actual_dims.keys())
    staged_data_pqs = sorted((stage_dir / "data").glob("chunk-*/*.parquet"))
    global_stats = compute_fp64_stats_from_parquets(staged_data_pqs)

    old_feats = info.get("features", {})
    rev_rename_col = {v: k for k, v in rename_col_map.items()}
    new_features: dict[str, Any] = {}
    for col in all_out_numeric:
        d = int(actual_dims[col])
        src_col = rev_rename_col.get(col, col)
        ft = dict(old_feats.get(src_col) or old_feats.get(col) or {})
        ft["dtype"] = "float32"
        ft["shape"] = [d]
        if not ft.get("names"):
            ft["names"] = [f"dim_{i}" for i in range(d)]
        new_features[col] = ft
    for oc in out_cams:
        w, h = cam_dims[oc]
        new_features[oc] = {
            "dtype": "video",
            "shape": [h, w, 3],
            "names": ["height", "width", "channels"],
            "info": {
                "video.height": h,
                "video.width": w,
                "video.codec": "h264",
                "video.pix_fmt": "yuv420p",
                "video.is_depth_map": False,
                "video.fps": fps,
                "video.channels": 3,
                "has_audio": False,
            },
        }
    new_features["timestamp"] = {"dtype": "float32", "shape": [1], "names": None}
    for bk in ("frame_index", "episode_index", "index", "task_index"):
        new_features[bk] = {"dtype": "int64", "shape": [1], "names": None}

    new_info = {
        "codebase_version": "v3.0",
        "robot_type": opts.recipe.robot_type or info.get("robot_type") or src_dir.name,
        "total_episodes": len(all_eps),
        "total_frames": total_frames,
        "total_tasks": len(unique_tasks),
        "chunks_size": 1000,
        "data_files_size_in_mb": 100,
        "video_files_size_in_mb": 200,
        "fps": fps,
        "splits": {"train": f"0:{len(all_eps)}"},
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
        "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
        "features": new_features,
    }

    atomic_write_parquet(stage_dir / "meta/episodes/chunk-000/file-000.parquet", ep_df)
    atomic_write_parquet(stage_dir / "meta/tasks.parquet", tasks_df)
    atomic_write_json(stage_dir / "meta/stats.json", global_stats)
    atomic_write_json(stage_dir / "meta/info.json", new_info)

    for sub in ("data", "videos", "meta"):
        dst_sub = dst_dir / sub
        bak_sub = dst_dir / f".{sub}.v2_old"
        new_sub = stage_dir / sub
        if dst_sub.exists():
            os.replace(dst_sub, bak_sub)
        os.replace(new_sub, dst_sub)
        if bak_sub.exists():
            shutil.rmtree(bak_sub, ignore_errors=True)

    shutil.rmtree(stage_dir, ignore_errors=True)
    shutil.rmtree(work_tmp, ignore_errors=True)
    if not in_place:
        copy_download_receipt(src_dir, dst_dir)

    written_mp4_sha256: dict[str, str] = {}
    for si in sorted(shard_results):
        written_mp4_sha256.update(shard_results[si].get("mp4_sha256") or {})

    all_dropped_manifest = list(explicitly_dropped) + [
        {"old_episode_index": int(ep_id), "reason": f"orphan:{reason}"}
        for ep_id, reason in dropped_orphans
    ]
    all_dropped_manifest.sort(key=lambda x: int(x["old_episode_index"]))
    episode_mapping: dict[str, Any] = {
        "source_total_episodes": source_total_episodes,
        "kept_count": len(all_eps),
        "dropped_count": len(all_dropped_manifest),
        "dropped": all_dropped_manifest,
    }
    if all_dropped_manifest:
        episode_mapping["kept"] = [
            {"old_episode_index": int(e.get("old_episode_index", e["episode_index"])), "new_episode_index": int(e["episode_index"])}
            for e in all_eps
        ]
        print(
            f"  [episode mapping] source={source_total_episodes} kept={len(all_eps)} dropped={len(all_dropped_manifest)} "
            f"(dropped_ids={[d['old_episode_index'] for d in all_dropped_manifest[:20]]})",
            flush=True,
        )

    max_delta = max((abs(int(a["delta"])) for a in adjusted_episodes), default=0)
    return {
        "adapted_at": dt.datetime.now().astimezone().isoformat(),
        "mode": "in_place" if in_place else "output",
        "meta_only": False,
        "source_version": str(info.get("codebase_version")),
        "codebase_version": "v3.0",
        "robot_type": new_info["robot_type"],
        "fps": fps,
        "total_episodes": len(all_eps),
        "total_frames": total_frames,
        "total_tasks": len(unique_tasks),
        "cameras": out_cams,
        "numeric_cols": all_out_numeric,
        "dropped_orphans": len(dropped_orphans),
        "dropped_episodes": len(explicitly_dropped),
        "episode_mapping": episode_mapping,
        "adjusted_episodes": adjusted_episodes,
        "max_frame_delta": max_delta,
        "_written_mp4_sha256": written_mp4_sha256,
        "_untouched_mp4_rels": set(),
    }


# ----------------------------- v3.0 Normalizer ----------------------------- #


def adapt_v3(
    src_dir: Path,
    dst_dir: Path,
    *,
    in_place: bool,
    opts: NormalizeOptions,
    nvenc: NvencPool,
    prior_vid_sha256: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Normalize a v3.0 dataset (in-place or into dst_dir; full or --meta-only)."""
    src_meta_dir, _ = get_meta_dir(src_dir)
    info = json.loads((src_meta_dir / "info.json").read_text(encoding="utf-8"))
    if opts.recipe.robot_type:
        info["robot_type"] = opts.recipe.robot_type
    fps = float(info["fps"])
    feats = dict(info.get("features") or {})

    cpu_n = os.cpu_count() or 8
    mp4_workers = (
        max(1, opts.v3_mp4_workers)
        if opts.v3_mp4_workers > 0
        else min(20, max(opts.workers, 16 if cpu_n >= 24 else max(opts.workers, cpu_n // 2)))
    )
    split_workers = (
        max(1, opts.v3_split_workers)
        if opts.v3_split_workers > 0
        else (min(8, max(opts.workers, len(nvenc.gpus) * 3)) if nvenc.enabled else max(1, opts.workers))
    )
    io_workers = min(16, max(opts.workers, mp4_workers))

    rename_cam_map = opts.recipe.rename_cameras_map
    rename_col_map = opts.recipe.rename_columns_map
    out_cam_for = lambda c: rename_cam_map.get(c, c)
    drop_ep_cfg = opts.recipe.drop_episodes
    drop_ep_ids: set[int] = set(drop_ep_cfg.episode_indices) if drop_ep_cfg is not None else set()

    # 1. Keep only RGB cameras on disk (filtered by --drop-cameras / recipe)
    src_vids_root = src_dir / "videos"
    dst_vids_root = dst_dir / "videos"
    existing_cams = discover_v3_cameras_on_disk(src_dir, info, drop_cameras=opts.drop_cameras, recipe=opts.recipe)
    assert existing_cams, f"No RGB video cameras found in v3.0 dataset {src_dir}"
    out_cams = [out_cam_for(c) for c in existing_cams]

    # 1b. Read meta/episodes BEFORE any disk write and enforce full source clock gate!
    src_ep_meta_dir = src_meta_dir / "episodes"
    ep_meta_files = sorted(src_ep_meta_dir.glob("chunk-*/*.parquet")) if src_ep_meta_dir.is_dir() else []
    ep_dfs: list[pd.DataFrame] = []
    ep_df_all: pd.DataFrame | None = None
    pruned_raw_df: pd.DataFrame | None = None
    explicitly_dropped_records: list[dict[str, Any]] = []
    orphan_dropped_records: list[dict[str, Any]] = []
    source_total_episodes = int(info.get("total_episodes") or 0)

    if ep_meta_files:
        if len(ep_meta_files) > 1:
            with ThreadPoolExecutor(max_workers=io_workers) as pool:
                ep_dfs = list(pool.map(pd.read_parquet, ep_meta_files))
        else:
            ep_dfs = [pd.read_parquet(ep_meta_files[0])]
        ep_df_all = pd.concat(ep_dfs, ignore_index=True)
        source_total_episodes = len(ep_df_all)

        if drop_ep_ids:
            all_ids = {int(x) for x in ep_df_all["episode_index"].tolist()}
            missing_drop = sorted(drop_ep_ids - all_ids)
            if missing_drop:
                raise RuntimeError(f"recipe [drop_episodes].episode_indices not found in {src_dir}: {missing_drop}")

        if "data/chunk_index" in ep_df_all.columns and "data/file_index" in ep_df_all.columns:
            existing_data_pairs: set[tuple[int, int]] = set()
            for dp in (src_dir / "data").glob("chunk-*/*.parquet"):
                if dp.stat().st_size <= 0:
                    continue
                with suppress(IndexError, ValueError):
                    existing_data_pairs.add((int(dp.parent.name.split("-")[1]), int(dp.stem.split("-")[1])))
            existing_vid_pairs_by_cam: dict[str, set[tuple[int, int]]] = {}
            for cam in existing_cams:
                c_col = f"videos/{cam}/chunk_index"
                f_col = f"videos/{cam}/file_index"
                if c_col in ep_df_all.columns and f_col in ep_df_all.columns:
                    vp_set: set[tuple[int, int]] = set()
                    for vp in (src_vids_root / cam).glob("chunk-*/*.mp4"):
                        if not _is_shard_mp4(vp) or vp.stat().st_size <= 0:
                            continue
                        with suppress(IndexError, ValueError):
                            vp_set.add((int(vp.parent.name.split("-")[1]), int(vp.stem.split("-")[1])))
                    existing_vid_pairs_by_cam[cam] = vp_set

            keep_mask: list[bool] = []
            for row_i, row in enumerate(ep_df_all.to_dict("records")):
                ep_idx = int(row.get("episode_index", row_i))
                if ep_idx in drop_ep_ids:
                    assert drop_ep_cfg is not None
                    explicitly_dropped_records.append({
                        "old_episode_index": ep_idx,
                        "reason": f"recipe.drop_episodes: {drop_ep_cfg.reason}",
                    })
                    keep_mask.append(False)
                    continue
                has_data = (int(row["data/chunk_index"]), int(row["data/file_index"])) in existing_data_pairs
                missing_cams = [
                    cam for cam, vp_set in existing_vid_pairs_by_cam.items()
                    if (int(row[f"videos/{cam}/chunk_index"]), int(row[f"videos/{cam}/file_index"])) not in vp_set
                ]
                if not has_data:
                    orphan_dropped_records.append({"old_episode_index": ep_idx, "reason": "orphan:missing_parquet"})
                    keep_mask.append(False)
                elif missing_cams:
                    orphan_dropped_records.append({
                        "old_episode_index": ep_idx,
                        "reason": f"orphan:missing_video:{','.join(missing_cams)}",
                    })
                    keep_mask.append(False)
                else:
                    keep_mask.append(True)
            pruned_raw_df = ep_df_all.loc[keep_mask].copy()
        elif drop_ep_ids:
            assert drop_ep_cfg is not None
            keep_mask = []
            for row_i, row in enumerate(ep_df_all.to_dict("records")):
                ep_idx = int(row.get("episode_index", row_i))
                if ep_idx in drop_ep_ids:
                    explicitly_dropped_records.append({
                        "old_episode_index": ep_idx,
                        "reason": f"recipe.drop_episodes: {drop_ep_cfg.reason}",
                    })
                    keep_mask.append(False)
                else:
                    keep_mask.append(True)
            pruned_raw_df = ep_df_all.loc[keep_mask].copy()
        else:
            pruned_raw_df = ep_df_all.copy()

        assert len(pruned_raw_df) > 0, f"v3.0 pruning left 0 episodes in {src_dir}"

        c_errs, adjusted_episodes, max_frame_delta, v3_tier1_shard_targets = run_v3_source_clock_gate(
            src_dir, ep_df_all, pruned_raw_df, existing_cams, fps, workers=opts.workers
        )
        if c_errs:
            raise RuntimeError("Source clock gate blocked v3 normalization:\n  - " + "\n  - ".join(c_errs))
        if opts.meta_only and adjusted_episodes:
            raise RuntimeError(
                f"--meta-only cannot perform Tier-1 video tail frame adjustments "
                f"(found {len(adjusted_episodes)} episode/camera adjustment(s), max_frame_delta={max_frame_delta}); "
                f"run normalize without --meta-only"
            )
    else:
        adjusted_episodes = []
        max_frame_delta = 0
        v3_tier1_shard_targets = {}

    for adj in adjusted_episodes:
        print(
            f"  [WARN][Tier-1 clock adjust] ep={adj['episode_index']} cam={adj['camera']} "
            f"N={adj['N']} M={adj['M']} delta={adj['delta']:+d} op={adj['operation']}",
            flush=True,
        )

    # All preflight & clock gates passed — safe to mutate / create output directories now!
    if in_place:
        normalize_root_meta_inplace(src_dir)
        src_meta_dir, _ = get_meta_dir(src_dir)
        src_ep_meta_dir = src_meta_dir / "episodes"
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_meta_dir = dst_dir / "meta"
    dst_meta_dir.mkdir(parents=True, exist_ok=True)
    if not in_place:
        copy_download_receipt(src_dir, dst_dir)

    # 2. Fix tasks.parquet string index & sanitize blank/"valid" task strings
    src_tasks_pq = src_meta_dir / "tasks.parquet"
    dst_tasks_pq = dst_meta_dir / "tasks.parquet"
    fallback_task = _derive_fallback_task(src_dir, opts.recipe)
    repaired_default_task = fallback_task
    override_task = opts.recipe.override_task

    if override_task:
        fixed_tdf = pd.DataFrame({"task_index": np.array([0], dtype=np.int64)}, index=pd.Index([override_task]))
        atomic_write_parquet(dst_tasks_pq, fixed_tdf)
        info["total_tasks"] = 1
        repaired_default_task = override_task
    elif src_tasks_pq.is_file():
        tdf = pd.read_parquet(src_tasks_pq)
        raw_t_strs = tdf["task"].tolist() if "task" in tdf.columns else list(tdf.index)
        if "task_index" in tdf.columns:
            t_idxs = tdf["task_index"].astype(np.int64).to_numpy()
        else:
            t_idxs = np.arange(len(raw_t_strs), dtype=np.int64)

        meaningful_seed = next((mt for raw_s in raw_t_strs if (mt := _meaningful_task_text(raw_s))), "")
        base_fallback = meaningful_seed or fallback_task
        used_strs: set[str] = {mt for raw_s in raw_t_strs if (mt := _meaningful_task_text(raw_s))}
        cleaned_t_strs: list[str] = []
        had_invalid_tasks = False
        for idx_v, raw_s in zip(t_idxs.tolist(), raw_t_strs):
            mt = _meaningful_task_text(raw_s)
            if not mt:
                had_invalid_tasks = True
                cand = base_fallback if base_fallback not in used_strs else f"{base_fallback} (task {int(idx_v)})"
                while cand in used_strs:
                    cand = f"{cand}_{int(idx_v)}"
                mt = cand
            used_strs.add(mt)
            cleaned_t_strs.append(mt)

        if cleaned_t_strs:
            repaired_default_task = next(
                (x for x in cleaned_t_strs if _meaningful_task_text(x)),
                cleaned_t_strs[0],
            )
        else:
            had_invalid_tasks = True
            cleaned_t_strs = [fallback_task]
            t_idxs = np.array([0], dtype=np.int64)
            repaired_default_task = fallback_task

        need_rewrite_tasks = (
            not in_place
            or had_invalid_tasks
            or "task" in tdf.columns
            or not isinstance(tdf.index, pd.Index)
            or tdf.index.dtype != object
            or tdf.index.name is not None
            or list(tdf.columns) != ["task_index"]
            or str(tdf["task_index"].dtype) != "int64"
            or [str(x) for x in tdf.index] != cleaned_t_strs
        )
        if need_rewrite_tasks:
            fixed_tdf = pd.DataFrame(
                {"task_index": t_idxs.astype(np.int64)},
                index=pd.Index(cleaned_t_strs),
            )
            atomic_write_parquet(dst_tasks_pq, fixed_tdf)
            info["total_tasks"] = len(fixed_tdf)
            print(
                f"  [v3 tasks fix] wrote meta/tasks.parquet (n={len(fixed_tdf)}, had_invalid={had_invalid_tasks})",
                flush=True,
            )
    else:
        fixed_tdf = pd.DataFrame({"task_index": np.array([0], dtype=np.int64)}, index=pd.Index([fallback_task]))
        atomic_write_parquet(dst_tasks_pq, fixed_tdf)
        info["total_tasks"] = 1

    # 2b. Finalize meta/episodes (using pre-loaded ep_df_all & pruned_raw_df)
    dst_ep_meta_dir = dst_meta_dir / "episodes"
    old_to_new_ep: dict[int, int] | None = None
    ep_global_offsets: dict[int, int] | None = None
    ep_df2: pd.DataFrame | None = None
    dropped_ep_count = 0
    referenced_vid_pairs: dict[str, set[tuple[int, int]]] = {}

    def _rename_ep_df_cam_cols(df_in: pd.DataFrame) -> tuple[pd.DataFrame, bool]:
        if not rename_cam_map:
            return df_in, False
        ren: dict[str, str] = {}
        for c in df_in.columns:
            if c.startswith("videos/"):
                parts = c.split("/", 2)
                if len(parts) == 3 and parts[1] in rename_cam_map:
                    ren[c] = f"videos/{rename_cam_map[parts[1]]}/{parts[2]}"
            elif c.startswith("stats/"):
                parts = c.split("/", 2)
                if len(parts) == 3 and parts[1] in rename_cam_map:
                    ren[c] = f"stats/{rename_cam_map[parts[1]]}/{parts[2]}"
        if not ren:
            return df_in, False
        return df_in.rename(columns=ren), True

    if ep_df_all is not None and pruned_raw_df is not None:
        orig_ep_n = len(ep_df_all)
        pruned_df = pruned_raw_df.copy()

        # Record kept video shard references keyed by source camera BEFORE renaming columns
        for src_cam in existing_cams:
            c_col = f"videos/{src_cam}/chunk_index"
            f_col = f"videos/{src_cam}/file_index"
            if c_col in pruned_df.columns and f_col in pruned_df.columns:
                referenced_vid_pairs[src_cam] = {
                    (int(c), int(f)) for c, f in zip(pruned_df[c_col], pruned_df[f_col])
                }

        # Drop metadata columns belonging to removed cameras or dropped columns
        drop_col_cfg = set(opts.recipe.drop_columns)
        drop_ep_cols = [
            c for c in pruned_df.columns
            if (c.startswith("videos/") and c.split("/", 2)[1] not in existing_cams)
            or (
                c.startswith("stats/")
                and (
                    (c.split("/", 2)[1] in info.get("features", {})
                     and isinstance(info["features"][c.split("/", 2)[1]], dict)
                     and info["features"][c.split("/", 2)[1]].get("dtype") == "video"
                     and c.split("/", 2)[1] not in existing_cams)
                    or c.split("/", 2)[1] in drop_col_cfg
                )
            )
        ]
        if drop_ep_cols:
            pruned_df = pruned_df.drop(columns=drop_ep_cols)

        if len(pruned_df) < orig_ep_n:
            dropped_ep_count = orig_ep_n - len(pruned_df)
            assert len(pruned_df) > 0, f"v3.0 pruning left 0 episodes in {src_dir}"
            pruned_df = pruned_df.sort_values("episode_index").reset_index(drop=True)
            old_ep_ids = [int(x) for x in pruned_df["episode_index"].tolist()]
            old_to_new_ep = {old_id: new_id for new_id, old_id in enumerate(old_ep_ids)}
            pruned_df["episode_index"] = np.arange(len(pruned_df), dtype=np.int64)
            g_starts = []
            g_ends = []
            ep_global_offsets = {}
            cur_g = 0
            for new_id, ln_v in enumerate(pruned_df["length"].astype(np.int64).tolist()):
                g_starts.append(cur_g)
                ep_global_offsets[new_id] = cur_g
                cur_g += int(ln_v)
                g_ends.append(cur_g)
            pruned_df["dataset_from_index"] = np.array(g_starts, dtype=np.int64)
            pruned_df["dataset_to_index"] = np.array(g_ends, dtype=np.int64)
            pruned_df["meta/episodes/chunk_index"] = np.zeros(len(pruned_df), dtype=np.int64)
            pruned_df["meta/episodes/file_index"] = np.zeros(len(pruned_df), dtype=np.int64)
            pruned_df, _ = _sanitize_ep_tasks_df(pruned_df, repaired_default_task, override_task=override_task)
            pruned_df, _ = _rename_ep_df_cam_cols(pruned_df)
            if dst_ep_meta_dir.exists():
                shutil.rmtree(dst_ep_meta_dir)
            atomic_write_parquet(dst_ep_meta_dir / "chunk-000/file-000.parquet", pruned_df)
            info["total_episodes"] = len(pruned_df)
            info["total_frames"] = int(cur_g)
            info["splits"] = {"train": f"0:{len(pruned_df)}"}
            ep_df2 = pruned_df
            print(f"  [v3 subset prune] meta/episodes {orig_ep_n} -> {len(pruned_df)} eps, {cur_g} frames", flush=True)
        else:
            updated_ep_dfs: list[pd.DataFrame] = []
            any_ep_changed = False
            for emf, sub_df in zip(ep_meta_files, ep_dfs):
                sub_drop = [c for c in drop_ep_cols if c in sub_df.columns]
                if sub_drop:
                    sub_df = sub_df.drop(columns=sub_drop)
                sub_df, ep_tasks_fixed = _sanitize_ep_tasks_df(sub_df, repaired_default_task, override_task=override_task)
                sub_df, cam_cols_renamed = _rename_ep_df_cam_cols(sub_df)
                rel_emf = emf.relative_to(src_ep_meta_dir)
                if not in_place or sub_drop or ep_tasks_fixed or cam_cols_renamed:
                    atomic_write_parquet(dst_ep_meta_dir / rel_emf, sub_df)
                    if sub_drop or ep_tasks_fixed or cam_cols_renamed:
                        any_ep_changed = True
                updated_ep_dfs.append(sub_df)
            ep_df2 = pd.concat(updated_ep_dfs, ignore_index=True) if any_ep_changed else ep_df_all

    # 3. Clean data parquets: drop missing/struct/recipe cols, flatten shape:[1] list cols, rename cols, reindex if pruned
    src_pq_files = sorted((src_dir / "data").glob("chunk-*/*.parquet"))
    assert src_pq_files, f"No data parquets in {src_dir}"
    first_sch = pq.read_schema(src_pq_files[0])
    drop_cols: set[str] = set(opts.recipe.drop_columns)
    shape1_cols: dict[str, str] = {}
    dropped_vids_orig = {
        k for k, v in feats.items()
        if isinstance(v, dict) and v.get("dtype") == "video" and k not in existing_cams
    }
    for k, v in list(feats.items()):
        if not isinstance(v, dict):
            continue
        if v.get("dtype") == "video" and k not in existing_cams:
            del feats[k]
            continue
        if k in drop_cols or v.get("dtype") in ("struct", "string", "binary"):
            del feats[k]
            drop_cols.add(k)
            continue
        if v.get("dtype") not in ("video", "image") and v.get("shape") in ([1], (1,)):
            shape1_cols[k] = str(v.get("dtype", "float32"))

    for field in first_sch:
        if pa.types.is_struct(field.type) or (_is_list_arrow_type(field.type) and pa.types.is_struct(field.type.value_type)):
            drop_cols.add(field.name)
            feats.pop(field.name, None)
        elif _is_list_arrow_type(field.type) and (
            field.name in BOOKKEEPING_COLS
            or (pa.types.is_fixed_size_list(field.type) and field.type.list_size == 1)
        ):
            shape1_cols.setdefault(field.name, "int64" if field.name in BOOKKEEPING_COLS and field.name != "timestamp" else "float32")

    # Apply explicit 1-to-1 renames to info["features"]
    if rename_col_map or rename_cam_map:
        new_feats_renamed: dict[str, Any] = {}
        for k, v in feats.items():
            if isinstance(v, dict) and v.get("dtype") == "video":
                new_k = rename_cam_map.get(k, k)
            else:
                new_k = rename_col_map.get(k, k)
            new_feats_renamed[new_k] = v
        feats = new_feats_renamed

    def _fix_pq(src_p: Path) -> bool:
        rel_p = src_p.relative_to(src_dir)
        dst_p = dst_dir / rel_p
        sch = pq.read_schema(src_p)
        to_drop = [c for c in drop_cols if c in sch.names]
        to_flat = [
            c for c in shape1_cols
            if c in sch.names and c not in drop_cols and _is_list_arrow_type(sch.field(c).type)
        ]
        to_rename = [c for c in rename_col_map if c in sch.names and c not in drop_cols]
        need_reindex = old_to_new_ep is not None and "episode_index" in sch.names
        need_override_task = bool(override_task) and "task_index" in sch.names
        if not to_drop and not to_flat and not to_rename and not need_reindex and not need_override_task:
            if not in_place:
                dst_p.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_p, dst_p)
            return False

        tbl = pq.read_table(src_p)
        new_ep_arr_np: np.ndarray | None = None
        new_idx_arr_np: np.ndarray | None = None
        if need_reindex and old_to_new_ep is not None and ep_global_offsets is not None:
            raw_ep = tbl["episode_index"].to_numpy(zero_copy_only=False)
            if raw_ep.dtype == object:
                raw_ep = np.array([x[0] if isinstance(x, (list, np.ndarray)) else x for x in raw_ep], dtype=np.int64)
            else:
                raw_ep = raw_ep.astype(np.int64, copy=False)
            keep_row_mask = np.array([int(e) in old_to_new_ep for e in raw_ep], dtype=bool)
            if not np.all(keep_row_mask):
                if not np.any(keep_row_mask):
                    if in_place:
                        with suppress(OSError):
                            src_p.unlink()
                    return True
                tbl = tbl.filter(pa.array(keep_row_mask))
                raw_ep = raw_ep[keep_row_mask]
            new_ep_arr_np = np.array([old_to_new_ep[int(e)] for e in raw_ep], dtype=np.int64)
            if "frame_index" in tbl.column_names:
                raw_fi = tbl["frame_index"].to_numpy(zero_copy_only=False)
                if raw_fi.dtype == object:
                    raw_fi = np.array([x[0] if isinstance(x, (list, np.ndarray)) else x for x in raw_fi], dtype=np.int64)
                else:
                    raw_fi = raw_fi.astype(np.int64, copy=False)
                new_idx_arr_np = np.array(
                    [ep_global_offsets[int(ne)] + int(fi) for ne, fi in zip(new_ep_arr_np, raw_fi)],
                    dtype=np.int64,
                )

        cols = []
        fields = []
        for name in tbl.column_names:
            if name in to_drop:
                continue
            out_name = rename_col_map.get(name, name)
            if name == "episode_index" and new_ep_arr_np is not None:
                cols.append(pa.array(new_ep_arr_np, type=pa.int64()))
                fields.append(pa.field(out_name, pa.int64()))
            elif name == "index" and new_idx_arr_np is not None:
                cols.append(pa.array(new_idx_arr_np, type=pa.int64()))
                fields.append(pa.field(out_name, pa.int64()))
            elif name == "task_index" and need_override_task:
                cols.append(pa.array(np.zeros(tbl.num_rows, dtype=np.int64), type=pa.int64()))
                fields.append(pa.field(out_name, pa.int64()))
            elif name in to_flat:
                dt_s = shape1_cols[name]
                tt = pa.int64() if "int" in dt_s else (pa.bool_() if dt_s == "bool" else pa.float32())
                flat = tbl[name].combine_chunks().flatten().cast(tt)
                assert len(flat) == tbl.num_rows, f"Cannot flatten non-unit list column {name} in {src_p}"
                cols.append(flat)
                fields.append(pa.field(out_name, tt))
            else:
                cols.append(tbl[name])
                orig_f = tbl.schema.field(name)
                fields.append(orig_f.with_name(out_name) if out_name != name else orig_f)
        atomic_write_parquet(dst_p, pa.Table.from_arrays(cols, schema=pa.schema(fields)))
        return True

    with ThreadPoolExecutor(max_workers=io_workers) as pool:
        fixed_pq_n = sum(1 for r in pool.map(_fix_pq, src_pq_files) if r)

    src_stats_json = src_meta_dir / "stats.json"
    dst_stats_json = dst_meta_dir / "stats.json"

    def _finalize_v3_stats(modified_src_cams: set[str]) -> None:
        final_pqs = sorted((dst_dir / "data").glob("chunk-*/*.parquet"))
        if dropped_ep_count > 0 or not src_stats_json.is_file():
            # Contract C6: NEVER copy stale global meta/stats.json when any episode was dropped!
            rebuilt = compute_fp64_stats_from_parquets(final_pqs)
            for src_cam in existing_cams:
                if src_cam in modified_src_cams:
                    continue
                oc = out_cam_for(src_cam)
                vid_st = merge_episode_video_stats_fp64(ep_df2, oc) if ep_df2 is not None else None
                if vid_st is not None:
                    rebuilt[oc] = vid_st
            atomic_write_json(dst_stats_json, rebuilt)
            print(
                f"  [v3 FP64 stats rebuild] recomputed meta/stats.json from {len(final_pqs)} kept parquet(s) "
                f"(dropped_eps={dropped_ep_count}, keys={len(rebuilt)})",
                flush=True,
            )
            return

        try:
            stats_obj = json.loads(src_stats_json.read_text(encoding="utf-8"))
            if isinstance(stats_obj, dict):
                new_stats: dict[str, Any] = {}
                changed_keys = False
                for k, v in stats_obj.items():
                    if k in drop_cols or k in dropped_vids_orig:
                        changed_keys = True
                        continue
                    new_k = rename_cam_map.get(k, rename_col_map.get(k, k))
                    if new_k != k:
                        changed_keys = True
                    new_stats[new_k] = v
                if not in_place or changed_keys:
                    atomic_write_json(dst_stats_json, new_stats)
        except Exception:
            rebuilt = compute_fp64_stats_from_parquets(final_pqs)
            atomic_write_json(dst_stats_json, rebuilt)

    def _build_v3_episode_mapping() -> dict[str, Any]:
        all_dropped = sorted(
            explicitly_dropped_records + orphan_dropped_records,
            key=lambda x: int(x["old_episode_index"]),
        )
        mapping: dict[str, Any] = {
            "source_total_episodes": source_total_episodes,
            "kept_count": int(info.get("total_episodes", 0)),
            "dropped_count": len(all_dropped),
            "dropped": all_dropped,
        }
        if all_dropped and old_to_new_ep is not None:
            mapping["kept"] = [
                {"old_episode_index": int(old_id), "new_episode_index": int(new_id)}
                for old_id, new_id in sorted(old_to_new_ep.items(), key=lambda kv: kv[1])
            ]
            print(
                f"  [episode mapping] source={source_total_episodes} kept={len(old_to_new_ep)} dropped={len(all_dropped)} "
                f"(dropped_ids={[d['old_episode_index'] for d in all_dropped[:20]]})",
                flush=True,
            )
        return mapping

    def _is_vid_referenced(src_cam: str, mp4_p: Path) -> bool:
        ref_set = referenced_vid_pairs.get(src_cam)
        if ref_set is None:
            return True
        try:
            return (int(mp4_p.parent.name.split("-")[1]), int(mp4_p.stem.split("-")[1])) in ref_set
        except (IndexError, ValueError):
            return True

    def _apply_inplace_cam_renames() -> None:
        if not in_place or not rename_cam_map:
            return
        tmp_moves: list[tuple[Path, Path]] = []
        for src_c, dst_c in rename_cam_map.items():
            if src_c == dst_c:
                continue
            sp_dir = dst_vids_root / src_c
            if sp_dir.is_dir():
                tp_dir = dst_vids_root / f".rename_tmp_{src_c}_{os.getpid()}"
                os.replace(sp_dir, tp_dir)
                tmp_moves.append((tp_dir, dst_vids_root / dst_c))
        for tp_dir, dp_dir in tmp_moves:
            if dp_dir.exists():
                shutil.rmtree(dp_dir)
            os.replace(tp_dir, dp_dir)

    prior_vid_map = prior_vid_sha256 or {}
    written_mp4_sha256: dict[str, str] = {}
    untouched_mp4_rels: set[str] = set()

    # Short-circuit for --meta-only: never transcode or split kept videos
    reencoded_n = 0
    split_shards_n = 0
    if opts.meta_only:
        for src_cam in existing_cams:
            oc = out_cam_for(src_cam)
            for sp in sorted((src_vids_root / src_cam).glob("chunk-*/*.mp4")):
                if not _is_shard_mp4(sp):
                    continue
                if not _is_vid_referenced(src_cam, sp):
                    if in_place and dropped_ep_count > 0:
                        with suppress(OSError):
                            sp.unlink()
                    continue
                rel_within_cam = sp.relative_to(src_vids_root / src_cam)
                src_rel = f"videos/{src_cam}/{rel_within_cam.as_posix()}"
                dst_rel = f"videos/{oc}/{rel_within_cam.as_posix()}"
                if not in_place:
                    dp = dst_vids_root / oc / rel_within_cam
                    dp.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(sp, dp)
                if src_rel in prior_vid_map:
                    written_mp4_sha256[dst_rel] = prior_vid_map[src_rel]
                else:
                    untouched_mp4_rels.add(dst_rel)
        _apply_inplace_cam_renames()
        _finalize_v3_stats(modified_src_cams=set())
        info["features"] = feats
        atomic_write_json(dst_meta_dir / "info.json", info)
        ep_mapping = _build_v3_episode_mapping()
        return {
            "adapted_at": dt.datetime.now().astimezone().isoformat(),
            "mode": "in_place" if in_place else "output",
            "meta_only": True,
            "source_version": "v3.0",
            "codebase_version": "v3.0",
            "robot_type": info.get("robot_type") or src_dir.name,
            "fps": fps,
            "total_episodes": int(info.get("total_episodes", 0)),
            "total_frames": int(info.get("total_frames", 0)),
            "total_tasks": int(info.get("total_tasks", 0)),
            "cameras": out_cams,
            "fixed_parquets": fixed_pq_n,
            "reencoded_mp4s": 0,
            "split_shards": 0,
            "dropped_orphans": len(orphan_dropped_records),
            "dropped_episodes": len(explicitly_dropped_records),
            "episode_mapping": ep_mapping,
            "adjusted_episodes": adjusted_episodes,
            "max_frame_delta": max_frame_delta,
            "_written_mp4_sha256": written_mp4_sha256,
            "_untouched_mp4_rels": untouched_mp4_rels,
        }

    # Pre-plan Step 5 long-shard splits (>900s) per camera so Step 4 skips them
    per_cam_split_plans: dict[str, list[dict[str, Any]]] = {}
    will_split_cam_shards: set[tuple[str, int, int]] = set()
    if ep_df2 is not None:
        max_sub_frames = max(1, int(MAX_SHARD_DURATION_S * fps))
        for src_cam in existing_cams:
            oc = out_cam_for(src_cam)
            c_col = f"videos/{oc}/chunk_index"
            f_col = f"videos/{oc}/file_index"
            t0_col = f"videos/{oc}/from_timestamp"
            t1_col = f"videos/{oc}/to_timestamp"
            if t1_col not in ep_df2.columns or float(ep_df2[t1_col].max()) <= LONG_SHARD_SPLIT_THRESHOLD_S:
                continue
            chunk_max_fi: dict[int, int] = {}
            for ch_v, fi_v in zip(ep_df2[c_col].astype(int), ep_df2[f_col].astype(int)):
                if fi_v > chunk_max_fi.get(ch_v, -1):
                    chunk_max_fi[ch_v] = fi_v
            overflow_global_fi = (max(chunk_max_fi.keys()) + 1) * 1000 if chunk_max_fi else 0

            cam_plans: list[dict[str, Any]] = []
            for (old_ch_raw, old_fi_raw), grp0 in ep_df2.groupby([c_col, f_col], sort=True):
                if float(grp0[t1_col].max()) <= LONG_SHARD_SPLIT_THRESHOLD_S:
                    continue
                old_ch, old_fi = int(old_ch_raw), int(old_fi_raw)
                grp = grp0.sort_values(t0_col)
                row_idxs = list(grp.index)
                ep_lens = [int(ep_df2.at[ri, "length"]) for ri in row_idxs]
                sub_parts: list[tuple[list[int], list[int]]] = []
                c_rows: list[int] = []
                c_lens: list[int] = []
                c_fr = 0
                for ri, el in zip(row_idxs, ep_lens):
                    if c_rows and (c_fr + el) > max_sub_frames:
                        sub_parts.append((c_rows, c_lens))
                        c_rows, c_lens, c_fr = [], [], 0
                    c_rows.append(ri)
                    c_lens.append(el)
                    c_fr += el
                if c_rows:
                    sub_parts.append((c_rows, c_lens))
                if len(sub_parts) <= 1:
                    continue
                sub_targets: list[tuple[int, int]] = [(old_ch, old_fi)]
                for _ in range(1, len(sub_parts)):
                    cand_fi = chunk_max_fi.get(old_ch, -1) + 1
                    if cand_fi < 1000:
                        chunk_max_fi[old_ch] = cand_fi
                        sub_targets.append((old_ch, cand_fi))
                    else:
                        sub_targets.append((overflow_global_fi // 1000, overflow_global_fi % 1000))
                        overflow_global_fi += 1
                cam_plans.append({
                    "cam": src_cam,
                    "out_cam": oc,
                    "old_ch": old_ch,
                    "old_fi": old_fi,
                    "sub_parts": sub_parts,
                    "sub_targets": sub_targets,
                })
                will_split_cam_shards.add((src_cam, old_ch, old_fi))
            if cam_plans:
                per_cam_split_plans[src_cam] = cam_plans

    # 4. Probe MP4s; re-encode ONLY non-compliant or Tier-1 adjusted files (<5 MiB CPU libx264, >=5 MiB NVENC)
    cam_src_files: dict[str, list[Path]] = {}
    for src_cam in existing_cams:
        if in_place:
            for stale in (dst_vids_root / src_cam).glob("chunk-*/*.bf0.tmp.mp4"):
                with suppress(OSError):
                    stale.unlink()
            for stale in (dst_vids_root / src_cam).glob("chunk-*/.split_*.mp4"):
                with suppress(OSError):
                    stale.unlink()
        kept_mp4s: list[Path] = []
        for p in sorted((src_vids_root / src_cam).glob("chunk-*/*.mp4")):
            if not _is_shard_mp4(p):
                continue
            if not _is_vid_referenced(src_cam, p):
                if in_place and dropped_ep_count > 0:
                    with suppress(OSError):
                        p.unlink()
                continue
            kept_mp4s.append(p)
        cam_src_files[src_cam] = kept_mp4s

    if in_place and dropped_vids_orig:
        for dcam in dropped_vids_orig:
            dpath = dst_vids_root / dcam
            if dpath.is_dir():
                shutil.rmtree(dpath, ignore_errors=True)

    mp4s = [p for cam in existing_cams for p in cam_src_files[cam]]
    skipped_n = 0

    def _mp4_in_split_plan(cam: str, p: Path) -> bool:
        try:
            m_ch = int(p.parent.name.split("-")[1])
            m_fi = int(p.stem.split("-")[1])
            return (cam, m_ch, m_fi) in will_split_cam_shards
        except (IndexError, ValueError):
            return False

    def _mp4_tier1_target(cam: str, p: Path) -> tuple[int, int] | None:
        try:
            m_ch = int(p.parent.name.split("-")[1])
            m_fi = int(p.stem.split("-")[1])
            return v3_tier1_shard_targets.get((cam, m_ch, m_fi))
        except (IndexError, ValueError):
            return None

    cam_native_ok: dict[str, bool] = {}
    cam_adapted_ok: dict[str, bool | None] = {cam: None for cam in existing_cams}
    cam_adapted_locks: dict[str, threading.Lock] = {cam: threading.Lock() for cam in existing_cams}
    for cam in existing_cams:
        non_split = [p for p in cam_src_files[cam] if not _mp4_in_split_plan(cam, p) and _mp4_tier1_target(cam, p) is None]
        if not non_split:
            cam_native_ok[cam] = False
            continue
        sample_idxs = sorted({0, len(non_split) // 2, len(non_split) - 1})
        samples = [non_split[i] for i in sample_idxs]
        all_native = True
        for sm in samples:
            try:
                st0 = probe_video_stream(sm)
                avg_f0 = parse_fps_frac(st0.get("avg_frame_rate"))
                if (
                    st0.get("codec_name") in ("h264", "av1")
                    and int(st0.get("has_b_frames", 1)) == 0
                    and st0.get("pix_fmt") == "yuv420p"
                    and abs(avg_f0 - fps) < 0.05
                    and _verify_sample_torchcodec(sm, fps)
                ):
                    if _matches_adapted_spec(st0, fps):
                        cam_adapted_ok[cam] = True
                else:
                    all_native = False
            except Exception:
                all_native = False
        cam_native_ok[cam] = all_native

    fps_i = max(1, int(round(fps)))
    fps_str_s4 = str(fps_i) if abs(fps - fps_i) < 1e-3 else f"{fps:.6g}"
    gop_s4 = max(2, min(30, fps_i))

    def _copy_if_output(src_p: Path, dst_p: Path) -> None:
        if not in_place:
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            tmp_c = dst_p.with_name(dst_p.name + ".copy.tmp")
            shutil.copy2(src_p, tmp_c)
            os.replace(tmp_c, dst_p)

    def _check_fix_mp4(src_mp4: Path) -> tuple[bool, str, Path, str | None, str]:
        src_cam = src_mp4.parent.parent.name
        dst_cam_dir = src_cam if in_place else out_cam_for(src_cam)
        rel_within_cam = src_mp4.relative_to(src_vids_root / src_cam)
        dst_mp4 = dst_vids_root / dst_cam_dir / rel_within_cam
        src_rel = f"videos/{src_cam}/{rel_within_cam.as_posix()}"
        final_rel = f"videos/{out_cam_for(src_cam)}/{rel_within_cam.as_posix()}"

        if _mp4_in_split_plan(src_cam, src_mp4):
            return False, src_cam, dst_mp4, None, final_rel

        tier1_spec = _mp4_tier1_target(src_cam, src_mp4)
        st = probe_video_clock(src_mp4)
        if tier1_spec is None:
            if _matches_adapted_spec(st, fps):
                ok_v = cam_adapted_ok[src_cam]
                if ok_v is None:
                    with cam_adapted_locks[src_cam]:
                        ok_v = cam_adapted_ok[src_cam]
                        if ok_v is None:
                            ok_v = _verify_sample_torchcodec(src_mp4, fps)
                            cam_adapted_ok[src_cam] = ok_v
                if ok_v:
                    _copy_if_output(src_mp4, dst_mp4)
                    return False, src_cam, dst_mp4, prior_vid_map.get(src_rel), final_rel
            if (
                cam_native_ok.get(src_cam, False)
                and st.get("codec_name") in ("h264", "av1")
                and int(st.get("has_b_frames", 1)) == 0
                and st.get("pix_fmt") == "yuv420p"
                and abs(parse_fps_frac(st.get("avg_frame_rate")) - fps) < 0.05
            ):
                _copy_if_output(src_mp4, dst_mp4)
                return False, src_cam, dst_mp4, prior_vid_map.get(src_rel), final_rel

        dst_mp4.parent.mkdir(parents=True, exist_ok=True)
        tmp_mp4 = dst_mp4.with_name(dst_mp4.name + ".bf0.tmp.mp4")
        file_size = src_mp4.stat().st_size
        vf_args: list[str] = []
        if tier1_spec is not None:
            target_n, src_m = tier1_spec
            if src_m > target_n:
                vf_args = ["-vf", f"format=yuv420p,trim=start_frame=0:end_frame={target_n},setpts=N/({fps_str_s4}*TB)"]
            else:
                clone_n = target_n - src_m
                vf_args = [
                    "-vf",
                    f"format=yuv420p,tpad=stop_mode=clone:stop={clone_n},trim=start_frame=0:end_frame={target_n},setpts=N/({fps_str_s4}*TB)",
                ]

        encoded_ok = False
        try:
            if nvenc.enabled and file_size >= V3_NVENC_MIN_BYTES and nvenc.sem.acquire(blocking=False):
                try:
                    enc_args, enc_env = nvenc.build_h264_enc_args(gop_s4, fps_str_s4, 1, True, nvenc_preset="p1")
                    cmd_nv = [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-threads", "2", "-i", str(src_mp4), "-an", "-sn", "-dn",
                        *vf_args, *enc_args, str(tmp_mp4),
                    ]
                    if subprocess.run(cmd_nv, env=enc_env, capture_output=True).returncode == 0:
                        encoded_ok = True
                finally:
                    nvenc.sem.release()
            if not encoded_ok:
                cpu_t = 1 if file_size < V3_NVENC_MIN_BYTES else max(1, min(2, opts.ffmpeg_threads))
                enc_args, _ = nvenc.build_h264_enc_args(
                    gop_s4, fps_str_s4, cpu_t, False, x264_preset="veryfast", x264_crf="23",
                )
                cmd_cpu = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-threads", str(cpu_t), "-i", str(src_mp4), "-an", "-sn", "-dn",
                    *vf_args, *enc_args, str(tmp_mp4),
                ]
                subprocess.run(cmd_cpu, check=True)
            st2 = probe_video_stream(tmp_mp4)
            assert st2.get("codec_name") == "h264", f"Bad codec after encode: {dst_mp4} {st2}"
            assert st2.get("pix_fmt") == "yuv420p", f"Bad pix_fmt after encode: {dst_mp4} {st2}"
            assert int(st2.get("has_b_frames", 1)) == 0, f"Still has B-frames: {dst_mp4} {st2}"
            assert st2.get("time_base") == f"1/{TIMESCALE}", f"Bad time_base after encode: {dst_mp4} {st2}"
            nf2 = int(st2.get("nb_frames") or 0)
            assert nf2 > 0, f"Zero frames after encode: {dst_mp4} {st2}"
            if tier1_spec is not None:
                assert nf2 == tier1_spec[0], f"Tier-1 frame adjust mismatch for {dst_mp4}: got {nf2} != {tier1_spec[0]}"
            new_sha = dataset_seal.compute_file_sha256(tmp_mp4)
            os.replace(tmp_mp4, dst_mp4)
        except Exception:
            with suppress(OSError):
                tmp_mp4.unlink()
            raise
        return True, src_cam, dst_mp4, new_sha, final_rel

    s4_t0 = time.monotonic()
    reencoded_by_cam: dict[str, list[Path]] = {cam: [] for cam in existing_cams}
    dst_non_split_by_cam: dict[str, list[Path]] = {cam: [] for cam in existing_cams}
    with ThreadPoolExecutor(max_workers=mp4_workers) as pool:
        for did_enc, cam, dst_p, mp4_sha, final_rel in pool.map(_check_fix_mp4, mp4s):
            if not _mp4_in_split_plan(cam, dst_p):
                dst_non_split_by_cam[cam].append(dst_p)
                if mp4_sha is not None:
                    written_mp4_sha256[final_rel] = mp4_sha
                else:
                    untouched_mp4_rels.add(final_rel)
            if did_enc:
                reencoded_n += 1
                reencoded_by_cam[cam].append(dst_p)
            else:
                skipped_n += 1
    s4_el = time.monotonic() - s4_t0
    if mp4s:
        print(
            f"  [v3 step4] total={len(mp4s)} reencoded={reencoded_n} skipped={skipped_n} "
            f"workers={mp4_workers} ({s4_el:.1f}s, {len(mp4s)/max(s4_el, 1e-3):.1f} f/s)",
            flush=True,
        )

    for cam in existing_cams:
        cands: list[Path] = []
        non_split = dst_non_split_by_cam[cam]
        if non_split:
            cands.extend([non_split[0], non_split[-1]])
        re_list = reencoded_by_cam[cam]
        if re_list:
            cands.extend([re_list[0], re_list[-1]])
        seen_c: set[Path] = set()
        for p in cands:
            if p in seen_c:
                continue
            seen_c.add(p)
            st_chk = ffprobe_stream(p)
            assert st_chk.get("codec_name") in ("h264", "av1"), f"Post-step4 bad codec {p}: {st_chk}"
            assert st_chk.get("pix_fmt") == "yuv420p", f"Post-step4 bad pix_fmt {p}: {st_chk}"
            assert int(st_chk.get("has_b_frames", 1)) == 0, f"Post-step4 non-zero b-frames {p}: {st_chk}"
            if p in re_list:
                assert st_chk.get("codec_name") == "h264", f"Post-step4 reencoded not h264 {p}: {st_chk}"
                assert st_chk.get("time_base") == f"1/{TIMESCALE}", f"Post-step4 bad time_base {p}: {st_chk}"
            assert _verify_sample_torchcodec(p, fps), f"Post-step4 torchcodec seek check failed: {p}"

    for cam in existing_cams:
        oc = out_cam_for(cam)
        sample_p = dst_non_split_by_cam[cam][0] if dst_non_split_by_cam[cam] else None
        if sample_p is not None and isinstance(feats.get(oc), dict):
            st_final = probe_video_stream(sample_p)
            if st_final.get("codec_name") and st_final.get("pix_fmt"):
                vinfo = dict(feats[oc].get("info") or {})
                vinfo["video.codec"] = str(st_final["codec_name"])
                vinfo["video.pix_fmt"] = str(st_final["pix_fmt"])
                feats[oc]["info"] = vinfo

    # 5. Execute per-camera single-pass long-shard splits (>900s -> <=600s)
    if ep_df2 is not None and per_cam_split_plans:
        fps_int = max(1, int(round(fps)))
        fps_str = str(fps_int) if abs(fps - fps_int) < 1e-3 else f"{fps:.6g}"
        gop = max(2, min(30, fps_int))
        all_plans = [plan for plans in per_cam_split_plans.values() for plan in plans]
        print(
            f"  [v3 split-long-shards] splitting {len(all_plans)} >900s shards into <={MAX_SHARD_DURATION_S:.0f}s "
            f"(timescale={TIMESCALE}, workers={split_workers}, nvenc={nvenc.enabled})...",
            flush=True,
        )

        def _commit_staged_outs(staged_pairs: list[tuple[Path, Path]]) -> None:
            disk_tmps: list[tuple[Path, Path]] = []
            try:
                for idx_s, (staged_p, dst_p) in enumerate(staged_pairs):
                    dst_p.parent.mkdir(parents=True, exist_ok=True)
                    if staged_p.parent == dst_p.parent:
                        disk_tmps.append((staged_p, dst_p))
                    else:
                        disk_tmp = dst_p.with_name(f".split_{dst_p.stem}_{os.getpid()}_{threading.get_ident()}_p{idx_s}.mp4")
                        shutil.copyfile(staged_p, disk_tmp)
                        disk_tmps.append((disk_tmp, dst_p))
                for disk_tmp, dst_p in disk_tmps[1:]:
                    os.replace(disk_tmp, dst_p)
                if disk_tmps:
                    os.replace(disk_tmps[0][0], disk_tmps[0][1])
            except Exception:
                for disk_tmp, _ in disk_tmps:
                    with suppress(OSError):
                        disk_tmp.unlink()
                raise

        def _try_fast_segment_split(
            src_mp4: Path,
            st: dict[str, Any],
            sub_parts: list[tuple[list[int], list[int]]],
            sub_targets: list[tuple[int, int]],
            cam: str,
            out_cam: str,
            old_ch: int,
            old_fi: int,
        ) -> dict[str, str] | None:
            if not nvenc.enabled or len(sub_parts) < 2:
                return None
            src_w, src_h = int(st.get("width") or 0), int(st.get("height") or 0)
            if src_w <= 0 or src_h <= 0 or (src_w % 2) != 0 or (src_h % 2) != 0:
                return None
            total_expected_all = sum(sum(sl) for _, sl in sub_parts)
            src_nf = int(st.get("nb_frames") or 0)
            src_avg_fps = parse_fps_frac(st.get("avg_frame_rate"))
            if src_nf != total_expected_all or abs(src_avg_fps - fps) >= 0.05:
                return None

            use_tmp = _can_stage_in_tmp()
            dst_cam_dir = cam if in_place else out_cam
            stage_root = opts.work_tmp if opts.work_tmp is not None else Path("/tmp")
            stage_dir = (
                stage_root / f"adapt_v3_seg_{os.getpid()}_{threading.get_ident()}_{old_ch}_{old_fi}"
                if (opts.work_tmp is not None or use_tmp)
                else (dst_vids_root / dst_cam_dir / f".split_stage_{os.getpid()}_{threading.get_ident()}_{old_ch}_{old_fi}")
            )
            if stage_dir.exists():
                shutil.rmtree(stage_dir, ignore_errors=True)
            stage_dir.mkdir(parents=True, exist_ok=True)
            try:
                cum: list[int] = []
                acc = 0
                for _, sub_lens in sub_parts[:-1]:
                    acc += sum(sub_lens)
                    cum.append(acc)
                fkf_expr = "+".join(f"eq(n,{c})" for c in cum)
                seg_pat = str(stage_dir / "p%03d.mp4")

                src_codec = str(st.get("codec_name") or "")
                can_nvdec = src_codec in ("h264", "hevc", "av1", "vp9") and st.get("pix_fmt") == "yuv420p"
                attempts = [True, False] if can_nvdec else [False]
                seg_ok = False
                for use_nvdec in attempts:
                    for old_seg in stage_dir.glob("p*.mp4"):
                        with suppress(OSError):
                            old_seg.unlink()
                    gpu = nvenc.next_gpu()
                    in_args = (
                        ["-hwaccel", "cuda", "-hwaccel_device", str(gpu), "-hwaccel_output_format", "cuda"]
                        if use_nvdec
                        else ["-threads", "2"]
                    )
                    pix_args = [] if use_nvdec else ["-pix_fmt", "yuv420p"]
                    cmd = [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        *in_args, "-i", str(src_mp4), "-an", "-sn", "-dn",
                        "-c:v", "h264_nvenc", "-gpu", str(gpu), "-preset", "p1", "-rc", "vbr", "-cq", "23",
                        "-g", str(gop), "-bf", "0", "-forced-idr", "1",
                        *pix_args,
                        "-vsync", "cfr", "-r", fps_str,
                        "-force_key_frames", f"expr:{fkf_expr}",
                        "-f", "segment", "-segment_frames", ",".join(str(c) for c in cum),
                        "-reset_timestamps", "1",
                        "-segment_format_options", f"movflags=+faststart:video_track_timescale={TIMESCALE}",
                        seg_pat,
                    ]
                    with nvenc.sem:
                        res = subprocess.run(cmd, env=nvenc.subproc_env, capture_output=True)
                    if res.returncode == 0:
                        seg_ok = True
                        break
                if not seg_ok:
                    return None

                seg_files = sorted(stage_dir.glob("p*.mp4"))
                if len(seg_files) != len(sub_parts):
                    return None

                staged_pairs: list[tuple[Path, Path]] = []
                seg_shas: dict[str, str] = {}
                for seg_p, ((_, sub_lens), (tch, tfi)) in zip(seg_files, zip(sub_parts, sub_targets)):
                    sub_total = sum(sub_lens)
                    ivls: list[tuple[float, float]] = []
                    cf = 0
                    for el in sub_lens:
                        ivls.append((cf / float(fps), (cf + el) / float(fps)))
                        cf += el
                    verify_mp4_torchcodec(seg_p, ivls, fps, sub_total)
                    if probe_video_stream(seg_p).get("time_base") != f"1/{TIMESCALE}":
                        return None
                    dst_mp4 = dst_vids_root / dst_cam_dir / f"chunk-{tch:03d}/file-{tfi:03d}.mp4"
                    seg_shas[f"videos/{out_cam}/chunk-{tch:03d}/file-{tfi:03d}.mp4"] = dataset_seal.compute_file_sha256(seg_p)
                    staged_pairs.append((seg_p, dst_mp4))

                _commit_staged_outs(staged_pairs)
                return seg_shas
            except Exception:
                return None
            finally:
                shutil.rmtree(stage_dir, ignore_errors=True)

        def _exec_split_plan(plan: dict[str, Any]) -> dict[str, Any]:
            cam = plan["cam"]
            out_cam = plan["out_cam"]
            dst_cam_dir = cam if in_place else out_cam
            old_ch = plan["old_ch"]
            old_fi = plan["old_fi"]
            sub_parts = plan["sub_parts"]
            sub_targets = plan["sub_targets"]
            src_mp4 = src_vids_root / cam / f"chunk-{old_ch:03d}/file-{old_fi:03d}.mp4"
            st = probe_video_clock(src_mp4)

            fast_shas = _try_fast_segment_split(src_mp4, st, sub_parts, sub_targets, cam, out_cam, old_ch, old_fi)
            if fast_shas is not None:
                plan["split_shas"] = fast_shas
                return plan

            w = int(st["width"]) - (int(st["width"]) % 2)
            h = int(st["height"]) - (int(st["height"]) % 2)
            frame_bytes = w * h * 3 // 2
            total_expected_all = sum(sum(sl) for _, sl in sub_parts)
            src_nf = int(st.get("nb_frames") or 0)
            scale_part = f"scale={w}:{h}," if (w != int(st["width"]) or h != int(st["height"])) else ""
            if src_nf > 0 and src_nf < total_expected_all:
                vf_dec = f"{scale_part}format=yuv420p,tpad=stop_mode=clone:stop={total_expected_all - src_nf},trim=start_frame=0:end_frame={total_expected_all}"
            elif src_nf > total_expected_all:
                vf_dec = f"{scale_part}format=yuv420p,trim=start_frame=0:end_frame={total_expected_all}"
            else:
                vf_dec = f"{scale_part}format=yuv420p"
            dec_cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-threads", str(max(2, opts.ffmpeg_threads)),
                "-i", str(src_mp4), "-an", "-sn", "-dn",
                "-vf", vf_dec,
                "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1",
            ]
            dec = subprocess.Popen(dec_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            assert dec.stdout is not None
            use_tmp = opts.work_tmp is not None or _can_stage_in_tmp()
            tmp_stage_dir = (
                ((opts.work_tmp or Path("/tmp")) / f"adapt_v3_pipe_{os.getpid()}_{threading.get_ident()}_{old_ch}_{old_fi}")
                if use_tmp
                else None
            )
            if tmp_stage_dir is not None:
                tmp_stage_dir.mkdir(parents=True, exist_ok=True)
            staged_outs: list[tuple[Path, Path]] = []
            split_shas: dict[str, str] = {}
            try:
                for p_idx, ((sub_rows, sub_lens), (tch, tfi)) in enumerate(zip(sub_parts, sub_targets)):
                    sub_total = sum(sub_lens)
                    need_bytes = sub_total * frame_bytes
                    dst_mp4 = dst_vids_root / dst_cam_dir / f"chunk-{tch:03d}/file-{tfi:03d}.mp4"
                    dst_mp4.parent.mkdir(parents=True, exist_ok=True)
                    tmp_mp4 = (
                        (tmp_stage_dir / f"p{p_idx:03d}.mp4")
                        if tmp_stage_dir is not None
                        else dst_mp4.with_name(f".split_{dst_mp4.stem}_{os.getpid()}_{threading.get_ident()}_p{p_idx}.mp4")
                    )
                    enc_codec_args, enc_env = nvenc.build_h264_enc_args(
                        gop, fps_str, opts.ffmpeg_threads, nvenc.enabled, nvenc_preset="p1", x264_crf="23",
                    )
                    enc_cmd = [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{w}x{h}", "-r", fps_str,
                        "-i", "pipe:0",
                        *enc_codec_args,
                        str(tmp_mp4),
                    ]
                    if nvenc.enabled:
                        nvenc.sem.acquire()
                    try:
                        enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE, env=enc_env)
                        assert enc.stdin is not None
                        written = 0
                        while written < need_bytes:
                            chunk = dec.stdout.read(min(4 * 1024 * 1024, need_bytes - written))
                            if not chunk:
                                break
                            enc.stdin.write(chunk)
                            written += len(chunk)
                        enc.stdin.close()
                        e_err = enc.stderr.read().decode("utf-8", "replace") if enc.stderr else ""
                        erc = enc.wait()
                    finally:
                        if nvenc.enabled:
                            nvenc.sem.release()
                    if erc != 0 or written != need_bytes:
                        raise RuntimeError(f"Split encode failed {src_mp4}->{dst_mp4}: erc={erc} written={written}/{need_bytes} {e_err}")
                    ivls: list[tuple[float, float]] = []
                    cf = 0
                    for el in sub_lens:
                        ivls.append((cf / float(fps), (cf + el) / float(fps)))
                        cf += el
                    verify_mp4_torchcodec(tmp_mp4, ivls, fps, sub_total)
                    split_shas[f"videos/{out_cam}/chunk-{tch:03d}/file-{tfi:03d}.mp4"] = dataset_seal.compute_file_sha256(tmp_mp4)
                    staged_outs.append((tmp_mp4, dst_mp4))
                while dec.stdout.read(1024 * 1024):
                    pass
                dec.wait()
                _commit_staged_outs(staged_outs)
            except Exception:
                with suppress(Exception):
                    dec.kill()
                    dec.wait()
                for tmp_mp4, _ in staged_outs:
                    with suppress(OSError):
                        tmp_mp4.unlink()
                raise
            finally:
                if tmp_stage_dir is not None:
                    shutil.rmtree(tmp_stage_dir, ignore_errors=True)
            plan["split_shas"] = split_shas
            return plan

        done_cnt = 0
        with ThreadPoolExecutor(max_workers=split_workers) as pool:
            futs = [pool.submit(_exec_split_plan, pl) for pl in all_plans]
            for fut in as_completed(futs):
                plan = fut.result()
                oc = plan["out_cam"]
                written_mp4_sha256.update(plan.get("split_shas") or {})
                for (sub_rows, sub_lens), (tch, tfi) in zip(plan["sub_parts"], plan["sub_targets"]):
                    cf = 0
                    for ri, el in zip(sub_rows, sub_lens):
                        t0 = cf / float(fps)
                        t1 = (cf + el) / float(fps)
                        cf += el
                        ep_df2.at[ri, f"videos/{oc}/chunk_index"] = tch
                        ep_df2.at[ri, f"videos/{oc}/file_index"] = tfi
                        ep_df2.at[ri, f"videos/{oc}/from_timestamp"] = float(t0)
                        ep_df2.at[ri, f"videos/{oc}/to_timestamp"] = float(t1)
                split_shards_n += 1
                done_cnt += 1
                if done_cnt % 25 == 0 or done_cnt == len(all_plans):
                    print(f"  [v3 split-long-shards] progress {done_cnt}/{len(all_plans)} shards", flush=True)

        if split_shards_n > 0:
            if dst_ep_meta_dir.exists():
                shutil.rmtree(dst_ep_meta_dir)
            ep_df2["meta/episodes/chunk_index"] = np.zeros(len(ep_df2), dtype=np.int64)
            ep_df2["meta/episodes/file_index"] = np.zeros(len(ep_df2), dtype=np.int64)
            atomic_write_parquet(dst_ep_meta_dir / "chunk-000/file-000.parquet", ep_df2)
            for src_cam in per_cam_split_plans:
                oc = out_cam_for(src_cam)
                if isinstance(feats.get(oc), dict):
                    vinfo = dict(feats[oc].get("info") or {})
                    vinfo["video.codec"] = "h264"
                    vinfo["video.pix_fmt"] = "yuv420p"
                    feats[oc]["info"] = vinfo

    _apply_inplace_cam_renames()
    modified_src_cams = {c for c, lst in reencoded_by_cam.items() if lst} | set(per_cam_split_plans.keys())
    _finalize_v3_stats(modified_src_cams=modified_src_cams)

    info["features"] = feats
    atomic_write_json(dst_meta_dir / "info.json", info)
    ep_mapping = _build_v3_episode_mapping()

    return {
        "adapted_at": dt.datetime.now().astimezone().isoformat(),
        "mode": "in_place" if in_place else "output",
        "meta_only": False,
        "source_version": "v3.0",
        "codebase_version": "v3.0",
        "robot_type": info.get("robot_type") or src_dir.name,
        "fps": fps,
        "total_episodes": int(info.get("total_episodes", 0)),
        "total_frames": int(info.get("total_frames", 0)),
        "total_tasks": int(info.get("total_tasks", 0)),
        "cameras": out_cams,
        "fixed_parquets": fixed_pq_n,
        "reencoded_mp4s": reencoded_n,
        "split_shards": split_shards_n,
        "dropped_orphans": len(orphan_dropped_records),
        "dropped_episodes": len(explicitly_dropped_records),
        "episode_mapping": ep_mapping,
        "adjusted_episodes": adjusted_episodes,
        "max_frame_delta": max_frame_delta,
        "_written_mp4_sha256": written_mp4_sha256,
        "_untouched_mp4_rels": untouched_mp4_rels,
    }


# ----------------------------- Orchestration & CLI ----------------------------- #


def can_reuse_output(
    src_dir: Path,
    dst_dir: Path,
    *,
    in_place: bool,
    opts: NormalizeOptions,
) -> tuple[bool, dict[str, Any] | None, str]:
    """Verify whether existing normalized output can be safely reused (Contract C6).

    Requires ALL of:
      - `not opts.force`
      - `.lingbot_adapted.json` and `.dataset_seal.json` present
      - `tool_version == TOOL_VERSION`
      - `effective_options_digest == compute_effective_options_digest(opts)`
      - non-in-place: live `source_F == marker["source_F"]`
      - live target directory passes `dataset_seal.verify_dataset_seal(dst_dir)` with `F == marker["output_F"]`
    """
    if opts.force:
        return False, None, "--force"
    marker_p = dst_dir / ADAPTED_MARKER
    seal_p = dst_dir / SEAL_FILENAME
    if not marker_p.is_file():
        return False, None, "missing .lingbot_adapted.json"
    if not seal_p.is_file():
        return False, None, "missing .dataset_seal.json"

    try:
        marker = json.loads(marker_p.read_text(encoding="utf-8"))
    except Exception as exc:
        return False, None, f"unreadable .lingbot_adapted.json: {exc}"
    if not isinstance(marker, dict):
        return False, None, "invalid .lingbot_adapted.json"

    if marker.get("tool_version") != TOOL_VERSION:
        return False, None, f"tool_version mismatch ({marker.get('tool_version')!r} != {TOOL_VERSION!r})"

    cur_opts_digest = compute_effective_options_digest(opts)
    if marker.get("effective_options_digest") != cur_opts_digest:
        return False, None, "effective_options_digest mismatch"

    saved_out_F = marker.get("output_F")
    if not isinstance(saved_out_F, str) or not _HEX64_RE.match(saved_out_F):
        return False, None, "missing/invalid output_F in .lingbot_adapted.json"

    if not in_place:
        saved_src_F = marker.get("source_F")
        if not isinstance(saved_src_F, str) or not _HEX64_RE.match(saved_src_F):
            return False, None, "missing/invalid source_F in .lingbot_adapted.json"
        try:
            cur_src_F, _ = compute_source_fingerprint(
                src_dir,
                expected_fingerprint=saved_src_F,
                workers=min(8, opts.workers),
            )
        except Exception as exc:
            return False, None, f"source fingerprint check failed: {exc}"
        if cur_src_F != saved_src_F:
            return False, None, f"source_F changed ({cur_src_F[:12]} != {saved_src_F[:12]})"

    try:
        verified = dataset_seal.verify_dataset_seal(dst_dir, workers=min(8, opts.workers))
    except dataset_seal.SealError as exc:
        return False, None, f"output seal verification failed: {exc}"

    if verified["F"] != saved_out_F:
        return False, None, f"output_F mismatch (disk={verified['F'][:12]} != marker={saved_out_F[:12]})"

    return True, marker, "ok"


def _clean_stale_output_dir(dst_dir: Path) -> None:
    """Remove artifacts from a prior completed normalization in non-in-place `--output` mode before re-running."""
    for sub in ("data", "videos", "meta"):
        p = dst_dir / sub
        if p.exists():
            shutil.rmtree(p)
    for fn in (ADAPTED_MARKER, SEAL_FILENAME):
        fp = dst_dir / fn
        if fp.exists():
            with suppress(OSError):
                fp.unlink()


def normalize_one_dataset(
    src_dir: Path,
    dst_dir: Path,
    *,
    in_place: bool,
    opts: NormalizeOptions,
    nvenc: NvencPool,
    preflight_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
    src_dir = src_dir.resolve()
    dst_dir = dst_dir.resolve()

    reusable, cached_marker, reuse_reason = can_reuse_output(src_dir, dst_dir, in_place=in_place, opts=opts)
    if reusable and cached_marker is not None:
        print(
            f"[SKIP] Already normalized (verified F={cached_marker['output_F'][:12]}): {dst_dir}",
            flush=True,
        )
        return cached_marker
    if (dst_dir / ADAPTED_MARKER).is_file() and not opts.force:
        print(f"[RE-RUN] Reuse invalidated for {dst_dir}: {reuse_reason}", flush=True)

    rep_pre = preflight_report or inspect_dataset(
        src_dir,
        drop_cameras=opts.drop_cameras,
        recipe=opts.recipe,
        max_orphan_ratio=opts.max_orphan_ratio,
        drop_orphans=opts.drop_orphans,
    )
    if not rep_pre["preflight_ok"]:
        raise RuntimeError(
            f"Preflight blocked normalization of {src_dir}:\n  - " + "\n  - ".join(rep_pre["preflight_errors"])
        )

    if opts.meta_only and not rep_pre["is_v3"]:
        raise RuntimeError(
            f"--meta-only is only supported for LeRobot v3.0 datasets (source {src_dir} is {rep_pre['codebase_version']})"
        )
    if opts.meta_only and rep_pre.get("tier1_adjustments"):
        raise RuntimeError(
            f"--meta-only cannot perform Tier-1 video tail frame adjustments "
            f"(found {len(rep_pre['tier1_adjustments'])} adjustment(s), max_frame_delta={rep_pre.get('max_frame_delta', 0)})"
        )

    # Compute source_F & harvest any prior trusted video SHA-256 digests BEFORE mutating anything!
    expected_fp = opts.recipe.drop_episodes.source_fingerprint if opts.recipe.drop_episodes is not None else None
    source_F, prior_vid_sha256 = compute_source_fingerprint(
        src_dir,
        expected_fingerprint=expected_fp,
        workers=min(8, opts.workers),
    )

    if not in_place and ((dst_dir / ADAPTED_MARKER).is_file() or (dst_dir / SEAL_FILENAME).is_file()):
        _clean_stale_output_dir(dst_dir)

    t0 = time.monotonic()
    mode_tag = "IN-PLACE" if in_place else f"OUTPUT -> {dst_dir}"
    if opts.meta_only:
        mode_tag += " (meta-only)"
    print(f"[NORMALIZE] {src_dir} ({rep_pre['codebase_version']}) [{mode_tag}] ...", flush=True)

    if rep_pre["is_v3"]:
        rep = adapt_v3(
            src_dir,
            dst_dir,
            in_place=in_place,
            opts=opts,
            nvenc=nvenc,
            prior_vid_sha256=prior_vid_sha256,
        )
    else:
        rep = adapt_v2_to_v3(
            src_dir,
            dst_dir,
            in_place=in_place,
            opts=opts,
            nvenc=nvenc,
            tier1_adjustments=rep_pre.get("tier1_adjustments"),
        )

    written_mp4_sha256: dict[str, str] = rep.pop("_written_mp4_sha256", {}) or {}
    untouched_mp4_rels: set[str] = rep.pop("_untouched_mp4_rels", set()) or set()

    # Compute output seal (strictly cross-checking counts & file tree) BEFORE finalizing .lingbot_adapted.json
    # Because .lingbot_adapted.json is excluded from F, output_F is invariant after writing .lingbot_adapted.json.
    seal_data = dataset_seal.compute_dataset_seal(
        dst_dir,
        known_sha256=written_mp4_sha256,
        size_only_paths=untouched_mp4_rels,
        strict_counts=True,
        workers=min(8, opts.workers),
    )
    output_F = str(seal_data["F"])

    rep["tool_version"] = TOOL_VERSION
    rep["source_F"] = source_F
    rep["effective_options_digest"] = compute_effective_options_digest(opts)
    rep["output_F"] = output_F
    rep["adjusted_episodes"] = rep.get("adjusted_episodes") or []
    rep["max_frame_delta"] = int(rep.get("max_frame_delta") or 0)
    rep["elapsed_s"] = round(time.monotonic() - t0, 1)

    marker = dst_dir / ADAPTED_MARKER
    atomic_write_json(marker, rep)

    # Update .lingbot_adapted.json entry in seal_data (F unchanged) and write .dataset_seal.json atomically
    seal_data = dataset_seal.update_seal_non_identity_entry(seal_data, dst_dir, ADAPTED_MARKER)
    dataset_seal.write_dataset_seal(dst_dir, seal_data=seal_data)

    print(
        f"[DONE]      {dst_dir.name}: {rep['source_version']} -> v3.0 | eps={rep['total_episodes']} "
        f"frames={rep['total_frames']} cams={len(rep['cameras'])} "
        f"max_delta={rep['max_frame_delta']} F={output_F[:12]} ({rep['elapsed_s']}s)",
        flush=True,
    )
    return rep


def _cmd_inspect(args: argparse.Namespace) -> int:
    try:
        recipe = load_recipe(args.recipe)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    drop_cams = parse_camera_args(args.drop_cameras)
    targets = discover_dataset_roots(args.input_path)
    if not targets:
        print(f"ERROR: No LeRobot dataset roots found under {args.input_path}", file=sys.stderr)
        return 2

    reports = [
        inspect_dataset(
            t,
            drop_cameras=drop_cams,
            recipe=recipe,
            max_orphan_ratio=args.max_orphan_ratio,
            drop_orphans=args.drop_orphans,
        )
        for t in targets
    ]
    if args.json:
        print(json.dumps(reports[0] if len(reports) == 1 else reports, ensure_ascii=False, indent=2))
    else:
        for rep in reports:
            print(format_inspect_report(rep), flush=True)

    if args.strict and any(not r["preflight_ok"] for r in reports):
        return 1
    return 0


def _cmd_normalize(args: argparse.Namespace) -> int:
    try:
        recipe = load_recipe(args.recipe)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    drop_cams = parse_camera_args(args.drop_cameras)
    in_place = bool(args.in_place)
    src_root = args.input_path.resolve()
    out_root = src_root if in_place else args.output.resolve()

    if not in_place and out_root == src_root:
        print("ERROR: --output cannot equal input_path; pass --in-place explicitly to modify in-place.", file=sys.stderr)
        return 2
    if not in_place and src_root in out_root.parents:
        print("ERROR: --output cannot be inside input_path.", file=sys.stderr)
        return 2

    targets = discover_dataset_roots(src_root)
    if not targets:
        print(f"ERROR: No LeRobot dataset roots found under {src_root}", file=sys.stderr)
        return 2

    opts = NormalizeOptions(
        workers=max(1, args.workers),
        ffmpeg_threads=max(1, args.ffmpeg_threads),
        shard_episodes=max(1, args.shard_episodes),
        v3_mp4_workers=max(0, args.v3_mp4_workers),
        v3_split_workers=max(0, args.v3_split_workers),
        gpus="none" if args.meta_only else args.gpus,
        meta_only=bool(args.meta_only),
        drop_orphans=bool(args.drop_orphans),
        max_orphan_ratio=float(args.max_orphan_ratio),
        drop_cameras=drop_cams,
        recipe=recipe,
        work_tmp=args.work_tmp.resolve() if args.work_tmp else None,
        force=bool(args.force),
    )
    nvenc = NvencPool(() if opts.meta_only else resolve_nvenc_gpus(opts.gpus))

    # Mandatory read-only preflight across ALL non-reusable targets BEFORE modifying/deleting anything!
    preflight_by_target: dict[Path, dict[str, Any]] = {}
    reusable_targets: dict[Path, dict[str, Any]] = {}
    blocked: list[dict[str, Any]] = []
    for t in targets:
        if not in_place:
            dst_t = out_root if t == src_root else (out_root / t.relative_to(src_root))
        else:
            dst_t = t
        reusable, cached_marker, _ = can_reuse_output(t, dst_t, in_place=in_place, opts=opts)
        if reusable and cached_marker is not None:
            reusable_targets[t] = cached_marker
            continue
        rep_pre = inspect_dataset(
            t,
            drop_cameras=opts.drop_cameras,
            recipe=opts.recipe,
            max_orphan_ratio=opts.max_orphan_ratio,
            drop_orphans=opts.drop_orphans,
        )
        preflight_by_target[t] = rep_pre
        if not rep_pre["preflight_ok"]:
            blocked.append(rep_pre)
        elif opts.meta_only and not rep_pre["is_v3"]:
            rep_pre["preflight_ok"] = False
            rep_pre["preflight_errors"].append(
                f"--meta-only is only supported for LeRobot v3.0 datasets (source is {rep_pre['codebase_version']})"
            )
            blocked.append(rep_pre)
        elif opts.meta_only and rep_pre.get("tier1_adjustments"):
            rep_pre["preflight_ok"] = False
            rep_pre["preflight_errors"].append(
                f"--meta-only cannot perform Tier-1 video tail frame adjustments "
                f"(found {len(rep_pre['tier1_adjustments'])} adjustment(s), max_frame_delta={rep_pre.get('max_frame_delta', 0)})"
            )
            blocked.append(rep_pre)

    if blocked:
        print(
            f"ERROR: Preflight check blocked {len(blocked)}/{len(targets)} dataset(s); "
            f"source directory left completely untouched:",
            file=sys.stderr,
        )
        for rep in blocked:
            print(format_inspect_report(rep), file=sys.stderr)
        return 1

    if not in_place:
        out_root.mkdir(parents=True, exist_ok=True)
        copy_download_receipt(src_root, out_root)

    for t in targets:
        dst_t = t if in_place else (out_root if t == src_root else (out_root / t.relative_to(src_root)))
        if t in reusable_targets:
            print(
                f"[SKIP] Already normalized (verified F={reusable_targets[t]['output_F'][:12]}): {dst_t}",
                flush=True,
            )
            continue
        normalize_one_dataset(
            t,
            dst_t,
            in_place=in_place,
            opts=opts,
            nvenc=nvenc,
            preflight_report=preflight_by_target.get(t),
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="lerobot_lingbot_adapters",
        description="Universal LeRobot v2/v3 -> LingBot v3.0 inspector and normalizer",
    )
    sub = ap.add_subparsers(dest="command", required=True)

    p_ins = sub.add_parser("inspect", help="Read-only preflight inspection of a LeRobot v2/v3 dataset or container")
    p_ins.add_argument("input_path", type=Path, help="LeRobot dataset directory (or parent container directory)")
    p_ins.add_argument("--drop-cameras", nargs="*", default=[], help="Cameras to ignore during inspection")
    p_ins.add_argument("--recipe", type=Path, default=None, help="Optional lightweight TOML recipe file")
    p_ins.add_argument("--drop-orphans", action="store_true", help="Evaluate preflight with orphan dropping enabled")
    p_ins.add_argument("--max-orphan-ratio", type=float, default=DEFAULT_MAX_ORPHAN_RATIO, help="Max allowed orphan ratio (default 0.05)")
    p_ins.add_argument("--strict", action="store_true", help="Exit non-zero if preflight gate fails")
    p_ins.add_argument("--json", action="store_true", help="Print machine-readable JSON report")
    p_ins.set_defaults(func=_cmd_inspect)

    p_norm = sub.add_parser("normalize", help="Normalize LeRobot v2/v3 dataset(s) into LingBot-VLA 2.0 compatible v3.0")
    p_norm.add_argument("input_path", type=Path, help="Source LeRobot dataset directory (or container directory)")
    dest_grp = p_norm.add_mutually_exclusive_group(required=True)
    dest_grp.add_argument("-o", "--output", type=Path, help="Destination directory (default non-destructive mode)")
    dest_grp.add_argument("--in-place", action="store_true", help="Modify in-place after passing full read-only preflight")
    p_norm.add_argument("--meta-only", action="store_true", help="v3.0 only: fix metadata & parquets on CPU without touching videos")
    p_norm.add_argument("--workers", type=int, default=6, help="Concurrent shard/parquet worker threads (default 6)")
    p_norm.add_argument("--ffmpeg-threads", type=int, default=2, help="Per-ffmpeg CPU thread count (default 2)")
    p_norm.add_argument("--shard-episodes", type=int, default=40, help="Max episodes per v2->v3 shard (default 40)")
    p_norm.add_argument("--v3-mp4-workers", type=int, default=0, help="Override v3 Step-4 MP4 worker count (0=auto)")
    p_norm.add_argument("--v3-split-workers", type=int, default=0, help="Override v3 Step-5 split worker count (0=auto)")
    p_norm.add_argument("--gpus", default="auto", help="NVENC GPUs: 'auto' (respect CUDA_VISIBLE_DEVICES), 'none' (CPU), or '0,1'")
    p_norm.add_argument("--drop-cameras", nargs="*", default=[], help="Camera feature names to drop (space or comma separated)")
    p_norm.add_argument("--recipe", type=Path, default=None, help="Optional lightweight TOML recipe file")
    p_norm.add_argument("--drop-orphans", action="store_true", help="Drop episodes with missing parquet/video up to --max-orphan-ratio")
    p_norm.add_argument("--max-orphan-ratio", type=float, default=DEFAULT_MAX_ORPHAN_RATIO, help="Max orphan drop ratio (default 0.05)")
    p_norm.add_argument("--work-tmp", type=Path, default=None, help="Local scratch directory for temporary encodes")
    p_norm.add_argument("--force", action="store_true", help="Ignore existing .lingbot_adapted.json marker and re-run")
    p_norm.set_defaults(func=_cmd_normalize)

    return ap


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())

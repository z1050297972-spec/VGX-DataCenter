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

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import pyarrow as pa  # noqa: E402
import pyarrow.parquet as pq  # noqa: E402
from torchcodec.decoders import VideoDecoder  # noqa: E402

try:
    import av  # type: ignore  # noqa: E402
except Exception:
    av = None

TIMESCALE = 30000
MAX_SHARD_DURATION_S = 600.0
LONG_SHARD_SPLIT_THRESHOLD_S = 900.0
DEFAULT_MAX_ORPHAN_RATIO = 0.05
V3_NVENC_MIN_BYTES = 5 * 1024 * 1024  # <5 MiB short MP4s run faster on CPU libx264
V3_TMP_STAGE_MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024  # Stage faststart in /tmp when >=2 GiB free
BOOKKEEPING_COLS = ("timestamp", "frame_index", "episode_index", "index", "task_index")
RECEIPT_FILENAME = ".download_receipt.json"
ADAPTED_MARKER = ".lingbot_adapted.json"
IGNORED_STAGE_DIRS = frozenset({".v30_stage", ".incoming", ".rdp-staging"})
_NON_TASK_MARKERS = frozenset({
    "valid", "invalid", "true", "false", "none", "null", "nan", "n/a", "na", "unknown",
})
_RECIPE_KEYS = frozenset({
    "keep_cameras",
    "drop_cameras",
    "drop_columns",
    "default_task",
    "override_task",
    "robot_type",
    "max_orphan_ratio",
    "drop_orphans",
})


@dataclass(frozen=True)
class RecipeConfig:
    keep_cameras: tuple[str, ...] = ()
    drop_cameras: tuple[str, ...] = ()
    drop_columns: tuple[str, ...] = ()
    default_task: str = ""
    override_task: str = ""
    robot_type: str = ""
    max_orphan_ratio: float | None = None
    drop_orphans: bool | None = None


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

    max_ratio = data.get("max_orphan_ratio")
    if max_ratio is not None:
        if isinstance(max_ratio, bool) or not isinstance(max_ratio, (int, float)) or not (0.0 <= float(max_ratio) <= 1.0):
            raise ValueError("Recipe key 'max_orphan_ratio' must be a float in [0.0, 1.0]")
        max_ratio = float(max_ratio)

    drop_orphans = data.get("drop_orphans")
    if drop_orphans is not None and not isinstance(drop_orphans, bool):
        raise ValueError("Recipe key 'drop_orphans' must be a bool")

    return RecipeConfig(
        keep_cameras=_str_tuple("keep_cameras"),
        drop_cameras=_str_tuple("drop_cameras"),
        drop_columns=_str_tuple("drop_columns"),
        default_task=str(data.get("default_task") or "").strip(),
        override_task=str(data.get("override_task") or "").strip(),
        robot_type=str(data.get("robot_type") or "").strip(),
        max_orphan_ratio=max_ratio,
        drop_orphans=drop_orphans,
    )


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


def ffprobe_stream(mp4: Path) -> dict[str, Any]:
    out = subprocess.check_output(
        [
            "ffprobe", "-v", "error", "-select_streams", "v:0",
            "-show_entries",
            "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,nb_frames,duration,has_b_frames,pix_fmt,time_base",
            "-of", "json", str(mp4),
        ],
        stderr=subprocess.PIPE,
    ).decode("utf-8")
    streams = json.loads(out).get("streams", [])
    assert streams, f"No video stream in {mp4}"
    return streams[0]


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
            if nf == elen and int(st.get("width", 0)) == w and int(st.get("height", 0)) == h:
                vf = "format=yuv420p"
            elif nf == elen:
                vf = f"scale={w}:{h},format=yuv420p"
            else:
                pad_n = max(5, elen - nf + 5)
                vf = f"fps={fps_str},scale={w}:{h},format=yuv420p,tpad=stop_mode=clone:stop={pad_n},trim=start_frame=0:end_frame={elen},setpts=N/({fps_str}*TB)"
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
) -> tuple[list[tuple[float, float]], int, int]:
    total_expected = sum(expected_lengths)
    work_tmp.mkdir(parents=True, exist_ok=True)
    local_out = work_tmp / f"{dst_mp4.stem}_{os.getpid()}_{id(src_mp4s)}.mp4"
    concat_txt = work_tmp / f"{dst_mp4.stem}_{os.getpid()}_{id(src_mp4s)}.txt"

    src_meta = [probe_video_stream(sp) for sp in src_mp4s]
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

        dst_mp4.parent.mkdir(parents=True, exist_ok=True)
        part = dst_mp4.with_name(dst_mp4.name + ".part")
        shutil.copy2(local_out, part)
        os.replace(part, dst_mp4)
        return intervals, w, h
    finally:
        with suppress(OSError):
            concat_txt.unlink()
        with suppress(OSError):
            local_out.unlink()


# ----------------------------- Stats, Tasks & Schema ----------------------------- #


def compute_basic_stats(arr: np.ndarray) -> dict[str, Any]:
    a = np.asarray(arr, dtype=np.float64)
    if a.ndim == 1:
        a = a[:, None]
    return {
        "min": a.min(axis=0).tolist(),
        "max": a.max(axis=0).tolist(),
        "mean": a.mean(axis=0).tolist(),
        "std": a.std(axis=0).tolist(),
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
    """Strictly read-only inspection of one LeRobot v2/v3 dataset directory."""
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

    fatal_errors: list[str] = []
    if fps <= 0:
        fatal_errors.append(f"Invalid fps in info.json: {fps}")

    if is_v3:
        kept_cams = discover_v3_cameras_on_disk(ds_dir, info, drop_cameras=drop_cameras, recipe=recipe)
    else:
        kept_cams = discover_v2_cameras_on_disk(ds_dir, info, drop_cameras=drop_cameras, recipe=recipe)
    dropped_cams = [c for c in declared_video_cams if c not in kept_cams]
    if not kept_cams:
        fatal_errors.append("No kept RGB video cameras found on disk under videos/")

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
        if eps_jsonl.is_file():
            for ln in eps_jsonl.read_text(encoding="utf-8").splitlines():
                if not ln.strip():
                    continue
                e = json.loads(ln)
                ep_indices.append(int(e["episode_index"]))
                t_raw = e.get("tasks")
                vals = t_raw if isinstance(t_raw, list) else [t_raw]
                if not any(_meaningful_task_text(v) for v in vals):
                    blank_tasks_count += 1
        else:
            for pq_p in sorted((ds_dir / "data").glob("chunk-*/episode_*.parquet")):
                with suppress(ValueError):
                    ep_indices.append(int(pq_p.stem.split("_")[-1]))
        ep_indices = sorted(set(ep_indices))
        declared_eps = max(declared_eps, len(ep_indices))

        cam_all_found: dict[str, list[Path]] = {c: [] for c in kept_cams}
        for ep_idx in ep_indices:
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
            declared_eps = max(declared_eps, len(ep_df))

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
            for row_i, row in enumerate(ep_df.to_dict("records")):
                ep_idx = int(row.get("episode_index", row_i))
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

            for cam in kept_cams:
                c_col = f"videos/{cam}/chunk_index"
                f_col = f"videos/{cam}/file_index"
                t1_col = f"videos/{cam}/to_timestamp"
                if c_col in ep_df.columns and f_col in ep_df.columns and t1_col in ep_df.columns:
                    grp_max = ep_df.groupby([c_col, f_col])[t1_col].max()
                    long_shards_count += int((grp_max > LONG_SHARD_SPLIT_THRESHOLD_S).sum())

    shape1_list_cols: list[str] = []
    struct_cols: list[str] = []
    if first_pq is not None:
        shape1_list_cols, struct_cols = _detect_schema_issues(first_pq, feats)
        if not is_v3:
            sch = pq.read_schema(first_pq)
            drop_col_set = set(recipe.drop_columns)
            keep_num = [
                f.name for f in sch
                if f.name not in BOOKKEEPING_COLS
                and f.name not in drop_col_set
                and is_clean_numeric_column(f.type, feats.get(f.name))[0]
                and (
                    f.name.startswith("observation.state")
                    or f.name.startswith("state.")
                    or f.name == "action"
                    or f.name.startswith("action.")
                )
            ]
            if not any(c.startswith("observation.state") or c.startswith("state.") for c in keep_num):
                fatal_errors.append(f"No valid state column found in {first_pq.name}")
            if not any(c == "action" or c.startswith("action.") for c in keep_num):
                fatal_errors.append(f"No valid action column found in {first_pq.name}")
    else:
        fatal_errors.append("No readable data parquet found on disk")

    # Video codec / B-frame probe on sampled files per camera
    video_summary: dict[str, dict[str, Any]] = {}
    any_video_needs_transcode = False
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
        "has_download_receipt": (ds_dir / RECEIPT_FILENAME).is_file(),
        "already_adapted": (ds_dir / ADAPTED_MARKER).is_file(),
        "cameras_kept": kept_cams,
        "cameras_dropped": dropped_cams,
        "declared_episodes": declared_eps,
        "on_disk_episodes": on_disk_any,
        "complete_episodes": complete_eps,
        "partial_unfetched_episodes": partial_missing_eps,
        "orphan_count": orphan_count,
        "orphan_ratio": round(orphan_ratio, 6),
        "orphan_sample": [f"ep={e}({r})" for e, r in orphans[:10]],
        "blank_or_non_task_count": blank_tasks_count,
        "tasks_index_bug": tasks_index_bug,
        "shape1_list_cols": shape1_list_cols,
        "struct_or_non_numeric_cols": struct_cols,
        "long_shards_gt_900s": long_shards_count,
        "video_summary": video_summary,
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
        f"  Cameras (kept)  : {rep['cameras_kept']}"
        + (f" | dropped={rep['cameras_dropped']}" if rep["cameras_dropped"] else ""),
        f"  Pairing         : complete={rep['complete_episodes']}/{rep['on_disk_episodes']} on-disk "
        f"(declared={rep['declared_episodes']}, partial_unfetched={rep['partial_unfetched_episodes']}, "
        f"orphans={rep['orphan_count']} [{rep['orphan_ratio']:.2%}])",
    ]
    if rep["orphan_sample"]:
        lines.append(f"  Orphan Sample   : {', '.join(rep['orphan_sample'])}")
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
        f"  Receipt/Adapted : download_receipt={rep['has_download_receipt']} | adapted_marker={rep['already_adapted']}"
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
    dst_dir.mkdir(parents=True, exist_ok=True)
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
                    (stage_dir / f"videos/{cam}/chunk-{si_k // 1000:03d}/file-{si_k % 1000:03d}.mp4").is_file()
                    and (stage_dir / f"videos/{cam}/chunk-{si_k // 1000:03d}/file-{si_k % 1000:03d}.mp4").stat().st_size > 0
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

    sch: pa.Schema | None = None
    keep_numeric_cols: list[str] = []
    drop_col_set = set(opts.recipe.drop_columns)
    if first_pq is not None:
        sch = pq.read_schema(first_pq)
        for field in sch:
            name = field.name
            if name in BOOKKEEPING_COLS or name in drop_col_set or name in (
                "next.done", "next.reward", "next.success", "is_first", "is_last", "is_terminal"
            ):
                continue
            if any(bad in name.lower() for bad in ("depth", "mask", "ee_pose", "object_pose", "image", "video", "language", "prompt")):
                if not (name.startswith("observation.state") or name.startswith("state.") or name == "action" or name.startswith("action.")):
                    continue
            ok, _ = is_clean_numeric_column(field.type, info.get("features", {}).get(name))
            if ok and (
                name.startswith("observation.state")
                or name.startswith("state.")
                or name == "action"
                or name.startswith("action.")
            ):
                keep_numeric_cols.append(name)
        assert any(c.startswith("observation.state") or c.startswith("state.") for c in keep_numeric_cols), (
            f"No state col in {first_pq}: {sch.names}"
        )
        assert any(c == "action" or c.startswith("action.") for c in keep_numeric_cols), (
            f"No action col in {first_pq}: {sch.names}"
        )
    else:
        keep_numeric_cols = list(next(iter(existing_ckpts.values()))["actual_dims"].keys())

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
            mat = np.concatenate(col_bufs[col], axis=0).astype(np.float32, copy=False)
            mats_by_col[col] = mat
            if mat.ndim == 2 and mat.shape[1] > 1:
                d = mat.shape[1]
                actual_dims[col] = d
                pa_arrays[col] = pa.FixedSizeListArray.from_arrays(pa.array(mat.reshape(-1), type=pa.float32()), d)
            else:
                actual_dims[col] = 1
                pa_arrays[col] = pa.array(mat.reshape(-1), type=pa.float32())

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
        with ThreadPoolExecutor(max_workers=min(4, len(keep_cams))) as cam_pool:
            cam_futs = {
                cam_pool.submit(
                    concat_or_encode_shard_video,
                    old_vids[cam],
                    ep_lengths,
                    stage_dir / f"videos/{cam}/chunk-{si // 1000:03d}/file-{si % 1000:03d}.mp4",
                    work_tmp,
                    fps,
                    opts.ffmpeg_threads,
                    nvenc,
                ): cam
                for cam in keep_cams
            }
            for cfut in as_completed(cam_futs):
                cam = cam_futs[cfut]
                intervals, w, h = cfut.result()
                shard_cam_dims[cam] = [w, h]
                for rec, (t0, t1) in zip(ep_recs, intervals):
                    rec[f"videos/{cam}/chunk_index"] = si // 1000
                    rec[f"videos/{cam}/file_index"] = si % 1000
                    rec[f"videos/{cam}/from_timestamp"] = float(t0)
                    rec[f"videos/{cam}/to_timestamp"] = float(t1)

        res_data = {
            "shard_idx": si,
            "episodes": ep_recs,
            "total_frames": sum(ep_lengths),
            "actual_dims": actual_dims,
            "cam_dims": shard_cam_dims,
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

    ep_rows = [{k: v for k, v in e.items() if k != "ep_stats"} for e in all_eps]
    ep_df = pd.DataFrame(ep_rows)
    assert unique_tasks and all(isinstance(t, str) and t.strip() for t in unique_tasks), (
        f"Empty task instruction in unique_tasks: {unique_tasks}"
    )
    tasks_df = pd.DataFrame(
        {"task_index": np.arange(len(unique_tasks), dtype=np.int64)},
        index=pd.Index(unique_tasks),
    )
    all_out_numeric = list(actual_dims.keys())
    global_stats = aggregate_global_stats(all_eps, all_out_numeric)

    old_feats = info.get("features", {})
    new_features: dict[str, Any] = {}
    for col in all_out_numeric:
        d = int(actual_dims[col])
        ft = dict(old_feats.get(col) or {})
        ft["dtype"] = "float32"
        ft["shape"] = [d]
        if not ft.get("names"):
            ft["names"] = [f"dim_{i}" for i in range(d)]
        new_features[col] = ft
    for cam in keep_cams:
        w, h = cam_dims[cam]
        new_features[cam] = {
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
        "cameras": keep_cams,
        "numeric_cols": keep_numeric_cols,
        "dropped_orphans": len(dropped_orphans),
    }


# ----------------------------- v3.0 Normalizer ----------------------------- #


def adapt_v3(
    src_dir: Path,
    dst_dir: Path,
    *,
    in_place: bool,
    opts: NormalizeOptions,
    nvenc: NvencPool,
) -> dict[str, Any]:
    """Normalize a v3.0 dataset (in-place or into dst_dir; full or --meta-only)."""
    if in_place:
        normalize_root_meta_inplace(src_dir)
    src_meta_dir, _ = get_meta_dir(src_dir)
    dst_dir.mkdir(parents=True, exist_ok=True)
    dst_meta_dir = dst_dir / "meta"
    dst_meta_dir.mkdir(parents=True, exist_ok=True)
    if not in_place:
        copy_download_receipt(src_dir, dst_dir)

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

    # 1. Keep only RGB cameras on disk (filtered by --drop-cameras / recipe)
    src_vids_root = src_dir / "videos"
    dst_vids_root = dst_dir / "videos"
    existing_cams = discover_v3_cameras_on_disk(src_dir, info, drop_cameras=opts.drop_cameras, recipe=opts.recipe)
    assert existing_cams, f"No RGB video cameras found in v3.0 dataset {src_dir}"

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

    # 2b. Single-pass parallel load of meta/episodes (reused by Step 5)
    src_ep_meta_dir = src_meta_dir / "episodes"
    dst_ep_meta_dir = dst_meta_dir / "episodes"
    ep_meta_files = sorted(src_ep_meta_dir.glob("chunk-*/*.parquet")) if src_ep_meta_dir.is_dir() else []
    old_to_new_ep: dict[int, int] | None = None
    ep_global_offsets: dict[int, int] | None = None
    ep_df2: pd.DataFrame | None = None
    dropped_ep_count = 0

    if ep_meta_files:
        if len(ep_meta_files) > 1:
            with ThreadPoolExecutor(max_workers=io_workers) as pool:
                ep_dfs = list(pool.map(pd.read_parquet, ep_meta_files))
        else:
            ep_dfs = [pd.read_parquet(ep_meta_files[0])]
        ep_df_all = pd.concat(ep_dfs, ignore_index=True)
        orig_ep_n = len(ep_df_all)

        if "data/chunk_index" in ep_df_all.columns and "data/file_index" in ep_df_all.columns:
            existing_data_pairs: set[tuple[int, int]] = set()
            for dp in (src_dir / "data").glob("chunk-*/*.parquet"):
                if dp.stat().st_size <= 0:
                    continue
                with suppress(IndexError, ValueError):
                    existing_data_pairs.add((int(dp.parent.name.split("-")[1]), int(dp.stem.split("-")[1])))
            keep_mask = [
                (int(c), int(f)) in existing_data_pairs
                for c, f in zip(ep_df_all["data/chunk_index"], ep_df_all["data/file_index"])
            ]
            for cam in existing_cams:
                c_col = f"videos/{cam}/chunk_index"
                f_col = f"videos/{cam}/file_index"
                if c_col in ep_df_all.columns and f_col in ep_df_all.columns:
                    existing_vid_pairs: set[tuple[int, int]] = set()
                    for vp in (src_vids_root / cam).glob("chunk-*/*.mp4"):
                        if not _is_shard_mp4(vp) or vp.stat().st_size <= 0:
                            continue
                        with suppress(IndexError, ValueError):
                            existing_vid_pairs.add((int(vp.parent.name.split("-")[1]), int(vp.stem.split("-")[1])))
                    keep_mask = [
                        km and ((int(vc), int(vf)) in existing_vid_pairs)
                        for km, vc, vf in zip(keep_mask, ep_df_all[c_col], ep_df_all[f_col])
                    ]
            pruned_df = ep_df_all.loc[keep_mask].copy()
        else:
            pruned_df = ep_df_all.copy()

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
                rel_emf = emf.relative_to(src_ep_meta_dir)
                if not in_place or sub_drop or ep_tasks_fixed:
                    atomic_write_parquet(dst_ep_meta_dir / rel_emf, sub_df)
                    if sub_drop or ep_tasks_fixed:
                        any_ep_changed = True
                updated_ep_dfs.append(sub_df)
            ep_df2 = pd.concat(updated_ep_dfs, ignore_index=True) if any_ep_changed else ep_df_all

    # 3. Clean data parquets: drop missing/struct/recipe cols, flatten shape:[1] list cols, reindex if pruned
    src_pq_files = sorted((src_dir / "data").glob("chunk-*/*.parquet"))
    assert src_pq_files, f"No data parquets in {src_dir}"
    first_sch = pq.read_schema(src_pq_files[0])
    drop_cols: set[str] = set(opts.recipe.drop_columns)
    shape1_cols: dict[str, str] = {}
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

    def _fix_pq(src_p: Path) -> bool:
        rel_p = src_p.relative_to(src_dir)
        dst_p = dst_dir / rel_p
        sch = pq.read_schema(src_p)
        to_drop = [c for c in drop_cols if c in sch.names]
        to_flat = [
            c for c in shape1_cols
            if c in sch.names and c not in drop_cols and _is_list_arrow_type(sch.field(c).type)
        ]
        need_reindex = old_to_new_ep is not None and "episode_index" in sch.names
        need_override_task = bool(override_task) and "task_index" in sch.names
        if not to_drop and not to_flat and not need_reindex and not need_override_task:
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
            if name == "episode_index" and new_ep_arr_np is not None:
                cols.append(pa.array(new_ep_arr_np, type=pa.int64()))
                fields.append(pa.field(name, pa.int64()))
            elif name == "index" and new_idx_arr_np is not None:
                cols.append(pa.array(new_idx_arr_np, type=pa.int64()))
                fields.append(pa.field(name, pa.int64()))
            elif name == "task_index" and need_override_task:
                cols.append(pa.array(np.zeros(tbl.num_rows, dtype=np.int64), type=pa.int64()))
                fields.append(pa.field(name, pa.int64()))
            elif name in to_flat:
                dt_s = shape1_cols[name]
                tt = pa.int64() if "int" in dt_s else (pa.bool_() if dt_s == "bool" else pa.float32())
                flat = tbl[name].combine_chunks().flatten().cast(tt)
                assert len(flat) == tbl.num_rows, f"Cannot flatten non-unit list column {name} in {src_p}"
                cols.append(flat)
                fields.append(pa.field(name, tt))
            else:
                cols.append(tbl[name])
                fields.append(tbl.schema.field(name))
        atomic_write_parquet(dst_p, pa.Table.from_arrays(cols, schema=pa.schema(fields)))
        return True

    with ThreadPoolExecutor(max_workers=io_workers) as pool:
        fixed_pq_n = sum(1 for r in pool.map(_fix_pq, src_pq_files) if r)

    # Prune / copy meta/stats.json consistently with kept cameras & columns
    src_stats_json = src_meta_dir / "stats.json"
    dst_stats_json = dst_meta_dir / "stats.json"
    if src_stats_json.is_file():
        try:
            stats_obj = json.loads(src_stats_json.read_text(encoding="utf-8"))
            if isinstance(stats_obj, dict):
                dropped_vids = {
                    k for k, v in (info.get("features") or {}).items()
                    if isinstance(v, dict) and v.get("dtype") == "video" and k not in existing_cams
                }
                removed_keys = [k for k in list(stats_obj.keys()) if k in drop_cols or k in dropped_vids]
                for rk in removed_keys:
                    stats_obj.pop(rk, None)
                if not in_place or removed_keys:
                    atomic_write_json(dst_stats_json, stats_obj)
        except Exception:
            if not in_place:
                shutil.copy2(src_stats_json, dst_stats_json)

    # Short-circuit for --meta-only: never transcode or split videos
    reencoded_n = 0
    split_shards_n = 0
    if opts.meta_only:
        if not in_place:
            for cam in existing_cams:
                for sp in sorted((src_vids_root / cam).glob("chunk-*/*.mp4")):
                    if not _is_shard_mp4(sp):
                        continue
                    dp = dst_vids_root / cam / sp.relative_to(src_vids_root / cam)
                    dp.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(sp, dp)
        info["features"] = feats
        atomic_write_json(dst_meta_dir / "info.json", info)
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
            "cameras": existing_cams,
            "fixed_parquets": fixed_pq_n,
            "reencoded_mp4s": 0,
            "split_shards": 0,
            "dropped_orphans": dropped_ep_count,
        }

    # Pre-plan Step 5 long-shard splits (>900s) per camera so Step 4 skips them
    per_cam_split_plans: dict[str, list[dict[str, Any]]] = {}
    will_split_cam_shards: set[tuple[str, int, int]] = set()
    if ep_df2 is not None:
        max_sub_frames = max(1, int(MAX_SHARD_DURATION_S * fps))
        for cam in existing_cams:
            c_col = f"videos/{cam}/chunk_index"
            f_col = f"videos/{cam}/file_index"
            t0_col = f"videos/{cam}/from_timestamp"
            t1_col = f"videos/{cam}/to_timestamp"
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
                    "cam": cam,
                    "old_ch": old_ch,
                    "old_fi": old_fi,
                    "sub_parts": sub_parts,
                    "sub_targets": sub_targets,
                })
                will_split_cam_shards.add((cam, old_ch, old_fi))
            if cam_plans:
                per_cam_split_plans[cam] = cam_plans

    # 4. Probe MP4s; re-encode ONLY non-compliant files (<5 MiB CPU libx264, >=5 MiB NVENC)
    cam_src_files: dict[str, list[Path]] = {}
    for cam in existing_cams:
        if in_place:
            for stale in (dst_vids_root / cam).glob("chunk-*/*.bf0.tmp.mp4"):
                with suppress(OSError):
                    stale.unlink()
            for stale in (dst_vids_root / cam).glob("chunk-*/.split_*.mp4"):
                with suppress(OSError):
                    stale.unlink()
        cam_src_files[cam] = [p for p in sorted((src_vids_root / cam).glob("chunk-*/*.mp4")) if _is_shard_mp4(p)]

    mp4s = [p for cam in existing_cams for p in cam_src_files[cam]]
    skipped_n = 0

    def _mp4_in_split_plan(cam: str, p: Path) -> bool:
        try:
            m_ch = int(p.parent.name.split("-")[1])
            m_fi = int(p.stem.split("-")[1])
            return (cam, m_ch, m_fi) in will_split_cam_shards
        except (IndexError, ValueError):
            return False

    cam_native_ok: dict[str, bool] = {}
    cam_adapted_ok: dict[str, bool | None] = {cam: None for cam in existing_cams}
    cam_adapted_locks: dict[str, threading.Lock] = {cam: threading.Lock() for cam in existing_cams}
    for cam in existing_cams:
        non_split = [p for p in cam_src_files[cam] if not _mp4_in_split_plan(cam, p)]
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

    def _check_fix_mp4(src_mp4: Path) -> tuple[bool, str, Path]:
        cam = src_mp4.parent.parent.name
        dst_mp4 = dst_vids_root / cam / src_mp4.relative_to(src_vids_root / cam)
        if _mp4_in_split_plan(cam, src_mp4):
            return False, cam, dst_mp4
        st = probe_video_stream(src_mp4)
        if _matches_adapted_spec(st, fps):
            ok_v = cam_adapted_ok[cam]
            if ok_v is None:
                with cam_adapted_locks[cam]:
                    ok_v = cam_adapted_ok[cam]
                    if ok_v is None:
                        ok_v = _verify_sample_torchcodec(src_mp4, fps)
                        cam_adapted_ok[cam] = ok_v
            if ok_v:
                _copy_if_output(src_mp4, dst_mp4)
                return False, cam, dst_mp4
        if (
            cam_native_ok.get(cam, False)
            and st.get("codec_name") in ("h264", "av1")
            and int(st.get("has_b_frames", 1)) == 0
            and st.get("pix_fmt") == "yuv420p"
            and abs(parse_fps_frac(st.get("avg_frame_rate")) - fps) < 0.05
        ):
            _copy_if_output(src_mp4, dst_mp4)
            return False, cam, dst_mp4

        dst_mp4.parent.mkdir(parents=True, exist_ok=True)
        tmp_mp4 = dst_mp4.with_name(dst_mp4.name + ".bf0.tmp.mp4")
        file_size = src_mp4.stat().st_size
        encoded_ok = False
        try:
            if nvenc.enabled and file_size >= V3_NVENC_MIN_BYTES and nvenc.sem.acquire(blocking=False):
                try:
                    enc_args, enc_env = nvenc.build_h264_enc_args(gop_s4, fps_str_s4, 1, True, nvenc_preset="p1")
                    cmd_nv = [
                        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                        "-threads", "2", "-i", str(src_mp4), "-an", "-sn", "-dn",
                        *enc_args, str(tmp_mp4),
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
                    *enc_args, str(tmp_mp4),
                ]
                subprocess.run(cmd_cpu, check=True)
            st2 = probe_video_stream(tmp_mp4)
            assert st2.get("codec_name") == "h264", f"Bad codec after encode: {dst_mp4} {st2}"
            assert st2.get("pix_fmt") == "yuv420p", f"Bad pix_fmt after encode: {dst_mp4} {st2}"
            assert int(st2.get("has_b_frames", 1)) == 0, f"Still has B-frames: {dst_mp4} {st2}"
            assert st2.get("time_base") == f"1/{TIMESCALE}", f"Bad time_base after encode: {dst_mp4} {st2}"
            assert int(st2.get("nb_frames") or 0) > 0, f"Zero frames after encode: {dst_mp4} {st2}"
            os.replace(tmp_mp4, dst_mp4)
        except Exception:
            with suppress(OSError):
                tmp_mp4.unlink()
            raise
        return True, cam, dst_mp4

    s4_t0 = time.monotonic()
    reencoded_by_cam: dict[str, list[Path]] = {cam: [] for cam in existing_cams}
    dst_non_split_by_cam: dict[str, list[Path]] = {cam: [] for cam in existing_cams}
    with ThreadPoolExecutor(max_workers=mp4_workers) as pool:
        for did_enc, cam, dst_p in pool.map(_check_fix_mp4, mp4s):
            if not _mp4_in_split_plan(cam, dst_p):
                dst_non_split_by_cam[cam].append(dst_p)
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
        sample_p = dst_non_split_by_cam[cam][0] if dst_non_split_by_cam[cam] else None
        if sample_p is not None and isinstance(feats.get(cam), dict):
            st_final = probe_video_stream(sample_p)
            if st_final.get("codec_name") and st_final.get("pix_fmt"):
                vinfo = dict(feats[cam].get("info") or {})
                vinfo["video.codec"] = str(st_final["codec_name"])
                vinfo["video.pix_fmt"] = str(st_final["pix_fmt"])
                feats[cam]["info"] = vinfo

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
            old_ch: int,
            old_fi: int,
        ) -> bool:
            if not nvenc.enabled or len(sub_parts) < 2:
                return False
            src_w, src_h = int(st.get("width") or 0), int(st.get("height") or 0)
            if src_w <= 0 or src_h <= 0 or (src_w % 2) != 0 or (src_h % 2) != 0:
                return False
            total_expected_all = sum(sum(sl) for _, sl in sub_parts)
            src_nf = int(st.get("nb_frames") or 0)
            src_avg_fps = parse_fps_frac(st.get("avg_frame_rate"))
            if src_nf != total_expected_all or abs(src_avg_fps - fps) >= 0.05:
                return False

            use_tmp = _can_stage_in_tmp()
            stage_root = opts.work_tmp if opts.work_tmp is not None else Path("/tmp")
            stage_dir = (
                stage_root / f"adapt_v3_seg_{os.getpid()}_{threading.get_ident()}_{old_ch}_{old_fi}"
                if (opts.work_tmp is not None or use_tmp)
                else (dst_vids_root / cam / f".split_stage_{os.getpid()}_{threading.get_ident()}_{old_ch}_{old_fi}")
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
                    return False

                seg_files = sorted(stage_dir.glob("p*.mp4"))
                if len(seg_files) != len(sub_parts):
                    return False

                staged_pairs: list[tuple[Path, Path]] = []
                for seg_p, ((_, sub_lens), (tch, tfi)) in zip(seg_files, zip(sub_parts, sub_targets)):
                    sub_total = sum(sub_lens)
                    ivls: list[tuple[float, float]] = []
                    cf = 0
                    for el in sub_lens:
                        ivls.append((cf / float(fps), (cf + el) / float(fps)))
                        cf += el
                    verify_mp4_torchcodec(seg_p, ivls, fps, sub_total)
                    if probe_video_stream(seg_p).get("time_base") != f"1/{TIMESCALE}":
                        return False
                    dst_mp4 = dst_vids_root / cam / f"chunk-{tch:03d}/file-{tfi:03d}.mp4"
                    staged_pairs.append((seg_p, dst_mp4))

                _commit_staged_outs(staged_pairs)
                return True
            except Exception:
                return False
            finally:
                shutil.rmtree(stage_dir, ignore_errors=True)

        def _exec_split_plan(plan: dict[str, Any]) -> dict[str, Any]:
            cam = plan["cam"]
            old_ch = plan["old_ch"]
            old_fi = plan["old_fi"]
            sub_parts = plan["sub_parts"]
            sub_targets = plan["sub_targets"]
            src_mp4 = src_vids_root / cam / f"chunk-{old_ch:03d}/file-{old_fi:03d}.mp4"
            st = probe_video_stream(src_mp4)

            if _try_fast_segment_split(src_mp4, st, sub_parts, sub_targets, cam, old_ch, old_fi):
                return plan

            w = int(st["width"]) - (int(st["width"]) % 2)
            h = int(st["height"]) - (int(st["height"]) % 2)
            frame_bytes = w * h * 3 // 2
            dec_cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-threads", str(max(2, opts.ffmpeg_threads)),
                "-i", str(src_mp4), "-an", "-sn", "-dn",
                "-vf", f"scale={w}:{h},format=yuv420p" if (w != int(st["width"]) or h != int(st["height"])) else "format=yuv420p",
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
            try:
                for p_idx, ((sub_rows, sub_lens), (tch, tfi)) in enumerate(zip(sub_parts, sub_targets)):
                    sub_total = sum(sub_lens)
                    need_bytes = sub_total * frame_bytes
                    dst_mp4 = dst_vids_root / cam / f"chunk-{tch:03d}/file-{tfi:03d}.mp4"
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
            return plan

        done_cnt = 0
        with ThreadPoolExecutor(max_workers=split_workers) as pool:
            futs = [pool.submit(_exec_split_plan, pl) for pl in all_plans]
            for fut in as_completed(futs):
                plan = fut.result()
                cam = plan["cam"]
                for (sub_rows, sub_lens), (tch, tfi) in zip(plan["sub_parts"], plan["sub_targets"]):
                    cf = 0
                    for ri, el in zip(sub_rows, sub_lens):
                        t0 = cf / float(fps)
                        t1 = (cf + el) / float(fps)
                        cf += el
                        ep_df2.at[ri, f"videos/{cam}/chunk_index"] = tch
                        ep_df2.at[ri, f"videos/{cam}/file_index"] = tfi
                        ep_df2.at[ri, f"videos/{cam}/from_timestamp"] = float(t0)
                        ep_df2.at[ri, f"videos/{cam}/to_timestamp"] = float(t1)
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
            for cam in per_cam_split_plans:
                if isinstance(feats.get(cam), dict):
                    vinfo = dict(feats[cam].get("info") or {})
                    vinfo["video.codec"] = "h264"
                    vinfo["video.pix_fmt"] = "yuv420p"
                    feats[cam]["info"] = vinfo

    info["features"] = feats
    atomic_write_json(dst_meta_dir / "info.json", info)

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
        "cameras": existing_cams,
        "fixed_parquets": fixed_pq_n,
        "reencoded_mp4s": reencoded_n,
        "split_shards": split_shards_n,
        "dropped_orphans": dropped_ep_count,
    }


# ----------------------------- Orchestration & CLI ----------------------------- #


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
    marker = dst_dir / ADAPTED_MARKER
    if marker.is_file() and not opts.force:
        print(f"[SKIP] Already normalized: {dst_dir}", flush=True)
        return json.loads(marker.read_text(encoding="utf-8"))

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

    t0 = time.monotonic()
    mode_tag = "IN-PLACE" if in_place else f"OUTPUT -> {dst_dir}"
    if opts.meta_only:
        mode_tag += " (meta-only)"
    print(f"[NORMALIZE] {src_dir} ({rep_pre['codebase_version']}) [{mode_tag}] ...", flush=True)

    if rep_pre["is_v3"]:
        rep = adapt_v3(src_dir, dst_dir, in_place=in_place, opts=opts, nvenc=nvenc)
    else:
        rep = adapt_v2_to_v3(src_dir, dst_dir, in_place=in_place, opts=opts, nvenc=nvenc)

    rep["elapsed_s"] = round(time.monotonic() - t0, 1)
    atomic_write_json(marker, rep)
    print(
        f"[DONE]      {dst_dir.name}: {rep['source_version']} -> v3.0 | eps={rep['total_episodes']} "
        f"frames={rep['total_frames']} cams={len(rep['cameras'])} ({rep['elapsed_s']}s)",
        flush=True,
    )
    return rep


def _cmd_inspect(args: argparse.Namespace) -> int:
    recipe = load_recipe(args.recipe)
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
    recipe = load_recipe(args.recipe)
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

    # Mandatory read-only preflight across ALL targets BEFORE modifying/deleting anything!
    preflight_by_target: dict[Path, dict[str, Any]] = {}
    blocked: list[dict[str, Any]] = []
    for t in targets:
        if not in_place:
            dst_t = out_root if t == src_root else (out_root / t.relative_to(src_root))
        else:
            dst_t = t
        if (dst_t / ADAPTED_MARKER).is_file() and not opts.force:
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

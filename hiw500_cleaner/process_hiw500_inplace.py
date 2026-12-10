#!/usr/bin/env python3
"""In-place, atomic, idempotent & resumable processor for BitRobot/HIW-500-LeRobot.

Phase 1 (--phase parquet):
  1. Scans all 165 Parquet shards to build a deterministic global task vocabulary
     combining the 11 coarse global tasks with the 161 fine-grained timestamped
     subtasks stored in `language_persistent` (format: "<global_task>: <subtask>",
     deduplicated when subtask == global_task).
  2. Rewrites each Parquet shard atomically in-place:
       - Assigns per-frame `task_index` via timestamp alignment against `language_persistent`
       - Drops BitRobot-custom columns (`language_persistent`, `language_events`)
       - Verifies row count and schema before `os.replace`
  3. Updates `meta/tasks.parquet` (exact LeRobot v3.0 pandas index format) and
     `meta/info.json` (removes custom `language` features, updates `total_tasks`).

Phase 2 (--phase videos):
  1. In-place crops all `videos/observation.images.head` stereo SBS videos
     (1280x480 AV1 -> left eye 640x480 H.264 NVENC, -cq 26 -g 30 +faststart),
     preserving exact frame count, time_base, duration, and PTS.
  2. Runs across multiple GPUs (e.g. 2x RTX 3090), writes locally first, verifies
     with ffprobe, copies to `<file>.tmp.mp4` on NAS, verifies byte size, and
     atomically replaces via `os.replace`.
  3. Updates `meta/info.json` head video metadata once 100% of head videos succeed.

Usage:
  /home/shawn/miniconda3/envs/lingbotvla/bin/python /mnt/pretrain_datasets/scripts/process_hiw500_inplace.py \
      --phase parquet
  /home/shawn/miniconda3/envs/lingbotvla/bin/python /mnt/pretrain_datasets/scripts/process_hiw500_inplace.py \
      --phase videos --gpus 0,1 --video-workers 6
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import suppress
import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading
import time
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

DROP_COLS = ("language_persistent", "language_events")
_NFS_RETRY_DELAYS = (0.0, 0.1, 0.3, 0.8, 1.5, 3.0)
_NFS_TRANSIENT = {errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR, errno.EPERM, errno.EIO}


def _nfs_refresh_dir(directory: Path) -> None:
    with suppress(OSError):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    with suppress(OSError), os.scandir(directory) as entries:
        for entry in entries:
            with suppress(OSError):
                entry.stat(follow_symlinks=False)


def _nfs_retry(path: Path, fn):
    for attempt, delay in enumerate(_NFS_RETRY_DELAYS):
        if delay:
            time.sleep(delay)
        try:
            return fn()
        except OSError as e:
            if e.errno not in _NFS_TRANSIENT or attempt == len(_NFS_RETRY_DELAYS) - 1:
                raise
            _nfs_refresh_dir(path.parent)
            if path.is_dir():
                _nfs_refresh_dir(path)


def format_task_label(global_task: str, subtask: str | None) -> str:
    g = " ".join(str(global_task).split()).strip()
    s = " ".join(str(subtask).split()).strip() if subtask else ""
    if not s or s.lower() == g.lower():
        return g
    return f"{g}: {s}"


def parse_subtasks(lp: list[dict[str, Any]] | None, global_task: str, label_to_idx: dict[str, int]) -> tuple[np.ndarray, np.ndarray]:
    """Return sorted (timestamps_float64, label_indices_int64) for one episode's language_persistent."""
    if not lp:
        return np.empty(0, dtype=np.float64), np.empty(0, dtype=np.int64)
    pairs: list[tuple[float, int, int]] = []
    for order, entry in enumerate(lp):
        if not isinstance(entry, dict):
            continue
        ts_val = entry.get("timestamp")
        content = entry.get("content")
        if ts_val is None or not content:
            continue
        lbl = format_task_label(global_task, content)
        lbl_idx = label_to_idx.get(lbl)
        if lbl_idx is None:
            continue
        pairs.append((float(ts_val), order, int(lbl_idx)))
    if not pairs:
        return np.empty(0, dtype=np.float64), np.empty(0, dtype=np.int64)
    pairs.sort(key=lambda x: (x[0], x[1]))
    sub_ts = np.array([p[0] for p in pairs], dtype=np.float64)
    sub_ids = np.array([p[2] for p in pairs], dtype=np.int64)
    return sub_ts, sub_ids


def atomic_write_json(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=4) + "\n", encoding="utf-8")
    os.replace(tmp, path)


# ----------------------------- PHASE 1: PARQUET ----------------------------- #


def _scan_shard_vocab(pq_path: Path, orig_tasks: dict[int, str]) -> tuple[bool, set[str], int, int]:
    """Return (needs_clean, discovered_labels, num_episodes, non_empty_subtask_eps)."""
    schema_names = _nfs_retry(pq_path, lambda: pq.ParquetFile(pq_path).schema_arrow.names)
    if "language_persistent" not in schema_names and "language_events" not in schema_names:
        return False, set(), 0, 0

    cols = ["episode_index", "task_index"]
    if "language_persistent" in schema_names:
        cols.append("language_persistent")
    tbl = _nfs_retry(pq_path, lambda: pq.read_table(pq_path, columns=cols))

    ep = tbl["episode_index"].to_numpy(zero_copy_only=False)
    tk = tbl["task_index"].to_numpy(zero_copy_only=False)
    labels: set[str] = set()
    if "language_persistent" not in schema_names or len(ep) == 0:
        return True, labels, 0, 0

    lp_col = tbl["language_persistent"]
    change = np.flatnonzero(ep[1:] != ep[:-1]) + 1
    starts = np.concatenate(([0], change))
    ends = np.concatenate((change, [len(ep)]))

    n_eps = len(starts)
    n_with_lp = 0
    for s, e in zip(starts, ends):
        g_name = orig_tasks[int(tk[s])]
        lp0 = lp_col[int(s)].as_py()
        lp1 = lp_col[int(e - 1)].as_py()
        if lp0:
            n_with_lp += 1
            for entry in lp0:
                if isinstance(entry, dict) and entry.get("content"):
                    labels.add(format_task_label(g_name, entry["content"]))
        if lp1 != lp0:
            for idx in range(int(s), int(e)):
                lp_row = lp_col[idx].as_py()
                if lp_row:
                    g_row = orig_tasks[int(tk[idx])]
                    for entry in lp_row:
                        if isinstance(entry, dict) and entry.get("content"):
                            labels.add(format_task_label(g_row, entry["content"]))
    return True, labels, n_eps, n_with_lp


def _rewrite_one_parquet(
    pq_path: Path,
    orig_tasks: dict[int, str],
    label_to_idx: dict[str, int],
) -> tuple[str, int, int]:
    """Rewrite one parquet shard in-place atomically. Returns (status, rows, relabeled_frames)."""
    schema_names = _nfs_retry(pq_path, lambda: pq.ParquetFile(pq_path).schema_arrow.names)
    has_drop = any(c in schema_names for c in DROP_COLS)
    if not has_drop:
        return "skipped", 0, 0

    tbl = _nfs_retry(pq_path, lambda: pq.read_table(pq_path))
    n_rows = len(tbl)
    ep = tbl["episode_index"].to_numpy(zero_copy_only=False)
    tk = tbl["task_index"].to_numpy(zero_copy_only=False)
    ts = tbl["timestamp"].to_numpy(zero_copy_only=False).astype(np.float64, copy=False)
    new_tk = tk.astype(np.int64, copy=True)

    if "language_persistent" in tbl.column_names and n_rows > 0:
        lp_col = tbl["language_persistent"]
        change = np.flatnonzero(ep[1:] != ep[:-1]) + 1
        starts = np.concatenate(([0], change))
        ends = np.concatenate((change, [n_rows]))

        for s_np, e_np in zip(starts, ends):
            s, e = int(s_np), int(e_np)
            g_idx = int(tk[s])
            g_name = orig_tasks[g_idx]
            lp0 = lp_col[s].as_py()
            lp1 = lp_col[e - 1].as_py()
            if lp0 == lp1 and np.all(tk[s:e] == g_idx):
                sub_ts, sub_ids = parse_subtasks(lp0, g_name, label_to_idx)
                if len(sub_ts) > 0:
                    pos = np.searchsorted(sub_ts, ts[s:e], side="right") - 1
                    valid = pos >= 0
                    if np.any(valid):
                        seg = new_tk[s:e]
                        seg[valid] = sub_ids[pos[valid]]
            else:
                for idx in range(s, e):
                    gi = int(tk[idx])
                    sub_ts, sub_ids = parse_subtasks(lp_col[idx].as_py(), orig_tasks[gi], label_to_idx)
                    if len(sub_ts) > 0:
                        p = int(np.searchsorted(sub_ts, ts[idx], side="right") - 1)
                        if p >= 0:
                            new_tk[idx] = sub_ids[p]

    relabeled = int(np.sum(new_tk != tk))

    tk_col_idx = tbl.schema.get_field_index("task_index")
    new_tbl = tbl.set_column(tk_col_idx, "task_index", pa.array(new_tk, type=pa.int64()))
    to_drop = [c for c in DROP_COLS if c in new_tbl.column_names]
    new_tbl = new_tbl.drop(to_drop)

    tmp_path = pq_path.with_name(pq_path.name + ".tmp.parquet")
    _nfs_retry(tmp_path, lambda: pq.write_table(new_tbl, tmp_path, compression="snappy"))

    pf = _nfs_retry(tmp_path, lambda: pq.ParquetFile(tmp_path))
    assert pf.metadata.num_rows == n_rows, f"Row mismatch on {pq_path}: {pf.metadata.num_rows} != {n_rows}"
    for c in DROP_COLS:
        assert c not in pf.schema_arrow.names, f"Dropped column {c} still present in {tmp_path}"
    assert "task_index" in pf.schema_arrow.names

    _nfs_retry(pq_path, lambda: os.replace(tmp_path, pq_path))
    return "rewritten", n_rows, relabeled


def run_phase_parquet(root: Path, workers: int, tmp_dir: Path) -> None:
    print(f"=== [PHASE 1] In-place Parquet + Subtask Relabeling on {root} ===", flush=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    vocab_cache = tmp_dir / "hiw500_task_vocab.json"

    for stale in (root / "data").rglob("*.tmp.parquet"):
        with suppress(OSError):
            stale.unlink()

    pq_files = sorted((root / "data").rglob("*.parquet"))
    assert pq_files, f"No parquet files under {root / 'data'}"
    print(f"Found {len(pq_files)} parquet shards.", flush=True)

    if vocab_cache.exists():
        cached = json.loads(vocab_cache.read_text(encoding="utf-8"))
        orig_tasks = {int(k): v for k, v in cached["orig_tasks"].items()}
        labels = cached["labels"]
        label_to_idx = {lbl: i for i, lbl in enumerate(labels)}
        print(f"Resumed cached task vocabulary ({len(labels)} labels) from {vocab_cache}", flush=True)
    else:
        df_orig = pd.read_parquet(root / "meta/tasks.parquet")
        orig_tasks = {int(row["task_index"]): str(task_str).strip() for task_str, row in df_orig.iterrows()}
        print(f"Loaded {len(orig_tasks)} original global tasks from meta/tasks.parquet.", flush=True)

        t0 = time.time()
        all_discovered: set[str] = set()
        needs_clean_count = 0
        total_ep_segs = 0
        total_lp_segs = 0

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {ex.submit(_scan_shard_vocab, p, orig_tasks): p for p in pq_files}
            done = 0
            for fut in as_completed(futs):
                needs_clean, lbls, n_eps, n_lp = fut.result()
                done += 1
                if needs_clean:
                    needs_clean_count += 1
                    all_discovered.update(lbls)
                    total_ep_segs += n_eps
                    total_lp_segs += n_lp
                if done % 25 == 0 or done == len(pq_files):
                    print(
                        f"  [Pass A vocab scan] {done}/{len(pq_files)} shards "
                        f"| needs_clean={needs_clean_count} | unique_labels={len(all_discovered)} "
                        f"| elapsed={time.time()-t0:.1f}s",
                        flush=True,
                    )

        if needs_clean_count == 0:
            print("All 165 parquet shards already cleaned! Ensuring meta/info.json is consistent...", flush=True)
            info_path = root / "meta/info.json"
            info = json.loads(info_path.read_text(encoding="utf-8"))
            changed = False
            for c in DROP_COLS:
                if c in info.get("features", {}):
                    info["features"].pop(c, None)
                    changed = True
            if info.get("total_tasks") != len(orig_tasks):
                info["total_tasks"] = len(orig_tasks)
                changed = True
            if changed:
                atomic_write_json(info_path, info)
            print("Phase 1 already complete.", flush=True)
            return

        base_labels = [orig_tasks[i] for i in sorted(orig_tasks.keys())]
        base_set = set(base_labels)
        extra_labels = sorted(lbl for lbl in all_discovered if lbl not in base_set)
        labels = base_labels + extra_labels
        label_to_idx = {lbl: i for i, lbl in enumerate(labels)}

        print(
            f"Pass A complete in {time.time()-t0:.1f}s: {len(base_labels)} global + "
            f"{len(extra_labels)} subtask-qualified = {len(labels)} total unique tasks "
            f"(subtasks found in {total_lp_segs}/{total_ep_segs} episode segments).",
            flush=True,
        )
        print(f"  Sample labels: {labels[:3]} ... {labels[11:18]}", flush=True)
        atomic_write_json(vocab_cache, {"orig_tasks": {str(k): v for k, v in orig_tasks.items()}, "labels": labels})

    t1 = time.time()
    rewritten = 0
    skipped = 0
    total_rows = 0
    total_relabeled = 0

    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(_rewrite_one_parquet, p, orig_tasks, label_to_idx): p for p in pq_files}
        done = 0
        for fut in as_completed(futs):
            status, n_rows, n_rel = fut.result()
            done += 1
            if status == "rewritten":
                rewritten += 1
                total_rows += n_rows
                total_relabeled += n_rel
            else:
                skipped += 1
            if done % 15 == 0 or done == len(pq_files):
                print(
                    f"  [Pass B rewrite] {done}/{len(pq_files)} | rewritten={rewritten} skipped={skipped} "
                    f"| rows={total_rows:,} relabeled={total_relabeled:,} | elapsed={time.time()-t1:.1f}s",
                    flush=True,
                )

    tasks_path = root / "meta/tasks.parquet"
    df_new_tasks = pd.DataFrame(
        {"task_index": np.arange(len(labels), dtype=np.int64)},
        index=pd.Index(labels, name="task"),
    )
    tmp_tp = tasks_path.with_name("tasks.parquet.tmp")
    df_new_tasks.to_parquet(tmp_tp)
    os.replace(tmp_tp, tasks_path)

    info_path = root / "meta/info.json"
    info = json.loads(info_path.read_text(encoding="utf-8"))
    for c in DROP_COLS:
        info.get("features", {}).pop(c, None)
    info["total_tasks"] = len(labels)
    atomic_write_json(info_path, info)

    with suppress(OSError):
        vocab_cache.unlink()

    print(
        f"=== [PHASE 1 DONE] {rewritten} shards rewritten, {skipped} skipped, "
        f"total_tasks={len(labels)}, meta/tasks.parquet & meta/info.json updated ({time.time()-t1:.1f}s) ===",
        flush=True,
    )


# ----------------------------- PHASE 2: VIDEOS ------------------------------ #


def ffprobe_video(path: Path) -> dict[str, Any]:
    def _run():
        out = subprocess.check_output(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "v:0",
                "-show_entries",
                "stream=codec_name,pix_fmt,width,height,nb_frames,time_base,duration",
                "-of",
                "json",
                str(path),
            ],
            stderr=subprocess.PIPE,
            timeout=120,
        )
        data = json.loads(out.decode("utf-8"))
        streams = data.get("streams", [])
        if not streams:
            raise RuntimeError(f"No video stream in {path}")
        return streams[0]

    return _nfs_retry(path, _run)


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


def _transcode_one_video(
    src_mp4: Path,
    rel_key: str,
    gpu_id: int | str | None,
    tmp_dir: Path,
    worker_tag: int,
) -> tuple[str, str, int, int]:
    """Crop one stereo head video in-place (1280x480 AV1 -> 640x480 H.264 NVENC)."""
    orig_bytes = _nfs_retry(src_mp4, lambda: src_mp4.stat().st_size)
    st = ffprobe_video(src_mp4)
    codec = st.get("codec_name", "")
    w = int(st.get("width", 0))
    h = int(st.get("height", 0))

    if w == 640 and h == 480 and codec == "h264":
        return "skipped", rel_key, orig_bytes, orig_bytes

    if not (w == 1280 and h == 480):
        raise RuntimeError(f"Unexpected head video dimensions {w}x{h} (codec={codec}) in {src_mp4}")

    orig_nb_frames = int(st["nb_frames"]) if st.get("nb_frames") not in (None, "N/A") else None
    orig_duration = float(st["duration"]) if st.get("duration") not in (None, "N/A") else None
    tb = str(st.get("time_base", "1/15360"))
    timescale = int(tb.split("/")[1]) if "/" in tb else 15360

    local_tmp = tmp_dir / f"w{worker_tag}_{src_mp4.parent.name}_{src_mp4.name}"
    nas_tmp = src_mp4.with_name(src_mp4.name + ".tmp.mp4")

    env = make_gpu_env(gpu_id)

    gpu_cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-hwaccel", "cuda", "-hwaccel_output_format", "cuda",
        "-c:v", "av1_cuvid", "-crop", "0x0x0x640", "-i", str(src_mp4),
        "-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "26",
        "-g", "30", "-bf", "0",
        "-video_track_timescale", str(timescale), "-fps_mode", "passthrough",
        "-movflags", "+faststart", str(local_tmp),
    ]
    cpu_dec_cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-c:v", "libdav1d", "-threads", "4", "-i", str(src_mp4),
        "-vf", "crop=640:480:0:0",
        "-c:v", "h264_nvenc", "-preset", "p4", "-rc", "vbr", "-cq", "26",
        "-g", "30", "-bf", "0", "-pix_fmt", "yuv420p",
        "-video_track_timescale", str(timescale), "-fps_mode", "passthrough",
        "-movflags", "+faststart", str(local_tmp),
    ]

    last_err = None
    attempts = [gpu_cmd, gpu_cmd, cpu_dec_cmd]
    try:
        for attempt_idx, cmd in enumerate(attempts):
            with suppress(OSError):
                local_tmp.unlink()
            try:
                res = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600)
                if res.returncode != 0:
                    raise RuntimeError(f"ffmpeg rc={res.returncode}: {res.stderr.strip()[:400]}")

                out_st = ffprobe_video(local_tmp)
                ow, oh = int(out_st.get("width", 0)), int(out_st.get("height", 0))
                ocodec = out_st.get("codec_name", "")
                opix = out_st.get("pix_fmt", "")
                if not (ow == 640 and oh == 480 and ocodec == "h264" and opix == "yuv420p"):
                    raise RuntimeError(f"Output verify failed: {ow}x{oh} {ocodec} {opix}")
                if orig_nb_frames is not None:
                    onf = int(out_st["nb_frames"])
                    if onf != orig_nb_frames:
                        raise RuntimeError(f"Frame count mismatch: {onf} != {orig_nb_frames}")
                if orig_duration is not None:
                    odur = float(out_st["duration"])
                    if abs(odur - orig_duration) > 0.05:
                        raise RuntimeError(f"Duration mismatch: {odur:.4f} != {orig_duration:.4f}")
                new_bytes = local_tmp.stat().st_size
                if new_bytes < 1024:
                    raise RuntimeError(f"Suspiciously small output: {new_bytes} bytes")

                def _upload_and_replace():
                    shutil.copyfile(local_tmp, nas_tmp)
                    if nas_tmp.stat().st_size != new_bytes:
                        raise OSError(errno.EIO, f"Short write to {nas_tmp}")
                    os.replace(nas_tmp, src_mp4)

                _nfs_retry(src_mp4, _upload_and_replace)
                return ("transcoded" if attempt_idx < 2 else "transcoded_cpudec"), rel_key, orig_bytes, new_bytes
            except Exception as e:
                last_err = e
                with suppress(OSError):
                    nas_tmp.unlink()
                if attempt_idx < len(attempts) - 1:
                    time.sleep(1.0)
        raise RuntimeError(f"All attempts failed for {rel_key}: {last_err}")
    finally:
        with suppress(OSError):
            local_tmp.unlink()
        with suppress(OSError):
            nas_tmp.unlink()


def run_phase_videos(root: Path, gpus: Sequence[int | str | None], workers: int, tmp_dir: Path) -> None:
    print(f"=== [PHASE 2] In-place Head Video Crop (1280x480 AV1 -> 640x480 H.264) on {root} ===", flush=True)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    done_log = tmp_dir / "hiw500_head_videos_done.txt"
    fail_log = tmp_dir / "hiw500_head_videos_failed.txt"

    head_dir = root / "videos/observation.images.head"
    assert head_dir.is_dir(), f"Missing {head_dir}"

    all_mp4s: list[Path] = []
    for chunk_dir in sorted(head_dir.iterdir()):
        if not chunk_dir.is_dir():
            continue
        for p in sorted(chunk_dir.iterdir()):
            if p.name.endswith(".tmp.mp4"):
                with suppress(OSError):
                    p.unlink()
            elif p.suffix == ".mp4":
                all_mp4s.append(p)

    done_set: set[str] = set()
    if done_log.exists():
        done_set = {ln.strip() for ln in done_log.read_text(encoding="utf-8").splitlines() if ln.strip()}

    pending: list[tuple[Path, str]] = []
    for p in all_mp4s:
        rel = str(p.relative_to(head_dir))
        if rel not in done_set:
            pending.append((p, rel))

    print(
        f"Total head videos: {len(all_mp4s)} | cached done: {len(done_set)} | pending: {len(pending)} "
        f"| gpus={gpus} workers={workers}",
        flush=True,
    )

    if pending:
        lock = threading.Lock()
        t0 = time.time()
        done_cnt = 0
        transcoded_cnt = 0
        skipped_cnt = 0
        cpudec_cnt = 0
        failed_list: list[tuple[str, str]] = []
        bytes_orig = 0
        bytes_new = 0

        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = {}
            for idx, (mp4_p, rel) in enumerate(pending):
                gpu_id = gpus[idx % len(gpus)]
                futs[ex.submit(_transcode_one_video, mp4_p, rel, gpu_id, tmp_dir, idx % workers)] = rel

            with open(done_log, "a", encoding="utf-8") as dfp:
                for fut in as_completed(futs):
                    rel = futs[fut]
                    try:
                        status, rel_key, ob, nb = fut.result()
                        with lock:
                            done_cnt += 1
                            bytes_orig += ob
                            bytes_new += nb
                            if status == "skipped":
                                skipped_cnt += 1
                            elif status == "transcoded_cpudec":
                                transcoded_cnt += 1
                                cpudec_cnt += 1
                            else:
                                transcoded_cnt += 1
                            dfp.write(rel_key + "\n")
                            dfp.flush()
                    except Exception as e:
                        with lock:
                            done_cnt += 1
                            failed_list.append((rel, str(e)))
                            print(f"  [ERROR] {rel}: {e}", flush=True)

                    if done_cnt % 25 == 0 or done_cnt == len(pending):
                        elapsed = max(1e-3, time.time() - t0)
                        rate = done_cnt / elapsed
                        eta_min = (len(pending) - done_cnt) / max(rate, 1e-6) / 60.0
                        saved_gb = (bytes_orig - bytes_new) / 1e9
                        print(
                            f"  [Videos] {done_cnt + len(done_set)}/{len(all_mp4s)} "
                            f"(run {done_cnt}/{len(pending)} | ok={transcoded_cnt} skip={skipped_cnt} "
                            f"cpudec={cpudec_cnt} fail={len(failed_list)}) "
                            f"| {rate*60:.1f} vid/min | ETA={eta_min:.1f} min | saved={saved_gb:.1f} GB",
                            flush=True,
                        )

        if failed_list:
            fail_log.write_text("\n".join(f"{r}\t{e}" for r, e in failed_list) + "\n", encoding="utf-8")
            print(f"!!! {len(failed_list)} videos FAILED (logged to {fail_log}). NOT updating meta/info.json.", flush=True)
            sys.exit(2)

    info_path = root / "meta/info.json"
    info = json.loads(info_path.read_text(encoding="utf-8"))
    head_ft = info["features"]["observation.images.head"]
    head_ft["shape"] = [480, 640, 3]
    head_ft["info"]["video.width"] = 640
    head_ft["info"]["video.codec"] = "h264"
    head_ft["info"]["video.g"] = 30
    head_ft["info"]["video.crf"] = 26
    atomic_write_json(info_path, info)

    print(
        f"=== [PHASE 2 DONE] All {len(all_mp4s)} head videos verified 640x480 H.264; meta/info.json updated! ===",
        flush=True,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default="/mnt/nas_platform/hotel_table_cleanup_extra/BitRobot/HIW-500-LeRobot")
    parser.add_argument("--phase", choices=("parquet", "videos", "all"), default="all")
    parser.add_argument("--parquet-workers", type=int, default=4)
    parser.add_argument("--video-workers", type=int, default=6)
    parser.add_argument(
        "--gpus",
        default="auto",
        help="Comma-separated GPU IDs, or 'auto' to inherit CUDA_VISIBLE_DEVICES (default: auto)",
    )
    parser.add_argument("--tmp-dir", default="/tmp/hiw500_work")
    return parser


def main(argv: Sequence[str] | None = None) -> None:
    args = build_parser().parse_args(argv)

    root = Path(args.root)
    tmp_dir = Path(args.tmp_dir)
    gpus = resolve_gpu_targets(args.gpus)

    if args.phase in ("parquet", "all"):
        run_phase_parquet(root, workers=args.parquet_workers, tmp_dir=tmp_dir)
    if args.phase in ("videos", "all"):
        run_phase_videos(root, gpus=gpus, workers=args.video_workers, tmp_dir=tmp_dir)


if __name__ == "__main__":
    main()

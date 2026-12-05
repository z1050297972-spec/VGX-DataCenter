#!/usr/bin/env python3
"""In-place streaming LeRobot v2.0 -> v3.0 converter for pre-filtered configinc/HABIT.

Zero GPU usage (CPU libx264 only, leaving GPUs 0/1 untouched for egosuite-repack-3cam).
Zero duplicate dataset left on NAS:
  - Processes 6,346 pre-filtered episodes (39 hotel+PnP tasks, 3 robot cameras:
    front_view, left_wrist_view, right_wrist_view) in shards of 40 episodes (~159 shards,
    477 zero-B-frame H.264 MP4s).
  - For each shard:
      1. Concatenates & reindexes numeric parquet columns (drops `object` policy_action cols),
         enforcing canonical float32 timestamps (`frame_index / 10.0`), contiguous `episode_index`,
         global `index`, and remapped `task_index` (0..38).
      2. Concatenates & re-encodes each of the 3 cameras into exact-CFR zero-B-frame H.264
         (`libx264 -preset fast -crf 20 -g 2 -bf 0 -pix_fmt yuv420p -r 10 -video_track_timescale 10240 -movflags +faststart`).
      3. Strictly verifies every shard MP4 with `ffprobe` (`nb_frames`, `has_b_frames==0`, `10/1` CFR)
         and `torchcodec 0.6.0` approximate seek (`tolerance_s=1e-4`, future offset +49 frames) across
         first/mid/last episodes in the shard.
      4. Saves per-shard checkpoint metadata, then IMMEDIATELY deletes that shard's old v2.0
         single-episode parquet + 3 MP4 files so extra NAS usage stays < 2 GiB!
  - After all shards succeed, atomically writes canonical v3.0 `meta/info.json`, `meta/tasks.parquet`,
    `meta/episodes/chunk-000/file-000.parquet`, `meta/stats.json`, swaps `data/` & `videos/` in-place,
    and removes all obsolete v2.0 files & staging dirs.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import suppress
import datetime as dt
import errno
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from torchcodec.decoders import VideoDecoder

os.environ["CUDA_VISIBLE_DEVICES"] = ""

FPS = 10
TIMESCALE = 10240
EPISODES_PER_SHARD = 40
KEEP_CAMS = [
    "observation.images.front_view",
    "observation.images.left_wrist_view",
    "observation.images.right_wrist_view",
]
KEEP_NUMERIC_COLS = [
    "observation.state",
    "action",
    "robot0.observation.state.joint_positions",
    "robot0.observation.state.cartesian_position",
    "robot0.observation.state.gripper_position",
    "robot1.observation.state.joint_positions",
    "robot1.observation.state.cartesian_position",
    "robot1.observation.state.gripper_position",
    "robot0.action.joint_position",
    "robot0.action.delta_action",
    "robot0.action.target_cartesian_position",
    "robot0.action.target_gripper_position",
    "robot1.action.joint_position",
    "robot1.action.delta_action",
    "robot1.action.target_cartesian_position",
    "robot1.action.target_gripper_position",
]
BOOKKEEPING_COLS = ["timestamp", "frame_index", "episode_index", "index", "task_index"]
NFS_TRANSIENT = {errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR, errno.EPERM}


def warm_nfs_dir(d: Path) -> None:
    with suppress(OSError):
        fd = os.open(d, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    with suppress(OSError), os.scandir(d) as it:
        for e in it:
            with suppress(OSError):
                e.stat(follow_symlinks=False)


def nfs_retry(fn, *args, _warm_dir: Path | None = None, **kwargs):
    delays = (0.1, 0.3, 0.8, 1.5, 3.0)
    for attempt in range(len(delays) + 1):
        try:
            return fn(*args, **kwargs)
        except OSError as exc:
            if exc.errno not in NFS_TRANSIENT or attempt == len(delays):
                raise
            if _warm_dir is not None:
                warm_nfs_dir(_warm_dir)
            self_obj = getattr(fn, "__self__", None)
            if isinstance(self_obj, Path):
                warm_nfs_dir(self_obj.parent)
                if self_obj.is_dir():
                    warm_nfs_dir(self_obj)
            for a in args:
                if isinstance(a, Path):
                    warm_nfs_dir(a.parent)
                    if a.is_dir():
                        warm_nfs_dir(a)
            time.sleep(delays[attempt])


def atomic_write_json(path: Path, obj: dict) -> None:
    nfs_retry(path.parent.mkdir, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")

    def _w():
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    nfs_retry(_w, _warm_dir=path.parent)


def atomic_write_parquet(path: Path, obj) -> None:
    nfs_retry(path.parent.mkdir, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")

    def _w():
        if isinstance(obj, pd.DataFrame):
            obj.to_parquet(tmp)
        else:
            pq.write_table(obj, tmp)
        os.replace(tmp, path)

    nfs_retry(_w, _warm_dir=path.parent)


def ffprobe_stream(mp4: Path) -> dict:
    last_err = None
    for att in range(4):
        try:
            if att > 0:
                warm_nfs_dir(mp4.parent)
            out = subprocess.check_output(
                [
                    "ffprobe", "-v", "error", "-select_streams", "v:0",
                    "-show_entries", "stream=codec_name,width,height,r_frame_rate,avg_frame_rate,nb_frames,duration,has_b_frames,pix_fmt",
                    "-of", "json", str(mp4),
                ],
                stderr=subprocess.PIPE,
            ).decode("utf-8")
            streams = json.loads(out).get("streams", [])
            assert streams, f"No video stream in {mp4}"
            return streams[0]
        except Exception as exc:
            last_err = exc
            if att == 3:
                raise
            time.sleep(0.3 * (att + 1))
    raise last_err


def encode_shard_via_raw_pipe(
    src_mp4s: list[Path],
    expected_lengths: list[int],
    src_meta: list[dict],
    local_out: Path,
    ffmpeg_threads: int,
) -> None:
    """Bulletproof raw yuv420p frame-pipe concat encoder (immune to H.264 SPS/PPS/VFR mismatches)."""
    w, h = 640, 480
    frame_bytes = w * h * 3 // 2
    enc_cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "rawvideo", "-pix_fmt", "yuv420p", "-s", f"{w}x{h}", "-r", str(FPS),
        "-i", "pipe:0",
        "-c:v", "libx264", "-preset", "fast", "-crf", "23",
        "-g", "10", "-bf", "0", "-pix_fmt", "yuv420p",
        "-vsync", "cfr", "-r", str(FPS),
        "-video_track_timescale", str(TIMESCALE),
        "-movflags", "+faststart",
        "-threads", str(ffmpeg_threads),
        str(local_out),
    ]
    enc = subprocess.Popen(enc_cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert enc.stdin is not None
    try:
        for sp, elen, st in zip(src_mp4s, expected_lengths, src_meta):
            nf = int(st["nb_frames"])
            need_bytes = elen * frame_bytes
            raw = None
            for att in range(4):
                warm_nfs_dir(sp.parent)
                if nf == elen:
                    vf = f"scale={w}:{h},format=yuv420p"
                else:
                    pad_n = max(5, elen - nf + 5)
                    vf = f"fps={FPS},scale={w}:{h},format=yuv420p,tpad=stop_mode=clone:stop={pad_n},trim=start_frame=0:end_frame={elen},setpts=N/({FPS}*TB)"
                dec_cmd = [
                    "ffmpeg", "-hide_banner", "-loglevel", "error",
                    "-i", str(sp), "-an", "-sn", "-dn",
                    "-vf", vf,
                    "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1",
                ]
                res = subprocess.run(dec_cmd, capture_output=True)
                if res.returncode == 0 and len(res.stdout) == need_bytes:
                    raw = res.stdout
                    break
                err_txt = res.stderr.decode("utf-8", "replace")
                if att < 3 and ("Permission denied" in err_txt or "Stale file handle" in err_txt):
                    time.sleep(0.5 * (att + 1))
                    continue
                if nf == elen and res.returncode == 0 and len(res.stdout) != need_bytes:
                    nf = len(res.stdout) // frame_bytes
                    continue
                raise RuntimeError(
                    f"Raw decode failed for {sp}: rc={res.returncode}, bytes={len(res.stdout)} != {need_bytes}, err={err_txt.strip()}"
                )
            assert raw is not None and len(raw) == need_bytes
            enc.stdin.write(raw)
        enc.stdin.close()
        enc_err = enc.stderr.read().decode("utf-8", "replace") if enc.stderr else ""
        rc = enc.wait()
        if rc != 0:
            raise RuntimeError(f"Raw-pipe libx264 encode failed for {local_out}: rc={rc}, err={enc_err.strip()}")
    except Exception:
        with suppress(Exception):
            enc.stdin.close()
        with suppress(Exception):
            enc.kill()
            enc.wait()
        raise


def encode_concat_shard_video(
    src_mp4s: list[Path],
    expected_lengths: list[int],
    dst_mp4: Path,
    work_tmp: Path,
    ffmpeg_threads: int = 2,
) -> list[tuple[float, float]]:
    """Decode each episode MP4 frame-accurately & encode exact-CFR bf=0 H.264."""
    total_expected = sum(expected_lengths)
    work_tmp.mkdir(parents=True, exist_ok=True)
    local_out = work_tmp / f"{dst_mp4.stem}_{os.getpid()}_{id(src_mp4s)}.mp4"
    concat_txt = work_tmp / f"{dst_mp4.stem}_{os.getpid()}_{id(src_mp4s)}.txt"

    try:
        src_meta: list[dict] = []
        # Upstream HABIT H.264 streams vary in SPS/B-frame/timebase across episodes, causing ffmpeg -f concat
        # demuxer to silently truncate frames on most shards; use exact raw-pipe concat directly (1-pass, exact frames).
        need_raw_pipe = True
        lines = []
        for sp, elen in zip(src_mp4s, expected_lengths):
            warm_nfs_dir(sp.parent)
            st = ffprobe_stream(sp)
            src_meta.append(st)
            nf = int(st["nb_frames"])
            if nf != elen:
                max_diff = max(5, int(0.05 * elen))
                assert abs(nf - elen) <= max_diff, (
                    f"Severe source video frame mismatch {sp}: nb_frames={nf} != parquet len={elen}"
                )
                print(
                    f"  [HABIT norm-ep] {sp.parent.name}/{sp.name}: nb_frames={nf} -> {elen} "
                    f"(dur={st.get('duration')}, avg_fps={st.get('avg_frame_rate')}) -> using raw-pipe concat",
                    flush=True,
                )
                need_raw_pipe = True
            esc = str(sp).replace("'", "'\\''")
            lines.append(f"file '{esc}'\n")

        used_fast_concat = False
        if not need_raw_pipe:
            concat_txt.write_text("".join(lines), encoding="utf-8")
            cmd = [
                "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                "-f", "concat", "-safe", "0", "-i", str(concat_txt),
                "-an", "-sn", "-dn",
                "-vf", "setpts=N/(10*TB)",
                "-c:v", "libx264", "-preset", "fast", "-crf", "23",
                "-g", "10", "-bf", "0", "-pix_fmt", "yuv420p",
                "-vsync", "cfr", "-r", str(FPS),
                "-video_track_timescale", str(TIMESCALE),
                "-movflags", "+faststart",
                "-threads", str(ffmpeg_threads),
                str(local_out),
            ]
            res = None
            for _att in range(4):
                res = subprocess.run(cmd, capture_output=True, text=True)
                if res.returncode == 0:
                    break
                if "Permission denied" in res.stderr or "Stale file handle" in res.stderr:
                    for pdir in {sp.parent for sp in src_mp4s}:
                        warm_nfs_dir(pdir)
                    time.sleep(0.5 * (_att + 1))
                else:
                    break
            if res.returncode == 0 and local_out.exists():
                st_try = ffprobe_stream(local_out)
                if int(st_try["nb_frames"]) == total_expected:
                    used_fast_concat = True
                else:
                    print(
                        f"  [HABIT concat fallback] {dst_mp4.name}: fast concat got nb_frames={st_try['nb_frames']} != {total_expected}; retrying via raw-pipe concat",
                        flush=True,
                    )

        if not used_fast_concat:
            encode_shard_via_raw_pipe(src_mp4s, expected_lengths, src_meta, local_out, ffmpeg_threads)

        st = ffprobe_stream(local_out)
        assert st["codec_name"] == "h264", f"bad codec: {st}"
        assert st["pix_fmt"] == "yuv420p", f"bad pix_fmt: {st}"
        assert int(st["has_b_frames"]) == 0, f"non-zero b-frames: {st}"
        assert int(st["nb_frames"]) == total_expected, f"nb_frames {st['nb_frames']} != {total_expected}"
        assert st["r_frame_rate"] == f"{FPS}/1" and st["avg_frame_rate"] == f"{FPS}/1", f"bad fps: {st}"

        # Compute exact episode [from_timestamp, to_timestamp] intervals
        intervals: list[tuple[float, float]] = []
        cur_f = 0
        for elen in expected_lengths:
            intervals.append((cur_f / float(FPS), (cur_f + elen) / float(FPS)))
            cur_f += elen

        # Verify torchcodec approximate seek across episode boundaries on local NVMe file
        dec = VideoDecoder(str(local_out), device="cpu", seek_mode="approximate")
        md = dec.metadata
        assert md.num_frames == total_expected, f"torchcodec num_frames {md.num_frames} != {total_expected}"
        check_ep_idxs = sorted({0, len(intervals) // 2, len(intervals) - 1})
        for ci in check_ep_idxs:
            t0, t1 = intervals[ci]
            q_ts = [t0, min(t0 + 49.0 / FPS, max(t0, t1 - 1.0 / FPS))]
            f_idxs = [max(0, min(round(ts * md.average_fps), md.num_frames - 1)) for ts in q_ts]
            norm_ts = [fi / md.average_fps for fi in f_idxs]
            batch = dec.get_frames_at(indices=f_idxs)
            pts = [p.item() for p in batch.pts_seconds]
            err = max(abs(a - b) for a, b in zip(norm_ts, pts))
            assert err < 1e-4, f"{local_out}: torchcodec err={err} >= 1e-4"
            assert int(batch.data.max()) > 0

        # Stream-copy verified MP4 to NAS atomically
        nfs_retry(dst_mp4.parent.mkdir, parents=True, exist_ok=True)
        part = dst_mp4.with_name(dst_mp4.name + ".part")
        expected_sz = local_out.stat().st_size

        def _copy():
            with open(local_out, "rb") as fin, open(part, "wb") as fout:
                shutil.copyfileobj(fin, fout, length=8 * 1024 * 1024)
                fout.flush()
                os.fsync(fout.fileno())
            assert part.stat().st_size == expected_sz
            os.replace(part, dst_mp4)

        nfs_retry(_copy, _warm_dir=dst_mp4.parent)
        return intervals
    finally:
        with suppress(OSError):
            concat_txt.unlink()
        with suppress(OSError):
            local_out.unlink()


def compute_basic_stats(arr: np.ndarray) -> dict[str, np.ndarray]:
    a = np.asarray(arr, dtype=np.float64)
    if a.ndim == 1:
        a = a[:, None]
    return {
        "min": a.min(axis=0),
        "max": a.max(axis=0),
        "mean": a.mean(axis=0),
        "std": a.std(axis=0),
        "count": np.array([a.shape[0]], dtype=np.int64),
    }


def process_shard(
    shard_idx: int,
    shard_eps: list[dict],
    ds_dir: Path,
    stage_dir: Path,
    work_tmp: Path,
    task_to_idx: dict[str, int],
    ffmpeg_threads: int,
) -> dict:
    ckpt_path = stage_dir / f"ckpt/shard_{shard_idx:03d}.json"
    if ckpt_path.exists():
        return json.loads(nfs_retry(ckpt_path.read_text, encoding="utf-8"))

    # 1. Build concatenated data parquet for this shard
    col_buffers: dict[str, list[np.ndarray]] = {c: [] for c in KEEP_NUMERIC_COLS + BOOKKEEPING_COLS}
    ep_lengths: list[int] = []
    old_data_paths: list[Path] = []
    old_vid_paths: dict[str, list[Path]] = {cam: [] for cam in KEEP_CAMS}
    ep_records: list[dict] = []

    for item in shard_eps:
        old_ep = int(item["old_episode_index"])
        new_ep = int(item["new_episode_index"])
        g_start = int(item["dataset_from_index"])
        t_str = item["task_str"]
        t_idx = task_to_idx[t_str]
        ch = old_ep // 1000
        src_pq = ds_dir / f"data/chunk-{ch:03d}/episode_{old_ep:06d}.parquet"
        warm_nfs_dir(src_pq.parent)
        tbl = nfs_retry(pq.read_table, src_pq, columns=KEEP_NUMERIC_COLS)
        n = tbl.num_rows
        assert n == int(item["length"]), f"{src_pq}: rows {n} != meta len {item['length']}"
        ep_lengths.append(n)
        old_data_paths.append(src_pq)
        for cam in KEEP_CAMS:
            old_vid_paths[cam].append(ds_dir / f"videos/chunk-{ch:03d}/{cam}/episode_{old_ep:06d}.mp4")

        ep_stats: dict[str, dict] = {}
        for col in KEEP_NUMERIC_COLS:
            arr = np.asarray(tbl[col].to_pylist(), dtype=np.float32)
            assert np.isfinite(arr).all(), f"Non-finite in {src_pq}:{col}"
            if arr.ndim == 1 and col.endswith("gripper_position"):
                arr = arr.reshape(-1, 1)
            col_buffers[col].append(arr)
            st = compute_basic_stats(arr)
            ep_stats[col] = {k: v.tolist() for k, v in st.items()}

        ts = (np.arange(n, dtype=np.float32) / float(FPS)).astype(np.float32)
        fidx = np.arange(n, dtype=np.int64)
        eidx = np.full(n, new_ep, dtype=np.int64)
        gidx = np.arange(g_start, g_start + n, dtype=np.int64)
        tidx = np.full(n, t_idx, dtype=np.int64)
        col_buffers["timestamp"].append(ts)
        col_buffers["frame_index"].append(fidx)
        col_buffers["episode_index"].append(eidx)
        col_buffers["index"].append(gidx)
        col_buffers["task_index"].append(tidx)

        ep_records.append({
            "episode_index": new_ep,
            "tasks": [t_str],
            "length": n,
            "data/chunk_index": 0,
            "data/file_index": shard_idx,
            "dataset_from_index": g_start,
            "dataset_to_index": g_start + n,
            "meta/episodes/chunk_index": 0,
            "meta/episodes/file_index": 0,
            "ep_stats": ep_stats,
        })

    # Write v3.0 data shard parquet (lerobot==0.4.2 requires shape==[1] features to be scalar float32)
    pa_arrays = {}
    for col in KEEP_NUMERIC_COLS:
        mat = np.concatenate(col_buffers[col], axis=0).astype(np.float32, copy=False)
        if mat.ndim == 2 and mat.shape[1] > 1:
            d = mat.shape[1]
            pa_arrays[col] = pa.FixedSizeListArray.from_arrays(pa.array(mat.reshape(-1), type=pa.float32()), d)
        else:
            pa_arrays[col] = pa.array(mat.reshape(-1), type=pa.float32())
    pa_arrays["timestamp"] = pa.array(np.concatenate(col_buffers["timestamp"]), type=pa.float32())
    for c in ("frame_index", "episode_index", "index", "task_index"):
        pa_arrays[c] = pa.array(np.concatenate(col_buffers[c]), type=pa.int64())

    out_pq = stage_dir / f"data/chunk-000/file-{shard_idx:03d}.parquet"
    atomic_write_parquet(out_pq, pa.table(pa_arrays))

    # 2. Encode & verify all 3 camera MP4 shards
    for cam in KEEP_CAMS:
        out_mp4 = stage_dir / f"videos/{cam}/chunk-000/file-{shard_idx:03d}.mp4"
        intervals = encode_concat_shard_video(old_vid_paths[cam], ep_lengths, out_mp4, work_tmp, ffmpeg_threads)
        for rec, (t0, t1) in zip(ep_records, intervals):
            rec[f"videos/{cam}/chunk_index"] = 0
            rec[f"videos/{cam}/file_index"] = shard_idx
            rec[f"videos/{cam}/from_timestamp"] = float(t0)
            rec[f"videos/{cam}/to_timestamp"] = float(t1)

    ckpt_data = {"shard_idx": shard_idx, "episodes": ep_records, "total_frames": sum(ep_lengths)}
    atomic_write_json(ckpt_path, ckpt_data)

    # 3. IN-PLACE cleanup: immediately delete old v2.0 single-episode files for this verified shard!
    for p in old_data_paths:
        with suppress(OSError):
            p.unlink()
    for cam in KEEP_CAMS:
        for p in old_vid_paths[cam]:
            with suppress(OSError):
                p.unlink()

    return ckpt_data


def aggregate_global_stats(all_eps: list[dict]) -> dict:
    out = {}
    for col in KEEP_NUMERIC_COLS:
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


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("ds_dir", type=Path)
    parser.add_argument("--manifest", type=Path, default=Path("/mnt/nas_platform/internw0_delta_datasets/.download_control/expected_files.json"))
    parser.add_argument("--workers", type=int, default=8)
    parser.add_argument("--ffmpeg-threads", type=int, default=2)
    parser.add_argument("--work-tmp", type=Path, default=Path("/home/shawn/.cache/habit_v30_tmp"))
    args = parser.parse_args()

    ds_dir = args.ds_dir.resolve()
    marker = ds_dir / ".lingbot_adapted.json"
    if marker.exists():
        print(f"[SKIP] Already adapted: {marker}", flush=True)
        return

    print(f"=== Converting HABIT v2.0 -> v3.0 IN-PLACE: {ds_dir} (CPU-only, workers={args.workers}) ===", flush=True)
    warm_nfs_dir(args.manifest.parent)
    manifest = json.loads(nfs_retry(args.manifest.read_text, encoding="utf-8"))
    hab_entry = [d for d in manifest["datasets"] if d["id"] == "habit_hotel_pnp"][0]
    selected_tasks = set(hab_entry["selected_tasks"])

    stage_dir = ds_dir / ".v30_stage"
    nfs_retry(stage_dir.mkdir, parents=True, exist_ok=True)
    plan_path = stage_dir / "conversion_plan.json"

    if plan_path.exists():
        plan = json.loads(nfs_retry(plan_path.read_text, encoding="utf-8"))
    else:
        warm_nfs_dir(ds_dir / "meta")
        eps_raw = nfs_retry((ds_dir / "meta/episodes.jsonl").read_text, encoding="utf-8")
        kept = []
        for ln in eps_raw.splitlines():
            if not ln.strip():
                continue
            e = json.loads(ln)
            t = e["tasks"][0] if isinstance(e.get("tasks"), list) and e["tasks"] else ""
            if t in selected_tasks:
                kept.append({"old_episode_index": int(e["episode_index"]), "length": int(e["length"]), "task_str": t})
        kept.sort(key=lambda x: x["old_episode_index"])
        assert len(kept) == hab_entry["selected_episodes"], f"HABIT episode count mismatch: {len(kept)}"
        g_idx = 0
        for new_i, item in enumerate(kept):
            item["new_episode_index"] = new_i
            item["dataset_from_index"] = g_idx
            g_idx += item["length"]
        unique_tasks = sorted({x["task_str"] for x in kept})
        plan = {"episodes": kept, "unique_tasks": unique_tasks, "total_frames": g_idx}
        atomic_write_json(plan_path, plan)

    kept_eps = plan["episodes"]
    unique_tasks = plan["unique_tasks"]
    total_frames = int(plan["total_frames"])
    task_to_idx = {t: i for i, t in enumerate(unique_tasks)}

    shards = [kept_eps[i : i + EPISODES_PER_SHARD] for i in range(0, len(kept_eps), EPISODES_PER_SHARD)]
    print(f"  Total episodes={len(kept_eps):,}, frames={total_frames:,}, tasks={len(unique_tasks)}, shards={len(shards)}", flush=True)

    # Clear any stale temp files from an earlier interrupted run
    if args.work_tmp.is_dir():
        shutil.rmtree(args.work_tmp, ignore_errors=True)
    args.work_tmp.mkdir(parents=True, exist_ok=True)

    t0 = time.monotonic()
    shard_results: dict[int, dict] = {}
    pool = ThreadPoolExecutor(max_workers=args.workers)
    try:
        futs = {
            pool.submit(
                process_shard,
                si,
                sh,
                ds_dir,
                stage_dir,
                args.work_tmp,
                task_to_idx,
                args.ffmpeg_threads,
            ): si
            for si, sh in enumerate(shards)
        }
        done_n = 0
        for fut in as_completed(futs):
            si = futs[fut]
            res = fut.result()
            shard_results[si] = res
            done_n += 1
            if done_n % 10 == 0 or done_n == len(shards):
                el = time.monotonic() - t0
                print(f"  [HABIT v3.0] shard {done_n:3d}/{len(shards)} DONE ({el:.1f}s elapsed)", flush=True)
    except Exception:
        pool.shutdown(wait=False, cancel_futures=True)
        raise
    else:
        pool.shutdown(wait=True)

    # Assemble canonical v3.0 metadata
    all_eps = []
    for si in range(len(shards)):
        all_eps.extend(shard_results[si]["episodes"])
    all_eps.sort(key=lambda x: x["episode_index"])
    assert len(all_eps) == len(kept_eps)

    ep_rows = [{k: v for k, v in e.items() if k != "ep_stats"} for e in all_eps]
    ep_df = pd.DataFrame(ep_rows)
    tasks_df = pd.DataFrame(
        {"task_index": np.arange(len(unique_tasks), dtype=np.int64)},
        index=pd.Index(unique_tasks),
    )
    global_stats = aggregate_global_stats(all_eps)

    # Build canonical v3.0 meta/info.json
    old_info = json.loads(nfs_retry((ds_dir / "meta/info.json").read_text, encoding="utf-8"))
    new_features = {}
    for col in KEEP_NUMERIC_COLS:
        if col in old_info["features"]:
            ft = dict(old_info["features"][col])
            ft["dtype"] = "float32"
        elif col.endswith(".action.joint_position"):
            ft = {"dtype": "float32", "shape": [7], "names": [f"position_{i}" for i in range(7)]}
        else:
            raise KeyError(f"Unexpected HABIT feature missing from info.json: {col}")
        if col.endswith("gripper_position") and ft.get("shape") in ([], [1], None):
            ft["shape"] = [1]
            ft["names"] = ["position_0"]
        new_features[col] = ft
    for cam in KEEP_CAMS:
        new_features[cam] = {
            "dtype": "video",
            "shape": [480, 640, 3],
            "names": ["height", "width", "channels"],
            "info": {
                "video.height": 480,
                "video.width": 640,
                "video.codec": "h264",
                "video.pix_fmt": "yuv420p",
                "video.is_depth_map": False,
                "video.fps": FPS,
                "video.channels": 3,
                "has_audio": False,
            },
        }
    new_features["timestamp"] = {"dtype": "float32", "shape": [1], "names": None}
    for bk in ("frame_index", "episode_index", "index", "task_index"):
        new_features[bk] = {"dtype": "int64", "shape": [1], "names": None}

    new_info = {
        "codebase_version": "v3.0",
        "robot_type": "habit_bimanual_fr3",
        "total_episodes": len(all_eps),
        "total_frames": total_frames,
        "total_tasks": len(unique_tasks),
        "chunks_size": 1000,
        "data_files_size_in_mb": 100,
        "video_files_size_in_mb": 200,
        "fps": FPS,
        "splits": {"train": f"0:{len(all_eps)}"},
        "data_path": "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet",
        "video_path": "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4",
        "features": new_features,
    }

    # Write staged meta/
    atomic_write_parquet(stage_dir / "meta/episodes/chunk-000/file-000.parquet", ep_df)
    atomic_write_parquet(stage_dir / "meta/tasks.parquet", tasks_df)
    atomic_write_json(stage_dir / "meta/stats.json", global_stats)
    atomic_write_json(stage_dir / "meta/info.json", new_info)

    # Atomic in-place directory swap (replace old empty v2.0 data/videos/meta with new v3.0)
    for sub in ("data", "videos", "meta"):
        old_sub = ds_dir / sub
        bak_sub = ds_dir / f".{sub}.v20.old"
        new_sub = stage_dir / sub
        if old_sub.exists():
            nfs_retry(os.replace, old_sub, bak_sub)
        nfs_retry(os.replace, new_sub, old_sub)
        if bak_sub.exists():
            shutil.rmtree(bak_sub, ignore_errors=True)

    shutil.rmtree(stage_dir, ignore_errors=True)
    shutil.rmtree(args.work_tmp, ignore_errors=True)

    report = {
        "adapted_at": dt.datetime.now().astimezone().isoformat(),
        "codebase_version": "v3.0",
        "fps": FPS,
        "total_episodes": len(all_eps),
        "total_frames": total_frames,
        "total_tasks": len(unique_tasks),
        "shards": len(shards),
        "video_files": len(shards) * len(KEEP_CAMS),
        "cameras": KEEP_CAMS,
    }
    atomic_write_json(marker, report)
    print(
        f"  [PASS] habit_hotel_pnp converted v2.0 -> v3.0 in-place: eps={len(all_eps):,}, "
        f"frames={total_frames:,}, shards={len(shards)} ({len(shards)*3} zero-B-frame H.264 MP4s)",
        flush=True,
    )


if __name__ == "__main__":
    main()

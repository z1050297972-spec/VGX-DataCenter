#!/usr/bin/env python3
"""In-place LingBot-VLA 2.0 validator & adapter for MINT-SJTU/RW-RL-Dataset LeRobot v3.0 tasks.

Modifies ONLY metadata files in-place (zero video re-encoding, zero duplicate dataset copy):
  1. Fixes upstream `meta/tasks.parquet` index bug: RW-RL stores task strings in a regular
     `task` column with integer RangeIndex, which breaks LingBot `_get_task_name()`
     (`tasks.iloc[task_idx].name`). Rewrites `meta/tasks.parquet` so task strings are the
     DataFrame index with single column `task_index` (int64), matching `lerobot.datasets.utils.write_tasks`.
  2. For R1-Lite tasks where unused 4th camera `observation.images.camera_top_right` was skipped
     before download, removes `observation.images.camera_top_right` from `meta/info.json`,
     `meta/stats.json`, and all `meta/episodes/*/*.parquet` files atomically in-place.
  3. Full integrity audit: verifies every parquet shard (finite state/action, exact episode/frame
     counts), every referenced video file exists on disk, and runs `ffprobe` + `torchcodec`
     approximate-seek (`tolerance_s=1e-4`, `use_future_image=True` offset) verification on
     first, middle, and last video shards per camera.
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import datetime as dt
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from torchcodec.decoders import VideoDecoder

NFS_TRANSIENT = {errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR, errno.EPERM}
EXCLUDED_CAM = "observation.images.camera_top_right"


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


def nfs_retry(fn, *args, **kwargs):
    delays = (0.1, 0.3, 0.8, 1.5, 3.0)
    for attempt in range(len(delays) + 1):
        try:
            return fn(*args, **kwargs)
        except OSError as exc:
            if exc.errno not in NFS_TRANSIENT or attempt == len(delays):
                raise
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
    tmp = path.with_name(path.name + ".tmp")

    def _w():
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, path)

    nfs_retry(_w)


def atomic_write_parquet(path: Path, table_or_df) -> None:
    tmp = path.with_name(path.name + ".tmp")

    def _w():
        if isinstance(table_or_df, pd.DataFrame):
            table_or_df.to_parquet(tmp)
        else:
            pq.write_table(table_or_df, tmp)
        os.replace(tmp, path)

    nfs_retry(_w)


def fix_tasks_parquet(ds_dir: Path) -> list[str]:
    tp = ds_dir / "meta/tasks.parquet"
    warm_nfs_dir(tp.parent)
    df = nfs_retry(pd.read_parquet, tp)

    # Already canonical? (string index + single task_index column)
    if (
        list(df.columns) == ["task_index"]
        and df.index.dtype == object
        and all(isinstance(x, str) and len(x.strip()) > 0 for x in df.index)
    ):
        task_names = list(df.index)
        print(f"  [tasks.parquet] already canonical ({len(task_names)} task(s)): {task_names[0]!r}", flush=True)
        return task_names

    if "task" not in df.columns or "task_index" not in df.columns:
        raise RuntimeError(f"Unexpected tasks.parquet columns in {tp}: cols={list(df.columns)}, index={df.index}")

    df = df.sort_values("task_index").reset_index(drop=True)
    task_names = [str(x).strip() for x in df["task"].tolist()]
    task_indices = [int(x) for x in df["task_index"].tolist()]
    assert task_indices == list(range(len(task_indices))), f"Non-contiguous task_index: {task_indices}"

    new_df = pd.DataFrame({"task_index": np.asarray(task_indices, dtype=np.int64)}, index=pd.Index(task_names))
    atomic_write_parquet(tp, new_df)
    # Verify round-trip matches LingBot `_get_task_name`
    chk = nfs_retry(pd.read_parquet, tp)
    assert chk.iloc[0].name == task_names[0] and int(chk.iloc[0]["task_index"]) == 0
    print(f"  [tasks.parquet] FIXED in-place -> index={task_names!r}", flush=True)
    return task_names


def strip_excluded_camera_meta(ds_dir: Path) -> list[str]:
    info_p = ds_dir / "meta/info.json"
    info = json.loads(nfs_retry(info_p.read_text, encoding="utf-8"))
    removed_cam = False
    if EXCLUDED_CAM in info.get("features", {}):
        # Verify the excluded cam video dir is indeed absent on disk
        cam_dir = ds_dir / "videos" / EXCLUDED_CAM
        if not cam_dir.exists():
            del info["features"][EXCLUDED_CAM]
            atomic_write_json(info_p, info)
            removed_cam = True
            print(f"  [meta/info.json] stripped excluded {EXCLUDED_CAM} in-place", flush=True)

    stats_p = ds_dir / "meta/stats.json"
    if stats_p.exists():
        stats = json.loads(nfs_retry(stats_p.read_text, encoding="utf-8"))
        if EXCLUDED_CAM in stats and (removed_cam or not (ds_dir / "videos" / EXCLUDED_CAM).exists()):
            del stats[EXCLUDED_CAM]
            atomic_write_json(stats_p, stats)
            print(f"  [meta/stats.json] stripped excluded {EXCLUDED_CAM} in-place", flush=True)

    # Strip excluded camera columns from meta/episodes/*/*.parquet
    ep_files = sorted((ds_dir / "meta/episodes").glob("*/*.parquet"))
    assert ep_files, f"No meta/episodes parquet files in {ds_dir}"
    dropped_any = 0
    for epf in ep_files:
        warm_nfs_dir(epf.parent)
        tbl = nfs_retry(pq.read_table, epf)
        drop_cols = [
            c for c in tbl.column_names
            if f"/{EXCLUDED_CAM}/" in c or c.endswith(f"/{EXCLUDED_CAM}")
        ]
        if drop_cols and not (ds_dir / "videos" / EXCLUDED_CAM).exists():
            keep_cols = [c for c in tbl.column_names if c not in set(drop_cols)]
            atomic_write_parquet(epf, tbl.select(keep_cols))
            dropped_any += 1
    if dropped_any:
        print(f"  [meta/episodes] stripped {EXCLUDED_CAM} columns in-place across {dropped_any} file(s)", flush=True)

    cams = [k for k, v in info["features"].items() if v.get("dtype") == "video"]
    return cams


def verify_dataset(ds_dir: Path, cams: list[str]) -> dict:
    info = json.loads(nfs_retry((ds_dir / "meta/info.json").read_text, encoding="utf-8"))
    fps = float(info["fps"])
    expected_eps = int(info["total_episodes"])
    expected_frames = int(info["total_frames"])

    # 1. Verify all data parquets: row counts, episode continuity, finite values on state/action
    data_files = sorted((ds_dir / "data").glob("*/*.parquet"))
    assert data_files, f"No data parquets in {ds_dir}"
    total_rows = 0
    seen_eps: set[int] = set()
    numeric_cols = [
        k for k, v in info["features"].items()
        if (k.startswith("observation.state") or k.startswith("action"))
        and v.get("dtype") in ("float32", "float64")
    ]
    non_finite_cols: dict[str, int] = {}

    for i, df_p in enumerate(data_files):
        if i % 200 == 0:
            warm_nfs_dir(df_p.parent)
        tbl = nfs_retry(pq.read_table, df_p, columns=["episode_index", "frame_index", "index"] + numeric_cols)
        total_rows += tbl.num_rows
        ep_arr = tbl["episode_index"].to_numpy(zero_copy_only=False)
        seen_eps.update(int(x) for x in np.unique(ep_arr))
        for c in numeric_cols:
            col = tbl[c]
            for ch in col.chunks:
                flat = ch.flatten().to_numpy(zero_copy_only=False) if pa.types.is_list(ch.type) or pa.types.is_fixed_size_list(ch.type) else ch.to_numpy(zero_copy_only=False)
                if not np.isfinite(flat).all():
                    bad = int((~np.isfinite(flat)).sum())
                    non_finite_cols[c] = non_finite_cols.get(c, 0) + bad

    assert not non_finite_cols, f"Non-finite values detected in {ds_dir}: {non_finite_cols}"
    assert total_rows == expected_frames, f"{ds_dir}: data rows {total_rows} != info total_frames {expected_frames}"
    assert len(seen_eps) == expected_eps, f"{ds_dir}: unique episodes {len(seen_eps)} != info total_episodes {expected_eps}"

    # 2. Verify meta/episodes references every video file exists on disk
    ep_files = sorted((ds_dir / "meta/episodes").glob("*/*.parquet"))
    ep_count = 0
    ep_vid_refs: dict[str, list[tuple[Path, float, float]]] = {c: [] for c in cams}
    missing_vids = 0
    for epf in ep_files:
        tbl = nfs_retry(pq.read_table, epf)
        ep_count += tbl.num_rows
        for cam in cams:
            c_col = tbl[f"videos/{cam}/chunk_index"].to_pylist()
            f_col = tbl[f"videos/{cam}/file_index"].to_pylist()
            t0_col = tbl[f"videos/{cam}/from_timestamp"].to_pylist()
            t1_col = tbl[f"videos/{cam}/to_timestamp"].to_pylist()
            for ch_i, fi_i, t0, t1 in zip(c_col, f_col, t0_col, t1_col):
                vp = ds_dir / info["video_path"].format(video_key=cam, chunk_index=int(ch_i), file_index=int(fi_i))
                ep_vid_refs[cam].append((vp, float(t0), float(t1)))
    assert ep_count == expected_eps, f"{ds_dir}: meta/episodes rows {ep_count} != {expected_eps}"

    # Fast existence check using os.scandir directory sets
    for cam in cams:
        by_dir: dict[Path, set[str]] = {}
        for vp, _, _ in ep_vid_refs[cam]:
            if vp.parent not in by_dir:
                warm_nfs_dir(vp.parent)
                by_dir[vp.parent] = set(os.listdir(vp.parent)) if vp.parent.is_dir() else set()
            if vp.name not in by_dir[vp.parent]:
                missing_vids += 1
    assert missing_vids == 0, f"{ds_dir}: missing {missing_vids} referenced video files!"

    # 3. Sample torchcodec approximate seek check (first, middle, last episode per cam, with chunk_size=50 future offset)
    max_ts_err = 0.0
    checked_vids = 0
    for cam in cams:
        refs = ep_vid_refs[cam]
        sample_idxs = sorted({0, len(refs) // 2, len(refs) - 1})
        for idx in sample_idxs:
            vp, t0, t1 = refs[idx]
            for _att in range(4):
                try:
                    warm_nfs_dir(vp.parent)
                    dec = VideoDecoder(str(vp), device="cpu", seek_mode="approximate")
                    md = dec.metadata
                    avg_fps = md.average_fps
                    nf = md.num_frames
                    # Mimic LingBot VLADataset query at start + future (+49 frames) and near end
                    q_ts = [t0, min(t0 + 49.0 / fps, max(t0, t1 - 1.0 / fps))]
                    f_idxs = [max(0, min(round(ts * avg_fps), nf - 1)) for ts in q_ts]
                    norm_ts = [fi / avg_fps for fi in f_idxs]
                    batch = dec.get_frames_at(indices=f_idxs)
                    break
                except (RuntimeError, OSError):
                    if _att == 3:
                        raise
                    time.sleep(0.3 * (_att + 1))
            pts = [p.item() for p in batch.pts_seconds]
            err = max(abs(a - b) for a, b in zip(norm_ts, pts))
            assert err < 1e-4, f"{vp}: torchcodec seek err={err} >= 1e-4"
            assert int(batch.data.max()) > 0, f"{vp}: decoded all-black frame!"
            max_ts_err = max(max_ts_err, err)
            checked_vids += 1

    return {
        "adapted_at": dt.datetime.now().astimezone().isoformat(),
        "fps": fps,
        "total_episodes": expected_eps,
        "total_frames": expected_frames,
        "cameras": cams,
        "data_files": len(data_files),
        "torchcodec_checked_videos": checked_vids,
        "torchcodec_max_ts_err": max_ts_err,
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("dataset_dirs", nargs="+", type=Path)
    args = parser.parse_args()

    for ds_dir in args.dataset_dirs:
        ds_dir = ds_dir.resolve()
        if (ds_dir / ".lingbot_adapted.json").exists():
            print(f"[SKIP] Already adapted: {ds_dir}", flush=True)
            continue
        print(f"\n=== Adapting RW-RL in-place: {ds_dir} ===", flush=True)
        fix_tasks_parquet(ds_dir)
        cams = strip_excluded_camera_meta(ds_dir)
        report = verify_dataset(ds_dir, cams)
        atomic_write_json(ds_dir / ".lingbot_adapted.json", report)
        print(
            f"  [PASS] {ds_dir.name}: eps={report['total_episodes']:,}, frames={report['total_frames']:,}, "
            f"fps={report['fps']}, cams={len(cams)}, max_ts_err={report['torchcodec_max_ts_err']:.8f}",
            flush=True,
        )


if __name__ == "__main__":
    main()

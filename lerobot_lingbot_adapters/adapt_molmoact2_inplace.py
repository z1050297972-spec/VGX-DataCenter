#!/usr/bin/env python3
"""In-place LingBot-VLA 2.0 adapter for pre-filtered allenai/MolmoAct2-BimanualYAM-Dataset.

Because 100% of data & all-3-camera video shards in MolmoAct2 are single-task pure, we downloaded
ONLY the 4 pure hotel/tabletop PnP coarse tasks (12,454 episodes / 24.26M frames).
This script adapts the downloaded directory IN-PLACE with ZERO video copying or re-encoding:
  1. Keeps all downloaded AV1 (has_b_frames=0) MP4 shards and data parquet filenames untouched.
  2. Uses per-episode rich language instructions from `meta/tasks_annotated.parquet` (falling back
     to coarse task name if empty) and builds canonical `meta/tasks.parquet` (string DataFrame index).
  3. Rewrites downloaded `data/chunk-*/file-*.parquet` shards in `sorted(glob)` order so
     `episode_index` (0..12453), global `index` (0..total_frames-1), and `task_index` are strictly
     contiguous and match `lerobot==0.4.2`'s `load_nested_dataset` row order.
  4. Rebuilds `meta/episodes/chunk-000/file-000.parquet`, `meta/stats.json` (aggregating exact
     per-episode stats already stored in original `meta/episodes`, including image stats),
     and `meta/info.json` atomically in-place.
  5. Verifies finite values, exact row/episode counts, all referenced MP4s exist, and `torchcodec`
     approximate seek (`tolerance_s=1e-4`, `use_future_image=True`) passes on boundary shards.
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import datetime as dt
import errno
import json
import os
from pathlib import Path
import time

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq
from torchcodec.decoders import VideoDecoder

NFS_TRANSIENT = {errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR, errno.EPERM}

SELECTED_COARSE_TASKS = {
    "Sort waste into correct bins and load items into the dishwasher rack",
    "Sort waste into correct bins and load items into the dishwasher",
    "Sort waste into correct bins and load items into the dishwasher rack.",
    "Pack container",
}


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


def atomic_write_parquet(path: Path, obj) -> None:
    tmp = path.with_name(path.name + ".tmp")

    def _w():
        if isinstance(obj, pd.DataFrame):
            obj.to_parquet(tmp)
        else:
            pq.write_table(obj, tmp)
        os.replace(tmp, path)

    nfs_retry(_w)


def _to_nested_list(val):
    if isinstance(val, np.ndarray):
        return [_to_nested_list(x) for x in val.tolist()]
    if isinstance(val, (list, tuple)):
        return [_to_nested_list(x) for x in val]
    return val


def aggregate_meta_stats(ep_df: pd.DataFrame, feature_keys: list[str]) -> dict:
    """Aggregate exact dataset-level meta/stats.json from per-episode stats/* columns."""
    out = {}
    for feat in feature_keys:
        c_col = f"stats/{feat}/count"
        m_col = f"stats/{feat}/mean"
        s_col = f"stats/{feat}/std"
        mn_col = f"stats/{feat}/min"
        mx_col = f"stats/{feat}/max"
        if not all(col in ep_df.columns for col in (c_col, m_col, s_col, mn_col, mx_col)):
            continue
        counts = np.stack([np.asarray(_to_nested_list(x), dtype=np.float64) for x in ep_df[c_col].tolist()], axis=0)
        means = np.stack([np.asarray(_to_nested_list(x), dtype=np.float64) for x in ep_df[m_col].tolist()], axis=0)
        stds = np.stack([np.asarray(_to_nested_list(x), dtype=np.float64) for x in ep_df[s_col].tolist()], axis=0)
        mins = np.stack([np.asarray(_to_nested_list(x), dtype=np.float64) for x in ep_df[mn_col].tolist()], axis=0)
        maxs = np.stack([np.asarray(_to_nested_list(x), dtype=np.float64) for x in ep_df[mx_col].tolist()], axis=0)

        tot_c = counts.sum(axis=0)
        # Broadcast counts to match means shape
        w = counts
        while w.ndim < means.ndim:
            w = w[..., None]
        tot_w = tot_c
        while tot_w.ndim < means.ndim - 1:
            tot_w = tot_w[..., None]
        mean = (means * w).sum(axis=0) / np.maximum(tot_w, 1.0)
        var = ((stds ** 2 + (means - mean[None, ...]) ** 2) * w).sum(axis=0) / np.maximum(tot_w, 1.0)
        std = np.sqrt(np.maximum(var, 0.0))
        out[feat] = {
            "min": mins.min(axis=0).tolist(),
            "max": maxs.max(axis=0).tolist(),
            "mean": mean.tolist(),
            "std": std.tolist(),
            "count": [int(round(float(tot_c.flat[0])))],
        }
    return out


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("ds_dir", type=Path)
    args = parser.parse_args()
    ds_dir = args.ds_dir.resolve()
    marker = ds_dir / ".lingbot_adapted.json"
    if marker.exists():
        print(f"[SKIP] Already adapted: {marker}", flush=True)
        return

    print(f"=== Adapting MolmoAct2 in-place: {ds_dir} ===", flush=True)
    warm_nfs_dir(ds_dir / "meta")
    info_p = ds_dir / "meta/info.json"
    info = json.loads(nfs_retry(info_p.read_text, encoding="utf-8"))

    # Save backup of original meta/info.json & meta/episodes parquet schema in memory before overwriting
    ep_pq = ds_dir / "meta/episodes/chunk-000/file-000.parquet"
    warm_nfs_dir(ep_pq.parent)
    ep_df = nfs_retry(pd.read_parquet, ep_pq)
    print(f"  Loaded original meta/episodes: {len(ep_df):,} rows", flush=True)

    # Load rich per-episode annotations if present
    ann_p = ds_dir / "meta/tasks_annotated.parquet"
    ep2ann: dict[int, str] = {}
    if ann_p.exists():
        ann_df = nfs_retry(pd.read_parquet, ann_p)
        ep_idxs = ann_df["episode_index"].tolist() if "episode_index" in ann_df.columns else ann_df.index.tolist()
        for ep_i, txt in zip(ep_idxs, ann_df["task"].tolist()):
            if isinstance(txt, str) and txt.strip():
                ep2ann[int(ep_i)] = txt.strip()
        print(f"  Loaded tasks_annotated.parquet: {len(ep2ann):,} annotated episodes", flush=True)

    # Filter episodes to the 4 pure hotel/tabletop PnP tasks
    def get_coarse(tval) -> str:
        if isinstance(tval, (list, np.ndarray)) and len(tval) > 0:
            return str(tval[0])
        return str(tval)

    mask = ep_df["tasks"].map(lambda x: get_coarse(x) in SELECTED_COARSE_TASKS)
    kept_df = ep_df[mask].copy()
    # Sort strictly by (data/chunk_index, data/file_index, episode_index) so order matches
    # `sorted((ds_dir / "data").glob("*/*.parquet"))` used by lerobot 0.4.2 load_nested_dataset!
    kept_df = kept_df.sort_values(["data/chunk_index", "data/file_index", "episode_index"]).reset_index(drop=True)
    n_eps = len(kept_df)
    assert n_eps == 12454, f"Expected 12454 kept MolmoAct2 episodes, got {n_eps}"
    print(f"  Filtered to {n_eps:,} pure hotel PnP episodes", flush=True)

    # Build canonical task list from rich per-episode annotations (fallback to coarse task)
    old_to_new_ep: dict[int, int] = {}
    ep_new_task_str: list[str] = []
    for new_ep, row in kept_df.iterrows():
        old_ep = int(row["episode_index"])
        old_to_new_ep[old_ep] = int(new_ep)
        coarse = get_coarse(row["tasks"])
        rich = ep2ann.get(old_ep, coarse)
        ep_new_task_str.append(rich)

    unique_tasks = sorted(set(ep_new_task_str))
    task_to_idx = {t: i for i, t in enumerate(unique_tasks)}
    old_ep_to_new_task_idx = {
        int(kept_df.at[i, "episode_index"]): task_to_idx[ep_new_task_str[i]]
        for i in range(n_eps)
    }
    print(f"  Built {len(unique_tasks):,} unique annotated task strings", flush=True)

    # Verify exact downloaded data parquet files match kept_df shards 1-to-1
    expected_data_rels = sorted({
        f"data/chunk-{int(c):03d}/file-{int(f):03d}.parquet"
        for c, f in zip(kept_df["data/chunk_index"].tolist(), kept_df["data/file_index"].tolist())
    })
    actual_data_files = sorted((ds_dir / "data").glob("*/*.parquet"))
    actual_data_rels = [p.relative_to(ds_dir).as_posix() for p in actual_data_files]
    assert actual_data_rels == expected_data_rels, (
        f"Downloaded data shards mismatch! actual={len(actual_data_rels)} vs expected={len(expected_data_rels)}"
    )

    # In-place reindex every downloaded data parquet shard in exact sorted filename order (crash/resume-safe)
    ckpt_p = ds_dir / "meta/.molmoact2_reindexed_shards.jsonl"
    done_shards: dict[str, dict] = {}
    if ckpt_p.exists():
        for ln in nfs_retry(ckpt_p.read_text, encoding="utf-8").splitlines():
            if ln.strip():
                rec = json.loads(ln)
                done_shards[rec["rel"]] = rec
        print(f"  Resuming data reindex from checkpoint: {len(done_shards)}/{len(actual_data_files)} shards already done", flush=True)

    global_idx = 0
    ep_from_to: dict[int, tuple[int, int]] = {}
    for si, dp in enumerate(actual_data_files):
        rel_dp = dp.relative_to(ds_dir).as_posix()
        if si % 100 == 0:
            warm_nfs_dir(dp.parent)
            print(f"  [data reindex] {si}/{len(actual_data_files)} shards | frames={global_idx:,}", flush=True)
        if rel_dp in done_shards:
            rec = done_shards[rel_dp]
            assert int(rec["start_global_idx"]) == global_idx, (
                f"Checkpoint drift at {rel_dp}: {rec['start_global_idx']} != {global_idx}"
            )
            for ne_s, (f0, f1) in rec["ep_ranges"].items():
                ne = int(ne_s)
                if ne in ep_from_to:
                    prev_0, prev_1 = ep_from_to[ne]
                    assert prev_1 == f0, f"Discontiguous episode {ne} across shards"
                    ep_from_to[ne] = (prev_0, f1)
                else:
                    ep_from_to[ne] = (f0, f1)
            global_idx += int(rec["num_rows"])
            continue

        tbl = nfs_retry(pq.read_table, dp)
        n = tbl.num_rows
        old_eps = tbl["episode_index"].to_numpy(zero_copy_only=False)
        # Validate every row belongs to a kept episode and finite state/action
        new_eps = np.empty(n, dtype=np.int64)
        new_tidx = np.empty(n, dtype=np.int64)
        new_gidx = np.arange(global_idx, global_idx + n, dtype=np.int64)
        shard_ep_ranges: dict[str, list[int]] = {}

        # Group contiguous episode runs within shard
        change = np.flatnonzero(old_eps[1:] != old_eps[:-1]) + 1
        starts = np.concatenate(([0], change))
        ends = np.concatenate((change, [n]))
        for s_i, e_i in zip(starts, ends):
            oe = int(old_eps[s_i])
            if oe not in old_to_new_ep:
                raise RuntimeError(f"Impure data shard {dp}: found unkept episode {oe}")
            ne = old_to_new_ep[oe]
            nt = old_ep_to_new_task_idx[oe]
            new_eps[s_i:e_i] = ne
            new_tidx[s_i:e_i] = nt
            f0 = global_idx + int(s_i)
            f1 = global_idx + int(e_i)
            shard_ep_ranges[str(ne)] = [f0, f1]
            if ne in ep_from_to:
                prev_0, prev_1 = ep_from_to[ne]
                assert prev_1 == f0, f"Discontiguous episode {ne} across shards"
                ep_from_to[ne] = (prev_0, f1)
            else:
                ep_from_to[ne] = (f0, f1)

        # Verify finite state & action
        for col_name in ("observation.state", "action"):
            arr = tbl[col_name].combine_chunks().flatten().to_numpy(zero_copy_only=False)
            assert np.isfinite(arr).all(), f"Non-finite values in {dp}:{col_name}"

        # Replace episode_index, index, task_index in-place preserving exact Arrow schema
        cols = []
        for col_name in tbl.column_names:
            if col_name == "episode_index":
                cols.append(pa.array(new_eps, type=tbl.schema.field(col_name).type))
            elif col_name == "index":
                cols.append(pa.array(new_gidx, type=tbl.schema.field(col_name).type))
            elif col_name == "task_index":
                cols.append(pa.array(new_tidx, type=tbl.schema.field(col_name).type))
            else:
                cols.append(tbl[col_name])
        new_tbl = pa.Table.from_arrays(cols, schema=tbl.schema)
        atomic_write_parquet(dp, new_tbl)

        rec_line = json.dumps({
            "rel": rel_dp,
            "start_global_idx": global_idx,
            "num_rows": n,
            "ep_ranges": shard_ep_ranges,
        }) + "\n"

        def _append_ckpt():
            with open(ckpt_p, "a", encoding="utf-8") as fp:
                fp.write(rec_line)

        nfs_retry(_append_ckpt)
        global_idx += n

    assert len(ep_from_to) == n_eps, f"Indexed {len(ep_from_to)} episodes != {n_eps}"
    print(f"  [data reindex DONE] {len(actual_data_files)} shards, {global_idx:,} total frames", flush=True)

    # Update kept_df metadata columns in-place
    kept_df["episode_index"] = np.arange(n_eps, dtype=np.int64)
    kept_df["tasks"] = [[t] for t in ep_new_task_str]
    kept_df["dataset_from_index"] = [ep_from_to[i][0] for i in range(n_eps)]
    kept_df["dataset_to_index"] = [ep_from_to[i][1] for i in range(n_eps)]
    # Verify length consistency
    for i in range(n_eps):
        expected_len = ep_from_to[i][1] - ep_from_to[i][0]
        assert int(kept_df.at[i, "length"]) == expected_len, (
            f"Episode {i} length mismatch: meta={kept_df.at[i, 'length']} vs data={expected_len}"
        )
    # Also update meta/episodes/chunk_index and file_index to 0/0
    if "meta/episodes/chunk_index" in kept_df.columns:
        kept_df["meta/episodes/chunk_index"] = np.int64(0)
    if "meta/episodes/file_index" in kept_df.columns:
        kept_df["meta/episodes/file_index"] = np.int64(0)

    # Verify all referenced video shards exist on disk + torchcodec boundary check
    cams = [k for k, v in info["features"].items() if v.get("dtype") == "video"]
    fps = float(info["fps"])
    max_ts_err = 0.0
    checked_vids = 0
    for cam in cams:
        c_col = kept_df[f"videos/{cam}/chunk_index"].tolist()
        f_col = kept_df[f"videos/{cam}/file_index"].tolist()
        t0_col = kept_df[f"videos/{cam}/from_timestamp"].tolist()
        t1_col = kept_df[f"videos/{cam}/to_timestamp"].tolist()
        seen_dirs: dict[Path, set[str]] = {}
        for ch_i, fi_i in zip(c_col, f_col):
            vp = ds_dir / info["video_path"].format(video_key=cam, chunk_index=int(ch_i), file_index=int(fi_i))
            if vp.parent not in seen_dirs:
                warm_nfs_dir(vp.parent)
                seen_dirs[vp.parent] = set(os.listdir(vp.parent)) if vp.parent.is_dir() else set()
            assert vp.name in seen_dirs[vp.parent], f"Missing referenced video file: {vp}"
        # Test torchcodec approximate seek on 5 episodes across the dataset
        for idx in sorted({0, n_eps // 4, n_eps // 2, (3 * n_eps) // 4, n_eps - 1}):
            vp = ds_dir / info["video_path"].format(video_key=cam, chunk_index=int(c_col[idx]), file_index=int(f_col[idx]))
            t0, t1 = float(t0_col[idx]), float(t1_col[idx])
            for _att in range(4):
                try:
                    warm_nfs_dir(vp.parent)
                    dec = VideoDecoder(str(vp), device="cpu", seek_mode="approximate")
                    md = dec.metadata
                    q_ts = [t0, min(t0 + 49.0 / fps, max(t0, t1 - 1.0 / fps))]
                    f_idxs = [max(0, min(round(ts * md.average_fps), md.num_frames - 1)) for ts in q_ts]
                    norm_ts = [fi / md.average_fps for fi in f_idxs]
                    batch = dec.get_frames_at(indices=f_idxs)
                    break
                except (RuntimeError, OSError) as _e:
                    if _att == 3:
                        raise
                    time.sleep(0.3 * (_att + 1))
            pts = [p.item() for p in batch.pts_seconds]
            err = max(abs(a - b) for a, b in zip(norm_ts, pts))
            assert err < 1e-4, f"{vp} ep {idx}: torchcodec seek err={err} >= 1e-4"
            assert int(batch.data.max()) > 0
            max_ts_err = max(max_ts_err, err)
            checked_vids += 1

    # Write canonical meta/tasks.parquet, meta/episodes/chunk-000/file-000.parquet, meta/stats.json, meta/info.json
    tasks_df = pd.DataFrame(
        {"task_index": np.arange(len(unique_tasks), dtype=np.int64)},
        index=pd.Index(unique_tasks),
    )
    atomic_write_parquet(ds_dir / "meta/tasks.parquet", tasks_df)
    atomic_write_parquet(ep_pq, kept_df)

    new_stats = aggregate_meta_stats(kept_df, list(info["features"].keys()))
    if new_stats:
        atomic_write_json(ds_dir / "meta/stats.json", new_stats)

    info["total_episodes"] = int(n_eps)
    info["total_frames"] = int(global_idx)
    info["total_tasks"] = int(len(unique_tasks))
    info["splits"] = {"train": f"0:{n_eps}"}
    atomic_write_json(info_p, info)
    with suppress(OSError):
        ckpt_p.unlink()

    report = {
        "adapted_at": dt.datetime.now().astimezone().isoformat(),
        "fps": fps,
        "total_episodes": int(n_eps),
        "total_frames": int(global_idx),
        "total_tasks": int(len(unique_tasks)),
        "cameras": cams,
        "data_shards": len(actual_data_files),
        "torchcodec_checked_videos": checked_vids,
        "torchcodec_max_ts_err": max_ts_err,
    }
    atomic_write_json(marker, report)
    print(
        f"  [PASS] molmoact2_hotel_pnp adapted in-place: eps={n_eps:,}, frames={global_idx:,}, "
        f"tasks={len(unique_tasks):,}, max_ts_err={max_ts_err:.8f}",
        flush=True,
    )


if __name__ == "__main__":
    main()

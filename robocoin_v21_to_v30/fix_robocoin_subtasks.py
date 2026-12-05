#!/usr/bin/env python3
"""Atomic, crash-safe Plan A subtask `task_index` upgrader for Cobot_Magic & RMC-AIDA-L.

Rewrites ONLY `task_index` (int64) in data parquets + `meta/tasks.parquet` +
`meta/episodes/**/*.parquet` (`tasks`, `stats/task_index/*`) + `meta/stats.json`
(`task_index`) + `meta/info.json` (`total_tasks`):
  - Valid frames (~88.5% Cobot_Magic / ~94.8% RMC-AIDA-L): clean pure subtask
    from `annotations/subtask_annotations.jsonl` mapped via `subtask_annotation`
    int32 column (deduplicated, joined with "; " if >1 concurrent valid subtask).
  - Fallback frames (`null`, `End`, `end`, `Discard.`, `Static`, `abnormal`,
    `Abnormal`): spelling-fixed `global_task` from original `meta/tasks.parquet`.
  - Zero video changes, zero state/action changes -> no norm_stats recompute needed.
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import errno
import json
import os
import time
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

INVALID_SUBTASKS_LOWER = {"", "null", "none", "end", "discard", "discard.", "static", "abnormal"}

TYPO_FIXES = (
    ("thecoffee", "the coffee"),
    ("rulerin", "ruler in"),
    ("bottleupright", "bottle upright"),
    ("penholder", "pen holder"),
    ("teacupneatly", "teacup neatly"),
    ("basketdown", "basket down"),
    ("bin,straighten", "bin, straighten"),
)

_NFS_RETRY_DELAYS = (0.0, 0.05, 0.2, 0.5, 1.0, 2.0, 4.0)
_NFS_TRANSIENT = {errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR, errno.EPERM}


def _warm_nfs_dir(directory: Path) -> None:
    with suppress(OSError):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    with suppress(OSError), os.scandir(directory) as it:
        for e in it:
            with suppress(OSError):
                e.stat(follow_symlinks=False)


def nfs_retry(path: Path, fn):
    for attempt, delay in enumerate(_NFS_RETRY_DELAYS):
        if delay:
            time.sleep(delay)
        try:
            return fn()
        except OSError as exc:
            if exc.errno not in _NFS_TRANSIENT or attempt == len(_NFS_RETRY_DELAYS) - 1:
                raise
            _warm_nfs_dir(path.parent)
            if path.is_dir():
                _warm_nfs_dir(path)


def _fsync_write_bytes(tmp_path: Path, data: bytes) -> None:
    def _op():
        with open(tmp_path, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())

    nfs_retry(tmp_path, _op)


def _fsync_write_parquet(tmp_path: Path, table: pa.Table) -> None:
    def _op():
        with open(tmp_path, "wb") as f:
            pq.write_table(table, f, compression="snappy")
            f.flush()
            os.fsync(f.fileno())

    nfs_retry(tmp_path, _op)


def fix_typos(text: str) -> str:
    out = " ".join(text.strip().split())
    for bad, good in TYPO_FIXES:
        out = out.replace(bad, good)
    return out


def _stat_1d(vals: np.ndarray) -> dict[str, list]:
    x = np.asarray(vals, dtype=np.float64)
    n = int(len(x))
    assert n > 0
    mean = float(x.mean())
    std = float(np.sqrt(max(0.0, float(np.mean((x - mean) ** 2)))))
    return {
        "min": [float(x.min())],
        "max": [float(x.max())],
        "mean": [mean],
        "std": [std],
        "count": [n],
    }


def upgrade_dataset(ds_root: Path) -> None:
    print(f"\n=== Upgrading {ds_root.name} ===", flush=True)
    t0 = time.time()
    pid = os.getpid()

    info_path = ds_root / "meta/info.json"
    stats_path = ds_root / "meta/stats.json"
    tasks_path = ds_root / "meta/tasks.parquet"
    ann_path = ds_root / "annotations/subtask_annotations.jsonl"

    _warm_nfs_dir(ds_root / "meta")
    _warm_nfs_dir(ds_root / "annotations")
    info = json.loads(nfs_retry(info_path, lambda: info_path.read_text(encoding="utf-8")))
    old_tasks_df = nfs_retry(tasks_path, lambda: pd.read_parquet(tasks_path))
    old_id_to_text = {int(idx): fix_typos(str(text)) for text, idx in zip(old_tasks_df.index, old_tasks_df["task_index"])}

    # Idempotency guard
    if int(info["total_tasks"]) > 10:
        print(f"  Already upgraded (total_tasks={info['total_tasks']}); skipping.", flush=True)
        return

    ann_lines = [
        json.loads(line)
        for line in nfs_retry(ann_path, lambda: ann_path.read_text(encoding="utf-8")).splitlines()
        if line.strip()
    ]
    sub_map: dict[int, str | None] = {}
    for row in ann_lines:
        s_idx = int(row["subtask_index"])
        s_txt = " ".join(str(row["subtask"]).strip().split())
        if s_txt.lower() in INVALID_SUBTASKS_LOWER:
            sub_map[s_idx] = None
        else:
            sub_map[s_idx] = s_txt

    data_files = sorted(p for p in (ds_root / "data").rglob("*.parquet") if not p.name.startswith("."))
    ep_files = sorted(p for p in (ds_root / "meta/episodes").rglob("*.parquet") if not p.name.startswith("."))
    assert data_files and ep_files

    unique_tasks: list[str] = []
    task_to_id: dict[str, int] = {}
    ep_task_ids: dict[int, list[int]] = {}
    ep_task_seen: dict[int, set[int]] = {}
    ep_tid_chunks: dict[int, list[np.ndarray]] = {}
    all_tids_list: list[np.ndarray] = []

    valid_frames = 0
    fallback_frames = 0
    multi_frames = 0
    total_rows = 0
    staged_pairs: list[tuple[Path, Path]] = []

    try:
        for df_path in data_files:
            tbl = nfs_retry(df_path, lambda p=df_path: pq.read_table(p))
            n = tbl.num_rows
            total_rows += n

            ep_col = tbl["episode_index"].to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
            old_tids = tbl["task_index"].to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
            sub_arr = np.vstack(tbl["subtask_annotation"].to_numpy(zero_copy_only=False))

            # Fast unique tuple cache (only ~200-500 distinct (sub_row, old_tid) combos across millions of rows!)
            combo_cache: dict[tuple[int, ...], int] = {}
            new_tids = np.empty(n, dtype=np.int64)
            for i in range(n):
                key = (*sub_arr[i].tolist(), int(old_tids[i]))
                tid = combo_cache.get(key)
                if tid is None:
                    valid_texts: list[str] = []
                    seen_local: set[str] = set()
                    for s_id in key[:-1]:
                        txt = sub_map.get(s_id)
                        if txt is not None and txt not in seen_local:
                            seen_local.add(txt)
                            valid_texts.append(txt)
                    if valid_texts:
                        prompt = "; ".join(valid_texts)
                    else:
                        prompt = old_id_to_text[key[-1]]
                    tid = task_to_id.get(prompt)
                    if tid is None:
                        tid = len(unique_tasks)
                        task_to_id[prompt] = tid
                        unique_tasks.append(prompt)
                    combo_cache[key] = tid
                new_tids[i] = tid

            # Tally valid/fallback/multi from cache
            # Re-derive per-tid category once
            all_tids_list.append(new_tids)

            if n > 0:
                change = np.flatnonzero(ep_col[1:] != ep_col[:-1]) + 1
                starts = np.concatenate(([0], change))
                ends = np.concatenate((change, [n]))
                for s, e in zip(starts, ends):
                    ep_id = int(ep_col[int(s)])
                    seg_tids = new_tids[int(s) : int(e)]
                    ep_tid_chunks.setdefault(ep_id, []).append(seg_tids)
                    seen_set = ep_task_seen.setdefault(ep_id, set())
                    ord_list = ep_task_ids.setdefault(ep_id, [])
                    for t_val in seg_tids.tolist():
                        if t_val not in seen_set:
                            seen_set.add(t_val)
                            ord_list.append(t_val)

            # Replace ONLY task_index column, preserving exact schema of every column
            new_cols = [
                pa.array(new_tids, type=tbl.schema.field("task_index").type) if c == "task_index" else tbl[c]
                for c in tbl.column_names
            ]
            new_tbl = pa.Table.from_arrays(new_cols, schema=tbl.schema)
            assert new_tbl.num_rows == n

            tmp_df = df_path.with_name(f".{df_path.name}.subtask.{pid}.part")
            _fsync_write_parquet(tmp_df, new_tbl)
            assert nfs_retry(tmp_df, lambda p=tmp_df: pq.read_metadata(p)).num_rows == n
            staged_pairs.append((tmp_df, df_path))

        assert total_rows == int(info["total_frames"]), f"Row mismatch: {total_rows} != {info['total_frames']}"

        # Compute summary counts
        fallback_set = set(old_id_to_text.values())
        all_tids = np.concatenate(all_tids_list)
        uniq_ids, counts = np.unique(all_tids, return_counts=True)
        for uid, cnt in zip(uniq_ids.tolist(), counts.tolist()):
            txt = unique_tasks[uid]
            if txt in fallback_set:
                fallback_frames += cnt
            else:
                valid_frames += cnt
                if "; " in txt:
                    multi_frames += cnt

        # Verify no typos or invalid strings remain in unique_tasks
        for t in unique_tasks:
            assert t.strip().lower() not in INVALID_SUBTASKS_LOWER, f"Invalid task leaked: {t!r}"
            for bad, _ in TYPO_FIXES:
                assert bad not in t, f"Typo {bad!r} still present in {t!r}"

        # Stage meta/tasks.parquet
        df_tasks = pd.DataFrame(
            {"task_index": np.arange(len(unique_tasks), dtype=np.int64)},
            index=pd.Index(unique_tasks, name="task"),
        )
        tmp_tasks = tasks_path.with_name(f".tasks.parquet.subtask.{pid}.part")

        def _write_tasks():
            with open(tmp_tasks, "wb") as f:
                df_tasks.to_parquet(f)
                f.flush()
                os.fsync(f.fileno())

        nfs_retry(tmp_tasks, _write_tasks)
        staged_pairs.append((tmp_tasks, tasks_path))

        # Stage meta/episodes
        ep_checked = 0
        for ep_path in ep_files:
            etbl = nfs_retry(ep_path, lambda p=ep_path: pq.read_table(p))
            ep_ids = etbl["episode_index"].to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
            new_tasks_col: list[list[str]] = []
            s_min, s_max, s_mean, s_std, s_cnt = [], [], [], [], []
            for eid in ep_ids.tolist():
                t_arr = (
                    ep_tid_chunks[eid][0]
                    if len(ep_tid_chunks[eid]) == 1
                    else np.concatenate(ep_tid_chunks[eid])
                )
                st = _stat_1d(t_arr)
                s_min.append(st["min"])
                s_max.append(st["max"])
                s_mean.append(st["mean"])
                s_std.append(st["std"])
                s_cnt.append(st["count"])
                new_tasks_col.append([unique_tasks[t] for t in ep_task_ids[eid]])
                ep_checked += 1

            repl = {
                "tasks": pa.array(new_tasks_col, type=etbl.schema.field("tasks").type),
                "stats/task_index/min": pa.array(s_min, type=etbl.schema.field("stats/task_index/min").type),
                "stats/task_index/max": pa.array(s_max, type=etbl.schema.field("stats/task_index/max").type),
                "stats/task_index/mean": pa.array(s_mean, type=etbl.schema.field("stats/task_index/mean").type),
                "stats/task_index/std": pa.array(s_std, type=etbl.schema.field("stats/task_index/std").type),
                "stats/task_index/count": pa.array(s_cnt, type=etbl.schema.field("stats/task_index/count").type),
            }
            new_ep_cols = [repl[c] if c in repl else etbl[c] for c in etbl.column_names]
            new_etbl = pa.Table.from_arrays(new_ep_cols, schema=etbl.schema)
            tmp_ep = ep_path.with_name(f".{ep_path.name}.subtask.{pid}.part")
            _fsync_write_parquet(tmp_ep, new_etbl)
            staged_pairs.append((tmp_ep, ep_path))

        assert ep_checked == int(info["total_episodes"])

        # Stage meta/stats.json
        stats = json.loads(nfs_retry(stats_path, lambda: stats_path.read_text(encoding="utf-8")))
        stats["task_index"] = _stat_1d(all_tids)
        tmp_stats = stats_path.with_name(f".stats.json.subtask.{pid}.part")
        _fsync_write_bytes(tmp_stats, (json.dumps(stats, indent=2) + "\n").encode("utf-8"))
        staged_pairs.append((tmp_stats, stats_path))

        # Stage meta/info.json (committed LAST!)
        info["total_tasks"] = len(unique_tasks)
        tmp_info = info_path.with_name(f".info.json.subtask.{pid}.part")
        _fsync_write_bytes(tmp_info, (json.dumps(info, indent=4) + "\n").encode("utf-8"))
        staged_pairs.append((tmp_info, info_path))

        # Atomic commit
        for tmp_p, dst_p in staged_pairs:
            nfs_retry(dst_p, lambda s=tmp_p, d=dst_p: os.replace(s, d))

        max_words = max(len(t.split()) for t in unique_tasks)
        print(
            f"  DONE {ds_root.name} in {time.time() - t0:.1f}s: "
            f"total_tasks={len(unique_tasks)} frames={total_rows:,} "
            f"valid_subtask={valid_frames:,} ({100*valid_frames/total_rows:.2f}%) "
            f"fallback_global={fallback_frames:,} ({100*fallback_frames/total_rows:.2f}%) "
            f"multi={multi_frames:,} max_words={max_words}",
            flush=True,
        )
    except Exception:
        for tmp_p, _ in staged_pairs:
            with suppress(OSError):
                tmp_p.unlink(missing_ok=True)
        raise


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "datasets",
        nargs="*",
        default=[
            "/mnt/nas_platform/Cobot_Magic_desktop_organization",
            "/mnt/nas_platform/RMC-AIDA-L_desktop_organization",
        ],
    )
    args = parser.parse_args()
    for d in args.datasets:
        if str(d).startswith("/mnt/nas_platform") and not os.path.ismount("/mnt/nas_platform"):
            raise RuntimeError("/mnt/nas_platform is not mounted!")
        upgrade_dataset(Path(d))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

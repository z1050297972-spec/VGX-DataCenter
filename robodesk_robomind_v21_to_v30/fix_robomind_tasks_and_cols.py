#!/usr/bin/env python3
"""Atomic, crash-safe, NFSv3-hardened RoboMIND v1.2 fixer (all 158 tasks).

For every task under /mnt/nas_platform/robomind_v1.2/<robot>/<task>:
  1. Reads normalized `global_instruction` per row (asserts 0 null/empty).
  2. Rewrites `task_index` (int64) in every data shard to match the true episode
     `global_instruction` instead of hardcoded 0.
  3. Strips the 4 redundant string columns (`global_instruction`,
     `global_instruction_dense`, `current_instruction`, `scene_description`)
     from data Parquet files and `meta/info.json["features"]`.
  4. Rebuilds `meta/tasks.parquet`, `meta/episodes/**/*.parquet` (`tasks` &
     `stats/task_index/*`), `meta/stats.json` (`task_index`), and `meta/info.json`
     (`total_tasks`).
  5. Stages ALL new files for a task first with fsync + verification, then
     performs a tight atomic `os.replace` batch so partial crashes can never
     lose `global_instruction`.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import suppress
import errno
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

DROP_COLS = (
    "global_instruction",
    "global_instruction_dense",
    "current_instruction",
    "scene_description",
)
INVALID_TEXTS = {"", "null", "none", "nan"}

_NFS_RETRY_DELAYS = (0.0, 0.05, 0.2, 0.5, 1.0, 2.0, 4.0)
_NFS_TRANSIENT = {errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR, errno.EPERM}
_REFRESH_LOCK = threading.Lock()
_REFRESHED_AT: dict[Path, float] = {}


def _warm_nfs_dir(directory: Path) -> None:
    with _REFRESH_LOCK:
        now = time.monotonic()
        if now - _REFRESHED_AT.get(directory, 0.0) < 0.8:
            return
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
        _REFRESHED_AT[directory] = time.monotonic()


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


def _list_parquets(root: Path) -> list[Path]:
    def _scandir(d: Path) -> list[tuple[Path, bool]]:
        def _op():
            with os.scandir(d) as it:
                return sorted((d / e.name, e.is_dir(follow_symlinks=False)) for e in it)

        return nfs_retry(d, _op)

    out: list[Path] = []
    stack = [root]
    while stack:
        cur = stack.pop()
        for child, is_dir in _scandir(cur):
            if is_dir:
                stack.append(child)
            elif child.suffix == ".parquet" and not child.name.startswith("."):
                out.append(child)
    return sorted(out)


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


def fix_one_task(task_dir: Path, pid: int) -> dict[str, Any]:
    robot = task_dir.parent.name
    name = task_dir.name
    info_path = task_dir / "meta/info.json"
    stats_path = task_dir / "meta/stats.json"
    tasks_path = task_dir / "meta/tasks.parquet"

    _warm_nfs_dir(task_dir / "meta")
    info = json.loads(nfs_retry(info_path, lambda: info_path.read_text(encoding="utf-8")))
    data_files = _list_parquets(task_dir / "data")
    ep_files = _list_parquets(task_dir / "meta/episodes")
    assert data_files, f"No data parquets in {task_dir}"
    assert ep_files, f"No episode parquets in {task_dir}"

    # Idempotency check
    first_schema = nfs_retry(data_files[0], lambda: pq.read_schema(data_files[0]))
    has_drop_in_info = any(c in info.get("features", {}) for c in DROP_COLS)
    has_drop_in_pq = any(c in first_schema.names for c in DROP_COLS)
    if not has_drop_in_info and not has_drop_in_pq:
        tp_df = nfs_retry(tasks_path, lambda: pd.read_parquet(tasks_path))
        assert len(tp_df) == int(info["total_tasks"]), (
            f"Already-stripped task {task_dir} has total_tasks mismatch: {len(tp_df)} != {info['total_tasks']}"
        )
        return {
            "task": f"{robot}/{name}",
            "status": "skipped",
            "total_frames": int(info["total_frames"]),
            "total_tasks": int(info["total_tasks"]),
            "bytes_saved": 0,
        }

    if "global_instruction" not in first_schema.names:
        raise RuntimeError(f"Missing global_instruction in {data_files[0]} while info.json still has DROP_COLS!")

    # Pass 1: read all data shards for this task (typical task has 1-2 shards, <150 MB RAM)
    unique_tasks: list[str] = []
    task_to_id: dict[str, int] = {}
    ep_task_ids: dict[int, list[int]] = {}
    ep_task_seen: dict[int, set[int]] = {}
    ep_tid_chunks: dict[int, list[np.ndarray]] = {}

    staged_pairs: list[tuple[Path, Path]] = []
    old_bytes = 0
    new_bytes = 0
    total_rows = 0
    all_tids_list: list[np.ndarray] = []

    try:
        for df_path in data_files:
            old_bytes += nfs_retry(df_path, lambda p=df_path: p.stat().st_size)
            tbl = nfs_retry(df_path, lambda p=df_path: pq.read_table(p))
            n = tbl.num_rows
            total_rows += n

            ep_col = tbl["episode_index"].to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
            gi_list = tbl["global_instruction"].to_pylist()
            new_tids = np.empty(n, dtype=np.int64)
            for i, raw in enumerate(gi_list):
                if raw is None:
                    raise ValueError(f"None global_instruction at {df_path} row {i}")
                norm = " ".join(str(raw).strip().split())
                if norm.lower() in INVALID_TEXTS:
                    raise ValueError(f"Invalid global_instruction {raw!r} at {df_path} row {i}")
                tid = task_to_id.get(norm)
                if tid is None:
                    tid = len(unique_tasks)
                    task_to_id[norm] = tid
                    unique_tasks.append(norm)
                new_tids[i] = tid

            all_tids_list.append(new_tids)

            # Group by contiguous episode runs (handles episodes split across shards)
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
                    for t_val in np.unique(seg_tids).tolist():
                        # preserve first-seen order within segment
                        pass
                    if len(seen_set) == 0 and np.all(seg_tids == seg_tids[0]):
                        t0 = int(seg_tids[0])
                        seen_set.add(t0)
                        ord_list.append(t0)
                    else:
                        for t_val in seg_tids.tolist():
                            if t_val not in seen_set:
                                seen_set.add(t_val)
                                ord_list.append(t_val)

            # Build stripped table with updated task_index
            keep_names = [c for c in tbl.column_names if c not in DROP_COLS]
            cols = []
            fields = []
            for cname in keep_names:
                if cname == "task_index":
                    cols.append(pa.array(new_tids, type=pa.int64()))
                    fields.append(pa.field("task_index", pa.int64()))
                else:
                    cols.append(tbl[cname])
                    fields.append(tbl.schema.field(cname))
            new_tbl = pa.Table.from_arrays(cols, schema=pa.schema(fields))
            assert new_tbl.num_rows == n

            tmp_df = df_path.with_name(f".{df_path.name}.fix.{pid}.part")
            _fsync_write_parquet(tmp_df, new_tbl)
            # Verify readable & row count matches
            meta_chk = nfs_retry(tmp_df, lambda p=tmp_df: pq.read_metadata(p))
            assert meta_chk.num_rows == n, f"Staged row mismatch {tmp_df}: {meta_chk.num_rows} != {n}"
            new_bytes += nfs_retry(tmp_df, lambda p=tmp_df: p.stat().st_size)
            staged_pairs.append((tmp_df, df_path))

        assert total_rows == int(info["total_frames"]), (
            f"Frame count mismatch in {task_dir}: {total_rows} != {info['total_frames']}"
        )
        assert len(unique_tasks) > 0

        # Stage meta/tasks.parquet
        df_tasks = pd.DataFrame(
            {"task_index": np.arange(len(unique_tasks), dtype=np.int64)},
            index=pd.Index(unique_tasks, name="task"),
        )
        tmp_tasks = tasks_path.with_name(f".tasks.parquet.fix.{pid}.part")

        def _write_tasks():
            with open(tmp_tasks, "wb") as f:
                df_tasks.to_parquet(f)
                f.flush()
                os.fsync(f.fileno())

        nfs_retry(tmp_tasks, _write_tasks)
        staged_pairs.append((tmp_tasks, tasks_path))

        # Stage meta/episodes/**/*.parquet
        ep_count_checked = 0
        for ep_path in ep_files:
            etbl = nfs_retry(ep_path, lambda p=ep_path: pq.read_table(p))
            ep_ids = etbl["episode_index"].to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
            new_tasks_col: list[list[str]] = []
            s_min, s_max, s_mean, s_std, s_cnt = [], [], [], [], []
            for eid in ep_ids.tolist():
                if eid not in ep_tid_chunks:
                    raise ValueError(f"Episode {eid} in {ep_path} missing from data parquets!")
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
                ep_count_checked += 1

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
            assert new_etbl.num_rows == etbl.num_rows

            tmp_ep = ep_path.with_name(f".{ep_path.name}.fix.{pid}.part")
            _fsync_write_parquet(tmp_ep, new_etbl)
            staged_pairs.append((tmp_ep, ep_path))

        assert ep_count_checked == int(info["total_episodes"]), (
            f"Episode count mismatch in {task_dir}: {ep_count_checked} != {info['total_episodes']}"
        )

        # Stage meta/stats.json
        stats = json.loads(nfs_retry(stats_path, lambda: stats_path.read_text(encoding="utf-8")))
        all_tids = all_tids_list[0] if len(all_tids_list) == 1 else np.concatenate(all_tids_list)
        stats["task_index"] = _stat_1d(all_tids)
        for c in DROP_COLS:
            stats.pop(c, None)
        tmp_stats = stats_path.with_name(f".stats.json.fix.{pid}.part")
        _fsync_write_bytes(tmp_stats, (json.dumps(stats, indent=2) + "\n").encode("utf-8"))
        staged_pairs.append((tmp_stats, stats_path))

        # Stage meta/info.json (committed LAST!)
        info["total_tasks"] = len(unique_tasks)
        for c in DROP_COLS:
            info["features"].pop(c, None)
        tmp_info = info_path.with_name(f".info.json.fix.{pid}.part")
        _fsync_write_bytes(tmp_info, (json.dumps(info, indent=4) + "\n").encode("utf-8"))
        staged_pairs.append((tmp_info, info_path))

        # Atomic commit of all staged files (data -> tasks -> episodes -> stats -> info)
        for tmp_p, dst_p in staged_pairs:
            nfs_retry(dst_p, lambda s=tmp_p, d=dst_p: os.replace(s, d))

        return {
            "task": f"{robot}/{name}",
            "status": "fixed",
            "total_frames": total_rows,
            "total_tasks": len(unique_tasks),
            "bytes_saved": old_bytes - new_bytes,
        }
    except Exception:
        for tmp_p, _ in staged_pairs:
            with suppress(OSError):
                tmp_p.unlink(missing_ok=True)
        raise


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default="/mnt/nas_platform/robomind_v1.2")
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()

    if not os.path.ismount("/mnt/nas_platform"):
        raise RuntimeError("/mnt/nas_platform is not mounted!")

    root = Path(args.root)
    tasks = sorted(
        t
        for r in root.iterdir()
        if r.is_dir() and not r.name.startswith(".")
        for t in r.iterdir()
        if t.is_dir() and not t.name.startswith(".")
    )
    print(f"Found {len(tasks)} RoboMIND tasks under {root} (workers={args.workers})", flush=True)
    t0 = time.time()
    pid = os.getpid()

    done = 0
    fixed = 0
    skipped = 0
    total_frames = 0
    total_saved = 0
    failures: list[tuple[str, str]] = []

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = {pool.submit(fix_one_task, t, pid): t for t in tasks}
        for fut in as_completed(futs):
            t = futs[fut]
            try:
                res = fut.result()
                done += 1
                if res["status"] == "fixed":
                    fixed += 1
                else:
                    skipped += 1
                total_frames += res["total_frames"]
                total_saved += res["bytes_saved"]
                if done % 20 == 0 or done == len(tasks):
                    print(
                        f"[{done}/{len(tasks)}] fixed={fixed} skipped={skipped} "
                        f"frames={total_frames:,} saved={total_saved / 1e6:.1f} MB "
                        f"elapsed={time.time() - t0:.1f}s (last={res['task']} tasks={res['total_tasks']})",
                        flush=True,
                    )
            except Exception as exc:
                failures.append((f"{t.parent.name}/{t.name}", repr(exc)))
                print(f"[FAIL] {t.parent.name}/{t.name}: {exc!r}", flush=True)

    print(
        f"\nSUMMARY: total={len(tasks)} fixed={fixed} skipped={skipped} "
        f"failures={len(failures)} frames={total_frames:,} "
        f"parquet_bytes_saved={total_saved / 1e6:.1f} MB elapsed={time.time() - t0:.1f}s",
        flush=True,
    )
    if failures:
        for k, err in failures:
            print(f"  FAIL {k}: {err}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

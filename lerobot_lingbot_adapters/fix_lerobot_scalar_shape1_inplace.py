#!/usr/bin/env python3
"""In-place fixer for LeRobot v3.0 `shape: [1]` scalar parquet columns (`lerobot==0.4.2`).

In `lerobot==0.4.2`, `get_hf_features_from_features` maps any feature with `shape == (1,)` to
scalar `datasets.Value(dtype=...)` (e.g. Arrow `float32`). Datasets whose parquets store those
columns as 1-element `list<double>` or `fixed_size_list<float>[1]` (such as RW-RL R1-Lite
gripper columns or HABIT v3.0 gripper columns) raise:
  TypeError: Couldn't cast array of type list<element: double> to float
when loaded by `LeRobotDataset`.

This script checks every `data/*/*.parquet` in each dataset directory in parallel and atomically
flattens ONLY `shape==[1]` list columns to scalar `float32` (or `int64`) in-place with zero
video changes and zero duplicate copies.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import errno
import json
import os
from pathlib import Path
import time

import pyarrow as pa
import pyarrow.parquet as pq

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
            for a in args:
                if isinstance(a, Path):
                    warm_nfs_dir(a.parent)
            time.sleep(delays[attempt])


def fix_one_parquet(pq_path: Path, shape1_cols: dict[str, str]) -> bool:
    sch = nfs_retry(pq.read_schema, pq_path, _warm_dir=pq_path.parent)
    need_fix = [
        c for c in shape1_cols
        if c in sch.names and (pa.types.is_list(sch.field(c).type) or pa.types.is_fixed_size_list(sch.field(c).type))
    ]
    if not need_fix:
        return False

    tbl = nfs_retry(pq.read_table, pq_path, _warm_dir=pq_path.parent)
    new_cols = []
    new_fields = []
    for name in tbl.column_names:
        if name in need_fix:
            dt = shape1_cols[name]
            target_t = pa.int64() if dt == "int64" else pa.float32()
            ch = tbl[name].combine_chunks()
            flat = ch.flatten()
            assert len(flat) == tbl.num_rows, f"{pq_path}:{name} len(flat)={len(flat)} != {tbl.num_rows}"
            casted = flat.cast(target_t)
            new_cols.append(casted)
            new_fields.append(pa.field(name, target_t))
        else:
            new_cols.append(tbl[name])
            new_fields.append(tbl.schema.field(name))

    new_tbl = pa.Table.from_arrays(new_cols, schema=pa.schema(new_fields))
    tmp = pq_path.with_name(pq_path.name + ".scalarfix.tmp")

    def _w():
        pq.write_table(new_tbl, tmp)
        os.replace(tmp, pq_path)

    nfs_retry(_w, _warm_dir=pq_path.parent)
    return True


def fix_dataset(ds_dir: Path, workers: int) -> None:
    ds_dir = ds_dir.resolve()
    warm_nfs_dir(ds_dir / "meta")
    info = json.loads(nfs_retry((ds_dir / "meta/info.json").read_text, encoding="utf-8"))
    shape1_cols = {
        k: v.get("dtype", "float32")
        for k, v in info["features"].items()
        if v.get("dtype") not in ("video", "image") and v.get("shape") in ([1], (1,))
    }
    data_dir = ds_dir / "data"
    warm_nfs_dir(data_dir)
    for sub in sorted(data_dir.iterdir()):
        if sub.is_dir():
            warm_nfs_dir(sub)
    pq_files = sorted(data_dir.glob("*/*.parquet"))
    assert pq_files, f"No data parquets in {ds_dir}"

    t0 = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        changed = sum(1 for ok in ex.map(lambda p: fix_one_parquet(p, shape1_cols), pq_files) if ok)
    el = time.monotonic() - t0
    print(f"[SCALAR-FIX] {ds_dir.name}: checked={len(pq_files)}, fixed_inplace={changed} ({el:.1f}s) | shape1_cols={sorted(shape1_cols)}", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("dataset_dirs", nargs="+", type=Path)
    parser.add_argument("--workers", type=int, default=8)
    args = parser.parse_args()
    for d in args.dataset_dirs:
        fix_dataset(d, args.workers)


if __name__ == "__main__":
    main()

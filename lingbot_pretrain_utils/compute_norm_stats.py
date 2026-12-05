#!/usr/bin/env python3
"""Vectorized PyArrow + lingbotvla.utils.normalize.RunningStats norm_stats calculator.

Produces statistics numerically identical to `lingbot-vla-v2/scripts/compute_norm_stats.py`
(with default `norm_merge_chunk_dim=True` and `chunk_size=50`), while running ~100-500x
faster on multi-column / multi-million-frame datasets (e.g. Galaxea 28.6M, RoboCasa 15M)
by reading Parquet columns directly via PyArrow instead of per-frame HuggingFace indexing.

Usage:
  /home/shawn/miniconda3/envs/lingbotvla/bin/python /mnt/pretrain_datasets/scripts/compute_norm_stats.py \
      --robot-name galaxea_r1lite_15hz \
      --manifest /mnt/pretrain_datasets/manifests/pretrain_all.txt \
      --robot-config-root /mnt/pretrain_datasets/robot_configs \
      --norm-path /mnt/pretrain_datasets/norm_stats/galaxea_r1lite_15hz.json \
      --ratio 0.1
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import errno
import gc
import os
import sys
import threading
import time
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import yaml

# Bounded read-only retry for UGREEN NAS NFSv3 cold-LOOKUP stale mode-0000 cache
_NFS_RETRY_DELAYS = (0.0, 0.05, 0.2, 0.5, 1.0, 2.0)
_NFS_TRANSIENT = {errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR, errno.EPERM}
_NFS_REFRESH_LOCK = threading.Lock()
_NFS_REFRESHED_AT: dict[Path, float] = {}


def _nfs_refresh_dir(directory: Path) -> None:
    """Read-only evict directory cache + READDIRPLUS to refresh stale NFSv3 LOOKUP attrs."""
    with _NFS_REFRESH_LOCK:
        now = time.monotonic()
        if now - _NFS_REFRESHED_AT.get(directory, 0.0) < 1.0:
            return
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
        _NFS_REFRESHED_AT[directory] = time.monotonic()


def _nfs_retry(path: Path, fn):
    for attempt, delay in enumerate(_NFS_RETRY_DELAYS):
        if delay:
            time.sleep(delay)
        try:
            return fn()
        except OSError as e:
            if e.errno not in _NFS_TRANSIENT or attempt == len(_NFS_RETRY_DELAYS) - 1:
                raise
            resolved = path
            with suppress(OSError, RuntimeError):
                resolved = path.resolve()
            _nfs_refresh_dir(resolved.parent)
            if resolved.is_dir():
                _nfs_refresh_dir(resolved)


def _list_parquet_files(data_dir: Path) -> list[Path]:
    def _scandir_retry(d: Path) -> list[tuple[Path, bool]]:
        def _op():
            with os.scandir(d) as it:
                return sorted((d / e.name, e.is_dir(follow_symlinks=False)) for e in it)

        return _nfs_retry(d, _op)

    out: list[Path] = []
    stack = [data_dir]
    while stack:
        cur = stack.pop()
        for child, is_dir in _scandir_retry(cur):
            if is_dir:
                stack.append(child)
            elif child.suffix == ".parquet":
                out.append(child)
    assert out, f"No parquet files found under {data_dir}"
    return sorted(out)


def _read_parquet_table(path: Path, columns: list[str]) -> pa.Table:
    def _read():
        with open(path, "rb") as fp:
            return pq.read_table(fp, columns=columns)

    return _nfs_retry(path, _read)


def parse_robot_config(yaml_path: Path):
    cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    states_spec = []
    actions_spec = []
    needed_cols = {"episode_index"}

    for entry in cfg.get("states", []):
        if isinstance(entry, str):
            states_spec.append((entry, [(entry, None, None)]))
            needed_cols.add(entry)
        else:
            k, v = next(iter(entry.items()))
            ok = v["origin_keys"]
            if isinstance(ok, str):
                states_spec.append((k, [(ok, None, None)]))
                needed_cols.add(ok)
            else:
                slices = []
                for item in ok:
                    col, rng = next(iter(item.items()))
                    slices.append((col, rng["start"], rng["end"]))
                    needed_cols.add(col)
                states_spec.append((k, slices))

    for entry in cfg.get("actions", []):
        k, v = next(iter(entry.items()))
        sub = bool(v.get("subtract_state", False))
        rel = v.get("relative_type", "quaternion_local")
        cfs = bool(v.get("convert_from_state", False))
        if sub and rel in {"quaternion", "quaternion_world", "quaternion_local"}:
            raise ValueError(f"Quaternion relative_type={rel!r} not handled by linear fast_compute_norm_stats")
        slices = []
        if not cfs:
            ok = v["origin_keys"]
            if isinstance(ok, str):
                slices.append((ok, None, None))
                needed_cols.add(ok)
            else:
                for item in ok:
                    col, rng = next(iter(item.items()))
                    slices.append((col, rng["start"], rng["end"]))
                    needed_cols.add(col)
        actions_spec.append((k, slices, sub, cfs))

    return states_spec, actions_spec, sorted(needed_cols)


def col_to_2d_float32(col_arrow) -> np.ndarray:
    """Convert an Arrow ChunkedArray (scalar, fixed_size_list, or list) to 2D float32 array (N, D)."""
    parts = []
    for c in col_arrow.chunks:
        t = c.type
        if pa.types.is_fixed_size_list(t) and c.null_count == 0:
            arr = c.flatten().to_numpy(zero_copy_only=False).astype(np.float32, copy=False)
            parts.append(arr.reshape(len(c), t.list_size))
        elif (pa.types.is_list(t) or pa.types.is_large_list(t)) and c.null_count == 0:
            flat = c.flatten().to_numpy(zero_copy_only=False).astype(np.float32, copy=False)
            if len(c) > 0 and len(flat) % len(c) == 0:
                d = len(flat) // len(c)
                offsets = c.offsets.to_numpy(zero_copy_only=False)
                if np.all(np.diff(offsets) == d):
                    parts.append(flat.reshape(len(c), d))
                    continue
            arr = np.vstack(c.to_numpy(zero_copy_only=False)).astype(np.float32, copy=False)
            parts.append(arr)
        else:
            py_or_np = c.to_numpy(zero_copy_only=False)
            if py_or_np.dtype == object:
                arr = np.vstack(py_or_np).astype(np.float32, copy=False)
            else:
                arr = py_or_np.astype(np.float32, copy=False)
            if arr.ndim == 1:
                arr = arr[:, None]
            parts.append(arr)
    return parts[0] if len(parts) == 1 else np.concatenate(parts, axis=0)


def assemble_feature(col_arrays: dict[str, np.ndarray], slices: list) -> np.ndarray:
    parts = []
    for col, s, e in slices:
        a = col_arrays[col]
        parts.append(a if s is None else a[:, s:e])
    return parts[0] if len(parts) == 1 else np.concatenate(parts, axis=-1)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-root", default="/home/shawn/桌面/lingbot-vla-v2")
    parser.add_argument("--robot-name", required=True)
    base_default = Path(__file__).resolve().parent.parent
    parser.add_argument(
        "--manifest",
        default=None,
        help="LingBot .txt manifest OR RDP 8601 /models PassedManifestExport .json (default: manifests/pretrain_all.txt)",
    )
    parser.add_argument("--dataset-id", action="append", default=[], help="Optional dataset_id filter for RDP JSON")
    parser.add_argument("--robot-type", action="append", default=[], help="Optional subset robot_type filter for RDP JSON")
    parser.add_argument("--robot-model", action="append", default=[], help="Optional dataset robot_model filter for RDP JSON")
    parser.add_argument("--pass-only", action="store_true", help="For RDP JSON, keep only verdict='pass' subsets")
    parser.add_argument("--only-ready", action="store_true", help="For RDP JSON, keep only pipeline_decision='ready' datasets")
    parser.add_argument("--exclude-stale", action="store_true", help="For RDP JSON, exclude freshness!='fresh' datasets")
    parser.add_argument("--fail-on-stale", action="store_true", help="For RDP JSON, abort if any matching dataset is not 'fresh'")
    parser.add_argument("--robot-config-root", default=str(base_default / "robot_configs"))
    parser.add_argument("--norm-path", default=None, help="Defaults to norm_stats/<robot_name>.json")
    parser.add_argument("--chunk-size", type=int, default=50)
    parser.add_argument("--ratio", type=float, default=1.0, help="Frame sampling ratio (0 < ratio <= 1.0)")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--io-workers", type=int, default=1, help="Parallel parquet reader threads per dataset")
    args = parser.parse_args()

    sys.path.insert(0, args.repo_root)
    import lingbotvla.utils.normalize as normalize

    if args.manifest is None:
        args.manifest = str(base_default / "manifests/pretrain_all.txt")
    if args.norm_path is None:
        args.norm_path = str(base_default / "norm_stats" / f"{args.robot_name}.json")
    ryaml = Path(args.robot_config_root) / f"{args.robot_name}.yaml"
    states_spec, actions_spec, needed_cols = parse_robot_config(ryaml)

    from rdp_manifest import load_dataset_paths

    ds_ids = {x.strip() for x in args.dataset_id if x.strip()} or None
    rtypes = {x.strip() for x in args.robot_type if x.strip()} or None
    rmodels = {x.strip() for x in args.robot_model if x.strip()} or None
    ds_paths = [
        Path(p)
        for p in load_dataset_paths(
            Path(args.manifest),
            robot_name=args.robot_name,
            dataset_ids=ds_ids,
            include_warn=not args.pass_only,
            robot_types=rtypes,
            robot_models=rmodels,
            only_ready=args.only_ready,
            exclude_stale=args.exclude_stale,
            fail_on_stale=args.fail_on_stale,
        )
    ]
    assert ds_paths, f"No entries for {args.robot_name} in {args.manifest}"

    state_keys = [k for k, _ in states_spec]
    action_keys = [k for k, _, _, _ in actions_spec]
    stats = {k: normalize.RunningStats() for k in action_keys + state_keys}
    rng = np.random.default_rng(args.seed)
    chunk_offsets = np.arange(args.chunk_size, dtype=np.int64)

    total_frames = 0
    used_frames = 0
    def process_episode_segment(seg_cols: dict[str, np.ndarray], ep_len: int) -> None:
        nonlocal total_frames, used_frames
        if ep_len <= 0:
            return
        total_frames += ep_len
        state_mats = {k: assemble_feature(seg_cols, sl) for k, sl in states_spec}
        action_mats = {
            k: (state_mats[k.replace("action.", "observation.state.")] if cfs else assemble_feature(seg_cols, sl))
            for k, sl, _, cfs in actions_spec
        }
        if args.ratio < 1.0:
            k_samp = max(1, int(round(ep_len * args.ratio)))
            if k_samp < ep_len:
                rel_t = np.sort(rng.choice(ep_len, size=k_samp, replace=False))
            else:
                rel_t = np.arange(ep_len, dtype=np.int64)
        else:
            rel_t = np.arange(ep_len, dtype=np.int64)

        used_frames += len(rel_t)
        for sk in state_keys:
            stats[sk].update(state_mats[sk][rel_t])
        for ak, _, sub, cfs in actions_spec:
            shift = 1 if cfs else 0
            idx = np.minimum(rel_t[:, None] + shift + chunk_offsets[None, :], ep_len - 1)
            a_chunk = action_mats[ak][idx]  # (B, chunk_size, D)
            if sub:
                sk = ak.replace("action.", "observation.state.")
                a_chunk = a_chunk - state_mats[sk][rel_t][:, None, :]
            stats[ak].update(a_chunk.reshape(-1, a_chunk.shape[-1]))

    data_cols = [c for c in needed_cols if c != "episode_index"]
    for ds_idx, ds_path in enumerate(ds_paths, 1):
        pq_files = _list_parquet_files(ds_path / "data")
        # Stream shard-by-shard in bounded batches with boundary episode carry-over (low RAM on 40M+ frame datasets)
        carry_ep: int | None = None
        carry_cols: dict[str, np.ndarray] | None = None
        batch_sz = max(1, min(args.io_workers, 4))

        for b_start in range(0, len(pq_files), batch_sz):
            b_files = pq_files[b_start : b_start + batch_sz]
            if len(b_files) > 1 and args.io_workers > 1:
                with ThreadPoolExecutor(max_workers=len(b_files)) as ex:
                    b_tables = list(ex.map(lambda f: _read_parquet_table(f, needed_cols), b_files))
            else:
                b_tables = [_read_parquet_table(f, needed_cols) for f in b_files]

            for local_i, tbl in enumerate(b_tables):
                shard_idx = b_start + local_i + 1
                ep_ids = tbl["episode_index"].to_numpy(zero_copy_only=False)
                col_arrays = {c: col_to_2d_float32(tbl[c]) for c in data_cols}
                del tbl

                n = len(ep_ids)
                if n == 0:
                    continue

                change = np.flatnonzero(ep_ids[1:] != ep_ids[:-1]) + 1
                starts = np.concatenate(([0], change))
                ends = np.concatenate((change, [n]))

                for seg_i, (ep_s, ep_e) in enumerate(zip(starts, ends)):
                    ep_s_i, ep_e_i = int(ep_s), int(ep_e)
                    cur_ep = int(ep_ids[ep_s_i])
                    seg = {c: col_arrays[c][ep_s_i:ep_e_i] for c in data_cols}

                    if seg_i == 0 and carry_ep is not None:
                        if cur_ep == carry_ep:
                            seg = {c: np.concatenate([carry_cols[c], seg[c]], axis=0) for c in data_cols}
                            carry_ep = None
                            carry_cols = None
                        else:
                            process_episode_segment(carry_cols, len(carry_cols[data_cols[0]]))
                            carry_ep = None
                            carry_cols = None

                    if seg_i == len(starts) - 1:
                        carry_ep = cur_ep
                        carry_cols = {c: seg[c].copy() for c in data_cols}
                    else:
                        process_episode_segment(seg, len(seg[data_cols[0]]))

                del ep_ids, col_arrays
                if len(pq_files) > 20 and (shard_idx % 20 == 0 or shard_idx == len(pq_files)):
                    print(
                        f"[{args.robot_name}] shards {shard_idx}/{len(pq_files)} | used_frames={used_frames:,}/{total_frames:,}",
                        flush=True,
                    )
            del b_tables

        if carry_ep is not None and carry_cols is not None:
            process_episode_segment(carry_cols, len(carry_cols[data_cols[0]]))
            carry_ep = None
            carry_cols = None

        if ds_idx % 5 == 0 or ds_idx == len(ds_paths):
            print(f"[{args.robot_name}] datasets {ds_idx}/{len(ds_paths)} | used_frames={used_frames:,}/{total_frames:,}", flush=True)
        gc.collect()

    norm_stats = {k: st.get_statistics(chunk_size=None) for k, st in stats.items()}
    out_path = Path(args.norm_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    normalize.save(out_path, norm_stats, stats[state_keys[0]]._count)
    print(f"Saved {out_path} (state_count={stats[state_keys[0]]._count})")


if __name__ == "__main__":
    main()

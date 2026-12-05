#!/usr/bin/env python3
"""Streaming PyArrow RunningStats norm_stats calculator for EgoSuite-LightWheel (Eq. 1 camera-frame).

Applies the exact same LingBot-VLA 2.0 Eq. 1 anchor camera-frame transform T_{C_t <- W}
as FeatureTransform (`world_to_camera_pose_quaternion`) for each sampled anchor frame t:
  - p^{C_t}_{t+tau} = R_{C_t}^T (p^W_{t+tau} - t_{C_t})
  - q^{C_t}_{t+tau} = canonicalize(normalize(q_{C_t}^{-1} * q^W_{t+tau}))  [xyzw, qw >= 0]
for left & right wrists (14D), emitting bit-for-bit aligned statistics for:
  - `observation.state.end.position` (tau = 0)
  - `action.end.position`            (tau = 1 .. chunk_size, merged across chunk dim)

Usage (manifest mode):
  /home/shawn/miniconda3/envs/lingbotvla/bin/python /mnt/pretrain_datasets/scripts/compute_ego_norm_stats.py \
      --robot-name egosuite_human_30hz \
      --manifest /mnt/pretrain_datasets/manifests/pretrain_all.txt \
      --robot-config-root /mnt/pretrain_datasets/robot_configs \
      --norm-path /mnt/pretrain_datasets/norm_stats/egosuite_human_30hz.json \
      --ratio 0.1

Usage (direct dataset path mode, e.g. pilot):
  /home/shawn/miniconda3/envs/lingbotvla/bin/python /mnt/pretrain_datasets/scripts/compute_ego_norm_stats.py \
      --dataset-path /tmp/egosuite_pilot_test/data/egosuite_30hz \
      --robot-config /mnt/pretrain_datasets/robot_configs/egosuite_human_30hz.yaml \
      --norm-path /tmp/egosuite_pilot_test/egosuite_human_30hz.json \
      --ratio 1.0
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import errno
import gc
import os
from pathlib import Path
import sys
import threading
import time

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import torch
import yaml

# Bounded read-only retry for UGREEN NAS NFSv3 cold-LOOKUP stale mode-0000 cache
_NFS_RETRY_DELAYS = (0.0, 0.05, 0.2, 0.5, 1.0, 2.0)
_NFS_TRANSIENT = {errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR, errno.EPERM}
_NFS_REFRESH_LOCK = threading.Lock()
_NFS_REFRESHED_AT: dict[Path, float] = {}


def _nfs_refresh_dir(directory: Path) -> None:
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


def col_to_2d_float32(col_arrow) -> np.ndarray:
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
            parts.append(np.vstack(c.to_numpy(zero_copy_only=False)).astype(np.float32, copy=False))
        else:
            py_or_np = c.to_numpy(zero_copy_only=False)
            arr = np.vstack(py_or_np).astype(np.float32, copy=False) if py_or_np.dtype == object else py_or_np.astype(np.float32, copy=False)
            if arr.ndim == 1:
                arr = arr[:, None]
            parts.append(arr)
    return parts[0] if len(parts) == 1 else np.concatenate(parts, axis=0)


# Exact float32 PyTorch implementation matching lingbotvla.data.vla_data.ee_pose_transform
def _quat_normalize(q: torch.Tensor, eps: float = 1e-8) -> torch.Tensor:
    norm = torch.linalg.vector_norm(q, dim=-1, keepdim=True).clamp_min(eps)
    return q / norm


def _quat_canonicalize(q: torch.Tensor) -> torch.Tensor:
    sign = torch.where(q[..., 3:4] < 0, -1.0, 1.0)
    return q * sign


def _quat_inverse(q: torch.Tensor) -> torch.Tensor:
    inv = _quat_normalize(q).clone()
    inv[..., :3] = -inv[..., :3]
    return inv


def _quat_multiply(q1: torch.Tensor, q2: torch.Tensor) -> torch.Tensor:
    x1, y1, z1, w1 = q1.unbind(-1)
    x2, y2, z2, w2 = q2.unbind(-1)
    return torch.stack(
        [
            w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
            w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
            w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2,
            w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
        ],
        dim=-1,
    )


def _quat_rotate(q: torch.Tensor, v: torch.Tensor) -> torch.Tensor:
    q = _quat_normalize(q)
    v_quat = torch.cat([v, torch.zeros_like(v[..., :1])], dim=-1)
    return _quat_multiply(_quat_multiply(q, v_quat), _quat_inverse(q))[..., :3]


def world_to_camera_pose_quaternion(
    poses: torch.Tensor,
    camera_pose: torch.Tensor,
    pose_dim: int = 7,
) -> torch.Tensor:
    """Bit-for-bit identical Eq. 1 transform to lingbotvla.data.vla_data.ee_pose_transform."""
    total_dim = poses.shape[-1]
    assert total_dim % pose_dim == 0
    assert camera_pose.shape[-1] == pose_dim
    c_xyz = camera_pose[..., :3]
    c_q = _quat_normalize(camera_pose[..., 3:pose_dim])
    c_q_inv = _quat_inverse(c_q)
    parts = []
    for i in range(total_dim // pose_dim):
        s = i * pose_dim
        p_xyz = poses[..., s : s + 3]
        p_q = _quat_normalize(poses[..., s + 3 : s + pose_dim])
        rel_xyz = _quat_rotate(c_q_inv, p_xyz - c_xyz)
        rel_q = _quat_canonicalize(_quat_normalize(_quat_multiply(c_q_inv, p_q)))
        parts.append(torch.cat([rel_xyz, rel_q], dim=-1))
    return torch.cat(parts, dim=-1)


def parse_ego_robot_config(yaml_path: Path):
    cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    states_spec = []
    needed_cols = {"episode_index"}
    cam_spec_by_state: dict[str, tuple[str, int | None, int | None]] = {}

    for entry in cfg.get("states", []):
        k, v = next(iter(entry.items()))
        ok = v["origin_keys"]
        if isinstance(ok, str):
            slices = [(ok, None, None)]
            needed_cols.add(ok)
        else:
            slices = []
            for item in ok:
                col, rng = next(iter(item.items()))
                slices.append((col, rng["start"], rng["end"]))
                needed_cols.add(col)
        states_spec.append((k, slices))
        if v.get("camera_frame_transform", False):
            cp = v["camera_pose_key"]
            if isinstance(cp, str):
                cam_spec_by_state[k] = (cp, None, None)
                needed_cols.add(cp)
            else:
                col, rng = next(iter(cp.items()))
                cam_spec_by_state[k] = (col, rng["start"], rng["end"])
                needed_cols.add(col)

    actions_spec = []
    for entry in cfg.get("actions", []):
        k, v = next(iter(entry.items()))
        cfs = bool(v.get("convert_from_state", False))
        sub = bool(v.get("subtract_state", False))
        cam_tf = bool(v.get("camera_frame_transform", False))
        assert cfs, f"compute_ego_norm_stats expects convert_from_state=true for {k}"
        assert not sub, f"compute_ego_norm_stats expects subtract_state=false for {k}"
        if cam_tf and "camera_pose_key" in v:
            sk = k.replace("action.", "observation.state.")
            cp = v["camera_pose_key"]
            if isinstance(cp, str):
                cam_spec_by_state[sk] = (cp, None, None)
                needed_cols.add(cp)
            else:
                col, rng = next(iter(cp.items()))
                cam_spec_by_state[sk] = (col, rng["start"], rng["end"])
                needed_cols.add(col)
        actions_spec.append((k, k.replace("action.", "observation.state."), cam_tf))

    return states_spec, actions_spec, cam_spec_by_state, sorted(needed_cols)


def assemble_feature(col_arrays: dict[str, np.ndarray], slices: list) -> np.ndarray:
    parts = []
    for col, s, e in slices:
        a = col_arrays[col]
        parts.append(a if s is None else a[:, s:e])
    return parts[0] if len(parts) == 1 else np.concatenate(parts, axis=-1)


def main() -> None:
    parser = argparse.ArgumentParser(description="Compute Eq. 1 camera-frame norm_stats for EgoSuite-LightWheel.")
    parser.add_argument("--repo-root", default="/home/shawn/桌面/lingbot-vla-v2")
    parser.add_argument("--robot-name", default="egosuite_human_30hz")
    base_default = Path(__file__).resolve().parent.parent
    parser.add_argument("--manifest", default=None)
    parser.add_argument("--dataset-path", type=Path, action="append", default=None, help="Direct dataset path(s); bypasses manifest.")
    parser.add_argument("--robot-config-root", default=str(base_default / "robot_configs"))
    parser.add_argument("--robot-config", type=Path, default=None, help="Direct path to robot config yaml.")
    parser.add_argument("--norm-path", default=None, help="Output JSON path.")
    parser.add_argument("--chunk-size", type=int, default=50)
    parser.add_argument("--ratio", type=float, default=1.0, help="Frame sampling ratio (0 < ratio <= 1.0).")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--io-workers", type=int, default=1)
    parser.add_argument("--batch-anchors", type=int, default=1024, help="Anchor frames per vectorized Eq. 1 batch (bounds RAM).")
    args = parser.parse_args()

    sys.path.insert(0, args.repo_root)
    import lingbotvla.utils.normalize as normalize

    ryaml = args.robot_config if args.robot_config is not None else (Path(args.robot_config_root) / f"{args.robot_name}.yaml")
    if args.norm_path is None:
        args.norm_path = str(base_default / "norm_stats" / f"{args.robot_name}.json")

    states_spec, actions_spec, cam_spec_by_state, needed_cols = parse_ego_robot_config(ryaml)

    if args.dataset_path:
        ds_paths = [Path(p) for p in args.dataset_path]
    else:
        manifest = Path(args.manifest) if args.manifest else (base_default / "manifests/pretrain_all.txt")
        ds_paths = []
        for ln in manifest.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            rname, p = ln.split(" ", 1)
            if rname == args.robot_name:
                ds_paths.append(Path(p))
    assert ds_paths, f"No dataset paths resolved for {args.robot_name}"

    state_keys = [k for k, _ in states_spec]
    action_keys = [k for k, _, _ in actions_spec]
    stats = {k: normalize.RunningStats() for k in action_keys + state_keys}
    rng = np.random.default_rng(args.seed)
    chunk_offsets = np.arange(args.chunk_size + 1, dtype=np.int64)  # [0..chunk_size]

    total_frames = 0
    used_frames = 0
    data_cols = [c for c in needed_cols if c != "episode_index"]

    def process_episode_segment(seg_cols: dict[str, np.ndarray], ep_len: int) -> None:
        nonlocal total_frames, used_frames
        if ep_len <= 0:
            return
        total_frames += ep_len
        state_mats = {k: assemble_feature(seg_cols, sl) for k, sl in states_spec}

        if args.ratio < 1.0:
            k_samp = max(1, int(round(ep_len * args.ratio)))
            if k_samp < ep_len:
                rel_t = np.sort(rng.choice(ep_len, size=k_samp, replace=False))
            else:
                rel_t = np.arange(ep_len, dtype=np.int64)
        else:
            rel_t = np.arange(ep_len, dtype=np.int64)
        used_frames += len(rel_t)

        # Process anchor frames in bounded batches so peak RAM stays tiny
        for sk, _ in states_spec:
            ak = sk.replace("observation.state.", "action.")
            has_action = ak in stats
            w_mat = state_mats[sk]  # (ep_len, 14) float32
            cam_spec = cam_spec_by_state.get(sk)

            if cam_spec is not None:
                cam_col, cs, ce = cam_spec
                cam_mat = seg_cols[cam_col] if cs is None else seg_cols[cam_col][:, cs:ce]  # (ep_len, 7)

            for b0 in range(0, len(rel_t), args.batch_anchors):
                bt = rel_t[b0 : b0 + args.batch_anchors]
                idx = np.minimum(bt[:, None] + chunk_offsets[None, :], ep_len - 1)  # (B, chunk_size+1)
                w_chunk = torch.from_numpy(w_mat[idx])  # (B, chunk_size+1, 14) float32

                if cam_spec is not None:
                    cam_0 = torch.from_numpy(cam_mat[bt]).unsqueeze(1)  # (B, 1, 7) float32
                    w_chunk = world_to_camera_pose_quaternion(w_chunk, cam_0)

                s_batch = w_chunk[:, 0, :].numpy().astype(np.float64, copy=False)
                stats[sk].update(s_batch)
                if has_action:
                    a_batch = w_chunk[:, 1:, :].reshape(-1, w_chunk.shape[-1]).numpy().astype(np.float64, copy=False)
                    stats[ak].update(a_batch)

    t0 = time.perf_counter()
    for ds_idx, ds_path in enumerate(ds_paths, 1):
        pq_files = _list_parquet_files(ds_path / "data")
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
                if shard_idx % 20 == 0 or shard_idx == len(pq_files):
                    print(
                        f"[{args.robot_name}] shards {shard_idx}/{len(pq_files)} | "
                        f"used_frames={used_frames:,}/{total_frames:,} | elapsed={time.perf_counter()-t0:.1f}s",
                        flush=True,
                    )
            del b_tables

        if carry_ep is not None and carry_cols is not None:
            process_episode_segment(carry_cols, len(carry_cols[data_cols[0]]))
            carry_ep = None
            carry_cols = None
        gc.collect()

    norm_stats = {k: st.get_statistics(chunk_size=None) for k, st in stats.items()}
    out_path = Path(args.norm_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    normalize.save(out_path, norm_stats, stats[state_keys[0]]._count)
    print(
        f"Saved {out_path} (state_count={stats[state_keys[0]]._count:,}, "
        f"action_count={stats[action_keys[0]]._count:,}, elapsed={time.perf_counter()-t0:.1f}s)"
    )


if __name__ == "__main__":
    main()

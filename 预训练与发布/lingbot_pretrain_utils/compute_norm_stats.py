#!/usr/bin/env python3
"""Unified CPU/CUDA float64 Chan/Welford norm_stats calculator for LingBot-VLA 2.0.

Combines:
  1. Exact float64 Chan/Welford population statistics (`std = sqrt(M2 / count)`) on CPU or CUDA,
     with native quaternion relative pose transforms (`relative_pose_quaternion`), eliminating
     float32 `E[x^2] - E[x]^2` catastrophic cancellation.
  2. Full CLI & manifest compatibility with both LingBot `.txt` manifests and RDP 8601
     `PassedManifestExport` `.json` manifests (`--pass-only`, `--only-ready`, `--exclude-stale`,
     `--fail-on-stale`, `--dataset-id`, `--robot-type`, `--robot-model`), plus single-robot
     and `--all` batch modes (default `--ratio 1.0`).
  3. Hard mathematical invariants before saving:
       - finite values on all stats (no NaN / Inf)
       - constant dimensions (`min == max`) strictly satisfy `std == 0.0`
       - Popoviciu's bound: `std <= (max - min) / 2 + tol` for every dimension
     plus streaming per-dimension extremum coordinate tracking `(subset, episode_index,
     frame_index, dim)` and same-formula (`|ext - mean| / (std + 1e-6)`) extreme z-score
     reporting.
  4. LingBot-compatible top-level JSON (`norm_stats` + `count`) enriched with top-level
     `provenance` (`inputs`, `robot_config_sha256`, `algo_version`, `ratio`, `seed`,
     `chunk_size`, `total_frames`, `used_anchor_frames`, `feature_counts`), enabling exact
     content-addressed `--skip-existing` invalidation.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from contextlib import suppress
import errno
import gc
import hashlib
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import torch
import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dataset_seal import SEAL_FILENAME, SealError, read_seal_header  # noqa: E402
from rdp_manifest import is_rdp_json_manifest, load_manifest_entries  # noqa: E402

ALGO_VERSION = "fp64-chan-welford-v1"
DEFAULT_EXTREME_Z_THRESHOLD = 500.0
DEFAULT_REPO_ROOT = "/home/shawn/桌面/lingbot-vla-v2"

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


def _nfs_retry(path: Path, fn: Callable[[], Any]) -> Any:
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
        def _op() -> list[tuple[Path, bool]]:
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
    if not out:
        raise FileNotFoundError(f"No parquet files found under {data_dir}")
    return sorted(out)


def _read_parquet_table(path: Path, columns: list[str], optional_columns: list[str] = ()) -> pa.Table:
    def _read() -> pa.Table:
        with open(path, "rb") as fp:
            pf = pq.ParquetFile(fp)
            available = set(pf.schema_arrow.names)
            cols = list(columns) + [c for c in optional_columns if c in available and c not in columns]
            return pf.read(columns=cols)

    return _nfs_retry(path, _read)


def compute_robot_config_sha256(yaml_path: Path) -> str:
    """Compute canonical SHA-256 of robot_config schema (excluding path-only `norm_stats`)."""
    cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError(f"Invalid robot_config YAML (expected mapping): {yaml_path}")
    canonical_cfg = {k: v for k, v in cfg.items() if k != "norm_stats"}
    payload = json.dumps(canonical_cfg, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def parse_robot_config(yaml_path: Path):
    cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError(f"Invalid robot_config YAML (expected mapping): {yaml_path}")
    states_spec = []
    actions_spec = []
    needed_cols = {"episode_index"}

    for entry in cfg.get("states", []):
        if isinstance(entry, str):
            states_spec.append((entry, [(entry, None, None)]))
            needed_cols.add(entry)
        else:
            k, v = next(iter(entry.items()))
            if not isinstance(v, dict) or "origin_keys" not in v:
                states_spec.append((k, [(k, None, None)]))
                needed_cols.add(k)
                continue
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
        slices = []
        if not cfs:
            if "origin_keys" not in v:
                slices.append((k, None, None))
                needed_cols.add(k)
            else:
                ok = v["origin_keys"]
                if isinstance(ok, str):
                    slices.append((ok, None, None))
                    needed_cols.add(ok)
                else:
                    for item in ok:
                        col, rng = next(iter(item.items()))
                        slices.append((col, rng["start"], rng["end"]))
                        needed_cols.add(col)
        actions_spec.append((k, slices, sub, cfs, rel))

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


def validate_norm_stats_dict(
    norm_stats: dict[str, dict[str, Any]],
    *,
    popoviciu_tol: float = 1e-12,
    source_label: str = "norm_stats",
) -> None:
    """Enforce hard mathematical invariants on a norm_stats dictionary.

    Raises ValueError on:
      - non-finite values in any stat array
      - constant dimensions (`min == max`) with `std != 0.0`
      - Popoviciu's bound violation: `std > (max - min) / 2 + tol`
    """
    if not isinstance(norm_stats, dict) or not norm_stats:
        raise ValueError(f"{source_label}: norm_stats must be a non-empty mapping")

    required_stat_keys = ("mean", "std", "min", "max", "q01", "q02", "q98", "q99")
    for feat_key, stat_map in norm_stats.items():
        if not isinstance(stat_map, dict):
            raise ValueError(f"{source_label}:{feat_key}: expected dict of stat arrays")
        for sk in required_stat_keys:
            if sk not in stat_map:
                raise ValueError(f"{source_label}:{feat_key}: missing required stat key {sk!r}")
            arr = np.asarray(stat_map[sk], dtype=np.float64)
            if not np.isfinite(arr).all():
                bad_idx = np.where(~np.isfinite(arr))[0].tolist()
                raise ValueError(f"{source_label}:{feat_key}.{sk}: non-finite values at dims {bad_idx}")

        mn = np.asarray(stat_map["min"], dtype=np.float64)
        mx = np.asarray(stat_map["max"], dtype=np.float64)
        sd = np.asarray(stat_map["std"], dtype=np.float64)
        if mn.shape != mx.shape or mn.shape != sd.shape:
            raise ValueError(
                f"{source_label}:{feat_key}: stat shape mismatch min={mn.shape} max={mx.shape} std={sd.shape}"
            )
        if np.any(mn > mx):
            bad_d = np.where(mn > mx)[0].tolist()
            raise ValueError(f"{source_label}:{feat_key}: min > max on dims {bad_d}")
        if np.any(sd < 0.0):
            bad_d = np.where(sd < 0.0)[0].tolist()
            raise ValueError(f"{source_label}:{feat_key}: negative std on dims {bad_d}")

        const_mask = mn == mx
        if np.any(sd[const_mask] != 0.0):
            bad_d = np.where(const_mask & (sd != 0.0))[0].tolist()
            raise ValueError(
                f"{source_label}:{feat_key}: non-zero std on constant dims {bad_d}: std={sd[bad_d].tolist()}"
            )

        span = mx - mn
        bound = span / 2.0 + popoviciu_tol * np.maximum(1.0, span)
        if np.any(sd > bound):
            bad_d = np.where(sd > bound)[0].tolist()
            raise ValueError(
                f"{source_label}:{feat_key}: Popoviciu bound violated on dims {bad_d}: "
                f"std={sd[bad_d].tolist()} > (max-min)/2={bound[bad_d].tolist()}"
            )


class Float64RunningStats:
    """Exact float64 Chan/Welford population stats + 5000-bin quantile histogram + extremum tracker."""

    def __init__(
        self,
        device: torch.device,
        num_quantile_bins: int = 5000,
        feature_name: str = "",
    ):
        self.device = device
        self.num_bins = int(num_quantile_bins)
        self.feature_name = feature_name
        self._count: int = 0
        self._dim: int = 0
        self._mean: torch.Tensor | None = None
        self._m2: torch.Tensor | None = None
        self._min: torch.Tensor | None = None
        self._max: torch.Tensor | None = None
        self._hist: torch.Tensor | None = None
        self._edge_lo: torch.Tensor | None = None
        self._edge_hi: torch.Tensor | None = None
        self._dim_offsets: torch.Tensor | None = None
        self._min_locs: list[dict[str, Any] | None] = []
        self._max_locs: list[dict[str, Any] | None] = []

    @property
    def count(self) -> int:
        return self._count

    @torch.no_grad()
    def update_tensor(
        self,
        x_in: torch.Tensor,
        *,
        loc_resolver: Callable[[int, int, float], dict[str, Any]] | None = None,
    ) -> None:
        if x_in.ndim == 1:
            x_in = x_in.unsqueeze(-1)
        n_b, d = x_in.shape
        if n_b == 0:
            return
        x = x_in.to(device=self.device, dtype=torch.float64, non_blocking=False)

        if not bool(torch.isfinite(x).all().item()):
            bad = torch.nonzero(~torch.isfinite(x), as_tuple=False)[0].tolist()
            row_i, dim_i = int(bad[0]), int(bad[1])
            val = float(x[row_i, dim_i].item())
            loc_str = ""
            if loc_resolver is not None:
                loc = loc_resolver(row_i, dim_i, val)
                loc_str = f" at {loc}"
            raise ValueError(
                f"Non-finite value ({val}) in feature {self.feature_name or '<unnamed>'} dim={dim_i}{loc_str}"
            )

        b_min = x.amin(dim=0)
        b_max = x.amax(dim=0)
        b_const = b_min == b_max
        b_mean = torch.where(b_const, b_min, x.mean(dim=0))
        b_diff = x - b_mean
        b_m2 = torch.where(b_const, torch.zeros_like(b_mean), (b_diff * b_diff).sum(dim=0))

        if self._count == 0:
            self._dim = d
            self._count = n_b
            self._mean = b_mean
            self._m2 = b_m2
            self._min = b_min
            self._max = b_max
            self._edge_lo = self._min - 1e-10
            self._edge_hi = self._max + 1e-10
            self._hist = torch.zeros((d, self.num_bins), dtype=torch.float64, device=self.device)
            self._dim_offsets = (
                torch.arange(d, dtype=torch.int64, device=self.device).unsqueeze(0) * self.num_bins
            )
            self._min_locs = [None] * d
            self._max_locs = [None] * d
            if loc_resolver is not None:
                argmins = torch.argmin(x, dim=0).tolist()
                argmaxs = torch.argmax(x, dim=0).tolist()
                b_min_list = b_min.tolist()
                b_max_list = b_max.tolist()
                for dim_i in range(d):
                    self._min_locs[dim_i] = loc_resolver(int(argmins[dim_i]), dim_i, float(b_min_list[dim_i]))
                    self._max_locs[dim_i] = loc_resolver(int(argmaxs[dim_i]), dim_i, float(b_max_list[dim_i]))
        else:
            if d != self._dim:
                raise ValueError(f"Dimension mismatch for {self.feature_name}: expected {self._dim}, got {d}")
            min_improved = b_min < self._min
            max_improved = b_max > self._max
            new_min = torch.minimum(self._min, b_min)
            new_max = torch.maximum(self._max, b_max)
            changed_mask = min_improved | max_improved
            if bool(changed_mask.any().item()):
                self._rebin_dims(changed_mask, new_min, new_max)
                if loc_resolver is not None:
                    if bool(min_improved.any().item()):
                        for dim_i in torch.nonzero(min_improved, as_tuple=False).reshape(-1).tolist():
                            row_i = int(torch.argmin(x[:, dim_i]).item())
                            self._min_locs[dim_i] = loc_resolver(row_i, int(dim_i), float(b_min[dim_i].item()))
                    if bool(max_improved.any().item()):
                        for dim_i in torch.nonzero(max_improved, as_tuple=False).reshape(-1).tolist():
                            row_i = int(torch.argmax(x[:, dim_i]).item())
                            self._max_locs[dim_i] = loc_resolver(row_i, int(dim_i), float(b_max[dim_i].item()))

            both_const_same = (self._min == self._max) & b_const & (self._min == b_min)
            self._min = new_min
            self._max = new_max

            n_a = self._count
            n_tot = n_a + n_b
            delta = torch.where(both_const_same, torch.zeros_like(b_mean), b_mean - self._mean)
            self._mean = torch.where(both_const_same, new_min, self._mean + delta * (n_b / n_tot))
            self._m2 = torch.where(
                both_const_same,
                torch.zeros_like(self._m2),
                self._m2 + b_m2 + (delta * delta) * (n_a * (n_b / n_tot)),
            )
            self._count = n_tot

        span = (self._edge_hi - self._edge_lo).clamp_min(1e-30)
        scaled = (x - self._edge_lo) / span * self.num_bins
        bin_idx = torch.floor(scaled).to(torch.int64).clamp_(0, self.num_bins - 1)
        flat_idx = (bin_idx + self._dim_offsets).reshape(-1)
        counts = torch.bincount(flat_idx, minlength=self._dim * self.num_bins).to(torch.float64)
        self._hist.add_(counts.view(self._dim, self.num_bins))

    @torch.no_grad()
    def _rebin_dims(
        self,
        changed_mask: torch.Tensor,
        new_min: torch.Tensor,
        new_max: torch.Tensor,
    ) -> None:
        changed_indices = torch.nonzero(changed_mask, as_tuple=False).reshape(-1).tolist()
        bin_k = torch.arange(self.num_bins, dtype=torch.float64, device=self.device)
        for dim_i in changed_indices:
            old_lo = self._edge_lo[dim_i]
            old_hi = self._edge_hi[dim_i]
            old_centers = old_lo + (bin_k + 0.5) * ((old_hi - old_lo) / self.num_bins)
            new_lo = new_min[dim_i] - 1e-10
            new_hi = new_max[dim_i] + 1e-10
            new_span = (new_hi - new_lo).clamp_min(1e-30)
            target_bins = torch.floor((old_centers - new_lo) / new_span * self.num_bins).to(torch.int64)
            target_bins.clamp_(0, self.num_bins - 1)
            new_hist = torch.zeros(self.num_bins, dtype=torch.float64, device=self.device)
            new_hist.scatter_add_(0, target_bins, self._hist[dim_i])
            self._hist[dim_i] = new_hist
            self._edge_lo[dim_i] = new_lo
            self._edge_hi[dim_i] = new_hi

    @torch.no_grad()
    def get_statistics_dict(self) -> dict[str, list[float]]:
        if self._count < 2:
            raise ValueError(
                f"Cannot compute statistics for {self.feature_name or '<feature>'} with count={self._count} < 2."
            )
        mean_np = self._mean.cpu().numpy()
        m2_np = self._m2.cpu().numpy()
        min_np = self._min.cpu().numpy()
        max_np = self._max.cpu().numpy()
        hist_np = self._hist.cpu().numpy()
        lo_np = self._edge_lo.cpu().numpy()
        hi_np = self._edge_hi.cpu().numpy()

        var_np = np.maximum(0.0, m2_np / float(self._count))
        std_np = np.sqrt(var_np)
        const_mask = min_np == max_np

        quantiles = {}
        for q_name, q_val in (("q01", 0.01), ("q02", 0.02), ("q98", 0.98), ("q99", 0.99)):
            target = q_val * float(self._count)
            q_arr = np.empty(self._dim, dtype=np.float64)
            for d in range(self._dim):
                if const_mask[d]:
                    q_arr[d] = min_np[d]
                    continue
                edges = np.linspace(lo_np[d], hi_np[d], self.num_bins + 1)
                cumsum = np.cumsum(hist_np[d])
                idx = int(np.searchsorted(cumsum, target))
                idx = min(max(idx, 0), self.num_bins)
                q_arr[d] = float(np.clip(edges[idx], min_np[d], max_np[d]))
            quantiles[q_name] = q_arr

        out = {
            "mean": mean_np.tolist(),
            "std": std_np.tolist(),
            "q01": quantiles["q01"].tolist(),
            "q99": quantiles["q99"].tolist(),
            "q02": quantiles["q02"].tolist(),
            "q98": quantiles["q98"].tolist(),
            "min": min_np.tolist(),
            "max": max_np.tolist(),
        }
        validate_norm_stats_dict(
            {self.feature_name or "feature": out},
            popoviciu_tol=1e-12,
            source_label="Float64RunningStats",
        )
        return out

    def find_extreme_z_scores(
        self,
        stats_dict: dict[str, list[float]],
        *,
        threshold: float = DEFAULT_EXTREME_Z_THRESHOLD,
        eps: float = 1e-6,
    ) -> list[dict[str, Any]]:
        """Report dimensions whose `|ext - mean| / (std + eps) > threshold` with exact coordinates."""
        mu = np.asarray(stats_dict["mean"], dtype=np.float64)
        sd = np.asarray(stats_dict["std"], dtype=np.float64)
        mn = np.asarray(stats_dict["min"], dtype=np.float64)
        mx = np.asarray(stats_dict["max"], dtype=np.float64)

        findings: list[dict[str, Any]] = []
        for dim_i in range(len(mu)):
            denom = float(sd[dim_i]) + eps
            z_min = abs(float(mn[dim_i]) - float(mu[dim_i])) / denom
            z_max = abs(float(mx[dim_i]) - float(mu[dim_i])) / denom
            if z_min > threshold:
                loc = dict(self._min_locs[dim_i] or {})
                findings.append({
                    "feature": self.feature_name,
                    "side": "min",
                    "dim": dim_i,
                    "value": float(mn[dim_i]),
                    "mean": float(mu[dim_i]),
                    "std": float(sd[dim_i]),
                    "z_score": float(z_min),
                    **loc,
                })
            if z_max > threshold:
                loc = dict(self._max_locs[dim_i] or {})
                findings.append({
                    "feature": self.feature_name,
                    "side": "max",
                    "dim": dim_i,
                    "value": float(mx[dim_i]),
                    "mean": float(mu[dim_i]),
                    "std": float(sd[dim_i]),
                    "z_score": float(z_max),
                    **loc,
                })
        return findings


GPUFloat64RunningStats = Float64RunningStats


def resolve_device(device_str: str) -> str:
    dev = (device_str or "auto").strip()
    if dev.lower() == "auto":
        return "cuda:0" if torch.cuda.is_available() else "cpu"
    return dev


def _infer_base_dir(manifest_path: Path | None, explicit_base_dir: Path | None) -> Path | None:
    if explicit_base_dir is not None:
        return explicit_base_dir
    if manifest_path is None:
        return None
    mp = manifest_path.resolve()
    if mp.parent.name == "manifests":
        return mp.parent.parent
    if mp.parent.name == "by_source" and mp.parent.parent.name == "manifests":
        return mp.parent.parent.parent
    return None


def _compute_input_rel_path(
    ds_path: Path,
    *,
    base_dir: Path | None,
    hint_rel_path: str | None = None,
) -> str:
    if base_dir is not None:
        for candidate_base in (base_dir, base_dir.resolve()):
            try:
                return ds_path.relative_to(candidate_base).as_posix()
            except ValueError:
                pass
    if hint_rel_path:
        return hint_rel_path.strip("/")
    posix = ds_path.as_posix()
    marker = "/datasets/"
    if marker in posix:
        return "datasets/" + posix.split(marker, 1)[1].lstrip("/")
    return posix


def _read_input_seal_fingerprint(ds_path: Path, *, require_seal: bool) -> str:
    seal_file = ds_path / SEAL_FILENAME
    if seal_file.is_symlink():
        raise SealError(f"Seal file must not be a symlink: {seal_file}")
    if not seal_file.exists():
        if require_seal:
            raise SealError(f"Missing required {SEAL_FILENAME} in dataset: {ds_path}")
        return "unsealed"
    header = read_seal_header(seal_file)
    return str(header["F"])


def _provenance_matches(existing_payload: Any, expected_prov: dict[str, Any]) -> bool:
    if not isinstance(existing_payload, dict):
        return False
    norm_stats = existing_payload.get("norm_stats")
    if not isinstance(norm_stats, dict) or not norm_stats:
        return False
    try:
        validate_norm_stats_dict(norm_stats, popoviciu_tol=1e-12, source_label="existing_norm_stats")
    except ValueError:
        return False
    prov = existing_payload.get("provenance")
    if not isinstance(prov, dict):
        return False
    # Never skip if any input is unsealed (no cryptographic identity)
    inputs = expected_prov.get("inputs") or []
    if not inputs or any(not isinstance(pair, list) or len(pair) != 2 or pair[1] == "unsealed" for pair in inputs):
        return False
    for key in ("inputs", "robot_config_sha256", "algo_version", "ratio", "seed", "chunk_size"):
        if prov.get(key) != expected_prov.get(key):
            return False
    return True


def _load_quat_helpers(repo_root: str):
    if repo_root and repo_root not in sys.path:
        sys.path.insert(0, repo_root)
    from lingbotvla.data.vla_data.ee_pose_transform import (
        _is_quaternion_relative_type,
        relative_pose_quaternion,
    )

    return _is_quaternion_relative_type, relative_pose_quaternion


def compute_one_robot(
    robot_name: str,
    ds_paths: list[Path],
    robot_config_root: Path,
    out_path: Path,
    repo_root: str = DEFAULT_REPO_ROOT,
    device_str: str = "auto",
    chunk_size: int = 50,
    ratio: float = 1.0,
    seed: int = 42,
    io_workers: int = 2,
    anchor_batch: int = 8192,
    *,
    base_dir: Path | None = None,
    rel_path_hints: dict[str, str] | None = None,
    require_seal: bool = False,
    skip_existing: bool = False,
    extreme_z_threshold: float = DEFAULT_EXTREME_Z_THRESHOLD,
    fail_on_extreme_z: bool = False,
) -> dict[str, Any]:
    t0 = time.monotonic()
    if not ds_paths:
        raise ValueError(f"No datasets provided for robot_name={robot_name!r}")
    if not (0.0 < float(ratio) <= 1.0):
        raise ValueError(f"ratio must be in (0, 1], got {ratio!r}")
    if int(chunk_size) < 1:
        raise ValueError(f"chunk_size must be >= 1, got {chunk_size!r}")

    eff_device_str = resolve_device(device_str)
    device = torch.device(eff_device_str)
    if device.type == "cuda":
        torch.cuda.set_device(device)

    ryaml = robot_config_root / f"{robot_name}.yaml"
    if not ryaml.is_file():
        raise FileNotFoundError(f"Missing robot_config YAML: {ryaml}")
    robot_config_sha256 = compute_robot_config_sha256(ryaml)
    states_spec, actions_spec, needed_cols = parse_robot_config(ryaml)
    if not states_spec:
        raise ValueError(f"robot_config has no states defined: {ryaml}")

    # Resolve canonical (rel_path, ds_path, F) tuples sorted deterministically by rel_path
    hints = rel_path_hints or {}
    input_records: list[tuple[str, Path, str]] = []
    for dp in ds_paths:
        rel_p = _compute_input_rel_path(dp, base_dir=base_dir, hint_rel_path=hints.get(str(dp)))
        fp_f = _read_input_seal_fingerprint(dp, require_seal=require_seal)
        input_records.append((rel_p, dp, fp_f))
    input_records.sort(key=lambda item: (item[0].encode("utf-8"), str(item[1]).encode("utf-8")))
    provenance_inputs = [[rel_p, fp_f] for rel_p, _, fp_f in input_records]

    expected_prov_key = {
        "inputs": provenance_inputs,
        "robot_config_sha256": robot_config_sha256,
        "algo_version": ALGO_VERSION,
        "ratio": float(ratio),
        "seed": int(seed),
        "chunk_size": int(chunk_size),
    }

    if skip_existing and out_path.is_file():
        try:
            existing_payload = json.loads(out_path.read_text(encoding="utf-8"))
        except Exception:
            existing_payload = None
        if _provenance_matches(existing_payload, expected_prov_key):
            print(
                f"[SKIP] {robot_name}: provenance matched ({len(input_records)} input(s), "
                f"algo={ALGO_VERSION}) -> {out_path}",
                flush=True,
            )
            return {
                "robot_name": robot_name,
                "skipped": True,
                "count": int(existing_payload.get("count", 0)),
                "total_frames": int(existing_payload.get("provenance", {}).get("total_frames", 0)),
                "num_datasets": len(input_records),
                "out_path": str(out_path),
                "provenance": existing_payload.get("provenance", {}),
                "extreme_z_scores": existing_payload.get("provenance", {}).get("extreme_z_scores", []),
            }
        print(f"[RECOMPUTE] {robot_name}: existing {out_path} provenance mismatch/unsealed; recomputing.", flush=True)

    # Check whether quaternion transform is needed
    _is_quat = lambda rel: rel in {"quaternion", "quaternion_world", "quaternion_local"}
    needs_quat = any(sub and _is_quat(rel) for _, _, sub, _, rel in actions_spec)
    relative_pose_quaternion = None
    if needs_quat:
        _is_quat, relative_pose_quaternion = _load_quat_helpers(repo_root)

    state_keys = [k for k, _ in states_spec]
    action_keys = [k for k, _, _, _, _ in actions_spec]
    stats = {k: Float64RunningStats(device=device, feature_name=k) for k in action_keys + state_keys}
    rng = np.random.default_rng(seed)
    chunk_offsets_gpu = torch.arange(chunk_size, dtype=torch.int64, device=device)

    total_frames = 0
    used_frames = 0

    @torch.no_grad()
    def process_complete_batch(
        subset_label: str,
        batch_cols: dict[str, np.ndarray],
        batch_ep_ids: np.ndarray,
        batch_frame_ids: np.ndarray | None,
        ep_starts: np.ndarray,
        ep_ends: np.ndarray,
    ) -> None:
        """Process one or more complete episodes in ONE vectorized batch."""
        nonlocal total_frames, used_frames
        n_rows = int(ep_ends[-1]) if len(ep_ends) > 0 else 0
        if n_rows <= 0:
            return
        total_frames += n_rows

        ep_lens = ep_ends - ep_starts
        ep_last_np = np.repeat(ep_ends - 1, ep_lens).astype(np.int64, copy=False)

        if batch_frame_ids is None:
            frame_ids_np = np.concatenate([np.arange(int(L), dtype=np.int64) for L in ep_lens.tolist()])
        else:
            frame_ids_np = batch_frame_ids[:n_rows].astype(np.int64, copy=False)
        ep_ids_np = batch_ep_ids[:n_rows].astype(np.int64, copy=False)

        if ratio < 1.0:
            rel_parts = []
            for s_i, e_i in zip(ep_starts.tolist(), ep_ends.tolist()):
                L = e_i - s_i
                k_samp = max(1, int(round(L * ratio)))
                if k_samp < L:
                    rel_parts.append(s_i + np.sort(rng.choice(L, size=k_samp, replace=False)))
                else:
                    rel_parts.append(np.arange(s_i, e_i, dtype=np.int64))
            rel_t_np = np.concatenate(rel_parts).astype(np.int64, copy=False)
            rel_t = torch.tensor(rel_t_np, device=device, dtype=torch.int64)
        else:
            rel_t_np = np.arange(n_rows, dtype=np.int64)
            rel_t = torch.arange(n_rows, dtype=torch.int64, device=device)

        ep_last_gpu = torch.tensor(ep_last_np, device=device, dtype=torch.int64)
        n_rel = int(rel_t.numel())
        used_frames += n_rel

        state_mats_gpu = {
            k: torch.tensor(assemble_feature(batch_cols, sl), device=device, dtype=torch.float32)
            for k, sl in states_spec
        }
        action_mats_gpu = {
            k: (
                state_mats_gpu[k.replace("action.", "observation.state.")]
                if cfs
                else torch.tensor(assemble_feature(batch_cols, sl), device=device, dtype=torch.float32)
            )
            for k, sl, _, cfs, _ in actions_spec
        }

        def _state_loc(row_i: int, dim_i: int, _val: float) -> dict[str, Any]:
            src_row = int(rel_t_np[row_i])
            return {
                "subset": subset_label,
                "episode_index": int(ep_ids_np[src_row]),
                "frame_index": int(frame_ids_np[src_row]),
            }

        for sk in state_keys:
            stats[sk].update_tensor(state_mats_gpu[sk][rel_t], loc_resolver=_state_loc)

        for ak, _, sub, cfs, rel in actions_spec:
            shift = 1 if cfs else 0
            is_quat_rel = sub and _is_quat(rel)
            sk = ak.replace("action.", "observation.state.")
            step_b = min(anchor_batch, 4096) if is_quat_rel else anchor_batch
            a_mat = action_mats_gpu[ak]
            s_mat = state_mats_gpu[sk] if sub else None
            for b0 in range(0, n_rel, step_b):
                rt = rel_t[b0 : b0 + step_b]
                max_idx = ep_last_gpu[rt].unsqueeze(1)
                idx = torch.minimum(rt.unsqueeze(1) + shift + chunk_offsets_gpu.unsqueeze(0), max_idx)
                a_chunk = a_mat[idx]  # (B, chunk_size, D) float32
                if sub:
                    s_anchor = s_mat[rt].unsqueeze(1)
                    if is_quat_rel:
                        assert relative_pose_quaternion is not None
                        a_chunk = relative_pose_quaternion(a_chunk, s_anchor, relative_type=rel)
                    else:
                        a_chunk = a_chunk - s_anchor

                rt_slice_np = rel_t_np[b0 : b0 + step_b]

                def _action_loc(
                    flat_row_i: int,
                    dim_i: int,
                    _val: float,
                    _rt_np: np.ndarray = rt_slice_np,
                    _shift: int = shift,
                ) -> dict[str, Any]:
                    b_local = flat_row_i // chunk_size
                    c_step = flat_row_i % chunk_size
                    anchor_row = int(_rt_np[b_local])
                    target_row = min(anchor_row + _shift + c_step, int(ep_last_np[anchor_row]))
                    return {
                        "subset": subset_label,
                        "episode_index": int(ep_ids_np[target_row]),
                        "frame_index": int(frame_ids_np[target_row]),
                        "anchor_frame_index": int(frame_ids_np[anchor_row]),
                        "chunk_step": int(c_step),
                    }

                stats[ak].update_tensor(a_chunk.reshape(-1, a_chunk.shape[-1]), loc_resolver=_action_loc)

    data_cols = [c for c in needed_cols if c != "episode_index"]
    for ds_idx, (rel_p, ds_path, _fp_f) in enumerate(input_records, 1):
        pq_files = _list_parquet_files(ds_path / "data")
        carry_ep: int | None = None
        carry_cols: dict[str, np.ndarray] | None = None
        carry_frame_ids: np.ndarray | None = None
        batch_sz = max(1, min(io_workers, 4))

        for b_start in range(0, len(pq_files), batch_sz):
            b_files = pq_files[b_start : b_start + batch_sz]
            if len(b_files) > 1 and io_workers > 1:
                with ThreadPoolExecutor(max_workers=len(b_files)) as ex:
                    b_tables = list(ex.map(lambda f: _read_parquet_table(f, needed_cols, ["frame_index"]), b_files))
            else:
                b_tables = [_read_parquet_table(f, needed_cols, ["frame_index"]) for f in b_files]

            for local_i, tbl in enumerate(b_tables):
                shard_idx = b_start + local_i + 1
                ep_ids = tbl["episode_index"].to_numpy(zero_copy_only=False).astype(np.int64, copy=False)
                has_fi = "frame_index" in tbl.column_names
                frame_ids: np.ndarray | None = (
                    tbl["frame_index"].to_numpy(zero_copy_only=False).astype(np.int64, copy=False) if has_fi else None
                )
                col_arrays = {c: col_to_2d_float32(tbl[c]) for c in data_cols}
                del tbl

                n = len(ep_ids)
                if n == 0:
                    continue

                if carry_ep is not None and carry_cols is not None:
                    carry_len = len(carry_cols[data_cols[0]])
                    ep_ids = np.concatenate([np.full(carry_len, carry_ep, dtype=np.int64), ep_ids])
                    col_arrays = {c: np.concatenate([carry_cols[c], col_arrays[c]], axis=0) for c in data_cols}
                    if carry_frame_ids is not None and frame_ids is not None:
                        frame_ids = np.concatenate([carry_frame_ids, frame_ids])
                    else:
                        frame_ids = None
                    carry_ep = None
                    carry_cols = None
                    carry_frame_ids = None
                    n = len(ep_ids)

                change = np.flatnonzero(ep_ids[1:] != ep_ids[:-1]) + 1
                starts = np.concatenate(([0], change))
                ends = np.concatenate((change, [n]))

                last_s = int(starts[-1])
                carry_ep = int(ep_ids[last_s])
                carry_cols = {c: col_arrays[c][last_s:n].copy() for c in data_cols}
                carry_frame_ids = frame_ids[last_s:n].copy() if frame_ids is not None else None

                if len(starts) > 1:
                    complete_n = last_s
                    complete_cols = {c: col_arrays[c][:complete_n] for c in data_cols}
                    process_complete_batch(
                        rel_p,
                        complete_cols,
                        ep_ids[:complete_n],
                        frame_ids[:complete_n] if frame_ids is not None else None,
                        starts[:-1],
                        ends[:-1],
                    )

                del ep_ids, col_arrays, frame_ids
                if len(pq_files) > 100 and (shard_idx % 100 == 0 or shard_idx == len(pq_files)):
                    print(
                        f"[{robot_name}@{eff_device_str}] ds {ds_idx}/{len(input_records)} "
                        f"shards {shard_idx}/{len(pq_files)} | "
                        f"used={used_frames:,}/{total_frames:,} ({time.monotonic() - t0:.0f}s)",
                        flush=True,
                    )
            del b_tables

        if carry_ep is not None and carry_cols is not None:
            clen = len(carry_cols[data_cols[0]])
            process_complete_batch(
                rel_p,
                carry_cols,
                np.full(clen, carry_ep, dtype=np.int64),
                carry_frame_ids,
                np.array([0], dtype=np.int64),
                np.array([clen], dtype=np.int64),
            )
            carry_ep = None
            carry_cols = None
            carry_frame_ids = None

        if len(input_records) > 10 and (ds_idx % 20 == 0 or ds_idx == len(input_records)):
            print(
                f"[{robot_name}@{eff_device_str}] datasets {ds_idx}/{len(input_records)} | "
                f"used={used_frames:,}/{total_frames:,} ({time.monotonic() - t0:.0f}s)",
                flush=True,
            )

    norm_stats_out = {k: st.get_statistics_dict() for k, st in stats.items()}
    validate_norm_stats_dict(norm_stats_out, popoviciu_tol=1e-12, source_label=robot_name)

    extreme_z_findings: list[dict[str, Any]] = []
    max_z = 0.0
    max_z_key = ""
    for k, st in stats.items():
        d_stat = norm_stats_out[k]
        mn = np.asarray(d_stat["min"], dtype=np.float64)
        mx = np.asarray(d_stat["max"], dtype=np.float64)
        mu = np.asarray(d_stat["mean"], dtype=np.float64)
        sd = np.asarray(d_stat["std"], dtype=np.float64)
        zs = np.maximum(np.abs(mn - mu), np.abs(mx - mu)) / (sd + 1e-6)
        idx = int(np.argmax(zs))
        if float(zs[idx]) > max_z:
            max_z = float(zs[idx])
            max_z_key = f"{k}[{idx}]"
        extreme_z_findings.extend(st.find_extreme_z_scores(d_stat, threshold=extreme_z_threshold, eps=1e-6))

    extreme_z_findings.sort(key=lambda item: (-item["z_score"], item["feature"], item["dim"], item["side"]))
    if extreme_z_findings:
        print(
            f"[EXTREME-Z] {robot_name}: {len(extreme_z_findings)} extreme z-score(s) > {extreme_z_threshold:g}:",
            file=sys.stderr,
            flush=True,
        )
        for item in extreme_z_findings[:20]:
            extra = ""
            if "anchor_frame_index" in item and item["anchor_frame_index"] != item.get("frame_index"):
                extra = f" anchor_frame_index={item['anchor_frame_index']} chunk_step={item.get('chunk_step')}"
            print(
                f"  [EXTREME-Z] feature={item['feature']} dim={item['dim']} side={item['side']} "
                f"z={item['z_score']:.2f} value={item['value']:.6g} mean={item['mean']:.6g} std={item['std']:.6g} "
                f"subset={item.get('subset')} episode_index={item.get('episode_index')} "
                f"frame_index={item.get('frame_index')}{extra}",
                file=sys.stderr,
                flush=True,
            )
        if fail_on_extreme_z:
            first = extreme_z_findings[0]
            raise ValueError(
                f"Extreme z-score detected in {robot_name}: feature={first['feature']} dim={first['dim']} "
                f"z={first['z_score']:.2f} > {extreme_z_threshold:g} at "
                f"(subset={first.get('subset')}, episode_index={first.get('episode_index')}, "
                f"frame_index={first.get('frame_index')}, dim={first['dim']})"
            )

    state_count = int(stats[state_keys[0]].count)
    feature_counts = {k: int(st.count) for k, st in stats.items()}
    provenance = {
        "inputs": provenance_inputs,
        "robot_config_sha256": robot_config_sha256,
        "algo_version": ALGO_VERSION,
        "ratio": float(ratio),
        "seed": int(seed),
        "chunk_size": int(chunk_size),
        "total_frames": int(total_frames),
        "used_anchor_frames": int(used_frames),
        "feature_counts": feature_counts,
        "extreme_z_threshold": float(extreme_z_threshold),
        "extreme_z_scores": extreme_z_findings,
    }
    payload = {
        "norm_stats": norm_stats_out,
        "count": state_count,
        "provenance": provenance,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_name(f"{out_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        os.replace(tmp_path, out_path)
    except Exception:
        with suppress(OSError):
            tmp_path.unlink()
        raise

    elapsed = time.monotonic() - t0
    if device.type == "cuda":
        torch.cuda.empty_cache()
    gc.collect()
    print(
        f"[OK] {robot_name}@{eff_device_str}: count={state_count:,}/{total_frames:,} "
        f"ds={len(input_records)} max_z={max_z:.1f} ({max_z_key}) in {elapsed:.1f}s -> {out_path}",
        flush=True,
    )
    return {
        "robot_name": robot_name,
        "skipped": False,
        "count": state_count,
        "total_frames": total_frames,
        "used_anchor_frames": used_frames,
        "feature_counts": feature_counts,
        "num_datasets": len(input_records),
        "max_z": max_z,
        "max_z_key": max_z_key,
        "extreme_z_scores": extreme_z_findings,
        "provenance": provenance,
        "elapsed_sec": round(elapsed, 2),
        "out_path": str(out_path),
    }


def _worker_entry(kwargs: dict[str, Any]) -> dict[str, Any]:
    return compute_one_robot(**kwargs)


def _load_all_robots_from_txt(manifest_path: Path) -> dict[str, list[Path]]:
    if is_rdp_json_manifest(manifest_path):
        raise ValueError(
            f"--all requires a LingBot .txt manifest mapping '<robot_name> <path>'; "
            f"for RDP JSON ({manifest_path}), pass --robot-name explicitly."
        )
    by_robot: dict[str, list[Path]] = {}
    seen_per_robot: dict[str, set[str]] = {}
    for ln in manifest_path.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        parts = ln.split(" ", 1)
        if len(parts) != 2:
            raise ValueError(f"Malformed manifest line in {manifest_path}: {ln!r}")
        rname, ds_p = parts[0].strip(), parts[1].strip()
        if not rname or not ds_p.startswith("/") or any(ch.isspace() for ch in ds_p):
            raise ValueError(f"Invalid manifest entry in {manifest_path}: {ln!r}")
        seen = seen_per_robot.setdefault(rname, set())
        if ds_p not in seen:
            seen.add(ds_p)
            by_robot.setdefault(rname, []).append(Path(ds_p))
    return by_robot


def build_parser() -> argparse.ArgumentParser:
    base_default = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Unified CPU/CUDA FP64 Chan/Welford norm_stats calculator with provenance and hard invariants."
    )
    parser.add_argument("--repo-root", default=DEFAULT_REPO_ROOT)
    parser.add_argument("--robot-name", default=None, help="Single robot_name (omit if using --all)")
    parser.add_argument("--all", action="store_true", help="Compute all robot_configs in a .txt manifest")
    parser.add_argument("--exclude-robots", default="", help="Comma-separated robot_names to skip with --all")
    parser.add_argument(
        "--manifest",
        default=None,
        help="LingBot .txt manifest OR RDP 8601 /models PassedManifestExport .json (default: manifests/pretrain_all.txt)",
    )
    parser.add_argument("--base-dir", type=Path, default=None, help="Optional pretrain root for provenance rel_path")
    parser.add_argument("--dataset-id", action="append", default=[], help="Optional dataset_id filter for RDP JSON")
    parser.add_argument("--robot-type", action="append", default=[], help="Optional subset robot_type filter for RDP JSON")
    parser.add_argument("--robot-model", action="append", default=[], help="Optional dataset robot_model filter for RDP JSON")
    parser.add_argument("--pass-only", action="store_true", help="For RDP JSON, keep only verdict='pass' subsets")
    parser.add_argument("--only-ready", action="store_true", help="For RDP JSON, keep only pipeline_decision='ready' datasets")
    parser.add_argument("--exclude-stale", action="store_true", help="For RDP JSON, exclude freshness!='fresh' datasets")
    parser.add_argument("--fail-on-stale", action="store_true", help="For RDP JSON, abort if any matching dataset is not 'fresh'")
    parser.add_argument("--robot-config-root", default=str(base_default / "robot_configs"))
    parser.add_argument("--norm-path", default=None, help="Output JSON path for single --robot-name")
    parser.add_argument("--out-dir", default=None, help="Output directory for --all (default: norm_stats)")
    parser.add_argument("--chunk-size", type=int, default=50)
    parser.add_argument("--ratio", type=float, default=1.0, help="Frame sampling ratio (0 < ratio <= 1.0, default: 1.0)")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--device", default="auto", help="Compute device for single --robot-name (auto|cpu|cuda:0)")
    parser.add_argument("--devices", default=None, help="Comma-separated devices for --all (default: auto)")
    parser.add_argument("--workers", type=int, default=1, help="Parallel config processes for --all")
    parser.add_argument("--io-workers", type=int, default=2, help="Parallel parquet reader threads per dataset")
    parser.add_argument("--anchor-batch", type=int, default=8192)
    parser.add_argument(
        "--skip-existing",
        action="store_true",
        help="Skip only when existing JSON provenance matches all input F, config sha256, algo_version, ratio, seed",
    )
    parser.add_argument(
        "--require-seal",
        action="store_true",
        help="Fail if any input dataset lacks .dataset_seal.json",
    )
    parser.add_argument(
        "--extreme-z-threshold",
        type=float,
        default=DEFAULT_EXTREME_Z_THRESHOLD,
        help="Threshold for reporting extreme z-scores (|ext - mean| / (std + 1e-6), default: 500.0)",
    )
    parser.add_argument(
        "--fail-on-extreme-z",
        action="store_true",
        help="Exit non-zero if any feature dimension exceeds --extreme-z-threshold",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    base_default = Path(__file__).resolve().parent.parent
    manifest_path = Path(args.manifest) if args.manifest else (base_default / "manifests/pretrain_all.txt")
    cfg_root = Path(args.robot_config_root)
    inferred_base = _infer_base_dir(manifest_path, args.base_dir)

    if not args.all:
        if not args.robot_name:
            raise SystemExit("ERROR: Provide --robot-name or --all")
        ds_ids = {x.strip() for x in args.dataset_id if x.strip()} or None
        rtypes = {x.strip() for x in args.robot_type if x.strip()} or None
        rmodels = {x.strip() for x in args.robot_model if x.strip()} or None
        entries = load_manifest_entries(
            manifest_path,
            robot_name=args.robot_name,
            dataset_ids=ds_ids,
            include_warn=not args.pass_only,
            robot_types=rtypes,
            robot_models=rmodels,
            only_ready=args.only_ready,
            exclude_stale=args.exclude_stale,
            fail_on_stale=args.fail_on_stale,
        )
        if not entries:
            raise SystemExit(f"ERROR: No entries matched for {args.robot_name!r} in {manifest_path}")
        ds_paths = [Path(e.subset_path) for e in entries]
        rel_hints = {e.subset_path: e.subset_rel_path for e in entries if e.subset_rel_path}

        if args.norm_path:
            out_path = Path(args.norm_path)
        elif args.out_dir:
            out_path = Path(args.out_dir) / f"{args.robot_name}.json"
        else:
            out_path = base_default / "norm_stats" / f"{args.robot_name}.json"

        try:
            compute_one_robot(
                robot_name=args.robot_name,
                ds_paths=ds_paths,
                robot_config_root=cfg_root,
                out_path=out_path,
                repo_root=args.repo_root,
                device_str=args.device,
                chunk_size=args.chunk_size,
                ratio=args.ratio,
                seed=args.seed,
                io_workers=args.io_workers,
                anchor_batch=args.anchor_batch,
                base_dir=inferred_base,
                rel_path_hints=rel_hints,
                require_seal=args.require_seal,
                skip_existing=args.skip_existing,
                extreme_z_threshold=args.extreme_z_threshold,
                fail_on_extreme_z=args.fail_on_extreme_z,
            )
        except (ValueError, SealError, FileNotFoundError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr, flush=True)
            return 1
        return 0

    by_robot = _load_all_robots_from_txt(manifest_path)
    if not by_robot:
        raise SystemExit(f"ERROR: Manifest is empty: {manifest_path}")

    exclude = {x.strip() for x in args.exclude_robots.split(",") if x.strip()}
    out_dir = Path(args.out_dir) if args.out_dir else (base_default / "norm_stats")
    out_dir.mkdir(parents=True, exist_ok=True)

    robot_sizes: list[tuple[int, str]] = []
    for rname, ds_paths in by_robot.items():
        if rname in exclude:
            continue
        est = 0
        for dp in ds_paths:
            with suppress(Exception):
                est += int(json.loads((dp / "meta/info.json").read_text(encoding="utf-8")).get("total_frames", 0))
        robot_sizes.append((est, rname))
    robot_sizes.sort(key=lambda item: (-item[0], item[1]))

    if not robot_sizes:
        raise SystemExit(f"ERROR: No robot_configs left to compute after exclusions in {manifest_path}")

    if args.devices:
        devices = [resolve_device(d) for d in args.devices.split(",") if d.strip()]
    else:
        if torch.cuda.is_available() and torch.cuda.device_count() > 0:
            devices = [f"cuda:{i}" for i in range(torch.cuda.device_count())]
        else:
            devices = ["cpu"]

    print(
        f"[BATCH START] {len(robot_sizes)} robot_configs -> {out_dir} | "
        f"ratio={args.ratio} workers={args.workers} devices={devices}",
        flush=True,
    )
    t_all = time.monotonic()

    tasks: list[dict[str, Any]] = []
    for idx, (_, rname) in enumerate(robot_sizes):
        dev = devices[idx % len(devices)]
        tasks.append({
            "robot_name": rname,
            "ds_paths": by_robot[rname],
            "robot_config_root": cfg_root,
            "out_path": out_dir / f"{rname}.json",
            "repo_root": args.repo_root,
            "device_str": dev,
            "chunk_size": args.chunk_size,
            "ratio": args.ratio,
            "seed": args.seed,
            "io_workers": args.io_workers,
            "anchor_batch": args.anchor_batch,
            "base_dir": inferred_base,
            "require_seal": args.require_seal,
            "skip_existing": args.skip_existing,
            "extreme_z_threshold": args.extreme_z_threshold,
            "fail_on_extreme_z": args.fail_on_extreme_z,
        })

    results: list[dict[str, Any]] = []
    failures: list[tuple[str, str]] = []
    if args.workers <= 1 or len(tasks) == 1:
        for t in tasks:
            try:
                results.append(_worker_entry(t))
            except Exception as e:
                import traceback

                traceback.print_exc()
                failures.append((t["robot_name"], repr(e)))
                print(f"[FAIL] {t['robot_name']}: {e!r}", flush=True)
    else:
        import multiprocessing as mp

        ctx = mp.get_context("spawn")
        with ProcessPoolExecutor(max_workers=args.workers, mp_context=ctx) as ex:
            fut_map = {ex.submit(_worker_entry, t): t["robot_name"] for t in tasks}
            for fut in as_completed(fut_map):
                rname = fut_map[fut]
                try:
                    results.append(fut.result())
                except Exception as e:
                    import traceback

                    traceback.print_exc()
                    failures.append((rname, repr(e)))
                    print(f"[FAIL] {rname}: {e!r}", flush=True)

    print(
        f"\n[BATCH DONE] {len(results)}/{len(tasks)} succeeded, failures={len(failures)}, "
        f"wall={time.monotonic() - t_all:.1f}s",
        flush=True,
    )
    if failures:
        for rname, err in failures:
            print(f"  FAIL {rname}: {err}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

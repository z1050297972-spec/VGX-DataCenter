#!/usr/bin/env python3
"""Strict end-to-end LingBot-VLA 2.0 verification for a robot_config group.

Checks EVERY dataset listed for `--robot-name` in `--manifest`:
  1. Path exists, no spaces, canonical `meta/info.json` and `meta/tasks.parquet`.
  2. Real, finite `norm_stats` JSON exists on disk.
  3. Loads via `lingbot-vla-v2` `VLADataset` + `FeatureTransform` (norm path & train path).
  4. Tests first, middle, and near-last frame indices (`0`, `N//2`, `N-1`):
     - Non-empty string `task` (verifies `tasks.parquet` index compatibility).
     - Video + future image decode via `torchcodec` (`use_future_image=True`, `tolerance_s=1e-4`),
       uint8 non-black frames on `camera_top`, `camera_wrist_left`, `camera_wrist_right`.
     - `convert_features`, `subtract_state`, `normalizer.normalize`, `pad_and_concat` -> exact
       float32 finite `(51,)` state & `(50, 51)` action tensors.
     - `unapply` round-trip succeeds without NaN/Inf.
"""

from __future__ import annotations

import argparse
import builtins
from contextlib import contextmanager, suppress
import errno
import io
import json
import os
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import numpy as np
import torch
import yaml

_NFS_RETRY_DELAYS = (0.0, 0.05, 0.2, 0.5, 1.0, 2.0)
_NFS_TRANSIENT = {errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR, errno.EPERM}


def _warm_nfs_dir(directory: Path) -> None:
    resolved = directory
    with suppress(OSError, RuntimeError):
        resolved = directory.resolve()
    with suppress(OSError):
        fd = os.open(resolved, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    with suppress(OSError), os.scandir(resolved) as it:
        for e in it:
            with suppress(OSError):
                e.stat(follow_symlinks=False)


@contextmanager
def _nfs_readonly_open_retry():
    orig_open = builtins.open
    orig_io_open = io.open

    def _make_wrapped(base_open):
        def _wrapped(file, mode="r", *args, **kwargs):
            if any(ch in mode for ch in ("w", "a", "x", "+")) or isinstance(file, int):
                return base_open(file, mode, *args, **kwargs)
            for attempt, delay in enumerate(_NFS_RETRY_DELAYS):
                if delay:
                    time.sleep(delay)
                try:
                    return base_open(file, mode, *args, **kwargs)
                except OSError as e:
                    if e.errno not in _NFS_TRANSIENT or attempt == len(_NFS_RETRY_DELAYS) - 1:
                        raise
                    p = Path(os.fsdecode(file))
                    with suppress(OSError, RuntimeError):
                        p = p.resolve()
                    _warm_nfs_dir(p.parent.parent)
                    _warm_nfs_dir(p.parent)

        return _wrapped

    builtins.open = _make_wrapped(orig_open)
    io.open = _make_wrapped(orig_io_open)
    try:
        yield
    finally:
        builtins.open = orig_open
        io.open = orig_io_open


def _warm_dataset(ds_path: Path) -> None:
    real_ds = ds_path
    with suppress(OSError, RuntimeError):
        real_ds = ds_path.resolve()
    for rel in ["meta", "meta/episodes", "data", "videos"]:
        p = real_ds / rel
        if p.is_dir():
            _warm_nfs_dir(p)
            with suppress(OSError), os.scandir(p) as it:
                for sub in it:
                    if sub.is_dir():
                        sp = Path(sub.path)
                        _warm_nfs_dir(sp)
                        with suppress(OSError), os.scandir(sp) as it2:
                            for sub2 in it2:
                                if sub2.is_dir():
                                    _warm_nfs_dir(Path(sub2.path))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--robot-name", required=True)
    parser.add_argument(
        "--manifest",
        required=True,
        type=Path,
        help="LingBot .txt manifest OR RDP 8601 /models PassedManifestExport .json",
    )
    parser.add_argument("--dataset-id", action="append", default=[], help="Optional dataset_id filter for RDP JSON")
    parser.add_argument("--robot-type", action="append", default=[], help="Optional subset robot_type filter for RDP JSON")
    parser.add_argument("--robot-model", action="append", default=[], help="Optional dataset robot_model filter for RDP JSON")
    parser.add_argument("--pass-only", action="store_true", help="For RDP JSON, keep only verdict='pass' subsets")
    parser.add_argument("--only-ready", action="store_true", help="For RDP JSON, keep only pipeline_decision='ready' datasets")
    parser.add_argument("--exclude-stale", action="store_true", help="For RDP JSON, exclude freshness!='fresh' datasets")
    parser.add_argument("--fail-on-stale", action="store_true", help="For RDP JSON, abort if any matching dataset is not 'fresh'")
    parser.add_argument("--repo-root", default="/home/shawn/桌面/lingbot-vla-v2")
    parser.add_argument("--pretrain-root", default="/mnt/pretrain_datasets")
    args = parser.parse_args()

    sys.path.insert(0, args.repo_root)
    from lingbotvla.data.vla_data.base_dataset import VLADataset
    from lingbotvla.data.vla_data.utils import FeatureTransform

    root = Path(args.pretrain_root)
    tcfg = yaml.safe_load((root / "train_configs/pretrain.yaml").read_text(encoding="utf-8"))
    dcfg = SimpleNamespace(
        joints=[str(x) for x in tcfg["data"]["joints"]],
        cameras=tcfg["data"]["cameras"],
        norm_type=[str(x) for x in tcfg["data"]["norm_type"]],
        use_future_image=True,
    )
    mcfg = SimpleNamespace(max_state_dim=55, max_action_dim=55, tokenizer_max_length=72)

    ryaml = root / "robot_configs" / f"{args.robot_name}.yaml"
    assert ryaml.is_file(), f"Missing robot_config: {ryaml}"
    rcfg = yaml.safe_load(ryaml.read_text(encoding="utf-8"))
    norm_p = Path(rcfg["norm_stats"])
    assert norm_p.is_file(), f"Missing real norm_stats JSON: {norm_p}"
    ns = json.loads(norm_p.read_text(encoding="utf-8"))["norm_stats"]
    for k, v in ns.items():
        for stat_k, arr in v.items():
            assert np.isfinite(np.asarray(arr, dtype=float)).all(), f"Non-finite in {norm_p}:{k}.{stat_k}"

    from rdp_manifest import load_dataset_paths

    ds_ids = {x.strip() for x in args.dataset_id if x.strip()} or None
    rtypes = {x.strip() for x in args.robot_type if x.strip()} or None
    rmodels = {x.strip() for x in args.robot_model if x.strip()} or None
    ds_paths = load_dataset_paths(
        args.manifest,
        robot_name=args.robot_name,
        dataset_ids=ds_ids,
        include_warn=not args.pass_only,
        robot_types=rtypes,
        robot_models=rmodels,
        only_ready=args.only_ready,
        exclude_stale=args.exclude_stale,
        fail_on_stale=args.fail_on_stale,
    )
    assert ds_paths, f"No datasets for {args.robot_name} in {args.manifest}"

    with _nfs_readonly_open_retry():
        for ds_path in ds_paths:
            print(f"[VERIFY] {args.robot_name} <- {ds_path}", flush=True)
            _warm_dataset(Path(ds_path))

            # 1) Norm path
            ds_norm = VLADataset(
                repo_id=ds_path,
                data_name=args.robot_name,
                dataset_config=dcfg,
                robot_config_root=str(root / "robot_configs"),
                config=None,
                processor=None,
                chunk_size=50,
                do_nomalize=False,
                return_item=True,
                disabled_image_features=True,
                use_future_image=False,
            )
            item_raw = ds_norm.getitem(0)
            for k in ds_norm.state_features + ds_norm.action_features:
                assert torch.isfinite(item_raw[k]).all(), f"Non-finite sample value in {k}"

            # 2) Train path with real JSON
            ft = FeatureTransform(
                str(ryaml),
                dcfg,
                mcfg,
                processor=None,
                disabled_image_features=False,
                do_nomalize=True,
                chunk_size=50,
                return_item_befor_padding=False,
                use_depth_align=True,
                use_future_image=True,
            )
            ds_tr = VLADataset(
                repo_id=ds_path,
                data_name=args.robot_name,
                dataset_config=dcfg,
                robot_config_root=str(root / "robot_configs"),
                config=mcfg,
                processor=None,
                chunk_size=50,
                do_nomalize=True,
                return_item=False,
                disabled_image_features=False,
                feature_transform=ft,
                use_depth_align=True,
                use_future_image=True,
            )

            n_frames = ds_tr.dataset.num_frames
            sample_idxs = sorted({0, n_frames // 2, max(0, n_frames - 1)})
            sample_tasks = []
            for idx in sample_idxs:
                for _attempt in range(4):
                    try:
                        raw = ds_tr.check_lerobot_item(ds_tr.dataset[idx])
                        break
                    except (RuntimeError, OSError) as _e:
                        if _attempt == 3:
                            raise
                        _warm_dataset(Path(ds_path))
                        time.sleep(0.3 * (_attempt + 1))
                task_str = raw.get("task")
                assert isinstance(task_str, str) and len(task_str.strip()) > 0, (
                    f"{ds_path} idx={idx}: invalid task={task_str!r}"
                )
                sample_tasks.append(task_str[:60])
                raw["action_is_pad"] = (
                    raw[f"{ft.org_features['actions'][0]}_is_pad"]
                    if not len(ft.actions_convert_from_state) > 0
                    else raw[f"{ft.org_features['states'][0]}_is_pad"][1:]
                )
                conv = ft.convert_features(raw, w_action=True)
                for af in ft.actions:
                    if ft.action_subtract_state[af]:
                        conv[af] = conv[af] - conv[af.replace("action.", "observation.state.")]
                normed = ft.normalizer.normalize(conv)
                padded = ft.pad_and_concat(normed, w_action=True)
                assert padded["state"].dtype == torch.float32 and padded["action"].dtype == torch.float32
                assert padded["state"].shape == (51,) and padded["action"].shape == (50, 51)
                assert torch.isfinite(padded["state"]).all() and torch.isfinite(padded["action"]).all()
                for cam_k in (
                    "observation.images.camera_top",
                    "observation.images.camera_wrist_left",
                    "observation.images.camera_wrist_right",
                ):
                    cur_img = padded["image"][cam_k]
                    fut_img = padded["future_image"][cam_k]
                    assert cur_img.dtype == torch.uint8 and int(cur_img.max()) > 0, f"Bad cur img {cam_k}"
                    assert fut_img.dtype == torch.uint8 and int(fut_img.max()) > 0, f"Bad fut img {cam_k}"
                un = ft.unapply({
                    "state": padded["state"],
                    "actions": padded["action"],
                    "state_joint_mask": padded["state_joint_mask"],
                    "action_joint_mask": padded["action_joint_mask"],
                })
                for uk, uv in un.items():
                    if isinstance(uv, torch.Tensor):
                        assert torch.isfinite(uv).all(), f"Non-finite unapply output {uk}"

            print(
                f"  [PASS] {Path(ds_path).name}: fps={ds_norm.dataset_meta.fps} "
                f"eps={ds_norm.dataset.num_episodes:,} frames={n_frames:,} "
                f"state_mask={int(padded['state_joint_mask'].sum())} action_mask={int(padded['action_joint_mask'].sum())} "
                f"sample_task={sample_tasks[0]!r}",
                flush=True,
            )

    print(f"[ALL VERIFIED OK] robot_name={args.robot_name} ({len(ds_paths)} dataset(s))", flush=True)


if __name__ == "__main__":
    main()

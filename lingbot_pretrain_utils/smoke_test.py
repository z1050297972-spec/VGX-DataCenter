#!/usr/bin/env python3
"""End-to-end smoke test for ALL ready robot_configs (26 configs / 494 subsets).

Verifies:
  1. All manifest paths exist and contain no spaces.
  2. Every robot_config YAML has a REAL, finite norm_stats JSON on disk (no dummy fallback when --require-real-json).
  3. Every representative dataset entry loads cleanly via lingbot-vla-v2 VLADataset + FeatureTransform
     (norm path, train path with real normalizer, video + future image decode, pad_and_concat, and unapply).
"""

import argparse
import builtins
from contextlib import contextmanager, suppress
import errno
import io
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import torch
import yaml

_NFS_RETRY_DELAYS = (0.0, 0.05, 0.2, 0.5, 1.0, 2.0)
_NFS_TRANSIENT = {errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR, errno.EPERM}


def _warm_nfs_dir(directory: Path) -> None:
    """Read-only READDIRPLUS refresh for UGREEN NAS NFSv3 cold-LOOKUP stale mode-0000 cache."""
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
    """Retry read-only open/io.open on transient UGREEN NAS NFSv3 cold-LOOKUP EACCES/ESTALE."""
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


def _dataset_num_episodes(ds_path: str) -> int:
    try:
        info = json.loads((Path(ds_path) / "meta/info.json").read_text(encoding="utf-8"))
        return int(info.get("total_episodes", 10**9))
    except Exception:
        return 10**9


def _warm_dataset_chunk0(ds_path: Path) -> None:
    """Warm meta, data/chunk-000, and videos/*/chunk-000 directories on NFSv3 before LeRobotDataset init."""
    real_ds = ds_path
    with suppress(OSError, RuntimeError):
        real_ds = ds_path.resolve()
    for rel in ["meta", "meta/episodes", "meta/episodes/chunk-000", "data", "data/chunk-000", "videos"]:
        p = real_ds / rel
        if p.is_dir():
            _warm_nfs_dir(p)
    vdir = real_ds / "videos"
    if vdir.is_dir():
        with suppress(OSError), os.scandir(vdir) as it:
            for cam in it:
                if cam.is_dir():
                    c0 = Path(cam.path) / "chunk-000"
                    if c0.is_dir():
                        _warm_nfs_dir(c0)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo-root", default="/home/shawn/桌面/lingbot-vla-v2")
    parser.add_argument("--pretrain-root", default="/mnt/pretrain_datasets")
    parser.add_argument("--require-real-json", action="store_true")
    args = parser.parse_args()

    sys.path.insert(0, args.repo_root)
    from lingbotvla.data.vla_data.base_dataset import VLADataset
    from lingbotvla.data.vla_data.utils import FeatureTransform

    root = Path(args.pretrain_root)
    tcfg = yaml.safe_load((root / "train_configs/pretrain.yaml").read_text())
    dcfg = SimpleNamespace(
        joints=[str(x) for x in tcfg["data"]["joints"]],
        cameras=tcfg["data"]["cameras"],
        norm_type=[str(x) for x in tcfg["data"]["norm_type"]],
        use_future_image=True,
    )
    mcfg = SimpleNamespace(max_state_dim=55, max_action_dim=55, tokenizer_max_length=72)

    # 1. Check every single line in pretrain_all.txt
    all_lines = [
        ln.strip()
        for ln in (root / "manifests/pretrain_all.txt").read_text().splitlines()
        if ln.strip()
    ]
    print(f"[MANIFEST AUDIT] Total entries in pretrain_all.txt: {len(all_lines)}")
    by_robot: dict[str, list[str]] = {}
    for ln in all_lines:
        parts = ln.split(" ")
        assert len(parts) == 2, f"Bad line (space in path?): {ln!r}"
        rname, ds_path = parts
        assert ds_path.startswith("/"), f"Path must be absolute for lerobot==0.4.2: {ds_path}"
        assert (Path(ds_path) / "meta/info.json").is_file(), f"Missing meta/info.json: {ds_path}"
        by_robot.setdefault(rname, []).append(ds_path)
    print(f"[MANIFEST AUDIT OK] {len(by_robot)} robot_configs covering {len(all_lines)} valid v3.0 datasets.")

    # Select representative test entries covering ALL robot_configs and internal schema variants
    # Pick smallest representative tasks for multi-task AgiBot configs so HF Arrow caching stays fast
    test_cases: list[tuple[str, str]] = []
    with _nfs_readonly_open_retry():
        for rname, paths in by_robot.items():
            if rname == "galaxea_r1lite_15hz":
                f64 = [p for p in paths if "Arrange_Mineral_Water_Bottles_On_The_Desk_20250721_008" in p]
                chosen = [paths[0]] + f64 + [paths[-1]]
            elif rname in {"agibot_g2_stationary", "agibot_g2_mobile_world_model"}:
                # Cover both with_pose (169D) and no_pose (162D) sub-variants (smallest of each)
                wp = sorted((p for p in paths if p.endswith("_with_pose")), key=_dataset_num_episodes)
                np_ = sorted((p for p in paths if p.endswith("_no_pose")), key=_dataset_num_episodes)
                chosen = ([wp[0]] if wp else []) + ([np_[0]] if np_ else [])
                if not chosen:
                    sp = sorted(paths, key=_dataset_num_episodes)
                    chosen = [sp[0], sp[-1]] if len(sp) > 1 else sp
            elif rname == "agibot_g2_mobile_manip":
                # Cover both normal demo and PolicyRollout sub-variants (smallest of each)
                demo = sorted((p for p in paths if p.endswith("_demo")), key=_dataset_num_episodes)
                pr = sorted((p for p in paths if p.endswith("_policy_rollout")), key=_dataset_num_episodes)
                chosen = ([demo[0]] if demo else [paths[0]]) + ([pr[0]] if pr else [paths[-1]])
            elif rname in {"agibot_alpha", "agibot_g2_mobile_scene", "agibot_g2_sim"}:
                sp = sorted(paths, key=_dataset_num_episodes)
                chosen = [sp[0], sp[1]] if len(sp) > 1 else sp
            elif rname.startswith("robomind_"):
                sp = sorted(paths, key=_dataset_num_episodes)
                chosen = [sp[0], sp[-1]] if len(sp) > 1 else sp
            else:
                chosen = paths
            for p in chosen:
                test_cases.append((rname, p))

    failures = []
    with _nfs_readonly_open_retry():
      for rname, ds_path in test_cases:
        ryaml = root / "robot_configs" / f"{rname}.yaml"
        rcfg = yaml.safe_load(ryaml.read_text())
        norm_p = Path(rcfg["norm_stats"])
        print(f"\n[TEST] {rname} <- {Path(ds_path).name}")
        try:
            _warm_dataset_chunk0(Path(ds_path))
            assert norm_p.is_file() or not args.require_real_json, f"Missing real norm_stats JSON: {norm_p}"
            if norm_p.is_file():
                ns = json.loads(norm_p.read_text())["norm_stats"]
                for k, v in ns.items():
                    for stat_k, arr in v.items():
                        assert np.isfinite(np.asarray(arr, dtype=float)).all(), f"Non-finite in {norm_p}:{k}.{stat_k}"

            # 1) Norm path
            ds_norm = VLADataset(
                repo_id=ds_path,
                data_name=rname,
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
                data_name=rname,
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
            _warm_dataset_chunk0(Path(ds_path))
            for _attempt in range(3):
                try:
                    raw = ds_tr.check_lerobot_item(ds_tr.dataset[0])
                    break
                except RuntimeError as _e:
                    if "Permission denied" not in str(_e) or _attempt == 2:
                        raise
                    time.sleep(0.2 * (_attempt + 1))
                    _warm_dataset_chunk0(Path(ds_path))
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
            top = padded["image"]["observation.images.camera_top"]
            fut = padded["future_image"]["observation.images.camera_top"]
            assert top.dtype == torch.uint8 and int(top.max()) > 0
            assert fut.dtype == torch.uint8 and int(fut.max()) > 0
            _ = ft.unapply({
                "state": padded["state"],
                "actions": padded["action"],
                "state_joint_mask": padded["state_joint_mask"],
                "action_joint_mask": padded["action_joint_mask"],
            })
            print(
                f"  [PASS real_json] fps={ds_norm.dataset_meta.fps} eps={ds_norm.dataset.num_episodes} "
                f"frames={ds_norm.dataset.num_frames} state_mask={int(padded['state_joint_mask'].sum())} "
                f"action_mask={int(padded['action_joint_mask'].sum())} cams={len(padded['image'])}"
            )
        except Exception as e:
            import traceback
            traceback.print_exc()
            failures.append((rname, ds_path, repr(e)))

    print(f"\n================ FINAL SUMMARY ================")
    print(f"Tested {len(test_cases)} cases across {len(by_robot)} robot_configs; failures={len(failures)}")
    for f in failures:
        print("  FAIL:", f)
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()

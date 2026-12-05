#!/usr/bin/env python3
"""Rewrite root path prefixes in robot_configs, manifests, and train_configs.

Why absolute paths:
  In lerobot==0.4.2, `LeRobotDataset(repo_id=...)` joins relative paths under
  `~/.cache/huggingface/lerobot/...`, whereas absolute paths (`/abs/path/...`)
  are used directly. Run this script ONCE after uploading to your cluster!

Usage (on cluster, after uploading to /cluster/data/pretrain_datasets):
  python3 /cluster/data/pretrain_datasets/scripts/rewrite_root.py /cluster/data/pretrain_datasets
"""

import argparse
from pathlib import Path


def detect_old_root(base_dir: Path) -> str:
    sample = base_dir / "manifests/pretrain_all.txt"
    if sample.exists():
        line = sample.read_text(encoding="utf-8").strip().splitlines()[0]
        _, ds_path = line.split(" ", 1)
        marker = "/datasets/"
        if marker in ds_path:
            return ds_path.split(marker, 1)[0]
    return "/mnt/pretrain_datasets"


def main() -> None:
    default_base = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "new_root",
        nargs="?",
        default=None,
        help="New absolute root path (default: --base-dir)",
    )
    parser.add_argument(
        "--base-dir",
        type=Path,
        default=default_base,
        help="Pretrain datasets directory containing robot_configs/manifests/train_configs",
    )
    parser.add_argument(
        "--old-root",
        default=None,
        help="Existing root prefix to replace (auto-detected from manifests if omitted)",
    )
    args = parser.parse_args()

    base_dir = args.base_dir.resolve()
    new_root = args.new_root or str(base_dir)
    old_root = args.old_root or detect_old_root(base_dir)
    old_prefix = old_root.rstrip("/") + "/"
    new_prefix = new_root.rstrip("/") + "/"

    if old_prefix == new_prefix:
        print(f"Already using root prefix: {new_prefix} (no changes needed).")
        return

    targets = (
        list((base_dir / "robot_configs").glob("*.yaml"))
        + list((base_dir / "manifests").rglob("*.txt"))
        + list((base_dir / "train_configs").glob("*.yaml"))
    )

    changed = 0
    for path in sorted(targets):
        text = path.read_text(encoding="utf-8")
        if old_prefix in text:
            path.write_text(text.replace(old_prefix, new_prefix), encoding="utf-8")
            changed += 1
            print(f"updated: {path.relative_to(base_dir)}")

    print(f"Done. Updated {changed} files ({old_prefix} -> {new_prefix}).")


if __name__ == "__main__":
    main()

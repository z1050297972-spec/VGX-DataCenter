#!/usr/bin/env python3
"""Manifest loader supporting both LingBot `.txt` manifests and RDP 8601 PassedManifestExport JSON.

Supported formats:
  1. Traditional LingBot text manifest (`.txt`): lines of `<robot_name> <abs_dataset_path>`.
  2. RDP 8601 `/models` exported JSON (`PassedManifestExport` from ADR 0016):
     `{"arch_slug": ..., "datasets": [{"dataset_id": ..., "passed_subsets": [{"subset_path": ..., "verdict": "pass"|"warn"}]}]}`.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path


def is_rdp_json_manifest(manifest_path: Path) -> bool:
    if manifest_path.suffix.lower() == ".json":
        return True
    raw = manifest_path.read_text(encoding="utf-8").lstrip()
    return raw.startswith("{")


def load_dataset_paths(
    manifest_path: Path,
    *,
    robot_name: str,
    dataset_ids: set[str] | None = None,
    include_warn: bool = True,
    robot_types: set[str] | None = None,
) -> list[str]:
    """Return ordered, deduplicated absolute dataset paths from `.txt` or RDP 8601 `.json`."""
    if is_rdp_json_manifest(manifest_path):
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("datasets"), list):
            raise ValueError(
                f"Invalid RDP PassedManifestExport JSON at {manifest_path}: expected object with 'datasets' list"
            )
        allowed_verdicts = {"pass", "warn"} if include_warn else {"pass"}
        seen: set[str] = set()
        paths: list[str] = []
        for ds in payload["datasets"]:
            if not isinstance(ds, dict):
                continue
            ds_id = str(ds.get("dataset_id") or "")
            if dataset_ids and ds_id not in dataset_ids:
                continue
            for sub in ds.get("passed_subsets") or []:
                if not isinstance(sub, dict):
                    continue
                verdict = str(sub.get("verdict") or "pass").lower()
                if verdict not in allowed_verdicts:
                    continue
                rtype = str(sub.get("robot_type") or "")
                if robot_types and rtype not in robot_types:
                    continue
                p = str(sub.get("subset_path") or "").strip()
                if not p:
                    continue
                if " " in p or not p.startswith("/"):
                    raise ValueError(f"Invalid subset_path in {manifest_path}: {p!r}")
                if p not in seen:
                    seen.add(p)
                    paths.append(p)
        return paths

    seen = set()
    paths = []
    for ln in manifest_path.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        rname, p = ln.split(" ", 1)
        p = p.strip()
        if rname == robot_name:
            if " " in p or not p.startswith("/"):
                raise ValueError(f"Invalid dataset path in {manifest_path}: {p!r}")
            if p not in seen:
                seen.add(p)
                paths.append(p)
    return paths


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert RDP 8601 /models PassedManifestExport JSON into a LingBot '<robot_name> <path>' .txt manifest."
    )
    parser.add_argument("--input", required=True, type=Path, help="Path to RDP 8601 PassedManifestExport JSON")
    parser.add_argument("--robot-name", required=True, help="Target LingBot robot_config name for emitted lines")
    parser.add_argument("--output", required=True, type=Path, help="Output .txt manifest path")
    parser.add_argument("--dataset-id", action="append", default=[], help="Optional dataset_id filter (repeatable)")
    parser.add_argument("--robot-type", action="append", default=[], help="Optional subset robot_type filter (repeatable)")
    parser.add_argument(
        "--pass-only",
        action="store_true",
        help="Exclude verdict='warn' subsets and keep only verdict='pass'",
    )
    args = parser.parse_args()

    ds_ids = {x.strip() for x in args.dataset_id if x.strip()} or None
    rtypes = {x.strip() for x in args.robot_type if x.strip()} or None
    paths = load_dataset_paths(
        args.input,
        robot_name=args.robot_name,
        dataset_ids=ds_ids,
        include_warn=not args.pass_only,
        robot_types=rtypes,
    )
    if not paths:
        raise SystemExit(f"No matching subsets found in {args.input}")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{args.robot_name} {p}" for p in paths]
    args.output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[EXPORT-TXT] Wrote {len(lines)} subset(s) -> {args.output}")


if __name__ == "__main__":
    main()

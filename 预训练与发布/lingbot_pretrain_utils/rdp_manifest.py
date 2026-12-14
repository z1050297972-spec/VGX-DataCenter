#!/usr/bin/env python3
"""Manifest loader supporting both LingBot `.txt` manifests and RDP 8601 PassedManifestExport JSON.

Supported formats:
  1. Traditional LingBot text manifest (`.txt`): lines of `<robot_name> <abs_dataset_path>`.
  2. RDP 8601 `/models` exported JSON (`PassedManifestExport` from ADR 0016, v1.0+):
     `{"schema_version": "1.0", "arch_slug": ..., "datasets": [{"dataset_id": ..., "pipeline_decision": "ready", "freshness": "fresh", "robot_model": ..., "passed_subsets": [{"subset_path": ..., "verdict": "pass"|"warn", "state_dim": ..., "action_dim": ..., "subset_rel_path": ...}]}]}`.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import json
from pathlib import Path


@dataclass(frozen=True)
class ManifestSubsetEntry:
    subset_path: str
    dataset_id: str | None = None
    verdict: str = "pass"
    robot_type: str | None = None
    robot_model: str | None = None
    state_dim: int | None = None
    action_dim: int | None = None
    storage_root_name: str | None = None
    subset_rel_path: str | None = None
    pipeline_decision: str | None = None
    freshness: str | None = None


def is_rdp_json_manifest(manifest_path: Path) -> bool:
    if manifest_path.suffix.lower() == ".json":
        return True
    raw = manifest_path.read_text(encoding="utf-8").lstrip()
    return raw.startswith("{")


def _opt_str(val: object) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s or None


def _opt_int(val: object) -> int | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, int):
        return val
    return None


def load_manifest_entries(
    manifest_path: Path,
    *,
    robot_name: str,
    dataset_ids: set[str] | None = None,
    include_warn: bool = True,
    robot_types: set[str] | None = None,
    robot_models: set[str] | None = None,
    only_ready: bool = False,
    exclude_stale: bool = False,
    fail_on_stale: bool = False,
    state_dim: int | None = None,
    action_dim: int | None = None,
) -> list[ManifestSubsetEntry]:
    """Return ordered, deduplicated subset entries from `.txt` or RDP 8601 `.json`."""
    if is_rdp_json_manifest(manifest_path):
        payload = json.loads(manifest_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or not isinstance(payload.get("datasets"), list):
            raise ValueError(
                f"Invalid RDP PassedManifestExport JSON at {manifest_path}: expected object with 'datasets' list"
            )
        allowed_verdicts = {"pass", "warn"} if include_warn else {"pass"}
        seen: set[str] = set()
        entries: list[ManifestSubsetEntry] = []
        for ds in payload["datasets"]:
            if not isinstance(ds, dict):
                continue
            ds_id = str(ds.get("dataset_id") or "")
            if dataset_ids and ds_id not in dataset_ids:
                continue
            ds_robot_model = _opt_str(ds.get("robot_model"))
            if robot_models and (ds_robot_model or "") not in robot_models:
                continue
            decision = str(ds.get("pipeline_decision") or "").strip().lower()
            if only_ready and decision != "ready":
                continue
            freshness = str(ds.get("freshness") or "").strip().lower()
            if fail_on_stale and freshness != "fresh":
                raise ValueError(
                    f"Stale dataset {ds_id!r} (freshness={freshness or 'missing'!r}) in {manifest_path}"
                )
            if exclude_stale and freshness != "fresh":
                continue
            for sub in ds.get("passed_subsets") or []:
                if not isinstance(sub, dict):
                    continue
                verdict = str(sub.get("verdict") or "pass").lower()
                if verdict not in allowed_verdicts:
                    continue
                rtype = _opt_str(sub.get("robot_type"))
                if robot_types and (rtype or "") not in robot_types:
                    continue
                s_dim = _opt_int(sub.get("state_dim"))
                if state_dim is not None and s_dim != state_dim:
                    continue
                a_dim = _opt_int(sub.get("action_dim"))
                if action_dim is not None and a_dim != action_dim:
                    continue
                p = str(sub.get("subset_path") or "").strip()
                if not p:
                    continue
                if any(ch.isspace() for ch in p) or not p.startswith("/"):
                    raise ValueError(f"Invalid subset_path in {manifest_path}: {p!r}")
                if p not in seen:
                    seen.add(p)
                    entries.append(
                        ManifestSubsetEntry(
                            subset_path=p,
                            dataset_id=ds_id or None,
                            verdict=verdict,
                            robot_type=rtype,
                            robot_model=ds_robot_model,
                            state_dim=s_dim,
                            action_dim=a_dim,
                            storage_root_name=_opt_str(sub.get("storage_root_name")),
                            subset_rel_path=_opt_str(sub.get("subset_rel_path")),
                            pipeline_decision=decision or None,
                            freshness=freshness or None,
                        )
                    )
        return entries

    seen = set()
    entries = []
    for ln in manifest_path.read_text(encoding="utf-8").splitlines():
        ln = ln.strip()
        if not ln or ln.startswith("#"):
            continue
        rname, p = ln.split(" ", 1)
        p = p.strip()
        if rname == robot_name:
            if any(ch.isspace() for ch in p) or not p.startswith("/"):
                raise ValueError(f"Invalid dataset path in {manifest_path}: {p!r}")
            if p not in seen:
                seen.add(p)
                entries.append(ManifestSubsetEntry(subset_path=p))
    return entries


def load_dataset_paths(
    manifest_path: Path,
    *,
    robot_name: str,
    dataset_ids: set[str] | None = None,
    include_warn: bool = True,
    robot_types: set[str] | None = None,
    robot_models: set[str] | None = None,
    only_ready: bool = False,
    exclude_stale: bool = False,
    fail_on_stale: bool = False,
    state_dim: int | None = None,
    action_dim: int | None = None,
) -> list[str]:
    """Return ordered, deduplicated absolute dataset paths from `.txt` or RDP 8601 `.json`."""
    return [
        e.subset_path
        for e in load_manifest_entries(
            manifest_path,
            robot_name=robot_name,
            dataset_ids=dataset_ids,
            include_warn=include_warn,
            robot_types=robot_types,
            robot_models=robot_models,
            only_ready=only_ready,
            exclude_stale=exclude_stale,
            fail_on_stale=fail_on_stale,
            state_dim=state_dim,
            action_dim=action_dim,
        )
    ]


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Convert RDP 8601 /models PassedManifestExport JSON into a LingBot '<robot_name> <path>' .txt manifest."
    )
    parser.add_argument("--input", required=True, type=Path, help="Path to RDP 8601 PassedManifestExport JSON")
    parser.add_argument("--robot-name", required=True, help="Target LingBot robot_config name for emitted lines")
    parser.add_argument("--output", required=True, type=Path, help="Output .txt manifest path")
    parser.add_argument("--dataset-id", action="append", default=[], help="Optional dataset_id filter (repeatable)")
    parser.add_argument("--robot-type", action="append", default=[], help="Optional subset robot_type filter (repeatable)")
    parser.add_argument("--robot-model", action="append", default=[], help="Optional dataset robot_model filter (repeatable)")
    parser.add_argument("--state-dim", type=int, default=None, help="Optional subset state_dim filter")
    parser.add_argument("--action-dim", type=int, default=None, help="Optional subset action_dim filter")
    parser.add_argument(
        "--pass-only",
        action="store_true",
        help="Exclude verdict='warn' subsets and keep only verdict='pass'",
    )
    parser.add_argument(
        "--only-ready",
        action="store_true",
        help="Keep only datasets with pipeline_decision='ready'",
    )
    parser.add_argument(
        "--exclude-stale",
        action="store_true",
        help="Exclude datasets whose freshness is not 'fresh'",
    )
    parser.add_argument(
        "--fail-on-stale",
        action="store_true",
        help="Abort with error if any matching dataset has freshness != 'fresh'",
    )
    args = parser.parse_args()

    ds_ids = {x.strip() for x in args.dataset_id if x.strip()} or None
    rtypes = {x.strip() for x in args.robot_type if x.strip()} or None
    rmodels = {x.strip() for x in args.robot_model if x.strip()} or None
    paths = load_dataset_paths(
        args.input,
        robot_name=args.robot_name,
        dataset_ids=ds_ids,
        include_warn=not args.pass_only,
        robot_types=rtypes,
        robot_models=rmodels,
        only_ready=args.only_ready,
        exclude_stale=args.exclude_stale,
        fail_on_stale=args.fail_on_stale,
        state_dim=args.state_dim,
        action_dim=args.action_dim,
    )
    if not paths:
        raise SystemExit(f"No matching subsets found in {args.input}")

    args.output.parent.mkdir(parents=True, exist_ok=True)
    lines = [f"{args.robot_name} {p}" for p in paths]
    args.output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"[EXPORT-TXT] Wrote {len(lines)} subset(s) -> {args.output}")


if __name__ == "__main__":
    main()

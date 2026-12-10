#!/usr/bin/env python3
"""Single-source deterministic release builder for LingBot-VLA 2.0 pretrain datasets (Contract C7-WP3).

Reads a strict 5-column human-intent TSV (`release-input.tsv`, with NO `frames` or `F`):
  `source_group<TAB>robot_config<TAB>storage_root<TAB>source_rel<TAB>target_rel`

Validates:
  - safe relative POSIX paths (no `..`, `.`, leading/trailing `/`, backslashes, whitespace)
  - no duplicate source subsets (by `(storage_root, source_rel)` or resolved realpath)
  - no duplicate or nested `target_rel` paths
  - every `robot_config` YAML exists under `--robot-config-root`
  - every subset exists under its mapped storage root and has a valid, consistent `.dataset_seal.json`
    (`F`, `seal_sha256`, `total_episodes`, `total_frames`)

Atomically stages, self-validates, and commits 4 byte-deterministic artifacts sorted strictly by
`target_rel` (UTF-8 byte order), cleaning up stale `manifests/by_source/*.txt` files:
  1. `manifests/pretrain_all.txt`
  2. `manifests/by_source/<source_group>.txt` (pairwise disjoint; union == `pretrain_all.txt`)
  3. `scripts/upload_manifest.tsv` (4-column legacy compatible: `source_real_path\ttarget_rel_path\tsource_group\trobot_config`)
  4. `manifests/release_manifest.json` (frozen 5-column intent + seal identity/counts + totals)
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import threading
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dataset_seal import (  # noqa: E402
    SEAL_FILENAME,
    SealError,
    compute_fingerprint_F,
    iter_seal_files,
    read_seal_header,
    seal_file_sha256,
    verify_dataset_seal,
)

RELEASE_MANIFEST_SCHEMA_VERSION = 1
EXPECTED_TSV_HEADER = ("source_group", "robot_config", "storage_root", "source_rel", "target_rel")
UPLOAD_MANIFEST_HEADER = "source_real_path\ttarget_rel_path\tsource_group\trobot_config"
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class ReleaseBuildError(ValueError):
    """Raised when release-input validation, seal verification, or artifact generation fails."""


@dataclass(frozen=True)
class ReleaseIntentRow:
    source_group: str
    robot_config: str
    storage_root: str
    source_rel: str
    target_rel: str
    line_no: int = 0


def validate_safe_identifier(value: str, field_name: str) -> str:
    if not isinstance(value, str) or not _SAFE_IDENT_RE.match(value):
        raise ReleaseBuildError(
            f"Invalid {field_name}: {value!r} (must match {_SAFE_IDENT_RE.pattern}, no slashes or whitespace)"
        )
    if value in {".", ".."}:
        raise ReleaseBuildError(f"Invalid {field_name}: {value!r}")
    return value


def validate_safe_rel_path(rel_path: str, field_name: str) -> str:
    """Validate a canonical, non-escaping, spaceless relative POSIX path."""
    if not isinstance(rel_path, str) or not rel_path:
        raise ReleaseBuildError(f"Empty or non-string {field_name}: {rel_path!r}")
    if rel_path.startswith("/") or rel_path.endswith("/"):
        raise ReleaseBuildError(f"{field_name} must be a relative path without leading/trailing '/': {rel_path!r}")
    if "\\" in rel_path or "\x00" in rel_path or "//" in rel_path:
        raise ReleaseBuildError(f"Non-canonical {field_name}: {rel_path!r}")
    if any(ch.isspace() for ch in rel_path):
        raise ReleaseBuildError(f"{field_name} must not contain whitespace: {rel_path!r}")
    parts = rel_path.split("/")
    for part in parts:
        if part in {"", ".", ".."}:
            raise ReleaseBuildError(f"Unsafe path segment in {field_name}: {rel_path!r}")
    return rel_path


def validate_abs_root(root_str: str, field_name: str = "target_root") -> str:
    if not isinstance(root_str, str) or not root_str.startswith("/"):
        raise ReleaseBuildError(f"{field_name} must be an absolute path: {root_str!r}")
    if any(ch.isspace() for ch in root_str) or "\x00" in root_str:
        raise ReleaseBuildError(f"{field_name} must not contain whitespace or NUL: {root_str!r}")
    cleaned = root_str.rstrip("/")
    if not cleaned:
        raise ReleaseBuildError(f"{field_name} cannot be filesystem root '/': {root_str!r}")
    return cleaned


def parse_root_maps(
    root_map_args: Sequence[str] = (),
    root_map_file: Path | None = None,
) -> dict[str, Path]:
    """Parse repeatable `name=/abs/path` pairs and/or a JSON mapping file into `{name: Path}`."""
    mapping: dict[str, Path] = {}

    def _add_pair(name: str, raw_path: str) -> None:
        key = validate_safe_identifier(name.strip(), "storage_root")
        cleaned = validate_abs_root(str(raw_path).strip(), f"root_map[{key}]")
        if key in mapping:
            raise ReleaseBuildError(f"Duplicate storage_root in root-map: {key!r}")
        mapping[key] = Path(cleaned)

    if root_map_file is not None:
        if not root_map_file.is_file():
            raise ReleaseBuildError(f"root-map JSON file not found: {root_map_file}")
        obj = json.loads(root_map_file.read_text(encoding="utf-8"))
        if not isinstance(obj, dict) or not obj:
            raise ReleaseBuildError(f"root-map JSON must be a non-empty object: {root_map_file}")
        for k, v in obj.items():
            if not isinstance(v, str):
                raise ReleaseBuildError(f"root-map JSON value for {k!r} must be a string path")
            _add_pair(str(k), v)

    for raw in root_map_args:
        item = raw.strip()
        if not item:
            continue
        if "=" in item:
            name, path_str = item.split("=", 1)
            _add_pair(name, path_str)
        else:
            p = Path(item)
            if not p.is_file():
                raise ReleaseBuildError(
                    f"Invalid --root-map entry {raw!r}: expected 'name=/abs/path' or path to JSON mapping file"
                )
            obj = json.loads(p.read_text(encoding="utf-8"))
            if not isinstance(obj, dict) or not obj:
                raise ReleaseBuildError(f"root-map JSON must be a non-empty object: {p}")
            for k, v in obj.items():
                if not isinstance(v, str):
                    raise ReleaseBuildError(f"root-map JSON value for {k!r} must be a string path")
                _add_pair(str(k), v)

    if not mapping:
        raise ReleaseBuildError("At least one --root-map or --root-map-file entry is required")
    return mapping


def parse_release_input_tsv(tsv_path: Path) -> list[ReleaseIntentRow]:
    """Parse strict 5-column `release-input.tsv` without `frames` or `F`."""
    if not tsv_path.is_file():
        raise ReleaseBuildError(f"release-input.tsv not found: {tsv_path}")

    raw_lines = tsv_path.read_text(encoding="utf-8").splitlines()
    header_seen = False
    rows: list[ReleaseIntentRow] = []

    for line_no, raw_line in enumerate(raw_lines, 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        cols = raw_line.split("\t")
        if not header_seen:
            if tuple(c.strip() for c in cols) != EXPECTED_TSV_HEADER:
                raise ReleaseBuildError(
                    f"Invalid header in {tsv_path}:{line_no}: expected {list(EXPECTED_TSV_HEADER)}, got {cols!r}"
                )
            header_seen = True
            continue
        if len(cols) != 5:
            raise ReleaseBuildError(
                f"Expected exactly 5 tab-separated columns in {tsv_path}:{line_no}, got {len(cols)}: {raw_line!r}"
            )
        source_group, robot_config, storage_root, source_rel, target_rel = cols
        rows.append(
            ReleaseIntentRow(
                source_group=validate_safe_identifier(source_group, "source_group"),
                robot_config=validate_safe_identifier(robot_config, "robot_config"),
                storage_root=validate_safe_identifier(storage_root, "storage_root"),
                source_rel=validate_safe_rel_path(source_rel, "source_rel"),
                target_rel=validate_safe_rel_path(target_rel, "target_rel"),
                line_no=line_no,
            )
        )

    if not header_seen:
        raise ReleaseBuildError(f"Empty release-input.tsv (missing 5-column header): {tsv_path}")
    if not rows:
        raise ReleaseBuildError(f"release-input.tsv contains 0 subset rows: {tsv_path}")
    return rows


def check_target_rel_disjoint(target_rels: Sequence[str]) -> None:
    """Reject duplicate or nested `target_rel` paths (e.g. `datasets/a` and `datasets/a/b`)."""
    seen: set[str] = set()
    for rel in target_rels:
        if rel in seen:
            raise ReleaseBuildError(f"Duplicate target_rel: {rel!r}")
        seen.add(rel)

    for rel in target_rels:
        parts = rel.split("/")
        for depth in range(1, len(parts)):
            ancestor = "/".join(parts[:depth])
            if ancestor in seen:
                raise ReleaseBuildError(f"Nested target_rel conflict: {rel!r} is nested under {ancestor!r}")


def _verify_subset_seal_fast(src_abs: Path) -> dict[str, Any]:
    """Verify seal header, internal `files` -> `F` consistency, and `meta/info.json` counts."""
    sp = src_abs / SEAL_FILENAME
    if sp.is_symlink():
        raise SealError(f"{SEAL_FILENAME} must not be a symlink: {sp}")
    if not sp.is_file():
        raise SealError(f"Missing {SEAL_FILENAME} in subset: {src_abs}")
    header = read_seal_header(sp)
    entries = list(iter_seal_files(sp))
    recomputed_F = compute_fingerprint_F(entries)
    if recomputed_F != header["F"]:
        raise SealError(f"Seal fingerprint F mismatch in {src_abs}: header={header['F']} recomputed={recomputed_F}")

    info_path = src_abs / "meta/info.json"
    if not info_path.is_file():
        raise SealError(f"Missing meta/info.json in subset: {src_abs}")
    info = json.loads(info_path.read_text(encoding="utf-8"))
    if int(info.get("total_episodes", -1)) != int(header["total_episodes"]):
        raise SealError(
            f"Seal total_episodes mismatch in {src_abs}: "
            f"seal={header['total_episodes']} vs info.json={info.get('total_episodes')}"
        )
    if int(info.get("total_frames", -1)) != int(header["total_frames"]):
        raise SealError(
            f"Seal total_frames mismatch in {src_abs}: "
            f"seal={header['total_frames']} vs info.json={info.get('total_frames')}"
        )
    return {
        "F": header["F"],
        "seal_sha256": seal_file_sha256(sp),
        "total_episodes": int(header["total_episodes"]),
        "total_frames": int(header["total_frames"]),
    }


def _read_and_verify_one_subset(
    row: ReleaseIntentRow,
    root_map: Mapping[str, Path],
    seal_check: str,
) -> tuple[ReleaseIntentRow, Path, dict[str, Any]]:
    storage_base = root_map[row.storage_root]
    resolved_base = storage_base.resolve()
    candidate = storage_base / row.source_rel
    if not candidate.exists() or not candidate.is_dir():
        raise ReleaseBuildError(
            f"Source subset directory does not exist (line {row.line_no}): {candidate}"
        )
    resolved_src = candidate.resolve()
    try:
        resolved_src.relative_to(resolved_base)
    except ValueError as exc:
        raise ReleaseBuildError(
            f"Source subset escapes storage_root {row.storage_root!r} ({resolved_base}): {candidate} -> {resolved_src}"
        ) from exc

    seal_path = resolved_src / SEAL_FILENAME
    if not seal_path.exists():
        raise ReleaseBuildError(f"Missing {SEAL_FILENAME} in source subset: {resolved_src}")

    try:
        if seal_check == "full":
            seal_info = verify_dataset_seal(resolved_src, strict_counts=True, workers=1)
        elif seal_check == "fast":
            seal_info = _verify_subset_seal_fast(resolved_src)
        else:
            raise ReleaseBuildError(f"Unsupported seal_check mode: {seal_check!r}")
    except SealError as exc:
        raise ReleaseBuildError(f"Seal validation failed for {resolved_src} (target_rel={row.target_rel!r}): {exc}") from exc

    return row, resolved_src, seal_info


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        with suppress(OSError):
            tmp.unlink()
        raise


def build_release(
    *,
    input_tsv: Path,
    root_map: Mapping[str, Path],
    target_root: str,
    robot_config_root: Path,
    out_dir: Path,
    seal_check: str = "full",
    workers: int = 1,
) -> dict[str, Any]:
    """Validate release-input.tsv and atomically emit all 4 deterministic release artifacts."""
    target_root_clean = validate_abs_root(target_root, "target_root")
    rows = parse_release_input_tsv(input_tsv)

    if not robot_config_root.is_dir():
        raise ReleaseBuildError(f"robot_config_root directory not found: {robot_config_root}")

    # Validate storage_root membership, robot_config existence, duplicate sources, and disjoint target_rels
    seen_source_pairs: set[tuple[str, str]] = set()
    for row in rows:
        if row.storage_root not in root_map:
            raise ReleaseBuildError(
                f"Unknown storage_root {row.storage_root!r} (line {row.line_no}); "
                f"known roots: {sorted(root_map.keys())}"
            )
        rcfg_path = robot_config_root / f"{row.robot_config}.yaml"
        if not rcfg_path.is_file():
            raise ReleaseBuildError(
                f"Missing robot_config YAML for {row.robot_config!r} (line {row.line_no}): {rcfg_path}"
            )
        src_pair = (row.storage_root, row.source_rel)
        if src_pair in seen_source_pairs:
            raise ReleaseBuildError(f"Duplicate source subset in release-input.tsv: {src_pair}")
        seen_source_pairs.add(src_pair)

    check_target_rel_disjoint([r.target_rel for r in rows])

    # Sort deterministically by target_rel UTF-8 byte order BEFORE verifying and generating
    sorted_rows = sorted(rows, key=lambda r: r.target_rel.encode("utf-8"))

    # Verify all subsets and read seal metadata
    max_w = max(1, int(workers))
    if max_w > 1 and len(sorted_rows) > 1:
        with ThreadPoolExecutor(max_workers=min(max_w, len(sorted_rows))) as pool:
            verified = list(
                pool.map(lambda r: _read_and_verify_one_subset(r, root_map, seal_check), sorted_rows)
            )
    else:
        verified = [_read_and_verify_one_subset(r, root_map, seal_check) for r in sorted_rows]

    # Reject duplicate resolved realpaths across distinct storage_root aliases
    seen_realpaths: dict[str, str] = {}
    for row, resolved_src, _ in verified:
        rp = str(resolved_src)
        if rp in seen_realpaths:
            raise ReleaseBuildError(
                f"Duplicate physical source subset {rp!r} referenced by both "
                f"{seen_realpaths[rp]!r} and {row.target_rel!r}"
            )
        seen_realpaths[rp] = row.target_rel

    # Build deterministic artifact payloads in memory
    pretrain_all_lines: list[str] = []
    by_source_lines: dict[str, list[str]] = {}
    upload_tsv_lines: list[str] = [UPLOAD_MANIFEST_HEADER]
    manifest_entries: list[dict[str, Any]] = []

    robot_configs_seen: set[str] = set()
    total_episodes = 0
    total_frames = 0

    for row, resolved_src, seal_info in verified:
        full_target_path = f"{target_root_clean}/{row.target_rel}"
        manifest_line = f"{row.robot_config} {full_target_path}"
        pretrain_all_lines.append(manifest_line)
        by_source_lines.setdefault(row.source_group, []).append(manifest_line)
        upload_tsv_lines.append(f"{resolved_src}\t{row.target_rel}\t{row.source_group}\t{row.robot_config}")

        ep_cnt = int(seal_info["total_episodes"])
        fr_cnt = int(seal_info["total_frames"])
        total_episodes += ep_cnt
        total_frames += fr_cnt
        robot_configs_seen.add(row.robot_config)

        manifest_entries.append({
            "source_group": row.source_group,
            "robot_config": row.robot_config,
            "storage_root": row.storage_root,
            "source_rel": row.source_rel,
            "target_rel": row.target_rel,
            "F": str(seal_info["F"]),
            "seal_sha256": str(seal_info["seal_sha256"]),
            "total_episodes": ep_cnt,
            "total_frames": fr_cnt,
        })

    release_manifest_obj: dict[str, Any] = {
        "schema_version": RELEASE_MANIFEST_SCHEMA_VERSION,
        "target_root": target_root_clean,
        "subset_count": len(manifest_entries),
        "robot_config_count": len(robot_configs_seen),
        "source_group_count": len(by_source_lines),
        "total_episodes": total_episodes,
        "total_frames": total_frames,
        "entries": manifest_entries,
    }

    pretrain_all_text = "\n".join(pretrain_all_lines) + "\n"
    upload_tsv_text = "\n".join(upload_tsv_lines) + "\n"
    release_manifest_text = json.dumps(release_manifest_obj, indent=2, ensure_ascii=False) + "\n"

    # Stage ALL 4 artifact groups in a temp directory under out_dir and self-validate before committing
    out_dir.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(prefix=".build_release_stage_", dir=str(out_dir)))
    try:
        stage_manifests = stage_dir / "manifests"
        stage_by_source = stage_manifests / "by_source"
        stage_scripts = stage_dir / "scripts"
        stage_by_source.mkdir(parents=True, exist_ok=True)
        stage_scripts.mkdir(parents=True, exist_ok=True)

        stage_pretrain_all = stage_manifests / "pretrain_all.txt"
        stage_release_json = stage_manifests / "release_manifest.json"
        stage_upload_tsv = stage_scripts / "upload_manifest.tsv"

        stage_pretrain_all.write_text(pretrain_all_text, encoding="utf-8")
        stage_release_json.write_text(release_manifest_text, encoding="utf-8")
        stage_upload_tsv.write_text(upload_tsv_text, encoding="utf-8")

        managed_group_files: set[str] = set()
        for grp in sorted(by_source_lines.keys(), key=lambda s: s.encode("utf-8")):
            fname = f"{grp}.txt"
            managed_group_files.add(fname)
            (stage_by_source / fname).write_text("\n".join(by_source_lines[grp]) + "\n", encoding="utf-8")

        # Self-validate staged artifacts before touching live files
        staged_all = [ln for ln in stage_pretrain_all.read_text(encoding="utf-8").splitlines() if ln.strip()]
        staged_union: list[str] = []
        seen_union: set[str] = set()
        for fname in sorted(managed_group_files):
            grp_lines = [ln for ln in (stage_by_source / fname).read_text(encoding="utf-8").splitlines() if ln.strip()]
            for gl in grp_lines:
                if gl in seen_union:
                    raise ReleaseBuildError(f"Self-validation failed: duplicate entry across by_source: {gl!r}")
                seen_union.add(gl)
                staged_union.append(gl)
        if sorted(staged_union) != sorted(staged_all) or len(staged_all) != len(manifest_entries):
            raise ReleaseBuildError("Self-validation failed: union of by_source/*.txt != pretrain_all.txt")
        staged_tsv = [ln for ln in stage_upload_tsv.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if len(staged_tsv) != len(manifest_entries) + 1:
            raise ReleaseBuildError("Self-validation failed: upload_manifest.tsv row count mismatch")
        parsed_rm = json.loads(stage_release_json.read_text(encoding="utf-8"))
        if parsed_rm["subset_count"] != len(manifest_entries):
            raise ReleaseBuildError("Self-validation failed: release_manifest.json subset_count mismatch")

        # Commit staged artifacts atomically into out_dir & purge stale by_source/*.txt
        live_manifests = out_dir / "manifests"
        live_by_source = live_manifests / "by_source"
        live_scripts = out_dir / "scripts"
        live_by_source.mkdir(parents=True, exist_ok=True)
        live_scripts.mkdir(parents=True, exist_ok=True)

        for fname in sorted(managed_group_files):
            os.replace(stage_by_source / fname, live_by_source / fname)

        removed_stale: list[str] = []
        for existing in sorted(live_by_source.glob("*.txt")):
            if existing.name not in managed_group_files:
                existing.unlink()
                removed_stale.append(existing.name)

        os.replace(stage_pretrain_all, live_manifests / "pretrain_all.txt")
        os.replace(stage_release_json, live_manifests / "release_manifest.json")
        os.replace(stage_upload_tsv, live_scripts / "upload_manifest.tsv")
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)

    return {
        **release_manifest_obj,
        "out_dir": str(out_dir),
        "removed_stale_by_source": removed_stale,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Build 4 deterministic release artifacts from a single 5-column release-input.tsv."
    )
    parser.add_argument(
        "--input",
        dest="input_tsv",
        required=True,
        type=Path,
        help="Path to 5-column release-input.tsv (source_group, robot_config, storage_root, source_rel, target_rel)",
    )
    parser.add_argument(
        "--root-map",
        action="append",
        default=[],
        help="Storage root mapping 'name=/abs/path' or JSON file path (repeatable)",
    )
    parser.add_argument(
        "--root-map-file",
        type=Path,
        default=None,
        help="Optional JSON file mapping storage_root names to absolute paths",
    )
    parser.add_argument(
        "--target-root",
        required=True,
        help="Absolute target root path written into pretrain_all.txt / by_source / release_manifest.json",
    )
    parser.add_argument(
        "--robot-config-root",
        type=Path,
        default=None,
        help="Directory containing <robot_config>.yaml files (default: <out-dir>/robot_configs)",
    )
    parser.add_argument(
        "--out-dir",
        required=True,
        type=Path,
        help="Output pretrain root directory where manifests/ and scripts/ artifacts are written",
    )
    parser.add_argument(
        "--seal-check",
        choices=("full", "fast"),
        default="full",
        help="Seal verification depth: 'full' (default, verify_dataset_seal) or 'fast' (header + F + info.json)",
    )
    parser.add_argument("--workers", type=int, default=1, help="Parallel subset seal verification workers")
    parser.add_argument("--json", action="store_true", help="Print JSON summary to stdout")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        root_map = parse_root_maps(args.root_map, args.root_map_file)
        cfg_root = args.robot_config_root if args.robot_config_root is not None else (args.out_dir / "robot_configs")
        summary = build_release(
            input_tsv=args.input_tsv,
            root_map=root_map,
            target_root=args.target_root,
            robot_config_root=cfg_root,
            out_dir=args.out_dir,
            seal_check=args.seal_check,
            workers=args.workers,
        )
    except (ReleaseBuildError, SealError, OSError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        return 1

    if args.json:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        stale_note = (
            f" removed_stale={summary['removed_stale_by_source']}" if summary["removed_stale_by_source"] else ""
        )
        print(
            f"[BUILD-RELEASE OK] subsets={summary['subset_count']} robot_configs={summary['robot_config_count']} "
            f"source_groups={summary['source_group_count']} episodes={summary['total_episodes']:,} "
            f"frames={summary['total_frames']:,} target_root={summary['target_root']} -> {args.out_dir}{stale_note}",
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

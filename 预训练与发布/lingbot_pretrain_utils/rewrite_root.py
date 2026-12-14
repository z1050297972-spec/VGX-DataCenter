#!/usr/bin/env python3
"""Full-verification root-path rewriter & drift checker for LingBot-VLA 2.0 pretrain releases.

Fixes the legacy defect of returning early after inspecting only line 1 of `pretrain_all.txt`.

Modes:
  1. `--check-only` (strictly ZERO writes):
     Exhaustively verifies:
       - `manifests/release_manifest.json` schema, `target_root`, ordering, disjointness, totals
       - EVERY line of `manifests/pretrain_all.txt`
       - ALL `manifests/by_source/*.txt` (pairwise disjoint, union == `pretrain_all.txt`, no stale extras)
       - `scripts/upload_manifest.tsv` (4-column format and exact alignment with `release_manifest.json`)
       - ALL managed `robot_configs/*.yaml` (`norm_stats` under target root, JSON file exists,
         valid FP64 bounds, and `provenance.inputs` + `robot_config_sha256` match `release_manifest.json`)
       - `train_configs/pretrain.yaml` managed data nodes (`data.train_path`, `data.robot_config_root`)
     Exits non-zero on ANY stale root residue, missing file, extra `by_source` file, or fingerprint/count mismatch.

  2. Rewrite mode (default):
     - Rewrites `manifests/release_manifest.json`, EVERY line of `manifests/pretrain_all.txt` and
       managed `manifests/by_source/*.txt`, and ONLY the `norm_stats:` line in `robot_configs/*.yaml`.
     - In `train_configs/pretrain.yaml`, maintains a static header comment referencing
       `manifests/release_manifest.json` and patches ONLY `data.train_path` and
       `data.robot_config_root`, preserving all 7 cluster-specific model/tokenizer/depth/video/output
       paths and every other field/comment byte-for-byte.
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import threading
from typing import Any

import yaml

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from build_release import (  # noqa: E402
    RELEASE_MANIFEST_SCHEMA_VERSION,
    UPLOAD_MANIFEST_HEADER,
    ReleaseBuildError,
    check_target_rel_disjoint,
    validate_abs_root,
    validate_safe_rel_path,
)

STATIC_PRETRAIN_HEADER = (
    "# LingBot-VLA 2.0 全量预训练主配置（子集/帧数统计以 manifests/release_manifest.json 为唯一真源）"
)
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_TOP_KEY_RE = re.compile(r"^([A-Za-z0-9_.-]+)\s*:(.*)$")
_DATA_NODE_RE = re.compile(r"^(\s+)(train_path|robot_config_root)\s*:(.*)$")
_NORM_STATS_LINE_RE = re.compile(r"^(\s*norm_stats\s*:\s*)(.*?)(\s*(?:#.*)?)$")


def _atomic_write_text(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    except Exception:
        with suppress(OSError):
            tmp.unlink()
        raise


def _compute_robot_config_sha256_pure(yaml_path: Path) -> str:
    cfg = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    if not isinstance(cfg, dict):
        raise ValueError(f"Invalid robot_config YAML: {yaml_path}")
    canonical_cfg = {k: v for k, v in cfg.items() if k != "norm_stats"}
    payload = json.dumps(canonical_cfg, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _validate_norm_stats_json_pure(payload: Any, source_label: str) -> list[str]:
    """Pure-stdlib validation of finite values, constant-dim std==0, and Popoviciu bound."""
    errs: list[str] = []
    if not isinstance(payload, dict) or not isinstance(payload.get("norm_stats"), dict) or not payload["norm_stats"]:
        return [f"{source_label}: missing or invalid 'norm_stats' mapping"]
    required_keys = ("mean", "std", "min", "max", "q01", "q02", "q98", "q99")
    for feat, stats in payload["norm_stats"].items():
        if not isinstance(stats, dict):
            errs.append(f"{source_label}:{feat}: expected mapping")
            continue
        missing_k = [k for k in required_keys if k not in stats]
        if missing_k:
            errs.append(f"{source_label}:{feat}: missing stat keys {missing_k}")
            continue
        arrays: dict[str, list[float]] = {}
        bad_feat = False
        for k in required_keys:
            raw = stats[k]
            if not isinstance(raw, list) or not raw:
                errs.append(f"{source_label}:{feat}.{k}: expected non-empty list")
                bad_feat = True
                break
            vals: list[float] = []
            for x in raw:
                if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(float(x)):
                    errs.append(f"{source_label}:{feat}.{k}: non-finite or non-numeric value {x!r}")
                    bad_feat = True
                    break
                vals.append(float(x))
            if bad_feat:
                break
            arrays[k] = vals
        if bad_feat:
            continue
        mn, mx, sd = arrays["min"], arrays["max"], arrays["std"]
        if not (len(mn) == len(mx) == len(sd)):
            errs.append(f"{source_label}:{feat}: mismatched lengths min={len(mn)} max={len(mx)} std={len(sd)}")
            continue
        for d, (lo, hi, s) in enumerate(zip(mn, mx, sd)):
            if lo > hi:
                errs.append(f"{source_label}:{feat}[{d}]: min={lo} > max={hi}")
            if s < 0.0:
                errs.append(f"{source_label}:{feat}[{d}]: negative std={s}")
            if lo == hi and s != 0.0:
                errs.append(f"{source_label}:{feat}[{d}]: constant dim (min==max=={lo}) has non-zero std={s}")
            span = hi - lo
            bound = span / 2.0 + 1e-12 * max(1.0, span)
            if s > bound:
                errs.append(f"{source_label}:{feat}[{d}]: Popoviciu bound violated std={s} > {bound}")
    return errs


def patch_pretrain_yaml_text(text: str, new_root: str) -> str:
    """Update ONLY static header comment + `data.train_path` and `data.robot_config_root` in pretrain.yaml.

    Every other line (including all 7 cluster-custom model/tokenizer/depth/video/output paths,
    hyperparameters, inline lists, and comments) is preserved byte-for-byte.
    """
    new_root_clean = validate_abs_root(new_root, "new_root")
    orig_parsed = yaml.safe_load(text)
    if not isinstance(orig_parsed, dict) or not isinstance(orig_parsed.get("data"), dict):
        raise ValueError("pretrain.yaml must contain a top-level 'data' mapping")

    expected_train_path = f"{new_root_clean}/manifests/pretrain_all.txt"
    expected_robot_config_root = f"{new_root_clean}/robot_configs"

    lines = text.splitlines(keepends=True)
    if not lines:
        raise ValueError("pretrain.yaml is empty")

    # Determine dominant line ending
    eol = "\r\n" if lines[0].endswith("\r\n") else "\n"

    # Manage static header comment on line 0 without touching any other comments
    first_stripped = lines[0].rstrip("\r\n")
    if first_stripped == STATIC_PRETRAIN_HEADER:
        pass
    elif first_stripped.startswith("# LingBot-VLA 2.0"):
        lines[0] = STATIC_PRETRAIN_HEADER + eol
    elif "release_manifest.json" not in "".join(lines[:5]):
        lines.insert(0, STATIC_PRETRAIN_HEADER + eol)

    out_lines: list[str] = []
    current_section: str | None = None
    data_child_indent: int | None = None
    found_train_path = False
    found_robot_config_root = False

    for raw_line in lines:
        line_no_eol = raw_line.rstrip("\r\n")
        line_eol = raw_line[len(line_no_eol) :] or eol
        stripped = line_no_eol.strip()

        if not stripped or stripped.startswith("#"):
            out_lines.append(raw_line)
            continue

        leading_spaces = len(line_no_eol) - len(line_no_eol.lstrip(" "))
        if leading_spaces == 0:
            m_top = _TOP_KEY_RE.match(line_no_eol)
            if m_top:
                current_section = m_top.group(1)
                data_child_indent = None
            out_lines.append(raw_line)
            continue

        if current_section == "data":
            if data_child_indent is None:
                data_child_indent = leading_spaces
            if leading_spaces == data_child_indent:
                m_node = _DATA_NODE_RE.match(line_no_eol)
                if m_node:
                    indent_str, key_name, _rest = m_node.groups()
                    if key_name == "train_path":
                        out_lines.append(f"{indent_str}train_path: {expected_train_path}{line_eol}")
                        found_train_path = True
                        continue
                    if key_name == "robot_config_root":
                        out_lines.append(f"{indent_str}robot_config_root: {expected_robot_config_root}{line_eol}")
                        found_robot_config_root = True
                        continue

        out_lines.append(raw_line)

    if not found_train_path:
        raise ValueError("pretrain.yaml is missing managed key data.train_path")
    if not found_robot_config_root:
        raise ValueError("pretrain.yaml is missing managed key data.robot_config_root")

    patched = "".join(out_lines)

    # Hard structural verification: ONLY data.train_path and data.robot_config_root changed!
    new_parsed = yaml.safe_load(patched)
    if new_parsed["data"]["train_path"] != expected_train_path:
        raise ValueError("Post-patch verification failed for data.train_path")
    if new_parsed["data"]["robot_config_root"] != expected_robot_config_root:
        raise ValueError("Post-patch verification failed for data.robot_config_root")

    orig_cmp = json.loads(json.dumps(orig_parsed))
    new_cmp = json.loads(json.dumps(new_parsed))
    orig_cmp["data"].pop("train_path", None)
    orig_cmp["data"].pop("robot_config_root", None)
    new_cmp["data"].pop("train_path", None)
    new_cmp["data"].pop("robot_config_root", None)
    if orig_cmp != new_cmp:
        raise ValueError("Post-patch verification failed: unintended fields in pretrain.yaml were modified")

    return patched


def _patch_robot_config_norm_stats_text(
    text: str,
    new_root_clean: str,
    *,
    known_old_roots: list[str],
) -> tuple[str, bool]:
    """Update ONLY the `norm_stats:` line in a robot_config YAML, preserving comments and formatting."""
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    changed = False
    new_prefix = new_root_clean + "/"

    for raw_line in lines:
        line_no_eol = raw_line.rstrip("\r\n")
        line_eol = raw_line[len(line_no_eol) :]
        m = _NORM_STATS_LINE_RE.match(line_no_eol)
        if m and not line_no_eol.lstrip().startswith("#"):
            key_prefix, raw_val, trailing_comment = m.groups()
            val = raw_val.strip()
            quote_char = ""
            if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
                quote_char = val[0]
                val = val[1:-1]

            new_val = val
            if val.startswith(new_prefix):
                new_val = val
            else:
                matched_old = False
                for old_r in known_old_roots:
                    old_p = old_r.rstrip("/") + "/"
                    if old_p != new_prefix and val.startswith(old_p):
                        new_val = new_prefix + val[len(old_p) :]
                        matched_old = True
                        break
                if not matched_old:
                    m_ns = re.search(r"/(norm_stats[^/\s]*/.+)$", val)
                    if m_ns:
                        new_val = new_prefix + m_ns.group(1)

            if new_val != val:
                rendered_val = f"{quote_char}{new_val}{quote_char}" if quote_char else new_val
                out.append(f"{key_prefix}{rendered_val}{trailing_comment}{line_eol}")
                changed = True
                continue
        out.append(raw_line)

    return "".join(out), changed


def _rewrite_manifest_txt_lines(
    text: str,
    new_root_clean: str,
    *,
    known_old_roots: list[str],
) -> tuple[str, bool]:
    """Fallback per-line rewriter for `.txt` manifests when `release_manifest.json` is absent."""
    new_prefix = new_root_clean + "/"
    out_lines: list[str] = []
    changed = False
    for raw_line in text.splitlines(keepends=True):
        line_no_eol = raw_line.rstrip("\r\n")
        line_eol = raw_line[len(line_no_eol) :]
        stripped = line_no_eol.strip()
        if not stripped or stripped.startswith("#"):
            out_lines.append(raw_line)
            continue
        parts = stripped.split(" ", 1)
        if len(parts) != 2:
            out_lines.append(raw_line)
            continue
        rname, ds_path = parts[0], parts[1].strip()
        new_path = ds_path
        if not ds_path.startswith(new_prefix):
            matched = False
            for old_r in known_old_roots:
                old_p = old_r.rstrip("/") + "/"
                if old_p != new_prefix and ds_path.startswith(old_p):
                    new_path = new_prefix + ds_path[len(old_p) :]
                    matched = True
                    break
            if not matched and "/datasets/" in ds_path:
                new_path = new_prefix + "datasets/" + ds_path.split("/datasets/", 1)[1].lstrip("/")
        if new_path != ds_path:
            out_lines.append(f"{rname} {new_path}{line_eol}")
            changed = True
        else:
            out_lines.append(raw_line)
    return "".join(out_lines), changed


def check_release_root(
    base_dir: Path,
    expected_root: str,
    *,
    old_root: str | None = None,
) -> list[str]:
    """Strictly read-only (ZERO writes) full consistency & drift audit across all release files.

    Returns a list of human-readable error strings (empty list == 100% pass).
    """
    base = base_dir.resolve()
    expected_clean = validate_abs_root(expected_root, "expected_root")
    expected_prefix = expected_clean + "/"
    old_prefix = (old_root.rstrip("/") + "/") if old_root and old_root.rstrip("/") != expected_clean else None

    errors: list[str] = []

    # 1. Validate manifests/release_manifest.json
    rm_path = base / "manifests/release_manifest.json"
    entries: list[dict[str, Any]] | None = None
    expected_all_lines: list[str] | None = None
    expected_by_source: dict[str, list[str]] | None = None
    expected_robot_inputs: dict[str, list[list[str]]] = {}

    if not rm_path.is_file():
        errors.append(f"Missing manifests/release_manifest.json: {rm_path}")
    else:
        try:
            rm = json.loads(rm_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"Failed to parse manifests/release_manifest.json: {exc}")
            rm = None

        if isinstance(rm, dict):
            if rm.get("schema_version") != RELEASE_MANIFEST_SCHEMA_VERSION:
                errors.append(
                    f"manifests/release_manifest.json: invalid schema_version={rm.get('schema_version')!r}"
                )
            rm_target_root = str(rm.get("target_root") or "").rstrip("/")
            if rm_target_root != expected_clean:
                errors.append(
                    f"manifests/release_manifest.json: target_root={rm_target_root!r} != expected {expected_clean!r}"
                )
            raw_entries = rm.get("entries")
            if not isinstance(raw_entries, list) or not raw_entries:
                errors.append("manifests/release_manifest.json: 'entries' must be a non-empty list")
            else:
                entries_valid = True
                prev_rel_bytes: bytes | None = None
                seen_src_pairs: set[tuple[str, str]] = set()
                target_rels: list[str] = []
                total_eps = 0
                total_frames = 0
                robot_set: set[str] = set()

                for idx, e in enumerate(raw_entries):
                    if not isinstance(e, dict):
                        errors.append(f"manifests/release_manifest.json: entries[{idx}] is not an object")
                        entries_valid = False
                        continue
                    req_fields = (
                        "source_group",
                        "robot_config",
                        "storage_root",
                        "source_rel",
                        "target_rel",
                        "F",
                        "seal_sha256",
                        "total_episodes",
                        "total_frames",
                    )
                    missing_f = [f for f in req_fields if f not in e]
                    if missing_f:
                        errors.append(f"manifests/release_manifest.json: entries[{idx}] missing {missing_f}")
                        entries_valid = False
                        continue
                    try:
                        t_rel = validate_safe_rel_path(str(e["target_rel"]), "target_rel")
                        s_rel = validate_safe_rel_path(str(e["source_rel"]), "source_rel")
                    except ReleaseBuildError as exc:
                        errors.append(f"manifests/release_manifest.json: entries[{idx}]: {exc}")
                        entries_valid = False
                        continue

                    cur_bytes = t_rel.encode("utf-8")
                    if prev_rel_bytes is not None and cur_bytes <= prev_rel_bytes:
                        errors.append(
                            f"manifests/release_manifest.json: entries not strictly sorted by target_rel at index {idx} ({t_rel!r})"
                        )
                        entries_valid = False
                    prev_rel_bytes = cur_bytes
                    target_rels.append(t_rel)

                    src_pair = (str(e["storage_root"]), s_rel)
                    if src_pair in seen_src_pairs:
                        errors.append(f"manifests/release_manifest.json: duplicate source {src_pair}")
                        entries_valid = False
                    seen_src_pairs.add(src_pair)

                    for hkey in ("F", "seal_sha256"):
                        hv = e[hkey]
                        if not isinstance(hv, str) or not _HEX64_RE.match(hv):
                            errors.append(
                                f"manifests/release_manifest.json: entries[{idx}].{hkey} invalid 64-hex: {hv!r}"
                            )
                            entries_valid = False

                    ep_v, fr_v = e["total_episodes"], e["total_frames"]
                    if isinstance(ep_v, bool) or not isinstance(ep_v, int) or ep_v < 0:
                        errors.append(f"manifests/release_manifest.json: entries[{idx}].total_episodes invalid: {ep_v!r}")
                        entries_valid = False
                    else:
                        total_eps += ep_v
                    if isinstance(fr_v, bool) or not isinstance(fr_v, int) or fr_v < 0:
                        errors.append(f"manifests/release_manifest.json: entries[{idx}].total_frames invalid: {fr_v!r}")
                        entries_valid = False
                    else:
                        total_frames += fr_v
                    robot_set.add(str(e["robot_config"]))

                try:
                    check_target_rel_disjoint(target_rels)
                except ReleaseBuildError as exc:
                    errors.append(f"manifests/release_manifest.json: {exc}")
                    entries_valid = False

                if rm.get("subset_count") != len(raw_entries):
                    errors.append(
                        f"manifests/release_manifest.json: subset_count={rm.get('subset_count')} != {len(raw_entries)}"
                    )
                if rm.get("robot_config_count") != len(robot_set):
                    errors.append(
                        f"manifests/release_manifest.json: robot_config_count={rm.get('robot_config_count')} != {len(robot_set)}"
                    )
                if rm.get("total_episodes") != total_eps:
                    errors.append(
                        f"manifests/release_manifest.json: total_episodes={rm.get('total_episodes')} != {total_eps}"
                    )
                if rm.get("total_frames") != total_frames:
                    errors.append(
                        f"manifests/release_manifest.json: total_frames={rm.get('total_frames')} != {total_frames}"
                    )

                if entries_valid:
                    entries = raw_entries
                    expected_all_lines = [
                        f"{e['robot_config']} {expected_clean}/{e['target_rel']}" for e in entries
                    ]
                    expected_by_source = {}
                    for e in entries:
                        grp_file = f"{e['source_group']}.txt"
                        expected_by_source.setdefault(grp_file, []).append(
                            f"{e['robot_config']} {expected_clean}/{e['target_rel']}"
                        )
                        expected_robot_inputs.setdefault(str(e["robot_config"]), []).append(
                            [str(e["target_rel"]), str(e["F"])]
                        )
                    for rname in expected_robot_inputs:
                        expected_robot_inputs[rname].sort(key=lambda pair: pair[0].encode("utf-8"))
        elif rm is not None:
            errors.append("manifests/release_manifest.json must be a JSON object")

    # 2. Validate EVERY line of manifests/pretrain_all.txt
    pretrain_all_path = base / "manifests/pretrain_all.txt"
    actual_all_lines: list[str] = []
    if not pretrain_all_path.is_file():
        errors.append(f"Missing manifests/pretrain_all.txt: {pretrain_all_path}")
    else:
        for line_no, raw_ln in enumerate(pretrain_all_path.read_text(encoding="utf-8").splitlines(), 1):
            ln = raw_ln.strip()
            if not ln or ln.startswith("#"):
                continue
            parts = ln.split(" ")
            if len(parts) != 2:
                errors.append(f"manifests/pretrain_all.txt:{line_no}: malformed line (space in path?): {ln!r}")
                continue
            rname, ds_path = parts
            if not ds_path.startswith(expected_prefix):
                errors.append(
                    f"manifests/pretrain_all.txt:{line_no}: path does not start with {expected_prefix!r}: {ds_path!r}"
                )
            elif old_prefix and ds_path.startswith(old_prefix):
                errors.append(
                    f"manifests/pretrain_all.txt:{line_no}: stale old root prefix {old_prefix!r} in {ds_path!r}"
                )
            actual_all_lines.append(ln)
        if not actual_all_lines:
            errors.append("manifests/pretrain_all.txt is empty")
        elif expected_all_lines is not None and actual_all_lines != expected_all_lines:
            missing_l = [x for x in expected_all_lines if x not in set(actual_all_lines)]
            extra_l = [x for x in actual_all_lines if x not in set(expected_all_lines)]
            errors.append(
                f"manifests/pretrain_all.txt does not match release_manifest.json "
                f"(actual={len(actual_all_lines)}, expected={len(expected_all_lines)}, "
                f"missing={missing_l[:3]}, extra={extra_l[:3]})"
            )

    # 3. Validate ALL manifests/by_source/*.txt (disjoint + union == pretrain_all + no extra stale files)
    by_source_dir = base / "manifests/by_source"
    if not by_source_dir.is_dir():
        errors.append(f"Missing manifests/by_source directory: {by_source_dir}")
    else:
        actual_txt_files = sorted(p for p in by_source_dir.iterdir() if p.is_file() and p.suffix == ".txt")
        actual_names = {p.name for p in actual_txt_files}
        if expected_by_source is not None:
            expected_names = set(expected_by_source.keys())
            missing_files = sorted(expected_names - actual_names)
            extra_files = sorted(actual_names - expected_names)
            if missing_files:
                errors.append(f"manifests/by_source: missing expected group file(s): {missing_files}")
            if extra_files:
                errors.append(f"manifests/by_source: unexpected/stale extra group file(s): {extra_files}")

        seen_paths: dict[str, str] = {}
        union_lines: list[str] = []
        for gf in actual_txt_files:
            gf_lines: list[str] = []
            for line_no, raw_ln in enumerate(gf.read_text(encoding="utf-8").splitlines(), 1):
                ln = raw_ln.strip()
                if not ln or ln.startswith("#"):
                    continue
                parts = ln.split(" ")
                if len(parts) != 2:
                    errors.append(f"manifests/by_source/{gf.name}:{line_no}: malformed line: {ln!r}")
                    continue
                _rname, ds_path = parts
                if not ds_path.startswith(expected_prefix):
                    errors.append(
                        f"manifests/by_source/{gf.name}:{line_no}: path does not start with {expected_prefix!r}: {ds_path!r}"
                    )
                if ds_path in seen_paths:
                    errors.append(
                        f"manifests/by_source: non-disjoint path {ds_path!r} in both {seen_paths[ds_path]} and {gf.name}"
                    )
                else:
                    seen_paths[ds_path] = gf.name
                gf_lines.append(ln)
                union_lines.append(ln)
            if expected_by_source is not None and gf.name in expected_by_source:
                if gf_lines != expected_by_source[gf.name]:
                    errors.append(
                        f"manifests/by_source/{gf.name}: contents differ from release_manifest.json "
                        f"(actual={len(gf_lines)}, expected={len(expected_by_source[gf.name])})"
                    )

        if actual_all_lines and sorted(union_lines) != sorted(actual_all_lines):
            errors.append(
                f"manifests/by_source union ({len(union_lines)} lines) != manifests/pretrain_all.txt ({len(actual_all_lines)} lines)"
            )

    # 4. Validate scripts/upload_manifest.tsv
    upload_tsv_path = base / "scripts/upload_manifest.tsv"
    if not upload_tsv_path.is_file():
        errors.append(f"Missing scripts/upload_manifest.tsv: {upload_tsv_path}")
    else:
        tsv_lines = [ln for ln in upload_tsv_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        if not tsv_lines or tsv_lines[0] != UPLOAD_MANIFEST_HEADER:
            errors.append(
                f"scripts/upload_manifest.tsv: invalid header (expected {UPLOAD_MANIFEST_HEADER!r}, got {tsv_lines[0] if tsv_lines else None!r})"
            )
        else:
            parsed_upload: list[tuple[str, str, str]] = []
            for line_no, raw_ln in enumerate(tsv_lines[1:], 2):
                cols = raw_ln.split("\t")
                if len(cols) != 4 or any(not c.strip() for c in cols):
                    errors.append(f"scripts/upload_manifest.tsv:{line_no}: expected 4 non-empty tab columns: {raw_ln!r}")
                    continue
                src_abs, target_rel, grp, rcfg = cols
                if not src_abs.startswith("/"):
                    errors.append(f"scripts/upload_manifest.tsv:{line_no}: source_real_path must be absolute: {src_abs!r}")
                try:
                    validate_safe_rel_path(target_rel, "target_rel_path")
                except ReleaseBuildError as exc:
                    errors.append(f"scripts/upload_manifest.tsv:{line_no}: {exc}")
                parsed_upload.append((target_rel, grp, rcfg))

            if entries is not None:
                expected_upload = [(e["target_rel"], e["source_group"], e["robot_config"]) for e in entries]
                if parsed_upload != expected_upload:
                    errors.append(
                        f"scripts/upload_manifest.tsv does not match release_manifest.json "
                        f"(actual_rows={len(parsed_upload)}, expected_rows={len(expected_upload)})"
                    )

    # 5. Validate ALL managed robot_configs/*.yaml + norm_stats existence + provenance F alignment
    robot_configs_dir = base / "robot_configs"
    if entries is not None:
        managed_robots = sorted(expected_robot_inputs.keys())
    else:
        managed_robots = sorted(
            {ln.split(" ", 1)[0] for ln in actual_all_lines if " " in ln}
        )

    for rname in managed_robots:
        ryaml = robot_configs_dir / f"{rname}.yaml"
        if not ryaml.is_file():
            errors.append(f"Missing managed robot_config YAML: {ryaml}")
            continue
        try:
            rcfg_obj = yaml.safe_load(ryaml.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"Failed to parse {ryaml}: {exc}")
            continue
        if not isinstance(rcfg_obj, dict):
            errors.append(f"robot_configs/{rname}.yaml must be a YAML mapping")
            continue
        ns_raw = rcfg_obj.get("norm_stats")
        if not isinstance(ns_raw, str) or not ns_raw.strip():
            errors.append(f"robot_configs/{rname}.yaml: missing norm_stats path")
            continue
        ns_str = ns_raw.strip()
        if not ns_str.startswith(expected_prefix):
            errors.append(
                f"robot_configs/{rname}.yaml: norm_stats={ns_str!r} is not under target root {expected_prefix!r}"
            )
            continue
        rel_ns = ns_str[len(expected_prefix) :]
        try:
            validate_safe_rel_path(rel_ns, f"robot_configs/{rname}.yaml:norm_stats")
        except ReleaseBuildError as exc:
            errors.append(str(exc))
            continue
        local_ns = base / rel_ns
        if not local_ns.is_file():
            errors.append(f"robot_configs/{rname}.yaml: norm_stats file does not exist at {local_ns}")
            continue
        try:
            ns_payload = json.loads(local_ns.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"robot_configs/{rname}.yaml: failed to parse norm_stats JSON {local_ns}: {exc}")
            continue

        errors.extend(_validate_norm_stats_json_pure(ns_payload, f"{rel_ns}"))

        if rname in expected_robot_inputs:
            prov = ns_payload.get("provenance") if isinstance(ns_payload, dict) else None
            if not isinstance(prov, dict):
                errors.append(f"{rel_ns}: missing top-level 'provenance' required to verify release F alignment")
            else:
                actual_inputs = prov.get("inputs")
                exp_inputs = expected_robot_inputs[rname]
                if not isinstance(actual_inputs, list):
                    errors.append(f"{rel_ns}: provenance.inputs must be a list of [rel_path, F]")
                else:
                    actual_sorted = sorted(
                        ([str(p[0]), str(p[1])] for p in actual_inputs if isinstance(p, list) and len(p) == 2),
                        key=lambda pair: pair[0].encode("utf-8"),
                    )
                    if len(actual_sorted) != len(actual_inputs) or actual_sorted != exp_inputs:
                        errors.append(
                            f"{rel_ns}: provenance.inputs mismatch against release_manifest.json for {rname} "
                            f"(actual={actual_sorted[:3]} len={len(actual_inputs)}, "
                            f"expected={exp_inputs[:3]} len={len(exp_inputs)})"
                        )
                prov_cfg_sha = prov.get("robot_config_sha256")
                if prov_cfg_sha is not None:
                    cur_cfg_sha = _compute_robot_config_sha256_pure(ryaml)
                    if prov_cfg_sha != cur_cfg_sha:
                        errors.append(
                            f"{rel_ns}: provenance.robot_config_sha256={prov_cfg_sha} != current {cur_cfg_sha} for {rname}"
                        )

    # 6. Validate train_configs/pretrain.yaml two managed data nodes
    pretrain_yaml_path = base / "train_configs/pretrain.yaml"
    if not pretrain_yaml_path.is_file():
        errors.append(f"Missing train_configs/pretrain.yaml: {pretrain_yaml_path}")
    else:
        try:
            tcfg = yaml.safe_load(pretrain_yaml_path.read_text(encoding="utf-8"))
        except Exception as exc:
            errors.append(f"Failed to parse train_configs/pretrain.yaml: {exc}")
            tcfg = None
        if not isinstance(tcfg, dict) or not isinstance(tcfg.get("data"), dict):
            errors.append("train_configs/pretrain.yaml: missing top-level 'data' mapping")
        else:
            exp_tp = f"{expected_clean}/manifests/pretrain_all.txt"
            exp_rc = f"{expected_clean}/robot_configs"
            act_tp = tcfg["data"].get("train_path")
            act_rc = tcfg["data"].get("robot_config_root")
            if act_tp != exp_tp:
                errors.append(
                    f"train_configs/pretrain.yaml: data.train_path={act_tp!r} != expected {exp_tp!r}"
                )
            if act_rc != exp_rc:
                errors.append(
                    f"train_configs/pretrain.yaml: data.robot_config_root={act_rc!r} != expected {exp_rc!r}"
                )

    return errors


def rewrite_release_root(
    base_dir: Path,
    new_root: str,
    *,
    old_root: str | None = None,
) -> list[str]:
    """Rewrite all managed root prefixes under `base_dir` to `new_root` (no early-return on line 1)."""
    base = base_dir.resolve()
    new_root_clean = validate_abs_root(new_root, "new_root")
    known_old_roots: list[str] = []
    if old_root:
        known_old_roots.append(old_root.rstrip("/"))

    changed_files: list[str] = []

    # 1. Rewrite manifests/release_manifest.json and regenerate pretrain_all.txt + by_source/*.txt if present
    rm_path = base / "manifests/release_manifest.json"
    if rm_path.is_file():
        rm = json.loads(rm_path.read_text(encoding="utf-8"))
        rm_old_root = str(rm.get("target_root") or "").rstrip("/")
        if rm_old_root and rm_old_root not in known_old_roots:
            known_old_roots.append(rm_old_root)

        if rm_old_root != new_root_clean:
            rm["target_root"] = new_root_clean
            _atomic_write_text(rm_path, json.dumps(rm, indent=2, ensure_ascii=False) + "\n")
            changed_files.append("manifests/release_manifest.json")

        entries = rm.get("entries") or []
        pretrain_lines = [f"{e['robot_config']} {new_root_clean}/{e['target_rel']}" for e in entries]
        pretrain_text = "\n".join(pretrain_lines) + ("\n" if pretrain_lines else "")
        pretrain_all_path = base / "manifests/pretrain_all.txt"
        if not pretrain_all_path.is_file() or pretrain_all_path.read_text(encoding="utf-8") != pretrain_text:
            pretrain_all_path.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write_text(pretrain_all_path, pretrain_text)
            changed_files.append("manifests/pretrain_all.txt")

        by_source_map: dict[str, list[str]] = {}
        for e in entries:
            by_source_map.setdefault(str(e["source_group"]), []).append(
                f"{e['robot_config']} {new_root_clean}/{e['target_rel']}"
            )
        by_source_dir = base / "manifests/by_source"
        by_source_dir.mkdir(parents=True, exist_ok=True)
        for grp in sorted(by_source_map.keys(), key=lambda s: s.encode("utf-8")):
            gp = by_source_dir / f"{grp}.txt"
            g_text = "\n".join(by_source_map[grp]) + "\n"
            if not gp.is_file() or gp.read_text(encoding="utf-8") != g_text:
                _atomic_write_text(gp, g_text)
                changed_files.append(f"manifests/by_source/{grp}.txt")
    else:
        # Legacy fallback without release_manifest.json: rewrite EVERY line of every manifest .txt
        manifests_dir = base / "manifests"
        if manifests_dir.is_dir():
            for txt_path in sorted(manifests_dir.rglob("*.txt")):
                old_text = txt_path.read_text(encoding="utf-8")
                new_text, did_change = _rewrite_manifest_txt_lines(
                    old_text, new_root_clean, known_old_roots=known_old_roots
                )
                if did_change:
                    _atomic_write_text(txt_path, new_text)
                    changed_files.append(txt_path.relative_to(base).as_posix())

    # 2. Rewrite ONLY the `norm_stats:` line in robot_configs/*.yaml
    robot_configs_dir = base / "robot_configs"
    if robot_configs_dir.is_dir():
        for yaml_path in sorted(robot_configs_dir.glob("*.yaml")):
            old_text = yaml_path.read_text(encoding="utf-8")
            new_text, did_change = _patch_robot_config_norm_stats_text(
                old_text, new_root_clean, known_old_roots=known_old_roots
            )
            if did_change:
                _atomic_write_text(yaml_path, new_text)
                changed_files.append(yaml_path.relative_to(base).as_posix())

    # 3. Patch ONLY static header + data.train_path + data.robot_config_root in train_configs/pretrain.yaml
    pretrain_yaml_path = base / "train_configs/pretrain.yaml"
    if pretrain_yaml_path.is_file():
        old_text = pretrain_yaml_path.read_text(encoding="utf-8")
        new_text = patch_pretrain_yaml_text(old_text, new_root_clean)
        if new_text != old_text:
            _atomic_write_text(pretrain_yaml_path, new_text)
            changed_files.append("train_configs/pretrain.yaml")

    return changed_files


def build_parser() -> argparse.ArgumentParser:
    default_base = Path(__file__).resolve().parent.parent
    parser = argparse.ArgumentParser(
        description="Rewrite or exhaustively check (--check-only) root path prefixes in a pretrain release."
    )
    parser.add_argument(
        "new_root",
        nargs="?",
        default=None,
        help="Target absolute root path (default: --base-dir)",
    )
    parser.add_argument(
        "--base-dir",
        type=Path,
        default=default_base,
        help="Pretrain datasets directory containing robot_configs/manifests/scripts/train_configs",
    )
    parser.add_argument(
        "--old-root",
        default=None,
        help="Optional explicit old root prefix (checked for stale residue / legacy fallback)",
    )
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Strictly read-only full consistency check (zero writes; exits non-zero on any drift/residue)",
    )
    parser.add_argument("--json", action="store_true", help="Print JSON output")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    base_dir = args.base_dir.resolve()
    target_root = args.new_root or str(base_dir)

    try:
        if args.check_only:
            errors = check_release_root(base_dir, target_root, old_root=args.old_root)
            if args.json:
                print(
                    json.dumps(
                        {
                            "ok": len(errors) == 0,
                            "base_dir": str(base_dir),
                            "expected_root": target_root.rstrip("/"),
                            "error_count": len(errors),
                            "errors": errors,
                        },
                        indent=2,
                        ensure_ascii=False,
                    )
                )
            elif errors:
                print(
                    f"[CHECK-ONLY FAIL] {len(errors)} issue(s) found under {base_dir} (expected_root={target_root.rstrip('/')}):",
                    file=sys.stderr,
                )
                for err in errors:
                    print(f"  - {err}", file=sys.stderr)
            else:
                print(f"[CHECK-ONLY OK] All release manifests, robot_configs, norm_stats provenance, and pretrain.yaml match {target_root.rstrip('/')}.")
            return 0 if not errors else 1

        changed = rewrite_release_root(base_dir, target_root, old_root=args.old_root)
        if args.json:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "base_dir": str(base_dir),
                        "new_root": target_root.rstrip("/"),
                        "changed_count": len(changed),
                        "changed_files": changed,
                    },
                    indent=2,
                    ensure_ascii=False,
                )
            )
        else:
            for rel in changed:
                print(f"updated: {rel}")
            print(f"Done. Updated {len(changed)} file(s) (-> {target_root.rstrip('/')}).")
        return 0
    except (ReleaseBuildError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

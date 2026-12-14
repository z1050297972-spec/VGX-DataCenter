#!/usr/bin/env python3
"""Unified LeRobot dataset sealing, bounded-header reading & verification (Contract C4).

Writes and verifies `<dataset_root>/.dataset_seal.json` with a fixed 5-key schema:
  1. `schema_version`: 1
  2. `F`: 64-char lowercase hex SHA-256 over identity entries (`b"dataset-v1\\n"` + compact JSON lines)
  3. `total_episodes`: int (cross-checked against episode metadata & `meta/info.json`)
  4. `total_frames`: int (cross-checked against Parquet row counts when `pyarrow` is available & `meta/info.json`)
  5. `files`: array of compact 3-element lines `["rel/posix/path", size_bytes, "sha256:<hex>" | "size-only"]`
     strictly sorted in UTF-8 byte order of `rel_path`.

Pure Python standard library with optional `pyarrow` Parquet row-count cross-checks.
Standalone CLI:
  python3 dataset_seal.py seal <dir> [--dry-run] [--check] [--legacy-size-only-videos] [--json]
  python3 dataset_seal.py verify <dir> [--json]
  python3 dataset_seal.py read-header <dir_or_seal_path> [--json]
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Iterator, Mapping, Sequence, Set as AbstractSet
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import threading
from typing import Any, NamedTuple

try:
    import pyarrow.parquet as _pq  # type: ignore
except Exception:
    _pq = None

SEAL_FILENAME = ".dataset_seal.json"
SEAL_SCHEMA_VERSION = 1
SEAL_HASH_PREFIX = b"dataset-v1\n"
HEADER_READ_LIMIT = 4096

NON_IDENTITY_FILES = frozenset({
    ".download_receipt.json",
    ".lingbot_adapted.json",
})
VIDEO_EXTENSIONS = frozenset({".mp4", ".mkv", ".webm", ".avi", ".mov"})

_FORBIDDEN_EXACT_NAMES = frozenset({
    ".rsync-partial",
    ".rdp-dl-verified.json",
})
_FORBIDDEN_SUFFIXES = (".swp", ".part", ".aria2", ".incomplete")
_RSYNC_TEMP_RE = re.compile(r"^\.file-[^/]+\.[^/]+$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_FILES_HEADER_SPLIT_RE = re.compile(r',\s*"files"\s*:\s*\[')
_SCALAR_HEADER_KEYS = frozenset({"schema_version", "F", "total_episodes", "total_frames"})


class SealError(ValueError):
    """Raised when dataset sealing, parsing, or verification fails a hard invariant."""


class SealFileEntry(NamedTuple):
    path: str
    size: int
    digest: str


def is_forbidden_artifact_name(name: str) -> bool:
    """Return True if a path segment is known transfer/editor garbage."""
    if not name:
        return True
    if name in _FORBIDDEN_EXACT_NAMES:
        return True
    if name.endswith(_FORBIDDEN_SUFFIXES):
        return True
    if _RSYNC_TEMP_RE.match(name):
        return True
    return False


def is_video_rel_path(rel_path: str) -> bool:
    """Return True if relative POSIX path refers to a video file."""
    dot = rel_path.rfind(".")
    if dot < 0:
        return False
    return rel_path[dot:].lower() in VIDEO_EXTENSIONS


def validate_rel_posix_path(rel_path: str) -> str:
    """Validate a canonical relative POSIX path within a dataset root."""
    if not isinstance(rel_path, str) or not rel_path:
        raise SealError(f"Invalid empty or non-string relative path: {rel_path!r}")
    if rel_path.startswith("/") or "\\" in rel_path or "\x00" in rel_path or "//" in rel_path:
        raise SealError(f"Non-canonical or escaping relative path: {rel_path!r}")
    if rel_path == SEAL_FILENAME:
        raise SealError(f"{SEAL_FILENAME!r} must not be listed in files")
    parts = rel_path.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise SealError(f"Path traversal or empty segment in relative path: {rel_path!r}")
        if is_forbidden_artifact_name(part):
            raise SealError(f"Forbidden residual/transfer artifact path: {rel_path!r}")
    return rel_path


def normalize_known_sha256(val: str) -> str:
    """Validate and normalize a caller-supplied hex digest into `'sha256:<64-hex>'`."""
    if not isinstance(val, str):
        raise SealError(f"Invalid sha256 digest type: {type(val).__name__}")
    raw = val[7:] if val.startswith("sha256:") else val
    if not _HEX64_RE.match(raw):
        raise SealError(f"Invalid sha256 digest value: {val!r}")
    return f"sha256:{raw}"


def validate_digest(digest: str, *, rel_path: str | None = None) -> str:
    """Validate entry digest token and enforce C4 digest policy."""
    if not isinstance(digest, str):
        raise SealError(f"Invalid digest type for {rel_path or '<entry>'}: {digest!r}")
    if digest == "size-only":
        if rel_path is not None and not is_video_rel_path(rel_path):
            raise SealError(f"'size-only' digest is only allowed for video files, got: {rel_path!r}")
        return digest
    if _SHA256_DIGEST_RE.match(digest):
        return digest
    raise SealError(f"Invalid digest token for {rel_path or '<entry>'}: {digest!r}")


def format_entry_compact_json(entry: SealFileEntry | Sequence[Any]) -> str:
    """Serialize one `[rel_path, size_bytes, digest]` triplet as compact UTF-8 JSON."""
    return json.dumps(
        [str(entry[0]), int(entry[1]), str(entry[2])],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def compute_file_sha256(path: Path) -> str:
    """Compute lowercase hex SHA-256 of a regular file."""
    with open(path, "rb") as fp:
        return hashlib.file_digest(fp, "sha256").hexdigest()


def _resolve_seal_path(path: Path) -> Path:
    return (path / SEAL_FILENAME) if path.is_dir() else path


def seal_file_sha256(seal_path: Path) -> str:
    """Return 64-char lowercase hex SHA-256 of `.dataset_seal.json` itself."""
    sp = _resolve_seal_path(Path(seal_path))
    if not sp.is_file() or sp.is_symlink():
        raise SealError(f"Seal file missing or is a symlink: {sp}")
    return compute_file_sha256(sp)


def _validate_header_dict(obj: Any) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise SealError("Seal header must be a JSON object")
    if set(obj.keys()) != _SCALAR_HEADER_KEYS:
        raise SealError(
            f"Seal header keys must be exactly {sorted(_SCALAR_HEADER_KEYS)}, got {sorted(obj.keys())}"
        )
    sv = obj["schema_version"]
    if isinstance(sv, bool) or not isinstance(sv, int) or sv != SEAL_SCHEMA_VERSION:
        raise SealError(f"Unsupported seal schema_version: {sv!r} (expected {SEAL_SCHEMA_VERSION})")
    f_val = obj["F"]
    if not isinstance(f_val, str) or not _HEX64_RE.match(f_val):
        raise SealError(f"Invalid seal fingerprint F: {f_val!r}")
    for key in ("total_episodes", "total_frames"):
        val = obj[key]
        if isinstance(val, bool) or not isinstance(val, int) or val < 0:
            raise SealError(f"Invalid {key} in seal header: {val!r}")
    return {
        "schema_version": sv,
        "F": f_val,
        "total_episodes": obj["total_episodes"],
        "total_frames": obj["total_frames"],
    }


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise SealError(f"Duplicate JSON key in seal header: {k!r}")
        out[k] = v
    return out


def read_seal_header(seal_path: Path, *, max_bytes: int = HEADER_READ_LIMIT) -> dict[str, Any]:
    """Read ONLY the bounded prefix of `.dataset_seal.json` to parse the 4 scalar header fields.

    Reads at most `max_bytes` bytes (default 4096), independent of the number of lines in `files`.
    """
    sp = _resolve_seal_path(Path(seal_path))
    if sp.is_symlink():
        raise SealError(f"Seal file must not be a symlink: {sp}")
    if not sp.is_file():
        raise SealError(f"Seal file not found: {sp}")
    if max_bytes < 128:
        raise SealError(f"max_bytes too small for bounded seal header: {max_bytes}")

    with open(sp, "rb") as fp:
        raw = fp.read(max_bytes)

    try:
        text = raw.decode("utf-8", errors="strict")
    except UnicodeDecodeError as exc:
        # Handle multi-byte UTF-8 sequence split right at max_bytes (after the ASCII header)
        text = raw.decode("utf-8", errors="ignore")
        if '"files"' not in text:
            raise SealError(f"Invalid UTF-8 in seal header {sp}: {exc}") from exc

    m = _FILES_HEADER_SPLIT_RE.search(text)
    if m is None:
        raise SealError(
            f"Seal header in {sp} exceeds {max_bytes}-byte bound or does not place scalar fields before 'files'"
        )
    prefix = text[: m.start()].rstrip()
    try:
        parsed = json.loads(prefix + "\n}", object_pairs_hook=_reject_duplicate_keys)
    except json.JSONDecodeError as exc:
        raise SealError(f"Malformed seal header JSON in {sp}: {exc}") from exc
    return _validate_header_dict(parsed)


def _validate_entry_raw(raw_item: Any, prev_path_bytes: bytes | None) -> tuple[SealFileEntry, bytes]:
    if not isinstance(raw_item, list) or len(raw_item) != 3:
        raise SealError(f"Seal file entry must be a 3-element array, got: {raw_item!r}")
    rel_path, size_val, digest_val = raw_item
    rel_path = validate_rel_posix_path(rel_path)
    if isinstance(size_val, bool) or not isinstance(size_val, int) or size_val < 0:
        raise SealError(f"Invalid file size for {rel_path!r}: {size_val!r}")
    digest_val = validate_digest(digest_val, rel_path=rel_path)

    cur_bytes = rel_path.encode("utf-8")
    if prev_path_bytes is not None:
        if cur_bytes == prev_path_bytes:
            raise SealError(f"Duplicate path in seal files: {rel_path!r}")
        if cur_bytes < prev_path_bytes:
            raise SealError(
                f"Seal files are not strictly sorted by UTF-8 byte order: "
                f"{prev_path_bytes.decode('utf-8')!r} before {rel_path!r}"
            )
    return SealFileEntry(rel_path, size_val, digest_val), cur_bytes


def iter_seal_files(seal_path: Path) -> Iterator[SealFileEntry]:
    """Stream file entries sequentially from `.dataset_seal.json` without loading all lines into memory."""
    sp = _resolve_seal_path(Path(seal_path))
    read_seal_header(sp)  # Validate bounded scalar header first

    with open(sp, "r", encoding="utf-8") as fp:
        # Locate `"files": [` line(s) within the bounded header region
        header_buf = ""
        rest_after_open = ""
        found_files = False
        for line in fp:
            header_buf += line
            m = _FILES_HEADER_SPLIT_RE.search(header_buf)
            if m is not None:
                found_files = True
                rest_after_open = header_buf[m.end() :]
                break
            if len(header_buf.encode("utf-8")) > HEADER_READ_LIMIT:
                raise SealError(f"Seal header exceeded {HEADER_READ_LIMIT} bytes before 'files' in {sp}")
        if not found_files:
            raise SealError(f"Missing 'files' array in seal file: {sp}")

        prev_path_bytes: bytes | None = None
        closed_array = False

        # Handle inline `"files": []` or compact single-line array if present on the same line
        rem = rest_after_open.strip()
        if rem:
            if rem.startswith("]"):
                closed_array = True
                tail = rem[1:].strip()
            else:
                # Compact inline JSON fallback: parse remaining text
                full_rem = rem + fp.read()
                dec = json.JSONDecoder()
                pos = 0
                n = len(full_rem)
                while True:
                    while pos < n and full_rem[pos] in " \t\r\n":
                        pos += 1
                    if pos < n and full_rem[pos] == "]":
                        closed_array = True
                        tail = full_rem[pos + 1 :].strip()
                        break
                    try:
                        item, pos = dec.raw_decode(full_rem, pos)
                    except json.JSONDecodeError as exc:
                        raise SealError(f"Malformed inline files entry in {sp}: {exc}") from exc
                    entry, prev_path_bytes = _validate_entry_raw(item, prev_path_bytes)
                    yield entry
                    while pos < n and full_rem[pos] in " \t\r\n":
                        pos += 1
                    if pos < n and full_rem[pos] == ",":
                        pos += 1
                        continue
                    if pos < n and full_rem[pos] == "]":
                        closed_array = True
                        tail = full_rem[pos + 1 :].strip()
                        break
                    raise SealError(f"Unexpected token while parsing files array in {sp}")
        else:
            tail = ""
            expect_comma_terminated: bool | None = None
            for raw_line in fp:
                s = raw_line.strip()
                if not s:
                    continue
                if s.startswith("]"):
                    closed_array = True
                    tail = s[1:].strip()
                    break
                if expect_comma_terminated is False:
                    raise SealError(f"Missing comma between seal file entries in {sp}")
                has_comma = s.endswith(",")
                item_str = s[:-1].rstrip() if has_comma else s
                expect_comma_terminated = has_comma
                try:
                    item = json.loads(item_str)
                except json.JSONDecodeError as exc:
                    raise SealError(f"Malformed seal file line in {sp}: {exc}") from exc
                entry, prev_path_bytes = _validate_entry_raw(item, prev_path_bytes)
                yield entry

            if expect_comma_terminated is True:
                raise SealError(f"Trailing comma before closing ']' in {sp}")

        if not closed_array:
            raise SealError(f"Unterminated 'files' array in {sp}")

        trailing = (tail + "\n" + fp.read()).strip()
        if trailing != "}":
            raise SealError(
                f"Unexpected trailing content or extra top-level keys after 'files' in {sp}: {trailing[:120]!r}"
            )


def compute_fingerprint_F(entries: Iterable[SealFileEntry | Sequence[Any]]) -> str:
    """Compute deterministic 64-hex dataset identity fingerprint `F` per Contract C4.

    `F = SHA256(b"dataset-v1\\n" + "".join(compact_json_line + "\\n" for entry in identity_entries).encode("utf-8"))`
    Entries in `NON_IDENTITY_FILES` (`.download_receipt.json`, `.lingbot_adapted.json`) are excluded.
    """
    h = hashlib.sha256()
    h.update(SEAL_HASH_PREFIX)
    prev_bytes: bytes | None = None
    for raw in entries:
        rel_path = validate_rel_posix_path(str(raw[0]))
        size_val = raw[1]
        if isinstance(size_val, bool) or not isinstance(size_val, int) or size_val < 0:
            raise SealError(f"Invalid size in entry for {rel_path!r}: {size_val!r}")
        digest_val = validate_digest(str(raw[2]), rel_path=rel_path)

        cur_bytes = rel_path.encode("utf-8")
        if prev_bytes is not None:
            if cur_bytes == prev_bytes:
                raise SealError(f"Duplicate path while computing F: {rel_path!r}")
            if cur_bytes < prev_bytes:
                raise SealError(
                    f"Entries not in strict UTF-8 byte order while computing F: "
                    f"{prev_bytes.decode('utf-8')!r} before {rel_path!r}"
                )
        prev_bytes = cur_bytes

        if rel_path in NON_IDENTITY_FILES:
            continue
        line = format_entry_compact_json((rel_path, size_val, digest_val)) + "\n"
        h.update(line.encode("utf-8"))
    return h.hexdigest()


def format_seal_json(
    *,
    F: str,
    total_episodes: int,
    total_frames: int,
    entries: Sequence[SealFileEntry | Sequence[Any]],
    schema_version: int = SEAL_SCHEMA_VERSION,
) -> str:
    """Serialize `.dataset_seal.json` with 4 scalar fields at the bounded top and 1 compact line per file."""
    _validate_header_dict({
        "schema_version": schema_version,
        "F": F,
        "total_episodes": total_episodes,
        "total_frames": total_frames,
    })
    head = (
        "{\n"
        f'  "schema_version": {schema_version},\n'
        f'  "F": {json.dumps(F)},\n'
        f'  "total_episodes": {total_episodes},\n'
        f'  "total_frames": {total_frames},\n'
    )
    if not entries:
        return head + '  "files": []\n}\n'
    lines = [f"    {format_entry_compact_json(e)}" for e in entries]
    return head + '  "files": [\n' + ",\n".join(lines) + "\n  ]\n}\n"


def _scan_dataset_tree(dataset_dir: Path) -> list[tuple[str, Path, int]]:
    """Scan `dataset_dir` without following symlinks; reject symlinks, escapes, garbage & special files."""
    root = dataset_dir.resolve()
    if not root.is_dir():
        raise SealError(f"Dataset directory does not exist: {dataset_dir}")

    found: dict[str, tuple[Path, int]] = {}
    stack: list[tuple[Path, str]] = [(root, "")]
    while stack:
        cur_dir, rel_prefix = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                dir_entries = list(it)
        except OSError as exc:
            raise SealError(f"Failed to scan directory {cur_dir}: {exc}") from exc

        for de in dir_entries:
            name = de.name
            rel_posix = f"{rel_prefix}/{name}" if rel_prefix else name

            if de.is_symlink():
                raise SealError(f"Symlink not allowed inside dataset: {rel_posix}")

            if rel_posix == SEAL_FILENAME:
                if not de.is_file(follow_symlinks=False):
                    raise SealError(f"{SEAL_FILENAME} must be a regular file, not directory/special")
                continue

            if is_forbidden_artifact_name(name):
                raise SealError(f"Forbidden residual/transfer artifact found: {rel_posix}")

            p = Path(de.path)
            if de.is_dir(follow_symlinks=False):
                # Guard against directory bind/mount escape
                try:
                    p.resolve().relative_to(root)
                except ValueError as exc:
                    raise SealError(f"Path escapes dataset root: {rel_posix}") from exc
                stack.append((p, rel_posix))
            elif de.is_file(follow_symlinks=False):
                validate_rel_posix_path(rel_posix)
                try:
                    p.resolve().relative_to(root)
                except ValueError as exc:
                    raise SealError(f"Path escapes dataset root: {rel_posix}") from exc
                if rel_posix in found:
                    raise SealError(f"Duplicate relative path discovered: {rel_posix}")
                st = de.stat(follow_symlinks=False)
                found[rel_posix] = (p, int(st.st_size))
            else:
                raise SealError(f"Unsupported non-regular file in dataset: {rel_posix}")

    sorted_keys = sorted(found.keys(), key=lambda s: s.encode("utf-8"))
    return [(k, found[k][0], found[k][1]) for k in sorted_keys]


def _resolve_and_verify_counts(
    root: Path,
    scanned: Sequence[tuple[str, Path, int]],
    *,
    strict_counts: bool,
    allow_root_meta: bool,
) -> tuple[int, int]:
    """Extract & cross-check `(total_episodes, total_frames)` from `info.json` + episode/data files."""
    by_rel = {rel: path for rel, path, _ in scanned}

    info_rel = "meta/info.json"
    meta_prefix = "meta/"
    if info_rel not in by_rel:
        if allow_root_meta and "info.json" in by_rel:
            info_rel = "info.json"
            meta_prefix = ""
        else:
            raise SealError(f"Missing meta/info.json in {root}")

    try:
        info = json.loads(by_rel[info_rel].read_text(encoding="utf-8"))
    except Exception as exc:
        raise SealError(f"Failed to parse {info_rel} in {root}: {exc}") from exc
    if not isinstance(info, dict):
        raise SealError(f"{info_rel} must be a JSON object")

    raw_info_eps = info.get("total_episodes")
    raw_info_frames = info.get("total_frames")
    if isinstance(raw_info_eps, bool) or not isinstance(raw_info_eps, int) or raw_info_eps < 0:
        raise SealError(f"Invalid total_episodes in {info_rel}: {raw_info_eps!r}")
    if isinstance(raw_info_frames, bool) or not isinstance(raw_info_frames, int) or raw_info_frames < 0:
        raise SealError(f"Invalid total_frames in {info_rel}: {raw_info_frames!r}")

    # Episode count from actual episode metadata records
    ep_parquets = [
        by_rel[rel]
        for rel, _, _ in scanned
        if rel.startswith(f"{meta_prefix}episodes/") and rel.endswith(".parquet")
    ]
    ep_jsonl_rel = f"{meta_prefix}episodes.jsonl"

    actual_episodes: int | None = None
    if ep_parquets:
        if _pq is not None:
            try:
                actual_episodes = sum(int(_pq.ParquetFile(p).metadata.num_rows) for p in ep_parquets)
            except Exception as exc:
                raise SealError(f"Failed reading episode metadata parquet in {root}: {exc}") from exc
    elif ep_jsonl_rel in by_rel:
        try:
            actual_episodes = sum(
                1 for ln in by_rel[ep_jsonl_rel].read_text(encoding="utf-8").splitlines() if ln.strip()
            )
        except Exception as exc:
            raise SealError(f"Failed reading {ep_jsonl_rel} in {root}: {exc}") from exc
    elif strict_counts and raw_info_eps > 0:
        raise SealError(f"Missing episode metadata ({meta_prefix}episodes/*.parquet or {ep_jsonl_rel}) in {root}")

    # Frame count from actual data Parquet row counts (when pyarrow is available)
    data_parquets = [
        by_rel[rel]
        for rel, _, _ in scanned
        if rel.startswith("data/") and rel.endswith(".parquet")
    ]
    actual_frames: int | None = None
    if data_parquets:
        if _pq is not None:
            try:
                actual_frames = sum(int(_pq.ParquetFile(p).metadata.num_rows) for p in data_parquets)
            except Exception as exc:
                raise SealError(f"Failed reading data parquet metadata in {root}: {exc}") from exc
    elif strict_counts and raw_info_frames > 0:
        raise SealError(f"Missing data/*.parquet files in {root} (info.json declares {raw_info_frames} frames)")

    if strict_counts:
        if actual_episodes is not None and actual_episodes != raw_info_eps:
            raise SealError(
                f"Episode count mismatch in {root}: actual records={actual_episodes} vs {info_rel}={raw_info_eps}"
            )
        if actual_frames is not None and actual_frames != raw_info_frames:
            raise SealError(
                f"Frame count mismatch in {root}: actual parquet rows={actual_frames} vs {info_rel}={raw_info_frames}"
            )

    total_episodes = actual_episodes if actual_episodes is not None else raw_info_eps
    total_frames = actual_frames if actual_frames is not None else raw_info_frames
    return total_episodes, total_frames


def compute_dataset_seal(
    dataset_dir: Path,
    *,
    known_sha256: Mapping[str, str] | None = None,
    size_only_paths: AbstractSet[str] | None = None,
    legacy_size_only_videos: bool = False,
    strict_counts: bool = True,
    allow_root_meta: bool = False,
    workers: int = 1,
) -> dict[str, Any]:
    """Compute a complete 5-key seal object strictly read-only (never writes to disk)."""
    root = Path(dataset_dir).resolve()
    scanned = _scan_dataset_tree(root)
    total_episodes, total_frames = _resolve_and_verify_counts(
        root,
        scanned,
        strict_counts=strict_counts,
        allow_root_meta=allow_root_meta,
    )

    norm_known: dict[str, str] = {}
    if known_sha256:
        for k, v in known_sha256.items():
            norm_known[validate_rel_posix_path(k)] = normalize_known_sha256(v)

    size_only_set: set[str] = set()
    if size_only_paths:
        for k in size_only_paths:
            kp = validate_rel_posix_path(k)
            if is_video_rel_path(kp):
                size_only_set.add(kp)

    # Determine which files need hashing vs known/size-only
    digests: dict[str, str] = {}
    to_hash: list[tuple[str, Path]] = []
    for rel, path, _size in scanned:
        if rel in norm_known:
            digests[rel] = norm_known[rel]
        elif is_video_rel_path(rel) and (legacy_size_only_videos or rel in size_only_set):
            digests[rel] = "size-only"
        else:
            to_hash.append((rel, path))

    if to_hash:
        max_w = max(1, int(workers))
        if max_w > 1 and len(to_hash) > 1:
            with ThreadPoolExecutor(max_workers=min(max_w, len(to_hash))) as pool:
                for rel, hex_d in zip((r for r, _ in to_hash), pool.map(compute_file_sha256, (p for _, p in to_hash))):
                    digests[rel] = f"sha256:{hex_d}"
        else:
            for rel, path in to_hash:
                digests[rel] = f"sha256:{compute_file_sha256(path)}"

    entries = [SealFileEntry(rel, size, digests[rel]) for rel, _, size in scanned]
    fp_F = compute_fingerprint_F(entries)
    return {
        "schema_version": SEAL_SCHEMA_VERSION,
        "F": fp_F,
        "total_episodes": total_episodes,
        "total_frames": total_frames,
        "files": entries,
    }


def write_dataset_seal(
    dataset_dir: Path,
    *,
    seal_data: dict[str, Any] | None = None,
    known_sha256: Mapping[str, str] | None = None,
    size_only_paths: AbstractSet[str] | None = None,
    legacy_size_only_videos: bool = False,
    strict_counts: bool = True,
    workers: int = 1,
) -> dict[str, Any]:
    """Compute (unless provided) and atomically write `<dataset_dir>/.dataset_seal.json`."""
    root = Path(dataset_dir).resolve()
    data = (
        seal_data
        if seal_data is not None
        else compute_dataset_seal(
            root,
            known_sha256=known_sha256,
            size_only_paths=size_only_paths,
            legacy_size_only_videos=legacy_size_only_videos,
            strict_counts=strict_counts,
            workers=workers,
        )
    )
    rendered = format_seal_json(
        schema_version=int(data["schema_version"]),
        F=str(data["F"]),
        total_episodes=int(data["total_episodes"]),
        total_frames=int(data["total_frames"]),
        entries=data["files"],
    )
    seal_path = root / SEAL_FILENAME
    tmp_path = root / f"{SEAL_FILENAME}.{os.getpid()}.{threading.get_ident()}.part"
    try:
        with open(tmp_path, "w", encoding="utf-8") as fp:
            fp.write(rendered)
            fp.flush()
            with suppress(OSError):
                os.fsync(fp.fileno())
        os.replace(tmp_path, seal_path)
    except Exception:
        with suppress(OSError):
            tmp_path.unlink()
        raise
    return data


def update_seal_non_identity_entry(
    seal_data: dict[str, Any],
    dataset_dir: Path,
    rel_path: str,
) -> dict[str, Any]:
    """Update or insert a `NON_IDENTITY_FILES` entry in an existing seal_data dict without re-hashing the tree."""
    rel = validate_rel_posix_path(rel_path)
    if rel not in NON_IDENTITY_FILES:
        raise SealError(f"{rel!r} is not a non-identity file; recompute full seal instead")
    p = Path(dataset_dir).resolve() / rel
    if not p.is_file() or p.is_symlink():
        raise SealError(f"Missing or symlinked file for seal update: {p}")
    new_entry = SealFileEntry(rel, int(p.stat().st_size), f"sha256:{compute_file_sha256(p)}")
    existing = [SealFileEntry(e[0], int(e[1]), str(e[2])) for e in seal_data["files"] if e[0] != rel]
    existing.append(new_entry)
    existing.sort(key=lambda e: e.path.encode("utf-8"))
    return {
        "schema_version": int(seal_data["schema_version"]),
        "F": str(seal_data["F"]),
        "total_episodes": int(seal_data["total_episodes"]),
        "total_frames": int(seal_data["total_frames"]),
        "files": existing,
    }


def verify_dataset_seal(
    dataset_dir: Path,
    *,
    seal_path: Path | None = None,
    strict_counts: bool = True,
    workers: int = 1,
) -> dict[str, Any]:
    """Strictly read-only verification of `<dataset_dir>/.dataset_seal.json` against disk & metadata."""
    root = Path(dataset_dir).resolve()
    sp = Path(seal_path) if seal_path is not None else (root / SEAL_FILENAME)
    header = read_seal_header(sp)

    expected_entries: list[SealFileEntry] = list(iter_seal_files(sp))
    scanned = _scan_dataset_tree(root)

    disk_map: dict[str, tuple[Path, int]] = {rel: (p, sz) for rel, p, sz in scanned}
    expected_map: dict[str, SealFileEntry] = {e.path: e for e in expected_entries}

    missing = [e.path for e in expected_entries if e.path not in disk_map]
    extra = [rel for rel in disk_map if rel not in expected_map]
    if missing or extra:
        parts = []
        if missing:
            parts.append(f"missing={len(missing)} (e.g. {missing[:5]})")
        if extra:
            parts.append(f"unlisted={len(extra)} (e.g. {extra[:5]})")
        raise SealError(f"Dataset file list mismatch against {sp.name}: {'; '.join(parts)}")

    to_verify_hash: list[tuple[str, Path, str]] = []
    for e in expected_entries:
        p, actual_size = disk_map[e.path]
        if actual_size != e.size:
            raise SealError(f"File size mismatch for {e.path!r}: expected={e.size} actual={actual_size}")
        if e.digest == "size-only":
            if not is_video_rel_path(e.path):
                raise SealError(f"'size-only' entry forbidden for non-video file: {e.path!r}")
        else:
            to_verify_hash.append((e.path, p, e.digest[7:]))

    if to_verify_hash:
        max_w = max(1, int(workers))
        if max_w > 1 and len(to_verify_hash) > 1:
            with ThreadPoolExecutor(max_workers=min(max_w, len(to_verify_hash))) as pool:
                actual_digests = list(pool.map(compute_file_sha256, (p for _, p, _ in to_verify_hash)))
        else:
            actual_digests = [compute_file_sha256(p) for _, p, _ in to_verify_hash]
        for (rel, _, expected_hex), actual_hex in zip(to_verify_hash, actual_digests):
            if actual_hex != expected_hex:
                raise SealError(
                    f"SHA-256 mismatch for {rel!r}: expected=sha256:{expected_hex} actual=sha256:{actual_hex}"
                )

    recomputed_F = compute_fingerprint_F(expected_entries)
    if recomputed_F != header["F"]:
        raise SealError(f"Seal fingerprint F mismatch: header={header['F']} recomputed={recomputed_F}")

    actual_episodes, actual_frames = _resolve_and_verify_counts(
        root,
        scanned,
        strict_counts=strict_counts,
        allow_root_meta=False,
    )
    if actual_episodes != header["total_episodes"]:
        raise SealError(
            f"Seal total_episodes mismatch: header={header['total_episodes']} actual={actual_episodes}"
        )
    if actual_frames != header["total_frames"]:
        raise SealError(
            f"Seal total_frames mismatch: header={header['total_frames']} actual={actual_frames}"
        )

    return {
        "ok": True,
        "schema_version": header["schema_version"],
        "F": header["F"],
        "total_episodes": header["total_episodes"],
        "total_frames": header["total_frames"],
        "file_count": len(expected_entries),
        "seal_sha256": seal_file_sha256(sp),
    }


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="dataset_seal.py",
        description="Seal, verify, or inspect bounded header of a LeRobot dataset (.dataset_seal.json)",
    )
    sub = ap.add_subparsers(dest="command", required=True)

    p_seal = sub.add_parser("seal", help="Compute and write .dataset_seal.json (or --dry-run / --check read-only)")
    p_seal.add_argument("dataset_dir", type=Path, help="LeRobot dataset root directory")
    mode_grp = p_seal.add_mutually_exclusive_group()
    mode_grp.add_argument("--dry-run", action="store_true", help="Compute seal read-only without writing to disk")
    mode_grp.add_argument("--check", action="store_true", help="Read-only check against existing .dataset_seal.json")
    p_seal.add_argument(
        "--legacy-size-only-videos",
        action="store_true",
        help="Record video files without historical digests as 'size-only' instead of hashing video bytes",
    )
    p_seal.add_argument("--workers", type=int, default=1, help="Parallel SHA-256 worker threads (default 1)")
    p_seal.add_argument("--json", action="store_true", help="Print JSON output")

    p_ver = sub.add_parser("verify", help="Strictly read-only verification of .dataset_seal.json")
    p_ver.add_argument("dataset_dir", type=Path, help="LeRobot dataset root directory")
    p_ver.add_argument("--workers", type=int, default=1, help="Parallel SHA-256 worker threads (default 1)")
    p_ver.add_argument("--json", action="store_true", help="Print JSON output")

    p_hdr = sub.add_parser("read-header", help="Read bounded scalar header from .dataset_seal.json")
    p_hdr.add_argument("target", type=Path, help="Dataset root directory or path to .dataset_seal.json")
    p_hdr.add_argument("--json", action="store_true", help="Print JSON output (default)")

    return ap


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.command == "read-header":
            hdr = read_seal_header(args.target)
            print(json.dumps(hdr, ensure_ascii=False, indent=2))
            return 0

        if args.command == "verify":
            res = verify_dataset_seal(args.dataset_dir, workers=args.workers)
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(
                    f"[SEAL OK] {args.dataset_dir}: F={res['F']} "
                    f"episodes={res['total_episodes']} frames={res['total_frames']} "
                    f"files={res['file_count']} seal_sha256={res['seal_sha256']}"
                )
            return 0

        if args.command == "seal":
            if args.check:
                res = verify_dataset_seal(args.dataset_dir, workers=args.workers)
                if args.json:
                    print(json.dumps(res, ensure_ascii=False, indent=2))
                else:
                    print(
                        f"[SEAL CHECK OK] {args.dataset_dir}: F={res['F']} "
                        f"episodes={res['total_episodes']} frames={res['total_frames']} files={res['file_count']}"
                    )
                return 0

            data = compute_dataset_seal(
                args.dataset_dir,
                legacy_size_only_videos=bool(args.legacy_size_only_videos),
                workers=args.workers,
            )
            if not args.dry_run:
                write_dataset_seal(args.dataset_dir, seal_data=data)
            summary = {
                "schema_version": data["schema_version"],
                "F": data["F"],
                "total_episodes": data["total_episodes"],
                "total_frames": data["total_frames"],
                "file_count": len(data["files"]),
                "written": not bool(args.dry_run),
            }
            if not args.dry_run:
                summary["seal_sha256"] = seal_file_sha256(args.dataset_dir)
            if args.json:
                print(json.dumps(summary, ensure_ascii=False, indent=2))
            else:
                tag = "SEAL DRY-RUN" if args.dry_run else "SEALED"
                print(
                    f"[{tag}] {args.dataset_dir}: F={summary['F']} "
                    f"episodes={summary['total_episodes']} frames={summary['total_frames']} "
                    f"files={summary['file_count']}"
                )
            return 0
    except SealError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    raise SystemExit(main())

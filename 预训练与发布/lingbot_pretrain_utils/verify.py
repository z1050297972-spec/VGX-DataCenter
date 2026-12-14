#!/usr/bin/env python3
"""Cluster-side single-SSH real-read dataset verifier (Contract C7-WP4).

Designed to be deployed directly on the training cluster and invoked by the
training account over SSH (NEVER via `python3 -` mixing code and data on stdin):

    ssh <train_user>@<host> python3 /path/to/verify.py < manifest_stream

Protocol (stdin or --input):
  Line 1: JSON header object:
    {
      "target_dir": "/cluster/root/datasets/foo",
      "allowed_root": "/cluster/root",
      "expected_F": "<64-hex>",               # optional
      "expected_seal_sha256": "<64-hex>",     # optional
      "strong_hashes": {                      # optional: rel_path -> "sha256:<hex>" or "<hex>"
        "data/chunk-000/file-000.parquet": "sha256:..."
      },
      "check_junk": true,                     # optional, default true
      "require_seal_file": true,              # optional, default true if expected_F/seal_sha256 set
      "max_errors_per_category": 200          # optional, default 200
    }
  Lines 2..N: Streaming expected regular files (non-empty lines), each either:
    - Compact JSON array: ["rel/posix/path", expected_size_bytes]
      (also accepts 3-element seal rows ["rel/posix/path", expected_size_bytes, digest])
    - Or TSV: rel/posix/path<TAB>expected_size_bytes

Checks executed as the invoking (training) account:
  1. Verifies `target_dir` is strictly within `allowed_root` without symlink escape.
  2. For every expected file, opens with `os.open(path, O_RDONLY | O_NOFOLLOW)`,
     checks `fstat` regular file & exact byte size, performs a real `os.read` of
     `min(16, size)` bytes (or full-file SHA-256 for entries in `strong_hashes`).
  3. Verifies `.dataset_seal.json` real-read, full SHA-256 (`expected_seal_sha256`),
     and bounded header `F` (`expected_F`) when required.
  4. Single-pass `os.scandir` walk of `target_dir` detecting unexpected extra files,
     symlinks, unreadable directories, special files, and residual junk
     (`.swp`, `.rsync-partial`, `.file-*.*`, `.part`, `.aria2`, `.incomplete`,
     `.rdp-dl-verified.json`).
  5. Emits structured JSON report to stdout and exits 0 iff all checks pass.

Pure Python 3.8+ standard library (zero third-party dependencies).
"""

from __future__ import annotations

import argparse
from contextlib import suppress
import errno
import hashlib
import json
import os
import re
import stat
import sys
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, TextIO, Tuple

VERIFY_VERSION = 1
SEAL_FILENAME = ".dataset_seal.json"
HEADER_READ_LIMIT = 4096
READ_CHUNK_BYTES = 1024 * 1024

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_RSYNC_TEMP_RE = re.compile(r"^\.file-[^/]+\.[^/]+$")
_FILES_HEADER_SPLIT_RE = re.compile(r',\s*"files"\s*:\s*\[')
_FORBIDDEN_EXACT_NAMES = frozenset({
    ".rsync-partial",
    ".rdp-dl-verified.json",
})
_FORBIDDEN_SUFFIXES = (".swp", ".part", ".aria2", ".incomplete")
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


class ProtocolError(ValueError):
    """Raised when the stdin header or file stream is malformed."""


def is_junk_name(name: str) -> bool:
    """Return True if a directory entry name matches known residual transfer/editor junk."""
    if not name:
        return True
    if name in _FORBIDDEN_EXACT_NAMES:
        return True
    if name.endswith(_FORBIDDEN_SUFFIXES):
        return True
    if _RSYNC_TEMP_RE.match(name):
        return True
    return False


def normalize_hex64(value: Any, *, field_name: str) -> str:
    """Normalize a 64-hex SHA-256 digest (accepting optional 'sha256:' prefix)."""
    if not isinstance(value, str):
        raise ProtocolError(f"{field_name} must be a string, got {type(value).__name__}")
    raw = value[7:] if value.startswith("sha256:") else value
    raw_low = raw.lower()
    if not _HEX64_RE.match(raw_low):
        raise ProtocolError(f"Invalid 64-hex digest for {field_name}: {value!r}")
    return raw_low


def validate_rel_posix_path(rel_path: Any) -> str:
    """Validate a canonical relative POSIX file path inside target_dir."""
    if not isinstance(rel_path, str) or not rel_path:
        raise ProtocolError(f"Empty or non-string relative path: {rel_path!r}")
    if rel_path.startswith("/") or "\\" in rel_path or "\x00" in rel_path or "//" in rel_path:
        raise ProtocolError(f"Non-canonical or escaping relative path: {rel_path!r}")
    parts = rel_path.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise ProtocolError(f"Invalid path segment in relative path: {rel_path!r}")
    return rel_path


def _parse_file_line(line: str, line_no: int) -> Tuple[str, int]:
    """Parse one streaming manifest line (compact JSON array or TSV)."""
    s = line.strip()
    if s.startswith("["):
        try:
            item = json.loads(s)
        except json.JSONDecodeError as exc:
            raise ProtocolError(f"Line {line_no}: malformed JSON file entry: {exc}") from exc
        if not isinstance(item, list) or len(item) not in (2, 3):
            raise ProtocolError(
                f"Line {line_no}: JSON file entry must be [rel_path, size] (or 3-tuple), got {item!r}"
            )
        rel_path = validate_rel_posix_path(item[0])
        size_val = item[1]
        if isinstance(size_val, bool) or not isinstance(size_val, int) or size_val < 0:
            raise ProtocolError(f"Line {line_no}: invalid size for {rel_path!r}: {size_val!r}")
        return rel_path, size_val

    parts = s.split("\t")
    if len(parts) < 2:
        raise ProtocolError(f"Line {line_no}: expected JSON array or 'rel_path<TAB>size', got {s[:120]!r}")
    rel_path = validate_rel_posix_path(parts[0])
    try:
        size_val = int(parts[1])
    except ValueError as exc:
        raise ProtocolError(f"Line {line_no}: non-integer size for {rel_path!r}: {parts[1]!r}") from exc
    if size_val < 0:
        raise ProtocolError(f"Line {line_no}: negative size for {rel_path!r}: {size_val}")
    return rel_path, size_val


def _parse_bounded_seal_header(raw_bytes: bytes) -> Dict[str, Any]:
    """Parse the bounded 4-scalar header prefix of `.dataset_seal.json`."""
    prefix_bytes = raw_bytes[:HEADER_READ_LIMIT]
    try:
        text = prefix_bytes.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        text = prefix_bytes.decode("utf-8", errors="ignore")
        if '"files"' not in text:
            raise ValueError("Invalid UTF-8 in seal header")
    m = _FILES_HEADER_SPLIT_RE.search(text)
    if m is None:
        raise ValueError("Seal header exceeds 4096-byte bound or missing 'files' array")
    prefix = text[: m.start()].rstrip()
    parsed = json.loads(prefix + "\n}")
    if not isinstance(parsed, dict):
        raise ValueError("Seal header is not a JSON object")
    if parsed.get("schema_version") != 1:
        raise ValueError(f"Unsupported seal schema_version: {parsed.get('schema_version')!r}")
    f_val = parsed.get("F")
    if not isinstance(f_val, str) or not _HEX64_RE.match(f_val):
        raise ValueError(f"Invalid seal fingerprint F: {f_val!r}")
    return parsed


def _stat_meta(path: str, runner_euid: int) -> Dict[str, Any]:
    """Collect best-effort uid/gid/mode metadata via lstat without following symlinks."""
    try:
        st = os.lstat(path)
        return {
            "uid": int(st.st_uid),
            "gid": int(st.st_gid),
            "mode": f"{stat.S_IMODE(st.st_mode):04o}",
            "owned_by_runner": int(st.st_uid) == runner_euid,
        }
    except OSError:
        return {
            "uid": None,
            "gid": None,
            "mode": None,
            "owned_by_runner": None,
        }


def _describe_unreadable(
    rel_path: str,
    full_path: str,
    target_dir: str,
    exc: OSError,
    runner_euid: int,
    *,
    is_dir: bool = False,
) -> Dict[str, Any]:
    """Build a detailed diagnostic entry for an unreadable file or directory."""
    meta = _stat_meta(full_path, runner_euid)
    entry: Dict[str, Any] = {
        "path": rel_path,
        "is_dir": is_dir,
        "errno": exc.errno,
        "error": exc.strerror or str(exc),
        "uid": meta["uid"],
        "gid": meta["gid"],
        "mode": meta["mode"],
        "owned_by_runner": meta["owned_by_runner"],
    }
    if meta["uid"] is None:
        # Parent directory traversal blocked lstat on the leaf; walk upward to pinpoint blocker.
        cur = os.path.dirname(full_path)
        norm_target = os.path.normpath(target_dir)
        while True:
            pmeta = _stat_meta(cur, runner_euid)
            if pmeta["uid"] is not None:
                try:
                    rel_parent = os.path.relpath(cur, norm_target).replace(os.sep, "/")
                except ValueError:
                    rel_parent = cur
                entry["blocked_dir"] = "." if rel_parent == "." else rel_parent
                entry["uid"] = pmeta["uid"]
                entry["gid"] = pmeta["gid"]
                entry["mode"] = pmeta["mode"]
                entry["owned_by_runner"] = pmeta["owned_by_runner"]
                break
            parent = os.path.dirname(cur)
            if parent == cur or cur == norm_target:
                break
            cur = parent
    return entry


def _validate_target_boundary(target_dir: str, allowed_root: str) -> Tuple[Optional[str], Optional[str]]:
    """Verify target_dir is absolute, inside allowed_root, and free of symlink escapes.

    Returns (normalized_target_dir, error_message).
    """
    if not isinstance(allowed_root, str) or not os.path.isabs(allowed_root):
        return None, f"allowed_root must be an absolute path: {allowed_root!r}"
    if not isinstance(target_dir, str) or not os.path.isabs(target_dir):
        return None, f"target_dir must be an absolute path: {target_dir!r}"

    if not os.path.isdir(allowed_root):
        return None, f"allowed_root does not exist or is not a directory: {allowed_root}"

    allowed_real = os.path.realpath(allowed_root)
    norm_allowed = os.path.normpath(allowed_root)
    norm_target = os.path.normpath(target_dir)

    # Reject direct symlink on target_dir itself.
    if os.path.islink(norm_target):
        return None, f"target_dir must not be a symlink: {norm_target}"

    # Verify lexical and realpath containment inside allowed_root.
    try:
        target_real = os.path.realpath(norm_target)
        common_real = os.path.commonpath([allowed_real, target_real])
    except ValueError as exc:
        return None, f"target_dir boundary check failed: {exc}"

    if common_real != allowed_real:
        return None, f"target_dir escapes allowed_root: target={target_real!r} allowed={allowed_real!r}"

    # Check lexical prefix containment (handles both raw allowed_root and resolved allowed_real).
    rel_from_allowed: Optional[str] = None
    for base in (norm_allowed, allowed_real):
        try:
            if os.path.commonpath([base, norm_target]) == base:
                rel_from_allowed = os.path.relpath(norm_target, base)
                walk_base = base
                break
        except ValueError:
            continue

    if rel_from_allowed is None:
        return None, f"target_dir is not lexically within allowed_root: {norm_target!r} vs {allowed_root!r}"

    # Walk every segment below allowed_root to ensure no intermediate symlink redirect exists.
    if rel_from_allowed != ".":
        cur = walk_base
        for seg in rel_from_allowed.split(os.sep):
            if seg in ("", "."):
                continue
            if seg == "..":
                return None, f"target_dir escapes allowed_root via '..': {norm_target!r}"
            cur = os.path.join(cur, seg)
            if os.path.islink(cur):
                return None, f"Symlink component forbidden inside allowed_root: {cur!r}"

    return target_real, None


def _read_all_and_sha256(fd: int) -> Tuple[str, bytes, int]:
    """Read entire file descriptor in 1 MiB chunks; return (hex_sha256, first_4096_bytes, total_bytes)."""
    h = hashlib.sha256()
    head_chunks: List[bytes] = []
    head_len = 0
    total = 0
    while True:
        chunk = os.read(fd, READ_CHUNK_BYTES)
        if not chunk:
            break
        h.update(chunk)
        total += len(chunk)
        if head_len < HEADER_READ_LIMIT:
            need = HEADER_READ_LIMIT - head_len
            head_chunks.append(chunk[:need])
            head_len += min(len(chunk), need)
    return h.hexdigest(), b"".join(head_chunks), total


class _BoundedList:
    """Tracks exact total count while capping stored sample entries to keep JSON bounded."""

    def __init__(self, cap: int) -> None:
        self.cap = max(1, int(cap))
        self.count = 0
        self.items: List[Any] = []

    def add(self, item: Any) -> None:
        self.count += 1
        if len(self.items) < self.cap:
            self.items.append(item)


def verify_target(
    *,
    target_dir: str,
    allowed_root: str,
    expected_files: Iterable[Tuple[str, int]],
    expected_F: Optional[str] = None,
    expected_seal_sha256: Optional[str] = None,
    strong_hashes: Optional[Dict[str, str]] = None,
    check_junk: bool = True,
    require_seal_file: Optional[bool] = None,
    max_errors_per_category: int = 200,
) -> Dict[str, Any]:
    """Verify a cluster dataset directory as the invoking account and return a JSON-serializable report."""
    runner_uid = os.getuid()
    runner_euid = os.geteuid()

    norm_expected_F = normalize_hex64(expected_F, field_name="expected_F") if expected_F else None
    norm_expected_seal = (
        normalize_hex64(expected_seal_sha256, field_name="expected_seal_sha256")
        if expected_seal_sha256
        else None
    )
    need_seal = (
        bool(require_seal_file)
        if require_seal_file is not None
        else (norm_expected_F is not None or norm_expected_seal is not None)
    )

    norm_strong: Dict[str, str] = {}
    if strong_hashes:
        if not isinstance(strong_hashes, dict):
            raise ProtocolError("strong_hashes must be a JSON object mapping rel_path -> sha256")
        for k, v in strong_hashes.items():
            rk = validate_rel_posix_path(k)
            norm_strong[rk] = normalize_hex64(v, field_name=f"strong_hashes[{rk!r}]")

    if SEAL_FILENAME in norm_strong:
        if norm_expected_seal is None:
            norm_expected_seal = norm_strong[SEAL_FILENAME]
            if require_seal_file is None:
                need_seal = True
        elif norm_expected_seal != norm_strong[SEAL_FILENAME]:
            raise ProtocolError("Conflicting expected_seal_sha256 and strong_hashes['.dataset_seal.json']")

    cap = max(1, int(max_errors_per_category))
    missing = _BoundedList(cap)
    unreadable = _BoundedList(cap)
    size_mismatch = _BoundedList(cap)
    hash_mismatch = _BoundedList(cap)
    extra_files = _BoundedList(cap)
    symlinks = _BoundedList(cap)
    junk_files = _BoundedList(cap)
    other_errors = _BoundedList(cap)

    symlink_seen: Set[str] = set()
    checked_files = 0
    checked_strong_hashes = 0
    actual_seal_sha256: Optional[str] = None
    actual_seal_F: Optional[str] = None

    def _build_report(resolved_target: Optional[str]) -> Dict[str, Any]:
        counts = {
            "missing": missing.count,
            "unreadable": unreadable.count,
            "size_mismatch": size_mismatch.count,
            "hash_mismatch": hash_mismatch.count,
            "extra_files": extra_files.count,
            "symlinks": symlinks.count,
            "junk_files": junk_files.count,
            "other_errors": other_errors.count,
        }
        ok = all(v == 0 for v in counts.values())
        return {
            "ok": ok,
            "verify_version": VERIFY_VERSION,
            "runner_uid": runner_uid,
            "runner_euid": runner_euid,
            "target_dir": resolved_target or target_dir,
            "allowed_root": allowed_root,
            "expected_F": norm_expected_F,
            "expected_seal_sha256": norm_expected_seal,
            "actual_seal_F": actual_seal_F,
            "actual_seal_sha256": actual_seal_sha256,
            "checked_files": checked_files,
            "checked_strong_hashes": checked_strong_hashes,
            "counts": counts,
            "missing": missing.items,
            "unreadable": unreadable.items,
            "size_mismatch": size_mismatch.items,
            "hash_mismatch": hash_mismatch.items,
            "extra_files": extra_files.items,
            "symlinks": symlinks.items,
            "junk_files": junk_files.items,
            "other_errors": other_errors.items,
        }

    # 1. Validate boundary & target directory existence/type
    target_real, boundary_err = _validate_target_boundary(target_dir, allowed_root)
    if boundary_err is not None or target_real is None:
        other_errors.add({"code": "boundary_error", "error": boundary_err or "invalid target_dir"})
        return _build_report(target_real)

    try:
        root_st = os.lstat(target_real)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            missing.add(".")
        else:
            unreadable.add(_describe_unreadable(".", target_real, target_real, exc, runner_euid, is_dir=True))
        return _build_report(target_real)

    if stat.S_ISLNK(root_st.st_mode):
        symlinks.add({"path": ".", "reason": "target_dir_is_symlink"})
        return _build_report(target_real)
    if not stat.S_ISDIR(root_st.st_mode):
        other_errors.add({"code": "not_a_directory", "path": ".", "error": "target_dir is not a directory"})
        return _build_report(target_real)

    # 2. Check every expected file via real os.open + fstat + os.read
    expected_set: Set[str] = set()
    dir_symlink_cache: Dict[str, Optional[str]] = {"": None}

    def _parent_symlink_blocker(rel_dir: str) -> Optional[str]:
        if rel_dir in dir_symlink_cache:
            return dir_symlink_cache[rel_dir]
        cur_rel = ""
        for seg in rel_dir.split("/"):
            cur_rel = f"{cur_rel}/{seg}" if cur_rel else seg
            if cur_rel in dir_symlink_cache:
                blocker = dir_symlink_cache[cur_rel]
                if blocker is not None:
                    dir_symlink_cache[rel_dir] = blocker
                    return blocker
                continue
            cur_abs = os.path.join(target_real, cur_rel)
            if os.path.islink(cur_abs):
                dir_symlink_cache[cur_rel] = cur_rel
                dir_symlink_cache[rel_dir] = cur_rel
                return cur_rel
            dir_symlink_cache[cur_rel] = None
        return None

    for rel_path, expected_size in expected_files:
        rel_path = validate_rel_posix_path(rel_path)
        if rel_path == SEAL_FILENAME:
            # Seal file is verified in step 3 with full SHA-256 and bounded header check.
            continue
        if rel_path in expected_set:
            raise ProtocolError(f"Duplicate expected file in manifest stream: {rel_path!r}")
        expected_set.add(rel_path)

        parent_rel = os.path.dirname(rel_path)
        if parent_rel:
            sym_dir = _parent_symlink_blocker(parent_rel)
            if sym_dir is not None:
                if sym_dir not in symlink_seen:
                    symlink_seen.add(sym_dir)
                    link_target: Optional[str] = None
                    with suppress(OSError):
                        link_target = os.readlink(os.path.join(target_real, sym_dir))
                    symlinks.add({
                        "path": sym_dir,
                        "target": link_target,
                        "reason": "symlink_parent_dir",
                    })
                continue

        full_path = os.path.join(target_real, rel_path)
        fd: Optional[int] = None
        try:
            fd = os.open(full_path, os.O_RDONLY | _O_NOFOLLOW)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                other_errors.add({
                    "code": "not_regular_file",
                    "path": rel_path,
                    "mode": f"{stat.S_IMODE(st.st_mode):04o}",
                })
                continue

            if int(st.st_size) != expected_size:
                size_mismatch.add({
                    "path": rel_path,
                    "expected_size": expected_size,
                    "actual_size": int(st.st_size),
                })

            exp_hash = norm_strong.get(rel_path)
            if exp_hash is not None:
                actual_hex, _head, total_read = _read_all_and_sha256(fd)
                checked_strong_hashes += 1
                if total_read != int(st.st_size):
                    unreadable.add({
                        "path": rel_path,
                        "is_dir": False,
                        "errno": None,
                        "error": f"short_read: expected {st.st_size} bytes, read {total_read}",
                        "uid": int(st.st_uid),
                        "gid": int(st.st_gid),
                        "mode": f"{stat.S_IMODE(st.st_mode):04o}",
                        "owned_by_runner": int(st.st_uid) == runner_euid,
                    })
                elif actual_hex != exp_hash:
                    hash_mismatch.add({
                        "path": rel_path,
                        "expected_sha256": exp_hash,
                        "actual_sha256": actual_hex,
                    })
            else:
                to_read = min(16, int(st.st_size))
                if to_read > 0:
                    sample = os.read(fd, to_read)
                    if len(sample) == 0:
                        unreadable.add({
                            "path": rel_path,
                            "is_dir": False,
                            "errno": None,
                            "error": "short_read: got 0 bytes on non-empty file",
                            "uid": int(st.st_uid),
                            "gid": int(st.st_gid),
                            "mode": f"{stat.S_IMODE(st.st_mode):04o}",
                            "owned_by_runner": int(st.st_uid) == runner_euid,
                        })
                else:
                    # Confirm read syscall succeeds on empty file too.
                    _ = os.read(fd, 1)

            checked_files += 1
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                missing.add(rel_path)
            elif exc.errno == errno.ELOOP:
                if rel_path not in symlink_seen:
                    symlink_seen.add(rel_path)
                    link_target: Optional[str] = None
                    with suppress(OSError):
                        link_target = os.readlink(full_path)
                    symlinks.add({
                        "path": rel_path,
                        "target": link_target,
                        "reason": "symlink_on_expected_file",
                    })
            elif exc.errno == errno.EISDIR:
                other_errors.add({"code": "expected_file_is_dir", "path": rel_path})
            else:
                unreadable.add(_describe_unreadable(rel_path, full_path, target_real, exc, runner_euid))
        finally:
            if fd is not None:
                with suppress(OSError):
                    os.close(fd)

    # Also verify any strong_hashes keys that weren't in expected_files (except SEAL_FILENAME)
    for rel_path, exp_hash in norm_strong.items():
        if rel_path == SEAL_FILENAME or rel_path in expected_set:
            continue
        other_errors.add({
            "code": "strong_hash_not_in_expected_files",
            "path": rel_path,
            "error": "strong_hashes key was not listed in expected file stream",
        })

    # 3. Verify `.dataset_seal.json` itself (real read + full SHA-256 + bounded header F)
    if need_seal:
        seal_full = os.path.join(target_real, SEAL_FILENAME)
        fd = None
        try:
            fd = os.open(seal_full, os.O_RDONLY | _O_NOFOLLOW)
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                other_errors.add({
                    "code": "seal_not_regular_file",
                    "path": SEAL_FILENAME,
                    "mode": f"{stat.S_IMODE(st.st_mode):04o}",
                })
            else:
                actual_hex, head_bytes, total_read = _read_all_and_sha256(fd)
                actual_seal_sha256 = actual_hex
                if total_read != int(st.st_size):
                    unreadable.add({
                        "path": SEAL_FILENAME,
                        "is_dir": False,
                        "errno": None,
                        "error": f"short_read: expected {st.st_size} bytes, read {total_read}",
                        "uid": int(st.st_uid),
                        "gid": int(st.st_gid),
                        "mode": f"{stat.S_IMODE(st.st_mode):04o}",
                        "owned_by_runner": int(st.st_uid) == runner_euid,
                    })
                else:
                    if norm_expected_seal is not None and actual_hex != norm_expected_seal:
                        hash_mismatch.add({
                            "path": SEAL_FILENAME,
                            "expected_sha256": norm_expected_seal,
                            "actual_sha256": actual_hex,
                        })
                    try:
                        hdr = _parse_bounded_seal_header(head_bytes)
                        actual_seal_F = str(hdr["F"])
                        if norm_expected_F is not None and actual_seal_F != norm_expected_F:
                            hash_mismatch.add({
                                "path": SEAL_FILENAME,
                                "reason": "seal_F_mismatch",
                                "expected_F": norm_expected_F,
                                "actual_F": actual_seal_F,
                            })
                    except Exception as exc:
                        hash_mismatch.add({
                            "path": SEAL_FILENAME,
                            "reason": "seal_header_invalid",
                            "error": str(exc),
                        })
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                missing.add(SEAL_FILENAME)
            elif exc.errno == errno.ELOOP:
                if SEAL_FILENAME not in symlink_seen:
                    symlink_seen.add(SEAL_FILENAME)
                    symlinks.add({"path": SEAL_FILENAME, "reason": "symlink_on_seal_file"})
            else:
                unreadable.add(_describe_unreadable(SEAL_FILENAME, seal_full, target_real, exc, runner_euid))
        finally:
            if fd is not None:
                with suppress(OSError):
                    os.close(fd)

    # 4. Single-pass walk of target_dir: detect extra_files, symlinks, junk_files, unreadable dirs
    stack: List[Tuple[str, str]] = [(target_real, "")]
    while stack:
        cur_dir, rel_prefix = stack.pop()
        try:
            with os.scandir(cur_dir) as it:
                entries = list(it)
        except OSError as exc:
            rel_dir = rel_prefix or "."
            unreadable.add(_describe_unreadable(rel_dir, cur_dir, target_real, exc, runner_euid, is_dir=True))
            continue

        entries.sort(key=lambda e: e.name)
        for de in entries:
            name = de.name
            rel_posix = f"{rel_prefix}/{name}" if rel_prefix else name

            try:
                is_link = de.is_symlink()
            except OSError as exc:
                unreadable.add(_describe_unreadable(rel_posix, de.path, target_real, exc, runner_euid))
                continue

            if is_link:
                if rel_posix not in symlink_seen:
                    symlink_seen.add(rel_posix)
                    link_target = None
                    with suppress(OSError):
                        link_target = os.readlink(de.path)
                    symlinks.add({"path": rel_posix, "target": link_target})
                continue

            if check_junk and is_junk_name(name):
                junk_files.add(rel_posix)
                # Do not descend into junk directories like `.rsync-partial` to avoid double-reporting.
                continue

            try:
                if de.is_dir(follow_symlinks=False):
                    stack.append((de.path, rel_posix))
                elif de.is_file(follow_symlinks=False):
                    if rel_posix == SEAL_FILENAME and need_seal:
                        continue
                    if rel_posix not in expected_set:
                        extra_files.add(rel_posix)
                else:
                    other_errors.add({"code": "special_file", "path": rel_posix})
            except OSError as exc:
                unreadable.add(_describe_unreadable(rel_posix, de.path, target_real, exc, runner_euid))

    return _build_report(target_real)


def run_from_stream(stream: TextIO, *, max_errors_override: Optional[int] = None) -> Dict[str, Any]:
    """Read header JSON + streaming file lines from `stream` and run verification."""
    header_line = ""
    line_no = 0
    for raw in stream:
        line_no += 1
        if raw.strip():
            header_line = raw.strip()
            break
    if not header_line:
        raise ProtocolError("Empty verification input: expected JSON header on first non-empty line")

    try:
        header = json.loads(header_line)
    except json.JSONDecodeError as exc:
        raise ProtocolError(f"Line {line_no}: malformed JSON header: {exc}") from exc
    if not isinstance(header, dict):
        raise ProtocolError(f"Line {line_no}: header must be a JSON object")

    target_dir = header.get("target_dir")
    allowed_root = header.get("allowed_root")
    if not target_dir or not allowed_root:
        raise ProtocolError("Header must include non-empty 'target_dir' and 'allowed_root'")

    max_err = max_errors_override if max_errors_override is not None else int(header.get("max_errors_per_category", 200))

    def _iter_entries() -> Iterable[Tuple[str, int]]:
        cur_no = line_no
        for raw in stream:
            cur_no += 1
            if not raw.strip():
                continue
            yield _parse_file_line(raw, cur_no)

    return verify_target(
        target_dir=str(target_dir),
        allowed_root=str(allowed_root),
        expected_files=_iter_entries(),
        expected_F=header.get("expected_F"),
        expected_seal_sha256=header.get("expected_seal_sha256"),
        strong_hashes=header.get("strong_hashes"),
        check_junk=bool(header.get("check_junk", True)),
        require_seal_file=header.get("require_seal_file"),
        max_errors_per_category=max_err,
    )


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="verify.py",
        description=(
            "Cluster-side single-SSH real-read dataset verifier (pure Python 3.8+ stdlib). "
            "Reads JSON header + streaming [rel_path, size] lines from stdin and writes JSON report to stdout."
        ),
    )
    ap.add_argument(
        "--input",
        default="-",
        help="Path to manifest stream file (default: '-' reads stdin)",
    )
    ap.add_argument(
        "--max-errors",
        type=int,
        default=None,
        help="Override max detailed samples per error category in JSON output (default: header value or 200)",
    )
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.input == "-":
            report = run_from_stream(sys.stdin, max_errors_override=args.max_errors)
        else:
            with open(args.input, "r", encoding="utf-8") as fp:
                report = run_from_stream(fp, max_errors_override=args.max_errors)
    except ProtocolError as exc:
        err_report = {
            "ok": False,
            "verify_version": VERIFY_VERSION,
            "protocol_error": str(exc),
        }
        print(json.dumps(err_report, ensure_ascii=False))
        return 2
    except Exception as exc:
        err_report = {
            "ok": False,
            "verify_version": VERIFY_VERSION,
            "internal_error": f"{type(exc).__name__}: {exc}",
        }
        print(json.dumps(err_report, ensure_ascii=False))
        return 1

    print(json.dumps(report, ensure_ascii=False))
    return 0 if report.get("ok") is True else 1


if __name__ == "__main__":
    raise SystemExit(main())

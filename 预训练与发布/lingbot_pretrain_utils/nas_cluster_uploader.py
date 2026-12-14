#!/usr/bin/env python3
"""Hardened, resumable, priority-scheduled NAS-to-Cluster parallel rsync daemon (Contract C7-WP4).

Pure Python 3.8+ standard library (zero third-party dependencies); deployable directly on
UGREEN NAS (`/volume1/rdp-dataset/.cluster_uploader/`) while preserving the existing
single-instance lock, drop-in priority queues (`queues/*.json`), SSH circuit-breaker,
and `state/status.json` observability interface.

Key WP4 hardening invariants:
  1. Zero `os.walk` on sealed datasets: when `.dataset_seal.json` exists, `UnitPlanner`
     streams `dataset_seal.iter_seal_files()` to build pairwise-disjoint camera units
     (`videos/<cam>/**`) and a `finalize` unit (`meta/**`, `data/**`, root side files,
     and `.dataset_seal.json` — NEVER entering `videos/`).
  2. Safe rsync flags: `--from0 --files-from=- --no-implied-dirs --no-perms --no-owner
     --no-group --omit-dir-times --partial-dir=.rsync-partial` (regular relative files only,
     NEVER `.`). Files whose strong SHA-256 changed relative to the previous verified seal
     are transferred in a dedicated `--ignore-times` pass.
  3. Targeted upload-account permission governance: pre-transfer top-down traversal bits +
     repair of own `000` files, post-transfer check of newly uploaded own files (default
     `0755/0644`, configurable `0775/0664`, preserving existing directory setgid). NEVER
     chmods shared parent roots or files owned by other users.
  4. Surgical obsolete-file cleanup: removes ONLY files present in the previous verified
     seal and absent from the new seal; unknown extra files are left for `verify.py` to flag.
  5. Single-SSH cluster verification (`ssh <train_user>@<host> python3 <deployed_verify_py>`)
     followed by atomic `state/verified/<safe_key>.json` receipt write. Dataset `done` state
     is derived strictly from matching verified receipts (`F` + `seal_sha256` + target bindings);
     legacy path-only `done_datasets.txt` never skips new sealed revisions.
  6. Release readiness gate: `check-release-verified --release-manifest <json>` verifies that
     every `(rel_path, F, seal_sha256)` in a release manifest has a valid verified receipt.
"""

from __future__ import annotations

import argparse
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextlib import suppress
import datetime as dt
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
import uuid
from typing import Any, Callable, Dict, Iterable, Iterator, List, NamedTuple, Optional, Sequence, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

try:
    import dataset_seal as _dataset_seal  # type: ignore
except Exception:
    _dataset_seal = None

DEFAULT_CONFIG_PATH = SCRIPT_DIR / "config.json"
DEFAULT_QUEUES_DIR = SCRIPT_DIR / "queues"
DEFAULT_STATE_DIR = SCRIPT_DIR / "state"
DEFAULT_VERIFY_SCRIPT = "/public_hw/share/cit_gcwang/yundie_datasets/scripts/verify.py"

SEAL_FILENAME = ".dataset_seal.json"
VERIFY_VERSION = 1
VERIFIED_RECEIPT_SCHEMA_VERSION = 1
HEADER_READ_LIMIT = 4096
READ_CHUNK_BYTES = 1024 * 1024

_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_SHA256_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_FILES_HEADER_SPLIT_RE = re.compile(r',\s*"files"\s*:\s*\[')
_RSYNC_TEMP_RE = re.compile(r"^\.file-[^/]+\.[^/]+$")
_FORBIDDEN_EXACT_NAMES = frozenset({".rsync-partial", ".rdp-dl-verified.json"})
_FORBIDDEN_SUFFIXES = (".swp", ".part", ".aria2", ".incomplete")

IO_LOCK = threading.Lock()
STOP = False
FAST_STOP = False
ACTIVE_PROCS_LOCK = threading.Lock()
ACTIVE_PROCS: Set[subprocess.Popen[Any]] = set()

SSH_PACE_LOCK = threading.Lock()
LAST_SSH_LAUNCH_MONO = 0.0
MIN_SSH_LAUNCH_INTERVAL_S = 10.0
SSH_REFUSED_LOCK = threading.Lock()
SSH_REFUSED_UNTIL_MONO = 0.0
SSH_REFUSED_COOLDOWN_S = 300.0
MUX_CONTROL_PATH = "/tmp/nas_ssh_mux_small"


class _FallbackSealEntry(NamedTuple):
    path: str
    size: int
    digest: str


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def safe_chmod(path: Path, mode: int) -> None:
    with suppress(OSError):
        os.chmod(path, mode)


def ensure_shared_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    safe_chmod(path, 0o777)


def compute_file_sha256_py38(path: Path) -> str:
    """Python 3.8-safe streaming SHA-256 of a regular file (avoids 3.11+ hashlib.file_digest)."""
    h = hashlib.sha256()
    with open(path, "rb") as fp:
        while True:
            chunk = fp.read(READ_CHUNK_BYTES)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def parse_octal_mode(val: Any, default: int) -> int:
    if val is None:
        return default
    if isinstance(val, int) and not isinstance(val, bool):
        return val & 0o7777
    if isinstance(val, str):
        s = val.strip()
        if s.startswith(("0o", "0O")):
            return int(s, 8) & 0o7777
        return int(s, 8) & 0o7777
    raise ValueError(f"Invalid octal mode: {val!r}")


def safe_dataset_key(rel_path: str) -> str:
    """Collision-free filesystem-safe key derived from canonical rel_path."""
    cleaned = rel_path.strip().strip("/")
    stem = re.sub(r"[^A-Za-z0-9._-]+", "__", cleaned)[:120]
    h8 = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()[:8]
    return f"{stem}__{h8}"


def validate_rel_posix_file(rel_path: str, *, allow_seal: bool = True) -> str:
    """Validate a canonical relative POSIX file path for rsync --files-from (never '.')."""
    if not isinstance(rel_path, str) or not rel_path:
        raise ValueError(f"Empty or non-string relative path: {rel_path!r}")
    if rel_path in (".", "./") or rel_path.startswith("/") or rel_path.endswith("/"):
        raise ValueError(f"Illegal relative file path for rsync --files-from: {rel_path!r}")
    if "\\" in rel_path or "\x00" in rel_path or "//" in rel_path:
        raise ValueError(f"Non-canonical relative file path: {rel_path!r}")
    if not allow_seal and rel_path == SEAL_FILENAME:
        raise ValueError(f"{SEAL_FILENAME!r} not allowed here")
    for part in rel_path.split("/"):
        if part in ("", ".", ".."):
            raise ValueError(f"Path traversal or empty segment in {rel_path!r}")
        if part in _FORBIDDEN_EXACT_NAMES or part.endswith(_FORBIDDEN_SUFFIXES) or _RSYNC_TEMP_RE.match(part):
            raise ValueError(f"Forbidden residual/junk path segment in {rel_path!r}")
    return rel_path


def _fallback_read_seal_header(seal_path: Path) -> Dict[str, Any]:
    sp = (seal_path / SEAL_FILENAME) if seal_path.is_dir() else seal_path
    if sp.is_symlink() or not sp.is_file():
        raise ValueError(f"Seal file missing or symlink: {sp}")
    with open(sp, "rb") as fp:
        raw = fp.read(HEADER_READ_LIMIT)
    text = raw.decode("utf-8", errors="ignore")
    m = _FILES_HEADER_SPLIT_RE.search(text)
    if m is None:
        raise ValueError(f"Seal header exceeds {HEADER_READ_LIMIT} bytes or missing 'files' in {sp}")
    parsed = json.loads(text[: m.start()].rstrip() + "\n}")
    if not isinstance(parsed, dict) or parsed.get("schema_version") != 1:
        raise ValueError(f"Invalid seal header in {sp}")
    f_val = parsed.get("F")
    if not isinstance(f_val, str) or not _HEX64_RE.match(f_val):
        raise ValueError(f"Invalid seal fingerprint F in {sp}: {f_val!r}")
    return {
        "schema_version": 1,
        "F": f_val,
        "total_episodes": int(parsed["total_episodes"]),
        "total_frames": int(parsed["total_frames"]),
    }


def _fallback_iter_seal_files(seal_path: Path) -> Iterator[_FallbackSealEntry]:
    sp = (seal_path / SEAL_FILENAME) if seal_path.is_dir() else seal_path
    _fallback_read_seal_header(sp)
    with open(sp, "r", encoding="utf-8") as fp:
        header_buf = ""
        rest = ""
        found = False
        for line in fp:
            header_buf += line
            m = _FILES_HEADER_SPLIT_RE.search(header_buf)
            if m is not None:
                found = True
                rest = header_buf[m.end() :]
                break
            if len(header_buf.encode("utf-8")) > HEADER_READ_LIMIT:
                raise ValueError(f"Seal header exceeded {HEADER_READ_LIMIT} bytes in {sp}")
        if not found:
            raise ValueError(f"Missing 'files' array in {sp}")

        prev_bytes: Optional[bytes] = None

        def _parse_entry(item: Any) -> _FallbackSealEntry:
            nonlocal prev_bytes
            if not isinstance(item, list) or len(item) != 3:
                raise ValueError(f"Invalid seal entry: {item!r}")
            rp = validate_rel_posix_file(str(item[0]), allow_seal=False)
            sz = item[1]
            if isinstance(sz, bool) or not isinstance(sz, int) or sz < 0:
                raise ValueError(f"Invalid size in seal entry {rp!r}: {sz!r}")
            dg = str(item[2])
            if dg != "size-only" and not _SHA256_DIGEST_RE.match(dg):
                raise ValueError(f"Invalid digest in seal entry {rp!r}: {dg!r}")
            cur_b = rp.encode("utf-8")
            if prev_bytes is not None and cur_b <= prev_bytes:
                raise ValueError(f"Seal entries not strictly UTF-8 sorted at {rp!r}")
            prev_bytes = cur_b
            return _FallbackSealEntry(rp, sz, dg)

        rem = rest.strip()
        if rem:
            if not rem.startswith("]"):
                full_rem = rem + fp.read()
                dec = json.JSONDecoder()
                pos = 0
                n = len(full_rem)
                while True:
                    while pos < n and full_rem[pos] in " \t\r\n":
                        pos += 1
                    if pos < n and full_rem[pos] == "]":
                        break
                    item, pos = dec.raw_decode(full_rem, pos)
                    yield _parse_entry(item)
                    while pos < n and full_rem[pos] in " \t\r\n":
                        pos += 1
                    if pos < n and full_rem[pos] == ",":
                        pos += 1
                        continue
                    if pos < n and full_rem[pos] == "]":
                        break
                    raise ValueError(f"Unexpected token in seal files array in {sp}")
        else:
            for raw_line in fp:
                s = raw_line.strip()
                if not s:
                    continue
                if s.startswith("]"):
                    break
                item_str = s[:-1].rstrip() if s.endswith(",") else s
                yield _parse_entry(json.loads(item_str))


def read_seal_header(seal_path: Path) -> Dict[str, Any]:
    if _dataset_seal is not None:
        return dict(_dataset_seal.read_seal_header(seal_path))
    return _fallback_read_seal_header(seal_path)


def iter_seal_files(seal_path: Path) -> Iterator[Any]:
    if _dataset_seal is not None:
        return _dataset_seal.iter_seal_files(seal_path)
    return _fallback_iter_seal_files(seal_path)


def atomic_write_bytes(path: Path, data: bytes, *, mode: int = 0o666) -> None:
    ensure_shared_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "wb") as fp:
            fp.write(data)
            fp.flush()
            with suppress(OSError):
                os.fsync(fp.fileno())
        safe_chmod(tmp, mode)
        os.replace(tmp, path)
        safe_chmod(path, mode)
    except Exception:
        with suppress(OSError):
            tmp.unlink()
        raise


def atomic_write_json(path: Path, obj: Any) -> None:
    payload = (json.dumps(obj, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    atomic_write_bytes(path, payload, mode=0o666)


def read_lines_set(path: Path) -> Set[str]:
    if not path.is_file():
        return set()
    return {ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()}


def append_unique_line(path: Path, line: str) -> bool:
    with IO_LOCK:
        ensure_shared_dir(path.parent)
        cur = read_lines_set(path)
        if line in cur:
            return False
        with path.open("a", encoding="utf-8") as fp:
            fp.write(line + "\n")
            fp.flush()
            with suppress(OSError):
                os.fsync(fp.fileno())
        safe_chmod(path, 0o666)
        return True


def append_jsonl(path: Path, record: Dict[str, Any]) -> None:
    with IO_LOCK:
        ensure_shared_dir(path.parent)
        with path.open("a", encoding="utf-8") as fp:
            fp.write(json.dumps(record, ensure_ascii=False) + "\n")
            fp.flush()
            with suppress(OSError):
                os.fsync(fp.fileno())
        safe_chmod(path, 0o666)


def resolve_train_user(cfg: Dict[str, Any]) -> str:
    explicit = str(cfg.get("train_user") or "").strip()
    if explicit:
        return explicit
    verify_host = str(cfg.get("verify_host") or "").strip()
    if "@" in verify_host:
        return verify_host.split("@", 1)[0]
    dest_host = str(cfg.get("dest_host") or "").strip()
    if "@" in dest_host:
        return dest_host.split("@", 1)[0]
    return os.environ.get("USER") or f"uid-{os.geteuid()}"


def resolve_verify_host(cfg: Dict[str, Any]) -> str:
    explicit = str(cfg.get("verify_host") or "").strip()
    if explicit:
        return explicit
    dest_host = str(cfg.get("dest_host") or "").strip()
    train_user = str(cfg.get("train_user") or "").strip()
    if train_user and "@" in dest_host:
        _, host_part = dest_host.split("@", 1)
        return f"{train_user}@{host_part}"
    return dest_host


def verified_dir_path(state_dir: Path) -> Path:
    return Path(state_dir) / "verified"


def verified_receipt_path(state_dir: Path, rel_path: str) -> Path:
    return verified_dir_path(state_dir) / f"{safe_dataset_key(rel_path)}.json"


def verified_seal_snapshot_path(state_dir: Path, rel_path: str) -> Path:
    return verified_dir_path(state_dir) / f"{safe_dataset_key(rel_path)}.seal.json"


def read_verified_receipt(state_dir: Path, rel_path: str) -> Optional[Dict[str, Any]]:
    rp = verified_receipt_path(state_dir, rel_path)
    if not rp.is_file():
        return None
    try:
        data = json.loads(rp.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def is_dataset_verified(
    state_dir: Path,
    *,
    dest_host: str,
    dest_root: str,
    rel_path: str,
    train_user: str,
    F: str,
    seal_sha256: str,
    verify_version: int = VERIFY_VERSION,
) -> bool:
    """Derive dataset done state strictly from a valid verified receipt matching every binding."""
    rec = read_verified_receipt(state_dir, rel_path)
    if rec is None:
        return False
    return (
        rec.get("schema_version") == VERIFIED_RECEIPT_SCHEMA_VERSION
        and str(rec.get("dest_host") or "") == dest_host
        and str(rec.get("dest_root") or "").rstrip("/") == dest_root.rstrip("/")
        and str(rec.get("rel_path") or "").strip("/") == rel_path.strip("/")
        and str(rec.get("train_user") or "") == train_user
        and str(rec.get("F") or "") == F
        and str(rec.get("seal_sha256") or "") == seal_sha256
        and int(rec.get("verify_version", -1)) == int(verify_version)
    )


def write_verified_receipt(
    state_dir: Path,
    *,
    dest_host: str,
    dest_root: str,
    rel_path: str,
    nas_rel: str,
    train_user: str,
    F: str,
    seal_sha256: str,
    file_count: int,
    source_seal_path: Path,
    verify_version: int = VERIFY_VERSION,
) -> Dict[str, Any]:
    """Atomically persist verified seal snapshot and verified receipt JSON."""
    vdir = verified_dir_path(state_dir)
    ensure_shared_dir(vdir)

    # 1. Atomically snapshot the verified .dataset_seal.json for future diffing (--ignore-times / obsolete cleanup)
    seal_bytes = source_seal_path.read_bytes()
    actual_sha = hashlib.sha256(seal_bytes).hexdigest()
    if actual_sha != seal_sha256:
        raise RuntimeError(
            f"Source seal changed concurrently before writing verified receipt: "
            f"expected={seal_sha256} actual={actual_sha}"
        )
    atomic_write_bytes(verified_seal_snapshot_path(state_dir, rel_path), seal_bytes, mode=0o666)

    # 2. Atomically commit the verified receipt JSON
    receipt = {
        "schema_version": VERIFIED_RECEIPT_SCHEMA_VERSION,
        "dest_host": dest_host,
        "dest_root": dest_root.rstrip("/"),
        "rel_path": rel_path.strip("/"),
        "nas_rel": nas_rel.strip("/"),
        "train_user": train_user,
        "F": F,
        "seal_sha256": seal_sha256,
        "verify_version": int(verify_version),
        "file_count": int(file_count),
        "verified_at": now_iso(),
    }
    atomic_write_json(verified_receipt_path(state_dir, rel_path), receipt)
    return receipt


def count_verified_receipts(state_dir: Path) -> int:
    vdir = verified_dir_path(state_dir)
    if not vdir.is_dir():
        return 0
    return sum(1 for p in vdir.glob("*.json") if not p.name.endswith(".seal.json"))


def load_previous_verified_seal_map(state_dir: Path, rel_path: str) -> Optional[Dict[str, Tuple[int, str]]]:
    """Load `rel_file -> (size, digest)` from the last verified seal snapshot if consistent."""
    rec = read_verified_receipt(state_dir, rel_path)
    snap = verified_seal_snapshot_path(state_dir, rel_path)
    if rec is None or not snap.is_file():
        return None
    expected_sha = str(rec.get("seal_sha256") or "")
    if not expected_sha or compute_file_sha256_py38(snap) != expected_sha:
        return None
    prev: Dict[str, Tuple[int, str]] = {}
    try:
        for entry in iter_seal_files(snap):
            prev[str(entry.path)] = (int(entry.size), str(entry.digest))
    except Exception:
        return None
    return prev


def check_release_verified(
    *,
    release_manifest_path: Path,
    state_dir: Path,
    dest_host: Optional[str] = None,
    dest_root: Optional[str] = None,
    train_user: Optional[str] = None,
    verify_version: int = VERIFY_VERSION,
) -> Dict[str, Any]:
    """Verify every `(rel_path, F, seal_sha256)` entry in a release manifest has a valid verified receipt."""
    mp = Path(release_manifest_path)
    if not mp.is_file():
        raise FileNotFoundError(f"Release manifest not found: {mp}")
    raw = json.loads(mp.read_text(encoding="utf-8"))

    if isinstance(raw, list):
        entries = raw
    elif isinstance(raw, dict):
        entries = None
        for key in ("entries", "datasets", "items", "subsets"):
            if isinstance(raw.get(key), list):
                entries = raw[key]
                break
        if entries is None:
            raise ValueError(
                f"Release manifest {mp} must be a JSON list or object containing entries/datasets/items"
            )
    else:
        raise ValueError(f"Release manifest {mp} has unsupported JSON root type: {type(raw).__name__}")

    verified_list: List[Dict[str, Any]] = []
    missing_list: List[Dict[str, Any]] = []
    mismatched_list: List[Dict[str, Any]] = []
    manifest_errors: List[Dict[str, Any]] = []
    seen_rel_paths: Dict[str, int] = {}

    if len(entries) == 0:
        manifest_errors.append({"reason": "empty_manifest"})

    if isinstance(raw, dict) and "subset_count" in raw:
        declared_subset_count = raw["subset_count"]
        if type(declared_subset_count) is not int or declared_subset_count != len(entries):
            manifest_errors.append({
                "reason": "subset_count_mismatch",
                "declared_subset_count": declared_subset_count,
                "actual_entries_count": len(entries),
            })

    for idx, item in enumerate(entries):
        if not isinstance(item, dict):
            mismatched_list.append({"index": idx, "reason": "entry_not_object"})
            continue
        rel_path = ""
        for rel_key in ("target_rel", "rel_path", "target_rel_path", "cluster_rel_path"):
            raw_rel = item.get(rel_key)
            if isinstance(raw_rel, str):
                cleaned_rel = raw_rel.strip().strip("/")
                if cleaned_rel:
                    rel_path = cleaned_rel
                    break
        exp_F = ""
        for f_key in ("F", "dataset_F", "fingerprint"):
            raw_f = item.get(f_key)
            if isinstance(raw_f, str) and raw_f.strip():
                exp_F = raw_f.strip()
                break
        raw_seal = item.get("seal_sha256")
        exp_seal = raw_seal.strip() if isinstance(raw_seal, str) else ""

        if not rel_path or not exp_F or not exp_seal:
            mismatched_list.append({
                "index": idx,
                "rel_path": rel_path,
                "reason": "empty_rel_path" if not rel_path else "missing_required_manifest_fields",
                "has_rel_path": bool(rel_path),
                "has_F": bool(exp_F),
                "has_seal_sha256": bool(exp_seal),
            })
            continue

        if rel_path in seen_rel_paths:
            mismatched_list.append({
                "index": idx,
                "rel_path": rel_path,
                "reason": "duplicate_rel_path",
                "first_index": seen_rel_paths[rel_path],
            })
            continue
        seen_rel_paths[rel_path] = idx

        rec = read_verified_receipt(state_dir, rel_path)
        if rec is None:
            missing_list.append({
                "rel_path": rel_path,
                "expected_F": exp_F,
                "expected_seal_sha256": exp_seal,
            })
            continue

        diffs: List[str] = []
        if rec.get("schema_version") != VERIFIED_RECEIPT_SCHEMA_VERSION:
            diffs.append(f"schema_version={rec.get('schema_version')!r}")
        if str(rec.get("rel_path") or "").strip("/") != rel_path:
            diffs.append(f"rel_path={rec.get('rel_path')!r}")
        if str(rec.get("F") or "") != exp_F:
            diffs.append(f"F={rec.get('F')!r} != {exp_F!r}")
        if str(rec.get("seal_sha256") or "") != exp_seal:
            diffs.append(f"seal_sha256={rec.get('seal_sha256')!r} != {exp_seal!r}")
        if int(rec.get("verify_version", -1)) != int(verify_version):
            diffs.append(f"verify_version={rec.get('verify_version')!r} != {verify_version}")
        if dest_host is not None and str(rec.get("dest_host") or "") != dest_host:
            diffs.append(f"dest_host={rec.get('dest_host')!r} != {dest_host!r}")
        if dest_root is not None and str(rec.get("dest_root") or "").rstrip("/") != dest_root.rstrip("/"):
            diffs.append(f"dest_root={rec.get('dest_root')!r} != {dest_root.rstrip('/')!r}")
        if train_user is not None and str(rec.get("train_user") or "") != train_user:
            diffs.append(f"train_user={rec.get('train_user')!r} != {train_user!r}")

        if diffs:
            mismatched_list.append({
                "rel_path": rel_path,
                "expected_F": exp_F,
                "expected_seal_sha256": exp_seal,
                "diffs": diffs,
            })
        else:
            verified_list.append({
                "rel_path": rel_path,
                "F": exp_F,
                "seal_sha256": exp_seal,
                "verified_at": rec.get("verified_at"),
                "train_user": rec.get("train_user"),
            })

    ok = (
        len(entries) > 0
        and len(manifest_errors) == 0
        and len(missing_list) == 0
        and len(mismatched_list) == 0
    )
    report: Dict[str, Any] = {
        "ok": ok,
        "release_manifest": str(mp),
        "state_dir": str(state_dir),
        "total": len(entries),
        "verified_count": len(verified_list),
        "missing_count": len(missing_list),
        "mismatched_count": len(mismatched_list),
        "manifest_errors": manifest_errors,
        "verified": verified_list,
        "missing": missing_list,
        "mismatched": mismatched_list,
    }
    if manifest_errors:
        report["reason"] = manifest_errors[0]["reason"]
    return report


def detect_ssh_cipher() -> Optional[str]:
    """Return fast AES-GCM cipher if supported by local OpenSSH, else None."""
    try:
        res = subprocess.run(["ssh", "-Q", "cipher"], text=True, capture_output=True, timeout=5)
        if res.returncode == 0:
            ciphers = {ln.strip() for ln in res.stdout.splitlines() if ln.strip()}
            for pref in ("aes128-gcm@openssh.com", "chacha20-poly1305@openssh.com", "aes128-ctr"):
                if pref in ciphers:
                    return pref
    except Exception:
        pass
    return None


def note_ssh_refused(reason: str) -> None:
    global SSH_REFUSED_UNTIL_MONO
    with SSH_REFUSED_LOCK:
        target = time.monotonic() + SSH_REFUSED_COOLDOWN_S
        if target > SSH_REFUSED_UNTIL_MONO:
            SSH_REFUSED_UNTIL_MONO = target
            print(
                f"[SSH-CIRCUIT-BREAKER] Pausing all new SSH connections for {int(SSH_REFUSED_COOLDOWN_S)}s "
                f"to let cluster port rate-limit expire ({reason[:120]})",
                flush=True,
            )


def ssh_refused_remaining() -> float:
    with SSH_REFUSED_LOCK:
        return max(0.0, SSH_REFUSED_UNTIL_MONO - time.monotonic())


def pace_new_ssh_handshake() -> None:
    global LAST_SSH_LAUNCH_MONO
    with SSH_PACE_LOCK:
        now = time.monotonic()
        wait_s = (LAST_SSH_LAUNCH_MONO + MIN_SSH_LAUNCH_INTERVAL_S) - now
        if wait_s > 0:
            time.sleep(wait_s)
        LAST_SSH_LAUNCH_MONO = time.monotonic()


def build_ssh_cmd(
    cfg: Dict[str, Any],
    cipher: Optional[str],
    *,
    mux_path: Optional[str] = None,
    for_verify: bool = False,
) -> List[str]:
    cmd = [
        "ssh",
        "-T",
        "-o",
        "Compression=no",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=20",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=6",
    ]
    if mux_path:
        cmd.extend([
            "-o", "ControlMaster=auto",
            "-o", "ControlPersist=600",
            "-o", f"ControlPath={mux_path}",
        ])
    if cipher:
        cmd.extend(["-c", cipher])
    port = cfg.get("verify_port") if (for_verify and cfg.get("verify_port")) else cfg.get("dest_port")
    if port:
        cmd.extend(["-p", str(port)])
    ssh_key = cfg.get("verify_ssh_key") if (for_verify and cfg.get("verify_ssh_key")) else cfg.get("ssh_key")
    if ssh_key:
        cmd.extend(["-i", str(ssh_key), "-o", "IdentitiesOnly=yes"])
    for opt in cfg.get("ssh_opts") or []:
        cmd.extend(["-o", str(opt)])
    return cmd


def load_config(config_path: Path) -> Dict[str, Any]:
    defaults: Dict[str, Any] = {
        "dest_host": "cit_zhemingzhang@10.10.4.99",
        "dest_port": 18022,
        "dest_root": "/public_hw/share/cit_gcwang/yundie_datasets",
        "nas_root": "/volume1/rdp-dataset",
        "train_user": "",
        "verify_host": "",
        "verify_port": None,
        "verify_ssh_key": None,
        "verify_python": "python3",
        "deployed_verify_py": DEFAULT_VERIFY_SCRIPT,
        "transport": "ssh",
        "dir_mode": "0755",
        "file_mode": "0644",
        "lock_file": None,
        "ssh_key": None,
        "ssh_opts": [],
        "workers": 5,
        "retries": 12,
        "poll_seconds": 10,
        "split_cam_threshold_gib": 80.0,
        "file_shard_threshold_gib": 120.0,
        "shard_target_gib": 55.0,
        "bwlimit_kbps": None,
        "use_ionice": True,
        "priority_overrides": {},
    }
    if config_path.is_file():
        loaded = json.loads(config_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            defaults.update(loaded)
    return defaults


def _parse_human_size(text: str) -> int:
    m = re.match(r"([\d.,]+)\s*([KMGTP]?)", text.strip(), flags=re.IGNORECASE)
    if not m:
        return 0
    val_str = m.group(1).replace(",", "")
    unit = m.group(2).upper()
    mult = {"": 1, "K": 1000, "M": 10**6, "G": 10**9, "T": 10**12, "P": 10**15}.get(unit, 1)
    try:
        return int(float(val_str) * mult)
    except ValueError:
        return 0


def parse_rsync_stats(stdout: str) -> Tuple[str, int, float]:
    """Return (summary_str, transferred_bytes, rate_bytes_per_sec)."""
    m_sent = re.search(r"Total transferred file size:\s*([^\n]+)", stdout)
    m_rate = re.search(r"sent\s+[\d.,A-Za-z]+\s+bytes\s+.*?([\d.,]+\s*[KMGTP]?)\s*bytes/sec", stdout)
    parts: List[str] = []
    xfer_bytes = 0
    rate_bps = 0.0
    if m_sent:
        s = m_sent.group(1).strip()
        parts.append(f"xfer={s}")
        xfer_bytes = _parse_human_size(s)
    if m_rate:
        r = m_rate.group(1).strip()
        parts.append(f"rate={r} bytes/sec")
        rate_bps = float(_parse_human_size(r))
    return (", ".join(parts) if parts else "ok"), xfer_bytes, rate_bps


def govern_permissions_local(
    *,
    dataset_root: Path,
    rel_dirs: Sequence[str],
    rel_files: Sequence[str],
    dir_mode: int = 0o755,
    file_mode: int = 0o644,
    phase: str = "pre",
    effective_uid: Optional[int] = None,
) -> Dict[str, int]:
    """Targeted permission governance strictly inside `dataset_root` for upload-account owned objects.

    NEVER touches shared parent roots above `dataset_root` and NEVER chmods objects owned by
    other users (leaves foreign unreadable files untouched so cluster `verify.py` pinpoints them).
    Preserves existing directory setgid (`S_ISGID`) bits.
    """
    my_uid = os.geteuid() if effective_uid is None else int(effective_uid)
    ds_root = Path(dataset_root)
    if phase == "pre":
        # Create parent chain if absent without ever chmodding shared parents above dataset_root
        ds_root.mkdir(parents=True, exist_ok=True)

    fixed_dirs = 0
    fixed_files = 0
    skipped_foreign = 0

    # Strictly top-down directory traversal governance inside dataset_root only
    ordered_dirs = sorted(set(rel_dirs), key=lambda d: (0 if d == "" else d.count("/") + 1, d))
    if "" not in ordered_dirs:
        ordered_dirs.insert(0, "")

    for rel_d in ordered_dirs:
        if rel_d:
            validate_rel_posix_file(rel_d)
            dpath = ds_root / rel_d
        else:
            dpath = ds_root
        if phase == "pre" and not dpath.exists() and not dpath.is_symlink():
            dpath.mkdir(parents=True, exist_ok=True)
        try:
            st = os.lstat(dpath)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        if int(st.st_uid) != my_uid:
            skipped_foreign += 1
            continue
        desired = (st.st_mode & stat.S_ISGID) | (dir_mode & 0o777)
        if stat.S_IMODE(st.st_mode) != desired:
            os.chmod(dpath, desired)
            fixed_dirs += 1

    for rel_f in rel_files:
        validate_rel_posix_file(rel_f)
        fpath = ds_root / rel_f
        try:
            st = os.lstat(fpath)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        if int(st.st_uid) != my_uid:
            skipped_foreign += 1
            continue
        desired_f = file_mode & 0o777
        cur_mode = stat.S_IMODE(st.st_mode)
        if phase == "pre":
            # Repair own 000 files or files lacking owner rw / target bits before rsync writes
            if cur_mode == 0 or (cur_mode & desired_f) != desired_f or (cur_mode & 0o600) != 0o600:
                os.chmod(fpath, desired_f)
                fixed_files += 1
        else:
            if cur_mode != desired_f:
                os.chmod(fpath, desired_f)
                fixed_files += 1

    return {
        "fixed_dirs": fixed_dirs,
        "fixed_files": fixed_files,
        "skipped_foreign": skipped_foreign,
    }


def remove_obsolete_files_local(dataset_root: Path, obsolete_files: Sequence[str]) -> int:
    """Surgically remove ONLY files known to exist in previous verified seal and absent in new seal."""
    removed = 0
    ds_root = Path(dataset_root)
    for rel_f in obsolete_files:
        validate_rel_posix_file(rel_f, allow_seal=False)
        fpath = ds_root / rel_f
        try:
            st = os.lstat(fpath)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            fpath.unlink()
            removed += 1
    return removed


# Inline Python helper executed over SSH via `python3 -c` (stdin carries pure JSON payload, NEVER code).
_REMOTE_PERM_AND_CLEAN_CODE = (
    "import json,os,stat,sys;"
    "p=json.load(sys.stdin);"
    "root=p['dataset_root'];"
    "op=p['op'];"
    "uid=os.geteuid();"
    "res={'fixed_dirs':0,'fixed_files':0,'skipped_foreign':0,'removed':0};"
    "\n"
    "def check_rel(r):\n"
    " if not r or r.startswith('/') or r.endswith('/') or '..' in r.split('/'): raise ValueError(r)\n"
    "if op=='remove_obsolete':\n"
    " for rf in p.get('obsolete_files',[]):\n"
    "  check_rel(rf); fp=os.path.join(root,rf)\n"
    "  try: st=os.lstat(fp)\n"
    "  except OSError: continue\n"
    "  if stat.S_ISREG(st.st_mode): os.unlink(fp); res['removed']+=1\n"
    "else:\n"
    " phase=p['phase']; dm=int(p['dir_mode'])&0o777; fm=int(p['file_mode'])&0o777\n"
    " if phase=='pre': os.makedirs(root,exist_ok=True)\n"
    " dirs=sorted(set(p.get('rel_dirs',[])),key=lambda d:(0 if d=='' else d.count('/')+1,d))\n"
    " if '' not in dirs: dirs.insert(0,'')\n"
    " for rd in dirs:\n"
    "  if rd: check_rel(rd); dp=os.path.join(root,rd)\n"
    "  else: dp=root\n"
    "  if phase=='pre' and not os.path.exists(dp) and not os.path.islink(dp): os.makedirs(dp,exist_ok=True)\n"
    "  try: st=os.lstat(dp)\n"
    "  except OSError: continue\n"
    "  if not stat.S_ISDIR(st.st_mode): continue\n"
    "  if st.st_uid!=uid: res['skipped_foreign']+=1; continue\n"
    "  want=(st.st_mode&stat.S_ISGID)|dm\n"
    "  if stat.S_IMODE(st.st_mode)!=want: os.chmod(dp,want); res['fixed_dirs']+=1\n"
    " for rf in p.get('rel_files',[]):\n"
    "  check_rel(rf); fp=os.path.join(root,rf)\n"
    "  try: st=os.lstat(fp)\n"
    "  except OSError: continue\n"
    "  if not stat.S_ISREG(st.st_mode): continue\n"
    "  if st.st_uid!=uid: res['skipped_foreign']+=1; continue\n"
    "  cur=stat.S_IMODE(st.st_mode)\n"
    "  if (phase=='pre' and (cur==0 or (cur&fm)!=fm or (cur&0o600)!=0o600)) or (phase=='post' and cur!=fm):\n"
    "   os.chmod(fp,fm); res['fixed_files']+=1\n"
    "print(json.dumps(res))\n"
)


class ClusterTargetOps:
    """Abstraction over remote SSH vs local-simulation cluster directory/permission/verify operations."""

    def __init__(
        self,
        *,
        cfg: Dict[str, Any],
        ssh_cmd: List[str],
        ssh_mux_cmd: List[str],
        verify_ssh_cmd: List[str],
        dry_run: bool,
        effective_uid: Optional[int] = None,
        rsync_cmd_observer: Optional[Callable[[List[str], List[str]], None]] = None,
    ) -> None:
        self.cfg = cfg
        self.ssh_cmd = ssh_cmd
        self.ssh_mux_cmd = ssh_mux_cmd
        self.verify_ssh_cmd = verify_ssh_cmd
        self.dry_run = dry_run
        self.effective_uid = effective_uid
        self.rsync_cmd_observer = rsync_cmd_observer

    @property
    def is_local(self) -> bool:
        return str(self.cfg.get("transport") or "ssh") == "local"

    def _run_remote_helper(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if self.dry_run:
            return {}
        if ssh_refused_remaining() > 0:
            raise RuntimeError("ssh circuit-breaker active (Connection refused cooldown)")
        remote_cmd = f"{shlex.quote(str(self.cfg.get('verify_python') or 'python3'))} -c {shlex.quote(_REMOTE_PERM_AND_CLEAN_CODE)}"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last_err = ""
        for attempt in range(1, 5):
            if ssh_refused_remaining() > 0:
                raise RuntimeError("ssh circuit-breaker active (Connection refused cooldown)")
            proc = subprocess.run(
                self.ssh_mux_cmd + [str(self.cfg["dest_host"]), remote_cmd],
                input=data,
                capture_output=True,
            )
            if proc.returncode == 0:
                out = proc.stdout.decode("utf-8", "replace").strip()
                return json.loads(out) if out else {}
            last_err = proc.stderr.decode("utf-8", "replace").strip()
            if "Connection refused" in last_err or "Connection reset" in last_err:
                note_ssh_refused(last_err)
                raise RuntimeError(f"Remote helper SSH refused: {last_err}")
            time.sleep(min(5 * attempt, 20))
        raise RuntimeError(f"Remote permission/cleanup helper failed: {last_err}")

    def govern_permissions(
        self,
        *,
        rel_path: str,
        rel_dirs: Sequence[str],
        rel_files: Sequence[str],
        phase: str,
    ) -> Dict[str, Any]:
        dir_mode = parse_octal_mode(self.cfg.get("dir_mode"), 0o755)
        file_mode = parse_octal_mode(self.cfg.get("file_mode"), 0o644)
        dest_root = str(self.cfg["dest_root"]).rstrip("/")
        dataset_root = f"{dest_root}/{rel_path.strip('/')}"
        if self.dry_run:
            return {}
        if self.is_local:
            return govern_permissions_local(
                dataset_root=Path(dataset_root),
                rel_dirs=rel_dirs,
                rel_files=rel_files,
                dir_mode=dir_mode,
                file_mode=file_mode,
                phase=phase,
                effective_uid=self.effective_uid,
            )
        return self._run_remote_helper({
            "op": "govern_permissions",
            "dataset_root": dataset_root,
            "rel_dirs": list(rel_dirs),
            "rel_files": list(rel_files),
            "dir_mode": dir_mode,
            "file_mode": file_mode,
            "phase": phase,
        })

    def remove_obsolete_files(self, *, rel_path: str, obsolete_files: Sequence[str]) -> int:
        if not obsolete_files or self.dry_run:
            return 0
        dest_root = str(self.cfg["dest_root"]).rstrip("/")
        dataset_root = f"{dest_root}/{rel_path.strip('/')}"
        if self.is_local:
            return remove_obsolete_files_local(Path(dataset_root), obsolete_files)
        res = self._run_remote_helper({
            "op": "remove_obsolete",
            "dataset_root": dataset_root,
            "obsolete_files": list(obsolete_files),
        })
        return int(res.get("removed", 0))

    def verify_cluster_dataset(
        self,
        *,
        rel_path: str,
        seal_path: Path,
        expected_F: str,
        expected_seal_sha256: str,
        strong_hashes: Dict[str, str],
    ) -> Tuple[bool, Dict[str, Any], str]:
        """Execute single-SSH (or local) `verify.py` as training account and parse JSON report."""
        dest_root = str(self.cfg["dest_root"]).rstrip("/")
        target_dir = f"{dest_root}/{rel_path.strip('/')}"
        verify_py = str(self.cfg.get("verify_python") or "python3")
        deployed_verify = str(self.cfg.get("deployed_verify_py") or DEFAULT_VERIFY_SCRIPT)

        if self.is_local:
            if deployed_verify == DEFAULT_VERIFY_SCRIPT and not os.path.isfile(deployed_verify):
                deployed_verify = str(SCRIPT_DIR / "verify.py")
            cmd = [verify_py, deployed_verify]
        else:
            if ssh_refused_remaining() > 0:
                return False, {}, "ssh circuit-breaker active (Connection refused cooldown)"
            verify_host = resolve_verify_host(self.cfg)
            # NEVER `python3 -`! Always invoke the deployed verify.py path so stdin is pure data.
            remote_cmd = f"{shlex.quote(verify_py)} {shlex.quote(deployed_verify)}"
            cmd = self.verify_ssh_cmd + [verify_host, remote_cmd]

        header = {
            "target_dir": target_dir,
            "allowed_root": dest_root,
            "expected_F": expected_F,
            "expected_seal_sha256": expected_seal_sha256,
            "strong_hashes": strong_hashes,
            "check_junk": True,
            "require_seal_file": True,
        }

        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        with ACTIVE_PROCS_LOCK:
            ACTIVE_PROCS.add(proc)
        try:
            assert proc.stdin is not None
            try:
                proc.stdin.write((json.dumps(header, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
                for entry in iter_seal_files(seal_path):
                    row = json.dumps([str(entry.path), int(entry.size)], ensure_ascii=False, separators=(",", ":")) + "\n"
                    proc.stdin.write(row.encode("utf-8"))
                proc.stdin.close()
            except BrokenPipeError:
                pass
            stdout_b = proc.stdout.read() if proc.stdout is not None else b""
            stderr_b = proc.stderr.read() if proc.stderr is not None else b""
            proc.wait()
        finally:
            with ACTIVE_PROCS_LOCK:
                ACTIVE_PROCS.discard(proc)

        stdout = stdout_b.decode("utf-8", "replace").strip()
        stderr = stderr_b.decode("utf-8", "replace").strip()
        if not self.is_local and ("Connection refused" in stderr or "Connection reset" in stderr):
            note_ssh_refused(stderr)

        report: Dict[str, Any] = {}
        if stdout:
            with suppress(Exception):
                parsed = json.loads(stdout)
                if isinstance(parsed, dict):
                    report = parsed

        if proc.returncode == 0 and report.get("ok") is True:
            return True, report, "verify_ok"

        err_summary = _format_verify_failure(report, proc.returncode, stderr or stdout)
        return False, report, err_summary


def _format_verify_failure(report: Dict[str, Any], rc: int, fallback_text: str) -> str:
    if not report:
        return f"verify rc={rc}: {fallback_text[:300]}"
    if report.get("protocol_error"):
        return f"verify protocol_error: {report['protocol_error']}"
    if report.get("internal_error"):
        return f"verify internal_error: {report['internal_error']}"
    counts = report.get("counts") or {}
    parts: List[str] = []
    for cat in (
        "missing",
        "unreadable",
        "size_mismatch",
        "hash_mismatch",
        "extra_files",
        "symlinks",
        "junk_files",
        "other_errors",
    ):
        c = int(counts.get(cat, 0))
        if c > 0:
            samples = (report.get(cat) or [])[:3]
            parts.append(f"{cat}={c}({samples})")
    return f"verify failed (rc={rc}): " + ("; ".join(parts) if parts else fallback_text[:240])


def load_queues(
    queues_dir: Path,
    cfg: Dict[str, Any],
    done_units_path: Path,
    done_datasets_path: Path,
    state_dir: Path,
    dry_run: bool,
) -> List[Dict[str, Any]]:
    """Load drop-in queues/*.json, deriving sealed done status strictly from verified receipts.

    Legacy path-only `done_datasets.txt` NEVER skips sealed datasets!
    """
    if not queues_dir.is_dir():
        return []
    legacy_done_datasets = read_lines_set(done_datasets_path)
    overrides: Dict[str, Any] = cfg.get("priority_overrides") or {}
    nas_root = Path(cfg["nas_root"])
    dest_host = str(cfg["dest_host"])
    dest_root = str(cfg["dest_root"]).rstrip("/")
    train_user = resolve_train_user(cfg)
    seen_rels: Dict[str, Dict[str, Any]] = {}

    for qpath in sorted(queues_dir.glob("*.json")):
        try:
            data = json.loads(qpath.read_text(encoding="utf-8"))
        except Exception as exc:
            print(f"[WARN] Skipping unreadable queue {qpath.name}: {exc}", flush=True)
            continue
        source = str(data.get("source") or qpath.stem)
        default_prio = int(data.get("default_priority", 10))
        for seed_u in data.get("seed_done_units") or []:
            if isinstance(seed_u, str) and seed_u.strip() and not dry_run:
                append_unique_line(done_units_path, seed_u.strip())

        for raw in data.get("items") or []:
            if not isinstance(raw, dict):
                continue
            rel_path = str(raw.get("rel_path") or "").strip().strip("/")
            nas_rel = str(raw.get("nas_rel") or "").strip().strip("/")
            if not rel_path or not nas_rel:
                continue

            nas_dir = nas_root / nas_rel
            seal_path = nas_dir / SEAL_FILENAME
            explicit_F = str(raw.get("F") or "").strip() or None
            explicit_seal_sha = str(raw.get("seal_sha256") or "").strip() or None

            eff_F = explicit_F
            eff_seal_sha = explicit_seal_sha
            is_sealed = seal_path.is_file() and not seal_path.is_symlink()

            if is_sealed:
                try:
                    hdr = read_seal_header(seal_path)
                    disk_F = str(hdr["F"])
                    disk_seal_sha = compute_file_sha256_py38(seal_path)
                except Exception as exc:
                    print(f"[WARN] Invalid seal for {rel_path} at {seal_path}: {exc}", flush=True)
                    continue
                if explicit_F is not None and disk_F != explicit_F:
                    print(
                        f"[WARN] Queue F mismatch for {rel_path}: queue={explicit_F} disk={disk_F}; skipping",
                        flush=True,
                    )
                    continue
                if explicit_seal_sha is not None and disk_seal_sha != explicit_seal_sha:
                    print(
                        f"[WARN] Queue seal_sha256 mismatch for {rel_path}: queue={explicit_seal_sha} "
                        f"disk={disk_seal_sha}; skipping",
                        flush=True,
                    )
                    continue
                eff_F = disk_F
                eff_seal_sha = disk_seal_sha

                # Strictly derive done state from valid verified receipt (NEVER done_datasets.txt!)
                if is_dataset_verified(
                    state_dir,
                    dest_host=dest_host,
                    dest_root=dest_root,
                    rel_path=rel_path,
                    train_user=train_user,
                    F=eff_F,
                    seal_sha256=eff_seal_sha,
                    verify_version=VERIFY_VERSION,
                ):
                    continue
            else:
                # Legacy unsealed dataset fallback only when neither queue nor disk has a seal
                if explicit_F or explicit_seal_sha:
                    print(
                        f"[WARN] Queue specifies seal for {rel_path} but {seal_path} is missing; skipping",
                        flush=True,
                    )
                    continue
                if rel_path in legacy_done_datasets:
                    continue

            prio = int(raw.get("priority", default_prio))
            if source in overrides:
                prio = int(overrides[source])
            if rel_path in overrides:
                prio = int(overrides[rel_path])

            item = {
                "rel_path": rel_path,
                "nas_rel": nas_rel,
                "source": source,
                "robot_config": str(raw.get("robot_config") or ""),
                "source_group": str(raw.get("source_group") or source),
                "est_gib": float(raw.get("est_gib", 0.0)),
                "priority": prio,
                "split_mode": str(raw.get("split_mode") or "auto"),
                "shard_target_gib": float(raw.get("shard_target_gib", cfg["shard_target_gib"])),
                "sealed": is_sealed,
                "F": eff_F,
                "seal_sha256": eff_seal_sha,
            }
            prev = seen_rels.get(rel_path)
            if prev is None or item["priority"] < prev["priority"]:
                seen_rels[rel_path] = item
    return list(seen_rels.values())


def _shard_entries(entries: List[Tuple[str, int, str]], target_gib: float) -> List[Tuple[List[str], float]]:
    """Deterministically split already-sorted file entries into <= target_gib shards."""
    if not entries:
        return []
    target_bytes = max(1, int(target_gib * (1024**3)))
    shards: List[Tuple[List[str], float]] = []
    cur_files: List[str] = []
    cur_bytes = 0
    for rel_p, sz, _dg in entries:
        if cur_files and (cur_bytes + sz) > target_bytes:
            shards.append((cur_files, cur_bytes / (1024**3)))
            cur_files = []
            cur_bytes = 0
        cur_files.append(rel_p)
        cur_bytes += sz
    if cur_files:
        shards.append((cur_files, cur_bytes / (1024**3)))
    return shards


def _collect_parent_dirs(rel_files: Sequence[str]) -> List[str]:
    """Return sorted unique relative parent directories strictly inside dataset root."""
    dirs: Set[str] = set()
    for rf in rel_files:
        cur = os.path.dirname(rf)
        while cur:
            if cur in dirs:
                break
            dirs.add(cur)
            cur = os.path.dirname(cur)
    return sorted(dirs, key=lambda d: (d.count("/"), d))


def _estimate_dir_bytes_legacy(path: Path) -> int:
    total = 0
    for cur, _, files in os.walk(path):
        for fn in files:
            with suppress(OSError):
                total += os.lstat(os.path.join(cur, fn)).st_size
    return total


class UnitPlanner:
    """Plans resumable rsync units. Uses `.dataset_seal.json` streaming with ZERO `os.walk`."""

    def __init__(self, nas_root: Path, cfg: Dict[str, Any], *, state_dir: Optional[Path] = None) -> None:
        self.nas_root = Path(nas_root)
        self.cfg = cfg
        self.state_dir = Path(state_dir) if state_dir is not None else DEFAULT_STATE_DIR
        self._plan_cache: Dict[Tuple[Any, ...], List[Dict[str, Any]]] = {}

    def plan_dataset(self, item: Dict[str, Any]) -> List[Dict[str, Any]]:
        rel_path = item["rel_path"]
        nas_dir = self.nas_root / item["nas_rel"]
        seal_path = nas_dir / SEAL_FILENAME

        if not nas_dir.is_dir():
            print(f"[WARN] NAS source missing for {rel_path}: {nas_dir}", flush=True)
            return []

        if seal_path.is_file() and not seal_path.is_symlink():
            return self._plan_sealed_dataset(item, nas_dir, seal_path)

        return self._plan_legacy_unsealed_dataset(item, nas_dir)

    def _plan_sealed_dataset(
        self,
        item: Dict[str, Any],
        nas_dir: Path,
        seal_path: Path,
    ) -> List[Dict[str, Any]]:
        rel_path = item["rel_path"]
        split_mode = str(item.get("split_mode") or "auto")
        shard_thresh = float(self.cfg["file_shard_threshold_gib"])
        shard_target = float(item.get("shard_target_gib", self.cfg["shard_target_gib"]))

        hdr = read_seal_header(seal_path)
        F = str(hdr["F"])
        seal_sha256 = compute_file_sha256_py38(seal_path)
        if item.get("F") and item["F"] != F:
            raise ValueError(f"Queue F mismatch for {rel_path}: expected {item['F']} got {F}")
        if item.get("seal_sha256") and item["seal_sha256"] != seal_sha256:
            raise ValueError(
                f"Queue seal_sha256 mismatch for {rel_path}: expected {item['seal_sha256']} got {seal_sha256}"
            )

        prev_rec = read_verified_receipt(self.state_dir, rel_path)
        prev_seal_sha = str(prev_rec.get("seal_sha256") or "") if prev_rec else ""

        cache_key = (
            "sealed",
            rel_path,
            item["nas_rel"],
            F,
            seal_sha256,
            prev_seal_sha,
            split_mode,
            shard_thresh,
            shard_target,
        )
        if cache_key in self._plan_cache:
            out: List[Dict[str, Any]] = []
            for u in self._plan_cache[cache_key]:
                u2 = dict(u)
                u2["priority"] = item["priority"]
                out.append(u2)
            return out

        # Load previous verified seal map (if any) to compute strong-hash changes & obsolete files.
        prev_map = load_previous_verified_seal_map(self.state_dir, rel_path)

        # Single streaming pass over .dataset_seal.json — ZERO os.walk!
        cam_buckets: Dict[str, List[Tuple[str, int, str]]] = {}
        cam_bytes: Dict[str, int] = {}
        finalize_entries: List[Tuple[str, int, str]] = []
        finalize_bytes = 0
        total_file_count = 0
        new_paths: Set[str] = set()
        changed_strong_hashes: Dict[str, str] = {}

        for entry in iter_seal_files(seal_path):
            rp = validate_rel_posix_file(str(entry.path), allow_seal=False)
            sz = int(entry.size)
            dg = str(entry.digest)
            total_file_count += 1
            new_paths.add(rp)

            if prev_map is not None and rp in prev_map:
                _prev_sz, prev_dg = prev_map[rp]
                if dg.startswith("sha256:") and dg != prev_dg:
                    changed_strong_hashes[rp] = dg[7:]

            if rp.startswith("videos/"):
                parts = rp.split("/")
                cam = parts[1] if len(parts) >= 3 else "__root__"
                cam_buckets.setdefault(cam, []).append((rp, sz, dg))
                cam_bytes[cam] = cam_bytes.get(cam, 0) + sz
            else:
                finalize_entries.append((rp, sz, dg))
                finalize_bytes += sz

        obsolete_files: List[str] = []
        if prev_map is not None:
            obsolete_files = sorted(set(prev_map.keys()) - new_paths)

        seal_size = seal_path.stat().st_size
        finalize_bytes += seal_size
        version_tag = f"@@F={F}@@S={seal_sha256}"

        units: List[Dict[str, Any]] = []
        subtask_done_keys: List[str] = []

        if split_mode == "none" or not cam_buckets:
            all_files = [e[0] for cam in sorted(cam_buckets.keys()) for e in cam_buckets[cam]]
            all_files.extend(e[0] for e in finalize_entries)
            all_files.append(SEAL_FILENAME)
            all_bytes = sum(cam_bytes.values()) + finalize_bytes
            ignore_times = [f for f in all_files if f in changed_strong_hashes or f == SEAL_FILENAME]
            key = f"{rel_path}#finalize"
            units.append({
                "kind": "finalize",
                "sealed": True,
                "dataset_rel": rel_path,
                "nas_rel": item["nas_rel"],
                "source": item["source"],
                "robot_config": item["robot_config"],
                "F": F,
                "seal_sha256": seal_sha256,
                "seal_path": seal_path,
                "file_count": total_file_count,
                "key": key,
                "done_key": key + version_tag,
                "src": nas_dir,
                "remote_rel": rel_path,
                "files_from": all_files,
                "ignore_times_files": ignore_times,
                "strong_hashes": dict(changed_strong_hashes),
                "obsolete_files": obsolete_files,
                "depends_on": [],
                "est_gib": round(all_bytes / (1024**3), 4),
                "priority": item["priority"],
            })
        else:
            # Emit pairwise-disjoint camera subtask units (all videos/<cam>/**)
            for cam in sorted(cam_buckets.keys()):
                entries = cam_buckets[cam]
                c_gib = cam_bytes[cam] / (1024**3)
                sub_rel = f"{rel_path}/videos/{cam}"
                want_shards = split_mode == "file_shards" or (
                    split_mode == "auto" and c_gib >= shard_thresh
                )
                if want_shards:
                    shards = _shard_entries(entries, shard_target)
                    if len(shards) >= 2:
                        total_s = len(shards)
                        for idx, (sh_files, sh_gib) in enumerate(shards):
                            key = f"{sub_rel}#shard_{idx:02d}_of_{total_s:02d}"
                            done_key = key + version_tag
                            subtask_done_keys.append(done_key)
                            ig = [f for f in sh_files if f in changed_strong_hashes]
                            units.append({
                                "kind": "subtask",
                                "sealed": True,
                                "camera": cam,
                                "dataset_rel": rel_path,
                                "nas_rel": item["nas_rel"],
                                "source": item["source"],
                                "robot_config": item["robot_config"],
                                "F": F,
                                "seal_sha256": seal_sha256,
                                "seal_path": seal_path,
                                "key": key,
                                "done_key": done_key,
                                "src": nas_dir,
                                "remote_rel": rel_path,
                                "files_from": sh_files,
                                "ignore_times_files": ig,
                                "depends_on": [],
                                "est_gib": round(sh_gib, 4),
                                "priority": item["priority"],
                            })
                        continue

                cam_files = [e[0] for e in entries]
                done_key = sub_rel + version_tag
                subtask_done_keys.append(done_key)
                ig = [f for f in cam_files if f in changed_strong_hashes]
                units.append({
                    "kind": "subtask",
                    "sealed": True,
                    "camera": cam,
                    "dataset_rel": rel_path,
                    "nas_rel": item["nas_rel"],
                    "source": item["source"],
                    "robot_config": item["robot_config"],
                    "F": F,
                    "seal_sha256": seal_sha256,
                    "seal_path": seal_path,
                    "key": sub_rel,
                    "done_key": done_key,
                    "src": nas_dir,
                    "remote_rel": rel_path,
                    "files_from": cam_files,
                    "ignore_times_files": ig,
                    "depends_on": [],
                    "est_gib": round(c_gib, 4),
                    "priority": item["priority"],
                })

            # Emit disjoint finalize unit: meta/**, data/**, root side files, and .dataset_seal.json (NEVER videos/**!)
            fin_files = [e[0] for e in finalize_entries]
            fin_files.append(SEAL_FILENAME)
            fin_ig = [f for f in fin_files if f in changed_strong_hashes or f == SEAL_FILENAME]
            fin_key = f"{rel_path}#finalize"
            units.append({
                "kind": "finalize",
                "sealed": True,
                "dataset_rel": rel_path,
                "nas_rel": item["nas_rel"],
                "source": item["source"],
                "robot_config": item["robot_config"],
                "F": F,
                "seal_sha256": seal_sha256,
                "seal_path": seal_path,
                "file_count": total_file_count,
                "key": fin_key,
                "done_key": fin_key + version_tag,
                "src": nas_dir,
                "remote_rel": rel_path,
                "files_from": fin_files,
                "ignore_times_files": fin_ig,
                "strong_hashes": dict(changed_strong_hashes),
                "obsolete_files": obsolete_files,
                "depends_on": subtask_done_keys,
                "est_gib": round(finalize_bytes / (1024**3), 4),
                "priority": item["priority"],
            })

        self._plan_cache[cache_key] = units
        return [dict(u) for u in units]

    def _plan_legacy_unsealed_dataset(self, item: Dict[str, Any], nas_dir: Path) -> List[Dict[str, Any]]:
        """Legacy fallback strictly for unsealed datasets without `.dataset_seal.json`."""
        rel_path = item["rel_path"]
        est_gib = item["est_gib"]
        if est_gib <= 0.0:
            est_gib = _estimate_dir_bytes_legacy(nas_dir) / (1024**3)
        rel_files: List[str] = []
        for cur, _, files in os.walk(nas_dir):
            cur_p = Path(cur)
            for fn in sorted(files):
                fp = cur_p / fn
                if fp.is_symlink():
                    continue
                if fn in _FORBIDDEN_EXACT_NAMES or fn.endswith(_FORBIDDEN_SUFFIXES) or _RSYNC_TEMP_RE.match(fn):
                    continue
                rel_files.append(fp.relative_to(nas_dir).as_posix())
        rel_files.sort()
        return [{
            "kind": "whole",
            "sealed": False,
            "dataset_rel": rel_path,
            "nas_rel": item["nas_rel"],
            "source": item["source"],
            "robot_config": item["robot_config"],
            "F": None,
            "seal_sha256": None,
            "seal_path": None,
            "file_count": len(rel_files),
            "key": rel_path,
            "done_key": rel_path,
            "src": nas_dir,
            "remote_rel": rel_path,
            "files_from": rel_files,
            "ignore_times_files": [],
            "strong_hashes": {},
            "obsolete_files": [],
            "depends_on": [],
            "est_gib": round(est_gib, 4),
            "priority": item["priority"],
        }]


def build_hardened_rsync_cmd(
    *,
    src: Path,
    dest_spec: str,
    cfg: Dict[str, Any],
    ssh_str: Optional[str],
    ignore_times: bool = False,
    dry_run: bool = False,
) -> List[str]:
    """Build hardened rsync command with fixed safety flags (regular relative files via stdin --from0)."""
    cmd: List[str] = []
    if cfg.get("use_ionice", True) and shutil.which("ionice"):
        cmd.extend(["ionice", "-c2", "-n4"])

    cmd.extend([
        "rsync",
        "-t",
        "--from0",
        "--files-from=-",
        "--no-implied-dirs",
        "--no-perms",
        "--no-owner",
        "--no-group",
        "--omit-dir-times",
        "--partial-dir=.rsync-partial",
        "--human-readable",
        "--stats",
        "--timeout=300",
    ])
    if ignore_times:
        cmd.append("--ignore-times")
    if ssh_str:
        cmd.extend(["-e", ssh_str])
    bwlimit = cfg.get("bwlimit_kbps")
    if bwlimit:
        cmd.append(f"--bwlimit={bwlimit}")
    if dry_run:
        cmd.append("--dry-run")

    cmd.extend([str(src).rstrip("/") + "/", dest_spec])
    return cmd


def _exec_rsync_batch(
    *,
    unit_key: str,
    src: Path,
    dest_spec: str,
    rel_files: Sequence[str],
    cfg: Dict[str, Any],
    ssh_str: Optional[str],
    use_mux: bool,
    ignore_times: bool,
    dry_run: bool,
    rsync_cmd_observer: Optional[Callable[[List[str], List[str]], None]] = None,
) -> Tuple[bool, str, int, float]:
    if not rel_files:
        return True, "empty_batch", 0, 0.0

    validated = [validate_rel_posix_file(rf) for rf in rel_files]
    payload = b"\0".join(rf.encode("utf-8") for rf in validated)
    cmd = build_hardened_rsync_cmd(
        src=src,
        dest_spec=dest_spec,
        cfg=cfg,
        ssh_str=ssh_str,
        ignore_times=ignore_times,
        dry_run=dry_run,
    )
    if rsync_cmd_observer is not None:
        rsync_cmd_observer(list(cmd), list(validated))

    is_local = str(cfg.get("transport") or "ssh") == "local"
    retries = max(1, int(cfg.get("retries", 12)))
    last_err = ""
    for attempt in range(1, retries + 1):
        if FAST_STOP:
            return False, "fast_stop_requested", 0, 0.0
        if not is_local and ssh_refused_remaining() > 0:
            return False, "ssh circuit-breaker active (Connection refused cooldown)", 0, 0.0
        if not is_local and not use_mux:
            pace_new_ssh_handshake()

        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        with ACTIVE_PROCS_LOCK:
            ACTIVE_PROCS.add(proc)
        try:
            stdout_b, stderr_b = proc.communicate(input=payload)
        finally:
            with ACTIVE_PROCS_LOCK:
                ACTIVE_PROCS.discard(proc)

        stdout = stdout_b.decode("utf-8", "replace")
        stderr = stderr_b.decode("utf-8", "replace")
        if proc.returncode == 0:
            summary, xfer_bytes, rate_bps = parse_rsync_stats(stdout)
            return True, summary, xfer_bytes, rate_bps

        lines = (stderr + "\n" + stdout).strip().splitlines()
        last_err = " | ".join(lines[-3:]) if lines else f"rc={proc.returncode}"
        print(f"[RSYNC-RETRY {attempt}/{retries}] {unit_key}: {last_err}", flush=True)
        if not is_local and "Connection refused" in last_err:
            note_ssh_refused(last_err)
            break
        if FAST_STOP or attempt >= retries:
            break
        time.sleep(min(10 * attempt, 45))
    return False, last_err, 0, 0.0


def run_transfer_unit(
    unit: Dict[str, Any],
    cfg: Dict[str, Any],
    ssh_str: str,
    ssh_mux_str: str,
    target_ops: ClusterTargetOps,
    dry_run: bool,
) -> Tuple[bool, float, str, int, float, Optional[Dict[str, Any]]]:
    """Execute one transfer unit (pre-perm -> rsync -> post-perm -> optional obsolete cleanup & verify)."""
    t0 = time.monotonic()
    src: Path = Path(unit["src"])
    if not src.is_dir():
        return False, 0.0, f"Source directory missing: {src}", 0, 0.0, None
    if not target_ops.is_local and ssh_refused_remaining() > 0:
        return False, 0.0, "ssh circuit-breaker active (Connection refused cooldown)", 0, 0.0, None

    files_from: List[str] = list(unit.get("files_from") or [])
    ignore_times_set: Set[str] = set(unit.get("ignore_times_files") or [])
    rel_dirs = _collect_parent_dirs(files_from)
    remote_rel = str(unit["remote_rel"]).strip("/")

    # 1. Pre-transfer targeted permission governance (creates missing own subdirs, fixes own 000 files)
    try:
        target_ops.govern_permissions(
            rel_path=remote_rel,
            rel_dirs=rel_dirs,
            rel_files=files_from,
            phase="pre",
        )
    except Exception as exc:
        return False, time.monotonic() - t0, f"pre_permission_governance failed: {exc}", 0, 0.0, None

    # 2. Run rsync in hardened mode (separate --ignore-times pass for changed strong-hash files)
    use_mux = float(unit.get("est_gib", 0.0)) < 10.0
    chosen_ssh_str: Optional[str] = None if target_ops.is_local else (ssh_mux_str if use_mux else ssh_str)
    dest_root = str(cfg["dest_root"]).rstrip("/")
    dest_spec = (
        f"{dest_root}/{remote_rel}/"
        if target_ops.is_local
        else f"{cfg['dest_host']}:{dest_root}/{remote_rel}/"
    )

    normal_files = [f for f in files_from if f not in ignore_times_set]
    force_files = [f for f in files_from if f in ignore_times_set]

    total_xfer = 0
    last_rate = 0.0
    summaries: List[str] = []

    if normal_files:
        ok, summary, xb, rb = _exec_rsync_batch(
            unit_key=unit["key"],
            src=src,
            dest_spec=dest_spec,
            rel_files=normal_files,
            cfg=cfg,
            ssh_str=chosen_ssh_str,
            use_mux=use_mux,
            ignore_times=False,
            dry_run=dry_run,
            rsync_cmd_observer=target_ops.rsync_cmd_observer,
        )
        if not ok:
            return False, time.monotonic() - t0, summary, total_xfer, last_rate, None
        total_xfer += xb
        last_rate = rb
        summaries.append(summary)

    if force_files:
        ok, summary, xb, rb = _exec_rsync_batch(
            unit_key=f"{unit['key']}[ignore-times]",
            src=src,
            dest_spec=dest_spec,
            rel_files=force_files,
            cfg=cfg,
            ssh_str=chosen_ssh_str,
            use_mux=True,  # changed strong-hash pass uses fast mux / single stream
            ignore_times=True,
            dry_run=dry_run,
            rsync_cmd_observer=target_ops.rsync_cmd_observer,
        )
        if not ok:
            return False, time.monotonic() - t0, summary, total_xfer, last_rate, None
        total_xfer += xb
        last_rate = rb
        summaries.append(f"ignore-times({len(force_files)}): {summary}")

    # 3. Post-transfer targeted permission governance (upload-account owned objects only)
    try:
        target_ops.govern_permissions(
            rel_path=remote_rel,
            rel_dirs=rel_dirs,
            rel_files=files_from,
            phase="post",
        )
    except Exception as exc:
        return False, time.monotonic() - t0, f"post_permission_governance failed: {exc}", total_xfer, last_rate, None

    # 4. If finalize unit of a sealed dataset: clean known obsolete files, then run cluster verify.py
    verify_report: Optional[Dict[str, Any]] = None
    if unit["kind"] == "finalize" and unit.get("sealed") and not dry_run:
        obsolete = list(unit.get("obsolete_files") or [])
        if obsolete:
            try:
                removed = target_ops.remove_obsolete_files(rel_path=remote_rel, obsolete_files=obsolete)
                if removed:
                    summaries.append(f"removed_obsolete={removed}")
            except Exception as exc:
                return False, time.monotonic() - t0, f"remove_obsolete_files failed: {exc}", total_xfer, last_rate, None

        v_ok, verify_report, v_msg = target_ops.verify_cluster_dataset(
            rel_path=remote_rel,
            seal_path=Path(unit["seal_path"]),
            expected_F=str(unit["F"]),
            expected_seal_sha256=str(unit["seal_sha256"]),
            strong_hashes=dict(unit.get("strong_hashes") or {}),
        )
        if not v_ok:
            return False, time.monotonic() - t0, v_msg, total_xfer, last_rate, verify_report

        # Double-check verify report matches expected seal identity & file count
        if (
            verify_report.get("actual_seal_sha256") != unit["seal_sha256"]
            or verify_report.get("actual_seal_F") != unit["F"]
            or int(verify_report.get("checked_files", -1)) != int(unit["file_count"])
        ):
            return (
                False,
                time.monotonic() - t0,
                f"verify report identity mismatch: report={verify_report}",
                total_xfer,
                last_rate,
                verify_report,
            )
        summaries.append(f"verified({unit['file_count']} files)")

    return True, time.monotonic() - t0, "; ".join(summaries) or "ok", total_xfer, last_rate, verify_report


def select_next_units(ready_units: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    """Priority-first selection; within same priority run finalize first, then interleave big+small."""
    if not ready_units or limit <= 0:
        return []
    by_prio: Dict[int, List[Dict[str, Any]]] = {}
    for u in ready_units:
        by_prio.setdefault(int(u["priority"]), []).append(u)

    ordered: List[Dict[str, Any]] = []
    for prio in sorted(by_prio.keys()):
        grp = by_prio[prio]
        fins = sorted([u for u in grp if u["kind"] == "finalize"], key=lambda u: u["key"])
        others = [u for u in grp if u["kind"] != "finalize"]
        big = sorted([u for u in others if u["est_gib"] >= 35.0], key=lambda u: (-u["est_gib"], u["key"]))
        small = sorted([u for u in others if u["est_gib"] < 35.0], key=lambda u: (u["est_gib"], u["key"]))
        ordered.extend(fins)
        bi = si = 0
        while bi < len(big) or si < len(small):
            if bi < len(big):
                ordered.append(big[bi])
                bi += 1
            for _ in range(2):
                if si < len(small):
                    ordered.append(small[si])
                    si += 1
        if len(ordered) >= limit:
            break
    return ordered[:limit]


def run_preflight(cfg: Dict[str, Any], queues_dir: Path, state_dir: Path, run_bench: bool) -> int:
    print("=== NAS CLUSTER UPLOADER PREFLIGHT (WP4 HARDENED) ===", flush=True)
    print(f"Host       : {os.uname().nodename} ({os.uname().sysname} {os.uname().release})")
    print(f"Python     : {sys.version.split()[0]}")
    print(f"NAS Root   : {cfg['nas_root']} (exists={Path(cfg['nas_root']).is_dir()})")
    print(f"Target     : {cfg['dest_host']}:{cfg['dest_root']} (port={cfg.get('dest_port')}, transport={cfg.get('transport')})")
    print(f"Verify As  : {resolve_verify_host(cfg)} ({cfg.get('verify_python')} {cfg.get('deployed_verify_py')})")
    print(f"Perms      : dir_mode={cfg.get('dir_mode')} file_mode={cfg.get('file_mode')}")
    print(f"Tools      : rsync={shutil.which('rsync')}, ssh={shutil.which('ssh')}, ionice={shutil.which('ionice')}")

    net_dir = Path("/sys/class/net")
    if net_dir.is_dir():
        nics = []
        for nic in sorted(net_dir.iterdir()):
            if nic.name == "lo":
                continue
            state_p = nic / "operstate"
            speed_p = nic / "speed"
            state = state_p.read_text().strip() if state_p.is_file() else "?"
            if state != "up":
                continue
            speed = "?"
            with suppress(OSError):
                speed = f"{speed_p.read_text().strip()} Mbps"
            nics.append(f"{nic.name}({state}, {speed})")
        print(f"Active NICs: {', '.join(nics) or 'none detected'}")

    if str(cfg.get("transport") or "ssh") == "ssh":
        cipher = detect_ssh_cipher()
        ssh_cmd = build_ssh_cmd(cfg, cipher)
        print(f"SSH Cipher : {cipher or 'default'}")
        chk = subprocess.run(
            ssh_cmd + [str(cfg["dest_host"]), f'test -d {shlex.quote(str(cfg["dest_root"]))} && echo SSH_AND_DEST_OK'],
            text=True,
            capture_output=True,
        )
        if chk.returncode != 0 or "SSH_AND_DEST_OK" not in chk.stdout:
            print(f"[FAIL] Passwordless SSH to {cfg['dest_host']} failed!")
            print(f"  stderr: {(chk.stderr or chk.stdout).strip()}")
            return 1
        print("[OK] Passwordless SSH & remote destination directory verified!")

        verify_ssh_cmd = build_ssh_cmd(cfg, cipher, for_verify=True)
        v_host = resolve_verify_host(cfg)
        v_py = str(cfg.get("verify_python") or "python3")
        v_script = str(cfg.get("deployed_verify_py") or DEFAULT_VERIFY_SCRIPT)
        v_chk = subprocess.run(
            verify_ssh_cmd + [v_host, f"{shlex.quote(v_py)} {shlex.quote(v_script)} --help >/dev/null && echo VERIFY_OK"],
            text=True,
            capture_output=True,
        )
        if v_chk.returncode != 0 or "VERIFY_OK" not in v_chk.stdout:
            print(f"[WARN] Deployed verify.py check failed on {v_host}:{v_script}: {(v_chk.stderr or v_chk.stdout).strip()}")
        else:
            print(f"[OK] Deployed cluster verifier reachable on {v_host}:{v_script}")

    done_units_p = state_dir / "done_units.txt"
    done_ds_p = state_dir / "done_datasets.txt"
    items = load_queues(queues_dir, cfg, done_units_p, done_ds_p, state_dir, dry_run=True)
    print(f"Queued pending datasets across queues/*.json: {len(items)} (verified receipts: {count_verified_receipts(state_dir)})")

    if run_bench and str(cfg.get("transport") or "ssh") == "ssh":
        cipher = detect_ssh_cipher()
        ssh_cmd = build_ssh_cmd(cfg, cipher)
        print("\n=== QUICK UPLOAD SPEED BENCHMARK (64 MiB x 1 vs 4 streams) ===", flush=True)
        blob = Path(f"/tmp/nas_cluster_bench_{os.getpid()}.bin")
        try:
            with blob.open("wb") as fp:
                for _ in range(64):
                    fp.write(os.urandom(1024 * 1024))
            ssh_str = " ".join(shlex.quote(c) for c in ssh_cmd)
            remote_tmp = f"/tmp/nas_cluster_bench_{os.getpid()}"
            subprocess.run(ssh_cmd + [str(cfg["dest_host"]), f"mkdir -p {remote_tmp}"], check=True)

            def _send_one(idx: int) -> float:
                t0 = time.monotonic()
                subprocess.run(
                    ["rsync", "-t", "-e", ssh_str, str(blob), f"{cfg['dest_host']}:{remote_tmp}/b{idx}.bin"],
                    check=True,
                    capture_output=True,
                )
                return time.monotonic() - t0

            el1 = _send_one(0)
            print(f"  1 stream : 64 MiB in {el1:.2f}s -> {64.0 / max(el1, 0.01):.1f} MiB/s", flush=True)
            t4 = time.monotonic()
            with ThreadPoolExecutor(max_workers=4) as pool:
                list(pool.map(_send_one, [1, 2, 3, 4]))
            el4 = time.monotonic() - t4
            print(f"  4 streams: 256 MiB in {el4:.2f}s -> {256.0 / max(el4, 0.01):.1f} MiB/s aggregate", flush=True)
            subprocess.run(ssh_cmd + [str(cfg["dest_host"]), f"rm -rf {remote_tmp}"], check=False)
        finally:
            with suppress(OSError):
                blob.unlink()

    print("=== PREFLIGHT COMPLETE ===", flush=True)
    return 0


def run_uploader_loop(
    *,
    cfg: Dict[str, Any],
    config_path: Path,
    queues_dir: Path,
    state_dir: Path,
    lock_path: Path,
    once: bool = False,
    dry_run: bool = False,
    nas_root_override: Optional[str] = None,
    workers_override: Optional[int] = None,
    effective_uid: Optional[int] = None,
    rsync_cmd_observer: Optional[Callable[[List[str], List[str]], None]] = None,
    before_write_verified_hook: Optional[Callable[[Dict[str, Any]], None]] = None,
) -> Dict[str, Any]:
    """Run the hardened uploader loop (used by both daemon CLI and in-process integration tests)."""
    global STOP, FAST_STOP

    lock_fd: Optional[int] = None
    if not dry_run:
        ensure_shared_dir(lock_path.parent)
        # Open O_CREAT | O_RDWR (NEVER truncate before flock!)
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            os.ftruncate(lock_fd, 0)
            os.lseek(lock_fd, 0, os.SEEK_SET)
            os.write(lock_fd, f"{os.getpid()}\n".encode("utf-8"))
        except OSError as exc:
            with suppress(OSError):
                os.close(lock_fd)
            raise RuntimeError(
                f"Another nas_cluster_uploader.py instance (or maintenance window) already holds {lock_path}: {exc}"
            ) from exc

    try:
        ensure_shared_dir(queues_dir)
        ensure_shared_dir(state_dir)
        ensure_shared_dir(verified_dir_path(state_dir))

        done_units_path = state_dir / "done_units.txt"
        done_datasets_path = state_dir / "done_datasets.txt"
        done_jsonl_path = state_dir / "done_datasets.jsonl"
        status_path = state_dir / "status.json"

        is_local = str(cfg.get("transport") or "ssh") == "local"
        cipher = None if is_local else detect_ssh_cipher()
        ssh_cmd = [] if is_local else build_ssh_cmd(cfg, cipher)
        ssh_mux_cmd = [] if is_local else build_ssh_cmd(cfg, cipher, mux_path=MUX_CONTROL_PATH)
        verify_ssh_cmd = [] if is_local else build_ssh_cmd(cfg, cipher, for_verify=True)
        ssh_str = " ".join(shlex.quote(c) for c in ssh_cmd)
        ssh_mux_str = " ".join(shlex.quote(c) for c in ssh_mux_cmd)

        target_ops = ClusterTargetOps(
            cfg=cfg,
            ssh_cmd=ssh_cmd,
            ssh_mux_cmd=ssh_mux_cmd,
            verify_ssh_cmd=verify_ssh_cmd,
            dry_run=dry_run,
            effective_uid=effective_uid,
            rsync_cmd_observer=rsync_cmd_observer,
        )
        planner = UnitPlanner(Path(cfg["nas_root"]), cfg, state_dir=state_dir)

        started_at = now_iso()
        total_bytes_session = 0
        recent_failures: List[Dict[str, Any]] = []
        cooldown_until: Dict[str, float] = {}
        in_flight_keys: Set[str] = set()
        running: Dict[Future[Tuple[bool, float, str, int, float, Optional[Dict[str, Any]]]], Dict[str, Any]] = {}
        verified_in_session: List[str] = []

        if dry_run:
            items = load_queues(queues_dir, cfg, done_units_path, done_datasets_path, state_dir, dry_run=True)
            done_units = read_lines_set(done_units_path)
            all_units: List[Dict[str, Any]] = []
            for it in sorted(items, key=lambda x: (x["priority"], x["rel_path"])):
                for u in planner.plan_dataset(it):
                    if u["kind"] == "finalize" and u.get("sealed"):
                        all_units.append(u)
                    elif u["done_key"] not in done_units:
                        all_units.append(u)
            print(f"[DRY-RUN] {len(items)} pending dataset(s) expanded into {len(all_units)} unit(s):", flush=True)
            for i, u in enumerate(all_units, 1):
                extra = f" ({len(u['files_from'])} files)" if u.get("files_from") is not None else ""
                print(
                    f"  {i:3d}. prio={u['priority']:2d} [{u['kind']:8s}] ~{u['est_gib']:6.2f} GiB  "
                    f"{u['key']}{extra}  [src={u['source']}]",
                    flush=True,
                )
            return {"dry_run": True, "pending_datasets": len(items), "planned_units": len(all_units)}

        max_pool_workers = max(16, int(cfg.get("workers", 5)))
        last_cfg_mtime = config_path.stat().st_mtime if config_path.is_file() else 0.0
        dest_host = str(cfg["dest_host"])
        dest_root = str(cfg["dest_root"]).rstrip("/")
        train_user = resolve_train_user(cfg)

        with ThreadPoolExecutor(max_workers=max_pool_workers) as pool:
            while True:
                if config_path.is_file():
                    m = config_path.stat().st_mtime
                    if m != last_cfg_mtime:
                        with suppress(Exception):
                            new_cfg = load_config(config_path)
                            if nas_root_override:
                                new_cfg["nas_root"] = nas_root_override
                            if workers_override is not None:
                                new_cfg["workers"] = workers_override
                            if is_local:
                                new_cfg["transport"] = "local"
                            cfg = new_cfg
                            planner.cfg = cfg
                            target_ops.cfg = cfg
                            dest_host = str(cfg["dest_host"])
                            dest_root = str(cfg["dest_root"]).rstrip("/")
                            train_user = resolve_train_user(cfg)
                            if not is_local:
                                ssh_cmd = build_ssh_cmd(cfg, cipher)
                                ssh_mux_cmd = build_ssh_cmd(cfg, cipher, mux_path=MUX_CONTROL_PATH)
                                verify_ssh_cmd = build_ssh_cmd(cfg, cipher, for_verify=True)
                                ssh_str = " ".join(shlex.quote(c) for c in ssh_cmd)
                                ssh_mux_str = " ".join(shlex.quote(c) for c in ssh_mux_cmd)
                                target_ops.ssh_cmd = ssh_cmd
                                target_ops.ssh_mux_cmd = ssh_mux_cmd
                                target_ops.verify_ssh_cmd = verify_ssh_cmd
                            last_cfg_mtime = m

                items = load_queues(queues_dir, cfg, done_units_path, done_datasets_path, state_dir, dry_run=False)
                done_units = read_lines_set(done_units_path)
                now_mono = time.monotonic()

                ready_units: List[Dict[str, Any]] = []
                waiting_finalize_count = 0
                for it in items:
                    try:
                        planned = planner.plan_dataset(it)
                    except Exception as exc:
                        recent_failures.append({"time": now_iso(), "key": it["rel_path"], "error": str(exc)})
                        continue
                    for u in planned:
                        dkey = u["done_key"]
                        if dkey in in_flight_keys:
                            continue
                        # Critical crash-window guard: for sealed finalize units, NEVER skip based
                        # on done_units.txt if the verified receipt is missing! Re-run re-entrantly.
                        if u["kind"] == "finalize" and u.get("sealed"):
                            if is_dataset_verified(
                                state_dir,
                                dest_host=dest_host,
                                dest_root=dest_root,
                                rel_path=u["dataset_rel"],
                                train_user=train_user,
                                F=str(u["F"]),
                                seal_sha256=str(u["seal_sha256"]),
                                verify_version=VERIFY_VERSION,
                            ):
                                continue
                        elif dkey in done_units:
                            continue

                        if cooldown_until.get(dkey, 0.0) > now_mono:
                            continue
                        deps = u.get("depends_on") or []
                        if deps and any(d not in done_units for d in deps):
                            waiting_finalize_count += 1
                            continue
                        ready_units.append(u)

                desired_workers = max(1, min(max_pool_workers, int(cfg.get("workers", 5))))
                refused_rem = 0.0 if is_local else ssh_refused_remaining()
                if not STOP and refused_rem <= 0:
                    slots = desired_workers - len(running)
                    if slots > 0 and ready_units:
                        to_start = select_next_units(ready_units, slots)
                        for u in to_start:
                            fut = pool.submit(
                                run_transfer_unit,
                                u,
                                dict(cfg),
                                ssh_str,
                                ssh_mux_str,
                                target_ops,
                                False,
                            )
                            running[fut] = u
                            in_flight_keys.add(u["done_key"])

                verified_total = count_verified_receipts(state_dir)
                status_obj = {
                    "started_at": started_at,
                    "updated_at": now_iso(),
                    "pid": os.getpid(),
                    "host": os.uname().nodename,
                    "state": (
                        "draining"
                        if STOP
                        else (
                            "ssh_backoff_waiting"
                            if (refused_rem > 0 and not running)
                            else ("uploading" if running else "idle_watching")
                        )
                    ),
                    "workers_limit": desired_workers,
                    "active_count": len(running),
                    "active_units": [
                        {
                            "key": u["key"],
                            "source": u["source"],
                            "priority": u["priority"],
                            "est_gib": u["est_gib"],
                            "F": u.get("F"),
                        }
                        for u in running.values()
                    ],
                    "queued_ready_units": max(
                        0, len(ready_units) - len([u for u in ready_units if u["done_key"] in in_flight_keys])
                    ),
                    "waiting_finalize_datasets": waiting_finalize_count,
                    "pending_datasets": len(items),
                    "completed_datasets_total": verified_total,
                    "verified_datasets_total": verified_total,
                    "session_gib_sent": round(total_bytes_session / (1024**3), 2),
                    "recent_failures": recent_failures[-10:],
                }
                atomic_write_json(status_path, status_obj)

                if not running:
                    if STOP or once:
                        break
                    poll_s = max(2, int(cfg.get("poll_seconds", 10)))
                    for _ in range(poll_s):
                        if STOP:
                            break
                        time.sleep(1)
                    continue

                done_futs, _ = wait(
                    list(running.keys()),
                    timeout=max(2, int(cfg.get("poll_seconds", 10))),
                    return_when=FIRST_COMPLETED,
                )
                for fut in done_futs:
                    u = running.pop(fut)
                    in_flight_keys.discard(u["done_key"])
                    try:
                        ok, elapsed, info, xfer_bytes, _rate_bps, _vrep = fut.result()
                    except Exception as exc:
                        ok, elapsed, info, xfer_bytes, _rate_bps, _vrep = (
                            False,
                            0.0,
                            f"worker exception: {exc}",
                            0,
                            0.0,
                            None,
                        )
                    total_bytes_session += xfer_bytes
                    if ok:
                        print(
                            f"[OK]   ({elapsed:7.1f}s) prio={u['priority']} [{u['kind']}] {u['key']}  [{info}]",
                            flush=True,
                        )
                        if u["kind"] == "subtask":
                            append_unique_line(done_units_path, u["done_key"])
                        elif u.get("sealed"):
                            # Test hook for injecting crashes right between verify pass and receipt write
                            if before_write_verified_hook is not None:
                                before_write_verified_hook(u)
                            write_verified_receipt(
                                state_dir,
                                dest_host=dest_host,
                                dest_root=dest_root,
                                rel_path=u["dataset_rel"],
                                nas_rel=u["nas_rel"],
                                train_user=train_user,
                                F=str(u["F"]),
                                seal_sha256=str(u["seal_sha256"]),
                                file_count=int(u["file_count"]),
                                source_seal_path=Path(u["seal_path"]),
                                verify_version=VERIFY_VERSION,
                            )
                            append_unique_line(done_units_path, u["done_key"])
                            append_jsonl(
                                done_jsonl_path,
                                {
                                    "rel_path": u["dataset_rel"],
                                    "nas_rel": u["nas_rel"],
                                    "F": u["F"],
                                    "seal_sha256": u["seal_sha256"],
                                    "source": u["source"],
                                    "robot_config": u["robot_config"],
                                    "finished_at": now_iso(),
                                    "elapsed_s": round(elapsed, 1),
                                    "info": info,
                                },
                            )
                            verified_in_session.append(u["dataset_rel"])
                            print(
                                f"[DATASET-VERIFIED] {u['dataset_rel']} F={str(u['F'])[:12]} -> "
                                f"state/verified/{safe_dataset_key(u['dataset_rel'])}.json",
                                flush=True,
                            )
                        else:
                            append_unique_line(done_units_path, u["done_key"])
                            append_unique_line(done_datasets_path, u["dataset_rel"])
                    else:
                        print(
                            f"[FAIL] ({elapsed:7.1f}s) prio={u['priority']} [{u['kind']}] {u['key']}  [{info}]",
                            flush=True,
                        )
                        cooldown_until[u["done_key"]] = time.monotonic() + 120.0
                        recent_failures.append({"time": now_iso(), "key": u["key"], "error": info})

        verified_total = count_verified_receipts(state_dir)
        atomic_write_json(
            status_path,
            {
                "started_at": started_at,
                "updated_at": now_iso(),
                "pid": os.getpid(),
                "host": os.uname().nodename,
                "state": "stopped",
                "active_count": 0,
                "active_units": [],
                "completed_datasets_total": verified_total,
                "verified_datasets_total": verified_total,
                "session_gib_sent": round(total_bytes_session / (1024**3), 2),
                "recent_failures": recent_failures[-10:],
            },
        )
        return {
            "verified": verified_in_session,
            "failures": recent_failures,
            "verified_total": verified_total,
            "session_bytes": total_bytes_session,
        }
    finally:
        if lock_fd is not None:
            with suppress(OSError):
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            with suppress(OSError):
                os.close(lock_fd)


def _build_check_release_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="nas_cluster_uploader.py check-release-verified",
        description="Verify all (rel_path, F, seal_sha256) entries in a release manifest have valid verified receipts.",
    )
    ap.add_argument("--release-manifest", type=Path, required=True, help="Path to release manifest JSON")
    ap.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR, help="Uploader state directory")
    ap.add_argument("--config", type=Path, default=None, help="Optional config.json to bind dest_host/dest_root/train_user")
    ap.add_argument("--dest-host", default=None, help="Expected dest_host binding")
    ap.add_argument("--dest-root", default=None, help="Expected dest_root binding")
    ap.add_argument("--train-user", default=None, help="Expected train_user binding")
    ap.add_argument("--json", action="store_true", help="Emit structured JSON report")
    return ap


def _build_daemon_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="nas_cluster_uploader.py",
        description=(
            "Hardened NAS-to-Cluster parallel rsync daemon (pure Python 3.8+ stdlib). "
            "Subcommand also supported: `nas_cluster_uploader.py check-release-verified --release-manifest <json>`."
        ),
    )
    ap.add_argument("--config", default=str(DEFAULT_CONFIG_PATH), help="Path to config.json")
    ap.add_argument("--queues-dir", default=str(DEFAULT_QUEUES_DIR), help="Directory containing *.json drop-in queues")
    ap.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR), help="Directory for verified/status/done_units")
    ap.add_argument(
        "--lock-file",
        default=None,
        help="Single-instance flock file (default: <state-dir>/uploader.lock)",
    )
    ap.add_argument("--nas-root", default=None, help="Override nas_root from config.json")
    ap.add_argument("--workers", type=int, default=None, help="Override workers from config.json")
    ap.add_argument("--train-user", default=None, help="Override cluster training account for verify.py SSH")
    ap.add_argument("--verify-script", default=None, help="Override deployed cluster verify.py path")
    ap.add_argument("--dir-mode", default=None, help="Override target directory mode (e.g. 0755 or 0775)")
    ap.add_argument("--file-mode", default=None, help="Override target file mode (e.g. 0644 or 0664)")
    ap.add_argument(
        "--local-dest",
        default=None,
        help="Use local filesystem transport to this dest_root instead of SSH (for local integration testing)",
    )
    ap.add_argument("--preflight", action="store_true", help="Verify NIC, SSH, deployed verify.py, and queues then exit")
    ap.add_argument("--benchmark", action="store_true", help="Run 1-stream vs 4-stream speed benchmark during --preflight")
    ap.add_argument("--once", action="store_true", help="Process all currently queued items and exit")
    ap.add_argument("--dry-run", action="store_true", help="Plan and print rsync units without transferring data")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    global STOP, FAST_STOP

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "check-release-verified":
        cargs = _build_check_release_parser().parse_args(raw_argv[1:])
        dest_host = cargs.dest_host
        dest_root = cargs.dest_root
        train_user = cargs.train_user
        if cargs.config is not None:
            cfg = load_config(cargs.config)
            if dest_host is None:
                dest_host = str(cfg["dest_host"])
            if dest_root is None:
                dest_root = str(cfg["dest_root"])
            if train_user is None:
                train_user = resolve_train_user(cfg)
        try:
            report = check_release_verified(
                release_manifest_path=cargs.release_manifest,
                state_dir=cargs.state_dir,
                dest_host=dest_host,
                dest_root=dest_root,
                train_user=train_user,
            )
        except Exception as exc:
            if cargs.json:
                print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
            else:
                print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        if cargs.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            tag = "READY" if report["ok"] else "NOT-READY"
            reason_suffix = f" reason={report['reason']}" if report.get("reason") else ""
            print(
                f"[RELEASE-VERIFIED {tag}] verified={report['verified_count']}/{report['total']} "
                f"missing={report['missing_count']} mismatched={report['mismatched_count']}{reason_suffix}"
            )
        return 0 if report["ok"] else 1

    STOP = False
    FAST_STOP = False

    def _on_signal(signum: int, _frame: Any) -> None:
        global STOP, FAST_STOP
        if not STOP:
            STOP = True
            print(
                f"[STOP] Received signal {signum}; draining active transfers cleanly "
                "(send signal again for immediate partial-safe abort)...",
                flush=True,
            )
        else:
            FAST_STOP = True
            print(f"[FAST-STOP] Received second signal {signum}; terminating active rsyncs...", flush=True)
            with ACTIVE_PROCS_LOCK:
                for p in list(ACTIVE_PROCS):
                    with suppress(OSError):
                        p.terminate()

    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)

    args = _build_daemon_parser().parse_args(raw_argv)
    config_path = Path(args.config)
    queues_dir = Path(args.queues_dir)
    state_dir = Path(args.state_dir)

    cfg = load_config(config_path)
    if args.nas_root:
        cfg["nas_root"] = args.nas_root
    if args.workers is not None:
        cfg["workers"] = args.workers
    if args.train_user:
        cfg["train_user"] = args.train_user
    if args.verify_script:
        cfg["deployed_verify_py"] = args.verify_script
    if args.dir_mode:
        cfg["dir_mode"] = args.dir_mode
    if args.file_mode:
        cfg["file_mode"] = args.file_mode
    if args.local_dest:
        cfg["transport"] = "local"
        cfg["dest_host"] = "local"
        cfg["dest_root"] = str(Path(args.local_dest).resolve())

    if args.preflight or args.benchmark:
        return run_preflight(cfg, queues_dir, state_dir, run_bench=args.benchmark)

    lock_path = Path(args.lock_file or cfg.get("lock_file") or (state_dir / "uploader.lock"))
    try:
        res = run_uploader_loop(
            cfg=cfg,
            config_path=config_path,
            queues_dir=queues_dir,
            state_dir=state_dir,
            lock_path=lock_path,
            once=bool(args.once),
            dry_run=bool(args.dry_run),
            nas_root_override=args.nas_root,
            workers_override=args.workers,
        )
    except RuntimeError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.once and res.get("failures"):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

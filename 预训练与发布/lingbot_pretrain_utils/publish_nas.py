#!/usr/bin/env python3
"""Atomic NAS dataset publisher & controlled maintenance replacer (Contract C7-WP4).

Publishes a sealed, deep-inspected local LeRobot dataset into `<nas_root>/<nas_rel>`
without `.published/<F>` versions, publish symlinks, navigation repointing, or GC:

Standard new publish:
  1. Verify local frozen source `.dataset_seal.json` via `dataset_seal.py` -> (F, seal_sha256).
  2. Require matching `rdp inspect-lerobot --deep` gate (run live or validate supplied JSON report)
     with verdict in ("pass", "warn") (rejects fail/incomplete).
  3. Sync via NFSv3-safe rsync (`--no-p --no-g --no-o --chmod=ugo=rwX` + junk exclusions)
     into `<nas_root>/.incoming/<uniq>` on the same NAS export.
  4. Re-verify `.dataset_seal.json` in staging dir (sizes, hashes, F, seal_sha256).
  5. Single POSIX atomic `os.rename(staging_dir, target_dir)`.
  6. Idempotently write `(rel_path, nas_rel, F, seal_sha256)` into `.cluster_uploader/queues/`
     via atomic JSON replacement (unless `--no-enqueue`).

Existing target_dir handling:
  - Target exists with valid seal and identical `F` -> idempotent success (enqueues if needed).
  - Target exists with different `F` or invalid seal -> conflict exit (code 3) by default.
  - Explicit `--maintenance-replace`:
      1. Sync & verify new version into `.incoming/<safe_name>.new.<F8>`.
      2. Drain-check & acquire exclusive `flock` on the NAS uploader single-instance lock
         (NEVER trusts `status.json` `active_units=[]` alone!). Rejects with exit code 3
         while preserving staging if locked, undrained, or blocked by external readers.
      3. Under the maintenance lock, execute two-step same-filesystem rename using
         `.incoming/<safe_name>.old.<oldF8>` and `.incoming/<safe_name>.new.<newF8>`.
      4. Deterministic `recover_maintenance_swap()` handles crashes or ambiguous NFS responses:
         - target missing + complete `old` -> auto-restore `old`;
         - target already verified `new` -> idempotently run refresh hook, enqueue, remove `old`;
         - ambiguous state -> preserve all directories untouched and error loudly.

Pure Python 3.8+ standard library (plus sibling `dataset_seal.py`).
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager, suppress
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import uuid
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import dataset_seal  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_CONFLICT = 3

DEFAULT_QUEUE_FILENAME = "10_publish_nas.json"
DEFAULT_QUEUE_SOURCE = "publish_nas"
DEFAULT_INSPECT_ARCH = "lingbot_vla_v2"
DEFAULT_RDP_BIN_CANDIDATES = (
    "~/.local/opt/rdp-8601/.venv/bin/rdp",
    "~/.local/opt/rdp/.venv/bin/rdp",
    "/home/shawn/桌面/robot-data-platform/.venv/bin/rdp",
)
INCOMING_DIRNAME = ".incoming"
FORBIDDEN_TOP_SEGMENTS = frozenset({".incoming", ".published", ".cluster_uploader"})
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_HEX8_RE = re.compile(r"^[0-9a-f]{8}$")

RSYNC_JUNK_EXCLUDES: Tuple[str, ...] = (
    ".rsync-partial",
    ".rsync-partial/***",
    ".rdp-dl-verified.json",
    "*.swp",
    "*.part",
    "*.aria2",
    "*.incomplete",
    ".file-*.*",
)


class PublishError(RuntimeError):
    """Base error for publish_nas failures."""

    exit_code: int = EXIT_ERROR


class PublishConflictError(PublishError):
    """Raised when an existing target conflicts or maintenance lock/drain gate rejects swap."""

    exit_code: int = EXIT_CONFLICT


class MaintenanceRecoveryAmbiguousError(PublishError):
    """Raised when on-disk maintenance swap state is ambiguous; preserves all copies untouched."""

    exit_code: int = EXIT_ERROR

    def __init__(self, message: str, *, state: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(message)
        self.state = state or {}


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def safe_chmod(path: Path, mode: int) -> None:
    with suppress(OSError):
        os.chmod(path, mode)


def make_safe_name(rel: str) -> str:
    """Create a deterministic filesystem-safe stem from a relative POSIX path."""
    cleaned = rel.strip("/")
    return re.sub(r"[^A-Za-z0-9._-]+", "__", cleaned)


def validate_rel_path(rel: str, *, field_name: str, forbid_reserved_top: bool = False) -> str:
    """Validate a clean relative POSIX path with no traversal or forbidden prefixes."""
    if not isinstance(rel, str):
        raise PublishError(f"{field_name} must be a string, got {type(rel).__name__}")
    cleaned = rel.strip().strip("/")
    if not cleaned:
        raise PublishError(f"{field_name} must not be empty")
    if "\\" in cleaned or "\x00" in cleaned or "//" in cleaned:
        raise PublishError(f"Non-canonical {field_name}: {rel!r}")
    parts = cleaned.split("/")
    for part in parts:
        if part in ("", ".", ".."):
            raise PublishError(f"Invalid path segment in {field_name}: {rel!r}")
        if dataset_seal.is_forbidden_artifact_name(part):
            raise PublishError(f"Forbidden artifact segment in {field_name}: {rel!r}")
    if forbid_reserved_top and parts[0] in FORBIDDEN_TOP_SEGMENTS:
        raise PublishError(f"{field_name} must not start with reserved directory {parts[0]!r}: {rel!r}")
    return cleaned


def default_uploader_lock_path(nas_root: Path) -> Path:
    return Path(nas_root) / ".cluster_uploader" / "state" / "uploader.lock"


def default_uploader_status_path(nas_root: Path) -> Path:
    return Path(nas_root) / ".cluster_uploader" / "state" / "status.json"


def default_queue_file_path(nas_root: Path) -> Path:
    return Path(nas_root) / ".cluster_uploader" / "queues" / DEFAULT_QUEUE_FILENAME


def _resolve_rdp_bin(explicit: Optional[str]) -> str:
    if explicit:
        return explicit
    found = shutil.which("rdp")
    if found:
        return found
    for cand in DEFAULT_RDP_BIN_CANDIDATES:
        expanded = os.path.expanduser(cand)
        if os.path.isfile(expanded) and os.access(expanded, os.X_OK):
            return expanded
    raise PublishError(
        "Unable to locate 'rdp' CLI binary; pass --rdp-bin or supply a precomputed --deep-report JSON"
    )


def validate_deep_inspect_report(
    report: Any,
    *,
    source_dir: Path,
    source_F: str,
    source_total_episodes: Optional[int] = None,
    source_total_frames: Optional[int] = None,
) -> Dict[str, Any]:
    """Validate an `rdp inspect-lerobot --deep` JSON report against source_dir & source_F."""
    if not isinstance(report, dict):
        raise PublishError("Deep inspect report must be a JSON object")

    if report.get("deep") is not True:
        raise PublishError(f"Deep inspect report must have deep=true (got {report.get('deep')!r})")

    verdict = report.get("verdict")
    if verdict not in ("pass", "warn"):
        raise PublishError(
            f"Deep inspect gate blocked publish: verdict={verdict!r} (must be 'pass' or 'warn')"
        )

    coverage = report.get("coverage")
    if coverage == "incomplete":
        raise PublishError("Deep inspect gate blocked publish: coverage='incomplete'")

    incomplete_count = report.get("incomplete_count", 0)
    if isinstance(incomplete_count, int) and incomplete_count > 0:
        raise PublishError(f"Deep inspect gate blocked publish: incomplete_count={incomplete_count}")

    l1_fail_count = report.get("l1_fail_count", 0)
    if isinstance(l1_fail_count, int) and l1_fail_count > 0:
        raise PublishError(f"Deep inspect gate blocked publish: l1_fail_count={l1_fail_count}")

    # Verify binding to source_dir and/or F (at least one binding field must be present).
    report_dir_raw = report.get("directory")
    report_F_raw = report.get("F") or report.get("seal_F") or report.get("dataset_fingerprint")
    if report_dir_raw is None and report_F_raw is None:
        raise PublishError(
            "Deep inspect report must bind to source dataset via 'directory' and/or 'F'"
        )

    if report_dir_raw is not None:
        if not isinstance(report_dir_raw, str) or not report_dir_raw.strip():
            raise PublishError(f"Invalid 'directory' in deep inspect report: {report_dir_raw!r}")
        if Path(report_dir_raw).resolve() != Path(source_dir).resolve():
            raise PublishError(
                f"Deep inspect report directory mismatch: report={Path(report_dir_raw).resolve()} "
                f"vs source={Path(source_dir).resolve()}"
            )

    if report_F_raw is not None:
        if not isinstance(report_F_raw, str) or not _HEX64_RE.match(report_F_raw.lower()):
            raise PublishError(f"Invalid fingerprint F in deep inspect report: {report_F_raw!r}")
        if report_F_raw.lower() != source_F.lower():
            raise PublishError(
                f"Deep inspect report fingerprint F mismatch: report={report_F_raw} vs source={source_F}"
            )

    shallow = report.get("shallow")
    if isinstance(shallow, dict):
        sh_eps = shallow.get("total_episodes")
        sh_frames = shallow.get("total_frames")
        if source_total_episodes is not None and sh_eps is not None and int(sh_eps) != int(source_total_episodes):
            raise PublishError(
                f"Deep inspect report total_episodes mismatch: report={sh_eps} vs seal={source_total_episodes}"
            )
        if source_total_frames is not None and sh_frames is not None and int(sh_frames) != int(source_total_frames):
            raise PublishError(
                f"Deep inspect report total_frames mismatch: report={sh_frames} vs seal={source_total_frames}"
            )

    return {
        "verdict": verdict,
        "coverage": coverage,
        "arch": report.get("arch"),
        "directory": str(Path(source_dir).resolve()),
        "F": source_F,
    }


def run_deep_inspect_gate(
    source_dir: Path,
    *,
    source_F: str,
    source_total_episodes: int,
    source_total_frames: int,
    deep_report_path: Optional[Path] = None,
    rdp_bin: Optional[str] = None,
    inspect_arch: str = DEFAULT_INSPECT_ARCH,
) -> Dict[str, Any]:
    """Load and validate an explicit deep report JSON, or invoke `rdp inspect-lerobot --deep` live."""
    if deep_report_path is not None:
        rp = Path(deep_report_path)
        if not rp.is_file():
            raise PublishError(f"Deep inspect report file not found: {rp}")
        try:
            report = json.loads(rp.read_text(encoding="utf-8"))
        except Exception as exc:
            raise PublishError(f"Failed to parse deep inspect report {rp}: {exc}") from exc
        return validate_deep_inspect_report(
            report,
            source_dir=source_dir,
            source_F=source_F,
            source_total_episodes=source_total_episodes,
            source_total_frames=source_total_frames,
        )

    cli = _resolve_rdp_bin(rdp_bin)
    cmd = [cli, "inspect-lerobot", "--deep", "--arch", inspect_arch, str(Path(source_dir).resolve())]
    proc = subprocess.run(cmd, text=True, capture_output=True)
    stdout = (proc.stdout or "").strip()
    stderr = (proc.stderr or "").strip()
    if not stdout:
        raise PublishError(
            f"rdp inspect-lerobot --deep failed (rc={proc.returncode}): {stderr[:400]}"
        )
    try:
        report = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise PublishError(
            f"rdp inspect-lerobot --deep returned non-JSON output (rc={proc.returncode}): {exc}; stderr={stderr[:200]}"
        ) from exc
    if proc.returncode != 0:
        verdict = report.get("verdict") if isinstance(report, dict) else None
        raise PublishError(
            f"rdp inspect-lerobot --deep blocked publish (rc={proc.returncode}, verdict={verdict!r}): {stderr[:300]}"
        )
    return validate_deep_inspect_report(
        report,
        source_dir=source_dir,
        source_F=source_F,
        source_total_episodes=source_total_episodes,
        source_total_frames=source_total_frames,
    )


def build_nas_rsync_cmd(source_dir: Path, staging_dir: Path) -> List[str]:
    """Construct NFSv3-safe rsync command for syncing a frozen source into `.incoming/`."""
    cmd = [
        "rsync",
        "-rt",
        "--no-p",
        "--no-g",
        "--no-o",
        "--chmod=ugo=rwX",
        "--omit-dir-times",
        "--delete",
    ]
    for pattern in RSYNC_JUNK_EXCLUDES:
        cmd.append(f"--exclude={pattern}")
    cmd.extend([
        str(Path(source_dir)).rstrip("/") + "/",
        str(Path(staging_dir)).rstrip("/") + "/",
    ])
    return cmd


def sync_to_staging(source_dir: Path, staging_dir: Path) -> None:
    """Sync source_dir into staging_dir using NFSv3-safe rsync parameters."""
    staging_dir.mkdir(parents=True, exist_ok=True)
    cmd = build_nas_rsync_cmd(source_dir, staging_dir)
    proc = subprocess.run(cmd, text=True, capture_output=True)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise PublishError(f"rsync to staging failed (rc={proc.returncode}): {err[-500:]}")


def _verify_staged_matches_source(
    staging_dir: Path,
    *,
    expected_F: str,
    expected_seal_sha256: str,
    expected_file_count: int,
    workers: int = 1,
) -> Dict[str, Any]:
    try:
        staged_ver = dataset_seal.verify_dataset_seal(staging_dir, workers=workers)
    except dataset_seal.SealError as exc:
        raise PublishError(f"Staging seal verification failed in {staging_dir}: {exc}") from exc
    if staged_ver["F"] != expected_F:
        raise PublishError(
            f"Staging fingerprint F mismatch in {staging_dir}: expected={expected_F} actual={staged_ver['F']}"
        )
    if staged_ver["seal_sha256"] != expected_seal_sha256:
        raise PublishError(
            f"Staging seal_sha256 mismatch in {staging_dir}: "
            f"expected={expected_seal_sha256} actual={staged_ver['seal_sha256']}"
        )
    if staged_ver["file_count"] != expected_file_count:
        raise PublishError(
            f"Staging file_count mismatch in {staging_dir}: "
            f"expected={expected_file_count} actual={staged_ver['file_count']}"
        )
    return staged_ver


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    safe_chmod(path.parent, 0o777)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as fp:
            fp.write(json.dumps(obj, ensure_ascii=False, indent=2) + "\n")
            fp.flush()
            with suppress(OSError):
                os.fsync(fp.fileno())
        safe_chmod(tmp, 0o666)
        os.replace(tmp, path)
        safe_chmod(path, 0o666)
    except Exception:
        with suppress(OSError):
            tmp.unlink()
        raise


def _estimate_seal_gib(seal_path: Path) -> float:
    total_bytes = 0
    for entry in dataset_seal.iter_seal_files(seal_path):
        total_bytes += entry.size
    return round(total_bytes / (1024**3), 4)


def enqueue_dataset(
    *,
    queue_file: Path,
    rel_path: str,
    nas_rel: str,
    F: str,
    seal_sha256: str,
    queue_source: str = DEFAULT_QUEUE_SOURCE,
    robot_config: str = "",
    source_group: str = "",
    est_gib: float = 0.0,
    priority: int = 10,
    split_mode: str = "auto",
) -> Dict[str, Any]:
    """Idempotently upsert `(rel_path, nas_rel, F, seal_sha256)` into a drop-in queue JSON file."""
    norm_rel = validate_rel_path(rel_path, field_name="rel_path")
    norm_nas_rel = validate_rel_path(nas_rel, field_name="nas_rel", forbid_reserved_top=True)
    queue_file.parent.mkdir(parents=True, exist_ok=True)
    safe_chmod(queue_file.parent, 0o777)

    lock_path = queue_file.with_name(f".{queue_file.name}.lock")
    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        if queue_file.is_file():
            try:
                data = json.loads(queue_file.read_text(encoding="utf-8"))
            except Exception as exc:
                raise PublishError(f"Existing queue file {queue_file} is unreadable JSON: {exc}") from exc
            if not isinstance(data, dict):
                raise PublishError(f"Existing queue file {queue_file} must be a JSON object")
        else:
            data = {
                "source": queue_source,
                "updated_at": now_iso(),
                "default_priority": int(priority),
                "seed_done_units": [],
                "items": [],
            }

        items = data.get("items")
        if not isinstance(items, list):
            items = []
            data["items"] = items

        new_item = {
            "rel_path": norm_rel,
            "nas_rel": norm_nas_rel,
            "F": F,
            "seal_sha256": seal_sha256,
            "robot_config": robot_config,
            "source_group": source_group or queue_source,
            "est_gib": round(float(est_gib), 4),
            "priority": int(priority),
            "split_mode": split_mode,
        }

        matched_idx: Optional[int] = None
        for idx, existing in enumerate(items):
            if not isinstance(existing, dict):
                continue
            if str(existing.get("rel_path") or "").strip().strip("/") == norm_rel:
                matched_idx = idx
                break

        if matched_idx is not None:
            ex = items[matched_idx]
            if (
                str(ex.get("nas_rel") or "").strip().strip("/") == norm_nas_rel
                and ex.get("F") == F
                and ex.get("seal_sha256") == seal_sha256
            ):
                return {"action": "already_enqueued", "queue_file": str(queue_file), "item": ex}
            items[matched_idx] = new_item
            action = "updated"
        else:
            items.append(new_item)
            action = "added"

        data["source"] = data.get("source") or queue_source
        data["updated_at"] = now_iso()
        _atomic_write_json(queue_file, data)
        return {"action": action, "queue_file": str(queue_file), "item": new_item}
    finally:
        with suppress(OSError):
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        with suppress(OSError):
            os.close(lock_fd)


def _check_uploader_status_drained(status_path: Path) -> None:
    """Verify uploader status.json (if present) does not report active or undrained units."""
    if not status_path.is_file():
        return
    try:
        st = json.loads(status_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise PublishConflictError(
            f"Refusing maintenance replace: uploader status file {status_path} is unreadable: {exc}"
        ) from exc
    if not isinstance(st, dict):
        raise PublishConflictError(f"Refusing maintenance replace: invalid uploader status in {status_path}")
    active_units = st.get("active_units") or []
    if active_units:
        raise PublishConflictError(
            f"Refusing maintenance replace: uploader still reports {len(active_units)} active unit(s) "
            f"in {status_path} (drain uploader first)"
        )
    state = str(st.get("state") or "")
    if state in ("uploading", "draining"):
        raise PublishConflictError(
            f"Refusing maintenance replace: uploader state is {state!r} in {status_path} (wait for full stop)"
        )


@contextmanager
def acquire_maintenance_lock(
    *,
    uploader_lock_path: Path,
    uploader_status_path: Optional[Path] = None,
    target_dir: Optional[Path] = None,
    external_reader_check: Optional[Callable[[Path], Optional[str]]] = None,
    check_readers_cmd: Optional[str] = None,
) -> Iterator[int]:
    """Acquire exclusive non-blocking flock on the uploader's single-instance lock file.

    Strictly requires acquiring the kernel flock (NEVER relies on `status.json` `active_units=[]`
    alone, because the uploader calls `pool.submit()` before refreshing `status.json`).
    Also verifies `status.json` is drained and no external reader blocker is active.
    """
    uploader_lock_path.parent.mkdir(parents=True, exist_ok=True)
    # Open O_CREAT | O_RDWR (NEVER O_TRUNC) so we do not clobber a live holder's PID.
    fd = os.open(str(uploader_lock_path), os.O_CREAT | os.O_RDWR, 0o666)
    locked = False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            raise PublishConflictError(
                f"Cannot acquire exclusive uploader maintenance lock {uploader_lock_path}: "
                f"uploader daemon (or another maintenance window) currently holds the lock ({exc}). "
                f"Drain and stop nas_cluster_uploader.py before retrying."
            ) from exc

        # Now holding the exclusive lock: also confirm status.json is drained.
        if uploader_status_path is not None:
            _check_uploader_status_drained(uploader_status_path)

        # Optional external reader check callback (e.g. RDP worker lock / active readers).
        if external_reader_check is not None and target_dir is not None:
            blocker = external_reader_check(target_dir)
            if blocker:
                raise PublishConflictError(
                    f"Refusing maintenance replace: external reader active on {target_dir}: {blocker}"
                )

        if check_readers_cmd and target_dir is not None:
            env = dict(os.environ)
            env["RDP_MAINTENANCE_TARGET_DIR"] = str(target_dir)
            proc = subprocess.run(shlex.split(check_readers_cmd), text=True, capture_output=True, env=env)
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()
                raise PublishConflictError(
                    f"Refusing maintenance replace: external reader probe blocked swap ({detail[:300]})"
                )

        yield fd
    finally:
        if locked:
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
        with suppress(OSError):
            os.close(fd)


def _inspect_dir_seal_state(path: Path, *, workers: int = 1) -> Dict[str, Any]:
    """Read back on-disk seal verification state for a directory without mutating anything."""
    if path.is_symlink():
        return {"exists": True, "is_symlink": True, "valid": False, "F": None, "seal_sha256": None, "error": "symlink"}
    if not path.exists():
        return {"exists": False, "is_symlink": False, "valid": False, "F": None, "seal_sha256": None, "error": None}
    if not path.is_dir():
        return {
            "exists": True,
            "is_symlink": False,
            "valid": False,
            "F": None,
            "seal_sha256": None,
            "error": "not_a_directory",
        }
    try:
        ver = dataset_seal.verify_dataset_seal(path, workers=workers)
        return {
            "exists": True,
            "is_symlink": False,
            "valid": True,
            "F": ver["F"],
            "seal_sha256": ver["seal_sha256"],
            "file_count": ver["file_count"],
            "error": None,
        }
    except dataset_seal.SealError as exc:
        return {
            "exists": True,
            "is_symlink": False,
            "valid": False,
            "F": None,
            "seal_sha256": None,
            "error": str(exc),
        }


def _invoke_refresh_hook(
    *,
    target_dir: Path,
    nas_rel: str,
    new_F: str,
    new_seal_sha256: Optional[str],
    refresh_hook: Optional[Callable[[Path, str, Optional[str]], Any]] = None,
    refresh_hook_cmd: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """Run optional RDP data_revision refresh callback or subprocess hook."""
    result: Dict[str, Any] = {}
    if refresh_hook is not None:
        hook_ret = refresh_hook(target_dir, new_F, new_seal_sha256)
        result["callback"] = hook_ret if hook_ret is not None else "ok"
    if refresh_hook_cmd:
        env = dict(os.environ)
        env["RDP_PUBLISHED_DIR"] = str(target_dir)
        env["RDP_NAS_REL"] = nas_rel
        env["RDP_DATASET_F"] = new_F
        if new_seal_sha256:
            env["RDP_SEAL_SHA256"] = new_seal_sha256
        proc = subprocess.run(shlex.split(refresh_hook_cmd), text=True, capture_output=True, env=env)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()
            raise PublishError(f"Refresh hook command failed (rc={proc.returncode}): {err[:400]}")
        result["cmd"] = {"rc": 0, "stdout": (proc.stdout or "").strip()[:300]}
    return result or None


def recover_maintenance_swap(
    *,
    nas_root: Path,
    nas_rel: str,
    expected_new_F: str,
    expected_new_seal_sha256: Optional[str] = None,
    rel_path: Optional[str] = None,
    incoming_dir: Optional[Path] = None,
    old_staging: Optional[Path] = None,
    new_staging: Optional[Path] = None,
    enqueue_fn: Optional[Callable[[str, str], Dict[str, Any]]] = None,
    refresh_hook: Optional[Callable[[Path, str, Optional[str]], Any]] = None,
    refresh_hook_cmd: Optional[str] = None,
    cleanup_old: bool = True,
    workers: int = 1,
) -> Dict[str, Any]:
    """Deterministically recover a two-step maintenance rename after crash or ambiguous NFS reply.

    Reads back the actual on-disk state and seals of `target_dir`, `old_staging`, and `new_staging`:
      1. `target_dir` missing AND `old_staging` complete & verified -> automatically restore `old`
         via `os.rename(old_staging, target_dir)` while preserving `new_staging`.
      2. `target_dir` already verified as `expected_new_F` (and `new_staging` absent) -> idempotently
         run refresh hook, enqueue, and remove `old_staging`.
      3. Clean pre-swap state (`target_dir` valid, `old_staging` absent) -> report `not_swapped`.
      4. Any ambiguous/corrupt/duplicate state -> preserve ALL copies untouched and raise
         `MaintenanceRecoveryAmbiguousError` (NEVER guess-delete!).
    """
    nas_root = Path(nas_root).resolve()
    norm_nas_rel = validate_rel_path(nas_rel, field_name="nas_rel", forbid_reserved_top=True)
    target_dir = nas_root / norm_nas_rel
    inc = Path(incoming_dir) if incoming_dir is not None else (nas_root / INCOMING_DIRNAME)
    safe_name = make_safe_name(norm_nas_rel)

    if old_staging is not None:
        old_candidates = [Path(old_staging)] if (Path(old_staging).exists() or Path(old_staging).is_symlink()) else []
    else:
        old_candidates = sorted(inc.glob(f"{safe_name}.old.*")) if inc.is_dir() else []

    if new_staging is not None:
        new_candidates = [Path(new_staging)] if (Path(new_staging).exists() or Path(new_staging).is_symlink()) else []
    else:
        new_candidates = sorted(inc.glob(f"{safe_name}.new.*")) if inc.is_dir() else []

    if len(old_candidates) > 1 or len(new_candidates) > 1:
        diag = {
            "target_dir": str(target_dir),
            "old_candidates": [str(p) for p in old_candidates],
            "new_candidates": [str(p) for p in new_candidates],
        }
        raise MaintenanceRecoveryAmbiguousError(
            f"Ambiguous maintenance swap state for {norm_nas_rel}: multiple .old/.new staging directories exist; "
            f"preserving all copies untouched: {diag}",
            state=diag,
        )

    old_path = old_candidates[0] if old_candidates else None
    new_path = new_candidates[0] if new_candidates else None

    target_state = _inspect_dir_seal_state(target_dir, workers=workers)
    old_state = _inspect_dir_seal_state(old_path, workers=workers) if old_path is not None else {"exists": False}
    new_state = _inspect_dir_seal_state(new_path, workers=workers) if new_path is not None else {"exists": False}

    diag_state = {
        "target_dir": str(target_dir),
        "target_state": target_state,
        "old_path": str(old_path) if old_path else None,
        "old_state": old_state,
        "new_path": str(new_path) if new_path else None,
        "new_state": new_state,
        "expected_new_F": expected_new_F,
    }

    # Helper to verify old_path integrity according to its suffix (.old.<8hex> vs .old.unsealed)
    def _old_is_complete_and_trustworthy() -> bool:
        if old_path is None or not old_state.get("exists") or old_state.get("is_symlink"):
            return False
        suffix = old_path.name.rsplit(".old.", 1)[-1]
        if _HEX8_RE.match(suffix):
            return bool(old_state.get("valid")) and str(old_state.get("F") or "").startswith(suffix)
        if suffix == "unsealed":
            return old_path.is_dir() and (old_path / "meta" / "info.json").is_file()
        return False

    # Case 1: Target missing + complete old -> automatic rollback restore of old
    if not target_state["exists"]:
        if _old_is_complete_and_trustworthy() and old_path is not None:
            target_dir.parent.mkdir(parents=True, exist_ok=True)
            os.rename(old_path, target_dir)
            return {
                "ok": True,
                "action": "rolled_back_to_old",
                "target_dir": str(target_dir),
                "restored_from": str(old_path),
                "restored_F": old_state.get("F"),
                "preserved_new_staging": str(new_path) if new_path else None,
            }
        raise MaintenanceRecoveryAmbiguousError(
            f"Ambiguous maintenance swap state for {norm_nas_rel}: target_dir is missing and old staging "
            f"is absent or fails integrity verification; preserving all copies untouched.",
            state=diag_state,
        )

    # Case 2: Target already exists and matches expected_new_F (and seal_sha256 if given)
    target_matches_new = (
        bool(target_state.get("valid"))
        and target_state.get("F") == expected_new_F
        and (
            expected_new_seal_sha256 is None
            or target_state.get("seal_sha256") == expected_new_seal_sha256
        )
    )
    if target_matches_new:
        if new_path is not None and new_state.get("exists"):
            # Both target_dir (new) AND new_staging exist simultaneously -> ambiguous!
            raise MaintenanceRecoveryAmbiguousError(
                f"Ambiguous maintenance swap state for {norm_nas_rel}: target_dir already matches expected new F, "
                f"yet {new_path} still exists; preserving all copies untouched.",
                state=diag_state,
            )
        actual_seal_sha = str(target_state["seal_sha256"])
        hook_result = _invoke_refresh_hook(
            target_dir=target_dir,
            nas_rel=norm_nas_rel,
            new_F=expected_new_F,
            new_seal_sha256=actual_seal_sha,
            refresh_hook=refresh_hook,
            refresh_hook_cmd=refresh_hook_cmd,
        )
        enqueue_result = enqueue_fn(expected_new_F, actual_seal_sha) if enqueue_fn is not None else None
        removed_old = False
        if cleanup_old and old_path is not None and old_path.exists():
            shutil.rmtree(old_path)
            removed_old = True
        return {
            "ok": True,
            "action": "recovered_new_committed",
            "target_dir": str(target_dir),
            "F": expected_new_F,
            "seal_sha256": actual_seal_sha,
            "refresh_hook": hook_result,
            "enqueue": enqueue_result,
            "removed_old_staging": str(old_path) if removed_old else None,
            "rel_path": rel_path,
        }

    # Case 3: Target still intact with no old_staging moved yet (rename #1 never ran)
    if old_path is None and target_state.get("valid"):
        return {
            "ok": True,
            "action": "not_swapped",
            "target_dir": str(target_dir),
            "target_F": target_state.get("F"),
            "preserved_new_staging": str(new_path) if new_path else None,
        }

    # Case 4: Everything else is ambiguous -> preserve ALL copies and fail loudly
    raise MaintenanceRecoveryAmbiguousError(
        f"Ambiguous maintenance swap state for {norm_nas_rel}: target_dir, old_staging, and new_staging "
        f"are in an inconsistent combination; preserving all copies untouched.",
        state=diag_state,
    )


def publish_to_nas(
    *,
    source_dir: Path,
    nas_root: Path,
    nas_rel: str,
    rel_path: Optional[str] = None,
    deep_report_path: Optional[Path] = None,
    rdp_bin: Optional[str] = None,
    inspect_arch: str = DEFAULT_INSPECT_ARCH,
    no_enqueue: bool = False,
    queue_file: Optional[Path] = None,
    queue_source: str = DEFAULT_QUEUE_SOURCE,
    robot_config: str = "",
    source_group: str = "",
    priority: int = 10,
    split_mode: str = "auto",
    maintenance_replace: bool = False,
    uploader_lock_path: Optional[Path] = None,
    uploader_status_path: Optional[Path] = None,
    external_reader_check: Optional[Callable[[Path], Optional[str]]] = None,
    check_readers_cmd: Optional[str] = None,
    refresh_hook: Optional[Callable[[Path, str, Optional[str]], Any]] = None,
    refresh_hook_cmd: Optional[str] = None,
    rename_fn: Callable[[Any, Any], None] = os.rename,
    workers: int = 1,
) -> Dict[str, Any]:
    """Execute full atomic NAS publication (or controlled `--maintenance-replace`)."""
    src_root = Path(source_dir).resolve()
    nas_root_p = Path(nas_root).resolve()
    if not src_root.is_dir():
        raise PublishError(f"Source dataset directory does not exist: {source_dir}")
    if not nas_root_p.is_dir():
        raise PublishError(f"NAS root directory does not exist: {nas_root}")

    norm_nas_rel = validate_rel_path(nas_rel, field_name="nas_rel", forbid_reserved_top=True)
    if not no_enqueue:
        if not rel_path:
            raise PublishError("--rel-path is required unless --no-enqueue is specified")
        norm_rel_path: Optional[str] = validate_rel_path(rel_path, field_name="rel_path")
    else:
        norm_rel_path = validate_rel_path(rel_path, field_name="rel_path") if rel_path else None

    target_dir = nas_root_p / norm_nas_rel
    # Strict containment inside nas_root (never follow symlink targets)
    try:
        target_dir.relative_to(nas_root_p)
    except ValueError as exc:
        raise PublishError(f"target_dir escapes nas_root: {target_dir}") from exc
    if target_dir.is_symlink():
        raise PublishConflictError(f"Refusing to operate on symlinked target_dir: {target_dir}")

    # Step 1: Verify local frozen source seal
    try:
        src_ver = dataset_seal.verify_dataset_seal(src_root, workers=workers)
    except dataset_seal.SealError as exc:
        raise PublishError(f"Local source seal verification failed for {src_root}: {exc}") from exc

    source_F = str(src_ver["F"])
    source_seal_sha256 = str(src_ver["seal_sha256"])
    source_file_count = int(src_ver["file_count"])
    source_est_gib = _estimate_seal_gib(src_root / dataset_seal.SEAL_FILENAME)

    # Step 2: Deep inspect gate bound to source_dir & source_F
    deep_summary = run_deep_inspect_gate(
        src_root,
        source_F=source_F,
        source_total_episodes=int(src_ver["total_episodes"]),
        source_total_frames=int(src_ver["total_frames"]),
        deep_report_path=deep_report_path,
        rdp_bin=rdp_bin,
        inspect_arch=inspect_arch,
    )

    q_path = Path(queue_file) if queue_file is not None else default_queue_file_path(nas_root_p)

    def _do_enqueue(eff_F: str, eff_seal_sha: str) -> Optional[Dict[str, Any]]:
        if no_enqueue or norm_rel_path is None:
            return None
        return enqueue_dataset(
            queue_file=q_path,
            rel_path=norm_rel_path,
            nas_rel=norm_nas_rel,
            F=eff_F,
            seal_sha256=eff_seal_sha,
            queue_source=queue_source,
            robot_config=robot_config,
            source_group=source_group,
            est_gib=source_est_gib,
            priority=priority,
            split_mode=split_mode,
        )

    incoming_root = nas_root_p / INCOMING_DIRNAME
    safe_name = make_safe_name(norm_nas_rel)
    prior_old = sorted(incoming_root.glob(f"{safe_name}.old.*")) if incoming_root.is_dir() else []

    if prior_old:
        if not maintenance_replace:
            raise PublishConflictError(
                f"Interrupted maintenance swap detected for {norm_nas_rel} ({[str(p) for p in prior_old]}); "
                f"re-run with --maintenance-replace or --recover-only to recover cleanly."
            )
        lock_p = Path(uploader_lock_path) if uploader_lock_path is not None else default_uploader_lock_path(nas_root_p)
        status_p = (
            Path(uploader_status_path) if uploader_status_path is not None else default_uploader_status_path(nas_root_p)
        )
        with acquire_maintenance_lock(
            uploader_lock_path=lock_p,
            uploader_status_path=status_p,
            target_dir=target_dir,
            external_reader_check=external_reader_check,
            check_readers_cmd=check_readers_cmd,
        ):
            rec = recover_maintenance_swap(
                nas_root=nas_root_p,
                nas_rel=norm_nas_rel,
                expected_new_F=source_F,
                expected_new_seal_sha256=source_seal_sha256,
                rel_path=norm_rel_path,
                incoming_dir=incoming_root,
                enqueue_fn=_do_enqueue,
                refresh_hook=refresh_hook,
                refresh_hook_cmd=refresh_hook_cmd,
                cleanup_old=True,
                workers=workers,
            )
            rec["deep_inspect"] = deep_summary
            rec["nas_rel"] = norm_nas_rel
            return rec

    # Check existing target_dir before copying
    if target_dir.exists():
        if not target_dir.is_dir():
            raise PublishConflictError(f"Existing target path is not a directory: {target_dir}")

        existing_state = _inspect_dir_seal_state(target_dir, workers=workers)
        if existing_state.get("valid") and existing_state.get("F") == source_F:
            # Idempotent hit: same F and target seal verified valid!
            enq = _do_enqueue(source_F, str(existing_state["seal_sha256"]))
            return {
                "ok": True,
                "action": "already_published",
                "target_dir": str(target_dir),
                "nas_rel": norm_nas_rel,
                "rel_path": norm_rel_path,
                "F": source_F,
                "seal_sha256": str(existing_state["seal_sha256"]),
                "file_count": existing_state.get("file_count"),
                "deep_inspect": deep_summary,
                "enqueue": enq,
            }

        if not maintenance_replace:
            existing_F = existing_state.get("F") or "<unsealed_or_invalid>"
            raise PublishConflictError(
                f"Publish conflict at {target_dir}: existing F={existing_F} != source F={source_F}. "
                f"Refusing silent overwrite; re-run with --maintenance-replace during an uploader maintenance window."
            )

        # ---- Controlled Maintenance Replace Mode ----
        # 1. Sync & verify new version into identifiable staging name .incoming/<safe_name>.new.<F8>
        incoming_root.mkdir(parents=True, exist_ok=True)
        new_staging = incoming_root / f"{safe_name}.new.{source_F[:8]}"
        # Reuse existing staging if it already matches source seal, else sync fresh via rsync --delete
        reuse_ok = False
        if new_staging.is_dir() and not new_staging.is_symlink():
            st_check = _inspect_dir_seal_state(new_staging, workers=workers)
            if (
                st_check.get("valid")
                and st_check.get("F") == source_F
                and st_check.get("seal_sha256") == source_seal_sha256
                and st_check.get("file_count") == source_file_count
            ):
                reuse_ok = True
        if not reuse_ok:
            sync_to_staging(src_root, new_staging)
            _verify_staged_matches_source(
                new_staging,
                expected_F=source_F,
                expected_seal_sha256=source_seal_sha256,
                expected_file_count=source_file_count,
                workers=workers,
            )

        # 2. Acquire exclusive uploader single-instance lock + verify drained + external reader check.
        #    On conflict/refusal, new_staging is intentionally preserved!
        lock_p = Path(uploader_lock_path) if uploader_lock_path is not None else default_uploader_lock_path(nas_root_p)
        status_p = (
            Path(uploader_status_path) if uploader_status_path is not None else default_uploader_status_path(nas_root_p)
        )

        with acquire_maintenance_lock(
            uploader_lock_path=lock_p,
            uploader_status_path=status_p,
            target_dir=target_dir,
            external_reader_check=external_reader_check,
            check_readers_cmd=check_readers_cmd,
        ):
            # Refuse if a prior .old.* staging already exists for this target (force recovery first)
            prior_old = sorted(incoming_root.glob(f"{safe_name}.old.*"))
            if prior_old:
                raise MaintenanceRecoveryAmbiguousError(
                    f"Existing maintenance rollback directory found before swap: {[str(p) for p in prior_old]}; "
                    f"run recovery before starting a new maintenance replace.",
                    state={"prior_old": [str(p) for p in prior_old], "new_staging": str(new_staging)},
                )

            # Determine identifiable old staging name from current target seal header
            old_F8 = "unsealed"
            with suppress(Exception):
                hdr = dataset_seal.read_seal_header(target_dir)
                old_F8 = str(hdr["F"])[:8]
            old_staging = incoming_root / f"{safe_name}.old.{old_F8}"

            # 3. Two-step same-filesystem rename inside maintenance lock
            try:
                rename_fn(target_dir, old_staging)
                rename_fn(new_staging, target_dir)
            except Exception as swap_exc:
                # 4. Deterministic recovery on crash or ambiguous NFS response
                rec = recover_maintenance_swap(
                    nas_root=nas_root_p,
                    nas_rel=norm_nas_rel,
                    expected_new_F=source_F,
                    expected_new_seal_sha256=source_seal_sha256,
                    rel_path=norm_rel_path,
                    incoming_dir=incoming_root,
                    old_staging=old_staging,
                    new_staging=new_staging,
                    enqueue_fn=_do_enqueue,
                    refresh_hook=refresh_hook,
                    refresh_hook_cmd=refresh_hook_cmd,
                    cleanup_old=True,
                    workers=workers,
                )
                if rec.get("action") == "recovered_new_committed":
                    rec["recovered_from_error"] = str(swap_exc)
                    rec["deep_inspect"] = deep_summary
                    rec["nas_rel"] = norm_nas_rel
                    return rec
                # Rolled back to old (or not_swapped): target is safe, but requested replacement did NOT commit.
                raise PublishError(
                    f"Maintenance swap failed ({swap_exc}); recovery action={rec.get('action')}: "
                    f"restored {target_dir} to previous version and preserved {new_staging}"
                ) from swap_exc

            # Normal happy path after both renames succeeded: run refresh hook, enqueue, then cleanup old
            hook_result = _invoke_refresh_hook(
                target_dir=target_dir,
                nas_rel=norm_nas_rel,
                new_F=source_F,
                new_seal_sha256=source_seal_sha256,
                refresh_hook=refresh_hook,
                refresh_hook_cmd=refresh_hook_cmd,
            )
            enq = _do_enqueue(source_F, source_seal_sha256)
            if old_staging.exists():
                shutil.rmtree(old_staging)
            return {
                "ok": True,
                "action": "maintenance_replaced",
                "target_dir": str(target_dir),
                "nas_rel": norm_nas_rel,
                "rel_path": norm_rel_path,
                "old_F8": old_F8,
                "F": source_F,
                "seal_sha256": source_seal_sha256,
                "file_count": source_file_count,
                "deep_inspect": deep_summary,
                "refresh_hook": hook_result,
                "enqueue": enq,
            }

    # ---- Standard New Dataset Publish ----
    incoming_root.mkdir(parents=True, exist_ok=True)
    uniq = f"{safe_name}.{source_F[:8]}.{os.getpid()}.{uuid.uuid4().hex[:8]}"
    staging_dir = incoming_root / uniq
    try:
        sync_to_staging(src_root, staging_dir)
        _verify_staged_matches_source(
            staging_dir,
            expected_F=source_F,
            expected_seal_sha256=source_seal_sha256,
            expected_file_count=source_file_count,
            workers=workers,
        )
        target_dir.parent.mkdir(parents=True, exist_ok=True)
        if target_dir.exists() or target_dir.is_symlink():
            raise PublishConflictError(f"Concurrent publish conflict: {target_dir} appeared during staging")
        rename_fn(staging_dir, target_dir)
    except Exception:
        if staging_dir.exists():
            with suppress(OSError):
                shutil.rmtree(staging_dir)
        raise

    enq = _do_enqueue(source_F, source_seal_sha256)
    return {
        "ok": True,
        "action": "published",
        "target_dir": str(target_dir),
        "nas_rel": norm_nas_rel,
        "rel_path": norm_rel_path,
        "F": source_F,
        "seal_sha256": source_seal_sha256,
        "file_count": source_file_count,
        "deep_inspect": deep_summary,
        "enqueue": enq,
    }


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="publish_nas.py",
        description=(
            "Atomically publish a sealed, deep-inspected LeRobot dataset to NAS "
            "(.incoming -> POSIX os.rename) and idempotently enqueue for cluster upload."
        ),
    )
    ap.add_argument("--source", type=Path, required=True, help="Local frozen sealed LeRobot dataset directory")
    ap.add_argument("--nas-root", type=Path, required=True, help="NAS dataset export root (e.g. /mnt/nas_platform)")
    ap.add_argument("--nas-rel", required=True, help="Target relative POSIX path under --nas-root")
    ap.add_argument(
        "--rel-path",
        default=None,
        help="Cluster relative path for uploader queue (e.g. datasets/group/subset; required unless --no-enqueue)",
    )
    ap.add_argument(
        "--deep-report",
        type=Path,
        default=None,
        help="Precomputed JSON report from `rdp inspect-lerobot --deep` (if omitted, invokes CLI live)",
    )
    ap.add_argument("--rdp-bin", default=None, help="Explicit path to `rdp` CLI binary")
    ap.add_argument(
        "--inspect-arch",
        default=DEFAULT_INSPECT_ARCH,
        help=f"Architecture template passed to `rdp inspect-lerobot --deep` (default: {DEFAULT_INSPECT_ARCH})",
    )
    ap.add_argument("--no-enqueue", action="store_true", help="Skip enqueueing to .cluster_uploader/queues/")
    ap.add_argument(
        "--queue-file",
        type=Path,
        default=None,
        help=f"Drop-in queue JSON path (default: <nas-root>/.cluster_uploader/queues/{DEFAULT_QUEUE_FILENAME})",
    )
    ap.add_argument("--queue-source", default=DEFAULT_QUEUE_SOURCE, help=f"Queue producer label (default: {DEFAULT_QUEUE_SOURCE})")
    ap.add_argument("--robot-config", default="", help="Optional robot_config metadata for queue item")
    ap.add_argument("--source-group", default="", help="Optional source_group metadata for queue item")
    ap.add_argument("--priority", type=int, default=10, help="Uploader queue priority (lower = higher, default: 10)")
    ap.add_argument(
        "--split-mode",
        choices=("auto", "camera", "file_shards", "none"),
        default="auto",
        help="Uploader unit split mode (default: auto)",
    )
    ap.add_argument(
        "--maintenance-replace",
        action="store_true",
        help="Allow replacing an existing target with a different F during a locked uploader maintenance window",
    )
    ap.add_argument(
        "--recover-only",
        action="store_true",
        help="Acquire maintenance lock and run recover_maintenance_swap() for an interrupted swap",
    )
    ap.add_argument(
        "--uploader-lock-file",
        type=Path,
        default=None,
        help="Path to nas_cluster_uploader flock lock file (default: <nas-root>/.cluster_uploader/state/uploader.lock)",
    )
    ap.add_argument(
        "--uploader-status-file",
        type=Path,
        default=None,
        help="Path to nas_cluster_uploader status.json (default: <nas-root>/.cluster_uploader/state/status.json)",
    )
    ap.add_argument(
        "--check-readers-cmd",
        default=None,
        help="Optional command run under maintenance lock; non-zero exit blocks swap as external reader active",
    )
    ap.add_argument(
        "--refresh-hook-cmd",
        default=None,
        help="Optional command run after maintenance swap commits to refresh RDP data_revision",
    )
    ap.add_argument("--workers", type=int, default=1, help="Parallel SHA-256 worker threads for seal verification")
    ap.add_argument("--json", action="store_true", help="Print structured JSON output")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        if args.recover_only:
            src_ver = dataset_seal.verify_dataset_seal(args.source.resolve(), workers=args.workers)
            nas_root_p = args.nas_root.resolve()
            norm_nas_rel = validate_rel_path(args.nas_rel, field_name="nas_rel", forbid_reserved_top=True)
            lock_p = args.uploader_lock_file or default_uploader_lock_path(nas_root_p)
            status_p = args.uploader_status_file or default_uploader_status_path(nas_root_p)
            q_path = args.queue_file or default_queue_file_path(nas_root_p)
            est_gib = _estimate_seal_gib(args.source.resolve() / dataset_seal.SEAL_FILENAME)

            def _enq(eff_F: str, eff_sha: str) -> Optional[Dict[str, Any]]:
                if args.no_enqueue or not args.rel_path:
                    return None
                return enqueue_dataset(
                    queue_file=q_path,
                    rel_path=args.rel_path,
                    nas_rel=norm_nas_rel,
                    F=eff_F,
                    seal_sha256=eff_sha,
                    queue_source=args.queue_source,
                    robot_config=args.robot_config,
                    source_group=args.source_group,
                    est_gib=est_gib,
                    priority=args.priority,
                    split_mode=args.split_mode,
                )

            with acquire_maintenance_lock(
                uploader_lock_path=lock_p,
                uploader_status_path=status_p,
                target_dir=nas_root_p / norm_nas_rel,
                check_readers_cmd=args.check_readers_cmd,
            ):
                res = recover_maintenance_swap(
                    nas_root=nas_root_p,
                    nas_rel=norm_nas_rel,
                    expected_new_F=str(src_ver["F"]),
                    expected_new_seal_sha256=str(src_ver["seal_sha256"]),
                    rel_path=args.rel_path,
                    enqueue_fn=_enq,
                    refresh_hook_cmd=args.refresh_hook_cmd,
                    cleanup_old=True,
                    workers=args.workers,
                )
        else:
            res = publish_to_nas(
                source_dir=args.source,
                nas_root=args.nas_root,
                nas_rel=args.nas_rel,
                rel_path=args.rel_path,
                deep_report_path=args.deep_report,
                rdp_bin=args.rdp_bin,
                inspect_arch=args.inspect_arch,
                no_enqueue=bool(args.no_enqueue),
                queue_file=args.queue_file,
                queue_source=args.queue_source,
                robot_config=args.robot_config,
                source_group=args.source_group,
                priority=args.priority,
                split_mode=args.split_mode,
                maintenance_replace=bool(args.maintenance_replace),
                uploader_lock_path=args.uploader_lock_file,
                uploader_status_path=args.uploader_status_file,
                check_readers_cmd=args.check_readers_cmd,
                refresh_hook_cmd=args.refresh_hook_cmd,
                workers=args.workers,
            )

        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            print(
                f"[PUBLISH-NAS {res.get('action', 'ok').upper()}] {res.get('target_dir')} "
                f"F={res.get('F') or res.get('restored_F') or '-'}"
            )
        return EXIT_OK
    except PublishError as exc:
        if args.json:
            payload: Dict[str, Any] = {"ok": False, "error": str(exc), "exit_code": exc.exit_code}
            if isinstance(exc, MaintenanceRecoveryAmbiguousError):
                payload["state"] = exc.state
            print(json.dumps(payload, ensure_ascii=False, indent=2))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return exc.exit_code
    except dataset_seal.SealError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc), "exit_code": EXIT_ERROR}, ensure_ascii=False, indent=2))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())

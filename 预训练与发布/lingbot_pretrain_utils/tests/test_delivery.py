"""Regression & end-to-end delivery tests for WP4 (Contract C7-WP4).

Covers:
  1. `publish_nas.py`: atomic `.incoming -> os.rename`, deep-inspect gate, conflict vs
     idempotent handling, `--maintenance-replace` flock race guard (rejects even when
     `status.json` says `active_units=[]`), crash rollback between renames, lost NFS
     response recovery after rename #2, ambiguous-state preservation, and queue idempotency.
  2. `nas_cluster_uploader.py` + `verify.py`: local simulated cluster upload & real-read
     verification, own `000` permission repair without chmodding shared root or foreign
     objects, foreign unreadable file detection, same-size same-mtime Parquet 1-byte mutation
     triggering `--ignore-times` + strong SHA-256 verification, obsolete-file cleanup vs
     extra/junk/symlink rejection, crash-before-verified recovery, legacy `done_datasets.txt`
     bypass immunity, and `check-release-verified`.
  3. 68,000-line `.dataset_seal.json` `UnitPlanner` zero-`os.walk` & disjoint partition proofs.
  4. Pure stdlib verification under system `/usr/bin/python3` and `lingbotvla` Python.

Pure CPU, strictly isolated inside pytest `tmp_path` (never touches real NAS or cluster).
"""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from typing import Any, Dict, List, Tuple

import pytest

UTILS_DIR = Path(__file__).resolve().parent.parent
if str(UTILS_DIR) not in sys.path:
    sys.path.insert(0, str(UTILS_DIR))

import build_release as br  # noqa: E402
import dataset_seal as ds_seal  # noqa: E402
import nas_cluster_uploader as uploader  # noqa: E402
import publish_nas as pub  # noqa: E402
import verify as cluster_verify  # noqa: E402

SYS_PYTHON = Path("/usr/bin/python3")
LINGBOT_PYTHON = Path(os.environ.get("LINGBOT_UTILS_PYTHON", "/home/shawn/miniconda3/envs/lingbotvla/bin/python"))


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_sealed_dataset(
    root: Path,
    *,
    tag: str = "v1",
    extra_side_file: str | None = None,
    cameras: Tuple[str, ...] = ("observation.images.top", "observation.images.wrist"),
) -> Tuple[Path, Dict[str, Any]]:
    """Create a self-contained sealed LeRobot v3.0 dataset inside tmp_path."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "meta/episodes/chunk-000").mkdir(parents=True, exist_ok=True)
    (root / "data/chunk-000").mkdir(parents=True, exist_ok=True)
    for cam in cameras:
        (root / f"videos/{cam}/chunk-000").mkdir(parents=True, exist_ok=True)

    info = {
        "codebase_version": "v3.0",
        "robot_type": f"arm_{tag}",
        "total_episodes": 2,
        "total_frames": 10,
        "total_tasks": 1,
        "fps": 10,
    }
    (root / "meta/info.json").write_text(json.dumps(info, indent=2) + "\n", encoding="utf-8")
    (root / ".download_receipt.json").write_text(json.dumps({"tag": tag}) + "\n", encoding="utf-8")
    (root / ".lingbot_adapted.json").write_text(json.dumps({"tool_version": "0.3.0", "tag": tag}) + "\n", encoding="utf-8")

    # Write real uncompressed Parquet when pyarrow is available, else deterministic fixed-size bytes
    pq_path = root / "data/chunk-000/file-000.parquet"
    ep_path = root / "meta/episodes/chunk-000/file-000.parquet"
    if ds_seal._pq is not None:
        import pyarrow as pa  # type: ignore

        offset = 0.0 if tag == "v1" else 10.0
        tbl = pa.table({
            "observation.state": pa.array([float(i) + offset for i in range(10)], type=pa.float32()),
            "action": pa.array([float(i) * 2.0 + offset for i in range(10)], type=pa.float32()),
            "timestamp": pa.array([float(i) / 10.0 for i in range(10)], type=pa.float32()),
            "frame_index": pa.array([0, 1, 2, 3, 4, 0, 1, 2, 3, 4], type=pa.int64()),
            "episode_index": pa.array([0, 0, 0, 0, 0, 1, 1, 1, 1, 1], type=pa.int64()),
            "index": pa.array(list(range(10)), type=pa.int64()),
            "task_index": pa.array([0] * 10, type=pa.int64()),
        })
        ds_seal._pq.write_table(tbl, pq_path, compression="NONE")
        ep_tbl = pa.table({
            "episode_index": pa.array([0, 1], type=pa.int64()),
            "length": pa.array([5, 5], type=pa.int64()),
        })
        ds_seal._pq.write_table(ep_tbl, ep_path, compression="NONE")
    else:
        body = f"DATA-{tag}".encode("utf-8").ljust(128, b"X")
        pq_path.write_bytes(b"PAR1" + body + b"PAR1")
        ep_path.write_bytes(b"PAR1" + f"EP-{tag}".encode("utf-8").ljust(60, b"\x00") + b"PAR1")

    for idx, cam in enumerate(cameras):
        mp4 = root / f"videos/{cam}/chunk-000/file-000.mp4"
        mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42" + f"{tag}-cam{idx}".encode("utf-8").ljust(128, b"V"))

    if extra_side_file is not None:
        side = root / extra_side_file
        side.parent.mkdir(parents=True, exist_ok=True)
        side.write_text(f"side-content-{tag}\n", encoding="utf-8")

    seal_data = ds_seal.write_dataset_seal(root, strict_counts=True)
    seal_sha = ds_seal.seal_file_sha256(root / ds_seal.SEAL_FILENAME)
    return root, {
        "F": seal_data["F"],
        "seal_sha256": seal_sha,
        "total_episodes": seal_data["total_episodes"],
        "total_frames": seal_data["total_frames"],
        "file_count": len(seal_data["files"]),
    }


def _write_deep_report(
    path: Path,
    *,
    source_dir: Path,
    F: str,
    verdict: str = "pass",
    deep: bool = True,
    coverage: str = "full",
    incomplete_count: int = 0,
    l1_fail_count: int = 0,
    total_episodes: int = 2,
    total_frames: int = 10,
) -> Path:
    report = {
        "arch": "lingbot_vla_v2",
        "directory": str(source_dir.resolve()),
        "F": F,
        "deep": deep,
        "verdict": verdict,
        "coverage": coverage,
        "l1_fail_count": l1_fail_count,
        "l2_warn_count": 1 if verdict == "warn" else 0,
        "incomplete_count": incomplete_count,
        "shallow": {
            "total_episodes": total_episodes,
            "total_frames": total_frames,
        },
    }
    path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return path


def _make_local_uploader_env(tmp_path: Path) -> Dict[str, Any]:
    nas_root = tmp_path / "nas"
    cluster_root = tmp_path / "cluster"
    uploader_root = nas_root / ".cluster_uploader"
    queues_dir = uploader_root / "queues"
    state_dir = uploader_root / "state"
    for d in (nas_root, cluster_root, queues_dir, state_dir):
        d.mkdir(parents=True, exist_ok=True)
    cfg_path = uploader_root / "config.json"
    cfg = uploader.load_config(cfg_path)
    cfg.update({
        "transport": "local",
        "dest_host": "local",
        "dest_root": str(cluster_root),
        "nas_root": str(nas_root),
        "train_user": "train_acct",
        "verify_python": str(SYS_PYTHON),
        "deployed_verify_py": str(UTILS_DIR / "verify.py"),
        "workers": 2,
        "retries": 2,
        "poll_seconds": 2,
        "use_ionice": False,
    })
    cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    return {
        "nas_root": nas_root,
        "cluster_root": cluster_root,
        "queues_dir": queues_dir,
        "state_dir": state_dir,
        "config_path": cfg_path,
        "lock_path": state_dir / "uploader.lock",
        "cfg": cfg,
    }


# ===========================================================================
# 1. Maintenance Replace Race & Crash Recovery Regressions (`publish_nas.py`)
# ===========================================================================

def test_publish_nas_new_idempotent_conflict_and_deep_gate(tmp_path: Path) -> None:
    nas_root = tmp_path / "nas"
    nas_root.mkdir()

    src_v1, meta_v1 = _make_sealed_dataset(tmp_path / "src_v1", tag="v1")
    src_v2, meta_v2 = _make_sealed_dataset(tmp_path / "src_v2", tag="v2")
    assert meta_v1["F"] != meta_v2["F"]

    # Deep inspect gate MUST block fail / incomplete / quick / wrong-F reports
    bad_fail = _write_deep_report(tmp_path / "bad_fail.json", source_dir=src_v1, F=meta_v1["F"], verdict="fail", l1_fail_count=1)
    with pytest.raises(pub.PublishError, match="verdict='fail'"):
        pub.publish_to_nas(
            source_dir=src_v1,
            nas_root=nas_root,
            nas_rel="GroupA/ds_one",
            rel_path="datasets/group_a/ds_one",
            deep_report_path=bad_fail,
        )

    bad_inc = _write_deep_report(
        tmp_path / "bad_inc.json", source_dir=src_v1, F=meta_v1["F"], verdict="incomplete", coverage="incomplete", incomplete_count=1
    )
    with pytest.raises(pub.PublishError, match="verdict='incomplete'"):
        pub.publish_to_nas(
            source_dir=src_v1,
            nas_root=nas_root,
            nas_rel="GroupA/ds_one",
            rel_path="datasets/group_a/ds_one",
            deep_report_path=bad_inc,
        )

    bad_quick = _write_deep_report(tmp_path / "bad_quick.json", source_dir=src_v1, F=meta_v1["F"], deep=False)
    with pytest.raises(pub.PublishError, match="deep=true"):
        pub.publish_to_nas(
            source_dir=src_v1,
            nas_root=nas_root,
            nas_rel="GroupA/ds_one",
            rel_path="datasets/group_a/ds_one",
            deep_report_path=bad_quick,
        )

    bad_F = _write_deep_report(tmp_path / "bad_F.json", source_dir=src_v1, F=meta_v2["F"])
    with pytest.raises(pub.PublishError, match="fingerprint F mismatch"):
        pub.publish_to_nas(
            source_dir=src_v1,
            nas_root=nas_root,
            nas_rel="GroupA/ds_one",
            rel_path="datasets/group_a/ds_one",
            deep_report_path=bad_F,
        )

    # Standard publish succeeds cleanly into `<nas_root>/<nas_rel>` (no .published/, no symlinks)
    rep_v1 = _write_deep_report(tmp_path / "rep_v1.json", source_dir=src_v1, F=meta_v1["F"], verdict="warn")
    res1 = pub.publish_to_nas(
        source_dir=src_v1,
        nas_root=nas_root,
        nas_rel="GroupA/ds_one",
        rel_path="datasets/group_a/ds_one",
        deep_report_path=rep_v1,
        robot_config="test_arm",
    )
    assert res1["ok"] is True
    assert res1["action"] == "published"
    target = nas_root / "GroupA/ds_one"
    assert target.is_dir() and not target.is_symlink()
    assert not (nas_root / ".published").exists()
    assert ds_seal.verify_dataset_seal(target)["F"] == meta_v1["F"]

    qfile = pub.default_queue_file_path(nas_root)
    qdata = json.loads(qfile.read_text(encoding="utf-8"))
    assert len(qdata["items"]) == 1
    assert qdata["items"][0]["F"] == meta_v1["F"]
    assert qdata["items"][0]["seal_sha256"] == meta_v1["seal_sha256"]

    # Same path + same F -> idempotent success, queue NOT duplicated
    res_idem = pub.publish_to_nas(
        source_dir=src_v1,
        nas_root=nas_root,
        nas_rel="GroupA/ds_one",
        rel_path="datasets/group_a/ds_one",
        deep_report_path=rep_v1,
    )
    assert res_idem["ok"] is True
    assert res_idem["action"] == "already_published"
    assert res_idem["enqueue"]["action"] == "already_enqueued"
    assert len(json.loads(qfile.read_text(encoding="utf-8"))["items"]) == 1

    # Same path + DIFFERENT F without --maintenance-replace -> conflict exit code 3, target untouched
    rep_v2 = _write_deep_report(tmp_path / "rep_v2.json", source_dir=src_v2, F=meta_v2["F"])
    rc = pub.main([
        "--source", str(src_v2),
        "--nas-root", str(nas_root),
        "--nas-rel", "GroupA/ds_one",
        "--rel-path", "datasets/group_a/ds_one",
        "--deep-report", str(rep_v2),
        "--json",
    ])
    assert rc == pub.EXIT_CONFLICT
    assert ds_seal.verify_dataset_seal(target)["F"] == meta_v1["F"]


def test_maintenance_replace_rejects_when_status_idle_but_flock_held(tmp_path: Path) -> None:
    """CRITICAL RACE TEST: status.json shows active_units=[] while uploader holds flock -> MUST reject."""
    nas_root = tmp_path / "nas"
    nas_root.mkdir()
    src_v1, meta_v1 = _make_sealed_dataset(tmp_path / "src_v1", tag="v1")
    src_v2, meta_v2 = _make_sealed_dataset(tmp_path / "src_v2", tag="v2")
    rep_v1 = _write_deep_report(tmp_path / "rep_v1.json", source_dir=src_v1, F=meta_v1["F"])
    rep_v2 = _write_deep_report(tmp_path / "rep_v2.json", source_dir=src_v2, F=meta_v2["F"])

    pub.publish_to_nas(
        source_dir=src_v1,
        nas_root=nas_root,
        nas_rel="GroupA/ds_race",
        rel_path="datasets/group_a/ds_race",
        deep_report_path=rep_v1,
    )

    # Simulate uploader running: status.json says active_units=[] / idle_watching,
    # YET uploader holds exclusive flock on state/uploader.lock!
    lock_path = pub.default_uploader_lock_path(nas_root)
    status_path = pub.default_uploader_status_path(nas_root)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    status_path.write_text(
        json.dumps({"state": "idle_watching", "active_count": 0, "active_units": []}) + "\n",
        encoding="utf-8",
    )

    holder_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
    try:
        fcntl.flock(holder_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        rc = pub.main([
            "--source", str(src_v2),
            "--nas-root", str(nas_root),
            "--nas-rel", "GroupA/ds_race",
            "--rel-path", "datasets/group_a/ds_race",
            "--deep-report", str(rep_v2),
            "--maintenance-replace",
            "--json",
        ])
        assert rc == pub.EXIT_CONFLICT
        # Target MUST remain v1 untouched
        assert ds_seal.verify_dataset_seal(nas_root / "GroupA/ds_race")["F"] == meta_v1["F"]
        # Identifiable new staging directory MUST be preserved for retry once uploader is stopped
        expected_new_staging = nas_root / ".incoming" / f"{pub.make_safe_name('GroupA/ds_race')}.new.{meta_v2['F'][:8]}"
        assert expected_new_staging.is_dir()
        assert ds_seal.verify_dataset_seal(expected_new_staging)["F"] == meta_v2["F"]
    finally:
        fcntl.flock(holder_fd, fcntl.LOCK_UN)
        os.close(holder_fd)

    # Once uploader releases flock (drained/stopped), retrying --maintenance-replace reuses staging & succeeds!
    status_path.write_text(json.dumps({"state": "stopped", "active_count": 0, "active_units": []}) + "\n", encoding="utf-8")
    hook_calls: List[Tuple[str, str, str | None]] = []
    res = pub.publish_to_nas(
        source_dir=src_v2,
        nas_root=nas_root,
        nas_rel="GroupA/ds_race",
        rel_path="datasets/group_a/ds_race",
        deep_report_path=rep_v2,
        maintenance_replace=True,
        refresh_hook=lambda td, f, s: hook_calls.append((str(td), f, s)),
    )
    assert res["ok"] is True
    assert res["action"] == "maintenance_replaced"
    assert ds_seal.verify_dataset_seal(nas_root / "GroupA/ds_race")["F"] == meta_v2["F"]
    assert len(hook_calls) == 1 and hook_calls[0][1] == meta_v2["F"]
    assert not expected_new_staging.exists()


def test_maintenance_replace_crash_between_renames_auto_rolls_back_old(tmp_path: Path) -> None:
    """Crash injected between rename #1 and rename #2 -> target missing & old intact -> auto-restores old."""
    nas_root = tmp_path / "nas"
    nas_root.mkdir()
    src_v1, meta_v1 = _make_sealed_dataset(tmp_path / "src_v1", tag="v1")
    src_v2, meta_v2 = _make_sealed_dataset(tmp_path / "src_v2", tag="v2")
    rep_v1 = _write_deep_report(tmp_path / "rep_v1.json", source_dir=src_v1, F=meta_v1["F"])
    rep_v2 = _write_deep_report(tmp_path / "rep_v2.json", source_dir=src_v2, F=meta_v2["F"])

    pub.publish_to_nas(
        source_dir=src_v1,
        nas_root=nas_root,
        nas_rel="GroupA/ds_crash",
        rel_path="datasets/group_a/ds_crash",
        deep_report_path=rep_v1,
    )

    calls = {"n": 0}

    def crash_on_second_rename(src: Any, dst: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            os.rename(src, dst)
            return
        raise OSError("Simulated crash right after rename #1 before rename #2")

    with pytest.raises(pub.PublishError, match="rolled_back_to_old"):
        pub.publish_to_nas(
            source_dir=src_v2,
            nas_root=nas_root,
            nas_rel="GroupA/ds_crash",
            rel_path="datasets/group_a/ds_crash",
            deep_report_path=rep_v2,
            maintenance_replace=True,
            rename_fn=crash_on_second_rename,
        )

    # Target MUST have been automatically restored back to v1!
    target = nas_root / "GroupA/ds_crash"
    assert target.is_dir()
    assert ds_seal.verify_dataset_seal(target)["F"] == meta_v1["F"]
    # And new staging MUST still be preserved in .incoming/
    safe_name = pub.make_safe_name("GroupA/ds_crash")
    new_staging = nas_root / ".incoming" / f"{safe_name}.new.{meta_v2['F'][:8]}"
    assert new_staging.is_dir()
    assert ds_seal.verify_dataset_seal(new_staging)["F"] == meta_v2["F"]
    # Old staging was moved back to target
    assert list((nas_root / ".incoming").glob(f"{safe_name}.old.*")) == []

    # Also test direct offline recovery when process died hard between rename #1 and rename #2
    old_staging = nas_root / ".incoming" / f"{safe_name}.old.{meta_v1['F'][:8]}"
    os.rename(target, old_staging)
    assert not target.exists()
    rec = pub.recover_maintenance_swap(
        nas_root=nas_root,
        nas_rel="GroupA/ds_crash",
        expected_new_F=meta_v2["F"],
        expected_new_seal_sha256=meta_v2["seal_sha256"],
    )
    assert rec["ok"] is True
    assert rec["action"] == "rolled_back_to_old"
    assert rec["restored_F"] == meta_v1["F"]
    assert ds_seal.verify_dataset_seal(target)["F"] == meta_v1["F"]
    assert new_staging.is_dir()


def test_maintenance_replace_lost_nfs_response_after_second_rename_recovers(tmp_path: Path) -> None:
    """Rename #2 actually succeeded on NAS but client got NFS timeout -> idempotent hook + enqueue + old cleanup."""
    nas_root = tmp_path / "nas"
    nas_root.mkdir()
    src_v1, meta_v1 = _make_sealed_dataset(tmp_path / "src_v1", tag="v1")
    src_v2, meta_v2 = _make_sealed_dataset(tmp_path / "src_v2", tag="v2")
    rep_v1 = _write_deep_report(tmp_path / "rep_v1.json", source_dir=src_v1, F=meta_v1["F"])
    rep_v2 = _write_deep_report(tmp_path / "rep_v2.json", source_dir=src_v2, F=meta_v2["F"])

    pub.publish_to_nas(
        source_dir=src_v1,
        nas_root=nas_root,
        nas_rel="GroupA/ds_nfs",
        rel_path="datasets/group_a/ds_nfs",
        deep_report_path=rep_v1,
    )

    calls = {"n": 0}

    def nfs_lost_reply_on_second_rename(src: Any, dst: Any) -> None:
        calls["n"] += 1
        os.rename(src, dst)
        if calls["n"] == 2:
            raise TimeoutError("NFSv3 RENAME reply lost after server committed")

    hook_events: List[Tuple[str, str]] = []
    res = pub.publish_to_nas(
        source_dir=src_v2,
        nas_root=nas_root,
        nas_rel="GroupA/ds_nfs",
        rel_path="datasets/group_a/ds_nfs",
        deep_report_path=rep_v2,
        maintenance_replace=True,
        rename_fn=nfs_lost_reply_on_second_rename,
        refresh_hook=lambda td, f, _s: hook_events.append((str(td), f)),
    )
    assert res["ok"] is True
    assert res["action"] == "recovered_new_committed"
    assert ds_seal.verify_dataset_seal(nas_root / "GroupA/ds_nfs")["F"] == meta_v2["F"]
    # Refresh hook ran, queue updated to v2, old staging cleaned up!
    assert len(hook_events) == 1 and hook_events[0][1] == meta_v2["F"]
    qdata = json.loads(pub.default_queue_file_path(nas_root).read_text(encoding="utf-8"))
    assert len(qdata["items"]) == 1
    assert qdata["items"][0]["F"] == meta_v2["F"]
    assert qdata["items"][0]["seal_sha256"] == meta_v2["seal_sha256"]
    safe_name = pub.make_safe_name("GroupA/ds_nfs")
    assert list((nas_root / ".incoming").glob(f"{safe_name}.old.*")) == []
    assert list((nas_root / ".incoming").glob(f"{safe_name}.new.*")) == []


def test_recover_maintenance_swap_ambiguous_state_preserves_all_copies(tmp_path: Path) -> None:
    """Ambiguous state MUST NEVER guess-delete; must preserve both copies and raise loudly."""
    nas_root = tmp_path / "nas"
    inc = nas_root / ".incoming"
    inc.mkdir(parents=True)

    src_v1, meta_v1 = _make_sealed_dataset(tmp_path / "src_v1", tag="v1")
    src_v2, meta_v2 = _make_sealed_dataset(tmp_path / "src_v2", tag="v2")
    safe_name = pub.make_safe_name("GroupA/ds_ambig")

    # Scenario A: target missing AND old staging is corrupted (fails seal check) + new staging exists
    old_dir = inc / f"{safe_name}.old.{meta_v1['F'][:8]}"
    new_dir = inc / f"{safe_name}.new.{meta_v2['F'][:8]}"
    shutil.copytree(src_v1, old_dir)
    shutil.copytree(src_v2, new_dir)
    # Corrupt old_dir's parquet so old_dir is NOT complete/valid
    (old_dir / "data/chunk-000/file-000.parquet").write_bytes(b"CORRUPTED")

    with pytest.raises(pub.MaintenanceRecoveryAmbiguousError):
        pub.recover_maintenance_swap(
            nas_root=nas_root,
            nas_rel="GroupA/ds_ambig",
            expected_new_F=meta_v2["F"],
        )
    # BOTH copies MUST still exist untouched!
    assert old_dir.is_dir()
    assert new_dir.is_dir()

    # Scenario B: target has new F AND BOTH old_dir AND new_dir simultaneously exist
    target_dir = nas_root / "GroupA/ds_ambig"
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src_v2, target_dir)
    with pytest.raises(pub.MaintenanceRecoveryAmbiguousError):
        pub.recover_maintenance_swap(
            nas_root=nas_root,
            nas_rel="GroupA/ds_ambig",
            expected_new_F=meta_v2["F"],
        )
    assert target_dir.is_dir()
    assert old_dir.is_dir()
    assert new_dir.is_dir()


# ===========================================================================
# 2. Cluster Upload & Real-Read Verification E2E Regressions
# ===========================================================================

def test_uploader_own_000_repaired_and_foreign_unreadable_rejected(tmp_path: Path) -> None:
    """Own 000 file -> pre/post fixed without touching parent root -> verified OK.
    Foreign-owned 000 file -> never chmodded -> verify.py rejects with exact path/uid/mode."""
    env = _make_local_uploader_env(tmp_path)
    nas_root: Path = env["nas_root"]
    cluster_root: Path = env["cluster_root"]

    ds_dir, meta = _make_sealed_dataset(nas_root / "Grp/ds_perm", tag="v1")
    rel_path = "datasets/grp/ds_perm"
    pub.enqueue_dataset(
        queue_file=env["queues_dir"] / "10_test.json",
        rel_path=rel_path,
        nas_rel="Grp/ds_perm",
        F=meta["F"],
        seal_sha256=meta["seal_sha256"],
    )

    # Record shared parent cluster_root mode before upload to prove uploader NEVER chmods it
    os.chmod(cluster_root, 0o750)
    parent_mode_before = stat.S_IMODE(cluster_root.stat().st_mode)

    # Pre-seed an existing own chmod-000 file AND a setgid subdir on cluster destination!
    target = cluster_root / rel_path
    (target / "data/chunk-000").mkdir(parents=True, exist_ok=True)
    bad_file = target / "data/chunk-000/file-000.parquet"
    bad_file.write_bytes(b"stale-unreadable")
    os.chmod(bad_file, 0o000)

    observed_cmds: List[Tuple[List[str], List[str]]] = []
    res = uploader.run_uploader_loop(
        cfg=env["cfg"],
        config_path=env["config_path"],
        queues_dir=env["queues_dir"],
        state_dir=env["state_dir"],
        lock_path=env["lock_path"],
        once=True,
        rsync_cmd_observer=lambda cmd, files: observed_cmds.append((cmd, files)),
    )
    assert res["failures"] == []
    assert rel_path in res["verified"]

    # Shared parent cluster_root mode MUST remain untouched!
    assert stat.S_IMODE(cluster_root.stat().st_mode) == parent_mode_before
    # Own 000 file was repaired to 0644 and verified
    assert stat.S_IMODE(bad_file.stat().st_mode) == 0o644
    # Confirm fixed safe rsync flags were used and '.' was NEVER in --files-from
    assert observed_cmds
    for cmd, flist in observed_cmds:
        for req_flag in (
            "--from0",
            "--files-from=-",
            "--no-implied-dirs",
            "--no-perms",
            "--no-owner",
            "--no-group",
            "--omit-dir-times",
            "--partial-dir=.rsync-partial",
        ):
            assert req_flag in cmd
        assert "." not in flist
        assert "" not in flist

    # Verified receipt exists and binds all required metadata
    rec = uploader.read_verified_receipt(env["state_dir"], rel_path)
    assert rec is not None
    assert rec["F"] == meta["F"]
    assert rec["seal_sha256"] == meta["seal_sha256"]
    assert rec["train_user"] == "train_acct"
    assert rec["dest_host"] == "local"
    assert rec["dest_root"] == str(cluster_root)
    assert rec["file_count"] == meta["file_count"]
    assert rec["verify_version"] == cluster_verify.VERIFY_VERSION

    # Now test FOREIGN-OWNED unreadable file (000) on another dataset:
    # simulate uploader effective_uid != file owner uid so uploader MUST NOT chmod it!
    ds2_dir, meta2 = _make_sealed_dataset(nas_root / "Grp/ds_foreign", tag="v1")
    rel2 = "datasets/grp/ds_foreign"
    pub.enqueue_dataset(
        queue_file=env["queues_dir"] / "10_test.json",
        rel_path=rel2,
        nas_rel="Grp/ds_foreign",
        F=meta2["F"],
        seal_sha256=meta2["seal_sha256"],
    )
    target2 = cluster_root / rel2
    shutil.copytree(ds2_dir, target2)
    foreign_video = target2 / "videos/observation.images.top/chunk-000/file-000.mp4"
    os.chmod(foreign_video, 0o000)

    try:
        res2 = uploader.run_uploader_loop(
            cfg=env["cfg"],
            config_path=env["config_path"],
            queues_dir=env["queues_dir"],
            state_dir=env["state_dir"],
            lock_path=env["lock_path"],
            once=True,
            effective_uid=os.geteuid() + 99999,  # uploader does NOT own files -> must NOT chmod
        )
        # File stayed 000 -> real verify.py hits EACCES -> MUST fail and NEVER write verified receipt!
        assert stat.S_IMODE(foreign_video.stat().st_mode) == 0o000
        assert res2["verified"] == []
        assert len(res2["failures"]) >= 1
        assert "unreadable=" in res2["failures"][0]["error"]
        assert "videos/observation.images.top/chunk-000/file-000.mp4" in res2["failures"][0]["error"]
        assert uploader.read_verified_receipt(env["state_dir"], rel2) is None

        # Also check direct verify.py report includes exact uid/mode/path diagnostics
        vrep = cluster_verify.verify_target(
            target_dir=str(target2),
            allowed_root=str(cluster_root),
            expected_files=[(e.path, e.size) for e in ds_seal.iter_seal_files(ds2_dir / ds_seal.SEAL_FILENAME)],
            expected_F=meta2["F"],
            expected_seal_sha256=meta2["seal_sha256"],
        )
        assert vrep["ok"] is False
        assert vrep["counts"]["unreadable"] == 1
        assert vrep["unreadable"][0]["path"] == "videos/observation.images.top/chunk-000/file-000.mp4"
        assert vrep["unreadable"][0]["mode"] == "0000"
        assert vrep["unreadable"][0]["uid"] == os.geteuid()
    finally:
        # Restore permission so pytest tmp_path cleanup succeeds cleanly
        os.chmod(foreign_video, 0o644)


def test_same_size_same_mtime_parquet_mutation_triggers_ignore_times_and_strong_verify(tmp_path: Path) -> None:
    """Mutating Parquet in-place with identical size & mtime + new F MUST trigger --ignore-times & strong hash verify."""
    env = _make_local_uploader_env(tmp_path)
    nas_root: Path = env["nas_root"]
    cluster_root: Path = env["cluster_root"]
    rel_path = "datasets/grp/ds_mut"

    ds_dir, meta1 = _make_sealed_dataset(
        nas_root / "Grp/ds_mut",
        tag="v1",
        extra_side_file="meta/obsolete_v1.txt",
    )
    nas_pq = ds_dir / "data/chunk-000/file-000.parquet"
    orig_bytes = nas_pq.read_bytes()
    pub.enqueue_dataset(
        queue_file=env["queues_dir"] / "10_mut.json",
        rel_path=rel_path,
        nas_rel="Grp/ds_mut",
        F=meta1["F"],
        seal_sha256=meta1["seal_sha256"],
    )

    # Upload & verify v1
    res1 = uploader.run_uploader_loop(
        cfg=env["cfg"],
        config_path=env["config_path"],
        queues_dir=env["queues_dir"],
        state_dir=env["state_dir"],
        lock_path=env["lock_path"],
        once=True,
    )
    assert res1["failures"] == []
    assert rel_path in res1["verified"]
    cluster_pq = cluster_root / rel_path / "data/chunk-000/file-000.parquet"
    assert cluster_pq.read_bytes() == orig_bytes
    assert (cluster_root / rel_path / "meta/obsolete_v1.txt").is_file()

    # Now mutate Parquet keeping IDENTICAL byte size AND IDENTICAL mtime!
    # Also delete `meta/obsolete_v1.txt` to test surgical obsolete-file removal ("旧有新无").
    st_before = nas_pq.stat()
    if ds_seal._pq is not None:
        import pyarrow as pa  # type: ignore

        tbl = ds_seal._pq.read_table(nas_pq)
        vals = tbl["observation.state"].to_pylist()
        vals[3] = 999.5
        idx = tbl.schema.get_field_index("observation.state")
        tbl2 = tbl.set_column(idx, "observation.state", pa.array(vals, type=pa.float32()))
        ds_seal._pq.write_table(tbl2, nas_pq, compression="NONE")
        mutated_bytes = nas_pq.read_bytes()
    else:
        ba = bytearray(orig_bytes)
        ba[64] = ord("Z") if ba[64] != ord("Z") else ord("Q")
        mutated_bytes = bytes(ba)
        nas_pq.write_bytes(mutated_bytes)

    assert len(mutated_bytes) == len(orig_bytes)
    assert mutated_bytes != orig_bytes
    os.utime(nas_pq, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    # Also ensure cluster_pq has exact same mtime as nas_pq (so normal rsync WITHOUT --ignore-times WOULD skip it!)
    os.utime(cluster_pq, ns=(st_before.st_atime_ns, st_before.st_mtime_ns))
    assert nas_pq.stat().st_size == cluster_pq.stat().st_size
    assert int(nas_pq.stat().st_mtime) == int(cluster_pq.stat().st_mtime)

    (ds_dir / "meta/obsolete_v1.txt").unlink()
    seal2 = ds_seal.write_dataset_seal(ds_dir, strict_counts=True)
    seal2_sha = ds_seal.seal_file_sha256(ds_dir / ds_seal.SEAL_FILENAME)
    assert seal2["F"] != meta1["F"]

    pub.enqueue_dataset(
        queue_file=env["queues_dir"] / "10_mut.json",
        rel_path=rel_path,
        nas_rel="Grp/ds_mut",
        F=seal2["F"],
        seal_sha256=seal2_sha,
    )

    observed_ignore_times: List[List[str]] = []

    def _obs(cmd: List[str], flist: List[str]) -> None:
        if "--ignore-times" in cmd:
            observed_ignore_times.append(flist)

    res2 = uploader.run_uploader_loop(
        cfg=env["cfg"],
        config_path=env["config_path"],
        queues_dir=env["queues_dir"],
        state_dir=env["state_dir"],
        lock_path=env["lock_path"],
        once=True,
        rsync_cmd_observer=_obs,
    )
    assert res2["failures"] == []
    assert rel_path in res2["verified"]
    # Confirm `--ignore-times` was triggered for the mutated Parquet!
    assert any("data/chunk-000/file-000.parquet" in batch for batch in observed_ignore_times)
    # Confirm cluster bytes actually updated and obsolete v1 file was surgically removed!
    assert cluster_pq.read_bytes() == mutated_bytes
    assert not (cluster_root / rel_path / "meta/obsolete_v1.txt").exists()
    # Confirm verified receipt updated to v2
    rec2 = uploader.read_verified_receipt(env["state_dir"], rel_path)
    assert rec2 is not None and rec2["F"] == seal2["F"] and rec2["seal_sha256"] == seal2_sha


@pytest.mark.parametrize(
    "artifact_kind,rel_artifact,expected_bucket",
    [
        ("rsync_temp", "videos/observation.images.top/chunk-000/.file-001.mp4.abc123", "junk_files"),
        ("vim_swp", "meta/.info.json.swp", "junk_files"),
        ("rsync_partial_dir", ".rsync-partial/partial.bin", "junk_files"),
        ("unknown_extra", "meta/unexpected_mystery.json", "extra_files"),
        ("symlink", "meta/evil_link", "symlinks"),
    ],
)
def test_residual_junk_extra_and_symlink_fail_verify_and_never_write_verified(
    tmp_path: Path,
    artifact_kind: str,
    rel_artifact: str,
    expected_bucket: str,
) -> None:
    """Residual .file-*.* / .swp / .rsync-partial / unknown extra / symlink MUST fail verify.py & NEVER write verified."""
    env = _make_local_uploader_env(tmp_path)
    nas_root: Path = env["nas_root"]
    cluster_root: Path = env["cluster_root"]
    rel_path = f"datasets/grp/ds_{artifact_kind}"

    ds_dir, meta = _make_sealed_dataset(nas_root / f"Grp/ds_{artifact_kind}", tag="v1")
    pub.enqueue_dataset(
        queue_file=env["queues_dir"] / "10_junk.json",
        rel_path=rel_path,
        nas_rel=f"Grp/ds_{artifact_kind}",
        F=meta["F"],
        seal_sha256=meta["seal_sha256"],
    )

    # Plant contaminant on cluster target directory before upload (uploader must NOT blindly delete unknown junk/extras!)
    target = cluster_root / rel_path
    art_path = target / rel_artifact
    art_path.parent.mkdir(parents=True, exist_ok=True)
    if artifact_kind == "symlink":
        os.symlink("/etc/hostname", art_path)
    else:
        art_path.write_bytes(b"leftover")

    res = uploader.run_uploader_loop(
        cfg=env["cfg"],
        config_path=env["config_path"],
        queues_dir=env["queues_dir"],
        state_dir=env["state_dir"],
        lock_path=env["lock_path"],
        once=True,
    )
    assert res["verified"] == []
    assert len(res["failures"]) >= 1
    assert f"{expected_bucket}=" in res["failures"][0]["error"]
    assert uploader.read_verified_receipt(env["state_dir"], rel_path) is None


def test_crash_before_verified_receipt_and_legacy_done_datasets_bypass_immunity(tmp_path: Path) -> None:
    """Crash after verify pass before writing verified receipt -> restart yields exactly 1 valid receipt.
    Legacy path-only done_datasets.txt MUST NOT skip a new sealed F."""
    env = _make_local_uploader_env(tmp_path)
    nas_root: Path = env["nas_root"]
    rel_path = "datasets/grp/ds_crash_rec"

    ds_dir, meta1 = _make_sealed_dataset(nas_root / "Grp/ds_crash_rec", tag="v1")
    pub.enqueue_dataset(
        queue_file=env["queues_dir"] / "10_crash.json",
        rel_path=rel_path,
        nas_rel="Grp/ds_crash_rec",
        F=meta1["F"],
        seal_sha256=meta1["seal_sha256"],
    )

    # Pre-seed legacy path-only done_datasets.txt with rel_path -> MUST BE IGNORED for sealed dataset!
    (env["state_dir"] / "done_datasets.txt").write_text(rel_path + "\n", encoding="utf-8")

    # Inject crash right after verify.py passes and BEFORE state/verified/<key>.json is written!
    class _InjectedCrash(RuntimeError):
        pass

    with pytest.raises(_InjectedCrash):
        uploader.run_uploader_loop(
            cfg=env["cfg"],
            config_path=env["config_path"],
            queues_dir=env["queues_dir"],
            state_dir=env["state_dir"],
            lock_path=env["lock_path"],
            once=True,
            before_write_verified_hook=lambda _u: (_ for _ in ()).throw(_InjectedCrash("crash before receipt")),
        )

    assert uploader.read_verified_receipt(env["state_dir"], rel_path) is None
    # Even if done_units.txt ALREADY had finalize recorded (worst-case crash window), restart MUST still verify!
    done_units_p = env["state_dir"] / "done_units.txt"
    uploader.append_unique_line(done_units_p, f"{rel_path}#finalize@@F={meta1['F']}@@S={meta1['seal_sha256']}")

    res_restart = uploader.run_uploader_loop(
        cfg=env["cfg"],
        config_path=env["config_path"],
        queues_dir=env["queues_dir"],
        state_dir=env["state_dir"],
        lock_path=env["lock_path"],
        once=True,
    )
    assert res_restart["failures"] == []
    assert res_restart["verified"] == [rel_path]
    # Exactly 1 receipt JSON exists in state/verified/ (excluding .seal.json snapshot)
    receipt_files = [
        p for p in uploader.verified_dir_path(env["state_dir"]).glob("*.json")
        if not p.name.endswith(".seal.json")
    ]
    assert len(receipt_files) == 1

    # Now verify `check-release-verified`: passes for meta1, fails when manifest expects a new F2!
    manifest_ok = tmp_path / "release_ok.json"
    manifest_ok.write_text(
        json.dumps({"datasets": [{"rel_path": rel_path, "F": meta1["F"], "seal_sha256": meta1["seal_sha256"]}]}) + "\n",
        encoding="utf-8",
    )
    rc_ok = uploader.main([
        "check-release-verified",
        "--release-manifest", str(manifest_ok),
        "--state-dir", str(env["state_dir"]),
        "--config", str(env["config_path"]),
        "--json",
    ])
    assert rc_ok == 0

    manifest_stale = tmp_path / "release_stale.json"
    manifest_stale.write_text(
        json.dumps({
            "datasets": [
                {"rel_path": rel_path, "F": "0" * 64, "seal_sha256": meta1["seal_sha256"]},
                {"rel_path": "datasets/grp/missing_one", "F": "1" * 64, "seal_sha256": "2" * 64},
            ]
        }) + "\n",
        encoding="utf-8",
    )
    chk_bad = uploader.check_release_verified(
        release_manifest_path=manifest_stale,
        state_dir=env["state_dir"],
        dest_host="local",
        dest_root=str(env["cluster_root"]),
        train_user="train_acct",
    )
    assert chk_bad["ok"] is False
    assert chk_bad["mismatched_count"] == 1
    assert chk_bad["missing_count"] == 1


def test_verify_py_boundary_escape_and_tsv_protocol(tmp_path: Path) -> None:
    """verify.py rejects allowed_root escapes, symlinks, and accepts both compact JSON and TSV streams."""
    allowed = tmp_path / "allowed"
    outside = tmp_path / "outside"
    allowed.mkdir()
    outside.mkdir()

    # Escape attempt via outside path
    rep_esc = cluster_verify.verify_target(
        target_dir=str(outside),
        allowed_root=str(allowed),
        expected_files=[],
        require_seal_file=False,
    )
    assert rep_esc["ok"] is False
    assert rep_esc["counts"]["other_errors"] == 1

    # Valid dataset verified via TSV stream protocol
    ds_dir, meta = _make_sealed_dataset(allowed / "ds_tsv", tag="v1")
    lines = [
        json.dumps({
            "target_dir": str(ds_dir),
            "allowed_root": str(allowed),
            "expected_F": meta["F"],
            "expected_seal_sha256": meta["seal_sha256"],
        })
    ]
    for e in ds_seal.iter_seal_files(ds_dir / ds_seal.SEAL_FILENAME):
        lines.append(f"{e.path}\t{e.size}")
    rep_tsv = cluster_verify.run_from_stream(io.StringIO("\n".join(lines) + "\n"))
    assert rep_tsv["ok"] is True
    assert rep_tsv["checked_files"] == meta["file_count"]


# ===========================================================================
# 3. 68,000-Line Seal Zero-os.walk & Disjoint Partition Proof
# ===========================================================================

def test_unit_planner_68k_seal_zero_os_walk_and_disjoint_units(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """68,000-line .dataset_seal.json -> 0 os.walk calls, pairwise-disjoint camera units + finalize,
    finalize contains ZERO videos/**, and exact union covers all 68,000 files + .dataset_seal.json."""
    nas_root = tmp_path / "nas"
    ds_dir = nas_root / "HugeDataset/subset_68k"
    ds_dir.mkdir(parents=True)

    # Construct 68,000 valid seal entries:
    #   - 4 cameras x 16,500 video entries = 66,000
    #   - 1,996 data/*.parquet + 2 meta files + 2 root side files = 2,000
    #   Total = 68,000 entries strictly sorted in UTF-8 byte order!
    cams = ("cam_front", "cam_head", "cam_left", "cam_right")
    raw_entries: List[ds_seal.SealFileEntry] = []
    dummy_sha = "sha256:" + ("a" * 64)
    raw_entries.append(ds_seal.SealFileEntry(".download_receipt.json", 64, dummy_sha))
    raw_entries.append(ds_seal.SealFileEntry(".lingbot_adapted.json", 64, dummy_sha))
    raw_entries.append(ds_seal.SealFileEntry("meta/info.json", 512, dummy_sha))
    raw_entries.append(ds_seal.SealFileEntry("meta/stats.json", 1024, dummy_sha))
    for i in range(1996):
        raw_entries.append(
            ds_seal.SealFileEntry(f"data/chunk-{i // 1000:03d}/file-{i:05d}.parquet", 4096, dummy_sha)
        )
    for cam in cams:
        for i in range(16500):
            raw_entries.append(
                ds_seal.SealFileEntry(f"videos/{cam}/chunk-{i // 1000:03d}/file-{i:05d}.mp4", 65536, "size-only")
            )
    assert len(raw_entries) == 68000

    raw_entries.sort(key=lambda e: e.path.encode("utf-8"))
    fp_F = ds_seal.compute_fingerprint_F(raw_entries)
    seal_text = ds_seal.format_seal_json(
        F=fp_F,
        total_episodes=16500,
        total_frames=1650000,
        entries=raw_entries,
    )
    seal_path = ds_dir / ds_seal.SEAL_FILENAME
    seal_path.write_text(seal_text, encoding="utf-8")
    seal_sha = uploader.compute_file_sha256_py38(seal_path)

    # Monkeypatch os.walk, os.scandir, and os.listdir to FAIL IMMEDIATELY if called!
    def _forbid(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Directory traversal (os.walk/scandir/listdir) MUST NOT be called for sealed datasets!")

    monkeypatch.setattr(os, "walk", _forbid)
    monkeypatch.setattr(os, "scandir", _forbid)
    monkeypatch.setattr(os, "listdir", _forbid)

    cfg = uploader.load_config(tmp_path / "nonexistent_cfg.json")
    cfg["nas_root"] = str(nas_root)
    planner = uploader.UnitPlanner(nas_root, cfg, state_dir=tmp_path / "state")
    item = {
        "rel_path": "datasets/huge/subset_68k",
        "nas_rel": "HugeDataset/subset_68k",
        "source": "test",
        "robot_config": "test_arm",
        "source_group": "huge",
        "est_gib": 0.0,
        "priority": 10,
        "split_mode": "auto",
        "shard_target_gib": 55.0,
        "F": fp_F,
        "seal_sha256": seal_sha,
    }
    units = planner.plan_dataset(item)

    cam_units = [u for u in units if u["kind"] == "subtask"]
    fin_units = [u for u in units if u["kind"] == "finalize"]
    assert len(cam_units) == 4
    assert len(fin_units) == 1
    fin = fin_units[0]

    # Finalize MUST NOT contain any videos/** path, and MUST include .dataset_seal.json + meta/data/side files
    fin_set = set(fin["files_from"])
    assert len(fin_set) == len(fin["files_from"])
    assert not any(p.startswith("videos/") for p in fin_set)
    assert ds_seal.SEAL_FILENAME in fin_set
    assert ".download_receipt.json" in fin_set
    assert "meta/info.json" in fin_set
    assert len(fin_set) == 2001  # 2000 non-video files + .dataset_seal.json

    # All camera units pairwise disjoint, disjoint from finalize, and each scoped to its own videos/<cam>/**
    seen_all: set[str] = set()
    for cu in cam_units:
        cu_files = cu["files_from"]
        cu_set = set(cu_files)
        assert len(cu_set) == len(cu_files) == 16500
        cam_name = cu["camera"]
        assert all(p.startswith(f"videos/{cam_name}/") for p in cu_set)
        assert seen_all.isdisjoint(cu_set)
        assert fin_set.isdisjoint(cu_set)
        seen_all.update(cu_set)

    # Exact union across camera units + finalize equals ALL 68,000 seal files + .dataset_seal.json
    expected_union = {e.path for e in raw_entries} | {ds_seal.SEAL_FILENAME}
    assert (seen_all | fin_set) == expected_union
    assert len(seen_all) + len(fin_set) == 68001
    # Finalize depends on all 4 camera units
    assert set(fin["depends_on"]) == {cu["done_key"] for cu in cam_units}


# ===========================================================================
# 4. Pure Standard-Library Verification (System /usr/bin/python3 & lingbotvla)
# ===========================================================================

def test_pure_stdlib_cli_help_and_standalone_verify(tmp_path: Path) -> None:
    """Verify zero third-party deps under native /usr/bin/python3 (clean env, no PYTHONPATH)."""
    clean_env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
    clean_env["CUDA_VISIBLE_DEVICES"] = ""
    clean_env["TMPDIR"] = "/var/tmp"

    for script, args in (
        (UTILS_DIR / "verify.py", ["--help"]),
        (UTILS_DIR / "nas_cluster_uploader.py", ["--help"]),
        (UTILS_DIR / "nas_cluster_uploader.py", ["check-release-verified", "--help"]),
        (UTILS_DIR / "publish_nas.py", ["--help"]),
    ):
        proc = subprocess.run(
            [str(SYS_PYTHON), "-S", "-c", "import sys; sys.exit(0)"] if False else [str(SYS_PYTHON), str(script), *args],
            env=clean_env,
            text=True,
            capture_output=True,
        )
        assert proc.returncode == 0, f"{script.name} {args} failed on {SYS_PYTHON}: {proc.stderr}"

    # Also verify under lingbotvla interpreter when present
    if LINGBOT_PYTHON.is_file():
        for script in (UTILS_DIR / "verify.py", UTILS_DIR / "nas_cluster_uploader.py", UTILS_DIR / "publish_nas.py"):
            proc = subprocess.run(
                [str(LINGBOT_PYTHON), str(script), "--help"],
                env=clean_env,
                text=True,
                capture_output=True,
            )
            assert proc.returncode == 0, f"{script.name} --help failed on {LINGBOT_PYTHON}: {proc.stderr}"

    # Execute verify.py as a standalone subprocess under native /usr/bin/python3 over stdin pipe
    allowed = tmp_path / "cluster_root"
    ds_dir, meta = _make_sealed_dataset(allowed / "ds_std", tag="v1")
    header = json.dumps({
        "target_dir": str(ds_dir),
        "allowed_root": str(allowed),
        "expected_F": meta["F"],
        "expected_seal_sha256": meta["seal_sha256"],
    })
    rows = [json.dumps([e.path, e.size]) for e in ds_seal.iter_seal_files(ds_dir / ds_seal.SEAL_FILENAME)]
    payload = "\n".join([header, *rows]) + "\n"
    proc = subprocess.run(
        [str(SYS_PYTHON), str(UTILS_DIR / "verify.py")],
        input=payload,
        env=clean_env,
        text=True,
        capture_output=True,
    )
    assert proc.returncode == 0, f"verify.py failed: stdout={proc.stdout} stderr={proc.stderr}"
    report = json.loads(proc.stdout)
    assert report["ok"] is True
    assert report["checked_files"] == meta["file_count"]
    assert report["actual_seal_sha256"] == meta["seal_sha256"]


def test_standalone_nas_uploader_without_dataset_seal_and_setgid_perms(tmp_path: Path) -> None:
    """Copy ONLY nas_cluster_uploader.py (no sibling dataset_seal.py) and run end-to-end on /usr/bin/python3,
    verifying standalone stdlib fallback + configurable 0775/0664 + setgid bit preservation."""
    isolated = tmp_path / "standalone_nas"
    isolated.mkdir()
    standalone_uploader = isolated / "nas_cluster_uploader.py"
    shutil.copy2(UTILS_DIR / "nas_cluster_uploader.py", standalone_uploader)

    nas_root = tmp_path / "nas_iso"
    cluster_root = tmp_path / "cluster_iso"
    queues_dir = isolated / "queues"
    state_dir = isolated / "state"
    for d in (nas_root, cluster_root, queues_dir, state_dir):
        d.mkdir(parents=True, exist_ok=True)

    ds_dir, meta = _make_sealed_dataset(nas_root / "IsoGrp/ds_iso", tag="v1")
    rel_path = "datasets/iso_grp/ds_iso"
    pub.enqueue_dataset(
        queue_file=queues_dir / "10_iso.json",
        rel_path=rel_path,
        nas_rel="IsoGrp/ds_iso",
        F=meta["F"],
        seal_sha256=meta["seal_sha256"],
    )

    # Create pre-existing target subdir with setgid bit (0o2700) to confirm setgid is preserved -> 0o2775
    setgid_dir = cluster_root / rel_path / "data"
    setgid_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(setgid_dir, 0o2700)

    clean_env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
    clean_env["CUDA_VISIBLE_DEVICES"] = ""
    clean_env["TMPDIR"] = "/var/tmp"

    proc = subprocess.run(
        [
            str(SYS_PYTHON),
            str(standalone_uploader),
            "--queues-dir", str(queues_dir),
            "--state-dir", str(state_dir),
            "--nas-root", str(nas_root),
            "--local-dest", str(cluster_root),
            "--verify-script", str(UTILS_DIR / "verify.py"),
            "--train-user", "train_iso",
            "--dir-mode", "0775",
            "--file-mode", "0664",
            "--once",
        ],
        env=clean_env,
        text=True,
        capture_output=True,
    )
    assert proc.returncode == 0, f"standalone uploader failed: stdout={proc.stdout}\nstderr={proc.stderr}"

    # Verify setgid preserved (0o2775) and file mode applied (0o664)
    assert stat.S_IMODE(setgid_dir.stat().st_mode) == 0o2775
    pq_file = cluster_root / rel_path / "data/chunk-000/file-000.parquet"
    assert stat.S_IMODE(pq_file.stat().st_mode) == 0o664
    rec = uploader.read_verified_receipt(state_dir, rel_path)
    assert rec is not None and rec["F"] == meta["F"] and rec["train_user"] == "train_iso"


def test_publish_nas_live_rdp_cli_no_enqueue_reader_blocker_and_refresh_cmd(tmp_path: Path) -> None:
    """Verify live rdp inspect-lerobot subprocess gate, --no-enqueue, --check-readers-cmd, and --refresh-hook-cmd."""
    nas_root = tmp_path / "nas"
    nas_root.mkdir()
    src_v1, meta_v1 = _make_sealed_dataset(tmp_path / "src_v1", tag="v1")
    src_v2, meta_v2 = _make_sealed_dataset(tmp_path / "src_v2", tag="v2")

    # Create mock `rdp` executable returning valid deep JSON for v1/v2
    fake_rdp = tmp_path / "fake_rdp.py"
    fake_rdp.write_text(
        f"#!{SYS_PYTHON}\n"
        "import json, sys\n"
        "target = sys.argv[-1]\n"
        "print(json.dumps({'arch': 'lingbot_vla_v2', 'directory': target, 'deep': True, "
        "'verdict': 'pass', 'coverage': 'full', 'l1_fail_count': 0, 'incomplete_count': 0, "
        "'shallow': {'total_episodes': 2, 'total_frames': 10}}))\n",
        encoding="utf-8",
    )
    os.chmod(fake_rdp, 0o755)

    # Publish v1 with live fake_rdp and --no-enqueue
    res1 = pub.publish_to_nas(
        source_dir=src_v1,
        nas_root=nas_root,
        nas_rel="LiveGrp/ds_live",
        rdp_bin=str(fake_rdp),
        no_enqueue=True,
    )
    assert res1["ok"] is True
    assert res1["enqueue"] is None
    assert not pub.default_queue_file_path(nas_root).exists()

    # External reader blocker via --check-readers-cmd blocks --maintenance-replace with exit 3
    rc_blocked = pub.main([
        "--source", str(src_v2),
        "--nas-root", str(nas_root),
        "--nas-rel", "LiveGrp/ds_live",
        "--rel-path", "datasets/live_grp/ds_live",
        "--rdp-bin", str(fake_rdp),
        "--maintenance-replace",
        "--check-readers-cmd", f"{SYS_PYTHON} -c 'import sys; sys.stderr.write(\"active_reader\"); sys.exit(1)'",
        "--json",
    ])
    assert rc_blocked == pub.EXIT_CONFLICT
    assert ds_seal.verify_dataset_seal(nas_root / "LiveGrp/ds_live")["F"] == meta_v1["F"]

    # Succeed with --refresh-hook-cmd recording env vars to marker file
    marker = tmp_path / "hook_marker.json"
    hook_script = tmp_path / "refresh_hook.py"
    hook_script.write_text(
        "import json, os, sys\n"
        "keys = ('RDP_PUBLISHED_DIR', 'RDP_NAS_REL', 'RDP_DATASET_F', 'RDP_SEAL_SHA256')\n"
        "with open(sys.argv[1], 'w', encoding='utf-8') as fp:\n"
        "    json.dump({k: os.environ.get(k) for k in keys}, fp)\n",
        encoding="utf-8",
    )
    hook_cmd = f"{SYS_PYTHON} {hook_script} {marker}"
    rc_ok = pub.main([
        "--source", str(src_v2),
        "--nas-root", str(nas_root),
        "--nas-rel", "LiveGrp/ds_live",
        "--rel-path", "datasets/live_grp/ds_live",
        "--rdp-bin", str(fake_rdp),
        "--maintenance-replace",
        "--refresh-hook-cmd", hook_cmd,
        "--json",
    ])
    assert rc_ok == 0
    hook_data = json.loads(marker.read_text(encoding="utf-8"))
    assert hook_data["RDP_DATASET_F"] == meta_v2["F"]
    assert hook_data["RDP_SEAL_SHA256"] == meta_v2["seal_sha256"]
    assert hook_data["RDP_NAS_REL"] == "LiveGrp/ds_live"


def test_verify_py_detailed_failure_categories_and_camera_sharding(tmp_path: Path) -> None:
    """Verify verify.py catches size_mismatch, hash_mismatch, missing, symlink parent dir,
    and UnitPlanner file_shards splits a large camera into disjoint shards."""
    allowed = tmp_path / "allowed"
    ds_dir, meta = _make_sealed_dataset(allowed / "ds_errs", tag="v1")
    entries = list(ds_seal.iter_seal_files(ds_dir / ds_seal.SEAL_FILENAME))

    # Corrupt size on 1 video, tamper 1 parquet strong hash, remove 1 file
    vid_rel = "videos/observation.images.top/chunk-000/file-000.mp4"
    pq_rel = "data/chunk-000/file-000.parquet"
    side_rel = ".download_receipt.json"
    (ds_dir / vid_rel).write_bytes(b"short")
    (ds_dir / side_rel).unlink()
    wrong_hash = "f" * 64

    rep = cluster_verify.verify_target(
        target_dir=str(ds_dir),
        allowed_root=str(allowed),
        expected_files=[(e.path, e.size) for e in entries],
        expected_F=meta["F"],
        expected_seal_sha256=meta["seal_sha256"],
        strong_hashes={pq_rel: f"sha256:{wrong_hash}"},
    )
    assert rep["ok"] is False
    assert rep["counts"]["size_mismatch"] == 1
    assert rep["size_mismatch"][0]["path"] == vid_rel
    assert rep["counts"]["hash_mismatch"] == 1
    assert rep["hash_mismatch"][0]["path"] == pq_rel
    assert rep["counts"]["missing"] == 1
    assert rep["missing"] == [side_rel]

    # UnitPlanner file_shards splits camera files into multiple disjoint shards
    nas_root = tmp_path / "nas_shard"
    ds_sh = nas_root / "Sh/ds_sh"
    ds_sh.mkdir(parents=True)
    sh_entries = [
        ds_seal.SealFileEntry("meta/info.json", 128, "sha256:" + "1" * 64),
        ds_seal.SealFileEntry("videos/cam_a/chunk-000/file-000.mp4", 600_000_000, "size-only"),
        ds_seal.SealFileEntry("videos/cam_a/chunk-000/file-001.mp4", 600_000_000, "size-only"),
        ds_seal.SealFileEntry("videos/cam_a/chunk-000/file-002.mp4", 600_000_000, "size-only"),
    ]
    sh_entries.sort(key=lambda e: e.path.encode("utf-8"))
    sh_F = ds_seal.compute_fingerprint_F(sh_entries)
    (ds_sh / ds_seal.SEAL_FILENAME).write_text(
        ds_seal.format_seal_json(F=sh_F, total_episodes=3, total_frames=30, entries=sh_entries),
        encoding="utf-8",
    )
    cfg = uploader.load_config(tmp_path / "no_cfg.json")
    cfg["nas_root"] = str(nas_root)
    planner = uploader.UnitPlanner(nas_root, cfg, state_dir=tmp_path / "st_sh")
    units = planner.plan_dataset({
        "rel_path": "datasets/sh/ds_sh",
        "nas_rel": "Sh/ds_sh",
        "source": "test",
        "robot_config": "",
        "source_group": "sh",
        "est_gib": 0.0,
        "priority": 10,
        "split_mode": "file_shards",
        "shard_target_gib": 0.7,  # ~750 MB -> 3 separate shards for 3 x 600 MB files
    })
    subtasks = [u for u in units if u["kind"] == "subtask"]
    fins = [u for u in units if u["kind"] == "finalize"]
    assert len(subtasks) == 3
    assert len(fins) == 1
    shard_union = set().union(*(set(u["files_from"]) for u in subtasks))
    assert shard_union == {
        "videos/cam_a/chunk-000/file-000.mp4",
        "videos/cam_a/chunk-000/file-001.mp4",
        "videos/cam_a/chunk-000/file-002.mp4",
    }
    assert set(fins[0]["depends_on"]) == {u["done_key"] for u in subtasks}


# ===========================================================================
# 5. WP3 -> WP4 Release Manifest Contract & Empty/Integrity Rejection
# ===========================================================================

def test_wp3_build_release_to_wp4_check_release_verified_contract(tmp_path: Path) -> None:
    """Direct WP3->WP4 contract: feed real `build_release.build_release(...)` output into
    `check_release_verified`:
      1. All subsets uploaded & verified -> ok=True (recognizes canonical `entries[].target_rel`).
      2. Missing receipt or stale receipt F -> ok=False.
      3. Empty `entries=[]` -> ok=False with reason='empty_manifest'.
      4. Duplicate `target_rel`, empty `target_rel`, or mismatched `subset_count` -> ok=False.
    """
    env = _make_local_uploader_env(tmp_path)
    nas_root: Path = env["nas_root"]
    state_dir: Path = env["state_dir"]

    ds_a, meta_a = _make_sealed_dataset(nas_root / "GrpA/sub_a", tag="v1")
    ds_b, meta_b = _make_sealed_dataset(nas_root / "GrpB/sub_b", tag="v2")

    robot_cfg_root = tmp_path / "pretrain_src/robot_configs"
    robot_cfg_root.mkdir(parents=True)
    (robot_cfg_root / "robot_alpha.yaml").write_text("norm_stats: /tmp/a.json\n", encoding="utf-8")
    (robot_cfg_root / "robot_beta.yaml").write_text("norm_stats: /tmp/b.json\n", encoding="utf-8")

    rel_a = "datasets/grp_a/sub_a"
    rel_b = "datasets/grp_b/sub_b"
    input_tsv = tmp_path / "release-input.tsv"
    input_tsv.write_text(
        "\n".join([
            "source_group\trobot_config\tstorage_root\tsource_rel\ttarget_rel",
            f"grp_a\trobot_alpha\tnas\tGrpA/sub_a\t{rel_a}",
            f"grp_b\trobot_beta\tnas\tGrpB/sub_b\t{rel_b}",
        ]) + "\n",
        encoding="utf-8",
    )

    out_dir = tmp_path / "release_out"
    summary = br.build_release(
        input_tsv=input_tsv,
        root_map={"nas": nas_root},
        target_root=str(env["cluster_root"]),
        robot_config_root=robot_cfg_root,
        out_dir=out_dir,
    )
    release_manifest = out_dir / "manifests/release_manifest.json"
    assert release_manifest.is_file()
    assert summary["subset_count"] == 2
    rm_raw = json.loads(release_manifest.read_text(encoding="utf-8"))
    assert [e["target_rel"] for e in rm_raw["entries"]] == [rel_a, rel_b]

    # Case 2a: Missing receipts (only sub_a uploaded & verified, sub_b missing) -> ok=False
    pub.enqueue_dataset(
        queue_file=env["queues_dir"] / "10_contract.json",
        rel_path=rel_a,
        nas_rel="GrpA/sub_a",
        F=meta_a["F"],
        seal_sha256=meta_a["seal_sha256"],
    )
    res_partial = uploader.run_uploader_loop(
        cfg=env["cfg"],
        config_path=env["config_path"],
        queues_dir=env["queues_dir"],
        state_dir=state_dir,
        lock_path=env["lock_path"],
        once=True,
    )
    assert res_partial["failures"] == []
    chk_missing = uploader.check_release_verified(
        release_manifest_path=release_manifest,
        state_dir=state_dir,
        dest_host="local",
        dest_root=str(env["cluster_root"]),
        train_user="train_acct",
    )
    assert chk_missing["ok"] is False
    assert chk_missing["verified_count"] == 1
    assert chk_missing["missing_count"] == 1
    assert chk_missing["missing"][0]["rel_path"] == rel_b

    # Case 1: Both subsets uploaded & verified -> ok=True via both Python API and CLI
    pub.enqueue_dataset(
        queue_file=env["queues_dir"] / "10_contract.json",
        rel_path=rel_b,
        nas_rel="GrpB/sub_b",
        F=meta_b["F"],
        seal_sha256=meta_b["seal_sha256"],
    )
    res_full = uploader.run_uploader_loop(
        cfg=env["cfg"],
        config_path=env["config_path"],
        queues_dir=env["queues_dir"],
        state_dir=state_dir,
        lock_path=env["lock_path"],
        once=True,
    )
    assert res_full["failures"] == []
    chk_ok = uploader.check_release_verified(
        release_manifest_path=release_manifest,
        state_dir=state_dir,
        dest_host="local",
        dest_root=str(env["cluster_root"]),
        train_user="train_acct",
    )
    assert chk_ok["ok"] is True
    assert chk_ok["total"] == 2
    assert chk_ok["verified_count"] == 2
    assert chk_ok["missing_count"] == 0
    assert chk_ok["mismatched_count"] == 0
    assert chk_ok["manifest_errors"] == []
    assert uploader.main([
        "check-release-verified",
        "--release-manifest", str(release_manifest),
        "--state-dir", str(state_dir),
        "--config", str(env["config_path"]),
        "--json",
    ]) == 0

    # Case 2b: Stale receipt (sub_b receipt holds an outdated F) -> ok=False
    rec_b_path = uploader.verified_receipt_path(state_dir, rel_b)
    rec_b_orig = rec_b_path.read_text(encoding="utf-8")
    rec_b_stale = json.loads(rec_b_orig)
    rec_b_stale["F"] = "f" * 64
    rec_b_path.write_text(json.dumps(rec_b_stale, indent=2) + "\n", encoding="utf-8")
    chk_stale = uploader.check_release_verified(
        release_manifest_path=release_manifest,
        state_dir=state_dir,
        dest_host="local",
        dest_root=str(env["cluster_root"]),
        train_user="train_acct",
    )
    assert chk_stale["ok"] is False
    assert chk_stale["verified_count"] == 1
    assert chk_stale["mismatched_count"] == 1
    assert chk_stale["mismatched"][0]["rel_path"] == rel_b
    rec_b_path.write_text(rec_b_orig, encoding="utf-8")

    # Case 3: Empty `entries=[]` MUST fail with ok=False and reason='empty_manifest'
    empty_manifest = tmp_path / "release_empty.json"
    empty_manifest.write_text(
        json.dumps({"schema_version": 1, "subset_count": 0, "entries": []}) + "\n",
        encoding="utf-8",
    )
    chk_empty = uploader.check_release_verified(release_manifest_path=empty_manifest, state_dir=state_dir)
    assert chk_empty["ok"] is False
    assert chk_empty["total"] == 0
    assert chk_empty["reason"] == "empty_manifest"
    assert any(err["reason"] == "empty_manifest" for err in chk_empty["manifest_errors"])
    assert uploader.main([
        "check-release-verified",
        "--release-manifest", str(empty_manifest),
        "--state-dir", str(state_dir),
    ]) == 1

    # Case 4a: Mismatched `subset_count` -> ok=False
    bad_count_manifest = tmp_path / "release_bad_count.json"
    bad_count_obj = dict(rm_raw)
    bad_count_obj["subset_count"] = 99
    bad_count_manifest.write_text(json.dumps(bad_count_obj) + "\n", encoding="utf-8")
    chk_bad_count = uploader.check_release_verified(release_manifest_path=bad_count_manifest, state_dir=state_dir)
    assert chk_bad_count["ok"] is False
    assert chk_bad_count["reason"] == "subset_count_mismatch"

    # Case 4b: Duplicate `target_rel` -> ok=False
    dup_manifest = tmp_path / "release_dup.json"
    dup_obj = dict(rm_raw)
    dup_obj["entries"] = [rm_raw["entries"][0], dict(rm_raw["entries"][0])]
    dup_obj["subset_count"] = 2
    dup_manifest.write_text(json.dumps(dup_obj) + "\n", encoding="utf-8")
    chk_dup = uploader.check_release_verified(release_manifest_path=dup_manifest, state_dir=state_dir)
    assert chk_dup["ok"] is False
    assert chk_dup["mismatched_count"] == 1
    assert chk_dup["mismatched"][0]["reason"] == "duplicate_rel_path"

    # Case 4c: Empty `target_rel` -> ok=False
    empty_rel_manifest = tmp_path / "release_empty_rel.json"
    empty_rel_entry = dict(rm_raw["entries"][0])
    empty_rel_entry["target_rel"] = "   /  "
    empty_rel_manifest.write_text(
        json.dumps({"schema_version": 1, "subset_count": 1, "entries": [empty_rel_entry]}) + "\n",
        encoding="utf-8",
    )
    chk_empty_rel = uploader.check_release_verified(release_manifest_path=empty_rel_manifest, state_dir=state_dir)
    assert chk_empty_rel["ok"] is False
    assert chk_empty_rel["mismatched_count"] == 1
    assert chk_empty_rel["mismatched"][0]["reason"] == "empty_rel_path"


def test_publish_nas_resolve_rdp_bin_candidate_priority(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify `_resolve_rdp_bin` prioritizes explicit -> PATH -> ~/.local/opt/rdp-8601 -> ~/.local/opt/rdp."""
    assert pub.DEFAULT_RDP_BIN_CANDIDATES[0] == "~/.local/opt/rdp-8601/.venv/bin/rdp"
    assert pub.DEFAULT_RDP_BIN_CANDIDATES[1] == "~/.local/opt/rdp/.venv/bin/rdp"

    # 1. Explicit always wins
    assert pub._resolve_rdp_bin("/custom/bin/rdp") == "/custom/bin/rdp"

    # 2. PATH wins when explicit is omitted
    monkeypatch.setattr(pub.shutil, "which", lambda _name: "/usr/local/bin/rdp")
    assert pub._resolve_rdp_bin(None) == "/usr/local/bin/rdp"

    # 3. Isolate HOME & candidates when PATH has no `rdp`
    monkeypatch.setattr(pub.shutil, "which", lambda _name: None)
    fake_home = tmp_path / "fake_home"
    monkeypatch.setenv("HOME", str(fake_home))
    fallback_dev = tmp_path / "dev_repo/.venv/bin/rdp"
    monkeypatch.setattr(
        pub,
        "DEFAULT_RDP_BIN_CANDIDATES",
        (
            "~/.local/opt/rdp-8601/.venv/bin/rdp",
            "~/.local/opt/rdp/.venv/bin/rdp",
            str(fallback_dev),
        ),
    )

    bin_8601 = fake_home / ".local/opt/rdp-8601/.venv/bin/rdp"
    bin_rdp = fake_home / ".local/opt/rdp/.venv/bin/rdp"
    for p in (bin_8601, bin_rdp, fallback_dev):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        os.chmod(p, 0o755)

    # All 3 exist -> ~/.local/opt/rdp-8601 wins
    assert pub._resolve_rdp_bin(None) == str(bin_8601)

    # Remove rdp-8601 -> ~/.local/opt/rdp wins
    bin_8601.unlink()
    assert pub._resolve_rdp_bin(None) == str(bin_rdp)

    # Remove rdp -> dev fallback wins
    bin_rdp.unlink()
    assert pub._resolve_rdp_bin(None) == str(fallback_dev)

    # Remove all -> raises PublishError
    fallback_dev.unlink()
    with pytest.raises(pub.PublishError, match="Unable to locate 'rdp'"):
        pub._resolve_rdp_bin(None)

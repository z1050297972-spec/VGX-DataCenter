#!/usr/bin/env python3
"""Pipelined batch converter for all 158 RoboDesk RoboMIND v1.2 tasks (LeRobot v2.1 -> LingBot v3.0).

Watches the download manifest on NAS, converts every task as soon as 100% of its source
files are complete and verified on disk, runs multi-GPU h264_nvenc (-bf 0 -g 4 -cq 23)
plus LingBot (lerobot 0.4.2 + torchcodec 0.6.0 approximate seek + DataLoader) verification,
and writes live progress to .convert_control_robomind/status.json.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
import concurrent.futures
import datetime as dt
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import sys
import threading
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
from convert_robomind_v21_to_v30 import (  # noqa: E402
    DEFAULT_LEROBOT06_PYTHON,
    DEFAULT_LINGBOT_PYTHON,
    DEFAULT_LINGBOT_REPO,
    check_nas_mount,
    convert_single_task,
    nfs_read_text,
    nfs_retry,
    nfs_safe_rmtree,
    nfs_safe_write_bytes,
)

LOGGER = logging.getLogger("batch_convert_robomind")
STOP = False


def now_iso() -> str:
    return dt.datetime.now().astimezone().isoformat()


def task_priority(robot: str, task: str) -> tuple:
    if robot == "franka_3rgb" and task in ("place_in_trash", "place_trash"):
        return (0, robot, task)
    order = {"agilex_3rgb": 1, "franka_fr3_dual": 2, "franka_3rgb": 3, "franka_1rgb": 4}
    return (order.get(robot, 9), robot, task)


def is_source_task_complete(src_base: Path, task_files: list[dict]) -> bool:
    if not task_files:
        return False
    # Fast reject on last and first file
    for probe in (task_files[-1], task_files[0]):
        pp = src_base / probe["path"]
        try:
            if nfs_retry(pp.stat).st_size != int(probe["bytes"]):
                return False
        except FileNotFoundError:
            return False

    # Check exact filename presence & zero .part files using pure READDIR (no per-file stat RPCs!).
    # Downloader only atomically renames .part -> final after exact byte-size + SHA-256 check,
    # and convert_single_task re-verifies every parquet row count & every mp4 frame count.
    by_dir: dict[str, list[str]] = defaultdict(list)
    for item in task_files:
        parent, name = item["path"].rsplit("/", 1)
        by_dir[parent].append(name)

    for parent, expected_names in by_dir.items():
        dpath = src_base / parent
        try:
            names = nfs_retry(lambda d=dpath: {e.name for e in os.scandir(d)})
        except FileNotFoundError:
            return False
        for name in expected_names:
            if name not in names or (name + ".part") in names:
                return False
    return True


def is_dst_task_complete(dst_task_dir: Path, done_marker: Path) -> dict | None:
    if not done_marker.is_file():
        return None
    info_path = dst_task_dir / "meta/info.json"
    if not info_path.is_file():
        return None
    try:
        marker = json.loads(nfs_read_text(done_marker))
        info = json.loads(nfs_read_text(info_path))
        if info.get("codebase_version") == "v3.0" and int(info.get("total_episodes", -1)) == int(marker.get("episodes", -2)):
            return marker
    except Exception:
        return None
    return None


class BatchConverter:
    def __init__(
        self,
        manifest_path: Path,
        src_base: Path,
        dst_root: Path,
        control_dir: Path,
        work_base: Path,
        *,
        task_workers: int,
        shard_workers: int,
        video_mode: str,
        cq: int,
        gop: int,
        watch_download: bool,
        max_retries: int,
        download_status_path: Path | None = None,
        cleanup_src_on_complete: bool = False,
    ):
        self.manifest_path = manifest_path
        self.src_base = src_base
        self.dst_root = dst_root
        self.control_dir = control_dir
        self.done_dir = control_dir / "done"
        self.status_path = control_dir / "status.json"
        self.work_base = work_base
        self.task_workers = task_workers
        self.shard_workers = shard_workers
        self.video_mode = video_mode
        self.cq = cq
        self.gop = gop
        self.watch_download = watch_download
        self.max_retries = max_retries
        self.download_status_path = download_status_path
        self.cleanup_src_on_complete = cleanup_src_on_complete
        self.raw_v21_cleaned_up = False
        self.raw_v21_cleaned_at: str | None = None
        self.started_at = now_iso()

        manifest = json.loads(nfs_read_text(manifest_path))
        self.repo_id = manifest["repo_id"]
        self.revision = manifest["revision"]

        grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
        for item in manifest["files"]:
            parts = item["path"].split("/")
            robot, task = parts[3], parts[4]
            grouped[(robot, task)].append(item)

        self.all_tasks: list[tuple[str, str]] = sorted(grouped.keys(), key=lambda rt: task_priority(rt[0], rt[1]))
        self.task_files = grouped

        self.lock = threading.Lock()
        self.status_write_lock = threading.Lock()
        self.completed: dict[tuple[str, str], dict] = {}
        self.failed: dict[tuple[str, str], dict] = {}
        self.attempts: dict[tuple[str, str], int] = defaultdict(int)
        self.in_progress: dict[tuple[str, str], dict] = {}
        self.run_durations: list[float] = []
        self.ready_count = 0
        self.waiting_count = 0

        nfs_retry(self.done_dir.mkdir, parents=True, exist_ok=True)
        nfs_retry(self.dst_root.mkdir, parents=True, exist_ok=True)
        self.work_base.mkdir(parents=True, exist_ok=True)

        # Recover already-converted tasks
        for rt in self.all_tasks:
            robot, task = rt
            dst_dir = self.dst_root / robot / task
            marker = self.done_dir / f"{robot}__{task}.json"
            rec = is_dst_task_complete(dst_dir, marker)
            if rec is not None:
                self.completed[rt] = rec
            elif (dst_dir / "meta/info.json").is_file():
                # Previously verified via CLI before marker existed -> inspect & adopt
                try:
                    info = json.loads(nfs_read_text(dst_dir / "meta/info.json"))
                    if (
                        info.get("codebase_version") == "v3.0"
                        and int(info.get("total_episodes", 0)) > 0
                        and "observation.state.joint_gripper" in info.get("features", {})
                    ):
                        rec = {
                            "src": str(self.src_base / "datasets/robomind-v1.2/data" / robot / task),
                            "dst": str(dst_dir),
                            "episodes": int(info["total_episodes"]),
                            "frames": int(info["total_frames"]),
                            "tasks": int(info["total_tasks"]),
                            "elapsed_s": 0.0,
                            "adopted_existing": True,
                            "verified_at": now_iso(),
                        }
                        nfs_safe_write_bytes(marker, (json.dumps(rec, indent=2) + "\n").encode("utf-8"))
                        self.completed[rt] = rec
                except Exception:
                    pass

        LOGGER.info(
            "BatchConverter initialized: %d total tasks, %d already converted, task_workers=%d, shard_workers=%d",
            len(self.all_tasks),
            len(self.completed),
            self.task_workers,
            self.shard_workers,
        )
        self.save_status()

    def save_status(self) -> None:
        with self.status_write_lock:
            with self.lock:
                total = len(self.all_tasks)
                done_n = len(self.completed)
                fail_n = len(self.failed)
                inprog_n = len(self.in_progress)

                by_robot = {}
                for r in sorted({rt[0] for rt in self.all_tasks}):
                    r_all = [rt for rt in self.all_tasks if rt[0] == r]
                    r_done = [rt for rt in r_all if rt in self.completed]
                    r_fail = [rt for rt in r_all if rt in self.failed]
                    r_inprog = [rt for rt in r_all if rt in self.in_progress]
                    by_robot[r] = {
                        "total_tasks": len(r_all),
                        "completed_tasks": len(r_done),
                        "failed_tasks": len(r_fail),
                        "in_progress_tasks": len(r_inprog),
                        "episodes_converted": sum(int(self.completed[rt].get("episodes", 0)) for rt in r_done),
                        "frames_converted": sum(int(self.completed[rt].get("frames", 0)) for rt in r_done),
                    }

                total_ep = sum(int(v.get("episodes", 0)) for v in self.completed.values())
                total_fr = sum(int(v.get("frames", 0)) for v in self.completed.values())
                avg_s = (sum(self.run_durations) / len(self.run_durations)) if self.run_durations else None
                rem_tasks = max(0, total - done_n - fail_n)
                eta_s = int(rem_tasks * avg_s / max(1, self.task_workers)) if avg_s is not None else None

                if done_n == total:
                    status = "completed"
                elif done_n + fail_n == total:
                    status = "completed_with_errors"
                elif STOP:
                    status = "paused"
                elif inprog_n > 0 or self.ready_count > 0:
                    status = "converting"
                else:
                    status = "waiting_for_download"

                payload = {
                    "status": status,
                    "repo_id": self.repo_id,
                    "revision": self.revision,
                    "src_base": str(self.src_base),
                    "dst_root": str(self.dst_root),
                    "video_mode": self.video_mode,
                    "cq": self.cq,
                    "gop": self.gop,
                    "task_workers": self.task_workers,
                    "shard_workers": self.shard_workers,
                    "cleanup_src_on_complete": self.cleanup_src_on_complete,
                    "raw_v21_cleaned_up": self.raw_v21_cleaned_up,
                    "raw_v21_cleaned_at": self.raw_v21_cleaned_at,
                    "started_at": self.started_at,
                    "updated_at": now_iso(),
                    "total_tasks": total,
                    "completed_tasks": done_n,
                    "failed_tasks": fail_n,
                    "in_progress_tasks": inprog_n,
                    "ready_pending_tasks": self.ready_count,
                    "waiting_download_tasks": self.waiting_count,
                    "percent_tasks": round(100.0 * done_n / max(total, 1), 2),
                    "total_episodes_converted": total_ep,
                    "total_frames_converted": total_fr,
                    "avg_seconds_per_task": round(avg_s, 1) if avg_s is not None else None,
                    "eta_seconds": eta_s,
                    "active": list(self.in_progress.values()),
                    "by_robot": by_robot,
                    "failed_list": [
                        {"task": f"{rt[0]}/{rt[1]}", **info} for rt, info in sorted(self.failed.items())
                    ],
                }
                if status in ("completed", "completed_with_errors"):
                    payload["finished_at"] = now_iso()

            nfs_safe_write_bytes(self.status_path, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))

    def _cleanup_raw_v21_if_verified(self) -> None:
        if not self.cleanup_src_on_complete or STOP:
            return
        if len(self.completed) != len(self.all_tasks) or self.failed or not self.all_tasks:
            return

        src_res = self.src_base.expanduser().resolve(strict=False)
        dst_res = self.dst_root.expanduser().resolve(strict=False)
        ctrl_res = self.control_dir.expanduser().resolve(strict=False)
        manifest_res = self.manifest_path.expanduser().resolve(strict=False)

        # Strict safety guards before deleting temporary raw v2.1 source directory
        if src_res.name != ".tmp_robomind_v21" or src_res.parent != Path("/mnt/nas_platform"):
            LOGGER.error("Refusing to clean up unexpected src_base path: %s", src_res)
            return
        if (
            src_res == dst_res
            or src_res in dst_res.parents
            or src_res in ctrl_res.parents
            or src_res in manifest_res.parents
        ):
            LOGGER.error("Refusing to clean up src_base=%s because dst/control/manifest overlaps it", src_res)
            return

        # Re-verify every converted task on disk (meta/info.json v3.0 + done marker)
        missing = []
        for robot, task in self.all_tasks:
            dst_dir = self.dst_root / robot / task
            marker = self.done_dir / f"{robot}__{task}.json"
            if is_dst_task_complete(dst_dir, marker) is None:
                missing.append(f"{robot}/{task}")
        if missing:
            LOGGER.error(
                "Refusing to clean up %s: %d tasks failed final on-disk v3.0 verification (e.g. %s)",
                src_res,
                len(missing),
                missing[:5],
            )
            return

        # Give the downloader up to 60s to flush its final completed status before removing src_base
        if self.download_status_path is not None and self.download_status_path.is_file():
            deadline = time.monotonic() + 60.0
            while time.monotonic() < deadline:
                try:
                    dl_st = json.loads(self.download_status_path.read_text(encoding="utf-8"))
                    if dl_st.get("status") == "completed":
                        break
                except Exception:
                    pass
                time.sleep(2.0)

        if not src_res.exists():
            with self.lock:
                self.raw_v21_cleaned_up = True
                self.raw_v21_cleaned_at = self.raw_v21_cleaned_at or now_iso()
            LOGGER.info("Temporary raw v2.1 directory already removed: %s", src_res)
            return

        LOGGER.info(
            "All %d/%d tasks converted and LingBot-verified; removing temporary raw v2.1 directory: %s",
            len(self.completed),
            len(self.all_tasks),
            src_res,
        )
        nfs_safe_rmtree(src_res)
        if not src_res.exists():
            with self.lock:
                self.raw_v21_cleaned_up = True
                self.raw_v21_cleaned_at = now_iso()
            LOGGER.info("Successfully removed temporary raw v2.1 directory: %s", src_res)
        else:
            LOGGER.error("Temporary raw v2.1 directory still exists after cleanup attempt: %s", src_res)

    def _convert_one(self, worker_slot: int, rt: tuple[str, str]) -> None:
        robot, task = rt
        src_dir = self.src_base / "datasets/robomind-v1.2/data" / robot / task
        dst_dir = self.dst_root / robot / task
        marker = self.done_dir / f"{robot}__{task}.json"
        work_dir = self.work_base / f"{robot}__{task}"
        gpu_id = worker_slot % 2  # 2x RTX 3090

        with self.lock:
            self.in_progress[rt] = {
                "task": f"{robot}/{task}",
                "gpu_id": gpu_id,
                "started_at": now_iso(),
            }
        self.save_status()

        try:
            res = convert_single_task(
                src_dir,
                dst_dir,
                work_dir=work_dir,
                video_mode=self.video_mode,
                cq=self.cq,
                gop=self.gop,
                workers=self.shard_workers,
                gpu_id=gpu_id,
                resume=True,
                verify=True,
                verify_lerobot06=False,  # LingBot (lerobot 0.4.2 + torchcodec 0.6.0 + DataLoader) verified on EVERY task
                check_shard_seek=True,
                overwrite=True,
                keep_string_features=True,
                lingbot_python=DEFAULT_LINGBOT_PYTHON,
                lerobot06_python=DEFAULT_LEROBOT06_PYTHON,
                lingbot_repo=DEFAULT_LINGBOT_REPO,
            )
            res["verified_at"] = now_iso()
            res["gpu_id"] = gpu_id
            nfs_safe_write_bytes(marker, (json.dumps(res, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            with self.lock:
                self.in_progress.pop(rt, None)
                self.failed.pop(rt, None)
                self.completed[rt] = res
                self.run_durations.append(float(res["elapsed_s"]))
            LOGGER.info(
                "CONVERTED [%d/%d] %s/%s (%d ep, %d frames, %.1fs, gpu=%d)",
                len(self.completed),
                len(self.all_tasks),
                robot,
                task,
                res["episodes"],
                res["frames"],
                res["elapsed_s"],
                gpu_id,
            )
        except Exception as exc:
            LOGGER.exception("FAILED converting %s/%s: %s", robot, task, exc)
            # Clean any broken staging folder so retry starts clean
            staging = dst_dir.with_name(f".{dst_dir.name}.incoming")
            try:
                nfs_safe_rmtree(staging)
            except Exception:
                pass
            with self.lock:
                self.in_progress.pop(rt, None)
                self.attempts[rt] += 1
                if self.attempts[rt] >= self.max_retries:
                    self.failed[rt] = {
                        "attempts": self.attempts[rt],
                        "error": str(exc)[-350:],
                        "time": now_iso(),
                    }
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)
            self.save_status()

    def run(self) -> int:
        active_futs: dict[concurrent.futures.Future, tuple[int, tuple[str, str]]] = {}
        free_slots = list(range(self.task_workers))

        last_scan_mono = 0.0
        cached_ready: list[tuple[str, str]] = []
        with concurrent.futures.ThreadPoolExecutor(max_workers=self.task_workers) as pool:
            while not STOP:
                # Reap completed futures
                done_futs = [f for f in active_futs if f.done()]
                for f in done_futs:
                    slot, rt = active_futs.pop(f)
                    free_slots.append(slot)
                    try:
                        f.result()
                    except Exception:
                        pass

                with self.lock:
                    remaining = [
                        rt
                        for rt in self.all_tasks
                        if rt not in self.completed and rt not in self.failed and rt not in self.in_progress
                    ]

                if not remaining and not active_futs:
                    break

                # Drop any stale entries from cached_ready
                rem_set = set(remaining)
                cached_ready = [rt for rt in cached_ready if rt in rem_set]

                now_m = time.monotonic()
                need_scan = (bool(free_slots) and not cached_ready) or (now_m - last_scan_mono >= 30.0)
                if need_scan:
                    ready = []
                    waiting = 0
                    for rt in remaining:
                        if is_source_task_complete(self.src_base, self.task_files[rt]):
                            ready.append(rt)
                        else:
                            waiting += 1
                    cached_ready = ready
                    last_scan_mono = time.monotonic()
                    with self.lock:
                        self.ready_count = len(cached_ready)
                        self.waiting_count = waiting

                while free_slots and cached_ready and not STOP:
                    slot = free_slots.pop(0)
                    rt = cached_ready.pop(0)
                    with self.lock:
                        self.ready_count = len(cached_ready)
                    fut = pool.submit(self._convert_one, slot, rt)
                    active_futs[fut] = (slot, rt)

                self.save_status()

                if not active_futs and not cached_ready:
                    if not self.watch_download:
                        LOGGER.info("No more ready tasks and --watch-download is off; exiting.")
                        break
                    time.sleep(15.0)
                else:
                    time.sleep(2.0)

            # Wait for in-flight tasks on graceful stop
            for f in list(active_futs):
                f.result()

        self._cleanup_raw_v21_if_verified()
        self.save_status()
        LOGGER.info(
            "BatchConverter finished: completed=%d/%d, failed=%d, raw_v21_cleaned_up=%s",
            len(self.completed),
            len(self.all_tasks),
            len(self.failed),
            self.raw_v21_cleaned_up,
        )
        return 0 if not self.failed else 1


def handle_stop(signum, frame):
    global STOP
    STOP = True


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    p = argparse.ArgumentParser(description="Pipelined batch converter for RoboDesk RoboMIND v1.2 -> LingBot v3.0")
    p.add_argument(
        "--manifest",
        type=Path,
        default=Path("/home/shawn/.t3/scratch/2026-11-28-huggingface-pick-and-place-551afcda/nas_control/robomind_download/manifest.json"),
    )
    p.add_argument("--src-base", type=Path, default=Path("/mnt/nas_platform/.tmp_robomind_v21"))
    p.add_argument("--dst-root", type=Path, default=Path("/mnt/nas_platform/robomind_v1.2"))
    p.add_argument(
        "--control-dir",
        type=Path,
        default=Path("/home/shawn/.t3/scratch/2026-11-28-huggingface-pick-and-place-551afcda/nas_control/robomind_convert"),
    )
    p.add_argument(
        "--download-status",
        type=Path,
        default=Path("/home/shawn/.t3/scratch/2026-11-28-huggingface-pick-and-place-551afcda/nas_control/robomind_download/status.json"),
    )
    p.add_argument("--cleanup-src-on-complete", action="store_true", default=False)
    p.add_argument("--work-base", type=Path, default=Path.home() / ".cache/robodesk_robomind_v30")
    p.add_argument("--task-workers", type=int, default=2)
    p.add_argument("--shard-workers", type=int, default=3)
    p.add_argument("--video-mode", choices=("h264-nvenc", "libx264", "hevc-nvenc"), default="h264-nvenc")
    p.add_argument("--cq", type=int, default=28)
    p.add_argument("--gop", type=int, default=4)
    p.add_argument("--watch-download", action="store_true", default=True)
    p.add_argument("--max-retries", type=int, default=3)
    args = p.parse_args()

    check_nas_mount(args.dst_root)
    signal.signal(signal.SIGTERM, handle_stop)
    signal.signal(signal.SIGINT, handle_stop)

    conv = BatchConverter(
        args.manifest,
        args.src_base,
        args.dst_root,
        args.control_dir,
        args.work_base,
        task_workers=args.task_workers,
        shard_workers=args.shard_workers,
        video_mode=args.video_mode,
        cq=args.cq,
        gop=args.gop,
        watch_download=args.watch_download,
        max_retries=args.max_retries,
        download_status_path=args.download_status,
        cleanup_src_on_complete=args.cleanup_src_on_complete,
    )
    return conv.run()


if __name__ == "__main__":
    raise SystemExit(main())

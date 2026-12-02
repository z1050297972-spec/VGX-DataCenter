"""面向 23,734 集 / 9.4 TB EgoSuite 的逐集流式批量转换与 NAS 原子上传流水线。

设计原则（借鉴 agibot2lerobot / agibot2026 生产经验）：
1. 本地暂存强制落真实 NVMe（默认拦截 tmpfs），单集转完立即上传 NAS 并删除本地暂存，
   常驻本地占用始终控制在 `workers × ~200-500 MB`（< 2 GiB）。
2. 目标目录结构严格保持 `<publish_root>/<源任务目录名>/<mcap文件名>/`，不写多余溯源或指纹文件。
3. 进程池固定 `mp_context="spawn"` + `max_tasks_per_child=20`，彻底回收 PyArrow/Protobuf/Zstd/glibc C 堆；
   支持按物理磁盘设备号 `st_dev` 交错限流（双机械盘同时顺序读，避免单盘寻道抖动）。
4. 派发前检查 `/proc/meminfo` `MemAvailable >= min_free_mem_mb`（默认 2048 MiB）与本地/NAS 剩余空间，
   内存偏紧时背压等待在途集完成释放，绝不拖垮 30 GiB 主机。
5. O(1) 追加式 WAL `journal.jsonl`（fsync + 掉电半行自动截断），配合 NAS 已发布目录自动跳过，
   任意时刻 Ctrl+C / 断电 / NAS 抖动重跑同一命令即可无痛续跑；基础设施权限/NFS 错误立即中止不静默跳过。
"""

from __future__ import annotations

import collections
import json
import os
import shutil
import signal
import sys
import time
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, wait
from dataclasses import dataclass
from multiprocessing import get_context
from pathlib import Path
from typing import Any

from . import convert, discover, fsio, publish

# 每个 worker 子进程处理 20 条后退出轮换，把 glibc/PyArrow/zstd C 堆 100% 归还给操作系统
WORKER_MAX_TASKS_PER_CHILD = 20
DEFAULT_WORK_ROOT = Path.home() / ".cache" / "egopro2lerobot"
DEFAULT_MIN_LOCAL_FREE_GB = 4.0
DEFAULT_MIN_NAS_FREE_GB = 10.0
DEFAULT_MIN_FREE_MEM_MB = 2048.0
_MEM_BACKPRESSURE_TIMEOUT_S = 60.0


@dataclass(frozen=True)
class StreamConfig:
    """批处理流水线运行配置。"""

    raw_roots: list[Path]
    publish_root: Path
    work_root: Path = DEFAULT_WORK_ROOT
    tasks: set[str] | None = None
    workers: int = 2
    max_per_disk: int = 0  # 0 表示自动：多盘默认每盘 1 并发，单盘跟随 workers（最高 2）
    max_episodes: int | None = None
    verify_hash: bool = False
    allow_tmpfs_work: bool = False
    min_local_free_gb: float = DEFAULT_MIN_LOCAL_FREE_GB
    min_nas_free_gb: float = DEFAULT_MIN_NAS_FREE_GB
    min_free_mem_mb: float = DEFAULT_MIN_FREE_MEM_MB
    max_hand_bad_ratio: float | None = None
    max_hand_bad_streak: int | None = None
    fail_fast: bool = False


def _append_journal(journal_path: Path, record: dict[str, Any]) -> None:
    """O(1) 追加单条 JSONL 断点并 fsync。"""
    journal_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False) + "\n"
    with journal_path.open("a", encoding="utf-8") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())


def replay_journal(journal_path: Path) -> tuple[set[tuple[str, str]], set[tuple[str, str]], int]:
    """回放 WAL 断点日志，返回 (completed_keys, skipped_keys, truncated_tail_lines)。

    仅保留轻量 (task_dir_name, file_uuid) 集合，23,734 条仅占约 3 MB 内存；
    若尾行因掉电/强杀未写完整，自动截断尾行保持日志健康。
    """
    completed: set[tuple[str, str]] = set()
    skipped: set[tuple[str, str]] = set()
    if not journal_path.is_file():
        return completed, skipped, 0

    raw = journal_path.read_bytes()
    if not raw:
        return completed, skipped, 0

    lines = raw.splitlines(keepends=True)
    valid_end = 0
    truncated = 0
    for idx, raw_line in enumerate(lines):
        is_last = idx == len(lines) - 1
        if not raw_line.endswith(b"\n") and is_last:
            truncated += 1
            break
        try:
            rec = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            if is_last:
                truncated += 1
                break
            raise fsio.ToolError(
                f"断点日志中间行损坏（{journal_path} 第 {idx + 1} 行）：{error}"
            ) from error
        op = rec.get("op")
        key = (str(rec.get("task", "")), str(rec.get("uuid", "")))
        if op == "complete":
            completed.add(key)
        elif op == "skip":
            skipped.add(key)
        valid_end += len(raw_line)

    if truncated:
        with journal_path.open("r+b") as f:
            f.truncate(valid_end)
            f.flush()
            os.fsync(f.fileno())
    return completed, skipped, truncated


def _process_one_episode_worker(job: dict[str, Any]) -> dict[str, Any]:
    """独立 spawn 子进程：本地 NVMe 转换 + 自检 -> 原子上传 NAS -> 立即清理本地暂存。"""
    mcap_path = Path(job["mcap_path"])
    task_dir_name = str(job["task_dir_name"])
    file_uuid = str(job["file_uuid"])
    stage_root = Path(job["stage_root"])
    publish_root = Path(job["publish_root"])
    verify_hash = bool(job["verify_hash"])
    min_nas_free_bytes = int(job["min_nas_free_bytes"])
    max_hand_bad_ratio = job["max_hand_bad_ratio"]
    max_hand_bad_streak = job["max_hand_bad_streak"]

    # 子进程忽略 SIGINT，由主进程统一协调优雅退出并清理暂存
    signal.signal(signal.SIGINT, signal.SIG_IGN)

    dest_ep_dir = publish_root / task_dir_name / file_uuid
    stage_dir = stage_root / f"p{os.getpid()}_{file_uuid}"

    try:
        # 先检查目标是否已完整发布（防止并发或历史已发布未入 WAL 时重复转换）
        info_path = dest_ep_dir / "meta" / "info.json"
        if fsio.retry_nfs(lambda: info_path.is_file(), refresh_path=info_path):
            return {
                "status": "already_published",
                "task": task_dir_name,
                "uuid": file_uuid,
            }

        shutil.rmtree(stage_dir, ignore_errors=True)
        res = convert.convert_episode_into_staging(
            mcap_path,
            stage_dir,
            task_dir_name=task_dir_name,
            max_hand_bad_ratio=max_hand_bad_ratio,
            max_hand_bad_streak=max_hand_bad_streak,
        )
        if res.skipped_reason is not None:
            return {
                "status": "skip",
                "task": task_dir_name,
                "uuid": file_uuid,
                "reason": res.skipped_reason,
                "frames": res.total_frames,
                "hand_bad": res.hand_bad_frame_count,
            }

        t_up = time.monotonic()
        file_cnt, uploaded_bytes = publish.publish_episode_dir(
            stage_dir,
            dest_ep_dir,
            verify_hash=verify_hash,
            min_free_bytes=min_nas_free_bytes,
        )
        upload_s = time.monotonic() - t_up

        return {
            "status": "complete",
            "task": task_dir_name,
            "uuid": file_uuid,
            "episode_uuid": res.episode_uuid,
            "fps": res.fps,
            "frames": res.total_frames,
            "hand_bad": res.hand_bad_frame_count,
            "src_bytes": res.source_bytes,
            "out_bytes": uploaded_bytes,
            "files": file_cnt,
            "convert_s": round(res.elapsed_s, 2),
            "upload_s": round(upload_s, 2),
        }
    except FileExistsError:
        # 偶发并发/续跑边界：目标已完整存在则视为已发布，否则视为存储冲突
        if fsio.retry_nfs(lambda: (dest_ep_dir / "meta" / "info.json").is_file(), refresh_path=dest_ep_dir):
            return {"status": "already_published", "task": task_dir_name, "uuid": file_uuid}
        return {
            "status": "infra_error",
            "task": task_dir_name,
            "uuid": file_uuid,
            "error": f"目标目录已存在但缺少 meta/info.json（疑似残缺目录），拒绝覆盖：{dest_ep_dir}",
        }
    except Exception as error:  # noqa: BLE001
        if fsio.is_infra_io_error(error):
            return {
                "status": "infra_error",
                "task": task_dir_name,
                "uuid": file_uuid,
                "error": f"{type(error).__name__}: {error}",
            }
        return {
            "status": "skip",
            "task": task_dir_name,
            "uuid": file_uuid,
            "reason": f"{type(error).__name__}: {error}",
        }
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)
        fsio.trim_process_memory()


def _log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def run_stream(cfg: StreamConfig) -> dict[str, Any]:
    """执行批量流式转换与 NAS 发布，返回统计摘要。"""
    if cfg.workers < 1:
        raise fsio.ToolError(f"--workers 必须 >= 1，收到 {cfg.workers}")

    work_root = cfg.work_root.expanduser().resolve()
    work_root.mkdir(parents=True, exist_ok=True)
    fsio.ensure_non_tmpfs(work_root, allow_tmpfs=cfg.allow_tmpfs_work)

    publish_root = cfg.publish_root.expanduser().resolve()
    fsio.ensure_writable_destination(publish_root)

    min_local_bytes = int(cfg.min_local_free_gb * (1024**3))
    min_nas_bytes = int(cfg.min_nas_free_gb * (1024**3))

    local_free = fsio.free_bytes(work_root)
    if local_free < min_local_bytes:
        raise fsio.InfraIOError(
            f"本地暂存盘空间不足：{work_root} 仅剩 {fsio.human_bytes(local_free)}，"
            f"要求至少 {fsio.human_bytes(min_local_bytes)}"
        )
    nas_free = fsio.free_bytes(publish_root)
    if nas_free < min_nas_bytes:
        raise fsio.InfraIOError(
            f"目标发布盘空间不足：{publish_root} 仅剩 {fsio.human_bytes(nas_free)}，"
            f"要求至少 {fsio.human_bytes(min_nas_bytes)}"
        )

    items, scan_skipped = discover.discover_mcaps(cfg.raw_roots, tasks=cfg.tasks)
    if not items:
        _log("未发现可转换的 .mcap 文件。")
        return {"total_discovered": 0, "completed": 0, "skipped": 0, "already_done": 0}

    journal_path = work_root / "journal.jsonl"
    stage_root = work_root / "stage"
    # 清理上次异常退出遗留的本地暂存目录
    if stage_root.exists():
        shutil.rmtree(stage_root, ignore_errors=True)
    stage_root.mkdir(parents=True, exist_ok=True)

    done_keys, skip_keys, truncated = replay_journal(journal_path)
    if truncated:
        _log(f"[WAL] 检测到 {truncated} 行掉电半截记录，已自动截断恢复。")

    pending_by_disk: dict[int, collections.deque[discover.McapItem]] = collections.defaultdict(
        collections.deque
    )
    already_done = 0
    for it in items:
        key = (it.task_dir_name, it.file_uuid)
        if key in done_keys or key in skip_keys:
            already_done += 1
            continue
        pending_by_disk[it.st_dev].append(it)

    disk_order = sorted(pending_by_disk.keys())
    num_disks = max(1, len(disk_order))
    if cfg.max_per_disk > 0:
        max_per_disk = cfg.max_per_disk
    else:
        # 自动限流：双盘默认每盘 1 并发（双盘合计 2 并发零寻道）；单盘跟随 workers（最高 2）
        max_per_disk = 1 if num_disks >= 2 else min(cfg.workers, 2)

    pending_total = sum(len(q) for q in pending_by_disk.values())
    if cfg.max_episodes is not None:
        target_run = min(pending_total, cfg.max_episodes)
    else:
        target_run = pending_total

    _log(
        f"开始流式转换：发现 {len(items)} 条 MCAP（源盘 {num_disks} 块，WAL 已跳过 {already_done} 条，"
        f"忽略未完成/0字节 {len(scan_skipped['incomplete']) + len(scan_skipped['zero_bytes'])} 条），"
        f"本次计划处理 {target_run} 条 | workers={cfg.workers} max_per_disk={max_per_disk} "
        f"verify_hash={cfg.verify_hash} work={work_root} -> publish={publish_root}"
    )

    if target_run == 0:
        return {
            "total_discovered": len(items),
            "completed": 0,
            "already_published": 0,
            "skipped": 0,
            "already_done": already_done,
            "interrupted": False,
        }

    stop_requested = False
    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)

    def _on_signal(signum: int, _frame: Any) -> None:
        nonlocal stop_requested
        if not stop_requested:
            stop_requested = True
            _log(f"\n收到信号 {signum}，停止派发新集，等待当前在途集安全落盘后退出（再按一次强制退出）...")
        else:
            raise KeyboardInterrupt

    signal.signal(signal.SIGINT, _on_signal)
    signal.signal(signal.SIGTERM, _on_signal)

    # in_flight: Future -> (st_dev, McapItem)
    in_flight: dict[Future[dict[str, Any]], tuple[int, discover.McapItem]] = {}
    active_per_disk: collections.Counter[int] = collections.Counter()
    rr_idx = 0

    dispatched = 0
    cnt_complete = 0
    cnt_already_pub = 0
    cnt_skip = 0
    total_src_bytes = 0
    total_out_bytes = 0
    t_start = time.monotonic()

    def _collect_finished(done_futs: set[Future[dict[str, Any]]]) -> None:
        nonlocal cnt_complete, cnt_already_pub, cnt_skip, total_src_bytes, total_out_bytes
        for fut in done_futs:
            dev, item = in_flight.pop(fut)
            active_per_disk[dev] -= 1
            res = fut.result()
            status = res["status"]
            if status == "infra_error":
                raise fsio.InfraIOError(
                    f"[{res['task']}/{res['uuid']}] 存储/权限 I/O 故障：{res['error']}。"
                    "已保留全部已完成集与 WAL 断点，排查后重跑同一命令即可续跑。"
                )
            if status == "already_published":
                cnt_already_pub += 1
                _append_journal(
                    journal_path,
                    {"op": "complete", "task": res["task"], "uuid": res["uuid"], "note": "already_published"},
                )
                continue
            if status == "skip":
                cnt_skip += 1
                _append_journal(
                    journal_path,
                    {"op": "skip", "task": res["task"], "uuid": res["uuid"], "reason": res["reason"]},
                )
                _log(f"  [SKIP] {res['task']}/{res['uuid']}：{res['reason']}")
                if cfg.fail_fast:
                    raise fsio.ToolError(f"--fail-fast 命中跳过集：{res['task']}/{res['uuid']}：{res['reason']}")
                continue

            cnt_complete += 1
            total_src_bytes += int(res["src_bytes"])
            total_out_bytes += int(res["out_bytes"])
            _append_journal(
                journal_path,
                {
                    "op": "complete",
                    "task": res["task"],
                    "uuid": res["uuid"],
                    "episode_uuid": res["episode_uuid"],
                    "frames": res["frames"],
                    "fps": res["fps"],
                    "hand_bad": res["hand_bad"],
                    "out_bytes": res["out_bytes"],
                },
            )
            done_now = cnt_complete + cnt_already_pub + cnt_skip
            mem_now = fsio.available_mem_mb()
            mem_txt = f" mem_avail={mem_now/1024:.1f}G" if mem_now is not None else ""
            _log(
                f"  [{done_now}/{target_run}] OK {res['task']}/{res['uuid']} "
                f"({res['frames']}f@{res['fps']}fps, bad={res['hand_bad']}, "
                f"{fsio.human_bytes(res['out_bytes'])}, conv={res['convert_s']}s up={res['upload_s']}s{mem_txt})"
            )

    def _pick_next_item() -> discover.McapItem | None:
        nonlocal rr_idx
        if not disk_order:
            return None
        for _ in range(len(disk_order)):
            dev = disk_order[rr_idx % len(disk_order)]
            rr_idx += 1
            q = pending_by_disk[dev]
            if q and active_per_disk[dev] < max_per_disk:
                return q.popleft()
        return None

    def _has_remaining() -> bool:
        return dispatched < target_run and any(pending_by_disk[d] for d in disk_order)

    def _wait_memory_and_space() -> None:
        """派发前核查可用内存与本地 NVMe 空间，避免推高 Swap/触发 OOM Killer。"""
        waited_since: float | None = None
        while True:
            local_avail = fsio.free_bytes(work_root)
            if local_avail < min_local_bytes:
                if in_flight:
                    done, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                    _collect_finished(done)
                    continue
                raise fsio.InfraIOError(
                    f"本地暂存盘剩余空间低于下限（{fsio.human_bytes(local_avail)} < {fsio.human_bytes(min_local_bytes)}）"
                )

            avail_mb = fsio.available_mem_mb()
            if avail_mb is None or avail_mb >= cfg.min_free_mem_mb:
                return

            if in_flight:
                _log(
                    f"  [内存背压] 当前可用内存 {avail_mb:.0f} MiB < 阈值 {cfg.min_free_mem_mb:.0f} MiB，"
                    f"等待在途 {len(in_flight)} 集完成后释放..."
                )
                done, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                _collect_finished(done)
                continue

            now = time.monotonic()
            if waited_since is None:
                waited_since = now
                _log(
                    f"  [内存背压] 可用内存 {avail_mb:.0f} MiB 低于 {cfg.min_free_mem_mb:.0f} MiB，暂停等待释放..."
                )
            elif now - waited_since >= _MEM_BACKPRESSURE_TIMEOUT_S:
                raise fsio.InfraIOError(
                    f"主机可用内存持续不足（{avail_mb:.0f} MiB < {cfg.min_free_mem_mb:.0f} MiB 超过 "
                    f"{_MEM_BACKPRESSURE_TIMEOUT_S:.0f}s），为防止触发 OOM 已暂停并保留 WAL 断点。"
                )
            time.sleep(2.0)

    try:
        with ProcessPoolExecutor(
            max_workers=cfg.workers,
            mp_context=get_context("spawn"),
            max_tasks_per_child=WORKER_MAX_TASKS_PER_CHILD,
        ) as pool:
            while not stop_requested and _has_remaining():
                while not stop_requested and len(in_flight) < cfg.workers and _has_remaining():
                    _wait_memory_and_space()
                    if stop_requested:
                        break
                    item = _pick_next_item()
                    if item is None:
                        break
                    job = {
                        "mcap_path": str(item.path),
                        "task_dir_name": item.task_dir_name,
                        "file_uuid": item.file_uuid,
                        "stage_root": str(stage_root),
                        "publish_root": str(publish_root),
                        "verify_hash": cfg.verify_hash,
                        "min_nas_free_bytes": min_nas_bytes,
                        "max_hand_bad_ratio": cfg.max_hand_bad_ratio,
                        "max_hand_bad_streak": cfg.max_hand_bad_streak,
                    }
                    fut = pool.submit(_process_one_episode_worker, job)
                    in_flight[fut] = (item.st_dev, item)
                    active_per_disk[item.st_dev] += 1
                    dispatched += 1

                if in_flight:
                    done, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                    _collect_finished(done)

            # 排空剩余在途任务
            while in_flight:
                done, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                _collect_finished(done)
    finally:
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)
        shutil.rmtree(stage_root, ignore_errors=True)

    elapsed = time.monotonic() - t_start
    speed = (total_src_bytes / 1e6) / max(elapsed, 1e-6)
    summary = {
        "total_discovered": len(items),
        "already_done": already_done,
        "completed": cnt_complete,
        "already_published": cnt_already_pub,
        "skipped": cnt_skip,
        "total_src_bytes": total_src_bytes,
        "total_out_bytes": total_out_bytes,
        "elapsed_s": round(elapsed, 2),
        "throughput_mb_s": round(speed, 1),
        "interrupted": stop_requested,
        "journal_path": str(journal_path),
    }
    _log(
        f"批处理结束：新完成 {cnt_complete}，已发布跳过 {cnt_already_pub}，坏集/过滤跳过 {cnt_skip}，"
        f"耗时 {elapsed:.1f}s，吞吐 {speed:.1f} MB/s"
        + ("（用户中断，断点已保存）" if stop_requested else "")
    )
    return summary

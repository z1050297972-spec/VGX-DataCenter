"""按任务解压 AgiBot World 的 tar 归档。

- 观测归档按任务存放，整包解压到 observations/<任务>/。
- 本体感知归档是所有任务共用的大包，只取出所请求任务的成员；第一次会扫一遍包头并缓存成员位置，
  之后再解别的任务不用重扫。
- 每个文件先写 .part 再改名；已存在且大小一致的文件跳过，所以中断后重跑是安全的。
- 解压前检查剩余空间；每个任务记一份清单（这次是谁解压出来的），供之后清理用。
"""

from __future__ import annotations

import os
import tarfile
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from threading import BoundedSemaphore

from . import fsio
from .archive import iter_members as _iter_members, open_tar as _open_tar, proprio_index, safe_member as _safe
from .layout import Layout
from .report import Reporter, ToolError

STATE_DIR = ".agibot2lerobot"
SPACE_MARGIN = 2 * 1024**3
# 16 MiB 分块对齐机械盘顺序预读与 NFS 1 MiB wsize，减少大文件落盘往返。
_CHUNK = 16 * 1024 * 1024
# 不超过 64 MiB 的成员读入内存后交异步线程池并发写盘，大成员直接流式落盘保持内存有界。
_INLINE_MEMBER_MAX_BYTES = 64 * 1024 * 1024
_ASYNC_WRITE_WORKERS = 4
_ASYNC_WRITE_INFLIGHT = 6


def manifest_path(layout: Layout, task_id: str) -> Path:
    return layout.extracted_root / STATE_DIR / "extract" / f"task_{task_id}.json"


def load_manifest(layout: Layout, task_id: str) -> dict:
    path = manifest_path(layout, task_id)
    if path.is_file():
        return fsio.read_json(path)
    return {"task_id": task_id, "observation_tars_done": [], "proprio_tars_done": [], "episodes": []}


def _size_matches(path: Path, expected_size: int) -> bool:
    """带 NFS 重试地检查目标文件是否存在且大小一致。"""
    def _check() -> bool:
        try:
            return os.lstat(path).st_size == expected_size
        except FileNotFoundError:
            return False

    return fsio.retry_nfs(_check)


def _write_bytes_atomic(target: Path, payload: bytes, mtime: float) -> None:
    """带 NFS 瞬时重试的原子写盘（.part 写入、同步 mtime、原子替换）。"""
    def _write() -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.part")
        try:
            with part.open("wb") as output:
                output.write(payload)
            os.utime(part, (mtime, mtime))
            part.replace(target)
        except BaseException:
            part.unlink(missing_ok=True)
            raise

    fsio.retry_nfs(_write)


def _stream_member_atomic(source, target: Path, expected_size: int, mtime: float) -> int:
    """超过内联阈值的超大成员直接流式写盘，关键元数据与改名步骤带 NFS 重试。"""
    fsio.retry_nfs(lambda: target.parent.mkdir(parents=True, exist_ok=True))
    part = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.part")
    written = 0
    try:
        output = fsio.retry_nfs(lambda: part.open("wb"))
        with source, output:
            while chunk := source.read(_CHUNK):
                output.write(chunk)
                written += len(chunk)
        if written != expected_size:
            raise ToolError(f"归档成员不完整（归档可能损坏或没下载完）：{target.name}")
        fsio.retry_nfs(lambda: os.utime(part, (mtime, mtime)))
        fsio.retry_nfs(lambda: part.replace(target))
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return written


class _AsyncWriter:
    """限制在途成员数的并发落盘器，使源盘顺序读取与 NAS/NFS 写入重叠执行。"""

    def __init__(self) -> None:
        self._sem = BoundedSemaphore(_ASYNC_WRITE_INFLIGHT)
        self._pool = ThreadPoolExecutor(max_workers=_ASYNC_WRITE_WORKERS)
        self._futures: list[Future[None]] = []

    def __enter__(self) -> "_AsyncWriter":
        return self

    def __exit__(self, *_: object) -> None:
        self._pool.shutdown(wait=True, cancel_futures=True)

    def submit(self, fn: Callable[[], None]) -> None:
        self._reap_done()
        self._sem.acquire()
        try:
            future = self._pool.submit(self._run, fn)
        except BaseException:
            self._sem.release()
            raise
        self._futures.append(future)

    def _run(self, fn: Callable[[], None]) -> None:
        try:
            fn()
        finally:
            self._sem.release()

    def _reap_done(self) -> None:
        if len(self._futures) < _ASYNC_WRITE_INFLIGHT * 2:
            return
        pending: list[Future[None]] = []
        for future in self._futures:
            if future.done():
                future.result()
            else:
                pending.append(future)
        self._futures = pending

    def drain(self) -> None:
        futures, self._futures = self._futures, []
        first_error: BaseException | None = None
        for future in futures:
            try:
                future.result()
            except BaseException as error:
                if first_error is None:
                    first_error = error
        if first_error is not None:
            raise first_error


def _write_member(archive: tarfile.TarFile, member: tarfile.TarInfo, target: Path, overwrite: bool,
                  writer: _AsyncWriter | None = None) -> int:
    """写出一个成员，返回写入的字节数（跳过时为 0）；小成员可交异步写池并发落盘。"""
    if not overwrite and _size_matches(target, member.size):
        return 0
    source = archive.extractfile(member)
    if source is None:
        raise ToolError(f"读不出归档成员：{member.name}")
    if writer is not None and member.size <= _INLINE_MEMBER_MAX_BYTES:
        with source:
            payload = source.read()
        if len(payload) != member.size:
            raise ToolError(f"归档成员不完整（归档可能损坏或没下载完）：{member.name}")
        mtime = member.mtime
        writer.submit(lambda t=target, data=payload, mt=mtime: _write_bytes_atomic(t, data, mt))
        return member.size
    return _stream_member_atomic(source, target, member.size, member.mtime)


def plan(layout: Layout, task_ids: list[str], components: list[str], reporter: Reporter) -> list[dict]:
    """列出要处理的归档和预计写入量（观测归档按归档大小估算上限）。"""
    steps = []
    for task_id in task_ids:
        manifest = load_manifest(layout, task_id)
        if "observations" in components:
            for tar_path in layout.observation_tars(task_id):
                if tar_path.name in manifest["observation_tars_done"]:
                    continue
                size = fsio.retry_nfs(lambda p=tar_path: os.stat(p).st_size)
                steps.append({"kind": "observations", "task_id": task_id, "tar": tar_path,
                              "bytes": size})
        if "proprio_stats" in components:
            for tar_path in layout.proprio_tars():
                if tar_path.name in manifest["proprio_tars_done"]:
                    continue
                members = proprio_index(tar_path, layout.index_dir, reporter).get(task_id, [])
                if members:
                    steps.append({"kind": "proprio_stats", "task_id": task_id, "tar": tar_path,
                                  "bytes": sum(m[2] for m in members), "members": members})
    return steps


def run(layout: Layout, task_ids: list[str], components: list[str], reporter: Reporter,
        dry_run: bool = False, overwrite: bool = False, skip_depth: bool = False) -> dict:
    steps = plan(layout, task_ids, components, reporter)
    need = sum(step["bytes"] for step in steps)
    free = fsio.free_bytes(layout.extracted_root)
    mode_note = "（仅提取 RGB 视频，跳过深度图）" if skip_depth else ""
    reporter.log(f"解压计划{mode_note}：{len(steps)} 个归档，归档总大小 {fsio.human(need)}；"
                 f"{layout.extracted_root} 剩余 {fsio.human(free)}")
    for step in steps:
        reporter.log(f"  [{step['kind']}] 任务 {step['task_id']}  {step['tar'].name}  {fsio.human(step['bytes'])}")
    summary = {"archives": len(steps), "bytes_planned": need, "bytes_written": 0, "files_written": 0,
               "files_kept": 0, "files_skipped_depth": 0, "dry_run": dry_run}
    if dry_run or not steps:
        if not steps:
            reporter.log("没有需要解压的归档（已解压过，或该任务没有归档）。")
        return summary
    # skip_depth=True 时只提取 RGB 视频（通常不到归档总体积的 35%），按 40% 估算空间下限
    estimated_need = int(need * 0.4) if skip_depth else need
    if estimated_need + SPACE_MARGIN > free:
        raise ToolError(f"空间不够：需要约 {fsio.human(estimated_need)}（另留 {fsio.human(SPACE_MARGIN)}），"
                        f"只剩 {fsio.human(free)}。可以减少任务数，或用 --extracted-root 换一个位置。")

    with _AsyncWriter() as writer:
        for number, step in enumerate(steps, 1):
            task_id, tar_path = step["task_id"], step["tar"]
            manifest = load_manifest(layout, task_id)
            episodes = set(manifest["episodes"])
            reporter.log(f"解压 {number}/{len(steps)}：{tar_path.name}（任务 {task_id}，{step['kind']}）")
            done_bytes = 0
            if step["kind"] == "observations":
                destination = layout.extracted_root / "observations" / task_id
                raw_episodes = (
                    {n for n in fsio.listdir(layout.raw_root / "observations" / task_id) if n.isdigit()}
                    if not overwrite and layout.extracted_root != layout.raw_root
                    else set()
                )
                archive, raw = _open_tar(tar_path)
                with raw, archive:
                    for member in _iter_members(archive):
                        if not _safe(member):
                            raise ToolError(f"归档里有不安全的成员，已停止：{tar_path} :: {member.name}")
                        if member.isdir():
                            continue
                        parts = PurePosixPath(member.name).parts
                        if skip_depth and len(parts) >= 2 and parts[1] == "depth":
                            summary["files_skipped_depth"] += 1
                            done_bytes += member.size
                            reporter.progress("extract", min(done_bytes, step["bytes"]), step["bytes"],
                                              task_id=task_id, archive=tar_path.name, unit="bytes")
                            continue
                        # 若 raw_root 中该文件已展开且大小相符，直接复用，不重复落盘
                        if parts and parts[0] in raw_episodes:
                            raw_existing = (layout.raw_root / "observations" / task_id).joinpath(*parts)
                            if _size_matches(raw_existing, member.size):
                                summary["files_kept"] += 1
                                done_bytes += member.size
                                reporter.progress("extract", min(done_bytes, step["bytes"]), step["bytes"],
                                                  task_id=task_id, archive=tar_path.name, unit="bytes")
                                continue
                        written = _write_member(archive, member, destination.joinpath(*parts), overwrite, writer)
                        episodes.add(parts[0])
                        summary["files_written" if written else "files_kept"] += 1
                        summary["bytes_written"] += written
                        done_bytes += member.size
                        reporter.progress("extract", min(done_bytes, step["bytes"]), step["bytes"],
                                          task_id=task_id, archive=tar_path.name, unit="bytes")
                # 必须等待当前归档所有异步写彻底落盘，才记录 observation_tars_done，防止半成品被误记为完成。
                writer.drain()
                manifest["observation_tars_done"].append(tar_path.name)
            else:
                destination = layout.extracted_root / "proprio_stats"
                with fsio.open_ro(tar_path) as raw:
                    for name, offset, size, mtime in step["members"]:
                        target = destination.joinpath(*PurePosixPath(name).parts)
                        exists = (not overwrite) and _size_matches(target, size)
                        if exists:
                            summary["files_kept"] += 1
                        else:
                            raw.seek(offset)
                            data = raw.read(size)
                            if len(data) != size:
                                raise ToolError(f"归档成员不完整：{tar_path} :: {name}")
                            writer.submit(lambda t=target, buf=data, mt=mtime: _write_bytes_atomic(t, buf, mt))
                            summary["files_written"] += 1
                            summary["bytes_written"] += size
                        done_bytes += size
                        reporter.progress("extract", done_bytes, step["bytes"], task_id=task_id,
                                          archive=tar_path.name, unit="bytes")
                writer.drain()
                manifest["proprio_tars_done"].append(tar_path.name)
            manifest["episodes"] = sorted(episodes, key=int)
            fsio.write_json(manifest_path(layout, task_id), manifest, indent=None)
    reporter.log(f"解压完成：写入 {summary['files_written']} 个文件（{fsio.human(summary['bytes_written'])}），"
                 f"保留已有 {summary['files_kept']} 个。")
    return summary


def cleanup(layout: Layout, task_id: str, reporter: Reporter) -> int:
    """删除本工具为该任务解压出来的观测目录（只删清单里记过的 episode；归档和本体感知文件不动）。"""
    import shutil

    manifest = load_manifest(layout, task_id)
    if not manifest["observation_tars_done"]:
        reporter.log(f"任务 {task_id} 的观测不是本工具解压的，不清理。")
        return 0
    still_there = {tar.name for tar in layout.observation_tars(task_id)}
    if not set(manifest["observation_tars_done"]) <= still_there:
        raise ToolError(f"任务 {task_id} 的归档已不在原处，删掉解压结果就无法恢复，拒绝清理。")
    removed = 0
    for episode_id in manifest["episodes"]:
        folder = layout.observation_dir(task_id, episode_id)
        if folder.is_dir():
            fsio.retry_nfs(lambda f=folder: shutil.rmtree(f))
            removed += 1
    manifest["observation_tars_done"] = []
    manifest["episodes"] = []
    fsio.write_json(manifest_path(layout, task_id), manifest, indent=None)
    reporter.log(f"任务 {task_id}：已删除 {removed} 个解压出的观测目录。")
    return removed

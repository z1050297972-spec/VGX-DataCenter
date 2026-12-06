"""统计遍历的等待与IO优先级（领域层，M1-02），不获取导航锁、不修改主worker优先级。

选择系统ionice -c 3设置专属遍历线程为idle类；os.setpriority仅改变CPU nice，不能保证idle IO类。
调用标准库subprocess且不用shell，不新增Python依赖。每个线程结束即释放该优先级状态。
整个大数据集可运行数分钟；超时约束的是两次元数据访问进展之间的等待，不能套用全树10秒期限。
"""

import logging
import os
import shutil
import sqlite3
import stat
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from contextvars import copy_context
from pathlib import Path
from threading import Event, Thread, get_native_id

from rdp.infra.diagnostics import (
    DIAGNOSTIC_SAMPLE_LIMIT,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    ExternalError,
)
from rdp.infra.storage import STORAGE_CHECKPOINT_INTERVAL_S, StorageAccessChecker
from rdp.jobs.datasets._readonly import scan_directory
from rdp.jobs.datasets._sizing_index import SizeSource, SizeValue
from rdp.jobs.datasets._storage_paths import MAX_SYMLINKS, inspect_path, locate_path
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.policy import PROCESS_STDERR_TAIL_MAX_BYTES

logger = logging.getLogger(__name__)

# ionice是本地短命令，五秒仍未结束视为外部失败；不会退回普通IO优先级继续读取。
PRIORITY_TIMEOUT_S = 5.0
# 限制同时打开的目录描述符及Python调用深度，不限制目录内文件数量。
MAX_DIRECTORY_DEPTH = 256
# 临时inode表的页缓存上限，单位KiB；大规模硬链接去重不占用无界Python集合。
INODE_CACHE_KIB = 2048
# 大数据集统计轮询期间向主线程上报实时文件数与字节数的最小间隔（秒）。
LIVE_PROGRESS_INTERVAL_S = 1.0


def measure(
    path: Path,
    checker: StorageAccessChecker,
    context: ExecutionContext,
    sources: tuple[SizeSource, ...],
    *,
    root_checked: bool = False,
    on_progress: Callable[[int, int], None] | None = None,
) -> SizeValue | None:
    """在独立低优先级线程遍历；访问停滞返回None，取消原样传播并禁止迟到发布。"""
    completed, abandoned = Event(), Event()
    # CPython 单值引用赋值原子，省去百万文件遍历中每个文件两次互斥锁获取与释放。
    last_pulse = time.monotonic()
    live_counters = [0, 0]
    result: list[SizeValue | Exception] = []

    def pulse() -> None:
        nonlocal last_pulse
        if abandoned.is_set():
            raise InterruptedError("统计已放弃")
        last_pulse = time.monotonic()

    def read() -> None:
        try:
            _idle_priority()
            logger.info(
                "开始低IO优先级统计",
                extra={
                    "fields": {
                        "target": str(path),
                        "native_thread_id": get_native_id(),
                        "io_class": "idle",
                    }
                },
            )
            pulse()
            result.append(
                walk(
                    _resolve(path, checker, pulse, root_checked=root_checked),
                    pulse,
                    sources,
                    live_counters=live_counters,
                )
            )
        except Exception as error:
            result.append(error)
        finally:
            completed.set()

    thread = Thread(target=copy_context().run, args=(read,), daemon=True, name="dataset-sizing")
    context.reporter.track_output_thread(thread)
    thread.start()
    last_report = time.monotonic()
    timed_out = False
    try:
        while not completed.wait(STORAGE_CHECKPOINT_INTERVAL_S):
            context.reporter.check_cancelled()
            now = time.monotonic()
            if now - last_pulse >= checker.options.access_timeout_s:
                timed_out = True
                return None
            if on_progress is not None and now - last_report >= LIVE_PROGRESS_INTERVAL_S:
                last_report = now
                on_progress(live_counters[0], live_counters[1])
        context.reporter.check_cancelled()
        value = result[0]
        if isinstance(value, Exception):
            raise value
        return value
    finally:
        abandoned.set()
        if not timed_out:
            # 取消或正常退出时等待遍历线程响应 abandoned 退出，避免 _close 见活线程永久扣留名额。
            thread.join(timeout=2.0)


def _idle_priority() -> None:
    """只设置当前Linux原生线程的IO调度类，不影响并行扫描或其他作业。"""
    try:
        command = shutil.which("ionice")
        if command is None:
            raise OSError("找不到ionice，无法保证最低IO优先级")
        subprocess.run(  # noqa: S603  # 理由：可执行文件来自系统which，参数固定且线程编号只来自内核。
            (command, "-c", "3", "-p", str(get_native_id())),
            check=True,
            capture_output=True,
            text=True,
            timeout=PRIORITY_TIMEOUT_S,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise ExternalError(
            (
                Diagnostic(
                    level=DiagnosticLevel.ERROR,
                    category=DiagnosticCategory.EXTERNAL,
                    stage="设置统计IO优先级",
                    source="平台",
                    objects=(),
                    rule="SIZING_IO_PRIORITY",
                    actual=_priority_failure(error),
                    expected="ionice成功设置当前遍历线程为idle类",
                    consequence="本次统计失败，不读取数据、不覆盖旧值",
                    next_step="检查ionice是否可用及调用权限后重新提交",
                ),
            )
        ) from error


def _resolve(
    path: Path,
    checker: StorageAccessChecker,
    pulse: Callable[[], None],
    *,
    root_checked: bool = False,
) -> Path:
    """目标软链接按realpath解析，每次跨根都核对挂载，内部链接则由walk保持不跟随。"""
    current_roots = checker.resolved_roots()
    roots = tuple(root.path for root in current_roots)
    for hop in range(MAX_SYMLINKS):
        pulse()
        path = locate_path(path, roots)
        root = next((root for root in current_roots if path.is_relative_to(root.path)), None)
        if root is None:
            raise OSError("目标根未登记或离线")
        if (hop > 0 or not root_checked) and not checker.check(root.name, checkpoint=pulse).online:
            raise OSError("目标根未登记或离线")
        observed = inspect_path(path, root.path)
        if observed.exists is False:
            raise FileNotFoundError(str(path))
        if observed.exists is True:
            return observed.resolved
        path = observed.resolved
    raise OSError("链接解析超过40跳")


def _priority_failure(error: OSError | subprocess.SubprocessError) -> str:
    """保留固定命令的退出码和有界stderr，不能把完整工具输出无限塞进诊断。"""
    if isinstance(error, subprocess.CalledProcessError):
        stderr: object = error.stderr
        tail = (
            stderr[-PROCESS_STDERR_TAIL_MAX_BYTES:] if isinstance(stderr, str) else "无文本stderr"
        )
        return f"ionice exit_code={error.returncode}; stderr={tail}"
    return f"ionice {type(error).__name__}: {error}"


def walk(
    path: Path,
    checkpoint: Callable[[], None],
    sources: tuple[SizeSource, ...],
    *,
    live_counters: list[int] | None = None,
) -> SizeValue:
    """流式累计各块的有效字节和全量下载残留；没有数据块才回退为统计整个目标。"""
    size_bytes = aria2 = incomplete = 0
    scanned_files = 0
    samples: list[Path] = []
    formats = {path / source.relative_path: source.format for source in sources}
    # None 表示尚未进入任何块；(path, None) 表示已覆盖但格式未知，两者不能混同。
    scope = None if sources else (path, None)
    # 硬链接去重与du一致；SQLite临时数据库自动删除，2MiB页缓存避免百万inode驻留内存。
    with closing(sqlite3.connect("")) as seen:
        seen.execute(f"PRAGMA cache_size=-{INODE_CACHE_KIB}")
        seen.execute(
            "CREATE TABLE inodes (device TEXT, inode TEXT, PRIMARY KEY(device, inode)) WITHOUT ROWID"
        )
        for current, info, counted in _entries(
            path, checkpoint, 0, formats, scope, live_counters=live_counters
        ):
            duplicate = False
            if counted and info.st_nlink > 1:
                duplicate = (
                    seen.execute(
                        "INSERT OR IGNORE INTO inodes VALUES (?, ?)",
                        (str(info.st_dev), str(info.st_ino)),
                    ).rowcount
                    == 0
                )
            # M1-02评审第1轮：目录只负责遍历，排除其st_size以对齐真实数据核对口径。
            if counted and not duplicate:
                size_bytes += info.st_size
            if stat.S_ISREG(info.st_mode):
                scanned_files += 1
                is_aria2 = current.name.endswith(".aria2")
                is_other_incomplete = (
                    current.name.endswith((".incomplete", ".part"))
                    or current.name == ".rdp-dl-verified.json"
                )
                aria2 += is_aria2
                incomplete += is_other_incomplete
                if (is_aria2 or is_other_incomplete) and len(samples) < DIAGNOSTIC_SAMPLE_LIMIT:
                    samples.append(current)
            if live_counters is not None:
                live_counters[0] = max(live_counters[0], scanned_files)
                live_counters[1] = size_bytes
    return SizeValue(size_bytes, aria2, incomplete, tuple(samples))


def _entries(
    path: Path,
    checkpoint: Callable[[], None],
    depth: int,
    formats: dict[Path, str | None],
    scope: tuple[Path, str | None] | None,
    info: os.stat_result | None = None,
    *,
    live_counters: list[int] | None = None,
) -> Iterator[tuple[Path, os.stat_result, bool]]:
    """进入块时覆盖继承状态，以最深块为准；lerobot 模式利用 d_type 剪枝隐藏目录并跳过无关普通文件 stat。"""
    checkpoint()
    if info is None:
        info = path.lstat()
        checkpoint()
    # 单文件数据块也可能是边界；每个路径只做一次字典查找，不做全量前缀匹配。
    if path in formats:
        scope = (path, formats[path])
    counted = scope is not None and _counted(path.relative_to(scope[0]), info, scope[1])
    yield path, info, counted
    if not stat.S_ISDIR(info.st_mode):
        return
    if depth >= MAX_DIRECTORY_DEPTH:
        raise OSError("目录深度超过统计上限")
    is_lerobot_scope = scope is not None and scope[1] == "lerobot"
    dir_in_hidden = False
    dir_in_meta = False
    dir_in_data = False
    dir_in_videos = False
    if is_lerobot_scope and scope is not None:
        rel_parts = path.relative_to(scope[0]).parts
        dir_in_hidden = any(part.startswith(".") for part in rel_parts)
        dir_in_meta = "meta" in rel_parts
        dir_in_data = "data" in rel_parts
        dir_in_videos = "videos" in rel_parts

    with scan_directory(path) as entries:
        checkpoint()
        for entry in entries:
            checkpoint()
            child_path = path / entry.name
            if is_lerobot_scope and child_path not in formats:
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name.startswith(".") and not any(
                        fmt_path.is_relative_to(child_path) for fmt_path in formats
                    ):
                        continue
                elif entry.is_file(follow_symlinks=False):
                    name = entry.name
                    is_residual = (
                        name.endswith((".aria2", ".incomplete", ".part"))
                        or name == ".rdp-dl-verified.json"
                    )
                    suffix = Path(name).suffix
                    is_counted_file = (not dir_in_hidden) and (
                        dir_in_meta
                        or (dir_in_data and suffix == ".parquet")
                        or (dir_in_videos and suffix == ".mp4")
                    )
                    if not is_counted_file and not is_residual:
                        if live_counters is not None:
                            live_counters[0] += 1
                        continue
            # 复用 DirEntry.stat(follow_symlinks=False)，避免对子项再走一次完整路径解析与 lstat。
            entry_info = entry.stat(follow_symlinks=False)
            yield from _entries(
                child_path,
                checkpoint,
                depth + 1,
                formats,
                scope,
                entry_info,
                live_counters=live_counters,
            )


def _counted(relative: Path, info: os.stat_result, data_format: str | None) -> bool:
    """仅对有效文件去重，防止被排除的硬链接先出现时吞掉有效副本。"""
    if data_format != "lerobot":
        return stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)
    directories = relative.parts[:-1]
    if not stat.S_ISREG(info.st_mode) or any(part.startswith(".") for part in directories):
        return False
    return (
        "meta" in directories
        or "data" in directories
        and relative.suffix == ".parquet"
        or "videos" in directories
        and relative.suffix == ".mp4"
    )

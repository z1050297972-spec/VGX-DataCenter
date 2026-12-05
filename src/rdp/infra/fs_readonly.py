"""公共 NFSv3 容错只读打开与目录缓存刷新（基础层），不依赖业务领域或数据库。

2026-10-29 真实扫描发现 rw,relatime 会因读取更新 atime 并产生扇区写入，因此文件和目录都请求
O_NOATIME（无属主权限时仅允许 EPERM 回退）。同时针对绿联 NAS NFSv3 冷 LOOKUP 偶发返回
0o000 权限位/陈旧句柄的问题，提供 POSIX_FADV_DONTNEED 驱逐页缓存、父目录 scandir+lstat
全页 READDIRPLUS 刷新以及 5 档有界退避重试。
"""

import errno
import os
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import BinaryIO

# NFSv3 偶发瞬时权限/句柄抖动错误码；做有界退避重试，同时保持仅 EPERM 才放开 O_NOATIME。
# 首轮 50ms 配合父目录全页 READDIRPLUS 刷新可即刻修正绿联 NAS NFSv3 冷 LOOKUP 返回 0o000 的内核缓存；
# 后续总退避 3.75s（超过 Linux NFSv3 默认 acregmin=3s），兜底偶发网络/服务端抖动。
TRANSIENT_ERRNOS = frozenset({errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR})
REFRESH_ERRNOS = frozenset({errno.EACCES, errno.ESTALE})
RETRY_DELAYS = (0.05, 0.2, 0.5, 1.0, 2.0)

# 与历史私有常量名保持同义，方便上层适配模块平滑迁移。
_TRANSIENT_ERRNOS = TRANSIENT_ERRNOS
_REFRESH_ERRNOS = REFRESH_ERRNOS
_RETRY_DELAYS = RETRY_DELAYS


def evict_directory_cache(directory: Path) -> None:
    """只读驱逐目录内核 readdir 页缓存，避免目录 mtime 未变时跳过 NFSv3 READDIRPLUS。"""
    # Linux NFSv3 在目录页缓存有效且 mtime 未变时，遍历目录仅发 GETATTR 而不发 READDIRPLUS，
    # 导致绿联 NAS 冷 LOOKUP 缓存的 0o000 权限位长期无法恢复；先调 POSIX_FADV_DONTNEED 驱逐页缓存。
    with suppress(OSError):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)


def refresh_directory_cache(directory: Path) -> None:
    """驱逐目录页缓存后再 scandir+lstat，强制全页 NFSv3 READDIRPLUS 刷新 0o000 权限位。"""
    evict_directory_cache(directory)
    # 交替执行 scandir 与 lstat（同 ls -l），防止大目录（>~340 项）在 Linux NFSv3
    # 自适应 rdirplus 启发式下退化为不带属性的普通 READDIR。
    with suppress(OSError), os.scandir(directory) as entries:
        for entry in entries:
            with suppress(OSError):
                entry.stat(follow_symlinks=False)


def refresh_parent_cache(path: Path) -> None:
    """对父目录执行驱逐并 scandir+lstat，刷新冷 LOOKUP 缓存的 0o000 权限位。"""
    parent = path.parent
    if parent == path:
        return
    refresh_directory_cache(parent)


def is_nfs_transient_stderr(stderr: bytes | str | None) -> bool:
    """识别外部只读工具（如 ffprobe）在 NFSv3 冷 LOOKUP 下因权限/句柄缓存报出的瞬时失败。"""
    text = stderr.decode(errors="replace") if isinstance(stderr, bytes) else (stderr or "")
    return "Permission denied" in text or "Stale file handle" in text


def open_fd(
    path: Path,
    *,
    directory: bool = False,
    dir_fd: int | None = None,
    nonblocking: bool = False,
    retry_delays: tuple[float, ...] | None = None,
) -> int:
    """只读且不跟随末级软链接；遇 NFSv3 瞬时抖动刷新父目录缓存并做有界退避重试。"""
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    if nonblocking:
        flags |= os.O_NONBLOCK
    if directory:
        flags |= os.O_DIRECTORY
    delays = _RETRY_DELAYS if retry_delays is None else retry_delays
    use_noatime = True
    for attempt in range(len(delays) + 1):
        try:
            if use_noatime:
                try:
                    return os.open(path, flags | os.O_NOATIME, dir_fd=dir_fd)
                except OSError as error:
                    if error.errno != errno.EPERM:
                        raise
                    use_noatime = False
            return os.open(path, flags, dir_fd=dir_fd)
        except OSError as error:
            if error.errno not in _TRANSIENT_ERRNOS or attempt >= len(delays):
                raise
            # 仅 dir_fd 为空时刷新父目录，避免改写调用方已打开目录描述符的遍历偏移。
            if dir_fd is None and error.errno in _REFRESH_ERRNOS:
                refresh_parent_cache(path)
            time.sleep(delays[attempt])
    raise AssertionError("unreachable")  # pragma: no cover


@contextmanager
def open_file(path: Path, *, retry_delays: tuple[float, ...] | None = None) -> Generator[BinaryIO]:
    """将已打开只读描述符交给标准库文件对象，退出时关闭，不改数据内容。"""
    with os.fdopen(open_fd(path, retry_delays=retry_delays), "rb") as stream:
        yield stream


@contextmanager
def scan_directory(
    path: Path, *, retry_delays: tuple[float, ...] | None = None
) -> Generator[Iterator[os.DirEntry[str]]]:
    """用带 O_NOATIME 的目录描述符枚举，条目路径需由调用方用父路径和 name 组合。"""
    descriptor = open_fd(path, directory=True, retry_delays=retry_delays)
    try:
        with os.scandir(descriptor) as stream:
            yield stream
    finally:
        os.close(descriptor)


def read_bytes_limited(
    path: Path, *, max_bytes: int, retry_delays: tuple[float, ...] | None = None
) -> bytes:
    """有界只读普通文件字节；超出 max_bytes 抛出 ValueError，防止异常大文件耗尽内存。"""
    if max_bytes < 0:
        raise ValueError("max_bytes 必须 >= 0")
    with open_file(path, retry_delays=retry_delays) as stream:
        data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError(f"文件大小超过上限（>{max_bytes} 字节）：{path.name}")
    return data

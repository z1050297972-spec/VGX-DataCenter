"""存储根的只读打开（领域层，M1-02真实扫描回归），不处理业务路径与挂载身份。

2026-10-29真实扫描发现rw,relatime会因读取更新atime并产生扇区写入；
因此文件和目录都请求O_NOATIME。无属主权限时允许EPERM回退，挂载层的ro/noatime仍由运维控制。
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
_TRANSIENT_ERRNOS = frozenset({errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR})
_REFRESH_ERRNOS = frozenset({errno.EACCES, errno.ESTALE})
_RETRY_DELAYS = (0.05, 0.2, 0.5, 1.0, 2.0)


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


def _refresh_parent_cache(path: Path) -> None:
    """对父目录执行驱逐并 scandir+lstat（触发全页 NFSv3 READDIRPLUS），刷新冷 LOOKUP 缓存的 0o000 权限位。"""
    parent = path.parent
    if parent == path:
        return
    refresh_directory_cache(parent)


def open_fd(
    path: Path, *, directory: bool = False, dir_fd: int | None = None, nonblocking: bool = False
) -> int:
    """只读且不跟随末级软链接；查看器可用dir_fd逐分量打开，并用nonblocking避免FIFO阻塞。"""
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    if nonblocking:
        flags |= os.O_NONBLOCK
    if directory:
        flags |= os.O_DIRECTORY
    use_noatime = True
    for attempt in range(len(_RETRY_DELAYS) + 1):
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
            if error.errno not in _TRANSIENT_ERRNOS or attempt >= len(_RETRY_DELAYS):
                raise
            # 仅 dir_fd 为空时刷新父目录，避免改写调用方已打开目录描述符的遍历偏移。
            if dir_fd is None and error.errno in _REFRESH_ERRNOS:
                _refresh_parent_cache(path)
            time.sleep(_RETRY_DELAYS[attempt])
    raise AssertionError("unreachable")  # pragma: no cover


@contextmanager
def open_file(path: Path) -> Generator[BinaryIO]:
    """将已打开描述符交给标准库文件对象，退出时关闭，不改数据内容。"""
    with os.fdopen(open_fd(path), "rb") as stream:
        yield stream


@contextmanager
def scan_directory(path: Path) -> Generator[Iterator[os.DirEntry[str]]]:
    """用带O_NOATIME的目录描述符枚举，条目路径需由调用方用父路径和name组合。"""
    descriptor = open_fd(path, directory=True)
    try:
        with os.scandir(descriptor) as stream:
            yield stream
    finally:
        os.close(descriptor)

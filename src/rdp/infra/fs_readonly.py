"""公共 NFS 容错只读打开与有界目录缓存刷新（基础层），不依赖业务领域或数据库。

2026-10-29 真实扫描发现 rw,relatime 会因读取更新 atime 并产生扇区写入，因此文件和目录都请求
O_NOATIME（无属主权限时仅允许 EPERM 回退）。针对 NFS 陈旧句柄或负向目录项缓存（ESTALE/ENOENT），
提供 POSIX_FADV_DONTNEED 驱逐页缓存与有界前 64 项 scandir 目录属性重验（绝不在大目录上全量
遍历或逐项触发 stat GETATTR 风暴），并且每次打开最多刷新一次父目录缓存。
"""

import errno
import os
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import BinaryIO

# NFS 偶发瞬时权限/句柄抖动错误码；做有界退避重试，同时保持仅 EPERM 才放开 O_NOATIME。
# 首次 EACCES/ESTALE/ENOENT 触发至多单次有界父目录重验 + 目标单文件 lstat（消除 Synology NFSv3 冷 LOOKUP 0o000 假权限错误，且绝不逐项 stat 兄弟文件）。
TRANSIENT_ERRNOS = frozenset({errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR})
REFRESH_ERRNOS = frozenset({errno.EACCES, errno.ESTALE, errno.ENOENT})
RETRY_DELAYS = (0.05, 0.2, 0.5, 1.0, 2.0)
# 目录缓存刷新只拉取首批发回的前 64 项目录项即可重验 NFS 目录缓存，禁止在大目录全量枚举或逐项 stat。
_MAX_REFRESH_ENTRIES = 64

# 与历史私有常量名保持同义，方便上层适配模块平滑迁移。
_TRANSIENT_ERRNOS = TRANSIENT_ERRNOS
_REFRESH_ERRNOS = REFRESH_ERRNOS
_RETRY_DELAYS = RETRY_DELAYS


def _open_dir_fd_noatime(directory: Path) -> int:
    """只读打开目录文件描述符，优先带 O_NOATIME 并在无属主权限（EPERM）时回退。"""
    base_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
    try:
        return os.open(directory, base_flags | os.O_NOATIME)
    except OSError as error:
        if error.errno != errno.EPERM:
            raise
        return os.open(directory, base_flags)


def evict_directory_cache(directory: Path) -> None:
    """只读驱逐目录内核 readdir 页缓存。"""
    with suppress(OSError):
        fd = _open_dir_fd_noatime(directory)
        try:
            if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)


def refresh_directory_cache(directory: Path) -> None:
    """打开目录描述符、驱逐页缓存并有界读取至多 64 项，不逐项调用 stat 以消除 O(N) GETATTR 风暴。"""
    with suppress(OSError):
        fd = _open_dir_fd_noatime(directory)
        try:
            if hasattr(os, "posix_fadvise") and hasattr(os, "POSIX_FADV_DONTNEED"):
                with suppress(OSError):
                    os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
            with os.scandir(fd) as entries:
                for idx, _entry in enumerate(entries):
                    if idx + 1 >= _MAX_REFRESH_ENTRIES:
                        break
        finally:
            os.close(fd)


def refresh_parent_cache(path: Path) -> None:
    """对父目录执行单次有界缓存重验并对目标自身单次 lstat，清除 NFSv3 冷 0o000 属性缓存与陈旧句柄。"""
    parent = path.parent
    if parent == path:
        return
    refresh_directory_cache(parent)
    with suppress(OSError):
        path.lstat()


def is_nfs_transient_stderr(stderr: bytes | str | None) -> bool:
    """识别外部只读工具（如 ffprobe）在 NFS 冷访问下因权限/句柄缓存报出的瞬时失败。"""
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
    """只读且不跟随末级软链接；仅首次 ESTALE/ENOENT 刷新一次父目录缓存，绝不在循环中重复刷新。"""
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    if nonblocking:
        flags |= os.O_NONBLOCK
    if directory:
        flags |= os.O_DIRECTORY
    delays = _RETRY_DELAYS if retry_delays is None else retry_delays
    use_noatime = True
    parent_refreshed = False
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
            if attempt >= len(delays):
                raise
            # 负向目录项缓存导致的首次 ENOENT：仅单次重验父目录后立即复试一次，真实缺失文件绝不退避休眠 5 轮。
            if error.errno == errno.ENOENT:
                if dir_fd is None and not parent_refreshed and errno.ENOENT in _REFRESH_ERRNOS:
                    parent_refreshed = True
                    refresh_parent_cache(path)
                    continue
                raise
            if error.errno not in _TRANSIENT_ERRNOS:
                raise
            # 仅 dir_fd 为空且首次遇到 ESTALE 时刷新一次父目录，禁止在 EACCES/EPERM 或后续重试中重复刷新。
            if dir_fd is None and not parent_refreshed and error.errno in _REFRESH_ERRNOS:
                parent_refreshed = True
                refresh_parent_cache(path)
            time.sleep(delays[attempt])
    raise AssertionError("unreachable")  # pragma: no cover


@contextmanager
def open_file(path: Path, *, retry_delays: tuple[float, ...] | None = None) -> Generator[BinaryIO]:
    """将已打开只读描述符交给标准库文件对象，fdopen 异常时立即关闭描述符防止泄漏。"""
    descriptor = open_fd(path, retry_delays=retry_delays)
    try:
        stream = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
    with stream:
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

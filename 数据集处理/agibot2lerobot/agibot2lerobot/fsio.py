"""文件读写的小工具：读源数据尽量不更新访问时间，写产物先写临时文件再改名。"""

from __future__ import annotations

import errno
import io
import json
import os
import shutil
import time
from collections.abc import Callable
from pathlib import Path
from typing import TypeVar

_NOATIME = getattr(os, "O_NOATIME", 0)
_FADV_SEQUENTIAL = getattr(os, "POSIX_FADV_SEQUENTIAL", None)
_FADV_DONTNEED = getattr(os, "POSIX_FADV_DONTNEED", None)
_SEQ_BUFFER_BYTES = 16 * 1024 * 1024
# NFSv3 瞬时权限抖动/句柄失效错误码；仅对此类瞬时 I/O 做有界短退避重试，避免把偶发抖动误判为坏数据。
# 首轮极短退避（50ms）配合先驱逐父目录页缓存再 scandir+stat 触发全量 READDIRPLUS，可秒级恢复绿联 NAS 返回 0o000 的内核缓存；
# 总退避 10.75 秒（超过 Linux NFSv3 默认 acregmin=3s 缓存周期），可跨过短暂 EACCES 抖动。
_TRANSIENT_ERRNOS = frozenset({errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR})
_REFRESH_ERRNOS = frozenset({errno.EACCES, errno.ESTALE})
_RETRY_DELAYS = (0.05, 0.2, 0.5, 1.5, 3.5, 5.0)
_T = TypeVar("_T")


def _refresh_parent_cache(path: str | Path) -> None:
    """先驱逐父目录内核 readdir 页缓存再 scandir+stat，强制全页 NFSv3 READDIRPLUS 修正绿联 NAS 0o000 缓存。"""
    target = Path(path)
    parent = target.parent
    if parent == target:
        return
    # 目录页缓存仍热且 mtime 未变时，单独遍历目录不会重新发起 READDIRPLUS；
    # 先对只读目录 fd 调用 POSIX_FADV_DONTNEED 驱逐页缓存，再交替执行 scandir + entry.stat(follow_symlinks=False)
    # （与 ls -l 相同），避免 Linux NFSv3 自适应 rdirplus 启发式在 >~340 项大目录的后续分页退化为普通 READDIR。
    if _FADV_DONTNEED is not None and hasattr(os, "posix_fadvise"):
        try:
            fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
            try:
                os.posix_fadvise(fd, 0, 0, _FADV_DONTNEED)
            finally:
                os.close(fd)
        except OSError:
            pass
    try:
        with os.scandir(parent) as entries:
            for entry in entries:
                try:
                    entry.stat(follow_symlinks=False)
                except OSError:
                    pass
    except OSError:
        pass


def is_infra_io_error(error: BaseException) -> bool:
    """区分存储/NFS 基础设施 I/O 异常与坏文件本身（如 h5py 损坏抛出的无 errno OSError）。"""
    if isinstance(error, PermissionError):
        return True
    if not isinstance(error, OSError):
        return False
    return error.errno in {
        errno.EACCES,
        errno.EPERM,
        errno.EIO,
        errno.ESTALE,
        errno.ENOSPC,
        errno.ENOTCONN,
        errno.ETIMEDOUT,
        errno.EHOSTUNREACH,
        errno.ENETUNREACH,
        errno.EAGAIN,
    }


def retry_nfs(op: Callable[[], _T], *, refresh_path: str | Path | None = None) -> _T:
    """对 NFS 瞬时 EACCES/ESTALE/EAGAIN/EINTR 做有界退避重试；遇 EACCES/ESTALE 时先刷新父目录 READDIRPLUS 缓存。"""
    for attempt in range(len(_RETRY_DELAYS) + 1):
        try:
            return op()
        except OSError as error:
            if error.errno not in _TRANSIENT_ERRNOS or attempt >= len(_RETRY_DELAYS):
                raise
            if refresh_path is not None and error.errno in _REFRESH_ERRNOS:
                _refresh_parent_cache(refresh_path)
            time.sleep(_RETRY_DELAYS[attempt])
    raise AssertionError("unreachable")  # pragma: no cover


def open_fd(path: str | Path, directory: bool = False) -> int:
    """只读打开；优先 O_NOATIME，仅 EPERM 回退普通只读，并在 EACCES/ESTALE 时刷新父目录缓存后短重试。"""
    flags = os.O_RDONLY | (os.O_DIRECTORY if directory else 0)
    use_noatime = bool(_NOATIME)

    def _open() -> int:
        nonlocal use_noatime
        if use_noatime:
            try:
                return os.open(path, flags | _NOATIME)
            except OSError as error:
                if error.errno != errno.EPERM:
                    raise
                use_noatime = False
        return os.open(path, flags)

    return retry_nfs(_open, refresh_path=path)


def open_ro(path: str | Path):
    return os.fdopen(open_fd(path), "rb")


def open_ro_seq(path: str | Path, buffer_size: int = _SEQ_BUFFER_BYTES) -> io.BufferedReader:
    """大归档顺序扫描/读取专用：提示内核顺序预读并使用 16 MiB 缓冲合并小跨度 seek。"""
    fd = open_fd(path)
    try:
        if _FADV_SEQUENTIAL is not None and hasattr(os, "posix_fadvise"):
            try:
                os.posix_fadvise(fd, 0, 0, _FADV_SEQUENTIAL)
            except OSError:
                pass
        return io.BufferedReader(io.FileIO(fd, "rb", closefd=True), buffer_size=buffer_size)
    except BaseException:
        os.close(fd)
        raise


def read_bytes(path: str | Path) -> bytes:
    def _read() -> bytes:
        with open_ro(path) as file:
            return file.read()

    return retry_nfs(_read, refresh_path=path)


def read_range(path: str | Path, offset: int, size: int) -> bytes:
    """读文件里 [offset, offset+size) 这一段（用来直接读 tar 成员，不解压）。"""
    def _read() -> bytes:
        with open_ro(path) as file:
            file.seek(offset)
            data = file.read(size)
        if len(data) != size:
            raise OSError(f"{path} 在偏移 {offset} 处只读到 {len(data)}/{size} 字节")
        return data

    return retry_nfs(_read, refresh_path=path)


def listdir(path: str | Path) -> list[str]:
    """列目录；目录不存在时返回空列表。"""
    try:
        fd = open_fd(path, directory=True)
    except (FileNotFoundError, NotADirectoryError):
        return []
    try:
        return sorted(os.listdir(fd))
    finally:
        os.close(fd)


def write_json(path: str | Path, obj, indent: int | None = 2) -> None:
    path = Path(path)

    def _write() -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        try:
            with tmp.open("w", encoding="utf-8") as file:
                json.dump(obj, file, ensure_ascii=False, indent=indent)
                file.write("\n")
            tmp.replace(path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    retry_nfs(_write, refresh_path=path)


def read_json(path: str | Path):
    return json.loads(read_bytes(path).decode("utf-8"))


def free_bytes(path: str | Path) -> int:
    """path 所在文件系统的剩余空间；path 不存在时取最近的已存在上级目录。"""
    probe = Path(path)
    while not probe.exists():
        probe = probe.parent
    return shutil.disk_usage(probe).free


def tree_size(path: str | Path) -> int:
    total = 0
    for dirpath, _, filenames in os.walk(path):
        for name in filenames:
            total += os.lstat(os.path.join(dirpath, name)).st_size
    return total


def human(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} TB"

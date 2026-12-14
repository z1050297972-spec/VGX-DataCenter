"""面向机械源盘与绿联 NAS NFSv3 的权限安全、防 OOM 文件 I/O 层。

吸收自 agibot2lerobot 与 agibot2026 的生产运行经验：
1. 源盘只读：打开文件和目录统一带 O_NOFOLLOW 与 O_NOATIME，仅遇 EPERM（属主/NFS 映射差异）
   时精准回退普通 O_RDONLY，避免 rw,relatime 源盘产生无意义 atime 扇区写。
2. NFSv3 冷 LOOKUP 抗抖动：遇 EACCES/ESTALE 时先用 POSIX_FADV_DONTNEED 驱逐父目录页缓存，
   再交替执行 scandir + entry.stat(follow_symlinks=False)（同 ls -l），防止大目录（>340 项）
   在 Linux NFSv3 自适应 rdirplus 下退化为不刷新权限位的普通 READDIR；总退避 14.25s 跨过 acregmin。
3. NFS 写入兼容：禁用 shutil.copy2 / os.chmod / RENAME_NOREPLACE，统一 8 MiB 分块顺序写 + fsync +
   同目录 .tmp 原子替换，最后目录原子改名（目标已存在即拒绝覆盖）。
4. 内存与 Page Cache 治理：顺序读完每条大 MCAP 后用 POSIX_FADV_DONTNEED 释放内核页缓存；
   检测 tmpfs 拦截把本机 16 GiB RAM-backed /tmp 当批处理暂存盘；提供 MemAvailable 读取与 C 堆回收。
"""

from __future__ import annotations

import ctypes
import errno
import gc
import hashlib
import io
import json
import os
import shutil
import stat
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, TypeVar

_NOATIME = getattr(os, "O_NOATIME", 0)
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_FADV_SEQUENTIAL = getattr(os, "POSIX_FADV_SEQUENTIAL", None)
_FADV_DONTNEED = getattr(os, "POSIX_FADV_DONTNEED", None)

# 顺序读 MCAP 用 16 MiB 缓冲合并小跨度 seek；写 NAS 用 8 MiB 分块对齐 NFS wsize=1 MiB
SEQ_READ_BUFFER_BYTES = 16 * 1024 * 1024
NAS_COPY_CHUNK_BYTES = 8 * 1024 * 1024

# NFSv3 瞬时权限抖动/句柄失效错误码；7 级指数退避总计 14.25s（远超 Linux NFSv3 默认 acregmin=3s）
_TRANSIENT_ERRNOS = frozenset({errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR})
_REFRESH_ERRNOS = frozenset({errno.EACCES, errno.ESTALE})
RETRY_DELAYS_S: tuple[float, ...] = (0.05, 0.2, 0.5, 1.5, 3.0, 4.0, 5.0)

_INFRA_ERRNOS = frozenset(
    {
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
        errno.EROFS,
    }
)
_MEMORY_FSTYPES = frozenset({"tmpfs", "ramfs", "hugetlbfs"})

_T = TypeVar("_T")


class ToolError(Exception):
    """可预期错误（参数非法、目标已存在、空间不足、tmpfs 拦截等），友好打印不吐堆栈。"""


class InfraIOError(ToolError):
    """存储/权限/NFS/内存水位等基础设施异常；批处理必须立即中止并保留断点，禁止静默跳过。"""


def is_infra_io_error(error: BaseException) -> bool:
    """区分存储/权限/NFS 基础设施故障与单个 MCAP 数据损坏。"""
    if isinstance(error, (InfraIOError, PermissionError)):
        return True
    if not isinstance(error, OSError):
        return False
    return error.errno in _INFRA_ERRNOS


def evict_directory_cache(directory: Path) -> None:
    """只读驱逐目录内核 readdir 页缓存，确保后续遍历重新向 NFSv3 发起 READDIRPLUS。"""
    if _FADV_DONTNEED is None or not hasattr(os, "posix_fadvise"):
        return
    with suppress(OSError):
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | _CLOEXEC)
        try:
            os.posix_fadvise(fd, 0, 0, _FADV_DONTNEED)
        finally:
            os.close(fd)


def refresh_parent_cache(path: str | Path) -> None:
    """驱逐父目录页缓存后交替执行 scandir + lstat（同 ls -l），强制刷新绿联 NAS 0o000 权限缓存。"""
    target = Path(path)
    parent = target.parent
    if parent == target:
        return
    evict_directory_cache(parent)
    # 交替调用 entry.stat(follow_symlinks=False) 避免大目录（>~340 项）在 Linux NFSv3
    # 自适应 rdirplus 启发式下退化为不带属性的普通 READDIR。
    with suppress(OSError), os.scandir(parent) as entries:
        for entry in entries:
            with suppress(OSError):
                entry.stat(follow_symlinks=False)


def retry_nfs(
    op: Callable[[], _T],
    *,
    refresh_path: str | Path | None = None,
    delays: tuple[float, ...] = RETRY_DELAYS_S,
) -> _T:
    """对 NFS 瞬时 EACCES/ESTALE/EAGAIN/EINTR 做有界退避重试；遇 EACCES/ESTALE 先刷新父目录缓存。"""
    for attempt in range(len(delays) + 1):
        try:
            return op()
        except OSError as error:
            if error.errno not in _TRANSIENT_ERRNOS or attempt >= len(delays):
                raise
            if refresh_path is not None and error.errno in _REFRESH_ERRNOS:
                refresh_parent_cache(refresh_path)
            time.sleep(delays[attempt])
    raise AssertionError("unreachable")  # pragma: no cover


def open_fd(path: str | Path, *, directory: bool = False) -> int:
    """只读且不跟随末级软链接地打开文件/目录；优先 O_NOATIME，仅 EPERM 回退普通只读。"""
    flags = os.O_RDONLY | _CLOEXEC | _NOFOLLOW | (os.O_DIRECTORY if directory else 0)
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
    """以只读二进制文件对象打开普通文件（不跟随软链、尽量不改 atime、带 NFS 抗抖动）。"""
    fd = open_fd(path)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"不是普通文件：{path}")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def evict_file_cache(fd: int) -> None:
    """释放单个文件描述符对应的 Linux 内核页缓存，避免 9.4 TB 顺序读取挤爆 30 GiB 主机内存。"""
    if _FADV_DONTNEED is None or not hasattr(os, "posix_fadvise"):
        return
    with suppress(OSError):
        os.posix_fadvise(fd, 0, 0, _FADV_DONTNEED)


@contextmanager
def open_ro_seq(
    path: str | Path,
    *,
    buffer_size: int = SEQ_READ_BUFFER_BYTES,
    evict_on_close: bool = True,
) -> Generator[io.BufferedReader]:
    """顺序流式只读大文件（MCAP 专用）：开启顺序预读，关闭前主动驱逐内核页缓存。"""
    fd = open_fd(path)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError(f"不是普通文件：{path}")
        if _FADV_SEQUENTIAL is not None and hasattr(os, "posix_fadvise"):
            with suppress(OSError):
                os.posix_fadvise(fd, 0, 0, _FADV_SEQUENTIAL)
        reader = io.BufferedReader(io.FileIO(fd, "rb", closefd=False), buffer_size=buffer_size)
        try:
            yield reader
        finally:
            reader.close()
            if evict_on_close:
                evict_file_cache(fd)
    finally:
        os.close(fd)


def sha256_file(path: str | Path) -> str:
    """分块计算文件 SHA-256（带 NFS 瞬时重试，用完驱逐页缓存）。"""

    def _compute() -> str:
        digest = hashlib.sha256()
        with open_ro_seq(path, buffer_size=NAS_COPY_CHUNK_BYTES, evict_on_close=True) as stream:
            while chunk := stream.read(NAS_COPY_CHUNK_BYTES):
                digest.update(chunk)
        return digest.hexdigest()

    return retry_nfs(_compute, refresh_path=path)


def copy_file_atomic(
    src: str | Path,
    dst: str | Path,
    *,
    verify_hash: bool = False,
) -> tuple[int, str | None]:
    """8 MiB 分块流式复制单个文件并 fsync 后原子替换，不调用 chmod/copy2，适配 NFSv3。

    Returns:
        (文件字节数, sha256 或 None)。verify_hash=False 时只核对远端字节数一致；
        verify_hash=True 时读回目标文件核对 SHA-256 一致。
    """
    src_path = Path(src)
    dst_path = Path(dst)
    expected_size = src_path.stat().st_size

    def _copy() -> str | None:
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = dst_path.with_name(f".{dst_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        digest = hashlib.sha256() if verify_hash else None
        try:
            with open_ro_seq(
                src_path, buffer_size=NAS_COPY_CHUNK_BYTES, evict_on_close=True
            ) as source, tmp.open("wb") as output:
                while chunk := source.read(NAS_COPY_CHUNK_BYTES):
                    if digest is not None:
                        digest.update(chunk)
                    output.write(chunk)
                output.flush()
                os.fsync(output.fileno())
                evict_file_cache(output.fileno())
            tmp.replace(dst_path)
        except BaseException:
            with suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise
        return digest.hexdigest() if digest is not None else None

    expected_hash = retry_nfs(_copy, refresh_path=dst_path)
    got_size = retry_nfs(lambda: dst_path.stat().st_size, refresh_path=dst_path)
    if got_size != expected_size:
        raise InfraIOError(
            f"上传后远端字节数不一致：{dst_path}（本地 {expected_size}，远端 {got_size}）"
        )
    if verify_hash and expected_hash is not None:
        got_hash = sha256_file(dst_path)
        if got_hash != expected_hash:
            raise InfraIOError(
                f"上传后远端 SHA-256 校验不一致：{dst_path}（本地 {expected_hash[:12]}，远端 {got_hash[:12]}）"
            )
    return expected_size, expected_hash


def write_json_atomic(path: str | Path, obj: Any, *, indent: int | None = 2) -> None:
    """将 JSON 写入同目录 .tmp 文件、fsync 后原子替换。"""
    target = Path(path)

    def _write() -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_name(f".{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            with tmp.open("w", encoding="utf-8") as f:
                json.dump(obj, f, indent=indent, ensure_ascii=False)
                f.write("\n")
                f.flush()
                os.fsync(f.fileno())
            tmp.replace(target)
        except BaseException:
            with suppress(OSError):
                tmp.unlink(missing_ok=True)
            raise

    retry_nfs(_write, refresh_path=target)


def atomic_publish_dir(incoming: Path, final: Path) -> None:
    """将暂存目录原子改名为正式目录；不依赖 RENAME_NOREPLACE（规避 NFSv3 EINVAL），拒绝覆盖已有目录。"""

    def _rename() -> None:
        if final.exists():
            raise FileExistsError(f"目标目录已存在，拒绝覆盖：{final}")
        incoming.rename(final)

    retry_nfs(_rename, refresh_path=final)


def _unescape_mount_path(raw: str) -> str:
    """解码 /proc/mounts 中八进制转义（如空格 \\040）。"""
    return (
        raw.replace("\\040", " ")
        .replace("\\011", "\t")
        .replace("\\012", "\n")
        .replace("\\134", "\\")
    )


def filesystem_type(path: str | Path) -> str | None:
    """查询 path 所在挂载点的文件系统类型（如 ext4、nfs、tmpfs）。"""
    probe = Path(path).resolve()
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    probe_str = str(probe)
    best_len = -1
    best_type: str | None = None
    try:
        with open("/proc/mounts", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) < 3:
                    continue
                mp = _unescape_mount_path(parts[1])
                fstype = parts[2]
                if probe_str == mp or probe_str.startswith(mp.rstrip("/") + "/"):
                    if len(mp) > best_len:
                        best_len = len(mp)
                        best_type = fstype
    except OSError:
        return None
    return best_type


def is_memory_fs(path: str | Path) -> bool:
    """判断路径是否位于 tmpfs / ramfs 等纯内存文件系统上。"""
    fstype = filesystem_type(path)
    return fstype in _MEMORY_FSTYPES


def ensure_non_tmpfs(path: str | Path, *, allow_tmpfs: bool = False) -> None:
    """批处理暂存目录默认禁止落在 tmpfs（本机 /tmp 是 16 GiB RAM 盘），防大批量跑数触发 OOM。"""
    if allow_tmpfs:
        return
    fstype = filesystem_type(path)
    if fstype in _MEMORY_FSTYPES:
        raise ToolError(
            f"工作暂存目录位于内存盘（{fstype}）：{path}。"
            "本机内存仅 30 GiB，批量转换请改用真实 NVMe 目录（例如 ~/.cache/egopro2lerobot），"
            "若确需小样本测试可显式传 --allow-tmpfs-work。"
        )


def ensure_writable_destination(path: str | Path) -> None:
    """核查发布目标根目录存在且可写；若在 /mnt/nas* 下，同时防止 NAS 掉挂载时误写进系统盘空目录。"""
    dest = Path(path)
    if not retry_nfs(lambda: dest.is_dir(), refresh_path=dest):
        raise ToolError(f"目标输出目录不存在：{dest}。请先创建目录或确认 NAS 已挂载。")
    resolved = dest.resolve()
    parts = resolved.parts
    if len(parts) >= 3 and parts[1] == "mnt" and parts[2].startswith("nas"):
        nas_mount = Path("/") / parts[1] / parts[2]
        if os.stat(nas_mount).st_dev == os.stat("/").st_dev:
            raise InfraIOError(
                f"检测到 {nas_mount} 与根文件系统同设备，NAS 可能未挂载！拒绝写入以防撑爆系统盘。"
            )
    # 探测实际写权限（不留垃圾文件）
    probe_file = resolved / f".egopro_write_probe.{os.getpid()}"

    def _probe() -> None:
        try:
            with probe_file.open("wb") as f:
                f.write(b"ok")
                f.flush()
        finally:
            with suppress(OSError):
                probe_file.unlink(missing_ok=True)

    try:
        retry_nfs(_probe, refresh_path=probe_file)
    except OSError as error:
        raise InfraIOError(f"目标目录不可写（{dest}）：{error}") from error


def free_bytes(path: str | Path) -> int:
    """查询 path 所在文件系统的可用字节数。"""
    probe = Path(path)
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return retry_nfs(lambda: shutil.disk_usage(probe).free, refresh_path=probe)


def available_mem_mb() -> float | None:
    """读取 Linux /proc/meminfo 的 MemAvailable（单位 MiB），供批处理内存背压使用。"""
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    kb = int(line.split()[1])
                    return kb / 1024.0
    except OSError:
        return None
    return None


def trim_process_memory() -> None:
    """主动归还 PyArrow 内存池、Python 对象与 glibc C 堆空闲内存。"""
    with suppress(Exception):
        import pyarrow as pa

        pa.default_memory_pool().release_unused()
    gc.collect()
    with suppress(Exception):
        ctypes.CDLL("libc.so.6").malloc_trim(0)


def tree_size(root: Path) -> int:
    """累加目录树中全部普通文件字节数（不跟随符号链接）。"""
    total = 0
    for dirpath, _, filenames in os.walk(root):
        for name in filenames:
            st = os.lstat(os.path.join(dirpath, name))
            if stat.S_ISREG(st.st_mode):
                total += st.st_size
    return total


def human_bytes(n: float) -> str:
    """将字节数格式化为易读字符串。"""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024.0 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0
    return f"{n:.1f} TB"

"""文件系统安全辅助、NFSv3 抗抖动重试、哈希校验与校验缓存管理。"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import suppress
import errno
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
import tempfile
import time
from typing import Any, TypeVar

T = TypeVar("T")

NFS_TRANSIENT_ERRNOS = frozenset(
    {errno.EACCES, errno.ESTALE, errno.EAGAIN, errno.EINTR, errno.EPERM}
)
VERIFIED_CACHE_FILENAME = ".rdp-dl-verified.json"
RECEIPT_FILENAME = ".download_receipt.json"
MANIFEST_FILENAME = ".download_files.jsonl"
_HASH_CHUNK_BYTES = 1024 * 1024
_MAX_CACHE_BYTES = 32 * 1024 * 1024


def warm_nfs_dir(directory: Path) -> None:
    """驱逐并预热 NFSv3 目录缓存，缓解冷 LOOKUP 偶发 EACCES/ESTALE。"""
    try:
        fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            if hasattr(os, "posix_fadvise"):
                os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)
        finally:
            os.close(fd)
    except OSError:
        pass
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                with suppress(OSError):
                    entry.stat(follow_symlinks=False)
    except OSError:
        pass


def nfs_retry(fn: Callable[..., T], *args: Any, _warm_dir: Path | None = None, **kwargs: Any) -> T:
    """对易受 NFSv3 瞬时抖动影响的文件系统操作执行有限退避重试。"""
    delays = (0.1, 0.3, 0.8, 1.5, 3.0)
    for attempt in range(len(delays) + 1):
        try:
            return fn(*args, **kwargs)
        except OSError as exc:
            if exc.errno not in NFS_TRANSIENT_ERRNOS or attempt == len(delays):
                raise
            if _warm_dir is not None:
                warm_nfs_dir(_warm_dir)
            owner = getattr(fn, "__self__", None)
            if isinstance(owner, Path):
                warm_nfs_dir(owner.parent)
                if owner.is_dir():
                    warm_nfs_dir(owner)
            for arg in args:
                if isinstance(arg, Path):
                    warm_nfs_dir(arg.parent)
                    if arg.is_dir():
                        warm_nfs_dir(arg)
            time.sleep(delays[attempt])
    raise AssertionError("unreachable")


def safe_rel_parts(rel_path: str) -> tuple[str, ...]:
    """校验相对路径不包含绝对前缀、回退段、反斜杠或控制字符。"""
    if not rel_path or "\\" in rel_path or "\x00" in rel_path or rel_path.startswith("/"):
        raise ValueError(f"不安全的相对路径: {rel_path!r}")
    parts = PurePosixPath(rel_path).parts
    if not parts or any(part in ("", ".", "..", "/") for part in parts):
        raise ValueError(f"不安全的相对路径段: {rel_path!r}")
    return parts


def resolve_safe_target(root: Path, rel_path: str) -> Path:
    """将仓库相对路径安全映射到输出根内，防止路径穿越。"""
    parts = safe_rel_parts(rel_path)
    return root.joinpath(*parts)


def mkdir_safe(directory: Path) -> None:
    """带 NFS 重试地创建目录。"""
    if directory.is_dir():
        return
    nfs_retry(directory.mkdir, parents=True, exist_ok=True, _warm_dir=directory.parent)


def write_text_atomic(path: Path, text: str) -> None:
    """同目录临时文件原子写入 UTF-8 文本，避免半截文件。"""
    mkdir_safe(path.parent)
    encoded = text.encode("utf-8")

    def _write() -> None:
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False
            ) as handle:
                tmp_path = Path(handle.name)
                handle.write(encoded)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, path)
        except BaseException:
            if tmp_path is not None:
                with suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
            raise

    nfs_retry(_write, _warm_dir=path.parent)


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    """同目录临时文件原子写入 JSON，避免半截文件。"""
    write_text_atomic(path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def compute_file_digest(
    path: Path,
    *,
    expected_size: int,
    lfs_sha256: str | None,
    should_stop: Callable[[], bool] | None = None,
) -> tuple[int, str]:
    """计算普通文件的大小与期望摘要（LFS 用 SHA-256，Git blob 用 git blob SHA-1）。"""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"目标不是普通文件: {path}")
        size = info.st_size
        if size != expected_size:
            return size, ""
        if lfs_sha256 is not None:
            hasher = hashlib.sha256()
        else:
            hasher = hashlib.sha1(usedforsecurity=False)
            hasher.update(f"blob {size}\0".encode("ascii"))
        while chunk := stream.read(_HASH_CHUNK_BYTES):
            hasher.update(chunk)
            if should_stop is not None and should_stop():
                raise InterruptedError("校验被中断")
        return size, hasher.hexdigest()


def verify_file_integrity(
    path: Path,
    *,
    expected_size: int,
    blob_sha1: str,
    lfs_sha256: str | None,
    should_stop: Callable[[], bool] | None = None,
) -> tuple[bool, str]:
    """校验文件大小及 SHA-256 / git-blob SHA-1。返回 (ok, reason)。"""
    try:
        size, digest = compute_file_digest(
            path, expected_size=expected_size, lfs_sha256=lfs_sha256, should_stop=should_stop
        )
    except FileNotFoundError:
        return False, "文件不存在"
    except OSError as exc:
        return False, f"无法读取: {exc}"
    if size != expected_size:
        return False, f"大小不匹配 (实际 {size} B, 预期 {expected_size} B)"
    expected = lfs_sha256 if lfs_sha256 is not None else blob_sha1
    algo = "sha256" if lfs_sha256 is not None else "git-blob-sha1"
    if digest != expected:
        return False, f"{algo} 不匹配 (实际 {digest[:12]}, 预期 {expected[:12]})"
    return True, "ok"


def file_stat_fingerprint(path: Path, *, expected_size: int, digest: str, algorithm: str) -> dict[str, Any] | None:
    """采集文件不可变 stat 指纹，用于断点续传快速跳过已校验文件。"""
    try:
        info = nfs_retry(path.stat, follow_symlinks=False, _warm_dir=path.parent)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size != expected_size:
        return None
    return {
        "algorithm": algorithm,
        "digest": digest,
        "size": expected_size,
        "dev": info.st_dev,
        "ino": info.st_ino,
        "mtime_ns": info.st_mtime_ns,
        "ctime_ns": info.st_ctime_ns,
    }


def load_verified_cache(cache_path: Path) -> dict[str, dict[str, Any]]:
    """读取续传校验缓存；缺失或损坏时视为空字典。"""
    try:
        raw = cache_path.read_bytes()
        if len(raw) > _MAX_CACHE_BYTES:
            return {}
        data = json.loads(raw)
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("version") != 1:
        return {}
    entries = data.get("entries")
    if not isinstance(entries, dict):
        return {}
    return {k: v for k, v in entries.items() if isinstance(k, str) and isinstance(v, dict)}


def format_bytes(num_bytes: int | float) -> str:
    """人类可读字节格式化（1024 进制）。"""
    value = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if abs(value) < 1024.0 or unit == "TiB":
            return f"{value:.2f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{value:.2f} TiB"

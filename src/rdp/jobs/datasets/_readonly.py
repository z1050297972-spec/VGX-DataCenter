"""存储根的只读打开（领域层兼容转发，M1-02 真实扫描回归）。

核心 NFSv3 容错只读能力已提炼至基础层 rdp.infra.fs_readonly；本模块保留既有导出与
模块级 _RETRY_DELAYS 适配，确保历史调用方与单测零破坏。
"""

import os
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from rdp.infra import fs_readonly
from rdp.infra.fs_readonly import (
    REFRESH_ERRNOS as _REFRESH_ERRNOS,
)
from rdp.infra.fs_readonly import (
    RETRY_DELAYS as _RETRY_DELAYS,
)
from rdp.infra.fs_readonly import (
    TRANSIENT_ERRNOS as _TRANSIENT_ERRNOS,
)
from rdp.infra.fs_readonly import (
    evict_directory_cache as evict_directory_cache,
)
from rdp.infra.fs_readonly import (
    refresh_directory_cache as refresh_directory_cache,
)
from rdp.infra.fs_readonly import (
    refresh_parent_cache as _refresh_parent_cache,
)

__all__ = [
    "_REFRESH_ERRNOS",
    "_RETRY_DELAYS",
    "_TRANSIENT_ERRNOS",
    "_refresh_parent_cache",
    "evict_directory_cache",
    "open_fd",
    "open_file",
    "refresh_directory_cache",
    "scan_directory",
]


def open_fd(
    path: Path, *, directory: bool = False, dir_fd: int | None = None, nonblocking: bool = False
) -> int:
    """只读且不跟随末级软链接；透传本模块 _RETRY_DELAYS 以兼容既有测试注入。"""
    return fs_readonly.open_fd(
        path,
        directory=directory,
        dir_fd=dir_fd,
        nonblocking=nonblocking,
        retry_delays=_RETRY_DELAYS,
    )


@contextmanager
def open_file(path: Path) -> Generator[BinaryIO]:
    """将已打开描述符交给标准库文件对象，fdopen 异常时立即关闭描述符防止泄漏。"""
    descriptor = open_fd(path)
    try:
        stream = os.fdopen(descriptor, "rb")
    except BaseException:
        os.close(descriptor)
        raise
    with stream:
        yield stream


@contextmanager
def scan_directory(path: Path) -> Generator[Iterator[os.DirEntry[str]]]:
    """用带 O_NOATIME 的目录描述符枚举，条目路径需由调用方用父路径和 name 组合。"""
    descriptor = open_fd(path, directory=True)
    try:
        with os.scandir(descriptor) as stream:
            yield stream
    finally:
        os.close(descriptor)

"""Pika 工具交接文件的描述符边界；不解析数据内容或决定作业结果。"""

import os
import stat
from collections.abc import Generator
from contextlib import ExitStack, contextmanager
from io import BufferedReader
from pathlib import Path


@contextmanager
def open_regular(root: Path | int, relative: str) -> Generator[BufferedReader]:
    """逐层不跟随链接，FIFO 等非普通文件不能阻塞打开。"""
    path = Path(relative)
    parts = root.parts[1:] if isinstance(root, Path) else ()
    if (
        (isinstance(root, Path) and not root.is_absolute())
        or path.is_absolute()
        or not path.parts
        or ".." in (*parts, *path.parts)
    ):
        raise ValueError("工具文件路径无效")
    directories = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        folder = os.dup(root) if isinstance(root, int) else os.open("/", directories)
        stack.callback(os.close, folder)
        for part in (*parts, *path.parts[:-1]):
            folder = os.open(part, directories, dir_fd=folder)
            stack.callback(os.close, folder)
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(path.name, flags, dir_fd=folder)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("工具文件不是普通文件")
            yield stream


def read_regular(root: Path | int, relative: str, limit: int) -> bytes:
    """限制交接字节数，超额时不截断使用结果。"""
    with open_regular(root, relative) as stream:
        result = stream.read(limit + 1)
    if len(result) > limit:
        raise ValueError("工具交接文件超出读取预算")
    return result

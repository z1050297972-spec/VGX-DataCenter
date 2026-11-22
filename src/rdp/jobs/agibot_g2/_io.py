"""G2 证据读取不允许常规只读打开的 atime 回退，沿绝对路径逐级拒绝符号链接。"""

import json
import os
import stat
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import BinaryIO

from rdp.infra.diagnostics import Diagnostic, DiagnosticCategory, DiagnosticLevel
from rdp.jobs.conversion._check_data import MAX_INFO_BYTES
from rdp.jobs.datasets._readonly import open_fd
from rdp.jobs.datasets.types import JsonObject, JsonValue


def diagnostic(actual: str, category: DiagnosticCategory = DiagnosticCategory.INPUT) -> Diagnostic:
    """用统一诊断指出拒绝原因，保留暂存证据且不发布。"""
    return Diagnostic(
        level=DiagnosticLevel.ERROR,
        category=category,
        stage="G2 工作流",
        source="平台",
        objects=(),
        rule="g2.evidence",
        actual=actual,
        expected="登记身份、冻结证据和实物一致",
        consequence="拒绝本次操作",
        next_step="核对登记与原始材料后重新预览",
    )


@contextmanager
def directory(path: Path) -> Generator[int]:
    """逐层固定目录描述符，避免检查后换链导致读取其他源。"""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("必须使用规范绝对路径")
    flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
    fd = os.open("/", flags)
    try:
        for part in path.parts[1:]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


@contextmanager
def reader(path: Path) -> Generator[BinaryIO]:
    """仅从真实普通文件读取；优先 O_NOATIME，仅在 NFS 属主映射触发 EPERM 时回退只读。"""
    with directory(path.parent) as parent:
        fd = open_fd(Path(path.name), dir_fd=parent, nonblocking=True)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("必须使用普通文件")
        yield stream


def obj(value: JsonValue) -> JsonObject:
    """要求 JSON 对象，不将空列表或标量当成缺省字典。"""
    if not isinstance(value, dict):
        raise ValueError("元数据必须是 JSON 对象")
    return value


def metadata(path: Path) -> JsonObject:
    """与平台四层检查使用相同的单文件字节预算。"""
    with reader(path) as stream:
        raw = stream.read(MAX_INFO_BYTES + 1)
    if len(raw) > MAX_INFO_BYTES:
        raise ValueError("元数据超过预算")
    return obj(json.loads(raw))

"""G2 证据读取；调用方先核对登记或暂存边界，遍历时用描述符拒绝目录链接。"""

import json
import os
import stat
from collections.abc import Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import BinaryIO

from rdp.infra.diagnostics import Diagnostic, DiagnosticCategory, DiagnosticLevel
from rdp.jobs.conversion._check_data import MAX_INFO_BYTES
from rdp.jobs.datasets._readonly import evict_directory_cache, open_fd
from rdp.jobs.datasets.types import JsonObject, JsonValue


def warm_directory_tree(root: Path) -> None:
    """先驱逐各目录内核页缓存再递归 scandir+lstat，强制全页 NFSv3 READDIRPLUS 预热绿联 NAS 权限缓存。"""
    stack = [root]
    while stack:
        current = stack.pop()
        evict_directory_cache(current)
        with suppress(OSError), os.scandir(current) as entries:
            for entry in entries:
                with suppress(OSError):
                    # 交替 scandir 与 lstat（同 ls -l），防止大目录（>~340 项）在 Linux NFSv3 下退化为普通 READDIR；
                    # lstat 不跟随符号链接，保证只递归真实子目录。
                    if stat.S_ISDIR(entry.stat(follow_symlinks=False).st_mode):
                        stack.append(Path(entry.path))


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


STORAGE_READ_RULE = "g2.storage_read"


def storage_diagnostic(actual: str) -> Diagnostic:
    """把存储读失败和源材料不符区分开，不要求用户重跑清洗。"""
    return Diagnostic(
        level=DiagnosticLevel.ERROR,
        category=DiagnosticCategory.EXTERNAL,
        stage="G2 产物检查",
        source="平台",
        objects=(),
        rule=STORAGE_READ_RULE,
        actual=f"NAS 读取失败：{actual}",
        expected="已清洗产物可读",
        consequence="停止本次入库，保留已有暂存",
        next_step="核对 NAS 挂载和访问权限后复验暂存",
    )


@contextmanager
def directory(path: Path) -> Generator[int]:
    """打开已核对归属的目录；扫描的下层仍相对描述符打开。"""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("必须使用规范绝对路径")
    fd = open_fd(path, directory=True)
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def reader(path: Path) -> Generator[BinaryIO]:
    """仅从真实普通文件读取；优先 O_NOATIME，仅在 NFS 属主映射触发 EPERM 时回退只读。"""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("必须使用规范绝对路径")
    fd = open_fd(path, nonblocking=True)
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

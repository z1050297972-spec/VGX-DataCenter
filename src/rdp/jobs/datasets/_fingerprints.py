"""历史状态结构兼容；只观察入口和软链接，信息文件仅用于关联身份，不生成内容摘要。"""

import json
import os
import stat
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import cast

from rdp.infra.diagnostics import InputError
from rdp.jobs.datasets import _io
from rdp.jobs.datasets._discovery import discover
from rdp.jobs.datasets._issues import input_error
from rdp.jobs.datasets.fingerprint import (
    DatasetFingerprint,
    EntryFingerprint,
    FileState,
    LinkFingerprint,
)


def collect(
    root: Path, checkpoint: Callable[[], None]
) -> dict[str, tuple[EntryFingerprint, frozenset[str], bool]]:
    """一次枚举所有入口；不读取附加JSON，也不累计文件字节。"""
    return {
        str(location.path): entry(root, str(location.path), checkpoint)
        for location in discover(root).entries
    }


def select(
    root: Path,
    dataset_id: str | None,
    known: tuple[str, ...],
    observed: dict[str, tuple[EntryFingerprint, frozenset[str], bool]],
    checkpoint: Callable[[], None],
) -> DatasetFingerprint:
    """按已观察身份关联结构，旧路径缺失显式保留，不重新扫描入口。"""
    checkpoint()
    if dataset_id is not None and (not dataset_id.strip() or "\x00" in dataset_id):
        raise input_error(str(root), "数据集编号非法")
    if dataset_id is None and len(known) != 1:
        raise input_error(str(root), "未知身份必须指定一个入口")
    paths = set(known)
    if len(paths) != len(known):
        raise input_error(str(root), "旧入口路径重复")
    for path in paths:
        parsed = PurePosixPath(path)
        if (
            parsed.is_absolute()
            or ".." in parsed.parts
            or not parsed.parts
            or parsed.parts[0] not in {"按任务", "按格式"}
        ):
            raise input_error(path, "旧入口路径越界")
    if dataset_id is not None:
        paths.update(path for path, (_, ids, _) in observed.items() if dataset_id in ids)
    rows = [observed[path] if path in observed else _missing(path) for path in sorted(paths)]
    return DatasetFingerprint(
        nav_root=str(root),
        dataset_id=dataset_id,
        entries=tuple(row[0] for row in rows),
        verifiable=all(row[2] for row in rows),
    )


def entry(
    root: Path, path: str, checkpoint: Callable[[], None]
) -> tuple[EntryFingerprint, frozenset[str], bool]:
    """记录入口所有直接子项，读取失败不能转换为可靠的空目录。"""
    try:
        with _io.directory(root / path) as descriptor:
            names = _io.names(descriptor)
            identities = _identities(descriptor, names, checkpoint)
            observed_links = links(descriptor, names)
    except FileNotFoundError:
        return (
            EntryFingerprint(path=path, state=FileState.MISSING, names=(), json_files=(), links=()),
            frozenset(),
            True,
        )
    except OSError:
        return (
            EntryFingerprint(
                path=path, state=FileState.UNREADABLE, names=(), json_files=(), links=()
            ),
            frozenset(),
            False,
        )
    return (
        EntryFingerprint(
            path=path, state=FileState.PRESENT, names=names, json_files=(), links=observed_links
        ),
        identities,
        True,
    )


def _missing(path: str) -> tuple[EntryFingerprint, frozenset[str], bool]:
    """发现阶段未枚举到旧入口时记录缺失，不为发布再打开目录。"""
    return (
        EntryFingerprint(path=path, state=FileState.MISSING, names=(), json_files=(), links=()),
        frozenset(),
        True,
    )


def _identities(
    descriptor: int, names: tuple[str, ...], checkpoint: Callable[[], None]
) -> frozenset[str]:
    """兼容独立调用只读信息文件关联身份；不读取其他JSON或生成摘要。"""
    if "数据集信息.json" not in names:
        return frozenset()
    try:
        content = _io.read_file(descriptor, "数据集信息.json", checkpoint)
    except (OSError, InputError):
        return frozenset()
    return frozenset(_identity(content))


def _identity(content: bytes) -> tuple[str, ...]:
    """只提取可解析文件的声明编号，读取可用性由reading另行判断。"""
    try:
        payload: object = json.loads(content)
    except (ValueError, UnicodeError, RecursionError):
        return ()
    if not isinstance(payload, dict):
        return ()
    value = cast(dict[str, object], payload).get("dataset_id")
    return (value,) if isinstance(value, str) and value.strip() else ()


def links(descriptor: int, names: tuple[str, ...]) -> tuple[LinkFingerprint, ...]:
    """仅lstat与readlink，断链无需访问目标即可记录。"""
    result: list[LinkFingerprint] = []
    for name in names:
        try:
            if stat.S_ISLNK(os.stat(name, dir_fd=descriptor, follow_symlinks=False).st_mode):
                result.append(
                    LinkFingerprint(name=name, target=os.readlink(name, dir_fd=descriptor))
                )
        except OSError:
            result.append(LinkFingerprint(name=name, target=None))
    return tuple(result)

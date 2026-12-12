"""历史导航状态编码兼容（领域层）；保留入口结构与实际链接，不再生成逐文件指纹。

旧JSON列和DTO形状保持可读，新观察的json_files恒为空；结构只供链接检查及统计复用。
不把结构相等作为发布、浏览或导航修改的准入条件，不访问软链接目标。
"""

import json
import os
import stat
from collections.abc import Callable
from enum import StrEnum
from pathlib import Path, PurePosixPath
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field

from rdp.infra.diagnostics import InputError
from rdp.jobs.datasets import _io
from rdp.jobs.datasets._issues import input_error
from rdp.jobs.datasets.catalog import DATASET_DIRNAME


class FileState(StrEnum):
    """历史编码中的文件及入口可用状态；不用于内容一致性验证。"""

    PRESENT = "present"
    MISSING = "missing"
    UNREADABLE = "unreadable"
    NOT_REGULAR = "not_regular"


class JsonFingerprint(BaseModel):
    """历史记录中的 JSON 原字节状态；新观察不生成该项。

    Attributes:
        model_config: 冻结且拒绝未知字段，避免持久化版本被悄悄忽略。
        name: 单层 .json 文件名，非空；包括三份必需文件和来源.json，即使它们缺失。
        state: present/missing/unreadable/not_regular。
        sha256: present 时为64位小写摘要；其他状态为 None，不哈希异常消息。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    name: str = Field(min_length=1)
    state: FileState
    sha256: str | None = Field(pattern=r"^[0-9a-f]{64}$")


class LinkFingerprint(BaseModel):
    """一条实际软链接的字面目标，包含断链且不跟随目标。

    Attributes:
        model_config: 冻结且拒绝未知字段。
        name: 入口里的单层链接名，非空。
        target: os.readlink 原样字符串，保留相对路径和 ..；读不了为 None。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    name: str = Field(min_length=1)
    target: str | None


class EntryFingerprint(BaseModel):
    """入口本身及直接子项的快照，不递归普通子目录。

    Attributes:
        model_config: 冻结且拒绝未知字段。
        path: 相对导航根的入口路径，非空，无 ..。
        state: present 表示目录可枚举；missing 表示已删除；其他状态不可验证。
        names: 直接子项名字的完整 Unicode 升序元组，包含隐藏项，空目录为空。
        json_files: 历史逐文件摘要兼容字段；新观察固定为空元组。
        links: 按名字升序的所有实际软链接；含以 .json 命名的链接但不读取其目标。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    path: str = Field(min_length=1)
    state: FileState
    names: tuple[str, ...]
    json_files: tuple[JsonFingerprint, ...]
    links: tuple[LinkFingerprint, ...]


class DatasetFingerprint(BaseModel):
    """可持久化且深度不可变的数据集导航状态；不含时间或存储根状态。

    Attributes:
        model_config: 冻结且拒绝未知字段，嵌套对象也冻结。
        schema_version: 指纹编码版本，固定1，与导航 JSON schema_version 无关。
        nav_root: 注入导航根的绝对路径文本，不 resolve；防止不同根的预览互用。
        dataset_id: 原编号；只能按损坏入口位置观察时为 None，不产生临时永久编号。
        entries: 按相对路径升序，包含数据集入口和 known_entry_paths 的缺失标记。
        verifiable: 历史字段；新观察仅表示入口结构能否枚举，不用于授权或内容验证。
    """

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
    schema_version: Literal[1] = 1
    nav_root: str = Field(min_length=1)
    dataset_id: str | None
    entries: tuple[EntryFingerprint, ...]
    verifiable: bool


def fingerprint_dataset(
    nav_root: Path,
    dataset_id: str | None,
    *,
    known_entry_paths: tuple[str, ...],
    checkpoint: Callable[[], None],
) -> DatasetFingerprint:
    """读取数据集入口的轻量结构，兼容历史状态编码，不生成文件指纹。

    Args:
        nav_root: 已配置的绝对真实目录，路径分量不得是软链接。
        dataset_id: 非空永久编号；None 只用于完全无法识别身份的入口。
        known_entry_paths: 已知入口路径，可为空，去重且不含 ..；编号为None时必须恰好一个。
        checkpoint: 必填的取消或停止检查点。

    Returns:
        按相对路径升序的结构记录；包括声明此编号的入口和已知路径的缺失标记。
        json_files恒为空；保留直属子项名字及实际readlink字面目标。
        只读信息文件关联身份，不读取其他JSON，不以结构比较授权发布或写入。

    Raises:
        InputError: 路径、编号、已知路径不合约或目录项数超过现有预算。
        ExternalError: 导航根或视图无法枚举，无法确定完整入口集合。
        JobCancelledError: 检查点收到人为取消。
        WorkerStoppingError: 检查点收到worker停止。

    Side Effects:
        无；只读导航目录、信息文件和软链接自身，不访问链接目标、不写导航或索引。

    Time Semantics:
        同步单次观察，不取墙钟、不重试；结果只描述本次看到的入口结构。
    """
    observed = collect(nav_root, checkpoint)
    return select(nav_root, dataset_id, known_entry_paths, observed, checkpoint)


def collect(
    root: Path, checkpoint: Callable[[], None]
) -> dict[str, tuple[EntryFingerprint, frozenset[str], bool]]:
    """一次枚举所有入口；不读取附加JSON，也不累计文件字节。"""
    from rdp.jobs.datasets.reading import discover_entries

    return {
        str(location.path): entry(root, str(location.path), checkpoint)
        for location in discover_entries(root).entries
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
            or len(parsed.parts) != 2
            or parsed.parts[0] != DATASET_DIRNAME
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

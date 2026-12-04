"""存储路径有限解析（领域层，12 L1）：在已核对的根内解析，不跟随越界目标。

pathlib.resolve不能在跨根前停下，故用标准库lstat/readlink逐分量观察；
实际I/O全部由调用方放进M0访问预算。只读观察不能防御平台外并发改链。
"""

import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from rdp.jobs.datasets.types import EntrySnapshot, JsonValue

# Linux路径解析的软链接次数上限；循环链按不存在处理，不无限迭代。
MAX_SYMLINKS = 40
# 历史正文采用](<绝对路径>)，同时接受无空白的普通Markdown本地链接；不取展示文字。
_LOCAL_LINK = re.compile(r"\]\((?:<(/[^>]+)>|(/[^\s)]+))\)")


@dataclass(frozen=True)
class PathObservation:
    """一次受限路径观察。

    Attributes:
        resolved: 已消去已见软链接的绝对路径，越界时只保留目标文本。
        exists: 存在为True，缺失或循环为False，越过当前根尚未检查为None。
    """

    resolved: Path
    exists: bool | None


def inspect_path(path: Path, root: Path) -> PathObservation:
    """逐分量检查；跨出当前根即停，不stat外部目标。"""
    target = path
    followed = 0
    while target.is_relative_to(root):
        current = root
        parts = target.relative_to(root).parts
        redirected = False
        for index, part in enumerate(parts):
            if part == "..":
                current = current.parent
                if not current.is_relative_to(root):
                    return PathObservation(current / Path(*parts[index + 1 :]), None)
                continue
            current /= part
            try:
                mode = current.lstat().st_mode
            except (FileNotFoundError, NotADirectoryError):
                return PathObservation(target, False)
            if stat.S_ISLNK(mode):
                target = current.parent / current.readlink() / Path(*parts[index + 1 :])
                followed += 1
                if followed > MAX_SYMLINKS:
                    return PathObservation(target, False)
                redirected = True
                break
        if not redirected:
            return PathObservation(current, True)
    return PathObservation(target, None)


def locate_path(path: Path, roots: tuple[Path, ...]) -> Path:
    """只归一进入登记根之前的父目录；根内的..必须留待软链接展开后处理。"""
    current = Path(path.anchor)
    for index, part in enumerate(path.parts[1:], start=1):
        current = current.parent if part == ".." else current / part
        if current in roots:
            return current / Path(*path.parts[index + 1 :])
    return current


@dataclass(frozen=True)
class Reference:
    """一个需要存在性检查的引用。"""

    field: str
    path: str
    rule: str
    notice: bool = True


def references(entry: EntrySnapshot) -> Iterator[Reference]:
    """只提取契约要求的引用；original_path及其他自由文本不作路径推断。"""
    for ordinal, path in enumerate(entry.dataset_roots):
        yield Reference(f"dataset_roots[{ordinal}]", path, "DATASET_ROOT_MISSING", False)
    for document in entry.documents:
        data = document.payload
        if data is None:
            continue
        yield from _document_references(document.name, data)


def _document_references(name: str, data: dict[str, JsonValue]) -> Iterator[Reference]:
    """按文件职责选取引用，避免把普通未知字段当成路径。"""
    if name == "数据集信息.json":
        yield from _information_references(data)
        return
    field, rule = (
        ("excluded_from_navigation", "EXCLUDED_PATH_MISSING")
        if name == "原始路径.json"
        else ("子任务", "TASK_REFERENCE_MISSING")
    )
    for location, value in _strings(data if name == "子任务.json" else data.get(field), field):
        if value.startswith("/"):
            yield Reference(location, value, rule)


def _strings(value: JsonValue, field: str) -> Iterator[tuple[str, str]]:
    """顺序遍历有限JSON树，跳过首次登记路径，不把数字拼成路径。"""
    if isinstance(value, str):
        yield field, value
    elif isinstance(value, list):
        for ordinal, child in enumerate(value):
            yield from _strings(child, f"{field}[{ordinal}]")
    elif isinstance(value, dict):
        for key, child in value.items():
            if key != "original_path":
                yield from _strings(child, f"{field}.{key}")


def _information_references(data: dict[str, JsonValue]) -> Iterator[Reference]:
    """只检查summary_path和14项中的本地链接；外网URL不访问。"""
    summary = data.get("summary_path")
    if isinstance(summary, str) and summary.startswith("/"):
        yield Reference("summary_path", summary, "SUMMARY_PATH_MISSING")
    for field, value in _strings(data.get("fields"), "fields"):
        if field.endswith(".value_markdown"):
            for match in _LOCAL_LINK.finditer(value):
                yield Reference(field, match[1] or match[2], "MARKDOWN_REFERENCE_MISSING")

"""发现登记范围内的输入；小包发现时深验，大包完整性由受管解压验证。"""

import gzip
import io
import os
import re
import stat
import tarfile
import time
import zlib
from collections import defaultdict
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import BinaryIO

from rdp.infra.diagnostics import Diagnostic, DiagnosticLevel, DiagnosticObject
from rdp.jobs.agibot_g2._io import diagnostic, directory, metadata, reader
from rdp.jobs.agibot_g2.evidence import FileStamp, InputGroup, RegisteredSource
from rdp.jobs.datasets._readonly import open_fd

# 单次扫描上限对应平台规模；归档只用固定大小窗口解码，不把多卷拼到磁盘。
_ENTRY_LIMIT = 8_000_000
# 每个独立 gzip 流的发现校验阈值，单位字节；大包交给一次受管解压验证。
_FULL_STREAM_CHECK_LIMIT = 1024 * 1024
_BLOCK = 1024 * 1024
_ARCHIVE = re.compile(r"(.+\.tar\.gz)(?:\.(\d{3}))?(\.aria2)?\Z")


def is_redundant_sibling_archive(path: Path, subset_root: Path) -> bool:
    """识别与已解压 v2.1 子集并存于同一根目录、且不含 .aria2 的冗余归档文件。"""
    return (
        path.parent == subset_root
        and not path.name.endswith(".aria2")
        and _ARCHIVE.fullmatch(path.name) is not None
    )


def is_extracted_v21_dir(root: Path) -> bool:
    """判断目录自身是否为已展开的完整 v2.1 子集目录（含 meta/info.json、data、videos）。"""
    try:
        return (
            root.is_dir()
            and (root / "data").is_dir()
            and (root / "videos").is_dir()
            and metadata(root / "meta/info.json").get("codebase_version") == "v2.1"
        )
    except (OSError, ValueError):
        return False


def _walk(fd: int, relative: Path, budget: list[int]) -> Iterator[FileStamp]:
    """按描述符递归，不跟随目录链接或打开设备；对目录枚举也禁止 atime 回退。"""
    if len(relative.parts) > 64:
        raise ValueError("目录层级超过 64 层")
    with os.scandir(fd) as entries:
        for entry in entries:
            budget[0] -= 1
            if budget[0] < 0:
                raise ValueError("登记目录项数超过扫描预算")
            path = relative / entry.name
            st = entry.stat(follow_symlinks=False)
            if stat.S_ISREG(st.st_mode):
                yield FileStamp(path.as_posix(), st.st_size, st.st_mtime_ns)
            elif stat.S_ISDIR(st.st_mode):
                child = open_fd(Path(entry.name), directory=True, dir_fd=fd)
                try:
                    yield from _walk(child, path, budget)
                finally:
                    os.close(child)
            else:
                raise ValueError(f"登记范围包含链接或特殊文件：{path}")


def snapshot(root: Path) -> tuple[FileStamp, ...]:
    """完整文件集合按相对名称排序，整数纳秒不经浮点转换。"""
    st = root.lstat()
    if stat.S_ISREG(st.st_mode):
        return (FileStamp(root.name, st.st_size, st.st_mtime_ns),)
    with directory(root) as fd:
        return tuple(sorted(_walk(fd, Path(), [_ENTRY_LIMIT]), key=lambda f: f.relative))


class _Parts:
    """给 gzip 的顺序读取接口；每次只打开一个源卷。"""

    def __init__(self, paths: Iterator[Path], stack: ExitStack) -> None:
        """用外部上下文确保异常也回收当前卷。"""
        self.paths = paths
        self.stack = stack
        self.part: BinaryIO | None = None

    def seek(self, offset: int, whence: int = 0) -> int:
        """分卷流只作顺序校验，不支持随机定位。"""
        raise io.UnsupportedOperation("归档验证只支持顺序读取")

    def read(self, size: int = -1) -> bytes:
        """短卷边界不应向 gzip 返回虚假的 EOF。"""
        if size < 0:
            raise ValueError("归档验证只接受有界读取")
        data = bytearray()
        while len(data) < size:
            if self.part is None:
                path = next(self.paths, None)
                if path is None:
                    break
                self.part = self.stack.enter_context(reader(path))
            block = self.part.read(size - len(data))
            if not block:
                self.stack.close()
                self.part = None
            data.extend(block)
        return bytes(data)


def _validate_stream(stream: gzip.GzipFile) -> None:
    """禁止链接、越界、重复成员和第二个拼接 tar；读到 gzip EOF 校验每卷尾部。"""
    names: set[PurePosixPath] = set()
    deadline = time.monotonic() + 3600  # 与大包处理共用一小时单调时间上界。
    with tarfile.open(fileobj=stream, mode="r|") as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            if path.is_absolute() or ".." in path.parts or not (member.isdir() or member.isreg()):
                raise ValueError(f"不安全归档成员：{member.name}")
            if path in names or len(names) >= _ENTRY_LIMIT or time.monotonic() >= deadline:
                raise ValueError("重复归档成员或归档超限")
            names.add(path)
        # GNU tar --ignore-zeros 会继续解释零块后的内容，因此不能忽略第二个头。
        padding = 0
        while tail := archive.fileobj.read(_BLOCK):
            if any(tail) or time.monotonic() >= deadline:
                raise ValueError("tar 末尾含额外归档或超时")
            padding += len(tail)
        if not names or padding < tarfile.BLOCKSIZE:
            raise ValueError("tar 缺少完整结束标记或没有成员")


def _archive_group(
    source: RegisteredSource, root: Path, name: str, files: list[FileStamp]
) -> InputGroup:
    """确认连续卷号和 gzip/tar 完整性，不将 .aria2 当成可忽略旁件。"""
    if any(f.relative.endswith(".aria2") for f in files):
        raise ValueError("存在未完成下载标记 .aria2")
    split = files[0].relative != name
    expected = [f"{name}.{i:03d}" for i in range(len(files))] if split else [name]
    if [f.relative for f in files] != expected:
        raise ValueError("缺卷、混用普通归档或分卷不连续")
    if any(f.size_bytes == 0 for f in files):
        raise ValueError("归档存在空卷")
    if sum(f.size_bytes for f in files) > _FULL_STREAM_CHECK_LIMIT:
        with reader(root / files[0].relative) as stream:
            if stream.read(2) != b"\x1f\x8b":
                raise ValueError("归档首卷缺少 gzip 魔数")
    else:
        with ExitStack() as stack:
            parts = _Parts((root / f.relative for f in files), stack)
            with gzip.GzipFile(fileobj=parts, mode="rb") as stream:
                _validate_stream(stream)
    return InputGroup(source, "split_archive" if split else "archive", name, tuple(files))


def issue(source: RegisteredSource, relative: str, text: str) -> Diagnostic:
    """保存机器可读的归属，其他任务无需因这一份坏包停掉。"""
    return diagnostic(f"{source.source_id}/{relative}：{text}").model_copy(
        update={
            "objects": (
                DiagnosticObject(key="source_id", value=source.source_id),
                DiagnosticObject(key="relative", value=relative),
            )
        }
    )


def _subsets(
    source: RegisteredSource, root: Path, files: tuple[FileStamp, ...], blocked: list[Diagnostic]
) -> Iterator[InputGroup]:
    """按实际 meta/info.json 定位子集，不对 data 嵌套或根直含 meta 作布局猜测。"""
    groups: dict[Path, list[FileStamp]] = {
        Path(f.relative).parent.parent: []
        for f in files
        if Path(f.relative).parts[-2:] == ("meta", "info.json")
    }
    for file in files:
        owners = [parent for parent in Path(file.relative).parents if parent in groups]
        if len(owners) > 1:
            raise ValueError("子集目录相互嵌套，归属不唯一")
        if owners:
            groups[owners[0]].append(file)
    for path, members in groups.items():
        try:
            if metadata(root / path / "meta/info.json").get("codebase_version") != "v2.1":
                raise ValueError("不是 v2.1 子集")
        except (ValueError, OSError) as error:
            blocked.append(issue(source, str(path), str(error)))
            continue
        if is_extracted_v21_dir(root / path):
            members = [
                f for f in members if not is_redundant_sibling_archive(Path(f.relative), path)
            ]
        yield InputGroup(source, "extracted", path.as_posix(), tuple(members))


def inventory(source: RegisteredSource) -> tuple[list[InputGroup], list[Diagnostic]]:
    """局部坏包单独返回原因，保证同源其他独立归档仍可检查。"""
    root = source.resolved_path
    files = snapshot(root)
    base = root if root.is_dir() else root.parent
    archives: dict[str, list[FileStamp]] = defaultdict(list)
    blocked: list[Diagnostic] = []
    for file in files:
        match = _ARCHIVE.fullmatch(file.relative)
        if match:
            archives[match[1]].append(file)
        elif file.relative.endswith(".aria2"):
            blocked.append(issue(source, file.relative, "下载未完成"))
    groups = list(_subsets(source, base, files, blocked))
    extracted_roots = {Path(g.relative) for g in groups if is_extracted_v21_dir(base / g.relative)}
    for name, members in archives.items():
        if Path(name).parent in extracted_roots and not any(
            f.relative.endswith(".aria2") for f in members
        ):
            blocked.append(
                issue(source, name, "同目录已有已解压的 v2.1 子集，已跳过冗余归档").model_copy(
                    update={"level": DiagnosticLevel.WARNING}
                )
            )
            continue
        try:
            groups.append(_archive_group(source, base, name, members))
        except (ValueError, EOFError, gzip.BadGzipFile, zlib.error, tarfile.TarError) as error:
            blocked.append(issue(source, name, str(error)))
    return groups, blocked


def _file_stamp(path: Path, relative: str) -> FileStamp:
    """仅 stat 登记卷本身；文件被替换为目录时也绝不枚举其内容。"""
    st = path.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("归档成员不是普通文件")
    return FileStamp(relative, st.st_size, st.st_mtime_ns)


def registered_files(
    sources: tuple[RegisteredSource, ...],
) -> tuple[list[InputGroup], list[Diagnostic]]:
    """只从同父目录的已登记普通文件恢复归档、分卷组件和下载标记；不扫描磁盘邻居。"""
    groups: list[InputGroup] = []
    blocked: list[Diagnostic] = []
    components: list[InputGroup] = []
    by_name: dict[str, list[RegisteredSource]] = defaultdict(list)
    for entry in sorted(sources, key=lambda e: e.resolved_path.name):
        name = entry.resolved_path.name
        if match := _ARCHIVE.fullmatch(name):
            by_name[match[1]].append(entry)
        else:
            blocked.append(
                issue(
                    entry,
                    name,
                    "未完成下载标记 .aria2" if name.endswith(".aria2") else "无法识别的登记文件",
                )
            )
    for name, members in by_name.items():
        first = members[0]
        try:
            stamps = [_file_stamp(s.resolved_path, s.resolved_path.name) for s in members]
            group = _archive_group(first, first.resolved_path.parent, name, stamps)
        except (ValueError, EOFError, OSError, zlib.error, tarfile.TarError) as error:
            blocked.append(issue(first, name, str(error)))
        else:
            group = replace(group, extra_sources=tuple(members[1:]))
            if group.kind == "split_archive" and name in {
                "data.tar.gz",
                "meta.tar.gz",
                "videos.tar.gz",
            }:
                components.append(group)
            else:
                groups.append(group)
    if components:
        # 同一子集的三个 tar 流各自有独立 gzip 头，但共享一个解压目标。
        entries = tuple(s for g in components for s in (g.source, *g.extra_sources))
        groups.append(
            replace(
                components[0],
                files=tuple(f for g in components for f in g.files),
                extra_sources=entries[1:],
            )
        )
    return groups, blocked


def recheck_group(group: InputGroup) -> None:
    """复核本组登记成员的路径、大小和时间；不重新读取已发现的归档流。"""
    root = group.source.resolved_path
    if group.kind == "extracted":
        base_dir = root / group.relative
        skip_archives = is_extracted_v21_dir(base_dir)
        current = tuple(
            replace(f, relative=str(Path(group.relative) / f.relative))
            for f in snapshot(base_dir)
            if not (skip_archives and is_redundant_sibling_archive(Path(f.relative), Path()))
        )
    else:
        base = root if root.is_dir() else root.parent
        current = tuple(_file_stamp(base / f.relative, f.relative) for f in group.files)
    if current != group.files:
        raise ValueError("登记输入集合或文件元数据变化")

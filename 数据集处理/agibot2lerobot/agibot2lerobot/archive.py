"""共用本体感知归档（proprio_stats/*.tar）的成员索引。

归档有几十 GB，所有任务共用。第一次扫一遍包头，记下每个 h5 成员的数据偏移和大小并缓存；
之后读某一集的 h5 只需按偏移读那一段，不用解压。缓存按归档路径、大小和修改时间区分，归档变了自动重建。
"""

from __future__ import annotations

import hashlib
import os
import tarfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from . import fsio
from .report import Reporter, ToolError


@dataclass(frozen=True)
class Member:
    """归档里的一个文件：名字、数据起始偏移、字节数、修改时间（秒）。"""

    name: str
    offset: int
    size: int
    mtime: int


def safe_member(member: tarfile.TarInfo) -> bool:
    path = PurePosixPath(member.name)
    return not path.is_absolute() and ".." not in path.parts and (member.isdir() or member.isfile())


def open_tar(path: Path) -> tuple[tarfile.TarFile, object]:
    raw = fsio.open_ro_seq(path)
    try:
        return tarfile.open(fileobj=raw, mode="r:"), raw
    except tarfile.TarError as error:
        raw.close()
        raise ToolError(f"打不开归档 {path}：{error}") from error


def iter_members(archive: tarfile.TarFile) -> Iterator[tarfile.TarInfo]:
    """逐条遍历 tar 成员并立即清空内部 members 缓存，防止 45+ GB 归档的数十万 depth 成员撑爆内存。"""
    while (member := archive.next()) is not None:
        try:
            yield member
        finally:
            archive.members.clear()


def proprio_index(tar_path: Path, cache_dir: Path, reporter: Reporter) -> dict[str, list[list]]:
    """{任务: [[成员名, 数据偏移, 大小, 修改时间], ...]}；有缓存就直接用。"""
    stat = os.stat(tar_path)
    # 以归档文件名+大小+纳秒修改时间为键，避免跨作业不同只读视图路径导致 45 GB 索引无法复用。
    key = hashlib.sha1(f"{tar_path.name}|{stat.st_size}|{stat.st_mtime_ns}".encode()).hexdigest()[:16]
    cache = cache_dir / f"{tar_path.stem}.{key}.json"
    if cache.is_file():
        try:
            loaded = fsio.read_json(cache)
            if isinstance(loaded, dict):
                return loaded
        except (ValueError, KeyError):
            pass
    reporter.log(f"首次扫描共用归档 {tar_path.name}（{fsio.human(stat.st_size)}），建立成员索引 ...")
    index: dict[str, list[list]] = {}
    archive, raw = open_tar(tar_path)
    with raw, archive:
        for member in iter_members(archive):
            if not member.isfile() or not safe_member(member):
                continue
            parts = PurePosixPath(member.name).parts
            if len(parts) >= 2 and parts[0].isdigit():
                index.setdefault(parts[0], []).append([member.name, member.offset_data, member.size, member.mtime])
    fsio.write_json(cache, index, indent=None)
    return index


def proprio_members(tar_paths: list[Path], cache_dir: Path, task_id: str,
                    reporter: Reporter) -> dict[str, tuple[Path, Member]]:
    """某任务在共用归档里的 h5：{episode: (归档, 成员)}。同一集出现在多个归档时取排在前面的。"""
    found: dict[str, tuple[Path, Member]] = {}
    for tar_path in sorted(tar_paths):
        for name, offset, size, mtime in proprio_index(tar_path, cache_dir, reporter).get(task_id, []):
            parts = PurePosixPath(name).parts
            if len(parts) == 3 and parts[2] == "proprio_stats.h5" and parts[1].isdigit():
                found.setdefault(parts[1], (tar_path, Member(name, offset, size, mtime)))
    return found

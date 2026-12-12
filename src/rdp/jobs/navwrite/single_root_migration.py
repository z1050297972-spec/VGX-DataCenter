"""离线迁移导航目录。先验证、备份，再移动和原子替换，始终不跟随数据软链接。"""

import gzip
import hashlib
import os
import shutil
import stat
import tarfile
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from rdp.infra.diagnostics import InputError
from rdp.infra.state import StatePaths
from rdp.jobs.datasets import _io
from rdp.jobs.datasets.catalog import DATASET_DIRNAME, REQUIRED_DOCUMENTS
from rdp.jobs.datasets.types import EntryLocation, JsonObject, JsonValue, View
from rdp.jobs.navwrite.errors import nav_external_error, nav_input_error
from rdp.jobs.navwrite.jsonio import (
    dump_navigation_json,
    load_navigation_json,
    regenerate_derived_fields,
)
from rdp.jobs.navwrite.policy import PREVIEW_FORMAT_VERSION
from rdp.jobs.worker import worker_lock

_RULE = "NAV_SINGLE_ROOT"
_SCENES = {"实验室": "lab"}
_TASKS = {
    "叠衣服": "fold",
    "洗碗": "wipe_clean",
    "开冰箱": "articulated",
    "多任务聚合": "multi_task",
    "多任务合集": "multi_task",
}


@dataclass(frozen=True)
class MigrationResult:
    """仅统计本次实际变更，重复执行无变化时不再归档。"""

    backup: Path | None
    moved: int
    normalized: int
    removed: int
    skipped: tuple[str, ...]


def _normalize(payload: JsonObject) -> int:
    """仅更新顶层分类，说明正文（包括第 6 项）始终保持原样。"""
    count = 0
    for key, aliases in (("scene", _SCENES), ("tasks", _TASKS)):
        raw = payload.get(key)
        if key == "scene" and isinstance(raw, str):
            values: list[JsonValue] = [raw]
        elif isinstance(raw, list):
            values = raw
        else:
            continue
        if any(not isinstance(value, str) for value in values):
            continue
        cleaned: list[JsonValue] = []
        for value in values:
            if isinstance(value, str):
                code = aliases.get(value.strip(), value.strip())
                if not code or code in cleaned:
                    count += 1
                    continue
                cleaned.append(code)
                count += int(value != code or isinstance(raw, str))
        payload[key] = cleaned
    return count


def _rewrite_references(value: JsonValue, field: str = "") -> JsonValue:
    """只改路径字段中的相对书签，保留跨库引用的名称、原始绝对路径和说明正文。"""
    if isinstance(value, dict):
        return {key: _rewrite_references(child, key) for key, child in value.items()}
    if isinstance(value, list):
        return [_rewrite_references(child, field) for child in value]
    if not isinstance(value, str) or field not in {
        "entry_path",
        "entry_paths",
        "subtask_json_paths",
    }:
        return value
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return value
    if parts[0] == "按任务" and len(parts) >= 2:
        return "/".join((DATASET_DIRNAME, *parts[1:]))
    if parts[0] == "按格式" and len(parts) >= 3:
        start = 3 if parts[1] == "lerobot" else 2
        if len(parts) > start:
            return "/".join((DATASET_DIRNAME, *parts[start:]))
    return value


def _changes(directory: Path) -> tuple[dict[str, bytes], int, list[str]]:
    """损坏的文件保留现场，交给目录体检，不能用空文档覆盖。"""
    location = EntryLocation(
        PurePosixPath(DATASET_DIRNAME, directory.name), View.DATASET, None, None, directory.name
    )
    changes: dict[str, bytes] = {}
    skipped: list[str] = []
    count = 0
    with _io.directory(directory) as descriptor:
        for name in REQUIRED_DOCUMENTS:
            try:
                content = _io.read_file(descriptor, name, lambda: None)
            except FileNotFoundError:
                continue
            try:
                old = load_navigation_json(content)
                if name == "数据集信息.json":
                    updated = dict(old)
                    count += _normalize(updated)
                else:
                    updated = regenerate_derived_fields(old, location)
                    for key in (
                        "tasks",
                        "task_metadata",
                        "entry_path",
                        "entry_paths",
                        "subtask_json_paths",
                    ):
                        if key in updated:
                            updated[key] = _rewrite_references(updated[key], key)
                if updated != old:
                    changes[name] = dump_navigation_json(updated)
            except InputError:
                skipped.append(str(location.path / name))
    return changes, count, skipped


def _replace(path: Path, content: bytes) -> None:
    """同目录写入并刷盘，避免中断后留下半份 JSON。"""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            os.fchmod(stream.fileno(), stat.S_IMODE(path.lstat().st_mode))
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            temporary.replace(path)
            with _io.directory(path.parent) as descriptor:
                os.fsync(descriptor)
        finally:
            temporary.unlink(missing_ok=True)


def _backup(root: Path, paths: StatePaths, now: datetime) -> Path:
    """归档保留链接文本、坏文件及未知元数据，不把数据盘内容复制进状态目录。"""
    paths.backups.mkdir(mode=0o700, exist_ok=True)
    with _io.directory(paths.backups):
        stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        target = paths.backups / f"nav-pre-single-root-{stamp}.tar.gz"
        with tempfile.NamedTemporaryFile(dir=paths.backups) as stream:
            with tarfile.open(fileobj=stream, mode="w:gz", dereference=False) as archive:
                for child in sorted(root.iterdir()):
                    if child.name not in {"工具", "解压样本"}:
                        archive.add(child, arcname=child.name)
            stream.flush()
            os.fsync(stream.fileno())
            # 独占发布，避免相同时间戳覆盖已有的唯一备份。
            os.link(stream.name, target)
        with _io.directory(paths.backups) as descriptor:
            os.fsync(descriptor)
    return target


def _entries(parent: Path) -> dict[str, Path]:
    """父目录和每个数据集都必须是普通目录，避免经软链改写其他位置。"""
    if not os.path.lexists(parent):
        return {}
    with _io.directory(parent) as descriptor:
        names = _io.names(descriptor)
        for name in names:
            if not stat.S_ISDIR(os.stat(name, dir_fd=descriptor, follow_symlinks=False).st_mode):
                raise nav_input_error(_RULE, f"{parent.name}/{name} 不是普通目录，请先检查")
        return {name: parent / name for name in names}


def _same(left: Path, right: Path) -> bool:
    """只接受完整内容相同的重复目录，不能仅凭编号相同删除一份记录。"""
    mode = left.lstat().st_mode
    if stat.S_IFMT(mode) != stat.S_IFMT(right.lstat().st_mode):
        return False
    if stat.S_ISLNK(mode):
        return left.readlink() == right.readlink()
    if stat.S_ISREG(mode):
        with left.open("rb") as a, right.open("rb") as b:
            return (
                hashlib.file_digest(a, "sha256").digest()
                == hashlib.file_digest(b, "sha256").digest()
            )
    if not stat.S_ISDIR(mode):
        return False
    names = {child.name for child in left.iterdir()}
    return names == {child.name for child in right.iterdir()} and all(
        _same(left / name, right / name) for name in names
    )


def _discard_old_previews(paths: StatePaths) -> None:
    """旧预览含双目录写入步骤。只检查平台预览的版本前缀，不解压整份计划。"""
    if not paths.nav_previews.exists():
        return
    # write_preview 使用 Pydantic 的紧凑编码，版本是首字段。
    header = ('{"format_version":' + str(PREVIEW_FORMAT_VERSION) + ",").encode()
    with _io.directory(paths.nav_previews) as descriptor:
        for filename in _io.names(descriptor):
            if not filename.endswith(".json.gz") or not filename.removesuffix(".json.gz").isdigit():
                continue
            if not stat.S_ISREG(
                os.stat(filename, dir_fd=descriptor, follow_symlinks=False).st_mode
            ):
                continue
            fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=descriptor)
            with os.fdopen(fd, "rb") as stream, gzip.GzipFile(fileobj=stream, mode="rb") as archive:
                try:
                    if archive.read(len(header)) == header:
                        continue
                except (gzip.BadGzipFile, EOFError):
                    # 损坏的预览无法用于确认，应与过期版本一起丢弃。
                    pass
            os.unlink(filename, dir_fd=descriptor)


def _migrate(root: Path, paths: StatePaths, now: datetime) -> MigrationResult:
    old, formats, destination = root / "按任务", root / "按格式", root / DATASET_DIRNAME
    current, legacy = _entries(destination), _entries(old)
    if os.path.lexists(formats):
        with _io.directory(formats):
            pass
    duplicates = current.keys() & legacy.keys()
    for name in duplicates:
        if not _same(current[name], legacy[name]):
            raise nav_input_error(_RULE, f"两处同名目录内容不同，已停止迁移，请核对 {name}")
    changes: dict[str, dict[str, bytes]] = {}
    normalized = 0
    skipped: list[str] = []
    for name, directory in (legacy | current).items():
        files, count, issues = _changes(directory)
        normalized += count
        skipped.extend(issues)
        if files:
            changes[name] = files
    changed = old.exists() or formats.exists() or bool(changes)
    backup = _backup(root, paths, now) if changed else None
    destination.mkdir(exist_ok=True)
    for name, directory in legacy.items():
        if name in duplicates:
            shutil.rmtree(directory)
        else:
            directory.rename(destination / name)
    for name, files in changes.items():
        for filename, content in files.items():
            _replace(destination / name / filename, content)
    removed = int(formats.exists())
    if removed:
        shutil.rmtree(formats)
    if old.exists():
        old.rmdir()
    _discard_old_previews(paths)
    return MigrationResult(
        backup, len(legacy) - len(duplicates), normalized, removed, tuple(skipped)
    )


def migrate_nav(nav_root: Path, paths: StatePaths, *, now: datetime) -> MigrationResult:
    """独占 worker 锁直至清理结束。失败后可用同一命令继续，原始归档保留。"""
    lock = worker_lock(paths)
    try:
        with _io.directory(nav_root):
            if paths.root.resolve().is_relative_to(nav_root):
                raise nav_input_error(_RULE, "状态目录不能位于导航目录内")
            return _migrate(nav_root, paths, now)
    except OSError as error:
        raise nav_external_error(
            _RULE, f"目录迁移中断，请检查文件权限和磁盘空间后重试（{error}）"
        ) from error
    finally:
        lock.finish(())

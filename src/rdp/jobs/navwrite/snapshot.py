"""轻量导航快照打包与停服恢复（领域层，M0-B）。

只打包导航层下的 `数据集/`、`已移除/` 中的目录、软链接（dereference=False，
绝不跟随指向真实数据的软链接）与 JSON 文件，自动跳过 `工具/` 等大型非数据集目录。
不依赖 navwrite.atomic / recovery / pipeline / jobs，以允许停服运维命令 rdp restore-nav
在符合 import-linter 边界的前提下复用恢复逻辑。
"""

import io
import os
import re
import shutil
import stat
import tarfile
import tempfile
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Final

from rdp.jobs.datasets.catalog import DATASET_DIRNAME, MAX_DOCUMENT_BYTES
from rdp.jobs.navwrite.errors import nav_external_error, nav_input_error

_RULE: Final = "NAV_SNAPSHOT"
# 只纳入与恢复数据集导航相关的三棵顶层目录，绝不打包或覆盖 工具/、文档/、索引/ 等目录。
SNAPSHOT_TOP_DIRS: Final = (DATASET_DIRNAME, "已移除")
SNAPSHOT_PREFIX: Final = "nav-snapshot-"
SNAPSHOT_SUFFIX: Final = ".tar.gz"
# 限制单份快照最大成员数，防止恶意或损坏归档触发解压炸弹。
_MAX_ARCHIVE_MEMBERS: Final = 200_000
# 限制导航目录树打包递归层数上限，防止异常超深嵌套触发 RecursionError。
_MAX_SNAPSHOT_DEPTH: Final = 32
_SAFE_LABEL_RE = re.compile(r"[^A-Za-z0-9._-]+")
_READ_CHUNK = 1024 * 1024


def create_nav_snapshot(
    nav_root: Path,
    snapshot_dir: Path,
    *,
    label: str,
    max_keep: int = 10,
) -> Path:
    """原子打包导航层轻量快照（仅目录、软链接与 JSON），并自动保留最新 max_keep 份。

    Args:
        nav_root: 导航层根目录绝对路径，不能是软链接。
        snapshot_dir: 快照存放目录，不存在时自动创建。
        label: 快照标签（如 job-123），非安全字符自动替换为下划线。
        max_keep: 最多保留的新快照数量，必须 >= 1。

    Returns:
        最终落盘的 .tar.gz 快照路径。
    """
    if max_keep < 1:
        raise nav_input_error(_RULE, f"max_keep 必须 >= 1，当前为 {max_keep}")
    if not nav_root.is_absolute() or nav_root.is_symlink() or not nav_root.is_dir():
        raise nav_input_error(
            _RULE, "导航根目录必须是已存在的真实绝对目录", objects=(("nav_root", str(nav_root)),)
        )
    safe_label = _SAFE_LABEL_RE.sub("_", label).strip("._-")[:64] or "snapshot"
    try:
        snapshot_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise nav_external_error(
            _RULE, "无法创建导航快照目录", objects=(("snapshot_dir", str(snapshot_dir)),)
        ) from error

    final_path = _allocate_snapshot_path(snapshot_dir, safe_label)
    tmp_path = snapshot_dir / f".{final_path.name}.tmp-{os.getpid()}-{id(final_path)}"
    try:
        with tmp_path.open("wb") as raw_stream:
            with tarfile.open(fileobj=raw_stream, mode="w:gz", dereference=False) as archive:
                for top_name in SNAPSHOT_TOP_DIRS:
                    top_path = nav_root / top_name
                    if not os.path.lexists(top_path):
                        continue
                    if top_path.is_symlink():
                        raise nav_input_error(
                            _RULE,
                            f"导航顶层目录 {top_name} 是软链接，拒绝打包",
                            objects=(("path", str(top_path)),),
                        )
                    if top_path.is_dir():
                        _archive_tree(archive, top_path, top_name)
            raw_stream.flush()
            os.fsync(raw_stream.fileno())
        tmp_path.replace(final_path)
        _fsync_dir(snapshot_dir)
    except OSError as error:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise nav_external_error(
            _RULE, "写入导航快照失败", objects=(("snapshot", str(final_path)),)
        ) from error
    except BaseException:
        with suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise

    _prune_old_snapshots(snapshot_dir, max_keep=max_keep)
    return final_path


def restore_nav_snapshot(snapshot_path: Path, nav_root: Path) -> int:
    """校验归档安全性后，将轻量快照恢复到导航层（仅停服运维恢复使用）。

    校验规则：拒绝绝对路径、`..`/`.` 穿越、非法顶层目录（只允许 数据集/已移除）、
    硬链接/特殊设备文件、超限单文件以及经软链接父目录的写入。

    Returns:
        成功恢复的归档成员总数（含目录、软链接与 JSON 文件）。
    """
    if not snapshot_path.is_file():
        raise nav_input_error(
            _RULE, "快照文件不存在或不是普通文件", objects=(("snapshot", str(snapshot_path)),)
        )
    if not nav_root.is_absolute() or nav_root.is_symlink():
        raise nav_input_error(
            _RULE, "导航根目录必须是真实绝对路径", objects=(("nav_root", str(nav_root)),)
        )
    try:
        nav_root.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        raise nav_external_error(
            _RULE, "无法准备导航根目录", objects=(("nav_root", str(nav_root)),)
        ) from error

    for top_name in SNAPSHOT_TOP_DIRS:
        existing_top = nav_root / top_name
        if existing_top.is_symlink():
            raise nav_input_error(
                _RULE,
                f"目标导航顶层 {top_name} 是软链接，拒绝恢复覆盖",
                objects=(("path", str(existing_top)),),
            )

    try:
        with tarfile.open(snapshot_path, mode="r:gz") as archive:
            validated = _validate_members(archive)
            return _extract_and_swap(archive, validated, nav_root)
    except (tarfile.TarError, EOFError) as error:
        raise nav_input_error(
            _RULE,
            f"导航快照损坏或不是合法 tar.gz：{error}",
            objects=(("snapshot", str(snapshot_path)),),
        ) from error
    except OSError as error:
        raise nav_external_error(
            _RULE,
            f"恢复导航快照发生文件系统错误：{error}",
            objects=(("snapshot", str(snapshot_path)),),
        ) from error


def _allocate_snapshot_path(snapshot_dir: Path, safe_label: str) -> Path:
    """生成带 UTC 微秒时间戳的单调递增快照文件名，避免同微秒覆盖。"""
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S_%fZ")
    base = f"{SNAPSHOT_PREFIX}{stamp}-{safe_label}"
    candidate = snapshot_dir / f"{base}{SNAPSHOT_SUFFIX}"
    seq = 1
    while os.path.lexists(candidate):
        candidate = snapshot_dir / f"{base}_{seq:02d}{SNAPSHOT_SUFFIX}"
        seq += 1
    return candidate


def _archive_tree(
    archive: tarfile.TarFile, directory: Path, arc_dir: str, *, _depth: int = 0
) -> None:
    """递归打包单个目录树：只收目录、软链接原目标与 JSON 文件，绝不跟随软链接且限制最大深度 32。"""
    if _depth > _MAX_SNAPSHOT_DEPTH:
        raise nav_input_error(
            _RULE,
            f"导航目录层级超过上限（{_MAX_SNAPSHOT_DEPTH}）",
            objects=(("path", str(directory)),),
        )
    dir_stat = directory.lstat()
    dir_info = tarfile.TarInfo(name=arc_dir)
    dir_info.type = tarfile.DIRTYPE
    dir_info.mode = stat.S_IMODE(dir_stat.st_mode) or 0o755
    dir_info.mtime = int(dir_stat.st_mtime)
    archive.addfile(dir_info)

    with os.scandir(directory) as entries:
        sorted_entries = sorted(entries, key=lambda item: item.name)
    for entry in sorted_entries:
        child = directory / entry.name
        arc_child = f"{arc_dir}/{entry.name}"
        entry_stat = entry.stat(follow_symlinks=False)
        mode = entry_stat.st_mode
        if stat.S_ISLNK(mode):
            link_info = tarfile.TarInfo(name=arc_child)
            link_info.type = tarfile.SYMTYPE
            link_info.linkname = str(child.readlink())
            link_info.mode = 0o777
            link_info.mtime = int(entry_stat.st_mtime)
            archive.addfile(link_info)
        elif stat.S_ISDIR(mode):
            _archive_tree(archive, child, arc_child, _depth=_depth + 1)
        elif stat.S_ISREG(mode) and entry.name.lower().endswith(".json"):
            content = _read_regular_file_nofollow(child)
            file_info = tarfile.TarInfo(name=arc_child)
            file_info.type = tarfile.REGTYPE
            file_info.size = len(content)
            file_info.mode = stat.S_IMODE(mode) or 0o644
            file_info.mtime = int(entry_stat.st_mtime)
            archive.addfile(file_info, io.BytesIO(content))


def _read_regular_file_nofollow(path: Path) -> bytes:
    """以 O_NOFOLLOW 只读普通 JSON 文件，确保打包阶段不会误跟随软链接或读取超大文件。"""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise nav_input_error(
                _RULE, "期望普通文件但遇到非普通对象", objects=(("path", str(path)),)
            )
        if info.st_size > MAX_DOCUMENT_BYTES:
            raise nav_input_error(
                _RULE,
                f"JSON 文件超过 {MAX_DOCUMENT_BYTES} 字节预算",
                objects=(("path", str(path)),),
            )
        chunks: list[bytes] = []
        total = 0
        while block := os.read(fd, _READ_CHUNK):
            total += len(block)
            if total > MAX_DOCUMENT_BYTES:
                raise nav_input_error(
                    _RULE,
                    f"JSON 文件超过 {MAX_DOCUMENT_BYTES} 字节预算",
                    objects=(("path", str(path)),),
                )
            chunks.append(block)
        return b"".join(chunks)
    finally:
        os.close(fd)


def _prune_old_snapshots(snapshot_dir: Path, *, max_keep: int) -> None:
    """按文件名降序保留最新 max_keep 份快照，自动清理过期旧快照。"""
    existing = sorted(
        (
            entry
            for entry in snapshot_dir.iterdir()
            if entry.is_file()
            and not entry.is_symlink()
            and entry.name.startswith(SNAPSHOT_PREFIX)
            and entry.name.endswith(SNAPSHOT_SUFFIX)
        ),
        key=lambda item: item.name,
        reverse=True,
    )
    for stale in existing[max_keep:]:
        with suppress(OSError):
            stale.unlink(missing_ok=True)


def _validate_members(archive: tarfile.TarFile) -> list[tuple[PurePosixPath, tarfile.TarInfo]]:
    """解包前一次性校验归档全部成员，发现任何路径逃逸或非法类型即拒绝。"""
    members = archive.getmembers()
    if len(members) > _MAX_ARCHIVE_MEMBERS:
        raise nav_input_error(_RULE, f"快照成员数超过上限（{_MAX_ARCHIVE_MEMBERS}）")

    validated: list[tuple[PurePosixPath, tarfile.TarInfo]] = []
    seen_paths: set[PurePosixPath] = set()
    non_dir_paths: set[PurePosixPath] = set()

    for member in members:
        raw_name = member.name
        if not raw_name or "\x00" in raw_name or "\\" in raw_name or raw_name.startswith("/"):
            raise nav_input_error(
                _RULE, "快照包含非法路径或绝对路径", objects=(("member", raw_name),)
            )
        normalized = raw_name.rstrip("/")
        if not normalized:
            raise nav_input_error(_RULE, "快照包含空成员路径")
        parts = normalized.split("/")
        if any(part in ("", ".", "..") for part in parts):
            raise nav_input_error(
                _RULE, "快照包含目录穿越或非法路径段", objects=(("member", raw_name),)
            )
        if parts[0] not in SNAPSHOT_TOP_DIRS:
            raise nav_input_error(
                _RULE,
                f"快照包含不允许的顶层目录：{parts[0]}",
                objects=(("member", raw_name),),
            )
        pure = PurePosixPath(*parts)
        if pure.is_absolute():
            raise nav_input_error(_RULE, "快照包含绝对路径", objects=(("member", raw_name),))
        if pure in seen_paths:
            raise nav_input_error(_RULE, "快照包含重复成员路径", objects=(("member", raw_name),))
        seen_paths.add(pure)

        if member.isdir():
            pass
        elif member.issym():
            if not member.linkname or "\x00" in member.linkname:
                raise nav_input_error(_RULE, "快照软链接目标非法", objects=(("member", raw_name),))
            non_dir_paths.add(pure)
        elif member.isreg():
            if member.size < 0 or member.size > MAX_DOCUMENT_BYTES:
                raise nav_input_error(
                    _RULE,
                    f"快照文件大小超限（{member.size} 字节）",
                    objects=(("member", raw_name),),
                )
            non_dir_paths.add(pure)
        else:
            raise nav_input_error(
                _RULE,
                f"快照包含不支持的成员类型：{member.type!r}",
                objects=(("member", raw_name),),
            )
        validated.append((pure, member))

    # 禁止任何成员穿越归档内声明为软链接或普通文件的父路径。
    for pure, _ in validated:
        for ancestor in pure.parents:
            if ancestor in non_dir_paths:
                raise nav_input_error(
                    _RULE,
                    "快照成员试图穿过非目录路径",
                    objects=(("member", str(pure)), ("parent", str(ancestor))),
                )
    return validated


def _extract_to_staging(
    archive: tarfile.TarFile,
    validated: list[tuple[PurePosixPath, tarfile.TarInfo]],
    staging_dir: Path,
) -> None:
    """按目录→普通文件→软链接顺序解包至暂存目录，避免父目录缺失或穿越软链。"""
    for pure, member in validated:
        if member.isdir():
            staging_dir.joinpath(*pure.parts).mkdir(parents=True, exist_ok=True)
    for pure, member in validated:
        if not member.isreg():
            continue
        target = staging_dir.joinpath(*pure.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        extracted = archive.extractfile(member)
        if extracted is None:
            raise nav_input_error(_RULE, "无法读取快照文件内容", objects=(("member", str(pure)),))
        data = extracted.read(MAX_DOCUMENT_BYTES + 1)
        if len(data) > MAX_DOCUMENT_BYTES:
            raise nav_input_error(_RULE, "快照解压内容超限", objects=(("member", str(pure)),))
        mode = (member.mode & 0o666) or 0o644
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
        finally:
            os.close(fd)
    for pure, member in validated:
        if member.issym():
            target = staging_dir.joinpath(*pure.parts)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(member.linkname)


def _extract_and_swap(
    archive: tarfile.TarFile,
    validated: list[tuple[PurePosixPath, tarfile.TarInfo]],
    nav_root: Path,
) -> int:
    """先安全解包到同文件系统暂存目录，再按顶层目录切换，失败自动回退旧目录。"""
    staging_dir = Path(tempfile.mkdtemp(prefix=".rdp-nav-restore-stage-", dir=nav_root))
    backup_dir = Path(tempfile.mkdtemp(prefix=".rdp-nav-restore-backup-", dir=nav_root))
    moved_originals: list[str] = []
    placed_tops: list[str] = []
    try:
        _extract_to_staging(archive, validated, staging_dir)
        # 同文件系统切换三个允许的顶层目录，不碰 工具/、文档/、索引/。
        try:
            for top_name in SNAPSHOT_TOP_DIRS:
                live_top = nav_root / top_name
                staged_top = staging_dir / top_name
                if os.path.lexists(live_top):
                    live_top.rename(backup_dir / top_name)
                    moved_originals.append(top_name)
                if os.path.lexists(staged_top):
                    staged_top.rename(live_top)
                    placed_tops.append(top_name)
        except Exception:
            for top_name in reversed(placed_tops):
                live_top = nav_root / top_name
                if os.path.lexists(live_top) and not live_top.is_symlink():
                    shutil.rmtree(live_top)
            for top_name in reversed(moved_originals):
                backup_top = backup_dir / top_name
                if os.path.lexists(backup_top):
                    backup_top.rename(nav_root / top_name)
            raise
        _fsync_dir(nav_root)
        return len(validated)
    finally:
        # Python shutil.rmtree 逐层不跟链（os.scandir + unlink），绝不触碰软链接指向的真实数据。
        if staging_dir.exists() and not staging_dir.is_symlink():
            shutil.rmtree(staging_dir, ignore_errors=True)
        if backup_dir.exists() and not backup_dir.is_symlink():
            shutil.rmtree(backup_dir, ignore_errors=True)


def _fsync_dir(directory: Path) -> None:
    """刷盘目录元数据。"""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)

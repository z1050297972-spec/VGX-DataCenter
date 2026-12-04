"""二阶段暂存入库共享底座（领域层）：O_NOFOLLOW 目录描述符、不覆盖原子改名与移动意图恢复。

供下载入库（M2-05）与转换入库（M4-04）共同调用，消除跨包私有依赖；
状态锁文件与移动恢复目录保持既有命名以兼容在线升级与启动期恢复。
"""

import ctypes
import errno
import fcntl
import json
import os
import stat
import tempfile
import time
import unicodedata
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Literal, NoReturn, cast

from rdp.infra.config import StorageRootConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    ExternalError,
    InputError,
)
from rdp.infra.state import StatePaths
from rdp.infra.storage import StorageAccessChecker
from rdp.jobs._inherited_fds import INHERITED_FDS
from rdp.jobs.datasets.types import JsonObject, JsonValue
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite.changes import ChangeOutcome, read_change_record
from rdp.jobs.navwrite.create_models import INFORMATION_FIELD_NAMES
from rdp.jobs.navwrite.errors import nav_external_error
from rdp.jobs.navwrite.marker import is_navigation_write_blocked
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.registry import StorageUse
from rdp.jobs.storage import check_storage_before_job

# 锁存于状态目录，不访问存储根；等待 30 秒足以响应用户取消并避免无界等待。
LOCK_NAME = "download-staging.lock"
LOCK_WAIT_SECONDS = 30.0
# 移动恢复目录沿用既有名称，确保启动期 recover_ingest_moves 统一扫描下载与转换移动记录。
MOVE_MARKERS_DIR = "download-ingest-moves"
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _raise_invalid_path() -> NoReturn:
    """以固定文本报告不安全输入，避免回显不可信内容。"""
    raise InputError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.INPUT,
                stage="下载计划",
                source="平台",
                objects=(),
                rule="download.invalid_path",
                actual="仓库或目标路径不合法",
                expected="安全的相对路径及完整提交编号",
                consequence="未生成下载路径",
                next_step="检查仓库编号、目标路径和提交编号",
            ),
        )
    )


def target_parts(value: str) -> tuple[str, ...]:
    """按段拒绝控制字符、首尾空白和跨目录目标。"""
    parts = value.split("/")
    if any(
        not part
        or part in {".", ".."}
        or part != part.strip()
        or "\\" in part
        or any(unicodedata.category(char) == "Cc" for char in part)
        for part in parts
    ):
        _raise_invalid_path()
    return tuple(parts)


def file_parts(value: str) -> tuple[str, ...]:
    """保留仓库文件名空白，同时拒绝跨目录和控制字符。"""
    parts = value.split("/")
    if any(
        not part
        or part in {".", ".."}
        or "\\" in part
        or any(unicodedata.category(char) == "Cc" for char in part)
        for part in parts
    ):
        _raise_invalid_path()
    return tuple(parts)


def rename_noreplace(source: Path, target: Path) -> None:
    """Linux 原子不覆盖改名；NFSv3 等不支持 RENAME_NOREPLACE 时先验目标不存在再改名。"""
    libc = ctypes.CDLL(None, use_errno=True)
    rename = libc.renameat2
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    # Linux RENAME_NOREPLACE=1，AT_FDCWD=-100；目标存在时内核拒绝替换。
    result = rename(-100, os.fsencode(source), -100, os.fsencode(target), 1)
    if result == 0:
        return
    number = ctypes.get_errno()
    if number == errno.EEXIST:
        raise invalid_field("target", "不存在的模型目标目录")
    # NFSv3 等文件系统不支持 renameat2(RENAME_NOREPLACE)，内核返回 EINVAL/ENOSYS/EOPNOTSUPP；
    # 在导航写锁内复核源存在且目标缺失后再回退普通 rename，仍拒绝覆盖已有目标。
    if number in (errno.EINVAL, errno.ENOSYS, errno.EOPNOTSUPP):
        os.lstat(source)
        try:
            os.lstat(target)
        except FileNotFoundError:
            pass
        else:
            raise invalid_field("target", "不存在的模型目标目录")
        try:
            source.rename(target)
        except OSError as error:
            if error.errno in (errno.EEXIST, errno.ENOTEMPTY):
                raise invalid_field("target", "不存在的模型目标目录") from error
            raise
        return
    raise OSError(number, os.strerror(number))


@contextmanager
def open_directory(
    root: Path | int, parts: tuple[str, ...], *, create: bool = False
) -> Generator[int]:
    """逐层持有真实目录描述符，不跟随任何软链接。"""
    fd = os.dup(root) if isinstance(root, int) else os.open(root, _DIR_FLAGS)
    try:
        for part in parts:
            if create:
                with suppress(FileExistsError):
                    os.mkdir(part, dir_fd=fd)
            child = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def probe_staging(root: Path, stage: str, target: str) -> JsonObject:
    """只查同根目录身份和目标占用，供转换预览与改名前复核。"""
    with open_directory(root, target_parts(stage)) as fd:
        identity = os.fstat(fd)
    occupied = False
    try:
        with open_directory(root, target_parts(target)[:-1]) as fd:
            try:
                os.stat(target_parts(target)[-1], dir_fd=fd, follow_symlinks=False)
                occupied = True
            except FileNotFoundError:
                pass
    except FileNotFoundError:
        pass
    return {"dev": identity.st_dev, "ino": identity.st_ino, "target_exists": occupied}


def move_staging(
    root: Path,
    source: str,
    target: str,
    *,
    guard: Callable[[int, os.stat_result], None] | None = None,
) -> None:
    """两端固定父目录后复用内核不覆盖改名；绝不通过路径竞态跟随新软链接。"""
    before, after = target_parts(source), target_parts(target)
    with (
        open_directory(root, before[:-1]) as src,
        open_directory(root, after[:-1], create=True) as dst,
    ):
        info = os.stat(before[-1], dir_fd=src, follow_symlinks=False)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError("暂存目标不是普通目录")
        if guard is not None:
            guard(src, info)
        # /proc/self/fd 指向本进程持有的目录，沿用 renameat2 的不覆盖保证。
        rename_noreplace(
            Path(f"/proc/self/fd/{src}") / before[-1], Path(f"/proc/self/fd/{dst}") / after[-1]
        )
        os.fsync(src)
        os.fsync(dst)


def restore_staging(root: Path, stage: str, target: str, marker: Path) -> None:
    """只退回本次改名的 inode；目标碰撞或外部修改时保留恢复记录等待处理。"""
    identity = json.loads(marker.read_bytes())
    expected = (identity["dev"], identity["ino"])
    try:
        with open_directory(root, target_parts(stage)) as fd:
            info = os.fstat(fd)
            if (info.st_dev, info.st_ino) == expected:
                return
    except FileNotFoundError:
        pass
    with open_directory(root, target_parts(target)) as fd:
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) != expected:
            raise ValueError("正式目录身份变化，拒绝退回其他数据")
    move_staging(root, target, stage)


def atomic_bytes(path: Path, content: bytes) -> None:
    """同目录原子替换并 fsync，失败清理本次临时文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="wb", dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
            temporary.replace(path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            temporary.unlink(missing_ok=True)


def atomic_json(path: Path, content: str) -> None:
    """UTF-8 JSON 使用同一份原子落盘能力。"""
    atomic_bytes(path, content.encode("utf-8"))


def move_marker_path(paths: StatePaths, job_id: int) -> Path:
    """生成二阶段入库移动意图回执路径，供中断恢复扫描。"""
    return paths.root / MOVE_MARKERS_DIR / f"{job_id}.json"


def open_staging_lock(state_root: Path) -> int:
    """打开状态目录内固定的暂存互斥锁文件描述符（0600，CLOEXEC）。"""
    return os.open(
        state_root / LOCK_NAME, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
    )


@contextmanager
def staging_guard(state_root: Path, context: ExecutionContext) -> Generator[None]:
    """获取暂存清理/入库互斥锁（最多等待 30 秒，每 0.1 秒响应取消）。"""
    fd = open_staging_lock(state_root)
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    try:
        while True:
            context.reporter.check_cancelled()
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ExternalError(
                        (
                            Diagnostic(
                                level=DiagnosticLevel.ERROR,
                                category=DiagnosticCategory.EXTERNAL,
                                stage="下载互斥",
                                source="平台",
                                objects=(),
                                rule="download.staging_lock",
                                actual="等待暂存清理锁超时",
                                expected="暂存目录未被清理",
                                consequence="下载未开始",
                                next_step="检查清理作业后重新提交",
                            ),
                        )
                    ) from None
                context.reporter.wait(0.1)
        # 子进程持有同一打开文件描述符；worker 意外退出后，未回收工具仍阻止删除。
        token = INHERITED_FDS.set((fd,))
        try:
            yield
        finally:
            INHERITED_FDS.reset(token)
    finally:
        os.close(fd)


def check_root(
    root: StorageRootConfig, checker: StorageAccessChecker, checkpoint: Callable[[], None]
) -> None:
    """先确认可写许可和实际挂载身份，不能把未挂载的空目录当成存储根。"""
    check_storage_before_job(
        (StorageUse(root.name, write=True),), checker=checker, checkpoint=checkpoint
    )


def committed(paths: StatePaths, job_id: int) -> bool:
    """只以 M1 的永久提交记录为准，不因之后的索引/统计失败而移动已入库数据。"""
    if not (paths.nav_changes / f"{job_id}.json.gz").exists():
        return False
    return read_change_record(paths, job_id).outcome is ChangeOutcome.COMMITTED


def staging_access(
    action: Literal["move", "restore", "probe"],
    root: StorageRootConfig,
    stage: str,
    target: str,
    marker: Path,
) -> JsonObject:
    """在受限目录描述符边界内执行暂存探测、不覆盖改名或按回执退回。"""
    try:
        if action == "probe":
            return probe_staging(root.path, stage, target)
        if action == "move":
            move_staging(root.path, stage, target)
            return {}
        restore_staging(root.path, stage, target, marker)
        return {}
    except (ValueError, FileNotFoundError, NotADirectoryError, IsADirectoryError) as error:
        raise nav_external_error(
            "DOWNLOAD_INGEST_IO",
            f"入库改名失败：{error}",
            objects=(("storage_root", root.name),),
        ) from error
    except OSError as error:
        raise nav_external_error(
            "DOWNLOAD_INGEST_IO",
            f"入库文件系统访问失败：{error}",
            objects=(("storage_root", root.name),),
        ) from error


def rollback_move(
    deps: NavWriteDependencies,
    job_id: int,
    locations: tuple[StorageRootConfig, str, str],
    marker: Path,
) -> None:
    """导航已提交就保留正式目录；回滚失败则保留移动意图与目录供启动恢复。"""
    if not committed(deps.paths, job_id):
        with session_scope(deps.rescan.engine, read_only=True) as session:
            blocked = is_navigation_write_blocked(session)
        if blocked:
            raise nav_external_error(
                "DOWNLOAD_INGEST_RECOVERY", "导航层回滚失败，保留正式目录和移动记录"
            )
        root, stage, target = locations
        staging_access("restore", root, stage, target, marker)
    marker.unlink()


def _text(value: JsonValue) -> str:
    """元数据缺值或 unknown 都留空，不补成看似已核验的值。"""
    if value is None or value == "unknown":
        return ""
    return str(value)


def _shape(value: JsonValue) -> str:
    """保留结构化 shape 的各个轴，不猜测动作单位和控制语义。"""
    if not isinstance(value, dict) or not isinstance(value.get("shape"), list):
        return ""
    return " x ".join(str(item) for item in cast(list[JsonValue], value["shape"]))


def metadata_fields(metadata: JsonObject, size_bytes: int) -> dict[str, str]:
    """从 LeRobot 格式元信息填充可证明的 14 项字段，来源身份留给下载或转换调用方。"""
    result: dict[str, str] = dict.fromkeys(INFORMATION_FIELD_NAMES, "")
    features = metadata.get("features")
    features = features if isinstance(features, dict) else {}
    cameras = [
        f"{key}: {_shape(value)}"
        for key, value in features.items()
        if isinstance(value, dict) and value.get("dtype") == "video"
    ]
    result.update(
        {
            "数据大小": f"{size_bytes} bytes",
            "采集机器人型号": _text(metadata.get("robot_type")),
            "数据格式": _text(metadata.get("codebase_version")),
            "FPS": _text(metadata.get("fps")),
            "相机配置": "\n".join(cameras),
            "状态维度": _shape(features.get("observation.state")),
            "动作维度": _shape(features.get("action")),
        }
    )
    episodes, frames = metadata.get("total_episodes"), metadata.get("total_frames")
    if episodes is not None and frames is not None:
        result[INFORMATION_FIELD_NAMES[12]] = f"{episodes} episodes / {frames} frames"
    return result

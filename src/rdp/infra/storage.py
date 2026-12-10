"""存储根身份与只读访问契约（基础层，10、ADR 0006），不写数据、不决定作业结果。

Linux系统读取、mountinfo纯解析、挂载身份比较与访问预算分开；常规Web查询仅持有
MountInspector。M1.5-01的独立原文件查看器可复用访问预算，只读已登记链接目标。pathlib/stat/os 提供文件和设备号能力，
标准库及已批准依赖没有 mountinfo 解析器，只实现内核字段和四种转义的有限解析。
线程使用标准库 threading，设为 daemon；超时不无限 join，也无法强行结束卡死的 NFS 读取。
按存储根路径维护最多 1 个在途探针，避免反复超时累积阻塞线程，待原线程真正退出后才允许发起下一次探测。
检查只反映当时状态，不能保证随后实际 I/O 仍在线，更不授予任何目录写权限。
"""

import logging
import os
import posixpath
import re
import stat
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path
from threading import Event, Lock, Thread
from typing import Literal
from uuid import UUID

from rdp.infra.config import PlatformConfig, StorageConfig, StorageRootConfig
from rdp.infra.diagnostics import (
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
)
from rdp.infra.timeutil import ensure_utc

logger = logging.getLogger(__name__)

# Linux 适配器的系统路径集中于此；业务判断只依赖回调，测试用临时文件替换。
DEFAULT_MOUNTINFO_PATH = Path("/proc/self/mountinfo")
DEFAULT_UUID_DIRECTORY = Path("/dev/disk/by-uuid")
# 每50毫秒重查调用方控制信号，使停止/取消不受最长60秒存储访问预算拖延。
STORAGE_CHECKPOINT_INTERVAL_S = 0.05
# 页面“检测挂载路径”单次只读探针超时预算（秒），避免断联 NFS 拖垮 Web 接口。
STORAGE_PROBE_TIMEOUT_S = 5.0
# 宿主机已挂载盘快捷选择仅展示外部块设备与网络存储文件系统，过滤 proc/sysfs/tmpfs/overlay 等虚拟文件系统。
HOST_MOUNT_FILESYSTEMS: frozenset[str] = frozenset({"ext4", "nfs", "nfs4"})
# mountinfo 只转义内核文档定义的四种字符；一次替换避免把字面的反斜杠再次解释。
_MOUNT_ESCAPES = {"040": " ", "011": "\t", "012": "\n", "134": "\\"}
_MOUNT_ESCAPE_PATTERN = re.compile(r"\\(040|011|012|134)")
# Linux mountinfo协议：前六列固定，独立分隔符之后恰有三列。
_MOUNT_FIXED_COLUMNS = 6
_MOUNT_TAIL_COLUMNS = 3


class OfflineReason(StrEnum):
    """存储根离线的三种业务原因；读取基础设施失败不伪装成其中任一种。"""

    NOT_MOUNTED = "not_mounted"
    SOURCE_MISMATCH = "source_mismatch"
    TIMEOUT = "timeout"


# 诊断与页面共用唯一中文映射；API通过生成的OpenAPI扩展元数据交给前端，不手抄第二份。
OFFLINE_REASON_LABELS: Mapping[OfflineReason, str] = {
    OfflineReason.NOT_MOUNTED: "没挂载",
    OfflineReason.SOURCE_MISMATCH: "挂错了盘",
    OfflineReason.TIMEOUT: "超时",
}


@dataclass(frozen=True)
class DeviceNumber:
    """Linux 块设备身份，不依赖设备节点名字或别名。

    Attributes:
        major: 非负整数主设备号，无单位。
        minor: 非负整数次设备号，无单位。
    """

    major: int
    minor: int


@dataclass(frozen=True)
class MountRecord:
    """挂载表里一条记录的最小身份信息，不包含原文或敏感挂载选项。

    Attributes:
        mount_point: 解码后的绝对挂载点；不 resolve，不访问该路径。
        device: mountinfo 第三列的主次设备号。
        filesystem: 分隔符后第一列文件系统类型，区分 ext4/nfs/nfs4。
        source: 分隔符后第二列的解码来源文本，允许空串，不按设备节点名字比较 ext4。
        filesystem_root: 第四列解码后的原样文本，可为子目录或nsfs命名空间标识；
            不作Path规范化，只有精确的/才代表整个文件系统。
    """

    mount_point: Path
    device: DeviceNumber
    filesystem: str
    source: str
    filesystem_root: str


@dataclass(frozen=True)
class StorageRootStatus:
    """一个登记根的一次观察，不持久化为数据集事实。

    Attributes:
        name: 已校验配置名。
        path: 登记的绝对路径，无文件访问。
        writable: 平台登记的写许可。
        online: True 表示本次检查通过，False 表示离线。
        reason: 在线必须为 None，离线必须为 OfflineReason；TIMEOUT 仅由 worker 返回。
        checked_at: 检查结束时注入时钟的 aware UTC 时刻，不是读取开始时刻。
    """

    name: str
    path: Path
    writable: bool
    online: bool
    reason: OfflineReason | None
    checked_at: datetime


@dataclass(frozen=True)
class MountInfoEntry:
    """mountinfo 单行原始解析结果，保留叠层与挂载选项供 autofs 识别和只读探针使用。"""

    mount_id: int
    parent_id: int
    device: DeviceNumber
    filesystem_root: str
    mount_point: Path
    mount_options: tuple[str, ...]
    optional_fields: tuple[str, ...]
    filesystem: str
    source: str
    super_options: tuple[str, ...]

    @property
    def is_read_only(self) -> bool:
        """内核挂载选项或超级块选项任一含 ro 时视为只读挂载。"""
        return "ro" in self.mount_options or "ro" in self.super_options


@dataclass(frozen=True)
class HostMountInfo:
    """宿主机已挂载外部盘/NFS 摘要（不含系统虚拟文件系统与根目录 /）。"""

    mount_point: Path
    filesystem: str
    source: str
    mount_kind: Literal["ext4", "nfs"]
    uuid: str | None
    nfs_export: str | None
    read_only: bool
    is_autofs_stacked: bool


class ProbeItemStatus(StrEnum):
    """5 项挂载路径探针单条检查结果的红黄绿/跳过状态。"""

    PASS = "pass"  # noqa: S105  # 理由：稳定探针状态枚举值，不是密码。
    WARN = "warn"
    FAIL = "fail"
    SKIP = "skip"


@dataclass(frozen=True)
class ProbeCheckItem:
    """挂载路径可视化探针的单条检查结论。"""

    key: Literal["exists", "mount_identity", "mount_health", "writable", "path_conflict"]
    label: str
    status: ProbeItemStatus
    message: str
    hint: str | None = None


@dataclass(frozen=True)
class ProbeSystemAdapter:
    """只读存储路径探针的系统边界回调集合，便于测试隔离全部系统调用。"""

    read_mountinfo: Callable[[], str]
    device_uuid_map: Callable[[], Mapping[DeviceNumber, str]] | None = None
    uuid_directory: Path = DEFAULT_UUID_DIRECTORY
    stat_path: Callable[[Path], os.stat_result] | None = None
    access_writable: Callable[[Path], bool] | None = None


@dataclass(frozen=True)
class StorageProbeResult:
    """5 项只读挂载路径探针的完整结构化结果。"""

    path: Path
    normalized_path: str
    checks: tuple[ProbeCheckItem, ...]
    overall_status: Literal["pass", "warn", "fail"]
    mount_kind: Literal["ext4", "nfs", "local"]
    mount_point: Path | None
    uuid: str | None
    nfs_export: str | None
    is_subdirectory: bool
    is_autofs_stacked: bool
    is_read_only_mount: bool
    requires_local_dir_ack: bool
    can_submit: bool


def parse_mountinfo_entries(text: str) -> tuple[MountInfoEntry, ...]:
    """解析完整 mountinfo 文本并保留全部原始行（不去重叠层），用于 autofs 与挂载选项分析。"""
    entries: list[MountInfoEntry] = []
    for line in text.split("\n"):
        if not line:
            continue
        fields, separator = _split_mount_fields(line)
        mount_id = _parse_non_negative_int(fields[0], "第1列（mount_id）")
        parent_id = _parse_non_negative_int(fields[1], "第2列（parent_id）")
        device = _parse_device_number(fields[2])
        filesystem_root = _decode_mount_field(fields[3], "第4列（挂载根）")
        point = _decode_mount_field(fields[4], "第5列（挂载点）")
        mount_point = Path(point)
        if not mount_point.is_absolute() or "\x00" in point:
            raise ValueError("第5列（挂载点）须为不含NUL的绝对路径")
        mount_options = tuple(item for item in fields[5].split(",") if item)
        optional_fields = tuple(fields[6:separator])
        filesystem = fields[separator + 1]
        source = _decode_mount_field(fields[separator + 2], f"第{separator + 3}列（挂载来源）")
        super_options = tuple(item for item in fields[separator + 3].split(",") if item)
        entries.append(
            MountInfoEntry(
                mount_id=mount_id,
                parent_id=parent_id,
                device=device,
                filesystem_root=filesystem_root,
                mount_point=mount_point,
                mount_options=mount_options,
                optional_fields=optional_fields,
                filesystem=filesystem,
                source=source,
                super_options=super_options,
            )
        )
    return tuple(entries)


def _parse_non_negative_int(value: str, column: str) -> int:
    """解析 mountinfo 固定非负十进制整数列。"""
    if not value.isascii() or not value.isdecimal():
        raise ValueError(f"{column}须为非负十进制整数")
    return int(value)


def detect_autofs_stacked(entries: Sequence[MountInfoEntry], mount_point: Path) -> bool:
    """识别指定挂载点是否存在叠加 autofs 或 x-systemd.automount 自动挂载。"""
    for entry in entries:
        if entry.mount_point != mount_point:
            continue
        if (
            entry.filesystem == "autofs"
            or entry.source == "systemd-1"
            or "x-systemd.automount" in entry.mount_options
            or "x-systemd.automount" in entry.super_options
        ):
            return True
    return False


def resolve_device_uuid_map(
    uuid_directory: Path = DEFAULT_UUID_DIRECTORY,
) -> dict[DeviceNumber, str]:
    """只读反查 /dev/disk/by-uuid 下全部块设备号到小写标准 UUID 的映射，不碰存储根。"""
    _absolute_path(uuid_directory)
    if not uuid_directory.is_dir():
        return {}
    mapping: dict[DeviceNumber, str] = {}
    try:
        candidates = sorted(uuid_directory.iterdir(), key=lambda item: item.name)
    except OSError:
        return {}
    for entry in candidates:
        try:
            normalized = str(UUID(entry.name))
        except ValueError:
            continue
        if entry.name != normalized:
            continue
        try:
            info = entry.stat()
        except OSError:
            continue
        if not stat.S_ISBLK(info.st_mode):
            continue
        device = DeviceNumber(os.major(info.st_rdev), os.minor(info.st_rdev))
        mapping.setdefault(device, normalized)
    return mapping


def list_host_mounts(
    *,
    read_mountinfo: Callable[[], str],
    device_uuid_map: Callable[[], Mapping[DeviceNumber, str]] | None = None,
    uuid_directory: Path = DEFAULT_UUID_DIRECTORY,
) -> tuple[HostMountInfo, ...]:
    """列出宿主机当前已挂载的全部外部 ext4/nfs/nfs4 挂载点（过滤虚拟文件系统与根目录 /）。"""
    try:
        text = read_mountinfo()
    except OSError as error:
        raise _external_failure("host_mounts", "storage.mount_table", error) from error
    try:
        all_entries = parse_mountinfo_entries(text)
    except ValueError as error:
        raise _external_failure("host_mounts", "storage.mount_table", error) from error

    # 同挂载点叠层只保留最顶层（最后出现）条目用于判断当前生效文件系统。
    effective_by_mp: dict[Path, MountInfoEntry] = {}
    for entry in all_entries:
        effective_by_mp.pop(entry.mount_point, None)
        effective_by_mp[entry.mount_point] = entry

    candidates = [
        entry
        for entry in effective_by_mp.values()
        if entry.mount_point != Path("/") and entry.filesystem in HOST_MOUNT_FILESYSTEMS
    ]
    needs_uuid = any(entry.filesystem == "ext4" for entry in candidates)
    uuid_lookup: Mapping[DeviceNumber, str] = (
        (
            device_uuid_map()
            if device_uuid_map is not None
            else resolve_device_uuid_map(uuid_directory)
        )
        if needs_uuid
        else {}
    )
    results: list[HostMountInfo] = []
    for entry in sorted(candidates, key=lambda item: str(item.mount_point)):
        is_ext4 = entry.filesystem == "ext4"
        results.append(
            HostMountInfo(
                mount_point=entry.mount_point,
                filesystem=entry.filesystem,
                source=entry.source,
                mount_kind="ext4" if is_ext4 else "nfs",
                uuid=uuid_lookup.get(entry.device) if is_ext4 else None,
                nfs_export=None if is_ext4 else entry.source,
                read_only=entry.is_read_only,
                is_autofs_stacked=detect_autofs_stacked(all_entries, entry.mount_point),
            )
        )
    return tuple(results)


def probe_storage_path(
    path: Path,
    *,
    writable: bool,
    existing_roots: Sequence[StorageRootConfig],
    adapter: ProbeSystemAdapter,
    nav_root: Path | None = None,
    exclude_root_name: str | None = None,
    timeout_s: float = STORAGE_PROBE_TIMEOUT_S,
) -> StorageProbeResult:
    """对候选存储路径执行 5 项只读探针（带超时保护，绝不创建或修改任何文件）。"""
    PlatformConfig.validate_state_dir(path)
    normalized = posixpath.normpath(str(path))
    target = Path(normalized)

    try:
        mount_text = adapter.read_mountinfo()
    except OSError as error:
        raise _external_failure(normalized, "storage.mount_table", error) from error
    try:
        all_entries = parse_mountinfo_entries(mount_text)
    except ValueError as error:
        raise _external_failure(normalized, "storage.mount_table", error) from error

    mount_info = _resolve_target_mount_identity(target, all_entries, adapter)
    fs_probe = _run_bounded_fs_probe(
        target,
        check_writable=writable and not mount_info.is_read_only,
        adapter=adapter,
        timeout_s=timeout_s,
    )

    checks = (
        _build_exists_check(fs_probe, timeout_s),
        _build_mount_identity_check(mount_info),
        _build_mount_health_check(mount_info, fs_probe, timeout_s),
        _build_writable_check(writable, mount_info, fs_probe),
        _build_path_conflict_check(
            target,
            mount_info,
            existing_roots=existing_roots,
            nav_root=nav_root,
            exclude_root_name=exclude_root_name,
        ),
    )
    overall: Literal["pass", "warn", "fail"]
    if any(item.status is ProbeItemStatus.FAIL for item in checks):
        overall = "fail"
    elif any(item.status is ProbeItemStatus.WARN for item in checks):
        overall = "warn"
    else:
        overall = "pass"

    return StorageProbeResult(
        path=target,
        normalized_path=normalized,
        checks=checks,
        overall_status=overall,
        mount_kind=mount_info.mount_kind,
        mount_point=mount_info.mount_point,
        uuid=mount_info.uuid,
        nfs_export=mount_info.nfs_export,
        is_subdirectory=mount_info.is_subdirectory,
        is_autofs_stacked=mount_info.is_autofs_stacked,
        is_read_only_mount=mount_info.is_read_only,
        requires_local_dir_ack=mount_info.mount_kind == "local",
        can_submit=overall != "fail",
    )


@dataclass(frozen=True)
class _ResolvedMountIdentity:
    """探针解析出的最深祖先挂载身份。"""

    mount_kind: Literal["ext4", "nfs", "local"]
    mount_point: Path | None
    uuid: str | None
    nfs_export: str | None
    is_subdirectory: bool
    is_autofs_stacked: bool
    is_read_only: bool


@dataclass(frozen=True)
class _FsProbeOutcome:
    """在超时保护线程内收集的只读目录元数据探测结果。"""

    timed_out: bool
    exists: bool
    is_dir: bool
    stat_error: str | None
    can_write: bool | None


def _resolve_target_mount_identity(
    target: Path,
    all_entries: Sequence[MountInfoEntry],
    adapter: ProbeSystemAdapter,
) -> _ResolvedMountIdentity:
    """查找覆盖 target 的最深祖先挂载点，并识别 ext4/NFS/本地系统盘及 autofs 叠层。"""
    effective_by_mp: dict[Path, MountInfoEntry] = {}
    for entry in all_entries:
        effective_by_mp.pop(entry.mount_point, None)
        effective_by_mp[entry.mount_point] = entry

    deepest: MountInfoEntry | None = None
    for mp, entry in effective_by_mp.items():
        if target.is_relative_to(mp) and (
            deepest is None or len(mp.parts) > len(deepest.mount_point.parts)
        ):
            deepest = entry

    if deepest is None:
        return _ResolvedMountIdentity("local", None, None, None, False, False, False)

    autofs = detect_autofs_stacked(all_entries, deepest.mount_point)
    if deepest.mount_point != Path("/") and deepest.filesystem == "ext4":
        uuid_map = (
            adapter.device_uuid_map()
            if adapter.device_uuid_map is not None
            else resolve_device_uuid_map(adapter.uuid_directory)
        )
        return _ResolvedMountIdentity(
            mount_kind="ext4",
            mount_point=deepest.mount_point,
            uuid=uuid_map.get(deepest.device),
            nfs_export=None,
            is_subdirectory=target != deepest.mount_point,
            is_autofs_stacked=autofs,
            is_read_only=deepest.is_read_only,
        )
    if deepest.mount_point != Path("/") and deepest.filesystem in {"nfs", "nfs4"}:
        return _ResolvedMountIdentity(
            mount_kind="nfs",
            mount_point=deepest.mount_point,
            uuid=None,
            nfs_export=deepest.source,
            is_subdirectory=target != deepest.mount_point,
            is_autofs_stacked=autofs,
            is_read_only=deepest.is_read_only,
        )
    return _ResolvedMountIdentity(
        mount_kind="local",
        mount_point=None,
        uuid=None,
        nfs_export=None,
        is_subdirectory=False,
        is_autofs_stacked=autofs,
        is_read_only=deepest.is_read_only,
    )


def _default_access_writable(candidate: Path) -> bool:
    """只读检查进程对目录是否具备写入权限，绝不创建临时文件。"""
    return os.access(candidate, os.W_OK)


@dataclass
class _InFlightFsProbe:
    """单个挂载探测路径的在途探针状态，确保同一路径阻塞期间不重复派生线程。"""

    completed: Event


# 按目标路径去重挂载探针线程，防止 NFS 挂死时重复点击探测累积阻塞线程。
_IN_FLIGHT_FS_PROBES_LOCK = Lock()
_IN_FLIGHT_FS_PROBES: dict[str, _InFlightFsProbe] = {}


def _run_bounded_fs_probe(
    target: Path,
    *,
    check_writable: bool,
    adapter: ProbeSystemAdapter,
    timeout_s: float,
) -> _FsProbeOutcome:
    """在 daemon 线程中按单调超时执行只读 stat 与 os.access(W_OK)，绝不写入文件；同路径最多 1 个在途探针。"""
    stat_fn: Callable[[Path], os.stat_result] = adapter.stat_path or Path.stat
    access_fn: Callable[[Path], bool] = adapter.access_writable or _default_access_writable
    deadline = time.monotonic() + max(0.01, timeout_s)
    probe_key = os.fspath(target)

    while True:
        with _IN_FLIGHT_FS_PROBES_LOCK:
            existing = _IN_FLIGHT_FS_PROBES.get(probe_key)
            if existing is None:
                probe = _InFlightFsProbe(completed=Event())
                _IN_FLIGHT_FS_PROBES[probe_key] = probe
                is_owner = True
            else:
                probe = existing
                is_owner = False

        if not is_owner:
            # 同一路径已有未结束的探针线程时直接复用等待，直到原线程退出才允许发起下一次探测。
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not probe.completed.wait(remaining):
                return _FsProbeOutcome(True, False, False, None, None)
            continue

        result_slot: list[_FsProbeOutcome] = []

        def worker(
            _probe: _InFlightFsProbe = probe,
            _result_slot: list[_FsProbeOutcome] = result_slot,
        ) -> None:
            try:
                try:
                    info = stat_fn(target)
                except FileNotFoundError:
                    _result_slot.append(_FsProbeOutcome(False, False, False, None, None))
                    return
                except OSError as error:
                    detail = f"{type(error).__name__} errno={error.errno}"
                    _result_slot.append(_FsProbeOutcome(False, False, False, detail, None))
                    return
                is_dir = stat.S_ISDIR(info.st_mode)
                can_write: bool | None = None
                if is_dir and check_writable:
                    try:
                        can_write = bool(access_fn(target))
                    except OSError:
                        can_write = False
                _result_slot.append(_FsProbeOutcome(False, True, is_dir, None, can_write))
            finally:
                # 先释放路径槽位再唤醒等待方，保证后续探测能立即观察到槽位已清空。
                with _IN_FLIGHT_FS_PROBES_LOCK:
                    if _IN_FLIGHT_FS_PROBES.get(probe_key) is _probe:
                        del _IN_FLIGHT_FS_PROBES[probe_key]
                _probe.completed.set()

        try:
            Thread(target=worker, daemon=True, name="storage-probe").start()
        except BaseException:
            with _IN_FLIGHT_FS_PROBES_LOCK:
                if _IN_FLIGHT_FS_PROBES.get(probe_key) is probe:
                    del _IN_FLIGHT_FS_PROBES[probe_key]
            probe.completed.set()
            raise
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not probe.completed.wait(remaining) or not result_slot:
            return _FsProbeOutcome(True, False, False, None, None)
        return result_slot[0]


def _build_exists_check(fs_probe: _FsProbeOutcome, timeout_s: float) -> ProbeCheckItem:
    """构造第 1 项：目录是否存在。"""
    if fs_probe.timed_out:
        return ProbeCheckItem(
            key="exists",
            label="目录是否存在",
            status=ProbeItemStatus.FAIL,
            message=f"目录探测在 {timeout_s:g} 秒内无响应，无法确认路径是否存在",
            hint="请排查宿主机 NFS 网络或重新挂载后再检测",
        )
    if fs_probe.stat_error is not None:
        return ProbeCheckItem(
            key="exists",
            label="目录是否存在",
            status=ProbeItemStatus.FAIL,
            message=f"读取路径元数据失败（{fs_probe.stat_error}）",
            hint="请检查父目录权限或底层挂载状态",
        )
    if not fs_probe.exists:
        return ProbeCheckItem(
            key="exists",
            label="目录是否存在",
            status=ProbeItemStatus.FAIL,
            message="目录不存在",
            hint="请核对路径拼写，或先在宿主机终端使用 mkdir -p 创建目录",
        )
    if not fs_probe.is_dir:
        return ProbeCheckItem(
            key="exists",
            label="目录是否存在",
            status=ProbeItemStatus.FAIL,
            message="目标路径已存在但不是目录",
            hint="请填写有效的目录绝对路径",
        )
    return ProbeCheckItem(
        key="exists",
        label="目录是否存在",
        status=ProbeItemStatus.PASS,
        message="目录存在且可正常访问",
    )


def _build_mount_identity_check(mount_info: _ResolvedMountIdentity) -> ProbeCheckItem:
    """构造第 2 项：是否挂载成功（核心）。"""
    if mount_info.mount_kind == "ext4":
        sub_note = (
            f"（位于已挂载点 {mount_info.mount_point} 下的子目录）"
            if mount_info.is_subdirectory and mount_info.mount_point is not None
            else ""
        )
        if mount_info.uuid is not None:
            return ProbeCheckItem(
                key="mount_identity",
                label="是否挂载成功",
                status=ProbeItemStatus.PASS,
                message=f"已识别为外挂 ext4 磁盘{sub_note}，UUID：{mount_info.uuid}",
            )
        return ProbeCheckItem(
            key="mount_identity",
            label="是否挂载成功",
            status=ProbeItemStatus.WARN,
            message=f"已识别为外挂 ext4 挂载{sub_note}，但未从 /dev/disk/by-uuid 反查到 UUID",
            hint="请确认磁盘 UUID 符号链接可用，或核对宿主机挂载点",
        )
    if mount_info.mount_kind == "nfs":
        sub_note = (
            f"（位于已挂载点 {mount_info.mount_point} 下的子目录）"
            if mount_info.is_subdirectory and mount_info.mount_point is not None
            else ""
        )
        return ProbeCheckItem(
            key="mount_identity",
            label="是否挂载成功",
            status=ProbeItemStatus.PASS,
            message=f"已识别为 NFS 挂载{sub_note}，来源：{mount_info.nfs_export}",
        )
    return ProbeCheckItem(
        key="mount_identity",
        label="是否挂载成功",
        status=ProbeItemStatus.WARN,
        message="未检测到外挂盘或 NFS 挂载，当前落在系统盘或普通本地目录",
        hint="如刚执行手动 mount，说明挂载未生效；若确需登记系统盘本地目录，提交时须勾选风险知情确认",
    )


def _build_mount_health_check(
    mount_info: _ResolvedMountIdentity, fs_probe: _FsProbeOutcome, timeout_s: float
) -> ProbeCheckItem:
    """构造第 3 项：挂载方式与响应。"""
    if fs_probe.timed_out:
        return ProbeCheckItem(
            key="mount_health",
            label="挂载方式与响应",
            status=ProbeItemStatus.FAIL,
            message=f"路径探测超过 {timeout_s:g} 秒无响应，疑似 NFS 卡死或断联",
            hint="请检查 NAS 连通性及挂载选项，避免阻塞平台工作线程",
        )
    if mount_info.is_autofs_stacked:
        return ProbeCheckItem(
            key="mount_health",
            label="挂载方式与响应",
            status=ProbeItemStatus.WARN,
            message="检测到 autofs / x-systemd.automount 叠加挂载",
            hint="建议改用常规 /etc/fstab 静态挂载并移除 x-systemd.automount，避免断联卡死",
        )
    return ProbeCheckItem(
        key="mount_health",
        label="挂载方式与响应",
        status=ProbeItemStatus.PASS,
        message=f"未发现 autofs 叠加挂载，路径在 {timeout_s:g} 秒保护预算内响应正常",
    )


def _build_writable_check(
    writable: bool, mount_info: _ResolvedMountIdentity, fs_probe: _FsProbeOutcome
) -> ProbeCheckItem:
    """构造第 4 项：实际写入权限（仅只读核对挂载选项与 os.access，绝不写文件）。"""
    if not writable:
        return ProbeCheckItem(
            key="writable",
            label="实际写入权限",
            status=ProbeItemStatus.SKIP,
            message="当前配置为只读存储根，跳过写入权限检查",
        )
    if fs_probe.timed_out:
        return ProbeCheckItem(
            key="writable",
            label="实际写入权限",
            status=ProbeItemStatus.FAIL,
            message="路径响应超时，无法验证写入权限",
            hint="请先恢复存储连通性后重新检测",
        )
    if not fs_probe.exists or not fs_probe.is_dir:
        return ProbeCheckItem(
            key="writable",
            label="实际写入权限",
            status=ProbeItemStatus.FAIL,
            message="目录不存在或无效，无法验证写入权限",
            hint="请先创建有效目录后再检测",
        )
    if mount_info.is_read_only:
        return ProbeCheckItem(
            key="writable",
            label="实际写入权限",
            status=ProbeItemStatus.FAIL,
            message="内核挂载选项包含只读标志（ro），无法作为可写存储根使用",
            hint="请在宿主机以 rw 方式重新挂载，或将存储根设为只读",
        )
    if not fs_probe.can_write:
        return ProbeCheckItem(
            key="writable",
            label="实际写入权限",
            status=ProbeItemStatus.FAIL,
            message="平台服务进程账号对该目录缺少写权限（os.access W_OK 未通过）",
            hint="请检查目录属主/权限，或核对 NAS NFS 是否开启“映射所有用户为 admin”",
        )
    return ProbeCheckItem(
        key="writable",
        label="实际写入权限",
        status=ProbeItemStatus.PASS,
        message="挂载允许写入且平台进程具备目录写权限（只读检测未创建任何文件）",
    )


def _build_path_conflict_check(
    target: Path,
    mount_info: _ResolvedMountIdentity,
    *,
    existing_roots: Sequence[StorageRootConfig],
    nav_root: Path | None,
    exclude_root_name: str | None,
) -> ProbeCheckItem:
    """构造第 5 项：路径冲突预检（重复、父子嵌套、导航层重合与兄弟子目录身份一致）。"""
    if nav_root is not None:
        nav_norm = Path(posixpath.normpath(str(nav_root)))
        if target.is_relative_to(nav_norm) or nav_norm.is_relative_to(target):
            return ProbeCheckItem(
                key="path_conflict",
                label="路径冲突预检",
                status=ProbeItemStatus.FAIL,
                message=f"候选路径与导航层目录（{nav_norm}）重合或包含导航层",
                hint="导航层不得作为存储根登记，请改为真实数据盘或 NAS 路径",
            )
    for existing in existing_roots:
        if exclude_root_name is not None and existing.name == exclude_root_name:
            continue
        existing_norm = Path(posixpath.normpath(str(existing.path)))
        if target == existing_norm:
            return ProbeCheckItem(
                key="path_conflict",
                label="路径冲突预检",
                status=ProbeItemStatus.FAIL,
                message=f"路径与已有存储根「{existing.name}」完全重复",
                hint="请使用不同的独立目录，或直接编辑原存储根",
            )
        if target.is_relative_to(existing_norm) or existing_norm.is_relative_to(target):
            return ProbeCheckItem(
                key="path_conflict",
                label="路径冲突预检",
                status=ProbeItemStatus.FAIL,
                message=f"路径与已有存储根「{existing.name}」（{existing_norm}）存在父子嵌套",
                hint="同一挂载点下允许登记互不嵌套的兄弟子目录，禁止父子包含",
            )
        existing_mp = (
            Path(posixpath.normpath(str(existing.mount_point)))
            if existing.mount_point is not None
            else (
                existing_norm
                if (existing.uuid is not None or existing.nfs_export is not None)
                else None
            )
        )
        if (
            mount_info.mount_point is not None
            and existing_mp is not None
            and mount_info.mount_point == existing_mp
            and not _same_mount_identity(
                mount_info.uuid, mount_info.nfs_export, existing.uuid, existing.nfs_export
            )
        ):
            return ProbeCheckItem(
                key="path_conflict",
                label="路径冲突预检",
                status=ProbeItemStatus.FAIL,
                message=f"同挂载点（{mount_info.mount_point}）下兄弟存储根「{existing.name}」挂载身份不一致",
                hint="请核对同挂载点下各存储根的 UUID 或 NFS 导出地址是否一致",
            )
    return ProbeCheckItem(
        key="path_conflict",
        label="路径冲突预检",
        status=ProbeItemStatus.PASS,
        message="未与已有存储根重复或嵌套，也未落入导航层目录",
    )


def _same_mount_identity(
    left_uuid: str | None,
    left_nfs: str | None,
    right_uuid: str | None,
    right_nfs: str | None,
) -> bool:
    """比较同挂载点下两个兄弟目录的挂载身份是否一致。"""
    if left_uuid != right_uuid:
        return False
    left_norm = None if left_nfs is None else left_nfs.rstrip("/")
    right_norm = None if right_nfs is None else right_nfs.rstrip("/")
    return left_norm == right_norm


def parse_mountinfo(text: str) -> tuple[MountRecord, ...]:
    r"""把 Linux mountinfo 文本解析成每个挂载点最后一条有效记录。

    Args:
        text: 一次完整挂载表文本，空文本合法；记录仅以 LF 分隔，字段以空格分隔，
            可有可选字段和结尾换行；CR、换页符及 Unicode 行分隔字符都是字段内容。
            挂载根、挂载点和来源只单次解码内核的 \040、\011、\012、\134，禁止递归解码。

    Returns:
        按最后出现行的顺序排列的不可变元组；同挂载点叠层只留最后一条，空表为空。
        正确跳过分隔符前可选字段，不把来源中的转义空格当作列分隔。
        第4列保存原样文本而非Path；来源列即使为空也保留，不猜测或替换成none。

    Raises:
        ValueError: 非空行字段数或分隔符不合协议，第3列设备号格式不合法，
            第5列挂载点不是合法绝对路径，或待解码字段含非法转义；消息指出字段位置。
            不因挂载根是特殊标识或来源为空而拒绝，不跳过结构损坏的记录。

    Side Effects:
        无；纯解析，不读取文件系统，不记录挂载表原文。

    Time Semantics:
        不取时钟，无等待；输入由调用者在一次读取中提供。
    """
    records: dict[Path, MountRecord] = {}
    # 内核只用LF结束记录；splitlines还会切开合法文件名中的CR等字符。
    for line in text.split("\n"):
        if not line:
            continue
        fields, separator = _split_mount_fields(line)
        device = _parse_device_number(fields[2])
        point = _decode_mount_field(fields[4], "第5列（挂载点）")
        source = _decode_mount_field(fields[separator + 2], f"第{separator + 3}列（挂载来源）")
        filesystem_root = _decode_mount_field(fields[3], "第4列（挂载根）")
        mount_point = Path(point)
        if not mount_point.is_absolute() or "\x00" in point:
            raise ValueError("第5列（挂载点）须为不含NUL的绝对路径")
        # 删除再插入，使叠层后的枚举顺序也对应最后一条记录的位置。
        records.pop(mount_point, None)
        records[mount_point] = MountRecord(
            mount_point,
            device,
            fields[separator + 1],
            source,
            filesystem_root,
        )
    return tuple(records.values())


def _split_mount_fields(line: str) -> tuple[list[str], int]:
    """只按协议定位固定字段和尾部字段，不把第4列文本中的连字符当成分隔符。"""
    # 来源是文件系统专有文本，空串仍占一列；不能用split()或all(fields)消掉/拒绝它。
    fields = line.split(" ")
    if len(fields) < _MOUNT_FIXED_COLUMNS + 1 + _MOUNT_TAIL_COLUMNS:
        raise ValueError("字段数不足：需要前6列、分隔符及其后3列")
    try:
        separator = fields.index("-", _MOUNT_FIXED_COLUMNS)
    except ValueError as error:
        raise ValueError("第6列之后缺少独立的分隔符列") from error
    if len(fields) != separator + 1 + _MOUNT_TAIL_COLUMNS:
        raise ValueError(f"第{separator + 1}列分隔符之后须恰有3列，字段数不符")
    return fields, separator


def _parse_device_number(value: str) -> DeviceNumber:
    """设备号只接受内核十进制主次号格式，转换失败保留第3列身份。"""
    parts = value.split(":")
    if len(parts) != 2 or any(not part.isascii() or not part.isdecimal() for part in parts):
        raise ValueError("第3列（设备号）须为非负十进制major:minor")
    try:
        return DeviceNumber(int(parts[0]), int(parts[1]))
    except ValueError as error:
        raise ValueError("第3列（设备号）无法转换为整数") from error


def _decode_mount_field(value: str, column: str) -> str:
    """先验证原始转义再做单次替换，避免合法字面反斜杠被二次拒绝。"""
    if "\\" in _MOUNT_ESCAPE_PATTERN.sub("", value):
        raise ValueError(f"{column}含非法转义")
    return _MOUNT_ESCAPE_PATTERN.sub(lambda match: _MOUNT_ESCAPES[match[1]], value)


@dataclass(frozen=True)
class LinuxMountSource:
    """Linux 只读系统适配器，不在构造时探测系统状态。

    Attributes:
        mountinfo_path: 绝对系统表路径，默认 DEFAULT_MOUNTINFO_PATH；测试显式传临时文件。
        uuid_directory: 绝对 UUID 链接目录，默认 DEFAULT_UUID_DIRECTORY；不遍历该目录。
    """

    mountinfo_path: Path = DEFAULT_MOUNTINFO_PATH
    uuid_directory: Path = DEFAULT_UUID_DIRECTORY

    def read_mountinfo(self) -> str:
        """读取本进程挂载命名空间的完整挂载表。

        Args:
            无。

        Returns:
            文件原文；使用 UTF-8 与 surrogateescape 保留 Linux 路径原始字节，不转换CR或CRLF。

        Raises:
            OSError: 文件不存在、不可读或读取失败，保留原异常交检查层转换为 ExternalError。
            DefectError: 适配器路径不是无 NUL/.. 的绝对 Path。

        Side Effects:
            无（只读 mountinfo_path）；不 stat 挂载点或枚举目录。

        Time Semantics:
            单次本地系统表读取，不重试；worker 的外层预算覆盖此调用。
        """
        _absolute_path(self.mountinfo_path)
        return self.mountinfo_path.read_bytes().decode("utf-8", errors="surrogateescape")

    def resolve_uuid_device(self, uuid: str) -> DeviceNumber | None:
        """查询 UUID 对应块设备的主次设备号。

        Args:
            uuid: 已校验的小写标准连字符 UUID，只能形成一个文件名，不能含路径分隔符。

        Returns:
            对链接目标 stat 后由 st_rdev 得到的设备号；链接缺失、断链或目标不是块设备返回 None。
            不比较 /dev/sdX 与 /dev/mapper 的名字，不读取设备内容。

        Raises:
            OSError: 除缺失/断链外的权限或设备元数据读取失败；检查层转换为 ExternalError。
            DefectError: uuid 或 uuid_directory 违反调用契约。

        Side Effects:
            无（只读 uuid_directory 下该链接及设备节点元数据）；不访问存储根。

        Time Semantics:
            每次重新 stat，不缓存设备号；worker 的整个检查预算覆盖此调用。
        """
        _absolute_path(self.uuid_directory)
        try:
            StorageRootConfig(name="device", path=self.uuid_directory, uuid=uuid)
        except ValueError as error:
            raise DefectError() from error
        try:
            info = (self.uuid_directory / uuid).stat()
        except FileNotFoundError:
            return None
        if not stat.S_ISBLK(info.st_mode):
            return None
        return DeviceNumber(os.major(info.st_rdev), os.minor(info.st_rdev))


def _absolute_path(path: Path) -> None:
    """系统适配器不接受需要猜测或展开的目录位置。"""
    try:
        PlatformConfig.validate_state_dir(path)
    except ValueError as error:
        raise DefectError() from error


@dataclass(frozen=True)
class MountInspector:
    """可供 Web 使用的挂载检查依赖，不持有存储根文件访问能力。

    Attributes:
        roots: 按配置顺序的已校验根元组，允许空，无重复名字或嵌套路径。
        read_mountinfo: 无参数回调，每次返回完整挂载表；仅生产适配器读系统表。
        resolve_uuid_device: UUID 到设备号的回调，缺失返回 None；NFS 不调用。
        clock: 返回 aware datetime 的时钟，接受任何有效偏移并经 timeutil 转 UTC；非法值为缺陷。
        roots_provider: 可选动态存储根提供回调；非空时每次检查实时读取最新存储根配置。
    """

    roots: tuple[StorageRootConfig, ...]
    read_mountinfo: Callable[[], str]
    resolve_uuid_device: Callable[[str], DeviceNumber | None]
    clock: Callable[[], datetime]
    roots_provider: Callable[[], tuple[StorageRootConfig, ...]] | None = field(
        default=None, kw_only=True
    )

    def resolved_roots(self) -> tuple[StorageRootConfig, ...]:
        """解析当前生效的存储根元组；装配了动态提供器时实时读取，否则回退静态 roots。"""
        if self.roots_provider is None:
            return self.roots
        try:
            current = self.roots_provider()
        except ExternalError:
            raise
        except Exception as error:
            raise DefectError() from error
        try:
            result = tuple(current)
            for root in result:
                StorageRootConfig.model_validate(root.model_dump())
            PlatformConfig.validate_storage_roots(result)
        except Exception as error:
            raise DefectError() from error
        return result

    def inspect(self) -> tuple[StorageRootStatus, ...]:
        """现场核对全部登记根的挂载身份，不读取数据目录。"""
        validate_mount_inspector(self)
        current_roots = self.resolved_roots()
        if not current_roots:
            return ()
        needs_mountinfo = any(
            root.uuid is not None or root.nfs_export is not None for root in current_roots
        )
        records = (
            _mount_records(self, ",".join(root.name for root in current_roots))
            if needs_mountinfo
            else ()
        )
        return tuple(_check_mount(root, records, self) for root in current_roots)


def _check_mount(
    root: StorageRootConfig, records: tuple[MountRecord, ...], inspector: MountInspector
) -> StorageRootStatus:
    """未配置挂载指纹时仅核对目录存在；配置了 uuid/nfs_export 时核对独立或祖先挂载点身份。"""
    if root.uuid is None and root.nfs_export is None:
        reason = None if root.path.is_dir() else OfflineReason.NOT_MOUNTED
        return StorageRootStatus(
            root.name, root.path, root.writable, reason is None, reason, _now(inspector)
        )
    # 若显式登记了祖先挂载点 mount_point（如兄弟子目录），按该挂载点核验底层盘/NFS 身份；
    # 否则保持精确匹配 root.path，兼容既有独立挂载点契约。
    expected_mount = root.mount_point if root.mount_point is not None else root.path
    record = next((item for item in records if item.mount_point == expected_mount), None)
    reason = None
    if record is None:
        reason = OfflineReason.NOT_MOUNTED
    elif (
        root.uuid is not None
        and (record.filesystem != "ext4" or _uuid_device(root, inspector) != record.device)
        or root.nfs_export is not None
        and (
            record.filesystem not in {"nfs", "nfs4"}
            or record.source.rstrip("/") != root.nfs_export.rstrip("/")
        )
    ):
        reason = OfflineReason.SOURCE_MISMATCH
    return StorageRootStatus(
        root.name, root.path, root.writable, reason is None, reason, _now(inspector)
    )


def _now(inspector: MountInspector) -> datetime:
    """注入时钟错误只归平台缺陷，不污染在线状态。"""
    try:
        return ensure_utc(inspector.clock())
    except Exception as error:
        raise DefectError() from error


def _uuid_device(root: StorageRootConfig, inspector: MountInspector) -> DeviceNumber | None:
    """设备元数据的I/O失败保留身份与原始异常链。"""
    if root.uuid is None:
        raise DefectError()
    try:
        device = inspector.resolve_uuid_device(root.uuid)
    except OSError as error:
        raise _external_failure(root.name, "storage.uuid_device", error) from error
    except Exception as error:
        raise DefectError() from error
    if device is not None and (
        type(device.major) is not int
        or type(device.minor) is not int
        or device.major < 0
        or device.minor < 0
    ):
        raise DefectError()
    return device


def validate_mount_inspector(inspector: MountInspector) -> None:
    """校验挂载检查器依赖，不执行任何检查回调。

    Args:
        inspector: Web或worker显式装配的MountInspector；根元组已按配置契约登记，回调均可调用。

    Returns:
        无；根登记与回调形状合法，可交给挂载检查或绑定应用。

    Raises:
        DefectError: 检查器类型、根集合、单根配置或任一回调形状非法。

    Side Effects:
        无；仅核对内存配置，不读系统表、设备节点或数据目录，不调用时钟。

    Time Semantics:
        启动装配或每次检查之前同步执行，无等待与重试。
    """
    try:
        for root in inspector.roots:
            StorageRootConfig.model_validate(root.model_dump())
        PlatformConfig.validate_storage_roots(inspector.roots)
    except ValueError as error:
        raise DefectError() from error


def _mount_records(inspector: MountInspector, names: str) -> tuple[MountRecord, ...]:
    """为读取失败补登记身份，不把挂载表原文带入对外诊断。"""
    try:
        text = inspector.read_mountinfo()
    except OSError as error:
        raise _external_failure(names, "storage.mount_table", error) from error
    except Exception as error:
        raise DefectError() from error
    try:
        return parse_mountinfo(text)
    except ValueError as error:
        raise _external_failure(names, "storage.mount_table", error) from error


def _external_failure(name: str, rule: str, error: Exception) -> ExternalError:
    """只公开异常类别与errno；完整异常链保留给最外层报告。"""
    actual = type(error).__name__
    if isinstance(error, OSError):
        actual += f" errno={error.errno}"
    return ExternalError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.EXTERNAL,
                stage="存储检查",
                source="平台",
                objects=(DiagnosticObject(key="storage_root", value=name),),
                rule=rule,
                actual=actual,
                expected="挂载身份可核对且存储可访问",
                consequence="检查失败，阻止本次存储访问",
                next_step="核对挂载配置与读取权限，恢复后重新检查",
            ),
        )
    )


def read_storage_root(path: Path) -> None:
    """对已核对挂载身份的存储根做一次只读目录访问。

    Args:
        path: 已登记且挂载身份核对通过的绝对 Path，只访问根本身，不枚举其子项。

    Returns:
        无；stat 成功且为目录才视为访问成功。

    Raises:
        OSError: stat 失败，包括检查后被卸载、权限不足和其他 I/O 故障。
        NotADirectoryError: stat 成功但对象不再是目录。
        DefectError: 传入相对路径、NUL 或 ..，禁止猜测工作目录。

    Side Effects:
        无（仅 stat 存储根）；禁止创建标记文件或读取数据内容。

    Time Semantics:
        只能由 StorageAccessChecker 的 daemon 线程调用，预算由外层管理；本函数不能中止内核 I/O。
    """
    _absolute_path(path)
    if not stat.S_ISDIR(path.stat().st_mode):
        raise NotADirectoryError(str(path))


@dataclass
class _InFlightRootProbe:
    """单个存储根路径当前在途的只读探针状态，确保同一路径同时最多 1 个后台探针线程。"""

    owner: object
    completed: Event
    expired: Event
    outcome: list[StorageRootStatus | Exception]


# 按存储根路径键维护在途探针；即便是不同调用方新建的 StorageAccessChecker 实例，也不会对同一挂死 NFS 根累积线程。
_IN_FLIGHT_ROOT_PROBES_LOCK = Lock()
_IN_FLIGHT_ROOT_PROBES: dict[str, _InFlightRootProbe] = {}


@dataclass(frozen=True)
class StorageAccessChecker:
    """worker与原文件查看器的有界访问依赖，与普通Web挂载表查询隔开。

    Attributes:
        mounts: 已冻结根列表和系统读取回调；作业只检查声明的根。
        options: 已校验访问超时，单位秒。
        access: 对根本身只读访问的回调，生产为 read_storage_root；测试注入可释放的阻塞函数。
        roots_provider: 可选动态存储根提供回调；省略时委托给 mounts.resolved_roots()。
    """

    mounts: MountInspector
    options: StorageConfig
    access: Callable[[Path], None]
    roots_provider: Callable[[], tuple[StorageRootConfig, ...]] | None = field(
        default=None, kw_only=True
    )

    def resolved_roots(self) -> tuple[StorageRootConfig, ...]:
        """解析当前生效存储根；显式配置 roots_provider 时优先调用，否则委托 mounts.resolved_roots()。"""
        if self.roots_provider is None:
            return self.mounts.resolved_roots()
        try:
            current = self.roots_provider()
        except ExternalError:
            raise
        except Exception as error:
            raise DefectError() from error
        try:
            result = tuple(current)
            for root in result:
                StorageRootConfig.model_validate(root.model_dump())
            PlatformConfig.validate_storage_roots(result)
        except Exception as error:
            raise DefectError() from error
        return result

    def check(self, name: str, *, checkpoint: Callable[[], None]) -> StorageRootStatus:
        """在一个总预算内核对指定根的挂载身份并尝试只读访问；同路径最多 1 个在途探针线程。"""
        validate_mount_inspector(self.mounts)
        root = next((item for item in self.resolved_roots() if item.name == name), None)
        if root is None:
            raise DefectError()
        checkpoint()
        deadline = time.monotonic() + self.options.access_timeout_s
        probe_key = os.fspath(root.path)

        while True:
            with _IN_FLIGHT_ROOT_PROBES_LOCK:
                existing = _IN_FLIGHT_ROOT_PROBES.get(probe_key)
                if existing is None:
                    probe = _InFlightRootProbe(
                        owner=self,
                        completed=Event(),
                        expired=Event(),
                        outcome=[],
                    )
                    _IN_FLIGHT_ROOT_PROBES[probe_key] = probe
                    is_owner = True
                else:
                    probe = existing
                    is_owner = False

            if is_owner:

                def run(
                    _probe: _InFlightRootProbe = probe,
                    _deadline: float = deadline,
                ) -> None:
                    try:
                        result = _probe_storage(self, root, _deadline, _probe.expired)
                        if result is not None and not _probe.expired.is_set():
                            _probe.outcome.append(result)
                    except Exception as error:
                        if not _probe.expired.is_set():
                            _probe.outcome.append(error)
                    finally:
                        # 先清空在途槽位再触发 completed，保证被唤醒的后续调用可直接发起新一轮探测。
                        with _IN_FLIGHT_ROOT_PROBES_LOCK:
                            if _IN_FLIGHT_ROOT_PROBES.get(probe_key) is _probe:
                                del _IN_FLIGHT_ROOT_PROBES[probe_key]
                        _probe.completed.set()

                try:
                    Thread(target=run, daemon=True, name=f"storage-{name}").start()
                except BaseException:
                    with _IN_FLIGHT_ROOT_PROBES_LOCK:
                        if _IN_FLIGHT_ROOT_PROBES.get(probe_key) is probe:
                            del _IN_FLIGHT_ROOT_PROBES[probe_key]
                    probe.completed.set()
                    raise
                try:
                    finished = _wait_for_probe(probe.completed, deadline, checkpoint)
                finally:
                    # 成功、超时、控制异常都关闭后续步骤，迟到结果只留在线程私有结果槽。
                    probe.expired.set()
            else:
                # 复用在途探针的完成事件等待，不重复派生线程；等待方不得替原探针置位 expired。
                finished = _wait_for_probe(probe.completed, deadline, checkpoint)
                if finished and (probe.owner is not self or not probe.outcome):
                    # 原探针已退出但归属其他检查器实例或已被原调用方放弃，在剩余预算内重新尝试本次探测。
                    continue

            if not finished:
                logger.warning(
                    "存储访问超时，按离线处理 storage_root=%s timeout_s=%s",
                    name,
                    self.options.access_timeout_s,
                )
                return StorageRootStatus(
                    name, root.path, root.writable, False, OfflineReason.TIMEOUT, _now(self.mounts)
                )
            if not probe.outcome:
                raise DefectError()
            result = probe.outcome[0]
            if isinstance(result, Exception):
                raise result
            return StorageRootStatus(
                name, root.path, root.writable, result.online, result.reason, _now(self.mounts)
            )


def _wait_for_probe(completed: Event, deadline: float, checkpoint: Callable[[], None]) -> bool:
    """等待和控制检查共享单调截止，控制信号优先于刚到达的结果或超时。"""
    while True:
        checkpoint()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if completed.wait(min(remaining, STORAGE_CHECKPOINT_INTERVAL_S)):
            checkpoint()
            return time.monotonic() < deadline


def _probe_storage(
    checker: StorageAccessChecker, root: StorageRootConfig, deadline: float, expired: Event
) -> StorageRootStatus | None:
    """在线程内执行有共同截止的只读步骤，迟到后不继续访问下一层。"""
    records = (
        _mount_records(checker.mounts, root.name)
        if root.uuid is not None or root.nfs_export is not None
        else ()
    )
    if expired.is_set() or time.monotonic() >= deadline:
        return None
    result = _check_mount(root, records, checker.mounts)
    # 身份检查迟到时禁止继续触碰数据盘；已经开始的内核调用无法强行中止。
    if expired.is_set() or time.monotonic() >= deadline:
        return None
    if result.online:
        try:
            value = checker.access(root.path)
        except OSError as error:
            raise _external_failure(root.name, "storage.access", error) from error
        except Exception as error:
            raise DefectError() from error
        if value is not None:
            raise DefectError()
    return result

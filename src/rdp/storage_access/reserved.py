"""存储根保留目录、进行中标记与忽略相对路径规范化规则（纯值函数，无 I/O）。

供 F1 存储同步扫描、F2 模型目录规划与 F3 动态排除规则共用，保证目录保留边界只有一处实现。
"""

import unicodedata
from pathlib import PurePosixPath

from rdp.infra.db.validation import invalid_field

# 平台在存储根顶层保留的系统目录，发现扫描与数据集自动同步不得将其视为普通数据集目录。
PLATFORM_RESERVED_TOP_DIRS: frozenset[str] = frozenset({"暂存", "备份", "_models", "模型权重"})

# 隐藏目录及常见文件系统回收站/元数据前缀（如 .Trash-1000、#recycle）。
HIDDEN_OR_TRASH_PREFIXES: tuple[str, ...] = (".", "#")

# 归档、下载或工具原子切换前的隐藏暂存目录名与前缀（Contract C2）：
# 扫描发现与 LeRobot 探测一律跳过此类目录，仅认原子 mv 正名后的正式目录。
STAGING_DIR_NAMES: frozenset[str] = frozenset({".incoming", ".rdp-staging"})
STAGING_DIR_PREFIXES: tuple[str, ...] = (".incoming",)

# 下载、重打包、传输等进行中标记文件名或后缀；命中时视为写入未完成，禁止纳入稳定同步。
IN_PROGRESS_MARKERS: frozenset[str] = frozenset(
    {
        ".download_control",
        ".rdp-dl-verified.json",
        ".repack_state",
        ".v30_stage",
        ".aria2",
        ".incomplete",
        ".partial",
        ".rsync-tmp",
        ".part",
    }
)

# 导航层逻辑移除目录名，配合 removed_entry_dir_name 生成隔离目录名。
REMOVED_DIR_NAME = "已移除"

# 忽略相对路径字符上界，避免超长路径进入索引与审计摘要。
_MAX_IGNORE_REL_PATH_CHARS = 1024
# Linux 常见 ext4/NFS 文件名上限 255 字节，预留余量确保生成目录名在所有文件系统上有效。
_MAX_DIR_NAME_BYTES = 240
# 忽略路径与目录名均拒绝控制字符与代理项，防止终端或日志注入。
_FORBIDDEN_UNICODE_CATEGORIES = frozenset({"Cc", "Cf", "Cs"})


def is_staging_dir(name: str) -> bool:
    """判断目录名是否属于归档/落盘隐藏暂存目录（.incoming / .incoming* / .rdp-staging）。"""
    return name in STAGING_DIR_NAMES or name.startswith(STAGING_DIR_PREFIXES)


def is_reserved_top_dir(name: str) -> bool:
    """判断存储根顶层目录名是否属于平台保留目录、隐藏暂存目录、隐藏目录或回收站目录。"""
    return (
        is_staging_dir(name)
        or name in PLATFORM_RESERVED_TOP_DIRS
        or name.startswith(HIDDEN_OR_TRASH_PREFIXES)
    )


def is_in_progress_marker(name: str) -> bool:
    """判断目录项名是否命中进行中标记文件或临时未完成后缀。"""
    return name in IN_PROGRESS_MARKERS or any(
        name.endswith(suffix) for suffix in (".aria2", ".incomplete", ".partial", ".part")
    )


def removed_entry_dir_name(dataset_id: str, dataset_name: str) -> str:
    """为移入「已移除」目录的数据集生成稳定、单层且不越界的隔离目录名。

    Args:
        dataset_id: 非空数据集永久编号，不能含路径分隔符、NUL 或 ..。
        dataset_name: 数据集展示名称，用于保留可读性；分隔符会替换为下划线。

    Returns:
        形如 `<安全名称>__<dataset_id>` 的单层目录名，UTF-8 长度不超过 240 字节。

    Raises:
        InputError: dataset_id 非法或 dataset_name 含控制字符/为空。
    """
    clean_id = dataset_id.strip()
    if (
        not clean_id
        or "/" in clean_id
        or "\\" in clean_id
        or "\x00" in clean_id
        or clean_id in {".", ".."}
        or ".." in clean_id
        or _has_control_chars(clean_id)
    ):
        raise invalid_field("dataset_id", "非空且不含路径分隔符、控制字符或 .. 的数据集编号")

    raw_name = dataset_name.strip()
    if not raw_name or "\x00" in raw_name or _has_control_chars(raw_name):
        raise invalid_field("dataset_name", "非空且不含控制字符的数据集名称")

    safe_name = raw_name.replace("/", "_").replace("\\", "_").strip()
    if safe_name in {"", ".", ".."}:
        safe_name = "dataset"

    suffix = f"__{clean_id}"
    suffix_bytes = len(suffix.encode("utf-8"))
    if suffix_bytes >= _MAX_DIR_NAME_BYTES:
        raise invalid_field("dataset_id", "数据集编号 UTF-8 长度过长，无法构造安全目录名")

    budget = _MAX_DIR_NAME_BYTES - suffix_bytes
    prefix = _truncate_utf8(safe_name, budget)
    if not prefix or prefix in {".", ".."}:
        prefix = "dataset"
    return f"{prefix}{suffix}"


def normalize_ignore_rel_path(value: str) -> str:
    """校验并规范化存储根下的扫描忽略相对路径（POSIX 风格，无首尾斜杠）。

    拒绝绝对路径、空路径、纯 `.`、任何 `..` 分量、反斜杠、NUL 及控制字符；
    自动折叠重复 `/`、去掉末尾 `/` 与前导 `./`。

    Raises:
        InputError: 路径为空、绝对路径、含路径穿越或非法字符。
    """
    stripped = value.strip()
    if (
        not stripped
        or len(stripped) > _MAX_IGNORE_REL_PATH_CHARS
        or stripped.startswith("/")
        or "\\" in stripped
        or "\x00" in stripped
        or _has_control_chars(stripped)
    ):
        raise invalid_field("rel_path", "不含前导 /、反斜杠、NUL 或控制字符的相对路径")

    raw_segments = stripped.split("/")
    if any(segment == ".." for segment in raw_segments):
        raise invalid_field("rel_path", "相对路径不允许包含 .. 穿越分量")

    normalized = PurePosixPath(stripped).as_posix()
    if normalized in {"", ".", ".."} or normalized.startswith("/"):
        raise invalid_field("rel_path", "指向存储根内具体子目录或文件的非空相对路径")

    parts = PurePosixPath(normalized).parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise invalid_field("rel_path", "合法的规范相对路径")
    return normalized


def _has_control_chars(value: str) -> bool:
    """检查字符串中是否存在 Cc/Cf/Cs 控制或代理字符。"""
    return any(unicodedata.category(ch) in _FORBIDDEN_UNICODE_CATEGORIES for ch in value)


def _truncate_utf8(value: str, max_bytes: int) -> str:
    """按字符边界截断字符串，保证 UTF-8 编码字节数不超过 max_bytes。"""
    encoded = value.encode("utf-8")
    if len(encoded) <= max_bytes:
        return value
    chars: list[str] = []
    used = 0
    for ch in value:
        size = len(ch.encode("utf-8"))
        if used + size > max_bytes:
            break
        chars.append(ch)
        used += size
    return "".join(chars).rstrip()

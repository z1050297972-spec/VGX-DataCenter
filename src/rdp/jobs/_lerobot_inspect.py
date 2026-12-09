"""分支中性多版本 LeRobot 只读检查内核（领域层，M0-B）。

提供两层只读检测能力：
1. inspect_lerobot_shallow：供 F1 一键扫描提取元信息与完整性判定，容忍权限错误。
2. inspect_lerobot_subset：供 F2 架构准入检测输出 L1 硬门槛、L2 软探测与 L3 证据摘要包。

边界约束：
- 严禁导入 rdp.jobs.conversion、pillow、mcap；仅依赖标准库、pyarrow、pydantic、
  subprocess(ffprobe) 与基础层 rdp.infra.fs_readonly，确保跨分支零冲突。
- 全部文件与目录访问均走只读不跟链接口，绝不修改待检数据集内容。
"""

import errno
import json
import math
import shutil
import statistics
import subprocess
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from importlib import import_module
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast

from pydantic import BaseModel, ConfigDict, Field, JsonValue

from rdp.infra.fs_readonly import (
    is_nfs_transient_stderr,
    open_file,
    read_bytes_limited,
    refresh_directory_cache,
    scan_directory,
)
from rdp.jobs._process_io import run_bounded_command
from rdp.storage_access.reserved import is_staging_dir

# 逐批读取 Arrow 行数上限，避免百万帧高维向量整表物化撑爆内存（规范 2.7）。
_PARQUET_BATCH_ROWS = 2048
# 统计文件读取硬上限基线（32 MiB），兼容多相机图像统计同时防止异常大文件耗尽内存。
_MIN_STATS_BUDGET_BYTES = 32 * 1024 * 1024
# SQLite INTEGER 与常规索引安全边界，拒绝超大整数防溢出。
_MAX_SAFE_INT = 2**63 - 1
# L3 每维用于估算中位数 p50 的确定性蓄水池采样上限；快速模式 3 集通常全量落入其中。
_P50_SAMPLE_CAP = 2048
# 扫描残留文件与目录探测的条目硬上限，防止海量小文件目录拖垮扫描。
_MAX_SCAN_ENTRIES = 50_000
# 视频文件对称性扫描条目上限：支持 10k+ episode * 多相机（如 10,040 * 4 = 40k+）目录完整核验。
_MAX_VIDEO_SYMMETRY_SCAN_ENTRIES = 250_000
_MAX_SCAN_DEPTH = 6
_VIDEO_FILE_SUFFIXES: tuple[str, ...] = (".mp4", ".mkv", ".avi", ".webm", ".mov")
# 明显非任务指令的占位词集合（大小写不敏感，整条文本精确匹配，避免误杀合法英文/中文长指令）。
_PLACEHOLDER_TASK_TEXTS: frozenset[str] = frozenset(
    {
        "valid",
        "none",
        "null",
        "n/a",
        "na",
        "nan",
        "nil",
        "undefined",
        "unknown",
        "placeholder",
        "todo",
        "tbd",
        "empty",
        "dummy",
        "test",
        "default",
        "-",
        "--",
        "...",
    }
)
# 每 16 项触发检查点，保证慢速 NFS 单目录缺少 READDIRPLUS 时脉冲间隔严格低于 JOB_CHECKPOINT_MAX_S(1s)。
_CHECKPOINT_STRIDE = 16
# 快速模式残留扫描单目录条目上限，防止相机 PNG 目录消耗数万次 NFS 调用。
_MAX_INCOMPLETE_PER_DIR_FAST = 256
# 快速模式超过 64 个 data parquet 分片时，均匀抽检 32 个分片 footer 并核对元数据一致性。
_FAST_PARQUET_SAMPLE_THRESHOLD = 64
_FAST_PARQUET_SAMPLE_COUNT = 32
# L1 标量列列表类型违规样例上限，避免深度模式跨数千分片漂移时报告 JSON 失控膨胀（规范 2.7）。
_MAX_SCALAR_VIOLATION_SAMPLES = 50
# 标量列检查严格排除连续向量特征与多媒体/语言列：
# 1-DOF 机械臂/夹爪的 observation.state / action 合法声明 shape=[1] 并存为 fixed_size_list<float>[1]，绝不误杀。
_SCALAR_CHECK_EXCLUDED_COLUMNS = frozenset({"observation.state", "action"})
_SCALAR_CHECK_EXCLUDED_DTYPES = frozenset({"image", "video", "language"})
# L3 代表性任务指令最多保留条数。
_MAX_SAMPLE_TASKS = 10
# L2 浮点同帧相等判定容差，覆盖 float32/float64 往返舍入且避免慢速关节误报。
_SAME_FRAME_EPS = 1e-7
# L2 量程跳变比较时过滤近零跨度维，防止静止噪声触发除零或虚高倍率。
_ACTIVE_SPAN_EPS = 1e-6
# ffprobe 遇绿联 NAS NFSv3 冷 LOOKUP 瞬时权限/句柄错误时的退避序列（秒）。
_FFPROBE_NFS_RETRY_DELAYS = (0.05, 0.2, 0.5)
# 默认数据与视频路径模板（当 meta/info.json 省略模板字段时按版本回退）。
_V2_DATA_PATH = "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet"
_V3_DATA_PATH = "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet"
_V2_VIDEO_PATH = "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4"
_V3_VIDEO_PATH = "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4"

_FROZEN = ConfigDict(frozen=True, extra="forbid")


class CameraInfo(BaseModel):
    """单个相机/图像特征的结构化声明。"""

    model_config = _FROZEN
    key: str
    dtype: str
    shape: tuple[int, ...]
    height: int | None = None
    width: int | None = None
    channels: int | None = None
    is_depth_map: bool = False
    codec: str | None = None
    fps: float | None = None
    pix_fmt: str | None = None
    aspect_ratio: float | None = None


class LeRobotShallowInfo(BaseModel):
    """浅层元信息与结构完整性诊断（供 F1 扫描与 F2 前置复用）。"""

    model_config = _FROZEN
    directory: str
    codebase_version: str | None = None
    normalized_version: str | None = None
    robot_type: str | None = None
    fps: float | None = None
    total_episodes: int | None = None
    total_frames: int | None = None
    total_tasks: int | None = None
    cameras: tuple[CameraInfo, ...] = ()
    state_shape: tuple[int, ...] | None = None
    action_shape: tuple[int, ...] | None = None
    has_language_dtype: bool = False
    has_tools_field: bool = False
    has_lerobot_06_features: bool = False
    has_path_whitespace: bool = False
    is_complete: bool = False
    missing_items: tuple[str, ...] = ()
    permission_error: str | None = None
    parse_error: str | None = None


class SubsetInspectSpec(BaseModel):
    """架构准入检测的可配置规则阈值（供 F2 调用方传入）。"""

    model_config = _FROZEN
    allowed_versions: tuple[str, ...] = ("2.1", "3.0")
    forbid_path_whitespace: bool = True
    min_fps: float = Field(default=1.0, gt=0)
    max_fps_warn: float | None = Field(default=60.0, gt=0)
    max_state_dim_warn: int | None = Field(default=32, ge=1)
    require_zero_b_frames: bool = True
    require_scalar_columns_unwrapped: bool = False
    require_v3_tasks_string_index: bool = False
    sample_episodes: int = Field(default=3, ge=1)
    min_episode_frames_warn: int = Field(default=50, ge=1)
    min_cameras_warn: int = Field(default=3, ge=0)
    wide_aspect_ratio_warn: float = Field(default=2.4, gt=0)
    same_frame_overall_threshold: float = Field(default=0.95, ge=0.0, le=1.0)
    same_frame_dim_threshold: float = Field(default=0.70, ge=0.0, le=1.0)
    range_jump_ratio_warn: float = Field(default=10.0, gt=1.0)
    outlier_abs_warn: float = Field(default=1e4, gt=0)
    max_meta_bytes: int = Field(default=4 * 1024 * 1024, ge=1024)
    ffprobe_timeout_s: float = Field(default=15.0, gt=0)


class InspectCheckItem(BaseModel):
    """单条 L1 硬门槛或 L2 软探测结论。"""

    model_config = _FROZEN
    layer: Literal["L1", "L2"]
    code: str
    status: Literal["pass", "warn", "fail", "skipped"]
    title: str
    detail: str
    evidence: dict[str, JsonValue] = Field(default_factory=dict)


class DimRangeSummary(BaseModel):
    """单个维度的抽样分布摘要 [min, p50, max] 与标准差。"""

    model_config = _FROZEN
    index: int = Field(ge=0)
    name: str | None = None
    min_value: float
    p50_value: float
    max_value: float
    std_value: float


class VideoKeyEvidence(BaseModel):
    """单个视频/相机特征的声明与 ffprobe 实测摘要。"""

    model_config = _FROZEN
    key: str
    declared_shape: tuple[int, ...]
    declared_height: int | None = None
    declared_width: int | None = None
    declared_codec: str | None = None
    declared_fps: float | None = None
    is_depth_map: bool = False
    aspect_ratio: float | None = None
    probed_files: int = 0
    probed_codec: str | None = None
    probed_height: int | None = None
    probed_width: int | None = None
    has_b_frames: bool | None = None
    probe_errors: tuple[str, ...] = ()


class SubsetEvidencePackage(BaseModel):
    """L3 证据摘要包，直接提供给前端人工核对清单。"""

    model_config = _FROZEN
    state_names: tuple[str, ...] = ()
    action_names: tuple[str, ...] = ()
    state_dim_ranges: tuple[DimRangeSummary, ...] = ()
    action_dim_ranges: tuple[DimRangeSummary, ...] = ()
    video_keys: tuple[VideoKeyEvidence, ...] = ()
    sample_tasks: tuple[str, ...] = ()
    sampled_episode_indices: tuple[int, ...] = ()
    sampled_frame_count: int = 0


class SubsetInspectResult(BaseModel):
    """子集准入检测汇总结果（L1 + L2 + L3）。"""

    model_config = _FROZEN
    directory: str
    deep: bool
    verdict: Literal["pass", "warn", "fail"]
    shallow: LeRobotShallowInfo
    l1_checks: tuple[InspectCheckItem, ...]
    l2_checks: tuple[InspectCheckItem, ...]
    evidence: SubsetEvidencePackage
    l1_fail_count: int = Field(ge=0)
    l2_warn_count: int = Field(ge=0)


@dataclass
class _DimAccumulator:
    """单维在线统计累加器（Welford 方差 + 确定性有界蓄水池采样）。"""

    count: int = 0
    min_val: float = math.inf
    max_val: float = -math.inf
    mean: float = 0.0
    m2: float = 0.0
    samples: list[float] = field(default_factory=list)
    outlier_count: int = 0
    max_abs: float = 0.0

    def add(self, value: float, outlier_limit: float) -> None:
        """流式吸收一个有限浮点值。"""
        self.count += 1
        if value < self.min_val:
            self.min_val = value
        if value > self.max_val:
            self.max_val = value
        abs_val = abs(value)
        if abs_val > self.max_abs:
            self.max_abs = abs_val
        if abs_val > outlier_limit:
            self.outlier_count += 1
        delta = value - self.mean
        self.mean += delta / self.count
        delta2 = value - self.mean
        self.m2 += delta * delta2
        if len(self.samples) < _P50_SAMPLE_CAP:
            self.samples.append(value)
        else:
            # 确定性乘法散列近似蓄水池替换，避免依赖全局随机状态导致结论抖动。
            slot = ((self.count * 2654435761) & 0xFFFFFFFF) % self.count
            if slot < _P50_SAMPLE_CAP:
                self.samples[slot] = value

    def std(self) -> float:
        """返回总体标准差；样本数不足 2 或极值相等时严格返回 0.0。"""
        if self.count < 2 or self.min_val == self.max_val:
            return 0.0
        return math.sqrt(max(0.0, self.m2 / self.count))

    def span(self) -> float:
        """返回取值跨度 max - min；无样本时为 0.0。"""
        if self.count == 0:
            return 0.0
        return self.max_val - self.min_val

    def to_summary(self, index: int, name: str | None) -> DimRangeSummary:
        """转换为不可变 L3 维度摘要。"""
        p50 = float(statistics.median(self.samples)) if self.samples else 0.0
        return DimRangeSummary(
            index=index,
            name=name,
            min_value=self.min_val if self.count > 0 else 0.0,
            p50_value=p50,
            max_value=self.max_val if self.count > 0 else 0.0,
            std_value=self.std(),
        )


@dataclass(frozen=True)
class _V3TasksIndexInfo:
    """meta/tasks.parquet 的纯 pyarrow 索引布局诊断（零 pandas 依赖）。"""

    is_string_index: bool
    has_pandas_metadata: bool
    index_columns: list[JsonValue]
    column_names: list[str]
    detail_reason: str


@dataclass
class _DataScanStats:
    """流式扫描 parquet 期间累计的 L1/L2/L3 观测指标。"""

    sampled_frames: int = 0
    non_finite_count: int = 0
    first_non_finite: str | None = None
    shape_mismatch_count: int = 0
    first_shape_mismatch: str | None = None
    invalid_task_indices: set[int] = field(default_factory=set)
    observed_task_index_column: bool = False
    comparable_frames: int = 0
    same_overall_frames: int = 0
    same_dim_counts: list[int] = field(default_factory=list)
    state_dims: list[_DimAccumulator] = field(default_factory=list)
    action_dims: list[_DimAccumulator] = field(default_factory=list)
    scalar_files_checked: int = 0
    scalar_list_violations: list[tuple[Path, str, str]] = field(default_factory=list)
    scalar_list_violation_total: int = 0
    read_error: str | None = None


def _normalize_version(raw: str | None) -> str | None:
    """将 v2.1/v3.0/3.0 等版本字符串统一规范为无前导 v 的版本文本。"""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned[0] in ("v", "V") and len(cleaned) > 1:
        return cleaned[1:]
    return cleaned


def _has_whitespace(path: Path) -> bool:
    """判断路径文本是否包含任意空白字符。"""
    return any(char.isspace() for char in str(path))


def _safe_subpath(root: Path, relative: str) -> Path:
    """限制目标路径严格落在 root 内部且不穿越任何软链接。"""
    pure = PurePosixPath(relative)
    if (
        not relative
        or pure.is_absolute()
        or ".." in pure.parts
        or "\x00" in relative
        or "\\" in relative
    ):
        raise ValueError(f"非法相对路径：{relative}")
    current = root
    for part in pure.parts:
        if part == ".":
            continue
        current = current / part
        if current.is_symlink():
            raise ValueError(f"路径包含软链接：{relative}")
    return current


def _sanitize_utf8(value: str) -> str:
    """将含孤立代理码点的字符串转义为合法 UTF-8 文本，防止模型或数据库 JSON 序列化崩溃。"""
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return value.encode("utf-8", "backslashreplace").decode("utf-8")


def _sanitize_json_value(value: object) -> JsonValue:
    """递归清洗将写入 InspectCheckItem.evidence 的动态 JSON 值，转义孤立代理并兜底异常标量。"""
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value if abs(value) <= _MAX_SAFE_INT else str(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else str(value)
    if isinstance(value, str):
        return _sanitize_utf8(value)
    if isinstance(value, (list, tuple)):
        return [_sanitize_json_value(item) for item in cast(Sequence[object], value)]
    if isinstance(value, dict):
        return {
            _sanitize_utf8(str(k)): _sanitize_json_value(v)
            for k, v in cast(dict[object, object], value).items()
        }
    return _sanitize_utf8(str(value))


def _parse_finite_json_float(token: str) -> float:
    """解析 JSON 浮点字面量并拒绝溢出为 inf/nan 的数值（如 1e400）。"""
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"包含超界非有限浮点数 {token}")
    return value


def _coerce_strict_int(raw: object) -> int:
    """严格提取有界整数（拒绝 bool、NaN/Inf、小数、容器及超出 int64 范围的巨型整数）。"""
    if isinstance(raw, bool) or raw is None:
        raise TypeError("索引或长度字段不能为布尔值或空")
    if isinstance(raw, int):
        if abs(raw) > _MAX_SAFE_INT:
            raise OverflowError("整数超出 int64 安全范围")
        return raw
    if isinstance(raw, float):
        if not math.isfinite(raw) or not raw.is_integer() or abs(raw) > _MAX_SAFE_INT:
            raise ValueError("浮点索引或长度不是有限整数")
        return int(raw)
    if isinstance(raw, str):
        stripped = raw.strip()
        if stripped and (
            stripped.isdecimal() or (stripped.startswith("-") and stripped[1:].isdecimal())
        ):
            parsed = int(stripped)
            if abs(parsed) > _MAX_SAFE_INT:
                raise OverflowError("整数超出 int64 安全范围")
            return parsed
        raise ValueError(f"非法整数文本：{raw!r}")
    raise TypeError(f"期望整数，实际为 {type(raw).__name__}")


def _try_ep_index(episode: dict[str, Any]) -> int | None:
    """容错提取 episode_index，遇到缺失或脏数据时返回 None 而不抛未捕获异常。"""
    if "episode_index" not in episode:
        return None
    try:
        return _coerce_strict_int(episode["episode_index"])
    except (TypeError, ValueError, OverflowError):
        return None


def _parse_int_tuple(raw: object) -> tuple[int, ...] | None:
    """将 shape 列表解析为纯整数元组。"""
    if not isinstance(raw, list):
        return None
    values: list[int] = []
    for item in cast(list[object], raw):
        if type(item) is not int or item <= 0 or item > _MAX_SAFE_INT:
            return None
        values.append(item)
    return tuple(values) if values else None


def _parse_optional_int(raw: object) -> int | None:
    """安全提取有界严格整数，排除 bool 与超大溢出整数。"""
    return raw if type(raw) is int and abs(raw) <= _MAX_SAFE_INT else None


def _parse_optional_float(raw: object) -> float | None:
    """安全提取有限浮点/整数值，排除 bool 与超大整数转 float 溢出。"""
    if type(raw) in (int, float):
        try:
            value = float(cast(int | float, raw))
        except OverflowError:
            return None
        return value if math.isfinite(value) else None
    return None


def _extract_feature_names(raw_names: object) -> tuple[str, ...]:
    """兼容扁平 list、嵌套 list[list[str]] 与 dict[str, list[str]] 提取维度名称。"""
    if isinstance(raw_names, list):
        result: list[str] = []
        for item in cast(list[object], raw_names):
            if isinstance(item, str):
                result.append(_sanitize_utf8(item))
            elif isinstance(item, list):
                result.extend(
                    _sanitize_utf8(sub) for sub in cast(list[object], item) if isinstance(sub, str)
                )
        return tuple(result)
    if isinstance(raw_names, dict):
        result = []
        for value in cast(dict[str, object], raw_names).values():
            if isinstance(value, list):
                result.extend(
                    _sanitize_utf8(sub) for sub in cast(list[object], value) if isinstance(sub, str)
                )
        return tuple(result)
    return ()


def _merge_feature_info(feature_dict: dict[str, object]) -> dict[str, object]:
    """合并新旧版 info / video_info 字段供相机元数据读取。"""
    merged: dict[str, object] = {}
    for field_name in ("video_info", "info"):
        raw = feature_dict.get(field_name)
        if isinstance(raw, dict):
            merged.update(cast(dict[str, object], raw))
    return merged


def _infer_hwc(
    shape: tuple[int, ...],
    names: tuple[str, ...],
    info_dict: dict[str, object],
) -> tuple[int | None, int | None, int | None]:
    """按 names、info 字段和 shape 排布推断视频/图像的 (height, width, channels)。"""
    height: int | None = None
    width: int | None = None
    channels: int | None = None
    if len(names) == len(shape):
        lower_names = [name.lower() for name in names]
        if "height" in lower_names and "width" in lower_names:
            height = shape[lower_names.index("height")]
            width = shape[lower_names.index("width")]
            for cname in ("channels", "channel", "rgb"):
                if cname in lower_names:
                    channels = shape[lower_names.index(cname)]
                    break
    if height is None:
        height = _parse_optional_int(info_dict.get("video.height"))
    if width is None:
        width = _parse_optional_int(info_dict.get("video.width"))
    if channels is None:
        channels = _parse_optional_int(info_dict.get("video.channels"))
    if height is None or width is None:
        if len(shape) == 3:
            # 区分 CHW（首维为通道数 1/3/4 且后两维明显大于通道）与 HWC 排布。
            if shape[0] in (1, 3, 4) and shape[1] > 16 and shape[2] > 16:
                channels = channels or shape[0]
                height, width = shape[1], shape[2]
            else:
                height, width = shape[0], shape[1]
                channels = channels or shape[2]
        elif len(shape) == 2:
            height, width = shape[0], shape[1]
            channels = channels or 1
    return height, width, channels


def _parse_cameras(features: dict[str, object]) -> tuple[CameraInfo, ...]:
    """从 features 字典提取全部视频与图像相机特征。"""
    cameras: list[CameraInfo] = []
    for key, raw_feat in features.items():
        if not isinstance(raw_feat, dict):
            continue
        feat = cast(dict[str, object], raw_feat)
        dtype = feat.get("dtype")
        if dtype not in ("video", "image"):
            continue
        shape = _parse_int_tuple(feat.get("shape")) or ()
        names = _extract_feature_names(feat.get("names"))
        info_dict = _merge_feature_info(feat)
        height, width, channels = _infer_hwc(shape, names, info_dict)
        raw_depth = info_dict.get("video.is_depth_map")
        is_depth = raw_depth if isinstance(raw_depth, bool) else ("depth" in key.lower())
        codec_raw = info_dict.get("video.codec")
        pix_fmt_raw = info_dict.get("video.pix_fmt")
        aspect = (
            round(width / height, 4)
            if height is not None and width is not None and height > 0
            else None
        )
        cameras.append(
            CameraInfo(
                key=_sanitize_utf8(key),
                dtype=cast(str, dtype),
                shape=shape,
                height=height,
                width=width,
                channels=channels,
                is_depth_map=is_depth,
                codec=_sanitize_utf8(codec_raw) if isinstance(codec_raw, str) else None,
                fps=_parse_optional_float(info_dict.get("video.fps")),
                pix_fmt=_sanitize_utf8(pix_fmt_raw) if isinstance(pix_fmt_raw, str) else None,
                aspect_ratio=aspect,
            )
        )
    return tuple(cameras)


def _find_files_by_suffixes(
    root: Path,
    suffixes: tuple[str, ...],
    *,
    max_depth: int = _MAX_SCAN_DEPTH,
    max_entries: int = _MAX_SCAN_ENTRIES,
    stop_after: int | None = None,
    checkpoint: Callable[[], None] = lambda: None,
) -> tuple[list[Path], str | None, bool]:
    """使用只读 scandir 有界流式遍历目录查找指定后缀集合的普通文件，不跟随软链接；同时返回是否触发条目截断。"""
    found: list[Path] = []
    visited = 0
    perm_error: str | None = None
    truncated = False
    stack: list[tuple[Path, int]] = [(root, 0)]
    lower_suffixes = tuple(item.lower() for item in suffixes)
    while stack:
        current, depth = stack.pop()
        subdirs: list[Path] = []
        try:
            with scan_directory(current) as entries:
                for entry in entries:
                    visited += 1
                    if visited % _CHECKPOINT_STRIDE == 0:
                        checkpoint()
                    if visited > max_entries:
                        truncated = True
                        found.sort()
                        return found, perm_error, truncated
                    if entry.is_symlink() or is_staging_dir(entry.name):
                        continue
                    child = current / entry.name
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            if depth < max_depth:
                                subdirs.append(child)
                        elif entry.is_file(follow_symlinks=False) and entry.name.lower().endswith(
                            lower_suffixes
                        ):
                            found.append(child)
                            if stop_after is not None and len(found) >= stop_after:
                                found.sort()
                                return found, perm_error, truncated
                    except PermissionError as error:
                        perm_error = perm_error or _sanitize_utf8(f"遍历 {child} 权限不足：{error}")
                    except OSError:
                        continue
        except PermissionError as error:
            perm_error = perm_error or _sanitize_utf8(f"读取目录 {current} 权限不足：{error}")
        except FileNotFoundError:
            continue
        except OSError:
            continue
        for sub in sorted(subdirs, key=lambda item: item.name, reverse=True):
            stack.append((sub, depth + 1))
    found.sort()
    return found, perm_error, truncated


def _find_files_by_suffix(
    root: Path,
    suffix: str,
    *,
    max_depth: int = _MAX_SCAN_DEPTH,
    max_entries: int = _MAX_SCAN_ENTRIES,
    stop_after: int | None = None,
    checkpoint: Callable[[], None] = lambda: None,
) -> tuple[list[Path], str | None]:
    """使用只读 scandir 有界流式遍历目录查找指定后缀的普通文件，不跟随软链接。"""
    found, perm_error, _truncated = _find_files_by_suffixes(
        root,
        (suffix,),
        max_depth=max_depth,
        max_entries=max_entries,
        stop_after=stop_after,
        checkpoint=checkpoint,
    )
    return found, perm_error


def _load_info_payload(
    directory: Path, max_meta_bytes: int
) -> tuple[dict[str, object] | None, str | None, str | None, bool]:
    """读取并解析 meta/info.json（兼容 UTF-8 BOM 并拒绝 NaN/Inf）；返回 (payload, permission_error, parse_error, missing)。"""
    try:
        info_path = _safe_subpath(directory, "meta/info.json")
    except ValueError as error:
        return None, None, _sanitize_utf8(str(error)), True
    try:
        raw = read_bytes_limited(info_path, max_bytes=max_meta_bytes)
    except PermissionError as error:
        return None, _sanitize_utf8(f"读取 meta/info.json 权限不足：{error}"), None, True
    except FileNotFoundError:
        return None, None, None, True
    except (OSError, ValueError) as error:
        return None, None, _sanitize_utf8(f"读取 meta/info.json 失败：{error}"), False
    try:
        parsed = cast(
            object,
            json.loads(
                raw.decode("utf-8-sig"),
                parse_float=_parse_finite_json_float,
                parse_constant=_reject_json_constant,
            ),
        )
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as error:
        return None, None, _sanitize_utf8(f"meta/info.json 解析失败：{error}"), False
    if not isinstance(parsed, dict):
        return None, None, "meta/info.json 顶层必须为 JSON 对象", False
    return cast(dict[str, object], parsed), None, None, False


def _check_shallow_completeness(
    directory: Path,
    normalized_version: str | None,
    has_video_feature: bool,
    *,
    checkpoint: Callable[[], None] = lambda: None,
) -> tuple[tuple[str, ...], str | None]:
    """按 LeRobot 版本检查核心文件与目录完整性，捕获权限异常而非崩溃。"""
    missing: list[str] = []
    perm_error: str | None = None

    def _check_file(relative: str) -> None:
        nonlocal perm_error
        checkpoint()
        try:
            target = _safe_subpath(directory, relative)
            if not target.is_file():
                missing.append(relative)
        except PermissionError as error:
            perm_error = perm_error or _sanitize_utf8(f"访问 {relative} 权限不足：{error}")
            missing.append(relative)
        except (OSError, ValueError):
            missing.append(relative)

    def _check_dir_with_parquet(relative: str) -> None:
        nonlocal perm_error
        checkpoint()
        try:
            target = _safe_subpath(directory, relative)
            if not target.is_dir():
                missing.append(f"{relative}/")
                return
            files, dir_perm = _find_files_by_suffix(
                target, ".parquet", stop_after=1, checkpoint=checkpoint
            )
            if dir_perm is not None:
                perm_error = perm_error or dir_perm
            if not files:
                missing.append(f"{relative}/*.parquet")
        except PermissionError as error:
            perm_error = perm_error or _sanitize_utf8(f"访问 {relative}/ 权限不足：{error}")
            missing.append(f"{relative}/")
        except (OSError, ValueError):
            missing.append(f"{relative}/")

    if normalized_version is None:
        missing.append("meta/info.json:codebase_version")
    elif normalized_version.startswith("2."):
        _check_file("meta/episodes.jsonl")
        _check_file("meta/tasks.jsonl")
    elif normalized_version.startswith("3."):
        _check_file("meta/tasks.parquet")
        _check_dir_with_parquet("meta/episodes")
    else:
        missing.append(f"unsupported_version:{normalized_version}")

    _check_dir_with_parquet("data")

    if has_video_feature:
        try:
            videos_dir = _safe_subpath(directory, "videos")
            if not videos_dir.is_dir():
                missing.append("videos/")
        except PermissionError as error:
            perm_error = perm_error or _sanitize_utf8(f"访问 videos/ 权限不足：{error}")
            missing.append("videos/")
        except (OSError, ValueError):
            missing.append("videos/")

    return tuple(missing), perm_error


def _inspect_shallow_with_payload(
    directory: Path,
    *,
    max_meta_bytes: int,
    checkpoint: Callable[[], None] = lambda: None,
) -> tuple[LeRobotShallowInfo, dict[str, object] | None]:
    """内部共用：返回浅层结构化结果以及已解析的 info.json 字典。"""
    checkpoint()
    whitespace = _has_whitespace(directory)
    if is_staging_dir(directory.name):
        return (
            LeRobotShallowInfo(
                directory=_sanitize_utf8(str(directory)),
                has_path_whitespace=whitespace,
                is_complete=False,
                missing_items=(),
                permission_error=None,
                parse_error=(
                    f"目录 {directory.name} 为隐藏归档暂存目录，仅识别原子改名后的正式目录"
                ),
            ),
            None,
        )
    payload, perm_error, parse_error, info_missing = _load_info_payload(directory, max_meta_bytes)
    if payload is None:
        return (
            LeRobotShallowInfo(
                directory=_sanitize_utf8(str(directory)),
                has_path_whitespace=whitespace,
                is_complete=False,
                missing_items=("meta/info.json",) if info_missing else (),
                permission_error=perm_error,
                parse_error=parse_error,
            ),
            None,
        )

    raw_version = payload.get("codebase_version")
    codebase_version = _sanitize_utf8(raw_version) if isinstance(raw_version, str) else None
    normalized_version = _normalize_version(codebase_version)
    raw_robot = payload.get("robot_type")
    robot_type = _sanitize_utf8(raw_robot) if isinstance(raw_robot, str) else None
    fps = _parse_optional_float(payload.get("fps"))
    total_episodes = _parse_optional_int(payload.get("total_episodes"))
    total_frames = _parse_optional_int(payload.get("total_frames"))
    total_tasks = _parse_optional_int(payload.get("total_tasks"))

    raw_features = payload.get("features")
    features = cast(dict[str, object], raw_features) if isinstance(raw_features, dict) else {}
    cameras = _parse_cameras(features)

    state_feat = features.get("observation.state")
    action_feat = features.get("action")
    state_shape = (
        _parse_int_tuple(cast(dict[str, object], state_feat).get("shape"))
        if isinstance(state_feat, dict)
        else None
    )
    action_shape = (
        _parse_int_tuple(cast(dict[str, object], action_feat).get("shape"))
        if isinstance(action_feat, dict)
        else None
    )

    has_language_dtype = any(
        isinstance(feat, dict) and cast(dict[str, object], feat).get("dtype") == "language"
        for feat in features.values()
    )
    has_tools_field = "tools" in payload
    has_06 = has_language_dtype or has_tools_field
    has_video_feature = any(cam.dtype == "video" for cam in cameras)

    missing, comp_perm = _check_shallow_completeness(
        directory, normalized_version, has_video_feature, checkpoint=checkpoint
    )
    merged_perm = perm_error or comp_perm
    is_complete = not missing and merged_perm is None and parse_error is None

    return (
        LeRobotShallowInfo(
            directory=_sanitize_utf8(str(directory)),
            codebase_version=codebase_version,
            normalized_version=normalized_version,
            robot_type=robot_type,
            fps=fps,
            total_episodes=total_episodes,
            total_frames=total_frames,
            total_tasks=total_tasks,
            cameras=cameras,
            state_shape=state_shape,
            action_shape=action_shape,
            has_language_dtype=has_language_dtype,
            has_tools_field=has_tools_field,
            has_lerobot_06_features=has_06,
            has_path_whitespace=whitespace,
            is_complete=is_complete,
            missing_items=missing,
            permission_error=merged_perm,
            parse_error=parse_error,
        ),
        payload,
    )


def inspect_lerobot_shallow(
    directory: Path, *, max_meta_bytes: int = 1024 * 1024
) -> LeRobotShallowInfo:
    """浅层只读检测 LeRobot 数据集元信息与文件完整性（供 F1 扫描使用）。

    容错处理 PermissionError 与缺失文件而不抛异常；按 codebase_version 自适应检查
    v2.0/v2.1 与 v3.0 结构，并探测 0.6.x 特征（dtype == "language" 或 tools 字段）。
    """
    info, _ = _inspect_shallow_with_payload(directory, max_meta_bytes=max_meta_bytes)
    return info


def _iter_parquet_rows(
    path: Path,
    columns: list[str] | None = None,
    *,
    checkpoint: Callable[[], None] = lambda: None,
) -> Iterator[dict[str, Any]]:
    """使用 pyarrow 分批流式读取 parquet 行，底层走只读 NFS 容错打开。"""
    parquet = import_module("pyarrow.parquet")
    checkpoint()
    with open_file(path) as stream:
        pf = parquet.ParquetFile(stream)
        for batch in pf.iter_batches(batch_size=_PARQUET_BATCH_ROWS, columns=columns):
            checkpoint()
            yield from batch.to_pylist()


def _load_episodes_metadata(
    directory: Path,
    normalized_version: str | None,
    max_meta_bytes: int,
    *,
    checkpoint: Callable[[], None] = lambda: None,
) -> tuple[list[dict[str, Any]], str | None]:
    """按版本流式读取全部 episode 元数据记录；异常转成可读错误信息。"""
    episodes: list[dict[str, Any]] = []
    try:
        if normalized_version is not None and normalized_version.startswith("3."):
            ep_dir = _safe_subpath(directory, "meta/episodes")
            files, perm_err = _find_files_by_suffix(ep_dir, ".parquet", checkpoint=checkpoint)
            if perm_err is not None:
                return [], perm_err
            for path in files:
                for row in _iter_parquet_rows(path, checkpoint=checkpoint):
                    episodes.append(row)
        else:
            ep_file = _safe_subpath(directory, "meta/episodes.jsonl")
            line_idx = 0
            with open_file(ep_file) as stream:
                while raw_line := stream.readline(max_meta_bytes + 1):
                    line_idx += 1
                    if line_idx % _CHECKPOINT_STRIDE == 0:
                        checkpoint()
                    if len(raw_line) > max_meta_bytes:
                        return [], f"meta/episodes.jsonl 单行超过 {max_meta_bytes} 字节"
                    if line_idx == 1:
                        raw_line = raw_line.removeprefix(b"\xef\xbb\xbf")
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    record = json.loads(
                        stripped.decode("utf-8"),
                        parse_float=_parse_finite_json_float,
                        parse_constant=_reject_json_constant,
                    )
                    if not isinstance(record, dict):
                        return [], "meta/episodes.jsonl 存在非对象行"
                    episodes.append(cast(dict[str, Any], record))
    except (OSError, ValueError, TypeError, OverflowError, json.JSONDecodeError) as error:
        return [], _sanitize_utf8(f"读取 episode 元数据失败：{error}")
    return episodes, None


def _is_arrow_string_type(pa: Any, arrow_type: Any) -> bool:
    """判断 Arrow 类型是否为字符串类型（兼容 string / large_string / string_view）。"""
    is_view = getattr(pa.types, "is_string_view", None)
    return bool(
        pa.types.is_string(arrow_type)
        or pa.types.is_large_string(arrow_type)
        or (callable(is_view) and is_view(arrow_type))
    )


def _extract_scalar_feature_columns(features: dict[str, object]) -> tuple[str, ...]:
    """从已解析的 meta/info.json features 中筛选 shape=[1] 的标量列名。

    严格排除多媒体/语言列及连续向量特征 observation.state / action，避免 1-DOF 机械臂或夹爪被误杀。
    """
    columns: list[str] = []
    for col_name, raw_meta in features.items():
        if col_name in _SCALAR_CHECK_EXCLUDED_COLUMNS or not isinstance(raw_meta, dict):
            continue
        meta = cast(dict[str, object], raw_meta)
        raw_dtype = meta.get("dtype")
        dtype_str = raw_dtype.strip().lower() if isinstance(raw_dtype, str) else ""
        if dtype_str in _SCALAR_CHECK_EXCLUDED_DTYPES:
            continue
        raw_shape = meta.get("shape")
        if isinstance(raw_shape, tuple):
            shape_input: object = list(cast(tuple[object, ...], raw_shape))
        else:
            shape_input = raw_shape
        shape = _parse_int_tuple(shape_input)
        if shape == (1,):
            columns.append(col_name)
    return tuple(columns)


def _extract_pandas_column_types(pandas_meta: dict[str, object]) -> dict[str, str]:
    """从 b'pandas' 元数据的 columns 列表提取 field_name/name -> pandas_type 映射。"""
    col_pandas_types: dict[str, str] = {}
    raw_cols = pandas_meta.get("columns")
    if not isinstance(raw_cols, list):
        return col_pandas_types
    for col_entry in cast(list[object], raw_cols):
        if not isinstance(col_entry, dict):
            continue
        entry = cast(dict[str, object], col_entry)
        ptype = entry.get("pandas_type")
        if not isinstance(ptype, str):
            continue
        for key_name in ("field_name", "name"):
            col_key = entry.get(key_name)
            if isinstance(col_key, str) and col_key:
                col_pandas_types[col_key] = ptype
    return col_pandas_types


def _extract_pandas_index_column_name(idx_spec: object) -> str | None:
    """提取 pandas index_columns 中的非 RangeIndex 列名；RangeIndex 返回 None。"""
    if isinstance(idx_spec, dict):
        spec_dict = cast(dict[str, object], idx_spec)
        # pandas 默认 RangeIndex（kind == "range"）不包含任务文本索引。
        if spec_dict.get("kind") == "range":
            return None
        candidate = spec_dict.get("field_name") or spec_dict.get("name")
        return candidate if isinstance(candidate, str) and candidate else None
    if isinstance(idx_spec, str) and idx_spec:
        return idx_spec
    return None


def _inspect_v3_tasks_parquet_index(schema: Any) -> _V3TasksIndexInfo:
    """仅靠 pyarrow schema 与 b'pandas' JSON 元数据判定 v3.x tasks.parquet 是否具备字符串索引。"""
    pa = import_module("pyarrow")
    column_names = [_sanitize_utf8(str(name)) for name in schema.names]
    raw_metadata = cast(dict[bytes, bytes] | None, schema.metadata)
    raw_pandas: bytes | None = raw_metadata.get(b"pandas") if raw_metadata is not None else None

    if raw_pandas is not None:
        try:
            decoded: object = json.loads(
                raw_pandas.decode("utf-8-sig"),
                parse_float=_parse_finite_json_float,
                parse_constant=_reject_json_constant,
            )
        except (UnicodeDecodeError, ValueError, TypeError, OverflowError, json.JSONDecodeError):
            return _V3TasksIndexInfo(
                is_string_index=False,
                has_pandas_metadata=True,
                index_columns=[],
                column_names=column_names,
                detail_reason="meta/tasks.parquet 的 b'pandas' 元数据不是合法 UTF-8 JSON",
            )
        if not isinstance(decoded, dict):
            return _V3TasksIndexInfo(
                is_string_index=False,
                has_pandas_metadata=True,
                index_columns=[],
                column_names=column_names,
                detail_reason="meta/tasks.parquet 的 b'pandas' 元数据顶层不是 JSON 对象",
            )
        pandas_meta = cast(dict[str, object], decoded)
        raw_idx_cols = pandas_meta.get("index_columns")
        index_columns: list[JsonValue] = (
            [_sanitize_json_value(item) for item in cast(list[object], raw_idx_cols)]
            if isinstance(raw_idx_cols, list)
            else []
        )
        col_pandas_types = _extract_pandas_column_types(pandas_meta)
        string_index_cols: list[str] = []
        for idx_spec in index_columns:
            candidate = _extract_pandas_index_column_name(idx_spec)
            if candidate is None or candidate not in column_names:
                continue
            arrow_is_str = _is_arrow_string_type(pa, schema.field(candidate).type)
            pandas_is_str = col_pandas_types.get(candidate) in {"unicode", "string", "bytes"}
            if arrow_is_str or pandas_is_str:
                string_index_cols.append(candidate)

        if string_index_cols:
            return _V3TasksIndexInfo(
                is_string_index=True,
                has_pandas_metadata=True,
                index_columns=index_columns,
                column_names=column_names,
                detail_reason=f"meta/tasks.parquet 已包含字符串索引列：{', '.join(string_index_cols)}",
            )
        return _V3TasksIndexInfo(
            is_string_index=False,
            has_pandas_metadata=True,
            index_columns=index_columns,
            column_names=column_names,
            detail_reason=(
                f"meta/tasks.parquet 索引为 {index_columns}，缺少字符串任务索引列"
                f"（现有列：{', '.join(column_names)}）"
            ),
        )

    # 无 b"pandas" 元数据时，按 PyArrow 默认 pandas 索引列名回退校验 __index_level_0__。
    if "__index_level_0__" in column_names and _is_arrow_string_type(
        pa, schema.field("__index_level_0__").type
    ):
        return _V3TasksIndexInfo(
            is_string_index=True,
            has_pandas_metadata=False,
            index_columns=["__index_level_0__"],
            column_names=column_names,
            detail_reason="meta/tasks.parquet 包含字符串类型 __index_level_0__ 索引列（无 pandas 元数据）",
        )
    return _V3TasksIndexInfo(
        is_string_index=False,
        has_pandas_metadata=False,
        index_columns=[],
        column_names=column_names,
        detail_reason=(
            "meta/tasks.parquet 缺少 pandas 字符串索引元数据且不含字符串类型 __index_level_0__ 列"
            f"（现有列：{', '.join(column_names)}）"
        ),
    )


def _is_invalid_task_instruction(text: str) -> bool:
    """判断任务文本是否为空白、空引号或明显非指令占位标记（如 valid/none/null/n/a，大小写不敏感）。"""
    cleaned = text.strip()
    if not cleaned:
        return True
    # 兼容上游脚本写入字面空引号（如 "" / '' / “”）或带外层引号的占位词。
    unquoted = cleaned
    while len(unquoted) >= 2 and (
        (unquoted[0] == '"' and unquoted[-1] == '"')
        or (unquoted[0] == "'" and unquoted[-1] == "'")
        or (unquoted[0] == "“" and unquoted[-1] == "”")
        or (unquoted[0] == "‘" and unquoted[-1] == "’")
    ):
        unquoted = unquoted[1:-1].strip()
    if not unquoted:
        return True
    return unquoted.lower() in _PLACEHOLDER_TASK_TEXTS


def _load_tasks_metadata(
    directory: Path,
    normalized_version: str | None,
    max_meta_bytes: int,
    *,
    checkpoint: Callable[[], None] = lambda: None,
) -> tuple[dict[int, str], list[str], str | None, _V3TasksIndexInfo | None]:
    """按版本加载任务列表；返回 (task_index->task, 空白/假指令条目描述列表, 读取错误, v3 索引信息)。"""
    tasks: dict[int, str] = {}
    invalid_entries: list[str] = []
    v3_index_info: _V3TasksIndexInfo | None = None
    checkpoint()
    try:
        if normalized_version is not None and normalized_version.startswith("3."):
            tasks_path = _safe_subpath(directory, "meta/tasks.parquet")
            parquet = import_module("pyarrow.parquet")
            with open_file(tasks_path) as stream:
                pf = parquet.ParquetFile(stream)
                schema = pf.schema_arrow
                # 复用内存中的 Parquet schema 与元数据做 v3 索引核验，零额外 NFS I/O。
                v3_index_info = _inspect_v3_tasks_parquet_index(schema)
                names = list(schema.names)
                task_col: str | None = None
                if "task" in names:
                    task_col = "task"
                elif "__index_level_0__" in names:
                    task_col = "__index_level_0__"
                else:
                    pa = import_module("pyarrow")
                    for field_item in schema:
                        if _is_arrow_string_type(pa, field_item.type):
                            task_col = str(field_item.name)
                            break
                if task_col is None:
                    return {}, [], "meta/tasks.parquet 缺少任务文本列", v3_index_info
                has_idx = "task_index" in names
                target_cols = (
                    [task_col]
                    if not has_idx or task_col == "task_index"
                    else [task_col, "task_index"]
                )
                ordinal = 0
                for batch in pf.iter_batches(batch_size=_PARQUET_BATCH_ROWS, columns=target_cols):
                    checkpoint()
                    text_col = batch.column(task_col).to_pylist()
                    idx_col = batch.column("task_index").to_pylist() if has_idx else None
                    for row_pos, raw_text in enumerate(text_col):
                        raw_idx = (
                            idx_col[row_pos]
                            if idx_col is not None and idx_col[row_pos] is not None
                            else ordinal
                        )
                        idx = _coerce_strict_int(raw_idx)
                        text = _sanitize_utf8(str(raw_text).strip()) if raw_text is not None else ""
                        if _is_invalid_task_instruction(text):
                            invalid_entries.append(f"{idx}({text!r})")
                        tasks[idx] = text
                        ordinal += 1
        else:
            tasks_path = _safe_subpath(directory, "meta/tasks.jsonl")
            with open_file(tasks_path) as stream:
                ordinal = 0
                line_idx = 0
                while raw_line := stream.readline(max_meta_bytes + 1):
                    line_idx += 1
                    if line_idx % _CHECKPOINT_STRIDE == 0:
                        checkpoint()
                    if len(raw_line) > max_meta_bytes:
                        return {}, [], f"meta/tasks.jsonl 单行超过 {max_meta_bytes} 字节", None
                    if line_idx == 1:
                        raw_line = raw_line.removeprefix(b"\xef\xbb\xbf")
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    record = json.loads(
                        stripped.decode("utf-8"),
                        parse_float=_parse_finite_json_float,
                        parse_constant=_reject_json_constant,
                    )
                    if not isinstance(record, dict):
                        return {}, [], "meta/tasks.jsonl 存在非对象行", None
                    rec = cast(dict[str, Any], record)
                    raw_tidx = rec.get("task_index")
                    idx = _coerce_strict_int(ordinal if raw_tidx is None else raw_tidx)
                    raw_text = rec.get("task")
                    text = _sanitize_utf8(str(raw_text).strip()) if raw_text is not None else ""
                    if _is_invalid_task_instruction(text):
                        invalid_entries.append(f"{idx}({text!r})")
                    tasks[idx] = text
                    ordinal += 1
    except (OSError, ValueError, TypeError, OverflowError, json.JSONDecodeError) as error:
        return {}, [], _sanitize_utf8(f"读取任务元数据失败：{error}"), v3_index_info
    return tasks, invalid_entries, None, v3_index_info


def _select_episode_indices(
    episode_indices: Sequence[int], *, sample_count: int, deep: bool
) -> tuple[int, ...]:
    """快速模式均匀抽首/中/末 N 个 episode，深度模式全量返回。"""
    unique_sorted = sorted(set(episode_indices))
    if deep or len(unique_sorted) <= sample_count:
        return tuple(unique_sorted)
    if sample_count == 1:
        return (unique_sorted[0],)
    total = len(unique_sorted)
    picked: list[int] = []
    for i in range(sample_count):
        pos = round(i * (total - 1) / (sample_count - 1))
        val = unique_sorted[pos]
        if val not in picked:
            picked.append(val)
    return tuple(picked)


def _resolve_episode_data_path(
    directory: Path,
    payload: dict[str, object],
    normalized_version: str | None,
    episode: dict[str, Any],
) -> Path | None:
    """按 data_path 模板解析单个 episode 对应的 parquet 文件路径。"""
    is_v3 = normalized_version is not None and normalized_version.startswith("3.")
    raw_template = payload.get("data_path")
    template = (
        raw_template
        if isinstance(raw_template, str) and raw_template
        else (_V3_DATA_PATH if is_v3 else _V2_DATA_PATH)
    )
    chunks_size = _parse_optional_int(payload.get("chunks_size")) or 1000
    try:
        ep_index = _coerce_strict_int(episode["episode_index"])
        values: dict[str, int | str] = {
            "episode_index": ep_index,
            "episode_chunk": ep_index // chunks_size,
        }
        if is_v3 and "data/chunk_index" in episode and "data/file_index" in episode:
            values["chunk_index"] = _coerce_strict_int(episode["data/chunk_index"])
            values["file_index"] = _coerce_strict_int(episode["data/file_index"])
        return _safe_subpath(directory, template.format_map(values))
    except (KeyError, ValueError, TypeError, OverflowError, IndexError):
        return None


def _resolve_episode_video_path(
    directory: Path,
    payload: dict[str, object],
    normalized_version: str | None,
    video_key: str,
    episode: dict[str, Any],
) -> Path | None:
    """按 video_path 模板解析单个 episode 与相机对应的视频文件路径。"""
    is_v3 = normalized_version is not None and normalized_version.startswith("3.")
    raw_template = payload.get("video_path")
    template = (
        raw_template
        if isinstance(raw_template, str) and raw_template
        else (_V3_VIDEO_PATH if is_v3 else _V2_VIDEO_PATH)
    )
    chunks_size = _parse_optional_int(payload.get("chunks_size")) or 1000
    try:
        ep_index = _coerce_strict_int(episode["episode_index"])
        values: dict[str, int | str] = {
            "video_key": video_key,
            "episode_index": ep_index,
            "episode_chunk": ep_index // chunks_size,
        }
        chunk_key = f"videos/{video_key}/chunk_index"
        file_key = f"videos/{video_key}/file_index"
        if is_v3 and chunk_key in episode and file_key in episode:
            values["chunk_index"] = _coerce_strict_int(episode[chunk_key])
            values["file_index"] = _coerce_strict_int(episode[file_key])
        return _safe_subpath(directory, template.format_map(values))
    except (KeyError, ValueError, TypeError, OverflowError, IndexError):
        return None


def _count_parquet_rows(
    data_files: Sequence[Path],
    *,
    checkpoint: Callable[[], None] = lambda: None,
) -> tuple[int, str | None]:
    """只读 data parquet footer 统计总行数，避免全量加载数据页。"""
    parquet = import_module("pyarrow.parquet")
    total_rows = 0
    for path in data_files:
        checkpoint()
        try:
            with open_file(path) as stream:
                total_rows += int(parquet.ParquetFile(stream).metadata.num_rows)
        except Exception as error:
            return 0, _sanitize_utf8(f"读取 {path.name} parquet footer 失败：{error}")
    return total_rows, None


def _consume_vector(
    vector: object,
    expected_dim: int,
    field_name: str,
    ep_index: int,
    accumulators: list[_DimAccumulator],
    stats: _DataScanStats,
    outlier_limit: float,
) -> list[float] | None:
    """校验单行向量长度与有限性，并流式更新各维度在线统计。"""
    if not isinstance(vector, list):
        stats.shape_mismatch_count += 1
        if stats.first_shape_mismatch is None:
            stats.first_shape_mismatch = f"episode={ep_index} {field_name} 非向量类型"
        return None
    raw_list = cast(list[object], vector)
    if len(raw_list) != expected_dim:
        stats.shape_mismatch_count += 1
        if stats.first_shape_mismatch is None:
            stats.first_shape_mismatch = (
                f"episode={ep_index} {field_name} 实际维度 {len(raw_list)} != 声明 {expected_dim}"
            )
        return None
    floats: list[float] = []
    all_finite = True
    for dim_idx, raw_val in enumerate(raw_list):
        if type(raw_val) not in (int, float):
            stats.non_finite_count += 1
            if stats.first_non_finite is None:
                stats.first_non_finite = (
                    f"episode={ep_index} {field_name}[{dim_idx}] 非数值：{type(raw_val).__name__}"
                )
            all_finite = False
            continue
        try:
            val = float(cast(int | float, raw_val))
        except OverflowError:
            val = math.inf
        if not math.isfinite(val):
            stats.non_finite_count += 1
            if stats.first_non_finite is None:
                stats.first_non_finite = f"episode={ep_index} {field_name}[{dim_idx}]={val}"
            all_finite = False
            continue
        floats.append(val)
        accumulators[dim_idx].add(val, outlier_limit)
    return floats if all_finite else None


def _collect_scalar_list_violations(
    schema: Any,
    path: Path,
    scalar_columns: Sequence[str],
    stats: _DataScanStats,
) -> None:
    """在已打开的 Parquet schema 上零 I/O 检测被列表包裹的 shape=[1] 标量列。"""
    if not scalar_columns:
        return
    pa = import_module("pyarrow")
    available = set(schema.names)
    for col_name in scalar_columns:
        if col_name not in available:
            continue
        arrow_type = schema.field(col_name).type
        if (
            pa.types.is_list(arrow_type)
            or pa.types.is_large_list(arrow_type)
            or pa.types.is_fixed_size_list(arrow_type)
        ):
            stats.scalar_list_violation_total += 1
            if len(stats.scalar_list_violations) < _MAX_SCALAR_VIOLATION_SAMPLES:
                stats.scalar_list_violations.append((path, col_name, str(arrow_type)))


def _unwrap_scalar_int(raw: object) -> int:
    """将普通整型或单元素列表包装的索引列解析为有界 int，避免标量列被 list 包裹时提前触发读取崩溃。"""
    if isinstance(raw, list):
        items = cast(list[object], raw)
        if len(items) == 1:
            return _coerce_strict_int(items[0])
        raise TypeError("列表索引列长度不是 1 或元素非整数")
    return _coerce_strict_int(raw)


def _scan_parquet_batch(
    batch: Any,
    *,
    selected_episodes: set[int],
    deep: bool,
    flags: tuple[bool, bool],
    dims: tuple[int, int],
    valid_task_indices: set[int],
    outlier_limit: float,
    stats: _DataScanStats,
) -> None:
    """在单个有界 Arrow RecordBatch 上按列数组流式累加数值、维度与 task_index 指标。"""
    has_ep, has_task = flags
    state_dim, action_dim = dims
    row_count = int(batch.num_rows)
    if row_count <= 0:
        return
    ep_values: list[int] | None = None
    if has_ep:
        ep_values = [
            _unwrap_scalar_int(raw_ep) for raw_ep in batch.column("episode_index").to_pylist()
        ]
        if not deep and not any(ep in selected_episodes for ep in ep_values):
            return
    state_col = batch.column("observation.state").to_pylist()
    action_col = batch.column("action").to_pylist()
    task_col = batch.column("task_index").to_pylist() if has_task else None
    for row_idx in range(row_count):
        ep_idx = ep_values[row_idx] if ep_values is not None else 0
        if not deep and has_ep and ep_idx not in selected_episodes:
            continue
        stats.sampled_frames += 1
        if task_col is not None:
            try:
                tidx = _unwrap_scalar_int(task_col[row_idx])
                if tidx not in valid_task_indices:
                    stats.invalid_task_indices.add(tidx)
            except (TypeError, ValueError, OverflowError):
                stats.invalid_task_indices.add(-1)
        state_vals = _consume_vector(
            state_col[row_idx],
            state_dim,
            "observation.state",
            ep_idx,
            stats.state_dims,
            stats,
            outlier_limit,
        )
        action_vals = _consume_vector(
            action_col[row_idx],
            action_dim,
            "action",
            ep_idx,
            stats.action_dims,
            stats,
            outlier_limit,
        )
        if state_vals is not None and action_vals is not None and state_dim == action_dim:
            stats.comparable_frames += 1
            all_same = True
            for dim_idx, (s_val, a_val) in enumerate(zip(state_vals, action_vals, strict=True)):
                if abs(a_val - s_val) <= _SAME_FRAME_EPS:
                    stats.same_dim_counts[dim_idx] += 1
                else:
                    all_same = False
            if all_same:
                stats.same_overall_frames += 1


def _scan_parquet_content(
    target_files: Sequence[Path],
    *,
    selected_episodes: set[int],
    deep: bool,
    dims: tuple[int, int],
    valid_task_indices: set[int],
    outlier_limit: float,
    scalar_columns: Sequence[str] = (),
    checkpoint: Callable[[], None] = lambda: None,
) -> _DataScanStats:
    """单趟流式读取目标 parquet 文件，一次产出 L1 数值/任务/标量类型校验与 L2/L3 统计指标。"""
    state_dim, action_dim = dims
    parquet = import_module("pyarrow.parquet")
    stats = _DataScanStats(
        state_dims=[_DimAccumulator() for _ in range(state_dim)],
        action_dims=[_DimAccumulator() for _ in range(action_dim)],
        same_dim_counts=[0] * state_dim if state_dim == action_dim else [],
    )
    for path in target_files:
        checkpoint()
        try:
            with open_file(path) as stream:
                pf = parquet.ParquetFile(stream)
                # 快速模式仅检查首个打开的 data parquet；深度模式覆盖全部打开分片以捕获 schema 漂移。
                if deep or stats.scalar_files_checked == 0:
                    _collect_scalar_list_violations(pf.schema_arrow, path, scalar_columns, stats)
                    stats.scalar_files_checked += 1
                available = set(pf.schema_arrow.names)
                required = ["observation.state", "action"]
                missing_cols = [col for col in required if col not in available]
                if missing_cols:
                    stats.read_error = _sanitize_utf8(
                        f"{path.name} 缺少列：{', '.join(missing_cols)}"
                    )
                    return stats
                cols = list(required)
                has_ep = "episode_index" in available
                has_task = "task_index" in available
                if has_ep:
                    cols.append("episode_index")
                if has_task:
                    cols.append("task_index")
                    stats.observed_task_index_column = True
                for batch in pf.iter_batches(batch_size=_PARQUET_BATCH_ROWS, columns=cols):
                    checkpoint()
                    _scan_parquet_batch(
                        batch,
                        selected_episodes=selected_episodes,
                        deep=deep,
                        flags=(has_ep, has_task),
                        dims=dims,
                        valid_task_indices=valid_task_indices,
                        outlier_limit=outlier_limit,
                        stats=stats,
                    )
        except Exception as error:
            stats.read_error = _sanitize_utf8(f"流式读取 {path.name} 失败：{error}")
            return stats
    return stats


def _run_ffprobe_json(
    path: Path,
    *,
    ffprobe_bin: str,
    timeout_s: float,
    checkpoint: Callable[[], None] = lambda: None,
) -> dict[str, Any]:
    """执行只读 ffprobe 获取视频流元信息，遇 NFSv3 冷 LOOKUP 刷新父目录并有限重试。"""
    executable = (
        ffprobe_bin
        if Path(ffprobe_bin).is_absolute()
        else (shutil.which(ffprobe_bin) or ffprobe_bin)
    )
    command = (
        executable,
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=codec_name,width,height,has_b_frames,duration:format=duration",
        "-of",
        "json",
        str(path),
    )
    for attempt in range(len(_FFPROBE_NFS_RETRY_DELAYS) + 1):
        checkpoint()
        try:
            completed = run_bounded_command(
                command,
                timeout_s=timeout_s,
                max_stdout_bytes=1024 * 1024,
                max_stderr_bytes=65536,
            )
            if completed.returncode != 0:
                if attempt < len(_FFPROBE_NFS_RETRY_DELAYS) and is_nfs_transient_stderr(
                    completed.stderr
                ):
                    checkpoint()
                    refresh_directory_cache(path.parent)
                    time.sleep(_FFPROBE_NFS_RETRY_DELAYS[attempt])
                    continue
                stderr_text = completed.stderr.decode(errors="replace").strip()
                raise ValueError(
                    _sanitize_utf8(f"ffprobe 退出码 {completed.returncode}：{stderr_text[:200]}")
                )
            if completed.stdout_truncated:
                raise ValueError("ffprobe 输出超过 1 MiB 上限")
            parsed = cast(
                object,
                json.loads(
                    completed.stdout.decode("utf-8-sig"),
                    parse_float=_parse_finite_json_float,
                    parse_constant=_reject_json_constant,
                ),
            )
            if not isinstance(parsed, dict):
                raise ValueError("ffprobe 返回非 JSON 对象")
            return cast(dict[str, Any], parsed)
        except OSError as error:
            if attempt >= len(_FFPROBE_NFS_RETRY_DELAYS) or error.errno not in (
                errno.EACCES,
                errno.ESTALE,
            ):
                raise ValueError(
                    _sanitize_utf8(f"无法执行 ffprobe（{executable}）：{error}")
                ) from error
        checkpoint()
        refresh_directory_cache(path.parent)
        time.sleep(_FFPROBE_NFS_RETRY_DELAYS[attempt])
    raise AssertionError("unreachable")  # pragma: no cover


def _probe_single_camera(
    cam: CameraInfo,
    directory: Path,
    payload: dict[str, object],
    normalized_version: str | None,
    selected_eps: Sequence[dict[str, Any]],
    *,
    spec: SubsetInspectSpec,
    ffprobe_bin: str,
    checkpoint: Callable[[], None] = lambda: None,
) -> tuple[VideoKeyEvidence, list[str]]:
    """探测单个视频相机键对应的抽样/全量视频文件，返回 L3 详情与错误列表。"""
    unique_paths: list[Path] = []
    seen: set[Path] = set()
    key_errors: list[str] = []
    for ep in selected_eps:
        resolved = _resolve_episode_video_path(directory, payload, normalized_version, cam.key, ep)
        if resolved is None:
            key_errors.append(f"无法解析视频路径：episode={ep.get('episode_index')}")
            continue
        if resolved not in seen:
            seen.add(resolved)
            unique_paths.append(resolved)

    probed_codec: str | None = None
    probed_height: int | None = None
    probed_width: int | None = None
    observed_b_frames: bool | None = None
    probed_count = 0

    for video_path in unique_paths:
        checkpoint()
        safe_vname = _sanitize_utf8(video_path.name)
        if not video_path.is_file():
            key_errors.append(f"缺少视频文件：{safe_vname}")
            continue
        try:
            probe = _run_ffprobe_json(
                video_path,
                ffprobe_bin=ffprobe_bin,
                timeout_s=spec.ffprobe_timeout_s,
                checkpoint=checkpoint,
            )
        except (
            ValueError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            subprocess.TimeoutExpired,
        ) as error:
            key_errors.append(_sanitize_utf8(f"{safe_vname} 探测失败：{error}"))
            continue
        streams = probe.get("streams")
        if not isinstance(streams, list) or not streams or not isinstance(streams[0], dict):
            key_errors.append(f"{safe_vname} 无有效视频流")
            continue
        stream = cast(dict[str, Any], streams[0])
        probed_count += 1
        codec = stream.get("codec_name")
        if isinstance(codec, str) and probed_codec is None:
            probed_codec = _sanitize_utf8(codec)
        actual_w = _parse_optional_int(stream.get("width"))
        actual_h = _parse_optional_int(stream.get("height"))
        if probed_width is None and actual_w is not None:
            probed_width = actual_w
        if probed_height is None and actual_h is not None:
            probed_height = actual_h
        if (
            cam.width is not None
            and cam.height is not None
            and (actual_w != cam.width or actual_h != cam.height)
        ):
            key_errors.append(
                f"{safe_vname} 分辨率不匹配：实测 {actual_w}x{actual_h}，"
                f"声明 {cam.width}x{cam.height}"
            )
        raw_b = stream.get("has_b_frames")
        if type(raw_b) is int:
            has_b = raw_b > 0
            observed_b_frames = has_b if observed_b_frames is None else (observed_b_frames or has_b)
            if spec.require_zero_b_frames and has_b:
                key_errors.append(
                    f"{safe_vname} 检测到 B 帧（has_b_frames={raw_b}），违反零 B 帧门槛"
                )

    evidence = VideoKeyEvidence(
        key=cam.key,
        declared_shape=cam.shape,
        declared_height=cam.height,
        declared_width=cam.width,
        declared_codec=cam.codec,
        declared_fps=cam.fps,
        is_depth_map=cam.is_depth_map,
        aspect_ratio=cam.aspect_ratio,
        probed_files=probed_count,
        probed_codec=probed_codec,
        probed_height=probed_height,
        probed_width=probed_width,
        has_b_frames=observed_b_frames,
        probe_errors=tuple(key_errors[:5]),
    )
    return evidence, key_errors


def _probe_videos(
    directory: Path,
    payload: dict[str, object],
    shallow: LeRobotShallowInfo,
    episodes: Sequence[dict[str, Any]],
    selected_indices: set[int],
    *,
    spec: SubsetInspectSpec,
    ffprobe_bin: str,
    checkpoint: Callable[[], None] = lambda: None,
) -> tuple[InspectCheckItem, tuple[VideoKeyEvidence, ...]]:
    """按抽样或全量 episode 探测全部视频特征键的可解性、分辨率与零 B 帧要求。"""
    video_cameras = [cam for cam in shallow.cameras if cam.dtype == "video"]
    image_cameras = [cam for cam in shallow.cameras if cam.dtype != "video"]
    evidence_list: list[VideoKeyEvidence] = [
        VideoKeyEvidence(
            key=cam.key,
            declared_shape=cam.shape,
            declared_height=cam.height,
            declared_width=cam.width,
            declared_codec=cam.codec,
            declared_fps=cam.fps,
            is_depth_map=cam.is_depth_map,
            aspect_ratio=cam.aspect_ratio,
        )
        for cam in image_cameras
    ]
    if not video_cameras:
        return (
            InspectCheckItem(
                layer="L1",
                code="video_probe",
                status="skipped",
                title="视频流可解性与零 B 帧检查",
                detail="数据集不含外部 video 特征，跳过 ffprobe 探测",
            ),
            tuple(evidence_list),
        )

    selected_eps: list[dict[str, Any]] = []
    for ep in episodes:
        ep_idx = _try_ep_index(ep)
        if ep_idx is not None and ep_idx in selected_indices:
            selected_eps.append(ep)
    failures: list[str] = []
    total_probed = 0

    for cam in video_cameras:
        cam_evidence, key_errors = _probe_single_camera(
            cam,
            directory,
            payload,
            shallow.normalized_version,
            selected_eps,
            spec=spec,
            ffprobe_bin=ffprobe_bin,
            checkpoint=checkpoint,
        )
        total_probed += cam_evidence.probed_files
        if key_errors:
            failures.extend(f"{cam.key}: {msg}" for msg in key_errors[:3])
        evidence_list.append(cam_evidence)

    evidence_list.sort(key=lambda item: item.key)
    if failures:
        return (
            InspectCheckItem(
                layer="L1",
                code="video_probe",
                status="fail",
                title="视频流可解性与零 B 帧检查",
                detail=f"共 {len(failures)} 处视频探测失败；首个问题：{failures[0]}",
                evidence={
                    "probed_files": total_probed,
                    "sample_errors": cast(JsonValue, failures[:10]),
                },
            ),
            tuple(evidence_list),
        )
    return (
        InspectCheckItem(
            layer="L1",
            code="video_probe",
            status="pass",
            title="视频流可解性与零 B 帧检查",
            detail=f"已探测 {total_probed} 个视频文件，全部可解且满足分辨率与零 B 帧要求",
            evidence={"probed_files": total_probed},
        ),
        tuple(evidence_list),
    )


def _reject_json_constant(token: str) -> object:
    """拒绝 JSON 中的 NaN / Infinity 非标浮点常量。"""
    raise ValueError(f"包含非法浮点常量 {token}")


def _check_stats_validity(directory: Path, max_meta_bytes: int) -> InspectCheckItem:
    """L2：有界（至多 32 MiB）校验 meta/stats.json（或 v2.1 meta/episodes_stats.jsonl）存在且不含 NaN/Inf。"""
    stats_budget = max(max_meta_bytes, _MIN_STATS_BUDGET_BYTES)
    try:
        stats_path = _safe_subpath(directory, "meta/stats.json")
    except ValueError as error:
        return InspectCheckItem(
            layer="L2",
            code="stats_validity",
            status="warn",
            title="统计文件有效性",
            detail=_sanitize_utf8(str(error)),
        )
    if stats_path.is_file():
        try:
            raw = read_bytes_limited(stats_path, max_bytes=stats_budget)
            parsed = cast(
                object,
                json.loads(
                    raw.decode("utf-8-sig"),
                    parse_float=_parse_finite_json_float,
                    parse_constant=_reject_json_constant,
                ),
            )
        except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
            return InspectCheckItem(
                layer="L2",
                code="stats_validity",
                status="warn",
                title="统计文件有效性",
                detail=_sanitize_utf8(f"meta/stats.json 不可用或含非法值：{error}"),
            )
        if not isinstance(parsed, dict) or not parsed:
            return InspectCheckItem(
                layer="L2",
                code="stats_validity",
                status="warn",
                title="统计文件有效性",
                detail="meta/stats.json 为空或不是 JSON 对象",
            )
        return InspectCheckItem(
            layer="L2",
            code="stats_validity",
            status="pass",
            title="统计文件有效性",
            detail=f"meta/stats.json 有效，含 {len(cast(dict[str, object], parsed))} 个特征键",
        )

    # 兼容 v2.1 按集统计文件 meta/episodes_stats.jsonl（有界读取前 20 条非空行且总字节不超 stats_budget）。
    try:
        ep_stats_path = _safe_subpath(directory, "meta/episodes_stats.jsonl")
    except ValueError:
        ep_stats_path = None
    if ep_stats_path is not None and ep_stats_path.is_file():
        try:
            checked_lines = 0
            total_read = 0
            first_read = True
            with open_file(ep_stats_path) as stream:
                while checked_lines < 20 and (raw_line := stream.readline(stats_budget + 1)):
                    total_read += len(raw_line)
                    if len(raw_line) > stats_budget or total_read > stats_budget:
                        raise ValueError("统计文件超出有界读取上限")
                    if first_read:
                        raw_line = raw_line.removeprefix(b"\xef\xbb\xbf")
                        first_read = False
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    line_obj = cast(
                        object,
                        json.loads(
                            stripped.decode("utf-8"),
                            parse_float=_parse_finite_json_float,
                            parse_constant=_reject_json_constant,
                        ),
                    )
                    if not isinstance(line_obj, dict):
                        raise ValueError("存在非对象统计行")
                    checked_lines += 1
            if checked_lines == 0:
                raise ValueError("meta/episodes_stats.jsonl 为空")
        except (OSError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
            return InspectCheckItem(
                layer="L2",
                code="stats_validity",
                status="warn",
                title="统计文件有效性",
                detail=_sanitize_utf8(f"meta/episodes_stats.jsonl 无效：{error}"),
            )
        return InspectCheckItem(
            layer="L2",
            code="stats_validity",
            status="pass",
            title="统计文件有效性",
            detail=f"未见全局 stats.json，但 meta/episodes_stats.jsonl 抽检 {checked_lines} 行有效",
        )

    return InspectCheckItem(
        layer="L2",
        code="stats_validity",
        status="warn",
        title="统计文件有效性",
        detail="缺少 meta/stats.json（且无 meta/episodes_stats.jsonl）",
    )


def _check_incomplete_artifacts(
    directory: Path,
    *,
    deep: bool = True,
    checkpoint: Callable[[], None] = lambda: None,
) -> InspectCheckItem:
    """L2：扫描 .aria2、.incomplete、.part 与 .rdp-dl-verified.json 残留文件；快速模式按单目录有界抽检。"""
    residuals: list[str] = []
    visited = 0
    stack: list[tuple[Path, int]] = [(directory, 0)]
    while stack:
        current, depth = stack.pop()
        try:
            with scan_directory(current) as entries:
                dir_visited = 0
                for entry in entries:
                    visited += 1
                    dir_visited += 1
                    if visited % _CHECKPOINT_STRIDE == 0:
                        checkpoint()
                    if visited > _MAX_SCAN_ENTRIES:
                        break
                    if not deep and dir_visited > _MAX_INCOMPLETE_PER_DIR_FAST:
                        break
                    if entry.is_symlink() or is_staging_dir(entry.name):
                        continue
                    child = current / entry.name
                    lower = entry.name.lower()
                    if lower == ".rdp-dl-verified.json" or lower.endswith(
                        (".aria2", ".incomplete", ".part")
                    ):
                        residuals.append(_sanitize_utf8(str(child.relative_to(directory))))
                    elif depth < _MAX_SCAN_DEPTH:
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                stack.append((child, depth + 1))
                        except OSError:
                            continue
        except OSError:
            continue
    residuals.sort()
    if residuals:
        return InspectCheckItem(
            layer="L2",
            code="incomplete_artifacts",
            status="warn",
            title="未完成下载残留检查",
            detail=f"检测到 {len(residuals)} 个 .aria2/.incomplete 残留文件，首个：{residuals[0]}",
            evidence={
                "count": len(residuals),
                "samples": cast(JsonValue, residuals[:10]),
            },
        )
    return InspectCheckItem(
        layer="L2",
        code="incomplete_artifacts",
        status="pass",
        title="未完成下载残留检查",
        detail="未发现 .aria2 或 .incomplete 残留文件",
    )


def _detect_intra_vector_jumps(
    accumulators: Sequence[_DimAccumulator], ratio_threshold: float
) -> list[dict[str, JsonValue]]:
    """检测单个向量内部跨度 >= ratio_threshold 倍于参考跨度的跳变维。"""
    active = [
        (idx, acc.span()) for idx, acc in enumerate(accumulators) if acc.span() > _ACTIVE_SPAN_EPS
    ]
    if len(active) < 2:
        return []
    spans = [span for _, span in active]
    # 维数 >= 3 用中位跨度抗单点离群；2 维时用较小跨度，确保 [1.0, 50.0] 也能被识别。
    ref_span = float(statistics.median(spans)) if len(spans) >= 3 else min(spans)
    if ref_span <= _ACTIVE_SPAN_EPS:
        return []
    jumps: list[dict[str, JsonValue]] = []
    for idx, span in active:
        ratio = max(span / ref_span, ref_span / span)
        if ratio >= ratio_threshold:
            jumps.append(
                {
                    "dim": idx,
                    "span": round(span, 6),
                    "ref_span": round(ref_span, 6),
                    "ratio": round(ratio, 3),
                }
            )
    return jumps


def _build_numeric_l2_checks(
    data_stats: _DataScanStats, spec: SubsetInspectSpec
) -> list[InspectCheckItem]:
    """根据流式统计构建同帧拷贝、量程跳变、死维与极端离群四项 L2 软探测。"""
    checks: list[InspectCheckItem] = []

    # 1. 同帧拷贝（整体 action==state > 95% 或分维 > 70% 标出下标）
    if data_stats.comparable_frames == 0:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="same_frame_copy",
                status="skipped",
                title="同帧拷贝探测（action == state）",
                detail="state 与 action 维度不同或无有效对比帧，跳过同帧拷贝探测",
            )
        )
    else:
        overall_ratio = data_stats.same_overall_frames / data_stats.comparable_frames
        copied_dims: list[int] = []
        dim_ratios: dict[str, JsonValue] = {}
        for idx, count in enumerate(data_stats.same_dim_counts):
            ratio = count / data_stats.comparable_frames
            if ratio > spec.same_frame_dim_threshold:
                copied_dims.append(idx)
                dim_ratios[str(idx)] = round(ratio, 4)
        if overall_ratio > spec.same_frame_overall_threshold or copied_dims:
            checks.append(
                InspectCheckItem(
                    layer="L2",
                    code="same_frame_copy",
                    status="warn",
                    title="同帧拷贝探测（action == state）",
                    detail=(
                        f"整体同帧占比 {overall_ratio:.1%}，"
                        f"超阈分维下标：{copied_dims if copied_dims else '无'}"
                    ),
                    evidence={
                        "comparable_frames": data_stats.comparable_frames,
                        "overall_ratio": round(overall_ratio, 4),
                        "copied_dims": cast(JsonValue, copied_dims),
                        "dim_ratios": dim_ratios,
                    },
                )
            )
        else:
            checks.append(
                InspectCheckItem(
                    layer="L2",
                    code="same_frame_copy",
                    status="pass",
                    title="同帧拷贝探测（action == state）",
                    detail=f"整体同帧占比 {overall_ratio:.1%}，未发现疑似拷贝维度",
                    evidence={
                        "comparable_frames": data_stats.comparable_frames,
                        "overall_ratio": round(overall_ratio, 4),
                    },
                )
            )

    # 2. state/action 量程 >= 10x 跳变维（同时检查同名配对维量纲差与向量内部跨维跳变）
    paired_jumps: list[dict[str, JsonValue]] = []
    if len(data_stats.state_dims) == len(data_stats.action_dims):
        for idx, (s_acc, a_acc) in enumerate(
            zip(data_stats.state_dims, data_stats.action_dims, strict=True)
        ):
            s_span, a_span = s_acc.span(), a_acc.span()
            if s_span > _ACTIVE_SPAN_EPS and a_span > _ACTIVE_SPAN_EPS:
                ratio = max(s_span, a_span) / min(s_span, a_span)
                if ratio >= spec.range_jump_ratio_warn:
                    paired_jumps.append(
                        {
                            "dim": idx,
                            "state_span": round(s_span, 6),
                            "action_span": round(a_span, 6),
                            "ratio": round(ratio, 3),
                        }
                    )
    state_jumps = _detect_intra_vector_jumps(data_stats.state_dims, spec.range_jump_ratio_warn)
    action_jumps = _detect_intra_vector_jumps(data_stats.action_dims, spec.range_jump_ratio_warn)
    if paired_jumps or state_jumps or action_jumps:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="range_jump",
                status="warn",
                title="量程跳变维探测（>= 10x）",
                detail=(
                    f"检测到量程跳变：state/action 配对跳变 {len(paired_jumps)} 维、"
                    f"state 内部跳变 {len(state_jumps)} 维、action 内部跳变 {len(action_jumps)} 维"
                ),
                evidence={
                    "paired_jump_dims": cast(JsonValue, paired_jumps),
                    "state_jump_dims": cast(JsonValue, state_jumps),
                    "action_jump_dims": cast(JsonValue, action_jumps),
                },
            )
        )
    else:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="range_jump",
                status="pass",
                title="量程跳变维探测（>= 10x）",
                detail="各维度量程跨度一致，未发现 >= 10x 跳变",
            )
        )

    # 3. 死维（std == 0）
    dead_state = [
        idx for idx, acc in enumerate(data_stats.state_dims) if acc.count >= 2 and acc.std() == 0.0
    ]
    dead_action = [
        idx for idx, acc in enumerate(data_stats.action_dims) if acc.count >= 2 and acc.std() == 0.0
    ]
    if dead_state or dead_action:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="dead_dimensions",
                status="warn",
                title="死维探测（std == 0）",
                detail=f"检测到零方差死维：state={dead_state}，action={dead_action}",
                evidence={
                    "dead_state_dims": cast(JsonValue, dead_state),
                    "dead_action_dims": cast(JsonValue, dead_action),
                },
            )
        )
    else:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="dead_dimensions",
                status="pass",
                title="死维探测（std == 0）",
                detail="未发现零方差死维",
            )
        )

    # 4. 极端离群值（|v| > 1e4）
    outlier_state = [idx for idx, acc in enumerate(data_stats.state_dims) if acc.outlier_count > 0]
    outlier_action = [
        idx for idx, acc in enumerate(data_stats.action_dims) if acc.outlier_count > 0
    ]
    max_abs = max(
        [acc.max_abs for acc in (*data_stats.state_dims, *data_stats.action_dims)],
        default=0.0,
    )
    if outlier_state or outlier_action:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="extreme_outliers",
                status="warn",
                title="极端离群值探测",
                detail=(
                    f"检测到 |v| > {spec.outlier_abs_warn:g} 的离群值（最大绝对值 {max_abs:.4g}）："
                    f"state 维={outlier_state}，action 维={outlier_action}"
                ),
                evidence={
                    "threshold": spec.outlier_abs_warn,
                    "max_abs": max_abs,
                    "state_dims": cast(JsonValue, outlier_state),
                    "action_dims": cast(JsonValue, outlier_action),
                },
            )
        )
    else:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="extreme_outliers",
                status="pass",
                title="极端离群值探测",
                detail=f"全部抽检值绝对值 <= {spec.outlier_abs_warn:g}（最大 {max_abs:.4g}）",
            )
        )
    return checks


def _build_topology_l2_checks(
    shallow: LeRobotShallowInfo,
    episodes: Sequence[dict[str, Any]],
    spec: SubsetInspectSpec,
) -> list[InspectCheckItem]:
    """构建短 episode、高 FPS、相机拓扑、高维待切片与 0.6.x 特征 L2 软探测。"""
    checks: list[InspectCheckItem] = []

    # 极短 episode（< 50 帧）
    short_eps: list[int] = []
    for idx, ep in enumerate(episodes):
        try:
            ep_len = _coerce_strict_int(ep["length"]) if "length" in ep else None
        except (TypeError, ValueError, OverflowError):
            ep_len = None
        if ep_len is not None and ep_len < spec.min_episode_frames_warn:
            ep_idx = _try_ep_index(ep)
            short_eps.append(ep_idx if ep_idx is not None else idx)
    if short_eps:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="short_episodes",
                status="warn",
                title="极短 Episode 探测",
                detail=(
                    f"共有 {len(short_eps)} 个 episode 帧数 < {spec.min_episode_frames_warn}，"
                    f"示例：{short_eps[:10]}"
                ),
                evidence={
                    "count": len(short_eps),
                    "threshold": spec.min_episode_frames_warn,
                    "sample_indices": cast(JsonValue, short_eps[:10]),
                },
            )
        )
    else:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="short_episodes",
                status="pass",
                title="极短 Episode 探测",
                detail=f"全部 episode 帧数均 >= {spec.min_episode_frames_warn}",
            )
        )

    # FPS 偏高提醒
    if (
        spec.max_fps_warn is not None
        and shallow.fps is not None
        and shallow.fps > spec.max_fps_warn
    ):
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="fps_high",
                status="warn",
                title="高帧率提醒",
                detail=f"FPS={shallow.fps:g} 超过建议上限 {spec.max_fps_warn:g}，训练需确认是否降采样",
                evidence={"fps": shallow.fps, "max_fps_warn": spec.max_fps_warn},
            )
        )
    else:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="fps_high",
                status="pass",
                title="高帧率提醒",
                detail=f"FPS={shallow.fps} 在建议范围内",
            )
        )

    # 相机数 < 3 / 深度通道 / 宽屏双目（宽高比 >= 2.4）
    rgb_cameras = [cam for cam in shallow.cameras if not cam.is_depth_map]
    depth_cameras = [cam.key for cam in shallow.cameras if cam.is_depth_map]
    wide_cameras = [
        {"key": cam.key, "aspect_ratio": cam.aspect_ratio}
        for cam in shallow.cameras
        if cam.aspect_ratio is not None and cam.aspect_ratio >= spec.wide_aspect_ratio_warn
    ]
    if len(rgb_cameras) < spec.min_cameras_warn:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="camera_count_low",
                status="warn",
                title="相机视角数量检查",
                detail=(
                    f"非深度相机数 {len(rgb_cameras)} < {spec.min_cameras_warn}"
                    f"（合法单/双目仅作 L2 warning 提示，不阻断 L1；总相机数 {len(shallow.cameras)}）"
                ),
                evidence={
                    "rgb_camera_count": len(rgb_cameras),
                    "total_camera_count": len(shallow.cameras),
                    "min_cameras_warn": spec.min_cameras_warn,
                },
            )
        )
    else:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="camera_count_low",
                status="pass",
                title="相机视角数量检查",
                detail=f"非深度相机数 {len(rgb_cameras)}（总相机数 {len(shallow.cameras)}）",
            )
        )

    if depth_cameras:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="depth_camera_present",
                status="warn",
                title="深度通道提醒",
                detail=f"包含 {len(depth_cameras)} 路深度图通道：{', '.join(depth_cameras)}",
                evidence={"depth_cameras": cast(JsonValue, depth_cameras)},
            )
        )
    else:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="depth_camera_present",
                status="pass",
                title="深度通道提醒",
                detail="未含深度图通道",
            )
        )

    if wide_cameras:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="wide_stereo_camera",
                status="warn",
                title="宽屏双目视频提醒",
                detail=(
                    f"检测到 {len(wide_cameras)} 路宽高比 >= {spec.wide_aspect_ratio_warn:g} "
                    "的疑似双目拼接视频，训练前请确认是否需裁切"
                ),
                evidence={"wide_cameras": cast(JsonValue, wide_cameras)},
            )
        )
    else:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="wide_stereo_camera",
                status="pass",
                title="宽屏双目视频提醒",
                detail="各路相机宽高比正常",
            )
        )

    # 高维待切片提醒
    state_dim = shallow.state_shape[0] if shallow.state_shape else None
    action_dim = shallow.action_shape[0] if shallow.action_shape else None
    if spec.max_state_dim_warn is not None and (
        (state_dim is not None and state_dim > spec.max_state_dim_warn)
        or (action_dim is not None and action_dim > spec.max_state_dim_warn)
    ):
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="high_state_dim",
                status="warn",
                title="高维向量待切片提醒",
                detail=(
                    f"state 维度={state_dim}、action 维度={action_dim}，"
                    f"超过 {spec.max_state_dim_warn} 维阈值，训练接入前请确认切片映射"
                ),
                evidence={
                    "state_dim": state_dim,
                    "action_dim": action_dim,
                    "max_state_dim_warn": spec.max_state_dim_warn,
                },
            )
        )
    else:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="high_state_dim",
                status="pass",
                title="高维向量待切片提醒",
                detail=f"state 维度={state_dim}、action 维度={action_dim} 未超阈值",
            )
        )

    if shallow.has_lerobot_06_features:
        checks.append(
            InspectCheckItem(
                layer="L2",
                code="lerobot_06_features",
                status="warn",
                title="LeRobot 0.6.x 新特征提醒",
                detail=(
                    f"检测到 0.6.x 特征（language_dtype={shallow.has_language_dtype}，"
                    f"tools_field={shallow.has_tools_field}），请确认下游训练框架支持"
                ),
                evidence={
                    "has_language_dtype": shallow.has_language_dtype,
                    "has_tools_field": shallow.has_tools_field,
                },
            )
        )
    return checks


def _build_static_l1_checks(
    shallow: LeRobotShallowInfo, spec: SubsetInspectSpec
) -> list[InspectCheckItem]:
    """构建不依赖数据内容读取的前置 L1 硬门槛检查项。"""
    checks: list[InspectCheckItem] = []

    # 1. 路径空格检查
    if spec.forbid_path_whitespace and shallow.has_path_whitespace:
        checks.append(
            InspectCheckItem(
                layer="L1",
                code="path_whitespace",
                status="fail",
                title="路径空白字符规范",
                detail=f"数据集路径包含空白字符：{shallow.directory}",
            )
        )
    else:
        checks.append(
            InspectCheckItem(
                layer="L1",
                code="path_whitespace",
                status="pass",
                title="路径空白字符规范",
                detail="路径不含非法空白字符"
                if spec.forbid_path_whitespace
                else "未启用路径空格限制",
            )
        )

    # 2. 元数据可读且完整
    if shallow.permission_error is not None:
        checks.append(
            InspectCheckItem(
                layer="L1",
                code="meta_readable_and_complete",
                status="fail",
                title="核心元数据完整与可读性",
                detail=shallow.permission_error,
            )
        )
    elif shallow.parse_error is not None:
        checks.append(
            InspectCheckItem(
                layer="L1",
                code="meta_readable_and_complete",
                status="fail",
                title="核心元数据完整与可读性",
                detail=shallow.parse_error,
            )
        )
    elif not shallow.is_complete:
        checks.append(
            InspectCheckItem(
                layer="L1",
                code="meta_readable_and_complete",
                status="fail",
                title="核心元数据完整与可读性",
                detail=f"缺少核心文件或目录：{', '.join(shallow.missing_items)}",
                evidence={"missing_items": cast(JsonValue, list(shallow.missing_items))},
            )
        )
    else:
        checks.append(
            InspectCheckItem(
                layer="L1",
                code="meta_readable_and_complete",
                status="pass",
                title="核心元数据完整与可读性",
                detail="核心元数据与目录结构完整",
            )
        )

    # 3. 格式版本
    allowed = {
        norm for raw in spec.allowed_versions if (norm := _normalize_version(raw)) is not None
    }
    if shallow.normalized_version in allowed:
        checks.append(
            InspectCheckItem(
                layer="L1",
                code="codebase_version",
                status="pass",
                title="LeRobot 格式版本范围",
                detail=f"版本 {shallow.codebase_version} 在允许范围 {sorted(allowed)} 内",
            )
        )
    else:
        checks.append(
            InspectCheckItem(
                layer="L1",
                code="codebase_version",
                status="fail",
                title="LeRobot 格式版本范围",
                detail=f"实际版本 {shallow.codebase_version} 不在允许范围 {sorted(allowed)} 内",
                evidence={
                    "actual": shallow.codebase_version,
                    "allowed": cast(JsonValue, sorted(allowed)),
                },
            )
        )

    # 4. FPS 下限
    if shallow.fps is not None and shallow.fps >= spec.min_fps:
        checks.append(
            InspectCheckItem(
                layer="L1",
                code="fps_min",
                status="pass",
                title="FPS 下限检查",
                detail=f"FPS={shallow.fps:g} >= {spec.min_fps:g}",
            )
        )
    else:
        checks.append(
            InspectCheckItem(
                layer="L1",
                code="fps_min",
                status="fail",
                title="FPS 下限检查",
                detail=f"FPS={shallow.fps} 低于门槛 {spec.min_fps:g} 或缺失",
            )
        )

    # 5. 必选 observation.state 与 action
    if (
        shallow.state_shape is not None
        and len(shallow.state_shape) == 1
        and shallow.action_shape is not None
        and len(shallow.action_shape) == 1
    ):
        checks.append(
            InspectCheckItem(
                layer="L1",
                code="required_features",
                status="pass",
                title="必选特征 observation.state / action",
                detail=f"state={shallow.state_shape}, action={shallow.action_shape}",
            )
        )
    else:
        checks.append(
            InspectCheckItem(
                layer="L1",
                code="required_features",
                status="fail",
                title="必选特征 observation.state / action",
                detail=(
                    f"缺少一维 observation.state 或 action 特征："
                    f"state={shallow.state_shape}, action={shallow.action_shape}"
                ),
            )
        )

    return checks


def _sample_parquet_counts_check(
    shallow: LeRobotShallowInfo,
    episodes: Sequence[dict[str, Any]],
    ep_frames: int,
    data_files: Sequence[Path],
    *,
    directory: Path | None,
    payload: dict[str, object] | None,
    checkpoint: Callable[[], None],
) -> InspectCheckItem:
    """快速模式下超过 64 个 parquet 分片时，核对 info/episodes 一致性并均匀抽检 32 个分片 footer。"""
    ep_count = len(episodes)
    if (
        shallow.total_episodes is None
        or shallow.total_frames is None
        or ep_count != shallow.total_episodes
        or ep_frames != shallow.total_frames
    ):
        return InspectCheckItem(
            layer="L1",
            code="counts_consistency",
            status="fail",
            title="元数据与数据行数一致性",
            detail=(
                f"计数不一致：episodes={ep_count}/{shallow.total_episodes}，"
                f"episode长度和={ep_frames}，info声明帧数={shallow.total_frames}"
            ),
            evidence={
                "actual_episodes": ep_count,
                "declared_episodes": shallow.total_episodes,
                "episode_frames_sum": ep_frames,
                "declared_frames": shallow.total_frames,
            },
        )

    expected_by_file: dict[Path, int] = {}
    if directory is not None and payload is not None:
        resolvable = True
        for ep in episodes:
            resolved = _resolve_episode_data_path(
                directory, payload, shallow.normalized_version, ep
            )
            if resolved is None:
                resolvable = False
                break
            try:
                ep_len_val = _coerce_strict_int(ep["length"])
            except (KeyError, TypeError, ValueError, OverflowError):
                resolvable = False
                break
            expected_by_file[resolved] = expected_by_file.get(resolved, 0) + ep_len_val
        if resolvable and len(expected_by_file) != len(data_files):
            return InspectCheckItem(
                layer="L1",
                code="counts_consistency",
                status="fail",
                title="元数据与数据行数一致性",
                detail=(
                    f"数据分片数不匹配：episode元数据引用 {len(expected_by_file)} 个 parquet，"
                    f"磁盘实有 {len(data_files)} 个"
                ),
                evidence={
                    "expected_parquet_files": len(expected_by_file),
                    "actual_parquet_files": len(data_files),
                },
            )
        if not resolvable:
            expected_by_file.clear()

    total_files = len(data_files)
    sample_files: list[Path] = []
    seen_sample: set[Path] = set()
    for i in range(_FAST_PARQUET_SAMPLE_COUNT):
        picked = data_files[round(i * (total_files - 1) / (_FAST_PARQUET_SAMPLE_COUNT - 1))]
        if picked not in seen_sample:
            seen_sample.add(picked)
            sample_files.append(picked)

    parquet = import_module("pyarrow.parquet")
    sampled_rows = 0
    for sample_path in sample_files:
        checkpoint()
        safe_sname = _sanitize_utf8(sample_path.name)
        try:
            with open_file(sample_path) as stream:
                actual_rows = int(parquet.ParquetFile(stream).metadata.num_rows)
        except Exception as error:
            return InspectCheckItem(
                layer="L1",
                code="counts_consistency",
                status="fail",
                title="元数据与数据行数一致性",
                detail=_sanitize_utf8(f"读取 {safe_sname} parquet footer 失败：{error}"),
            )
        expected_rows = expected_by_file.get(sample_path)
        if expected_rows is not None and actual_rows != expected_rows:
            return InspectCheckItem(
                layer="L1",
                code="counts_consistency",
                status="fail",
                title="元数据与数据行数一致性",
                detail=(
                    f"抽样分片 {safe_sname} 行数不一致：实测 {actual_rows}，"
                    f"episode元数据期望 {expected_rows}"
                ),
                evidence={
                    "file": safe_sname,
                    "actual_rows": actual_rows,
                    "expected_rows": expected_rows,
                },
            )
        sampled_rows += actual_rows

    return InspectCheckItem(
        layer="L1",
        code="counts_consistency",
        status="pass",
        title="元数据与数据行数一致性",
        detail=(
            f"共 {ep_count} 集、{ep_frames} 帧，info/episodes 一致且均匀抽检 "
            f"{len(sample_files)}/{total_files} 个 parquet 分片（共 {sampled_rows} 帧）校验通过"
        ),
        evidence={
            "sampled_parquet_files": len(sample_files),
            "total_parquet_files": total_files,
            "sampled_parquet_rows": sampled_rows,
        },
    )


def _build_counts_l1_check(
    shallow: LeRobotShallowInfo,
    episodes: Sequence[dict[str, Any]],
    episodes_error: str | None,
    data_files: Sequence[Path],
    data_perm: str | None,
    *,
    fast_sample_ctx: tuple[Path, dict[str, object]] | None = None,
    deep: bool = True,
    checkpoint: Callable[[], None] = lambda: None,
) -> InspectCheckItem:
    """L1：校验 episode 数量、帧数和与 data parquet 总行数一致（快速模式大分片集抽检）。"""
    if episodes_error is not None:
        return InspectCheckItem(
            layer="L1",
            code="counts_consistency",
            status="fail",
            title="元数据与数据行数一致性",
            detail=episodes_error,
        )
    if data_perm is not None:
        return InspectCheckItem(
            layer="L1",
            code="counts_consistency",
            status="fail",
            title="元数据与数据行数一致性",
            detail=data_perm,
        )
    if not episodes or not data_files:
        return InspectCheckItem(
            layer="L1",
            code="counts_consistency",
            status="fail",
            title="元数据与数据行数一致性",
            detail=f"episode 元数据条数={len(episodes)}，data parquet 文件数={len(data_files)}",
        )
    ep_count = len(episodes)
    try:
        ep_frames = 0
        for ep in episodes:
            length_val = _coerce_strict_int(ep["length"])
            if length_val < 0:
                raise ValueError("episode length 不能为负数")
            ep_frames += length_val
    except (KeyError, TypeError, ValueError, OverflowError) as error:
        return InspectCheckItem(
            layer="L1",
            code="counts_consistency",
            status="fail",
            title="元数据与数据行数一致性",
            detail=_sanitize_utf8(f"episode 元数据缺少合法 length 字段：{error}"),
        )
    if not deep and len(data_files) > _FAST_PARQUET_SAMPLE_THRESHOLD:
        directory, payload = fast_sample_ctx if fast_sample_ctx is not None else (None, None)
        return _sample_parquet_counts_check(
            shallow,
            episodes,
            ep_frames,
            data_files,
            directory=directory,
            payload=payload,
            checkpoint=checkpoint,
        )
    parquet_rows, footer_error = _count_parquet_rows(data_files, checkpoint=checkpoint)
    if footer_error is not None:
        return InspectCheckItem(
            layer="L1",
            code="counts_consistency",
            status="fail",
            title="元数据与数据行数一致性",
            detail=footer_error,
        )
    if (
        shallow.total_episodes is None
        or shallow.total_frames is None
        or ep_count != shallow.total_episodes
        or ep_frames != shallow.total_frames
        or parquet_rows != shallow.total_frames
    ):
        return InspectCheckItem(
            layer="L1",
            code="counts_consistency",
            status="fail",
            title="元数据与数据行数一致性",
            detail=(
                f"计数不一致：episodes={ep_count}/{shallow.total_episodes}，"
                f"episode长度和={ep_frames}，parquet总行数={parquet_rows}，"
                f"info声明帧数={shallow.total_frames}"
            ),
            evidence={
                "actual_episodes": ep_count,
                "declared_episodes": shallow.total_episodes,
                "episode_frames_sum": ep_frames,
                "parquet_rows": parquet_rows,
                "declared_frames": shallow.total_frames,
            },
        )
    return InspectCheckItem(
        layer="L1",
        code="counts_consistency",
        status="pass",
        title="元数据与数据行数一致性",
        detail=f"共 {ep_count} 集、{parquet_rows} 帧，info/episodes/parquet 三方一致",
    )


def _partition_videos_by_camera(
    videos_dir: Path,
    all_video_files: Sequence[Path],
    video_cameras: Sequence[CameraInfo],
) -> dict[str, set[Path]]:
    """按路径分量将磁盘视频归属到各相机键，兼容 v2 (chunk-*/<video_key>/) 与 v3 (<video_key>/chunk-*/)。"""
    cam_keys = {cam.key for cam in video_cameras}
    actual_by_cam: dict[str, set[Path]] = {cam.key: set() for cam in video_cameras}
    for vpath in all_video_files:
        try:
            rel_parts = vpath.relative_to(videos_dir).parts
        except ValueError:
            continue
        for part in rel_parts:
            if part in cam_keys:
                actual_by_cam[part].add(vpath)
                break
    return actual_by_cam


def _collect_data_parquet_symmetry_issues(
    directory: Path,
    payload: dict[str, object],
    normalized_version: str | None,
    episodes: Sequence[dict[str, Any]],
    all_data_files: Sequence[Path],
) -> list[str]:
    """核对 episodes 期望引用的 data parquet 与磁盘实际分片集合是否一致。"""
    expected_data_paths: set[Path] = set()
    for ep in episodes:
        resolved_data = _resolve_episode_data_path(directory, payload, normalized_version, ep)
        if resolved_data is None:
            return []
        expected_data_paths.add(resolved_data)
    actual_data_set = set(all_data_files)
    issues: list[str] = []
    missing_pq = sorted(expected_data_paths - actual_data_set)
    orphan_pq = sorted(actual_data_set - expected_data_paths)
    if missing_pq:
        issues.append(
            f"data 缺少 {len(missing_pq)} 个 parquet 分片"
            f"（首个：{_relative_posix_label(directory, missing_pq[0])}）"
        )
    if orphan_pq:
        issues.append(
            f"data 多出 {len(orphan_pq)} 个孤儿 parquet 分片"
            f"（首个：{_relative_posix_label(directory, orphan_pq[0])}）"
        )
    return issues


@dataclass(frozen=True)
class _VideoSymmetryContext:
    """单数据集 Parquet 与视频对称性核验共享上下文。"""

    directory: Path
    payload: dict[str, object]
    normalized_version: str | None
    episodes: Sequence[dict[str, Any]]
    parquet_count: int
    truncated: bool


def _check_single_camera_video_symmetry(
    cam: CameraInfo,
    ctx: _VideoSymmetryContext,
    actual_vids: set[Path],
    *,
    checkpoint: Callable[[], None],
) -> tuple[dict[str, JsonValue], list[str]]:
    """核对单路相机的期望视频集合与磁盘实际视频文件，返回证据字典与不对称问题列表。"""
    expected_vids: set[Path] = set()
    vid_resolvable = True
    for ep in ctx.episodes:
        resolved_vid = _resolve_episode_video_path(
            ctx.directory, ctx.payload, ctx.normalized_version, cam.key, ep
        )
        if resolved_vid is None:
            vid_resolvable = False
            break
        expected_vids.add(resolved_vid)

    missing_vids: list[Path] = []
    orphan_vids: list[Path] = []
    if vid_resolvable:
        if ctx.truncated:
            # 仅在超出超大枚举上限时，对期望视频路径退化做 O(1) 存在性检查，不误报截断缺失。
            for idx_v, expected_path in enumerate(sorted(expected_vids), start=1):
                if idx_v % _CHECKPOINT_STRIDE == 0:
                    checkpoint()
                if not expected_path.is_file():
                    missing_vids.append(expected_path)
                    if len(missing_vids) >= 10:
                        break
        else:
            missing_vids = sorted(expected_vids - actual_vids)
            orphan_vids = sorted(actual_vids - expected_vids)

    cam_stat: dict[str, JsonValue] = {
        "expected_videos": len(expected_vids) if vid_resolvable else None,
        "actual_videos": len(actual_vids),
        "parquet_files": ctx.parquet_count,
        "missing_count": len(missing_vids),
        "orphan_count": len(orphan_vids),
    }
    issues: list[str] = []
    if missing_vids:
        cam_stat["missing_samples"] = cast(
            JsonValue, [_relative_posix_label(ctx.directory, p) for p in missing_vids[:5]]
        )
        issues.append(
            f"{cam.key} 缺少 {len(missing_vids)} 个视频文件"
            f"（期望 {len(expected_vids)}，实有 {len(actual_vids)}，"
            f"parquet={ctx.parquet_count}，首个缺失：{_relative_posix_label(ctx.directory, missing_vids[0])}）"
        )
    if orphan_vids:
        cam_stat["orphan_samples"] = cast(
            JsonValue, [_relative_posix_label(ctx.directory, p) for p in orphan_vids[:5]]
        )
        issues.append(
            f"{cam.key} 多出 {len(orphan_vids)} 个孤儿视频文件"
            f"（期望 {len(expected_vids)}，实有 {len(actual_vids)}，"
            f"首个孤儿：{_relative_posix_label(ctx.directory, orphan_vids[0])}）"
        )
    is_v3 = ctx.normalized_version is not None and ctx.normalized_version.startswith("3.")
    if not is_v3 and not ctx.truncated and len(actual_vids) != ctx.parquet_count and not issues:
        issues.append(
            f"{cam.key} 视频文件数（{len(actual_vids)}）与 data parquet 文件数（{ctx.parquet_count}）不对称"
        )
    return cam_stat, issues


def _build_parquet_video_symmetry_l1_check(
    directory: Path,
    payload: dict[str, object],
    shallow: LeRobotShallowInfo,
    episodes: Sequence[dict[str, Any]],
    all_data_files: Sequence[Path],
    *,
    checkpoint: Callable[[], None] = lambda: None,
) -> InspectCheckItem:
    """L1：核验 Parquet 分片与各相机视频文件集合/集数对称性，快速抓出孤儿缺失（如 10,040 parquet vs 10,039 mp4）。"""
    title = "Parquet 与视频集数/文件对称性"
    video_cameras = [cam for cam in shallow.cameras if cam.dtype == "video"]
    if not video_cameras:
        return InspectCheckItem(
            layer="L1",
            code="parquet_video_symmetry",
            status="skipped",
            title=title,
            detail="数据集不含外部 video 特征，跳过 Parquet 与视频对称性核验",
        )
    if not episodes or not all_data_files:
        return InspectCheckItem(
            layer="L1",
            code="parquet_video_symmetry",
            status="skipped",
            title=title,
            detail="缺少 episode 元数据或 data parquet，跳过 Parquet 与视频对称性核验",
        )
    try:
        videos_dir = _safe_subpath(directory, "videos")
    except ValueError as error:
        return InspectCheckItem(
            layer="L1",
            code="parquet_video_symmetry",
            status="fail",
            title=title,
            detail=_sanitize_utf8(str(error)),
        )
    all_video_files, video_perm, truncated = _find_files_by_suffixes(
        videos_dir,
        _VIDEO_FILE_SUFFIXES,
        max_entries=_MAX_VIDEO_SYMMETRY_SCAN_ENTRIES,
        checkpoint=checkpoint,
    )
    if video_perm is not None:
        return InspectCheckItem(
            layer="L1",
            code="parquet_video_symmetry",
            status="fail",
            title=title,
            detail=video_perm,
        )

    actual_by_cam = _partition_videos_by_camera(videos_dir, all_video_files, video_cameras)
    issues = _collect_data_parquet_symmetry_issues(
        directory, payload, shallow.normalized_version, episodes, all_data_files
    )
    evidence_cameras: dict[str, JsonValue] = {}
    symmetry_ctx = _VideoSymmetryContext(
        directory=directory,
        payload=payload,
        normalized_version=shallow.normalized_version,
        episodes=episodes,
        parquet_count=len(all_data_files),
        truncated=truncated,
    )
    for cam in video_cameras:
        checkpoint()
        cam_stat, cam_issues = _check_single_camera_video_symmetry(
            cam,
            symmetry_ctx,
            actual_by_cam[cam.key],
            checkpoint=checkpoint,
        )
        evidence_cameras[cam.key] = cam_stat
        issues.extend(cam_issues)

    if issues:
        return InspectCheckItem(
            layer="L1",
            code="parquet_video_symmetry",
            status="fail",
            title=title,
            detail=f"检测到 {len(issues)} 处 Parquet/视频不对称；首个：{issues[0]}",
            evidence={
                "parquet_files": len(all_data_files),
                "cameras": evidence_cameras,
                "issues": cast(JsonValue, issues[:10]),
            },
        )
    return InspectCheckItem(
        layer="L1",
        code="parquet_video_symmetry",
        status="pass",
        title=title,
        detail=(
            f"data 共 {len(all_data_files)} 个 parquet 分片，{len(video_cameras)} 路相机视频文件与元数据完全对称"
        ),
        evidence={
            "parquet_files": len(all_data_files),
            "cameras": evidence_cameras,
        },
    )


def _relative_posix_label(directory: Path, path: Path) -> str:
    """将子集内文件路径格式化为相对 POSIX 路径，绝不泄露宿主机绝对前缀并转义孤立代理。"""
    try:
        return _sanitize_utf8(path.relative_to(directory).as_posix())
    except ValueError:
        return _sanitize_utf8(path.name)


def _build_scalar_list_l1_check(
    directory: Path,
    spec: SubsetInspectSpec,
    scalar_columns: Sequence[str],
    data_stats: _DataScanStats | None,
) -> InspectCheckItem:
    """构建 L1 标量列非列表类型检查项（复用 _scan_parquet_content 已打开的 Arrow schema）。"""
    title = "标量列非列表类型规范"
    if not spec.require_scalar_columns_unwrapped:
        return InspectCheckItem(
            layer="L1",
            code="l1_scalar_column_list_type",
            status="skipped",
            title=title,
            detail="未启用标量列非列表类型检查（require_scalar_columns_unwrapped=False）",
        )
    if data_stats is None or data_stats.scalar_files_checked == 0:
        return InspectCheckItem(
            layer="L1",
            code="l1_scalar_column_list_type",
            status="skipped",
            title=title,
            detail="缺少已打开的 data parquet 分片，跳过标量列 Arrow 类型检查",
        )
    if data_stats.scalar_list_violations:
        violations_payload: list[JsonValue] = [
            {
                "file": _relative_posix_label(directory, file_path),
                "column": col_name,
                "arrow_type": arrow_type,
            }
            for file_path, col_name, arrow_type in data_stats.scalar_list_violations
        ]
        first_path, first_col, first_type = data_stats.scalar_list_violations[0]
        first_rel = _relative_posix_label(directory, first_path)
        return InspectCheckItem(
            layer="L1",
            code="l1_scalar_column_list_type",
            status="fail",
            title=title,
            detail=(
                f"发现 {data_stats.scalar_list_violation_total} 处 shape=[1] 标量列以 Arrow 列表类型存储"
                f"（首个：{first_col}={first_type} @ {first_rel}）；"
                "请运行工具 lerobot_lingbot_adapters fix-scalar 解包修复"
            ),
            evidence={
                "violations": violations_payload,
                "violation_count": data_stats.scalar_list_violation_total,
                "checked_files": data_stats.scalar_files_checked,
                "recommended_tool_id": "lerobot_lingbot_adapters",
                "recommended_mode": "fix_scalar",
            },
        )
    return InspectCheckItem(
        layer="L1",
        code="l1_scalar_column_list_type",
        status="pass",
        title=title,
        detail=(
            f"已校验 {data_stats.scalar_files_checked} 个数据分片，{len(scalar_columns)} 个 "
            "shape=[1] 标量列均未以列表类型存储"
            if scalar_columns
            else f"已校验 {data_stats.scalar_files_checked} 个数据分片，无待检 shape=[1] 标量列"
        ),
        evidence={
            "checked_files": data_stats.scalar_files_checked,
            "checked_columns": cast(JsonValue, list(scalar_columns)),
        },
    )


def _build_v3_tasks_index_l1_check(
    shallow: LeRobotShallowInfo,
    spec: SubsetInspectSpec,
    v3_index_info: _V3TasksIndexInfo | None,
    tasks_err: str | None,
) -> InspectCheckItem:
    """构建 L1 v3.x meta/tasks.parquet 字符串索引规范检查项。"""
    title = "v3.x tasks.parquet 字符串索引规范"
    if not spec.require_v3_tasks_string_index:
        return InspectCheckItem(
            layer="L1",
            code="l1_v3_tasks_parquet_index",
            status="skipped",
            title=title,
            detail="未启用 v3.x tasks.parquet 字符串索引检查（require_v3_tasks_string_index=False）",
        )
    if shallow.normalized_version is None or not shallow.normalized_version.startswith("3."):
        return InspectCheckItem(
            layer="L1",
            code="l1_v3_tasks_parquet_index",
            status="skipped",
            title=title,
            detail=f"当前版本为 {shallow.codebase_version or '未知'}（非 v3.x），不适用 tasks.parquet 索引检查",
        )
    if v3_index_info is None:
        return InspectCheckItem(
            layer="L1",
            code="l1_v3_tasks_parquet_index",
            status="fail",
            title=title,
            detail=(
                f"未能读取 meta/tasks.parquet schema（{tasks_err or '未知错误'}）；"
                "请检查文件或运行工具 lerobot_lingbot_adapters rw-rl 修复"
            ),
            evidence={
                "index_columns": [],
                "column_names": [],
                "has_pandas_metadata": False,
                "recommended_tool_id": "lerobot_lingbot_adapters",
                "recommended_mode": "rw_rl",
            },
        )
    if v3_index_info.is_string_index:
        return InspectCheckItem(
            layer="L1",
            code="l1_v3_tasks_parquet_index",
            status="pass",
            title=title,
            detail=v3_index_info.detail_reason,
            evidence={
                "index_columns": v3_index_info.index_columns,
                "column_names": cast(JsonValue, v3_index_info.column_names),
                "has_pandas_metadata": v3_index_info.has_pandas_metadata,
            },
        )
    return InspectCheckItem(
        layer="L1",
        code="l1_v3_tasks_parquet_index",
        status="fail",
        title=title,
        detail=(
            f"{v3_index_info.detail_reason}；请运行工具 lerobot_lingbot_adapters rw-rl 重写规范字符串索引"
        ),
        evidence={
            "index_columns": v3_index_info.index_columns,
            "column_names": cast(JsonValue, v3_index_info.column_names),
            "has_pandas_metadata": v3_index_info.has_pandas_metadata,
            "recommended_tool_id": "lerobot_lingbot_adapters",
            "recommended_mode": "rw_rl",
        },
    )


def _select_target_data_files(
    directory: Path,
    payload: dict[str, object],
    normalized_version: str | None,
    episodes: Sequence[dict[str, Any]],
    selected_set: set[int],
    all_data_files: Sequence[Path],
    *,
    deep: bool,
) -> list[Path]:
    """快速模式优先只打开抽样 episode 命中的 parquet，减少大规模数据集 I/O。"""
    if deep:
        return list(all_data_files)
    resolved_files: list[Path] = []
    seen: set[Path] = set()
    for ep in episodes:
        ep_idx = _try_ep_index(ep)
        if ep_idx is None or ep_idx not in selected_set:
            continue
        candidate = _resolve_episode_data_path(directory, payload, normalized_version, ep)
        if candidate is not None and candidate.is_file() and candidate not in seen:
            seen.add(candidate)
            resolved_files.append(candidate)
    return resolved_files if resolved_files else list(all_data_files)


def inspect_lerobot_subset(
    directory: Path,
    spec: SubsetInspectSpec,
    *,
    deep: bool = False,
    ffprobe_bin: str = "ffprobe",
    checkpoint: Callable[[], None] = lambda: None,
) -> SubsetInspectResult:
    """对单个 LeRobot 数据集子集执行三层只读准入检测（L1 硬门槛 / L2 软探测 / L3 证据包）。

    快速模式（deep=False）默认抽样首/中/末 sample_episodes 个 episode 进行数值与视频检查，
    并对大分片集（>64 个 parquet）均匀抽检 32 个分片 footer；深度模式（deep=True）全量扫描。
    全程只读且不跟随软链接。
    """
    checkpoint()
    shallow, payload = _inspect_shallow_with_payload(
        directory, max_meta_bytes=spec.max_meta_bytes, checkpoint=checkpoint
    )
    l1_checks = _build_static_l1_checks(shallow, spec)
    l2_checks: list[InspectCheckItem] = [
        _check_incomplete_artifacts(directory, deep=deep, checkpoint=checkpoint),
        _check_stats_validity(directory, spec.max_meta_bytes),
    ]

    # 若 meta/info.json 不可读或严重缺失，无法继续流式解析，安全收口返回 L1 不通过结果。
    if payload is None or not shallow.is_complete:
        l1_checks.extend(
            (
                InspectCheckItem(
                    layer="L1",
                    code="counts_consistency",
                    status="skipped",
                    title="元数据与数据行数一致性",
                    detail="核心元数据不完整或不可读，跳过计数核对",
                ),
                InspectCheckItem(
                    layer="L1",
                    code="tasks_valid",
                    status="skipped",
                    title="任务表非空与 task_index 有效性",
                    detail="核心元数据不完整或不可读，跳过任务表核对",
                ),
                InspectCheckItem(
                    layer="L1",
                    code="l1_v3_tasks_parquet_index",
                    status="skipped",
                    title="v3.x tasks.parquet 字符串索引规范",
                    detail="核心元数据不完整或不可读，跳过 tasks.parquet 索引核对",
                ),
                InspectCheckItem(
                    layer="L1",
                    code="numeric_finite",
                    status="skipped",
                    title="状态与动作数值有限性（无 NaN/Inf）",
                    detail="核心元数据不完整或不可读，跳过数值检查",
                ),
                InspectCheckItem(
                    layer="L1",
                    code="l1_scalar_column_list_type",
                    status="skipped",
                    title="标量列非列表类型规范",
                    detail="核心元数据不完整或不可读，跳过标量列类型检查",
                ),
                InspectCheckItem(
                    layer="L1",
                    code="parquet_video_symmetry",
                    status="skipped",
                    title="Parquet 与视频集数/文件对称性",
                    detail="核心元数据不完整或不可读，跳过对称性核验",
                ),
                InspectCheckItem(
                    layer="L1",
                    code="video_probe",
                    status="skipped",
                    title="视频流可解性与零 B 帧检查",
                    detail="核心元数据不完整或不可读，跳过视频探测",
                ),
            )
        )
        return _finalize_result(
            directory,
            deep=deep,
            shallow=shallow,
            l1_checks=l1_checks,
            l2_checks=l2_checks,
            evidence=SubsetEvidencePackage(),
        )

    raw_features = payload.get("features")
    features = cast(dict[str, object], raw_features) if isinstance(raw_features, dict) else {}
    state_names = (
        _extract_feature_names(cast(dict[str, object], features["observation.state"]).get("names"))
        if isinstance(features.get("observation.state"), dict)
        else ()
    )
    action_names = (
        _extract_feature_names(cast(dict[str, object], features["action"]).get("names"))
        if isinstance(features.get("action"), dict)
        else ()
    )

    episodes, ep_err = _load_episodes_metadata(
        directory, shallow.normalized_version, spec.max_meta_bytes, checkpoint=checkpoint
    )
    data_dir = _safe_subpath(directory, "data")
    all_data_files, data_perm = _find_files_by_suffix(data_dir, ".parquet", checkpoint=checkpoint)
    l1_checks.append(
        _build_counts_l1_check(
            shallow,
            episodes,
            ep_err,
            all_data_files,
            data_perm,
            fast_sample_ctx=(directory, payload),
            deep=deep,
            checkpoint=checkpoint,
        )
    )

    tasks_map, empty_task_keys, tasks_err, v3_tasks_index = _load_tasks_metadata(
        directory, shallow.normalized_version, spec.max_meta_bytes, checkpoint=checkpoint
    )
    sample_tasks = tuple(
        text for _, text in sorted(tasks_map.items(), key=lambda pair: pair[0]) if text
    )[:_MAX_SAMPLE_TASKS]
    scalar_feature_cols = _extract_scalar_feature_columns(features)

    ep_indices = [ep_idx for ep in episodes if (ep_idx := _try_ep_index(ep)) is not None]
    selected_indices = _select_episode_indices(
        ep_indices, sample_count=spec.sample_episodes, deep=deep
    )
    selected_set = set(selected_indices)

    data_stats: _DataScanStats | None = None
    if (
        shallow.state_shape is not None
        and len(shallow.state_shape) == 1
        and shallow.action_shape is not None
        and len(shallow.action_shape) == 1
        and all_data_files
    ):
        target_files = _select_target_data_files(
            directory,
            payload,
            shallow.normalized_version,
            episodes,
            selected_set,
            all_data_files,
            deep=deep,
        )
        data_stats = _scan_parquet_content(
            target_files,
            selected_episodes=selected_set,
            deep=deep,
            dims=(shallow.state_shape[0], shallow.action_shape[0]),
            valid_task_indices=set(tasks_map),
            outlier_limit=spec.outlier_abs_warn,
            scalar_columns=scalar_feature_cols,
            checkpoint=checkpoint,
        )

    # L1：tasks 非空与 task_index 有效
    if tasks_err is not None:
        l1_checks.append(
            InspectCheckItem(
                layer="L1",
                code="tasks_valid",
                status="fail",
                title="任务表非空与 task_index 有效性",
                detail=tasks_err,
            )
        )
    elif not tasks_map or empty_task_keys:
        l1_checks.append(
            InspectCheckItem(
                layer="L1",
                code="tasks_valid",
                status="fail",
                title="任务表非空与 task_index 有效性",
                detail=(
                    "任务表为空"
                    if not tasks_map
                    else f"存在空白或非指令占位假任务文本（共 {len(empty_task_keys)} 条）：{', '.join(empty_task_keys[:10])}"
                ),
                evidence=(
                    {"invalid_task_entries": cast(JsonValue, empty_task_keys[:10])}
                    if empty_task_keys
                    else {}
                ),
            )
        )
    elif data_stats is not None and data_stats.invalid_task_indices:
        invalid_sorted = sorted(data_stats.invalid_task_indices)
        l1_checks.append(
            InspectCheckItem(
                layer="L1",
                code="tasks_valid",
                status="fail",
                title="任务表非空与 task_index 有效性",
                detail=f"数据中存在未在任务表登记的 task_index：{invalid_sorted[:10]}",
                evidence={"invalid_task_indices": cast(JsonValue, invalid_sorted[:10])},
            )
        )
    else:
        l1_checks.append(
            InspectCheckItem(
                layer="L1",
                code="tasks_valid",
                status="pass",
                title="任务表非空与 task_index 有效性",
                detail=f"共 {len(tasks_map)} 条有效任务指令，抽检 task_index 全部有效",
            )
        )

    # L1：v3.x tasks.parquet 字符串索引规范
    l1_checks.append(_build_v3_tasks_index_l1_check(shallow, spec, v3_tasks_index, tasks_err))

    # L1：数值有限性（无 NaN/Inf 且维度匹配）
    if data_stats is None:
        l1_checks.append(
            InspectCheckItem(
                layer="L1",
                code="numeric_finite",
                status="skipped",
                title="状态与动作数值有限性（无 NaN/Inf）",
                detail="缺少合法一维 observation.state/action 声明或 data parquet，跳过数值检查",
            )
        )
    elif data_stats.read_error is not None:
        l1_checks.append(
            InspectCheckItem(
                layer="L1",
                code="numeric_finite",
                status="fail",
                title="状态与动作数值有限性（无 NaN/Inf）",
                detail=data_stats.read_error,
            )
        )
    elif data_stats.non_finite_count > 0 or data_stats.shape_mismatch_count > 0:
        problems: list[str] = []
        if data_stats.non_finite_count > 0:
            problems.append(
                f"发现 {data_stats.non_finite_count} 处 NaN/Inf（首个：{data_stats.first_non_finite}）"
            )
        if data_stats.shape_mismatch_count > 0:
            problems.append(
                f"发现 {data_stats.shape_mismatch_count} 处维度不匹配（首个：{data_stats.first_shape_mismatch}）"
            )
        l1_checks.append(
            InspectCheckItem(
                layer="L1",
                code="numeric_finite",
                status="fail",
                title="状态与动作数值有限性（无 NaN/Inf）",
                detail="；".join(problems),
                evidence={
                    "sampled_frames": data_stats.sampled_frames,
                    "non_finite_count": data_stats.non_finite_count,
                    "shape_mismatch_count": data_stats.shape_mismatch_count,
                },
            )
        )
    else:
        l1_checks.append(
            InspectCheckItem(
                layer="L1",
                code="numeric_finite",
                status="pass",
                title="状态与动作数值有限性（无 NaN/Inf）",
                detail=f"流式抽检 {data_stats.sampled_frames} 帧，全部维度匹配且无 NaN/Inf",
                evidence={"sampled_frames": data_stats.sampled_frames},
            )
        )

    # L1：标量列非列表类型规范
    l1_checks.append(_build_scalar_list_l1_check(directory, spec, scalar_feature_cols, data_stats))

    # L1：Parquet 与视频集数/文件对称性（快速模式亦全量检出孤儿/缺失，如 10,040 parquet vs 10,039 mp4）
    l1_checks.append(
        _build_parquet_video_symmetry_l1_check(
            directory,
            payload,
            shallow,
            episodes,
            all_data_files,
            checkpoint=checkpoint,
        )
    )

    # L1：视频探测 + L3 视频详情
    video_check, video_evidence = _probe_videos(
        directory,
        payload,
        shallow,
        episodes,
        selected_set,
        spec=spec,
        ffprobe_bin=ffprobe_bin,
        checkpoint=checkpoint,
    )
    l1_checks.append(video_check)

    # L2：数值统计软探测 + 拓扑软探测
    if data_stats is not None and data_stats.read_error is None:
        l2_checks.extend(_build_numeric_l2_checks(data_stats, spec))
    l2_checks.extend(_build_topology_l2_checks(shallow, episodes, spec))

    state_ranges = (
        tuple(
            acc.to_summary(idx, state_names[idx] if idx < len(state_names) else None)
            for idx, acc in enumerate(data_stats.state_dims)
        )
        if data_stats is not None
        else ()
    )
    action_ranges = (
        tuple(
            acc.to_summary(idx, action_names[idx] if idx < len(action_names) else None)
            for idx, acc in enumerate(data_stats.action_dims)
        )
        if data_stats is not None
        else ()
    )
    evidence = SubsetEvidencePackage(
        state_names=state_names,
        action_names=action_names,
        state_dim_ranges=state_ranges,
        action_dim_ranges=action_ranges,
        video_keys=video_evidence,
        sample_tasks=sample_tasks,
        sampled_episode_indices=selected_indices,
        sampled_frame_count=data_stats.sampled_frames if data_stats is not None else 0,
    )
    return _finalize_result(
        directory,
        deep=deep,
        shallow=shallow,
        l1_checks=l1_checks,
        l2_checks=l2_checks,
        evidence=evidence,
    )


def _finalize_result(
    directory: Path,
    *,
    deep: bool,
    shallow: LeRobotShallowInfo,
    l1_checks: Sequence[InspectCheckItem],
    l2_checks: Sequence[InspectCheckItem],
    evidence: SubsetEvidencePackage,
) -> SubsetInspectResult:
    """按 L1 失败数与 L2 告警数汇总最终结论。"""
    l1_fails = sum(1 for item in l1_checks if item.status == "fail")
    l2_warns = sum(1 for item in l2_checks if item.status == "warn")
    verdict: Literal["pass", "warn", "fail"] = (
        "fail" if l1_fails > 0 else ("warn" if l2_warns > 0 else "pass")
    )
    return SubsetInspectResult(
        directory=_sanitize_utf8(str(directory)),
        deep=deep,
        verdict=verdict,
        shallow=shallow,
        l1_checks=tuple(l1_checks),
        l2_checks=tuple(l2_checks),
        evidence=evidence,
        l1_fail_count=l1_fails,
        l2_warn_count=l2_warns,
    )

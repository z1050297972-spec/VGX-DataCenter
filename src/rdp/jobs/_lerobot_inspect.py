"""扫描存储根时只读提取 LeRobot 浅层元数据，准入校验由独立工具执行。"""

import json
import math
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import cast

from pydantic import BaseModel, ConfigDict

from rdp.infra.fs_readonly import read_bytes_limited, scan_directory
from rdp.storage_access.reserved import is_staging_dir

# SQLite INTEGER 与常规索引安全边界，拒绝超大整数防溢出。
_MAX_SAFE_INT = 2**63 - 1
# 扫描残留文件与目录探测的条目硬上限，防止海量小文件目录拖垮扫描。
_MAX_SCAN_ENTRIES = 50_000
_MAX_SCAN_DEPTH = 6
# 每 16 项触发检查点，保证慢速 NFS 单目录缺少 READDIRPLUS 时脉冲间隔严格低于 JOB_CHECKPOINT_MAX_S(1s)。
_CHECKPOINT_STRIDE = 16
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


def _parse_finite_json_float(token: str) -> float:
    """解析 JSON 浮点字面量并拒绝溢出为 inf/nan 的数值（如 1e400）。"""
    value = float(token)
    if not math.isfinite(value):
        raise ValueError(f"包含超界非有限浮点数 {token}")
    return value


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
    max_entries: int | None = None,
    stop_after: int | None = None,
    checkpoint: Callable[[], None] = lambda: None,
) -> tuple[list[Path], str | None, bool]:
    """使用只读 scandir 有界流式遍历目录查找指定后缀集合的普通文件，不跟随软链接；保留截断与 I/O 错误信号。"""
    entry_limit = _MAX_SCAN_ENTRIES if max_entries is None else max_entries
    found: list[Path] = []
    visited = 0
    scan_error: str | None = None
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
                    if visited > entry_limit:
                        truncated = True
                        found.sort()
                        return found, scan_error, truncated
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
                                return found, scan_error, truncated
                    except PermissionError as error:
                        scan_error = scan_error or _sanitize_utf8(f"遍历 {child} 权限不足：{error}")
                    except OSError as error:
                        scan_error = scan_error or _sanitize_utf8(f"遍历 {child} 失败：{error}")
        except PermissionError as error:
            scan_error = scan_error or _sanitize_utf8(f"读取目录 {current} 权限不足：{error}")
        except FileNotFoundError:
            continue
        except OSError as error:
            scan_error = scan_error or _sanitize_utf8(f"读取目录 {current} 失败：{error}")
        for sub in sorted(subdirs, key=lambda item: item.name, reverse=True):
            stack.append((sub, depth + 1))
    found.sort()
    return found, scan_error, truncated


def _find_files_by_suffix(
    root: Path,
    suffix: str,
    *,
    max_depth: int = _MAX_SCAN_DEPTH,
    max_entries: int | None = None,
    stop_after: int | None = None,
    checkpoint: Callable[[], None] = lambda: None,
) -> tuple[list[Path], str | None, bool]:
    """使用只读 scandir 有界流式遍历目录查找指定后缀的普通文件，不丢弃截断与读取错误信号。"""
    return _find_files_by_suffixes(
        root,
        (suffix,),
        max_depth=max_depth,
        max_entries=max_entries,
        stop_after=stop_after,
        checkpoint=checkpoint,
    )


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
            files, dir_perm, dir_truncated = _find_files_by_suffix(
                target, ".parquet", stop_after=1, checkpoint=checkpoint
            )
            if dir_perm is not None:
                perm_error = perm_error or dir_perm
            if not files:
                missing.append(
                    f"{relative}/*.parquet(扫描截断)" if dir_truncated else f"{relative}/*.parquet"
                )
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


def _reject_json_constant(token: str) -> object:
    """拒绝 JSON 中的 NaN / Infinity 非标浮点常量。"""
    raise ValueError(f"包含非法浮点常量 {token}")

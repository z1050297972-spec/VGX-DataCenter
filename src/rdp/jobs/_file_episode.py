"""LeRobot v3 单条 Episode 同步查看适配器（领域层，零 lerobot/torch 依赖）。

复用查看器现有的安全文件描述符（O_NOFOLLOW/O_NOATIME）与 pyarrow 窄列流式读取：
- 从 meta/info.json 与 meta/episodes/**/*.parquet 定位指定 episode 的相机 MP4 片段区间与数据分片；
- 从单个数据 Parquet 仅投影 episode_index / frame_index / timestamp 与所选特征列，
  并通过保极值（min-max 分桶）下采样输出 <=600 点曲线，确保单帧跳变毛刺绝不被抽样漏掉。
"""

from __future__ import annotations

import json
import math
import os
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from importlib import import_module
from pathlib import PurePosixPath
from typing import BinaryIO, Protocol, cast

from pydantic import BaseModel, ConfigDict, Field

# 最小化元数据单文件体积上限（4 MiB），避免误读异常大文件拖慢 Web 请求。
_MAX_INFO_BYTES = 4 * 1024 * 1024
# meta/episodes 目录递归扫描上限，兼顾超大数据集同时防止目录爆炸。
_MAX_EPISODE_META_FILES = 512
# Parquet 窄列流式批大小。
_PARQUET_BATCH_ROWS = 4096
# 曲线返回点数硬上限：<=600 点兼顾前端 SVG 秒渲与保极值分桶精度。
MAX_CURVE_POINTS = 600
# 默认 v3 数据与视频相对路径模板（当 meta/info.json 省略时回退）。
_DEFAULT_V3_DATA_PATH = "data/chunk-{chunk_index:03d}/file-{file_index:03d}.parquet"
_DEFAULT_V3_VIDEO_PATH = "videos/{video_key}/chunk-{chunk_index:03d}/file-{file_index:03d}.mp4"
# 非可绘制数值特征的索引/时间戳元列。
_META_INDEX_COLUMNS = frozenset(
    {"episode_index", "frame_index", "index", "timestamp", "task_index"}
)
_V3_EPISODE_BASE_COLUMNS = frozenset(
    {
        "episode_index",
        "length",
        "data/chunk_index",
        "data/file_index",
        "tasks",
    }
)
_V3_EPISODE_VIDEO_SUFFIXES = (
    "/chunk_index",
    "/file_index",
    "/from_timestamp",
    "/to_timestamp",
)

_FROZEN = ConfigDict(frozen=True, extra="forbid")


class EpisodeQuery(BaseModel):
    """LeRobot v3 单条 episode 同步查看查询参数。"""

    model_config = _FROZEN

    link_name: str = Field(min_length=1, max_length=255)
    path: str = Field(default="", max_length=4096)
    episode_index: int = Field(default=0, ge=0, le=10_000_000)
    feature_key: str | None = Field(default=None, max_length=128)
    dim_index: int = Field(default=0, ge=0, le=512)


class EpisodeCameraView(BaseModel):
    """单个相机视角在当前 episode 对应的视频相对路径与片段起止秒数。"""

    model_config = _FROZEN

    key: str
    video_path: str
    from_timestamp: float
    to_timestamp: float


class EpisodeFeatureOption(BaseModel):
    """数据分片中可供绘制曲线的一个数值特征列及其维度元数据。"""

    model_config = _FROZEN

    key: str
    dim_count: int = Field(ge=1)
    names: tuple[str, ...] = ()


class EpisodeCurvePoint(BaseModel):
    """同步轨迹曲线上的单个采样点（时间相对本集起点，单位秒）。"""

    model_config = _FROZEN

    t_s: float
    frame_index: int
    value: float | None


class EpisodeInspectView(BaseModel):
    """单条 LeRobot v3 episode 的同步相机切片与所选状态/动作维度曲线视图。"""

    model_config = _FROZEN

    codebase_version: str
    fps: float
    total_episodes: int
    episode_index: int
    length: int
    duration_s: float
    task_text: str | None = None
    data_path: str
    cameras: tuple[EpisodeCameraView, ...]
    features: tuple[EpisodeFeatureOption, ...]
    selected_feature: str | None = None
    selected_dim: int = 0
    points: tuple[EpisodeCurvePoint, ...] = ()
    min_value: float | None = None
    max_value: float | None = None
    non_finite_count: int = 0


class _ArrowField(Protocol):
    name: str
    type: object


class _ArrowSchema(Protocol):
    names: Sequence[str]

    def __iter__(self) -> Iterator[_ArrowField]: ...


class _ArrowBatch(Protocol):
    num_rows: int

    def to_pylist(self) -> list[dict[str, object]]: ...


class _ParquetFile(Protocol):
    schema_arrow: _ArrowSchema

    def iter_batches(
        self, *, batch_size: int, columns: Sequence[str] | None = None
    ) -> Iterator[_ArrowBatch]: ...


class _ParquetModule(Protocol):
    def ParquetFile(self, source: BinaryIO) -> _ParquetFile:  # noqa: N802 # 理由：匹配 pyarrow 公开接口。
        ...


class _ArrowTypes(Protocol):
    def is_floating(self, arrow_type: object) -> bool: ...
    def is_integer(self, arrow_type: object) -> bool: ...
    def is_boolean(self, arrow_type: object) -> bool: ...
    def is_fixed_size_list(self, arrow_type: object) -> bool: ...
    def is_list(self, arrow_type: object) -> bool: ...
    def is_large_list(self, arrow_type: object) -> bool: ...


class _PyArrowModule(Protocol):
    types: _ArrowTypes


OpenRelFn = Callable[[str], int]
ListDirRelFn = Callable[[str], tuple[tuple[str, bool], ...]]


def inspect_episode(
    open_rel: OpenRelFn,
    list_dir_rel: ListDirRelFn,
    base_rel: str,
    *,
    episode_index: int,
    feature_key: str | None,
    dim_index: int,
    checkpoint: Callable[[], None],
) -> EpisodeInspectView:
    """只读解析单条 LeRobot v3 episode 的视频片段与所选特征曲线，不缓存、不写盘。"""
    checkpoint()
    info = _read_info_json(open_rel, base_rel)
    codebase_version = _require_v3_version(info)
    fps = _extract_positive_float(info.get("fps"), default=30.0)
    total_episodes = _extract_nonneg_int(info.get("total_episodes"), default=0)
    raw_features = info.get("features")
    features_meta = cast(dict[str, object], raw_features) if isinstance(raw_features, dict) else {}

    ep_files = _collect_episode_parquet_files(list_dir_rel, base_rel, checkpoint)
    if not ep_files:
        raise ValueError("未找到 LeRobot v3 的 meta/episodes/*.parquet 元数据分片")
    episode_row = _find_episode_row(open_rel, ep_files, episode_index, checkpoint)
    if episode_row is None:
        hint = f"（总集数：{total_episodes}）" if total_episodes > 0 else ""
        raise ValueError(f"未找到编号为 {episode_index} 的 episode{hint}")

    length = _extract_nonneg_int(episode_row.get("length"), default=0)
    fallback_duration = length / fps if length > 0 and fps > 0 else 0.0
    data_rel = _resolve_data_rel_path(base_rel, info, episode_row)
    cameras = _resolve_cameras(base_rel, info, features_meta, episode_row, fallback_duration)
    task_text = _extract_episode_task_text(episode_row)

    curve = _read_episode_curve(
        open_rel,
        data_rel,
        features_meta=features_meta,
        episode_index=episode_index,
        requested_feature=feature_key,
        requested_dim=dim_index,
        fps=fps,
        checkpoint=checkpoint,
    )
    actual_length = curve.frame_count if curve.frame_count > 0 else length
    duration_s = _resolve_duration_s(curve.duration_s, cameras, actual_length, fps)
    return EpisodeInspectView(
        codebase_version=codebase_version,
        fps=fps,
        total_episodes=max(total_episodes, episode_index + 1),
        episode_index=episode_index,
        length=actual_length,
        duration_s=duration_s,
        task_text=task_text,
        data_path=data_rel,
        cameras=cameras,
        features=curve.features,
        selected_feature=curve.selected_feature,
        selected_dim=curve.selected_dim,
        points=curve.points,
        min_value=curve.min_value,
        max_value=curve.max_value,
        non_finite_count=curve.non_finite_count,
    )


def _join_rel(base_rel: str, sub_rel: str) -> str:
    """安全拼接基于链接目标的 POSIX 相对路径并拒绝越界分量。"""
    clean_sub = sub_rel.strip().lstrip("/")
    if not clean_sub or ".." in PurePosixPath(clean_sub).parts or "\x00" in clean_sub:
        raise ValueError("LeRobot 元数据中的相对路径非法")
    clean_base = base_rel.strip().strip("/")
    return f"{clean_base}/{clean_sub}" if clean_base else clean_sub


def _read_info_json(open_rel: OpenRelFn, base_rel: str) -> dict[str, object]:
    """读取并解析 meta/info.json。"""
    info_rel = _join_rel(base_rel, "meta/info.json")
    fd = open_rel(info_rel)
    with os.fdopen(fd, "rb") as stream:
        raw = stream.read(_MAX_INFO_BYTES + 1)
    if len(raw) > _MAX_INFO_BYTES:
        raise ValueError("meta/info.json 体积超过 4 MiB 上限")
    try:
        parsed: object = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ValueError(f"meta/info.json 解析失败：{error}") from error
    if not isinstance(parsed, dict):
        raise ValueError("meta/info.json 根节点不是 JSON 对象")
    return cast(dict[str, object], parsed)


def _require_v3_version(info: dict[str, object]) -> str:
    """确认数据集为 LeRobot v3.x 格式，非 v3 明确提示不支持。"""
    raw = info.get("codebase_version")
    version = raw.strip() if isinstance(raw, str) else ""
    normalized = version.removeprefix("v").removeprefix("V")
    if not normalized.startswith("3."):
        shown = version or "未知"
        raise ValueError(f"最小化 Episode 同步查看仅支持 LeRobot v3 数据集（当前版本：{shown}）")
    return version


def _collect_episode_parquet_files(
    list_dir_rel: ListDirRelFn, base_rel: str, checkpoint: Callable[[], None]
) -> tuple[str, ...]:
    """在 meta/episodes 下按两层有界遍历收集全部 .parquet 文件路径。"""
    root_rel = _join_rel(base_rel, "meta/episodes")
    found: list[str] = []
    queue: list[tuple[str, int]] = [(root_rel, 0)]
    while queue and len(found) < _MAX_EPISODE_META_FILES:
        checkpoint()
        current_dir, depth = queue.pop(0)
        for name, is_dir in list_dir_rel(current_dir):
            child = f"{current_dir}/{name}"
            if is_dir:
                if depth < 2:
                    queue.append((child, depth + 1))
            elif name.endswith(".parquet"):
                found.append(child)
                if len(found) >= _MAX_EPISODE_META_FILES:
                    break
    return tuple(sorted(found))


def _select_episode_meta_columns(names: Sequence[str]) -> list[str]:
    """窄列投影 v3 meta/episodes parquet，跳过巨型每集 stats 列。"""
    return [
        name
        for name in names
        if name in _V3_EPISODE_BASE_COLUMNS
        or (name.startswith("videos/") and name.endswith(_V3_EPISODE_VIDEO_SUFFIXES))
    ]


def _find_episode_row(
    open_rel: OpenRelFn,
    ep_files: tuple[str, ...],
    episode_index: int,
    checkpoint: Callable[[], None],
) -> dict[str, object] | None:
    """流式扫描 meta/episodes 分片并在命中目标 episode_index 时立即早退。"""
    parquet = cast(_ParquetModule, cast(object, import_module("pyarrow.parquet")))
    for rel_path in ep_files:
        checkpoint()
        fd = open_rel(rel_path)
        with os.fdopen(fd, "rb") as stream:
            pf = parquet.ParquetFile(stream)
            projected = _select_episode_meta_columns(pf.schema_arrow.names)
            for batch in pf.iter_batches(
                batch_size=_PARQUET_BATCH_ROWS,
                columns=projected if projected else None,
            ):
                checkpoint()
                for row in batch.to_pylist():
                    if _coerce_int(row.get("episode_index")) == episode_index:
                        return row
    return None


def _resolve_data_rel_path(
    base_rel: str, info: dict[str, object], episode: dict[str, object]
) -> str:
    """按 data_path 模板解析单个 episode 所属的数据分片相对路径。"""
    raw_tpl = info.get("data_path")
    template = raw_tpl if isinstance(raw_tpl, str) and raw_tpl else _DEFAULT_V3_DATA_PATH
    chunks_size = _extract_nonneg_int(info.get("chunks_size"), default=1000) or 1000
    ep_idx = _coerce_int(episode.get("episode_index"))
    chunk_idx = _coerce_int(episode.get("data/chunk_index"))
    file_idx = _coerce_int(episode.get("data/file_index"))
    if ep_idx is None:
        raise ValueError("episode 元数据缺少 episode_index")
    values: dict[str, int] = {
        "episode_index": ep_idx,
        "episode_chunk": ep_idx // chunks_size,
        "chunk_index": chunk_idx if chunk_idx is not None else ep_idx // chunks_size,
        "file_index": file_idx if file_idx is not None else 0,
    }
    try:
        rendered = template.format_map(values)
    except (KeyError, ValueError) as error:
        raise ValueError(f"无法解析 data_path 模板：{error}") from error
    return _join_rel(base_rel, rendered)


def _resolve_cameras(
    base_rel: str,
    info: dict[str, object],
    features_meta: dict[str, object],
    episode: dict[str, object],
    fallback_duration_s: float,
) -> tuple[EpisodeCameraView, ...]:
    """解析全部 dtype=video 相机视角在本集的 MP4 相对路径及起止秒数。"""
    raw_tpl = info.get("video_path")
    template = raw_tpl if isinstance(raw_tpl, str) and raw_tpl else _DEFAULT_V3_VIDEO_PATH
    chunks_size = _extract_nonneg_int(info.get("chunks_size"), default=1000) or 1000
    ep_idx = _coerce_int(episode.get("episode_index")) or 0

    cameras: list[EpisodeCameraView] = []
    for key, raw_spec in features_meta.items():
        if not isinstance(raw_spec, dict):
            continue
        spec = cast(dict[str, object], raw_spec)
        if spec.get("dtype") != "video":
            continue
        chunk_idx = _coerce_int(episode.get(f"videos/{key}/chunk_index"))
        file_idx = _coerce_int(episode.get(f"videos/{key}/file_index"))
        if chunk_idx is None or file_idx is None:
            continue
        values: dict[str, int | str] = {
            "video_key": key,
            "episode_index": ep_idx,
            "episode_chunk": ep_idx // chunks_size,
            "chunk_index": chunk_idx,
            "file_index": file_idx,
        }
        try:
            rendered = template.format_map(values)
            video_rel = _join_rel(base_rel, rendered)
        except (KeyError, ValueError):
            continue
        from_ts = _coerce_finite_float(episode.get(f"videos/{key}/from_timestamp"))
        to_ts = _coerce_finite_float(episode.get(f"videos/{key}/to_timestamp"))
        start_s = max(0.0, from_ts) if from_ts is not None else 0.0
        end_s = (
            max(start_s, to_ts)
            if to_ts is not None
            else max(start_s, start_s + fallback_duration_s)
        )
        cameras.append(
            EpisodeCameraView(
                key=key,
                video_path=video_rel,
                from_timestamp=start_s,
                to_timestamp=end_s,
            )
        )
    return tuple(cameras)


def _extract_episode_task_text(episode: dict[str, object]) -> str | None:
    """从 meta/episodes 行的 tasks 列提取首条非空任务说明文本。"""
    raw = episode.get("tasks")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    if isinstance(raw, list):
        texts = [
            item.strip()
            for item in cast(list[object], raw)
            if isinstance(item, str) and item.strip()
        ]
        if texts:
            return " / ".join(texts[:3])
    return None


@dataclass(frozen=True)
class _CurveResult:
    """单集数值曲线读取聚合结果。"""

    features: tuple[EpisodeFeatureOption, ...]
    selected_feature: str | None
    selected_dim: int
    points: tuple[EpisodeCurvePoint, ...]
    frame_count: int
    duration_s: float
    min_value: float | None
    max_value: float | None
    non_finite_count: int


def _read_episode_curve(
    open_rel: OpenRelFn,
    data_rel: str,
    *,
    features_meta: dict[str, object],
    episode_index: int,
    requested_feature: str | None,
    requested_dim: int,
    fps: float,
    checkpoint: Callable[[], None],
) -> _CurveResult:
    """从数据分片 Parquet 仅读取目标 episode 的时间轴与所选单维轨迹并执行保极值下采样。"""
    pa = cast(_PyArrowModule, cast(object, import_module("pyarrow")))
    parquet = cast(_ParquetModule, cast(object, import_module("pyarrow.parquet")))

    fd = open_rel(data_rel)
    with os.fdopen(fd, "rb") as stream:
        pf = parquet.ParquetFile(stream)
        schema_names = set(pf.schema_arrow.names)
        features = _discover_numeric_features(pf.schema_arrow, features_meta, pa)
        selected_opt = _pick_feature(features, requested_feature)
        if selected_opt is None:
            return _CurveResult(
                features=features,
                selected_feature=None,
                selected_dim=0,
                points=(),
                frame_count=0,
                duration_s=0.0,
                min_value=None,
                max_value=None,
                non_finite_count=0,
            )
        selected_dim = min(max(0, requested_dim), selected_opt.dim_count - 1)
        columns = [
            col
            for col in ("episode_index", "frame_index", "timestamp", selected_opt.key)
            if col in schema_names
        ]
        raw_points, min_val, max_val, non_finite = _extract_episode_points(
            pf,
            columns=columns,
            episode_index=episode_index,
            feature_key=selected_opt.key,
            dim_index=selected_dim,
            fps=fps,
            checkpoint=checkpoint,
        )
    duration_s = raw_points[-1].t_s if raw_points else 0.0
    sampled = _downsample_minmax(raw_points, MAX_CURVE_POINTS)
    return _CurveResult(
        features=features,
        selected_feature=selected_opt.key,
        selected_dim=selected_dim,
        points=sampled,
        frame_count=len(raw_points),
        duration_s=duration_s,
        min_value=min_val,
        max_value=max_val,
        non_finite_count=non_finite,
    )


def _discover_numeric_features(
    schema: _ArrowSchema,
    features_meta: dict[str, object],
    pa: _PyArrowModule,
) -> tuple[EpisodeFeatureOption, ...]:
    """扫描 Arrow schema 找出全部标量或一维数值向量列，附带 meta/info.json 中的维度名。"""
    options: list[EpisodeFeatureOption] = []
    for field in schema:
        if field.name in _META_INDEX_COLUMNS:
            continue
        dim_count = _numeric_dim_count(field.type, features_meta.get(field.name), pa)
        if dim_count is None:
            continue
        names = _extract_dim_names(features_meta.get(field.name))
        options.append(
            EpisodeFeatureOption(
                key=field.name,
                dim_count=max(dim_count, len(names)) if names else dim_count,
                names=names,
            )
        )
    return tuple(options)


def _numeric_dim_count(arrow_type: object, raw_meta: object, pa: _PyArrowModule) -> int | None:
    """判定列是否为可绘制数值标量/向量并返回维度数；非数值列返回 None。"""
    if (
        pa.types.is_floating(arrow_type)
        or pa.types.is_integer(arrow_type)
        or pa.types.is_boolean(arrow_type)
    ):
        return 1
    if (
        pa.types.is_fixed_size_list(arrow_type)
        or pa.types.is_list(arrow_type)
        or pa.types.is_large_list(arrow_type)
    ):
        value_type = getattr(arrow_type, "value_type", None)
        if value_type is None or not (
            pa.types.is_floating(value_type)
            or pa.types.is_integer(value_type)
            or pa.types.is_boolean(value_type)
        ):
            return None
        list_size = getattr(arrow_type, "list_size", None)
        if type(list_size) is int and list_size > 0:
            return list_size
        meta_dim = _extract_meta_shape_dim(raw_meta)
        return meta_dim if meta_dim is not None and meta_dim > 0 else 1
    return None


def _extract_meta_shape_dim(raw_meta: object) -> int | None:
    """从 meta/info.json features[key].shape 推导一维向量维数。"""
    if not isinstance(raw_meta, dict):
        return None
    shape = cast(dict[str, object], raw_meta).get("shape")
    if not isinstance(shape, list) or not shape:
        return None
    dims: list[int] = []
    for item in cast(list[object], shape):
        if type(item) is not int or item <= 0:
            return None
        dims.append(item)
    return math.prod(dims)


def _extract_dim_names(raw_meta: object) -> tuple[str, ...]:
    """从 meta/info.json features[key].names 安全提取各维度展示名称。"""
    if not isinstance(raw_meta, dict):
        return ()
    names = cast(dict[str, object], raw_meta).get("names")
    if isinstance(names, list):
        return tuple(
            str(item) for item in cast(list[object], names) if isinstance(item, (str, int))
        )
    if isinstance(names, dict):
        for value in cast(dict[str, object], names).values():
            if isinstance(value, list):
                return tuple(
                    str(item) for item in cast(list[object], value) if isinstance(item, (str, int))
                )
    return ()


def _pick_feature(
    features: tuple[EpisodeFeatureOption, ...], requested: str | None
) -> EpisodeFeatureOption | None:
    """按请求特征键选择，未指定时优先 action、其次 observation.state，再退回首个数值特征。"""
    if not features:
        return None
    if requested:
        matched = next((item for item in features if item.key == requested), None)
        if matched is not None:
            return matched
    for preferred in ("action", "observation.state"):
        matched = next((item for item in features if item.key == preferred), None)
        if matched is not None:
            return matched
    return features[0]


def _extract_episode_points(
    pf: _ParquetFile,
    *,
    columns: list[str],
    episode_index: int,
    feature_key: str,
    dim_index: int,
    fps: float,
    checkpoint: Callable[[], None],
) -> tuple[list[EpisodeCurvePoint], float | None, float | None, int]:
    """流式过滤指定 episode 行，提取相对时间戳、帧号与单维有限数值。"""
    points: list[EpisodeCurvePoint] = []
    first_ts: float | None = None
    min_val: float | None = None
    max_val: float | None = None
    non_finite = 0
    seen_target = False

    for batch in pf.iter_batches(batch_size=_PARQUET_BATCH_ROWS, columns=columns):
        checkpoint()
        for row in batch.to_pylist():
            ep_val = _coerce_int(row.get("episode_index"))
            if ep_val != episode_index:
                if seen_target:
                    return points, min_val, max_val, non_finite
                continue
            seen_target = True
            idx_in_ep = len(points)
            frame_idx = _coerce_int(row.get("frame_index"))
            resolved_frame = frame_idx if frame_idx is not None else idx_in_ep
            ts_val = _coerce_finite_float(row.get("timestamp"))
            if ts_val is not None:
                if first_ts is None:
                    first_ts = ts_val
                t_s = max(0.0, ts_val - first_ts)
            else:
                t_s = idx_in_ep / fps if fps > 0 else float(idx_in_ep)
            raw_val, is_non_finite = _extract_dim_value(row.get(feature_key), dim_index)
            if is_non_finite:
                non_finite += 1
            elif raw_val is not None:
                min_val = raw_val if min_val is None else min(min_val, raw_val)
                max_val = raw_val if max_val is None else max(max_val, raw_val)
            points.append(
                EpisodeCurvePoint(t_s=round(t_s, 6), frame_index=resolved_frame, value=raw_val)
            )
    return points, min_val, max_val, non_finite


def _extract_dim_value(raw: object, dim_index: int) -> tuple[float | None, bool]:
    """从标量或一维列表提取指定维浮点值；返回 (有限值或 None, 是否遇到 NaN/Inf)。"""
    target = raw
    if isinstance(raw, (list, tuple)):
        seq = cast(Sequence[object], raw)
        if dim_index >= len(seq):
            return None, False
        target = seq[dim_index]
    if isinstance(target, bool):
        return float(int(target)), False
    if isinstance(target, (int, float)):
        val = float(target)
        if math.isfinite(val):
            return val, False
        return None, True
    return None, False


def _downsample_minmax(
    points: list[EpisodeCurvePoint], max_points: int
) -> tuple[EpisodeCurvePoint, ...]:
    """保极值分桶下采样：保留首尾与每桶最小/最大点，避免单帧毛刺在长轨迹中被抽样漏掉。"""
    total = len(points)
    if total <= max_points:
        return tuple(points)
    bucket_count = max(1, (max_points - 2) // 2)
    interior = points[1:-1]
    sampled: list[EpisodeCurvePoint] = [points[0]]
    step = len(interior) / bucket_count
    for b in range(bucket_count):
        start = int(b * step)
        end = int((b + 1) * step) if b + 1 < bucket_count else len(interior)
        if start >= end:
            continue
        min_idx: int | None = None
        max_idx: int | None = None
        first_none: int | None = None
        for idx in range(start, end):
            val = interior[idx].value
            if val is None:
                if first_none is None:
                    first_none = idx
                continue
            if min_idx is None or val < cast(float, interior[min_idx].value):
                min_idx = idx
            if max_idx is None or val > cast(float, interior[max_idx].value):
                max_idx = idx
        picked: list[int] = []
        for candidate in (min_idx, max_idx):
            if candidate is not None and candidate not in picked:
                picked.append(candidate)
        if not picked and first_none is not None:
            picked.append(first_none)
        picked.sort()
        for idx in picked:
            sampled.append(interior[idx])
    sampled.append(points[-1])
    return tuple(sampled)


def _resolve_duration_s(
    curve_duration_s: float,
    cameras: tuple[EpisodeCameraView, ...],
    length: int,
    fps: float,
) -> float:
    """推导本集有效时长（秒）：优先曲线真实时间戳跨度，其次相机片段时长与帧数/fps。"""
    if curve_duration_s > 0:
        return round(curve_duration_s, 4)
    cam_span = max(
        (max(0.0, cam.to_timestamp - cam.from_timestamp) for cam in cameras), default=0.0
    )
    if cam_span > 0:
        return round(cam_span, 4)
    if length > 0 and fps > 0:
        return round(length / fps, 4)
    return 0.0


def _coerce_int(raw: object) -> int | None:
    """安全将标量或单元素列表转为 int（排除 bool）。"""
    if isinstance(raw, (list, tuple)):
        seq = cast(Sequence[object], raw)
        if len(seq) == 1:
            raw = seq[0]
        else:
            return None
    if type(raw) is int:
        return raw
    return None


def _coerce_finite_float(raw: object) -> float | None:
    """安全将数值或单元素列表转为有限 float（排除 bool 与 NaN/Inf）。"""
    if isinstance(raw, (list, tuple)):
        seq = cast(Sequence[object], raw)
        if len(seq) == 1:
            raw = seq[0]
        else:
            return None
    if isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if math.isfinite(val) else None
    return None


def _extract_positive_float(raw: object, *, default: float) -> float:
    val = _coerce_finite_float(raw)
    return val if val is not None and val > 0 else default


def _extract_nonneg_int(raw: object, *, default: int) -> int:
    val = _coerce_int(raw)
    return val if val is not None and val >= 0 else default

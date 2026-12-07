"""数据集磁盘元信息只读画像提取与 14 项导航说明自动生成（领域层）。

职责与边界：
- 面向 `storage_sync` 批量同步入库、`tool_runner` 工具产物入库及 `dataset_enrich_metadata`
  存量/增量自动补全作业，统一从目标存储目录只读提取客观元数据并构造结构化分类与 14 项 Markdown；
- 仅依赖标准库、`pyarrow.parquet` 及平台只读底座 `rdp.infra.fs_readonly` / `_download_receipt`，
  之所以不引入外部数据集卡片抓取库，是因为导航层 14 项固定字段、受控场景/任务词表及多版本
  LeRobot（v2.0/v2.1/v3.0）/MCAP/AgiBot/多子集容器混合布局属于本平台领域协议；
- 所有磁盘访问严格有界、不跟随软链接，遇到 `PermissionError` 或局部损坏文件静默降级，绝不修改原数据。
"""

from __future__ import annotations

import json
import logging
import math
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any, cast

from rdp.infra.fs_readonly import read_bytes_limited, scan_directory
from rdp.jobs._download_receipt import (
    DownloadReceipt,
    format_receipt_source_note,
    read_download_receipt,
)
from rdp.jobs.datasets.types import JsonObject
from rdp.jobs.navwrite.create_models import INFORMATION_FIELD_NAMES

logger = logging.getLogger(__name__)
# 单份 meta/info.json 或辅助清单读取字节上限，防止异常大文件耗尽内存。
_MAX_META_JSON_BYTES = 4 * 1024 * 1024
_MAX_TEXT_PROBE_BYTES = 64 * 1024
# 多子集容器最多抽样读取的 LeRobot 子集数与目录层数，确保巨型容器画像提取在百毫秒级完成。
_MAX_SAMPLED_SUBSETS = 16
_MAX_DISCOVER_SUBDIRS = 24
_MAX_TOP_SCAN_ENTRIES = 80
_MAX_AGIBOT_TASK_FILES = 16
# 典型单条轨迹目录命名（如 EgoSuite UUID / episode_0001 / 纯数字编号），下钻探测时跳过以免在 NFS 上枚举海量轨迹。
_EPISODE_DIR_RE = re.compile(
    r"^(?:[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}|episode[_-]?\d+|\d+)$",
    re.IGNORECASE,
)
# 子任务记事本与任务列表最多展示的代表性任务条数，避免数百任务撑大导航 JSON。
_MAX_DISPLAY_TASKS = 30
_MAX_COLLECTED_TASKS = 250
# 多任务聚合标签触发阈值（与既有导航层 dataset-11/14..18/21..23 约定保持一致）。
_MULTI_TASK_AGG_THRESHOLD = 5

_ARCHIVE_SUFFIXES = (".tar", ".tar.gz", ".tgz", ".tar.zst", ".tar.lz4", ".zip")
_AGIBOT_MARKERS = frozenset({"observations", "proprio_stats", "parameters", "task_info"})
_STRUCTURAL_DIRS = frozenset(
    {
        "data",
        "videos",
        "video",
        "meta",
        "images",
        "annotations",
        "assets",
        "examples",
        "viewer_videos",
        "scripts",
    }
)


@dataclass(frozen=True)
class _CameraSummary:
    """单路视觉特征声明摘要。"""

    key: str
    dtype: str
    height: int | None
    width: int | None
    channels: int | None
    codec: str | None
    is_depth: bool


@dataclass(frozen=True)
class _VectorSummary:
    """状态或动作连续向量特征声明摘要。"""

    dim: int
    shape: tuple[int, ...]
    dtype: str
    names: tuple[str, ...]


@dataclass(frozen=True)
class _SubsetMeta:
    """单个 LeRobot 目录的轻量元信息快照。"""

    name: str
    codebase_version: str | None
    robot_type: str | None
    fps: float | None
    total_episodes: int | None
    total_frames: int | None
    total_tasks: int | None
    data_path: str | None
    video_path: str | None
    cameras: tuple[_CameraSummary, ...]
    state: _VectorSummary | None
    action: _VectorSummary | None
    tasks: tuple[str, ...]


@dataclass(frozen=True)
class DatasetProfile:
    """从存储目录（及可选既有导航快照）提取得到的完整数据集元信息画像。

    Attributes:
        robot_model: 规范化机器人型号或采集设备描述。
        fps: 顶层筛选用正整数帧率；无法确定时为 None。
        data_origin: 6 种合法中文数据来源之一。
        scene: 匹配的受控场景编码元组。
        tasks: 匹配的受控任务编码（含可选 `多任务聚合`）元组。
        subtask_notes: 写入 `数据集信息.json` 顶层 `subtask_notes` 的多行任务清单。
        fields: 除第 4 项 `数据大小` 外的 13 项 Markdown 说明字典（键为字段中文名）。
        receipt: 关联的 `.download_receipt.json` 快照（若存在）。
        codebase_version: 代表性格式版本字符串（无版本时为 `"unknown"`）。
    """

    robot_model: str
    fps: int | None
    data_origin: str
    scene: tuple[str, ...]
    tasks: tuple[str, ...]
    subtask_notes: str
    fields: dict[str, str]
    receipt: DownloadReceipt | None
    codebase_version: str


@dataclass
class _DiskObservation:
    """一次目录画像探测累积的原始客观观测事实。"""

    subsets: list[_SubsetMeta]
    total_subset_count: int
    all_tasks: list[str]
    task_dir_names: list[str]
    mcap_count: int
    hdf5_count: int
    archive_count: int
    agibot_native: bool
    has_hf_markers: bool
    has_lingbot_marker: bool
    readme_text: str
    manifest_robots: list[str]
    manifest_tasks: list[str]
    manifest_repos: list[str]
    receipt: DownloadReceipt | None


def find_associated_receipt(
    target_paths: Sequence[Path],
    *,
    stop_roots: Sequence[Path] = (),
) -> DownloadReceipt | None:
    """在目标目录、子集目录或（未越过存储根的）父容器目录中查找 `.download_receipt.json`。"""
    stop_norm = {p.resolve() if p.exists() else p for p in stop_roots} | {Path("/")}
    for target in target_paths:
        direct = read_download_receipt(target)
        if direct is not None:
            return direct
    for target in target_paths:
        for child in _safe_child_dirs(target, limit=12):
            sub_rec = read_download_receipt(child)
            if sub_rec is not None:
                return sub_rec
    for target in target_paths:
        parent = target.parent
        if parent == target or parent in stop_norm:
            continue
        # 严禁越过挂载根（如 /mnt/nas_platform 本身不含回执，仅其下二级容器如 ebench_dataset/long_horizon 含回执）。
        if len(parent.parts) <= 3:
            continue
        parent_rec = read_download_receipt(parent)
        if parent_rec is not None:
            return parent_rec
    return None


@dataclass(frozen=True)
class ProfileOptions:
    """`extract_dataset_profile` 的可选上下文参数包。"""

    display_paths: Sequence[str] | None = None
    source_paths: Sequence[tuple[str, str | None, str | None]] = ()
    detected_format_kind: str | None = None
    detected_version: str | None = None
    receipt_override: DownloadReceipt | None = None
    existing_info: Mapping[str, object] | None = None
    existing_subtasks: Mapping[str, object] | None = None
    allow_heuristic_origin: bool = False
    stop_roots: Sequence[Path] = ()
    checkpoint: Callable[[], None] | None = None


@dataclass(frozen=True)
class _MarkdownContext:
    """组装 13 项非大小 Markdown 说明所需的聚合输入。"""

    dataset_name: str
    shown_paths: Sequence[str]
    robot_model: str
    fps_markdown: str
    scene: Sequence[str]
    tasks: Sequence[str]
    merged_tasks: Sequence[str]
    obs: _DiskObservation
    detected_format_kind: str | None
    codebase_version: str
    now_iso: str


def extract_dataset_profile(
    target_paths: Sequence[Path],
    *,
    dataset_name: str,
    now_iso: str,
    options: ProfileOptions | None = None,
) -> DatasetProfile:
    """只读探测目标目录并生成完整结构化分类、子任务说明、13 项 Markdown 与下载回执摘要。"""
    opts = options if options is not None else ProfileOptions()
    if opts.checkpoint is not None:
        opts.checkpoint()
    valid_targets = [p for p in target_paths if _dir_accessible(p)]
    obs = _observe_targets(
        valid_targets,
        source_paths=opts.source_paths,
        receipt_override=opts.receipt_override,
        stop_roots=opts.stop_roots,
        checkpoint=opts.checkpoint,
    )
    existing_tasks = _extract_existing_subtask_names(opts.existing_subtasks)
    merged_tasks = _dedup_strings([*obs.all_tasks, *obs.manifest_tasks, *existing_tasks])
    if not merged_tasks and obs.task_dir_names:
        merged_tasks = _dedup_strings(obs.task_dir_names)

    robot_model = _infer_robot_model(dataset_name, obs, opts.existing_info)
    fps_int, fps_markdown = _infer_fps(obs, opts.existing_info)
    data_origin = _infer_data_origin(
        dataset_name,
        obs,
        existing_info=opts.existing_info,
        allow_heuristic=opts.allow_heuristic_origin,
    )
    corpus = _build_semantic_corpus(
        dataset_name, robot_model, obs, merged_tasks, opts.existing_info
    )
    scene = _infer_scenes(dataset_name, corpus, merged_tasks)
    tasks = _infer_task_codes(dataset_name, robot_model, corpus, merged_tasks, obs)
    subtask_notes = _format_subtask_notes(merged_tasks, obs)

    shown_paths = (
        tuple(opts.display_paths)
        if opts.display_paths
        else tuple(str(p) for p in (target_paths or valid_targets))
    )
    codebase_version = _resolve_codebase_version(obs, opts.detected_version)
    fields = _build_markdown_fields(
        _MarkdownContext(
            dataset_name=dataset_name,
            shown_paths=shown_paths,
            robot_model=robot_model,
            fps_markdown=fps_markdown,
            scene=scene,
            tasks=tasks,
            merged_tasks=merged_tasks,
            obs=obs,
            detected_format_kind=opts.detected_format_kind,
            codebase_version=codebase_version,
            now_iso=now_iso,
        )
    )
    return DatasetProfile(
        robot_model=robot_model,
        fps=fps_int,
        data_origin=data_origin,
        scene=scene,
        tasks=tasks,
        subtask_notes=subtask_notes,
        fields=fields,
        receipt=obs.receipt,
        codebase_version=codebase_version,
    )


def _observe_targets(
    targets: Sequence[Path],
    *,
    source_paths: Sequence[tuple[str, str | None, str | None]],
    receipt_override: DownloadReceipt | None,
    stop_roots: Sequence[Path],
    checkpoint: Callable[[], None] | None,
) -> _DiskObservation:
    """遍历目标目录与抽样数据块，收集有界客观观测事实。"""
    obs = _DiskObservation(
        subsets=[],
        total_subset_count=0,
        all_tasks=[],
        task_dir_names=[],
        mcap_count=0,
        hdf5_count=0,
        archive_count=0,
        agibot_native=False,
        has_hf_markers=False,
        has_lingbot_marker=False,
        readme_text="",
        manifest_robots=[],
        manifest_tasks=[],
        manifest_repos=[],
        receipt=receipt_override
        if receipt_override is not None
        else find_associated_receipt(targets, stop_roots=stop_roots),
    )
    for target in targets:
        if checkpoint is not None:
            checkpoint()
        _probe_top_markers(target, obs)

    candidate_dirs = _select_subset_dirs(targets, source_paths)
    obs.total_subset_count = candidate_dirs[1]
    for sub_dir in candidate_dirs[0]:
        if checkpoint is not None:
            checkpoint()
        meta = _read_lerobot_subset(sub_dir)
        if meta is not None:
            obs.subsets.append(meta)
            obs.all_tasks.extend(meta.tasks)
    return obs


def _scan_top_entries(target: Path) -> tuple[list[str], list[str]] | None:
    """有界只读抽样单层目录项，拆分代表性普通子目录与普通文件（避免在 NFS 大目录全量枚举）。"""
    child_dirs: list[str] = []
    child_files: list[str] = []
    try:
        with scan_directory(target) as entries:
            for idx, entry in enumerate(entries):
                if idx >= _MAX_TOP_SCAN_ENTRIES:
                    break
                name = _clean_utf8(entry.name)
                if name.startswith("."):
                    continue
                with suppress(OSError):
                    if entry.is_symlink():
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        child_dirs.append(name)
                    elif entry.is_file(follow_symlinks=False):
                        child_files.append(name)
    except OSError:
        return None
    return child_dirs, child_files


def _file_or_dir_exists(path: Path) -> bool:
    """不跟随软链接的轻量存在性探测，用于 O(1) 检查已知顶层标记文件。"""
    try:
        return not path.is_symlink() and (path.is_file() or path.is_dir())
    except OSError:
        return False


def _probe_top_markers(target: Path, obs: _DiskObservation) -> None:
    """探测顶层标记文件、README、sample_manifest、AgiBot task_info 与子目录构成。"""
    if _file_or_dir_exists(target / ".gitattributes") or _file_or_dir_exists(
        target / ".huggingface"
    ):
        obs.has_hf_markers = True
    if _file_or_dir_exists(target / ".lingbot_adapted.json") or _file_or_dir_exists(
        target / ".download_control"
    ):
        obs.has_lingbot_marker = True

    scanned = _scan_top_entries(target)
    if scanned is None:
        return
    child_dirs, child_files = scanned

    agibot_hits = sum(1 for marker in _AGIBOT_MARKERS if _dir_accessible(target / marker))
    if agibot_hits >= 2:
        obs.agibot_native = True
        _probe_agibot_tasks(target / "task_info", obs)

    for fname in child_files:
        lower = fname.lower()
        if lower.endswith(".mcap"):
            obs.mcap_count += 1
        elif lower.endswith((".hdf5", ".h5")):
            obs.hdf5_count += 1
        elif lower.endswith(_ARCHIVE_SUFFIXES):
            obs.archive_count += 1

    if not obs.readme_text:
        text = _safe_read_text(target / "README.md", _MAX_TEXT_PROBE_BYTES)
        if text:
            obs.readme_text = text
            if text.lstrip().startswith("---") or "huggingface.co" in text.lower():
                obs.has_hf_markers = True

    if _file_or_dir_exists(target / "sample_manifest.json"):
        _probe_sample_manifest(target / "sample_manifest.json", obs)

    has_meta_dir = _dir_accessible(target / "meta")
    non_struct = [
        d for d in sorted(child_dirs) if not d.startswith(".") and d not in _STRUCTURAL_DIRS
    ]
    if non_struct and not has_meta_dir:
        obs.task_dir_names.extend(d for d in non_struct if d != "robots")


def _probe_agibot_tasks(task_info_dir: Path, obs: _DiskObservation) -> None:
    """从智元原生目录 `task_info/*.json` 有界抽样提取代表性任务名称。"""
    if not _dir_accessible(task_info_dir):
        return
    raw_names: list[str] = []
    try:
        with scan_directory(task_info_dir) as entries:
            for idx, entry in enumerate(entries):
                if (
                    idx >= _MAX_AGIBOT_TASK_FILES * 4
                    or len(raw_names) >= _MAX_AGIBOT_TASK_FILES * 2
                ):
                    break
                if not entry.name.startswith(".") and entry.name.lower().endswith(".json"):
                    raw_names.append(entry.name)
    except OSError:
        return
    for fname in sorted(raw_names)[:_MAX_AGIBOT_TASK_FILES]:
        payload = _safe_read_json(task_info_dir / fname, 64 * 1024)
        if isinstance(payload, dict):
            pmap = cast(dict[str, object], payload)
            tname = pmap.get("task_name") or pmap.get("task")
            if isinstance(tname, str) and tname.strip():
                obs.manifest_tasks.append(_clean_utf8(tname.strip()))
        elif isinstance(payload, list) and payload and isinstance(payload[0], dict):
            first = cast(dict[str, object], payload[0])
            tname = first.get("task_name") or first.get("init_scene_text")
            if isinstance(tname, str) and tname.strip():
                obs.manifest_tasks.append(_clean_utf8(tname.strip()))


def _probe_sample_manifest(manifest_path: Path, obs: _DiskObservation) -> None:
    """解析跨构型样本清单（如 Exylos sample_manifest.json）中的机型、任务与上游开源仓。"""
    raw_loaded = _safe_read_json(manifest_path, 256 * 1024)
    if not isinstance(raw_loaded, dict):
        return
    loaded = cast(dict[str, object], raw_loaded)
    task = loaded.get("task")
    if isinstance(task, str) and task.strip():
        obs.manifest_tasks.append(_clean_utf8(task.strip()))
    ds = loaded.get("dataset")
    if isinstance(ds, str) and "/" in ds:
        obs.manifest_repos.append(_clean_utf8(ds.strip()))
    episodes = loaded.get("episodes")
    if isinstance(episodes, list):
        for ep in cast(list[object], episodes)[:50]:
            if not isinstance(ep, dict):
                continue
            ep_map = cast(dict[str, object], ep)
            rtype = ep_map.get("robot_type")
            if isinstance(rtype, str) and rtype.strip():
                obs.manifest_robots.append(_clean_utf8(rtype.strip()))
            srepo = ep_map.get("source_repo")
            if isinstance(srepo, str) and "/" in srepo:
                obs.manifest_repos.append(_clean_utf8(srepo.strip()))


def _select_subset_dirs(
    targets: Sequence[Path],
    source_paths: Sequence[tuple[str, str | None, str | None]],
) -> tuple[list[Path], int]:
    """有界选取待读取 `meta/info.json` 的代表性 LeRobot 目录集合及总子集数。"""
    candidate_sources = [
        Path(path_str) for path_str, fmt, _ver in source_paths if fmt in ("lerobot", None)
    ]
    if candidate_sources:
        # 先在内存中均匀抽样最多 16 项再做磁盘探测，避免对数百子集逐一触发 NFS stat。
        sampled = _even_sample(candidate_sources, _MAX_SAMPLED_SUBSETS)
        verified = [p for p in sampled if _has_meta_info(p)]
        if verified:
            total_est = (
                len(candidate_sources)
                if len(verified) == len(sampled)
                else max(
                    len(verified), round(len(candidate_sources) * len(verified) / len(sampled))
                )
            )
            return verified, total_est

    if source_paths and not candidate_sources:
        # 已登记的全部 source_paths 均明确为非 LeRobot 格式（如 mcap / archives），仅检查顶层即止。
        top_only = [t for t in targets if _has_meta_info(t)]
        return _even_sample(top_only, _MAX_SAMPLED_SUBSETS), len(top_only)

    discovered: list[Path] = []
    for target in targets:
        if _has_meta_info(target):
            discovered.append(target)
            continue
        discovered.extend(_discover_nested_lerobot_dirs(target))
    return _even_sample(discovered, _MAX_SAMPLED_SUBSETS), len(discovered)


def _discover_nested_lerobot_dirs(target: Path) -> list[Path]:
    """在单个容器目录下有界下钻最多两层查找 LeRobot 子集，遇到海量轨迹目录自动短路。"""
    lvl1 = [
        child
        for child in _safe_child_dirs(target, limit=_MAX_DISCOVER_SUBDIRS)
        if not _is_episode_dir_name(child.name)
    ]
    lvl1_hits = [child for child in lvl1 if _has_meta_info(child)]
    if lvl1_hits:
        return lvl1_hits

    # 一层均无 meta/info.json 时，先探前 4 个子目录；若全为 UUID 轨迹或无二层 LeRobot，立即短路。
    lvl2_hits: list[Path] = []
    for idx, child in enumerate(lvl1[:12]):
        if idx >= 4 and not lvl2_hits:
            break
        for grand in _safe_child_dirs(child, limit=6):
            if _is_episode_dir_name(grand.name):
                break
            if _has_meta_info(grand):
                lvl2_hits.append(grand)
    return lvl2_hits


def _is_episode_dir_name(name: str) -> bool:
    return _EPISODE_DIR_RE.fullmatch(name) is not None


def _even_sample(items: Sequence[Path], cap: int) -> list[Path]:
    """均匀抽样最多 cap 项，保证多构型容器首尾各分支均被覆盖。"""
    if len(items) <= cap:
        return list(items)
    step = (len(items) - 1) / float(cap - 1)
    indices = sorted({round(i * step) for i in range(cap)})
    return [items[idx] for idx in indices]


def _read_lerobot_subset(directory: Path) -> _SubsetMeta | None:
    """只读解析单个 LeRobot 目录的 `meta/info.json` 与 `meta/tasks.{parquet,jsonl}`。"""
    loaded = _safe_read_json(directory / "meta" / "info.json", _MAX_META_JSON_BYTES)
    if not isinstance(loaded, dict):
        return None
    info = cast(JsonObject, loaded)
    raw_features = info.get("features")
    features = cast(JsonObject, raw_features) if isinstance(raw_features, dict) else {}

    cameras: list[_CameraSummary] = []
    for key, val in features.items():
        if not isinstance(val, dict):
            continue
        fmap = cast(JsonObject, val)
        dtype = _opt_str(fmap.get("dtype"))
        if dtype not in {"video", "image"}:
            continue
        shape = _int_tuple(fmap.get("shape"))
        height, width, channels = _infer_hwc(shape, fmap)
        vinfo_raw = fmap.get("info") or fmap.get("video_info")
        vinfo = cast(JsonObject, vinfo_raw) if isinstance(vinfo_raw, dict) else {}
        codec = _opt_str(vinfo.get("video.codec") or vinfo.get("codec"))
        is_depth = bool(vinfo.get("video.is_depth_map")) or "depth" in key.lower()
        cameras.append(
            _CameraSummary(
                key=_clean_utf8(key),
                dtype=dtype,
                height=height,
                width=width,
                channels=channels,
                codec=codec,
                is_depth=is_depth,
            )
        )

    state_vec = _parse_vector_feature(features.get("observation.state"))
    action_vec = _parse_vector_feature(features.get("action"))
    tasks = _read_lerobot_tasks(directory)
    return _SubsetMeta(
        name=_clean_utf8(directory.name),
        codebase_version=_opt_str(info.get("codebase_version")),
        robot_type=_opt_str(info.get("robot_type")),
        fps=_opt_float(info.get("fps")),
        total_episodes=_opt_int(info.get("total_episodes")),
        total_frames=_opt_int(info.get("total_frames")),
        total_tasks=_opt_int(info.get("total_tasks")) or (len(tasks) if tasks else None),
        data_path=_opt_str(info.get("data_path")),
        video_path=_opt_str(info.get("video_path")),
        cameras=tuple(cameras),
        state=state_vec,
        action=action_vec,
        tasks=tuple(tasks),
    )


def _extract_feature_names(raw_names: object) -> tuple[str, ...]:
    """兼容扁平 list、嵌套 list[list[str]] 与 dict[str, list[str]] 提取轴名称。"""
    if isinstance(raw_names, list):
        out: list[str] = []
        for item in cast(list[object], raw_names):
            if isinstance(item, str):
                out.append(_clean_utf8(item))
            elif isinstance(item, list):
                out.extend(
                    _clean_utf8(sub) for sub in cast(list[object], item) if isinstance(sub, str)
                )
        return tuple(out)
    if isinstance(raw_names, dict):
        out = []
        for val in cast(dict[str, object], raw_names).values():
            if isinstance(val, list):
                out.extend(
                    _clean_utf8(sub) for sub in cast(list[object], val) if isinstance(sub, str)
                )
        return tuple(out)
    return ()


def _parse_vector_feature(raw: object) -> _VectorSummary | None:
    """提取 `observation.state` 或 `action` 的维度、类型与轴名称。"""
    if not isinstance(raw, dict):
        return None
    fmap = cast(JsonObject, raw)
    shape = _int_tuple(fmap.get("shape"))
    if not shape:
        return None
    dim = math.prod(shape)
    dtype = _opt_str(fmap.get("dtype")) or "float32"
    names = _extract_feature_names(fmap.get("names"))
    return _VectorSummary(dim=dim, shape=shape, dtype=dtype, names=names)


def _read_lerobot_tasks(directory: Path) -> list[str]:
    """同时支持 LeRobot v3.0 `meta/tasks.parquet` 与 v2.x `meta/tasks.jsonl` 的只读任务提取。"""
    parquet_path = directory / "meta" / "tasks.parquet"
    try:
        if not parquet_path.is_symlink() and parquet_path.is_file():
            pq_mod: Any = import_module("pyarrow.parquet")
            table: Any = pq_mod.read_table(parquet_path)
            col_names = [str(c) for c in cast(list[object], table.column_names)]
            for preferred in ("task", "__index_level_0__", "task_description", "instruction"):
                if preferred in col_names:
                    col_vals = cast(list[object], table[preferred].to_pylist())
                    extracted = _clean_task_list(col_vals)
                    if extracted:
                        return extracted
            for col in col_names:
                col_vals = cast(list[object], table[col].to_pylist())
                extracted = _clean_task_list([item for item in col_vals if isinstance(item, str)])
                if extracted:
                    return extracted
    except Exception as err:
        logger.debug("读取 %s 任务 parquet 失败，回退 tasks.jsonl：%s", parquet_path, err)

    jsonl_path = directory / "meta" / "tasks.jsonl"
    raw_text = _safe_read_text(jsonl_path, 512 * 1024)
    if not raw_text:
        return []
    found: list[str] = []
    for line in raw_text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj: object = json.loads(stripped)
        except ValueError:
            continue
        if isinstance(obj, dict):
            omap = cast(dict[str, object], obj)
            tval = omap.get("task") or omap.get("instruction")
            if isinstance(tval, str) and tval.strip():
                found.append(_clean_utf8(tval.strip()))
        if len(found) >= _MAX_COLLECTED_TASKS:
            break
    return _dedup_strings(found)


def _infer_robot_model(
    dataset_name: str,
    obs: _DiskObservation,
    existing_info: Mapping[str, object] | None,
) -> str:
    """结合既有信息、`meta/info.json`、子集构型及明确命名特征推导机器人型号。"""
    if existing_info is not None:
        existing_robot = existing_info.get("robot_model")
        if isinstance(existing_robot, str) and existing_robot.strip():
            return existing_robot.strip()

    raw_robots = _dedup_strings([s.robot_type for s in obs.subsets if s.robot_type])
    meaningful_robots = _dedup_strings(
        [
            r
            for r in raw_robots
            if r.lower() not in {"unknown", "none", "null", "unified_robot", "generic_robot"}
        ]
        + obs.manifest_robots
    )
    if len(meaningful_robots) == 1:
        if meaningful_robots[0] == "egosuite_human":
            return "人体穿戴第一视角相机 / egosuite_human"
        return meaningful_robots[0]
    if 1 < len(meaningful_robots) <= 4:
        return " / ".join(meaningful_robots)
    if len(meaningful_robots) > 4:
        return f"{' / '.join(meaningful_robots[:3])} 等 {len(meaningful_robots)} 种构型"

    lower_name = dataset_name.lower()
    known_name_patterns: tuple[tuple[str, str], ...] = (
        ("galbot_g1", "Galbot G1"),
        ("agibot_world_2026", "AgiBot G2 (g2a)"),
        ("agibot_world_alpha", "AgiBot A2D (a2d)"),
        ("agibot", "AgiBot G1"),
        ("egosuite", "人体穿戴第一视角相机 (Ego-centric)"),
        ("egopro", "人体穿戴第一视角相机 (头戴双目+双腕)"),
        ("robomind", "Agilex Cobot Magic / Franka (多构型)"),
        ("cobot_magic", "Agilex Cobot Magic"),
        ("cobotmagic", "Agilex Cobot Magic"),
        ("rmc-aida-l", "RealMan RMC-AIDA-L"),
        ("unitree", "Unitree G1"),
        ("hiw-500", "Unitree G1"),
        ("so101", "SO-101"),
        ("so100", "SO-100"),
        ("airbot", "AIRBOT Play"),
        ("pika", "AgileX Pika"),
        ("aloha", "Aloha"),
        ("r1_lite", "Galaxea R1 Lite"),
        ("r1lite", "Galaxea R1 Lite"),
        ("franka", "Franka"),
        ("panda", "Franka Panda"),
    )
    for token, label in known_name_patterns:
        if token in lower_name:
            return _append_raw_robot_aliases(label, raw_robots)

    # 若子目录名称直接体现多构型（如 agilex_3rgb / franka_3rgb），从子目录名归纳。
    embodiment_hints: list[str] = []
    for dname in obs.task_dir_names:
        dl = dname.lower()
        if "agilex" in dl and "Agilex" not in embodiment_hints:
            embodiment_hints.append("Agilex")
        if "franka" in dl and "Franka" not in embodiment_hints:
            embodiment_hints.append("Franka")
        if "ur5" in dl and "UR5" not in embodiment_hints:
            embodiment_hints.append("UR5")
    if embodiment_hints:
        return _append_raw_robot_aliases(" / ".join(embodiment_hints), raw_robots)

    if raw_robots:
        first_raw = raw_robots[0]
        if first_raw == "unified_robot" and obs.subsets and obs.subsets[0].state is not None:
            return f"双臂桌面机械臂 ({obs.subsets[0].state.dim}-DOF) / unified_robot"
        return " / ".join(raw_robots[:3])
    return ""


def _append_raw_robot_aliases(label: str, raw_robots: Sequence[str]) -> str:
    """用 `/` 附带磁盘原始 `robot_type` 别名，确保一致性面板 `INFO_ROBOT_MODEL_DIFFERS` 零误报。"""
    existing = {part.strip().casefold() for part in label.split("/") if part.strip()}
    extras = [r for r in raw_robots[:2] if r.strip() and r.strip().casefold() not in existing]
    if not extras:
        return label
    return " / ".join([label, *extras])


def _infer_fps(
    obs: _DiskObservation,
    existing_info: Mapping[str, object] | None,
) -> tuple[int | None, str]:
    """提取顶层整数 FPS（多帧率容器取轨迹占比最高的主帧率）及第 8 项完整帧率说明。"""
    existing_fps: int | None = None
    if existing_info is not None:
        raw_top = existing_info.get("fps")
        if type(raw_top) is int and raw_top > 0:
            existing_fps = raw_top

    weighted: Counter[int] = Counter()
    distinct_rates: list[int] = []
    for sub in obs.subsets:
        if sub.fps is not None and math.isfinite(sub.fps) and 0 < sub.fps < 10_000:
            rounded = int(sub.fps + 0.5)
            if rounded > 0:
                weight = max(1, sub.total_episodes or 1)
                weighted[rounded] += weight
                if rounded not in distinct_rates:
                    distinct_rates.append(rounded)

    if distinct_rates:
        distinct_rates.sort()
        dominant = weighted.most_common(1)[0][0]
        top_fps = existing_fps if existing_fps is not None else dominant
        if len(distinct_rates) == 1:
            return top_fps, str(distinct_rates[0])
        joined = " / ".join(str(r) for r in distinct_rates)
        return top_fps, f"{joined} Hz（多子集不同采样率，主子集 {dominant} Hz）"

    if existing_fps is not None:
        return existing_fps, str(existing_fps)

    # 既有第 8 项 Markdown 若明确记载了 "30 FPS" 等字样（如 agibot_world_alpha / EgoProStandard），提取为顶层整数 FPS。
    if existing_info is not None and isinstance(existing_info.get("fields"), list):
        for item in cast(list[object], existing_info["fields"]):
            if isinstance(item, dict):
                imap = cast(dict[str, object], item)
                if imap.get("number") == 8:
                    md = str(imap.get("value_markdown") or "")
                    matched = re.search(r"\b([1-9]\d{0,2})\s*(?:FPS|fps|Hz|hz)\b", md)
                    if matched:
                        val = int(matched.group(1))
                        return val, md
    if obs.mcap_count > 0 or obs.agibot_native:
        return None, "原始录制包未附顶层统一 info.json 帧率声明（以包内话题时间戳为准）"
    return None, "原始目录未提供顶层统一帧率元数据（如 meta/info.json）"


def _infer_data_origin(
    dataset_name: str,
    obs: _DiskObservation,
    *,
    existing_info: Mapping[str, object] | None,
    allow_heuristic: bool,
) -> str:
    """确定数据来源：回执铁证一律识别为 `开源下载`；存量补全模式结合仓库卡片与采集特征补齐。"""
    if existing_info is not None:
        cur = existing_info.get("data_origin")
        if isinstance(cur, str) and cur in {
            "真机采集",
            "UMI 采集",
            "ego 采集",
            "仿真生成",
            "开源下载",
        }:
            return cur

    if obs.receipt is not None:
        return "开源下载"

    if not allow_heuristic:
        return "未知"

    lower_name = dataset_name.lower()
    if any(k in lower_name for k in ("egosuite", "egopro")) and not obs.has_hf_markers:
        if "egosuite" in lower_name:
            return "开源下载"
        return "ego 采集"
    if obs.has_hf_markers or obs.has_lingbot_marker or bool(obs.manifest_repos):
        return "开源下载"
    if any(
        k in lower_name for k in ("libero", "robocasa", "robotwin", "sim", "isaac", "behavior1k")
    ):
        return "仿真生成"
    if "umi" in lower_name:
        return "UMI 采集"
    # 明确命名的大型公开基准集与本机真机采集集兜底归类。
    open_benchmarks = (
        "robomind",
        "agibot",
        "galbot",
        "cobot_magic",
        "rmc-aida-l",
        "hiw-500",
        "dexora",
        "ebench",
        "armnetbench",
        "exylos",
        "robodojo",
        "aloha_25hz",
        "wanda",
    )
    if any(k in lower_name for k in open_benchmarks):
        return "开源下载"
    if any(k in lower_name for k in ("pika", "r1_lite", "galaxea")):
        return "真机采集"
    return "未知"


def _build_semantic_corpus(
    dataset_name: str,
    robot_model: str,
    obs: _DiskObservation,
    merged_tasks: Sequence[str],
    existing_info: Mapping[str, object] | None,
) -> str:
    """拼接数据集名、机型、回执仓库号、任务文本与既有第 6 项说明供词表分类匹配。"""
    parts: list[str] = [dataset_name, robot_model]
    if obs.receipt is not None:
        parts.append(obs.receipt.repo_id)
        parts.extend(obs.receipt.subdirs)
    parts.extend(merged_tasks[:80])
    parts.extend(obs.task_dir_names[:50])
    # 仅在既无提取出的任务指令也无任务子目录名时才回退拼接 README，避免论文/开源声明中的
    # "paper" / "package" / "public" 等通用词汇污染真实机器人场景分类。
    if obs.readme_text and not merged_tasks and not obs.task_dir_names:
        parts.append(obs.readme_text[:2000])
    if existing_info is not None and isinstance(existing_info.get("fields"), list):
        for item in cast(list[object], existing_info["fields"]):
            if isinstance(item, dict):
                imap = cast(dict[str, object], item)
                if imap.get("number") in (3, 6):
                    parts.append(str(imap.get("value_markdown") or ""))
    return " \n ".join(parts).lower()


_SCENE_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "kitchen",
        (
            "kitchen",
            "fridge",
            "microwave",
            "stove",
            "dish",
            "dishwasher",
            "bowl",
            "pan",
            "shrimp",
            "coffee",
            "brew",
            "toast",
            "bread",
            "sandwich",
            "tableware",
            "kettle",
            "oven",
            "厨房",
            "冰箱",
            "洗碗",
            "餐具",
        ),
    ),
    (
        "home_living",
        (
            "home",
            "living",
            "room",
            "sofa",
            "pillow",
            "laundry",
            "clothes",
            "hanger",
            "towel",
            "hotel",
            "bed",
            "lamp",
            "lantern",
            "家居",
            "民宿",
            "酒店",
            "卧室",
            "客厅",
            "衣物",
        ),
    ),
    (
        "tabletop",
        (
            "table",
            "tabletop",
            "desktop",
            "desk",
            "cube",
            "block",
            "peg",
            "pen",
            "eraser",
            "bottle",
            "basket",
            "tray",
            "plate",
            "tube",
            "ring",
            "screw",
            "nut",
            "coin",
            "marker",
            "orange",
            "mango",
            "spill",
            "sponge",
            "can",
            "桌面",
            "桌上",
        ),
    ),
    (
        "office",
        (
            "office",
            "chair",
            "elevator",
            "laptop",
            "cable",
            "displayport",
            "power strip",
            "charger",
            "stationery",
            "办公室",
            "文具",
        ),
    ),
    (
        "retail",
        ("supermarket", "retail", "shelf", "restock", "grocery", "超市", "商超", "货架", "生鲜"),
    ),
    (
        "logistics",
        (
            "shipping",
            "shipping package",
            "express",
            "cardboard",
            "seal sticker",
            "parcel",
            "warehouse",
            "logistics",
            "物流",
            "快递",
            "分拣",
            "打包",
        ),
    ),
    (
        "industrial",
        (
            "industry",
            "industrial",
            "factory",
            "assemble",
            "assembly",
            "toolbox",
            "extension bar",
            "wrench",
            "syringe",
            "工业",
            "装配",
        ),
    ),
    (
        "public_space",
        ("commercialspaces", "cinema", "public space", "mall", "电影院", "商业空间", "公共"),
    ),
)


def _infer_scenes(
    dataset_name: str,
    corpus: str,
    merged_tasks: Sequence[str],
) -> tuple[str, ...]:
    """按受控场景词表匹配 1-3 个最贴切的场景编码；广谱多场景基准集补充 `mixed`。"""
    hits: list[str] = []
    for code, keywords in _SCENE_RULES:
        if any(_has_keyword(corpus, kw) for kw in keywords):
            hits.append(code)

    if len(hits) >= 4 or (len(merged_tasks) >= 50 and len(hits) >= 3):
        return ("mixed", *hits[:2])
    if hits:
        return tuple(hits[:3])
    if any(
        k in dataset_name.lower() for k in ("open_world", "agibot", "egopro", "egosuite", "hiw")
    ):
        return ("mixed",)
    return ("tabletop",)


_TASK_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "pick_place",
        (
            "pick",
            "place",
            "grab",
            "grasp",
            "put",
            "drop",
            "transfer",
            "stack",
            "sort",
            "distribute",
            "insert",
            "remove",
            "arrange",
            "抓取",
            "放置",
            "取物",
            "摆放",
        ),
    ),
    (
        "tidy",
        (
            "tidy",
            "organize",
            "organization",
            "rearrange",
            "trash",
            "rubbish",
            "clean up",
            "cleanup",
            "clear",
            "align",
            "pack",
            "restock",
            "put away",
            "withdrawing",
            "收纳",
            "整理",
            "垃圾",
        ),
    ),
    (
        "wipe_clean",
        ("wipe", "sponge", "spill", "wash", "brush", "clean the dirty", "擦拭", "清洁", "洗碗"),
    ),
    (
        "fold",
        ("fold", "towel", "cloth", "shirt", "pants", "clothes", "折叠", "叠衣"),
    ),
    (
        "articulated",
        (
            "open",
            "close",
            "drawer",
            "door",
            "cabinet",
            "fridge",
            "lid",
            "microwave",
            "dishwasher",
            "disconnect",
            "plug",
            "开门",
            "抽屉",
            "冰箱",
            "开合",
        ),
    ),
    (
        "cook",
        ("cook", "sauté", "saute", "brew", "coffee", "toast", "steam", "sandwich", "pour", "烹饪"),
    ),
    (
        "tool_use",
        (
            "tool",
            "knife",
            "screw",
            "nut",
            "syringe",
            "plunger",
            "peel",
            "marker",
            "pen",
            "sticker",
            "label",
            "工具",
        ),
    ),
    (
        "mobile_nav",
        (
            "mobile",
            "elevator",
            "move to the front",
            "push the chairs",
            "navigation",
            "移动",
            "底盘",
        ),
    ),
)


def _infer_task_codes(
    dataset_name: str,
    robot_model: str,
    corpus: str,
    merged_tasks: Sequence[str],
    obs: _DiskObservation,
) -> tuple[str, ...]:
    """按受控任务词表提取任务标签，并识别双臂协作、第一视角人体演示、长程多步与多任务聚合。"""
    matched: list[str] = []
    for code, keywords in _TASK_RULES:
        if any(_has_keyword(corpus, kw) for kw in keywords):
            matched.append(code)

    if _is_bimanual(dataset_name, robot_model, corpus, obs) and "bimanual" not in matched:
        matched.append("bimanual")
    if (
        any(k in dataset_name.lower() for k in ("egosuite", "egopro"))
        or "人体穿戴" in robot_model
        or "egosuite_human" in corpus
    ) and "human_demo" not in matched:
        matched.append("human_demo")
    if (
        "long_horizon" in corpus
        or any(" then " in t.lower() or "after that" in t.lower() for t in merged_tasks[:20])
    ) and "long_horizon" not in matched:
        matched.append("long_horizon")

    distinct_task_total = max(
        len(merged_tasks),
        sum(s.total_tasks or 0 for s in obs.subsets if len(obs.subsets) > 1),
        obs.subsets[0].total_tasks or 0 if len(obs.subsets) == 1 else 0,
    )
    if distinct_task_total >= _MULTI_TASK_AGG_THRESHOLD and "多任务聚合" not in matched:
        matched.append("多任务聚合")

    if not matched:
        matched.append("pick_place")
    return tuple(matched[:5])


def _is_bimanual(
    dataset_name: str,
    robot_model: str,
    corpus: str,
    obs: _DiskObservation,
) -> bool:
    """根据数据集名、双腕相机或左右臂关节名称判断是否包含双臂协作。"""
    if any(
        k in dataset_name.lower() or k in robot_model.lower()
        for k in (
            "bimanual",
            "aloha",
            "cobot_magic",
            "cobotmagic",
            "rmc-aida",
            "galbot",
            "agibot",
            "multi_pika",
            "r1_lite",
            "dual",
        )
    ):
        return True
    if "between your arms" in corpus or "left hand" in corpus and "right hand" in corpus:
        return True
    for sub in obs.subsets:
        cam_keys = " ".join(c.key.lower() for c in sub.cameras)
        if ("left" in cam_keys and "right" in cam_keys) or ("_l" in cam_keys and "_r" in cam_keys):
            return True
        if sub.state is not None:
            snames = " ".join(n.lower() for n in sub.state.names)
            if ("left" in snames and "right" in snames) or (
                "pika_l" in snames and "pika_r" in snames
            ):
                return True
    return False


def _format_subtask_notes(merged_tasks: Sequence[str], obs: _DiskObservation) -> str:
    """生成网页详情页「子任务」卡片可直接阅读的多行任务列表。"""
    if merged_tasks:
        shown = merged_tasks[:_MAX_DISPLAY_TASKS]
        lines = [f"{idx}. {text}" for idx, text in enumerate(shown, start=1)]
        if len(merged_tasks) > _MAX_DISPLAY_TASKS:
            header = f"共提取到 {len(merged_tasks)} 项子任务指令（以下列出前 {_MAX_DISPLAY_TASKS} 项代表性任务）："
            return "\n".join([header, *lines])
        return "\n".join(lines)
    if len(obs.subsets) > 1:
        names = [s.name for s in obs.subsets[:_MAX_DISPLAY_TASKS]]
        return "包含子集：\n" + "\n".join(f"- {n}" for n in names)
    if obs.mcap_count > 0:
        return f"原始 MCAP 录制数据包（共 {obs.mcap_count} 个录制文件，未拆分子任务标签）"
    return "单任务数据集（原始目录未附独立多任务指令表）"


def _resolve_codebase_version(obs: _DiskObservation, detected_version: str | None) -> str:
    """汇总代表性格式版本字符串。"""
    versions = _dedup_strings([s.codebase_version for s in obs.subsets if s.codebase_version])
    if len(versions) == 1:
        return versions[0]
    if len(versions) > 1:
        return " / ".join(versions)
    if obs.receipt is not None and obs.receipt.lerobot_version:
        return obs.receipt.lerobot_version
    if detected_version:
        return detected_version if detected_version.startswith("v") else f"v{detected_version}"
    return "unknown"


def _build_markdown_fields(ctx: _MarkdownContext) -> dict[str, str]:
    """构造除第 4 项 `数据大小` 以外的全部 13 项规范 Markdown 说明。"""
    obs = ctx.obs
    fields: dict[str, str] = {}

    # 第 1 项：数据集标识
    if obs.receipt is not None:
        sub_part = f"（子集 `{','.join(obs.receipt.subdirs)}`）" if obs.receipt.subdirs else ""
        fields["数据集标识"] = (
            f"`{ctx.dataset_name}`；开源仓库 `{obs.receipt.repo_id}`{sub_part}"
            f"（commit `{obs.receipt.commit[:12]}`）"
        )
    elif obs.manifest_repos:
        fields["数据集标识"] = f"`{ctx.dataset_name}`；关联开源仓库 `{obs.manifest_repos[0]}`"
    else:
        fields["数据集标识"] = f"`{ctx.dataset_name}`"

    # 第 2 项：地址
    fields["地址"] = (
        "；".join(f"[{p}](<{p}>)" for p in ctx.shown_paths if p)
        if ctx.shown_paths
        else f"`{ctx.dataset_name}`"
    )

    # 第 3 项：类型与组成
    fields["类型与组成"] = _format_composition(obs, ctx.detected_format_kind, ctx.codebase_version)

    # 第 5 项：采集机器人型号
    raw_types = _dedup_strings([s.robot_type for s in obs.subsets if s.robot_type])
    if ctx.robot_model and raw_types and raw_types != [ctx.robot_model]:
        fields["采集机器人型号"] = f"{ctx.robot_model}（`robot_type={', '.join(raw_types)}`）"
    elif ctx.robot_model:
        fields["采集机器人型号"] = f"`{ctx.robot_model}`"
    else:
        fields["采集机器人型号"] = "未在 `meta/info.json` 声明固定机型标识"

    # 第 6 项：任务与场景
    fields["任务与场景"] = _format_task_and_scene_summary(
        ctx.scene, ctx.tasks, ctx.merged_tasks, obs
    )

    # 第 7 项：数据格式
    fields["数据格式"] = _format_data_format(obs, ctx.detected_format_kind, ctx.codebase_version)

    # 第 8 项：FPS
    fields["FPS"] = ctx.fps_markdown

    # 第 9 项：相机配置
    fields["相机配置"] = _format_cameras(obs)

    # 第 10 项：状态维度
    fields["状态维度"] = _format_vector_field("observation.state", [s.state for s in obs.subsets])

    # 第 11 项：动作维度
    fields["动作维度"] = _format_vector_field("action", [s.action for s in obs.subsets])

    # 第 12 项：动作控制方式及单位
    fields["动作控制方式及单位"] = _format_control_semantics(obs)

    # 第 13 项：轨迹与帧数
    fields[INFORMATION_FIELD_NAMES[12]] = _format_episode_frame_counts(obs)

    # 第 14 项：信息来源与核验日期
    date_text = ctx.now_iso[:10]
    if obs.receipt is not None:
        base_note = format_receipt_source_note(obs.receipt, now_iso=ctx.now_iso)
        fields["信息来源与核验日期"] = f"{base_note}；平台实盘元信息提取核验于 {date_text}"
    else:
        fields["信息来源与核验日期"] = (
            f"平台实盘元数据（meta/info.json 与目录结构）自动提取核验于 {date_text}"
        )

    return fields


def _format_composition(
    obs: _DiskObservation,
    detected_format_kind: str | None,
    codebase_version: str,
) -> str:
    """生成第 3 项「类型与组成」说明。"""
    if obs.subsets:
        ver_label = f"LeRobot {codebase_version}" if codebase_version != "unknown" else "LeRobot"
        if obs.total_subset_count > 1:
            return (
                f"多子集机器人操作数据集容器（共 {obs.total_subset_count} 个 {ver_label} 子集，"
                f"含 Parquet 轨迹、MP4 视频与 meta 元数据）"
            )
        cam_cnt = len(obs.subsets[0].cameras)
        cam_note = f"、{cam_cnt} 路视觉序列" if cam_cnt else ""
        return (
            f"机器人操作示范数据集（{ver_label}，含 Parquet 状态/动作轨迹{cam_note}与 meta 元数据）"
        )
    if obs.agibot_native:
        return "智元机器人原生多模态数据集（含 observations 图像/视频、proprio_stats 本体状态、parameters 标定与 task_info 任务标注）"
    if obs.mcap_count > 0:
        return f"原始机器人话题录制包（共 {obs.mcap_count} 个 `.mcap` 录制文件）"
    if obs.task_dir_names:
        return f"多任务目录组织数据集（顶层含 {len(obs.task_dir_names)} 个任务/构型子目录）"
    if obs.archive_count > 0:
        return f"归档压缩包数据集（含 {obs.archive_count} 个归档文件）"
    if detected_format_kind:
        return f"`{detected_format_kind}` 格式机器人数据集"
    return "多模态机器人数据集目录"


def _format_task_and_scene_summary(
    scene: Sequence[str],
    tasks: Sequence[str],
    merged_tasks: Sequence[str],
    obs: _DiskObservation,
) -> str:
    """生成第 6 项「任务与场景」中文摘要。"""
    from rdp.jobs.datasets.vocabulary import scene_name, task_name

    scene_labels = [scene_name(s) or s for s in scene]
    task_labels = [task_name(t) or t for t in tasks]
    prefix = f"场景：{'、'.join(scene_labels)}；任务类型：{'、'.join(task_labels)}。"
    if merged_tasks:
        samples = "；".join(merged_tasks[:4])
        more = f" 等共 {len(merged_tasks)} 项任务" if len(merged_tasks) > 4 else ""
        return f"{prefix}典型任务指令：{samples}{more}。"
    if obs.total_subset_count > 1 and obs.subsets:
        sub_names = "、".join(s.name for s in obs.subsets[:5])
        return f"{prefix}包含 {obs.total_subset_count} 个子集（如 {sub_names}）。"
    return prefix


def _format_data_format(
    obs: _DiskObservation,
    detected_format_kind: str | None,
    codebase_version: str,
) -> str:
    """生成第 7 项「数据格式」说明。"""
    if obs.subsets:
        first = obs.subsets[0]
        ver = f"LeRobot {codebase_version}" if codebase_version != "unknown" else "LeRobot"
        parts = [f"{ver}；Parquet 数据 + MP4 视频 + meta 元数据"]
        if first.data_path:
            parts.append(f"data_path=`{first.data_path}`")
        if first.video_path:
            parts.append(f"video_path=`{first.video_path}`")
        return "；".join(parts)
    if obs.agibot_native:
        return "AgiBot Native 原生目录结构（MP4/PNG + HDF5 本体数据 + JSON 相机与任务元数据）"
    if obs.mcap_count > 0:
        return f"MCAP 录制格式（`.mcap`，共 {obs.mcap_count} 个文件）"
    if obs.hdf5_count > 0:
        return f"HDF5 轨迹格式（`.hdf5`，共 {obs.hdf5_count} 个文件）"
    if obs.archive_count > 0:
        return f"压缩归档格式（共 {obs.archive_count} 个 tar/zip 归档包）"
    if obs.task_dir_names:
        return "多任务原始录制目录树（按任务名/Episode UUID 分层存放多模态数据与标注文件）"
    if detected_format_kind:
        return f"`{detected_format_kind}`"
    return "自定义目录格式"


def _format_cameras(obs: _DiskObservation) -> str:
    """生成第 9 项「相机配置」说明。"""
    if not obs.subsets:
        return "原始包内未附 `meta/info.json` 统一图像特征表（以录制文件内图像流/视频文件为准）"
    seen: dict[str, _CameraSummary] = {}
    for sub in obs.subsets:
        for cam in sub.cameras:
            seen.setdefault(cam.key, cam)
    if not seen:
        return "`meta/info.json` 未声明 `video` / `image` 视觉特征列"
    descs: list[str] = []
    for cam in seen.values():
        res = f"{cam.height}x{cam.width}" if cam.height and cam.width else "分辨率未声明"
        modality = (
            "深度图"
            if cam.is_depth
            else (f"{cam.channels} 通道彩色" if cam.channels == 3 else "图像")
        )
        codec = f"，编码 `{cam.codec}`" if cam.codec else ""
        descs.append(f"`{cam.key}`（{res}，{modality}，{cam.dtype}{codec}）")
    return f"共 {len(seen)} 路视觉特征：" + "；".join(descs)


def _format_vector_field(field_key: str, vectors: Sequence[_VectorSummary | None]) -> str:
    """生成第 10 项「状态维度」或第 11 项「动作维度」说明。"""
    valid = [v for v in vectors if v is not None]
    if not valid:
        return f"未声明 `{field_key}` 连续向量特征（如纯人类第一视角或原始录制包）"
    dims = sorted({v.dim for v in valid})
    first = valid[0]
    if len(dims) == 1:
        base = f"`{field_key}`：{first.dim} 维，shape=`{list(first.shape)}`，类型 `{first.dtype}`"
    else:
        dim_str = " / ".join(str(d) for d in dims)
        base = f"`{field_key}`：跨子集 {dim_str} 维（代表子集 shape=`{list(first.shape)}`，类型 `{first.dtype}`）"
    if first.names:
        preview = ", ".join(first.names[:8])
        suffix = f" 等 {len(first.names)} 轴" if len(first.names) > 8 else ""
        return f"{base}；轴名称：`[{preview}]{suffix}`"
    return base


def _format_control_semantics(obs: _DiskObservation) -> str:
    """根据 `action.names` 命名模式客观描述控制空间与已声明单位，绝不臆造未标注单位。"""
    actions = [s.action for s in obs.subsets if s.action is not None]
    if not actions:
        return "无统一 `action` 向量声明（原始录制或人体第一视角演示数据，控制量以具体转换/重定向配置为准）"
    names = actions[0].names
    if not names:
        return f"连续动作向量（{actions[0].dim} 维），原始 `meta/info.json` 未声明逐轴名称，控制空间与物理单位待核验"

    joined = " ".join(n.lower() for n in names)
    if all(re.fullmatch(r"(?:motor|joint|dim|act|action)_?\d+", n.lower()) for n in names):
        return f"原始动作特征仅使用 `{names[0]}..{names[-1]}` 编号占位名，未显式声明关节/末端映射及物理单位，入训前建议结合实机配置核验"

    traits: list[str] = []
    if any(k in joined for k in ("pose", ".qx", "_qx", "eef_pos", "_ee_x", "ee_pos")):
        traits.append("末端执行器位姿控制（含笛卡尔位置 x/y/z 与姿态分量）")
    if any(
        k in joined for k in ("joint", "shoulder", "elbow", "wrist", "hip", "knee", "ankle", ".q")
    ):
        traits.append("关节空间控制")
    if any(k in joined for k in ("base_linear_vel", "pivot_vx", "angular_vel", "vyaw")):
        traits.append("移动底盘速度指令")
    if any(k in joined for k in ("gripper", "finger", "hand")):
        traits.append("夹爪/灵巧手开合控制")

    units: list[str] = []
    if "_rad" in joined or ".rad" in joined:
        units.append("角度单位声明为弧度（`rad`）")
    if "_m" in joined or "_pos_x_m" in joined:
        units.append("位移单位声明为米（`m`）")
    if ".pos" in joined:
        units.append("轴后缀声明为位置量（`.pos`）")

    summary = " + ".join(traits) if traits else "命名多轴连续控制向量"
    unit_note = "；".join(units) if units else "具体绝对/增量语义与物理量纲以轴名及采集配置为准"
    sample = ", ".join(names[:6]) + (" ..." if len(names) > 6 else "")
    return f"{summary}（{unit_note}；代表轴：`{sample}`）"


def _format_episode_frame_counts(obs: _DiskObservation) -> str:
    """生成第 13 项「轨迹/帧数」说明。"""
    if obs.subsets:
        eps = [s.total_episodes for s in obs.subsets if s.total_episodes is not None]
        frames = [s.total_frames for s in obs.subsets if s.total_frames is not None]
        tasks = [s.total_tasks for s in obs.subsets if s.total_tasks is not None]
        sampled = obs.total_subset_count > len(obs.subsets)
        ep_sum = sum(eps)
        fr_sum = sum(frames)
        tk_sum = sum(tasks)
        if sampled:
            return (
                f"共 {obs.total_subset_count} 个子集；抽样 {len(obs.subsets)} 个子集累计声明 "
                f"{ep_sum:,} 条轨迹、{fr_sum:,} 帧"
            )
        if len(obs.subsets) > 1:
            return (
                f"共 {len(obs.subsets)} 个子集，合计声明 {ep_sum:,} 条轨迹、"
                f"{fr_sum:,} 帧、{tk_sum:,} 个子集任务项"
            )
        tk_part = f"、{tk_sum:,} 个任务索引" if tk_sum else ""
        return f"`meta/info.json` 声明 {ep_sum:,} 条轨迹、{fr_sum:,} 帧{tk_part}"
    if obs.mcap_count > 0:
        return f"共 {obs.mcap_count:,} 个 `.mcap` 录制文件"
    if obs.hdf5_count > 0:
        return f"共 {obs.hdf5_count:,} 个 `.hdf5` 轨迹文件"
    if obs.task_dir_names:
        return f"顶层包含 {len(obs.task_dir_names):,} 个任务/子集目录"
    if obs.receipt is not None and obs.receipt.file_count > 0:
        return f"下载回执校验通过共 {obs.receipt.file_count:,} 个数据文件"
    return "非 LeRobot 结构，未提供顶层 `total_episodes` / `total_frames` 汇总表"


def _extract_existing_subtask_names(existing_subtasks: Mapping[str, object] | None) -> list[str]:
    """从既有 `子任务.json` 的 `tasks[]` 提取已登记任务名，供缺失 `subtask_notes` 时无损补齐。"""
    if existing_subtasks is None:
        return []
    raw_tasks = existing_subtasks.get("tasks")
    if not isinstance(raw_tasks, list):
        return []
    names: list[str] = []
    for item in cast(list[object], raw_tasks):
        if not isinstance(item, dict):
            continue
        tmap = cast(dict[str, object], item)
        disp = tmap.get("display_name") or tmap.get("description") or tmap.get("task_key")
        if isinstance(disp, str) and disp.strip():
            names.append(_clean_utf8(disp.strip()))
    return _dedup_strings(names)


def _infer_hwc(
    shape: tuple[int, ...] | None,
    fmap: JsonObject,
) -> tuple[int | None, int | None, int | None]:
    """兼容 `[H, W, C]` 与 `[C, H, W]` 两种图像张量轴序提取分辨率与通道数。"""
    if shape and len(shape) == 3:
        raw_names = fmap.get("names")
        if isinstance(raw_names, list) and len(raw_names) == 3:
            lower = [str(x).lower() for x in cast(list[object], raw_names)]
            if "height" in lower and "width" in lower:
                h = shape[lower.index("height")]
                w = shape[lower.index("width")]
                c_idx = next(
                    (i for i in range(3) if i not in (lower.index("height"), lower.index("width"))),
                    2,
                )
                return h, w, shape[c_idx]
        if shape[0] in (1, 3, 4) and shape[1] > 8 and shape[2] > 8:
            return shape[1], shape[2], shape[0]
        if shape[2] in (1, 3, 4) and shape[0] > 8 and shape[1] > 8:
            return shape[0], shape[1], shape[2]
    return None, None, None


def _dir_accessible(path: Path) -> bool:
    try:
        return not path.is_symlink() and path.is_dir()
    except OSError:
        return False


def _has_meta_info(path: Path) -> bool:
    try:
        meta = path / "meta"
        info = meta / "info.json"
        return (
            not path.is_symlink()
            and not meta.is_symlink()
            and not info.is_symlink()
            and info.is_file()
        )
    except OSError:
        return False


def _safe_child_dirs(directory: Path, *, limit: int) -> list[Path]:
    """有界只读列出目录下非隐藏、非软链的直接子目录（扫描达到上限即刻中断，绝不遍历海量条目）。"""
    if limit <= 0 or not _dir_accessible(directory):
        return []
    matched_names: list[str] = []
    entry_cap = max(limit * 4, 64)
    match_cap = max(limit * 2, 24)
    try:
        with scan_directory(directory) as entries:
            for idx, entry in enumerate(entries):
                if idx >= entry_cap or len(matched_names) >= match_cap:
                    break
                if entry.name.startswith(".") or entry.name in _STRUCTURAL_DIRS:
                    continue
                if not _entry_is_symlink_or_nondir(entry):
                    matched_names.append(_clean_utf8(entry.name))
    except OSError:
        return []
    matched_names.sort()
    return [directory / name for name in matched_names[:limit]]


def _entry_is_symlink_or_nondir(entry: object) -> bool:
    from os import DirEntry

    de = cast(DirEntry[str], entry)
    try:
        return de.is_symlink() or not de.is_dir(follow_symlinks=False)
    except OSError:
        return True


def _safe_read_text(path: Path, max_bytes: int) -> str:
    try:
        if path.is_symlink() or not path.is_file():
            return ""
        raw = read_bytes_limited(path, max_bytes=max_bytes)
        return _clean_utf8(raw.decode("utf-8-sig", errors="ignore"))
    except OSError:
        return ""


def _safe_read_json(path: Path, max_bytes: int) -> object | None:
    text = _safe_read_text(path, max_bytes)
    if not text:
        return None
    try:
        return cast(object, json.loads(text))
    except ValueError:
        return None


def _clean_task_list(values: Sequence[object]) -> list[str]:
    result: list[str] = []
    for item in values:
        if item is None:
            continue
        text = _clean_utf8(str(item).strip())
        if text and not text.isdigit():
            result.append(text)
        if len(result) >= _MAX_COLLECTED_TASKS:
            break
    return _dedup_strings(result)


def _dedup_strings(items: Sequence[str | None]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if not item:
            continue
        cleaned = _clean_utf8(item.strip())
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def _has_keyword(corpus: str, keyword: str) -> bool:
    """英文短词按词边界或下划线边界匹配以避免子串误命中（如 `can` 不命中 `scan`），中文与多词短语直接匹配。"""
    if any("\u4e00" <= ch <= "\u9fff" for ch in keyword) or " " in keyword:
        return keyword in corpus
    if len(keyword) <= 4 and keyword.isalpha():
        return re.search(rf"(?<![a-z]){re.escape(keyword)}(?![a-z])", corpus) is not None
    return keyword in corpus


def _clean_utf8(value: str) -> str:
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return value.encode("utf-8", "backslashreplace").decode("utf-8")


def _opt_str(value: object) -> str | None:
    if isinstance(value, str):
        cleaned = _clean_utf8(value.strip())
        return cleaned or None
    return None


def _opt_int(value: object) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**63 - 1 else None


def _opt_float(value: object) -> float | None:
    if type(value) in (int, float):
        val = float(cast(int | float, value))
        return val if math.isfinite(val) else None
    return None


def _int_tuple(value: object) -> tuple[int, ...] | None:
    if not isinstance(value, list):
        return None
    nums: list[int] = []
    for item in cast(list[object], value):
        if type(item) is not int or item <= 0:
            return None
        nums.append(item)
    return tuple(nums) if nums else None

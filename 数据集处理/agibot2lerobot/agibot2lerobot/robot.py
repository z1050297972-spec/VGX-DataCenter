"""机器人映射配置（configs/*.toml）：相机、深度图、state/action 由 h5 的哪些数据集按什么顺序拼成、每一维叫什么。

格式说明写在 configs/agibot_g1.toml 的开头。这里只负责读取和校验：未知的键、重名、路径越界都直接报错，
免得写错一个名字被悄悄忽略。
"""

from __future__ import annotations

import hashlib
import os
import re
import string
import tomllib
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from . import fsio
from .report import ToolError

DEFAULT_CONFIG = Path(__file__).resolve().parent.parent / "configs" / "agibot_g1.toml"
DEXHAND_CONFIG = Path(__file__).resolve().parent.parent / "configs" / "agibot_g1_dexhand.toml"
DEXHAND_TASKS = frozenset({"475"})
_NAME = re.compile(r"^[A-Za-z0-9_.]+$")
_DATASET = re.compile(r"^[a-z0-9_]+(/[a-z0-9_]+)+$")
_OUTPUT_INT = (
    "stats_frames", "data_file_size_in_mb", "video_file_size_in_mb", "workers",
    "visual_sample_step", "visual_confirm_steps", "min_episode_frames",
)
_OUTPUT_NONNEG_INT = ("buffer_frames",)
_OUTPUT_FLOAT = (
    "long_static_s", "static_threshold", "window_s", "window_range_threshold",
    "segment_span_threshold", "visual_global_threshold", "visual_patch_threshold", "min_delete_s",
)
_OUTPUT_BOOL = ("skip_depth", "with_subtask_index")
_FORMATS = ("v2.1", "v3.0")
_NAMING_MODES = ("conflict-id", "always-id", "plain")
_TRIM_SCOPES = ("none", "head-tail", "all")


@dataclass(frozen=True)
class Video:
    name: str
    file: str


@dataclass(frozen=True)
class Depth:
    name: str
    dir: str
    pattern: str
    unit_m: float

    def filename(self, frame: int) -> str:
        return self.pattern.format(frame=frame)


@dataclass(frozen=True)
class Source:
    dataset: str
    names: tuple[str, ...]


@dataclass(frozen=True)
class Vector:
    name: str
    sources: tuple[Source, ...]

    @property
    def names(self) -> list[str]:
        return [n for source in self.sources for n in source.names]

    @property
    def widths(self) -> list[int]:
        return [len(source.names) for source in self.sources]


@dataclass(frozen=True)
class RobotConfig:
    robot_type: str
    fps: int
    task: str
    videos: tuple[Video, ...]
    depth: Depth | None
    vectors: tuple[Vector, ...]
    output: dict = field(default_factory=dict)
    path: str = ""
    text: str = ""

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode("utf-8")).hexdigest()

    def vector(self, name: str) -> Vector:
        for vector in self.vectors:
            if vector.name == name:
                return vector
        raise KeyError(name)

    def instruction(self, entry: dict) -> str:
        return self.task.format(task_name=entry.get("task_name", ""), init_scene_text=entry.get("init_scene_text", ""))


def _fail(path: str, message: str) -> ToolError:
    return ToolError(f"配置 {path}：{message}")


def _keys(path: str, where: str, data: dict, required: set[str], optional: set[str] = frozenset()) -> None:
    if not isinstance(data, dict):
        raise _fail(path, f"{where} 必须是表")
    missing, unknown = required - set(data), set(data) - required - set(optional)
    if missing:
        raise _fail(path, f"{where} 缺少 {', '.join(sorted(missing))}")
    if unknown:
        raise _fail(path, f"{where} 有未知的键 {', '.join(sorted(unknown))}")


def _relative(path: str, where: str, value) -> str:
    parts = PurePosixPath(value).parts if isinstance(value, str) else ()
    if not parts or PurePosixPath(value).is_absolute() or ".." in parts:
        raise _fail(path, f"{where} 必须是不含 .. 的相对路径")
    return value


def parse(text: str, path: str = "<内存>") -> RobotConfig:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        raise _fail(path, f"不是合法的 TOML：{error}") from error
    _keys(path, "顶层", data, {"robot_type", "fps", "task", "feature"}, {"output"})
    if not isinstance(data["robot_type"], str) or not data["robot_type"]:
        raise _fail(path, "robot_type 必须是非空字符串")
    fps = data["fps"]
    if isinstance(fps, bool) or not isinstance(fps, int) or fps <= 0:
        raise _fail(path, "fps 必须是正整数")
    if not isinstance(data["task"], str) or not {
        item[1] for item in string.Formatter().parse(data["task"]) if item[1] is not None
    } <= {"task_name", "init_scene_text"}:
        raise _fail(path, "task 只能用 {task_name}、{init_scene_text} 两个占位符")

    output = data.get("output", {})
    _keys(
        path, "[output]", output, set(),
        {*_OUTPUT_INT, *_OUTPUT_NONNEG_INT, *_OUTPUT_FLOAT, *_OUTPUT_BOOL, "format", "naming_mode", "trim_scope"},
    )
    for key in _OUTPUT_INT:
        if key in output and (isinstance(output[key], bool) or not isinstance(output[key], int) or output[key] < 1):
            raise _fail(path, f"[output].{key} 必须是正整数")
    for key in _OUTPUT_NONNEG_INT:
        if key in output and (isinstance(output[key], bool) or not isinstance(output[key], int) or output[key] < 0):
            raise _fail(path, f"[output].{key} 必须是非负整数")
    for key in _OUTPUT_FLOAT:
        if key in output and (
            isinstance(output[key], bool) or not isinstance(output[key], (int, float)) or output[key] <= 0
        ):
            raise _fail(path, f"[output].{key} 必须是正数")
    for key in _OUTPUT_BOOL:
        if key in output and not isinstance(output[key], bool):
            raise _fail(path, f"[output].{key} 必须是 true 或 false")
    if "format" in output and output["format"] not in _FORMATS:
        raise _fail(path, f"[output].format 必须是 {' 或 '.join(_FORMATS)}")
    if "naming_mode" in output and output["naming_mode"] not in _NAMING_MODES:
        raise _fail(path, f"[output].naming_mode 必须是 {'、'.join(_NAMING_MODES)} 之一")
    if "trim_scope" in output and output["trim_scope"] not in _TRIM_SCOPES:
        raise _fail(path, f"[output].trim_scope 必须是 {'、'.join(_TRIM_SCOPES)} 之一")

    videos, vectors, depth, seen = [], [], None, set()
    if not isinstance(data["feature"], list) or not data["feature"]:
        raise _fail(path, "至少要有一个 [[feature]]")
    for number, item in enumerate(data["feature"], 1):
        where = f"第 {number} 个 [[feature]]"
        if not isinstance(item, dict) or item.get("type") not in ("video", "depth", "vector"):
            raise _fail(path, f"{where} 的 type 必须是 video、depth 或 vector")
        name = item.get("name")
        if not isinstance(name, str) or not _NAME.match(name):
            raise _fail(path, f"{where} 的 name 只能用字母、数字、下划线和点")
        if name in seen:
            raise _fail(path, f"feature 重名：{name}")
        seen.add(name)
        if item["type"] == "video":
            _keys(path, where, item, {"name", "type", "file"})
            videos.append(Video(name, _relative(path, f"{where} 的 file", item["file"])))
        elif item["type"] == "depth":
            _keys(path, where, item, {"name", "type", "dir", "pattern", "unit_m"})
            if depth is not None:
                raise _fail(path, "只能有一个 depth feature")
            pattern = item["pattern"]
            placeholders = [f[1] for f in string.Formatter().parse(pattern) if f[1] is not None] \
                if isinstance(pattern, str) else None
            if placeholders != ["frame"] or "/" in pattern:
                raise _fail(path, f"{where} 的 pattern 必须是只含一个 {{frame}} 占位符的文件名")
            unit = item["unit_m"]
            if isinstance(unit, bool) or not isinstance(unit, (int, float)) or not unit > 0:
                raise _fail(path, f"{where} 的 unit_m 必须是正数")
            depth = Depth(name, _relative(path, f"{where} 的 dir", item["dir"]), pattern, float(unit))
        else:
            _keys(path, where, item, {"name", "type", "sources"})
            if not isinstance(item["sources"], list) or not item["sources"]:
                raise _fail(path, f"{where} 的 sources 不能为空")
            sources, datasets = [], set()
            for index, source in enumerate(item["sources"], 1):
                swhere = f"{where} 的第 {index} 个 source"
                _keys(path, swhere, source, {"dataset", "names"})
                if not isinstance(source["dataset"], str) or not _DATASET.match(source["dataset"]):
                    raise _fail(path, f"{swhere} 的 dataset 应形如 state/joint/position")
                if source["dataset"] in datasets:
                    raise _fail(path, f"{where} 里 {source['dataset']} 出现了两次")
                datasets.add(source["dataset"])
                names = source["names"]
                if not isinstance(names, list) or not names or not all(isinstance(n, str) and n for n in names):
                    raise _fail(path, f"{swhere} 的 names 必须是非空字符串列表")
                sources.append(Source(source["dataset"], tuple(names)))
            vector = Vector(name, tuple(sources))
            if len(set(vector.names)) != len(vector.names):
                raise _fail(path, f"{where}（{name}）的维度名有重复")
            vectors.append(vector)
    if not vectors:
        raise _fail(path, "至少要有一个 vector feature")
    return RobotConfig(data["robot_type"], fps, data["task"], tuple(videos), depth, tuple(vectors),
                       dict(output), path, text)


def load(path: str | Path | None = None, task_id: str | None = None) -> RobotConfig:
    """读配置文件；不给路径时，任务 475 自动选用灵巧手配置，其余任务选用默认夹爪配置。"""
    if path:
        resolved = Path(path)
    elif task_id is not None and str(task_id) in DEXHAND_TASKS:
        resolved = DEXHAND_CONFIG
    else:
        resolved = DEFAULT_CONFIG
    try:
        text = fsio.read_bytes(resolved).decode("utf-8")
    except (OSError, UnicodeDecodeError) as error:
        raise ToolError(f"读不了配置 {resolved}：{error}") from error
    return parse(text, os.fspath(resolved))

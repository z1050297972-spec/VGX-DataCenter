"""托管工具的原生集读边界；不写数据或依赖平台解释器中的 h5py。"""

import hashlib
import json
import math
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from importlib import import_module
from pathlib import Path
from typing import Any

from ._io import open_regular
from ._spec import (
    COLOR_NAMES,
    DEPTH_NAMES,
    DIAGNOSTIC_TEXT,
    MAX_CAMERA_REFERENCES,
    MAX_EPISODE_FRAMES,
    MAX_EPISODE_NUMBER,
    MAX_EPISODES,
    MAX_HDF5_BYTES,
    POSE_NAMES,
)

# HDF5 的 Python 扩展只由工具环境提供；RDP 不能装载一个不同版本的 h5py。
_h5py = import_module("h5py")
_np = import_module("numpy")
_CAMERA_FIELDS = tuple(
    (mode, cam, f"observation.{prefix}.{cam}")
    for mode, names, prefix in (("color", COLOR_NAMES, "images"), ("depth", DEPTH_NAMES, "depths"))
    for cam in names
)
# 目录里的无关条目也消耗枚举资源，不允许无界扫描。
_MAX_ROOT_ENTRIES = MAX_EPISODES * 16
_MAX_TASK_VALUES = 256
_MAX_TASK_LENGTH = 200
_BATCH_REFERENCES = 256


class InputProblemError(ValueError):
    """整体输入不满足目录或资源预算。"""


class DriftError(ValueError):
    """同一次读取期间发现输入变化，不能把它当成固定坏集。"""


@dataclass(frozen=True)
class Evidence:
    """一集证据；工具协议只允许输出这些字段。

    Attributes:
        episode_number: 源集数字编号。
        frame_count: 可验证的对齐帧数；未知时为空。
        input_bytes: HDF5 与不重复引用的相机原文件字节数；未知时为空。
        hdf5_sha256: 实际被读取的 HDF5 摘要；未知时为空。
        snapshot_sha256: HDF5 摘要与相机路径、大小、mtime 纳秒的摘要；未知时为空。
        issue: 致命问题，最多 DIAGNOSTIC_TEXT 字符；完整可转换时为空。
    """

    episode_number: int
    frame_count: int | None = None
    input_bytes: int | None = None
    hdf5_sha256: str | None = None
    snapshot_sha256: str | None = None
    issue: str | None = None


@dataclass(frozen=True)
class Episode:
    """从同一个文件描述符验证过的原生数据；像素用 open_regular 延迟读。

    Attributes:
        evidence: 本次读取证据。
        values: 左右交替的位姿 (N, 6) 与角度 (N, 1) 数组；预检不保留。
        paths: LeRobot 特征名到相对本集、按行排序的图片路径；预检不保留。
        task: 通过文本验证的原生任务，或登记兜底。
    """

    evidence: Evidence
    values: tuple[Any, ...] = ()
    paths: dict[str, list[str]] | None = None
    task: str = ""


def _safe_text(value: str) -> bool:
    """避免终端控制符或不可打印任务进入日志和 Parquet。"""
    return bool(value) and value.isprintable()


def valid_task(text: str) -> bool:
    """拒绝误作自然语言的采集机文件路径和空值。"""
    return (
        1 <= len(text) <= _MAX_TASK_LENGTH
        and text == text.strip()
        and _safe_text(text)
        and text.lower() != "null"
        and not text.lower().endswith(".npy")
        and not Path(text).is_absolute()
    )


def _names(root: Path) -> tuple[int, ...]:
    """按数值枚举，保留命名正确但不可访问的候选集供用户剔除。"""
    numbers: list[int] = []
    with os.scandir(root) as entries:
        for count, entry in enumerate(entries, 1):
            if count > _MAX_ROOT_ENTRIES:
                raise InputProblemError("Pika 源目录条目超限")
            match = re.fullmatch(r"episode([0-9]+)", entry.name)
            if not match:
                continue
            suffix = match[1]
            if (
                len(suffix) > 10
                or (len(suffix) > 1 and suffix.startswith("0"))
                or int(suffix) > MAX_EPISODE_NUMBER
            ):
                raise InputProblemError("Pika 源目录含不规范或越界的数字集号")
            numbers.append(int(suffix))
            if len(numbers) > MAX_EPISODES:
                raise InputProblemError("Pika 源集数超限")
    if not numbers:
        raise InputProblemError("Pika 源目录没有 episodeN")
    return tuple(sorted(numbers))


def parse_numbers(text: str) -> tuple[int, ...]:
    """只接受规范且升序的 CSV；不给外部参数 shell 或路径语义。"""
    fields = text.split(",", MAX_EPISODES)
    if len(fields) > MAX_EPISODES or any(
        not re.fullmatch(r"0|[1-9][0-9]{0,9}", field) for field in fields
    ):
        raise InputProblemError("Pika 保留集必须使用规范数字集号")
    numbers = tuple(map(int, fields))
    if numbers != tuple(sorted(set(numbers))) or numbers[-1] > MAX_EPISODE_NUMBER:
        raise InputProblemError("Pika 保留集必须不重复，按数值升序且不越界")
    return numbers


def _dataset(h5: Any, key: str, *, optional: bool = False) -> Any:
    """先检查链接类型再解引用，逐层拒绝软/外部链接及跨文件存储。"""
    node = h5
    for part in key.split("/"):
        if not isinstance(node, _h5py.Group):
            if optional:
                return None
            raise ValueError(f"HDF5 字段的父节点不是组：{key}")
        link = node.get(part, getlink=True)
        if link is None and optional:
            return None
        if not isinstance(link, _h5py.HardLink):
            raise ValueError(f"HDF5 字段缺失或不是本文件硬链接：{key}")
        node = node[part]
        # 可选任务字段也不允许隐藏跨文件存储，即使路径中间是无效类型。
        if isinstance(node, _h5py.Dataset) and (node.is_virtual or node.external):
            raise ValueError(f"HDF5 字段引用了外部数据：{key}")
    if not isinstance(node, _h5py.Dataset):
        if optional:
            return None
        raise ValueError(f"HDF5 字段不是数据集：{key}")
    return node


def _task(h5: Any, fallback: str) -> str:
    """两个候选都先过链接检查，再按优先级流式解析有效文本。"""
    candidates = tuple(
        _dataset(h5, name, optional=True)
        for name in ("instructions/full_instructions/text", "instruction")
    )
    for node in candidates:
        if (
            node is None
            or node.shape is None
            or (
                not _h5py.check_string_dtype(node.dtype) or math.prod(node.shape) > _MAX_TASK_VALUES
            )
        ):
            continue
        indices: Iterator[Any] = iter([()]) if node.shape == () else _np.ndindex(node.shape)
        for index in indices:
            try:
                value = node.asstr(encoding="utf-8")[index].strip()
            except (UnicodeError, TypeError, AttributeError):
                continue
            if valid_task(value):
                return str(value)
    return fallback


def _camera_relative(episode: str, mode: str, camera: str, text: str) -> str:
    """只重定位松灵旧采集机的精确前缀，绝不尝试打开旧绝对路径。"""
    base = f"camera/{mode}/{camera}/"
    historic = f"/home/agilex/data/{episode}/"
    relative = text.removeprefix(historic)
    name = relative.removeprefix(base)
    if (
        not relative.startswith(base)
        or not _safe_text(name)
        or name in {".", ".."}
        or "/" in name
        or len(name.encode("utf-8")) > 255
    ):
        raise ValueError(f"相机路径不属于本集的 {base}")
    return relative


def _stat_key(info: os.stat_result) -> tuple[int, int]:
    """按合同绑定大小和纳秒修改时间；这不是图片内容哈希。"""
    return info.st_size, info.st_mtime_ns


def _numeric(h5: Any, frames: int) -> tuple[Any, ...]:
    """纯数值字段先核对类型及形状，避免读取错误形状或对象数组。"""
    values: list[Any] = []
    for arm in POSE_NAMES:
        for key, shapes in (
            (f"localization/pose/{arm}", ((frames, 6),)),
            (f"gripper/encoderAngle/{arm}", ((frames,), (frames, 1))),
        ):
            node = _dataset(h5, key)
            if node.shape not in shapes or node.dtype.kind not in "fiu":
                raise ValueError(f"HDF5 形状或数值类型不符：{key}")
            value = node[()]
            if not _np.isfinite(value).all():
                raise ValueError(f"HDF5 字段存在非有限值：{key}")
            values.append(value.reshape(frames, -1))
    return tuple(values)


def _pictures(
    h5: Any, ep: Path, frames: int, *, keep_paths: bool
) -> tuple[dict[str, tuple[int, int]], dict[str, list[str]]]:
    """全量只验证引用是否可读；转换才解码，不用 metadata 假判清晰度。"""
    evidence: dict[str, tuple[int, int]] = {}
    paths: dict[str, list[str]] = {}
    for mode, cam, feature in _CAMERA_FIELDS:
        key = f"camera/{mode}/{cam}"
        node = _dataset(h5, key)
        if node.shape != (frames,) or not _h5py.check_string_dtype(node.dtype):
            raise ValueError(f"HDF5 相机路径字段不符：{key}")
        strings = node.asstr(encoding="utf-8")
        decoded: list[str] = []
        for start in range(0, frames, _BATCH_REFERENCES):
            for item in strings[start : min(start + _BATCH_REFERENCES, frames)]:
                relative = _camera_relative(ep.name, mode, cam, item)
                if relative not in evidence:
                    with open_regular(ep, relative) as stream:
                        evidence[relative] = _stat_key(os.fstat(stream.fileno()))
                if keep_paths:
                    decoded.append(relative)
        if keep_paths:
            paths[feature] = decoded
    return evidence, paths


def inspect_episode(root: Path, number: int, fallback: str, *, for_conversion: bool) -> Episode:
    """同一文件描述符哈希前后均核对，再核对相机引用证据。"""
    ep = root / f"episode{number}"
    with open_regular(ep, "data.hdf5") as raw:
        before = os.fstat(raw.fileno())
        if not 0 < before.st_size <= MAX_HDF5_BYTES:
            raise ValueError("data.hdf5 空或超过读取上限")
        digest = hashlib.file_digest(raw, "sha256").hexdigest()
        raw.seek(0)
        with _h5py.File(raw, "r") as h5:
            size = _dataset(h5, "size")
            # 历史录制器有 1 元素数组；不容许浮点值或 >1 个元素。
            if size.shape not in ((), (1,)) or size.dtype.kind not in "iu":
                raise ValueError("HDF5 size 必须是整数标量或单元素整数数组")
            frames = int(size[()].item())
            if not 1 <= frames <= MAX_EPISODE_FRAMES:
                raise ValueError("HDF5 size 超出支持帧数")
            values = _numeric(h5, frames)
            task = _task(h5, fallback)
            evidence, paths = _pictures(h5, ep, frames, keep_paths=for_conversion)
        raw.seek(0)
        if hashlib.file_digest(raw, "sha256").hexdigest() != digest or _stat_key(
            os.fstat(raw.fileno())
        ) != _stat_key(before):
            raise DriftError(f"{ep.name} 的 HDF5 在读取中变化")
    fingerprint = hashlib.sha256(digest.encode("ascii"))
    for name, signature in sorted(evidence.items()):
        fingerprint.update(json.dumps([name, *signature], separators=(",", ":")).encode("utf-8"))
        fingerprint.update(b"\n")
    snapshot = Evidence(
        number,
        frames,
        before.st_size + sum(size for size, _ in evidence.values()),
        digest,
        fingerprint.hexdigest(),
    )
    return Episode(
        snapshot, values if for_conversion else (), paths if for_conversion else None, task
    )


def scan(root: Path, numbers: tuple[int, ...] | None, fallback: str) -> list[dict[str, object]]:
    """扫描全量或只扫描已选集；任何漂移均拒绝交付可提交结果。"""
    if (
        not root.is_absolute()
        or root.resolve(strict=True) != root
        or not stat.S_ISDIR(root.stat().st_mode)
    ):
        raise InputProblemError("Pika 源不是无链接的规范绝对目录")
    chosen = _names(root) if numbers is None else numbers

    def rows(*, progress: bool) -> list[Evidence]:
        result: list[Evidence] = []
        references = 0
        for done, number in enumerate(chosen, 1):
            try:
                item = inspect_episode(root, number, fallback, for_conversion=False).evidence
            except DriftError:
                raise
            except (OSError, ValueError, RuntimeError) as error:
                message = " ".join(str(error).split())
                item = Evidence(number, issue=(message or type(error).__name__)[:DIAGNOSTIC_TEXT])
            references += (item.frame_count or 0) * len(_CAMERA_FIELDS)
            if references > MAX_CAMERA_REFERENCES:
                raise InputProblemError("Pika 相机路径总数超限")
            result.append(item)
            if progress:
                emit("preview" if numbers is None else "scan", done, len(chosen))
        return result

    # 两遍同一规则：目录内大小、图片元信息或 HDF5 替换不能产生成功预览。
    first = rows(progress=False)
    if first != rows(progress=True) or (numbers is None and chosen != _names(root)):
        raise DriftError("Pika 源集或引用文件在扫描中变化")
    return [asdict(item) for item in first]


def emit(stage: str, done: int, total: int) -> None:
    """仅在一集完成后报告进度；一行是一条独立 JSON。"""
    import sys

    sys.stderr.write(json.dumps(dict(event="progress", stage=stage, done=done, total=total)) + "\n")
    sys.stderr.flush()

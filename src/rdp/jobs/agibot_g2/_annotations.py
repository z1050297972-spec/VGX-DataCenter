"""从原集重建标注；标准库二分在精确序列上投影闭区间，不使用最近帧吸附。"""

from bisect import bisect_left, bisect_right
from dataclasses import dataclass

from rdp.jobs.agibot_g2._io import obj
from rdp.jobs.datasets.types import JsonObject, JsonValue


@dataclass(frozen=True)
class FrameMap:
    """集内原帧投影。

    Attributes:
        kept: 严格递增且非空的保留原帧。
        before: 原始帧数。
    """

    kept: tuple[int, ...]
    before: int

    def __post_init__(self) -> None:
        """先验证序列，再允许对任一标注做二分。"""
        if (
            not self.kept
            or self.kept[0] < 0
            or self.kept[-1] >= self.before
            or any(a >= b for a, b in zip(self.kept, self.kept[1:], strict=False))
        ):
            raise ValueError("原帧映射重复、乱序、为空或越界")

    def coordinate(self, value: JsonValue) -> int:
        """布尔标志不是帧号，拒绝隐式整数转换。"""
        if type(value) is not int or not 0 <= value < self.before:
            raise ValueError("非法原集帧坐标")
        return value

    def tail_coordinate(self, value: JsonValue) -> int:
        """兼容 AgiBot 2026 原标注半开末尾或上游截断尾坐标（>= before 夹紧到末帧），仍拒绝布尔与负数。"""
        if type(value) is not int or value < 0:
            raise ValueError("非法原集帧坐标")
        return min(value, self.before - 1)

    def point(self, value: JsonValue) -> int:
        """受保护点必须确实保留，不能投影到相邻帧。"""
        frame = self.coordinate(value)
        at = bisect_left(self.kept, frame)
        if at == len(self.kept) or self.kept[at] != frame:
            raise ValueError(f"删除命中受保护原帧 {frame}")
        return at

    def interval(self, item: JsonObject, keys: tuple[str, str], *, protected: bool) -> JsonObject:
        """普通区间取交集；受保护区间连内部一帧也不能丢。"""
        raw_first, raw_last = item[keys[0]], item[keys[1]]
        if (
            type(raw_first) is not int
            or type(raw_last) is not int
            or raw_first < 0
            or raw_last < raw_first
        ):
            raise ValueError("非法原集帧坐标")
        # AgiBot 2026 原标注常按半开区间把段尾写为总帧数，少数集因上游截断略大于总帧数；
        # 与 agibot2026.cleaning.build_protected_mask / _remap_index 一致，在实帧上界 before - 1 夹紧。
        first = self.coordinate(raw_first) if protected else min(raw_first, self.before - 1)
        last = min(raw_last, self.before - 1)
        lo, hi = bisect_left(self.kept, first), bisect_right(self.kept, last)
        if lo >= hi or (protected and hi - lo != last - first + 1):
            raise ValueError("区间无剩余帧或受保护区间有缺帧")
        return {**item, keys[0]: lo, keys[1]: hi - 1}


def _sequence(value: JsonValue) -> list[JsonValue]:
    """非数组不能静默丢弃。"""
    if not isinstance(value, list):
        raise ValueError("标注应为列表")
    return value


def _single(value: JsonValue, frames: FrameMap) -> JsonValue:
    """字典保留类型与所有负载，只替换 frame。"""
    if isinstance(value, dict):
        return {**value, "frame": frames.point(value["frame"])}
    return frames.point(value)


def _key_frames(item: JsonObject, frames: FrameMap) -> JsonObject:
    """与工具规则一致：全任务范围可投影，其他 dual 视为受保护。"""
    if "single" in item:
        item["single"] = [_single(v, frames) for v in _sequence(item["single"])]
    if "dual" in item:
        item["dual"] = [
            frames.interval(
                obj(v), ("start", "end"), protected=obj(v).get("frame_type_name") != "Task Frame"
            )
            for v in _sequence(item["dual"])
        ]
    return item


def _take_over(value: JsonValue, frames: FrameMap) -> JsonValue:
    """只重建显式接管帧范围；数值标志或其他非帧负载原样保留。"""
    if isinstance(value, list):
        return [_take_over(v, frames) for v in value]
    if isinstance(value, dict) and ("start" in value or "end" in value):
        return frames.interval(value, ("start", "end"), protected=True)
    return value


def _instructions(value: JsonValue, frames: FrameMap) -> list[JsonValue]:
    """指令起止可随裁剪收缩；集内成功帧不可删，越过集尾的半开末尾哨兵随裁剪后段尾收束。"""
    result: list[JsonValue] = []
    for segment in _sequence(value):
        raw = obj(segment)
        entry = frames.interval(raw, ("start_frame_index", "end_frame_index"), protected=False)
        if "success_frame_index" in raw:
            raw_success = raw["success_frame_index"]
            if type(raw_success) is not int or raw_success < 0:
                raise ValueError("非法原集帧坐标")
            if raw_success >= frames.before:
                # 真实受保护成功事件位于 key_frame.dual；此处 >= before 仅为上游半开/截断段尾哨兵，
                # 只在它与原 end_frame_index 相等时随裁剪后段尾收束，避免尾裁静止帧时误阻断。
                if raw_success != raw["end_frame_index"]:
                    raise ValueError("非法原集帧坐标")
                entry["success_frame_index"] = entry["end_frame_index"]
            else:
                entry["success_frame_index"] = frames.point(raw_success)
        result.append(entry)
    return result


def rebuild(src: JsonObject, dst: JsonObject, ids: tuple[str, str], frames: FrameMap) -> None:
    """源集是标注的唯一依据，绝不再次对裁后坐标平移。"""
    for field in ("key_frame", "take_over", "instruction_segments"):
        if field not in src:
            continue
        entries = obj(src[field])
        target = obj(dst[field])
        if ids[0] not in entries:
            if ids[1] in target:
                raise ValueError("产物含无对应来源的标注")
            continue
        value = entries[ids[0]]
        if field == "key_frame":
            mapped = _key_frames(obj(value), frames)
        elif field == "take_over":
            mapped = _take_over(value, frames)
        else:
            mapped = _instructions(value, frames)
        target[ids[1]] = mapped

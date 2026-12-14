"""逐集数值检查（给数据中心的清洗预览用）。

判定口径照搬数据中心 M4.5 的 MCAP 清洗（rdp/jobs/cleaning/_checks.py），只是数据换成 h5 的逐帧数组：

- non_finite：该特征任一维出现 NaN/Inf 的帧数。
- joint_limit：配置了 limits 的来源超出上下限的帧数（NaN 不算超限）。
- action_jump：跳变特征里配置了 jump_threshold 的来源，相邻帧任一维变化 > 阈值的帧数。
- entire_static：静止特征里配置了 static_threshold 的维度，全部有限且整段极差都 < 阈值。
- long_static：相邻帧所有受检维度变化都 < 阈值视为静止；连续静止从首帧到末帧的时长 ≥ long_static_s 记一段。

时间都按 frame_index / fps，相对本集第一帧，单位秒。这里只报事实（次数、首次时间、前 10 段区间），
严重程度和默认处理由调用方按规则决定。
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from .report import ToolError
from .robot import RobotConfig

RANGE_LIMIT = 10


@dataclass(frozen=True)
class SourceRule:
    field: str
    static_threshold: float | None = None
    jump_threshold: float | None = None
    limits: tuple[tuple[float, float], ...] | None = None


@dataclass(frozen=True)
class Rules:
    static_feature: str
    long_static_s: float
    jump_feature: str
    sources: tuple[SourceRule, ...]


def _number(value, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        raise ToolError(f"清洗规则 {where} 必须是非负有限数")
    return float(value)


def parse_rules(data: dict, robot: RobotConfig) -> Rules:
    """校验并读取规则文件（TOML 已解析成 dict）。未知字段直接拒绝，免得写错名字被悄悄忽略。

    feature 必须是机器人配置里的 vector feature，field 必须是这些 feature 用到的 h5 数据集。
    """
    features = {vector.name for vector in robot.vectors}
    known_fields = {source.dataset for vector in robot.vectors for source in vector.sources}
    if data.get("schema_version") != 1:
        raise ToolError("清洗规则 schema_version 必须是 1")
    extra = set(data) - {"schema_version", "static", "jump", "source"}
    if extra:
        raise ToolError(f"清洗规则有未知的段：{', '.join(sorted(extra))}")
    static, jump = data.get("static") or {}, data.get("jump") or {}
    if set(static) - {"feature", "long_static_s"} or set(jump) - {"feature"}:
        raise ToolError("清洗规则 [static] / [jump] 有未知字段")
    for section, value in (("static", static.get("feature")), ("jump", jump.get("feature"))):
        if value not in features:
            raise ToolError(f"清洗规则 [{section}].feature 必须是机器人配置里的 {' 或 '.join(sorted(features))}")
    sources = []
    for number, item in enumerate(data.get("source") or [], 1):
        if set(item) - {"field", "static_threshold", "jump_threshold", "limits"}:
            raise ToolError(f"清洗规则第 {number} 个 [[source]] 有未知字段")
        if item.get("field") not in known_fields:
            raise ToolError(f"清洗规则第 {number} 个 [[source]] 的 field 必须是 {', '.join(sorted(known_fields))} 之一")
        limits = item.get("limits")
        if limits is not None:
            if not isinstance(limits, list) or not all(
                isinstance(pair, list) and len(pair) == 2 and all(isinstance(v, (int, float)) for v in pair)
                and pair[0] <= pair[1] for pair in limits
            ):
                raise ToolError(f"清洗规则第 {number} 个 [[source]] 的 limits 必须是 [[下限, 上限], ...]")
            limits = tuple((float(a), float(b)) for a, b in limits)
        sources.append(SourceRule(
            item["field"],
            None if item.get("static_threshold") is None else _number(item["static_threshold"], f"第 {number} 个 static_threshold"),
            None if item.get("jump_threshold") is None else _number(item["jump_threshold"], f"第 {number} 个 jump_threshold"),
            limits,
        ))
    if len({s.field for s in sources}) != len(sources):
        raise ToolError("清洗规则里同一个 field 出现了两次")
    return Rules(static["feature"], _number(static.get("long_static_s", 3.0), "[static].long_static_s"),
                 jump["feature"], tuple(sources))


def _columns(robot: RobotConfig, feature: str) -> dict[str, slice]:
    """特征里每个 h5 数据集占哪几列。"""
    out, start = {}, 0
    for source in robot.vector(feature).sources:
        out[source.dataset] = slice(start, start + len(source.names))
        start += len(source.names)
    return out


def _issue(check: str, feature: str, frames: list[int], fps: int, ranges: list[list[float]] | None = None) -> dict:
    return {"check": check, "feature": feature, "count": len(frames) if ranges is None else len(ranges),
            "first_time_s": frames[0] / fps if frames else 0.0, "ranges": (ranges or [])[:RANGE_LIMIT]}


def check_episode(arrays: dict[str, np.ndarray], rules: Rules, robot: RobotConfig) -> list[dict]:
    """arrays 以向量特征名为键（raw.load_vectors 的结果）。返回问题列表，没问题为空。"""
    fps = robot.fps
    issues: list[dict] = []
    for feature, values in arrays.items():
        values = np.asarray(values, dtype=np.float64)
        columns = _columns(robot, feature)
        mine = [s for s in rules.sources if s.field in columns]

        bad = ~np.isfinite(values).all(axis=1)
        if bad.any():
            issues.append(_issue("non_finite", feature, np.flatnonzero(bad).tolist(), fps))

        limited = [s for s in mine if s.limits is not None]
        if limited:
            outside = np.zeros(len(values), dtype=bool)
            for source in limited:
                block = values[:, columns[source.field]]
                if block.shape[1] != len(source.limits):
                    raise ToolError(f"{source.field} 有 {block.shape[1]} 维，limits 给了 {len(source.limits)} 组")
                low = np.array([a for a, _ in source.limits])
                high = np.array([b for _, b in source.limits])
                outside |= ((block < low) | (block > high)).any(axis=1)
            if outside.any():
                issues.append(_issue("joint_limit", feature, np.flatnonzero(outside).tolist(), fps))

        if feature == rules.jump_feature and len(values) > 1:
            jumped = np.zeros(len(values), dtype=bool)
            for source in (s for s in mine if s.jump_threshold is not None):
                block = values[:, columns[source.field]]
                with np.errstate(invalid="ignore"):
                    jumped[1:] |= (np.abs(np.diff(block, axis=0)) > source.jump_threshold).any(axis=1)
            if jumped.any():
                issues.append(_issue("action_jump", feature, np.flatnonzero(jumped).tolist(), fps))

        if feature == rules.static_feature:
            issues.extend(_static(values, columns, mine, rules, feature, fps))
    return issues


def _static(values: np.ndarray, columns: dict[str, slice], sources: list[SourceRule], rules: Rules,
            feature: str, fps: int) -> list[dict]:
    selected = [s for s in sources if s.static_threshold is not None]
    if not selected or len(values) == 0:
        return []
    block = np.hstack([values[:, columns[s.field]] for s in selected])
    thresholds = np.concatenate([np.full(columns[s.field].stop - columns[s.field].start, s.static_threshold)
                                 for s in selected])
    if block.shape[1] == 0:
        return []
    issues = []
    finite = bool(np.isfinite(block).all())
    if finite and bool((block.max(axis=0) - block.min(axis=0) < thresholds).all()):
        issues.append({"check": "entire_static", "feature": feature, "count": len(block),
                       "first_time_s": 0.0, "ranges": []})
    with np.errstate(invalid="ignore"):
        still = (np.abs(np.diff(block, axis=0)) < thresholds).all(axis=1) if len(block) > 1 else np.zeros(0, bool)
    ranges: list[list[float]] = []
    count = 0
    run_start = 0
    for step, is_still in enumerate(still.tolist(), 1):  # step 是当前帧号
        if not is_still:
            if (step - 1 - run_start) / fps >= rules.long_static_s:
                count += 1
                if len(ranges) < RANGE_LIMIT:
                    ranges.append([run_start / fps, (step - 1) / fps])
            run_start = step
    end = len(block) - 1
    if (end - run_start) / fps >= rules.long_static_s:
        count += 1
        if len(ranges) < RANGE_LIMIT:
            ranges.append([run_start / fps, end / fps])
    if count:
        issues.append({"check": "long_static", "feature": feature, "count": count,
                       "first_time_s": ranges[0][0], "ranges": ranges})
    return issues

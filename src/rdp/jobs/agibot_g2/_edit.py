"""worker 的区间重冻结。每次编辑使用独立文件，SQLite 发布的证据决定 clean 消费哪一版。"""

import copy
import hashlib
import json
import tomllib
from dataclasses import replace
from typing import Any

from rdp.jobs.agibot_g2 import _freeze
from rdp.jobs.agibot_g2._annotations import FrameMap, rebuild
from rdp.jobs.agibot_g2._build import has_depth
from rdp.jobs.agibot_g2._io import metadata, obj
from rdp.jobs.agibot_g2._plans import Native
from rdp.jobs.agibot_g2._runtime import raw
from rdp.jobs.agibot_g2.evidence import FrozenEvidence, PreparedSubset, ToolIdentity, Workspace
from rdp.jobs.agibot_g2.report import EditJob, G2EpisodeIntervalEdit
from rdp.jobs.conversion.check_models import LeRobotInfo
from rdp.jobs.datasets.types import JsonObject
from rdp.jobs.downloads._ingest_receipt import atomic_json


def _change(
    ep: dict[str, Any],
    edit: G2EpisodeIntervalEdit,
    info: JsonObject,
    minimum: int,
    *,
    preserve_depth: bool,
) -> None:
    """以单调区间构造保留序列，保护规则全部通过后才替换本内存副本中的数字。"""
    length: int = ep["frames"]
    cursor = 0
    kept: list[int] = []
    for a, b in edit.delete_ranges:
        if not 0 <= a <= b < length:
            raise ValueError("删除区间越界或终点早于起点")
        if a < cursor:
            raise ValueError("删除区间重叠或顺序不符")
        kept.extend(range(cursor, a))
        cursor = b + 1
    kept.extend(range(cursor, length))
    if edit.delete_ranges and len(kept) < minimum:
        raise ValueError(f"规则要求最少保留 {minimum} 帧")
    if edit.delete_ranges and preserve_depth:
        raise ValueError("裁剪深度视频无法保证无损保留")
    frames = FrameMap(tuple(kept), length)
    key = str(edit.source_episode)
    # 自动清洗能收缩普通指令区间；人工编辑还必须保护其显式起止事件。
    instructions = obj(info.get("instruction_segments", {})).get(key, [])
    if not isinstance(instructions, list):
        raise ValueError("指令标注格式不符")
    for item in instructions:
        entry = obj(item)
        for field in ("start_frame_index", "end_frame_index"):
            frames.point(frames.tail_coordinate(entry[field]))
    rebuild(copy.deepcopy(info), copy.deepcopy(info), (key, "0"), frames)
    ep.setdefault("original_delete_ranges", ep["delete_ranges"])
    ep.update(
        manual_edits=True,
        delete_ranges=list(edit.delete_ranges),
        deleted_frames=length - len(kept),
        remaining_frames=len(kept),
    )


def _write(
    material: PreparedSubset,
    edits: dict[int, G2EpisodeIntervalEdit],
    tool: ToolIdentity,
    work: Workspace,
    job_id: int,
) -> PreparedSubset:
    """先在内存核对同子集的整批目标，再建立独立候选版本，原始复核图仍在原目录。"""
    dest = _freeze.folder(work, material.task_key, material.relative_dir)
    data = json.loads(raw(_freeze.verify_file(dest, material), 64 * 1024 * 1024))
    (sub,) = data["subsets"]
    episodes = {ep["episode_index"]: ep for ep in sub["episodes"]}
    if edits.keys() - episodes.keys():
        raise ValueError("指定原集不属于冻结子集")
    info = metadata(material.root / "meta/info.json")
    depth = work.depth == "keep" and has_depth(LeRobotInfo.model_validate(info))
    minimum = tomllib.loads(tool.rules.decode())["trim"]["min_episode_frames"]
    for idx, edit in edits.items():
        _change(episodes[idx], edit, info, minimum, preserve_depth=depth)
    deleted = sum(ep["deleted_frames"] for ep in episodes.values())
    sub.update(
        deleted_frames=deleted,
        episodes_with_cuts=sum(bool(ep["delete_ranges"]) for ep in episodes.values()),
        deleted_ratio_percent=round(100 * deleted / max(1, sub["total_frames"]), 2),
    )
    updated = replace(material, revision=job_id)
    candidate = _freeze.verify_file(dest, updated)
    candidate.parent.mkdir(parents=True, exist_ok=False)
    atomic_json(candidate, json.dumps(data, ensure_ascii=False, allow_nan=False))
    return replace(
        updated, verify_sha256=hashlib.sha256(raw(candidate, 64 * 1024 * 1024)).hexdigest()
    )


def revise(value: FrozenEvidence, request: EditJob, work: Workspace, job_id: int) -> FrozenEvidence:
    """校验目标可执行性，按原遍历顺序重建各子集计划、图片清单和整份摘要。"""
    targets: dict[tuple[str, str], dict[int, G2EpisodeIntervalEdit]] = {}
    editable = {
        (t.task_key, s.relative_dir) for t in value.report.tasks if t.executable for s in t.subsets
    }
    for edit in request.edits:
        key = (edit.task_key, edit.subset_dir)
        changes = targets.setdefault(key, {})
        if key not in editable or edit.source_episode in changes:
            raise ValueError("编辑目标重复或不属于可执行任务")
        changes[edit.source_episode] = edit
    tools = dict(value.tools)
    images: dict[str, bytes] = {}
    plans = {}
    materials: list[PreparedSubset] = []
    for material in value.subsets:
        key = (material.task_key, material.relative_dir)
        dest = _freeze.folder(work, *key)
        tool = tools[material.task_key]
        if edits := targets.get(key):
            material = _write(material, edits, tool, work, job_id)
        materials.append(material)
        plans[key] = Native(material.root, dest, tool, images).read(
            _freeze.verify_file(dest, material), manual=material.revision is not None
        )
    tasks = tuple(
        t.model_copy(
            update={
                "subsets": tuple(
                    s.model_copy(update={"episodes": plans[t.task_key, s.relative_dir]})
                    for s in t.subsets
                )
            }
        )
        for t in value.report.tasks
    )
    view = value.report.model_copy(update={"tasks": tasks})
    updated = replace(
        value,
        report=view,
        subsets=tuple(materials),
        sheets=tuple((k, hashlib.sha256(b).hexdigest()) for k, b in images.items()),
    )
    return replace(updated, report=view.model_copy(update={"digest": _freeze.fingerprint(updated)}))

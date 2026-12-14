"""清洗预览：逐集体检 + 数值检查，只读源数据，不写任何产物。

给数据中心用：结果作为 --events 的 result 事件输出，调用方据此出报告、让人决定保留/剔除，
再把要转的集用 convert --episodes-file 交回来。体检口径与 convert 完全相同（同一个 probe_episode 和
“以多数为准”的一致性规则），所以预览说能转的集，convert 一定接受。
"""

from __future__ import annotations

import collections
import os
from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context
from pathlib import Path

from . import __version__, checks, fsio, raw
from .convert import _signature
from .layout import Layout, dataset_name
from .robot import RobotConfig
from .report import Reporter, ToolError

SCHEMA_VERSION = 1


def _size(path: Path) -> int:
    try:
        return os.lstat(path).st_size
    except FileNotFoundError:
        return 0


def _preview_worker(args) -> dict:
    layout, task_id, episode_id, rules, robot = args
    with_depth = not robot.output.get("skip_depth", True)
    probe = raw.probe_episode(layout, task_id, episode_id, robot, with_depth=with_depth)
    observation = layout.observation_dir(task_id, episode_id)
    result = {
        "episode_id": episode_id, "observation_dir": str(observation), "proprio": probe.proprio,
        "frames": probe.length, "problems": list(probe.problems), "issues": [],
        "signature": None, "size_bytes": 0,
    }
    try:
        result["observation_mtime_ns"] = os.lstat(observation).st_mtime_ns
    except FileNotFoundError:
        result["observation_mtime_ns"] = None
    size = sum(v["size"] for v in probe.videos.values()) + (probe.proprio or {}).get("size", 0)
    if with_depth and robot.depth is not None:
        depth = observation / robot.depth.dir
        size += sum(_size(depth / name) for name in fsio.listdir(depth))
    result["size_bytes"] = size
    if probe.problems:
        return result
    result["signature"] = _signature(probe.to_dict())
    try:
        result["issues"] = checks.check_episode(raw.load_vectors(probe.proprio, robot), rules, robot)
    except ToolError as error:
        result["problems"].append(f"数值检查失败：{error}")
    except Exception as error:  # noqa: BLE001
        if fsio.is_infra_io_error(error):
            raise
        result["problems"].append(f"数值检查失败：{type(error).__name__}: {error}")
    return result


def preview_task(layout: Layout, task_id: str, rules_data: dict, robot: RobotConfig, workers: int,
                 reporter: Reporter) -> dict:
    rules = checks.parse_rules(rules_data, robot)
    info = {str(entry["episode_id"]): entry for entry in layout.task_info(task_id)}
    observed = layout.observation_episode_ids(task_id)
    proprio = layout.proprio_episode_ids(task_id, reporter)
    episode_ids = sorted(set(info) | observed | proprio, key=int)
    first = next(iter(info.values()))

    rows: dict[str, dict] = {}
    candidates = []
    for episode_id in episode_ids:
        reasons = []
        if episode_id not in info:
            reasons.append("task_info 里没有这一集")
        if episode_id not in observed:
            reasons.append("没有观测目录")
        if episode_id not in proprio:
            reasons.append("没有本体感知文件")
        if reasons:
            observation = layout.observation_dir(task_id, episode_id)
            rows[episode_id] = {"episode_id": episode_id, "observation_dir": str(observation),
                                "observation_mtime_ns": None, "proprio": None, "frames": 0,
                                "size_bytes": 0, "problems": reasons, "issues": [], "signature": None}
        else:
            candidates.append(episode_id)

    reporter.log(f"任务 {task_id}：预览 {len(candidates)} 集（另有 {len(rows)} 集缺文件）...")
    jobs = [(layout, task_id, episode_id, rules, robot) for episode_id in candidates]
    if jobs:
        with ProcessPoolExecutor(max(1, workers), mp_context=get_context("spawn")) as pool:
            for done, row in enumerate(pool.map(_preview_worker, jobs, chunksize=4), 1):
                rows[row["episode_id"]] = row
                reporter.progress("preview", done, len(jobs), task_id=task_id)

    healthy = [rows[e] for e in candidates if not rows[e]["problems"]]
    if healthy:
        common = collections.Counter(r["signature"] for r in healthy).most_common(1)[0][0]
        for row in healthy:
            if row["signature"] != common:
                row["problems"].append("深度图尺寸、视频分辨率或编码与本任务多数 episode 不一致")
    episodes = []
    for episode_id in episode_ids:
        row = rows[episode_id]
        entry = info.get(episode_id)
        episodes.append({
            "episode_id": episode_id, "observation_dir": row["observation_dir"],
            "observation_mtime_ns": row["observation_mtime_ns"], "proprio": row["proprio"],
            "size_bytes": row["size_bytes"], "frames": row["frames"], "problems": row["problems"],
            "issues": row["issues"], "task": robot.instruction(entry) if entry else None,
        })
    ok = sum(1 for e in episodes if not e["problems"])
    reporter.log(f"任务 {task_id}：{ok}/{len(episodes)} 集可转；有数值问题的 {sum(1 for e in episodes if e['issues'])} 集。")
    return {
        "schema_version": SCHEMA_VERSION, "tool_version": __version__, "task_id": task_id,
        "task_name": first["task_name"], "dataset_name": layout.dataset_name(task_id, task_name=first["task_name"]),
        "fps": robot.fps, "robot_config": {"path": robot.path, "sha256": robot.sha256},
        "feature_names": {vector.name: vector.names for vector in robot.vectors}, "episodes": episodes,
    }

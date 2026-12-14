"""查看数据集现状：每个任务解压了多少、RGB 是否齐全、还有多少归档、能转多少集。只读元数据与目录项。"""

from __future__ import annotations

import os

from . import fsio, robot as robot_config
from .layout import Layout, dataset_name
from .report import Reporter


def inspect(layout: Layout, task_ids: list[str], reporter: Reporter) -> list[dict]:
    rows = []
    proprio_tars = layout.proprio_tars()
    for task_id in task_ids:
        robot = robot_config.load(task_id=task_id)
        info = layout.task_info(task_id)
        ids = {str(entry["episode_id"]) for entry in info}
        observed = layout.observation_episode_ids(task_id)
        extracted = layout.proprio_extracted_ids(task_id)
        proprio = layout.proprio_episode_ids(task_id, reporter)
        tars = layout.observation_tars(task_id)
        rgb_ok = set()
        rgb_missing = []
        for ep_id in sorted(observed, key=int):
            ep_dir = layout.observation_dir(task_id, ep_id)
            present = sum(
                1 for v in robot.videos
                if (ep_dir / v.file).is_file() and os.lstat(ep_dir / v.file).st_size > 0
            )
            if present == len(robot.videos):
                rgb_ok.add(ep_id)
            else:
                rgb_missing.append(f"{ep_id}({present}/{len(robot.videos)})")
        rows.append({
            "task_id": task_id, "task_name": info[0]["task_name"],
            "dataset_name": layout.dataset_name(task_id, task_name=info[0]["task_name"]),
            "episodes_in_task_info": len(ids), "observations_extracted": len(observed),
            "rgb_complete": len(rgb_ok), "rgb_missing": rgb_missing,
            "proprio_extracted": len(extracted), "proprio_available": len(proprio),
            "convertible": len(ids & rgb_ok & proprio),
            "observation_tars": len(tars), "observation_tar_bytes": sum(os.stat(t).st_size for t in tars),
        })
    reporter.log(f"原生数据：{layout.raw_root}")
    if layout.extracted_root != layout.raw_root:
        reporter.log(f"解压位置：{layout.extracted_root}")
    reporter.log(f"共用本体感知归档：{len(proprio_tars)} 个；解压位置剩余空间 {fsio.human(fsio.free_bytes(layout.extracted_root))}")
    reporter.log(f"{'任务':>5} {'标注集数':>8} {'观测已解压':>10} {'RGB齐全':>8} {'缺RGB':>6} {'本体可读':>8} {'可转':>6} {'观测归档':>14}  任务名")
    for row in rows:
        tar_text = f"{row['observation_tars']} 个 {fsio.human(row['observation_tar_bytes'])}" if row["observation_tars"] else "-"
        reporter.log(f"{row['task_id']:>6} {row['episodes_in_task_info']:>12} {row['observations_extracted']:>14} "
                     f"{row['rgb_complete']:>11} {len(row['rgb_missing']):>8} {row['proprio_available']:>12} "
                     f"{row['convertible']:>8} {tar_text:>18}  {row['task_name']}")
        if row["rgb_missing"]:
            reporter.log(f"       ↳ 缺 RGB 相机的 episode（自动剔除）：{', '.join(row['rgb_missing'])}")
    return rows

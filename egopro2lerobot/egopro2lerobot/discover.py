"""单盘/双盘 EgoSuite MCAP 只读发现与巡检模块。

不跟随符号链接、尽量使用 O_NOATIME、自动跳过 .aria2/.incomplete 未完成下载及隐藏文件。
"""

from __future__ import annotations

import os
import stat
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcap.reader import make_reader

from . import fsio


@dataclass(frozen=True)
class McapItem:
    """发现到的单条待转换 MCAP 元信息。

    Attributes:
        task_dir_name: 源盘上的任务目录名（直接沿用作输出任务目录名）。
        file_uuid: 源 MCAP 文件名 stem（直接沿用作输出 episode 目录名）。
        path: 源 MCAP 绝对路径。
        size_bytes: 文件大小（字节）。
        st_dev: 所在块设备号（供 stream 批处理按机械盘限流与交错派发）。
    """

    task_dir_name: str
    file_uuid: str
    path: Path
    size_bytes: int
    st_dev: int


def _scan_task_dir(
    task_dir: Path,
    task_dir_name: str,
    *,
    skipped_incomplete: list[str],
    skipped_zero: list[str],
) -> list[McapItem]:
    """只读枚举单个任务目录下的普通 .mcap 文件（跳过软链、隐藏文件与未完成下载）。"""
    items: list[McapItem] = []
    all_names: set[str] = set()
    entries_raw: list[tuple[str, os.stat_result]] = []

    fd = fsio.open_fd(task_dir, directory=True)
    try:
        with os.scandir(fd) as it:
            for entry in it:
                name = entry.name
                if name.startswith("."):
                    continue
                all_names.add(name)
                if not name.endswith(".mcap"):
                    continue
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                entries_raw.append((name, st))
    finally:
        os.close(fd)

    for name, st in sorted(entries_raw, key=lambda x: x[0]):
        full = task_dir / name
        if f"{name}.aria2" in all_names or f"{name}.incomplete" in all_names or f"{name}.part" in all_names:
            skipped_incomplete.append(str(full))
            continue
        if st.st_size <= 0:
            skipped_zero.append(str(full))
            continue
        items.append(
            McapItem(
                task_dir_name=task_dir_name,
                file_uuid=full.stem,
                path=full,
                size_bytes=st.st_size,
                st_dev=st.st_dev,
            )
        )
    return items


def discover_mcaps(
    raw_roots: list[Path],
    *,
    tasks: set[str] | None = None,
) -> tuple[list[McapItem], dict[str, list[str]]]:
    """扫描一个或多个源根目录（或任务目录/单个 .mcap），返回稳定排序的 MCAP 列表与跳过清单。

    支持三种输入形态混合传入：
    - 顶层 `mcap/` 目录（下辖 `<task_dir>/<uuid>.mcap`）
    - 单个任务目录（直接包含 `<uuid>.mcap`）
    - 单个 `.mcap` 文件
    """
    items: list[McapItem] = []
    skipped_incomplete: list[str] = []
    skipped_zero: list[str] = []
    seen_keys: set[tuple[str, str]] = set()

    for raw in raw_roots:
        root = raw.resolve()
        if not root.exists():
            raise fsio.ToolError(f"输入路径不存在：{root}")
        if root.is_file():
            if root.suffix != ".mcap":
                raise fsio.ToolError(f"输入文件不是 .mcap：{root}")
            st = fsio.retry_nfs(lambda r=root: os.lstat(r), refresh_path=root)
            if st.st_size <= 0:
                skipped_zero.append(str(root))
                continue
            task_name = root.parent.name
            if tasks is not None and task_name not in tasks:
                continue
            key = (task_name, root.stem)
            if key not in seen_keys:
                seen_keys.add(key)
                items.append(McapItem(task_name, root.stem, root, st.st_size, st.st_dev))
            continue

        # 判断是单任务目录（直接含 .mcap）还是多任务根目录（含子目录）
        direct_mcaps = _scan_task_dir(
            root, root.name, skipped_incomplete=skipped_incomplete, skipped_zero=skipped_zero
        )
        if direct_mcaps:
            if tasks is None or root.name in tasks:
                for it in direct_mcaps:
                    key = (it.task_dir_name, it.file_uuid)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        items.append(it)
            continue

        sub_dirs: list[tuple[str, Path]] = []
        fd = fsio.open_fd(root, directory=True)
        try:
            with os.scandir(fd) as it:
                for entry in it:
                    if entry.name.startswith("."):
                        continue
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        if tasks is not None and entry.name not in tasks:
                            continue
                        sub_dirs.append((entry.name, root / entry.name))
        finally:
            os.close(fd)

        for task_name, task_path in sorted(sub_dirs, key=lambda x: x[0]):
            for item in _scan_task_dir(
                task_path, task_name, skipped_incomplete=skipped_incomplete, skipped_zero=skipped_zero
            ):
                key = (item.task_dir_name, item.file_uuid)
                if key not in seen_keys:
                    seen_keys.add(key)
                    items.append(item)

    items.sort(key=lambda x: (x.task_dir_name, x.file_uuid))
    return items, {"incomplete": skipped_incomplete, "zero_bytes": skipped_zero}


def inspect_sources(
    raw_roots: list[Path],
    *,
    tasks: set[str] | None = None,
    publish_root: Path | None = None,
    probe_summary_limit: int = 0,
) -> dict[str, Any]:
    """只读巡检源盘任务规模、跨盘设备分布、已发布进度与可选 MCAP summary 抽检。"""
    items, skipped = discover_mcaps(raw_roots, tasks=tasks)
    by_task: dict[str, list[McapItem]] = defaultdict(list)
    by_dev: Counter[int] = Counter()
    total_bytes = 0
    for it in items:
        by_task[it.task_dir_name].append(it)
        by_dev[it.st_dev] += 1
        total_bytes += it.size_bytes

    published_count = 0
    if publish_root is not None and publish_root.is_dir():
        for task_name, task_items in by_task.items():
            pub_task = publish_root / task_name
            if not fsio.retry_nfs(lambda p=pub_task: p.is_dir(), refresh_path=pub_task):
                continue
            for it in task_items:
                info_p = pub_task / it.file_uuid / "meta" / "info.json"
                if fsio.retry_nfs(lambda p=info_p: p.is_file(), refresh_path=info_p):
                    published_count += 1

    probe_stats: dict[str, Any] | None = None
    if probe_summary_limit > 0 and items:
        step = max(1, len(items) // probe_summary_limit)
        sample = items[::step][:probe_summary_limit]
        ok = 0
        broken: list[str] = []
        body_cnt = 0
        fps_buckets: Counter[str] = Counter()
        for it in sample:
            try:
                with fsio.open_ro_seq(it.path, buffer_size=512 * 1024, evict_on_close=True) as f:
                    s = make_reader(f).get_summary()
                    if s is None or s.statistics is None:
                        broken.append(str(it.path))
                        continue
                    topics = {ch.topic: s.statistics.channel_message_counts.get(cid, 0) for cid, ch in s.channels.items()}
                    if topics.get("/pose/body", 0) > 0:
                        body_cnt += 1
                    n_vid = topics.get("/sensor/camera/head_left/video", 0)
                    dur_s = (s.statistics.message_end_time - s.statistics.message_start_time) / 1e9
                    est = round((n_vid - 1) / dur_s) if dur_s > 0 and n_vid > 1 else 0
                    fps_buckets[f"~{est}fps"] += 1
                    ok += 1
            except Exception:
                broken.append(str(it.path))
        probe_stats = {
            "sampled": len(sample),
            "summary_ok": ok,
            "broken": broken,
            "with_body_pose": body_cnt,
            "fps_buckets": dict(sorted(fps_buckets.items())),
        }

    return {
        "raw_roots": [str(p.resolve()) for p in raw_roots],
        "tasks_count": len(by_task),
        "episodes_count": len(items),
        "total_bytes": total_bytes,
        "total_human": fsio.human_bytes(total_bytes),
        "source_disks": len(by_dev),
        "episodes_per_disk": {str(dev): cnt for dev, cnt in sorted(by_dev.items())},
        "already_published": published_count if publish_root is not None else None,
        "skipped_incomplete": len(skipped["incomplete"]),
        "skipped_zero_bytes": len(skipped["zero_bytes"]),
        "top_tasks": [
            {"task": t, "episodes": len(v), "size": fsio.human_bytes(sum(x.size_bytes for x in v))}
            for t, v in sorted(by_task.items(), key=lambda kv: len(kv[1]), reverse=True)[:10]
        ],
        "summary_probe": probe_stats,
    }

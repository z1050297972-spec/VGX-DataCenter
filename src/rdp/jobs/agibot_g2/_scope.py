"""Web 与 worker 共享索引中的任务坐标；只做 SQL 查询和路径文本运算。"""

import re
from pathlib import PurePath, PurePosixPath

from sqlalchemy import select
from sqlalchemy.orm import Session

from rdp.jobs.datasets.models import DatasetRow, EntryRow, SourceRow


def task(path: PurePath) -> tuple[str, str]:
    """优先识别唯一的真机任务号，其次识别 simulation 下的任务名。"""
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("任务路径超出登记范围")
    parts = path.parts
    matches = [i for i, p in enumerate(parts) if re.fullmatch(r"task_[0-9]+", p)]
    if not matches and "simulation" in parts:
        i = parts.index("simulation") + 1
        if i < len(parts):
            matches.append(i)
    if len(matches) != 1:
        raise ValueError(f"不能唯一定位源任务：{path}")
    i = matches[0] + 1
    return PurePosixPath(*parts[:i]).as_posix(), PurePosixPath(*parts[i:]).as_posix()


def rows(session: Session, dataset_id: str) -> list[tuple[SourceRow, PurePosixPath | None]]:
    """从唯一规范入口取登记行；旧索引使用登记根文本还原相对坐标。"""
    dataset = session.get(DatasetRow, dataset_id)
    if dataset is None or not dataset.canonical_entry_path:
        raise ValueError("数据集未登记或无唯一规范入口")
    entry = session.get(EntryRow, dataset.canonical_entry_path)
    if entry is None:
        raise ValueError("缺少规范入口")
    roots = sorted(
        map(PurePosixPath, entry.dataset_roots), key=lambda p: len(p.parts), reverse=True
    )
    query = select(SourceRow).where(SourceRow.entry_path == entry.path).order_by(SourceRow.ordinal)
    result: list[tuple[SourceRow, PurePosixPath | None]] = []
    for row in session.scalars(query):
        derived = PurePosixPath(row.derived_entry_path)
        direct = PurePosixPath(row.direct_path)
        if derived.is_relative_to(entry.path):
            relative = derived.relative_to(entry.path)
        else:
            relative = next(
                (direct.relative_to(r) for r in roots if direct.is_relative_to(r)), None
            )
        result.append((row, relative))
    return result


def key(relative: PurePosixPath | None) -> str | None:
    """登记到整棵目录的旧源可能尚无可从 SQLite 确定的任务键，仍允许全量预览。"""
    if relative is not None:
        try:
            return task(relative)[0]
        except ValueError:
            pass
    return None


def dataset_names(session: Session) -> frozenset[str]:
    """读取已登记数据集名称及默认输出目录「转换」下已有任务目录名，用于 G2 拟名防撞名消歧。"""
    names = set(session.scalars(select(DatasetRow.name)))
    for direct in session.scalars(select(SourceRow.direct_path)):
        path = PurePosixPath(direct)
        if len(path.parts) >= 2 and path.parent.name == "转换":
            names.add(path.name)
    return frozenset(names)


def output_subset_dir(relative_dir: str) -> str:
    """去掉归档解压多出的尾部 /data 目录层，让子集直接存放 data/meta/videos。"""
    path = PurePosixPath(relative_dir)
    if len(path.parts) >= 2 and path.name == "data":
        return path.parent.as_posix()
    return path.as_posix()


def output_subset_dirs(relative_dirs: tuple[str, ...]) -> dict[str, str]:
    """为同一任务下全部子集计算无冲突的输出相对目录；若去尾后重名则回退原层级。"""
    flattened = {item: output_subset_dir(item) for item in relative_dirs}
    if len(set(flattened.values())) != len(relative_dirs):
        return {item: item for item in relative_dirs}
    return flattened

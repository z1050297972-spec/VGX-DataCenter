"""查询用索引快照与元信息投影；只读SQL，绝不打开索引内保存的路径。"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import cast

from sqlalchemy import bindparam, select, text
from sqlalchemy.orm import Session, defer

from rdp.collection.index_models import DatasetCollectionRobotRow, DatasetCollectionRow
from rdp.collection.information import MAX_COLLECTION_ROBOTS, CollectionInformation
from rdp.infra.db.validation import invalid_field
from rdp.jobs.datasets.catalog import MAX_ENTRY_MEMBERS, MAX_SCAN_ENTRIES
from rdp.jobs.datasets.models import DatasetRow, DatasetScanRow, EntryRow, SourceRow
from rdp.storage_access.acl import (
    is_acl_enforced_for_member,
    readable_root_names,
    resolve_dataset_access,
)
from rdp.storage_access.models import StorageRootRow

_ENTRY_ACL_QUERY_CHUNK_SIZE = 500


@dataclass(frozen=True, slots=True)
class SourceFormat:
    """只读格式投影，按实际路径裁剪跨存储盘的数据。"""

    entry_path: str
    format: str | None
    version: str | None
    codebase_version: str | None
    direct_path: str
    storage_root_name: str | None


def _formats(session: Session, path: str | None = None) -> tuple[SourceFormat, ...]:
    """一次读取必要标量，避免按数据集查库或加载完整数据块。"""
    stmt = select(
        SourceRow.entry_path,
        SourceRow.format,
        SourceRow.version,
        SourceRow.codebase_version,
        SourceRow.direct_path,
        SourceRow.storage_root_name,
    )
    if path is not None:
        stmt = stmt.where(SourceRow.entry_path == path)
    rows = tuple(SourceFormat(*row) for row in session.execute(stmt.limit(MAX_ENTRY_MEMBERS + 1)))
    if len(rows) > MAX_ENTRY_MEMBERS:
        raise invalid_field("index", "数据块数量超过索引预算")
    return rows


@dataclass(frozen=True)
class Index:
    """单个事务中读取的有界行集合，关闭会话后只使用已加载标量。

    Attributes:
        datasets: 至多MAX_SCAN_ENTRIES条永久编号索引，允许空。
        entries: 至多MAX_SCAN_ENTRIES条入口，按路径排序，包含损坏身份占位。
        sources: 至多MAX_ENTRY_MEMBERS条元信息观察，不加载JSON全文。
        collections: 数据集编号到有效采集投影，机器人去重并保留导航顺序。
        scans: 被索引引用及当前发布的扫描时刻，UTC；不读取挂载状态。
    """

    datasets: tuple[DatasetRow, ...]
    entries: tuple[EntryRow, ...]
    sources: tuple[SourceFormat, ...]
    scans: tuple[DatasetScanRow, ...]
    collections: dict[str, CollectionInformation]
    storage_roots: dict[str, tuple[str, ...]] = field(default_factory=dict)


def load(session: Session) -> Index:
    """索引总入口及元信息都有上界，拒绝悄悄截断统计。"""
    # 列表与筛选摘要只用索引标量，不加载大体积指纹。
    datasets = tuple(
        session.scalars(
            select(DatasetRow).options(defer(DatasetRow.fingerprint)).limit(MAX_SCAN_ENTRIES + 1)
        )
    )
    entries = tuple(
        session.scalars(
            select(EntryRow)
            .options(defer(EntryRow.fingerprint), defer(EntryRow.dataset_roots))
            .order_by(EntryRow.path)
            .limit(MAX_SCAN_ENTRIES + 1)
        )
    )
    sources = _formats(session)
    scans = tuple(session.scalars(select(DatasetScanRow).limit(MAX_SCAN_ENTRIES + 2)))
    if len(entries) > MAX_SCAN_ENTRIES or len(datasets) > MAX_SCAN_ENTRIES:
        raise invalid_field("index", "索引查询数量不得超过既有入口/成员预算")
    collections: dict[str, CollectionInformation] = {}
    robot_ids: dict[str, list[int]] = {}
    robots = session.scalars(
        select(DatasetCollectionRobotRow)
        .order_by(DatasetCollectionRobotRow.dataset_id, DatasetCollectionRobotRow.ordinal)
        .limit(MAX_SCAN_ENTRIES * MAX_COLLECTION_ROBOTS + 1)
    )
    for row in robots:
        robot_ids.setdefault(row.dataset_id, []).append(row.robot_id)
    for row in session.scalars(select(DatasetCollectionRow).limit(MAX_SCAN_ENTRIES + 1)):
        collections[row.dataset_id] = CollectionInformation.model_validate(
            dict(
                status=row.status,
                method_id=row.method_id,
                purpose_id=row.purpose_id,
                robot_ids=robot_ids.get(row.dataset_id, []),
            )
        )
    if (
        len(collections) > MAX_SCAN_ENTRIES
        or sum(map(len, robot_ids.values())) > MAX_SCAN_ENTRIES * MAX_COLLECTION_ROBOTS
    ):
        raise invalid_field("index", "采集投影不得超过入口预算")
    roots_map: dict[str, set[str]] = {}
    for ds_id, root_name in session.execute(
        text(
            "SELECT de.dataset_id, dl.storage_root_name "
            "FROM dataset_links AS dl "
            "JOIN dataset_entries AS de ON de.path = dl.entry_path "
            "WHERE de.dataset_id IS NOT NULL AND dl.storage_root_name IS NOT NULL"
        )
    ).all():
        if isinstance(ds_id, str) and ds_id and isinstance(root_name, str) and root_name:
            roots_map.setdefault(ds_id, set()).add(root_name)
    sorted_roots = {ds_id: tuple(sorted(names)) for ds_id, names in roots_map.items()}
    return Index(datasets, entries, sources, scans, collections, sorted_roots)


def load_for_entry(session: Session, entry_path: str) -> Index:
    """详情页定向加载目标入口及其所属数据集的索引记录，避免每次整表扫描全库 1 万条记录。"""
    target = session.scalar(select(EntryRow).where(EntryRow.path == entry_path))
    if target is None:
        return Index((), (), (), (), {})
    if target.dataset_id is not None:
        dataset = session.get(DatasetRow, target.dataset_id)
        datasets = (dataset,) if dataset is not None else ()
        entries = tuple(
            session.scalars(
                select(EntryRow)
                .where(EntryRow.dataset_id == target.dataset_id)
                .order_by(EntryRow.path)
            )
        )
    else:
        datasets = ()
        entries = (target,)
    scan_ids = {entry.scan_id for entry in entries} | {ds.scan_id for ds in datasets}
    scans = (
        tuple(session.scalars(select(DatasetScanRow).where(DatasetScanRow.scan_id.in_(scan_ids))))
        if scan_ids
        else ()
    )
    collections = _load_collections(session, target.dataset_id)
    return Index(datasets, entries, _formats(session, entry_path), scans, collections)


def _load_collections(session: Session, dataset_id: str | None) -> dict[str, CollectionInformation]:
    """定向读取单个数据集的采集信息投影。"""
    if dataset_id is None:
        return {}
    row = session.get(DatasetCollectionRow, dataset_id)
    if row is None:
        return {}
    robots = tuple(
        session.scalars(
            select(DatasetCollectionRobotRow.robot_id)
            .where(DatasetCollectionRobotRow.dataset_id == dataset_id)
            .order_by(DatasetCollectionRobotRow.ordinal)
        )
    )
    return {
        dataset_id: CollectionInformation.model_validate(
            dict(
                status=row.status,
                method_id=row.method_id,
                purpose_id=row.purpose_id,
                robot_ids=robots,
            )
        )
    }


def _match_root_name_for_path(
    raw_path: object, root_paths: tuple[tuple[str, Path], ...]
) -> str | None:
    """按词法绝对路径前缀匹配已登记存储根名，不访问文件系统。"""
    if not isinstance(raw_path, str) or not raw_path.startswith("/") or "\x00" in raw_path:
        return None
    target = Path(raw_path)
    for name, root_path in root_paths:
        if target.is_relative_to(root_path):
            return name
    return None


def _record_entry_ref(
    entry_path: str,
    root_name: object,
    candidates: tuple[object, ...],
    *,
    registered_names: frozenset[str],
    root_paths: tuple[tuple[str, Path], ...],
    involved_by_entry: dict[str, set[str]],
    has_ref_entries: set[str],
) -> None:
    """将单条链接或数据块的登记根与路径前缀归并到入口的涉及存储根集合。"""
    has_ref_entries.add(entry_path)
    bucket = involved_by_entry.setdefault(entry_path, set())
    if isinstance(root_name, str) and root_name in registered_names:
        bucket.add(root_name)
    for candidate in candidates:
        if isinstance(candidate, str) and candidate.strip():
            matched = _match_root_name_for_path(candidate, root_paths)
            if matched is not None:
                bucket.add(matched)


def _batch_visible_cropped_entries(
    session: Session,
    entry_paths: tuple[str, ...],
    *,
    account_id: int,
    role: str | None,
) -> set[str]:
    """一次批量加载裁剪数据集入口的链接、数据块与 dataset_roots，避免逐入口 N+1 查询。"""
    if not entry_paths:
        return set()
    roots = tuple(session.scalars(select(StorageRootRow)))
    if not roots:
        return set(entry_paths)
    readable = readable_root_names(session, account_id=account_id, role=role)
    registered_names = frozenset(root.name for root in roots)
    root_paths = tuple(
        sorted(
            ((root.name, Path(root.path)) for root in roots),
            key=lambda item: len(item[1].parts),
            reverse=True,
        )
    )
    involved_by_entry: dict[str, set[str]] = {}
    has_ref_entries: set[str] = set()

    entries_stmt = text(
        "SELECT path, dataset_roots FROM dataset_entries WHERE path IN :paths"
    ).bindparams(bindparam("paths", expanding=True))
    links_stmt = text(
        "SELECT entry_path, storage_root_name, source_path, observed_target "
        "FROM dataset_links WHERE entry_path IN :paths"
    ).bindparams(bindparam("paths", expanding=True))
    sources_stmt = text(
        "SELECT entry_path, storage_root_name, direct_path "
        "FROM dataset_sources WHERE entry_path IN :paths"
    ).bindparams(bindparam("paths", expanding=True))

    for offset in range(0, len(entry_paths), _ENTRY_ACL_QUERY_CHUNK_SIZE):
        chunk = list(entry_paths[offset : offset + _ENTRY_ACL_QUERY_CHUNK_SIZE])
        for entry_path, raw_roots in session.execute(entries_stmt, {"paths": chunk}).all():
            if not isinstance(entry_path, str) or raw_roots is None:
                continue
            parsed: object = json.loads(raw_roots) if isinstance(raw_roots, str) else raw_roots
            if isinstance(parsed, list):
                _record_entry_ref(
                    entry_path,
                    None,
                    tuple(
                        item
                        for item in cast(list[object], parsed)
                        if isinstance(item, str) and item.strip()
                    ),
                    registered_names=registered_names,
                    root_paths=root_paths,
                    involved_by_entry=involved_by_entry,
                    has_ref_entries=has_ref_entries,
                )
                if not any(
                    isinstance(item, str) and item.strip() for item in cast(list[object], parsed)
                ):
                    has_ref_entries.discard(entry_path)

        for entry_path, root_name, source_path, observed_target in session.execute(
            links_stmt, {"paths": chunk}
        ).all():
            if isinstance(entry_path, str):
                _record_entry_ref(
                    entry_path,
                    root_name,
                    (source_path, observed_target),
                    registered_names=registered_names,
                    root_paths=root_paths,
                    involved_by_entry=involved_by_entry,
                    has_ref_entries=has_ref_entries,
                )

        for entry_path, root_name, direct_path in session.execute(
            sources_stmt, {"paths": chunk}
        ).all():
            if isinstance(entry_path, str):
                _record_entry_ref(
                    entry_path,
                    root_name,
                    (direct_path,),
                    registered_names=registered_names,
                    root_paths=root_paths,
                    involved_by_entry=involved_by_entry,
                    has_ref_entries=has_ref_entries,
                )

    return {
        path
        for path in entry_paths
        if path not in has_ref_entries or bool(involved_by_entry.get(path, set()) & readable)
    }


def filter_for_acl(
    session: Session,
    index: Index,
    *,
    account_id: int,
    role: str | None = None,
) -> Index:
    """按当前成员存储根 ACL 彻底过滤索引：隐藏禁访数据集与损坏无编号入口，跨根数据集剔除纯禁访目录。"""
    if not is_acl_enforced_for_member(session, account_id=account_id, role=role):
        return index
    candidate_ids = tuple(
        dict.fromkeys(
            [
                *(row.dataset_id for row in index.datasets),
                *(row.dataset_id for row in index.entries if row.dataset_id is not None),
            ]
        )
    )
    scopes = resolve_dataset_access(session, candidate_ids, account_id=account_id, role=role)
    visible_ids = {ds_id for ds_id, scope in scopes.items() if scope.visible}
    cropped_ids = {ds_id for ds_id, scope in scopes.items() if scope.visible and scope.cropped}
    cropped_entry_paths = tuple(
        row.path
        for row in index.entries
        if row.dataset_id is not None and row.dataset_id in cropped_ids
    )
    visible_cropped_entries: set[str] = (
        _batch_visible_cropped_entries(
            session, cropped_entry_paths, account_id=account_id, role=role
        )
        if cropped_entry_paths
        else set()
    )
    datasets = tuple(row for row in index.datasets if row.dataset_id in visible_ids)
    entries = tuple(
        row
        for row in index.entries
        if row.dataset_id is not None
        and row.dataset_id in visible_ids
        and (row.dataset_id not in cropped_ids or row.path in visible_cropped_entries)
    )
    collections = {
        ds_id: value for ds_id, value in index.collections.items() if ds_id in visible_ids
    }
    filtered_roots = {
        ds_id: tuple(sorted(set(index.storage_roots.get(ds_id, ())) & scopes[ds_id].readable_roots))
        for ds_id in visible_ids
        if ds_id in index.storage_roots
    }
    visible_paths = {row.path for row in entries}
    cropped = set(cropped_entry_paths)
    # 已有权限结果包含每个数据集允许的根名，批量读取路径即可，无需再次查询权限。
    roots = (
        {root.name: Path(root.path) for root in session.scalars(select(StorageRootRow))}
        if cropped
        else {}
    )
    allowed = {
        row.path: scopes[row.dataset_id].readable_roots
        for row in entries
        if row.dataset_id is not None and row.dataset_id in cropped_ids
    }

    def permitted(source: SourceFormat) -> bool:
        names = allowed[source.entry_path]
        if source.storage_root_name is not None and source.storage_root_name not in names:
            return False
        path = Path(source.direct_path)
        matches = {name for name, root in roots.items() if path.is_relative_to(root)}
        return bool(matches) and matches.issubset(names)

    sources = tuple(
        source
        for source in index.sources
        if source.entry_path in visible_paths
        and (source.entry_path not in cropped or permitted(source))
    )
    return Index(datasets, entries, sources, index.scans, collections, filtered_roots)

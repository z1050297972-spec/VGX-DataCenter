"""查询用索引快照与元信息投影；只读SQL，绝不打开索引内保存的路径。"""

from dataclasses import dataclass, field

from sqlalchemy import func, select, text
from sqlalchemy.orm import Session, defer

from rdp.collection.index_models import DatasetCollectionRobotRow, DatasetCollectionRow
from rdp.collection.information import MAX_COLLECTION_ROBOTS, CollectionInformation
from rdp.infra.db.validation import invalid_field
from rdp.jobs.datasets.catalog import MAX_ENTRY_MEMBERS, MAX_SCAN_ENTRIES
from rdp.jobs.datasets.models import DatasetRow, DatasetScanRow, EntryRow, SourceRow
from rdp.storage_access.acl import (
    is_acl_enforced_for_member,
    is_entry_visible_for_member,
    resolve_dataset_access,
)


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
    sources: tuple[SourceRow, ...]
    scans: tuple[DatasetScanRow, ...]
    collections: dict[str, CollectionInformation]
    storage_roots: dict[str, tuple[str, ...]] = field(default_factory=dict)


def load(session: Session) -> Index:
    """索引总入口及元信息都有上界，拒绝悄悄截断统计。"""
    # 浏览树、列表和筛选项均不读取大体积指纹 JSON 与未使用的数据块行，用 defer + COUNT 子查询省去十万级 ORM 物化。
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
    source_count = (
        session.scalar(
            select(func.count()).select_from(
                select(SourceRow.entry_path).limit(MAX_ENTRY_MEMBERS + 1).subquery()
            )
        )
        or 0
    )
    scans = tuple(session.scalars(select(DatasetScanRow).limit(MAX_SCAN_ENTRIES + 2)))
    if (
        len(entries) > MAX_SCAN_ENTRIES
        or len(datasets) > MAX_SCAN_ENTRIES
        or source_count > MAX_ENTRY_MEMBERS
    ):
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
    return Index(datasets, entries, (), scans, collections, sorted_roots)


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
    return Index(datasets, entries, (), scans, collections)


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


def filter_for_acl(
    session: Session,
    index: Index,
    *,
    account_id: int,
    role: str | None = None,
) -> Index:
    """按当前成员存储根 ACL 彻底过滤索引：隐藏禁访数据集与损坏无编号入口，跨根数据集剔除纯禁访侧格式入口。"""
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
    datasets = tuple(row for row in index.datasets if row.dataset_id in visible_ids)
    entries = tuple(
        row
        for row in index.entries
        if row.dataset_id is not None
        and row.dataset_id in visible_ids
        and (
            row.dataset_id not in cropped_ids
            or is_entry_visible_for_member(session, row.path, account_id=account_id, role=role)
        )
    )
    collections = {
        ds_id: value for ds_id, value in index.collections.items() if ds_id in visible_ids
    }
    filtered_roots = {
        ds_id: tuple(sorted(set(index.storage_roots.get(ds_id, ())) & scopes[ds_id].readable_roots))
        for ds_id in visible_ids
        if ds_id in index.storage_roots
    }
    return Index(datasets, entries, index.sources, index.scans, collections, filtered_roots)

"""查询用索引快照与元信息投影；只读SQL，绝不打开索引内保存的路径。"""

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.orm import Session, defer

from rdp.collection.index_models import DatasetCollectionRobotRow, DatasetCollectionRow
from rdp.collection.information import MAX_COLLECTION_ROBOTS, CollectionInformation
from rdp.infra.db.validation import invalid_field
from rdp.jobs.datasets.catalog import MAX_ENTRY_MEMBERS, MAX_SCAN_ENTRIES
from rdp.jobs.datasets.models import DatasetRow, DatasetScanRow, EntryRow, SourceRow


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
    return Index(datasets, entries, (), scans, collections)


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

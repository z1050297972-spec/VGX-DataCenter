"""详情的血缘索引查询；名称和按任务入口取当前索引，未知编号保留为 null。"""

from sqlalchemy import select
from sqlalchemy.orm import Session

from rdp.jobs.dataset_browser.schemas import DatasetLineage, LineageDownstream, LineageUpstream
from rdp.jobs.datasets.lineage_models import DatasetLineageRow
from rdp.jobs.datasets.models import DatasetRow
from rdp.storage_access.acl import (
    REDACTED_DATASET_LABEL,
    is_acl_enforced_for_member,
    resolve_dataset_access,
)


def detail(
    session: Session,
    dataset_id: str | None,
    *,
    account_id: int | None = None,
    role: str | None = None,
) -> DatasetLineage:
    """同一读事务里展开上游并反查下游；成员视图对禁访根邻居脱敏为占位标签且禁止编辑。"""
    if dataset_id is None:
        return DatasetLineage(upstream=(), downstream=())
    upstream = tuple(
        session.execute(
            select(DatasetLineageRow, DatasetRow)
            .outerjoin(DatasetRow, DatasetRow.dataset_id == DatasetLineageRow.input_dataset_id)
            .where(DatasetLineageRow.dataset_id == dataset_id)
            .order_by(DatasetLineageRow.ordinal)
        ).all()
    )
    downstream = tuple(
        session.execute(
            select(DatasetLineageRow, DatasetRow)
            .outerjoin(DatasetRow, DatasetRow.dataset_id == DatasetLineageRow.dataset_id)
            .where(
                DatasetLineageRow.input_dataset_id == dataset_id,
                DatasetLineageRow.dataset_id != dataset_id,
            )
            .order_by(DatasetLineageRow.dataset_id, DatasetLineageRow.ordinal)
        ).all()
    )
    enforced = account_id is not None and is_acl_enforced_for_member(
        session, account_id=account_id, role=role
    )
    visible_neighbors: set[str] | None = None
    if enforced and account_id is not None:
        neighbor_ids = (
            *(relation.input_dataset_id for relation, _ in upstream),
            *(relation.dataset_id for relation, _ in downstream),
        )
        scopes = resolve_dataset_access(session, neighbor_ids, account_id=account_id, role=role)
        visible_neighbors = {ds_id for ds_id, scope in scopes.items() if scope.visible}

    up_items: list[LineageUpstream] = []
    for relation, dataset in upstream:
        hidden = (
            visible_neighbors is not None and relation.input_dataset_id not in visible_neighbors
        )
        up_items.append(
            LineageUpstream(
                record_id=relation.record_id,
                dataset_id=relation.input_dataset_id,
                name=REDACTED_DATASET_LABEL if hidden else (dataset.name if dataset else None),
                entry_path=None if hidden else (dataset.canonical_entry_path if dataset else None),
                note=None if hidden else relation.note,
                removable=False if hidden else relation.removable,
            )
        )

    down_items: dict[tuple[str, int], LineageDownstream] = {}
    for relation, dataset in downstream:
        hidden = visible_neighbors is not None and relation.dataset_id not in visible_neighbors
        down_items[(relation.dataset_id, relation.record_id)] = LineageDownstream(
            record_id=relation.record_id,
            dataset_id=relation.dataset_id,
            name=REDACTED_DATASET_LABEL if hidden else (dataset.name if dataset else None),
            entry_path=None if hidden else (dataset.canonical_entry_path if dataset else None),
            note=None if hidden else relation.note,
        )
    return DatasetLineage(
        upstream=tuple(up_items),
        # worker 一条记录可引用同一数据集的多个 source_id；下游按记录显示一次。
        downstream=tuple(down_items.values()),
    )

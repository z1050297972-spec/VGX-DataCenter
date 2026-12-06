"""统计大小的索引读写（领域层，M1-02），不访问存储根，不获取导航写锁。"""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from rdp.infra.diagnostics import (
    DIAGNOSTIC_SAMPLE_LIMIT,
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
)
from rdp.jobs.datasets._issues import input_error
from rdp.jobs.datasets.catalog import MAX_SCAN_ENTRIES
from rdp.jobs.datasets.fingerprint import DatasetFingerprint, EntryFingerprint
from rdp.jobs.datasets.models import DatasetRow, EntryRow, FindingRow, LinkRow, SourceRow

# 分块上限保证大批量 IN 查询远低于 SQLite 绑定参数限制。
_BULK_CHUNK_SIZE = 500


class IndexGenerationChangedError(Exception):
    """统计期间索引已替换或删除；事务回滚后由执行器转为跳过警告。"""


@dataclass(frozen=True)
class SizeValue:
    """一次完整链接目标遍历的结果。"""

    size_bytes: int
    aria2_count: int
    incomplete_count: int
    samples: tuple[Path, ...] = ()


@dataclass(frozen=True)
class SizeSource:
    """链接目标内一个数据块的统计范围，不携带索引行。"""

    relative_path: Path
    format: str | None


@dataclass(frozen=True)
class SizeLink:
    """统计前索引中的一条声明链接及实际目标。"""

    ordinal: int
    source_path: str
    target: str | None
    sources: tuple[SizeSource, ...]


@dataclass(frozen=True)
class SizeEntry:
    """入口身份和链接的冻结副本。"""

    path: str
    canonical: bool
    links: tuple[SizeLink, ...]


@dataclass(frozen=True)
class SizeDataset:
    """一个数据集的统计输入。"""

    dataset_id: str
    fingerprint: DatasetFingerprint
    entries: tuple[SizeEntry, ...]
    scan_id: int | None = None


def snapshot(
    session: Session,
    dataset_id: str | None,
    nav_root: Path,
    *,
    dataset_ids: tuple[str, ...] | None = None,
) -> tuple[SizeDataset, ...]:
    """用四条批量 SELECT（datasets/entries/links/sources）一次性装配统计输入，消除逐集逐入口 N+1 查询。"""
    if dataset_id is not None and dataset_ids is not None:
        raise DefectError()
    requested_ids = _normalize_requested_ids(dataset_id, dataset_ids)
    if requested_ids == ():
        return ()

    ordered_datasets, fingerprints = _load_snapshot_datasets(session, requested_ids)
    entries_by_ds, all_entry_paths = _load_snapshot_entries(
        session,
        requested_ids,
        nav_root=nav_root,
        dataset_count=len(ordered_datasets),
    )
    if not ordered_datasets:
        return ()

    links_by_entry, sources_by_entry = _load_snapshot_links_and_sources(
        session, requested_ids, all_entry_paths
    )
    result: list[SizeDataset] = []
    for ds_row in ordered_datasets:
        entries: list[SizeEntry] = []
        for entry in entries_by_ds.get(ds_row.dataset_id, ()):
            entry_sources = tuple(sources_by_entry.get(entry.path, ()))
            links = tuple(
                SizeLink(
                    row.ordinal,
                    row.source_path,
                    row.observed_target,
                    _source_scopes(row.source_path, entry_sources),
                )
                for row in links_by_entry.get(entry.path, ())
            )
            entries.append(SizeEntry(entry.path, entry.view == "task", links))
        result.append(
            SizeDataset(
                ds_row.dataset_id,
                fingerprints[ds_row.dataset_id],
                tuple(entries),
                ds_row.scan_id,
            )
        )
    return tuple(result)


def _normalize_requested_ids(
    dataset_id: str | None,
    dataset_ids: tuple[str, ...] | None,
) -> tuple[str, ...] | None:
    """校验并去重调用方指定的数据集编号列表；全量统计返回 None。"""
    if dataset_id is not None:
        if not dataset_id.strip():
            raise input_error("索引", "数据集编号为空")
        return (dataset_id,)
    if dataset_ids is not None:
        for req_id in dataset_ids:
            if not req_id.strip():
                raise input_error("索引", "数据集编号为空")
        return tuple(dict.fromkeys(dataset_ids))
    return None


def _load_snapshot_datasets(
    session: Session,
    requested_ids: tuple[str, ...] | None,
) -> tuple[tuple[DatasetRow, ...], dict[str, DatasetFingerprint]]:
    """批量加载目标数据集行并校验持久化指纹。"""
    if requested_ids is None:
        rows = tuple(
            session.scalars(
                select(DatasetRow).order_by(DatasetRow.dataset_id).limit(MAX_SCAN_ENTRIES + 1)
            )
        )
        if len(rows) > MAX_SCAN_ENTRIES:
            raise input_error("索引", "基线入口超过预算")
        ordered = rows
    else:
        by_id: dict[str, DatasetRow] = {}
        for offset in range(0, len(requested_ids), _BULK_CHUNK_SIZE):
            chunk = requested_ids[offset : offset + _BULK_CHUNK_SIZE]
            for row in session.scalars(select(DatasetRow).where(DatasetRow.dataset_id.in_(chunk))):
                by_id[row.dataset_id] = row
        ordered = tuple(by_id[req_id] for req_id in requested_ids if req_id in by_id)
    fingerprints: dict[str, DatasetFingerprint] = {}
    try:
        for row in ordered:
            fingerprints[row.dataset_id] = DatasetFingerprint.model_validate(row.fingerprint)
    except ValidationError as error:
        raise input_error("索引", "持久化指纹损坏") from error
    return ordered, fingerprints


def _load_snapshot_entries(
    session: Session,
    requested_ids: tuple[str, ...] | None,
    *,
    nav_root: Path | None,
    dataset_count: int,
) -> tuple[dict[str, list[EntryRow]], list[str]]:
    """批量加载入口行并在内存中按 dataset_id 分组。"""
    entries_by_ds: dict[str, list[EntryRow]] = {}
    all_paths: list[str] = []
    if requested_ids is None:
        rows = tuple(
            session.scalars(
                select(EntryRow).order_by(EntryRow.path).limit(MAX_SCAN_ENTRIES * 4 + 1)
            )
        )
        orphan_count = 0
        try:
            for row in rows:
                if row.dataset_id is None:
                    if nav_root is None:
                        raise DefectError()
                    EntryFingerprint.model_validate(row.fingerprint)
                    orphan_count += 1
                    continue
                entries_by_ds.setdefault(row.dataset_id, []).append(row)
                all_paths.append(row.path)
        except ValidationError as error:
            raise input_error("索引", "持久化指纹损坏") from error
        if dataset_count + orphan_count > MAX_SCAN_ENTRIES:
            raise input_error("索引", "基线入口超过预算")
        return entries_by_ds, all_paths

    if not dataset_count:
        return entries_by_ds, all_paths
    for offset in range(0, len(requested_ids), _BULK_CHUNK_SIZE):
        chunk = requested_ids[offset : offset + _BULK_CHUNK_SIZE]
        for row in session.scalars(
            select(EntryRow).where(EntryRow.dataset_id.in_(chunk)).order_by(EntryRow.path)
        ):
            if row.dataset_id is not None:
                entries_by_ds.setdefault(row.dataset_id, []).append(row)
                all_paths.append(row.path)
    return entries_by_ds, all_paths


def _load_snapshot_links_and_sources(
    session: Session,
    requested_ids: tuple[str, ...] | None,
    entry_paths: list[str],
) -> tuple[dict[str, list[LinkRow]], dict[str, list[SourceRow]]]:
    """批量加载全部关联链接与数据块行，在内存中按 entry_path 归组。"""
    links_by_entry: dict[str, list[LinkRow]] = {}
    sources_by_entry: dict[str, list[SourceRow]] = {}
    if not entry_paths:
        return links_by_entry, sources_by_entry
    if requested_ids is None:
        allowed_paths = set(entry_paths)
        for link in session.scalars(select(LinkRow).order_by(LinkRow.entry_path, LinkRow.ordinal)):
            if link.entry_path in allowed_paths:
                links_by_entry.setdefault(link.entry_path, []).append(link)
        for source in session.scalars(select(SourceRow)):
            if source.entry_path in allowed_paths:
                sources_by_entry.setdefault(source.entry_path, []).append(source)
        return links_by_entry, sources_by_entry

    for offset in range(0, len(entry_paths), _BULK_CHUNK_SIZE):
        chunk = entry_paths[offset : offset + _BULK_CHUNK_SIZE]
        for link in session.scalars(
            select(LinkRow)
            .where(LinkRow.entry_path.in_(chunk))
            .order_by(LinkRow.entry_path, LinkRow.ordinal)
        ):
            links_by_entry.setdefault(link.entry_path, []).append(link)
        for source in session.scalars(select(SourceRow).where(SourceRow.entry_path.in_(chunk))):
            sources_by_entry.setdefault(source.entry_path, []).append(source)
    return links_by_entry, sources_by_entry


def _source_scopes(target: str, sources: tuple[SourceRow, ...]) -> tuple[SizeSource, ...]:
    """以登记链接目标为基准投影全部下属块，稳定排序使同一集合复用缓存。"""
    root = Path(target)
    return tuple(
        sorted(
            (
                SizeSource(Path(source.direct_path).relative_to(root), source.format)
                for source in sources
                if Path(source.direct_path).is_relative_to(root)
            ),
            key=lambda source: (source.relative_path, source.format or ""),
        )
    )


def publish(
    session: Session, dataset: SizeDataset, values: dict[tuple[str, int], SizeValue], now: datetime
) -> None:
    """一次事务发布该数据集全部入口，数据集大小只取规范入口。"""
    current = session.get(DatasetRow, dataset.dataset_id)
    if current is None:
        raise IndexGenerationChangedError("数据集索引已不存在")
    # 只核对数据库代次，避免把旧目标统计写入重扫后的新链接，不读取或比较文件摘要。
    if dataset.scan_id is not None and current.scan_id != dataset.scan_id:
        raise IndexGenerationChangedError("索引代次在统计期间变化")
    for entry in dataset.entries:
        selected = [values[(entry.path, link.ordinal)] for link in entry.links]
        size = sum(value.size_bytes for value in selected)
        session.execute(
            update(EntryRow)
            .where(EntryRow.path == entry.path)
            .values(
                size_bytes=size,
                size_checked_at=now,
                aria2_count=sum(value.aria2_count for value in selected),
                incomplete_count=sum(value.incomplete_count for value in selected),
            )
        )
        if entry.canonical and sum(item.canonical for item in dataset.entries) == 1:
            session.execute(
                update(DatasetRow)
                .where(DatasetRow.dataset_id == dataset.dataset_id)
                .values(size_bytes=size, size_checked_at=now)
            )
        for link in entry.links:
            session.execute(
                update(LinkRow)
                .where(LinkRow.entry_path == entry.path, LinkRow.ordinal == link.ordinal)
                .values(
                    size_bytes=values[(entry.path, link.ordinal)].size_bytes, size_checked_at=now
                )
            )

    _incomplete(session, dataset, values)


def _incomplete(
    session: Session, dataset: SizeDataset, values: dict[tuple[str, int], SizeValue]
) -> None:
    """一个数据集只按规范入口计发现，不能把两个视图重复计成两次下载。"""
    owner = "dataset:" + dataset.dataset_id
    session.execute(
        delete(FindingRow).where(
            FindingRow.owner_key == owner, FindingRow.rule == "DOWNLOAD_INCOMPLETE"
        )
    )
    canonical = tuple(entry for entry in dataset.entries if entry.canonical)
    if len(canonical) != 1:
        return
    selected = [values[(canonical[0].path, link.ordinal)] for link in canonical[0].links]
    total = sum(value.aria2_count + value.incomplete_count for value in selected)
    row = session.get(DatasetRow, dataset.dataset_id)
    if not total or row is None:
        return
    samples: list[dict[str, object]] = []
    for value in selected:
        for path in value.samples:
            if len(samples) < DIAGNOSTIC_SAMPLE_LIMIT:
                samples.append(
                    Diagnostic(
                        level=DiagnosticLevel.WARNING,
                        category=DiagnosticCategory.INPUT,
                        stage="统计大小",
                        source="平台",
                        objects=(
                            DiagnosticObject(key="dataset_id", value=dataset.dataset_id),
                            DiagnosticObject(key="path", value=str(path)),
                        ),
                        rule="DOWNLOAD_INCOMPLETE",
                        actual="发现.aria2或.incomplete文件",
                        expected="下载完成且无残留控制文件",
                        consequence="仅提示，大小仍按各数据块格式口径统计",
                        next_step="核对下载状态，必要时重新下载或清理",
                    ).model_dump(mode="json")
                )
    session.add(
        FindingRow(
            owner_key=owner,
            group="storage",
            severity="notice",
            rule="DOWNLOAD_INCOMPLETE",
            scan_id=row.scan_id,
            total=total,
            samples=samples,
        )
    )

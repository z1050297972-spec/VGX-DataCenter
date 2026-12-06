"""统计大小的索引读写（领域层，M1-02），不访问存储根，不获取导航写锁。"""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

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
from rdp.jobs.datasets.fingerprint import DatasetFingerprint
from rdp.jobs.datasets.index import read_index_baseline
from rdp.jobs.datasets.models import DatasetRow, EntryRow, FindingRow, LinkRow, SourceRow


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
    """同一读事务复制索引代次、入口和链接（支持全量、单编号或批量编号），不让ORM实例越过事务。"""
    if dataset_id is not None and dataset_ids is not None:
        raise DefectError()
    if dataset_ids is not None:
        baseline_items = tuple(
            item
            for req_id in dataset_ids
            for item in read_index_baseline(session, req_id, nav_root=nav_root)
        )
    else:
        baseline_items = read_index_baseline(session, dataset_id, nav_root=nav_root)
    result: list[SizeDataset] = []
    for dataset in baseline_items:
        if dataset.dataset_id is None:
            continue
        current = session.get(DatasetRow, dataset.dataset_id)
        if current is None:
            raise DefectError()
        entries: list[SizeEntry] = []
        for entry in session.scalars(
            select(EntryRow)
            .where(EntryRow.dataset_id == dataset.dataset_id)
            .order_by(EntryRow.path)
        ):
            sources = tuple(
                session.scalars(select(SourceRow).where(SourceRow.entry_path == entry.path))
            )
            links = tuple(
                SizeLink(
                    row.ordinal,
                    row.source_path,
                    row.observed_target,
                    _source_scopes(row.source_path, sources),
                )
                for row in session.scalars(
                    select(LinkRow)
                    .where(LinkRow.entry_path == entry.path)
                    .order_by(LinkRow.ordinal)
                )
            )
            entries.append(SizeEntry(entry.path, entry.view == "task", links))
        result.append(
            SizeDataset(dataset.dataset_id, dataset.fingerprint, tuple(entries), current.scan_id)
        )
    return tuple(result)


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

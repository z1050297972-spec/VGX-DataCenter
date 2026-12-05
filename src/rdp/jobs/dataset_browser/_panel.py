"""从已存扫描发现生成面板；完整总数与有限样例分开聚合，不执行任何磁盘检查。"""

from dataclasses import replace
from pathlib import Path

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import (
    DIAGNOSTIC_SAMPLE_LIMIT,
    Diagnostic,
    DiagnosticLevel,
    DiagnosticObject,
    aggregate_diagnostics,
)
from rdp.jobs.dataset_browser.schemas import DatasetPanelResponse, IndexedStorageRoot
from rdp.jobs.datasets.catalog import MAX_ENTRY_MEMBERS
from rdp.jobs.datasets.models import DatasetScanRow, EntryRow, FindingRow, ScanRootRow
from rdp.jobs.datasets.types import FindingGroup, PanelGroup, PanelSeverity
from rdp.storage_access.acl import (
    denied_root_paths,
    is_acl_enforced_for_member,
    readable_root_names,
    redact_denied_path,
    redact_denied_text,
    resolve_dataset_access,
)


def snapshot(
    session: Session,
    dataset_id: str | None,
    *,
    account_id: int | None = None,
    role: str | None = None,
) -> DatasetPanelResponse:
    """单事务读取发现与最近发布代次的根状态；成员视图过滤禁访根及禁访数据集发现并重算总数。"""
    query = select(FindingRow).order_by(
        FindingRow.owner_key, FindingRow.group, FindingRow.severity, FindingRow.rule
    )
    if dataset_id is not None:
        query = query.where(FindingRow.owner_key == "dataset:" + dataset_id)
    rows = tuple(session.scalars(query.limit(MAX_ENTRY_MEMBERS + 1)))
    if len(rows) > MAX_ENTRY_MEMBERS:
        raise invalid_field("findings", "发现行数不得超过查询预算")
    scan = session.scalar(select(DatasetScanRow).where(DatasetScanRow.is_current.is_(True)))
    roots = (
        ()
        if scan is None
        else tuple(
            session.scalars(
                select(ScanRootRow)
                .where(ScanRootRow.scan_id == scan.scan_id)
                .order_by(ScanRootRow.name)
            )
        )
    )
    enforced = account_id is not None and is_acl_enforced_for_member(
        session, account_id=account_id, role=role
    )
    if enforced and account_id is not None:
        readable = readable_root_names(session, account_id=account_id, role=role)
        denied_paths = denied_root_paths(session, account_id=account_id, role=role)
        roots = tuple(row for row in roots if row.name in readable)
        findings = _merge_filtered(
            session,
            rows,
            account_id=account_id,
            role=role,
            readable_roots=readable,
            denied_paths=denied_paths,
        )
    else:
        findings = merge(rows)
    try:
        return DatasetPanelResponse(
            findings=findings,
            storage_roots=tuple(
                IndexedStorageRoot.model_validate(
                    {
                        "name": row.name,
                        "path": row.path,
                        "online": row.online,
                        "reason": row.reason,
                        "checked_at": row.checked_at,
                    }
                )
                for row in roots
            ),
            indexed_at=scan.committed_at if scan else None,
        )
    except ValidationError as error:
        raise invalid_field("panel", "发现和根状态必须满足索引契约") from error


def _merge_filtered(
    session: Session,
    rows: tuple[FindingRow, ...],
    *,
    account_id: int,
    role: str | None,
    readable_roots: frozenset[str],
    denied_paths: tuple[Path, ...],
) -> tuple[FindingGroup, ...]:
    """按成员可见数据集与可读根过滤发现行及样例，剔除禁访内容后重算每组总数与样例。"""
    entry_paths = {
        row.owner_key.removeprefix("entry:") for row in rows if row.owner_key.startswith("entry:")
    }
    entry_to_dataset: dict[str, str | None] = (
        {
            path: ds_id
            for path, ds_id in session.execute(
                select(EntryRow.path, EntryRow.dataset_id).where(EntryRow.path.in_(entry_paths))
            ).all()
        }
        if entry_paths
        else {}
    )
    decoded_rows = tuple((row, decode(row)) for row in rows)
    dataset_ids: set[str] = set()
    for row, (_, _, samples) in decoded_rows:
        if row.owner_key.startswith("dataset:"):
            dataset_ids.add(row.owner_key.removeprefix("dataset:"))
        elif row.owner_key.startswith("entry:"):
            ds_id = entry_to_dataset.get(row.owner_key.removeprefix("entry:"))
            if ds_id is not None:
                dataset_ids.add(ds_id)
        for sample in samples:
            for item in sample.objects:
                if item.key == "dataset_id":
                    dataset_ids.add(item.value)
    scopes = resolve_dataset_access(session, dataset_ids, account_id=account_id, role=role)
    visible_datasets = {ds_id for ds_id, scope in scopes.items() if scope.visible}

    filtered: list[tuple[PanelGroup, PanelSeverity, str, int, tuple[Diagnostic, ...]]] = []
    for row, (group, severity, samples) in decoded_rows:
        if not _owner_visible(row.owner_key, entry_to_dataset, visible_datasets):
            continue
        kept = tuple(
            _redact_diagnostic(sample, denied_paths)
            for sample in samples
            if _sample_visible(sample, visible_datasets, readable_roots, denied_paths)
        )
        if not kept:
            continue
        removed = len(samples) - len(kept)
        adjusted_total = (
            len(kept) if len(samples) == row.total else max(len(kept), row.total - removed)
        )
        filtered.append((group, severity, row.rule, adjusted_total, kept))
    return _aggregate_rows(filtered)


def _owner_visible(
    owner_key: str,
    entry_to_dataset: dict[str, str | None],
    visible_datasets: set[str],
) -> bool:
    """按发现归属判断整行是否对普通成员可见；损坏无编号入口仅管理员可见。"""
    if owner_key.startswith("dataset:"):
        return owner_key.removeprefix("dataset:") in visible_datasets
    if owner_key.startswith("entry:"):
        ds_id = entry_to_dataset.get(owner_key.removeprefix("entry:"))
        return ds_id is not None and ds_id in visible_datasets
    return True


def _sample_visible(
    sample: Diagnostic,
    visible_datasets: set[str],
    readable_roots: frozenset[str],
    denied_paths: tuple[Path, ...],
) -> bool:
    """过滤涉及禁访存储根、禁访数据集或禁访路径的单条诊断样例。"""
    for item in sample.objects:
        if item.key in {"storage_root", "root", "storage_root_name"} and (
            item.value not in readable_roots
        ):
            return False
        if item.key == "dataset_id" and item.value not in visible_datasets:
            return False
        if (
            item.value.startswith("/")
            and redact_denied_path(item.value, denied_paths) != item.value
        ):
            return False
    return redact_denied_text(sample.actual, denied_paths) == sample.actual


def _redact_diagnostic(sample: Diagnostic, denied_paths: tuple[Path, ...]) -> Diagnostic:
    """对保留样例的剩余文本做兜底路径脱敏。"""
    if not denied_paths:
        return sample
    objects = tuple(
        DiagnosticObject(key=item.key, value=redact_denied_text(item.value, denied_paths))
        for item in sample.objects
    )
    actual = redact_denied_text(sample.actual, denied_paths)
    expected = (
        None if sample.expected is None else redact_denied_text(sample.expected, denied_paths)
    )
    if objects == sample.objects and actual == sample.actual and expected == sample.expected:
        return sample
    return sample.model_copy(update={"objects": objects, "actual": actual, "expected": expected})


def merge(rows: tuple[FindingRow, ...]) -> tuple[FindingGroup, ...]:
    """按四组/两级/来源/规则合并已聚合记录，不用样例长度替代原始总数。"""
    items: list[tuple[PanelGroup, PanelSeverity, str, int, tuple[Diagnostic, ...]]] = []
    for row in rows:
        group, severity, samples = decode(row)
        items.append((group, severity, row.rule, row.total, samples))
    return _aggregate_rows(items)


def _aggregate_rows(
    items: list[tuple[PanelGroup, PanelSeverity, str, int, tuple[Diagnostic, ...]]],
) -> tuple[FindingGroup, ...]:
    """将已过滤或全量发现行按统一四组/两级/来源/规则顺序合并。"""
    groups: dict[tuple[PanelGroup, PanelSeverity, str, str], tuple[int, list[Diagnostic]]] = {}
    for group, severity, rule, row_total, samples in items:
        key = (group, severity, samples[0].source, rule)
        total, retained = groups.get(key, (0, []))
        retained = sorted(retained + list(samples), key=sample_key)[:DIAGNOSTIC_SAMPLE_LIMIT]
        groups[key] = total + row_total, retained
    order = {value: number for number, value in enumerate(PanelGroup)}
    severity_order = {value: number for number, value in enumerate(PanelSeverity)}
    result: list[FindingGroup] = []
    for key in sorted(
        groups, key=lambda key: (order[key[0]], severity_order[key[1]], key[2], key[3])
    ):
        total, samples = groups[key]
        errors = total if key[1] is PanelSeverity.ACTION_REQUIRED else 0
        # 沿用统一诊断聚合器生成形状，再恢复索引中没有被样例截断的真实总数。
        diagnostics = replace(
            aggregate_diagnostics(samples)[0],
            total=total,
            error_count=errors,
            warning_count=total - errors,
        )
        result.append(FindingGroup(key[0], key[1], diagnostics))
    return tuple(result)


def decode(row: FindingRow) -> tuple[PanelGroup, PanelSeverity, tuple[Diagnostic, ...]]:
    """损坏记录不能静默成为空面板；一个聚合行必须只有一个来源/规则/级别。"""
    try:
        group, severity = PanelGroup(row.group), PanelSeverity(row.severity)
        samples = tuple(Diagnostic.model_validate(sample) for sample in row.samples)
        level = (
            DiagnosticLevel.ERROR
            if severity is PanelSeverity.ACTION_REQUIRED
            else DiagnosticLevel.WARNING
        )
        if (
            not samples
            or not 0 < len(samples) <= min(row.total, DIAGNOSTIC_SAMPLE_LIMIT)
            or len({sample.source for sample in samples}) != 1
            or any(sample.rule != row.rule or sample.level is not level for sample in samples)
        ):
            raise ValueError("发现聚合行不一致")
        return group, severity, samples
    except (ValueError, TypeError) as error:
        raise invalid_field("dataset_findings", "索引发现及总数必须一致且样例有界") from error


def sample_key(sample: Diagnostic) -> tuple[str, tuple[tuple[str, str], ...]]:
    """优先按入口路径排序，再用完整对象身份稳定消除相同路径的歧义。"""
    return next((item.value for item in sample.objects if item.key == "entry_path"), ""), tuple(
        (item.key, item.value) for item in sample.objects
    )

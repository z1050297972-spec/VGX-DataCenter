"""第一段持锁后的单次读取流程；复用入口快照构建索引结构，不重复读取或哈希导航JSON。"""

from collections.abc import Callable
from itertools import chain
from pathlib import Path

from rdp.infra.diagnostics import ExternalError
from rdp.jobs.datasets import _fingerprints
from rdp.jobs.datasets._issues import finding, input_error
from rdp.jobs.datasets.catalog import REQUIRED_DOCUMENTS
from rdp.jobs.datasets.fingerprint import EntryFingerprint, FileState, LinkFingerprint
from rdp.jobs.datasets.panel import NavigationRule, aggregate_findings, inspect_entry, inspect_views
from rdp.jobs.datasets.reading import discover_entries, read_entry
from rdp.jobs.datasets.scan_types import DatasetObservation, IndexedDataset
from rdp.jobs.datasets.types import EntrySnapshot, FindingGroup, JsonDocument


def observe(
    root: Path,
    requested: str | None,
    baseline: tuple[IndexedDataset, ...],
    checkpoint: Callable[[], None],
) -> tuple[tuple[DatasetObservation, ...], tuple[FindingGroup, ...]]:
    """全量发现后按编号筛选，旧入口集合也参加消失与变更判断。"""
    catalog = discover_entries(root)
    entries: list[EntrySnapshot] = []
    for location in catalog.entries:
        checkpoint()
        try:
            entries.append(read_entry(root, location, checkpoint=checkpoint))
        except ExternalError:
            issue = finding(str(location.path), "NAV_UNREADABLE", "入口目录无法读取")
            docs = tuple(
                JsonDocument(name, None, None, None, (issue,)) for name in REQUIRED_DOCUMENTS
            )
            entries.append(
                EntrySnapshot(
                    location,
                    docs,
                    None,
                    (),
                    (),
                    (),
                    False,
                    None,
                    (issue,),
                    navigation_readable=False,
                )
            )
    captured = {
        str(entry.location.path): (
            _structure(entry),
            frozenset(_identities(entry)),
            entry.navigation_readable,
        )
        for entry in entries
    }
    previous = {item.dataset_id or "entry:" + item.entry_paths[0]: item for item in baseline}
    previous_owners = {path: key for key, item in previous.items() for path in item.entry_paths}
    groups: dict[str, list[EntrySnapshot]] = {}
    for entry in entries:
        path = str(entry.location.path)
        key = entry.dataset_id or "entry:" + str(entry.location.path)
        unreadable = not entry.navigation_readable or any(
            issue.diagnostic.rule == NavigationRule.JSON_UNREADABLE for issue in entry.findings
        )
        # 读取失败不能成为改身份或删除的证据；先归还旧归属，提交计划再保留旧索引。
        if unreadable and path in previous_owners:
            key = previous_owners[path]
        if (
            requested is None
            or key == requested
            or (entry.dataset_id is None and path in previous_owners)
        ):
            groups.setdefault(key, []).append(entry)
    if requested is not None and requested not in groups and requested not in previous:
        raise input_error(requested, "导航及索引均没有此数据集")
    result: list[DatasetObservation] = []
    for key in sorted(groups.keys() | previous.keys()):
        selected = tuple(groups.get(key, ()))
        prior = previous.get(key)
        dataset_id = prior.dataset_id if prior else selected[0].dataset_id if selected else None
        known = prior.entry_paths if prior else tuple(str(item.location.path) for item in selected)
        fp = _fingerprints.select(root, dataset_id, known, captured, checkpoint)
        # 旧归属只用于故障保留；身份未读出的入口不能参加跨视图身份比较。
        comparable = tuple(item for item in selected if item.dataset_id == dataset_id)
        issues = aggregate_findings(
            chain(
                (issue for item in selected for issue in (*item.findings, *inspect_entry(item))),
                inspect_views(comparable),
            )
        )
        failed = tuple(
            str(item.location.path)
            for item in selected
            if any(doc.payload is None for doc in item.documents)
        )
        result.append(DatasetObservation(dataset_id, selected, fp, issues, failed))
    return tuple(result), aggregate_findings(catalog.findings)


def _structure(entry: EntrySnapshot) -> EntryFingerprint:
    """结构只复用首次读取的名字及实际链接，不再打开任何JSON。"""
    return EntryFingerprint(
        path=str(entry.location.path),
        state=FileState.PRESENT if entry.navigation_readable else FileState.UNREADABLE,
        names=entry.entry_names,
        json_files=(),
        links=tuple(
            LinkFingerprint(name=name, target=target) for name, target in entry.observed_links
        ),
    )


def _identities(entry: EntrySnapshot) -> set[str]:
    """身份关联复用已解析的三份JSON，冲突仍由面板诊断展示。"""
    return {str(doc.payload["dataset_id"]) for doc in entry.documents if doc.payload is not None}

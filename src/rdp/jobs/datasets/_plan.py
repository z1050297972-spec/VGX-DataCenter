"""扫描发布纯计划；采用单次导航观察，读取失败保留旧索引，不比较内容指纹。"""

from dataclasses import replace
from datetime import datetime

from rdp.infra.diagnostics import DefectError
from rdp.jobs import _storage
from rdp.jobs.datasets._issues import finding
from rdp.jobs.datasets.fingerprint import DatasetFingerprint
from rdp.jobs.datasets.panel import NavigationRule, aggregate_findings
from rdp.jobs.datasets.scan_types import (
    DatasetObservation,
    IndexReplacement,
    NavigationScan,
    StorageScan,
)
from rdp.jobs.datasets.types import Finding


def plan(
    navigation: NavigationScan,
    storage: StorageScan,
    current: tuple[DatasetFingerprint, ...],
    now: datetime,
) -> IndexReplacement:
    """先验证范围，再分别列出替换、删除和跳过，不触碰数据库。"""
    now = _storage.moment(now)
    _validate_storage(navigation, storage)
    if len(current) != len(navigation.datasets):
        raise DefectError()
    accepted: list[DatasetObservation] = []
    skipped: list[DatasetObservation] = []
    removed: list[str] = []
    removed_entries: list[str] = []
    unreadable = {
        str(entry.location.path)
        for item in navigation.datasets
        for entry in item.entries
        if not entry.navigation_readable
        or any(issue.diagnostic.rule == NavigationRule.JSON_UNREADABLE for issue in entry.findings)
    }
    protected = {
        path
        for prior in navigation.baseline
        if unreadable.intersection(prior.entry_paths)
        for path in prior.entry_paths
    }
    for item, captured in zip(navigation.datasets, current, strict=True):
        if captured.dataset_id != item.dataset_id or captured.nav_root != item.fingerprint.nav_root:
            raise DefectError()
        # 只按本次明确的I/O失败保护旧归属；合法内容变化或JSON语法错误不触发保留。
        if any(entry.path in protected for entry in item.fingerprint.entries):
            skipped.append(item)
            continue
        # 发现枚举失败已在采集阶段抛出；未发现且没有读取故障的旧入口才可删除。
        if not item.entries:
            if item.dataset_id is not None:
                removed.append(item.dataset_id)
            else:
                removed_entries.extend(entry.path for entry in item.fingerprint.entries)
        else:
            accepted.append(item)
    return IndexReplacement(
        navigation,
        storage,
        tuple(accepted),
        tuple(removed),
        tuple(removed_entries),
        tuple(skipped),
        aggregate_findings(_read_notice(item) for item in skipped),
        now,
    )


def _read_notice(item: DatasetObservation) -> Finding:
    """明确告知用户本次读取失败保留旧值，不将正常内容变化误称为冲突。"""
    issue = finding(
        item.dataset_id or item.fingerprint.entries[0].path,
        "NAV_READ_FAILED",
        "导航文件或入口目录无法读取，本次观察未发布",
        notice=True,
    )
    return replace(
        issue,
        diagnostic=issue.diagnostic.model_copy(
            update={
                "consequence": "保留该数据集上次可用索引和统计，不将读取失败当成入口消失",
                "next_step": "恢复文件或目录读取后重新扫描",
            }
        ),
    )


def _validate_storage(navigation: NavigationScan, storage: StorageScan) -> None:
    """阶段结果只能引用同一次导航快照里的入口和数组序号，不能静默丢弃坏交接。"""
    entries = {
        str(entry.location.path): entry for item in navigation.datasets for entry in item.entries
    }
    seen: set[tuple[str, str, int]] = set()
    for kind, observations in (("links", storage.links), ("sources", storage.sources)):
        for observed in observations:
            entry = entries.get(observed.entry_path)
            identity = kind, observed.entry_path, observed.ordinal
            if entry is None or identity in seen:
                raise DefectError()
            limit = len(entry.links) if kind == "links" else len(entry.sources)
            if not 0 <= observed.ordinal < limit:
                raise DefectError()
            _storage.moment(observed.checked_at)
            seen.add(identity)

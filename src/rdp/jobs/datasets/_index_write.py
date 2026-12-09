"""已核对计划的SQL执行；全部写入由外层单事务提交，不读导航或存储根。"""

import hashlib
import json
from collections.abc import Iterable
from pathlib import Path
from typing import cast

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from rdp.collection._references import references as collection_references
from rdp.collection.index_models import DatasetCollectionRobotRow, DatasetCollectionRow
from rdp.infra.config import StorageRootConfig
from rdp.infra.diagnostics import DefectError
from rdp.jobs.datasets._issues import finding
from rdp.jobs.datasets.lineage_models import DatasetLineageRow
from rdp.jobs.datasets.models import (
    DatasetRow,
    DatasetScanRow,
    DocumentRow,
    EntryRow,
    FindingRow,
    LinkRow,
    ScanRootRow,
    SourceRow,
)
from rdp.jobs.datasets.panel import aggregate_findings
from rdp.jobs.datasets.scan_types import (
    DatasetObservation,
    IndexReplacement,
    LinkCheck,
    LinkStatus,
    ScanPublication,
    SourceCheck,
    SourceStatus,
    StorageStage,
)
from rdp.jobs.datasets.types import EntrySnapshot, Finding, FindingGroup, View


def compute_data_signature(
    sources: Iterable[tuple[str, str, str | None, str | None, float | None, str | None, str]],
    links: Iterable[tuple[str, str]],
    *,
    data_revision: int | None = None,
) -> str:
    """基于按任务入口的客观数据块、链接快照及原位工具修订代次计算确定性 SHA-256 签名。

    仅纳入客观数据结构、已测元信息与原位修改工具推进的 data_revision，
    不纳入主观描述或标签字段，避免编辑文本误触发模型重检。
    """
    ordered_sources = sorted(
        sources,
        key=lambda item: (item[0], item[1], item[2] or "", item[3] or "", item[6]),
    )
    ordered_links = sorted(links, key=lambda item: (item[0], item[1]))
    payload: dict[str, object] = {
        "sources": [
            [source_id, direct_path, fmt, version, meta_fps, meta_robot_type, status]
            for source_id, direct_path, fmt, version, meta_fps, meta_robot_type, status in ordered_sources
        ],
        "links": [[name, source_path] for name, source_path in ordered_links],
    }
    if data_revision is not None:
        payload["data_revision"] = data_revision
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def apply(session: Session, plan: IndexReplacement) -> ScanPublication:
    """先发布新代次、再替换指定归属；任一flush失败均由外层回滚。"""
    used = session.info.setdefault("dataset_plans", set())
    if not isinstance(used, set) or id(plan) in used:
        raise DefectError()
    cast(set[int], used).add(id(plan))
    registered_names = [root.name for root in plan.navigation.registered_roots]
    previous_roots = (
        tuple(
            session.scalars(
                select(ScanRootRow)
                .where(ScanRootRow.name.in_(registered_names))
                .order_by(ScanRootRow.scan_id.desc())
            )
        )
        if registered_names
        else ()
    )
    session.execute(update(DatasetScanRow).values(is_current=False))
    nav = plan.navigation
    scan = DatasetScanRow(
        job_id=nav.job_id,
        scope="all" if nav.requested_dataset_id is None else "dataset",
        requested_dataset_id=nav.requested_dataset_id,
        started_at=nav.started_at,
        navigation_finished_at=nav.finished_at,
        committed_at=plan.committed_at,
        navigation_elapsed_s=nav.elapsed_s,
        lock_held_s=nav.lock_held_s,
        storage_stage=plan.storage.stage.value,
        is_current=True,
    )
    session.add(scan)
    session.flush()
    _roots(session, plan, scan.scan_id, previous_roots)
    for identity in plan.deleted_dataset_ids:
        session.execute(delete(DatasetRow).where(DatasetRow.dataset_id == identity))
        session.execute(delete(FindingRow).where(FindingRow.owner_key == "dataset:" + identity))
    for path in plan.deleted_entry_paths:
        session.execute(delete(EntryRow).where(EntryRow.path == path))
        session.execute(delete(FindingRow).where(FindingRow.owner_key == "entry:" + path))
    # 预构建有效入口的磁盘与 meta 检查字典，在插入 LinkRow/SourceRow 时一次写齐，省去同事务数万次二次 UPDATE。
    skipped_paths = {str(entry.location.path) for item in plan.skipped for entry in item.entries}
    accepted_paths = {
        str(entry.location.path) for item in plan.accepted for entry in item.entries
    } - skipped_paths
    link_checks = {
        (check.entry_path, check.ordinal): check
        for check in plan.storage.links
        if check.entry_path in accepted_paths
    }
    source_checks = {
        (check.entry_path, check.ordinal): check
        for check in plan.storage.sources
        if check.entry_path in accepted_paths
    }
    storage_checks = (link_checks, source_checks)
    # 仅本次扫描完整执行了第二段且确认在线的已登记存储根，才视为“本次已在线检查”。
    online_root_names: frozenset[str] = (
        frozenset(root.name for root in plan.storage.roots if root.online)
        if plan.storage.stage is StorageStage.COMPLETED
        else frozenset()
    )
    collection_count = sum(
        _dataset(
            session,
            observation,
            scan.scan_id,
            storage_checks,
            nav.registered_roots,
            online_root_names,
        )
        for observation in plan.accepted
    )
    if nav.requested_dataset_id is None:
        _findings(session, "global", nav.global_findings, scan.scan_id, clear=True)
    _findings(session, "global", plan.notices, scan.scan_id, clear=False)
    storage_count = _storage_findings(session, plan)
    session.flush()
    _cleanup(session)
    entries = sum(len(item.entries) for item in nav.datasets)
    failed = sum(len(item.failed_entry_paths) for item in nav.datasets)
    count = sum(group.diagnostics.total for item in plan.accepted for group in item.findings)
    count += sum(group.diagnostics.total for group in nav.global_findings + plan.notices)
    return ScanPublication(
        scan.scan_id,
        sum(item.dataset_id is not None for item in plan.accepted),
        entries,
        failed,
        len(plan.skipped),
        count + storage_count + collection_count,
        len(plan.skipped) + plan.storage.warning_count,
    )


def _roots(
    session: Session, plan: IndexReplacement, scan_id: int, previous: tuple[ScanRootRow, ...]
) -> None:
    """未检查的根只沿用身份相同的旧观察，不能用同名新挂载冒充在线。"""
    observed = {item.name: item for item in plan.storage.roots}
    for root in plan.navigation.registered_roots:
        current = observed.get(root.name)
        old = next(
            (
                item
                for item in previous
                if (item.name, item.path, item.uuid, item.nfs_export)
                == (root.name, str(root.path), root.uuid, root.nfs_export)
            ),
            None,
        )
        session.add(
            ScanRootRow(
                scan_id=scan_id,
                name=root.name,
                path=str(root.path),
                uuid=root.uuid,
                nfs_export=root.nfs_export,
                writable=root.writable,
                online=current.online if current else old.online if old else None,
                reason=current.reason.value
                if current and current.reason
                else old.reason
                if old and current is None
                else None,
                checked_at=current.checked_at if current else old.checked_at if old else None,
            )
        )


def _dataset(
    session: Session,
    item: DatasetObservation,
    scan_id: int,
    storage_checks: tuple[dict[tuple[str, int], LinkCheck], dict[tuple[str, int], SourceCheck]],
    registered_roots: tuple[StorageRootConfig, ...],
    online_root_names: frozenset[str],
) -> int:
    """规范副本唯一才取其数据集属性；重复或缺失时保留全部入口供面板处理。"""
    if not item.entries:
        return 0
    entry_paths = [str(entry.location.path) for entry in item.entries]
    old_entries = {
        row.path: row
        for row in session.scalars(select(EntryRow).where(EntryRow.path.in_(entry_paths)))
    }
    old_links_by_path: dict[str, list[LinkRow]] = {}
    for link_row in session.scalars(
        select(LinkRow).where(LinkRow.entry_path.in_(entry_paths)).order_by(LinkRow.ordinal)
    ):
        old_links_by_path.setdefault(link_row.entry_path, []).append(link_row)
    old_sources_by_path: dict[str, list[SourceRow]] = {}
    for source_row in session.scalars(
        select(SourceRow).where(SourceRow.entry_path.in_(entry_paths)).order_by(SourceRow.ordinal)
    ):
        old_sources_by_path.setdefault(source_row.entry_path, []).append(source_row)
    for expunged in (
        *old_entries.values(),
        *(r for group in old_links_by_path.values() for r in group),
        *(r for group in old_sources_by_path.values() for r in group),
    ):
        session.expunge(expunged)
    canonical = tuple(entry for entry in item.entries if entry.location.view is View.TASK)
    selected = canonical[0] if len(canonical) == 1 else None
    collection_findings = ()
    if item.dataset_id is not None:
        old = session.get(DatasetRow, item.dataset_id)
        same = selected is not None and _same_links(
            selected, item, tuple(old_links_by_path.get(str(selected.location.path), ()))
        )
        data_signature = _dataset_data_signature(
            selected,
            old,
            tuple(old_sources_by_path.get(str(selected.location.path), ()))
            if selected is not None
            else (),
            storage_checks,
            registered_roots,
            online_root_names,
        )
        values = DatasetRow(
            dataset_id=item.dataset_id,
            name=selected.location.dataset_name
            if selected
            else item.entries[0].location.dataset_name,
            canonical_entry_path=str(selected.location.path) if selected else None,
            scan_id=scan_id,
            fingerprint=item.fingerprint.model_dump(mode="json"),
            data_origin=selected.data_origin if selected else "unknown",
            scene=list(selected.scene) if selected else [],
            tasks=list(selected.tasks) if selected else [],
            robot_model=selected.robot_model if selected else None,
            fps=selected.fps if selected else None,
            data_signature=data_signature,
            recorded_size_bytes=None,
            size_bytes=old.size_bytes if old and same else None,
            size_checked_at=old.size_checked_at if old and same else None,
        )
        session.merge(values)
        session.flush()
        collection_findings = _replace_collection_index(session, item.dataset_id, selected)
        _replace_lineage_index(session, item.dataset_id, selected)
        session.execute(
            delete(EntryRow).where(
                EntryRow.dataset_id == item.dataset_id, EntryRow.path.not_in(entry_paths)
            )
        )
    for entry in item.entries:
        path = str(entry.location.path)
        _entry(
            session,
            entry,
            item,
            scan_id,
            old_entries.get(path),
            tuple(old_links_by_path.get(path, ())),
            tuple(old_sources_by_path.get(path, ())),
            storage_checks,
        )
    owner = (
        "dataset:" + item.dataset_id
        if item.dataset_id
        else "entry:" + str(item.entries[0].location.path)
    )
    _findings(session, owner, item.findings, scan_id, clear=True)
    _findings(session, owner, aggregate_findings(collection_findings), scan_id, clear=False)
    return len(collection_findings)


def _dataset_data_signature(
    selected: EntrySnapshot | None,
    old: DatasetRow | None,
    old_sources: tuple[SourceRow, ...],
    storage_checks: tuple[dict[tuple[str, int], LinkCheck], dict[tuple[str, int], SourceCheck]],
    registered_roots: tuple[StorageRootConfig, ...],
    online_root_names: frozenset[str],
) -> str | None:
    """计算规范入口的客观 data_signature；任一关联已登记存储根离线或未检查时保留旧值。"""
    if selected is None:
        return None
    link_checks, source_checks = storage_checks
    entry_path = str(selected.location.path)
    registered_names = {root.name for root in registered_roots}
    involved_roots: set[str] = set()

    def _match_registered(raw_path: str) -> None:
        if not raw_path.startswith("/"):
            return
        candidate = Path(raw_path)
        for root in registered_roots:
            if candidate.is_relative_to(root.path):
                involved_roots.add(root.name)

    for root_path in selected.dataset_roots:
        _match_registered(root_path)

    has_offline_observation = False
    for ordinal, link in enumerate(selected.links):
        _match_registered(link.source_path)
        link_check = link_checks.get((entry_path, ordinal))
        if link_check is not None:
            if link_check.storage_root_name in registered_names:
                involved_roots.add(link_check.storage_root_name)
            if link_check.status is LinkStatus.OFFLINE:
                has_offline_observation = True

    old_sources_map: dict[tuple[str, str], SourceRow] = {}
    for row in old_sources:
        old_sources_map.setdefault((row.source_id, row.direct_path), row)

    source_items: list[tuple[str, str, str | None, str | None, float | None, str | None, str]] = []
    for ordinal, source in enumerate(selected.sources):
        _match_registered(source.direct_path)
        source_check = source_checks.get((entry_path, ordinal))
        if source_check is not None:
            if source_check.storage_root_name in registered_names:
                involved_roots.add(source_check.storage_root_name)
            if source_check.status is SourceStatus.OFFLINE:
                has_offline_observation = True
        prior = old_sources_map.get((source.source_id, source.direct_path))
        meta_fps = source_check.fps if source_check else prior.fps if prior else None
        meta_robot_type = (
            source_check.robot_type if source_check else prior.robot_type if prior else None
        )
        status = (
            source_check.status.value if source_check else prior.status if prior else "unchecked"
        )
        source_items.append(
            (
                source.source_id,
                source.direct_path,
                source.format,
                source.version,
                meta_fps,
                meta_robot_type,
                status,
            )
        )

    # 涉及任一本次离线或未检查的已登记存储根时，不能用不完整或 offline 状态覆写历史客观签名。
    if has_offline_observation or not (involved_roots <= online_root_names):
        return old.data_signature if old is not None else None

    link_items = [(link.name, link.source_path) for link in selected.links]
    info_payload = selected.documents[1].payload if len(selected.documents) > 1 else None
    raw_revision = info_payload.get("data_revision") if isinstance(info_payload, dict) else None
    data_revision = raw_revision if type(raw_revision) is int and raw_revision > 0 else None
    return compute_data_signature(source_items, link_items, data_revision=data_revision)


def _replace_collection_index(
    session: Session, dataset_id: str, entry: EntrySnapshot | None
) -> tuple[Finding, ...]:
    """规范副本唯一时才投影，先删除旧关联，未知编号仍保留在新索引中。"""
    session.execute(
        delete(DatasetCollectionRow).where(DatasetCollectionRow.dataset_id == dataset_id)
    )
    value = entry.collection if entry else None
    if value is None or entry is None:
        return ()
    session.add(
        DatasetCollectionRow(
            dataset_id=dataset_id,
            status=value.status,
            method_id=value.method_id,
            purpose_id=value.purpose_id,
        )
    )
    # 先写父行再写关联，SQLite 外键即时检查；关联顺序保留导航中的选择顺序。
    session.flush()
    session.add_all(
        [
            DatasetCollectionRobotRow(dataset_id=dataset_id, robot_id=identifier, ordinal=ordinal)
            for ordinal, identifier in enumerate(value.robot_ids)
        ]
    )
    issues: list[Finding] = []
    for field, model, identifiers in collection_references(value):
        existing = set(session.scalars(select(model.id).where(model.id.in_(identifiers))))
        for identifier in identifiers:
            if identifier not in existing:
                issues.append(
                    finding(
                        str(entry.location.path),
                        "COLLECTION_UNKNOWN_REF",
                        f"collection.{field} 引用了不存在的编号 {identifier}",
                        notice=True,
                    )
                )
    return tuple(issues)


def _replace_lineage_index(session: Session, dataset_id: str, entry: EntrySnapshot | None) -> None:
    """只投影唯一规范入口，删除旧关联和新增关联由扫描发布事务一起提交。"""
    session.execute(delete(DatasetLineageRow).where(DatasetLineageRow.dataset_id == dataset_id))
    if entry is None:
        return
    session.add_all(
        [
            DatasetLineageRow(
                dataset_id=dataset_id,
                ordinal=ordinal,
                record_id=value.record_id,
                input_dataset_id=value.dataset_id,
                note=value.note,
                removable=value.removable,
            )
            for ordinal, value in enumerate(entry.lineage)
        ]
    )


def _same_links(
    entry: EntrySnapshot, observation: DatasetObservation, links: tuple[LinkRow, ...]
) -> bool:
    """统计与磁盘观察只能复用于相同目标，不能仅用入口路径判断。"""
    fingerprint = next(
        item for item in observation.fingerprint.entries if item.path == str(entry.location.path)
    )
    actual = {link.name: link.target for link in fingerprint.links}
    return tuple((row.name, row.source_path, row.observed_target) for row in links) == tuple(
        (row.name, row.source_path, actual.get(row.name)) for row in entry.links
    )


def _entry(
    session: Session,
    entry: EntrySnapshot,
    item: DatasetObservation,
    scan_id: int,
    old: EntryRow | None,
    old_links: tuple[LinkRow, ...],
    old_sources: tuple[SourceRow, ...],
    storage_checks: tuple[dict[tuple[str, int], LinkCheck], dict[tuple[str, int], SourceCheck]],
) -> None:
    """删除与重建在同事务，统计保留需先比较旧链接；不会出现可见的空入口。"""
    link_checks, source_checks = storage_checks
    path = str(entry.location.path)
    same = old is not None and _same_links(entry, item, old_links)
    session.execute(delete(EntryRow).where(EntryRow.path == path))
    fp = next(part for part in item.fingerprint.entries if part.path == path)
    session.add(
        EntryRow(
            path=path,
            dataset_id=item.dataset_id,
            scan_id=scan_id,
            view=entry.location.view.value,
            format=entry.location.format,
            version=entry.location.version,
            name=entry.location.dataset_name,
            dataset_roots=list(entry.dataset_roots),
            provenance_present=entry.provenance_present,
            fingerprint=fp.model_dump(mode="json"),
            recorded_size_bytes=None,
            size_bytes=old.size_bytes if old and same else None,
            size_checked_at=old.size_checked_at if old and same else None,
            aria2_count=old.aria2_count if old and same else None,
            incomplete_count=old.incomplete_count if old and same else None,
        )
    )
    session.flush()
    # 详情接口始终从导航层原文件实时读取 JSON；索引表仅保留版本与摘要元数据，不持久化数 MB 的死载荷以消除数据库与 -wal 膨胀。
    for doc in entry.documents:
        session.add(
            DocumentRow(
                entry_path=path,
                name=doc.name,
                payload=None,
                schema_version=doc.schema_version,
                sha256=doc.sha256,
            )
        )
    actual = {link.name: link.target for link in fp.links}
    old_links_map: dict[tuple[str, str, str | None], LinkRow] = {}
    for row in old_links:
        old_links_map.setdefault((row.name, row.source_path, row.observed_target), row)
    for ordinal, link in enumerate(entry.links):
        prior = old_links_map.get((link.name, link.source_path, actual.get(link.name)))
        link_check = link_checks.get((path, ordinal))
        session.add(
            LinkRow(
                entry_path=path,
                ordinal=ordinal,
                name=link.name,
                source_path=link.source_path,
                source_type=link.source_type,
                derived_entry_path=link.entry_path,
                observed_target=actual.get(link.name),
                storage_root_name=link_check.storage_root_name
                if link_check
                else prior.storage_root_name
                if prior
                else None,
                status=link_check.status.value
                if link_check
                else prior.status
                if prior
                else "unchecked",
                checked_at=link_check.checked_at
                if link_check
                else prior.checked_at
                if prior
                else None,
                size_bytes=prior.size_bytes if prior else None,
                size_checked_at=prior.size_checked_at if prior else None,
            )
        )
    old_sources_map: dict[tuple[str, str], SourceRow] = {}
    for row in old_sources:
        old_sources_map.setdefault((row.source_id, row.direct_path), row)
    for ordinal, source in enumerate(entry.sources):
        prior_source = old_sources_map.get((source.source_id, source.direct_path))
        _source(session, entry, ordinal, prior_source, source_checks.get((path, ordinal)))


def _source(
    session: Session,
    entry: EntrySnapshot,
    ordinal: int,
    prior: SourceRow | None,
    check: SourceCheck | None,
) -> None:
    """插入时直接合并本次磁盘检查或沿用同身份旧观察，省去同事务二次 UPDATE。"""
    source = entry.sources[ordinal]
    fps = check.fps if check else prior.fps if prior else None
    fps_rounded = (
        (int(check.fps + 0.5) if check.fps is not None else None)
        if check
        else prior.fps_rounded
        if prior
        else None
    )
    session.add(
        SourceRow(
            entry_path=str(entry.location.path),
            ordinal=ordinal,
            source_id=source.source_id,
            original_path=source.original_path,
            direct_path=source.direct_path,
            derived_entry_path=source.entry_path,
            format=source.format,
            version=source.version,
            validation_status=source.validation_status,
            storage_root_name=check.storage_root_name
            if check
            else prior.storage_root_name
            if prior
            else None,
            status=check.status.value if check else prior.status if prior else "unchecked",
            checked_at=check.checked_at if check else prior.checked_at if prior else None,
            robot_type=check.robot_type if check else prior.robot_type if prior else None,
            fps=fps,
            fps_rounded=fps_rounded,
            codebase_version=check.codebase_version
            if check
            else prior.codebase_version
            if prior
            else None,
            meta_checked_at=check.meta_checked_at
            if check
            else prior.meta_checked_at
            if prior
            else None,
        )
    )


def _findings(
    session: Session, owner: str, findings: tuple[FindingGroup, ...], scan_id: int, *, clear: bool
) -> None:
    """只替换①②组，NOT_RUN不能抹掉第02张已保存的磁盘发现。"""
    if clear:
        session.execute(
            delete(FindingRow).where(
                FindingRow.owner_key == owner, FindingRow.group.in_(("json", "views"))
            )
        )
    for group in findings:
        session.merge(
            FindingRow(
                owner_key=owner,
                group=group.group.value,
                severity=group.severity.value,
                rule=group.diagnostics.rule,
                scan_id=scan_id,
                total=group.diagnostics.total,
                samples=[sample.model_dump(mode="json") for sample in group.diagnostics.samples],
            )
        )


def _cleanup(session: Session) -> None:
    """只清已经没有索引引用的旧代次及其存储根状态行，跳过数据集依旧引用其原扫描元数据。"""
    referenced = (
        set(session.scalars(select(DatasetRow.scan_id).distinct()))
        | set(session.scalars(select(EntryRow.scan_id).distinct()))
        | set(session.scalars(select(FindingRow.scan_id).distinct()))
    )
    obsolete_stmt = select(DatasetScanRow.scan_id).where(DatasetScanRow.is_current.is_(False))
    if referenced:
        obsolete_stmt = obsolete_stmt.where(DatasetScanRow.scan_id.not_in(referenced))
    obsolete_ids = tuple(session.scalars(obsolete_stmt))
    if not obsolete_ids:
        return
    session.execute(delete(ScanRootRow).where(ScanRootRow.scan_id.in_(obsolete_ids)))
    session.execute(delete(DatasetScanRow).where(DatasetScanRow.scan_id.in_(obsolete_ids)))


def _storage_findings(session: Session, plan: IndexReplacement) -> int:
    """完成第二段才替换对应发现；单数据集扫描保留全局和其他数据集发现。"""
    if plan.storage.stage.value == "not_run":
        return 0
    skipped_paths = {str(entry.location.path) for item in plan.skipped for entry in item.entries}
    owners = {
        "dataset:" + item.dataset_id
        if item.dataset_id
        else "entry:" + str(item.entries[0].location.path)
        for item in plan.accepted
        if item.entries
        and not any(str(entry.location.path) in skipped_paths for entry in item.entries)
    }
    if plan.navigation.requested_dataset_id is None:
        owners.add("global")
    session.execute(
        delete(FindingRow).where(
            FindingRow.owner_key.in_(owners),
            (FindingRow.group == "disk") | (FindingRow.rule == "STORAGE_OFFLINE"),
        )
    )
    scan_id = session.scalar(
        select(DatasetScanRow.scan_id).where(DatasetScanRow.is_current.is_(True))
    )
    if scan_id is None:
        raise DefectError()
    count = 0
    for owner, group in plan.storage.findings:
        if owner in owners:
            _findings(session, owner, (group,), scan_id, clear=False)
            count += group.diagnostics.total
    return count

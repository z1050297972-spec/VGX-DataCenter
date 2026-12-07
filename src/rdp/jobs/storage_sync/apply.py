"""存储根同步应用作业的导航层写入计划构造与执行（worker 专属，Platform v2 F1）。

安全与架构边界：
- 本模块直接构造 NavWritePlan 并调用 navwrite.pipeline.run_write_plan，仅允许 worker 一侧导入
  （已在 pyproject.toml 加入 import-linter 禁入契约，严禁 rdp.api / rdp.ops 导入）；
- 锁内 prepare_locked 仅读取本地导航层与勾选目标数据集，绝不访问存储根/NAS，也不因无关数据集
  变动（如自动大小统计）导致整批冲突；
- 对既有数据集的增量更新、改名与路径迁移，仅刷新客观事实字段（links/sources/dataset_roots/
  衍生格式入口与观测版本），100% 原样保留人工标注（数据集信息.json 与来源.json）；
- 对勾选移除项使用 MovePathStep 移入 已移除/<dataset_id>_<name>/，绝不删除磁盘数据、不复用编号。
"""

from __future__ import annotations

import hashlib
import math
import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path, PurePosixPath
from typing import cast

from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import ConflictError
from rdp.jobs._dataset_profile import DatasetProfile, ProfileOptions, extract_dataset_profile
from rdp.jobs._download_receipt import build_download_lineage
from rdp.jobs.datasets import fingerprint as dataset_fingerprint
from rdp.jobs.datasets.catalog import (
    FORMAT_DIRECTORIES,
    NON_DATASET_DIRECTORIES,
    PROVENANCE_DOCUMENT,
    REQUIRED_DOCUMENTS,
)
from rdp.jobs.datasets.reading import discover_entries, read_entry
from rdp.jobs.datasets.types import EntryLocation, EntrySnapshot, JsonObject, JsonValue, View
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite import _create_plan as create_plan
from rdp.jobs.navwrite.allocation import scan_max_dataset_number
from rdp.jobs.navwrite.create_models import (
    DatasetInformation,
    DatasetInformationField,
    validate_entry_name,
)
from rdp.jobs.navwrite.errors import nav_conflict_error, nav_input_error
from rdp.jobs.navwrite.jsonio import dump_navigation_json, regenerate_derived_fields
from rdp.jobs.navwrite.models import (
    ApplyResult,
    CheckNote,
    CheckScope,
    MakeDirStep,
    MovePathStep,
    NavOperation,
    NavPreview,
    NavWritePlan,
    PlanReport,
    PreviewState,
    RemovePathStep,
    SetLinkStep,
    Step,
    WriteFileStep,
)
from rdp.jobs.navwrite.pipeline import NavWriteDependencies, run_write_plan
from rdp.jobs.navwrite.policy import DATASET_ID_PREFIX, DATASET_NUMBER_MIN_DIGITS, REMOVED_DIRNAME
from rdp.jobs.navwrite.preview_state import capture_preview_state
from rdp.jobs.navwrite.provenance import dump_provenance, new_provenance, with_lineage_record
from rdp.jobs.navwrite.replica import filter_subtasks, generate_format_entry
from rdp.jobs.navwrite.repoint import Replacements
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.records import find_job
from rdp.jobs.storage_sync.models import (
    DEFAULT_NEW_DATA_ORIGIN,
    STORAGE_SYNC_SCAN_TYPE,
    SYNC_REPORT_RETENTION_DAYS,
    ApplyItemSelection,
    DetectedFormatInfo,
    ExistingUpdateCandidate,
    NewDatasetCandidate,
    PathMigrationCandidate,
    RenameCandidate,
    StorageSyncApplyParams,
    StorageSyncPreviewReport,
    SuspectedRemovalCandidate,
    UnregisteredNavCandidate,
)
from rdp.jobs.storage_sync.scanner import fit_dataset_name_utf8, removed_target_dirname
from rdp.jobs.storage_sync.store import read_scan_report
from rdp.jobs.types import JobState
from rdp.storage_access.covered import normalize_storage_path
from rdp.storage_access.exclusion import mark_path_migration_applied

_RULE = "STORAGE_SYNC_APPLY"
# 与 dataset_entries 表 CHECK 约束对齐：仅这三种已登记格式允许在 按格式/ 下建立衍生入口。
_SUPPORTED_FORMAT_VIEW_KEYS: frozenset[str] = frozenset({"lerobot", "mcap", "archives"})


@dataclass(frozen=True)
class _ReplicaCommitOptions:
    """规范副本与按格式副本联动提交参数包，收敛软链增量与伴随文档重写结果。"""

    removed_link_names: set[str] | None = None
    added_links: list[tuple[str, str]] | None = None
    repointed_links: dict[str, str] | None = None
    prefix_migration: tuple[str, str] | None = None
    companion_docs: tuple[bytes | None, bytes | None] = (None, None)


@dataclass
class _ReportIndex:
    """将扫描报告的五类可勾选候选按 item_id 建立索引，便于 O(1) 校验与提取。"""

    new_datasets: dict[str, NewDatasetCandidate]
    renames: dict[str, RenameCandidate]
    updates: dict[str, ExistingUpdateCandidate]
    removals: dict[str, SuspectedRemovalCandidate]
    migrations: dict[str, PathMigrationCandidate]
    unregistered_nav_entries: dict[str, UnregisteredNavCandidate]

    @classmethod
    def from_report(cls, report: StorageSyncPreviewReport) -> _ReportIndex:
        return cls(
            new_datasets={item.item_id: item for item in report.new_datasets},
            renames={item.item_id: item for item in report.renames_or_replacements},
            updates={item.item_id: item for item in report.existing_updates},
            removals={item.item_id: item for item in report.suspected_removals},
            migrations={item.item_id: item for item in report.path_migrations},
            unregistered_nav_entries={
                item.item_id: item for item in (report.unregistered_nav_entries or ())
            },
        )


def execute_storage_sync_apply(
    context: ExecutionContext,
    dependencies: NavWriteDependencies,
    params: StorageSyncApplyParams,
) -> ApplyResult:
    """校验扫描报告与勾选项，在跨进程写锁内增量构建计划并落盘，随后提交迁移状态收口。"""
    now = context.clock.now()
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    report = _load_and_validate_report(dependencies, params, now=now)
    index = _ReportIndex.from_report(report)
    _validate_selections_against_report(params, index)
    profiles_by_target = _precompute_creation_profiles(
        context, dependencies, report, index, params, now_iso=now_iso
    )

    initial_preview = _empty_sync_preview(dependencies.rescan.nav_root, report, params)
    result = run_write_plan(
        context,
        dependencies,
        initial_preview,
        prepare_locked=partial(
            _prepare_locked_preview,
            dependencies.rescan.nav_root,
            report,
            index,
            params,
            profiles_by_target,
            now_iso,
        ),
    )

    if result.outcome in ("committed", "noop"):
        _resolve_applied_migrations(dependencies, report, params, now=context.clock.now())

    return result


def _load_and_validate_report(
    dependencies: NavWriteDependencies,
    params: StorageSyncApplyParams,
    *,
    now: datetime,
) -> StorageSyncPreviewReport:
    """核对扫描作业已成功结束、属于当前导航根且尚未超过 7 天保留期。"""
    with session_scope(dependencies.rescan.engine, read_only=True) as session:
        scan_job = find_job(session, params.scan_job_id)
    if (
        scan_job.type_name != STORAGE_SYNC_SCAN_TYPE
        or scan_job.state is not JobState.COMPLETED
        or scan_job.summary is None
        or scan_job.summary.outcome
        not in (JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS)
    ):
        raise nav_input_error(
            _RULE,
            "扫描作业尚未成功完成，无法应用同步",
            objects=(("scan_job_id", str(params.scan_job_id)),),
        )
    report = read_scan_report(dependencies.paths, params.scan_job_id)
    if report.nav_root != str(dependencies.rescan.nav_root):
        raise nav_input_error(
            _RULE,
            "扫描报告属于另一个导航根，拒绝应用",
            objects=(("scan_job_id", str(params.scan_job_id)),),
        )
    if max(timedelta(), now - report.created_at) > timedelta(days=SYNC_REPORT_RETENTION_DAYS):
        raise nav_input_error(
            _RULE,
            "扫描报告已超过保留期，请重新发起一键扫描",
            objects=(("scan_job_id", str(params.scan_job_id)),),
        )
    return report


def _validate_selections_against_report(
    params: StorageSyncApplyParams, index: _ReportIndex
) -> None:
    """逐项核对提交的 (item_id, kind) 均存在于该份扫描报告对应分组，防止跨报告或篡改提交。"""
    for selection in params.items:
        found = _lookup_candidate(index, selection)
        if found is None:
            raise nav_input_error(
                _RULE,
                f"勾选项在扫描报告中不存在或类型不匹配：{selection.item_id}",
                objects=(("item_id", selection.item_id), ("kind", selection.kind)),
            )


def _lookup_candidate(
    index: _ReportIndex, selection: ApplyItemSelection
) -> (
    NewDatasetCandidate
    | RenameCandidate
    | ExistingUpdateCandidate
    | SuspectedRemovalCandidate
    | PathMigrationCandidate
    | UnregisteredNavCandidate
    | None
):
    """按 kind 从对应分组查找候选对象。"""
    match selection.kind:
        case "new_dataset":
            return index.new_datasets.get(selection.item_id)
        case "rename_or_replacement":
            return index.renames.get(selection.item_id)
        case "existing_update":
            return index.updates.get(selection.item_id)
        case "suspected_removal":
            return index.removals.get(selection.item_id)
        case "path_migration":
            return index.migrations.get(selection.item_id)
        case "unregistered_nav_entry":
            return index.unregistered_nav_entries.get(selection.item_id)


def _empty_sync_preview(
    nav_root: Path,
    report: StorageSyncPreviewReport,
    params: StorageSyncApplyParams,
) -> NavPreview:
    """构造占位预览对象；真实步骤与最新前像由锁内 prepare_locked 增量生成。"""
    return NavPreview(
        preview_job_id=params.scan_job_id,
        created_at=report.created_at,
        parameters=params.model_dump(mode="json"),
        plan=NavWritePlan(
            operation=NavOperation.SYNC_STORAGE_DATASETS,
            dataset_ids=(),
            steps=(),
            state=PreviewState(
                nav_root=str(nav_root),
                datasets=(),
                new_dataset=None,
                new_datasets=(),
            ),
            sizing_dataset_ids=(),
        ),
        report=PlanReport(
            file_count=0,
            link_count=0,
            directory_count=0,
            field_counts=(),
            listed_changes=(),
            listed_total=0,
            checks=(),
            notices=(),
        ),
    )


type _CachedLiveDataset = tuple[
    EntrySnapshot,
    dict[str, bytes],
    tuple[tuple[EntrySnapshot, dict[str, bytes]], ...],
]


@dataclass
class _BatchPlanBuilder:
    """持写锁期间仅面向已勾选数据集的导航层增量计划装配器（零存储根 I/O，支持批内状态串联与步骤去重）。"""

    nav_root: Path
    params: StorageSyncApplyParams
    all_locations: dict[str, EntryLocation]
    entries_by_dataset_id: dict[str, tuple[EntryLocation, ...]]
    next_number: int
    profiles_by_target: dict[str, DatasetProfile] = field(default_factory=dict)
    now_iso: str = "2026-01-01T00:00:00Z"
    steps: list[Step] = field(default_factory=list)
    created_dirs: set[str] = field(default_factory=set)
    vacated_nav_paths: set[str] = field(default_factory=set)
    initially_vacated_paths: set[str] = field(default_factory=set)
    affected_existing_ids: set[str] = field(default_factory=set)
    new_dataset_ids: list[str] = field(default_factory=list)
    removed_dataset_ids: set[str] = field(default_factory=set)
    new_destinations: list[str] = field(default_factory=list)
    planned_task_names: set[str] = field(default_factory=set)
    used_removed_paths: set[str] = field(default_factory=set)
    live_datasets_cache: dict[str, _CachedLiveDataset] = field(default_factory=dict)
    initial_disk_targets: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = field(
        default_factory=dict
    )
    _write_step_origins: dict[str, tuple[int, bytes | None]] = field(default_factory=dict)
    _symlink_step_origins: dict[str, tuple[int, str | None]] = field(default_factory=dict)
    _dropped_step_indices: set[int] = field(default_factory=set)

    def finalized_steps(self) -> tuple[Step, ...]:
        """导出经批内串联与去重合并后的最终有效步骤序列。"""
        return tuple(
            step for idx, step in enumerate(self.steps) if idx not in self._dropped_step_indices
        )

    def allocate_id(self) -> str:
        """在写锁内按单调递增序号分配新的永久 dataset_id。"""
        dataset_id = f"{DATASET_ID_PREFIX}{self.next_number:0{DATASET_NUMBER_MIN_DIGITS}d}"
        self.next_number += 1
        return dataset_id

    def _is_vacated_and_unclaimed(self, rel_path: str) -> bool:
        """判断路径是否已在同批前置移除步骤中腾空且尚未被新建步骤重新创建。"""
        if rel_path in self.created_dirs:
            return False
        return any(_is_under(rel_path, vac) for vac in self.vacated_nav_paths)

    def _nav_path_occupied(self, rel_path: str) -> bool:
        """结合批内腾空与新建状态判断导航相对路径当前是否被占用。"""
        if rel_path in self.created_dirs:
            return True
        if self._is_vacated_and_unclaimed(rel_path):
            return False
        return os.path.lexists(self.nav_root / rel_path)

    def ensure_dir(self, relative: PurePosixPath) -> None:
        """按父到子计划缺失目录（含已被前置移除腾空的同名路径），批内去重避免重复 MakeDirStep。"""
        for idx in range(1, len(relative.parts) + 1):
            sub = str(PurePosixPath(*relative.parts[:idx]))
            if sub in self.created_dirs:
                continue
            if self._is_vacated_and_unclaimed(sub):
                self.steps.append(MakeDirStep(path=sub))
                self.created_dirs.add(sub)
                self.vacated_nav_paths.discard(sub)
                continue
            target = self.nav_root / sub
            if os.path.lexists(target):
                if target.is_symlink() or not target.is_dir():
                    raise nav_conflict_error(
                        _RULE,
                        f"目标目录位置被非目录对象占用：{sub}",
                        objects=(("path", sub),),
                    )
            else:
                self.steps.append(MakeDirStep(path=sub))
                self.created_dirs.add(sub)

    def write_file(self, path: str, before: bytes | None, after: bytes) -> None:
        """追加或按路径合并 WriteFileStep，保留首次磁盘前像与最新后像，防止同批串联互相覆盖。"""
        prev = self._write_step_origins.get(path)
        if prev is None:
            if before is not None and before == after:
                return
            idx = len(self.steps)
            self.steps.append(
                WriteFileStep(
                    path=path,
                    before=create_plan.image(before),
                    after=create_plan.image(after),
                    after_content=after.decode("utf-8"),
                )
            )
            self._write_step_origins[path] = (idx, before)
            return
        prev_idx, orig_before = prev
        if orig_before is not None and orig_before == after:
            self._dropped_step_indices.add(prev_idx)
            del self._write_step_origins[path]
            return
        self._dropped_step_indices.discard(prev_idx)
        self.steps[prev_idx] = WriteFileStep(
            path=path,
            before=create_plan.image(orig_before),
            after=create_plan.image(after),
            after_content=after.decode("utf-8"),
        )

    def set_symlink(self, path: str, before_target: str | None, after_target: str) -> None:
        """追加或按路径合并软链接设置步骤，保留首次磁盘前像目标。"""
        prev = self._symlink_step_origins.get(path)
        if prev is None:
            if before_target == after_target:
                return
            idx = len(self.steps)
            self.steps.append(
                SetLinkStep(path=path, before_target=before_target, after_target=after_target)
            )
            self._symlink_step_origins[path] = (idx, before_target)
            return
        prev_idx, orig_before = prev
        if orig_before == after_target:
            self._dropped_step_indices.add(prev_idx)
            del self._symlink_step_origins[path]
            return
        self._dropped_step_indices.discard(prev_idx)
        self.steps[prev_idx] = SetLinkStep(
            path=path, before_target=orig_before, after_target=after_target
        )

    def remove_symlink(self, path: str, before_target: str | None) -> None:
        """追加或合并软链接删除步骤，确保与同批前序改指向串联时仍记录真实磁盘前像。"""
        prev = self._symlink_step_origins.get(path)
        if prev is None:
            idx = len(self.steps)
            self.steps.append(
                RemovePathStep(path=path, entry_kind="symlink", before_target=before_target)
            )
            self._symlink_step_origins[path] = (idx, before_target)
            return
        prev_idx, orig_before = prev
        if orig_before is None:
            self._dropped_step_indices.add(prev_idx)
            del self._symlink_step_origins[path]
            return
        self._dropped_step_indices.discard(prev_idx)
        self.steps[prev_idx] = RemovePathStep(
            path=path, entry_kind="symlink", before_target=orig_before
        )

    def load_live_dataset(
        self, dataset_id: str, expected_link_targets: tuple[str, ...]
    ) -> _CachedLiveDataset:
        """锁内首次从磁盘加载并核对客观链接未漂移，同批再次命中同一 dataset_id 时直接串联内存态。"""
        expected_sorted = tuple(sorted(expected_link_targets))
        cached = self.live_datasets_cache.get(dataset_id)
        if cached is not None:
            disk_manifest_targets, disk_observed_targets = self.initial_disk_targets[dataset_id]
            if expected_sorted and (
                disk_manifest_targets != expected_sorted or disk_observed_targets != expected_sorted
            ):
                raise nav_conflict_error(
                    _RULE,
                    f"数据集 {dataset_id} 的链接结构在扫描后已被其他操作修改，请重新扫描后再应用",
                    expected="与扫描快照一致的链接目标",
                    objects=(("dataset_id", dataset_id),),
                )
            return cached

        locations = self.entries_by_dataset_id.get(dataset_id, ())
        if not locations:
            raise nav_conflict_error(
                _RULE,
                f"数据集 {dataset_id} 在导航层中已不存在，请重新扫描",
                objects=(("dataset_id", dataset_id),),
            )
        canonical_pair: tuple[EntrySnapshot, dict[str, bytes]] | None = None
        format_pairs: list[tuple[EntrySnapshot, dict[str, bytes]]] = []
        for loc in locations:
            raw: dict[str, bytes] = {}
            snap = read_entry(self.nav_root, loc, checkpoint=_noop, raw_documents=raw)
            if loc.view is View.TASK:
                if canonical_pair is not None:
                    raise nav_conflict_error(
                        _RULE,
                        f"数据集 {dataset_id} 存在多个按任务入口，拒绝自动覆盖",
                        objects=(("dataset_id", dataset_id),),
                    )
                canonical_pair = (snap, raw)
            else:
                format_pairs.append((snap, raw))
        if canonical_pair is None:
            raise nav_conflict_error(
                _RULE,
                f"数据集 {dataset_id} 缺少按任务规范入口",
                objects=(("dataset_id", dataset_id),),
            )
        canonical, raw_canonical = canonical_pair
        # 同时核对 原始路径.json 声明链接与磁盘真实软链目标集合，拦截任一侧并发漂移；
        # 人工修改 数据集信息.json（含大小统计）绝不触发误报冲突。
        live_manifest_targets = tuple(
            sorted(
                dict.fromkeys(
                    normalize_storage_path(link.source_path)
                    for link in canonical.links
                    if normalize_storage_path(link.source_path)
                )
            )
        )
        live_observed_targets = tuple(
            sorted(
                dict.fromkeys(
                    normalize_storage_path(target)
                    for _name, target in canonical.observed_links
                    if target is not None and normalize_storage_path(target)
                )
            )
        )
        self.initial_disk_targets[dataset_id] = (live_manifest_targets, live_observed_targets)
        if expected_sorted and (
            live_manifest_targets != expected_sorted or live_observed_targets != expected_sorted
        ):
            raise nav_conflict_error(
                _RULE,
                f"数据集 {dataset_id} 的链接结构在扫描后已被其他操作修改，请重新扫描后再应用",
                expected="与扫描快照一致的链接目标",
                objects=(("dataset_id", dataset_id),),
            )
        self.affected_existing_ids.add(dataset_id)
        loaded: _CachedLiveDataset = (canonical, raw_canonical, tuple(format_pairs))
        self.live_datasets_cache[dataset_id] = loaded
        return loaded

    def apply_new_dataset(
        self, candidate: NewDatasetCandidate, selection: ApplyItemSelection
    ) -> None:
        """为新发现数据集（支持同构容器整合或拆分）生成完整按任务/按格式入口步骤。"""
        mode = selection.container_mode or candidate.default_container_mode
        if candidate.is_container and mode == "split" and candidate.sub_entries:
            for sub in candidate.sub_entries:
                ds_name = self._unique_new_task_name(sub.name, candidate.storage_root_name)
                sub_profile = self.profiles_by_target.get(normalize_storage_path(sub.abs_path))
                origin = _resolve_creation_origin(
                    selection,
                    self.params.batch_data_origin,
                    candidate.default_data_origin,
                    sub_profile,
                )
                self._emit_create_dataset(
                    ds_name=ds_name,
                    data_origin=origin,
                    link_target=sub.abs_path,
                    sources=((sub.abs_path, sub.detected_format),),
                    detected_format=sub.detected_format,
                    selection=selection,
                )
            return

        ds_name = fit_dataset_name_utf8(selection.dataset_name or candidate.suggested_name)
        profile = self.profiles_by_target.get(normalize_storage_path(candidate.abs_path))
        origin = _resolve_creation_origin(
            selection, self.params.batch_data_origin, candidate.default_data_origin, profile
        )
        sources = (
            tuple((sub.abs_path, sub.detected_format) for sub in candidate.sub_entries)
            if candidate.sub_entries
            else ((candidate.abs_path, candidate.detected_format),)
        )
        self._emit_create_dataset(
            ds_name=ds_name,
            data_origin=origin,
            link_target=candidate.abs_path,
            sources=sources,
            detected_format=candidate.detected_format,
            selection=selection,
        )

    def _emit_create_dataset(
        self,
        *,
        ds_name: str,
        data_origin: str,
        link_target: str,
        sources: tuple[tuple[str, DetectedFormatInfo], ...],
        detected_format: DetectedFormatInfo,
        selection: ApplyItemSelection,
    ) -> str:
        """生成单个新数据集的目录、软链、三份 JSON、来源.json 及兼容按格式副本。"""
        ds_name = fit_dataset_name_utf8(ds_name)
        validate_entry_name(ds_name)
        dest_rel = f"按任务/{ds_name}"
        if ds_name in self.planned_task_names or self._nav_path_occupied(dest_rel):
            raise nav_conflict_error(
                _RULE,
                f"按任务下数据集名称已被占用：{ds_name}",
                objects=(("dataset_name", ds_name), ("path", dest_rel)),
            )
        self.planned_task_names.add(ds_name)
        if dest_rel not in self.initially_vacated_paths:
            self.new_destinations.append(dest_rel)
        dataset_id = self.allocate_id()
        self.new_dataset_ids.append(dataset_id)

        location = EntryLocation(PurePosixPath("按任务", ds_name), View.TASK, None, None, ds_name)
        self.ensure_dir(location.path)

        link_name = fit_dataset_name_utf8(selection.link_name or "原始数据")
        validate_entry_name(link_name)
        link_rel = str(location.path / link_name)
        self.steps.append(SetLinkStep(path=link_rel, before_target=None, after_target=link_target))

        profile = self.profiles_by_target.get(normalize_storage_path(link_target))
        supplied_info = _build_new_dataset_info(
            selection, detected_format, profile=profile, ds_name=ds_name
        )
        canonical = create_plan.new_snapshot(location, dataset_id, supplied_info)
        manifest = create_plan.payload(canonical, 0)
        manifest["dataset_roots"] = [link_target]
        manifest["links"] = [
            {
                "name": link_name,
                "source_path": link_target,
                "source_type": "directory",
                "entry_path": link_rel,
            }
        ]
        manifest["sources"] = _build_source_entries(sources)
        manifest_bytes = dump_navigation_json(regenerate_derived_fields(manifest, location))

        information = create_plan.payload(canonical, 1)
        information["data_origin"] = data_origin
        if profile is not None and profile.subtask_notes:
            information["subtask_notes"] = profile.subtask_notes
        info_bytes = dump_navigation_json(information)

        subtasks = create_plan.payload(canonical, 2)
        subtasks_bytes = dump_navigation_json(regenerate_derived_fields(subtasks, location))

        updated_canonical = create_plan.with_documents(
            canonical, (manifest_bytes, info_bytes, subtasks_bytes)
        )
        for name, content in zip(
            REQUIRED_DOCUMENTS, (manifest_bytes, info_bytes, subtasks_bytes), strict=True
        ):
            self.write_file(str(location.path / name), None, content)

        base_prov = new_provenance(dataset_id, ds_name)
        if profile is not None and profile.receipt is not None:
            dl_record = build_download_lineage(
                profile.receipt,
                codebase_version=profile.codebase_version,
                now_iso=self.now_iso,
                job_id=None,
            ).model_copy(
                update={
                    "outputs": (
                        {
                            "dataset_id": dataset_id,
                            "codebase_version": profile.codebase_version,
                        },
                    )
                }
            )
            base_prov = with_lineage_record(base_prov, dl_record)
        prov_bytes = dump_navigation_json(dump_provenance(base_prov))
        self.write_file(str(location.path / PROVENANCE_DOCUMENT), None, prov_bytes)

        # 若识别到的格式已登记且满足 dataset_entries 表约束，则同步生成对应按格式入口。
        fmt_location = _derive_format_location(ds_name, detected_format)
        if fmt_location is not None and not self._nav_path_occupied(str(fmt_location.path)):
            self._emit_new_format_replica(
                updated_canonical, fmt_location, link_name=link_name, link_target=link_target
            )
        return dataset_id

    def _emit_new_format_replica(
        self,
        canonical: EntrySnapshot,
        fmt_location: EntryLocation,
        *,
        link_name: str,
        link_target: str,
    ) -> None:
        """复用 navwrite.replica.generate_format_entry 为新建数据集生成按格式副本。"""
        self.ensure_dir(fmt_location.path)
        fmt_link_rel = str(fmt_location.path / link_name)
        self.steps.append(
            SetLinkStep(path=fmt_link_rel, before_target=None, after_target=link_target)
        )
        fmt_manifest = create_plan.payload(canonical, 0)
        fmt_manifest["links"] = [
            {
                "name": link_name,
                "source_path": link_target,
                "source_type": "directory",
                "entry_path": fmt_link_rel,
            }
        ]
        stub = EntrySnapshot(
            location=fmt_location,
            documents=canonical.documents,
            dataset_id=canonical.dataset_id,
            dataset_roots=canonical.dataset_roots,
            links=canonical.links,
            sources=canonical.sources,
            provenance_present=False,
            recorded_size_bytes=None,
            findings=(),
        )
        stub = create_plan.with_documents(
            stub,
            (
                dump_navigation_json(fmt_manifest),
                dump_navigation_json(create_plan.payload(canonical, 1)),
                dump_navigation_json(create_plan.payload(canonical, 2)),
            ),
        )
        generated = generate_format_entry(canonical, stub)
        for gen_file in generated.files:
            self.write_file(str(fmt_location.path / gen_file.name), None, gen_file.content)

    def apply_existing_update(
        self, candidate: ExistingUpdateCandidate, _selection: ApplyItemSelection
    ) -> None:
        """增量更新既有数据集的客观事实（新增子集/剔除丢失链接/刷新版本），严格保留人工标注。"""
        canonical, raw_canonical, format_pairs = self.load_live_dataset(
            candidate.dataset_id, candidate.expected_link_targets
        )
        manifest = create_plan.payload(canonical, 0)
        links = cast(list[JsonObject], manifest["links"])
        sources = cast(list[JsonObject], manifest["sources"])
        roots = cast(list[str], manifest["dataset_roots"])
        observed_map = dict(canonical.observed_links)
        initial_source_ids = {
            str(src.get("source_id")) for src in sources if isinstance(src.get("source_id"), str)
        }

        removed_link_names: set[str] = set()
        added_links: list[tuple[str, str]] = []
        removed_path_prefixes: set[str] = set()

        # 1. 移除确认丢失的部分链接、单独已删除数据块及对应失效子任务引用。
        if "partial_missing" in candidate.update_kinds:
            if candidate.missing_links:
                missing_set = {normalize_storage_path(p) for p in candidate.missing_links}
                removed_path_prefixes.update(missing_set)
                kept_links: list[JsonObject] = []
                for item in links:
                    target = normalize_storage_path(str(item.get("source_path", "")))
                    name = str(item.get("name", ""))
                    if target in missing_set:
                        removed_link_names.add(name)
                        if name in observed_map:
                            self.remove_symlink(
                                str(canonical.location.path / name),
                                observed_map[name],
                            )
                    else:
                        kept_links.append(item)
                links[:] = kept_links
                surviving_targets = [str(item["source_path"]) for item in links]
                sources[:] = [
                    src
                    for src in sources
                    if not any(
                        _is_under(normalize_storage_path(str(src.get("direct_path", ""))), m)
                        for m in missing_set
                    )
                    or any(
                        _is_under(normalize_storage_path(str(src.get("direct_path", ""))), s)
                        for s in surviving_targets
                    )
                ]
                roots[:] = [
                    r
                    for r in roots
                    if not any(_is_under(normalize_storage_path(r), m) for m in missing_set)
                ]
            if candidate.missing_sources:
                missing_src_set = {normalize_storage_path(p) for p in candidate.missing_sources}
                removed_path_prefixes.update(missing_src_set)
                sources[:] = [
                    src
                    for src in sources
                    if normalize_storage_path(str(src.get("direct_path", "")))
                    not in missing_src_set
                ]

        # 2. 追加新发现的同构子集（仅当未被现有链接覆盖时新建软链接，避免重复覆盖）。
        if "new_subsets" in candidate.update_kinds and candidate.added_subsets:
            existing_link_names = {str(item.get("name", "")) for item in links}
            existing_targets = [normalize_storage_path(str(item["source_path"])) for item in links]
            existing_src_ids = {str(src.get("source_id", "")) for src in sources}
            existing_src_paths = [
                normalize_storage_path(str(src.get("direct_path", ""))) for src in sources
            ]
            for sub in candidate.added_subsets:
                sub_norm = normalize_storage_path(sub.abs_path)
                if not any(_is_under(sub_norm, t) for t in existing_targets):
                    link_name = _unique_link_name(sub.name, existing_link_names)
                    existing_link_names.add(link_name)
                    link_rel = str(canonical.location.path / link_name)
                    self.set_symlink(link_rel, None, sub.abs_path)
                    links.append(
                        {
                            "name": link_name,
                            "source_path": sub.abs_path,
                            "source_type": "directory",
                            "entry_path": link_rel,
                        }
                    )
                    existing_targets.append(sub_norm)
                    added_links.append((link_name, sub.abs_path))
                if not any(_is_under(sub_norm, p) for p in existing_src_paths):
                    src_id = _unique_source_id(sub.abs_path, existing_src_ids)
                    existing_src_ids.add(src_id)
                    existing_src_paths.append(sub_norm)
                    sources.append(
                        {
                            "source_id": src_id,
                            "original_path": sub.abs_path,
                            "direct_path": sub.abs_path,
                            "format": sub.detected_format.format_kind,
                            "version": sub.detected_format.normalized_version,
                            "validation_status": "path_exists_only",
                            "source_role": "data",
                        }
                    )
                if not any(_is_under(sub_norm, normalize_storage_path(r)) for r in roots):
                    roots.append(sub.abs_path)

        # 3. 刷新观测到的格式/版本客观事实（保留 source_id 与 original_path，绝不跨格式误改其他数据块）。
        if "meta_changed" in candidate.update_kinds and (
            candidate.detected_format is not None or candidate.source_version_updates
        ):
            _refresh_meta_changed_sources(sources, candidate)

        surviving_source_ids = {
            str(src.get("source_id")) for src in sources if isinstance(src.get("source_id"), str)
        }
        drop_subtask_ids = (initial_source_ids - surviving_source_ids) | set(
            candidate.dead_subtask_source_ids or ()
        )
        companion_docs = _sync_canonical_companion_docs(
            canonical,
            drop_subtask_ids=frozenset(drop_subtask_ids),
            removed_path_prefixes=frozenset(removed_path_prefixes),
            prefix_replacements=tuple((candidate.repointed_prefixes or {}).items()),
        )

        self._commit_canonical_manifest_and_replicas(
            canonical,
            raw_canonical,
            manifest,
            format_pairs,
            _ReplicaCommitOptions(
                removed_link_names=removed_link_names,
                added_links=added_links,
                companion_docs=companion_docs,
            ),
        )

    def apply_rename(self, candidate: RenameCandidate, selection: ApplyItemSelection) -> None:
        """应用同根改名/替换：默认锁原编号原地更新客观链接，也支持拆成独立新建+安全移入已移除。"""
        mode = selection.rename_mode or candidate.default_rename_mode
        if mode == "split_new_and_remove":
            if candidate.dataset_id not in self.removed_dataset_ids:
                self.emit_remove_dataset(
                    candidate.dataset_id, expected_link_targets=candidate.expected_link_targets
                )
            self.emit_split_rename_creation(candidate, selection)
            return

        # 默认模式：锁定原 dataset_id 与规范导航目录，仅更新链接、sources 与 dataset_roots。
        canonical, raw_canonical, format_pairs = self.load_live_dataset(
            candidate.dataset_id, candidate.expected_link_targets
        )
        manifest = create_plan.payload(canonical, 0)
        links = cast(list[JsonObject], manifest["links"])
        sources = cast(list[JsonObject], manifest["sources"])
        roots = cast(list[str], manifest["dataset_roots"])
        observed_map = dict(canonical.observed_links)
        old_set = {normalize_storage_path(path) for path in candidate.old_paths}

        repointed_name: str | None = None
        removed_extra_names: set[str] = set()
        kept_links: list[JsonObject] = []

        for item in links:
            name = str(item.get("name", ""))
            target = normalize_storage_path(str(item.get("source_path", "")))
            if target in old_set:
                if repointed_name is None:
                    repointed_name = name
                    self.set_symlink(
                        str(canonical.location.path / name),
                        observed_map.get(name),
                        candidate.new_abs_path,
                    )
                    kept_links.append(
                        {
                            **item,
                            "source_path": candidate.new_abs_path,
                            "source_type": "directory",
                        }
                    )
                else:
                    removed_extra_names.add(name)
                    if name in observed_map:
                        self.remove_symlink(
                            str(canonical.location.path / name),
                            observed_map[name],
                        )
            else:
                kept_links.append(item)

        if repointed_name is None:
            repointed_name = _unique_link_name(
                "原始数据", {str(i.get("name", "")) for i in kept_links}
            )
            link_rel = str(canonical.location.path / repointed_name)
            self.set_symlink(link_rel, observed_map.get(repointed_name), candidate.new_abs_path)
            kept_links.append(
                {
                    "name": repointed_name,
                    "source_path": candidate.new_abs_path,
                    "source_type": "directory",
                    "entry_path": link_rel,
                }
            )

        initial_source_ids = {
            str(src.get("source_id")) for src in sources if isinstance(src.get("source_id"), str)
        }
        rebuilt_sources = _rebuild_renamed_sources(sources, old_set, candidate)
        manifest["links"] = cast(JsonValue, kept_links)
        manifest["sources"] = cast(JsonValue, rebuilt_sources)
        new_roots = [
            r
            for r in roots
            if not any(_is_under(normalize_storage_path(r), old) for old in old_set)
        ]
        if not any(_is_under(candidate.new_abs_path, normalize_storage_path(r)) for r in new_roots):
            new_roots.append(candidate.new_abs_path)
        manifest["dataset_roots"] = cast(JsonValue, new_roots)

        surviving_source_ids = {
            str(src.get("source_id"))
            for src in rebuilt_sources
            if isinstance(src.get("source_id"), str)
        }
        rename_pairs = tuple((old_p, candidate.new_abs_path) for old_p in sorted(old_set))
        companion_docs = _sync_canonical_companion_docs(
            canonical,
            drop_subtask_ids=frozenset(initial_source_ids - surviving_source_ids),
            removed_path_prefixes=frozenset(),
            prefix_replacements=rename_pairs,
        )

        # 同步改写按格式入口对应软链接，并从更新后的规范副本重生成三份 JSON。
        self._commit_canonical_manifest_and_replicas(
            canonical,
            raw_canonical,
            manifest,
            format_pairs,
            _ReplicaCommitOptions(
                removed_link_names=removed_extra_names,
                repointed_links={repointed_name: candidate.new_abs_path},
                companion_docs=companion_docs,
            ),
        )

    def apply_path_migration(
        self, candidate: PathMigrationCandidate, _selection: ApplyItemSelection
    ) -> None:
        """折叠执行 F3 存储根路径迁移：仅替换旧根前缀为新根前缀，保留人工标注与 original_path。"""
        canonical, raw_canonical, format_pairs = self.load_live_dataset(
            candidate.dataset_id, candidate.expected_link_targets
        )
        old_prefix = normalize_storage_path(candidate.old_root_path)
        new_prefix = normalize_storage_path(candidate.new_root_path)

        manifest = create_plan.payload(canonical, 0)
        links = cast(list[JsonObject], manifest["links"])
        sources = cast(list[JsonObject], manifest["sources"])
        roots = cast(list[str], manifest["dataset_roots"])

        for name, observed_target in canonical.observed_links:
            if observed_target is None:
                continue
            replaced = _replace_prefix(observed_target, old_prefix, new_prefix)
            if replaced is not None and replaced != observed_target:
                self.set_symlink(
                    str(canonical.location.path / name),
                    observed_target,
                    replaced,
                )

        for item in links:
            replaced = _replace_prefix(str(item.get("source_path", "")), old_prefix, new_prefix)
            if replaced is not None:
                item["source_path"] = replaced
        for src in sources:
            # 严守 ADR 0009 L17：original_path 保留首次登记历史，只改写当前 direct_path。
            replaced = _replace_prefix(str(src.get("direct_path", "")), old_prefix, new_prefix)
            if replaced is not None:
                src["direct_path"] = replaced
        manifest["dataset_roots"] = cast(
            JsonValue,
            [_replace_prefix(r, old_prefix, new_prefix) or r for r in roots],
        )

        companion_docs = _sync_canonical_companion_docs(
            canonical,
            drop_subtask_ids=frozenset(),
            removed_path_prefixes=frozenset(),
            prefix_replacements=((old_prefix, new_prefix),),
        )

        self._commit_canonical_manifest_and_replicas(
            canonical,
            raw_canonical,
            manifest,
            format_pairs,
            _ReplicaCommitOptions(
                prefix_migration=(old_prefix, new_prefix),
                companion_docs=companion_docs,
            ),
        )

    def emit_split_rename_creation(
        self, candidate: RenameCandidate, selection: ApplyItemSelection
    ) -> None:
        """在旧目录已先行腾空后，执行同根改名拆分模式的新数据集创建半程。"""
        profile = self.profiles_by_target.get(normalize_storage_path(candidate.new_abs_path))
        origin = _resolve_creation_origin(
            selection, self.params.batch_data_origin, DEFAULT_NEW_DATA_ORIGIN, profile
        )
        ds_name = selection.dataset_name or self._unique_new_task_name(
            candidate.new_dir_name, candidate.storage_root_name
        )
        sources = (
            tuple((sub.abs_path, sub.detected_format) for sub in candidate.sub_entries)
            if candidate.sub_entries
            else ((candidate.new_abs_path, candidate.detected_format),)
        )
        self._emit_create_dataset(
            ds_name=ds_name,
            data_origin=origin,
            link_target=candidate.new_abs_path,
            sources=sources,
            detected_format=candidate.detected_format,
            selection=selection,
        )

    def apply_removal(
        self, candidate: SuspectedRemovalCandidate, _selection: ApplyItemSelection
    ) -> None:
        """将管理员显式勾选确认移除的数据集安全移入 已移除/<dataset_id>_<name>/，绝不删盘。"""
        if candidate.dataset_id in self.removed_dataset_ids:
            return
        self.emit_remove_dataset(
            candidate.dataset_id, expected_link_targets=candidate.expected_link_targets
        )

    def apply_unregistered_nav_removal(self, candidate: UnregisteredNavCandidate) -> None:
        """在导航写锁下核对顶层未登记条目类型未漂移，并安全归档至 已移除/ 目录。"""
        name = candidate.entry_name
        if (
            not name
            or "/" in name
            or "\\" in name
            or name in {".", ".."}
            or name in ({"按任务", "按格式"} | NON_DATASET_DIRECTORIES)
        ):
            raise nav_input_error(_RULE, f"非法的导航顶层未登记条目名：{name}")
        if name in self.vacated_nav_paths:
            return
        disk_path = self.nav_root / name
        try:
            mode = disk_path.lstat().st_mode
        except FileNotFoundError:
            return
        except OSError as error:
            raise nav_conflict_error(
                _RULE, f"无法检查待归档的顶层条目：{name}", objects=(("path", name),)
            ) from error
        actual_kind = (
            "symlink"
            if stat.S_ISLNK(mode)
            else "directory"
            if stat.S_ISDIR(mode)
            else "file"
            if stat.S_ISREG(mode)
            else None
        )
        if actual_kind != candidate.entry_kind:
            raise nav_conflict_error(
                _RULE,
                f"导航顶层条目 {name} 类型已变更，请重新扫描后再应用",
                objects=(("path", name),),
            )
        self.ensure_dir(PurePosixPath(REMOVED_DIRNAME))
        target_rel = self._unique_removed_path(f"{REMOVED_DIRNAME}/unregistered_{name}")
        self.steps.append(
            MovePathStep(
                path=name,
                to_path=target_rel,
                entry_kind=candidate.entry_kind,
            )
        )
        self.vacated_nav_paths.add(name)
        self.initially_vacated_paths.add(name)

    def emit_remove_dataset(
        self, dataset_id: str, *, expected_link_targets: tuple[str, ...]
    ) -> None:
        """使用 MovePathStep 整体挪动规范入口与全部按格式入口至 已移除/，并登记已腾空导航路径。"""
        canonical, _raw, format_pairs = self.load_live_dataset(dataset_id, expected_link_targets)
        self.ensure_dir(PurePosixPath(REMOVED_DIRNAME))
        base_dirname = removed_target_dirname(dataset_id, canonical.location.dataset_name)
        target_canonical = self._unique_removed_path(f"{REMOVED_DIRNAME}/{base_dirname}")
        canonical_rel = str(canonical.location.path)
        self.steps.append(
            MovePathStep(
                path=canonical_rel,
                to_path=target_canonical,
                entry_kind="directory",
            )
        )
        self.vacated_nav_paths.add(canonical_rel)
        self.initially_vacated_paths.add(canonical_rel)
        for idx, (fmt_snap, _fmt_raw) in enumerate(format_pairs, start=1):
            fmt_target = self._unique_removed_path(f"{target_canonical}__格式_{idx}")
            fmt_rel = str(fmt_snap.location.path)
            self.steps.append(
                MovePathStep(
                    path=fmt_rel,
                    to_path=fmt_target,
                    entry_kind="directory",
                )
            )
            self.vacated_nav_paths.add(fmt_rel)
            self.initially_vacated_paths.add(fmt_rel)
        self.removed_dataset_ids.add(dataset_id)
        self.live_datasets_cache.pop(dataset_id, None)

    def _commit_canonical_manifest_and_replicas(
        self,
        canonical: EntrySnapshot,
        raw_canonical: dict[str, bytes],
        manifest: JsonObject,
        format_pairs: tuple[tuple[EntrySnapshot, dict[str, bytes]], ...],
        options: _ReplicaCommitOptions | None = None,
    ) -> None:
        """写回规范副本原始路径.json（及联动更新的信息/子任务），并从最新规范副本重生成全部按格式副本。"""
        opts = options if options is not None else _ReplicaCommitOptions()
        manifest_bytes = dump_navigation_json(
            regenerate_derived_fields(manifest, canonical.location)
        )
        self.write_file(
            str(canonical.location.path / REQUIRED_DOCUMENTS[0]),
            raw_canonical.get(REQUIRED_DOCUMENTS[0]),
            manifest_bytes,
        )
        updated_info_bytes, updated_subtasks_bytes = opts.companion_docs
        live_info_bytes = (
            updated_info_bytes
            if updated_info_bytes is not None
            else raw_canonical[REQUIRED_DOCUMENTS[1]]
        )
        live_subtasks_bytes = (
            updated_subtasks_bytes
            if updated_subtasks_bytes is not None
            else raw_canonical[REQUIRED_DOCUMENTS[2]]
        )
        if live_info_bytes != raw_canonical.get(REQUIRED_DOCUMENTS[1]):
            self.write_file(
                str(canonical.location.path / REQUIRED_DOCUMENTS[1]),
                raw_canonical.get(REQUIRED_DOCUMENTS[1]),
                live_info_bytes,
            )
        if live_subtasks_bytes != raw_canonical.get(REQUIRED_DOCUMENTS[2]):
            self.write_file(
                str(canonical.location.path / REQUIRED_DOCUMENTS[2]),
                raw_canonical.get(REQUIRED_DOCUMENTS[2]),
                live_subtasks_bytes,
            )
        next_obs = _mutate_observed_links(
            canonical.observed_links,
            removed_link_names=opts.removed_link_names,
            added_links=opts.added_links,
            repointed_links=opts.repointed_links,
            prefix_migration=opts.prefix_migration,
        )
        updated_canonical = replace(
            create_plan.with_documents(
                canonical, (manifest_bytes, live_info_bytes, live_subtasks_bytes)
            ),
            observed_links=next_obs,
        )
        next_raw_canonical = {
            **raw_canonical,
            REQUIRED_DOCUMENTS[0]: manifest_bytes,
            REQUIRED_DOCUMENTS[1]: live_info_bytes,
            REQUIRED_DOCUMENTS[2]: live_subtasks_bytes,
        }

        next_format_pairs: list[tuple[EntrySnapshot, dict[str, bytes]]] = []
        for fmt_snap, fmt_raw in format_pairs:
            fmt_manifest = create_plan.payload(fmt_snap, 0)
            self._apply_format_replica_link_updates(
                fmt_snap,
                fmt_manifest,
                removed_link_names=opts.removed_link_names,
                added_links=opts.added_links,
                repointed_links=opts.repointed_links,
                prefix_migration=opts.prefix_migration,
            )
            fmt_next_obs = _mutate_observed_links(
                fmt_snap.observed_links,
                removed_link_names=opts.removed_link_names,
                added_links=opts.added_links,
                repointed_links=opts.repointed_links,
                prefix_migration=opts.prefix_migration,
            )
            updated_fmt = replace(
                create_plan.with_documents(
                    fmt_snap,
                    (
                        dump_navigation_json(fmt_manifest),
                        fmt_raw[REQUIRED_DOCUMENTS[1]],
                        fmt_raw[REQUIRED_DOCUMENTS[2]],
                    ),
                ),
                observed_links=fmt_next_obs,
            )
            generated = generate_format_entry(updated_canonical, updated_fmt)
            next_fmt_raw = dict(fmt_raw)
            generated_bytes_tuple = tuple(gen_file.content for gen_file in generated.files)
            for gen_file in generated.files:
                self.write_file(
                    str(fmt_snap.location.path / gen_file.name),
                    fmt_raw.get(gen_file.name),
                    gen_file.content,
                )
                next_fmt_raw[gen_file.name] = gen_file.content
            final_fmt_snap = replace(
                create_plan.with_documents(updated_fmt, generated_bytes_tuple),
                observed_links=fmt_next_obs,
            )
            next_format_pairs.append((final_fmt_snap, next_fmt_raw))

        if canonical.dataset_id is not None:
            self.live_datasets_cache[canonical.dataset_id] = (
                updated_canonical,
                next_raw_canonical,
                tuple(next_format_pairs),
            )

    def _apply_format_replica_link_updates(
        self,
        fmt_snap: EntrySnapshot,
        fmt_manifest: JsonObject,
        *,
        removed_link_names: set[str] | None,
        added_links: list[tuple[str, str]] | None,
        repointed_links: dict[str, str] | None,
        prefix_migration: tuple[str, str] | None,
    ) -> None:
        """把规范副本的软链增删改同步到单个按格式派生副本。"""
        fmt_links = cast(list[JsonObject], fmt_manifest["links"])
        fmt_observed = dict(fmt_snap.observed_links)

        if prefix_migration is not None:
            self._apply_format_prefix_migration(fmt_snap, fmt_links, *prefix_migration)
        if removed_link_names:
            self._apply_format_removed_links(fmt_snap, fmt_links, fmt_observed, removed_link_names)
        if repointed_links:
            self._apply_format_repointed_links(fmt_snap, fmt_links, fmt_observed, repointed_links)
        if added_links:
            self._apply_format_added_links(fmt_snap, fmt_links, added_links)

    def _apply_format_prefix_migration(
        self,
        fmt_snap: EntrySnapshot,
        fmt_links: list[JsonObject],
        old_prefix: str,
        new_prefix: str,
    ) -> None:
        """在按格式副本中按目录边界替换迁移前缀对应的软链与清单记录。"""
        for name, obs_target in fmt_snap.observed_links:
            if obs_target is None:
                continue
            replaced = _replace_prefix(obs_target, old_prefix, new_prefix)
            if replaced is not None and replaced != obs_target:
                self.set_symlink(
                    str(fmt_snap.location.path / name),
                    obs_target,
                    replaced,
                )
        for item in fmt_links:
            replaced = _replace_prefix(str(item.get("source_path", "")), old_prefix, new_prefix)
            if replaced is not None:
                item["source_path"] = replaced

    def _apply_format_removed_links(
        self,
        fmt_snap: EntrySnapshot,
        fmt_links: list[JsonObject],
        fmt_observed: dict[str, str | None],
        removed_link_names: set[str],
    ) -> None:
        """从按格式副本中移除与规范副本对应的缺失软链及清单项。"""
        kept_fmt_links: list[JsonObject] = []
        for item in fmt_links:
            name = str(item.get("name", ""))
            if name in removed_link_names:
                if name in fmt_observed:
                    self.remove_symlink(
                        str(fmt_snap.location.path / name),
                        fmt_observed[name],
                    )
            else:
                kept_fmt_links.append(item)
        fmt_links[:] = kept_fmt_links

    def _apply_format_repointed_links(
        self,
        fmt_snap: EntrySnapshot,
        fmt_links: list[JsonObject],
        fmt_observed: dict[str, str | None],
        repointed_links: dict[str, str],
    ) -> None:
        """同步改指向后的目标路径到按格式副本软链与清单。"""
        for item in fmt_links:
            name = str(item.get("name", ""))
            if name not in repointed_links:
                continue
            new_target = repointed_links[name]
            if name in fmt_observed:
                self.set_symlink(
                    str(fmt_snap.location.path / name),
                    fmt_observed[name],
                    new_target,
                )
            item["source_path"] = new_target
            item["source_type"] = "directory"

    def _apply_format_added_links(
        self,
        fmt_snap: EntrySnapshot,
        fmt_links: list[JsonObject],
        added_links: list[tuple[str, str]],
    ) -> None:
        """把新增子集对应的软链追加到按格式副本中。"""
        existing_fmt_names = {str(item.get("name", "")) for item in fmt_links}
        for link_name, target in added_links:
            if link_name in existing_fmt_names:
                continue
            link_rel = str(fmt_snap.location.path / link_name)
            self.set_symlink(link_rel, None, target)
            fmt_links.append(
                {
                    "name": link_name,
                    "source_path": target,
                    "source_type": "directory",
                    "entry_path": link_rel,
                }
            )

    def _unique_new_task_name(self, base_name: str, root_name: str) -> str:
        """为拆分产生的新数据集挑选不与未腾空磁盘及批内已有项冲突的安全目录名（255 UTF-8 字节内）。"""
        clean = base_name.replace("/", "_").replace("\\", "_").replace("\x00", "").strip()
        if (
            not clean
            or clean.startswith(".")
            or clean in (*REQUIRED_DOCUMENTS, PROVENANCE_DOCUMENT)
        ):
            clean = f"dataset_{root_name}"
        clean = fit_dataset_name_utf8(clean)
        if clean in (*REQUIRED_DOCUMENTS, PROVENANCE_DOCUMENT):
            clean = fit_dataset_name_utf8(f"dataset_{root_name}")
        candidate = clean
        if candidate in self.planned_task_names or self._nav_path_occupied(f"按任务/{candidate}"):
            candidate = fit_dataset_name_utf8(clean, f"__{root_name}")
        seq = 2
        while candidate in self.planned_task_names or self._nav_path_occupied(
            f"按任务/{candidate}"
        ):
            candidate = fit_dataset_name_utf8(clean, f"__{root_name}_{seq}")
            seq += 1
        return candidate

    def _unique_removed_path(self, candidate: str) -> str:
        """确保 已移除/ 下目标目录不冲突，并始终保持 dataset-<N>_ 前缀不变。"""
        chosen = candidate
        seq = 2
        while chosen in self.used_removed_paths or os.path.lexists(self.nav_root / chosen):
            chosen = f"{candidate}_{seq}"
            seq += 1
        self.used_removed_paths.add(chosen)
        return chosen


def _prepare_locked_preview(
    nav_root: Path,
    report: StorageSyncPreviewReport,
    index: _ReportIndex,
    params: StorageSyncApplyParams,
    profiles_by_target: dict[str, DatasetProfile],
    now_iso: str,
    preview: NavPreview,
) -> NavPreview:
    """在跨进程导航写锁内按最新磁盘态增量装配 NavWritePlan，复用单次发现与观察消除重复全树扫描。"""
    del report
    catalog = discover_entries(nav_root)
    all_locations = {str(loc.path): loc for loc in catalog.entries}

    needs_existing = any(
        item.kind not in ("new_dataset", "unregistered_nav_entry") for item in params.items
    )
    observed: (
        dict[str, tuple[dataset_fingerprint.EntryFingerprint, frozenset[str], bool]] | None
    ) = None
    entries_by_id: dict[str, tuple[EntryLocation, ...]] = {}
    if needs_existing:
        # 直接复用已枚举的 all_locations，避免 dataset_fingerprint.collect 二次 discover_entries。
        observed = {
            path: dataset_fingerprint.entry(nav_root, path, _noop) for path in all_locations
        }
        grouped: dict[str, list[EntryLocation]] = {}
        for path, (_fp, ids, _ok) in observed.items():
            loc = all_locations.get(path)
            if loc is None:
                continue
            for ds_id in ids:
                grouped.setdefault(ds_id, []).append(loc)
        entries_by_id = {
            ds_id: tuple(sorted(locs, key=lambda loc: str(loc.path)))
            for ds_id, locs in grouped.items()
        }

    resolved_items: list[
        tuple[
            ApplyItemSelection,
            NewDatasetCandidate
            | RenameCandidate
            | ExistingUpdateCandidate
            | SuspectedRemovalCandidate
            | PathMigrationCandidate
            | UnregisteredNavCandidate,
        ]
    ] = []
    for selection in params.items:
        candidate = _lookup_candidate(index, selection)
        if candidate is None:
            raise nav_input_error(_RULE, f"勾选项不存在：{selection.item_id}")
        resolved_items.append((selection, candidate))

    needs_new_id = any(
        isinstance(cand, NewDatasetCandidate)
        or (
            isinstance(cand, RenameCandidate)
            and (sel.rename_mode or cand.default_rename_mode) == "split_new_and_remove"
        )
        for sel, cand in resolved_items
    )
    initial_max_number = (
        scan_max_dataset_number(nav_root, checkpoint=_noop) if needs_new_id else None
    )
    next_num = initial_max_number + 1 if initial_max_number is not None else 1

    builder = _BatchPlanBuilder(
        nav_root=nav_root,
        params=params,
        all_locations=all_locations,
        entries_by_dataset_id=entries_by_id,
        next_number=next_num,
        profiles_by_target=profiles_by_target,
        now_iso=now_iso,
    )

    _execute_ordered_selections(builder, resolved_items)

    state = capture_preview_state(
        nav_root,
        tuple(sorted(builder.affected_existing_ids)),
        None,
        new_destinations=tuple(builder.new_destinations),
        observed_entries=observed if builder.affected_existing_ids else {},
        known_max_number=initial_max_number,
        checkpoint=_noop,
    )
    all_ids = tuple(sorted(builder.affected_existing_ids | set(builder.new_dataset_ids)))
    sizing_ids = tuple(
        sorted(
            (builder.affected_existing_ids - builder.removed_dataset_ids)
            | set(builder.new_dataset_ids)
        )
    )
    final_steps = builder.finalized_steps()
    plan = NavWritePlan(
        operation=NavOperation.SYNC_STORAGE_DATASETS,
        dataset_ids=all_ids,
        steps=final_steps,
        state=state,
        sizing_dataset_ids=sizing_ids,
    )
    plan_report = PlanReport(
        file_count=sum(isinstance(step, WriteFileStep) for step in plan.steps),
        link_count=sum(isinstance(step, SetLinkStep) for step in plan.steps),
        directory_count=sum(isinstance(step, MakeDirStep) for step in plan.steps),
        field_counts=(),
        listed_changes=(),
        listed_total=0,
        checks=(
            CheckNote(
                name="锁内增量核对",
                scope=CheckScope.FULL,
                detail="仅核对本次勾选数据集的客观链接态并保留所有人工标注，不访问存储根",
            ),
        ),
        notices=(),
    )
    return preview.model_copy(update={"plan": plan, "report": plan_report})


def _execute_ordered_selections(
    builder: _BatchPlanBuilder,
    resolved_items: list[
        tuple[
            ApplyItemSelection,
            NewDatasetCandidate
            | RenameCandidate
            | ExistingUpdateCandidate
            | SuspectedRemovalCandidate
            | PathMigrationCandidate
            | UnregisteredNavCandidate,
        ]
    ],
) -> None:
    """按「先移除腾空 → 再原地迁移/改名/更新（跳过已移除编号）→ 最后新建」固定顺序执行批内装配。"""
    # 1. 先执行 suspected_removal、unregistered_nav_entry 与 split_new_and_remove 的移除半程。
    split_creations: list[tuple[ApplyItemSelection, RenameCandidate]] = []
    migrations: list[tuple[ApplyItemSelection, PathMigrationCandidate]] = []
    inplace_renames: list[tuple[ApplyItemSelection, RenameCandidate]] = []
    updates: list[tuple[ApplyItemSelection, ExistingUpdateCandidate]] = []
    creations: list[tuple[ApplyItemSelection, NewDatasetCandidate]] = []

    for selection, candidate in resolved_items:
        if isinstance(candidate, SuspectedRemovalCandidate):
            builder.apply_removal(candidate, selection)
        elif isinstance(candidate, UnregisteredNavCandidate):
            builder.apply_unregistered_nav_removal(candidate)
        elif isinstance(candidate, RenameCandidate):
            mode = selection.rename_mode or candidate.default_rename_mode
            if mode == "split_new_and_remove":
                if candidate.dataset_id not in builder.removed_dataset_ids:
                    builder.emit_remove_dataset(
                        candidate.dataset_id, expected_link_targets=candidate.expected_link_targets
                    )
                split_creations.append((selection, candidate))
            else:
                inplace_renames.append((selection, candidate))
        elif isinstance(candidate, PathMigrationCandidate):
            migrations.append((selection, candidate))
        elif isinstance(candidate, ExistingUpdateCandidate):
            updates.append((selection, candidate))
        else:
            creations.append((selection, candidate))

    # 2. 原地更新阶段：若同一 dataset_id 同时被勾选移除，移除优先并跳过冲突更新；其余多操作串联状态。
    for selection, mig in migrations:
        if mig.dataset_id not in builder.removed_dataset_ids:
            builder.apply_path_migration(mig, selection)
    for selection, ren in inplace_renames:
        if ren.dataset_id not in builder.removed_dataset_ids:
            builder.apply_rename(ren, selection)
    for selection, upd in updates:
        if upd.dataset_id not in builder.removed_dataset_ids:
            builder.apply_existing_update(upd, selection)

    # 3. 新建阶段（含拆分改名的新建半程与普通新数据集），可无冲突复用阶段 1 已腾空的导航路径。
    for selection, ren in split_creations:
        builder.emit_split_rename_creation(ren, selection)
    for selection, new_cand in creations:
        builder.apply_new_dataset(new_cand, selection)


def _sync_canonical_companion_docs(
    canonical: EntrySnapshot,
    *,
    drop_subtask_ids: frozenset[str],
    removed_path_prefixes: frozenset[str],
    prefix_replacements: Sequence[tuple[str, str]],
) -> tuple[bytes | None, bytes | None]:
    """在不触碰无关人工文字的前提下，同步剔除已删数据块的子任务引用并替换已改名/迁移的路径前缀。"""
    if not drop_subtask_ids and not removed_path_prefixes and not prefix_replacements:
        return None, None

    updated_info: bytes | None = None
    if prefix_replacements:
        orig_info = create_plan.payload(canonical, 1)
        next_info: JsonValue = orig_info
        for old_p, new_p in prefix_replacements:
            next_info = Replacements(old_p, new_p, _noop).transform(
                next_info, REQUIRED_DOCUMENTS[1], record=False
            )
        if next_info != orig_info:
            updated_info = dump_navigation_json(cast(JsonObject, next_info))

    orig_subtasks = create_plan.payload(canonical, 2)
    next_subtasks = orig_subtasks
    subtasks_changed = False

    if drop_subtask_ids and isinstance(next_subtasks.get("tasks"), list):
        referenced_ids: set[str] = set()
        for task in cast(list[JsonObject], next_subtasks["tasks"]):
            if isinstance(task.get("sources"), list):
                for ref in cast(list[JsonObject], task["sources"]):
                    sid = ref.get("source_id")
                    if isinstance(sid, str):
                        referenced_ids.add(sid)
        allowed_ids = frozenset(referenced_ids - drop_subtask_ids)
        filtered, omitted, _dropped = filter_subtasks(next_subtasks, allowed_ids)
        if omitted > 0:
            next_subtasks = filtered
            subtasks_changed = True

    if removed_path_prefixes and isinstance(next_subtasks.get("shared_source_roots"), list):
        shared_roots = cast(list[JsonValue], next_subtasks["shared_source_roots"])
        kept_shared = [
            item
            for item in shared_roots
            if not (
                isinstance(item, str)
                and any(_is_under(normalize_storage_path(item), m) for m in removed_path_prefixes)
            )
        ]
        if len(kept_shared) != len(shared_roots):
            next_subtasks = cast(JsonObject, {**next_subtasks, "shared_source_roots": kept_shared})
            subtasks_changed = True

    if prefix_replacements:
        transformed: JsonValue = next_subtasks
        for old_p, new_p in prefix_replacements:
            transformed = Replacements(old_p, new_p, _noop).transform(
                transformed, REQUIRED_DOCUMENTS[2], record=False
            )
        if transformed != next_subtasks:
            next_subtasks = cast(JsonObject, transformed)
            subtasks_changed = True

    updated_subtasks: bytes | None = None
    if subtasks_changed:
        updated_subtasks = dump_navigation_json(
            regenerate_derived_fields(next_subtasks, canonical.location)
        )
    return updated_info, updated_subtasks


def _refresh_meta_changed_sources(
    sources: list[JsonObject], candidate: ExistingUpdateCandidate
) -> None:
    """优先按精确 direct_path 更新版本，严禁因同名子目录或跨格式误覆盖其他数据块。"""
    if candidate.source_version_updates:
        for src in sources:
            norm_direct = normalize_storage_path(str(src.get("direct_path", "")))
            exact_ver = candidate.source_version_updates.get(norm_direct)
            if exact_ver is not None:
                if src.get("format") is None:
                    src["format"] = "lerobot"
                src["version"] = exact_ver
        return
    detected = candidate.detected_format
    if detected is None:
        return
    new_fmt = detected.format_kind
    new_ver = detected.normalized_version
    same_fmt = [src for src in sources if src.get("format") == new_fmt]
    if not same_fmt:
        return
    changed_labels = {msg.split(" ", 1)[0] for msg in candidate.meta_changes if " " in msg}
    matched_by_label = [
        src
        for src in same_fmt
        if PurePosixPath(normalize_storage_path(str(src.get("direct_path", "")))).name
        in changed_labels
    ]
    targets = matched_by_label if matched_by_label else same_fmt
    for src in targets:
        src["format"] = new_fmt
        if new_ver is not None:
            src["version"] = new_ver


def _mutate_observed_links(
    observed_links: tuple[tuple[str, str | None], ...],
    *,
    removed_link_names: set[str] | None,
    added_links: list[tuple[str, str]] | None,
    repointed_links: dict[str, str] | None,
    prefix_migration: tuple[str, str] | None,
) -> tuple[tuple[str, str | None], ...]:
    """同步推演批内操作后的软链目标字典，供同一 dataset_id 后续串联操作继续使用。"""
    mapping = dict(observed_links)
    if prefix_migration is not None:
        old_prefix, new_prefix = prefix_migration
        for name, obs_target in list(mapping.items()):
            if obs_target is None:
                continue
            replaced = _replace_prefix(obs_target, old_prefix, new_prefix)
            if replaced is not None:
                mapping[name] = replaced
    if removed_link_names:
        for name in removed_link_names:
            mapping.pop(name, None)
    if repointed_links:
        for name, target in repointed_links.items():
            mapping[name] = target
    if added_links:
        for name, target in added_links:
            mapping[name] = target
    return tuple(sorted(mapping.items()))


def _resolve_applied_migrations(
    dependencies: NavWriteDependencies,
    report: StorageSyncPreviewReport,
    params: StorageSyncApplyParams,
    *,
    now: datetime,
) -> None:
    """将本次已全部应用完毕的 F3 路径迁移单标记为 applied 并记录 resolved_at。"""
    selected_ids = {item.item_id for item in params.items if item.kind == "path_migration"}
    if not selected_ids:
        return
    by_migration: dict[int, set[str]] = {}
    for candidate in report.path_migrations:
        by_migration.setdefault(candidate.migration_id, set()).add(candidate.item_id)

    completed_migrations = [
        mig_id for mig_id, item_ids in sorted(by_migration.items()) if item_ids <= selected_ids
    ]
    if not completed_migrations:
        return
    with session_scope(dependencies.rescan.engine) as session:
        for mig_id in completed_migrations:
            try:
                mark_path_migration_applied(session, migration_id=mig_id, now=now)
            except ConflictError:
                # 若已被并发标记为终态则幂等忽略，不令已落盘的导航写入失败。
                continue


def _resolve_creation_origin(
    selection: ApplyItemSelection,
    batch_data_origin: str | None,
    candidate_default_origin: str,
    profile: DatasetProfile | None,
) -> str:
    """解析新数据集来源：单条覆盖 > 显式非默认批量来源 > 候选扫描来源/回执 > 未知。"""
    if selection.data_origin is not None:
        return selection.data_origin
    if batch_data_origin is not None and batch_data_origin != DEFAULT_NEW_DATA_ORIGIN:
        return batch_data_origin
    if candidate_default_origin and candidate_default_origin != DEFAULT_NEW_DATA_ORIGIN:
        return candidate_default_origin
    if profile is not None and profile.receipt is not None:
        return "开源下载"
    return batch_data_origin or candidate_default_origin or DEFAULT_NEW_DATA_ORIGIN


def _precompute_creation_profiles(
    context: ExecutionContext,
    dependencies: NavWriteDependencies,
    report: StorageSyncPreviewReport,
    index: _ReportIndex,
    params: StorageSyncApplyParams,
    *,
    now_iso: str,
) -> dict[str, DatasetProfile]:
    """在进入导航写锁之前，为本次勾选新建的数据集有界提取磁盘元信息画像。"""
    del dependencies
    stop_roots = tuple(Path(r.path) for r in report.scanned_roots if r.path)
    targets: list[
        tuple[str, str, tuple[tuple[str, str | None, str | None], ...], DetectedFormatInfo]
    ] = []
    for selection in params.items:
        candidate = _lookup_candidate(index, selection)
        if isinstance(candidate, NewDatasetCandidate):
            mode = selection.container_mode or candidate.default_container_mode
            if candidate.is_container and mode == "split" and candidate.sub_entries:
                for sub in candidate.sub_entries:
                    targets.append(
                        (
                            sub.abs_path,
                            sub.name,
                            (
                                (
                                    sub.abs_path,
                                    sub.detected_format.format_kind,
                                    sub.detected_format.normalized_version,
                                ),
                            ),
                            sub.detected_format,
                        )
                    )
            else:
                ds_name = fit_dataset_name_utf8(selection.dataset_name or candidate.suggested_name)
                srcs = (
                    tuple(
                        (
                            s.abs_path,
                            s.detected_format.format_kind,
                            s.detected_format.normalized_version,
                        )
                        for s in candidate.sub_entries
                    )
                    if candidate.sub_entries
                    else (
                        (
                            candidate.abs_path,
                            candidate.detected_format.format_kind,
                            candidate.detected_format.normalized_version,
                        ),
                    )
                )
                targets.append((candidate.abs_path, ds_name, srcs, candidate.detected_format))
        elif isinstance(candidate, RenameCandidate):
            mode = selection.rename_mode or candidate.default_rename_mode
            if mode == "split_new_and_remove":
                ds_name = selection.dataset_name or candidate.new_dir_name
                srcs = (
                    tuple(
                        (
                            s.abs_path,
                            s.detected_format.format_kind,
                            s.detected_format.normalized_version,
                        )
                        for s in candidate.sub_entries
                    )
                    if candidate.sub_entries
                    else (
                        (
                            candidate.new_abs_path,
                            candidate.detected_format.format_kind,
                            candidate.detected_format.normalized_version,
                        ),
                    )
                )
                targets.append((candidate.new_abs_path, ds_name, srcs, candidate.detected_format))

    profiles: dict[str, DatasetProfile] = {}
    for abs_path, ds_name, srcs, fmt in targets:
        context.reporter.check_cancelled()
        norm = normalize_storage_path(abs_path)
        if not norm or norm in profiles:
            continue
        profiles[norm] = extract_dataset_profile(
            (Path(abs_path),),
            dataset_name=ds_name,
            now_iso=now_iso,
            options=ProfileOptions(
                display_paths=(abs_path,),
                source_paths=srcs,
                detected_format_kind=fmt.format_kind,
                detected_version=fmt.codebase_version or fmt.normalized_version,
                allow_heuristic_origin=False,
                stop_roots=stop_roots,
                checkpoint=context.reporter.check_cancelled,
            ),
        )
    return profiles


def _build_new_dataset_info(
    selection: ApplyItemSelection,
    detected_format: DetectedFormatInfo | None = None,
    *,
    profile: DatasetProfile | None = None,
    ds_name: str = "",
) -> DatasetInformation | None:
    """将管理员对新数据集的可选标签覆盖及扫描识别到的完整元数据封装为 DatasetInformation。"""
    from rdp.jobs.navwrite.create_models import INFORMATION_FIELD_NAMES

    inferred_robot = (
        profile.robot_model
        if profile is not None and profile.robot_model
        else (
            detected_format.robot_type.strip()
            if detected_format is not None and detected_format.robot_type
            else ""
        )
    )
    robot_model = selection.robot_model if selection.robot_model is not None else inferred_robot
    inferred_fps: int | None = profile.fps if profile is not None else None
    if (
        inferred_fps is None
        and detected_format is not None
        and detected_format.fps is not None
        and math.isfinite(detected_format.fps)
        and 0 < detected_format.fps < 2**63 - 1
    ):
        rounded = int(detected_format.fps + 0.5)
        if rounded > 0:
            inferred_fps = rounded

    scenes = selection.scene if selection.scene is not None else (profile.scene if profile else ())
    tasks = selection.tasks if selection.tasks is not None else (profile.tasks if profile else ())

    md_fields: list[DatasetInformationField] = []
    if profile is not None:
        for num, fname in enumerate(INFORMATION_FIELD_NAMES, start=1):
            if num == 4:
                continue
            val = profile.fields.get(fname, "")
            if num == 1 and ds_name and f"`{ds_name}`" not in val:
                val = f"`{ds_name}`；{val}" if val else f"`{ds_name}`"
            if num == 5 and selection.robot_model:
                val = f"`{selection.robot_model}`"
            if val:
                md_fields.append(DatasetInformationField(number=num, value_markdown=val))

    if not tasks and not robot_model and not scenes and inferred_fps is None and not md_fields:
        return None
    return DatasetInformation(
        fields=tuple(md_fields),
        robot_model=robot_model,
        scene=scenes,
        tasks=tasks,
        fps=inferred_fps,
    )


def _build_source_entries(
    sources: tuple[tuple[str, DetectedFormatInfo], ...],
) -> list[JsonValue]:
    """为新数据集构造 sources[] 列表，确保 source_id 确定且无碰撞。"""
    used: set[str] = set()
    result: list[JsonValue] = []
    for abs_path, fmt in sources:
        src_id = _unique_source_id(abs_path, used)
        used.add(src_id)
        result.append(
            {
                "source_id": src_id,
                "original_path": abs_path,
                "direct_path": abs_path,
                "format": fmt.format_kind,
                "version": fmt.normalized_version,
                "validation_status": "path_exists_only",
                "source_role": "data",
            }
        )
    return result


def _rebuild_renamed_sources(
    existing_sources: list[JsonObject],
    old_paths: set[str],
    candidate: RenameCandidate,
) -> list[JsonObject]:
    """改名替换时尽量复用原有 source_id 与 original_path，仅刷新 direct_path 与客观格式。"""
    kept = [
        src
        for src in existing_sources
        if not any(
            _is_under(normalize_storage_path(str(src.get("direct_path", ""))), old)
            for old in old_paths
        )
    ]
    replaced_old = [
        src
        for src in existing_sources
        if any(
            _is_under(normalize_storage_path(str(src.get("direct_path", ""))), old)
            for old in old_paths
        )
    ]
    used_ids = {str(src.get("source_id", "")) for src in kept}

    if candidate.sub_entries:
        old_by_name = {
            PurePosixPath(str(src.get("direct_path", ""))).name.lower(): src for src in replaced_old
        }
        for sub in candidate.sub_entries:
            matched = old_by_name.get(sub.name.lower())
            if matched is not None and str(matched.get("source_id", "")) not in used_ids:
                src_id = str(matched["source_id"])
                orig_path = str(matched.get("original_path") or sub.abs_path)
            else:
                src_id = _unique_source_id(sub.abs_path, used_ids)
                orig_path = sub.abs_path
            used_ids.add(src_id)
            kept.append(
                {
                    "source_id": src_id,
                    "original_path": orig_path,
                    "direct_path": sub.abs_path,
                    "format": sub.detected_format.format_kind,
                    "version": sub.detected_format.normalized_version,
                    "validation_status": "path_exists_only",
                    "source_role": "data",
                }
            )
        return kept

    if len(replaced_old) == 1 and str(replaced_old[0].get("source_id", "")) not in used_ids:
        old_item = replaced_old[0]
        src_id = str(old_item["source_id"])
        orig_path = str(old_item.get("original_path") or candidate.new_abs_path)
    else:
        src_id = _unique_source_id(candidate.new_abs_path, used_ids)
        orig_path = candidate.new_abs_path
    kept.append(
        {
            "source_id": src_id,
            "original_path": orig_path,
            "direct_path": candidate.new_abs_path,
            "format": candidate.detected_format.format_kind,
            "version": candidate.detected_format.normalized_version,
            "validation_status": "path_exists_only",
            "source_role": "data",
        }
    )
    return kept


def _derive_format_location(
    ds_name: str, detected_format: DetectedFormatInfo
) -> EntryLocation | None:
    """将识别格式映射到已登记按格式目录位置；扩展格式（如 hdf5/rlds/zarr）返回 None。"""
    fmt_key = detected_format.nav_format_key
    if fmt_key not in _SUPPORTED_FORMAT_VIEW_KEYS:
        return None
    definition = next((item for item in FORMAT_DIRECTORIES if item.format == fmt_key), None)
    if definition is None:
        return None
    if definition.has_versions:
        version = detected_format.nav_format_version
        if not version:
            return None
        try:
            validate_entry_name(version)
        except ValueError:
            return None
        return EntryLocation(
            PurePosixPath("按格式", definition.directory, version, ds_name),
            View.FORMAT,
            fmt_key,
            version,
            ds_name,
        )
    return EntryLocation(
        PurePosixPath("按格式", definition.directory, ds_name),
        View.FORMAT,
        fmt_key,
        None,
        ds_name,
    )


def _unique_source_id(path: str, used: set[str]) -> str:
    """生成 L3 约定的 src_<12位hex> 编号，若极端碰撞则附盐重算。"""
    candidate = "src_" + hashlib.sha256(path.encode("utf-8")).hexdigest()[:12]
    salt = 1
    while candidate in used:
        candidate = "src_" + hashlib.sha256(f"{path}#{salt}".encode()).hexdigest()[:12]
        salt += 1
    return candidate


def _unique_link_name(preferred: str, used: set[str]) -> str:
    """生成合法且不与现有链接及 4 份保留 JSON 同名的单层链接名（255 UTF-8 字节内）。"""
    clean = preferred.replace("/", "_").replace("\\", "_").replace("\x00", "").strip()
    if not clean or clean.startswith(".") or clean in (*REQUIRED_DOCUMENTS, PROVENANCE_DOCUMENT):
        clean = "子集数据"
    clean = fit_dataset_name_utf8(clean)
    if clean in (*REQUIRED_DOCUMENTS, PROVENANCE_DOCUMENT):
        clean = "子集数据"
    candidate = clean
    seq = 2
    while candidate in used or candidate in (*REQUIRED_DOCUMENTS, PROVENANCE_DOCUMENT):
        candidate = fit_dataset_name_utf8(clean, f"_{seq}")
        seq += 1
    return candidate


def _replace_prefix(value: str, old_prefix: str, new_prefix: str) -> str | None:
    """按 POSIX 目录分量边界替换前缀；未命中前缀返回 None。"""
    norm = normalize_storage_path(value)
    if not norm or not _is_under(norm, old_prefix):
        return None
    suffix = norm[len(old_prefix) :]
    return normalize_storage_path(new_prefix + suffix)


def _is_under(path: str, prefix: str) -> bool:
    """判断规范路径 path 是否等于或位于 prefix 之下。"""
    base = prefix.rstrip("/") or "/"
    if base == "/":
        return path.startswith("/")
    return path == base or path.startswith(base + "/")


def _noop() -> None:
    """持写锁保护段内的空检查点。"""

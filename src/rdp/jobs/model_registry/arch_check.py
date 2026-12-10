"""数据集多版本模型架构准入检测作业（dataset_arch_check，RecoveryMode.RESTART，M2-B）。

严格遵守绝对分支中性红线：
- 严禁导入 rdp.jobs.conversion、pillow、mcap 或 lerobot；
- 所有 LeRobot 子集检测直接复用 M0 的 rdp.jobs._lerobot_inspect.inspect_lerobot_subset
  与基础层 rdp.infra.fs_readonly；
- 离线存储根下的子集统一记为 subset_skipped_offline，绝不误判为失败；若存在离线跳过，
  保留已有有效 checked_data_signature 不被覆写；
- 幂等 Upsert dataset_architecture_checks，完整保留既有人工复核清单与放行结论。
"""

import stat
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, Self, cast

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.orm import Session, defer

from rdp.accounts.types import Role
from rdp.infra.config import StorageRootConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import DefectError
from rdp.infra.fs_readonly import scan_directory
from rdp.infra.storage import OFFLINE_REASON_LABELS, StorageRootStatus
from rdp.infra.timeutil import ensure_utc
from rdp.jobs._lerobot_inspect import SubsetInspectSpec, inspect_lerobot_subset
from rdp.jobs.datasets.models import DatasetRow, EntryRow, LinkRow, SourceRow
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.model_registry.dependencies import (
    DATASET_ARCH_CHECK_NAME,
    DATASET_ARCH_CHECK_TYPE,
    ModelRegistryDependencies,
    job_input_error,
)
from rdp.jobs.policy import JOB_TEXT_MAX_CHARS
from rdp.jobs.registry import JobDefinition
from rdp.jobs.types import ExecutionMode, JobProgress, RecoveryMode
from rdp.models.models import DatasetArchitectureCheckRow, ModelArchitectureRow
from rdp.models.schemas import AutoVerdict, CheckSpec
from rdp.storage_access.reserved import HIDDEN_OR_TRASH_PREFIXES, is_staging_dir

# 在多子集容器目录下广度优先探测 meta/info.json 的最大子层深度与目录条目预算，避免穿透巨型非 LeRobot 目录树。
_MAX_SUBSET_DISCOVER_DEPTH = 2
_MAX_ENTRIES_PER_DIR = 48
_MAX_ENTRIES_PER_DIR_DEEP = 2_048
_MAX_SUBSET_DISCOVER_ENTRIES = 160
_MAX_SUBSET_DISCOVER_ENTRIES_DEEP = 5_000
_HOMOGENEOUS_SUBSET_THRESHOLD = 32
_HOMOGENEOUS_SUBSET_SAMPLE_COUNT = 12
_MAX_RAW_DIR_NAMES_SCAN = 5_000


class DatasetArchCheckParameters(BaseModel):
    """数据集模型架构准入检测作业参数（支持单数据集或批量多数据集）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    arch_id: int = Field(strict=True, ge=1)
    dataset_ids: tuple[str, ...] = Field(min_length=1, max_length=200)
    deep: bool = False

    @model_validator(mode="after")
    def _validate_dataset_ids(self) -> Self:
        """去重保序并校验每个 dataset_id 不含空白或路径分隔符。"""
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in self.dataset_ids:
            item = raw.strip()
            if (
                not item
                or len(item) > 256
                or any(ch.isspace() for ch in item)
                or "/" in item
                or "\\" in item
                or "\x00" in item
            ):
                raise ValueError("dataset_ids 包含非法数据集编号")
            if item not in seen:
                seen.add(item)
                cleaned.append(item)
        object.__setattr__(self, "dataset_ids", tuple(cleaned))
        return self


@dataclass(frozen=True)
class _CandidatePath:
    """数据集待检物理目录及其归属存储根信息。"""

    path: Path
    storage_root_name: str | None
    source_label: str


@dataclass(frozen=True)
class SubsetDiscovery:
    """多子集容器目录的有界广度优先发现结果与抽样/截断元数据。"""

    subsets: tuple[Path, ...]
    discovered_total: int
    sampled_subsets: bool = False
    discovery_capped: bool = False


@dataclass(frozen=True)
class _DatasetCheckOutcome:
    """单个数据集完成自动准入检测后的待持久化聚合结果。"""

    dataset_id: str
    current_data_signature: str | None
    auto_verdict: AutoVerdict
    subset_total: int
    subset_passed: int
    subset_warned: int
    subset_failed: int
    subset_skipped_offline: int
    report_payload: dict[str, object]


def to_subset_inspect_spec(spec: CheckSpec) -> SubsetInspectSpec:
    """将领域层 CheckSpec 无损映射为分支中性内核 SubsetInspectSpec。"""
    return SubsetInspectSpec(
        allowed_versions=spec.allowed_versions,
        forbid_path_whitespace=spec.forbid_path_whitespace,
        min_fps=spec.min_fps,
        max_fps_warn=spec.max_fps_warn,
        max_state_dim_warn=spec.max_state_dim_warn,
        require_zero_b_frames=spec.require_zero_b_frames,
        require_scalar_columns_unwrapped=spec.require_scalar_columns_unwrapped,
        require_v3_tasks_string_index=spec.require_v3_tasks_string_index,
        sample_episodes=spec.sample_episodes,
        min_episode_frames_warn=spec.min_episode_frames_warn,
        min_cameras_warn=spec.min_cameras_warn,
        wide_aspect_ratio_warn=spec.wide_aspect_ratio_warn,
        same_frame_overall_threshold=spec.same_frame_overall_threshold,
        same_frame_dim_threshold=spec.same_frame_dim_threshold,
        range_jump_ratio_warn=spec.range_jump_ratio_warn,
        outlier_abs_warn=spec.outlier_abs_warn,
        max_meta_bytes=spec.max_meta_bytes,
        ffprobe_timeout_s=spec.ffprobe_timeout_s,
    )


@dataclass(frozen=True)
class DatasetArchCheckExecutor:
    """绑定 Worker 依赖的架构准入检测执行器；Web 侧传 None。"""

    dependencies: ModelRegistryDependencies | None

    def execute(self, context: ExecutionContext) -> None:
        """逐数据集、逐子集执行多版本 LeRobot 准入核验，并在终态原子落库。"""
        deps = self.dependencies
        params = context.parameters
        if (
            deps is None
            or not isinstance(params, DatasetArchCheckParameters)
            or context.mode not in {ExecutionMode.FRESH, ExecutionMode.RESTART}
        ):
            raise DefectError()

        context.reporter.check_cancelled()
        with session_scope(deps.engine, read_only=True) as session:
            arch = session.get(ModelArchitectureRow, params.arch_id)
            if arch is None:
                raise job_input_error(
                    stage="数据集准入检测",
                    field="arch_id",
                    actual=f"模型架构 #{params.arch_id} 不存在",
                    expected="已登记的模型架构编号",
                )
            check_spec = CheckSpec.model_validate(arch.check_spec_json)
            spec_version = arch.spec_version

        inspect_spec = to_subset_inspect_spec(check_spec)
        run_ctx = _CheckRunContext(
            deps=deps,
            inspect_spec=inspect_spec,
            spec_version=spec_version,
            deep=params.deep,
            root_paths_sorted=_sorted_root_configs(deps.storage.resolved_roots()),
            root_status_cache={},
            checkpoint=context.reporter.check_cancelled,
        )

        outcomes: list[_DatasetCheckOutcome] = []
        total_ds = len(params.dataset_ids)
        failed_datasets = 0
        warning_datasets = 0

        context.reporter.report(
            JobProgress(
                stage_index=1,
                stage_count=1,
                stage_name=f"准备准入检测（共 {total_ds} 个数据集）"[:JOB_TEXT_MAX_CHARS],
                done=0,
                total=total_ds,
                unit="数据集",
                total_items=0,
                failed_items=0,
                warning_count=0,
            )
        )

        for idx, dataset_id in enumerate(params.dataset_ids, start=1):
            context.reporter.check_cancelled()
            checked_at = ensure_utc(context.clock.now())
            prior_warnings = warning_datasets + failed_datasets

            def _report_sub_progress(
                sub_idx: int,
                sub_total: int,
                *,
                _idx: int = idx,
                _dataset_id: str = dataset_id,
                _prior_warnings: int = prior_warnings,
            ) -> None:
                if total_ds == 1:
                    stage_text = (f"准入检测：{_dataset_id}（已检 {sub_idx}/{sub_total} 子集）")[
                        :JOB_TEXT_MAX_CHARS
                    ]
                    context.reporter.report(
                        JobProgress(
                            stage_index=1,
                            stage_count=1,
                            stage_name=stage_text,
                            done=0,
                            total=1,
                            unit="数据集",
                            total_items=0,
                            failed_items=0,
                            warning_count=_prior_warnings,
                        )
                    )
                else:
                    stage_text = (
                        f"准入检测：{_idx}/{total_ds} 数据集 · {_dataset_id}"
                        f"（已检 {sub_idx}/{sub_total} 子集）"
                    )[:JOB_TEXT_MAX_CHARS]
                    context.reporter.report(
                        JobProgress(
                            stage_index=1,
                            stage_count=1,
                            stage_name=stage_text,
                            done=_idx - 1,
                            total=total_ds,
                            unit="数据集",
                            total_items=_idx - 1,
                            failed_items=0,
                            warning_count=_prior_warnings,
                        )
                    )

            outcome = _check_single_dataset(
                run_ctx=run_ctx,
                dataset_id=dataset_id,
                checked_at=checked_at,
                on_subset_progress=_report_sub_progress,
            )
            outcomes.append(outcome)
            if outcome.auto_verdict in {"fail", "error"}:
                failed_datasets += 1
            elif outcome.auto_verdict in {"warning", "partial_pass"}:
                warning_datasets += 1
            context.reporter.report(
                JobProgress(
                    stage_index=1,
                    stage_count=1,
                    stage_name=f"准入检测：{idx}/{total_ds} 数据集"[:JOB_TEXT_MAX_CHARS],
                    done=idx,
                    total=total_ds,
                    unit="数据集",
                    total_items=idx,
                    failed_items=0,
                    warning_count=warning_datasets + failed_datasets,
                )
            )

        commit_time = ensure_utc(context.clock.now())

        def _commit_checks(session: Session) -> None:
            for item in outcomes:
                existing = session.scalar(
                    select(DatasetArchitectureCheckRow)
                    .options(defer(DatasetArchitectureCheckRow.auto_report_json))
                    .where(
                        DatasetArchitectureCheckRow.dataset_id == item.dataset_id,
                        DatasetArchitectureCheckRow.arch_id == params.arch_id,
                    )
                )
                if existing is None:
                    # 存在离线跳过时不写入可能不完整的签名，防止误标为 fresh。
                    sig_to_store = (
                        None if item.subset_skipped_offline > 0 else item.current_data_signature
                    )
                    session.add(
                        DatasetArchitectureCheckRow(
                            dataset_id=item.dataset_id,
                            arch_id=params.arch_id,
                            last_job_id=context.job_id,
                            checked_data_signature=sig_to_store,
                            checked_spec_version=spec_version,
                            auto_verdict=item.auto_verdict,
                            subset_total=item.subset_total,
                            subset_passed=item.subset_passed,
                            subset_warned=item.subset_warned,
                            subset_failed=item.subset_failed,
                            subset_skipped_offline=item.subset_skipped_offline,
                            auto_report_json=item.report_payload,
                            manual_checklist_json=None,
                            pipeline_decision="pending_review",
                            decision_note=None,
                            checked_at=commit_time,
                            reviewed_by_id=None,
                            reviewed_by_name=None,
                            reviewed_at=None,
                        )
                    )
                else:
                    # 严格保留既有人工复核字段；有离线跳过时保留既有有效 checked_data_signature。
                    existing.last_job_id = context.job_id
                    if item.subset_skipped_offline == 0:
                        existing.checked_data_signature = item.current_data_signature
                    existing.checked_spec_version = spec_version
                    existing.auto_verdict = item.auto_verdict
                    existing.subset_total = item.subset_total
                    existing.subset_passed = item.subset_passed
                    existing.subset_warned = item.subset_warned
                    existing.subset_failed = item.subset_failed
                    existing.subset_skipped_offline = item.subset_skipped_offline
                    existing.auto_report_json = item.report_payload
                    existing.checked_at = commit_time

        context.save_on_success(_commit_checks)


@dataclass(frozen=True)
class _CheckRunContext:
    """单次批量检测作业共享的只读配置与存储根在线状态缓存。"""

    deps: ModelRegistryDependencies
    inspect_spec: SubsetInspectSpec
    spec_version: int
    deep: bool
    root_paths_sorted: tuple[StorageRootConfig, ...]
    root_status_cache: dict[str, StorageRootStatus]
    checkpoint: Callable[[], None]


def _check_single_dataset(
    *,
    run_ctx: _CheckRunContext,
    dataset_id: str,
    checked_at: datetime,
    on_subset_progress: Callable[[int, int], None] | None = None,
) -> _DatasetCheckOutcome:
    """对单个数据集收集全部数据块/链接目录并逐子集调用只读 LeRobot 检测内核。"""
    deps = run_ctx.deps
    inspect_spec = run_ctx.inspect_spec
    spec_version = run_ctx.spec_version
    deep = run_ctx.deep
    root_paths_sorted = run_ctx.root_paths_sorted
    root_status_cache = run_ctx.root_status_cache
    checkpoint = run_ctx.checkpoint
    with session_scope(deps.engine, read_only=True) as session:
        ds_row = session.get(DatasetRow, dataset_id)
        if ds_row is None:
            return _DatasetCheckOutcome(
                dataset_id=dataset_id,
                current_data_signature=None,
                auto_verdict="error",
                subset_total=0,
                subset_passed=0,
                subset_warned=0,
                subset_failed=0,
                subset_skipped_offline=0,
                report_payload={
                    "version": 1,
                    "deep": deep,
                    "spec_version": spec_version,
                    "checked_at": checked_at.isoformat(),
                    "error": f"数据集 {dataset_id} 尚未建立索引或已移除",
                    "subsets": [],
                },
            )
        current_sig = ds_row.data_signature
        candidates = _collect_dataset_candidates(session, ds_row, root_paths_sorted)

    subset_reports: list[dict[str, object]] = []
    seen_subset_paths: set[Path] = set()
    sampled_subsets_any = False
    discovered_total_sum = 0
    discovery_capped_any = False

    for cand in candidates:
        checkpoint()
        if cand.storage_root_name is not None:
            status = root_status_cache.get(cand.storage_root_name)
            if status is None:
                status = deps.storage.check(cand.storage_root_name, checkpoint=checkpoint)
                root_status_cache[cand.storage_root_name] = status
            if not status.online:
                reason_code = status.reason.value if status.reason is not None else "offline"
                reason_label = (
                    OFFLINE_REASON_LABELS[status.reason]
                    if status.reason is not None
                    else "存储根离线"
                )
                subset_reports.append(
                    {
                        "subset_path": str(cand.path),
                        "storage_root_name": cand.storage_root_name,
                        "source_label": cand.source_label,
                        "status": "skipped_offline",
                        "verdict": "skipped_offline",
                        "offline_reason": reason_code,
                        "offline_detail": f"存储根「{cand.storage_root_name}」离线：{reason_label}",
                        "shallow": None,
                        "l1_checks": [],
                        "l2_checks": [],
                        "evidence": None,
                        "l1_fail_count": 0,
                        "l2_warn_count": 0,
                    }
                )
                continue

        discovery = discover_lerobot_subsets(cand.path, deep=deep, checkpoint=checkpoint)
        discovered = discovery.subsets
        discovered_total_sum += discovery.discovered_total
        if discovery.sampled_subsets:
            sampled_subsets_any = True
        if discovery.discovery_capped:
            discovery_capped_any = True
        for sub_idx, subset_dir in enumerate(discovered, start=1):
            if subset_dir in seen_subset_paths:
                continue
            seen_subset_paths.add(subset_dir)
            checkpoint()
            matched_root = cand.storage_root_name or _match_root_name(subset_dir, root_paths_sorted)
            try:
                result = inspect_lerobot_subset(
                    subset_dir,
                    inspect_spec,
                    deep=deep,
                    ffprobe_bin=deps.ffprobe_bin,
                    checkpoint=checkpoint,
                )
                subset_reports.append(
                    {
                        "subset_path": str(subset_dir),
                        "storage_root_name": matched_root,
                        "source_label": cand.source_label,
                        "status": result.verdict,
                        "verdict": result.verdict,
                        "coverage": result.coverage,
                        "offline_reason": None,
                        "shallow": result.shallow.model_dump(mode="json"),
                        "l1_checks": [item.model_dump(mode="json") for item in result.l1_checks],
                        "l2_checks": [item.model_dump(mode="json") for item in result.l2_checks],
                        "evidence": result.evidence.model_dump(mode="json"),
                        "l1_fail_count": result.l1_fail_count,
                        "l2_warn_count": result.l2_warn_count,
                        "incomplete_count": result.incomplete_count,
                    }
                )
            except Exception as error:
                subset_reports.append(
                    {
                        "subset_path": str(subset_dir),
                        "storage_root_name": matched_root,
                        "source_label": cand.source_label,
                        "status": "error",
                        "verdict": "error",
                        "offline_reason": None,
                        "error": f"{type(error).__name__}: {error}",
                        "shallow": None,
                        "l1_checks": [],
                        "l2_checks": [],
                        "evidence": None,
                        "l1_fail_count": 0,
                        "l2_warn_count": 0,
                    }
                )
            if on_subset_progress is not None:
                on_subset_progress(sub_idx, len(discovered))

    subset_passed = sum(1 for item in subset_reports if item["verdict"] == "pass")
    subset_warned = sum(1 for item in subset_reports if item["verdict"] == "warn")
    subset_failed = sum(1 for item in subset_reports if item["verdict"] == "fail")
    subset_incomplete = sum(1 for item in subset_reports if item["verdict"] == "incomplete")
    subset_skipped_offline = sum(
        1 for item in subset_reports if item["verdict"] == "skipped_offline"
    )
    subset_errored = sum(1 for item in subset_reports if item["verdict"] == "error")
    subset_total = len(subset_reports)

    verdict = _aggregate_verdict(
        subset_total=subset_total,
        subset_passed=subset_passed,
        subset_warned=subset_warned,
        subset_failed=subset_failed,
        subset_skipped_offline=subset_skipped_offline,
        subset_errored=subset_errored + subset_incomplete,
        discovery_capped=discovery_capped_any and deep,
    )
    report_payload: dict[str, object] = {
        "version": 1,
        "deep": deep,
        "spec_version": spec_version,
        "checked_at": checked_at.isoformat(),
        "subsets": subset_reports,
    }
    if subset_incomplete > 0:
        report_payload["subset_incomplete"] = subset_incomplete
    if sampled_subsets_any:
        report_payload["sampled_subsets"] = True
        report_payload["discovered_total"] = discovered_total_sum
    if discovery_capped_any and deep:
        report_payload["discovery_capped"] = True
        report_payload["warning"] = (
            "深度模式下多子集目录发现触及条目上限，深层目录已截断（阻断放行）"
        )
    return _DatasetCheckOutcome(
        dataset_id=dataset_id,
        current_data_signature=current_sig,
        auto_verdict=verdict,
        subset_total=subset_total,
        subset_passed=subset_passed,
        subset_warned=subset_warned,
        subset_failed=subset_failed,
        subset_skipped_offline=subset_skipped_offline,
        report_payload=report_payload,
    )


def _aggregate_verdict(
    *,
    subset_total: int,
    subset_passed: int,
    subset_warned: int,
    subset_failed: int,
    subset_skipped_offline: int,
    subset_errored: int,
    discovery_capped: bool = False,
) -> AutoVerdict:
    """按逐子集统计推导数据集级自动准入结论；存在不完整或深度截断时严禁归为 pass/warning。"""
    if subset_total == 0:
        return "fail"
    if subset_errored > 0 and (subset_passed + subset_warned) == 0:
        return "error"
    if subset_skipped_offline == subset_total:
        return "error"
    usable = subset_passed + subset_warned
    if (subset_failed > 0 or subset_errored > 0) and usable > 0:
        return "partial_pass"
    if subset_failed > 0 and usable == 0:
        return "fail"
    if (subset_skipped_offline > 0 or discovery_capped) and usable > 0:
        return "partial_pass"
    if discovery_capped:
        return "error"
    if subset_warned > 0:
        return "warning"
    return "pass"


def _collect_dataset_candidates(
    session: Session,
    ds_row: DatasetRow,
    root_paths_sorted: tuple[StorageRootConfig, ...],
) -> tuple[_CandidatePath, ...]:
    """从规范按任务入口（或全部入口）的 SourceRow/LinkRow 收集去重待检物理目录列表。"""
    entry_paths: list[str] = []
    if ds_row.canonical_entry_path is not None:
        entry_paths.append(ds_row.canonical_entry_path)
    else:
        entry_paths.extend(
            session.scalars(
                select(EntryRow.path)
                .where(EntryRow.dataset_id == ds_row.dataset_id)
                .order_by(EntryRow.path)
            )
        )
    if not entry_paths:
        return ()

    candidates: list[_CandidatePath] = []
    seen_paths: set[str] = set()

    source_rows = tuple(
        session.scalars(
            select(SourceRow)
            .where(SourceRow.entry_path.in_(entry_paths))
            .order_by(SourceRow.entry_path, SourceRow.ordinal)
        )
    )
    for src in source_rows:
        raw = src.direct_path.strip()
        if not raw.startswith("/") or raw in seen_paths:
            continue
        seen_paths.add(raw)
        path_obj = Path(raw)
        root_name = src.storage_root_name or _match_root_name(path_obj, root_paths_sorted)
        candidates.append(
            _CandidatePath(path=path_obj, storage_root_name=root_name, source_label=src.source_id)
        )

    if candidates:
        return tuple(candidates)

    # 兼容仅登记软链接、尚未拆分 sources 的历史或简化数据集。
    link_rows = tuple(
        session.scalars(
            select(LinkRow)
            .where(LinkRow.entry_path.in_(entry_paths))
            .order_by(LinkRow.entry_path, LinkRow.ordinal)
        )
    )
    for link in link_rows:
        raw = (link.observed_target or link.source_path).strip()
        if not raw.startswith("/") or raw in seen_paths:
            continue
        seen_paths.add(raw)
        path_obj = Path(raw)
        root_name = link.storage_root_name or _match_root_name(path_obj, root_paths_sorted)
        candidates.append(
            _CandidatePath(path=path_obj, storage_root_name=root_name, source_label=link.name)
        )

    return tuple(candidates)


def _scan_bounded_child_dirs(
    current: Path,
    *,
    per_dir_limit: int,
    remaining_total: int,
    checkpoint: Callable[[], None],
) -> tuple[list[Path], int, bool]:
    """先经 READDIR 零 stat 收集非隐藏名称并均匀抽选至有界预算，再核验真实子目录，消除万级目录逐项 GETATTR。"""
    budget = min(per_dir_limit, remaining_total)
    if budget <= 0:
        return [], 0, True
    raw_names: list[str] = []
    capped = False
    try:
        with scan_directory(current) as entries:
            for idx, entry in enumerate(entries, start=1):
                if idx % 64 == 0:
                    checkpoint()
                if idx > _MAX_RAW_DIR_NAMES_SCAN:
                    capped = True
                    break
                if not is_staging_dir(entry.name) and not entry.name.startswith(
                    HIDDEN_OR_TRASH_PREFIXES
                ):
                    raw_names.append(entry.name)
    except OSError:
        return [], 0, False

    raw_names.sort()
    if len(raw_names) > budget:
        capped = True
        step = (len(raw_names) - 1) / max(1, budget - 1)
        picked_indices = sorted({round(i * step) for i in range(budget)})
        candidate_names = [raw_names[i] for i in picked_indices]
    else:
        candidate_names = raw_names

    child_dirs: list[Path] = []
    for idx, name in enumerate(candidate_names, start=1):
        if idx % 16 == 0:
            checkpoint()
        child = current / name
        try:
            st = child.lstat()
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode):
            child_dirs.append(child)
    return child_dirs, len(candidate_names), capped


def discover_lerobot_subsets(
    candidate: Path,
    *,
    deep: bool = False,
    checkpoint: Callable[[], None],
) -> SubsetDiscovery:
    """广度优先有界发现容器内的 LeRobot 子集目录，快速模式确认同构超阈值后立即均匀抽样返回。"""
    if is_staging_dir(candidate.name):
        return SubsetDiscovery((), discovered_total=0)
    if candidate.is_symlink() or not candidate.is_dir() or _is_lerobot_dir(candidate):
        return SubsetDiscovery((candidate,), discovered_total=1)

    per_dir_limit = _MAX_ENTRIES_PER_DIR_DEEP if deep else _MAX_ENTRIES_PER_DIR
    total_limit = _MAX_SUBSET_DISCOVER_ENTRIES_DEEP if deep else _MAX_SUBSET_DISCOVER_ENTRIES
    early_stop_found = _HOMOGENEOUS_SUBSET_THRESHOLD + 4
    found: list[Path] = []
    visited = 0
    capped = False
    queue: deque[tuple[Path, int]] = deque([(candidate, 0)])
    while queue:
        current, depth = queue.popleft()
        if depth >= _MAX_SUBSET_DISCOVER_DEPTH:
            continue
        child_dirs, dir_visited, dir_capped = _scan_bounded_child_dirs(
            current,
            per_dir_limit=per_dir_limit,
            remaining_total=max(0, total_limit - visited),
            checkpoint=checkpoint,
        )
        visited += dir_visited
        capped = capped or dir_capped
        for idx, child in enumerate(child_dirs, start=1):
            if idx % 16 == 0:
                checkpoint()
            if _is_lerobot_dir(child):
                found.append(child)
                if not deep and len(found) >= early_stop_found:
                    break
            elif depth + 1 < _MAX_SUBSET_DISCOVER_DEPTH:
                queue.append((child, depth + 1))
        if (not deep and len(found) >= early_stop_found) or visited >= total_limit:
            capped = capped or visited >= total_limit
            break

    if not found:
        return SubsetDiscovery((candidate,), discovered_total=1, discovery_capped=capped and deep)

    found.sort()
    discovered_total = len(found)
    if not deep and discovered_total > _HOMOGENEOUS_SUBSET_THRESHOLD:
        sampled = tuple(
            found[round(i * (discovered_total - 1) / (_HOMOGENEOUS_SUBSET_SAMPLE_COUNT - 1))]
            for i in range(_HOMOGENEOUS_SUBSET_SAMPLE_COUNT)
        )
        return SubsetDiscovery(
            subsets=sampled,
            discovered_total=discovered_total,
            sampled_subsets=True,
            discovery_capped=False,
        )
    return SubsetDiscovery(
        subsets=tuple(found),
        discovered_total=discovered_total,
        sampled_subsets=False,
        discovery_capped=capped and deep,
    )


def _is_lerobot_dir(directory: Path) -> bool:
    """只读判断目录是否包含非软链的 meta/info.json 标志文件（缺失时仅 1 次 lstat）。"""
    meta = directory / "meta"
    try:
        st = (meta / "info.json").lstat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and not meta.is_symlink()


def _sorted_root_configs(roots: tuple[StorageRootConfig, ...]) -> tuple[StorageRootConfig, ...]:
    """按路径深度由深到浅排序，确保最长前缀匹配优先。"""
    return tuple(sorted(roots, key=lambda item: len(item.path.parts), reverse=True))


def _match_root_name(path: Path, root_paths_sorted: tuple[StorageRootConfig, ...]) -> str | None:
    """按词法前缀匹配已登记存储根名。"""
    if not path.is_absolute():
        return None
    for root in root_paths_sorted:
        if path.is_relative_to(root.path):
            return root.name
    return None


def build_arch_check_definition(
    dependencies: ModelRegistryDependencies | None,
) -> JobDefinition:
    """构造 dataset_arch_check 作业定义，Web 侧传 None 仅作提交参数校验。"""
    return JobDefinition(
        type_name=DATASET_ARCH_CHECK_TYPE,
        display_name=DATASET_ARCH_CHECK_NAME,
        parameters_model=DatasetArchCheckParameters,
        recovery_mode=RecoveryMode.RESTART,
        execute=DatasetArchCheckExecutor(dependencies).execute,
        submission_role=Role.MEMBER,
    )


# 仅为明确类型标注保留 Literal 导入引用，确保无未使用导入。
_SUBSET_VERDICTS: tuple[
    Literal["pass", "warn", "fail", "incomplete", "skipped_offline", "error"], ...
] = (
    "pass",
    "warn",
    "fail",
    "incomplete",
    "skipped_offline",
    "error",
)
_ = cast(object, _SUBSET_VERDICTS)

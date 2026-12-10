"""存储根纯只读扫描器与差异归类引擎（领域层，Platform v2 F1）。

职责边界：
- 仅执行只读目录枚举与浅层格式识别（全部经 rdp.infra.fs_readonly 兼容绿联 NAS NFSv3 缓存刷新），
  绝不创建、修改或删除存储根或导航层上的任何文件；
- 严禁导入 rdp.jobs.conversion、pillow、mcap 或 lerobot，保持双分支中性；
- 严格执行三层动态排除（系统/平台保留+在途标记 → 存储根用途与混合根权重目录 → 管理员动态忽略）、
  F3 路径迁移折叠、同构优先容器分组、绝不跨根合库、同根改名匹配与离线根安全保护。
"""

from __future__ import annotations

import difflib
import hashlib
import logging
import os
import posixpath
import re
import stat
import time
from collections import deque
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path, PurePosixPath
from threading import Event, Lock, Thread
from typing import Literal, cast

from sqlalchemy import select
from sqlalchemy.orm import Session

from rdp.infra.config import DEFAULT_STORAGE_ACCESS_TIMEOUT_S
from rdp.infra.diagnostics import ExternalError
from rdp.infra.fs_readonly import scan_directory
from rdp.infra.storage import STORAGE_CHECKPOINT_INTERVAL_S, StorageAccessChecker, StorageRootStatus
from rdp.infra.timeutil import ensure_utc
from rdp.jobs._dataset_profile import find_associated_receipt
from rdp.jobs._download_receipt import read_download_receipt
from rdp.jobs._lerobot_inspect import LeRobotShallowInfo, inspect_lerobot_shallow
from rdp.jobs.datasets.catalog import NON_DATASET_DIRECTORIES
from rdp.jobs.datasets.models import SourceRow
from rdp.jobs.datasets.reading import discover_entries, read_entry
from rdp.jobs.datasets.rescan import RescanDependencies
from rdp.jobs.datasets.types import EntrySnapshot, JsonObject, JsonValue, View
from rdp.jobs.navwrite.errors import nav_input_error
from rdp.jobs.navwrite.policy import REMOVED_DIRNAME
from rdp.jobs.storage_sync.models import (
    ContainerSplitOption,
    DetectedFormatInfo,
    ExistingUpdateCandidate,
    ExistingUpdateKind,
    NewDatasetCandidate,
    PathMigrationCandidate,
    RenameCandidate,
    ScanDiagnosticItem,
    ScannedRootSummary,
    StorageSyncPreviewReport,
    StorageSyncScanParams,
    SuspectedRemovalCandidate,
    UnregisteredNavCandidate,
    build_report_summary,
)
from rdp.models.models import ModelArchitectureRow, ModelWeightRow
from rdp.storage_access.covered import CoveredPathIndex, normalize_storage_path
from rdp.storage_access.exclusion import (
    StorageRootPathMigration,
    list_pending_path_migrations,
    list_scan_ignores,
)
from rdp.storage_access.models import DynamicStorageRoot, StorageRootSnapshot, StorageUsageKind
from rdp.storage_access.provider import StorageRootProvider
from rdp.storage_access.reserved import (
    HIDDEN_OR_TRASH_PREFIXES,
    is_in_progress_marker,
    is_reserved_top_dir,
    is_staging_dir,
)

logger = logging.getLogger(__name__)
_RULE = "STORAGE_SYNC_SCAN"
# 扫描遍历有界预算，防止海量深层子目录耗尽时间或内存。
_MAX_DISCOVERY_DEPTH = 6
_MAX_DISCOVERY_DIRS = 20_000
# 单个顶层目录的独立扫描目录预算：隔离巨型目录树，确保任一目录都无法饿死其余顶层目录；
# 上调至 2000 以完整容纳数百级多子集库（如 224 子集拆分/增量同步），整根仍受 _MAX_DISCOVERY_DIRS 兜底。
_MAX_DIRS_PER_TOP_DIR = 2000
# 未覆盖容器单个分支直接子目录数超过此阈值时启用抽样识别并整库折叠，避免对上万个 UUID/episode 子目录逐一刷 NFS。
_LARGE_CONTAINER_BRANCH_THRESHOLD = 32
# 大容器均匀抽样探测的分支上限：足以确认内部同构格式（如 LeRobot v3.0），同时将单容器探测压在数秒内。
_LARGE_CONTAINER_SAMPLE_COUNT = 6
# 同层子目录与既有源元信息只读检查并发上限：平滑 NFS 网络 RTT，同时控制对 NAS 并发压力。
_SCAN_IO_WORKERS = 6
_MAX_CONTAINER_SUBSET_DEPTH = 3
# 大目录 scandir 遍历每 16 项触发一次检查点与进展脉冲：Linux NFS 关闭 READDIRPLUS 时 d_type=DT_UNKNOWN 会触发逐项 GETATTR，
# 16 项脉冲间隔始终 < 1s（JOB_CHECKPOINT_MAX_S），绝不误触发 10s 单步停滞超时。
_SCANDIR_CHECKPOINT_STEP = 16
# Linux/POSIX 单层目录名最大 255 UTF-8 字节，消歧后缀拼接前必须按字节预算截断以杜绝 ENAMETOOLONG。
_MAX_FILENAME_BYTES = 255
# 同根改名/替换匹配的综合相似度门槛（0.0-1.0）。
_RENAME_MIN_SCORE = 0.45
# 第一层补充系统与平台保留顶层目录名（叠加 storage_access.reserved 常量）。
_EXTRA_RESERVED_TOP_DIRS: frozenset[str] = frozenset(
    {
        "临时",
        "转换输出",
        "@eaDir",
        "lost+found",
        "__pycache__",
        "System Volume Information",
        "$RECYCLE.BIN",
    }
)
# 任意层级均应跳过的常见系统/元数据目录名。
_ANY_DEPTH_RESERVED_DIRS: frozenset[str] = frozenset(
    {"@eaDir", "lost+found", "#recycle", "__pycache__", ".git", ".cache", ".DS_Store"}
)
# 归档格式后缀白名单（不含 .part / .aria2 / .tmp 等在途后缀）。
_ARCHIVE_SUFFIXES: tuple[str, ...] = (".tar", ".tar.gz", ".tgz", ".tar.zst", ".tar.lz4", ".zip")
# AgiBot 原生目录特征子目录集合。
_AGIBOT_NATIVE_MARKERS: frozenset[str] = frozenset(
    {"observations", "proprio_stats", "parameters", "task_info"}
)
# 名称切词正则，用于同根改名相似度评估。
_TOKEN_SPLIT_RE = re.compile(r"[^0-9A-Za-z\u4e00-\u9fff]+")


def _is_valid_utf8(value: str) -> bool:
    """判断路径或文件名是否为合法 UTF-8（不含 surrogateescape 孤立代理码点）。"""
    try:
        value.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _sanitize_utf8(value: str) -> str:
    """将孤立代理码点可逆转义为合法 UTF-8 文本，防止预览报告 JSON 序列化或入库崩溃。"""
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return value.encode("utf-8", "backslashreplace").decode("utf-8")


@dataclass(frozen=True)
class _ExistingDataset:
    """从导航层按任务与按格式入口聚合得到的既有数据集事实视图。"""

    dataset_id: str
    dataset_name: str
    canonical_entry_path: str
    canonical: EntrySnapshot
    format_entry_paths: tuple[str, ...]
    link_targets: tuple[str, ...]
    source_paths: tuple[str, ...]


@dataclass(frozen=True)
class _DiscoveredLeaf:
    """在单个在线存储根下发现的一个未覆盖叶级数据集目录。"""

    root_name: str
    root_path: Path
    rel_path: str
    abs_path: str
    dir_name: str
    detected_format: DetectedFormatInfo


@dataclass
class _ExistingUpdateAccumulator:
    """单个既有数据集在扫描期间累积的增量更新事实。"""

    dataset: _ExistingDataset
    storage_root_name: str
    update_kinds: list[ExistingUpdateKind] = field(default_factory=list)
    added_subsets: list[ContainerSplitOption] = field(default_factory=list)
    missing_links: list[str] = field(default_factory=list)
    surviving_links: list[str] = field(default_factory=list)
    missing_sources: list[str] = field(default_factory=list)
    dead_subtask_source_ids: list[str] = field(default_factory=list)
    source_version_updates: dict[str, str] = field(default_factory=dict)
    repointed_prefixes: dict[str, str] = field(default_factory=dict)
    meta_changes: list[str] = field(default_factory=list)
    detected_format: DetectedFormatInfo | None = None

    def add_kind(self, kind: ExistingUpdateKind) -> None:
        if kind not in self.update_kinds:
            self.update_kinds.append(kind)


@dataclass(frozen=True)
class _DbScanContext:
    """一次性在只读数据库事务内加载的动态根、排除规则、迁移单与已索引元信息。"""

    all_roots: StorageRootSnapshot
    target_roots: tuple[DynamicStorageRoot, ...]
    weight_exclusions: dict[str, frozenset[str]]
    admin_ignores: dict[str, frozenset[str]]
    pending_migrations: tuple[StorageRootPathMigration, ...]
    indexed_source_meta: dict[tuple[str, str], tuple[float | None, str | None]]


@dataclass(frozen=True)
class _RootDiscoveryCtx:
    """单个在线存储根在目录发现阶段的共享上下文，避免在递归与并发辅助间重复透传参数。"""

    root: DynamicStorageRoot
    covered: CoveredPathIndex
    weight_exclusions: frozenset[str]
    admin_ignores: frozenset[str]
    diagnostics: list[ScanDiagnosticItem]
    retry_delays: tuple[float, ...] | None
    checkpoint: Callable[[], None]


@dataclass(frozen=True)
class _SampledBranch:
    """大容器分支经浅层抽样识别得到的同构格式摘要，用于在顶层或分支级折叠为单条候选。"""

    rel_path: str
    abs_path: str
    detected_format: DetectedFormatInfo
    child_count: int


# 进度回调签名：(stage_index, done, total, unit, stage_name)。
ScanProgressCallback = Callable[[int, int, int, str, str], None]


class _RootScanAbandonedError(Exception):
    """单根扫描因停滞超时或调用方取消被主动放弃的控制标记。"""


def _parallel_map[TItem, TResult](
    fn: Callable[[TItem], TResult],
    items: Sequence[TItem],
    *,
    max_workers: int = _SCAN_IO_WORKERS,
    checkpoint: Callable[[], None],
) -> list[TResult]:
    """有界并发映射并以 50ms 粒度轮询检查点；异常或取消时立即取消排队任务且不等待卡死线程。"""
    if not items:
        return []
    checkpoint()
    if len(items) == 1 or max_workers <= 1:
        results: list[TResult] = []
        for item in items:
            checkpoint()
            results.append(fn(item))
        return results

    pool = ThreadPoolExecutor(
        max_workers=min(max_workers, len(items)),
        thread_name_prefix="storage-sync-io",
    )
    completed_cleanly = False
    try:
        futures = [pool.submit(fn, item) for item in items]
        pending = set(futures)
        while pending:
            done, pending = wait(pending, timeout=STORAGE_CHECKPOINT_INTERVAL_S)
            for fut in done:
                exc = fut.exception()
                if exc is not None:
                    raise exc
            checkpoint()
        ordered = [fut.result() for fut in futures]
        completed_cleanly = True
        return ordered
    finally:
        if completed_cleanly:
            pool.shutdown(wait=True)
        else:
            pool.shutdown(wait=False, cancel_futures=True)


def _run_root_with_stall_monitor[TResult](
    root_name: str,
    *,
    timeout_s: float,
    checkpoint: Callable[[], None],
    on_progress: ScanProgressCallback | None,
    action: Callable[[Callable[[], None], ScanProgressCallback | None], TResult],
) -> TResult | None:
    """在守护线程中执行单根 I/O 阶段并按单次进展脉冲监控停滞超时，避免半途卡死的 NFS 永久挂死作业。"""
    completed = Event()
    abandoned = Event()
    progress_lock = Lock()
    progress_queue: deque[tuple[int, int, int, str, str]] = deque()
    last_pulse = time.monotonic()
    outcome: list[TResult | Exception] = []

    def pulse_checkpoint() -> None:
        nonlocal last_pulse
        if abandoned.is_set():
            raise _RootScanAbandonedError
        last_pulse = time.monotonic()

    def buffered_progress(
        stage_index: int, done: int, total: int, unit: str, stage_name: str
    ) -> None:
        nonlocal last_pulse
        if abandoned.is_set():
            raise _RootScanAbandonedError
        last_pulse = time.monotonic()
        if on_progress is not None:
            with progress_lock:
                progress_queue.append((stage_index, done, total, unit, stage_name))

    def drain_progress() -> None:
        if on_progress is None:
            return
        while True:
            with progress_lock:
                if not progress_queue:
                    return
                item = progress_queue.popleft()
            on_progress(*item)

    def worker() -> None:
        try:
            res = action(pulse_checkpoint, buffered_progress if on_progress is not None else None)
            if not abandoned.is_set():
                outcome.append(res)
        except _RootScanAbandonedError:
            return
        except Exception as error:
            outcome.append(error)
        finally:
            completed.set()

    Thread(
        target=copy_context().run,
        args=(worker,),
        daemon=True,
        name=f"storage-sync-{root_name}",
    ).start()
    try:
        while not completed.wait(STORAGE_CHECKPOINT_INTERVAL_S):
            drain_progress()
            checkpoint()
            if time.monotonic() - last_pulse >= timeout_s:
                abandoned.set()
                logger.warning(
                    "存储根扫描停滞超时，降级按离线跳过 storage_root=%s timeout_s=%s",
                    root_name,
                    timeout_s,
                )
                return None
        checkpoint()
    finally:
        abandoned.set()

    if not outcome:
        return None
    first = outcome[0]
    if isinstance(first, Exception):
        raise first
    drain_progress()
    return first


def scan_storage_roots(
    dependencies: RescanDependencies,
    params: StorageSyncScanParams,
    *,
    scan_job_id: int,
    now: datetime,
    checkpoint: Callable[[], None],
    retry_delays: tuple[float, ...] | None = None,
    on_progress: ScanProgressCallback | None = None,
) -> StorageSyncPreviewReport:
    """执行只读存储根扫描并与导航层比对，产出 6 组结构化预览报告。

    Args:
        dependencies: Worker 只读扫描依赖（数据库引擎、导航根、挂载/访问检查器）。
        params: 可选限定存储根名称集合的扫描参数。
        scan_job_id: 本次扫描作业正编号。
        now: 注入的 aware UTC 时刻。
        checkpoint: 取消与停止检查点，在根/目录遍历边界触发。
        retry_delays: 可选 NFSv3 退避重试序列覆盖；None 时沿用 fs_readonly 默认 5 档重试。
        on_progress: 可选实时进度回调，在核对既有数据集及每完成一个顶层目录时触发。

    Returns:
        冻结的 StorageSyncPreviewReport，绝不修改任何磁盘或数据库状态。
    """
    checkpoint()
    utc_now = ensure_utc(now)
    db_ctx = _load_db_context(dependencies, params)
    diagnostics: list[ScanDiagnosticItem] = []

    if on_progress is not None:
        on_progress(1, 0, 1, "阶段", "核对存储根在线状态与既有导航层数据集")

    scanned_roots, online_roots, offline_root_names = _probe_target_roots(
        dependencies, db_ctx, diagnostics, checkpoint=checkpoint
    )
    existing_datasets, base_covered = _load_navigation_datasets(dependencies.nav_root, checkpoint)

    # 第一步：先执行 F3 路径迁移折叠，把待迁移目标路径记入有效覆盖集，避免误报“删除+新增”。
    path_migrations, migrated_links, migrated_covered_pairs = _fold_path_migrations(
        existing_datasets,
        db_ctx.pending_migrations,
        online_roots,
        retry_delays=retry_delays,
        checkpoint=checkpoint,
    )
    effective_covered = _merge_covered(base_covered, migrated_covered_pairs)

    # 第二步：检查既有数据集在在线根上的存活、缺失、容器新增子集与元信息变化。
    inspection = _ExistingInspectionState(diagnostics=diagnostics, on_progress=on_progress)
    _inspect_existing_datasets(
        existing_datasets,
        db_ctx=db_ctx,
        online_roots=online_roots,
        migrated_links=migrated_links,
        state=inspection,
        retry_delays=retry_delays,
        checkpoint=checkpoint,
    )
    updates_by_id = inspection.updates_by_id
    disappeared_by_root = inspection.disappeared_by_root
    multi_root_removals = inspection.multi_root_removals

    # 第三步：先枚举全部在线根的顶层目录总数，再逐根按顶层隔离扫描（带单次 I/O 停滞保护），绝不跨根归并。
    access_timeout_s = (
        dependencies.storage.options.access_timeout_s
        if dependencies.storage is not None
        else DEFAULT_STORAGE_ACCESS_TIMEOUT_S
    )
    existing_names = {ds.dataset_name for ds in existing_datasets}
    stage2_env = _Stage2RootScanEnv(
        scanned_roots=scanned_roots,
        online_roots=online_roots,
        offline_root_names=offline_root_names,
        path_migrations=path_migrations,
        inspection=inspection,
        retry_delays=retry_delays,
        timeout_s=access_timeout_s,
        checkpoint=checkpoint,
    )
    top_dirs_by_root = _list_online_root_top_dirs(stage2_env)
    total_top_dirs = sum(len(names) for names in top_dirs_by_root.values())
    done_top_dirs = 0
    if on_progress is not None:
        on_progress(
            2,
            0,
            max(1, total_top_dirs),
            "顶层目录",
            f"开始扫描 {len(online_roots)} 个在线存储根（共 {total_top_dirs} 个顶层目录）",
        )

    raw_new_by_root: dict[str, list[NewDatasetCandidate]] = {}
    for root in tuple(online_roots.values()):
        checkpoint()
        top_names = top_dirs_by_root.get(root.name, [])
        scanned_one = _scan_single_root(
            root,
            stage2_env,
            top_names=top_names,
            covered=effective_covered,
            db_ctx=db_ctx,
            existing_datasets=existing_datasets,
            progress_range=(done_top_dirs, max(1, total_top_dirs)),
            on_progress=on_progress,
        )
        done_top_dirs += len(top_names)
        if scanned_one is None:
            _degrade_stalled_root(root, stage2_env)
            continue
        grouped, local_diags, attributed = scanned_one
        diagnostics.extend(local_diags)
        for ds, split_opt in attributed:
            acc = _get_update_acc(updates_by_id, ds, root.name)
            acc.add_kind("new_subsets")
            acc.added_subsets.append(split_opt)
        raw_new_by_root[root.name] = grouped

    # 第四步：同存储根内将确认消失的数据集与未覆盖新候选做改名/替换匹配。
    renames: list[RenameCandidate] = []
    removals: list[SuspectedRemovalCandidate] = list(multi_root_removals)
    unmatched_new: list[NewDatasetCandidate] = []
    for root_name in sorted(online_roots):
        root_renames, root_removals, root_new = _match_same_root_renames(
            root_name,
            disappeared_by_root.get(root_name, []),
            raw_new_by_root.get(root_name, []),
        )
        renames.extend(root_renames)
        removals.extend(root_removals)
        unmatched_new.extend(root_new)

    # 第五步：对跨根同名或与既有导航重名的新候选自动按存储根后缀去重命名（独立变体）。
    final_new = _disambiguate_new_names(unmatched_new, existing_names)
    final_updates = _finalize_existing_updates(updates_by_id)

    scanned_tuple = tuple(scanned_roots)
    new_tuple = tuple(sorted(final_new, key=lambda item: (item.storage_root_name, item.rel_path)))
    rename_tuple = tuple(
        sorted(renames, key=lambda item: (item.storage_root_name, item.dataset_id))
    )
    update_tuple = tuple(sorted(final_updates, key=lambda item: item.dataset_id))
    removal_tuple = tuple(sorted(removals, key=lambda item: item.dataset_id))
    migration_tuple = tuple(
        sorted(path_migrations, key=lambda item: (item.storage_root_name, item.dataset_id))
    )
    unregistered_nav_tuple = _scan_unregistered_nav_entries(dependencies.nav_root)
    diag_tuple = tuple(
        sorted(
            diagnostics,
            key=lambda item: (item.category, item.storage_root_name, item.rel_path or ""),
        )
    )
    summary = build_report_summary(
        scanned_roots=scanned_tuple,
        new_datasets=new_tuple,
        renames_or_replacements=rename_tuple,
        existing_updates=update_tuple,
        suspected_removals=removal_tuple,
        path_migrations=migration_tuple,
        diagnostics=diag_tuple,
    )
    return StorageSyncPreviewReport(
        scan_job_id=scan_job_id,
        nav_root=str(dependencies.nav_root),
        created_at=utc_now,
        scanned_roots=scanned_tuple,
        offline_roots=tuple(sorted(offline_root_names)),
        new_datasets=new_tuple,
        renames_or_replacements=rename_tuple,
        existing_updates=update_tuple,
        suspected_removals=removal_tuple,
        path_migrations=migration_tuple,
        unregistered_nav_entries=unregistered_nav_tuple or None,
        diagnostics=diag_tuple,
        summary=summary,
    )


def _scan_unregistered_nav_entries(nav_root: Path) -> tuple[UnregisteredNavCandidate, ...]:
    """只读枚举导航层顶层未登记条目（TOP_LEVEL_UNREGISTERED），供管理员显式勾选归档至 已移除/。"""
    registered = {"按任务", "按格式"} | NON_DATASET_DIRECTORIES
    candidates: list[UnregisteredNavCandidate] = []
    try:
        entries = sorted(child.name for child in nav_root.iterdir())
    except OSError:
        return ()
    for name in entries:
        if name in registered or (
            name.startswith(".") and ".rdp-" in name and name.endswith(".tmp")
        ):
            continue
        try:
            mode = (nav_root / name).lstat().st_mode
        except OSError:
            continue
        if stat.S_ISLNK(mode):
            kind: Literal["directory", "symlink", "file"] = "symlink"
        elif stat.S_ISDIR(mode):
            kind = "directory"
        elif stat.S_ISREG(mode):
            kind = "file"
        else:
            continue
        candidates.append(
            UnregisteredNavCandidate(
                item_id=_make_id("unreg_nav", name),
                entry_name=name,
                entry_kind=kind,
                removed_target_path=f"{REMOVED_DIRNAME}/unregistered_{name}",
                default_selected=False,
            )
        )
    return tuple(candidates)


def _load_db_context(
    dependencies: RescanDependencies, params: StorageSyncScanParams
) -> _DbScanContext:
    """在单次只读数据库事务中读取动态存储根、混合根权重路径、管理员忽略项与挂起迁移单。"""
    from rdp.infra.db.connection import session_scope

    provider = StorageRootProvider(dependencies.engine, fallback_roots=dependencies.roots)
    with session_scope(dependencies.engine, read_only=True) as session:
        all_roots = provider.snapshot(session)
        if params.root_names is not None:
            selected: list[DynamicStorageRoot] = []
            for name in params.root_names:
                found = all_roots.get(name)
                if found is None:
                    raise nav_input_error(
                        _RULE,
                        f"指定的存储根未登记：{name}",
                        objects=(("storage_root", name),),
                    )
                selected.append(found)
            target_roots = tuple(selected)
        else:
            target_roots = all_roots.roots

        mixed_names = frozenset(
            root.name for root in target_roots if root.usage_kind is StorageUsageKind.MIXED
        )
        weight_exclusions = _load_mixed_weight_exclusions(session, mixed_names)
        admin_ignores = _load_admin_ignores(session)
        pending_migrations = list_pending_path_migrations(session)
        indexed_source_meta = _load_indexed_source_meta(session)

    return _DbScanContext(
        all_roots=all_roots,
        target_roots=target_roots,
        weight_exclusions=weight_exclusions,
        admin_ignores=admin_ignores,
        pending_migrations=pending_migrations,
        indexed_source_meta=indexed_source_meta,
    )


def _load_mixed_weight_exclusions(
    session: Session, mixed_root_names: frozenset[str]
) -> dict[str, frozenset[str]]:
    """查询混合用途根上已登记的模型架构基础目录与权重目录，作为第 2 层动态排除集合。"""
    if not mixed_root_names:
        return {}
    buckets: dict[str, set[str]] = {name: set() for name in mixed_root_names}

    arch_rows = session.execute(
        select(
            ModelArchitectureRow.storage_root_name,
            ModelArchitectureRow.base_rel_dir,
            ModelArchitectureRow.weights_rel_dir,
        ).where(ModelArchitectureRow.storage_root_name.in_(mixed_root_names))
    ).all()
    for root_name, base_rel, weights_rel in arch_rows:
        if not isinstance(root_name, str) or root_name not in buckets:
            continue
        norm_base = _clean_rel_dir(base_rel)
        norm_weights = _clean_rel_dir(weights_rel)
        if norm_base:
            buckets[root_name].add(norm_base)
        if norm_weights:
            buckets[root_name].add(norm_weights)
            if norm_base and not norm_weights.startswith(norm_base + "/"):
                buckets[root_name].add(f"{norm_base}/{norm_weights}")

    weight_rows = session.execute(
        select(
            ModelWeightRow.storage_root_name,
            ModelWeightRow.base_rel_dir,
            ModelWeightRow.storage_rel_path,
        ).where(ModelWeightRow.storage_root_name.in_(mixed_root_names))
    ).all()
    for root_name, base_rel, rel_path in weight_rows:
        if root_name not in buckets:
            continue
        norm_base = _clean_rel_dir(base_rel)
        norm_sub = _clean_rel_dir(rel_path)
        if norm_base:
            buckets[root_name].add(norm_base)
            if norm_sub:
                buckets[root_name].add(f"{norm_base}/{norm_sub}")
        elif norm_sub:
            buckets[root_name].add(norm_sub)

    return {name: frozenset(paths) for name, paths in buckets.items() if paths}


def _load_admin_ignores(session: Session) -> dict[str, frozenset[str]]:
    """按存储根聚合管理员维护的扫描忽略相对路径（第 3 层动态排除）。"""
    buckets: dict[str, set[str]] = {}
    for item in list_scan_ignores(session):
        norm = _clean_rel_dir(item.rel_path)
        if norm:
            buckets.setdefault(item.storage_root_name, set()).add(norm)
    return {name: frozenset(paths) for name, paths in buckets.items()}


def _load_indexed_source_meta(
    session: Session,
) -> dict[tuple[str, str], tuple[float | None, str | None]]:
    """加载已索引数据块的 (entry_path, direct_path) -> (fps, codebase_version) 基线用于变更比对。"""
    result: dict[tuple[str, str], tuple[float | None, str | None]] = {}
    rows = session.execute(
        select(
            SourceRow.entry_path,
            SourceRow.direct_path,
            SourceRow.fps,
            SourceRow.codebase_version,
        )
    ).all()
    for entry_path, direct_path, fps, codebase_version in rows:
        if fps is not None or codebase_version is not None:
            result[(entry_path, normalize_storage_path(direct_path))] = (fps, codebase_version)
    return result


def _probe_target_roots(
    dependencies: RescanDependencies,
    db_ctx: _DbScanContext,
    diagnostics: list[ScanDiagnosticItem],
    *,
    checkpoint: Callable[[], None],
) -> tuple[list[ScannedRootSummary], dict[str, DynamicStorageRoot], list[str]]:
    """按用途筛选并核对目标存储根在线状态；model_weights 跳过，离线根记入诊断且绝不判删。"""
    scanned: list[ScannedRootSummary] = []
    online_roots: dict[str, DynamicStorageRoot] = {}
    offline_names: list[str] = []

    checker = _snapshot_checker(dependencies.storage, db_ctx.all_roots)
    for root in db_ctx.target_roots:
        checkpoint()
        if root.usage_kind is StorageUsageKind.MODEL_WEIGHTS:
            reason = "存储根用途为模型权重（model_weights），跳过数据集扫描"
            scanned.append(
                ScannedRootSummary(
                    name=root.name,
                    path=str(root.path),
                    usage_kind=root.usage_kind.value,
                    online=True,
                    skipped=True,
                    skip_reason=reason,
                )
            )
            diagnostics.append(
                ScanDiagnosticItem(
                    category="skipped_root",
                    storage_root_name=root.name,
                    abs_path=str(root.path),
                    layer="root_usage_policy",
                    reason=reason,
                )
            )
            continue

        status = _check_root_online(root, checker, checkpoint=checkpoint)
        if not status.online:
            offline_reason = status.reason.value if status.reason is not None else "not_mounted"
            offline_names.append(root.name)
            scanned.append(
                ScannedRootSummary(
                    name=root.name,
                    path=str(root.path),
                    usage_kind=root.usage_kind.value,
                    online=False,
                    offline_reason=offline_reason,
                )
            )
            diagnostics.append(
                ScanDiagnosticItem(
                    category="offline_root",
                    storage_root_name=root.name,
                    abs_path=str(root.path),
                    layer="storage_probe",
                    reason=f"存储根当前离线或访问超时（{offline_reason}），已跳过扫描且不产生移除建议",
                    detail=offline_reason,
                )
            )
            continue

        scanned.append(
            ScannedRootSummary(
                name=root.name,
                path=str(root.path),
                usage_kind=root.usage_kind.value,
                online=True,
            )
        )
        online_roots[root.name] = root
    return scanned, online_roots, offline_names


def _snapshot_checker(
    checker: StorageAccessChecker | None, all_roots: StorageRootSnapshot
) -> StorageAccessChecker | None:
    """将动态存储根快照绑定到挂载检查器，保证本次扫描全程使用同一份根清单。"""
    if checker is None:
        return None
    config_roots = all_roots.to_config_roots()
    snapshot_mounts = replace(checker.mounts, roots=config_roots, roots_provider=None)
    return replace(checker, mounts=snapshot_mounts, roots_provider=None)


def _check_root_online(
    root: DynamicStorageRoot,
    checker: StorageAccessChecker | None,
    *,
    checkpoint: Callable[[], None],
) -> StorageRootStatus:
    """检查单个存储根是否在线可读；挂载探测异常转为离线状态而不中断其他健康根扫描。"""
    from datetime import UTC

    from rdp.infra.storage import OfflineReason

    if checker is not None:
        try:
            return checker.check(root.name, checkpoint=checkpoint)
        except ExternalError:
            return StorageRootStatus(
                root.name,
                root.path,
                root.writable,
                False,
                OfflineReason.NOT_MOUNTED,
                datetime.now(UTC),
            )
    try:
        is_dir = root.path.is_dir()
    except OSError:
        is_dir = False
    return StorageRootStatus(
        root.name,
        root.path,
        root.writable,
        is_dir,
        None if is_dir else OfflineReason.NOT_MOUNTED,
        datetime.now(UTC),
    )


def _load_navigation_datasets(
    nav_root: Path, checkpoint: Callable[[], None]
) -> tuple[tuple[_ExistingDataset, ...], CoveredPathIndex]:
    """直接读取导航层作为数据集唯一事实来源，构造既有数据集视图与已覆盖路径索引。"""
    catalog = discover_entries(nav_root)
    by_id: dict[str, list[EntrySnapshot]] = {}
    covered_pairs: list[tuple[str, str | None]] = []

    for location in catalog.entries:
        checkpoint()
        try:
            snap = read_entry(nav_root, location, checkpoint=checkpoint)
        except ExternalError:
            continue
        ds_id = snap.dataset_id
        for link in snap.links:
            if link.source_path.startswith("/"):
                covered_pairs.append((link.source_path, ds_id))
        for _name, observed_target in snap.observed_links:
            if observed_target is not None and observed_target.startswith("/"):
                covered_pairs.append((observed_target, ds_id))
        for source in snap.sources:
            if source.direct_path.startswith("/"):
                covered_pairs.append((source.direct_path, ds_id))
        if ds_id is not None:
            by_id.setdefault(ds_id, []).append(snap)

    datasets: list[_ExistingDataset] = []
    for ds_id, entries in sorted(by_id.items()):
        task_entries = [item for item in entries if item.location.view is View.TASK]
        if len(task_entries) != 1:
            continue
        canonical = task_entries[0]
        fmt_paths = tuple(
            sorted(str(item.location.path) for item in entries if item.location.view is View.FORMAT)
        )
        link_targets = tuple(
            dict.fromkeys(
                normalize_storage_path(link.source_path)
                for link in canonical.links
                if normalize_storage_path(link.source_path)
            )
        )
        source_paths = tuple(
            dict.fromkeys(
                normalize_storage_path(source.direct_path)
                for source in canonical.sources
                if normalize_storage_path(source.direct_path)
            )
        )
        datasets.append(
            _ExistingDataset(
                dataset_id=ds_id,
                dataset_name=canonical.location.dataset_name,
                canonical_entry_path=str(canonical.location.path),
                canonical=canonical,
                format_entry_paths=fmt_paths,
                link_targets=link_targets,
                source_paths=source_paths,
            )
        )
    return tuple(datasets), CoveredPathIndex.from_pairs(covered_pairs)


def _fold_path_migrations(
    datasets: Sequence[_ExistingDataset],
    pending_migrations: Sequence[StorageRootPathMigration],
    online_roots: dict[str, DynamicStorageRoot],
    *,
    retry_delays: tuple[float, ...] | None,
    checkpoint: Callable[[], None],
) -> tuple[
    list[PathMigrationCandidate],
    set[tuple[str, str]],
    list[tuple[str, str | None]],
]:
    """将挂起路径迁移单下新位置已存在的既有数据集直接折叠为改指向候选。"""
    del retry_delays
    candidates: list[PathMigrationCandidate] = []
    migrated_links: set[tuple[str, str]] = set()
    extra_covered: list[tuple[str, str | None]] = []

    for migration in pending_migrations:
        if migration.storage_root_name not in online_roots:
            continue
        old_prefix = normalize_storage_path(migration.old_path)
        new_prefix = normalize_storage_path(migration.new_path)
        if not old_prefix or not new_prefix:
            continue
        for dataset in datasets:
            checkpoint()
            matched_old: list[str] = []
            mapped_new: list[str] = []
            for target in dataset.link_targets:
                if _is_path_under(target, old_prefix):
                    rel_suffix = target[len(old_prefix) :]
                    new_target = normalize_storage_path(new_prefix + rel_suffix)
                    matched_old.append(target)
                    mapped_new.append(new_target)
            if not matched_old:
                continue
            # 只有所有待迁移链接在新根路径下均真实存在时才折叠为改指向，避免误掩盖真实丢失。
            if not all(_path_exists_readonly(Path(path))[0] for path in mapped_new):
                continue
            item_id = _make_id(
                "migration", f"{migration.migration_id}:{dataset.dataset_id}:{old_prefix}"
            )
            candidates.append(
                PathMigrationCandidate(
                    item_id=item_id,
                    migration_id=migration.migration_id,
                    dataset_id=dataset.dataset_id,
                    dataset_name=dataset.dataset_name,
                    canonical_entry_path=dataset.canonical_entry_path,
                    storage_root_name=migration.storage_root_name,
                    old_root_path=old_prefix,
                    new_root_path=new_prefix,
                    old_paths=tuple(matched_old),
                    new_paths=tuple(mapped_new),
                    default_selected=True,
                    summary=(
                        f"存储根「{migration.storage_root_name}」路径已迁移，"
                        f"共 {len(matched_old)} 条链接将从旧路径改指向新路径"
                    ),
                    expected_link_targets=tuple(sorted(dataset.link_targets)),
                )
            )
            for old_p, new_p in zip(matched_old, mapped_new, strict=True):
                migrated_links.add((dataset.dataset_id, old_p))
                extra_covered.append((new_p, dataset.dataset_id))
            # 同时把旧路径下 sources[] 对应的新位置也纳入有效覆盖，防止子集被重复报新增。
            for src_path in dataset.source_paths:
                if _is_path_under(src_path, old_prefix):
                    new_src = normalize_storage_path(new_prefix + src_path[len(old_prefix) :])
                    if new_src:
                        extra_covered.append((new_src, dataset.dataset_id))
    return candidates, migrated_links, extra_covered


def _merge_covered(
    base: CoveredPathIndex, extra: Sequence[tuple[str, str | None]]
) -> CoveredPathIndex:
    """将路径迁移折叠后的新位置并入已覆盖路径索引。"""
    if not extra:
        return base
    pairs: list[tuple[str, str | None]] = []
    for path in base.paths:
        owners = base.covering_dataset_ids(path)
        if owners:
            for owner in owners:
                pairs.append((path, owner))
        else:
            pairs.append((path, None))
    pairs.extend(extra)
    return CoveredPathIndex.from_pairs(pairs)


@dataclass
class _ExistingInspectionState:
    """既有数据集巡检期间的可变累积容器，避免向巡检函数传递过多散落输出参数。"""

    diagnostics: list[ScanDiagnosticItem]
    on_progress: ScanProgressCallback | None = None
    updates_by_id: dict[str, _ExistingUpdateAccumulator] = field(default_factory=dict)
    disappeared_by_root: dict[str, list[_ExistingDataset]] = field(default_factory=dict)
    multi_root_removals: list[SuspectedRemovalCandidate] = field(default_factory=list)


def _inspect_existing_datasets(
    datasets: Sequence[_ExistingDataset],
    *,
    db_ctx: _DbScanContext,
    online_roots: dict[str, DynamicStorageRoot],
    migrated_links: set[tuple[str, str]],
    state: _ExistingInspectionState,
    retry_delays: tuple[float, ...] | None,
    checkpoint: Callable[[], None],
) -> None:
    """核对既有数据集的存活、部分缺失、容器新增子集与元信息变化，并按数据集逐条上报阶段 1 进度。"""
    total = max(1, len(datasets))
    if state.on_progress is not None:
        state.on_progress(1, 0, total, "数据集", f"核对既有导航层数据集（0/{len(datasets)}）")
    for idx, dataset in enumerate(datasets, start=1):
        checkpoint()
        _inspect_single_existing_dataset(
            dataset,
            db_ctx=db_ctx,
            online_roots=online_roots,
            migrated_links=migrated_links,
            state=state,
            retry_delays=retry_delays,
            checkpoint=checkpoint,
        )
        if state.on_progress is not None:
            state.on_progress(
                1,
                idx,
                total,
                "数据集",
                f"核对既有导航层数据集（{idx}/{len(datasets)}）：{dataset.dataset_name}",
            )


def _inspect_single_existing_dataset(
    dataset: _ExistingDataset,
    *,
    db_ctx: _DbScanContext,
    online_roots: dict[str, DynamicStorageRoot],
    migrated_links: set[tuple[str, str]],
    state: _ExistingInspectionState,
    retry_delays: tuple[float, ...] | None,
    checkpoint: Callable[[], None],
) -> None:
    """核对单个既有数据集在在线根上的存活、缺失、容器新增子集与元信息变化；离线根绝不产生移除项。"""
    if not dataset.link_targets:
        return
    updates_by_id = state.updates_by_id
    disappeared_by_root = state.disappeared_by_root
    multi_root_removals = state.multi_root_removals
    diagnostics = state.diagnostics
    present_targets: list[tuple[str, DynamicStorageRoot]] = []
    missing_targets: list[tuple[str, DynamicStorageRoot]] = []
    unverified_targets: list[str] = []
    migrated_count = 0

    for target in dataset.link_targets:
        if (dataset.dataset_id, target) in migrated_links:
            migrated_count += 1
            continue
        matched_root = db_ctx.all_roots.match_path(target)
        if matched_root is None or matched_root.name not in online_roots:
            unverified_targets.append(target)
            continue
        exists, perm_err = _path_exists_readonly(Path(target))
        if perm_err is not None:
            # 遇到 EACCES 记权限诊断并视为存活，严禁把无权限目录误判为磁盘删除。
            present_targets.append((target, matched_root))
            diagnostics.append(
                ScanDiagnosticItem(
                    category="permission_denied",
                    storage_root_name=matched_root.name,
                    rel_path=_relative_posix(matched_root.path, Path(target)),
                    abs_path=target,
                    layer="format_inspect",
                    reason=f"访问既有数据集路径权限不足：{perm_err}",
                    detail=perm_err,
                )
            )
        elif exists:
            present_targets.append((target, matched_root))
        else:
            missing_targets.append((target, matched_root))

    # 全部链接均位于在线扫描根且确认不存在：进入同根改名匹配或疑似整库移除。
    if missing_targets and not present_targets and not unverified_targets and not migrated_count:
        distinct_roots = sorted({root.name for _, root in missing_targets})
        if len(distinct_roots) == 1:
            disappeared_by_root.setdefault(distinct_roots[0], []).append(dataset)
        else:
            multi_root_removals.append(_build_removal_candidate(dataset, distinct_roots))
        return

    # 部分链接丢失但仍有存活/离线/迁移链接：计入既有数据集增量更新。
    if missing_targets:
        root_name = missing_targets[0][1].name
        acc = _get_update_acc(updates_by_id, dataset, root_name)
        acc.add_kind("partial_missing")
        for target, _ in missing_targets:
            acc.missing_links.append(target)
        for target, _ in present_targets:
            acc.surviving_links.append(target)
        acc.surviving_links.extend(unverified_targets)

    # 对存活的在线链接检测容器内新增子集。
    if present_targets:
        _check_existing_subsets_and_meta(
            dataset,
            present_targets,
            db_ctx=db_ctx,
            updates_by_id=updates_by_id,
            diagnostics=diagnostics,
            retry_delays=retry_delays,
            checkpoint=checkpoint,
        )

    # 统一核对在线扫描根上的细粒度数据块存活、精确路径版本变更、残留失效子任务引用及未传播的改名前缀。
    _check_existing_sources_meta(
        dataset,
        online_root_names=set(online_roots),
        missing_link_targets={normalize_storage_path(t) for t, _ in missing_targets},
        db_ctx=db_ctx,
        updates_by_id=updates_by_id,
        checkpoint=checkpoint,
    )


def _check_existing_subsets_and_meta(
    dataset: _ExistingDataset,
    present_targets: Sequence[tuple[str, DynamicStorageRoot]],
    *,
    db_ctx: _DbScanContext,
    updates_by_id: dict[str, _ExistingUpdateAccumulator],
    diagnostics: list[ScanDiagnosticItem],
    retry_delays: tuple[float, ...] | None,
    checkpoint: Callable[[], None],
) -> None:
    """检查已有容器下是否新增同构子集，以及 LeRobot 元信息（版本/fps）是否发生变更。"""
    covered_sources = CoveredPathIndex.from_pairs(
        (path, dataset.dataset_id) for path in dataset.source_paths
    )
    for target, root in present_targets:
        checkpoint()
        # 已被既有 sources[] 整目录覆盖的叶集或折叠大容器无需在后续扫描中再次枚举内部子目录。
        if covered_sources.is_covered(target):
            continue
        target_path = Path(target)
        if target_path.is_symlink() or not target_path.exists() or not target_path.is_dir():
            continue
        direct_kind, _direct_fmt, direct_child_dirs = _classify_directory(
            target_path,
            root=root,
            diagnostics=diagnostics,
            retry_delays=retry_delays,
            emit_diagnostics=False,
            checkpoint=checkpoint,
        )
        if direct_kind == "container_candidate":
            container_ctx = _RootDiscoveryCtx(
                root=root,
                covered=covered_sources,
                weight_exclusions=db_ctx.weight_exclusions.get(root.name, frozenset()),
                admin_ignores=db_ctx.admin_ignores.get(root.name, frozenset()),
                diagnostics=diagnostics,
                retry_delays=retry_delays,
                checkpoint=checkpoint,
            )
            sub_leaves = _scan_container_children(
                target_path,
                container_ctx,
                initial_children=direct_child_dirs,
            )
            new_subs = [
                leaf
                for leaf in sub_leaves
                if not covered_sources.is_covered(leaf.abs_path)
                and leaf.abs_path not in dataset.link_targets
            ]
            if new_subs:
                acc = _get_update_acc(updates_by_id, dataset, root.name)
                acc.add_kind("new_subsets")
                for leaf in new_subs:
                    acc.added_subsets.append(_leaf_to_split_option(leaf))


def _collect_pending_online_sources(
    dataset: _ExistingDataset,
    *,
    online_root_names: set[str],
    missing_link_targets: set[str],
    migrated_prefixes: tuple[str, ...],
    db_ctx: _DbScanContext,
) -> list[tuple[str, str | None, str | None, DynamicStorageRoot]]:
    """收集位于在线扫描根且未被缺失链接或待执行迁移覆盖的去重数据块列表。"""
    pending: list[tuple[str, str | None, str | None, DynamicStorageRoot]] = []
    seen_direct: set[str] = set()
    for source in dataset.canonical.sources:
        norm_direct = normalize_storage_path(source.direct_path)
        if not norm_direct or norm_direct in seen_direct:
            continue
        if any(_is_path_under(norm_direct, m) for m in missing_link_targets):
            continue
        if any(_is_path_under(norm_direct, mp) for mp in migrated_prefixes):
            continue
        matched_root = db_ctx.all_roots.match_path(norm_direct)
        if matched_root is None or matched_root.name not in online_root_names:
            continue
        seen_direct.add(norm_direct)
        pending.append((norm_direct, source.format, source.version, matched_root))
    return pending


def _probe_single_existing_source(
    item: tuple[str, str | None, str | None, DynamicStorageRoot],
) -> tuple[str, str | None, DynamicStorageRoot, LeRobotShallowInfo | None, bool]:
    """探测单条既有数据块在盘状态与 LeRobot 元信息；返回末尾布尔值表示确认缺失。"""
    norm_direct, fmt, recorded_ver, matched_root = item
    src_path = Path(norm_direct)
    exists, perm_err = _path_exists_readonly(src_path)
    if perm_err is not None:
        return norm_direct, recorded_ver, matched_root, None, False
    if not exists:
        return norm_direct, recorded_ver, matched_root, None, True
    if src_path.is_symlink() or not src_path.is_dir():
        return norm_direct, recorded_ver, matched_root, None, False
    if fmt != "lerobot" and not (src_path / "meta" / "info.json").is_file():
        return norm_direct, recorded_ver, matched_root, None, False
    shallow = inspect_lerobot_shallow(src_path)
    if shallow.permission_error is not None or not shallow.is_complete:
        return norm_direct, recorded_ver, matched_root, None, False
    return norm_direct, recorded_ver, matched_root, shallow, False


def _check_existing_sources_meta(
    dataset: _ExistingDataset,
    *,
    online_root_names: set[str],
    missing_link_targets: set[str],
    db_ctx: _DbScanContext,
    updates_by_id: dict[str, _ExistingUpdateAccumulator],
    checkpoint: Callable[[], None],
) -> None:
    """并发核对既有数据集在线 sources[] 的缺失/版本变更，并检测残留失效子任务与未传播的改名引用。"""
    if not online_root_names:
        return
    migrated_prefixes = tuple(
        normalize_storage_path(mig.old_path)
        for mig in db_ctx.pending_migrations
        if mig.storage_root_name in online_root_names
    )
    pending_sources = _collect_pending_online_sources(
        dataset,
        online_root_names=online_root_names,
        missing_link_targets=missing_link_targets,
        migrated_prefixes=migrated_prefixes,
        db_ctx=db_ctx,
    )
    missing_direct_set: set[str] = set()
    if pending_sources:
        probed = _parallel_map(
            _probe_single_existing_source,
            pending_sources,
            max_workers=_SCAN_IO_WORKERS,
            checkpoint=checkpoint,
        )
        for norm_direct, recorded_ver, matched_root, shallow, is_missing in probed:
            if is_missing:
                missing_direct_set.add(norm_direct)
                acc = _get_update_acc(updates_by_id, dataset, matched_root.name)
                acc.add_kind("partial_missing")
                acc.missing_sources.append(norm_direct)
                continue
            if shallow is None:
                continue
            changes = _compare_source_meta(
                dataset.canonical_entry_path,
                norm_direct,
                recorded_ver,
                shallow,
                db_ctx.indexed_source_meta,
            )
            if changes:
                acc = _get_update_acc(updates_by_id, dataset, matched_root.name)
                acc.add_kind("meta_changed")
                acc.meta_changes.extend(changes)
                if (
                    shallow.normalized_version is not None
                    and recorded_ver is not None
                    and recorded_ver.lstrip("vV") != shallow.normalized_version
                ):
                    acc.source_version_updates[norm_direct] = shallow.normalized_version
                if acc.detected_format is None:
                    acc.detected_format = _lerobot_format_info(shallow)

    _check_existing_subtask_and_repoint_hygiene(
        dataset,
        online_root_names=online_root_names,
        missing_link_targets=missing_link_targets,
        missing_direct_set=missing_direct_set,
        migrated_prefixes=migrated_prefixes,
        db_ctx=db_ctx,
        updates_by_id=updates_by_id,
        checkpoint=checkpoint,
    )


def _check_existing_subtask_and_repoint_hygiene(
    dataset: _ExistingDataset,
    *,
    online_root_names: set[str],
    missing_link_targets: set[str],
    missing_direct_set: set[str],
    migrated_prefixes: tuple[str, ...],
    db_ctx: _DbScanContext,
    updates_by_id: dict[str, _ExistingUpdateAccumulator],
    checkpoint: Callable[[], None],
) -> None:
    """检测子任务中指向在线根已删目录的孤立 source_id，以及改名后未同步到信息/子任务正文的旧路径。"""
    docs = {doc.name: doc.payload for doc in dataset.canonical.documents if doc.payload is not None}
    surviving_ids = {
        src.source_id
        for src in dataset.canonical.sources
        if normalize_storage_path(src.direct_path) not in missing_direct_set
        and not any(
            _is_path_under(normalize_storage_path(src.direct_path), m) for m in missing_link_targets
        )
    }
    exists_cache: dict[str, tuple[bool, str | None]] = {}

    def _cached_exists(norm_path: str) -> tuple[bool, str | None]:
        cached = exists_cache.get(norm_path)
        if cached is None:
            cached = _path_exists_readonly(Path(norm_path))
            exists_cache[norm_path] = cached
        return cached

    _scan_orphan_subtask_refs(
        dataset,
        subtasks_doc=docs.get("子任务.json"),
        surviving_ids=surviving_ids,
        online_root_names=online_root_names,
        migrated_prefixes=migrated_prefixes,
        db_ctx=db_ctx,
        cached_exists=_cached_exists,
        updates_by_id=updates_by_id,
        checkpoint=checkpoint,
    )
    _scan_unpropagated_repoints(
        dataset,
        manifest_doc=docs.get("原始路径.json"),
        info_doc=docs.get("数据集信息.json"),
        subtasks_doc=docs.get("子任务.json"),
        online_root_names=online_root_names,
        db_ctx=db_ctx,
        cached_exists=_cached_exists,
        updates_by_id=updates_by_id,
    )


def _scan_orphan_subtask_refs(  # noqa: PLR0913 - 内部辅助显式传递只读缓存与取消回调，避免闭包隐式状态
    dataset: _ExistingDataset,
    *,
    subtasks_doc: JsonObject | None,
    surviving_ids: set[str],
    online_root_names: set[str],
    migrated_prefixes: tuple[str, ...],
    db_ctx: _DbScanContext,
    cached_exists: Callable[[str], tuple[bool, str | None]],
    updates_by_id: dict[str, _ExistingUpdateAccumulator],
    checkpoint: Callable[[], None],
) -> None:
    """扫描子任务引用中不在存活清单且磁盘目录确认已删的孤立 source_id。"""
    if subtasks_doc is None:
        return
    raw_tasks = subtasks_doc.get("tasks")
    if not isinstance(raw_tasks, list):
        return
    for idx, task in enumerate(raw_tasks):
        if idx % _SCANDIR_CHECKPOINT_STEP == 0:
            checkpoint()
        if not isinstance(task, dict):
            continue
        typed_task = cast(JsonObject, task)
        raw_refs = typed_task.get("sources")
        if not isinstance(raw_refs, list):
            continue
        for ref in raw_refs:
            if not isinstance(ref, dict):
                continue
            typed_ref = cast(JsonObject, ref)
            src_id = typed_ref.get("source_id")
            ref_root = typed_ref.get("root")
            if (
                not isinstance(src_id, str)
                or src_id in surviving_ids
                or not isinstance(ref_root, str)
            ):
                continue
            norm_root = normalize_storage_path(ref_root)
            if not norm_root or any(_is_path_under(norm_root, mp) for mp in migrated_prefixes):
                continue
            matched_root = db_ctx.all_roots.match_path(norm_root)
            if matched_root is None or matched_root.name not in online_root_names:
                continue
            exists, perm_err = cached_exists(norm_root)
            if not exists and perm_err is None:
                acc = _get_update_acc(updates_by_id, dataset, matched_root.name)
                acc.add_kind("partial_missing")
                acc.dead_subtask_source_ids.append(src_id)


def _scan_unpropagated_repoints(
    dataset: _ExistingDataset,
    *,
    manifest_doc: JsonObject | None,
    info_doc: JsonObject | None,
    subtasks_doc: JsonObject | None,
    online_root_names: set[str],
    db_ctx: _DbScanContext,
    cached_exists: Callable[[str], tuple[bool, str | None]],
    updates_by_id: dict[str, _ExistingUpdateAccumulator],
) -> None:
    """检测已改名/改指向但数据集信息或子任务仍残留旧 original_path 的前缀对。"""
    if manifest_doc is None:
        return
    raw_sources = manifest_doc.get("sources")
    if not isinstance(raw_sources, list):
        return
    seen_pairs: set[tuple[str, str]] = set()
    for raw_src in raw_sources:
        if not isinstance(raw_src, dict):
            continue
        typed_src = cast(JsonObject, raw_src)
        orig = typed_src.get("original_path")
        direct = typed_src.get("direct_path")
        if not isinstance(orig, str) or not isinstance(direct, str):
            continue
        norm_orig = normalize_storage_path(orig)
        norm_direct = normalize_storage_path(direct)
        if not norm_orig or not norm_direct or norm_orig == norm_direct:
            continue
        if (norm_orig, norm_direct) in seen_pairs:
            continue
        seen_pairs.add((norm_orig, norm_direct))
        orig_root = db_ctx.all_roots.match_path(norm_orig)
        direct_root = db_ctx.all_roots.match_path(norm_direct)
        if (
            orig_root is None
            or direct_root is None
            or orig_root.name not in online_root_names
            or direct_root.name not in online_root_names
        ):
            continue
        orig_exists, orig_perm = cached_exists(norm_orig)
        direct_exists, _ = cached_exists(norm_direct)
        if orig_exists or orig_perm is not None or not direct_exists:
            continue
        if _json_contains_prefix(info_doc, norm_orig) or _json_contains_prefix(
            subtasks_doc, norm_orig
        ):
            acc = _get_update_acc(updates_by_id, dataset, direct_root.name)
            acc.add_kind("meta_changed")
            acc.repointed_prefixes[norm_orig] = norm_direct
            acc.meta_changes.append(
                f"补齐改名引用：{PurePosixPath(norm_orig).name} -> {PurePosixPath(norm_direct).name}"
            )


def _json_contains_prefix(value: JsonValue, prefix: str) -> bool:
    """递归检查 JSON 结构（跳过 original_path）是否仍含指向旧目录前缀的字符串。"""
    if isinstance(value, dict):
        return any(
            _json_contains_prefix(v, prefix) for k, v in value.items() if k != "original_path"
        )
    if isinstance(value, list):
        return any(_json_contains_prefix(item, prefix) for item in value)
    if isinstance(value, str):
        idx = value.find(prefix)
        while idx >= 0:
            end = idx + len(prefix)
            if end == len(value) or value[end] in "/ \t\r\n`\"')]>，。；：）」":
                return True
            idx = value.find(prefix, idx + 1)
    return False


def _compare_source_meta(
    canonical_entry_path: str,
    norm_direct: str,
    recorded_version: str | None,
    shallow: LeRobotShallowInfo,
    indexed_meta: dict[tuple[str, str], tuple[float | None, str | None]],
) -> list[str]:
    """比对 LeRobot 实际观测元信息与既有记录的版本/fps 差异。"""
    diffs: list[str] = []
    label = PurePosixPath(norm_direct).name
    if (
        shallow.normalized_version is not None
        and recorded_version is not None
        and recorded_version.lstrip("vV") != shallow.normalized_version
    ):
        diffs.append(f"{label} 版本变更：{recorded_version} -> {shallow.normalized_version}")
    indexed = indexed_meta.get((canonical_entry_path, norm_direct))
    if indexed is not None:
        old_fps, old_codebase = indexed
        if (
            old_codebase is not None
            and shallow.codebase_version is not None
            and old_codebase != shallow.codebase_version
            and not diffs
        ):
            diffs.append(
                f"{label} codebase_version 变更：{old_codebase} -> {shallow.codebase_version}"
            )
        if old_fps is not None and shallow.fps is not None and abs(old_fps - shallow.fps) > 1e-6:
            diffs.append(f"{label} FPS 变更：{old_fps:g} -> {shallow.fps:g}")
    return diffs


@dataclass(frozen=True)
class _Stage2RootScanEnv:
    """阶段 2 逐根扫描的共享可变状态与超时上下文，控制辅助函数参数数量。"""

    scanned_roots: list[ScannedRootSummary]
    online_roots: dict[str, DynamicStorageRoot]
    offline_root_names: list[str]
    path_migrations: list[PathMigrationCandidate]
    inspection: _ExistingInspectionState
    retry_delays: tuple[float, ...] | None
    timeout_s: float
    checkpoint: Callable[[], None]


def _list_online_root_top_dirs(env: _Stage2RootScanEnv) -> dict[str, list[str]]:
    """逐个在线根枚举顶层目录名（带单次 I/O 停滞保护），若枚举即停滞则提前降级为离线根。"""
    top_dirs_by_root: dict[str, list[str]] = {}
    for root in tuple(env.online_roots.values()):
        env.checkpoint()
        local_diags: list[ScanDiagnosticItem] = []

        def _enum_top(
            pulse_cp: Callable[[], None],
            _prog: ScanProgressCallback | None,
            target_root: DynamicStorageRoot = root,
            diags_buf: list[ScanDiagnosticItem] = local_diags,
        ) -> tuple[list[str] | None]:
            return (
                _list_child_dirs(
                    target_root.path,
                    root=target_root,
                    rel_path="",
                    diagnostics=diags_buf,
                    retry_delays=env.retry_delays,
                    checkpoint=pulse_cp,
                ),
            )

        monitored = _run_root_with_stall_monitor(
            root.name,
            timeout_s=env.timeout_s,
            checkpoint=env.checkpoint,
            on_progress=None,
            action=_enum_top,
        )
        if monitored is None:
            _degrade_stalled_root(root, env)
            continue
        env.inspection.diagnostics.extend(local_diags)
        listed = monitored[0]
        top_dirs_by_root[root.name] = listed if listed is not None else []
    return top_dirs_by_root


def _scan_single_root(
    root: DynamicStorageRoot,
    env: _Stage2RootScanEnv,
    *,
    top_names: Sequence[str],
    covered: CoveredPathIndex,
    db_ctx: _DbScanContext,
    existing_datasets: Sequence[_ExistingDataset],
    progress_range: tuple[int, int],
    on_progress: ScanProgressCallback | None,
) -> (
    tuple[
        list[NewDatasetCandidate],
        list[ScanDiagnosticItem],
        list[tuple[_ExistingDataset, ContainerSplitOption]],
    ]
    | None
):
    """在带进展脉冲监控的独立线程内完成单个在线存储根的未覆盖目录发现与候选归并；停滞超时返回 None。"""
    progress_done, progress_total = progress_range

    def _execute(
        pulse_cp: Callable[[], None],
        root_on_progress: ScanProgressCallback | None,
    ) -> tuple[
        list[NewDatasetCandidate],
        list[ScanDiagnosticItem],
        list[tuple[_ExistingDataset, ContainerSplitOption]],
    ]:
        local_diags: list[ScanDiagnosticItem] = []
        root_ctx = _RootDiscoveryCtx(
            root=root,
            covered=covered,
            weight_exclusions=db_ctx.weight_exclusions.get(root.name, frozenset()),
            admin_ignores=db_ctx.admin_ignores.get(root.name, frozenset()),
            diagnostics=local_diags,
            retry_delays=env.retry_delays,
            checkpoint=pulse_cp,
        )
        leaves, folded_candidates, _next_done = _discover_uncovered_leaves(
            root_ctx,
            top_names=top_names,
            progress_done=progress_done,
            progress_total=progress_total,
            on_progress=root_on_progress,
        )
        remaining, attributed = _collect_sibling_subsets(root, leaves, existing_datasets)
        grouped = _group_root_candidates(root, remaining, covered=covered, checkpoint=pulse_cp)
        grouped.extend(folded_candidates)
        return grouped, local_diags, attributed

    return _run_root_with_stall_monitor(
        root.name,
        timeout_s=env.timeout_s,
        checkpoint=env.checkpoint,
        on_progress=on_progress,
        action=_execute,
    )


def _degrade_stalled_root(root: DynamicStorageRoot, env: _Stage2RootScanEnv) -> None:
    """将中途停滞超时的存储根降级为离线状态，并清除与该根关联的待移除/部分缺失判断以严守离线保护契约。"""
    env.online_roots.pop(root.name, None)
    if root.name not in env.offline_root_names:
        env.offline_root_names.append(root.name)
    for idx, summary in enumerate(env.scanned_roots):
        if summary.name == root.name:
            env.scanned_roots[idx] = ScannedRootSummary(
                name=root.name,
                path=str(root.path),
                usage_kind=root.usage_kind.value,
                online=False,
                offline_reason="timeout",
            )
            break
    env.inspection.disappeared_by_root.pop(root.name, None)
    env.inspection.multi_root_removals[:] = [
        item
        for item in env.inspection.multi_root_removals
        if root.name not in item.storage_root_names
    ]
    for ds_id in tuple(env.inspection.updates_by_id):
        if env.inspection.updates_by_id[ds_id].storage_root_name == root.name:
            env.inspection.updates_by_id.pop(ds_id, None)
    env.path_migrations[:] = [
        item for item in env.path_migrations if item.storage_root_name != root.name
    ]
    env.inspection.diagnostics.append(
        ScanDiagnosticItem(
            category="offline_root",
            storage_root_name=root.name,
            abs_path=str(root.path),
            layer="storage_probe",
            reason="存储根扫描途中访问超时（timeout），已跳过扫描且不产生移除建议",
            detail="timeout",
        )
    )


def _discover_uncovered_leaves(
    ctx: _RootDiscoveryCtx,
    *,
    top_names: Sequence[str],
    progress_done: int,
    progress_total: int,
    on_progress: ScanProgressCallback | None,
) -> tuple[list[_DiscoveredLeaf], list[NewDatasetCandidate], int]:
    """按顶层目录独立预算扫描单个在线根，隔离巨型目录并实时回报进度。"""
    found: list[_DiscoveredLeaf] = []
    folded_candidates: list[NewDatasetCandidate] = []
    root_visited = 0

    for top_name in top_names:
        ctx.checkpoint()
        if on_progress is not None:
            on_progress(
                2,
                progress_done,
                progress_total,
                "顶层目录",
                f"扫描 {ctx.root.name}（{progress_done}/{progress_total}）：{top_name}",
            )
        if root_visited < _MAX_DISCOVERY_DIRS:
            top_leaves, top_folded, visited_delta = _scan_top_level_dir(ctx, top_name=top_name)
            root_visited += visited_delta
            found.extend(top_leaves)
            folded_candidates.extend(top_folded)
        progress_done += 1
        if on_progress is not None:
            on_progress(
                2,
                progress_done,
                progress_total,
                "顶层目录",
                f"扫描 {ctx.root.name}（{progress_done}/{progress_total}）：已完成 {top_name}",
            )

    return found, folded_candidates, progress_done


def _scan_top_level_dir(
    ctx: _RootDiscoveryCtx, *, top_name: str
) -> tuple[list[_DiscoveredLeaf], list[NewDatasetCandidate], int]:
    """在独立目录预算内扫描单个顶层目录；超大分支启用抽样识别并整库折叠。"""
    root = ctx.root
    top_path = root.path / top_name
    top_abs = normalize_storage_path(top_path)
    if _check_path_exclusions(
        root,
        top_name,
        top_abs,
        depth=1,
        weight_exclusions=ctx.weight_exclusions,
        admin_ignores=ctx.admin_ignores,
        diagnostics=ctx.diagnostics,
    ):
        return [], [], 1
    if ctx.covered.is_covered(top_abs):
        return [], [], 1

    top_has_covered = ctx.covered.has_covered_descendant(top_abs)
    top_children: tuple[str, ...]
    if not top_has_covered:
        kind, fmt, top_children = _classify_directory(
            top_path,
            root=root,
            diagnostics=ctx.diagnostics,
            retry_delays=ctx.retry_delays,
            emit_diagnostics=True,
            checkpoint=ctx.checkpoint,
        )
        if kind == "leaf" and fmt is not None:
            return (
                [
                    _DiscoveredLeaf(
                        root_name=root.name,
                        root_path=root.path,
                        rel_path=top_name,
                        abs_path=top_abs,
                        dir_name=top_name,
                        detected_format=fmt,
                    )
                ],
                [],
                1,
            )
        if kind in {"in_progress", "incomplete", "permission_denied"}:
            return [], [], 1
        if len(top_children) > _LARGE_CONTAINER_BRANCH_THRESHOLD:
            sampled = _sample_large_branch(
                ctx, branch_path=top_path, branch_rel=top_name, child_dirs=top_children
            )
            if sampled is not None:
                return (
                    [],
                    [
                        _build_folded_large_candidate(
                            root, top_name, top_abs, sampled.detected_format, sampled.child_count
                        )
                    ],
                    1 + min(len(top_children), _LARGE_CONTAINER_SAMPLE_COUNT * 2),
                )
            fallback = _custom_receipt_fallback_leaf(root, top_name, top_abs, top_path)
            if fallback is not None:
                return [fallback], [], 1
            ctx.diagnostics.append(
                ScanDiagnosticItem(
                    category="unrecognized",
                    storage_root_name=root.name,
                    rel_path=top_name,
                    abs_path=top_abs,
                    layer="format_inspect",
                    reason=f"目录含 {len(top_children)} 个子目录且抽样未识别到已登记格式，已跳过深层递归",
                )
            )
            return [], [], 1
    else:
        listed = _list_child_dirs(
            top_path,
            root=root,
            rel_path=top_name,
            diagnostics=ctx.diagnostics,
            retry_delays=ctx.retry_delays,
            checkpoint=ctx.checkpoint,
        )
        if listed is None:
            return [], [], 1
        top_children = tuple(listed)

    leaves, sampled_branches, visited, budget_exceeded = _traverse_top_subtree(
        ctx,
        top_name=top_name,
        top_children=top_children,
        top_has_covered=top_has_covered,
    )

    # 若顶层本身未被部分覆盖且命中大容器分支抽样（如 robomind_v1.2 多机器人百级子任务）或触及预算，
    # 且已识别到的全部格式同构，则直接折叠为 1 条整库候选，避免拆碎或拖垮后续扫描。
    if not top_has_covered and (sampled_branches or budget_exceeded):
        all_formats = [leaf.detected_format for leaf in leaves] + [
            branch.detected_format for branch in sampled_branches
        ]
        format_kinds = {fmt.format_kind for fmt in all_formats}
        if all_formats and len(format_kinds) == 1:
            agg = _aggregate_sampled_format(all_formats)
            approx_count = len(leaves) + sum(branch.child_count for branch in sampled_branches)
            return (
                [],
                [_build_folded_large_candidate(root, top_name, top_abs, agg, approx_count)],
                visited,
            )
        if sampled_branches:
            folded = [
                _build_folded_large_candidate(
                    root,
                    branch.rel_path,
                    branch.abs_path,
                    branch.detected_format,
                    branch.child_count,
                )
                for branch in sampled_branches
            ]
            return leaves, folded, visited
        if budget_exceeded and not leaves:
            fallback = _custom_receipt_fallback_leaf(root, top_name, top_abs, top_path)
            if fallback is not None:
                return [fallback], [], visited
            ctx.diagnostics.append(
                ScanDiagnosticItem(
                    category="unrecognized",
                    storage_root_name=root.name,
                    rel_path=top_name,
                    abs_path=top_abs,
                    layer="format_inspect",
                    reason=f"单顶层目录扫描达到预算上限（{_MAX_DIRS_PER_TOP_DIR} 目录），已截断保护并继续其余目录",
                )
            )
            return [], [], visited

    if not leaves and not top_has_covered:
        fallback = _custom_receipt_fallback_leaf(root, top_name, top_abs, top_path)
        if fallback is not None:
            return [fallback], [], visited
    return leaves, [], visited


def _traverse_top_subtree(
    ctx: _RootDiscoveryCtx,
    *,
    top_name: str,
    top_children: tuple[str, ...],
    top_has_covered: bool,
) -> tuple[list[_DiscoveredLeaf], list[_SampledBranch], int, bool]:
    """在单个顶层目录内按层（BFS）小并发探索子目录，单顶层预算独立且可触发大分支抽样。"""
    root = ctx.root
    leaves: list[_DiscoveredLeaf] = []
    sampled_branches: list[_SampledBranch] = []
    visited = 1
    budget_exceeded = False
    queue: deque[tuple[Path, str, int]] = deque(
        (root.path / top_name / name, f"{top_name}/{name}", 2) for name in top_children
    )

    while queue:
        ctx.checkpoint()
        if visited >= _MAX_DIRS_PER_TOP_DIR:
            budget_exceeded = True
            break
        batch: list[tuple[Path, str, int]] = []
        while (
            queue and len(batch) < _SCAN_IO_WORKERS and visited + len(batch) < _MAX_DIRS_PER_TOP_DIR
        ):
            item = queue.popleft()
            current, rel_path, depth = item
            abs_str = normalize_storage_path(current)
            if _check_path_exclusions(
                root,
                rel_path,
                abs_str,
                depth=depth,
                weight_exclusions=ctx.weight_exclusions,
                admin_ignores=ctx.admin_ignores,
                diagnostics=ctx.diagnostics,
            ):
                visited += 1
                continue
            if ctx.covered.is_covered(abs_str):
                visited += 1
                continue
            batch.append(item)
        if not batch:
            continue
        visited += len(batch)

        def _inspect_one(
            entry: tuple[Path, str, int],
        ) -> tuple[
            Path,
            str,
            int,
            str,
            bool,
            Literal[
                "leaf", "container_candidate", "in_progress", "incomplete", "permission_denied"
            ],
            DetectedFormatInfo | None,
            tuple[str, ...],
            list[ScanDiagnosticItem],
        ]:
            cur_path, cur_rel, cur_depth = entry
            cur_abs = normalize_storage_path(cur_path)
            local_diags: list[ScanDiagnosticItem] = []
            has_cov = ctx.covered.has_covered_descendant(cur_abs)
            if has_cov:
                listed = _list_child_dirs(
                    cur_path,
                    root=root,
                    rel_path=cur_rel,
                    diagnostics=local_diags,
                    retry_delays=ctx.retry_delays,
                    checkpoint=ctx.checkpoint,
                )
                return (
                    cur_path,
                    cur_rel,
                    cur_depth,
                    cur_abs,
                    True,
                    "container_candidate",
                    None,
                    tuple(listed) if listed is not None else (),
                    local_diags,
                )
            kind, fmt, children = _classify_directory(
                cur_path,
                root=root,
                diagnostics=local_diags,
                retry_delays=ctx.retry_delays,
                emit_diagnostics=True,
                checkpoint=ctx.checkpoint,
            )
            return cur_path, cur_rel, cur_depth, cur_abs, False, kind, fmt, children, local_diags

        batch_results = _parallel_map(
            _inspect_one, batch, max_workers=len(batch), checkpoint=ctx.checkpoint
        )

        for (
            cur_path,
            cur_rel,
            cur_depth,
            cur_abs,
            has_cov,
            kind,
            fmt,
            children,
            local_diags,
        ) in batch_results:
            ctx.diagnostics.extend(local_diags)
            if kind == "leaf" and fmt is not None:
                leaves.append(
                    _DiscoveredLeaf(
                        root_name=root.name,
                        root_path=root.path,
                        rel_path=cur_rel,
                        abs_path=cur_abs,
                        dir_name=cur_path.name,
                        detected_format=fmt,
                    )
                )
                continue
            if kind in {"in_progress", "incomplete", "permission_denied"}:
                continue
            if cur_depth >= _MAX_DISCOVERY_DEPTH or not children:
                continue
            if (
                not has_cov
                and not top_has_covered
                and len(children) > _LARGE_CONTAINER_BRANCH_THRESHOLD
            ):
                sampled = _sample_large_branch(
                    ctx, branch_path=cur_path, branch_rel=cur_rel, child_dirs=children
                )
                if sampled is not None:
                    sampled_branches.append(sampled)
                    continue
            for child_name in children:
                queue.append((cur_path / child_name, f"{cur_rel}/{child_name}", cur_depth + 1))

    return leaves, sampled_branches, visited, budget_exceeded


def _pick_sample_names(names: Sequence[str], limit: int) -> tuple[str, ...]:
    """从已排序子目录名中均匀抽取至多 limit 个代表样本，覆盖首尾与中间位置。"""
    if len(names) <= limit:
        return tuple(names)
    step = (len(names) - 1) / max(1, limit - 1)
    indices = sorted({round(i * step) for i in range(limit)})
    return tuple(names[idx] for idx in indices)


def _sample_large_branch(
    ctx: _RootDiscoveryCtx,
    *,
    branch_path: Path,
    branch_rel: str,
    child_dirs: Sequence[str],
) -> _SampledBranch | None:
    """对子目录数量超过阈值的大容器均匀抽样至多 6 路，快速识别是否同构多级数据集。"""
    sample_names = _pick_sample_names(child_dirs, _LARGE_CONTAINER_SAMPLE_COUNT * 2)
    base_depth = len(PurePosixPath(branch_rel).parts)

    def _probe_branch(child_name: str) -> DetectedFormatInfo | None:
        cur_path = branch_path / child_name
        try:
            if cur_path.is_symlink() or not cur_path.is_dir():
                return None
        except OSError:
            return None
        cur_rel = f"{branch_rel}/{child_name}"
        cur_depth = base_depth + 1
        local_diags: list[ScanDiagnosticItem] = []
        while cur_depth <= _MAX_DISCOVERY_DEPTH:
            cur_abs = normalize_storage_path(cur_path)
            if _check_path_exclusions(
                ctx.root,
                cur_rel,
                cur_abs,
                depth=cur_depth,
                weight_exclusions=ctx.weight_exclusions,
                admin_ignores=ctx.admin_ignores,
                diagnostics=local_diags,
            ):
                return None
            kind, fmt, sub_children = _classify_directory(
                cur_path,
                root=ctx.root,
                diagnostics=local_diags,
                retry_delays=ctx.retry_delays,
                emit_diagnostics=False,
                checkpoint=ctx.checkpoint,
            )
            if kind == "leaf" and fmt is not None:
                return fmt
            if kind in {"in_progress", "incomplete", "permission_denied"} or not sub_children:
                return None
            cur_path = cur_path / sub_children[0]
            cur_rel = f"{cur_rel}/{sub_children[0]}"
            cur_depth += 1
        return None

    formats = _parallel_map(
        _probe_branch,
        sample_names[:_LARGE_CONTAINER_SAMPLE_COUNT],
        max_workers=min(_SCAN_IO_WORKERS, _LARGE_CONTAINER_SAMPLE_COUNT),
        checkpoint=ctx.checkpoint,
    )
    valid = [fmt for fmt in formats if fmt is not None]
    if not valid and len(sample_names) > _LARGE_CONTAINER_SAMPLE_COUNT:
        extra = _parallel_map(
            _probe_branch,
            sample_names[_LARGE_CONTAINER_SAMPLE_COUNT:],
            max_workers=min(_SCAN_IO_WORKERS, len(sample_names) - _LARGE_CONTAINER_SAMPLE_COUNT),
            checkpoint=ctx.checkpoint,
        )
        valid = [fmt for fmt in extra if fmt is not None]
    if not valid:
        return None
    if len({fmt.format_kind for fmt in valid}) != 1:
        return None
    return _SampledBranch(
        rel_path=branch_rel,
        abs_path=normalize_storage_path(branch_path),
        detected_format=_aggregate_sampled_format(valid),
        child_count=len(child_dirs),
    )


def _aggregate_sampled_format(formats: Sequence[DetectedFormatInfo]) -> DetectedFormatInfo:
    """聚合大容器抽样得到的格式摘要；集数/帧数置空以免用抽样和误导全库规模。"""
    base = _aggregate_format_info(formats)
    return base.model_copy(update={"total_episodes": None, "total_frames": None})


def _build_folded_large_candidate(
    root: DynamicStorageRoot,
    rel_path: str,
    abs_path: str,
    detected_format: DetectedFormatInfo,
    child_count: int,
) -> NewDatasetCandidate:
    """将经抽样确认的超大规模同构容器折叠为单条整库候选（is_container=False，避免海量拆分与 sources 膨胀）。"""
    receipt = find_associated_receipt((Path(abs_path),), stop_roots=(root.path,))
    origin = "开源下载" if receipt is not None else "未知"
    reason = (
        f"在存储根「{root.name}」发现超大规模多级 {detected_format.format_kind} 开源下载目录"
        f"（{receipt.repo_id}@{receipt.commit[:8]}，抽样识别，含 {child_count}+ 子目录，已按整库收纳）"
        if receipt is not None
        else f"在存储根「{root.name}」发现超大规模多级 {detected_format.format_kind} 容器目录"
        f"（抽样识别，含 {child_count}+ 子目录，已按整库收纳）"
    )
    return NewDatasetCandidate(
        item_id=_make_id("new", f"{root.name}:{rel_path}"),
        storage_root_name=root.name,
        storage_root_path=normalize_storage_path(root.path),
        rel_path=rel_path,
        abs_path=abs_path,
        suggested_name=PurePosixPath(rel_path).name,
        default_data_origin=origin,
        detected_format=detected_format,
        is_container=False,
        default_container_mode="merged",
        sub_entries=(),
        default_selected=True,
        reason=reason,
    )


def _custom_receipt_fallback_leaf(
    root: DynamicStorageRoot, top_name: str, top_abs: str, top_path: Path
) -> _DiscoveredLeaf | None:
    """若已完成下载的目录携带 .download_receipt.json 但非标准格式，则兜底收纳为 custom 开源下载数据集。"""
    if read_download_receipt(top_path) is None:
        return None
    return _DiscoveredLeaf(
        root_name=root.name,
        root_path=root.path,
        rel_path=top_name,
        abs_path=top_abs,
        dir_name=top_name,
        detected_format=DetectedFormatInfo(format_kind="custom", is_complete=True),
    )


def _scan_container_children(
    container_dir: Path,
    ctx: _RootDiscoveryCtx,
    *,
    initial_children: Sequence[str],
) -> list[_DiscoveredLeaf]:
    """在既有容器目录内有界下钻，跳过已覆盖子路径并复用已枚举的子目录，发现新增完整子数据集。"""
    root = ctx.root
    found: list[_DiscoveredLeaf] = []
    visited = 0
    queue: deque[tuple[Path, int]] = deque((container_dir / name, 1) for name in initial_children)
    while queue:
        ctx.checkpoint()
        if visited >= _MAX_DIRS_PER_TOP_DIR:
            break
        batch: list[tuple[Path, int]] = []
        while (
            queue and len(batch) < _SCAN_IO_WORKERS and visited + len(batch) < _MAX_DIRS_PER_TOP_DIR
        ):
            current, depth = queue.popleft()
            rel_path = _relative_posix(root.path, current) or current.name
            abs_str = normalize_storage_path(current)
            if ctx.covered.is_covered(abs_str):
                visited += 1
                continue
            if _check_path_exclusions(
                root,
                rel_path,
                abs_str,
                depth=len(PurePosixPath(rel_path).parts),
                weight_exclusions=ctx.weight_exclusions,
                admin_ignores=ctx.admin_ignores,
                diagnostics=ctx.diagnostics,
            ):
                visited += 1
                continue
            batch.append((current, depth))
        if not batch:
            continue
        visited += len(batch)

        def _check_child(
            item: tuple[Path, int],
        ) -> tuple[
            Path,
            int,
            str,
            str,
            Literal[
                "leaf", "container_candidate", "in_progress", "incomplete", "permission_denied"
            ],
            DetectedFormatInfo | None,
            tuple[str, ...],
            list[ScanDiagnosticItem],
        ]:
            cur_path, cur_depth = item
            cur_rel = _relative_posix(root.path, cur_path) or cur_path.name
            cur_abs = normalize_storage_path(cur_path)
            local_diags: list[ScanDiagnosticItem] = []
            kind, fmt, sub_children = _classify_directory(
                cur_path,
                root=root,
                diagnostics=local_diags,
                retry_delays=ctx.retry_delays,
                emit_diagnostics=False,
                checkpoint=ctx.checkpoint,
            )
            return cur_path, cur_depth, cur_rel, cur_abs, kind, fmt, sub_children, local_diags

        results = _parallel_map(
            _check_child, batch, max_workers=len(batch), checkpoint=ctx.checkpoint
        )

        for cur_path, cur_depth, cur_rel, cur_abs, kind, fmt, sub_children, local_diags in results:
            ctx.diagnostics.extend(local_diags)
            if kind == "leaf" and fmt is not None:
                found.append(
                    _DiscoveredLeaf(
                        root_name=root.name,
                        root_path=root.path,
                        rel_path=cur_rel,
                        abs_path=cur_abs,
                        dir_name=cur_path.name,
                        detected_format=fmt,
                    )
                )
                continue
            if kind in {"in_progress", "incomplete", "permission_denied"}:
                continue
            if cur_depth >= _MAX_CONTAINER_SUBSET_DEPTH:
                continue
            for child_name in sub_children:
                queue.append((cur_path / child_name, cur_depth + 1))
    return found


def _check_path_exclusions(
    root: DynamicStorageRoot,
    rel_path: str,
    abs_str: str,
    *,
    depth: int,
    weight_exclusions: frozenset[str],
    admin_ignores: frozenset[str],
    diagnostics: list[ScanDiagnosticItem],
) -> bool:
    """按 1 -> 2 -> 3 三层短路规则判断目录是否应排除；命中即记诊断并返回 True。"""
    name = PurePosixPath(rel_path).name

    # 第 1 层（隐藏归档暂存目录优先跳过，仅认原子 mv 正名后的正式目录；Contract C2）。
    if is_staging_dir(name):
        diagnostics.append(
            ScanDiagnosticItem(
                category="in_progress",
                storage_root_name=root.name,
                rel_path=rel_path,
                abs_path=abs_str,
                layer="system_builtin",
                reason=f"命中隐藏归档暂存目录（{name}），仅识别原子改名后的正式目录",
            )
        )
        return True

    # 第 1 层（在途目录名优先识别，便于在诊断面板清晰归入 in_progress）。
    if _is_in_progress_name(name):
        diagnostics.append(
            ScanDiagnosticItem(
                category="in_progress",
                storage_root_name=root.name,
                rel_path=rel_path,
                abs_path=abs_str,
                layer="system_builtin",
                reason=f"目录名称命中在途标记（{name}），等待完成后再同步",
            )
        )
        return True

    # 第 1 层（系统/平台保留与隐藏/回收站目录）。
    if (
        (depth == 1 and (is_reserved_top_dir(name) or name in _EXTRA_RESERVED_TOP_DIRS))
        or name in _ANY_DEPTH_RESERVED_DIRS
        or name.startswith(HIDDEN_OR_TRASH_PREFIXES)
    ):
        diagnostics.append(
            ScanDiagnosticItem(
                category="reserved_dir",
                storage_root_name=root.name,
                rel_path=rel_path,
                abs_path=abs_str,
                layer="system_builtin",
                reason=f"命中系统或平台保留目录（{name}）",
            )
        )
        return True

    # 第 2 层（混合根已登记的模型架构/权重目录保护）。
    for prefix in weight_exclusions:
        if rel_path == prefix or rel_path.startswith(prefix + "/"):
            diagnostics.append(
                ScanDiagnosticItem(
                    category="weight_dir",
                    storage_root_name=root.name,
                    rel_path=rel_path,
                    abs_path=abs_str,
                    layer="root_usage_policy",
                    reason=f"命中混合存储根模型权重目录保护规则（{prefix}）",
                )
            )
            return True

    # 第 3 层（管理员动态忽略路径）。
    for ignored in admin_ignores:
        if rel_path == ignored or rel_path.startswith(ignored + "/"):
            diagnostics.append(
                ScanDiagnosticItem(
                    category="ignored_hit",
                    storage_root_name=root.name,
                    rel_path=rel_path,
                    abs_path=abs_str,
                    layer="admin_ignore_rule",
                    reason=f"命中管理员动态忽略规则（{ignored}）",
                )
            )
            return True

    return False


def _needs_explicit_kind_check(name: str) -> bool:
    """判断目录项名称是否可能改变当前目录的叶级格式判定（超阈值大容器仅对这些名称做精确类型查询）。"""
    if name in {"meta", "data"} or name in _AGIBOT_NATIVE_MARKERS:
        return True
    lower = name.lower()
    if lower in {".zgroup", ".zarray", "zarr.json", "dataset_info.json", "features.json"}:
        return True
    if ".tfrecord" in lower:
        return True
    return lower.endswith((".mcap", ".hdf5", ".h5", *_ARCHIVE_SUFFIXES))


def _record_invalid_utf8_entry_diag(
    diagnostics: list[ScanDiagnosticItem],
    *,
    root_name: str,
    rel_path: str | None,
    abs_str: str,
    entry_name: str,
    kind_label: str,
) -> None:
    """记录含非法 UTF-8 字节的子项诊断，保持枚举主循环分支简洁。"""
    safe_entry = _sanitize_utf8(entry_name)
    safe_rel = f"{_sanitize_utf8(rel_path)}/{safe_entry}" if rel_path else safe_entry
    diagnostics.append(
        ScanDiagnosticItem(
            category="unrecognized",
            storage_root_name=root_name,
            rel_path=safe_rel,
            abs_path=_sanitize_utf8(f"{abs_str}/{entry_name}"),
            layer="format_inspect",
            reason=f"{kind_label}名称含非法 UTF-8 字节（{safe_entry}），已跳过识别",
            detail=safe_entry,
        )
    )


def _collect_large_container_child(
    entry_name: str,
    child_dirs: set[str],
    diagnostics: list[ScanDiagnosticItem],
    *,
    root_name: str,
    rel_path: str | None,
    abs_str: str,
    emit_diagnostics: bool,
) -> None:
    """超阈值大容器快路径：仅校验 UTF-8 与保留前缀后记录候选子目录名。"""
    if not _is_valid_utf8(entry_name):
        if emit_diagnostics:
            _record_invalid_utf8_entry_diag(
                diagnostics,
                root_name=root_name,
                rel_path=rel_path,
                abs_str=abs_str,
                entry_name=entry_name,
                kind_label="子项",
            )
        return
    if (
        not entry_name.startswith(HIDDEN_OR_TRASH_PREFIXES)
        and entry_name not in _ANY_DEPTH_RESERVED_DIRS
    ):
        child_dirs.add(entry_name)


def _read_dir_children_for_classify(
    directory: Path,
    *,
    root: DynamicStorageRoot,
    rel_path: str | None,
    abs_str: str,
    diagnostics: list[ScanDiagnosticItem],
    retry_delays: tuple[float, ...] | None,
    emit_diagnostics: bool,
    checkpoint: Callable[[], None] | None = None,
) -> tuple[
    Literal["ok", "in_progress", "permission_denied", "os_error"],
    set[str],
    set[str],
]:
    """枚举直接子项并识别在途标记；已确认超阈值大容器后对普通条目直接复用名称，消除数万次 NFS GETATTR。"""
    child_dirs: set[str] = set()
    child_files: set[str] = set()
    confirmed_dirs = 0
    try:
        with scan_directory(directory, retry_delays=retry_delays) as entries:
            for idx, entry in enumerate(entries, start=1):
                if checkpoint is not None and idx % _SCANDIR_CHECKPOINT_STEP == 0:
                    checkpoint()
                entry_name = entry.name
                if is_staging_dir(entry_name):
                    # 同级隐藏归档暂存目录仅跳过自身，不阻断同容器内已完成原子改名的正式目录（Contract C2）。
                    continue
                if _is_in_progress_name(entry_name):
                    if emit_diagnostics:
                        safe_entry = _sanitize_utf8(entry_name)
                        diagnostics.append(
                            ScanDiagnosticItem(
                                category="in_progress",
                                storage_root_name=root.name,
                                rel_path=_sanitize_utf8(rel_path) if rel_path is not None else None,
                                abs_path=_sanitize_utf8(abs_str),
                                layer="system_builtin",
                                reason=f"目录内存在在途写入标记（{safe_entry}），暂不入库",
                                detail=safe_entry,
                            )
                        )
                    return "in_progress", child_dirs, child_files
                if (
                    confirmed_dirs > _LARGE_CONTAINER_BRANCH_THRESHOLD
                    and not _needs_explicit_kind_check(entry_name)
                ):
                    _collect_large_container_child(
                        entry_name,
                        child_dirs,
                        diagnostics,
                        root_name=root.name,
                        rel_path=rel_path,
                        abs_str=abs_str,
                        emit_diagnostics=emit_diagnostics,
                    )
                    continue
                is_dir, is_file, perm_err = _classify_dir_entry_kind(entry)
                if perm_err is not None:
                    if emit_diagnostics:
                        safe_entry = _sanitize_utf8(entry_name)
                        diagnostics.append(
                            ScanDiagnosticItem(
                                category="permission_denied",
                                storage_root_name=root.name,
                                rel_path=_sanitize_utf8(rel_path) if rel_path is not None else None,
                                abs_path=_sanitize_utf8(abs_str),
                                layer="format_inspect",
                                reason=f"读取子项 {safe_entry} 权限不足",
                                detail=_sanitize_utf8(perm_err),
                            )
                        )
                    return "permission_denied", child_dirs, child_files
                if is_dir:
                    if not _is_valid_utf8(entry_name):
                        if emit_diagnostics:
                            _record_invalid_utf8_entry_diag(
                                diagnostics,
                                root_name=root.name,
                                rel_path=rel_path,
                                abs_str=abs_str,
                                entry_name=entry_name,
                                kind_label="子目录",
                            )
                        continue
                    child_dirs.add(entry_name)
                    confirmed_dirs += 1
                elif is_file:
                    child_files.add(_sanitize_utf8(entry_name))
    except PermissionError as error:
        if emit_diagnostics:
            diagnostics.append(
                ScanDiagnosticItem(
                    category="permission_denied",
                    storage_root_name=root.name,
                    rel_path=_sanitize_utf8(rel_path) if rel_path is not None else None,
                    abs_path=_sanitize_utf8(abs_str),
                    layer="format_inspect",
                    reason="读取目录权限不足（EACCES）",
                    detail=_sanitize_utf8(str(error)),
                )
            )
        return "permission_denied", child_dirs, child_files
    except OSError:
        return "os_error", child_dirs, child_files
    return "ok", child_dirs, child_files


def _classify_dir_entry_kind(entry: os.DirEntry[str]) -> tuple[bool, bool, str | None]:
    """优先使用 scandir 缓存的 d_type 判定普通目录/文件（零 GETATTR RPC），仅在异常时回退 lstat。"""
    try:
        if entry.is_symlink():
            return False, False, None
        is_dir = entry.is_dir(follow_symlinks=False)
        is_file = False if is_dir else entry.is_file(follow_symlinks=False)
        return is_dir, is_file, None
    except OSError:
        try:
            mode = entry.stat(follow_symlinks=False).st_mode
        except PermissionError as error:
            return False, False, _sanitize_utf8(str(error))
        except OSError:
            return False, False, None
        if stat.S_ISLNK(mode):
            return False, False, None
        return stat.S_ISDIR(mode), stat.S_ISREG(mode), None


def _classify_directory(
    directory: Path,
    *,
    root: DynamicStorageRoot,
    diagnostics: list[ScanDiagnosticItem],
    retry_delays: tuple[float, ...] | None,
    emit_diagnostics: bool,
    checkpoint: Callable[[], None] | None = None,
) -> tuple[
    Literal["leaf", "container_candidate", "in_progress", "incomplete", "permission_denied"],
    DetectedFormatInfo | None,
    tuple[str, ...],
]:
    """只读判定单个目录类别并顺带返回已枚举的直接子目录名，避免下钻时二次 scandir。"""
    if checkpoint is not None:
        checkpoint()
    rel_path = _relative_posix(root.path, directory)
    abs_str = normalize_storage_path(directory)
    read_status, child_dirs, child_files = _read_dir_children_for_classify(
        directory,
        root=root,
        rel_path=rel_path,
        abs_str=abs_str,
        diagnostics=diagnostics,
        retry_delays=retry_delays,
        emit_diagnostics=emit_diagnostics,
        checkpoint=checkpoint,
    )
    if read_status == "in_progress":
        return "in_progress", None, ()
    if read_status == "permission_denied":
        return "permission_denied", None, ()
    if read_status == "os_error":
        return "container_candidate", None, ()

    # 1. 多版本 LeRobot 识别（meta/ 目录或 data/ 下直接存在 parquet/chunk-* 时触发浅层检查）。
    if "meta" in child_dirs or (
        "data" in child_dirs and _looks_like_lerobot_data_dir(directory / "data", retry_delays)
    ):
        shallow = inspect_lerobot_shallow(directory)
        if shallow.permission_error is not None:
            if emit_diagnostics:
                diagnostics.append(
                    ScanDiagnosticItem(
                        category="permission_denied",
                        storage_root_name=root.name,
                        rel_path=rel_path,
                        abs_path=abs_str,
                        layer="format_inspect",
                        reason="检查 LeRobot 数据集时权限不足",
                        detail=shallow.permission_error,
                    )
                )
            return "permission_denied", None, ()
        if shallow.is_complete:
            return "leaf", _lerobot_format_info(shallow), ()
        if emit_diagnostics:
            detail = shallow.parse_error or (
                "缺失项：" + "、".join(shallow.missing_items) if shallow.missing_items else None
            )
            diagnostics.append(
                ScanDiagnosticItem(
                    category="incomplete",
                    storage_root_name=root.name,
                    rel_path=rel_path,
                    abs_path=abs_str,
                    layer="format_inspect",
                    reason="LeRobot 目录结构不完整，缺少必需元信息或数据文件",
                    detail=detail,
                    missing_items=shallow.missing_items,
                )
            )
        return "incomplete", None, ()

    # 2. 非 LeRobot 白名单格式轻量只读嗅探（不导入 mcap/h5py/pillow/lerobot）。
    sniffed = _sniff_non_lerobot_format(directory.name, child_dirs, child_files)
    if sniffed is not None:
        return "leaf", sniffed, ()

    return "container_candidate", None, tuple(sorted(child_dirs))


def _looks_like_lerobot_data_dir(data_dir: Path, retry_delays: tuple[float, ...] | None) -> bool:
    """判断 data/ 目录是否具备 LeRobot chunk-* 或 parquet 特征，以捕获缺失 meta/ 的残缺集。"""
    try:
        with scan_directory(data_dir, retry_delays=retry_delays) as entries:
            for entry in entries:
                lower = entry.name.lower()
                if lower.startswith("chunk-") or lower.endswith(".parquet"):
                    return True
    except OSError:
        return False
    return False


def _sniff_non_lerobot_format(
    dir_name: str, child_dirs: set[str], child_files: set[str]
) -> DetectedFormatInfo | None:
    """基于直接子项名称轻量识别 Zarr / RLDS / AgiBot Native / MCAP / HDF5 / 归档格式。"""
    lower_files = {name.lower() for name in child_files}

    if dir_name.lower().endswith(".zarr") or bool(
        {".zgroup", ".zarray", "zarr.json"} & lower_files
    ):
        return DetectedFormatInfo(format_kind="zarr", is_complete=True)

    if "dataset_info.json" in lower_files and (
        "features.json" in lower_files or any(".tfrecord" in name for name in lower_files)
    ):
        return DetectedFormatInfo(format_kind="rlds", is_complete=True)

    if len(_AGIBOT_NATIVE_MARKERS & child_dirs) >= 2:
        return DetectedFormatInfo(format_kind="agibot_native", is_complete=True)

    if any(name.endswith(".mcap") for name in lower_files):
        return DetectedFormatInfo(format_kind="mcap", is_complete=True, nav_format_key="mcap")

    if any(name.endswith((".hdf5", ".h5")) for name in lower_files):
        return DetectedFormatInfo(format_kind="hdf5", is_complete=True)

    if any(name.endswith(_ARCHIVE_SUFFIXES) for name in lower_files):
        return DetectedFormatInfo(
            format_kind="archives", is_complete=True, nav_format_key="archives"
        )

    return None


def _lerobot_format_info(shallow: LeRobotShallowInfo) -> DetectedFormatInfo:
    """将 inspect_lerobot_shallow 结果投影为标准格式摘要。"""
    norm_ver = shallow.normalized_version
    return DetectedFormatInfo(
        format_kind="lerobot",
        codebase_version=shallow.codebase_version,
        normalized_version=norm_ver,
        robot_type=shallow.robot_type,
        fps=shallow.fps,
        total_episodes=shallow.total_episodes,
        total_frames=shallow.total_frames,
        is_complete=shallow.is_complete,
        missing_items=shallow.missing_items,
        has_lerobot_06_features=shallow.has_lerobot_06_features,
        nav_format_key="lerobot" if norm_ver else None,
        nav_format_version=norm_ver,
    )


def _list_child_dirs(
    directory: Path,
    *,
    root: DynamicStorageRoot,
    rel_path: str,
    diagnostics: list[ScanDiagnosticItem],
    retry_delays: tuple[float, ...] | None,
    emit_error: bool = True,
    checkpoint: Callable[[], None] | None = None,
) -> list[str] | None:
    """只读枚举当前目录下的直接子目录名（跳过软链接，每 256 项触发检查点），遇 EACCES 记入诊断。"""
    names: list[str] = []
    try:
        with scan_directory(directory, retry_delays=retry_delays) as entries:
            for idx, entry in enumerate(entries, start=1):
                if checkpoint is not None and idx % _SCANDIR_CHECKPOINT_STEP == 0:
                    checkpoint()
                is_dir, _is_file, _perm_err = _classify_dir_entry_kind(entry)
                if is_dir:
                    if not _is_valid_utf8(entry.name):
                        if emit_error:
                            safe_entry = _sanitize_utf8(entry.name)
                            safe_rel = (
                                f"{_sanitize_utf8(rel_path)}/{safe_entry}"
                                if rel_path
                                else safe_entry
                            )
                            diagnostics.append(
                                ScanDiagnosticItem(
                                    category="unrecognized",
                                    storage_root_name=root.name,
                                    rel_path=safe_rel,
                                    abs_path=_sanitize_utf8(
                                        f"{normalize_storage_path(directory)}/{entry.name}"
                                    ),
                                    layer="format_inspect",
                                    reason=f"目录名称含非法 UTF-8 字节（{safe_entry}），已跳过入库识别",
                                    detail=safe_entry,
                                )
                            )
                        continue
                    names.append(entry.name)
    except PermissionError as error:
        if emit_error:
            diagnostics.append(
                ScanDiagnosticItem(
                    category="permission_denied",
                    storage_root_name=root.name,
                    rel_path=_sanitize_utf8(rel_path) if rel_path else None,
                    abs_path=_sanitize_utf8(normalize_storage_path(directory)),
                    layer="format_inspect",
                    reason="枚举目录子项权限不足（EACCES）",
                    detail=_sanitize_utf8(str(error)),
                )
            )
        return None
    except OSError:
        return None
    names.sort()
    return names


def _collect_sibling_subsets(
    root: DynamicStorageRoot,
    leaves: list[_DiscoveredLeaf],
    existing_datasets: Sequence[_ExistingDataset],
) -> tuple[list[_DiscoveredLeaf], list[tuple[_ExistingDataset, ContainerSplitOption]]]:
    """识别与既有数据集共享独占父目录的新增同构子集，无副作用返回剩余叶集与归属列表。"""
    parent_owners: dict[str, set[str]] = {}
    owner_link_counts: dict[tuple[str, str], int] = {}
    dataset_by_id = {ds.dataset_id: ds for ds in existing_datasets}
    norm_root = normalize_storage_path(root.path)

    for ds in existing_datasets:
        for target in ds.link_targets:
            if not _is_path_under(target, norm_root) or target == norm_root:
                continue
            parent = posixpath.dirname(target)
            if parent == norm_root:
                continue
            parent_owners.setdefault(parent, set()).add(ds.dataset_id)
            owner_link_counts[(parent, ds.dataset_id)] = (
                owner_link_counts.get((parent, ds.dataset_id), 0) + 1
            )

    remaining: list[_DiscoveredLeaf] = []
    attributed: list[tuple[_ExistingDataset, ContainerSplitOption]] = []
    for leaf in leaves:
        parent = posixpath.dirname(leaf.abs_path)
        owners = parent_owners.get(parent)
        if owners and len(owners) == 1:
            owner_id = next(iter(owners))
            if owner_link_counts.get((parent, owner_id), 0) >= 2:
                attributed.append((dataset_by_id[owner_id], _leaf_to_split_option(leaf)))
                continue
        remaining.append(leaf)
    return remaining, attributed


def _group_receipt_top_containers(
    root: DynamicStorageRoot,
    leaves: Sequence[_DiscoveredLeaf],
    *,
    covered: CoveredPathIndex,
    consumed_paths: set[str],
) -> list[NewDatasetCandidate]:
    """若顶层目录带 .download_receipt.json 且其下叶目录同构，直接按顶层归并保留数据集名与开源下载血缘。"""
    by_top_all: dict[str, list[_DiscoveredLeaf]] = {}
    for leaf in leaves:
        parts = PurePosixPath(leaf.rel_path).parts
        if len(parts) >= 2:
            by_top_all.setdefault(parts[0], []).append(leaf)
    grouped: list[NewDatasetCandidate] = []
    for top_rel, group in sorted(by_top_all.items()):
        if len(group) < 2:
            continue
        top_abs = normalize_storage_path(root.path / top_rel)
        if covered.has_covered_descendant(top_abs):
            continue
        if read_download_receipt(Path(top_abs)) is None:
            continue
        if len({item.detected_format.format_kind for item in group}) != 1:
            continue
        sorted_group = sorted(group, key=lambda item: item.rel_path)
        grouped.append(_build_container_candidate(root, top_rel, top_abs, sorted_group))
        for item in sorted_group:
            consumed_paths.add(item.abs_path)
    return grouped


def _group_root_candidates(
    root: DynamicStorageRoot,
    leaves: list[_DiscoveredLeaf],
    *,
    covered: CoveredPathIndex,
    checkpoint: Callable[[], None] | None = None,
) -> list[NewDatasetCandidate]:
    """在单存储根内按“同构优先”归并容器候选，同时附带可拆分 sub_entries；严禁跨根。"""
    if not leaves:
        return []
    by_parent: dict[str, list[_DiscoveredLeaf]] = {}
    for leaf in leaves:
        parent_rel = PurePosixPath(leaf.rel_path).parent.as_posix()
        key = "" if parent_rel == "." else parent_rel
        by_parent.setdefault(key, []).append(leaf)

    consumed_paths: set[str] = set()
    if checkpoint is not None:
        checkpoint()
    candidates = _group_receipt_top_containers(
        root, leaves, covered=covered, consumed_paths=consumed_paths
    )

    # 1. 同直接父目录包含 >=2 个同构子集且父目录无已覆盖子路径 → 归并为多子集容器候选。
    for parent_rel, group in sorted(by_parent.items()):
        remaining_group = [item for item in group if item.abs_path not in consumed_paths]
        if not parent_rel or len(remaining_group) < 2:
            continue
        parent_abs = normalize_storage_path(root.path / parent_rel)
        if covered.has_covered_descendant(parent_abs):
            continue
        format_kinds = {item.detected_format.format_kind for item in remaining_group}
        if len(format_kinds) != 1:
            continue
        sorted_group = sorted(remaining_group, key=lambda item: item.rel_path)
        candidates.append(_build_container_candidate(root, parent_rel, parent_abs, sorted_group))
        for item in sorted_group:
            consumed_paths.add(item.abs_path)

    # 2. 对多层嵌套（如 top/sub/leaf）且顶层目录无已覆盖子路径的同构叶集合，归并到顶层容器。
    candidates.extend(
        _group_nested_top_containers(root, leaves, covered=covered, consumed_paths=consumed_paths)
    )

    # 3. 其余未归并叶目录各自独立产出单个新数据集候选。
    for leaf in sorted(leaves, key=lambda item: item.rel_path):
        if leaf.abs_path in consumed_paths:
            continue
        if checkpoint is not None:
            checkpoint()
        candidates.append(_build_standalone_leaf_candidate(root, leaf))
    return candidates


def _group_nested_top_containers(
    root: DynamicStorageRoot,
    leaves: Sequence[_DiscoveredLeaf],
    *,
    covered: CoveredPathIndex,
    consumed_paths: set[str],
) -> list[NewDatasetCandidate]:
    """对三层及以上嵌套且顶层目录无已覆盖子路径的同构叶集合，归并为顶层容器候选。"""
    by_top: dict[str, list[_DiscoveredLeaf]] = {}
    for leaf in leaves:
        if leaf.abs_path in consumed_paths:
            continue
        parts = PurePosixPath(leaf.rel_path).parts
        if len(parts) >= 3:
            by_top.setdefault(parts[0], []).append(leaf)
    grouped: list[NewDatasetCandidate] = []
    for top_rel, group in sorted(by_top.items()):
        if len(group) < 2:
            continue
        top_abs = normalize_storage_path(root.path / top_rel)
        if covered.has_covered_descendant(top_abs):
            continue
        if len({item.detected_format.format_kind for item in group}) != 1:
            continue
        sorted_group = sorted(group, key=lambda item: item.rel_path)
        grouped.append(_build_container_candidate(root, top_rel, top_abs, sorted_group))
        for item in sorted_group:
            consumed_paths.add(item.abs_path)
    return grouped


def _build_standalone_leaf_candidate(
    root: DynamicStorageRoot, leaf: _DiscoveredLeaf
) -> NewDatasetCandidate:
    """将单个未归并的叶级目录构造为独立的新数据集候选。"""
    receipt = find_associated_receipt((Path(leaf.abs_path),), stop_roots=(root.path,))
    origin = "开源下载" if receipt is not None else "未知"
    reason = (
        f"在存储根「{root.name}」发现开源下载数据集"
        f"（{receipt.repo_id}@{receipt.commit[:8]}，{leaf.detected_format.format_kind}）"
        if receipt is not None
        else f"在存储根「{root.name}」发现新的 {leaf.detected_format.format_kind} 数据集"
    )
    return NewDatasetCandidate(
        item_id=_make_id("new", f"{root.name}:{leaf.rel_path}"),
        storage_root_name=root.name,
        storage_root_path=normalize_storage_path(root.path),
        rel_path=leaf.rel_path,
        abs_path=leaf.abs_path,
        suggested_name=leaf.dir_name,
        default_data_origin=origin,
        detected_format=leaf.detected_format,
        is_container=False,
        default_container_mode="merged",
        sub_entries=(),
        default_selected=True,
        reason=reason,
    )


def _build_container_candidate(
    root: DynamicStorageRoot,
    rel_path: str,
    abs_path: str,
    leaves: Sequence[_DiscoveredLeaf],
) -> NewDatasetCandidate:
    """将多个同构叶目录打包为默认整合的多子集容器候选，保留完整可拆分 sub_entries。"""
    agg_format = _aggregate_format_info([leaf.detected_format for leaf in leaves])
    sub_entries = tuple(_leaf_to_split_option(leaf) for leaf in leaves)
    receipt = find_associated_receipt(
        (Path(abs_path), *(Path(leaf.abs_path) for leaf in leaves[:8])),
        stop_roots=(root.path,),
    )
    origin = "开源下载" if receipt is not None else "未知"
    reason = (
        f"在存储根「{root.name}」发现包含 {len(leaves)} 个同构"
        f" {agg_format.format_kind} 子集的开源下载容器（{receipt.repo_id}@{receipt.commit[:8]}）"
        if receipt is not None
        else f"在存储根「{root.name}」发现包含 {len(leaves)} 个同构"
        f" {agg_format.format_kind} 子集的容器目录（支持切换整合或拆分）"
    )
    return NewDatasetCandidate(
        item_id=_make_id("new", f"{root.name}:{rel_path}"),
        storage_root_name=root.name,
        storage_root_path=normalize_storage_path(root.path),
        rel_path=rel_path,
        abs_path=abs_path,
        suggested_name=PurePosixPath(rel_path).name,
        default_data_origin=origin,
        detected_format=agg_format,
        is_container=True,
        default_container_mode="merged",
        sub_entries=sub_entries,
        default_selected=True,
        reason=reason,
    )


def _aggregate_format_info(formats: Sequence[DetectedFormatInfo]) -> DetectedFormatInfo:
    """聚合多个同构子集的格式元信息（一致字段保留，episode/frame 计数求和）。"""
    first = formats[0]
    codebase_versions = {item.codebase_version for item in formats if item.codebase_version}
    norm_versions = {item.normalized_version for item in formats if item.normalized_version}
    robots = {item.robot_type for item in formats if item.robot_type}
    fps_values = {item.fps for item in formats if item.fps is not None}
    episodes = [item.total_episodes for item in formats if item.total_episodes is not None]
    frames = [item.total_frames for item in formats if item.total_frames is not None]
    sorted_robots = sorted(robots)
    robot_summary = (
        sorted_robots[0]
        if len(sorted_robots) == 1
        else (" / ".join(sorted_robots) if 1 < len(sorted_robots) <= 4 else None)
    )
    sorted_fps = sorted(fps_values)
    rep_fps = sorted_fps[len(sorted_fps) // 2] if sorted_fps else None
    norm_ver = next(iter(norm_versions)) if len(norm_versions) == 1 else None
    nav_keys = {item.nav_format_key for item in formats if item.nav_format_key}
    nav_key = next(iter(nav_keys)) if len(nav_keys) == 1 else None
    return DetectedFormatInfo(
        format_kind=first.format_kind,
        codebase_version=next(iter(codebase_versions)) if len(codebase_versions) == 1 else None,
        normalized_version=norm_ver,
        robot_type=robot_summary,
        fps=rep_fps,
        total_episodes=sum(episodes) if episodes else None,
        total_frames=sum(frames) if frames else None,
        is_complete=all(item.is_complete for item in formats),
        has_lerobot_06_features=any(item.has_lerobot_06_features for item in formats),
        nav_format_key=nav_key if (nav_key != "lerobot" or norm_ver is not None) else None,
        nav_format_version=norm_ver if nav_key == "lerobot" else None,
    )


def _match_same_root_renames(
    root_name: str,
    disappeared: list[_ExistingDataset],
    new_candidates: list[NewDatasetCandidate],
) -> tuple[list[RenameCandidate], list[SuspectedRemovalCandidate], list[NewDatasetCandidate]]:
    """仅在同一存储根内将确认消失的数据集与未覆盖新候选按名称/子集相似度匹配改名或替换。"""
    if not disappeared or not new_candidates:
        removals = [_build_removal_candidate(ds, [root_name]) for ds in disappeared]
        return [], removals, list(new_candidates)

    scored_pairs: list[tuple[float, str, int, int]] = []
    for ds_idx, ds in enumerate(disappeared):
        for cand_idx, cand in enumerate(new_candidates):
            score, reason = _rename_similarity(ds, cand)
            if score >= _RENAME_MIN_SCORE:
                scored_pairs.append((score, reason, ds_idx, cand_idx))

    scored_pairs.sort(key=lambda item: (-item[0], item[2], item[3]))
    matched_ds: set[int] = set()
    matched_cand: set[int] = set()
    renames: list[RenameCandidate] = []

    for score, reason, ds_idx, cand_idx in scored_pairs:
        if ds_idx in matched_ds or cand_idx in matched_cand:
            continue
        matched_ds.add(ds_idx)
        matched_cand.add(cand_idx)
        ds = disappeared[ds_idx]
        cand = new_candidates[cand_idx]
        renames.append(
            RenameCandidate(
                item_id=_make_id("rename", f"{root_name}:{ds.dataset_id}:{cand.rel_path}"),
                dataset_id=ds.dataset_id,
                existing_dataset_name=ds.dataset_name,
                canonical_entry_path=ds.canonical_entry_path,
                storage_root_name=root_name,
                old_paths=ds.link_targets,
                new_rel_path=cand.rel_path,
                new_abs_path=cand.abs_path,
                new_dir_name=PurePosixPath(cand.rel_path).name,
                detected_format=cand.detected_format,
                sub_entries=cand.sub_entries,
                similarity_score=round(min(1.0, score), 4),
                match_reason=reason,
                default_rename_mode="rename",
                default_selected=True,
                expected_link_targets=tuple(sorted(ds.link_targets)),
            )
        )

    unmatched_removals = [
        _build_removal_candidate(ds, [root_name])
        for idx, ds in enumerate(disappeared)
        if idx not in matched_ds
    ]
    remaining_new = [cand for idx, cand in enumerate(new_candidates) if idx not in matched_cand]
    return renames, unmatched_removals, remaining_new


def _rename_similarity(
    dataset: _ExistingDataset, candidate: NewDatasetCandidate
) -> tuple[float, str]:
    """结合子集交集、名称词元/序列相似度、同父目录邻近度与格式一致性计算改名得分。"""
    ds_formats = {src.format for src in dataset.canonical.sources if src.format}
    cand_fmt = candidate.detected_format.format_kind
    if ds_formats and cand_fmt not in ds_formats:
        return 0.0, ""

    # 1. 子集名集合 Jaccard（容器改名/版本升级最强证据）。
    old_subs = {PurePosixPath(path).name.lower() for path in dataset.source_paths}
    new_subs = {sub.name.lower() for sub in candidate.sub_entries}
    subset_score = 0.0
    if old_subs and new_subs:
        union = old_subs | new_subs
        subset_score = len(old_subs & new_subs) / len(union)

    # 2. 名称相似度（同时比较数据集规范名和旧目录基名 vs 新目录名）。
    old_names = {dataset.dataset_name.lower()} | {
        PurePosixPath(path).name.lower() for path in dataset.link_targets
    }
    new_name = PurePosixPath(candidate.rel_path).name.lower()
    best_name_score = 0.0
    for old_name in old_names:
        seq_ratio = difflib.SequenceMatcher(None, old_name, new_name).ratio()
        old_tokens = _name_tokens(old_name)
        new_tokens = _name_tokens(new_name)
        token_jaccard = (
            len(old_tokens & new_tokens) / len(old_tokens | new_tokens)
            if (old_tokens and new_tokens)
            else 0.0
        )
        best_name_score = max(best_name_score, 0.55 * seq_ratio + 0.45 * token_jaccard)

    # 3. 同父目录邻近加分（例如 /root/libero_v2 -> /root/libero_v3）。
    cand_parent = posixpath.dirname(candidate.abs_path)
    same_parent = any(posixpath.dirname(path) == cand_parent for path in dataset.link_targets)
    parent_bonus = 0.12 if same_parent else 0.0

    score = max(subset_score, best_name_score + parent_bonus)
    if subset_score > 0 and best_name_score > 0:
        score = max(score, 0.5 * subset_score + 0.5 * best_name_score + parent_bonus)

    reasons: list[str] = []
    if subset_score >= 0.3:
        reasons.append(f"子集重叠度 {subset_score:.0%}")
    if best_name_score >= 0.35:
        reasons.append(f"目录名相似度 {best_name_score:.0%}")
    if same_parent:
        reasons.append("位于同一父目录")
    return min(1.0, score), "；".join(reasons) or "同存储根格式与结构相似"


def _name_tokens(value: str) -> set[str]:
    """把目录或数据集名称拆成小写语义词元集合。"""
    return {token for token in _TOKEN_SPLIT_RE.split(value.lower()) if token}


def _encode_surrogate_safe(value: str) -> bytes:
    """使用 surrogateescape 还原原始路径字节；若遇到高位孤立代理则忽略异常码点。"""
    try:
        return value.encode("utf-8", errors="surrogateescape")
    except UnicodeEncodeError:
        return value.encode("utf-8", errors="ignore")


def fit_dataset_name_utf8(base_name: str, suffix: str = "") -> str:
    """按 Linux 255 UTF-8 字节上限截断数据集基础名称并清洗代理码点，防止崩溃或报 ENAMETOOLONG。"""
    suffix_clean = _encode_surrogate_safe(suffix).decode("utf-8", errors="ignore")
    suffix_bytes = suffix_clean.encode("utf-8")
    budget = max(1, _MAX_FILENAME_BYTES - len(suffix_bytes))
    encoded = _encode_surrogate_safe(base_name)
    trimmed = encoded[:budget].decode("utf-8", errors="ignore").rstrip()
    if not trimmed or trimmed in {".", ".."} or trimmed.startswith("."):
        trimmed = "dataset"[:budget] or "d"
    combined = f"{trimmed}{suffix_clean}"
    combined_bytes = combined.encode("utf-8")
    if len(combined_bytes) > _MAX_FILENAME_BYTES:
        return combined_bytes[:_MAX_FILENAME_BYTES].decode("utf-8", errors="ignore") or "d"
    return combined


def _disambiguate_new_names(
    candidates: list[NewDatasetCandidate], existing_names: set[str]
) -> list[NewDatasetCandidate]:
    """跨存储根同名或与既有数据集重名的新候选自动附带 __<root_name> 后缀，并遵守 255 UTF-8 字节上限。"""
    counts: dict[str, int] = {}
    for cand in candidates:
        norm_base = fit_dataset_name_utf8(cand.suggested_name)
        counts[norm_base] = counts.get(norm_base, 0) + 1

    used: set[str] = set(existing_names)
    result: list[NewDatasetCandidate] = []
    for cand in sorted(candidates, key=lambda item: (item.storage_root_name, item.rel_path)):
        base = fit_dataset_name_utf8(cand.suggested_name)
        chosen = base
        if counts[base] > 1 or chosen in used:
            chosen = fit_dataset_name_utf8(base, f"__{cand.storage_root_name}")
        seq = 2
        while chosen in used:
            chosen = fit_dataset_name_utf8(base, f"__{cand.storage_root_name}_{seq}")
            seq += 1
        used.add(chosen)
        if chosen != cand.suggested_name:
            cand = cand.model_copy(update={"suggested_name": chosen})
        result.append(cand)
    return result


def _finalize_existing_updates(
    updates_by_id: dict[str, _ExistingUpdateAccumulator],
) -> list[ExistingUpdateCandidate]:
    """把累积的既有数据集变更投影为不可变 ExistingUpdateCandidate 列表。"""
    result: list[ExistingUpdateCandidate] = []
    for ds_id, acc in sorted(updates_by_id.items()):
        if not acc.update_kinds:
            continue
        # 去重保序
        dedup_subs: dict[str, ContainerSplitOption] = {
            sub.abs_path: sub for sub in acc.added_subsets
        }
        missing = tuple(dict.fromkeys(acc.missing_links))
        surviving = tuple(dict.fromkeys(acc.surviving_links))
        missing_srcs = tuple(dict.fromkeys(acc.missing_sources))
        dead_subtask_ids = tuple(dict.fromkeys(acc.dead_subtask_source_ids))
        meta = tuple(dict.fromkeys(acc.meta_changes))
        parts: list[str] = []
        if dedup_subs:
            parts.append(f"新增 {len(dedup_subs)} 个子集")
        if missing:
            parts.append(f"部分链接丢失（{len(missing)} 条缺失 / {len(surviving)} 条存活）")
        if missing_srcs:
            parts.append(f"剔除 {len(missing_srcs)} 条已删除数据块")
        if dead_subtask_ids:
            parts.append(f"清理 {len(dead_subtask_ids)} 个失效子任务引用")
        if meta:
            parts.append("元信息变化：" + "；".join(meta[:3]))
        result.append(
            ExistingUpdateCandidate(
                item_id=_make_id("update", f"{acc.storage_root_name}:{ds_id}"),
                dataset_id=ds_id,
                dataset_name=acc.dataset.dataset_name,
                canonical_entry_path=acc.dataset.canonical_entry_path,
                storage_root_name=acc.storage_root_name,
                update_kinds=tuple(acc.update_kinds),
                added_subsets=tuple(sorted(dedup_subs.values(), key=lambda item: item.rel_path)),
                missing_links=missing,
                surviving_links=surviving,
                missing_sources=missing_srcs or None,
                dead_subtask_source_ids=dead_subtask_ids or None,
                source_version_updates=dict(acc.source_version_updates) or None,
                repointed_prefixes=dict(acc.repointed_prefixes) or None,
                meta_changes=meta,
                detected_format=acc.detected_format,
                default_selected=True,
                summary="；".join(parts) or "检测到客观结构变更",
                expected_link_targets=tuple(sorted(acc.dataset.link_targets)),
            )
        )
    return result


def _build_removal_candidate(
    dataset: _ExistingDataset, root_names: Sequence[str]
) -> SuspectedRemovalCandidate:
    """构造默认不勾选（default_selected=False）的疑似整库移除候选。"""
    removed_dir = (
        f"{REMOVED_DIRNAME}/{removed_target_dirname(dataset.dataset_id, dataset.dataset_name)}"
    )
    return SuspectedRemovalCandidate(
        item_id=_make_id("removal", dataset.dataset_id),
        dataset_id=dataset.dataset_id,
        dataset_name=dataset.dataset_name,
        canonical_entry_path=dataset.canonical_entry_path,
        format_entry_paths=dataset.format_entry_paths,
        storage_root_names=tuple(sorted(set(root_names))),
        missing_paths=dataset.link_targets,
        removed_target_dir=removed_dir,
        default_selected=False,
        reason="该数据集在在线存储根上的全部关联路径均已不存在（默认不勾选，确认后仅移入已移除目录）",
        expected_link_targets=tuple(sorted(dataset.link_targets)),
    )


def removed_target_dirname(dataset_id: str, dataset_name: str) -> str:
    """生成符合 navwrite.allocation 编号不复用正则 `^dataset-<N>_` 的已移除隔离目录名。"""
    clean_input = _encode_surrogate_safe(dataset_name).decode("utf-8", errors="ignore")
    safe_name = clean_input.replace("/", "_").replace("\\", "_").replace("\x00", "").strip()
    if not safe_name or safe_name in {".", ".."}:
        safe_name = "dataset"
    prefix = f"{dataset_id}_"
    max_bytes = 220
    budget = max(16, max_bytes - len(prefix.encode("utf-8")))
    encoded = safe_name.encode("utf-8")
    if len(encoded) > budget:
        safe_name = encoded[:budget].decode("utf-8", errors="ignore").rstrip() or "dataset"
    return f"{prefix}{safe_name}"


def _leaf_to_split_option(leaf: _DiscoveredLeaf) -> ContainerSplitOption:
    """把发现的叶级数据集目录转换为容器拆合选项对象。"""
    return ContainerSplitOption(
        sub_id=_make_id("sub", f"{leaf.root_name}:{leaf.rel_path}"),
        name=leaf.dir_name,
        rel_path=leaf.rel_path,
        abs_path=leaf.abs_path,
        detected_format=leaf.detected_format,
    )


def _get_update_acc(
    updates_by_id: dict[str, _ExistingUpdateAccumulator],
    dataset: _ExistingDataset,
    storage_root_name: str,
) -> _ExistingUpdateAccumulator:
    """获取或初始化既有数据集的增量更新累积器。"""
    existing = updates_by_id.get(dataset.dataset_id)
    if existing is None:
        existing = _ExistingUpdateAccumulator(dataset=dataset, storage_root_name=storage_root_name)
        updates_by_id[dataset.dataset_id] = existing
    return existing


def _is_in_progress_name(name: str) -> bool:
    """判断目录或文件名是否命中在途写入/重打包/下载标记。"""
    return (
        is_in_progress_marker(name)
        or name == ".tmp"
        or name.lower().endswith((".tmp", ".part", ".aria2", ".incomplete", ".partial"))
    )


def _path_exists_readonly(path: Path) -> tuple[bool, str | None]:
    """只读检查绝对路径是否存在（不跟随末级软链接），区分缺失与 EACCES 权限错误。"""
    try:
        os.lstat(path)
        return True, None
    except FileNotFoundError:
        return False, None
    except NotADirectoryError:
        return False, None
    except PermissionError as error:
        return False, _sanitize_utf8(str(error))
    except OSError:
        return False, None


def _is_path_under(path: str, prefix: str) -> bool:
    """按 POSIX 路径分量边界判断 path 是否等于或位于 prefix 之下。"""
    base = prefix.rstrip("/") or "/"
    if base == "/":
        return path.startswith("/")
    return path == base or path.startswith(base + "/")


def _relative_posix(root_path: Path, target_path: Path) -> str | None:
    """计算 target_path 相对 root_path 的 POSIX 相对路径；不在其下或相等时返回 None。"""
    try:
        rel = target_path.relative_to(root_path).as_posix()
    except ValueError:
        return None
    return None if rel in {"", "."} else rel


def _clean_rel_dir(raw: str | None) -> str:
    """将数据库中的相对目录字段规范为无首尾斜杠的 POSIX 文本；根/空返回空串。"""
    if not isinstance(raw, str):
        return ""
    stripped = raw.strip().strip("/")
    if not stripped or stripped == ".":
        return ""
    norm = PurePosixPath(stripped).as_posix()
    return "" if norm in {"", ".", ".."} or norm.startswith("/") else norm


def _make_id(prefix: str, seed: str) -> str:
    """生成稳定、简短且确定的扫描条目编号，用 os.fsencode 兼容含孤立代理码点的路径种子。"""
    try:
        raw_seed = os.fsencode(seed)
    except UnicodeEncodeError:
        raw_seed = seed.encode("utf-8", "backslashreplace")
    digest = hashlib.sha256(raw_seed).hexdigest()[:16]
    return f"{prefix}:{digest}"

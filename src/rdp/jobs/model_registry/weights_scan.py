"""NAS 模型权重一层一级子目录只读扫描作业（model_weights_scan，RecoveryMode.RESTART，M2-B）。

严格遵守设计拍板（放法 1）：
- 固定只扫描架构权重目录下的第 1 层直接子目录，绝不把第 2 层 checkpoint/分片目录拆分为独立权重；
- 通过 rdp.infra.fs_readonly 刷新 NFSv3 目录缓存并只读统计每个一级子目录的总大小与文件数；
- 命中临时传输文件（*.tmp/*.part/*.aria2/.rsync-partial 等）或近 60 秒有写入活动时，标记 transferring 防呆；
- 存储根离线时标记已有权重 offline 并严格保留原有 size_bytes / file_count，绝不清空或误标 missing；
- 将未登记一级目录候选持久化至状态目录快照文件，供 Web 端预览并一键入账。
"""

import os
import stat
import tempfile
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from contextvars import copy_context
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Event, Thread
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from rdp.accounts.types import Role
from rdp.audit.records import append_operation
from rdp.audit.types import (
    OPS_AUDIT_CONTEXT,
    AuditValues,
    ObjectRef,
    OperationDetails,
    OperationEvent,
    OperationResult,
    OperationType,
)
from rdp.infra.db.connection import session_scope
from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import (
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
)
from rdp.infra.fs_readonly import read_bytes_limited, scan_directory
from rdp.infra.state import StatePaths
from rdp.infra.storage import (
    OFFLINE_REASON_LABELS,
    STORAGE_CHECKPOINT_INTERVAL_S,
    OfflineReason,
)
from rdp.infra.timeutil import ensure_utc
from rdp.jobs.datasets._storage_scan import StallMonitor
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.model_registry.dependencies import (
    MODEL_WEIGHTS_SCAN_NAME,
    MODEL_WEIGHTS_SCAN_TYPE,
    ModelRegistryDependencies,
    job_input_error,
    resolve_job_actor,
    safe_resolve_subdir,
)
from rdp.jobs.registry import JobDefinition
from rdp.jobs.types import ExecutionMode, JobProgress, RecoveryMode
from rdp.models.models import ModelArchitectureRow, ModelSettingsRow, ModelWeightRow
from rdp.models.schemas import WeightKind
from rdp.models.service import resolve_arch_weights_rel_dir
from rdp.storage_access.models import StorageRootRow, StorageUsageKind
from rdp.storage_access.reserved import (
    HIDDEN_OR_TRASH_PREFIXES,
    is_in_progress_marker,
    normalize_ignore_rel_path,
)

_WEIGHT_USAGES = frozenset({StorageUsageKind.MODEL_WEIGHTS.value, StorageUsageKind.MIXED.value})
# 跳过 NAS 与系统保留目录，不把回收站或缓存误识别为模型权重。
_SKIPPED_SYSTEM_DIRS = frozenset({"lost+found", "@eaDir", "__pycache__"})
# 除平台共用进行中标记外，额外识别 rsync/通用临时文件后缀与目录名。
_EXTRA_TEMP_NAMES = frozenset({".rsync-partial", ".rsync-tmp"})
_EXTRA_TEMP_SUFFIXES = (".tmp", ".part", ".aria2", ".incomplete", ".partial")
# 每遍历 16 个内部条目或目录触发一次取消/进展脉冲，确保 NFS 关闭 READDIRPLUS 逐项 stat 时脉冲间隔仍 < 1s。
_CHECKPOINT_STRIDE = 16
# 限制单个一级权重目录内部递归深度上限，防止异常深层目录树消耗无界描述符。
MAX_DIRECTORY_DEPTH = 64
# 状态目录下权重扫描快照保留策略：至少保留最新 20 份，清理超过 7 天的历史快照；单份读取上限 32 MiB。
_SNAPSHOT_KEEP_NEWEST = 20
_SNAPSHOT_RETENTION_S = 7 * 86_400
_MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024


def _is_valid_utf8(value: str) -> bool:
    """检查路径分量是否为合法 UTF-8（不含 surrogateescape 孤立代理码点）。"""
    try:
        value.encode("utf-8")
        return True
    except UnicodeEncodeError:
        return False


def _sanitize_utf8(value: str) -> str:
    """将含孤立代理码点的字符串可逆转义为合法 UTF-8 展示文本，防止 JSON 序列化或入库崩溃。"""
    try:
        value.encode("utf-8")
        return value
    except UnicodeEncodeError:
        return value.encode("utf-8", "backslashreplace").decode("utf-8")


class ScanModelWeightsParameters(BaseModel):
    """模型权重一层扫描作业参数（支持按 arch_id 扫描架构目录或按存储根/子目录扫描独立模型）。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)

    arch_id: int | None = Field(default=None, strict=True, ge=1)
    storage_root_name: str | None = Field(default=None, min_length=1, max_length=64)
    base_rel_dir: str | None = Field(default=None, max_length=512)
    auto_register: bool = False
    default_weight_kind: WeightKind = "other"


class WeightsScanCandidate(BaseModel):
    """磁盘上已存在但尚未在台账登记的第 1 层一级权重目录候选。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    storage_rel_path: str
    full_disk_path: str
    size_bytes: int = Field(ge=0)
    file_count: int = Field(ge=0)
    disk_status: Literal["present", "transferring"]
    transferring_reason: str | None = None
    latest_mtime: AwareDatetime | None = None


class WeightsScanSnapshot(BaseModel):
    """最近一次权重扫描作业输出的结构化快照（保存于状态目录供前端预览一键入账）。"""

    model_config = ConfigDict(frozen=True, extra="forbid")

    job_id: int
    arch_id: int | None = None
    arch_slug: str = "standalone"
    storage_root_name: str
    weights_base_rel_dir: str
    scanned_at: AwareDatetime
    root_online: bool
    dir_exists: bool
    existing_updated: int = Field(ge=0)
    missing_marked: int = Field(ge=0)
    transferring_count: int = Field(ge=0)
    auto_registered_count: int = Field(ge=0)
    bare_file_count: int = Field(default=0, ge=0)
    unregistered_candidates: tuple[WeightsScanCandidate, ...] = ()


@dataclass(frozen=True)
class DirObservation:
    """单个一级子目录的只读统计与传输中探测结果。"""

    rel_name: str
    full_path: Path
    size_bytes: int
    file_count: int
    disk_status: Literal["present", "transferring"]
    transferring_reason: str | None
    latest_mtime: datetime | None


@dataclass(frozen=True)
class _ScanTarget:
    """从数据库读取并校验通过的权重扫描目标配置（支持架构目录或独立模型目录）。"""

    arch_id: int | None
    arch_slug: str | None
    arch_name: str
    spec_version: int | None
    root_name: str
    root_path: Path
    weights_rel: str


def _arch_weight_clause(arch_id: int | None):
    """构造按架构编号或独立模型（arch_id IS NULL）匹配的 SQLAlchemy 条件。"""
    return (
        ModelWeightRow.arch_id.is_(None) if arch_id is None else ModelWeightRow.arch_id == arch_id
    )


def _scan_target_diag_object(arch_id: int | None, root_name: str) -> DiagnosticObject:
    """构造权重扫描诊断的目标对象引用。"""
    if arch_id is not None:
        return DiagnosticObject(key="arch_id", value=str(arch_id))
    return DiagnosticObject(key="storage_root", value=root_name)


@dataclass(frozen=True)
class ScanModelWeightsExecutor:
    """绑定 Worker 依赖的权重一层扫描执行器；Web 侧传 None。"""

    dependencies: ModelRegistryDependencies | None

    def execute(self, context: ExecutionContext) -> None:
        """执行一级子目录扫描、传输中防呆、已有权重同步及候选快照落盘。"""
        deps = self.dependencies
        params = context.parameters
        if (
            deps is None
            or not isinstance(params, ScanModelWeightsParameters)
            or context.mode not in {ExecutionMode.FRESH, ExecutionMode.RESTART}
        ):
            raise DefectError()

        context.reporter.check_cancelled()
        target = _load_scan_target(deps, params)

        status = deps.storage.check(target.root_name, checkpoint=context.reporter.check_cancelled)
        scanned_at = ensure_utc(context.clock.now())
        if not status.online:
            self._handle_offline(
                context=context,
                deps=deps,
                params=params,
                target=target,
                scanned_at=scanned_at,
                reason_text=(
                    OFFLINE_REASON_LABELS[status.reason]
                    if status.reason is not None
                    else "存储根离线"
                ),
            )
            return

        timeout_s = float(deps.storage.options.access_timeout_s)
        listing = _run_root_stage(
            root_name=target.root_name,
            timeout_s=timeout_s,
            checkpoint=context.reporter.check_cancelled,
            action=lambda pulse: _probe_and_list_weights_dir(
                target.root_path, target.weights_rel, pulse=pulse
            ),
        )
        if listing is None:
            self._handle_offline(
                context=context,
                deps=deps,
                params=params,
                target=target,
                scanned_at=scanned_at,
                reason_text=OFFLINE_REASON_LABELS[OfflineReason.TIMEOUT],
            )
            return
        dir_exists, top_dirs, bare_file_count, invalid_utf8_dirs = listing
        if not dir_exists:
            self._handle_missing_dir(
                context=context,
                deps=deps,
                params=params,
                arch_slug=target.arch_slug or "standalone",
                root_name=target.root_name,
                weights_rel=target.weights_rel,
                scanned_at=scanned_at,
            )
            return

        context.reporter.report(
            JobProgress(
                stage_index=1,
                stage_count=2,
                stage_name=f"开始扫描一级权重目录（共 {len(top_dirs)} 个）",
                done=0,
                total=max(len(top_dirs), 1),
                unit="目录",
                total_items=0,
                failed_items=0,
                warning_count=0,
            )
        )
        scanned = _scan_first_level_dirs(
            top_dirs=top_dirs,
            now_ts=scanned_at.timestamp(),
            grace_s=deps.transferring_grace_s,
            context=context,
            root_name=target.root_name,
            timeout_s=timeout_s,
        )
        if scanned is None:
            # 扫描中途 NFS 挂死超时：平滑降级为离线保留历史统计，不抛未捕获异常破坏已有大小。
            self._handle_offline(
                context=context,
                deps=deps,
                params=params,
                target=target,
                scanned_at=scanned_at,
                reason_text=OFFLINE_REASON_LABELS[OfflineReason.TIMEOUT],
                mid_scan_counts=(max(len(top_dirs), 1), len(top_dirs)),
            )
            return
        observations = scanned
        snapshot = _build_scan_snapshot(
            deps=deps,
            job_id=context.job_id,
            params=params,
            target=target,
            scanned_at=scanned_at,
            observations=observations,
            bare_file_count=bare_file_count,
        )
        snapshot_path = write_weights_scan_snapshot(deps.paths, snapshot)
        context.save_on_success(
            _build_commit_scan_callback(
                job_id=context.job_id,
                params=params,
                target=target,
                scanned_at=scanned_at,
                observations=observations,
            )
        )
        context.reporter.artifact(str(snapshot_path))
        _report_scan_completion(
            context=context,
            arch_id=params.arch_id,
            root_name=target.root_name,
            total_dirs=len(top_dirs),
            snapshot=snapshot,
            invalid_utf8_dirs=invalid_utf8_dirs,
        )

    def _handle_offline(
        self,
        *,
        context: ExecutionContext,
        deps: ModelRegistryDependencies,
        params: ScanModelWeightsParameters,
        target: _ScanTarget,
        scanned_at: datetime,
        reason_text: str,
        mid_scan_counts: tuple[int, int] | None = None,
    ) -> None:
        """存储根离线时仅标记 offline 并保留既有大小与文件数，绝不误判为缺失。"""
        arch_slug = target.arch_slug or "standalone"
        root_name = target.root_name
        weights_rel = target.weights_rel
        snapshot = WeightsScanSnapshot(
            job_id=context.job_id,
            arch_id=params.arch_id,
            arch_slug=arch_slug,
            storage_root_name=root_name,
            weights_base_rel_dir=weights_rel,
            scanned_at=scanned_at,
            root_online=False,
            dir_exists=False,
            existing_updated=0,
            missing_marked=0,
            transferring_count=0,
            auto_registered_count=0,
            unregistered_candidates=(),
        )

        def _commit_offline(session: Session) -> None:
            if params.arch_id is not None:
                arch_row = session.get(ModelArchitectureRow, params.arch_id)
                if arch_row is not None:
                    arch_row.dir_status = "offline"
                    arch_row.dir_checked_at = scanned_at
            stmt = select(ModelWeightRow).where(
                _arch_weight_clause(params.arch_id),
                ModelWeightRow.storage_root_name == root_name,
            )
            if params.arch_id is None:
                stmt = stmt.where(ModelWeightRow.base_rel_dir == weights_rel)
            for row in session.scalars(stmt):
                row.disk_status = "offline"
                row.updated_at = scanned_at

        snapshot_path = write_weights_scan_snapshot(deps.paths, snapshot)
        context.save_on_success(_commit_offline)
        context.reporter.artifact(str(snapshot_path))
        context.reporter.diagnostic(
            Diagnostic(
                level=DiagnosticLevel.WARNING,
                category=DiagnosticCategory.EXTERNAL,
                stage="扫描模型权重",
                source="平台",
                objects=(DiagnosticObject(key="storage_root", value=root_name),),
                rule="model_weights.root_offline",
                actual=f"权重存储根「{root_name}」离线（{reason_text}），已保留原有大小统计",
                expected="存储根在线且挂载正常",
                consequence="已有权重标记为 offline，未修改大小与文件计数",
                next_step="恢复挂载后重新触发权重扫描",
            )
        )
        if mid_scan_counts is not None:
            prior_total_items, prior_warnings = mid_scan_counts
            context.reporter.report(
                JobProgress(
                    stage_index=2,
                    stage_count=2,
                    stage_name="存储根离线，已保留历史大小",
                    done=1,
                    total=1,
                    unit="存储根",
                    total_items=max(1, prior_total_items),
                    failed_items=0,
                    warning_count=max(1, prior_warnings + 1),
                )
            )
        else:
            context.reporter.report(
                JobProgress(
                    stage_index=1,
                    stage_count=1,
                    stage_name="存储根离线，已保留历史大小",
                    done=1,
                    total=1,
                    unit="存储根",
                    total_items=1,
                    failed_items=0,
                    warning_count=1,
                )
            )

    def _handle_missing_dir(
        self,
        *,
        context: ExecutionContext,
        deps: ModelRegistryDependencies,
        params: ScanModelWeightsParameters,
        arch_slug: str,
        root_name: str,
        weights_rel: str,
        scanned_at: datetime,
    ) -> None:
        """存储根在线但架构权重目录尚不存在时，标记目录与既有权重为 missing。"""
        with session_scope(deps.engine, read_only=True) as session:
            existing_count = len(
                tuple(
                    session.scalars(
                        select(ModelWeightRow.weight_id).where(
                            _arch_weight_clause(params.arch_id),
                            ModelWeightRow.storage_root_name == root_name,
                            ModelWeightRow.base_rel_dir == weights_rel,
                        )
                    )
                )
            )
        snapshot = WeightsScanSnapshot(
            job_id=context.job_id,
            arch_id=params.arch_id,
            arch_slug=arch_slug,
            storage_root_name=root_name,
            weights_base_rel_dir=weights_rel,
            scanned_at=scanned_at,
            root_online=True,
            dir_exists=False,
            existing_updated=0,
            missing_marked=existing_count,
            transferring_count=0,
            auto_registered_count=0,
            unregistered_candidates=(),
        )

        def _commit_missing(session: Session) -> None:
            if params.arch_id is not None:
                arch_row = session.get(ModelArchitectureRow, params.arch_id)
                if arch_row is not None:
                    arch_row.dir_status = "missing"
                    arch_row.dir_checked_at = scanned_at
            for row in session.scalars(
                select(ModelWeightRow).where(
                    _arch_weight_clause(params.arch_id),
                    ModelWeightRow.storage_root_name == root_name,
                    ModelWeightRow.base_rel_dir == weights_rel,
                )
            ):
                row.disk_status = "missing"
                row.size_checked_at = scanned_at
                row.updated_at = scanned_at

        snapshot_path = write_weights_scan_snapshot(deps.paths, snapshot)
        context.save_on_success(_commit_missing)
        context.reporter.artifact(str(snapshot_path))
        context.reporter.diagnostic(
            Diagnostic(
                level=DiagnosticLevel.WARNING,
                category=DiagnosticCategory.INPUT,
                stage="扫描模型权重",
                source="平台",
                objects=(_scan_target_diag_object(params.arch_id, root_name),),
                rule="model_weights.dir_missing",
                actual=f"权重目录尚不存在：{weights_rel or '/'}",
                expected="先创建目标目录或放入一级权重目录后再执行扫描",
                consequence="本次扫描未发现一级权重目录",
                next_step="确认存储根与相对目录存在后再执行扫描",
            )
        )
        context.reporter.report(
            JobProgress(
                stage_index=1,
                stage_count=1,
                stage_name="架构权重目录不存在",
                done=1,
                total=1,
                unit="目录",
                total_items=1,
                failed_items=0,
                warning_count=1,
            )
        )


def _normalize_standalone_scan_rel_dir(raw: str | None) -> str:
    """规范化独立模型扫描相对子目录；空串表示直接扫描存储根顶层。"""
    if raw is None:
        return ""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    try:
        return normalize_ignore_rel_path(cleaned)
    except Exception as error:
        raise job_input_error(
            stage="扫描模型权重",
            field="base_rel_dir",
            actual=f"独立模型扫描子目录路径非法：{raw}",
            expected="不含前导 /、.. 或控制字符的规范相对路径",
        ) from error


def _load_scan_target(
    deps: ModelRegistryDependencies, params: ScanModelWeightsParameters
) -> _ScanTarget:
    """校验架构或独立模型存储根配置并返回不可变扫描目标。"""
    with session_scope(deps.engine, read_only=True) as session:
        if params.arch_id is not None:
            arch = session.get(ModelArchitectureRow, params.arch_id)
            if arch is None:
                raise job_input_error(
                    stage="扫描模型权重",
                    field="arch_id",
                    actual=f"模型架构 #{params.arch_id} 不存在",
                    expected="已登记的模型架构编号",
                )
            weights_rel = resolve_arch_weights_rel_dir(arch.base_rel_dir, arch.weights_rel_dir)
            if not arch.storage_root_name or not weights_rel:
                raise job_input_error(
                    stage="扫描模型权重",
                    field="storage_root_name",
                    actual=f"模型架构「{arch.name}」尚未绑定权重存储根与基础目录",
                    expected="已配置权重存储根与目录的模型架构",
                )
            target_root_name = arch.storage_root_name
            arch_slug: str | None = arch.slug
            arch_name = arch.name
            spec_version: int | None = arch.spec_version
        else:
            settings = session.get(ModelSettingsRow, 1)
            raw_root = params.storage_root_name.strip() if params.storage_root_name else None
            target_root_name = raw_root or (
                settings.default_storage_root_name if settings is not None else None
            )
            if not target_root_name:
                raise job_input_error(
                    stage="扫描模型权重",
                    field="storage_root_name",
                    actual="独立模型扫描未指定权重存储根，且尚未配置全局默认权重存储根",
                    expected="指定有效的模型权重存储根名称",
                )
            weights_rel = (
                _normalize_standalone_scan_rel_dir(params.base_rel_dir)
                if params.base_rel_dir is not None
                else _normalize_standalone_scan_rel_dir(
                    settings.default_base_rel_dir if settings is not None else None
                )
            )
            arch_slug = None
            arch_name = "独立模型"
            spec_version = None

        root = session.get(StorageRootRow, target_root_name)
        if root is None:
            raise job_input_error(
                stage="扫描模型权重",
                field="storage_root_name",
                actual=f"存储根「{target_root_name}」不存在",
                expected="已登记的动态存储根",
            )
        if root.usage_kind not in _WEIGHT_USAGES:
            raise job_input_error(
                stage="扫描模型权重",
                field="storage_root_name",
                actual=f"存储根「{root.name}」用途为 {root.usage_kind}，不允许扫描权重",
                expected="usage_kind 为 model_weights 或 mixed 的存储根",
            )
        if params.auto_register and not root.writable:
            raise job_input_error(
                stage="扫描模型权重",
                field="auto_register",
                actual=f"存储根「{root.name}」为只读，无法自动登记写入新权重",
                expected="writable=True 的权重存储根或关闭 auto_register",
            )
        return _ScanTarget(
            arch_id=params.arch_id,
            arch_slug=arch_slug,
            arch_name=arch_name,
            spec_version=spec_version,
            root_name=root.name,
            root_path=Path(root.path),
            weights_rel=weights_rel,
        )


def _run_root_stage[TResult](
    *,
    root_name: str,
    timeout_s: float,
    checkpoint: Callable[[], None],
    action: Callable[[Callable[[], None]], TResult],
    on_poll: Callable[[], None] | None = None,
) -> TResult | None:
    """在带 _StallMonitor 脉冲的守护线程内执行存储根目录扫描，单步停滞超时返回 None 交外层降级离线。"""
    completed = Event()
    abandoned = Event()
    monitor = StallMonitor()
    outcomes: list[TResult | BaseException] = []

    def pulse() -> None:
        if abandoned.is_set():
            raise InterruptedError("权重目录扫描已因超时或取消放弃")
        monitor.begin(0)

    def run() -> None:
        try:
            pulse()
            outcomes.append(action(pulse))
        except InterruptedError:
            pass
        except BaseException as error:
            outcomes.append(error)
        finally:
            monitor.end(0)
            completed.set()

    monitor.begin(0)
    Thread(
        target=copy_context().run,
        args=(run,),
        daemon=True,
        name=f"storage-{root_name}-weights",
    ).start()
    try:
        while not completed.wait(STORAGE_CHECKPOINT_INTERVAL_S):
            checkpoint()
            if on_poll is not None:
                on_poll()
            if monitor.is_stalled(time.monotonic(), timeout_s):
                abandoned.set()
                return None
        checkpoint()
        if on_poll is not None:
            on_poll()
    finally:
        abandoned.set()

    if not outcomes:
        return None
    item = outcomes[0]
    if isinstance(item, OSError):
        return None
    if isinstance(item, BaseException):
        raise item
    return item


def _probe_and_list_weights_dir(
    root_path: Path,
    weights_rel: str,
    *,
    pulse: Callable[[], None],
) -> tuple[bool, list[Path], int, tuple[str, ...]]:
    """在停滞监控线程内安全解析权重根目录并枚举第 1 层子目录（不再做全目录无条件 stat 刷新）。"""
    pulse()
    weights_dir = (
        root_path
        if weights_rel == ""
        else safe_resolve_subdir(root_path, weights_rel, create_missing=False, stage="扫描模型权重")
    )
    pulse()
    if weights_dir.is_symlink() or not os.path.lexists(weights_dir) or not weights_dir.is_dir():
        return False, [], 0, ()
    invalid_utf8: list[str] = []
    top_dirs, bare_file_count = _list_first_level_dirs(
        weights_dir, pulse=pulse, invalid_utf8_names=invalid_utf8
    )
    return True, top_dirs, bare_file_count, tuple(invalid_utf8)


def _scan_first_level_dirs(
    *,
    top_dirs: list[Path],
    now_ts: float,
    grace_s: float,
    context: ExecutionContext,
    root_name: str,
    timeout_s: float,
) -> list[DirObservation] | None:
    """在停滞监控线程内逐个测量一级权重子目录，并由主线程安全消费队列上报进度。"""
    if not top_dirs:
        return []
    observations: list[DirObservation] = []
    total_dirs = len(top_dirs)
    finished_queue: SimpleQueue[tuple[int, DirObservation]] = SimpleQueue()

    def drain_progress() -> None:
        while True:
            try:
                index, obs = finished_queue.get_nowait()
            except Empty:
                break
            observations.append(obs)
            context.reporter.report(
                JobProgress(
                    stage_index=1,
                    stage_count=2,
                    stage_name="统计一级权重目录",
                    done=index,
                    total=max(total_dirs, 1),
                    unit="目录",
                    total_items=index,
                    failed_items=0,
                    warning_count=sum(
                        1 for item in observations if item.disk_status == "transferring"
                    ),
                )
            )

    def scan_all(pulse: Callable[[], None]) -> bool:
        for index, subdir in enumerate(top_dirs, start=1):
            pulse()
            obs = measure_weight_dir(
                subdir,
                now_ts=now_ts,
                grace_s=grace_s,
                checkpoint=pulse,
            )
            finished_queue.put((index, obs))
        return True

    ok = _run_root_stage(
        root_name=root_name,
        timeout_s=timeout_s,
        checkpoint=context.reporter.check_cancelled,
        action=scan_all,
        on_poll=drain_progress,
    )
    if ok is None:
        return None
    drain_progress()
    return observations


def _collect_occupied_child_dirs(session: Session, root_name: str, weights_rel: str) -> set[str]:
    """收集目标目录下一级已被其他架构或分类子目录占用的子目录名，避免在顶层扫描时误判为单个权重。"""
    occupied: set[str] = set()
    prefix = f"{weights_rel}/" if weights_rel else ""
    for row in session.scalars(
        select(ModelWeightRow).where(ModelWeightRow.storage_root_name == root_name)
    ):
        if row.base_rel_dir == weights_rel:
            occupied.add(row.storage_rel_path)
        elif row.base_rel_dir.startswith(prefix):
            rest = row.base_rel_dir[len(prefix) :]
            first_seg = rest.split("/", 1)[0]
            if first_seg:
                occupied.add(first_seg)
    for arch in session.scalars(
        select(ModelArchitectureRow).where(ModelArchitectureRow.storage_root_name == root_name)
    ):
        eff = resolve_arch_weights_rel_dir(arch.base_rel_dir, arch.weights_rel_dir)
        for rel in (arch.base_rel_dir, eff):
            if not rel:
                continue
            if not prefix:
                occupied.add(rel.split("/", 1)[0])
            elif rel.startswith(prefix):
                first_seg = rel[len(prefix) :].split("/", 1)[0]
                if first_seg:
                    occupied.add(first_seg)
    return occupied


def _build_scan_snapshot(
    *,
    deps: ModelRegistryDependencies,
    job_id: int,
    params: ScanModelWeightsParameters,
    target: _ScanTarget,
    scanned_at: datetime,
    observations: list[DirObservation],
    bare_file_count: int,
) -> WeightsScanSnapshot:
    """结合数据库既有登记计算未登记候选目录与状态计数快照。"""
    obs_by_rel = {item.rel_name: item for item in observations}
    with session_scope(deps.engine, read_only=True) as session:
        existing_rels = {
            row.storage_rel_path
            for row in session.scalars(
                select(ModelWeightRow).where(
                    _arch_weight_clause(params.arch_id),
                    ModelWeightRow.storage_root_name == target.root_name,
                    ModelWeightRow.base_rel_dir == target.weights_rel,
                )
            )
        }
        occupied_dirs = (
            _collect_occupied_child_dirs(session, target.root_name, target.weights_rel)
            if params.arch_id is None
            else existing_rels
        )
    existing_updated = sum(1 for rel in existing_rels if rel in obs_by_rel)
    missing_marked = len(existing_rels) - existing_updated
    auto_registered = 0
    unregistered: list[WeightsScanCandidate] = []
    for obs in observations:
        if obs.rel_name in existing_rels or obs.rel_name in occupied_dirs:
            continue
        if params.auto_register:
            auto_registered += 1
        else:
            unregistered.append(
                WeightsScanCandidate(
                    storage_rel_path=_sanitize_utf8(obs.rel_name),
                    full_disk_path=_sanitize_utf8(str(obs.full_path)),
                    size_bytes=obs.size_bytes,
                    file_count=obs.file_count,
                    disk_status=obs.disk_status,
                    transferring_reason=obs.transferring_reason,
                    latest_mtime=obs.latest_mtime,
                )
            )
    return WeightsScanSnapshot(
        job_id=job_id,
        arch_id=params.arch_id,
        arch_slug=target.arch_slug or "standalone",
        storage_root_name=target.root_name,
        weights_base_rel_dir=target.weights_rel,
        scanned_at=scanned_at,
        root_online=True,
        dir_exists=True,
        existing_updated=existing_updated,
        missing_marked=missing_marked,
        transferring_count=sum(1 for item in observations if item.disk_status == "transferring"),
        auto_registered_count=auto_registered,
        bare_file_count=bare_file_count,
        unregistered_candidates=tuple(unregistered),
    )


def _build_commit_scan_callback(
    *,
    job_id: int,
    params: ScanModelWeightsParameters,
    target: _ScanTarget,
    scanned_at: datetime,
    observations: list[DirObservation],
) -> Callable[[Session], None]:
    """构造在终态事务内原子落库权重状态、可选自动入账与审计日志的回调。"""
    obs_by_rel = {item.rel_name: item for item in observations}

    def _commit_scan(session: Session) -> None:
        actor = resolve_job_actor(session, job_id)
        if params.arch_id is not None:
            arch_row = session.get(ModelArchitectureRow, params.arch_id)
            if arch_row is not None:
                arch_row.dir_status = "ready"
                arch_row.dir_checked_at = scanned_at
        existing_rows = tuple(
            session.scalars(
                select(ModelWeightRow).where(
                    _arch_weight_clause(params.arch_id),
                    ModelWeightRow.storage_root_name == target.root_name,
                    ModelWeightRow.base_rel_dir == target.weights_rel,
                )
            )
        )
        by_rel = {row.storage_rel_path: row for row in existing_rows}
        used_names = {
            row.name
            for row in session.scalars(
                select(ModelWeightRow).where(_arch_weight_clause(params.arch_id))
            )
        }
        occupied_dirs = (
            _collect_occupied_child_dirs(session, target.root_name, target.weights_rel)
            if params.arch_id is None
            else set(by_rel)
        )
        for rel, row in by_rel.items():
            obs_item = obs_by_rel.get(rel)
            if obs_item is not None:
                row.disk_status = obs_item.disk_status
                row.size_bytes = obs_item.size_bytes
                row.file_count = obs_item.file_count
            else:
                row.disk_status = "missing"
            row.size_checked_at = scanned_at
            row.updated_at = scanned_at

        if params.auto_register:
            for obs_item in observations:
                if obs_item.rel_name in by_rel or obs_item.rel_name in occupied_dirs:
                    continue
                unique_name = _pick_unique_weight_name(obs_item.rel_name, used_names)
                used_names.add(unique_name)
                new_row = ModelWeightRow(
                    arch_id=params.arch_id,
                    name=unique_name,
                    storage_root_name=target.root_name,
                    base_rel_dir=target.weights_rel,
                    storage_rel_path=obs_item.rel_name,
                    size_bytes=obs_item.size_bytes,
                    file_count=obs_item.file_count,
                    size_checked_at=scanned_at,
                    description=None,
                    weight_kind=params.default_weight_kind,
                    dataset_ids_json=[],
                    disk_status=obs_item.disk_status,
                    status="active",
                    created_by_id=actor.account_id,
                    created_by_name=actor.name,
                    created_at=scanned_at,
                    updated_by_id=actor.account_id,
                    updated_by_name=actor.name,
                    updated_at=scanned_at,
                )
                session.add(new_row)
                session.flush()
                storage_path = (
                    f"{target.weights_rel}/{obs_item.rel_name}"
                    if target.weights_rel
                    else obs_item.rel_name
                )
                append_operation(
                    session,
                    OperationEvent(
                        occurred_at=scanned_at,
                        actor=actor,
                        operation=OperationType.CREATE_MODEL_WEIGHT,
                        target=ObjectRef("model_weight", str(new_row.weight_id), unique_name[:64]),
                        result=OperationResult.SUCCESS,
                        failure_category=None,
                        context=OPS_AUDIT_CONTEXT,
                        details=OperationDetails(
                            before=AuditValues(),
                            after=AuditValues(
                                arch_slug=target.arch_slug,
                                storage_root_name=target.root_name,
                                storage_path=storage_path[:512],
                                weight_kind=params.default_weight_kind,
                                dataset_count=0,
                            ),
                        ),
                    ),
                )

        if params.arch_id is not None and target.arch_slug is not None:
            append_operation(
                session,
                OperationEvent(
                    occurred_at=scanned_at,
                    actor=actor,
                    operation=OperationType.UPDATE_MODEL_ARCHITECTURE,
                    target=ObjectRef(
                        "model_architecture", str(params.arch_id), target.arch_name[:64]
                    ),
                    result=OperationResult.SUCCESS,
                    failure_category=None,
                    context=OPS_AUDIT_CONTEXT,
                    details=OperationDetails(
                        before=AuditValues(
                            arch_slug=target.arch_slug, storage_root_name=target.root_name
                        ),
                        after=AuditValues(
                            arch_slug=target.arch_slug,
                            storage_root_name=target.root_name,
                            storage_path=target.weights_rel[:512] if target.weights_rel else None,
                            spec_version=target.spec_version,
                        ),
                    ),
                ),
            )

    return _commit_scan


def _report_scan_completion(
    *,
    context: ExecutionContext,
    arch_id: int | None,
    root_name: str,
    total_dirs: int,
    snapshot: WeightsScanSnapshot,
    invalid_utf8_dirs: Sequence[str] = (),
) -> None:
    """写入裸文件与非法 UTF-8 目录告警，并上报权重扫描最终进度。"""
    warnings = (
        snapshot.transferring_count
        + (1 if snapshot.bare_file_count > 0 else 0)
        + (1 if invalid_utf8_dirs else 0)
    )
    target_obj = _scan_target_diag_object(arch_id, root_name)
    if invalid_utf8_dirs:
        context.reporter.diagnostic(
            Diagnostic(
                level=DiagnosticLevel.WARNING,
                category=DiagnosticCategory.INPUT,
                stage="扫描模型权重",
                source="平台",
                objects=(
                    target_obj,
                    DiagnosticObject(key="sample_dir", value=invalid_utf8_dirs[0]),
                ),
                rule="model_weights.invalid_utf8_ignored",
                actual=(
                    f"权重根目录下存在 {len(invalid_utf8_dirs)} 个非 UTF-8 编码的一级子目录"
                    f"（示例：{invalid_utf8_dirs[0]}），已跳过登记"
                ),
                expected="权重一级子目录名应为合法 UTF-8 文本",
                consequence="非 UTF-8 目录不会进入候选预览或自动入账，避免污染数据库与 JSON 快照",
                next_step="将该目录重命名为合法 UTF-8 名称后重新触发扫描",
            )
        )
    if snapshot.bare_file_count > 0:
        context.reporter.diagnostic(
            Diagnostic(
                level=DiagnosticLevel.WARNING,
                category=DiagnosticCategory.INPUT,
                stage="扫描模型权重",
                source="平台",
                objects=(target_obj,),
                rule="model_weights.bare_files_ignored",
                actual=f"权重根目录下存在 {snapshot.bare_file_count} 个未归入子目录的裸文件，已按规范忽略",
                expected="每个独立权重应放置在权重目录的第 1 层一级子目录内",
                consequence="裸文件不会建立权重台账记录",
                next_step="如需纳入管理请将其整理到独立一级子目录中再重扫",
            )
        )
    context.reporter.report(
        JobProgress(
            stage_index=2,
            stage_count=2,
            stage_name=(
                f"权重扫描完成：{total_dirs} 个一级目录、"
                f"{len(snapshot.unregistered_candidates)} 个待登记候选"
            ),
            done=max(total_dirs, 1),
            total=max(total_dirs, 1),
            unit="目录",
            total_items=max(total_dirs, 1),
            failed_items=0,
            warning_count=warnings,
        )
    )


def _list_first_level_dirs(
    weights_dir: Path,
    *,
    pulse: Callable[[], None] = lambda: None,
    invalid_utf8_names: list[str] | None = None,
) -> tuple[list[Path], int]:
    """严格只列举第 1 层直接真实子目录（不跟随软链、跳过隐藏/系统与非 UTF-8 目录），同时统计裸文件数。"""
    dirs: list[Path] = []
    bare_files = 0
    visited = 0
    with scan_directory(weights_dir) as entries:
        for entry in entries:
            visited += 1
            if visited % _CHECKPOINT_STRIDE == 0:
                pulse()
            name = entry.name
            if name.startswith(HIDDEN_OR_TRASH_PREFIXES) or name in _SKIPPED_SYSTEM_DIRS:
                continue
            if entry.is_symlink():
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if not _is_valid_utf8(name):
                        if invalid_utf8_names is not None:
                            invalid_utf8_names.append(_sanitize_utf8(name))
                        continue
                    dirs.append(weights_dir / name)
                elif entry.is_file(follow_symlinks=False):
                    bare_files += 1
            except OSError:
                continue
    dirs.sort(key=lambda item: item.name)
    return dirs, bare_files


def _is_transfer_temp_name(name: str) -> bool:
    """识别常见传输中临时文件或 rsync/aria2 残留标记。"""
    lower = name.lower()
    return (
        is_in_progress_marker(name)
        or name in _EXTRA_TEMP_NAMES
        or lower.endswith(_EXTRA_TEMP_SUFFIXES)
        or name.startswith(".~tmp~")
    )


def measure_weight_dir(
    subdir: Path,
    *,
    now_ts: float,
    grace_s: float,
    checkpoint: Callable[[], None],
) -> DirObservation:
    """只读有界递归统计单个一级权重目录的总大小、文件数、最新 mtime 与传输中临时标记。"""
    total_size = 0
    file_count = 0
    latest_mtime_s: float | None = None
    temp_marker: str | None = None
    visited = 0
    checkpoint()

    try:
        root_st = subdir.lstat()
        latest_mtime_s = root_st.st_mtime
    except OSError:
        pass

    stack: list[tuple[Path, int]] = [(subdir, 0)]
    while stack:
        current, depth = stack.pop()
        visited += 1
        if visited % _CHECKPOINT_STRIDE == 0:
            checkpoint()
        try:
            with scan_directory(current) as entries:
                for entry in entries:
                    visited += 1
                    if visited % _CHECKPOINT_STRIDE == 0:
                        checkpoint()
                    if temp_marker is None and _is_transfer_temp_name(entry.name):
                        temp_marker = _sanitize_utf8(entry.name)
                    if entry.is_symlink():
                        continue
                    try:
                        info = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if latest_mtime_s is None or info.st_mtime > latest_mtime_s:
                        latest_mtime_s = info.st_mtime
                    if stat.S_ISDIR(info.st_mode):
                        if depth < MAX_DIRECTORY_DEPTH:
                            stack.append((current / entry.name, depth + 1))
                    elif stat.S_ISREG(info.st_mode):
                        total_size += info.st_size
                        file_count += 1
        except OSError:
            continue

    disk_status: Literal["present", "transferring"] = "present"
    reason: str | None = None
    if temp_marker is not None:
        disk_status = "transferring"
        reason = f"目录内存在传输中临时文件或目录：{temp_marker}"
    elif latest_mtime_s is not None and grace_s > 0 and (now_ts - latest_mtime_s) < grace_s:
        age = max(0, int(now_ts - latest_mtime_s))
        disk_status = "transferring"
        reason = f"目录内存在 {age} 秒前修改的文件（小于 {int(grace_s)} 秒静默阈值）"

    latest_dt = (
        datetime.fromtimestamp(latest_mtime_s, tz=UTC) if latest_mtime_s is not None else None
    )
    return DirObservation(
        rel_name=_sanitize_utf8(subdir.name),
        full_path=subdir,
        size_bytes=total_size,
        file_count=file_count,
        disk_status=disk_status,
        transferring_reason=reason,
        latest_mtime=latest_dt,
    )


def _pick_unique_weight_name(rel_name: str, used_names: set[str]) -> str:
    """为自动入账生成 1-64 字符且同架构内唯一的展示名。"""
    base = rel_name.strip()[:64] or "weight"
    if base not in used_names:
        return base
    for suffix in range(2, 1000):
        tag = f"_{suffix}"
        candidate = f"{base[: 64 - len(tag)]}{tag}"
        if candidate not in used_names:
            return candidate
    return base


def weights_scan_snapshot_path(paths: StatePaths, job_id: int) -> Path:
    """按作业整数编号构造权重扫描快照路径，仅寻址状态目录。"""
    if type(job_id) is not int or job_id < 1:
        raise invalid_field("job_id", "正整数作业编号")
    return paths.nav_previews / f"model-weights-scan-{job_id}.json"


def _prune_old_weights_scan_snapshots(directory: Path) -> None:
    """保留至少最新 20 份权重扫描快照，清理超过 7 天的旧快照文件以防状态目录膨胀。"""
    now_s = time.time()
    candidates: list[tuple[float, Path]] = []
    with suppress(OSError):
        for item in directory.glob("model-weights-scan-*.json"):
            with suppress(OSError):
                st = item.lstat()
                if stat.S_ISREG(st.st_mode):
                    candidates.append((st.st_mtime, item))
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    for index, (mtime_s, path) in enumerate(candidates):
        if index < _SNAPSHOT_KEEP_NEWEST:
            continue
        if (now_s - mtime_s) > _SNAPSHOT_RETENTION_S:
            with suppress(OSError):
                path.unlink(missing_ok=True)


def write_weights_scan_snapshot(paths: StatePaths, snapshot: WeightsScanSnapshot) -> Path:
    """原子写出权重扫描快照 JSON 并顺带修剪过期旧快照，I/O 失败统一转为 ExternalError。"""
    target = weights_scan_snapshot_path(paths, snapshot.job_id)
    temporary: Path | None = None
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        payload = snapshot.model_dump_json()
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=target.parent, prefix=".tmp-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(target)
    except OSError as error:
        raise ExternalError(
            (
                Diagnostic(
                    level=DiagnosticLevel.ERROR,
                    category=DiagnosticCategory.EXTERNAL,
                    stage="扫描模型权重",
                    source="平台",
                    objects=(DiagnosticObject(key="path", value=str(target)),),
                    rule="model_weights.snapshot_write",
                    actual=f"写出权重扫描快照失败：{error}",
                    expected="状态目录可写且磁盘空间充足",
                    consequence="本次权重扫描快照未能持久化",
                    next_step="检查状态目录剩余空间与权限后重试",
                ),
            )
        ) from error
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
    _prune_old_weights_scan_snapshots(target.parent)
    return target


def read_weights_scan_snapshot(paths: StatePaths, job_id: int) -> WeightsScanSnapshot | None:
    """有界读取指定权重扫描作业已发布的结构化快照（上限 32 MiB）；缺失、超限或损坏返回 None。"""
    target = weights_scan_snapshot_path(paths, job_id)
    try:
        raw = read_bytes_limited(target, max_bytes=_MAX_SNAPSHOT_BYTES, retry_delays=())
    except (FileNotFoundError, ValueError, OSError):
        return None
    try:
        return WeightsScanSnapshot.model_validate_json(raw)
    except ValueError:
        return None


def build_weights_scan_definition(
    dependencies: ModelRegistryDependencies | None,
) -> JobDefinition:
    """构造 model_weights_scan 作业定义，Web 侧传 None 仅作提交参数校验。"""
    return JobDefinition(
        type_name=MODEL_WEIGHTS_SCAN_TYPE,
        display_name=MODEL_WEIGHTS_SCAN_NAME,
        parameters_model=ScanModelWeightsParameters,
        recovery_mode=RecoveryMode.RESTART,
        execute=ScanModelWeightsExecutor(dependencies).execute,
        submission_role=Role.MEMBER,
    )

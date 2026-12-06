"""写入作业的统一流水线（worker 写入侧，领域层，M1-07，ADR 0009 的"一个作业的阶段"）。

建链、新增数据集、改指向、字段编辑等写入共用同一份 NavWritePlan 和同一条流水线，
各自只负责生成计划（M1-08、09、10 加预览作业）。本模块不含任何"该不该改"的决策（规范 2.1）：
只按计划执行，并在写锁内先核对预览状态、再落日志、再逐步写入、失败按日志退回。
只写 nav_root 和状态目录，从不写存储根。import 本模块的只能是 worker 一侧（import-linter 合约）。
"""

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

from rdp.audit.types import OPS_AUDIT_CONTEXT, OperationResult
from rdp.infra.actors import ActorRef
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import (
    ConflictError,
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    ExternalError,
    InputError,
)
from rdp.infra.state import StatePaths
from rdp.jobs.datasets import _io
from rdp.jobs.datasets.catalog import SIZING_TYPE
from rdp.jobs.datasets.rescan import (
    RescanDependencies,
    RescanParameters,
    publish_scan,
    scan_navigation,
    scan_storage,
)
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite.atomic import apply_plan, capture_write_state, rollback_journal
from rdp.jobs.navwrite.audit import (
    NavigationAuditFacts,
    append_navigation_audit,
    nav_operation_to_audit,
    navigation_operation_event,
)
from rdp.jobs.navwrite.changes import ArchiveRequest, ChangeOutcome, archive_journal
from rdp.jobs.navwrite.errors import nav_external_error, nav_input_error
from rdp.jobs.navwrite.journal import (
    Journal,
    discard_journal,
    journal_directory,
    write_journal,
)
from rdp.jobs.navwrite.models import (
    ApplyResult,
    MismatchItem,
    MovePathStep,
    NavOperation,
    NavPreview,
    NavWritePlan,
    WriteFileStep,
)
from rdp.jobs.navwrite.policy import AUDIT_DATASET_ID_LIMIT, REMOVED_DIRNAME
from rdp.jobs.navwrite.preview_state import verify_preview_state
from rdp.jobs.navwrite.previews import read_preview
from rdp.jobs.navwrite.snapshot import create_nav_snapshot
from rdp.jobs.policy import JOB_TEXT_MAX_CHARS
from rdp.jobs.records import find_job
from rdp.jobs.service import JobService
from rdp.jobs.types import JobProgress, JobState

logger = logging.getLogger(__name__)
_RULE = "NAV_PIPELINE"
# 写入作业的五个阶段，进度按阶段上报（ADR 0009 的"一个作业的阶段"）。
STAGES = ("核对并写入", "更新索引", "提交统计大小", "记操作日志")
# 单次写入涉及超过 3 个数据集时，串行逐个扫描反而慢于一次全量扫描，自动合并为全量重扫。
_BATCH_REINDEX_FULL_THRESHOLD = 3


@dataclass(frozen=True)
class NavWriteDependencies:
    """写入底座所需的 worker 依赖，由 worker 装配，不通过作业参数注入。

    Attributes:
        rescan: 第 01 张的扫描依赖，提供受管引擎、导航根、存储根登记和只读存储检查器；
            写入后的索引更新复用它，写入底座不另造一套。
        paths: 已初始化的状态布局，含 nav-journal、nav-changes、nav-previews 三个子目录。
        service: 作业服务，用来在写入以后提交统计大小作业（系统身份）。
        timezone: 调度使用的本地时区；None 时由统计入口读取 /etc/localtime。
    """

    rescan: RescanDependencies
    paths: StatePaths
    service: JobService
    timezone: ZoneInfo | None = None


@dataclass(frozen=True)
class LockedWrite:
    """持锁写入段的成功结果。

    Attributes:
        preview: 锁内核对后实际执行的计划；自动大小作业可能只刷新当前信息中的大小字段。
        journal: 已落盘并已归档的写入日志内容（日志目录此时已删除）。
        file_count: 实际写入的文件数。
        link_count: 实际建或改的链接数。
        noop: 计划没有步骤、什么都没写。
        started_at: 开始写入的 UTC 时刻，用于变更记录。
        finished_at: 提交点的 UTC 时刻。
    """

    preview: NavPreview
    journal: Journal | None
    file_count: int
    link_count: int
    noop: bool
    started_at: datetime
    finished_at: datetime


def write_plan_locked(
    context: ExecutionContext,
    dependencies: NavWriteDependencies,
    preview: NavPreview,
    actor: ActorRef,
    *,
    prepare_locked: Callable[[NavPreview], NavPreview] | None = None,
) -> LockedWrite:
    """在导航层写锁内完成核对、落日志、逐步写入、归档和删日志；失败按日志退回。

    Args:
        context: 当前写入作业的执行上下文；write_navigation 提供写锁，写锁只在本函数持有期间占用。
        dependencies: 写入依赖。
        preview: 预览作业保存的结果，其 plan 就是要执行的计划，不重新计算。
        actor: 提交人身份快照，写进变更记录。
        prepare_locked: 锁内准备回调；自动大小作业仅刷新大小字段，人工血缘仅补写作业审计元数据。
            None 保持确认计划不变，不允许在回调中重算人工关系。

    Returns:
        LockedWrite。计划无步骤时 noop 为 True，仍完成预览状态核对，不落日志。

    Raises:
        ConflictError: 导航根或新增分配冲突（写锁内检查，一行都没写，不落日志）；或等写锁超过 300 秒。
        ExternalError: 写入某一步失败：已按日志逆序退回并归档为 rolled_back，作业失败；
            退回时有对不上的项则同时设置恢复失败标记，日志保留，诊断说明导航层可能处于一半新一半旧。
        InputError: 计划与导航根不符，或计划步骤逃逸 nav_root。
        JobCancelledError: 等写锁期间收到取消；持锁期间的取消延后，不打断半次写入。
        WorkerStoppingError: 等写锁期间 worker 停止；持锁期间延后。
        DefectError: 回调非法或程序缺陷。

    Side Effects:
        context.write_navigation(verify, write) 里依次：verify_preview_state → capture_write_state →
        write_journal → apply_plan → archive_journal(COMMITTED) → discard_journal。
        归档和删日志放在锁内，是为了让提交点（变更记录落盘）和锁一致，避免别的作业在这之间改同样的文件，
        崩溃恢复时才不会把"别人的合法修改"误判成两者都不是。失败时 rollback_journal，再归档为 rolled_back 并删日志；
        回滚也失败（对不上的项）时保留日志并 record_recovery_block。只写 nav_root 与状态目录。

    Time Semantics:
        写锁等待上限 NAVIGATION_LOCK_TIMEOUT_S=300 秒；持锁段在 worker 30 秒停止预算内完成。
        顺序固定：核对 → 落日志 → 写入 → 归档 → 删日志；不能颠倒（规范 2.3，ADR 0005）。
    """
    plan = preview.plan
    nav_root = Path(plan.state.nav_root)
    paths = dependencies.paths
    job_id = context.job_id

    def verify() -> None:
        nonlocal preview, plan
        if prepare_locked is not None:
            preview = prepare_locked(preview)
            plan = preview.plan
        # 持写锁之后、落日志之前再核对一次预览状态；取消和停止在保护段内被框架延后，检查点不抛。
        verify_preview_state(nav_root, plan.state, checkpoint=_no_checkpoint)

    def write() -> LockedWrite:
        nonlocal plan, preview
        started = context.clock.now()
        if not plan.steps:
            return LockedWrite(preview, None, 0, 0, True, started, started)
        # 正常执行不再比较预览摘要；日志必须记录实际被覆盖的内容，才能正确回滚。
        plan, images = capture_write_state(nav_root, plan)
        preview = preview.model_copy(update={"plan": plan})
        if plan.operation is NavOperation.SYNC_STORAGE_DATASETS:
            # 批量同步涉及多数据集结构变更，拿锁后、落写入日志前自动留存轻量恢复快照。
            create_nav_snapshot(
                dependencies.rescan.nav_root,
                dependencies.paths.root / "nav-snapshots",
                label=f"job-{context.job_id}",
            )
        journal = write_journal(paths, plan, images, job_id, started)
        current = _InFlight(
            context,
            dependencies,
            preview,
            actor,
            journal,
            journal_directory(paths, job_id),
            started,
        )
        try:
            apply_plan(nav_root, plan, job_id, checkpoint=_no_checkpoint)
            finished = context.clock.now()
            current.archive(ChangeOutcome.COMMITTED, finished)
        except Exception:
            current.roll_back()
            raise
        _discard_after_commit(current.directory)
        return LockedWrite(preview, journal, *_counts(plan), False, started, finished)

    return context.write_navigation(verify, write)


def reindex_after_write(
    context: ExecutionContext,
    rescan: RescanDependencies,
    dataset_ids: tuple[str, ...],
) -> tuple[str, ...]:
    """写入以后在同一个作业里更新受影响数据集的索引（ADR 0006）。

    Args:
        context: 当前写入作业的执行上下文。
        rescan: 扫描依赖。
        dataset_ids: 受影响的永久编号，逐个处理。

    Returns:
        已成功更新索引的编号，按输入顺序。

    Raises:
        ConflictError: 导航锁等待超限，或索引事务竞争。
        ExternalError: 索引事务失败；导航层已经写好，作业记警告；排除原因后手动重新扫描，不回滚导航层。
        JobCancelledError: 阶段间收到取消。
        WorkerStoppingError: 阶段间 worker 停止。

    Side Effects:
        对每个编号以替换了参数的上下文（RescanParameters(dataset_id=…)）调用 scan_navigation、scan_storage、
        publish_scan，复用第 01 张的实现，不另写索引逻辑。每次扫描的第一段和提交复核各自短暂持写锁。

    Time Semantics:
        在 write_plan_locked 返回、写锁已释放之后调用；是 ADR 0009 阶段 4。第二段访问存储根有超时并按离线处理。
    """
    if len(dataset_ids) > _BATCH_REINDEX_FULL_THRESHOLD:
        scoped = replace(context, parameters=RescanParameters(dataset_id=None))
        navigation = scan_navigation(scoped, rescan)
        storage = scan_storage(navigation, rescan, checkpoint=context.reporter.check_cancelled)
        publish_scan(scoped, rescan, navigation, storage)
        return dataset_ids
    done: list[str] = []
    for dataset_id in dataset_ids:
        scoped = replace(context, parameters=RescanParameters(dataset_id=dataset_id))
        try:
            navigation = scan_navigation(scoped, rescan)
        except InputError as error:
            # 移入 已移除/ 且从未进过索引表的数据集在导航与索引两端均不存在，跳过即可，避免误中断后续数据集入库索引。
            if error.diagnostics and all(
                d.rule == "NAV_INPUT" and d.actual == "导航及索引均没有此数据集"
                for d in error.diagnostics
            ):
                done.append(dataset_id)
                continue
            raise
        storage = scan_storage(navigation, rescan, checkpoint=context.reporter.check_cancelled)
        publish_scan(scoped, rescan, navigation, storage)
        done.append(dataset_id)
    return tuple(done)


def submit_sizing_jobs(
    service: JobService,
    dataset_ids: tuple[str, ...],
    *,
    now: datetime,
    checkpoint: Callable[[], None] | None = None,
) -> tuple[int, ...]:
    """为受影响的数据集提交统计大小作业；超过 3 个数据集时自动合并为批量统计以消除 N*2 作业风暴。

    Args:
        service: 作业服务，已登记 dataset_sizing。
        dataset_ids: 受影响的永久编号；<=3 个时逐个提交以保持细粒度可见性，>3 个时按 500 上限分批合并提交。
        now: 注入的 aware 时刻，UTC。
        checkpoint: 可选取消与停止检查点，每次提交前触发以避免批量提交阻塞取消。

    Returns:
        新作业编号，按提交顺序。

    Raises:
        InputError: 参数模型拒绝编号。
        ConflictError: 事务入场后约束冲突；短锁忙时不吞掉，由调用方记警告。
        ExternalError: 数据库 I/O 失败。
        JobCancelledError: 检查点检出人为取消。
        WorkerStoppingError: 检查点检出 worker 停止。

    Side Effects:
        调用 JobService.submit_system 插入作业行和提交操作日志，不等待作业完成，不访问存储根。

    Time Semantics:
        写入和重建索引之后调用；统计本身在后台作业里完成，本调用只提交。
    """
    if len(dataset_ids) > _BATCH_REINDEX_FULL_THRESHOLD:
        batch_jobs: list[int] = []
        for start in range(0, len(dataset_ids), 500):
            if checkpoint is not None:
                checkpoint()
            chunk = list(dataset_ids[start : start + 500])
            batch_jobs.append(
                service.submit_system(SIZING_TYPE, {"dataset_ids": chunk}, now=now).job_id
            )
        return tuple(batch_jobs)
    submitted: list[int] = []
    for dataset_id in dataset_ids:
        if checkpoint is not None:
            checkpoint()
        submitted.append(
            service.submit_system(SIZING_TYPE, {"dataset_id": dataset_id}, now=now).job_id
        )
    return tuple(submitted)


def run_write_plan(
    context: ExecutionContext,
    dependencies: NavWriteDependencies,
    preview_job_id: int | NavPreview,
    *,
    prepare_locked: Callable[[NavPreview], NavPreview] | None = None,
) -> ApplyResult:
    """执行人工确认或平台自动计划，统一写入、更新索引、提交统计并记审计。

    Args:
        context: 当前人工或平台自动写入作业的执行上下文。
        dependencies: 写入依赖。
        preview_job_id: 人工预览的正整数编号；自动作业传已读取的 NavPreview，不要求人工确认。
        prepare_locked: 自动计划过滤或人工血缘审计元数据补齐回调；不改变人工预览冲突即失败的行为。

    Returns:
        ApplyResult。committed：已写入，仅为仍存在的数据集提交统计，删除编号记入 sizing_skipped_dataset_ids；noop：核对通过但计划无步骤，操作日志照记。
        中途失败不返回，抛出下面的异常，导航层已退回（outcome 即 rolled_back，由异常携带的诊断表达）。

    Raises:
        InputError: 预览文件不存在或损坏、预览所属的导航根与当前不同、预览作业不是成功结束的，
            或预览为已下线的历史撤回计划。
        ConflictError: 同 write_plan_locked。
        ExternalError: 同 write_plan_locked；已写完导航层之后的索引、统计、操作日志失败不回滚导航层，
            只记警告并计入作业的 warning_count。
        JobCancelledError: 同 write_plan_locked，持锁段之外的阶段间检查点也会响应。
        WorkerStoppingError: 同 write_plan_locked。
        DefectError: 作业类型或参数不对。

    Side Effects:
        四个进度阶段：1 核对预览状态、落写入日志并逐步写入（同一次持锁，细节见 write_plan_locked）→
        2 更新索引 → 3 提交统计大小 → 4 记操作日志。成功和失败都追加一条操作日志，带变更记录编号；
        写变更记录在阶段 1 的提交点完成。进度每阶段上报一次，单位"阶段"；提交之后的失败累计进作业的警告数。
        不直接给作业结果赋值，作业结果由 M0 的 calculate_outcome 按计数算出。

    Time Semantics:
        锁等待与持锁时长见 write_plan_locked；阶段 3 起不持锁。取消在阶段之间响应；
        进入阶段 2 之后不可打断，直到提交或退回完成。
    """
    engine = dependencies.rescan.engine
    preview = (
        preview_job_id
        if isinstance(preview_job_id, NavPreview)
        else _load_preview(dependencies, preview_job_id)
    )
    # 保留历史计划的解析能力供恢复使用，但不允许旧撤回预览再次执行。
    if preview.plan.operation.value == "revert_change":
        problem = nav_input_error(_RULE, "撤回功能已移除，不能执行历史撤回预览")
        raise problem
    with session_scope(engine, read_only=True) as session:
        submitter = find_job(session, context.job_id).submitted_by
    progress = _Progress(context)
    progress.stage(1)
    try:
        locked = write_plan_locked(
            context, dependencies, preview, submitter, prepare_locked=prepare_locked
        )
    except Exception as error:
        _audit_failure(dependencies, context, preview, submitter, error)
        raise
    plan = locked.preview.plan
    reindexed: tuple[str, ...] = ()
    sizing: tuple[int, ...] = ()
    skipped: tuple[str, ...] = ()
    if not locked.noop:
        progress.stage(2)
        reindexed = _after_commit(
            progress,
            "更新索引",
            lambda: reindex_after_write(context, dependencies.rescan, plan.dataset_ids),
            (),
        )
        progress.stage(3)
        # 仅当写入涉及建数据集、建链、改指向、归并任务产物或批量同步时才触发大小统计；纯字段/分类/血缘文本编辑不再空跑统计。
        needs_sizing = plan.operation in (
            NavOperation.CONSOLIDATE_TASK_DATASETS,
            NavOperation.SYNC_STORAGE_DATASETS,
        ) or (
            plan.operation
            in (NavOperation.CREATE_DATASET, NavOperation.CREATE_LINK, NavOperation.REPOINT_DATASET)
            and locked.link_count > 0
        )
        if needs_sizing:
            target_ids = (
                plan.dataset_ids if plan.sizing_dataset_ids is None else plan.sizing_dataset_ids
            )
            if target_ids:
                remaining, skipped = _after_commit(
                    progress,
                    "核对统计范围",
                    lambda: _sizing_scope(context, dependencies, plan, dataset_ids=target_ids),
                    ((), ()),
                )
                sizing = _after_commit(
                    progress,
                    "提交统计大小",
                    lambda: submit_sizing_jobs(
                        dependencies.service,
                        remaining,
                        now=context.clock.now(),
                        checkpoint=context.reporter.check_cancelled,
                    ),
                    (),
                )
    progress.stage(4)
    result = ApplyResult(
        job_id=context.job_id,
        operation=plan.operation,
        outcome="noop" if locked.noop else "committed",
        dataset_ids=plan.dataset_ids,
        file_count=locked.file_count,
        link_count=locked.link_count,
        reindexed_dataset_ids=reindexed,
        sizing_job_ids=sizing,
        sizing_skipped_dataset_ids=skipped,
    )
    _after_commit(
        progress,
        "记操作日志",
        lambda: _audit_success(dependencies, context, submitter, result, bool(plan.steps)),
        None,
    )
    if skipped:
        _after_commit(
            progress,
            "记录统计跳过",
            lambda: context.log.write_line(
                "已删除数据集不统计：" + "、".join(skipped), now=context.clock.now()
            ),
            None,
        )
    progress.finish(skipped)
    return result


def _no_checkpoint() -> None:
    """写锁保护段内的检查点：框架已延后取消和停止，这里什么都不抛。"""


def _counts(plan: NavWritePlan) -> tuple[int, int]:
    """计划里写（或删）的文件数、建或改的链接数。"""
    files = sum(
        step.op == "write_file" or (step.op == "remove_path" and step.entry_kind == "file")
        for step in plan.steps
    )
    links = sum(
        step.op == "set_link" or (step.op == "remove_path" and step.entry_kind == "symlink")
        for step in plan.steps
    )
    return files, links


def _discard_after_commit(directory: Path) -> None:
    """提交点已过：删日志失败只记警告，恢复流程见到"已提交"的记录会补删，不能回滚已提交的写入。"""
    try:
        discard_journal(directory)
    except ExternalError:
        logger.warning("变更记录已落盘，但删除写入日志失败：%s", directory.name, exc_info=True)


@dataclass(frozen=True)
class _InFlight:
    """持锁写入中的一次作业：归档和退回需要的全部上下文。

    Attributes:
        context: 当前写入作业的执行上下文。
        dependencies: 写入依赖。
        preview: 预览作业保存的结果，其 plan 是正在执行的计划。
        actor: 提交人身份快照，写进变更记录。
        journal: 已落盘的写入日志内容。
        directory: 写入日志目录。
        started: 开始写入的 UTC 时刻。
    """

    context: ExecutionContext
    dependencies: NavWriteDependencies
    preview: NavPreview
    actor: ActorRef
    journal: Journal
    directory: Path
    started: datetime

    def archive(self, outcome: ChangeOutcome, finished: datetime) -> None:
        """归档写入日志；只有提交才带计划（后像）。"""
        committed = outcome is ChangeOutcome.COMMITTED
        archive_journal(
            self.dependencies.paths,
            self.directory,
            self.journal,
            ArchiveRequest(
                outcome=outcome,
                actor_id=self.actor.account_id,
                actor_name=self.actor.name,
                preview_job_id=self.preview.preview_job_id,
                started_at=self.started,
                finished_at=finished,
                plan=self.preview.plan if committed else None,
                report=self.preview.report,
                mismatches=(),
            ),
        )

    def roll_back(self) -> None:
        """同一次持锁内按前像退回；退不回的设恢复失败标记并保留日志。"""
        nav_root = Path(self.preview.plan.state.nav_root)
        try:
            stuck = rollback_journal(
                nav_root, self.directory, self.journal, checkpoint=_no_checkpoint
            ).mismatches
        except (InputError, ExternalError):
            stuck = (
                MismatchItem(
                    job_id=self.journal.job_id,
                    step_index=0,
                    path=f"nav-journal/{self.journal.job_id}",
                    expected_before="日志可用于回滚",
                    expected_after="日志可用于回滚",
                    actual="回滚时读取日志或前像失败",
                ),
            )
        if stuck:
            logger.error(
                "导航写入回滚存在不一致项 job_id=%s count=%d，不再全局冻结平台其他写入",
                self.journal.job_id,
                len(stuck),
            )
            self.archive(ChangeOutcome.ROLLED_BACK, self.context.clock.now())
            _discard_after_commit(self.directory)
            return
        self.archive(ChangeOutcome.ROLLED_BACK, self.context.clock.now())
        _discard_after_commit(self.directory)


class _Progress:
    """阶段进度与累计警告；维护单调不减的 _max_total_items 以满足 _validate_advance 契约。"""

    def __init__(self, context: ExecutionContext) -> None:
        """绑定上下文并继承已有进度快照中的累计条目与警告基线。"""
        self.context = context
        prev = context.reporter.snapshot().progress
        self.warnings = prev.warning_count if prev is not None else 0
        self._failed_items = prev.failed_items if prev is not None else 0
        self._max_total_items = prev.total_items if prev is not None else 0

    def _sync_from_reporter(self) -> None:
        """同步子阶段（如索引重扫）直接写入同一 reporter 的最新累计计数，避免阶段切换倒退报错。"""
        prev = self.context.reporter.snapshot().progress
        if prev is not None:
            self._max_total_items = max(self._max_total_items, prev.total_items)
            self.warnings = max(self.warnings, prev.warning_count)
            self._failed_items = max(self._failed_items, prev.failed_items)

    def stage(self, index: int) -> None:
        """进入第 index 个阶段（1 起），单调更新累计条目数并上报一次进度。"""
        self._sync_from_reporter()
        self._max_total_items = max(self._max_total_items, index - 1)
        self.context.reporter.report(
            JobProgress(
                stage_index=index,
                stage_count=len(STAGES),
                stage_name=STAGES[index - 1],
                done=0,
                total=1,
                unit="阶段",
                warning_count=self.warnings,
                failed_items=self._failed_items,
                total_items=self._max_total_items,
            )
        )

    def finish(self, skipped: tuple[str, ...] = ()) -> None:
        """全部阶段完成：把累计警告数连同最后一阶段的完成上报一次。"""
        self._sync_from_reporter()
        self._max_total_items = max(self._max_total_items, len(STAGES))
        self.context.reporter.report(
            JobProgress(
                stage_index=len(STAGES),
                stage_count=len(STAGES),
                stage_name=(
                    STAGES[-1] + ("；已删除数据集不统计：" + "、".join(skipped) if skipped else "")
                )[:JOB_TEXT_MAX_CHARS],
                done=1,
                total=1,
                unit="阶段",
                warning_count=self.warnings,
                failed_items=self._failed_items,
                total_items=self._max_total_items,
            )
        )

    def warn(self, stage: str, error: Exception) -> None:
        """提交之后的失败：记一条警告诊断并累计，不回滚导航层。"""
        self.warnings += 1
        logger.warning(
            "写导航层作业 #%s 的%s失败，导航层已写好", self.context.job_id, stage, exc_info=True
        )
        self.context.reporter.diagnostic(
            Diagnostic(
                level=DiagnosticLevel.WARNING,
                category=DiagnosticCategory.EXTERNAL,
                stage=stage,
                source="平台",
                objects=(),
                rule="NAV_POST_COMMIT_FAILED",
                actual=f"{stage}失败：{type(error).__name__}",
                expected=None,
                consequence="导航层已经写好并有变更记录；本次索引或统计未更新",
                next_step="查看 worker 日志，排除原因后手动重新扫描或统计；不要重复入库",
            )
        )


def _after_commit[T](progress: _Progress, stage: str, action: Callable[[], T], fallback: T) -> T:
    """提交之后的阶段：失败只记警告，返回回退值。"""
    try:
        return action()
    except (ConflictError, ExternalError, InputError, DefectError) as error:
        progress.warn(stage, error)
        return fallback


def _load_preview(dependencies: NavWriteDependencies, preview_job_id: int) -> NavPreview:
    """读预览并核对它属于当前导航根、预览作业成功结束。"""
    preview = read_preview(dependencies.paths, preview_job_id)
    if preview.plan.state.nav_root != str(dependencies.rescan.nav_root):
        problem = nav_input_error(
            _RULE,
            "预览属于另一个导航根，不能执行",
            objects=(("preview_job_id", str(preview_job_id)),),
        )
        raise problem
    with session_scope(dependencies.rescan.engine, read_only=True) as session:
        state = find_job(session, preview_job_id).state
    if state is not JobState.COMPLETED:
        problem = nav_input_error(
            _RULE,
            "预览作业没有成功结束，不能执行",
            objects=(("preview_job_id", str(preview_job_id)),),
        )
        raise problem
    return preview


def _audit_success(
    dependencies: NavWriteDependencies,
    context: ExecutionContext,
    submitter: ActorRef,
    result: ApplyResult,
    has_record: bool,
) -> None:
    """成功（含无事可做）的操作日志，带变更记录编号。"""
    event = navigation_operation_event(
        NavigationAuditFacts(
            operation=nav_operation_to_audit(result.operation),
            job_id=result.job_id,
            actor=submitter,
            context=OPS_AUDIT_CONTEXT,
            occurred_at=context.clock.now(),
            result=OperationResult.SUCCESS,
            failure_category=None,
            dataset_ids=result.dataset_ids[:AUDIT_DATASET_ID_LIMIT],
            dataset_count=len(result.dataset_ids),
            file_count=result.file_count,
            link_count=result.link_count,
            change_record_id=str(result.job_id) if has_record else None,
            reverts_job_id=None,
        )
    )
    append_navigation_audit(dependencies.rescan.engine, event)


def _audit_failure(
    dependencies: NavWriteDependencies,
    context: ExecutionContext,
    preview: NavPreview,
    submitter: ActorRef,
    error: Exception,
) -> None:
    """写入失败（冲突或已退回）也留一条失败的操作日志；补记失败不掩盖原异常。"""
    category = getattr(error, "category", DiagnosticCategory.EXTERNAL)
    plan = preview.plan
    has_record = (dependencies.paths.nav_changes / f"{context.job_id}.json.gz").exists()
    try:
        event = navigation_operation_event(
            NavigationAuditFacts(
                operation=nav_operation_to_audit(plan.operation),
                job_id=context.job_id,
                actor=submitter,
                context=OPS_AUDIT_CONTEXT,
                occurred_at=context.clock.now(),
                result=OperationResult.FAILURE,
                failure_category=category,
                dataset_ids=plan.dataset_ids[:AUDIT_DATASET_ID_LIMIT],
                dataset_count=len(plan.dataset_ids),
                file_count=0,
                link_count=0,
                change_record_id=str(context.job_id) if has_record else None,
                reverts_job_id=plan.reverts_job_id,
            )
        )
        append_navigation_audit(dependencies.rescan.engine, event)
    except Exception:
        logger.error("写导航层失败的操作日志补记失败 job_id=%s", context.job_id, exc_info=True)


def _new_dataset_paths_by_id(
    plan: NavWritePlan,
    *,
    existing_ids: set[str | None] | None = None,
) -> tuple[dict[str, tuple[tuple[int, str], ...]], tuple[str, ...]]:
    """把新建数据集步骤关联到 (创建步序号, 入口路径)，兼容复用已腾空路径的新建项，避免误算到已移除数据集。"""
    candidates: list[str] = []
    if plan.state.new_dataset is not None:
        candidates.append(plan.state.new_dataset.destination_path)
    for item in plan.state.new_datasets:
        if item.destination_path not in candidates:
            candidates.append(item.destination_path)
    known_existing: set[str | None] = set() if existing_ids is None else existing_ids
    mapped: dict[str, list[tuple[int, str]]] = {}
    bound_paths: set[str] = set()
    for step_idx, step in enumerate(plan.steps):
        if not isinstance(step, WriteFileStep):
            continue
        step_path = Path(step.path)
        if step_path.name not in ("数据集信息.json", "原始路径.json"):
            continue
        parent = str(step_path.parent)
        try:
            payload = cast(object, json.loads(step.after_content))
        except json.JSONDecodeError:
            continue
        if isinstance(payload, dict):
            raw_id = cast(dict[str, object], payload).get("dataset_id")
            if (
                isinstance(raw_id, str)
                and raw_id
                and (parent in candidates or raw_id not in known_existing)
                and all(
                    existing_parent != parent for _idx, existing_parent in mapped.get(raw_id, ())
                )
            ):
                mapped.setdefault(raw_id, []).append((step_idx, parent))
                bound_paths.add(parent)
    unmapped = tuple(path for path in candidates if path not in bound_paths)
    return {key: tuple(paths) for key, paths in mapped.items()}, unmapped


def _sizing_scope(
    context: ExecutionContext,
    dependencies: NavWriteDependencies,
    plan: NavWritePlan,
    *,
    dataset_ids: tuple[str, ...] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """以导航事实核对统计范围；已移入 `已移除/` 或已删除入口不提交统计。"""
    remaining: list[str] = []
    removed: list[str] = []
    target_ids = plan.dataset_ids if dataset_ids is None else dataset_ids
    existing_ids = {dataset.dataset_id for dataset in plan.state.datasets}
    mapped_new, unmapped_new = _new_dataset_paths_by_id(plan, existing_ids=existing_ids)
    for identifier in target_ids:
        known_with_step: list[tuple[int, str]] = [
            (-1, entry.path)
            for dataset in plan.state.datasets
            if dataset.dataset_id == identifier
            for entry in dataset.entries
        ]
        if identifier not in existing_ids:
            known_with_step.extend(mapped_new.get(identifier, ()))
            known_with_step.extend((-1, path) for path in unmapped_new)
        # 已确认计划提供范围；仅应用发生在入口建立之后的目录移动，防止前置移除误改同名重建的新数据集路径。
        for step_idx, step in enumerate(plan.steps):
            if isinstance(step, MovePathStep):
                source = Path(step.path)
                known_with_step = [
                    (
                        born_idx,
                        str(Path(step.to_path) / Path(path).relative_to(source))
                        if step_idx > born_idx and Path(path).is_relative_to(source)
                        else path,
                    )
                    for born_idx, path in known_with_step
                ]
        known = tuple(path for _born_idx, path in known_with_step)
        exists = False
        for path in known:
            context.reporter.check_cancelled()
            relative = Path(path)
            if relative.is_absolute() or ".." in relative.parts:
                raise nav_input_error("NAV_SIZING_SCOPE", "统计入口路径逃逸导航根")
            # 移入 已移除/ 的入口虽仍在磁盘上，但不再是活跃数据集，必须视为已移除以免误提 dataset_sizing。
            if relative.parts[:1] == (REMOVED_DIRNAME,):
                continue
            try:
                with _io.directory(dependencies.rescan.nav_root / path):
                    exists = True
                    break
            except FileNotFoundError:
                continue
            except OSError as error:
                raise nav_external_error(
                    "NAV_SIZING_SCOPE", "写入后入口无法访问，未提交统计"
                ) from error
        if exists:
            remaining.append(identifier)
        else:
            removed.append(identifier)
    return tuple(remaining), tuple(removed)

"""worker 内存资源与展示副本写入（领域层，09）；Web 不能拿本模块的锁。

互斥使用标准库 threading.Lock，数据库使用既有短锁事务；业务 FIFO 和领卡规则没有
符合 ADR 0005 恢复语义的通用队列可替代。资源凭据不持久化，重启从空集合恢复。
"""

from collections.abc import Generator
from contextlib import contextmanager
from threading import Lock
from typing import Any, cast

from pydantic import ValidationError
from sqlalchemy import CursorResult, case, delete, update
from sqlalchemy.orm import Session

from rdp.infra.actors import is_display_name
from rdp.infra.config import MAX_CONFIGURED_GPUS, MAX_GPU_INDEX, JobsConfig
from rdp.infra.diagnostics import (
    DIAGNOSTIC_SAMPLE_LIMIT,
    ConflictError,
    DefectError,
    DiagnosticCategory,
    DiagnosticLevel,
)
from rdp.infra.ids import is_request_id
from rdp.jobs import _storage, policy
from rdp.jobs.models import JobRow
from rdp.jobs.records import find_job
from rdp.jobs.registry import JobRegistry
from rdp.jobs.scheduling_models import WorkerGpuCheckRow
from rdp.jobs.scheduling_types import (
    Admission,
    GpuCheck,
    ResourceClaim,
    ResourceDisplay,
    SchedulingSettings,
)
from rdp.jobs.types import JobRecord, JobState, WaitReason


class ResourcePool:
    """一个 worker 的容量与 GPU 所有权；锁只保护内存，不在锁内执行 SQL 或工具。"""

    def __init__(self, settings: SchedulingSettings, *, available_gpus: tuple[int, ...]) -> None:
        """建立空资源池，不导入历史展示占用。

        Args:
            settings: 已冻结配置，含全部配置卡及各类型上限；运行期间不可更改。
            available_gpus: 启动核对通过的卡号升序元组，必填；必须是 settings.gpus 的无重复子集。
                空元组包括配置为空及配置卡全部核对失败，不回退到配置列表。

        Returns:
            无；仅核对通过的卡初始空闲，类型占用为零。

        Raises:
            DefectError: 重复卡号/类型、非法上限、可用卡不是配置子集或不是已校验的配置值对象。

        Side Effects:
            仅建立实例内存和 threading.Lock，不读数据库、不探测显卡。

        Time Semantics:
            在线程启动前构造；每个 worker 一份，进程崩溃后所有名额消失。
        """
        _validate_pool_settings(settings, available_gpus)
        self._types = {item.type_name: item for item in settings.types}
        self._available = available_gpus
        self._claims: dict[int, ResourceClaim] = {}
        self._lock = Lock()

    @property
    def available_gpus(self) -> tuple[int, ...]:
        """启动核对通过的本机可用物理卡号升序元组（只读快照）。"""
        return self._available

    def reserve(self, job_id: int, type_name: str, *, gpu_count: int = 1) -> Admission:
        """同时预留类型名额和最小编号空闲卡（支持按 gpu_count 分配多卡）。

        Args:
            job_id: 1 至 2^63-1 正编号，不得已持有凭据。
            type_name: 队列头的类型键；调用方已保证同类 FIFO 和恢复优先。
            gpu_count: 需卡作业请求的连续空闲卡数（默认 1，正整数）；非需卡类型忽略此值。

        Returns:
            类型满返回空 claim、空原因；需卡且本机总卡数满足请求但当前空闲卡数不足时返回空 claim、GPU 原因。
            成功返回唯一凭据；本实例可用卡为空或本机总卡数小于请求卡数时仍放行并置 gpu_index=None，
            交由执行器立即以清晰外部诊断失败收尾，避免队列永久死等。
            已删除类型使用全实例唯一的诊断名额、不领卡，交执行器失败收尾，不堵死队列。
        """
        _storage.identifier(job_id, internal=True)
        if type(gpu_count) is not int or gpu_count < 1:
            raise DefectError()
        # 空登记表的公共查询只做同一套键校验，无匹配不会执行类型函数。
        JobRegistry().lookup(type_name)
        with self._guard():
            definition = self._types.get(type_name)
            capacity = 1 if definition is None else definition.concurrency
            count = sum(
                item.type_name == type_name
                if definition is not None
                else item.type_name not in self._types
                for item in self._claims.values()
            )
            if job_id in self._claims:
                raise DefectError()
            if count >= capacity:
                return Admission(None, None)
            gpu_index: int | None = None
            gpu_indices: tuple[int, ...] = ()
            requested = 0
            if definition is not None and definition.requires_gpu:
                requested = gpu_count
                if self._available and gpu_count <= len(self._available):
                    occupied = {
                        index for item in self._claims.values() for index in item.allocated_gpus
                    }
                    free = tuple(index for index in self._available if index not in occupied)
                    if len(free) < gpu_count:
                        return Admission(None, WaitReason.GPU)
                    gpu_indices = free[:gpu_count]
                    gpu_index = gpu_indices[0]
            claim = ResourceClaim(
                job_id,
                type_name,
                gpu_index,
                gpu_indices=gpu_indices,
                requested_gpu_count=requested,
            )
            self._claims[job_id] = claim
            return Admission(claim, None)

    def release(self, claim: ResourceClaim) -> None:
        """归还当前凭据的类型名额和卡，防止跨作业释放。

        Args:
            claim: 本池 reserve 返回且尚未释放的原凭据。

        Returns:
            无；卡立即可被下一轮选择，不擦除数据库里的历史卡号。

        Raises:
            DefectError: 凭据不属于本池、重复归还、编号/卡主不一致或内存锁超时。

        Side Effects:
            原子移除一次占用；完成、失败、取消、停止及启动失败都必须在 finally 调用。
            资源仍未回收的执行线程不可提前归还；此时整实例失败并保留 worker 锁直到进程退出。

        Time Semantics:
            先停止本作业外部进程并回收输出线程，再归还；锁预算 RESOURCE_POOL_LOCK_TIMEOUT_S 秒。
        """
        with self._guard():
            if self._claims.get(claim.job_id) is not claim:
                raise DefectError()
            del self._claims[claim.job_id]

    def claims(self) -> tuple[ResourceClaim, ...]:
        """取得本实例已领名额，用于调度判断及停止核对。

        Args:
            无。

        Returns:
            按 job_id 升序的冻结凭据元组，空池为空；不暴露内部容器。

        Raises:
            DefectError: 内存锁超时或内部凭据不一致。

        Side Effects:
            无；不替代数据库调度页查询，也不探测外部 GPU 使用者。

        Time Semantics:
            单次快照；只持 RESOURCE_POOL_LOCK_TIMEOUT_S 预算的短锁，不等待占用变化。
        """
        with self._guard():
            return tuple(self._claims[key] for key in sorted(self._claims))

    @contextmanager
    def _guard(self) -> Generator[None]:
        """资源锁只保护小型内存账本，不在持锁期间进行数据库或工具I/O。"""
        if not self._lock.acquire(timeout=policy.RESOURCE_POOL_LOCK_TIMEOUT_S):
            raise DefectError()
        try:
            yield
        finally:
            self._lock.release()


def save_resource_display(session: Session, job_id: int, display: ResourceDisplay) -> None:
    """在调用方事务内保存等待原因和写锁标记，保留历史卡号。

    Args:
        session: 受管写 Session；周期写使用短锁，终态由 transition_job 直接强制清空。
        job_id: 正作业编号；GPU 等待允许 queued 或尚未重新领卡的恢复 running，写锁等待/持锁只允许 running/cancelling。
        display: 完整最新副本；持锁时等待原因为 None，等待和持锁不能同时为真。

    Returns:
        无；flush 后等待调用方提交。

    Raises:
        JobNotFoundError: 作业编号不存在。
        ConflictError: 已终态、状态已变化或持久化约束冲突，旧副本不能覆盖终态清空。
        InputError: 数据库损坏。
        ExternalError: 更新或 flush 的 I/O 失败。
        DefectError: 非法状态组合、编号、非受管写 Session 或 SQL 映射错误。

    Side Effects:
        只更新两个展示列，不改变 state、outcome、gpu_index，不记操作日志；失败整体回滚。
        主循环是 queued 及恢复待领资源作业 GPU 等待原因的唯一周期写入者；每轮重新判断，
        队首不再因缺卡等待（领到卡、类型达到上限或已取消）必须清掉旧 GPU 原因。
        领取成功在领取事务清空，取消由终态事务清空；不能依赖后续还有进度才清空。
        主循环和 reporter 直接开 PROGRESS_LOCK_TIMEOUT_MS 短事务调用本函数；仅 BEGIN 忙可留到下轮，
        入场后的错误向外传播。reporter 只维护本作业写锁等待/持锁副本，不写 queued 的等待原因。
        发布持锁 True 时，在同一事务清除上一个持有者的过期 True 副本，再设置当前作业，
        防止上个释放短锁忙造成页面同时出现两个持锁者；真正互斥仍由内存 NavigationWriter 保证。

    Time Semantics:
        不取墙钟、不重试；锁预算由外层事务提供。展示允许暂时落后于实际内存资源。
    """
    _storage.identifier(job_id, internal=True)
    with _storage.operation(session, write=True):
        current = find_job(session, job_id)
        _validate_display(current, display)
        if display.holds_navigation_lock:
            # 旧持有者释放时可能跳过短锁；新持有者发布必须一起消除旧标记。
            session.execute(
                update(JobRow)
                .where(JobRow.job_id != job_id, JobRow.holds_navigation_lock.is_(True))
                .values(holds_navigation_lock=False)
            )
        result = session.execute(
            update(JobRow)
            .where(JobRow.job_id == job_id, JobRow.state == current.state.value)
            .values(
                wait_reason=None if display.wait_reason is None else display.wait_reason.value,
                holds_navigation_lock=display.holds_navigation_lock,
            )
            .execution_options(synchronize_session=False)
        )
        if cast(CursorResult[Any], result).rowcount != 1:
            raise ConflictError(
                (_storage.diagnostic(job_id, "作业状态已变化", DiagnosticCategory.CONFLICT),)
            )
        session.flush()
        session.expire_all()


def reset_resources_on_startup(session: Session) -> int:
    """在恢复准备之前原子清除上个 worker 的全部瞬时资源副本。

    Args:
        session: 已获得单实例 worker 锁后的受管写 Session，尚未开始任何执行或新队列领取。

    Returns:
        已处理的非终态行数，非负；没有遗留非终态行为零，不改变作业状态。

    Raises:
        ConflictError: 普通事务锁/约束冲突；必须成功才能继续启动，不能短锁跳过。
        InputError: 数据库损坏。
        ExternalError: 清除或 flush I/O 失败，整事务回滚。
        DefectError: 非受管写 Session 或 SQL 映射缺陷。

    Side Effects:
        一个事务清所有 queued/running/cancelling 的 wait_reason 和 holds_navigation_lock，
        同时把 running/cancelling 的 gpu_index 清为 NULL；终态历史卡号保持原值。
        不受类型容量或 GPU 数量限制，不逐条等资源，不增加恢复次数、不写中断段。
        失败阻止启动并在入口报告，不能留下部分清空后还继续调度的实例。

    Time Semantics:
        取得实例锁后、所有 recover_job 调用之前执行一次；普通 BUSY_TIMEOUT_MS 预算，无内部重试。
    """
    with _storage.operation(session, write=True):
        running = (JobState.RUNNING.value, JobState.CANCELLING.value)
        result = session.execute(
            update(JobRow)
            .where(JobRow.state.in_((JobState.QUEUED.value, *running)))
            .values(
                wait_reason=None,
                holds_navigation_lock=False,
                gpu_index=case((JobRow.state.in_(running), None), else_=JobRow.gpu_index),
                gpu_indices_json=case(
                    (JobRow.state.in_(running), None), else_=JobRow.gpu_indices_json
                ),
            )
            .execution_options(synchronize_session=False)
        )
        session.flush()
        session.expire_all()
        return cast(CursorResult[Any], result).rowcount


def save_gpu_checks(session: Session, instance_id: str, checks: tuple[GpuCheck, ...]) -> None:
    """保存本实例全部配置卡的启动核对结果，供 Web 查询移出池的卡。

    Args:
        session: 受管写 Session，由持有 worker 单实例锁的启动入口提供。
        instance_id: 本次 uuid4 hex 标识，与随后发布的心跳一致。
        checks: 每张配置卡恰好一条结果，按卡号升序、无重复，最多 MAX_CONFIGURED_GPUS 条；无配置卡为空。

    Returns:
        无；flush 后由调用方提交，既有其他实例的核对行被整体替换。

    Raises:
        ConflictError: 写锁/约束竞争，不得假装已发布正确的卡池。
        InputError: 数据库存量损坏。
        ExternalError: 替换、flush 或提交 I/O 失败，外层回滚。
        DefectError: 非法实例标识、卡号、UTC 时刻、诊断与可用性不一致或 Session 缺陷。

    Side Effects:
        原子替换 worker_gpu_checks 展示行，不修改作业历史卡号；失败保留旧实例快照。
        不记录额外操作日志、不探测硬件；核对失败的 ERROR 只由启动边界写 worker.log。

    Time Semantics:
        核对结果来自注入 UTC 时钟；全部核对完成后、发布新实例首个心跳前提交，普通锁预算。
    """
    if (
        not is_request_id(instance_id)
        or type(checks) is not tuple
        or len(checks) > MAX_CONFIGURED_GPUS
    ):
        raise DefectError()
    previous = -1
    rows: list[WorkerGpuCheckRow] = []
    for check in checks:
        if type(check.gpu_index) is not int or not previous < check.gpu_index <= MAX_GPU_INDEX:
            raise DefectError()
        if (
            type(check.available) is not bool
            or type(check.diagnostics) is not tuple
            or len(check.diagnostics) > DIAGNOSTIC_SAMPLE_LIMIT
        ):
            raise DefectError()
        if check.available == bool(check.diagnostics) or any(
            item.level is not DiagnosticLevel.ERROR
            or item.category is not DiagnosticCategory.EXTERNAL
            for item in check.diagnostics
        ):
            raise DefectError()
        previous = check.gpu_index
        rows.append(
            WorkerGpuCheckRow(
                gpu_index=check.gpu_index,
                instance_id=instance_id,
                available=check.available,
                diagnostics=[item.model_dump(mode="json") for item in check.diagnostics],
                checked_at=_storage.moment(check.checked_at),
            )
        )
    with _storage.operation(session, write=True):
        session.execute(delete(WorkerGpuCheckRow))
        session.add_all(rows)
        session.flush()


def _validate_pool_settings(settings: SchedulingSettings, available: tuple[int, ...]) -> None:
    """复用配置层范围和去重规则，只补不可变快照、类型声明及启动可用卡子集约束。"""
    if (
        type(settings.gpus) is not tuple
        or type(settings.types) is not tuple
        or type(available) is not tuple
    ):
        raise DefectError()
    names = [item.type_name for item in settings.types]
    if len(set(names)) != len(names) or names != sorted(names):
        raise DefectError()
    if any(
        type(item.requires_gpu) is not bool
        or not is_display_name(item.display_name)
        or len(item.display_name) > policy.JOB_DISPLAY_NAME_MAX_CHARS
        for item in settings.types
    ):
        raise DefectError()
    try:
        JobsConfig.model_validate(
            {
                "gpus": settings.gpus,
                "concurrency": {item.type_name: item.concurrency for item in settings.types},
            }
        )
        JobsConfig.model_validate({"gpus": available})
    except (ValidationError, TypeError) as error:
        raise DefectError() from error
    if (
        settings.gpus != tuple(sorted(settings.gpus))
        or available != tuple(sorted(available))
        or not set(available) <= set(settings.gpus)
    ):
        raise DefectError()


def _validate_display(current: JobRecord, display: ResourceDisplay) -> None:
    """先判生命周期，再验字段组合，旧副本不得把终态重新标为占用。"""
    if type(display.holds_navigation_lock) is not bool:
        raise DefectError()
    if current.state not in {JobState.QUEUED, JobState.RUNNING, JobState.CANCELLING}:
        raise ConflictError(
            (
                _storage.diagnostic(
                    current.job_id, "作业已结束，拒绝过时资源副本", DiagnosticCategory.CONFLICT
                ),
            )
        )
    if display.holds_navigation_lock and display.wait_reason is not None:
        raise DefectError()
    navigation = display.holds_navigation_lock or display.wait_reason is WaitReason.NAVIGATION_LOCK
    if navigation and current.state not in {JobState.RUNNING, JobState.CANCELLING}:
        raise DefectError()
    if display.wait_reason is WaitReason.GPU and (
        current.state not in {JobState.QUEUED, JobState.RUNNING} or current.gpu_index is not None
    ):
        raise DefectError()

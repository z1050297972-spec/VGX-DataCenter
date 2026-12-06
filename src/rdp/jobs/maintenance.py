"""清除作业适配（领域层）；复用第5/7张清除函数，不复制保留期 SQL。

报错保留期来自配置，操作/登录日志共用数据库设置；数据库事务在服务里，执行上下文只拿能力对象。
"""

import shutil
import stat
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from pydantic import BaseModel, ConfigDict
from sqlalchemy import Engine, select

from rdp.audit.errors import AuditInputError
from rdp.audit.service import AuditMaintenance
from rdp.audit.types import PurgeResult
from rdp.infra.config import MAX_RETENTION_DAYS
from rdp.infra.db.connection import session_scope
from rdp.infra.db.records import clear_expired_errors
from rdp.infra.diagnostics import DefectError, ExternalError
from rdp.infra.ids import MAX_SQLITE_INTEGER
from rdp.infra.state import WORKER_LOCK_FILENAME, StatePaths
from rdp.jobs import _storage
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.logs import safe_log_path
from rdp.jobs.models import JobRow
from rdp.jobs.registry import PURGE_AUDIT_LOGS_TYPE, PURGE_ERRORS_NAME, PURGE_ERRORS_TYPE
from rdp.jobs.types import JobProgress, JobState

# 作业日志文件最短保留 30 天（若审计保留期更长则跟随审计保留期）。
_MIN_JOB_LOG_RETENTION_DAYS = 30
# 无运行中非维护作业时，tool-scratch 下超过 7 天的孤儿临时目录自动回收。
_TOOL_SCRATCH_RETENTION_DAYS = 7
# tool-runs 下超过 30 天的历史轻量运行状态 JSON 自动回收。
_TOOL_RUNS_RETENTION_DAYS = 30
# nav-previews 与 nav-snapshots 下超过 24 小时的中断残留 .tmp 临时文件自动清扫。
_STALE_TMP_RETENTION_HOURS = 24
_MAINTENANCE_TYPES = (PURGE_ERRORS_TYPE, PURGE_AUDIT_LOGS_TYPE)


@dataclass(frozen=True)
class MaintenanceActions:
    """执行上下文获得的最小清除能力，不暴露引擎、Session 或保留期配置。

    Attributes:
        purge_errors: 接收注入 aware UTC 时刻，提交后返回报错删除数；绑定 MaintenanceService.purge_errors。
        purge_logs: 接收同类时刻，返回两种日志的 PurgeResult；绑定 MaintenanceService.purge_logs。
    """

    purge_errors: Callable[[datetime], int]
    purge_logs: Callable[[datetime], PurgeResult]


class PurgeParameters(BaseModel):
    """清除作业无可由提交人覆盖的参数；保留期始终取服务端配置或设置。"""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class MaintenanceService:
    """仅供 worker 清除类型使用的能力，不把 Session 暴露给类型执行函数。"""

    def __init__(
        self,
        engine: Engine,
        error_retention_days: int,
        *,
        paths: StatePaths | None = None,
    ) -> None:
        """绑定报错清除配置、受管数据库与可选状态目录布局。

        Args:
            engine: 已迁移引擎，生命周期归入口，不跨方法保存 Session。
            error_retention_days: 最终配置 [errors] retention_days，1 至 MAX_RETENTION_DAYS，单位 UTC 天。
            paths: 可选显式状态目录布局；省略时从受管 SQLite 库路径自动推导同级状态根目录。

        Returns:
            无；记录依赖，不读取或修改日志保留设置。

        Raises:
            DefectError: 非受管引擎、bool/非整数或越界保留期。

        Side Effects:
            不建表、不清记录、不启动定时器。

        Time Semantics:
            构造不取时钟；报错保留期是入口启动配置快照。
        """
        if (
            type(error_retention_days) is not int
            or not 1 <= error_retention_days <= MAX_RETENTION_DAYS
        ):
            raise DefectError()
        self.engine, self.error_retention_days = engine, error_retention_days
        self._paths = _resolve_state_paths(engine, paths)

    def purge_errors(self, now: datetime) -> int:
        """用配置保留期调用 clear_expired_errors 并提交删除计数。

        Args:
            now: 注入的 aware 执行时刻，转换 UTC，不能用定时计划时刻冒充执行时刻。

        Returns:
            已提交删除的报错行数，非负；没有过期记录为零。

        Raises:
            DefectError: 注入时钟无效或转换/减保留期溢出，不能作为用户参数错误。
            InputError: 数据库损坏。
            ConflictError: 普通写锁等待用尽。
            ExternalError: DELETE/提交/关闭失败，保持下层异常链。

        Side Effects:
            一个独立事务调用现有 clear_expired_errors，失败回滚全部删除；不写递归操作日志。
            仅删严格早于 now-retention_days 的报错；不动作业或运行日志文件。

        Time Semantics:
            保留期每一天固定 86400 秒，边界恰好相等/未来记录保留；锁最多 BUSY_TIMEOUT_MS。
        """
        moment = _storage.moment(now)
        try:
            _ = moment - timedelta(days=self.error_retention_days)
        except OverflowError as error:
            raise DefectError() from error
        with session_scope(self.engine) as session:
            return clear_expired_errors(
                session, now=moment, retention_days=self.error_retention_days
            )

    def purge_logs(self, now: datetime) -> PurgeResult:
        """委托第 7 张服务按共同保留期原子清除两种日志。

        Args:
            now: 注入的 aware 执行时刻，统一 UTC 微秒。

        Returns:
            第 7 张已提交的 PurgeResult，保留操作/登录两种独立删除计数及实际保留期。

        Raises:
            DefectError: 注入时钟非法、时间换算溢出或服务装配缺陷。
            InputError: 数据库或保留设置损坏。
            ConflictError: 清除事务普通写锁超时。
            ExternalError: 任一表删除、提交或关闭失败，两种删除一起回滚。

        Side Effects:
            调 AuditMaintenance.purge_expired 原有入口，不在外面嵌套写事务、不拆成两个清除作业。
            不写清除自身的操作日志；提交这个作业时已经写了系统提交日志。

        Time Semantics:
            执行时读取最新共同保留期，UTC 固定天数；一次普通锁预算，不跨两表重新读取 now。
        """
        moment = _storage.moment(now)
        try:
            result = AuditMaintenance(self.engine).purge_expired(moment)
        except AuditInputError as error:
            # purge_expired唯一的调用输入是内部时钟；设置损坏仍由其通用InputError传播。
            raise DefectError() from error
        if self._paths is not None:
            self._prune_state_disk(moment, retention_days=result.retention_days)
        return result

    def _prune_state_disk(self, moment: datetime, *, retention_days: int) -> None:
        """在审计日志提交清理后，顺手回收状态目录内过期的作业日志、工具临时目录、运行状态与残留 .tmp 文件。"""
        paths = self._paths
        if paths is None:
            return
        log_days = max(_MIN_JOB_LOG_RETENTION_DAYS, retention_days)
        try:
            log_cutoff = moment - timedelta(days=log_days)
        except OverflowError:
            log_cutoff = None
        terminal_states = (
            JobState.COMPLETED.value,
            JobState.CANCELLED.value,
            JobState.INTERRUPTED.value,
        )
        expired_log_paths: tuple[str | None, ...] = ()
        active_job_ids: set[int] = set()
        has_active_non_maintenance = False
        with suppress(Exception), session_scope(self.engine, read_only=True) as session:
            if log_cutoff is not None:
                expired_log_paths = tuple(
                    session.scalars(
                        select(JobRow.log_path).where(
                            JobRow.state.in_(terminal_states),
                            JobRow.ended_at.is_not(None),
                            JobRow.ended_at < log_cutoff,
                            JobRow.log_path.is_not(None),
                        )
                    )
                )
            active_rows = session.execute(
                select(JobRow.job_id, JobRow.type_name).where(
                    JobRow.state.in_((JobState.RUNNING.value, JobState.CANCELLING.value))
                )
            ).all()
            for job_id, type_name in active_rows:
                active_job_ids.add(job_id)
                if type_name not in _MAINTENANCE_TYPES:
                    has_active_non_maintenance = True

        for rel_path in expired_log_paths:
            if not rel_path:
                continue
            try:
                log_file = safe_log_path(paths, rel_path)
            except (DefectError, ExternalError):
                continue
            with suppress(OSError):
                log_file.unlink(missing_ok=True)

        now_ts = moment.timestamp()
        if not has_active_non_maintenance:
            _prune_stale_tool_scratch(
                paths.tool_scratch,
                cutoff_ts=now_ts - timedelta(days=_TOOL_SCRATCH_RETENTION_DAYS).total_seconds(),
            )
        _prune_stale_tool_runs(
            paths.tool_runs,
            cutoff_ts=now_ts - timedelta(days=_TOOL_RUNS_RETENTION_DAYS).total_seconds(),
            active_job_ids=active_job_ids,
        )
        tmp_cutoff_ts = now_ts - timedelta(hours=_STALE_TMP_RETENTION_HOURS).total_seconds()
        _sweep_stale_temp_files(paths.nav_previews, cutoff_ts=tmp_cutoff_ts)
        _sweep_stale_temp_files(paths.root / "nav-snapshots", cutoff_ts=tmp_cutoff_ts)


def execute_purge_errors(context: ExecutionContext) -> None:
    """清除过期报错并把实际删除条数写入作业摘要。

    Args:
        context: purge_errors 上下文，PurgeParameters；维护服务必须已由 worker 注入。

    Returns:
        无；事务提交后报告单阶段 done=total_items=删除数、unit=条、失败/警告为零，结果仍由框架计算。

    Raises:
        JobCancelledError: 清除前或提交后的检查点收到取消，不撤销已提交删除。
        WorkerStoppingError: 清除前/后的停止检查；恢复为 restart，重复清除幂等。
        InputError: 数据库损坏。
        ConflictError: 清除写锁冲突。
        ExternalError: 清除、进度或日志 I/O 失败。
        DefectError: 上下文、时钟、参数或计数不合法。

    Side Effects:
        调 maintenance.purge_errors(context.clock.now())；只在真实提交后上报计数，不预报待删数量。
        零条同样完成；删除后尚未上报即崩溃时，重跑摘要只记录此次实际删除数，不伪造原删除数。

    Time Semantics:
        事务前后各检查一次取消，不在 DELETE 中间打断；耗时沿用 reporter 单调计时。
    """
    actions = _actions(context)
    context.reporter.check_cancelled()
    count = _count(actions.purge_errors(_storage.moment(context.clock.now())))
    _report(context, count, PURGE_ERRORS_NAME)


def execute_purge_logs(context: ExecutionContext) -> None:
    """联合清除过期操作与登录日志并报告两类删除数。

    Args:
        context: purge_audit_logs 上下文，空参数模型与注入维护服务。

    Returns:
        无；摘要 progress 的 stage_name 明确两类删除数，done/total_items 为两数之和，unit=条；
        不把删除日志行误算作警告或失败，日志结尾和数据库共用此摘要。

    Raises:
        JobCancelledError: 清除前/提交后取消，已经删除的日志不恢复。
        WorkerStoppingError: 检查点停止，下一实例 restart 重跑。
        InputError: 数据库/保留设置损坏。
        ConflictError: 日志清除普通写锁冲突。
        ExternalError: 原子清除、上报或日志写入失败。
        DefectError: 非法上下文/时钟/计数，或缺少维护服务。

    Side Effects:
        只调一次 maintenance.purge_logs，提交成功后报告独立两数和总数，不拆分提交。
        若提交后崩溃，重跑只报告当次删除数；保留期不写死在定时参数里。

    Time Semantics:
        两表使用同一 aware UTC now，严格早于共同截止才删除；取消检查在原子事务外。
    """
    actions = _actions(context)
    context.reporter.check_cancelled()
    result = actions.purge_logs(_storage.moment(context.clock.now()))
    operations, logins = _count(result.operation_count), _count(result.login_count)
    _report(
        context, _count(operations + logins), f"操作日志删除{operations}条，登录日志删除{logins}条"
    )


def _actions(context: ExecutionContext) -> MaintenanceActions:
    """清除类型只能得到绑定能力，参数或装配错误不能当成零删除成功。"""
    if not isinstance(context.parameters, PurgeParameters) or not isinstance(
        context.maintenance, MaintenanceActions
    ):
        raise DefectError()
    return context.maintenance


def _count(value: int) -> int:
    """数据库返回的计数必须是非负整数，禁止bool或非法服务结果进入摘要。"""
    if type(value) is not int or not 0 <= value <= MAX_SQLITE_INTEGER:
        raise DefectError()
    return value


def _report(context: ExecutionContext, count: int, name: str) -> None:
    """真实提交之后上报完成数，最后检查取消但不撤销已完成的删除。"""
    context.reporter.report(
        JobProgress(
            stage_index=1,
            stage_count=1,
            stage_name=name,
            done=count,
            total=count,
            unit="条",
            total_items=count,
            failed_items=0,
            warning_count=0,
        )
    )
    context.reporter.check_cancelled()


def _resolve_state_paths(engine: Engine, explicit: StatePaths | None) -> StatePaths | None:
    """优先使用显式注入布局，否则从受管 SQLite 文件引擎定位同级状态根目录。"""
    if explicit is not None:
        return explicit
    db_file = engine.url.database
    if not db_file or db_file == ":memory:":
        return None
    db_path = Path(db_file)
    if not db_path.is_absolute():
        return None
    root = db_path.parent
    return StatePaths(
        root=root,
        database=db_path,
        logs=root / "logs",
        job_logs=(),
        worker_lock=root / WORKER_LOCK_FILENAME,
    )


def _prune_stale_tool_scratch(scratch_root: Path, *, cutoff_ts: float) -> None:
    """无活跃作业时回收 tool-scratch 下 mtime 早于截止时刻的孤儿目录或残留文件。"""
    try:
        if scratch_root.is_symlink() or not scratch_root.is_dir():
            return
        entries = list(scratch_root.iterdir())
    except OSError:
        return
    for entry in entries:
        try:
            st = entry.lstat()
        except OSError:
            continue
        if st.st_mtime >= cutoff_ts:
            continue
        if stat.S_ISDIR(st.st_mode):
            shutil.rmtree(entry, ignore_errors=True)
        elif stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
            with suppress(OSError):
                entry.unlink(missing_ok=True)


def _prune_stale_tool_runs(
    tool_runs_dir: Path, *, cutoff_ts: float, active_job_ids: set[int]
) -> None:
    """清理 tool-runs 下超过保留期且不属于活跃作业的旧 .json 元数据文件。"""
    try:
        if tool_runs_dir.is_symlink() or not tool_runs_dir.is_dir():
            return
        entries = list(tool_runs_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        if not entry.name.endswith(".json"):
            continue
        stem = entry.name[:-5]
        if stem.isdigit() and int(stem) in active_job_ids:
            continue
        try:
            st = entry.lstat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff_ts:
            with suppress(OSError):
                entry.unlink(missing_ok=True)


def _is_stale_temp_name(name: str) -> bool:
    """匹配状态子目录下原子写中断遗留的 .tmp* 与 .*.tmp* 临时文件名。"""
    return name.startswith(".tmp") or (name.startswith(".") and ".tmp" in name)


def _sweep_stale_temp_files(directory: Path, *, cutoff_ts: float) -> None:
    """清扫 nav-previews / nav-snapshots 等目录内超过 24 小时的孤儿临时文件。"""
    try:
        if directory.is_symlink() or not directory.is_dir():
            return
        entries = list(directory.iterdir())
    except OSError:
        return
    for entry in entries:
        if not _is_stale_temp_name(entry.name):
            continue
        try:
            st = entry.lstat()
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff_ts:
            with suppress(OSError):
                entry.unlink(missing_ok=True)

"""需要独立工作单元的日志领域契约（07），不调度、不鉴权、不打印运行日志。

成功追加在 records 里共享业务 Session；这里仅承接失败补记、匿名失败和保留期清除。
只用已批准 session_scope/session_scope_with_lock_timeout，避免嵌套 SQLite 写锁。
"""

import logging
from datetime import datetime, timedelta
from typing import Any, cast

from sqlalchemy import CursorResult, Engine, delete, select, text

from rdp.audit import _validation as validate
from rdp.audit._storage import operation
from rdp.audit.models import LoginLogRow, OperationLogRow
from rdp.audit.policy import AUDIT_SHORT_LOCK_TIMEOUT_MS
from rdp.audit.records import append_login, append_operation, get_retention
from rdp.audit.types import (
    LoginEvent,
    LoginKind,
    LoginResult,
    OperationEvent,
    OperationResult,
    PurgeResult,
)
from rdp.infra.db.connection import session_scope, session_scope_with_lock_timeout
from rdp.infra.db.utc import format_utc_text
from rdp.infra.diagnostics import DefectError

logger = logging.getLogger(__name__)
# 单批清除上限为 5000 行，避免清理数十万条历史日志时长时间独占 SQLite 写锁阻塞在线请求。
PURGE_BATCH_SIZE = 5000
_SESSION_IDLE_DAYS = 365


def append_failed_operation(engine: Engine, event: OperationEvent) -> None:
    """在已回滚业务之外用短写事务追加执行后的失败操作。

    Args:
        engine: 受管 SQLite 引擎，业务 Session 已回滚并关闭，不可空。
        event: result=FAILURE 且 failure_category 非空的事件；after 必须为空，
            actor/target 来自执行前已确认快照，不含异常原文；未开始执行的拒绝不得调用。

    Returns:
        无；返回表示恰好一条失败日志已提交。

    Raises:
        AuditInputError: 失败操作的业务字段不合法或传入成功结果。
        InputError: 数据库损坏。
        ConflictError: 短锁超时或插入约束冲突。
        ExternalError: 写入、提交或清理 I/O 失败。
        DefectError: 失败操作的 AuditContext 类型、来源 IP 或请求编号非法，以及引擎或 SQL/映射错误。

    Side Effects:
        独立事务追加一行，失败则回滚，不保留虚假成功日志。
        调用者必须保留原业务异常：补记失败仅给原异常增加固定 AUDIT_APPEND_FAILED 安全标记，
        不替换原异常/类别/诊断、不附第二异常原文；由 API/ops/worker 最外层按 6.3 记 ERROR。
        不在领域层打印日志；不捕获 KeyboardInterrupt/SystemExit 等控制流假装成功。

    Time Semantics:
        事件沿用原业务注入时刻，不读系统时钟；回拨不报冲突。
        独立连接 BEGIN 的等待上限 AUDIT_SHORT_LOCK_TIMEOUT_MS=100 毫秒，一次尝试，无重试；
        只限制锁等待，SQLite 磁盘 I/O 无硬实时总耗时保证。
    """
    event = validate.operation(event)
    if event.result is not OperationResult.FAILURE:
        failure = validate.invalid("result")
        raise failure
    try:
        with session_scope_with_lock_timeout(
            engine, busy_timeout_ms=AUDIT_SHORT_LOCK_TIMEOUT_MS
        ) as session:
            append_operation(session, event)
    except Exception:
        logger.warning("失败操作审计补记跳过", exc_info=True)


def append_missing_login(engine: Engine, event: LoginEvent) -> None:
    """未知账号登录失败不再写入匿名审计记录（保留函数签名兼容调用方）。

    Args:
        engine: 受管引擎。
        event: 未知账号登录事件。

    Returns:
        无。

    Raises:
        无。

    Side Effects:
        无；不再额外占用 SQLite 写锁记录匿名输错用户名事件。

    Time Semantics:
        立即返回，无等待。
    """
    del engine, event


def append_failed_login(engine: Engine, event: LoginEvent) -> None:
    """尽力记录登录故障；补记失败仅记警告，不掩盖原始异常。

    Args:
        engine: 受管 SQLite 引擎。
        event: LOGIN/FAILURE 事件。

    Returns:
        无。

    Raises:
        AuditInputError: 事件结构非法。

    Side Effects:
        尽力写入登录失败审计，数据库忙或出错时仅记警告。

    Time Semantics:
        短锁尝试一次，不重试。
    """
    event = validate.login(event)
    if event.kind is not LoginKind.LOGIN or event.result is not LoginResult.FAILURE:
        failure = validate.invalid("result")
        raise failure
    try:
        with session_scope_with_lock_timeout(
            engine, busy_timeout_ms=AUDIT_SHORT_LOCK_TIMEOUT_MS
        ) as session:
            append_login(session, event)
    except Exception:
        logger.warning("失败登录审计补记跳过", exc_info=True)


class AuditMaintenance:
    """第 9 张定时作业可调用的保留期清除服务，不提供单条删除。

    Attributes:
        engine: 受管 SQLite 引擎，不可空；由调用者持有生命周期。
    """

    engine: Engine

    def __init__(self, engine: Engine) -> None:
        """绑定日志维护使用的数据库引擎。

        Args:
            engine: create_database_engine 创建的 SQLite 引擎，不可空。

        Returns:
            无；构造不连接数据库、不激活表或安排定时任务。

        Raises:
            DefectError: 非受管 SQLite 引擎。

        Side Effects:
            无。

        Time Semantics:
            同步构造，无时钟、等待或重试。
        """
        if engine.dialect.name != "sqlite":
            raise DefectError()
        self.engine = engine

    def purge_expired(self, now: datetime) -> PurgeResult:
        """原子清除严格超过共同保留期的两种日志。

        Args:
            now: 注入的 aware 当前时刻，转换 UTC 并保留微秒；不能取客户端日期。

        Returns:
            提交后的两种删除计数、实际保留期 N 和 cutoff=now-timedelta(days=N)。
            只删 occurred_at < cutoff；恰好 N 天、较新及未来记录都保留，无匹配返回零计数。

        Raises:
            AuditInputError: now 非 aware、UTC 换算或减 N 天溢出；不执行删除。
            InputError: 数据库或设置值损坏，禁止悄悄改用默认值。
            ConflictError: 写锁超时或删除约束冲突。
            ExternalError: 删除、提交、回滚或关闭 I/O 失败。
            DefectError: 引擎/SQL/映射错误。

        Side Effects:
            一个 BEGIN IMMEDIATE 内读取最新保留期（无行取 30），删除两表过期行并一次提交。
            任一表失败两表一起回滚；不删设置、不写递归的清除操作日志、不改报错表或作业记录。
            不按批次部分提交、不使用 offset 或上次清除时刻水位，不安排定时调用。

        Time Semantics:
            UTC 的一天固定 24 小时，独立于本机时区和 DST。每次完全按传入 now 重算截止；
            回拨时截止随之提前，未来记录不被误删；下一次仍扫描整个截止范围，不漏掉回拨后插入的旧记录。
            已清除的记录无法恢复，不声称跨时钟回拨保留已删除内容；不把负经过时长当冲突。
            SQLite BEGIN 最多等 5000 毫秒，无自动重试；不承诺磁盘 I/O 的硬实时上限。
        """
        moment = validate.moment(now)
        total_operations = 0
        total_logins = 0
        days = 0
        cutoff = moment
        op_more = True
        login_more = True
        session_more = True
        try:
            session_cutoff_text: str | None = format_utc_text(
                moment - timedelta(days=_SESSION_IDLE_DAYS)
            )
        except OverflowError:
            session_cutoff_text = None

        first_iteration = True
        while op_more or login_more or session_more:
            with session_scope(self.engine) as session, operation(session, write=True):
                if first_iteration:
                    days = get_retention(session)
                    try:
                        cutoff = moment - timedelta(days=days)
                    except OverflowError:
                        failure = validate.invalid("now")
                        raise failure from None
                    first_iteration = False
                op_deleted = 0
                if op_more:
                    op_subq = (
                        select(OperationLogRow.log_id)
                        .where(OperationLogRow.occurred_at < cutoff)
                        .order_by(OperationLogRow.occurred_at, OperationLogRow.log_id)
                        .limit(PURGE_BATCH_SIZE)
                    )
                    operations = session.execute(
                        delete(OperationLogRow).where(OperationLogRow.log_id.in_(op_subq))
                    )
                    op_deleted = cast(CursorResult[Any], operations).rowcount
                    op_more = op_deleted >= PURGE_BATCH_SIZE
                login_deleted = 0
                if login_more:
                    login_subq = (
                        select(LoginLogRow.log_id)
                        .where(LoginLogRow.occurred_at < cutoff)
                        .order_by(LoginLogRow.occurred_at, LoginLogRow.log_id)
                        .limit(PURGE_BATCH_SIZE)
                    )
                    logins = session.execute(
                        delete(LoginLogRow).where(LoginLogRow.log_id.in_(login_subq))
                    )
                    login_deleted = cast(CursorResult[Any], logins).rowcount
                    login_more = login_deleted >= PURGE_BATCH_SIZE
                if session_more:
                    if (
                        session_cutoff_text is not None
                        and session.scalar(
                            text(
                                "SELECT 1 FROM sqlite_master "
                                "WHERE type='table' AND name='account_sessions'"
                            )
                        )
                        is not None
                    ):
                        sess_res = session.execute(
                            text(
                                "DELETE FROM account_sessions WHERE token_digest IN ("
                                "SELECT token_digest FROM account_sessions "
                                "WHERE last_seen_at <= :session_cutoff "
                                "ORDER BY last_seen_at, token_digest LIMIT :batch_limit)"
                            ),
                            {
                                "session_cutoff": session_cutoff_text,
                                "batch_limit": PURGE_BATCH_SIZE,
                            },
                        )
                        sess_deleted = cast(CursorResult[Any], sess_res).rowcount
                        session_more = sess_deleted >= PURGE_BATCH_SIZE
                    else:
                        session_more = False
                total_operations += op_deleted
                total_logins += login_deleted
        return PurgeResult(total_operations, total_logins, days, cutoff)

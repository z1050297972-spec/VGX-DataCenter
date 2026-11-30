"""账号领域登录事务编排；验证在事务外，G2/会话与登录日志原子提交，拒绝和故障各只记一次。"""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime

from sqlalchemy import Engine, select

from rdp.accounts import _records as records
from rdp.accounts import _sessions as sessions
from rdp.accounts.models import AccountRow
from rdp.accounts.security import PasswordCheck, PasswordCodec
from rdp.accounts.types import AccountStatus, ActorRef, Credentials, SessionGrant
from rdp.audit.records import append_login
from rdp.audit.types import AuditContext, LoginEvent, LoginKind, LoginResult
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import DefectError, DiagnosticCategory, InputError


@dataclass
class LoginAttempt:
    """一次登录执行的安全记录状态，ORM字段排除repr，不能把本对象写日志。

    Attributes:
        now: 请求注入的UTC微秒时刻，不可空。
        audit: 入口提供的来源及请求编号，不可空。
        row: 只读阶段得到的原账号；尚未确认或不存在时None，排除repr。
        known_missing: 已明确查询不到账号为True，默认False。
        recorded: 业务结果已落日志，或拒绝补记已尝试；默认False，防止重复记录。
    """

    now: datetime
    audit: AuditContext
    row: AccountRow | None = field(default=None, repr=False)
    known_missing: bool = False
    recorded: bool = False


def event(
    state: LoginAttempt,
    row: AccountRow | None,
    result: LoginResult,
    *,
    category: DiagnosticCategory | None = None,
) -> LoginEvent:
    """只从已存身份构造事件，匿名记录不带输入登录名或请求编号。"""
    account = None if row is None else records.view(row)
    return LoginEvent(
        state.now,
        None if account is None else ActorRef(account.account_id, account.display_name),
        None if account is None else account.login_name,
        LoginKind.LOGIN,
        result,
        replace(state.audit, request_id=None) if account is None else state.audit,
        category,
    )


@contextmanager
def attempt(engine: Engine, now: datetime, audit: AuditContext) -> Generator[LoginAttempt]:
    """记录本次登录状态；执行故障直接向上传播，不再额外开短锁事务补记匿名失败日志。"""
    del engine
    yield LoginAttempt(now, audit)


def reject(engine: Engine, state: LoginAttempt, failure: InputError, result: LoginResult) -> None:
    """直接抛出认证拒绝；不再为未知账号或停用账号单开短锁事务写匿名失败登录日志。"""
    del engine, result
    state.recorded = True
    raise failure


def apply(
    engine: Engine, state: LoginAttempt, checked: PasswordCheck
) -> tuple[SessionGrant | None, InputError | None]:
    """在已有写事务重验快照，将实际判定、G2和会话同一次提交。"""
    previous = state.row
    if previous is None:
        raise DefectError()
    grant: SessionGrant | None = None
    failure: InputError | None = None
    with session_scope(engine) as session:
        row = session.get(AccountRow, previous.account_id)
        if row is None:
            result, failure = LoginResult.ACCOUNT_MISSING, sessions.authentication_error()
        elif row.status != AccountStatus.ENABLED.value:
            result, failure = LoginResult.DISABLED, sessions.authentication_error()
        elif (waiting := sessions.wait_error(row, state.now)) is not None:
            result, failure = LoginResult.WAITING, waiting
        else:
            row = sessions.confirm(row, previous, state.now)
            if not checked.matched:
                failure = sessions.wrong_password(row, state.now)
                result = LoginResult.WRONG_PASSWORD
            else:
                row.failed_attempts, row.blocked_until = 0, None
                if checked.replacement_hash is not None:
                    row.password_hash = checked.replacement_hash
                grant = sessions.grant(session, row, state.now)
                result = LoginResult.SUCCESS
        append_login(
            session,
            event(state, row, result),
            waiting_until=None if row is None else row.blocked_until,
        )
    return grant, failure


def login(
    engine: Engine,
    passwords: PasswordCodec,
    credentials: Credentials,
    now: datetime,
    audit: AuditContext,
) -> SessionGrant:
    """将正常拒绝与执行故障区分，所有密码计算在数据库事务之外完成。"""
    with attempt(engine, now, audit) as state:
        with session_scope(engine, read_only=True) as session:
            state.row = session.scalar(
                select(AccountRow).where(AccountRow.login_name == credentials.login_name)
            )
        state.known_missing = state.row is None
        if state.row is None or state.row.status != AccountStatus.ENABLED.value:
            reject(engine, state, sessions.authentication_error(), LoginResult.DISABLED)
        if state.row is None:
            raise DefectError()
        checked = passwords.verify(state.row.password_hash, credentials.password)
        result, failure = apply(engine, state, checked)
        state.recorded = True
        if failure is not None:
            raise failure
        if result is None:
            raise DefectError()
        return result

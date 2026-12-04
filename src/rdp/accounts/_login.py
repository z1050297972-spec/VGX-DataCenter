"""账号领域登录事务编排；验证在事务外，会话与登录日志原子提交。"""

from dataclasses import replace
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
from rdp.infra.diagnostics import DefectError, InputError


def _event(
    now: datetime, audit: AuditContext, row: AccountRow | None, result: LoginResult
) -> LoginEvent:
    """只从已存身份构造事件，匿名记录不带输入登录名或请求编号。"""
    account = None if row is None else records.view(row)
    return LoginEvent(
        now,
        None if account is None else ActorRef(account.account_id, account.display_name),
        None if account is None else account.login_name,
        LoginKind.LOGIN,
        result,
        replace(audit, request_id=None) if account is None else audit,
        None,
    )


def _apply(
    engine: Engine,
    account_id: int,
    now: datetime,
    audit: AuditContext,
    checked: PasswordCheck,
) -> tuple[SessionGrant | None, InputError | None]:
    """在写事务重读账号，将会话签发与登录日志同一次提交。"""
    grant: SessionGrant | None = None
    failure: InputError | None = None
    with session_scope(engine) as session:
        row = session.get(AccountRow, account_id)
        if row is None:
            result, failure = LoginResult.ACCOUNT_MISSING, sessions.authentication_error()
        elif row.status != AccountStatus.ENABLED.value:
            result, failure = LoginResult.DISABLED, sessions.authentication_error()
        elif not checked.matched:
            failure = sessions.wrong_password(row)
            result = LoginResult.WRONG_PASSWORD
        else:
            row.failed_attempts, row.blocked_until = 0, None
            if checked.replacement_hash is not None:
                row.password_hash = checked.replacement_hash
            grant = sessions.grant(session, row, now)
            result = LoginResult.SUCCESS
        append_login(session, _event(now, audit, row, result))
    return grant, failure


def login(
    engine: Engine,
    passwords: PasswordCodec,
    credentials: Credentials,
    now: datetime,
    audit: AuditContext,
) -> SessionGrant:
    """校验凭据并签发新会话，所有密码计算在数据库事务之外完成。"""
    with session_scope(engine, read_only=True) as session:
        row = session.scalar(
            select(AccountRow).where(AccountRow.login_name == credentials.login_name)
        )
    if row is None or row.status != AccountStatus.ENABLED.value:
        raise sessions.authentication_error()
    checked = passwords.verify(row.password_hash, credentials.password)
    result, failure = _apply(engine, row.account_id, now, audit, checked)
    if failure is not None:
        raise failure
    if result is None:
        raise DefectError()
    return result

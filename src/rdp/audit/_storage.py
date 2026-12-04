"""日志领域的SQLAlchemy存取边界，只转换数据库异常，不提交或打印运行日志。"""

import sqlite3
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from rdp.infra.db.connection import translate_database_error
from rdp.infra.diagnostics import DefectError


@contextmanager
def operation(session: Session, *, write: bool = False) -> Generator[None]:
    """校验只读边界并将驱动故障转换成四类异常，不能带出SQL参数。"""
    if write and session.info.get("rdp_read_only"):
        raise DefectError()
    try:
        engine = session.get_bind().engine
    except SQLAlchemyError:
        # 未绑定引擎不是业务数据错误；在取得数据库身份之前也必须保持四类异常边界。
        raise DefectError() from None
    try:
        yield
    except (SQLAlchemyError, sqlite3.Error, OSError) as error:
        failure = translate_database_error(
            error, database=Path(engine.url.database or "未知数据库"), operation="日志存取"
        )
        # 存量JSON可能已损坏，底层异常正文及SQL参数不能进入报告；保留安全类别和字段诊断。
        raise failure from None

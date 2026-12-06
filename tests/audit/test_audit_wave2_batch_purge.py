"""Wave 2 审计与会话维护 5000 行分批删除消除长写锁契约测试。"""

from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import event, func, insert, select

from rdp.accounts.models import SessionRow
from rdp.audit.models import LoginLogRow, OperationLogRow
from rdp.audit.service import PURGE_BATCH_SIZE, AuditMaintenance
from rdp.infra.db.connection import session_scope
from tests.accounts.accounts_support import NOW, model_database, model_row


def test_purge_expired_deletes_in_5000_row_batches_across_logs_and_sessions(
    tmp_path: Path,
) -> None:
    """验证契约：AuditMaintenance.purge_expired 按 5000 行上限分批删除超期操作日志、登录日志与过期会话，不误删保留期内记录。"""
    assert PURGE_BATCH_SIZE == 5000
    expired_time = NOW - timedelta(days=45)
    expired_session_time = NOW - timedelta(days=400)

    with model_database(tmp_path) as engine:
        with session_scope(engine) as session:
            acct = model_row("batch_admin", "administrator")
            session.add(acct)
            session.flush()
            acct_id = acct.account_id

            op_details: dict[str, object] = {
                "version": 1,
                "before": {"retention_days": 30},
                "after": {"retention_days": 30},
            }
            op_rows = [
                {
                    "occurred_at": expired_time,
                    "actor_id": acct_id,
                    "actor_name": "管理员",
                    "operation": "set_retention",
                    "object_kind": "audit_settings",
                    "object_id": "retention",
                    "object_name": "日志保留期",
                    "result": "success",
                    "failure_category": None,
                    "request_id": "123e4567e89b42d3a456426614174000",
                    "source_ip": "127.0.0.1",
                    "details": op_details,
                }
                for _ in range(5200)
            ] + [
                {
                    "occurred_at": NOW,
                    "actor_id": acct_id,
                    "actor_name": "管理员",
                    "operation": "set_retention",
                    "object_kind": "audit_settings",
                    "object_id": "retention",
                    "object_name": "日志保留期",
                    "result": "success",
                    "failure_category": None,
                    "request_id": "123e4567e89b42d3a456426614174000",
                    "source_ip": "127.0.0.1",
                    "details": op_details,
                }
                for _ in range(5)
            ]
            session.execute(insert(OperationLogRow), op_rows)

            login_rows = [
                {
                    "occurred_at": expired_time,
                    "account_id": acct_id,
                    "account_name": "管理员",
                    "login_name": "batch_admin",
                    "kind": "login",
                    "result": "success",
                    "source_ip": "127.0.0.1",
                    "request_id": "123e4567e89b42d3a456426614174000",
                    "failure_category": None,
                    "attempt_count": 1,
                    "waiting_until": None,
                }
                for _ in range(5150)
            ] + [
                {
                    "occurred_at": NOW,
                    "account_id": acct_id,
                    "account_name": "管理员",
                    "login_name": "batch_admin",
                    "kind": "login",
                    "result": "success",
                    "source_ip": "127.0.0.1",
                    "request_id": "123e4567e89b42d3a456426614174000",
                    "failure_category": None,
                    "attempt_count": 1,
                    "waiting_until": None,
                }
                for _ in range(3)
            ]
            session.execute(insert(LoginLogRow), login_rows)

            session.add_all(
                [
                    SessionRow(
                        token_digest="a" * 64,
                        account_id=acct_id,
                        created_at=expired_session_time,
                        last_seen_at=expired_session_time,
                    ),
                    SessionRow(
                        token_digest="b" * 64,
                        account_id=acct_id,
                        created_at=NOW,
                        last_seen_at=NOW,
                    ),
                ]
            )

        op_delete_batches = 0
        login_delete_batches = 0

        def count_deletes(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            nonlocal op_delete_batches, login_delete_batches
            upper = statement.lstrip().upper()
            if upper.startswith("DELETE FROM OPERATION_LOGS"):
                op_delete_batches += 1
            elif upper.startswith("DELETE FROM LOGIN_LOGS"):
                login_delete_batches += 1

        event.listen(engine, "before_cursor_execute", count_deletes)
        try:
            summary = AuditMaintenance(engine).purge_expired(now=NOW)
        finally:
            event.remove(engine, "before_cursor_execute", count_deletes)

        assert summary.operation_count == 5200
        assert summary.login_count == 5150
        # 5200 与 5150 行各分两批（5000 + 余量）删除，绝不单事务全表长锁。
        assert op_delete_batches == 2
        assert login_delete_batches == 2

        with session_scope(engine, read_only=True) as session:
            assert session.scalar(select(func.count()).select_from(OperationLogRow)) == 5
            assert session.scalar(select(func.count()).select_from(LoginLogRow)) == 3
            remaining_sessions = tuple(session.scalars(select(SessionRow.token_digest)))
            assert remaining_sessions == ("b" * 64,)

"""Wave 2 Argon2 四路并发信号量防 OOM、同会话并发刷新去重与过期会话批量清理契约测试。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier
from typing import Any

import pytest
from sqlalchemy import event, select

import rdp.accounts.security as security_mod
from rdp.accounts.models import SessionRow
from rdp.accounts.security import PasswordCodec
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import ExternalError
from tests.accounts.accounts_support import (
    AUDIT_CONTEXT,
    EXAMPLE_SECRET,
    NOW,
    HeldHasher,
    close_workers,
    scenario,
)


def test_argon2_bounded_semaphore_caps_concurrency_at_4_and_raises_502_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证契约：PasswordCodec.hash 与 verify 共享 4 路信号量，满载超时抛 502 ExternalError 且释放后恢复。"""
    assert security_mod.ARGON2_CONCURRENCY_LIMIT == 4
    monkeypatch.setattr(security_mod, "ARGON2_ACQUIRE_TIMEOUT_S", 0.15)

    hasher = HeldHasher()
    codec = PasswordCodec(hasher)
    encoded = codec.hash(EXAMPLE_SECRET)

    hasher.hold.set()
    pool = ThreadPoolExecutor(max_workers=4)
    try:
        futures = [pool.submit(codec.hash, EXAMPLE_SECRET) for _ in range(4)]
        assert hasher.wait_entered(4)
        assert hasher.active == 4

        with pytest.raises(ExternalError) as hash_busy:
            codec.hash(EXAMPLE_SECRET)
        assert "哈希资源繁忙" in hash_busy.value.diagnostics[0].actual

        with pytest.raises(ExternalError) as verify_busy:
            codec.verify(encoded, EXAMPLE_SECRET)
        assert "哈希资源繁忙" in verify_busy.value.diagnostics[0].actual
        assert hasher.maximum == 4
        hasher.release.set()
        assert all(f.result(timeout=5.0).startswith("$argon2id$") for f in futures)
    finally:
        close_workers(pool, hasher)

    hasher.hold.clear()
    check = codec.verify(encoded, EXAMPLE_SECRET)
    assert check.matched is True


def test_concurrent_session_touch_dedup_and_purge_expired_sessions(tmp_path: Path) -> None:
    """验证契约：同一令牌多页签并发到达 60s 刷新阈值只提交一次写事务，且后台维护准确清理过期会话行。"""
    with scenario(tmp_path) as (service, grant):
        touch_time = NOW + timedelta(seconds=65)
        update_count = 0

        def count_updates(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            nonlocal update_count
            if statement.lstrip().upper().startswith("UPDATE ACCOUNT_SESSIONS"):
                update_count += 1

        gate = Barrier(10, timeout=5.0)

        def tab_authenticate() -> int:
            gate.wait()
            ident = service.authenticate(grant.token, now=touch_time, audit=AUDIT_CONTEXT)
            return ident.account.account_id

        event.listen(service.engine, "before_cursor_execute", count_updates)
        try:
            with ThreadPoolExecutor(max_workers=10) as executor:
                futures = [executor.submit(tab_authenticate) for _ in range(10)]
                account_ids = [f.result(timeout=10.0) for f in futures]
            # 紧接的同窗口后续请求命中内存最近刷新缓存，零重复 UPDATE。
            follow = service.authenticate(
                grant.token, now=touch_time + timedelta(seconds=5), audit=AUDIT_CONTEXT
            )
        finally:
            event.remove(service.engine, "before_cursor_execute", count_updates)

        assert account_ids == [grant.identity.account.account_id] * 10
        assert follow.activity_refreshed is False
        assert update_count == 1

        # 插入两条超过空闲有效期的陈旧会话行，验证 purge_expired_sessions 只删过期会话、保留活跃会话。
        expired_seen = NOW - timedelta(days=400)
        with session_scope(service.engine) as session:
            for idx in range(2):
                session.add(
                    SessionRow(
                        token_digest=f"{idx:064x}",
                        account_id=grant.identity.account.account_id,
                        created_at=expired_seen,
                        last_seen_at=expired_seen,
                    )
                )

        deleted = service.purge_expired_sessions(now=touch_time)
        assert deleted == 2
        with session_scope(service.engine, read_only=True) as session:
            remaining = tuple(session.scalars(select(SessionRow.token_digest)))
        assert remaining == (grant.identity.token_digest,)

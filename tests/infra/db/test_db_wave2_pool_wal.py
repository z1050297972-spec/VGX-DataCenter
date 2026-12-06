"""Wave 2 数据库连接池容量、WAL 截断上限与首次并发初始化契约测试。"""

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

from sqlalchemy import text
from sqlalchemy.pool import NullPool, QueuePool

from rdp.infra.db.connection import create_database_engine, session_scope


def test_engine_pool_bounds_and_wal_cache_pragmas(tmp_path: Path) -> None:
    """验证契约：连接池非 NullPool 且支持 20 路并发借出，逐连接配置 WAL 64MiB 上限、自动检查点与 16MiB 页缓存。"""
    db_path = tmp_path / "wave2_pool.sqlite3"
    engine = create_database_engine(db_path)
    try:
        assert not isinstance(engine.pool, NullPool)
        assert isinstance(engine.pool, QueuePool)
        assert engine.pool.size() == 16

        for _ in range(2):
            with engine.connect() as conn:
                assert conn.exec_driver_sql("PRAGMA journal_mode").scalar() == "wal"
                assert conn.exec_driver_sql("PRAGMA journal_size_limit").scalar() == 67_108_864
                assert conn.exec_driver_sql("PRAGMA wal_autocheckpoint").scalar() == 2000
                assert conn.exec_driver_sql("PRAGMA cache_size").scalar() == -16_384

        # 默认 5+10=15 连接池在 20 线程栅栏同步借出时会超时死锁；16+32=48 池必须全部顺畅借出。
        barrier = Barrier(20, timeout=5.0)

        def checkout_worker() -> int:
            with session_scope(engine, read_only=True) as session:
                val = session.scalar(text("SELECT 1"))
                barrier.wait()
                return int(val or 0)

        with ThreadPoolExecutor(max_workers=20) as executor:
            futures = [executor.submit(checkout_worker) for _ in range(20)]
            assert [f.result(timeout=10.0) for f in futures] == [1] * 20
    finally:
        engine.dispose()


def test_concurrent_first_connections_serialize_wal_init(tmp_path: Path) -> None:
    """验证契约：全新引擎首次被 8 线程同时连接时，引擎级互斥锁串行完成 WAL 初始化且零锁竞争报错。"""
    db_path = tmp_path / "wave2_first_wal.sqlite3"
    engine = create_database_engine(db_path)
    start_gate = Barrier(8, timeout=5.0)

    def first_connect() -> tuple[str, int]:
        start_gate.wait()
        with engine.connect() as conn:
            mode = str(conn.exec_driver_sql("PRAGMA journal_mode").scalar())
            limit = int(conn.exec_driver_sql("PRAGMA journal_size_limit").scalar() or 0)
            return mode, limit

    try:
        with ThreadPoolExecutor(max_workers=8) as executor:
            futures = [executor.submit(first_connect) for _ in range(8)]
            results = [f.result(timeout=10.0) for f in futures]
        assert results == [("wal", 67_108_864)] * 8
    finally:
        engine.dispose()

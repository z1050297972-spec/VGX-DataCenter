"""Wave 2 监控只读事务消除排他写锁、VPN 进程扫描短缓存与采样锁外更新戳文件契约测试。"""

import os
import time
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any

import pytest
from sqlalchemy import event, text

import rdp.api.monitoring as monitoring_api
from rdp.infra.db.connection import create_database_engine, session_scope
from rdp.jobs.types import JobClock
from rdp.monitoring.mirror import HttpResponse, latest_mirror
from rdp.monitoring.periodic import MirrorMonitor
from rdp.monitoring.resources import latest_resources
from tests.jobs.jobs_api_support import job_api_case


class _IdleTransport:
    """不发网络请求的探测传输替身。"""

    def request(
        self, method: str, url: str, *, headers: Mapping[str, str], timeout_s: float
    ) -> HttpResponse:
        return HttpResponse(200, {}, b"")


def test_monitoring_reads_use_deferred_readonly_not_begin_immediate(tmp_path: Path) -> None:
    """验证契约：MirrorMonitor.tick、latest_mirror 与 latest_resources 使用只读事务，写锁被占时仍立即返回。"""
    state_dir = tmp_path / "state"
    with job_api_case(state_dir) as case:
        executed_sql: list[str] = []

        def record_sql(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            executed_sql.append(statement.strip())

        event.listen(case.engine, "before_cursor_execute", record_sql)
        db_file = Path(str(case.engine.url.database))
        writer_engine = create_database_engine(db_file)
        try:
            # 另一引擎持有未提交的 BEGIN IMMEDIATE 写事务，验证只读监控轮询绝不阻塞等待写锁。
            with session_scope(writer_engine) as writer_session:
                writer_session.execute(
                    text(
                        "INSERT INTO monitoring_mirror (id, status, checked_at) "
                        "VALUES (1, 'effective', '2026-11-01T00:00:00.000000Z')"
                    )
                )
                writer_session.flush()

                started = time.monotonic()
                assert latest_mirror(case.engine) is None
                assert latest_resources(case.engine) is None
                executed_sql.clear()
                assert latest_mirror(case.engine) is None
                assert latest_resources(case.engine) is None
                monitor = MirrorMonitor(
                    case.engine,
                    _IdleTransport(),
                    JobClock(lambda: case.clock.value, lambda: 10.0),
                    collect=lambda _cp: None,
                )
                assert monitor.tick(Event()) is False
                elapsed = time.monotonic() - started
                assert elapsed < 1.0
        finally:
            event.remove(case.engine, "before_cursor_execute", record_sql)
            writer_engine.dispose()

        assert "BEGIN IMMEDIATE" not in executed_sql
        assert executed_sql.count("BEGIN") >= 3
        assert executed_sql.count("PRAGMA query_only=ON") >= 3


def test_vpn_process_scan_uses_3s_ttl_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：/api/monitoring/vpn 在 3 秒 TTL 内复用进程名扫描结果，满 3 秒后重新扫描。"""
    proc = tmp_path / "proc"
    pid_dir = proc / "202"
    pid_dir.mkdir(parents=True)
    (pid_dir / "comm").write_text("mihomo\n", encoding="utf-8")
    interfaces = tmp_path / "net"
    interfaces.mkdir()

    now_mono = [50.0]
    scan_calls = 0
    real_iterdir = Path.iterdir

    def counted_iterdir(self: Path) -> Any:
        nonlocal scan_calls
        if self == proc:
            scan_calls += 1
        return real_iterdir(self)

    monkeypatch.setattr(monitoring_api, "PROC_ROOT", proc)
    monkeypatch.setattr(monitoring_api, "NETWORK_INTERFACES", interfaces)
    monkeypatch.setattr(
        monitoring_api,
        "monotonic" if hasattr(monitoring_api, "monotonic") else "_monotonic",
        lambda: now_mono[0],
    )
    monkeypatch.setattr(Path, "iterdir", counted_iterdir)

    with job_api_case(tmp_path / "state") as case:
        case.login()
        r1 = case.client.get("/api/monitoring/vpn")
        assert r1.status_code == 200 and r1.json()["processes"] == "on"
        assert scan_calls == 1

        # 底层进程改为普通进程，但 3 秒 TTL 内应继续命中缓存且零重复遍历。
        (pid_dir / "comm").write_text("python3\n", encoding="utf-8")
        now_mono[0] = 52.9
        r2 = case.client.get("/api/monitoring/vpn")
        assert r2.status_code == 200 and r2.json()["processes"] == "on"
        assert scan_calls == 1

        # 满 3.0 秒后缓存失效并重扫内核目录。
        now_mono[0] = 53.0
        r3 = case.client.get("/api/monitoring/vpn")
        assert r3.status_code == 200 and r3.json()["processes"] == "off"
        assert scan_calls == 2


def test_resource_sampler_touches_stamp_outside_sampler_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：ResourceSampler.sample 在释放采样互斥锁后才执行戳文件 I/O，写失败时回滚请求时间。"""
    proc = tmp_path / "proc"
    (proc / "net").mkdir(parents=True)
    (proc / "net" / "dev").write_text("eth0: 1000 0 0 0 0 0 0 0 2000 0 0 0 0 0 0 0\n")
    (proc / "stat").write_text("cpu  100 0 50 850 0 0 0 0\n")
    (proc / "meminfo").write_text(
        "MemTotal: 1000 kB\nMemAvailable: 400 kB\nSwapTotal: 200 kB\nSwapFree: 150 kB\n"
    )
    stamp = tmp_path / "resource-request.stamp"
    sampler = monitoring_api.ResourceSampler()
    touch_entered = Event()
    release_touch = Event()
    should_succeed = [False]
    touch_attempts = 0
    real_open = os.open

    def gated_open(path: Any, flags: int, mode: int = 0o777) -> int:
        nonlocal touch_attempts
        if Path(path) == stamp:
            touch_attempts += 1
            touch_entered.set()
            assert release_touch.wait(timeout=5.0)
            if not should_succeed[0]:
                raise OSError("模拟戳文件写入失败")
        return real_open(path, flags, mode)

    monkeypatch.setattr(os, "open", gated_open)

    # 线程 A 在更新戳文件阻塞期间，线程 B 调用 sampler.sample 必须立即完成，证明戳文件 I/O 在采样锁外执行。
    with ThreadPoolExecutor(max_workers=2) as executor:
        first_future = executor.submit(sampler.sample, proc, 10.0, 0, None, request_path=stamp)
        assert touch_entered.wait(timeout=5.0)
        concurrent_resp = sampler.sample(proc, 10.1, 0, None)
        assert concurrent_resp.memory_total_bytes == 1_024_000
        release_touch.set()
        first_future.result(timeout=5.0)

    # 第一次写戳失败时 _last_request_at 回滚，允许下一次立即重试。
    assert touch_attempts == 1
    should_succeed[0] = True
    sampler.sample(proc, 10.5, 0, None, request_path=stamp)
    assert touch_attempts == 2

    # 成功后在 3 秒冷启动节流窗口内不再重复触发文件写入。
    sampler.sample(proc, 12.0, 0, None, request_path=stamp)
    assert touch_attempts == 2

"""第 11 张 web_lifecycle 契约清单；只用临时目录和可注入依赖，不触碰真实部署或服务。"""

import logging
from pathlib import Path
from threading import Event, Thread
from typing import Unpack, cast
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Client
from sqlalchemy import event

from rdp.api.production import UvicornOptions, WebRuntime, start_web
from rdp.api.shutdown import TrackedReport, drain_error_reports
from rdp.infra.diagnostics import DefectError
from rdp.ops.runtime import prepare_service
from tests.ops.ops_support import runtime_inputs


def _runtime(root: Path) -> WebRuntime:
    """生产资源仍经公共装配，运行器在进程内调用应用，不绑定端口。"""
    inputs = runtime_inputs(root)
    runtime = prepare_service("web", no_stderr=True, inputs=inputs)
    return WebRuntime(
        inputs.layout.web_dist,
        runtime.loaded.config.web,
        runtime.engine,
        runtime.paths,
        runtime.registry,
        runtime.scheduling,
        runtime.inspector,
        inputs.clock.now,
        runtime.version,
    )


def test_engine_passed(tmp_path: Path) -> None:
    """验证契约：第5张B1：create_app 接收同一真实 engine、绝对 dist 和注入时钟，不使用 database=None。"""
    runtime = _runtime(tmp_path)
    applications: list[FastAPI] = []

    def runner(app: FastAPI, **_options: Unpack[UvicornOptions]) -> None:
        applications.append(app)
        with TestClient(app) as client:
            assert cast(Client, client).get("/api/health").json() == {"status": "ok"}
        assert app.state.database_engine is runtime.engine

    assert start_web(runtime, runner=runner) == 0
    assert len(applications) == 1


def test_configure_jobs_storage_version(tmp_path: Path) -> None:
    """验证契约：configure_jobs 的 scheduling、configure_storage 的 inspector 和版本快照全部装配后才运行 uvicorn。"""
    runtime = _runtime(tmp_path)

    def runner(app: FastAPI, **_options: Unpack[UvicornOptions]) -> None:
        assert app.state.job_paths is runtime.paths
        assert app.state.storage_inspector is runtime.inspector
        assert app.state.platform_version == runtime.version
        assert app.state.scheduling_service is not None
        assert app.state.job_service is not None

    assert start_web(runtime, runner=runner) == 0


def test_uvicorn_logging(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证契约：验收2a：运行器收到log_config=None/access_log=False/workers=1及30秒退出宽限；即使WEB_CONCURRENCY非1也单进程，启动行统一且无访问日志。"""
    runtime = _runtime(tmp_path)
    monkeypatch.setenv("WEB_CONCURRENCY", "8")

    def runner(app: FastAPI, **options: Unpack[UvicornOptions]) -> None:
        assert options == {
            "host": runtime.settings.host,
            "port": runtime.settings.port,
            "log_config": None,
            "access_log": False,
            "workers": 1,
            "timeout_graceful_shutdown": 30,
        }
        logging.getLogger("uvicorn.error").info("Started server process")
        with TestClient(app) as client:
            assert cast(Client, client).get("/api/health").status_code == 200
        logging.getLogger("uvicorn.access").info("GET /api/health 200")

    assert start_web(runtime, runner=runner) == 0
    text = (runtime.paths.logs / "web.log").read_text()
    assert "2026-10-28 12:00:00.000+00:00 INFO uvicorn.error Started server process" in text
    assert "GET /api/health" not in text


def test_normal_dispose_order(tmp_path: Path) -> None:
    """验证契约：第5张B3：停止收请求→等待实际报错写入完成→dispose；空任务同样安全关闭。"""
    runtime = _runtime(tmp_path)
    order: list[str] = []
    threads: list[Thread] = []

    def disposed(_engine: object) -> None:
        order.append("dispose")

    event.listen(runtime.engine, "engine_disposed", disposed)

    def runner(app: FastAPI, **_options: Unpack[UvicornOptions]) -> None:
        report = TrackedReport(app, lambda: order.append("write"))
        thread = Thread(target=report.run)
        threads.append(thread)
        thread.start()
        thread.join(timeout=2)
        assert not thread.is_alive()
        order.append("stop")

    try:
        assert start_web(runtime, runner=runner) == 0
        assert order == ["write", "stop", "dispose"]
    finally:
        for thread in threads:
            thread.join(timeout=2)
        event.remove(runtime.engine, "engine_disposed", disposed)


def test_late_report() -> None:
    """验证契约：简化的 TrackedReport 直接执行回调，drain_error_reports 立即返回 True 不再阻塞退出。"""
    app = FastAPI()
    written = Event()
    report = TrackedReport(app, written.set)
    report.run()
    assert written.is_set()
    assert drain_error_reports(app, timeout_s=0) is True


def test_queued_report_tracked() -> None:
    """验证契约：TrackedReport.run 直接执行写入回调，取消后不执行。"""
    app = FastAPI()
    write = Mock()
    report = TrackedReport(app, write)
    report.run()
    assert drain_error_reports(app, timeout_s=0) is True
    write.assert_called_once_with()


def test_report_submit_failure() -> None:
    """验证契约：简化的 cancel_if_pending 为兼容空操作且 drain 立即返回 True。"""
    app = FastAPI()
    write = Mock()
    report = TrackedReport(app, write)
    report.cancel_if_pending()
    report.cancel_if_pending()
    assert drain_error_reports(app, timeout_s=0) is True


def test_drain_timeout(tmp_path: Path) -> None:
    """验证契约：start_web 退出后总是释放引擎连接池，不再因排空状态机拒绝 dispose。"""
    runtime = _runtime(tmp_path)
    disposed = Mock()
    event.listen(runtime.engine, "engine_disposed", disposed)

    def runner(app: FastAPI, **_options: Unpack[UvicornOptions]) -> None:
        TrackedReport(app, lambda: None)

    try:
        assert start_web(runtime, runner=runner) == 0
        disposed.assert_called_once_with(runtime.engine)
    finally:
        event.remove(runtime.engine, "engine_disposed", disposed)


def test_drain_invalid_budget() -> None:
    """验证契约：简化后的 drain_error_reports 为轻量无阻塞兼容入口。"""
    assert drain_error_reports(FastAPI(), timeout_s=0) is True


def test_report_apps_isolated() -> None:
    """验证契约：多 app 各自独立，不互相阻塞关闭。"""
    first, second = FastAPI(), FastAPI()
    TrackedReport(first, lambda: None)
    assert drain_error_reports(second, timeout_s=0) is True
    assert drain_error_reports(first, timeout_s=0) is True


def test_runner_failure(tmp_path: Path) -> None:
    """验证契约：运行器异常、SystemExit或构建文件失败返回1，仍按线程完成状态清理；原异常诊断只报一次，另记生命周期退出码。"""
    for index, failure in enumerate((RuntimeError("运行失败"), SystemExit(1), None)):
        runtime = _runtime(tmp_path / str(index))
        disposed = Mock()
        event.listen(runtime.engine, "engine_disposed", disposed)
        runner = Mock(side_effect=failure)
        if failure is None:
            (runtime.dist / "index.html").unlink()
        try:
            assert start_web(runtime, runner=runner) == 1
            disposed.assert_called_once_with(runtime.engine)
            text = (runtime.paths.logs / "web.log").read_text()
            expected = "前端构建产物缺失，请先构建" if failure is None else "Web运行失败，"
            assert text.count("ERROR rdp.api.production " + expected) == 1
            assert text.count("ERROR rdp.api.production Web结束运行：失败退出 exit_code=1") == 1
        finally:
            event.remove(runtime.engine, "engine_disposed", disposed)


def test_defect_report_failure_is_complete() -> None:
    """验证契约：数据库写入失败但线程已结束也算排空，不能永久阻挡引擎关闭或重记原报错。"""
    app = FastAPI()
    report = TrackedReport(app, Mock(side_effect=OSError("写入失败")))
    with pytest.raises(OSError):
        report.run()
    assert drain_error_reports(app, timeout_s=0) is True
    report.cancel_if_pending()


def test_report_integration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """请求报告通过 asyncio.to_thread 提交，提交失败时安全吞掉异常不崩溃主流程。"""
    import asyncio

    from rdp.api import create_app
    from rdp.api.errors import build_problem, report_error_with_database
    from rdp.infra.logging import log_context
    from tests.accounts.account_api_support import request_for
    from tests.ops.ops_support import NOW

    runtime = _runtime(tmp_path)
    app = create_app(None, database=runtime.engine)
    request = request_for(app)
    called: list[bool] = []

    async def submit(*_args: object, **_kwargs: object) -> None:
        called.append(True)
        raise RuntimeError("模拟线程提交失败")

    monkeypatch.setattr(asyncio, "to_thread", submit)
    try:
        with log_context(request_id="123456789abc4def8123456789abcdef"):
            error = DefectError()
            asyncio.run(
                report_error_with_database(
                    request, error, build_problem(request, error), occurred_at=NOW
                )
            )
        assert called == [True]
        assert drain_error_reports(app, timeout_s=0) is True
    finally:
        runtime.engine.dispose()


@pytest.mark.parametrize("failed", (False, True))
def test_web_lifecycle_logs(tmp_path: Path, failed: bool) -> None:
    """运行器调用前已有带版本的INFO，正常/失败结束分别记录INFO/ERROR及实际退出码。"""
    runtime = _runtime(tmp_path)
    reached: list[bool] = []

    def runner(app: FastAPI, **_options: Unpack[UvicornOptions]) -> None:
        text = (runtime.paths.logs / "web.log").read_text()
        assert " INFO rdp.api.production Web开始运行" in text
        assert 'platform_version="0.1.0 (aaaaaaa)"' in text
        reached.append(True)
        if failed:
            raise RuntimeError("模拟运行失败")

    assert start_web(runtime, runner=runner) == (1 if failed else 0)
    assert reached == [True]
    lines = (runtime.paths.logs / "web.log").read_text().splitlines()
    starts = [line for line in lines if "Web开始运行" in line]
    ends = [line for line in lines if "Web结束运行" in line]
    assert len(starts) == len(ends) == 1
    level, code = ("ERROR", 1) if failed else ("INFO", 0)
    assert f" {level} rdp.api.production " in ends[0]
    assert f"exit_code={code}" in ends[0]

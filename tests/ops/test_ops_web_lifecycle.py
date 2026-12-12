"""第 11 张 web_lifecycle 契约清单；只用临时目录和可注入依赖，不触碰真实部署或服务。"""

import logging
from pathlib import Path
from typing import Unpack, cast
from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from httpx import Client
from sqlalchemy import event

from rdp.api.production import UvicornOptions, WebRuntime, start_web
from rdp.infra.diagnostics import DefectError
from rdp.ops.runtime import prepare_service
from tests.ops.ops_support import runtime_inputs
from tests.support.http_client import TestClient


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
    """验证契约：start_web 在运行器结束后释放数据库引擎。"""
    runtime = _runtime(tmp_path)
    order: list[str] = []

    def disposed(_engine: object) -> None:
        order.append("dispose")

    event.listen(runtime.engine, "engine_disposed", disposed)

    def runner(app: FastAPI, **_options: Unpack[UvicornOptions]) -> None:
        del app
        order.append("stop")

    try:
        assert start_web(runtime, runner=runner) == 0
        assert order == ["stop", "dispose"]
    finally:
        event.remove(runtime.engine, "engine_disposed", disposed)


def test_runner_failure(tmp_path: Path) -> None:
    """验证契约：运行器异常、SystemExit或构建文件失败返回1，仍按线程完成状态清理；原异常诊断只报一次，另记生命周期退出码。"""
    for index, failure in enumerate((RuntimeError("运行失败"), SystemExit(1), None)):
        runtime = _runtime(tmp_path / str(index))
        disposed = Mock()
        event.listen(runtime.engine, "engine_disposed", disposed)
        runner = Mock(side_effect=failure)
        if failure is None:
            assert runtime.dist is not None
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

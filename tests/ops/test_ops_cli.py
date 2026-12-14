"""第 11 张 cli 契约清单；只用临时目录和可注入依赖，不触碰真实部署或服务。"""

import io
import logging
import sys
from contextlib import nullcontext
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest

from rdp import cli as entry
from rdp.ops.cli import Command, Console, parse_command, run_cli, run_maintenance
from tests._paths import REPO_ROOT
from tests.ops.ops_support import runtime_inputs


def _console() -> Console:
    """用内存流和固定非真实密码代替终端。"""
    return Console(io.StringIO(), io.StringIO(), lambda _: "test-password-value")


def test_help_without_environment() -> None:
    """验证契约：验收1：顶层和 web/worker/migrate/create-admin/reset-password/status 的 --help 返回0，不读配置、不建目录。"""
    for command in (
        [],
        ["web"],
        ["worker"],
        ["migrate"],
        ["create-admin"],
        ["reset-password"],
        ["status"],
    ):
        console = _console()
        with pytest.raises(SystemExit) as caught:
            parse_command([*command, "--help"], console=console)
        assert caught.value.code == 0
        assert "usage:" in cast(io.StringIO, console.stdout).getvalue()
        assert cast(io.StringIO, console.stderr).getvalue() == ""


def test_invalid_arguments() -> None:
    """验证契约：验收1：缺命令、缺账号参数、未知选项、缩写和 status 互斥选项冲突返回2，不执行动作。"""
    for args in (
        [],
        ["unknown"],
        ["create-admin"],
        ["reset-password"],
        ["web", "--no-st"],
        ["web", "--password", "hidden"],
        ["worker", "--api-only"],
        ["status", "--unexpected"],
        ["status", "--active-jobs", "--worker-stopped"],
    ):
        console = _console()
        with pytest.raises(SystemExit) as caught:
            parse_command(args, console=console)
        assert caught.value.code == 2
        assert cast(io.StringIO, console.stderr).getvalue()
    assert parse_command(["worker", "--no-stderr"], console=_console()) == Command("worker", True)
    assert parse_command(["web", "--api-only"], console=_console()) == Command("web", api_only=True)
    assert parse_command(["status"], console=_console()) == Command("status", status_check=None)
    assert (
        parse_command(["create-admin", "admin", "管理员"], console=_console()).display_name
        == "管理员"
    )


def test_main_argument_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """验证契约：main(None) 使用 sys.argv，显式空序列不回退；生产依赖在调用时创建，导入无副作用。"""
    dispatch = Mock(return_value=7)
    monkeypatch.setattr(entry, "run_cli", dispatch, raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(sys, "argv", ["rdp", "--version"])
    assert entry.main(None) == 7
    assert dispatch.call_args.args[0] == ["--version"]
    assert dispatch.call_args.kwargs["inputs"].home == tmp_path
    assert entry.main([]) == 7
    assert dispatch.call_args.args[0] == []
    assert list(tmp_path.iterdir()) == []


def test_console_entry_registration() -> None:
    """验证契约：pyproject 的 rdp 入口与 python -m rdp 共用 main；进程包装用 sys.exit 保留非零退出码。"""
    import ast
    import tomllib

    root = REPO_ROOT
    project = tomllib.loads((root / "pyproject.toml").read_text())
    assert project["project"]["scripts"]["rdp"] == "rdp.cli:main"
    source = ast.parse((root / "src/rdp/__main__.py").read_text())
    assert any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "exit"
        for node in ast.walk(source)
    )


def test_version_output(tmp_path: Path) -> None:
    """验证契约：M2：--version 输出包版本与七位提交号加换行，不初始化数据库或日志，不调用 git。"""
    inputs = runtime_inputs(tmp_path, migrated=False)
    console = _console()
    forbidden = Mock(side_effect=AssertionError("不能启动服务"))
    assert (
        run_cli(["--version"], inputs=inputs, console=console, web=forbidden, signals=forbidden)
        == 0
    )
    assert cast(io.StringIO, console.stdout).getvalue() == "0.1.0 (aaaaaaa)\n"
    assert not (inputs.home / "state").exists()


def test_service_version_gate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """验证契约：缺失或旧版数据库启动时自动迁移并进入运行器；领先版、未知版和无版本业务库拒绝 web/worker。"""
    import sqlite3

    from rdp.infra.config import load_config
    from rdp.infra.state import state_paths

    # 缺失数据库时启动自动向前迁移到最新版本并进入运行器。
    inputs = runtime_inputs(tmp_path / "auto-empty", migrated=False)
    runner = Mock(return_value=0)
    assert run_cli(["web"], inputs=inputs, console=_console(), web=runner, signals=Mock()) == 0
    runner.assert_called_once()

    # 领先版、未知版和已有业务表但无版本表仍拒绝启动，提示 rdp migrate。
    for index, revision in enumerate(("9999_future", "unknown", "empty")):
        inputs = runtime_inputs(tmp_path / str(index), migrated=True)
        database = state_paths(
            load_config(environ=inputs.environ, home=inputs.home).config, ()
        ).database
        with sqlite3.connect(database) as connection:
            if revision == "empty":
                connection.execute("DROP TABLE alembic_version")
            else:
                connection.execute("UPDATE alembic_version SET version_num=?", (revision,))
        for name in ("web", "worker"):
            forbidden = Mock(side_effect=AssertionError("版本不符不能启动"))
            assert (
                run_cli([name], inputs=inputs, console=_console(), web=forbidden, signals=forbidden)
                == 1
            )
            forbidden.assert_not_called()
            assert "rdp migrate" in capsys.readouterr().err


def test_no_stderr(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """验证契约：验收2：web/worker --no-stderr 时启动及运行错误日志只写各自文件，stderr 无日志。"""
    inputs = runtime_inputs(tmp_path)

    def web(runtime: object) -> int:
        from rdp.ops.runtime import ServiceRuntime

        assert isinstance(runtime, ServiceRuntime)
        try:
            logging.getLogger("rdp.test").error("运行故障")
            return 1
        finally:
            runtime.engine.dispose()

    assert (
        run_cli(
            ["web", "--no-stderr"],
            inputs=inputs,
            console=_console(),
            web=web,
            signals=lambda _: nullcontext(),
        )
        == 1
    )
    assert capsys.readouterr().err == ""
    assert "运行故障" in (inputs.home / "state/logs/web.log").read_text()


def test_foreground_stderr(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """验证契约：前台默认同时写 stderr 和本进程文件，--no-stderr 不串改另一个进程的设置。"""
    inputs = runtime_inputs(tmp_path)

    def web(runtime: object) -> int:
        from rdp.ops.runtime import ServiceRuntime

        assert isinstance(runtime, ServiceRuntime)
        runtime.engine.dispose()
        logging.getLogger("rdp.test").info("前台输出")
        return 0

    assert (
        run_cli(
            ["web"], inputs=inputs, console=_console(), web=web, signals=lambda _: nullcontext()
        )
        == 0
    )
    assert "前台输出" in capsys.readouterr().err
    assert "前台输出" in (inputs.home / "state/logs/web.log").read_text()


def test_migrate_dispatch(tmp_path: Path) -> None:
    """验证契约：migrate 只初始化状态并迁移到唯一 head，输出版本/备份摘要，不装配前端、调度或 GPU。"""
    from rdp.infra.config import load_config
    from rdp.infra.db.migration import check_database_version
    from rdp.infra.state import state_paths

    inputs = runtime_inputs(tmp_path, migrated=False)
    console = _console()
    assert run_maintenance(Command("migrate"), inputs=inputs, console=console) == 0
    paths = state_paths(load_config(environ=inputs.environ, home=inputs.home).config, ())
    check_database_version(paths.database)
    assert "0026_single_root_datasets" in cast(io.StringIO, console.stdout).getvalue()


def test_accounts_require_current_database(tmp_path: Path) -> None:
    """验证契约：账号命令拒绝旧库，不自动迁移，不在读取密码前开始写事务；失败关闭引擎。"""
    from rdp.infra.diagnostics import InputError

    inputs = runtime_inputs(tmp_path, migrated=False)
    read = Mock(side_effect=AssertionError("不能读密码"))
    console = Console(io.StringIO(), io.StringIO(), read)
    for command in (
        Command("create-admin", login_name="admin", display_name="管理"),
        Command("reset-password", login_name="admin"),
    ):
        with pytest.raises(InputError):
            run_maintenance(command, inputs=inputs, console=console)
    read.assert_not_called()
    assert not (inputs.home / "state").exists()


def test_create_admin_dispatch(tmp_path: Path) -> None:
    """验证契约：创建首管理员使用登录名、显示名、注入时刻和两次无回显读取；成功只记已有领域的一条操作日志。"""
    from sqlalchemy import select

    from rdp.accounts.models import AccountRow
    from rdp.audit.models import OperationLogRow
    from rdp.infra.config import load_config
    from rdp.infra.db.connection import create_database_engine, session_scope
    from rdp.infra.state import state_paths

    inputs = runtime_inputs(tmp_path)
    read = Mock(return_value="test-password-value")
    assert (
        run_maintenance(
            Command("create-admin", login_name="admin", display_name="管理"),
            inputs=inputs,
            console=Console(io.StringIO(), io.StringIO(), read),
        )
        == 0
    )
    assert read.call_count == 2
    engine = create_database_engine(
        state_paths(load_config(environ=inputs.environ, home=inputs.home).config, ()).database
    )
    try:
        with session_scope(engine, read_only=True) as session:
            assert session.scalars(select(AccountRow)).one().login_name == "admin"
            assert session.scalars(select(OperationLogRow)).one().actor_name == "运维"
    finally:
        engine.dispose()


def test_reset_password_sessions(tmp_path: Path) -> None:
    """验证契约：验收4：经命令重置后原有全部会话失效，角色和启停状态不变，下次登录必须改密码。"""
    from rdp.accounts.errors import AuthenticationError
    from rdp.accounts.types import Credentials
    from tests.accounts.account_api_support import api_case
    from tests.accounts.accounts_support import AUDIT_CONTEXT, EXAMPLE_SECRET, NOW

    inputs = runtime_inputs(tmp_path)
    with api_case(inputs.home / "state") as case:
        assert case.login().status_code == 200
        grant = case.service.login(
            Credentials("admin", EXAMPLE_SECRET), now=NOW, audit=AUDIT_CONTEXT
        )
        assert (
            run_maintenance(
                Command("reset-password", login_name="admin"), inputs=inputs, console=_console()
            )
            == 0
        )
        assert case.client.get("/api/auth/me").status_code == 401
        with pytest.raises(AuthenticationError):
            case.service.authenticate(grant.token, now=NOW, audit=AUDIT_CONTEXT)
        response = case.client.post(
            "/api/auth/login", json={"login_name": "admin", "password": "test-password-value"}
        )
        assert response.status_code == 200
        assert response.json()["must_change_password"] is True
        assert response.json()["role"] == "administrator"
        assert response.json()["status"] == "enabled"
        # 强制改密标记不再阻断已登录账号访问普通接口。
        assert case.client.get("/api/version").status_code == 200


def test_reset_password_audit(tmp_path: Path) -> None:
    """验证契约：验收4：重置成功恰好一条操作日志且操作人为“运维”，密码/哈希不得出现在日志或错误中。"""
    from sqlalchemy import select

    from rdp.audit.models import OperationLogRow
    from rdp.infra.db.connection import session_scope
    from tests.accounts.account_api_support import api_case

    inputs = runtime_inputs(tmp_path)
    with api_case(inputs.home / "state") as case:
        with session_scope(case.engine, read_only=True) as session:
            before = len(session.scalars(select(OperationLogRow)).all())
        console = _console()
        assert (
            run_maintenance(
                Command("reset-password", login_name="admin"), inputs=inputs, console=console
            )
            == 0
        )
        with session_scope(case.engine, read_only=True) as session:
            rows = session.scalars(select(OperationLogRow).order_by(OperationLogRow.log_id)).all()
            assert len(rows) == before + 1
            assert rows[-1].actor_id is None and rows[-1].actor_name == "运维"
            assert "test-password-value" not in str(rows[-1].details)
        assert (
            "test-password-value"
            not in cast(io.StringIO, console.stdout).getvalue()
            + cast(io.StringIO, console.stderr).getvalue()
        )


def test_account_input_failure(tmp_path: Path) -> None:
    """验证契约：两次密码不一致、账号不存在、已有管理员及无回显失败返回非0，不留下部分账号变更。"""
    inputs = runtime_inputs(tmp_path)
    console = Console(
        io.StringIO(),
        io.StringIO(),
        Mock(side_effect=["different-first-value", "different-second-value"]),
    )
    assert (
        run_cli(
            ["create-admin", "admin", "管理员"],
            inputs=inputs,
            console=console,
            web=Mock(),
            signals=lambda _: nullcontext(),
        )
        == 1
    )
    assert (
        run_maintenance(
            Command("create-admin", login_name="admin", display_name="管理员"),
            inputs=inputs,
            console=_console(),
        )
        == 0
    )
    for args in (["create-admin", "another", "管理"], ["reset-password", "missing"]):
        assert (
            run_cli(
                args, inputs=inputs, console=_console(), web=Mock(), signals=lambda _: nullcontext()
            )
            == 1
        )


def test_account_interrupt(tmp_path: Path) -> None:
    """验证契约：输入 EOF/Ctrl-C 返回130，事务尚未开始，不输出密码。"""
    inputs = runtime_inputs(tmp_path)
    for error in (EOFError(), KeyboardInterrupt()):
        console = Console(io.StringIO(), io.StringIO(), Mock(side_effect=error))
        assert (
            run_cli(
                ["create-admin", "admin", "管理"],
                inputs=inputs,
                console=console,
                web=Mock(),
                signals=lambda _: nullcontext(),
            )
            == 130
        )
        assert cast(io.StringIO, console.stdout).getvalue() == ""
    assert (
        run_maintenance(
            Command("create-admin", login_name="admin", display_name="管理"),
            inputs=inputs,
            console=_console(),
        )
        == 0
    )


def test_status_exit_codes(tmp_path: Path) -> None:
    """验证契约：status --active-jobs空闲0、活跃3；--worker-stopped未持锁0、持锁3；查询错误1，不能当成安全可升级。"""
    import fcntl

    from rdp.infra.config import load_config
    from rdp.infra.db.connection import create_database_engine, session_scope
    from rdp.infra.state import state_paths
    from rdp.jobs.types import JobState
    from tests.jobs.jobs_storage_support import job_row

    inputs = runtime_inputs(tmp_path)

    def run(option: str) -> int:
        return run_cli(
            ["status", option],
            inputs=inputs,
            console=_console(),
            web=Mock(),
            signals=lambda _: nullcontext(),
        )

    assert run("--active-jobs") == 0
    paths = state_paths(load_config(environ=inputs.environ, home=inputs.home).config, ())
    engine = create_database_engine(paths.database)
    try:
        with session_scope(engine) as session:
            session.add(job_row(JobState.RUNNING))
        assert run("--active-jobs") == 3
    finally:
        engine.dispose()
    assert run("--worker-stopped") == 0
    with paths.worker_lock.open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert run("--worker-stopped") == 3


def test_status_does_not_initialize(tmp_path: Path) -> None:
    """验证契约：status 和 --version 不建日志或状态目录、不创建空数据库、不调用维护命令。"""
    inputs = runtime_inputs(tmp_path, migrated=False)
    for option, code in (("--active-jobs", 1), ("--worker-stopped", 0)):
        assert (
            run_cli(
                ["status", option],
                inputs=inputs,
                console=_console(),
                web=Mock(),
                signals=lambda _: nullcontext(),
            )
            == code
        )
        assert not (inputs.home / "state").exists()


def test_status_port(tmp_path: Path) -> None:
    """验证契约：status --check-port 使用最终配置，空闲0、占用或检查失败非0，不连接数据库或调用 systemctl。"""
    import socket

    inputs = runtime_inputs(tmp_path, migrated=False)
    config = tmp_path / "config.toml"
    original = config.read_text()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.listen()
        config.write_text(original + f'[web]\nhost="127.0.0.1"\nport={port}\n')
        assert (
            run_cli(
                ["status", "--check-port"],
                inputs=inputs,
                console=_console(),
                web=Mock(),
                signals=lambda _: nullcontext(),
            )
            == 1
        )
    assert (
        run_cli(
            ["status", "--check-port"],
            inputs=inputs,
            console=_console(),
            web=Mock(),
            signals=lambda _: nullcontext(),
        )
        == 0
    )
    assert not (inputs.home / "state").exists()


def test_boundary_error_once(tmp_path: Path) -> None:
    """验证契约：配置/装配/维护失败仅在命令边界报告一次，诊断保留对象、实际、后果和下一步。"""
    inputs = runtime_inputs(tmp_path, migrated=False)
    (tmp_path / "config.toml").write_text("unknown=1")
    console = _console()
    assert (
        run_cli(
            ["web"], inputs=inputs, console=console, web=Mock(), signals=lambda _: nullcontext()
        )
        == 1
    )
    assert cast(io.StringIO, console.stderr).getvalue().count("运维命令失败") == 1
    assert "unknown" in cast(io.StringIO, console.stderr).getvalue()
    assert not (inputs.home / "state").exists()


def test_web_adapter(tmp_path: Path) -> None:
    """包入口把同一资源传给Web生命周期，运行器返回后释放引擎；--api-only 支持无前端构建产物启动。"""
    import shutil

    from fastapi import FastAPI
    from httpx import Client

    from rdp.api.production import UvicornRunner
    from rdp.ops.runtime import prepare_service
    from tests.support.http_client import TestClient

    inputs = runtime_inputs(tmp_path)
    runtime = prepare_service("web", no_stderr=True, inputs=inputs)
    runner = Mock()
    assert entry.run_web(runtime, inputs=inputs, runner=runner) == 0
    assert runner.call_args.args[0].state.database_engine is runtime.engine

    # 删除前端构建产物后，默认模式失败退出 1，而 --api-only 模式正常装配纯 API 应用并返回 0。
    shutil.rmtree(inputs.layout.web_dist)
    runtime_missing_dist = prepare_service("web", no_stderr=True, inputs=inputs)
    assert entry.run_web(runtime_missing_dist, inputs=inputs, runner=Mock()) == 1

    observed: list[int] = []

    def check_api_only(app: FastAPI, **_options: object) -> None:
        with TestClient(app) as client:
            observed.append(cast(Client, client).get("/api/health").status_code)
            observed.append(cast(Client, client).get("/").status_code)

    assert (
        run_cli(
            ["web", "--api-only", "--no-stderr"],
            inputs=inputs,
            console=_console(),
            web=lambda svc, *, api_only=False: entry.run_web(
                svc,
                inputs=inputs,
                runner=cast(UvicornRunner, check_api_only),
                api_only=api_only,
            ),
            signals=lambda _: nullcontext(),
        )
        == 0
    )
    assert observed == [200, 404]


def test_status_human_readable_summary(tmp_path: Path) -> None:
    """验证契约：无参 rdp status 只读输出版本、配置、迁移、端口、心跳、活跃作业、日志路径与最近3条报错，返回0。"""
    import socket
    from datetime import timedelta

    from rdp.infra.config import load_config
    from rdp.infra.db.connection import create_database_engine, session_scope
    from rdp.infra.db.models import ErrorReportRow
    from rdp.infra.state import state_paths
    from rdp.jobs.records import save_heartbeat
    from rdp.jobs.types import JobState, WorkerHeartbeat
    from tests.jobs.jobs_storage_support import job_row
    from tests.ops.ops_support import NOW

    # 未初始化环境：不建目录或数据库，输出可读摘要并返回 0。
    uninitialized = runtime_inputs(tmp_path / "empty", migrated=False)
    empty_console = _console()
    assert (
        run_cli(
            ["status"],
            inputs=uninitialized,
            console=empty_console,
            web=Mock(),
            signals=lambda _: nullcontext(),
        )
        == 0
    )
    empty_out = cast(io.StringIO, empty_console.stdout).getvalue()
    assert "平台版本：0.1.0 (aaaaaaa)" in empty_out
    assert "未创建" in empty_out
    assert "最近报错：无" in empty_out
    assert not (uninitialized.home / "state").exists()

    # 已迁移环境：写入在线心跳、2 个活跃作业、4 条报错记录，并监听配置端口。
    ready = runtime_inputs(tmp_path / "ready", migrated=True)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
        listener.listen()
        cfg_file = tmp_path / "ready/config.toml"
        cfg_file.write_text(cfg_file.read_text() + f'[web]\nhost = "127.0.0.1"\nport = {port}\n')
        paths = state_paths(load_config(environ=ready.environ, home=ready.home).config, ())
        engine = create_database_engine(paths.database)
        try:
            with session_scope(engine) as session:
                save_heartbeat(
                    session,
                    WorkerHeartbeat(
                        "123e4567e89b42d3a456426614174000",
                        4321,
                        NOW - timedelta(seconds=10),
                        NOW,
                    ),
                )
                session.add(job_row(JobState.RUNNING, job_id=11))
                session.add(job_row(JobState.CANCELLING, job_id=12))
                session.add(job_row(JobState.COMPLETED, job_id=13))
                for idx in range(1, 5):
                    session.add(
                        ErrorReportRow(
                            error_id=f"123e4567e89b42d3a45642661417400{idx}",
                            occurred_at=NOW + timedelta(seconds=idx),
                            category="defect",
                            summary=f"错误摘要-{idx}",
                            report=f"traceback-{idx}",
                            source_kind="request",
                        )
                    )
        finally:
            engine.dispose()

        ready_console = _console()
        assert (
            run_cli(
                ["status"],
                inputs=ready,
                console=ready_console,
                web=Mock(),
                signals=lambda _: nullcontext(),
            )
            == 0
        )
        out = cast(io.StringIO, ready_console.stdout).getvalue()
        assert "平台版本：0.1.0 (aaaaaaa)" in out
        assert str(cfg_file) in out
        assert "0026_single_root_datasets" in out and "已最新" in out
        assert f"127.0.0.1:{port}（可达" in out
        assert "在线" in out and "PID 4321" in out
        assert "活跃作业数：2" in out
        assert str(paths.logs) in out
        # 只保留最近 3 条（4, 3, 2），最早的第 1 条不展示
        for idx in (4, 3, 2):
            assert f"123e4567e89b42d3a45642661417400{idx}" in out
        assert "123e4567e89b42d3a456426614174001" not in out


def test_command_help_descriptions() -> None:
    """总帮助和各子命令帮助均说明用途，status明确区分正常、阻止维护和检查失败退出码。"""
    descriptions = {
        "web": "启动 Web 服务",
        "worker": "启动后台作业 worker",
        "migrate": "升级数据库到当前版本",
        "create-admin": "创建首个管理员",
        "reset-password": "重置账号密码并撤销旧会话",
        "status": "只读检查作业、worker 锁或监听端口",
    }
    console = _console()
    with pytest.raises(SystemExit) as caught:
        parse_command(["--help"], console=console)
    assert caught.value.code == 0
    overview = cast(io.StringIO, console.stdout).getvalue()
    for command, description in descriptions.items():
        assert command in overview and description in overview
        console = _console()
        with pytest.raises(SystemExit) as caught:
            parse_command([command, "--help"], console=console)
        assert caught.value.code == 0
        assert description in cast(io.StringIO, console.stdout).getvalue()
    status = cast(io.StringIO, console.stdout).getvalue()
    for fragment in (
        "0：无活跃作业",
        "3：有活跃作业",
        "运行中",
        "正在取消",
        "0：锁未被持有",
        "3：锁被占用",
        "0：端口可用",
        "1：占用或检查失败",
        "1：检查失败",
        "2：参数错误",
    ):
        assert fragment in status


def test_drain_cli_parse_and_execution(tmp_path: Path) -> None:
    """验证契约：rdp drain 写/清 worker.drain；--wait 锁空闲返回 0、持锁超时返回 3；非法参数返回 2。"""
    from rdp.infra.config import load_config
    from rdp.infra.state import state_paths
    from rdp.jobs.worker import worker_lock

    for bad in (
        ["drain", "--clear", "--wait"],
        ["drain", "--timeout", "1"],
        ["drain", "--wait", "--timeout", "0"],
    ):
        with pytest.raises(SystemExit) as caught:
            parse_command(bad, console=_console())
        assert caught.value.code == 2

    inputs = runtime_inputs(tmp_path)
    config = load_config(environ=inputs.environ, home=inputs.home).config
    paths = state_paths(config, ())
    console = _console()
    assert (
        run_cli(
            ["drain"], inputs=inputs, console=console, web=Mock(), signals=lambda _: nullcontext()
        )
        == 0
    )
    assert paths.worker_drain.is_file()

    assert (
        run_cli(
            ["drain", "--clear"],
            inputs=inputs,
            console=_console(),
            web=Mock(),
            signals=lambda _: nullcontext(),
        )
        == 0
    )
    assert not paths.worker_drain.exists()

    # worker 未运行（锁空闲）且无活跃作业时，drain --wait 立即返回 0。
    assert (
        run_cli(
            ["drain", "--wait", "--timeout", "1"],
            inputs=inputs,
            console=_console(),
            web=Mock(),
            signals=lambda _: nullcontext(),
        )
        == 0
    )
    assert paths.worker_drain.is_file()

    # worker 持续持锁时，drain --wait 超时返回 3。
    lock = worker_lock(paths)
    try:
        err_console = _console()
        code = run_cli(
            ["drain", "--wait", "--timeout", "0.05"],
            inputs=inputs,
            console=err_console,
            web=Mock(),
            signals=lambda _: nullcontext(),
        )
        assert code == 3
        assert "超时" in cast(io.StringIO, err_console.stderr).getvalue()
    finally:
        lock.finish(())


def test_inspect_lerobot_cli_consistency_and_exit_codes(tmp_path: Path) -> None:
    """验证契约（C5 回归 5）：rdp inspect-lerobot 直读本地目录无需数据库，与平台作业产出一致结论，fail/incomplete 退非零。"""
    import json

    from sqlalchemy import select

    from rdp.infra.db.connection import session_scope
    from rdp.jobs.model_registry import DATASET_ARCH_CHECK_TYPE
    from rdp.models import (
        CreateArchitectureInput,
        DatasetArchitectureCheckRow,
        WriteContext,
        create_architecture,
    )
    from rdp.models.templates import lingbot_vla_v2_spec
    from tests.models.test_model_jobs import (
        ADMIN,
        AUDIT,
        T1,
        build_lerobot_v2,
        insert_indexed_ds,
        run_model_job,
        setup_worker_env,
    )

    # 1. 参数解析与非法参数返回 2。
    help_console = _console()
    with pytest.raises(SystemExit) as caught_help:
        parse_command(["inspect-lerobot", "--help"], console=help_console)
    assert caught_help.value.code == 0
    assert "inspect-lerobot" in cast(io.StringIO, help_console.stdout).getvalue()

    for bad_args in (
        ["inspect-lerobot"],
        ["inspect-lerobot", "--deep", "--quick", str(tmp_path)],
    ):
        with pytest.raises(SystemExit) as caught_bad:
            parse_command(bad_args, console=_console())
        assert caught_bad.value.code == 2

    parsed_default = parse_command(["inspect-lerobot", str(tmp_path)], console=_console())
    assert parsed_default.name == "inspect-lerobot"
    assert parsed_default.inspect_deep is True
    assert parsed_default.inspect_arch == "lingbot_vla_v2"
    parsed_quick = parse_command(
        ["inspect-lerobot", "--quick", "--arch", "lerobot_0_5", str(tmp_path)], console=_console()
    )
    assert parsed_quick.inspect_deep is False
    assert parsed_quick.inspect_arch == "lerobot_0_5"

    engine, paths, clock, model_deps, root_dirs = setup_worker_env(tmp_path / "platform_job")
    try:
        inputs = runtime_inputs(tmp_path / "no_db_env", migrated=False)
        (inputs.home / "nav").symlink_to(model_deps.nav_root, target_is_directory=True)
        ds_job_dir = build_lerobot_v2(
            root_dirs["ds_root_1"] / "cli job parity", codebase_version="v2.0", nan_frame=True
        )
        with session_scope(engine) as session:
            arch = create_architecture(
                session,
                CreateArchitectureInput(
                    slug="lingbot_vla_v2",
                    name="LingBot-VLA v2",
                    check_spec=lingbot_vla_v2_spec(),
                ),
                ctx=WriteContext(actor=ADMIN, now=T1, audit=AUDIT),
            )
        insert_indexed_ds(
            engine,
            dataset_id="ds-parity",
            name="CLI Parity DS",
            data_signature="sig-parity",
            sources=(("src-1", "ds_root_1", ds_job_dir),),
        )
        run_model_job(
            engine,
            paths,
            clock,
            model_deps,
            type_name=DATASET_ARCH_CHECK_TYPE,
            parameters={"arch_id": arch.arch_id, "dataset_ids": ["ds-parity"], "deep": True},
        )
        with session_scope(engine, read_only=True) as session:
            row = session.scalar(
                select(DatasetArchitectureCheckRow).where(
                    DatasetArchitectureCheckRow.dataset_id == "ds-parity"
                )
            )
            assert row is not None and row.auto_report_json is not None
            job_subset = cast(list[dict[str, object]], row.auto_report_json["subsets"])[0]
        report_file = tmp_path / "check.json"
        cli_parity_console = _console()
        assert (
            run_cli(
                ["inspect-lerobot", "--deep", str(ds_job_dir), "--report", str(report_file)],
                inputs=inputs,
                console=cli_parity_console,
                web=Mock(),
                signals=lambda _: nullcontext(),
            )
            == 0
        )
        cli_parity = json.loads(cast(io.StringIO, cli_parity_console.stdout).getvalue())
        assert json.loads(report_file.read_text()) == cli_parity
        assert job_subset["verdict"] == cli_parity["verdict"] == "pass"
        assert job_subset["coverage"] == cli_parity["coverage"] == "full"
        assert len(cli_parity["l1_checks"]) == 11
        frame_counts = cli_parity["l1_checks"][2]["evidence"]["video_frames"]
        assert frame_counts["declared_frames"] == frame_counts["decoded_frames"] == 36
        assert frame_counts["compared_streams"] == 9
        assert job_subset["l1_checks"] == cli_parity["l1_checks"]
        assert not (inputs.home / "state").exists()
        # 在同一份数据中添加残留，复检和 CLI 都要实际重跑并返回新的失败证据。
        (ds_job_dir / "after.part").write_bytes(b"x")
        failed = _console()
        failed_file = tmp_path / "failed.json"
        assert (
            run_cli(
                [
                    "inspect-lerobot",
                    "--quick",
                    "--arch",
                    "custom",
                    str(ds_job_dir),
                    "--report",
                    str(failed_file),
                ],
                inputs=inputs,
                console=failed,
                web=Mock(),
                signals=lambda _: nullcontext(),
            )
            == 2
        )
        current = json.loads(cast(io.StringIO, failed.stdout).getvalue())
        assert json.loads(failed_file.read_text()) == current
        assert current["verdict"] == "fail" and current["deep"] is True
        assert "after.part" in current["l1_checks"][1]["detail"]
        run_model_job(
            engine,
            paths,
            clock,
            model_deps,
            type_name=DATASET_ARCH_CHECK_TYPE,
            parameters={"arch_id": arch.arch_id, "dataset_ids": ["ds-parity"]},
        )
        with session_scope(engine, read_only=True) as session:
            row = session.scalar(select(DatasetArchitectureCheckRow))
            assert row and row.auto_verdict == "fail" and row.auto_report_json
            assert (
                cast(list[dict[str, object]], row.auto_report_json["subsets"])[0]["l1_checks"]
                == current["l1_checks"]
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize("inside", [True, False])
def test_inspect_report_is_new_and_outside_input(tmp_path: Path, inside: bool) -> None:
    """报告不能回写输入数据集，也不能覆盖已保存的文件。"""
    from tests.jobs.validator_support import install_validator
    from tests.models.test_model_jobs import build_lerobot_v2

    inputs = runtime_inputs(tmp_path / "runtime", migrated=False)
    install_validator(inputs.home / "nav")
    root = build_lerobot_v2(tmp_path / "data")
    path = (root if inside else tmp_path) / "report.json"
    if not inside:
        path.write_text("previous")
    console = _console()
    code = run_cli(
        ["inspect-lerobot", str(root), "--report", str(path)],
        inputs=inputs,
        console=console,
        web=Mock(),
        signals=lambda _: nullcontext(),
    )
    assert code != 0 and not cast(io.StringIO, console.stdout).getvalue()
    if inside:
        assert not path.exists()
    else:
        assert path.read_text() == "previous"


@pytest.mark.parametrize(
    "scenario",
    [
        "missing",
        "crash",
        "empty",
        "invalid",
        "incomplete",
        "wrong_path",
        "duplicate",
        "conflict",
        "incomplete_item",
        "unknown_verdict",
        "failed_report",
    ],
)
def test_inspect_tool_report_contract(tmp_path: Path, scenario: str) -> None:
    """无效报告或执行异常返回 1，工具明确判定的数据失败保留原始计数并返回 2。"""
    import json

    from tests.jobs.validator_support import install_validator

    inputs = runtime_inputs(tmp_path / "runtime", migrated=False)
    target = tmp_path / "data"
    target.mkdir()
    if scenario != "missing":
        tool = install_validator(inputs.home / "nav") / "工具/lerobot_validator"
        entry = tool / "bin/lerobot_validator"
        checks = [
            dict(number=n, code=str(n), status="pass", title="测试", detail="通过", evidence={})
            for n in range(1, 12)
        ]
        payload = dict(
            schema_version=1,
            directory=str(target),
            deep=True,
            coverage="full",
            verdict="pass",
            shallow={},
            l1_checks=checks,
            l1_fail_count=0,
            incomplete_count=0,
            counts={},
        )
        if scenario == "incomplete":
            payload["coverage"] = "incomplete"
        if scenario == "incomplete_item":
            checks[0]["status"] = "incomplete"
        if scenario == "unknown_verdict":
            payload["verdict"] = "incomplete"
        if scenario == "wrong_path":
            payload["directory"] = "/different"
        if scenario == "duplicate":
            checks[-1]["number"] = 1
        if scenario == "conflict":
            checks[0]["status"] = "fail"
        if scenario == "failed_report":
            # 失败计数由工具提供。平台不按明细重算，也不将失败改判为执行错误。
            checks[2]["status"] = "fail"
            checks[10]["status"] = "incomplete"
            payload.update(
                verdict="fail", coverage="incomplete", l1_fail_count=3, incomplete_count=1
            )
        raw = "{" if scenario == "invalid" else json.dumps(payload)
        body = f"from pathlib import Path\nimport sys\nPath(sys.argv[-1]).write_text({raw!r})"
        if scenario == "crash":
            body += "\nsys.exit(7)"
        if scenario == "empty":
            body = "pass"
        entry.write_text(f"#!{sys.executable}\n{body}\n")
    console = _console()
    code = run_cli(
        ["inspect-lerobot", str(target)],
        inputs=inputs,
        console=console,
        web=Mock(),
        signals=lambda _: nullcontext(),
    )
    stdout = cast(io.StringIO, console.stdout).getvalue()
    if scenario == "failed_report":
        assert code == 2
        report = json.loads(stdout)
        assert report["verdict"] == "fail" and report["coverage"] == "incomplete"
        assert report["l1_fail_count"] == 3 and report["l1_checks"][10]["status"] == "incomplete"
    else:
        assert code == 1 and not stdout
        assert "lerobot_validator" in cast(io.StringIO, console.stderr).getvalue()

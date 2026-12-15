"""argparse 运维命令边界（11 M3），不实现账号、迁移或作业业务，也不依赖 Web 入口。

参数解析复用标准库；生产 Web 回调由 rdp.cli 注入，保持 api 与 ops 的依赖隔离。
密码只经已有 accounts 交互函数读取，不支持命令行密码或环境变量密码。
"""

import argparse
import inspect
import json
import logging
import socket
import sqlite3
import sys
import time
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Event
from typing import Literal, TextIO, cast, override

from alembic.script import ScriptDirectory

from rdp.accounts.security import PasswordCodec
from rdp.accounts.service import AccountService
from rdp.infra.config import LoadedConfig, WebConfig, load_config
from rdp.infra.db.connection import BUSY_TIMEOUT_MS, create_database_engine
from rdp.infra.db.migration import check_database_version, migrate, migration_config
from rdp.infra.diagnostics import (
    ConflictError,
    DefectError,
    ExternalError,
    InputError,
    render_diagnostic,
)
from rdp.infra.state import StatePaths, initialize_state, state_paths
from rdp.infra.timeutil import ensure_utc
from rdp.infra.version import read_platform_version
from rdp.jobs._storage import heartbeat_is_online
from rdp.jobs.lerobot_validator import ValidatorRun, validate_rate_tol
from rdp.jobs.navwrite.single_root_migration import migrate_nav
from rdp.jobs.navwrite.snapshot import restore_nav_snapshot
from rdp.jobs.types import WorkerHeartbeat
from rdp.jobs.worker import worker_lock
from rdp.ops.accounts import create_first_admin, reset_account_password
from rdp.ops.lichtblick import install_lichtblick
from rdp.ops.lifecycle import start_worker
from rdp.ops.rebuild import rebuild_index
from rdp.ops.runtime import RuntimeInputs, ServiceRuntime, prepare_service
from rdp.ops.status import check_web_port, check_worker_stopped, has_active_jobs
from rdp.ops.viz_relay import install_viz_relay_wheel

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Command:
    """解析后的运维动作；不持有原始密码或 argparse Namespace。

    Attributes:
        name: web、worker、migrate、create-admin、reset-password、status、drain、rebuild-index、restore-nav、install-lichtblick、install-viz-relay-wheel 或 version。
        no_stderr: 只适用于 web/worker；其他命令必须为 False。
        login_name: 账号命令的登录名；其他命令为 None，领域函数负责账号字段校验。
        display_name: create-admin 的显示名，其他命令为 None。
        package: 离线安装命令的本地 tar.gz 或 whl 路径；其他命令为 None。
        status_check: status 可选 active-jobs、port 或 worker-stopped；省略时输出可读诊断摘要。
        drain_clear: drain 是否清除排空标记；其他命令为 False。
        drain_wait: drain 是否阻塞等待运行中作业结束且 worker 释放锁；其他命令为 False。
        drain_timeout: drain --wait 的最长等待秒数；None 表示不限时长。
        api_only: 仅适用于 web，True 时不挂载前端构建产物而直接提供纯 API 服务。
        snapshot: restore-nav 的导航快照 .tar.gz 路径；其他命令为 None。
        inspect_dir: inspect-lerobot 目标本地数据集目录；其他命令为 None。
        inspect_rate_tol: inspect-lerobot 必填时间步长与视频帧率偏差容限；其他命令为 None。
    """

    name: Literal[
        "web",
        "worker",
        "migrate",
        "create-admin",
        "reset-password",
        "status",
        "drain",
        "version",
        "rebuild-index",
        "migrate-nav",
        "restore-nav",
        "install-lichtblick",
        "install-viz-relay-wheel",
        "inspect-lerobot",
    ]
    no_stderr: bool = False
    login_name: str | None = None
    display_name: str | None = None
    status_check: Literal["active-jobs", "port", "worker-stopped"] | None = None
    package: str | None = None
    drain_clear: bool = False
    drain_wait: bool = False
    drain_timeout: float | None = None
    api_only: bool = False
    snapshot: str | None = None
    inspect_dir: str | None = None
    inspect_rate_tol: float | None = None
    inspect_deep: bool = True
    inspect_arch: str = "lingbot_vla_v2"
    ffprobe_bin: str | None = None
    inspect_report: Path | None = None


@dataclass(frozen=True)
class Console:
    """终端输入输出依赖；测试使用内存流和密码替身。

    Attributes:
        stdout: 帮助、版本及成功摘要流，不输出密码。
        stderr: 参数错误和运维失败诊断流；--no-stderr 禁止服务运行日志写入此流。
        read_password: 无回显密码读取函数，接收中文提示；生产复用 getpass。
    """

    stdout: TextIO
    stderr: TextIO
    read_password: Callable[[str], str]


def parse_command(argv: Sequence[str], *, console: Console) -> Command:
    """用 argparse 解析最小运维命令，不触发运行环境初始化。

    Args:
        argv: 不含可执行文件名的字符串序列，可为空；不接受密码参数。
        console: 帮助和参数诊断的输出流，此函数不读密码。

    Returns:
        Command；create-admin 接收 <登录名> <显示名>，reset-password 接收 <登录名>。
        web/worker 允许 --no-stderr；status 必须且只能选
        --active-jobs、--check-port 或 --worker-stopped 中一个。
        install-lichtblick 接收本地 tar.gz 路径；install-viz-relay-wheel 接收本地 whl。
        顶层 --version 产生 version 动作，各子命令均支持 --help。

    Raises:
        SystemExit: --help 输出后 code=0；缺命令、未知选项、缺位置参数或互斥冲突 code=2。
        OSError: 输出帮助或参数诊断失败。

    Side Effects:
        仅向 console 输出帮助或参数错误；不读配置、数据库、版本文件，不创建目录。

    Time Semantics:
        同步解析，无时钟、交互等待或重试。
    """
    parser = _parser(console)
    arguments = parser.parse_args(argv)
    if arguments.version:
        if arguments.command is not None:
            parser.error("--version 不与子命令合用")
        return Command("version")
    if arguments.command is None:
        parser.error("必须指定子命令")
    drain_timeout = getattr(arguments, "drain_timeout", None)
    drain_wait = getattr(arguments, "drain_wait", False)
    if drain_timeout is not None:
        if not drain_wait:
            parser.error("--timeout 必须配合 --wait 使用")
        if drain_timeout <= 0:
            parser.error("--timeout 必须大于 0")
    raw_inspect_deep = getattr(arguments, "inspect_deep", None)
    inspect_rate_tol = getattr(arguments, "inspect_rate_tol", None)
    if arguments.command == "inspect-lerobot":
        if inspect_rate_tol is None:
            parser.error("必须指定 --rate-tol")
        try:
            inspect_rate_tol = validate_rate_tol(inspect_rate_tol)
        except ValueError as error:
            parser.error(f"--rate-tol 无效：{error}")
    return Command(
        arguments.command,
        getattr(arguments, "no_stderr", False),
        getattr(arguments, "login_name", None),
        getattr(arguments, "display_name", None),
        getattr(arguments, "status_check", None),
        getattr(arguments, "package", None),
        getattr(arguments, "drain_clear", False),
        drain_wait,
        drain_timeout,
        getattr(arguments, "api_only", False),
        getattr(arguments, "snapshot", None),
        getattr(arguments, "inspect_dir", None),
        inspect_rate_tol,
        True if raw_inspect_deep is None else bool(raw_inspect_deep),
        getattr(arguments, "inspect_arch", "lingbot_vla_v2"),
        getattr(arguments, "ffprobe_bin", None),
        getattr(arguments, "inspect_report", None),
    )


def run_cli(
    argv: Sequence[str],
    *,
    inputs: RuntimeInputs,
    console: Console,
    web: Callable[[ServiceRuntime], int],
    signals: Callable[[Event], AbstractContextManager[None]],
) -> int:
    """分派运维命令并把边界失败映射为可供进程使用的退出码。

    Args:
        argv: 不含程序名的参数；解析规则以 parse_command 为准。
        inputs: 显式环境、home、时钟和部署布局，测试不得使用真实默认目录。
        console: 输出和密码输入；账号命令复用 create_first_admin/reset_account_password。
        web: Web 生命周期回调，接收 prepare_service 的资源，负责等待报错线程并释放引擎。
        signals: worker 停止事件的信号上下文，生产为 stop_signals；测试传无全局副作用替身。

    Returns:
        帮助、版本、维护成功、空闲状态为 0；参数错误为 2；运行失败为 1；
        status --active-jobs 检出 running/cancelling 或 --worker-stopped 检出持锁为 3；
        worker 原样返回 WorkerExit.code。
        web 返回回调退出码；交互 EOF 或 Ctrl-C 返回 130。

    Raises:
        BaseException: 除 SystemExit、KeyboardInterrupt 和 Exception 外的进程级终止原样传播。

    Side Effects:
        version 只读取版本事实并输出一行；status 走只读检查，不初始化目录或日志、不迁移。
        服务走 prepare_service；worker 传 StorageAccessChecker、版本和完整 WorkerScheduling，
        Web 必须传入真实引擎。启动失败只在此边界记录一次诊断，版本闸门明确提示 rdp migrate。
        账号命令读取两次密码再调用现有领域事务；本层不另补成功操作日志。
        离线安装命令只校验本地包并写状态目录，不联网、不初始化数据库。
        rebuild-index同步独占worker锁清空并重建索引，成功日志与发布同事务；不统计大小。
        --no-stderr 下已配置日志的服务失败只进文件；日志初始化之前失败仍可输出终端诊断。
        不吞 worker 非零码，不在同进程重启；lock_retained=True 时不 dispose 仍被线程使用的引擎。

    Time Semantics:
        帮助先于配置读取；服务持续到停止，worker 停止预算沿用 WORKER_STOP_TIMEOUT_S。
        维护命令的事务/密码等待分别沿用 migrate 与 accounts 的契约，无额外重试。
    """
    previous_handlers = logging.getLogger().handlers
    try:
        command = parse_command(argv, console=console)
        if command.name == "version":
            console.stdout.write(
                read_platform_version(inputs.layout, package_version=inputs.package_version) + "\n"
            )
            return 0
        if command.name == "inspect-lerobot":
            return _inspect_lerobot(command, inputs, console=console)
        if command.name in ("web", "worker"):
            runtime = prepare_service(command.name, no_stderr=command.no_stderr, inputs=inputs)
            if command.name == "web":
                if "api_only" in inspect.signature(web).parameters:
                    return cast(Callable[..., int], web)(runtime, api_only=command.api_only)
                return web(runtime)
            return start_worker(runtime, inputs=inputs, signals=signals)
        if command.name == "status":
            return _status(command, inputs, console=console)
        return _run_local_command(command, inputs=inputs, console=console)
    except SystemExit as error:
        return error.code if isinstance(error.code, int) else 1
    except (EOFError, KeyboardInterrupt):
        return 130
    except Exception as error:
        message = _failure_text(error)
        if logging.getLogger().handlers is not previous_handlers:
            logger.error("运维命令失败：%s", message)
        else:
            console.stderr.write("运维命令失败：" + message + "\n")
        return 1


def _run_local_command(command: Command, *, inputs: RuntimeInputs, console: Console) -> int:
    """分派有限的本地维护动作；网页安装与排空不需要数据库初始化或 worker。"""
    if command.name == "drain":
        return _drain(command, inputs=inputs, console=console)
    if command.name == "rebuild-index":
        return rebuild_index(inputs, stdout=console.stdout)
    if command.name == "migrate-nav":
        config = load_config(environ=inputs.environ, home=inputs.home).config
        paths = state_paths(config, ())
        initialize_state(paths)
        result = migrate_nav(config.nav_root, paths, now=inputs.clock.now())
        console.stdout.write(
            f"备份包：{result.backup or '无变化，无需备份'}\n迁移数据集 {result.moved} 套，规整标签 {result.normalized} 处，清理旧格式目录 {result.removed} 个。\n"
        )
        for path in result.skipped:
            console.stdout.write(f"文件无法解析，已保留原件，请检查 {path}\n")
        return 0
    if command.name == "restore-nav":
        return _restore_nav(command, inputs=inputs, console=console)
    if command.name in ("install-lichtblick", "install-viz-relay-wheel"):
        if command.package is None:
            raise DefectError
        config = load_config(environ=inputs.environ, home=inputs.home).config
        installer = (
            install_lichtblick if command.name == "install-lichtblick" else install_viz_relay_wheel
        )
        installed = installer(Path(command.package), state_dir=config.state_dir)
        label = "Lichtblick" if command.name == "install-lichtblick" else "预览 wheel"
        console.stdout.write(f"{label} 安装完成：{installed}\n")
        return 0
    return run_maintenance(command, inputs=inputs, console=console)


def run_maintenance(command: Command, *, inputs: RuntimeInputs, console: Console) -> int:
    """执行迁移或本地账号恢复，并管理本次使用的数据库资源。

    Args:
        command: 仅 migrate、create-admin、reset-password，账号参数必须完整。
        inputs: 配置和时钟依赖；不要求前端已构建，不探测 GPU 或装配调度。
        console: 成功摘要和无回显输入；不接受明文密码参数。

    Returns:
        成功为 0；失败向外传播，由 run_cli 统一转换退出码。

    Raises:
        InputError: 数据库或账号数据非法、账号不存在；账号命令要求版本匹配。
        ConflictError: 首管理员已存在、迁移锁/业务写锁冲突。
        ExternalError: 数据库、哈希资源或终端 I/O 失败。
        DefectError: command 非维护命令、必填上下文缺失或注入时钟无效。
        ValueError: 配置或状态布局校验失败。
        OSError: 配置、状态目录、迁移备份或输出流访问失败。
        EOFError: 密码输入结束；沿用现有无部分账号写入的保证。
        KeyboardInterrupt: 操作者取消密码输入或迁移，传播给 run_cli。

    Side Effects:
        migrate 初始化状态目录并调用现有迁移入口，保留它的备份和失败回滚语义。
        账号命令先检查版本再构造 AccountService；成功日志与账号修改仍由领域原子提交。
        finally 释放本次引擎；不启动服务、不改 systemd、不自动迁移账号命令的数据库。

    Time Semantics:
        migrate 要求操作者已停止 Web 和 worker；入口不会强制停止别的进程。
        UTC 时刻每次维护动作取一次；密码交互不持事务，锁和备份预算复用已有入口。
    """
    if command.name not in ("migrate", "create-admin", "reset-password"):
        raise DefectError
    try:
        now = ensure_utc(inputs.clock.now())
    except Exception as error:
        raise DefectError from error
    config = load_config(environ=inputs.environ, home=inputs.home).config
    paths = state_paths(config, ())
    if command.name == "migrate":
        initialize_state(paths)
        result = migrate(paths, now=now)
        console.stdout.write(
            f"数据库版本：{result.current_revision}；备份：{result.backup or '无'}\n"
        )
        return 0
    check_database_version(paths.database)
    if command.login_name is None or (
        command.name == "create-admin" and command.display_name is None
    ):
        raise DefectError
    engine = create_database_engine(paths.database)
    try:
        service = AccountService(engine, PasswordCodec())
        if command.name == "create-admin" and command.display_name is not None:
            account = create_first_admin(
                service,
                command.login_name,
                command.display_name,
                now=now,
                read_password=console.read_password,
            )
        else:
            account = reset_account_password(
                service, command.login_name, now=now, read_password=console.read_password
            )
        console.stdout.write(f"账号操作成功：{account.login_name}\n")
        return 0
    finally:
        engine.dispose()


class _Parser(argparse.ArgumentParser):
    """保留argparse标准帮助与退出码，只把输出路由到显式终端流。"""

    console: Console

    @override
    def _print_message(self, message: str, file: object = None) -> None:
        """帮助走stdout，参数错误走stderr，不替换进程全局标准流。"""
        if message:
            target = self.console.stderr if file is sys.stderr else self.console.stdout
            target.write(message)


def _add_inspect_lerobot_arguments(child: _Parser) -> None:
    """声明 inspect-lerobot 本地路径直检参数（每个目录统一执行 12 项）。"""
    child.epilog = (
        "输出结构化 JSON；通过返回 0，存在告警或参数错误返回 2，工具执行或报告异常返回 1。"
        "直接只读本地目录，无需登记数据集或连接数据库。"
    )
    child.add_argument("inspect_dir", metavar="dir", help="本地 LeRobot 数据集目录路径")
    child.add_argument(
        "--rate-tol",
        dest="inspect_rate_tol",
        type=float,
        required=True,
        metavar="TOL",
        help="时间步长与视频帧率相对 1/fps 的允许偏差比例（必填，[0, 1) 内有限非负浮点数，例如 0.001）",
    )
    child.add_argument(
        "--report",
        dest="inspect_report",
        type=Path,
        metavar="FILE",
        help="另存本次 12 项校验 JSON，路径须在数据集外且文件尚不存在",
    )
    mode_group = child.add_mutually_exclusive_group(required=False)
    mode_group.add_argument(
        "--deep",
        dest="inspect_deep",
        action="store_true",
        default=None,
        help="执行全量深度静态检查（默认）",
    )
    mode_group.add_argument(
        "--quick",
        dest="inspect_deep",
        action="store_false",
        help="兼容旧命令，单个目录仍完整执行 12 项",
    )
    child.add_argument(
        "--arch",
        dest="inspect_arch",
        default="lingbot_vla_v2",
        help="仅作为报告标签，不影响校验内容",
    )
    child.add_argument(
        "--ffprobe-bin",
        dest="ffprobe_bin",
        default=None,
        help="兼容旧命令，独立工具使用 PyAV，此参数不再生效",
    )


def _parser(console: Console) -> _Parser:
    """在一处声明运维参数，不允许缩写、不接受密码字段。"""
    parser = _Parser(prog="rdp", description="机器人数据平台运维入口", allow_abbrev=False)
    parser.console = console
    parser.add_argument("--version", action="store_true", help="显示包版本与构建提交")
    subcommands = parser.add_subparsers(dest="command", parser_class=_Parser)
    descriptions = {
        "web": "启动 Web 服务",
        "worker": "启动后台作业 worker",
        "migrate": "升级数据库到当前版本",
        "create-admin": "创建首个管理员",
        "reset-password": "重置账号密码并撤销旧会话",
        "status": "只读检查作业、worker 锁或监听端口",
        "drain": "通知 worker 完成当前运行中作业后停止领取新作业并退出",
        "rebuild-index": "停止 worker 后清空并重建数据集索引",
        "migrate-nav": "停止 worker 后备份并合并数据集目录、规整分类标签",
        "restore-nav": "停止 worker 后从轻量快照恢复导航层",
        "install-lichtblick": "从本地 tar.gz 校验并安装 Lichtblick 网页",
        "install-viz-relay-wheel": "从本地 whl 校验并存放机器人预览依赖",
        "inspect-lerobot": "只读直检本地 LeRobot 数据集目录（默认深度全检并输出 JSON）",
    }
    for name, description in descriptions.items():
        child = subcommands.add_parser(
            name, help=description, description=description, allow_abbrev=False
        )
        child.console = console
        if name in ("web", "worker"):
            child.add_argument("--no-stderr", action="store_true", help="只写日志文件")
        if name == "web":
            child.add_argument(
                "--api-only",
                dest="api_only",
                action="store_true",
                help="仅启动 API 服务，不要求前端构建产物存在",
            )
        if name in ("create-admin", "reset-password"):
            child.add_argument("login_name", help="登录名")
        if name == "create-admin":
            child.add_argument("display_name", help="显示名")
        if name == "restore-nav":
            child.add_argument("snapshot", help="导航层轻量快照 .tar.gz 路径")
        if name in ("install-lichtblick", "install-viz-relay-wheel"):
            package_help = (
                "本地 lichtblick-web.tar.gz 路径"
                if name == "install-lichtblick"
                else "本地机器人 whl 路径"
            )
            child.add_argument("package", help=package_help)
        if name == "drain":
            drain_group = child.add_mutually_exclusive_group()
            drain_group.add_argument(
                "--clear",
                dest="drain_clear",
                action="store_true",
                help="清除排空标记，恢复 worker 领取新作业",
            )
            drain_group.add_argument(
                "--wait",
                dest="drain_wait",
                action="store_true",
                help="写入排空标记并等待运行中作业结束且 worker 释放锁",
            )
            child.add_argument(
                "--timeout",
                dest="drain_timeout",
                type=float,
                default=None,
                help="配合 --wait 的最长等待秒数；默认不限时长",
            )
        if name == "inspect-lerobot":
            _add_inspect_lerobot_arguments(child)
        if name == "status":
            child.epilog = "无选项时输出可读状态摘要并返回 0；退出码 1：检查失败；2：参数错误。检查失败不能当作可安全维护。"
            group = child.add_mutually_exclusive_group(required=False)
            for option, value, help_text in (
                (
                    "--active-jobs",
                    "active-jobs",
                    "检查运行中或正在取消的作业；0：无活跃作业；3：有活跃作业",
                ),
                (
                    "--check-port",
                    "port",
                    "检查配置的监听地址和端口；0：端口可用；1：占用或检查失败",
                ),
                (
                    "--worker-stopped",
                    "worker-stopped",
                    "检查 worker 单实例锁；0：锁未被持有；3：锁被占用",
                ),
            ):
                group.add_argument(
                    option, dest="status_check", action="store_const", const=value, help=help_text
                )
    return parser


def _inspect_lerobot(command: Command, inputs: RuntimeInputs, *, console: Console) -> int:
    """与 Worker 使用同一工具库和单子集报告，架构参数仅保留为历史标签。"""
    if command.inspect_dir is None or command.inspect_rate_tol is None:
        raise DefectError
    target = Path(command.inspect_dir)
    report = command.inspect_report
    if report is not None and report.resolve().is_relative_to(target.resolve()):
        console.stderr.write("校验报告须保存在数据集目录之外。\n")
        return 2
    if report is not None and report.exists():
        console.stderr.write(f"报告文件已存在，请另选文件名。{report}\n")
        return 2
    nav_root = load_config(environ=inputs.environ, home=inputs.home).config.nav_root
    try:
        # 仅本地命令需要读取 verdict 来保持退出码和 --arch 标签约定。
        result: dict[str, object] = json.loads(
            ValidatorRun(nav_root).inspect(target, rate_tol=command.inspect_rate_tol)
        )
        verdict = result["verdict"]
    except (ValueError, KeyError, TypeError) as error:
        console.stderr.write(f"lerobot_validator 报告不可读，{error}\n")
        return 1
    except (InputError, ExternalError) as error:
        for item in error.diagnostics:
            console.stderr.write(render_diagnostic(item) + "\n")
        return 1
    payload = {"arch": command.inspect_arch, **result}
    # 只导出本次已解析的报告，数据不合格也要保留失败证据。
    content = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    if report is not None:
        with report.open("x", encoding="utf-8") as stream:
            stream.write(content)
    console.stdout.write(content)
    return 0 if verdict == "pass" else 2


def _failure_text(error: Exception) -> str:
    """公开诊断逐条呈现；未知异常只给安全类别，不回显密码或异常载荷。"""
    if isinstance(error, (InputError, ConflictError, ExternalError)):
        return (
            "\n".join(render_diagnostic(item) for item in error.diagnostics)
            + "；数据库版本问题请运行 rdp migrate"
        )
    if isinstance(error, (ValueError, OSError)):
        return str(error)
    return f"程序缺陷（{type(error).__name__}），请检查配置与运行日志"


def _status(command: Command, inputs: RuntimeInputs, *, console: Console) -> int:
    """状态命令只解析配置与路径，不初始化目录、日志或迁移数据库。"""
    loaded = load_config(environ=inputs.environ, home=inputs.home)
    config = loaded.config
    paths = state_paths(config, ())
    if command.status_check == "active-jobs":
        return 3 if has_active_jobs(paths.database) else 0
    if command.status_check == "worker-stopped":
        return 0 if check_worker_stopped(paths.worker_lock).allowed else 3
    if command.status_check == "port":
        check_web_port(config.web)
        return 0
    if command.status_check is None:
        _write_status_summary(inputs, loaded=loaded, paths=paths, console=console)
        return 0
    raise DefectError


def _write_status_summary(
    inputs: RuntimeInputs,
    *,
    loaded: LoadedConfig,
    paths: StatePaths,
    console: Console,
) -> None:
    """只读收集并输出平台版本、配置、数据库迁移、端口可达性、worker 心跳、活跃作业及最近报错。"""
    now = ensure_utc(inputs.clock.now())
    version = read_platform_version(inputs.layout, package_version=inputs.package_version)
    config_text = (
        f"{loaded.source}（未找到文件，使用默认配置）"
        if loaded.used_defaults
        else str(loaded.source)
    )
    web_text = _probe_web_reachability(loaded.config.web)
    lock_free = check_worker_stopped(paths.worker_lock).allowed
    db_text, worker_text, active_count_text, recent_errors = _inspect_readonly_database(
        paths.database, lock_free=lock_free, now=now
    )
    logs_text = f"{paths.logs}（{'已存在' if paths.logs.is_dir() else '尚未创建'}）"
    lines = [
        f"平台版本：{version}",
        f"配置文件：{config_text}",
        f"数据库迁移：{db_text}",
        f"Web 监听：{web_text}",
        f"Worker 状态：{worker_text}",
        f"活跃作业数：{active_count_text}",
        f"日志目录：{logs_text}",
    ]
    if recent_errors:
        lines.append("最近报错（最多 3 条）：")
        for error_id, occurred_at, category, summary in recent_errors:
            lines.append(f"  - {error_id} | {occurred_at} | [{category}] {summary}")
    else:
        lines.append("最近报错：无")
    console.stdout.write("\n".join(lines) + "\n")


def _probe_web_reachability(web: WebConfig) -> str:
    """短超时探测配置监听地址是否有服务响应，或端口当前空闲可用。"""
    probe_host = (
        "127.0.0.1" if web.host == "0.0.0.0" else ("::1" if web.host == "::" else web.host)  # noqa: S104 # 理由：仅比较配置字符串以换算本机回环探测目标，不绑定全接口。
    )
    try:
        with socket.create_connection((probe_host, web.port), timeout=0.5):
            return f"{web.host}:{web.port}（可达，服务正在监听）"
    except OSError:
        pass
    try:
        check_web_port(web)
    except (ConflictError, ExternalError):
        return f"{web.host}:{web.port}（不可达，且端口已被占用或无法绑定）"
    return f"{web.host}:{web.port}（未监听，端口空闲可用）"


def _inspect_readonly_database(
    database: Path, *, lock_free: bool, now: datetime
) -> tuple[str, str, str, list[tuple[str, str, str, str]]]:
    """以只读 URI 检查数据库迁移版本、worker 心跳、活跃作业计数及最近 3 条报错记录。"""
    script_dir = ScriptDirectory.from_config(migration_config())
    head = cast(str, script_dir.get_current_head())
    known_revisions = {rev.revision for rev in script_dir.walk_revisions()}
    lock_label = "未持有" if lock_free else "已持有"
    if not database.exists():
        return (
            f"未创建（期望版本：{head}，路径：{database}）",
            f"离线（单实例锁{lock_label}，数据库未创建）",
            "0",
            [],
        )
    try:
        uri = database.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=BUSY_TIMEOUT_MS / 1000)) as conn:
            conn.execute("PRAGMA query_only=ON")
            tables = {
                cast(str, row[0])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            revisions = (
                [
                    cast(str, row[0])
                    for row in conn.execute("SELECT version_num FROM alembic_version LIMIT 2")
                ]
                if "alembic_version" in tables
                else []
            )
            current = revisions[0] if len(revisions) == 1 else None
            if len(revisions) > 1:
                db_text = f"多版本异常（期望：{head}，路径：{database}）"
            elif current == head:
                db_text = f"已最新（{current}，路径：{database}）"
            elif current is None or current in known_revisions:
                db_text = f"待迁移（当前：{current or 'base'}，期望：{head}，路径：{database}）"
            else:
                db_text = f"版本未知（当前：{current}，期望：{head}，路径：{database}）"

            worker_text = f"离线（无心跳记录，单实例锁{lock_label}）"
            if "worker_heartbeat" in tables:
                hb_row = conn.execute(
                    "SELECT instance_id, pid, started_at, last_seen_at "
                    "FROM worker_heartbeat LIMIT 1"
                ).fetchone()
                if hb_row is not None:
                    instance_id, pid, started_raw, seen_raw = hb_row
                    try:
                        hb = WorkerHeartbeat(
                            str(instance_id),
                            int(pid),
                            ensure_utc(datetime.fromisoformat(str(started_raw))),
                            ensure_utc(datetime.fromisoformat(str(seen_raw))),
                        )
                        online = heartbeat_is_online(hb, now)
                    except Exception:
                        online = False
                    state_word = "在线" if online else "离线"
                    worker_text = (
                        f"{state_word}（PID {pid}，最后心跳 {seen_raw}，单实例锁{lock_label}）"
                    )

            active_count = 0
            if "jobs" in tables:
                count_row = conn.execute(
                    "SELECT COUNT(*) FROM jobs WHERE state IN ('running', 'cancelling')"
                ).fetchone()
                active_count = int(count_row[0]) if count_row is not None else 0

            errors: list[tuple[str, str, str, str]] = []
            if "error_reports" in tables:
                for row in conn.execute(
                    "SELECT error_id, occurred_at, category, summary "
                    "FROM error_reports ORDER BY occurred_at DESC, error_id DESC LIMIT 3"
                ).fetchall():
                    errors.append((str(row[0]), str(row[1]), str(row[2]), str(row[3])))
            return db_text, worker_text, str(active_count), errors
    except sqlite3.Error as error:
        return (
            f"读取失败（{error}，路径：{database}）",
            f"未知（单实例锁{lock_label}）",
            "未知",
            [],
        )


def _restore_nav(command: Command, *, inputs: RuntimeInputs, console: Console) -> int:
    """确认 worker 已停止后从轻量导航快照恢复导航层目录。"""
    if command.snapshot is None:
        raise DefectError
    config = load_config(environ=inputs.environ, home=inputs.home).config
    paths = state_paths(config, ())
    availability = check_worker_stopped(paths.worker_lock)
    if not availability.allowed:
        raise ConflictError(availability.diagnostics)
    # 状态目录存在时同步持有 worker 单实例锁，避免恢复中途新 worker 启动并发写入。
    lock = worker_lock(paths) if paths.root.is_dir() else None
    try:
        restored = restore_nav_snapshot(Path(command.snapshot), config.nav_root)
    finally:
        if lock is not None:
            lock.finish(())
    console.stdout.write(f"导航层快照恢复完成：共恢复 {restored} 项 -> {config.nav_root}\n")
    return 0


def _drain(command: Command, *, inputs: RuntimeInputs, console: Console) -> int:
    """写入或清除 worker.drain 标记，可选阻塞等待当前作业结束且 worker 正常退出。"""
    config = load_config(environ=inputs.environ, home=inputs.home).config
    paths = state_paths(config, ())
    drain_file = paths.worker_drain
    if drain_file.is_symlink() or drain_file.is_dir():
        raise ValueError(f"排空标记路径无效：{drain_file}")
    if command.drain_clear:
        drain_file.unlink(missing_ok=True)
        console.stdout.write(f"已清除排空标记：{drain_file}\n")
        return 0
    paths.root.mkdir(parents=True, exist_ok=True)
    drain_file.write_text(f"{ensure_utc(inputs.clock.now()).isoformat()}\n", encoding="utf-8")
    if not command.drain_wait:
        console.stdout.write(f"已进入排空模式：{drain_file}（当前作业完成后 worker 将退出）\n")
        return 0
    return _wait_for_drain(paths.worker_lock, paths.database, command.drain_timeout, console)


def _wait_for_drain(
    lock_path: Path, database: Path, timeout: float | None, console: Console
) -> int:
    """轮询等待 worker 释放单实例锁，退出后确认无遗留运行中作业。"""
    deadline = None if timeout is None else time.monotonic() + timeout
    while True:
        if check_worker_stopped(lock_path).allowed:
            if database.exists() and has_active_jobs(database):
                console.stderr.write(
                    "worker 已停止但数据库仍有遗留运行中作业，请先用旧版本启动恢复后再重试\n"
                )
                return 3
            console.stdout.write("worker 已排空并停止\n")
            return 0
        if deadline is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                console.stderr.write(
                    f"等待 worker 排空超时（{timeout:g} 秒），worker 仍在运行当前作业\n"
                )
                return 3
            time.sleep(min(0.25, remaining))
        else:
            time.sleep(0.25)

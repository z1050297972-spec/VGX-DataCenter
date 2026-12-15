"""数据集检查作业与本地 CLI 共用的工具调用边界。原样交付本次 CLI 输出。"""

import math
import shlex
import subprocess
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from tempfile import TemporaryDirectory

from rdp.infra.diagnostics import (
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
)
from rdp.jobs._process_io import run_bounded_command
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.processes import ToolCommand
from rdp.jobs.tool_runner import DiscoveredTool, find_tool
from rdp.jobs.tool_runner._runtime import collect_tool_trace

TOOL_ID = "lerobot_validator"
# 作业诊断中保留的工具 stderr 最大字符数，避免刷爆 SQLite 行的同时完整留存异常原因与关键栈帧。
VALIDATOR_DIAGNOSTIC_STDERR_MAX_CHARS = 8192
_VALIDATOR_STDERR_HEAD_CHARS = 2048
_EMPTY_STDERR_MARKERS = frozenset(
    {"（无stderr）", "（无 stderr）", "（stderr仅含空白）", "（stderr 仅含空白）"}
)


def validate_rate_tol(value: float) -> float:
    """校验时间步长与视频帧率相对偏差容限：须为 [0, 1) 内的有限非负浮点数，严禁隐式默认值。"""
    if type(value) is bool:
        raise ValueError("rate_tol 必须为数值")
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0.0 or parsed >= 1.0:
        raise ValueError("rate_tol 必须为 [0, 1) 区间内的有限非负浮点数")
    return parsed


def _bound_stderr_text(text: str) -> str:
    """将工具 stderr 限制在合理字符上限内，超限时保留首尾关键内容并标明截断。"""
    cleaned = text.replace("\x00", "\\x00").strip()
    if not cleaned:
        return "（无 stderr）"
    if len(cleaned) <= VALIDATOR_DIAGNOSTIC_STDERR_MAX_CHARS:
        return cleaned
    marker = "\n... [stderr 过长已截断中间部分，完整输出见作业日志] ...\n"
    head_len = _VALIDATOR_STDERR_HEAD_CHARS
    tail_len = VALIDATOR_DIAGNOSTIC_STDERR_MAX_CHARS - head_len - len(marker)
    return cleaned[:head_len] + marker + cleaned[-tail_len:]


def _summarize_stderr(stderr_text: str, fallback: str) -> str:
    """提取 stderr 末行关键报错作为诊断首行摘要，缺失时回退原说明。"""
    if stderr_text in _EMPTY_STDERR_MARKERS:
        return fallback
    lines = [
        line.strip()
        for line in stderr_text.splitlines()
        if line.strip() and line.strip() != "[stderr尾部已截断]"
    ]
    return lines[-1] if lines else fallback


@dataclass(frozen=True)
class ValidatorRun:
    """每次作业仅发现一次工具，使用作业进程组和取消机制。"""

    nav_root: Path
    context: ExecutionContext | None = None

    @cached_property
    def _tool(self) -> DiscoveredTool:
        tool = find_tool(self.nav_root, TOOL_ID)
        if self.context is not None:
            trace = collect_tool_trace(tool)
            self.context.log.write_line(
                f"工具溯源 {trace.model_dump_json()}", now=self.context.clock.now()
            )
        return tool

    def inspect(self, directory: Path, *, rate_tol: float) -> bytes:
        """将报告写到独立临时目录，显式传入 --rate-tol；退出成功即原样交付（pass/warn）。"""
        validated_tol = validate_rate_tol(rate_tol)
        target = directory.absolute()
        tool = self._tool
        if tool.manifest is None or tool.tool_dir is None or tool.executable_path is None:
            raise DefectError()
        timeout = tool.manifest.timeout_s
        cmd_str = str(tool.executable_path)
        exited_zero = False
        try:
            # 独占临时目录让日志和 JSON 互不混淆，也不会复用上次报告；落盘前绝不提前写入数据集目录。
            with TemporaryDirectory(prefix="rdp-lerobot-") as scratch:
                report = Path(scratch) / "report.json"
                # 显式传入必填 --rate-tol，禁止依赖工具隐式默认值；由 Worker 统一掌握报告发布时机。
                argv = (
                    str(tool.executable_path),
                    str(target),
                    "--rate-tol",
                    str(validated_tol),
                    "--report",
                    str(report),
                )
                cmd_str = shlex.join(argv)
                if self.context is not None:
                    self.context.log.write_line(
                        f"执行命令：{cmd_str}", now=self.context.clock.now()
                    )
                    try:
                        self.context.run_process(
                            ToolCommand(
                                TOOL_ID, argv, tool.tool_dir, timeout, (("HF_HUB_OFFLINE", "1"),)
                            )
                        )
                    except ExternalError as error:
                        raise _wrap_process_error(target, cmd_str, error) from error
                else:
                    result = run_bounded_command(argv, timeout_s=timeout, cwd=tool.tool_dir)
                    if result.returncode:
                        raw_stderr = result.stderr.decode(errors="replace")
                        if not raw_stderr.strip() and result.stdout.strip():
                            raw_stderr = "[stdout] " + result.stdout.decode(errors="replace")
                        raise _external_error(
                            target,
                            command=cmd_str,
                            returncode=str(result.returncode),
                            stderr_text=raw_stderr,
                            summary_prefix="工具非零退出或被信号终止",
                        )
                exited_zero = True
                return report.read_bytes()
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            if isinstance(error, subprocess.TimeoutExpired):
                code = "超时"
                reason = f"工具执行超时（>{timeout}s）：{error}"
            elif exited_zero:
                code = "0"
                reason = f"工具正常退出但读取 report.json 失败（{type(error).__name__}）：{error}"
            else:
                code = "未知"
                reason = f"执行工具或读取报告失败（{type(error).__name__}）：{error}"
            raise _external_error(
                target,
                command=cmd_str,
                returncode=code,
                stderr_text=reason,
                summary_prefix=reason,
            ) from error


def _wrap_process_error(target: Path, command: str, error: ExternalError) -> ExternalError:
    """保留并透传退出码、命令行、出错子集路径与有界 stderr，便于直接 Debug。"""
    if not error.diagnostics:
        return _external_error(
            target,
            command=command,
            returncode="未知",
            stderr_text="（无 stderr）",
            summary_prefix="工具执行异常",
        )
    orig = error.diagnostics[0]
    objects = {item.key: item.value for item in orig.objects}
    return _external_error(
        target,
        command=command,
        returncode=objects.get("returncode", "未知"),
        stderr_text=objects.get("stderr_tail", "（无 stderr）"),
        summary_prefix=orig.actual,
    )


def _external_error(
    target: Path,
    *,
    command: str,
    returncode: str,
    stderr_text: str,
    summary_prefix: str,
) -> ExternalError:
    bounded_stderr = _bound_stderr_text(stderr_text)
    summary = _summarize_stderr(bounded_stderr, summary_prefix)
    actual = (
        f"子集 {target} 校验失败（退出码 {returncode}，{summary_prefix}）：{summary}"
        if summary != summary_prefix
        else f"子集 {target} 校验失败（退出码 {returncode}）：{summary_prefix}"
    )
    return ExternalError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.EXTERNAL,
                stage="LeRobot 校验",
                source=TOOL_ID,
                objects=(
                    DiagnosticObject(key="directory", value=str(target)),
                    DiagnosticObject(key="returncode", value=returncode),
                    DiagnosticObject(key="command", value=command),
                    DiagnosticObject(key="stderr_tail", value=bounded_stderr),
                ),
                rule="lerobot_validator.execution",
                actual=actual,
                expected="工具正常退出（退出码 0）并交付当前目录的 12 项报告",
                consequence="此子集没有可用的校验结论（已有 report.json 保持原样）",
                next_step="结合命令行、退出码与 stderr 明细检查工具参数、运行环境或目录权限后重试",
            ),
        )
    )

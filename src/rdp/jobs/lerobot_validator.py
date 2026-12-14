"""数据集检查作业与本地 CLI 共用的工具调用边界。原样交付本次 CLI 输出。"""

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

    def inspect(self, directory: Path) -> bytes:
        """将报告写到独立临时目录，退出成功即原样交付，包括数据不合格的报告。"""
        target = directory.absolute()
        tool = self._tool
        if tool.manifest is None or tool.tool_dir is None or tool.executable_path is None:
            raise DefectError()
        timeout = tool.manifest.timeout_s
        try:
            # 独占临时目录让日志和 JSON 互不混淆，也不会复用上次报告。
            with TemporaryDirectory(prefix="rdp-lerobot-") as scratch:
                report = Path(scratch) / "report.json"
                # 工具库的默认命令可直接写输入目录，这里只取已登记的入口，由 Worker 掌握发布时机。
                argv = (str(tool.executable_path), str(target), "--report", str(report))
                if self.context is not None:
                    self.context.log.write_line(
                        f"执行命令：{shlex.join(argv)}", now=self.context.clock.now()
                    )
                    self.context.run_process(
                        ToolCommand(
                            TOOL_ID, argv, tool.tool_dir, timeout, (("HF_HUB_OFFLINE", "1"),)
                        )
                    )
                else:
                    result = run_bounded_command(argv, timeout_s=timeout, cwd=tool.tool_dir)
                    if result.returncode:
                        detail = result.stderr[-1024:].decode(errors="replace")
                        raise _external_error(
                            target, f"{shlex.join(argv)} 退出码 {result.returncode}，{detail}"
                        )
                return report.read_bytes()
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            raise _external_error(target, f"执行或读取报告失败，{error}") from error


def _external_error(target: Path, actual: str) -> ExternalError:
    return ExternalError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.EXTERNAL,
                stage="LeRobot 校验",
                source=TOOL_ID,
                objects=(DiagnosticObject(key="directory", value=str(target)),),
                rule="lerobot_validator.execution",
                actual=actual,
                expected="工具正常退出并交付当前目录的 11 项报告",
                consequence="此子集没有可用的校验结论",
                next_step="检查工具运行环境、输出和报告后重试",
            ),
        )
    )

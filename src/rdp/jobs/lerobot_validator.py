"""准入作业与本地 CLI 共用的工具调用边界。只解析本次执行的报告，不再次读取数据集。"""

import shlex
import subprocess
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError, model_validator

from rdp.infra.diagnostics import (
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
    InputError,
)
from rdp.infra.fs_readonly import read_bytes_limited
from rdp.jobs._process_io import run_bounded_command
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.processes import ToolCommand
from rdp.jobs.tool_runner import DiscoveredTool, ToolContext, build_command_argv, find_tool
from rdp.jobs.tool_runner._runtime import collect_tool_trace

TOOL_ID = "lerobot_validator"
# 报告仅包含 11 项有界样例与元数据摘要，按 1 MiB 限制单次读取，避免误把工具日志载入数据库。
_MAX_REPORT_BYTES = 1024 * 1024


class CheckItem(BaseModel):
    """工具自身给出的项号、结论与定位证据。"""

    model_config = ConfigDict(strict=True)
    number: int
    code: str
    title: str
    status: Literal["pass", "fail", "incomplete"]
    detail: str
    evidence: dict[str, JsonValue]


class ValidatorReport(BaseModel):
    """保留历史报告消费者依赖的字段。只核对协议完整性，不推导数据质量。"""

    model_config = ConfigDict(strict=True, hide_input_in_errors=True)
    schema_version: Literal[1]
    directory: str
    deep: Literal[True]
    coverage: Literal["full", "incomplete"]
    verdict: Literal["pass", "fail"]
    shallow: dict[str, JsonValue]
    l1_checks: list[CheckItem] = Field(min_length=11, max_length=11)
    l1_fail_count: int
    incomplete_count: int
    counts: dict[str, int]

    @model_validator(mode="after")
    def _complete(self) -> Self:
        if {check.number for check in self.l1_checks} != set(range(1, 12)):
            raise ValueError("检查项编号不完整")
        # 失败报告直接保留工具给出的明细和计数。只有通过报告必须证明全部完成。
        if self.verdict == "pass" and (
            self.coverage != "full"
            or self.l1_fail_count
            or self.incomplete_count
            or any(item.status != "pass" for item in self.l1_checks)
        ):
            raise ValueError("通过报告中存在失败项或未完成项")
        return self


@dataclass(frozen=True)
class ValidatorRun:
    """每次作业或 CLI 调用独占一个实例，只有发现首个在线子集时才解析工具清单。"""

    nav_root: Path
    context: ExecutionContext | None = None

    @cached_property
    def _tool(self) -> DiscoveredTool | tuple[Diagnostic, ...]:
        # 缺失也只查一次。保留原始诊断供各子集展示，不缓存异常堆栈或上次校验结果。
        try:
            tool = find_tool(self.nav_root, TOOL_ID)
        except InputError as error:
            return error.diagnostics
        if self.context is not None:
            trace = collect_tool_trace(tool)
            self.context.log.write_line(
                f"工具溯源 {trace.model_dump_json()}", now=self.context.clock.now()
            )
        return tool

    def inspect(self, directory: Path) -> ValidatorReport:
        """逐子集运行，Worker 沿用作业的日志和进程组取消机制，CLI 无需数据库。"""
        target = directory.absolute()
        tool = self._tool
        if isinstance(tool, tuple):
            raise InputError(tool)
        if tool.manifest is None or tool.tool_dir is None:
            raise DefectError()
        timeout = tool.manifest.timeout_s
        try:
            # 独占临时目录让日志和 JSON 互不混淆，也不会复用上次报告。
            with TemporaryDirectory(prefix="rdp-lerobot-") as scratch:
                report = Path(scratch) / "report.json"
                args = ToolContext(tool, target, Path(scratch), Path(scratch), {})
                command = build_command_argv(args, mode="run")
                argv = (*command, "--report", str(report))
                if self.context is not None:
                    # 复现时直接向终端输出 JSON，省去仅此作业有效的临时文件名。
                    self.context.log.write_line(
                        f"执行命令：{shlex.join(command)}", now=self.context.clock.now()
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
                            target, f"{shlex.join(command)} 退出码 {result.returncode}，{detail}"
                        )
                payload = read_bytes_limited(report, max_bytes=_MAX_REPORT_BYTES)
                parsed = ValidatorReport.model_validate_json(payload)
                if parsed.directory != str(target):
                    raise _external_error(target, "报告目录与当前子集不一致")
                return parsed
        except ValidationError as error:
            raise _external_error(target, f"报告无效，{str(error)[:512]}") from error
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

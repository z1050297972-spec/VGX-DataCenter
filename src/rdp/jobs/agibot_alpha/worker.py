"""宿主侧 Alpha 桥接契约；外部工具不在服务进程内 import，不注册半成品作业。"""

from dataclasses import dataclass
from pathlib import Path

from rdp.jobs.agibot_workflow.freeze import ReportRef
from rdp.jobs.agibot_workflow.report import DepthPolicy, SourceScope
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.processes import ToolCommand
from rdp.jobs.sandbox import SandboxSpec


@dataclass(frozen=True)
class AdapterInvocation:
    """单次调用所需的受信运行环境，源自登记及作业目录而不是请求体。

    Attributes:
        tool_root: 经启动器与源码树双指纹核验的只读工具根。
        readonly_roots: 不可写的源、工具、已入库数据及本阶段冻结件。
        writable: 仅此阶段必要的本作业工作目录，不能包含冻结件或生产数据。
        request: 只读的阶段指令文件。
        response: 本阶段可写目录中的回执路径。
    """

    tool_root: Path
    readonly_roots: tuple[Path, ...]
    writable: SandboxSpec
    request: Path
    response: Path


def adapter_command(invocation: AdapterInvocation, timeout_s: float) -> ToolCommand:
    """构建强制 bwrap 的绝对 argv，执行受信平台脚本而非可任意传参的工具 run。

    Args:
        invocation: worker 分配的只读工具、准备输入与独立写目录。
        timeout_s: 有限正秒数，覆盖整个子进程组。

    Returns:
        供 run_external_process 使用的受管命令；工具自带 .venv/bin/python 按文件运行
        adapter.py，以只读工具根导入 agibot2lerobot，设置 PYTHONDONTWRITEBYTECODE=1。

    Raises:
        InputError: 路径与登记不符、写目录覆盖只读资源、工具身份不符或期限非法。

    Side Effects:
        只做预检；不启动、不安装依赖、不改环境及工具源码。不得降级到无沙箱执行。

    Time Semantics:
        在每次启动前核验，实际执行采用单调时钟期限。
    """
    raise NotImplementedError


def preview_alpha(
    deps: ConversionDependencies, context: ExecutionContext, source: SourceScope, depth: DepthPolicy
) -> ReportRef:
    """在 worker 内编排全范围发现、准备、规划与封存，不触发转换或发布。

    Args:
        deps: 复用已有工具登记、数据库与存储访问依赖，不使用无沙箱测试替身。
        context: 预览作业上下文，提供取消、日志和真实阶段进度。
        source: 从登记详情解析的完整范围，不接受任务、集或绝对路径选择。
        depth: 必须显式 keep 或 remove，贯穿准备、体检、计划及最终检查。

    Returns:
        含全部任务的已封存报告引用；有阻断的任务仍展示，不能执行。

    Raises:
        InputError: 登记工具、存储或暂存不满足受管条件。
        ConflictError: 规划前后源清单、准备身份或版本变化。

    Side Effects:
        所有工具阶段经 adapter_command 和受管进程执行；仅写本作业暂存和平台报告。

    Time Semantics:
        准备中仅上报进度；在所有任务已有计划或明确阻断后才返回引用。
    """
    raise NotImplementedError

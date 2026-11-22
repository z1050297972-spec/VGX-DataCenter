"""宿主侧 Alpha 桥接契约；外部工具不在服务进程内 import，不注册半成品作业。"""

import math
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from rdp.infra.diagnostics import InputError
from rdp.jobs.agibot_alpha import _host
from rdp.jobs.agibot_workflow import _identity, _record
from rdp.jobs.agibot_workflow.freeze import InputSnapshot, ManifestRef, ReportRef, freeze_report
from rdp.jobs.agibot_workflow.report import DepthPolicy, SourceScope, TaskPlan, WorkflowReport
from rdp.jobs.cleaning._io import diagnostic
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite.errors import nav_conflict_error
from rdp.jobs.processes import ToolCommand
from rdp.jobs.sandbox import SandboxSpec, sandbox_argv
from rdp.jobs.types import JobProgress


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
    root = invocation.tool_root.resolve(strict=True)
    python = root / ".venv/bin/python"
    script = Path(__file__).resolve().with_name("adapter.py")
    request, response = invocation.request, invocation.response
    readonly = (root, script.parent, request, *invocation.readonly_roots)
    if (
        not math.isfinite(timeout_s)
        or timeout_s <= 0
        or not python.is_file()
        or request.resolve() != request
        or not request.is_file()
        or response.resolve() != response
        or response.parent not in invocation.writable.writable
    ):
        raise InputError(
            (diagnostic("alpha.invocation", "解释器、超时或回执归属无效", path=request),)
        )
    argv = (str(python), "-B", str(script), str(request), str(response))
    sandbox = sandbox_argv(argv, invocation.writable, readonly_roots=readonly)
    # 平台沙箱遮住 /tmp；显式只读挂回受信输入，不能为方便把其父目录设为可写。
    boundary = sandbox.index("--")
    binds = tuple(
        arg for path in dict.fromkeys(readonly) for arg in ("--ro-bind", str(path), str(path))
    )
    environment = (
        "--clearenv",
        "--setenv",
        "PATH",
        "/usr/bin:/bin",
        "--setenv",
        "HOME",
        "/tmp",  # noqa: S108  # 理由：沙箱 HOME 使用专有 tmpfs。
        "--setenv",
        "PYTHONDONTWRITEBYTECODE",
        "1",
        "--setenv",
        "PYTHONPATH",
        str(root),
    )  # 理由：HOME 是私有 tmpfs。
    return ToolCommand(
        "agibot2lerobot",
        (*sandbox[:boundary], *binds, *environment, *sandbox[boundary:]),
        response.parent,
        timeout_s,
    )


def preview_alpha(
    deps: ConversionDependencies,
    context: ExecutionContext,
    source: SourceScope,
    depth: DepthPolicy,
    selected_task_ids: tuple[str, ...] | None = None,
) -> ReportRef:
    """在 worker 内编排全范围发现、准备、规划与封存，不触发转换或发布。

    Args:
        deps: 复用已有工具登记、数据库与存储访问依赖，不使用无沙箱测试替身。
        context: 预览作业上下文，提供取消、日志和真实阶段进度。
        source: 根据任务范围解析的登记源，不接受客户端路径。
        selected_task_ids: 可选的十进制任务号，None 代表登记全量。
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
    base = _identity.base(deps, context.job_id)
    run = _host.Run(deps, context, source, depth, base)
    _host.check_storage(run)
    tool = _identity.tool(deps)
    if tool.manifest is None or tool.manifest.program.tree_sha256 is None:
        problem = nav_conflict_error("ALPHA_TOOL", "未登记双指纹，请重新预览")
        raise problem
    base.mkdir(parents=True, exist_ok=False)
    for dirname in ("recipes", "plans", "prepared", "view"):
        (base / dirname).mkdir()
    for name, data in _identity.recipes(deps, tool).items():
        (base / "recipes" / name).write_bytes(data)
    roots = _identity.source_roots(deps, source)
    before = _identity.manifest(roots)
    ids = run.invoke("discover", base / "work/discover", selected_task_ids=selected_task_ids)
    tasks = _plan_all(run, ids)
    if before != _identity.manifest(roots):
        problem = nav_conflict_error("ALPHA_CHANGED", "规划期间输入变化，请重新预览")
        raise problem
    manifest = base / "manifest.jsonl"
    digest, count = _identity.manifest(
        {**roots, **{k: base / k for k in ("prepared", "recipes", "plans")}}, manifest
    )
    report = WorkflowReport(
        str(context.job_id),
        source,
        tool.name,
        tool.manifest.program.sha256,
        tool.manifest.program.tree_sha256,
        digest,
        depth,
        "v2.1",
        tasks,
        tuple(t.task_id for t in tasks if not t.blockers),
        selected_task_ids,
        manifest_version=2,
    )
    ref = freeze_report(deps, report, InputSnapshot(ManifestRef(manifest, digest, count), ()))
    context.save_on_success(
        partial(_record.save, report=report, digest=ref.report_sha256, now=context.clock.now())
    )
    return ref


def _plan_all(run: _host.Run, ids: list[str]) -> tuple[TaskPlan, ...]:
    """报告正在准备的任务，直到全部结束才发布可确认的计划。"""
    tasks: list[TaskPlan] = []
    for task_id in ids:
        done = len(tasks)
        run.context.reporter.report(
            JobProgress(
                stage_index=1,
                stage_count=1,
                stage_name=f"准备与规划任务 {task_id}",
                done=done,
                total=len(ids),
                unit="任务",
                warning_count=0,
                failed_items=0,
                total_items=done,
            )
        )
        tasks.append(_host.plan(run, task_id))
    run.context.reporter.report(
        JobProgress(
            stage_index=1,
            stage_count=1,
            stage_name="核对并封存整份报告",
            done=len(tasks),
            total=len(ids),
            unit="任务",
            warning_count=0,
            failed_items=0,
            total_items=len(tasks),
        )
    )
    return tuple(tasks)

"""宿主仅编排受管进程并投影 JSON，不导入工具的科学计算环境。"""

import json
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from rdp.infra.diagnostics import Diagnostic, ExternalError
from rdp.jobs.agibot_workflow import _identity
from rdp.jobs.agibot_workflow.report import (
    DepthPolicy,
    EpisodePlan,
    FrameInterval,
    SourceScope,
    TaskPlan,
)
from rdp.jobs.cleaning._io import diagnostic
from rdp.jobs.conversion._output_storage import select_root
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.processes import run_external_process
from rdp.jobs.registry import StorageUse
from rdp.jobs.sandbox import SandboxSpec
from rdp.jobs.storage import check_storage_before_job


@dataclass(frozen=True)
class Run:
    """同一预览的工作区与登记来源；转换子作业另分配工作目录。

    Attributes:
        deps: 含工具登记、存储根和数据库的 worker 依赖。
        context: 当前作业的取消、进度和日志接口。
        source: 经登记核验的只读来源。
        depth: 整份报告的深度动作。
        base: 本次预览独占的暂存位置。
    """

    deps: ConversionDependencies
    context: ExecutionContext
    source: SourceScope
    depth: DepthPolicy
    base: Path

    def invoke(self, phase: str, work: Path, **arguments: Any) -> Any:
        """每次调用前重读登记；输入视图只绑定登记的数据块，不暴露相邻任务。"""
        from rdp.jobs.agibot_alpha.worker import AdapterInvocation, adapter_command

        self.context.reporter.check_cancelled()
        tool = _identity.tool(self.deps)
        if tool.manifest is None:
            raise ValueError("没有登记工具")
        work.mkdir(parents=True, exist_ok=True)
        req_dir = work.with_name(work.name + "-request")
        req_dir.mkdir()
        request, response = req_dir / "request.json", work / "response.json"
        prepared, recipes = self.base / "prepared", self.base / "recipes"
        view = self.base / "view"
        paths = _identity.paths(self.deps, self.source)
        mounts = _identity.bindings(paths)
        command = {
            "phase": phase,
            "inputs": {
                "raw_root": str(view),
                "prepared_root": str(prepared),
                "work_dir": str(work),
                "recipe_dir": str(recipes),
                "depth": self.depth,
            },
            **arguments,
        }
        request.write_bytes(_identity.canonical(command))
        read = [
            recipes,
            *paths.values(),
            *(Path(arguments[k]) for k in ("plan", "output") if k in arguments),
        ]
        write = [work]
        (write if phase == "prepare" else read).append(prepared)
        tool_root = self.deps.tools.library_root / tool.manifest.tool.directory
        invocation = AdapterInvocation(
            tool_root, tuple(read), SandboxSpec(tuple(write)), request, response
        )
        cmd = adapter_command(invocation, 12 * 3600.0)
        # 只读挂载的目标是固定作业视图，使用 bwrap 构造布局，不创建能回写源的软链接。
        boundary = cmd.argv.index("--")
        binds = tuple(
            x
            for relative, src in mounts.items()
            for x in ("--ro-bind", str(src), str(view / relative))
        )
        run_external_process(
            replace(
                cmd, argv=(*cmd.argv[:boundary], "--tmpfs", str(view), *binds, *cmd.argv[boundary:])
            ),
            self.context.reporter,
            self.context.log,
            self.context.clock,
        )
        return json.loads(response.read_bytes())


def check_storage(run: Run) -> None:
    """先核对根在线与写权限再创建任何目录，输入输出在同一登记根时合并需求。"""
    roots = {s.storage_root_id: False for s in run.source.sources}
    roots[select_root(run.deps.roots, None).name] = True
    check_storage_before_job(
        tuple(StorageUse(k, v) for k, v in roots.items()),
        checker=run.deps.storage,
        checkpoint=run.context.reporter.check_cancelled,
    )
    for path in _identity.paths(run.deps, run.source).values():
        if run.base.is_relative_to(path) or path.is_relative_to(run.base):
            raise ValueError("源范围与作业暂存重叠")


def project_episodes(run: Run, native: Any) -> tuple[EpisodePlan, ...]:
    """合并体检和裁剪计划；保留无可执行计划的原集及其原因。"""
    plans = {ep["episode_id"]: ep for ep in native.get("episodes", [])}
    result: list[EpisodePlan] = []
    for observed in native["preview"]["episodes"]:
        eid = observed["episode_id"]
        ep = plans.get(eid)
        problems = [
            *observed["problems"],
            *(
                i["check"]
                for i in observed["issues"]
                if i["check"] in {"non_finite", "entire_static"}
            ),
        ]
        blockers = tuple(diagnostic("alpha.episode", str(p), path=Path(eid)) for p in problems)
        intervals = (
            tuple(
                FrameInterval(
                    item["action"],
                    item["first"],
                    item["last"],
                    item["start_ns"],
                    item["end_ns"],
                    item.get("reason", "工具三层静止检查"),
                )
                for item in ep["intervals"]
            )
            if ep
            else ()
        )
        sources = tuple(run.source.sources)
        result.append(
            EpisodePlan(
                eid,
                tuple(s.source_id for s in sources),
                None,
                observed["frames"] or None,
                ep["length"] if ep else None,
                tuple(ep["kept_indices"]) if ep else None,
                intervals,
                blockers,
            )
        )
    return tuple(result)


def plan(run: Run, task: str) -> TaskPlan:
    """保留所有坏集；单任务准备或工具失败转换为阻断诊断，取消信号不被捕获。"""
    if not task.isascii() or not task.isdecimal():
        raise ValueError("源任务编号无效")
    stem = "agibot_g1_dexhand" if task == "475" else "agibot_g1"
    recipe = run.base / "recipes" / f"{stem}.toml"
    blockers: tuple[Diagnostic, ...] = ()
    native: dict[str, Any] = {}
    episodes: tuple[EpisodePlan, ...] = ()
    sha = None
    try:
        run.invoke("prepare", run.base / "work" / f"prepare-{task}", task_id=task)
        source = Path(run.invoke("plan", run.base / "work" / f"plan-{task}", task_id=task))
        target = run.base / "plans" / f"{task}.json"
        source.rename(target)
        native = json.loads(target.read_bytes())
        episodes = project_episodes(run, native)
        blockers = tuple(d for ep in episodes for d in ep.blockers)
        if native["blocked"] and not blockers:
            blockers = (diagnostic("alpha.skipped", "工具不能为全部集生成计划", path=Path(task)),)
        if not blockers:
            sha = _identity.file_digest(target)
    except ExternalError as error:
        blockers = tuple(_tool_blocker(task, detail) for detail in error.diagnostics)
    except (OSError, ValueError) as error:
        blockers = (
            diagnostic(
                "alpha.preview_blocked", str(error)[:512] or "任务准备失败", path=Path(task)
            ),
        )
    preview = native.get("preview", {})
    return TaskPlan(
        task,
        preview.get("task_name", task),
        native.get("dataset_name", preview.get("dataset_name")),
        stem,
        recipe.read_text(),
        _identity.file_digest(recipe),
        _identity.file_digest(recipe.with_suffix(".cleaning.toml")),
        _preparation(native),
        run.depth,
        episodes,
        sum(e.before_frames or 0 for e in episodes)
        if episodes and all(e.before_frames is not None for e in episodes)
        else None,
        native.get("total_frames") if sha else None,
        blockers,
        sha,
    )


def _preparation(native: dict[str, Any]) -> str:
    """用工具巡检的真实计数区分按需解压、原生观测与归档本体直读。"""
    if not native.get("inspection"):
        return "未能完成巡检与准备"
    row = native["inspection"][0]
    return (
        f"已准备观测 {row['observations_extracted']} 集（观测归档 {row['observation_tars']} 个），"
        f"原生 H5 {row['proprio_extracted']} 集，本体归档直读 "
        f"{row['proprio_available'] - row['proprio_extracted']} 集"
    )


def _tool_blocker(task: str, detail: Diagnostic) -> Diagnostic:
    """任务行保留工具的失败原因与错误尾行，完整命令和日志留在作业详情。"""
    tail = next((obj.value for obj in detail.objects if obj.key == "stderr_tail"), "")
    last = tail.strip().splitlines()[-1:] if tail else []
    reason = "：".join([detail.actual, *last])
    return diagnostic("alpha.preview_blocked", reason[-512:], path=Path(task))

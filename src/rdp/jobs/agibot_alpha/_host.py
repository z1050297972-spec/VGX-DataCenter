"""宿主仅编排受管进程并投影 JSON，不导入工具的科学计算环境。"""

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, cast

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
from rdp.jobs.processes import ToolCommand, run_external_process, run_terminal_process
from rdp.jobs.registry import StorageUse
from rdp.jobs.sandbox import SandboxSpec
from rdp.jobs.storage import check_storage_before_job
from rdp.jobs.terminal.types import TerminalUpdate
from rdp.jobs.types import JobProgress, ProgressPart

_MAX_EVENT_LINE_BYTES = 64 * 1024
_STAGE_LABELS: dict[str, tuple[str, str]] = {
    "archive_list": ("观测归档", "个"),
    "extract": ("当前归档", "MiB"),
    "preview": ("逐集体检", "集"),
    "probe": ("裁剪规划", "集"),
}


def _bind_view(cmd: ToolCommand, view: Path, mounts: Mapping[Path, Path]) -> ToolCommand:
    """按是否启用沙箱分别以 bwrap 只读挂载或视图软链接暴露已登记的数据块。"""
    if "--" in cmd.argv:
        boundary = cmd.argv.index("--")
        binds = tuple(
            x
            for relative, src in mounts.items()
            for x in ("--ro-bind", str(src), str(view / relative))
        )
        return replace(
            cmd, argv=(*cmd.argv[:boundary], "--tmpfs", str(view), *binds, *cmd.argv[boundary:])
        )
    for relative, src in mounts.items():
        dst = view / relative
        dst.parent.mkdir(parents=True, exist_ok=True)
        if dst.is_symlink():
            dst.unlink()
        if not dst.exists():
            dst.symlink_to(src)
    return cmd


class _AlphaStageParser:
    """消费准备与规划阶段的结构化事件并投影为子进度分项，静默期不触发降级警告。"""

    degrade_on_silence = False

    def __init__(self, base_progress: JobProgress) -> None:
        """保存当前任务的顶层进度基线。"""
        self._base = base_progress
        self._pending = bytearray()
        self._discarding = False
        self._parts: dict[str, ProgressPart] = {}
        self._archive_gen = 0
        self._extract_gen = -1
        self.latest: JobProgress | None = None

    def feed(self, chunk: bytes) -> TerminalUpdate:
        """按换行切分输出流，仅消费事件行并原样透传普通日志。"""
        lines: list[str] = []
        updated = False
        start = 0
        while start < len(chunk):
            nl = chunk.find(b"\n", start)
            end = len(chunk) if nl < 0 else nl
            if not self._discarding:
                if len(self._pending) + end - start > _MAX_EVENT_LINE_BYTES:
                    self._pending.clear()
                    self._discarding = True
                else:
                    self._pending.extend(chunk[start:end])
            if nl < 0:
                break
            if not self._discarding:
                updated = self._consume_line(lines) or updated
            self._discarding = False
            start = end + 1
        return TerminalUpdate(self.latest if updated else None, tuple(lines))

    def finish(self) -> TerminalUpdate:
        """流结束时排出残余普通文本。"""
        lines: list[str] = []
        if self._pending and not self._discarding:
            self._consume_line(lines)
        self._pending.clear()
        self._discarding = False
        return TerminalUpdate(self.latest, tuple(lines))

    def _consume_line(self, lines: list[str]) -> bool:
        """识别受支持的 progress JSON 行并更新分项计数。"""
        raw = bytes(self._pending).rstrip(b"\r")
        self._pending.clear()
        if not raw.startswith(b'{"event"'):
            lines.append(raw.decode("utf-8", errors="replace").rstrip())
            return False
        try:
            parsed: object = json.loads(raw)
        except ValueError:
            return False
        if not isinstance(parsed, dict):
            return False
        event = cast(dict[str, object], parsed)
        stage, done, total = event.get("stage"), event.get("done"), event.get("total")
        if (
            event.get("event") != "progress"
            or not isinstance(stage, str)
            or stage not in _STAGE_LABELS
            or type(done) is not int
            or type(total) is not int
            or not 0 <= done <= total
        ):
            return False
        label, unit = _STAGE_LABELS[stage]
        prev = self._parts.get(stage)
        if stage == "extract":
            raw_done, raw_total = done, total
            total = max(1, raw_total // 1048576) if raw_total > 0 else 0
            done = (
                total
                if raw_done == raw_total and raw_total > 0
                else min(raw_done // 1048576, total)
            )
            # 同一归档内的字节进度不得倒退；仅当 archive_list 切到下一归档时允许重新从 0 计。
            if prev is not None and self._extract_gen == self._archive_gen and done < prev.done:
                return False
            self._extract_gen = self._archive_gen
        else:
            if prev is not None and (
                done < prev.done or (prev.total is not None and total < prev.total)
            ):
                return False
            if stage == "archive_list" and (prev is None or done > prev.done):
                self._archive_gen += 1
        part = ProgressPart(name=label, done=done, total=total, unit=unit)
        if prev == part:
            return False
        self._parts[stage] = part
        self.latest = self._base.model_copy(update={"parts": tuple(self._parts.values())})
        return True


@dataclass(frozen=True)
class Run:
    """同一预览的工作区与登记来源；转换子作业另分配工作目录。

    Attributes:
        deps: 含工具登记、存储根和数据库的 worker 依赖。
        context: 当前作业的取消、进度和日志接口。
        source: 经登记核验的只读来源。
        depth: 整份报告的深度动作。
        base: 本次预览独占的暂存位置。
        recipes_snapshot: 预览启动时缓存的登记配置与清洗规则原字节，避免异常收尾重读 NFS。
        task_progress: 当前任务的阶段进度基线，用于附带实时子进度分项。
        cache_root: 同存储根的跨作业受管准备缓存目录，仅在 prepare 阶段可写挂载。
    """

    deps: ConversionDependencies
    context: ExecutionContext
    source: SourceScope
    depth: DepthPolicy
    base: Path
    recipes_snapshot: Mapping[str, bytes] | None = None
    task_progress: JobProgress | None = None
    cache_root: Path | None = None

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
        inputs_payload: dict[str, Any] = {
            "raw_root": str(view),
            "prepared_root": str(prepared),
            "work_dir": str(work),
            "recipe_dir": str(recipes),
            "depth": self.depth,
        }
        if phase == "prepare" and self.cache_root is not None:
            inputs_payload["cache_root"] = str(self.cache_root)
        command = {
            "phase": phase,
            "inputs": inputs_payload,
            **arguments,
        }
        request.write_bytes(_identity.canonical(command))
        read = [
            recipes,
            *paths.values(),
            *(Path(arguments[k]) for k in ("plan", "output") if k in arguments),
        ]
        write = [work]
        if phase == "prepare":
            write.append(prepared)
            if self.cache_root is not None:
                write.append(self.cache_root)
        else:
            read.append(prepared)
        tool_root = self.deps.tools.library_root / tool.manifest.tool.directory
        invocation = AdapterInvocation(
            tool_root, tuple(read), SandboxSpec(tuple(write)), request, response
        )
        cmd = adapter_command(invocation, 12 * 3600.0)
        isolated = _bind_view(cmd, view, mounts)
        if self.task_progress is not None and phase in ("prepare", "plan"):
            run_terminal_process(
                isolated,
                self.context.reporter,
                self.context.log,
                self.context.clock,
                parser=_AlphaStageParser(self.task_progress),
            )
        else:
            run_external_process(
                isolated,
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


def _recipe_fields(run: Run, stem: str) -> tuple[str, str, str]:
    """优先使用内存已核验的配方字节计算文本与摘要，回退读取文件供独立单测使用。"""
    cfg_name, rules_name = f"{stem}.toml", f"{stem}.cleaning.toml"
    snap = run.recipes_snapshot
    if snap is not None and cfg_name in snap and rules_name in snap:
        cfg_bytes = snap[cfg_name]
        rules_bytes = snap[rules_name]
        return (
            cfg_bytes.decode("utf-8"),
            hashlib.sha256(cfg_bytes).hexdigest(),
            hashlib.sha256(rules_bytes).hexdigest(),
        )
    recipe = run.base / "recipes" / cfg_name
    return (
        recipe.read_text(encoding="utf-8"),
        _identity.file_digest(recipe),
        _identity.file_digest(recipe.with_suffix(".cleaning.toml")),
    )


def _task_before_frames(episodes: tuple[EpisodePlan, ...], executable: bool) -> int | None:
    """可执行任务按保留集汇总裁前帧数，使裁前/裁后同口径可比；阻断任务全量已知时才汇总。"""
    scope = tuple(e for e in episodes if not e.blockers) if executable else episodes
    if not scope or any(e.before_frames is None for e in scope):
        return None
    return sum(e.before_frames or 0 for e in scope)


def plan(run: Run, task: str) -> TaskPlan:
    """保留所有坏集记录；缺失或坏集自动剔除，仅整任务无完好集或准备失败时阻断任务。"""
    if not task.isascii() or not task.isdecimal():
        raise ValueError("源任务编号无效")
    stem = "agibot_g1_dexhand" if task == "475" else "agibot_g1"
    blockers: tuple[Diagnostic, ...] = ()
    native: dict[str, Any] = {}
    episodes: tuple[EpisodePlan, ...] = ()
    sha = None
    recipe_text, recipe_sha, rules_sha = "", "", ""
    try:
        recipe_text, recipe_sha, rules_sha = _recipe_fields(run, stem)
        run.invoke("prepare", run.base / "work" / f"prepare-{task}", task_id=task)
        source = Path(run.invoke("plan", run.base / "work" / f"plan-{task}", task_id=task))
        target = run.base / "plans" / f"{task}.json"
        source.rename(target)
        native = json.loads(_identity.read_bytes_retry(target))
        episodes = project_episodes(run, native)
        if native["blocked"]:
            blockers = tuple(d for ep in episodes for d in ep.blockers)
            if not blockers:
                blockers = (diagnostic("alpha.skipped", "任务没有可转换的完好集", path=Path(task)),)
        else:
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
        recipe_text,
        recipe_sha,
        rules_sha,
        _preparation(native),
        run.depth,
        episodes,
        _task_before_frames(episodes, executable=sha is not None),
        native.get("total_frames") if sha else None,
        blockers,
        sha,
    )


def _preparation(native: dict[str, Any]) -> str:
    """用工具巡检的真实计数区分按需解压、原生观测、归档本体直读与自动剔除集数。"""
    if not native.get("inspection"):
        return "未能完成巡检与准备"
    row = native["inspection"][0]
    summary = (
        f"已准备观测 {row['observations_extracted']} 集（观测归档 {row['observation_tars']} 个），"
        f"原生 H5 {row['proprio_extracted']} 集，本体归档直读 "
        f"{row['proprio_available'] - row['proprio_extracted']} 集"
    )
    excluded = len(native.get("excluded_episodes", ()))
    if excluded and not native.get("blocked"):
        kept = len(native.get("episodes", ()))
        summary += f"，自动剔除缺失/异常 {excluded} 集（保留 {kept} 集）"
    return summary


def _tool_blocker(task: str, detail: Diagnostic) -> Diagnostic:
    """任务行保留工具的失败原因与错误尾行，完整命令和日志留在作业详情。"""
    tail = next((obj.value for obj in detail.objects if obj.key == "stderr_tail"), "")
    last = tail.strip().splitlines()[-1:] if tail else []
    reason = "：".join([detail.actual, *last])
    return diagnostic("alpha.preview_blocked", reason[-512:], path=Path(task))

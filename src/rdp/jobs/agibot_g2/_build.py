"""将登记范围映射成冻结的任务→子集→原集；准备错误保留为阻断，不用子集名字当任务键。"""

from collections import defaultdict
from contextlib import suppress
from dataclasses import dataclass, field, replace
from functools import partial
from hashlib import sha256
from pathlib import Path

from rdp.infra.diagnostics import ConflictError, Diagnostic, ExternalError, InputError
from rdp.jobs.agibot_g2 import _freeze, _patch, _runtime
from rdp.jobs.agibot_g2._inputs import snapshot
from rdp.jobs.agibot_g2._io import diagnostic, metadata
from rdp.jobs.agibot_g2._plans import Native
from rdp.jobs.agibot_g2._scope import task as _task
from rdp.jobs.agibot_g2._stage import Stage, candidate, disambiguate
from rdp.jobs.agibot_g2.evidence import (
    FrozenEvidence,
    InputGroup,
    PreparedSubset,
    RegisteredSource,
    ToolIdentity,
)
from rdp.jobs.agibot_g2.preparation import (
    discover_inputs,
    prepare_input,
    registered_adapter_command,
)
from rdp.jobs.agibot_g2.report import FrozenReport, PreviewJob, SubsetPlan, TaskPlan
from rdp.jobs.conversion.check_models import LeRobotInfo
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.types import JobProgress, ProgressPart


def _format(info: LeRobotInfo) -> None:
    """原工具只处理标准 v2.1 目录；进入 CLI 前固定模板及相机名的单层边界。"""
    if (info.robot_type, info.codebase_version, info.data_path, info.video_path) != (
        "g2a",
        "v2.1",
        "data/chunk-{episode_chunk:03d}/episode_{episode_index:06d}.parquet",
        "videos/chunk-{episode_chunk:03d}/{video_key}/episode_{episode_index:06d}.mp4",
    ) or any(Path(k).name != k or k in (".", "..") for k in info.features):
        raise ValueError("源不是规范 G2 v2.1 布局")


def has_depth(info: LeRobotInfo) -> bool:
    """以实际视频特征判断深度，预览与编辑共用同一无损约束。"""
    return any(
        v.info.get("video.is_depth_map")
        or v.info.get("is_depth_map")
        or k.endswith(("_depth", ".depth"))
        for k, v in info.features.items()
    )


@dataclass
class Batch:
    """一次准备批次的私有累加器，冻结后不再写入。

    Attributes:
        stage: 解释器及只读/暂存边界。
        roots: 登记根标识到绝对路径的映射。
        model: 已匹配的型号键。
        images: 已验证的报告 PNG。
        materials: 逐子集私有身份。
        plans: 任务键对应所有子集计划。
        errors: 按任务归属的阻断原因。
        pending: 待配对的 lite 输入或深度补包。
    """

    stage: Stage
    roots: dict[str, Path]
    model: str
    images: dict[str, bytes] = field(default_factory=dict)
    materials: list[PreparedSubset] = field(default_factory=list)
    plans: dict[str, list[SubsetPlan]] = field(default_factory=lambda: defaultdict(list))
    errors: dict[str, list[Diagnostic]] = field(default_factory=lambda: defaultdict(list))

    pending: dict[Path, _patch.Part] = field(default_factory=dict)

    def subset(self, groups: tuple[InputGroup, ...], root: Path, logical: Path) -> None:
        """只读 verify 复用子集快照；登记源在整批结束时独立重验。"""
        key, relative = _task(logical)
        stage = self.stage
        dest = _freeze.folder(stage.work, key, relative)
        dest.mkdir(parents=True, exist_ok=False)
        files = snapshot(root)
        info = LeRobotInfo.model_validate(metadata(root / "meta/info.json"))
        _format(info)
        stage.invoke("info", {"source": str(root)})
        (dest / "rules.toml").write_bytes(stage.tool.rules)
        result = dest / "verify.json"
        stage.invoke(
            "verify",
            {
                "source": str(root),
                "rules": str(dest / "rules.toml"),
                "result": str(result),
                "sheets": str(dest / "sheets"),
            },
        )
        plans = Native(root, dest, stage.tool, self.images).read()
        material = PreparedSubset(
            key,
            relative,
            groups,
            root,
            files,
            _freeze.marker(stage.work, root),
            sha256(_runtime.raw(result, 64 * 1024 * 1024)).hexdigest(),
        )
        self.materials.append(material)
        depth = has_depth(info)
        if depth and (stage.work.depth == "remove" or any(e.before != e.after for e in plans)):
            self.errors[key].append(
                diagnostic("深度去除不完整或裁剪需要有损重编码，无法满足所选策略")
            )
        if any(e.status.startswith("quarantined") for e in plans):
            self.errors[key].append(diagnostic("原生工具隔离了原集"))
        self.plans[key].append(
            SubsetPlan(
                relative_dir=relative,
                source_ids=tuple(
                    dict.fromkeys(s.source_id for g in groups for s in (g.source, *g.extra_sources))
                ),
                inputs=tuple(g.kind for g in groups),
                preparation="direct" if material.marker_sha256 is None else "prepared",
                episodes=plans,
                diagnostics=(),
            )
        )

    def logical_base(self, source: RegisteredSource) -> Path:
        """已登记文件的组件和归档相对于其父目录；目录源保留自身的登记坐标。"""
        logical = source.logical_path
        if logical is None:
            logical = source.resolved_path.relative_to(self.roots[source.storage_root])
        return logical if source.resolved_path.is_dir() else logical.parent

    def group(self, group: InputGroup) -> None:
        """从 extract 的真实输出布局恢复原层级，不把准备槽名写入血缘。"""
        relative = self.logical_base(group.source)
        key = ""
        # 归档本身可在任务之上，解压后才有 task_<ID>。
        with suppress(ValueError):
            key, _ = _task(relative / group.relative)
        try:
            for root in prepare_input(group, self.stage.work, self.stage.tool, tool_verified=True):
                if group.kind == "extracted":
                    logical = relative / group.relative
                else:
                    slot = (
                        self.stage.work.private_root
                        / root.relative_to(self.stage.work.private_root).parts[0]
                    )
                    logical = relative / root.relative_to(slot / "data")
                key, _ = _task(logical)
                if logical.name in ("lite", "lite_depth_patch"):
                    if logical in self.pending:
                        raise ValueError("同级 lite 或深度补包重复")
                    self.pending[logical] = (group, root)
                else:
                    self.subset((group,), root, logical)
        except (OSError, KeyError, ValueError, InputError, ExternalError, ConflictError) as error:
            message = (
                error.diagnostics[0].actual
                if isinstance(error, (InputError, ExternalError, ConflictError))
                else str(error)
            )
            self.errors[key or group.source.source_id].append(diagnostic(message))

    def paired(self) -> None:
        """所有源枚举完后按实际同级目录配对，孤立补包阻断所属任务。"""
        for parent in sorted({path.parent for path in self.pending}):
            logical = parent / "lite"
            key, _ = _task(logical)
            try:
                base = self.pending[logical]
                patch = self.pending.get(parent / "lite_depth_patch")
                if patch:
                    self.subset(
                        (base[0], patch[0]), _patch.combine(self.stage, base, patch), logical
                    )
                else:
                    self.subset((base[0],), base[1], logical)
            except (KeyError, OSError, ValueError, ExternalError, InputError) as error:
                self.errors[key].append(diagnostic(f"lite 深度补包无法配对：{error}"))

    def blocked_inputs(
        self, src: tuple[RegisteredSource, ...], errors: tuple[Diagnostic, ...]
    ) -> None:
        """按登记根和原始任务路径归属坏包；无法定位任务的成员只阻断同源范围。"""
        sources = {s.source_id: s for s in src}
        for problem in errors:
            fields = {entry.key: entry.value for entry in problem.objects}
            source = sources[fields["source_id"]]
            scope = self.logical_base(source) / fields["relative"]
            try:
                key, _ = _task(scope)
                keys = {key}
            except ValueError:
                keys = {
                    s.task_key for s in self.materials if any(g.source == source for g in s.inputs)
                } or {source.source_id}
            for key in keys:
                self.errors[key].append(problem)

    def tasks(self) -> tuple[TaskPlan, ...]:
        """只有任务下全部子集准备成功且命名无冲突时才可执行。"""
        proposed: list[tuple[Path, str | Diagnostic]] = []
        for key in sorted(self.plans.keys() | self.errors.keys()):
            try:
                name = candidate(
                    tuple(s.root for s in self.materials if s.task_key == key), self.stage
                )
                proposed.append((Path(key), name))
            except (KeyError, OSError, ValueError, ExternalError) as error:
                proposed.append((Path(key), diagnostic(f"命名失败：{error}")))
        result: list[TaskPlan] = []
        for path, value in disambiguate(proposed):
            key = path.as_posix()
            problems = self.errors[key]
            if not isinstance(value, str):
                problems.append(value)
            result.append(
                TaskPlan(
                    task_key=key,
                    proposed_dir=value if isinstance(value, str) else None,
                    executable=not problems,
                    depth=self.stage.work.depth,
                    depth_action="保留深度"
                    if self.stage.work.depth == "keep"
                    else "工作副本去除深度",
                    robot_model=self.model,
                    config_digest=self.stage.tool.config_sha256,
                    subsets=tuple(self.plans[key]),
                    diagnostics=tuple(problems),
                )
            )
        return tuple(result)


def progress(
    context: ExecutionContext,
    stage: str,
    done: int,
    total: int,
    *,
    current: str | None = None,
) -> None:
    """只发布准备进度及当前正在处理的输入名，不向确认方泄露尚可变化的报告。"""
    stripped = current.strip() if current else ""
    if stripped:
        label = f"当前处理：{stripped}"
        # ProgressPart.name 上限 40 字符，超长输入名截断后保留省略号避免校验失败。
        if len(label) > 40:
            label = label[:39] + "…"
        parts: tuple[ProgressPart, ...] = (ProgressPart(name=label, done=0, total=1, unit="项"),)
    else:
        parts = ()
    context.reporter.report(
        JobProgress(
            stage_index=1,
            stage_count=1,
            stage_name=stage,
            done=done,
            total=total,
            unit="输入",
            warning_count=0,
            failed_items=0,
            total_items=done,
            parts=parts,
        )
    )


def build(
    context: ExecutionContext, deps: ConversionDependencies, params: PreviewJob
) -> tuple[FrozenEvidence, dict[str, bytes], ToolIdentity]:
    """预览开始和结束核对同一登记范围，最后一次性封存。"""
    src = _runtime.sources(params.dataset_id, deps, params.task_keys)
    work = _runtime.workspace(
        deps, src, context.job_id, params.depth, context.reporter.check_cancelled
    )
    model, tool = _runtime.recipe(deps)
    work.private_root.mkdir(mode=0o700, parents=True, exist_ok=False)
    stage = Stage(work, tool, partial(registered_adapter_command, workspace=work, tool=tool))
    batch = Batch(stage, {r.name: r.path for r in deps.roots}, model)
    before = tuple((s, snapshot(s.resolved_path)) for s in src)
    discovery = discover_inputs(src, work)
    progress(context, "准备 G2 输入", 0, len(discovery.inputs))
    for i, group in enumerate(discovery.inputs, 1):
        context.reporter.check_cancelled()
        label = Path(group.relative).name or group.source.source_id
        progress(context, "准备 G2 输入", i - 1, len(discovery.inputs), current=label)
        batch.group(group)
        progress(context, "准备 G2 输入", i, len(discovery.inputs))
    batch.paired()
    batch.blocked_inputs(src, discovery.blocked)
    tasks = batch.tasks()
    if before != tuple(
        (s, snapshot(s.resolved_path))
        for s in _runtime.sources(params.dataset_id, deps, params.task_keys)
    ) or (model, tool) != _runtime.recipe(deps):
        raise ValueError("预览期间登记、输入或工具发生变化")
    view = FrozenReport(
        preview_id=str(context.job_id),
        dataset_id=params.dataset_id,
        selected_task_keys=params.task_keys,
        source_scope=tuple(
            (s.source_id, str(s.registered_path.relative_to(batch.roots[s.storage_root])))
            for s in src
        ),
        version="v2.1",
        depth=params.depth,
        digest="0" * 64,
        tasks=tasks,
        diagnostics=discovery.blocked,
    )
    value = FrozenEvidence(
        "agibot2026.verify/v1",
        view,
        before,
        tuple((t.task_key, tool) for t in tasks),
        tuple(batch.materials),
        tuple((k, sha256(v).hexdigest()) for k, v in batch.images.items()),
    )
    return (
        replace(value, report=view.model_copy(update={"digest": _freeze.fingerprint(value)})),
        batch.images,
        tool,
    )

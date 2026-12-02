"""已确认任务独占一个作业、一个暂存和一个导航预览；后继沿用转换入库的移动与恢复协议。"""

import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import cast

from sqlalchemy.orm import Session

from rdp.accounts.types import Role
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import (
    ConflictError,
    DefectError,
    DiagnosticCategory,
    ExternalError,
    InputError,
)
from rdp.jobs.agibot_g2 import _execution, _freeze, _runtime, _scope, _store
from rdp.jobs.agibot_g2._inputs import snapshot
from rdp.jobs.agibot_g2._io import (
    diagnostic,
    metadata,
    reader,
    storage_diagnostic,
    warm_directory_tree,
)
from rdp.jobs.agibot_g2._plans import comparison_plan
from rdp.jobs.agibot_g2._stage import Stage, managed
from rdp.jobs.agibot_g2.evidence import FrozenEvidence, Workspace
from rdp.jobs.agibot_g2.preparation import registered_adapter_command
from rdp.jobs.agibot_g2.report import TaskJob, TaskPlan
from rdp.jobs.agibot_g2.validation import (
    remap_subset_annotations,
    revalidate,
    validate_task_output,
)
from rdp.jobs.conversion import _ingest_build, _ingest_read
from rdp.jobs.conversion.check_models import CheckReport, IngestCheckResult
from rdp.jobs.conversion.ingest_models import ConversionIngestParameters
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.datasets.types import JsonObject
from rdp.jobs.downloads._ingest_receipt import atomic_json
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite.allocation import scan_max_dataset_number
from rdp.jobs.navwrite.jobs import PreviewBuild, run_preview
from rdp.jobs.navwrite.models import NavOperation, NavPreview
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.navwrite.preview_state import diff_preview_state
from rdp.jobs.registry import JobDefinition
from rdp.jobs.types import JobProgress, RecoveryMode
from rdp.tools.registry import source_tree_sha256


def definition(
    deps: ConversionDependencies | None, nav: NavWriteDependencies | None
) -> JobDefinition:
    """使用独立类型；手工提交同样参数也不能获得报告内登记的子作业身份。"""
    return JobDefinition(
        _store.TASK,
        "World 2026 单任务入库检查",
        TaskJob,
        RecoveryMode.INTERRUPT,
        partial(_run, deps, nav),
        submission_role=Role.ADMINISTRATOR,
    )


def _tree_digest_v4(root: Path) -> str:
    """v4 快速产物指纹：核对目录身份、检查报告与所有子集 meta/info.json，跳过海量媒体目录。"""
    digest = hashlib.sha256()
    st = root.stat()
    digest.update(f"v4:{st.st_dev}:{st.st_ino}\0".encode())
    check_file = root.parent / "入库检查.json"
    if check_file.is_file():
        with reader(check_file) as stream:
            digest.update(stream.read(4 * 1024 * 1024))
    skip_dirs = frozenset({"data", "videos", "annotations", "images"})
    stack = [root]
    metas: list[tuple[str, int, int]] = []
    while stack:
        current = stack.pop()
        for entry in sorted(current.iterdir(), key=lambda p: p.name):
            if entry.is_symlink() or not entry.is_dir():
                continue
            if entry.name == "meta":
                info_path = entry / "info.json"
                if info_path.is_file() and not info_path.is_symlink():
                    ist = info_path.stat()
                    metas.append(
                        (info_path.relative_to(root).as_posix(), ist.st_size, ist.st_mtime_ns)
                    )
            elif entry.name not in skip_dirs and not entry.name.startswith("chunk-"):
                stack.append(entry)
    for rel, size_b, mtime_ns in sorted(metas):
        digest.update(f"{rel}:{size_b}:{mtime_ns}\0".encode())
    return digest.hexdigest()


def tree_digest(root: Path, *, version: int = 4) -> str:
    """按入库预览版本绑定产物；v4 仅核对目录身份、检查报告与子集 meta/info.json，避免扫万级视频文件。"""
    if version not in (1, 2, 3, 4):
        raise ValueError("不支持的产物清单版本")
    if version == 4:
        return _tree_digest_v4(root)
    digest = hashlib.sha256()
    for stamp in snapshot(root):
        digest.update(stamp.relative.encode() + b"\0")
        # v1/v2 必须重现已冻结的摘要；v3 只读全部文件元数据，兼容已保存的旧预览。
        if version == 3 or (version == 2 and stamp.size_bytes > 1024 * 1024):
            digest.update(f"{stamp.size_bytes}:{stamp.mtime_ns}\0".encode())
            continue
        with reader(root / stamp.relative) as stream:
            data = hashlib.sha256()
            while block := stream.read(1024 * 1024):
                data.update(block)
            digest.update(data.digest())
    return digest.hexdigest()


def _clean(task: TaskPlan, frozen: FrozenEvidence, work: Workspace, slot: Path) -> None:
    """执行暂存与整个预览材料分开挂载，只允许新建任务自己的产物。"""
    slot.mkdir(parents=True, exist_ok=False)
    if slot.resolve() != slot or any(
        slot.is_relative_to(r) or r.is_relative_to(slot) for r in work.readonly_roots
    ):
        raise InputError((diagnostic("执行暂存含链接"),))
    private = replace(
        work, private_root=slot, readonly_roots=(*work.readonly_roots, work.private_root)
    )
    tool = dict(frozen.tools)[task.task_key]
    stage = Stage(private, tool, partial(registered_adapter_command, workspace=private, tool=tool))
    sources = {s.relative_dir: s for s in frozen.subsets if s.task_key == task.task_key}
    out_dirs = _scope.output_subset_dirs(tuple(s.relative_dir for s in task.subsets))
    for sub in task.subsets:
        source = sources[sub.relative_dir]
        archive = _freeze.folder(work, task.task_key, sub.relative_dir)
        dest = slot / "out" / out_dirs[sub.relative_dir]
        dest.parent.mkdir(parents=True, exist_ok=True)
        report = _freeze.verify_file(archive, source)
        # _run 启动前已通过 revalidate 复核该任务子集文件集合，这里只再核对报告字节和目录存在，不重复全目录扫描。
        if (
            not source.root.is_dir()
            or hashlib.sha256(_runtime.raw(report, 64 * 1024 * 1024)).hexdigest()
            != source.verify_sha256
        ):
            raise ConflictError(
                (diagnostic("clean 前原始报告或子集变化", DiagnosticCategory.CONFLICT),)
            )
        # 沙箱内 agibot2026 clean 直接读取源子集与报告目录；启动前预热全页 READDIRPLUS 防绿联 NAS 0o000。
        warm_directory_tree(archive)
        warm_directory_tree(source.root)
        stage.invoke(
            "clean",
            {
                "source": str(source.root),
                "output": str(dest),
                "rules": str(archive / "rules.toml"),
                "report": str(report),
            },
        )
        remap_subset_annotations(source, dest, sub.episodes)
        warm_directory_tree(dest)
        stage.invoke(
            "statistics",
            {
                "source": str(source.root),
                "output": str(dest),
                "episodes": [comparison_plan(e) for e in sub.episodes],
            },
        )


def _overall(checks: tuple[tuple[str, CheckReport], ...]) -> CheckReport:
    """保留最严重子集的完整层结论；其余子集报告同时保存在永久任务记录中。"""
    worst = max((c for _, c in checks), key=lambda c: ("通过", "有警告", "不通过").index(c.result))
    return CheckReport(
        result=worst.result,
        warning_count=sum(c.warning_count for _, c in checks),
        layers=worst.layers,
    )


def _facts(frozen: FrozenEvidence, task: TaskPlan, output: Path, report: CheckReport) -> JsonObject:
    """血缘引用准确的子集及逐集原帧映射；规模从实际产物汇总。"""
    tool = dict(frozen.tools)[task.task_key]
    out_dirs = _scope.output_subset_dirs(tuple(s.relative_dir for s in task.subsets))
    metas = [metadata(output / out_dirs[s.relative_dir] / "meta/info.json") for s in task.subsets]
    meta = metas[0].copy()
    for k in ("total_frames", "total_episodes"):
        meta[k] = sum(int(str(m[k])) for m in metas)
    size = sum(f.size_bytes for f in snapshot(output))
    try:
        live_tree_sha = source_tree_sha256(tool.library_root, "agibot2026")
    except (OSError, ValueError):
        live_tree_sha = tool.tree_sha256
    recipe = {
        "name": _runtime.TOOL_NAME,
        "version": tool.version,
        "binary_sha256": tool.launcher_sha256,
        "launcher_sha256": tool.launcher_sha256,
        "source_tree_sha256": live_tree_sha,
    }
    inputs = [
        {
            "dataset_id": frozen.report.dataset_id,
            "source_id": source_id,
            "subset": s.relative_dir,
            "task": task.task_key,
            "episodes": [
                {"original": e.source_episode, "output": i, "kept": list(e.kept or ())}
                for i, e in enumerate(s.episodes)
            ],
        }
        for s in task.subsets
        for source_id in s.source_ids
    ]
    receipt = {
        "tool": recipe,
        "configuration": {
            "filename": task.robot_model,
            "sha256": tool.config_sha256,
            "content": tool.config.decode(),
        },
        "inputs": inputs,
        "exit_code": 0,
        "g2": {
            "rules_sha256": tool.rules_sha256,
            "rules": tool.rules.decode(),
            "report": frozen.report.digest,
            "depth": task.depth,
            "frames": meta["total_frames"],
            "size_bytes": size,
            "output_version": "v2.1",
        },
    }
    st = output.stat()
    return cast(
        JsonObject,
        {
            "receipt": receipt,
            "metadata": meta,
            "report": report.model_dump(mode="json"),
            "size_bytes": size,
            "dev": st.st_dev,
            "ino": st.st_ino,
        },
    )


def _run(
    deps: ConversionDependencies | None, nav: NavWriteDependencies | None, ctx: ExecutionContext
) -> None:
    """先核对服务端子作业授权；单任务错误由现有执行器记入独立终态。"""
    params = ctx.parameters
    if deps is None or nav is None or not isinstance(params, TaskJob):
        raise DefectError()
    with session_scope(deps.engine, read_only=True) as session:
        _execution.task_state(session, params, ctx.job_id, seed=False)
        frozen = _store.evidence(_store.row(session, params.preview_id))
    src = _runtime.sources(frozen.report.dataset_id, deps, frozen.report.selected_task_keys)
    work = _runtime.workspace(
        deps, src, params.preview_id, frozen.report.depth, ctx.reporter.check_cancelled
    )
    revalidate(frozen, params, deps, work, task_key=params.task_key)
    (task,) = (t for t in frozen.report.tasks if t.task_key == params.task_key and t.executable)
    value = _ingest_read.conversion(nav, ctx.job_id)
    output = value.root.path / _ingest_read.staging_relative(value)
    slot = output.parent
    if slot.resolve() != slot or any(
        slot.is_relative_to(r) or r.is_relative_to(slot) for r in work.readonly_roots
    ):
        raise InputError((diagnostic("执行暂存不独立"),))
    if output.is_symlink():
        raise InputError((diagnostic("输出暂存不能是软链接"),))
    with managed(ctx):
        if params.reuse_staging_from is None:
            _clean(task, frozen, work, slot)
            checks = validate_task_output(task, output, frozen, tool_verified=True)
        else:
            previous = _ingest_read.conversion(nav, params.reuse_staging_from)
            checks = recheck_staged_output(ctx, frozen, task, previous, output)
    ctx.reporter.tool_exit(0)
    ctx.reporter.artifact(str(output))
    _finish(ctx, nav, value, (frozen, task), checks)


def recheck_staged_output(
    context: ExecutionContext,
    frozen: FrozenEvidence,
    task: TaskPlan,
    previous: _ingest_read.Conversion,
    output: Path,
) -> tuple[tuple[str, CheckReport], ...]:
    """复验原作业已清洗的输出，合格后交给新作业原有的入库收尾。

    Args:
        context: 已通过当前单任务授权与源快照重验的受管 worker 作业上下文。
        frozen: 服务端冻结的报告及真实源证据。
        task: 该报告中唯一对应的可执行任务，包含完整的子集、保留帧及深度策略。
        previous: 从审计关联和服务端作业记录加载的原暂存所有者，同任务、同报告、同存储根。
        output: 从本作业授权引用解析出的原 out 绝对路径，不是用户传入的路径。

    Returns:
        现有 v2.1 四层检查对各子集的结论，按任务计划顺序返回，非空；
        有警告仍走原人工确认，不通过不交付入库。

    Raises:
        ConflictError: 产物归属不符或原暂存不再存在。
        InputError: 缺少子集或内容与冻结计划不符。
        ExternalError: 权限、挂载或其他 I/O 失败导致无法复验，保留原异常与路径。

    Side Effects:
        只读复验旧产物，逐子集沿用现有比较和四层检查，不假定日志代表完成。
        不执行 clean、标注重写或统计修复，不增加内容哈希或媒体副本。复验不移动目录；
        仅现有入库作业在最终发布时移动一次。复验期间不得与暂存清理并发。

    Time Semantics:
        复验只运行一次，沿用受管取消和期限，不在数据库写事务中读 NAS。
    """
    original = previous.record
    if (
        original.type_name != _store.TASK
        or original.parameters.get("digest") != frozen.report.digest
        or original.parameters.get("task_key") != task.task_key
        or original.parameters.get("preview_id") != int(frozen.report.preview_id)
        or output != previous.root.path / "暂存/转换" / str(original.job_id) / "out"
    ):
        raise ConflictError(
            (diagnostic("暂存不属于同一份冻结报告的同一任务", DiagnosticCategory.CONFLICT),)
        )
    context.reporter.check_cancelled()
    try:
        output.stat()
        return validate_task_output(task, output, frozen, tool_verified=True)
    except FileNotFoundError as error:
        raise ConflictError(
            (
                diagnostic(
                    f"原暂存或其必要文件不存在：{error.filename or output}",
                    DiagnosticCategory.CONFLICT,
                ),
            )
        ) from error
    except OSError as error:
        raise ExternalError((storage_diagnostic(str(error)),)) from error


def _finish(
    ctx: ExecutionContext,
    nav: NavWriteDependencies,
    value: _ingest_read.Conversion,
    plan: tuple[FrozenEvidence, TaskPlan],
    checks: tuple[tuple[str, CheckReport], ...],
) -> None:
    """落盘四层报告，准备同根无覆盖移动；警告只生成人工确认预览。"""
    frozen, task = plan
    job_params = ctx.parameters
    if not isinstance(job_params, TaskJob):
        raise DefectError()
    target_subdir = job_params.target_subdir or f"转换/{task.proposed_dir}"
    params = ConversionIngestParameters(
        conversion_job_id=ctx.job_id,
        dataset_name=task.proposed_dir,
        target_subdir=target_subdir,
        automatic=True,
    )
    output = value.root.path / _ingest_read.staging_relative(value)
    report = _overall(checks)
    facts = _facts(frozen, task, output, report)
    facts["checked_at"] = ctx.clock.now().strftime("%Y-%m-%dT%H:%M:%SZ")
    atomic_json(output.parent / "转换回执.json", json.dumps(facts["receipt"], ensure_ascii=False))
    atomic_json(output.parent / "入库检查.json", report.model_dump_json())
    saved_preview: NavPreview | None = None
    if report.result != "不通过":
        digest = tree_digest(output, version=4)
        with session_scope(nav.rescan.engine, read_only=True) as session:
            exec_state = _execution.task_state(session, job_params, ctx.job_id, seed=False)
        existing_id = next(iter(exec_state.datasets.values()), None)
        batch = _ingest_build.BatchTarget(
            preview_id=job_params.preview_id,
            task_key=task.task_key,
            task_display_name=task.proposed_dir or task.task_key,
            existing_dataset_id=existing_id,
        )

        def build(checkpoint: Callable[[], None]) -> PreviewBuild:
            result = _ingest_build.build_batch(nav, params, (value, facts), batch, checkpoint)
            return replace(
                result,
                parameters={
                    **result.parameters,
                    "output_digest": digest,
                    "output_digest_version": 4,
                    "g2_facts": facts,
                },
            )

        saved_preview = run_preview(ctx, nav, build)
    # 简化流程：G2 四层检查无硬错误（通过或仅有非阻断警告）且目标位置空闲时默认自动入库，
    # 警告明细仍完整保存在入库检查报告和来源血缘中；硬错误（不通过）继续停留在暂存区。
    auto_ready = (
        report.result != "不通过"
        and saved_preview is not None
        and not bool(saved_preview.parameters.get("default_occupied", False))
    )
    ctx.reporter.report(
        JobProgress(
            stage_index=1,
            stage_count=1,
            stage_name="入库检查",
            done=1,
            total=1,
            unit="任务",
            warning_count=report.warning_count,
            failed_items=int(report.result == "不通过"),
            total_items=1,
            ingest_check=IngestCheckResult(
                conversion_job_id=ctx.job_id,
                report=report,
                size_bytes=int(str(facts["size_bytes"])),
                automatic_ready=auto_ready,
            ),
        )
    )
    with session_scope(nav.rescan.engine) as session:
        state = _execution.task_state(session, job_params, ctx.job_id, seed=True)
        _execution.save(
            session, state.model_copy(update={"checks": {**state.checks, str(ctx.job_id): checks}})
        )


def prepare_ingest(
    nav: NavWriteDependencies,
    ctx: ExecutionContext,
    value: _ingest_read.Conversion,
    preview: NavPreview,
) -> NavPreview:
    """写入前复验产物；同批先有兄弟入库时自动切换为追加到同一派生数据集，否则仅按需重算编号。"""
    output = value.root.path / _ingest_read.staging_relative(value)
    version = preview.parameters.get("output_digest_version", 1)
    if (
        type(version) is not int
        or version not in (1, 2, 3, 4)
        or tree_digest(output, version=version) != preview.parameters.get("output_digest")
    ):
        raise InputError((diagnostic("任务产物与检查时不同，请重新预览"),))
    task_params = TaskJob.model_validate(value.record.parameters)
    with session_scope(nav.rescan.engine, read_only=True) as session:
        exec_state = _execution.task_state(session, task_params, value.record.job_id, seed=False)
    existing_id = next(iter(exec_state.datasets.values()), None)
    checkpoint = ctx.reporter.check_cancelled
    changes = diff_preview_state(nav.rescan.nav_root, preview.plan.state, checkpoint=checkpoint)
    needs_rebuild = False
    if existing_id is not None:
        needs_rebuild = (
            preview.plan.operation is not NavOperation.CONSOLIDATE_TASK_DATASETS
            or preview.plan.dataset_ids != (existing_id,)
            or bool(changes)
        )
    else:
        state = preview.plan.state.new_dataset
        needs_rebuild = (
            state is None
            or state.max_number != scan_max_dataset_number(nav.rescan.nav_root)
            or bool(changes)
        )
    if needs_rebuild:
        options = ConversionIngestParameters.model_validate(preview.parameters["input"])
        facts = cast(JsonObject, preview.parameters["g2_facts"])
        batch = _ingest_build.BatchTarget(
            preview_id=task_params.preview_id,
            task_key=task_params.task_key,
            task_display_name=options.dataset_name or task_params.task_key,
            existing_dataset_id=existing_id,
        )
        built = _ingest_build.build_batch(nav, options, (value, facts), batch, checkpoint)
        if any(built.parameters[k] != preview.parameters[k] for k in ("move", "input", "check")):
            raise ConflictError((diagnostic("入库预览状态变化", DiagnosticCategory.CONFLICT),))
        preview = preview.model_copy(
            update={
                "plan": built.plan,
                "report": built.report,
                "parameters": {
                    **preview.parameters,
                    "fields": built.parameters["fields"],
                    "batch_source_id": built.parameters["batch_source_id"],
                    "batch_dataset_id": built.parameters["batch_dataset_id"],
                    "batch_dataset_name": built.parameters["batch_dataset_name"],
                },
            }
        )

    def saved(session: Session) -> None:
        params = TaskJob.model_validate(value.record.parameters)
        state = _execution.task_state(session, params, value.record.job_id, seed=True)
        datasets = {**state.datasets, str(value.record.job_id): preview.plan.dataset_ids[0]}
        _execution.save(session, state.model_copy(update={"datasets": datasets}))

    ctx.save_on_success(saved)
    return preview

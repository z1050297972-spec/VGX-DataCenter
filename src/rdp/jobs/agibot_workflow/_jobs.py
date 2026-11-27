"""工作流作业参数及 Alpha 执行器；独立子作业只认整份确认事务写下的编号。"""

import hashlib
import json
import logging
import shutil
from dataclasses import asdict
from functools import partial
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import event
from sqlalchemy.orm import Session

from rdp.accounts.types import Role
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import DefectError, InputError
from rdp.jobs.agibot_alpha import _host
from rdp.jobs.agibot_alpha.worker import preview_alpha
from rdp.jobs.agibot_workflow import _identity, _publication, _record
from rdp.jobs.agibot_workflow.edits import (
    EditIntervalsBody,
    TargetDir,
    TaskSelection,
    refreeze_intervals,
)
from rdp.jobs.agibot_workflow.freeze import ReportRef, verify_child
from rdp.jobs.agibot_workflow.report import DepthPolicy, TaskPlan, WorkflowReport
from rdp.jobs.cleaning.records import CleaningPreviewRow
from rdp.jobs.conversion._output_storage import select_root
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.errors import JobCancelledError
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite.errors import nav_conflict_error
from rdp.jobs.registry import JobDefinition, StorageUse
from rdp.jobs.storage import check_storage_before_job
from rdp.jobs.types import ConversionResult, JobProgress, RecoveryMode


class _Parameters(BaseModel):
    """只接受封闭的作业参数，拒绝客户端隐式类型变换。"""

    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class Preview(_Parameters):
    """整份预览只有登记标识、显式深度及可选暂存根。"""

    dataset_id: str = Field(min_length=1)
    depth: DepthPolicy
    task_ids: TaskSelection | None = None
    output_root: str | None = Field(default=None, min_length=1)
    auto_confirm: bool | None = None
    target_dir: TargetDir | None = None


class Confirm(_Parameters):
    """无任务清单和源路径的确认引用，可附带输出根和目标目录。"""

    preview_job_id: int = Field(ge=1)
    report_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    output_root: str | None = Field(default=None, min_length=1)
    target_dir: TargetDir | None = None


class Edit(EditIntervalsBody):
    """在整份预览上替换指定原集的裁剪。"""

    preview_job_id: int = Field(ge=1)


class Child(Confirm):
    """仅系统可执行；所有字段另与服务端已确认计划逐项重验。"""

    dataset_id: str
    task_id: str
    dataset_name: str
    target_subdir: str | None = None
    output_format: Literal["v2.1"] = "v2.1"


def _execute(deps: ConversionDependencies | None, context: ExecutionContext) -> None:
    """按已登记参数类型派发到预览、整份确认或独立任务。"""
    if deps is None:
        raise DefectError()
    p = context.parameters
    if isinstance(p, Edit) or (isinstance(p, Confirm) and not isinstance(p, Child)):
        # 短写事务只登记作业归属；昂贵的重验、规划及外部进程均不占 SQLite 写锁。
        with session_scope(deps.engine) as session:
            _record.reserve(session, p.preview_job_id, p.report_sha256, context.job_id)
    if isinstance(p, Preview):
        with session_scope(deps.engine, read_only=True) as session:
            scope = _identity.scope(session, p.dataset_id, deps, p.task_ids)
        try:
            preview_alpha(deps, context, scope, p.depth, p.task_ids)
        except JobCancelledError:
            _cleanup_cancelled_preview(deps, context.job_id, p.output_root)
            raise
    elif isinstance(p, Edit):
        refreeze_intervals(deps, context, ReportRef(p.preview_job_id, p.report_sha256), p.edits)
    elif isinstance(p, Child):
        _child(deps, context, p)
    elif isinstance(p, Confirm):
        from rdp.jobs.agibot_workflow.tasks import execute_confirmed

        ref = ReportRef(p.preview_job_id, p.report_sha256)
        with session_scope(deps.engine, read_only=True) as session:
            report, _ = _record.read(session, ref.preview_job_id)
        _host.check_storage(
            _host.Run(
                deps, context, report.source, report.depth, _identity.base(deps, ref.preview_job_id)
            )
        )
        execute_confirmed(deps, context, ref, output_root=p.output_root, target_dir=p.target_dir)
    else:
        raise DefectError()


def definitions(deps: ConversionDependencies | None) -> tuple[JobDefinition, ...]:
    """Web 和 worker 共享参数验证；无 worker 依赖时绝不运行。"""
    return tuple(
        JobDefinition(
            key,
            name,
            model,
            RecoveryMode.INTERRUPT,
            partial(_execute, deps),
            submission_role=Role.ADMINISTRATOR,
        )
        for key, name, model in (
            (_record.PREVIEW, "AgiBot 工作流预览", Preview),
            (_record.CONFIRM, "AgiBot 整份确认", Confirm),
            (_record.EDIT, "AgiBot 区间调整", Edit),
            (_record.CHILD, "AgiBot 任务转换", Child),
        )
    )


_LOGGER = logging.getLogger(__name__)


def _cleanup_cancelled_preview(
    deps: ConversionDependencies, preview_job_id: int, output_root: str | None
) -> None:
    """取消 Alpha 预览时清理单次作业暂存目录（保留共享 _cache 供后续预览复用），异常须留日志。"""
    try:
        stage = _identity.base(deps, preview_job_id, output_root)
        if stage.exists() and not stage.is_symlink() and stage.resolve() == stage:
            shutil.rmtree(stage)
    except (OSError, InputError) as error:
        _LOGGER.warning(
            "取消预览 #%s 后清理暂存失败，可安全手动删除暂存目录：%s", preview_job_id, error
        )


def enqueue(
    session: Session,
    run: _host.Run,
    ref: ReportRef,
    report: WorkflowReport,
    destination: tuple[str | None, str | None] = (None, None),
) -> None:
    """在确认成功事务内记录子作业及其授权，取消、回滚均不会启动部分批次。"""
    from rdp.jobs._followups import enqueue_system

    row = session.get(CleaningPreviewRow, ref.preview_job_id)
    if row is None:
        raise DefectError()
    if row.report["sha256"] != ref.report_sha256:
        raise nav_conflict_error("ALPHA_CONFIRM", "编辑已更新报告，请刷新后确认")
    if "children" in row.report:
        return
    definition = definitions(run.deps)[-1]
    output_root, target_dir = destination
    root = select_root(run.deps.roots, output_root)
    parent = target_dir or "转换"
    children: dict[str, int] = {}
    for task in report.tasks:
        if task.task_id in report.executable_ids:
            p: dict[str, object] = {
                **asdict(ref),
                "dataset_id": report.source.dataset_id,
                "task_id": task.task_id,
                "dataset_name": task.output_dir,
                "output_root": root.name,
                "target_subdir": f"{parent}/{task.output_dir}",
                "output_format": "v2.1",
            }
            children[task.task_id] = enqueue_system(
                session, definition, p, run.context.clock.now()
            ).job_id

    # SQLite 是提交点。事务回滚时 pending 不授权执行，Web 永远只读 SQLite。
    def publish(_: Session) -> None:
        with _publication.locked(run.base):
            _publication.finish_confirmation(run.base, ref.report_sha256)

    event.listen(session, "after_commit", publish, once=True)
    row.report = {**row.report, "children": children, "confirmed": ref.report_sha256}


def _child(deps: ConversionDependencies, ctx: ExecutionContext, p: Child) -> None:
    """验证子作业归属与整份报告，再在私有暂存转换一个任务。"""
    ref = ReportRef(p.preview_job_id, p.report_sha256)
    with session_scope(deps.engine, read_only=True) as session:
        report, _ = _record.read(session, ref.preview_job_id)
        if _record.children(session, p.preview_job_id).get(p.task_id) != ctx.job_id:
            raise nav_conflict_error("ALPHA_CHILD", "非整份确认创建的子作业")
    base = _identity.base(deps, ref.preview_job_id)
    run = _host.Run(deps, ctx, report.source, report.depth, base)
    _host.check_storage(run)
    # 确认关口已完成全盘源清单复验；单子任务启动只做本任务级冻结身份、工具启动器/配方及计划校验，避免重复全盘扫源。
    report = verify_child(deps, ref, report.source, p.task_id)
    task = next(t for t in report.tasks if t.task_id == p.task_id)
    root = select_root(deps.roots, p.output_root)
    if deps.storage is not None:
        check_storage_before_job(
            (StorageUse(root.name, True),),
            checker=deps.storage,
            checkpoint=ctx.reporter.check_cancelled,
        )
    if (p.dataset_name, p.dataset_id, p.output_root) != (
        task.output_dir,
        report.source.dataset_id,
        root.name,
    ) or not task.native_plan_sha256:
        raise nav_conflict_error("ALPHA_CHILD", "任务归属、拟名或落点不符")
    stage = root.path / "暂存/转换" / str(ctx.job_id)
    if stage.resolve() != stage or any(
        stage.is_relative_to(v) for v in _identity.paths(deps, report.source).values()
    ):
        raise nav_conflict_error("ALPHA_STAGE", "暂存路径不安全")
    stage.mkdir(parents=True, exist_ok=False)
    plan = base / "plans" / f"{p.task_id}.json"
    product = Path(
        run.invoke(
            "convert", stage / "convert", plan=str(plan), plan_sha256=task.native_plan_sha256
        )
    )
    output = stage / "out"
    product.rename(output)
    run.invoke("verify", stage / "verify", plan=str(plan), output=str(output))
    _finish(run, task, ref, output, report)


def _read_rules_text(run: _host.Run, task: TaskPlan) -> str:
    """优先经重试读取本预览暂存的规则文件；NFS 异常时按摘要回退核验本地登记包，避免收尾丢成果。"""
    rules_name = task.robot_model + ".cleaning.toml"
    try:
        data = _identity.read_bytes_retry(run.base / "recipes" / rules_name)
    except OSError:
        tool = _identity.tool(run.deps)
        data = _identity.recipes(run.deps, tool)[rules_name]
    if hashlib.sha256(data).hexdigest() != task.rules_sha256:
        raise ValueError("清洗规则摘要与冻结任务不符")
    return data.decode("utf-8")


def _finish(
    run: _host.Run, task: TaskPlan, ref: ReportRef, output: Path, report: WorkflowReport
) -> None:
    """把逐帧核验结果、源与配置身份绑定到供入库读取的回执。"""
    info = json.loads((output / "meta/info.json").read_bytes())
    tool = _identity.tool(run.deps)
    if tool.manifest is None:
        raise DefectError()
    product_digest, _ = _identity.manifest({"out": output}, legacy=report.manifest_version == 1)
    sources = _identity.paths(run.deps, run.source)
    kept_episodes = [e.source_episode_id for e in task.episodes if not e.blockers]
    excluded_episodes = [e.source_episode_id for e in task.episodes if e.blockers]
    receipt = {
        "job_id": run.context.job_id,
        "exit_code": 0,
        "tool": {
            "name": tool.name,
            "version": tool.manifest.tool.version,
            "binary_sha256": tool.fingerprint,
            "launcher_sha256": tool.manifest.program.sha256,
            "source_tree_sha256": tool.actual_tree_sha256 or tool.manifest.program.tree_sha256,
        },
        "configuration": {
            "filename": task.robot_model + ".toml",
            "sha256": task.config_sha256,
            "content": task.config_text,
        },
        "inputs": [
            {"dataset_id": run.source.dataset_id, "source_id": s, "path": str(path)}
            for s, path in sources.items()
        ],
        "workflow": {
            **asdict(ref),
            "task_id": task.task_id,
            "output_name": task.output_dir,
            "depth": run.depth,
            "product_sha256": product_digest,
            "plan_sha256": task.native_plan_sha256,
            "rules_sha256": task.rules_sha256,
            "rules": _read_rules_text(run, task),
            "original_episodes": kept_episodes,
            "excluded_episodes": excluded_episodes,
            "status": "verified",
        },
    }
    path = output.parent / "转换回执.json"
    path.write_bytes(_identity.canonical(receipt))
    conversion = ConversionResult(
        total_episodes=info["total_episodes"],
        total_frames=info["total_frames"],
        codebase_version="v2.1",
        output_path=str(output),
        receipt_sha256=_identity.file_digest(path),
    )
    run.context.reporter.artifact(str(output))
    run.context.reporter.artifact(str(path))
    run.context.reporter.report(
        JobProgress(
            stage_index=1,
            stage_count=1,
            stage_name="逐帧核验完成",
            done=1,
            total=1,
            unit="任务",
            total_items=1,
            failed_items=0,
            warning_count=0,
            conversion=conversion,
        )
    )

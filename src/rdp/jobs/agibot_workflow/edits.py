"""Alpha 人工裁剪的提交契约和 worker 重冻结入口。Web 只传帧号及报告引用。"""

import hashlib
import json
import os
import shutil
from dataclasses import replace
from functools import partial
from pathlib import Path, PurePosixPath
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from sqlalchemy import event
from sqlalchemy.orm import Session

from rdp.infra.db.connection import session_scope
from rdp.infra.db.validation import invalid_field
from rdp.jobs.agibot_alpha import _host
from rdp.jobs.agibot_workflow import _identity, _publication, _record, freeze
from rdp.jobs.agibot_workflow.freeze import ReportRef
from rdp.jobs.agibot_workflow.report import TaskPlan, WorkflowReport
from rdp.jobs.cleaning.records import CleaningPreviewRow
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.errors import JobInputError
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite.errors import nav_conflict_error

# JSON 数组进入 FastAPI 后是 list，仅容器允许转换，端点和编号仍严格检查类型。
type TaskId = Annotated[str, Field(strict=True, pattern=r"^[0-9]+$")]
type FrameNumber = Annotated[int, Field(strict=True)]
type CutRange = Annotated[tuple[FrameNumber, FrameNumber], Field(strict=False)]


def _unique(tasks: tuple[str, ...]) -> tuple[str, ...]:
    """保持请求次序并拒绝重复编号。"""
    if len(tasks) != len(set(tasks)):
        raise ValueError("任务编号不能重复")
    return tasks


type TaskSelection = Annotated[
    tuple[TaskId, ...],
    Field(strict=False, min_length=1, json_schema_extra={"uniqueItems": True}),
    AfterValidator(_unique),
]


def _target_dir(value: str) -> str:
    """校验用户指定的同根相对目标目录，拒绝绝对路径、上级引用和反斜杠。"""
    if (
        not value
        or value.strip() != value
        or value in (".", "..")
        or "\x00" in value
        or "\\" in value
        or PurePosixPath(value).is_absolute()
        or ".." in PurePosixPath(value).parts
        or PurePosixPath(value).as_posix() != value
    ):
        raise ValueError("目标路径必须是非空且不含越界或反斜杠的规范相对路径")
    return value


type TargetDir = Annotated[str, Field(strict=True, min_length=1), AfterValidator(_target_dir)]


class EpisodeIntervalEdit(BaseModel):
    """替换单集的全部裁剪区间，空数组表示保留整集。

    Attributes:
        task_id: 登记观测任务的十进制编号。
        source_episode_id: 原始集的十进制编号。
        cut_ranges: 在裁前时间轴上按首帧递增、不重叠的零基整数闭区间。
    """

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)
    task_id: TaskId
    source_episode_id: TaskId
    cut_ranges: Annotated[tuple[CutRange, ...], Field(strict=False)]


class EditIntervalsBody(BaseModel):
    """管理员提交的整批区间替换，任一项失败则原报告继续有效。

    Attributes:
        report_sha256: 用户实际看到的报告的 64 位小写十六进制摘要。
        edits: 至少一集；同一任务的同一原集最多出现一次。
    """

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)
    report_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    edits: Annotated[tuple[EpisodeIntervalEdit, ...], Field(strict=False, min_length=1)]


def refreeze_intervals(
    deps: ConversionDependencies,
    context: ExecutionContext,
    ref: ReportRef,
    edits: tuple[EpisodeIntervalEdit, ...],
) -> None:
    """重验预览身份并发布一整批人工编辑后的计划与报告。

    Args:
        deps: worker 的数据库、登记工具和存储根。
        context: 当前编辑作业的成功事务、取消检查与诊断接口。
        ref: 预览作业号和用户所见的旧报告摘要。
        edits: 非空的原集替换清单，每项须属于可执行任务，端点单位为原帧。

    Returns:
        无；作业成功后由原预览的报告接口返回新摘要。

    Raises:
        ConflictError: 摘要、工具、配置、源、准备结果或计划有变化，或报告已经确认。
        JobInputError: 目标重复、阻断、不存在，或区间违反冻结规则。

    Side Effects:
        沙箱在编辑作业私有目录生成候选计划；成功事务发布计划、清单、报告及其 SQLite 投影。
        失败、中断和取消保留上一份有效冻结件，不产生子作业。

    Time Semantics:
        与同一预览的其他编辑和确认互斥；发布时再次核对旧摘要及确认状态。
    """
    base = _identity.base(deps, ref.preview_job_id)
    with session_scope(deps.engine, read_only=True) as session:
        original, _ = _record.read(session, ref.preview_job_id)
    run = _host.Run(deps, context, original.source, original.depth, base)
    _host.check_storage(run)
    with _publication.locked(base):
        with session_scope(deps.engine, read_only=True) as session:
            report = _editable(session, ref, base)
            current = _identity.scope(
                session, report.source.dataset_id, deps, report.selected_task_ids
            )
        if (
            report.source != current
            or _identity.file_digest(base / "report.json") != ref.report_sha256
        ):
            problem = nav_conflict_error("ALPHA_EDIT", "登记或冻结报告已变化，请重新预览")
            raise problem
        # 只在锁内固定计划 inode；后续的沙箱、清单扫描和进度写入不能持有发布锁。
        stage = base / "work" / f"edit-{context.job_id}"
        stage.mkdir()
        shutil.copytree(base / "plans", stage / "plans", copy_function=os.link)
    _verify(deps, report)
    grouped: dict[str, dict[str, tuple[tuple[int, int], ...]]] = {}
    allowed = {
        (task.task_id, ep.source_episode_id)
        for task in report.tasks
        if task.task_id in report.executable_ids and not task.blockers
        for ep in task.episodes
        if not ep.blockers
    }
    for edit in edits:
        items = grouped.setdefault(edit.task_id, {})
        if (
            edit.task_id,
            edit.source_episode_id,
        ) not in allowed or edit.source_episode_id in items:
            raise JobInputError(
                invalid_field("edits", "无重复且属于可执行任务的未阻断原集").diagnostics
            )
        items[edit.source_episode_id] = edit.cut_ranges
    _stage(run, ref, report, grouped)


def _verify(deps: ConversionDependencies, report: WorkflowReport) -> None:
    """归档、登记规则或准备件变化会令整份编辑过期。"""
    try:
        freeze.check_snapshot(deps, report)
    except (ValueError, OSError, KeyError) as error:
        raise nav_conflict_error("ALPHA_EDIT", f"{error}，请重新预览") from error


def _editable(session: Session, ref: ReportRef, base: Path) -> WorkflowReport:
    """恢复前次中断后再比对摘要，旧编辑作业不能覆盖新确认或新计划。"""
    report, digest = _record.read(session, ref.preview_job_id)
    _publication.recover(base, digest)
    if (
        ref.report_sha256 != digest
        or _record.confirmed(session, ref.preview_job_id)
        or (base / "confirmed").exists()
    ):
        raise nav_conflict_error("ALPHA_EDIT", "报告已确认或摘要已变化，请刷新报告")
    return report


def _stage(
    run: _host.Run,
    ref: ReportRef,
    report: WorkflowReport,
    grouped: dict[str, dict[str, tuple[tuple[int, int], ...]]],
) -> None:
    """按任务生成候选件，复用未编辑任务的只读计划，暂不动原冻结目录。"""
    base = run.base
    stage = base / "work" / f"edit-{run.context.job_id}"
    tasks: list[TaskPlan] = []
    for task in report.tasks:
        if task.task_id not in grouped:
            tasks.append(task)
            continue
        relative = Path("plans") / f"{task.task_id}.json"
        candidate = Path(
            run.invoke(
                "apply_edits",
                stage / task.task_id,
                plan=str(stage / relative),
                cuts=grouped[task.task_id],
            )
        )
        if candidate != stage / task.task_id / f"{task.task_id}.json":
            raise ValueError("候选计划位置不符")
        candidate.replace(stage / relative)
        native = json.loads((stage / relative).read_bytes())
        tasks.append(
            replace(
                task,
                episodes=_host.project_episodes(run, native),
                after_frames=native["total_frames"],
                native_plan_sha256=_identity.file_digest(stage / relative),
            )
        )
    roots = {**freeze.snapshot_roots(run.deps, report), "plans": stage / "plans"}
    dest = stage / "manifest.jsonl"
    if report.manifest_version == 3:
        digest = _identity.input_manifest(
            roots, report.depth, dest=dest, plans_root=base / "plans"
        ).sha256
    else:
        digest, _ = _identity.manifest(
            roots, dest, plans_root=base / "plans", legacy=report.manifest_version == 1
        )
    # 不能把编辑执行期间改变的源混入新身份。
    _verify(run.deps, report)
    updated = replace(report, tasks=tuple(tasks), input_sha256=digest)
    value = _record.REPORT.dump_python(updated, mode="json")
    data = _identity.canonical(value)
    (stage / "report.json").write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    intent = {
        "old": ref.report_sha256,
        "new": digest,
        "job": run.context.job_id,
        "tasks": sorted(grouped),
    }
    with _publication.locked(base):
        with session_scope(run.deps.engine, read_only=True) as session:
            _editable(session, ref, base)
        marker = stage / "intent"
        marker.write_bytes(_identity.canonical(intent))
        marker.replace(base / ".publishing")
    run.context.save_on_success(partial(_publish, run=run, ref=ref, value=value, digest=digest))


def _publish(
    session: Session, *, run: _host.Run, ref: ReportRef, value: dict[str, object], digest: str
) -> None:
    """仅在终态事务提交后切换冻结件，取消或 SQLite 写入失败时旧文件始终有效。"""
    row = session.get(CleaningPreviewRow, ref.preview_job_id)
    if (
        row is None
        or row.report["sha256"] != ref.report_sha256
        or row.report.get("operation") != run.context.job_id
    ):
        raise ValueError("编辑作业失去预览操作归属")
    row.report = {**row.report, "value": value, "sha256": digest}

    def finish(_committed_session: Session) -> None:
        # 另一进程可能已按提交后的摘要补完了发布；同一把锁内重新读取真实提交点。
        with _publication.locked(run.base):
            with session_scope(run.deps.engine, read_only=True) as current:
                _, committed = _record.read(current, ref.preview_job_id)
            _publication.recover(run.base, committed)

    event.listen(session, "after_commit", finish, once=True)

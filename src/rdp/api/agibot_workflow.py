"""数据集详情的受管工作流契约；Web 只读索引和报告，写操作交给管理员与 worker。"""

import re
from pathlib import PurePosixPath
from typing import Annotated, cast

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from rdp.api._account_context import identity
from rdp.api._job_views import response
from rdp.api.account_auth import get_admin_context, get_authenticated_context
from rdp.api.account_schemas import AccountId
from rdp.api.database import get_read_session
from rdp.api.job_schemas import JobResponse
from rdp.api.jobs import JobContext
from rdp.infra.db.connection import session_scope
from rdp.infra.db.validation import invalid_field
from rdp.jobs.agibot_workflow import _record
from rdp.jobs.agibot_workflow.edits import EditIntervalsBody, TargetDir, TaskSelection
from rdp.jobs.agibot_workflow.report import DepthPolicy, WorkflowReport
from rdp.jobs.agibot_workflow.tasks import TaskOutcome, task_statuses
from rdp.jobs.datasets.models import DatasetRow, DocumentRow, SourceRow
from rdp.jobs.errors import JobInputError
from rdp.jobs.models import JobRow
from rdp.jobs.navwrite.errors import nav_conflict_error
from rdp.jobs.service import JobRequest

router = APIRouter(
    prefix="/api/agibot-workflows",
    tags=["agibot-workflows"],
    dependencies=[Depends(get_authenticated_context)],
)
ReadSession = Annotated[Session, Depends(get_read_session, scope="function")]


class PreviewBody(BaseModel):
    """预览登记的全部任务或指定任务，并显式选择深度策略。

    Attributes:
        model_config: 严格校验，禁用额外字段和原地修改。
        task_ids: 省略或 null 表示全量，否则为非空且无重复的十进制任务号数组。
        depth: 必填 keep 或 remove；未选、null 或其他字符串均拒绝。
        output_root: 可选目标可写存储根名称；省略时使用首个登记可写根。
        auto_confirm: 预览完成且存在可执行任务时是否自动提交整份确认，默认 False。
        target_dir: 自动确认时的同根相对目标目录；省略时默认「转换」。
    """

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    depth: DepthPolicy
    task_ids: TaskSelection | None = None
    output_root: str | None = Field(default=None, min_length=1)
    auto_confirm: bool | None = None
    target_dir: TargetDir | None = None


class ConfirmBody(BaseModel):
    """确认路径标识服务端预览作业，正文只接受用户实际看到的摘要与目标落点。

    Attributes:
        model_config: 拒绝包括自造报告或部分选择在内的额外参数。
        report_sha256: 整份报告的 64 位小写十六进制 SHA-256。
        output_root: 可选输出可写存储根名称；省略时沿用默认可写根。
        target_dir: 可选目标根目录（所选存储根内相对路径），默认「转换」。
    """

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    report_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    output_root: str | None = Field(default=None, min_length=1)
    target_dir: TargetDir | None = None


class ReportView(BaseModel):
    """已完成报告的只读详情，避免将原生工具指令发往客户端再回传。

    Attributes:
        confirmed: 该版本已由 worker 确认，禁止进一步编辑。
        report: 全部适用任务、原集、配置、计划和阻断原因。
        report_sha256: 实际展示的服务端封存报告摘要。
    """

    report: WorkflowReport
    report_sha256: str
    confirmed: bool = False


@router.post(
    "/datasets/{dataset_id}/preview", status_code=201, dependencies=[Depends(get_admin_context)]
)
def submit_preview(context: JobContext, dataset_id: str, body: PreviewBody) -> JobResponse:
    """从已登记数据集详情提交受管预览，Web 不解析存储布局。

    Args:
        context: 已认证管理员的作业提交上下文。
        dataset_id: 详情路径的登记标识，由服务端解析全部适用来源。
        body: 显式深度策略和可选的任务号清单。

    Returns:
        已排队的预览作业，不是可确认报告。

    Raises:
        JobInputError: 数据集不适用、未登记或正文违反契约。
        AuthorizationError: 操作者无提交权限。

    Side Effects:
        通过现有作业服务提交并审计，不启动工具。

    Time Semantics:
        仅记录提交 UTC 时间，不以提交时间绑定源文件状态。
    """
    with session_scope(context.service.engine, read_only=True) as session:
        entry = _entry(session, dataset_id)
        if not session.scalar(
            select(SourceRow.source_id)
            .where(
                SourceRow.entry_path == entry,
                SourceRow.format.in_(("agibot_native", "archives", "hdf5")),
            )
            .limit(1)
        ):
            raise JobInputError(invalid_field("dataset_id", "具有适用来源的登记数据集").diagnostics)
    return _submit(
        context,
        _record.PREVIEW,
        {"dataset_id": dataset_id, **body.model_dump(mode="json", exclude_none=True)},
    )


def _entry(session: Session, dataset_id: str) -> str:
    """从 SQLite 核对数据集与规范入口，不解析实际文件路径。"""
    dataset = session.get(DatasetRow, dataset_id)
    if not dataset or dataset.name != "agibot_world_alpha" or not dataset.canonical_entry_path:
        raise JobInputError(invalid_field("dataset_id", "已登记的 Alpha 数据集").diagnostics)
    return dataset.canonical_entry_path


@router.get("/{preview_job_id}/report")
def read_report(context: JobContext, session: ReadSession, preview_job_id: AccountId) -> ReportView:
    """读取授权可见的完整报告，准备进度不冒充冻结报告。

    Args:
        context: 已登录账号的详情上下文。
        session: 当前请求的只读数据库会话。
        preview_job_id: 路径上的规范十进制预览作业编号。

    Returns:
        服务端持久化的整份投影及摘要，不重算计划。

    Raises:
        JobNotFoundError: 作业不存在、不可见或还没有封存报告。

    Side Effects:
        只查询服务端报告记录，不触碰源和暂存数据。

    Time Semantics:
        返回冻结时的快照，不承诺仍可执行。
    """
    report, digest = _record.read(session, _id(preview_job_id))
    return ReportView(
        report=report,
        report_sha256=digest,
        confirmed=_record.confirmed(session, _id(preview_job_id)),
    )


@router.post(
    "/{preview_job_id}/confirm", status_code=201, dependencies=[Depends(get_admin_context)]
)
def submit_confirmation(
    context: JobContext, session: ReadSession, preview_job_id: AccountId, body: ConfirmBody
) -> JobResponse:
    """提交整份报告的确认请求，不直接授予转换或警告入库权限。

    Args:
        context: 已认证管理员的提交与审计上下文。
        session: 当前请求只读事务，用于核对报告存在、摘要及可执行任务列表。
        preview_job_id: 服务端已封存的预览作业编号文本。
        body: 用户看到的整份报告摘要，无工具参数。

    Returns:
        受管确认核验作业；入队不等于已确认，worker 重验成功后才可执行。

    Raises:
        ConflictError: 未就绪、零可执行任务、失效或摘要不符，要求重新预览。
        AuthorizationError: 当前用户无确认权限。

    Side Effects:
        只通过现有服务提交作业和审计，不在 Web 读取文件、发布或覆盖入库警告。

    Time Semantics:
        此次请求检查存库状态；worker 确认时与执行前独立采集实际身份。
    """
    report, digest = _record.read(session, _id(preview_job_id))
    if digest != body.report_sha256 or not report.executable_ids:
        failure = nav_conflict_error("ALPHA_CONFIRM", "摘要不符或无可执行任务，请重新预览")
        raise failure
    return _submit(
        context,
        _record.CONFIRM,
        {
            "preview_job_id": int(preview_job_id),
            **body.model_dump(mode="json", exclude_none=True),
        },
    )


def _id(value: str) -> int:
    """把十进制路径编号限制在 SQLite 可表示的范围。"""
    number = int(value)
    if number > 2**63 - 1:
        raise JobInputError(invalid_field("preview_job_id", "合法的作业编号").diagnostics)
    return number


def _submit(context: JobContext, key: str, parameters: dict[str, object]) -> JobResponse:
    """用请求身份提交作业，按账号角色投影结果。"""
    account = context.account
    who = identity(account)
    return response(
        context.service.submit(JobRequest(who, account.now, account.audit), key, parameters),
        role=who.account.role,
    )


@router.get("/{preview_job_id}/tasks")
def _statuses(session: ReadSession, preview_job_id: AccountId) -> list[TaskOutcome]:
    """只从服务端授权关联读取当前状态，绝不把已排队表述成已发布。"""
    job_id = _id(preview_job_id)
    report, _ = _record.read(session, job_id)
    children = _record.children(session, job_id)
    outcomes = task_statuses(session, report, children)
    return [
        outcomes[t.task_id]
        if t.task_id in outcomes
        else TaskOutcome(
            t.task_id,
            "blocked" if t.blockers else "ingest_pending",
            None,
            None,
            None,
            None,
            t.blockers,
        )
        for t in report.tasks
    ]


class AlphaTaskItem(BaseModel):
    """从规范入口的登记观测源汇总的可选任务。

    Attributes:
        task_id: 路径中的十进制任务号。
        source_count: 该任务登记的观测源记录数，含目录与内部归档。
        has_native: 是否登记了原生观测。
        has_archives: 是否登记了观测归档。
        robot_model: 由任务编号决定的配置名。
        task_name: 任务文档中的名称；无名称时为 None。
    """

    task_id: str
    source_count: int
    has_native: bool
    has_archives: bool
    robot_model: str
    task_name: str | None = None


class AlphaLatest(BaseModel):
    """可用于恢复详情抽屉的服务端作业引用。

    Attributes:
        preview_job_id: 此数据集最新预览编号，无记录时为 None。
        edit_job_id: 关联该预览的最新编辑编号，无记录时为 None。
        confirm_job_id: 关联该预览的最新确认编号，无记录时为 None。
    """

    preview_job_id: str | None
    edit_job_id: str | None
    confirm_job_id: str | None


@router.get("/datasets/{dataset_id}/alpha-tasks")
def read_alpha_tasks(session: ReadSession, dataset_id: str) -> list[AlphaTaskItem]:
    """按已登记的观测路径列出可选任务和来源计数。

    Args:
        session: 登录请求的只读 SQLite 会话。
        dataset_id: 具有规范入口的 Alpha 数据集编号。

    Returns:
        去重并按十进制编号排序的任务，尚无逐任务观测登记时为空列表。

    Raises:
        JobInputError: 指定数据集不存在或不适用。

    Side Effects:
        无，仅查询 SQLite 的规范入口、来源及任务文档。

    Time Semantics:
        反映当前索引快照，不探测存储根在线状态。
    """
    entry = _entry(session, dataset_id)
    names: dict[str, str] = {}
    document = session.get(DocumentRow, (entry, "子任务.json"))
    labels = (document.payload or {}).get("tasks") if document else None
    if isinstance(labels, list):
        for raw in cast(list[object], labels):
            if isinstance(raw, dict):
                label = cast(dict[str, object], raw)
                match = re.fullmatch(r"agibot_alpha_task([0-9]+)", str(label.get("task_key", "")))
                name = label.get("display_name") or label.get("task_name")
                if match and isinstance(name, str):
                    names[match[1]] = name
    grouped: dict[str, list[str]] = {}
    for path, fmt in session.execute(
        select(SourceRow.direct_path, SourceRow.format).where(
            SourceRow.entry_path == entry, SourceRow.format.in_(("agibot_native", "archives"))
        )
    ):
        parts = PurePosixPath(path).parts
        if "observations" not in parts:
            continue
        following = parts[parts.index("observations") + 1 :]
        if following and re.fullmatch(r"[0-9]+", following[0]):
            grouped.setdefault(following[0], []).append(fmt or "")
    return [
        AlphaTaskItem(
            task_id=tid,
            source_count=len(grouped[tid]),
            has_native="agibot_native" in grouped[tid],
            has_archives="archives" in grouped[tid],
            task_name=names.get(tid),
            robot_model="agibot_g1_dexhand" if tid == "475" else "agibot_g1",
        )
        for tid in sorted(grouped, key=lambda t: (len(t.lstrip("0")), t.lstrip("0"), t))
    ]


@router.get("/datasets/{dataset_id}/alpha-latest")
def read_alpha_latest(session: ReadSession, dataset_id: str) -> AlphaLatest:
    """从 SQLite 恢复本数据集最近预览及其关联作业。

    Args:
        session: 登录请求的只读 SQLite 会话。
        dataset_id: 具有规范入口的 Alpha 数据集编号。

    Returns:
        规范十进制文本作业号；从未提交的阶段返回 None。

    Raises:
        JobInputError: 指定数据集不存在或不适用。

    Side Effects:
        无，只读数据库中的作业及其归属。

    Time Semantics:
        包括尚在队列中的作业，按作业编号确定最新一次提交。
    """
    _entry(session, dataset_id)
    preview = session.scalar(
        select(JobRow.job_id)
        .where(
            JobRow.type_name == _record.PREVIEW,
            JobRow.parameters["dataset_id"].as_string() == dataset_id,
        )
        .order_by(JobRow.job_id.desc())
        .limit(1)
    )

    def latest(kind: str) -> str | None:
        if preview is None:
            return None
        job = session.scalar(
            select(JobRow.job_id)
            .where(
                JobRow.type_name == kind,
                JobRow.parameters["preview_job_id"].as_integer() == preview,
            )
            .order_by(JobRow.job_id.desc())
            .limit(1)
        )
        return str(job) if job is not None else None

    return AlphaLatest(
        preview_job_id=str(preview) if preview is not None else None,
        edit_job_id=latest(_record.EDIT),
        confirm_job_id=latest(_record.CONFIRM),
    )


@router.post(
    "/{preview_job_id}/edit-intervals", status_code=201, dependencies=[Depends(get_admin_context)]
)
def submit_interval_edits(
    context: JobContext, session: ReadSession, preview_job_id: AccountId, body: EditIntervalsBody
) -> JobResponse:
    """对未确认的完整报告提交一次受管区间编辑。

    Args:
        context: 已认证管理员的提交与审计上下文。
        session: 用于核对旧报告摘要及确认状态的只读会话。
        preview_job_id: 原预览作业的规范十进制编号。
        body: 当前摘要和非空的逐集裁剪闭区间替换清单。

    Returns:
        已入队的编辑作业；成功后重新获取原预览报告。

    Raises:
        JobNotFoundError: 预览不存在或未产生报告。
        ConflictError: 报告摘要已失效或已确认。
        AuthorizationError: 当前用户没有管理员权限。

    Side Effects:
        提交受管作业并记录审计；所有文件操作均在 worker 中执行。

    Time Semantics:
        提交时核对数据库，实际发布前由 worker 重验冻结身份。
    """
    identifier = _id(preview_job_id)
    _, digest = _record.read(session, identifier)
    if digest != body.report_sha256 or _record.confirmed(session, identifier):
        problem = nav_conflict_error("ALPHA_EDIT", "报告摘要已变化或已经确认，请刷新报告")
        raise problem
    return _submit(
        context, _record.EDIT, {"preview_job_id": identifier, **body.model_dump(mode="json")}
    )

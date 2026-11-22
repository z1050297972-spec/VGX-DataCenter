"""数据集详情的受管工作流契约；Web 只读索引和报告，写操作交给管理员与 worker。"""

from typing import Annotated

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
from rdp.jobs.agibot_workflow.report import DepthPolicy, WorkflowReport
from rdp.jobs.agibot_workflow.tasks import TaskOutcome, task_status
from rdp.jobs.datasets.models import DatasetRow, SourceRow
from rdp.jobs.errors import JobInputError
from rdp.jobs.navwrite.errors import nav_conflict_error
from rdp.jobs.service import JobRequest

router = APIRouter(
    prefix="/api/agibot-workflows",
    tags=["agibot-workflows"],
    dependencies=[Depends(get_authenticated_context)],
)
ReadSession = Annotated[Session, Depends(get_read_session, scope="function")]


class PreviewBody(BaseModel):
    """详情路径给出登记范围；请求不提供任何子集、任务、集、型号、输出或区间覆盖。

    Attributes:
        model_config: 严格校验，禁用额外字段和原地修改。
        depth: 必填 keep 或 remove；未选、null 或其他字符串均拒绝。
    """

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    depth: DepthPolicy


class ConfirmBody(BaseModel):
    """确认路径标识服务端预览作业，正文只接受用户实际看到的摘要。

    Attributes:
        model_config: 拒绝包括自造报告或部分选择在内的额外参数。
        report_sha256: 整份报告的 64 位小写十六进制 SHA-256。
    """

    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    report_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReportView(BaseModel):
    """已完成报告的只读详情，避免将原生工具指令发往客户端再回传。

    Attributes:
        report: 全部适用任务、原集、配置、计划和阻断原因。
        report_sha256: 实际展示的服务端封存报告摘要。
    """

    report: WorkflowReport
    report_sha256: str


@router.post(
    "/datasets/{dataset_id}/preview", status_code=201, dependencies=[Depends(get_admin_context)]
)
def submit_preview(context: JobContext, dataset_id: str, body: PreviewBody) -> JobResponse:
    """从已登记数据集详情提交受管预览，Web 不解析存储布局。

    Args:
        context: 已认证管理员的作业提交上下文。
        dataset_id: 详情路径的登记标识，由服务端解析全部适用来源。
        body: 唯一业务选项为显式深度策略。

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
        dataset = session.get(DatasetRow, dataset_id)
        if (
            not dataset
            or dataset.name != "agibot_world_alpha"
            or not dataset.canonical_entry_path
            or not session.scalar(
                select(SourceRow.source_id)
                .where(
                    SourceRow.entry_path == dataset.canonical_entry_path,
                    SourceRow.format.in_(("agibot_native", "archives")),
                )
                .limit(1)
            )
        ):
            raise JobInputError(invalid_field("dataset_id", "具有适用来源的登记数据集").diagnostics)
    return _submit(context, _record.PREVIEW, {"dataset_id": dataset_id, "depth": body.depth})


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
    return ReportView(report=report, report_sha256=digest)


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
        context, _record.CONFIRM, {"preview_job_id": int(preview_job_id), "report_sha256": digest}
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
    return [
        task_status(session, report, t.task_id, children[t.task_id])
        if t.task_id in children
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

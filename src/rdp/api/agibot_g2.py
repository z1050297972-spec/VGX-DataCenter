"""G2 详情操作的 HTTP 路由，通过作业索引和冻结报告库服务请求。

实际工具调用和存储根访问由受管 worker 承担。
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from pydantic import Field
from sqlalchemy.orm import Session

from rdp.api._account_context import identity
from rdp.api._job_views import response
from rdp.api.account_auth import get_admin_context, get_authenticated_context
from rdp.api.account_schemas import AccountId
from rdp.api.database import get_read_session
from rdp.api.job_schemas import JobResponse
from rdp.api.jobs import JobContext
from rdp.jobs.agibot_g2 import _execution, _store
from rdp.jobs.agibot_g2._recovery import submit_recheck, submit_retry
from rdp.jobs.agibot_g2.report import (
    Confirmation,
    Digest,
    FrozenReport,
    G2IntervalEdits,
    G2Latest,
    G2TaskSummary,
    PreviewOptions,
    TaskResult,
    Value,
)
from rdp.jobs.dataset_browser.schemas import DatasetId
from rdp.jobs.records import find_job
from rdp.jobs.service import JobRequest

router = APIRouter(prefix="/api/agibot-workflows", tags=["agibot-workflows"])


class NoOverrides(Value):
    """不接受查询串覆盖选项；除空对象外一律拒绝。

    Attributes:
        无。
    """


ReportSession = Annotated[Session, Depends(get_read_session, scope="function")]


@router.post(
    "/datasets/{dataset_id}/previews", status_code=201, dependencies=[Depends(get_admin_context)]
)
def submit_preview(
    dataset_id: DatasetId,
    body: PreviewOptions,
    context: JobContext,
    query: Annotated[NoOverrides, Query()],
) -> JobResponse:
    """从已登记数据集的详情操作提交自动发现预览。

    Args:
        dataset_id: 详情页唯一登记标识，不是路径。
        body: 显式 keep/remove 和可选的非空登记任务集合；省略集合表示全量。
        context: 当前管理员的作业服务及审计身份。
        query: 空查询；URL 也不能夹带任务、型号或区间等覆盖项。

    Returns:
        新预览作业；准备中仅能读取进度。

    Raises:
        JobInputError: 未登记或策略缺失/非法、提交额外字段。
        AuthorizationError: 不是管理员。

    Side Effects:
        只提交受管预览作业与审计记录，不访问数据或工具目录。

    Time Semantics:
        返回入队结果，不等待沙箱准备或报告冻结。
    """
    return _submit(
        context, _store.PREVIEW, {"dataset_id": dataset_id, **body.model_dump(mode="json")}
    )


@router.get("/previews/{preview_id}", dependencies=[Depends(get_authenticated_context)])
def get_report(preview_id: AccountId, session: ReportSession) -> FrozenReport:
    """向登录用户返回完整冻结报告而非旧归档摘要。

    Args:
        preview_id: 正整数预览作业编号的十进制文本。
        session: 只读数据库事务，无文件能力。

    Returns:
        包含全部任务、子集、Episode 和可控图片标识的服务端报告。

    Raises:
        JobNotFoundError: 尚未冻结、报告不存在或不属于此协议。

    Side Effects:
        无（只读报告库，不运行 verify）。

    Time Semantics:
        读取同一提交快照，不返回可确认的中间结果。
    """
    return _store.projection(session, int(preview_id))


@router.post(
    "/previews/{preview_id}/confirm", status_code=201, dependencies=[Depends(get_admin_context)]
)
def submit_confirmation(
    preview_id: AccountId,
    body: Confirmation,
    context: JobContext,
    session: ReportSession,
    query: Annotated[NoOverrides, Query()],
) -> JobResponse:
    """拒绝空计划或摘要不符，只提交尚待 worker 复验的整份确认意向。

    Args:
        preview_id: 正整数预览编号的十进制文本。
        body: 唯一字段为已展示报告摘要，不接收任何可修改计划。
        context: 管理员及作业审计身份。
        session: 服务端报告库只读事务。
        query: 不接受任何查询串覆盖项。

    Returns:
        确认意向作业，不是已获执行授权或警告豁免。

    Raises:
        JobInputError: 无可执行任务或非法覆盖参数。
        ConflictError: 报告未冻结、摘要不符或已确认。
        AuthorizationError: 不是管理员。

    Side Effects:
        为整份计划记录待复验请求；只读报告，不访问源或私有暂存。

    Time Semantics:
        这里仅排队，实际确认与执行前由 worker 各自完整核验最新身份。
    """
    _store.validate(session, int(preview_id), body.digest)
    return _submit(
        context,
        _store.CONFIRM,
        {"preview_id": int(preview_id), **body.model_dump(mode="json", exclude_none=True)},
    )


@router.get(
    "/previews/{preview_id}/{digest}/sheets/{sheet_id}",
    response_class=Response,
    responses={200: {"content": {"image/png": {"schema": {"type": "string", "format": "binary"}}}}},
    dependencies=[Depends(get_authenticated_context)],
)
def read_sheet(
    preview_id: AccountId,
    digest: Digest,
    sheet_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")],
    session: ReportSession,
) -> Response:
    """按报告成员关系读取 worker 已验证的有界 PNG 副本，不解析用户路径。

    Args:
        preview_id: 正整数预览编号的十进制文本。
        digest: 此报告的完整 SHA-256。
        sheet_id: 绑定到任务、子集、集和闭区间的不透明图片标识，不能是路径。
        session: 只读平台报告库事务，不具备对数据盘或暂存的文件读取能力。

    Returns:
        image/png 字节响应，仅返回与清单摘要一致的图片。

    Raises:
        JobNotFoundError: 图片缺失、越权跨报告引用或不是该报告登记成员。
        ConflictError: 报告摘要或图片内容摘要失效。

    Side Effects:
        无（只读已存副本；不跟随路径或符号链接，不现场生成）。

    Time Semantics:
        仅在整份报告原子发布后可见，图片沿用报告生命周期。
    """
    # URL 路径含完整报告 SHA-256 摘要，编辑区间产生新摘要后 URL 自动变化，允许浏览器安全长缓存。
    return Response(
        content=_store.read_sheet(session, int(preview_id), digest, sheet_id),
        media_type="image/png",
        headers={
            "Cache-Control": "private, max-age=86400, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/executions/{job_id}/tasks", dependencies=[Depends(get_authenticated_context)])
def get_task_results(job_id: AccountId, session: ReportSession) -> tuple[TaskResult, ...]:
    """返回逐任务的实际执行结果，独立于不可变预览。

    Args:
        job_id: 正整数执行作业号的十进制文本。
        session: 当前只读报告库事务。

    Returns:
        按原任务顺序返回已产生的结果；未有结果可为空。

    Raises:
        JobNotFoundError: 编号不存在或不是本类执行作业。

    Side Effects:
        无（只读数据库）。

    Time Semantics:
        当前事务快照；等待入库警告后可再读，不能显示为已入库。
    """
    return _store.results(session, int(job_id))


def _submit(context: JobContext, kind: str, params: dict[str, object]) -> JobResponse:
    """沿用管理员身份、审计与提交事务；不在 Web 做输入扫描。"""
    account = identity(context.account)
    record = context.service.submit(
        JobRequest(account, context.account.now, context.account.audit), kind, params
    )
    return response(record, role=account.account.role)


@router.post("/tasks/{job_id}/recheck", status_code=201, dependencies=[Depends(get_admin_context)])
def submit_task_recheck(
    job_id: AccountId, context: JobContext, query: Annotated[NoOverrides, Query()]
) -> JobResponse:
    """为单个失败 G2 任务提交原暂存的复验。

    Args:
        job_id: 失败作业的正整数编号文本，不接受文件路径。
        context: 管理员身份、审计及作业服务。
        query: 空查询，不允许覆盖输出、范围或深度。

    Returns:
        新排队作业，关联原作业；返回不表示已入库。

    Raises:
        AuthorizationError: 当前身份无管理员权限。
        JobNotFoundError: 原作业或冻结报告不存在。
        ConflictError: 原作业不再是当前失败任务或暂存正等待删除。

    Side Effects:
        在同一事务换发任务授权并入队，不在 Web 中访问存储根。

    Time Semantics:
        作业排队即返回，不等待复验。
    """
    account = identity(context.account)
    record = submit_recheck(
        context.service,
        JobRequest(account, context.account.now, context.account.audit),
        int(job_id),
    )
    return response(record, role=account.account.role)


@router.post("/tasks/{job_id}/retry", status_code=201, dependencies=[Depends(get_admin_context)])
def submit_task_retry(
    job_id: AccountId, context: JobContext, query: Annotated[NoOverrides, Query()]
) -> JobResponse:
    """按同一冻结预览为管理员重新提交一个未完成的 G2 单任务。

    Args:
        job_id: 当前获授权且已取消、中断或失败的单任务作业号，正整数的十进制文本。
        context: 当前请求的管理员身份、作业服务及审计上下文。
        query: 仅允许空查询。输出根、目标目录、深度和任务范围均沿用原授权。

    Returns:
        HTTP 201 及新排队作业的详情，含新编号和原作业号。

    Raises:
        RequestValidationError: 作业编号格式非法或查询串含额外参数（422）。
        AuthenticationError: 会话失效（401）。
        PasswordChangeRequiredError: 账号仍需修改密码（403）。
        AuthorizationError: 当前账号没有管理员权限（403）。
        JobNotFoundError: 原作业不存在或授权引用的作业无效（404）。
        ConflictError: 原作业不可重跑、授权或摘要失效、任务已入库或已有活跃入库作业（409）。

    Side Effects:
        服务在同一事务中入队、换发单任务授权并写成功审计。失败时回滚业务写入。

    Time Semantics:
        返回时入队事务已提交。同一原作业的重复请求至多一次成功，worker 异步处理。
    """
    account = identity(context.account)
    record = submit_retry(
        context.service,
        JobRequest(account, context.account.now, context.account.audit),
        int(job_id),
    )
    return response(record, role=account.account.role)


@router.get("/confirmations/{job_id}/execution", dependencies=[Depends(get_authenticated_context)])
def get_execution(job_id: AccountId, session: ReportSession) -> str | None:
    """返回这次确认真正授权的执行编号，不把等待复验的意向当作执行。

    Args:
        job_id: 待查确认意向的正整数作业编号文本。
        session: 当前已登录请求的只读事务。

    Returns:
        已生效执行的十进制编号；未生效为 None。

    Raises:
        JobNotFoundError: 编号不存在或并非确认作业。

    Side Effects:
        无（只读作业及报告记录）。

    Time Semantics:
        读取本事务快照；不会等待 worker 或代为确认。
    """
    job = find_job(session, int(job_id))
    if job.type_name != _store.CONFIRM:
        problem = _store.missing()
        raise problem
    preview_id = int(str(job.parameters["preview_id"]))
    if find_job(session, preview_id).type_name != _store.PREVIEW:
        problem = _store.missing()
        raise problem
    identifier = _execution.authorized(session, preview_id, job.job_id)
    return str(identifier) if identifier is not None else None


@router.get("/datasets/{dataset_id}/g2-tasks", dependencies=[Depends(get_authenticated_context)])
def get_g2_tasks(dataset_id: DatasetId, session: ReportSession) -> tuple[G2TaskSummary, ...]:
    """从规范入口的登记行投影可选 G2 任务。

    Args:
        dataset_id: 已登记数据集的稳定身份。
        session: 当前登录用户的只读索引事务。

    Returns:
        按任务键排序的清单，源数包含分卷和下载标记；尚无可识别任务时为空。

    Raises:
        JobNotFoundError: 数据集不存在或没有唯一规范入口。

    Side Effects:
        无（仅查询 SQLite，不解析磁盘链接或访问存储根）。

    Time Semantics:
        所有行来自同一个已提交索引快照；不等待重新扫描。
    """
    return _store.task_list(session, dataset_id)


@router.get("/datasets/{dataset_id}/g2-latest", dependencies=[Depends(get_authenticated_context)])
def get_g2_latest(dataset_id: DatasetId, session: ReportSession) -> G2Latest:
    """读取最近预览及其编辑、确认和执行作业，以便重开页面。

    Args:
        dataset_id: 已登记数据集的稳定身份。
        session: 当前登录用户的只读事务。

    Returns:
        四个可空编号；无预览时全部为空，只有同一预览的关联作业才能返回。

    Raises:
        JobNotFoundError: 数据集不存在。

    Side Effects:
        无（仅查询 SQLite 中的作业与报告记录）。

    Time Semantics:
        按作业号取最近预览。最新预览已取消且未冻结时，优先恢复最近一次非取消预览。
    """
    return _store.latest(session, dataset_id)


@router.post(
    "/previews/{preview_id}/edit-intervals",
    status_code=201,
    dependencies=[Depends(get_admin_context)],
)
def submit_interval_edits(
    preview_id: AccountId,
    body: G2IntervalEdits,
    context: JobContext,
    session: ReportSession,
    query: Annotated[NoOverrides, Query()],
) -> JobResponse:
    """提交针对当前未确认报告的管理员区间编辑作业。

    Args:
        preview_id: 正整数预览编号的十进制文本。
        body: 当前摘要及非空的原集编辑列表；删除区间使用原帧零基闭区间。
        context: 当前管理员、作业服务与审计身份。
        session: 用于检查报告版本和确认状态的只读事务。
        query: 空查询，拒绝 URL 参数覆盖。

    Returns:
        等待 worker 重验和重新冻结的编辑作业。

    Raises:
        ConflictError: 当前摘要不同或报告已经确认、执行。
        JobNotFoundError: 预览不存在或尚未冻结。
        AuthorizationError: 登录用户未获管理员权限。

    Side Effects:
        提交受管作业并记录审计；Web 仅读取数据库投影。

    Time Semantics:
        同步返回入队编号；版本切换只在 worker 重验和整批保存成功后生效。
    """
    _store.validate(session, int(preview_id), body.digest)
    return _submit(
        context, _store.EDIT, {"preview_id": int(preview_id), **body.model_dump(mode="json")}
    )

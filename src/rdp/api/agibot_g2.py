"""G2 对共享详情操作的 HTTP 契约；阶段 A 不挂载到生产应用，不依赖存储根或执行器。

未来由统一入口按登记数据集分派，不用工具名/型号选路；读取限服务端报告库和作业索引。
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from pydantic import Field
from sqlalchemy.orm import Session

from rdp.api.account_auth import get_admin_context, get_authenticated_context
from rdp.api.account_schemas import AccountId
from rdp.api.database import get_read_session
from rdp.api.job_schemas import JobResponse
from rdp.api.jobs import JobContext
from rdp.jobs.agibot_g2.report import (
    Confirmation,
    Digest,
    FrozenReport,
    PreviewOptions,
    TaskResult,
    Value,
)
from rdp.jobs.dataset_browser.schemas import DatasetId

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
        body: 仅接受显式 keep/remove，不允许选择源、任务、子集、型号、集、区间或输出版本。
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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError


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
    raise NotImplementedError

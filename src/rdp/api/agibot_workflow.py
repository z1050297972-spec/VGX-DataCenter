"""数据集详情的受管工作流契约；阶段 A 不创建路由，Web 不打开源或暂存目录。"""

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session

from rdp.api.account_schemas import AccountId
from rdp.api.job_schemas import JobResponse
from rdp.api.jobs import JobContext
from rdp.jobs.agibot_workflow.report import DepthPolicy, WorkflowReport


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
    raise NotImplementedError


def read_report(context: JobContext, session: Session, preview_job_id: AccountId) -> ReportView:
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
    raise NotImplementedError


def submit_confirmation(
    context: JobContext, session: Session, preview_job_id: AccountId, body: ConfirmBody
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
    raise NotImplementedError

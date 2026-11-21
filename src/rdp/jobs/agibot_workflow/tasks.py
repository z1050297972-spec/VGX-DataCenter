"""逐任务对接受控转换入库；复用已有检查报告及警告确认，不在工具中 publish。"""

from dataclasses import dataclass
from typing import Literal

from rdp.infra.diagnostics import Diagnostic
from rdp.jobs.agibot_workflow.freeze import ReportRef
from rdp.jobs.conversion.check_models import CheckReport
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite.pipeline import NavWriteDependencies


@dataclass(frozen=True)
class TaskOutcome:
    """展示任务的真实终态或等待状态；只有已发布且血缘落盘才算成功。

    Attributes:
        task_id: 全报告中的源任务编号。
        status: 阻断、运行失败、检查入库排队中、待警告确认或已入库，彼此互斥。
        conversion_job_id: 该任务独占的转换子作业，预览已阻断时为空。
        check: 此任务独立的结构、计数、视频、内容四层报告；未到达检查时为空。
        ingest_job_id: 本任务受控入库关联作业，未发起为空。
        output_source_id: 已成功创建的独立产物来源，未入库为空。
        diagnostics: 此任务的阻断、失败或警告原因。
    """

    task_id: str
    status: Literal["blocked", "failed", "ingest_pending", "awaiting_warning", "ingested"]
    conversion_job_id: int | None
    check: CheckReport | None
    ingest_job_id: int | None
    output_source_id: str | None
    diagnostics: tuple[Diagnostic, ...]


def execute_confirmed(
    deps: ConversionDependencies, context: ExecutionContext, ref: ReportRef
) -> tuple[TaskOutcome, ...]:
    """在 worker 内执行整份有效确认，按任务隔离转换、检查、入库与失败证据。

    Args:
        deps: worker 专有的登记、引擎与存储根访问器。
        context: 当前 worker 作业、取消、日志与受控导航写入能力。
        ref: 服务端已确认引用；必须先通过执行关口的整份身份复核。

    Returns:
        按报告顺序的一任务一结果；阻断不启动，单任务失败不阻止兄弟任务。

    Raises:
        ConflictError: 整份确认已过期或缺失，在任何任务执行前拒绝。

    Side Effects:
        为每个可执行任务关联独立转换作业及暂存 out，失败留证；按报告、任务 ID 幂等提交。
        精确产物核验后逐任务走现有四层检查及入库作业，不共用父作业的单一 out。
        警告另走现有人工确认；worker 只新建不覆盖，按来源记录格式追加登记源和原集映射、
        工具配置规则、报告与计划引用、深度动作、任务结果和时间，不调用工具发布或清理源。

    Time Semantics:
        使用实际作业 UTC 起止时间；全阻断不可确认，等待入库警告确认不算已发布。
    """
    raise NotImplementedError


def handoff_task_ingest(
    deps: NavWriteDependencies, ref: ReportRef, task_id: str, conversion_job_id: int
) -> TaskOutcome:
    """将一个子转换回执接到现有入库检查与血缘流程，而不是把整批当一个数据集。

    Args:
        deps: worker 的受控入库依赖，含存储根、作业服务和导航流水线。
        ref: 已确认的整份报告引用，不是独立入库警告的确认凭据。
        task_id: 报告中的可执行任务编号，必须与子转换回执相符。
        conversion_job_id: 已验证源帧映射和产物内容的独立转换作业正编号。

    Returns:
        本任务的实际状态，只有收到独立发布与血缘回执才可标为 ingested。

    Raises:
        ConflictError: 子作业未成功、归属/拟名/计划摘要不符或任务产物身份变化。

    Side Effects:
        通过现有 conversion_ingest_preview/apply 作业衔接；检查失败仅留暂存，警告等待
        现有单独确认。复用既有来源记录格式，只追加本任务的输入、配置、计划、产物与时间。

    Time Semantics:
        分别记录实际检查、确认和发布时间；重试按同一报告、任务和转换编号幂等关联。
    """
    raise NotImplementedError

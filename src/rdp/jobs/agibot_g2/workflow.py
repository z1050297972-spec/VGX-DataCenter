"""G2 真实报告和独立任务调度契约；沿用现有作业、检查、警告确认与 worker 入库能力。"""

from rdp.jobs.agibot_g2.evidence import FrozenEvidence
from rdp.jobs.agibot_g2.report import Confirmation, TaskResult
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.registry import JobDefinition


def preview(context: ExecutionContext, deps: ConversionDependencies) -> FrozenEvidence:
    """从登记数据集制作完整 G2 实际预览与服务端证据。

    Args:
        context: worker 预览作业；载荷仅含数据集定位和显式深度，支持取消。
        deps: worker 的登记工具、根、数据库与空间预检依赖，无可写登记根则不运行。

    Returns:
        新版 G2 信封；遍历全部任务/子集，以 info 和真实 verify --result 生成每集计划；
        严格匹配原生 schema_version=2、tool_version、config_sha256、首尾规则和全部原集；
        仅从 delete_ranges 计算切除，按源时间轴换算秒数，安全缓冲、事件保护、最低剩余帧沿用登记规则。
        不能生成完整计划的任务带原因阻断，不从 raw_runs/visual_runs 推导删除。

    Raises:
        InputError: 输入未登记、不能唯一匹配 agibot2lerobot-2026 或没有可用配置/存储边界。
        ConflictError: 准备期间文件集合、工具或配置变化，不能冻结。
        ExternalError: 无法安全运行沙箱或保存整份证据。

    Side Effects:
        写作业进度、独立暂存与服务端报告；按子集隔离六路 PNG，验证六路实际帧、尺寸/字节预算，
        把可展示的有界 PNG 副本随摘要保存于平台报告库，不向 Web 发路径。
        对 keep 且需重编码深度又无法保证无损的任务标阻断，绝不改策略。

    Time Semantics:
        准备时只发布进度；比较前后输入快照、校验报告与图片后一次冻结，之后不可增补区间。
    """
    raise NotImplementedError


def confirm_report(
    context: ExecutionContext, intent: Confirmation, deps: ConversionDependencies
) -> None:
    """在 worker 内处理一次整份确认意向，通过强校验后才持久化有效确认。

    Args:
        context: 身份已通过 API 验证的确认作业，绑定唯一服务端预览编号。
        intent: 已读报告摘要，不含可选任务、子集或替换计划。
        deps: 能重建实时身份的 worker 依赖；HTTP 请求线程不读取数据盘。

    Returns:
        无；零可执行任务或过期报告绝不形成执行授权。

    Raises:
        ConflictError: 重验失败、重复或不同报告并发确认；不启动 clean。
        InputError: 未完成或全部阻断。

    Side Effects:
        revalidate 成功后原子记录确认与待执行作业，覆盖全部且仅可执行任务；不确认入库警告。

    Time Semantics:
        意向入队不是确认成功；生效前重验，执行前再重验；不跨外部 I/O 长持数据库写锁。
    """
    raise NotImplementedError


def execute_confirmed(
    context: ExecutionContext, deps: ConversionDependencies, ingest: NavWriteDependencies
) -> tuple[TaskResult, ...]:
    """消费同一份有效确认，按任务完成清洗、复核、四层检查及独立入库。

    Args:
        context: 已确认的执行作业；从服务端按预览编号和摘要加载，不从请求取报告。
        deps: 真实受管进程、工具存储登记及数据库依赖。
        ingest: 仅 worker 可持有的受控导航层写入与入库依赖。

    Returns:
        全部任务各自的结果；跳过预阻断任务，运行失败与待警告确认均不计为成功。

    Raises:
        ConflictError: 整份授权不存在、已过期或复核身份变化；不再使用旧计划。
        ExternalError: 作业级持久化或沙箱基础设施不可用；单任务错误收进该任务结果而继续其他任务。

    Side Effects:
        每任务独占暂存，逐子集 clean --from-report、校正标注并核对全部原帧。复用四层检查及
        平台警告人工确认；全任务通过或警告另行获准后 worker 才新建入库物、写单任务血缘，
        记录源任务/子集/原集/新集映射、报告摘要、版本/配置/规则、深度与实际统计；禁止工具 publish。

    Time Semantics:
        开始先全量重验，再逐任务执行；中断保留证据，以任务入库身份防止恢复时重复发布。
    """
    raise NotImplementedError


def job_definitions(
    deps: ConversionDependencies | None, ingest: NavWriteDependencies | None
) -> tuple[JobDefinition, ...]:
    """为统一作业登记表提供 G2 专用定义，不改写 MCAP 或旧归档类型。

    Args:
        deps: worker 执行能力；Web 只登记参数模型时为 None。
        ingest: worker 入库依赖，Web 为 None，不能凭 HTTP 参数启用。

    Returns:
        独立的预览、确认、执行定义，分别绑定严格参数与 ExecutionContext 回调；
        登记预览载荷 PreviewJob 与确认/执行载荷 ReportJob，写导航操作沿用 writes_navigation 门禁。
        仅管理员可发起，执行须验证已落库的确认，不能用通用作业入口伪造授权。

    Raises:
        DefectError: 两类执行能力只有一项为空或不满足平台作业登记约束。

    Side Effects:
        无（仅构造定义；不访问存储、不注册运行中类型、不触发作业）。

    Time Semantics:
        启动期生成，与请求无关；运行时再加载登记快照。阶段 B 才接入生产登记表。
    """
    raise NotImplementedError

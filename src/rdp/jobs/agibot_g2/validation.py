"""worker 的补充校验；用真实源和产物验证工具结果，不再实现工具的三层检测算法。"""

from dataclasses import dataclass
from pathlib import Path

from rdp.jobs.agibot_g2.evidence import FrozenEvidence, PreparedSubset, Workspace
from rdp.jobs.agibot_g2.report import Confirmation, EpisodePlan, TaskPlan
from rdp.jobs.conversion.check_models import CheckReport
from rdp.jobs.conversion.job import ConversionDependencies


@dataclass(frozen=True)
class EpisodeOutput:
    """对照源标注、视频和 parquet 时必须传入的两端定位。

    Attributes:
        source: 同一冻结任务、子集的受管输入，不信任工具仅以路径自证身份。
        new_root: 在本任务私有输出中生成的子集目录，非输入工作副本。
        new_episode: 输出子集的零基集号，不假定重新编号前后相同。
        plan: 原集号与保留原帧映射；映射必须唯一、严格递增、无越界。
    """

    source: PreparedSubset
    new_root: Path
    new_episode: int
    plan: EpisodePlan


def revalidate(
    frozen: FrozenEvidence, intent: Confirmation, deps: ConversionDependencies, workspace: Workspace
) -> None:
    """按实时登记与实际文件重新核对整个服务端冻结信封，而非比较 subset_root 字符串。

    Args:
        frozen: 按预览作业从服务端取回的唯一 G2 证据，不接受客户端报告或旧归档结构。
        intent: 用户见到的摘要；执行时是已通过确认关口的原摘要。
        deps: 供 worker 重读登记源、工具、配置及暂存的服务能力。
        workspace: 属于原预览的挂载、标记与策略，不以执行作业替换预览身份。

    Returns:
        无；仅当整份证据仍可复现且至少一个任务可执行时放行。

    Raises:
        ConflictError: 报告摘要、原 verify 字节、预览编号、登记源及路径解析、源/分卷/子集
            精确文件集合或 size/mtime_ns、暂存标记、工具启动器/源码树、配置/规则全文及摘要、
            型号、v2.1、深度、拟名或精确保留序列任何不符，或 G2 子集报告无法一一对应。
        InputError: 零个可执行任务；不能靠另选子集绕过。
        ExternalError: 无法在预算内可靠重读登记或文件。

    Side Effects:
        无（只读重验；拒绝后必须重新预览，不偷偷再跑 verify 修复旧报告）。

    Time Semantics:
        确认生效前和执行启动前各重验全量；启动各 clean 前再绑定其只读快照、原报告摘要。
    """
    raise NotImplementedError


def remap_annotations(episode: EpisodeOutput) -> None:
    """从原标注与确切保留序列重建裁后标注，避免对已映射的区间再次平移。

    Args:
        episode: 绑定原任务/子集/集和输出位置的映射；第 i 个保留原帧的输出帧号为 i。

    Returns:
        无；删 [0,99] 时原 130 的 single 无论 int 或 dict.frame 都对应 30，并保留类型及附加值。

    Raises:
        InputError: 受保护原帧被删、事件丢失、映射不唯一或帧字段语义无法安全解释。
        ExternalError: 输出标注无法原子保存。

    Side Effects:
        只替换新产物标注；由源重建 dual、接管 start/end 及指令 start/success/end_frame_index，
        区间投影取实际保留帧交集，不把被删的受保护点夹到最近帧；
        保留非帧接管标志/文本与其他原值。保留新旧集、帧映射供检查和血缘复核。

    Time Semantics:
        clean 后、四层检查前处理；全部位置均为集内零基原帧或其输出索引，不使用墙钟。
    """
    raise NotImplementedError


def validate_task_output(
    task: TaskPlan, output: Path, frozen: FrozenEvidence
) -> tuple[tuple[str, CheckReport], ...]:
    """逐子集验证真实产物与源映射并运行平台四层检查，不以帧数相等代替内容一致。

    Args:
        task: 原报告内单个可执行任务，必须完整包含全部原子集和原集。
        output: 该任务的独占新目录，不是工具声明的任意输出位置。
        frozen: 实际输入快照、源映射、每集确切原帧及深度动作。

    Returns:
        每个原子集相对目录与 check_output(v2.1) 的四层结论；任何一项失败不能整任务入库。

    Raises:
        InputError: 换集、换子集、同数错帧、错误源序列或原帧证据不足；未裁视频非逐字节一致；
            深度保留的逐帧内容/精度、特征/统计不符，或去除后有残留/误删非深度；标注、统计不符。
        ExternalError: 不能完成工具格式复核、视频或表格独立解码比对。

    Side Effects:
        无（读真实源、输出视频、表格及元数据；不单靠产物自述的 provenance 或结构判成功）。

    Time Semantics:
        完成各集重映射后检查全部子集，尚未入库；发现部分失败时保留证据。
    """
    raise NotImplementedError

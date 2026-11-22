"""详情页可见的 G2 报告投影；不导入 worker，不暴露工具输出路径或私有暂存。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from rdp.infra.diagnostics import Diagnostic
from rdp.jobs.conversion.check_models import CheckReport
from rdp.jobs.dataset_browser.schemas import DatasetId

type Depth = Literal["keep", "remove"]
type Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type Count = Annotated[int, Field(ge=0)]
type InputKind = Literal["archive", "split_archive", "extracted"]


class Value(BaseModel):
    """服务端报告及请求共用的不可变值。

    Attributes:
        model_config: 拒绝未知字段、非有限数及隐式转换，不回显非法输入。
    """

    model_config = ConfigDict(
        extra="forbid", frozen=True, strict=True, allow_inf_nan=False, hide_input_in_errors=True
    )


class PreviewOptions(Value):
    """详情页唯一的业务输入，不允许默认选择或额外字段。

    Attributes:
        depth: 必填的保留或去除策略；服务端从登记推导所有其他选择。
    """

    depth: Depth


class Confirmation(Value):
    """整份报告确认意向，不接受客户端提供的报告、任务列表或计划。

    Attributes:
        digest: 页面实际读到的服务端报告 SHA-256；须与路径上的预览编号配对。
    """

    digest: Digest


class Interval(Value):
    """一个在原集时间轴上解释的工具判定，不把仅报告区间变成删除指令。

    Attributes:
        action: 会裁、仅报告或阻断。
        reason: 登记规则中的原因或工具诊断。
        first: 零基闭区间起点 a。
        last: 闭区间终点 b，a ≤ b；共 b-a+1 帧。
        source_seconds: 两端相对原集首帧的秒数，不是裁后时间。
        sheet_id: 本报告内的不透明拼图编号；缺图时为空并给出诊断。
        diagnostics: 缺相机、解码失败等按现行规则分级；占位格不算已复核。
    """

    action: Literal["cut", "report_only", "blocked"]
    reason: str
    first: Count
    last: Count
    source_seconds: tuple[float, float]
    sheet_id: str | None
    diagnostics: tuple[Diagnostic, ...]


class EpisodePlan(Value):
    """单集真实 verify 结果；源集的完整定位由父任务、子集与本地原集号共同组成。

    Attributes:
        source_episode: 原子集内的零基集号，不用输出集号替代。
        status: 保留真实工具集级诊断状态，不能把无法生成计划写成无需裁帧。
        before: 裁前原帧数；未能读取时为空。
        after: 冻结计划的保留帧数；阻断且不可计算时为空。
        kept: 严格递增的零基原帧序列；未知时为空值，与已知空序列区分。
        intervals: 各工具规则区间和对应图片；不丢仅报告项。
        diagnostics: 不对应特定区间的集级诊断。
    """

    source_episode: Count
    status: str
    before: Count | None
    after: Count | None
    kept: tuple[Count, ...] | None
    intervals: tuple[Interval, ...]
    diagnostics: tuple[Diagnostic, ...]


class SubsetPlan(Value):
    """原子集的相对身份与准备结果。

    Attributes:
        relative_dir: 任务内原始子集层级；保留 data 嵌套的输出布局。
        source_ids: 提供此子集及补包的登记源标识，绝不从相邻目录借用。
        inputs: 当前子集的输入类型，可混合归档和已解压文件。
        preparation: 已直接读取、已受管准备或已阻断。
        episodes: 按原集号排序；缺失不伪造空成功。
        diagnostics: 子集级准备、版本、缺失文件或校验诊断。
    """

    relative_dir: str
    source_ids: tuple[str, ...]
    inputs: tuple[InputKind, ...]
    preparation: Literal["direct", "prepared", "blocked"]
    episodes: tuple[EpisodePlan, ...]
    diagnostics: tuple[Diagnostic, ...]


class TaskPlan(Value):
    """一个源任务的原子执行边界；重复名字不是合并键。

    Attributes:
        task_key: 登记范围内含分类及 task_<ID> 的原始任务身份。
        proposed_dir: 共有名和 ID 消歧后的拟输出相对目录；命名失败为空。
        executable: 全部子集均能执行时才为真。
        depth: 本次显式选择，不因裁剪困难而修改。
        depth_action: 实际准备/校验动作或不能满足策略的原因。
        robot_model: 自动匹配的登记型号。
        config_digest: 实际匹配配置的 SHA-256；缺登记而阻断时为空。
        subsets: 全部原子集，不按 Episode 或状态筛选。
        diagnostics: 任务级阻断及警告。
    """

    task_key: str
    proposed_dir: str | None
    executable: bool
    depth: Depth
    depth_action: str
    robot_model: str | None
    config_digest: Digest | None
    subsets: tuple[SubsetPlan, ...]
    diagnostics: tuple[Diagnostic, ...]


class FrozenReport(Value):
    """完成后一次发布的报告；准备中只返回作业进度。

    Attributes:
        preview_id: 预览作业十进制编号，避免网页整数精度损失。
        dataset_id: 登记数据集身份。
        source_scope: 本次全部登记源标识与各自的登记相对范围。
        version: 唯一输出版本 v2.1。
        depth: 预览时的策略。
        digest: 服务端冻结清单摘要；计算时排除自身，包含计划和私有证据摘要。
        tasks: 全部任务及可执行标志，含准备失败的任务；不接受部分确认。
        diagnostics: 未能归属具体任务的登记源或准备诊断，不能静默丢弃。
    """

    preview_id: str
    dataset_id: str
    source_scope: tuple[tuple[str, str], ...]
    version: Literal["v2.1"]
    depth: Depth
    digest: Digest
    tasks: tuple[TaskPlan, ...]
    diagnostics: tuple[Diagnostic, ...]


class TaskResult(Value):
    """执行状态与每个子集的四层检查证据，不反写已冻结的计划。

    Attributes:
        task_key: 冻结计划中的原任务身份。
        status: 预览阻断、执行失败、等待入库警告确认或已入库。
        checks: 原子集相对目录与其结构/计数/视频/内容结论。
        ingest_preview_id: 指向该任务独立入库检查/警告确认的十进制作业号；未检查为空。
        dataset_id: 成功新建的数据集身份；非入库态为空。
        diagnostics: 失败或警告的分级原因。
    """

    task_key: str
    status: Literal["blocked", "failed", "awaiting_warning", "ingested"]
    checks: tuple[tuple[str, CheckReport], ...]
    ingest_preview_id: str | None
    dataset_id: str | None
    diagnostics: tuple[Diagnostic, ...]


class PreviewJob(PreviewOptions):
    """预览持久参数，数据集来自详情路径，不沿用要求指定型号/数据块列表的旧参数类。

    Attributes:
        dataset_id: 详情页登记数据集的稳定身份。
        depth: 唯一用户选择。
    """

    dataset_id: DatasetId


class ReportJob(Confirmation):
    """确认与执行的持久引用；执行还须查服务端成功确认记录。

    Attributes:
        preview_id: 原预览正整数作业号。
        digest: 必须与用户看到的服务端整份清单一致的摘要。
    """

    preview_id: int = Field(gt=0)


class TaskJob(ReportJob):
    """worker 分配的单任务编号；还须匹配数据库中已授权的作业号。"""

    task_key: str
    dataset_id: DatasetId
    output_root: str

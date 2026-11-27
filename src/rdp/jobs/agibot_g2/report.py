"""详情页可见的 G2 报告投影；不导入 worker，不暴露工具输出路径或私有暂存。"""

from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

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


def _task_keys(keys: tuple[str, ...]) -> tuple[str, ...]:
    """拒绝重复、绝对或含上级引用的任务键，任务集合采用稳定顺序。"""
    if len(set(keys)) != len(keys) or any(
        not k.strip()
        or k == "."
        or PurePosixPath(k).is_absolute()
        or ".." in k
        or PurePosixPath(k).as_posix() != k
        or "\\" in k
        for k in keys
    ):
        raise ValueError("任务键必须是非空、无重复的规范相对路径")
    return tuple(sorted(keys))


# FastAPI 和作业重载传入 JSON 数组；只放宽数组容器，帧号和键仍严格校验。
type TaskKeys = Annotated[
    tuple[str, ...], Field(min_length=1, strict=False), AfterValidator(_task_keys)
]
type DeleteRange = Annotated[tuple[Count, Count], Field(strict=False)]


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


class PreviewOptions(Value):
    """预览选择；省略任务范围时处理全部登记源。

    Attributes:
        depth: 必填的保留或去除策略。
        task_keys: 非空且无重复的登记任务相对路径；None 表示全量。
        output_root: 可选目标可写存储根名称；省略时使用首个登记可写根。
        auto_confirm: 预览完成且存在可执行任务时是否自动提交确认与执行，默认 False。
        target_dir: 自动确认时的同根相对目标目录；None 时默认「转换」。
    """

    depth: Depth
    task_keys: TaskKeys | None = None
    output_root: str | None = Field(default=None, min_length=1)
    auto_confirm: bool | None = None
    target_dir: TargetDir | None = None


class G2TaskSummary(Value):
    """数据集规范入口的一项可选任务。

    Attributes:
        task_key: 可原样提交给预览的相对任务身份。
        label: 在任务选择器中显示的名字。
        source_count: 此任务的登记行数，至少一行；每份分卷各算一行。
        formats: 非空登记格式去重排序后的结果，可为空。
    """

    task_key: str
    label: str
    source_count: int = Field(gt=0)
    formats: tuple[str, ...]


class G2Latest(Value):
    """同一数据集最近一次预览及其关联作业；编号使用十进制文本。

    Attributes:
        preview_id: 最近预览号。最新预览已取消且未冻结时优先取最近非取消预览；无记录时为空。
        edit_id: 此预览的最近一次区间编辑作业号，尚未提交时为空。
        confirmation_id: 此预览的最近确认意向；成功状态须另查作业。
        execution_id: 此预览已生效确认所授权的执行作业号，尚未生效时为空。
    """

    preview_id: str | None
    edit_id: str | None
    confirmation_id: str | None
    execution_id: str | None


class G2EpisodeIntervalEdit(Value):
    """替换一个已冻结原集的全部删除区间，以原帧为坐标。

    Attributes:
        task_key: 可执行任务在冻结报告中的精确相对键。
        subset_dir: 同一任务的原子集相对目录，根子集用点表示。
        source_episode: 此子集内的零基原集号。
        delete_ranges: 严格递增且不重叠的整数闭区间；空数组表示整集保留。
    """

    task_key: str = Field(min_length=1)
    subset_dir: str = Field(min_length=1)
    source_episode: Count
    delete_ranges: Annotated[tuple[DeleteRange, ...], Field(strict=False)]


class Confirmation(Value):
    """整份报告确认意向，不接受客户端提供的报告、任务列表或计划。

    Attributes:
        digest: 页面实际读到的服务端报告 SHA-256；须与路径上的预览编号配对。
        output_root: 可选输出可写存储根名称；省略时沿用默认可写根。
        target_dir: 可选目标根目录（所选存储根内相对路径），默认「转换」。
    """

    digest: Digest
    output_root: str | None = Field(default=None, min_length=1)
    target_dir: TargetDir | None = None


class G2IntervalEdits(Confirmation):
    """以页面已读摘要为前提，整批替换若干不同原集的删除计划。

    Attributes:
        digest: 编辑起点的 SHA-256，发布时须仍是当前版本。
        edits: 至少一个原集；同一目标在一次请求中只允许出现一次。
    """

    edits: Annotated[tuple[G2EpisodeIntervalEdit, ...], Field(min_length=1, strict=False)]


class EditJob(G2IntervalEdits):
    """管理员提交后持久化的编辑意向。

    Attributes:
        preview_id: 路径给出的正整数预览作业号。
        digest: 当前冻结报告摘要。
        edits: 本次一起生效的原集区间替换。
    """

    preview_id: int = Field(gt=0)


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
        selected_task_keys: 本次选定的登记任务键；None 表示全量，兼容旧报告。
        source_scope: 本次全部登记源标识与各自的登记相对范围。
        version: 唯一输出版本 v2.1。
        depth: 预览时的策略。
        digest: 服务端冻结清单摘要；计算时排除自身，包含计划和私有证据摘要。
        tasks: 全部任务及可执行标志，含准备失败的任务；不接受部分确认。
        diagnostics: 未能归属具体任务的登记源或准备诊断，不能静默丢弃。
    """

    preview_id: str
    dataset_id: str
    selected_task_keys: TaskKeys | None = None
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
        recheck_job_id: 允许管理员尝试复验的失败或中断作业号；不代表暂存仍在。
        retry_job_id: 允许管理员基于同一冻结预览重新清洗并入库的未完成作业号，
            为正整数的十进制文本；阻断、等待警告确认或已入库时为空。
        diagnostics: 失败或警告的分级原因。
    """

    task_key: str
    status: Literal["blocked", "failed", "awaiting_warning", "ingested"]
    checks: tuple[tuple[str, CheckReport], ...]
    ingest_preview_id: str | None
    dataset_id: str | None
    diagnostics: tuple[Diagnostic, ...]
    recheck_job_id: str | None = None
    retry_job_id: str | None = None


class PreviewJob(PreviewOptions):
    """预览持久参数，数据集来自详情路径，不沿用要求指定型号/数据块列表的旧参数类。

    Attributes:
        dataset_id: 详情页登记数据集的稳定身份。
        depth: 显式深度策略。
        task_keys: 指定任务集合；省略或 None 表示全量。
        output_root: 可选目标可写存储根名称；省略时使用首个登记可写根。
        auto_confirm: 预览完成且存在可执行任务时自动提交确认执行，默认 False。
        target_dir: 自动确认时的同根相对目标目录；None 时默认「转换」。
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
    target_subdir: str | None = None
    # 只有当前授权作业才可使用；恢复入口填写，不从 HTTP 读取此字段。
    reuse_staging_from: Annotated[int, Field(gt=0)] | None = None

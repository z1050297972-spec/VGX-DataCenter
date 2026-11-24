"""两工具共用的只读报告投影；原生可执行计划单独封存，展示对象不是执行指令。"""

from dataclasses import dataclass
from typing import Literal

from rdp.infra.diagnostics import Diagnostic

type DepthPolicy = Literal["keep", "remove"]


@dataclass(frozen=True)
class RegisteredSource:
    """冻结登记解析结果，不能用客户端路径替换。

    Attributes:
        source_id: 登记来源标识。
        storage_root_id: 已登记存储根标识。
        relative_path: 解析后的根内规范相对路径。
    """

    source_id: str
    storage_root_id: str
    relative_path: str


@dataclass(frozen=True)
class SourceScope:
    """详情登记的数据块共同界定范围，不向上扩到未授权兄弟目录。

    Attributes:
        dataset_id: 登记数据集标识。
        sources: 全量或所选任务对应的已登记数据块及其解析结果，按身份排序。
    """

    dataset_id: str
    sources: tuple[RegisteredSource, ...]


@dataclass(frozen=True)
class FrameInterval:
    """在源时间轴上标注裁剪或仅报告区间；阻断由任务诊断表达。

    Attributes:
        action: 只有 cut 从保留序列排除；report 不改变帧。
        first: 从零开始的首帧，包含。
        last: 从零开始的尾帧，包含，帧数是 last-first+1。
        start_ns: 首帧相对本源集起点的纳秒数，不是裁后播放时间。
        end_ns: 尾帧相对同一起点的纳秒数。
        reason: 原生工具诊断依据或人工调整说明。
    """

    action: Literal["cut", "report"]
    first: int
    last: int
    start_ns: int
    end_ns: int
    reason: str


@dataclass(frozen=True)
class EpisodePlan:
    """一个源集的报告行；未知计数不是零，阻断行不能伪造完整计划。

    Attributes:
        source_episode_id: 在该任务及子集中的原集标识，按输出顺序列集。
        source_ids: 该原集实际使用的登记数据块编号，含标注、本体与观测，用于血缘。
        subset: 原子集相对路径；无此层时为 None。
        before_frames: 裁前总帧数，体检失败无法判定时为空。
        after_frames: 实际计划裁后数；不能用裁前检测值代填。
        kept_indices: 严格递增的零基原帧序列；未裁为完整序列，无计划为空值。
        intervals: 标注在源集上的全部删除及仅报告闭区间。
        blockers: 原集阻断/剔除原因；有阻断的原集自动剔除不参与转换。
    """

    source_episode_id: str
    source_ids: tuple[str, ...]
    subset: str | None
    before_frames: int | None
    after_frames: int | None
    kept_indices: tuple[int, ...] | None
    intervals: tuple[FrameInterval, ...]
    blockers: tuple[Diagnostic, ...]


@dataclass(frozen=True)
class TaskPlan:
    """任务报告和原生计划之间的绑定；缺失或坏集自动剔除，仅在无完好集或准备失败时阻断整任务。

    Attributes:
        task_id: 登记范围内自动发现的源任务标识。
        task_name: 原标注任务名。
        output_dir: 已应用 conflict-id 的拟输出相对目录，无法消歧时阻断。
        robot_model: 自动识别的工具配置名，不能由请求指定。
        config_text: 本任务实际采用的完整配置文本。
        config_sha256: 配置原始字节摘要。
        rules_sha256: 本任务实际清洗规则摘要。
        preparation: 输入形态、归档直读或解压情况及准备状态。
        depth_action: 对应整份策略的实际深度准备、转换动作或阻断原因。
        episodes: 全部原集，含已自动剔除行；有计划的按拟输出集顺序。
        before_frames: 该任务保留原集裁前帧数之和；阻断或缺失时为空，不伪造总数。
        after_frames: 已计划裁后帧数之和；阻断时为空。
        blockers: 任务级阻断诊断；仅整任务不可执行时非空。
        native_plan_sha256: 暂存中完整工具计划的摘要；阻断时不提供可执行引用。
    """

    task_id: str
    task_name: str
    output_dir: str | None
    robot_model: str
    config_text: str
    config_sha256: str
    rules_sha256: str
    preparation: str
    depth_action: str
    episodes: tuple[EpisodePlan, ...]
    before_frames: int | None
    after_frames: int | None
    blockers: tuple[Diagnostic, ...]
    native_plan_sha256: str | None


@dataclass(frozen=True)
class WorkflowReport:
    """冻结后供整份确认的报告；准备中的进度不是报告。

    Attributes:
        preview_job_id: 生成完整报告的预览作业编号，投影用规范十进制文本，避免浏览器丢精度。
        source: 登记源范围。
        tool_name: 登记工具名。
        launcher_sha256: 启动器字节摘要。
        tree_sha256: 工具源码树版本摘要。
        input_sha256: 服务端完整文件清单及准备凭据的摘要，而非目录 mtime。
        depth: 用户明确选择的策略。
        version: 固定 v2.1。
        tasks: 全部适用任务的报告，含不可执行原因。
        manifest_version: 1 表示完整字节清单；2 表示按大小分级；3 只对控制文件绑定字节，
            数据文件绑定路径、大小和纳秒修改时间，去除深度时跳过原生深度目录。
        selected_task_ids: 预览前指定的登记任务号；缺省或 None 表示全量，兼容旧报告。
        executable_ids: 无阻断且有计划的全部任务；一次确认，不可挑选。
    """

    preview_job_id: str
    source: SourceScope
    tool_name: str
    launcher_sha256: str
    tree_sha256: str
    input_sha256: str
    depth: DepthPolicy
    version: Literal["v2.1"]
    tasks: tuple[TaskPlan, ...]
    executable_ids: tuple[str, ...]
    selected_task_ids: tuple[str, ...] | None = None
    manifest_version: Literal[1, 2, 3] = 1

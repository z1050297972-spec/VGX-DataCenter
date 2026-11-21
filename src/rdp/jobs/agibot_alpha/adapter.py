"""沙箱内的独立脚本契约：由工具解释器按文件启动，只用标准库及只读 agibot2lerobot。

平台必须自己传递计划，因为原 convert-episodes 会再次规划；不复制三层算法，不做 monkey patch。
沙箱和宿主仅交换作业暂存中的请求及结果文件；此模块不导入平台、数据库、Web 或平台依赖。
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal


@dataclass(frozen=True)
class AlphaInputs:
    """由 worker 构造的沙箱数据视图，不能从用户请求注入路径。

    Attributes:
        raw_root: 根据全部登记数据块形成的只读布局；不能把未登记兄弟目录带入巡检。
        prepared_root: 受当前预览作业管控的解压目录，执行时只读挂载。
        work_dir: 当前阶段独立暂存根，不能覆盖准备产物或冻结件。
        recipe_dir: 服务端绑定的逐任务配置、规则与工具身份文件所在只读目录。
        depth: 明确映射为提取与转换的 skip_depth，不能使用工具默认值。
    """

    raw_root: Path
    prepared_root: Path
    work_dir: Path
    recipe_dir: Path
    depth: Literal["keep", "remove"]


def discover_tasks(inputs: AlphaInputs) -> tuple[str, ...]:
    """巡检完整登记范围，不从已解压集目录推断全部任务。

    Args:
        inputs: worker 划定的只读输入和当前作业暂存。

    Returns:
        由 survey、Layout、标注、原生观测、观测归档、H5 及本体归档共同发现的任务编号。

    Raises:
        ValueError: 登记范围不能安全表示为工具支持的布局，或路径逃逸。

    Side Effects:
        只读巡检源，禁止更新 atime，不改布局，不解压。

    Time Semantics:
        针对本轮预览快照；确认前重枚举以识别新增任务。
    """
    raise NotImplementedError


def prepare_task(inputs: AlphaInputs, task_id: str) -> Path:
    """复用 extract 按需准备观测，原生 H5 及可按偏移读的本体归档直接读取。

    Args:
        inputs: 经登记验证的源、深度策略和作业暂存。
        task_id: 本次全量巡检发现的单个源任务编号。

    Returns:
        准备回执文件，列出直接读取项、归档来源、准备成员及身份绑定的完成标记。

    Raises:
        ValueError: 身份不匹配、深度要求无法满足、成员越界或已准备文件不完整。
        OSError: 准备空间不可用或读取失败。

    Side Effects:
        已解压源不写不重解；其余仅写本作业暂存。keep 解压深度，remove 跳过深度。

    Time Semantics:
        完整验证后才原子记录完成；中断后仅复用身份和成员均重新核验的完成项。
    """
    raise NotImplementedError


def plan_task(inputs: AlphaInputs, task_id: str) -> Path:
    """生成一次实际工具计划和只读报告投影，不能将裁前体检作为裁后计划。

    Args:
        inputs: 含已验证准备结果和已登记逐任务规则的沙箱视图。
        task_id: 自动发现的任务编号；475 用 agibot_g1_dexhand，其余用 agibot_g1。

    Returns:
        任务预览清单路径，绑定原生 build_plan 全文、组装所需 task_info 和配置规则；
        按 conflict-id 拟名，输出固定 v2.1。保留被阻断原集，不把 skipped 当作放行。

    Raises:
        ValueError: 工具布局或回执不可解析，无法生成可信报告。

    Side Effects:
        仅写当前作业暂存。先用 preview_task 体检，再用 convert.build_plan 调用
        trim.plan_episode_trim；使用登记规则的缓冲、最少余帧及事件保护，对未裁集投影完整原帧序列。保留原始区间和仅报告诊断。

    Time Semantics:
        区间绑定源帧时钟，不使用裁后时间；预览前后快照不符时不得封存。
    """
    raise NotImplementedError


def convert_frozen(inputs: AlphaInputs, plan: Path, plan_sha256: str) -> Path:
    """仅消费经核验的原生计划，不再调用 build_plan、convert_task 或 convert-episodes。

    Args:
        inputs: 已重新核验身份的只读源、准备视图与全新任务输出暂存。
        plan: 服务端已封存、绑定 task_info 的原生计划，只读挂载。
        plan_sha256: 来自已确认报告的 SHA-256，不从计划文件自身采信。

    Returns:
        该任务独立 v2.1 产物目录，未发布。

    Raises:
        ValueError: 摘要、集顺序、深度或原帧序列不符，或任一集未完整转换。

    Side Effects:
        按原计划调用 build_features、stage_episode、assemble；续跑只复用绑定计划摘要的
        暂存。未裁视频不重编码，可变副本不可回写源。禁止调用 run、publish、源清理。

    Time Semantics:
        标准播放时间独立生成，原 int64 纳秒从源保留于 meta/agibot_timestamps.parquet，不经浮点转换。
    """
    raise NotImplementedError


def verify_product(inputs: AlphaInputs, plan: Path, output: Path) -> None:
    """在工具 verify 之外逐集逐帧对照冻结计划和源内容，不以产物自报的索引为证。

    Args:
        inputs: 含原生数据、标注和可信深度策略的只读视图。
        plan: 已验摘要的原生计划，含原集身份、顺序、原帧映射与原 action_config。
        output: 当前任务独立 v2.1 暂存产物，验证时只读。

    Returns:
        无；验证通过才允许该任务进入平台四层检查。

    Raises:
        ValueError: 同数错集、错帧、视频与表格错位、未裁视频字节变化或状态动作损坏；
            原 ns、subtask_index、meta/subtasks.jsonl、动作区间及源证据、逐集或汇总统计不符；
            keep 的实际深度米值与源像素按配置单位换算后的 float32 值、映射、特征或统计不符，或 remove 留下数据或元数据。

    Side Effects:
        调用 verify 并只读比对实际帧内容与源证据；失败留存本任务暂存，不触发入库。

    Time Semantics:
        原集内以 kept_indices 顺序对齐；逐项核对源整型 ns 和独立标准时间轴。
    """
    raise NotImplementedError


def run_request(request: Path, response: Path) -> None:
    """独立脚本入口；只分派上述封闭的受管阶段，不暴露通用工具 CLI。

    Args:
        request: worker 生成的只读阶段请求，含本阶段所需的登记与封存绑定。
        response: 本作业暂存的独立结果文件，未完成时不可见为成功。

    Returns:
        无。

    Raises:
        ValueError: 未知阶段、未绑定的路径、输入协议不符或工具阶段失败。

    Side Effects:
        调用受管阶段并原子写回结果；不向宿主提供任意命令或路径执行能力。

    Time Semantics:
        同步完成当前阶段，期限与取消由宿主控制。
    """
    raise NotImplementedError

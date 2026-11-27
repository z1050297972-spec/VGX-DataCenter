"""worker 的补充校验；用真实源和产物验证工具结果，不再实现工具的三层检测算法。"""

import json
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from rdp.infra.diagnostics import ConflictError, DiagnosticCategory, ExternalError, InputError
from rdp.jobs.agibot_g2 import _freeze, _scope
from rdp.jobs.agibot_g2._annotations import FrameMap, rebuild
from rdp.jobs.agibot_g2._inputs import snapshot
from rdp.jobs.agibot_g2._io import STORAGE_READ_RULE, diagnostic, metadata, warm_directory_tree
from rdp.jobs.agibot_g2._plans import comparison_plan
from rdp.jobs.agibot_g2._stage import Stage
from rdp.jobs.agibot_g2.evidence import FrozenEvidence, PreparedSubset, Workspace
from rdp.jobs.agibot_g2.preparation import adapter_command, registered_adapter_command
from rdp.jobs.agibot_g2.report import Confirmation, EpisodePlan, TaskPlan
from rdp.jobs.conversion.check import check_output
from rdp.jobs.conversion.check_models import CheckReport
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.downloads._ingest_receipt import atomic_json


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
    frozen: FrozenEvidence,
    intent: Confirmation,
    deps: ConversionDependencies,
    workspace: Workspace,
    *,
    task_key: str | None = None,
) -> None:
    """按实时登记与实际文件重新核对整个服务端冻结信封，而非比较 subset_root 字符串。

    Args:
        frozen: 按预览作业从服务端取回的唯一 G2 证据，不接受客户端报告或旧归档结构。
        intent: 用户见到的摘要；执行时是已通过确认关口的原摘要。
        deps: 供 worker 重读登记源、工具、配置及暂存的服务能力。
        workspace: 属于原预览的挂载、标记与策略，不以执行作业替换预览身份。
        task_key: 可选单任务键；为 None 时全量复验全部任务与子集，非空时在全局信封、工具与
            规则核验之外仅扫描该任务对应的登记源、准备子集及复核图。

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
        确认生效前和执行启动前各重验全量；单任务启动前按本任务范围复验，clean 前再绑定其只读快照。
    """
    try:
        if intent.digest != frozen.report.digest or _freeze.fingerprint(frozen) != intent.digest:
            raise ConflictError((diagnostic("冻结报告摘要不符", DiagnosticCategory.CONFLICT),))
        _freeze.verify(frozen, workspace, deps, task_key=task_key)
    except (ValueError, KeyError, OSError, TypeError) as error:
        raise ConflictError(
            (diagnostic(f"需重新预览：{error}", DiagnosticCategory.CONFLICT),)
        ) from error
    if not any(t.executable for t in frozen.report.tasks):
        raise InputError((diagnostic("没有可执行任务"),))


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
    plan = episode.plan
    try:
        if plan.kept is None or plan.before is None or plan.after != len(plan.kept):
            raise InputError((diagnostic("没有完整的冻结原帧序列"),))
        src = episode.source.root
        dst = episode.new_root
        if dst.resolve() != dst or src.is_relative_to(dst) or dst.is_relative_to(src):
            raise InputError((diagnostic("禁止在输入目录或其别名上原地修正"),))
        path = dst / "meta/info.json"
        out = metadata(path)
        rebuild(
            metadata(src / "meta/info.json"),
            out,
            (str(plan.source_episode), str(episode.new_episode)),
            FrameMap(plan.kept, plan.before),
        )
        atomic_json(path, json.dumps(out, ensure_ascii=False, allow_nan=False) + "\n")
    except (ValueError, KeyError, TypeError) as error:
        raise InputError((diagnostic(str(error)),)) from error
    except OSError as error:
        raise ExternalError(
            (diagnostic("无法安全读取或原子替换标注", DiagnosticCategory.EXTERNAL),)
        ) from error


def remap_subset_annotations(
    source: PreparedSubset, new_root: Path, episodes: tuple[EpisodePlan, ...]
) -> None:
    """按子集一次读入并原子写回全部集标注，避免逐集反复重写 NAS meta/info.json。

    Args:
        source: 同一冻结任务、子集的受管输入。
        new_root: 本任务私有输出中生成的子集目录，不得与源目录重叠。
        episodes: 该子集按输出顺序排列的全部冻结集计划。

    Returns:
        无；全部集标注结果与逐集调用 remap_annotations 完全一致。

    Raises:
        InputError: 任一集缺少保留帧序列、路径重叠、受保护帧被删或标注非法。
        ExternalError: 无法安全读取或原子替换 meta/info.json。

    Side Effects:
        仅对 new_root/meta/info.json 执行一次原子替换，不修改源目录。

    Time Semantics:
        clean 后、statistics 与四层检查前执行一次。
    """
    try:
        src = source.root
        if (
            new_root.resolve() != new_root
            or src.is_relative_to(new_root)
            or new_root.is_relative_to(src)
        ):
            raise InputError((diagnostic("禁止在输入目录或其别名上原地修正"),))
        path = new_root / "meta/info.json"
        src_meta = metadata(src / "meta/info.json")
        out_meta = metadata(path)
        for index, plan in enumerate(episodes):
            if plan.kept is None or plan.before is None or plan.after != len(plan.kept):
                raise InputError((diagnostic("没有完整的冻结原帧序列"),))
            rebuild(
                src_meta,
                out_meta,
                (str(plan.source_episode), str(index)),
                FrameMap(plan.kept, plan.before),
            )
        atomic_json(path, json.dumps(out_meta, ensure_ascii=False, allow_nan=False) + "\n")
    except (ValueError, KeyError, TypeError) as error:
        raise InputError((diagnostic(str(error)),)) from error
    except OSError as error:
        raise ExternalError(
            (diagnostic("无法安全读取或原子替换标注", DiagnosticCategory.EXTERNAL),)
        ) from error


def validate_task_output(
    task: TaskPlan, output: Path, frozen: FrozenEvidence, *, tool_verified: bool = False
) -> tuple[tuple[str, CheckReport], ...]:
    """逐子集核对表格与源映射、视频约束，再运行平台四层检查。

    Args:
        task: 原报告内单个可执行任务，必须完整包含全部原子集和原集。
        output: 该任务的独占新目录，不是工具声明的任意输出位置。
        frozen: 实际输入快照、源映射、每集确切原帧及深度动作。
        tool_verified: 当前任务执行已复核登记双指纹时为真；独立检查仍复核。

    Returns:
        每个原子集相对目录与 check_output(v2.1) 的四层结论；任何一项失败不能整任务入库。

    Raises:
        InputError: 换集、换子集、表格同数错帧、未裁视频字节不一致或裁后 RGB 解码帧数不符；
            深度保留的内容、特征或统计不符，去除后有残留/误删非深度，标注或统计校验失败。
        ExternalError: 不能完成工具格式复核、视频解码或表格独立比对。

    Side Effects:
        无（读真实源、输出视频、表格及元数据；不重编码裁后 RGB 做逐像素比对）。

    Time Semantics:
        完成各集重映射后检查全部子集，尚未入库；发现部分失败时保留证据。
    """
    materials = {s.relative_dir: s for s in frozen.subsets if s.task_key == task.task_key}
    inputs = tuple(s.root for s in materials.values())
    out_dirs = _scope.output_subset_dirs(tuple(s.relative_dir for s in task.subsets))
    planned = set(out_dirs)
    actual = {
        str(Path(f.relative).parent.parent)
        for f in snapshot(output)
        if Path(f.relative).parts[-2:] == ("meta", "info.json")
    }
    if (
        not task.executable
        or task not in frozen.report.tasks
        or actual != set(out_dirs.values())
        or set(materials) != planned
    ):
        raise InputError((diagnostic("任务或子集集合不完整"),))
    tool = dict(frozen.tools)[task.task_key]
    checks: list[tuple[str, CheckReport]] = []
    with TemporaryDirectory() as temp:
        work = Workspace(int(frozen.report.preview_id), Path(temp), (*inputs, output), task.depth)
        command = registered_adapter_command if tool_verified else adapter_command
        stage = Stage(work, tool, partial(command, workspace=work, tool=tool))
        for sub in task.subsets:
            src, dst = materials[sub.relative_dir], output / out_dirs[sub.relative_dir]
            warm_directory_tree(src.root)
            warm_directory_tree(dst)
            _check_subset_annotations(src, dst, sub.episodes)
            try:
                stage.invoke(
                    "compare",
                    {
                        "source": str(src.root),
                        "output": str(dst),
                        "episodes": [comparison_plan(e) for e in sub.episodes],
                    },
                )
            except ExternalError as error:
                if error.diagnostics[0].rule == STORAGE_READ_RULE:
                    raise
                raise InputError((diagnostic(error.diagnostics[0].actual),)) from error
            checks.append((sub.relative_dir, check_output(dst, "v2.1", source_root=src.root)))
    return tuple(checks)


def _check_subset_annotations(
    source: PreparedSubset, new_root: Path, episodes: tuple[EpisodePlan, ...]
) -> None:
    """按子集一次读取源和目标元数据并独立投影，拒绝 clean 后标注被替换。"""
    import copy

    src = metadata(source.root / "meta/info.json")
    actual = metadata(new_root / "meta/info.json")
    expected = copy.deepcopy(actual)
    try:
        for index, plan in enumerate(episodes):
            rebuild(
                src,
                expected,
                (str(plan.source_episode), str(index)),
                FrameMap(plan.kept or (), plan.before or 0),
            )
        if expected != actual:
            raise ValueError("产物标注与保留帧不符")
    except (ValueError, KeyError, TypeError) as error:
        raise InputError((diagnostic(str(error)),)) from error

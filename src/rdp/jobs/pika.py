"""Pika 原生目录适配契约（作业领域层，ADR 0004、0006）；不负责网页、编码或导航层写入。

登记名称为 pika2lerobot，工具输入、数据块筛选和 CleaningReport.source_format
统一使用 pika_native，输出固定 lerobot/v3.0。不把通用 hdf5 当成 Pika。复用
cleaning_preview_pika2lerobot、convert_pika2lerobot 和既有检查/入库装配：管理员提交，
CPU 作业、中断不重跑，网页只向索引提交恰好一个已登记数据块编号、不访问存储根。
报告复用每集的 FileReport/EpisodeReport 和 fatal_issues，集号和输入摘要随报告持久化。
仅 Pika 报告允许同步和通用质量检查规则为空；网页显示 HDF5 预检范围，不伪造对齐统计。
从预览发起转换时只接受按 file_index 的 excluded_files，拒绝非空 excluded_episodes。
保留项取报告对应的源集号，不把 file_index 当集号；容量按保留集 input_bytes
加既有比例和预留量估算，不乘二次裁剪倍率。复用现有检查和自动入库权限。

登记器验证启动器和 Python 源码树；YAML 走登记包 models 的配置指纹，不假设源码树包含
YAML。Pika 由 models 注册预览，manifest.cleaning 可空，不放松其他工具清单。
预览模板使用 config/inputs/result/episodes；定向复核用同一模板传 --episodes，
全量预览省略该选项和其值。转换模板使用 config/inputs/output/format/episodes。
Pika 以定向复核代替转换前通用 verify，不跑整目录 verify，以免已剔除的坏集阻塞转换。
预览和报告现有 rules_sha256 取 ASCII 文本
“pika-preflight-v1:源码树SHA-256:生效YAML的SHA-256”的 SHA-256；
复用既有 binary_sha256、config_sha256 和血缘字段，不新增数据库列或伪造规则文件。

进度键 pika2lerobot-events；预览复用四阶段，转换复用六阶段。每行进度有 event=progress，
stage 为本次允许的 preview/scan/convert 之一，严格整数 done、整数或空 total、单位“集”。
完成当前集扫描或写入后才增加；全量枚举前总数可空，定向复核和转换的总数须等于保留集数。
阶段或计数倒退、越界或总数不符的事件记警告，不交给 ProgressReporter；保留有界日志，
不伪造进度，成败以退出码和产物核对为准。
"""

from __future__ import annotations

import hashlib
import json
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field

from rdp.infra.diagnostics import (
    ConflictError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
    InputError,
)
from rdp.jobs.processes import ToolCommand, run_terminal_process
from rdp.jobs.sandbox import SandboxSpec
from rdp.jobs.terminal._pika2lerobot import Pika2LerobotParser
from rdp.jobs.tool_environment import offline_tool_argv
from rdp.tools.pika_managed._io import read_regular
from rdp.tools.pika_managed._spec import (
    CONFIG_BYTES,
    DIAGNOSTIC_TEXT,
    MAX_EPISODE_FRAMES,
    MAX_EPISODE_NUMBER,
    MAX_EPISODES,
    MAX_SCAN_RESULT_BYTES,
)

if TYPE_CHECKING:
    from rdp.jobs.execution import ExecutionContext

_PREVIEW_TIMEOUT_S = 12 * 60 * 60.0
_PRODUCT_TIMEOUT_S = 300.0


@dataclass(frozen=True)
class PikaSource:
    """一个从规范入口解析的 Pika 数据块，不是浏览器传入的磁盘路径。

    Attributes:
        dataset_id: 非空平台数据集编号。
        source_id: 非空且属于该数据集的已登记数据块编号。
        root: worker 解析并核对过存储根和格式的规范绝对路径。
    """

    dataset_id: str
    source_id: str
    root: Path


@dataclass(frozen=True)
class PikaTool:
    """在线核对后的工具与生效配置；预览和转换都必须验证同一配置。

    Attributes:
        launcher: 登记启动器绝对路径，提供托管入口。
        config: 登记包 models 里的生效 YAML 绝对路径，而非旧 CLI 的内置默认文件。
        launcher_sha256: 登记启动器 SHA-256，64 位小写十六进制。
        source_tree_sha256: 已验证的 Python 源码树 SHA-256，64 位小写十六进制。
        converter_sha256: 已验证 program.tree 内固定相对路径 hdf5_to_lerobot_v30.py
            的文件 SHA-256，64 位小写十六进制，与工具产物的同名字段比较。
        config_sha256: 实际 YAML 字节 SHA-256，64 位小写十六进制。
        preview_template: 从当前已验证清单取得的非空参数模板，不含启动器。
        convert_template: 从同一清单取得的非空参数模板，是转换参数顺序和命令名的唯一来源。
    """

    launcher: Path
    config: Path
    launcher_sha256: str
    source_tree_sha256: str
    converter_sha256: str
    config_sha256: str
    preview_template: tuple[str, ...]
    convert_template: tuple[str, ...]


@dataclass(frozen=True)
class PikaEpisodeSnapshot:
    """原生集的预检证据，不能用集目录的修改时间代替实际帧文件。

    Attributes:
        episode_number: 源 episodeN 的集号，0 至 MAX_EPISODE_NUMBER；不是输出集号。
        frame_count: HDF5 对齐帧数，1 至 MAX_EPISODE_FRAMES；未知或无效时为 None。
        input_bytes: HDF5 与所引用相机文件的字节数（同一文件只计一次）；未知时为 None。
        hdf5_sha256: HDF5 文件内容 SHA-256，64 位小写十六进制；不可读时为 None。
        snapshot_sha256: HDF5 指纹和规范相对图片路径、长度、纳秒修改时间的摘要，64 位小写
            十六进制；不是图片内容哈希。每项必须先核对文件类型，不跟随符号链接。
        fatal_issues: 平台诊断，定位到集、字段或文件；为空时以上计数和指纹必须全部有效，
            并且字节数为正。非空表示不能保留，不伪造帧数或补图。
    """

    episode_number: int
    frame_count: int | None
    input_bytes: int | None
    hdf5_sha256: str | None
    snapshot_sha256: str | None
    fatal_issues: tuple[Diagnostic, ...]


@dataclass(frozen=True)
class PikaPreviewSnapshot:
    """平台持久化已有清洗预览的一部分，绑定来源、工具和报告里的集。

    Attributes:
        source: 本次预览解析的唯一已登记数据块。
        tool: 实际扫描时的工具身份：四项摘要与托管模板随报告 JSON 持久化，
            不替换既有顶层指纹；执行时重新读登记并逐项比对。
        episodes: 集号唯一的非空快照，按数值升序；允许各集均不可转换。
    """

    source: PikaSource
    tool: PikaTool
    episodes: tuple[PikaEpisodeSnapshot, ...]


@dataclass(frozen=True)
class PikaScanRuntime:
    """预检的受管进程输入；不在平台解释器引入 h5py。

    Attributes:
        sandbox: 与清洗 worker 相同的沙箱构造器；生产缺失 bwrap 时失败，不降级。
        readonly_roots: 全部登记的只读存储根绝对路径。
        scratch: 本次执行独占的本机临时控制目录；是工具唯一持久可写绑定点，
            不得位于任何登记存储根，退出后由调用方清理。
    """

    sandbox: Callable[[tuple[str, ...], SandboxSpec, tuple[Path, ...]], tuple[str, ...]]
    readonly_roots: tuple[Path, ...]
    scratch: Path


@dataclass(frozen=True)
class PikaConversionRequest:
    """受管转换的已复核请求；由 worker 组装，不直接从网页 JSON 构造。

    Attributes:
        selection: 通过 verify_pika_selection 的保留快照，含已核对来源和工具指纹。
        stage: worker 在登记可写根用既有规则新建的规范绝对目录，固定为
            暂存/转换/正整数作业编号，逐层无链接且与输入不重叠。工具只在本目录写入临时
            编码目录、离线缓存和新 out；平台另在同目录排他创建回执和检查文件。
    """

    selection: PikaPreviewSnapshot
    stage: Path


def scan_pika_episodes(
    context: ExecutionContext,
    source: PikaSource,
    tool: PikaTool,
    runtime: PikaScanRuntime,
    episode_numbers: tuple[int, ...] | None,
) -> PikaPreviewSnapshot:
    """在工具解释器中读 HDF5 和六路图片引用，产生可复核的原生集快照。

    Args:
        context: 当前 worker 作业；使用其取消检查、进度和进程日志。
        source: 已通过存储在线检查的 Pika 数据块；只读其直接子集。
        tool: 已验证指纹的托管启动器及生效 YAML。
        runtime: 沙箱、登记根和独占的临时结果目录。
        episode_numbers: 非空、无重复的待复核源集号；None 表示预览全部原生集。

    Returns:
        非空快照，按源集号升序。只接受 episode0 或 episode 加无前导零的 ASCII 十进制
        整数；拒绝 episode01 等数字别名，其他无关条目忽略。定向复核为每个请求集返回一条，
        即使全部已删除。缺失、权限不足、坏 HDF5 或缺图片、越界、链接/非普通文件产生
        致命诊断；全是坏集也返回报告，但不能转换。
        所用 HDF5 字段须是本文件内硬链接，禁外部链接、虚拟数据集和外部数据存储。
        size 必须为正；按配置检查两侧位姿形状 (N, 6)、开合形状 (N,) 或 (N, 1) 及有限值，
        四路 RGB 和两路深度的路径数组均为 N 行，逐个以只读文件打开验证。沿用旧工具
        规范相对路径和采集机 /home/agilex/data/episode{N}/ 的精确历史前缀，N 必须与当前
        集号相同。后者只重定位到本集的对应相机目录，不访问原绝对路径。拒绝其他绝对路径、
        父级分量、控制符，以及 episodeN 目录和集内任一层符号链接。

    Raises:
        InputError: 全量预览无原生集或有数字别名，定向复核的集号参数为空、重复或越界，
            或超过具名枚举/读取预算；定向复核中的磁盘缺集不是参数错误。
        ConflictError: HDF5、图片引用或工具配置在本次读取前后的证据不一致。
        ExternalError: 存储根无法枚举或沙箱、子进程、结果读取失败或超时。
        JobCancelledError: 作业被取消；不把取消转成坏集诊断或成功报告。
        WorkerStoppingError: worker 停止，进程按框架边界回收，不保存部分报告。

    Side Effects:
        复用 offline_tool_argv、bwrap 和受管进程；仅在本机 scratch 交换有界结果，
        写日志和逐集进度，不写存储根、不生成图片或 Python 缓存。全量核对引用和数值；
        不解码或抽样判定图像质量，转换时才解码。

    Time Semantics:
        复用清洗预览 12 小时上限，单调计时，逐集、有界文件批次和进程等待检查取消。
        保存预览前对同一输入规则核对前后两份快照；执行前只复核保留集。HDF5 第 t 行
        就是输出第 t 帧；不重排、插帧、重算时间戳。
    """
    numbers = None if episode_numbers is None else _episode_numbers(episode_numbers)
    if not all(
        _absolute(path) for path in (source.root, tool.launcher, tool.config, runtime.scratch)
    ):
        raise InputError((_problem("输入、工具和本机临时目录须为规范绝对路径"),))
    if any(runtime.scratch.is_relative_to(path) for path in (source.root, *runtime.readonly_roots)):
        raise InputError((_problem("临时控制目录不能位于数据存储中"),))
    try:
        with TemporaryDirectory(prefix="pika-scan-", dir=runtime.scratch) as name:
            rows = _run_scan(context, source, tool, replace(runtime, scratch=Path(name)), numbers)
    except (OSError, ValueError) as error:
        raise ExternalError(
            (_problem("无法核对 Pika 工具或读取预检结果", category=DiagnosticCategory.EXTERNAL),)
        ) from error
    return PikaPreviewSnapshot(source, tool, rows)


class _ScanEpisode(BaseModel):
    """不可信工具输出只传已限长的字段；作业诊断由平台组装。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    episode_number: int = Field(ge=0, le=MAX_EPISODE_NUMBER)
    frame_count: int | None = Field(ge=1, le=MAX_EPISODE_FRAMES)
    input_bytes: int | None = Field(gt=0)
    hdf5_sha256: str | None = Field(pattern=r"^[0-9a-f]{64}$")
    snapshot_sha256: str | None = Field(pattern=r"^[0-9a-f]{64}$")
    issue: str | None = Field(min_length=1, max_length=DIAGNOSTIC_TEXT)


class _ScanResult(BaseModel):
    """单个文件传回结果，拒绝超额重复和混用成功、失败的记录。"""

    model_config = ConfigDict(extra="forbid", strict=True)
    status: Literal["ok", "input", "conflict"]
    episodes: list[_ScanEpisode] = Field(default_factory=list, max_length=MAX_EPISODES)
    message: str | None = Field(default=None, min_length=1, max_length=DIAGNOSTIC_TEXT)


def _run_scan(
    context: ExecutionContext,
    source: PikaSource,
    tool: PikaTool,
    runtime: PikaScanRuntime,
    numbers: tuple[int, ...] | None,
) -> tuple[PikaEpisodeSnapshot, ...]:
    """走同一个登记命令进行全量或定向核对，避免沿用旧工具整目录 verify。"""

    def check_config() -> None:
        raw = read_regular(tool.config.parent, tool.config.name, CONFIG_BYTES)
        if hashlib.sha256(raw).hexdigest() != tool.config_sha256:
            raise ConflictError((_problem("托管配置已变化", category=DiagnosticCategory.CONFLICT),))

    scratch = runtime.scratch
    template = tool.preview_template
    values = {
        "{config}": str(tool.config),
        "{inputs}": str(source.root),
        "{result}": str(scratch / "scan.json"),
    }
    marker = template.index("{episodes}")
    if marker == 0 or template[marker - 1] != "--episodes":
        raise ValueError("预览模板没有合法的保留集选项")
    if numbers is None:
        template = (*template[: marker - 1], *template[marker + 1 :])
    else:
        values["{episodes}"] = ",".join(map(str, numbers))
    argv = (str(tool.launcher), *_expand(template, values))
    context.reporter.check_cancelled()
    check_config()
    before = context.reporter.snapshot().progress
    context.reporter.check_cancelled()
    if before is None:
        raise ValueError("预检需要已初始化的作业进度")
    command = ToolCommand(
        "Pika 预检",
        runtime.sandbox(
            offline_tool_argv(scratch, argv), SandboxSpec((scratch,)), runtime.readonly_roots
        ),
        scratch,
        _PREVIEW_TIMEOUT_S,
    )
    if before.stage_index == 3:
        run_terminal_process(
            command,
            context.reporter,
            context.log,
            context.clock,
            parser=Pika2LerobotParser(
                before.stage_count,
                before.stage_index,
                "preview" if numbers is None else "scan",
                expected=None if numbers is None else len(numbers),
            ),
        )
    else:
        # 收尾不是再次进入扫描阶段，逐集证据仍进日志。
        context.run_process(command)
    check_config()
    result = _ScanResult.model_validate_json(
        read_regular(scratch, "scan.json", MAX_SCAN_RESULT_BYTES)
    )
    return _scan_rows(result, numbers)


def _scan_rows(
    result: _ScanResult, numbers: tuple[int, ...] | None
) -> tuple[PikaEpisodeSnapshot, ...]:
    """核对输出行的身份与证据，无法解释的子进程响应不能变成可转换行。"""
    if not result.episodes and result.message:
        if result.status == "input":
            raise InputError((_problem("Pika 预检拒绝输入：" + result.message),))
        if result.status == "conflict":
            raise ConflictError(
                (
                    _problem(
                        "预检期间证据变化：" + result.message, category=DiagnosticCategory.CONFLICT
                    ),
                )
            )
    if result.status != "ok" or result.message is not None:
        raise ValueError("Pika 预检结果状态与数据不符")
    returned = tuple(item.episode_number for item in result.episodes)
    if returned != _episode_numbers(returned) or (numbers is not None and returned != numbers):
        raise ValueError("Pika 子进程返回了不同的集号或顺序")
    snapshots: list[PikaEpisodeSnapshot] = []
    for item in result.episodes:
        issues = () if item.issue is None else (_problem(item.issue, episode=item.episode_number),)
        snapshot = PikaEpisodeSnapshot(
            item.episode_number,
            item.frame_count,
            item.input_bytes,
            item.hdf5_sha256,
            item.snapshot_sha256,
            issues,
        )
        if not issues and not _complete(snapshot):
            raise ValueError("可转换集缺少完整的输入证据")
        snapshots.append(snapshot)
    return tuple(snapshots)


def verify_pika_selection(
    preview: PikaPreviewSnapshot,
    current: PikaPreviewSnapshot,
    kept_numbers: tuple[int, ...],
) -> PikaPreviewSnapshot:
    """在建暂存之前核对选择和执行时快照，返回唯一有效的按集选择。

    Args:
        preview: 已成功完成且被既有预览身份核对绑定的冻结报告。
        current: 由同一规则刚复核出的保留集快照；缺失集不得静默省略。
        kept_numbers: 本次选择的非空、无重复源集号；不能包含预览未列出的集。

    Returns:
        来自冻结报告、按数值升序的保留集快照及原稿来源、工具身份。

    Raises:
        InputError: 保留列表为空、有重复、选了未知或预览已判致命的集。
        ConflictError: 已登记来源/工具、启动器/脚本/YAML 指纹、HDF5 或图片快照变化，
            或复核集缺失或变成致命；诊断要求重新预览。

    Side Effects:
        无；只比较值，不修改报告或存储。调用方先做在线检查，并在建暂存前完成本核对
        和容量预检。写完后、发布前再次用同样规则复核所选输入；若此时发生冲突，保留
        已产生的暂存和失败诊断，不写成功回执、不发布成功或触发入库。

    Time Semantics:
        同步比较预览与复核时所见的输入，不是存储锁或原子快照；不保证发现同大小、
        同修改时间的图片内容替换，或换入又换回的瞬时改动。
    """
    numbers = _episode_numbers(kept_numbers)
    planned = {item.episode_number: item for item in preview.episodes}
    if any(number not in planned or not _complete(planned[number]) for number in numbers):
        raise InputError((_problem("保留集未出现在预览中或不可转换"),))
    kept = tuple(planned[number] for number in numbers)
    if current.source != preview.source or current.tool != preview.tool or current.episodes != kept:
        raise ConflictError(
            (_problem("来源、登记工具或保留集已变化", category=DiagnosticCategory.CONFLICT),)
        )
    return replace(preview, episodes=kept)


def pika_convert_argv(request: PikaConversionRequest) -> tuple[str, ...]:
    """构造托管转换命令，仅编码已选源集。

    Args:
        request: 通过路径、登记和空间门禁的 worker 请求；含已新建的 stage。

    Returns:
        登记启动器绝对路径及从 request.selection.tool 的已验证 convert_template
        展开的受管模式参数，不另维护参数模板。显式传生效 config、单个输入、
        v3.0、stage 下 out 和 --episodes 的逗号分隔十进制升序集号。按数量和集号上限，
        该参数最多 45055 ASCII 字节。配置锁定 30 fps、源定位系、encoderAngle、
        列顺序 6D 位姿和 same_step，四路 RGB 视频及两路无损 16 位深度图。
        兜底任务由工具直接读生效 YAML 的 rdp.fallback_task（1 至 200 Unicode 码点，
        无控制符、首尾空白），不另收网页参数。源任务按 instructions/full_instructions/text、
        instruction 的顺序读第一个合法文本：UTF-8 去掉首尾空白后非空，长度同兜底限制，
        拒绝控制符、null 字符串、绝对路径或 .npy 文件路径；缺失、非法类型或编码则忽略，
        合法源任务均不存在才用兜底。先按预检相同的 HDF5 链接规则核对可选任务字段；
        外部依赖仍是坏集，不因任务字段可选而跟随或绕过。

    Raises:
        InputError: 请求缺保留集、输入或 stage 词法不合约，或登记模板不能安全展开。

    Side Effects:
        无；不读盘、调 shell 或建目录。真实路径与防别名重叠由 worker 在进入沙箱前验证。
        受管入口独立于原 CLI，须核对固定 stage 结构并无链接，只以排他发布操作新建 out。
        禁用覆盖选项；旧 CLI 禁 NAS 输出的规则不变。调用方使用离线环境和仅 stage
        可持久写入的沙箱，不在共享工具缓存落产物。

    Time Semantics:
        同步构造。调用方沿用转换进程 12 小时上限和取消语义；中断后不可覆盖重试。
    """
    selected = request.selection
    tool, source, stage = selected.tool, selected.source.root, request.stage
    if not all(_absolute(path) for path in (source, stage, tool.launcher, tool.config)):
        raise InputError((_problem("转换命令路径须为规范绝对路径"),))
    if (
        stage.parts[-3:-1] != ("暂存", "转换")
        or not re.fullmatch(r"[1-9][0-9]*", stage.name)
        or source.is_relative_to(stage)
        or stage.is_relative_to(source)
    ):
        raise InputError((_problem("输出不在本作业的独立转换暂存目录"),))
    numbers = tuple(item.episode_number for item in selected.episodes)
    if numbers != _episode_numbers(numbers) or not all(map(_complete, selected.episodes)):
        raise InputError((_problem("转换仅接受完成复核的升序保留集"),))
    values = {
        "{config}": str(tool.config),
        "{inputs}": str(source),
        "{output}": str(stage / "out"),
        "{format}": "v3.0",
        "{episodes}": ",".join(map(str, numbers)),
    }
    return (str(tool.launcher), *_expand(tool.convert_template, values))


def _episode_numbers(numbers: tuple[int, ...]) -> tuple[int, ...]:
    """同一规则限制复核输入与单个命令参数的编码长度。"""
    if (
        not 1 <= len(numbers) <= MAX_EPISODES
        or any(type(item) is not int or not 0 <= item <= MAX_EPISODE_NUMBER for item in numbers)
        or len(set(numbers)) != len(numbers)
    ):
        raise InputError((_problem("保留集必须非空、集号唯一且在支持范围内"),))
    return tuple(sorted(numbers))


def _complete(item: PikaEpisodeSnapshot) -> bool:
    """不可转换的报告行即使有已知帧数和指纹也不能当作快照证据。"""
    return (
        not item.fatal_issues
        and item.frame_count is not None
        and 1 <= item.frame_count <= MAX_EPISODE_FRAMES
        and item.input_bytes is not None
        and item.input_bytes > 0
        and all(
            re.fullmatch(r"[0-9a-f]{64}", digest or "")
            for digest in (item.hdf5_sha256, item.snapshot_sha256)
        )
    )


def _absolute(path: Path) -> bool:
    """只做词法核对；worker 解析后的路径不得再接受父级跳转。"""
    return path.is_absolute() and ".." not in path.parts and "\x00" not in str(path)


def _expand(template: tuple[str, ...], values: dict[str, str]) -> tuple[str, ...]:
    """占位符必须占独立参数，不做属性查找，也不允许覆盖模式。"""
    if any(template.count(key) != 1 for key in values) or any(
        "\x00" in arg
        or arg.split("=", 1)[0] in {"--force", "--overwrite", "--allow-nas"}
        or (("{" in arg or "}" in arg) and arg not in values)
        for arg in template
    ):
        raise InputError((_problem("托管工具模板含未知或重复占位符、或启用了覆盖选项"),))
    return tuple(values.get(arg, arg) for arg in template)


def _problem(
    actual: str,
    *,
    category: DiagnosticCategory = DiagnosticCategory.INPUT,
    episode: int | None = None,
) -> Diagnostic:
    """在作业边界给出统一可操作的诊断，不直接展示下层异常内容。"""
    scope = (DiagnosticObject(key="tool", value="pika2lerobot"),)
    if episode is not None:
        scope += (DiagnosticObject(key="episode", value=f"episode{episode}"),)
    return Diagnostic(
        level=DiagnosticLevel.ERROR,
        category=category,
        stage="Pika 核对",
        source="平台",
        objects=scope,
        rule="Pika 转换契约",
        actual=actual,
        expected="有效且未变化的 Pika 保留集、登记工具和受管暂存",
        consequence="停止当前作业，不发布产物",
        next_step="检查详情、修正输入或重新生成清洗预览",
    )


def check_pika_provenance(context: ExecutionContext, request: PikaConversionRequest) -> str:
    """收尾交叉核对已选源集、溯源文件和实际 LeRobot 集索引。

    Args:
        context: 当前转换 worker；提供受管进程和取消边界。
        request: 转换所用的相同请求；只读 stage/out，不接受任意输出位置。

    Returns:
        已核对的 meta/conversion_provenance.json 字节 SHA-256，64 位小写十六进制。
        复用登记版本的原字段：source_directory、converter_sha256、config_sha256、
        episode_mapping（严格源 episodeN 字符串、从零连续的整型 episode_index、
        正整型 frames 和 64 位小写 hdf5_sha256），以及姿态、开合、动作与时间策略字段。
        逐项与请求比较；meta/info.json 的版本、帧率、状态/action 维度与六路特征，以及
        v3.0 meta/episodes 中实际 episode_index/length 须与映射和总数分别一致。
        深度特征是 Parquet 中的图像，不走视频层；无损 16 位毫米值由合成样本回读验证。

    Raises:
        ExternalError: 产物缺失、非普通文件、超限、出现链接，索引、指纹或数据约定不符，
            或核对进程失败。保留暂存诊断，不发布成功或触发入库。
        JobCancelledError: 核对被取消，进程有界回收，不标记成功。
        WorkerStoppingError: worker 停止，不自动以同一 stage 重跑。

    Side Effects:
        启动受管的有界子进程读元数据，逐层不跟随链接；仅在 stage 交换核对结果。
        不改 out。调用方成功后把已选源集号、溯源摘要和预览编号放进既有转换回执，
        把回执文件原始字节的 SHA-256 存入本地作业的 ConversionResult.receipt_sha256。
        入库把核对后的事实写入血缘参数。不把 Pika 元数据写入 info.json 顶层。

    Time Semantics:
        finalize 和退出成功后、发布转换结果前，复用现有 300 秒产物核对上限。
        入库检查和实际移动前（持暂存互斥锁）分别用本地作业记录的回执摘要验证回执，
        并核对暂存溯源文件摘要与回执、冻结保留集一致；拒绝摘要缺失或任何不符。
    """
    stage = request.stage
    selection = request.selection
    try:
        _check_stage(stage)
        with TemporaryDirectory(prefix="pika-check-", dir=stage) as name:
            directory = Path(name)
            expected = directory / "expected.json"
            with expected.open("x", encoding="utf-8") as stream:
                json.dump(_product_expectation(selection), stream)
            context.run_process(
                ToolCommand(
                    "Pika 产物核对",
                    (
                        sys.executable,
                        "-m",
                        "rdp.jobs.conversion._pika_product",
                        str(stage),
                        str(expected),
                        str(directory / "checked.sha256"),
                    ),
                    directory,
                    _PRODUCT_TIMEOUT_S,
                )
            )
            digest = read_regular(directory, "checked.sha256", 64).decode("ascii")
            return _valid_digest(digest)
    except (OSError, ValueError) as error:
        raise ExternalError(
            (_problem("暂存产物或核对结果不可读", category=DiagnosticCategory.EXTERNAL),)
        ) from error


def _product_expectation(selection: PikaPreviewSnapshot) -> dict[str, object]:
    """只交接冻结后的期待值，不从工具产物推导源集顺序。"""
    return {
        "source_directory": str(selection.source.root),
        "config_sha256": selection.tool.config_sha256,
        "converter_sha256": selection.tool.converter_sha256,
        "episode_mapping": [
            {
                "source_episode": f"episode{item.episode_number}",
                "episode_index": index,
                "frames": item.frame_count,
                "hdf5_sha256": item.hdf5_sha256,
            }
            for index, item in enumerate(selection.episodes)
        ],
    }


def _check_stage(stage: Path) -> None:
    """拒绝非规范暂存路径。"""
    if stage.is_symlink() or stage.resolve(strict=True) != stage:
        raise ValueError("暂存位置不是受管规范路径")


def _valid_digest(digest: str) -> str:
    """子进程只允许返回 64 字节小写十六进制。"""
    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("产物核对未返回完整摘要")
    return digest

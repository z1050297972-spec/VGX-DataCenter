"""转换执行（领域层，M4-03）；复用工具登记、bwrap和受管进程，只写新暂存目录。

本模块只编排六阶段，不实现 MCAP/AgiBot 到 LeRobot 的转换算法，也不负责入库。
"""

import hashlib
import json
import math
import shutil
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import Engine

from rdp.infra.config import StorageRootConfig, ToolsConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import (
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
    InputError,
)
from rdp.infra.storage import StorageAccessChecker
from rdp.infra.timeutil import ensure_utc
from rdp.jobs.cleaning import _pika
from rdp.jobs.cleaning._g2 import validate_paths
from rdp.jobs.cleaning.records import CleaningPreview
from rdp.jobs.conversion._check_data import MAX_INFO_BYTES, safe
from rdp.jobs.conversion._cleaning import (
    CleaningRuntime,
    check_files,
    check_output,
    finish_cleaning,
    preview_selection,
)
from rdp.jobs.conversion._cleaning_selection import Selection
from rdp.jobs.conversion._output_storage import select_root
from rdp.jobs.conversion.parameters import ConversionParameters, selected_inputs, tool_parameters
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.pika import (
    PikaConversionRequest,
    PikaScanRuntime,
    PikaSource,
    check_pika_provenance,
    pika_convert_argv,
    scan_pika_episodes,
    verify_pika_selection,
)
from rdp.jobs.processes import ToolCommand, run_terminal_process
from rdp.jobs.registry import StorageUse
from rdp.jobs.sandbox import SandboxSpec, sandbox_argv
from rdp.jobs.storage import check_storage_before_job
from rdp.jobs.terminal import create_terminal_parser
from rdp.jobs.terminal._pika2lerobot import Pika2LerobotParser
from rdp.jobs.tool_cache import tool_cache_dir
from rdp.jobs.tool_environment import offline_tool_argv
from rdp.jobs.types import ConversionResult, JobProgress
from rdp.tools.pika_managed._io import read_regular
from rdp.tools.registry import RegisteredTool, ToolConfiguration, load_tool_registry

# M4-03约定，单次verify或convert最多12小时；取消仍走框架的秒级检查与回收。
CONVERSION_TIMEOUT_S = 12 * 60 * 60.0
# 收尾只读小型元信息，上限1MiB，防止损坏文件造成无界内存。
OUTPUT_INFO_MAX_BYTES = 1024 * 1024
# 六阶段名称是M4.5-03的展示契约，不由工具输出自由改名。
CONVERSION_STAGES = ("核对工具", "核对输入", "扫描", "转换", "剔除", "收尾")


def _sandbox(argv: tuple[str, ...], spec: SandboxSpec, roots: tuple[Path, ...]) -> tuple[str, ...]:
    """生产必须经bwrap，不因程序缺失或隔离失败退回宿主执行。"""
    return sandbox_argv(argv, spec, readonly_roots=roots)


@dataclass(frozen=True)
class ConversionDependencies:
    """worker独占的转换依赖；Web只登记类型，不持有此执行对象。

    Attributes:
        engine: 受管数据库引擎，读取成功预览并重新核对输入索引。
        tools: 登记包和工具库绝对路径。
        roots: 已登记存储根，按提交时固化的名称选择输出根。
        sandbox: 生产默认为bwrap；测试可注入不隔离的假工具执行边界。
        storage: worker的有界存储检查器；清理仅依赖类型声明时可为None。
    """

    engine: Engine
    tools: ToolsConfig
    roots: tuple[StorageRootConfig, ...]
    sandbox: Callable[[tuple[str, ...], SandboxSpec, tuple[Path, ...]], tuple[str, ...]] = _sandbox
    storage: StorageAccessChecker | None = field(default=None, kw_only=True)


class _OutputInfo(BaseModel):
    """工具产物的三项收尾字段，其余格式信息由入库检查解释。"""

    model_config = ConfigDict(extra="ignore")
    total_episodes: int = Field(strict=True, ge=0)
    total_frames: int = Field(strict=True, ge=0)
    codebase_version: str = Field(min_length=1)


@dataclass(frozen=True)
class ConversionExecutor:
    """绑定单工具身份及worker能力，不缓存跨作业的工具指纹结果。

    Attributes:
        tool_name: 登记包名称，启动时生成作业类型时固定。
        dependencies: worker依赖；Web为None，不能运行。
    """

    tool_name: str
    dependencies: ConversionDependencies | None

    def execute(self, context: ExecutionContext) -> None:
        """核对工具和输入后转换到新暂存区，并保存回执与产物摘要。

        Args:
            context: 当前已领取作业，参数为ConversionParameters；GPU由调度器按清单分配，不需要时为None。

        Returns:
            无；进度、episode/帧数、版本和产物位置通过reporter保存。

        Raises:
            DefectError: 缺少worker依赖或参数类型不正确。
            InputError: 工具不可用、参数失效、缺少预览、预览指纹或输入已变、环境未登记或变化、路径越界。
            ExternalError: 无可写根、输入大小统计失败、空间不足、工具缓存准备失败、子进程失败或超时，
                或产物/回执读写失败；空间不足诊断包含输入、估算产物、预留和可用字节。
            JobCancelledError: 取消后进程组已回收，暂存目录保留。
            WorkerStoppingError: worker停止，交框架在重启时标记中断。

        Side Effects:
            在选定登记可写根新建暂存/转换/作业编号；模板需要缓存时另准备工具专属缓存目录，沙箱只允许写这两处。
            输出 out；需要剔除时另产出 cleaned，成功结果指向最终产物并写转换回执.json；失败、取消或中断保留已有产物和缓存，不写导航层。
            空间预检只读输入元数据和可写根容量；不足时不建暂存目录、不启动工具。

        Time Semantics:
            六阶段依次推进；verify、convert 和剔除各至多12小时，产物核对至多300秒；
            LeRobot 导入和指纹探测各至多15秒，TERM宽限10秒并有界回收。
            起止时间由作业时钟规范化为UTC，阶段间检查取消，不重试转换。
            第2阶段在线检查后预检空间；容量访问和遍历停滞受storage的秒级预算约束，
            等待可取消；容量只反映当前观察，不保证转换途中一直够用。
        """
        if self.dependencies is None or not isinstance(context.parameters, ConversionParameters):
            raise DefectError()
        deps = self.dependencies
        started = ensure_utc(context.clock.now())
        _stage(context, 1)
        tool = _checked_tool(self.tool_name, deps.tools)
        manifest = tool.manifest
        if manifest is None or tool.program_path is None:
            raise DefectError()
        try:
            parameters = tool_parameters(manifest, deps.roots).model_validate(
                context.parameters.model_dump(exclude_unset=True)
            )
        except ValidationError as error:
            raise InputError((_diagnostic("型号或输出版本不再适用于当前工具清单"),)) from error
        _stage(context, 2)
        preview, selection = preview_selection(deps.engine, parameters, tool, deps.tools)
        configuration = next(
            item for item in tool.configurations if item.robot_model == parameters.robot_model
        )
        plan = _PlannedConversion(tool, parameters, preview, selection, configuration, started)
        if selection.source_format == "pika_native":
            _execute_pika(context, deps, plan)
        else:
            _execute_standard(context, deps, plan)


@dataclass(frozen=True)
class _PlannedConversion:
    """在运行阶段前冻结的登记、选择与时间。

    Attributes:
        tool: 执行时重新核对过的登记状态。
        parameters: 当前工具参数，已补齐生效值。
        preview: 已成功保存的指定预览。
        selection: 保留文件/段与剔除规则，不从产物推断。
        configuration: 实际登记的型号配置与指纹。
        started: UTC 作业开始时刻。
    """

    tool: RegisteredTool
    parameters: ConversionParameters
    preview: CleaningPreview
    selection: Selection
    configuration: ToolConfiguration
    started: datetime


def _execute_standard(
    context: ExecutionContext,
    deps: ConversionDependencies,
    plan: _PlannedConversion,
) -> None:
    """MCAP/AgiBot 沿用通用预检与可选二次剔除。"""
    tool, parameters, preview, selection = plan.tool, plan.parameters, plan.preview, plan.selection
    manifest = tool.manifest
    if manifest is None:
        raise DefectError()
    configuration = plan.configuration
    inputs, stage = _prepare_paths(
        context, deps, parameters, selection, input_format=manifest.io.input_format
    )
    context.reporter.artifact(str(stage))
    config = deps.tools.registry_dir / tool.name / configuration.filename
    substitutions = {
        "config": str(config),
        "output": str(stage / "out"),
        "format": parameters.output_format or manifest.io.output_versions[0],
    }
    if selection.source_format == "agibot_lerobot21":
        substitutions["exclude"] = str(_write_exclusions(stage, selection))
    verify, convert, spec = _commands(tool, inputs, substitutions, stage, deps.tools)
    readonly = tuple(root.path for root in deps.roots if not root.writable)
    context.run_process(
        ToolCommand(
            tool.name,
            deps.sandbox(verify, spec, readonly),
            stage,
            CONVERSION_TIMEOUT_S,
            failure_stdout=True,
        )
    )
    _stage(context, 3)
    run_terminal_process(
        ToolCommand(tool.name, deps.sandbox(convert, spec, readonly), stage, CONVERSION_TIMEOUT_S),
        context.reporter,
        context.log,
        context.clock,
        gpu_index=context.gpu_index,
        parser=create_terminal_parser(
            manifest.runtime.progress, stage_count=len(CONVERSION_STAGES), first_stage=3
        ),
    )
    # 无法解析进度也不能跳过固定阶段；成败始终由退出码和产物决定。
    progress = context.reporter.snapshot().progress
    if progress is None or progress.stage_index < 4:
        _stage(context, 4)
    g2 = selection.source_format == "agibot_lerobot21"
    expected_episodes = tuple(
        item
        for index, item in enumerate(selection.episodes)
        if not g2 or index not in selection.excluded_indices
    )
    paths = {item.file_index: Path(item.path) for item in selection.files}
    check_output(
        context,
        stage,
        stage / "out",
        tuple(item.frame_count for item in expected_episodes),
        source_episodes=tuple(
            (paths[item.file_index].name, item.segment_index) for item in expected_episodes
        )
        if g2
        else None,
    )
    _stage(context, 5)
    output, cleaning = finish_cleaning(
        context,
        stage,
        preview,
        selection,
        CleaningRuntime(
            deps.tools,
            deps.sandbox,
            readonly,
            config,
            deps.tools.registry_dir / tool.name / manifest.cleaning[parameters.robot_model],
        ),
    )
    _stage(context, 6)
    receipt = _base_receipt(
        context,
        plan,
        stage,
        {"verify": verify, "convert": convert},
        [(item.source_id, item.path) for item in selection.files],
    )
    receipt["cleaning"] = cleaning
    _finish(context, stage, output, receipt)


def _base_receipt(
    context: ExecutionContext,
    plan: _PlannedConversion,
    stage: Path,
    commands: dict[str, object],
    inputs: list[tuple[str, str]],
) -> dict[str, object]:
    """所有转换共用回执的工具身份、来源和时间语义。"""
    tool, parameters = plan.tool, plan.parameters
    manifest = tool.manifest
    if manifest is None:
        raise DefectError()
    return {
        "job_id": context.job_id,
        "output_root": {"name": parameters.output_root, "path": str(stage.parent.parent.parent)},
        "tool": {
            "name": tool.name,
            "version": manifest.tool.version,
            "binary_sha256": tool.fingerprint,
            "source_tree_sha256": tool.actual_tree_sha256 or manifest.program.tree_sha256,
            "launcher_sha256": manifest.program.sha256,
            "source_commit": manifest.tool.source_commit,
            "source_note": manifest.tool.source_note,
        },
        "configuration": asdict(plan.configuration),
        "commands": commands,
        "inputs": [
            {"dataset_id": parameters.dataset_id, "source_id": source_id, "path": path}
            for source_id, path in inputs
        ],
        "started_at": plan.started.isoformat(),
        "ended_at": ensure_utc(context.clock.now()).isoformat(),
        "exit_code": 0,
    }


def _execute_pika(
    context: ExecutionContext,
    deps: ConversionDependencies,
    plan: _PlannedConversion,
) -> None:
    """从同一保留选择执行定向复核、原生写入、收尾；不扫描剔除集或产生第二份产物。"""
    tool, parameters, preview, selection = plan.tool, plan.parameters, plan.preview, plan.selection
    with session_scope(deps.engine, read_only=True) as session:
        (root,) = selected_inputs(session, parameters, input_format="pika_native")
    writable = _check_input_storage(context, deps, parameters, (root,))
    source = PikaSource(parameters.dataset_id, parameters.source_ids[0], root)
    runtime_tool = _pika.load_tool(tool, deps.tools, parameters.robot_model)
    historical = _pika.frozen(preview.report, source, runtime_tool, selection.files)
    numbers = tuple(item.episode_number for item in historical.episodes)
    _check_space(
        context,
        deps.storage,
        writable,
        sum(item.input_bytes or 0 for item in historical.episodes),
        parameters,
    )
    readonly = tuple(item.path for item in deps.roots if not item.writable)
    all_roots = tuple(item.path for item in deps.roots)
    _stage(context, 3)
    with TemporaryDirectory(prefix="rdp-pika-convert-") as scratch:
        runtime = PikaScanRuntime(deps.sandbox, all_roots, Path(scratch))
        current = scan_pika_episodes(context, source, runtime_tool, runtime, numbers)
        kept = verify_pika_selection(historical, current, numbers)
        stage = _new_staging(writable.path, context.job_id)
        context.reporter.artifact(str(stage))
        request = PikaConversionRequest(kept, stage)
        convert = pika_convert_argv(request)
        _stage(context, 4)
        run_terminal_process(
            ToolCommand(
                tool.name,
                deps.sandbox(offline_tool_argv(stage, convert), SandboxSpec((stage,)), readonly),
                stage,
                CONVERSION_TIMEOUT_S,
            ),
            context.reporter,
            context.log,
            context.clock,
            parser=Pika2LerobotParser(len(CONVERSION_STAGES), 4, "convert", expected=len(numbers)),
        )
        # 选择在编码前落实；不调用 LeRobot 裁剪，不生成 cleaned。
        _stage(context, 5)
        _stage(context, 6)
        checked_tool = _checked_tool(tool.name, deps.tools)
        after_tool = _pika.load_tool(checked_tool, deps.tools, parameters.robot_model)
        after = scan_pika_episodes(context, source, after_tool, runtime, numbers)
        verify_pika_selection(kept, after, numbers)
        provenance_sha256 = check_pika_provenance(context, request)
    receipt = _base_receipt(
        context,
        plan,
        stage,
        {"verify": None, "convert": convert},
        [(source.source_id, str(root))],
    )
    retained = {item.file_index for item in selection.files}
    receipt["cleaning"] = {
        "cleaning_preview_job_id": preview.job_id,
        "source_format": "pika_native",
        "rules_sha256": preview.rules_sha256,
        "config_sha256": preview.config_sha256,
        "native_exclusion": True,
        "excluded_files": [
            {
                "file_index": row.file_index,
                "path": row.path,
                "reason": "；".join(issue.actual for issue in row.fatal_issues) or "用户选择剔除",
            }
            for row in preview.report.files
            if row.file_index not in retained
        ],
        "excluded_episodes": [],
        "lerobot_version": None,
        "lerobot_fingerprint": None,
    }
    receipt["pika"] = {
        "preview_job_id": preview.job_id,
        "source_episodes": numbers,
        "provenance_sha256": provenance_sha256,
    }
    _finish(context, stage, stage / "out", receipt)


def _checked_tool(name: str, settings: ToolsConfig) -> RegisteredTool:
    """第一阶段重新核对工具；不可读登记是外部失败，坏指纹是输入问题。"""
    try:
        tool = next(
            (
                item
                for item in load_tool_registry(settings.registry_dir, settings.library_root).items
                if item.name == name
            ),
            None,
        )
    except OSError as error:
        raise ExternalError(
            (_diagnostic(f"无法读取工具登记：{error}", DiagnosticCategory.EXTERNAL),)
        ) from error
    if tool is None:
        raise InputError((_diagnostic("工具未登记"),))
    if tool.status != "可用":
        raise InputError(
            tuple(
                item.model_copy(update={"next_step": item.next_step + "；请重新清洗预览"})
                for item in tool.diagnostics
            )
        )
    return tool


def _prepare_paths(
    context: ExecutionContext,
    deps: ConversionDependencies,
    parameters: ConversionParameters,
    selection: Selection,
    *,
    input_format: str,
) -> tuple[tuple[Path, ...], Path]:
    """重读选中输入并约束路径，在线与空间预检通过后才新建暂存目录。"""
    with session_scope(deps.engine, read_only=True) as session:
        sources = dict(
            zip(
                parameters.source_ids,
                selected_inputs(session, parameters, input_format=input_format),
                strict=True,
            )
        )
    if any(
        item.source_id not in sources or not Path(item.path).is_relative_to(sources[item.source_id])
        for item in selection.files
    ):
        raise InputError((_diagnostic("输入路径与预览不再一致，请重新清洗预览"),))
    inputs = tuple(Path(item.path) for item in selection.files)
    writable = _check_input_storage(context, deps, parameters, inputs)
    # M4-07：先确认在线再读元数据和容量；预检通过前不能建暂存或运行verify。
    if deps.storage is None:
        raise DefectError()
    failures: list[InputError] = []
    abandoned = Event()

    def access(path: Path) -> None:
        try:
            if selection.source_format == "agibot_lerobot21":
                validate_paths(inputs, filesystem=True)
            check_files(selection, abandoned.is_set)
        except InputError as error:
            # 存储边界把未知异常归缺陷；输入快照差异由主线程按原始输入类别报告。
            failures.append(error)

    try:
        check_storage_before_job(
            (StorageUse(writable.name),),
            checker=replace(deps.storage, access=access),
            checkpoint=context.reporter.check_cancelled,
        )
    finally:
        abandoned.set()
    if failures:
        raise failures[0]
    _check_space(
        context,
        deps.storage,
        writable,
        sum(item.size_bytes or 0 for item in selection.files),
        # G2 原生跳过，不产生 LeRobot 删段副本；仅对空间计算移除剔除段标记。
        parameters.model_copy(update={"excluded_episodes": []})
        if selection.source_format == "agibot_lerobot21"
        else parameters,
    )
    stage = _new_staging(writable.path, context.job_id)
    return inputs, stage


def _check_input_storage(
    context: ExecutionContext,
    deps: ConversionDependencies,
    parameters: ConversionParameters,
    inputs: tuple[Path, ...],
) -> StorageRootConfig:
    """只核对已选输入根及登记写根；没选的掉线根不阻塞。"""
    # 根据本次输入声明存储需求，未选中的离线根不能阻挡转换。
    selected_roots: set[str] = set()
    for path in inputs:
        resolved = path.resolve()
        root = next(
            (
                root
                for root in deps.roots
                if path.is_absolute() and resolved.is_relative_to(root.path.resolve())
            ),
            None,
        )
        if root is None:
            raise InputError((_diagnostic("输入路径越出已登记存储根"),))
        selected_roots.add(root.name)
    writable = select_root(deps.roots, parameters.output_root)
    uses = tuple(
        StorageUse(root.name, write=root.name == writable.name)
        for root in deps.roots
        if root.name in selected_roots or root.name == writable.name
    )
    check_storage_before_job(
        uses, checker=deps.storage, checkpoint=context.reporter.check_cancelled
    )
    return writable


def _check_space(
    context: ExecutionContext,
    checker: StorageAccessChecker | None,
    writable: StorageRootConfig,
    input_bytes: int,
    parameters: ConversionParameters,
) -> None:
    """只累计本次选中数据块，容量不足以统一外部失败阻止后续写入。"""
    if checker is None:
        raise DefectError()
    # 整数百分比向上取整避免大字节数经浮点乘法损失精度；偏置按完整字节预留。
    estimated_bytes = (input_bytes * parameters.space_ratio_percent + 99) // 100
    if parameters.excluded_episodes:
        estimated_bytes *= 2
    reserve_bytes = math.ceil(parameters.space_reserve_gib * 1024**3)
    available_bytes = _available_bytes(writable, checker, context)
    if available_bytes < estimated_bytes + reserve_bytes:
        actual = "，".join(
            f"{name} {value} 字节（{value / 1024**3:.2f} GiB）"
            for name, value in (
                ("输入", input_bytes),
                ("估算产物", estimated_bytes),
                ("预留", reserve_bytes),
                ("可用", available_bytes),
            )
        )
        actual += (
            f"，百分比 {parameters.space_ratio_percent}%，偏置 {parameters.space_reserve_gib:g} GiB"
        )
        if parameters.excluded_episodes:
            actual += "，估算产物按两倍计（工具产物 + 清洗后副本）"
        raise ExternalError(
            (
                Diagnostic(
                    level=DiagnosticLevel.ERROR,
                    category=DiagnosticCategory.EXTERNAL,
                    stage="核对输入",
                    source="平台",
                    objects=(DiagnosticObject(key="storage_root", value=writable.name),),
                    rule="conversion.insufficient_space",
                    actual=actual,
                    expected="可用空间不少于估算产物与预留之和",
                    consequence="未开始转换，未建暂存目录",
                    next_step="释放可写根空间后重新提交",
                ),
            )
        )


def _available_bytes(
    root: StorageRootConfig, checker: StorageAccessChecker, context: ExecutionContext
) -> int:
    """参照M2容量快照复用worker的有界检查，取消或超时后不发布迟到容量。"""
    abandoned = Event()
    outcome: list[int] = []

    def access(path: Path) -> None:
        checker.access(path)
        if abandoned.is_set():
            return
        available = shutil.disk_usage(path).free
        if not abandoned.is_set():
            outcome.append(available)

    try:
        check_storage_before_job(
            (StorageUse(root.name, write=True),),
            checker=replace(checker, access=access),
            checkpoint=context.reporter.check_cancelled,
        )
    finally:
        abandoned.set()
    return outcome[0]


def _finish(
    context: ExecutionContext, stage: Path, output: Path, receipt: dict[str, object]
) -> None:
    """产物元信息和回执都就绪后才发布成功结果，保留终端最后分项计数。"""
    context.reporter.check_cancelled()
    try:
        raw = read_regular(stage, f"{output.name}/meta/info.json", OUTPUT_INFO_MAX_BYTES)
        info = _OutputInfo.model_validate_json(raw)
        raw_receipt = json.dumps(receipt, ensure_ascii=False, indent=2).encode("utf-8")
        if "pika" in receipt and len(raw_receipt) > MAX_INFO_BYTES:
            raise ValueError("Pika 回执超过入库可读取上限")
        with (stage / "转换回执.json").open("xb") as stream:
            stream.write(raw_receipt)
        result = ConversionResult(
            **info.model_dump(),
            output_path=str(output),
            receipt_sha256=hashlib.sha256(raw_receipt).hexdigest() if "pika" in receipt else None,
        )
    except (OSError, ValueError) as error:
        raise ExternalError(
            (_diagnostic(f"收尾读取产物或写回执失败：{error}", DiagnosticCategory.EXTERNAL),)
        ) from error
    progress = context.reporter.snapshot().progress
    if progress is None:
        raise DefectError()
    context.reporter.report(
        progress.model_copy(
            update={
                "done": info.total_frames,
                "total": info.total_frames,
                "unit": "帧",
                "total_items": info.total_episodes,
                "conversion": result,
            }
        )
    )
    context.reporter.artifact(str(output))
    context.reporter.artifact(str(stage / "转换回执.json"))


def _stage(context: ExecutionContext, index: int) -> None:
    """阶段切换保留分项和累计警告，避免收尾把工具进度擦掉。"""
    context.reporter.check_cancelled()
    previous = context.reporter.snapshot().progress
    progress = (
        JobProgress(
            stage_index=index,
            stage_count=len(CONVERSION_STAGES),
            stage_name=CONVERSION_STAGES[index - 1],
            done=0,
            total=None,
            unit="项",
            warning_count=0,
            failed_items=0,
            total_items=0,
        )
        if previous is None
        else previous.model_copy(
            update={
                "stage_index": index,
                "stage_name": CONVERSION_STAGES[index - 1],
                "done": 0,
                "total": None,
            }
        )
    )
    context.reporter.report(progress)


def _new_staging(root: Path, job_id: int) -> Path:
    """每层拒绝软链接，只新建作业目录；已有作业不能覆盖重跑。"""
    try:
        path = root.resolve()
        for part in ("暂存", "转换"):
            path = path / part
            if path.is_symlink():
                raise InputError((_diagnostic("暂存目录包含软链接"),))
            path.mkdir(exist_ok=True)
        path = path / str(job_id)
        path.mkdir(exist_ok=False)
        return path
    except OSError as error:
        raise ExternalError(
            (_diagnostic(f"无法新建转换暂存目录：{error}", DiagnosticCategory.EXTERNAL),)
        ) from error


def _write_exclusions(stage: Path, selection: Selection) -> Path:
    """只在作业内新建剔除文件；客户端不能提供路径，条目使用真实 CLI 的源归档+源集号。"""
    paths = {item.file_index: item.path for item in selection.files}
    target = safe(stage, "exclude.json")
    try:
        with target.open("x", encoding="utf-8") as stream:
            json.dump(
                [
                    {
                        "archive": paths[selection.episodes[index].file_index],
                        "episode_index": selection.episodes[index].segment_index,
                    }
                    for index in selection.excluded_indices
                ],
                stream,
                ensure_ascii=False,
            )
    except OSError as error:
        raise ExternalError(
            (_diagnostic(f"剔除文件准备失败：{error}", DiagnosticCategory.EXTERNAL),)
        ) from error
    return target


def _commands(
    tool: RegisteredTool,
    inputs: tuple[Path, ...],
    substitutions: dict[str, str],
    stage: Path,
    settings: ToolsConfig,
) -> tuple[tuple[str, ...], tuple[str, ...], SandboxSpec]:
    """一起准备命令和沙箱可写范围，保证模板缓存与实际挂载一致。"""
    manifest = tool.manifest
    if manifest is None:
        raise DefectError()
    writable_paths = (stage,)
    if any(
        "{cache}" in argument for argument in (*manifest.command.verify, *manifest.command.convert)
    ):
        cache = tool_cache_dir(settings, tool.name)
        substitutions = substitutions | {"cache": str(cache)}
        writable_paths += (cache,)
    verify = _command(tool, manifest.command.verify, inputs, substitutions)
    convert = _command(tool, manifest.command.convert, inputs, substitutions)
    if manifest.runtime.progress in ("agibot2lerobot-events", "agibot2lerobot-g2-events"):
        verify = offline_tool_argv(stage, verify)
        convert = offline_tool_argv(stage, convert)
    return verify, convert, SandboxSpec(writable_paths)


def _command(
    tool: RegisteredTool,
    template: tuple[str, ...],
    inputs: tuple[Path, ...],
    substitutions: dict[str, str],
) -> tuple[str, ...]:
    """清单参数逐项填充，多输入按原顺序展开，不经过shell。"""
    return (
        str(tool.program_path),
        *(
            value
            for argument in template
            for value in (
                tuple(str(path) for path in inputs)
                if argument == "{inputs}"
                else (argument.format_map(substitutions),)
            )
        ),
    )


def _diagnostic(actual: str, category: DiagnosticCategory = DiagnosticCategory.INPUT) -> Diagnostic:
    """补转换上下文，最终错误日志由作业执行器统一记录。"""
    return Diagnostic(
        level=DiagnosticLevel.ERROR,
        category=category,
        stage="转换",
        source="平台",
        objects=(),
        rule="conversion.execution",
        actual=actual,
        expected="登记有效、路径受控且工具完整生成产物",
        consequence="转换失败，已有暂存产物保留",
        next_step="检查工具、输入与存储登记后重新提交",
    )

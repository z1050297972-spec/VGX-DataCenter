"""G2 真实报告和独立任务调度契约；沿用现有作业、检查、警告确认与 worker 入库能力。"""

import shutil
from pathlib import Path

from sqlalchemy.orm import Session

from rdp.accounts.types import Role
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import (
    ConflictError,
    DefectError,
    DiagnosticCategory,
    ExternalError,
    InputError,
)
from rdp.jobs._followups import enqueue_followup
from rdp.jobs.agibot_g2 import _build, _edit, _execution, _freeze, _runtime, _store, _task
from rdp.jobs.agibot_g2._io import diagnostic
from rdp.jobs.agibot_g2._stage import managed
from rdp.jobs.agibot_g2.evidence import FrozenEvidence, Workspace
from rdp.jobs.agibot_g2.report import (
    Confirmation,
    EditJob,
    PreviewJob,
    ReportJob,
    TaskJob,
    TaskResult,
)
from rdp.jobs.agibot_g2.validation import revalidate
from rdp.jobs.conversion._output_storage import select_root
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.errors import JobCancelledError, JobNotFoundError
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.registry import JobDefinition, StorageUse
from rdp.jobs.storage import check_storage_before_job
from rdp.jobs.types import RecoveryMode


def preview(context: ExecutionContext, deps: ConversionDependencies) -> FrozenEvidence:
    """从登记数据集制作完整 G2 实际预览与服务端证据。

    Args:
        context: worker 预览作业；载荷包含数据集、深度与可选登记任务范围，支持取消。
        deps: worker 的登记工具、根、数据库与空间预检依赖，无可写登记根则不运行。

    Returns:
        新版 G2 信封；遍历所选范围全部任务/子集，以 info 和真实 verify --result 生成每集计划；
        严格匹配原生 schema_version=2、tool_version、config_sha256、首尾规则和全部原集；
        仅从 delete_ranges 计算切除，按源时间轴换算秒数，安全缓冲、事件保护、最低剩余帧沿用登记规则。
        不能生成完整计划的任务带原因阻断，不从 raw_runs/visual_runs 推导删除。

    Raises:
        InputError: 输入未登记、不能唯一匹配 agibot2lerobot-2026 或没有可用配置/存储边界。
        ConflictError: 准备期间文件集合、工具或配置变化，不能冻结。
        ExternalError: 无法安全运行沙箱或保存整份证据。
        JobCancelledError: 预览被取消；清理已解压中间暂存后原样传播。

    Side Effects:
        写作业进度、独立暂存与服务端报告；按子集隔离六路 PNG，验证六路实际帧、尺寸/字节预算，
        把可展示的有界 PNG 副本随摘要保存于平台报告库，不向 Web 发路径。
        对 keep 且需重编码深度又无法保证无损的任务标阻断，绝不改策略。

    Time Semantics:
        准备时只发布进度；比较前后输入快照、校验报告与图片后一次冻结，确认前可通过编辑作业发布新版。
    """
    if not isinstance(context.parameters, PreviewJob):
        raise InputError((diagnostic("不是受管预览参数"),))
    params = context.parameters
    try:
        frozen, images, tool = _build.build(context, deps, params)
    except JobCancelledError:
        _cleanup_cancelled_preview(deps, context.job_id, params.output_root)
        raise
    except (OSError, ValueError, KeyError) as error:
        raise InputError((diagnostic(f"无法生成预览：{error}"),)) from error

    db_path = deps.engine.url.database
    stored_images: dict[str, bytes] | dict[str, tuple[str, str]]
    if db_path and db_path != ":memory:":
        stored_images = _store.store_sheets(
            Path(db_path).resolve().parent / "g2-sheets", frozen.report.preview_id, images
        )
    else:
        stored_images = images

    def write(session: Session) -> None:
        _store.save(
            session,
            frozen=frozen,
            tool=tool,
            images=stored_images,
            now=context.clock.now(),
        )
        # 一键模式：预览完成且存在可执行任务时直接入队确认，免去预览后人工再点确认。
        if params.auto_confirm and any(t.executable for t in frozen.report.tasks):
            confirm_def = _definitions(deps, None)[1]
            confirm_payload = ReportJob(
                preview_id=context.job_id,
                digest=frozen.report.digest,
                output_root=params.output_root,
                target_dir=params.target_dir,
            )
            enqueue_followup(
                session, confirm_def, confirm_payload.model_dump(mode="json"), context.clock.now()
            )

    context.save_on_success(write)
    return frozen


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
    params = _report_job(context)
    with session_scope(deps.engine, read_only=True) as session:
        _store.validate(session, params.preview_id, intent.digest)
        value = _store.evidence(_store.row(session, params.preview_id))
    _recheck(context, value, deps, intent)
    selected = select_root(deps.roots, intent.output_root)
    if deps.storage is not None:
        check_storage_before_job(
            (StorageUse(selected.name, True),),
            checker=deps.storage,
            checkpoint=context.reporter.check_cancelled,
        )

    def authorize(session: Session) -> None:
        _store.validate(session, params.preview_id, intent.digest)
        executable = _definitions(deps, None)[2]
        record = enqueue_followup(
            session, executable, params.model_dump(mode="json"), context.clock.now()
        )
        _execution.create(session, value.report, context.job_id, record.job_id)

    context.save_on_success(authorize)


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
    params = _report_job(context)

    def authorized_batch(session: Session, *, seed: bool) -> _execution.ExecutionState:
        """耗时的实物复核结束后，派发事务内须再次核验同一批次尚未派发。"""
        try:
            state = _execution.read(session, params.preview_id, context.job_id, seed=seed)
        except JobNotFoundError as error:
            raise ConflictError(
                (diagnostic("执行作业没有对应的整份确认", DiagnosticCategory.CONFLICT),)
            ) from error
        if state.children is not None or state.digest != params.digest:
            raise ConflictError(
                (diagnostic("批次已派发或报告摘要变化", DiagnosticCategory.CONFLICT),)
            )
        return state

    with session_scope(deps.engine, read_only=True) as session:
        authorized_batch(session, seed=False)
        value = _store.evidence(_store.row(session, params.preview_id))
    # 确认关口已做完整磁盘复验，各单任务执行前也会各自复验所属子集；
    # 派发阶段只做轻量信封摘要、登记源与工具配方核验，避免重复全盘扫 300+ 子集和复核图。
    _verify_dispatch(value, deps, params)
    blocked = tuple(_store.blocked(t) for t in value.report.tasks if not t.executable)
    definition = _task.definition(deps, ingest)
    root = select_root(deps.roots, params.output_root).name
    parent = params.target_dir or "转换"

    def dispatch(session: Session) -> None:
        state = authorized_batch(session, seed=True)
        children = {}
        for task in value.report.tasks:
            if task.executable:
                payload = TaskJob(
                    **params.model_dump(exclude={"output_root"}),
                    dataset_id=value.report.dataset_id,
                    task_key=task.task_key,
                    output_root=root,
                    target_subdir=f"{parent}/{task.proposed_dir}",
                )
                record = enqueue_followup(
                    session, definition, payload.model_dump(mode="json"), context.clock.now()
                )
                children[task.task_key] = record.job_id
        _execution.save(session, state.model_copy(update={"children": children}))

    context.save_on_success(dispatch)
    return blocked


def job_definitions(
    deps: ConversionDependencies | None, ingest: NavWriteDependencies | None
) -> tuple[JobDefinition, ...]:
    """为统一作业登记表提供 G2 专用定义，不改写 MCAP 或旧归档类型。

    Args:
        deps: worker 执行能力；Web 只登记参数模型时为 None。
        ingest: worker 入库依赖，Web 为 None，不能凭 HTTP 参数启用。

    Returns:
        预览、区间编辑、确认、批次执行及独立子任务五类定义，分别绑定严格参数与 ExecutionContext 回调；
        登记预览载荷 PreviewJob 与确认/执行载荷 ReportJob，写导航操作沿用 writes_navigation 门禁。
        仅管理员可发起，执行须验证已落库的确认，不能用通用作业入口伪造授权。

    Raises:
        DefectError: 两类执行能力只有一项为空或不满足平台作业登记约束。

    Side Effects:
        无（仅构造定义；不访问存储、不注册运行中类型、不触发作业）。

    Time Semantics:
        启动期生成，与请求无关；运行时再加载登记快照。
    """
    if (deps is None) != (ingest is None):
        raise DefectError()
    return (*_definitions(deps, ingest), _task.definition(deps, ingest))


def _definitions(
    deps: ConversionDependencies | None, ingest: NavWriteDependencies | None
) -> tuple[JobDefinition, ...]:
    """回调仅从作业载荷提取服务端引用；Web 登记没有执行能力。"""

    def run_preview(ctx: ExecutionContext) -> None:
        if deps is None:
            raise DefectError()
        with managed(ctx):
            preview(ctx, deps)

    def run_confirm(ctx: ExecutionContext) -> None:
        if deps is None:
            raise DefectError()
        job = _report_job(ctx)
        confirm_report(
            ctx,
            Confirmation(digest=job.digest, output_root=job.output_root, target_dir=job.target_dir),
            deps,
        )

    def run_execute(ctx: ExecutionContext) -> None:
        if deps is None or ingest is None:
            raise DefectError()
        execute_confirmed(ctx, deps, ingest)

    def run_edit(ctx: ExecutionContext) -> None:
        if deps is None:
            raise DefectError()
        edit_intervals(ctx, deps)

    return (
        JobDefinition(
            _store.PREVIEW,
            "World 2026 清洗预览",
            PreviewJob,
            RecoveryMode.INTERRUPT,
            run_preview,
            submission_role=Role.ADMINISTRATOR,
        ),
        JobDefinition(
            _store.CONFIRM,
            "World 2026 确认报告",
            ReportJob,
            RecoveryMode.INTERRUPT,
            run_confirm,
            submission_role=Role.ADMINISTRATOR,
        ),
        JobDefinition(
            _store.EXECUTE,
            "World 2026 任务清洗",
            ReportJob,
            RecoveryMode.INTERRUPT,
            run_execute,
            submission_role=Role.ADMINISTRATOR,
            writes_navigation=True,
        ),
        JobDefinition(
            _store.EDIT,
            "World 2026 编辑区间",
            EditJob,
            RecoveryMode.INTERRUPT,
            run_edit,
            submission_role=Role.ADMINISTRATOR,
        ),
    )


def _report_job(context: ExecutionContext) -> ReportJob:
    """通用作业请求不能替换冻结材料。"""
    if not isinstance(context.parameters, ReportJob):
        raise DefectError()
    return context.parameters


def _cleanup_cancelled_preview(
    deps: ConversionDependencies, preview_id: int, output_root: str | None
) -> None:
    """取消预览时清理本次已解压的中间暂存目录，不遗留半成品。"""
    try:
        root = select_root(deps.roots, output_root)
        stage = root.path / "暂存/G2" / str(preview_id)
        if stage.exists() and not stage.is_symlink() and stage.resolve() == stage:
            shutil.rmtree(stage)
    except (OSError, InputError):
        pass


def _recheck(
    context: ExecutionContext,
    value: FrozenEvidence,
    deps: ConversionDependencies,
    intent: Confirmation,
) -> Workspace:
    """在确认时间点以完整规则重新验证存储和材料。"""
    try:
        src = _runtime.sources(value.report.dataset_id, deps, value.report.selected_task_keys)
        work = _runtime.workspace(
            deps,
            src,
            int(value.report.preview_id),
            value.report.depth,
            context.reporter.check_cancelled,
        )
    except (OSError, ValueError) as error:
        raise ConflictError(
            (diagnostic("源登记或挂载已变化", DiagnosticCategory.CONFLICT),)
        ) from error
    revalidate(value, intent, deps, work)
    return work


def _verify_dispatch(
    value: FrozenEvidence,
    deps: ConversionDependencies,
    intent: Confirmation,
) -> None:
    """派发子任务前的轻量复核：核对信封摘要、登记源、工具配方与可执行性，不重复全盘扫子集。"""
    try:
        if intent.digest != value.report.digest or _freeze.fingerprint(value) != intent.digest:
            raise ConflictError((diagnostic("冻结报告摘要不符", DiagnosticCategory.CONFLICT),))
        src = _runtime.sources(value.report.dataset_id, deps, value.report.selected_task_keys)
        _freeze.verify_lightweight(value, src, deps)
    except ConflictError:
        raise
    except (ValueError, KeyError, OSError, TypeError) as error:
        raise ConflictError(
            (diagnostic(f"需重新预览：{error}", DiagnosticCategory.CONFLICT),)
        ) from error
    if not any(t.executable for t in value.report.tasks):
        raise InputError((diagnostic("没有可执行任务"),))


def edit_intervals(context: ExecutionContext, deps: ConversionDependencies) -> FrozenEvidence:
    """重验未确认的 G2 报告，按原集替换区间并原子发布新的冻结证据。

    Args:
        context: 管理员编辑作业；载荷绑定预览编号、当前摘要和非空编辑列表。
        deps: worker 的数据库、登记存储、工具和规则重验依赖。

    Returns:
        重新冻结的报告和证据，包含各原集精确保留序列及对应 verify 字节摘要。

    Raises:
        DefectError: worker 收到不属于编辑作业的参数模型。
        ConflictError: 摘要、已选源、工具、规则或暂存变化，或另一确认或编辑已生效。
        InputError: 目标重复或不可执行、闭区间无序重叠或越界、保留帧过少、
            删除受保护关键帧或需重编码应保留的深度。
        ExternalError: 无法读写本作业的私有证据。

    Side Effects:
        在私有暂存生成新版 verify.json，保留原区间已有图片绑定。作业成功事务同时切换
        全部子集证据与报告投影；任一项失败或作业取消，原摘要与原文件仍可确认和执行。

    Time Semantics:
        先重验原版身份，发布事务内再次比对摘要和确认状态；数据库写锁不跨文件 I/O。
    """
    params = context.parameters
    if not isinstance(params, EditJob):
        raise DefectError()
    with session_scope(deps.engine, read_only=True) as session:
        _store.validate(session, params.preview_id, params.digest)
        item = _store.row(session, params.preview_id)
        value = _store.evidence(item)
    work = _recheck(context, value, deps, params)
    try:
        updated = _edit.revise(value, params, work, context.job_id)
    except (ValueError, KeyError, TypeError) as error:
        raise InputError((diagnostic(f"区间编辑失败：{error}"),)) from error
    except OSError as error:
        raise ExternalError(
            (diagnostic(f"编辑证据读写失败：{error}", DiagnosticCategory.EXTERNAL),)
        ) from error

    def publish(session: Session) -> None:
        # 成功事务使用 BEGIN IMMEDIATE；同一旧摘要上的并发确认、编辑至多一个获准。
        _store.validate(session, params.preview_id, params.digest)
        item = _store.row(session, params.preview_id)
        item.report = {
            **item.report,
            "projection": updated.report.model_dump(mode="json"),
            "evidence": _freeze.CODEC.dump_json(updated).decode(),
        }

    context.save_on_success(publish)
    return updated

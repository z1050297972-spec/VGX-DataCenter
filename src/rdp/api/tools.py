"""极简工具接口 HTTP 路由（入口层，ADR 0013）。

Web 侧只动态读取 `<nav_root>/工具/` 下的清单与 `<state_dir>/tool-runs/<job_id>.json` 状态文件，
绝不访问存储根或执行外部子进程；全部运行、入库与清理操作均提交给 worker 队列执行。
"""

import re
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Request
from sqlalchemy import Engine

from rdp.accounts._sessions import authorize
from rdp.accounts.types import Role
from rdp.api._account_context import identity
from rdp.api._job_views import response as _raw_job_response
from rdp.api.account_auth import (
    AccountRequestContext,
    get_admin_context,
    get_authenticated_context,
)
from rdp.api.job_schemas import JobResponse
from rdp.api.jobs import JobApiContext, get_job_context
from rdp.api.tool_schemas import (
    SubmitToolIngestPayload,
    SubmitToolPreflightPayload,
    SubmitToolRunPayload,
    ToolConflictResponse,
    ToolListResponse,
    ToolModeResponse,
    ToolParamResponse,
    ToolRunDetailResponse,
    ToolSummaryResponse,
    UpdateToolCategoryPayload,
)
from rdp.audit.records import append_operation
from rdp.audit.types import (
    AuditValues,
    ObjectRef,
    OperationDetails,
    OperationEvent,
    OperationResult,
    OperationType,
)
from rdp.infra.actors import ActorRef
from rdp.infra.db.connection import session_scope
from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import (
    ConflictError,
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    ExternalError,
    InputError,
)
from rdp.infra.ids import MAX_SQLITE_INTEGER
from rdp.jobs.errors import JobInputError
from rdp.jobs.service import JobRequest
from rdp.jobs.tool_runner import (
    TOOL_CLEANUP_TYPE,
    TOOL_INGEST_TYPE,
    TOOL_PREFLIGHT_TYPE,
    TOOL_RUN_GPU_TYPE,
    TOOL_RUN_TYPE,
    DiscoveredTool,
    DuplicateToolConflict,
    IngestMode,
    ToolManifest,
    ToolRunParameters,
    find_tool,
    normalize_params,
    read_run_state,
    resolve_tool_mode,
    scan_tools,
    tools_library_root,
    update_tool_category,
)
from rdp.jobs.tool_runner.manifest import TOOL_ID_PATTERN
from rdp.jobs.tool_runner.state import ToolRunState
from rdp.jobs.types import JobRecord, JobState

router = APIRouter(prefix="/api/tools", tags=["tools"])
AuthenticatedContext = Annotated[AccountRequestContext, Depends(get_authenticated_context)]
AdminContext = Annotated[AccountRequestContext, Depends(get_admin_context)]
JobContext = Annotated[JobApiContext, Depends(get_job_context)]
_TERMINAL_STATES = frozenset({JobState.COMPLETED, JobState.CANCELLED, JobState.INTERRUPTED})


def configure_tools(app: FastAPI, *, nav_root: Path) -> None:
    """为应用绑定工具库所在的导航层根目录，不扫描磁盘。

    Args:
        app: create_app 构造的应用实例。
        nav_root: 绝对导航层根目录；工具库位于其下 `工具/`。

    Returns:
        无。

    Raises:
        DefectError: nav_root 非绝对路径或重复装配。

    Side Effects:
        仅写入 app.state.tools_nav_root。

    Time Semantics:
        启动接收请求前调用一次。
    """
    if (
        not nav_root.is_absolute()
        or app.middleware_stack is not None
        or hasattr(app.state, "tools_nav_root")
    ):
        raise DefectError()
    app.state.tools_nav_root = nav_root


@router.get("", response_model=ToolListResponse, operation_id="list_tools")
def list_tools(request: Request, _account: AuthenticatedContext) -> ToolListResponse:
    """动态只读扫描工具库清单，新增或修改 rdp-tool.toml 立即生效。

    Args:
        request: 当前 HTTP 请求。
        _account: 已认证账号上下文。

    Returns:
        工具库目录路径及按 tool_id 升序排列的工具摘要列表。

    Raises:
        ExternalError: 工具服务尚未装配 nav_root（502）。

    Side Effects:
        无（只读扫描 `<nav_root>/工具/` 下的小 TOML 清单，不访问存储根）。

    Time Semantics:
        每次请求现场扫描，无重启缓存。
    """
    nav_root = _require_nav_root(request)
    is_admin = identity(_account).account.role is Role.ADMINISTRATOR
    library_root = tools_library_root(nav_root)
    scan = scan_tools(nav_root)
    items = tuple(_to_summary(item, is_admin=is_admin) for item in scan.items)
    conflicts = tuple(
        _to_conflict(conflict, library_root=library_root, is_admin=is_admin)
        for conflict in scan.conflicts
    )
    tools_dir_display = str(library_root) if is_admin else "工具/"
    return ToolListResponse(tools_dir=tools_dir_display, items=items, conflicts=conflicts)


@router.put(
    "/{tool_id}/category",
    response_model=ToolSummaryResponse,
    operation_id="update_tool_category",
)
def update_tool_category_route(
    request: Request,
    context: AdminContext,
    tool_id: str,
    body: UpdateToolCategoryPayload,
) -> ToolSummaryResponse:
    """管理员修改工具单分类并自动迁移工具目录（不支持修改 tool_id）。

    Args:
        request: 当前 HTTP 请求。
        context: 管理员上下文（非管理员已在全局边界返回 403）。
        tool_id: 目标工具标识。
        body: 目标分类名称与是否覆盖同名冲突目录。

    Returns:
        更新并迁移完成后的 ToolSummaryResponse。

    Raises:
        AuthorizationError: 非管理员或事务内权限失效（403）。
        JobInputError: tool_id 或 category 格式非法（422）。
        JobNotFoundError: 工具不存在（404）。
        ConflictError: 目标分类下存在同名目录且未允许覆盖，或存在重复 tool_id（409）。
        ExternalError: 工具服务未装配或目录迁移失败（502）。

    Side Effects:
        持跨进程工具目录写锁修改 `<nav_root>/工具/` 下的分类目录与 `rdp-tool.toml`，
        自动清理空旧分类目录并替换 `.venv` 内纯文本路径前缀；同步记录操作审计日志。

    Time Semantics:
        同步原子迁移并在写事务中记录审计；若中途出错自动尽力回滚目录。
    """
    nav_root = _require_nav_root(request)
    if re.fullmatch(TOOL_ID_PATTERN, tool_id) is None:
        raise JobInputError(invalid_field("tool_id", "合法的工具标识").diagnostics)
    engine = getattr(request.app.state, "database_engine", None)
    if isinstance(engine, Engine):
        with session_scope(engine, read_only=True) as session:
            authorize(session, identity(context), context.now, admin=True)
    try:
        result = update_tool_category(
            nav_root,
            tool_id,
            body.category,
            overwrite=body.overwrite,
        )
    except (InputError, ConflictError, ExternalError) as error:
        if isinstance(engine, Engine):
            _record_category_audit(
                engine,
                context,
                result_kind=OperationResult.FAILURE,
                failure_category=error.category,
                before_path=None,
                after_path=None,
            )
        raise
    if isinstance(engine, Engine):
        _record_category_audit(
            engine,
            context,
            result_kind=OperationResult.SUCCESS,
            failure_category=None,
            before_path=result.old_relative_path,
            after_path=result.new_relative_path,
        )
    return _to_summary(result.tool, is_admin=True)


@router.post(
    "/{tool_id}/preflight",
    response_model=JobResponse,
    status_code=201,
    operation_id="submit_tool_preflight",
)
def submit_tool_preflight(
    request: Request,
    context: JobContext,
    tool_id: str,
    body: SubmitToolPreflightPayload,
) -> JobResponse:
    """校验参数并提交一个只读工具预检作业，实时流式查看工具输出。

    Args:
        request: 当前 HTTP 请求。
        context: 已认证作业上下文。
        tool_id: 目标工具标识。
        body: 输入数据集或路径及参数值。

    Returns:
        HTTP 201，新建的 tool_preflight 排队作业记录。

    Raises:
        InputError: 工具不存在、未配置预检或参数不合法。
        ExternalError: 工具或作业服务未装配。
        DefectError: 工具清单状态异常。

    Side Effects:
        写入作业队列与操作日志；不在 Web 进程启动外部工具。

    Time Semantics:
        提交后立即返回，由 worker 异步执行并流式写日志。
    """
    nav_root = _require_nav_root(request)
    tool = find_tool(nav_root, tool_id)
    if tool.manifest is None:
        raise DefectError()
    resolved_mode = resolve_tool_mode(tool.manifest, body.mode)
    if resolved_mode.preflight is None:
        failure = JobInputError(
            invalid_field("tool_id", "已声明只读预检命令的工具或模式").diagnostics
        )
        raise failure
    _validate_mode_input(resolved_mode.requires_input, body.dataset_id, body.input_path)
    normalized = normalize_params(tool.manifest, body.params, mode_id=resolved_mode.mode_id)
    record = context.service.submit(
        _job_request(context),
        TOOL_PREFLIGHT_TYPE,
        {
            "tool_id": tool.manifest.id,
            "mode": resolved_mode.mode_id,
            "dataset_id": body.dataset_id,
            "link_name": body.link_name,
            "input_path": body.input_path,
            "params": normalized,
        },
    )
    return _job_response(context, record)


@router.post(
    "/{tool_id}/run",
    response_model=JobResponse,
    status_code=201,
    operation_id="submit_tool_run",
)
def submit_tool_run(
    request: Request,
    context: JobContext,
    tool_id: str,
    body: SubmitToolRunPayload,
) -> JobResponse:
    """校验参数并提交独立工具运行作业（按所选模式 requires_gpu 自动选队列）。

    Args:
        request: 当前 HTTP 请求。
        context: 已认证作业上下文。
        tool_id: 目标工具标识。
        body: 模式、输入来源、参数、输出存储根、目标相对路径与登记方式。

    Returns:
        HTTP 201，新建的 tool_run 或 tool_run_gpu 排队作业记录。

    Raises:
        InputError: 工具不存在、不可用、模式未知或参数不合法。
        ExternalError: 工具或作业服务未装配。
        DefectError: 工具清单状态异常。

    Side Effects:
        写入作业队列与操作日志；实际子进程与暂存操作在 worker 执行。

    Time Semantics:
        提交后立即返回，前端跳至 `/jobs/{id}` 观看实时流式输出。
    """
    nav_root = _require_nav_root(request)
    tool = find_tool(nav_root, tool_id)
    if tool.manifest is None:
        raise DefectError()
    resolved_mode = resolve_tool_mode(tool.manifest, body.mode)
    _validate_mode_input(resolved_mode.requires_input, body.dataset_id, body.input_path)
    normalized = normalize_params(tool.manifest, body.params, mode_id=resolved_mode.mode_id)
    ingest_mode = _resolve_submit_ingest_mode(body, resolved_mode.default_ingest_mode)
    is_model_download = (
        tool.manifest.id == "rdp-dl"
        and normalized.get("repo_type") == "model"
        and ingest_mode == "none"
    )
    if resolved_mode.modifies_input:
        _validate_in_place_input_root_writable(
            request, body.dataset_id, body.link_name, body.input_path
        )
    needs_output_root = resolved_mode.uses_output_dir or ingest_mode == "new_dataset"
    if needs_output_root and body.output_root is None:
        raise JobInputError(
            invalid_field(
                "output_root", "需要输出目录或入库的工具模式必须选择可写存储根"
            ).diagnostics
        )
    if body.output_root is not None and not is_model_download:
        _validate_dataset_output_root_usage(request, body.output_root)
    job_type = TOOL_RUN_GPU_TYPE if resolved_mode.requires_gpu else TOOL_RUN_TYPE
    record = context.service.submit(
        _job_request(context),
        job_type,
        {
            "tool_id": tool.manifest.id,
            "mode": resolved_mode.mode_id,
            "dataset_id": body.dataset_id,
            "link_name": body.link_name,
            "input_path": body.input_path,
            "params": normalized,
            "output_root": body.output_root,
            "target_dir": body.target_dir,
            "dataset_name": body.dataset_name,
            "ingest_mode": ingest_mode,
            "auto_ingest": ingest_mode == "new_dataset",
            "modifies_input": resolved_mode.modifies_input,
            "gpu_count": resolved_mode.gpu_count,
            "resume_from_job_id": None,
        },
    )
    return _job_response(context, record)


@router.get("/runs/{job_id}", response_model=ToolRunDetailResponse, operation_id="get_tool_run")
def get_tool_run(request: Request, context: JobContext, job_id: str) -> ToolRunDetailResponse:
    """读取工具运行作业的轻量状态（执行命令、溯源信息、发现的暂存与已入库产物）。

    Args:
        context: 已认证作业上下文。
        job_id: 正整数作业编号文本。

    Returns:
        ToolRunDetailResponse，作业尚未开始时 state 为 None。

    Raises:
        JobInputError: 编号非法（422）。
        JobNotFoundError: 作业不存在（404）。
        ExternalError: 状态文件读取损坏（502）。

    Side Effects:
        无（只读数据库作业记录和状态目录小 JSON 文件，绝不访问存储根）。

    Time Semantics:
        同步本地读取。
    """
    identifier = _identifier(job_id)
    record = context.service.get(_job_request(context), identifier)
    state = read_run_state(context.paths, record.job_id)
    if state is not None and identity(context.account).account.role is Role.MEMBER:
        state = _redact_tool_run_state_for_member(request, context, record, state)
    return ToolRunDetailResponse(job_id=str(record.job_id), state=state)


@router.post(
    "/runs/{job_id}/resume",
    response_model=JobResponse,
    status_code=201,
    operation_id="resume_tool_run",
)
def resume_tool_run(context: JobContext, job_id: str) -> JobResponse:
    """基于已结束/失败/取消的工具运行作业原地续跑，复用原暂存与临时目录。

    Args:
        context: 已认证作业上下文。
        job_id: 原工具运行作业编号文本。

    Returns:
        HTTP 201，新建的续跑作业记录。

    Raises:
        JobInputError: 编号非法或原作业不是工具运行作业（422）。
        ConflictError: 原作业尚未进入终态，或暂存目录已被清理（409）。

    Side Effects:
        提交新作业与操作日志，不修改原作业记录。

    Time Semantics:
        提交后立即返回，由 worker 复用原暂存目录执行。
    """
    identifier = _identifier(job_id)
    record = context.service.get(_job_request(context), identifier)
    _require_tool_run_terminal(record)
    state = read_run_state(context.paths, record.job_id)
    if state is None or state.staging_cleaned:
        failure = _conflict("暂存目录已清理或尚未创建，无法原地续跑")
        raise failure
    original = ToolRunParameters.model_validate(record.parameters)
    resumed = original.model_copy(update={"resume_from_job_id": record.job_id})
    created = context.service.submit(
        _job_request(context),
        record.type_name,
        resumed.model_dump(mode="json"),
    )
    return _job_response(context, created)


@router.post(
    "/runs/{job_id}/ingest",
    response_model=JobResponse,
    status_code=201,
    operation_id="ingest_tool_run",
)
def ingest_tool_run(
    request: Request, context: JobContext, job_id: str, body: SubmitToolIngestPayload
) -> JobResponse:
    """提交将工具暂存产物（全部或选中项、可改名解决冲突）入库的作业。

    Args:
        context: 已认证作业上下文。
        job_id: 对应工具运行作业编号文本。
        body: 待入库项及可选目标目录覆盖。

    Returns:
        HTTP 201，新建的 tool_ingest 作业记录。

    Raises:
        JobInputError: 编号非法或作业类型不符（422）。
        ConflictError: 原作业仍在运行或暂存已清理（409）。

    Side Effects:
        提交 tool_ingest 作业与操作日志。

    Time Semantics:
        异步由 worker 持导航写锁完成改名与入库。
    """
    identifier = _identifier(job_id)
    record = context.service.get(_job_request(context), identifier)
    _require_tool_run_terminal(record)
    state = read_run_state(context.paths, record.job_id)
    if state is None or state.staging_cleaned:
        failure = _conflict("暂存目录不存在或已清理，没有可入库产物")
        raise failure
    if state.output_root is None:
        failure = _conflict("该只读/无输出模式未使用可写存储根，没有可入库产物")
        raise failure
    _validate_dataset_output_root_usage(request, state.output_root)
    created = context.service.submit(
        _job_request(context),
        TOOL_INGEST_TYPE,
        {
            "run_job_id": record.job_id,
            "items": [item.model_dump(mode="json") for item in body.items],
            "target_dir": body.target_dir,
        },
    )
    return _job_response(context, created)


@router.post(
    "/runs/{job_id}/cleanup",
    response_model=JobResponse,
    status_code=201,
    operation_id="cleanup_tool_run",
)
def cleanup_tool_run(context: JobContext, job_id: str) -> JobResponse:
    """提交清理某次工具运行残留暂存与本机临时目录的作业。

    Args:
        context: 已认证作业上下文。
        job_id: 对应工具运行作业编号文本。

    Returns:
        HTTP 201，新建的 tool_cleanup 作业记录。

    Raises:
        JobInputError: 编号非法或作业类型不符（422）。
        ConflictError: 原作业未结束或暂存已清理（409）。

    Side Effects:
        提交 tool_cleanup 作业与操作日志。

    Time Semantics:
        异步由 worker 安全删除暂存目录。
    """
    identifier = _identifier(job_id)
    record = context.service.get(_job_request(context), identifier)
    _require_tool_run_terminal(record)
    state = read_run_state(context.paths, record.job_id)
    if state is None or state.staging_cleaned:
        failure = _conflict("该作业的暂存目录已清理或从未创建")
        raise failure
    created = context.service.submit(
        _job_request(context),
        TOOL_CLEANUP_TYPE,
        {"run_job_id": record.job_id},
    )
    return _job_response(context, created)


def _require_nav_root(request: Request) -> Path:
    """获取装配的导航层根目录，缺失时返回 502。"""
    nav_root = getattr(request.app.state, "tools_nav_root", None)
    if nav_root is None:
        raise ExternalError(
            (
                Diagnostic(
                    level=DiagnosticLevel.ERROR,
                    category=DiagnosticCategory.EXTERNAL,
                    stage="工具接口",
                    source="平台",
                    objects=(),
                    rule="tools.configuration",
                    actual="工具接口尚未配置导航层根目录",
                    expected="启动时调用 configure_tools 注入 nav_root",
                    consequence="无法扫描工具库清单",
                    next_step="检查 Web 启动配置并重启",
                ),
            )
        )
    if not isinstance(nav_root, Path):
        raise DefectError()
    return nav_root


def _resolve_submit_ingest_mode(body: SubmitToolRunPayload, default_mode: IngestMode) -> IngestMode:
    """按显式 ingest_mode、兼容字段 auto_ingest、模式默认值的顺序确定登记方式。"""
    if body.ingest_mode is not None:
        return body.ingest_mode
    if body.auto_ingest is not None:
        return "new_dataset" if body.auto_ingest else "none"
    return default_mode


def _mode_responses(manifest: ToolManifest) -> tuple[ToolModeResponse, ...]:
    """把多模式清单的所有 mode 投影为前端摘要元组。"""
    responses: list[ToolModeResponse] = []
    for item in manifest.modes:
        resolved = resolve_tool_mode(manifest, item.id)
        preflight = resolved.preflight
        responses.append(
            ToolModeResponse(
                id=item.id,
                label=item.label,
                description=resolved.description,
                requires_gpu=resolved.requires_gpu,
                gpu_count=resolved.gpu_count,
                requires_input=resolved.requires_input,
                timeout_s=resolved.timeout_s,
                output_format=resolved.output_format,
                output_version=resolved.output_version,
                default_target_dir=resolved.default_target_dir,
                default_ingest_mode=resolved.default_ingest_mode,
                has_preflight=preflight is not None,
                uses_output_dir=resolved.uses_output_dir,
                modifies_input=resolved.modifies_input,
                run_args=resolved.run.args,
                preflight_args=None if preflight is None else preflight.args,
                preflight_append_flags=bool(preflight and preflight.append_flags),
            )
        )
    return tuple(responses)


def _to_conflict(
    conflict: DuplicateToolConflict, *, library_root: Path, is_admin: bool
) -> ToolConflictResponse:
    """将重复 tool_id 扫描冲突投影为 HTTP 响应；普通成员仅见工具库相对路径。"""

    def display_path(path: Path) -> str:
        if is_admin:
            return str(path)
        try:
            return f"工具/{path.relative_to(library_root).as_posix()}"
        except ValueError:
            return f"工具/{path.parent.name}/{path.name}"

    selected_display = display_path(conflict.selected_manifest_path)
    all_displays = tuple(display_path(path) for path in conflict.manifest_paths)
    return ToolConflictResponse(
        tool_id=conflict.tool_id,
        selected_manifest_path=selected_display,
        manifest_paths=all_displays,
        message=(
            f"发现 {len(all_displays)} 份清单声明了相同的 tool_id「{conflict.tool_id}」，"
            f"当前优先使用：{selected_display}；请清理重复清单避免歧义。"
        ),
    )


def _record_category_audit(
    engine: Engine,
    context: AccountRequestContext,
    *,
    result_kind: OperationResult,
    failure_category: DiagnosticCategory | None,
    before_path: str | None,
    after_path: str | None,
) -> None:
    """在写事务中重验管理员身份并记录工具分类变更审计日志。"""
    try:
        with session_scope(engine) as session:
            actor_row = authorize(session, identity(context), context.now, admin=True)
            actor = ActorRef(actor_row.account_id, actor_row.display_name)
            before = AuditValues(storage_path=before_path) if before_path else AuditValues()
            after = (
                AuditValues(storage_path=after_path)
                if result_kind is OperationResult.SUCCESS and after_path
                else AuditValues()
            )
            append_operation(
                session,
                OperationEvent(
                    occurred_at=context.now,
                    actor=actor,
                    operation=OperationType.UPDATE_TOOL_CATEGORY,
                    target=ObjectRef("account", str(actor_row.account_id), actor_row.display_name),
                    result=result_kind,
                    failure_category=failure_category,
                    context=context.audit,
                    details=OperationDetails(before=before, after=after),
                ),
            )
    except Exception:
        if result_kind is OperationResult.SUCCESS:
            raise


def _to_summary(item: DiscoveredTool, *, is_admin: bool = True) -> ToolSummaryResponse:
    """把领域 DiscoveredTool 投影为 HTTP 响应模型；普通成员隐藏宿主机物理路径。"""
    manifest = item.manifest
    manifest_display = str(item.manifest_path) if is_admin else item.manifest_path.name
    if manifest is None:
        return ToolSummaryResponse(
            tool_id=item.tool_id,
            name=item.tool_id,
            version="unknown",
            description="",
            status=item.status,
            error=item.error if is_admin else "工具清单配置无效，请联系管理员核查",
            manifest_path=manifest_display,
            tool_dir=None,
            executable_path=None,
        )
    default_mode = resolve_tool_mode(manifest)
    preflight = default_mode.preflight
    exec_display = (
        (None if item.executable_path is None else str(item.executable_path))
        if is_admin
        else (None if item.executable_path is None else item.executable_path.name)
    )
    tool_dir_display = (
        (None if item.tool_dir is None else str(item.tool_dir)) if is_admin else "<工具目录>"
    )
    return ToolSummaryResponse(
        tool_id=manifest.id,
        name=manifest.name,
        version=manifest.version,
        description=manifest.description,
        status=item.status,
        error=item.error
        if is_admin
        else ("工具可执行程序尚未就绪，请联系管理员检查" if item.error else None),
        manifest_path=manifest_display,
        tool_dir=tool_dir_display,
        executable_path=exec_display,
        category=manifest.category,
        requires_gpu=default_mode.requires_gpu,
        gpu_count=default_mode.gpu_count,
        requires_input=default_mode.requires_input,
        allow_network=manifest.allow_network,
        timeout_s=default_mode.timeout_s,
        formats=manifest.formats,
        robot_models=manifest.robot_models,
        target_datasets=manifest.target_datasets,
        output_format=default_mode.output_format,
        output_version=default_mode.output_version,
        default_target_dir=default_mode.default_target_dir,
        output_layout=manifest.output_layout,
        default_ingest_mode=default_mode.default_ingest_mode,
        has_preflight=preflight is not None,
        uses_output_dir=default_mode.uses_output_dir,
        modifies_input=default_mode.modifies_input,
        run_args=default_mode.run.args,
        preflight_args=None if preflight is None else preflight.args,
        preflight_append_flags=bool(preflight and preflight.append_flags),
        modes=_mode_responses(manifest),
        params=tuple(
            ToolParamResponse(
                key=param.key,
                label=param.label,
                kind=param.kind,
                default=param.default,
                options=param.options,
                flag=param.flag,
                false_flag=param.false_flag,
                group=param.group,
                modes=param.modes,
                required=param.required,
                help=param.help,
            )
            for param in manifest.params
        ),
    )


def _validate_dataset_output_root_usage(request: Request | None, root_name: str) -> None:
    """当输出目标已登记为纯模型权重存储根时，提前在 HTTP 边界拒绝数据集工具运行或入库（ADR 0014）。"""
    if request is None:
        return
    engine = getattr(request.app.state, "database_engine", None)
    if engine is None:
        return
    from rdp.storage_access.models import StorageUsageKind
    from rdp.storage_access.provider import StorageRootProvider

    dyn_root = StorageRootProvider(engine).get(root_name)
    if dyn_root is not None and dyn_root.usage_kind is StorageUsageKind.MODEL_WEIGHTS:
        raise JobInputError(
            (
                Diagnostic(
                    level=DiagnosticLevel.ERROR,
                    category=DiagnosticCategory.INPUT,
                    stage="工具运行准备",
                    source="平台",
                    objects=(),
                    rule="TOOL_OUTPUT_ROOT_USAGE",
                    actual=f"存储根 {root_name!r} 用途为模型权重（model_weights），不能用于数据集暂存或入库",
                    expected="选择用途为数据集（dataset）或混合（mixed）的可写存储根",
                    consequence="本次工具作业未提交",
                    next_step="切换输出存储根为数据集或混合用途存储根后重试",
                ),
            )
        )


def _validate_mode_input(
    requires_input: bool, dataset_id: str | None, input_path: str | None
) -> None:
    """在 HTTP 提交阶段立即核验输入来源与模式 requires_input 声明一致。"""
    has_input = dataset_id is not None or input_path is not None
    if requires_input and not has_input:
        raise JobInputError(
            invalid_field("dataset_id", "该工具模式要求提供 dataset_id 或 input_path").diagnostics
        )
    if not requires_input and has_input:
        raise JobInputError(
            invalid_field(
                "dataset_id", "该工具模式无需本地输入，请省略 dataset_id 和 input_path"
            ).diagnostics
        )


def _validate_in_place_input_root_writable(
    request: Request,
    dataset_id: str | None,
    link_name: str | None,
    input_path: str | None,
) -> None:
    """原位修改模式提交前校验输入路径或数据集所在存储根本身并非只读根（writable=True）。"""
    from sqlalchemy import Engine, select, text

    from rdp.infra.db.connection import session_scope
    from rdp.infra.diagnostics import InputError
    from rdp.storage_access.models import StorageRootRow

    engine = getattr(request.app.state, "database_engine", None)
    if not isinstance(engine, Engine):
        return
    with session_scope(engine, read_only=True) as session:
        roots = tuple(session.scalars(select(StorageRootRow)))
        if not roots:
            return
        roots_by_name = {item.name: item for item in roots}
        ordered = sorted(roots, key=lambda item: len(Path(item.path).parts), reverse=True)
        if input_path:
            target = Path(input_path)
            matched = next((r for r in ordered if target.is_relative_to(Path(r.path))), None)
            if matched is not None and not matched.writable:
                raise InputError(
                    (
                        Diagnostic(
                            level=DiagnosticLevel.ERROR,
                            category=DiagnosticCategory.INPUT,
                            stage="工具运行准备",
                            source="平台",
                            objects=(),
                            rule="TOOL_INPUT_ROOT_READONLY",
                            actual=f"输入所在存储根 {matched.name!r} 为只读，禁止运行原位修改模式",
                            expected="选择位于可写存储根的数据，或使用输出到新目录的转换模式",
                            consequence="本次工具运行请求被拒绝，未修改源数据",
                            next_step="改选可写存储根上的数据集或切换非原位模式",
                        ),
                    )
                )
        elif dataset_id:
            sql = (
                "SELECT dl.storage_root_name FROM dataset_links AS dl "
                "JOIN dataset_entries AS de ON de.path = dl.entry_path "
                "WHERE de.dataset_id = :ds_id"
            )
            params: dict[str, object] = {"ds_id": dataset_id}
            if link_name:
                sql += " AND dl.name = :link_name"
                params["link_name"] = link_name
            link_roots = [
                row[0]
                for row in session.execute(text(sql), params).all()
                if isinstance(row[0], str)
            ]
            if link_roots and all(
                not roots_by_name[name].writable for name in link_roots if name in roots_by_name
            ):
                raise InputError(
                    (
                        Diagnostic(
                            level=DiagnosticLevel.ERROR,
                            category=DiagnosticCategory.INPUT,
                            stage="工具运行准备",
                            source="平台",
                            objects=(),
                            rule="TOOL_INPUT_ROOT_READONLY",
                            actual="目标数据集关联的存储根为只读，禁止运行原位修改模式",
                            expected="选择位于可写存储根的数据集，或使用输出到新目录的转换模式",
                            consequence="本次工具运行请求被拒绝，未修改已入库只读数据",
                            next_step="改用转换模式输出到可写存储根",
                        ),
                    )
                )


def _redact_tool_run_state_for_member(
    request: Request,
    context: JobApiContext,
    record: JobRecord,
    state: ToolRunState,
) -> ToolRunState:
    """对普通成员脱敏工具运行状态中的宿主机可执行路径与禁访存储根路径。"""
    import shlex

    from sqlalchemy import Engine

    from rdp.infra.db.connection import session_scope
    from rdp.storage_access.acl import denied_root_paths, redact_denied_path, redact_denied_text

    del record
    who = identity(context.account).account
    denied: tuple[Path, ...] = ()
    engine = getattr(request.app.state, "database_engine", None)
    if isinstance(engine, Engine):
        with session_scope(engine, read_only=True) as session:
            denied = denied_root_paths(session, account_id=who.account_id, role=who.role.value)
    nav_root = getattr(request.app.state, "tools_nav_root", None)
    tools_prefix = str(tools_library_root(nav_root)) if isinstance(nav_root, Path) else None

    def clean_token(token: str) -> str:
        cleaned = redact_denied_text(token, denied)
        if tools_prefix and cleaned.startswith(tools_prefix + "/"):
            cleaned = "<工具库>/" + cleaned.removeprefix(tools_prefix + "/")
        return cleaned

    new_argv = tuple(clean_token(tok) for tok in state.argv)
    new_exec = Path(state.tool.executable).name
    new_trace = state.tool.model_copy(update={"executable": new_exec})
    new_input = None if state.input_path is None else redact_denied_path(state.input_path, denied)
    return state.model_copy(
        update={
            "tool": new_trace,
            "argv": new_argv,
            "command_line": shlex.join(new_argv),
            "input_path": new_input,
        }
    )


def _job_request(context: JobApiContext) -> JobRequest:
    """复用已认证身份、请求时刻与审计来源。"""
    return JobRequest(identity(context.account), context.account.now, context.account.audit)


def _job_response(context: JobApiContext, record: JobRecord) -> JobResponse:
    """按当前账号角色返回统一作业响应。"""
    return _raw_job_response(record, role=identity(context.account).account.role)


def _identifier(value: str) -> int:
    """校验规范正整数作业编号文本。"""
    if re.fullmatch(r"[1-9][0-9]{0,18}", value) is None or int(value) > MAX_SQLITE_INTEGER:
        raise JobInputError(invalid_field("job_id", "1至2^63-1的规范十进制文本").diagnostics)
    return int(value)


def _require_tool_run_terminal(record: JobRecord) -> None:
    """要求目标记录是已进入终态的工具运行作业。"""
    if record.type_name not in {TOOL_RUN_TYPE, TOOL_RUN_GPU_TYPE}:
        raise JobInputError(invalid_field("job_id", "工具运行作业编号").diagnostics)
    if record.state not in _TERMINAL_STATES:
        raise _conflict("作业仍在运行或排队中，请等待结束或先取消后再操作")


def _conflict(actual: str) -> ConflictError:
    """构造 409 状态冲突诊断。"""
    return ConflictError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.CONFLICT,
                stage="工具运行操作",
                source="平台",
                objects=(),
                rule="TOOL_RUN_STATE_CONFLICT",
                actual=actual,
                expected="工具运行作业已结束且暂存目录仍存在",
                consequence="本次操作未提交",
                next_step="刷新作业详情页确认当前状态",
            ),
        )
    )

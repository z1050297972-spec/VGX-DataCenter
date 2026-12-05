"""作业 HTTP 入口（08）；全局 Origin→认证→强制改密→路由→参数，所有登录账号可访问。

不使用 get_admin_context，不执行作业或访问存储根；沿用第 6 张账号上下文和第 7 张审计来源。
应用工厂只登记路由；第 11 张 Web 入口显式构造 registry/StatePaths 并调用 configure_jobs。
"""

import json
import re
from collections import OrderedDict
from dataclasses import asdict, dataclass
from dataclasses import field as dataclass_field
from pathlib import Path
from threading import Lock
from typing import Annotated, cast

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import Engine

from rdp.accounts.types import Role
from rdp.api._account_context import identity
from rdp.api._job_views import response as _raw_response
from rdp.api._redaction import member_log_tail
from rdp.api.account_auth import AccountRequestContext, get_admin_context, get_authenticated_context
from rdp.api.job_schemas import (
    BatchCancelRequest,
    BatchCancelResponse,
    BatchCancelSkipped,
    JobFilters,
    JobListResponse,
    JobLogChunkResponse,
    JobLogResponse,
    JobResponse,
    SubmitJobPayload,
    WorkerStatusResponse,
)
from rdp.api.scheduling_schemas import (
    GpuUsageResponse,
    ScheduleResponse,
    SchedulingResponse,
    TypeUsageResponse,
)
from rdp.infra.db.connection import session_scope
from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import (
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    ExternalError,
)
from rdp.infra.ids import MAX_SQLITE_INTEGER
from rdp.infra.state import StatePaths
from rdp.jobs import _acl
from rdp.jobs.downloads.adjustments import SqlAdjustmentChannel
from rdp.jobs.downloads.cleanup import DeleteParameters
from rdp.jobs.downloads.job import DownloadAdjustment, DownloadParameters, DownloadStatus
from rdp.jobs.downloads.preview import PreviewResult, read_download_preview
from rdp.jobs.downloads.staging import (
    ScanParameters,
    StagingSnapshot,
    read_staging_snapshot,
    scan_live_staging,
)
from rdp.jobs.errors import JobInputError
from rdp.jobs.example import CountParameters
from rdp.jobs.logs import LogChunk, LogTail, read_log_chunk, read_log_tail, safe_log_path
from rdp.jobs.models import JobRow
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.policy import JOB_LOG_TAIL_MAX_BYTES
from rdp.jobs.registry import JobRegistry
from rdp.jobs.scheduling_service import SchedulingService
from rdp.jobs.scheduling_types import SchedulingCatalog
from rdp.jobs.service import JobRequest, JobService
from rdp.jobs.tool_runner.parameters import TOOL_STREAM_JOB_TYPES
from rdp.jobs.types import JobQuery, JobRecord, JobState
from rdp.jobs.worker import heartbeat_online
from rdp.storage_access.acl import is_acl_enforced_for_member, readable_root_names
from rdp.storage_access.provider import StorageRootProvider

router = APIRouter(prefix="/api/jobs", tags=["jobs"])
worker_router = APIRouter(prefix="/api/worker", tags=["worker"])
AuthenticatedContext = Annotated[AccountRequestContext, Depends(get_authenticated_context)]
_LOG_TAIL_CACHE_LIMIT = 128
type _LogTailCacheKey = tuple[str, str, bool, int, int]
_LOG_TAIL_CACHE: OrderedDict[_LogTailCacheKey, LogTail] = OrderedDict()
_LOG_TAIL_LOCK = Lock()


@dataclass(frozen=True)
class JobApiContext:
    """请求依赖对象；身份来源与数据库/路径由服务端明确装配。

    Attributes:
        account: 第 6 张已认证上下文，含唯一请求时刻和审计来源。
        service: 应用私有 JobService，不创建线程或缓存权限。
        paths: 应用显式状态路径，只允许日志尾读。
        scheduling: 必填关键字，应用只读调度服务；确实尚未配置时显式 None，调度接口报依赖不可用。
    """

    account: AccountRequestContext
    service: JobService
    paths: StatePaths
    scheduling: SchedulingService | None = dataclass_field(kw_only=True)


def configure_jobs(
    app: FastAPI,
    paths: StatePaths,
    registry: JobRegistry,
    *,
    scheduling: SchedulingCatalog,
) -> None:
    """给已配置数据库的 Web 应用绑定作业依赖。

    Args:
        app: create_app 返回的应用，database 非空且已迁移。
        paths: 显式配置的状态目录布局，不访问真实默认 home。
        registry: Web 入口构造的 production_registry 或测试登记对象。
        scheduling: 必填关键字，Web 入口提供的有效资源配置、定时登记和本地时区；
            无卡/无定时规则须提供相应空集合，不能省略或传 None 伪造未装配。

    Returns:
        无；应用 state 持有作业服务与路径，离线 OpenAPI 导出不需要调用。

    Raises:
        ExternalError: 应用没有数据库，不能假装提供业务服务。
        DefectError: 装配类型非法、路径与数据库不匹配或重复覆盖运行中服务。

    Side Effects:
        只修改 app.state，绑定 SchedulingService，Web 不自己读配置或构造资源池。
        不迁移、不初始化目录、不启动 worker、不修改已注册路径。

    Time Semantics:
        启动接收请求前调用一次，不读墙钟，无等待。
    """
    engine = getattr(app.state, "database_engine", None)
    if engine is None:
        failure = _unavailable()
        raise failure
    if not isinstance(engine, Engine):
        raise DefectError()
    if (
        app.middleware_stack is not None
        or getattr(app.state, "job_service", None) is not None
        or Path(engine.url.database or "") != paths.database
    ):
        raise DefectError()
    configured_scheduling = SchedulingService(engine, scheduling)
    app.state.job_service = JobService(engine, registry)
    app.state.scheduling_service = configured_scheduling
    app.state.job_paths = paths


def get_job_context(request: Request, account: AuthenticatedContext) -> JobApiContext:
    """取得已认证请求和显式装配的作业依赖。

    Args:
        request: 当前请求，只读 app.state，不接收路径或身份声明。
        account: get_authenticated_context 的结果，包含服务端时刻和 request_audit_context。

    Returns:
        当前请求 JobApiContext，普通成员与管理员相同。

    Raises:
        AuthenticationError: 未登录，401 并清 cookie。
        AuthorizationError: 写请求 Origin 不合法，403，先于认证和参数。
        PasswordChangeRequiredError: 必须改密码，403。
        ExternalError: 作业服务未配置，502。
        DefectError: 依赖或时钟损坏，500。

    Side Effects:
        仅复用全局鉴权结果，身份刷新沿用第 6 张，不额外读 cookie、记录载荷或创建服务。

    Time Semantics:
        每请求复用一个 UTC 时刻；不因轮询重置作业计时。
    """
    service, paths = (
        getattr(request.app.state, "job_service", None),
        getattr(request.app.state, "job_paths", None),
    )
    if service is None or paths is None:
        failure = _unavailable()
        raise failure
    if not isinstance(service, JobService) or not isinstance(paths, StatePaths):
        raise DefectError()
    scheduling = getattr(request.app.state, "scheduling_service", None)
    if scheduling is not None and not isinstance(scheduling, SchedulingService):
        raise DefectError()
    return JobApiContext(account, service, paths, scheduling=scheduling)


JobContext = Annotated[JobApiContext, Depends(get_job_context)]


def _response(context: JobApiContext, record: JobRecord) -> JobResponse:
    """所有作业响应都依据当前身份过滤诊断，包括取消和重新提交的返回值。"""
    return _raw_response(record, role=identity(context.account).account.role)


async def _submission_context(request: Request, context: JobContext) -> JobApiContext:
    """只取类型键先做权限检查，其他字段留给原请求模型校验。"""
    try:
        payload = await request.json()
    except json.JSONDecodeError:
        return context
    type_name = (
        cast(dict[str, object], payload).get("type_name") if isinstance(payload, dict) else None
    )
    if isinstance(type_name, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,63}", type_name):
        await run_in_threadpool(context.service.check_submission_role, _request(context), type_name)
    return context


SubmissionContext = Annotated[JobApiContext, Depends(_submission_context)]


@router.get("", response_model=JobListResponse, operation_id="list_jobs")
def list_jobs(context: JobContext, filters: Annotated[JobFilters, Query()]) -> JobListResponse:
    """返回按状态筛选、按自增编号倒序的作业游标页。

    Args:
        context: 已认证作业上下文，允许所有登录账号。
        filters: 状态、绑定游标及 1-100 的 limit，不接收操作者筛选以限制权限。

    Returns:
        HTTP 200 倒序页，编号为文本，UTC 微秒，末页 next_cursor=null。

    Raises:
        JobInputError: 筛选/游标非法，422；不回退查全部。
        AuthenticationError: 领域重验失败，401。
        PasswordChangeRequiredError: 强制改密，403。
        InputError: 数据库损坏，400。
        ConflictError: 读取锁冲突，409。
        ExternalError: 查询失败，502。
        DefectError: 转换或时钟错误，500；状态码以规范 6.2 为准。

    Side Effects:
        只读作业及当前页账号存在性，不读取作业日志，不记查看操作日志。

    Time Semantics:
        单次读锁最多 BUSY_TIMEOUT_MS；轮询由前端每秒发起，接口无等待循环。
    """
    page = context.service.list(
        _request(context),
        JobQuery(
            filters.state,
            filters.cursor,
            filters.limit,
            type_name=filters.type_name,
            q=filters.q,
        ),
    )
    return JobListResponse(
        items=tuple(_response(context, record) for record in page.items),
        next_cursor=page.next_cursor,
    )


@router.post("", response_model=JobResponse, status_code=201, operation_id="submit_job")
def submit_job(context: SubmissionContext, body: SubmitJobPayload) -> JobResponse:
    """提交登记类型并原子写操作日志。

    Args:
        context: 通过全局 Origin/登录/改密检查的上下文，审计来源必填。
        body: 稳定类型键及无秘密 JSON 参数，领域按对应模型校验。

    Returns:
        HTTP 201，新 queued 记录；事务提交后才响应，不等待 worker 在线。

    Raises:
        JobInputError: 未登记类型或模型/容量校验失败，422，不回显值。
        AuthenticationError: 写事务内会话失效，401。
        PasswordChangeRequiredError: 必须改密，403。
        AuthorizationError: 当前角色不满足类型提交声明，403，先于参数校验。
        InputError: 数据库损坏，400。
        ConflictError: 写入竞争/编号耗尽，409。
        ExternalError: 作业/日志事务失败，502。
        DefectError: 上下文/时钟/响应错误，500；统一处理器报告审计补记失败。

    Side Effects:
        新作业和提交操作日志同事务；参数不进审计明细，不在 Web 执行类型函数。

    Time Semantics:
        一次请求唯一 UTC 时刻；普通写锁预算 5 秒、失败补记 100 毫秒，不重试 POST。
    """
    return _response(
        context, context.service.submit(_request(context), body.type_name, dict(body.parameters))
    )


@router.post(
    "/download", response_model=JobResponse, status_code=201, operation_id="submit_download_job"
)
def submit_download_job(context: JobContext, body: DownloadParameters) -> JobResponse:
    """提交下载作业，不在 Web 访问存储根。

    Args:
        context: 已认证请求上下文。
        body: 下载参数，范围由下载参数模型校验。

    Returns:
        新建的排队作业。

    Raises:
        JobInputError: 参数或作业类型无效。
        ConflictError: 数据库事务冲突。
        ExternalError: 数据库不可用。

    Side Effects:
        在同一事务中写入作业和操作日志。

    Time Semantics:
        使用请求时刻，不等待 worker 执行。
    """
    return _response(
        context, context.service.submit(_request(context), "download", body.model_dump(mode="json"))
    )


@router.post(
    "/download-preview",
    response_model=JobResponse,
    status_code=201,
    operation_id="submit_download_preview",
)
def submit_download_preview(context: JobContext, body: DownloadParameters) -> JobResponse:
    """提交由 worker 执行的只读下载预览。

    Args:
        context: 已认证身份及作业服务。
        body: 下载计划参数。

    Returns:
        排队中的预览作业。

    Raises:
        JobInputError: 参数不满足作业契约。
        ExternalError: 数据库不可用。

    Side Effects:
        原子登记作业及提交日志，不访问存储根。

    Time Semantics:
        立即返回排队状态，不等待预览。
    """
    return _response(
        context,
        context.service.submit(_request(context), "download_preview", body.model_dump(mode="json")),
    )


@router.get(
    "/{job_id}/download-preview", response_model=PreviewResult, operation_id="get_download_preview"
)
def get_download_preview(context: JobContext, job_id: str) -> PreviewResult:
    """从状态目录读取已发布的预览摘要。

    Args:
        context: 已认证身份及状态目录布局。
        job_id: 正整数预览作业编号文本。

    Returns:
        不包含凭据或存储路径的预览摘要。

    Raises:
        InputError: 作业不是预览或结果不存在。
        ExternalError: 状态目录不可读。

    Side Effects:
        只读作业记录和状态目录，不访问存储根。

    Time Semantics:
        结果为 worker 发布时的快照。
    """
    identifier = _identifier(job_id)
    job = context.service.get(_request(context), identifier)
    if (
        job.type_name != "download_preview"
        or job.state is not JobState.COMPLETED
        or job.summary is None
        or job.summary.outcome not in (JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS)
    ):
        problem = invalid_field("job_id", "已成功完成的下载预览作业")
        raise problem
    return read_download_preview(context.paths, identifier)


@router.post(
    "/download-staging-scan",
    response_model=JobResponse,
    status_code=201,
    operation_id="submit_download_staging_scan",
)
def submit_download_staging_scan(context: JobContext, body: ScanParameters) -> JobResponse:
    """提交 worker 只读扫描可写根的暂存目录。

    Args:
        context: 已认证身份和作业服务。
        body: 空参数；客户端不提供路径。

    Returns:
        新建的排队扫描作业。

    Raises:
        JobInputError: 参数或作业类型无效。
        ExternalError: 作业数据库不可用。

    Side Effects:
        原子写入作业和操作日志，不访问存储根。

    Time Semantics:
        不等待扫描完成；worker 在后续生成快照。
    """
    return _response(
        context,
        context.service.submit(
            _request(context), "download_staging_scan", body.model_dump(mode="json")
        ),
    )


@router.get(
    "/{job_id}/download-staging",
    response_model=StagingSnapshot,
    operation_id="get_download_staging",
)
def get_download_staging(request: Request, context: JobContext, job_id: str) -> StagingSnapshot:
    """读取已成功完成的暂存扫描快照。

    Args:
        request: 包含受管数据库引擎的请求。
        context: 已认证身份和作业服务。
        job_id: 规范正整数作业编号文本。

    Returns:
        数据库中该作业发布的生成时刻和条目快照。

    Raises:
        InputError: 作业不是成功的扫描或快照不存在。
        ExternalError: 数据库不可用。

    Side Effects:
        只读数据库，不访问存储根。

    Time Semantics:
        返回生成时的观察，占用标志不是删除许可。
    """
    identifier = _identifier(job_id)
    job = context.service.get(_request(context), identifier)
    if (
        job.type_name != "download_staging_scan"
        or job.state is not JobState.COMPLETED
        or job.summary is None
        or job.summary.outcome not in (JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS)
    ):
        problem = invalid_field("job_id", "已成功完成的暂存扫描")
        raise problem
    snapshot = read_staging_snapshot(request.app.state.database_engine, identifier)
    who = identity(context.account).account
    with session_scope(request.app.state.database_engine, read_only=True) as session:
        if is_acl_enforced_for_member(session, account_id=who.account_id, role=who.role.value):
            allowed = readable_root_names(session, account_id=who.account_id, role=who.role.value)
            snapshot = snapshot.model_copy(
                update={
                    "items": tuple(item for item in snapshot.items if item.storage_root in allowed)
                }
            )
    return snapshot


@router.get(
    "/download-staging/live",
    response_model=StagingSnapshot,
    operation_id="list_download_staging_live",
)
def list_download_staging_live(request: Request, context: JobContext) -> StagingSnapshot:
    """直接同步列出已登记可写存储根的下载暂存目录，不再必须排队等异步扫描作业。

    Args:
        request: 当前请求，读取数据库引擎和已登记存储根列表。
        context: 已认证账号与请求时刻。

    Returns:
        当前可写根的实时下载暂存目录列表快照。

    Raises:
        ExternalError: 数据库不可用。

    Side Effects:
        只读遍历已登记可写存储根下的暂存/下载目录，不修改文件。

    Time Semantics:
        同步返回当前目录快照。
    """
    engine = request.app.state.database_engine
    inspector = getattr(request.app.state, "storage_inspector", None)
    fallback_roots = () if inspector is None else inspector.roots
    # 动态从数据库读取当前存储根，表为空时回退启动快照；成员仅扫描并展示可读根下的暂存项。
    roots = StorageRootProvider(engine, fallback_roots=fallback_roots).to_config_roots()
    who = identity(context.account).account
    with session_scope(engine, read_only=True) as session:
        if is_acl_enforced_for_member(session, account_id=who.account_id, role=who.role.value):
            allowed = readable_root_names(session, account_id=who.account_id, role=who.role.value)
            roots = tuple(root for root in roots if root.name in allowed)
    return scan_live_staging(
        engine,
        roots,
        context.account.now,
    )


@router.post(
    "/download-staging-delete",
    response_model=JobResponse,
    status_code=201,
    operation_id="submit_download_staging_delete",
)
def submit_download_staging_delete(
    context: JobContext,
    admin: Annotated[AccountRequestContext, Depends(get_admin_context)],
    body: DeleteParameters,
) -> JobResponse:
    """请求 worker 清理管理员确认的暂存目录。

    Args:
        context: 已认证身份和作业服务。
        admin: 全局路由守卫确认的管理员；事务内仍重验权限。
        body: 已校验的根名、仓库身份和 commit 短码，不接收任意路径。

    Returns:
        已记录操作日志的排队清理作业。

    Raises:
        AuthorizationError: 非管理员或管理员身份已失效。
        ConflictError: 目标仓库有下载或清理作业占用。
        JobInputError: 目标参数非法。
        ExternalError: 数据库或操作日志不可用。

    Side Effects:
        只在数据库提交作业与审计，不访问存储根。

    Time Semantics:
        入队时原子核对占用；worker 执行时还必须重新核对和互斥。
    """
    return _response(
        context,
        context.service.submit(
            _request(context), "download_staging_delete", body.model_dump(mode="json")
        ),
    )


@router.post(
    "/example", response_model=JobResponse, status_code=201, operation_id="submit_count_job"
)
def submit_count_job(context: JobContext, body: CountParameters) -> JobResponse:
    """以类型化参数提交“示例：数数”，供表单和 OpenAPI 共同使用。

    Args:
        context: 任意登录且完成改密账号，同源写请求上下文。
        body: 严格步数、毫秒间隔、失败/警告序号及可选整体中止步。

    Returns:
        HTTP 201，type_name=example_count 的新 queued 记录。

    Raises:
        JobInputError: 示例范围或交叉字段非法，422；框架模型错误同样为安全 422。
        AuthenticationError: 会话无效，401。
        PasswordChangeRequiredError: 必须改密，403。
        InputError: 数据库损坏，400。
        ConflictError: 提交锁/约束冲突，409。
        ExternalError: 持久化失败，502。
        DefectError: 示例未正确登记或安全响应映射失败，500。

    Side Effects:
        委托 JobService.submit，与通用提交同一事务和审计规则；无导航层或数据访问。

    Time Semantics:
        body.interval_ms 只影响后台执行，不在 HTTP 里 sleep；锁和补记预算与提交一致。
    """
    record = context.service.submit(
        _request(context), "example_count", body.model_dump(mode="json")
    )
    return _response(context, record)


@router.get(
    "/{job_id}/download-adjustment",
    response_model=DownloadStatus,
    operation_id="get_download_adjustment",
)
def get_download_adjustment(request: Request, context: JobContext, job_id: str) -> DownloadStatus:
    """读取下载运行快照。

    Args:
        request: 包含受管数据库的请求。
        context: 已认证身份。
        job_id: 正整数作业编号文本。

    Returns:
        请求值、实际值和文件计数的数据库快照。

    Raises:
        InputError: 作业不存在或尚未初始化。
        ExternalError: 数据库不可用。

    Side Effects:
        只读数据库。

    Time Semantics:
        返回最近提交的快照，不保证实时。
    """
    identifier = _identifier(job_id)
    who = identity(context.account).account
    with session_scope(request.app.state.database_engine, read_only=True) as session:
        row = session.get(JobRow, identifier)
        if row is not None:
            _acl.require_job_visible(
                session,
                job_id=row.job_id,
                type_name=row.type_name,
                parameters=row.parameters,
                account_id=who.account_id,
                role=who.role.value,
                definition=context.service.registry.lookup(row.type_name),
            )
    return SqlAdjustmentChannel(request.app.state.database_engine).read(identifier)


@router.post(
    "/{job_id}/download-adjustment",
    response_model=DownloadStatus,
    operation_id="set_download_adjustment",
)
def set_download_adjustment(
    request: Request, context: JobContext, job_id: str, body: DownloadAdjustment
) -> DownloadStatus:
    """提交运行中的下载调参请求。

    Args:
        request: 包含受管数据库的请求。
        context: 已认证身份。
        job_id: 正整数作业编号文本。
        body: 并发数及字节每秒速率，至少指定一项。

    Returns:
        最近的调参状态；不保证 worker 已生效。

    Raises:
        InputError: 参数无效或通道不存在。
        ConflictError: 作业不是运行状态。
        ExternalError: 数据库不可用。

    Side Effects:
        写入下载调参通道，不直接访问下载进程。

    Time Semantics:
        写事务提交后可见，由 worker 异步应用。
    """
    identifier = _identifier(job_id)
    who = identity(context.account).account
    with session_scope(request.app.state.database_engine, read_only=True) as session:
        row = session.get(JobRow, identifier)
        if row is not None:
            _acl.require_job_submittable(
                session,
                type_name=row.type_name,
                parameters=row.parameters,
                account_id=who.account_id,
                role=who.role.value,
                definition=context.service.registry.lookup(row.type_name),
            )
    channel = SqlAdjustmentChannel(request.app.state.database_engine)
    channel.submit(identifier, body)
    return channel.read(identifier)


@router.get("/{job_id}", response_model=JobResponse, operation_id="get_job")
def get_job(context: JobContext, job_id: str) -> JobResponse:
    """读取任意作业详情和历史提交人。

    Args:
        context: 已认证上下文，不要求管理员或原提交人。
        job_id: 规范正整数十进制文本，最大 2^63-1，转换前校验。

    Returns:
        HTTP 200；未知进度总数为 null，取消/中断无 outcome，已删账号名字快照仍保留。

    Raises:
        JobInputError: 编号非法，422。
        JobNotFoundError: 编号不存在，404。
        AuthenticationError: 重验身份失败，401。
        PasswordChangeRequiredError: 须改密，403。
        InputError: 数据库损坏，400。
        ConflictError: 读取冲突，409。
        ExternalError: 查询失败，502。
        DefectError: 状态/结果映射错误，500。

    Side Effects:
        只读记录和账号存在性；不把日志文件全量装进响应。

    Time Semantics:
        UTC 微秒输出，浏览器转本地；单次普通读锁预算，无重试。
    """
    return _response(
        context,
        context.service.get(_request(context), _identifier(job_id)),
    )


@router.post("/batch-cancel", response_model=BatchCancelResponse, operation_id="batch_cancel_jobs")
def batch_cancel_jobs(context: JobContext, body: BatchCancelRequest) -> BatchCancelResponse:
    """按编号列表批量取消排队中或运行中作业；单条已终态或不存在只记跳过，不阻断其余作业。

    Args:
        context: 同源 Origin 已检查的登录账号上下文。
        body: 1 至 200 个规范正整数作业编号文本，重复编号自动去重保序。

    Returns:
        HTTP 200，返回成功取消的作业记录与跳过明细。

    Raises:
        JobInputError: 编号列表为空、超限或含非法编号，422。
        AuthenticationError: 会话失效，401。
        PasswordChangeRequiredError: 必须改密，403。
        ExternalError: 数据库事务或审计持久化失败，502。

    Side Effects:
        逐条调用既有 cancel 事务更新状态并记录操作日志；不发送 OS 信号或删除产物。

    Time Semantics:
        按提交顺序逐条写入，每条沿用单作业锁等待预算，不重试。
    """
    from rdp.infra.diagnostics import ConflictError
    from rdp.jobs.errors import JobNotFoundError

    request = _request(context)
    cancelled: list[JobResponse] = []
    skipped: list[BatchCancelSkipped] = []
    for raw_id in dict.fromkeys(body.job_ids):
        try:
            cancelled.append(_response(context, context.service.cancel(request, int(raw_id))))
        except (ConflictError, JobNotFoundError) as error:
            reason = error.diagnostics[0].actual if error.diagnostics else "作业不可取消"
            skipped.append(BatchCancelSkipped(job_id=raw_id, reason=reason))
    return BatchCancelResponse(cancelled=tuple(cancelled), skipped=tuple(skipped))


@router.post("/{job_id}/cancel", response_model=JobResponse, operation_id="cancel_job")
def cancel_job(context: JobContext, job_id: str) -> JobResponse:
    """由当前账号请求取消并返回已提交状态。

    Args:
        context: 同源 Origin 已检查的登录账号上下文。
        job_id: 规范正整数十进制文本，不按账号归属过滤。

    Returns:
        HTTP 200，排队作业已取消或运行作业正在取消，绝不声称外部工具已经退出。

    Raises:
        JobInputError: 编号不合法，422。
        JobNotFoundError: 编号不存在，404。
        ConflictError: 已正在取消/终态、条件更新冲突或写锁失败，409；执行前冲突不记日志。
        AuthenticationError: 会话失效，401。
        PasswordChangeRequiredError: 必须改密，403。
        InputError: 数据库损坏，400。
        ExternalError: 状态/审计事务失败，502。
        DefectError: 上下文或转换缺陷，500。

    Side Effects:
        状态在BEGIN IMMEDIATE内读取，worker先领取则本次转正在取消；状态与日志同事务，取消人是当前账号，不发送OS信号或删除产物。

    Time Semantics:
        最多普通 5 秒锁等待，补记最多 100 毫秒；worker 下次轮询才传播运行中取消。
    """
    return _response(context, context.service.cancel(_request(context), _identifier(job_id)))


@router.post(
    "/{job_id}/resubmit", response_model=JobResponse, status_code=201, operation_id="resubmit_job"
)
def resubmit_job(context: JobContext, job_id: str) -> JobResponse:
    """从终态记录新建作业，保留重新提交来源。

    Args:
        context: 当前点击按钮账号的认证及审计上下文，Origin 已检查。
        job_id: 原作业规范编号文本，只允许三个终态。

    Returns:
        HTTP 201，新编号、当前提交人、原参数及 resubmitted_from；原记录完全不变。

    Raises:
        JobInputError: 编号非法或类型/旧参数按当前版本不兼容，422。
        JobNotFoundError: 原作业不存在，404。
        ConflictError: 原作业非终态或提交竞争，409。
        AuthenticationError: 当前身份无效，401。
        PasswordChangeRequiredError: 强制改密，403。
        InputError: 数据库损坏，400。
        ExternalError: 新记录或审计提交失败，502。
        DefectError: 时间、上下文或响应映射错误，500。

    Side Effects:
        同事务新建作业与提交操作日志，明细带重新提交自，不修改原计数/状态或复制原提交人。

    Time Semantics:
        新提交采用请求 UTC 时刻，不继承旧起止时间；不等待 worker 运行，无自动重试。
    """
    return _response(context, context.service.resubmit(_request(context), _identifier(job_id)))


@router.get("/{job_id}/log", response_model=JobLogResponse, operation_id="get_job_log")
def get_job_log(context: JobContext, job_id: str) -> JobLogResponse:
    """读取指定作业的有界日志尾部。

    Args:
        context: 登录账号及可信状态目录；不得从请求接收文件路径。
        job_id: 正整数十进制文本，通过记录取得 log_path。

    Returns:
        HTTP 200，available/not_started/cleared 及最后至多 50 行；成员版本移除绝对路径、命令和stderr。
        文件已清除不是 500。

    Raises:
        JobInputError: 编号非法，422。
        JobNotFoundError: 作业不存在，404。
        AuthenticationError: 会话失效，401。
        PasswordChangeRequiredError: 必须改密，403。
        InputError: 记录或数据库损坏，400。
        ConflictError: 查询锁冲突，409。
        ExternalError: 权限或文件/数据库 I/O 失败，502。
        DefectError: 路径越界、非普通文件或响应构造错误，500。

    Side Effects:
        先完成只读查询，再读 logs 内最多 64 KiB；不在文件 I/O 期间持数据库事务。

    Time Semantics:
        返回当次末尾完整行，终态后页面停止轮询；不等待新输出或锁住 worker。
    """
    relative_path = context.service.log_path(_request(context), _identifier(job_id))
    if relative_path is None:
        return JobLogResponse(tail=LogTail("not_started", (), False))
    is_member = identity(context.account).account.role is Role.MEMBER
    path = safe_log_path(context.paths, relative_path)
    cache_key: _LogTailCacheKey | None = None
    try:
        metadata = path.stat()
    except FileNotFoundError:
        return JobLogResponse(tail=LogTail("cleared", (), False))
    except OSError:
        metadata = None
    if metadata is not None:
        cache_key = (
            str(context.paths.root),
            relative_path,
            is_member,
            metadata.st_size,
            metadata.st_mtime_ns,
        )
        with _LOG_TAIL_LOCK:
            cached = _LOG_TAIL_CACHE.get(cache_key)
            if cached is not None:
                _LOG_TAIL_CACHE.move_to_end(cache_key)
                return JobLogResponse(tail=cached)
    tail = read_log_tail(context.paths, relative_path)
    if is_member:
        tail = member_log_tail(tail)
    if cache_key is not None and tail.status == "available":
        with _LOG_TAIL_LOCK:
            _LOG_TAIL_CACHE[cache_key] = tail
            _LOG_TAIL_CACHE.move_to_end(cache_key)
            while len(_LOG_TAIL_CACHE) > _LOG_TAIL_CACHE_LIMIT:
                _LOG_TAIL_CACHE.popitem(last=False)
    return JobLogResponse(tail=tail)


@router.get(
    "/{job_id}/log-chunk",
    response_model=JobLogChunkResponse,
    operation_id="get_job_log_chunk",
)
def get_job_log_chunk(
    context: JobContext,
    job_id: str,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit_bytes: Annotated[int, Query(ge=1, le=JOB_LOG_TAIL_MAX_BYTES)] = JOB_LOG_TAIL_MAX_BYTES,
) -> JobLogChunkResponse:
    """按字节偏移增量读取作业日志分片，供页面实时流式展示工具输出（ADR 0013）。

    Args:
        context: 已认证作业上下文与可信状态目录。
        job_id: 规范正整数作业编号文本。
        offset: 上次读取返回的 next_offset，首次传 0。
        limit_bytes: 单次最多读取字节数，1 至 JOB_LOG_TAIL_MAX_BYTES。

    Returns:
        HTTP 200，包含新增完整行、最新 next_offset 与 has_more；工具类作业完整返回 stdout/stderr。

    Raises:
        JobInputError: 编号非法（422）。
        JobNotFoundError: 作业不存在（404）。
        ExternalError: 日志文件读取故障（502）。

    Side Effects:
        无（只读状态目录日志文件有限字节段）。

    Time Semantics:
        单次同步本地读取；运行中前端按短间隔携带 next_offset 增量轮询。
    """
    record = context.service.get(_request(context), _identifier(job_id))
    chunk = read_log_chunk(context.paths, record.log_path, offset=offset, limit_bytes=limit_bytes)
    if (
        identity(context.account).account.role is Role.MEMBER
        and record.type_name not in TOOL_STREAM_JOB_TYPES
        and chunk.status == "available"
    ):
        redacted = member_log_tail(LogTail("available", chunk.lines, False))
        chunk = LogChunk(
            chunk.status,
            chunk.offset,
            chunk.next_offset,
            chunk.total_bytes,
            redacted.lines,
            chunk.has_more,
        )
    return JobLogChunkResponse(chunk=chunk)


@worker_router.get("/status", response_model=WorkerStatusResponse, operation_id="get_worker_status")
def get_worker_status(context: JobContext) -> WorkerStatusResponse:
    """向全部登录账号提供 worker 在线判定。

    Args:
        context: 已认证请求上下文，以 account.now 计算心跳年龄。

    Returns:
        HTTP 200，超过 15 秒离线；无心跳也离线，未来心跳按零秒在线。

    Raises:
        AuthenticationError: 身份失效，401。
        PasswordChangeRequiredError: 强制改密，403。
        InputError: 数据库损坏，400。
        ConflictError: 读锁冲突，409。
        ExternalError: 心跳读取失败，502，不伪装离线。
        DefectError: 时钟、心跳或映射非法，500。

    Side Effects:
        只读单行心跳；不探测进程、不获取 worker 锁、不写操作日志。

    Time Semantics:
        UTC 跨进程比较，响应含 checked_at；每秒轮询由全局登录布局发起。
    """
    heartbeat = context.service.heartbeat(_request(context))
    return WorkerStatusResponse(
        online=heartbeat_online(heartbeat, now=context.account.now),
        instance_id=None if heartbeat is None else heartbeat.instance_id,
        pid=None if heartbeat is None else heartbeat.pid,
        started_at=None if heartbeat is None else heartbeat.started_at,
        last_seen_at=None if heartbeat is None else heartbeat.last_seen_at,
        checked_at=context.account.now,
    )


def _request(context: JobApiContext) -> JobRequest:
    """复用已认证身份、请求唯一时刻与服务器审计来源，不另读cookie或时钟。"""
    account = context.account
    return JobRequest(identity(account), account.now, account.audit)


def _identifier(value: str) -> int:
    """先匹配规范文本再转整数，不接受前导零或浏览器已损失精度的浮点数。"""
    if re.fullmatch(r"[1-9][0-9]{0,18}", value) is None or int(value) > MAX_SQLITE_INTEGER:
        raise JobInputError(invalid_field("job_id", "1至2^63-1的规范十进制文本").diagnostics)
    return int(value)


def _unavailable() -> ExternalError:
    """未装配数据库/状态布局是依赖不可用，不伪装成空队列或worker离线。"""
    return ExternalError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.EXTERNAL,
                stage="作业接口",
                source="平台",
                objects=(),
                rule="作业服务必须完成入口装配",
                actual="作业服务尚未配置",
                expected="配置数据库、状态路径与类型登记",
                consequence="本次作业请求不能执行",
                next_step="检查Web入口的作业服务配置",
            ),
        )
    )


@worker_router.get("/scheduling", response_model=SchedulingResponse, operation_id="get_scheduling")
def get_scheduling(context: JobContext) -> SchedulingResponse:
    """向全部登录账号返回调度的数据库展示快照。

    Args:
        context: 全局认证得到的上下文，必须改密规则照旧；不要求管理员。

    Returns:
        HTTP 200，类型上限/数量、卡主、写锁持有人、每日下次时间及上次结果；编号文本、时刻 UTC。
        每日计划同时带出规则定义中的用途说明。

    Raises:
        AuthenticationError: 未登录或会话重验失败，401。
        PasswordChangeRequiredError: 必须先改密码，403。
        InputError: 数据库/历史记录损坏，400。
        ConflictError: 快照读取锁竞争，409。
        ExternalError: 未注入调度配置或数据库不可读，502，不能伪装为空闲。
        DefectError: 资源副本矛盾、非法时钟或映射错误，500。

    Side Effects:
        只调用 SchedulingService.snapshot；不读配置文件、不探测 GPU、不调用 worker 内存或访问数据盘。
        全部路径走第 6 张全局鉴权，拒绝时先于业务查询；不记查看操作日志。

    Time Semantics:
        使用 account.now 的唯一 UTC 请求时刻；普通读锁 5 秒、无内部轮询，页面约每秒查询。
    """
    if context.scheduling is None:
        failure = _unavailable()
        raise failure
    snapshot = context.scheduling.snapshot(_request(context))
    return SchedulingResponse(
        types=tuple(
            TypeUsageResponse(**asdict(item.capacity), running_count=item.running_count)
            for item in snapshot.types
        ),
        gpus=tuple(
            GpuUsageResponse(
                gpu_index=item.gpu_index,
                job_id=None if item.job_id is None else str(item.job_id),
                availability=item.availability,
                diagnostics=item.diagnostics,
                checked_at=item.checked_at,
            )
            for item in snapshot.gpus
        ),
        navigation_job_id=None
        if snapshot.navigation_job_id is None
        else str(snapshot.navigation_job_id),
        schedules=tuple(
            ScheduleResponse(
                name=item.name,
                description=item.description,
                next_run_at=item.next_run_at,
                last_job_id=None
                if item.last_submission is None
                else str(item.last_submission.job_id),
                last_submitted_at=None
                if item.last_submission is None
                else item.last_submission.submitted_at,
                last_state=item.last_state,
                last_outcome=item.last_outcome,
            )
            for item in snapshot.schedules
        ),
        checked_at=snapshot.checked_at,
        worker_online=snapshot.worker_online,
    )

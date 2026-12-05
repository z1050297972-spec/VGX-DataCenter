"""存储根一键扫描与动态同步 HTTP 入口（入口层，Platform v2 F1）。

所有端点统一声明 get_admin_context，由全局 account_auth 边界在读取请求体与匹配方法前
强制拦截普通成员并返回 403；本模块仅调用只读与提交服务 rdp.jobs.storage_sync.service，
严禁导入任何导航层写入执行模块或直接访问存储根。
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Request

from rdp.api._account_context import identity
from rdp.api._job_views import response as job_response
from rdp.api.account_auth import AccountRequestContext, get_admin_context
from rdp.api.job_schemas import JobResponse
from rdp.api.storage_sync_schemas import (
    StorageSyncApplyRequest,
    StorageSyncScanRequest,
    StorageSyncScanResultResponse,
)
from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import (
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    ExternalError,
)
from rdp.infra.ids import error_source_kind
from rdp.infra.state import StatePaths
from rdp.jobs.errors import JobInputError
from rdp.jobs.service import JobRequest, JobService
from rdp.jobs.storage_sync.models import StorageSyncApplyParams, StorageSyncScanParams
from rdp.jobs.storage_sync.service import (
    StorageSyncScanView,
    get_latest_storage_sync_scan,
    get_storage_sync_scan,
    submit_storage_sync_apply,
    submit_storage_sync_scan,
)

router = APIRouter(prefix="/api/storage-sync", tags=["storage-sync"])
AdminContext = Annotated[AccountRequestContext, Depends(get_admin_context)]


@dataclass(frozen=True)
class StorageSyncApiContext:
    """管理员存储同步接口的请求级依赖组合。"""

    account: AccountRequestContext
    service: JobService
    paths: StatePaths
    nav_root: Path | None


def configure_storage_sync(app: FastAPI, *, nav_root: Path | None = None) -> None:
    """为 Web 应用绑定可选的导航根路径用于提交前核对，装配阶段不触发任何 I/O。"""
    if app.middleware_stack is not None:
        raise DefectError()
    app.state.storage_sync_nav_root = nav_root


def get_storage_sync_context(request: Request, account: AdminContext) -> StorageSyncApiContext:
    """解析管理员存储同步接口所需的作业服务与状态目录依赖。"""
    service = getattr(request.app.state, "job_service", None)
    paths = getattr(request.app.state, "job_paths", None)
    if service is None or paths is None:
        raise ExternalError(
            (
                Diagnostic(
                    level=DiagnosticLevel.ERROR,
                    category=DiagnosticCategory.EXTERNAL,
                    stage="存储同步",
                    source="平台",
                    objects=(),
                    rule="storage_sync.configuration",
                    actual="应用尚未装配作业服务依赖",
                    expected="启动时显式调用 configure_jobs 绑定作业服务与状态目录",
                    consequence="无法发起或查询存储同步作业",
                    next_step="检查服务启动装配并重启",
                ),
            )
        )
    if not isinstance(service, JobService) or not isinstance(paths, StatePaths):
        raise DefectError()
    nav_root = getattr(request.app.state, "storage_sync_nav_root", None)
    if nav_root is None:
        mgmt = getattr(request.app.state, "storage_management", None)
        nav_root = getattr(mgmt, "nav_root", None)
    if nav_root is not None and not isinstance(nav_root, Path):
        raise DefectError()
    return StorageSyncApiContext(account=account, service=service, paths=paths, nav_root=nav_root)


SyncAdminContext = Annotated[StorageSyncApiContext, Depends(get_storage_sync_context)]


@router.post(
    "/scan",
    response_model=JobResponse,
    status_code=201,
    operation_id="submit_storage_sync_scan",
)
def submit_scan(
    context: SyncAdminContext,
    body: StorageSyncScanRequest | None = None,
) -> JobResponse:
    """管理员发起存储根一键只读扫描作业，返回排队作业记录（含 job_id）。"""
    payload = StorageSyncScanRequest() if body is None else body
    params = StorageSyncScanParams(root_names=payload.root_names)
    record = submit_storage_sync_scan(context.service, _job_request(context), params)
    return job_response(record, role=identity(context.account).account.role)


@router.get(
    "/scans/latest",
    response_model=StorageSyncScanResultResponse,
    operation_id="get_latest_storage_sync_scan",
)
def get_latest_scan(context: SyncAdminContext) -> StorageSyncScanResultResponse:
    """管理员查询最近一次存储根扫描作业状态、进度与冻结预览报告。"""
    view = get_latest_storage_sync_scan(context.service, context.paths, _job_request(context))
    return _scan_result_response(context, view)


@router.get(
    "/scans/{job_id}",
    response_model=StorageSyncScanResultResponse,
    operation_id="get_storage_sync_scan",
)
def get_scan(job_id: str, context: SyncAdminContext) -> StorageSyncScanResultResponse:
    """管理员查询指定扫描作业编号的状态、进度与预览报告。"""
    if error_source_kind(job_id) != "job":
        raise JobInputError(invalid_field("job_id", "1 至 2^63-1 的规范十进制文本").diagnostics)
    view = get_storage_sync_scan(context.service, context.paths, _job_request(context), int(job_id))
    return _scan_result_response(context, view)


@router.post(
    "/apply",
    response_model=JobResponse,
    status_code=201,
    operation_id="submit_storage_sync_apply",
)
def submit_apply(body: StorageSyncApplyRequest, context: SyncAdminContext) -> JobResponse:
    """管理员提交审阅勾选后的存储同步应用作业，返回排队作业记录（含 job_id）。"""
    params = StorageSyncApplyParams(
        scan_job_id=int(body.scan_job_id),
        items=body.items,
        batch_data_origin=body.batch_data_origin,
    )
    record = submit_storage_sync_apply(
        context.service,
        context.paths,
        _job_request(context),
        params,
        nav_root=context.nav_root,
    )
    return job_response(record, role=identity(context.account).account.role)


def _job_request(context: SyncAdminContext) -> JobRequest:
    """由服务端认证上下文构造统一时刻与审计来源的 JobRequest。"""
    return JobRequest(identity(context.account), context.account.now, context.account.audit)


def _scan_result_response(
    context: SyncAdminContext, view: StorageSyncScanView
) -> StorageSyncScanResultResponse:
    """将领域扫描视图投影为 HTTP 响应模型。"""
    role = identity(context.account).account.role
    return StorageSyncScanResultResponse(
        job=None if view.job is None else job_response(view.job, role=role),
        report=view.report,
        report_available=view.report_available,
        report_error=view.report_error,
    )

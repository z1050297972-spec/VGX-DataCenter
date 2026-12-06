"""存储根查询、动态管理、5 项只读探针与权限配置 HTTP 入口（入口层）。

只读列表沿用全局账号鉴权，成员仅见非 none 根且绝不泄露 uuid/nfs_export；
管理、宿主机挂载列举、5 项探针、影响评估、权限配置与忽略路径接口仅限管理员
（get_admin_context + 写事务内重验角色 + 同步操作审计日志）。
"""

import logging
import os
import posixpath
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import Response
from sqlalchemy import Engine, func, select

from rdp.accounts._sessions import authorize
from rdp.api._account_context import identity
from rdp.api.account_auth import (
    AccountRequestContext,
    get_admin_context,
    get_authenticated_context,
)
from rdp.api.storage_schemas import (
    ActiveRootJobResponse,
    CreateScanIgnoreRequest,
    CreateStorageRootRequest,
    DeleteStorageRootResponse,
    HostMountResponse,
    HostMountsResponse,
    ModelArchitectureRefResponse,
    ModelWeightRefResponse,
    PendingPathMigrationResponse,
    ProbeCheckItemResponse,
    RootPermissionEntryResponse,
    RootPermissionsResponse,
    ScanIgnoreEntryResponse,
    ScanIgnoresResponse,
    StorageProbeRequest,
    StorageProbeResponse,
    StorageRootImpactResponse,
    StorageRootMutationResponse,
    StorageRootResponse,
    StorageRootsResponse,
    UpdateRootPermissionsRequest,
    UpdateStorageRootRequest,
)
from rdp.infra.actors import ActorRef
from rdp.infra.config import PlatformConfig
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
from rdp.infra.storage import (
    DEFAULT_UUID_DIRECTORY,
    STORAGE_PROBE_TIMEOUT_S,
    LinuxMountSource,
    MountInspector,
    OfflineReason,
    ProbeSystemAdapter,
    list_host_mounts,
    probe_storage_path,
    validate_mount_inspector,
)
from rdp.jobs.datasets.catalog import RESCAN_TYPE
from rdp.jobs.root_usage import DefaultRootUsageInspector
from rdp.jobs.service import JobRequest, JobService
from rdp.storage_access.acl import effective_permission
from rdp.storage_access.exclusion import (
    StorageRootPathMigration,
    list_pending_path_migrations,
)
from rdp.storage_access.models import (
    DynamicStorageRoot,
    StoragePermission,
    StorageScanIgnoreRow,
    StorageUsageKind,
)
from rdp.storage_access.service import (
    UNSET,
    CreateStorageRootInput,
    RootPermissionItem,
    StorageInputError,
    UpdateStorageRootInput,
    add_storage_scan_ignore,
    assess_storage_root_impact,
    create_storage_root,
    delete_storage_root,
    dismiss_storage_root_path_migration,
    get_storage_root_row,
    list_root_permissions,
    list_storage_roots_rows,
    list_storage_scan_ignores,
    mount_kind_for,
    remove_storage_scan_ignore,
    update_root_permissions,
    update_storage_root,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/storage-roots", tags=["storage"])
AuthenticatedContext = Annotated[AccountRequestContext, Depends(get_authenticated_context)]
AdminContext = Annotated[AccountRequestContext, Depends(get_admin_context)]
_USAGE_INSPECTOR = DefaultRootUsageInspector()


@dataclass(frozen=True)
class StorageManagementConfig:
    """存储根管理与路径探针的可选入口依赖集合，省略时兼容纯只读测试装配。"""

    engine: Engine | None = None
    nav_root: Path | None = None
    job_service: JobService | None = None
    monitoring_request_path: Path | None = None
    probe_adapter: ProbeSystemAdapter | None = None
    probe_timeout_s: float = STORAGE_PROBE_TIMEOUT_S


@dataclass(frozen=True)
class _StorageListContext:
    """向 GET /api/storage-roots 注入请求与已认证身份，同时保持 list_storage_roots(inspector) 直接调用兼容。"""

    request: Request
    account: AccountRequestContext


def _optional_storage_list_context(
    request: Request, account: AuthenticatedContext
) -> _StorageListContext:
    """HTTP 请求经 FastAPI 自动解析上下文；内部 Python 直接调用可省略此参数。"""
    return _StorageListContext(request=request, account=account)


def configure_storage(
    app: FastAPI,
    *,
    inspector: MountInspector,
    engine: Engine | None = None,
    nav_root: Path | None = None,
    job_service: JobService | None = None,
    monitoring_request_path: Path | None = None,
    probe_adapter: ProbeSystemAdapter | None = None,
    probe_timeout_s: float = STORAGE_PROBE_TIMEOUT_S,
) -> None:
    """给应用绑定挂载检查器及可选的动态存储根管理依赖，装配阶段不触发任何 I/O。"""
    if app.middleware_stack is not None or hasattr(app.state, "storage_inspector"):
        raise DefectError()
    validate_mount_inspector(inspector)
    app.state.storage_inspector = inspector
    app.state.storage_management = StorageManagementConfig(
        engine=engine,
        nav_root=nav_root,
        job_service=job_service,
        monitoring_request_path=monitoring_request_path,
        probe_adapter=probe_adapter,
        probe_timeout_s=probe_timeout_s,
    )


def get_storage_inspector(request: Request, account: AuthenticatedContext) -> MountInspector:
    """取得已认证请求可用的挂载检查依赖；未装配返回带诊断 502。"""
    del account
    inspector = getattr(request.app.state, "storage_inspector", None)
    if inspector is None:
        raise ExternalError(
            (
                Diagnostic(
                    level=DiagnosticLevel.ERROR,
                    category=DiagnosticCategory.EXTERNAL,
                    stage="存储查询",
                    source="平台",
                    objects=(),
                    rule="storage.configuration",
                    actual="应用没有装配存储依赖",
                    expected="启动时显式装配挂载检查器",
                    consequence="无法查询存储根状态",
                    next_step="检查服务启动配置并重启",
                ),
            )
        )
    if not isinstance(inspector, MountInspector):
        raise DefectError()
    return inspector


StorageInspector = Annotated[MountInspector, Depends(get_storage_inspector)]


@router.get(
    "",
    response_model=StorageRootsResponse,
    response_model_exclude_unset=True,
    operation_id="list_storage_roots",
)
def list_storage_roots(
    inspector: StorageInspector,
    ctx: Annotated[_StorageListContext | None, Depends(_optional_storage_list_context)] = None,
) -> StorageRootsResponse:
    """现场返回当前账号可见存储根的挂载状态与管理摘要，不泄露 UUID/NFS 原始来源。"""
    statuses = inspector.inspect()
    if ctx is None or not statuses:
        return StorageRootsResponse(
            items=tuple(
                StorageRootResponse(
                    name=item.name,
                    path=str(item.path),
                    writable=item.writable,
                    online=item.online,
                    reason=item.reason,
                    checked_at=item.checked_at,
                )
                for item in statuses
            )
        )

    engine = _optional_engine(ctx.request)
    if engine is None:
        return StorageRootsResponse(
            items=tuple(
                StorageRootResponse(
                    name=item.name,
                    path=str(item.path),
                    writable=item.writable,
                    online=item.online,
                    reason=item.reason,
                    checked_at=item.checked_at,
                )
                for item in statuses
            )
        )

    account_identity = identity(ctx.account)
    account_id = account_identity.account.account_id
    role = account_identity.account.role.value
    with session_scope(engine, read_only=True) as session:
        db_rows = {row.name: row for row in list_storage_roots_rows(session)}
        if not db_rows:
            # 数据库尚未登记动态存储根时保持纯只读 6 字段响应，100% 兼容既有静态装配单测。
            return StorageRootsResponse(
                items=tuple(
                    StorageRootResponse(
                        name=item.name,
                        path=str(item.path),
                        writable=item.writable,
                        online=item.online,
                        reason=item.reason,
                        checked_at=item.checked_at,
                    )
                    for item in statuses
                )
            )
        pending_by_root = {
            mig.storage_root_name: mig for mig in list_pending_path_migrations(session)
        }
        ignore_counts = {
            name: int(count)
            for name, count in session.execute(
                select(StorageScanIgnoreRow.storage_root_name, func.count()).group_by(
                    StorageScanIgnoreRow.storage_root_name
                )
            ).all()
        }
        items: list[StorageRootResponse] = []
        for item in statuses:
            db_row = db_rows.get(item.name)
            eff_perm = effective_permission(
                session, account_id=account_id, root_name=item.name, role=role
            )
            if role != "administrator" and eff_perm is StoragePermission.NONE:
                continue
            pending = pending_by_root.get(item.name)
            items.append(
                StorageRootResponse(
                    name=item.name,
                    path=str(item.path),
                    writable=item.writable,
                    online=item.online,
                    reason=item.reason,
                    checked_at=item.checked_at,
                    usage_kind=(
                        db_row.usage_kind
                        if db_row is not None
                        else StorageRootResponse.model_fields["usage_kind"].default
                    ),
                    mount_point=(
                        None
                        if db_row is None or db_row.mount_point is None
                        else str(db_row.mount_point)
                    ),
                    default_member_permission=(
                        db_row.default_member_permission
                        if db_row is not None
                        else StoragePermission.READ
                    ),
                    effective_permission=eff_perm,
                    mount_kind=(
                        mount_kind_for(db_row.uuid, db_row.nfs_export)
                        if db_row is not None
                        else "local"
                    ),
                    has_pending_path_migration=pending is not None,
                    pending_migration_old_path=None if pending is None else pending.old_path,
                    pending_migration_new_path=None if pending is None else pending.new_path,
                    scan_ignore_count=ignore_counts.get(item.name, 0),
                )
            )
        return StorageRootsResponse(items=tuple(items))


@router.get(
    "/host-mounts",
    response_model=HostMountsResponse,
    operation_id="list_storage_host_mounts",
)
def list_storage_host_mounts(request: Request, context: AdminContext) -> HostMountsResponse:
    """管理员列出宿主机全部外部 ext4/nfs/nfs4 挂载点及已登记存储根关联状态。"""
    inspector = get_storage_inspector(request, context)
    adapter = _probe_adapter(request, inspector)
    mounts = list_host_mounts(
        read_mountinfo=adapter.read_mountinfo,
        device_uuid_map=adapter.device_uuid_map,
        uuid_directory=adapter.uuid_directory,
    )
    engine = _optional_engine(request)
    registered_rows: tuple[DynamicStorageRoot, ...] = ()
    if engine is not None:
        with session_scope(engine, read_only=True) as session:
            registered_rows = list_storage_roots_rows(session)
    else:
        registered_rows = tuple(
            DynamicStorageRoot.from_config(item) for item in inspector.resolved_roots()
        )
    items: list[HostMountResponse] = []
    for mount in mounts:
        bound = tuple(
            row.name
            for row in registered_rows
            if row.mount_point == mount.mount_point or row.path.is_relative_to(mount.mount_point)
        )
        items.append(
            HostMountResponse(
                mount_point=str(mount.mount_point),
                filesystem=mount.filesystem,
                source=mount.source,
                mount_kind=mount.mount_kind,
                uuid=mount.uuid,
                nfs_export=mount.nfs_export,
                read_only=mount.read_only,
                is_autofs_stacked=mount.is_autofs_stacked,
                registered_roots=bound,
            )
        )
    return HostMountsResponse(items=tuple(items))


@router.post(
    "/probe",
    response_model=StorageProbeResponse,
    operation_id="probe_storage_root_path",
)
def probe_storage_root_path(
    body: StorageProbeRequest, request: Request, context: AdminContext
) -> StorageProbeResponse:
    """管理员执行 5 项只读挂载路径检测（带 5 秒超时保护，绝不写磁盘）。"""
    inspector = get_storage_inspector(request, context)
    mgmt = _management_config(request)
    adapter = _probe_adapter(request, inspector)

    raw_path = body.path.strip()
    candidate = Path(raw_path)
    try:
        PlatformConfig.validate_state_dir(candidate)
    except ValueError as error:
        raise StorageInputError(
            invalid_field("path", "不含 NUL 或 .. 的绝对目录路径").diagnostics
        ) from error

    engine = _optional_engine(request)
    if engine is not None:
        with session_scope(engine, read_only=True) as session:
            existing_roots = tuple(row.to_config() for row in list_storage_roots_rows(session))
    else:
        existing_roots = inspector.resolved_roots()

    result = probe_storage_path(
        candidate,
        writable=body.writable,
        existing_roots=existing_roots,
        adapter=adapter,
        nav_root=mgmt.nav_root,
        exclude_root_name=body.exclude_root_name,
        timeout_s=mgmt.probe_timeout_s,
    )
    return StorageProbeResponse(
        path=str(result.path),
        normalized_path=result.normalized_path,
        checks=tuple(
            ProbeCheckItemResponse(
                key=item.key,
                label=item.label,
                status=item.status,
                message=item.message,
                hint=item.hint,
            )
            for item in result.checks
        ),
        overall_status=result.overall_status,
        mount_kind=result.mount_kind,
        mount_point=None if result.mount_point is None else str(result.mount_point),
        uuid=result.uuid,
        nfs_export=result.nfs_export,
        is_subdirectory=result.is_subdirectory,
        is_autofs_stacked=result.is_autofs_stacked,
        is_read_only_mount=result.is_read_only_mount,
        requires_local_dir_ack=result.requires_local_dir_ack,
        can_submit=result.can_submit,
    )


@router.post(
    "",
    response_model=StorageRootMutationResponse,
    status_code=201,
    operation_id="create_storage_root",
)
def create_storage_root_endpoint(
    body: CreateStorageRootRequest, request: Request, context: AdminContext
) -> StorageRootMutationResponse:
    """管理员新增动态存储根、初始化成员权限、记录审计日志并自动触发一次重扫。"""
    engine = _require_engine(request)
    mgmt = _management_config(request)
    if body.uuid is None and body.nfs_export is None and body.acknowledge_local_dir is False:
        raise StorageInputError(
            invalid_field(
                "acknowledge_local_dir", "登记系统盘本地目录必须勾选风险知情确认"
            ).diagnostics
        )
    member_perms = (
        None
        if body.member_permissions is None
        else _parse_account_permission_map(body.member_permissions)
    )
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=True)
        actor = ActorRef(actor_row.account_id, actor_row.display_name)
        created = create_storage_root(
            session,
            CreateStorageRootInput(
                name=body.name,
                path=body.path,
                mount_point=body.mount_point,
                uuid=body.uuid,
                nfs_export=body.nfs_export,
                writable=body.writable,
                usage_kind=body.usage_kind,
                default_member_permission=body.default_member_permission,
                member_permissions=member_perms,
            ),
            actor=actor,
            audit=context.audit,
            now=context.now,
            nav_root=mgmt.nav_root,
        )
    rescan_job_id = _trigger_post_mutation_hooks(
        request,
        context,
        trigger_rescan=created.usage_kind is not StorageUsageKind.MODEL_WEIGHTS,
    )
    return StorageRootMutationResponse(
        root=_build_admin_root_response(request, context, created, pending=None, ignore_count=0),
        rescan_job_id=rescan_job_id,
        downgraded_member_count=0,
        pending_migration=None,
    )


@router.get(
    "/{name}/impact",
    response_model=StorageRootImpactResponse,
    operation_id="get_storage_root_impact",
)
def get_storage_root_impact(
    name: str, request: Request, context: AdminContext
) -> StorageRootImpactResponse:
    """管理员获取编辑或解绑指定存储根前的实时影响评估与挂载指纹。"""
    engine = _require_engine(request)
    with session_scope(engine, read_only=True) as session:
        authorize(session, identity(context), context.now, admin=True)
        impact = assess_storage_root_impact(session, name, usage_inspector=_USAGE_INSPECTOR)
    return StorageRootImpactResponse(
        root_name=impact.root_name,
        path=impact.path,
        mount_point=impact.mount_point,
        mount_kind=impact.mount_kind,
        uuid=impact.uuid,
        nfs_export=impact.nfs_export,
        writable=impact.writable,
        usage_kind=impact.usage_kind,
        default_member_permission=impact.default_member_permission,
        active_jobs=tuple(
            ActiveRootJobResponse(
                job_id=str(item.job_id), job_type=item.job_type, status=item.status
            )
            for item in impact.active_jobs
        ),
        affected_dataset_ids=impact.affected_dataset_ids,
        affected_dataset_count=impact.affected_dataset_count,
        model_architectures=tuple(
            ModelArchitectureRefResponse(
                arch_id=item.arch_id, slug=item.slug, name=item.name, status=item.status
            )
            for item in impact.model_references.architectures
        ),
        model_weights=tuple(
            ModelWeightRefResponse(
                weight_id=item.weight_id,
                arch_id=item.arch_id,
                name=item.name,
                status=item.status,
            )
            for item in impact.model_references.weights
        ),
        write_member_count=impact.write_member_count,
        scan_ignore_count=impact.scan_ignore_count,
        pending_migration=(
            None
            if impact.pending_migration is None
            else _migration_response(impact.pending_migration)
        ),
        can_delete=impact.can_delete,
        delete_block_reasons=impact.delete_block_reasons,
    )


@router.patch(
    "/{name}",
    response_model=StorageRootMutationResponse,
    operation_id="update_storage_root",
)
def update_storage_root_endpoint(
    name: str, body: UpdateStorageRootRequest, request: Request, context: AdminContext
) -> StorageRootMutationResponse:
    """管理员更新动态存储根配置（高危操作强校验根名、自动降权、记录路径迁移并触发重扫）。"""
    engine = _require_engine(request)
    mgmt = _management_config(request)
    fields = body.model_fields_set
    if "path" in fields and body.path is None:
        raise StorageInputError(invalid_field("path", "非空绝对路径").diagnostics)
    if "writable" in fields and body.writable is None:
        raise StorageInputError(invalid_field("writable", "布尔值").diagnostics)
    if "usage_kind" in fields and body.usage_kind is None:
        raise StorageInputError(invalid_field("usage_kind", "合法用途枚举").diagnostics)
    if "default_member_permission" in fields and body.default_member_permission is None:
        raise StorageInputError(
            invalid_field("default_member_permission", "合法默认权限枚举").diagnostics
        )

    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=True)
        actor = ActorRef(actor_row.account_id, actor_row.display_name)
        current = get_storage_root_row(session, name)
        next_uuid = body.uuid if "uuid" in fields else current.uuid
        next_nfs = body.nfs_export if "nfs_export" in fields else current.nfs_export
        if next_uuid is None and next_nfs is None and body.acknowledge_local_dir is False:
            raise StorageInputError(
                invalid_field(
                    "acknowledge_local_dir", "登记系统盘本地目录必须勾选风险知情确认"
                ).diagnostics
            )
        prev_usage = current.usage_kind
        result = update_storage_root(
            session,
            name,
            UpdateStorageRootInput(
                path=body.path if "path" in fields and body.path is not None else UNSET,
                mount_point=body.mount_point if "mount_point" in fields else UNSET,
                uuid=body.uuid if "uuid" in fields else UNSET,
                nfs_export=body.nfs_export if "nfs_export" in fields else UNSET,
                writable=(
                    body.writable if "writable" in fields and body.writable is not None else UNSET
                ),
                usage_kind=(
                    body.usage_kind
                    if "usage_kind" in fields and body.usage_kind is not None
                    else UNSET
                ),
                default_member_permission=(
                    body.default_member_permission
                    if "default_member_permission" in fields
                    and body.default_member_permission is not None
                    else UNSET
                ),
                confirm_root_name=body.confirm_root_name,
            ),
            actor=actor,
            audit=context.audit,
            now=context.now,
            nav_root=mgmt.nav_root,
            usage_inspector=_USAGE_INSPECTOR,
        )
        ignore_count = int(
            session.scalar(
                select(func.count())
                .select_from(StorageScanIgnoreRow)
                .where(StorageScanIgnoreRow.storage_root_name == name)
            )
            or 0
        )
        pending = next(iter(list_pending_path_migrations(session, root_name=name)), None)
    rescan_job_id = _trigger_post_mutation_hooks(
        request,
        context,
        trigger_rescan=not (
            prev_usage == StorageUsageKind.MODEL_WEIGHTS.value
            and result.root.usage_kind is StorageUsageKind.MODEL_WEIGHTS
        ),
    )
    return StorageRootMutationResponse(
        root=_build_admin_root_response(
            request, context, result.root, pending=pending, ignore_count=ignore_count
        ),
        rescan_job_id=rescan_job_id,
        downgraded_member_count=result.downgraded_member_count,
        pending_migration=None if pending is None else _migration_response(pending),
    )


@router.delete(
    "/{name}",
    response_model=DeleteStorageRootResponse,
    operation_id="delete_storage_root",
)
def delete_storage_root_endpoint(
    name: str,
    request: Request,
    context: AdminContext,
    confirm_name: Annotated[str | None, Query()] = None,
) -> DeleteStorageRootResponse:
    """管理员解绑动态存储根（绝不删除磁盘真实文件），强校验 confirm_name 并触发重扫。"""
    engine = _require_engine(request)
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=True)
        actor = ActorRef(actor_row.account_id, actor_row.display_name)
        deleted = delete_storage_root(
            session,
            name,
            confirm_root_name=confirm_name,
            actor=actor,
            audit=context.audit,
            now=context.now,
            usage_inspector=_USAGE_INSPECTOR,
        )
    rescan_job_id = _trigger_post_mutation_hooks(
        request,
        context,
        trigger_rescan=deleted.deleted.usage_kind is not StorageUsageKind.MODEL_WEIGHTS,
    )
    return DeleteStorageRootResponse(
        deleted_name=deleted.deleted.name,
        affected_dataset_count=deleted.affected_dataset_count,
        rescan_job_id=rescan_job_id,
    )


@router.get(
    "/{name}/permissions",
    response_model=RootPermissionsResponse,
    operation_id="get_storage_root_permissions",
)
def get_storage_root_permissions(
    name: str, request: Request, context: AdminContext
) -> RootPermissionsResponse:
    """管理员按存储根视角读取全部账号的访问权限配置。"""
    engine = _require_engine(request)
    with session_scope(engine, read_only=True) as session:
        authorize(session, identity(context), context.now, admin=True)
        root = get_storage_root_row(session, name)
        items = list_root_permissions(session, name)
    return _root_permissions_response(root, items)


@router.put(
    "/{name}/permissions",
    response_model=RootPermissionsResponse,
    operation_id="update_storage_root_permissions",
)
def put_storage_root_permissions(
    name: str, body: UpdateRootPermissionsRequest, request: Request, context: AdminContext
) -> RootPermissionsResponse:
    """管理员按存储根批量更新成员访问权限，并写入操作审计日志。"""
    engine = _require_engine(request)
    parsed = _parse_account_permission_map(body.permissions)
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=True)
        actor = ActorRef(actor_row.account_id, actor_row.display_name)
        root = get_storage_root_row(session, name)
        items = update_root_permissions(
            session,
            name,
            parsed,
            actor=actor,
            audit=context.audit,
            now=context.now,
        )
    return _root_permissions_response(root, items)


@router.get(
    "/{name}/scan-ignores",
    response_model=ScanIgnoresResponse,
    operation_id="list_storage_root_scan_ignores",
)
def get_storage_root_scan_ignores(
    name: str, request: Request, context: AdminContext
) -> ScanIgnoresResponse:
    """管理员读取指定存储根的动态扫描忽略相对路径列表。"""
    engine = _require_engine(request)
    with session_scope(engine, read_only=True) as session:
        authorize(session, identity(context), context.now, admin=True)
        items = list_storage_scan_ignores(session, name)
    return ScanIgnoresResponse(
        storage_root_name=name,
        items=tuple(
            ScanIgnoreEntryResponse(
                ignore_id=item.ignore_id,
                storage_root_name=item.storage_root_name,
                rel_path=item.rel_path,
                created_at=item.created_at,
                created_by_account_id=(
                    None if item.created_by_account_id is None else str(item.created_by_account_id)
                ),
            )
            for item in items
        ),
    )


@router.post(
    "/{name}/scan-ignores",
    response_model=ScanIgnoreEntryResponse,
    status_code=201,
    operation_id="add_storage_root_scan_ignore",
)
def add_storage_root_scan_ignore(
    name: str, body: CreateScanIgnoreRequest, request: Request, context: AdminContext
) -> ScanIgnoreEntryResponse:
    """管理员新增一条存储根动态扫描忽略路径并写审计日志。"""
    engine = _require_engine(request)
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=True)
        actor = ActorRef(actor_row.account_id, actor_row.display_name)
        item = add_storage_scan_ignore(
            session,
            name,
            body.rel_path,
            actor=actor,
            audit=context.audit,
            now=context.now,
        )
    return ScanIgnoreEntryResponse(
        ignore_id=item.ignore_id,
        storage_root_name=item.storage_root_name,
        rel_path=item.rel_path,
        created_at=item.created_at,
        created_by_account_id=(
            None if item.created_by_account_id is None else str(item.created_by_account_id)
        ),
    )


@router.delete(
    "/{name}/scan-ignores/{ignore_id}",
    response_class=Response,
    status_code=204,
    operation_id="delete_storage_root_scan_ignore",
)
def delete_storage_root_scan_ignore(
    name: str, ignore_id: int, request: Request, context: AdminContext
) -> Response:
    """管理员删除指定存储根的一条扫描忽略项并写审计日志。"""
    if ignore_id < 1 or ignore_id > MAX_SQLITE_INTEGER:
        raise StorageInputError(invalid_field("ignore_id", "正整数扫描忽略编号").diagnostics)
    engine = _require_engine(request)
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=True)
        actor = ActorRef(actor_row.account_id, actor_row.display_name)
        remove_storage_scan_ignore(
            session,
            name,
            ignore_id,
            actor=actor,
            audit=context.audit,
            now=context.now,
        )
    return Response(status_code=204)


@router.post(
    "/{name}/path-migration/dismiss",
    response_model=PendingPathMigrationResponse,
    operation_id="dismiss_storage_root_path_migration",
)
def dismiss_storage_root_migration(
    name: str, request: Request, context: AdminContext
) -> PendingPathMigrationResponse:
    """管理员关闭指定存储根的待处理路径迁移提醒并写审计日志。"""
    engine = _require_engine(request)
    with session_scope(engine) as session:
        actor_row = authorize(session, identity(context), context.now, admin=True)
        actor = ActorRef(actor_row.account_id, actor_row.display_name)
        dismissed = dismiss_storage_root_path_migration(
            session,
            name,
            actor=actor,
            audit=context.audit,
            now=context.now,
        )
    return _migration_response(dismissed)


def _management_config(request: Request) -> StorageManagementConfig:
    """读取可选管理配置；旧式仅装配 inspector 的应用回退空配置。"""
    raw = getattr(request.app.state, "storage_management", None)
    return raw if isinstance(raw, StorageManagementConfig) else StorageManagementConfig()


def _optional_engine(request: Request) -> Engine | None:
    """优先使用 configure_storage 显式绑定的引擎，其次复用 app.state.database_engine。"""
    mgmt = _management_config(request)
    if mgmt.engine is not None:
        return mgmt.engine
    engine = getattr(request.app.state, "database_engine", None)
    return engine if isinstance(engine, Engine) else None


def _require_engine(request: Request) -> Engine:
    """管理与权限写操作必须绑定受管 SQLite 数据库，缺失时返回 502。"""
    engine = _optional_engine(request)
    if engine is None:
        raise ExternalError(
            (
                Diagnostic(
                    level=DiagnosticLevel.ERROR,
                    category=DiagnosticCategory.EXTERNAL,
                    stage="存储根管理",
                    source="平台",
                    objects=(),
                    rule="storage.database_unavailable",
                    actual="应用未启用数据库，无法执行存储根管理操作",
                    expected="装配受管 SQLite 数据库引擎",
                    consequence="本次管理请求未执行",
                    next_step="检查服务启动数据库配置后重试",
                ),
            )
        )
    return engine


def _probe_adapter(request: Request, inspector: MountInspector) -> ProbeSystemAdapter:
    """构造路径探针与宿主机挂载列表共用的系统读取适配器。"""
    mgmt = _management_config(request)
    if mgmt.probe_adapter is not None:
        return mgmt.probe_adapter
    owner = getattr(inspector.resolve_uuid_device, "__self__", None)
    uuid_dir = (
        owner.uuid_directory if isinstance(owner, LinuxMountSource) else DEFAULT_UUID_DIRECTORY
    )
    return ProbeSystemAdapter(read_mountinfo=inspector.read_mountinfo, uuid_directory=uuid_dir)


def _parse_account_permission_map(
    raw: dict[str, StoragePermission],
) -> dict[int, StoragePermission]:
    """将 HTTP JSON 的字符串账号编号映射严格转换为 SQLite 正整数编号字典。"""
    result: dict[int, StoragePermission] = {}
    for key, perm in raw.items():
        if (
            len(key) > 19
            or not key.isascii()
            or not key.isdecimal()
            or str(int(key)) != key
            or not 1 <= int(key) <= MAX_SQLITE_INTEGER
        ):
            raise StorageInputError(
                invalid_field(
                    "permissions", "键必须为 1 至 2^63-1 的规范十进制账号编号"
                ).diagnostics
            )
        result[int(key)] = perm
    return result


def _trigger_post_mutation_hooks(
    request: Request,
    context: AdminContext,
    *,
    trigger_rescan: bool = True,
) -> str | None:
    """存储根变更生效后唤醒资源监控采集；涉及数据集/混合用途根时自动提交一次 dataset_rescan。"""
    mgmt = _management_config(request)
    req_path = mgmt.monitoring_request_path
    if req_path is None:
        paths = getattr(request.app.state, "job_paths", None)
        if isinstance(paths, StatePaths):
            req_path = paths.monitoring_resource_request
    if req_path is not None:
        _touch_monitoring_request(req_path)

    if not trigger_rescan:
        return None
    job_service = mgmt.job_service
    if job_service is None:
        candidate = getattr(request.app.state, "job_service", None)
        if isinstance(candidate, JobService):
            job_service = candidate
    if job_service is None or job_service.registry.lookup(RESCAN_TYPE) is None:
        return None
    record = job_service.submit(
        JobRequest(identity(context), context.now, context.audit), RESCAN_TYPE, {}
    )
    return str(record.job_id)


def _touch_monitoring_request(path: Path) -> None:
    """以不跟随软链接方式更新按需资源监控戳文件；失败降级记录调试日志。"""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.utime(fd, None)
        finally:
            os.close(fd)
    except OSError:
        logger.debug("存储根变更后更新监控唤醒戳失败 path=%s", path, exc_info=True)


def _build_admin_root_response(
    request: Request,
    context: AdminContext,
    root: DynamicStorageRoot,
    *,
    pending: StorageRootPathMigration | None,
    ignore_count: int,
) -> StorageRootResponse:
    """在新增或更新提交后组合最新挂载状态摘要，不暴露原始 uuid/nfs_export。"""
    inspector = getattr(request.app.state, "storage_inspector", None)
    observed = None
    if isinstance(inspector, MountInspector):
        try:
            observed = next((item for item in inspector.inspect() if item.name == root.name), None)
        except ExternalError:
            observed = None
    eff_perm = StoragePermission.READ_WRITE if root.writable else StoragePermission.READ
    return StorageRootResponse(
        name=root.name,
        path=posixpath.normpath(str(root.path)),
        writable=root.writable,
        online=observed.online if observed is not None else False,
        reason=observed.reason if observed is not None else OfflineReason.NOT_MOUNTED,
        checked_at=observed.checked_at if observed is not None else context.now,
        usage_kind=root.usage_kind,
        mount_point=None if root.mount_point is None else str(root.mount_point),
        default_member_permission=root.default_member_permission,
        effective_permission=eff_perm,
        mount_kind=mount_kind_for(root.uuid, root.nfs_export),
        has_pending_path_migration=pending is not None,
        pending_migration_old_path=None if pending is None else pending.old_path,
        pending_migration_new_path=None if pending is None else pending.new_path,
        scan_ignore_count=ignore_count,
    )


def _root_permissions_response(
    root: DynamicStorageRoot, items: tuple[RootPermissionItem, ...]
) -> RootPermissionsResponse:
    """将领域层按存储根权限条目转换为 HTTP 响应。"""
    return RootPermissionsResponse(
        storage_root_name=root.name,
        writable=root.writable,
        default_member_permission=root.default_member_permission,
        items=tuple(
            RootPermissionEntryResponse(
                account_id=str(item.account_id),
                login_name=item.login_name,
                display_name=item.display_name,
                role=item.role,
                status=item.status,
                permission=item.permission,
                explicit_permission=item.explicit_permission,
                updated_at=item.updated_at,
                updated_by_account_id=(
                    None if item.updated_by_account_id is None else str(item.updated_by_account_id)
                ),
            )
            for item in items
        ),
    )


def _migration_response(migration: StorageRootPathMigration) -> PendingPathMigrationResponse:
    """将路径迁移领域快照转换为 HTTP 响应。"""
    return PendingPathMigrationResponse(
        migration_id=migration.migration_id,
        storage_root_name=migration.storage_root_name,
        old_path=migration.old_path,
        new_path=migration.new_path,
        status=migration.status,
        created_at=migration.created_at,
        resolved_at=migration.resolved_at,
    )

"""动态存储根管理与成员权限配置的纯数据库领域服务（Platform v2 F3）。

本模块严格停留在 rdp.storage_access 纯数据库层：
- 不导入 rdp.infra.storage、rdp.infra.fs_readonly、rdp.jobs、rdp.models 或 Web 框架；
- 活跃作业占用、受影响数据集与模型架构/权重引用检查通过 RootUsageInspector 协议注入；
- 全部写操作共享调用方写事务，并在同事务内同步写入操作审计日志（append_operation）。
"""

import posixpath
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from typing import ClassVar, Final, Literal, Protocol

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from rdp.accounts.errors import AccountNotFoundError
from rdp.accounts.models import AccountRow
from rdp.audit.records import append_operation
from rdp.audit.types import (
    AuditContext,
    AuditValues,
    ObjectRef,
    OperationDetails,
    OperationEvent,
    OperationResult,
    OperationType,
)
from rdp.infra.actors import ActorRef
from rdp.infra.config import PlatformConfig, StorageRootConfig
from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import (
    ConflictError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    InputError,
)
from rdp.infra.ids import JOB_TYPE_KEY_PATTERN
from rdp.infra.timeutil import ensure_utc
from rdp.storage_access.acl import (
    downgrade_write_permissions_on_readonly,
    initialize_permissions_for_new_account,
    initialize_permissions_for_new_root,
    set_account_permissions,
    set_root_permissions,
)
from rdp.storage_access.exclusion import (
    StorageRootPathMigration,
    StorageScanIgnore,
    add_scan_ignore,
    dismiss_path_migration,
    get_pending_path_migration,
    list_scan_ignores,
    record_path_migration,
    remove_scan_ignore,
)
from rdp.storage_access.models import (
    DynamicStorageRoot,
    StoragePermission,
    StorageRootPermissionRow,
    StorageRootRow,
    StorageScanIgnoreRow,
    StorageUsageKind,
)

_ROOT_NAME_RE = re.compile(f"^{JOB_TYPE_KEY_PATTERN}$")


class StorageRootNotFoundError(InputError):
    """目标存储根或关联配置项不存在，由统一边界映射为 404。"""

    http_status: ClassVar[HTTPStatus] = HTTPStatus.NOT_FOUND


class StorageInputError(InputError):
    """存储根管理或权限配置输入不满足业务契约，由统一边界映射为 422。"""

    http_status: ClassVar[HTTPStatus] = HTTPStatus.UNPROCESSABLE_ENTITY


class _UnsetType:
    """区分更新输入中“字段未传”与“显式传 None”的不可变哨兵类型。"""


UNSET: Final[_UnsetType] = _UnsetType()


@dataclass(frozen=True)
class ActiveRootJob:
    """正在占用指定存储根的活跃作业摘要。"""

    job_id: int
    job_type: str
    status: str


@dataclass(frozen=True)
class ModelArchitectureRef:
    """引用指定存储根的模型架构摘要。"""

    arch_id: int
    slug: str
    name: str
    status: str


@dataclass(frozen=True)
class ModelWeightRef:
    """引用指定存储根的模型权重摘要（独立模型 arch_id 为 None）。"""

    weight_id: int
    arch_id: int | None
    name: str
    status: str


@dataclass(frozen=True)
class ModelRootReferences:
    """引用指定存储根的模型架构与模型权重清单。"""

    architectures: tuple[ModelArchitectureRef, ...] = ()
    weights: tuple[ModelWeightRef, ...] = ()

    @property
    def total_count(self) -> int:
        """返回引用该存储根的模型架构与权重总数量。"""
        return len(self.architectures) + len(self.weights)


class RootUsageInspector(Protocol):
    """注入给纯 DB 存储根服务的上层引用与活跃作业检查回调协议。"""

    def active_jobs_using_root(
        self, session: Session, root_name: str, *, root_path: str | None = None
    ) -> tuple[ActiveRootJob, ...]:
        """查询当前排队、运行或取消中且占用该存储根的作业清单。"""
        ...

    def affected_datasets_by_root(
        self, session: Session, root_name: str, *, root_path: str | None = None
    ) -> tuple[str, ...]:
        """查询受该存储根影响的永久数据集编号列表（升序去重）。"""
        ...

    def model_references_by_root(self, session: Session, root_name: str) -> ModelRootReferences:
        """查询引用该存储根的模型架构与模型权重清单。"""
        ...


@dataclass(frozen=True)
class StorageRootImpact:
    """编辑或删除存储根前的实时影响评估快照。"""

    root_name: str
    path: str
    mount_point: str | None
    mount_kind: Literal["ext4", "nfs", "local"]
    uuid: str | None
    nfs_export: str | None
    writable: bool
    usage_kind: StorageUsageKind
    default_member_permission: StoragePermission
    active_jobs: tuple[ActiveRootJob, ...]
    affected_dataset_ids: tuple[str, ...]
    affected_dataset_count: int
    model_references: ModelRootReferences
    write_member_count: int
    scan_ignore_count: int
    pending_migration: StorageRootPathMigration | None
    can_delete: bool
    delete_block_reasons: tuple[str, ...]


@dataclass(frozen=True)
class CreateStorageRootInput:
    """新增存储根的领域输入契约。"""

    name: str
    path: str
    mount_point: str | None = None
    uuid: str | None = None
    nfs_export: str | None = None
    writable: bool = False
    usage_kind: StorageUsageKind = StorageUsageKind.DATASET
    default_member_permission: StoragePermission = StoragePermission.READ
    member_permissions: Mapping[int, StoragePermission] | None = None


@dataclass(frozen=True)
class UpdateStorageRootInput:
    """编辑存储根的领域输入契约；未提供字段保留 UNSET。"""

    path: str | _UnsetType = UNSET
    mount_point: str | None | _UnsetType = UNSET
    uuid: str | None | _UnsetType = UNSET
    nfs_export: str | None | _UnsetType = UNSET
    writable: bool | _UnsetType = UNSET
    usage_kind: StorageUsageKind | _UnsetType = UNSET
    default_member_permission: StoragePermission | _UnsetType = UNSET
    confirm_root_name: str | None = None


@dataclass(frozen=True)
class UpdateStorageRootResult:
    """编辑存储根后的提交快照及联动统计。"""

    root: DynamicStorageRoot
    downgraded_member_count: int
    path_migration: StorageRootPathMigration | None


@dataclass(frozen=True)
class DeleteStorageRootResult:
    """解绑存储根后的提交快照（仅解绑登记，绝不删除磁盘文件）。"""

    deleted: DynamicStorageRoot
    affected_dataset_count: int


@dataclass(frozen=True)
class RootPermissionItem:
    """按存储根视角展示的单个账号权限条目。"""

    account_id: int
    login_name: str
    display_name: str
    role: str
    status: str
    permission: StoragePermission
    explicit_permission: StoragePermission | None
    updated_at: datetime | None
    updated_by_account_id: int | None


@dataclass(frozen=True)
class AccountPermissionItem:
    """按账号视角展示的单个存储根权限条目。"""

    storage_root_name: str
    path: str
    writable: bool
    usage_kind: StorageUsageKind
    default_member_permission: StoragePermission
    permission: StoragePermission
    explicit_permission: StoragePermission | None
    updated_at: datetime | None
    updated_by_account_id: int | None


def mount_kind_for(uuid: str | None, nfs_export: str | None) -> Literal["ext4", "nfs", "local"]:
    """根据挂载身份字段推导前端和审计共用的挂载类型摘要。"""
    if uuid is not None:
        return "ext4"
    if nfs_export is not None:
        return "nfs"
    return "local"


def list_storage_roots_rows(session: Session) -> tuple[DynamicStorageRoot, ...]:
    """按稳定名称升序列出数据库中全部已登记动态存储根。"""
    rows = session.scalars(select(StorageRootRow).order_by(StorageRootRow.name))
    return tuple(DynamicStorageRoot.from_row(row) for row in rows)


def get_storage_root_row(session: Session, root_name: str) -> DynamicStorageRoot:
    """按稳定名读取单个动态存储根；不存在报 404 StorageRootNotFoundError。"""
    row = session.get(StorageRootRow, root_name)
    if row is None:
        raise _not_found("storage_root_name", root_name, "指定的存储根不存在")
    return DynamicStorageRoot.from_row(row)


def assess_storage_root_impact(
    session: Session,
    root_name: str,
    *,
    usage_inspector: RootUsageInspector | None = None,
) -> StorageRootImpact:
    """只读评估编辑或解绑指定存储根前的影响范围与阻断原因。"""
    root = get_storage_root_row(session, root_name)
    path_str = str(root.path)
    active_jobs = (
        usage_inspector.active_jobs_using_root(session, root_name, root_path=path_str)
        if usage_inspector is not None
        else ()
    )
    affected_datasets = (
        usage_inspector.affected_datasets_by_root(session, root_name, root_path=path_str)
        if usage_inspector is not None
        else ()
    )
    model_refs = (
        usage_inspector.model_references_by_root(session, root_name)
        if usage_inspector is not None
        else ModelRootReferences()
    )
    write_members = _count_write_members(session, root)
    ignore_count = int(
        session.scalar(
            select(func.count())
            .select_from(StorageScanIgnoreRow)
            .where(StorageScanIgnoreRow.storage_root_name == root_name)
        )
        or 0
    )
    pending = get_pending_path_migration(session, root_name=root_name)

    block_reasons: list[str] = []
    if active_jobs:
        job_labels = "、".join(
            f"#{item.job_id}（{item.job_type}/{item.status}）" for item in active_jobs
        )
        block_reasons.append(f"存在 {len(active_jobs)} 个活跃作业正在占用该存储根：{job_labels}")
    if model_refs.total_count > 0:
        block_reasons.append(
            f"存在 {len(model_refs.architectures)} 个模型架构与 {len(model_refs.weights)} 个模型权重引用该存储根"
        )

    return StorageRootImpact(
        root_name=root.name,
        path=path_str,
        mount_point=None if root.mount_point is None else str(root.mount_point),
        mount_kind=mount_kind_for(root.uuid, root.nfs_export),
        uuid=root.uuid,
        nfs_export=root.nfs_export,
        writable=root.writable,
        usage_kind=root.usage_kind,
        default_member_permission=root.default_member_permission,
        active_jobs=active_jobs,
        affected_dataset_ids=affected_datasets,
        affected_dataset_count=len(affected_datasets),
        model_references=model_refs,
        write_member_count=write_members,
        scan_ignore_count=ignore_count,
        pending_migration=pending,
        can_delete=not block_reasons,
        delete_block_reasons=tuple(block_reasons),
    )


def create_storage_root(
    session: Session,
    data: CreateStorageRootInput,
    *,
    actor: ActorRef,
    audit: AuditContext,
    now: datetime,
    nav_root: Path | None = None,
) -> DynamicStorageRoot:
    """在当前写事务内新增动态存储根、初始化既有成员权限并同步写入操作审计日志。"""
    utc_now = _utc_moment(now)
    name = _validate_root_name(data.name)
    norm_path = _normalize_abs_path(data.path, "path")
    norm_mount = _resolve_mount_point_for_create(
        norm_path, data.mount_point, uuid=data.uuid, nfs_export=data.nfs_export
    )
    _validate_root_config_shape(
        name=name,
        path=norm_path,
        mount_point=norm_mount,
        uuid=data.uuid,
        nfs_export=data.nfs_export,
        writable=data.writable,
    )
    if not data.writable and data.default_member_permission is StoragePermission.READ_WRITE:
        raise _input_error(
            "default_member_permission", "只读存储根的默认成员权限不能设为 read_write"
        )
    _check_nav_root_overlap(norm_path, nav_root)

    if session.get(StorageRootRow, name) is not None:
        raise _conflict(
            stage="新增存储根",
            key="storage_root_name",
            value=name,
            rule="storage_root.duplicate_name",
            actual=f"存储根名称「{name}」已存在",
            expected="尚未使用的唯一存储根名称",
            next_step="请更换存储根名称或直接编辑已有存储根",
        )

    existing_rows = tuple(session.scalars(select(StorageRootRow).order_by(StorageRootRow.name)))
    _check_path_and_sibling_conflicts(
        norm_path,
        norm_mount,
        uuid=data.uuid,
        nfs_export=data.nfs_export,
        existing_rows=existing_rows,
        exclude_name=None,
    )

    row = StorageRootRow(
        name=name,
        path=str(norm_path),
        mount_point=None if norm_mount is None else str(norm_mount),
        uuid=data.uuid,
        nfs_export=data.nfs_export,
        writable=data.writable,
        usage_kind=data.usage_kind.value,
        default_member_permission=data.default_member_permission.value,
        created_at=utc_now,
        updated_at=utc_now,
    )
    session.add(row)
    session.flush()

    initialize_permissions_for_new_root(
        session, root_name=name, now=utc_now, updated_by_account_id=actor.account_id
    )
    override_count = 0
    if data.member_permissions:
        _validate_member_permission_targets(
            session, data.member_permissions, writable=data.writable
        )
        override_count = set_root_permissions(
            session,
            root_name=name,
            permissions=data.member_permissions,
            updated_by_account_id=actor.account_id,
            now=utc_now,
        )

    created = DynamicStorageRoot.from_row(row)
    summary = (
        f"默认 {data.default_member_permission.value}，自定义 {override_count} 个成员"
        if override_count > 0
        else f"默认 {data.default_member_permission.value}"
    )
    append_operation(
        session,
        OperationEvent(
            occurred_at=utc_now,
            actor=actor,
            operation=OperationType.CREATE_STORAGE_ROOT,
            target=ObjectRef("storage_root", created.name, _clip(created.name, 64)),
            result=OperationResult.SUCCESS,
            failure_category=None,
            context=audit,
            details=OperationDetails(
                before=AuditValues(),
                after=AuditValues(
                    storage_root_name=created.name,
                    storage_path=_clip(str(created.path), 512),
                    storage_writable=created.writable,
                    storage_usage_kind=created.usage_kind.value,
                    storage_mount_kind=mount_kind_for(created.uuid, created.nfs_export),
                    affected_count=override_count,
                    permission_summary=_clip(summary, 256),
                ),
            ),
        ),
    )
    return created


def update_storage_root(
    session: Session,
    root_name: str,
    data: UpdateStorageRootInput,
    *,
    actor: ActorRef,
    audit: AuditContext,
    now: datetime,
    nav_root: Path | None = None,
    usage_inspector: RootUsageInspector | None = None,
) -> UpdateStorageRootResult:
    """在当前写事务内更新动态存储根配置，强制执行高危确认、作业/模型阻断、降权与迁移联动。"""
    utc_now = _utc_moment(now)
    row = session.get(StorageRootRow, root_name)
    if row is None:
        raise _not_found("storage_root_name", root_name, "指定的存储根不存在")
    before = DynamicStorageRoot.from_row(row)

    new_path = (
        before.path if isinstance(data.path, _UnsetType) else _normalize_abs_path(data.path, "path")
    )
    new_uuid = before.uuid if isinstance(data.uuid, _UnsetType) else data.uuid
    new_nfs = before.nfs_export if isinstance(data.nfs_export, _UnsetType) else data.nfs_export
    new_writable = before.writable if isinstance(data.writable, _UnsetType) else data.writable
    new_usage = before.usage_kind if isinstance(data.usage_kind, _UnsetType) else data.usage_kind

    if isinstance(data.default_member_permission, _UnsetType):
        # 可写切只读且未显式指定默认权限时，自动将默认 read_write 收敛为 read 以满足库约束。
        if not new_writable and before.default_member_permission is StoragePermission.READ_WRITE:
            new_default_perm = StoragePermission.READ
        else:
            new_default_perm = before.default_member_permission
    else:
        new_default_perm = data.default_member_permission

    if not new_writable and new_default_perm is StoragePermission.READ_WRITE:
        raise _input_error(
            "default_member_permission", "只读存储根的默认成员权限不能设为 read_write"
        )

    new_mount = _resolve_mount_point_for_update(
        before=before,
        new_path=new_path,
        raw_mount=data.mount_point,
        new_uuid=new_uuid,
        new_nfs=new_nfs,
    )
    _validate_root_config_shape(
        name=root_name,
        path=new_path,
        mount_point=new_mount,
        uuid=new_uuid,
        nfs_export=new_nfs,
        writable=new_writable,
    )

    path_changed = new_path != before.path
    usage_changed = new_usage is not before.usage_kind
    writable_to_ro = before.writable and not new_writable
    ro_to_writable = not before.writable and new_writable

    if path_changed:
        _check_nav_root_overlap(new_path, nav_root)

    existing_rows = tuple(session.scalars(select(StorageRootRow).order_by(StorageRootRow.name)))
    _check_path_and_sibling_conflicts(
        new_path,
        new_mount,
        uuid=new_uuid,
        nfs_export=new_nfs,
        existing_rows=existing_rows,
        exclude_name=root_name,
    )

    # 高危变更（改路径、只读改可写、变更用途）强制要求输入存储根名称二次确认。
    if (path_changed or ro_to_writable or usage_changed) and data.confirm_root_name != root_name:
        raise _input_error(
            "confirm_root_name",
            f"高危变更（修改路径、开启可写或变更用途）必须输入存储根名称「{root_name}」确认",
        )

    # 活跃作业硬阻断：改路径、改用途、可写改只读。
    if (path_changed or usage_changed or writable_to_ro) and usage_inspector is not None:
        active_jobs = usage_inspector.active_jobs_using_root(
            session, root_name, root_path=str(before.path)
        )
        if active_jobs:
            _raise_active_jobs_conflict("更新存储根", root_name, active_jobs)

    # 模型引用硬阻断：有模型架构或权重引用时，禁止将用途改为 dataset。
    if usage_changed and new_usage is StorageUsageKind.DATASET and usage_inspector is not None:
        refs = usage_inspector.model_references_by_root(session, root_name)
        if refs.total_count > 0:
            _raise_model_refs_conflict("更新存储根用途", root_name, refs)

    row.path = str(new_path)
    row.mount_point = None if new_mount is None else str(new_mount)
    row.uuid = new_uuid
    row.nfs_export = new_nfs
    row.writable = new_writable
    row.usage_kind = new_usage.value
    row.default_member_permission = new_default_perm.value
    row.updated_at = utc_now
    session.flush()

    downgraded = (
        downgrade_write_permissions_on_readonly(
            session, root_name=root_name, now=utc_now, updated_by_account_id=actor.account_id
        )
        if writable_to_ro
        else 0
    )
    migration = (
        record_path_migration(
            session,
            root_name=root_name,
            old_path=str(before.path),
            new_path=str(new_path),
            now=utc_now,
        )
        if path_changed
        else None
    )

    after = DynamicStorageRoot.from_row(row)
    summary_parts: list[str] = []
    if downgraded > 0:
        summary_parts.append(f"自动降级 {downgraded} 个成员写权限为 read")
    if migration is not None:
        summary_parts.append(f"路径迁移单 #{migration.migration_id}（{migration.status.value}）")
    permission_summary = _clip("；".join(summary_parts), 256) if summary_parts else None

    append_operation(
        session,
        OperationEvent(
            occurred_at=utc_now,
            actor=actor,
            operation=OperationType.UPDATE_STORAGE_ROOT,
            target=ObjectRef("storage_root", root_name, _clip(root_name, 64)),
            result=OperationResult.SUCCESS,
            failure_category=None,
            context=audit,
            details=OperationDetails(
                before=AuditValues(
                    storage_root_name=before.name,
                    storage_path=_clip(str(before.path), 512),
                    storage_writable=before.writable,
                    storage_usage_kind=before.usage_kind.value,
                    storage_mount_kind=mount_kind_for(before.uuid, before.nfs_export),
                ),
                after=AuditValues(
                    storage_root_name=after.name,
                    storage_path=_clip(str(after.path), 512),
                    storage_writable=after.writable,
                    storage_usage_kind=after.usage_kind.value,
                    storage_mount_kind=mount_kind_for(after.uuid, after.nfs_export),
                    affected_count=downgraded if writable_to_ro else None,
                    permission_summary=permission_summary,
                ),
            ),
        ),
    )
    return UpdateStorageRootResult(
        root=after, downgraded_member_count=downgraded, path_migration=migration
    )


def delete_storage_root(
    session: Session,
    root_name: str,
    *,
    confirm_root_name: str | None,
    actor: ActorRef,
    audit: AuditContext,
    now: datetime,
    usage_inspector: RootUsageInspector | None = None,
) -> DeleteStorageRootResult:
    """在当前写事务内解绑存储根登记（绝不删除磁盘真实文件），并写入审计日志。"""
    utc_now = _utc_moment(now)
    row = session.get(StorageRootRow, root_name)
    if row is None:
        raise _not_found("storage_root_name", root_name, "指定的存储根不存在")
    if confirm_root_name != root_name:
        raise _input_error(
            "confirm_root_name", f"解绑存储根必须输入存储根名称「{root_name}」进行确认"
        )

    before = DynamicStorageRoot.from_row(row)
    if usage_inspector is not None:
        active_jobs = usage_inspector.active_jobs_using_root(
            session, root_name, root_path=str(before.path)
        )
        if active_jobs:
            _raise_active_jobs_conflict("删除存储根", root_name, active_jobs)
        refs = usage_inspector.model_references_by_root(session, root_name)
        if refs.total_count > 0:
            _raise_model_refs_conflict("删除存储根", root_name, refs)
        affected_count = len(
            usage_inspector.affected_datasets_by_root(
                session, root_name, root_path=str(before.path)
            )
        )
    else:
        affected_count = 0

    session.delete(row)
    session.flush()

    append_operation(
        session,
        OperationEvent(
            occurred_at=utc_now,
            actor=actor,
            operation=OperationType.DELETE_STORAGE_ROOT,
            target=ObjectRef("storage_root", before.name, _clip(before.name, 64)),
            result=OperationResult.SUCCESS,
            failure_category=None,
            context=audit,
            details=OperationDetails(
                before=AuditValues(
                    storage_root_name=before.name,
                    storage_path=_clip(str(before.path), 512),
                    storage_writable=before.writable,
                    storage_usage_kind=before.usage_kind.value,
                    storage_mount_kind=mount_kind_for(before.uuid, before.nfs_export),
                    affected_count=affected_count,
                ),
                after=AuditValues(),
            ),
        ),
    )
    return DeleteStorageRootResult(deleted=before, affected_dataset_count=affected_count)


def dismiss_storage_root_path_migration(
    session: Session,
    root_name: str,
    *,
    actor: ActorRef,
    audit: AuditContext,
    now: datetime,
) -> StorageRootPathMigration:
    """将指定存储根当前的 pending 路径迁移提醒标记为 dismissed，并记操作日志。"""
    utc_now = _utc_moment(now)
    get_storage_root_row(session, root_name)
    pending = get_pending_path_migration(session, root_name=root_name)
    if pending is None:
        raise _conflict(
            stage="存储路径迁移",
            key="storage_root_name",
            value=root_name,
            rule="storage_root.no_pending_migration",
            actual="当前没有待处理的路径迁移提醒",
            expected="存在 pending 状态的存储路径迁移记录",
            next_step="刷新页面确认最新状态",
        )
    dismissed = dismiss_path_migration(session, migration_id=pending.migration_id, now=utc_now)
    append_operation(
        session,
        OperationEvent(
            occurred_at=utc_now,
            actor=actor,
            operation=OperationType.DISMISS_STORAGE_PATH_MIGRATION,
            target=ObjectRef("storage_root", root_name, _clip(root_name, 64)),
            result=OperationResult.SUCCESS,
            failure_category=None,
            context=audit,
            details=OperationDetails(
                before=AuditValues(
                    storage_root_name=root_name,
                    storage_path=_clip(pending.old_path, 512),
                ),
                after=AuditValues(
                    storage_root_name=root_name,
                    storage_path=_clip(pending.new_path, 512),
                ),
            ),
        ),
    )
    return dismissed


def list_storage_scan_ignores(session: Session, root_name: str) -> tuple[StorageScanIgnore, ...]:
    """列出指定存储根的动态扫描忽略项；存储根不存在报 404。"""
    get_storage_root_row(session, root_name)
    return list_scan_ignores(session, root_name=root_name)


def add_storage_scan_ignore(
    session: Session,
    root_name: str,
    rel_path: str,
    *,
    actor: ActorRef,
    audit: AuditContext,
    now: datetime,
) -> StorageScanIgnore:
    """新增一条存储根扫描忽略相对路径，并在同事务写入审计日志。"""
    utc_now = _utc_moment(now)
    get_storage_root_row(session, root_name)
    try:
        created = add_scan_ignore(
            session,
            root_name=root_name,
            rel_path=rel_path,
            created_by_account_id=actor.account_id,
            now=utc_now,
        )
    except InputError as error:
        if isinstance(error, (StorageInputError, StorageRootNotFoundError)):
            raise
        raise StorageInputError(error.diagnostics) from error

    append_operation(
        session,
        OperationEvent(
            occurred_at=utc_now,
            actor=actor,
            operation=OperationType.ADD_STORAGE_SCAN_IGNORE,
            target=ObjectRef("storage_root", root_name, _clip(root_name, 64)),
            result=OperationResult.SUCCESS,
            failure_category=None,
            context=audit,
            details=OperationDetails(
                before=AuditValues(),
                after=AuditValues(
                    storage_root_name=root_name,
                    storage_path=_clip(created.rel_path, 512),
                ),
            ),
        ),
    )
    return created


def remove_storage_scan_ignore(
    session: Session,
    root_name: str,
    ignore_id: int,
    *,
    actor: ActorRef,
    audit: AuditContext,
    now: datetime,
) -> StorageScanIgnore:
    """删除指定存储根下的一条动态扫描忽略项，并在同事务写入审计日志。"""
    utc_now = _utc_moment(now)
    get_storage_root_row(session, root_name)
    row = session.get(StorageScanIgnoreRow, ignore_id)
    if row is None or row.storage_root_name != root_name:
        raise _not_found("ignore_id", str(ignore_id), "该存储根下不存在指定的扫描忽略记录")
    removed = remove_scan_ignore(session, ignore_id=ignore_id)
    append_operation(
        session,
        OperationEvent(
            occurred_at=utc_now,
            actor=actor,
            operation=OperationType.REMOVE_STORAGE_SCAN_IGNORE,
            target=ObjectRef("storage_root", root_name, _clip(root_name, 64)),
            result=OperationResult.SUCCESS,
            failure_category=None,
            context=audit,
            details=OperationDetails(
                before=AuditValues(
                    storage_root_name=root_name,
                    storage_path=_clip(removed.rel_path, 512),
                ),
                after=AuditValues(),
            ),
        ),
    )
    return removed


def list_root_permissions(session: Session, root_name: str) -> tuple[RootPermissionItem, ...]:
    """按存储根视角列出所有账号对该根的生效权限与显式覆盖记录。"""
    root = get_storage_root_row(session, root_name)
    accounts = tuple(session.scalars(select(AccountRow).order_by(AccountRow.account_id)))
    overrides = {
        item.account_id: item
        for item in session.scalars(
            select(StorageRootPermissionRow).where(
                StorageRootPermissionRow.storage_root_name == root_name
            )
        )
    }
    items: list[RootPermissionItem] = []
    for account in accounts:
        if account.role == "administrator":
            eff = StoragePermission.READ_WRITE if root.writable else StoragePermission.READ
            items.append(
                RootPermissionItem(
                    account_id=account.account_id,
                    login_name=account.login_name,
                    display_name=account.display_name,
                    role=account.role,
                    status=account.status,
                    permission=eff,
                    explicit_permission=None,
                    updated_at=None,
                    updated_by_account_id=None,
                )
            )
            continue
        override = overrides.get(account.account_id)
        explicit = None if override is None else StoragePermission(override.permission)
        raw = explicit if explicit is not None else root.default_member_permission
        eff = _clamp_permission(raw, writable=root.writable)
        items.append(
            RootPermissionItem(
                account_id=account.account_id,
                login_name=account.login_name,
                display_name=account.display_name,
                role=account.role,
                status=account.status,
                permission=eff,
                explicit_permission=explicit,
                updated_at=None if override is None else override.updated_at,
                updated_by_account_id=None if override is None else override.updated_by_account_id,
            )
        )
    return tuple(items)


def update_root_permissions(
    session: Session,
    root_name: str,
    permissions: Mapping[int, StoragePermission],
    *,
    actor: ActorRef,
    audit: AuditContext,
    now: datetime,
) -> tuple[RootPermissionItem, ...]:
    """按存储根批量更新成员权限（拒绝修改管理员权限及只读根写权限），并写操作日志。"""
    utc_now = _utc_moment(now)
    root = get_storage_root_row(session, root_name)
    _validate_member_permission_targets(session, permissions, writable=root.writable)
    updated = set_root_permissions(
        session,
        root_name=root_name,
        permissions=permissions,
        updated_by_account_id=actor.account_id,
        now=utc_now,
    )
    summary = _format_permission_summary(permissions.values())
    append_operation(
        session,
        OperationEvent(
            occurred_at=utc_now,
            actor=actor,
            operation=OperationType.SET_STORAGE_ROOT_PERMISSIONS,
            target=ObjectRef("storage_root_acl", root_name, _clip(f"{root_name} 权限", 64)),
            result=OperationResult.SUCCESS,
            failure_category=None,
            context=audit,
            details=OperationDetails(
                before=AuditValues(),
                after=AuditValues(
                    storage_root_name=root_name,
                    affected_count=updated,
                    permission_summary=_clip(summary, 256),
                ),
            ),
        ),
    )
    return list_root_permissions(session, root_name)


def list_account_permissions(
    session: Session, account_id: int
) -> tuple[AccountPermissionItem, ...]:
    """按账号视角列出全部存储根对该账号的生效权限与显式覆盖记录。"""
    account = session.get(AccountRow, account_id)
    if account is None:
        raise _account_not_found(account_id)
    roots = list_storage_roots_rows(session)
    overrides = {
        item.storage_root_name: item
        for item in session.scalars(
            select(StorageRootPermissionRow).where(
                StorageRootPermissionRow.account_id == account_id
            )
        )
    }
    items: list[AccountPermissionItem] = []
    for root in roots:
        if account.role == "administrator":
            eff = StoragePermission.READ_WRITE if root.writable else StoragePermission.READ
            items.append(
                AccountPermissionItem(
                    storage_root_name=root.name,
                    path=str(root.path),
                    writable=root.writable,
                    usage_kind=root.usage_kind,
                    default_member_permission=root.default_member_permission,
                    permission=eff,
                    explicit_permission=None,
                    updated_at=None,
                    updated_by_account_id=None,
                )
            )
            continue
        override = overrides.get(root.name)
        explicit = None if override is None else StoragePermission(override.permission)
        raw = explicit if explicit is not None else root.default_member_permission
        eff = _clamp_permission(raw, writable=root.writable)
        items.append(
            AccountPermissionItem(
                storage_root_name=root.name,
                path=str(root.path),
                writable=root.writable,
                usage_kind=root.usage_kind,
                default_member_permission=root.default_member_permission,
                permission=eff,
                explicit_permission=explicit,
                updated_at=None if override is None else override.updated_at,
                updated_by_account_id=None if override is None else override.updated_by_account_id,
            )
        )
    return tuple(items)


def update_account_permissions(
    session: Session,
    account_id: int,
    permissions: Mapping[str, StoragePermission],
    *,
    actor: ActorRef,
    audit: AuditContext,
    now: datetime,
) -> tuple[AccountPermissionItem, ...]:
    """按账号批量更新各存储根权限（拒绝修改 administrator 账号权限），并写操作日志。"""
    utc_now = _utc_moment(now)
    account = session.get(AccountRow, account_id)
    if account is None:
        raise _account_not_found(account_id)
    if account.role == "administrator":
        raise _input_error("account_id", "管理员账号天然拥有全部存储根最高权限，不允许修改或降权")
    _validate_root_permission_overrides(session, permissions)
    updated = set_account_permissions(
        session,
        account_id=account_id,
        permissions=permissions,
        updated_by_account_id=actor.account_id,
        now=utc_now,
    )
    summary = _format_permission_summary(permissions.values())
    append_operation(
        session,
        OperationEvent(
            occurred_at=utc_now,
            actor=actor,
            operation=OperationType.SET_STORAGE_ROOT_PERMISSIONS,
            target=ObjectRef(
                "storage_root_acl",
                f"account:{account_id}",
                _clip(f"{account.display_name} 存储权限", 64),
            ),
            result=OperationResult.SUCCESS,
            failure_category=None,
            context=audit,
            details=OperationDetails(
                before=AuditValues(),
                after=AuditValues(
                    affected_count=updated,
                    permission_summary=_clip(summary, 256),
                ),
            ),
        ),
    )
    return list_account_permissions(session, account_id)


def initialize_new_account_storage_permissions(
    session: Session,
    *,
    account_id: int,
    display_name: str,
    role: str,
    overrides: Mapping[str, StoragePermission] | None,
    actor: ActorRef,
    audit: AuditContext,
    now: datetime,
) -> int:
    """在新建账号同一写事务内初始化全部存储根权限，支持可选管理员显式覆盖并写审计日志。"""
    utc_now = _utc_moment(now)
    if role != "member":
        if overrides:
            raise _input_error(
                "initial_storage_permissions",
                "管理员账号天然具备全部存储根最高权限，不可设置初始权限覆盖",
            )
        return 0
    if overrides:
        _validate_root_permission_overrides(session, overrides)
    created = initialize_permissions_for_new_account(
        session,
        account_id=account_id,
        role=role,
        now=utc_now,
        updated_by_account_id=actor.account_id,
    )
    overridden = 0
    if overrides:
        overridden = set_account_permissions(
            session,
            account_id=account_id,
            permissions=overrides,
            updated_by_account_id=actor.account_id,
            now=utc_now,
        )
    if created > 0 or overridden > 0:
        summary = (
            f"初始化 {created} 个根，显式覆盖 {overridden} 个根"
            if overridden > 0
            else f"按默认值初始化 {created} 个存储根权限"
        )
        append_operation(
            session,
            OperationEvent(
                occurred_at=utc_now,
                actor=actor,
                operation=OperationType.SET_STORAGE_ROOT_PERMISSIONS,
                target=ObjectRef(
                    "storage_root_acl",
                    f"account:{account_id}",
                    _clip(f"{display_name} 初始存储权限", 64),
                ),
                result=OperationResult.SUCCESS,
                failure_category=None,
                context=audit,
                details=OperationDetails(
                    before=AuditValues(),
                    after=AuditValues(
                        affected_count=max(created, overridden),
                        permission_summary=_clip(summary, 256),
                    ),
                ),
            ),
        )
    return created


def _utc_moment(now: datetime) -> datetime:
    """将注入时钟规范为 aware UTC；非法值报输入错误。"""
    try:
        return ensure_utc(now)
    except (TypeError, ValueError, OverflowError) as error:
        raise _input_error("now", "带有效时区的 UTC 时刻") from error


def _validate_root_name(raw: str) -> str:
    """校验存储根稳定名称符合 ^[a-z][a-z0-9_]{0,63}$。"""
    if _ROOT_NAME_RE.fullmatch(raw) is None:
        raise _input_error("name", "1-64 位 ASCII 小写字母、数字或下划线，且以小写字母开头")
    return raw


def _normalize_abs_path(raw: str, field: str) -> Path:
    """词法校验并规范化绝对路径，拒绝空串、相对路径、NUL 与 .. 分量。"""
    stripped = raw.strip()
    if not stripped:
        raise _input_error(field, "不含 NUL 或 .. 的绝对路径")
    candidate = Path(stripped)
    try:
        PlatformConfig.validate_state_dir(candidate)
    except ValueError as error:
        raise _input_error(field, "不含 NUL 或 .. 的绝对路径") from error
    return Path(posixpath.normpath(stripped))


def _resolve_mount_point_for_create(
    norm_path: Path,
    raw_mount: str | None,
    *,
    uuid: str | None,
    nfs_export: str | None,
) -> Path | None:
    """推导新建存储根的规范 mount_point；有挂载身份且未显式给 mount_point 时默认取 path。"""
    if raw_mount is not None and raw_mount.strip():
        return _normalize_abs_path(raw_mount, "mount_point")
    if uuid is not None or nfs_export is not None:
        return norm_path
    return None


def _resolve_mount_point_for_update(
    *,
    before: DynamicStorageRoot,
    new_path: Path,
    raw_mount: str | None | _UnsetType,
    new_uuid: str | None,
    new_nfs: str | None,
) -> Path | None:
    """推导更新存储根后的规范 mount_point，兼容独立挂载点改路径与兄弟子目录保留祖先挂载点。"""
    if not isinstance(raw_mount, _UnsetType):
        if raw_mount is None or not raw_mount.strip():
            return new_path if (new_uuid is not None or new_nfs is not None) else None
        return _normalize_abs_path(raw_mount, "mount_point")
    if new_uuid is None and new_nfs is None:
        return None
    if before.mount_point is not None and before.mount_point != before.path:
        if new_path.is_relative_to(before.mount_point):
            return before.mount_point
        return new_path
    return new_path


def _validate_root_config_shape(
    *,
    name: str,
    path: Path,
    mount_point: Path | None,
    uuid: str | None,
    nfs_export: str | None,
    writable: bool,
) -> None:
    """复用 StorageRootConfig 校验单根名称、路径、祖先挂载点及互斥挂载身份格式。"""
    try:
        StorageRootConfig(
            name=name,
            path=path,
            mount_point=mount_point,
            uuid=uuid,
            nfs_export=nfs_export,
            writable=writable,
        )
    except ValidationError as error:
        first = error.errors(include_input=False)[0]
        field = ".".join(str(part) for part in first["loc"]) or "storage_root"
        raise _input_error(field, str(first["msg"])) from error


def _check_nav_root_overlap(norm_path: Path, nav_root: Path | None) -> None:
    """拒绝将导航层目录或其父/子目录登记为存储根。"""
    if nav_root is None:
        return
    nav_norm = Path(posixpath.normpath(str(nav_root)))
    if norm_path.is_relative_to(nav_norm) or nav_norm.is_relative_to(norm_path):
        raise _input_error("path", f"存储根路径不得与导航层目录（{nav_norm}）重合或父子嵌套")


def _check_path_and_sibling_conflicts(
    norm_path: Path,
    norm_mount: Path | None,
    *,
    uuid: str | None,
    nfs_export: str | None,
    existing_rows: tuple[StorageRootRow, ...],
    exclude_name: str | None,
) -> None:
    """校验路径不重复、不父子嵌套，且同挂载点兄弟子目录挂载身份一致。"""
    for other in existing_rows:
        if exclude_name is not None and other.name == exclude_name:
            continue
        other_path = Path(posixpath.normpath(other.path))
        if norm_path == other_path:
            raise _conflict(
                stage="存储根路径校验",
                key="path",
                value=str(norm_path),
                rule="storage_root.duplicate_path",
                actual=f"路径与已有存储根「{other.name}」重复",
                expected="不与已有存储根重复的独立目录路径",
                next_step="请更换目录或直接编辑已有存储根",
            )
        if norm_path.is_relative_to(other_path) or other_path.is_relative_to(norm_path):
            raise _conflict(
                stage="存储根路径校验",
                key="path",
                value=str(norm_path),
                rule="storage_root.nested_path",
                actual=f"路径与已有存储根「{other.name}」（{other_path}）存在父子目录嵌套",
                expected="与已有存储根互不嵌套的独立目录或兄弟子目录",
                next_step="请在同挂载点下选择互不嵌套的兄弟子目录",
            )
        other_mount = (
            Path(posixpath.normpath(other.mount_point))
            if other.mount_point is not None
            else (other_path if (other.uuid is not None or other.nfs_export is not None) else None)
        )
        if (
            norm_mount is not None
            and other_mount is not None
            and norm_mount == other_mount
            and not _same_mount_identity(uuid, nfs_export, other.uuid, other.nfs_export)
        ):
            raise _conflict(
                stage="存储根挂载身份校验",
                key="mount_point",
                value=str(norm_mount),
                rule="storage_root.sibling_mount_identity_mismatch",
                actual=f"同一挂载点下的兄弟存储根「{other.name}」具有不同的挂载身份",
                expected="同一 mount_point 下兄弟子目录必须具备一致的 uuid 或 nfs_export",
                next_step="请通过路径检测重新识别该挂载点的真实 UUID 或 NFS 导出地址",
            )


def _same_mount_identity(
    left_uuid: str | None,
    left_nfs: str | None,
    right_uuid: str | None,
    right_nfs: str | None,
) -> bool:
    """比较同挂载点下两个兄弟目录的挂载身份是否等价。"""
    if left_uuid != right_uuid:
        return False
    left_norm = None if left_nfs is None else left_nfs.rstrip("/")
    right_norm = None if right_nfs is None else right_nfs.rstrip("/")
    return left_norm == right_norm


def _validate_member_permission_targets(
    session: Session,
    permissions: Mapping[int, StoragePermission],
    *,
    writable: bool,
) -> None:
    """校验按存储根配置成员权限时的账号存在性、非管理员限制及只读根上限。"""
    for account_id, perm in permissions.items():
        if not writable and perm is StoragePermission.READ_WRITE:
            raise _input_error("permission", "只读存储根不允许授予 read_write 权限")
        account = session.get(AccountRow, account_id)
        if account is None:
            raise _account_not_found(account_id)
        if account.role == "administrator":
            raise _input_error("account_id", "管理员账号天然拥有全部存储根最高权限，不可降权或修改")


def _validate_root_permission_overrides(
    session: Session, permissions: Mapping[str, StoragePermission]
) -> None:
    """校验按账号配置权限覆盖时的存储根存在性与只读上限。"""
    for root_name, perm in permissions.items():
        root = session.get(StorageRootRow, root_name)
        if root is None:
            raise _not_found("storage_root_name", root_name, f"存储根「{root_name}」不存在")
        if not root.writable and perm is StoragePermission.READ_WRITE:
            raise _input_error(
                "permission", f"存储根「{root_name}」为只读，不允许授予 read_write 权限"
            )


def _count_write_members(session: Session, root: DynamicStorageRoot) -> int:
    """统计当前对该存储根有效权限为 read_write 的普通成员数量。"""
    if not root.writable:
        return 0
    member_ids = tuple(
        session.scalars(select(AccountRow.account_id).where(AccountRow.role == "member"))
    )
    if not member_ids:
        return 0
    overrides = {
        row.account_id: StoragePermission(row.permission)
        for row in session.scalars(
            select(StorageRootPermissionRow).where(
                StorageRootPermissionRow.storage_root_name == root.name
            )
        )
    }
    count = 0
    for account_id in member_ids:
        effective = overrides.get(account_id, root.default_member_permission)
        if effective is StoragePermission.READ_WRITE:
            count += 1
    return count


def _clamp_permission(permission: StoragePermission, *, writable: bool) -> StoragePermission:
    """只读存储根生效权限上限收敛为 read。"""
    if not writable and permission is StoragePermission.READ_WRITE:
        return StoragePermission.READ
    return permission


def _format_permission_summary(values: Iterable[StoragePermission]) -> str:
    """把批量权限变更汇总为简短中文摘要，避免超出审计字段上限。"""
    counts = {"none": 0, "read": 0, "read_write": 0}
    for item in values:
        counts[item.value] += 1
    parts = [f"{k}={v}" for k, v in counts.items() if v > 0]
    return "权限变更：" + ("，".join(parts) if parts else "无变更")


def _raise_active_jobs_conflict(
    stage: str, root_name: str, jobs: tuple[ActiveRootJob, ...]
) -> None:
    """构造列出全部占用作业号的活跃作业硬阻断冲突错误。"""
    job_list = "、".join(f"#{item.job_id}（{item.job_type}/{item.status}）" for item in jobs)
    raise _conflict(
        stage=stage,
        key="storage_root_name",
        value=root_name,
        rule="storage_root.active_jobs_blocked",
        actual=f"存在活跃作业正在占用该存储根：{job_list}",
        expected="无排队、运行或取消中作业占用该存储根",
        next_step="请等待上述作业结束或取消后再重试",
    )


def _raise_model_refs_conflict(stage: str, root_name: str, refs: ModelRootReferences) -> None:
    """构造列出模型架构与权重引用的硬阻断冲突错误。"""
    parts: list[str] = []
    if refs.architectures:
        arch_names = "、".join(item.slug for item in refs.architectures[:10])
        parts.append(f"{len(refs.architectures)} 个模型架构（{arch_names}）")
    if refs.weights:
        weight_names = "、".join(item.name for item in refs.weights[:10])
        parts.append(f"{len(refs.weights)} 个模型权重（{weight_names}）")
    raise _conflict(
        stage=stage,
        key="storage_root_name",
        value=root_name,
        rule="storage_root.model_references_blocked",
        actual="仍有模型资产引用该存储根：" + "；".join(parts),
        expected="无模型架构或模型权重引用该存储根",
        next_step="请先迁移或解绑相关模型架构与权重后再重试",
    )


def _input_error(field: str, expected: str) -> StorageInputError:
    """构造统一 422 输入错误诊断。"""
    return StorageInputError(invalid_field(field, expected).diagnostics)


def _not_found(key: str, value: str, actual: str) -> StorageRootNotFoundError:
    """构造统一 404 不存在诊断。"""
    return StorageRootNotFoundError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.INPUT,
                stage="存储根管理",
                source="平台",
                objects=(DiagnosticObject(key=key, value=value),),
                rule="storage_root.not_found",
                actual=actual,
                expected="已登记的目标对象",
                consequence="本次请求未执行",
                next_step="刷新列表核对对象名称或编号后重试",
            ),
        )
    )


def _account_not_found(account_id: int) -> AccountNotFoundError:
    """构造统一的 404 账号不存在诊断。"""
    return AccountNotFoundError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.INPUT,
                stage="存储根权限管理",
                source="平台",
                objects=(DiagnosticObject(key="account_id", value=str(account_id)),),
                rule="account.not_found",
                actual="目标账号不存在",
                expected="已存在的账号编号",
                consequence="本次权限操作未执行",
                next_step="刷新账号列表核对账号后重试",
            ),
        )
    )


def _conflict(
    *,
    stage: str,
    key: str,
    value: str,
    rule: str,
    actual: str,
    expected: str,
    next_step: str,
) -> ConflictError:
    """构造统一 409 冲突诊断。"""
    return ConflictError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.CONFLICT,
                stage=stage,
                source="平台",
                objects=(DiagnosticObject(key=key, value=value),),
                rule=rule,
                actual=actual,
                expected=expected,
                consequence="本次操作已阻止，未写入任何改动",
                next_step=next_step,
            ),
        )
    )


def _clip(value: str, limit: int) -> str:
    """按码点安全截断审计摘要字段，避免触及长度校验上限。"""
    return value if len(value) <= limit else value[:limit]

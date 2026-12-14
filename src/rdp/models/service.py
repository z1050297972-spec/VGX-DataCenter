"""模型架构、默认权重设置、权重台账领域服务（领域层，Platform v2 M2-B）。

严格停留在 rdp.models 纯数据库领域层：
- 不导入 rdp.jobs、rdp.infra.storage、fastapi/starlette/uvicorn；
- 绝不执行磁盘 I/O 或物理删除 NAS 权重文件；
- 所有写操作共享调用方写事务，并在同事务内同步写入操作审计日志（append_operation）；
- 数据集与权重可见性全面接入 rdp.storage_access.acl，实现成员彻底隔离与跨根子集裁剪脱敏。
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Final, cast

from pydantic import ValidationError
from sqlalchemy import bindparam, delete, func, select, text
from sqlalchemy.orm import Session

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
from rdp.infra.actors import ActorRef, is_display_name
from rdp.infra.timeutil import ensure_utc
from rdp.models.errors import model_conflict, model_input_error, model_not_found
from rdp.models.models import (
    DatasetArchitectureCheckRow,
    ModelArchitectureRow,
    ModelSettingsRow,
    ModelWeightRow,
)
from rdp.models.schemas import (
    ARCH_SLUG_PATTERN,
    ArchDirStatus,
    ArchStatus,
    CheckSpec,
    DatasetModelSummary,
    DeleteModelArchitectureResult,
    ModelArchitectureView,
    ModelSettingsView,
    ModelWeightListResult,
    ModelWeightView,
    WeightDiskStatus,
    WeightKind,
    WeightStatus,
)
from rdp.models.templates import get_template
from rdp.storage_access.acl import (
    is_acl_enforced_for_member,
    readable_root_names,
    require_dataset_visible,
    require_root_readable,
    require_root_writable,
    resolve_dataset_access,
)
from rdp.storage_access.models import StorageRootRow, StorageUsageKind
from rdp.storage_access.reserved import HIDDEN_OR_TRASH_PREFIXES, normalize_ignore_rel_path

_SLUG_RE = re.compile(ARCH_SLUG_PATTERN)
_WEIGHT_USAGES = frozenset({StorageUsageKind.MODEL_WEIGHTS.value, StorageUsageKind.MIXED.value})
_FORBIDDEN_UNICODE_CATEGORIES = frozenset({"Cc", "Cf", "Cs"})
_MAX_DESCRIPTION_CHARS = 2000
_MAX_SINGLE_DIR_BYTES = 240
_VALID_WEIGHT_KINDS: frozenset[str] = frozenset(
    {"base", "pretrain", "posttrain", "teacher", "other"}
)
_VALID_WEIGHT_STATUSES: frozenset[str] = frozenset({"active", "archived", "retired"})


class _UnsetType:
    """区分更新输入中“字段未传”与“显式传 None”的不可变哨兵类型。"""


UNSET: Final[_UnsetType] = _UnsetType()


@dataclass(frozen=True)
class ActorScope:
    """当前请求或服务调用方的只读 ACL 视角。"""

    account_id: int
    role: str | None = None


@dataclass(frozen=True)
class WriteContext:
    """写操作公共事务审计上下文（调用方已重验身份并注入 UTC 时刻）。"""

    actor: ActorRef
    audit: AuditContext
    now: datetime
    role: str | None = None


@dataclass(frozen=True)
class CreateArchitectureInput:
    """创建模型架构的领域输入契约。"""

    slug: str
    name: str
    description: str | None = None
    storage_root_name: str | None = None
    base_rel_dir: str | None = None
    weights_rel_dir: str | None = None
    inherit_default_storage: bool = True
    template_id: str | None = None
    clone_from_arch_id: int | None = None
    check_spec: CheckSpec | dict[str, object] | None = None


@dataclass(frozen=True)
class UpdateArchitectureInput:
    """更新模型架构的领域输入契约；未传字段保持 UNSET。"""

    name: str | _UnsetType = UNSET
    description: str | None | _UnsetType = UNSET
    storage_root_name: str | None | _UnsetType = UNSET
    base_rel_dir: str | None | _UnsetType = UNSET
    weights_rel_dir: str | None | _UnsetType = UNSET
    check_spec: CheckSpec | dict[str, object] | _UnsetType = UNSET


@dataclass(frozen=True)
class CreateWeightInput:
    """手动登记或占位模型权重的领域输入契约（支持绑定准入架构或 arch_id=None 的独立通用模型）。"""

    arch_id: int | None
    name: str
    storage_rel_path: str
    description: str | None = None
    weight_kind: WeightKind = "other"
    dataset_ids: tuple[str, ...] = ()
    storage_root_name: str | None = None
    base_rel_dir: str | None = None


@dataclass(frozen=True)
class UpdateWeightInput:
    """编辑模型权重元数据的领域输入契约（支持解绑或切换所属架构，绝不修改物理磁盘路径）。"""

    name: str | _UnsetType = UNSET
    description: str | None | _UnsetType = UNSET
    weight_kind: WeightKind | _UnsetType = UNSET
    dataset_ids: tuple[str, ...] | _UnsetType = UNSET
    status: WeightStatus | _UnsetType = UNSET
    arch_id: int | None | _UnsetType = UNSET


@dataclass(frozen=True)
class WeightFilter:
    """权重台账列表筛选条件。"""

    arch_id: int | None = None
    standalone_only: bool = False
    weight_kind: WeightKind | None = None
    disk_status: WeightDiskStatus | None = None
    status: WeightStatus | None = None
    storage_root_name: str | None = None
    search: str | None = None


def resolve_arch_weights_rel_dir(
    base_rel_dir: str | None, weights_rel_dir: str | None
) -> str | None:
    """计算架构权重一级子目录所挂接的相对根目录（base_rel_dir 或 base_rel_dir/weights_rel_dir）。"""
    if base_rel_dir is None:
        return None
    if weights_rel_dir:
        return f"{base_rel_dir}/{weights_rel_dir}"
    return base_rel_dir


def normalize_weight_dir_name(raw: str) -> str:
    """校验权重相对路径为干净的 1 级子目录名（严禁含 /、\\、..、隐藏前缀或控制字符）。"""
    cleaned = raw.strip()
    if (
        not cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or "\x00" in cleaned
        or cleaned in {".", ".."}
        or ".." in cleaned
        or cleaned.startswith(HIDDEN_OR_TRASH_PREFIXES)
        or _has_control_chars(cleaned)
        or len(cleaned.encode("utf-8")) > _MAX_SINGLE_DIR_BYTES
    ):
        raise model_input_error(
            stage="权重路径校验",
            field="storage_rel_path",
            actual="权重目录名包含非法路径分隔符、隐藏前缀、穿越分量或控制字符",
            expected="干净的一级子目录名（不含 /、\\、..、隐藏前缀且 UTF-8 不超过 240 字节）",
            rule="model_weight.invalid_rel_path",
        )
    return cleaned


def get_model_settings(session: Session) -> ModelSettingsView:
    """读取全局默认模型权重存储配置；尚未配置时返回空视图，不在读路径建行。"""
    row = session.get(ModelSettingsRow, 1)
    if row is None:
        return ModelSettingsView()
    return ModelSettingsView(
        default_storage_root_name=row.default_storage_root_name,
        default_base_rel_dir=row.default_base_rel_dir,
        updated_at=row.updated_at,
        updated_by_account_id=row.updated_by_account_id,
    )


def update_model_settings(
    session: Session,
    *,
    default_storage_root_name: str | None,
    default_base_rel_dir: str | None,
    ctx: WriteContext,
) -> ModelSettingsView:
    """更新全局默认模型权重存储配置，校验存储根用途与可写性并同步记审计日志。"""
    utc_now = _utc_moment(ctx.now)
    root_name = default_storage_root_name.strip() if default_storage_root_name else None
    if root_name == "":
        root_name = None
    if root_name is not None:
        _require_weight_storage_root(
            session,
            root_name,
            stage="更新默认权重设置",
            field="default_storage_root_name",
            require_writable=True,
        )
    norm_rel = _normalize_optional_rel_dir(
        default_base_rel_dir, stage="更新默认权重设置", field="default_base_rel_dir"
    )

    row = session.get(ModelSettingsRow, 1)
    before_root = None if row is None else row.default_storage_root_name
    before_rel = None if row is None else row.default_base_rel_dir
    if row is None:
        row = ModelSettingsRow(
            singleton_id=1,
            default_storage_root_name=root_name,
            default_base_rel_dir=norm_rel,
            updated_at=utc_now,
            updated_by_account_id=ctx.actor.account_id,
        )
        session.add(row)
    else:
        row.default_storage_root_name = root_name
        row.default_base_rel_dir = norm_rel
        row.updated_at = utc_now
        row.updated_by_account_id = ctx.actor.account_id
    session.flush()

    append_operation(
        session,
        OperationEvent(
            occurred_at=utc_now,
            actor=ctx.actor,
            operation=OperationType.UPDATE_MODEL_SETTINGS,
            target=ObjectRef("model_architecture", "settings", "默认模型权重存储设置"),
            result=OperationResult.SUCCESS,
            failure_category=None,
            context=ctx.audit,
            details=OperationDetails(
                before=AuditValues(
                    storage_root_name=before_root,
                    storage_path=_clip_opt(before_rel, 512),
                ),
                after=AuditValues(
                    storage_root_name=root_name,
                    storage_path=_clip_opt(norm_rel, 512),
                ),
            ),
        ),
    )
    return ModelSettingsView(
        default_storage_root_name=row.default_storage_root_name,
        default_base_rel_dir=row.default_base_rel_dir,
        updated_at=row.updated_at,
        updated_by_account_id=row.updated_by_account_id,
    )


def list_architectures(
    session: Session,
    *,
    include_retired: bool = False,
    scope: ActorScope | None = None,
) -> tuple[ModelArchitectureView, ...]:
    """列出模型架构；普通成员仅汇总可读根权重且不回显禁访根的完整物理路径。"""
    stmt = select(ModelArchitectureRow).order_by(ModelArchitectureRow.arch_id)
    if not include_retired:
        stmt = stmt.where(ModelArchitectureRow.status == "active")
    rows = tuple(session.scalars(stmt))
    if not rows:
        return ()
    roots_by_name = _storage_roots_map(session)
    readable_roots = _effective_readable_roots(session, scope)
    stats_by_arch = _weight_stats_by_arch(session, readable_roots=readable_roots)
    return tuple(
        _arch_view(
            row,
            roots_by_name=roots_by_name,
            readable_roots=readable_roots,
            stats=stats_by_arch.get(row.arch_id, (0, 0)),
        )
        for row in rows
    )


def get_architecture(
    session: Session,
    arch_id: int,
    *,
    scope: ActorScope | None = None,
) -> ModelArchitectureView:
    """读取单个模型架构详情；不存在报 404。"""
    row = _require_arch_row(session, arch_id, stage="读取模型架构")
    roots_by_name = _storage_roots_map(session)
    readable_roots = _effective_readable_roots(session, scope)
    stats_by_arch = _weight_stats_by_arch(session, readable_roots=readable_roots, arch_id=arch_id)
    return _arch_view(
        row,
        roots_by_name=roots_by_name,
        readable_roots=readable_roots,
        stats=stats_by_arch.get(arch_id, (0, 0)),
    )


def create_architecture(
    session: Session,
    data: CreateArchitectureInput,
    *,
    ctx: WriteContext,
) -> ModelArchitectureView:
    """新建模型架构（支持空白、预置模板或克隆已有架构，支持留空或继承全局默认权重根）。"""
    utc_now = _utc_moment(ctx.now)
    slug = _validate_slug(data.slug)
    name = _validate_name(data.name, stage="创建模型架构", field="name")
    description = _validate_optional_text(
        data.description,
        stage="创建模型架构",
        field="description",
        max_chars=_MAX_DESCRIPTION_CHARS,
    )
    check_spec = _resolve_create_check_spec(session, data)

    _check_arch_uniqueness(session, slug=slug, name=name, exclude_arch_id=None)

    root_name, base_rel_dir, weights_rel_dir = _resolve_create_storage_binding(session, slug, data)
    if root_name is not None:
        _require_weight_storage_root(
            session,
            root_name,
            stage="创建模型架构",
            field="storage_root_name",
            require_writable=False,
        )
        _check_arch_dir_overlap(
            session,
            storage_root_name=root_name,
            base_rel_dir=base_rel_dir,
            exclude_arch_id=None,
            stage="创建模型架构",
        )

    row = ModelArchitectureRow(
        slug=slug,
        name=name,
        description=description,
        storage_root_name=root_name,
        base_rel_dir=base_rel_dir,
        weights_rel_dir=weights_rel_dir,
        dir_status="pending_create",
        dir_checked_at=None,
        check_spec_json=check_spec.to_storage_dict(),
        spec_version=1,
        status="active",
        created_by_id=ctx.actor.account_id,
        created_by_name=ctx.actor.name,
        created_at=utc_now,
        updated_by_id=ctx.actor.account_id,
        updated_by_name=ctx.actor.name,
        updated_at=utc_now,
    )
    session.add(row)
    session.flush()

    append_operation(
        session,
        OperationEvent(
            occurred_at=utc_now,
            actor=ctx.actor,
            operation=OperationType.CREATE_MODEL_ARCHITECTURE,
            target=ObjectRef("model_architecture", str(row.arch_id), _clip(row.name, 64)),
            result=OperationResult.SUCCESS,
            failure_category=None,
            context=ctx.audit,
            details=OperationDetails(
                before=AuditValues(),
                after=AuditValues(
                    arch_slug=row.slug,
                    storage_root_name=row.storage_root_name,
                    storage_path=_clip_opt(
                        resolve_arch_weights_rel_dir(row.base_rel_dir, row.weights_rel_dir), 512
                    ),
                    spec_version=row.spec_version,
                ),
            ),
        ),
    )
    return _arch_view(
        row,
        roots_by_name=_storage_roots_map(session),
        readable_roots=None,
        stats=(0, 0),
    )


def update_architecture(
    session: Session,
    arch_id: int,
    data: UpdateArchitectureInput,
    *,
    ctx: WriteContext,
) -> ModelArchitectureView:
    """更新模型架构：改显示名不动目录；修改人工清单递增 spec_version；改目录重置 pending_create。"""
    utc_now = _utc_moment(ctx.now)
    row = _require_arch_row(session, arch_id, stage="更新模型架构")
    before_root = row.storage_root_name
    before_path = resolve_arch_weights_rel_dir(row.base_rel_dir, row.weights_rel_dir)
    before_spec_version = row.spec_version
    current_spec = _parse_stored_check_spec(row.check_spec_json)

    new_name = (
        row.name
        if isinstance(data.name, _UnsetType)
        else _validate_name(data.name, stage="更新模型架构", field="name")
    )
    if new_name != row.name:
        _check_arch_uniqueness(session, slug=None, name=new_name, exclude_arch_id=arch_id)

    new_desc = (
        row.description
        if isinstance(data.description, _UnsetType)
        else _validate_optional_text(
            data.description,
            stage="更新模型架构",
            field="description",
            max_chars=_MAX_DESCRIPTION_CHARS,
        )
    )

    new_root, new_base, new_weights, binding_changed = _resolve_update_storage_binding(
        session, row, data
    )
    if binding_changed and new_root is not None:
        _require_weight_storage_root(
            session,
            new_root,
            stage="更新模型架构",
            field="storage_root_name",
            require_writable=False,
        )
        _check_arch_dir_overlap(
            session,
            storage_root_name=new_root,
            base_rel_dir=new_base,
            exclude_arch_id=arch_id,
            stage="更新模型架构",
        )

    new_spec = current_spec
    new_spec_version = row.spec_version
    if not isinstance(data.check_spec, _UnsetType):
        new_spec = _validate_check_spec(data.check_spec, stage="更新模型架构")
        if new_spec.manual_checklist != current_spec.manual_checklist:
            new_spec_version = row.spec_version + 1

    row.name = new_name
    row.description = new_desc
    row.storage_root_name = new_root
    row.base_rel_dir = new_base
    row.weights_rel_dir = new_weights
    if binding_changed:
        row.dir_status = "pending_create"
        row.dir_checked_at = None
    row.check_spec_json = new_spec.to_storage_dict()
    row.spec_version = new_spec_version
    row.updated_by_id = ctx.actor.account_id
    row.updated_by_name = ctx.actor.name
    row.updated_at = utc_now
    session.flush()

    append_operation(
        session,
        OperationEvent(
            occurred_at=utc_now,
            actor=ctx.actor,
            operation=OperationType.UPDATE_MODEL_ARCHITECTURE,
            target=ObjectRef("model_architecture", str(row.arch_id), _clip(row.name, 64)),
            result=OperationResult.SUCCESS,
            failure_category=None,
            context=ctx.audit,
            details=OperationDetails(
                before=AuditValues(
                    arch_slug=row.slug,
                    storage_root_name=before_root,
                    storage_path=_clip_opt(before_path, 512),
                    spec_version=before_spec_version,
                ),
                after=AuditValues(
                    arch_slug=row.slug,
                    storage_root_name=row.storage_root_name,
                    storage_path=_clip_opt(
                        resolve_arch_weights_rel_dir(row.base_rel_dir, row.weights_rel_dir), 512
                    ),
                    spec_version=row.spec_version,
                ),
            ),
        ),
    )
    stats_by_arch = _weight_stats_by_arch(session, readable_roots=None, arch_id=arch_id)
    return _arch_view(
        row,
        roots_by_name=_storage_roots_map(session),
        readable_roots=None,
        stats=stats_by_arch.get(arch_id, (0, 0)),
    )


def retire_architecture(
    session: Session, arch_id: int, *, ctx: WriteContext
) -> ModelArchitectureView:
    """停用模型架构（只改数据库状态，绝不删除物理目录或已有权重记录）。"""
    return _set_architecture_status(session, arch_id, target_status="retired", ctx=ctx)


def reactivate_architecture(
    session: Session, arch_id: int, *, ctx: WriteContext
) -> ModelArchitectureView:
    """重新启用已停用的模型架构。"""
    return _set_architecture_status(session, arch_id, target_status="active", ctx=ctx)


def delete_architecture(
    session: Session, arch_id: int, *, ctx: WriteContext
) -> DeleteModelArchitectureResult:
    """删除无关联权重的模型架构及其核验记录（仅删除平台数据库记录，绝不删除磁盘物理目录与文件）。"""
    utc_now = _utc_moment(ctx.now)
    row = _require_arch_row(session, arch_id, stage="删除模型架构")
    bound_count = int(
        session.scalar(
            select(func.count(ModelWeightRow.weight_id)).where(ModelWeightRow.arch_id == arch_id)
        )
        or 0
    )
    if bound_count > 0:
        raise model_conflict(
            stage="删除模型架构",
            key="arch_id",
            value=str(arch_id),
            rule="model_architecture.has_bound_weights",
            actual=f"模型架构「{row.name}」仍关联 {bound_count} 条权重记录，禁止直接删除",
            expected="先在权重仓库中将关联权重的所属架构改为「独立模型（不绑定架构）」或迁移至其他架构",
        )

    before_slug = row.slug
    before_name = row.name
    before_root = row.storage_root_name
    before_path = resolve_arch_weights_rel_dir(row.base_rel_dir, row.weights_rel_dir)
    before_spec_version = row.spec_version

    deleted_checks = int(
        session.scalar(
            select(func.count(DatasetArchitectureCheckRow.check_id)).where(
                DatasetArchitectureCheckRow.arch_id == arch_id
            )
        )
        or 0
    )
    session.execute(
        delete(DatasetArchitectureCheckRow).where(DatasetArchitectureCheckRow.arch_id == arch_id)
    )
    session.delete(row)
    session.flush()

    append_operation(
        session,
        OperationEvent(
            occurred_at=utc_now,
            actor=ctx.actor,
            operation=OperationType.DELETE_MODEL_ARCHITECTURE,
            target=ObjectRef("model_architecture", str(arch_id), _clip(before_name, 64)),
            result=OperationResult.SUCCESS,
            failure_category=None,
            context=ctx.audit,
            details=OperationDetails(
                before=AuditValues(
                    arch_slug=before_slug,
                    storage_root_name=before_root,
                    storage_path=_clip_opt(before_path, 512),
                    spec_version=before_spec_version,
                ),
                after=AuditValues(),
            ),
        ),
    )
    return DeleteModelArchitectureResult(
        arch_id=arch_id,
        slug=before_slug,
        name=before_name,
        deleted_check_count=deleted_checks,
    )


def _set_architecture_status(
    session: Session,
    arch_id: int,
    *,
    target_status: ArchStatus,
    ctx: WriteContext,
) -> ModelArchitectureView:
    """切换模型架构启用/停用状态并写入对应操作审计日志。"""
    stage = "停用模型架构" if target_status == "retired" else "恢复模型架构"
    utc_now = _utc_moment(ctx.now)
    row = _require_arch_row(session, arch_id, stage=stage)
    if row.status == target_status:
        raise model_conflict(
            stage=stage,
            key="arch_id",
            value=str(arch_id),
            rule="model_architecture.invalid_status_transition",
            actual=f"模型架构当前已处于 {target_status} 状态",
            expected="处于不同状态以执行切换",
        )
    row.status = target_status
    row.updated_by_id = ctx.actor.account_id
    row.updated_by_name = ctx.actor.name
    row.updated_at = utc_now
    session.flush()

    op_type = (
        OperationType.RETIRE_MODEL_ARCHITECTURE
        if target_status == "retired"
        else OperationType.RESTORE_MODEL_ARCHITECTURE
    )
    append_operation(
        session,
        OperationEvent(
            occurred_at=utc_now,
            actor=ctx.actor,
            operation=op_type,
            target=ObjectRef("model_architecture", str(row.arch_id), _clip(row.name, 64)),
            result=OperationResult.SUCCESS,
            failure_category=None,
            context=ctx.audit,
            details=OperationDetails(
                before=AuditValues(arch_slug=row.slug, spec_version=row.spec_version),
                after=AuditValues(
                    arch_slug=row.slug,
                    storage_root_name=row.storage_root_name,
                    storage_path=_clip_opt(
                        resolve_arch_weights_rel_dir(row.base_rel_dir, row.weights_rel_dir), 512
                    ),
                    spec_version=row.spec_version,
                ),
            ),
        ),
    )
    stats_by_arch = _weight_stats_by_arch(session, readable_roots=None, arch_id=arch_id)
    return _arch_view(
        row,
        roots_by_name=_storage_roots_map(session),
        readable_roots=None,
        stats=stats_by_arch.get(arch_id, (0, 0)),
    )


def list_weights(
    session: Session,
    *,
    scope: ActorScope,
    filters: WeightFilter | None = None,
) -> ModelWeightListResult:
    """列出当前账号有权读取的权重台账及汇总计数/大小（严格按 F3 ACL 过滤）。"""
    effective = filters or WeightFilter()
    readable = _effective_readable_roots(session, scope)
    if readable is not None and not readable:
        return ModelWeightListResult(items=(), total_count=0, total_size_bytes=0)

    stmt = select(ModelWeightRow).order_by(
        ModelWeightRow.updated_at.desc(), ModelWeightRow.weight_id.desc()
    )
    if readable is not None:
        stmt = stmt.where(ModelWeightRow.storage_root_name.in_(sorted(readable)))
    if effective.standalone_only:
        if effective.arch_id is not None:
            return ModelWeightListResult(items=(), total_count=0, total_size_bytes=0)
        stmt = stmt.where(ModelWeightRow.arch_id.is_(None))
    elif effective.arch_id is not None:
        stmt = stmt.where(ModelWeightRow.arch_id == effective.arch_id)
    if effective.weight_kind is not None:
        stmt = stmt.where(ModelWeightRow.weight_kind == effective.weight_kind)
    if effective.disk_status is not None:
        stmt = stmt.where(ModelWeightRow.disk_status == effective.disk_status)
    if effective.status is not None:
        stmt = stmt.where(ModelWeightRow.status == effective.status)
    if effective.storage_root_name is not None:
        stmt = stmt.where(ModelWeightRow.storage_root_name == effective.storage_root_name)

    rows = tuple(session.scalars(stmt))
    if effective.search and effective.search.strip():
        needle = effective.search.strip().casefold()
        rows = tuple(
            row
            for row in rows
            if needle in row.name.casefold()
            or needle in row.base_rel_dir.casefold()
            or needle in row.storage_rel_path.casefold()
            or (row.description is not None and needle in row.description.casefold())
        )
    views = _build_weight_views(session, rows, scope=scope)
    total_size = sum(item.size_bytes or 0 for item in views)
    return ModelWeightListResult(items=views, total_count=len(views), total_size_bytes=total_size)


def get_weight(session: Session, weight_id: int, *, scope: ActorScope) -> ModelWeightView:
    """读取单条权重详情；无存储根读权限报 403，不存在报 404。"""
    row = _require_weight_row(session, weight_id, stage="读取模型权重")
    require_root_readable(
        session, row.storage_root_name, account_id=scope.account_id, role=scope.role
    )
    return _build_weight_views(session, (row,), scope=scope)[0]


def _join_weight_rel_path(base_rel_dir: str, storage_rel_path: str) -> str:
    """拼接权重相对目录与一级子目录名（兼容独立模型 base_rel_dir 为空的顶层存放）。"""
    return f"{base_rel_dir}/{storage_rel_path}" if base_rel_dir else storage_rel_path


def _resolve_create_weight_location(
    session: Session, data: CreateWeightInput
) -> tuple[ModelArchitectureRow | None, StorageRootRow, str]:
    """解析手动登记权重的归属架构、可写存储根与基础相对目录（支持绑定架构或独立通用模型）。"""
    if data.arch_id is not None:
        if (data.storage_root_name and data.storage_root_name.strip()) or (
            data.base_rel_dir and data.base_rel_dir.strip()
        ):
            raise model_input_error(
                stage="登记模型权重",
                field="storage_root_name",
                actual="绑定模型架构时存储位置由架构自动派生，不允许额外指定存储根或基础目录",
                expected="清空 storage_root_name/base_rel_dir，或将 arch_id 设为 null 按独立模型登记",
                rule="model_weight.arch_location_override_forbidden",
            )
        arch = _require_arch_row(session, data.arch_id, stage="登记模型权重")
        if arch.status != "active":
            raise model_conflict(
                stage="登记模型权重",
                key="arch_id",
                value=str(data.arch_id),
                rule="model_weight.arch_retired",
                actual="目标模型架构已停用，禁止新增权重登记",
                expected="处于 active 状态的模型架构",
            )
        base_rel_dir = resolve_arch_weights_rel_dir(arch.base_rel_dir, arch.weights_rel_dir)
        if arch.storage_root_name is None or base_rel_dir is None:
            raise model_input_error(
                stage="登记模型权重",
                field="arch_id",
                actual="目标模型架构尚未绑定权重存储根与相对目录",
                expected="先为模型架构配置权重存储根与基础目录",
                rule="model_weight.arch_storage_unbound",
            )
        root = _require_weight_storage_root(
            session,
            arch.storage_root_name,
            stage="登记模型权重",
            field="storage_root_name",
            require_writable=True,
        )
        return arch, root, base_rel_dir

    settings = session.get(ModelSettingsRow, 1)
    raw_root = data.storage_root_name.strip() if data.storage_root_name else None
    root_name = raw_root or (settings.default_storage_root_name if settings is not None else None)
    if not root_name:
        raise model_input_error(
            stage="登记模型权重",
            field="storage_root_name",
            actual="登记独立模型时未指定权重存储根，且尚未配置全局默认权重存储根",
            expected="选择可写的模型权重/混合存储根，或先配置全局默认权重存储根",
            rule="model_weight.standalone_storage_unbound",
        )
    root = _require_weight_storage_root(
        session,
        root_name,
        stage="登记模型权重",
        field="storage_root_name",
        require_writable=True,
    )
    if data.base_rel_dir is not None:
        base_rel_dir = (
            _normalize_optional_rel_dir(
                data.base_rel_dir, stage="登记模型权重", field="base_rel_dir"
            )
            or ""
        )
    else:
        base_rel_dir = (
            settings.default_base_rel_dir
            if settings is not None and settings.default_base_rel_dir
            else ""
        )
    return None, root, base_rel_dir


def create_weight(
    session: Session,
    data: CreateWeightInput,
    *,
    ctx: WriteContext,
    initial_scan: tuple[WeightDiskStatus, int | None, int | None, datetime | None] | None = None,
) -> ModelWeightView:
    """手动登记或占位一条模型权重，校验一级目录名、写权限与唯一性并返回完整落盘路径。"""
    utc_now = _utc_moment(ctx.now)
    arch, root, base_rel_dir = _resolve_create_weight_location(session, data)
    if ctx.actor.account_id is not None:
        require_root_writable(session, root.name, account_id=ctx.actor.account_id, role=ctx.role)

    name = _validate_name(data.name, stage="登记模型权重", field="name")
    rel_path = normalize_weight_dir_name(data.storage_rel_path)
    weight_kind = _validate_weight_kind(data.weight_kind, stage="登记模型权重")
    description = _validate_optional_text(
        data.description,
        stage="登记模型权重",
        field="description",
        max_chars=_MAX_DESCRIPTION_CHARS,
    )
    dataset_ids = _validate_dataset_ids(
        session,
        data.dataset_ids,
        stage="登记模型权重",
        actor_id=ctx.actor.account_id,
        role=ctx.role,
    )

    effective_arch_id = arch.arch_id if arch is not None else None
    _check_weight_uniqueness(
        session,
        arch_id=effective_arch_id,
        name=name,
        storage_root_name=root.name,
        base_rel_dir=base_rel_dir,
        storage_rel_path=rel_path,
        exclude_weight_id=None,
    )

    init_status, init_bytes, init_files, init_checked = (
        initial_scan if initial_scan is not None else ("unchecked", None, None, None)
    )
    row = ModelWeightRow(
        arch_id=effective_arch_id,
        name=name,
        storage_root_name=root.name,
        base_rel_dir=base_rel_dir,
        storage_rel_path=rel_path,
        size_bytes=init_bytes,
        file_count=init_files,
        size_checked_at=init_checked,
        description=description,
        weight_kind=weight_kind,
        dataset_ids_json=list(dataset_ids),
        disk_status=init_status,
        status="active",
        created_by_id=ctx.actor.account_id,
        created_by_name=ctx.actor.name,
        created_at=utc_now,
        updated_by_id=ctx.actor.account_id,
        updated_by_name=ctx.actor.name,
        updated_at=utc_now,
    )
    session.add(row)
    session.flush()

    append_operation(
        session,
        OperationEvent(
            occurred_at=utc_now,
            actor=ctx.actor,
            operation=OperationType.CREATE_MODEL_WEIGHT,
            target=ObjectRef("model_weight", str(row.weight_id), _clip(row.name, 64)),
            result=OperationResult.SUCCESS,
            failure_category=None,
            context=ctx.audit,
            details=OperationDetails(
                before=AuditValues(),
                after=AuditValues(
                    arch_slug=arch.slug if arch is not None else None,
                    storage_root_name=root.name,
                    storage_path=_clip(_join_weight_rel_path(base_rel_dir, rel_path), 512),
                    weight_kind=weight_kind,
                    dataset_ids=dataset_ids[:20] if dataset_ids else None,
                    dataset_count=len(dataset_ids),
                ),
            ),
        ),
    )
    scope = ActorScope(ctx.actor.account_id, ctx.role) if ctx.actor.account_id is not None else None
    return _build_weight_views(session, (row,), scope=scope)[0]


def update_weight(
    session: Session,
    weight_id: int,
    data: UpdateWeightInput,
    *,
    ctx: WriteContext,
) -> ModelWeightView:
    """编辑权重元数据（含解绑为独立模型或切换所属架构），绝不改动磁盘文件。"""
    utc_now = _utc_moment(ctx.now)
    row = _require_weight_row(session, weight_id, stage="更新模型权重")
    before_arch = (
        _require_arch_row(session, row.arch_id, stage="更新模型权重")
        if row.arch_id is not None
        else None
    )
    if ctx.actor.account_id is not None:
        require_root_writable(
            session, row.storage_root_name, account_id=ctx.actor.account_id, role=ctx.role
        )

    before_kind = cast(WeightKind, row.weight_kind)
    before_ds = tuple(row.dataset_ids_json)

    if isinstance(data.arch_id, _UnsetType):
        new_arch = before_arch
    elif data.arch_id is None:
        new_arch = None
    else:
        new_arch = _require_arch_row(session, data.arch_id, stage="更新模型权重")
        if new_arch.status != "active" and data.arch_id != row.arch_id:
            raise model_conflict(
                stage="更新模型权重",
                key="arch_id",
                value=str(data.arch_id),
                rule="model_weight.arch_retired",
                actual="目标模型架构已停用，无法将权重绑定到该架构",
                expected="处于 active 状态的模型架构，或选择独立模型（不绑定架构）",
            )
    new_arch_id = new_arch.arch_id if new_arch is not None else None

    new_name = (
        row.name
        if isinstance(data.name, _UnsetType)
        else _validate_name(data.name, stage="更新模型权重", field="name")
    )
    if new_name != row.name or new_arch_id != row.arch_id:
        _check_weight_uniqueness(
            session,
            arch_id=new_arch_id,
            name=new_name,
            storage_root_name=row.storage_root_name,
            base_rel_dir=row.base_rel_dir,
            storage_rel_path=row.storage_rel_path,
            exclude_weight_id=weight_id,
        )

    new_desc = (
        row.description
        if isinstance(data.description, _UnsetType)
        else _validate_optional_text(
            data.description,
            stage="更新模型权重",
            field="description",
            max_chars=_MAX_DESCRIPTION_CHARS,
        )
    )
    new_kind: WeightKind = (
        before_kind
        if isinstance(data.weight_kind, _UnsetType)
        else _validate_weight_kind(data.weight_kind, stage="更新模型权重")
    )
    new_ds = (
        before_ds
        if isinstance(data.dataset_ids, _UnsetType)
        else _validate_dataset_ids(
            session,
            data.dataset_ids,
            stage="更新模型权重",
            actor_id=ctx.actor.account_id,
            role=ctx.role,
        )
    )
    new_status: WeightStatus = (
        cast(WeightStatus, row.status)
        if isinstance(data.status, _UnsetType)
        else _validate_weight_status(data.status, stage="更新模型权重")
    )

    row.arch_id = new_arch_id
    row.name = new_name
    row.description = new_desc
    row.weight_kind = new_kind
    row.dataset_ids_json = list(new_ds)
    row.status = new_status
    row.updated_by_id = ctx.actor.account_id
    row.updated_by_name = ctx.actor.name
    row.updated_at = utc_now
    session.flush()

    storage_path = _clip(_join_weight_rel_path(row.base_rel_dir, row.storage_rel_path), 512)
    append_operation(
        session,
        OperationEvent(
            occurred_at=utc_now,
            actor=ctx.actor,
            operation=OperationType.UPDATE_MODEL_WEIGHT,
            target=ObjectRef("model_weight", str(row.weight_id), _clip(row.name, 64)),
            result=OperationResult.SUCCESS,
            failure_category=None,
            context=ctx.audit,
            details=OperationDetails(
                before=AuditValues(
                    arch_slug=before_arch.slug if before_arch is not None else None,
                    storage_root_name=row.storage_root_name,
                    storage_path=storage_path,
                    weight_kind=before_kind,
                    dataset_ids=before_ds[:20] if before_ds else None,
                    dataset_count=len(before_ds),
                ),
                after=AuditValues(
                    arch_slug=new_arch.slug if new_arch is not None else None,
                    storage_root_name=row.storage_root_name,
                    storage_path=storage_path,
                    weight_kind=new_kind,
                    dataset_ids=new_ds[:20] if new_ds else None,
                    dataset_count=len(new_ds),
                ),
            ),
        ),
    )
    scope = ActorScope(ctx.actor.account_id, ctx.role) if ctx.actor.account_id is not None else None
    return _build_weight_views(session, (row,), scope=scope)[0]


def set_weight_status(
    session: Session,
    weight_id: int,
    *,
    status: WeightStatus,
    ctx: WriteContext,
) -> ModelWeightView:
    """归档、停用或恢复权重台账状态（严禁物理删除 NAS 磁盘上的任何文件）。"""
    utc_now = _utc_moment(ctx.now)
    target_status = _validate_weight_status(status, stage="变更权重状态")
    row = _require_weight_row(session, weight_id, stage="变更权重状态")
    arch = (
        _require_arch_row(session, row.arch_id, stage="变更权重状态")
        if row.arch_id is not None
        else None
    )
    if ctx.actor.account_id is not None:
        require_root_writable(
            session, row.storage_root_name, account_id=ctx.actor.account_id, role=ctx.role
        )
    if row.status == target_status:
        raise model_conflict(
            stage="变更权重状态",
            key="weight_id",
            value=str(weight_id),
            rule="model_weight.invalid_status_transition",
            actual=f"权重当前已处于 {target_status} 状态",
            expected="切换到不同的权重生命周期状态",
        )
    row.status = target_status
    row.updated_by_id = ctx.actor.account_id
    row.updated_by_name = ctx.actor.name
    row.updated_at = utc_now
    session.flush()

    op_type = (
        OperationType.RESTORE_MODEL_WEIGHT
        if target_status == "active"
        else OperationType.RETIRE_MODEL_WEIGHT
    )
    storage_path = _clip(_join_weight_rel_path(row.base_rel_dir, row.storage_rel_path), 512)
    arch_slug = arch.slug if arch is not None else None
    ds_tuple = tuple(row.dataset_ids_json)
    append_operation(
        session,
        OperationEvent(
            occurred_at=utc_now,
            actor=ctx.actor,
            operation=op_type,
            target=ObjectRef("model_weight", str(row.weight_id), _clip(row.name, 64)),
            result=OperationResult.SUCCESS,
            failure_category=None,
            context=ctx.audit,
            details=OperationDetails(
                before=AuditValues(
                    arch_slug=arch_slug,
                    storage_root_name=row.storage_root_name,
                    storage_path=storage_path,
                    weight_kind=cast(WeightKind, row.weight_kind),
                ),
                after=AuditValues(
                    arch_slug=arch_slug,
                    storage_root_name=row.storage_root_name,
                    storage_path=storage_path,
                    weight_kind=cast(WeightKind, row.weight_kind),
                    dataset_ids=ds_tuple[:20] if ds_tuple else None,
                    dataset_count=len(ds_tuple),
                ),
            ),
        ),
    )
    scope = ActorScope(ctx.actor.account_id, ctx.role) if ctx.actor.account_id is not None else None
    return _build_weight_views(session, (row,), scope=scope)[0]


def list_weights_for_dataset(
    session: Session,
    dataset_id: str,
    *,
    scope: ActorScope,
) -> tuple[ModelWeightView, ...]:
    """按 dataset_ids_json 软引用在 SQLite 内反查指定数据集关联且当前账号有读权限的权重列表。"""
    if not dataset_id:
        return ()
    readable = _effective_readable_roots(session, scope)
    if readable is not None and not readable:
        return ()
    stmt = (
        select(ModelWeightRow)
        .where(
            ModelWeightRow.dataset_ids_json.is_not(None),
            text(
                "CASE WHEN json_type(model_weights.dataset_ids_json) = 'array' "
                "THEN EXISTS ("
                "SELECT 1 FROM json_each(model_weights.dataset_ids_json) "
                "WHERE json_each.value = :target_dataset_id"
                ") ELSE 0 END = 1"
            ).bindparams(target_dataset_id=dataset_id),
        )
        .order_by(ModelWeightRow.updated_at.desc(), ModelWeightRow.weight_id.desc())
    )
    if readable is not None:
        stmt = stmt.where(ModelWeightRow.storage_root_name.in_(sorted(readable)))
    matched = tuple(session.scalars(stmt))
    return _build_weight_views(session, matched, scope=scope)


def get_dataset_model_summary(
    session: Session,
    dataset_id: str,
    *,
    scope: ActorScope,
) -> DatasetModelSummary:
    """供 /datasets/$id 嵌入卡片一次获取关联权重（先验目标数据集可见性）。"""
    require_dataset_visible(session, dataset_id, account_id=scope.account_id, role=scope.role)
    weights = list_weights_for_dataset(session, dataset_id, scope=scope)
    return DatasetModelSummary(dataset_id=dataset_id, weights=weights)


def _load_dataset_names_by_ids(session: Session, dataset_ids: Sequence[str]) -> dict[str, str]:
    """按 500 条分片批量查询已索引数据集的名称映射，消除权重页前端 N+1 查询。"""
    unique = tuple(dict.fromkeys(ds_id for ds_id in dataset_ids if ds_id))
    if not unique:
        return {}
    stmt = text("SELECT dataset_id, name FROM datasets WHERE dataset_id IN :ids").bindparams(
        bindparam("ids", expanding=True)
    )
    names: dict[str, str] = {}
    for start in range(0, len(unique), 500):
        chunk = list(unique[start : start + 500])
        for ds_id, name in session.execute(stmt, {"ids": chunk}).all():
            if isinstance(ds_id, str) and isinstance(name, str) and name:
                names[ds_id] = name
    return names


def _build_weight_views(
    session: Session,
    rows: Sequence[ModelWeightRow],
    *,
    scope: ActorScope | None,
) -> tuple[ModelWeightView, ...]:
    """批量将 ModelWeightRow 转为包含架构名称、完整路径与 ACL 过滤数据集名称映射的视图。"""
    if not rows:
        return ()
    arch_ids = {row.arch_id for row in rows if row.arch_id is not None}
    arches = (
        {
            row.arch_id: row
            for row in session.scalars(
                select(ModelArchitectureRow).where(ModelArchitectureRow.arch_id.in_(arch_ids))
            )
        }
        if arch_ids
        else {}
    )
    roots = _storage_roots_map(session)
    enforced = scope is not None and is_acl_enforced_for_member(
        session, account_id=scope.account_id, role=scope.role
    )
    visible_ds: set[str] | None = None
    all_ds = [ds_id for row in rows for ds_id in row.dataset_ids_json]
    if enforced and scope is not None:
        unique_ds = set(all_ds)
        if unique_ds:
            access = resolve_dataset_access(
                session, unique_ds, account_id=scope.account_id, role=scope.role
            )
            visible_ds = {ds_id for ds_id, sc in access.items() if sc.visible}
        else:
            visible_ds = set()
    # 仅对 ACL 可见的数据集编号批量解析名称，绝不向受限成员泄露禁访数据集名称。
    visible_ds_for_names = [ds_id for ds_id in all_ds if visible_ds is None or ds_id in visible_ds]
    ds_name_map = _load_dataset_names_by_ids(session, visible_ds_for_names)

    views: list[ModelWeightView] = []
    for row in rows:
        arch = arches.get(row.arch_id) if row.arch_id is not None else None
        root = roots.get(row.storage_root_name)
        rel_combined = _join_weight_rel_path(row.base_rel_dir, row.storage_rel_path)
        full_disk = str(Path(root.path) / rel_combined) if root is not None else None
        ds_ids = tuple(
            ds_id for ds_id in row.dataset_ids_json if visible_ds is None or ds_id in visible_ds
        )
        ds_names = {ds_id: ds_name_map[ds_id] for ds_id in ds_ids if ds_id in ds_name_map}
        views.append(
            ModelWeightView(
                weight_id=row.weight_id,
                arch_id=row.arch_id,
                arch_slug=arch.slug if arch is not None else None,
                arch_name=arch.name if arch is not None else None,
                name=row.name,
                storage_root_name=row.storage_root_name,
                base_rel_dir=row.base_rel_dir,
                storage_rel_path=row.storage_rel_path,
                full_disk_path=full_disk,
                size_bytes=row.size_bytes,
                file_count=row.file_count,
                size_checked_at=row.size_checked_at,
                description=row.description,
                weight_kind=cast(WeightKind, row.weight_kind),
                dataset_ids=ds_ids,
                dataset_names=ds_names,
                disk_status=cast(WeightDiskStatus, row.disk_status),
                status=cast(WeightStatus, row.status),
                created_by_id=row.created_by_id,
                created_by_name=row.created_by_name,
                created_at=row.created_at,
                updated_by_id=row.updated_by_id,
                updated_by_name=row.updated_by_name,
                updated_at=row.updated_at,
            )
        )
    return tuple(views)


def _arch_view(
    row: ModelArchitectureRow,
    *,
    roots_by_name: Mapping[str, StorageRootRow],
    readable_roots: frozenset[str] | None,
    stats: tuple[int, int],
) -> ModelArchitectureView:
    """将 ModelArchitectureRow 转为视图，对成员自动屏蔽禁访存储根名称与物理/相对路径。"""
    eff_rel = resolve_arch_weights_rel_dir(row.base_rel_dir, row.weights_rel_dir)
    root_hidden = (
        row.storage_root_name is not None
        and readable_roots is not None
        and row.storage_root_name not in readable_roots
    )
    can_show_path = (
        not root_hidden
        and row.storage_root_name is not None
        and row.storage_root_name in roots_by_name
    )
    full_base = (
        str(Path(roots_by_name[row.storage_root_name].path) / row.base_rel_dir)
        if can_show_path and row.storage_root_name is not None and row.base_rel_dir is not None
        else None
    )
    full_weights = (
        str(Path(roots_by_name[row.storage_root_name].path) / eff_rel)
        if can_show_path and row.storage_root_name is not None and eff_rel is not None
        else None
    )
    return ModelArchitectureView(
        arch_id=row.arch_id,
        slug=row.slug,
        name=row.name,
        description=row.description,
        storage_root_name=None if root_hidden else row.storage_root_name,
        base_rel_dir=None if root_hidden else row.base_rel_dir,
        weights_rel_dir=None if root_hidden else row.weights_rel_dir,
        effective_weights_rel_dir=None if root_hidden else eff_rel,
        full_base_path=full_base,
        full_weights_path=full_weights,
        dir_status=cast(ArchDirStatus, row.dir_status),
        dir_checked_at=row.dir_checked_at,
        check_spec=_parse_stored_check_spec(row.check_spec_json),
        spec_version=row.spec_version,
        status=cast(ArchStatus, row.status),
        weight_count=stats[0],
        total_weight_size_bytes=stats[1],
        created_by_id=row.created_by_id,
        created_by_name=row.created_by_name,
        created_at=row.created_at,
        updated_by_id=row.updated_by_id,
        updated_by_name=row.updated_by_name,
        updated_at=row.updated_at,
    )


def _effective_readable_roots(session: Session, scope: ActorScope | None) -> frozenset[str] | None:
    """成员受 ACL 限制时返回可读根名集合；管理员或未启用动态存储根时返回 None 表示全放行。"""
    if scope is None:
        return None
    if not is_acl_enforced_for_member(session, account_id=scope.account_id, role=scope.role):
        return None
    return readable_root_names(session, account_id=scope.account_id, role=scope.role)


def _weight_stats_by_arch(
    session: Session,
    *,
    readable_roots: frozenset[str] | None,
    arch_id: int | None = None,
) -> dict[int, tuple[int, int]]:
    """按架构统计当前账号可见的权重数量与已知总字节数。"""
    if readable_roots is not None and not readable_roots:
        return {}
    stmt = (
        select(
            ModelWeightRow.arch_id,
            func.count(ModelWeightRow.weight_id),
            func.coalesce(func.sum(ModelWeightRow.size_bytes), 0),
        )
        .where(ModelWeightRow.arch_id.is_not(None))
        .group_by(ModelWeightRow.arch_id)
    )
    if readable_roots is not None:
        stmt = stmt.where(ModelWeightRow.storage_root_name.in_(sorted(readable_roots)))
    if arch_id is not None:
        stmt = stmt.where(ModelWeightRow.arch_id == arch_id)
    return {
        int(aid): (int(cnt), int(total_size or 0))
        for aid, cnt, total_size in session.execute(stmt).all()
        if aid is not None
    }


def _storage_roots_map(session: Session) -> dict[str, StorageRootRow]:
    """查询全部已登记动态存储根映射表。"""
    return {row.name: row for row in session.scalars(select(StorageRootRow))}


def _require_arch_row(session: Session, arch_id: int, *, stage: str) -> ModelArchitectureRow:
    """按主键读取架构行；不存在报 404。"""
    row = session.get(ModelArchitectureRow, arch_id)
    if row is None:
        raise model_not_found(
            stage=stage,
            key="arch_id",
            value=str(arch_id),
            actual=f"模型架构 #{arch_id} 不存在",
        )
    return row


def _require_weight_row(session: Session, weight_id: int, *, stage: str) -> ModelWeightRow:
    """按主键读取权重行；不存在报 404。"""
    row = session.get(ModelWeightRow, weight_id)
    if row is None:
        raise model_not_found(
            stage=stage,
            key="weight_id",
            value=str(weight_id),
            actual=f"模型权重 #{weight_id} 不存在",
        )
    return row


def _require_weight_storage_root(
    session: Session,
    root_name: str,
    *,
    stage: str,
    field: str,
    require_writable: bool,
) -> StorageRootRow:
    """校验存储根存在、用途允许存放模型权重（model_weights/mixed），并按需校验可写。"""
    root = session.get(StorageRootRow, root_name)
    if root is None:
        raise model_input_error(
            stage=stage,
            field=field,
            actual=f"存储根「{root_name}」不存在",
            expected="已登记的动态存储根名称",
            rule="model_registry.storage_root_missing",
        )
    if root.usage_kind not in _WEIGHT_USAGES:
        raise model_input_error(
            stage=stage,
            field=field,
            actual=f"存储根「{root_name}」用途为 {root.usage_kind}，不允许存放模型权重",
            expected="usage_kind 为 model_weights 或 mixed 的存储根",
            rule="model_registry.storage_root_usage_invalid",
        )
    if require_writable and not root.writable:
        raise model_input_error(
            stage=stage,
            field=field,
            actual=f"存储根「{root_name}」为只读，无法作为权重写入目标",
            expected="writable=True 的存储根",
            rule="model_registry.storage_root_readonly",
        )
    return root


def _resolve_create_check_spec(session: Session, data: CreateArchitectureInput) -> CheckSpec:
    """按克隆源架构 -> 预置模板 -> 显式配置 -> 默认规范的顺序确定新建架构的 CheckSpec。"""
    if data.clone_from_arch_id is not None and data.template_id is not None:
        raise model_input_error(
            stage="创建模型架构",
            field="template_id",
            actual="不能同时指定 clone_from_arch_id 与 template_id",
            expected="仅选择从已有架构克隆或从预置模板创建之一",
        )
    if data.clone_from_arch_id is not None:
        source = _require_arch_row(session, data.clone_from_arch_id, stage="克隆模型架构")
        base_spec = _parse_stored_check_spec(source.check_spec_json)
        if data.check_spec is None:
            return base_spec
        return _validate_check_spec(data.check_spec, stage="创建模型架构")
    if data.template_id is not None:
        template = get_template(data.template_id)
        if template is None:
            raise model_input_error(
                stage="创建模型架构",
                field="template_id",
                actual=f"预置模板「{data.template_id}」不存在",
                expected="有效的内置模板标识",
            )
        if data.check_spec is None:
            return template.check_spec
        return _validate_check_spec(data.check_spec, stage="创建模型架构")
    if data.check_spec is not None:
        return _validate_check_spec(data.check_spec, stage="创建模型架构")
    return CheckSpec()


def _resolve_create_storage_binding(
    session: Session, slug: str, data: CreateArchitectureInput
) -> tuple[str | None, str | None, str | None]:
    """解析新建架构的存储根、基础目录与权重子目录绑定（支持留空或继承全局默认权重根）。"""
    settings = session.get(ModelSettingsRow, 1)
    raw_root = data.storage_root_name.strip() if data.storage_root_name else None
    if raw_root == "":
        raw_root = None
    base_rel = _normalize_optional_rel_dir(
        data.base_rel_dir, stage="创建模型架构", field="base_rel_dir"
    )
    weights_rel = _normalize_optional_rel_dir(
        data.weights_rel_dir, stage="创建模型架构", field="weights_rel_dir"
    )

    if raw_root is None:
        if (
            data.inherit_default_storage
            and settings is not None
            and settings.default_storage_root_name
        ):
            raw_root = settings.default_storage_root_name
            if base_rel is None:
                base_rel = _default_arch_base_rel(settings.default_base_rel_dir, slug)
        else:
            if base_rel is not None or weights_rel is not None:
                raise model_input_error(
                    stage="创建模型架构",
                    field="storage_root_name",
                    actual="配置目录路径前必须先绑定存储根",
                    expected="指定合法存储根或清空目录路径",
                )
            return None, None, None
    elif base_rel is None:
        default_prefix = settings.default_base_rel_dir if settings is not None else None
        base_rel = _default_arch_base_rel(default_prefix, slug)
    return raw_root, base_rel, weights_rel


def _resolve_update_storage_binding(
    session: Session,
    row: ModelArchitectureRow,
    data: UpdateArchitectureInput,
) -> tuple[str | None, str | None, str | None, bool]:
    """解析编辑架构后的存储根与目录绑定，并返回是否触发目录变更。"""
    new_root = (
        row.storage_root_name
        if isinstance(data.storage_root_name, _UnsetType)
        else (data.storage_root_name.strip() or None if data.storage_root_name else None)
    )
    new_base = (
        row.base_rel_dir
        if isinstance(data.base_rel_dir, _UnsetType)
        else _normalize_optional_rel_dir(
            data.base_rel_dir, stage="更新模型架构", field="base_rel_dir"
        )
    )
    new_weights = (
        row.weights_rel_dir
        if isinstance(data.weights_rel_dir, _UnsetType)
        else _normalize_optional_rel_dir(
            data.weights_rel_dir, stage="更新模型架构", field="weights_rel_dir"
        )
    )

    if new_root is None:
        # 解绑存储根时同步清空关联目录，避免悬空相对路径。
        new_base = None
        new_weights = None
    elif new_base is None:
        if isinstance(data.base_rel_dir, _UnsetType):
            settings = session.get(ModelSettingsRow, 1)
            default_prefix = (
                settings.default_base_rel_dir
                if settings is not None and settings.default_storage_root_name == new_root
                else None
            )
            new_base = _default_arch_base_rel(default_prefix, row.slug)
        else:
            raise model_input_error(
                stage="更新模型架构",
                field="base_rel_dir",
                actual="已绑定存储根的架构不允许将 base_rel_dir 置空",
                expected="提供非空相对基础目录路径",
            )

    changed = (new_root, new_base, new_weights) != (
        row.storage_root_name,
        row.base_rel_dir,
        row.weights_rel_dir,
    )
    return new_root, new_base, new_weights, changed


def _default_arch_base_rel(default_prefix: str | None, slug: str) -> str:
    """结合全局默认相对前缀与架构 slug 生成默认架构目录相对路径。"""
    if default_prefix:
        return f"{default_prefix}/{slug}"
    return slug


def _check_arch_uniqueness(
    session: Session,
    *,
    slug: str | None,
    name: str,
    exclude_arch_id: int | None,
) -> None:
    """校验模型架构 slug 与显示名全局唯一。"""
    if slug is not None:
        dup_slug = session.scalar(
            select(ModelArchitectureRow.arch_id).where(ModelArchitectureRow.slug == slug)
        )
        if dup_slug is not None and dup_slug != exclude_arch_id:
            raise model_conflict(
                stage="模型架构唯一性校验",
                key="slug",
                value=slug,
                rule="model_architecture.duplicate_slug",
                actual=f"架构标识「{slug}」已被使用",
                expected="全局唯一的架构 slug",
            )
    dup_name = session.scalar(
        select(ModelArchitectureRow.arch_id).where(ModelArchitectureRow.name == name)
    )
    if dup_name is not None and dup_name != exclude_arch_id:
        raise model_conflict(
            stage="模型架构唯一性校验",
            key="name",
            value=name,
            rule="model_architecture.duplicate_name",
            actual=f"架构显示名「{name}」已存在",
            expected="全局唯一的架构显示名",
        )


def _check_arch_dir_overlap(
    session: Session,
    *,
    storage_root_name: str,
    base_rel_dir: str | None,
    exclude_arch_id: int | None,
    stage: str,
) -> None:
    """校验同一存储根下任意两个架构的 base_rel_dir 既不重复也不互为父子嵌套。"""
    if base_rel_dir is None:
        return
    target_parts = PurePosixPath(base_rel_dir).parts
    others = session.scalars(
        select(ModelArchitectureRow).where(
            ModelArchitectureRow.storage_root_name == storage_root_name
        )
    )
    for other in others:
        if exclude_arch_id is not None and other.arch_id == exclude_arch_id:
            continue
        if other.base_rel_dir is None:
            continue
        other_parts = PurePosixPath(other.base_rel_dir).parts
        shorter = min(len(target_parts), len(other_parts))
        if target_parts[:shorter] == other_parts[:shorter]:
            raise model_conflict(
                stage=stage,
                key="base_rel_dir",
                value=base_rel_dir,
                rule="model_architecture.directory_overlap",
                actual=(
                    f"同存储根「{storage_root_name}」下的目录「{base_rel_dir}」"
                    f"与架构「{other.name}」的目录「{other.base_rel_dir}」重复或存在父子嵌套"
                ),
                expected="同存储根内互不重复且互不嵌套的独立目录",
            )


def _check_weight_uniqueness(
    session: Session,
    *,
    arch_id: int | None,
    name: str,
    storage_root_name: str,
    base_rel_dir: str,
    storage_rel_path: str,
    exclude_weight_id: int | None,
) -> None:
    """校验同架构（或独立模型范围）下权重名唯一、同物理位置唯一。"""
    arch_cond = (
        ModelWeightRow.arch_id.is_(None) if arch_id is None else ModelWeightRow.arch_id == arch_id
    )
    dup_name = session.scalar(
        select(ModelWeightRow.weight_id).where(arch_cond, ModelWeightRow.name == name)
    )
    if dup_name is not None and dup_name != exclude_weight_id:
        raise model_conflict(
            stage="权重唯一性校验",
            key="name",
            value=name,
            rule="model_weight.duplicate_name",
            actual=(
                f"独立模型中已存在名为「{name}」的权重记录"
                if arch_id is None
                else f"该模型架构下已存在名为「{name}」的权重记录"
            ),
            expected="独立模型范围内唯一的权重名称"
            if arch_id is None
            else "同架构下唯一的权重名称",
        )
    dup_loc = session.scalar(
        select(ModelWeightRow.weight_id).where(
            ModelWeightRow.storage_root_name == storage_root_name,
            ModelWeightRow.base_rel_dir == base_rel_dir,
            ModelWeightRow.storage_rel_path == storage_rel_path,
        )
    )
    if dup_loc is not None and dup_loc != exclude_weight_id:
        loc_text = _join_weight_rel_path(base_rel_dir, storage_rel_path)
        raise model_conflict(
            stage="权重唯一性校验",
            key="storage_rel_path",
            value=storage_rel_path,
            rule="model_weight.duplicate_location",
            actual=f"物理位置「{storage_root_name}:{loc_text}」已登记过权重",
            expected="尚未登记的独立一级权重目录",
        )


def _validate_slug(raw: str) -> str:
    """校验架构不可变 slug 格式。"""
    cleaned = raw.strip()
    if not _SLUG_RE.fullmatch(cleaned):
        raise model_input_error(
            stage="创建模型架构",
            field="slug",
            actual="架构 slug 不符合格式要求",
            expected="1-64 位小写字母开头，仅含小写字母、数字、下划线或连字符（[a-z][a-z0-9_-]{0,63}）",
        )
    return cleaned


def _validate_name(raw: str, *, stage: str, field: str) -> str:
    """校验 1-64 字符的规范展示名。"""
    cleaned = raw.strip()
    if not is_display_name(cleaned):
        raise model_input_error(
            stage=stage,
            field=field,
            actual="名称为空、过长或包含非法控制字符",
            expected="1-64 字符且不含首尾空白与控制字符的名称",
        )
    return cleaned


def _validate_optional_text(
    raw: str | None, *, stage: str, field: str, max_chars: int
) -> str | None:
    """校验可选说明/备注文本长度与控制字符。"""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if len(cleaned) > max_chars or "\x00" in cleaned:
        raise model_input_error(
            stage=stage,
            field=field,
            actual=f"文本超过长度上限（>{max_chars} 字符）或包含 NUL 字符",
            expected=f"不超过 {max_chars} 字符的有效文本",
        )
    return cleaned


def _normalize_optional_rel_dir(raw: str | None, *, stage: str, field: str) -> str | None:
    """复用存储访问层的相对路径规范化逻辑，空文本归一化为 None。"""
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    try:
        return normalize_ignore_rel_path(cleaned)
    except Exception as error:
        raise model_input_error(
            stage=stage,
            field=field,
            actual="目录相对路径非法（包含前导斜杠、反斜杠、.. 或控制字符）",
            expected="不含前导 /、.. 或控制字符的规范 POSIX 相对路径",
        ) from error


def _validate_check_spec(raw: CheckSpec | dict[str, object], *, stage: str) -> CheckSpec:
    """严格校验 CheckSpec 规则结构。"""
    if isinstance(raw, CheckSpec):
        return raw
    try:
        return CheckSpec.model_validate(raw)
    except ValidationError as error:
        raise model_input_error(
            stage=stage,
            field="check_spec",
            actual="检测规范配置不符合 CheckSpec 契约",
            expected="合法的 LeRobot 检测阈值与人工复核清单结构",
        ) from error


def _parse_stored_check_spec(raw: dict[str, object]) -> CheckSpec:
    """从数据库持久化 JSON 还原 CheckSpec（兼容历史空对象占位行）。"""
    try:
        return CheckSpec.model_validate(raw)
    except ValidationError:
        return CheckSpec()


def _validate_weight_kind(raw: str, *, stage: str) -> WeightKind:
    """校验权重类别枚举。"""
    if raw not in _VALID_WEIGHT_KINDS:
        raise model_input_error(
            stage=stage,
            field="weight_kind",
            actual=f"不支持的权重类型：{raw}",
            expected="base / pretrain / posttrain / teacher / other 之一",
        )
    return cast(WeightKind, raw)


def _validate_weight_status(raw: str, *, stage: str) -> WeightStatus:
    """校验权重生命周期状态枚举。"""
    if raw not in _VALID_WEIGHT_STATUSES:
        raise model_input_error(
            stage=stage,
            field="status",
            actual=f"不支持的权重状态：{raw}",
            expected="active / archived / retired 之一",
        )
    return cast(WeightStatus, raw)


def _validate_dataset_ids(
    session: Session,
    raw_ids: Iterable[str],
    *,
    stage: str,
    actor_id: int | None,
    role: str | None,
) -> tuple[str, ...]:
    """去重保序校验关联数据集编号，并对受 ACL 约束的成员验证目标数据集可见性。"""
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw in raw_ids:
        item = raw.strip()
        if (
            not item
            or len(item) > 256
            or any(ch.isspace() for ch in item)
            or "/" in item
            or "\\" in item
            or "\x00" in item
            or _has_control_chars(item)
        ):
            raise model_input_error(
                stage=stage,
                field="dataset_ids",
                actual="关联数据集编号包含空白、路径分隔符或非法控制字符",
                expected="非空且不含空白或路径分隔符的永久数据集编号",
            )
        if item not in seen:
            seen.add(item)
            cleaned.append(item)
    if (
        cleaned
        and actor_id is not None
        and is_acl_enforced_for_member(session, account_id=actor_id, role=role)
    ):
        for ds_id in _load_dataset_names_by_ids(session, cleaned):
            require_dataset_visible(session, ds_id, account_id=actor_id, role=role)
    return tuple(cleaned)


def _utc_moment(now: datetime) -> datetime:
    """将注入时钟统一转换为 aware UTC。"""
    try:
        return ensure_utc(now)
    except (TypeError, ValueError, OverflowError) as error:
        raise model_input_error(
            stage="时间校验",
            field="now",
            actual="时间参数缺少时区信息或越界",
            expected="带有效时区的 aware UTC 时刻",
        ) from error


def _has_control_chars(value: str) -> bool:
    """检查字符串中是否包含 Cc/Cf/Cs 控制或代理字符。"""
    return any(unicodedata.category(ch) in _FORBIDDEN_UNICODE_CATEGORIES for ch in value)


def _clip(value: str, limit: int) -> str:
    """按字符上限截断审计展示字符串。"""
    return value if len(value) <= limit else value[:limit]


def _clip_opt(value: str | None, limit: int) -> str | None:
    """截断可选审计字符串，空串转为 None。"""
    if value is None or not value:
        return None
    return _clip(value, limit)

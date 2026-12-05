"""存储扫描动态忽略项与路径变更迁移单的纯数据库管理（Platform v2 M0）。

提供：
- DynamicExclusionProvider 协议及数据库实现，供扫描器查询某存储根下的动态忽略路径；
- storage_scan_ignores 的纯 DB 增删查（含规范化校验与重复冲突报错）；
- storage_root_path_migrations 的写入、链式合并（A→B→C 合并为 A→C，回退 A 标记 dismissed）与状态流转。
"""

import posixpath
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from rdp.infra.config import PlatformConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.db.validation import invalid_field
from rdp.infra.diagnostics import (
    ConflictError,
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
)
from rdp.infra.timeutil import ensure_utc
from rdp.storage_access.models import (
    PathMigrationStatus,
    StorageRootPathMigrationRow,
    StorageRootRow,
    StorageScanIgnoreRow,
)
from rdp.storage_access.reserved import normalize_ignore_rel_path


@dataclass(frozen=True)
class StorageScanIgnore:
    """单条动态扫描忽略记录的不可变快照。"""

    ignore_id: int
    storage_root_name: str
    rel_path: str
    created_at: datetime
    created_by_account_id: int | None

    @classmethod
    def from_row(cls, row: StorageScanIgnoreRow) -> "StorageScanIgnore":
        """将 ORM 行转换为冻结值对象。"""
        return cls(
            ignore_id=row.ignore_id,
            storage_root_name=row.storage_root_name,
            rel_path=row.rel_path,
            created_at=row.created_at,
            created_by_account_id=row.created_by_account_id,
        )


@dataclass(frozen=True)
class StorageRootPathMigration:
    """存储根路径迁移单的不可变快照。"""

    migration_id: int
    storage_root_name: str
    old_path: str
    new_path: str
    status: PathMigrationStatus
    created_at: datetime
    resolved_at: datetime | None

    @classmethod
    def from_row(cls, row: StorageRootPathMigrationRow) -> "StorageRootPathMigration":
        """将 ORM 行转换为冻结值对象。"""
        return cls(
            migration_id=row.migration_id,
            storage_root_name=row.storage_root_name,
            old_path=row.old_path,
            new_path=row.new_path,
            status=PathMigrationStatus(row.status),
            created_at=row.created_at,
            resolved_at=row.resolved_at,
        )


class DynamicExclusionProvider(Protocol):
    """扫描链路消费动态忽略路径的只读协议，解耦扫描器与底层数据库会话。"""

    def ignored_rel_paths(self, root_name: str) -> frozenset[str]:
        """返回指定存储根下规范化后的全部忽略相对路径集合。"""
        ...

    def is_ignored(self, root_name: str, rel_path: str) -> bool:
        """判断指定存储根下的相对路径是否命中忽略项（含其子路径）。"""
        ...


class DatabaseExclusionProvider:
    """基于 storage_scan_ignores 表的实时只读忽略提供器。"""

    def __init__(self, engine: Engine) -> None:
        if engine.dialect.name != "sqlite":
            raise DefectError()
        self._engine = engine

    def ignored_rel_paths(self, root_name: str) -> frozenset[str]:
        """实时查询指定存储根的忽略相对路径集合。"""
        with session_scope(self._engine, read_only=True) as session:
            return frozenset(
                item.rel_path for item in list_scan_ignores(session, root_name=root_name)
            )

    def is_ignored(self, root_name: str, rel_path: str) -> bool:
        """判断相对路径自身或其任意上层目录是否已被登记为忽略。"""
        normalized = normalize_ignore_rel_path(rel_path)
        ignored = self.ignored_rel_paths(root_name)
        return any(
            normalized == prefix or normalized.startswith(prefix + "/") for prefix in ignored
        )


def _utc_moment(now: datetime) -> datetime:
    """将注入时刻规范为 aware UTC，拒绝无时区时间。"""
    try:
        return ensure_utc(now)
    except (TypeError, ValueError, OverflowError) as error:
        raise invalid_field("now", "带有效时区的 UTC 时刻") from error


def _normalize_abs_path(raw: str, field: str) -> str:
    """校验并词法规范化存储根绝对路径（不访问文件系统）。"""
    stripped = raw.strip()
    if not stripped:
        raise invalid_field(field, "不含 NUL 或 .. 的绝对路径")
    candidate = Path(stripped)
    try:
        PlatformConfig.validate_state_dir(candidate)
    except ValueError as error:
        raise invalid_field(field, "不含 NUL 或 .. 的绝对路径") from error
    return posixpath.normpath(stripped)


def _conflict(
    stage: str, key: str, value: str, rule: str, actual: str, expected: str
) -> ConflictError:
    """构造统一的四类冲突诊断。"""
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
                consequence="本次操作未提交",
                next_step="检查现有记录后再重试",
            ),
        )
    )


def list_scan_ignores(
    session: Session, *, root_name: str | None = None
) -> tuple[StorageScanIgnore, ...]:
    """查询扫描忽略列表，可按存储根筛选，按存储根名与相对路径升序返回。"""
    stmt = select(StorageScanIgnoreRow).order_by(
        StorageScanIgnoreRow.storage_root_name,
        StorageScanIgnoreRow.rel_path,
        StorageScanIgnoreRow.ignore_id,
    )
    if root_name is not None:
        stmt = stmt.where(StorageScanIgnoreRow.storage_root_name == root_name)
    return tuple(StorageScanIgnore.from_row(row) for row in session.scalars(stmt))


def add_scan_ignore(
    session: Session,
    *,
    root_name: str,
    rel_path: str,
    created_by_account_id: int | None,
    now: datetime,
) -> StorageScanIgnore:
    """新增一条存储扫描忽略项；路径自动规范化，同一根下重复路径报 ConflictError。"""
    utc_now = _utc_moment(now)
    if session.get(StorageRootRow, root_name) is None:
        raise invalid_field("storage_root_name", "已登记的存储根名称")
    normalized = normalize_ignore_rel_path(rel_path)
    duplicate = session.scalar(
        select(StorageScanIgnoreRow).where(
            StorageScanIgnoreRow.storage_root_name == root_name,
            StorageScanIgnoreRow.rel_path == normalized,
        )
    )
    if duplicate is not None:
        raise _conflict(
            stage="存储扫描忽略",
            key="rel_path",
            value=f"{root_name}:{normalized}",
            rule="同一存储根下忽略相对路径不得重复",
            actual="该相对路径已在忽略列表中",
            expected="尚未登记的规范相对路径",
        )
    row = StorageScanIgnoreRow(
        storage_root_name=root_name,
        rel_path=normalized,
        created_at=utc_now,
        created_by_account_id=created_by_account_id,
    )
    session.add(row)
    session.flush()
    return StorageScanIgnore.from_row(row)


def remove_scan_ignore(session: Session, *, ignore_id: int) -> StorageScanIgnore:
    """按 ignore_id 删除一条扫描忽略项，并返回删除前快照；不存在报 InputError。"""
    row = session.get(StorageScanIgnoreRow, ignore_id)
    if row is None:
        raise invalid_field("ignore_id", "存在的扫描忽略记录编号")
    snapshot = StorageScanIgnore.from_row(row)
    session.delete(row)
    session.flush()
    return snapshot


def remove_scan_ignore_by_path(
    session: Session, *, root_name: str, rel_path: str
) -> StorageScanIgnore:
    """按存储根名与规范化相对路径删除一条扫描忽略项；不存在报 InputError。"""
    normalized = normalize_ignore_rel_path(rel_path)
    row = session.scalar(
        select(StorageScanIgnoreRow).where(
            StorageScanIgnoreRow.storage_root_name == root_name,
            StorageScanIgnoreRow.rel_path == normalized,
        )
    )
    if row is None:
        raise invalid_field("rel_path", "该存储根下已登记的忽略相对路径")
    snapshot = StorageScanIgnore.from_row(row)
    session.delete(row)
    session.flush()
    return snapshot


def record_path_migration(
    session: Session,
    *,
    root_name: str,
    old_path: str,
    new_path: str,
    now: datetime,
) -> StorageRootPathMigration | None:
    """记录存储根路径变更并维护单一 pending 迁移单的合并与回退语义。

    - 若规范化后 old_path == new_path，返回 None 且不写库；
    - 若当前已有 pending 记录 A→B：
      - 新路径回到 A（回退原路径），则将原记录标记为 dismissed 并写入 resolved_at；
      - 新路径为 C（C != A），则直接就地合并为 A→C，保留原始 old_path 与 created_at；
    - 否则新建一条 pending 迁移记录。
    """
    utc_now = _utc_moment(now)
    if session.get(StorageRootRow, root_name) is None:
        raise invalid_field("storage_root_name", "已登记的存储根名称")
    old_norm = _normalize_abs_path(old_path, "old_path")
    new_norm = _normalize_abs_path(new_path, "new_path")
    if old_norm == new_norm:
        return None

    pending = session.scalar(
        select(StorageRootPathMigrationRow).where(
            StorageRootPathMigrationRow.storage_root_name == root_name,
            StorageRootPathMigrationRow.status == PathMigrationStatus.PENDING.value,
        )
    )
    if pending is not None:
        if new_norm == pending.old_path:
            # 路径回退至最初起点 A，不再需要批量改写导航链接，直接将挂起迁移单置为 dismissed。
            pending.status = PathMigrationStatus.DISMISSED.value
            pending.resolved_at = utc_now
        else:
            # 链式改径 A→B→C 合并为 A→C，避免历史导航链接经过已失效的中间路径 B。
            pending.new_path = new_norm
        session.flush()
        return StorageRootPathMigration.from_row(pending)

    row = StorageRootPathMigrationRow(
        storage_root_name=root_name,
        old_path=old_norm,
        new_path=new_norm,
        status=PathMigrationStatus.PENDING.value,
        created_at=utc_now,
        resolved_at=None,
    )
    session.add(row)
    session.flush()
    return StorageRootPathMigration.from_row(row)


def list_pending_path_migrations(
    session: Session, *, root_name: str | None = None
) -> tuple[StorageRootPathMigration, ...]:
    """列出所有仍处于 pending 状态的存储根路径迁移单，按编号升序。"""
    stmt = (
        select(StorageRootPathMigrationRow)
        .where(StorageRootPathMigrationRow.status == PathMigrationStatus.PENDING.value)
        .order_by(StorageRootPathMigrationRow.migration_id)
    )
    if root_name is not None:
        stmt = stmt.where(StorageRootPathMigrationRow.storage_root_name == root_name)
    return tuple(StorageRootPathMigration.from_row(row) for row in session.scalars(stmt))


def get_pending_path_migration(
    session: Session, *, root_name: str
) -> StorageRootPathMigration | None:
    """读取单个存储根当前的 pending 路径迁移单；无挂起迁移返回 None。"""
    row = session.scalar(
        select(StorageRootPathMigrationRow).where(
            StorageRootPathMigrationRow.storage_root_name == root_name,
            StorageRootPathMigrationRow.status == PathMigrationStatus.PENDING.value,
        )
    )
    return None if row is None else StorageRootPathMigration.from_row(row)


def mark_path_migration_applied(
    session: Session, *, migration_id: int, now: datetime
) -> StorageRootPathMigration:
    """将 pending 迁移单标记为 applied；已终结的记录报 ConflictError。"""
    return _resolve_path_migration(
        session,
        migration_id=migration_id,
        target_status=PathMigrationStatus.APPLIED,
        now=now,
    )


def dismiss_path_migration(
    session: Session, *, migration_id: int, now: datetime
) -> StorageRootPathMigration:
    """将 pending 迁移单标记为 dismissed；已终结的记录报 ConflictError。"""
    return _resolve_path_migration(
        session,
        migration_id=migration_id,
        target_status=PathMigrationStatus.DISMISSED,
        now=now,
    )


def _resolve_path_migration(
    session: Session,
    *,
    migration_id: int,
    target_status: PathMigrationStatus,
    now: datetime,
) -> StorageRootPathMigration:
    """统一校验并推进 pending 路径迁移单至终态。"""
    utc_now = _utc_moment(now)
    row = session.get(StorageRootPathMigrationRow, migration_id)
    if row is None:
        raise invalid_field("migration_id", "存在的路径迁移单编号")
    if row.status != PathMigrationStatus.PENDING.value:
        raise _conflict(
            stage="存储路径迁移",
            key="migration_id",
            value=str(migration_id),
            rule="仅 pending 状态的迁移单可流转至终态",
            actual=f"当前状态为 {row.status}",
            expected=PathMigrationStatus.PENDING.value,
        )
    row.status = target_status.value
    row.resolved_at = utc_now
    session.flush()
    return StorageRootPathMigration.from_row(row)

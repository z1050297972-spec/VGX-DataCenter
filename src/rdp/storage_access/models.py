"""纯数据库存储访问领域表声明与冻结值对象（Platform v2 M0）。

本模块只声明 SQLAlchemy ORM 表模型与不可变值对象，不访问系统挂载表、文件系统或上层业务。
表结构由 0024 统一迁移创建，导入本模块仅登记共享 MetaData。
"""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from rdp.infra.config import StorageRootConfig
from rdp.infra.db.models import Base
from rdp.infra.db.utc import UTCDateTime


class StorageUsageKind(StrEnum):
    """存储根业务用途分类。"""

    DATASET = "dataset"
    MODEL_WEIGHTS = "model_weights"
    MIXED = "mixed"


class StoragePermission(StrEnum):
    """成员对单个存储根的访问权限级别。"""

    NONE = "none"
    READ = "read"
    READ_WRITE = "read_write"


class PathMigrationStatus(StrEnum):
    """存储根路径变更迁移记录的状态。"""

    PENDING = "pending"
    APPLIED = "applied"
    DISMISSED = "dismissed"


class StorageRootRow(Base):
    """动态登记的存储根表；支持纯路径、本地 ext4 UUID 与 NFS 三种挂载识别方式。"""

    __tablename__ = "storage_roots"
    __table_args__ = (
        CheckConstraint("length(name) BETWEEN 1 AND 64 AND length(path) > 0", name="identity"),
        CheckConstraint("mount_point IS NULL OR length(mount_point) > 0", name="mount_point"),
        CheckConstraint("writable IN (0,1)", name="writable"),
        CheckConstraint("NOT (uuid IS NOT NULL AND nfs_export IS NOT NULL)", name="source"),
        CheckConstraint(
            "(uuid IS NULL OR length(uuid) > 0) AND (nfs_export IS NULL OR length(nfs_export) > 0)",
            name="source_nonempty",
        ),
        CheckConstraint(
            "usage_kind IN ('dataset','model_weights','mixed')",
            name="usage_kind",
        ),
        CheckConstraint(
            "default_member_permission IN ('none','read','read_write')",
            name="default_member_permission",
        ),
        # 只读存储根的默认成员权限不能设为读写，与运行时只读拦截保持一致。
        CheckConstraint(
            "writable = 1 OR default_member_permission != 'read_write'",
            name="writable_default_perm",
        ),
    )

    name: Mapped[str] = mapped_column(Text, primary_key=True)
    path: Mapped[str] = mapped_column(Text, unique=True, nullable=False)
    mount_point: Mapped[str | None] = mapped_column(Text, nullable=True)
    uuid: Mapped[str | None] = mapped_column(Text, nullable=True)
    nfs_export: Mapped[str | None] = mapped_column(Text, nullable=True)
    writable: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    usage_kind: Mapped[str] = mapped_column(
        Text, nullable=False, default=StorageUsageKind.DATASET.value
    )
    default_member_permission: Mapped[str] = mapped_column(
        Text, nullable=False, default=StoragePermission.READ.value
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class StorageRootPermissionRow(Base):
    """账号对存储根的显式权限覆盖；删除账号或存储根时级联清理。"""

    __tablename__ = "storage_root_permissions"
    __table_args__ = (
        CheckConstraint("permission IN ('none','read','read_write')", name="permission"),
        Index("ix_storage_root_permissions_storage_root_name", "storage_root_name"),
    )

    account_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("accounts.account_id", ondelete="CASCADE"), primary_key=True
    )
    storage_root_name: Mapped[str] = mapped_column(
        Text, ForeignKey("storage_roots.name", ondelete="CASCADE"), primary_key=True
    )
    permission: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_by_account_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("accounts.account_id", ondelete="SET NULL"), nullable=True
    )


class StorageScanIgnoreRow(Base):
    """存储根扫描时的动态忽略相对路径表；删除存储根时级联清理。"""

    __tablename__ = "storage_scan_ignores"
    __table_args__ = (
        CheckConstraint("length(rel_path) > 0", name="rel_path"),
        UniqueConstraint(
            "storage_root_name", "rel_path", name="uq_storage_scan_ignores_root_rel_path"
        ),
        {"sqlite_autoincrement": True},
    )

    ignore_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    storage_root_name: Mapped[str] = mapped_column(
        Text, ForeignKey("storage_roots.name", ondelete="CASCADE"), nullable=False
    )
    rel_path: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    created_by_account_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("accounts.account_id", ondelete="SET NULL"), nullable=True
    )


class StorageRootPathMigrationRow(Base):
    """存储根路径变更迁移单；每个存储根同一时刻至多有一条 pending 迁移。"""

    __tablename__ = "storage_root_path_migrations"
    __table_args__ = (
        CheckConstraint(
            "length(old_path) > 0 AND length(new_path) > 0 AND old_path != new_path",
            name="paths",
        ),
        CheckConstraint("status IN ('pending','applied','dismissed')", name="status"),
        CheckConstraint(
            "(status = 'pending' AND resolved_at IS NULL) OR "
            "(status != 'pending' AND resolved_at IS NOT NULL)",
            name="resolved",
        ),
        Index(
            "ix_storage_root_path_migrations_pending",
            "storage_root_name",
            unique=True,
            sqlite_where=text("status = 'pending'"),
        ),
        {"sqlite_autoincrement": True},
    )

    migration_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    storage_root_name: Mapped[str] = mapped_column(
        Text, ForeignKey("storage_roots.name", ondelete="CASCADE"), nullable=False
    )
    old_path: Mapped[str] = mapped_column(Text, nullable=False)
    new_path: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)


@dataclass(frozen=True)
class DynamicStorageRoot:
    """脱离 Session 的动态存储根不可变视图，可无损转为 StorageRootConfig。"""

    name: str
    path: Path
    uuid: str | None = None
    nfs_export: str | None = None
    writable: bool = False
    mount_point: Path | None = None
    usage_kind: StorageUsageKind = StorageUsageKind.DATASET
    default_member_permission: StoragePermission = StoragePermission.READ
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def to_config(self) -> StorageRootConfig:
        """无损转换为基础层只读挂载检查所需的 StorageRootConfig。

        当 mount_point 与 path 相同（独立挂载点）时置为 None，以与静态配置默认形状保持等值兼容；
        当 mount_point 为严格祖先目录（兄弟子目录）时原样透传给挂载身份检查器。
        """
        effective_mount = None if self.mount_point == self.path else self.mount_point
        return StorageRootConfig(
            name=self.name,
            path=self.path,
            mount_point=effective_mount,
            uuid=self.uuid,
            nfs_export=self.nfs_export,
            writable=self.writable,
        )

    @classmethod
    def from_config(
        cls,
        config: StorageRootConfig,
        *,
        mount_point: Path | None = None,
        usage_kind: StorageUsageKind = StorageUsageKind.DATASET,
        default_member_permission: StoragePermission | None = None,
    ) -> "DynamicStorageRoot":
        """从静态配置文件里的 StorageRootConfig 构造等价动态视图。"""
        resolved_perm = (
            default_member_permission
            if default_member_permission is not None
            else (StoragePermission.READ_WRITE if config.writable else StoragePermission.READ)
        )
        resolved_mount = (
            mount_point
            if mount_point is not None
            else (
                config.mount_point
                if config.mount_point is not None
                else (
                    config.path
                    if (config.uuid is not None or config.nfs_export is not None)
                    else None
                )
            )
        )
        return cls(
            name=config.name,
            path=config.path,
            uuid=config.uuid,
            nfs_export=config.nfs_export,
            writable=config.writable,
            mount_point=resolved_mount,
            usage_kind=usage_kind,
            default_member_permission=resolved_perm,
        )

    @classmethod
    def from_row(cls, row: StorageRootRow) -> "DynamicStorageRoot":
        """把数据库行转为冻结值对象。"""
        return cls(
            name=row.name,
            path=Path(row.path),
            uuid=row.uuid,
            nfs_export=row.nfs_export,
            writable=bool(row.writable),
            mount_point=None if row.mount_point is None else Path(row.mount_point),
            usage_kind=StorageUsageKind(row.usage_kind),
            default_member_permission=StoragePermission(row.default_member_permission),
            created_at=row.created_at,
            updated_at=row.updated_at,
        )


@dataclass(frozen=True)
class StorageRootSnapshot:
    """某一查询时刻的全部已登记动态存储根不可变快照。"""

    roots: tuple[DynamicStorageRoot, ...]

    def get(self, name: str) -> DynamicStorageRoot | None:
        """按稳定名查找存储根；未登记返回 None。"""
        for root in self.roots:
            if root.name == name:
                return root
        return None

    def names(self) -> frozenset[str]:
        """返回快照中全部存储根名称集合。"""
        return frozenset(root.name for root in self.roots)

    def to_config_roots(self) -> tuple[StorageRootConfig, ...]:
        """按当前顺序批量转换为 StorageRootConfig 元组，供现有挂载检查和扫描链复用。"""
        return tuple(root.to_config() for root in self.roots)

    def match_path(self, path: str | Path) -> DynamicStorageRoot | None:
        """按词法路径归属找到包含 path 的存储根；不访问文件系统，无匹配返回 None。"""
        target = Path(path)
        if not target.is_absolute():
            return None
        matched: DynamicStorageRoot | None = None
        for root in self.roots:
            if target.is_relative_to(root.path) and (
                matched is None or len(root.path.parts) > len(matched.path.parts)
            ):
                matched = root
        return matched

    def by_usage(self, *kinds: StorageUsageKind) -> tuple[DynamicStorageRoot, ...]:
        """按用途筛选存储根，保持原顺序。"""
        allowed = frozenset(kinds)
        return tuple(root for root in self.roots if root.usage_kind in allowed)

    def __len__(self) -> int:
        return len(self.roots)

    def __iter__(self) -> Iterator[DynamicStorageRoot]:
        return iter(self.roots)

    def __bool__(self) -> bool:
        return bool(self.roots)

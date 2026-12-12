"""模型架构、默认设置、模型权重与数据集架构核验的 SQLAlchemy ORM 表声明（Platform v2 M0）。

表结构由 0024 统一迁移冻结创建，本模块仅登记共享 Base.metadata，不触发 DDL 或访问磁盘。
dataset_architecture_checks 严禁对可重建索引表 datasets 建外键，避免全量重建索引时误删核验与人工审核结论。
"""

from datetime import datetime

from sqlalchemy import (
    JSON,
    CheckConstraint,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from rdp.infra.db.models import Base
from rdp.infra.db.utc import UTCDateTime


class ModelArchitectureRow(Base):
    """模型架构登记表，记录目录规划、数据检查规范版本与停用/启用生命周期。"""

    __tablename__ = "model_architectures"
    __table_args__ = (
        CheckConstraint("length(slug) BETWEEN 1 AND 64", name="slug"),
        CheckConstraint("length(name) BETWEEN 1 AND 64", name="name"),
        CheckConstraint(
            "dir_status IN ('pending_create','ready','missing','offline')",
            name="dir_status",
        ),
        CheckConstraint("spec_version >= 1", name="spec_version"),
        CheckConstraint("status IN ('active','retired')", name="status"),
        CheckConstraint("length(created_by_name) BETWEEN 1 AND 64", name="created_by_name"),
        CheckConstraint("length(updated_by_name) BETWEEN 1 AND 64", name="updated_by_name"),
        Index("ix_model_architectures_storage_root_name", "storage_root_name"),
        {"sqlite_autoincrement": True},
    )

    arch_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    slug: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    name: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    storage_root_name: Mapped[str | None] = mapped_column(
        Text, ForeignKey("storage_roots.name", ondelete="RESTRICT"), nullable=True
    )
    base_rel_dir: Mapped[str | None] = mapped_column(Text, nullable=True)
    weights_rel_dir: Mapped[str | None] = mapped_column(Text, nullable=True)
    dir_status: Mapped[str] = mapped_column(Text, nullable=False, default="pending_create")
    dir_checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    check_spec_json: Mapped[dict[str, object]] = mapped_column(JSON, nullable=False)
    spec_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(7), nullable=False, default="active")
    created_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by_name: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_by_name: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class ModelSettingsRow(Base):
    """全局唯一的模型默认存储配置单行表（singleton_id 固定为 1）。"""

    __tablename__ = "model_settings"
    __table_args__ = (CheckConstraint("singleton_id = 1", name="singleton"),)

    singleton_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    default_storage_root_name: Mapped[str | None] = mapped_column(
        Text, ForeignKey("storage_roots.name", ondelete="SET NULL"), nullable=True
    )
    default_base_rel_dir: Mapped[str | None] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_by_account_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("accounts.account_id", ondelete="SET NULL"), nullable=True
    )


class ModelWeightRow(Base):
    """模型权重资产登记表；不含 weight_format 与 source_note，聚焦存储位置、大小与关联数据集。"""

    __tablename__ = "model_weights"
    __table_args__ = (
        CheckConstraint("length(name) BETWEEN 1 AND 64", name="name"),
        CheckConstraint("length(storage_rel_path) > 0", name="storage_rel_path"),
        CheckConstraint("size_bytes IS NULL OR size_bytes >= 0", name="size_bytes"),
        CheckConstraint("file_count IS NULL OR file_count >= 0", name="file_count"),
        CheckConstraint(
            "weight_kind IN ('base','pretrain','posttrain','teacher','other')",
            name="weight_kind",
        ),
        CheckConstraint(
            "disk_status IN ('unchecked','present','missing','offline','transferring')",
            name="disk_status",
        ),
        CheckConstraint("status IN ('active','archived','retired')", name="status"),
        CheckConstraint("length(created_by_name) BETWEEN 1 AND 64", name="created_by_name"),
        CheckConstraint("length(updated_by_name) BETWEEN 1 AND 64", name="updated_by_name"),
        UniqueConstraint("arch_id", "name", name="uq_model_weights_arch_name"),
        UniqueConstraint(
            "storage_root_name",
            "base_rel_dir",
            "storage_rel_path",
            name="uq_model_weights_storage_location",
        ),
        Index("ix_model_weights_arch_id", "arch_id"),
        Index("ix_model_weights_storage_root_name", "storage_root_name"),
        Index(
            "uq_model_weights_standalone_name",
            "name",
            unique=True,
            sqlite_where=text("arch_id IS NULL"),
        ),
        {"sqlite_autoincrement": True},
    )

    weight_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    arch_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("model_architectures.arch_id", ondelete="RESTRICT"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    storage_root_name: Mapped[str] = mapped_column(
        Text, ForeignKey("storage_roots.name", ondelete="RESTRICT"), nullable=False
    )
    base_rel_dir: Mapped[str] = mapped_column(Text, nullable=False)
    storage_rel_path: Mapped[str] = mapped_column(Text, nullable=False)
    size_bytes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    file_count: Mapped[int | None] = mapped_column(Integer, nullable=True)
    size_checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    weight_kind: Mapped[str] = mapped_column(Text, nullable=False)
    dataset_ids_json: Mapped[list[str]] = mapped_column(JSON, nullable=False, default=list)
    disk_status: Mapped[str] = mapped_column(Text, nullable=False, default="unchecked")
    status: Mapped[str] = mapped_column(String(8), nullable=False, default="active")
    created_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_by_name: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    updated_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    updated_by_name: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)


class DatasetArchitectureCheckRow(Base):
    """数据集与模型架构的自动核验及人工审核结论表。

    dataset_id 刻意不建外键到可重建索引表 datasets，确保重建或重扫索引不会级联破坏永久审核记录。
    """

    __tablename__ = "dataset_architecture_checks"
    __table_args__ = (
        CheckConstraint("length(dataset_id) > 0", name="dataset_id"),
        CheckConstraint("last_job_id IS NULL OR last_job_id > 0", name="last_job_id"),
        CheckConstraint(
            "checked_spec_version IS NULL OR checked_spec_version >= 1",
            name="spec_version",
        ),
        CheckConstraint(
            "auto_verdict IN ('unchecked','pass','partial_pass','warning','fail','error')",
            name="auto_verdict",
        ),
        CheckConstraint(
            "subset_total >= 0 AND subset_passed >= 0 AND subset_warned >= 0 "
            "AND subset_failed >= 0 AND subset_skipped_offline >= 0",
            name="subset_counts",
        ),
        CheckConstraint(
            "pipeline_decision IN ('pending_review','ready','needs_adaptation','rejected')",
            name="pipeline_decision",
        ),
        CheckConstraint(
            "reviewed_by_name IS NULL OR length(reviewed_by_name) BETWEEN 1 AND 64",
            name="reviewed_by_name",
        ),
        UniqueConstraint(
            "dataset_id", "arch_id", name="uq_dataset_architecture_checks_dataset_arch"
        ),
        Index("ix_dataset_architecture_checks_arch_id", "arch_id"),
        {"sqlite_autoincrement": True},
    )

    check_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    dataset_id: Mapped[str] = mapped_column(Text, nullable=False)
    arch_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("model_architectures.arch_id", ondelete="RESTRICT"), nullable=False
    )
    last_job_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    checked_data_signature: Mapped[str | None] = mapped_column(Text, nullable=True)
    checked_spec_version: Mapped[int | None] = mapped_column(Integer, nullable=True)
    auto_verdict: Mapped[str] = mapped_column(Text, nullable=False, default="unchecked")
    subset_total: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    subset_passed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    subset_warned: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    subset_failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    subset_skipped_offline: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    auto_report_json: Mapped[dict[str, object] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    manual_checklist_json: Mapped[dict[str, object] | None] = mapped_column(
        JSON(none_as_null=True), nullable=True
    )
    pipeline_decision: Mapped[str] = mapped_column(Text, nullable=False, default="pending_review")
    decision_note: Mapped[str | None] = mapped_column(Text, nullable=True)
    checked_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)
    reviewed_by_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reviewed_by_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reviewed_at: Mapped[datetime | None] = mapped_column(UTCDateTime(), nullable=True)

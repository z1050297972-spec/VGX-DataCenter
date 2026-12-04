"""0023 为高频作业类型、审计日志多维筛选与清洗预览补充查询索引。"""

from alembic import op

from rdp.infra.db.migrations.versions.v0001_error_reports import downgrade as _reject_downgrade

revision: str = "0023_query_indexes"
down_revision: str = "0022_cleaning_previews"
branch_labels: tuple[str, ...] | None = None
depends_on: str | None = None


def upgrade() -> None:
    """补充高频过滤与关联查询的复合索引，消除全表扫描。"""
    op.create_index("ix_jobs_type_id", "jobs", ["type_name", "job_id"])
    op.create_index(
        "ix_operation_logs_operation_time_id",
        "operation_logs",
        ["operation", "occurred_at", "log_id"],
    )
    op.create_index(
        "ix_operation_logs_result_time_id",
        "operation_logs",
        ["result", "occurred_at", "log_id"],
    )
    op.create_index(
        "ix_operation_logs_object_time_id",
        "operation_logs",
        ["object_kind", "object_id", "occurred_at", "log_id"],
    )
    op.create_index("ix_cleaning_previews_dataset_id", "cleaning_previews", ["dataset_id"])


def downgrade() -> None:
    """遵循平台单向演进约定，拒绝降级。"""
    _reject_downgrade()

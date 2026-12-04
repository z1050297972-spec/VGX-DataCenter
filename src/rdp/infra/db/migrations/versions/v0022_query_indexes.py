"""0022 为高频作业类型与审计日志多维筛选补充查询索引。"""

from alembic import op

from rdp.infra.db.migrations.versions.v0001_error_reports import downgrade as _reject_downgrade

revision: str = "0022_query_indexes"
down_revision: str = "0021_dataset_lineage"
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


def downgrade() -> None:
    """遵循平台单向演进约定，拒绝降级。"""
    _reject_downgrade()

"""0024 作业多卡 GPU 分配持久化列迁移，保持向后兼容并避免重建 jobs 触碰子表外键。"""

from alembic import op
from sqlalchemy import text

from rdp.infra.db.migrations.versions.v0001_error_reports import downgrade as _reject_downgrade

revision: str = "0024_job_gpu_indices"
down_revision: str = "0023_platform_v2_foundation"
branch_labels: tuple[str, ...] | None = None
depends_on: str | None = None


def upgrade() -> None:
    """为 jobs 增加可空 JSON 列 gpu_indices_json，历史单卡行保留 NULL 并由读取层平滑回退。"""
    connection = op.get_bind()
    columns = {row[1] for row in connection.execute(text("PRAGMA table_info(jobs)")).all()}
    if "gpu_indices_json" not in columns:
        # 使用 ALTER TABLE ADD COLUMN，避免重建 jobs 导致 download_adjustments 等外键引用失效。
        op.execute("ALTER TABLE jobs ADD COLUMN gpu_indices_json JSON")


def downgrade() -> None:
    """遵循平台单向演进约定，拒绝自动降级。"""
    _reject_downgrade()

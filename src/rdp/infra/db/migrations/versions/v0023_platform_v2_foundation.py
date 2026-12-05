"""0023 Platform v2 基础数据库结构迁移薄壳，复用 _platform_v2_ddl 冻结 DDL。"""

from rdp.infra.db.migrations._platform_v2_ddl import apply_platform_v2_ddl
from rdp.infra.db.migrations.versions.v0001_error_reports import downgrade as _reject_downgrade

revision: str = "0023_platform_v2_foundation"
down_revision: str = "0022_query_indexes"
branch_labels: tuple[str, ...] | None = None
depends_on: str | None = None


def upgrade() -> None:
    """在迁移事务内应用 Platform v2 基础表、数据集签名列及审计扩展。"""
    apply_platform_v2_ddl()


def downgrade() -> None:
    """遵循平台单向演进约定，拒绝自动降级。"""
    _reject_downgrade()

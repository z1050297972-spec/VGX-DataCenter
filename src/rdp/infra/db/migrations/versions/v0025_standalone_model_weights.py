"""0025 模型权重与准入架构解耦迁移：放宽 model_weights.arch_id 为可空以支持独立通用模型（Qwen/FLUX/SAM 等）。"""

from alembic import op
from sqlalchemy import text

from rdp.infra.db.migrations.versions.v0001_error_reports import downgrade as _reject_downgrade

revision: str = "0025_standalone_model_weights"
down_revision: str = "0024_job_gpu_indices"
branch_labels: tuple[str, ...] | None = None
depends_on: str | None = None

_MODEL_WEIGHTS_SQL = (
    "\nCREATE TABLE model_weights (\n"
    "\tweight_id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, \n"
    "\tarch_id INTEGER, \n"
    "\tname VARCHAR(64) NOT NULL, \n"
    "\tstorage_root_name TEXT NOT NULL, \n"
    "\tbase_rel_dir TEXT NOT NULL, \n"
    "\tstorage_rel_path TEXT NOT NULL, \n"
    "\tsize_bytes INTEGER, \n"
    "\tfile_count INTEGER, \n"
    "\tsize_checked_at TEXT, \n"
    "\tdescription TEXT, \n"
    "\tweight_kind TEXT NOT NULL, \n"
    "\tdataset_ids_json JSON NOT NULL, \n"
    "\tdisk_status TEXT NOT NULL, \n"
    "\tstatus VARCHAR(8) NOT NULL, \n"
    "\tcreated_by_id INTEGER, \n"
    "\tcreated_by_name VARCHAR(64) NOT NULL, \n"
    "\tcreated_at TEXT NOT NULL, \n"
    "\tupdated_by_id INTEGER, \n"
    "\tupdated_by_name VARCHAR(64) NOT NULL, \n"
    "\tupdated_at TEXT NOT NULL, \n"
    "\tCONSTRAINT ck_model_weights_name CHECK (length(name) BETWEEN 1 AND 64), \n"
    "\tCONSTRAINT ck_model_weights_storage_rel_path CHECK (length(storage_rel_path) > 0), \n"
    "\tCONSTRAINT ck_model_weights_size_bytes CHECK (size_bytes IS NULL OR size_bytes >= 0), \n"
    "\tCONSTRAINT ck_model_weights_file_count CHECK (file_count IS NULL OR file_count >= 0), \n"
    "\tCONSTRAINT ck_model_weights_weight_kind CHECK (weight_kind IN ('base','pretrain','posttrain','teacher','other')), \n"
    "\tCONSTRAINT ck_model_weights_disk_status CHECK (disk_status IN ('unchecked','present','missing','offline','transferring')), \n"
    "\tCONSTRAINT ck_model_weights_status CHECK (status IN ('active','archived','retired')), \n"
    "\tCONSTRAINT ck_model_weights_created_by_name CHECK (length(created_by_name) BETWEEN 1 AND 64), \n"
    "\tCONSTRAINT ck_model_weights_updated_by_name CHECK (length(updated_by_name) BETWEEN 1 AND 64), \n"
    "\tCONSTRAINT uq_model_weights_arch_name UNIQUE (arch_id, name), \n"
    "\tCONSTRAINT uq_model_weights_storage_location UNIQUE (storage_root_name, base_rel_dir, storage_rel_path), \n"
    "\tCONSTRAINT fk_model_weights_arch_id_model_architectures FOREIGN KEY(arch_id) REFERENCES model_architectures (arch_id) ON DELETE RESTRICT, \n"
    "\tCONSTRAINT fk_model_weights_storage_root_name_storage_roots FOREIGN KEY(storage_root_name) REFERENCES storage_roots (name) ON DELETE RESTRICT\n"
    ")\n\n"
)

_MODEL_WEIGHTS_COPY_SQL = (
    "INSERT INTO model_weights "
    "(weight_id,arch_id,name,storage_root_name,base_rel_dir,storage_rel_path,"
    "size_bytes,file_count,size_checked_at,description,weight_kind,dataset_ids_json,"
    "disk_status,status,created_by_id,created_by_name,created_at,"
    "updated_by_id,updated_by_name,updated_at) "
    "SELECT weight_id,arch_id,name,storage_root_name,base_rel_dir,storage_rel_path,"
    "size_bytes,file_count,size_checked_at,description,weight_kind,dataset_ids_json,"
    "disk_status,status,created_by_id,created_by_name,created_at,"
    "updated_by_id,updated_by_name,updated_at "
    "FROM model_weights_before_0025"
)

_MODEL_WEIGHTS_INDEXES: tuple[str, ...] = (
    "CREATE INDEX ix_model_weights_arch_id ON model_weights (arch_id)",
    "CREATE INDEX ix_model_weights_storage_root_name ON model_weights (storage_root_name)",
    "CREATE UNIQUE INDEX uq_model_weights_standalone_name ON model_weights (name) WHERE arch_id IS NULL",
)


def upgrade() -> None:
    """重建 model_weights 将 arch_id 放宽为可空，并补充独立模型（arch_id IS NULL）名称唯一部分索引。"""
    connection = op.get_bind()
    arch_notnull = next(
        (
            int(row[3])
            for row in connection.execute(text("PRAGMA table_info(model_weights)")).all()
            if row[1] == "arch_id"
        ),
        1,
    )
    if arch_notnull != 0:
        previous = int(
            connection.scalar(
                text("SELECT COALESCE(MAX(seq), 0) FROM sqlite_sequence WHERE name='model_weights'")
            )
            or 0
        )
        op.execute("ALTER TABLE model_weights RENAME TO model_weights_before_0025")
        op.execute(text(_MODEL_WEIGHTS_SQL))
        op.execute(text(_MODEL_WEIGHTS_COPY_SQL))
        op.execute("DROP TABLE model_weights_before_0025")

        if previous > 0:
            current_seq = connection.scalar(
                text("SELECT seq FROM sqlite_sequence WHERE name='model_weights'")
            )
            if current_seq is None:
                connection.execute(
                    text(
                        "INSERT INTO sqlite_sequence (name, seq) VALUES ('model_weights', :previous)"
                    ),
                    {"previous": previous},
                )
            else:
                connection.execute(
                    text(
                        "UPDATE sqlite_sequence SET seq = MAX(seq, :previous) "
                        "WHERE name='model_weights'"
                    ),
                    {"previous": previous},
                )

    existing_indexes = {
        row[0]
        for row in connection.execute(
            text("SELECT name FROM sqlite_master WHERE type='index'")
        ).all()
    }
    for index_sql in _MODEL_WEIGHTS_INDEXES:
        index_name = index_sql.split(" INDEX ", 1)[1].split(" ON ", 1)[0].strip()
        if index_name not in existing_indexes:
            op.execute(text(index_sql))


def downgrade() -> None:
    """遵循平台单向演进约定，拒绝自动降级。"""
    _reject_downgrade()

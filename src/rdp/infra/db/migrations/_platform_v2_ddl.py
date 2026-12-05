"""Platform v2 M0 统一冻结 DDL 与原子升级逻辑（基础层迁移内部模块）。

设计意图：
- 采用冻结原生 SQL，不导入演进中的领域 ORM 模型，保证历史迁移脚本行为永久稳定；
- 由薄壳版本脚本（如 v0024_platform_v2_foundation）直接调用，双分支复用同一套表结构演进逻辑；
- 幂等安全：建表/建索引前核对 sqlite_master，加列前核对 PRAGMA table_info，重建表保留历史数据与发号高水位。
"""

from alembic import op
from sqlalchemy import text

# 冻结 8 张新增表的精确 DDL，顺序满足外键依赖（storage_roots → model_architectures → model_weights/checks）。
_NEW_TABLES: tuple[tuple[str, str], ...] = (
    (
        "storage_roots",
        "\nCREATE TABLE storage_roots (\n\tname TEXT NOT NULL, \n\tpath TEXT NOT NULL, \n\tmount_point TEXT, \n\tuuid TEXT, \n\tnfs_export TEXT, \n\twritable BOOLEAN NOT NULL, \n\tusage_kind TEXT NOT NULL, \n\tdefault_member_permission TEXT NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tCONSTRAINT pk_storage_roots PRIMARY KEY (name), \n\tCONSTRAINT ck_storage_roots_identity CHECK (length(name) BETWEEN 1 AND 64 AND length(path) > 0), \n\tCONSTRAINT ck_storage_roots_mount_point CHECK (mount_point IS NULL OR length(mount_point) > 0), \n\tCONSTRAINT ck_storage_roots_writable CHECK (writable IN (0,1)), \n\tCONSTRAINT ck_storage_roots_source CHECK (NOT (uuid IS NOT NULL AND nfs_export IS NOT NULL)), \n\tCONSTRAINT ck_storage_roots_source_nonempty CHECK ((uuid IS NULL OR length(uuid) > 0) AND (nfs_export IS NULL OR length(nfs_export) > 0)), \n\tCONSTRAINT ck_storage_roots_usage_kind CHECK (usage_kind IN ('dataset','model_weights','mixed')), \n\tCONSTRAINT ck_storage_roots_default_member_permission CHECK (default_member_permission IN ('none','read','read_write')), \n\tCONSTRAINT ck_storage_roots_writable_default_perm CHECK (writable = 1 OR default_member_permission != 'read_write'), \n\tCONSTRAINT uq_storage_roots_path UNIQUE (path)\n)\n\n",
    ),
    (
        "storage_root_permissions",
        "\nCREATE TABLE storage_root_permissions (\n\taccount_id INTEGER NOT NULL, \n\tstorage_root_name TEXT NOT NULL, \n\tpermission TEXT NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tupdated_by_account_id INTEGER, \n\tCONSTRAINT pk_storage_root_permissions PRIMARY KEY (account_id, storage_root_name), \n\tCONSTRAINT ck_storage_root_permissions_permission CHECK (permission IN ('none','read','read_write')), \n\tCONSTRAINT fk_storage_root_permissions_account_id_accounts FOREIGN KEY(account_id) REFERENCES accounts (account_id) ON DELETE CASCADE, \n\tCONSTRAINT fk_storage_root_permissions_storage_root_name_storage_roots FOREIGN KEY(storage_root_name) REFERENCES storage_roots (name) ON DELETE CASCADE, \n\tCONSTRAINT fk_storage_root_permissions_updated_by_account_id_accounts FOREIGN KEY(updated_by_account_id) REFERENCES accounts (account_id) ON DELETE SET NULL\n)\n\n",
    ),
    (
        "storage_scan_ignores",
        "\nCREATE TABLE storage_scan_ignores (\n\tignore_id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, \n\tstorage_root_name TEXT NOT NULL, \n\trel_path TEXT NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tcreated_by_account_id INTEGER, \n\tCONSTRAINT ck_storage_scan_ignores_rel_path CHECK (length(rel_path) > 0), \n\tCONSTRAINT uq_storage_scan_ignores_root_rel_path UNIQUE (storage_root_name, rel_path), \n\tCONSTRAINT fk_storage_scan_ignores_storage_root_name_storage_roots FOREIGN KEY(storage_root_name) REFERENCES storage_roots (name) ON DELETE CASCADE, \n\tCONSTRAINT fk_storage_scan_ignores_created_by_account_id_accounts FOREIGN KEY(created_by_account_id) REFERENCES accounts (account_id) ON DELETE SET NULL\n)\n\n",
    ),
    (
        "storage_root_path_migrations",
        "\nCREATE TABLE storage_root_path_migrations (\n\tmigration_id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, \n\tstorage_root_name TEXT NOT NULL, \n\told_path TEXT NOT NULL, \n\tnew_path TEXT NOT NULL, \n\tstatus TEXT NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tresolved_at TEXT, \n\tCONSTRAINT ck_storage_root_path_migrations_paths CHECK (length(old_path) > 0 AND length(new_path) > 0 AND old_path != new_path), \n\tCONSTRAINT ck_storage_root_path_migrations_status CHECK (status IN ('pending','applied','dismissed')), \n\tCONSTRAINT ck_storage_root_path_migrations_resolved CHECK ((status = 'pending' AND resolved_at IS NULL) OR (status != 'pending' AND resolved_at IS NOT NULL)), \n\tCONSTRAINT fk_storage_root_path_migrations_storage_root_name_storage_roots FOREIGN KEY(storage_root_name) REFERENCES storage_roots (name) ON DELETE CASCADE\n)\n\n",
    ),
    (
        "model_architectures",
        "\nCREATE TABLE model_architectures (\n\tarch_id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, \n\tslug VARCHAR(64) NOT NULL, \n\tname VARCHAR(64) NOT NULL, \n\tdescription TEXT, \n\tstorage_root_name TEXT, \n\tbase_rel_dir TEXT, \n\tweights_rel_dir TEXT, \n\tdir_status TEXT NOT NULL, \n\tdir_checked_at TEXT, \n\tcheck_spec_json JSON NOT NULL, \n\tspec_version INTEGER NOT NULL, \n\tstatus VARCHAR(7) NOT NULL, \n\tcreated_by_id INTEGER, \n\tcreated_by_name VARCHAR(64) NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tupdated_by_id INTEGER, \n\tupdated_by_name VARCHAR(64) NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tCONSTRAINT ck_model_architectures_slug CHECK (length(slug) BETWEEN 1 AND 64), \n\tCONSTRAINT ck_model_architectures_name CHECK (length(name) BETWEEN 1 AND 64), \n\tCONSTRAINT ck_model_architectures_dir_status CHECK (dir_status IN ('pending_create','ready','missing','offline')), \n\tCONSTRAINT ck_model_architectures_spec_version CHECK (spec_version >= 1), \n\tCONSTRAINT ck_model_architectures_status CHECK (status IN ('active','retired')), \n\tCONSTRAINT ck_model_architectures_created_by_name CHECK (length(created_by_name) BETWEEN 1 AND 64), \n\tCONSTRAINT ck_model_architectures_updated_by_name CHECK (length(updated_by_name) BETWEEN 1 AND 64), \n\tCONSTRAINT uq_model_architectures_slug UNIQUE (slug), \n\tCONSTRAINT uq_model_architectures_name UNIQUE (name), \n\tCONSTRAINT fk_model_architectures_storage_root_name_storage_roots FOREIGN KEY(storage_root_name) REFERENCES storage_roots (name) ON DELETE RESTRICT\n)\n\n",
    ),
    (
        "model_settings",
        "\nCREATE TABLE model_settings (\n\tsingleton_id INTEGER NOT NULL, \n\tdefault_storage_root_name TEXT, \n\tdefault_base_rel_dir TEXT, \n\tupdated_at TEXT NOT NULL, \n\tupdated_by_account_id INTEGER, \n\tCONSTRAINT pk_model_settings PRIMARY KEY (singleton_id), \n\tCONSTRAINT ck_model_settings_singleton CHECK (singleton_id = 1), \n\tCONSTRAINT fk_model_settings_default_storage_root_name_storage_roots FOREIGN KEY(default_storage_root_name) REFERENCES storage_roots (name) ON DELETE SET NULL, \n\tCONSTRAINT fk_model_settings_updated_by_account_id_accounts FOREIGN KEY(updated_by_account_id) REFERENCES accounts (account_id) ON DELETE SET NULL\n)\n\n",
    ),
    (
        "model_weights",
        "\nCREATE TABLE model_weights (\n\tweight_id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, \n\tarch_id INTEGER NOT NULL, \n\tname VARCHAR(64) NOT NULL, \n\tstorage_root_name TEXT NOT NULL, \n\tbase_rel_dir TEXT NOT NULL, \n\tstorage_rel_path TEXT NOT NULL, \n\tsize_bytes INTEGER, \n\tfile_count INTEGER, \n\tsize_checked_at TEXT, \n\tdescription TEXT, \n\tweight_kind TEXT NOT NULL, \n\tdataset_ids_json JSON NOT NULL, \n\tdisk_status TEXT NOT NULL, \n\tstatus VARCHAR(8) NOT NULL, \n\tcreated_by_id INTEGER, \n\tcreated_by_name VARCHAR(64) NOT NULL, \n\tcreated_at TEXT NOT NULL, \n\tupdated_by_id INTEGER, \n\tupdated_by_name VARCHAR(64) NOT NULL, \n\tupdated_at TEXT NOT NULL, \n\tCONSTRAINT ck_model_weights_name CHECK (length(name) BETWEEN 1 AND 64), \n\tCONSTRAINT ck_model_weights_storage_rel_path CHECK (length(storage_rel_path) > 0), \n\tCONSTRAINT ck_model_weights_size_bytes CHECK (size_bytes IS NULL OR size_bytes >= 0), \n\tCONSTRAINT ck_model_weights_file_count CHECK (file_count IS NULL OR file_count >= 0), \n\tCONSTRAINT ck_model_weights_weight_kind CHECK (weight_kind IN ('base','pretrain','posttrain','teacher','other')), \n\tCONSTRAINT ck_model_weights_disk_status CHECK (disk_status IN ('unchecked','present','missing','offline','transferring')), \n\tCONSTRAINT ck_model_weights_status CHECK (status IN ('active','archived','retired')), \n\tCONSTRAINT ck_model_weights_created_by_name CHECK (length(created_by_name) BETWEEN 1 AND 64), \n\tCONSTRAINT ck_model_weights_updated_by_name CHECK (length(updated_by_name) BETWEEN 1 AND 64), \n\tCONSTRAINT uq_model_weights_arch_name UNIQUE (arch_id, name), \n\tCONSTRAINT uq_model_weights_storage_location UNIQUE (storage_root_name, base_rel_dir, storage_rel_path), \n\tCONSTRAINT fk_model_weights_arch_id_model_architectures FOREIGN KEY(arch_id) REFERENCES model_architectures (arch_id) ON DELETE RESTRICT, \n\tCONSTRAINT fk_model_weights_storage_root_name_storage_roots FOREIGN KEY(storage_root_name) REFERENCES storage_roots (name) ON DELETE RESTRICT\n)\n\n",
    ),
    (
        "dataset_architecture_checks",
        "\nCREATE TABLE dataset_architecture_checks (\n\tcheck_id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, \n\tdataset_id TEXT NOT NULL, \n\tarch_id INTEGER NOT NULL, \n\tlast_job_id INTEGER, \n\tchecked_data_signature TEXT, \n\tchecked_spec_version INTEGER, \n\tauto_verdict TEXT NOT NULL, \n\tsubset_total INTEGER NOT NULL, \n\tsubset_passed INTEGER NOT NULL, \n\tsubset_warned INTEGER NOT NULL, \n\tsubset_failed INTEGER NOT NULL, \n\tsubset_skipped_offline INTEGER NOT NULL, \n\tauto_report_json JSON, \n\tmanual_checklist_json JSON, \n\tpipeline_decision TEXT NOT NULL, \n\tdecision_note TEXT, \n\tchecked_at TEXT, \n\treviewed_by_id INTEGER, \n\treviewed_by_name VARCHAR(64), \n\treviewed_at TEXT, \n\tCONSTRAINT ck_dataset_architecture_checks_dataset_id CHECK (length(dataset_id) > 0), \n\tCONSTRAINT ck_dataset_architecture_checks_last_job_id CHECK (last_job_id IS NULL OR last_job_id > 0), \n\tCONSTRAINT ck_dataset_architecture_checks_spec_version CHECK (checked_spec_version IS NULL OR checked_spec_version >= 1), \n\tCONSTRAINT ck_dataset_architecture_checks_auto_verdict CHECK (auto_verdict IN ('unchecked','pass','partial_pass','warning','fail','error')), \n\tCONSTRAINT ck_dataset_architecture_checks_subset_counts CHECK (subset_total >= 0 AND subset_passed >= 0 AND subset_warned >= 0 AND subset_failed >= 0 AND subset_skipped_offline >= 0), \n\tCONSTRAINT ck_dataset_architecture_checks_pipeline_decision CHECK (pipeline_decision IN ('pending_review','ready','needs_adaptation','rejected')), \n\tCONSTRAINT ck_dataset_architecture_checks_reviewed_by_name CHECK (reviewed_by_name IS NULL OR length(reviewed_by_name) BETWEEN 1 AND 64), \n\tCONSTRAINT uq_dataset_architecture_checks_dataset_arch UNIQUE (dataset_id, arch_id), \n\tCONSTRAINT fk_dataset_architecture_checks_arch_id_model_architectures FOREIGN KEY(arch_id) REFERENCES model_architectures (arch_id) ON DELETE RESTRICT\n)\n\n",
    ),
)

_NEW_INDEXES: tuple[tuple[str, str], ...] = (
    (
        "ix_storage_root_permissions_storage_root_name",
        "CREATE INDEX ix_storage_root_permissions_storage_root_name ON storage_root_permissions (storage_root_name)",
    ),
    (
        "ix_storage_root_path_migrations_pending",
        "CREATE UNIQUE INDEX ix_storage_root_path_migrations_pending ON storage_root_path_migrations (storage_root_name) WHERE status = 'pending'",
    ),
    (
        "ix_model_architectures_storage_root_name",
        "CREATE INDEX ix_model_architectures_storage_root_name ON model_architectures (storage_root_name)",
    ),
    (
        "ix_model_weights_arch_id",
        "CREATE INDEX ix_model_weights_arch_id ON model_weights (arch_id)",
    ),
    (
        "ix_model_weights_storage_root_name",
        "CREATE INDEX ix_model_weights_storage_root_name ON model_weights (storage_root_name)",
    ),
    (
        "ix_dataset_architecture_checks_arch_id",
        "CREATE INDEX ix_dataset_architecture_checks_arch_id ON dataset_architecture_checks (arch_id)",
    ),
)

_DATASET_SCAN_ROOTS_SQL = (
    "\nCREATE TABLE dataset_scan_roots (\n"
    "\tscan_id INTEGER NOT NULL, \n"
    "\tname TEXT NOT NULL, \n"
    "\tpath TEXT NOT NULL, \n"
    "\tuuid TEXT, \n"
    "\tnfs_export TEXT, \n"
    "\twritable BOOLEAN NOT NULL, \n"
    "\tonline BOOLEAN, \n"
    "\treason TEXT, \n"
    "\tchecked_at TEXT, \n"
    "\tCONSTRAINT pk_dataset_scan_roots PRIMARY KEY (scan_id, name), \n"
    "\tCONSTRAINT ck_dataset_scan_roots_identity CHECK (length(name) > 0 AND length(path) > 0), \n"
    "\tCONSTRAINT ck_dataset_scan_roots_writable CHECK (writable IN (0,1)), \n"
    "\tCONSTRAINT ck_dataset_scan_roots_source CHECK (NOT (uuid IS NOT NULL AND nfs_export IS NOT NULL) AND (uuid IS NULL OR length(uuid) > 0) AND (nfs_export IS NULL OR length(nfs_export) > 0)), \n"
    "\tCONSTRAINT ck_dataset_scan_roots_status CHECK ((online IS NULL AND reason IS NULL AND checked_at IS NULL) OR (online IS NOT NULL AND ((online = 1 AND reason IS NULL AND checked_at IS NOT NULL) OR (online = 0 AND reason IS NOT NULL AND reason IN ('not_mounted','source_mismatch','timeout') AND checked_at IS NOT NULL)))), \n"
    "\tCONSTRAINT fk_dataset_scan_roots_scan_id_dataset_scans FOREIGN KEY(scan_id) REFERENCES dataset_scans (scan_id) ON DELETE CASCADE\n"
    ")\n\n"
)

_DATASET_SCAN_ROOTS_COPY_SQL = (
    "INSERT INTO dataset_scan_roots "
    "(scan_id,name,path,uuid,nfs_export,writable,online,reason,checked_at) "
    "SELECT scan_id,name,path,uuid,nfs_export,writable,online,reason,checked_at "
    "FROM dataset_scan_roots_before_0024"
)

_OPERATION_LOGS_SQL = (
    "\nCREATE TABLE operation_logs (\n"
    "\tlog_id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT, \n"
    "\toccurred_at TEXT NOT NULL, \n"
    "\tactor_id INTEGER, \n"
    "\tactor_name VARCHAR(64) NOT NULL, \n"
    "\toperation VARCHAR(64) NOT NULL, \n"
    "\tobject_kind VARCHAR(32) NOT NULL, \n"
    "\tobject_id VARCHAR(64), \n"
    "\tobject_name VARCHAR(64) NOT NULL, \n"
    "\tresult VARCHAR(7) NOT NULL, \n"
    "\tfailure_category VARCHAR(8), \n"
    "\trequest_id VARCHAR(32), \n"
    "\tsource_ip VARCHAR(45), \n"
    "\tdetails JSON NOT NULL, \n"
    "\tCONSTRAINT ck_operation_logs_positive_id CHECK (log_id > 0), \n"
    "\tCONSTRAINT ck_operation_logs_actor_id CHECK (actor_id IS NULL OR actor_id > 0), \n"
    "\tCONSTRAINT ck_operation_logs_actor_name CHECK (length(actor_name) BETWEEN 1 AND 64), \n"
    "\tCONSTRAINT ck_operation_logs_ops_actor CHECK (actor_id IS NOT NULL OR actor_name IN ('运维','系统')), \n"
    "\tCONSTRAINT ck_operation_logs_operation_length CHECK (length(operation) BETWEEN 1 AND 64), \n"
    "\tCONSTRAINT ck_operation_logs_object_kind CHECK (object_kind IN ('account','audit_settings','job','dataset_index','navigation_write','robot','collection_method','collection_purpose','storage_root','storage_root_acl','model_architecture','model_weight','dataset_arch_check')), \n"
    "\tCONSTRAINT ck_operation_logs_object_id CHECK (object_id IS NULL OR length(object_id) BETWEEN 1 AND 64), \n"
    "\tCONSTRAINT ck_operation_logs_object_name CHECK (length(object_name) BETWEEN 1 AND 64), \n"
    "\tCONSTRAINT ck_operation_logs_result_category CHECK ((result = 'success' AND failure_category IS NULL) OR (result = 'failure' AND failure_category IS NOT NULL AND failure_category IN ('input','conflict','external','defect'))), \n"
    "\tCONSTRAINT ck_operation_logs_request_id CHECK (request_id IS NULL OR (length(request_id) = 32 AND request_id NOT GLOB '*[^0-9a-f]*')), \n"
    "\tCONSTRAINT ck_operation_logs_source_ip CHECK (source_ip IS NULL OR length(source_ip) BETWEEN 1 AND 45)\n"
    ")\n\n"
)

_OPERATION_LOGS_COPY_SQL = (
    "INSERT INTO operation_logs "
    "(log_id,occurred_at,actor_id,actor_name,operation,object_kind,object_id,object_name,"
    "result,failure_category,request_id,source_ip,details) "
    "SELECT log_id,occurred_at,actor_id,actor_name,operation,object_kind,object_id,object_name,"
    "result,failure_category,request_id,source_ip,details "
    "FROM operation_logs_before_0024"
)

# 0003 + 0023 合计 5 个操作日志索引，重建 operation_logs 后必须全部恢复。
_OPERATION_LOGS_INDEXES: tuple[tuple[str, str], ...] = (
    (
        "ix_operation_logs_time_id",
        "CREATE INDEX ix_operation_logs_time_id ON operation_logs (occurred_at, log_id)",
    ),
    (
        "ix_operation_logs_actor_time_id",
        "CREATE INDEX ix_operation_logs_actor_time_id ON operation_logs (actor_id, occurred_at, log_id)",
    ),
    (
        "ix_operation_logs_operation_time_id",
        "CREATE INDEX ix_operation_logs_operation_time_id ON operation_logs (operation, occurred_at, log_id)",
    ),
    (
        "ix_operation_logs_result_time_id",
        "CREATE INDEX ix_operation_logs_result_time_id ON operation_logs (result, occurred_at, log_id)",
    ),
    (
        "ix_operation_logs_object_time_id",
        "CREATE INDEX ix_operation_logs_object_time_id ON operation_logs (object_kind, object_id, occurred_at, log_id)",
    ),
)


def apply_platform_v2_ddl() -> None:
    """在当前 Alembic 迁移事务中幂等应用 Platform v2 基础数据库演进。

    包含：
    1. 新建 8 张动态存储根、ACL、忽略项、路径迁移与模型管理表及其索引；
    2. 为 datasets 增加可空列 data_signature；
    3. 重建 dataset_scan_roots 放宽 uuid/nfs_export 同空约束并保留历史行；
    4. 重建 operation_logs 扩展 object_kind 长度与枚举 CHECK，保留高水位（兼容空表）并恢复全部 5 个索引。
    """
    connection = op.get_bind()

    existing_tables = {
        row[0]
        for row in connection.execute(
            text("SELECT name FROM sqlite_master WHERE type='table'")
        ).all()
    }
    for table_name, create_sql in _NEW_TABLES:
        if table_name not in existing_tables:
            op.execute(text(create_sql))

    existing_indexes = {
        row[0]
        for row in connection.execute(
            text("SELECT name FROM sqlite_master WHERE type='index'")
        ).all()
    }
    for index_name, index_sql in _NEW_INDEXES:
        if index_name not in existing_indexes:
            op.execute(text(index_sql))

    dataset_columns = {
        row[1] for row in connection.execute(text("PRAGMA table_info(datasets)")).all()
    }
    if "data_signature" not in dataset_columns:
        op.execute("ALTER TABLE datasets ADD COLUMN data_signature TEXT")

    # 重建 dataset_scan_roots 放宽挂载来源互斥约束，保留全部历史扫描根记录。
    op.execute("ALTER TABLE dataset_scan_roots RENAME TO dataset_scan_roots_before_0024")
    op.execute(text(_DATASET_SCAN_ROOTS_SQL))
    op.execute(text(_DATASET_SCAN_ROOTS_COPY_SQL))
    op.execute("DROP TABLE dataset_scan_roots_before_0024")

    # 重建 operation_logs：先记录 sqlite_sequence 高水位，避免空表或最高行已删时编号回退。
    previous = int(
        connection.scalar(
            text("SELECT COALESCE(MAX(seq), 0) FROM sqlite_sequence WHERE name='operation_logs'")
        )
        or 0
    )
    op.execute("ALTER TABLE operation_logs RENAME TO operation_logs_before_0024")
    op.execute(text(_OPERATION_LOGS_SQL))
    op.execute(text(_OPERATION_LOGS_COPY_SQL))
    op.execute("DROP TABLE operation_logs_before_0024")

    if previous > 0:
        # 空表复制不会自动在 sqlite_sequence 建行，必须区分无行 INSERT 与已有行取 MAX。
        current_seq = connection.scalar(
            text("SELECT seq FROM sqlite_sequence WHERE name='operation_logs'")
        )
        if current_seq is None:
            connection.execute(
                text(
                    "INSERT INTO sqlite_sequence (name, seq) VALUES ('operation_logs', :previous)"
                ),
                {"previous": previous},
            )
        else:
            connection.execute(
                text(
                    "UPDATE sqlite_sequence SET seq = MAX(seq, :previous) "
                    "WHERE name='operation_logs'"
                ),
                {"previous": previous},
            )

    for _index_name, index_sql in _OPERATION_LOGS_INDEXES:
        op.execute(text(index_sql))

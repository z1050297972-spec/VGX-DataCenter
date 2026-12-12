"""Platform v2 M0-A 基础契约测试：统一迁移、审计扩展、storage_access 纯 DB 层、models 表声明与 data_signature。

所有测试均在 tmp_path 临时库中执行，不触碰真实存储根或导航层。
"""

import shutil
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest
from alembic.autogenerate import compare_metadata
from alembic.operations import Operations
from alembic.runtime.migration import MigrationContext
from sqlalchemy import delete, inspect, select, text

import rdp.accounts.models as _accounts_models
import rdp.audit.models as _audit_models
import rdp.collection.index_models as _collection_index_models
import rdp.collection.models as _collection_models
import rdp.jobs.dataset_browser.preference_models as _pref_models
import rdp.jobs.datasets.lineage_models as _lineage_models
import rdp.jobs.datasets.models as _dataset_models
import rdp.jobs.models as _job_models
import rdp.jobs.navwrite.marker as _marker_models
import rdp.jobs.scheduling_models as _sched_models
import rdp.models.models as _model_registry_models
import rdp.storage_access.models as _storage_access_models
from rdp.audit.errors import AuditInputError
from rdp.audit.models import OperationLogRow
from rdp.audit.records import append_operation, query_operations
from rdp.audit.types import (
    AuditValues,
    LogQuery,
    ObjectRef,
    OperationDetails,
    OperationEvent,
    OperationQuery,
    OperationResult,
    OperationType,
)
from rdp.infra.actors import ActorRef
from rdp.infra.config import PlatformConfig, StorageRootConfig
from rdp.infra.db.connection import create_database_engine, session_scope
from rdp.infra.db.migration import migrate, migration_config
from rdp.infra.db.migrations._platform_v2_ddl import apply_platform_v2_ddl
from rdp.infra.db.migrations.versions import v0023_platform_v2_foundation
from rdp.infra.db.models import metadata
from rdp.infra.diagnostics import ConflictError, InputError
from rdp.infra.state import StatePaths, initialize_state, state_paths
from rdp.infra.storage import OfflineReason, StorageRootStatus
from rdp.jobs.datasets.index import (
    compute_data_signature,
    plan_index_replacement,
    replace_index,
)
from rdp.jobs.datasets.models import (
    DatasetRow,
    DatasetScanRow,
    EntryRow,
    LinkRow,
    ScanRootRow,
    SourceRow,
)
from rdp.jobs.datasets.rescan import scan_navigation
from rdp.jobs.datasets.scan_types import (
    LinkCheck,
    LinkStatus,
    SourceCheck,
    SourceStatus,
    StorageScan,
    StorageStage,
)
from rdp.jobs.execution import ExecutionContext
from rdp.models.models import (
    DatasetArchitectureCheckRow,
    ModelArchitectureRow,
    ModelSettingsRow,
    ModelWeightRow,
)
from rdp.storage_access import (
    HIDDEN_OR_TRASH_PREFIXES,
    IN_PROGRESS_MARKERS,
    PLATFORM_RESERVED_TOP_DIRS,
    REMOVED_DIR_NAME,
    CoveredPathIndex,
    DatabaseExclusionProvider,
    DynamicStorageRoot,
    PathMigrationStatus,
    StoragePermission,
    StorageRootPathMigrationRow,
    StorageRootPermissionRow,
    StorageRootProvider,
    StorageRootRow,
    StorageScanIgnoreRow,
    StorageUsageKind,
    add_scan_ignore,
    can_read_root,
    can_write_root,
    dismiss_path_migration,
    downgrade_write_permissions_on_readonly,
    effective_permission,
    filter_visible_dataset_ids,
    get_pending_path_migration,
    initialize_permissions_for_new_account,
    initialize_permissions_for_new_root,
    is_in_progress_marker,
    is_reserved_top_dir,
    list_pending_path_migrations,
    list_scan_ignores,
    mark_path_migration_applied,
    normalize_ignore_rel_path,
    readable_root_names,
    record_path_migration,
    remove_scan_ignore,
    remove_scan_ignore_by_path,
    removed_entry_dir_name,
    seed_storage_roots_from_config,
    set_account_permissions,
    set_root_permissions,
    writable_root_names,
)
from tests.accounts.accounts_support import AUDIT_CONTEXT, NOW, model_row
from tests.audit.audit_support import operation_event
from tests.datasets.datasets_execution_support import dataset_case
from tests.datasets.datasets_support import edit_json
from tests.support.nav_manifest import FakeNavigation

# 确保全部领域表声明在模块加载时即注册到共享 MetaData，便于完整元数据一致性校验。
_REGISTERED_MODEL_MODULES = (
    _accounts_models,
    _audit_models,
    _collection_index_models,
    _collection_models,
    _pref_models,
    _lineage_models,
    _dataset_models,
    _job_models,
    _marker_models,
    _sched_models,
    _model_registry_models,
    _storage_access_models,
)

T1 = NOW
T2 = NOW + timedelta(minutes=1)
T3 = NOW + timedelta(minutes=2)


def _migrated_paths(root: Path) -> StatePaths:
    """创建并迁移到最新 head（0026_single_root_datasets）的临时状态目录。"""
    paths = state_paths(PlatformConfig(state_dir=root), ())
    initialize_state(paths)
    result = migrate(paths, now=T1)
    assert result.current_revision == "0026_single_root_datasets"
    return paths


def _historical_v0022_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> StatePaths:
    """构造真实停留在 0022_query_indexes 的历史库，用于测试 0022→最新 head 升级。"""
    source = migration_config().get_main_option("script_location")
    assert source is not None
    historical = tmp_path / "pkg_v0022" / "migrations"
    shutil.copytree(
        source, historical, ignore=shutil.ignore_patterns("v0023*", "v0024*", "v0025*", "v0026*")
    )
    paths = state_paths(PlatformConfig(state_dir=tmp_path / "state"), ())
    initialize_state(paths)
    with monkeypatch.context() as patch:
        patch.setattr("rdp.infra.db.migration.__file__", str(historical.parent / "migration.py"))
        result = migrate(paths, now=T1)
        assert result.current_revision == "0022_query_indexes"
    return paths


@pytest.mark.parametrize("empty_logs", [False, True])
def test_v0023_migration_preserves_history_sequence_indexes_and_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, empty_logs: bool
) -> None:
    """契约：0022→0023 保留历史数据与 sqlite_sequence 高水位（含空表），恢复 5 个操作日志索引，且重复执行幂等。"""
    paths = _historical_v0022_paths(tmp_path, monkeypatch)
    engine = create_database_engine(paths.database)
    try:
        with session_scope(engine) as session:
            append_operation(session, operation_event())
            if empty_logs:
                session.execute(delete(OperationLogRow))
            session.execute(
                text("UPDATE sqlite_sequence SET seq = 100 WHERE name = 'operation_logs'")
            )
            # 插入一条 0022 版本的 scan + dataset_scan_root + dataset 验证历史行迁移保留。
            session.execute(
                text(
                    "INSERT INTO dataset_scans "
                    "(scan_id, job_id, scope, requested_dataset_id, started_at, "
                    "navigation_finished_at, committed_at, navigation_elapsed_s, "
                    "lock_held_s, storage_stage, is_current) "
                    "VALUES (1, NULL, 'all', NULL, :t, :t, :t, 0.1, 0.05, 'completed', 1)"
                ),
                {"t": "2026-10-26T00:00:00.000000Z"},
            )
            session.execute(
                text(
                    "INSERT INTO dataset_scan_roots "
                    "(scan_id, name, path, uuid, nfs_export, writable, online, reason, checked_at) "
                    "VALUES (1, 'nas_a', '/srv/fake_storage/nas_a', NULL, '10.0.0.1:/export', 1, 1, NULL, :t)"
                ),
                {"t": "2026-10-26T00:00:00.000000Z"},
            )
            session.execute(
                text(
                    "INSERT INTO datasets "
                    "(dataset_id, name, canonical_entry_path, scan_id, fingerprint, data_origin, "
                    "recorded_size_bytes, size_bytes, size_checked_at, tasks, robot_model, scene_json, fps) "
                    "VALUES ('ds-old', 'old', '数据集/old', 1, '{}', 'real', NULL, NULL, NULL, '[]', NULL, '[]', NULL)"
                )
            )

        result = migrate(paths, now=T2)
        assert result.changed is True
        assert result.previous_revision == "0022_query_indexes"
        assert result.current_revision == "0026_single_root_datasets"
        assert result.backup is not None and result.backup.is_file()

        # 二次 migrate 无操作，幂等。
        second = migrate(paths, now=T3)
        assert second.changed is False and second.backup is None

        # 直接重复调用 apply_platform_v2_ddl() 也必须幂等，不丢数据或高水位。
        with engine.begin() as conn, Operations.context(MigrationContext.configure(conn)):
            apply_platform_v2_ddl()

        # 验证高水位保留：无论原表非空还是空表，下一条日志编号必须为 101。
        with session_scope(engine) as session:
            next_id = append_operation(session, operation_event())
            assert next_id == 101
            # 历史 scan_root 和 dataset 完整保留，新增 data_signature 为 NULL。
            row = session.execute(
                text("SELECT dataset_id, data_signature FROM datasets WHERE dataset_id='ds-old'")
            ).one()
            assert row == ("ds-old", None)
            # 放宽后的 dataset_scan_roots 允许 uuid 与 nfs_export 同时为 NULL。
            session.add(
                ScanRootRow(
                    scan_id=1,
                    name="plain_dir",
                    path="/srv/fake_storage/plain_dir",
                    uuid=None,
                    nfs_export=None,
                    writable=False,
                    online=True,
                    reason=None,
                    checked_at=T2,
                )
            )
            session.flush()

        # 拒绝 uuid 与 nfs_export 同时非空。
        with pytest.raises(ConflictError), session_scope(engine) as session:
            session.execute(
                text(
                    "INSERT INTO dataset_scan_roots "
                    "(scan_id, name, path, uuid, nfs_export, writable, online, reason, checked_at) "
                    "VALUES (1, 'bad_both', '/srv/fake_storage/bad', 'u-1', 'srv:/exp', 0, NULL, NULL, NULL)"
                )
            )

        # 验证 operation_logs 全部 5 个索引齐全。
        with engine.connect() as conn:
            op_indexes = {item["name"] for item in inspect(conn).get_indexes("operation_logs")}
            assert op_indexes == {
                "ix_operation_logs_time_id",
                "ix_operation_logs_actor_time_id",
                "ix_operation_logs_operation_time_id",
                "ix_operation_logs_result_time_id",
                "ix_operation_logs_object_time_id",
            }
            # 验证全量 compare_metadata（含 compare_type=True）零差异。
            assert (
                compare_metadata(
                    MigrationContext.configure(conn, opts={"compare_type": True}), metadata
                )
                == []
            )
    finally:
        engine.dispose()


def test_v0023_ddl_matches_orm_and_enforces_schema_boundaries(tmp_path: Path) -> None:
    """契约：0023 冻结 DDL 与 8 张新表及重建表 ORM 声明完全一致；dataset_architecture_checks 无 datasets 外键；model_weights 不含废弃列。"""
    assert len(_REGISTERED_MODEL_MODULES) == 12
    paths = _migrated_paths(tmp_path / "migrated")
    model_db = tmp_path / "model.sqlite3"
    model_engine = create_database_engine(model_db)
    try:
        metadata.create_all(model_engine)
    finally:
        model_engine.dispose()

    checked_tables = (
        "storage_roots",
        "storage_root_permissions",
        "storage_scan_ignores",
        "storage_root_path_migrations",
        "model_architectures",
        "model_settings",
        "model_weights",
        "dataset_architecture_checks",
        "dataset_scan_roots",
        "operation_logs",
    )
    with sqlite3.connect(paths.database) as actual, sqlite3.connect(model_db) as expected:
        for table in checked_tables:
            a_sql = actual.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()[0]
            e_sql = expected.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()[0]
            assert " ".join(a_sql.split()) == " ".join(e_sql.split()), table

        # model_weights 不含 weight_format 与 source_note。
        weight_cols = {
            row[1] for row in actual.execute("PRAGMA table_info(model_weights)").fetchall()
        }
        assert "weight_format" not in weight_cols
        assert "source_note" not in weight_cols

        # dataset_architecture_checks 严禁对 datasets 建外键。
        fks = actual.execute("PRAGMA foreign_key_list(dataset_architecture_checks)").fetchall()
        assert {fk[2] for fk in fks} == {"model_architectures"}

    # 降级必须拒绝。
    with pytest.raises(InputError):
        v0023_platform_v2_foundation.downgrade()

    # 校验 storage_roots CHECK 约束与 model_weights / dataset_architecture_checks 持久性。
    engine = create_database_engine(paths.database)
    try:
        # 拒绝 uuid 与 nfs_export 同时非空。
        with pytest.raises(ConflictError), session_scope(engine) as session:
            session.add(
                StorageRootRow(
                    name="bad_dual",
                    path="/srv/fake_storage/bad_dual",
                    uuid="12345678-1234-5678-1234-567812345678",
                    nfs_export="10.0.0.1:/exp",
                    writable=False,
                    usage_kind=StorageUsageKind.DATASET.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=T1,
                    updated_at=T1,
                )
            )

        # 拒绝只读根默认成员权限为 read_write。
        with pytest.raises(ConflictError), session_scope(engine) as session:
            session.add(
                StorageRootRow(
                    name="bad_ro_rw",
                    path="/srv/fake_storage/bad_ro_rw",
                    writable=False,
                    usage_kind=StorageUsageKind.DATASET.value,
                    default_member_permission=StoragePermission.READ_WRITE.value,
                    created_at=T1,
                    updated_at=T1,
                )
            )

        # 写入完整模型架构、设置、权重和数据集核验记录，并验证唯一约束生效。
        with session_scope(engine) as session:
            session.add(
                StorageRootRow(
                    name="nas_models",
                    path="/srv/fake_storage/nas_models",
                    writable=True,
                    usage_kind=StorageUsageKind.MODEL_WEIGHTS.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=T1,
                    updated_at=T1,
                )
            )
            session.flush()
            arch = ModelArchitectureRow(
                slug="pi0_v1",
                name="Pi0 架构",
                description="基础策略",
                storage_root_name="nas_models",
                base_rel_dir="_models",
                weights_rel_dir="pi0_v1",
                dir_status="pending_create",
                check_spec_json={"fps": 30},
                spec_version=1,
                status="active",
                created_by_id=None,
                created_by_name="系统",
                created_at=T1,
                updated_by_id=None,
                updated_by_name="系统",
                updated_at=T1,
            )
            session.add(arch)
            session.flush()
            session.add(
                ModelSettingsRow(
                    singleton_id=1,
                    default_storage_root_name="nas_models",
                    default_base_rel_dir="_models",
                    updated_at=T1,
                    updated_by_account_id=None,
                )
            )
            session.add(
                ModelWeightRow(
                    arch_id=arch.arch_id,
                    name="base-v1",
                    storage_root_name="nas_models",
                    base_rel_dir="_models",
                    storage_rel_path="pi0_v1/base-v1",
                    weight_kind="base",
                    dataset_ids_json=["dataset-14"],
                    disk_status="unchecked",
                    status="active",
                    created_by_id=None,
                    created_by_name="系统",
                    created_at=T1,
                    updated_by_id=None,
                    updated_by_name="系统",
                    updated_at=T1,
                )
            )
            session.add(
                DatasetArchitectureCheckRow(
                    dataset_id="orphan-dataset-id",
                    arch_id=arch.arch_id,
                    auto_verdict="pass",
                    subset_total=2,
                    subset_passed=2,
                    subset_warned=0,
                    subset_failed=0,
                    subset_skipped_offline=0,
                    pipeline_decision="ready",
                    checked_at=T1,
                )
            )
    finally:
        engine.dispose()


def test_audit_platform_v2_operations_roundtrip(tmp_path: Path) -> None:
    """契约：Platform v2 新增审计对象种类与操作码可写入、查回，错配对象种类被校验拒绝。"""
    paths = _migrated_paths(tmp_path)
    engine = create_database_engine(paths.database)
    try:
        events = (
            OperationEvent(
                T1,
                ActorRef(1, "管理员"),
                OperationType.CREATE_STORAGE_ROOT,
                ObjectRef("storage_root", "nas_platform", "nas_platform"),
                OperationResult.SUCCESS,
                None,
                AUDIT_CONTEXT,
                OperationDetails(
                    before=AuditValues(),
                    after=AuditValues(
                        storage_root_name="nas_platform",
                        storage_path="/srv/fake_storage/nas_platform",
                        storage_writable=True,
                        storage_usage_kind="mixed",
                        storage_mount_kind="nfs",
                    ),
                ),
            ),
            OperationEvent(
                T1,
                ActorRef(1, "管理员"),
                OperationType.SET_STORAGE_ROOT_PERMISSIONS,
                ObjectRef("storage_root_acl", "nas_platform", "nas_platform 权限"),
                OperationResult.SUCCESS,
                None,
                AUDIT_CONTEXT,
                OperationDetails(
                    before=AuditValues(),
                    after=AuditValues(
                        storage_root_name="nas_platform",
                        affected_count=3,
                        permission_summary="3 个成员更新为 read",
                    ),
                ),
            ),
            OperationEvent(
                T1,
                ActorRef(1, "管理员"),
                OperationType.CREATE_MODEL_ARCHITECTURE,
                ObjectRef("model_architecture", "1", "Pi0"),
                OperationResult.SUCCESS,
                None,
                AUDIT_CONTEXT,
                OperationDetails(
                    before=AuditValues(),
                    after=AuditValues(arch_slug="pi0", spec_version=1),
                ),
            ),
            OperationEvent(
                T1,
                ActorRef(1, "管理员"),
                OperationType.CREATE_MODEL_WEIGHT,
                ObjectRef("model_weight", "1", "base-v1"),
                OperationResult.SUCCESS,
                None,
                AUDIT_CONTEXT,
                OperationDetails(
                    before=AuditValues(),
                    after=AuditValues(
                        arch_slug="pi0",
                        storage_root_name="nas_platform",
                        storage_path="_models/pi0/base-v1",
                        weight_kind="base",
                    ),
                ),
            ),
            OperationEvent(
                T1,
                ActorRef(1, "管理员"),
                OperationType.REVIEW_DATASET_ARCHITECTURE,
                ObjectRef("dataset_arch_check", "dataset-14:1", "libero_10 / Pi0"),
                OperationResult.SUCCESS,
                None,
                AUDIT_CONTEXT,
                OperationDetails(
                    before=AuditValues(pipeline_decision="pending_review"),
                    after=AuditValues(arch_slug="pi0", pipeline_decision="ready", spec_version=1),
                ),
            ),
            OperationEvent(
                T1,
                ActorRef(1, "管理员"),
                OperationType.SYNC_STORAGE_DATASETS,
                ObjectRef("navigation_write", "42", "写导航层 #42"),
                OperationResult.SUCCESS,
                None,
                AUDIT_CONTEXT,
                OperationDetails(
                    before=AuditValues(),
                    after=AuditValues(dataset_count=2, file_count=4, link_count=2),
                ),
            ),
        )
        with session_scope(engine) as session:
            for item in events:
                assert append_operation(session, item) > 0
            # 错配对象种类拒绝。
            bad = OperationEvent(
                T1,
                ActorRef(1, "管理员"),
                OperationType.CREATE_STORAGE_ROOT,
                ObjectRef("model_weight", "1", "错配对象"),
                OperationResult.SUCCESS,
                None,
                AUDIT_CONTEXT,
                OperationDetails(before=AuditValues(), after=AuditValues()),
            )
            with pytest.raises(AuditInputError):
                append_operation(session, bad)

        with session_scope(engine, read_only=True) as session:
            page = query_operations(session, OperationQuery(LogQuery()), lambda _s, _i: frozenset())
            assert len(page.items) == len(events)
            assert {item.event.target.kind for item in page.items} == {
                "storage_root",
                "storage_root_acl",
                "model_architecture",
                "model_weight",
                "dataset_arch_check",
                "navigation_write",
            }
    finally:
        engine.dispose()


def test_seed_storage_roots_and_provider_fallback(tmp_path: Path) -> None:
    """契约：表空时 provider 回退 fallback_roots；种子导入幂等，并为老 member 设只读=read、可写=read_write。"""
    paths = _migrated_paths(tmp_path)
    engine = create_database_engine(paths.database)
    ro_cfg = StorageRootConfig(
        name="disk_ro",
        path=Path("/srv/fake_storage/disk_ro"),
        uuid="11111111-2222-3333-4444-555555555555",
        writable=False,
    )
    rw_cfg = StorageRootConfig(
        name="nas_rw",
        path=Path("/srv/fake_storage/nas_rw"),
        nfs_export="10.0.0.9:/platform",
        writable=True,
    )
    try:
        provider = StorageRootProvider(engine, fallback_roots=(ro_cfg,))
        # 表空时回退 fallback_roots。
        assert provider.to_config_roots() == (ro_cfg,)
        assert provider.snapshot().names() == frozenset({"disk_ro"})

        # 预先写入 1 个管理员 + 1 个老成员。
        with session_scope(engine) as session:
            session.add(
                model_row("admin_a", account_id=1, role="administrator", display_name="管理")
            )
            session.add(model_row("member_old", account_id=2, role="member", display_name="老成员"))

        # 首次种子导入：写入 2 个根，并为 member_old 初始化权限（只读=read、可写=read_write）。
        assert seed_storage_roots_from_config(engine, (ro_cfg, rw_cfg), T1) == 2
        assert provider.to_config_roots() == (ro_cfg, rw_cfg)
        snap = provider.snapshot()
        assert snap.get("disk_ro") == DynamicStorageRoot(
            name="disk_ro",
            path=Path("/srv/fake_storage/disk_ro"),
            uuid="11111111-2222-3333-4444-555555555555",
            nfs_export=None,
            writable=False,
            mount_point=Path("/srv/fake_storage/disk_ro"),
            usage_kind=StorageUsageKind.DATASET,
            default_member_permission=StoragePermission.READ,
            created_at=T1,
            updated_at=T1,
        )

        with session_scope(engine, read_only=True) as session:
            perms = {
                (row.account_id, row.storage_root_name): row.permission
                for row in session.scalars(select(StorageRootPermissionRow))
            }
            assert perms == {
                (2, "disk_ro"): "read",
                (2, "nas_rw"): "read_write",
            }
            # 管理员不生成冗余权限行。
            assert not any(acc_id == 1 for acc_id, _ in perms)

        # 管理员修改权限后再次执行种子导入必须幂等，返回 0 且不覆盖改动。
        with session_scope(engine) as session:
            set_root_permissions(
                session,
                root_name="nas_rw",
                permissions={2: StoragePermission.NONE},
                updated_by_account_id=1,
                now=T2,
            )
        assert seed_storage_roots_from_config(engine, (ro_cfg, rw_cfg), T3) == 0
        with session_scope(engine, read_only=True) as session:
            assert (
                effective_permission(session, account_id=2, root_name="nas_rw")
                is StoragePermission.NONE
            )
    finally:
        engine.dispose()


def test_acl_isolation_lifecycle_and_downgrade(tmp_path: Path) -> None:
    """契约：ACL 完整判定、跨根彻底隔离、新账号/新根初始化，以及切只读时自动降级写权限。"""
    paths = _migrated_paths(tmp_path)
    engine = create_database_engine(paths.database)
    try:
        with session_scope(engine) as session:
            session.add_all(
                [
                    model_row("admin", account_id=1, role="administrator", display_name="管理员"),
                    model_row("alice", account_id=2, role="member", display_name="成员甲"),
                    StorageRootRow(
                        name="root_pub",
                        path="/srv/fake_storage/pub",
                        writable=False,
                        usage_kind=StorageUsageKind.DATASET.value,
                        default_member_permission=StoragePermission.READ.value,
                        created_at=T1,
                        updated_at=T1,
                    ),
                    StorageRootRow(
                        name="root_sec",
                        path="/srv/fake_storage/sec",
                        writable=True,
                        usage_kind=StorageUsageKind.MIXED.value,
                        default_member_permission=StoragePermission.NONE.value,
                        created_at=T1,
                        updated_at=T1,
                    ),
                    StorageRootRow(
                        name="root_work",
                        path="/srv/fake_storage/work",
                        writable=True,
                        usage_kind=StorageUsageKind.DATASET.value,
                        default_member_permission=StoragePermission.READ_WRITE.value,
                        created_at=T1,
                        updated_at=T1,
                    ),
                ]
            )
            session.flush()
            assert (
                initialize_permissions_for_new_account(
                    session, account_id=1, role="administrator", now=T1
                )
                == 0
            )
            assert (
                initialize_permissions_for_new_account(session, account_id=2, role="member", now=T1)
                == 3
            )

            # 只读根不得授予 read_write。
            with pytest.raises(InputError):
                set_root_permissions(
                    session,
                    root_name="root_pub",
                    permissions={2: StoragePermission.READ_WRITE},
                    updated_by_account_id=1,
                    now=T1,
                )

            # 校验成员与管理员的读写判定。
            assert readable_root_names(session, account_id=1) == frozenset(
                {"root_pub", "root_sec", "root_work"}
            )
            assert writable_root_names(session, account_id=1) == frozenset(
                {"root_sec", "root_work"}
            )
            assert readable_root_names(session, account_id=2) == frozenset(
                {"root_pub", "root_work"}
            )
            assert writable_root_names(session, account_id=2) == frozenset({"root_work"})
            assert can_read_root(session, account_id=2, root_name="root_pub") is True
            assert can_write_root(session, account_id=2, root_name="root_pub") is False
            assert can_read_root(session, account_id=2, root_name="root_sec") is False
            assert can_write_root(session, account_id=2, root_name="root_work") is True

            # 写入 4 个测试数据集索引以验证彻底隔离计算（含未扫 storage_root_name 的纯路径识别）。
            scan = DatasetScanRow(
                scan_id=1,
                job_id=None,
                scope="all",
                requested_dataset_id=None,
                started_at=T1,
                navigation_finished_at=T1,
                committed_at=T1,
                navigation_elapsed_s=0.1,
                lock_held_s=0.05,
                storage_stage="not_run",
                is_current=True,
            )
            session.add(scan)
            session.flush()
            for ds_id, entry_path, roots_json, link_paths in (
                (
                    "ds-pub",
                    "数据集/pub",
                    ["/srv/fake_storage/pub/d1"],
                    ["/srv/fake_storage/pub/d1/raw"],
                ),
                (
                    "ds-sec",
                    "数据集/sec",
                    ["/srv/fake_storage/sec/d2"],
                    ["/srv/fake_storage/sec/d2/raw"],
                ),
                (
                    "ds-mixed",
                    "数据集/mixed",
                    ["/srv/fake_storage/pub/d3", "/srv/fake_storage/sec/d3"],
                    ["/srv/fake_storage/pub/d3/raw", "/srv/fake_storage/sec/d3/raw"],
                ),
                (
                    "ds-unreg",
                    "数据集/unreg",
                    ["/srv/fake_storage/unregistered/d4"],
                    ["/srv/fake_storage/unregistered/d4/raw"],
                ),
            ):
                session.add(
                    DatasetRow(
                        dataset_id=ds_id,
                        name=ds_id,
                        canonical_entry_path=entry_path,
                        scan_id=1,
                        fingerprint={},
                        data_origin="real",
                    )
                )
                session.flush()
                session.add(
                    EntryRow(
                        path=entry_path,
                        dataset_id=ds_id,
                        scan_id=1,
                        view="dataset",
                        format=None,
                        version=None,
                        name=ds_id,
                        dataset_roots=roots_json,
                        provenance_present=False,
                        fingerprint={},
                    )
                )
                session.flush()
                for idx, src_path in enumerate(link_paths):
                    session.add(
                        LinkRow(
                            entry_path=entry_path,
                            ordinal=idx,
                            name=f"l{idx}",
                            source_path=src_path,
                            source_type="directory",
                            derived_entry_path=f"{entry_path}/l{idx}",
                            observed_target=src_path,
                            storage_root_name=None,
                            status="unchecked",
                            checked_at=None,
                        )
                    )
            session.flush()

            all_ids = ("ds-pub", "ds-sec", "ds-mixed", "ds-unreg")
            # 管理员全可见。
            assert filter_visible_dataset_ids(session, all_ids, account_id=1) == frozenset(all_ids)
            # 成员彻底隔离：ds-sec 与跨根涉及 root_sec 的 ds-mixed 均不可见！
            assert filter_visible_dataset_ids(session, all_ids, account_id=2) == frozenset(
                {"ds-pub", "ds-unreg"}
            )
            # 不存在的账号返回空集。
            assert filter_visible_dataset_ids(session, all_ids, account_id=999) == frozenset()

            # 授予成员对 root_sec 的读权限后，ds-sec 与 ds-mixed 变为可见。
            set_account_permissions(
                session,
                account_id=2,
                permissions={"root_sec": StoragePermission.READ},
                updated_by_account_id=1,
                now=T2,
            )
            assert filter_visible_dataset_ids(session, all_ids, account_id=2) == frozenset(all_ids)

            # 新增存储根为既有成员初始化默认权限。
            session.add(
                StorageRootRow(
                    name="root_extra",
                    path="/srv/fake_storage/extra",
                    writable=True,
                    usage_kind=StorageUsageKind.DATASET.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=T2,
                    updated_at=T2,
                )
            )
            session.flush()
            assert initialize_permissions_for_new_root(session, root_name="root_extra", now=T2) == 1
            assert (
                effective_permission(session, account_id=2, root_name="root_extra")
                is StoragePermission.READ
            )

            # root_work 切为只读前调用降级：默认权限与成员 read_write 均降为 read。
            downgraded = downgrade_write_permissions_on_readonly(
                session, root_name="root_work", now=T3, updated_by_account_id=1
            )
            assert downgraded == 1
            root_work = session.get(StorageRootRow, "root_work")
            assert root_work is not None
            assert root_work.default_member_permission == StoragePermission.READ.value
            root_work.writable = False
            session.flush()
            assert (
                effective_permission(session, account_id=2, root_name="root_work")
                is StoragePermission.READ
            )
            assert can_write_root(session, account_id=2, root_name="root_work") is False
    finally:
        engine.dispose()


def test_reserved_rules_ignores_cascade_and_path_migrations(tmp_path: Path) -> None:
    """契约：保留目录常量、忽略路径规范化/查重/级联删，以及路径迁移 A→B→C 合并与回退 A 取消。"""
    assert set(PLATFORM_RESERVED_TOP_DIRS) == {"暂存", "备份", "_models", "模型权重"}
    assert HIDDEN_OR_TRASH_PREFIXES == (".", "#")
    assert ".aria2" in IN_PROGRESS_MARKERS and ".v30_stage" in IN_PROGRESS_MARKERS
    assert REMOVED_DIR_NAME == "已移除"
    assert is_reserved_top_dir("_models") and is_reserved_top_dir(".Trash-1000")
    assert is_reserved_top_dir("#recycle") and not is_reserved_top_dir("libero_10")
    assert is_in_progress_marker(".download_control") and is_in_progress_marker("file.aria2")

    assert removed_entry_dir_name("dataset-14", "libero/10") == "libero_10__dataset-14"
    long_dir = removed_entry_dir_name("dataset-99", "中文任务名" * 80)
    assert len(long_dir.encode("utf-8")) <= 240 and long_dir.endswith("__dataset-99")
    with pytest.raises(InputError):
        removed_entry_dir_name("../escape", "ok")

    # 忽略路径规范化与非法输入拒绝。
    assert normalize_ignore_rel_path("raw/tmp/") == "raw/tmp"
    assert normalize_ignore_rel_path("./raw//tmp//") == "raw/tmp"
    assert normalize_ignore_rel_path("中文 目录/子项/") == "中文 目录/子项"
    for bad in ("", "   ", ".", "./", "/", "/abs/path", "..", "a/../b", "a\\b", "a\x00b"):
        with pytest.raises(InputError):
            normalize_ignore_rel_path(bad)

    paths = _migrated_paths(tmp_path)
    engine = create_database_engine(paths.database)
    try:
        with session_scope(engine) as session:
            session.add(model_row("admin", account_id=1, role="administrator", display_name="管理"))
            session.add(
                StorageRootRow(
                    name="disk1",
                    path="/srv/fake_storage/a",
                    writable=True,
                    usage_kind=StorageUsageKind.DATASET.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=T1,
                    updated_at=T1,
                )
            )
            session.flush()

            # 扫描忽略项 CRUD 与重复冲突。
            ig = add_scan_ignore(
                session,
                root_name="disk1",
                rel_path="./staging/tmp/",
                created_by_account_id=1,
                now=T1,
            )
            assert ig.rel_path == "staging/tmp"
            with pytest.raises(ConflictError):
                add_scan_ignore(
                    session,
                    root_name="disk1",
                    rel_path="staging/tmp",
                    created_by_account_id=1,
                    now=T1,
                )
            assert len(list_scan_ignores(session, root_name="disk1")) == 1

        excl = DatabaseExclusionProvider(engine)
        assert excl.ignored_rel_paths("disk1") == frozenset({"staging/tmp"})
        assert excl.is_ignored("disk1", "staging/tmp") is True
        assert excl.is_ignored("disk1", "staging/tmp/sub/file") is True
        assert excl.is_ignored("disk1", "staging/tmp2") is False

        with session_scope(engine) as session:
            removed = remove_scan_ignore_by_path(
                session, root_name="disk1", rel_path="staging/tmp/"
            )
            assert removed.ignore_id == ig.ignore_id
            ig2 = add_scan_ignore(
                session,
                root_name="disk1",
                rel_path="keep_then_cascade",
                created_by_account_id=1,
                now=T1,
            )
            assert (
                remove_scan_ignore(session, ignore_id=ig2.ignore_id).rel_path == "keep_then_cascade"
            )
            add_scan_ignore(
                session,
                root_name="disk1",
                rel_path="for_cascade",
                created_by_account_id=1,
                now=T1,
            )

            # 路径迁移 A→B→C 合并为 A→C，随后回退 A 标记为 dismissed。
            m1 = record_path_migration(
                session,
                root_name="disk1",
                old_path="/srv/fake_storage/a/",
                new_path="/srv/fake_storage/b",
                now=T1,
            )
            assert m1 is not None
            assert (m1.old_path, m1.new_path, m1.status) == (
                "/srv/fake_storage/a",
                "/srv/fake_storage/b",
                PathMigrationStatus.PENDING,
            )
            m2 = record_path_migration(
                session,
                root_name="disk1",
                old_path="/srv/fake_storage/b",
                new_path="/srv/fake_storage/c/",
                now=T2,
            )
            assert m2 is not None
            assert m2.migration_id == m1.migration_id
            assert (m2.old_path, m2.new_path, m2.status) == (
                "/srv/fake_storage/a",
                "/srv/fake_storage/c",
                PathMigrationStatus.PENDING,
            )
            assert len(list_pending_path_migrations(session, root_name="disk1")) == 1

            # 回退至最初起点 A：原挂起记录标 dismissed，pending 清空。
            m3 = record_path_migration(
                session,
                root_name="disk1",
                old_path="/srv/fake_storage/c",
                new_path="/srv/fake_storage/a",
                now=T3,
            )
            assert m3 is not None
            assert m3.migration_id == m1.migration_id
            assert m3.status is PathMigrationStatus.DISMISSED and m3.resolved_at == T3
            assert get_pending_path_migration(session, root_name="disk1") is None

            # 新一轮迁移标记 applied 后，再次操作报错 ConflictError。
            m4 = record_path_migration(
                session,
                root_name="disk1",
                old_path="/srv/fake_storage/a",
                new_path="/srv/fake_storage/d",
                now=T3,
            )
            assert m4 is not None and m4.migration_id != m1.migration_id
            applied = mark_path_migration_applied(session, migration_id=m4.migration_id, now=T3)
            assert applied.status is PathMigrationStatus.APPLIED
            with pytest.raises(ConflictError):
                dismiss_path_migration(session, migration_id=m4.migration_id, now=T3)

            # 删除存储根时，storage_scan_ignores 与 storage_root_path_migrations 均 ON DELETE CASCADE。
            root_row = session.get(StorageRootRow, "disk1")
            assert root_row is not None
            session.delete(root_row)
            session.flush()
            assert list(session.scalars(select(StorageScanIgnoreRow))) == []
            assert list(session.scalars(select(StorageRootPathMigrationRow))) == []
    finally:
        engine.dispose()


def test_covered_path_index_semantics(tmp_path: Path) -> None:
    """契约：CoveredPathIndex 按 POSIX 目录边界判定覆盖、后代覆盖与归属 dataset_id，拒绝前缀误伤。"""
    index = CoveredPathIndex.from_mapping(
        {
            "ds-1": ["/srv/fake_storage/disk1/task_a/", "/srv/fake_storage/disk1/shared/sub"],
            "ds-2": ["/srv/fake_storage/disk1/shared"],
        }
    )
    assert index.is_covered("/srv/fake_storage/disk1/task_a") is True
    assert index.is_covered("/srv/fake_storage/disk1/task_a/chunk_000") is True
    # 兄弟同前缀路径不得被误判为覆盖。
    assert index.is_covered("/srv/fake_storage/disk1/task_a_v2") is False
    assert index.covering_dataset_ids("/srv/fake_storage/disk1/task_a_v2") == frozenset()
    # 嵌套覆盖返回全部祖先及自身覆盖方。
    assert index.covering_dataset_ids(
        "/srv/fake_storage/disk1/shared/sub/file.parquet"
    ) == frozenset({"ds-1", "ds-2"})
    assert index.has_covered_descendant("/srv/fake_storage/disk1") is True
    assert index.descendant_dataset_ids("/srv/fake_storage/disk1") == frozenset({"ds-1", "ds-2"})
    assert index.has_covered_descendant("/srv/fake_storage/disk1/task_a") is False

    # 验证 from_session 纯 SQL 构建。
    paths = _migrated_paths(tmp_path)
    engine = create_database_engine(paths.database)
    try:
        with session_scope(engine) as session:
            session.add(
                DatasetScanRow(
                    scan_id=1,
                    job_id=None,
                    scope="all",
                    requested_dataset_id=None,
                    started_at=T1,
                    navigation_finished_at=T1,
                    committed_at=T1,
                    navigation_elapsed_s=0.1,
                    lock_held_s=0.05,
                    storage_stage="not_run",
                    is_current=True,
                )
            )
            session.flush()
            session.add(
                DatasetRow(
                    dataset_id="ds-db",
                    name="db",
                    canonical_entry_path="数据集/db",
                    scan_id=1,
                    fingerprint={},
                    data_origin="real",
                )
            )
            session.flush()
            session.add(
                EntryRow(
                    path="数据集/db",
                    dataset_id="ds-db",
                    scan_id=1,
                    view="dataset",
                    format=None,
                    version=None,
                    name="db",
                    dataset_roots=["/srv/fake_storage/disk1/db"],
                    provenance_present=False,
                    fingerprint={},
                )
            )
            session.flush()
            session.add(
                SourceRow(
                    entry_path="数据集/db",
                    ordinal=0,
                    source_id="src-1",
                    original_path="/srv/fake_storage/disk1/db/s1",
                    direct_path="/srv/fake_storage/disk1/db/s1",
                    derived_entry_path="数据集/db/s1",
                    status="unchecked",
                )
            )
            session.flush()
            db_index = CoveredPathIndex.from_session(session)
            assert db_index.is_covered("/srv/fake_storage/disk1/db/s1/meta/info.json") is True
            assert db_index.covering_dataset_ids("/srv/fake_storage/disk1/db/s1") == frozenset(
                {"ds-db"}
            )
    finally:
        engine.dispose()


def test_data_signature_computation_and_offline_protection(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """契约：data_signature 仅反映数据集入口客观数据块/链接快照；任一关联存储根离线或未检查时保留旧签名不覆盖。"""
    # 纯函数顺序无关性与字段敏感性校验。
    sig_a = compute_data_signature(
        [
            ("s2", "/srv/fake_storage/d/2", "lerobot", "3.0", 30.0, "franka", "available"),
            ("s1", "/srv/fake_storage/d/1", "lerobot", "3.0", 20.0, "r1lite", "available"),
        ],
        [("link_b", "/srv/fake_storage/d/2"), ("link_a", "/srv/fake_storage/d/1")],
    )
    sig_b = compute_data_signature(
        [
            ("s1", "/srv/fake_storage/d/1", "lerobot", "3.0", 20.0, "r1lite", "available"),
            ("s2", "/srv/fake_storage/d/2", "lerobot", "3.0", 30.0, "franka", "available"),
        ],
        [("link_a", "/srv/fake_storage/d/1"), ("link_b", "/srv/fake_storage/d/2")],
    )
    sig_changed_fps = compute_data_signature(
        [
            ("s1", "/srv/fake_storage/d/1", "lerobot", "3.0", 25.0, "r1lite", "available"),
            ("s2", "/srv/fake_storage/d/2", "lerobot", "3.0", 30.0, "franka", "available"),
        ],
        [("link_a", "/srv/fake_storage/d/1"), ("link_b", "/srv/fake_storage/d/2")],
    )
    assert len(sig_a) == 64 and sig_a == sig_b and sig_a != sig_changed_fps

    # 端到端索引发布：在线计算 -> 编辑主观字段签名不变 -> 离线/NOT_RUN 保留旧签名 -> 变更数据块刷新签名。
    with dataset_case(tmp_path / "state", fake_nav) as case:

        def _publish_with_storage(
            context: ExecutionContext, *, roots_online: bool, not_run: bool = False
        ) -> None:
            nav = scan_navigation(context, case.scanning)
            if not_run:
                storage = StorageScan(StorageStage.NOT_RUN, (), (), (), (), 0)
            else:
                root_statuses = tuple(
                    StorageRootStatus(
                        root.name,
                        root.path,
                        root.writable,
                        roots_online,
                        None if roots_online else OfflineReason.NOT_MOUNTED,
                        T1,
                    )
                    for root in nav.registered_roots
                )
                link_checks: list[LinkCheck] = []
                source_checks: list[SourceCheck] = []
                for obs in nav.datasets:
                    for entry in obs.entries:
                        ep = str(entry.location.path)
                        for idx, link in enumerate(entry.links):
                            matched = next(
                                (
                                    r
                                    for r in nav.registered_roots
                                    if Path(link.source_path).is_relative_to(r.path)
                                ),
                                None,
                            )
                            link_checks.append(
                                LinkCheck(
                                    ep,
                                    idx,
                                    matched.name if matched else None,
                                    LinkStatus.AVAILABLE if roots_online else LinkStatus.OFFLINE,
                                    T1,
                                )
                            )
                        for idx, src in enumerate(entry.sources):
                            matched = next(
                                (
                                    r
                                    for r in nav.registered_roots
                                    if Path(src.direct_path).is_relative_to(r.path)
                                ),
                                None,
                            )
                            source_checks.append(
                                SourceCheck(
                                    ep,
                                    idx,
                                    matched.name if matched else None,
                                    SourceStatus.AVAILABLE
                                    if roots_online
                                    else SourceStatus.OFFLINE,
                                    T1,
                                    "franka" if roots_online else None,
                                    30.0 if roots_online else None,
                                    "v3.0" if roots_online else None,
                                    T1 if roots_online else None,
                                )
                            )
                storage = StorageScan(
                    StorageStage.COMPLETED,
                    root_statuses,
                    tuple(link_checks),
                    tuple(source_checks),
                    (),
                    0 if roots_online else len(root_statuses),
                )
            plan = plan_index_replacement(
                nav,
                storage,
                tuple(item.fingerprint for item in nav.datasets),
                committed_at=T1,
            )
            with session_scope(case.engine) as session:
                replace_index(session, plan)

        # 1. 首次在线扫描，生成非空 64 位 SHA-256 data_signature。
        case.run(execute=lambda ctx: _publish_with_storage(ctx, roots_online=True))
        with session_scope(case.engine, read_only=True) as session:
            ds = session.get(DatasetRow, "dataset-14")
            assert ds is not None and ds.data_signature is not None and len(ds.data_signature) == 64
            original_sig = ds.data_signature

        # 2. 仅编辑主观元数据（子任务.json），再次在线扫描：data_signature 保持完全不变。
        edit_json(
            fake_nav.nav_root / "数据集/libero_10/子任务.json",
            lambda data: data.update(note="仅修改主观说明"),
        )
        case.run(execute=lambda ctx: _publish_with_storage(ctx, roots_online=True))
        with session_scope(case.engine, read_only=True) as session:
            ds = session.get(DatasetRow, "dataset-14")
            assert ds is not None and ds.data_signature == original_sig

        # 3. 存储根离线扫描：绝不得用 offline 状态覆盖历史 data_signature！
        case.run(execute=lambda ctx: _publish_with_storage(ctx, roots_online=False))
        with session_scope(case.engine, read_only=True) as session:
            ds = session.get(DatasetRow, "dataset-14")
            assert ds is not None and ds.data_signature == original_sig

        # 4. StorageStage.NOT_RUN（未检查存储根）：同样保留历史 data_signature！
        case.run(execute=lambda ctx: _publish_with_storage(ctx, roots_online=False, not_run=True))
        with session_scope(case.engine, read_only=True) as session:
            ds = session.get(DatasetRow, "dataset-14")
            assert ds is not None and ds.data_signature == original_sig

        # 5. 客观链接/数据块发生变化后重新在线扫描：data_signature 刷新为新值。
        edit_json(
            fake_nav.nav_root / "数据集/libero_10/原始路径.json",
            lambda data: data["sources"][0].update(
                direct_path=str(fake_nav.storage_roots[0].path / "relocated_source")
            ),
        )
        case.run(execute=lambda ctx: _publish_with_storage(ctx, roots_online=True))
        with session_scope(case.engine, read_only=True) as session:
            ds = session.get(DatasetRow, "dataset-14")
            assert ds is not None and ds.data_signature is not None
            assert ds.data_signature != original_sig


def test_is_staging_dir_matches_contract_c2() -> None:
    """契约（Contract C2）：统一识别 .incoming / .incoming* / .rdp-staging 隐藏暂存目录，放行正式目录名。"""
    from rdp.storage_access.reserved import is_reserved_top_dir, is_staging_dir

    for staging in (".incoming", ".incoming_job42", ".incoming-20261209", ".rdp-staging"):
        assert is_staging_dir(staging) is True
        assert is_reserved_top_dir(staging) is True
    for formal in ("incoming", "rdp-staging", "pick_and_place", ".Trash-1000"):
        assert is_staging_dir(formal) is False

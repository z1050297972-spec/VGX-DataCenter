"""模型架构、默认权重设置、权重台账、准入矩阵与清单导出领域服务测试（M2-B）。

覆盖：
1. 预置模板库（含 LingBot-VLA v2 与 5 项经典 VLA L3 清单）与静态依赖红线；
2. 全局默认权重设置与模型架构 CRUD（留空/继承默认根、同根防重/防嵌套、spec_version 递增驱动 stale_spec、改目录重置 pending_create）；
3. 权重台账精简契约（5 核心字段 + weight_kind + dataset_ids_json，绝无 weight_format/source_note，绝无物理删盘）；
4. ACL 彻底隔离与跨根子集清单裁剪；
5. data_signature 变化驱动 stale_data / stale_both，及重建数据集索引不丢失永久核验与人工审核结论。
"""

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import Engine, delete, select

from rdp.accounts.errors import AuthorizationError
from rdp.accounts.models import AccountRow
from rdp.audit.models import OperationLogRow
from rdp.audit.types import AuditContext, OperationType
from rdp.infra.actors import ActorRef
from rdp.infra.config import PlatformConfig
from rdp.infra.db.connection import create_database_engine, session_scope
from rdp.infra.db.migration import migrate
from rdp.infra.state import initialize_state, state_paths
from rdp.jobs.datasets.models import DatasetRow, DatasetScanRow, EntryRow, LinkRow, SourceRow
from rdp.models import (
    ActorScope,
    AdmissionMatrixFilter,
    CheckSpec,
    CreateArchitectureInput,
    CreateWeightInput,
    DatasetArchitectureCheckRow,
    ManifestExportOptions,
    ManualChecklistAnswer,
    ManualReviewInput,
    ModelConflictError,
    ModelInputError,
    ModelWeightRow,
    UpdateArchitectureInput,
    UpdateWeightInput,
    WeightFilter,
    WriteContext,
    create_architecture,
    create_weight,
    export_passed_manifest,
    get_architecture,
    get_dataset_arch_check,
    get_model_settings,
    get_template,
    get_weight,
    list_admission_matrix,
    list_architectures,
    list_checks_for_dataset,
    list_templates,
    list_weights,
    list_weights_for_dataset,
    reactivate_architecture,
    retire_architecture,
    save_manual_review,
    set_weight_status,
    update_architecture,
    update_model_settings,
    update_weight,
)
from rdp.storage_access import (
    StoragePermission,
    StorageRootPermissionRow,
    StorageRootRow,
    StorageUsageKind,
)
from tests._paths import REPO_ROOT

T1 = datetime(2026, 12, 5, 10, 0, 0, tzinfo=UTC)
T2 = T1 + timedelta(minutes=5)
AUDIT = AuditContext(source_ip="127.0.0.1", request_id="123e4567e89b42d3a456426614174000")
ADMIN_ACTOR = ActorRef(1, "管理员")
MEMBER_ACTOR = ActorRef(2, "研究员小王")
_DUMMY_DIGEST_1 = "digest-placeholder-1"
_DUMMY_DIGEST_2 = "digest-placeholder-2"


def _build_engine(tmp_path: Path) -> Engine:
    """初始化并迁移临时 SQLite 测试库，写入管理员与普通成员账号。"""
    paths = state_paths(PlatformConfig(state_dir=tmp_path / "state"), ())
    initialize_state(paths)
    migrate(paths, now=T1)
    engine = create_database_engine(paths.database)
    with session_scope(engine) as session:
        session.add_all(
            [
                AccountRow(
                    account_id=1,
                    login_name="admin",
                    display_name="管理员",
                    role="administrator",
                    status="enabled",
                    password_hash=_DUMMY_DIGEST_1,
                    must_change_password=False,
                    failed_attempts=0,
                    created_at=T1,
                    updated_at=T1,
                    created_by_id=None,
                    created_by_name="ops",
                    updated_by_id=None,
                    updated_by_name="ops",
                ),
                AccountRow(
                    account_id=2,
                    login_name="member",
                    display_name="研究员小王",
                    role="member",
                    status="enabled",
                    password_hash=_DUMMY_DIGEST_2,
                    must_change_password=False,
                    failed_attempts=0,
                    created_at=T1,
                    updated_at=T1,
                    created_by_id=1,
                    created_by_name="管理员",
                    updated_by_id=1,
                    updated_by_name="管理员",
                ),
            ]
        )
    return engine


def _seed_roots(engine: Engine) -> None:
    """写入数据集盘与权重盘存储根及成员权限配置。"""
    with session_scope(engine) as session:
        session.add_all(
            [
                StorageRootRow(
                    name="disk_ds_a",
                    path="/srv/fake_storage/ds_a",
                    mount_point="/srv/fake_storage/ds_a",
                    uuid=None,
                    nfs_export=None,
                    writable=False,
                    usage_kind=StorageUsageKind.DATASET.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=T1,
                    updated_at=T1,
                ),
                StorageRootRow(
                    name="disk_ds_secret",
                    path="/srv/fake_storage/ds_secret",
                    mount_point="/srv/fake_storage/ds_secret",
                    uuid=None,
                    nfs_export=None,
                    writable=False,
                    usage_kind=StorageUsageKind.DATASET.value,
                    default_member_permission=StoragePermission.NONE.value,
                    created_at=T1,
                    updated_at=T1,
                ),
                StorageRootRow(
                    name="nas_weights",
                    path="/srv/fake_storage/nas_weights",
                    mount_point="/srv/fake_storage/nas_weights",
                    uuid=None,
                    nfs_export=None,
                    writable=True,
                    usage_kind=StorageUsageKind.MODEL_WEIGHTS.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=T1,
                    updated_at=T1,
                ),
                StorageRootRow(
                    name="nas_weights_secret",
                    path="/srv/fake_storage/nas_weights_secret",
                    mount_point="/srv/fake_storage/nas_weights_secret",
                    uuid=None,
                    nfs_export=None,
                    writable=True,
                    usage_kind=StorageUsageKind.MIXED.value,
                    default_member_permission=StoragePermission.NONE.value,
                    created_at=T1,
                    updated_at=T1,
                ),
                StorageRootRow(
                    name="nas_weights_ro",
                    path="/srv/fake_storage/nas_weights_ro",
                    mount_point="/srv/fake_storage/nas_weights_ro",
                    uuid=None,
                    nfs_export=None,
                    writable=False,
                    usage_kind=StorageUsageKind.MODEL_WEIGHTS.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=T1,
                    updated_at=T1,
                ),
            ]
        )
        session.flush()
        session.add_all(
            [
                StorageRootPermissionRow(
                    account_id=2,
                    storage_root_name="disk_ds_a",
                    permission=StoragePermission.READ.value,
                    updated_at=T1,
                    updated_by_account_id=1,
                ),
                StorageRootPermissionRow(
                    account_id=2,
                    storage_root_name="disk_ds_secret",
                    permission=StoragePermission.NONE.value,
                    updated_at=T1,
                    updated_by_account_id=1,
                ),
                StorageRootPermissionRow(
                    account_id=2,
                    storage_root_name="nas_weights",
                    permission=StoragePermission.READ.value,
                    updated_at=T1,
                    updated_by_account_id=1,
                ),
                StorageRootPermissionRow(
                    account_id=2,
                    storage_root_name="nas_weights_secret",
                    permission=StoragePermission.NONE.value,
                    updated_at=T1,
                    updated_by_account_id=1,
                ),
            ]
        )


def _seed_dataset(
    engine: Engine,
    *,
    dataset_id: str,
    name: str,
    data_signature: str | None,
    sources: tuple[tuple[str, str, str], ...],
) -> None:
    """写入一条可重建数据集索引记录与数据块归属（(source_id, root_name, direct_path)）。"""
    with session_scope(engine) as session:
        scan = session.scalar(select(DatasetScanRow).limit(1))
        if scan is None:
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
                storage_stage="completed",
                is_current=True,
            )
            session.add(scan)
            session.flush()
        entry_path = f"数据集/{name}"
        session.add(
            DatasetRow(
                dataset_id=dataset_id,
                name=name,
                canonical_entry_path=entry_path,
                scan_id=scan.scan_id,
                fingerprint={"entries": []},
                data_origin="real",
                recorded_size_bytes=None,
                size_bytes=1024,
                size_checked_at=T1,
                scene=["table"],
                tasks=["pick"],
                robot_model="r1lite",
                fps=30,
                data_signature=data_signature,
            )
        )
        session.flush()
        session.add(
            EntryRow(
                path=entry_path,
                dataset_id=dataset_id,
                scan_id=scan.scan_id,
                view="dataset",
                format=None,
                version=None,
                name=name,
                dataset_roots=[direct for _, _, direct in sources],
                provenance_present=False,
                fingerprint={"path": entry_path, "links": []},
                recorded_size_bytes=None,
                size_bytes=1024,
                size_checked_at=T1,
                aria2_count=0,
                incomplete_count=0,
            )
        )
        session.flush()
        for ordinal, (src_id, root_name, direct_path) in enumerate(sources):
            session.add(
                SourceRow(
                    entry_path=entry_path,
                    ordinal=ordinal,
                    source_id=src_id,
                    original_path=direct_path,
                    direct_path=direct_path,
                    derived_entry_path=direct_path,
                    format="lerobot",
                    version="2.1",
                    validation_status=None,
                    storage_root_name=root_name,
                    status="available",
                    checked_at=T1,
                    robot_type="r1lite",
                    fps=30.0,
                    fps_rounded=30,
                    codebase_version="v2.1",
                    meta_checked_at=T1,
                )
            )
            session.add(
                LinkRow(
                    entry_path=entry_path,
                    ordinal=ordinal,
                    name=src_id,
                    source_path=direct_path,
                    source_type="directory",
                    derived_entry_path=f"{entry_path}/{src_id}",
                    observed_target=direct_path,
                    storage_root_name=root_name,
                    status="available",
                    checked_at=T1,
                    size_bytes=512,
                    size_checked_at=T1,
                )
            )


def test_branch_neutral_imports_and_lean_weight_columns() -> None:
    """契约：rdp.models 与 rdp.jobs.model_registry 零违禁导入；ModelWeightRow 严禁 weight_format/source_note。"""
    forbidden_prefixes = (
        "pandas",
        "torch",
        "rdp.jobs.conversion",
        "pillow",
        "PIL",
        "mcap",
        "lerobot",
    )
    model_forbidden = (*forbidden_prefixes, "rdp.jobs", "rdp.infra.storage", "fastapi", "starlette")

    for pkg, denied in (
        (REPO_ROOT / "src/rdp/models", model_forbidden),
        (REPO_ROOT / "src/rdp/jobs/model_registry", (*forbidden_prefixes, "fastapi", "starlette")),
    ):
        for py_file in pkg.rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith(denied), (py_file, alias.name)
                elif isinstance(node, ast.ImportFrom) and node.module is not None:
                    assert not node.module.startswith(denied), (py_file, node.module)

    columns = set(ModelWeightRow.__table__.columns.keys())
    assert "weight_format" not in columns
    assert "source_note" not in columns
    assert {"name", "arch_id", "storage_root_name", "storage_rel_path", "description"} <= columns
    assert {"weight_kind", "dataset_ids_json", "disk_status", "status"} <= columns


def test_templates_include_lingbot_vla_v2_and_lerobot_profiles() -> None:
    """契约：内置预置模板库覆盖 LingBot-VLA v2（5 项 L3 清单）与 0.3/0.4/0.5/0.6+/blank 档位。"""
    templates = list_templates()
    ids = {item.template_id for item in templates}
    assert {
        "lingbot_vla_v2",
        "lerobot_0_3",
        "lerobot_0_4",
        "lerobot_0_5",
        "lerobot_0_6_plus",
        "blank",
    } <= ids
    lingbot = get_template("lingbot_vla_v2")
    assert lingbot is not None
    assert lingbot.slug == "lingbot_vla_v2"
    assert lingbot.name == "LingBot-VLA v2"
    assert len(lingbot.check_spec.manual_checklist) == 5
    # 模板只按架构提供人工清单与档位标签。自动校验配置不再区分架构。
    for template in templates:
        assert template.check_spec.model_dump(
            exclude={"manual_checklist", "lerobot_profile"}
        ) == CheckSpec().model_dump(exclude={"manual_checklist", "lerobot_profile"})
    legacy_spec = CheckSpec.model_validate({})
    assert legacy_spec.require_scalar_columns_unwrapped is False
    assert legacy_spec.require_v3_tasks_string_index is False


@pytest.mark.parametrize("versions", [[], [" v2.1 ", "V3.0", "V3.0", "custom tag"]])
def test_legacy_check_spec_preserves_unused_settings(versions: list[str]) -> None:
    """旧版本标签和互相冲突的历史帧率提示原样读写，不影响架构使用。"""
    spec = CheckSpec.model_validate(
        {"allowed_versions": versions, "min_fps": 60, "max_fps_warn": 30}
    )
    assert spec.to_storage_dict()["allowed_versions"] == versions
    assert spec.min_fps == 60 and spec.max_fps_warn == 30


def test_duplicate_manual_keys_are_rejected() -> None:
    """同一架构的两个人工核对项不能共用答案键。"""
    item = {"key": "pose", "title": "姿态"}
    with pytest.raises(ValueError, match="重复 key"):
        CheckSpec.model_validate({"manual_checklist": [item, item]})


def test_settings_architecture_crud_spec_version_and_overlap(tmp_path: Path) -> None:
    """契约：默认权重设置、架构 CRUD、继承默认根、同根防重/防嵌套、spec_version 递增与目录重置。"""
    engine = _build_engine(tmp_path)
    try:
        _seed_roots(engine)
        admin_ctx = WriteContext(actor=ADMIN_ACTOR, audit=AUDIT, now=T1, role="administrator")

        with session_scope(engine) as session:
            # 1. 全局默认设置拒绝 dataset 用途或只读权重根。
            assert get_model_settings(session).default_storage_root_name is None
            with pytest.raises(ModelInputError):
                update_model_settings(
                    session,
                    default_storage_root_name="disk_ds_a",
                    default_base_rel_dir="_models",
                    ctx=admin_ctx,
                )
            with pytest.raises(ModelInputError):
                update_model_settings(
                    session,
                    default_storage_root_name="nas_weights_ro",
                    default_base_rel_dir="_models",
                    ctx=admin_ctx,
                )
            settings = update_model_settings(
                session,
                default_storage_root_name="nas_weights",
                default_base_rel_dir="_models",
                ctx=admin_ctx,
            )
            assert settings.default_storage_root_name == "nas_weights"
            assert settings.default_base_rel_dir == "_models"

            # 2. 从 LingBot-VLA v2 模板创建并自动继承默认权重根。
            arch1 = create_architecture(
                session,
                CreateArchitectureInput(
                    slug="lingbot_vla_v2",
                    name="LingBot-VLA v2",
                    template_id="lingbot_vla_v2",
                ),
                ctx=admin_ctx,
            )
            assert arch1.storage_root_name == "nas_weights"
            assert arch1.base_rel_dir == "_models/lingbot_vla_v2"
            assert arch1.dir_status == "pending_create"
            assert arch1.spec_version == 1
            assert arch1.full_weights_path == "/srv/fake_storage/nas_weights/_models/lingbot_vla_v2"

            # 3. 同存储根内禁止重复目录或父子嵌套目录。
            with pytest.raises(ModelConflictError):
                create_architecture(
                    session,
                    CreateArchitectureInput(
                        slug="nested_child",
                        name="嵌套子目录架构",
                        storage_root_name="nas_weights",
                        base_rel_dir="_models/lingbot_vla_v2/sub",
                    ),
                    ctx=admin_ctx,
                )
            with pytest.raises(ModelConflictError):
                create_architecture(
                    session,
                    CreateArchitectureInput(
                        slug="nested_parent",
                        name="嵌套父目录架构",
                        storage_root_name="nas_weights",
                        base_rel_dir="_models",
                    ),
                    ctx=admin_ctx,
                )

            # 4. 克隆创建并选择先留空存储目录。
            arch2 = create_architecture(
                session,
                CreateArchitectureInput(
                    slug="lingbot_vla_v2_clone",
                    name="LingBot 克隆版",
                    clone_from_arch_id=arch1.arch_id,
                    inherit_default_storage=False,
                ),
                ctx=admin_ctx,
            )
            assert arch2.storage_root_name is None
            assert arch2.base_rel_dir is None
            assert arch2.check_spec == arch1.check_spec

            # 5. 仅修改显示名不动 dir_status 也不递增 spec_version。
            from rdp.models.models import ModelArchitectureRow

            row1 = session.get(ModelArchitectureRow, arch1.arch_id)
            assert row1 is not None
            row1.dir_status = "ready"
            row1.dir_checked_at = T1
            session.flush()

            renamed = update_architecture(
                session,
                arch1.arch_id,
                UpdateArchitectureInput(name="LingBot-VLA v2 主线"),
                ctx=admin_ctx,
            )
            assert renamed.spec_version == 1
            assert renamed.dir_status == "ready"

            # 6. 旧阈值不再使报告过期，修改人工清单才递增版本。
            updated_spec = arch1.check_spec.model_copy(update={"min_cameras_warn": 2})
            unchanged = update_architecture(
                session,
                arch1.arch_id,
                UpdateArchitectureInput(check_spec=updated_spec),
                ctx=admin_ctx,
            )
            assert unchanged.spec_version == 1
            updated_spec = arch1.check_spec.model_copy(update={"manual_checklist": ()})
            bumped = update_architecture(
                session,
                arch1.arch_id,
                UpdateArchitectureInput(check_spec=updated_spec),
                ctx=admin_ctx,
            )
            assert bumped.spec_version == 2
            assert bumped.dir_status == "ready"

            rebound = update_architecture(
                session,
                arch1.arch_id,
                UpdateArchitectureInput(weights_rel_dir="checkpoints"),
                ctx=admin_ctx,
            )
            assert rebound.dir_status == "pending_create"
            assert rebound.effective_weights_rel_dir == "_models/lingbot_vla_v2/checkpoints"

            # 7. 停用与恢复。
            retired = retire_architecture(session, arch2.arch_id, ctx=admin_ctx)
            assert retired.status == "retired"
            active_only = list_architectures(session, include_retired=False)
            assert [item.arch_id for item in active_only] == [arch1.arch_id]
            restored = reactivate_architecture(session, arch2.arch_id, ctx=admin_ctx)
            assert restored.status == "active"

            # 审计操作码全部落库。
            ops = set(session.scalars(select(OperationLogRow.operation)))
            assert {
                OperationType.UPDATE_MODEL_SETTINGS.value,
                OperationType.CREATE_MODEL_ARCHITECTURE.value,
                OperationType.UPDATE_MODEL_ARCHITECTURE.value,
                OperationType.RETIRE_MODEL_ARCHITECTURE.value,
                OperationType.RESTORE_MODEL_ARCHITECTURE.value,
            } <= ops
    finally:
        engine.dispose()


def test_weights_acl_isolation_and_no_disk_delete(tmp_path: Path) -> None:
    """契约：权重一级目录名校验、ACL 读写拦截与列表过滤、归档/停用/恢复及按数据集反查。"""
    engine = _build_engine(tmp_path)
    try:
        _seed_roots(engine)
        _seed_dataset(
            engine,
            dataset_id="ds-visible",
            name="可见数据集",
            data_signature="sig-v1",
            sources=(("s1", "disk_ds_a", "/srv/fake_storage/ds_a/libero"),),
        )
        _seed_dataset(
            engine,
            dataset_id="ds-hidden",
            name="隐藏数据集",
            data_signature="sig-h1",
            sources=(("s2", "disk_ds_secret", "/srv/fake_storage/ds_secret/private"),),
        )
        admin_ctx = WriteContext(actor=ADMIN_ACTOR, audit=AUDIT, now=T1, role="administrator")
        member_ctx = WriteContext(actor=MEMBER_ACTOR, audit=AUDIT, now=T2, role="member")
        member_scope = ActorScope(account_id=2, role="member")
        admin_scope = ActorScope(account_id=1, role="administrator")

        with session_scope(engine) as session:
            arch_pub = create_architecture(
                session,
                CreateArchitectureInput(
                    slug="pub_arch",
                    name="公开架构",
                    storage_root_name="nas_weights",
                    base_rel_dir="pub_arch",
                ),
                ctx=admin_ctx,
            )
            arch_sec = create_architecture(
                session,
                CreateArchitectureInput(
                    slug="sec_arch",
                    name="私密架构",
                    storage_root_name="nas_weights_secret",
                    base_rel_dir="sec_arch",
                ),
                ctx=admin_ctx,
            )

            # 非法多级路径或穿越名必须被拒绝。
            for bad_rel in ("a/b", "../escape", ".hidden", "sub\\dir"):
                with pytest.raises(ModelInputError):
                    create_weight(
                        session,
                        CreateWeightInput(
                            arch_id=arch_pub.arch_id,
                            name="bad",
                            storage_rel_path=bad_rel,
                        ),
                        ctx=admin_ctx,
                    )

            # 普通成员对 nas_weights 仅有 read 权限，手动登记必须 403 拒绝。
            with pytest.raises(AuthorizationError):
                create_weight(
                    session,
                    CreateWeightInput(
                        arch_id=arch_pub.arch_id,
                        name="member-try",
                        storage_rel_path="run-01",
                    ),
                    ctx=member_ctx,
                )

            w_pub = create_weight(
                session,
                CreateWeightInput(
                    arch_id=arch_pub.arch_id,
                    name="lingbot-base-v1",
                    storage_rel_path="lingbot-base-v1",
                    description="基础权重",
                    weight_kind="base",
                    dataset_ids=("ds-visible", "ds-hidden"),
                ),
                ctx=admin_ctx,
            )
            assert w_pub.full_disk_path == "/srv/fake_storage/nas_weights/pub_arch/lingbot-base-v1"

            w_sec = create_weight(
                session,
                CreateWeightInput(
                    arch_id=arch_sec.arch_id,
                    name="secret-run",
                    storage_rel_path="secret-run",
                    weight_kind="posttrain",
                    dataset_ids=("ds-visible",),
                ),
                ctx=admin_ctx,
            )

            # 同位置/同名防重。
            with pytest.raises(ModelConflictError):
                create_weight(
                    session,
                    CreateWeightInput(
                        arch_id=arch_pub.arch_id,
                        name="another-name",
                        storage_rel_path="lingbot-base-v1",
                    ),
                    ctx=admin_ctx,
                )

            # 成员视角：仅见公开权重、不可见私密权重且直查私密权重报 403；私密架构不泄露物理路径。
            member_list = list_weights(session, scope=member_scope, filters=WeightFilter())
            assert member_list.total_count == 1
            assert member_list.items[0].weight_id == w_pub.weight_id
            # 权重内软引用的禁访数据集 ID 对成员亦脱敏隐藏。
            assert member_list.items[0].dataset_ids == ("ds-visible",)

            with pytest.raises(AuthorizationError):
                get_weight(session, w_sec.weight_id, scope=member_scope)

            member_sec_arch = get_architecture(session, arch_sec.arch_id, scope=member_scope)
            assert member_sec_arch.full_base_path is None
            assert member_sec_arch.full_weights_path is None
            assert member_sec_arch.weight_count == 0

            # 管理员编辑权重并归档/恢复。
            updated = update_weight(
                session,
                w_pub.weight_id,
                UpdateWeightInput(weight_kind="pretrain", description="更新备注"),
                ctx=admin_ctx,
            )
            assert updated.weight_kind == "pretrain"
            assert updated.description == "更新备注"

            archived = set_weight_status(session, w_pub.weight_id, status="archived", ctx=admin_ctx)
            assert archived.status == "archived"
            reactivated = set_weight_status(
                session, w_pub.weight_id, status="active", ctx=admin_ctx
            )
            assert reactivated.status == "active"

            # 按数据集反查关联权重遵循 ACL。
            assert len(list_weights_for_dataset(session, "ds-visible", scope=admin_scope)) == 2
            member_ds_weights = list_weights_for_dataset(session, "ds-visible", scope=member_scope)
            assert [item.weight_id for item in member_ds_weights] == [w_pub.weight_id]
    finally:
        engine.dispose()


def test_freshness_rebuild_index_persistence_and_cross_root_manifest_cropping(
    tmp_path: Path,
) -> None:
    """契约：data_signature/spec_version 驱动 6 态新鲜度、重建索引保留核验记录、跨根清单裁剪禁访根子集。"""
    engine = _build_engine(tmp_path)
    try:
        _seed_roots(engine)
        # 跨根数据集：一个子集在可读根 disk_ds_a，另一个子集在禁访根 disk_ds_secret。
        _seed_dataset(
            engine,
            dataset_id="ds-cross",
            name="跨根数据集",
            data_signature="sig-1",
            sources=(
                ("s-pub", "disk_ds_a", "/srv/fake_storage/ds_a/sub_pub"),
                ("s-sec", "disk_ds_secret", "/srv/fake_storage/ds_secret/sub_sec"),
            ),
        )
        _seed_dataset(
            engine,
            dataset_id="ds-only-secret",
            name="纯禁访数据集",
            data_signature="sig-sec",
            sources=(("s-only", "disk_ds_secret", "/srv/fake_storage/ds_secret/only"),),
        )
        admin_ctx = WriteContext(actor=ADMIN_ACTOR, audit=AUDIT, now=T1, role="administrator")
        admin_scope = ActorScope(account_id=1, role="administrator")
        member_scope = ActorScope(account_id=2, role="member")

        with session_scope(engine) as session:
            arch = create_architecture(
                session,
                CreateArchitectureInput(
                    slug="vla_check",
                    name="VLA 核验架构",
                    template_id="lingbot_vla_v2",
                    inherit_default_storage=False,
                ),
                ctx=admin_ctx,
            )
            session.add(
                DatasetArchitectureCheckRow(
                    dataset_id="ds-cross",
                    arch_id=arch.arch_id,
                    last_job_id=10,
                    checked_data_signature="sig-1",
                    checked_spec_version=1,
                    auto_verdict="pass",
                    subset_total=2,
                    subset_passed=2,
                    subset_warned=0,
                    subset_failed=0,
                    subset_skipped_offline=0,
                    auto_report_json={
                        "version": 1,
                        "subsets": [
                            {
                                "subset_path": "/srv/fake_storage/ds_a/libero_v3/sub_pub",
                                "storage_root_name": "disk_ds_a",
                                "verdict": "pass",
                                "shallow": {
                                    "codebase_version": "v2.1",
                                    "fps": 30.0,
                                    "state_shape": [14],
                                    "action_shape": [7],
                                },
                            },
                            {
                                "subset_path": "/srv/fake_storage/ds_secret/sub_sec",
                                "storage_root_name": "disk_ds_secret",
                                "verdict": "pass",
                                "shallow": {
                                    "codebase_version": "v2.1",
                                    "fps": 30.0,
                                    "state_shape": [2, 4],
                                    "action_shape": [8],
                                },
                            },
                        ],
                    },
                    pipeline_decision="pending_review",
                    checked_at=T1,
                )
            )
            session.flush()

            # 1. 人工复核保存与审计日志。
            reviewed = save_manual_review(
                session,
                arch.arch_id,
                "ds-cross",
                ManualReviewInput(
                    manual_checklist=(
                        ManualChecklistAnswer(
                            key="state_action_semantics", status="pass", note="维度顺序正确"
                        ),
                    ),
                    pipeline_decision="ready",
                    decision_note="准予进入训练",
                ),
                ctx=admin_ctx,
            )
            assert reviewed.freshness == "fresh"
            assert reviewed.pipeline_decision == "ready"
            assert reviewed.reviewed_by_name == "管理员"

            # 2. 成员准入矩阵彻底隐藏纯禁访数据集，且跨根数据集的详情与清单裁剪禁访根子集！
            member_matrix = list_admission_matrix(session, arch.arch_id, scope=member_scope)
            assert [item.dataset_id for item in member_matrix.items] == ["ds-cross"]

            with pytest.raises(AuthorizationError):
                get_dataset_arch_check(session, arch.arch_id, "ds-only-secret", scope=member_scope)
            with pytest.raises(AuthorizationError):
                list_checks_for_dataset(session, "ds-only-secret", scope=member_scope)

            member_detail = get_dataset_arch_check(
                session, arch.arch_id, "ds-cross", scope=member_scope
            )
            assert member_detail.auto_report is not None
            assert "/srv/fake_storage/ds_secret" not in str(member_detail.auto_report)
            assert len(member_detail.dataset_links) == 1
            assert "/srv/fake_storage/ds_secret" not in str(member_detail.dataset_links)
            admin_detail = get_dataset_arch_check(
                session, arch.arch_id, "ds-cross", scope=admin_scope
            )
            assert len(admin_detail.dataset_links) == 2

            member_manifest = export_passed_manifest(
                session,
                arch.arch_id,
                scope=member_scope,
                now=T2,
                options=ManifestExportOptions(only_ready=True, exclude_stale=True),
            )
            assert member_manifest.schema_version == "1.0"
            assert member_manifest.export_filters.only_ready is True
            assert member_manifest.export_filters.exclude_stale is True
            assert member_manifest.export_filters.include_warn is True
            assert member_manifest.dataset_count == 1
            assert member_manifest.subset_count == 1
            assert member_manifest.datasets[0].robot_model == "r1lite"
            pub_sub = member_manifest.datasets[0].passed_subsets[0]
            assert pub_sub.subset_path == "/srv/fake_storage/ds_a/libero_v3/sub_pub"
            assert pub_sub.subset_rel_path == "libero_v3/sub_pub"
            assert pub_sub.state_dim == 14
            assert pub_sub.action_dim == 7

            admin_manifest = export_passed_manifest(
                session, arch.arch_id, scope=admin_scope, now=T2
            )
            assert admin_manifest.subset_count == 2
            assert admin_manifest.datasets[0].passed_subsets[1].state_dim == 8
            assert admin_manifest.datasets[0].passed_subsets[1].subset_rel_path == "sub_sec"

            # 3. data_signature 变动 -> stale_data；再升 spec_version -> stale_both。
            ds_row = session.get(DatasetRow, "ds-cross")
            assert ds_row is not None
            ds_row.data_signature = "sig-2"
            session.flush()
            assert (
                get_dataset_arch_check(
                    session, arch.arch_id, "ds-cross", scope=admin_scope
                ).freshness
                == "stale_data"
            )

            update_architecture(
                session,
                arch.arch_id,
                UpdateArchitectureInput(
                    check_spec=arch.check_spec.model_copy(update={"manual_checklist": ()})
                ),
                ctx=admin_ctx,
            )
            stale_both = get_dataset_arch_check(
                session, arch.arch_id, "ds-cross", scope=admin_scope
            )
            assert stale_both.freshness == "stale_both"
            stale_matrix = list_admission_matrix(
                session,
                arch.arch_id,
                scope=admin_scope,
                filters=AdmissionMatrixFilter(only_stale=True),
            )
            assert [item.dataset_id for item in stale_matrix.items] == ["ds-cross"]

            # 4. 全量清空重建 datasets 索引表：永久核验与人工审核结论完好无损！
            session.execute(delete(DatasetRow))
            session.flush()
            still_there = session.scalar(
                select(DatasetArchitectureCheckRow).where(
                    DatasetArchitectureCheckRow.dataset_id == "ds-cross",
                    DatasetArchitectureCheckRow.arch_id == arch.arch_id,
                )
            )
            assert still_there is not None
            assert still_there.pipeline_decision == "ready"
            assert still_there.decision_note == "准予进入训练"
            removed_matrix = list_admission_matrix(
                session,
                arch.arch_id,
                scope=admin_scope,
                filters=AdmissionMatrixFilter(include_removed=True),
            )
            assert removed_matrix.items[0].freshness == "dataset_removed"
            assert removed_matrix.items[0].dataset_removed is True
    finally:
        engine.dispose()

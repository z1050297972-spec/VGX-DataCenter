"""Wave 2 模型准入矩阵列延迟加载、SQLite json_each 权重反查与快照锁外读取契约测试。"""

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

import pytest
from httpx import Client
from sqlalchemy import event

import rdp.api.models as models_api
from rdp.api import create_app
from rdp.api.jobs import configure_jobs
from rdp.api.models import configure_models
from rdp.infra.config import PlatformConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.state import initialize_state, state_paths
from rdp.jobs.model_registry import (
    MODEL_WEIGHTS_SCAN_TYPE,
    WeightsScanCandidate,
    WeightsScanSnapshot,
    write_weights_scan_snapshot,
)
from rdp.jobs.registry import production_registry
from rdp.models import (
    ActorScope,
    CheckSpec,
    CreateArchitectureInput,
    CreateWeightInput,
    DatasetArchitectureCheckRow,
    WriteContext,
    create_architecture,
    create_weight,
    list_admission_matrix,
    list_weights_for_dataset,
)
from rdp.storage_access import StoragePermission, StorageRootRow, StorageUsageKind
from tests.accounts.account_api_support import ORIGIN, api_case
from tests.accounts.accounts_support import NOW
from tests.jobs.scheduling.jobs_scheduling_support import catalog_fixture
from tests.models.test_model_jobs import (
    ADMIN,
    AUDIT,
    T1,
    insert_indexed_ds,
    setup_worker_env,
)
from tests.support.http_client import TestClient


def test_list_admission_matrix_defers_heavy_json_and_list_weights_uses_json_each(
    tmp_path: Path,
) -> None:
    """验证契约：准入矩阵列表延迟加载大 JSON 列，按数据集反查权重通过 SQLite json_each 精确过滤。"""
    engine, _paths, _clock, _deps, root_dirs = setup_worker_env(tmp_path)
    try:
        ds1_path = root_dirs["ds_root_1"] / "ds_one"
        ds10_path = root_dirs["ds_root_1"] / "ds_ten"
        ds1_path.mkdir(parents=True)
        ds10_path.mkdir(parents=True)
        insert_indexed_ds(
            engine,
            dataset_id="ds-1",
            name="ds_one",
            data_signature="sig-1",
            sources=(("ds_root_1", "lerobot", ds1_path),),
        )
        insert_indexed_ds(
            engine,
            dataset_id="ds-10",
            name="ds_ten",
            data_signature="sig-10",
            sources=(("ds_root_1", "lerobot", ds10_path),),
        )

        with session_scope(engine) as session:
            ctx = WriteContext(actor=ADMIN, audit=AUDIT, now=T1, role="administrator")
            arch = create_architecture(
                session,
                CreateArchitectureInput(
                    slug="wave2_arch",
                    name="Wave2 架构",
                    storage_root_name="weights_root",
                    base_rel_dir="models/wave2_arch",
                    check_spec=CheckSpec(),
                ),
                ctx=ctx,
            )
            w1 = create_weight(
                session,
                CreateWeightInput(
                    arch_id=arch.arch_id,
                    name="ckpt-1",
                    storage_rel_path="ckpt-1",
                    dataset_ids=("ds-1",),
                ),
                ctx=ctx,
            )
            create_weight(
                session,
                CreateWeightInput(
                    arch_id=arch.arch_id,
                    name="ckpt-10",
                    storage_rel_path="ckpt-10",
                    dataset_ids=("ds-10",),
                ),
                ctx=ctx,
            )
            session.add(
                DatasetArchitectureCheckRow(
                    dataset_id="ds-1",
                    arch_id=arch.arch_id,
                    last_job_id=None,
                    checked_data_signature="sig-1",
                    checked_spec_version=arch.spec_version,
                    auto_verdict="pass",
                    subset_total=1,
                    subset_passed=1,
                    subset_warned=0,
                    subset_failed=0,
                    subset_skipped_offline=0,
                    auto_report_json={"huge": "x" * 64_000},
                    manual_checklist_json={"q1": "y" * 16_000},
                    pipeline_decision="ready",
                    decision_note=None,
                    checked_at=T1,
                    reviewed_by_id=1,
                    reviewed_by_name="管理员",
                    reviewed_at=T1,
                )
            )

        captured_sql: list[str] = []

        def record_selects(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            if statement.lstrip().upper().startswith("SELECT"):
                captured_sql.append(statement)

        scope = ActorScope(account_id=1, role="administrator")
        event.listen(engine, "before_cursor_execute", record_selects)
        try:
            with session_scope(engine, read_only=True) as session:
                matrix = list_admission_matrix(session, arch.arch_id, scope=scope)
                matched_weights = list_weights_for_dataset(session, "ds-1", scope=scope)
        finally:
            event.remove(engine, "before_cursor_execute", record_selects)

        assert matrix.total_count == 2
        check_selects = [s for s in captured_sql if "FROM dataset_architecture_checks" in s]
        assert len(check_selects) == 1
        assert "auto_report_json" not in check_selects[0]
        assert "manual_checklist_json" not in check_selects[0]

        assert [w.weight_id for w in matched_weights] == [w1.weight_id]
        weight_selects = [s for s in captured_sql if "FROM model_weights" in s]
        assert any("json_each" in s for s in weight_selects)
    finally:
        engine.dispose()


def test_post_model_weight_reads_snapshot_before_begin_immediate_and_bounds_manifest_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：登记权重在进入 BEGIN IMMEDIATE 前读取扫描快照；清单保存时间戳 LRU 有界且清理异常被安全抑制。"""
    api_state = tmp_path / "api_state"
    weights_pub = tmp_path / "weights_pub"
    weights_pub.mkdir(parents=True)
    with api_case(api_state) as base:
        registry = production_registry()
        api_paths = state_paths(
            PlatformConfig(state_dir=api_state),
            tuple(item.display_name for item in registry.definitions()),
        )
        initialize_state(api_paths)
        with session_scope(base.engine) as session:
            session.add(
                StorageRootRow(
                    name="weights_pub",
                    path=str(weights_pub),
                    mount_point=None,
                    uuid=None,
                    nfs_export=None,
                    writable=True,
                    usage_kind=StorageUsageKind.MODEL_WEIGHTS.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
            ctx = WriteContext(actor=ADMIN, audit=AUDIT, now=NOW, role="administrator")
            api_arch = create_architecture(
                session,
                CreateArchitectureInput(
                    slug="api_snap_arch",
                    name="API 快照架构",
                    storage_root_name="weights_pub",
                    base_rel_dir="models/api_snap_arch",
                    inherit_default_storage=False,
                    check_spec=CheckSpec(),
                ),
                ctx=ctx,
            )
            api_arch_id = api_arch.arch_id
            from rdp.jobs.records import NewJob, insert_job

            scan_def = registry.lookup(MODEL_WEIGHTS_SCAN_TYPE)
            assert scan_def is not None
            scan_job = insert_job(
                session,
                NewJob(
                    scan_def, {"arch_id": api_arch_id, "auto_register": False}, ADMIN, NOW, None
                ),
            )
            scan_job_id = scan_job.job_id

        write_weights_scan_snapshot(
            api_paths,
            WeightsScanSnapshot(
                job_id=scan_job_id,
                arch_id=api_arch_id,
                arch_slug="api_snap_arch",
                storage_root_name="weights_pub",
                weights_base_rel_dir="models/api_snap_arch/weights",
                scanned_at=NOW,
                root_online=True,
                dir_exists=True,
                existing_updated=0,
                missing_marked=0,
                transferring_count=0,
                auto_registered_count=0,
                bare_file_count=0,
                unregistered_candidates=(
                    WeightsScanCandidate(
                        storage_rel_path="cand_v1",
                        full_disk_path=str(weights_pub / "models/api_snap_arch/weights/cand_v1"),
                        size_bytes=256,
                        file_count=1,
                        disk_status="present",
                    ),
                ),
            ),
        )

        app = create_app(None, database=base.engine, clock=base.clock)
        app.state.account_service = base.service
        configure_jobs(app, api_paths, registry, scheduling=catalog_fixture(registry))
        configure_models(app, engine=base.engine, paths=api_paths, state_dir=api_paths.root)

        in_write_txn = False
        snapshot_read_under_write_lock: list[bool] = []
        real_read_snapshot = models_api.read_weights_scan_snapshot

        def track_sql(
            _conn: Any,
            _cursor: Any,
            statement: str,
            _parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            nonlocal in_write_txn
            upper = statement.strip().upper()
            if upper == "BEGIN IMMEDIATE":
                in_write_txn = True
            elif upper in {"COMMIT", "ROLLBACK"}:
                in_write_txn = False

        def wrapped_read_snapshot(target_paths: Any, job_id: int) -> WeightsScanSnapshot | None:
            snapshot_read_under_write_lock.append(in_write_txn)
            return real_read_snapshot(target_paths, job_id)

        monkeypatch.setattr(models_api, "read_weights_scan_snapshot", wrapped_read_snapshot)

        with TestClient(app, raise_server_exceptions=False, headers={"Origin": ORIGIN}) as tc:
            case = replace(base, app=app, client=cast(Client, tc))
            assert case.login().status_code == 200
            event.listen(base.engine, "before_cursor_execute", track_sql)
            try:
                reg_resp = case.client.post(
                    "/api/models/weights",
                    json={
                        "arch_id": api_arch_id,
                        "name": "候选权重 v1",
                        "storage_rel_path": "cand_v1",
                        "weight_kind": "pretrain",
                        "dataset_ids": [],
                    },
                )
            finally:
                event.remove(base.engine, "before_cursor_execute", track_sql)

            assert reg_resp.status_code == 201, reg_resp.text
            assert reg_resp.json()["disk_status"] == "present"
            assert reg_resp.json()["size_bytes"] == 256
            assert snapshot_read_under_write_lock == [False]

            # 验证保存清单接口更新时间戳且容量严格不超过 256，并在 replace+unlink 双重 OSError 下平稳返回结构化 502。
            mod_ns = vars(models_api)
            record_fn = cast(Callable[[int, int], None], mod_ns["_record_manifest_save_timestamp"])
            save_ts = cast(OrderedDict[tuple[int, int], float], mod_ns["_MANIFEST_SAVE_TS"])
            save_ts.clear()
            for idx in range(300):
                record_fn(idx, api_arch_id)
            assert len(save_ts) == 256

            def fail_replace(_self: Path, _target: Path) -> Path:
                raise OSError("模拟原子替换磁盘满")

            def fail_unlink(_self: Path, missing_ok: bool = False) -> None:
                _ = missing_ok
                raise OSError("模拟临时文件清理失败")

            monkeypatch.setattr(Path, "replace", fail_replace)
            monkeypatch.setattr(Path, "unlink", fail_unlink)
            err_resp = case.client.post(
                f"/api/models/architectures/{api_arch_id}/manifest/save", json={}
            )
            assert err_resp.status_code == 502
            assert err_resp.json()["diagnostics"][0]["rule"] == "models.manifest.save"

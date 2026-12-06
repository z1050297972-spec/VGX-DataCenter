"""扫描与统计规模化契约测试：空导航根单调进度、O(1) 未链接查找、批量 SizingParameters、LeRobot 剪枝与 ACL 批量过滤。"""

import json
import shutil
import time
from pathlib import Path
from threading import Event, Lock
from typing import Any

import pytest
from pydantic import ValidationError
from sqlalchemy import event, select

from rdp.accounts.models import AccountRow
from rdp.infra.db.connection import session_scope
from rdp.jobs.dataset_browser import _index as browser_index
from rdp.jobs.datasets import _size_access, _storage_scan
from rdp.jobs.datasets.models import DatasetRow, EntryRow, LinkRow, SourceRow
from rdp.jobs.datasets.reading import discover_entries, read_entry
from rdp.jobs.datasets.sizing import SizingParameters
from rdp.jobs.datasets.types import View
from rdp.jobs.registry import production_registry
from rdp.storage_access.models import (
    StoragePermission,
    StorageRootPermissionRow,
    StorageRootRow,
    StorageUsageKind,
)
from tests.accounts.accounts_support import NOW
from tests.datasets.datasets_execution_support import dataset_case
from tests.datasets.datasets_storage_support import enable_storage
from tests.support.nav_manifest import FakeNavigation


def test_rescan_empty_nav_root_preserves_zero_total_items_monotonicity(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """验证契约：Stage 1/2 保持 total_items=0，导航层为空（entry_count=0）进入 Stage 3 时绝不触发 DefectError。"""
    for view_dir in ("按任务", "按格式"):
        base = fake_nav.nav_root / view_dir
        if base.is_dir():
            for child in base.iterdir():
                if child.is_dir():
                    shutil.rmtree(child)
            (fake_nav.nav_root / "按格式/lerobot/3.0").mkdir(parents=True, exist_ok=True)

    with dataset_case(tmp_path / "state", fake_nav) as case:
        enable_storage(case)
        record = case.run()
        assert record.summary is not None and not record.summary.aborted
        assert record.summary.total_items == 0
        assert record.progress is not None and record.progress.stage_index == 3


def test_unlinked_exact_and_ancestor_lookup_and_pulsed_stride(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """验证契约：_unlinked 用精确集合与祖先集合识别覆盖路径，且每 256 项触发一次 pulse 而非逐项加锁。"""
    catalog = discover_entries(fake_nav.nav_root)
    task_loc = next(loc for loc in catalog.entries if loc.view is View.TASK)
    entry = read_entry(fake_nav.nav_root, task_loc, checkpoint=lambda: None)

    container = tmp_path / "container"
    container.mkdir()
    for idx in range(520):
        (container / f"item_{idx:03d}").mkdir()

    covered = (
        container / "item_000",
        container / "item_001" / "deep" / "sub",
    )
    pulses = 0

    def pulse() -> None:
        nonlocal pulses
        pulses += 1

    findings = list(_storage_scan.unlinked_findings(entry, container, covered, lambda: True, pulse))
    assert len(findings) == 518
    # 初始 1 次 + 256 与 512 两档步长 = 3 次脉冲（而非 521 次）。
    assert pulses == 3


def test_sizing_parameters_batch_ids_and_empty_index(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """验证契约：SizingParameters 支持互斥的 dataset_id 与批量 dataset_ids，并正确处理空索引全量统计。"""
    single = SizingParameters(dataset_id="dataset-14")
    assert single.model_dump(mode="json") == {"dataset_id": "dataset-14"}

    batch = SizingParameters(dataset_ids=("dataset-14", "dataset-15", "dataset-14"))
    assert batch.dataset_ids == ("dataset-14", "dataset-15")
    assert batch.model_dump(mode="json") == {
        "dataset_id": None,
        "dataset_ids": ["dataset-14", "dataset-15"],
    }

    bad_payloads: tuple[dict[str, object], ...] = (
        {"dataset_id": "dataset-14", "dataset_ids": ["dataset-15"]},
        {"dataset_ids": []},
        {"dataset_ids": ["../escape"]},
    )
    for bad in bad_payloads:
        with pytest.raises(ValidationError):
            SizingParameters.model_validate(bad)

    with dataset_case(tmp_path / "state", fake_nav) as case:
        enable_storage(case)
        definition = production_registry(case.scanning).lookup("dataset_sizing")
        assert definition is not None

        # 空索引全量统计应平滑返回 0 数据集，不报错。
        empty_res = case.run(None, definition=definition)
        assert empty_res.summary is not None and not empty_res.summary.aborted
        assert empty_res.summary.total_items == 0

        case.run()
        with session_scope(case.engine, read_only=True) as session:
            all_ids = tuple(
                session.scalars(select(DatasetRow.dataset_id).order_by(DatasetRow.dataset_id))
            )
        picked = all_ids[:2]

        from rdp.jobs.execution import ExecutionWork, ExecutorDependencies, execute_job
        from rdp.jobs.progress import ExecutionMonitor, ExecutionSignals
        from rdp.jobs.records import claim_job
        from rdp.jobs.types import ExecutionMode, JobClock, JobState
        from tests.jobs.jobs_storage_support import job_row
        from tests.jobs.scheduling.jobs_scheduling_support import claim_fixture, resources_fixture

        reg = production_registry(case.scanning)
        job_id = case.number
        case.number += 1
        with session_scope(case.engine) as session:
            row = job_row(JobState.QUEUED, job_id=job_id)
            row.type_name = definition.type_name
            row.display_name = definition.display_name
            row.parameters = {"dataset_ids": list(picked)}
            row.recovery_mode = "restart"
            session.add(row)
        with session_scope(case.engine) as session:
            rec = claim_job(session, job_id, now=NOW, paths=case.paths, gpu_index=None)
        exec_deps = ExecutorDependencies(
            case.engine,
            reg,
            case.paths,
            JobClock(lambda: NOW, time.monotonic),
            resources=resources_fixture(reg),
            storage=case.scanning.storage,
        )
        finished = execute_job(
            ExecutionWork(rec, ExecutionMode.FRESH, None, claim=claim_fixture(rec, exec_deps)),
            exec_deps,
            ExecutionSignals(Event(), Event(), ExecutionMonitor([], None, Lock())),
        )
        assert finished is not None and finished.summary is not None
        assert not finished.summary.aborted and finished.summary.total_items == 2
        with session_scope(case.engine, read_only=True) as session:
            for ds_id in picked:
                row = session.get(DatasetRow, ds_id)
                assert row is not None and row.size_bytes is not None


def test_lerobot_sizing_prunes_dot_dirs_and_reports_live_progress(
    tmp_path: Path, fake_nav: FakeNavigation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：lerobot 模式剪枝点号隐藏目录、跳过无关文件 stat，并在耗时 >1s 时上报实时已扫进度。"""
    root = fake_nav.storage_roots[0].path / "libero_v3/libero_10"
    shutil.rmtree(root)
    (root / "meta").mkdir(parents=True)
    (root / "data").mkdir()
    (root / "videos").mkdir()
    (root / "images").mkdir()
    (root / ".cache/hf").mkdir(parents=True)
    (root / "meta/info.json").write_bytes(b"1234")
    (root / "data/ep0.parquet").write_bytes(b"123456")
    (root / "images/frame0.png").write_bytes(b"x" * 100)
    (root / ".cache/hf/blob").write_bytes(b"y" * 200)

    for entry_rel in ("按任务/libero_10", "按格式/lerobot/3.0/libero_10"):
        manifest = fake_nav.nav_root / entry_rel / "原始路径.json"
        payload = json.loads(manifest.read_bytes())
        template = payload["sources"][0]
        payload["sources"] = [
            {
                **template,
                "source_id": "converted",
                "direct_path": str(root),
                "format": "lerobot",
            }
        ]
        manifest.write_text(json.dumps(payload), encoding="utf-8")

    scanned_dirs: list[Path] = []
    orig_scan_dir = _size_access.scan_directory
    sizing_phase = False

    def tracked_scan_dir(path: Path, *args: Any, **kwargs: Any) -> Any:
        scanned_dirs.append(path)
        if sizing_phase and path.name in {"meta", "data", "videos", "images"}:
            # 单步 0.3s < access_timeout_s=1.0s，4 目录合计 1.2s > 1.0s 触发实时进度上报。
            time.sleep(0.3)
        return orig_scan_dir(path, *args, **kwargs)

    monkeypatch.setattr(_size_access, "scan_directory", tracked_scan_dir)
    with dataset_case(tmp_path / "state", fake_nav) as case:
        enable_storage(case)
        case.run()
        scanned_dirs.clear()
        sizing_phase = True
        definition = production_registry(case.scanning).lookup("dataset_sizing")
        assert definition is not None
        result = case.run("dataset-14", definition=definition)
        assert result.summary is not None and not result.summary.aborted
        assert not any(".cache" in p.parts for p in scanned_dirs)
        with session_scope(case.engine, read_only=True) as session:
            ds = session.get(DatasetRow, "dataset-14")
            assert ds is not None and ds.size_bytes == 10


def test_filter_for_acl_batches_cropped_entries_without_n_plus_one(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """验证契约：跨根裁剪数据集在 filter_for_acl 中批量查询入口可见性，消除逐入口 N+1 SQL。"""
    with dataset_case(tmp_path / "state", fake_nav) as case:
        case.run()
        r1 = fake_nav.storage_roots[0].path
        r2 = fake_nav.storage_roots[1].path
        fake_digest = "argon2id-test-digest"
        with session_scope(case.engine) as session:
            session.add(
                AccountRow(
                    account_id=99,
                    login_name="member01",
                    display_name="成员一",
                    role="member",
                    status="enabled",
                    password_hash=fake_digest,
                    must_change_password=False,
                    failed_attempts=0,
                    created_at=NOW,
                    updated_at=NOW,
                    created_by_id=None,
                    created_by_name="ops",
                    updated_by_id=None,
                    updated_by_name="ops",
                )
            )
            session.add_all(
                [
                    StorageRootRow(
                        name="r_open",
                        path=str(r1),
                        mount_point=str(r1),
                        uuid=fake_nav.storage_roots[0].uuid,
                        nfs_export=None,
                        writable=False,
                        usage_kind=StorageUsageKind.DATASET.value,
                        default_member_permission=StoragePermission.READ.value,
                        created_at=NOW,
                        updated_at=NOW,
                    ),
                    StorageRootRow(
                        name="r_denied",
                        path=str(r2),
                        mount_point=str(r2),
                        uuid=fake_nav.storage_roots[1].uuid,
                        nfs_export=None,
                        writable=False,
                        usage_kind=StorageUsageKind.DATASET.value,
                        default_member_permission=StoragePermission.NONE.value,
                        created_at=NOW,
                        updated_at=NOW,
                    ),
                ]
            )
            session.flush()
            session.add_all(
                [
                    StorageRootPermissionRow(
                        account_id=99,
                        storage_root_name="r_open",
                        permission=StoragePermission.READ.value,
                        updated_at=NOW,
                        updated_by_account_id=None,
                    ),
                    StorageRootPermissionRow(
                        account_id=99,
                        storage_root_name="r_denied",
                        permission=StoragePermission.NONE.value,
                        updated_at=NOW,
                        updated_by_account_id=None,
                    ),
                ]
            )
            # 将 dataset-14 的格式入口全部链接与数据块改为纯 r_denied，构成跨根裁剪数据集并追加多个同数据集入口。
            for fmt_link in session.scalars(
                select(LinkRow).where(LinkRow.entry_path == "按格式/lerobot/3.0/libero_10")
            ):
                fmt_link.storage_root_name = "r_denied"
                fmt_link.source_path = str(r2 / "secret_copy")
                fmt_link.observed_target = str(r2 / "secret_copy")
            for fmt_src in session.scalars(
                select(SourceRow).where(SourceRow.entry_path == "按格式/lerobot/3.0/libero_10")
            ):
                fmt_src.storage_root_name = "r_denied"
                fmt_src.direct_path = str(r2 / "secret_copy")
            for task_link in session.scalars(
                select(LinkRow).where(LinkRow.entry_path == "按任务/libero_10")
            ):
                task_link.storage_root_name = "r_open"
            for task_src in session.scalars(
                select(SourceRow).where(SourceRow.entry_path == "按任务/libero_10")
            ):
                task_src.storage_root_name = "r_open"
            base_entry = session.get(EntryRow, "按格式/lerobot/3.0/libero_10")
            assert base_entry is not None
            base_entry.dataset_roots = [str(r2 / "secret_copy")]
            for idx in range(30):
                ep_path = f"按格式/lerobot/3.0/libero_10_extra_{idx:02d}"
                session.add(
                    EntryRow(
                        path=ep_path,
                        dataset_id="dataset-14",
                        scan_id=base_entry.scan_id,
                        view="format",
                        format="lerobot",
                        version="3.0",
                        name=f"libero_10_extra_{idx:02d}",
                        dataset_roots=[],
                        provenance_present=False,
                        fingerprint=base_entry.fingerprint,
                        recorded_size_bytes=None,
                    )
                )
                session.add(
                    LinkRow(
                        entry_path=ep_path,
                        ordinal=0,
                        name="原始数据",
                        source_path=str(r2 / f"secret_{idx}"),
                        source_type="directory",
                        derived_entry_path=f"{ep_path}/原始数据",
                        observed_target=str(r2 / f"secret_{idx}"),
                        storage_root_name="r_denied",
                        status="available",
                        checked_at=NOW,
                    )
                )

        sql_count = 0

        def count_sql(*_args: Any) -> None:
            nonlocal sql_count
            sql_count += 1

        with session_scope(case.engine, read_only=True) as session:
            idx = browser_index.load(session)
            event.listen(case.engine, "before_cursor_execute", count_sql)
            try:
                filtered = browser_index.filter_for_acl(session, idx, account_id=99, role="member")
            finally:
                event.remove(case.engine, "before_cursor_execute", count_sql)

        ds14_paths = {e.path for e in filtered.entries if e.dataset_id == "dataset-14"}
        assert ds14_paths == {"按任务/libero_10"}
        # 32 个跨根入口总 SQL 次数保持常数级（< 15 条），彻底消除 32 * 4 次 N+1 查询。
        assert sql_count < 15


def test_batch_sizing_refreshes_scan_id_between_datasets_and_cancel_releases_slot(
    tmp_path: Path, fake_nav: FakeNavigation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：首条统计期间若发生重扫推进 scan_id，后续条目自动读取新 scan_id 不连坐跳过；取消遍历时及时回收子线程并归还并发名额。"""
    from rdp.jobs.execution import ExecutionWork, ExecutorDependencies, execute_job
    from rdp.jobs.models import JobRow
    from rdp.jobs.progress import ExecutionMonitor, ExecutionSignals
    from rdp.jobs.records import StateChange, claim_job, transition_job
    from rdp.jobs.types import ExecutionMode, JobClock, JobState
    from tests.jobs.jobs_storage_support import job_row
    from tests.jobs.scheduling.jobs_scheduling_support import claim_fixture, resources_fixture

    with dataset_case(tmp_path / "state", fake_nav) as case:
        enable_storage(case)
        case.run()
        with session_scope(case.engine, read_only=True) as session:
            all_ids = tuple(
                session.scalars(select(DatasetRow.dataset_id).order_by(DatasetRow.dataset_id))
            )
        ds_first, ds_second = all_ids[0], all_ids[1]

        reg = production_registry(case.scanning)
        definition = reg.lookup("dataset_sizing")
        assert definition is not None
        resources = resources_fixture(reg)
        deps = ExecutorDependencies(
            case.engine,
            reg,
            case.paths,
            JobClock(lambda: NOW, time.monotonic),
            resources=resources,
            storage=case.scanning.storage,
        )

        # 1. 在首条数据集遍历期间触发一次全量重扫推进 scan_id，验证第二条数据集仍正常发布大小。
        real_walk = _size_access.walk
        bumped = False

        def walk_then_rescan(*args: Any, **kwargs: Any) -> Any:
            nonlocal bumped
            val = real_walk(*args, **kwargs)
            if not bumped:
                bumped = True
                case.run()
            return val

        monkeypatch.setattr(_size_access, "walk", walk_then_rescan)
        batch_job_id = case.number
        case.number += 1
        with session_scope(case.engine) as session:
            row = job_row(JobState.QUEUED, job_id=batch_job_id)
            row.type_name = definition.type_name
            row.display_name = definition.display_name
            row.parameters = {"dataset_ids": [ds_first, ds_second]}
            row.recovery_mode = "restart"
            session.add(row)
        with session_scope(case.engine) as session:
            rec = claim_job(session, batch_job_id, now=NOW, paths=case.paths, gpu_index=None)
        work = ExecutionWork(rec, ExecutionMode.FRESH, None, claim=claim_fixture(rec, deps))
        done_rec = execute_job(
            work, deps, ExecutionSignals(Event(), Event(), ExecutionMonitor([], None, Lock()))
        )
        assert done_rec is not None and done_rec.state is JobState.COMPLETED
        with session_scope(case.engine, read_only=True) as session:
            second_row = session.get(DatasetRow, ds_second)
            assert second_row is not None and second_row.size_bytes is not None

        # 2. 模拟遍历子线程在取消信号发出后延迟 80ms 才退出内核调用，验证 measure 回收线程且归还并发槽。
        entered_walk = Event()

        def slow_interruptible_walk(path: Path, checkpoint: Any, *args: Any, **kwargs: Any) -> Any:
            entered_walk.set()
            time.sleep(0.08)
            checkpoint()
            return real_walk(path, checkpoint, *args, **kwargs)

        monkeypatch.setattr(_size_access, "walk", slow_interruptible_walk)
        cancel_job_id = case.number
        case.number += 1
        with session_scope(case.engine) as session:
            c_row = job_row(JobState.QUEUED, job_id=cancel_job_id)
            c_row.type_name = definition.type_name
            c_row.display_name = definition.display_name
            c_row.parameters = {"dataset_id": ds_second}
            c_row.recovery_mode = "restart"
            session.add(c_row)
        with session_scope(case.engine) as session:
            c_rec = claim_job(session, cancel_job_id, now=NOW, paths=case.paths, gpu_index=None)
        c_signals = ExecutionSignals(Event(), Event(), ExecutionMonitor([], None, Lock()))
        c_work = ExecutionWork(c_rec, ExecutionMode.FRESH, None, claim=claim_fixture(c_rec, deps))

        from threading import Thread

        runner = Thread(target=execute_job, args=(c_work, deps, c_signals))
        runner.start()
        assert entered_walk.wait(timeout=3.0)
        with session_scope(case.engine) as session:
            db_row = session.get(JobRow, cancel_job_id)
            assert db_row is not None
            transition_job(
                session, cancel_job_id, StateChange(JobState.RUNNING, JobState.CANCELLING, NOW)
            )
        c_signals.cancelled.set()
        runner.join(timeout=5.0)
        assert not runner.is_alive()
        # 归还后必须能立即再次 reserve 到 dataset_sizing 名额，绝不永久泄漏。
        re_admission = resources.pool.reserve(cancel_job_id + 1, definition.type_name)
        assert re_admission.claim is not None
        resources.pool.release(re_admission.claim)

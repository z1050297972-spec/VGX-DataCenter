"""存储根扫描与批量同步的规模性能、取消与批内状态串联回归测试。

所有测试只使用 tmp_path 与临时 SQLite，绝不访问真实挂载存储或导航目录。
"""

from __future__ import annotations

import errno
import json
import os
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from threading import Event
from types import TracebackType
from typing import cast

import pytest
from sqlalchemy import select, update

from rdp.infra import fs_readonly
from rdp.infra.config import StorageConfig, StorageRootConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import Diagnostic, DiagnosticCategory, DiagnosticLevel
from rdp.infra.storage import MountInspector, StorageAccessChecker
from rdp.jobs import _download_receipt
from rdp.jobs._download_receipt import read_download_receipt
from rdp.jobs.datasets.catalog import SIZING_TYPE
from rdp.jobs.datasets.types import JsonObject, JsonValue
from rdp.jobs.errors import JobCancelledError
from rdp.jobs.models import JobRow
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.policy import JOB_TEXT_MAX_CHARS
from rdp.jobs.storage_sync import scanner as scanner_mod
from rdp.jobs.storage_sync.models import (
    STORAGE_SYNC_APPLY_TYPE,
    STORAGE_SYNC_SCAN_TYPE,
    ApplyItemSelection,
    ContainerSplitOption,
    DetectedFormatInfo,
    ExistingUpdateCandidate,
    StorageSyncApplyParams,
    StorageSyncPreviewReport,
    StorageSyncScanParams,
    build_report_summary,
)
from rdp.jobs.storage_sync.scanner import fit_dataset_name_utf8, scan_storage_roots
from rdp.jobs.storage_sync.store import read_scan_report, write_scan_report
from rdp.jobs.types import JobState
from rdp.storage_access.models import (
    PathMigrationStatus,
    StorageRootPathMigrationRow,
    StorageRootRow,
)
from tests.storage_sync.test_apply_and_api import SyncApiEnv, sync_api_env
from tests.storage_sync.test_scanner import (
    NOW,
    create_nav_dataset,
    make_lerobot_dir,
    scan_env,
)


def _cancel_diag() -> Diagnostic:
    """构造满足异常契约的取消诊断。"""
    return Diagnostic(
        level=DiagnosticLevel.ERROR,
        category=DiagnosticCategory.CONFLICT,
        stage="扫描",
        source="平台",
        objects=(),
        rule="JOB_CANCELLED",
        actual="收到取消信号",
        expected=None,
        consequence="扫描立即中止",
        next_step="按需重新发起扫描",
    )


def _read_nav_json(path: Path) -> JsonObject:
    """读取导航 JSON 文件并返回对象字典。"""
    return cast(JsonObject, json.loads(path.read_text(encoding="utf-8")))


def _run_scan_job(env: SyncApiEnv) -> tuple[int, StorageSyncPreviewReport]:
    """经管理员 HTTP 接口提交扫描并由临时 Worker 执行完毕。"""
    resp = env.api.client.post("/api/storage-sync/scan", json={})
    assert resp.status_code == 201, resp.text
    job_id = int(resp.json()["job_id"])
    result = env.run_queued_job(job_id)
    assert result.summary is not None
    assert result.summary.outcome in (JobOutcome.SUCCEEDED, JobOutcome.SUCCEEDED_WITH_WARNINGS)
    return job_id, read_scan_report(env.paths, job_id)


def _source_row(idx: int, path: Path, fmt: str, ver: str | None) -> JsonValue:
    """构造测试导航清单的数据块条目。"""
    return {
        "source_id": f"src_{idx:012d}",
        "original_path": str(path),
        "direct_path": str(path),
        "format": fmt,
        "version": ver,
        "validation_status": "path_exists_only",
        "source_role": "data",
    }


def test_download_receipt_skips_unconditional_refresh_and_fs_readonly_bounds_refresh(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：缺失回执直接返回 None 不刷目录缓存；refresh_directory_cache 至多枚举 64 项且不调 stat；open_fd 仅在首次 ESTALE/ENOENT 刷新一次父目录。"""
    plain_dir = tmp_path / "plain_ds"
    plain_dir.mkdir()
    for idx in range(150):
        (plain_dir / f"item_{idx:03d}.bin").write_bytes(b"x")

    refresh_calls: list[Path] = []

    def record_dir_refresh(directory: Path) -> None:
        refresh_calls.append(directory)

    monkeypatch.setattr(_download_receipt, "refresh_directory_cache", record_dir_refresh)
    assert read_download_receipt(plain_dir) is None
    assert refresh_calls == []

    # 验证 refresh_directory_cache 最多枚举 _MAX_REFRESH_ENTRIES(64) 项，且绝不调用 DirEntry.stat。
    real_scandir = os.scandir
    iterated_count = 0

    class GuardedEntry:
        def __init__(self, inner: os.DirEntry[str]) -> None:
            self._inner = inner

        @property
        def name(self) -> str:
            return self._inner.name

        def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
            raise AssertionError(f"禁止在 refresh_directory_cache 中调用 stat ({follow_symlinks})")

    class GuardedScandir:
        def __init__(self, target: int | Path) -> None:
            self._cm = real_scandir(target)

        def __enter__(self) -> Iterator[GuardedEntry]:
            entries = self._cm.__enter__()

            def _gen() -> Iterator[GuardedEntry]:
                nonlocal iterated_count
                for item in entries:
                    iterated_count += 1
                    yield GuardedEntry(item)

            return _gen()

        def __exit__(
            self,
            exc_type: type[BaseException] | None,
            exc: BaseException | None,
            tb: TracebackType | None,
        ) -> bool | None:
            return self._cm.__exit__(exc_type, exc, tb)

    monkeypatch.setattr(os, "scandir", GuardedScandir)
    fs_readonly.refresh_directory_cache(plain_dir)
    assert iterated_count == 64
    monkeypatch.setattr(os, "scandir", real_scandir)

    # 验证 open_fd：EACCES 不刷父目录；连续多次 ESTALE 最多刷 1 次父目录；缺失文件 ENOENT 最多刷 1 次且不休眠 5 轮。
    parent_refreshes: list[Path] = []

    def record_parent_refresh(path: Path) -> None:
        parent_refreshes.append(path.parent)

    monkeypatch.setattr(fs_readonly, "refresh_parent_cache", record_parent_refresh)
    sample = plain_dir / "item_000.bin"
    real_open = os.open

    eacces_attempts = 0

    def open_eacces(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal eacces_attempts
        if dir_fd is None and Path(os.fsdecode(path)) == sample and eacces_attempts < 2:
            eacces_attempts += 1
            raise PermissionError(errno.EACCES, "transient eacces")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", open_eacces)
    with fs_readonly.open_file(sample, retry_delays=(0.0, 0.0, 0.0)) as stream:
        assert stream.read() == b"x"
    assert parent_refreshes == [plain_dir]
    parent_refreshes.clear()

    estale_attempts = 0

    def open_estale(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal estale_attempts
        if dir_fd is None and Path(os.fsdecode(path)) == sample:
            estale_attempts += 1
            raise OSError(errno.ESTALE, "stale file handle")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", open_estale)
    with pytest.raises(OSError) as caught:
        fs_readonly.open_fd(sample, retry_delays=(0.0, 0.0, 0.0, 0.0))
    assert caught.value.errno == errno.ESTALE
    assert estale_attempts == 5
    assert parent_refreshes == [plain_dir]

    parent_refreshes.clear()
    missing = plain_dir / "never_existed.json"
    sleep_calls: list[float] = []

    def record_sleep(delay_s: float) -> None:
        sleep_calls.append(delay_s)

    monkeypatch.setattr(time, "sleep", record_sleep)
    monkeypatch.setattr(os, "open", real_open)
    with pytest.raises(FileNotFoundError):
        fs_readonly.open_fd(missing, retry_delays=(1.0, 2.0, 3.0))
    assert parent_refreshes == [plain_dir]
    assert sleep_calls == []


def test_scanner_stage1_progress_covered_skip_utf8_truncation_and_long_stage_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：阶段 1 按既有数据集上报进度、已覆盖整目录容器跳过重扫、多字节名称按 255 UTF-8 字节截断、超长目录名进度不报 DefectError。"""
    with sync_api_env(tmp_path) as env:
        assert env.api.login().status_code == 200
        root_a = env.make_root("nas_very_long_root_alpha")
        root_b = env.make_root("nas_very_long_root_beta")

        # 已入库的整目录折叠容器：link_target == source.direct_path == folded_dir。
        folded_dir = root_a / "folded_huge_container"
        make_lerobot_dir(folded_dir / "ep_01", codebase_version="v3.0")
        make_lerobot_dir(folded_dir / "ep_02", codebase_version="v3.0")
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-01",
            name="folded_huge_container",
            links={"原始数据": folded_dir},
            sources=[_source_row(1, folded_dir, "lerobot", "3.0")],
            format_entry_rel="按格式/lerobot/3.0/folded_huge_container",
        )

        # 超长中文多字节名称（84 个汉字 = 252 UTF-8 字节），两根同名将触发 __<root> 后缀拼接。
        long_cn_name = "机" * 84
        make_lerobot_dir(root_a / long_cn_name, codebase_version="v2.1")
        make_lerobot_dir(root_b / long_cn_name, codebase_version="v2.1")

        # 在系统边界 scan_directory 观测：已被 sources[] 整目录覆盖的 folded_dir 绝不会被打开枚举。
        real_scan_dir = scanner_mod.scan_directory
        opened_dirs: list[Path] = []

        def spy_scan_dir(path: Path, *, retry_delays: tuple[float, ...] | None = None):
            opened_dirs.append(path)
            return real_scan_dir(path, retry_delays=retry_delays)

        monkeypatch.setattr(scanner_mod, "scan_directory", spy_scan_dir)

        stage1_events: list[tuple[int, int, str]] = []
        direct_report = scan_storage_roots(
            env.rescan,
            StorageSyncScanParams(),
            scan_job_id=99,
            now=NOW,
            checkpoint=lambda: None,
            on_progress=lambda stg, done, total, unit, _msg: (
                stage1_events.append((done, total, unit)) if stg == 1 else None
            ),
        )
        assert folded_dir not in opened_dirs
        assert (1, 1, "数据集") in stage1_events
        assert len(direct_report.new_datasets) == 2
        for cand in direct_report.new_datasets:
            encoded = cand.suggested_name.encode("utf-8")
            assert len(encoded) <= 255
            assert cand.storage_root_name in cand.suggested_name

        # 通过真实 Worker 执行 storage_sync_scan：超长路径拼进 stage_name 时被安全截断到 JOB_TEXT_MAX_CHARS，不抛 DefectError。
        _scan_id, api_report = _run_scan_job(env)
        assert len(api_report.new_datasets) == 2

        fitted = fit_dataset_name_utf8("数" * 90, "__nas_root_2")
        assert len(fitted.encode("utf-8")) <= 255
        assert fitted.endswith("__nas_root_2")
        assert len("x" * 300) > JOB_TEXT_MAX_CHARS


def test_scanner_mid_scan_stall_degrades_root_offline_and_cancellation_aborts_promptly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：存储根通过探活后在扫描途中卡死超过 access_timeout_s 时降级为离线且不报疑似移除；并行分支阻塞时收到取消立即中止。"""
    with scan_env(tmp_path) as env:
        healthy_root = env.make_root("healthy_root")
        hung_root = env.make_root("hung_root")
        make_lerobot_dir(healthy_root / "good_ds", codebase_version="v2.1")
        for sub_idx in range(3):
            make_lerobot_dir(hung_root / "stuck_top" / f"sub_{sub_idx}", codebase_version="v2.1")

        # hung_root 下登记一个已消失的导航数据集，验证降级离线后绝不产生 suspected_removals。
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-09",
            name="vanished_on_hung",
            links={"原始数据": hung_root / "vanished_on_hung"},
        )

        cfg_roots = (
            StorageRootConfig(name="healthy_root", path=healthy_root, writable=False),
            StorageRootConfig(name="hung_root", path=hung_root, writable=False),
        )
        mount_table = (
            f"10 1 0:10 / {healthy_root} rw - nfs srv:/healthy rw\n"
            f"11 1 0:11 / {hung_root} rw - nfs srv:/hung rw\n"
        )
        with session_scope(env.engine) as session:
            session.execute(
                update(StorageRootRow)
                .where(StorageRootRow.name == "healthy_root")
                .values(mount_point=str(healthy_root), nfs_export="srv:/healthy")
            )
            session.execute(
                update(StorageRootRow)
                .where(StorageRootRow.name == "hung_root")
                .values(mount_point=str(hung_root), nfs_export="srv:/hung")
            )
        inspector = MountInspector(cfg_roots, lambda: mount_table, lambda _u: None, lambda: NOW)
        checker = StorageAccessChecker(
            mounts=inspector,
            options=StorageConfig(access_timeout_s=0.15),
            access=lambda _p: None,
        )

        real_scan_dir = scanner_mod.scan_directory
        release_hung = Event()

        def stalling_scan_dir(path: Path, *, retry_delays: tuple[float, ...] | None = None):
            # 让顶层枚举通过，进入 stuck_top 子树后模拟 NFS 卡死。
            if path != hung_root and path.is_relative_to(hung_root):
                release_hung.wait(timeout=2.0)
            return real_scan_dir(path, retry_delays=retry_delays)

        monkeypatch.setattr(scanner_mod, "scan_directory", stalling_scan_dir)
        started = time.monotonic()
        try:
            report = scan_storage_roots(
                env.dependencies(storage=checker),
                StorageSyncScanParams(),
                scan_job_id=12,
                now=NOW,
                checkpoint=lambda: None,
            )
        finally:
            release_hung.set()
        elapsed = time.monotonic() - started
        assert elapsed < 1.2
        assert report.offline_roots == ("hung_root",)
        assert [item.suggested_name for item in report.new_datasets] == ["good_ds"]
        assert report.suspected_removals == ()
        assert any(
            d.category == "offline_root" and d.storage_root_name == "hung_root"
            for d in report.diagnostics
        )

        # 验证并发探测卡住时收到取消信号可在 < 0.8s 内立即返回，绝不等待 2s 慢任务结束。
        release_hung.clear()
        entered_hung = Event()

        def stalling_for_cancel(path: Path, *, retry_delays: tuple[float, ...] | None = None):
            if path != hung_root and path.is_relative_to(hung_root):
                entered_hung.set()
                release_hung.wait(timeout=2.0)
            return real_scan_dir(path, retry_delays=retry_delays)

        monkeypatch.setattr(scanner_mod, "scan_directory", stalling_for_cancel)

        def cancel_once_hung() -> None:
            if entered_hung.is_set():
                raise JobCancelledError((_cancel_diag(),))

        long_checker = StorageAccessChecker(
            mounts=inspector,
            options=StorageConfig(access_timeout_s=5.0),
            access=lambda _p: None,
        )
        t0 = time.monotonic()
        try:
            with pytest.raises(JobCancelledError):
                scan_storage_roots(
                    env.dependencies(storage=long_checker),
                    StorageSyncScanParams(root_names=("hung_root",)),
                    scan_job_id=13,
                    now=NOW,
                    checkpoint=cancel_once_hung,
                )
        finally:
            release_hung.set()
        assert time.monotonic() - t0 < 0.8


def test_apply_chains_migration_and_update_without_clobbering(tmp_path: Path) -> None:
    """验证契约：同一 dataset_id 同时命中路径迁移与增量更新时串联内存态并合并步骤，绝不互相覆盖。"""
    with sync_api_env(tmp_path) as env:
        assert env.api.login().status_code == 200

        old_root = tmp_path / "old_mount"
        new_root = env.make_root("migrated_root", path_override=tmp_path / "new_mount")
        other_root = env.make_root("extra_root")

        make_lerobot_dir(new_root / "migrated_part", codebase_version="v2.1")
        make_lerobot_dir(other_root / "multi_box" / "sub_1", codebase_version="v2.1")
        make_lerobot_dir(other_root / "multi_box" / "sub_2", codebase_version="v2.1")
        make_lerobot_dir(other_root / "multi_box" / "sub_3", codebase_version="v2.1")

        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-01",
            name="chained_ds",
            links={
                "迁移分片": old_root / "migrated_part",
                "子集一": other_root / "multi_box" / "sub_1",
                "子集二": other_root / "multi_box" / "sub_2",
            },
            format_entry_rel="按格式/lerobot/2.1/chained_ds",
        )
        with session_scope(env.api.engine) as session:
            session.add(
                StorageRootPathMigrationRow(
                    storage_root_name="migrated_root",
                    old_path=str(old_root),
                    new_path=str(new_root),
                    status=PathMigrationStatus.PENDING.value,
                    created_at=NOW,
                )
            )

        scan_id, report = _run_scan_job(env)
        assert len(report.path_migrations) == 1
        assert len(report.existing_updates) == 1

        resp = env.api.client.post(
            "/api/storage-sync/apply",
            json={
                "scan_job_id": str(scan_id),
                "items": [
                    {"item_id": report.existing_updates[0].item_id, "kind": "existing_update"},
                    {"item_id": report.path_migrations[0].item_id, "kind": "path_migration"},
                ],
            },
        )
        assert resp.status_code == 201, resp.text
        apply_job = env.run_queued_job(int(resp.json()["job_id"]))
        assert apply_job.state is JobState.COMPLETED
        assert apply_job.summary is not None and apply_job.summary.outcome is JobOutcome.SUCCEEDED

        manifest = _read_nav_json(env.nav_root / "按任务" / "chained_ds" / "原始路径.json")
        link_targets = {
            str(item["source_path"]) for item in cast(list[JsonObject], manifest["links"])
        }
        assert str(new_root / "migrated_part") in link_targets
        assert str(other_root / "multi_box" / "sub_3") in link_targets
        assert str(old_root / "migrated_part") not in link_targets

        fmt_manifest = _read_nav_json(
            env.nav_root / "按格式" / "lerobot" / "2.1" / "chained_ds" / "原始路径.json"
        )
        fmt_targets = {
            str(item["source_path"]) for item in cast(list[JsonObject], fmt_manifest["links"])
        }
        assert str(new_root / "migrated_part") in fmt_targets
        assert str(other_root / "multi_box" / "sub_3") in fmt_targets


def test_apply_meta_changed_preserves_non_lerobot_sources(tmp_path: Path) -> None:
    """验证契约：meta_changed 仅更新对应 lerobot 数据块版本，绝不把同库的 mcap/archives/hdf5 源篡改为 lerobot。"""
    with sync_api_env(tmp_path) as env:
        assert env.api.login().status_code == 200
        root = env.make_root("mix_fmt_root")

        lr_dir = make_lerobot_dir(root / "mixed_ds" / "lr_v3", codebase_version="v3.0")
        mcap_dir = root / "mixed_ds" / "raw_mcap"
        mcap_dir.mkdir(parents=True)
        (mcap_dir / "ep1.mcap").write_bytes(b"mcap")
        hdf5_dir = root / "mixed_ds" / "raw_h5"
        hdf5_dir.mkdir(parents=True)
        (hdf5_dir / "ep1.hdf5").write_bytes(b"hdf5")

        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-02",
            name="mixed_ds",
            links={
                "lr": lr_dir,
                "mcap": mcap_dir,
                "h5": hdf5_dir,
            },
            sources=[
                _source_row(1, lr_dir, "lerobot", "2.1"),
                _source_row(2, mcap_dir, "mcap", None),
                _source_row(3, hdf5_dir, "hdf5", None),
            ],
        )

        scan_id, report = _run_scan_job(env)
        assert len(report.existing_updates) == 1
        upd = report.existing_updates[0]
        assert "meta_changed" in upd.update_kinds

        resp = env.api.client.post(
            "/api/storage-sync/apply",
            json={
                "scan_job_id": str(scan_id),
                "items": [{"item_id": upd.item_id, "kind": "existing_update"}],
            },
        )
        assert resp.status_code == 201, resp.text
        apply_job = env.run_queued_job(int(resp.json()["job_id"]))
        assert apply_job.state is JobState.COMPLETED

        manifest = _read_nav_json(env.nav_root / "按任务" / "mixed_ds" / "原始路径.json")
        by_path = {
            str(src["direct_path"]): (src.get("format"), src.get("version"))
            for src in cast(list[JsonObject], manifest["sources"])
        }
        assert by_path[str(lr_dir)] == ("lerobot", "3.0")
        assert by_path[str(mcap_dir)] == ("mcap", None)
        assert by_path[str(hdf5_dir)] == ("hdf5", None)


def test_apply_removal_plus_recreate_and_split_rename_reuse_vacated_paths_without_conflict(
    tmp_path: Path,
) -> None:
    """验证契约：同批先移除再同名重建（含 suspected_removal+new_dataset 与 split_new_and_remove）不报假冲突、不加 __<root> 后缀，且仅为新数据集提交大小统计。"""
    with sync_api_env(tmp_path) as env:
        assert env.api.login().status_code == 200
        root_old = env.make_root("root_old")
        root_new = env.make_root("root_new")

        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-01",
            name="same_name",
            links={"原始数据": root_old / "vanished_completely"},
            format_entry_rel="按格式/lerobot/2.1/same_name",
        )
        make_lerobot_dir(root_new / "same_name", codebase_version="v2.1")

        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-02",
            name="renamed_ds",
            links={"原始数据": root_new / "renamed_ds_v1"},
            format_entry_rel="按格式/lerobot/2.1/renamed_ds",
        )
        make_lerobot_dir(root_new / "renamed_ds_v2", codebase_version="v2.1")

        scan_id, report = _run_scan_job(env)
        removal_item = next(
            item for item in report.suspected_removals if item.dataset_id == "dataset-01"
        )
        new_item = next(item for item in report.new_datasets if item.rel_path == "same_name")
        rename_item = next(
            item for item in report.renames_or_replacements if item.dataset_id == "dataset-02"
        )

        # 故意把 new_dataset 排在 suspected_removal 之前，验证后端固定按“先移除腾空→后新建”执行且保留原名 same_name。
        resp = env.api.client.post(
            "/api/storage-sync/apply",
            json={
                "scan_job_id": str(scan_id),
                "items": [
                    {
                        "item_id": new_item.item_id,
                        "kind": "new_dataset",
                        "dataset_name": "same_name",
                    },
                    {"item_id": removal_item.item_id, "kind": "suspected_removal"},
                    {
                        "item_id": rename_item.item_id,
                        "kind": "rename_or_replacement",
                        "rename_mode": "split_new_and_remove",
                        "dataset_name": "renamed_ds",
                    },
                ],
            },
        )
        assert resp.status_code == 201, resp.text
        apply_job = env.run_queued_job(int(resp.json()["job_id"]))
        assert apply_job.state is JobState.COMPLETED
        assert apply_job.summary is not None and apply_job.summary.outcome is JobOutcome.SUCCEEDED

        assert (env.nav_root / "已移除" / "dataset-01_same_name").is_dir()
        assert (env.nav_root / "已移除" / "dataset-02_renamed_ds").is_dir()
        recreated_same = _read_nav_json(env.nav_root / "按任务" / "same_name" / "原始路径.json")
        recreated_split = _read_nav_json(env.nav_root / "按任务" / "renamed_ds" / "原始路径.json")
        assert recreated_same["dataset_id"] in {"dataset-03", "dataset-04"}
        assert recreated_split["dataset_id"] in {"dataset-03", "dataset-04"}
        assert (
            env.nav_root / "按格式" / "lerobot" / "2.1" / "same_name" / "原始路径.json"
        ).is_file()
        assert (
            env.nav_root / "按格式" / "lerobot" / "2.1" / "renamed_ds" / "原始路径.json"
        ).is_file()

        with session_scope(env.api.engine, read_only=True) as session:
            sizing_rows = list(
                session.execute(select(JobRow).where(JobRow.type_name == SIZING_TYPE)).scalars()
            )
        sized_ids = sorted(str(row.parameters["dataset_id"]) for row in sizing_rows)
        assert sized_ids == ["dataset-03", "dataset-04"]


def test_apply_removal_alongside_conflicting_update_lets_removal_win(tmp_path: Path) -> None:
    """验证契约：同一 dataset_id 同时勾选 suspected_removal 与 existing_update 时，移除干净胜出且跳过冲突更新。"""
    with sync_api_env(tmp_path) as env:
        assert env.api.login().status_code == 200
        root = env.make_root("rem_win_root")
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-01",
            name="to_remove_ds",
            links={"原始数据": root / "gone_dir"},
        )
        scan_id, base_report = _run_scan_job(env)
        synthetic_update = ExistingUpdateCandidate(
            item_id="update_synth_01",
            dataset_id="dataset-01",
            dataset_name="to_remove_ds",
            canonical_entry_path="按任务/to_remove_ds",
            storage_root_name="rem_win_root",
            update_kinds=("new_subsets",),
            added_subsets=(
                ContainerSplitOption(
                    sub_id="sub_synth",
                    name="sub_new",
                    rel_path="gone_dir/sub_new",
                    abs_path=str(root / "gone_dir" / "sub_new"),
                    detected_format=DetectedFormatInfo(
                        format_kind="lerobot", normalized_version="2.1", is_complete=True
                    ),
                ),
            ),
            summary="新增 1 个子集",
            expected_link_targets=(str(root / "gone_dir"),),
        )
        merged_report = StorageSyncPreviewReport(
            scan_job_id=scan_id,
            nav_root=base_report.nav_root,
            created_at=datetime.now(UTC),
            scanned_roots=base_report.scanned_roots,
            offline_roots=base_report.offline_roots,
            new_datasets=(),
            renames_or_replacements=(),
            existing_updates=(synthetic_update,),
            suspected_removals=base_report.suspected_removals,
            path_migrations=(),
            diagnostics=(),
            summary=build_report_summary(
                scanned_roots=base_report.scanned_roots,
                new_datasets=(),
                renames_or_replacements=(),
                existing_updates=(synthetic_update,),
                suspected_removals=base_report.suspected_removals,
                path_migrations=(),
                diagnostics=(),
            ),
        )
        write_scan_report(env.paths, merged_report)

        params = StorageSyncApplyParams(
            scan_job_id=scan_id,
            items=(
                ApplyItemSelection(item_id="update_synth_01", kind="existing_update"),
                ApplyItemSelection(
                    item_id=base_report.suspected_removals[0].item_id, kind="suspected_removal"
                ),
            ),
        )
        job = env.nav_write.service.submit_system(
            STORAGE_SYNC_APPLY_TYPE, params.model_dump(mode="json"), now=NOW
        )
        done_job = env.run_queued_job(job.job_id)
        assert done_job.state is JobState.COMPLETED
        assert not (env.nav_root / "按任务" / "to_remove_ds").exists()
        assert (env.nav_root / "已移除" / "dataset-01_to_remove_ds").is_dir()
        assert STORAGE_SYNC_SCAN_TYPE == "storage_sync_scan"

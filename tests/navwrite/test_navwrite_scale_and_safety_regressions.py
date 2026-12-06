"""导航写入底座软链不跟随、改指向脉冲停滞监控、单调进度与轻量编号扫描回归测试。

所有测试只使用 tmp_path 与 FakeNavigation 临时目录，绝不触碰真实挂载路径。
"""

from __future__ import annotations

import json
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from rdp.infra.config import StorageConfig
from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    ExternalError,
    InputError,
)
from rdp.jobs.datasets import _io
from rdp.jobs.datasets.catalog import MAX_DOCUMENT_BYTES
from rdp.jobs.errors import JobCancelledError
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite import repoint as repoint_mod
from rdp.jobs.navwrite._create_read import Target
from rdp.jobs.navwrite._ingest_creation import CreationFacts, build_creation
from rdp.jobs.navwrite.allocation import allocate_dataset_id, scan_max_dataset_number
from rdp.jobs.navwrite.atomic import StepDisk, observe_step
from rdp.jobs.navwrite.create_models import (
    INFORMATION_FIELD_NAMES,
    DatasetPreviewParameters,
    FirstLink,
)
from rdp.jobs.navwrite.jobs import PreviewBuild, run_preview
from rdp.jobs.navwrite.journal import JournalStep
from rdp.jobs.navwrite.pipeline import run_write_plan, submit_sizing_jobs
from rdp.jobs.navwrite.provenance import ActorStamp, LineageRecord
from rdp.jobs.navwrite.repoint import build_repoint_preview
from rdp.jobs.navwrite.repoint_models import RepointParameters
from rdp.jobs.types import JobProgress
from tests.datasets.datasets_storage_support import enable_storage
from tests.navwrite.creation_support import creation_case
from tests.navwrite.navwrite_pipeline_support import (
    EMPTY_REPORT,
    WHEN,
    harness,
    job_rows,
    save_preview,
    two_file_plan,
)
from tests.navwrite.navwrite_support import noop
from tests.support.nav_manifest import FakeNavigation


def test_atomic_and_ingest_creation_never_follow_symlinks(
    tmp_path: Path, fake_nav: FakeNavigation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：atomic 观察步骤与 _ingest_creation 重名检查只用 lexists/lstat，绝不跟随指向外部或断链的软链接。"""
    nav_root = tmp_path / "nav_links"
    (nav_root / "按任务").mkdir(parents=True)
    # 指向不存在路径的断链目录名：若误调 .exists() 会返回 False，lexists 必须准确识别占用。
    dangling_target = tmp_path / "offline_nfs_mount" / "ghost_dir"
    (nav_root / "按任务" / "dangling_ds").symlink_to(dangling_target)

    # observe_step 对 remove_path(directory) 遇到软链接必须返回 NEITHER，且不得对目标做 stat。
    real_stat = Path.stat

    def forbid_follow_stat(self: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if follow_symlinks and self == nav_root / "按任务" / "dangling_ds":
            raise AssertionError("禁止对软链接调用跟随目标的 Path.stat()")
        return real_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", forbid_follow_stat)
    obs = observe_step(
        nav_root,
        JournalStep(
            index=0,
            op="remove_path",
            path="按任务/dangling_ds",
            entry_kind="directory",
        ),
    )
    assert obs.disk is StepDisk.NEITHER

    # _ingest_creation.build_creation 遇到按任务下的断链同名项也必须报 InputError 拒绝覆盖。
    with harness(tmp_path / "ingest_state", fake_nav) as h:
        (h.nav / "按任务" / "taken_by_dangling").symlink_to(dangling_target)
        facts = CreationFacts(
            target=Target(
                path=str(h.fake.storage_roots[0].path),
                kind="directory",
                format="lerobot",
                version="3.0",
                metadata="meta_info",
            ),
            fields={name: "" for name in INFORMATION_FIELD_NAMES},
            lineage=LineageRecord(
                record_id=1,
                kind="转换",
                status="完整",
                note="测试",
                inputs=(),
                outputs=(),
                tool={"name": "t", "version": "1", "commit": None},
                config=None,
                robot_profile=None,
                parameters={},
                job_id=1,
                started_at="2026-12-05T00:00:00Z",
                finished_at="2026-12-05T00:00:01Z",
                ingest_check=None,
                recorded_by=ActorStamp(
                    kind="worker", account_id=None, account_name=None, at="2026-12-05T00:00:01Z"
                ),
            ),
            codebase_version="v3.0",
            check_detail="ok",
        )
        params = DatasetPreviewParameters(
            dataset_name="taken_by_dangling",
            data_origin="未知",
            link=FirstLink(name="原始数据", target_path=str(h.fake.storage_roots[0].path)),
        )
        with pytest.raises(InputError):
            build_creation(h.dependencies, params, facts, noop)


def test_repoint_pulsed_stall_monitor_allows_cumulative_slow_and_catches_single_stall(
    tmp_path: Path, fake_nav: FakeNavigation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：改指向按单候选 I/O 脉冲监控停滞，多路径累计超 access_timeout_s 仍通过，单路径停滞超限报 ExternalError。"""
    with creation_case(tmp_path, fake_nav) as h:
        enable_storage(h.case)
        deps = h.case.scanning
        assert deps.storage is not None
        # 将单次停滞超时设为 0.18s。
        fast_storage = replace(deps.storage, options=StorageConfig(access_timeout_s=0.18))
        deps = replace(deps, storage=fast_storage)

        old_dir = deps.roots[1].path / "EgoProDemo"
        new_dir = deps.roots[0].path / "EgoProDemo_moved"
        shutil.copytree(old_dir, new_dir)

        # 在 数据集信息.json 的 notes 数组加入 4 条子路径引用，使单根待检候选数 >= 5（累计 5 * 0.05s = 0.25s > 0.18s）。
        info_path = h.nav / "按任务" / "EgoProDemo" / "数据集信息.json"
        info_payload = json.loads(info_path.read_text(encoding="utf-8"))
        extra_notes: list[str] = []
        for idx in range(4):
            sub_old = old_dir / f"extra_sub_{idx}"
            sub_new = new_dir / f"extra_sub_{idx}"
            sub_old.mkdir(exist_ok=True)
            sub_new.mkdir(exist_ok=True)
            extra_notes.append(f"关联分片 {sub_old}")
        info_payload["notes"] = extra_notes
        info_path.write_text(json.dumps(info_payload, ensure_ascii=False), encoding="utf-8")

        real_inspect = repoint_mod.inspect_path

        def slow_healthy_inspect(path: Path, root: Path):
            time.sleep(0.05)
            return real_inspect(path, root)

        monkeypatch.setattr(repoint_mod, "inspect_path", slow_healthy_inspect)
        checkpoint_hits = 0

        def counting_cp() -> None:
            nonlocal checkpoint_hits
            checkpoint_hits += 1

        build = build_repoint_preview(
            deps,
            RepointParameters(
                dataset_id=h.dataset, old_prefix=str(old_dir), new_prefix=str(new_dir)
            ),
            checkpoint=counting_cp,
        )
        assert build.plan.steps
        assert checkpoint_hits >= 5

        # 模拟单条路径真实停滞超过 0.18s：必须立即报 NAV_REPOINT_TARGET 超时 ExternalError。
        unblock = Event()

        def stalled_inspect(path: Path, root: Path):
            if path == new_dir:
                unblock.wait(timeout=2.0)
            return real_inspect(path, root)

        monkeypatch.setattr(repoint_mod, "inspect_path", stalled_inspect)
        t0 = time.monotonic()
        try:
            with pytest.raises(ExternalError) as caught:
                build_repoint_preview(
                    deps,
                    RepointParameters(
                        dataset_id=h.dataset, old_prefix=str(old_dir), new_prefix=str(new_dir)
                    ),
                    checkpoint=noop,
                )
        finally:
            unblock.set()
        assert time.monotonic() - t0 < 1.0
        assert caught.value.diagnostics[0].rule == "NAV_REPOINT_TARGET"
        assert "timeout" in caught.value.diagnostics[0].actual


def test_pipeline_progress_preserves_monotonic_total_items_and_sizing_checks_cancel(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """验证契约：写入前或子阶段已上报更大 total_items 时 _Progress 保持单调不报 DefectError；submit_sizing_jobs 响应取消。"""
    with harness(tmp_path, fake_nav) as h:
        preview = save_preview(h, two_file_plan(h))

        def execute_with_prior_high_items(context: ExecutionContext) -> None:
            context.reporter.report(
                JobProgress(
                    stage_index=1,
                    stage_count=4,
                    stage_name="前置准备",
                    done=0,
                    total=1,
                    unit="阶段",
                    total_items=25,
                    failed_items=0,
                    warning_count=0,
                )
            )
            run_write_plan(context, h.dependencies, preview.preview_job_id)

        record = h.case.run(execute=execute_with_prior_high_items)
        assert record.summary is not None and not record.summary.aborted
        assert record.progress is not None and record.progress.total_items >= 25

        # 验证 submit_sizing_jobs 在逐条提交前调用 checkpoint 响应取消。
        calls = 0

        def cancel_on_second() -> None:
            nonlocal calls
            calls += 1
            if calls >= 2:
                raise JobCancelledError(
                    (
                        Diagnostic(
                            level=DiagnosticLevel.ERROR,
                            category=DiagnosticCategory.CONFLICT,
                            stage="统计",
                            source="平台",
                            objects=(),
                            rule="JOB_CANCELLED",
                            actual="测试取消",
                            expected=None,
                            consequence="中止后续统计提交",
                            next_step="按需重提",
                        ),
                    )
                )

        with pytest.raises(JobCancelledError):
            submit_sizing_jobs(
                h.dependencies.service,
                ("dataset-01", "dataset-02", "dataset-03"),
                now=WHEN,
                checkpoint=cancel_on_second,
            )
        assert calls == 2


def test_run_preview_reports_progress_for_silent_builders(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """验证契约：不自行上报进度的预览 builder（如 repoint/field/classification/lineage）经 run_preview 获得 0/1 -> 1/1 进度。"""
    with harness(tmp_path, fake_nav) as h:
        observed_mid_progress: list[JobProgress | None] = []

        def silent_builder(checkpoint: Callable[[], None]) -> PreviewBuild:
            checkpoint()
            observed_mid_progress.append(box[0].reporter.snapshot().progress)
            return PreviewBuild(two_file_plan(h), EMPTY_REPORT, {"dataset_id": h.dataset})

        box: list[ExecutionContext] = []

        def execute(context: ExecutionContext) -> None:
            box.append(context)
            run_preview(context, h.dependencies, silent_builder)

        record = h.case.run(execute=execute)
        assert observed_mid_progress and observed_mid_progress[0] is not None
        assert observed_mid_progress[0].done == 0 and observed_mid_progress[0].total == 1
        assert observed_mid_progress[0].total_items == 0
        assert record.progress is not None
        assert record.progress.done == 1 and record.progress.total == 1
        assert record.progress.total_items == 1


def test_scan_max_dataset_number_skips_subtasks_json_and_invokes_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：scan_max_dataset_number 只读 数据集信息.json / 原始路径.json 提取编号，绝不打开超限 子任务.json，且支持 checkpoint。"""
    entry_a = tmp_path / "按任务" / "alpha_like"
    entry_a.mkdir(parents=True)
    (entry_a / "数据集信息.json").write_text(
        json.dumps({"schema_version": 1, "dataset_id": "dataset-42"}), encoding="utf-8"
    )
    # 故意把 子任务.json 写成超过 MAX_DOCUMENT_BYTES 预算（模拟大子任务文件）并拦截读取。
    (entry_a / "子任务.json").write_bytes(b"{" + b" " * (MAX_DOCUMENT_BYTES + 16))

    entry_b = tmp_path / "按任务" / "fallback_manifest"
    entry_b.mkdir(parents=True)
    # 数据集信息.json 损坏时可回退从 原始路径.json 提取最小 dataset_id。
    (entry_b / "数据集信息.json").write_text("{corrupt", encoding="utf-8")
    (entry_b / "原始路径.json").write_text(
        json.dumps({"schema_version": 1, "dataset_id": "dataset-58"}), encoding="utf-8"
    )
    (entry_b / "子任务.json").write_text("{corrupt_subtasks", encoding="utf-8")

    real_read_file = _io.read_file
    opened_names: list[str] = []

    def spy_read_file(descriptor: int, name: str, checkpoint: Callable[[], None]) -> bytes:
        if name == "子任务.json":
            raise AssertionError("scan_max_dataset_number 不得打开 子任务.json")
        opened_names.append(name)
        return real_read_file(descriptor, name, checkpoint)

    monkeypatch.setattr(_io, "read_file", spy_read_file)
    cp_calls = 0

    def cp() -> None:
        nonlocal cp_calls
        cp_calls += 1

    assert scan_max_dataset_number(tmp_path, checkpoint=cp) == 58
    assert allocate_dataset_id(tmp_path, checkpoint=cp) == "dataset-59"
    assert cp_calls >= 2
    assert "子任务.json" not in opened_names


def test_submit_sizing_jobs_coalesces_batches_over_three_datasets(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """验证契约：受影响数据集 <=3 个时逐条提交 dataset_sizing，>3 个时合并为单个批量 dataset_ids 统计作业。"""
    with harness(tmp_path, fake_nav) as h:
        small_ids = submit_sizing_jobs(
            h.dependencies.service, ("dataset-01", "dataset-02", "dataset-03"), now=WHEN
        )
        assert len(small_ids) == 3

        many = tuple(f"dataset-{idx:02d}" for idx in range(10, 24))
        batch_ids = submit_sizing_jobs(h.dependencies.service, many, now=WHEN)
        assert len(batch_ids) == 1
        rows = {r.job_id: r for r in job_rows(h)}
        assert rows[batch_ids[0]].parameters == {
            "dataset_id": None,
            "dataset_ids": list(many),
        }

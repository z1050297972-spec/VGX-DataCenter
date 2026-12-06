"""navwrite 批量同步能力、_sizing_scope 修复与轻量导航快照/CLI 恢复契约测试（M0-B）。"""

import fcntl
import io
import json
import tarfile
from pathlib import Path
from typing import cast
from unittest.mock import Mock

import pytest

from rdp.audit.types import OperationType
from rdp.infra.config import load_config
from rdp.infra.diagnostics import ConflictError, InputError
from rdp.infra.state import state_paths
from rdp.jobs.datasets.rescan import RescanParameters
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite import pipeline as pipeline_module
from rdp.jobs.navwrite.audit import nav_operation_to_audit
from rdp.jobs.navwrite.models import (
    FileImage,
    MakeDirStep,
    MovePathStep,
    NavOperation,
    NavWritePlan,
    WriteFileStep,
)
from rdp.jobs.navwrite.pipeline import reindex_after_write
from rdp.jobs.navwrite.preview_state import (
    capture_preview_state,
    diff_preview_state,
    verify_preview_state,
)
from rdp.jobs.navwrite.snapshot import create_nav_snapshot, restore_nav_snapshot
from rdp.ops.cli import Console, parse_command, run_cli
from tests.navwrite.navwrite_pipeline_support import (
    harness,
    run_apply,
    save_preview,
    two_file_plan,
)
from tests.navwrite.navwrite_support import noop, tree_state
from tests.ops.ops_support import runtime_inputs
from tests.support.nav_manifest import FakeNavigation


def _console() -> Console:
    """内存流终端替身。"""
    return Console(io.StringIO(), io.StringIO(), lambda _: "unused")


def _new_file_step(relative: str, payload: dict[str, object]) -> WriteFileStep:
    """构造新建 JSON 文件步骤，供批量同步测试复用。"""
    import hashlib

    raw = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
    return WriteFileStep(
        path=relative,
        before=FileImage(exists=False),
        after=FileImage(exists=True, sha256=hashlib.sha256(raw).hexdigest(), size_bytes=len(raw)),
        after_content=raw.decode("utf-8"),
    )


def test_sizing_scope_skips_entries_moved_into_removed_dir(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """缺陷回归：MovePathStep 把数据集移入 已移除/ 后目录虽仍在磁盘，但必须视为已移除，不再误提交 dataset_sizing。"""
    with harness(tmp_path, fake_nav) as h:
        target_id = h.dataset
        state = capture_preview_state(h.nav, (target_id,), None, checkpoint=noop)
        (h.nav / "已移除").mkdir(exist_ok=True)
        move_steps = (
            MovePathStep(
                path="按任务/EgoProDemo",
                to_path=f"已移除/{target_id}_EgoProDemo",
                entry_kind="directory",
            ),
            MovePathStep(
                path="按格式/lerobot/3.0/EgoProDemo",
                to_path=f"已移除/{target_id}_lerobot_EgoProDemo",
                entry_kind="directory",
            ),
        )
        plan = NavWritePlan(
            operation=NavOperation.CONSOLIDATE_TASK_DATASETS,
            dataset_ids=(target_id,),
            steps=move_steps,
            state=state,
        )
        save_preview(h, plan)
        outcome = run_apply(h)
        assert outcome.error is None and outcome.result is not None
        assert (h.nav / f"已移除/{target_id}_EgoProDemo").is_dir()
        assert outcome.result.sizing_job_ids == ()
        assert outcome.result.sizing_skipped_dataset_ids == (target_id,)


def test_sizing_scope_handles_mixed_removed_and_batch_new_datasets(
    tmp_path: Path, fake_nav: FakeNavigation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：混合计划中已移入 已移除/ 的旧集与 new_datasets 新建集互不串扰，sizing_dataset_ids 精确控制子集。"""
    with harness(tmp_path, fake_nav) as h:
        removed_id = h.dataset
        new_id = "dataset-40"
        new_dest = "按任务/BatchNewAlpha"
        state = capture_preview_state(
            h.nav, (removed_id,), None, new_destinations=(new_dest,), checkpoint=noop
        )
        (h.nav / "已移除").mkdir(exist_ok=True)

        plan = NavWritePlan(
            operation=NavOperation.SYNC_STORAGE_DATASETS,
            dataset_ids=(removed_id, new_id),
            sizing_dataset_ids=(removed_id, new_id),
            steps=(
                MovePathStep(
                    path="按任务/EgoProDemo",
                    to_path=f"已移除/{removed_id}_EgoProDemo",
                    entry_kind="directory",
                ),
                MovePathStep(
                    path="按格式/lerobot/3.0/EgoProDemo",
                    to_path=f"已移除/{removed_id}_fmt_EgoProDemo",
                    entry_kind="directory",
                ),
                MakeDirStep(path=new_dest),
                _new_file_step(f"{new_dest}/数据集信息.json", {"dataset_id": new_id}),
                _new_file_step(
                    f"{new_dest}/原始路径.json",
                    {"dataset_id": new_id, "links": []},
                ),
                _new_file_step(f"{new_dest}/子任务.json", {"dataset_id": new_id, "subtasks": []}),
            ),
            state=state,
        )
        save_preview(h, plan)

        submitted_sizing: list[tuple[str, ...]] = []

        def fake_submit_sizing(
            _service: object, dataset_ids: tuple[str, ...], *, now: object, **_kwargs: object
        ) -> tuple[int, ...]:
            submitted_sizing.append(dataset_ids)
            return tuple(range(900, 900 + len(dataset_ids)))

        monkeypatch.setattr(pipeline_module, "submit_sizing_jobs", fake_submit_sizing)

        outcome = run_apply(h)
        assert outcome.error is None and outcome.result is not None
        assert submitted_sizing == [(new_id,)]
        assert outcome.result.sizing_skipped_dataset_ids == (removed_id,)


def test_preview_state_supports_multiple_new_datasets(fake_nav: FakeNavigation) -> None:
    """契约：capture_preview_state 与 verify_preview_state 支持校验 new_datasets 批量目标与最大编号。"""
    dests = ("按任务/批量新集A", "按任务/批量新集B")
    state = capture_preview_state(
        fake_nav.nav_root, (), None, new_destinations=dests, checkpoint=noop
    )
    assert state.new_dataset is None
    assert len(state.new_datasets) == 2
    assert all(
        item.destination_absent is True and item.max_number == 35 for item in state.new_datasets
    )
    verify_preview_state(fake_nav.nav_root, state, checkpoint=noop)

    # 任一目的路径提前出现即报 destination_exists 冲突。
    created_b = fake_nav.nav_root / "按任务/批量新集B"
    created_b.mkdir()
    for name in ("原始路径.json", "数据集信息.json", "子任务.json"):
        (created_b / name).write_text('{"dataset_id": "dataset-12"}', encoding="utf-8")
    diffs = diff_preview_state(fake_nav.nav_root, state, checkpoint=noop)
    assert len(diffs) == 1
    assert diffs[0].kind == "destination_exists" and diffs[0].entry_path == "按任务/批量新集B"
    with pytest.raises(ConflictError):
        verify_preview_state(fake_nav.nav_root, state, checkpoint=noop)

    # 删掉 B 后若最大编号变化，仍报 max_number_changed 冲突且只记一次。
    for child in created_b.iterdir():
        child.unlink()
    created_b.rmdir()
    (fake_nav.nav_root / "已移除/dataset-60_占号").mkdir(parents=True)
    diffs_num = diff_preview_state(fake_nav.nav_root, state, checkpoint=noop)
    assert [d.kind for d in diffs_num] == ["max_number_changed"]

    # 路径逃逸报 InputError。
    bad = state.model_copy(
        update={
            "new_datasets": (
                state.new_datasets[0].model_copy(update={"destination_path": "../escape"}),
            )
        }
    )
    with pytest.raises(InputError):
        verify_preview_state(fake_nav.nav_root, bad, checkpoint=noop)


def test_reindex_after_write_merges_full_rescan_above_three_datasets(
    tmp_path: Path, fake_nav: FakeNavigation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：dataset_ids 数量 <= 3 逐集扫描；> 3 时合并为单次全量 RescanParameters(dataset_id=None)。"""
    with harness(tmp_path, fake_nav) as h:
        seen_params: list[str | None] = []

        def fake_scan_nav(context: object, _rescan: object) -> object:
            params = getattr(context, "parameters")  # noqa: B009
            assert isinstance(params, RescanParameters)
            seen_params.append(params.dataset_id)
            return object()

        def fake_scan_storage(*_args: object, **_kwargs: object) -> object:
            return object()

        def fake_publish_scan(*_args: object, **_kwargs: object) -> None:
            return None

        monkeypatch.setattr(pipeline_module, "scan_navigation", fake_scan_nav)
        monkeypatch.setattr(pipeline_module, "scan_storage", fake_scan_storage)
        monkeypatch.setattr(pipeline_module, "publish_scan", fake_publish_scan)

        three = ("dataset-01", "dataset-02", "dataset-03")
        four = ("dataset-01", "dataset-02", "dataset-03", "dataset-04")
        results: list[tuple[str, ...]] = []

        def execute(ctx: ExecutionContext) -> None:
            results.append(reindex_after_write(ctx, h.dependencies.rescan, three))
            results.append(reindex_after_write(ctx, h.dependencies.rescan, four))

        h.case.run(execute=execute)
        assert results == [three, four]
        assert seen_params == ["dataset-01", "dataset-02", "dataset-03", None]


def test_sync_storage_datasets_auto_snapshots_and_respects_sizing_subset(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """契约：SYNC_STORAGE_DATASETS 在拿锁写入前自动留存快照、写同步审计日志，且 sizing_dataset_ids 为空时跳过大小统计。"""
    from sqlalchemy import select

    from rdp.audit.models import OperationLogRow
    from rdp.infra.db.connection import session_scope

    with harness(tmp_path, fake_nav) as h:
        base_plan = two_file_plan(h, with_link=False)
        sync_plan = base_plan.model_copy(
            update={
                "operation": NavOperation.SYNC_STORAGE_DATASETS,
                "sizing_dataset_ids": (),
            }
        )
        save_preview(h, sync_plan)

        outcome = run_apply(h)
        assert outcome.error is None and outcome.result is not None
        assert outcome.result.sizing_job_ids == ()

        snap_dir = h.case.paths.root / "nav-snapshots"
        snapshots = list(snap_dir.glob(f"nav-snapshot-*-job-{outcome.record.job_id}.tar.gz"))
        assert len(snapshots) == 1

        with session_scope(h.case.engine, read_only=True) as session:
            ops = [
                row.operation for row in session.execute(select(OperationLogRow)).scalars().all()
            ]
        assert OperationType.SYNC_STORAGE_DATASETS.value in ops

    # 验证审计映射函数与 M0-A OperationType.SYNC_STORAGE_DATASETS 完全一致。
    assert nav_operation_to_audit(NavOperation.CREATE_DATASET) is OperationType.CREATE_DATASET
    assert (
        nav_operation_to_audit(NavOperation.SYNC_STORAGE_DATASETS)
        is OperationType.SYNC_STORAGE_DATASETS
    )


def test_create_and_restore_nav_snapshot_no_deref_and_retention(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """契约：快照不跟随软链接、跳过 工具/、自动按 max_keep 清理，恢复后与快照一致且外部真实数据零改动。"""
    nav = fake_nav.nav_root
    # 在 工具/ 放一个非数据集大文件，验证打包与恢复都不触碰它。
    tool_dir = nav / "工具"
    tool_dir.mkdir(exist_ok=True)
    tool_marker = tool_dir / "tool_binary.bin"
    tool_marker.write_bytes(b"TOOL-DATA-SHOULD-NOT-BE-SNAPSHOTTED")

    # 在外部数据目录建一个真实数据文件，由软链接指向它，验证绝不解引用且恢复后保持原样。
    external_data = tmp_path / "real_storage_root" / "huge_dataset"
    external_data.mkdir(parents=True)
    sentinel_file = external_data / "sensor.parquet"
    sentinel_file.write_bytes(b"REAL-READONLY-DATA")
    custom_link = nav / "按任务/EgoProDemo/外部软链测试"
    custom_link.symlink_to(external_data)

    snap_dir = tmp_path / "snapshots"
    created: list[Path] = []
    for idx in range(5):
        created.append(create_nav_snapshot(nav, snap_dir, label=f"batch-{idx}", max_keep=3))
    remaining = sorted(snap_dir.glob("nav-snapshot-*.tar.gz"))
    assert len(remaining) == 3
    assert [p.name for p in remaining] == [p.name for p in created[-3:]]

    latest = created[-1]
    with tarfile.open(latest, "r:gz") as tf:
        members = tf.getmembers()
        names = [m.name for m in members]
        assert not any(name.startswith("工具") for name in names)
        assert not any("sensor.parquet" in name for name in names)
        link_member = next(m for m in members if m.name == "按任务/EgoProDemo/外部软链测试")
        assert link_member.issym() and link_member.linkname == str(external_data)

    # 破坏导航层：删条目、改 JSON、加垃圾目录
    before_tree = tree_state(nav)
    (nav / "按任务/EgoProDemo/数据集信息.json").write_text('{"corrupted": true}', encoding="utf-8")
    (nav / "按任务/误建的脏数据集").mkdir()
    custom_link.unlink()

    restored_count = restore_nav_snapshot(latest, nav)
    assert restored_count > 0
    assert custom_link.is_symlink() and str(custom_link.readlink()) == str(external_data)
    assert sentinel_file.read_bytes() == b"REAL-READONLY-DATA"
    assert tool_marker.read_bytes() == b"TOOL-DATA-SHOULD-NOT-BE-SNAPSHOTTED"
    assert not (nav / "按任务/误建的脏数据集").exists()
    assert tree_state(nav) == before_tree


@pytest.mark.parametrize(
    ("bad_name", "member_type", "linkname"),
    [
        ("/etc/passwd", tarfile.REGTYPE, ""),
        ("按任务/../../escape.json", tarfile.REGTYPE, ""),
        ("工具/evil.json", tarfile.REGTYPE, ""),
        ("按任务/hardlink.json", tarfile.LNKTYPE, "按任务/EgoProDemo/数据集信息.json"),
    ],
)
def test_restore_nav_snapshot_rejects_malicious_archive(
    tmp_path: Path, fake_nav: FakeNavigation, bad_name: str, member_type: bytes, linkname: str
) -> None:
    """契约：restore_nav_snapshot 在动导航目录前拒绝绝对路径、.. 逃逸、非法顶层目录与硬链接。"""
    evil_tar = tmp_path / "evil.tar.gz"
    with tarfile.open(evil_tar, "w:gz") as tf:
        info = tarfile.TarInfo(name=bad_name)
        info.type = member_type
        if linkname:
            info.linkname = linkname
            tf.addfile(info)
        else:
            payload = b'{"evil": 1}'
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))

    before = tree_state(fake_nav.nav_root)
    with pytest.raises(InputError):
        restore_nav_snapshot(evil_tar, fake_nav.nav_root)
    assert tree_state(fake_nav.nav_root) == before


def test_cli_restore_nav_requires_worker_stopped_and_restores(tmp_path: Path) -> None:
    """契约：rdp restore-nav <snapshot> 拒绝在 worker 持锁时执行；停服后正常恢复并返回 0。"""
    from rdp import cli as rdp_cli

    assert rdp_cli.main(["restore-nav", "--help"]) == 0
    sample_arg = str(tmp_path / "a.tar.gz")
    assert parse_command(["restore-nav", sample_arg], console=_console()).snapshot == sample_arg
    with pytest.raises(SystemExit) as missing_arg:
        parse_command(["restore-nav"], console=_console())
    assert missing_arg.value.code == 2

    inputs = runtime_inputs(tmp_path)
    config = load_config(environ=inputs.environ, home=inputs.home).config
    paths = state_paths(config, ())
    nav = config.nav_root
    (nav / "按任务/Demo").mkdir(parents=True, exist_ok=True)
    info_json = nav / "按任务/Demo/数据集信息.json"
    info_json.write_text('{"dataset_id": "dataset-01"}\n', encoding="utf-8")

    snap = create_nav_snapshot(nav, tmp_path / "snaps", label="ops-cli")
    info_json.write_text('{"dataset_id": "broken"}\n', encoding="utf-8")

    # 1. worker 持锁期间拒绝恢复
    paths.root.mkdir(parents=True, exist_ok=True)
    with paths.worker_lock.open("w") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        console_locked = _console()
        code_locked = run_cli(
            ["restore-nav", str(snap)],
            inputs=inputs,
            console=console_locked,
            web=Mock(),
            signals=Mock(),
        )
        assert code_locked == 1
        assert "worker" in cast(io.StringIO, console_locked.stderr).getvalue()
        assert json.loads(info_json.read_text(encoding="utf-8"))["dataset_id"] == "broken"

    # 2. worker 停止后恢复成功
    console_ok = _console()
    code_ok = run_cli(
        ["restore-nav", str(snap)],
        inputs=inputs,
        console=console_ok,
        web=Mock(),
        signals=Mock(),
    )
    assert code_ok == 0
    assert "恢复完成" in cast(io.StringIO, console_ok.stdout).getvalue()
    assert json.loads(info_json.read_text(encoding="utf-8"))["dataset_id"] == "dataset-01"

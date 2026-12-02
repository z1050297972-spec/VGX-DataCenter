"""整批多任务单一派生数据集的导航创建、追加、回滚与命名消歧契约测试。

只使用 tmp_path 与 tests 假导航层，验证 build_batch_creation、build_batch_append、
resolve_batch_dataset_name 以及 CONSOLIDATE_TASK_DATASETS 的流水线重扫/测体积/回滚行为。
"""

import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from rdp.infra.actors import SYSTEM_ACTOR
from rdp.infra.config import StorageRootConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.diagnostics import InputError
from rdp.jobs.conversion._ingest_build import resolve_batch_dataset_name
from rdp.jobs.conversion._ingest_read import Conversion
from rdp.jobs.datasets.models import DatasetRow, FindingRow, SourceRow
from rdp.jobs.navwrite._create_read import Target
from rdp.jobs.navwrite._ingest_creation import (
    BatchCreationFacts,
    BatchTaskEntry,
    build_batch_append,
    build_batch_creation,
)
from rdp.jobs.navwrite.atomic import apply_plan, capture_before_images
from rdp.jobs.navwrite.create_models import (
    INFORMATION_FIELD_NAMES,
    DatasetInformation,
    DatasetPreviewParameters,
    FirstLink,
    FormatEntrySelection,
)
from rdp.jobs.navwrite.journal import write_journal
from rdp.jobs.navwrite.models import NavOperation
from rdp.jobs.navwrite.provenance import ActorStamp, LineageRecord
from rdp.jobs.navwrite.recovery import RecoveryDependencies, recover_navigation_writes
from rdp.jobs.types import JobClock, JobRecord, JobState, RecoveryMode
from tests.navwrite.navwrite_pipeline_support import (
    Harness,
    harness,
    job_rows,
    run_apply,
    save_preview,
)
from tests.navwrite.navwrite_support import noop, tree_state
from tests.support.nav_manifest import FakeNavigation

_STAMP = ActorStamp(kind="worker", account_id=None, account_name=None, at="2026-12-01T10:00:00Z")
_FORMAT = (FormatEntrySelection(format="lerobot", version="2.1"),)


@dataclass(frozen=True)
class _TaskSpec:
    """测试辅助：打包单个批次任务的展示字段与统计计数，避免构造参数过长。"""

    dataset_name: str
    task_key: str
    display_name: str
    job_id: int
    size_bytes: int
    episodes: int
    frames: int
    date: str = "2026-12-01"


def _fields(root_path: str, spec: _TaskSpec) -> dict[str, str]:
    """构造满足 M1 14 项名称表的最小字段字典。"""
    values = {field: "" for field in INFORMATION_FIELD_NAMES}
    values["数据集标识"] = spec.dataset_name
    values["地址"] = root_path
    values["数据大小"] = f"{spec.size_bytes} bytes"
    values["数据格式"] = "lerobot v2.1"
    values["FPS"] = "30"
    values[INFORMATION_FIELD_NAMES[12]] = f"{spec.episodes} episodes / {spec.frames} frames"
    values["信息来源与核验日期"] = f"agibot_tool 转换，{spec.date}"
    return values


def _lineage(spec: _TaskSpec) -> LineageRecord:
    """构造单任务转换的最小完整血缘记录。"""
    return LineageRecord(
        record_id=1,
        kind="转换",
        status="完整",
        note=None,
        inputs=({"dataset_id": "dataset-1", "source_id": "src-in"},),
        outputs=(),
        tool={"name": "agibot_tool", "version": "1.0", "commit": None, "binary_sha256": None},
        config={"path": "config.toml", "sha256": "0" * 64, "text": ""},
        robot_profile=None,
        parameters={"task_key": spec.task_key},
        job_id=spec.job_id,
        started_at="2026-12-01T09:50:00Z",
        finished_at="2026-12-01T10:00:00Z",
        ingest_check={"result": "通过", "warning_count": 0},
        recorded_by=_STAMP,
    )


def _params(name: str, batch_root: Path) -> DatasetPreviewParameters:
    """构造指向共用父目录单条软链接的批次入库参数。"""
    return DatasetPreviewParameters(
        dataset_name=name,
        data_origin="开源下载",
        information=DatasetInformation(robot_model="AgiBot", scene=("home",), tasks=(), fps=30),
        link=FirstLink(name="原始数据", target_path=str(batch_root)),
        format_entries=_FORMAT,
    )


def _facts(batch_root: Path, task_dir: Path, spec: _TaskSpec) -> BatchCreationFacts:
    """构造单个任务入库事实，供首任务创建或后续任务追加复用。"""
    return BatchCreationFacts(
        root_target=Target(str(batch_root), "directory", "lerobot", "2.1", "meta_info"),
        task=BatchTaskEntry(
            task_key=spec.task_key,
            display_name=spec.display_name,
            source_target=Target(str(task_dir), "directory", "lerobot", "2.1", "meta_info"),
        ),
        fields=_fields(str(batch_root), spec),
        lineage=_lineage(spec),
        codebase_version="v2.1",
        check_detail="LeRobot 四层入库检查完成",
        episodes=spec.episodes,
        frames=spec.frames,
        size_bytes=spec.size_bytes,
    )


def _stub_conversion(root_path: Path, input_name: str, job_id: int = 88) -> Conversion:
    """构造仅含名称、作业编号与根路径的转换对象，用于纯命名规则单测。"""
    now = datetime(2026, 12, 1, 10, tzinfo=UTC)
    record = JobRecord(
        job_id=job_id,
        type_name="convert_agibot_workflow_task",
        display_name="stub",
        parameters={},
        submitted_by=SYSTEM_ACTOR,
        submitter_deleted=False,
        submitted_at=now,
        resubmitted_from=None,
        state=JobState.COMPLETED,
        started_at=now,
        ended_at=now,
        progress=None,
        progress_at=None,
        elapsed_s=0.1,
        artifacts=(),
        tool_exit_code=0,
        log_path=None,
        summary=None,
        diagnostics=(),
        recovery_mode=RecoveryMode.RESTART,
        recovery_count=0,
    )
    root = StorageRootConfig(name="nas", path=root_path, writable=True)
    return Conversion(
        record=record,
        root=root,
        input_name=input_name,
        input_entry=f"按任务/{input_name}",
    )


def _assert_batch_entry_synced(
    h: Harness, batch_id: str, batch_root: Path, task_dirs: tuple[Path, Path]
) -> None:
    """核对两任务合并后的规范入口、按格式副本以及增量重扫索引一致性。"""
    entry = h.nav / "按任务/agibot_world_clean"
    assert (entry / "原始数据").readlink() == batch_root
    manifest = json.loads((entry / "原始路径.json").read_bytes())
    assert manifest["dataset_roots"] == [str(batch_root)]
    assert [s["direct_path"] for s in manifest["sources"]] == [str(p) for p in task_dirs]
    subtasks = json.loads((entry / "子任务.json").read_bytes())
    assert subtasks["task_count"] == 2
    assert [t["task_key"] for t in subtasks["tasks"]] == ["cat/task_a", "cat/task_b"]
    assert [t["sources"][0]["source_id"] for t in subtasks["tasks"]] == [
        s["source_id"] for s in manifest["sources"]
    ]
    lineage = json.loads((entry / "来源.json").read_bytes())["lineage"]
    assert [item["record_id"] for item in lineage] == [1, 2]
    assert [item["outputs"][0]["source_id"] for item in lineage] == [
        s["source_id"] for s in manifest["sources"]
    ]
    info_fields = {
        f["name"]: f["value_markdown"]
        for f in json.loads((entry / "数据集信息.json").read_bytes())["fields"]
    }
    assert info_fields["数据大小"] == "3500 bytes"
    assert info_fields[INFORMATION_FIELD_NAMES[12]] == "8 episodes / 320 frames"
    assert info_fields["信息来源与核验日期"].endswith("2026-12-02")

    replica = h.nav / "按格式/lerobot/2.1/agibot_world_clean"
    assert len(json.loads((replica / "原始路径.json").read_bytes())["sources"]) == 2
    assert json.loads((replica / "子任务.json").read_bytes())["task_count"] == 2
    with session_scope(h.case.engine, read_only=True) as session:
        row = session.get(DatasetRow, batch_id)
        assert row is not None and row.name == "agibot_world_clean"
        sources = list(
            session.execute(
                select(SourceRow).where(SourceRow.entry_path == "按任务/agibot_world_clean")
            ).scalars()
        )
        assert len(sources) == 2
        findings = list(
            session.execute(
                select(FindingRow).where(FindingRow.owner_key == f"dataset:{batch_id}")
            ).scalars()
        )
        assert findings == []


def test_batch_creation_and_append_end_to_end(tmp_path: Path, fake_nav: FakeNavigation) -> None:
    """验证契约：首任务建唯一派生数据集，后续任务追加数据块/子任务/血缘并同步格式副本与数据库索引。"""
    with harness(tmp_path, fake_nav) as h:
        batch_root = h.nav.parent / "roots/dataset1/agibot_world_clean"
        task_a = batch_root / "task_a"
        task_b = batch_root / "task_b"
        task_a.mkdir(parents=True)
        task_b.mkdir(parents=True)

        # 首任务创建单一派生数据集（CREATE_DATASET）。
        first_spec = _TaskSpec(
            "agibot_world_clean", "cat/task_a", "Task A", 101, 1000, 3, 120, "2026-12-01"
        )
        first_build = build_batch_creation(
            h.dependencies,
            _params("agibot_world_clean", batch_root),
            _facts(batch_root, task_a, first_spec),
            checkpoint=noop,
        )
        assert first_build.plan.operation is NavOperation.CREATE_DATASET
        batch_id = str(first_build.parameters["batch_dataset_id"])
        save_preview(h, first_build.plan, preview_id=501)
        first_out = run_apply(h, preview_id=501)
        assert first_out.error is None and first_out.result is not None

        # 第二任务以 CONSOLIDATE_TASK_DATASETS 追加到同一数据集，不新增平级条目或额外软链接。
        second_spec = _TaskSpec(
            "agibot_world_clean", "cat/task_b", "Task B", 102, 2500, 5, 200, "2026-12-02"
        )
        second_build = build_batch_append(
            h.dependencies,
            batch_id,
            _params("agibot_world_clean", batch_root),
            _facts(batch_root, task_b, second_spec),
            checkpoint=noop,
        )
        assert second_build.plan.operation is NavOperation.CONSOLIDATE_TASK_DATASETS
        assert second_build.report.link_count == 0
        before_jobs = len(job_rows(h))
        save_preview(h, second_build.plan, preview_id=601)
        second_out = run_apply(h, preview_id=601)
        assert second_out.error is None and second_out.result is not None

        _assert_batch_entry_synced(h, batch_id, batch_root, (task_a, task_b))
        # CONSOLIDATE_TASK_DATASETS 虽不增删软链接，仍须触发体积统计后续作业。
        new_jobs = job_rows(h)[before_jobs:]
        assert any(row.type_name == "dataset_sizing" for row in new_jobs), [
            row.type_name for row in new_jobs
        ]


def test_batch_append_rollback_restores_pre_append_state(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """验证契约：追加写入中途故障时，通过现有日志与启动恢复完整还原到追加前的导航状态。"""
    with harness(tmp_path, fake_nav) as h:
        batch_root = h.nav.parent / "roots/dataset1/agibot_rollback"
        task_a = batch_root / "task_a"
        task_b = batch_root / "task_b"
        task_a.mkdir(parents=True)
        task_b.mkdir(parents=True)

        first = build_batch_creation(
            h.dependencies,
            _params("agibot_rollback", batch_root),
            _facts(
                batch_root,
                task_a,
                _TaskSpec("agibot_rollback", "cat/task_a", "Task A", 201, 500, 1, 30),
            ),
            checkpoint=noop,
        )
        batch_id = str(first.parameters["batch_dataset_id"])
        save_preview(h, first.plan, preview_id=511)
        assert run_apply(h, preview_id=511).error is None
        before_append = tree_state(h.nav)

        second = build_batch_append(
            h.dependencies,
            batch_id,
            _params("agibot_rollback", batch_root),
            _facts(
                batch_root,
                task_b,
                _TaskSpec("agibot_rollback", "cat/task_b", "Task B", 202, 700, 2, 60),
            ),
            checkpoint=noop,
        )
        plan = second.plan
        assert len(plan.steps) >= 3
        write_journal(
            h.case.paths,
            plan,
            capture_before_images(h.nav, plan),
            950,
            datetime(2026, 12, 1, 12, tzinfo=UTC),
        )
        # 模拟只落盘前两步后进程崩溃，恢复流程必须把导航树完整退回追加前状态。
        partial = plan.model_copy(update={"steps": plan.steps[:2]})
        apply_plan(h.nav, partial, 950, checkpoint=noop)
        recovered = recover_navigation_writes(
            RecoveryDependencies(
                h.case.engine,
                h.case.paths,
                h.nav,
                JobClock(lambda: datetime(2026, 12, 1, 12, 1, tzinfo=UTC), time.monotonic),
            ),
            checkpoint=noop,
        )
        assert not recovered.blocked and recovered.journals
        assert tree_state(h.nav) == before_append


def test_batch_append_rejects_mismatched_parent_link_and_outside_source(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """验证契约：任务产物不在共用父目录下，或追加目标父目录与已有链接不一致时必须拒绝且不改导航层。"""
    with harness(tmp_path, fake_nav) as h:
        root_a = h.nav.parent / "roots/dataset1/batch_a"
        root_b = h.nav.parent / "roots/dataset1/batch_b"
        task_a = root_a / "task_a"
        task_b = root_b / "task_b"
        task_a.mkdir(parents=True)
        task_b.mkdir(parents=True)

        # 产物路径不在共用父目录之下时直接拒绝创建。
        with pytest.raises(InputError):
            build_batch_creation(
                h.dependencies,
                _params("batch_a", root_a),
                _facts(
                    root_a,
                    task_b,
                    _TaskSpec("batch_a", "cat/task_b", "Task B", 301, 100, 1, 10),
                ),
                checkpoint=noop,
            )

        # 正常创建指向 batch_a 的数据集后，试图把 batch_b 下的任务追加进来必须被拒绝。
        first = build_batch_creation(
            h.dependencies,
            _params("batch_a", root_a),
            _facts(
                root_a,
                task_a,
                _TaskSpec("batch_a", "cat/task_a", "Task A", 302, 100, 1, 10),
            ),
            checkpoint=noop,
        )
        batch_id = str(first.parameters["batch_dataset_id"])
        save_preview(h, first.plan, preview_id=521)
        assert run_apply(h, preview_id=521).error is None
        before = tree_state(h.nav)

        with pytest.raises(InputError):
            build_batch_append(
                h.dependencies,
                batch_id,
                _params("batch_a", root_b),
                _facts(
                    root_b,
                    task_b,
                    _TaskSpec("batch_a", "cat/task_b", "Task B", 303, 100, 1, 10),
                ),
                checkpoint=noop,
            )
        assert tree_state(h.nav) == before


def test_resolve_batch_dataset_name_rules(tmp_path: Path) -> None:
    """验证契约：自定义目录空闲直用、撞名原输入加 _lerobot、按任务/按格式占用按预览编号消歧。"""
    nav = tmp_path / "nav"
    (nav / "按任务/agibot_world_alpha").mkdir(parents=True)
    (nav / "按任务/EgoProDemo").mkdir(parents=True)
    alpha = _stub_conversion(tmp_path / "nas", "agibot_world_alpha", job_id=88)
    g2 = _stub_conversion(tmp_path / "nas", "EgoProDemo", job_id=99)

    # 1) 自定义目录名空闲时直接采用叶目录名。
    assert (
        resolve_batch_dataset_name(nav, alpha, "nested/agibot_clean", 42, _FORMAT) == "agibot_clean"
    )

    # 2) 自定义目录名与原输入数据集同名且已被占用时，优先加 _lerobot 区分派生数据集。
    assert (
        resolve_batch_dataset_name(nav, alpha, "agibot_world_alpha", 42, _FORMAT)
        == "agibot_world_alpha_lerobot"
    )

    # 3) 即使按任务空闲但按格式副本已占用，也必须继续消歧到 _<preview_id>。
    (nav / "按格式/lerobot/2.1/agibot_world_alpha_lerobot").mkdir(parents=True)
    assert (
        resolve_batch_dataset_name(nav, alpha, "agibot_world_alpha", 42, _FORMAT)
        == "agibot_world_alpha_lerobot_42"
    )

    # 4) 默认 "转换" 父目录回退到 <input_name>_lerobot，再次被占时追加预览编号。
    assert resolve_batch_dataset_name(nav, g2, "转换", 55, _FORMAT) == "EgoProDemo_lerobot"
    (nav / "按任务/EgoProDemo_lerobot").mkdir(parents=True)
    assert resolve_batch_dataset_name(nav, g2, "转换", 55, _FORMAT) == "EgoProDemo_lerobot_55"

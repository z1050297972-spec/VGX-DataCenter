"""极简工具作业端到端执行契约测试：流式日志、零校验自动入库、部分失败续跑与清理（ADR 0013）。"""

import stat
import sys
import time
from pathlib import Path
from threading import Event, Lock

from rdp.infra.config import PlatformConfig, StorageRootConfig
from rdp.infra.db.connection import create_database_engine, session_scope
from rdp.infra.db.migration import migrate
from rdp.infra.state import StatePaths, initialize_state, state_paths
from rdp.jobs.datasets.rescan import RescanDependencies
from rdp.jobs.execution import ExecutionWork, ExecutorDependencies, execute_job
from rdp.jobs.logs import read_log_chunk
from rdp.jobs.navwrite.provenance import read_provenance
from rdp.jobs.navwrite.wiring import build_nav_write_dependencies
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.progress import ExecutionMonitor, ExecutionSignals
from rdp.jobs.records import claim_job, find_job
from rdp.jobs.registry import JobRegistry, production_registry
from rdp.jobs.service import JobService
from rdp.jobs.tool_runner import (
    TOOL_CLEANUP_TYPE,
    TOOL_INGEST_TYPE,
    TOOL_PREFLIGHT_TYPE,
    TOOL_RUN_TYPE,
    read_run_state,
)
from rdp.jobs.types import ExecutionMode, JobClock, JobRecord, JobState
from tests.jobs.jobs_storage_support import NOW
from tests.jobs.scheduling.jobs_scheduling_support import claim_fixture, resources_fixture
from tests.support.nav_manifest import FakeNavigation


class _RunnerHarness:
    """在临时目录中装配真实 production_registry 与 worker 执行器的测试夹具。"""

    def __init__(self, tmp_path: Path, fake_nav: FakeNavigation) -> None:
        self.writable_root = tmp_path / "nas_writable"
        self.writable_root.mkdir(parents=True, exist_ok=True)
        roots = (
            *fake_nav.storage_roots,
            StorageRootConfig(
                name="platform_nas",
                path=self.writable_root,
                nfs_export="10.0.0.1:/platform",
                writable=True,
            ),
        )
        self.nav_root = fake_nav.nav_root
        self.state_dir = tmp_path / "state"
        temp_registry = production_registry()
        self.paths: StatePaths = state_paths(
            PlatformConfig(state_dir=self.state_dir, nav_root=self.nav_root, storage_roots=roots),
            tuple(item.display_name for item in temp_registry.definitions()),
        )
        initialize_state(self.paths)
        migrate(self.paths, now=NOW)
        self.engine = create_database_engine(self.paths.database)
        self.rescan = RescanDependencies(self.engine, self.nav_root, roots, None)
        self.nav_write = build_nav_write_dependencies(self.rescan, self.paths)
        self.registry: JobRegistry = production_registry(self.rescan, self.nav_write)
        self.service = JobService(self.engine, self.registry)

    def close(self) -> None:
        self.engine.dispose()

    def run_job(self, type_name: str, parameters: dict[str, object]) -> JobRecord:
        """通过真实 JobService 提交并执行一个指定类型的作业，返回终态记录。"""
        submitted = self.service.submit_system(type_name, parameters, now=NOW)
        return self.execute_existing(submitted.job_id)

    def execute_existing(self, job_id: int) -> JobRecord:
        """领取并执行队列中已有编号的作业（例如自动提交的 tool_ingest）。"""
        with session_scope(self.engine) as session:
            record = claim_job(session, job_id, now=NOW, paths=self.paths, gpu_index=None)
        deps = ExecutorDependencies(
            self.engine,
            self.registry,
            self.paths,
            JobClock(lambda: NOW, time.monotonic),
            resources=resources_fixture(self.registry),
            storage=None,
        )
        work = ExecutionWork(record, ExecutionMode.FRESH, None, claim=claim_fixture(record, deps))
        finished = execute_job(
            work,
            deps,
            ExecutionSignals(Event(), Event(), ExecutionMonitor([], None, Lock())),
        )
        assert finished is not None
        return finished

    def queued_jobs_of(self, type_name: str) -> list[int]:
        """查找数据库里指定类型的全部排队作业编号。"""
        from sqlalchemy import select

        from rdp.jobs.models import JobRow

        with session_scope(self.engine, read_only=True) as session:
            rows = session.scalars(
                select(JobRow.job_id)
                .where(JobRow.type_name == type_name, JobRow.state == JobState.QUEUED.value)
                .order_by(JobRow.job_id)
            ).all()
            return list(rows)


def _install_fake_tool(nav_root: Path, tool_id: str, script_body: str, manifest_toml: str) -> Path:
    """在假导航层的 工具/ 目录下写入测试用独立脚本与 rdp-tool.toml。"""
    tool_dir = nav_root / "工具" / tool_id
    script = tool_dir / "run.py"
    tool_dir.mkdir(parents=True, exist_ok=True)
    script.write_text(f"#!{sys.executable}\n{script_body}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    (tool_dir / "rdp-tool.toml").write_text(manifest_toml, encoding="utf-8")
    return script


def _collect_all_log_lines(paths: StatePaths, log_path: str | None) -> list[str]:
    """按小分片增量拉取完整作业日志，验证字节偏移流式续读不漏行。"""
    chunk = read_log_chunk(paths, log_path, offset=0, limit_bytes=120)
    assert chunk.status == "available" and chunk.next_offset > 0
    lines = list(chunk.lines)
    cursor = chunk.next_offset
    while True:
        nxt = read_log_chunk(paths, log_path, offset=cursor, limit_bytes=256)
        lines.extend(nxt.lines)
        if not nxt.has_more:
            return lines
        cursor = nxt.next_offset


def _assert_single_ingested(harness: _RunnerHarness, run_job_id: int) -> None:
    """断言单数据集产物已入正式区、建双视图入口、记血缘并自动清理暂存。"""
    assert (
        harness.writable_root / "converted" / "demo_out_v30" / "data.bin"
    ).read_bytes() == b"payload"
    entry_dir = harness.nav_root / "按任务" / "demo_out_v30"
    assert entry_dir.is_dir()
    assert (harness.nav_root / "按格式" / "lerobot" / "3.0" / "demo_out_v30").is_dir()
    provenance = read_provenance(entry_dir)
    assert provenance.document is not None and len(provenance.document.lineage) == 1
    rec = provenance.document.lineage[0]
    assert rec.kind == "转换" and rec.tool is not None
    assert rec.tool["version"] == "1.2.3" and rec.tool["executable_sha256"] is not None
    state = read_run_state(harness.paths, run_job_id)
    assert state is not None and state.staging_cleaned is True
    assert state.items[0].status == "ingested"
    assert state.items[0].entry_path == "按任务/demo_out_v30"
    assert not Path(state.staging_dir).exists() and not Path(state.scratch_dir).exists()


def test_preflight_streaming_and_single_auto_ingest(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """验证契约：预检流式日志可按字节偏移增量读取；单数据集运行退出码 0 后自动改名入库写血缘并清暂存。"""
    script_body = """
import json, os, sys
from pathlib import Path
mode = sys.argv[1]
if mode == "check":
    print("preflight line 1", flush=True)
    print("preflight warn", file=sys.stderr, flush=True)
    raise SystemExit(0)
out_dir = Path(sys.argv[2])
(out_dir / "meta").mkdir(parents=True, exist_ok=True)
(out_dir / "meta" / "info.json").write_text(json.dumps({
    "codebase_version": "v3.0",
    "robot_type": "r1_lite",
    "fps": 30,
    "total_episodes": 2,
    "total_frames": 120,
    "camera_parameters": {"extra": "allowed_without_blocking"},
}), encoding="utf-8")
(out_dir / "data.bin").write_bytes(b"payload")
print(f"env_offline={os.environ.get('HF_HUB_OFFLINE')}", flush=True)
print("convert finished", flush=True)
"""
    manifest = """
schema_version = 1
id = "single_demo"
name = "单产物演示工具"
version = "1.2.3"
executable = "run.py"
output_format = "lerobot"
output_layout = "single"

[preflight]
args = ["check", "{input_path}"]

[run]
args = ["convert", "{output_dir}", "{input_path}"]
"""
    _install_fake_tool(fake_nav.nav_root, "single_demo", script_body, manifest)
    harness = _RunnerHarness(tmp_path, fake_nav)
    try:
        raw_input = fake_nav.storage_roots[0].path / "raw_sample"
        raw_input.mkdir(parents=True, exist_ok=True)
        preflight = harness.run_job(
            TOOL_PREFLIGHT_TYPE,
            {"tool_id": "single_demo", "input_path": str(raw_input), "params": {}},
        )
        assert preflight.summary is not None and preflight.summary.outcome is JobOutcome.SUCCEEDED
        joined = "\n".join(_collect_all_log_lines(harness.paths, preflight.log_path))
        assert "preflight line 1" in joined and "stderr single_demo│preflight warn" in joined

        run_rec = harness.run_job(
            TOOL_RUN_TYPE,
            {
                "tool_id": "single_demo",
                "input_path": str(raw_input),
                "params": {},
                "output_root": "platform_nas",
                "target_dir": "converted",
                "dataset_name": "demo_out_v30",
                "auto_ingest": True,
            },
        )
        assert run_rec.summary is not None and run_rec.summary.outcome is JobOutcome.SUCCEEDED
        log_chunk = read_log_chunk(harness.paths, run_rec.log_path, offset=0)
        assert any("env_offline=1" in line for line in log_chunk.lines)
        assert any("执行命令：" in line for line in log_chunk.lines)

        ingest_ids = harness.queued_jobs_of(TOOL_INGEST_TYPE)
        assert len(ingest_ids) == 1
        ingest_rec = harness.execute_existing(ingest_ids[0])
        assert ingest_rec.summary is not None and ingest_rec.summary.outcome is JobOutcome.SUCCEEDED
        _assert_single_ingested(harness, run_rec.job_id)
    finally:
        harness.close()


def _assert_whole_package_conflict_rename_and_cleanup(
    harness: _RunnerHarness, resumed_job_id: int
) -> None:
    """断言同名冲突保留整包暂存并标 conflict，改名入库后整包迁出、按 v2.1 建单卡入口并清暂存。"""
    # 用假导航层里已有的合法数据集名触发重名冲突，验证冲突时绝不覆盖且保留暂存。
    existing_name = sorted(
        entry.name for entry in (harness.nav_root / "按任务").iterdir() if entry.is_dir()
    )[0]
    conflict_job = harness.run_job(
        TOOL_INGEST_TYPE,
        {
            "run_job_id": resumed_job_id,
            "items": [{"relative_name": ".", "dataset_name": existing_name}],
            "target_dir": None,
        },
    )
    assert conflict_job.summary is not None
    assert conflict_job.summary.outcome is JobOutcome.SUCCEEDED_WITH_WARNINGS
    after_conflict = read_run_state(harness.paths, resumed_job_id)
    assert after_conflict is not None
    assert after_conflict.items[0].status == "conflict"

    renamed_job = harness.run_job(
        TOOL_INGEST_TYPE,
        {
            "run_job_id": resumed_job_id,
            "items": [{"relative_name": ".", "dataset_name": "multi_pkg_v21"}],
            "target_dir": None,
        },
    )
    assert renamed_job.summary is not None and renamed_job.summary.outcome is JobOutcome.SUCCEEDED
    # 整包只新建 1 个数据集入口，内部原样保留 task_a 和 task_b，并按声明版本挂入按格式/lerobot/2.1/。
    assert (harness.nav_root / "按任务" / "multi_pkg_v21").is_dir()
    assert not (harness.nav_root / "按任务" / "task_a").exists()
    assert not (harness.nav_root / "按任务" / "task_b").exists()
    assert (harness.nav_root / "按格式" / "lerobot" / "2.1" / "multi_pkg_v21").is_dir()
    assert (
        harness.writable_root / "batch" / "multi_pkg_v21" / "task_a" / "ok.txt"
    ).read_text() == "a"
    assert (
        harness.writable_root / "batch" / "multi_pkg_v21" / "task_b" / "ok.txt"
    ).read_text() == "b"

    after_renamed = read_run_state(harness.paths, resumed_job_id)
    assert after_renamed is not None and after_renamed.staging_cleaned is True
    assert not Path(after_renamed.staging_dir).exists()
    assert not Path(after_renamed.scratch_dir).exists()

    cleanup_job = harness.run_job(TOOL_CLEANUP_TYPE, {"run_job_id": resumed_job_id})
    with session_scope(harness.engine, read_only=True) as session:
        final_cleanup = find_job(session, cleanup_job.job_id)
    assert final_cleanup.summary is not None
    assert final_cleanup.summary.outcome is JobOutcome.SUCCEEDED


def test_multi_subdir_whole_package_resume_conflict_and_v21_ingest(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """验证契约（方式 B）：多子目录产物不拆平级数据集，支持失败续跑、整包冲突改名、v2.1 归类及清暂存。"""
    script_body = """
import sys
from pathlib import Path
out_dir = Path(sys.argv[1])
scratch = Path(sys.argv[2])
marker = scratch / "resumed.flag"
if not marker.exists():
    (out_dir / "task_a").mkdir(parents=True, exist_ok=True)
    (out_dir / "task_a" / "ok.txt").write_text("a", encoding="utf-8")
    marker.write_text("seen", encoding="utf-8")
    print("task_a done, simulating failure", file=sys.stderr, flush=True)
    raise SystemExit(2)
(out_dir / "task_b").mkdir(parents=True, exist_ok=True)
(out_dir / "task_b" / "ok.txt").write_text("b", encoding="utf-8")
print("resumed and wrote task_b", flush=True)
"""
    manifest = """
schema_version = 1
id = "multi_demo"
name = "多产物断点工具"
version = "0.2.0"
executable = "run.py"
output_format = "lerobot"
output_version = "{param.format}"
output_layout = "multi_subdir"

[run]
args = ["{output_dir}", "{scratch_dir}"]

[[params]]
key = "format"
label = "输出版本"
kind = "select"
default = "v2.1"
options = ["v2.1", "v3.0"]
required = true
"""
    _install_fake_tool(fake_nav.nav_root, "multi_demo", script_body, manifest)
    harness = _RunnerHarness(tmp_path, fake_nav)
    try:
        raw_input = fake_nav.storage_roots[0].path / "multi_raw"
        raw_input.mkdir(parents=True, exist_ok=True)
        failed_run = harness.run_job(
            TOOL_RUN_TYPE,
            {
                "tool_id": "multi_demo",
                "input_path": str(raw_input),
                "params": {"format": "v2.1"},
                "output_root": "platform_nas",
                "target_dir": "batch",
                "ingest_mode": "none",
                "auto_ingest": False,
            },
        )
        assert failed_run.summary is not None and failed_run.summary.outcome is JobOutcome.FAILED
        state1 = read_run_state(harness.paths, failed_run.job_id)
        assert state1 is not None and not state1.staging_cleaned
        assert state1.output_version == "2.1"
        assert len(state1.items) == 1
        assert state1.items[0].relative_name == "."
        assert state1.items[0].subdir_count == 1
        assert state1.items[0].preview_subdirs == ("task_a",)
        assert (Path(state1.scratch_dir) / "resumed.flag").is_file()

        # 原地续跑复用同一 run_dir_id 与 scratch 断点，产出 task_b 后整包包含 2 个子目录。
        resumed = harness.run_job(
            TOOL_RUN_TYPE,
            {
                "tool_id": "multi_demo",
                "input_path": str(raw_input),
                "params": {"format": "v2.1"},
                "output_root": "platform_nas",
                "target_dir": "batch",
                "ingest_mode": "none",
                "auto_ingest": False,
                "resume_from_job_id": failed_run.job_id,
            },
        )
        assert resumed.summary is not None and resumed.summary.outcome is JobOutcome.SUCCEEDED
        resumed_state = read_run_state(harness.paths, resumed.job_id)
        assert resumed_state is not None and resumed_state.run_dir_id == state1.run_dir_id
        assert len(resumed_state.items) == 1
        assert resumed_state.items[0].subdir_count == 2
        assert resumed_state.items[0].preview_subdirs == ("task_a", "task_b")
        _assert_whole_package_conflict_rename_and_cleanup(harness, resumed.job_id)
    finally:
        harness.close()


def test_readonly_mode_skips_ingest_and_cleans_empty_staging(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """验证契约：只读检查模式（不写 output_dir 且 ingest_mode=none）成功退出时不报空输出警告、不入库并清暂存。"""
    script_body = """
import sys
print(f"verified {sys.argv[2]}", flush=True)
"""
    manifest = """
schema_version = 1
id = "inspect_demo"
name = "多模式检测演示"
version = "0.1.0"
executable = "run.py"

[[modes]]
id = "verify"
label = "只读校验"
default_ingest_mode = "none"

[modes.run]
args = ["verify", "{input_path}"]
"""
    _install_fake_tool(fake_nav.nav_root, "inspect_demo", script_body, manifest)
    harness = _RunnerHarness(tmp_path, fake_nav)
    try:
        raw_input = fake_nav.storage_roots[0].path / "sample_ro"
        raw_input.mkdir(parents=True, exist_ok=True)
        run_rec = harness.run_job(
            TOOL_RUN_TYPE,
            {
                "tool_id": "inspect_demo",
                "mode": "verify",
                "input_path": str(raw_input),
                "params": {},
                "output_root": "platform_nas",
                "target_dir": "unused",
                "ingest_mode": "none",
                "auto_ingest": False,
            },
        )
        assert run_rec.summary is not None
        assert run_rec.summary.outcome is JobOutcome.SUCCEEDED
        assert run_rec.summary.warning_count == 0
        assert harness.queued_jobs_of(TOOL_INGEST_TYPE) == []
        state = read_run_state(harness.paths, run_rec.job_id)
        assert state is not None and state.staging_cleaned is True
        assert state.mode_id == "verify" and state.ingest_mode == "none"
    finally:
        harness.close()


def test_dataset_ingest_rejects_model_weights_root_and_structural_subdir_naming(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """回归契约：纯 model_weights 存储根拒绝数据集自动入库，且单结构子目录（如 meta）下载默认沿用仓库名而非 meta。"""
    from rdp.jobs._download_receipt import derive_repo_dataset_name
    from rdp.storage_access.models import StoragePermission, StorageRootRow, StorageUsageKind

    assert (
        derive_repo_dataset_name("https://hf-mirror.com/datasets/lerobot/pusht/tree/main/meta")
        == "pusht"
    )
    assert derive_repo_dataset_name("lerobot/pusht", "meta", strip_subdir=False) == "pusht"
    assert (
        derive_repo_dataset_name(
            "https://huggingface.co/datasets/MINT-SJTU/RW-RL-Dataset/tree/main/r1lite_toast"
        )
        == "r1lite_toast"
    )

    weights_dir = tmp_path / "weights_only"
    weights_dir.mkdir(parents=True, exist_ok=True)
    script_body = """
import sys
from pathlib import Path
out_dir = Path(sys.argv[2])
out_dir.mkdir(parents=True, exist_ok=True)
(out_dir / "data.bin").write_bytes(b"payload")
"""
    manifest = """
schema_version = 1
id = "dl_demo"
name = "下载入库演示"
version = "0.1.0"
executable = "run.py"
requires_input = false
output_format = "lerobot"

[run]
args = ["dl", "{output_dir}"]
"""
    _install_fake_tool(fake_nav.nav_root, "dl_demo", script_body, manifest)
    harness = _RunnerHarness(tmp_path, fake_nav)
    try:
        with session_scope(harness.engine) as session:
            session.add_all(
                [
                    StorageRootRow(
                        name="platform_nas",
                        path=str(harness.writable_root),
                        nfs_export="10.0.0.1:/platform",
                        writable=True,
                        usage_kind=StorageUsageKind.MIXED.value,
                        default_member_permission=StoragePermission.READ_WRITE.value,
                        created_at=NOW,
                        updated_at=NOW,
                    ),
                    StorageRootRow(
                        name="weights_nas",
                        path=str(weights_dir),
                        nfs_export="10.0.0.1:/weights",
                        writable=True,
                        usage_kind=StorageUsageKind.MODEL_WEIGHTS.value,
                        default_member_permission=StoragePermission.READ_WRITE.value,
                        created_at=NOW,
                        updated_at=NOW,
                    ),
                ]
            )
        rejected = harness.run_job(
            TOOL_RUN_TYPE,
            {
                "tool_id": "dl_demo",
                "params": {},
                "output_root": "weights_nas",
                "target_dir": "开源下载",
                "ingest_mode": "new_dataset",
                "auto_ingest": True,
            },
        )
        assert rejected.summary is not None
        assert rejected.summary.outcome is JobOutcome.FAILED
        assert any(diag.rule == "TOOL_OUTPUT_ROOT_USAGE" for diag in rejected.diagnostics)
        assert harness.queued_jobs_of(TOOL_INGEST_TYPE) == []
    finally:
        harness.close()


def test_ingest_lexists_blocks_broken_symlink_and_cleanup_pulses_checkpoint(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """验证契约：入库用 lexists 拦截悬空软链接冲突且不跟随软链；cleanup_run_dirs 按步长触发取消检查点。"""
    from rdp.jobs.tool_runner._runtime import cleanup_run_dirs

    script_body = """
import sys
from pathlib import Path
out_dir = Path(sys.argv[1])
out_dir.mkdir(parents=True, exist_ok=True)
(out_dir / "result.bin").write_bytes(b"ok")
"""
    manifest = """
schema_version = 1
id = "sym_guard"
name = "软链防呆工具"
version = "0.1.0"
executable = "run.py"
requires_input = false
output_format = "lerobot"

[run]
args = ["{output_dir}"]
"""
    _install_fake_tool(fake_nav.nav_root, "sym_guard", script_body, manifest)
    harness = _RunnerHarness(tmp_path, fake_nav)
    try:
        run_rec = harness.run_job(
            TOOL_RUN_TYPE,
            {
                "tool_id": "sym_guard",
                "params": {},
                "output_root": "platform_nas",
                "target_dir": "safe_out",
                "ingest_mode": "none",
                "auto_ingest": False,
            },
        )
        assert run_rec.summary is not None and run_rec.summary.outcome is JobOutcome.SUCCEEDED

        # 在正式目标路径预置一条指向不存在目标的悬空软链接：exists() 为 False，lexists() 必须拦截报 conflict。
        dangling_target = harness.writable_root / "safe_out" / "dangling_ds"
        dangling_target.parent.mkdir(parents=True, exist_ok=True)
        dangling_target.symlink_to(tmp_path / "never_exists")

        conflict_rec = harness.run_job(
            TOOL_INGEST_TYPE,
            {
                "run_job_id": run_rec.job_id,
                "items": [{"relative_name": ".", "dataset_name": "dangling_ds"}],
                "target_dir": "safe_out",
            },
        )
        assert conflict_rec.summary is not None
        assert conflict_rec.summary.outcome is JobOutcome.SUCCEEDED_WITH_WARNINGS
        state_after = read_run_state(harness.paths, run_rec.job_id)
        assert state_after is not None and state_after.items[0].status == "conflict"

        # 在暂存目录创建 300 个小文件与一条外部软链，验证 cleanup_run_dirs 周期触发检查点且不删软链目标。
        outside_keep = tmp_path / "outside_keep"
        outside_keep.mkdir()
        (outside_keep / "important.txt").write_text("keep", encoding="utf-8")

        big_stage = Path(state_after.staging_dir) / "bulk"
        big_stage.mkdir(parents=True, exist_ok=True)
        for idx in range(300):
            (big_stage / f"f_{idx:03d}.tmp").write_bytes(b"1")
        (big_stage / "ext_link").symlink_to(outside_keep)

        pulses = 0

        def count_pulse() -> None:
            nonlocal pulses
            pulses += 1

        writable_cfg = next(r for r in harness.rescan.roots if r.name == "platform_nas")
        cleanup_run_dirs(
            writable_cfg, harness.paths, state_after.run_dir_id, checkpoint=count_pulse
        )
        assert pulses >= 3
        assert not Path(state_after.staging_dir).exists()
        assert (outside_keep / "important.txt").read_text(encoding="utf-8") == "keep"
    finally:
        harness.close()


def test_in_place_tool_auto_refreshes_dataset_signature_and_marks_model_stale(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """契约：原位工具（modifies_input=True + ingest_mode=none + dataset_id + 退出码 0）完工自动刷新单数据集版本与 data_signature，驱动 /models 翻为 stale_data；非零退出或只读模式不触发刷新。"""
    import json
    from dataclasses import replace

    from rdp.infra.config import StorageConfig
    from rdp.infra.storage import (
        DeviceNumber,
        MountInspector,
        StorageAccessChecker,
        read_storage_root,
    )
    from rdp.jobs.datasets.models import DatasetRow
    from rdp.models.models import DatasetArchitectureCheckRow
    from rdp.models.service import compute_freshness

    # 1. 先安装“先产出一个位于可写根的新数据集，再对其执行原位清洗/失败/只读模式”的测试工具。
    seed_script = """
import json, sys
from pathlib import Path
out_dir = Path(sys.argv[1])
(out_dir / "meta").mkdir(parents=True, exist_ok=True)
(out_dir / "meta" / "info.json").write_text(json.dumps({
    "codebase_version": "v2.1",
    "robot_type": "aloha",
    "fps": 30,
    "total_episodes": 2,
    "total_frames": 60,
}), encoding="utf-8")
(out_dir / "data.bin").write_bytes(b"v21")
"""
    seed_manifest = """
schema_version = 1
id = "seed_writable_ds"
name = "可写根种子数据集工具"
version = "0.1.0"
executable = "run.py"
requires_input = false
output_format = "lerobot"
output_version = "2.1"

[run]
args = ["{output_dir}"]
"""
    inplace_script = """
import json, sys
from pathlib import Path
mode = sys.argv[1]
target = Path(sys.argv[2])
if mode == "fail_clean":
    print("simulated error", file=sys.stderr, flush=True)
    raise SystemExit(2)
if mode == "clean":
    info_path = target / "meta" / "info.json"
    info = json.loads(info_path.read_text(encoding="utf-8"))
    info["codebase_version"] = "v3.0"
    info_path.write_text(json.dumps(info), encoding="utf-8")
    print("in-place upgrade done", flush=True)
elif mode == "audit":
    print("readonly audit ok", flush=True)
"""
    inplace_manifest = """
schema_version = 1
id = "inplace_cleaner"
name = "原位清洗测试工具"
version = "0.3.0"
executable = "run.py"
default_ingest_mode = "none"

[[modes]]
id = "clean"
label = "原位升级"
modifies_input = true
default_ingest_mode = "none"

[modes.run]
args = ["clean", "{input_path}"]

[[modes]]
id = "fail_clean"
label = "原位失败"
modifies_input = true
default_ingest_mode = "none"

[modes.run]
args = ["fail_clean", "{input_path}"]

[[modes]]
id = "audit"
label = "只读检查"
modifies_input = false
default_ingest_mode = "none"

[modes.run]
args = ["audit", "{input_path}"]
"""
    _install_fake_tool(fake_nav.nav_root, "seed_writable_ds", seed_script, seed_manifest)
    _install_fake_tool(fake_nav.nav_root, "inplace_cleaner", inplace_script, inplace_manifest)

    harness = _RunnerHarness(tmp_path, fake_nav)
    try:
        # 挂载合成 mountinfo，让单数据集 reindex 执行真实第二段存储检查并产出 data_signature。
        roots = harness.rescan.roots
        devices = {
            root.uuid: DeviceNumber(8, idx + 1)
            for idx, root in enumerate(roots)
            if root.uuid is not None
        }
        mount_lines: list[str] = []
        for idx, root in enumerate(roots):
            if root.nfs_export is not None:
                mount_lines.append(
                    f"{idx + 1} 0 0:{idx + 20} / {root.path} rw - nfs4 {root.nfs_export} rw"
                )
            else:
                mount_lines.append(f"{idx + 1} 0 8:{idx + 1} / {root.path} rw - ext4 /dev/fake rw")
        mount_text = "\n".join(mount_lines)
        checker = StorageAccessChecker(
            MountInspector(roots, lambda: mount_text, devices.get, lambda: NOW),
            StorageConfig(access_timeout_s=1),
            read_storage_root,
        )
        harness.rescan = replace(harness.rescan, storage=checker)
        harness.nav_write = build_nav_write_dependencies(harness.rescan, harness.paths)
        harness.registry = production_registry(harness.rescan, harness.nav_write)
        harness.service = JobService(harness.engine, harness.registry)

        # 2. 先在可写存储根入库一个绑定数据集，取得初始 data_signature。
        seed_run = harness.run_job(
            TOOL_RUN_TYPE,
            {
                "tool_id": "seed_writable_ds",
                "params": {},
                "output_root": "platform_nas",
                "target_dir": "editable",
                "dataset_name": "editable_ds",
                "ingest_mode": "new_dataset",
                "auto_ingest": True,
            },
        )
        assert seed_run.summary is not None and seed_run.summary.outcome is JobOutcome.SUCCEEDED
        ingest_ids = harness.queued_jobs_of(TOOL_INGEST_TYPE)
        assert len(ingest_ids) == 1
        ingest_rec = harness.execute_existing(ingest_ids[0])
        assert ingest_rec.summary is not None and ingest_rec.summary.outcome is JobOutcome.SUCCEEDED
        seed_state = read_run_state(harness.paths, seed_run.job_id)
        assert seed_state is not None and seed_state.items[0].dataset_id is not None
        dataset_id = seed_state.items[0].dataset_id

        with session_scope(harness.engine, read_only=True) as session:
            ds_before = session.get(DatasetRow, dataset_id)
            assert ds_before is not None and ds_before.data_signature is not None
            initial_sig = ds_before.data_signature

        # 模拟该数据集在 /models 准入矩阵已有 fresh 核验记录。
        fake_check = DatasetArchitectureCheckRow(
            dataset_id=dataset_id,
            arch_id=1,
            checked_spec_version=1,
            checked_data_signature=initial_sig,
            auto_verdict="pass",
            checked_at=NOW,
        )
        assert (
            compute_freshness(
                dataset_exists=True,
                current_data_signature=initial_sig,
                current_spec_version=1,
                check=fake_check,
            )
            == "fresh"
        )

        # 3. 只读模式（modifies_input=False）成功退出：绝不误刷 data_revision 或 data_signature。
        audit_run = harness.run_job(
            TOOL_RUN_TYPE,
            {
                "tool_id": "inplace_cleaner",
                "mode": "audit",
                "dataset_id": dataset_id,
                "params": {},
                "output_root": "platform_nas",
                "ingest_mode": "none",
                "auto_ingest": False,
            },
        )
        assert audit_run.summary is not None and audit_run.summary.outcome is JobOutcome.SUCCEEDED
        with session_scope(harness.engine, read_only=True) as session:
            ds_after_audit = session.get(DatasetRow, dataset_id)
            assert ds_after_audit is not None and ds_after_audit.data_signature == initial_sig

        # 4. 原位模式但退出码非 0：绝不刷新 data_revision 或 data_signature。
        failed_run = harness.run_job(
            TOOL_RUN_TYPE,
            {
                "tool_id": "inplace_cleaner",
                "mode": "fail_clean",
                "dataset_id": dataset_id,
                "params": {},
                "output_root": "platform_nas",
                "ingest_mode": "none",
                "auto_ingest": False,
            },
        )
        assert failed_run.summary is not None and failed_run.summary.outcome is JobOutcome.FAILED
        with session_scope(harness.engine, read_only=True) as session:
            ds_after_fail = session.get(DatasetRow, dataset_id)
            assert ds_after_fail is not None and ds_after_fail.data_signature == initial_sig

        # 5. 原位模式（modifies_input=True + ingest_mode=none + dataset_id）退出码 0：
        #    自动推进 数据集信息.json 版本、同步格式副本并刷新 datasets.data_signature -> stale_data！
        clean_run = harness.run_job(
            TOOL_RUN_TYPE,
            {
                "tool_id": "inplace_cleaner",
                "mode": "clean",
                "dataset_id": dataset_id,
                "params": {},
                "output_root": "platform_nas",
                "ingest_mode": "none",
                "auto_ingest": False,
            },
        )
        assert clean_run.summary is not None and clean_run.summary.outcome is JobOutcome.SUCCEEDED
        assert clean_run.summary.warning_count == 0

        info_doc = json.loads(
            (harness.nav_root / "按任务" / "editable_ds" / "数据集信息.json").read_text(
                encoding="utf-8"
            )
        )
        assert info_doc["data_revision"] == 1
        assert info_doc["in_place_last_tool"]["tool_id"] == "inplace_cleaner"
        assert info_doc["in_place_last_tool"]["codebase_version"] == "v3.0"
        fmt_field = next(f for f in info_doc["fields"] if f["name"] == "数据格式")
        assert fmt_field["value_markdown"].startswith("LeRobot v3.0")

        replica_doc = json.loads(
            (
                harness.nav_root / "按格式" / "lerobot" / "2.1" / "editable_ds" / "数据集信息.json"
            ).read_text(encoding="utf-8")
        )
        assert replica_doc["data_revision"] == 1

        with session_scope(harness.engine, read_only=True) as session:
            ds_after_clean = session.get(DatasetRow, dataset_id)
            assert ds_after_clean is not None and ds_after_clean.data_signature is not None
            new_sig = ds_after_clean.data_signature
            assert new_sig != initial_sig

        assert (
            compute_freshness(
                dataset_exists=True,
                current_data_signature=new_sig,
                current_spec_version=1,
                check=fake_check,
            )
            == "stale_data"
        )
    finally:
        harness.close()


def test_multi_gpu_allocation_passes_cuda_visible_devices_and_handles_shortage(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """契约：Worker 按 gpu_count 分配多卡并透传 CUDA_VISIBLE_DEVICES=0,1；并发占卡时安全等待，本机总卡数不足时快速明确失败。"""
    from zoneinfo import ZoneInfo

    from rdp.jobs.navigation import NavigationWriter
    from rdp.jobs.resources import ResourcePool
    from rdp.jobs.schedules import ScheduleRegistry
    from rdp.jobs.scheduling import WorkerResources, WorkerScheduling
    from rdp.jobs.scheduling_types import SchedulingCatalog, SchedulingSettings, TypeCapacity
    from rdp.jobs.tool_runner import TOOL_RUN_GPU_TYPE
    from rdp.jobs.types import WaitReason

    script_body = """
import os, sys
from pathlib import Path
out_dir = Path(sys.argv[1])
out_dir.mkdir(parents=True, exist_ok=True)
(out_dir / "gpus.txt").write_text(os.environ.get("CUDA_VISIBLE_DEVICES", ""), encoding="utf-8")
print(f"seen_cuda={os.environ.get('CUDA_VISIBLE_DEVICES', '')}", flush=True)
"""
    manifest = """
schema_version = 1
id = "multi_gpu_runner"
name = "多卡透传测试工具"
version = "0.1.0"
executable = "run.py"
requires_input = false
requires_gpu = true
gpu_count = 2
default_ingest_mode = "none"

[run]
args = ["{output_dir}"]
"""
    _install_fake_tool(fake_nav.nav_root, "multi_gpu_runner", script_body, manifest)
    harness = _RunnerHarness(tmp_path, fake_nav)
    try:
        types = tuple(
            TypeCapacity(
                item.type_name,
                item.display_name,
                max(2, item.concurrency)
                if item.type_name == TOOL_RUN_GPU_TYPE
                else item.concurrency,
                item.requires_gpu,
            )
            for item in harness.registry.definitions()
        )
        settings = SchedulingSettings((0, 1), types)
        pool = ResourcePool(settings, available_gpus=(0, 1))
        catalog = SchedulingCatalog(
            settings, ScheduleRegistry((), harness.registry), ZoneInfo("UTC")
        )
        worker_resources = WorkerResources(
            WorkerScheduling(catalog, Path("/usr/bin/true"), 30),
            pool,
            NavigationWriter(),
        )

        # 1. 占用 1 张卡后，请求 2 卡返回 WaitReason.GPU（不抢占、不超分配）。
        single_adm = pool.reserve(101, TOOL_RUN_GPU_TYPE, gpu_count=1)
        assert single_adm.claim is not None and single_adm.claim.allocated_gpus == (0,)
        busy_adm = pool.reserve(102, TOOL_RUN_GPU_TYPE, gpu_count=2)
        assert busy_adm.claim is None and busy_adm.wait_reason is WaitReason.GPU
        pool.release(single_adm.claim)

        # 2. 两卡均空闲时，分配 (0, 1) 并向子进程透传 CUDA_VISIBLE_DEVICES=0,1。
        submitted = harness.service.submit_system(
            TOOL_RUN_GPU_TYPE,
            {
                "tool_id": "multi_gpu_runner",
                "params": {},
                "output_root": "platform_nas",
                "ingest_mode": "none",
                "auto_ingest": False,
                "gpu_count": 2,
            },
            now=NOW,
        )
        dual_adm = pool.reserve(submitted.job_id, TOOL_RUN_GPU_TYPE, gpu_count=2)
        assert dual_adm.claim is not None and dual_adm.claim.allocated_gpus == (0, 1)
        with session_scope(harness.engine) as session:
            record = claim_job(
                session,
                submitted.job_id,
                now=NOW,
                paths=harness.paths,
                gpu_index=dual_adm.claim.gpu_index,
            )
        deps = ExecutorDependencies(
            harness.engine,
            harness.registry,
            harness.paths,
            JobClock(lambda: NOW, time.monotonic),
            resources=worker_resources,
            storage=None,
        )
        finished = execute_job(
            ExecutionWork(record, ExecutionMode.FRESH, None, claim=dual_adm.claim),
            deps,
            ExecutionSignals(Event(), Event(), ExecutionMonitor([], None, Lock())),
        )
        assert finished is not None and finished.summary is not None
        assert finished.summary.outcome is JobOutcome.SUCCEEDED
        assert pool.claims() == ()
        log_text = "\n".join(read_log_chunk(harness.paths, finished.log_path, offset=0).lines)
        assert "领到GPU卡号：0,1" in log_text
        assert "CUDA_VISIBLE_DEVICES=0,1" in log_text
        assert "seen_cuda=0,1" in log_text

        # 3. 请求 4 卡但本机总共仅 2 卡：不永久死等，快速以明确外部错误结束。
        too_many = harness.service.submit_system(
            TOOL_RUN_GPU_TYPE,
            {
                "tool_id": "multi_gpu_runner",
                "params": {},
                "output_root": "platform_nas",
                "ingest_mode": "none",
                "auto_ingest": False,
                "gpu_count": 4,
            },
            now=NOW,
        )
        shortage_adm = pool.reserve(too_many.job_id, TOOL_RUN_GPU_TYPE, gpu_count=4)
        assert shortage_adm.claim is not None and shortage_adm.claim.allocated_gpus == ()
        with session_scope(harness.engine) as session:
            shortage_rec = claim_job(
                session,
                too_many.job_id,
                now=NOW,
                paths=harness.paths,
                gpu_index=shortage_adm.claim.gpu_index,
            )
        failed = execute_job(
            ExecutionWork(shortage_rec, ExecutionMode.FRESH, None, claim=shortage_adm.claim),
            deps,
            ExecutionSignals(Event(), Event(), ExecutionMonitor([], None, Lock())),
        )
        assert failed is not None and failed.summary is not None
        assert failed.summary.outcome is JobOutcome.FAILED
        assert pool.claims() == ()
        assert any(
            "请求 4 张 GPU，但本机仅可用 2 张" in sample.actual
            for group in failed.diagnostics
            for sample in group.samples
        )
    finally:
        harness.close()


def test_in_place_refresh_resolves_container_subpath_multilink_and_skips_ambiguous(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """回归契约：容器内多子集按精确 input_path 原位修复仅改目标子集且反查唯一 dataset_id 刷新签名；多链接按 link_name 命中目标链接；无归属或歧义路径安全跳过。"""
    import json
    from dataclasses import replace

    from rdp.infra.config import StorageConfig
    from rdp.infra.storage import (
        DeviceNumber,
        MountInspector,
        StorageAccessChecker,
        read_storage_root,
    )
    from rdp.jobs.datasets.catalog import RESCAN_TYPE
    from rdp.jobs.datasets.models import DatasetRow
    from tests.storage_sync.test_scanner import create_nav_dataset, make_lerobot_dir

    repair_script = """
import json, sys
from pathlib import Path
target = Path(sys.argv[1])
info_path = target / "meta" / "info.json"
info = json.loads(info_path.read_text(encoding="utf-8"))
info["codebase_version"] = "v3.0"
info["repaired"] = True
info_path.write_text(json.dumps(info), encoding="utf-8")
print(f"repaired={target}", flush=True)
"""
    repair_manifest = """
schema_version = 1
id = "subset_repairer"
name = "子集原位修复测试工具"
version = "0.1.0"
executable = "run.py"
default_ingest_mode = "none"

[[modes]]
id = "fix_scalar"
label = "修复标量列"
modifies_input = true
default_ingest_mode = "none"

[modes.run]
args = ["{input_path}"]
"""
    _install_fake_tool(fake_nav.nav_root, "subset_repairer", repair_script, repair_manifest)

    harness = _RunnerHarness(tmp_path, fake_nav)
    try:
        roots = harness.rescan.roots
        devices = {
            root.uuid: DeviceNumber(8, idx + 1)
            for idx, root in enumerate(roots)
            if root.uuid is not None
        }
        mount_lines = [
            f"{idx + 1} 0 0:{idx + 20} / {root.path} rw - nfs4 {root.nfs_export} rw"
            if root.nfs_export is not None
            else f"{idx + 1} 0 8:{idx + 1} / {root.path} rw - ext4 /dev/fake rw"
            for idx, root in enumerate(roots)
        ]
        checker = StorageAccessChecker(
            MountInspector(roots, lambda: "\n".join(mount_lines), devices.get, lambda: NOW),
            StorageConfig(access_timeout_s=1),
            read_storage_root,
        )
        harness.rescan = replace(harness.rescan, storage=checker)
        harness.nav_write = build_nav_write_dependencies(harness.rescan, harness.paths)
        harness.registry = production_registry(harness.rescan, harness.nav_write)
        harness.service = JobService(harness.engine, harness.registry)

        # 1. 多链接数据集（两个子集分别作为独立导航链接）。
        multi_a = make_lerobot_dir(
            harness.writable_root / "multi_ds" / "sub_a", codebase_version="v2.1"
        )
        multi_b = make_lerobot_dir(
            harness.writable_root / "multi_ds" / "sub_b", codebase_version="v2.1"
        )
        create_nav_dataset(
            harness.nav_root,
            dataset_id="dataset-multi-1",
            name="multi_link_ds",
            links={"主任务A": multi_a, "故障子集B": multi_b},
            format_entry_rel="按格式/lerobot/2.1/multi_link_ds",
        )

        # 2. 容器单链接数据集（容器目录内含 sub_1 / sub_2 两个子集）。
        container_dir = harness.writable_root / "container_ds"
        cont_sub1 = make_lerobot_dir(container_dir / "sub_1", codebase_version="v2.1")
        cont_sub2 = make_lerobot_dir(container_dir / "sub_2", codebase_version="v2.1")
        create_nav_dataset(
            harness.nav_root,
            dataset_id="dataset-container-1",
            name="container_box",
            links={"整库数据": container_dir},
            format_entry_rel="按格式/lerobot/2.1/container_box",
        )

        # 3. 两个不同数据集同时引用同一物理目录，构造歧义归属场景。
        shared_dir = make_lerobot_dir(harness.writable_root / "shared_box", codebase_version="v2.1")
        create_nav_dataset(
            harness.nav_root,
            dataset_id="dataset-ambig-1",
            name="ambig_one",
            links={"共享数据": shared_dir},
            format_entry_rel="按格式/lerobot/2.1/ambig_one",
        )
        create_nav_dataset(
            harness.nav_root,
            dataset_id="dataset-ambig-2",
            name="ambig_two",
            links={"共享数据": shared_dir},
            format_entry_rel="按格式/lerobot/2.1/ambig_two",
        )

        # 4. 未入库的独立目录。
        orphan_dir = make_lerobot_dir(
            harness.writable_root / "orphan_unregistered", codebase_version="v2.1"
        )

        # 先执行全量重扫入索引，获取初始 data_signature。
        rescan_job = harness.run_job(RESCAN_TYPE, {"dataset_id": None})
        assert rescan_job.summary is not None
        assert rescan_job.summary.outcome in (
            JobOutcome.SUCCEEDED,
            JobOutcome.SUCCEEDED_WITH_WARNINGS,
        )

        with session_scope(harness.engine, read_only=True) as session:
            sig_multi_0 = session.get(DatasetRow, "dataset-multi-1")
            sig_cont_0 = session.get(DatasetRow, "dataset-container-1")
            sig_ambig1_0 = session.get(DatasetRow, "dataset-ambig-1")
            sig_ambig2_0 = session.get(DatasetRow, "dataset-ambig-2")
            assert sig_multi_0 is not None and sig_multi_0.data_signature is not None
            assert sig_cont_0 is not None and sig_cont_0.data_signature is not None
            assert sig_ambig1_0 is not None and sig_ambig1_0.data_signature is not None
            assert sig_ambig2_0 is not None and sig_ambig2_0.data_signature is not None
            initial_sigs = {
                "multi": sig_multi_0.data_signature,
                "cont": sig_cont_0.data_signature,
                "ambig1": sig_ambig1_0.data_signature,
                "ambig2": sig_ambig2_0.data_signature,
            }

        # 场景 A：多链接数据集指定 dataset_id + link_name="故障子集B" -> 仅修 multi_b，不误伤 multi_a，且刷新签名。
        run_multi = harness.run_job(
            TOOL_RUN_TYPE,
            {
                "tool_id": "subset_repairer",
                "mode": "fix_scalar",
                "dataset_id": "dataset-multi-1",
                "link_name": "故障子集B",
                "params": {},
                "output_root": "platform_nas",
                "ingest_mode": "none",
                "auto_ingest": False,
            },
        )
        assert run_multi.summary is not None and run_multi.summary.outcome is JobOutcome.SUCCEEDED
        assert (
            json.loads((multi_b / "meta" / "info.json").read_text(encoding="utf-8")).get("repaired")
            is True
        )
        assert (
            json.loads((multi_a / "meta" / "info.json").read_text(encoding="utf-8")).get("repaired")
            is None
        )
        with session_scope(harness.engine, read_only=True) as session:
            row_multi = session.get(DatasetRow, "dataset-multi-1")
            assert row_multi is not None and row_multi.data_signature != initial_sigs["multi"]

        # 场景 B：容器内子路径按精确 input_path（不传 dataset_id）修复 sub_2 -> 仅修 sub_2 不误伤 sub_1，
        # 且反查唯一归属 dataset-container-1，推进 data_revision 并刷新 data_signature！
        run_cont = harness.run_job(
            TOOL_RUN_TYPE,
            {
                "tool_id": "subset_repairer",
                "mode": "fix_scalar",
                "input_path": f"{cont_sub2}/",
                "params": {},
                "output_root": "platform_nas",
                "ingest_mode": "none",
                "auto_ingest": False,
            },
        )
        assert run_cont.summary is not None and run_cont.summary.outcome is JobOutcome.SUCCEEDED
        assert run_cont.summary.warning_count == 0
        assert (
            json.loads((cont_sub2 / "meta" / "info.json").read_text(encoding="utf-8")).get(
                "repaired"
            )
            is True
        )
        assert (
            json.loads((cont_sub1 / "meta" / "info.json").read_text(encoding="utf-8")).get(
                "repaired"
            )
            is None
        )
        cont_info = json.loads(
            (harness.nav_root / "按任务" / "container_box" / "数据集信息.json").read_text(
                encoding="utf-8"
            )
        )
        assert cont_info["data_revision"] == 1
        with session_scope(harness.engine, read_only=True) as session:
            row_cont = session.get(DatasetRow, "dataset-container-1")
            assert row_cont is not None and row_cont.data_signature != initial_sigs["cont"]

        # 场景 C：两个数据集同时指向 shared_dir（歧义）-> 安全跳过刷新，不误刷任一数据集。
        run_ambig = harness.run_job(
            TOOL_RUN_TYPE,
            {
                "tool_id": "subset_repairer",
                "mode": "fix_scalar",
                "input_path": str(shared_dir),
                "params": {},
                "output_root": "platform_nas",
                "ingest_mode": "none",
                "auto_ingest": False,
            },
        )
        assert run_ambig.summary is not None and run_ambig.summary.outcome is JobOutcome.SUCCEEDED
        for name in ("ambig_one", "ambig_two"):
            info_doc = json.loads(
                (harness.nav_root / "按任务" / name / "数据集信息.json").read_text(encoding="utf-8")
            )
            assert "data_revision" not in info_doc
        with session_scope(harness.engine, read_only=True) as session:
            row_a1 = session.get(DatasetRow, "dataset-ambig-1")
            row_a2 = session.get(DatasetRow, "dataset-ambig-2")
            assert row_a1 is not None and row_a1.data_signature == initial_sigs["ambig1"]
            assert row_a2 is not None and row_a2.data_signature == initial_sigs["ambig2"]

        # 场景 D：未入库的孤立目录 -> 找不到归属，安全跳过不报错。
        run_orphan = harness.run_job(
            TOOL_RUN_TYPE,
            {
                "tool_id": "subset_repairer",
                "mode": "fix_scalar",
                "input_path": str(orphan_dir),
                "params": {},
                "output_root": "platform_nas",
                "ingest_mode": "none",
                "auto_ingest": False,
            },
        )
        assert run_orphan.summary is not None and run_orphan.summary.outcome is JobOutcome.SUCCEEDED
        assert run_orphan.summary.warning_count == 0
    finally:
        harness.close()


def test_readonly_no_output_tool_runs_on_local_scratch_without_output_root(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """契约：uses_output_dir=False 且 ingest_mode=none 的只读工具省略 output_root 时复用本机 tool_scratch 执行并自动清理。"""
    script_body = """
import os, sys
from pathlib import Path
print(f"checked={sys.argv[1]}", flush=True)
scratch = Path(os.environ["RDP_SCRATCH_DIR"])
assert scratch.is_dir()
"""
    manifest = """
schema_version = 1
id = "scratch_checker"
name = "无输出只读检查器"
version = "0.1.0"
executable = "run.py"
requires_input = false
default_ingest_mode = "none"

[run]
args = ["ok-no-root"]
"""
    _install_fake_tool(fake_nav.nav_root, "scratch_checker", script_body, manifest)
    harness = _RunnerHarness(tmp_path, fake_nav)
    try:
        finished = harness.run_job(
            TOOL_RUN_TYPE,
            {
                "tool_id": "scratch_checker",
                "params": {},
                "output_root": None,
                "ingest_mode": "none",
                "auto_ingest": False,
            },
        )
        assert finished.summary is not None
        assert finished.summary.outcome is JobOutcome.SUCCEEDED
        assert finished.summary.warning_count == 0
        state = read_run_state(harness.paths, finished.job_id)
        assert state is not None
        assert state.output_root is None
        assert state.staging_cleaned is True
        assert not (harness.paths.tool_scratch / state.run_dir_id).exists()
        log_text = "\n".join(read_log_chunk(harness.paths, finished.log_path, offset=0).lines)
        assert "checked=ok-no-root" in log_text
    finally:
        harness.close()

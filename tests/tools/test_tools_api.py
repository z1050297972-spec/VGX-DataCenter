"""极简工具 HTTP 接口与流式日志分片接口契约测试（ADR 0013）。"""

import stat
from pathlib import Path
from typing import Any, cast

from httpx import Client, Response
from sqlalchemy import Engine

from rdp.accounts.security import PasswordCodec
from rdp.accounts.service import AccountService
from rdp.accounts.types import Credentials, NewAccount, Role
from rdp.api import create_app
from rdp.api.jobs import configure_jobs
from rdp.api.tools import configure_tools
from rdp.audit.types import OPS_AUDIT_CONTEXT
from rdp.infra.config import PlatformConfig
from rdp.infra.db.connection import create_database_engine, session_scope
from rdp.infra.db.migration import migrate
from rdp.infra.state import StatePaths, initialize_state, state_paths
from rdp.jobs.registry import production_registry
from rdp.jobs.tool_runner import (
    TOOL_CLEANUP_TYPE,
    TOOL_INGEST_TYPE,
    TOOL_PREFLIGHT_TYPE,
    TOOL_RUN_GPU_TYPE,
    TOOL_RUN_TYPE,
    StagedItem,
    ToolRunState,
    ToolTrace,
    write_run_state,
)
from rdp.jobs.types import JobState
from tests.accounts.account_api_support import Clock
from tests.accounts.accounts_support import EXAMPLE_SECRET, NOW
from tests.jobs.jobs_storage_support import job_row
from tests.jobs.scheduling.jobs_scheduling_support import catalog_fixture
from tests.support.http_client import TestClient


def _build_client(tmp_path: Path, nav_root: Path) -> tuple[Client, StatePaths, Engine]:
    """创建已装配工具接口与作业服务的临时 ASGI 客户端。"""
    from argon2 import PasswordHasher

    registry = production_registry()
    paths = state_paths(
        PlatformConfig(state_dir=tmp_path / "state", nav_root=nav_root),
        tuple(item.display_name for item in registry.definitions()),
    )
    initialize_state(paths)
    migrate(paths, now=NOW)
    engine = create_database_engine(paths.database)
    service = AccountService(
        engine, PasswordCodec(PasswordHasher(time_cost=1, memory_cost=1024, parallelism=1))
    )
    service.create_first_admin(
        NewAccount(Credentials("admin", EXAMPLE_SECRET), "管理员", Role.ADMINISTRATOR),
        now=NOW,
        audit=OPS_AUDIT_CONTEXT,
    )
    app = create_app(None, database=engine, clock=Clock())
    app.state.account_service = service
    configure_jobs(app, paths, registry, scheduling=catalog_fixture(registry))
    configure_tools(app, nav_root=nav_root)
    client = TestClient(app, raise_server_exceptions=False, headers={"Origin": "http://testserver"})
    return cast(Client, client), paths, engine


def _login(client: Client) -> None:
    """用默认管理员账号登录测试客户端。"""
    resp = client.post(
        "/api/auth/login",
        json={"login_name": "admin", "password": EXAMPLE_SECRET.get_secret_value()},
    )
    assert resp.status_code == 200


def _body(resp: Response) -> dict[str, Any]:
    """把测试 HTTP 响应体收敛为 JSON 对象字典，便于严格类型检查。"""
    return cast(dict[str, Any], resp.json())


def _write_tool(nav_root: Path, tool_id: str, *, gpu: bool = False) -> None:
    """在假工具库下写入可执行脚本和 rdp-tool.toml。"""
    tool_dir = nav_root / "工具" / tool_id
    tool_dir.mkdir(parents=True, exist_ok=True)
    exe = tool_dir / "run.sh"
    exe.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    (tool_dir / "rdp-tool.toml").write_text(
        f"""
schema_version = 1
id = "{tool_id}"
name = "测试工具 {tool_id}"
version = "0.5.0"
executable = "run.sh"
requires_gpu = {"true" if gpu else "false"}
target_datasets = ["demo_dataset_{tool_id}"]

[preflight]
args = ["check", "{{input_path}}"]

[run]
args = ["run", "{{input_path}}", "{{output_dir}}"]

[[params]]
key = "mode"
label = "模式"
kind = "select"
default = "fast"
options = ["fast", "full"]
required = true
""",
        encoding="utf-8",
    )


def _seed_completed_run(engine: Engine, paths: StatePaths, nav_root: Path, run_id: int) -> str:
    """将测试工具作业置为已结束并写入轻量运行状态，返回预期命令行文本。"""
    from rdp.jobs.models import JobRow

    exe = str(nav_root / "工具" / "cpu_tool" / "run.sh")
    cmd_line = f"{exe} run"
    with session_scope(engine) as session:
        row = session.get(JobRow, run_id)
        assert row is not None
        row.state = JobState.COMPLETED.value
        row.started_at = NOW
        row.ended_at = NOW
        row.outcome = "succeeded"
        row.total_items = 0
        row.elapsed_s = 1.0
        row.tool_exit_code = 0
        row.log_path = f"logs/运行工具/2026-11-26_000000_{run_id}.log"
        row.summary = {
            "state": "completed",
            "outcome": "succeeded",
            "progress": None,
            "total_items": 0,
            "failed_items": 0,
            "warning_count": 0,
            "aborted": False,
            "elapsed_s": 1.0,
            "artifacts": [],
            "tool_exit_code": 0,
        }
    write_run_state(
        paths,
        ToolRunState(
            job_id=run_id,
            run_dir_id=str(run_id),
            tool=ToolTrace(
                tool_id="cpu_tool", name="测试工具 cpu_tool", version="0.5.0", executable=exe
            ),
            argv=(exe, "run"),
            command_line=cmd_line,
            input_path=str(paths.root / "sample"),
            output_root="nas",
            target_dir="out",
            output_format="lerobot",
            output_layout="single",
            staging_dir=str(paths.root / "staging" / "1"),
            scratch_dir=str(paths.tool_scratch / str(run_id)),
            items=(StagedItem(relative_name=".", suggested_name="sample_out"),),
            updated_at="2026-11-26T00:00:00Z",
        ),
    )
    return cmd_line


def test_tools_api_dynamic_scan_submit_and_run_controls(tmp_path: Path) -> None:
    """验证契约：动态扫描无需重启、按 GPU 自动选队列、以及 resume/ingest/cleanup 完整接口。"""
    nav_root = tmp_path / "nav"
    nav_root.mkdir()
    sample_input = str(tmp_path / "sample")
    client, paths, engine = _build_client(tmp_path, nav_root)
    try:
        with client:
            _login(client)
            assert _body(client.get("/api/tools"))["items"] == []
            _write_tool(nav_root, "cpu_tool", gpu=False)
            _write_tool(nav_root, "gpu_tool", gpu=True)
            listed = cast(list[dict[str, Any]], _body(client.get("/api/tools"))["items"])
            assert [item["tool_id"] for item in listed] == ["cpu_tool", "gpu_tool"]
            assert listed[0]["target_datasets"] == ["demo_dataset_cpu_tool"]
            assert listed[1]["target_datasets"] == ["demo_dataset_gpu_tool"]

            pre = client.post(
                "/api/tools/cpu_tool/preflight",
                json={"input_path": sample_input, "params": {"mode": "fast"}},
            )
            assert pre.status_code == 201 and _body(pre)["type_name"] == TOOL_PREFLIGHT_TYPE

            run_cpu = client.post(
                "/api/tools/cpu_tool/run",
                json={
                    "input_path": sample_input,
                    "params": {"mode": "full"},
                    "output_root": "nas",
                    "target_dir": "out",
                    "auto_ingest": True,
                },
            )
            assert run_cpu.status_code == 201 and _body(run_cpu)["type_name"] == TOOL_RUN_TYPE

            run_gpu = client.post(
                "/api/tools/gpu_tool/run",
                json={
                    "input_path": sample_input,
                    "params": {},
                    "output_root": "nas",
                    "target_dir": "out",
                    "auto_ingest": False,
                },
            )
            assert run_gpu.status_code == 201 and _body(run_gpu)["type_name"] == TOOL_RUN_GPU_TYPE

            bad_param = client.post(
                "/api/tools/cpu_tool/run",
                json={
                    "input_path": sample_input,
                    "params": {"bogus": "1"},
                    "output_root": "nas",
                },
            )
            assert bad_param.status_code == 422
            assert (
                client.post(
                    "/api/tools/no_such_tool/preflight",
                    json={"input_path": sample_input, "params": {}},
                ).status_code
                == 404
            )

            run_id = int(_body(run_cpu)["job_id"])
            expected_cmd = _seed_completed_run(engine, paths, nav_root, run_id)
            detail = client.get(f"/api/tools/runs/{run_id}")
            assert (
                detail.status_code == 200 and _body(detail)["state"]["command_line"] == expected_cmd
            )

            resumed = client.post(f"/api/tools/runs/{run_id}/resume")
            assert (
                resumed.status_code == 201
                and _body(resumed)["parameters"]["resume_from_job_id"] == run_id
            )

            ingested = client.post(
                f"/api/tools/runs/{run_id}/ingest",
                json={"items": [{"relative_name": ".", "dataset_name": "renamed_ds"}]},
            )
            assert ingested.status_code == 201 and _body(ingested)["type_name"] == TOOL_INGEST_TYPE

            cleaned = client.post(f"/api/tools/runs/{run_id}/cleanup")
            assert cleaned.status_code == 201 and _body(cleaned)["type_name"] == TOOL_CLEANUP_TYPE
    finally:
        engine.dispose()


def test_tools_api_multimode_queue_and_ingest_defaults(tmp_path: Path) -> None:
    """验证契约：多模式工具按所选模式自动路由 CPU/GPU 队列并应用默认登记方式，未知模式返 422。"""
    nav_root = tmp_path / "nav"
    nav_root.mkdir()
    sample_input = str(tmp_path / "sample")
    multi_dir = nav_root / "工具" / "multi_mode"
    multi_dir.mkdir(parents=True, exist_ok=True)
    exe = multi_dir / "cli.sh"
    exe.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    (multi_dir / "rdp-tool.toml").write_text(
        """
schema_version = 1
id = "multi_mode"
name = "多模式测试"
executable = "cli.sh"

[[modes]]
id = "convert"
label = "转换"
requires_gpu = true
default_ingest_mode = "new_dataset"

[modes.run]
args = ["convert", "{input_path}", "{output_dir}"]

[[modes]]
id = "verify"
label = "只读校验"
requires_gpu = false
default_ingest_mode = "none"

[modes.run]
args = ["verify", "{input_path}"]
""",
        encoding="utf-8",
    )
    client, _paths, engine = _build_client(tmp_path, nav_root)
    try:
        with client:
            _login(client)
            listed = cast(list[dict[str, Any]], _body(client.get("/api/tools"))["items"])
            assert len(listed) == 1
            assert [m["id"] for m in listed[0]["modes"]] == ["convert", "verify"]

            verify_job = client.post(
                "/api/tools/multi_mode/run",
                json={"mode": "verify", "input_path": sample_input, "output_root": "nas"},
            )
            assert verify_job.status_code == 201
            assert _body(verify_job)["type_name"] == TOOL_RUN_TYPE
            assert _body(verify_job)["parameters"]["ingest_mode"] == "none"

            convert_job = client.post(
                "/api/tools/multi_mode/run",
                json={"mode": "convert", "input_path": sample_input, "output_root": "nas"},
            )
            assert convert_job.status_code == 201
            assert _body(convert_job)["type_name"] == TOOL_RUN_GPU_TYPE
            assert _body(convert_job)["parameters"]["ingest_mode"] == "new_dataset"

            bad_mode = client.post(
                "/api/tools/multi_mode/run",
                json={"mode": "unknown_mode", "input_path": sample_input, "output_root": "nas"},
            )
            assert bad_mode.status_code == 422
    finally:
        engine.dispose()


def test_job_log_chunk_streams_incrementally(tmp_path: Path) -> None:
    """验证契约：GET /api/jobs/{id}/log-chunk 按字节偏移增量返回工具完整 stdout/stderr 输出。"""
    nav_root = tmp_path / "nav"
    nav_root.mkdir()
    client, paths, engine = _build_client(tmp_path, nav_root)
    try:
        log_rel = "logs/运行工具/2026-11-26_000000_000.log"
        log_file = paths.root / log_rel
        log_file.parent.mkdir(parents=True, exist_ok=True)
        log_file.write_text(
            "2026-11-26T00:00:00Z stdout demo│first line\n"
            "2026-11-26T00:00:01Z stderr demo│warning line\n",
            encoding="utf-8",
        )
        with session_scope(engine) as session:
            row = job_row(JobState.RUNNING, job_id=77)
            row.type_name = TOOL_RUN_TYPE
            row.display_name = "运行工具"
            row.log_path = log_rel
            session.add(row)
        with client:
            _login(client)
            first = client.get("/api/jobs/77/log-chunk", params={"offset": 0})
            assert first.status_code == 200
            chunk = cast(dict[str, Any], _body(first)["chunk"])
            assert chunk["status"] == "available"
            assert len(chunk["lines"]) == 2
            assert any("stderr demo│warning line" in line for line in chunk["lines"])

            # 追加新行后携带 next_offset 只收到新增部分。
            with log_file.open("a", encoding="utf-8") as stream:
                stream.write("2026-11-26T00:00:02Z stdout demo│second line\n")
            second = client.get("/api/jobs/77/log-chunk", params={"offset": chunk["next_offset"]})
            assert second.status_code == 200
            chunk2 = cast(dict[str, Any], _body(second)["chunk"])
            assert chunk2["lines"] == ["2026-11-26T00:00:02Z stdout demo│second line"]
            assert chunk2["has_more"] is False
    finally:
        engine.dispose()


def test_tools_api_exposes_c1_category_and_gpu_count(tmp_path: Path) -> None:
    """契约（Contract C1）：GET /api/tools 返回 category 与各模式解析后的 gpu_count，提交运行透传 gpu_count。"""
    nav_root = tmp_path / "nav"
    nav_root.mkdir()
    tool_dir = nav_root / "工具" / "dual_gpu_conv"
    tool_dir.mkdir(parents=True, exist_ok=True)
    exe = tool_dir / "run.sh"
    exe.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    (tool_dir / "rdp-tool.toml").write_text(
        """
schema_version = 1
id = "dual_gpu_conv"
name = "双卡格式转换"
executable = "run.sh"
category = "format_convert"
requires_gpu = true
gpu_count = 2

[[modes]]
id = "fast"
label = "双卡快转"

[modes.run]
args = ["fast", "{input_path}", "{output_dir}"]

[[modes]]
id = "single"
label = "单卡模式"
gpu_count = 1

[modes.run]
args = ["single", "{input_path}", "{output_dir}"]

[[modes]]
id = "inspect"
label = "只读检查"
requires_gpu = false
default_ingest_mode = "none"

[modes.run]
args = ["inspect", "{input_path}"]
""",
        encoding="utf-8",
    )
    client, _paths, engine = _build_client(tmp_path, nav_root)
    try:
        with client:
            _login(client)
            listed = cast(list[dict[str, Any]], _body(client.get("/api/tools"))["items"])
            assert len(listed) == 1
            item = listed[0]
            assert item["category"] == "format_convert"
            assert item["gpu_count"] == 2
            modes_by_id = {m["id"]: m for m in item["modes"]}
            assert modes_by_id["fast"]["gpu_count"] == 2
            assert modes_by_id["single"]["gpu_count"] == 1
            assert modes_by_id["inspect"]["gpu_count"] is None

            sample_input = str(tmp_path / "sample")
            fast_resp = client.post(
                "/api/tools/dual_gpu_conv/run",
                json={"mode": "fast", "input_path": sample_input, "output_root": "nas"},
            )
            assert fast_resp.status_code == 201
            assert _body(fast_resp)["type_name"] == TOOL_RUN_GPU_TYPE
            assert _body(fast_resp)["parameters"]["gpu_count"] == 2

            inspect_resp = client.post(
                "/api/tools/dual_gpu_conv/run",
                json={"mode": "inspect", "input_path": sample_input, "output_root": "nas"},
            )
            assert inspect_resp.status_code == 201
            assert _body(inspect_resp)["type_name"] == TOOL_RUN_TYPE
            assert _body(inspect_resp)["parameters"]["gpu_count"] is None

            # 无输出只读模式允许完全省略 output_root（复用本机 tool_scratch）；需要输出目录的模式省略则 422 拒绝。
            inspect_no_root = client.post(
                "/api/tools/dual_gpu_conv/run",
                json={"mode": "inspect", "input_path": sample_input},
            )
            assert inspect_no_root.status_code == 201
            assert _body(inspect_no_root)["parameters"]["output_root"] is None

            fast_missing_root = client.post(
                "/api/tools/dual_gpu_conv/run",
                json={"mode": "fast", "input_path": sample_input},
            )
            assert fast_missing_root.status_code == 422
    finally:
        engine.dispose()

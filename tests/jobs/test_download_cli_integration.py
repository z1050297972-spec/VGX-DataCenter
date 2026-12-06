"""方案 A 独立终端下载 CLI（rdp-dl）平台集成契约测试。

覆盖：
1. HF 凭据读写（0600 权限校验）与 `/api/downloads/token` 管理员接口；
2. 无本地输入工具清单（`requires_input = false`、`default_target_dir`、`allow_network = true`）与真实示例 `docs/tools/examples/rdp-dl.toml` 校验；
3. `/api/tools/{tool_id}/preflight` 与 `/run` 的无输入/有输入双模式校验；
4. Worker 执行无输入联网工具时注入 `HF_TOKEN`（绝不写入命令快照或日志）并读取 `.download_receipt.json` 自动标记 `开源下载`、`下载数据` 链接与 `下载` 血缘（同时兼容 LeRobot 与非 LeRobot 仓库）；
5. F1 存储同步扫描自动将携带 `.download_receipt.json` 的终端下载目录识别为 `default_data_origin = "开源下载"`。
"""

import json
import stat
import sys
import time
from pathlib import Path
from threading import Event, Lock
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient
from httpx import Client, Response
from sqlalchemy import select

from rdp.accounts.security import PasswordCodec
from rdp.accounts.service import AccountService
from rdp.accounts.types import Credentials, NewAccount, Role
from rdp.api import create_app
from rdp.api.jobs import configure_jobs
from rdp.api.tools import configure_tools
from rdp.audit.types import OPS_AUDIT_CONTEXT
from rdp.infra.config import PlatformConfig, StorageRootConfig
from rdp.infra.db.connection import create_database_engine, session_scope
from rdp.infra.db.migration import migrate
from rdp.infra.diagnostics import ExternalError, InputError
from rdp.infra.hf_token import CREDENTIAL_FILENAME, read_hf_token
from rdp.infra.state import StatePaths, initialize_state, state_paths
from rdp.jobs._download_receipt import (
    DOWNLOAD_RECEIPT_FILENAME,
    derive_repo_dataset_name,
    read_download_receipt,
)
from rdp.jobs.datasets.rescan import RescanDependencies
from rdp.jobs.execution import ExecutionWork, ExecutorDependencies, execute_job
from rdp.jobs.models import JobRow
from rdp.jobs.navwrite.provenance import read_provenance
from rdp.jobs.navwrite.wiring import build_nav_write_dependencies
from rdp.jobs.outcome import JobOutcome
from rdp.jobs.progress import ExecutionMonitor, ExecutionSignals
from rdp.jobs.records import claim_job
from rdp.jobs.registry import JobRegistry, production_registry
from rdp.jobs.service import JobService
from rdp.jobs.storage_sync.models import StorageSyncScanParams
from rdp.jobs.storage_sync.scanner import scan_storage_roots
from rdp.jobs.tool_runner import (
    TOOL_INGEST_TYPE,
    TOOL_RUN_TYPE,
    discover_tools,
    read_run_state,
)
from rdp.jobs.tool_runner.manifest import ToolManifest
from rdp.jobs.types import ExecutionMode, JobClock, JobRecord, JobState
from rdp.storage_access import (
    StoragePermission,
    StorageRootRow,
    StorageUsageKind,
)
from tests._paths import REPO_ROOT
from tests.accounts.account_api_support import Clock, add_actor
from tests.accounts.accounts_support import EXAMPLE_SECRET
from tests.jobs.jobs_api_support import job_api_case
from tests.jobs.jobs_storage_support import NOW
from tests.jobs.scheduling.jobs_scheduling_support import (
    catalog_fixture,
    claim_fixture,
    resources_fixture,
)
from tests.support.nav_manifest import FakeNavigation


def _install_fake_rdp_dl(nav_root: Path, *, write_lerobot_meta: bool = True) -> Path:
    """在临时导航工具目录安装一个零外网的模拟 rdp-dl 可执行脚本和清单。"""
    tool_dir = nav_root / "工具" / "rdp-dl"
    bin_dir = tool_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "rdp-dl"
    script.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "if args and args[0] == 'inspect':\n"
        "    print('inspect ok:', args[1])\n"
        "    raise SystemExit(0)\n"
        "if args and args[0] == 'verify':\n"
        "    print('verify ok:', args[1])\n"
        "    raise SystemExit(0)\n"
        "out_idx = args.index('-o') + 1\n"
        "out_dir = Path(args[out_idx])\n"
        "out_dir.mkdir(parents=True, exist_ok=True)\n"
        "repo = args[1]\n"
        "token_present = 'yes' if os.environ.get('HF_TOKEN') == 'hf_secret_unit_token' else 'no'\n"
        "(out_dir / 'token_probe.txt').write_text(token_present, encoding='utf-8')\n"
        f"write_meta = {write_lerobot_meta!r}\n"
        "lerobot_block = None\n"
        "if write_meta:\n"
        "    (out_dir / 'meta').mkdir(parents=True, exist_ok=True)\n"
        "    (out_dir / 'meta' / 'info.json').write_text(\n"
        "        json.dumps({\n"
        "            'codebase_version': 'v3.0',\n"
        "            'robot_type': 'so101_follower',\n"
        "            'total_episodes': 12,\n"
        "            'total_frames': 1200,\n"
        "            'fps': 30,\n"
        "            'features': {\n"
        "                'observation.state': {'shape': [6]},\n"
        "                'action': {'shape': [6]},\n"
        "                'observation.images.top': {'dtype': 'video', 'shape': [480, 640, 3]},\n"
        "            },\n"
        "        }),\n"
        "        encoding='utf-8',\n"
        "    )\n"
        "    lerobot_block = {'codebase_version': 'v3.0', 'robot_type': 'so101_follower'}\n"
        "else:\n"
        "    (out_dir / 'README.md').write_text('# raw archive\\n', encoding='utf-8')\n"
        "receipt = {\n"
        "    'schema_version': 1,\n"
        "    'tool': 'rdp-dl',\n"
        "    'tool_version': '0.1.0',\n"
        "    'repo_type': 'dataset',\n"
        "    'repo_id': repo,\n"
        "    'revision': 'main',\n"
        "    'commit': 'abcdef1234567890abcdef1234567890abcdef12',\n"
        "    'endpoint': 'https://hf-mirror.com',\n"
        "    'source_url': f'https://hf-mirror.com/datasets/{repo}/tree/abcdef1234567890abcdef1234567890abcdef12',\n"
        "    'filters': {'subdirs': [], 'strip_subdir': False, 'include': [], 'exclude': [], 'exclude_video': False, 'exclude_cameras': []},\n"
        "    'file_count': 3,\n"
        "    'total_bytes': 4096,\n"
        "    'started_at': '2026-12-05T10:00:00Z',\n"
        "    'finished_at': '2026-12-05T10:01:00Z',\n"
        "    'lerobot': lerobot_block,\n"
        "}\n"
        "(out_dir / '.download_receipt.json').write_text(json.dumps(receipt), encoding='utf-8')\n"
        "print(f'[done] downloaded {repo} token_env={token_present}', flush=True)\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    manifests_dir = nav_root / "工具" / "_manifests"
    manifests_dir.mkdir(parents=True, exist_ok=True)
    example_toml = (REPO_ROOT / "docs" / "tools" / "examples" / "rdp-dl.toml").read_text(
        encoding="utf-8"
    )
    (manifests_dir / "rdp-dl.toml").write_text(example_toml, encoding="utf-8")
    return script


def test_example_rdp_dl_manifest_validates_cleanly() -> None:
    """契约：仓库内置的 docs/tools/examples/rdp-dl.toml 清单必须通过严格 Schema 校验。"""
    import tomllib

    raw = (REPO_ROOT / "docs" / "tools" / "examples" / "rdp-dl.toml").read_bytes()
    manifest = ToolManifest.model_validate(tomllib.loads(raw.decode("utf-8")))
    assert manifest.id == "rdp-dl"
    assert manifest.allow_network is True
    assert manifest.requires_input is False
    assert manifest.default_target_dir == "开源下载"
    assert [mode.id for mode in manifest.modes] == ["download", "inspect", "verify"]
    assert manifest.modes[0].requires_input is False
    assert manifest.modes[2].requires_input is True


def test_hf_token_file_and_admin_api(tmp_path: Path) -> None:
    """契约：管理员可设置/查看存在性/清除 HF 令牌（0600），普通成员 403 且不回显密钥。"""
    assert read_hf_token(tmp_path) is None
    bad_perm = tmp_path / CREDENTIAL_FILENAME
    bad_perm.write_text("hf_test_abc", encoding="utf-8")
    bad_perm.chmod(0o644)
    with pytest.raises(ExternalError):
        read_hf_token(tmp_path)
    bad_perm.chmod(0o600)
    assert read_hf_token(tmp_path) == "hf_test_abc"
    bad_perm.write_text("bad token with space", encoding="utf-8")
    with pytest.raises(InputError):
        read_hf_token(tmp_path)

    with job_api_case(tmp_path / "api") as case:
        assert case.login().status_code == 200
        assert case.client.get("/api/downloads/token").json() == {"configured": False}
        put = case.client.put("/api/downloads/token", json={"token": "hf_live_secret_123"})
        assert put.status_code == 200 and put.json() == {"configured": True}
        assert "hf_live_secret_123" not in put.text
        assert read_hf_token(case.app.state.job_paths.root) == "hf_live_secret_123"
        deleted = case.client.delete("/api/downloads/token")
        assert deleted.status_code == 200 and deleted.json() == {"configured": False}
        assert read_hf_token(case.app.state.job_paths.root) is None

        member = add_actor(case)
        headers = {"Cookie": "rdp_session=" + member.token.get_secret_value()}
        assert case.client.get("/api/downloads/token", headers=headers).status_code == 403
        assert (
            case.client.put(
                "/api/downloads/token", headers=headers, json={"token": "hf_member"}
            ).status_code
            == 403
        )


def test_tools_api_validates_requires_input_for_rdp_dl(tmp_path: Path) -> None:
    """契约：无输入模式允许不传 dataset_id/input_path 并拒绝多余输入；verify 模式强制要求输入。"""
    from argon2 import PasswordHasher

    nav_root = tmp_path / "nav"
    _install_fake_rdp_dl(nav_root)
    registry = production_registry()
    paths = state_paths(
        PlatformConfig(state_dir=tmp_path / "state", nav_root=nav_root),
        tuple(item.display_name for item in registry.definitions()),
    )
    initialize_state(paths)
    migrate(paths, now=NOW)
    engine = create_database_engine(paths.database)
    try:
        account_service = AccountService(
            engine, PasswordCodec(PasswordHasher(time_cost=1, memory_cost=1024, parallelism=1))
        )
        account_service.create_first_admin(
            NewAccount(Credentials("admin", EXAMPLE_SECRET), "管理员", Role.ADMINISTRATOR),
            now=NOW,
            audit=OPS_AUDIT_CONTEXT,
        )
        app = create_app(None, database=engine, clock=Clock())
        app.state.account_service = account_service
        configure_jobs(app, paths, registry, scheduling=catalog_fixture(registry))
        configure_tools(app, nav_root=nav_root)
        client = cast(
            Client,
            TestClient(app, raise_server_exceptions=False, headers={"Origin": "http://testserver"}),
        )
        login_resp: Response = client.post(
            "/api/auth/login",
            json={"login_name": "admin", "password": EXAMPLE_SECRET.get_secret_value()},
        )
        assert login_resp.status_code == 200
        tools_body = cast(dict[str, Any], client.get("/api/tools").json())
        items = cast(list[dict[str, Any]], tools_body["items"])
        rdp_dl = next(item for item in items if item["tool_id"] == "rdp-dl")
        assert rdp_dl["status"] == "ready"
        assert rdp_dl["requires_input"] is False
        assert rdp_dl["allow_network"] is True
        assert rdp_dl["default_target_dir"] == "开源下载"

        # download 模式无本地输入 → 201；传了多余 input_path → 422。
        ok_preflight = client.post(
            "/api/tools/rdp-dl/preflight",
            json={"mode": "download", "params": {"repo": "lerobot/svla_so101_pickplace"}},
        )
        assert ok_preflight.status_code == 201, ok_preflight.text
        ok_run = client.post(
            "/api/tools/rdp-dl/run",
            json={
                "mode": "download",
                "params": {"repo": "lerobot/svla_so101_pickplace"},
                "output_root": "platform_nas",
                "target_dir": "开源下载",
            },
        )
        assert ok_run.status_code == 201, ok_run.text
        bad_extra_input = client.post(
            "/api/tools/rdp-dl/run",
            json={
                "mode": "download",
                "input_path": str(tmp_path / "demo"),
                "params": {"repo": "lerobot/svla_so101_pickplace"},
                "output_root": "platform_nas",
            },
        )
        assert bad_extra_input.status_code == 422

        # verify 模式 requires_input=true，省略输入 → 422。
        bad_missing_input = client.post(
            "/api/tools/rdp-dl/run",
            json={
                "mode": "verify",
                "params": {},
                "output_root": "platform_nas",
                "ingest_mode": "none",
            },
        )
        assert bad_missing_input.status_code == 422
    finally:
        engine.dispose()


@pytest.mark.parametrize("write_lerobot_meta", [True, False])
def test_rdp_dl_tool_run_injects_hf_token_and_ingests_receipt_provenance(
    tmp_path: Path, fake_nav: FakeNavigation, write_lerobot_meta: bool
) -> None:
    """契约：worker 运行 rdp-dl 注入 HF_TOKEN 不泄密，并按 .download_receipt.json 入库为开源下载与下载血缘。"""
    _install_fake_rdp_dl(fake_nav.nav_root, write_lerobot_meta=write_lerobot_meta)
    assert discover_tools(fake_nav.nav_root)[0].status == "ready"

    writable_root = tmp_path / "nas_writable"
    writable_root.mkdir(parents=True, exist_ok=True)
    roots = (
        *fake_nav.storage_roots,
        StorageRootConfig(
            name="platform_nas",
            path=writable_root,
            nfs_export="10.0.0.1:/platform",
            writable=True,
        ),
    )
    state_dir = tmp_path / "state"
    temp_registry = production_registry()
    paths: StatePaths = state_paths(
        PlatformConfig(state_dir=state_dir, nav_root=fake_nav.nav_root, storage_roots=roots),
        tuple(item.display_name for item in temp_registry.definitions()),
    )
    initialize_state(paths)
    # 写入 0600 HF 令牌，核验子进程收到 HF_TOKEN 且命令/日志均不泄密。
    token_file = paths.root / CREDENTIAL_FILENAME
    token_file.write_text("hf_secret_unit_token\n", encoding="utf-8")
    token_file.chmod(0o600)

    migrate(paths, now=NOW)
    engine = create_database_engine(paths.database)
    try:
        rescan = RescanDependencies(engine, fake_nav.nav_root, roots, None)
        nav_write = build_nav_write_dependencies(rescan, paths)
        registry: JobRegistry = production_registry(rescan, nav_write)
        service = JobService(engine, registry)

        def _exec(job_id: int) -> JobRecord:
            with session_scope(engine) as session:
                record = claim_job(session, job_id, now=NOW, paths=paths, gpu_index=None)
            deps = ExecutorDependencies(
                engine,
                registry,
                paths,
                JobClock(lambda: NOW, time.monotonic),
                resources=resources_fixture(registry),
                storage=None,
            )
            work = ExecutionWork(
                record, ExecutionMode.FRESH, None, claim=claim_fixture(record, deps)
            )
            finished = execute_job(
                work,
                deps,
                ExecutionSignals(Event(), Event(), ExecutionMonitor([], None, Lock())),
            )
            assert finished is not None
            return finished

        run_submitted = service.submit_system(
            TOOL_RUN_TYPE,
            {
                "tool_id": "rdp-dl",
                "mode": "download",
                "params": {"repo": "lerobot/svla_so101_pickplace"},
                "output_root": "platform_nas",
                "target_dir": "开源下载",
                "ingest_mode": "new_dataset",
            },
            now=NOW,
        )
        run_finished = _exec(run_submitted.job_id)
        assert run_finished.state is JobState.COMPLETED
        assert run_finished.summary is not None
        assert run_finished.summary.outcome is JobOutcome.SUCCEEDED

        state = read_run_state(paths, run_submitted.job_id)
        assert state is not None
        assert state.input_path is None
        assert "hf_secret_unit_token" not in state.command_line
        assert run_finished.log_path is not None
        assert "hf_secret_unit_token" not in (paths.root / run_finished.log_path).read_text(
            encoding="utf-8"
        )
        assert state.items[0].suggested_name == "svla_so101_pickplace"

        # 执行自动入队的新增入库作业。
        with session_scope(engine, read_only=True) as session:
            ingest_rows = session.scalars(
                select(JobRow).where(JobRow.type_name == TOOL_INGEST_TYPE)
            ).all()
        assert len(ingest_rows) == 1
        ingest_finished = _exec(ingest_rows[0].job_id)
        assert ingest_finished.summary is not None
        assert ingest_finished.summary.outcome is JobOutcome.SUCCEEDED

        final_dir = writable_root / "开源下载" / "svla_so101_pickplace"
        assert (final_dir / "token_probe.txt").read_text(encoding="utf-8") == "yes"
        entry_dir = fake_nav.nav_root / "按任务" / "svla_so101_pickplace"
        info_doc = json.loads((entry_dir / "数据集信息.json").read_text(encoding="utf-8"))
        assert info_doc["data_origin"] == "开源下载"
        fields_map = {item["name"]: item["value_markdown"] for item in info_doc["fields"]}
        assert "lerobot/svla_so101_pickplace@abcdef12" in fields_map["信息来源与核验日期"]
        assert (entry_dir / "下载数据").is_symlink()

        prov = read_provenance(entry_dir)
        assert prov.document is not None and len(prov.document.lineage) == 1
        assert prov.document.lineage[0].kind == "下载"
        assert prov.document.lineage[0].parameters is not None
        assert prov.document.lineage[0].parameters["repo_id"] == "lerobot/svla_so101_pickplace"

        format_entry = fake_nav.nav_root / "按格式" / "lerobot" / "3.0" / "svla_so101_pickplace"
        if write_lerobot_meta:
            assert format_entry.is_dir()
        else:
            assert not format_entry.exists()
    finally:
        engine.dispose()


def test_storage_sync_scanner_recognizes_download_receipt_origin(
    tmp_path: Path, fake_nav: FakeNavigation
) -> None:
    """契约：终端直接落盘携带 .download_receipt.json 的目录在 F1 一键扫描时自动归类为 开源下载。"""
    assert (
        derive_repo_dataset_name(
            "https://huggingface.co/datasets/MINT-SJTU/RW-RL-Dataset/tree/main/r1lite_toast"
        )
        == "r1lite_toast"
    )

    scan_root = tmp_path / "dl_root"
    ds_dir = scan_root / "svla_cli_ds"
    (ds_dir / "meta" / "episodes" / "chunk-000").mkdir(parents=True)
    (ds_dir / "meta" / "episodes" / "chunk-000" / "file-000.parquet").write_bytes(b"PAR1")
    (ds_dir / "meta" / "tasks.parquet").write_bytes(b"PAR1")
    (ds_dir / "data" / "chunk-000").mkdir(parents=True)
    (ds_dir / "data" / "chunk-000" / "file-000.parquet").write_bytes(b"PAR1")
    (ds_dir / "meta" / "info.json").write_text(
        json.dumps(
            {
                "codebase_version": "v3.0",
                "robot_type": "so101_follower",
                "total_episodes": 5,
                "total_frames": 100,
                "total_tasks": 1,
                "fps": 30,
                "features": {
                    "observation.state": {"dtype": "float32", "shape": [6]},
                    "action": {"dtype": "float32", "shape": [6]},
                },
            }
        ),
        encoding="utf-8",
    )
    (ds_dir / DOWNLOAD_RECEIPT_FILENAME).write_text(
        json.dumps(
            {
                "schema_version": 1,
                "tool": "rdp-dl",
                "tool_version": "0.1.0",
                "repo_type": "dataset",
                "repo_id": "lerobot/svla_cli_ds",
                "revision": "main",
                "commit": "1234567890abcdef1234567890abcdef12345678",
                "endpoint": "https://hf-mirror.com",
                "file_count": 2,
                "total_bytes": 1024,
            }
        ),
        encoding="utf-8",
    )
    receipt = read_download_receipt(ds_dir)
    assert receipt is not None and receipt.repo_id == "lerobot/svla_cli_ds"

    state_dir = tmp_path / "state"
    cfg_root = StorageRootConfig(name="dl_root", path=scan_root, writable=True)
    paths = state_paths(
        PlatformConfig(state_dir=state_dir, nav_root=fake_nav.nav_root, storage_roots=(cfg_root,)),
        (),
    )
    initialize_state(paths)
    migrate(paths, now=NOW)
    engine = create_database_engine(paths.database)
    try:
        with session_scope(engine) as session:
            session.add(
                StorageRootRow(
                    name="dl_root",
                    path=str(scan_root),
                    mount_point=None,
                    writable=True,
                    usage_kind=StorageUsageKind.DATASET.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
        rescan = RescanDependencies(engine, fake_nav.nav_root, (cfg_root,), None)
        report = scan_storage_roots(
            rescan,
            StorageSyncScanParams(root_names=("dl_root",)),
            scan_job_id=1,
            now=NOW,
            checkpoint=lambda: None,
        )
        matched = [item for item in report.new_datasets if item.suggested_name == "svla_cli_ds"]
        assert len(matched) == 1
        assert matched[0].default_data_origin == "开源下载"
        assert "lerobot/svla_cli_ds@12345678" in matched[0].reason
    finally:
        engine.dispose()


def test_large_receipt_over_2mib_and_dataset_meta_and_rdp_dl_incomplete_markers(
    tmp_path: Path,
) -> None:
    """契约：>2 MiB 含大 files 列表的回执流式解析顶层头部并读取 dataset_meta.codebase_version；半截文件拒绝；.part/.rdp-dl-verified.json 被 L2 与保留标记识别。"""
    from rdp.jobs._lerobot_inspect import SubsetInspectSpec, inspect_lerobot_subset
    from rdp.storage_access.reserved import is_in_progress_marker

    assert is_in_progress_marker(".rdp-dl-verified.json") is True
    assert is_in_progress_marker("episode_000001.parquet.part") is True

    ds_dir = tmp_path / "dexora_assemble"
    (ds_dir / "meta").mkdir(parents=True)
    (ds_dir / "meta" / "info.json").write_text(
        json.dumps({"codebase_version": "v2.1", "robot_type": "airbot_play", "fps": 20}),
        encoding="utf-8",
    )
    large_files = [
        {
            "path": f"data/chunk-000/episode_{idx:06d}.parquet",
            "remote_path": f"airbot_assemble/data/chunk-000/episode_{idx:06d}.parquet",
            "size": 123456,
            "sha1": "0c89115067ef4899bfc442ace73cdddc9bd35086",
            "sha256": "a" * 64,
        }
        for idx in range(8500)
    ]
    payload = {
        "schema_version": 1,
        "tool": "rdp-dl",
        "tool_version": "0.1.0",
        "repo_type": "dataset",
        "repo_id": "Dexora/Dexora_Real-World_Dataset",
        "revision": "main",
        "commit": "0269f69559b1f2f9c4ce85737a5dce6c76dacbf0",
        "endpoint": "https://hf-mirror.com",
        "source_url": "https://hf-mirror.com/datasets/Dexora/Dexora_Real-World_Dataset/tree/0269f69559b1f2f9c4ce85737a5dce6c76dacbf0",
        "filters": {"subdirs": ["airbot_assemble"], "strip_subdir": True},
        "file_count": 8500,
        "total_bytes": 16053204865,
        "started_at": "2026-12-06T14:23:36Z",
        "finished_at": "2026-12-06T14:24:14Z",
        "dataset_meta": {"codebase_version": "v2.1", "robot_type": "airbot_play"},
        "files": large_files,
    }
    receipt_file = ds_dir / DOWNLOAD_RECEIPT_FILENAME
    raw_text = json.dumps(payload, indent=2)
    assert len(raw_text.encode("utf-8")) > 2 * 1024 * 1024
    receipt_file.write_text(raw_text, encoding="utf-8")

    parsed = read_download_receipt(ds_dir)
    assert parsed is not None
    assert parsed.repo_id == "Dexora/Dexora_Real-World_Dataset"
    assert parsed.commit == "0269f69559b1f2f9c4ce85737a5dce6c76dacbf0"
    assert parsed.subdirs == ("airbot_assemble",)
    assert parsed.strip_subdir is True
    assert parsed.file_count == 8500
    assert parsed.lerobot_version == "v2.1"

    # 半截未闭合的大文件必须安全拒绝并返回 None。
    broken_dir = tmp_path / "broken_receipt"
    broken_dir.mkdir()
    (broken_dir / DOWNLOAD_RECEIPT_FILENAME).write_text(raw_text[:-500], encoding="utf-8")
    assert read_download_receipt(broken_dir) is None

    # 验证 L2 incomplete_artifacts 同时捕获 .part 与 .rdp-dl-verified.json。
    (ds_dir / ".rdp-dl-verified.json").write_text("{}", encoding="utf-8")
    (ds_dir / "ep0.mp4.part").write_bytes(b"part")
    report = inspect_lerobot_subset(ds_dir, SubsetInspectSpec())
    l2_by_code = {item.code: item for item in report.l2_checks}
    assert l2_by_code["incomplete_artifacts"].status == "warn"
    assert l2_by_code["incomplete_artifacts"].evidence["count"] == 2

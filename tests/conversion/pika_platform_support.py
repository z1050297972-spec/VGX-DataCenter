"""临时 Pika HTTP 与 worker 装配，沿用实际平台类型、索引、进程和报告数据库。"""

import hashlib
import os
import shutil
import sys
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Event, Lock

from httpx import Response

from rdp.infra.config import PlatformConfig, StorageRootConfig, ToolsConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.state import StatePaths, initialize_state, state_paths
from rdp.jobs.cleaning.job import CleaningDependencies
from rdp.jobs.cleaning.registration import register_cleaning_jobs
from rdp.jobs.conversion.ingest import build_ingest_definitions
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.conversion.registration import register_conversion_jobs
from rdp.jobs.execution import ExecutionWork, ExecutorDependencies, execute_job
from rdp.jobs.progress import ExecutionMonitor, ExecutionSignals
from rdp.jobs.records import claim_job
from rdp.jobs.registry import JobRegistry
from rdp.jobs.sandbox import SandboxSpec
from rdp.jobs.types import ExecutionMode, JobClock, JobRecord
from rdp.tools.registry import load_tool_registry
from tests._paths import REPO_ROOT
from tests.accounts.account_api_support import ApiCase
from tests.accounts.accounts_support import NOW
from tests.cleaning.cleaning_preview_support import seed_input
from tests.conversion.conversion_support import storage_checker
from tests.jobs.jobs_api_support import job_api_case
from tests.jobs.scheduling.jobs_scheduling_support import claim_fixture, resources_fixture

PACKAGE = REPO_ROOT / "src/rdp/tools/pika_managed"


@dataclass(frozen=True)
class PikaCase:
    """带真实 worker 的临时 Pika 流程。"""

    api: ApiCase
    source: Path
    target: Path
    paths: StatePaths
    registry: JobRegistry
    tools: ToolsConfig

    def submit(self, **changes: object) -> Response:
        """与 Pika 数据集页面使用相同的提交接口。"""
        return self.api.client.post(
            "/api/jobs/cleaning-preview/pika2lerobot",
            json={
                "dataset_id": "dataset-preview",
                "source_ids": ["source-preview"],
                "robot_model": "双 Pika",
                **changes,
            },
        )

    def convert(self, preview: str, **changes: object) -> Response:
        """按文件身份选择，不发送真实目录。"""
        return self.api.client.post(
            f"/api/cleaning-previews/{preview}/convert",
            json={"excluded_files": [1], "space_reserve_gib": 0, **changes},
        )

    def run(self, identifier: str, *, cancel: Event | None = None) -> JobRecord:
        """走真实 claim/execute，取消使用相同的作业协作边界。"""
        with session_scope(self.api.engine) as session:
            record = claim_job(session, int(identifier), now=NOW, paths=self.paths, gpu_index=None)
        deps = ExecutorDependencies(
            self.api.engine,
            self.registry,
            self.paths,
            JobClock(lambda: NOW, time.monotonic),
            resources=resources_fixture(self.registry),
            storage=None,
        )
        signals = ExecutionSignals(
            Event() if cancel is None else cancel,
            Event(),
            ExecutionMonitor([], None, Lock()),
        )
        result = execute_job(
            ExecutionWork(record, ExecutionMode.FRESH, None, claim=claim_fixture(record, deps)),
            deps,
            signals,
        )
        assert result is not None
        return result


def _register(root: Path, kit: Path | None) -> ToolsConfig:
    """登记临时真实工具副本或伪 CLI，树指纹与生产序列一致。"""
    library = root / "library"
    registry = root / "registry"
    package = registry / "pika2lerobot"
    directory = library / "pika2lerobot-managed"
    (package / "configs").mkdir(parents=True)
    program = directory / "bin/pika2lerobot-managed"
    program.parent.mkdir(parents=True)
    tree = directory / "scripts"
    tree.mkdir()
    configuration = package / "configs/multi_pika_data_params.yaml"
    if kit is None:
        configuration.write_text("测试工具不解析 YAML\n")
        shutil.copyfile(Path(__file__).with_name("pika_mock_cli.py"), tree / "pika_mock_cli.py")
        (tree / "hdf5_to_lerobot_v30.py").write_text("# 临时指纹夹具\n")
        program.write_text(
            f'#!{sys.executable}\nimport runpy\nrunpy.run_path({str(tree / "pika_mock_cli.py")!r}, run_name="__main__")\n'
        )
    else:
        shutil.copytree(PACKAGE, tree / "pika_managed")
        shutil.copyfile(kit / "scripts/hdf5_to_lerobot_v30.py", tree / "hdf5_to_lerobot_v30.py")
        shutil.copyfile(kit / "pika.yaml", configuration)
        shutil.copyfile(PACKAGE / "launch.sh", program)
        (directory / ".venv").symlink_to((kit / ".venv").resolve(), target_is_directory=True)
    program.chmod(0o700)

    def digest(path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    tree_sha = hashlib.sha256(
        b"".join(
            str(path.relative_to(tree)).encode("utf-8")
            + b"\0"
            + digest(path).encode("ascii")
            + b"\n"
            for path in sorted(tree.rglob("*.py"), key=lambda path: str(path.relative_to(tree)))
        )
    ).hexdigest()
    text = (PACKAGE / "tool.toml.example").read_text()
    (package / "tool.toml").write_text(
        text.replace("size = 1", f"size = {program.stat().st_size}")
        .replace("0" * 64, digest(program), 1)
        .replace("0" * 64, tree_sha, 1)
    )
    settings = ToolsConfig(registry_dir=registry, library_root=library)
    (registered,) = load_tool_registry(registry, library).items
    assert registered.status == "可用", registered.diagnostics
    return settings


@contextmanager
def pika_case(
    root: Path,
    *,
    offline: bool = False,
    mutate_after_encoding: bool = False,
    kit: Path | None = None,
) -> Generator[PikaCase]:
    """全部存储和日志在临时目录；隔离行为由沙箱发行前单独验收。"""
    settings = _register(root, kit)
    source, target = root / "input/raw", root / "output"
    if kit is None:
        for number in (2, 7, 10):
            ep = source / f"episode{number}"
            ep.mkdir(parents=True)
            if number != 7:
                (ep / "data.hdf5").write_bytes(f"真实集号 {number}".encode())
    else:
        shutil.copytree(kit / "raw", source)
    target.mkdir()
    roots = (
        StorageRootConfig(name="input", path=source.parent, nfs_export="server:/input"),
        StorageRootConfig(name="target", path=target, writable=True, nfs_export="server:/target"),
    )
    checker = storage_checker(roots)
    if offline:
        original: Callable[[], str] = checker.mounts.read_mountinfo
        checker = replace(
            checker,
            mounts=replace(
                checker.mounts,
                read_mountinfo=lambda: "".join(
                    line for line in original().splitlines(keepends=True) if str(target) not in line
                ),
            ),
        )

    def sandbox(
        argv: tuple[str, ...], spec: SandboxSpec, roots: tuple[Path, ...]
    ) -> tuple[str, ...]:
        if mutate_after_encoding and "--result" in argv and (target / "暂存/转换").exists():
            (source / "episode2/data.hdf5").write_bytes(b"changed during conversion")
        return argv

    def configure(registry: JobRegistry, api: ApiCase | None) -> None:
        cleaning = (
            None
            if api is None
            else CleaningDependencies(
                api.engine,
                settings,
                roots,
                checker,
                sandbox=sandbox,
            )
        )
        conversion = (
            None
            if api is None
            else ConversionDependencies(
                api.engine,
                settings,
                roots,
                sandbox=sandbox,
                storage=checker,
            )
        )
        register_cleaning_jobs(registry, settings, cleaning)
        register_conversion_jobs(registry, settings, roots, conversion)
        for definition in build_ingest_definitions(None):
            registry.register(definition)

    web = JobRegistry()
    configure(web, None)
    with job_api_case(root / "state", registry=web) as api:
        seed_input(api, source, data_format="pika_native")
        worker = JobRegistry()
        configure(worker, api)
        paths = state_paths(
            PlatformConfig(state_dir=root / "state"),
            tuple(item.display_name for item in worker.definitions()),
        )
        initialize_state(paths)
        assert api.login().status_code == 200
        yield PikaCase(api, source, target, paths, worker, settings)


def optional_tool_kit() -> Path:
    """外部版本锁定验收只能显式用临时工具副本，常规 RDP CI 不安装 LeRobot。"""
    import pytest

    name = os.environ.get("RDP_PIKA_TEST_KIT")
    if not name:
        pytest.skip("需用 RDP_PIKA_TEST_KIT 提供临时样本及已固定版本的 LeRobot 工具")
    return Path(name)

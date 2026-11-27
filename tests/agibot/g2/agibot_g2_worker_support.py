"""G2 通过真实 HTTP、事务、作业执行器和 bwrap 运行；仅挂载表用临时目录模拟。"""

import json
import os
import shutil
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from rdp.infra.config import PlatformConfig, StorageRootConfig, ToolsConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.state import StatePaths, initialize_state, state_paths
from rdp.jobs.agibot_g2 import _freeze, _store
from rdp.jobs.agibot_g2.evidence import FrozenEvidence
from rdp.jobs.agibot_g2.workflow import job_definitions
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.datasets.models import DatasetRow, DatasetScanRow, EntryRow, SourceRow
from rdp.jobs.datasets.rescan import RescanDependencies
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.navwrite.wiring import build_nav_write_dependencies
from rdp.jobs.registry import JobRegistry, production_registry
from rdp.jobs.types import JobRecord
from tests._paths import FIXTURES_DIR
from tests.accounts.account_api_support import ApiCase
from tests.agibot.g2.agibot_g2_support import TOOL, archive_bytes, native, tool_identity
from tests.conversion.conversion_support import storage_checker
from tests.jobs.jobs_api_support import job_api_case
from tests.jobs.jobs_storage_support import NOW
from tests.navwrite.creation_support import run_queued
from tests.support.nav_manifest import expand_fake_nav


def registration(base: Path) -> ToolsConfig:
    """临时清单直接指向只读工具，指纹和登记配置实时取自实物。"""
    tool = tool_identity()
    pkg = base / "agibot2lerobot-2026"
    pkg.mkdir(parents=True)
    (pkg / "config.toml").write_bytes(tool.config)
    (pkg / "rules.toml").write_bytes(tool.rules)
    (pkg / "tool.toml").write_text(f'''schema_version=1
[tool]
name="agibot2lerobot-2026"
version="{tool.version}"
summary="G2 临时验收"
directory="agibot2026"
[program]
path="bin/agibot2026"
size={tool.launcher.stat().st_size}
sha256="{tool.launcher_sha256}"
tree="agibot2026"
tree_sha256="{tool.tree_sha256}"
[io]
input_format="archives"
output_format="lerobot"
output_versions=["v2.1"]
[models]
g2a="config.toml"
[cleaning]
g2a="rules.toml"
[runtime]
needs_gpu=false
progress="agibot2lerobot-g2-events"
external_programs=[]
space_ratio_percent=130
[command]
verify=["verify","-c","{{config}}","{{inputs}}"]
convert=["clean","-c","{{config}}","-o","{{output}}","--format","{{format}}","{{inputs}}"]
''')
    return ToolsConfig(
        registry_dir=base, library_root=TOOL.parent, cache_root=base.parent / "cache"
    )


def seed(api: ApiCase, src: Path) -> None:
    """只在临时索引登记规范入口，worker 仍须重新解析全部源。"""
    entry = "按任务/EgoProDemo"
    with session_scope(api.engine) as sess:
        sess.add(
            DatasetScanRow(
                scan_id=1,
                job_id=None,
                scope="all",
                started_at=NOW,
                navigation_finished_at=NOW,
                committed_at=NOW,
                navigation_elapsed_s=0,
                lock_held_s=0,
                storage_stage="not_run",
                is_current=True,
            )
        )
        sess.flush()
        sess.add(
            DatasetRow(
                dataset_id="world2026",
                name="World 2026",
                canonical_entry_path=entry,
                scan_id=1,
                fingerprint={},
                data_origin="real",
            )
        )
        sess.flush()
        sess.add(
            EntryRow(
                path=entry,
                dataset_id="world2026",
                scan_id=1,
                view="task",
                name="World 2026",
                dataset_roots=[str(src)],
                provenance_present=False,
                fingerprint={},
            )
        )
        sess.flush()
        sess.add(
            SourceRow(
                entry_path=entry,
                ordinal=0,
                source_id="src",
                original_path=str(src),
                direct_path=str(src),
                derived_entry_path=str(src),
                format="archives",
                storage_root_name="input",
                status="unchecked",
            )
        )


@dataclass
class Case:
    """临时平台应用与真实 worker 的测试边界。"""

    api: ApiCase
    registry: JobRegistry
    paths: StatePaths
    nav: NavWriteDependencies
    deps: ConversionDependencies

    def run(self, job: str) -> JobRecord:
        """通过平台正式领取和执行，不直接调用 preview/confirm 或伪造结果。"""
        return run_queued(self.api, self.nav, job, registry=self.registry)

    def preview(self, depth: str = "remove", *, output_root: str | None = None) -> dict[str, Any]:
        """读取真实 worker 成功冻结的报告。"""
        body: dict[str, Any] = {"depth": depth}
        if output_root is not None:
            body["output_root"] = output_root
        resp = self.api.client.post("/api/agibot-workflows/datasets/world2026/previews", json=body)
        assert resp.status_code == 201, resp.text
        job = resp.json()["job_id"]
        record = self.run(job)
        resp = self.api.client.get(f"/api/agibot-workflows/previews/{job}")
        assert resp.status_code == 200, record.diagnostics
        return resp.json()

    def authorize(
        self,
        report: dict[str, Any],
        *,
        output_root: str | None = None,
        target_dir: str | None = None,
    ) -> str:
        """确认成功后只取服务端实际授权的执行编号。"""
        body: dict[str, Any] = {"digest": report["digest"]}
        if output_root is not None:
            body["output_root"] = output_root
        if target_dir is not None:
            body["target_dir"] = target_dir
        resp = self.api.client.post(
            f"/api/agibot-workflows/previews/{report['preview_id']}/confirm",
            json=body,
        )
        assert resp.status_code == 201, resp.text
        job = resp.json()["job_id"]
        record = self.run(job)
        assert record.summary and not record.summary.aborted, record.diagnostics
        return self.api.client.get(f"/api/agibot-workflows/confirmations/{job}/execution").json()

    def pending(self, kind: str) -> list[str]:
        """取真实队列中某类下一批作业。"""
        return [
            j["job_id"]
            for j in self.api.client.get("/api/jobs").json()["items"]
            if j["type_name"] == kind and j["state"] == "queued"
        ]

    def finish(
        self,
        report: dict[str, Any],
        *,
        output_root: str | None = None,
        target_dir: str | None = None,
    ) -> list[dict[str, Any]]:
        """沿真实队列执行到可自动到达的终态；警告只由单独 HTTP 意向放行。"""
        job = self.authorize(report, output_root=output_root, target_dir=target_dir)
        rec = self.run(job)
        assert rec.summary and not rec.summary.aborted, rec.diagnostics
        for child in self.pending("agibot_g2_task"):
            self.run(child)
        for apply in self.pending("conversion_ingest_apply"):
            result = self.run(apply)
            assert result.summary and not result.summary.aborted, result.diagnostics
        return self.api.client.get(f"/api/agibot-workflows/executions/{job}/tasks").json()


@contextmanager
def g2_case(tmp: Path, source: Path, *, extra_writable: tuple[str, ...] = ()) -> Generator[Case]:
    """只读源放在独立临时挂载根；不碰真实数据与生产服务。"""
    src = tmp / "input/agibot_world_2026"
    shutil.copytree(source, src / "category/task_1/sub/data")
    out = tmp / "writable"
    out.mkdir()
    root_entries: list[tuple[str, Path, bool]] = [
        ("input", src.parent, False),
        ("output", out, True),
    ]
    for name in extra_writable:
        extra = tmp / f"writable_{name}"
        extra.mkdir()
        root_entries.append((name, extra, True))
    (tmp / "navigation").mkdir()
    nav = expand_fake_nav(tmp / "navigation", fixture_dir=FIXTURES_DIR / "nav").nav_root
    tools = registration(tmp / "registry")
    roots = tuple(
        StorageRootConfig(name=name, path=path, nfs_export="test:/" + name, writable=writable)
        for name, path, writable in root_entries
    )
    web = production_registry()
    for d in job_definitions(None, None):
        web.register(d)
    with job_api_case(tmp / "state", registry=web) as api:
        paths = state_paths(
            PlatformConfig(state_dir=tmp / "state"),
            tuple(d.display_name for d in web.definitions()),
        )
        initialize_state(paths)
        seed(api, src)
        checker = storage_checker(roots)
        deps = ConversionDependencies(api.engine, tools, roots, storage=checker)
        ingest = build_nav_write_dependencies(
            RescanDependencies(api.engine, nav, roots, checker), paths
        )
        registry = production_registry(ingest.rescan, ingest)
        for d in job_definitions(deps, ingest):
            registry.register(d)
        assert api.login().status_code == 200
        yield Case(api, registry, paths, ingest, deps)


def evidence(case: Case, report: dict[str, Any]) -> FrozenEvidence:
    """读此次真实预览持久化的材料，用以独立验证失败反例。"""
    with session_scope(case.api.engine, read_only=True) as session:
        return _freeze.CODEC.validate_json(
            str(_store.row(session, int(report["preview_id"])).report["evidence"])
        )


def gates(
    case: Case,
    report: dict[str, Any],
    mutation: Callable[[], AbstractContextManager[None]],
    *,
    second_stage: Literal["execute", "task"] = "execute",
) -> None:
    """同一实物变更分别置于确认与执行/单任务前；恢复字节后才允许新确认。"""
    url = f"/api/agibot-workflows/previews/{report['preview_id']}/confirm"
    resp = case.api.client.post(url, json={"digest": report["digest"]})
    assert resp.status_code == 201, resp.text
    with mutation():
        first = case.run(resp.json()["job_id"])
        assert first.summary and first.summary.aborted
        assert not case.pending("agibot_g2_execute")
    job = case.authorize(report)
    with mutation():
        if second_stage == "execute":
            second = case.run(job)
            assert second.summary and second.summary.aborted
            assert not case.pending("agibot_g2_task")
        else:
            case.run(job)
            (task_job,) = case.pending("agibot_g2_task")
            second = case.run(task_job)
            assert second.summary and second.summary.aborted
            assert not case.pending("conversion_ingest_apply")


@contextmanager
def altered(file: Path, body: bytes | None = None) -> Generator[None]:
    """恢复原字节及纳秒时间，使下一次重验确实只看到本次注入的差异。"""
    stat = file.stat()
    original = file.read_bytes()
    try:
        if body is not None:
            file.write_bytes(body)
        else:
            os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1))
        yield
    finally:
        if body is not None:
            file.write_bytes(original)
        os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns))


@contextmanager
def edited_report(
    case: Case, report: dict[str, Any], change: Callable[[dict[str, Any]], None]
) -> Generator[None]:
    """替换暂存报告库中的一份材料，恢复时还原当前记录的其他授权字段。"""
    key = int(report["preview_id"])
    with session_scope(case.api.engine) as session:
        row = _store.row(session, key)
        original = dict(row.report)
        data = json.loads(json.dumps(original))
        change(data)
        row.report = data
    try:
        yield
    finally:
        with session_scope(case.api.engine) as session:
            row = _store.row(session, key)
            row.report = original


def register_simulation(case: Case, tmp: Path, source: Path) -> None:
    """以真实登记粒度注册同子集多个分卷组件，另一个任务的 v3 目录独立阻断。"""
    import io
    import tarfile

    root = tmp / "input/agibot_world_2026"
    lite = root / "simulation/move/g2_swift_picker/lite"
    lite.mkdir(parents=True)
    entries = [("src", root / "category/task_1/sub/data")]
    # 与生产登记一致，深度相机和完整元数据另以分卷补包登记。
    clean = Path(shutil.copytree(source, tmp / "no-depth"))
    native(tmp, "-m", "agibot2026", "remove-depth", str(clean), "--apply")
    patch = lite.with_name("lite_depth_patch")
    patch.mkdir()
    depth_video = "videos/chunk-000/observation.images.head_depth"
    for folder, root_dir, member in (
        (lite, clean, "meta"),
        (lite, clean, "data"),
        (lite, clean, "videos"),
        (patch, source, "meta"),
        (patch, source, depth_video),
    ):
        name = member.partition("/")[0]
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as out:
            out.add(root_dir / member, arcname=member)
        raw = buf.getvalue()
        pieces = (raw[:14], raw[14:]) if member == "videos" else (raw,)
        for i, part in enumerate(pieces):
            path = folder / f"{name}.tar.gz.{i:03d}"
            path.write_bytes(part)
            prefix = "patch." if folder == patch else ""
            entries.append((f"{prefix}{name}.{i}", path))
    old = root / "simulation/old/g2_swift_picker/lite"
    (old / "meta").mkdir(parents=True)
    (old / "meta/info.json").write_text('{"codebase_version":"v3.0"}')
    entries.append(("old", old))
    mission = root / "ReinforcementLearning/Industry/task_6767"
    mission.mkdir(parents=True)
    for name, body in (
        ("1648454_1698836.tar.gz", archive_bytes()),
        ("1648454_1698836.tar.gz.aria2", b"!"),
    ):
        path = mission / name
        path.write_bytes(body)
        entries.append((name, path))
    with session_scope(case.api.engine) as session:
        entry = "按任务/EgoProDemo"
        original = session.get(SourceRow, (entry, 0))
        assert original is not None
        session.delete(original)
        session.flush()
        for i, (identity, path) in enumerate(entries):
            session.add(
                SourceRow(
                    entry_path=entry,
                    ordinal=i,
                    source_id=identity,
                    original_path=str(path),
                    direct_path=str(path),
                    derived_entry_path=str(Path(entry) / path.relative_to(root)),
                    format="archives",
                    storage_root_name="input",
                    status="unchecked",
                )
            )

"""从登记的微型 Alpha 临时源经真实 HTTP、队列、工具沙箱及导航事务运行。"""

import json
import shutil
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Literal

import pytest
from sqlalchemy import select

from rdp.infra.config import StorageRootConfig, ToolsConfig
from rdp.infra.db.connection import session_scope
from rdp.jobs.agibot_workflow import _jobs
from rdp.jobs.conversion.job import ConversionDependencies
from rdp.jobs.datasets.catalog import RESCAN_TYPE
from rdp.jobs.models import JobRow
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.registry import JobRegistry, production_registry
from rdp.jobs.types import JobRecord
from tests._paths import REPO_ROOT
from tests.accounts.account_api_support import ApiCase
from tests.agibot.alpha.alpha_workflow_support import TOOL
from tests.conversion.conversion_support import storage_checker
from tests.navwrite.creation_support import creation_api_case, run_queued
from tests.support.nav_manifest import FakeNavigation

API = "/api/agibot-workflows"


@dataclass
class Managed:
    """每个测试独占 HTTP 会话、worker 登记、数据库与存储根。"""

    api: ApiCase
    deps: NavWriteDependencies
    registry: JobRegistry
    raw: Path
    output: Path
    conversion: ConversionDependencies

    def run(self, identifier: int, *, success: bool = True) -> JobRecord:
        """领取并运行真实作业，核对成功或失败终态。"""
        result = run_queued(self.api, self.deps, str(identifier), registry=self.registry)
        assert (
            result.summary
            and (result.summary.outcome in ("succeeded", "succeeded_with_warnings")) == success
        ), result.diagnostics
        return result

    def post(self, path: str, body: dict[str, Any]) -> int:
        """通过真实 HTTP 写接口排队并读取返回编号。"""
        response = self.api.client.post(path, json=body)
        assert response.status_code == 201, response.text
        return int(response.json()["job_id"])

    def preview(self, depth: str) -> tuple[int, Any]:
        """等待准备作业结束后读取完整服务端报告。"""
        identifier = self.post(API + "/datasets/dataset-31/preview", {"depth": depth})
        self.run(identifier)
        response = self.api.client.get(f"{API}/{identifier}/report")
        assert response.status_code == 200, response.text
        return identifier, response.json()

    def confirm(self, identifier: int, digest: str) -> int:
        """只用报告摘要提交整份确认作业。"""
        return self.post(f"{API}/{identifier}/confirm", {"report_sha256": digest})

    def statuses(self, identifier: int) -> dict[str, Any]:
        """从只读接口获得每个原任务的实际状态。"""
        response = self.api.client.get(f"{API}/{identifier}/tasks")
        assert response.status_code == 200, response.text
        return {t["task_id"]: t for t in response.json()}

    def queued(self, kind: str) -> list[int]:
        """观察真实事务提交的后继作业，按编号顺序运行。"""
        with session_scope(self.api.engine, read_only=True) as session:
            return list(
                session.scalars(
                    select(JobRow.job_id)
                    .where(JobRow.type_name == kind, JobRow.state == "queued")
                    .order_by(JobRow.job_id)
                )
            )


def _register(raw: Path, nav: FakeNavigation) -> None:
    """给两个假入口登记全部三个组件，索引由平台正常扫描产生。"""
    for path in nav.nav_root.glob("**/agibot_world_alpha/原始路径.json"):
        document = json.loads(path.read_bytes())
        original = document["sources"][-1]
        document["sources"] = [
            dict(
                original,
                source_id=f"src_{i:012x}",
                direct_path=str(raw / name),
                original_path=str(raw / name),
                entry_path=str(path.parent.relative_to(nav.nav_root) / name),
            )
            for i, name in enumerate(("observations", "proprio_stats", "task_info"), 1)
        ]
        path.write_text(json.dumps(document, ensure_ascii=False))


@pytest.fixture
def managed(tmp_path: Path, fake_nav: FakeNavigation, alpha_raw: Path) -> Iterator[Managed]:
    """每例私有登记与模拟 NAS；只读运行已知版本工具，配置从工具包复制到临时登记。"""
    raw = fake_nav.storage_roots[1].path / "agibot_world_alpha"
    for name in ("observations", "proprio_stats", "task_info"):
        shutil.rmtree(raw / name)
        shutil.copytree(alpha_raw / name, raw / name)
    _register(raw, fake_nav)
    target = StorageRootConfig(
        name="nas", path=tmp_path / "nas", writable=True, nfs_export="nas:/test"
    )
    target.path.mkdir()
    roots = (*fake_nav.storage_roots, target)
    tools = ToolsConfig(
        library_root=TOOL.parent, registry_dir=tmp_path / "registry", cache_root=tmp_path / "cache"
    )
    package = tools.registry_dir / TOOL.name
    shutil.copytree(REPO_ROOT / "tools" / TOOL.name, package)
    # 临时登记固定到已审核 v0.4.0 双指纹，不信任运行时反算出的指纹。
    manifest = package / "tool.toml"
    manifest.write_text(
        manifest.read_text()
        .replace('"0.2.0"', '"0.4.0"')
        .replace('["v3.0"]', '["v2.1", "v3.0"]')
        .replace(
            "dd098862c3b6d6a5d4b9c35245c97725dd0bf34fddf6f49eb3050af3ed8382f1",
            "5d912ced0666d2b051c2fa392046ee0d9674aedd02da218332f0a9d859549ea1",
        )
    )
    for stem in ("agibot_g1", "agibot_g1_dexhand"):
        for folder, suffix in (("configs", ".toml"), ("cleaning", ".cleaning.toml")):
            shutil.copyfile(TOOL / "configs" / (stem + suffix), package / folder / (stem + ".toml"))
    with creation_api_case(tmp_path / "state", fake_nav) as (api, nav):
        checker = storage_checker(roots)
        deps = replace(nav, rescan=replace(nav.rescan, roots=roots, storage=checker))
        worker = production_registry(deps.rescan, deps)
        conversion = ConversionDependencies(api.engine, tools, roots, storage=checker)
        for definition in _jobs.definitions(conversion):
            worker.register(definition)
        for definition in _jobs.definitions(None):
            nav.service.registry.register(definition)
        workflow = Managed(api, deps, worker, raw, target.path, conversion)
        scan = deps.service.submit_system(
            RESCAN_TYPE, {"dataset_id": "dataset-31"}, now=api.clock()
        )
        workflow.run(scan.job_id)
        yield workflow


def inventory(path: Path) -> dict[str, tuple[object, ...]]:
    """从 O_NOATIME 文件描述符读取并记录目录和文件，观察者自身不能刷新访问时间。"""
    import hashlib
    import os
    import stat

    result: dict[str, tuple[object, ...]] = {}

    def visit(node: Path) -> None:
        st = node.lstat()
        fd = os.open(node, os.O_NOATIME | os.O_NOFOLLOW | os.O_RDONLY)
        digest = None
        if stat.S_ISDIR(st.st_mode):
            try:
                with os.scandir(fd) as it:
                    for entry in it:
                        visit(node / entry.name)
            finally:
                os.close(fd)
        else:
            with os.fdopen(fd, "rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
        result[str(node.relative_to(path))] = (
            st.st_mode,
            st.st_ino,
            st.st_size,
            st.st_uid,
            st.st_gid,
            st.st_mtime_ns,
            st.st_ctime_ns,
            st.st_atime_ns,
            digest,
        )

    visit(path)
    return result


def shift_video_clock(video: Path, extra_frames: int) -> None:
    """保留同一组编码帧，引入一帧或两帧时长偏差，分别触发真实 ffprobe 警告和失败。"""
    import subprocess

    # 自造 30 fps 视频每帧 512 个轨道时钟刻度，第 45 包后同时平移 PTS 与 DTS。
    shift = rf"if(gte(N\,45)\,{512 * extra_frames}\,0)"
    replacement = video.with_suffix(".new.mp4")
    subprocess.run(  # noqa: S603  # 理由：仅对自造临时视频复用编码帧，固定参数。
        [
            "/usr/bin/ffmpeg",
            "-v",
            "error",
            "-i",
            str(video),
            "-c",
            "copy",
            "-bsf:v",
            f"setts=pts=PTS+{shift}:dts=DTS+{shift}",
            str(replacement),
        ],
        check=True,
        timeout=15,
    )
    replacement.replace(video)


def check_frozen_inputs(
    managed: Managed, identifier: int, view: Any, gate: Literal["confirm", "execute"]
) -> None:
    """逐个替换冻结输入再还原，以同一真实报告独立检验每一种失效原因。"""
    import os

    from pydantic import TypeAdapter

    from rdp.infra.diagnostics import ConflictError
    from rdp.jobs.agibot_workflow.freeze import ReportRef, revalidate_report
    from rdp.jobs.agibot_workflow.report import SourceScope

    source = TypeAdapter(SourceScope).validate_python(view["report"]["source"])
    ref = ReportRef(identifier, view["report_sha256"])
    base = managed.output / "暂存/工作流" / str(identifier)

    def rejected() -> None:
        with pytest.raises(ConflictError):
            revalidate_report(managed.conversion, ref, source, gate)

    registry = managed.conversion.tools.registry_dir / TOOL.name
    marker = base / "prepared/complete-475.json"
    manifest = registry / "tool.toml"
    for path, old, new in [
        (manifest, view["report"]["launcher_sha256"].encode(), b"0" * 64),
        (registry / "cleaning/agibot_g1.toml", b"", b"# changed\n"),
        (registry / "configs/agibot_g1.toml", b"", b"# changed\n"),
        (base / "report.json", b'"depth":"remove"', b'"depth":"keep"'),
        (base / "report.json", b"move__task_327", b"other_name"),
        (base / "plans/327.json", b"", b" "),
        (marker, b"remove", b"keep"),
        (base / "prepared/observations/475/2/videos/head_color.mp4", b"", b"x"),
        (managed.raw / "proprio_stats/fixture.tar", b"", b"x"),
    ]:
        original, stat = path.read_bytes(), path.stat()
        assert old in original
        try:
            path.write_bytes(original.replace(old, new, 1))
            rejected()
        finally:
            path.write_bytes(original)
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    _check_tree_drift_allowed(
        manifest,
        view["report"]["tree_sha256"],
        lambda: revalidate_report(managed.conversion, ref, source, gate),
    )
    annotation = managed.raw / "task_info/task_327.json"
    st = annotation.stat()
    os.utime(annotation, ns=(st.st_atime_ns, st.st_mtime_ns + 1))
    rejected()
    os.utime(annotation, ns=(st.st_atime_ns, st.st_mtime_ns))
    extra = managed.raw / "task_info/new.json"
    extra.touch()
    rejected()
    extra.unlink()
    # 数据库登记路径变化，即使文件字节相同也不能保持旧身份。
    with _moved_registration(managed):
        rejected()


def _check_tree_drift_allowed(manifest: Path, tree_sha: str, check: Callable[[], Any]) -> None:
    """源码树小修漂移允许通过复验（血缘记录实测树摘要），不再误杀已冻结预览。"""
    import os

    original, stat = manifest.read_bytes(), manifest.stat()
    try:
        manifest.write_bytes(original.replace(tree_sha.encode(), b"0" * 64, 1))
        check()
    finally:
        manifest.write_bytes(original)
        os.utime(manifest, ns=(stat.st_atime_ns, stat.st_mtime_ns))


@contextmanager
def _moved_registration(managed: Managed) -> Generator[None]:
    """仅暂时更换测试索引的绑定，离开后恢复以便继续使用同一份冻结报告。"""
    from rdp.jobs.datasets.models import SourceRow

    with session_scope(managed.api.engine) as session:
        row = session.scalars(
            select(SourceRow).where(SourceRow.entry_path == "按任务/agibot_world_alpha")
        ).first()
        assert row is not None
        ordinal, original_path = row.ordinal, row.direct_path
        row.direct_path = original_path + "-other"
    try:
        yield
    finally:
        with session_scope(managed.api.engine) as session:
            row = session.get(SourceRow, ("按任务/agibot_world_alpha", ordinal))
            assert row is not None
            row.direct_path = original_path

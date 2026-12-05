"""动态存储根免重启热生效契约测试：覆盖启动种子导入幂等与五大运行链路实时读取。

不触碰真实挂载点，全部使用 tmp_path 与注入回调。
"""

import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select

from rdp.infra.actors import ActorRef
from rdp.infra.config import PlatformConfig, StorageConfig
from rdp.infra.db.connection import session_scope
from rdp.infra.storage import (
    DeviceNumber,
    MountInspector,
    StorageAccessChecker,
    read_storage_root,
)
from rdp.jobs.datasets.rescan import scan_navigation, scan_storage
from rdp.jobs.downloads.plan import (
    DownloadRequest,
    HttpResponse,
    PlanDependencies,
    build_plan,
)
from rdp.jobs.execution import ExecutionContext
from rdp.jobs.navwrite.pipeline import NavWriteDependencies
from rdp.jobs.registry import production_registry
from rdp.jobs.service import JobService
from rdp.jobs.tool_runner._ingest import IngestTarget, ingest_single_staged_item
from rdp.jobs.tool_runner._runtime import require_writable_root, resolve_input_source
from rdp.jobs.tool_runner.state import StagedItem, ToolRunState, ToolTrace
from rdp.monitoring.resources import DiskSpace, GpuUsage, collect_resources
from rdp.ops.runtime import prepare_service
from rdp.storage_access import (
    StoragePermission,
    StorageRootProvider,
    StorageRootRow,
    StorageUsageKind,
)
from tests.accounts.accounts_support import model_row
from tests.datasets.datasets_execution_support import dataset_case
from tests.ops.ops_support import runtime_inputs
from tests.support.nav_manifest import FakeNavigation

NOW = datetime(2026, 12, 5, 11, 0, tzinfo=UTC)
UUID_1 = "11111111-1111-1111-1111-111111111111"
UUID_2 = "22222222-2222-2222-2222-222222222222"


def _mount_line(
    mp: Path, *, device: str = "8:1", fs: str = "ext4", source: str = "/dev/sdb1"
) -> str:
    """合成挂载表行。"""
    return f"20 1 {device} / {mp} rw shared:1 - {fs} {source} rw\n"


def test_prepare_service_seeds_once_and_hot_updates_inspector(tmp_path: Path) -> None:
    """契约：prepare_service 空表自动导入 config.toml 种子且二次启动不覆盖动态修改；热增删改立即生效。"""
    disk1 = tmp_path / "disk1"
    disk2 = tmp_path / "disk2"
    disk1.mkdir()
    disk2.mkdir()

    inputs = runtime_inputs(tmp_path)
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        config_file.read_text(encoding="utf-8")
        + f'\n[[storage_roots]]\nname = "seed_disk"\npath = {json.dumps(str(disk1))}\nuuid = "{UUID_1}"\nwritable = true\n',
        encoding="utf-8",
    )
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        _mount_line(disk1, device="8:1") + _mount_line(disk2, device="8:2"),
        encoding="utf-8",
    )

    runtime = prepare_service("web", no_stderr=True, inputs=inputs)
    try:
        assert [r.name for r in runtime.inspector.resolved_roots()] == ["seed_disk"]

        # 运行期直接往 DB 新增第二个存储根并修改 seed_disk，无需重启即生效。
        with session_scope(runtime.engine) as session:
            seed = session.get(StorageRootRow, "seed_disk")
            assert seed is not None
            seed.writable = False
            seed.default_member_permission = StoragePermission.READ.value
            session.add(
                StorageRootRow(
                    name="hot_disk",
                    path=str(disk2),
                    mount_point=str(disk2),
                    uuid=UUID_2,
                    writable=True,
                    usage_kind=StorageUsageKind.MIXED.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )

        resolved = {r.name: r for r in runtime.inspector.resolved_roots()}
        assert set(resolved) == {"seed_disk", "hot_disk"}
        assert resolved["seed_disk"].writable is False
        assert resolved["hot_disk"].writable is True
    finally:
        runtime.engine.dispose()

    # 二次启动 prepare_service 不覆写已动态修改的数据库存储根。
    second = prepare_service("web", no_stderr=True, inputs=inputs)
    try:
        resolved_again = {r.name: r for r in second.inspector.resolved_roots()}
        assert set(resolved_again) == {"seed_disk", "hot_disk"}
        assert resolved_again["seed_disk"].writable is False
        with session_scope(second.engine, read_only=True) as session:
            assert len(tuple(session.scalars(select(StorageRootRow)))) == 2
    finally:
        second.engine.dispose()


def test_dynamic_roots_propagate_to_rescan_download_tool_runner_and_monitoring(
    tmp_path: Path, fake_nav: FakeNavigation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：热新增存储根免重启对 Rescan、DownloadPlan、tool_runner 与 ResourceSampler 即时生效。"""
    hot_root = tmp_path / "hot_writable"
    hot_root.mkdir()
    hot_sample = hot_root / "sample_data"
    hot_sample.mkdir()
    mount_lines = [
        *(
            _mount_line(root.path, device=f"8:{index + 1}")
            for index, root in enumerate(fake_nav.storage_roots)
        ),
        _mount_line(hot_root, device="0:70", fs="nfs4", source="10.0.0.20:/hot"),
    ]
    uuid_devices = {
        root.uuid: DeviceNumber(8, index + 1)
        for index, root in enumerate(fake_nav.storage_roots)
        if root.uuid is not None
    }

    with dataset_case(tmp_path / "state", fake_nav) as case:
        provider = StorageRootProvider(case.engine, fallback_roots=fake_nav.storage_roots)
        inspector = MountInspector(
            fake_nav.storage_roots,
            lambda: "".join(mount_lines),
            lambda u: uuid_devices.get(u),
            lambda: NOW,
            roots_provider=provider.to_config_roots,
        )
        checker = StorageAccessChecker(inspector, StorageConfig(), read_storage_root)

        # 在热更新前先构造带静态 roots 快照的扫描与导航写入依赖。
        scanning = replace(case.scanning, storage=checker)
        nav_deps = NavWriteDependencies(
            rescan=scanning,
            paths=case.paths,
            service=JobService(case.engine, production_registry()),
        )

        # 写入初始根 + 运行期热新增 hot_root（可写）到 DB，并写入管理员账号（job_row 默认提交者 account_id=7）供 worker ACL 复核通过。
        with session_scope(case.engine) as session:
            session.add(
                model_row("admin", account_id=7, role="administrator", display_name="历史提交人")
            )
            for root in fake_nav.storage_roots:
                session.add(
                    StorageRootRow(
                        name=root.name,
                        path=str(root.path),
                        mount_point=str(root.path),
                        uuid=root.uuid,
                        nfs_export=root.nfs_export,
                        writable=root.writable,
                        usage_kind=StorageUsageKind.DATASET.value,
                        default_member_permission=StoragePermission.READ.value,
                        created_at=NOW,
                        updated_at=NOW,
                    )
                )
            session.add(
                StorageRootRow(
                    name="hot_writable",
                    path=str(hot_root),
                    mount_point=str(hot_root),
                    nfs_export="10.0.0.20:/hot",
                    writable=True,
                    usage_kind=StorageUsageKind.MIXED.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )

        # 1. tool_runner：已构造的静态 RescanDependencies / NavWriteDependencies 动态识别热新增根。
        resolved_out = require_writable_root(scanning, "hot_writable", lambda: None)
        assert resolved_out.path == hot_root
        resolved_in = resolve_input_source(
            scanning,
            dataset_id=None,
            link_name=None,
            input_path=str(hot_sample),
            checkpoint=lambda: None,
        )
        assert resolved_in.input_path == hot_sample

        # 2. Rescan + tool_ingest：动态根快照在扫描与入库寻根中同步生效，不再因静态根差异报错。
        observed_root_names: list[str] = []

        def run_rescan(context: ExecutionContext) -> None:
            # 传入尚未创建 out/ 的暂存状态：若 _find_root 未动态找到 hot_writable 会抛 ConflictError；
            # 找到后才会继续走到暂存目录检查并返回 failed。
            probe_state = ToolRunState(
                job_id=context.job_id,
                run_dir_id="probe",
                tool=ToolTrace(
                    tool_id="demo_tool",
                    name="演示工具",
                    version="1.0",
                    executable="/bin/true",
                ),
                mode_id=None,
                mode_label=None,
                argv=("/bin/true",),
                command_line="/bin/true",
                input_dataset_id=None,
                input_source_id=None,
                input_path=str(hot_sample),
                output_root="hot_writable",
                target_dir="转换",
                output_format="lerobot",
                output_version="3.0",
                output_layout="single",
                ingest_mode="none",
                staging_dir=str(hot_root / "暂存" / "工具" / "missing_probe"),
                scratch_dir=str(tmp_path / "scratch"),
                staging_cleaned=False,
                items=(),
                updated_at="2026-12-05T11:00:00Z",
            )
            outcome = ingest_single_staged_item(
                context,
                nav_deps,
                IngestTarget(
                    state=probe_state,
                    item=StagedItem(relative_name=".", suggested_name="probe_ds"),
                    dataset_name="probe_ds",
                    target_dir="转换",
                    actor=ActorRef(7, "历史提交人"),
                    data_origin="未知",
                ),
            )
            assert outcome.item.status == "failed" and outcome.item.error is not None
            assert "暂存目录不存在" in outcome.item.error
            nav = scan_navigation(context, scanning)
            observed_root_names.extend(r.name for r in nav.registered_roots)
            storage_res = scan_storage(nav, scanning, checkpoint=context.reporter.check_cancelled)
            assert any(r.name == "hot_writable" and r.online for r in storage_res.roots)

        record = case.run(execute=run_rescan)
        assert record.summary is not None and not record.summary.aborted
        assert "hot_writable" in observed_root_names

        # 3. DownloadPlan：config.storage_roots 为旧静态快照，build_plan 仍动态识别 hot_writable。
        class _FakeTransport:
            def request(
                self, method: str, url: str, *, headers: Mapping[str, str], timeout_s: float
            ) -> HttpResponse:
                del method, headers, timeout_s
                if "/revision/" in url:
                    return HttpResponse(
                        200,
                        {},
                        json.dumps(
                            {
                                "sha": "a" * 40,
                                "gated": False,
                                "private": False,
                                "disabled": False,
                            }
                        ).encode(),
                    )
                if "/tree/" in url:
                    return HttpResponse(
                        200,
                        {},
                        json.dumps(
                            [
                                {
                                    "type": "file",
                                    "path": "weights.bin",
                                    "size": 128,
                                    "oid": "b" * 40,
                                }
                            ]
                        ).encode(),
                    )
                return HttpResponse(200, {}, b"{}")

        static_cfg = PlatformConfig(
            state_dir=tmp_path / "dl_state", storage_roots=fake_nav.storage_roots
        )
        plan_deps = PlanDependencies(
            static_cfg, checker, _FakeTransport(), lambda _: None, lambda: None
        )
        dl_plan = build_plan(
            DownloadRequest(
                repo_type="model",
                repo_id="org/demo",
                revision="main",
                storage_root="hot_writable",
                space_reserve_gib=0,
            ),
            plan_deps,
        )
        assert dl_plan.staging_dir.is_relative_to(hot_root)

        # 4. ResourceSampler：collect_resources 实时采集热新增可写根 hot_writable 容量。
        def _fake_usage(_path: Path) -> DiskSpace:
            return DiskSpace(total_bytes=10_000, free_bytes=6_000)

        def _fake_gpu() -> list[GpuUsage]:
            return []

        monkeypatch.setattr("rdp.monitoring.resources._usage", _fake_usage)
        monkeypatch.setattr("rdp.monitoring.resources._gpu_usage", _fake_gpu)
        snap = collect_resources(case.engine, checker, now=lambda: NOW, checkpoint=lambda: None)
        assert [item.name for item in snap.storage] == ["hot_writable"]
        assert snap.storage[0].free_bytes == 6_000

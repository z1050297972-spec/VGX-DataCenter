"""存储根纯只读扫描器与差异归类引擎测试（Platform v2 F1）。

覆盖三层动态排除（系统/平台保留与在途标记 → 根用途与混合根权重目录 → 管理员忽略）、
EACCES 权限容错、不完整 LeRobot 诊断、离线/超时根不产生疑似移除、多版本 LeRobot
（v2.0/v2.1/v3.0/0.6.x+）与非 LeRobot 白名单格式嗅探、同构容器归并+拆合选项、
严禁跨存储根自动合库、同根改名匹配、F3 路径迁移折叠及既有数据集内部变更检测。
所有测试路径均位于 tmp_path，不触碰真实宿主挂载目录。
"""

from __future__ import annotations

import ast
import json
import os
import time
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

import pytest
from sqlalchemy import Engine

from rdp.infra.config import PlatformConfig, StorageConfig, StorageRootConfig
from rdp.infra.db.connection import create_database_engine, session_scope
from rdp.infra.state import StatePaths, initialize_state, state_paths
from rdp.infra.storage import MountInspector, StorageAccessChecker
from rdp.jobs.datasets.catalog import REQUIRED_DOCUMENTS
from rdp.jobs.datasets.rescan import RescanDependencies
from rdp.jobs.datasets.types import EntryLocation, JsonObject, JsonValue, View
from rdp.jobs.navwrite import _create_plan as create_plan
from rdp.jobs.navwrite.create_models import DatasetInformation
from rdp.jobs.navwrite.jsonio import dump_navigation_json, regenerate_derived_fields
from rdp.jobs.navwrite.provenance import dump_provenance, new_provenance
from rdp.jobs.navwrite.replica import generate_format_entry
from rdp.jobs.storage_sync.models import StorageSyncScanParams
from rdp.jobs.storage_sync.scanner import scan_storage_roots
from rdp.models.models import ModelArchitectureRow, ModelWeightRow
from rdp.storage_access.models import (
    PathMigrationStatus,
    StoragePermission,
    StorageRootPathMigrationRow,
    StorageRootRow,
    StorageScanIgnoreRow,
    StorageUsageKind,
)
from tests.conftest import seed_migrated_database

NOW = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)


@dataclass
class ScanEnv:
    """独立临时扫描环境：已迁移 SQLite、导航根、存储根父目录及只读扫描依赖。"""

    engine: Engine
    paths: StatePaths
    nav_root: Path
    storage_base: Path

    def make_root(
        self,
        name: str,
        *,
        usage_kind: StorageUsageKind = StorageUsageKind.DATASET,
        writable: bool = False,
        create_dir: bool = True,
        path_override: Path | None = None,
        mount_point: str | None = None,
        nfs_export: str | None = None,
    ) -> Path:
        """在临时目录创建并在 storage_roots 表登记一个动态存储根。"""
        root_dir = path_override if path_override is not None else (self.storage_base / name)
        if create_dir:
            root_dir.mkdir(parents=True, exist_ok=True)
        with session_scope(self.engine) as session:
            session.add(
                StorageRootRow(
                    name=name,
                    path=str(root_dir),
                    mount_point=mount_point,
                    uuid=None,
                    nfs_export=nfs_export,
                    writable=writable,
                    usage_kind=usage_kind.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=NOW,
                    updated_at=NOW,
                )
            )
        return root_dir

    def dependencies(self, *, storage: StorageAccessChecker | None = None) -> RescanDependencies:
        """构造用于只读扫描的 RescanDependencies。"""
        return RescanDependencies(
            engine=self.engine,
            nav_root=self.nav_root,
            roots=(),
            storage=storage,
        )


@contextmanager
def scan_env(tmp_path: Path) -> Generator[ScanEnv]:
    """装配只读扫描用例所需的临时状态目录、空导航布局与已迁移 SQLite。"""
    nav_root = tmp_path / "nav"
    (nav_root / "按任务").mkdir(parents=True)
    (nav_root / "按格式").mkdir(parents=True)
    storage_base = tmp_path / "srv_storage"
    storage_base.mkdir(parents=True)
    state_dir = tmp_path / "state"
    paths = state_paths(PlatformConfig(state_dir=state_dir, nav_root=nav_root), ())
    initialize_state(paths)
    seed_migrated_database(paths, now=NOW)
    engine = create_database_engine(paths.database)
    try:
        yield ScanEnv(engine=engine, paths=paths, nav_root=nav_root, storage_base=storage_base)
    finally:
        engine.dispose()


def _noop() -> None:
    """测试扫描检查点占位回调。"""


def _write_json(path: Path, payload: object) -> None:
    """将 JSON 对象写入临时测试文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def make_lerobot_dir(
    directory: Path,
    *,
    codebase_version: str = "v2.1",
    robot_type: str = "aloha",
    fps: int = 30,
    extra_features: dict[str, object] | None = None,
    include_tools: bool = False,
    omit_data: bool = False,
    omit_meta_info: bool = False,
) -> Path:
    """在临时存储根构造最小可验证的多版本 LeRobot 目录（v2.0 / v2.1 / v3.0 / 0.6.x+）。"""
    directory.mkdir(parents=True, exist_ok=True)
    meta_dir = directory / "meta"
    meta_dir.mkdir(exist_ok=True)
    features: dict[str, object] = {
        "observation.state": {"dtype": "float32", "shape": [14]},
        "action": {"dtype": "float32", "shape": [14]},
        "observation.images.top": {
            "dtype": "video",
            "shape": [480, 640, 3],
            "info": {"video.codec": "av1", "video.fps": fps},
        },
    }
    if extra_features:
        features.update(extra_features)
    info: dict[str, object] = {
        "codebase_version": codebase_version,
        "robot_type": robot_type,
        "fps": fps,
        "total_episodes": 10,
        "total_frames": 1000,
        "total_tasks": 1,
        "features": features,
    }
    if include_tools:
        info["tools"] = [{"name": "grasp_tool", "version": "1.0"}]

    if not omit_meta_info:
        _write_json(meta_dir / "info.json", info)
        if codebase_version.startswith(("v3", "3.")):
            ep_file = meta_dir / "episodes" / "chunk-000" / "file-000.parquet"
            ep_file.parent.mkdir(parents=True, exist_ok=True)
            ep_file.write_bytes(b"PAR1stub")
            (meta_dir / "tasks.parquet").write_bytes(b"PAR1stub")
        else:
            (meta_dir / "episodes.jsonl").write_text('{"episode_index": 0}\n', encoding="utf-8")
            (meta_dir / "tasks.jsonl").write_text(
                '{"task_index": 0, "task": "pick"}\n', encoding="utf-8"
            )
            if codebase_version in {"v2.1", "2.1"}:
                (meta_dir / "episodes_stats.jsonl").write_text(
                    '{"episode_index": 0}\n', encoding="utf-8"
                )

    if not omit_data:
        if codebase_version.startswith(("v3", "3.")):
            pq = directory / "data" / "chunk-000" / "file-000.parquet"
        else:
            pq = directory / "data" / "chunk-000" / "episode_000000.parquet"
        pq.parent.mkdir(parents=True, exist_ok=True)
        pq.write_bytes(b"PAR1stub")
        (directory / "videos").mkdir(exist_ok=True)
    return directory


def create_nav_dataset(
    nav_root: Path,
    *,
    dataset_id: str,
    name: str,
    links: dict[str, Path],
    sources: list[JsonValue] | None = None,
    data_origin: str = "开源下载",
    format_entry_rel: str | None = None,
) -> Path:
    """用生产 _create_plan 契约在假导航层创建一个规范按任务入口及可选按格式副本。"""
    location = EntryLocation(PurePosixPath("按任务", name), View.TASK, None, None, name)
    entry_dir = nav_root / location.path
    entry_dir.mkdir(parents=True, exist_ok=True)

    link_rows: list[JsonValue] = []
    source_rows: list[JsonValue] = []
    dataset_roots: list[JsonValue] = []
    for idx, (link_name, target) in enumerate(links.items(), start=1):
        (entry_dir / link_name).symlink_to(target)
        dataset_roots.append(str(target))
        link_rows.append(
            {
                "name": link_name,
                "source_path": str(target),
                "source_type": "directory",
                "entry_path": f"按任务/{name}/{link_name}",
            }
        )
        source_rows.append(
            {
                "source_id": f"src_{idx:012d}",
                "original_path": str(target),
                "direct_path": str(target),
                "format": "lerobot",
                "version": "2.1",
                "validation_status": "path_exists_only",
                "source_role": "data",
            }
        )
    if sources is not None:
        source_rows = sources

    canonical = create_plan.new_snapshot(
        location,
        dataset_id,
        DatasetInformation(robot_model="aloha", scene=("tabletop",), tasks=("pick",)),
    )
    manifest: JsonObject = create_plan.payload(canonical, 0)
    manifest["dataset_roots"] = dataset_roots
    manifest["links"] = link_rows
    manifest["sources"] = source_rows
    manifest_bytes = dump_navigation_json(regenerate_derived_fields(manifest, location))

    info: JsonObject = create_plan.payload(canonical, 1)
    info["data_origin"] = data_origin
    info["notes"] = "人工备注"
    info_bytes = dump_navigation_json(info)

    subtasks_bytes = dump_navigation_json(
        regenerate_derived_fields(create_plan.payload(canonical, 2), location)
    )
    updated_canonical = create_plan.with_documents(
        canonical, (manifest_bytes, info_bytes, subtasks_bytes)
    )
    for doc_name, content in zip(
        REQUIRED_DOCUMENTS, (manifest_bytes, info_bytes, subtasks_bytes), strict=True
    ):
        (entry_dir / doc_name).write_bytes(content)
    (entry_dir / "来源.json").write_bytes(
        dump_navigation_json(dump_provenance(new_provenance(dataset_id, name)))
    )

    if format_entry_rel is not None:
        parts = PurePosixPath(format_entry_rel).parts
        fmt_key = parts[1] if len(parts) >= 3 else "lerobot"
        fmt_ver = parts[2] if len(parts) == 4 else None
        fmt_loc = EntryLocation(
            PurePosixPath(format_entry_rel), View.FORMAT, fmt_key, fmt_ver, name
        )
        fmt_dir = nav_root / fmt_loc.path
        fmt_dir.mkdir(parents=True, exist_ok=True)
        fmt_links: list[JsonValue] = []
        for link_name, target in links.items():
            (fmt_dir / link_name).symlink_to(target)
            fmt_links.append(
                {
                    "name": link_name,
                    "source_path": str(target),
                    "source_type": "directory",
                    "entry_path": f"{format_entry_rel}/{link_name}",
                }
            )
        fmt_manifest = create_plan.payload(updated_canonical, 0)
        fmt_manifest["links"] = fmt_links
        fmt_snap = create_plan.with_documents(
            EntryLocation(fmt_loc.path, View.FORMAT, fmt_key, fmt_ver, name)
            and updated_canonical.__class__(
                location=fmt_loc,
                documents=updated_canonical.documents,
                dataset_id=dataset_id,
                dataset_roots=(),
                links=(),
                sources=(),
                provenance_present=False,
                recorded_size_bytes=None,
                findings=(),
            ),
            (dump_navigation_json(fmt_manifest), info_bytes, subtasks_bytes),
        )
        generated = generate_format_entry(updated_canonical, fmt_snap)
        for gen_file in generated.files:
            (fmt_dir / gen_file.name).write_bytes(gen_file.content)
    return entry_dir


def test_three_layer_dynamic_exclusions_and_in_progress(tmp_path: Path) -> None:
    """契约：三层动态排除与在途标记精确生效，model_weights 跳过，混合根权重目录不误扫，诊断清晰回显。"""
    with scan_env(tmp_path) as env:
        # 1. model_weights 专用根：即使放了完整 LeRobot，也必须整体跳过。
        weights_root = env.make_root("weights_nas", usage_kind=StorageUsageKind.MODEL_WEIGHTS)
        make_lerobot_dir(weights_root / "should_not_scan_ds")

        # 2. mixed 混合根：含系统保留目录、在途目录、模型架构/权重目录、管理员忽略目录及合法数据集。
        mixed_root = env.make_root("mixed_disk", usage_kind=StorageUsageKind.MIXED)

        # 第 1 层：系统与平台保留目录（内放合法 LeRobot，应被直接剪枝）。
        for reserved_name in (
            "#recycle",
            "@eaDir",
            ".Trash-1000",
            "lost+found",
            "暂存",
            "临时",
            "转换输出",
        ):
            make_lerobot_dir(mixed_root / reserved_name / "hidden_ds")

        # 第 1 层：在途标记目录（不得入新增，须进 diagnostics.in_progress）。
        repack_dir = make_lerobot_dir(mixed_root / "repacking_ds")
        (repack_dir / ".repack_state").write_text("running", encoding="utf-8")
        dl_dir = make_lerobot_dir(mixed_root / "downloading_ds")
        (dl_dir / ".download_control").write_text("active", encoding="utf-8")
        stage_dir = make_lerobot_dir(mixed_root / "staging_v30_ds")
        (stage_dir / ".v30_stage").mkdir()
        aria_dir = make_lerobot_dir(mixed_root / "aria_ds")
        (aria_dir / "chunk.aria2").write_text("partial", encoding="utf-8")
        tmp_file_dir = make_lerobot_dir(mixed_root / "tmp_ds")
        (tmp_file_dir / "data.tmp").write_text("writing", encoding="utf-8")

        # 第 2 层：混合根绑定模型架构与权重目录（内含伪装 LeRobot，必须被排除为 weight_dir）。
        make_lerobot_dir(mixed_root / "models" / "pi0" / "ckpt_v1")
        make_lerobot_dir(mixed_root / "custom_weights" / "gr00t" / "step_1000")
        with session_scope(env.engine) as session:
            arch = ModelArchitectureRow(
                slug="pi0",
                name="Pi0",
                storage_root_name="mixed_disk",
                base_rel_dir="models/pi0",
                weights_rel_dir="models/pi0/ckpt_v1",
                dir_status="ready",
                check_spec_json={},
                spec_version=1,
                status="active",
                created_by_name="admin",
                created_at=NOW,
                updated_by_name="admin",
                updated_at=NOW,
            )
            session.add(arch)
            session.flush()
            session.add(
                ModelWeightRow(
                    arch_id=arch.arch_id,
                    name="gr00t-base",
                    storage_root_name="mixed_disk",
                    base_rel_dir="custom_weights/gr00t",
                    storage_rel_path="step_1000",
                    weight_kind="base",
                    dataset_ids_json=[],
                    disk_status="present",
                    status="active",
                    created_by_name="admin",
                    created_at=NOW,
                    updated_by_name="admin",
                    updated_at=NOW,
                )
            )
            # 第 3 层：管理员动态忽略项。
            session.add(
                StorageScanIgnoreRow(
                    storage_root_name="mixed_disk",
                    rel_path="ignored_folder",
                    created_at=NOW,
                )
            )
        make_lerobot_dir(mixed_root / "ignored_folder" / "skip_me")

        # 合法新数据集（同在 mixed 根，应正常发现且默认来源为 "未知"）。
        make_lerobot_dir(mixed_root / "valid_mixed_ds", codebase_version="v2.1", fps=25)

        report = scan_storage_roots(
            env.dependencies(),
            StorageSyncScanParams(),
            scan_job_id=101,
            now=NOW,
            checkpoint=_noop,
            retry_delays=(),
        )

        # 仅有 1 个合法新增候选。
        assert [c.suggested_name for c in report.new_datasets] == ["valid_mixed_ds"]
        assert report.new_datasets[0].default_data_origin == "未知"

        # 核对各层诊断分类回显。
        by_cat: dict[str, list[str]] = {}
        for diag in report.diagnostics:
            by_cat.setdefault(diag.category, []).append(diag.rel_path or diag.storage_root_name)

        assert "weights_nas" in by_cat.get("skipped_root", [])
        assert {
            "#recycle",
            "@eaDir",
            ".Trash-1000",
            "lost+found",
            "暂存",
            "临时",
            "转换输出",
        } <= set(by_cat.get("reserved_dir", []))
        assert {"repacking_ds", "downloading_ds", "staging_v30_ds", "aria_ds", "tmp_ds"} <= set(
            by_cat.get("in_progress", [])
        )
        assert "models/pi0" in by_cat.get("weight_dir", [])
        assert "custom_weights/gr00t" in by_cat.get("weight_dir", [])
        assert "ignored_folder" in by_cat.get("ignored_hit", [])


def test_permission_denied_incomplete_and_offline_root_safety(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：EACCES 记入 permission_denied、残缺 LeRobot 记入 incomplete、离线/超时根绝不产生疑似移除。"""
    with scan_env(tmp_path) as env:
        online_root = env.make_root("disk_online")
        offline_path = env.storage_base / "disk_offline"
        offline_root = env.make_root(
            "disk_offline",
            mount_point=str(offline_path),
            nfs_export="10.0.0.10:/datasets",
        )
        timeout_root = env.make_root("disk_timeout")

        # 既有数据集挂在未挂载的离线根（挂载点为空目录、目标不在磁盘）与超时根上，绝不可进入 suspected_removals。
        off_ds_dir = offline_root / "offline_ds"
        to_ds_dir = timeout_root / "timeout_ds"
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-0001",
            name="OfflineDS",
            links={"原始数据": off_ds_dir},
        )
        create_nav_dataset(
            env.nav_root, dataset_id="dataset-0002", name="TimeoutDS", links={"原始数据": to_ds_dir}
        )

        # 在线根上放 1 个不完整 LeRobot（缺 data/）和 1 个缺 meta/ 的残缺 LeRobot。
        make_lerobot_dir(online_root / "incomplete_no_data", omit_data=True)
        make_lerobot_dir(online_root / "incomplete_no_meta", omit_meta_info=True)

        # 在线根上放 1 个无权限目录（非 root 用真实 chmod 0o000，root 下用 monkeypatch 稳定模拟 EACCES）。
        locked_dir = online_root / "locked_secret_ds"
        locked_dir.mkdir()
        make_lerobot_dir(online_root / "healthy_ds", codebase_version="v3.0")

        # 构造 StorageAccessChecker：disk_online 在线，disk_offline 不在挂载表，disk_timeout 访问超时。
        def mountinfo() -> str:
            return (
                f"20 1 8:1 / {online_root} ro shared:1 - ext4 /dev/sda1 ro\n"
                f"21 1 8:2 / {timeout_root} ro shared:1 - ext4 /dev/sda2 ro\n"
            )

        def access_probe(path: Path) -> None:
            if path == timeout_root:
                time.sleep(0.6)

        checker = StorageAccessChecker(
            mounts=MountInspector(
                (
                    StorageRootConfig(name="disk_online", path=online_root),
                    StorageRootConfig(name="disk_offline", path=offline_root),
                    StorageRootConfig(name="disk_timeout", path=timeout_root),
                ),
                mountinfo,
                lambda _u: None,
                lambda: NOW,
            ),
            options=StorageConfig(access_timeout_s=0.15),
            access=access_probe,
        )

        used_chmod = False
        if os.geteuid() != 0:
            locked_dir.chmod(0o000)
            used_chmod = True
        else:
            from rdp.jobs.storage_sync import scanner as scanner_mod

            orig_scan = scanner_mod.scan_directory

            def patched_scan(path: Path, *, retry_delays: tuple[float, ...] | None = None):
                if path == locked_dir:
                    raise PermissionError(13, "Permission denied", str(path))
                return orig_scan(path, retry_delays=retry_delays)

            monkeypatch.setattr(scanner_mod, "scan_directory", patched_scan)

        try:
            report = scan_storage_roots(
                env.dependencies(storage=checker),
                StorageSyncScanParams(),
                scan_job_id=102,
                now=NOW,
                checkpoint=_noop,
                retry_delays=(),
            )
        finally:
            if used_chmod:
                locked_dir.chmod(0o755)

        assert set(report.offline_roots) == {"disk_offline", "disk_timeout"}
        assert report.suspected_removals == ()
        assert [c.suggested_name for c in report.new_datasets] == ["healthy_ds"]

        diag_by_cat: dict[str, list[str]] = {}
        for item in report.diagnostics:
            diag_by_cat.setdefault(item.category, []).append(
                item.rel_path or item.storage_root_name
            )

        assert {"disk_offline", "disk_timeout"} <= set(diag_by_cat.get("offline_root", []))
        assert "locked_secret_ds" in diag_by_cat.get("permission_denied", [])
        assert {"incomplete_no_data", "incomplete_no_meta"} <= set(
            diag_by_cat.get("incomplete", [])
        )


def test_multiversion_lerobot_and_whitelisted_formats_without_heavy_imports(
    tmp_path: Path,
) -> None:
    """契约：正确识别多版本 LeRobot（v2.0/v2.1/v3.0/0.6.x+）与 MCAP/AgiBot/HDF5/RLDS/Zarr，不导入重依赖。"""
    with scan_env(tmp_path) as env:
        root = env.make_root("formats_disk")

        make_lerobot_dir(root / "lr_v20", codebase_version="v2.0", robot_type="so100", fps=20)
        make_lerobot_dir(root / "lr_v21", codebase_version="v2.1", robot_type="aloha", fps=30)
        make_lerobot_dir(root / "lr_v30", codebase_version="v3.0", robot_type="franka", fps=50)
        make_lerobot_dir(
            root / "lr_06",
            codebase_version="v3.0",
            robot_type="g1",
            fps=30,
            extra_features={"language.instruction": {"dtype": "language", "shape": [1]}},
            include_tools=True,
        )

        # MCAP
        mcap_dir = root / "mcap_demo"
        mcap_dir.mkdir()
        (mcap_dir / "episode_000.mcap").write_bytes(b"MCAP0")

        # AgiBot Native（至少 2 个标志子目录）
        agibot_dir = root / "agibot_demo"
        (agibot_dir / "observations").mkdir(parents=True)
        (agibot_dir / "proprio_stats").mkdir(parents=True)

        # HDF5
        hdf5_dir = root / "hdf5_demo"
        hdf5_dir.mkdir()
        (hdf5_dir / "ep_0.hdf5").write_bytes(b"\x89HDF")

        # RLDS
        rlds_dir = root / "rlds_demo"
        rlds_dir.mkdir()
        (rlds_dir / "dataset_info.json").write_text("{}", encoding="utf-8")
        (rlds_dir / "features.json").write_text("{}", encoding="utf-8")

        # Zarr
        zarr_dir = root / "zarr_demo.zarr"
        zarr_dir.mkdir()
        (zarr_dir / ".zgroup").write_text('{"zarr_format": 2}', encoding="utf-8")

        report = scan_storage_roots(
            env.dependencies(),
            StorageSyncScanParams(),
            scan_job_id=103,
            now=NOW,
            checkpoint=_noop,
            retry_delays=(),
        )

        by_name = {item.suggested_name: item.detected_format for item in report.new_datasets}
        assert by_name["lr_v20"].format_kind == "lerobot"
        assert by_name["lr_v20"].normalized_version == "2.0"
        assert by_name["lr_v20"].robot_type == "so100"
        assert by_name["lr_v21"].normalized_version == "2.1"
        assert by_name["lr_v30"].normalized_version == "3.0"
        assert by_name["lr_v30"].fps == 50.0
        assert by_name["lr_06"].has_lerobot_06_features is True

        assert by_name["mcap_demo"].format_kind == "mcap"
        assert by_name["agibot_demo"].format_kind == "agibot_native"
        assert by_name["hdf5_demo"].format_kind == "hdf5"
        assert by_name["rlds_demo"].format_kind == "rlds"
        assert by_name["zarr_demo.zarr"].format_kind == "zarr"

        # 静态检查 storage_sync 包与 API 源码严禁导入分支敏感或重型第三方库。
        forbidden_prefixes = ("rdp.jobs.conversion", "PIL", "pillow", "mcap", "lerobot", "h5py")
        repo_root = Path(__file__).resolve().parents[2]
        checked_files = [
            *sorted((repo_root / "src" / "rdp" / "jobs" / "storage_sync").glob("*.py")),
            repo_root / "src" / "rdp" / "api" / "storage_sync.py",
            repo_root / "src" / "rdp" / "api" / "storage_sync_schemas.py",
        ]
        for py_file in checked_files:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        assert not alias.name.startswith(forbidden_prefixes), (
                            f"{py_file.name} 不得导入 {alias.name}"
                        )
                elif isinstance(node, ast.ImportFrom) and node.module is not None:
                    assert not node.module.startswith(forbidden_prefixes), (
                        f"{py_file.name} 不得导入 {node.module}"
                    )


def test_homogeneous_container_grouping_and_never_cross_root_merge(tmp_path: Path) -> None:
    """契约：同根同构多子集默认归并为容器并提供拆合选项；不同存储根同名目录绝不跨根合库。"""
    with scan_env(tmp_path) as env:
        root_a = env.make_root("nas_a")
        root_b = env.make_root("nas_b")

        # 单根内同构容器：libero_v3/{libero_spatial, libero_object, libero_goal}
        for sub in ("libero_spatial", "libero_object", "libero_goal"):
            make_lerobot_dir(root_a / "libero_v3" / sub, codebase_version="v3.0")

        # 跨根同名目录：nas_a/aloha_25hz/* 与 nas_b/aloha_25hz/* 必须拆成两个独立候选！
        for sub in ("task_1", "task_2"):
            make_lerobot_dir(root_a / "aloha_25hz" / sub, codebase_version="v2.1")
            make_lerobot_dir(root_b / "aloha_25hz" / sub, codebase_version="v2.1")

        report = scan_storage_roots(
            env.dependencies(),
            StorageSyncScanParams(),
            scan_job_id=104,
            now=NOW,
            checkpoint=_noop,
            retry_delays=(),
        )

        # libero_v3 归并为 1 个容器候选，含 3 个拆分子项。
        libero = next(c for c in report.new_datasets if c.rel_path == "libero_v3")
        assert libero.is_container is True
        assert libero.default_container_mode == "merged"
        assert libero.default_data_origin == "未知"
        assert sorted(sub.name for sub in libero.sub_entries) == [
            "libero_goal",
            "libero_object",
            "libero_spatial",
        ]

        # aloha_25hz 在 nas_a 和 nas_b 各自独立，绝不跨根合并，且建议名自动按存储根消歧。
        aloha_items = [c for c in report.new_datasets if c.rel_path == "aloha_25hz"]
        assert len(aloha_items) == 2
        assert {c.storage_root_name for c in aloha_items} == {"nas_a", "nas_b"}
        assert len({c.suggested_name for c in aloha_items}) == 2
        assert {"aloha_25hz__nas_a", "aloha_25hz__nas_b"} == {c.suggested_name for c in aloha_items}


def test_same_root_rename_matching_vs_cross_root_and_suspected_removal(tmp_path: Path) -> None:
    """契约：同根消失+相似新目录匹配为改名（锁原 dataset_id）；跨根不配对；未配对消失入疑似移除且默认不勾选。"""
    with scan_env(tmp_path) as env:
        root_a = env.make_root("root_a")
        root_b = env.make_root("root_b")

        # 1. 同根改名：原 root_a/libero_old 消失，新 root_a/libero_old_v3 含相同子集名。
        old_libero = root_a / "libero_old"
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-0001",
            name="LiberoOld",
            links={"原始数据": old_libero},
            sources=[
                {
                    "source_id": "src_000000000001",
                    "original_path": str(old_libero / "spatial"),
                    "direct_path": str(old_libero / "spatial"),
                    "format": "lerobot",
                    "version": "2.1",
                    "validation_status": "path_exists_only",
                    "source_role": "data",
                },
                {
                    "source_id": "src_000000000002",
                    "original_path": str(old_libero / "object"),
                    "direct_path": str(old_libero / "object"),
                    "format": "lerobot",
                    "version": "2.1",
                    "validation_status": "path_exists_only",
                    "source_role": "data",
                },
            ],
        )
        make_lerobot_dir(root_a / "libero_old_v3" / "spatial", codebase_version="v3.0")
        make_lerobot_dir(root_a / "libero_old_v3" / "object", codebase_version="v3.0")

        # 2. 跨根不配对：原 root_a/gone_only_ds 消失，即使 root_b/gone_only_ds 存在，也绝不跨根改名。
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-0002",
            name="GoneOnlyDS",
            links={"原始数据": root_a / "gone_only_ds"},
        )
        make_lerobot_dir(root_b / "gone_only_ds", codebase_version="v2.1")

        report = scan_storage_roots(
            env.dependencies(),
            StorageSyncScanParams(),
            scan_job_id=105,
            now=NOW,
            checkpoint=_noop,
            retry_delays=(),
        )

        # dataset-0001 在同根被匹配为改名，锁定原 dataset_id。
        assert len(report.renames_or_replacements) == 1
        rename = report.renames_or_replacements[0]
        assert rename.dataset_id == "dataset-0001"
        assert rename.existing_dataset_name == "LiberoOld"
        assert rename.storage_root_name == "root_a"
        assert rename.new_rel_path == "libero_old_v3"
        assert len(rename.sub_entries) == 2

        # dataset-0002 未在 root_a 匹配到新目录 -> 进入 suspected_removals，且默认不勾选！
        assert len(report.suspected_removals) == 1
        removal = report.suspected_removals[0]
        assert removal.dataset_id == "dataset-0002"
        assert removal.default_selected is False
        assert removal.removed_target_dir.startswith("已移除/dataset-0002_")

        # root_b/gone_only_ds 作为独立新数据集出现。
        assert [c.rel_path for c in report.new_datasets] == ["gone_only_ds"]
        assert report.new_datasets[0].storage_root_name == "root_b"


def test_path_migration_folding_and_existing_updates(tmp_path: Path) -> None:
    """契约：pending 路径迁移单直接折叠为 path_migrations；既有容器新子集/元信息变更/部分根缺失入 existing_updates。"""
    with scan_env(tmp_path) as env:
        # 1. F3 路径迁移折叠：存储根原路径 old_mount 迁往 new_mount。
        old_mount = env.storage_base / "nas_old_mount"
        new_mount = env.make_root("nas_migrated", path_override=env.storage_base / "nas_new_mount")
        make_lerobot_dir(new_mount / "mig_ds", codebase_version="v2.1")
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-0010",
            name="MigratedDS",
            links={"原始数据": old_mount / "mig_ds"},
        )
        with session_scope(env.engine) as session:
            session.add(
                StorageRootPathMigrationRow(
                    storage_root_name="nas_migrated",
                    old_path=str(old_mount),
                    new_path=str(new_mount),
                    status=PathMigrationStatus.PENDING.value,
                    created_at=NOW,
                    resolved_at=None,
                )
            )

        # 2. 既有容器目录新增子集（new_subsets）
        data_root = env.make_root("disk_main")
        container_dir = data_root / "robomind_v1"
        sub_existing = make_lerobot_dir(container_dir / "sub_a", codebase_version="v2.1", fps=30)
        make_lerobot_dir(container_dir / "sub_b", codebase_version="v2.1", fps=30)
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-0011",
            name="RoboMindV1",
            links={"原始数据": container_dir},
            sources=[
                {
                    "source_id": "src_000000000011",
                    "original_path": str(sub_existing),
                    "direct_path": str(sub_existing),
                    "format": "lerobot",
                    "version": "2.1",
                    "validation_status": "path_exists_only",
                    "source_role": "data",
                }
            ],
        )

        # 3. 既有数据集 LeRobot 元信息变更（导航记 2.0，磁盘已升 3.0）
        upgraded_dir = make_lerobot_dir(data_root / "upgraded_lr", codebase_version="v3.0", fps=50)
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-0012",
            name="UpgradedLR",
            links={"原始数据": upgraded_dir},
            sources=[
                {
                    "source_id": "src_000000000012",
                    "original_path": str(upgraded_dir),
                    "direct_path": str(upgraded_dir),
                    "format": "lerobot",
                    "version": "2.0",
                    "validation_status": "path_exists_only",
                    "source_role": "data",
                }
            ],
        )

        # 4. 既有数据集部分链接缺失、部分存活（partial_missing，不入 suspected_removals）
        alive_part = make_lerobot_dir(data_root / "multi_alive", codebase_version="v2.1")
        gone_part = data_root / "multi_gone"
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-0013",
            name="PartialDS",
            links={"存活部分": alive_part, "缺失部分": gone_part},
        )

        report = scan_storage_roots(
            env.dependencies(),
            StorageSyncScanParams(),
            scan_job_id=106,
            now=NOW,
            checkpoint=_noop,
            retry_delays=(),
        )

        # 迁移单折叠：不产生移除，不产生新增，仅入 path_migrations。
        assert len(report.path_migrations) == 1
        mig = report.path_migrations[0]
        assert mig.dataset_id == "dataset-0010"
        assert mig.old_root_path == str(old_mount)
        assert mig.new_root_path == str(new_mount)
        assert mig.old_paths == (str(old_mount / "mig_ds"),)
        assert mig.new_paths == (str(new_mount / "mig_ds"),)
        assert report.suspected_removals == ()
        assert report.new_datasets == ()

        # 三类既有更新准确归类。
        updates = {u.dataset_id: u for u in report.existing_updates}
        assert "new_subsets" in updates["dataset-0011"].update_kinds
        assert [s.name for s in updates["dataset-0011"].added_subsets] == ["sub_b"]

        assert "meta_changed" in updates["dataset-0012"].update_kinds
        assert updates["dataset-0012"].meta_changes

        assert "partial_missing" in updates["dataset-0013"].update_kinds
        assert updates["dataset-0013"].missing_links == (str(gone_part),)
        assert updates["dataset-0013"].surviving_links == (str(alive_part),)


def test_large_multilevel_container_samples_folds_and_reports_progress(tmp_path: Path) -> None:
    """契约：超大嵌套容器抽样折叠为单条整库候选、绝不饿死后续顶层目录，并按顶层目录实时回报进度。"""
    with scan_env(tmp_path) as env:
        root = env.make_root("nas_large")

        # 1. 模拟 EgoSuite-LightWheel：一级下 40 个任务目录，二级下为 UUID LeRobot v3.0 目录。
        for task_idx in range(40):
            task_dir = root / "a_huge_egosuite" / f"task_{task_idx:03d}"
            make_lerobot_dir(task_dir / "uuid_001", codebase_version="v3.0", fps=30)

        # 2. 模拟 robomind_v1.2：一级下 2 个机器人目录，其中 1 个含 35 个 LeRobot v2.1 子任务目录。
        make_lerobot_dir(root / "y_robomind" / "franka_1rgb" / "sub_a", codebase_version="v2.1")
        for sub_idx in range(35):
            make_lerobot_dir(
                root / "y_robomind" / "franka_3rgb" / f"sub_{sub_idx:03d}",
                codebase_version="v2.1",
            )

        # 3. 字母序排在后面的普通叶级数据集：绝不能被前面大目录的配额截断饿死。
        make_lerobot_dir(root / "z_galbot_leaf", codebase_version="v3.0", fps=30)

        progress_events: list[tuple[int, int, int, str, str]] = []
        report = scan_storage_roots(
            env.dependencies(),
            StorageSyncScanParams(),
            scan_job_id=107,
            now=NOW,
            checkpoint=_noop,
            retry_delays=(),
            on_progress=lambda stage, done, total, unit, name: progress_events.append(
                (stage, done, total, unit, name)
            ),
        )

        by_rel = {item.rel_path: item for item in report.new_datasets}
        assert set(by_rel) == {"a_huge_egosuite", "y_robomind", "z_galbot_leaf"}

        ego = by_rel["a_huge_egosuite"]
        assert ego.is_container is False
        assert ego.sub_entries == ()
        assert ego.detected_format.format_kind == "lerobot"
        assert ego.detected_format.normalized_version == "3.0"
        assert ego.detected_format.total_episodes is None

        rm = by_rel["y_robomind"]
        assert rm.is_container is False
        assert rm.sub_entries == ()
        assert rm.detected_format.format_kind == "lerobot"
        assert rm.detected_format.normalized_version == "2.1"

        assert by_rel["z_galbot_leaf"].detected_format.normalized_version == "3.0"

        # 验证阶段 2 按顶层目录实时推进进度（0 -> 3 / 3 顶层目录）。
        stage2 = [ev for ev in progress_events if ev[0] == 2]
        assert any(ev[1] == 0 and ev[2] == 3 and ev[3] == "顶层目录" for ev in stage2)
        assert stage2[-1][1] == 3 and stage2[-1][2] == 3


def test_custom_receipt_fallback_and_large_unrecognized_dir_isolation(tmp_path: Path) -> None:
    """契约：已完成下载的非标准目录凭回执兜底收纳为 custom；大杂项目录独立截断不影响兄弟目录。"""
    with scan_env(tmp_path) as env:
        root = env.make_root("nas_mixed_custom")

        # 1. 大杂项目录（40 个空子目录）：应抽样未命中并记入 unrecognized，绝不阻塞后面目录。
        for idx in range(40):
            (root / "a_noise_dir" / f"empty_{idx:03d}").mkdir(parents=True)

        # 2. 携带 .download_receipt.json 的自定义格式开源下载目录。
        custom_dir = root / "exylos_custom_sample"
        (custom_dir / "assets").mkdir(parents=True)
        (custom_dir / "annotations.json").write_text("{}", encoding="utf-8")
        (custom_dir / ".download_receipt.json").write_text(
            '{"schema_version":1,"repo_id":"exylos/sample","commit":"1234567890abcdef","finished_at":"2026-12-05T00:00:00Z"}',
            encoding="utf-8",
        )

        # 3. 无回执的普通杂项目录：不得误收录。
        (root / "plain_notes").mkdir()
        (root / "plain_notes" / "readme.txt").write_text("notes", encoding="utf-8")

        # 4. 正常 LeRobot 兄弟目录。
        make_lerobot_dir(root / "z_valid_lerobot", codebase_version="v3.0")

        report = scan_storage_roots(
            env.dependencies(),
            StorageSyncScanParams(),
            scan_job_id=108,
            now=NOW,
            checkpoint=_noop,
            retry_delays=(),
        )

        by_rel = {item.rel_path: item for item in report.new_datasets}
        assert set(by_rel) == {"exylos_custom_sample", "z_valid_lerobot"}
        assert by_rel["exylos_custom_sample"].detected_format.format_kind == "custom"
        assert by_rel["exylos_custom_sample"].default_data_origin == "开源下载"
        assert any(
            d.category == "unrecognized" and d.rel_path == "a_noise_dir" for d in report.diagnostics
        )


def test_scanner_ignores_hidden_staging_dirs_until_atomic_rename(tmp_path: Path) -> None:
    """契约（Contract C2）：扫描器统一跳过 .incoming / .incoming* / .rdp-staging，不阻断同级正式目录；原子 mv 正名后立即识别。"""
    with scan_env(tmp_path) as env:
        root = env.make_root("nas_staging_c2")

        # 顶层与嵌套容器内的隐藏暂存目录一律忽略，且不得把同级容器整包误标为 in_progress。
        make_lerobot_dir(root / ".incoming", codebase_version="v3.0")
        make_lerobot_dir(root / ".incoming_wave2", codebase_version="v3.0")
        make_lerobot_dir(root / ".rdp-staging" / "staged_child", codebase_version="v3.0")
        make_lerobot_dir(root / "suite_box" / ".incoming-tmp", codebase_version="v3.0")
        make_lerobot_dir(root / "suite_box" / ".rdp-staging", codebase_version="v3.0")
        make_lerobot_dir(root / "suite_box" / "formal_task_a", codebase_version="v3.0")
        make_lerobot_dir(root / "formal_top", codebase_version="v3.0")

        report_before = scan_storage_roots(
            env.dependencies(),
            StorageSyncScanParams(),
            scan_job_id=109,
            now=NOW,
            checkpoint=_noop,
            retry_delays=(),
        )
        rel_before = {item.rel_path for item in report_before.new_datasets}
        assert rel_before == {"formal_top", "suite_box/formal_task_a"}
        assert any(
            d.category == "in_progress" and d.rel_path == ".incoming_wave2"
            for d in report_before.diagnostics
        )
        assert any(
            d.category == "in_progress" and d.rel_path == ".rdp-staging"
            for d in report_before.diagnostics
        )

        # 原子 mv 正名后立即被扫描发现。
        (root / ".incoming_wave2").rename(root / "promoted_wave2")
        report_after = scan_storage_roots(
            env.dependencies(),
            StorageSyncScanParams(),
            scan_job_id=110,
            now=NOW,
            checkpoint=_noop,
            retry_delays=(),
        )
        rel_after = {item.rel_path for item in report_after.new_datasets}
        assert rel_after == {"formal_top", "promoted_wave2", "suite_box/formal_task_a"}


def test_scanner_discovers_all_224_subsets_without_200_cap_truncation(tmp_path: Path) -> None:
    """回归契约：含 224 个子集的顶层目录在部分已入库、既有容器增量及多分组拆分同步场景下全部发现且无 200 截断。"""
    with scan_env(tmp_path) as env:
        root = env.make_root("nas_galaxea_224")

        # 场景 1：顶层目录含 224 个直接子集，其中前 10 个已分别入库（top_has_covered=True），其余 214 个应全部发现。
        partial_top = root / "galaxea_partial"
        for idx in range(224):
            sub_dir = make_lerobot_dir(partial_top / f"task_{idx:03d}", codebase_version="v3.0")
            if idx < 10:
                create_nav_dataset(
                    env.nav_root,
                    dataset_id=f"dataset-{idx + 1:02d}",
                    name=f"galaxea_task_{idx:03d}",
                    links={"原始数据": sub_dir},
                    format_entry_rel=f"按格式/lerobot/3.0/galaxea_task_{idx:03d}",
                )

        # 场景 2：既有容器数据集指向含 224 个子集的目录，其中 10 个已在 sources[]，其余 214 个应全部进入 added_subsets。
        container_top = root / "galaxea_container_existing"
        existing_sources: list[JsonValue] = []
        for idx in range(224):
            sub_dir = make_lerobot_dir(container_top / f"sub_{idx:03d}", codebase_version="v3.0")
            if idx < 10:
                existing_sources.append(
                    {
                        "source_id": f"src_{idx:012d}",
                        "original_path": str(sub_dir),
                        "direct_path": str(sub_dir),
                        "format": "lerobot",
                        "version": "3.0",
                        "validation_status": "path_exists_only",
                        "source_role": "data",
                    }
                )
        create_nav_dataset(
            env.nav_root,
            dataset_id="dataset-99",
            name="galaxea_container_existing",
            links={"原始数据": container_top},
            sources=existing_sources,
            format_entry_rel="按格式/lerobot/3.0/galaxea_container_existing",
        )

        # 场景 3：未覆盖的多分组 224 子集目录（8 组 * 28 子集），用于拆分同步时保留完整 224 项 sub_entries。
        split_top = root / "galaxea_split_224"
        for group_idx in range(8):
            for leaf_idx in range(28):
                make_lerobot_dir(
                    split_top / f"group_{group_idx:02d}" / f"item_{leaf_idx:02d}",
                    codebase_version="v3.0",
                )

        report = scan_storage_roots(
            env.dependencies(),
            StorageSyncScanParams(),
            scan_job_id=111,
            now=NOW,
            checkpoint=_noop,
            retry_delays=(),
        )

        # 1. 部分已覆盖顶层目录：未入库的 214 个子集全部独立发现（10 已覆盖 + 214 新发现 = 224）。
        partial_new = [
            item for item in report.new_datasets if item.rel_path.startswith("galaxea_partial/")
        ]
        assert len(partial_new) == 214
        assert {item.rel_path for item in partial_new} == {
            f"galaxea_partial/task_{idx:03d}" for idx in range(10, 224)
        }

        # 2. 既有容器增量扫描：214 个新增子集全部进入 added_subsets，无 200 截断。
        updates_by_id = {item.dataset_id: item for item in report.existing_updates}
        assert "dataset-99" in updates_by_id
        added_rels = {sub.rel_path for sub in updates_by_id["dataset-99"].added_subsets}
        assert len(added_rels) == 214
        assert added_rels == {f"galaxea_container_existing/sub_{idx:03d}" for idx in range(10, 224)}

        # 3. 多分组 224 子集拆分同步：不因 200 预算触发整库折叠，8 组全部产出可拆分容器且总子集数恰好 224。
        split_groups = [
            item for item in report.new_datasets if item.rel_path.startswith("galaxea_split_224/")
        ]
        assert len(split_groups) == 8
        assert all(group.is_container is True for group in split_groups)
        assert sum(len(group.sub_entries) for group in split_groups) == 224

        # 全程无单顶层目录预算截断诊断。
        assert not any("预算上限" in diag.reason for diag in report.diagnostics)

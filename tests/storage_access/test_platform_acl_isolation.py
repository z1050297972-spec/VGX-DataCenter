"""全平台存储根 ACL“彻底隔离”双端拦截与跨根局部裁剪测试。

所有测试均在临时目录和假路径 /srv/fake_storage 下运行，不访问任何真实数据盘或挂载点。
"""

from __future__ import annotations

import json
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import cast

from argon2 import PasswordHasher
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import Client
from pydantic import SecretStr
from sqlalchemy import Engine, select

from rdp.accounts.models import AccountRow
from rdp.accounts.security import PasswordCodec
from rdp.accounts.service import AccountService
from rdp.accounts.types import Credentials, NewAccount, PasswordChange, Role
from rdp.api import create_app
from rdp.api.datasets import configure_datasets
from rdp.api.jobs import configure_jobs
from rdp.api.storage import configure_storage
from rdp.audit.types import OPS_AUDIT_CONTEXT
from rdp.infra.config import PlatformConfig, StorageConfig, StorageRootConfig
from rdp.infra.db.connection import create_database_engine, session_scope
from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
)
from rdp.infra.state import StatePaths, initialize_state, state_paths
from rdp.infra.storage import MountInspector
from rdp.jobs.dataset_browser.service import DatasetBrowserService
from rdp.jobs.datasets.lineage_models import DatasetLineageRow
from rdp.jobs.datasets.models import (
    DatasetRow,
    DatasetScanRow,
    EntryRow,
    FindingRow,
    LinkRow,
    ScanRootRow,
    SourceRow,
)
from rdp.jobs.file_viewer import FileViewerService
from rdp.jobs.models import JobRow
from rdp.jobs.registry import production_registry
from rdp.jobs.types import JobState
from rdp.storage_access.acl import (
    REDACTED_DATASET_LABEL,
    REDACTED_PATH_LABEL,
    has_dynamic_storage_roots,
    is_path_readable,
    is_path_writable,
    redact_denied_path,
    redact_denied_text,
    resolve_dataset_access,
    set_account_permissions,
)
from rdp.storage_access.models import (
    StoragePermission,
    StorageRootPermissionRow,
    StorageRootRow,
    StorageUsageKind,
)
from tests.accounts.account_api_support import Clock
from tests.accounts.accounts_support import AUDIT_CONTEXT, EXAMPLE_SECRET, NOW
from tests.conftest import seed_migrated_database
from tests.jobs.scheduling.jobs_scheduling_support import catalog_fixture


def _storage_mounts(roots: tuple[StorageRootConfig, ...]) -> MountInspector:
    """用合成挂载表构造只读 MountInspector，不依赖外部测试辅助模块。"""
    table = "".join(
        f"{20 + i} 1 8:1 / {r.path} rw - "
        + (f"nfs4 {r.nfs_export}" if r.nfs_export else "ext4 /dev/fake")
        + " rw\n"
        for i, r in enumerate(roots)
    )
    return MountInspector(roots, lambda: table, lambda _u: None, lambda: T1)


T1 = NOW
T2 = NOW + timedelta(minutes=1)
MEMBER_SECRET = SecretStr("member-updated-acl-pass")


@dataclass
class AclAppFixture:
    """全平台 ACL 隔离集成测试夹具（全临时目录，不触碰真实盘）。"""

    app: FastAPI
    engine: Engine
    paths: StatePaths
    nav_root: Path
    roots_dir: Path
    client: Client
    admin_id: int
    member_id: int

    def login_admin(self) -> None:
        resp = self.client.post(
            "/api/auth/login",
            json={"login_name": "admin", "password": EXAMPLE_SECRET.get_secret_value()},
        )
        assert resp.status_code == 200, resp.text

    def login_member(self) -> None:
        resp = self.client.post(
            "/api/auth/login",
            json={"login_name": "member", "password": MEMBER_SECRET.get_secret_value()},
        )
        assert resp.status_code == 200, resp.text


def _write_json(path: Path, payload: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


@dataclass(frozen=True)
class _NavEntrySpec:
    """测试导航入口的构造参数，避免单函数参数过多。"""

    dataset_id: str | None
    name: str
    dataset_roots: list[str]
    links: list[tuple[str, str]]
    sources: list[tuple[str, str, str]]
    address_markdown: str = ""
    robot_model: str = ""
    scene: tuple[str, ...] = ()
    tasks: tuple[str, ...] = ()
    fps: int | None = None


def _create_nav_entry(nav_root: Path, entry_path: str, spec: _NavEntrySpec) -> None:
    """在临时导航目录构造完整的入口三文件及真实符号链接。"""
    entry_dir = nav_root / entry_path
    entry_dir.mkdir(parents=True, exist_ok=True)
    for link_name, target in spec.links:
        link_file = entry_dir / link_name
        if not link_file.exists() and not link_file.is_symlink():
            link_file.symlink_to(target)
    _write_json(
        entry_dir / "原始路径.json",
        {
            "schema_version": 1,
            "dataset_id": spec.dataset_id,
            "dataset_name": spec.name,
            "dataset_roots": spec.dataset_roots,
            "links": [
                {
                    "name": link_name,
                    "source_path": target,
                    "source_type": "directory",
                    "entry_path": f"{entry_path}/{link_name}",
                }
                for link_name, target in spec.links
            ],
            "sources": [
                {
                    "source_id": sid,
                    "original_path": orig,
                    "direct_path": direct,
                    "entry_path": f"{entry_path}/src",
                    "format": "lerobot",
                    "version": "3.0",
                    "validation_status": "path_exists_only",
                }
                for sid, orig, direct in spec.sources
            ],
        },
    )
    info: dict[str, object] = {
        "schema_version": 1,
        "dataset_id": spec.dataset_id,
        "title": f"1. {spec.name}",
        "data_origin": "真机采集",
        "fields": [
            {"number": 1, "name": "数据集标识", "value_markdown": spec.dataset_id or ""},
            {"number": 2, "name": "地址", "value_markdown": spec.address_markdown},
        ],
    }
    if spec.robot_model:
        info["robot_model"] = spec.robot_model
    if spec.scene:
        info["scene"] = list(spec.scene)
    if spec.tasks:
        info["tasks"] = list(spec.tasks)
    if spec.fps is not None:
        info["fps"] = spec.fps
    _write_json(entry_dir / "数据集信息.json", info)
    _write_json(
        entry_dir / "子任务.json",
        {
            "schema_version": 1,
            "dataset_id": spec.dataset_id,
            "task_count": 1,
            "tasks": [{"task_key": "t1", "note": spec.address_markdown}],
        },
    )


def _seed_acl_world(
    engine: Engine, nav_root: Path, roots_dir: Path, admin_id: int, member_id: int
) -> None:
    """写入动态存储根、成员权限以及单根/禁访/跨根/规划/未登记/损坏 6 类测试数据集索引。"""
    pub_dir = roots_dir / "pub"
    sec_dir = roots_dir / "sec"
    work_dir = roots_dir / "work"
    unreg_dir = roots_dir / "unreg"
    for d in (
        pub_dir / "ds_pub" / "raw",
        sec_dir / "ds_sec" / "raw",
        pub_dir / "ds_mixed" / "part_pub",
        sec_dir / "ds_mixed" / "part_sec",
        work_dir / "ds_work" / "raw",
        unreg_dir / "ds_unreg" / "raw",
    ):
        d.mkdir(parents=True, exist_ok=True)
    (pub_dir / "ds_pub" / "raw" / "hello.txt").write_text("pub-ok", encoding="utf-8")
    (sec_dir / "ds_sec" / "raw" / "secret.txt").write_text("top-secret", encoding="utf-8")
    (pub_dir / "ds_mixed" / "part_pub" / "visible.txt").write_text("mixed-pub", encoding="utf-8")
    (sec_dir / "ds_mixed" / "part_sec" / "hidden.txt").write_text("mixed-sec", encoding="utf-8")

    # 导航层物理文件，供详情、子任务与文件查看器真实读取。
    _create_nav_entry(
        nav_root,
        "按任务/ds_pub",
        _NavEntrySpec(
            dataset_id="ds-pub",
            name="ds_pub",
            dataset_roots=[str(pub_dir / "ds_pub")],
            links=[("pub_link", str(pub_dir / "ds_pub" / "raw"))],
            sources=[
                ("src_pub_1", str(pub_dir / "ds_pub" / "raw"), str(pub_dir / "ds_pub" / "raw")),
            ],
            address_markdown=f"公开目录：{pub_dir / 'ds_pub'}",
            robot_model="R1",
            scene=("kitchen",),
            tasks=("pick",),
            fps=30,
        ),
    )
    _create_nav_entry(
        nav_root,
        "按格式/lerobot/3.0/ds_pub",
        _NavEntrySpec(
            dataset_id="ds-pub",
            name="ds_pub",
            dataset_roots=[str(pub_dir / "ds_pub")],
            links=[("pub_link", str(pub_dir / "ds_pub" / "raw"))],
            sources=[
                ("src_pub_1", str(pub_dir / "ds_pub" / "raw"), str(pub_dir / "ds_pub" / "raw")),
            ],
        ),
    )
    _create_nav_entry(
        nav_root,
        "按任务/ds_sec",
        _NavEntrySpec(
            dataset_id="ds-sec",
            name="ds_sec",
            dataset_roots=[str(sec_dir / "ds_sec")],
            links=[("sec_link", str(sec_dir / "ds_sec" / "raw"))],
            sources=[
                ("src_sec_1", str(sec_dir / "ds_sec" / "raw"), str(sec_dir / "ds_sec" / "raw")),
            ],
            address_markdown=f"机密目录：{sec_dir / 'ds_sec'}",
            robot_model="SecretBot",
            scene=("secret_lab",),
            tasks=("secret_task",),
            fps=60,
        ),
    )
    _create_nav_entry(
        nav_root,
        "按格式/mcap/ds_sec",
        _NavEntrySpec(
            dataset_id="ds-sec",
            name="ds_sec",
            dataset_roots=[str(sec_dir / "ds_sec")],
            links=[("sec_link", str(sec_dir / "ds_sec" / "raw"))],
            sources=[
                ("src_sec_1", str(sec_dir / "ds_sec" / "raw"), str(sec_dir / "ds_sec" / "raw")),
            ],
        ),
    )
    _create_nav_entry(
        nav_root,
        "按任务/ds_mixed",
        _NavEntrySpec(
            dataset_id="ds-mixed",
            name="ds_mixed",
            dataset_roots=[str(pub_dir / "ds_mixed"), str(sec_dir / "ds_mixed")],
            links=[
                ("pub_link", str(pub_dir / "ds_mixed" / "part_pub")),
                ("sec_link", str(sec_dir / "ds_mixed" / "part_sec")),
            ],
            sources=[
                (
                    "src_mix_pub",
                    str(pub_dir / "ds_mixed" / "part_pub"),
                    str(pub_dir / "ds_mixed" / "part_pub"),
                ),
                (
                    "src_mix_sec",
                    str(sec_dir / "ds_mixed" / "part_sec"),
                    str(sec_dir / "ds_mixed" / "part_sec"),
                ),
            ],
            address_markdown=(
                f"公开：{pub_dir / 'ds_mixed'}；禁访：{sec_dir / 'ds_mixed' / 'part_sec'}"
            ),
            robot_model="R1",
            scene=("kitchen",),
            tasks=("pick",),
            fps=30,
        ),
    )
    _create_nav_entry(
        nav_root,
        "按格式/lerobot/3.0/ds_mixed",
        _NavEntrySpec(
            dataset_id="ds-mixed",
            name="ds_mixed",
            dataset_roots=[str(pub_dir / "ds_mixed")],
            links=[("pub_link", str(pub_dir / "ds_mixed" / "part_pub"))],
            sources=[
                (
                    "src_mix_pub",
                    str(pub_dir / "ds_mixed" / "part_pub"),
                    str(pub_dir / "ds_mixed" / "part_pub"),
                ),
            ],
        ),
    )
    _create_nav_entry(
        nav_root,
        "按格式/mcap/ds_mixed",
        _NavEntrySpec(
            dataset_id="ds-mixed",
            name="ds_mixed",
            dataset_roots=[str(sec_dir / "ds_mixed")],
            links=[("sec_link", str(sec_dir / "ds_mixed" / "part_sec"))],
            sources=[
                (
                    "src_mix_sec",
                    str(sec_dir / "ds_mixed" / "part_sec"),
                    str(sec_dir / "ds_mixed" / "part_sec"),
                ),
            ],
        ),
    )
    _create_nav_entry(
        nav_root,
        "按任务/ds_planned",
        _NavEntrySpec(
            dataset_id="ds-planned",
            name="ds_planned",
            dataset_roots=[],
            links=[],
            sources=[],
            address_markdown="计划采集任务",
        ),
    )
    _create_nav_entry(
        nav_root,
        "按任务/ds_unreg",
        _NavEntrySpec(
            dataset_id="ds-unreg",
            name="ds_unreg",
            dataset_roots=[str(unreg_dir / "ds_unreg")],
            links=[("unreg_link", str(unreg_dir / "ds_unreg" / "raw"))],
            sources=[
                (
                    "src_unreg_1",
                    str(unreg_dir / "ds_unreg" / "raw"),
                    str(unreg_dir / "ds_unreg" / "raw"),
                ),
            ],
        ),
    )
    _create_nav_entry(
        nav_root,
        "按任务/broken_orphan",
        _NavEntrySpec(
            dataset_id=None,
            name="broken_orphan",
            dataset_roots=[],
            links=[],
            sources=[],
        ),
    )

    with session_scope(engine) as session:
        session.add_all(
            [
                StorageRootRow(
                    name="root_pub",
                    path=str(pub_dir),
                    nfs_export="10.0.0.1:/pub",
                    mount_point=str(pub_dir),
                    writable=False,
                    usage_kind=StorageUsageKind.DATASET.value,
                    default_member_permission=StoragePermission.READ.value,
                    created_at=T1,
                    updated_at=T1,
                ),
                StorageRootRow(
                    name="root_sec",
                    path=str(sec_dir),
                    nfs_export="10.0.0.1:/sec",
                    mount_point=str(sec_dir),
                    writable=True,
                    usage_kind=StorageUsageKind.MIXED.value,
                    default_member_permission=StoragePermission.NONE.value,
                    created_at=T1,
                    updated_at=T1,
                ),
                StorageRootRow(
                    name="root_work",
                    path=str(work_dir),
                    nfs_export="10.0.0.1:/work",
                    mount_point=str(work_dir),
                    writable=True,
                    usage_kind=StorageUsageKind.MIXED.value,
                    default_member_permission=StoragePermission.READ_WRITE.value,
                    created_at=T1,
                    updated_at=T1,
                ),
            ]
        )
        session.flush()
        session.add_all(
            [
                StorageRootPermissionRow(
                    account_id=member_id,
                    storage_root_name="root_pub",
                    permission=StoragePermission.READ.value,
                    updated_at=T1,
                    updated_by_account_id=admin_id,
                ),
                StorageRootPermissionRow(
                    account_id=member_id,
                    storage_root_name="root_sec",
                    permission=StoragePermission.NONE.value,
                    updated_at=T1,
                    updated_by_account_id=admin_id,
                ),
                StorageRootPermissionRow(
                    account_id=member_id,
                    storage_root_name="root_work",
                    permission=StoragePermission.READ_WRITE.value,
                    updated_at=T1,
                    updated_by_account_id=admin_id,
                ),
            ]
        )
        scan = DatasetScanRow(
            scan_id=1,
            job_id=None,
            scope="all",
            requested_dataset_id=None,
            started_at=T1,
            navigation_finished_at=T1,
            committed_at=T1,
            navigation_elapsed_s=0.1,
            lock_held_s=0.05,
            storage_stage="completed",
            is_current=True,
        )
        session.add(scan)
        session.flush()
        session.add_all(
            [
                ScanRootRow(
                    scan_id=1,
                    name="root_pub",
                    path=str(pub_dir),
                    uuid=None,
                    nfs_export="10.0.0.1:/pub",
                    writable=False,
                    online=True,
                    reason=None,
                    checked_at=T1,
                ),
                ScanRootRow(
                    scan_id=1,
                    name="root_sec",
                    path=str(sec_dir),
                    uuid=None,
                    nfs_export="10.0.0.1:/sec",
                    writable=True,
                    online=False,
                    reason="not_mounted",
                    checked_at=T1,
                ),
            ]
        )
        session.add_all(
            [
                DatasetRow(
                    dataset_id="ds-pub",
                    name="ds_pub",
                    canonical_entry_path="按任务/ds_pub",
                    scan_id=1,
                    fingerprint={},
                    data_origin="real",
                    robot_model="R1",
                    scene=["kitchen"],
                    tasks=["pick"],
                    fps=30,
                ),
                DatasetRow(
                    dataset_id="ds-sec",
                    name="ds_sec",
                    canonical_entry_path="按任务/ds_sec",
                    scan_id=1,
                    fingerprint={},
                    data_origin="real",
                    robot_model="SecretBot",
                    scene=["secret_lab"],
                    tasks=["secret_task"],
                    fps=60,
                ),
                DatasetRow(
                    dataset_id="ds-mixed",
                    name="ds_mixed",
                    canonical_entry_path="按任务/ds_mixed",
                    scan_id=1,
                    fingerprint={},
                    data_origin="real",
                    robot_model="R1",
                    scene=["kitchen"],
                    tasks=["pick"],
                    fps=30,
                ),
                DatasetRow(
                    dataset_id="ds-planned",
                    name="ds_planned",
                    canonical_entry_path="按任务/ds_planned",
                    scan_id=1,
                    fingerprint={},
                    data_origin="real",
                ),
                DatasetRow(
                    dataset_id="ds-unreg",
                    name="ds_unreg",
                    canonical_entry_path="按任务/ds_unreg",
                    scan_id=1,
                    fingerprint={},
                    data_origin="real",
                ),
            ]
        )
        session.flush()
        session.add_all(
            [
                EntryRow(
                    path="按任务/ds_pub",
                    dataset_id="ds-pub",
                    scan_id=1,
                    view="task",
                    format=None,
                    version=None,
                    name="ds_pub",
                    dataset_roots=[str(pub_dir / "ds_pub")],
                    provenance_present=False,
                    fingerprint={},
                ),
                EntryRow(
                    path="按格式/lerobot/3.0/ds_pub",
                    dataset_id="ds-pub",
                    scan_id=1,
                    view="format",
                    format="lerobot",
                    version="3.0",
                    name="ds_pub",
                    dataset_roots=[str(pub_dir / "ds_pub")],
                    provenance_present=False,
                    fingerprint={},
                ),
                EntryRow(
                    path="按任务/ds_sec",
                    dataset_id="ds-sec",
                    scan_id=1,
                    view="task",
                    format=None,
                    version=None,
                    name="ds_sec",
                    dataset_roots=[str(sec_dir / "ds_sec")],
                    provenance_present=False,
                    fingerprint={},
                ),
                EntryRow(
                    path="按格式/mcap/ds_sec",
                    dataset_id="ds-sec",
                    scan_id=1,
                    view="format",
                    format="mcap",
                    version=None,
                    name="ds_sec",
                    dataset_roots=[str(sec_dir / "ds_sec")],
                    provenance_present=False,
                    fingerprint={},
                ),
                EntryRow(
                    path="按任务/ds_mixed",
                    dataset_id="ds-mixed",
                    scan_id=1,
                    view="task",
                    format=None,
                    version=None,
                    name="ds_mixed",
                    dataset_roots=[str(pub_dir / "ds_mixed"), str(sec_dir / "ds_mixed")],
                    provenance_present=False,
                    fingerprint={},
                ),
                EntryRow(
                    path="按格式/lerobot/3.0/ds_mixed",
                    dataset_id="ds-mixed",
                    scan_id=1,
                    view="format",
                    format="lerobot",
                    version="3.0",
                    name="ds_mixed",
                    dataset_roots=[str(pub_dir / "ds_mixed")],
                    provenance_present=False,
                    fingerprint={},
                ),
                EntryRow(
                    path="按格式/mcap/ds_mixed",
                    dataset_id="ds-mixed",
                    scan_id=1,
                    view="format",
                    format="mcap",
                    version=None,
                    name="ds_mixed",
                    dataset_roots=[str(sec_dir / "ds_mixed")],
                    provenance_present=False,
                    fingerprint={},
                ),
                EntryRow(
                    path="按任务/ds_planned",
                    dataset_id="ds-planned",
                    scan_id=1,
                    view="task",
                    format=None,
                    version=None,
                    name="ds_planned",
                    dataset_roots=[],
                    provenance_present=False,
                    fingerprint={},
                ),
                EntryRow(
                    path="按任务/ds_unreg",
                    dataset_id="ds-unreg",
                    scan_id=1,
                    view="task",
                    format=None,
                    version=None,
                    name="ds_unreg",
                    dataset_roots=[str(unreg_dir / "ds_unreg")],
                    provenance_present=False,
                    fingerprint={},
                ),
                EntryRow(
                    path="按任务/broken_orphan",
                    dataset_id=None,
                    scan_id=1,
                    view="task",
                    format=None,
                    version=None,
                    name="broken_orphan",
                    dataset_roots=[],
                    provenance_present=False,
                    fingerprint={},
                ),
            ]
        )
        session.flush()
        session.add_all(
            [
                LinkRow(
                    entry_path="按任务/ds_pub",
                    ordinal=0,
                    name="pub_link",
                    source_path=str(pub_dir / "ds_pub" / "raw"),
                    source_type="directory",
                    derived_entry_path="按任务/ds_pub/pub_link",
                    observed_target=str(pub_dir / "ds_pub" / "raw"),
                    storage_root_name="root_pub",
                    status="available",
                    checked_at=T1,
                ),
                LinkRow(
                    entry_path="按任务/ds_sec",
                    ordinal=0,
                    name="sec_link",
                    source_path=str(sec_dir / "ds_sec" / "raw"),
                    source_type="directory",
                    derived_entry_path="按任务/ds_sec/sec_link",
                    observed_target=str(sec_dir / "ds_sec" / "raw"),
                    storage_root_name="root_sec",
                    status="available",
                    checked_at=T1,
                ),
                LinkRow(
                    entry_path="按任务/ds_mixed",
                    ordinal=0,
                    name="pub_link",
                    source_path=str(pub_dir / "ds_mixed" / "part_pub"),
                    source_type="directory",
                    derived_entry_path="按任务/ds_mixed/pub_link",
                    observed_target=str(pub_dir / "ds_mixed" / "part_pub"),
                    storage_root_name="root_pub",
                    status="available",
                    checked_at=T1,
                ),
                LinkRow(
                    entry_path="按任务/ds_mixed",
                    ordinal=1,
                    name="sec_link",
                    source_path=str(sec_dir / "ds_mixed" / "part_sec"),
                    source_type="directory",
                    derived_entry_path="按任务/ds_mixed/sec_link",
                    observed_target=str(sec_dir / "ds_mixed" / "part_sec"),
                    storage_root_name="root_sec",
                    status="available",
                    checked_at=T1,
                ),
                LinkRow(
                    entry_path="按格式/lerobot/3.0/ds_mixed",
                    ordinal=0,
                    name="pub_link",
                    source_path=str(pub_dir / "ds_mixed" / "part_pub"),
                    source_type="directory",
                    derived_entry_path="按格式/lerobot/3.0/ds_mixed/pub_link",
                    observed_target=str(pub_dir / "ds_mixed" / "part_pub"),
                    storage_root_name="root_pub",
                    status="available",
                    checked_at=T1,
                ),
                LinkRow(
                    entry_path="按格式/mcap/ds_mixed",
                    ordinal=0,
                    name="sec_link",
                    source_path=str(sec_dir / "ds_mixed" / "part_sec"),
                    source_type="directory",
                    derived_entry_path="按格式/mcap/ds_mixed/sec_link",
                    observed_target=str(sec_dir / "ds_mixed" / "part_sec"),
                    storage_root_name="root_sec",
                    status="available",
                    checked_at=T1,
                ),
                LinkRow(
                    entry_path="按任务/ds_unreg",
                    ordinal=0,
                    name="unreg_link",
                    source_path=str(unreg_dir / "ds_unreg" / "raw"),
                    source_type="directory",
                    derived_entry_path="按任务/ds_unreg/unreg_link",
                    observed_target=str(unreg_dir / "ds_unreg" / "raw"),
                    storage_root_name=None,
                    status="unregistered",
                    checked_at=T1,
                ),
            ]
        )
        session.add_all(
            [
                SourceRow(
                    entry_path="按任务/ds_pub",
                    ordinal=0,
                    source_id="src_pub_1",
                    original_path=str(pub_dir / "ds_pub" / "raw"),
                    direct_path=str(pub_dir / "ds_pub" / "raw"),
                    derived_entry_path="按任务/ds_pub/pub_link",
                    format="lerobot",
                    version="3.0",
                    validation_status="path_exists_only",
                    storage_root_name="root_pub",
                    status="available",
                    checked_at=T1,
                ),
                SourceRow(
                    entry_path="按任务/ds_sec",
                    ordinal=0,
                    source_id="src_sec_1",
                    original_path=str(sec_dir / "ds_sec" / "raw"),
                    direct_path=str(sec_dir / "ds_sec" / "raw"),
                    derived_entry_path="按任务/ds_sec/sec_link",
                    format="mcap",
                    version=None,
                    validation_status="path_exists_only",
                    storage_root_name="root_sec",
                    status="available",
                    checked_at=T1,
                ),
                SourceRow(
                    entry_path="按任务/ds_mixed",
                    ordinal=0,
                    source_id="src_mix_pub",
                    original_path=str(pub_dir / "ds_mixed" / "part_pub"),
                    direct_path=str(pub_dir / "ds_mixed" / "part_pub"),
                    derived_entry_path="按任务/ds_mixed/pub_link",
                    format="lerobot",
                    version="3.0",
                    validation_status="path_exists_only",
                    storage_root_name="root_pub",
                    status="available",
                    checked_at=T1,
                ),
                SourceRow(
                    entry_path="按任务/ds_mixed",
                    ordinal=1,
                    source_id="src_mix_sec",
                    original_path=str(sec_dir / "ds_mixed" / "part_sec"),
                    direct_path=str(sec_dir / "ds_mixed" / "part_sec"),
                    derived_entry_path="按任务/ds_mixed/sec_link",
                    format="mcap",
                    version=None,
                    validation_status="path_exists_only",
                    storage_root_name="root_sec",
                    status="available",
                    checked_at=T1,
                ),
                SourceRow(
                    entry_path="按任务/ds_unreg",
                    ordinal=0,
                    source_id="src_unreg_1",
                    original_path=str(unreg_dir / "ds_unreg" / "raw"),
                    direct_path=str(unreg_dir / "ds_unreg" / "raw"),
                    derived_entry_path="按任务/ds_unreg/unreg_link",
                    format="lerobot",
                    version="3.0",
                    validation_status="path_exists_only",
                    storage_root_name=None,
                    status="unregistered",
                    checked_at=T1,
                ),
            ]
        )


@contextmanager
def _acl_app(tmp_path: Path) -> Generator[AclAppFixture]:
    """构建完整 FastAPI 应用（动态存储根、浏览、查看器、作业），仅使用 tmp_path。"""
    state_dir = tmp_path / "state"
    nav_root = tmp_path / "nav"
    roots_dir = tmp_path / "roots"
    nav_root.mkdir(parents=True, exist_ok=True)
    roots_dir.mkdir(parents=True, exist_ok=True)

    paths = state_paths(PlatformConfig(state_dir=state_dir), ())
    initialize_state(paths)
    seed_migrated_database(paths, now=T1)
    engine = create_database_engine(paths.database)
    try:
        accounts = AccountService(
            engine, PasswordCodec(PasswordHasher(time_cost=1, memory_cost=1024, parallelism=1))
        )
        admin = accounts.create_first_admin(
            NewAccount(Credentials("admin", EXAMPLE_SECRET), "管理员", Role.ADMINISTRATOR),
            now=T1,
            audit=OPS_AUDIT_CONTEXT,
        )
        admin_grant = accounts.login(
            Credentials("admin", EXAMPLE_SECRET), now=T1, audit=AUDIT_CONTEXT
        )
        member = accounts.create_account(
            admin_grant.identity,
            NewAccount(Credentials("member", EXAMPLE_SECRET), "普通成员", Role.MEMBER),
            now=T1,
            audit=AUDIT_CONTEXT,
        )
        member_grant = accounts.login(
            Credentials("member", EXAMPLE_SECRET), now=T1, audit=AUDIT_CONTEXT
        )
        accounts.change_password(
            member_grant.identity,
            PasswordChange(EXAMPLE_SECRET, MEMBER_SECRET),
            now=T1,
            audit=AUDIT_CONTEXT,
        )

        _seed_acl_world(engine, nav_root, roots_dir, admin.account_id, member.account_id)

        # 刻意给启动 inspector 传入空根列表，同步验证文件查看器、暂存与目标选择均走动态 DB 热生效。
        pub_dir = roots_dir / "pub"
        sec_dir = roots_dir / "sec"
        work_dir = roots_dir / "work"
        dynamic_mounts = _storage_mounts(
            (
                StorageRootConfig(
                    name="root_pub", path=pub_dir, nfs_export="10.0.0.1:/pub", writable=False
                ),
                StorageRootConfig(
                    name="root_sec", path=sec_dir, nfs_export="10.0.0.1:/sec", writable=True
                ),
                StorageRootConfig(
                    name="root_work", path=work_dir, nfs_export="10.0.0.1:/work", writable=True
                ),
            )
        )
        empty_startup_inspector = replace(dynamic_mounts, roots=())

        clock = Clock(value=T1)
        app = create_app(None, database=engine, clock=clock)
        app.state.account_service = accounts
        configure_storage(app, inspector=empty_startup_inspector)
        registry = production_registry()
        configure_jobs(app, paths, registry, scheduling=catalog_fixture(registry))
        configure_datasets(app, DatasetBrowserService(engine, nav_root, app.state.job_service))
        app.state.file_viewer_service = FileViewerService(
            engine, nav_root, empty_startup_inspector, StorageConfig(access_timeout_s=5.0)
        )

        with TestClient(
            app, raise_server_exceptions=False, headers={"Origin": "http://testserver"}
        ) as client:
            yield AclAppFixture(
                app=app,
                engine=engine,
                paths=paths,
                nav_root=nav_root,
                roots_dir=roots_dir,
                client=cast(Client, client),
                admin_id=admin.account_id,
                member_id=member.account_id,
            )
    finally:
        engine.dispose()


def test_acl_unit_helpers_and_empty_table_compat(tmp_path: Path) -> None:
    """契约：storage_roots 空表全放行；非空表精确区分单根/禁访/跨根裁剪/规划中/未登记及路径脱敏。"""
    paths = state_paths(PlatformConfig(state_dir=tmp_path / "state"), ())
    initialize_state(paths)
    seed_migrated_database(paths, now=T1)
    engine = create_database_engine(paths.database)
    try:
        # 空表向后兼容：不报错、全部放行。
        with session_scope(engine, read_only=True) as session:
            assert has_dynamic_storage_roots(session) is False
            scopes = resolve_dataset_access(session, ("ds-any",), account_id=999)
            assert scopes["ds-any"].visible is True
            assert scopes["ds-any"].cropped is False
            assert is_path_readable(session, "/srv/fake_storage/any/x", account_id=999) is True
            assert is_path_writable(session, "/srv/fake_storage/any/x", account_id=999) is True

        # 路径脱敏边界测试：不得误伤共享前缀的兄弟目录名。
        denied = (Path("/srv/fake_storage/sec"),)
        assert redact_denied_path("/srv/fake_storage/sec/a/b", denied) == REDACTED_PATH_LABEL
        assert redact_denied_path("/srv/fake_storage/sec_public/a", denied) == (
            "/srv/fake_storage/sec_public/a"
        )
        redacted = redact_denied_text(
            "公开 /srv/fake_storage/sec_public/a 与禁访 /srv/fake_storage/sec/data/1",
            denied,
        )
        assert "/srv/fake_storage/sec_public/a" in redacted
        assert "/srv/fake_storage/sec/data/1" not in redacted
        assert REDACTED_PATH_LABEL in redacted
    finally:
        engine.dispose()

    # 非空表 5 类场景精确判定。
    with _acl_app(tmp_path / "full") as env:
        pub_path = env.roots_dir / "pub" / "sub"
        sec_path = env.roots_dir / "sec" / "sub"
        work_path = env.roots_dir / "work" / "sub"
        with session_scope(env.engine, read_only=True) as session:
            assert has_dynamic_storage_roots(session) is True
            all_ids = ("ds-pub", "ds-sec", "ds-mixed", "ds-planned", "ds-unreg")
            m_scopes = resolve_dataset_access(session, all_ids, account_id=env.member_id)
            assert m_scopes["ds-pub"].visible is True and m_scopes["ds-pub"].cropped is False
            assert m_scopes["ds-sec"].visible is False
            assert m_scopes["ds-mixed"].visible is True and m_scopes["ds-mixed"].cropped is True
            assert m_scopes["ds-mixed"].readable_roots == frozenset({"root_pub"})
            assert m_scopes["ds-mixed"].denied_roots == frozenset({"root_sec"})
            assert m_scopes["ds-planned"].visible is True
            assert m_scopes["ds-planned"].has_unregistered_only is False
            assert m_scopes["ds-unreg"].visible is False
            assert m_scopes["ds-unreg"].has_unregistered_only is True

            # 管理员全量可见且不裁剪。
            a_scopes = resolve_dataset_access(session, all_ids, account_id=env.admin_id)
            assert all(scope.visible and not scope.cropped for scope in a_scopes.values())

            # 路径级动态读写判定。
            assert is_path_readable(session, pub_path, account_id=env.member_id) is True
            assert is_path_writable(session, pub_path, account_id=env.member_id) is False
            assert is_path_readable(session, sec_path, account_id=env.member_id) is False
            assert is_path_writable(session, sec_path, account_id=env.member_id) is False
            assert is_path_readable(session, work_path, account_id=env.member_id) is True
            assert is_path_writable(session, work_path, account_id=env.member_id) is True
            assert is_path_writable(session, pub_path, account_id=env.admin_id) is False
            assert is_path_writable(session, sec_path, account_id=env.admin_id) is True


def test_dataset_browser_total_isolation_and_cross_root_cropping(tmp_path: Path) -> None:
    """契约：禁访单根彻底隐藏与直访 403、列表/树/筛选计数重算、历史跨根局部裁剪与脱敏、管理员全权通行。"""
    with _acl_app(tmp_path) as env:
        env.login_member()

        # 1. 列表与关键词搜索彻底隐藏禁访单根、未登记根与损坏无编号入口。
        listing = env.client.get("/api/datasets")
        assert listing.status_code == 200, listing.text
        body = listing.json()
        assert body["total"] == 3
        visible_ids = {item["dataset_id"] for item in body["items"]}
        assert visible_ids == {"ds-pub", "ds-mixed", "ds-planned"}
        mixed_item = next(item for item in body["items"] if item["dataset_id"] == "ds-mixed")
        mixed_entry_paths = {e["entry_path"] for e in mixed_item["entries"]}
        assert "按格式/mcap/ds_mixed" not in mixed_entry_paths
        assert "按格式/lerobot/3.0/ds_mixed" in mixed_entry_paths

        assert env.client.get("/api/datasets", params={"q": "ds_sec"}).json()["total"] == 0
        assert env.client.get("/api/datasets", params={"q": "SecretBot"}).json()["total"] == 0

        # 2. 浏览树与筛选项计数均基于可见子集重算。
        trees = env.client.get("/api/datasets/trees").json()["nodes"]
        task_root = next(node for node in trees if node["path"] == "按任务")
        assert task_root["dataset_count"] == 3
        assert task_root["entry_count"] == 3
        assert not any("mcap" in node["path"] or "secret_lab" in node["path"] for node in trees)

        filters = env.client.get("/api/datasets/filters").json()
        model_values = {opt["value"]: opt["count"] for opt in filters["robot_models"]}
        assert "SecretBot" not in model_values
        assert model_values["R1"] == 2
        fps_values = {opt["value"]: opt["count"] for opt in filters["fps"]}
        assert "60" not in fps_values
        assert fps_values["30"] == 2

        model_options = env.client.get("/api/robots/model-options").json()["items"]
        assert "SecretBot" not in model_options
        assert "R1" in model_options

        # 3. 直访禁访数据集、未登记数据集、损坏入口、跨根禁访侧格式入口全部 403。
        for forbidden_entry in (
            "按任务/ds_sec",
            "按任务/ds_unreg",
            "按任务/broken_orphan",
            "按格式/mcap/ds_mixed",
        ):
            assert (
                env.client.get(
                    "/api/datasets/detail", params={"entry_path": forbidden_entry}
                ).status_code
                == 403
            ), forbidden_entry
            assert (
                env.client.get(
                    "/api/datasets/subtasks", params={"entry_path": forbidden_entry}
                ).status_code
                == 403
            ), forbidden_entry

        # 4. 历史跨根数据集详情：局部裁剪链接/数据块并脱敏文档中的禁访根路径。
        mixed_resp = env.client.get(
            "/api/datasets/detail", params={"entry_path": "按任务/ds_mixed"}
        )
        assert mixed_resp.status_code == 200, mixed_resp.text
        mixed = mixed_resp.json()
        assert [link["name"] for link in mixed["links"]] == ["pub_link"]
        assert [src["source_id"] for src in mixed["sources"]] == ["src_mix_pub"]
        sec_dir_str = str(env.roots_dir / "sec")
        assert sec_dir_str not in mixed["original_paths"]["content"]
        assert sec_dir_str not in mixed["information"]["content"]
        assert REDACTED_PATH_LABEL in mixed["information"]["content"]
        orig_json = json.loads(mixed["original_paths"]["content"])
        assert len(orig_json["dataset_roots"]) == 1
        assert len(orig_json["links"]) == 1
        assert len(orig_json["sources"]) == 1

        # 5. 元信息编辑表单与重扫/大小统计拦截。
        assert (
            env.client.get(
                "/api/datasets/ds-sec/editable-fields", params={"document": "数据集信息.json"}
            ).status_code
            == 403
        )
        assert (
            env.client.get(
                "/api/datasets/ds-mixed/editable-fields", params={"document": "原始路径.json"}
            ).status_code
            == 403
        )
        assert env.client.post("/api/datasets/ds-sec/rescan").status_code == 403
        assert (
            env.client.post("/api/datasets/sizing", json={"dataset_id": "ds-sec"}).status_code
            == 403
        )

        # 6. 管理员全权通行，未裁剪。
        env.login_admin()
        admin_list = env.client.get("/api/datasets").json()
        assert admin_list["total"] == 6
        assert (
            env.client.get(
                "/api/datasets/detail", params={"entry_path": "按任务/ds_sec"}
            ).status_code
            == 200
        )
        admin_mixed = env.client.get(
            "/api/datasets/detail", params={"entry_path": "按任务/ds_mixed"}
        ).json()
        assert {link["name"] for link in admin_mixed["links"]} == {"pub_link", "sec_link"}
        assert sec_dir_str in admin_mixed["original_paths"]["content"]


def test_panel_and_lineage_isolation(tmp_path: Path) -> None:
    """契约：一致性面板过滤禁访根和禁访发现并重算总数；血缘上下游禁访邻居脱敏且不可编辑。"""
    with _acl_app(tmp_path) as env:
        with session_scope(env.engine) as session:
            # 面板发现：公开数据集 1 条、禁访数据集 2 条、损坏入口 1 条、全局禁访根 1 条。
            def _diag(
                rule: str, objs: tuple[DiagnosticObject, ...], actual: str
            ) -> dict[str, object]:
                return Diagnostic(
                    level=DiagnosticLevel.WARNING,
                    category=DiagnosticCategory.INPUT,
                    stage="扫描",
                    source="平台",
                    objects=objs,
                    rule=rule,
                    actual=actual,
                    expected="正常",
                    consequence="需关注",
                    next_step="检查",
                ).model_dump(mode="json")

            session.add_all(
                [
                    FindingRow(
                        owner_key="dataset:ds-pub",
                        group="disk",
                        severity="notice",
                        rule="LINK_CHECK",
                        scan_id=1,
                        total=1,
                        samples=[
                            _diag(
                                "LINK_CHECK",
                                (
                                    DiagnosticObject(key="dataset_id", value="ds-pub"),
                                    DiagnosticObject(key="storage_root", value="root_pub"),
                                ),
                                "公开提示",
                            )
                        ],
                    ),
                    FindingRow(
                        owner_key="dataset:ds-sec",
                        group="disk",
                        severity="notice",
                        rule="LINK_CHECK",
                        scan_id=1,
                        total=2,
                        samples=[
                            _diag(
                                "LINK_CHECK",
                                (
                                    DiagnosticObject(key="dataset_id", value="ds-sec"),
                                    DiagnosticObject(key="storage_root", value="root_sec"),
                                ),
                                "机密提示",
                            )
                        ],
                    ),
                    FindingRow(
                        owner_key="entry:按任务/broken_orphan",
                        group="json",
                        severity="notice",
                        rule="BAD_JSON",
                        scan_id=1,
                        total=1,
                        samples=[
                            _diag(
                                "BAD_JSON",
                                (DiagnosticObject(key="entry_path", value="按任务/broken_orphan"),),
                                "损坏入口提示",
                            )
                        ],
                    ),
                    FindingRow(
                        owner_key="global",
                        group="storage",
                        severity="notice",
                        rule="ROOT_OFFLINE",
                        scan_id=1,
                        total=1,
                        samples=[
                            _diag(
                                "ROOT_OFFLINE",
                                (DiagnosticObject(key="storage_root", value="root_sec"),),
                                "root_sec 离线",
                            )
                        ],
                    ),
                ]
            )
            # 血缘关系：ds-sec -> ds-pub（上游禁访）与 ds-pub -> ds-sec（下游禁访）。
            session.add_all(
                [
                    DatasetLineageRow(
                        dataset_id="ds-pub",
                        record_id=1,
                        ordinal=0,
                        input_dataset_id="ds-sec",
                        note="机密备注不应暴露",
                        removable=True,
                    ),
                    DatasetLineageRow(
                        dataset_id="ds-sec",
                        record_id=2,
                        ordinal=0,
                        input_dataset_id="ds-pub",
                        note="下游机密备注",
                        removable=False,
                    ),
                ]
            )

        env.login_member()
        panel = env.client.get("/api/datasets/panel")
        assert panel.status_code == 200, panel.text
        panel_data = panel.json()
        assert [r["name"] for r in panel_data["storage_roots"]] == ["root_pub"]
        assert len(panel_data["findings"]) == 1
        assert panel_data["findings"][0]["diagnostics"]["rule"] == "LINK_CHECK"
        assert panel_data["findings"][0]["diagnostics"]["total"] == 1
        assert (
            env.client.get("/api/datasets/panel", params={"dataset_id": "ds-sec"}).status_code
            == 403
        )

        # 血缘邻居脱敏验证。
        pub_detail = env.client.get(
            "/api/datasets/detail", params={"entry_path": "按任务/ds_pub"}
        ).json()
        upstream = pub_detail["lineage"]["upstream"]
        assert len(upstream) == 1
        assert upstream[0]["name"] == REDACTED_DATASET_LABEL
        assert upstream[0]["entry_path"] is None
        assert upstream[0]["note"] is None
        assert upstream[0]["removable"] is False
        downstream = pub_detail["lineage"]["downstream"]
        assert len(downstream) == 1
        assert downstream[0]["name"] == REDACTED_DATASET_LABEL
        assert downstream[0]["entry_path"] is None
        assert downstream[0]["note"] is None

        # 血缘编辑接口拦截：目标禁访、输入禁访、或删除关联禁访记录均 403。
        assert (
            env.client.post(
                "/api/navigation/lineage/preview",
                json={"dataset_id": "ds-sec", "action": "add", "input_dataset_ids": ["ds-pub"]},
            ).status_code
            == 403
        )
        assert (
            env.client.post(
                "/api/navigation/lineage/preview",
                json={"dataset_id": "ds-pub", "action": "add", "input_dataset_ids": ["ds-sec"]},
            ).status_code
            == 403
        )
        assert (
            env.client.post(
                "/api/navigation/lineage/preview",
                json={"dataset_id": "ds-pub", "action": "remove", "record_id": 1},
            ).status_code
            == 403
        )

        # 管理员看到完整面板与真实血缘名称。
        env.login_admin()
        admin_panel = env.client.get("/api/datasets/panel").json()
        assert {r["name"] for r in admin_panel["storage_roots"]} == {"root_pub", "root_sec"}
        admin_detail = env.client.get(
            "/api/datasets/detail", params={"entry_path": "按任务/ds_pub"}
        ).json()
        assert admin_detail["lineage"]["upstream"][0]["name"] == "ds_sec"
        assert admin_detail["lineage"]["upstream"][0]["removable"] is True


def test_file_viewer_dynamic_roots_and_acl(tmp_path: Path) -> None:
    """契约：原文件查看器动态读 DB 存储根热生效；禁访数据集与跨根禁访侧链接返回 403。"""
    with _acl_app(tmp_path) as env:
        env.login_member()
        # 启动 inspector.roots 为空，但因动态读取 DB storage_roots，可读根立即生效。
        ok_pub = env.client.get("/api/datasets/ds-pub/files", params={"link_name": "pub_link"})
        assert ok_pub.status_code == 200, ok_pub.text
        assert [item["name"] for item in ok_pub.json()["items"]] == ["hello.txt"]

        # 禁访数据集直接 403。
        assert (
            env.client.get(
                "/api/datasets/ds-sec/files", params={"link_name": "sec_link"}
            ).status_code
            == 403
        )
        # 历史跨根数据集：可读侧链接放行，禁访侧链接 403。
        ok_mix = env.client.get("/api/datasets/ds-mixed/files", params={"link_name": "pub_link"})
        assert ok_mix.status_code == 200, ok_mix.text
        assert (
            env.client.get(
                "/api/datasets/ds-mixed/files", params={"link_name": "sec_link"}
            ).status_code
            == 403
        )

        # 管理员可正常读取禁访根文件。
        env.login_admin()
        admin_sec = env.client.get("/api/datasets/ds-sec/files", params={"link_name": "sec_link"})
        assert admin_sec.status_code == 200, admin_sec.text
        assert [item["name"] for item in admin_sec.json()["items"]] == ["secret.txt"]


def test_navwrite_tool_runner_staging_and_jobs_isolation(tmp_path: Path) -> None:
    """契约：建链/新建/改指向/工具作业/暂存列表/作业列表详情日志取消重跑全链路隔离。"""
    with _acl_app(tmp_path) as env:
        pub_dir = env.roots_dir / "pub"
        sec_dir = env.roots_dir / "sec"

        # 管理员先提交 5 个作业：禁访根无输入下载工具、禁访数据集重扫、禁访工具运行、可写根无输入下载工具（模拟已终态）、公共数数作业。
        env.login_admin()
        sec_dl = env.client.post(
            "/api/jobs",
            json={
                "type_name": "tool_run",
                "parameters": {
                    "tool_id": "rdp-dl",
                    "params": {"repo": "org/secret_repo"},
                    "output_root": "root_sec",
                },
            },
        )
        assert sec_dl.status_code == 201, sec_dl.text
        sec_dl_id = sec_dl.json()["job_id"]

        sec_rescan = env.client.post("/api/datasets/ds-sec/rescan")
        assert sec_rescan.status_code == 201, sec_rescan.text
        sec_rescan_id = sec_rescan.json()["job_id"]

        sec_tool = env.client.post(
            "/api/jobs",
            json={
                "type_name": "tool_run",
                "parameters": {
                    "tool_id": "demo_tool",
                    "dataset_id": "ds-sec",
                    "output_root": "root_work",
                },
            },
        )
        assert sec_tool.status_code == 201, sec_tool.text
        sec_tool_id = sec_tool.json()["job_id"]

        work_dl = env.client.post(
            "/api/jobs",
            json={
                "type_name": "tool_run",
                "parameters": {
                    "tool_id": "rdp-dl",
                    "params": {"repo": "org/work_repo"},
                    "output_root": "root_work",
                },
            },
        )
        assert work_dl.status_code == 201, work_dl.text
        work_dl_id = work_dl.json()["job_id"]
        assert env.client.post(f"/api/jobs/{work_dl_id}/cancel").status_code == 200

        pub_count = env.client.post("/api/jobs/example", json={"steps": 1, "interval_ms": 0})
        assert pub_count.status_code == 201, pub_count.text
        pub_count_id = pub_count.json()["job_id"]

        # 切换到普通成员验证全部拦截点。
        env.login_member()

        # 1. 建链 / 新建 / 改指向 ACL。
        assert (
            env.client.post(
                "/api/datasets/link-previews",
                json={
                    "dataset_id": "ds-sec",
                    "link": {"name": "l1", "target_path": str(pub_dir / "ds_pub" / "raw")},
                },
            ).status_code
            == 403
        )
        assert (
            env.client.post(
                "/api/datasets/link-previews",
                json={
                    "dataset_id": "ds-pub",
                    "link": {"name": "l1", "target_path": str(sec_dir / "ds_sec" / "raw")},
                },
            ).status_code
            == 403
        )
        assert (
            env.client.post(
                "/api/datasets/creation-previews",
                json={
                    "dataset_name": "new_forbidden",
                    "data_origin": "真机采集",
                    "link": {"name": "l1", "target_path": str(sec_dir / "ds_sec" / "raw")},
                },
            ).status_code
            == 403
        )
        assert (
            env.client.post(
                "/api/datasets/repoint-previews",
                json={
                    "dataset_id": "ds-pub",
                    "old_prefix": str(pub_dir / "ds_pub"),
                    "new_prefix": str(sec_dir / "moved"),
                },
            ).status_code
            == 403
        )
        assert (
            env.client.post(
                "/api/datasets/repoint-previews",
                json={
                    "dataset_id": "ds-sec",
                    "old_prefix": str(pub_dir / "a"),
                    "new_prefix": str(pub_dir / "b"),
                },
            ).status_code
            == 403
        )

        # 2. 工具作业 ACL：禁访数据集/禁访路径/只读或禁访输出根均 403；可见数据集 + 可写输出根允许提交。
        for bad_tool_params in (
            {"tool_id": "demo_tool", "dataset_id": "ds-sec", "output_root": "root_work"},
            {
                "tool_id": "demo_tool",
                "input_path": str(sec_dir / "ds_sec" / "raw"),
                "output_root": "root_work",
            },
            {"tool_id": "demo_tool", "dataset_id": "ds-pub", "output_root": "root_pub"},
            {"tool_id": "demo_tool", "dataset_id": "ds-pub", "output_root": "root_sec"},
        ):
            assert (
                env.client.post(
                    "/api/jobs",
                    json={"type_name": "tool_run", "parameters": bad_tool_params},
                ).status_code
                == 403
            )
        assert (
            env.client.post(
                "/api/jobs",
                json={"type_name": "tool_ingest", "parameters": {"run_job_id": int(sec_tool_id)}},
            ).status_code
            == 403
        )
        ok_tool = env.client.post(
            "/api/jobs",
            json={
                "type_name": "tool_run",
                "parameters": {
                    "tool_id": "demo_tool",
                    "dataset_id": "ds-pub",
                    "output_root": "root_work",
                },
            },
        )
        assert ok_tool.status_code == 201, ok_tool.text

        # 3. 无输入下载工具（rdp-dl）与产物入库 ACL：无权根/只读根 403，有写权限根 201。
        for bad_root in ("root_sec", "root_pub"):
            assert (
                env.client.post(
                    "/api/jobs",
                    json={
                        "type_name": "tool_run",
                        "parameters": {
                            "tool_id": "rdp-dl",
                            "params": {"repo": "org/r"},
                            "output_root": bad_root,
                        },
                    },
                ).status_code
                == 403
            )
        assert (
            env.client.post(
                "/api/jobs",
                json={"type_name": "tool_ingest", "parameters": {"run_job_id": int(sec_dl_id)}},
            ).status_code
            == 403
        )
        ok_dl = env.client.post(
            "/api/jobs",
            json={
                "type_name": "tool_run",
                "parameters": {
                    "tool_id": "rdp-dl",
                    "params": {"repo": "org/member_repo"},
                    "output_root": "root_work",
                },
            },
        )
        assert ok_dl.status_code == 201, ok_dl.text

        # 5. 作业列表/详情/日志/取消/重跑彻底隔离。
        jobs_list = env.client.get("/api/jobs")
        assert jobs_list.status_code == 200, jobs_list.text
        returned_ids = {item["job_id"] for item in jobs_list.json()["items"]}
        assert sec_dl_id not in returned_ids
        assert sec_rescan_id not in returned_ids
        assert sec_tool_id not in returned_ids
        assert work_dl_id in returned_ids
        assert pub_count_id in returned_ids

        for hidden_id in (sec_dl_id, sec_rescan_id, sec_tool_id):
            assert env.client.get(f"/api/jobs/{hidden_id}").status_code == 403
            assert env.client.get(f"/api/jobs/{hidden_id}/log").status_code == 403
            assert env.client.post(f"/api/jobs/{hidden_id}/cancel").status_code == 403
            assert env.client.post(f"/api/jobs/{hidden_id}/resubmit").status_code == 403

        # 7. 管理员把成员对 root_work 由 read_write 降为 read 后：仍可查看历史作业，但重跑被 403 拦截！
        with session_scope(env.engine) as session:
            set_account_permissions(
                session,
                account_id=env.member_id,
                permissions={"root_work": StoragePermission.READ},
                updated_by_account_id=env.admin_id,
                now=T2,
            )
        assert env.client.get(f"/api/jobs/{work_dl_id}").status_code == 200
        assert env.client.post(f"/api/jobs/{work_dl_id}/resubmit").status_code == 403

        # 8. 管理员视角看到全部作业。
        env.login_admin()
        admin_jobs = {item["job_id"] for item in env.client.get("/api/jobs").json()["items"]}
        assert {sec_dl_id, sec_rescan_id, work_dl_id, pub_count_id} <= admin_jobs
        # 确认 accounts/jobs 状态正常无残留异常行。
        with session_scope(env.engine, read_only=True) as session:
            assert session.scalar(select(AccountRow).where(AccountRow.login_name == "member"))
            assert session.scalar(select(JobRow).where(JobRow.job_id == int(sec_dl_id)))
            assert (
                session.scalar(select(JobRow.state).where(JobRow.job_id == int(work_dl_id)))
                == JobState.CANCELLED.value
            )


def test_acl_hardening_cropped_link_inplace_cancel_errors_and_storage_filter(
    tmp_path: Path,
) -> None:
    """验证加固契约：跨根禁访 link_name 拦截、只读根禁原位改写、只读成员禁取消他人写作业、受限作业报错 403 与存储根筛选隔离。"""
    from rdp.infra.db.records import ErrorRecord, write_error

    with _acl_app(tmp_path) as env:
        work_dir = env.roots_dir / "work"
        (work_dir / "ds_work").mkdir(parents=True, exist_ok=True)

        env.login_admin()
        admin_sec_job = env.client.post(
            "/api/jobs",
            json={
                "type_name": "tool_run",
                "parameters": {
                    "tool_id": "rdp-dl",
                    "params": {"repo": "org/sec_err"},
                    "output_root": "root_sec",
                },
            },
        )
        assert admin_sec_job.status_code == 201
        sec_job_id = admin_sec_job.json()["job_id"]

        admin_work_job = env.client.post(
            "/api/jobs",
            json={
                "type_name": "tool_run",
                "parameters": {
                    "tool_id": "rdp-dl",
                    "params": {"repo": "org/admin_active"},
                    "output_root": "root_work",
                },
            },
        )
        assert admin_work_job.status_code == 201
        admin_work_job_id = admin_work_job.json()["job_id"]

        with session_scope(env.engine) as session:
            write_error(
                session,
                ErrorRecord(
                    error_id=sec_job_id,
                    occurred_at=T1,
                    category=DiagnosticCategory.DEFECT,
                    summary="涉密根内部错误",
                    report=f"Traceback on {env.roots_dir / 'sec' / 'secret_file'}",
                    source_kind="job",
                ),
            )

        env.login_member()
        # 1. 跨根裁剪数据集 ds-mixed：显式指定禁访侧 sec_link 被 403 拒绝，指定可读侧 pub_link 允许提交。
        assert (
            env.client.post(
                "/api/jobs",
                json={
                    "type_name": "tool_run",
                    "parameters": {
                        "tool_id": "demo_tool",
                        "dataset_id": "ds-mixed",
                        "link_name": "sec_link",
                        "output_root": "root_work",
                    },
                },
            ).status_code
            == 403
        )
        assert (
            env.client.post(
                "/api/jobs",
                json={
                    "type_name": "tool_run",
                    "parameters": {
                        "tool_id": "demo_tool",
                        "dataset_id": "ds-mixed",
                        "link_name": "pub_link",
                        "output_root": "root_work",
                    },
                },
            ).status_code
            == 201
        )

        # 2. 原位修改模式（fix_scalar / modifies_input）：对只读权限的 root_pub 拒绝 403，对具备写权限的 root_work 放行 201。
        assert (
            env.client.post(
                "/api/jobs",
                json={
                    "type_name": "tool_run",
                    "parameters": {
                        "tool_id": "demo_tool",
                        "mode": "fix_scalar",
                        "dataset_id": "ds-pub",
                        "output_root": "root_work",
                    },
                },
            ).status_code
            == 403
        )
        member_own_job = env.client.post(
            "/api/jobs",
            json={
                "type_name": "tool_run",
                "parameters": {
                    "tool_id": "demo_tool",
                    "mode": "fix_scalar",
                    "input_path": str(work_dir / "ds_work"),
                    "output_root": "root_work",
                },
            },
        )
        assert member_own_job.status_code == 201, member_own_job.text
        member_own_job_id = member_own_job.json()["job_id"]

        # 3. 报错详情接口对禁访根作业返回 403，不泄露堆栈与路径。
        assert env.client.get(f"/api/errors/{sec_job_id}").status_code == 403

        # 4. 将成员在 root_work 上的权限降为只读后：成员不可取消管理员写作业（403），但仍可取消本人提交的作业（200）。
        with session_scope(env.engine) as session:
            set_account_permissions(
                session,
                account_id=env.member_id,
                permissions={"root_work": StoragePermission.READ},
                updated_by_account_id=env.admin_id,
                now=T2,
            )
        assert env.client.post(f"/api/jobs/{admin_work_job_id}/cancel").status_code == 403
        assert env.client.post(f"/api/jobs/{member_own_job_id}/cancel").status_code == 200

        # 5. 按存储根筛选数据集：成员筛选可读根返回裁剪后存储根标签，筛选禁访根返回空集且候选不暴露 root_sec。
        filter_opts = env.client.get("/api/datasets/filters").json()
        root_opt_values = {opt["value"] for opt in filter_opts["storage_roots"]}
        assert "root_pub" in root_opt_values
        assert "root_sec" not in root_opt_values
        by_pub = env.client.get("/api/datasets", params={"storage_root": "root_pub"}).json()
        assert {row["dataset_id"] for row in by_pub["items"]} == {"ds-pub", "ds-mixed"}
        mixed_row = next(row for row in by_pub["items"] if row["dataset_id"] == "ds-mixed")
        assert mixed_row["storage_roots"] == ["root_pub"]
        by_sec = env.client.get("/api/datasets", params={"storage_root": "root_sec"}).json()
        assert by_sec["items"] == []

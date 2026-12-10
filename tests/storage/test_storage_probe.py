"""5 项只读存储路径探针、autofs 叠加识别、兄弟子目录挂载核验与宿主机挂载列表契约测试。

所有测试仅使用 tmp_path 与注入的系统边界回调，不访问宿主机真实挂载表或数据目录。
"""

import os
import stat
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Thread, current_thread
from typing import cast
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from rdp.infra.config import StorageRootConfig
from rdp.infra.storage import (
    DeviceNumber,
    MountInspector,
    OfflineReason,
    ProbeItemStatus,
    ProbeSystemAdapter,
    StorageAccessChecker,
    StorageConfig,
    detect_autofs_stacked,
    list_host_mounts,
    parse_mountinfo_entries,
    probe_storage_path,
    read_storage_root,
)

NOW = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
UUID_A = "11111111-2222-3333-4444-555555555555"
UUID_B = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def _mount_line(
    mount_point: Path,
    *,
    mount_id: int = 20,
    parent_id: int = 1,
    device: str = "8:1",
    mount_opts: str = "rw,relatime",
    filesystem: str = "ext4",
    source: str = "/dev/sdb1",
    super_opts: str = "rw",
) -> str:
    """合成标准 Linux mountinfo 记录行，不含真实系统状态。"""
    return (
        f"{mount_id} {parent_id} {device} / {mount_point} {mount_opts} "
        f"shared:1 - {filesystem} {source} {super_opts}\n"
    )


def test_storage_root_config_mount_point_validation(tmp_path: Path) -> None:
    """契约：mount_point 须为不含 .. 与 NUL 的绝对路径，且 path 必须位于 mount_point 之下或相等。"""
    nas = tmp_path / "nas"
    sub = nas / "rdp_datasets"
    cfg = StorageRootConfig(name="nas_ds", path=sub, mount_point=nas, nfs_export="10.0.0.2:/share")
    assert cfg.mount_point == nas

    for bad_mount in (
        Path("relative"),
        tmp_path / ".." / "nas",
        Path(str(tmp_path) + "/bad\x00"),
        tmp_path / "other_mount",
    ):
        with pytest.raises(ValidationError):
            StorageRootConfig(
                name="nas_ds", path=sub, mount_point=bad_mount, nfs_export="10.0.0.2:/share"
            )


def test_parse_mountinfo_entries_and_autofs_detection(tmp_path: Path) -> None:
    """契约：parse_mountinfo_entries 保留全部叠层行，detect_autofs_stacked 准确识别 autofs 与 automount。"""
    nas = tmp_path / "nas"
    clean = tmp_path / "clean"
    text = (
        _mount_line(nas, mount_id=30, device="0:40", filesystem="autofs", source="systemd-1")
        + _mount_line(
            nas,
            mount_id=31,
            device="0:41",
            mount_opts="ro,relatime",
            filesystem="nfs4",
            source="10.0.0.9:/export",
            super_opts="rw,vers=4.2",
        )
        + _mount_line(clean, mount_id=32, device="8:2", filesystem="ext4", source="/dev/sdc1")
    )
    entries = parse_mountinfo_entries(text)
    assert len(entries) == 3
    assert entries[1].is_read_only is True
    assert entries[2].is_read_only is False
    assert detect_autofs_stacked(entries, nas) is True
    assert detect_autofs_stacked(entries, clean) is False


def test_sibling_subdirectories_verify_ancestor_mount_point(tmp_path: Path) -> None:
    """契约：同 NAS 下的非嵌套兄弟子目录按祖先 mount_point 核验在线状态与来源匹配。"""
    nas = tmp_path / "nas"
    ds_dir = nas / "rdp_datasets"
    model_dir = nas / "rdp_models"
    ds_dir.mkdir(parents=True)
    model_dir.mkdir(parents=True)

    roots = (
        StorageRootConfig(
            name="nas_datasets",
            path=ds_dir,
            mount_point=nas,
            nfs_export="10.0.0.5:/platform",
            writable=True,
        ),
        StorageRootConfig(
            name="nas_models",
            path=model_dir,
            mount_point=nas,
            nfs_export="10.0.0.5:/platform",
            writable=True,
        ),
    )
    mount_text = _mount_line(nas, device="0:50", filesystem="nfs4", source="10.0.0.5:/platform")
    read = Mock(return_value=mount_text)
    inspector = MountInspector(roots, read, lambda _: None, lambda: NOW)

    statuses = inspector.inspect()
    assert all(item.online and item.reason is None for item in statuses)

    checker = StorageAccessChecker(inspector, StorageConfig(), read_storage_root)
    assert checker.check("nas_datasets", checkpoint=lambda: None).online is True
    assert checker.check("nas_models", checkpoint=lambda: None).online is True

    # 底层祖先挂载来源变化时，两个兄弟子目录均报告挂错了盘。
    read.return_value = _mount_line(nas, device="0:50", filesystem="nfs4", source="10.0.0.9:/wrong")
    assert all(item.reason is OfflineReason.SOURCE_MISMATCH for item in inspector.inspect())

    # 底层祖先未挂载时报告没挂载。
    read.return_value = ""
    assert all(item.reason is OfflineReason.NOT_MOUNTED for item in inspector.inspect())


def test_list_host_mounts_filters_virtual_and_maps_uuids(tmp_path: Path) -> None:
    """契约：list_host_mounts 过滤虚拟文件系统与系统根 /，列出 ext4/nfs/nfs4 并附 UUID、只读和 autofs 状态。"""
    disk = tmp_path / "disk1"
    nas = tmp_path / "nas1"
    text = (
        _mount_line(Path("/"), mount_id=1, device="8:0", filesystem="ext4", source="/dev/sda1")
        + _mount_line(Path("/proc"), mount_id=2, device="0:4", filesystem="proc", source="proc")
        + _mount_line(
            Path("/run/shm"), mount_id=3, device="0:5", filesystem="tmpfs", source="tmpfs"
        )
        + _mount_line(disk, mount_id=10, device="8:16", filesystem="ext4", source="/dev/sdb1")
        + _mount_line(nas, mount_id=11, device="0:40", filesystem="autofs", source="systemd-1")
        + _mount_line(
            nas,
            mount_id=12,
            device="0:41",
            mount_opts="ro",
            filesystem="nfs4",
            source="10.0.0.8:/share",
            super_opts="ro",
        )
    )
    mounts = list_host_mounts(
        read_mountinfo=lambda: text,
        device_uuid_map=lambda: {DeviceNumber(8, 16): UUID_A},
    )
    assert [item.mount_point for item in mounts] == sorted([disk, nas], key=str)
    by_mp = {item.mount_point: item for item in mounts}
    assert by_mp[disk].mount_kind == "ext4"
    assert by_mp[disk].uuid == UUID_A
    assert by_mp[disk].read_only is False
    assert by_mp[disk].is_autofs_stacked is False

    assert by_mp[nas].mount_kind == "nfs"
    assert by_mp[nas].nfs_export == "10.0.0.8:/share"
    assert by_mp[nas].read_only is True
    assert by_mp[nas].is_autofs_stacked is True


def test_probe_storage_path_readonly_and_five_checks_pass(tmp_path: Path) -> None:
    """契约：5 项探针对可写目录绝不创建任何临时文件，且准确识别外挂 ext4 与兄弟 NFS 子目录。"""
    disk = tmp_path / "ext4_disk"
    disk.mkdir()
    nas = tmp_path / "nas_share"
    nas_sub = nas / "rdp_models"
    nas_sub.mkdir(parents=True)

    mount_text = (
        _mount_line(Path("/"), mount_id=1, device="8:0", filesystem="ext4", source="/dev/sda1")
        + _mount_line(disk, mount_id=2, device="8:16", filesystem="ext4", source="/dev/sdb1")
        + _mount_line(nas, mount_id=3, device="0:50", filesystem="nfs4", source="10.0.0.5:/share")
    )
    adapter = ProbeSystemAdapter(
        read_mountinfo=lambda: mount_text,
        device_uuid_map=lambda: {DeviceNumber(8, 16): UUID_A},
    )

    ext4_result = probe_storage_path(
        disk, writable=True, existing_roots=(), adapter=adapter, nav_root=tmp_path / "nav"
    )
    assert ext4_result.overall_status == "pass"
    assert ext4_result.can_submit is True
    assert ext4_result.mount_kind == "ext4"
    assert ext4_result.uuid == UUID_A
    assert ext4_result.mount_point == disk
    assert ext4_result.is_subdirectory is False
    assert ext4_result.requires_local_dir_ack is False
    assert [item.key for item in ext4_result.checks] == [
        "exists",
        "mount_identity",
        "mount_health",
        "writable",
        "path_conflict",
    ]
    assert all(item.status is ProbeItemStatus.PASS for item in ext4_result.checks)
    # 强断言：只读探针绝对不向目标目录写入或残留任何文件。
    assert list(disk.iterdir()) == []

    # 兄弟子目录应继承祖先 NFS 挂载点并标记 is_subdirectory=True。
    existing_sibling = StorageRootConfig(
        name="nas_ds",
        path=nas / "rdp_datasets",
        mount_point=nas,
        nfs_export="10.0.0.5:/share",
    )
    nfs_result = probe_storage_path(
        nas_sub,
        writable=False,
        existing_roots=(existing_sibling,),
        adapter=adapter,
        nav_root=tmp_path / "nav",
    )
    assert nfs_result.overall_status == "pass"
    assert nfs_result.mount_kind == "nfs"
    assert nfs_result.mount_point == nas
    assert nfs_result.nfs_export == "10.0.0.5:/share"
    assert nfs_result.is_subdirectory is True
    by_key = {item.key: item for item in nfs_result.checks}
    assert by_key["writable"].status is ProbeItemStatus.SKIP
    assert list(nas_sub.iterdir()) == []


def test_probe_storage_path_warns_local_and_autofs_and_fails_ro_and_conflicts(
    tmp_path: Path,
) -> None:
    """契约：系统盘目录标黄且要求确认；autofs 标黄；ro/无写权限/嵌套/导航层重合标红阻断。"""
    local_dir = tmp_path / "local_data"
    local_dir.mkdir()
    ro_nas = tmp_path / "ro_nas"
    ro_nas.mkdir()
    nav = tmp_path / "nav"
    nav.mkdir()
    existing_dir = tmp_path / "existing_root"
    existing_dir.mkdir()
    nested_child = existing_dir / "nested"
    nested_child.mkdir()

    mount_text = (
        _mount_line(Path("/"), mount_id=1, device="8:0", filesystem="ext4", source="/dev/sda1")
        + _mount_line(ro_nas, mount_id=2, device="0:40", filesystem="autofs", source="systemd-1")
        + _mount_line(
            ro_nas,
            mount_id=3,
            device="0:41",
            mount_opts="ro",
            filesystem="nfs4",
            source="10.0.0.7:/readonly",
            super_opts="ro",
        )
    )
    adapter = ProbeSystemAdapter(read_mountinfo=lambda: mount_text, device_uuid_map=lambda: {})

    # 1. 系统盘普通目录 -> warn + requires_local_dir_ack
    local_res = probe_storage_path(
        local_dir, writable=False, existing_roots=(), adapter=adapter, nav_root=nav
    )
    assert local_res.overall_status == "warn"
    assert local_res.requires_local_dir_ack is True
    assert local_res.can_submit is True
    assert {c.key: c.status for c in local_res.checks}["mount_identity"] is ProbeItemStatus.WARN

    # 2. ro 挂载 + autofs + writable=True -> mount_health=WARN, writable=FAIL
    ro_res = probe_storage_path(
        ro_nas, writable=True, existing_roots=(), adapter=adapter, nav_root=nav
    )
    assert ro_res.is_autofs_stacked is True
    assert ro_res.is_read_only_mount is True
    assert ro_res.overall_status == "fail"
    assert ro_res.can_submit is False
    ro_map = {c.key: c.status for c in ro_res.checks}
    assert ro_map["mount_health"] is ProbeItemStatus.WARN
    assert ro_map["writable"] is ProbeItemStatus.FAIL

    # 3. 无 os.access W_OK 权限 -> writable=FAIL
    no_write_adapter = ProbeSystemAdapter(
        read_mountinfo=lambda: _mount_line(
            local_dir, mount_id=4, device="8:9", filesystem="ext4", source="/dev/sdd1"
        ),
        device_uuid_map=lambda: {DeviceNumber(8, 9): UUID_B},
        access_writable=lambda _p: False,
    )
    nw_res = probe_storage_path(
        local_dir, writable=True, existing_roots=(), adapter=no_write_adapter, nav_root=nav
    )
    assert {c.key: c.status for c in nw_res.checks}["writable"] is ProbeItemStatus.FAIL

    # 4. 父子嵌套、重复路径与导航层重合 -> path_conflict=FAIL
    existing_cfg = StorageRootConfig(name="old_root", path=existing_dir)
    nested_res = probe_storage_path(
        nested_child, writable=False, existing_roots=(existing_cfg,), adapter=adapter, nav_root=nav
    )
    assert {c.key: c.status for c in nested_res.checks}["path_conflict"] is ProbeItemStatus.FAIL

    nav_res = probe_storage_path(
        nav / "sub", writable=False, existing_roots=(), adapter=adapter, nav_root=nav
    )
    assert {c.key: c.status for c in nav_res.checks}["path_conflict"] is ProbeItemStatus.FAIL

    # 5. 编辑自身时 exclude_root_name 跳过自冲突。
    self_edit = probe_storage_path(
        existing_dir,
        writable=False,
        existing_roots=(existing_cfg,),
        adapter=adapter,
        nav_root=nav,
        exclude_root_name="old_root",
    )
    assert {c.key: c.status for c in self_edit.checks}["path_conflict"] is ProbeItemStatus.PASS


def test_probe_storage_path_timeout_protection(tmp_path: Path) -> None:
    """契约：目录 stat 阻塞超过超时预算时及时返回 FAIL，不挂死调用线程。"""
    target = tmp_path / "hung_nfs"
    release = Event()
    threads: list[Thread] = []

    def blocked_stat(_path: Path) -> os.stat_result:
        threads.append(current_thread())
        assert release.wait(2.0)
        return cast(os.stat_result, Mock(st_mode=stat.S_IFDIR))

    adapter = ProbeSystemAdapter(
        read_mountinfo=lambda: _mount_line(
            target, device="0:60", filesystem="nfs4", source="10.0.0.9:/hung"
        ),
        device_uuid_map=lambda: {},
        stat_path=blocked_stat,
    )
    try:
        result = probe_storage_path(
            target,
            writable=True,
            existing_roots=(),
            adapter=adapter,
            timeout_s=0.05,
        )
        assert result.overall_status == "fail"
        assert result.can_submit is False
        statuses = {item.key: item.status for item in result.checks}
        assert statuses["exists"] is ProbeItemStatus.FAIL
        assert statuses["mount_health"] is ProbeItemStatus.FAIL
        assert statuses["writable"] is ProbeItemStatus.FAIL
    finally:
        release.set()
        for thread in threads:
            thread.join(1.0)
            assert not thread.is_alive()


def test_probe_storage_path_timeout_caps_in_flight_thread_and_recovers(tmp_path: Path) -> None:
    """回归契约：挂载探测路径阻塞超时时重复调用不累积在途线程，原线程释放后恢复探测。"""
    target = tmp_path / "hung_nfs_dedup"
    entered = Event()
    release = Event()
    threads: list[Thread] = []
    calls = 0

    def flaky_stat(_path: Path) -> os.stat_result:
        nonlocal calls
        calls += 1
        threads.append(current_thread())
        if not release.is_set():
            entered.set()
            assert release.wait(3.0)
        return cast(os.stat_result, Mock(st_mode=stat.S_IFDIR))

    adapter = ProbeSystemAdapter(
        read_mountinfo=lambda: _mount_line(
            target, device="0:60", filesystem="nfs4", source="10.0.0.9:/hung"
        ),
        device_uuid_map=lambda: {},
        stat_path=flaky_stat,
        access_writable=lambda _p: True,
    )
    try:
        first = probe_storage_path(
            target, writable=False, existing_roots=(), adapter=adapter, timeout_s=0.05
        )
        assert entered.wait(1.0)
        assert first.overall_status == "fail"

        second = probe_storage_path(
            target, writable=False, existing_roots=(), adapter=adapter, timeout_s=0.05
        )
        assert second.overall_status == "fail"
        assert calls == 1
        assert len(threads) == 1 and threads[0].is_alive()

        release.set()
        threads[0].join(1.0)
        assert not threads[0].is_alive()

        recovered = probe_storage_path(
            target, writable=False, existing_roots=(), adapter=adapter, timeout_s=0.5
        )
        assert recovered.overall_status == "pass"
        assert calls == 2
    finally:
        release.set()
        for thread in threads:
            thread.join(1.0)
            assert not thread.is_alive()

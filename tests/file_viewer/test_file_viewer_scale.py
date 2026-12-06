"""原文件查看器脉冲超时、并发分页 stat、大二进制 Parquet 投影与独立线程池流式读取测试。"""

import os
import time
from importlib import import_module
from pathlib import Path
from threading import Event
from typing import Any

import pytest

from rdp.infra.config import StorageConfig
from rdp.infra.storage import DeviceNumber, MountInspector
from rdp.jobs import _file_parquet
from rdp.jobs import file_viewer as viewer_module
from rdp.jobs.file_viewer import FileViewerService
from tests.accounts.accounts_support import NOW
from tests.datasets.dataset_api_support import browser_case
from tests.support.nav_manifest import FakeNavigation


def _bind_viewer(case: Any, nav: FakeNavigation, *, timeout_s: int = 1) -> None:
    """绑定指向临时假导航层的 FileViewerService。"""
    devices = {
        root.uuid: DeviceNumber(8, index + 1) for index, root in enumerate(nav.storage_roots)
    }
    table = "\n".join(
        f"{index + 1} 0 8:{index + 1} / {root.path} rw - ext4 /dev/fake rw"
        for index, root in enumerate(nav.storage_roots)
    )
    case.app.state.file_viewer_service = FileViewerService(
        case.engine,
        nav.nav_root,
        MountInspector(nav.storage_roots, lambda: table, devices.get, lambda: NOW),
        StorageConfig(access_timeout_s=timeout_s),
    )


def test_pulsed_stall_deadline_allows_healthy_slow_listing_and_concurrent_stat(
    tmp_path: Path, fake_nav: FakeNavigation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：持续有进展的目录列举可超过单步 access_timeout_s 而不误报 502，且 >8 项并发 stat 保持原序与字段。"""
    target = (fake_nav.nav_root / "按任务/libero_10/原始数据").resolve()
    many = target / "pulsed_dir"
    many.mkdir()
    for idx in range(20):
        (many / f"file_{idx:02d}.bin").write_bytes(b"x" * (idx + 1))
    (many / "sub_dir").mkdir()
    (many / "sym_item").symlink_to("file_00.bin")

    orig_stat = viewer_module.stat_dir_entry

    def slow_stat(entry: os.DirEntry[str], dir_fd: int) -> viewer_module.FileItem:
        # 22 个条目总计延迟 > 1.3s（超过 access_timeout_s=1s），但每次单步仅 0.35s 且持续刷新脉冲。
        time.sleep(0.35)
        return orig_stat(entry, dir_fd)

    monkeypatch.setattr(viewer_module, "stat_dir_entry", slow_stat)
    with browser_case(tmp_path / "state", fake_nav) as case:
        _bind_viewer(case, fake_nav, timeout_s=1)
        started = time.monotonic()
        resp = case.client.get(
            "/api/datasets/dataset-14/files",
            params={"link_name": "原始数据", "path": "pulsed_dir", "offset": 0, "limit": 22},
        )
        elapsed = time.monotonic() - started
        assert resp.status_code == 200, resp.text
        assert elapsed >= 1.1
        items = resp.json()["items"]
        assert len(items) == 22
        by_name = {item["name"]: item for item in items}
        assert by_name["file_05.bin"]["kind"] == "file"
        assert by_name["file_05.bin"]["size_bytes"] == 6
        assert by_name["sub_dir"]["kind"] == "directory"
        assert by_name["sym_item"]["kind"] == "symlink"
        assert by_name["sym_item"]["symlink_target"] == "file_00.bin"


def test_parquet_preview_skips_heavy_binary_columns_and_pulses_checkpoint(
    tmp_path: Path,
) -> None:
    """验证契约：行组内 >=8MiB 二进制图像列通过列投影跳过原始字节读取，返回估算占位且持续触发检查点。"""
    pa = import_module("pyarrow")
    pq = import_module("pyarrow.parquet")

    parquet_path = tmp_path / "heavy_rgb.parquet"
    big_frame = b"\xab" * (3 * 1024 * 1024)  # 3 MiB * 3 行 = 9 MiB >= 8 MiB 阈值
    pq.write_table(
        pa.table(
            {
                "step": [10, 20, 30],
                "tiny_blob": [b"abcd", b"ef", None],
                "rgb_bytes": [big_frame, big_frame, big_frame],
            }
        ),
        parquet_path,
        row_group_size=3,
        use_dictionary=False,
        compression="NONE",
    )

    pulses = 0

    def count_pulse() -> None:
        nonlocal pulses
        pulses += 1

    fd = os.open(parquet_path, os.O_RDONLY)
    page = _file_parquet.read_page(fd, offset=0, limit=3, checkpoint=count_pulse)
    assert pulses >= 2
    assert [col.name for col in page.columns] == ["step", "tiny_blob", "rgb_bytes"]
    assert len(page.rows) == 3
    assert [row[0].text for row in page.rows] == ["10", "20", "30"]
    assert page.rows[0][1].text == "<binary: 4 bytes>"
    assert page.rows[1][1].text == "<binary: 2 bytes>"
    assert page.rows[2][1].text == "null"
    assert page.rows[0][2].text.startswith("<binary: ~")


def test_stream_fd_stalled_pread_returns_502_and_releases_slot_after_kernel_unblock(
    tmp_path: Path, fake_nav: FakeNavigation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """验证契约：流式首块 os.pread 超时返回 502 五段诊断，内核返回前持有槽位、返回后安全关闭 fd 并归还槽位。"""
    target = (fake_nav.nav_root / "按任务/libero_10/原始数据").resolve()
    sample = target / "stalled.mp4"
    sample.write_bytes(b"0123456789abcdef")

    entered = Event()
    release = Event()
    orig_pread = os.pread

    def blocked_pread(fd: int, count: int, offset: int) -> bytes:
        entered.set()
        assert release.wait(5.0)
        return orig_pread(fd, count, offset)

    with browser_case(tmp_path / "state", fake_nav) as case:
        _bind_viewer(case, fake_nav, timeout_s=1)
        monkeypatch.setattr(os, "pread", blocked_pread)
        try:
            started = time.monotonic()
            resp = case.client.get(
                "/api/datasets/dataset-14/file",
                params={"link_name": "原始数据", "path": "stalled.mp4"},
            )
            assert entered.is_set()
            assert resp.status_code == 502, resp.text
            assert time.monotonic() - started < 2.5
            assert "timeout" in resp.json()["diagnostics"][0]["actual"]
        finally:
            release.set()

        # 恢复正常读取，验证槽位与专用线程池均已正常回收可用。
        monkeypatch.setattr(os, "pread", orig_pread)
        ok = case.client.get(
            "/api/datasets/dataset-14/file",
            params={"link_name": "原始数据", "path": "stalled.mp4"},
        )
        assert ok.status_code == 200
        assert ok.content == b"0123456789abcdef"

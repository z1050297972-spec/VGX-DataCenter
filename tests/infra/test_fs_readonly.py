"""公共 NFSv3 容错只读工具（rdp.infra.fs_readonly）契约测试。"""

import errno
import os
from pathlib import Path

import pytest

from rdp.infra import fs_readonly
from rdp.jobs.datasets import _readonly


def test_open_fd_falls_back_on_eperm_and_preserves_content(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：无属主权限遇 O_NOATIME 的 EPERM 时回退普通只读打开，不修改文件内容。"""
    sample = tmp_path / "info.json"
    sample.write_bytes(b'{"fps": 30}\n')
    seen_flags: list[int] = []
    real_open = os.open

    def fake_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        if dir_fd is None and Path(os.fsdecode(path)) == sample:
            seen_flags.append(flags)
            if flags & os.O_NOATIME:
                raise PermissionError(errno.EPERM, "Operation not permitted")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", fake_open)
    with fs_readonly.open_file(sample, retry_delays=(0.0,)) as stream:
        assert stream.read() == b'{"fps": 30}\n'
    assert len(seen_flags) == 2
    assert bool(seen_flags[0] & os.O_NOATIME)
    assert not bool(seen_flags[1] & os.O_NOATIME)


def test_open_fd_refreshes_parent_cache_and_retries_on_cold_eacces(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：遇 NFSv3 冷 LOOKUP 的 EACCES 时驱逐父目录页缓存、scandir+lstat 并退避重试成功。"""
    sample = tmp_path / "meta" / "info.json"
    sample.parent.mkdir()
    sample.write_bytes(b"ok\n")

    refreshed_dirs: list[Path] = []
    real_refresh = fs_readonly.refresh_directory_cache

    def spy_refresh(directory: Path) -> None:
        refreshed_dirs.append(directory)
        real_refresh(directory)

    real_open = os.open
    attempts = 0

    def flaky_open(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal attempts
        if dir_fd is None and Path(os.fsdecode(path)) == sample and attempts < 2:
            attempts += 1
            raise PermissionError(errno.EACCES, "simulated NFSv3 cold lookup 0o000")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(fs_readonly, "refresh_directory_cache", spy_refresh)
    monkeypatch.setattr(os, "open", flaky_open)
    assert fs_readonly.read_bytes_limited(sample, max_bytes=64, retry_delays=(0.0, 0.0)) == b"ok\n"
    assert refreshed_dirs == [sample.parent, sample.parent]


def test_open_fd_rejects_terminal_symlink(tmp_path: Path) -> None:
    """契约：open_fd 使用 O_NOFOLLOW，绝不跟随末级软链接。"""
    target = tmp_path / "real.txt"
    target.write_text("secret", encoding="utf-8")
    link = tmp_path / "link.txt"
    link.symlink_to(target)
    with pytest.raises(OSError) as caught:
        fs_readonly.open_fd(link, retry_delays=())
    assert caught.value.errno == errno.ELOOP


def test_read_bytes_limited_and_scan_directory(tmp_path: Path) -> None:
    """契约：read_bytes_limited 超过上限报 ValueError；scan_directory 正常枚举目录项。"""
    sample = tmp_path / "big.bin"
    sample.write_bytes(b"0123456789")
    assert fs_readonly.read_bytes_limited(sample, max_bytes=10) == b"0123456789"
    with pytest.raises(ValueError, match="超过上限"):
        fs_readonly.read_bytes_limited(sample, max_bytes=9)
    with pytest.raises(ValueError, match="max_bytes"):
        fs_readonly.read_bytes_limited(sample, max_bytes=-1)

    with fs_readonly.scan_directory(tmp_path) as entries:
        names = [entry.name for entry in entries]
    assert names == ["big.bin"]


def test_is_nfs_transient_stderr_and_datasets_readonly_reexport(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：识别 NFSv3 瞬时权限/陈旧句柄 stderr；datasets._readonly 无缝复用基础层并尊重模块级退避表。"""
    assert fs_readonly.is_nfs_transient_stderr(b"foo.mp4: Permission denied")
    assert fs_readonly.is_nfs_transient_stderr("Stale file handle")
    assert not fs_readonly.is_nfs_transient_stderr("Invalid data found when processing input")
    assert not fs_readonly.is_nfs_transient_stderr(None)

    assert _readonly.evict_directory_cache is fs_readonly.evict_directory_cache
    assert _readonly.refresh_directory_cache is fs_readonly.refresh_directory_cache

    target = tmp_path / "denied.json"
    target.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(_readonly, "_RETRY_DELAYS", (0.0,))
    real_open = os.open
    calls = 0

    def always_eacces(
        path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal calls
        if dir_fd is None and Path(os.fsdecode(path)) == target:
            calls += 1
            raise PermissionError(errno.EACCES, "denied")
        return real_open(path, flags, mode, dir_fd=dir_fd)

    monkeypatch.setattr(os, "open", always_eacces)
    with pytest.raises(PermissionError):
        _readonly.open_fd(target)
    # 1 次首次尝试 + 1 次退避重试（由 _readonly._RETRY_DELAYS 长度决定）
    assert calls == 2

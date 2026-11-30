"""真实扫描atime回归：只替换打开系统调用，验证标志与EPERM回退，不测真实挂载行为。"""

import errno
import os
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from tests.datasets.datasets_execution_support import dataset_case
from tests.datasets.datasets_storage_support import enable_storage, scan
from tests.support.nav_manifest import FakeNavigation


def test_storage_opens_request_noatime(
    tmp_path: Path, fake_nav: FakeNavigation, monkeypatch: pytest.MonkeyPatch
) -> None:
    """存储文件和目录打开均请求O_NOATIME，扫描结果仍可发布。"""
    original = os.open
    observed: list[tuple[str, int]] = []
    roots = tuple(root.path for root in fake_nav.storage_roots)

    def opened(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if isinstance(path, (str, Path)) and any(Path(path).is_relative_to(root) for root in roots):
            observed.append((str(path), flags))
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", opened)
    with dataset_case(tmp_path / "state", fake_nav) as case:
        enable_storage(case)
        scan(case)
    assert observed
    assert any(path.endswith("info.json") for path, _ in observed)
    assert any(flags & os.O_DIRECTORY for _, flags in observed)
    assert all(flags & os.O_NOATIME for _, flags in observed)


def test_noatime_eperm_falls_back(
    tmp_path: Path,
    fake_nav: FakeNavigation,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """无CAP_FOWNER时EPERM只回退一次普通打开，文件和目录均不报错、不刷日志。"""
    original = os.open
    attempted: list[tuple[str, int]] = []
    roots = tuple(root.path for root in fake_nav.storage_roots)

    def opened(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if isinstance(path, (str, Path)) and any(Path(path).is_relative_to(root) for root in roots):
            attempted.append((str(path), flags))
            if flags & os.O_NOATIME:
                raise PermissionError(errno.EPERM, "fixture owner mismatch")
        return original(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", opened)
    with dataset_case(tmp_path / "state", fake_nav) as case:
        enable_storage(case)
        result = scan(case)
        assert (
            next(item for item in result.sources if item.entry_path == "按任务/libero_10").fps == 20
        )
    assert attempted and len(attempted) % 2 == 0
    for first, retry in zip(attempted[::2], attempted[1::2], strict=True):
        assert first[0] == retry[0] and first[1] ^ retry[1] == os.O_NOATIME
    assert not any(
        "EPERM" in record.message or "fixture owner" in record.message for record in caplog.records
    )


def test_eacces_evicts_parent_cache_before_readdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """绿联 NAS NFSv3 冷 LOOKUP 遇 EACCES 时，先 POSIX_FADV_DONTNEED 驱逐父目录页缓存再 scandir+lstat 刷新属性并重试。"""
    from rdp.jobs.datasets import _readonly

    target = tmp_path / "sample.bin"
    target.write_bytes(b"ok")
    events: list[str] = []
    real_open = os.open
    real_fadvise = os.posix_fadvise
    real_scandir = os.scandir
    fail_once = {"done": False}

    def fake_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        if Path(path) == target and not fail_once["done"]:
            fail_once["done"] = True
            raise PermissionError(errno.EACCES, "simulated nfsv3 cold lookup 0000")
        return real_open(path, flags, *args, **kwargs)

    def fake_fadvise(fd: int, offset: int, length: int, advice: int) -> None:
        if advice == os.POSIX_FADV_DONTNEED:
            events.append("fadvise")
        real_fadvise(fd, offset, length, advice)

    class Entry:
        """跟踪每项属性刷新，保证遍历不会退化成普通 READDIR。"""

        def __init__(self, entry: os.DirEntry[str]) -> None:
            self.entry = entry

        def stat(self, *, follow_symlinks: bool) -> os.stat_result:
            events.append("lstat")
            assert follow_symlinks is False
            return self.entry.stat(follow_symlinks=follow_symlinks)

    @contextmanager
    def fake_scandir(path: Any) -> Generator[Iterator[Entry]]:
        assert path == tmp_path
        events.append("scandir")
        with real_scandir(path) as entries:
            yield (Entry(entry) for entry in entries)

    monkeypatch.setattr(os, "open", fake_open)
    monkeypatch.setattr(os, "posix_fadvise", fake_fadvise)
    monkeypatch.setattr(os, "scandir", fake_scandir)
    monkeypatch.setattr(_readonly, "_RETRY_DELAYS", (0.0,))
    with _readonly.open_file(target) as stream:
        assert stream.read() == b"ok"
    assert events == ["fadvise", "scandir", "lstat"]

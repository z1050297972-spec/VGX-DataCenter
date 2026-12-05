"""跨进程导航层写锁契约测试（M0-B）。

验证同一 nav_root 下两个独立 NavigationWriter 实例以及真实子进程之间的 flock 互斥、
不同 nav_root 互不阻塞、符号链接归并到同一锁文件以及 /run/user 不可用时的临时目录回退。
"""

import fcntl
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from rdp.infra.diagnostics import ConflictError
from rdp.jobs import policy
from rdp.jobs.navigation import NavigationWriter, navigation_lock_path
from rdp.jobs.types import JobClock
from tests.jobs.jobs_progress_support import reporter_context
from tests.jobs.jobs_storage_support import NOW


def _clock() -> JobClock:
    """返回基于真实 monotonic 的测试时钟，确保轮询超时和并发等待真实推进。"""
    return JobClock(lambda: NOW, time.monotonic)


def test_navigation_lock_path_uses_realpath_and_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：相同真实路径（含软链接指向同一目录）映射同一锁文件；/run/user 不可用时回退临时目录。"""
    nav_a = tmp_path / "nav_a"
    nav_b = tmp_path / "nav_b"
    nav_a.mkdir()
    nav_b.mkdir()
    nav_alias = tmp_path / "nav_alias"
    nav_alias.symlink_to(nav_a)

    assert navigation_lock_path(nav_a) == navigation_lock_path(nav_alias)
    assert navigation_lock_path(nav_a) != navigation_lock_path(nav_b)
    assert navigation_lock_path(nav_a).name.startswith("rdp-nav-")
    assert navigation_lock_path(nav_a).name.endswith(".lock")

    # 模拟 /run/user/<uid> 不可写，验证自动回退系统临时目录。
    def _deny_access(*_args: object, **_kwargs: object) -> bool:
        return False

    monkeypatch.setattr(os, "access", _deny_access)
    fallback = navigation_lock_path(nav_a)
    assert fallback.parent == Path(tempfile.gettempdir())


def test_two_independent_writers_serialize_on_same_nav_root(tmp_path: Path) -> None:
    """契约：同一 nav_root 的两个独立 NavigationWriter 实例通过跨进程锁文件严格互斥，保护区不重叠。"""
    nav_root = tmp_path / "shared_nav"
    nav_root.mkdir()
    writer_a = NavigationWriter(nav_root=nav_root)
    writer_b = NavigationWriter(nav_root=nav_root)
    assert writer_a.lock_path is not None and writer_a.lock_path == writer_b.lock_path

    entered_a = threading.Event()
    release_a = threading.Event()
    events: list[str] = []
    errors: list[BaseException] = []

    def run_a() -> None:
        try:
            with reporter_context(tmp_path / "state_a", _clock(), job_id=101) as (
                reporter,
                _engine,
                _signals,
                _path,
            ):

                def write_a() -> str:
                    events.append("a:enter")
                    entered_a.set()
                    assert release_a.wait(3.0)
                    events.append("a:exit")
                    return "ok-a"

                assert writer_a.run(reporter, lambda: None, write_a) == "ok-a"
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    def run_b() -> None:
        try:
            with reporter_context(tmp_path / "state_b", _clock(), job_id=102) as (
                reporter,
                _engine,
                _signals,
                _path,
            ):

                def write_b() -> str:
                    events.append("b:enter")
                    events.append("b:exit")
                    return "ok-b"

                assert writer_b.run(reporter, lambda: None, write_b) == "ok-b"
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    thread_a = threading.Thread(target=run_a)
    thread_b = threading.Thread(target=run_b)
    thread_a.start()
    assert entered_a.wait(2.0)

    thread_b.start()
    # 给 B 充分时间完成多轮 flock 非阻塞轮询，确认在 A 放锁前绝不会进入保护区。
    time.sleep(0.15)
    assert events == ["a:enter"]

    release_a.set()
    thread_a.join(timeout=3.0)
    thread_b.join(timeout=3.0)
    assert not thread_a.is_alive() and not thread_b.is_alive()
    assert errors == []
    assert events == ["a:enter", "a:exit", "b:enter", "b:exit"]


def test_different_nav_roots_do_not_block_each_other(tmp_path: Path) -> None:
    """契约：指向不同 nav_root 的两个 NavigationWriter 锁文件独立，可并行进入写保护区。"""
    nav_1 = tmp_path / "nav_1"
    nav_2 = tmp_path / "nav_2"
    nav_1.mkdir()
    nav_2.mkdir()
    writer_1 = NavigationWriter(nav_root=nav_1)
    writer_2 = NavigationWriter(nav_root=nav_2)
    assert writer_1.lock_path != writer_2.lock_path

    entered_1 = threading.Event()
    release_1 = threading.Event()
    errors: list[BaseException] = []

    def hold_1() -> None:
        try:
            with reporter_context(tmp_path / "s1", _clock(), job_id=201) as (
                reporter,
                _engine,
                _signals,
                _path,
            ):

                def write_1() -> None:
                    entered_1.set()
                    assert release_1.wait(3.0)

                writer_1.run(reporter, lambda: None, write_1)
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    holder = threading.Thread(target=hold_1)
    holder.start()
    assert entered_1.wait(2.0)
    try:
        with reporter_context(tmp_path / "s2", _clock(), job_id=202) as (
            reporter,
            _engine,
            _signals,
            _path,
        ):
            assert writer_2.run(reporter, lambda: None, lambda: "unblocked") == "unblocked"
    finally:
        release_1.set()
        holder.join(timeout=3.0)
    assert errors == []


def test_cross_process_flock_blocks_and_times_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：真实子进程持有锁文件时，本进程 NavigationWriter 无法越锁，超时报 ConflictError 且带锁路径。"""
    nav_root = tmp_path / "nav_proc"
    nav_root.mkdir()
    writer = NavigationWriter(nav_root=nav_root)
    assert writer.lock_path is not None

    monkeypatch.setattr(policy, "NAVIGATION_LOCK_TIMEOUT_S", 0.2)
    monkeypatch.setattr(policy, "NAVIGATION_LOCK_POLL_S", 0.02)

    helper_script = (
        "import fcntl, os, sys; "
        "fd = os.open(sys.argv[1], os.O_RDWR | os.O_CREAT, 0o600); "
        "fcntl.flock(fd, fcntl.LOCK_EX); "
        "sys.stdout.write('LOCKED\\n'); sys.stdout.flush(); "
        "sys.stdin.readline(); "
        "fcntl.flock(fd, fcntl.LOCK_UN); os.close(fd)"
    )
    proc = subprocess.Popen(  # noqa: S603  # 理由：测试固定使用当前解释器运行内联锁占位脚本。
        [sys.executable, "-c", helper_script, str(writer.lock_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "LOCKED"
        with reporter_context(tmp_path / "s_timeout", _clock(), job_id=301) as (
            reporter,
            _engine,
            _signals,
            _path,
        ):
            with pytest.raises(ConflictError) as caught:
                writer.run(reporter, lambda: None, lambda: "never")
            diag = caught.value.diagnostics[0]
            objs = {item.key: item.value for item in diag.objects}
            assert objs["holder_job_id"] == "其他进程"
            assert objs["lock_file"] == str(writer.lock_path)
    finally:
        if proc.stdin is not None:
            proc.stdin.write("release\n")
            proc.stdin.flush()
        proc.wait(timeout=3.0)

    # 子进程放锁后本进程可以正常加锁并对称释放。
    with reporter_context(tmp_path / "s_after", _clock(), job_id=302) as (
        reporter,
        _engine,
        _signals,
        _path,
    ):
        assert writer.run(reporter, lambda: None, lambda: "acquired") == "acquired"
    # 退出后锁文件已释放，独立 fd 可以立刻非阻塞加锁。
    fd = os.open(writer.lock_path, os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def test_start_worker_enables_cross_process_navigation_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """契约：生产 worker 启动装配时把 config.nav_root 传入 NavigationWriter，自动启用跨进程锁。"""
    from contextlib import nullcontext

    from rdp.jobs.execution import ExecutorDependencies
    from rdp.ops import lifecycle
    from rdp.ops.runtime import prepare_service
    from rdp.ops.worker import WorkerExit
    from tests.ops.ops_support import runtime_inputs

    captured: list[ExecutorDependencies] = []

    def fake_run_worker(
        dependencies: ExecutorDependencies,
        *_args: object,
        **_kwargs: object,
    ) -> WorkerExit:
        captured.append(dependencies)
        return WorkerExit(0, "ok", False)

    inputs = runtime_inputs(tmp_path)
    runtime = prepare_service("worker", no_stderr=True, inputs=inputs)
    monkeypatch.setattr(lifecycle, "run_worker", fake_run_worker)
    assert lifecycle.start_worker(runtime, inputs=inputs, signals=lambda _e: nullcontext()) == 0
    assert len(captured) == 1
    assert captured[0].nav_root == runtime.loaded.config.nav_root
    assert NavigationWriter(nav_root=captured[0].nav_root).lock_path == navigation_lock_path(
        runtime.loaded.config.nav_root
    )

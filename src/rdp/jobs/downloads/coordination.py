"""下载与暂存清理共用本地进程锁与线程隔离执行上下文。

互斥文件锁实现来自共享底座 _staged_ingest；ContextVar 在线程间绑定当前下载作业上下文、
周期镜像检查与速率调整回调，避免进程级单例混淆并发作业。
"""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from rdp.infra.diagnostics import DefectError
from rdp.jobs._staged_ingest import (
    LOCK_NAME,
    LOCK_WAIT_SECONDS,
    open_staging_lock,
    staging_guard,
)
from rdp.jobs.execution import ExecutionContext

__all__ = [
    "LOCK_NAME",
    "LOCK_WAIT_SECONDS",
    "adjustment",
    "bind",
    "current",
    "download_guard",
    "open_lock",
    "recheck",
]

# ContextVar 在线程和异步上下文之间隔离，避免进程级单例混淆并发作业。
_CURRENT: ContextVar[ExecutionContext | None] = ContextVar("download_execution", default=None)
_RECHECK: ContextVar[Callable[[], None] | None] = ContextVar("download_recheck", default=None)
_ADJUST: ContextVar[Callable[[], object | None] | None] = ContextVar(
    "download_adjust", default=None
)


def open_lock(state_root: Path) -> int:
    """打开状态目录内固定的锁文件描述符（0600，CLOEXEC）。"""
    return open_staging_lock(state_root)


@contextmanager
def download_guard(state_root: Path, context: ExecutionContext) -> Generator[None]:
    """为下载或入库取得与暂存删除互斥的本地锁。"""
    with staging_guard(state_root, context):
        yield


@contextmanager
def bind(
    context: ExecutionContext,
    recheck: Callable[[], None] | None = None,
    adjust: Callable[[], object | None] | None = None,
) -> Generator[None]:
    """限定实际工具访问当前作业信号的时间范围。"""
    token = _CURRENT.set(context)
    recheck_token = _RECHECK.set(recheck)
    adjust_token = _ADJUST.set(adjust)
    try:
        yield
    finally:
        _ADJUST.reset(adjust_token)
        _RECHECK.reset(recheck_token)
        _CURRENT.reset(token)


def current() -> ExecutionContext:
    """返回本执行上下文；缺失时拒绝无监管的子进程。"""
    context = _CURRENT.get()
    if context is None:
        raise DefectError()
    return context


def recheck() -> None:
    """执行当前作业的周期镜像检查；独立适配器调用时可无回调。"""
    callback = _RECHECK.get()
    if callback is not None:
        callback()


def adjustment() -> object | None:
    """检查 curl 运行期间是否需要应用新的速率。"""
    callback = _ADJUST.get()
    return callback() if callback is not None else None

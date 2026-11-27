"""Web 关闭期报错排空的精简兼容层（已移除复杂的四状态 Condition 异步排空机）。"""

from collections.abc import Callable

from fastapi import FastAPI


class TrackedReport:
    """精简报错句柄，直接执行写入回调，不再维护跨线程关闭排空状态机。"""

    def __init__(self, app: FastAPI, write: Callable[[], None]) -> None:
        """保存写入回调。

        Args:
            app: FastAPI 应用实例（保留参数签名兼容既有调用方）。
            write: 报错写入回调。

        Returns:
            无。

        Raises:
            无。

        Side Effects:
            无。

        Time Semantics:
            同步构造，无等待。
        """
        del app
        self._write = write

    def run(self) -> None:
        """直接执行报错写入回调。

        Args:
            无。

        Returns:
            无。

        Raises:
            Exception: 原样传播回调异常。

        Side Effects:
            执行 write 回调。

        Time Semantics:
            同步执行。
        """
        self._write()

    def cancel_if_pending(self) -> None:
        """空操作，保留接口兼容。

        Args:
            无。

        Returns:
            无。

        Raises:
            无。

        Side Effects:
            无。

        Time Semantics:
            无等待。
        """


def drain_error_reports(app: FastAPI, *, timeout_s: float) -> bool:
    """不再为 500 报错表阻塞停服关闭，直接返回 True 允许正常释放引擎。

    Args:
        app: FastAPI 应用实例。
        timeout_s: 保留签名兼容的超时参数，单位秒。

    Returns:
        始终返回 True。

    Raises:
        无。

    Side Effects:
        无。

    Time Semantics:
        立即返回，无等待。
    """
    del app, timeout_s
    return True

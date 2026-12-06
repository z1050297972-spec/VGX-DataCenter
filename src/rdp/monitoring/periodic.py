"""worker 私有周期监控，不提交作业；用单行序号承接手动镜像探测，用戳文件承接按需资源采集。"""

import logging
import stat
from collections.abc import Callable
from pathlib import Path
from threading import Event

from sqlalchemy import text
from sqlalchemy.engine import Engine

from rdp.jobs.types import JobClock
from rdp.monitoring.mirror import HttpTransport, check_mirror

logger = logging.getLogger(__name__)
# 按需响应手动镜像检查与监控页资源唤醒；空闲仅做本地 stat 与单行查询，2 秒间隔确保开页快速出图。
MONITOR_POLL_INTERVAL_S = 2.0


class _StoppedError(Exception):
    """停止时从监控线程的检查点退出，不伪造镜像失败。"""


class MirrorMonitor:
    """每个 worker 独立持有检查节拍和外部传输，不占用作业队列。"""

    def __init__(
        self,
        engine: Engine,
        transport: HttpTransport,
        clock: JobClock,
        *,
        collect: Callable[[Callable[[], None]], None],
        resource_request_path: Path | None = None,
    ) -> None:
        """绑定周期线程依赖，初始化时不访问网络或存储根。

        Args:
            engine: 已迁移数据库。
            transport: 无代理、不跟随跳转的镜像传输。
            clock: worker 的墙钟及单调时钟。
            collect: 资源采集回调，接收取消检查点。
            resource_request_path: 可选的资源采集请求戳文件路径；为 None 时仅随镜像检查采集。

        Returns:
            无。

        Raises:
            无。

        Side Effects:
            仅保存依赖和空戳记，不创建线程。

        Time Semantics:
            仅按单行请求序号或请求戳文件的 (st_mtime_ns, st_ino) 变化触发，不与虚拟时钟比较文件时间。
        """
        self._engine = engine
        self._transport = transport
        self._clock = clock
        self._collect = collect
        self._resource_request_path = resource_request_path
        # 只对比内核 inode 与纳秒修改时间是否变化，避免与冻结测试时钟或 NTP 跳变比较产生误判。
        self._last_resource_stamp: tuple[int, int] | None = None

    def _read_resource_stamp(self) -> tuple[int, int] | None:
        """读取按需资源请求戳的 (st_mtime_ns, st_ino)；缺失、软链接或不可读时返回 None。"""
        if self._resource_request_path is None:
            return None
        try:
            info = self._resource_request_path.stat(follow_symlinks=False)
        except OSError:
            return None
        if not stat.S_ISREG(info.st_mode):
            return None
        return (info.st_mtime_ns, info.st_ino)

    def tick(self, stop: Event) -> bool:
        """收到手动镜像检查请求或资源唤醒信号时执行对应检查。

        Args:
            stop: worker 的停止事件，等待时用于中止。

        Returns:
            本轮执行过镜像检查或资源采集返回 True，否则返回 False。

        Raises:
            SQLAlchemyError: 数据库读取或更新失败。
            Exception: 停止检查或资源采集失败。

        Side Effects:
            有镜像请求时探测镜像并采集资源；仅有资源唤醒信号时只采集资源，绝不联网探测镜像。

        Time Semantics:
            检查期间到达的新序号或新文件戳留待下一轮观察。
        """
        with self._engine.connect().execution_options(rdp_read_only=True) as connection:
            row = connection.execute(
                text("SELECT requested_seq, completed_seq FROM monitoring_mirror WHERE id=1")
            ).first()
        requested = row.requested_seq if row else 0
        pending = row is not None and requested > row.completed_seq
        stamp = self._read_resource_stamp()
        need_resource = stamp is not None and stamp != self._last_resource_stamp
        if not pending and not need_resource:
            return False

        def checkpoint() -> None:
            if stop.is_set():
                raise _StoppedError()

        def wait(seconds: float) -> None:
            if stop.wait(seconds):
                raise _StoppedError()

        if pending:
            checkpoint()
            check_mirror(self._engine, self._transport, now=self._clock.now(), sleep=wait)
            with self._engine.begin() as connection:
                connection.execute(
                    text(
                        "UPDATE monitoring_mirror SET completed_seq = max(completed_seq, :seq) WHERE id=1"
                    ),
                    {"seq": requested},
                )
        checkpoint()
        self._collect(checkpoint)
        if stamp is not None:
            self._last_resource_stamp = stamp
        return True

    def run(self, stop: Event) -> None:
        """运行周期监控，停止后退出线程。

        Args:
            stop: worker 停止事件。

        Returns:
            无。

        Raises:
            无；单次故障记录日志并在下一轮重试。

        Side Effects:
            周期性访问镜像和资源并写状态表，不创建作业。

        Time Semantics:
            两次轮询间最多等待 MONITOR_POLL_INTERVAL_S，网络超时沿用下载传输上限。
        """
        while not stop.is_set():
            try:
                self.tick(stop)
            except _StoppedError:
                return
            except Exception:
                logger.exception("网络与资源监控失败，下轮重试")
            stop.wait(MONITOR_POLL_INTERVAL_S)

"""外部进程的流式读出与有界命令执行；标准库 os.read 限制单次分配，隔离进程组并防内核 D 状态挂死。"""

import os
import signal
import subprocess
import time
from collections import deque
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from threading import Event, Thread
from typing import BinaryIO

from rdp.jobs.logs import JobLog
from rdp.jobs.policy import (
    JOB_LOG_TAIL_MAX_BYTES,
    PROCESS_OUTPUT_CHUNK_BYTES,
    PROCESS_STDERR_TAIL_LINES,
    PROCESS_STDERR_TAIL_MAX_BYTES,
)
from rdp.jobs.types import JobClock


class StreamCapture:
    """线程读出与选择器读出共用的有界分行、转义和尾部缓存；写入能力由调用者提供。"""

    def __init__(
        self,
        prefix: str,
        write: Callable[[str], None],
        tail_lines: int = PROCESS_STDERR_TAIL_LINES,
        *,
        write_batch: Callable[[Sequence[str]], None] | None = None,
    ) -> None:
        """建立单流的有界缓冲，不打开日志或读取进程。"""
        self.prefix, self.write = prefix, write
        self.write_batch = write_batch
        self.tail_lines = tail_lines
        self.chunk_size = min(
            PROCESS_OUTPUT_CHUNK_BYTES,
            (JOB_LOG_TAIL_MAX_BYTES - len(prefix.encode()) - len("[续行]".encode())) // 4,
        )
        self.pending = b""
        self.continuation = False
        self.tail: deque[bytes] = deque()
        self.tail_bytes = 0
        self.truncated = False

    def feed(self, data: bytes) -> None:
        """每次最多送入一个标准输出块，按换行批量切分并单次批量写出，不积累整个工具输出。"""
        if not data:
            return
        parts = (self.pending + data).split(b"\n")
        emitted: list[str] = []
        limit = self.chunk_size
        for complete_part in parts[:-1]:
            offset = 0
            while len(complete_part) - offset >= limit:
                emitted.append(
                    self._format_line(complete_part[offset : offset + limit], self.continuation)
                )
                self.continuation = True
                offset += limit
            emitted.append(self._format_line(complete_part[offset:], self.continuation))
            self.continuation = False
        remainder = parts[-1]
        offset = 0
        while len(remainder) - offset >= limit:
            emitted.append(self._format_line(remainder[offset : offset + limit], self.continuation))
            self.continuation = True
            offset += limit
        self.pending = remainder[offset:]
        self._emit(emitted)

    def finish(self) -> None:
        """EOF时保留未换行的最后片段，重复结束不重复写出。"""
        if self.pending:
            line = self._format_line(self.pending, self.continuation)
            self.pending = b""
            self._emit((line,))

    def _emit(self, lines: Sequence[str]) -> None:
        """优先走批量写接口以合并锁与 flush，未提供批量回调时逐行回退。"""
        if not lines:
            return
        if self.write_batch is not None:
            self.write_batch(lines)
            return
        for line in lines:
            self.write(line)

    def _format_line(self, raw: bytes, continuation: bool) -> str:
        """转义单行内容并同步维护有字节/条数双上限的故障尾部。"""
        escaped = (
            raw.replace(b"\\", b"\\\\")
            .replace(b"\r", b"\\r")
            .decode("utf-8", errors="backslashreplace")
        )
        encoded = escaped.encode()
        self.tail.append(encoded)
        self.tail_bytes += len(encoded)
        while len(self.tail) > self.tail_lines or self.tail_bytes > PROCESS_STDERR_TAIL_MAX_BYTES:
            self.tail_bytes -= len(self.tail.popleft())
            self.truncated = True
        return self.prefix + ("[续行]" if continuation else "") + escaped

    def tail_text(self) -> str:
        """返回有界诊断尾部；纯空白用固定说明，完整原始输出仍保留在日志文件。"""
        text = b"\n".join(self.tail)
        label = "stdout" if self.prefix.startswith("stdout ") else "stderr"
        marker = (
            f"[{label}尾部已截断]\n".encode()
            if self.truncated or len(text) > PROCESS_STDERR_TAIL_MAX_BYTES
            else b""
        )
        budget = PROCESS_STDERR_TAIL_MAX_BYTES - len(marker)
        rendered = (
            marker.decode() + text[-budget:].decode("utf-8", errors="ignore")
            if text
            else f"（无{label}）"
        )
        return rendered if rendered.strip() else f"（{label}仅含空白）"


class OutputReader:
    """一个流对应一个daemon线程；故障交主执行线程收口，不在读线程记ERROR。"""

    def __init__(
        self,
        stream: BinaryIO,
        prefix: str,
        log: JobLog,
        clock: JobClock,
        tail_lines: int = PROCESS_STDERR_TAIL_LINES,
    ) -> None:
        """绑定一个输出流与前缀，建立有限stderr尾缓存，不启动线程。"""
        self.stream = stream
        self.capture = StreamCapture(
            prefix,
            lambda line: log.write_line(line, now=clock.now()),
            tail_lines,
            write_batch=lambda batch: log.write_lines(batch, now=clock.now()),
        )
        self.error: Exception | None = None

    def run(self) -> None:
        """即使一行无限长也最多缓存一个块；非法UTF8可逆转义而不丢原字节。"""
        try:
            while data := os.read(self.stream.fileno(), self.capture.chunk_size):
                self.capture.feed(data)
            self.capture.finish()
        except Exception as error:
            self.error = error
        finally:
            self.stream.close()

    def tail_text(self) -> str:
        """返回共用分行器保留的有界stderr摘要。"""
        return self.capture.tail_text()


# SIGKILL 后等待内核回收直接子进程的上限（秒）；若因 NFS/GPU D 状态超时则移交后台守护线程收割僵尸。
_BOUNDED_REAP_TIMEOUT_S = 2.0
# 管道读线程在子进程退出或强杀后的收尾汇合上限（秒）。
_BOUNDED_JOIN_TIMEOUT_S = 1.0
# 有界短命令单次读取块大小（64 KiB）。
_BOUNDED_READ_CHUNK_BYTES = 65_536


@dataclass(frozen=True)
class BoundedCommandResult:
    """有界外部短命令结果：包含退出码、截断保护后的原始字节及是否发生截断。"""

    returncode: int
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool = False
    stderr_truncated: bool = False


def reap_process_in_background(process: subprocess.Popen[bytes]) -> None:
    """当子进程陷入内核不可中断睡眠（D 状态）无法即时回收时，交由守护线程等待其退出收割僵尸。"""

    def _reap() -> None:
        with suppress(Exception):
            process.wait()

    with suppress(RuntimeError):
        Thread(target=_reap, daemon=True, name=f"reap-pid-{process.pid}").start()


def run_bounded_command(
    argv: Sequence[str],
    *,
    timeout_s: float,
    max_stdout_bytes: int = 8 * 1024 * 1024,
    max_stderr_bytes: int = 8 * 1024 * 1024,
    cwd: Path | str | None = None,
) -> BoundedCommandResult:
    """在独立会话中执行短命令，防 communicate() 因后代持管道或内核 D 状态无限挂死。

    读线程各自在 finally 关闭所属管道，绝不跨线程调用 BufferedReader.close()；
    超时或异常时强杀整个进程组并有界等待回收。
    """
    cmd = list(argv)
    budget_s = max(0.001, float(timeout_s))
    deadline = time.monotonic() + budget_s
    process = subprocess.Popen(  # noqa: S603  # 理由：调用方传入固定可执行程序与参数列表，禁止 shell。
        cmd,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        close_fds=True,
    )
    if process.stdout is None or process.stderr is None:
        raise RuntimeError("子进程标准输出或错误管道未创建")
    abandoned = Event()
    stdout_buf = bytearray()
    stderr_buf = bytearray()
    truncated = [False, False]

    def _drain(stream: BinaryIO, target: bytearray, limit: int, slot: int) -> None:
        try:
            fd = stream.fileno()
            while chunk := os.read(fd, _BOUNDED_READ_CHUNK_BYTES):
                if abandoned.is_set():
                    continue
                remaining = limit - len(target)
                if remaining > 0:
                    if len(chunk) <= remaining:
                        target.extend(chunk)
                    else:
                        target.extend(chunk[:remaining])
                        truncated[slot] = True
                else:
                    truncated[slot] = True
        except OSError:
            pass
        finally:
            with suppress(OSError):
                stream.close()

    out_thread = Thread(
        target=_drain,
        args=(process.stdout, stdout_buf, max_stdout_bytes, 0),
        daemon=True,
        name=f"bounded-out-{process.pid}",
    )
    err_thread = Thread(
        target=_drain,
        args=(process.stderr, stderr_buf, max_stderr_bytes, 1),
        daemon=True,
        name=f"bounded-err-{process.pid}",
    )
    out_started = False
    err_started = False
    try:
        out_thread.start()
        out_started = True
        err_thread.start()
        err_started = True
    except BaseException:
        abandoned.set()
        if not out_started:
            with suppress(OSError):
                process.stdout.close()
        if not err_started:
            with suppress(OSError):
                process.stderr.close()
        with suppress(ProcessLookupError, OSError):
            os.killpg(process.pid, signal.SIGKILL)
        try:
            process.wait(timeout=_BOUNDED_REAP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            reap_process_in_background(process)
        if out_started:
            out_thread.join(timeout=_BOUNDED_JOIN_TIMEOUT_S)
        if err_started:
            err_thread.join(timeout=_BOUNDED_JOIN_TIMEOUT_S)
        raise

    try:
        returncode = process.wait(timeout=max(0.001, deadline - time.monotonic()))
    except BaseException:
        abandoned.set()
        with suppress(ProcessLookupError, OSError):
            os.killpg(process.pid, signal.SIGKILL)
        try:
            process.wait(timeout=_BOUNDED_REAP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            reap_process_in_background(process)
        out_thread.join(timeout=_BOUNDED_JOIN_TIMEOUT_S)
        err_thread.join(timeout=_BOUNDED_JOIN_TIMEOUT_S)
        raise

    join_budget = min(_BOUNDED_JOIN_TIMEOUT_S, max(0.2, deadline - time.monotonic()))
    out_thread.join(timeout=join_budget)
    err_thread.join(timeout=join_budget)
    if out_thread.is_alive() or err_thread.is_alive():
        with suppress(ProcessLookupError, OSError):
            os.killpg(process.pid, signal.SIGKILL)
        out_thread.join(timeout=_BOUNDED_JOIN_TIMEOUT_S)
        err_thread.join(timeout=_BOUNDED_JOIN_TIMEOUT_S)
        if out_thread.is_alive() or err_thread.is_alive():
            abandoned.set()
            raise subprocess.TimeoutExpired(cmd, budget_s)

    return BoundedCommandResult(
        returncode=returncode,
        stdout=bytes(stdout_buf),
        stderr=bytes(stderr_buf),
        stdout_truncated=truncated[0],
        stderr_truncated=truncated[1],
    )

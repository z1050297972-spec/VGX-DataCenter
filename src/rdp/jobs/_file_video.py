"""查看器视频适配器（M1.5-04）：安全fd输入、受限子进程与分片输出，不接收存储路径。

编解码交给本机ffmpeg/ffprobe；标准库Popen、Timer和Semaphore负责流式资源生命周期，
没有现成依赖能同时保留安全描述符、HTTP断开清理和有界stderr，故在此组合这些机制。
"""

import json
import logging
import math
import os
import queue
import shutil
import signal
import subprocess
import time
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from http import HTTPStatus
from threading import BoundedSemaphore, Event, Lock, Thread, Timer
from typing import BinaryIO, cast

from pydantic import BaseModel, ConfigDict, Field

from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
    InputError,
)

logger = logging.getLogger(__name__)
# 放宽至 8 路并发，支持多目机器人数据集同时预览头/左腕/右腕等多个相机视角。
TRANSCODE_SLOTS = BoundedSemaphore(8)
TRANSCODE_TIMEOUT_S = 120.0
TOOL_TIMEOUT_S = 10.0
VIDEO_CHUNK_BYTES = 64 * 1024
# stderr只保留最后8块，每块4KiB；持续排空以免工具堵塞，不随输入规模增长。
_STDERR_BLOCK_BYTES = 4096
_STDERR_BLOCK_COUNT = 8
# 编码器探测结果按ffmpeg路径缓存60秒并串行探测：既避免并发视频请求重复争抢CUDA/NVENC驱动初始化超时，
# 又能在GPU驱动恢复或变化后一分钟内自动重新检测，不把启动期状态锁死到进程结束。
_ENCODER_CACHE_TTL_S = 60.0
_ENCODER_LOCK = Lock()
_ENCODER_CACHE: dict[str, tuple[str, float]] = {}
# ffprobe JSON 输出上限（1 MiB），兼容长 side_data 元数据同时防止异常流耗尽内存。
_MAX_PROBE_BYTES = 1024 * 1024
# SIGKILL 后等待直接子进程退出的有界秒数；超时说明陷入内核 D 状态，交守护线程回收后再释放槽位。
_REAP_TIMEOUT_S = 2.0
_READER_JOIN_TIMEOUT_S = 1.0


class VideoQuery(BaseModel):
    """转码输入，所有时间为视频起点以来的秒数，拒绝非有限浮点数。"""

    model_config = ConfigDict(extra="forbid")
    link_name: str = Field(min_length=1, max_length=255)
    path: str = Field(max_length=4096)
    start_s: float = Field(default=0, ge=0, allow_inf_nan=False)
    duration_s: float = Field(default=60, gt=0, le=300, allow_inf_nan=False)


class VideoInfo(BaseModel):
    """首个视频流的编码名称与有限、非负总时长（秒）。"""

    codec: str
    duration_s: float


class VideoBusyError(InputError):
    """两路转码都已占用；使用已批准的429输入异常映射。"""

    http_status = HTTPStatus.TOO_MANY_REQUESTS


def _diagnostic(actual: str, *, busy: bool = False) -> Diagnostic:
    """复用五段诊断，保留工具、返回码和有界stderr，绝不包含原文件绝对路径。"""
    return Diagnostic(
        level=DiagnosticLevel.ERROR,
        category=DiagnosticCategory.INPUT if busy else DiagnosticCategory.EXTERNAL,
        stage="视频转码预览",
        source="平台",
        objects=(DiagnosticObject(key="tool", value="ffmpeg/ffprobe"),),
        rule="FILE_VIEWER_VIDEO_BUSY" if busy else "FILE_VIEWER_VIDEO_TOOL",
        actual=actual,
        expected="最多两路转码，工具可在预算内输出H.264分片MP4",
        consequence="本次视频预览停止，原文件保持只读",
        next_step="等待其他预览结束后重试"
        if busy
        else "检查ffmpeg/ffprobe、编码器和视频完整性后重试",
    )


def _failure(actual: str) -> ExternalError:
    """构造视频工具失败，不把工具错误当作平台程序缺陷。"""
    return ExternalError((_diagnostic(actual),))


def _executable(name: str) -> str:
    """只运行本机已安装工具，不联网下载或安装。"""
    executable = shutil.which(name)
    if executable is None:
        raise _failure(f"本机缺少{name}")
    return executable


def _reject_json_constant(token: str) -> float:
    """拒绝 ffprobe 输出中的 NaN / Infinity 非标准 JSON 常量。"""
    raise ValueError(f"非法JSON常量: {token}")


def _reap_orphan_process(process: subprocess.Popen[bytes]) -> None:
    """守护线程异步等待陷入内核 D 状态的孤儿工具退出，避免留下僵尸进程。"""

    def _reap() -> None:
        with suppress(Exception):
            process.wait()

    with suppress(RuntimeError):
        Thread(target=_reap, daemon=True, name=f"viewer-video-orphan-{process.pid}").start()


class _ProcessAttempt:
    """单次工具进程及其独立 stdout/stderr 读线程；管道仅由所属读线程在 finally 关闭。"""

    def __init__(self, command: list[str], descriptors: tuple[int, ...]) -> None:
        self.command = command
        self.stop_event = Event()
        self.stdout_queue: queue.Queue[tuple[bytes, bool]] = queue.Queue(maxsize=2)
        self.stderr_blocks: deque[bytes] = deque(maxlen=_STDERR_BLOCK_COUNT)
        self.process: subprocess.Popen[bytes] = subprocess.Popen(  # noqa: S603 # 理由：固定工具参数，仅继承安全fd，禁用shell。
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            pass_fds=descriptors,
            start_new_session=True,
            close_fds=True,
        )
        if self.process.stdout is None or self.process.stderr is None:
            raise RuntimeError("子进程标准输出或错误管道未创建")
        self.stdout_reader = Thread(
            target=self._drain_stdout,
            args=(self.process.stdout,),
            daemon=True,
            name="viewer-video-stdout",
        )
        self.stderr_reader = Thread(
            target=self._drain_stderr,
            args=(self.process.stderr,),
            daemon=True,
            name="viewer-video-stderr",
        )
        out_started = False
        err_started = False
        try:
            self.stdout_reader.start()
            out_started = True
            self.stderr_reader.start()
            err_started = True
        except BaseException:
            self.stop_event.set()
            if not out_started:
                with suppress(OSError):
                    self.process.stdout.close()
            if not err_started:
                with suppress(OSError):
                    self.process.stderr.close()
            with suppress(ProcessLookupError, OSError):
                os.killpg(self.process.pid, signal.SIGKILL)
            try:
                self.process.wait(timeout=_REAP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                _reap_orphan_process(self.process)
            if out_started:
                self.stdout_reader.join(timeout=_READER_JOIN_TIMEOUT_S)
            if err_started:
                self.stderr_reader.join(timeout=_READER_JOIN_TIMEOUT_S)
            raise

    def _put_stdout(self, item: tuple[bytes, bool]) -> bool:
        """有界写入分块队列，停止信号置位时立即放弃写入以便关闭管道退出。"""
        while not self.stop_event.is_set():
            try:
                self.stdout_queue.put(item, timeout=0.05)
                return True
            except queue.Full:
                continue
        return False

    def _drain_stdout(self, stream: BinaryIO) -> None:
        """按 64 KiB 聚合标准输出并在本线程 finally 关闭管道，杜绝跨线程关闭 BufferedReader。"""
        buffer = bytearray()
        try:
            fd = stream.fileno()
            while not self.stop_event.is_set():
                chunk = os.read(fd, VIDEO_CHUNK_BYTES)
                if not chunk:
                    self._put_stdout((bytes(buffer), True))
                    return
                buffer.extend(chunk)
                while len(buffer) >= VIDEO_CHUNK_BYTES:
                    block = bytes(buffer[:VIDEO_CHUNK_BYTES])
                    del buffer[:VIDEO_CHUNK_BYTES]
                    if not self._put_stdout((block, False)):
                        return
        except OSError:
            self._put_stdout((bytes(buffer), True))
        finally:
            with suppress(OSError):
                stream.close()

    def _drain_stderr(self, stream: BinaryIO) -> None:
        """持续排空错误输出并在本线程 finally 关闭管道，避免管道背压或跨线程关流竞态。"""
        try:
            fd = stream.fileno()
            while block := os.read(fd, _STDERR_BLOCK_BYTES):
                self.stderr_blocks.append(block)
        except OSError:
            pass
        finally:
            with suppress(OSError):
                stream.close()

    def stderr_tail(self) -> str:
        """返回最近至多 4 KiB 的错误输出文本。"""
        return b"".join(self.stderr_blocks).decode(errors="replace")[-4096:]

    def terminate_and_reap(self) -> bool:
        """强杀整个进程组并有界等待退出；返回 True 表示已回收，False 表示卡在内核 D 状态。"""
        self.stop_event.set()
        while True:
            try:
                _ = self.stdout_queue.get_nowait()
            except queue.Empty:
                break
        with suppress(queue.Full):
            self.stdout_queue.put_nowait((b"", True))
        if self.process.poll() is None:
            with suppress(ProcessLookupError, OSError):
                os.killpg(self.process.pid, signal.SIGKILL)
        try:
            self.process.wait(timeout=_REAP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            return False
        self.stdout_reader.join(timeout=_READER_JOIN_TIMEOUT_S)
        self.stderr_reader.join(timeout=_READER_JOIN_TIMEOUT_S)
        return True


class VideoStream:
    """持有一个工具进程；正常EOF、超时、取消和显式close都幂等回收，支持 NVENC 首字节前自动回退软编。"""

    def __init__(
        self,
        command: list[str],
        descriptors: tuple[int, ...],
        timeout_s: float,
        release: Callable[[], None],
        *,
        fallback: tuple[int, list[str]] | None = None,
    ) -> None:
        """启动工具、独立管道读线程及总时限计时器；任意初始化异常立即杀组清理。"""
        self.command = command
        self._raw_release = release
        self._release_lock = Lock()
        self._released = False
        self._closed = False
        self._close_done = Event()
        self._timed_out = False
        self._emitted_bytes = False
        self._eof = False
        self._guard = Lock()
        self._fallback_lock = Lock()
        self._fallback: tuple[int, list[str]] | None = fallback
        self._attempt = _ProcessAttempt(command, descriptors)
        self._timer = Timer(timeout_s, self._expire)
        self._timer.daemon = True
        try:
            self._timer.start()
        except BaseException:
            if not self._attempt.terminate_and_reap():
                _reap_orphan_process(self._attempt.process)
            raise

    @property
    def process(self) -> subprocess.Popen[bytes]:
        """暴露当前生效的子进程句柄。"""
        return self._attempt.process

    def _release_once(self) -> None:
        """确保底层转码并发槽在任何竞争与异常收尾路径下至多归还一次。"""
        with self._release_lock:
            if self._released:
                return
            self._released = True
        self._raw_release()

    def _take_fallback(self) -> tuple[int, list[str]] | None:
        """原子取出首字节前软编回退描述符与命令（至多使用一次）。"""
        with self._fallback_lock:
            item = self._fallback
            self._fallback = None
            return item

    def _discard_fallback(self) -> None:
        """关闭不再需要的回退副本描述符，防止长期流式播放占用额外 fd。"""
        item = self._take_fallback()
        if item is not None:
            with suppress(OSError):
                os.close(item[0])

    def _expire(self) -> None:
        """即使客户端没有继续读，也在单调计时预算结束时杀进程并释放槽。"""
        self._timed_out = True
        self.close()

    def _try_fallback_attempt(self) -> bool:
        """当 h264_nvenc 未产出任何字节即非零退出时，用复刻的只读 fd 回退一次 libx264。"""
        fallback = self._take_fallback()
        if fallback is None:
            return False
        fb_fd, fb_command = fallback
        old_attempt = self._attempt
        if not old_attempt.terminate_and_reap():
            _reap_orphan_process(old_attempt.process)
        try:
            with self._guard:
                if self._closed or self._timed_out:
                    return False
                with suppress(OSError):
                    os.lseek(fb_fd, 0, os.SEEK_SET)
                new_attempt = _ProcessAttempt(fb_command, (fb_fd,))
                self._attempt = new_attempt
                self.command = fb_command
            logger.warning("NVENC 首字节前退出，自动回退 libx264 重试")
            return True
        except OSError:
            return False
        finally:
            with suppress(OSError):
                os.close(fb_fd)

    def read(self) -> bytes:
        """读取最多64KiB；超时或非零退出转成工具诊断，调用方负责finally关闭。"""
        while True:
            if self._timed_out:
                raise _failure("工具timeout：超过本次预览总时限")
            if self._closed or self._eof:
                return b""
            attempt = self._attempt
            while True:
                if self._timed_out:
                    raise _failure("工具timeout：超过本次预览总时限")
                if self._closed:
                    return b""
                try:
                    block, is_eof = attempt.stdout_queue.get(timeout=0.1)
                    break
                except queue.Empty:
                    continue
            if self._timed_out:
                raise _failure("工具timeout：超过本次预览总时限")
            if self._closed:
                return b""
            if not is_eof:
                if block:
                    self._emitted_bytes = True
                    self._discard_fallback()
                return block
            try:
                code = attempt.process.wait(timeout=TOOL_TIMEOUT_S)
            except subprocess.TimeoutExpired as error:
                raise _failure("工具timeout：等待进程退出超时") from error
            attempt.stderr_reader.join(timeout=TOOL_TIMEOUT_S)
            if code != 0:
                if (
                    not block
                    and not self._emitted_bytes
                    and code > 0
                    and not self._timed_out
                    and not self._closed
                    and self._try_fallback_attempt()
                ):
                    continue
                self._eof = True
                self._discard_fallback()
                raise _failure(
                    f"命令={' '.join(self.command)}；退出码={code}；stderr=" + attempt.stderr_tail()
                )
            self._eof = True
            if block:
                self._emitted_bytes = True
            self._discard_fallback()
            return block

    def _defer_reap_and_release(self, attempt: _ProcessAttempt) -> None:
        """进程卡在内核 D 状态时延迟归还并发槽，防止僵尸未退就放行新请求耗尽 GPU NVENC 会话。"""

        def _reap() -> None:
            try:
                with suppress(Exception):
                    attempt.process.wait()
                attempt.stdout_reader.join(timeout=_READER_JOIN_TIMEOUT_S)
                attempt.stderr_reader.join(timeout=_READER_JOIN_TIMEOUT_S)
            finally:
                self._release_once()

        try:
            Thread(
                target=_reap, daemon=True, name=f"viewer-video-reap-{attempt.process.pid}"
            ).start()
        except RuntimeError:
            logger.warning("无法启动后台视频回收线程，直接归还转码槽 pid=%s", attempt.process.pid)
            self._release_once()

    def close(self) -> None:
        """幂等杀进程组、回收管道读线程并归还转码槽；并发调用等待首个回收动作落定后再返回。"""
        attempt: _ProcessAttempt | None = None
        with self._guard:
            if not self._closed:
                self._closed = True
                attempt = self._attempt
        if attempt is None:
            self._close_done.wait(timeout=_REAP_TIMEOUT_S + 0.5)
            return
        self._timer.cancel()
        self._discard_fallback()
        reaped = False
        try:
            reaped = attempt.terminate_and_reap()
            if not reaped:
                logger.warning(
                    "视频工具 SIGKILL 后仍处于内核阻塞态，转交守护线程回收后再归还转码槽 pid=%s",
                    attempt.process.pid,
                )
                self._defer_reap_and_release(attempt)
        finally:
            if reaped:
                self._release_once()
            self._close_done.set()


def probe(descriptor: int, timeout_s: float) -> VideoInfo:
    """只通过继承fd循环读取至多 1 MiB 输出以解析首个视频流的编码和时长，并总是回收工具。"""
    command = [
        _executable("ffprobe"),
        "-v",
        "error",
        "-protocol_whitelist",
        "fd",
        "-fd",
        str(descriptor),
        "-i",
        "fd:",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=codec_name,duration:format=duration",
        "-of",
        "json",
    ]
    try:
        stream = VideoStream(command, (descriptor,), timeout_s, lambda: None)
        try:
            chunks = bytearray()
            while chunk := stream.read():
                chunks.extend(chunk)
                if len(chunks) > _MAX_PROBE_BYTES:
                    raise ValueError("ffprobe输出超过1MiB上限")
            value = cast(
                dict[str, object],
                json.loads(
                    bytes(chunks).decode("utf-8-sig"),
                    parse_constant=_reject_json_constant,
                ),
            )
            tracks = cast(list[dict[str, object]], value["streams"])
            track = tracks[0]
            raw_duration = cast(dict[str, object], value["format"]).get(
                "duration", track.get("duration")
            )
            if isinstance(raw_duration, bool) or raw_duration is None:
                raise ValueError("视频时长缺失")
            duration_s = float(str(raw_duration))
            codec = str(track["codec_name"])
            if not math.isfinite(duration_s) or duration_s < 0 or not codec:
                raise ValueError("视频时长或编码不可用")
            return VideoInfo(codec=codec, duration_s=duration_s)
        finally:
            stream.close()
    except (
        OSError,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
        OverflowError,
        subprocess.TimeoutExpired,
    ) as error:
        raise _failure("ffprobe无法取得有效编码和时长") from error


def _encoder(timeout_s: float) -> str:
    """实际试编码一帧；仅在读写缓存时短持锁，禁止跨子进程运行持有全局锁阻塞并发流。"""
    executable = _executable("ffmpeg")
    now = time.monotonic()
    with _ENCODER_LOCK:
        cached = _ENCODER_CACHE.get(executable)
        if cached is not None and now < cached[1]:
            return cached[0]
    deadline = now + timeout_s
    failures: list[str] = []
    for encoder in ("h264_nvenc", "libx264"):
        command = [
            executable,
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=size=16x16:rate=1",
            "-frames:v",
            "1",
            "-c:v",
            encoder,
            "-threads",
            "1",
            "-f",
            "null",
            "-",
        ]
        remaining_s = max(0.05, deadline - time.monotonic())
        stream = VideoStream(command, (), remaining_s, lambda: None)
        try:
            stream.read()
            with _ENCODER_LOCK:
                _ENCODER_CACHE[executable] = (encoder, time.monotonic() + _ENCODER_CACHE_TTL_S)
            return encoder
        except ExternalError as error:
            failures.append(error.diagnostics[0].actual)
        finally:
            stream.close()
    raise _failure("编码器均不可用：" + "; ".join(failures))


def _build_transcode_command(
    executable: str, descriptor: int, query: VideoQuery, encoder: str
) -> list[str]:
    """构造单路 H.264 分片 MP4 转码命令。"""
    command = [
        executable,
        "-v",
        "error",
        "-nostdin",
        "-protocol_whitelist",
        "fd,pipe",
        "-ss",
        str(query.start_s),
        "-fd",
        str(descriptor),
        "-i",
        "fd:",
        "-t",
        str(query.duration_s),
        "-map",
        "0:v:0",
        "-an",
        "-c:v",
        encoder,
        "-threads",
        "2",
        "-vf",
        "scale=trunc(iw/2)*2:trunc(ih/2)*2",
        "-pix_fmt",
        "yuv420p",
        "-g",
        "30",
        "-movflags",
        "frag_keyframe+empty_moov",
        "-f",
        "mp4",
        "pipe:1",
    ]
    if encoder == "libx264":
        command[command.index("-threads") : command.index("-threads")] = ["-preset", "veryfast"]
    return command


def transcode(descriptor: int, query: VideoQuery, startup_timeout_s: float) -> VideoStream:
    """取得并发槽并启动分片MP4；选用 NVENC 时复刻安全 fd 以备首字节前异常自动回退 libx264。"""
    if not TRANSCODE_SLOTS.acquire(blocking=False):
        raise VideoBusyError((_diagnostic("当前两路转码均在使用", busy=True),))
    fallback_fd = -1
    try:
        encoder = _encoder(startup_timeout_s)
        executable = _executable("ffmpeg")
        command = _build_transcode_command(executable, descriptor, query, encoder)
        fallback: tuple[int, list[str]] | None = None
        if encoder == "h264_nvenc":
            fallback_fd = os.dup(descriptor)
            fallback = (
                fallback_fd,
                _build_transcode_command(executable, fallback_fd, query, "libx264"),
            )
        stream = VideoStream(
            command,
            (descriptor,),
            TRANSCODE_TIMEOUT_S,
            TRANSCODE_SLOTS.release,
            fallback=fallback,
        )
        fallback_fd = -1
    except BaseException:
        if fallback_fd >= 0:
            with suppress(OSError):
                os.close(fallback_fd)
        TRANSCODE_SLOTS.release()
        raise
    logger.info(
        "视频转码开始",
        extra={
            "fields": {"encoder": encoder, "start_s": query.start_s, "duration_s": query.duration_s}
        },
    )
    return stream

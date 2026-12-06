"""作业日志文件边界（领域层，08/09 Answer）；只访问显式状态目录的 logs 子树。

复用 pathlib、标准库文件 I/O 和 threading.Lock；业务格式、线程完整行和有限尾读在这里集中。
不使用运行日志的按天轮转 handler，因为一个作业跨天仍需追加同一文件。
"""

import hashlib
import json
import math
import os
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Literal

from pydantic import TypeAdapter, ValidationError

from rdp.infra.diagnostics import (
    DefectError,
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    ExternalError,
    render_diagnostic,
)
from rdp.infra.state import StatePaths
from rdp.jobs import _storage, _views
from rdp.jobs.policy import (
    JOB_DISPLAY_NAME_MAX_CHARS,
    JOB_LOG_HEADER_VALUE_MAX_BYTES,
    JOB_LOG_TAIL_LINES,
    JOB_LOG_TAIL_MAX_BYTES,
    JOB_PARAMETERS_MAX_BYTES,
    JOB_TEXT_MAX_CHARS,
    OUTPUT_JOIN_TIMEOUT_S,
)
from rdp.jobs.types import (
    ExecutionSnapshot,
    JobProgress,
    JobRecord,
    JobState,
    JobSummary,
    RecoveryMode,
)

_SUMMARY_ADAPTER = TypeAdapter(JobSummary)
# 单份作业日志文件过程输出字节上限（128 MiB）；超限后省略后续过程行，但保留中断、诊断与结尾摘要。
JOB_LOG_MAX_FILE_BYTES = 128 * 1024 * 1024
_CAP_NOTICE = "[日志已达 128 MiB 上限，后续过程输出省略；尾部摘要与诊断仍正常保留]"


@dataclass(frozen=True)
class JobLogMetadata:
    """日志开头可选的复现信息，示例无配置或工具时明确省略相应项。

    Attributes:
        configuration: 无秘密的最终配置及配置哈希文本；没有为 None，最多 16 KiB。
        tool_version: 工具名和提交版本文本；没有工具为 None，最多 256 码点。
        protocol_version: 上报协议版本；没有上报通道为 None，本票示例固定 None。
    """

    configuration: str | None
    tool_version: str | None
    protocol_version: str | None


@dataclass(frozen=True)
class LogTail:
    """日志尾部结果，缺失与读取故障分开表达。

    Attributes:
        status: available、not_started、cleared；分别为已读取、未开始、日志已清除。
        lines: 最后至多 JOB_LOG_TAIL_LINES 行，时间顺序；非 available 为空。
        truncated: 超出 JOB_LOG_TAIL_MAX_BYTES 或行数时 True；不把首个半行冒充完整行。
    """

    status: Literal["available", "not_started", "cleared"]
    lines: tuple[str, ...]
    truncated: bool


@dataclass(frozen=True)
class LogChunk:
    """按字节偏移增量读取的日志分片，供前端实时流式展示工具输出（ADR 0013）。

    Attributes:
        status: available、not_started、cleared；分别为已读取、未开始、日志已清除。
        offset: 本次实际读取起始字节偏移，非负整数。
        next_offset: 本次完整行之后的下一字节偏移，供下一次增量请求传入。
        total_bytes: 当前日志文件总字节数，非负整数。
        lines: 本分片内的完整输出行，时间顺序；非 available 为空。
        has_more: 是否仍有未读的后续字节（next_offset < total_bytes）。
    """

    status: Literal["available", "not_started", "cleared"]
    offset: int
    next_offset: int
    total_bytes: int
    lines: tuple[str, ...]
    has_more: bool


class JobLog:
    """一个作业的串行追加文件；由 open_job_log 创建，执行器最终关闭，不跨进程共享句柄。"""

    def __init__(self, path: Path) -> None:
        """打开已验证的作业日志并建立线程间写锁。

        Args:
            path: open_job_log 校验过且在状态 logs 下的绝对普通文件路径。

        Returns:
            无；实例持有追加文件和不可继承的文件描述符。

        Raises:
            ExternalError: 打开文件权限、磁盘或 I/O 失败，诊断包含日志路径。
            DefectError: 路径不是普通文件、是软链接或调用次序错误。

        Side Effects:
            以 UTF-8 追加打开文件，不截断已有内容；失败关闭本次句柄，可能留下新建空文件。

        Time Semantics:
            同步本地 I/O，无重试；调用方保证状态目录不被恶意并发替换。
        """
        self._path = path
        self._lock = Lock()
        self._closed = False
        self._written_bytes = 0
        self._cap_reached = False
        try:
            if path.is_symlink() or (path.exists() and not path.is_file()):
                raise DefectError()
            initial_size = path.stat().st_size if path.exists() else 0
            self._stream = path.open("a", encoding="utf-8")
            self._written_bytes = initial_size
            self._cap_reached = initial_size >= JOB_LOG_MAX_FILE_BYTES
        except OSError as error:
            failure = _io_error(path, "打开")
            raise failure from error

    def write_header(self, record: JobRecord, metadata: JobLogMetadata) -> None:
        """追加一次可复现的作业开头。

        Args:
            record: 已领取的记录，含编号、类型、提交人及无秘密参数。
            metadata: 可选配置/哈希、工具版本、协议版本，没有则不写对应项。

        Returns:
            无；开头明确标识 job_id、稳定键、显示名、提交人编号/快照、参数；
            参数超过16 KiB时只记省略标记、UTF-8 JSON字节数与sha256，全文保留在作业记录。

        Raises:
            ExternalError: 写入或刷新失败。
            DefectError: 无开始时刻、元数据超长、实例已关闭或无效参数快照。

        Side Effects:
            在同一锁内追加完整段落并 flush；不修改数据库，失败可能留下部分段落，不宣称已持久化。

        Time Semantics:
            在执行函数开始之前写；行内时刻采用 UTC 并注明 Z，与文件名、数据库对齐。
        """
        if record.started_at is None:
            raise DefectError()
        values = (
            ("configuration", metadata.configuration, JOB_LOG_HEADER_VALUE_MAX_BYTES),
            ("tool_version", metadata.tool_version, JOB_TEXT_MAX_CHARS),
            ("protocol_version", metadata.protocol_version, JOB_TEXT_MAX_CHARS),
        )
        if any(value is not None and len(value) > limit for _, value, limit in values):
            raise DefectError()
        if (
            metadata.configuration is not None
            and len(metadata.configuration.encode()) > JOB_LOG_HEADER_VALUE_MAX_BYTES
        ):
            raise DefectError()
        try:
            parameters = json.dumps(record.parameters, ensure_ascii=False, allow_nan=False)
            if len(parameters.encode()) > JOB_PARAMETERS_MAX_BYTES:
                raise DefectError()
        except (TypeError, ValueError, UnicodeError):
            raise DefectError() from None
        # 长正文留在作业记录与预览计划；日志仅记大小和摘要，不能撑爆过程消息预算。
        encoded = parameters.encode("utf-8")
        if len(encoded) > JOB_LOG_HEADER_VALUE_MAX_BYTES:
            parameters = json.dumps(
                {
                    "omitted": True,
                    "size_bytes": len(encoded),
                    "sha256": hashlib.sha256(encoded).hexdigest(),
                }
            )
        lines = [
            f"作业开头 job_id={record.job_id}",
            f"type_name={record.type_name} display_name={record.display_name}",
            "submitted_by=" + json.dumps(asdict(record.submitted_by), ensure_ascii=False),
            "parameters=" + parameters,
        ]
        lines.extend(f"{key}={value}" for key, value, _ in values if value is not None)
        header_text = "\n".join(lines)
        if type(self).write_line is not _DEFAULT_WRITE_LINE:
            self.write_line(header_text, now=record.started_at)
            return
        self._validate_message_size(header_text)
        self._append(header_text, record.started_at, bypass_cap=True)

    def write_line(self, text: str, *, now: datetime) -> None:
        """在线程间互斥地追加平台过程消息。

        Args:
            text: 无秘密消息，含换行时逐行加时间前缀，最大 JOB_LOG_TAIL_MAX_BYTES 字节。
            now: 注入 aware 时刻，转换 UTC，拒绝 naive。

        Returns:
            无；每条物理行完整写入后刷新，线程间不混写半行。

        Raises:
            ExternalError: 写/flush I/O 失败，交执行器最外层报告。
            DefectError: 文本超上限、时刻非法、已关闭或并发使用违反生命周期。

        Side Effects:
            只追加日志；失败不截断先前内容，不在本层再写 ERROR。

        Time Semantics:
            写锁等待最多 OUTPUT_JOIN_TIMEOUT_S；超时为 ExternalError，不无限等线程。
        """
        self._validate_message_size(text)
        self._append(text, now, bypass_cap=False)

    def write_lines(self, texts: Sequence[str], *, now: datetime) -> None:
        """在单次写锁内批量追加多条输出行并一次 flush，降低高频子进程日志的锁与系统调用开销。"""
        if not texts:
            _storage.moment(now)
            return
        if len(texts) == 1 or type(self).write_line is not _DEFAULT_WRITE_LINE:
            for text in texts:
                self.write_line(text, now=now)
            return
        for text in texts:
            self._validate_message_size(text)
        timestamp = _storage.moment(now).isoformat().replace("+00:00", "Z")
        raw_lines = [line for text in texts for line in (text.splitlines() or [""])]
        self._write_lines(timestamp, raw_lines, bypass_cap=False)

    @staticmethod
    def _validate_message_size(text: str) -> None:
        """核对单条过程消息不超过 64 KiB UTF-8 字节上限。"""
        try:
            if len(text.encode("utf-8")) > JOB_LOG_TAIL_MAX_BYTES:
                raise DefectError()
        except (AttributeError, UnicodeError):
            raise DefectError() from None

    def _append(self, text: str, now: datetime, *, bypass_cap: bool = False) -> None:
        """调用方各按字段容量校验；冻结摘要、中断与诊断在达到过程输出上限后仍须完整追加。"""
        timestamp = _storage.moment(now).isoformat().replace("+00:00", "Z")
        self._write_lines(timestamp, text.splitlines() or [""], bypass_cap=bypass_cap)

    def _write_lines(self, timestamp: str, raw_lines: Sequence[str], *, bypass_cap: bool) -> None:
        """在写锁内执行带 128 MiB 过程输出上限的追加与刷新。"""
        with self._writing():
            if self._closed:
                raise DefectError()
            if bypass_cap:
                payload = "".join(f"{timestamp} {line}\n" for line in raw_lines)
                self._stream.write(payload)
                self._stream.flush()
                self._written_bytes += len(payload.encode("utf-8"))
                return
            if self._cap_reached:
                return
            accepted: list[str] = []
            accepted_bytes = 0
            for line in raw_lines:
                entry = f"{timestamp} {line}\n"
                entry_bytes = len(entry.encode("utf-8"))
                if self._written_bytes + accepted_bytes + entry_bytes > JOB_LOG_MAX_FILE_BYTES:
                    self._cap_reached = True
                    notice = f"{timestamp} {_CAP_NOTICE}\n"
                    accepted.append(notice)
                    accepted_bytes += len(notice.encode("utf-8"))
                    break
                accepted.append(entry)
                accepted_bytes += entry_bytes
            if accepted:
                self._stream.write("".join(accepted))
                self._stream.flush()
                self._written_bytes += accepted_bytes

    def write_diagnostic(self, diagnostic: Diagnostic, *, now: datetime) -> None:
        """将统一诊断完整写到作业日志，内存聚合不影响原始日志内容。

        Args:
            diagnostic: 已校验且不含秘密的统一诊断对象。
            now: aware 当前时刻，日志统一 UTC。

        Returns:
            无；使用 render_diagnostic 的五段格式，保留对象、实际、后果和下一步。

        Raises:
            ExternalError: 日志锁或磁盘写入失败。
            DefectError: 非法诊断、时钟或关闭后调用。

        Side Effects:
            追加并刷新诊断段，不修改计数，不重复向运行日志报告。

        Time Semantics:
            按进入写锁的次序记录，不按墙钟排序重写；锁预算 OUTPUT_JOIN_TIMEOUT_S。
        """
        try:
            validated = Diagnostic.model_validate(diagnostic.model_dump())
        except (AttributeError, ValidationError):
            raise DefectError() from None
        rendered = render_diagnostic(validated)
        if type(self).write_line is not _DEFAULT_WRITE_LINE:
            self.write_line(rendered, now=now)
            return
        self._validate_message_size(rendered)
        self._append(rendered, now, bypass_cap=True)

    def write_interruption(
        self,
        progress: JobProgress | None,
        mode: RecoveryMode | Literal["cancel", "fail"],
        *,
        now: datetime,
        reason: str,
    ) -> None:
        """在恢复状态或重新执行之前追加中断段。

        Args:
            progress: 上一实例最后持久化进度；从未上报时 None，明确写“尚未上报”。
            mode: 本次处理方式；cancel表示正在取消收尾，fail表示类型/参数过时，其他为三种恢复枚举。
            now: 当前实例恢复的aware UTC时刻。
            reason: 固定安全原因说明，1至JOB_TEXT_MAX_CHARS码点；例如当前类型缺失、任一声明中断或恢复次数已达3次。

        Returns:
            无；段落含“中断”、阶段序号/名称、最后全部进度和计数、处理方式及reason，不仅写枚举而遗漏超过恢复上限的原因。

        Raises:
            ExternalError: 追加或刷新失败；不得再执行该作业，恢复边界仍可尝试将此条标记中断/已取消后继续别条。
            DefectError: 进度、恢复枚举或时刻非法。

        Side Effects:
            只追加原文件，不覆盖原开头；后续数据库失败可能在再次启动时再追加一个中断段。

        Time Semantics:
            正常恢复必须先flush本段，再计恢复次数、更新状态或清零/执行；日志故障隔离落终态为唯一例外，需ERROR说明缺日志。锁预算OUTPUT_JOIN_TIMEOUT_S。
        """
        if (
            mode not in {*RecoveryMode, "cancel", "fail"}
            or not reason.strip()
            or len(reason) > JOB_TEXT_MAX_CHARS
        ):
            raise DefectError()
        try:
            data = (
                None
                if progress is None
                else JobProgress.model_validate(progress.model_dump()).model_dump(mode="json")
            )
        except (AttributeError, ValidationError):
            raise DefectError() from None
        text = "中断" + ("（尚未上报）" if progress is None else "")
        text += " interruption=" + json.dumps(
            {"progress": data, "mode": mode, "reason": reason}, ensure_ascii=False
        )
        if type(self).write_line is not _DEFAULT_WRITE_LINE:
            self.write_line(text, now=now)
            return
        self._validate_message_size(text)
        self._append(text, now, bypass_cap=True)

    def write_summary(self, summary: JobSummary, *, now: datetime) -> None:
        """把已提交的冻结摘要逐项追加为日志结尾。

        Args:
            summary: 数据库终态事务返回的同一摘要，不重新推算结果、计数、耗时或产物。
            now: 摘要提交后的 aware UTC 日志时刻。

        Returns:
            无；最终状态、结果、全部进度/计数、aborted、elapsed_s、产物、工具退出码逐项与数据库一致。

        Raises:
            ExternalError: 日志追加失败；数据库终态仍保留，执行器 ERROR 说明摘要未写齐。
            DefectError: 非终态/摘要组合非法、已关闭或时钟错误。

        Side Effects:
            先提交数据库后追加文件，二者没有跨资源事务；故障可能只剩数据库摘要或半段结尾，
            不回滚已提交终态，不把未提交的候选摘要写成最终结论。

        Time Semantics:
            正常结束和取消/标记中断均调用；数据库终态失败时不调用。锁预算 OUTPUT_JOIN_TIMEOUT_S。
        """
        _validate_summary(summary)
        data = _SUMMARY_ADAPTER.dump_python(summary, mode="json")
        self._append(
            "作业结尾 summary=" + json.dumps(data, ensure_ascii=False, allow_nan=False),
            now,
            bypass_cap=True,
        )

    def close(self) -> None:
        """在所有写线程已停止后刷新并释放文件。

        Args:
            无。

        Returns:
            无；重复关闭幂等。

        Raises:
            ExternalError: 最终刷新或关闭 I/O 失败；已有内容不删除。

        Side Effects:
            关闭句柄；调用方 finally 回收，已有主异常时附安全清理说明，不以关闭故障覆盖它。

        Time Semantics:
            先回收执行/输出线程再关闭，锁等待最多 OUTPUT_JOIN_TIMEOUT_S，不进行保留期清除。
        """
        with self._writing():
            if self._closed:
                return
            # 即使flush失败也必须尝试close，不能把写失败变成句柄泄漏。
            primary: BaseException | None = None
            try:
                self._stream.flush()
            except BaseException as error:
                primary = error
                raise
            finally:
                try:
                    self._stream.close()
                except OSError as cleanup:
                    if primary is None:
                        failure = cleanup
                        raise failure from None
                    primary.add_note("日志关闭也失败，原始刷新故障保留")
                finally:
                    self._closed = True

    @contextmanager
    def _writing(self) -> Generator[None]:
        """有界锁住一次完整段落；只在文件边界转换I/O故障，不在中间层记运行日志。"""
        if not self._lock.acquire(timeout=OUTPUT_JOIN_TIMEOUT_S):
            failure = _io_error(self._path, "等待写锁")
            raise failure
        try:
            yield
        except OSError as error:
            failure = _io_error(self._path, "写入或关闭")
            raise failure from error
        finally:
            self._lock.release()


_DEFAULT_WRITE_LINE = JobLog.write_line


def open_job_log(paths: StatePaths, record: JobRecord) -> tuple[JobLog, bool]:
    """只按领取事务已登记的路径创建或追加作业日志。

    Args:
        paths: initialize_state已建立的可信状态布局，只访问logs子树。
        record: 已有started_at和非空log_path的记录；领取时已原子确定唯一相对路径。

    Returns:
        日志实例和needs_header标记；新建或空文件为True，已有非空日志为False。
        文件不存在时在原登记路径排他新建，不重新选择时间名或编号后缀；
        调用者必须先write_header，再写中断段或执行。历史被清除与领取后尚未创建均明确说明“登记的日志文件不存在”。

    Raises:
        DefectError: 路径越出logs、软链接、非法显示名、缺开始时刻/登记路径或路径不匹配记录。
        ExternalError: 创建目录/文件、打开或权限失败，诊断含受限日志路径。

    Side Effects:
        只创建logs下目录/文件，不覆盖或截断。已有路径只追加，失败可能留下空文件，下一次needs_header仍为True。
        不计算新文件名、不更新数据库路径；同毫秒撞名在领取事务中已处理，文件只归该job_id。

    Time Semantics:
        先提交含日志路径的领取事务，再打开文件；恢复同一路径不随当前墙钟改名。
        创建冲突只核对本次路径是否已出现合法文件，不进行无界重新命名或重试。
    """
    if record.started_at is None or record.log_path is None:
        raise DefectError()
    display = record.display_name
    if (
        not display
        or len(display) > JOB_DISPLAY_NAME_MAX_CHARS
        or "/" in display
        or display in {".", ".."}
    ):
        raise DefectError()
    start = _storage.moment(record.started_at)
    basename = start.strftime("%Y-%m-%d_%H%M%S_") + f"{start.microsecond // 1000:03d}"
    expected = {f"logs/{display}/{basename}.log", f"logs/{display}/{basename}_{record.job_id}.log"}
    if record.log_path not in expected:
        raise DefectError()
    path = _safe_path(paths, record.log_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        # 排他创建只处理一次；恢复永远追加登记路径，不重新挑文件名。
        try:
            with path.open("x", encoding="utf-8"):
                pass
        except FileExistsError:
            if path.is_symlink() or not path.is_file():
                raise DefectError() from None
        needs_header = path.stat().st_size == 0
        return JobLog(path), needs_header
    except OSError as error:
        failure = _io_error(path, "创建")
        raise failure from error


def read_log_tail(paths: StatePaths, relative_path: str | None) -> LogTail:
    """有限读取日志尾部，区分未开始、已清除与真实故障。

    Args:
        paths: 显式状态布局，可信 root/logs，不从请求接收根目录。
        relative_path: 数据库保存的相对路径；None 表示作业尚未产生文件。

    Returns:
        None 路径为 not_started；文件不存在为 cleared，页面显示“作业日志已清除”；
        存在为 available，seek 尾部只读至多 JOB_LOG_TAIL_MAX_BYTES，再取最后 JOB_LOG_TAIL_LINES。
        UTF-8 首部半字符/半行舍弃并标 truncated，末尾尚未写完的行不作为完整行返回。

    Raises:
        DefectError: 绝对路径、..、解析后越出 logs、软链接指向越界或目标非普通文件。
        ExternalError: 非 FileNotFoundError 的权限/读取故障，不伪装已清除。

    Side Effects:
        无；只读有限尾部，不全量 read_text、不更改保留期或访问存储根。

    Time Semantics:
        单次同步本地尾读，允许看见执行中的最新完整行；不加 worker 写锁、不轮询等待下一行。
    """
    if relative_path is None:
        return LogTail("not_started", (), False)
    path = _safe_path(paths, relative_path)
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            start = max(0, size - JOB_LOG_TAIL_MAX_BYTES)
            stream.seek(start)
            data = stream.read(JOB_LOG_TAIL_MAX_BYTES)
    except FileNotFoundError:
        return LogTail("cleared", (), False)
    except OSError as error:
        failure = _io_error(path, "读取尾部")
        raise failure from error
    truncated = start > 0
    if start:
        # 不能知道起点是否恰好行首；保守舍弃首片段，也同时去掉UTF-8半字符。
        _, separator, data = data.partition(b"\n")
        if not separator:
            data = b""
    if data and not data.endswith(b"\n"):
        data = data.rpartition(b"\n")[0] + (b"\n" if b"\n" in data else b"")
        truncated = True
    lines = data.decode("utf-8", errors="replace").splitlines()
    return LogTail(
        "available",
        tuple(lines[-JOB_LOG_TAIL_LINES:]),
        truncated or len(lines) > JOB_LOG_TAIL_LINES,
    )


def read_log_chunk(
    paths: StatePaths,
    relative_path: str | None,
    *,
    offset: int = 0,
    limit_bytes: int = JOB_LOG_TAIL_MAX_BYTES,
) -> LogChunk:
    """按字节偏移增量读取完整日志行，供工具流式输出实时展示（ADR 0013）。

    Args:
        paths: 显式状态布局，只访问 logs 子树。
        relative_path: 数据库记录的相对日志路径；None 表示尚未创建日志文件。
        offset: 起始字节偏移，非负整数；超过文件当前长度时钳位到文件末尾。
        limit_bytes: 单次最多读取字节数，严格整数 1 至 JOB_LOG_TAIL_MAX_BYTES。

    Returns:
        LogChunk；仅返回已以换行收尾的完整行（单行超 limit_bytes 时强制推进偏移避免死循环）。

    Raises:
        DefectError: offset/limit_bytes 非法，或 relative_path 越界/为软链接/非普通文件。
        ExternalError: 非 FileNotFoundError 的文件读取故障。

    Side Effects:
        无（只读有限字节区间，不加载整份日志，不加写锁）。

    Time Semantics:
        同步本地读取当前落盘字节；由前端按短间隔轮询传入上一次 next_offset。
    """
    if (
        type(offset) is not int
        or offset < 0
        or type(limit_bytes) is not int
        or not 1 <= limit_bytes <= JOB_LOG_TAIL_MAX_BYTES
    ):
        raise DefectError()
    if relative_path is None:
        return LogChunk("not_started", 0, 0, 0, (), False)
    path = _safe_path(paths, relative_path)
    try:
        with path.open("rb") as stream:
            total = stream.seek(0, os.SEEK_END)
            start = min(offset, total)
            stream.seek(start)
            raw = stream.read(limit_bytes)
    except FileNotFoundError:
        return LogChunk("cleared", 0, 0, 0, (), False)
    except OSError as error:
        failure = _io_error(path, "增量读取")
        raise failure from error
    if not raw:
        return LogChunk("available", start, start, total, (), False)
    newline = raw.rfind(b"\n")
    if newline >= 0:
        complete = raw[: newline + 1]
    elif len(raw) >= limit_bytes:
        # 极端超长单行仍须推进偏移，防止前端在同一 offset 上反复读取死循环。
        complete = raw
    else:
        return LogChunk("available", start, start, total, (), False)
    next_offset = start + len(complete)
    lines = tuple(complete.decode("utf-8", errors="replace").splitlines())
    return LogChunk("available", start, next_offset, total, lines, next_offset < total)


def safe_log_path(paths: StatePaths, relative: str) -> Path:
    """校验并返回状态目录 logs 子树下的安全普通文件路径，供接口缓存预检与尾读共用。"""
    return _safe_path(paths, relative)


def _safe_path(paths: StatePaths, relative: str) -> Path:
    """验证每一级目录，拒绝链接和非普通目标；不信任数据库保存的路径。"""
    part = Path(relative)
    if part.is_absolute() or ".." in part.parts or not part.parts or part.parts[0] != "logs":
        raise DefectError()
    path = paths.root / part
    try:
        if not path.resolve().is_relative_to(paths.logs.resolve()) or path == paths.logs:
            raise DefectError()
        current = paths.root
        for component in part.parts:
            current = current / component
            if current.is_symlink():
                raise DefectError()
        if path.exists() and not path.is_file():
            raise DefectError()
    except OSError as error:
        failure = _io_error(path, "检查路径")
        raise failure from error
    return path


def _io_error(path: Path, operation: str) -> ExternalError:
    """固定诊断附日志身份和后果，不复制可能含秘密的底层错误消息。"""
    return ExternalError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.EXTERNAL,
                stage="作业日志",
                source="平台",
                objects=(DiagnosticObject(key="log_path", value=str(path)),),
                rule="作业日志必须可追加和读取",
                actual=f"{operation}失败",
                expected="在有限等待内完成日志I/O",
                consequence="日志可能不完整，本次操作失败",
                next_step="检查日志目录权限、磁盘空间和运行日志",
            ),
        )
    )


def _validate_summary(summary: JobSummary) -> None:
    """核对摘要组合但不重算结果，避免文件和数据库产生两个结论来源。"""
    if summary.state not in {JobState.COMPLETED, JobState.CANCELLED, JobState.INTERRUPTED}:
        raise DefectError()
    if (summary.state is JobState.COMPLETED) != (summary.outcome is not None):
        raise DefectError()
    _views.snapshot_data(
        ExecutionSnapshot(
            summary.progress, (), summary.artifacts, summary.tool_exit_code, summary.elapsed_s
        )
    )
    counts = (summary.total_items, summary.failed_items, summary.warning_count)
    progress = summary.progress
    expected = (
        (0, 0, 0)
        if progress is None
        else (progress.total_items, progress.failed_items, progress.warning_count)
    )
    if counts != expected or any(type(value) is not int or value < 0 for value in counts):
        raise DefectError()
    if (
        summary.failed_items > summary.total_items
        or not math.isfinite(summary.elapsed_s)
        or summary.elapsed_s < 0
    ):
        raise DefectError()
    if type(summary.aborted) is not bool or (
        summary.aborted and summary.state is not JobState.COMPLETED
    ):
        raise DefectError()

"""worker 执行 Hugging Face 镜像直连探测并保存最近一次结果；Web 只读取结果。"""

import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, NoReturn, Protocol, override
from urllib.parse import urlsplit

from sqlalchemy import text
from sqlalchemy.engine import Engine

from rdp.infra.db.utc import format_utc_text
from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    ExternalError,
)

MirrorStatus = Literal["effective", "ineffective", "unknown"]
# 监控页镜像探测默认端点与有界重试预算。
MIRROR_ENDPOINT = "https://hf-mirror.com"
_MIRROR_NETLOC = urlsplit(MIRROR_ENDPOINT).netloc
MIRROR_CHECK_INTERVAL_S = 60
HTTP_TIMEOUT_S = 10.0
HTTP_TOTAL_DEADLINE_S = 30.0
HTTP_MAX_BODY_BYTES = 2 * 1024 * 1024
HTTP_MAX_ATTEMPTS = 3
HTTP_BACKOFF_SECONDS = (1.0, 2.0)
_READ_CHUNK_BYTES = 64 * 1024
# 显式浏览器友好 UA，避免默认 Python-urllib 被镜像站 WAF/Cloudflare 以 403/1010 拦截。
_DEFAULT_USER_AGENT = "rdp-mirror-probe/1.0"


@dataclass(frozen=True)
class HttpResponse:
    """一次有界只读镜像探测的原始 HTTP 响应。

    Attributes:
        status: HTTP 状态码。
        headers: 响应头键值映射。
        body: 截断上限内的原始响应体字节。
    """

    status: int
    headers: Mapping[str, str]
    body: bytes


class HttpTransport(Protocol):
    """无代理、不跟随重定向的镜像探测传输契约；测试可注入内存替身。"""

    def request(
        self, method: str, url: str, *, headers: Mapping[str, str], timeout_s: float
    ) -> HttpResponse:
        """发送单次无代理、不自动跳转的 HTTP 请求。"""
        ...


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """拒绝自动重定向，把 3xx 原样交回调用方判断镜像是否回跳官方站。"""

    @override
    def redirect_request(
        self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        return None


class _BodyTooLargeError(Exception):
    """镜像响应体超过上限时立即中止读取。"""


class UrllibTransport:
    """基于标准库 urllib 的直连（无代理）、不跟随重定向镜像探测传输。"""

    def request(
        self, method: str, url: str, *, headers: Mapping[str, str], timeout_s: float
    ) -> HttpResponse:
        """发送一次无代理、不跟随重定向的有界 HTTP 请求。

        Args:
            method: HEAD 或 GET。
            url: 镜像站 HTTPS URL。
            headers: 可选附加请求头（不得写入日志）。
            timeout_s: 单次连接/读取超时上限（秒）。

        Returns:
            包含原始状态码、响应头和响应体的 HttpResponse。

        Raises:
            OSError: 连接或 TLS 失败。
            ExternalError: 方法非法、主机越界、总耗时超限或响应体超限。

        Side Effects:
            直连镜像站，不读取代理环境变量，不写文件或日志。

        Time Semantics:
            受 min(timeout_s, HTTP_TOTAL_DEADLINE_S) 总截止约束，不自行重试。
        """
        if method not in ("GET", "HEAD"):
            _raise_external("download.invalid_method", "镜像请求方法不是只读方法")
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc != _MIRROR_NETLOC or parsed.fragment:
            _raise_external("download.invalid_url", "镜像请求地址不安全")
        merged_headers = dict(headers)
        if not any(key.lower() == "user-agent" for key in merged_headers):
            merged_headers["User-Agent"] = _DEFAULT_USER_AGENT
        try:
            return _urllib_request(
                method,
                url,
                merged_headers,
                min(timeout_s, HTTP_TOTAL_DEADLINE_S),
                HTTP_MAX_BODY_BYTES,
            )
        except _BodyTooLargeError:
            _raise_external("download.http_body_limit", "镜像响应体超过上限")
        except TimeoutError:
            _raise_external("download.http_deadline", "镜像请求超过总时长")
        except OSError:
            raise OSError("镜像连接失败") from None


def _urllib_request(
    method: str,
    url: str,
    headers: Mapping[str, str],
    timeout_s: float,
    max_body_bytes: int,
) -> HttpResponse:
    """执行单次直连、禁用跳转且受总时长与体积保护的 urllib 请求。"""
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    request = urllib.request.Request(url, headers=dict(headers), method=method)  # noqa: S310
    try:
        response = opener.open(request, timeout=timeout_s)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        chunks: list[bytes] = []
        size = 0
        deadline = time.monotonic() + timeout_s
        while True:
            chunk = response.read(min(_READ_CHUNK_BYTES, max_body_bytes + 1 - size))
            size += len(chunk)
            if size > max_body_bytes:
                raise _BodyTooLargeError
            if time.monotonic() >= deadline:
                raise TimeoutError("镜像响应读取超过总时长")
            if not chunk:
                break
            chunks.append(chunk)
        status = response.status
        if not isinstance(status, int):
            raise OSError("镜像响应状态无效")
        headers_out: dict[str, str] = {}
        for name, value in response.headers.items():
            headers_out[name] = value
        return HttpResponse(status=status, headers=headers_out, body=b"".join(chunks))


def _raise_external(
    rule: str, actual: str, *, next_step: str = "检查镜像连接和网络直连规则后重试"
) -> NoReturn:
    """抛出不回显上游原始正文的外部探测诊断。"""
    raise ExternalError(
        (
            Diagnostic(
                level=DiagnosticLevel.ERROR,
                category=DiagnosticCategory.EXTERNAL,
                stage="镜像探测",
                source="平台",
                objects=(),
                rule=rule,
                actual=actual,
                expected="镜像服务正常可用",
                consequence="本次镜像探测未通过",
                next_step=next_step,
            ),
        )
    ) from None


def _probe_request(
    transport: HttpTransport,
    method: str,
    url: str,
    sleep: Callable[[float], None],
) -> HttpResponse:
    """向镜像发送单次探测并在限流或 5xx 时按有界退避重试。"""
    last_reason = "镜像连接或服务失败，重试耗尽"
    for attempt in range(HTTP_MAX_ATTEMPTS):
        try:
            response = transport.request(method, url, headers={}, timeout_s=HTTP_TIMEOUT_S)
        except ExternalError as error:
            code = error.diagnostics[0].rule
            last_reason = {
                "download.http_deadline": "镜像请求超过总时长，重试耗尽",
                "download.http_body_limit": "镜像响应超过上限，重试耗尽",
            }.get(code, "镜像连接或服务失败，重试耗尽")
            response = None
        except OSError:
            last_reason = "镜像连接失败，重试耗尽"
            response = None
        if response is not None:
            if response.status != 429 and not 500 <= response.status <= 599:
                return response
            last_reason = "镜像限流或服务不可用，重试耗尽"
        if attempt < HTTP_MAX_ATTEMPTS - 1:
            sleep(HTTP_BACKOFF_SECONDS[attempt])
    _raise_external("download.request_failed", last_reason)


def probe_mirror(transport: HttpTransport, *, sleep: Callable[[float], None]) -> None:
    """检查镜像首页与 API 是否正常直连且未重定向至官方站。

    Args:
        transport: 无代理、不跟随重定向的传输实现。
        sleep: 重试等待回调（单位秒）。

    Returns:
        无；两项探测均返回 2xx 才视为生效。

    Raises:
        ExternalError: 出现 3xx 跳转、非 2xx 响应或重试耗尽。

    Side Effects:
        向 hf-mirror.com 发起只读 HEAD / 与 API GET 请求。

    Time Semantics:
        受 HTTP_MAX_ATTEMPTS 与 HTTP_TOTAL_DEADLINE_S 约束。
    """
    for method, url in (
        ("HEAD", f"{MIRROR_ENDPOINT}/"),
        ("GET", f"{MIRROR_ENDPOINT}/api/datasets/lerobot/pusht"),
    ):
        response = _probe_request(transport, method, url, sleep)
        if 300 <= response.status < 400:
            _raise_external(
                "download.mirror_redirect",
                "镜像不生效，返回重定向",
                next_step="关闭 VPN，或让 hf-mirror.com 走直连后重试",
            )
        if not 200 <= response.status < 300:
            _raise_external("download.mirror_unavailable", "镜像探测失败")


@dataclass(frozen=True)
class MirrorResult:
    """最近一次镜像检查的结论。

    Attributes:
        status: 生效、不生效或未知。
        checked_at: 检查完成时刻，带时区。
    """

    status: MirrorStatus
    checked_at: datetime


def check_mirror(
    engine: Engine, transport: HttpTransport, *, now: datetime, sleep: Callable[[float], None]
) -> MirrorResult:
    """检查镜像并把结果保存到数据库。

    Args:
        engine: 平台数据库引擎。
        transport: 不走代理、不跟随重定向的镜像传输。
        now: 本次检查的带时区时间。
        sleep: 探测重试等待，参数单位秒。

    Returns:
        本次结果；外部探测失败转换为未知或不生效。

    Raises:
        SQLAlchemyError: 结果写入失败。
        InputError: now 不含有效时区。

    Side Effects:
        访问镜像并更新数据库中的唯一结果。

    Time Semantics:
        复用有界超时和重试；时间由调用方提供。
    """
    timestamp = format_utc_text(now)
    try:
        probe_mirror(transport, sleep=sleep)
        status: MirrorStatus = "effective"
    except ExternalError as error:
        status = (
            "ineffective"
            if any(item.rule == "download.mirror_redirect" for item in error.diagnostics)
            else "unknown"
        )
    with engine.begin() as connection:
        connection.execute(
            text(
                "INSERT INTO monitoring_mirror (id, status, checked_at) VALUES (1, :status, :time) "
                "ON CONFLICT(id) DO UPDATE SET status=excluded.status, checked_at=excluded.checked_at"
            ),
            {"status": status, "time": timestamp},
        )
    return MirrorResult(status, datetime.fromisoformat(timestamp))


def latest_mirror(engine: Engine) -> MirrorResult | None:
    """读取最近一次已保存的镜像结果。

    Args:
        engine: 平台数据库引擎。

    Returns:
        最近一次结果；从未检查时为 None。

    Raises:
        SQLAlchemyError: 读取数据库失败。

    Side Effects:
        只读取数据库，不访问网络。

    Time Semantics:
        返回最后完成并保存的检查时间。
    """
    with engine.connect().execution_options(rdp_read_only=True) as connection:
        row = connection.execute(
            text("SELECT status, checked_at FROM monitoring_mirror WHERE id=1")
        ).first()
    if row is None or row.checked_at is None:
        return None
    status: MirrorStatus = row.status
    return MirrorResult(status, datetime.fromisoformat(row.checked_at))

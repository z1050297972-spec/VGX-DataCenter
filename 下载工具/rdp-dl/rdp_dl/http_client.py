"""零三方依赖 HTTP 客户端：显式 UA、同域保权跳转、代理显式控制、Range 续传与限速。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
import hashlib
import http.client
import os
from pathlib import Path
import socket
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urljoin, urlsplit

from rdp_dl import __version__

DEFAULT_USER_AGENT = os.environ.get("RDP_DL_USER_AGENT", f"rdp-dl/{__version__}")
MAX_REDIRECT_HOPS = 8
DEFAULT_TIMEOUT_S = 30.0
STREAM_CHUNK_BYTES = 256 * 1024


class HttpStatusError(Exception):
    """带脱敏状态码与诊断信息的 HTTP 错误（绝不泄露 token 或签名查询串）。"""

    def __init__(
        self,
        status: int,
        url: str,
        message: str,
        *,
        retry_after_s: float | None = None,
        body_snippet: str = "",
    ) -> None:
        self.status = status
        self.safe_url = redact_url(url)
        self.retry_after_s = retry_after_s
        self.body_snippet = body_snippet
        super().__init__(f"HTTP {status} ({self.safe_url}): {message}")


class RedirectBlockedError(Exception):
    """重定向违反安全或直连镜像策略（如镜像 308 回官方站或公开匿名落入海外 AWS CDN）。"""

    def __init__(self, target_url: str, reason: str) -> None:
        self.safe_target = redact_url(target_url)
        self.reason = reason
        super().__init__(f"{reason} -> {self.safe_target}")


class LowSpeedError(OSError):
    """文件进度感知低速断连异常（保留 .part 供 Range 重连换新 CDN 连接）。"""


def redact_url(url: str) -> str:
    """剥离查询串与用户信息，避免日志泄露预签名参数或凭据。"""
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if parsed.port:
        host = f"{host}:{parsed.port}"
    return f"{parsed.scheme}://{host}{parsed.path}"


def parse_retry_after(headers: Mapping[str, str], *, max_s: float = 60.0) -> float | None:
    """解析 Retry-After 秒数并限制上限。"""
    raw = next((v for k, v in headers.items() if k.lower() == "retry-after"), None)
    if raw is None:
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    if val <= 0:
        return None
    return min(val, max_s)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止 urllib 自动跳转，确保每跳都经过安全与同域鉴权检查。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


class RateLimiter:
    """线程安全的全局令牌桶限速器；limit_bytes_per_s <= 0 表示不限速。"""

    def __init__(self, limit_bytes_per_s: int = 0) -> None:
        self._rate = max(0, int(limit_bytes_per_s))
        self._lock = threading.Lock()
        self._tokens = float(self._rate)
        self._last = time.monotonic()

    def consume(self, nbytes: int, should_stop: Callable[[], bool] | None = None) -> None:
        if self._rate <= 0 or nbytes <= 0:
            return
        remaining = float(nbytes)
        while remaining > 0:
            if should_stop is not None and should_stop():
                raise InterruptedError("限速等待期间收到中断信号")
            with self._lock:
                now = time.monotonic()
                elapsed = max(0.0, now - self._last)
                self._last = now
                self._tokens = min(float(self._rate), self._tokens + elapsed * self._rate)
                if self._tokens >= remaining:
                    self._tokens -= remaining
                    return
                if self._tokens > 0:
                    remaining -= self._tokens
                    self._tokens = 0.0
                sleep_s = min(0.25, remaining / self._rate)
            time.sleep(sleep_s)


@dataclass(frozen=True)
class SimpleResponse:
    """内存响应快照（用于 API/JSON/元数据请求）。"""

    status: int
    headers: dict[str, str]
    body: bytes
    final_url: str


def _normalize_headers(raw_headers: Any) -> dict[str, str]:
    """保留多条 Link 头，其余响应头做大小写归并。"""
    out: dict[str, str] = {}
    for name, value in raw_headers.items():
        existing = next((k for k in out if k.lower() == name.lower()), name)
        if name.lower() == "link" and existing in out:
            out[existing] += ", " + value
        else:
            out[existing] = value
    return out


def _parse_host_ip_overrides(raw: str) -> dict[str, tuple[str, ...]]:
    """解析环境变量 RDP_DL_HOST_IPS（格式: host1=ip1,ip2;host2=ip3），用于直连锁定低延迟 CDN PoP。"""
    out: dict[str, tuple[str, ...]] = {}
    for entry in raw.split(";"):
        entry = entry.strip()
        if not entry or "=" not in entry:
            continue
        host, ips_raw = entry.split("=", 1)
        host = host.strip().lower()
        ips = tuple(ip.strip() for ip in ips_raw.split(",") if ip.strip())
        if host and ips:
            out[host] = ips
    return out


class _PinnedHTTPConnection(http.client.HTTPConnection):
    """直连指定 IP 但保留原始 Host 请求头的 HTTP/1.1 连接。"""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        connect_ip: str,
        timeout: float,
        source_address: tuple[str, int] | None = None,
    ) -> None:
        super().__init__(host, port, timeout=timeout, source_address=source_address)
        self._connect_ip = connect_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._connect_ip, self.port), self.timeout, self.source_address)
        with suppress(OSError):
            self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """直连指定 IP 但严格保留原始域名的 TLS SNI 与证书主机名校验。"""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        connect_ip: str,
        timeout: float,
        context: ssl.SSLContext,
        source_address: tuple[str, int] | None = None,
    ) -> None:
        super().__init__(host, port, timeout=timeout, source_address=source_address, context=context)
        self._connect_ip = connect_ip

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._connect_ip, self.port), self.timeout, self.source_address)
        with suppress(OSError):
            raw_sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)
        except Exception:
            with suppress(OSError):
                raw_sock.close()
            raise


class _PooledResponse:
    """包装 http.client.HTTPResponse：完整读至 EOF 且服务端保活时归还线程本地长连接池，否则销毁连接。"""

    def __init__(
        self,
        pool: dict[tuple[str, str, int], http.client.HTTPConnection],
        key: tuple[str, str, int],
        conn: http.client.HTTPConnection,
        resp: http.client.HTTPResponse,
    ) -> None:
        self._pool = pool
        self._key = key
        self._conn = conn
        self._resp = resp
        self.status = resp.status
        self.headers = resp.headers
        self._closed = False

    def read(self, amt: int | None = None) -> bytes:
        return self._resp.read(amt)

    def read1(self, amt: int = -1) -> bytes:
        return self._resp.read1(amt)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._resp.isclosed() and not self._resp.will_close:
                # 响应体已完整消费且连接保活：保留在当前线程的长连接池中供下次零握手复用
                return
            with suppress(Exception):
                self._resp.close()
            with suppress(Exception):
                self._conn.close()
            if self._pool.get(self._key) is self._conn:
                self._pool.pop(self._key, None)
        except Exception:
            with suppress(Exception):
                self._conn.close()
            if self._pool.get(self._key) is self._conn:
                self._pool.pop(self._key, None)

    def __enter__(self) -> _PooledResponse:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


class HttpClient:
    """受控 HTTP 客户端：支持代理模式、直连 HTTP/1.1 Keep-Alive 连接池、显式 UA、逐跳安全重定向与流式 Range 传输。"""

    def __init__(
        self,
        *,
        proxy_mode: str = "none",
        user_agent: str = DEFAULT_USER_AGENT,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        block_official_redirect_from_mirror: bool = False,
        mirror_host: str = "",
        allow_insecure_local_http: bool = False,
        rate_limiter: RateLimiter | None = None,
    ) -> None:
        self.proxy_mode = proxy_mode
        self.user_agent = user_agent
        self.timeout_s = timeout_s
        self.block_official_redirect_from_mirror = block_official_redirect_from_mirror
        self.mirror_host = mirror_host.lower()
        self.allow_insecure_local_http = allow_insecure_local_http
        self.rate_limiter = rate_limiter or RateLimiter(0)
        self._opener = self._build_opener(proxy_mode)
        self._ssl_ctx = ssl.create_default_context()
        self._local = threading.local()
        self._warn_lock = threading.Lock()
        self._warned_aws_cdn = False
        self._host_ip_overrides = _parse_host_ip_overrides(os.environ.get("RDP_DL_HOST_IPS", ""))
        src_ip = os.environ.get("RDP_DL_SOURCE_IP", "").strip()
        self._source_address: tuple[str, int] | None = (src_ip, 0) if src_ip else None
        self._rr_lock = threading.Lock()
        self._rr_counter = 0
        self._connect_sem = threading.Semaphore(4)

    def _next_pinned_ip(self, ips: tuple[str, ...]) -> str:
        with self._rr_lock:
            idx = self._rr_counter % len(ips)
            self._rr_counter += 1
        return ips[idx]

    def _thread_pool(self) -> dict[tuple[str, str, int], http.client.HTTPConnection]:
        pool = getattr(self._local, "pool", None)
        if pool is None:
            pool = {}
            self._local.pool = pool
        return pool

    def _open_direct_keepalive(
        self,
        method: str,
        url: str,
        req_headers: dict[str, str],
    ) -> _PooledResponse:
        """无代理直连模式走线程本地 HTTP/1.1 Keep-Alive 长连接池，避免海量小文件反复 TLS 握手。"""
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        host = parsed.hostname or ""
        port = parsed.port or (443 if scheme == "https" else 80)
        target_path = (parsed.path or "/") + (f"?{parsed.query}" if parsed.query else "")
        key = (scheme, host.lower(), port)
        pool = self._thread_pool()
        headers = dict(req_headers)
        headers.setdefault("Connection", "keep-alive")
        pinned_ips = self._host_ip_overrides.get(host.lower())

        for attempt in range(3):
            conn = pool.get(key)
            reused = conn is not None and conn.sock is not None
            # 若配置了 fast-PoP IP：前两次优先轮换快节点（第 1 次重连/换 IP，第 2 次仍换另一快节点），仅连续 2 次失败才回退默认 DNS
            use_pinned = bool(pinned_ips) and (reused or attempt < 2)
            if not reused:
                if conn is not None:
                    with suppress(Exception):
                        conn.close()
                    pool.pop(key, None)
                if use_pinned and pinned_ips:
                    connect_ip = self._next_pinned_ip(pinned_ips)
                    if scheme == "https":
                        conn = _PinnedHTTPSConnection(
                            host,
                            port,
                            connect_ip=connect_ip,
                            timeout=self.timeout_s,
                            context=self._ssl_ctx,
                            source_address=self._source_address,
                        )
                    else:
                        conn = _PinnedHTTPConnection(
                            host,
                            port,
                            connect_ip=connect_ip,
                            timeout=self.timeout_s,
                            source_address=self._source_address,
                        )
                elif scheme == "https":
                    conn = http.client.HTTPSConnection(host, port, timeout=self.timeout_s, context=self._ssl_ctx)
                else:
                    conn = http.client.HTTPConnection(host, port, timeout=self.timeout_s)
            try:
                assert conn is not None
                if not reused:
                    with self._connect_sem:
                        conn.connect()
                    pool[key] = conn
                conn.request(method, target_path, headers=headers)
                http_resp = conn.getresponse()
                return _PooledResponse(pool, key, conn, http_resp)
            except (http.client.HTTPException, OSError):
                with suppress(Exception):
                    if conn is not None:
                        conn.close()
                if pool.get(key) is conn:
                    pool.pop(key, None)
                if (reused or use_pinned) and attempt < 2:
                    # 复用连接被对端关闭或指定 PoP 瞬断时，优先轮换其他快节点，连续失败才回退默认 DNS
                    continue
                raise
        raise RuntimeError("Unreachable keep-alive loop exit")

    @staticmethod
    def _build_opener(proxy_mode: str) -> urllib.request.OpenerDirector:
        if proxy_mode == "none":
            return urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
        if proxy_mode == "auto":
            return urllib.request.build_opener(_NoRedirectHandler())
        return urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy_mode, "https": proxy_mode}),
            _NoRedirectHandler(),
        )

    def _validate_target_url(self, target_url: str, *, origin_host: str, had_token: bool = False) -> None:
        parsed = urlsplit(target_url)
        host = (parsed.hostname or "").lower()
        if not host or parsed.username is not None or parsed.password is not None:
            raise RedirectBlockedError(target_url, "目标地址缺少主机名或包含敏感用户信息")
        if parsed.scheme != "https":
            if not (self.allow_insecure_local_http and parsed.scheme == "http" and host in ("127.0.0.1", "localhost")):
                raise RedirectBlockedError(target_url, "拒绝非 HTTPS 地址")
        if self.block_official_redirect_from_mirror and self.mirror_host and origin_host == self.mirror_host:
            if host == "huggingface.co" or host.endswith(".huggingface.co"):
                raise RedirectBlockedError(
                    target_url,
                    "镜像站把请求重定向回了 huggingface.co（通常是 VPN 全局模式导致镜像直连失效；"
                    "请切回规则分流/直连，或显式加 --allow-official-redirect）",
                )
            if host == "us.aws.cdn.hf.co" or host.endswith(".aws.cdn.hf.co"):
                if not had_token:
                    raise RedirectBlockedError(
                        target_url,
                        "镜像站将公开匿名下载重定向至海外 AWS CDN (us.aws.cdn.hf.co)，可能误耗 VPN 流量；"
                        "请检查 Clash 规则分流或镜像节点状态，或显式加 --allow-official-redirect",
                    )
                with self._warn_lock:
                    if not self._warned_aws_cdn:
                        self._warned_aws_cdn = True
                        print(
                            f"[warn] 镜像站携带 Token 下载重定向至海外 CDN ({host})，请注意代理分流策略",
                            file=sys.stderr,
                            flush=True,
                        )

    def _headers_for_hop(
        self,
        url: str,
        *,
        origin_netloc: str,
        token: str | None,
        extra_headers: Mapping[str, str] | None,
    ) -> dict[str, str]:
        headers: dict[str, str] = {"User-Agent": self.user_agent}
        if extra_headers:
            for k, v in extra_headers.items():
                if k.lower() != "authorization":
                    headers[k] = v
        # 同域（例如 hf-mirror.com -> hf-mirror.com/api/resolve-cache/...）保留 Authorization；
        # 跳转到任何外部 CDN/S3/Xet 主机时立即剥离令牌！
        if token and urlsplit(url).netloc.lower() == origin_netloc:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def open_follow_redirects(
        self,
        method: str,
        url: str,
        *,
        token: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
        max_hops: int = MAX_REDIRECT_HOPS,
    ) -> tuple[Any, str, int, dict[str, str]]:
        """打开连接并手动安全跟随重定向，返回 (response_handle, final_url, status, headers)。"""
        origin_parsed = urlsplit(url)
        origin_netloc = origin_parsed.netloc.lower()
        origin_host = (origin_parsed.hostname or "").lower()
        current = url
        for hop in range(max_hops + 1):
            self._validate_target_url(current, origin_host=origin_host, had_token=bool(token))
            req_headers = self._headers_for_hop(
                current, origin_netloc=origin_netloc, token=token, extra_headers=extra_headers
            )
            if self.proxy_mode == "none":
                resp: Any = self._open_direct_keepalive(method, current, req_headers)
            else:
                req = urllib.request.Request(current, headers=req_headers, method=method)
                try:
                    resp = self._opener.open(req, timeout=self.timeout_s)
                except urllib.error.HTTPError as err:
                    resp = err
            status = int(getattr(resp, "status", 0) or 0)
            headers = _normalize_headers(resp.headers)
            if status in (301, 302, 303, 307, 308):
                loc = next((v for k, v in headers.items() if k.lower() == "location"), None)
                # 排干重定向短响应体，确保 Keep-Alive 长连接可留在池中被下一文件零握手复用
                with suppress(Exception):
                    resp.read(65536)
                resp.close()
                if not loc or hop == max_hops:
                    raise HttpStatusError(status, current, "重定向缺少 Location 或超过最大跳数")
                current = urljoin(current, loc)
                continue
            return resp, current, status, headers
        raise HttpStatusError(0, url, "重定向跳数超限")

    def request_bytes(
        self,
        method: str,
        url: str,
        *,
        token: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
        max_bytes: int = 32 * 1024 * 1024,
        retries: int = 3,
    ) -> SimpleResponse:
        """发送小型只读请求（API/树清单/info.json），自动处理同域 307 与 429/5xx 退避重试。"""
        backoff = (1.0, 2.5, 5.0)
        last_err: Exception | None = None
        for attempt in range(max(1, retries)):
            try:
                resp, final_url, status, headers = self.open_follow_redirects(
                    method, url, token=token, extra_headers=extra_headers
                )
                with resp:
                    chunks: list[bytes] = []
                    total = 0
                    while True:
                        chunk = resp.read(min(65536, max_bytes + 1 - total))
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            raise ValueError(f"响应体超过 {max_bytes} 字节上限")
                        chunks.append(chunk)
                    body = b"".join(chunks)
                if status == 429 or 500 <= status <= 599:
                    retry_after = parse_retry_after(headers)
                    snippet = body[:160].decode("utf-8", "replace").strip()
                    last_err = HttpStatusError(
                        status, final_url, snippet or "限流或服务端暂时不可用", retry_after_s=retry_after
                    )
                    if attempt < retries - 1:
                        time.sleep(retry_after if retry_after is not None else backoff[min(attempt, len(backoff) - 1)])
                        continue
                    raise last_err
                return SimpleResponse(status=status, headers=headers, body=body, final_url=final_url)
            except (RedirectBlockedError, ValueError):
                raise
            except (OSError, HttpStatusError) as exc:
                last_err = exc
                if attempt < retries - 1:
                    time.sleep(backoff[min(attempt, len(backoff) - 1)])
                    continue
                raise
        assert last_err is not None
        raise last_err

    def stream_to_part(
        self,
        url: str,
        part_path: Path,
        *,
        expected_size: int,
        lfs_sha256: str | None,
        token: str | None = None,
        on_chunk: Callable[[int], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        should_abort_low_speed: Callable[[], str | None] | None = None,
    ) -> tuple[int, str | None]:
        """流式下载单文件到 .part，支持 HTTP Range 断点续传与零字节起流式哈希。

        Returns:
            (written_total_size, streaming_digest_or_none)
            若从偏移 0 完整写完，直接返回流式计算的摘要（LFS=SHA256 / Git=blob SHA1），避免二次读盘；
            若经 Range 续传，返回 None，由调用方做完整哈希复核。
        """
        offset = part_path.stat().st_size if part_path.exists() else 0
        if offset > expected_size:
            part_path.unlink(missing_ok=True)
            offset = 0
        if offset == expected_size and expected_size > 0:
            return offset, None

        extra_headers: dict[str, str] = {}
        if offset > 0:
            extra_headers["Range"] = f"bytes={offset}-"

        resp, final_url, status, headers = self.open_follow_redirects(
            "GET", url, token=token, extra_headers=extra_headers
        )
        with resp:
            if status == 416:
                # 偏移超出远端范围，重置 .part 重试
                part_path.unlink(missing_ok=True)
                raise HttpStatusError(status, final_url, "Range 偏移无效，已重置 .part")
            if status not in (200, 206):
                snippet = resp.read(200).decode("utf-8", "replace").strip()
                raise HttpStatusError(
                    status,
                    final_url,
                    snippet or "下载请求被拒绝或失败",
                    retry_after_s=parse_retry_after(headers),
                    body_snippet=snippet,
                )

            resuming = False
            if status == 206 and offset > 0:
                cr = next((v for k, v in headers.items() if k.lower() == "content-range"), "")
                if cr.startswith(f"bytes {offset}-"):
                    resuming = True
                else:
                    offset = 0
            elif status == 200:
                offset = 0

            hasher: Any = None
            if not resuming:
                if lfs_sha256 is not None:
                    hasher = hashlib.sha256()
                else:
                    hasher = hashlib.sha1(usedforsecurity=False)
                    hasher.update(f"blob {expected_size}\0".encode("ascii"))

            mode = "ab" if resuming else "wb"
            written = offset
            last_stall_check = time.monotonic()
            read_fn = getattr(resp, "read1", resp.read)
            with part_path.open(mode) as out_fp:
                while True:
                    if should_stop is not None and should_stop():
                        raise InterruptedError("下载收到中断信号")
                    chunk = read_fn(STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    self.rate_limiter.consume(len(chunk), should_stop=should_stop)
                    out_fp.write(chunk)
                    if hasher is not None:
                        hasher.update(chunk)
                    written += len(chunk)
                    if on_chunk is not None:
                        on_chunk(len(chunk))
                    if should_abort_low_speed is not None and written < expected_size:
                        now_m = time.monotonic()
                        if now_m - last_stall_check >= 0.5:
                            last_stall_check = now_m
                            stall_reason = should_abort_low_speed()
                            if stall_reason:
                                out_fp.flush()
                                raise LowSpeedError(stall_reason)
                out_fp.flush()
            return written, (hasher.hexdigest() if hasher is not None else None)

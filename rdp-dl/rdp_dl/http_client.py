"""零三方依赖 HTTP 客户端：显式 UA、同域保权跳转、代理显式控制、Range 续传与限速。"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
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
    """重定向违反安全或直连镜像策略（如镜像 308 回官方站）。"""

    def __init__(self, target_url: str, reason: str) -> None:
        self.safe_target = redact_url(target_url)
        self.reason = reason
        super().__init__(f"{reason} -> {self.safe_target}")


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


class HttpClient:
    """受控 HTTP 客户端：支持代理模式、显式 UA、逐跳安全重定向与流式 Range 传输。"""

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

    def _validate_target_url(self, target_url: str, *, origin_host: str) -> None:
        parsed = urlsplit(target_url)
        host = (parsed.hostname or "").lower()
        if not host or parsed.username is not None or parsed.password is not None:
            raise RedirectBlockedError(target_url, "目标地址缺少主机名或包含敏感用户信息")
        if parsed.scheme != "https":
            if not (self.allow_insecure_local_http and parsed.scheme == "http" and host in ("127.0.0.1", "localhost")):
                raise RedirectBlockedError(target_url, "拒绝非 HTTPS 地址")
        if (
            self.block_official_redirect_from_mirror
            and self.mirror_host
            and origin_host == self.mirror_host
            and (host == "huggingface.co" or host.endswith(".huggingface.co"))
        ):
            raise RedirectBlockedError(
                target_url,
                "镜像站把请求重定向回了 huggingface.co（通常是 VPN 全局模式导致镜像直连失效；"
                "请切回规则分流/直连，或显式加 --allow-official-redirect）",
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
            self._validate_target_url(current, origin_host=origin_host)
            req_headers = self._headers_for_hop(
                current, origin_netloc=origin_netloc, token=token, extra_headers=extra_headers
            )
            req = urllib.request.Request(current, headers=req_headers, method=method)
            try:
                resp = self._opener.open(req, timeout=self.timeout_s)
            except urllib.error.HTTPError as err:
                resp = err
            status = int(getattr(resp, "status", 0) or 0)
            headers = _normalize_headers(resp.headers)
            if status in (301, 302, 303, 307, 308):
                loc = next((v for k, v in headers.items() if k.lower() == "location"), None)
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
            with part_path.open(mode) as out_fp:
                while True:
                    if should_stop is not None and should_stop():
                        raise InterruptedError("下载收到中断信号")
                    chunk = resp.read(STREAM_CHUNK_BYTES)
                    if not chunk:
                        break
                    self.rate_limiter.consume(len(chunk), should_stop=should_stop)
                    out_fp.write(chunk)
                    if hasher is not None:
                        hasher.update(chunk)
                    written += len(chunk)
                    if on_chunk is not None:
                        on_chunk(len(chunk))
                out_fp.flush()
            return written, (hasher.hexdigest() if hasher is not None else None)

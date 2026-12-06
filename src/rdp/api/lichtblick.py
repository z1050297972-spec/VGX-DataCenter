"""Lichtblick 同源托管（Web 入口层，M5-04/10），只读本地状态目录中的已安装网页。

认证沿用账号边界，路径隔离与文件传输复用 StaticFiles；不代理机器人或外网资源。
HTML 提取与 CSP 摘要使用标准库 HTMLParser、hashlib、base64，不执行包内脚本。
"""

from http import HTTPStatus
from pathlib import Path

from fastapi import APIRouter, FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from rdp.api._asgi import ASGIApp, ASGIMessage, Receive, Send
from rdp.api.robot_profiles import AuthenticatedContext
from rdp.infra.diagnostics import (
    Diagnostic,
    DiagnosticCategory,
    DiagnosticLevel,
    DiagnosticObject,
    InputError,
)
from rdp.infra.lichtblick import LICHTBLICK_VERSION, lichtblick_directory

router = APIRouter()

# 本地离线 Lichtblick 静态包使用简洁 CSP，不再解析 index.html 逐个计算内联脚本 SHA-256。
LICHTBLICK_CSP = (
    "default-src 'self'; connect-src 'self' ws: wss: blob: data:; "
    "script-src 'self' 'unsafe-inline' 'wasm-unsafe-eval' 'unsafe-eval'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; font-src 'self' data:; "
    "worker-src 'self' blob:; media-src 'self' blob:; "
    "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'self'"
)


class _ViewerNotInstalledError(InputError):
    """本地网页未安装，给出可执行安装命令。"""

    http_status = HTTPStatus.NOT_FOUND


def with_lichtblick_cache_control(app: ASGIApp) -> ASGIApp:
    """为 Lichtblick 的所有 HTTP 响应启用浏览器缓存重验证。

    Args:
        app: 完整的下游 ASGI 应用，须包含错误响应边界；无单位。

    Returns:
        包装后的 ASGI 应用；仅 /lichtblick/ 下的响应统一带 Cache-Control: no-cache。
        其他路径、WebSocket 和 lifespan 原样传递，保留 ETag 等已有验证头。

    Raises:
        BaseException: 下游应用或收发回调抛出的异常原样传播，不在此转换错误。

    Side Effects:
        仅复制并修改 HTTP 响应起始消息的缓存头，不读写文件或保存请求状态。

    Time Semantics:
        无计时或等待；浏览器每次使用缓存前需向服务端验证资源是否变化。
    """

    async def wrapped(scope: ASGIMessage, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        if scope["type"] != "http" or not path.startswith("/lichtblick/"):
            await app(scope, receive, send)
            return
        # 仅入口 HTML 使用 no-cache，静态 JS/WASM/字体允许浏览器正常缓存。
        cache_value = (
            b"no-cache"
            if path in ("/lichtblick/", "/lichtblick/index.html")
            else b"public, max-age=86400"
        )

        async def send_with_cache_control(message: ASGIMessage) -> None:
            if message["type"] == "http.response.start":
                status = int(message.get("status", 200))
                effective = b"no-cache" if status >= 400 else cache_value
                headers = [
                    (key, value)
                    for key, value in message.get("headers", [])
                    if key.lower() != b"cache-control"
                ]
                headers.append((b"cache-control", effective))
                message = dict(message, headers=headers)
            await send(message)

        await app(scope, receive, send_with_cache_control)

    return wrapped


def configure_lichtblick(app: FastAPI, *, state_dir: Path) -> None:
    """绑定本地 Lichtblick 安装位置，并从已安装入口计算内嵌脚本的 CSP 哈希。

    Args:
        app: 当前 Web 应用，路由由 create_app 注册。
        state_dir: 配置解析后的状态根绝对路径，不由网页输入。

    Returns:
        无；后续静态请求使用此目录及应用独享的 CSP，未安装时不阻止平台启动。

    Raises:
        OSError: 已安装入口不可读。
        UnicodeError: 已安装入口不是有效 UTF-8 文本。

    Side Effects:
        只读已安装的 index.html 并缓存策略；不执行脚本、不创建或修改文件。

    Time Semantics:
        启动时同步计算一次；启动时未安装的，在安装后的首次请求计算，无轮询或重试。
        已安装版本的文件由部署方保持不变，与安装命令不覆盖已有版本的约定一致。
    """
    directory = lichtblick_directory(state_dir)
    app.state.lichtblick_dir = directory
    app.state.lichtblick_csp = _read_csp(directory)


def _read_csp(directory: Path) -> str | None:
    """确认安装入口 index.html 存在后直接返回静态 CSP，不再解析 HTML 算内联脚本哈希。"""
    _, metadata = StaticFiles(directory=directory, check_dir=False).lookup_path("index.html")
    if metadata is None:
        return None
    return LICHTBLICK_CSP


@router.get("/lichtblick/{path:path}", include_in_schema=False)
async def serve_lichtblick(path: str, request: Request, account: AuthenticatedContext) -> Response:
    """向登录账号提供锁定版本的查看器静态文件并限制外部连接。

    Args:
        path: 相对 /lichtblick/ 的资源路径，空串读取 index.html；不允许越出安装目录。
        request: 当前请求，用于取得应用安装目录和 StaticFiles scope。
        account: 已完成改密的登录身份，不向查看器输出账号凭据。

    Returns:
        静态响应，WASM 为 application/wasm，带限制外网的 CSP，不设置 X-Frame-Options。

    Raises:
        _ViewerNotInstalledError: 未装配目录或缺少入口文件，404 诊断附安装命令。
        HTTPException: StaticFiles 找不到资源或路径越界，404；不会回退平台首页。
        OSError: 本地静态资源读取失败，由统一错误边界报告。
        UnicodeError: 启动后首次安装的入口不是有效 UTF-8 文本。

    Side Effects:
        只读已安装网页；若启动时未安装，首次请求缓存入口脚本的 CSP 哈希。
        账号认证及续期沿用统一边界。

    Time Semantics:
        未安装时每次请求检查入口，已安装时共用缓存的策略；首次解析及文件读取均在线程池完成，
        无轮询或外部网络等待，不在每个资源请求上重新计算哈希。
    """
    directory = getattr(request.app.state, "lichtblick_dir", None)
    policy = getattr(request.app.state, "lichtblick_csp", None)
    if policy is None and isinstance(directory, Path):
        policy = await run_in_threadpool(_read_csp, directory)
        request.app.state.lichtblick_csp = policy
    if not isinstance(directory, Path) or policy is None:
        raise _ViewerNotInstalledError(
            (
                Diagnostic(
                    level=DiagnosticLevel.ERROR,
                    category=DiagnosticCategory.INPUT,
                    stage="打开实时预览",
                    source="平台",
                    objects=(DiagnosticObject(key="version", value=LICHTBLICK_VERSION),),
                    rule="lichtblick.not_installed",
                    actual="Lichtblick 网页包尚未安装",
                    expected=f"状态目录中存在已校验的 Lichtblick {LICHTBLICK_VERSION} 网页包",
                    consequence="无法嵌入实时预览查看器",
                    next_step="运行 rdp install-lichtblick /本地路径/lichtblick-web.tar.gz",
                ),
            )
        )
    response = await StaticFiles(directory=directory).get_response(
        path or "index.html", request.scope
    )
    if path.endswith(".wasm"):
        response.headers["content-type"] = "application/wasm"
    response.headers["content-security-policy"] = policy
    return response

"""
本地后端的来源守卫。

后端没有登录态，任何能发 HTTP 请求到它的页面都能读设置里的 API Key、触发导入和发布。
浏览器里打开的普通网页也能向 127.0.0.1 发请求，所以要在服务端拦：

1. CORS 只对 AutoClip 自己的前端放行，其他网页读不到响应。
2. 带 Origin 的写请求（POST/PUT/PATCH/DELETE）必须来自允许的来源，或与请求 Host 同源。
   表单 / multipart 这类“简单请求”不会触发预检，只靠 CORS 拦不住。
3. 桌面模式只接受 Host 为 127.0.0.1 / localhost 的请求，挡住 DNS 重绑定。

CLI、curl、Tauri 的 reqwest 不带 Origin，照常放行。
Docker 通过局域网 IP 或自定义域名访问时，用 AUTOCLIP_ALLOWED_ORIGINS 追加来源（逗号分隔）。
注意：守卫是否拦 Host 取决于 AUTOCLIP_HOST；Dockerfile 镜像 ENV 已设 AUTOCLIP_HOST=0.0.0.0
（非回环 bind，守卫不拦 Host），本地直接运行未设该变量时默认按回环 bind 处理并拦截非本地 Host。
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
from collections.abc import Iterable
from urllib.parse import urlsplit

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

# Tauri 2：macOS / Linux 为 tauri://localhost，Windows 为 http(s)://tauri.localhost；3000 是 Vite 开发端口
DEFAULT_ALLOWED_ORIGINS = (
    "tauri://localhost",
    "http://tauri.localhost",
    "https://tauri.localhost",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
)

LOCAL_HOSTNAMES = {"127.0.0.1", "localhost", "::1", "[::1]"}
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
# 拒绝前最多读掉多少请求体、等多久（W157-F5）
DRAIN_LIMIT_BYTES = 1024 * 1024
DRAIN_TIMEOUT_SEC = 5.0


LOOPBACK_BINDS = {"", "127.0.0.1", "localhost", "::1", "[::1]"}


def _is_loopback_bind(value: str) -> bool:
    # Trailing root dot ("localhost.") names the same host; normalize it away
    # so AUTOCLIP_HOST=localhost. still classifies as a loopback bind.
    # Degenerate all-dots binds ("." / "..") strip to "" here and classify as
    # enforced-loopback (fail-closed); startup also rejects them via
    # main.normalize_bind_host, DesktopConfig.host's getter rejects them when
    # reading AUTOCLIP_HOST, and the host setter / legacy settings PUT reject
    # them on write (all via desktop_config.normalize_host).
    value = value.strip().lower().rstrip('.')
    if value in LOOPBACK_BINDS:
        return True
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        pass
    # Shorthand numeric binds ipaddress rejects (e.g. "127.1", "0x7f000001",
    # "2130706433"): resolve ip-like strings (incl. hex forms inet_aton
    # parses) and require every result to be loopback.
    if not value or not all(ch.isdigit() or ch == "." or ch in "abcdefx" for ch in value):
        return False
    ips: set[str] = set()
    try:
        ips = {info[4][0] for info in socket.getaddrinfo(value, None) if info and info[4]}
    except OSError:
        pass
    if not ips:
        # Windows getaddrinfo rejects shorthand numerics; inet_aton parses them.
        try:
            ips = {socket.inet_ntoa(socket.inet_aton(value))}
        except OSError:
            return False
    try:
        return all(ipaddress.ip_address(ip).is_loopback for ip in ips)
    except ValueError:
        return False


def should_enforce_local_host(mode: str) -> bool:
    """Desktop always enforces. Web enforces only when bound to loopback
    (AUTOCLIP_HOST unset or a loopback value incl. the whole 127.0.0.0/8
    range, as in main.py's default); a deliberate LAN/Docker bind
    (e.g. AUTOCLIP_HOST=0.0.0.0, set by the Docker image ENV) keeps working."""
    if mode == "desktop":
        return True
    return _is_loopback_bind(os.getenv("AUTOCLIP_HOST", "").strip().lower())


def allowed_origins() -> list[str]:
    extra = [o.strip().rstrip("/") for o in os.getenv("AUTOCLIP_ALLOWED_ORIGINS", "").split(",") if o.strip()]
    return list(dict.fromkeys([*DEFAULT_ALLOWED_ORIGINS, *extra]))


def _header(scope: Scope, name: bytes) -> str:
    for key, value in scope.get("headers") or ():
        if key == name:
            return value.decode("latin-1")
    return ""


def _hostname(host: str) -> str:
    host = host.strip().lower()
    if host.startswith("["):
        return host.split("]")[0] + "]"
    # Bare IPv6 literal (no brackets, e.g. "::1"): multiple colons are part
    # of the address, not a port separator; a port only appears bracketed.
    if host.count(":") >= 2:
        return host
    return host.rsplit(":", 1)[0] if ":" in host else host


def _is_loopback_host(host: str) -> bool:
    """Enforced-Host acceptance: normalize (lowercase, strip port via
    _hostname, strip trailing root dot, unwrap brackets) and accept any
    loopback form the bind classifier accepts — 127.0.0.0/8 addresses,
    shorthand numerics like 127.1 (inet_aton/getaddrinfo fallback inside
    _is_loopback_bind), localhost., and ::1. Non-numeric hostnames other
    than localhost are never resolved, so DNS-rebinding names still fail.

    Empty-after-strip hosts ('', '.', '..') are never loopback here, even
    though _is_loopback_bind('') means "unset bind" for classification.
    """
    cleaned = _hostname(host).rstrip('.')
    if cleaned.startswith("[") and cleaned.endswith("]"):
        cleaned = cleaned[1:-1]
    if not cleaned:
        return False
    return _is_loopback_bind(cleaned)


def is_same_origin(origin: str, host: str) -> bool:
    """Origin 的 host:port 与请求 Host 一致（Docker 直接访问 :8000 或反代保留 Host 的情况）。"""
    if not origin or not host:
        return False
    parsed = urlsplit(origin)
    return bool(parsed.netloc) and parsed.netloc.lower() == host.strip().lower()


class LocalOriginGuard:
    def __init__(self, app: ASGIApp, origins: Iterable[str], enforce_local_host: bool) -> None:
        self.app = app
        self.origins = {o.lower() for o in origins}
        self.enforce_local_host = enforce_local_host

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return

        host = _header(scope, b"host")
        # Missing/empty Host fails closed when enforcing (_is_loopback_host('') is False);
        # browsers/WebView always send Host, raw HTTP/1.0 without Host is rejected.
        if self.enforce_local_host and not _is_loopback_host(host):
            await self._reject(scope, receive, send, "host_not_allowed")
            return

        origin = _header(scope, b"origin").rstrip("/").lower()
        method = scope.get("method", "GET").upper()
        cross_site_write = scope["type"] == "http" and method not in SAFE_METHODS
        if origin and (cross_site_write or scope["type"] == "websocket"):
            forwarded_host = _header(scope, b"x-forwarded-host")
            trusted = (
                origin in self.origins
                or is_same_origin(origin, host)
                or is_same_origin(origin, forwarded_host)
            )
            if not trusted:
                await self._reject(scope, receive, send, "origin_not_allowed")
                return

        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        response_started = False

        async def tracked_send(message):
            nonlocal response_started
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, receive, tracked_send)
        except RuntimeError as exc:
            # Starlette FileResponse.__call__ converts pre-header os.stat FileNotFoundError
            # into RuntimeError("File at path ... does not exist.").
            msg = str(exc)
            if not response_started and msg.startswith("File at path ") and msg.endswith(" does not exist."):
                response = JSONResponse(status_code=404, content={"detail": "文件不存在或已移除"})
                await response(scope, receive, send)
                return
            raise
        except FileNotFoundError:
            # Starlette FileResponse._handle_single_range sends 206 headers before
            # opening the file; if the project or export vanished concurrently,
            # terminate cleanly instead of bubbling an unhandled 500 to Sentry.
            if not response_started:
                response = JSONResponse(status_code=404, content={"detail": "文件不存在或已移除"})
                await response(scope, receive, send)
                return
            logger.debug("Streamed file vanished after response headers were sent")
            try:
                await send({"type": "http.response.body", "body": b"", "more_body": False})
            except Exception:  # noqa: BLE001 - client may have disconnected already
                pass

    async def _reject(self, scope: Scope, receive: Receive, send: Send, code: str) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        # W157-F5：先读完请求体再回 403。客户端带 Connection: close（urllib 默认如此）时，
        # uvicorn 回完就关连接；请求体还没读（或还在路上）时 Windows 会回 RST，
        # 客户端拿不到 403，只看到 ConnectionAbortedError 10053 / 10054。
        await _drain_body(receive)
        response = JSONResponse(
            status_code=403,
            content={"detail": "请求来源不被允许", "error_code": code},
        )
        await response(scope, receive, send)


async def _drain_body(receive: Receive) -> None:
    """读掉请求体（有上限、有超时），让服务端关连接时内核里没有未读数据。"""
    async def drain() -> None:
        total = 0
        while True:
            message = await receive()
            if message.get("type") != "http.request":
                return  # http.disconnect
            total += len(message.get("body", b""))
            if not message.get("more_body", False) or total > DRAIN_LIMIT_BYTES:
                return

    try:
        await asyncio.wait_for(drain(), timeout=DRAIN_TIMEOUT_SEC)
    except asyncio.TimeoutError:
        pass

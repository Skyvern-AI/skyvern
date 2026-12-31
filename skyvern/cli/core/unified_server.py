"""Unified HTTP/WebSocket server for browser serve command.

This server provides:
- CDP WebSocket proxy at /devtools/*
- CDP JSON API at /json/*
"""

from __future__ import annotations

import secrets
from contextlib import AbstractAsyncContextManager, nullcontext, suppress
from dataclasses import dataclass
from typing import TypeAlias
from urllib.parse import urlsplit

import httpx
import structlog
from aiohttp import ClientWebSocketResponse, WSCloseCode, WSMessage, WSMsgType, web

from skyvern.utils.url_validators import is_local_name_or_ip

LOG = structlog.get_logger()

_MAX_WS_MESSAGE_BYTES = 256 * 1024 * 1024
# The origin of Chrome's own DevTools window. No website can have it.
_DEVTOOLS_WINDOW_ORIGIN = "devtools://devtools"
_WebSocket: TypeAlias = web.WebSocketResponse | ClientWebSocketResponse


def _close_message(reason: str) -> bytes:
    """Cut a close reason to the 123 bytes of UTF-8 that a close frame can hold."""
    return reason.encode()[:123].decode(errors="ignore").encode()


def _is_addressed_to_this_machine(request: web.Request) -> bool:
    """False for a request under another name, and for one whose Origin is another address."""
    host, origin = request.headers.get("Host", ""), request.headers.get("Origin", "")
    try:
        if origin not in ("", _DEVTOOLS_WINDOW_ORIGIN) and urlsplit(origin).netloc.lower() != host.lower():
            return False
        return is_local_name_or_ip(urlsplit(f"//{host}").hostname or "")
    except ValueError:
        return False


@dataclass
class UnifiedServerConfig:
    """Configuration for the unified server."""

    port: int
    chrome_cdp_port: int
    api_key: str | None = None

    @property
    def host(self) -> str:
        """Other machines can connect only when clients must send a key."""
        return "0.0.0.0" if self.api_key else "127.0.0.1"


class UnifiedServer:
    """Unified HTTP/WebSocket server that proxies CDP connections."""

    def __init__(self, config: UnifiedServerConfig) -> None:
        self.config = config
        self.app = web.Application(middlewares=[self._auth_middleware])
        self._setup_routes()
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    @web.middleware
    async def _auth_middleware(self, request: web.Request, handler: web.RequestHandler) -> web.StreamResponse:
        """Check the API key, or without one, that the request is addressed to this machine."""
        if self.config.api_key:
            provided_key = request.headers.get("x-api-key")
            # Use secrets.compare_digest to avoid leaking the configured API
            # key byte-by-byte through response-time side channels.
            if provided_key is None or not secrets.compare_digest(provided_key, self.config.api_key):
                LOG.warning(
                    "Unauthorized request: invalid or missing API key",
                    method=request.method,
                    path=request.path,
                    remote=request.remote,
                )
                return web.json_response(
                    {"error": "Unauthorized", "message": "Invalid or missing x-api-key"},
                    status=401,
                )
        elif not _is_addressed_to_this_machine(request):
            LOG.warning(
                "Refused a request that isn't addressed to this machine. Other addresses need --api-key",
                method=request.method,
                path=request.path,
                host=request.headers.get("Host"),
                origin=request.headers.get("Origin"),
            )
            return web.json_response(
                {
                    "error": "Forbidden",
                    "message": "Without an API key, this server answers only requests to localhost, "
                    "host.docker.internal or an IP address, and an Origin header must name the same address. "
                    "To connect from another address, start it with --api-key.",
                },
                status=403,
            )
        return await handler(request)

    def _setup_routes(self) -> None:
        """Set up all routes for the unified server."""
        # CDP JSON API routes (with and without trailing slashes)
        self.app.router.add_get("/json", self._handle_json)
        self.app.router.add_get("/json/", self._handle_json)
        self.app.router.add_get("/json/version", self._handle_json_version)
        self.app.router.add_get("/json/version/", self._handle_json_version)
        self.app.router.add_get("/json/list", self._handle_json_list)
        self.app.router.add_get("/json/list/", self._handle_json_list)
        self.app.router.add_get("/json/protocol", self._handle_json_protocol)
        self.app.router.add_get("/json/protocol/", self._handle_json_protocol)

        # CDP WebSocket proxy
        self.app.router.add_route("GET", "/devtools/{path:.*}", self._handle_devtools_ws)

        # Health check
        self.app.router.add_get("/health", self._handle_health)

    async def start(self) -> None:
        """Start the unified server."""
        self._runner = web.AppRunner(self.app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, self.config.host, self.config.port)
        await self._site.start()

    async def stop(self) -> None:
        """Stop the unified server."""
        if self._runner:
            await self._runner.cleanup()

    # -------------------------------------------------------------------------
    # CDP JSON API handlers
    # -------------------------------------------------------------------------

    async def _proxy_json_endpoint(self, request: web.Request, endpoint: str) -> web.Response:
        """Proxy a request to Chrome's CDP JSON API."""
        url = f"http://127.0.0.1:{self.config.chrome_cdp_port}{endpoint}"
        async with httpx.AsyncClient() as client:
            try:
                response = await client.get(url, timeout=10)
                data = response.json()

                # Get the external host and protocol from the request (e.g., ngrok URL)
                external_host = request.headers.get("Host", f"127.0.0.1:{self.config.port}")
                forwarded_proto = request.headers.get("X-Forwarded-Proto", "")

                # Rewrite WebSocket URLs to point to our proxy via the external host
                if isinstance(data, list):
                    for item in data:
                        self._rewrite_ws_urls(item, external_host, forwarded_proto)
                elif isinstance(data, dict):
                    self._rewrite_ws_urls(data, external_host, forwarded_proto)

                return web.json_response(data)
            except httpx.RequestError as e:
                return web.json_response(
                    {"error": "CDP connection failed", "message": str(e)},
                    status=502,
                )

    def _rewrite_ws_urls(self, data: dict, external_host: str, forwarded_proto: str = "") -> None:
        """Rewrite Chrome's CDP WebSocket URLs to point to our proxy via external host."""
        for key in ["webSocketDebuggerUrl", "devtoolsFrontendUrl"]:
            if key in data and data[key]:
                # Determine the WebSocket scheme based on whether we're behind HTTPS
                # Check X-Forwarded-Proto first (works with any HTTPS-terminating proxy),
                # then fall back to known tunnel domains (ngrok)
                if forwarded_proto == "https" or external_host.endswith((".ngrok-free.dev", ".ngrok.io")):
                    ws_scheme = "wss"
                else:
                    ws_scheme = "ws"

                # Replace Chrome's internal URL with our proxy URL
                # Original: ws://127.0.0.1:{chrome_port}/devtools/...
                # New: ws(s)://{external_host}/devtools/...
                data[key] = data[key].replace(
                    f"ws://127.0.0.1:{self.config.chrome_cdp_port}",
                    f"{ws_scheme}://{external_host}",
                )

    async def _handle_json(self, request: web.Request) -> web.Response:
        """Handle /json endpoint."""
        return await self._proxy_json_endpoint(request, "/json")

    async def _handle_json_version(self, request: web.Request) -> web.Response:
        """Handle /json/version endpoint."""
        return await self._proxy_json_endpoint(request, "/json/version")

    async def _handle_json_list(self, request: web.Request) -> web.Response:
        """Handle /json/list endpoint."""
        return await self._proxy_json_endpoint(request, "/json/list")

    async def _handle_json_protocol(self, request: web.Request) -> web.Response:
        """Handle /json/protocol endpoint."""
        return await self._proxy_json_endpoint(request, "/json/protocol")

    # -------------------------------------------------------------------------
    # CDP WebSocket proxy handler
    # -------------------------------------------------------------------------

    async def _handle_devtools_ws(self, request: web.Request) -> web.WebSocketResponse:
        """Proxy WebSocket connections to Chrome's CDP."""
        import asyncio

        import aiohttp

        path = request.match_info["path"]
        chrome_ws_url = f"ws://127.0.0.1:{self.config.chrome_cdp_port}/devtools/{path}"

        LOG.info(
            "CDP WebSocket connection request",
            path=path,
            chrome_ws_url=chrome_ws_url,
            client_host=request.headers.get("Host", "unknown"),
        )

        # Set up client-facing WebSocket with heartbeat to keep connection alive
        ws_client = web.WebSocketResponse(heartbeat=30.0, max_msg_size=_MAX_WS_MESSAGE_BYTES)
        await ws_client.prepare(request)

        # Connect to Chrome's CDP WebSocket with connect timeout and heartbeat
        # Note: total=None allows long-running CDP sessions; heartbeat handles dead connection detection
        timeout = aiohttp.ClientTimeout(total=None, connect=30)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            try:
                async with session.ws_connect(
                    chrome_ws_url, heartbeat=30.0, max_msg_size=_MAX_WS_MESSAGE_BYTES
                ) as ws_chrome:
                    LOG.info("CDP WebSocket connected to Chrome", path=path)

                    async def forward(
                        source: _WebSocket, other: _WebSocket, sending: AbstractAsyncContextManager[None]
                    ) -> tuple[WSMessage, _WebSocket]:
                        """Forward messages until `source` ends. Return the message that says how, and `other`."""
                        while True:
                            # A write to a side that has ended fails, and the task that reads from it says how it ended.
                            with suppress(ConnectionError):
                                msg = await source.receive()
                                async with sending:
                                    if msg.type == WSMsgType.TEXT:
                                        await other.send_str(msg.data)
                                    elif msg.type == WSMsgType.BINARY:
                                        await other.send_bytes(msg.data)
                                    else:
                                        return msg, other

                    to_client = asyncio.Lock()
                    from_client = asyncio.create_task(forward(ws_client, ws_chrome, nullcontext()))
                    from_chrome = asyncio.create_task(forward(ws_chrome, ws_client, to_client))
                    try:
                        await asyncio.wait({from_client, from_chrome}, return_when=asyncio.FIRST_COMPLETED)
                        side, ended = ("Chrome", from_chrome) if from_chrome.done() else ("client", from_client)
                        # A send that is cancelled while aiohttp compresses its message logs a traceback.
                        # Only messages to the client are compressed.
                        with suppress(TimeoutError):
                            await asyncio.wait_for(to_client.acquire(), timeout=5)
                    finally:
                        # The other task may be sending to a side that no longer reads.
                        from_client.cancel()
                        from_chrome.cancel()
                        # A task that still reads would end its side with a code of its own.
                        await asyncio.gather(from_client, from_chrome, return_exceptions=True)
                    msg, other = ended.result()
                    if msg.type == WSMsgType.CLOSE:
                        code, reason = msg.data or WSCloseCode.OK, msg.extra or ""
                    elif isinstance(msg.data, aiohttp.WebSocketError):
                        code, reason = msg.data.code, f"{side}: {msg.data}"
                    else:
                        code, reason = WSCloseCode.ABNORMAL_CLOSURE, f"{side}: {msg.data or 'no close message'}"
                    normal = code in (WSCloseCode.OK, WSCloseCode.GOING_AWAY)
                    # A driver that stops after a good run leaves without a close message.
                    log = LOG.info if normal or msg.type == WSMsgType.CLOSED else LOG.warning
                    log(
                        "CDP WebSocket connection closed normally" if normal else "CDP WebSocket connection ended",
                        path=path,
                        ended_by=side,
                        close_code=int(code),
                        # An address in a close reason can hold a key in its query.
                        close_reason=reason.partition("?")[0],
                    )
                    # 1006 may not be sent.
                    await other.close(
                        code=WSCloseCode.INTERNAL_ERROR if code == WSCloseCode.ABNORMAL_CLOSURE else code,
                        message=_close_message(reason),
                    )
            except aiohttp.ClientError as e:
                LOG.error("CDP WebSocket connection error", path=path, error=str(e))
                if not ws_client.closed:
                    await ws_client.close(code=1011, message=_close_message(str(e)))

        return ws_client

    # -------------------------------------------------------------------------
    # Health check
    # -------------------------------------------------------------------------

    async def _handle_health(self, request: web.Request) -> web.Response:
        """Health check endpoint."""
        return web.json_response({"status": "ok"})

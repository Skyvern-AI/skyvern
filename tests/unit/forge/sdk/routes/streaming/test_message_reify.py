"""Tests for `reify_channel_message` and lightweight ExecutionChannel helpers."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import socket
import typing as t
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import uvicorn
from fastapi import WebSocketDisconnect
from starlette.applications import Starlette
from starlette.routing import WebSocketRoute
from starlette.websockets import WebSocket, WebSocketState

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.cache.local import LocalCache
from skyvern.forge.sdk.routes.streaming.channels import execution as execution_module
from skyvern.forge.sdk.routes.streaming.channels import message as message_module
from skyvern.forge.sdk.routes.streaming.channels.execution import ExecutionChannel, LocalExecutionChannel
from skyvern.forge.sdk.routes.streaming.channels.message import (
    MessageChannel,
    MessageInClearAllData,
    MessageInClearCookies,
    MessageInClearHistory,
    MessageInClipboardPaste,
    MessageInGoBack,
    MessageInGoForward,
    MessageInNavigate,
    MessageInReload,
    MessageInTakeScreenshot,
    MessageKind,
    MessageOutBrowserUrl,
    MessageOutScreenshot,
    loop_stream_messages,
    reify_channel_message,
)
from skyvern.forge.sdk.routes.streaming.channels.vnc import VncChannel
from skyvern.forge.sdk.streaming.registries import get_message_channel, get_vnc_channel
from skyvern.forge.sdk.streaming.user_control import user_controls_browser_session
from skyvern.forge.ws_protocol import FlowControlledWebSocketsProtocol


class TestReifyChannelMessage:
    def test_navigate_with_url(self) -> None:
        msg = reify_channel_message({"kind": "navigate", "url": "https://example.com"})
        assert isinstance(msg, MessageInNavigate)
        assert msg.url == "https://example.com"
        assert msg.kind == MessageKind.NAVIGATE

    def test_navigate_missing_url_defaults_to_empty(self) -> None:
        msg = reify_channel_message({"kind": "navigate"})
        assert isinstance(msg, MessageInNavigate)
        assert msg.url == ""

    def test_reload_soft(self) -> None:
        msg = reify_channel_message({"kind": "reload", "hard": False})
        assert isinstance(msg, MessageInReload)
        assert msg.hard is False

    def test_reload_hard(self) -> None:
        msg = reify_channel_message({"kind": "reload", "hard": True})
        assert isinstance(msg, MessageInReload)
        assert msg.hard is True

    def test_reload_default_is_soft(self) -> None:
        msg = reify_channel_message({"kind": "reload"})
        assert isinstance(msg, MessageInReload)
        assert msg.hard is False

    @pytest.mark.parametrize(
        ("kind", "message_type"),
        [
            ("go-back", MessageInGoBack),
            ("go-forward", MessageInGoForward),
            ("take-screenshot", MessageInTakeScreenshot),
            ("clear-cookies", MessageInClearCookies),
            ("clear-history", MessageInClearHistory),
            ("clear-all-data", MessageInClearAllData),
        ],
    )
    def test_payload_free_kinds(self, kind: str, message_type: type) -> None:
        assert isinstance(reify_channel_message({"kind": kind}), message_type)

    def test_clipboard_paste_carries_text(self) -> None:
        msg = reify_channel_message({"kind": "clipboard-paste", "text": "hello"})
        assert isinstance(msg, MessageInClipboardPaste)
        assert msg.text == "hello"

    def test_unknown_kind_raises(self) -> None:
        with pytest.raises(ValueError):
            reify_channel_message({"kind": "totally-not-a-real-kind"})


class TestExecutionChannelHelpers:
    @pytest.mark.asyncio
    async def test_get_current_url_does_not_collide_with_cdp_url_identity(self) -> None:
        vnc_channel = MagicMock()
        vnc_channel.identity = {"client_id": "abc"}

        page = MagicMock()
        page.url = "https://example.com/current"

        channel = ExecutionChannel(context=vnc_channel)
        channel.url = "ws://cdp.example/devtools/browser/123"
        channel.page = page

        assert await channel.get_current_url() == "https://example.com/current"
        assert channel.identity["cdp_url"] == "ws://cdp.example/devtools/browser/123"
        assert "url" not in channel.identity

    def test_normalize_url_passes_https(self) -> None:
        assert ExecutionChannel._normalize_url("https://example.com/path") == "https://example.com/path"

    def test_normalize_url_passes_http(self) -> None:
        assert ExecutionChannel._normalize_url("http://example.com") == "http://example.com"

    def test_normalize_url_prepends_https_for_bare_host(self) -> None:
        assert ExecutionChannel._normalize_url("example.com") == "https://example.com"

    def test_normalize_url_strips_whitespace(self) -> None:
        assert ExecutionChannel._normalize_url("  https://example.com  ") == "https://example.com"

    def test_normalize_url_rejects_non_http_scheme(self) -> None:
        with pytest.raises(ValueError):
            ExecutionChannel._normalize_url("javascript:alert(1)")

    def test_normalize_url_rejects_file_scheme(self) -> None:
        with pytest.raises(ValueError):
            ExecutionChannel._normalize_url("file:///etc/passwd")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        ["http://127.0.0.1:8000/", "http://169.254.169.254/latest/meta-data/", "http://10.0.0.5/admin"],
    )
    async def test_navigate_refuses_internal_destination(self, url: str) -> None:
        """The live-session navigate control renders the response, so an internal host must fail closed."""
        channel = ExecutionChannel(context=MagicMock(identity={"client_id": "abc"}))
        channel.page = MagicMock()
        channel.page.goto = AsyncMock()

        with pytest.raises(Exception):
            await channel.navigate(url)

        channel.page.goto.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_navigate_uses_the_validated_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        validate = MagicMock(return_value="https://example.test/validated")
        monkeypatch.setattr(execution_module, "validate_fetch_url", validate)
        channel = ExecutionChannel(context=MagicMock(identity={"client_id": "abc"}))
        channel.page = MagicMock()
        channel.page.goto = AsyncMock()

        await channel.navigate("example.test")

        validate.assert_called_once_with("https://example.test")
        assert channel.page.goto.call_args[0][0] == "https://example.test/validated"

    @pytest.mark.parametrize("url", ["", "   "])
    def test_normalize_url_rejects_empty_url(self, url: str) -> None:
        with pytest.raises(ValueError, match="URL must not be empty"):
            ExecutionChannel._normalize_url(url)

    def test_normalize_url_rejects_protocol_relative_url(self) -> None:
        with pytest.raises(ValueError, match="explicit http\\(s\\) scheme or host"):
            ExecutionChannel._normalize_url("//evil.com")

    def test_origin_of_extracts_origin(self) -> None:
        assert ExecutionChannel._origin_of("https://example.com/foo/bar?q=1") == "https://example.com"

    def test_origin_of_includes_port(self) -> None:
        assert ExecutionChannel._origin_of("http://localhost:8080/x") == "http://localhost:8080"

    def test_origin_of_returns_empty_for_blank(self) -> None:
        assert ExecutionChannel._origin_of("") == ""

    def test_origin_of_returns_empty_for_about_blank(self) -> None:
        # No scheme/netloc on "about:blank" -- treat as empty so CDP doesn't choke.
        assert ExecutionChannel._origin_of("about:blank") == ""

    @pytest.mark.asyncio
    async def test_navigation_helpers_use_action_timeout(self) -> None:
        vnc_channel = MagicMock()
        vnc_channel.identity = {"client_id": "abc"}

        page = MagicMock()
        page.url = "https://example.com"
        page.goto = AsyncMock()
        page.reload = AsyncMock()
        page.go_back = AsyncMock()
        page.go_forward = AsyncMock()
        page.context.new_cdp_session = AsyncMock()

        channel = ExecutionChannel(context=vnc_channel)
        channel.page = page

        with patch(
            "skyvern.forge.sdk.routes.streaming.channels.execution.validate_fetch_url",
            side_effect=lambda url: url,
        ):
            await channel.navigate("example.com")
        await channel.reload()
        await channel.go_back()
        await channel.go_forward()

        timeout_kwargs = {
            "wait_until": "domcontentloaded",
            "timeout": settings.BROWSER_ACTION_TIMEOUT_MS,
        }
        page.goto.assert_awaited_once_with("https://example.com", **timeout_kwargs)
        page.reload.assert_awaited_once_with(**timeout_kwargs)
        page.go_back.assert_awaited_once_with(**timeout_kwargs)
        page.go_forward.assert_awaited_once_with(**timeout_kwargs)


class TestLocalExecutionChannel:
    @pytest.mark.asyncio
    async def test_evaluate_js_calls_page_evaluate_directly(self) -> None:
        page = MagicMock()
        page.url = "https://example.com"
        page.context = MagicMock()
        page.evaluate = AsyncMock(return_value="hello")

        channel = LocalExecutionChannel(page=page)
        result = await channel.evaluate_js("() => 'hello'")

        assert result == "hello"
        page.evaluate.assert_awaited_once_with("() => 'hello'")

    @pytest.mark.asyncio
    async def test_evaluate_js_forwards_arg(self) -> None:
        page = MagicMock()
        page.url = "https://example.com"
        page.context = MagicMock()
        page.evaluate = AsyncMock(return_value=None)

        channel = LocalExecutionChannel(page=page)
        await channel.evaluate_js("(text) => text", "pasted")

        page.evaluate.assert_awaited_once_with("(text) => text", "pasted")

    @pytest.mark.asyncio
    async def test_paste_text_uses_keyboard_insert_text(self) -> None:
        page = MagicMock()
        page.url = "https://example.com"
        page.context = MagicMock()
        page.keyboard.insert_text = AsyncMock()
        page.evaluate = AsyncMock()

        channel = LocalExecutionChannel(page=page)
        await channel.paste_text("pasted")

        page.keyboard.insert_text.assert_awaited_once_with("pasted")
        page.evaluate.assert_not_awaited()


def _make_loop_websocket() -> MagicMock:
    websocket = MagicMock()
    websocket.client_state = WebSocketState.CONNECTED
    websocket.send_json = AsyncMock()
    websocket.close = AsyncMock()
    return websocket


class _SlowClientWebSocket:
    """A client whose first send blocks until ``release_send`` is set."""

    def __init__(self) -> None:
        self.client_state = WebSocketState.CONNECTED
        self.scope: dict[str, object] = {}
        self.sent: list[dict[str, object]] = []
        self.send_started = asyncio.Event()
        self.release_send = asyncio.Event()
        self.hang_up = asyncio.Event()
        self.closed = False

    async def send_json(self, data: dict[str, object]) -> None:
        self.send_started.set()
        await self.release_send.wait()
        self.sent.append(data)

    async def receive_json(self) -> dict[str, object]:
        await self.hang_up.wait()
        raise WebSocketDisconnect(code=1000)

    async def close(self, code: int = 1000, reason: str | None = None) -> None:
        self.closed = True
        self.client_state = WebSocketState.DISCONNECTED
        self.hang_up.set()


@asynccontextmanager
async def _serve(
    starlette_app: Starlette, protocol: type[asyncio.Protocol]
) -> t.AsyncIterator[tuple[int, uvicorn.Server]]:
    server_socket = socket.socket()
    server_socket.bind(("127.0.0.1", 0))
    server_socket.listen()
    port = server_socket.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(
            starlette_app, host="127.0.0.1", port=port, ws=protocol, access_log=False, log_config=None, lifespan="off"
        )
    )
    server_task = asyncio.create_task(server.serve(sockets=[server_socket]))
    try:
        while not server.started:
            await asyncio.sleep(0.01)
        yield port, server
    finally:
        server.should_exit = True
        try:
            await asyncio.wait_for(server_task, timeout=5)
        finally:
            server_socket.close()


async def _connect_without_reading(port: int) -> socket.socket:
    loop = asyncio.get_running_loop()
    client = socket.socket()
    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    client.setblocking(False)
    await loop.sock_connect(client, ("127.0.0.1", port))
    key = base64.b64encode(os.urandom(16)).decode()
    request = (
        f"GET /stream HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
        f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
    )
    await loop.sock_sendall(client, request.encode())
    response = b""
    while not response.endswith(b"\r\n\r\n"):
        response += await loop.sock_recv(client, 1)
    assert response.startswith(b"HTTP/1.1 101")
    return client


class TestMessageLoopUrlUpdates:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("payload", "method_name", "expected_kwargs", "current_url"),
        [
            ({"kind": "go-back"}, "go_back", {}, "https://example.com/previous"),
            ({"kind": "go-forward"}, "go_forward", {}, "https://example.com/next"),
            ({"kind": "reload", "hard": True}, "reload", {"hard": True}, "https://example.com/redirected"),
        ],
    )
    async def test_browser_history_actions_push_current_url(
        self,
        monkeypatch: pytest.MonkeyPatch,
        payload: dict[str, object],
        method_name: str,
        expected_kwargs: dict[str, object],
        current_url: str,
    ) -> None:
        websocket = _make_loop_websocket()
        url_sent = asyncio.Event()

        async def send_json(data: dict[str, object]) -> None:
            if data.get("kind") == "browser-url":
                url_sent.set()

        websocket.send_json = AsyncMock(side_effect=send_json)

        receive_calls = 0

        async def receive_json() -> dict[str, object]:
            nonlocal receive_calls
            receive_calls += 1
            if receive_calls == 1:
                return payload
            # Hold the reader open until the pump has flushed the queued
            # response, then end the session.
            await url_sent.wait()
            raise WebSocketDisconnect(code=1000)

        websocket.receive_json = receive_json

        message_channel = MessageChannel(
            client_id="client-1",
            organization_id="org-1",
            websocket=websocket,
        )

        execute = AsyncMock()
        execute.get_current_url = AsyncMock(return_value=current_url)

        @asynccontextmanager
        async def fake_execution_for_message_channel(_: MessageChannel) -> t.AsyncIterator[AsyncMock]:
            yield execute

        monkeypatch.setattr(
            message_module,
            "execution_for_message_channel",
            fake_execution_for_message_channel,
        )

        await asyncio.wait_for(loop_stream_messages(message_channel), timeout=2)

        method = getattr(execute, method_name)
        method.assert_awaited_once_with(**expected_kwargs)
        execute.get_current_url.assert_awaited_once_with()
        websocket.send_json.assert_any_await({"kind": "browser-url", "url": current_url})


class TestMessageLoopPump:
    @pytest.mark.asyncio
    async def test_outbound_pump_sends_queued_message_without_inbound_traffic(self) -> None:
        # Regression test for the old busy-poll drain: a queued MessageOut must be
        # written by the pump waking on put, with zero inbound traffic driving it.
        websocket = _make_loop_websocket()
        url_sent = asyncio.Event()
        release_reader = asyncio.Event()

        async def send_json(data: dict[str, object]) -> None:
            if data.get("kind") == "browser-url":
                url_sent.set()

        websocket.send_json = AsyncMock(side_effect=send_json)

        async def receive_json() -> dict[str, object]:
            await release_reader.wait()
            raise WebSocketDisconnect(code=1000)

        websocket.receive_json = receive_json

        message_channel = MessageChannel(
            client_id="client-1",
            organization_id="org-1",
            websocket=websocket,
        )

        loop_task = asyncio.create_task(loop_stream_messages(message_channel))
        try:
            message_channel.send_nowait(messages=[MessageOutBrowserUrl(url="https://example.com/queued")])
            await asyncio.wait_for(url_sent.wait(), timeout=2)
        finally:
            release_reader.set()
            await asyncio.wait_for(loop_task, timeout=2)

        websocket.send_json.assert_any_await({"kind": "browser-url", "url": "https://example.com/queued"})

    @pytest.mark.asyncio
    async def test_pump_ends_session_on_non_disconnect_send_failure(self) -> None:
        # A non-WebSocketDisconnect send failure means the socket is unhealthy
        # (e.g. Starlette's RuntimeError after a close frame); the pump must end
        # the session rather than dequeue-log-repeat per message.
        websocket = _make_loop_websocket()
        websocket.send_json = AsyncMock(side_effect=RuntimeError("send after close"))
        release_reader = asyncio.Event()

        async def receive_json() -> dict[str, object]:
            await release_reader.wait()
            raise WebSocketDisconnect(code=1000)

        websocket.receive_json = receive_json

        message_channel = MessageChannel(
            client_id="client-1",
            organization_id="org-1",
            websocket=websocket,
        )

        message_channel.send_nowait(messages=[MessageOutBrowserUrl(url="https://example.com/poison")])

        # The pump's send failure alone must tear the session down — the reader
        # is never released.
        await asyncio.wait_for(loop_stream_messages(message_channel), timeout=2)

        websocket.send_json.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_disconnect_exits_cleanly_while_pump_idle(self) -> None:
        # The pump blocks on out_queue.get(); a client disconnect must cancel it
        # and return promptly instead of hanging the session task.
        websocket = _make_loop_websocket()

        async def receive_json() -> dict[str, object]:
            raise WebSocketDisconnect(code=1001)

        websocket.receive_json = receive_json

        message_channel = MessageChannel(
            client_id="client-1",
            organization_id="org-1",
            websocket=websocket,
        )

        await asyncio.wait_for(loop_stream_messages(message_channel), timeout=2)

        websocket.close.assert_awaited()

    @pytest.mark.asyncio
    async def test_outbound_flows_while_inbound_handler_blocked(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Head-of-line fix: an out_queue message must reach the client while the
        # reader is still awaiting a slow inbound command handler.
        websocket = _make_loop_websocket()
        handler_started = asyncio.Event()
        handler_gate = asyncio.Event()
        url_sent = asyncio.Event()

        async def send_json(data: dict[str, object]) -> None:
            if data.get("kind") == "browser-url":
                url_sent.set()

        websocket.send_json = AsyncMock(side_effect=send_json)

        receive_calls = 0

        async def receive_json() -> dict[str, object]:
            nonlocal receive_calls
            receive_calls += 1
            if receive_calls == 1:
                return {"kind": "take-screenshot"}
            raise WebSocketDisconnect(code=1000)

        websocket.receive_json = receive_json

        message_channel = MessageChannel(
            client_id="client-1",
            organization_id="org-1",
            websocket=websocket,
        )

        async def slow_screenshot() -> str:
            handler_started.set()
            await handler_gate.wait()
            return "b64-screenshot"

        execute = AsyncMock()
        execute.take_screenshot = slow_screenshot

        @asynccontextmanager
        async def fake_execution_for_message_channel(_: MessageChannel) -> t.AsyncIterator[AsyncMock]:
            yield execute

        monkeypatch.setattr(
            message_module,
            "execution_for_message_channel",
            fake_execution_for_message_channel,
        )

        loop_task = asyncio.create_task(loop_stream_messages(message_channel))
        try:
            await asyncio.wait_for(handler_started.wait(), timeout=2)
            # Reader is parked inside the screenshot handler; the pump must
            # still deliver this immediately.
            message_channel.send_nowait(messages=[MessageOutBrowserUrl(url="https://example.com/live")])
            await asyncio.wait_for(url_sent.wait(), timeout=2)
            assert not handler_gate.is_set()
        finally:
            handler_gate.set()
            await asyncio.wait_for(loop_task, timeout=2)

        websocket.send_json.assert_any_await({"kind": "browser-url", "url": "https://example.com/live"})

    @pytest.mark.asyncio
    async def test_external_cancellation_does_not_strand_pump(self) -> None:
        # collect() cancels loop_stream_messages when a sibling loop (e.g. verify)
        # raises. That cancellation lands mid-await on asyncio.wait, which does not
        # cancel the tasks it awaits — the teardown must cancel both loops in its
        # finally so backend_to_frontend isn't left blocked on out_queue.get().
        websocket = _make_loop_websocket()
        reader_started = asyncio.Event()

        async def receive_json() -> dict[str, object]:
            reader_started.set()
            await asyncio.Event().wait()  # block forever; out_queue is also empty

        websocket.receive_json = receive_json

        message_channel = MessageChannel(
            client_id="client-1",
            organization_id="org-1",
            websocket=websocket,
        )

        loop_task = asyncio.create_task(loop_stream_messages(message_channel))
        await asyncio.wait_for(reader_started.wait(), timeout=2)

        loop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(loop_task, timeout=2)

        # By the time the cancellation propagates out, the finally has cancelled
        # and gathered both child loops — nothing left running.
        leftover = [t for t in asyncio.all_tasks() if t is not asyncio.current_task() and not t.done()]
        assert leftover == []
        websocket.close.assert_awaited()

    @pytest.mark.asyncio
    async def test_stalled_send_closes_the_socket(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(message_module, "OUTBOUND_SEND_TIMEOUT_SECONDS", 0.5)
        stream_ended = asyncio.Event()

        async def stream(websocket: WebSocket) -> None:
            await websocket.accept()
            message_channel = MessageChannel(client_id="client-1", organization_id="org-1", websocket=websocket)
            # One frame, larger than the kernel's socket buffers, with nothing queued behind it.
            message_channel.send_nowait(messages=[MessageOutScreenshot(data="x" * 8 * 1024 * 1024)])
            await loop_stream_messages(message_channel)
            stream_ended.set()

        starlette_app = Starlette(routes=[WebSocketRoute("/stream", stream)])
        async with _serve(starlette_app, FlowControlledWebSocketsProtocol) as (port, server):
            client = await _connect_without_reading(port)
            try:
                await asyncio.wait_for(stream_ended.wait(), timeout=10)
                # The server drops the connection by itself, while the client is still open and not reading.
                async with asyncio.timeout(5):
                    while server.server_state.connections:
                        await asyncio.sleep(0.01)
            finally:
                client.close()

    @pytest.mark.asyncio
    async def test_newer_screenshot_replaces_a_pending_one(self) -> None:
        websocket = _SlowClientWebSocket()
        message_channel = MessageChannel(client_id="client-1", organization_id="org-1", websocket=websocket)  # type: ignore[arg-type]

        loop_task = asyncio.create_task(loop_stream_messages(message_channel))
        try:
            message_channel.send_nowait(messages=[MessageOutScreenshot(data="first")])
            await asyncio.wait_for(websocket.send_started.wait(), timeout=2)
            message_channel.send_nowait(
                messages=[
                    MessageOutScreenshot(data="stale"),
                    MessageOutBrowserUrl(url="https://example.com/between"),
                    MessageOutScreenshot(data="newest"),
                ]
            )
            websocket.release_send.set()

            async def newest_sent() -> None:
                while not websocket.sent or websocket.sent[-1].get("data") != "newest":
                    await asyncio.sleep(0)

            await asyncio.wait_for(newest_sent(), timeout=2)
            assert not websocket.closed
        finally:
            websocket.hang_up.set()
            await asyncio.wait_for(loop_task, timeout=2)

        assert websocket.sent == [
            {"kind": "screenshot", "data": "first", "mime_type": "image/png"},
            {"kind": "browser-url", "url": "https://example.com/between"},
            {"kind": "screenshot", "data": "newest", "mime_type": "image/png"},
        ]

    @pytest.mark.asyncio
    async def test_outbound_backlog_over_budget_closes_the_socket(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(message_module, "MAX_OUTBOUND_QUEUE_BYTES", 1024)
        websocket = _SlowClientWebSocket()
        message_channel = MessageChannel(client_id="client-1", organization_id="org-1", websocket=websocket)  # type: ignore[arg-type]

        loop_task = asyncio.create_task(loop_stream_messages(message_channel))
        message_channel.send_nowait(messages=[MessageOutBrowserUrl(url="https://example.com/in-flight")])
        await asyncio.wait_for(websocket.send_started.wait(), timeout=2)
        await message_channel.send_copied_text("x" * 2048)
        await asyncio.wait_for(loop_task, timeout=2)

        assert websocket.closed
        assert websocket.sent == []

    @pytest.mark.asyncio
    async def test_clipboard_frames_go_through_the_pump(self) -> None:
        # Sole-writer invariant: clipboard sends (called from the VNC task) must
        # enqueue and be written by the pump, never write the websocket directly.
        websocket = _make_loop_websocket()
        copied_sent = asyncio.Event()
        release_reader = asyncio.Event()

        async def send_json(data: dict[str, object]) -> None:
            if data.get("kind") == "copied-text":
                copied_sent.set()

        websocket.send_json = AsyncMock(side_effect=send_json)

        async def receive_json() -> dict[str, object]:
            await release_reader.wait()
            raise WebSocketDisconnect(code=1000)

        websocket.receive_json = receive_json

        message_channel = MessageChannel(
            client_id="client-1",
            organization_id="org-1",
            websocket=websocket,
        )

        loop_task = asyncio.create_task(loop_stream_messages(message_channel))
        try:
            await message_channel.send_copied_text("hello clipboard")
            await asyncio.wait_for(copied_sent.wait(), timeout=2)
        finally:
            release_reader.set()
            await asyncio.wait_for(loop_task, timeout=2)

        websocket.send_json.assert_any_await({"kind": "copied-text", "text": "hello clipboard"})


@pytest.mark.asyncio
async def test_vnc_take_control_pairs_by_organization_and_session_and_is_released_on_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = LocalCache()
    cache.is_shared = True
    monkeypatch.setattr(app, "CACHE", cache)
    monkeypatch.setattr(app, "PERSISTENT_SESSIONS_MANAGER", SimpleNamespace(get_session=AsyncMock(return_value=None)))
    reached: list[tuple[str, str]] = []
    pasted = asyncio.Event()

    @asynccontextmanager
    async def record_target(vnc_channel: VncChannel) -> t.AsyncIterator[SimpleNamespace]:
        target = vnc_channel.browser_session.persistent_browser_session_id  # type: ignore[union-attr]

        async def clear_cookies() -> None:
            reached.append((target, "clear-cookies"))

        async def paste_text(text: str) -> None:
            reached.append((target, text))
            pasted.set()

        yield SimpleNamespace(clear_cookies=clear_cookies, paste_text=paste_text)

    monkeypatch.setattr(execution_module, "execution_channel", record_target)

    def browser_session(session_id: str) -> t.Any:
        return SimpleNamespace(
            persistent_browser_session_id=session_id,
            status="running",
            runnable_type=None,
            runnable_id=None,
            runnable_generation_id=None,
        )

    def vnc_socket(organization_id: str, session_id: str) -> VncChannel:
        return VncChannel(
            client_id="client-1",
            organization_id=organization_id,
            vnc_port=6080,
            x_api_key="sk-fake",
            websocket=_make_loop_websocket(),
            initial_interactor="agent",
            browser_session=browser_session(session_id),
        )

    def message_socket(organization_id: str, session_id: str, receive_json: t.Callable) -> MessageChannel:
        websocket = _make_loop_websocket()
        websocket.receive_json = receive_json
        return MessageChannel(
            client_id="client-1",
            organization_id=organization_id,
            websocket=websocket,
            browser_session=browser_session(session_id),
        )

    viewer_messages = iter(
        [
            {"kind": "take-control"},
            {"kind": "clipboard-paste", "text": "viewer text"},
            {"kind": "cede-control"},
            {"kind": "take-control"},
        ]
    )
    states: list[tuple[str, bool]] = []

    async def viewer_receive_json() -> dict[str, object]:
        states.append((viewer_vnc.interactor, await user_controls_browser_session("org-1", "pbs_vnc")))
        if (next_message := next(viewer_messages, None)) is not None:
            return next_message
        await asyncio.wait_for(pasted.wait(), timeout=2)
        # The run ending clears the channel's browser_session before the socket closes; the hold must still be released.
        viewer.browser_session = None
        raise WebSocketDisconnect(code=1000)

    viewer_vnc = vnc_socket("org-1", "pbs_vnc")
    viewer = message_socket("org-1", "pbs_vnc", viewer_receive_json)
    for organization_id, session_id in (("org-2", "pbs_other"), ("org-1", "pbs_second")):
        commands = [{"kind": "take-control"}, {"kind": "clear-cookies"}, WebSocketDisconnect(code=1000)]
        other = message_socket(organization_id, session_id, AsyncMock(side_effect=commands))
        await asyncio.wait_for(loop_stream_messages(other), timeout=2)
    await vnc_socket("org-2", "pbs_other").close()

    assert reached == []
    assert viewer_vnc.interactor == "agent"
    assert get_vnc_channel(viewer_vnc.channel_key) is viewer_vnc
    assert get_message_channel(viewer.channel_key) is viewer

    await asyncio.wait_for(loop_stream_messages(viewer), timeout=2)
    await viewer_vnc.close()

    assert states == [("agent", False), ("user", True), ("user", True), ("agent", False), ("user", True)]
    assert reached == [("pbs_vnc", "viewer text")]
    assert await user_controls_browser_session("org-1", "pbs_vnc") is False


class TestMessageToDictJsonSafety:
    def test_non_finite_floats_become_null(self) -> None:
        data = message_module._replace_non_finite({"mouse": {"xa": 42.0, "xp": float("nan"), "yp": [float("inf")]}})

        assert data == {"mouse": {"xa": 42.0, "xp": None, "yp": [None]}}
        json.dumps(data, allow_nan=False)

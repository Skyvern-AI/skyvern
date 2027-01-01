from __future__ import annotations

import asyncio
import json
import re
import secrets
from collections.abc import Callable, Coroutine
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from functools import partial
from time import monotonic
from typing import Any, Literal, Protocol

import structlog
from aiohttp import WSMsgType, web

from skyvern.browser_extension.errors import (
    BrowserExtensionBrokerError,
    BrowserExtensionError,
    ExtensionRequestError,
)
from skyvern.browser_extension.event_order import EventHold
from skyvern.browser_extension.protocol import (
    PAGE_CHANGE_TIER_R_METHODS,
    PAGE_CHANGED_BEFORE_START_MESSAGE,
    PAGE_CHANGED_WHILE_RUNNING_MESSAGE,
    is_cdp_method_allowed,
    is_page_change_bootstrap,
    is_page_change_exempt,
)
from skyvern.browser_extension.relay import _MAX_WS_MESSAGE_BYTES
from skyvern.browser_extension.target_registry import VirtualTargetRegistry
from skyvern.utils.contained_effects import contained_effect

LOG = structlog.get_logger()
_BACKGROUND_ERROR_URL_PATTERN = re.compile(r'([a-zA-Z][a-zA-Z0-9+.-]*://)(?:[^\s<>"/?#]*@)?([^\s<>"/?#@]*)[^\s<>"]*')


def _sanitize_background_error_message(message: str) -> str:
    return re.sub(_BACKGROUND_ERROR_URL_PATTERN, r"\1\2", message)[:300]


def _is_page_changed_cancellation(exc: BaseException) -> bool:
    return (
        isinstance(exc, ExtensionRequestError)
        and exc.code == "COMMAND_TIMEOUT"
        and exc.message in {PAGE_CHANGED_BEFORE_START_MESSAGE, PAGE_CHANGED_WHILE_RUNNING_MESSAGE}
    )


def _chrome_command_timed_out(exc: ExtensionRequestError | BrowserExtensionBrokerError) -> bool:
    return exc.code == "COMMAND_TIMEOUT" and exc.message.startswith("Chrome debugger command timed out: ")


def _never_reached_chrome(exc: ExtensionRequestError | BrowserExtensionBrokerError) -> bool:
    queued = exc.code == "COMMAND_TIMEOUT" and exc.message.startswith(_QUEUE_TIMEOUT_PREFIX)
    return exc.code == "RESOURCE_LIMIT" or queued


def _may_be_sent_again(exc: ExtensionRequestError | BrowserExtensionBrokerError) -> bool:
    # Chrome may have run the command before its reply was lost.
    # A second page helper adds only an observer and some idle listeners.
    if exc.code == "COMMAND_TIMEOUT":
        return not _chrome_command_timed_out(exc)
    return exc.code == "RESOURCE_LIMIT" or (exc.code == "INTERNAL" and "timed out" in exc.message)


def _is_lost_tab(exc: BrowserExtensionError) -> bool:
    """The error can arrive before the scope event, or without one when the tab stays shared."""
    return isinstance(exc, (ExtensionRequestError, BrowserExtensionBrokerError)) and exc.code in _LOST_TAB_CODES


def _reports_unsent_commands(extension_version: object) -> bool:
    """Builds before 0.2.10 use the while-running message for commands that never reached Chrome."""
    try:
        return tuple(int(part) for part in str(extension_version).split(".")) >= (0, 2, 10)
    except ValueError:
        return False


_VERSION_RESULT = {
    "protocolVersion": "1.3",
    "product": "Chrome/999.0.0.0",
    "revision": "",
    "userAgent": "Skyvern-Extension-Bridge",
    "jsVersion": "",
}
_WINDOW_BOUNDS = {"left": 0, "top": 0, "width": 1280, "height": 720, "windowState": "normal"}
_BROWSER_TARGET_INFO = {
    "targetId": "skyvern-browser",
    "type": "browser",
    "title": "",
    "url": "",
    "attached": True,
    "canAccessOpener": False,
}
_CHILD_AUTO_ATTACH_PARAMS = {
    "flatten": True,
    "autoAttach": True,
    "waitForDebuggerOnStart": False,
    "filter": [{"type": "iframe", "exclude": False}],
}
_UNSUPPORTED_CHILD_TARGET_TYPES = {"service_worker", "shared_worker", "worker"}
_LOST_TAB_CODES = frozenset(
    {"TAB_NOT_FOUND", "TAB_NOT_SCOPED", "RESTRICTED_URL", "DEBUGGER_DETACHED", "LEASE_REQUIRED", "LEASE_HELD"}
)
_FRAME_COMMAND_SECONDS = 20.0
_SILENT_FRAMES_IN_A_ROW = 10
_SILENT_FRAME_PAUSE_SECONDS = 2.0
_LONGEST_SILENT_FRAME_PAUSE_SECONDS = 20.0
_QUEUE_TIMEOUT_PREFIX = "Chrome debugger command timed out before it could start: "
_RETRY_PAUSE_SECONDS = 0.5
_NAVIGATION_METHODS = frozenset({"Page.navigate", "Page.reload", "Page.navigateToHistoryEntry"})
_NAVIGATION_EVENT_BUFFER_LIMIT = 2000
_NAVIGATION_SENSITIVE_EVENT_BUFFER_LIMIT = 2000
_NAVIGATION_SENSITIVE_EVENT_METHODS = frozenset(
    {
        "Page.frameNavigated",
        "Page.navigatedWithinDocument",
        "Page.lifecycleEvent",
        "Page.frameStartedLoading",
        "Page.frameStoppedLoading",
        "Page.frameRequestedNavigation",
        "Page.frameScheduledNavigation",
        "Page.frameAttached",
        "Page.frameDetached",
    }
)
_NAVIGATION_COMMIT_EVENT_METHODS = frozenset({"Page.frameNavigated", "Page.navigatedWithinDocument"})
_ROOT_TARGET_GATE_METHODS = {
    "Browser.close",
    "Target.activateTarget",
    "Target.attachToTarget",
    "Target.closeTarget",
    "Target.createTarget",
    "Target.getTargetInfo",
    "Target.getTargets",
    "Target.setDiscoverTargets",
}
_SETUP_METHODS = {
    "Emulation.setEmulatedMedia",
    "Emulation.setFocusEmulationEnabled",
    "Fetch.enable",
    "Fetch.disable",
    "Log.enable",
    "Log.disable",
    "Network.enable",
    "Network.disable",
    "Network.getResponseBody",
    "Page.addScriptToEvaluateOnNewDocument",
    "Page.createIsolatedWorld",
    "Page.enable",
    "Page.disable",
    "Page.getFrameTree",
    "Page.setLifecycleEventsEnabled",
    "Runtime.enable",
    "Runtime.disable",
    "Runtime.runIfWaitingForDebugger",
    "Target.setAutoAttach",
}


@dataclass(frozen=True)
class TabReconnectEvent:
    tab_id: int
    target_id: str
    state: Literal["pending", "done", "failed"]
    new_target_id: str | None = None


class _TabState:
    def __init__(self) -> None:
        self.setup_lock = asyncio.Lock()
        self.answered_at = 0.0
        self.frame_timed_out_at = 0.0
        self.answering_frames: set[str] = set()
        self.silent_frames: dict[str, float] = {}
        self.silent_in_a_row = 0
        self.silent_frame_turn = asyncio.Lock()
        self.unchecked_frame_turn = asyncio.Lock()
        self.auto_attach: dict[str, dict[str, Any]] = {}
        self.documents: dict[str | None, int] = {}


class _CommandTargetGone(ExtensionRequestError):
    """The tab, frame, or connection ended before Chrome received the command."""


class _ExtensionRelay(Protocol):
    scoped_tabs: list[dict[str, Any]]

    @property
    def connected(self) -> bool: ...

    async def request(
        self, op: str, args: dict[str, Any], timeout: float = 30.0, *, hold: EventHold | None = None
    ) -> dict[str, Any]: ...

    async def ensure_root_lease(self) -> dict[str, Any] | None: ...

    async def release_tab(self, tab_id: int) -> None: ...


class ExtensionCdpAdapter:
    def __init__(
        self,
        registry: VirtualTargetRegistry,
        relay: _ExtensionRelay,
        *,
        on_tab_reconnect: Callable[[TabReconnectEvent], None] | None = None,
    ) -> None:
        self._on_tab_reconnect = on_tab_reconnect
        self._pending_tab_reconnects: dict[int, TabReconnectEvent] = {}
        self._extension_detach_epochs: dict[int, int] = {}
        self._registry = registry
        self._relay = relay
        self._capability = secrets.token_urlsafe(32)
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._port: int | None = None
        self._client_ws: web.WebSocketResponse | None = None
        self._client_guard = asyncio.Lock()
        self._send_lock = asyncio.Lock()
        self._root_target_setup_lock = asyncio.Lock()
        self._auto_attach = False
        self._discover_targets = False
        self._attached_tabs: set[int] = set()
        self._unexposed_attached_tabs: set[int] = set()
        self._tab_states: dict[int, _TabState] = {}
        self._extension_version: object = None
        self._last_debugger_method: dict[int, str] = {}
        self._cancelled_mouse_presses: set[int] = set()
        self._attach_locks: dict[int, asyncio.Lock] = {}
        self._opener_ids: dict[int, str] = {}
        self._scope_generations: dict[int, int] = {}
        self._scope_tombstones: set[int] = set()
        self._background_tasks: set[asyncio.Task[None]] = set()
        self._client_tasks: dict[web.WebSocketResponse, set[asyncio.Task[None]]] = {}
        self._closing_client_websockets: set[web.WebSocketResponse] = set()
        self._pending_child_sessions: set[str] = set()
        self._pending_child_events: dict[str, list[dict]] = {}
        self._navigation_locks: dict[int, asyncio.Lock] = {}
        self._navigation_in_flight: dict[int, set[int]] = {}
        self._navigation_marker_counter = 0
        self._navigation_events: dict[int, list[dict]] = {}
        self._navigation_event_generations: dict[int, int] = {}
        self._navigation_overflowed: set[int] = set()
        self._connection_generation = 0

    def set_tab_reconnect_listener(self, listener: Callable[[TabReconnectEvent], None] | None) -> None:
        self._on_tab_reconnect = listener

    def _notify_tab_reconnect(self, event: TabReconnectEvent) -> None:
        if self._on_tab_reconnect is not None:
            try:
                self._on_tab_reconnect(event)
            except Exception:  # noqa: BLE001 - Listener failures must not interrupt target lifecycle events.
                LOG.debug("Tab reconnect listener failed", tab_id=event.tab_id, state=event.state)

    def _finish_tab_reconnect(
        self, pending: TabReconnectEvent | None, state: Literal["done", "failed"], new_target_id: str | None = None
    ) -> None:
        if pending is None or self._pending_tab_reconnects.get(pending.tab_id) is not pending:
            return
        self._pending_tab_reconnects.pop(pending.tab_id)
        self._notify_tab_reconnect(TabReconnectEvent(pending.tab_id, pending.target_id, state, new_target_id))

    async def start(self) -> None:
        if self._runner is not None:
            return
        app = web.Application()
        app.router.add_get(f"/cdp/{self._capability}", self._handle_websocket)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        addresses = runner.addresses
        if not addresses:
            await runner.cleanup()
            raise RuntimeError("CDP adapter failed to bind")
        self._runner = runner
        self._site = site
        self._port = int(addresses[0][1])

    async def stop(self) -> None:
        async with self._client_guard:
            ws = self._client_ws
            self._client_ws = None
        self._reset_connection_state()
        if ws is not None and not ws.closed:
            await ws.close(code=1001, message=b"adapter stopped")
        if self._runner is not None:
            await self._runner.cleanup()
        self._runner = None
        self._site = None
        self._port = None

    @property
    def cdp_ws_url(self) -> str:
        if self._port is None:
            raise RuntimeError("CDP adapter is not started")
        return f"ws://127.0.0.1:{self._port}/cdp/{self._capability}"

    async def handle_extension_event(self, event: str, params: dict) -> None:
        if event == "debugger.event":
            await self._handle_debugger_event(params)
        elif event == "debugger.detached":
            tab_id = params.get("tabId")
            if type(tab_id) is int:
                self._extension_detach_epochs[tab_id] = self._extension_detach_epochs.get(tab_id, 0) + 1
                if params.get("reason") == "target_closed":
                    try:
                        target_id = self._registry.target_id_for_tab(tab_id)
                    except KeyError:
                        pass
                    else:
                        pending = TabReconnectEvent(tab_id, target_id, "pending")
                        self._pending_tab_reconnects[tab_id] = pending
                        self._notify_tab_reconnect(pending)
            await self._remove_tab_with_events(tab_id)
        elif event == "scope.tabRemoved":
            tab_id = params.get("tabId")
            if type(tab_id) is int:
                self._finish_tab_reconnect(self._pending_tab_reconnects.get(tab_id), "failed")
            await self._remove_tab_with_events(tab_id)
        elif event in {"scope.tabAdded", "tabs.created"}:
            tab_id = params.get("tabId")
            if type(tab_id) is not int:
                return
            if event == "scope.tabAdded":
                try:
                    self._registry.target_id_for_tab(tab_id)
                except KeyError:
                    pass
                else:
                    return
            generation = self._resume_tab_scope(tab_id)
            if self._auto_attach:
                self._spawn(
                    self._handle_tab_added(
                        params,
                        include_opener=event == "tabs.created",
                        generation=generation,
                    ),
                    event=event,
                    tab_id=tab_id,
                )
                await asyncio.sleep(0)
            else:
                await self._handle_tab_added(
                    params,
                    include_opener=event == "tabs.created",
                    generation=generation,
                )
        elif event == "extension.hello":
            self._extension_version = params.get("extensionVersion")
            scoped_tabs = params.get("scopedTabs")
            if isinstance(scoped_tabs, list):
                tabs = [
                    (tab, self._resume_tab_scope(tab["tabId"]))
                    for tab in scoped_tabs
                    if isinstance(tab, dict) and type(tab.get("tabId")) is int
                ]
                if self._auto_attach:
                    self._spawn(self._handle_hello_tabs(tabs), event="extension.hello")
                    await asyncio.sleep(0)
                else:
                    await self._handle_hello_tabs(tabs)

    async def on_extension_disconnect(self) -> None:
        async with self._client_guard:
            ws = self._client_ws
            self._client_ws = None
        self._reset_connection_state()
        if ws is not None and not ws.closed:
            await ws.close(code=1001, message=b"extension disconnected")

    async def _handle_websocket(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse(max_msg_size=_MAX_WS_MESSAGE_BYTES)
        await ws.prepare(request)
        async with self._client_guard:
            if self._client_ws is not None:
                rejected = True
            else:
                rejected = False
                self._client_ws = ws
        if rejected:
            await ws.close(code=4409, message=b"CDP client already connected")
            return ws

        try:
            async for message in ws:
                if message.type == WSMsgType.TEXT:
                    self._spawn_client_task(ws, self._handle_client_text(ws, message.data))
                elif message.type == WSMsgType.ERROR:
                    break
                elif message.type == WSMsgType.BINARY:
                    await ws.close(code=1003, message=b"text frames required")
                    break
        finally:
            await self._cancel_client_tasks(ws)
            async with self._client_guard:
                if self._client_ws is ws and ws not in self._closing_client_websockets:
                    self._client_ws = None
                    attached_tabs = self._attached_tabs.copy()
                    self._reset_connection_state()
                    # Chrome resumes paused frames when it detaches them from the debugger.
                    if attached_tabs and self._relay.connected:
                        for tab_id in attached_tabs:
                            self._spawn(self._disable_auto_attach(tab_id), event="client.disconnect", tab_id=tab_id)
                        # Start each request before a ready client can take the guard and suppress it.
                        await asyncio.sleep(0)
        return ws

    async def _disable_auto_attach(self, tab_id: int) -> None:
        try:
            await self._send_debugger_command(
                {
                    "tabId": tab_id,
                    "method": "Target.setAutoAttach",
                    "params": {"autoAttach": False, "waitForDebuggerOnStart": False, "flatten": True},
                },
                generation=None,
                retry_is_current=lambda: self._client_ws is None,
            )
        except Exception as exc:  # noqa: BLE001 - Log only the error type during disconnect.
            LOG.debug("browser_extension_auto_attach_disable_failed", error_type=type(exc).__name__)

    async def _handle_client_text(self, ws: web.WebSocketResponse, raw: str) -> None:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            await self._send(ws, {"error": {"code": -32700, "message": "Parse error"}})
            return
        if not isinstance(payload, dict):
            await self._send(ws, {"error": {"code": -32600, "message": "Invalid Request"}})
            return
        request_id = payload.get("id")
        method = payload.get("method")
        params = payload.get("params", {})
        if not isinstance(method, str) or not isinstance(params, dict):
            await self._send(ws, {"id": request_id, "error": {"code": -32600, "message": "Invalid Request"}})
            return
        LOG.debug("browser_extension_cdp_message", method=method, size_bytes=len(raw.encode()))
        session_id = payload.get("sessionId")
        try:
            if isinstance(session_id, str):
                if self._registry.is_browser_session_alias(session_id):
                    await self._handle_root_command(ws, request_id, method, params, session_id)
                else:
                    await self._handle_session_command(ws, request_id, session_id, method, params)
            else:
                await self._handle_root_command(ws, request_id, method, params)
        except (ExtensionRequestError, BrowserExtensionBrokerError) as exc:
            error = {"code": -32000, "message": f"{exc.code}: {exc.message}"}
            response = {"id": request_id, "error": error}
            if isinstance(session_id, str):
                response["sessionId"] = session_id
            await self._send(ws, response)

    async def _handle_session_command(
        self, ws: web.WebSocketResponse, request_id: object, session_id: str, method: str, params: dict
    ) -> None:
        try:
            tab_id, chrome_session_id = self._registry.resolve_session(session_id)
        except KeyError:
            await self._send(
                ws,
                {
                    "id": request_id,
                    "sessionId": session_id,
                    "error": {"code": -32001, "message": "session not found"},
                },
            )
            return
        if not is_cdp_method_allowed(method, params):
            raise ExtensionRequestError("CDP_METHOD_NOT_ALLOWED", "The requested CDP method is not allowed.")
        if method == "Target.getTargetInfo" and tab_id in self._unexposed_attached_tabs:
            await self._send_error(ws, request_id, -32000, "target not found", session_id)
            return
        if method == "Target.getTargetInfo" and isinstance(params.get("targetId"), str):
            try:
                requested_tab_id = self._registry.tab_for_target(params["targetId"])
            except KeyError:
                requested_tab_id = None
            if requested_tab_id in self._unexposed_attached_tabs:
                await self._send_error(ws, request_id, -32000, "target not found", session_id)
                return
        if method == "Target.getTargetInfo" and chrome_session_id is None and not params:
            try:
                target_id = self._registry.target_id_for_tab(tab_id)
            except KeyError:
                target_id = None
            if target_id is not None and self.target_attachment_snapshot(target_id):
                await self._reply(ws, request_id, {"targetInfo": self._target_info(tab_id)}, session_id)
                return
        relay_params = params
        if method == "Target.setAutoAttach" and params.get("autoAttach") is True:
            relay_params = {**params, "filter": [{"type": "iframe", "exclude": False}]}
        args = {"tabId": tab_id, "method": method, "params": relay_params}
        if chrome_session_id is not None:
            args["sessionId"] = chrome_session_id
        is_navigation = chrome_session_id is None and method in _NAVIGATION_METHODS
        navigation_marker = await self._begin_navigation(tab_id) if is_navigation else None
        generation = self._active_scope_generation(tab_id)

        def session_is_current() -> bool:
            try:
                return self._registry.resolve_session(session_id) == (tab_id, chrome_session_id)
            except KeyError:
                return False

        try:
            if is_navigation:
                relay_result = await self._request_debugger(args)
            elif is_page_change_bootstrap(method, params):
                relay_result = await self._send_page_helper(args, generation=generation, is_current=session_is_current)
            else:
                relay_result = await self._send_debugger_command(
                    args, generation=generation, retry_is_current=session_is_current
                )
        except (ExtensionRequestError, BrowserExtensionBrokerError) as exc:
            if not is_navigation:
                raise
            await self._finish_navigation(
                ws,
                request_id,
                session_id,
                tab_id,
                navigation_marker,
                error={"code": -32000, "message": f"{exc.code}: {exc.message}"},
            )
            return
        except BaseException:
            if is_navigation:
                await self._abort_navigation(tab_id, navigation_marker)
            raise
        if is_navigation:
            await self._finish_navigation(
                ws,
                request_id,
                session_id,
                tab_id,
                navigation_marker,
                result=relay_result.get("result", {}),
            )
            return
        # Event ordering requires no suspending await between the transport result and this send.
        await self._send(
            ws,
            {"id": request_id, "sessionId": session_id, "result": relay_result.get("result", {})},
        )

    async def _send_page_helper(
        self, args: dict[str, Any], *, generation: int | None, is_current: Callable[[], bool]
    ) -> dict[str, Any]:
        tab_id = args["tabId"]
        session_id = args.get("sessionId")
        connection_generation = self._connection_generation
        tab = self._tab_state(tab_id)
        document = tab.documents.setdefault(session_id, 0)

        def helper_is_current() -> bool:
            return (
                self._relay.connected
                and self._connection_generation == connection_generation
                and generation is not None
                and self._scope_is_current(tab_id, generation)
                and self._tab_states.get(tab_id) is tab
                and tab.documents.get(session_id) == document
                and is_current()
            )

        # Playwright keeps a failed helper installation for the life of the document.
        attempt = 1
        while True:
            try:
                return await self._send_debugger_command(
                    args, generation=generation, retry_is_current=helper_is_current
                )
            except (ExtensionRequestError, BrowserExtensionBrokerError) as exc:
                if not _may_be_sent_again(exc) or not helper_is_current():
                    raise
                await asyncio.sleep(_RETRY_PAUSE_SECONDS)
                if not helper_is_current():
                    raise
                attempt += 1
                with contained_effect("browser_extension_page_helper_repeated"):
                    LOG.info("browser_extension_page_helper_repeated", error_code=exc.code, attempt=attempt)

    def _tab_state(self, tab_id: int) -> _TabState:
        if tab_id not in self._tab_states:
            self._tab_states[tab_id] = _TabState()
        return self._tab_states[tab_id]

    async def _send_debugger_command(
        self,
        args: dict[str, Any],
        *,
        generation: int | None,
        retry_is_current: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        tab_id = args["tabId"]
        method = args["method"]
        previous_method = self._last_debugger_method.get(tab_id)
        self._last_debugger_method[tab_id] = method
        exempt = is_page_change_exempt(method, args.get("params", {})) or (
            method == "Input.insertText" and previous_method in ("Input.dispatchKeyEvent", "Input.insertText")
        )
        if method not in _SETUP_METHODS:
            return await self._dispatch_debugger_command(
                args, exempt=exempt, generation=generation, retry_is_current=retry_is_current
            )

        arrived_at = monotonic()
        session_id = args.get("sessionId")
        tab = self._tab_state(tab_id)

        def setup_is_current() -> bool:
            return (
                self._tab_states.get(tab_id) is tab
                and self._scope_is_current(tab_id, generation)
                and (retry_is_current is None or retry_is_current())
            )

        # A command whose target is gone fails at once, without a place in the line.
        line: AbstractAsyncContextManager[None] = tab.setup_lock if setup_is_current() else nullcontext()
        async with line:
            while True:
                if not setup_is_current():
                    raise _CommandTargetGone("CDP_ERROR", "The command target is no longer available.")
                waited = tab.frame_timed_out_at - arrived_at
                # A queued resume must not outlive its frame's initialization script.
                if session_id and arrived_at < tab.silent_frames.get(session_id, 0.0):
                    raise ExtensionRequestError("COMMAND_TIMEOUT", f"{_QUEUE_TIMEOUT_PREFIX}{method}")
                try:
                    if session_id and waited >= _FRAME_COMMAND_SECONDS and session_id not in tab.answering_frames:
                        await self._check_frame_answers(tab_id, session_id)
                        continue
                    return await self._dispatch_debugger_command(
                        args, exempt=exempt, generation=generation, retry_is_current=setup_is_current
                    )
                except (ExtensionRequestError, BrowserExtensionBrokerError) as exc:
                    if not _never_reached_chrome(exc):
                        if session_id and waited >= _FRAME_COMMAND_SECONDS and _chrome_command_timed_out(exc):
                            # A crashed frame answers only the check.
                            tab.silent_in_a_row = _SILENT_FRAMES_IN_A_ROW
                        raise
                    await asyncio.sleep(_RETRY_PAUSE_SECONDS)

    async def _check_frame_answers(self, tab_id: int, session_id: str) -> None:
        tab = self._tab_state(tab_id)
        silent_in_a_row = tab.silent_in_a_row
        answers = silent_in_a_row < _SILENT_FRAMES_IN_A_ROW
        if answers:
            # The extension waits only 2 s for this command, and the frame already has these values.
            check = {
                "tabId": tab_id,
                "sessionId": session_id,
                "method": "Target.setAutoAttach",
                "params": tab.auto_attach.get(session_id, dict(_CHILD_AUTO_ATTACH_PARAMS)),
            }
            try:
                try:
                    await self._request_debugger(check)
                except (ExtensionRequestError, BrowserExtensionBrokerError) as exc:
                    if _never_reached_chrome(exc) or not _may_be_sent_again(exc):
                        raise
                    await asyncio.sleep(_RETRY_PAUSE_SECONDS)
                    await self._request_debugger(check)
            except (ExtensionRequestError, BrowserExtensionBrokerError) as exc:
                if _never_reached_chrome(exc):
                    raise
                answers = not _chrome_command_timed_out(exc)
        if answers:
            tab.silent_in_a_row = 0
            tab.answering_frames.add(session_id)
        else:
            tab.silent_in_a_row = silent_in_a_row + 1
            tab.silent_frames[session_id] = monotonic()

    async def _request_debugger(self, args: dict[str, Any], *, hold: EventHold | None = None) -> dict[str, Any]:
        tab = self._tab_state(args["tabId"])
        if "sessionId" in args and args["method"] == "Target.setAutoAttach":
            tab.auto_attach[args["sessionId"]] = args["params"]
        sent_at = monotonic()
        try:
            result = await self._relay.request("debugger.send", args, hold=hold)
        except (ExtensionRequestError, BrowserExtensionBrokerError) as exc:
            if _never_reached_chrome(exc):
                raise
            now = monotonic()
            # The extension runs one command per tab at a time, so a previous command can use up the timeout.
            started_at = max(sent_at, tab.answered_at)
            frame_setup = "sessionId" in args and args["method"] in _SETUP_METHODS
            if frame_setup and _chrome_command_timed_out(exc) and now - started_at >= _FRAME_COMMAND_SECONDS:
                tab.frame_timed_out_at = now
                tab.answering_frames.clear()
                tab.silent_frames[args["sessionId"]] = now
                tab.silent_in_a_row = 0
            tab.answered_at = now
            if frame_setup and _chrome_command_timed_out(exc):
                # Page reads can use the tab before the next silent frame does.
                await asyncio.sleep(_RETRY_PAUSE_SECONDS)
            raise
        tab.answered_at = monotonic()
        return result

    async def _dispatch_debugger_command(
        self,
        args: dict[str, Any],
        *,
        exempt: bool,
        generation: int | None,
        retry_is_current: Callable[[], bool] | None = None,
    ) -> dict[str, Any]:
        method = args["method"]
        params = args.get("params", {})
        tab_id = args["tabId"]
        connection_generation = self._connection_generation
        mouse_event = method == "Input.dispatchMouseEvent"
        if mouse_event and not exempt:
            self._cancelled_mouse_presses.discard(tab_id)
        hold = EventHold(tab_id) if exempt else None
        try:
            try:
                return await self._request_debugger(args, hold=hold)
            except ExtensionRequestError as exc:
                if not _is_page_changed_cancellation(exc) or connection_generation != self._connection_generation:
                    raise
                if mouse_event and not exempt and exc.message == PAGE_CHANGED_BEFORE_START_MESSAGE:
                    self._cancelled_mouse_presses.add(tab_id)
                if not exempt or (mouse_event and tab_id in self._cancelled_mouse_presses):
                    raise
                tier = "R" if method in PAGE_CHANGE_TIER_R_METHODS or is_page_change_bootstrap(method, params) else "Q"
                if tier == "Q" and exc.message != PAGE_CHANGED_BEFORE_START_MESSAGE:
                    raise
                if (
                    not self._relay.connected
                    or generation is None
                    or not self._scope_is_current(tab_id, generation)
                    or (retry_is_current is not None and not retry_is_current())
                ):
                    raise
                message_kind = "before_start" if exc.message == PAGE_CHANGED_BEFORE_START_MESSAGE else "while_running"
            outcome = "error"
            try:
                if hold is not None:
                    hold.activate()
                result = await self._request_debugger(args, hold=hold)
                outcome = "success"
                return result
            finally:
                with contained_effect("browser_extension_page_changed_reissue"):
                    LOG.info(
                        "browser_extension_page_changed_reissue",
                        method=method,
                        tier=tier,
                        message_kind=message_kind,
                        outcome=outcome,
                    )
        except ExtensionRequestError as exc:
            # Installed builds can cancel a press Chrome already has, which would make Playwright press again.
            if (
                method.startswith("Input.")
                and exc.code == "COMMAND_TIMEOUT"
                and exc.message == PAGE_CHANGED_WHILE_RUNNING_MESSAGE
                and _reports_unsent_commands(self._extension_version)
            ):
                return {"result": {}}
            raise
        finally:
            if hold is not None:
                hold.release()

    async def _begin_navigation(self, tab_id: int) -> int:
        lock = self._navigation_locks.setdefault(tab_id, asyncio.Lock())
        async with lock:
            self._navigation_marker_counter += 1
            marker = self._navigation_marker_counter
            self._navigation_in_flight.setdefault(tab_id, set()).add(marker)
            return marker

    async def _finish_navigation(
        self,
        ws: web.WebSocketResponse,
        request_id: object,
        session_id: str,
        tab_id: int,
        navigation_marker: int | None,
        *,
        result: dict | None = None,
        error: dict | None = None,
    ) -> None:
        response = {"id": request_id, "sessionId": session_id}
        if error is None:
            response["result"] = result or {}
        else:
            response["error"] = error
        lock = self._navigation_locks.setdefault(tab_id, asyncio.Lock())
        async with lock:
            in_flight = self._navigation_in_flight.get(tab_id)
            if in_flight is None or navigation_marker not in in_flight:
                await self._send(ws, response)
                return
            response_forwarded = False
            events: list[dict] = []
            event_generation = self._connection_generation
            try:
                await self._send(ws, response)
                response_forwarded = True
            finally:
                in_flight.discard(navigation_marker)
                is_current_set = self._navigation_in_flight.get(tab_id) is in_flight
                if is_current_set and not in_flight:
                    self._navigation_in_flight.pop(tab_id, None)
                    if not response_forwarded:
                        self._discard_navigation_events(tab_id)
                    else:
                        events, event_generation = self._take_navigation_events(tab_id)
            if is_current_set and not in_flight:
                await self._flush_navigation_events(tab_id, events, event_generation)

    async def _abort_navigation(self, tab_id: int, navigation_marker: int | None = None) -> None:
        lock = self._navigation_locks.setdefault(tab_id, asyncio.Lock())
        async with lock:
            in_flight = self._navigation_in_flight.get(tab_id)
            if not in_flight:
                return
            if navigation_marker is not None and navigation_marker not in in_flight:
                return
            if navigation_marker is None:
                in_flight.clear()
            else:
                in_flight.discard(navigation_marker)
            if in_flight:
                return
            self._navigation_in_flight.pop(tab_id, None)
            events, event_generation = self._take_navigation_events(tab_id)
            await self._flush_navigation_events(
                tab_id,
                events,
                event_generation,
                forward_navigation_sensitive=False,
            )

    async def _flush_navigation_events(
        self,
        tab_id: int,
        events: list[dict] | None = None,
        event_generation: int | None = None,
        *,
        forward_navigation_sensitive: bool = True,
    ) -> None:
        if events is None:
            events, event_generation = self._take_navigation_events(tab_id)
        if event_generation is None:
            event_generation = self._connection_generation
        for payload in events:
            if event_generation != self._connection_generation:
                LOG.debug(
                    "browser_extension_stale_navigation_event_batch_dropped",
                    tab_id=tab_id,
                    batch_generation=event_generation,
                    current_generation=self._connection_generation,
                    buffered_event_count=len(events),
                )
                return
            if not forward_navigation_sensitive and self._is_navigation_sensitive_event(payload):
                continue
            await self._forward_debugger_event(payload)

    @staticmethod
    def _is_navigation_sensitive_event(payload: dict) -> bool:
        method = payload.get("method")
        return isinstance(method, str) and (
            method in _NAVIGATION_SENSITIVE_EVENT_METHODS or method.startswith("Runtime.executionContext")
        )

    @staticmethod
    def _is_navigation_commit_event(payload: dict) -> bool:
        return payload.get("method") in _NAVIGATION_COMMIT_EVENT_METHODS

    def _bound_navigation_sensitive_events(self, tab_id: int, events: list[dict]) -> list[dict]:
        if len(events) <= _NAVIGATION_SENSITIVE_EVENT_BUFFER_LIMIT:
            return events

        commit_indexes = [index for index, event in enumerate(events) if self._is_navigation_commit_event(event)]
        execution_context_indexes = [
            index
            for index, event in enumerate(events)
            if isinstance(event.get("method"), str) and event["method"].startswith("Runtime.executionContext")
        ]
        priority_index_set = set(commit_indexes) | set(execution_context_indexes)
        priority_indexes = sorted(priority_index_set)
        if len(priority_indexes) >= _NAVIGATION_SENSITIVE_EVENT_BUFFER_LIMIT:
            keep_indexes = set(priority_indexes[-_NAVIGATION_SENSITIVE_EVENT_BUFFER_LIMIT:])
        else:
            other_indexes = [index for index in range(len(events)) if index not in priority_index_set]
            keep_indexes = set(priority_indexes)
            keep_indexes.update(other_indexes[-(_NAVIGATION_SENSITIVE_EVENT_BUFFER_LIMIT - len(priority_indexes)) :])
        retained_events = [event for index, event in enumerate(events) if index in keep_indexes]
        dropped_event_count = len(events) - len(retained_events)
        dropped_commit_event_count = len(commit_indexes) - sum(index in keep_indexes for index in commit_indexes)
        dropped_execution_context_event_count = len(execution_context_indexes) - sum(
            index in keep_indexes for index in execution_context_indexes
        )
        LOG.warning(
            "browser_extension_navigation_sensitive_event_buffer_overflow",
            tab_id=tab_id,
            buffered_event_count=len(events),
            retained_event_count=len(retained_events),
            dropped_event_count=dropped_event_count,
            dropped_non_commit_event_count=dropped_event_count - dropped_commit_event_count,
            dropped_commit_event_count=dropped_commit_event_count,
            dropped_execution_context_event_count=dropped_execution_context_event_count,
            max_buffered_events=_NAVIGATION_SENSITIVE_EVENT_BUFFER_LIMIT,
        )
        return retained_events

    async def _handle_root_command(
        self,
        ws: web.WebSocketResponse,
        request_id: object,
        method: str,
        params: dict,
        response_session_id: str | None = None,
    ) -> None:
        if method == "Target.setAutoAttach":
            async with self._root_target_setup_lock:
                await self._set_auto_attach(ws, request_id, params, response_session_id)
            return
        if method in _ROOT_TARGET_GATE_METHODS:
            # Auto-attach replaces temporary tab-<id> targets with main-frame ids.
            # Wait for that setup without serializing these commands afterward.
            async with self._root_target_setup_lock:
                pass

        if method == "Browser.getVersion":
            await self._reply(ws, request_id, dict(_VERSION_RESULT), response_session_id)
        elif method == "Browser.setDownloadBehavior":
            await self._reply(ws, request_id, {}, response_session_id)
        elif method == "Browser.close":
            await self._reply(ws, request_id, {}, response_session_id)
            self._closing_client_websockets.add(ws)
            self._spawn(self._shutdown_client(ws), event="Browser.close")
        elif method == "Browser.getWindowForTarget":
            await self._reply(
                ws,
                request_id,
                {"windowId": 1, "bounds": dict(_WINDOW_BOUNDS)},
                response_session_id,
            )
        elif method == "Browser.setWindowBounds":
            await self._reply(ws, request_id, {}, response_session_id)
        elif method == "Browser.getWindowBounds":
            await self._reply(ws, request_id, {"bounds": dict(_WINDOW_BOUNDS)}, response_session_id)
        elif method == "Target.setDiscoverTargets":
            await self._set_discover_targets(ws, request_id, params, response_session_id)
        elif method == "Target.getTargets":
            self._register_scoped_tabs()
            await self._reply(
                ws,
                request_id,
                {"targetInfos": self._page_target_infos()},
                response_session_id,
            )
        elif method == "Target.getTargetInfo":
            await self._get_target_info(ws, request_id, params, response_session_id)
        elif method == "Target.createTarget":
            await self._create_target(ws, request_id, params, response_session_id)
        elif method == "Target.closeTarget":
            await self._close_target(ws, request_id, params, response_session_id)
        elif method == "Target.activateTarget":
            await self._activate_target(ws, request_id, params, response_session_id)
        elif method == "Target.attachToTarget":
            await self._attach_to_target(ws, request_id, params, response_session_id)
        elif method == "Target.attachToBrowserTarget":
            await self._attach_to_browser_target(ws, request_id, response_session_id)
        elif method == "Target.detachFromTarget":
            await self._detach_from_target(ws, request_id, params, response_session_id)
        else:
            await self._send_error(
                ws,
                request_id,
                -32601,
                f"'{method}' wasn't found",
                response_session_id,
            )

    async def _set_auto_attach(
        self,
        ws: web.WebSocketResponse,
        request_id: object,
        params: dict,
        response_session_id: str | None,
    ) -> None:
        previous_auto_attach = self._auto_attach
        self._auto_attach = params.get("autoAttach") is True
        if not self._auto_attach:
            await self._reply(ws, request_id, {}, response_session_id)
            return
        tabs = [tab for tab in self._relay.scoped_tabs if isinstance(tab, dict)]
        if not tabs:
            # Acquire a root tab through the transport: a multi-client broker grants a
            # lease (free user-shared tab or a new scoped tab); the embedded relay
            # returns its first scoped tab or None.
            try:
                root = await self._relay.ensure_root_lease()
            except Exception as exc:
                LOG.debug(
                    "browser_extension_root_lease_failed",
                    error_type=type(exc).__name__,
                )
                root = None
            if root is not None and type(root.get("tabId")) is int:
                tabs = [root]
        if not tabs:
            try:
                created = await self._relay.request("tabs.create", {"url": "about:blank"})
                tab_id = created["tabId"]
                if type(tab_id) is not int:
                    raise BrowserExtensionError("Created tab id is invalid")
            except BaseException:
                self._auto_attach = previous_auto_attach
                raise
            tabs = [{"tabId": tab_id, "url": "about:blank", "title": ""}]

        newly_attached: list[tuple[int, str, int]] = []
        deferred_tabs: list[tuple[dict, int]] = []
        remaining_tabs: list[tuple[int, int]] = []
        lost_tab_error: BrowserExtensionError | None = None
        connection_generation = self._connection_generation
        try:
            for tab in tabs:
                tab_id = tab.get("tabId")
                if type(tab_id) is not int:
                    continue
                generation = self._active_scope_generation(tab_id)
                if generation is None:
                    continue
                try:
                    attached = await self._ensure_attached(tab, generation=generation)
                except BrowserExtensionError as exc:
                    if _is_page_changed_cancellation(exc):
                        remaining_tabs.append((tab_id, generation))
                    elif _is_lost_tab(exc):
                        lost_tab_error = exc
                    else:
                        raise
                    deferred_tabs.append((tab, generation))
                    continue
                if attached is not None:
                    remaining_tabs.append((tab_id, generation))
                    target_id, is_new = attached
                    if is_new:
                        newly_attached.append((tab_id, target_id, generation))
            if lost_tab_error is not None and not any(self._scope_is_current(*tab) for tab in remaining_tabs):
                raise lost_tab_error
        except BaseException:
            self._auto_attach = previous_auto_attach
            for attached_tab_id, _, _ in reversed(newly_attached):
                await self._discard_failed_attachment_safely(
                    attached_tab_id,
                    suppress_interrupts=True,
                )
            raise

        await self._reply(ws, request_id, {}, response_session_id)
        for tab_id, target_id, generation in newly_attached:
            await self._emit_attached(tab_id, target_id, generation)
        for tab, generation in deferred_tabs:
            self._spawn(
                self._handle_tab_added(
                    tab, include_opener=False, generation=generation, connection_generation=connection_generation
                ),
                event="Target.setAutoAttach",
                tab_id=tab["tabId"],
            )

    async def _set_discover_targets(
        self,
        ws: web.WebSocketResponse,
        request_id: object,
        params: dict,
        response_session_id: str | None,
    ) -> None:
        self._discover_targets = params.get("discover") is True
        self._register_scoped_tabs()
        await self._reply(ws, request_id, {}, response_session_id)
        if self._discover_targets:
            for target_info in self._page_target_infos():
                await self._emit(
                    "Target.targetCreated",
                    {"targetInfo": target_info},
                    response_session_id,
                )
            await self._emit(
                "Target.targetCreated",
                {"targetInfo": dict(_BROWSER_TARGET_INFO)},
                response_session_id,
            )

    async def _get_target_info(
        self,
        ws: web.WebSocketResponse,
        request_id: object,
        params: dict,
        response_session_id: str | None,
    ) -> None:
        target_id = params.get("targetId")
        if target_id is None:
            target_info = dict(_BROWSER_TARGET_INFO)
        else:
            self._register_scoped_tabs()
            try:
                if not isinstance(target_id, str):
                    raise KeyError(target_id)
                tab_id = self._registry.tab_for_target(target_id)
                if tab_id in self._unexposed_attached_tabs:
                    raise KeyError(target_id)
                target_info = self._registry.target_info(target_id)
                if target_id == self._registry.target_id_for_tab(tab_id):
                    target_info = self._target_info(tab_id)
            except KeyError:
                await self._send_error(ws, request_id, -32000, "target not found", response_session_id)
                return
        await self._reply(ws, request_id, {"targetInfo": target_info}, response_session_id)

    async def _create_target(
        self,
        ws: web.WebSocketResponse,
        request_id: object,
        params: dict,
        response_session_id: str | None,
    ) -> None:
        url = params.get("url", "about:blank")
        if not isinstance(url, str):
            url = "about:blank"
        created = await self._relay.request("tabs.create", {"url": url})
        tab = {"tabId": created["tabId"], "url": url, "title": ""}
        tab_id = tab["tabId"]
        if type(tab_id) is not int:
            await self._send_error(ws, request_id, -32000, "created target is invalid", response_session_id)
            return
        generation = self._resume_tab_scope(tab_id)
        attached = await self._ensure_attached(tab, generation=generation)
        if attached is None:
            await self._send_error(ws, request_id, -32000, "target was revoked", response_session_id)
            return
        target_id, is_new = attached
        if is_new:
            await self._emit_attached(tab_id, target_id, generation)
        await self._reply(ws, request_id, {"targetId": target_id}, response_session_id)

    async def _close_target(
        self,
        ws: web.WebSocketResponse,
        request_id: object,
        params: dict,
        response_session_id: str | None,
    ) -> None:
        target_id = params.get("targetId")
        if not isinstance(target_id, str):
            await self._send_error(ws, request_id, -32000, "target not found", response_session_id)
            return
        try:
            tab_id = self._registry.tab_for_target(target_id)
        except KeyError:
            await self._send_error(ws, request_id, -32000, "target not found", response_session_id)
            return
        await self._relay.request("tabs.remove", {"tabId": tab_id})
        await self._reply(ws, request_id, {"success": True}, response_session_id)

    async def _activate_target(
        self,
        ws: web.WebSocketResponse,
        request_id: object,
        params: dict,
        response_session_id: str | None,
    ) -> None:
        target_id = params.get("targetId")
        if not isinstance(target_id, str):
            await self._send_error(ws, request_id, -32000, "target not found", response_session_id)
            return
        try:
            tab_id = self._registry.tab_for_target(target_id)
        except KeyError:
            await self._send_error(ws, request_id, -32000, "target not found", response_session_id)
            return
        await self._relay.request("tabs.activate", {"tabId": tab_id})
        await self._reply(ws, request_id, {}, response_session_id)

    async def _attach_to_target(
        self,
        ws: web.WebSocketResponse,
        request_id: object,
        params: dict,
        response_session_id: str | None,
    ) -> None:
        self._register_scoped_tabs()
        requested_target_id = params.get("targetId")
        if not isinstance(requested_target_id, str):
            await self._send_error(ws, request_id, -32000, "target not found", response_session_id)
            return
        try:
            tab_id = self._registry.tab_for_target(requested_target_id)
            info = self._target_info(tab_id)
        except KeyError:
            await self._send_error(ws, request_id, -32000, "target not found", response_session_id)
            return
        tab = {"tabId": tab_id, "url": info["url"], "title": info["title"]}
        generation = self._active_scope_generation(tab_id)
        if generation is None:
            await self._send_error(ws, request_id, -32000, "target was revoked", response_session_id)
            return
        attached = await self._ensure_attached(tab, generation=generation)
        if attached is None:
            await self._send_error(ws, request_id, -32000, "target was revoked", response_session_id)
            return
        target_id, is_new = attached
        session_id = self._registry.create_root_session_alias(tab_id)
        await self._reply(ws, request_id, {"sessionId": session_id}, response_session_id)
        if is_new:
            await self._emit_attached(tab_id, target_id, generation)

    async def _attach_to_browser_target(
        self,
        ws: web.WebSocketResponse,
        request_id: object,
        response_session_id: str | None,
    ) -> None:
        session_id = self._registry.create_browser_session_alias()
        await self._reply(ws, request_id, {"sessionId": session_id}, response_session_id)

    async def _detach_from_target(
        self,
        ws: web.WebSocketResponse,
        request_id: object,
        params: dict,
        response_session_id: str | None,
    ) -> None:
        session_id = params.get("sessionId")
        if isinstance(session_id, str):
            if self._registry.remove_browser_session_alias(session_id):
                await self._reply(ws, request_id, {}, response_session_id)
                return
            if self._registry.remove_root_session_alias(session_id):
                await self._reply(ws, request_id, {}, response_session_id)
                return
            try:
                tab_id, chrome_session_id = self._registry.resolve_session(session_id)
            except KeyError:
                tab_id = None
                chrome_session_id = None
            if tab_id is not None and chrome_session_id is None:
                await self._abort_navigation(tab_id)
                await self._relay.request("debugger.detach", {"tabId": tab_id})
                self._forget_tab(tab_id)
        await self._reply(ws, request_id, {}, response_session_id)

    async def _handle_debugger_event(self, payload: dict, replaying_pending_event: bool = False) -> None:
        tab_id = payload.get("tabId")
        method = payload.get("method")
        event_params = payload.get("params")
        if type(tab_id) is not int or not isinstance(method, str) or not isinstance(event_params, dict):
            return
        # Navigation can delay delivery to Playwright, but the old document is already gone.
        if method == "Runtime.executionContextsCleared" and not replaying_pending_event:
            tab = self._tab_states.get(tab_id)
            session_id = payload.get("sessionId")
            if tab is not None and (session_id is None or isinstance(session_id, str)) and session_id in tab.documents:
                tab.documents[session_id] += 1
        event_generation = self._connection_generation
        lock = self._navigation_locks.setdefault(tab_id, asyncio.Lock())
        async with lock:
            if event_generation != self._connection_generation:
                return
            # A "Leave site?" dialog blocks the navigation until the client answers it.
            opens_dialog = method == "Page.javascriptDialogOpening" and payload.get("sessionId") is None
            if tab_id in self._navigation_in_flight and not opens_dialog:
                if tab_id in self._navigation_overflowed:
                    if self._is_navigation_sensitive_event(payload):
                        events = self._navigation_events.setdefault(tab_id, [])
                        self._navigation_event_generations.setdefault(tab_id, event_generation)
                        events.append(payload)
                        self._navigation_events[tab_id] = self._bound_navigation_sensitive_events(tab_id, events)
                    else:
                        await self._flush_navigation_events(tab_id, [payload], event_generation)
                    return
                events = self._navigation_events.setdefault(tab_id, [])
                batch_generation = self._navigation_event_generations.setdefault(tab_id, event_generation)
                if batch_generation != self._connection_generation:
                    return
                if len(events) < _NAVIGATION_EVENT_BUFFER_LIMIT:
                    events.append(payload)
                    return
                buffered_events = [*events, payload]
                events.clear()
                self._navigation_overflowed.add(tab_id)
                events_to_flush = [event for event in buffered_events if not self._is_navigation_sensitive_event(event)]
                sensitive_events = [event for event in buffered_events if self._is_navigation_sensitive_event(event)]
                if sensitive_events:
                    self._navigation_events[tab_id] = self._bound_navigation_sensitive_events(tab_id, sensitive_events)
                    self._navigation_event_generations[tab_id] = batch_generation
                else:
                    self._navigation_events.pop(tab_id, None)
                    self._navigation_event_generations.pop(tab_id, None)
                LOG.warning(
                    "browser_extension_navigation_event_buffer_overflow",
                    tab_id=tab_id,
                    buffered_event_count=len(buffered_events),
                    forwarded_non_navigation_event_count=len(events_to_flush),
                    buffered_navigation_event_count=len(sensitive_events),
                    max_buffered_events=_NAVIGATION_EVENT_BUFFER_LIMIT,
                )
                if events_to_flush:
                    await self._flush_navigation_events(tab_id, events_to_flush, batch_generation)
                return
            await self._forward_debugger_event(payload, replaying_pending_event)

    async def _forward_debugger_event(
        self,
        payload: dict,
        replaying_pending_event: bool = False,
    ) -> None:
        tab_id = payload.get("tabId")
        method = payload.get("method")
        event_params = payload.get("params")
        if type(tab_id) is not int or not isinstance(method, str) or not isinstance(event_params, dict):
            return
        payload_session_id = payload.get("sessionId")
        if (
            isinstance(payload_session_id, str)
            and payload_session_id in self._pending_child_sessions
            and not replaying_pending_event
        ):
            self._pending_child_events.setdefault(payload_session_id, []).append(payload)
            return
        try:
            if isinstance(payload_session_id, str):
                outer_session_ids = [payload_session_id]
                self._registry.resolve_session(outer_session_ids[0])
            else:
                outer_session_ids = self._registry.root_session_ids(tab_id)
        except KeyError:
            return

        if method == "Page.frameNavigated":
            self._update_main_frame(tab_id, event_params)
        if method == "Target.attachedToTarget":
            child_session_id = event_params.get("sessionId")
            target_info = event_params.get("targetInfo")
            if isinstance(child_session_id, str) and isinstance(target_info, dict):
                # The tab's debugger session reports its own top-level document as a
                # "page" child on every cross-process swap; a real browser endpoint
                # never surfaces that, and forwarding it duplicates the tab target.
                if target_info.get("type") == "page":
                    return
                if target_info.get("type") in _UNSUPPORTED_CHILD_TARGET_TYPES:
                    if child_session_id in self._pending_child_sessions:
                        return
                    self._pending_child_sessions.add(child_session_id)
                    self._spawn(
                        self._discard_unsupported_child(tab_id, child_session_id, target_info),
                        event="Target.attachedToTarget",
                        tab_id=tab_id,
                    )
                    await asyncio.sleep(0)
                    return
                if self._auto_attach:
                    if child_session_id in self._pending_child_sessions:
                        return
                    self._pending_child_sessions.add(child_session_id)
                    self._spawn(
                        self._initialize_child_target(
                            tab_id,
                            child_session_id,
                            target_info,
                            event_params,
                            outer_session_ids,
                        ),
                        event="Target.attachedToTarget",
                        tab_id=tab_id,
                    )
                    await asyncio.sleep(0)
                else:
                    self._registry.register_child_session(tab_id, child_session_id, target_info)
                    await self._emit_to_sessions(method, event_params, outer_session_ids)
                return
        elif method == "Target.detachedFromTarget":
            child_session_id = event_params.get("sessionId")
            if not isinstance(child_session_id, str):
                return
            if tab_id in self._tab_states:
                tab = self._tab_states[tab_id]
                for frames in (tab.documents, tab.silent_frames, tab.auto_attach):
                    frames.pop(child_session_id, None)
            if child_session_id in self._pending_child_sessions:
                self._pending_child_sessions.discard(child_session_id)
                self._spawn(
                    self._discard_buffered_child_events(tab_id, child_session_id),
                    event="Target.detachedFromTarget",
                    tab_id=tab_id,
                )
            try:
                self._registry.resolve_session(child_session_id)
            except KeyError:
                return
            await self._emit_to_sessions(method, event_params, outer_session_ids)
            self._registry.remove_child_session(child_session_id)
            return
        await self._emit_to_sessions(method, event_params, outer_session_ids)

    async def _initialize_child_target(
        self,
        tab_id: int,
        child_session_id: str,
        target_info: dict,
        event_params: dict,
        outer_session_ids: list[str],
    ) -> None:
        try:
            await self._wait_until_child_answers(tab_id, child_session_id)
        except Exception as exc:
            LOG.debug(
                "browser_extension_child_auto_attach_failed",
                method="Target.setAutoAttach",
                error_code=exc.code if isinstance(exc, ExtensionRequestError) else "INTERNAL",
                target_type=target_info.get("type"),
            )
            try:
                await self._discard_buffered_child_events(tab_id, child_session_id)
                if not isinstance(exc, _CommandTargetGone):
                    await self._resume_and_detach_unserviceable_child(
                        tab_id, child_session_id, resume=event_params.get("waitingForDebugger") is not False
                    )
            finally:
                self._pending_child_sessions.discard(child_session_id)
            return

        if child_session_id not in self._pending_child_sessions or not self._auto_attach:
            await self._discard_buffered_child_events(tab_id, child_session_id)
            await self._resume_and_detach_unserviceable_child(tab_id, child_session_id)
            self._pending_child_sessions.discard(child_session_id)
            return
        live_outer_session_ids = []
        for outer_session_id in outer_session_ids:
            try:
                self._registry.resolve_session(outer_session_id)
            except KeyError:
                continue
            live_outer_session_ids.append(outer_session_id)
        if not live_outer_session_ids:
            try:
                await self._discard_buffered_child_events(tab_id, child_session_id)
                await self._resume_and_detach_unserviceable_child(tab_id, child_session_id)
            finally:
                self._pending_child_sessions.discard(child_session_id)
            return
        self._registry.register_child_session(tab_id, child_session_id, target_info)
        await self._emit_to_sessions("Target.attachedToTarget", event_params, live_outer_session_ids)
        await self._replay_buffered_child_events(child_session_id)
        self._pending_child_sessions.discard(child_session_id)

    async def _wait_until_child_answers(self, tab_id: int, child_session_id: str) -> None:
        generation = self._active_scope_generation(tab_id)
        tab = self._tab_state(tab_id)

        def is_pending() -> bool:
            return child_session_id in self._pending_child_sessions and self._scope_is_current(tab_id, generation)

        pause = 0.0
        turn: AbstractAsyncContextManager[None] = nullcontext()
        while True:
            async with turn:
                ask_at = monotonic() + pause
                while (
                    self._auto_attach
                    and is_pending()
                    and (monotonic() < ask_at or (pause and tab.unchecked_frame_turn.locked()))
                ):
                    await asyncio.sleep(_RETRY_PAUSE_SECONDS)
                if not self._auto_attach:
                    return
                try:
                    await self._send_debugger_command(
                        {
                            "tabId": tab_id,
                            "sessionId": child_session_id,
                            "method": "Target.setAutoAttach",
                            "params": dict(_CHILD_AUTO_ATTACH_PARAMS),
                        },
                        generation=generation,
                        retry_is_current=is_pending,
                    )
                except (ExtensionRequestError, BrowserExtensionBrokerError) as exc:
                    if not _chrome_command_timed_out(exc) and not _never_reached_chrome(exc):
                        raise
                    # A resume can hold the tab's queue for 24 s, and Chrome never runs a frame that is only detached.
                    if child_session_id in tab.auto_attach:
                        pause = min(2 * pause or _SILENT_FRAME_PAUSE_SECONDS, _LONGEST_SILENT_FRAME_PAUSE_SECONDS)
                        turn = tab.silent_frame_turn
                    else:
                        # A frame that was refused without a check may be healthy, so it goes before the silent ones.
                        turn = tab.unchecked_frame_turn
                else:
                    return

    async def _replay_buffered_child_events(self, child_session_id: str) -> None:
        events = self._pending_child_events.get(child_session_id, [])
        event_index = 0
        while event_index < len(events):
            payload = events[event_index]
            event_index += 1
            await self._handle_debugger_event(payload, replaying_pending_event=True)
        self._pending_child_events.pop(child_session_id, None)

    async def _discard_buffered_child_events(self, tab_id: int, child_session_id: str) -> None:
        events = self._pending_child_events.pop(child_session_id, [])
        buffered_child_session_ids: set[str] = set()
        for payload in events:
            if payload.get("method") != "Target.attachedToTarget":
                continue
            event_params = payload.get("params")
            if not isinstance(event_params, dict):
                continue
            buffered_child_session_id = event_params.get("sessionId")
            if not isinstance(buffered_child_session_id, str):
                continue
            buffered_child_session_ids.add(buffered_child_session_id)
        for buffered_child_session_id in buffered_child_session_ids:
            self._pending_child_sessions.add(buffered_child_session_id)
            try:
                await self._discard_buffered_child_events(tab_id, buffered_child_session_id)
                await self._resume_and_detach_unserviceable_child(tab_id, buffered_child_session_id)
            finally:
                self._pending_child_sessions.discard(buffered_child_session_id)

    async def _discard_unsupported_child(self, tab_id: int, child_session_id: str, target_info: dict) -> None:
        LOG.debug(
            "browser_extension_child_target_skipped",
            target_type=target_info.get("type"),
        )
        try:
            await self._discard_buffered_child_events(tab_id, child_session_id)
            await self._resume_and_detach_unserviceable_child(tab_id, child_session_id)
        finally:
            self._pending_child_sessions.discard(child_session_id)

    async def _resume_and_detach_unserviceable_child(
        self, tab_id: int, child_session_id: str, *, resume: bool = True
    ) -> None:
        if child_session_id not in self._pending_child_sessions:
            return
        if resume:
            try:
                await self._send_debugger_command(
                    {
                        "tabId": tab_id,
                        "sessionId": child_session_id,
                        "method": "Runtime.runIfWaitingForDebugger",
                        "params": {},
                    },
                    generation=self._active_scope_generation(tab_id),
                    retry_is_current=lambda: child_session_id in self._pending_child_sessions,
                )
            except _CommandTargetGone:
                return
            except Exception as exc:
                LOG.debug(
                    "browser_extension_child_resume_failed",
                    method="Runtime.runIfWaitingForDebugger",
                    error_type=type(exc).__name__,
                )
            if child_session_id not in self._pending_child_sessions:
                return
        try:
            await self._request_debugger(
                {
                    "tabId": tab_id,
                    "method": "Target.detachFromTarget",
                    "params": {"sessionId": child_session_id},
                },
            )
        except Exception as exc:
            LOG.debug(
                "browser_extension_child_detach_failed",
                method="Target.detachFromTarget",
                error_type=type(exc).__name__,
            )

    async def _handle_hello_tabs(self, tabs: list[tuple[dict, int]]) -> None:
        for tab, generation in tabs:
            await self._handle_tab_added(tab, include_opener=False, generation=generation)

    async def _handle_tab_added(
        self, params: dict, include_opener: bool, generation: int, connection_generation: int | None = None
    ) -> None:
        tab_id = params.get("tabId")
        pending = self._pending_tab_reconnects.get(tab_id) if type(tab_id) is int else None
        try:
            if self._auto_attach:
                async with self._root_target_setup_lock:
                    if connection_generation is not None and (
                        connection_generation != self._connection_generation or not self._auto_attach
                    ):
                        return
                    await self._handle_tab_added_locked(params, include_opener, generation)
                return
            if connection_generation is not None:
                return
            await self._handle_tab_added_locked(params, include_opener, generation)
        finally:
            self._finish_tab_reconnect(pending, "failed")

    async def _handle_tab_added_locked(self, params: dict, include_opener: bool, generation: int) -> None:
        tab_id = params.get("tabId")
        if type(tab_id) is not int:
            return
        pending = self._pending_tab_reconnects.get(tab_id)
        opener_id = None
        opener_tab_id = params.get("openerTabId")
        if include_opener and self._auto_attach and type(opener_tab_id) is int:
            try:
                opener_id = self._registry.target_id_for_tab(opener_tab_id)
            except KeyError:
                opener_id = None
        tab = {
            "tabId": tab_id,
            "url": params.get("url") if isinstance(params.get("url"), str) else "about:blank",
            "title": params.get("title") if isinstance(params.get("title"), str) else "",
        }
        if self._auto_attach:
            attached = await self._ensure_attached(tab, opener_id, generation)
            if attached is None:
                return
            target_id, is_new = attached
            if is_new:
                await self._emit_attached(tab_id, target_id, generation)
        else:
            if not self._scope_is_current(tab_id, generation):
                return
            is_new = not self._registry.has_tab(tab_id)
            self._register_tab(tab, opener_id)
        if (
            is_new
            and self._discover_targets
            and self._scope_is_current(tab_id, generation)
            and tab_id not in self._unexposed_attached_tabs
        ):
            await self._emit(
                "Target.targetCreated",
                {"targetInfo": self._target_info(tab_id)},
                scope_guard=(tab_id, generation),
            )
        if not self._auto_attach and self._scope_is_current(tab_id, generation):
            self._finish_tab_reconnect(pending, "done", self._registry.target_id_for_tab(tab_id))

    async def _remove_tab_with_events(self, tab_id: object) -> None:
        if type(tab_id) is not int:
            return
        self._revoke_tab_scope(tab_id)
        await self._abort_navigation(tab_id)
        lock = self._attach_locks.setdefault(tab_id, asyncio.Lock())
        async with lock:
            try:
                session_ids = self._registry.root_session_ids(tab_id)
                target_id = self._registry.target_id_for_tab(tab_id)
            except KeyError:
                self._forget_tab(tab_id)
                return
            self._forget_tab(tab_id)
            for session_id in session_ids:
                await self._emit(
                    "Target.detachedFromTarget",
                    {"sessionId": session_id, "targetId": target_id},
                )
            await self._emit("Target.targetDestroyed", {"targetId": target_id})

    async def _ensure_attached(
        self,
        tab: dict,
        opener_id: str | None = None,
        generation: int | None = None,
    ) -> tuple[str, bool] | None:
        tab_id = tab.get("tabId")
        if type(tab_id) is not int:
            raise BrowserExtensionError("Scoped tab id is invalid")
        if generation is None:
            generation = self._active_scope_generation(tab_id)
        if generation is None:
            return None
        lock = self._attach_locks.setdefault(tab_id, asyncio.Lock())
        async with lock:
            if not self._scope_is_current(tab_id, generation):
                return None
            is_new = tab_id not in self._attached_tabs or tab_id in self._unexposed_attached_tabs
            if is_new:
                debugger_attached = tab_id in self._attached_tabs
                attachment_committed = False
                preserve_attachment = False
                connection_generation = self._connection_generation
                cleanup_suppress_interrupts = True
                extension_detach_epoch = self._extension_detach_epochs.get(tab_id, 0)
                try:
                    if not debugger_attached:
                        try:
                            await self._relay.request("debugger.attach", {"tabId": tab_id})
                            debugger_attached = True
                        except ExtensionRequestError as exc:
                            if exc.code != "CDP_ERROR" or "already attached" not in exc.message.lower():
                                raise
                            debugger_attached = True
                    real_target_id = await self._fetch_main_frame_id(tab_id, generation)
                    if not self._scope_is_current(tab_id, generation):
                        cleanup_suppress_interrupts = False
                        return None
                    target_id = self._register_tab(tab, opener_id, real_target_id)
                    self._attached_tabs.add(tab_id)
                    self._unexposed_attached_tabs.discard(tab_id)
                    attachment_committed = True
                except BrowserExtensionError as exc:
                    same_connection = connection_generation == self._connection_generation
                    scope_is_current = self._scope_is_current(tab_id, generation)
                    # The extension detaches such a tab itself. A detach from here could end one that stays shared.
                    preserve_attachment = _is_lost_tab(exc)
                    if debugger_attached and _is_page_changed_cancellation(exc):
                        preserve_attachment = True
                        if same_connection and scope_is_current:
                            self._attached_tabs.add(tab_id)
                            self._unexposed_attached_tabs.add(tab_id)
                    elif same_connection and not scope_is_current:
                        cleanup_suppress_interrupts = False
                        return None
                    raise
                finally:
                    if (
                        debugger_attached
                        and not attachment_committed
                        and not preserve_attachment
                        and self._extension_detach_epochs.get(tab_id, 0) == extension_detach_epoch
                    ):
                        await self._discard_failed_attachment_safely(
                            tab_id,
                            suppress_interrupts=cleanup_suppress_interrupts,
                        )
                return target_id, is_new
            target_id = self._register_tab(tab, opener_id)
            self._attached_tabs.add(tab_id)
        return target_id, is_new

    async def _discard_failed_attachment_safely(
        self,
        tab_id: int,
        *,
        suppress_interrupts: bool,
    ) -> None:
        try:
            await asyncio.shield(self._discard_failed_attachment(tab_id))
        except Exception:
            pass
        except BaseException:
            if suppress_interrupts:
                pass
            else:
                raise

    async def _fetch_main_frame_id(self, tab_id: int, generation: int) -> str | None:
        # Playwright resolves the main frame's session by targetId, so the exposed
        # page targetId must equal Chrome's real main-frame id for this tab.
        tree = await self._send_debugger_command(
            {"tabId": tab_id, "method": "Page.getFrameTree", "params": {}},
            generation=generation,
        )
        frame = tree.get("result", {}).get("frameTree", {}).get("frame", {})
        frame_id = frame.get("id") if isinstance(frame, dict) else None
        return frame_id if isinstance(frame_id, str) and frame_id else None

    async def _discard_failed_attachment(self, tab_id: int) -> None:
        try:
            await self._relay.request("debugger.detach", {"tabId": tab_id}, timeout=2.0)
        except BrowserExtensionError:
            pass
        self._forget_tab(tab_id)

    def _register_tab(self, tab: dict, opener_id: str | None = None, target_id_override: str | None = None) -> str:
        tab_id = tab["tabId"]
        raw_url = tab.get("url")
        url = raw_url if isinstance(raw_url, str) else "about:blank"
        raw_title = tab.get("title")
        title = raw_title if isinstance(raw_title, str) else ""
        try:
            target_id = self._registry.target_id_for_tab(tab_id)
            if target_id_override is not None and target_id != target_id_override:
                target_id = self._registry.register_tab(tab_id, url, title, target_id_override)
            else:
                self._registry.update_tab(tab_id, url, title)
        except KeyError:
            target_id = self._registry.register_tab(tab_id, url, title, target_id_override)
        if opener_id is not None:
            self._opener_ids[tab_id] = opener_id
        return target_id

    def _register_scoped_tabs(self) -> None:
        for tab in self._relay.scoped_tabs:
            if isinstance(tab, dict) and type(tab.get("tabId")) is int:
                tab_id = tab["tabId"]
                if self._active_scope_generation(tab_id) is not None and tab_id not in self._unexposed_attached_tabs:
                    self._register_tab(tab)

    def _target_info(self, tab_id: int) -> dict:
        target_info = self._registry.target_info_for_tab(tab_id)
        opener_id = self._opener_ids.get(tab_id)
        if opener_id is not None:
            target_info["openerId"] = opener_id
        return target_info

    def _page_target_infos(self) -> list[dict]:
        return [
            self._target_info(self._registry.tab_for_target(info["targetId"]))
            for info in self._registry.list_page_targets()
            if self._registry.tab_for_target(info["targetId"]) not in self._unexposed_attached_tabs
        ]

    async def _emit_attached(self, tab_id: int, target_id: str, generation: int) -> None:
        if not self._scope_is_current(tab_id, generation) or tab_id in self._unexposed_attached_tabs:
            return
        ws = self._client_ws
        pending = self._pending_tab_reconnects.get(tab_id)
        await self._emit(
            "Target.attachedToTarget",
            {
                "sessionId": self._registry.root_session_id(tab_id),
                "targetInfo": self._target_info(tab_id),
                "waitingForDebugger": False,
            },
            scope_guard=(tab_id, generation),
        )
        if (
            ws is not None
            and ws is self._client_ws
            and not ws.closed
            and self._scope_is_current(tab_id, generation)
            and tab_id not in self._unexposed_attached_tabs
        ):
            self._finish_tab_reconnect(pending, "done", target_id)

    def _update_main_frame(self, tab_id: int, params: dict) -> None:
        frame = params.get("frame")
        if not isinstance(frame, dict) or frame.get("parentId") is not None:
            return
        url = frame.get("url")
        if not isinstance(url, str):
            return
        try:
            current = self._target_info(tab_id)
        except KeyError:
            return
        raw_title = frame.get("title")
        title = raw_title if isinstance(raw_title, str) else str(current["title"])
        self._registry.update_tab(tab_id, url, title)

    def _take_navigation_events(self, tab_id: int) -> tuple[list[dict], int]:
        events = self._navigation_events.pop(tab_id, [])
        event_generation = self._navigation_event_generations.pop(tab_id, self._connection_generation)
        self._navigation_overflowed.discard(tab_id)
        return events, event_generation

    def _discard_navigation_events(self, tab_id: int) -> None:
        self._navigation_events.pop(tab_id, None)
        self._navigation_event_generations.pop(tab_id, None)
        self._navigation_overflowed.discard(tab_id)

    async def _detach_all_tabs(self) -> None:
        tab_ids = {self._registry.tab_for_target(info["targetId"]) for info in self._registry.list_page_targets()}
        tab_ids.update(self._attached_tabs)
        tab_ids.update(tab["tabId"] for tab in self._relay.scoped_tabs if type(tab.get("tabId")) is int)
        for tab_id in sorted(tab_ids):
            try:
                await self._relay.release_tab(tab_id)
            except Exception as exc:
                LOG.debug("browser_extension_tab_release_failed", method="lease.release", error_type=type(exc).__name__)

    async def _shutdown_client(self, ws: web.WebSocketResponse) -> None:
        await self._detach_all_tabs()
        async with self._client_guard:
            if self._client_ws is ws:
                self._client_ws = None
            self._closing_client_websockets.discard(ws)
        self._reset_connection_state()
        await ws.close()

    def _forget_tab(self, tab_id: int) -> None:
        self._tab_states.pop(tab_id, None)
        self._attached_tabs.discard(tab_id)
        self._unexposed_attached_tabs.discard(tab_id)
        self._opener_ids.pop(tab_id, None)
        self._registry.remove_tab(tab_id)

    def _begin_tab_scope(self, tab_id: int) -> int:
        generation = self._scope_generations.get(tab_id, 0) + 1
        self._scope_generations[tab_id] = generation
        self._scope_tombstones.discard(tab_id)
        return generation

    def _resume_tab_scope(self, tab_id: int) -> int:
        # A tab's announcement and its Target.createTarget both name the same tab, so whichever
        # arrives second must reuse the live scope rather than revoke the attach already in flight.
        generation = self._active_scope_generation(tab_id)
        return self._begin_tab_scope(tab_id) if generation is None else generation

    def _revoke_tab_scope(self, tab_id: int) -> int:
        generation = self._scope_generations.get(tab_id, 0) + 1
        self._scope_generations[tab_id] = generation
        self._scope_tombstones.add(tab_id)
        return generation

    def _active_scope_generation(self, tab_id: int) -> int | None:
        if tab_id in self._scope_tombstones:
            return None
        generation = self._scope_generations.get(tab_id)
        if generation is None:
            generation = self._begin_tab_scope(tab_id)
        return generation

    def _scope_is_current(self, tab_id: int, generation: int | None) -> bool:
        if tab_id in self._scope_tombstones:
            return False
        # Disconnect cleanup has no generation, so a new announcement of the same tab does not end it.
        return generation is None or self._scope_generations.get(tab_id) == generation

    def target_attachment_snapshot(self, target_id: str) -> bool:
        try:
            tab_id = self._registry.tab_for_target(target_id)
            generation = self._scope_generations[tab_id]
            return (
                self._relay.connected
                and tab_id in self._attached_tabs
                and tab_id not in self._unexposed_attached_tabs
                and self._scope_is_current(tab_id, generation)
                and self._registry.target_id_for_tab(tab_id) == target_id
            )
        except KeyError:
            return False

    def scoped_tab_id_for_target(self, target_id: str) -> int | None:
        """Resolve a live page binding without granting or restoring tab access."""
        try:
            tab_id = self._registry.tab_for_target(target_id)
            generation = self._scope_generations[tab_id]
            if (
                self._relay.connected
                and self._scope_is_current(tab_id, generation)
                and self._registry.target_id_for_tab(tab_id) == target_id
            ):
                return tab_id
        except KeyError:
            pass
        return None

    def _reset_connection_state(self) -> None:
        self._connection_generation += 1
        current_task = asyncio.current_task()
        for task in self._background_tasks:
            if task is not current_task:
                task.cancel()
        self._auto_attach = False
        self._discover_targets = False
        self._pending_tab_reconnects.clear()
        self._attached_tabs.clear()
        self._unexposed_attached_tabs.clear()
        self._tab_states.clear()
        self._last_debugger_method.clear()
        self._cancelled_mouse_presses.clear()
        self._attach_locks.clear()
        self._opener_ids.clear()
        self._scope_generations.clear()
        self._scope_tombstones.clear()
        self._closing_client_websockets.clear()
        self._pending_child_sessions.clear()
        self._pending_child_events.clear()
        self._navigation_locks.clear()
        self._navigation_in_flight.clear()
        self._navigation_overflowed.clear()
        self._navigation_events.clear()
        self._navigation_event_generations.clear()
        self._registry.clear()

    def _spawn(self, coroutine: Coroutine[object, object, None], *, event: str, tab_id: int | None = None) -> None:
        task = asyncio.create_task(coroutine)
        self._background_tasks.add(task)
        task.add_done_callback(partial(self._background_task_done, event=event, tab_id=tab_id))

    def _spawn_client_task(self, ws: web.WebSocketResponse, coroutine: Coroutine[object, object, None]) -> None:
        task = asyncio.create_task(coroutine)
        self._client_tasks.setdefault(ws, set()).add(task)
        task.add_done_callback(partial(self._client_task_done, ws))

    async def _cancel_client_tasks(self, ws: web.WebSocketResponse) -> None:
        tasks = list(self._client_tasks.pop(ws, set()))
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _client_task_done(self, ws: web.WebSocketResponse, task: asyncio.Task[None]) -> None:
        tasks = self._client_tasks.get(ws)
        if tasks is not None:
            tasks.discard(task)
            if not tasks:
                self._client_tasks.pop(ws, None)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            LOG.debug("browser_extension_client_task_failed", error_type=type(error).__name__)

    def _background_task_done(self, task: asyncio.Task[None], *, event: str, tab_id: int | None = None) -> None:
        self._background_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            if isinstance(error, (ExtensionRequestError, BrowserExtensionBrokerError)):
                error_code = error.code
                error_message = error.message
            else:
                error_code = None
                error_message = str(error)
            LOG.debug(
                "browser_extension_event_task_failed",
                error_type=type(error).__name__,
                error_code=error_code,
                error_message=_sanitize_background_error_message(error_message),
                source_event=event,
                tab_id=tab_id,
            )

    async def _reply(
        self,
        ws: web.WebSocketResponse,
        request_id: object,
        result: dict,
        session_id: str | None = None,
    ) -> None:
        payload = {"id": request_id, "result": result}
        if session_id is not None:
            payload["sessionId"] = session_id
        await self._send(ws, payload)

    async def _send_error(
        self,
        ws: web.WebSocketResponse,
        request_id: object,
        code: int,
        message: str,
        session_id: str | None = None,
    ) -> None:
        payload = {"id": request_id, "error": {"code": code, "message": message}}
        if session_id is not None:
            payload["sessionId"] = session_id
        await self._send(ws, payload)

    async def _emit_to_sessions(self, method: str, params: dict, session_ids: list[str]) -> None:
        for session_id in session_ids:
            await self._emit(method, params, session_id)

    async def _emit(
        self,
        method: str,
        params: dict,
        session_id: str | None = None,
        scope_guard: tuple[int, int] | None = None,
    ) -> None:
        ws = self._client_ws
        if ws is None or ws.closed:
            return
        payload = {"method": method, "params": params}
        if session_id is not None:
            payload["sessionId"] = session_id
        await self._send(ws, payload, scope_guard)

    async def _send(
        self,
        ws: web.WebSocketResponse,
        payload: dict,
        scope_guard: tuple[int, int] | None = None,
    ) -> None:
        async with self._send_lock:
            # Discovery and attachment events can wait behind another send while a
            # probe marks their already-registered tab unexposed. Recheck at delivery.
            if payload.get("method") in {"Target.targetCreated", "Target.targetInfoChanged", "Target.attachedToTarget"}:
                target_id = payload.get("params", {}).get("targetInfo", {}).get("targetId")
                try:
                    tab_id = self._registry.tab_for_target(target_id)
                except KeyError:
                    # Browser targets and not-yet-registered child targets have no tab record.
                    tab_id = None
                if tab_id in self._unexposed_attached_tabs:
                    return
            if scope_guard is not None and not self._scope_is_current(*scope_guard):
                return
            if not ws.closed:
                await ws.send_json(payload)

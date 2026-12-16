"""
CDP input channel for interactive browser control via Chrome DevTools Protocol.
"""

import asyncio
import base64
import binascii
import collections
import contextlib
import dataclasses
import hashlib
import json
import random
import time
import typing as t
import uuid
from pathlib import PurePath
from urllib.parse import urlsplit

import structlog
from anyio import CancelScope
from fastapi import WebSocket, WebSocketDisconnect
from opentelemetry import metrics
from playwright.async_api import CDPSession, Frame, Page
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK

from skyvern.exceptions import BlockedNavigationDestination, InvalidUrl, UnresolvableNavigationHost
from skyvern.forge import app
from skyvern.forge.sdk.routes.routers import base_router, legacy_base_router
from skyvern.forge.sdk.routes.streaming.auth import auth, credentials_from_websocket, require_client_id
from skyvern.forge.sdk.routes.streaming.payload_limits import MAX_CLIPBOARD_PASTE_BYTES
from skyvern.forge.sdk.routes.streaming.screencast import (
    _resolve_working_page,
    release_browser_state,
    wait_for_browser_state,
)
from skyvern.forge.sdk.schemas.persistent_browser_sessions import is_final_status
from skyvern.forge.sdk.services.request_principal import RequestPrincipal, get_request_principal
from skyvern.forge.sdk.services.stream_embed_token import EmbedPolicy, is_browsing_host_allowed
from skyvern.forge.sdk.streaming.registries import (
    ChannelKey,
    add_cdp_input_channel,
    del_cdp_input_channel,
    stream_ref_dec,
    try_stream_ref_inc,
)
from skyvern.forge.sdk.streaming.user_control import mark_user_control, release_user_control
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunStatus
from skyvern.utils.contained_effects import contained_effect
from skyvern.utils.url_validators import prepend_scheme_and_validate_url
from skyvern.webeye.browser_errors import is_context_lost_message, is_target_closed_message
from skyvern.webeye.browser_state import BrowserState
from skyvern.webeye.navigation import revalidate_redirect_chain, validate_navigation_destination

LOG = structlog.get_logger()

STREAM_AUTHORIZATION_RECHECK_SECONDS = 5.0
_INPUT_KIND_LABELS = frozenset(
    {
        "mouseEvent",
        "keyEvent",
        "wheelEvent",
        "fileUpload",
        "navigateEvent",
        "goBackEvent",
        "goForwardEvent",
        "reloadEvent",
        "insertText",
    }
)
_LATENCY_BUCKETS_SECONDS = [0.001, 0.002, 0.005, 0.01, 0.02, 0.03, 0.045, 0.06, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0]
_meter = metrics.get_meter("skyvern.live_view")
_input_wait_seconds = _meter.create_histogram(
    "skyvern.live_view.input_wait_seconds",
    unit="s",
    description="Input event: receive_text returned -> dispatch started, including active-page resolution",
    explicit_bucket_boundaries_advisory=_LATENCY_BUCKETS_SECONDS,
)
_input_dispatch_seconds = _meter.create_histogram(
    "skyvern.live_view.input_dispatch_seconds",
    unit="s",
    description="Input event: dispatch handling after an active CDP session is acquired",
    explicit_bucket_boundaries_advisory=_LATENCY_BUCKETS_SECONDS,
)

_VALID_MOUSE_TYPES = {"mousePressed", "mouseReleased", "mouseMoved"}
_VALID_MOUSE_BUTTONS = {"left", "middle", "right", "none"}
_VALID_KEY_TYPES = {"keyDown", "keyUp", "rawKeyDown"}
_MAX_COORD = 10000
_MAX_DELTA = 10000
_MAX_KEY_LEN = 32
_MAX_CODE_LEN = 32
_MODIFIER_MASK = 0xF
# Left, right and middle, as Input.dispatchMouseEvent numbers them.
_MOUSE_BUTTONS_MASK = 0b111
_MAX_VK_CODE = 0xFE
# Matches the length Skyvern's own InvalidUrl exception documents as its supported max.
_MAX_URL_LEN = 2083
ACTIVE_PAGE_INPUT_REFRESH_INTERVAL = 0.5
_NAVIGATION_RESET_TIMEOUT_MS = 5_000
# Also ends the wait for a history move whose load never ends.
_HISTORY_LOAD_WAIT_SECONDS = 30.0
# A history move that sets no frame of the session loading moved a frame of another process, or nothing.
_HISTORY_NO_LOAD_SECONDS = 2.0
_HISTORY_SESSION_CHECK_SECONDS = 1.0
# The client shows a loading sign from each navigation it sends until this or a navigate-error.
_NAVIGATE_DONE = {"kind": "navigate-done"}
_TARGET_CLOSED_ERROR_TYPES = frozenset({"TargetClosedError", "CdpTargetClosedError"})
_PIPELINED_INPUT_KINDS = frozenset({"mouseEvent", "wheelEvent", "keyEvent", "insertText"})
_MAX_IN_FLIGHT_INPUT_DISPATCHES = 32
_MAX_FILE_UPLOAD_BYTES = 30 * 1024 * 1024
_MAX_CONSOLE_EXPRESSION_CHARS = 100_000
_MAX_CONSOLE_REQUEST_ID_CHARS = 64
_MAX_CONSOLE_RESULT_CHARS = 64_000
_CONSOLE_EVALUATE_TIMEOUT_MS = 30_000
_CONSOLE_OBJECT_GROUP = "skyvern-console"
_COPY_SELECTION_TIMEOUT_SECONDS = 5.0
_CONSOLE_RATE_LIMIT_WINDOW_SECONDS = 10.0
_CONSOLE_RATE_LIMIT_MAX_REQUESTS = 20
_SELECT_POPUP_OBJECT_GROUP = "skyvern-select-popup"
_SELECT_CALL_TIMEOUT_SECONDS = 5.0
_SELECT_OPEN_POLLS = 8
_SELECT_OPEN_POLL_SECONDS = 0.05
_MAX_SELECT_POPUP_OPTIONS = 2000
_MAX_SELECT_OPTION_LABEL_CHARS = 200
_SYSTEM_INFO_TIMEOUT_SECONDS = 2.0

# Chrome draws an open <select>'s option list in a separate popup widget that Page.startScreencast
# never captures. The press still opens Chrome's own list; the live view mirrors it, and the pick is
# sent to that list as trusted arrow keys plus Enter, so the page and the demonstration recorder see a
# real selection. Same-origin frames and open shadow roots are searched; anything else stays as before.
_FIND_SELECT_AT_POINT_JS = """(x, y, maxOptions) => {
  let root = document;
  let el = null;
  for (let depth = 0; depth < 16; depth++) {
    el = root.elementFromPoint(x, y);
    if (!el) return null;
    if (el.shadowRoot && el.shadowRoot !== root) {
      root = el.shadowRoot;
      continue;
    }
    if (el.tagName === "IFRAME" || el.tagName === "FRAME") {
      let doc = null;
      try { doc = el.contentDocument; } catch (e) {}
      if (!doc) return null;
      const rect = el.getBoundingClientRect();
      const style = getComputedStyle(el);
      x -= rect.left + el.clientLeft + parseFloat(style.paddingLeft);
      y -= rect.top + el.clientTop + parseFloat(style.paddingTop);
      root = doc;
      continue;
    }
    break;
  }
  if (!el || el.tagName !== "SELECT" || el.multiple || el.size > 1 || el.matches(":disabled")) return null;
  if (el.options.length === 0 || el.options.length > maxOptions) return null;
  return el;
}"""

_SELECT_IS_OPEN_JS = """function () {
  try { return this.matches(":open"); } catch (e) { return this.getRootNode().activeElement === this; }
}"""

# Chrome's list leaves out options whose computed display is none, on the option or its optgroup (hidden maps to it).
_SELECT_OPTION_SHOWN_JS = """(option) => {
  if (getComputedStyle(option).display === "none") return false;
  const parent = option.parentElement;
  return !(parent && parent.tagName === "OPTGROUP" && getComputedStyle(parent).display === "none");
}"""

_DESCRIBE_OPEN_SELECT_JS = (
    """function (maxLabel) {
  const isOpen = """
    + _SELECT_IS_OPEN_JS
    + """;
  const isShown = """
    + _SELECT_OPTION_SHOWN_JS
    + """;
  if (!isOpen.call(this)) return null;
  const rect = this.getBoundingClientRect();
  let x = rect.left;
  let y = rect.top;
  for (let win = this.ownerDocument.defaultView; win && win.frameElement; win = win.parent) {
    const frame = win.frameElement;
    const frameRect = frame.getBoundingClientRect();
    const style = win.parent.getComputedStyle(frame);
    x += frameRect.left + frame.clientLeft + parseFloat(style.paddingLeft);
    y += frameRect.top + frame.clientTop + parseFloat(style.paddingTop);
  }
  const options = [];
  Array.from(this.options).forEach((option, index) => {
    if (!isShown(option)) return;
    const parent = option.parentElement;
    options.push({
      index,
      label: option.label.slice(0, maxLabel),
      disabled: option.matches(":disabled"),
      group: parent && parent.tagName === "OPTGROUP" ? parent.label.slice(0, maxLabel) : null,
    });
  });
  return {
    selectedIndex: this.selectedIndex,
    rect: { x, y, width: rect.width, height: rect.height },
    options,
  };
}"""
)

# Chrome's open list moves between enabled, visible options and starts on the selected one; from a
# disabled or missing selection the first arrow lands on the nearest option in that direction.
_SELECT_ARROW_STEPS_JS = (
    """function (index) {
  const isOpen = """
    + _SELECT_IS_OPEN_JS
    + """;
  const isShown = """
    + _SELECT_OPTION_SHOWN_JS
    + """;
  if (!isOpen.call(this)) return null;
  const navigable = [];
  Array.from(this.options).forEach((option, i) => {
    if (isShown(option) && !option.matches(":disabled")) navigable.push(i);
  });
  const to = navigable.indexOf(index);
  if (to < 0) return null;
  const from = navigable.indexOf(this.selectedIndex);
  if (from >= 0) return to - from;
  const before = navigable.filter((i) => i < this.selectedIndex).length;
  return to >= before ? to - before + 1 : to - before;
}"""
)


def _input_kind_label(kind: object) -> str:
    return kind if isinstance(kind, str) and kind in _INPUT_KIND_LABELS else "other"


@dataclasses.dataclass
class CdpInputChannel:
    client_id: str
    organization_id: str
    websocket: WebSocket
    run_or_session_id: str
    interactor: t.Literal["agent", "user"] = "agent"
    console_enabled: bool = False
    console_authorization: t.Callable[[], t.Awaitable[bool]] | None = None
    principal: RequestPrincipal | None = None
    console_busy: bool = False
    console_request_timestamps: collections.deque[float] = dataclasses.field(default_factory=collections.deque)
    channel_key: ChannelKey = dataclasses.field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.channel_key = (self.organization_id, self.run_or_session_id, self.client_id)
        add_cdp_input_channel(self)

    async def close(self) -> None:
        del_cdp_input_channel(self.channel_key)


class ActivePageCdpInputSession:
    def __init__(
        self,
        browser_state: BrowserState,
        entity_id: str,
        entity_type: str,
        workflow_run_id: str | None = None,
        organization_id: str | None = None,
        refresh_interval: float = ACTIVE_PAGE_INPUT_REFRESH_INTERVAL,
    ) -> None:
        self.browser_state = browser_state
        self.entity_id = entity_id
        self.entity_type = entity_type
        self.workflow_run_id = workflow_run_id
        self.organization_id = organization_id
        self.log_id_key = f"{entity_type}_id"
        self.log_id_value = entity_id
        self.refresh_interval = refresh_interval
        self.cdp_session: CDPSession | None = None
        self.page: object | None = None
        self.next_refresh_at = 0.0
        self.page_resolution_failed = False
        self.runs_on_macos: bool | None = None

    async def browser_runs_on_macos(self, cdp_session: CDPSession) -> bool:
        if self.runs_on_macos is not None:
            return self.runs_on_macos
        hardware_is_mac = await _hardware_is_mac(self.page)
        if hardware_is_mac is not None:
            self.runs_on_macos = hardware_is_mac
            LOG.info("CDP input: select gate decided by hardware report", runs_on_macos=hardware_is_mac)
            return hardware_is_mac
        user_agent_is_mac = await _user_agent_is_mac(cdp_session)
        LOG.info("CDP input: select gate decided by user agent", runs_on_macos=user_agent_is_mac)
        return user_agent_is_mac

    async def get_session(self, *, force_refresh: bool = False) -> CDPSession | None:
        now = time.monotonic()
        if not force_refresh and now < self.next_refresh_at:
            return None if self.page_resolution_failed else self.cdp_session

        page = await _resolve_working_page(
            self.browser_state,
            self.entity_id,
            self.entity_type,
            self.workflow_run_id,
            self.organization_id,
            fall_back_to_captured=self.cdp_session is None,
        )
        if page is None:
            self.next_refresh_at = now + self.refresh_interval
            if self.cdp_session is not None:
                # _resolve_working_page returns None on a transient failure precisely so the caller
                # keeps the live page; dropping the bound session here strands user input instead.
                return self.cdp_session
            self.page_resolution_failed = True
            return None

        self.page_resolution_failed = False
        self.next_refresh_at = now + self.refresh_interval
        if self.cdp_session is not None and page is self.page:
            return self.cdp_session

        await self.close()
        session = await page.context.new_cdp_session(page)  # type: ignore[attr-defined]
        self.cdp_session = session
        self.page = page
        LOG.info(
            "CDP input rebound to active page",
            **{self.log_id_key: self.log_id_value},
            url=getattr(page, "url", ""),
        )
        return session

    async def close(self) -> None:
        if self.cdp_session is None:
            self.page = None
            return
        session = self.cdp_session
        self.cdp_session = None
        self.page = None
        try:
            await session.detach()
        except Exception:
            pass


async def _close_input_session_and_release_browser_state(
    input_session: ActivePageCdpInputSession | None,
    browser_state: BrowserState | None,
    entity_type: str,
    entity_id: str,
) -> None:
    """Detach the child CDP session before closing its adopted browser driver.

    The observer and input sessions share the proxy's upstream connection. Releasing the
    observer first closes Playwright while leaving the input session's target attachment
    behind on that shared connection, so a reconnect can receive a live but stalled stream.
    The ``finally`` keeps browser-state ownership release cancellation-safe.
    """
    try:
        if input_session is not None:
            await input_session.close()
    finally:
        await release_browser_state(browser_state, entity_type, entity_id)


def _validated_modifiers(msg: dict) -> int:
    modifiers = msg.get("modifiers", 0)
    if not isinstance(modifiers, int):
        return 0
    return modifiers & _MODIFIER_MASK


def _validated_coords(msg: dict) -> tuple[int, int] | None:
    x = msg.get("x")
    y = msg.get("y")
    if not isinstance(x, (int, float)) or not isinstance(y, (int, float)):
        return None
    return (
        max(0, min(int(x), _MAX_COORD)),
        max(0, min(int(y), _MAX_COORD)),
    )


def _validate_mouse_event(msg: dict) -> dict | None:
    event_type = msg.get("eventType")
    if event_type not in _VALID_MOUSE_TYPES:
        return None

    coords = _validated_coords(msg)
    if coords is None:
        return None
    x, y = coords

    button = msg.get("button", "none")
    if button not in _VALID_MOUSE_BUTTONS:
        button = "none"

    click_count = msg.get("clickCount", 0)
    if not isinstance(click_count, int):
        click_count = 0
    click_count = max(0, min(click_count, 3))

    # Chrome drags (a scrollbar thumb, a slider, a text selection) only on a move that carries the held buttons.
    buttons = msg.get("buttons", 0)
    if not isinstance(buttons, int) or isinstance(buttons, bool):
        buttons = 0

    return {
        "type": event_type,
        "x": x,
        "y": y,
        "button": button,
        "buttons": buttons & _MOUSE_BUTTONS_MASK,
        "clickCount": click_count,
        "modifiers": _validated_modifiers(msg),
    }


def _validate_key_event(msg: dict) -> dict | None:
    event_type = msg.get("eventType")
    if event_type not in _VALID_KEY_TYPES:
        return None

    key = msg.get("key", "")
    if not isinstance(key, str) or len(key) > _MAX_KEY_LEN:
        return None

    code = msg.get("code", "")
    if not isinstance(code, str) or len(code) > _MAX_CODE_LEN:
        return None

    result: dict[str, t.Any] = {
        "type": event_type,
        "key": key,
        "code": code,
        "modifiers": _validated_modifiers(msg),
    }

    # Only include text for printable single characters on keyDown
    text = msg.get("text", "")
    if isinstance(text, str) and len(text) == 1 and text.isprintable() and event_type == "keyDown":
        result["text"] = text

    # Forward `windowsVirtualKeyCode` so CDP can resolve non-printable keys
    # (Backspace, Enter, Arrow*, etc.) to actual editing actions.
    vk = msg.get("windowsVirtualKeyCode")
    if isinstance(vk, int) and 0 <= vk <= _MAX_VK_CODE:
        result["windowsVirtualKeyCode"] = vk

    return result


def _validate_wheel_event(msg: dict) -> dict | None:
    coords = _validated_coords(msg)
    if coords is None:
        return None
    x, y = coords

    delta_x = msg.get("deltaX", 0)
    delta_y = msg.get("deltaY", 0)
    if not isinstance(delta_x, (int, float)):
        delta_x = 0
    if not isinstance(delta_y, (int, float)):
        delta_y = 0
    delta_x = max(-_MAX_DELTA, min(int(delta_x), _MAX_DELTA))
    delta_y = max(-_MAX_DELTA, min(int(delta_y), _MAX_DELTA))

    return {
        "type": "mouseWheel",
        "x": x,
        "y": y,
        "deltaX": delta_x,
        "deltaY": delta_y,
        "modifiers": _validated_modifiers(msg),
    }


def _validate_insert_text(msg: dict) -> dict | None:
    text = msg.get("text")
    if not isinstance(text, str) or not text:
        return None
    try:
        size = len(text.encode("utf-8"))
    except UnicodeEncodeError:
        # A lone surrogate (half of a split emoji) survives json.loads but not UTF-8.
        return None
    return {"text": text} if size <= MAX_CLIPBOARD_PASTE_BYTES else None


async def _hardware_is_mac(page: object | None) -> bool | None:
    # A user agent can claim macOS on a Linux host, so the browser's own hardware report decides when it can.
    browser = page.context.browser if page is not None else None  # type: ignore[attr-defined]
    if browser is None:
        return None
    try:
        browser_session = await browser.new_browser_cdp_session()
        try:
            info = await asyncio.wait_for(browser_session.send("SystemInfo.getInfo"), _SYSTEM_INFO_TIMEOUT_SECONDS)
        finally:
            with contextlib.suppress(Exception):
                await browser_session.detach()
    except Exception:
        LOG.debug("CDP input: browser system info unavailable", exc_info=True)
        return None
    # Chrome trims the model id at its first digit, so an iMac reports "iMac" and a macOS VM "VirtualMac".
    return "Mac" in str(info.get("modelName") or "")


async def _user_agent_is_mac(cdp_session: CDPSession) -> bool:
    try:
        user_agent = (await cdp_session.send("Browser.getVersion")).get("userAgent", "")
    except Exception:
        user_agent = ""
    return "Macintosh" in user_agent


async def _find_open_select(
    cdp_session: CDPSession,
    x: int,
    y: int,
    runs_on_macos: t.Callable[[CDPSession], t.Awaitable[bool]],
    log_context: dict[str, str],
) -> tuple[dict, str] | None:
    found = await cdp_session.send(
        "Runtime.evaluate",
        {
            "expression": f"({_FIND_SELECT_AT_POINT_JS})({x}, {y}, {_MAX_SELECT_POPUP_OPTIONS})",
            "objectGroup": _SELECT_POPUP_OBJECT_GROUP,
        },
    )
    object_id = found.get("result", {}).get("objectId")
    if not object_id:
        return None
    # macOS draws the list as a native menu that CDP keys cannot reach, so a mirrored pick could not be committed.
    if await runs_on_macos(cdp_session):
        await cdp_session.send("Runtime.releaseObjectGroup", {"objectGroup": _SELECT_POPUP_OBJECT_GROUP})
        return None
    # The press is dispatched just before this runs, so Chrome may not have opened the list yet.
    for _ in range(_SELECT_OPEN_POLLS):
        described = await cdp_session.send(
            "Runtime.callFunctionOn",
            {
                "functionDeclaration": _DESCRIBE_OPEN_SELECT_JS,
                "objectId": object_id,
                "arguments": [{"value": _MAX_SELECT_OPTION_LABEL_CHARS}],
                "returnByValue": True,
            },
        )
        popup = described.get("result", {}).get("value")
        if isinstance(popup, dict):
            return {"kind": "selectPopup", **popup}, object_id
        await asyncio.sleep(_SELECT_OPEN_POLL_SECONDS)
    LOG.info("CDP input: select list not mirrored", **log_context, reason="list_not_open")
    await cdp_session.send("Runtime.releaseObjectGroup", {"objectGroup": _SELECT_POPUP_OBJECT_GROUP})
    return None


async def _press_key(cdp_session: CDPSession, key: str, virtual_key_code: int) -> None:
    for event_type in ("rawKeyDown", "keyUp"):
        await cdp_session.send(
            "Input.dispatchKeyEvent",
            {"type": event_type, "key": key, "code": key, "windowsVirtualKeyCode": virtual_key_code},
        )


async def _call_on_select(cdp_session: CDPSession, object_id: str, declaration: str, *args: object) -> object:
    result = await asyncio.wait_for(
        cdp_session.send(
            "Runtime.callFunctionOn",
            {
                "functionDeclaration": declaration,
                "objectId": object_id,
                "arguments": [{"value": arg} for arg in args],
                "returnByValue": True,
            },
        ),
        _SELECT_CALL_TIMEOUT_SECONDS,
    )
    return result.get("result", {}).get("value")


async def _close_select_popup(
    cdp_session: CDPSession, object_id: str, index: object, log_id_key: str, log_id_value: str
) -> None:
    """Commits ``index`` in Chrome's open list as trusted keys, or dismisses the list when it is None."""
    try:
        if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < _MAX_SELECT_POPUP_OPTIONS:
            steps = await _call_on_select(cdp_session, object_id, _SELECT_ARROW_STEPS_JS, index)
            # The count comes from page JS, which the page can override, so it is bounded here.
            if isinstance(steps, int) and not isinstance(steps, bool) and abs(steps) < _MAX_SELECT_POPUP_OPTIONS:
                arrow = ("ArrowDown", 40) if steps > 0 else ("ArrowUp", 38)
                for _ in range(abs(steps)):
                    await _press_key(cdp_session, *arrow)
                await _press_key(cdp_session, "Enter", 13)
        elif await _call_on_select(
            cdp_session, object_id, f"function () {{ return ({_SELECT_IS_OPEN_JS}).call(this); }}"
        ):
            await _press_key(cdp_session, "Escape", 27)
        await cdp_session.send("Runtime.releaseObjectGroup", {"objectGroup": _SELECT_POPUP_OBJECT_GROUP})
    except Exception:
        LOG.warning("CDP input: failed to close select list", **{log_id_key: log_id_value}, exc_info=True)


async def _dispatch_copy_selection(
    cdp_session: CDPSession, log_id_key: str, log_id_value: str, websocket: WebSocket
) -> None:
    reply: dict[str, object] = {"kind": "copied-text", "failed": True}
    try:
        result = await asyncio.wait_for(
            cdp_session.send(
                "Runtime.evaluate",
                {"expression": "window.getSelection()?.toString() ?? ''", "returnByValue": True},
            ),
            timeout=_COPY_SELECTION_TIMEOUT_SECONDS,
        )
        text = result.get("result", {}).get("value")
        if isinstance(text, str):
            reply = {"kind": "copied-text", "text": text}
        else:
            LOG.warning(
                "CDP input: selection read returned no text",
                **{log_id_key: log_id_value},
                has_exception=bool(result.get("exceptionDetails")),
            )
    except Exception:
        LOG.warning("CDP input: failed to read selected text", **{log_id_key: log_id_value}, exc_info=True)
    with contextlib.suppress(Exception):
        await websocket.send_json(reply)


_DROPPED_EVENT_REPLIES = {
    "insertText": {"kind": "paste-failed"},
    "copySelection": {"kind": "copied-text", "failed": True},
    "navigateEvent": _NAVIGATE_DONE,
    "goBackEvent": _NAVIGATE_DONE,
    "goForwardEvent": _NAVIGATE_DONE,
    "reloadEvent": _NAVIGATE_DONE,
}


async def _reply_event_dropped(websocket: WebSocket, kind: object) -> None:
    # The client already showed the paste as sent, or is waiting on the copy or on the end of a navigation.
    reply = _DROPPED_EVENT_REPLIES.get(kind) if isinstance(kind, str) else None
    if reply is not None:
        with contextlib.suppress(Exception):
            await websocket.send_json(reply)


async def _close_ws_safely(websocket: WebSocket, code: int, reason: str = "") -> None:
    try:
        await websocket.close(code=code, reason=reason)
    except Exception:
        pass


async def _stream_reauthorization_applies(principal: RequestPrincipal | None, organization_id: str) -> bool:
    return await app.AGENT_FUNCTION.browser_session_stream_enforcement_monitor_required(
        principal, organization_id
    ) or await app.AGENT_FUNCTION.browser_session_stream_reauthorization_required(principal, organization_id)


async def _reauthorize_stream_periodically(
    websocket: WebSocket,
    reauthorize: t.Callable[[], t.Awaitable[bool]],
    log_context: dict[str, str],
    should_reauthorize: t.Callable[[], t.Awaitable[bool]] | None = None,
    interval: float | None = None,
) -> None:
    grace = 3 * STREAM_AUTHORIZATION_RECHECK_SECONDS
    failure_started_at: float | None = None
    period = delay = STREAM_AUTHORIZATION_RECHECK_SECONDS
    if interval is not None:
        # The first check is staggered, so streams opened together are not all checked together.
        period, delay = interval, random.uniform(0, interval)
    while True:
        # Python 3.11 wait_for can swallow cancellation in a nested authorization lookup.
        if (task := asyncio.current_task()) is not None and task.cancelling():
            raise asyncio.CancelledError
        await asyncio.sleep(delay)
        delay = period
        if should_reauthorize is not None:
            try:
                required = await should_reauthorize()
            except PermissionError:
                await _close_ws_safely(websocket, 4403, "browser-session-access-denied")
                return
            except Exception:
                LOG.warning("CDP input: enforcement-state check failed; retrying", **log_context, exc_info=True)
                continue
            if not required:
                continue
            should_reauthorize = None
        attempt_started_at = time.monotonic()
        timeout = grace if failure_started_at is None else max(0.001, grace - (attempt_started_at - failure_started_at))
        try:
            # Avoid another wait_for that could swallow cancellation on Python 3.11.
            async with asyncio.timeout(timeout):
                authorized = await reauthorize()
        except asyncio.CancelledError:
            raise
        except PermissionError:
            await _close_ws_safely(websocket, 4403, "browser-session-access-denied")
            return
        except Exception:
            LOG.warning("CDP input: browser-session reauthorization failed", **log_context, exc_info=True)
            if failure_started_at is None:
                failure_started_at = attempt_started_at
            if time.monotonic() - failure_started_at >= grace:
                await _close_ws_safely(websocket, 4403, "browser-session-access-denied")
                return
            # Failed lookups are never retried more slowly than this, or a longer interval would outrun the grace.
            delay = min(period, STREAM_AUTHORIZATION_RECHECK_SECONDS)
            continue
        if not authorized:
            await _close_ws_safely(websocket, 4403, "browser-session-access-denied")
            return
        failure_started_at = None


_EVENT_DISPATCH_MAP: dict[str, tuple[t.Callable[[dict], dict | None], str]] = {
    "mouseEvent": (_validate_mouse_event, "Input.dispatchMouseEvent"),
    "keyEvent": (_validate_key_event, "Input.dispatchKeyEvent"),
    "wheelEvent": (_validate_wheel_event, "Input.dispatchMouseEvent"),
    "insertText": (_validate_insert_text, "Input.insertText"),
}


def _validate_cdp_dispatch(
    kind: str,
    msg: dict,
    log_id_key: str,
    log_id_value: str,
) -> tuple[str, dict] | None:
    entry = _EVENT_DISPATCH_MAP.get(kind)
    if entry is None:
        return None
    validator, cdp_method = entry
    validated = validator(msg)
    if validated is not None:
        return cdp_method, validated
    LOG.warning(
        "CDP input: validation failed",
        **{log_id_key: log_id_value},
        kind=kind,
        raw_event_type=msg.get("eventType"),
    )
    return None


async def _reset_page_after_navigation_failure(
    page: object,
    log_id_key: str,
    log_id_value: str,
) -> None:
    try:
        await page.goto("about:blank", timeout=_NAVIGATION_RESET_TIMEOUT_MS)  # type: ignore[attr-defined]
    except Exception:
        LOG.exception("CDP input: failed to reset page after navigation failure", **{log_id_key: log_id_value})
        raise


def _is_navigation_target_loss(error: BaseException) -> bool:
    return type(error).__name__ in _TARGET_CLOSED_ERROR_TYPES or is_target_closed_message(str(error))


async def _dispatch_navigate_event(
    page: object,
    msg: dict,
    log_id_key: str,
    log_id_value: str,
    websocket: WebSocket,
    allowed_browsing_hosts: list[str] | None = None,
) -> None:
    raw_url = msg.get("url")
    if not isinstance(raw_url, str) or not raw_url.strip() or len(raw_url) > _MAX_URL_LEN:
        LOG.warning("CDP input: navigate validation failed", **{log_id_key: log_id_value}, reason="malformed_url")
        await websocket.send_json({"kind": "navigate-error", "reason": "invalid_url"})
        return

    try:
        # Normalize (bare host -> https://, well-formedness) before validating or navigating so
        # the browser is never asked to load exactly what the user typed unvalidated.
        url = await asyncio.to_thread(prepend_scheme_and_validate_url, raw_url)
    except InvalidUrl:
        LOG.warning("CDP input: navigate validation failed", **{log_id_key: log_id_value}, reason="invalid_url")
        await websocket.send_json({"kind": "navigate-error", "reason": "invalid_url"})
        return

    # Python and Chromium can find different hosts in a URL with a backslash or userinfo, so refuse those.
    parts = urlsplit(url)
    if allowed_browsing_hosts and (
        "\\" in url or "@" in parts.netloc or not is_browsing_host_allowed(parts.hostname, allowed_browsing_hosts)
    ):
        LOG.info("CDP input: navigate refused by embed policy", **{log_id_key: log_id_value})
        await websocket.send_json({"kind": "navigate-error", "reason": "blocked"})
        return

    try:
        # Fail closed before any request reaches the remote browser -- the same choke point
        # every real page.goto in the codebase funnels through (see navigate_with_retry).
        await asyncio.to_thread(validate_navigation_destination, url)
    except UnresolvableNavigationHost as error:
        # The guard refuses a host it cannot resolve, but the target having no address record is
        # the target's state, not a policy refusal: report it as a failed navigation, and keep the
        # input channel open so the next URL the user types still reaches the browser.
        LOG.info("CDP input: navigate target has no address record", **{log_id_key: log_id_value}, host=error.host)
        await websocket.send_json({"kind": "navigate-error", "reason": "failed"})
        return
    except BlockedNavigationDestination as error:
        LOG.info("CDP input: navigate blocked", **{log_id_key: log_id_value}, reason=error.reason)
        await websocket.send_json({"kind": "navigate-error", "reason": "blocked"})
        return

    try:
        response = await page.goto(url)  # type: ignore[attr-defined]
    except Exception as error:
        if _is_navigation_target_loss(error):
            raise
        LOG.warning(
            "CDP input: navigation failed",
            **{log_id_key: log_id_value},
            error_type=type(error).__name__,
        )
        # A timeout does not cancel Chrome's in-flight navigation. Supersede it before preserving
        # input so a late redirect cannot commit after a one-time page.url validation.
        await _reset_page_after_navigation_failure(page, log_id_key, log_id_value)
        await websocket.send_json({"kind": "navigate-error", "reason": "failed"})
        return

    try:
        # page.goto follows redirects at the network layer, so a validated public entry point
        # can still land on an internal host -- re-check the followed chain (SKY-13112 pattern).
        await revalidate_redirect_chain(response, validate_navigation_destination)
    # The browser already fetched every hop here, so a hop our resolver cannot answer for is a
    # split-horizon view of a live host rather than a dead one: refused on the same terms.
    except (BlockedNavigationDestination, UnresolvableNavigationHost) as error:
        LOG.info(
            "CDP input: navigate blocked via redirect",
            **{log_id_key: log_id_value},
            reason=error.error_message,
        )
        await _reset_page_after_navigation_failure(page, log_id_key, log_id_value)
        await websocket.send_json({"kind": "navigate-error", "reason": "blocked"})
        return

    await websocket.send_json(_NAVIGATE_DONE)


_HISTORY_EVENT_OFFSETS = {"goBackEvent": -1, "goForwardEvent": 1, "reloadEvent": 0}


class _HistoryLoadWatch:
    """Tells when a back, forward or reload ends. Create it before the command so no page event is missed."""

    def __init__(self, cdp_session: CDPSession, main_frame_id: str | None) -> None:
        self._cdp_session = cdp_session
        self._main_frame_id = main_frame_id
        self._new_document = False
        self._main_frame_moves = False
        self._main_frame_loading = False
        self._inner_frames_loading: set[str] = set()
        self._inner_frame_loaded = False
        self._command_answered = False
        self.saw_a_frame_move = False
        self.ended: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._listeners = (
            ("Page.frameStartedNavigating", self._on_move_start),
            ("Page.frameStartedLoading", self._on_loading_start),
            ("Page.frameStoppedLoading", self._on_loading_stop),
            ("Page.frameNavigated", self._on_frame_navigated),
            ("Page.navigatedWithinDocument", self._on_same_document_move),
            ("Page.loadEventFired", self._on_load),
        )
        for event, listener in self._listeners:
            cdp_session.on(event, listener)

    def close(self) -> None:
        for event, listener in self._listeners:
            with contextlib.suppress(Exception):
                self._cdp_session.remove_listener(event, listener)

    def _end(self) -> None:
        if not self.ended.done():
            self.ended.set_result(None)

    def _is_main_frame(self, frame_id: object) -> bool:
        return self._main_frame_id is None or frame_id == self._main_frame_id

    def command_answered(self) -> None:
        # The browser names the frame that a move sets loading before it answers the command. Only from here can
        # an inner frame that is done mean that the move was inside that frame.
        self._command_answered = True
        self._end_if_only_inner_frames_moved()

    async def session_answers(self) -> bool:
        """False once the session is closed, as when the input moved to another tab: no page event comes then."""
        try:
            await asyncio.wait_for(
                self._cdp_session.send("Page.getNavigationHistory", {}), _HISTORY_SESSION_CHECK_SECONDS
            )
        except TimeoutError:
            return True
        except Exception:
            return False
        return True

    def _end_if_only_inner_frames_moved(self) -> None:
        if (
            self._command_answered
            and self._inner_frame_loaded
            and not self._inner_frames_loading
            and not self._main_frame_moves
        ):
            self._end()

    def _on_move_start(self, params: dict) -> None:
        frame_id = params.get("frameId")
        self.saw_a_frame_move = True
        if self._is_main_frame(frame_id):
            self._main_frame_moves = True
        elif isinstance(frame_id, str):
            self._inner_frames_loading.add(frame_id)

    def _on_loading_start(self, params: dict) -> None:
        self._on_move_start(params)
        if self._is_main_frame(params.get("frameId")):
            self._main_frame_loading = True

    def _on_loading_stop(self, params: dict) -> None:
        frame_id = params.get("frameId")
        if self._is_main_frame(frame_id):
            # A load that ends with no new document got no page, as with a download or an answer with no content.
            if self._main_frame_loading and not self._new_document:
                self._end()
        elif frame_id in self._inner_frames_loading:
            self._inner_frames_loading.discard(frame_id)
            self._inner_frame_loaded = True
            self._end_if_only_inner_frames_moved()

    def _on_frame_navigated(self, params: dict) -> None:
        frame = params.get("frame")
        if not isinstance(frame, dict) or frame.get("parentId"):
            return
        self.saw_a_frame_move = True
        self._main_frame_moves = True
        if params.get("type") == "BackForwardCacheRestore":
            # A page that comes back whole from the back/forward cache fires no load event.
            self._end()
        else:
            self._new_document = True

    def _on_same_document_move(self, params: dict) -> None:
        # An inner frame of the page being left can change its own address while the main document still loads.
        if self._main_frame_id is not None and params.get("frameId") != self._main_frame_id:
            return
        # A move between two entries of one document loads nothing. After a new document it is the page's own
        # history call, and the load event is still to come.
        if not self._new_document:
            self._end()

    def _on_load(self, params: dict) -> None:
        # Before the new document this can only be the load event of the page being left.
        if self._new_document:
            self._end()


async def _main_frame_id(cdp_session: CDPSession) -> str | None:
    frame_tree = await cdp_session.send("Page.getFrameTree", {})
    try:
        frame_id = frame_tree["frameTree"]["frame"]["id"]
    except (KeyError, TypeError):
        return None
    return frame_id if isinstance(frame_id, str) else None


async def _report_history_load_end(watch: _HistoryLoadWatch, websocket: WebSocket) -> None:
    loop = asyncio.get_running_loop()
    started_at = loop.time()
    try:
        while not watch.ended.done():
            waited = loop.time() - started_at
            if waited >= _HISTORY_LOAD_WAIT_SECONDS or (
                waited >= _HISTORY_NO_LOAD_SECONDS and not watch.saw_a_frame_move
            ):
                break
            await asyncio.wait({watch.ended}, timeout=_HISTORY_SESSION_CHECK_SECONDS)
            if not watch.ended.done() and not await watch.session_answers():
                break
    finally:
        watch.close()
    with contextlib.suppress(Exception):
        await websocket.send_json(_NAVIGATE_DONE)


async def _dispatch_history_event(
    cdp_session: CDPSession,
    kind: str,
    log_id_key: str,
    log_id_value: str,
    websocket: WebSocket,
) -> asyncio.Task[None] | None:
    """Returns the task that reports the end of the load; the caller keeps it until it is done."""
    history = await cdp_session.send("Page.getNavigationHistory", {})
    entries = history.get("entries") or [] if isinstance(history, dict) else []
    current_index = history.get("currentIndex") if isinstance(history, dict) else None
    if not isinstance(current_index, int):
        await websocket.send_json(_NAVIGATE_DONE)
        return None

    target_index = current_index + _HISTORY_EVENT_OFFSETS[kind]
    if not 0 <= target_index < len(entries):
        # Nothing in that direction. A real browser greys the button out rather than erroring,
        # and the frontend mirrors that from canGoBack/canGoForward.
        await websocket.send_json(_NAVIGATE_DONE)
        return None

    entry = entries[target_index]
    url = entry.get("url")
    entry_id = entry.get("id")
    if not isinstance(url, str) or not isinstance(entry_id, int):
        await websocket.send_json(_NAVIGATE_DONE)
        return None

    try:
        # A destination blocked mid-redirect leaves its entry in the back stack -- the navigate
        # guard resets the page, not the history -- so replaying an entry unvalidated would
        # reopen exactly the SSRF that _dispatch_navigate_event closes.
        await asyncio.to_thread(validate_navigation_destination, url)
    # An entry whose host no longer has an address record is a dead target, not a policy refusal,
    # and neither one may close the channel: the user still has the rest of their history.
    except (BlockedNavigationDestination, UnresolvableNavigationHost) as error:
        dead_target = isinstance(error, UnresolvableNavigationHost)
        LOG.info(
            "CDP input: history navigation refused",
            **{log_id_key: log_id_value},
            kind=kind,
            reason=error.error_message,
        )
        await websocket.send_json({"kind": "navigate-error", "reason": "failed" if dead_target else "blocked"})
        return None

    watch = _HistoryLoadWatch(cdp_session, await _main_frame_id(cdp_session))
    try:
        # A CDP session gets page events only after it turns the Page domain on.
        await cdp_session.send("Page.enable", {})
        if kind == "reloadEvent":
            await cdp_session.send("Page.reload", {})
        else:
            await cdp_session.send("Page.navigateToHistoryEntry", {"entryId": entry_id})
    except BaseException:
        watch.close()
        raise
    watch.command_answered()
    # Off the receive loop: unlike a typed address, the user keeps the page while it loads.
    return asyncio.create_task(_report_history_load_end(watch, websocket))


async def _dispatch_file_upload_event(page: object, msg: dict, websocket: WebSocket) -> None:
    file_name = msg.get("fileName")
    mime_type = msg.get("mimeType")
    encoded = msg.get("content")
    if (
        not isinstance(file_name, str)
        or not file_name
        or len(file_name) > 255
        or PurePath(file_name).name != file_name
        or "/" in file_name
        or "\\" in file_name
        or not isinstance(mime_type, str)
        or not mime_type
        or len(mime_type) > 255
        or not isinstance(encoded, str)
        or len(encoded) > ((_MAX_FILE_UPLOAD_BYTES + 2) // 3) * 4
    ):
        await websocket.send_json({"kind": "file-upload-error", "reason": "invalid_file"})
        return
    try:
        content = base64.b64decode(encoded, validate=True)
    except (ValueError, binascii.Error):
        await websocket.send_json({"kind": "file-upload-error", "reason": "invalid_file"})
        return
    if len(content) > _MAX_FILE_UPLOAD_BYTES:
        await websocket.send_json({"kind": "file-upload-error", "reason": "file_too_large"})
        return

    locator = page.locator('input[type="file"]')  # type: ignore[attr-defined]
    if await locator.count() != 1:
        await websocket.send_json({"kind": "file-upload-error", "reason": "expected_one_file_input"})
        return
    await locator.set_input_files({"name": file_name, "mimeType": mime_type, "buffer": content})
    await websocket.send_json({"kind": "file-upload-complete"})


def _truncate_console_text(text: str) -> str:
    if len(text) <= _MAX_CONSOLE_RESULT_CHARS:
        return text
    return f"{text[:_MAX_CONSOLE_RESULT_CHARS]}… (truncated from {len(text):,} characters)"


def _format_preview_value(prop: dict) -> str:
    if prop.get("type") == "string":
        return json.dumps(prop.get("value", ""), ensure_ascii=False)
    value = prop.get("value")
    if isinstance(value, str) and value:
        return value
    return str(prop.get("subtype") or prop.get("type") or "?")


def _format_object_preview(preview: dict, description: str) -> str:
    properties = [prop for prop in preview.get("properties") or [] if isinstance(prop, dict)]
    is_array = preview.get("subtype") in {"array", "typedarray"}
    if is_array:
        body = ", ".join(_format_preview_value(prop) for prop in properties)
    else:
        body = ", ".join(f"{prop.get('name', '')}: {_format_preview_value(prop)}" for prop in properties)
    if preview.get("overflow"):
        body = f"{body}, …" if body else "…"
    opening, closing = ("[", "]") if is_array else ("{", "}")
    prefix = "" if description == "Object" else f"{description} "
    return f"{prefix}{opening}{body}{closing}"


def _format_console_value(remote_object: dict) -> str:
    kind = remote_object.get("type")
    subtype = remote_object.get("subtype")
    description = remote_object.get("description")
    if "unserializableValue" in remote_object:
        return str(remote_object["unserializableValue"])
    if kind == "undefined":
        return "undefined"
    if kind == "string":
        return json.dumps(remote_object.get("value", ""), ensure_ascii=False)
    if kind in {"number", "boolean"}:
        return json.dumps(remote_object.get("value"))
    if kind == "object" and subtype == "null":
        return "null"
    preview = remote_object.get("preview")
    if kind == "object" and subtype not in {"node", "error"} and isinstance(preview, dict):
        return _format_object_preview(preview, str(description or "Object"))
    return str(description or kind or "unknown")


def _url_origin(url: str) -> str | None:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if not parts.scheme or not parts.hostname:
        return parts.scheme or None
    return f"{parts.scheme}://{parts.hostname}" + (f":{port}" if port else "")


async def _evaluate_console_expression(cdp_session: CDPSession, expression: str) -> tuple[str, str]:
    # Raw Runtime.evaluate runs in the page's main world, so page globals such as jQuery stay in scope;
    # the driver's page.evaluate defaults to an isolated world where they are undefined.
    started = time.monotonic()
    try:
        response = await asyncio.wait_for(
            cdp_session.send(
                "Runtime.evaluate",
                {
                    "expression": expression,
                    "objectGroup": _CONSOLE_OBJECT_GROUP,
                    "includeCommandLineAPI": True,
                    "returnByValue": False,
                    "generatePreview": True,
                    "userGesture": True,
                    "awaitPromise": True,
                    "replMode": True,
                    "timeout": _CONSOLE_EVALUATE_TIMEOUT_MS,
                },
            ),
            timeout=_CONSOLE_EVALUATE_TIMEOUT_MS / 1000 + 5,
        )
    except TimeoutError:
        return "timeout", f"No result after {_CONSOLE_EVALUATE_TIMEOUT_MS // 1000} seconds."
    except Exception as error:
        if _is_navigation_target_loss(error) or is_context_lost_message(str(error)):
            return "navigated", "The page navigated before the code finished."
        # Chrome reports a script it stopped at `timeout` as a bare protocol "Internal error".
        if time.monotonic() - started >= _CONSOLE_EVALUATE_TIMEOUT_MS / 1000:
            return "timeout", f"Stopped after {_CONSOLE_EVALUATE_TIMEOUT_MS // 1000} seconds."
        raise
    finally:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                cdp_session.send("Runtime.releaseObjectGroup", {"objectGroup": _CONSOLE_OBJECT_GROUP}),
                timeout=2,
            )

    if not isinstance(response, dict):
        return "error", "The browser returned no result."
    details = response.get("exceptionDetails")
    if isinstance(details, dict):
        exception = details.get("exception")
        if isinstance(exception, dict) and exception.get("description"):
            message = str(exception["description"])
        elif isinstance(exception, dict):
            message = _format_console_value(exception)
        else:
            message = str(details.get("text") or "Uncaught error")
        return "error", _truncate_console_text(message)
    result = response.get("result")
    if not isinstance(result, dict):
        return "error", "The browser returned no result."
    return "ok", _truncate_console_text(_format_console_value(result))


async def _run_console_request(
    channel: CdpInputChannel,
    cdp_session: CDPSession,
    page_url: str,
    request_id: str,
    expression: str,
    log_id_key: str,
    log_id_value: str,
) -> None:
    started = time.monotonic()
    status = "cancelled"
    text = ""
    cancelled = False
    try:
        status, text = await _evaluate_console_expression(cdp_session, expression)
    except asyncio.CancelledError:
        cancelled = True
        raise
    except Exception as error:
        LOG.warning("Browser console evaluation failed", **{log_id_key: log_id_value}, error_type=type(error).__name__)
        status, text = "error", "Couldn't run the code in the page."
    finally:
        channel.console_busy = False
        principal = channel.principal
        # The expression and its result are page and user data: log their size and digest, never their text.
        with contained_effect("browser console evaluation audit log", **{log_id_key: log_id_value}):
            LOG.info(
                "Browser console evaluation",
                **{log_id_key: log_id_value},
                organization_id=channel.organization_id,
                user_id=principal.user_id if principal else None,
                impersonator_user_id=principal.impersonator_user_id if principal else None,
                api_key_token_id=principal.api_key_token_id if principal else None,
                auth_kind=str(principal.auth_kind) if principal else None,
                page_origin=_url_origin(page_url),
                expression_chars=len(expression),
                expression_sha256=hashlib.sha256(expression.encode()).hexdigest(),
                status=status,
                duration_ms=round((time.monotonic() - started) * 1000),
            )
        if not cancelled:
            with contextlib.suppress(Exception):
                await channel.websocket.send_json(
                    {"kind": "evaluateResult", "id": request_id, "status": status, "text": text, "url": page_url}
                )


async def _dispatch_event(
    cdp_session: CDPSession,
    page: object,
    kind: str,
    msg: dict,
    log_id_key: str,
    log_id_value: str,
    websocket: WebSocket,
    embed_policy: EmbedPolicy | None = None,
) -> asyncio.Task[None] | None:
    if kind == "fileUpload":
        if embed_policy is not None and not embed_policy.allow_file_uploads:
            LOG.info("CDP input: embed file upload refused by policy", **{log_id_key: log_id_value})
            await websocket.send_json({"kind": "file-upload-error", "reason": "uploads_disabled"})
            return None
        await _dispatch_file_upload_event(page, msg, websocket)
        return None

    if kind == "navigateEvent":
        await _dispatch_navigate_event(
            page,
            msg,
            log_id_key,
            log_id_value,
            websocket,
            allowed_browsing_hosts=embed_policy.allowed_browsing_hosts if embed_policy is not None else None,
        )
        return None

    if kind in _HISTORY_EVENT_OFFSETS:
        return await _dispatch_history_event(cdp_session, kind, log_id_key, log_id_value, websocket)

    dispatch = _validate_cdp_dispatch(kind, msg, log_id_key, log_id_value)
    if dispatch is None:
        return None
    cdp_method, validated = dispatch
    await cdp_session.send(cdp_method, validated)
    return None


class _NativeDragGuard:
    """Intercepts Chrome's native drag of an image or link during a live-view press and cancels it on release.

    A native drag started over CDP may never end in a headful browser, and Blink ignores input while one runs.
    """

    def __init__(self) -> None:
        self.pressed = False
        self.drag_data: dict | None = None
        self.listening: list[CDPSession] = []
        self.cancel_tasks: set[asyncio.Task[None]] = set()
        self.press_count = 0
        self.session: CDPSession | None = None

    def _on_intercepted(self, cdp_session: CDPSession, event: dict) -> None:
        if not self.pressed:
            task = asyncio.create_task(self._cancel(cdp_session, event.get("data") or {}, 0, 0))
            self.cancel_tasks.add(task)
            task.add_done_callback(self.cancel_tasks.discard)
            return
        self.drag_data = event.get("data") or {}

    async def _cancel(self, cdp_session: CDPSession, data: dict, x: int, y: int) -> None:
        with contextlib.suppress(Exception):
            await cdp_session.send("Input.dispatchDragEvent", {"type": "dragCancel", "x": x, "y": y, "data": data})

    async def press(self, cdp_session: CDPSession) -> None:
        if not any(session is cdp_session for session in self.listening):
            self.listening.append(cdp_session)
            cdp_session.on("Input.dragIntercepted", lambda event: self._on_intercepted(cdp_session, event))
        self.press_count += 1
        this_press = self.press_count
        self.pressed = True
        self.session = cdp_session
        stale_drag, self.drag_data = self.drag_data, None
        # A press whose release never arrived (socket drop, release outside the frame) leaves its drag running. It is
        # cancelled ahead of this press, and a new drag needs movement, so interception is on before one can start.
        if stale_drag is not None:
            await self._cancel(cdp_session, stale_drag, 0, 0)
            if self.press_count != this_press or not self.pressed:
                return
        with contextlib.suppress(Exception):
            await cdp_session.send("Input.setInterceptDrags", {"enabled": True})

    async def release(self, cdp_session: CDPSession, x: int, y: int) -> None:
        cdp_session = self.session or cdp_session
        released_press = self.press_count
        self.pressed = False
        data, self.drag_data = self.drag_data, None
        if data is not None:
            await self._cancel(cdp_session, data, x, y)
        # A newer press may have started while the cancel awaited its reply; its interception must stay on.
        if self.press_count != released_press:
            return
        self.session = None
        with contextlib.suppress(Exception):
            await cdp_session.send("Input.setInterceptDrags", {"enabled": False})

    @property
    def press_open(self) -> bool:
        return self.session is not None

    async def abandon(self) -> None:
        # The viewer is gone or has handed control back, so no release will come; a drag left open would make the page
        # ignore input even from a later session.
        session, self.session = self.session, None
        self.press_count += 1
        self.pressed = False
        data, self.drag_data = self.drag_data, None
        if session is None:
            return
        if data is not None:
            await self._cancel(session, data, 0, 0)
        with contextlib.suppress(Exception):
            await session.send("Input.setInterceptDrags", {"enabled": False})


async def _run_input_loop(
    websocket: WebSocket,
    channel: CdpInputChannel,
    input_session: ActivePageCdpInputSession,
    log_id_key: str,
    log_id_value: str,
    controlled_browser_session_id: str | None = None,
    embed_policy: EmbedPolicy | None = None,
) -> None:
    dropped_log_count = 0
    no_active_page_log_count = 0
    dispatch_semaphore = asyncio.Semaphore(_MAX_IN_FLIGHT_INPUT_DISPATCHES)
    dispatch_tasks: set[asyncio.Task[None]] = set()
    copy_task: asyncio.Task[None] | None = None
    dispatch_failure_close_started = False
    control_holder = uuid.uuid4().hex
    open_select: tuple[CDPSession, str] | None = None
    select_watch: asyncio.Task[None] | None = None
    drag_guard = _NativeDragGuard()

    async def close_open_select(index: object = None) -> None:
        nonlocal open_select
        if open_select is None:
            return
        select_session, object_id = open_select
        open_select = None
        await _close_select_popup(select_session, object_id, index, log_id_key, log_id_value)

    async def watch_for_select_popup(cdp_session: CDPSession, x: int, y: int) -> None:
        nonlocal open_select
        try:
            opened = await _find_open_select(
                cdp_session, x, y, input_session.browser_runs_on_macos, {log_id_key: log_id_value}
            )
        except Exception:
            LOG.debug("CDP input: select lookup failed", **{log_id_key: log_id_value}, exc_info=True)
            return
        if opened is None:
            return
        popup, object_id = opened
        open_select = (cdp_session, object_id)
        with contextlib.suppress(Exception):
            await websocket.send_json(popup)

    async def dispatch_pipelined_event(
        cdp_session: CDPSession,
        kind: str,
        cdp_method: str,
        validated: dict,
        received_at: float,
    ) -> None:
        nonlocal dispatch_failure_close_started
        attributes = {"event_kind": _input_kind_label(kind)}
        dispatch_started = time.monotonic()
        _input_wait_seconds.record(dispatch_started - received_at, attributes)
        try:
            try:
                await cdp_session.send(cdp_method, validated)
            finally:
                _input_dispatch_seconds.record(time.monotonic() - dispatch_started, attributes)
        except Exception as error:
            if _is_navigation_target_loss(error):
                LOG.debug(
                    "CDP input: dropped event for detached pipelined session",
                    **{log_id_key: log_id_value},
                    kind=kind,
                    error_type=type(error).__name__,
                )
                await _reply_event_dropped(websocket, kind)
                return
            if kind == "insertText":
                # One bad paste must not end the user's control session.
                LOG.warning("CDP input: failed to paste text", **{log_id_key: log_id_value}, exc_info=True)
                await _reply_event_dropped(websocket, kind)
                return
            LOG.warning(
                "CDP input: failed to dispatch event; closing input channel",
                **{log_id_key: log_id_value},
                kind=kind,
                exc_info=True,
            )
            if not dispatch_failure_close_started:
                dispatch_failure_close_started = True
                await _close_ws_safely(websocket, code=4411, reason="dispatch_failed")
        finally:
            dispatch_semaphore.release()

    async def start_console_request(msg: dict) -> None:
        request_id = msg.get("id")
        if not isinstance(request_id, str) or not request_id or len(request_id) > _MAX_CONSOLE_REQUEST_ID_CHARS:
            return

        async def reject(status: str, text: str) -> None:
            await websocket.send_json({"kind": "evaluateResult", "id": request_id, "status": status, "text": text})

        expression = msg.get("expression")
        if not channel.console_enabled:
            await reject("unavailable", "The console isn't available for this session.")
            return
        if channel.interactor != "user":
            await reject("rejected", "Take control of the browser to run code.")
            return
        if not isinstance(expression, str) or not expression.strip() or len(expression) > _MAX_CONSOLE_EXPRESSION_CHARS:
            await reject("rejected", f"Enter code of up to {_MAX_CONSOLE_EXPRESSION_CHARS:,} characters.")
            return
        if channel.console_busy:
            await reject("rejected", "Wait for the previous code to finish.")
            return
        now = time.monotonic()
        cutoff = now - _CONSOLE_RATE_LIMIT_WINDOW_SECONDS
        while channel.console_request_timestamps and channel.console_request_timestamps[0] < cutoff:
            channel.console_request_timestamps.popleft()
        if len(channel.console_request_timestamps) >= _CONSOLE_RATE_LIMIT_MAX_REQUESTS:
            await reject("rejected", "Too many requests. Wait a moment and try again.")
            return
        channel.console_request_timestamps.append(now)
        # Availability was decided at connect, but a role change or flag flip must take effect on an
        # open socket, so every evaluation asks again.
        try:
            still_allowed = channel.console_authorization is not None and await channel.console_authorization()
        except Exception:
            LOG.warning("Browser console: authorization re-check failed", **{log_id_key: log_id_value}, exc_info=True)
            await reject("error", "Couldn't confirm access to the console. Try again.")
            return
        if not still_allowed:
            channel.console_enabled = False
            await reject("unavailable", "The console isn't available for this session.")
            await websocket.send_json({"kind": "console", "available": False})
            return
        try:
            cdp_session = await input_session.get_session(force_refresh=True)
        except Exception:
            LOG.warning("Browser console: failed to resolve active page", **{log_id_key: log_id_value}, exc_info=True)
            cdp_session = None
        if cdp_session is None:
            await reject("error", "There's no page to run the code in.")
            return

        channel.console_busy = True
        page_url = getattr(input_session.page, "url", "") or ""
        task = asyncio.create_task(
            _run_console_request(channel, cdp_session, page_url, request_id, expression, log_id_key, log_id_value)
        )
        dispatch_tasks.add(task)
        task.add_done_callback(dispatch_tasks.discard)

    try:
        while True:
            try:
                raw = await websocket.receive_text()
            except WebSocketDisconnect:
                break
            received_at = time.monotonic()

            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                LOG.warning("CDP input: malformed JSON", **{log_id_key: log_id_value})
                continue

            kind = msg.get("kind") or msg.get("type")

            if kind == "take-control":
                if controlled_browser_session_id is not None:
                    try:
                        await mark_user_control(channel.organization_id, controlled_browser_session_id, control_holder)
                    except Exception:
                        LOG.warning(
                            "CDP input: could not record take-control; refusing it",
                            **{log_id_key: log_id_value},
                            exc_info=True,
                        )
                        await _close_ws_safely(websocket, code=4411, reason="control_not_recorded")
                        break
                channel.interactor = "user"
                LOG.info("CDP input: take-control received", **{log_id_key: log_id_value}, client_id=channel.client_id)
                continue
            if kind == "cede-control":
                channel.interactor = "agent"
                LOG.info("CDP input: cede-control received", **{log_id_key: log_id_value}, client_id=channel.client_id)
                if select_watch is not None:
                    select_watch.cancel()
                await close_open_select()
                if drag_guard.press_open:
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(drag_guard.abandon(), _SELECT_CALL_TIMEOUT_SECONDS)
                if controlled_browser_session_id is not None:
                    await release_user_control(channel.organization_id, controlled_browser_session_id, control_holder)
                continue
            if kind == "evaluate":
                await start_console_request(msg)
                continue

            if channel.interactor != "user":
                if dropped_log_count < 5:
                    LOG.info(
                        "CDP input: event dropped",
                        interactor=channel.interactor,
                        **{log_id_key: log_id_value},
                        kind=kind,
                    )
                    dropped_log_count += 1
                await _reply_event_dropped(websocket, kind)
                continue

            if kind in ("selectOption", "selectDismiss"):
                await close_open_select(msg.get("index") if kind == "selectOption" else None)
                continue

            try:
                cdp_session = await input_session.get_session()
            except Exception:
                LOG.warning(
                    "CDP input: failed to resolve active page; closing input channel",
                    **{log_id_key: log_id_value},
                    kind=kind,
                    exc_info=True,
                )
                await websocket.close(code=4411, reason="active_page_resolution_failed")
                break

            if cdp_session is None:
                if no_active_page_log_count < 5:
                    LOG.info("CDP input: no active page; event skipped", **{log_id_key: log_id_value}, kind=kind)
                    no_active_page_log_count += 1
                await _reply_event_dropped(websocket, kind)
                continue

            # Off the receive loop: a page with a busy main thread must not stall the input that follows.
            if kind == "copySelection":
                # One read at a time; the pending one still answers.
                if copy_task is None or copy_task.done():
                    copy_task = asyncio.create_task(
                        _dispatch_copy_selection(cdp_session, log_id_key, log_id_value, websocket)
                    )
                    dispatch_tasks.add(copy_task)
                    copy_task.add_done_callback(dispatch_tasks.discard)
                continue

            if kind in _PIPELINED_INPUT_KINDS:
                dispatch = _validate_cdp_dispatch(kind, msg, log_id_key, log_id_value)
                if dispatch is None:
                    await _reply_event_dropped(websocket, kind)
                    continue
                cdp_method, validated = dispatch
                await dispatch_semaphore.acquire()
                if dispatch_failure_close_started:
                    dispatch_semaphore.release()
                    break
                if kind == "mouseEvent" and validated["button"] == "left":
                    # Scheduled ahead of the mouse event so its command is written first on the same session.
                    guard_step = None
                    if validated["type"] == "mousePressed":
                        guard_step = drag_guard.press(cdp_session)
                    elif validated["type"] == "mouseReleased":
                        guard_step = drag_guard.release(cdp_session, validated["x"], validated["y"])
                    if guard_step is not None:
                        guard_task = asyncio.create_task(guard_step)
                        dispatch_tasks.add(guard_task)
                        guard_task.add_done_callback(dispatch_tasks.discard)
                task = asyncio.create_task(
                    dispatch_pipelined_event(cdp_session, kind, cdp_method, validated, received_at)
                )
                dispatch_tasks.add(task)
                task.add_done_callback(dispatch_tasks.discard)
                if kind == "mouseEvent" and validated["type"] == "mousePressed" and validated["button"] == "left":
                    # A press while a list is open goes to Chrome's list and closes it.
                    open_select = None
                    if select_watch is not None:
                        select_watch.cancel()
                    select_watch = asyncio.create_task(
                        watch_for_select_popup(cdp_session, validated["x"], validated["y"])
                    )
                    dispatch_tasks.add(select_watch)
                    select_watch.add_done_callback(dispatch_tasks.discard)
                # CDPSession.send writes to one transport before awaiting a response, preserving receive order here.
                await asyncio.sleep(0)
                if dispatch_failure_close_started:
                    break
                continue

            attributes = {"event_kind": _input_kind_label(kind)}
            dispatch_started = time.monotonic()
            _input_wait_seconds.record(dispatch_started - received_at, attributes)
            try:
                dispatch_args = (cdp_session, input_session.page, kind, msg, log_id_key, log_id_value, websocket)
                if embed_policy is None:
                    background_task = await _dispatch_event(*dispatch_args)
                else:
                    background_task = await _dispatch_event(*dispatch_args, embed_policy=embed_policy)
                if background_task is not None:
                    dispatch_tasks.add(background_task)
                    background_task.add_done_callback(dispatch_tasks.discard)
            except Exception:
                LOG.warning(
                    "CDP input: failed to dispatch event; closing input channel",
                    **{log_id_key: log_id_value},
                    kind=kind,
                    exc_info=True,
                )
                if not dispatch_failure_close_started:
                    dispatch_failure_close_started = True
                    await websocket.close(code=4411, reason="dispatch_failed")
                break
            _input_dispatch_seconds.record(time.monotonic() - dispatch_started, attributes)
    finally:
        pending_tasks = tuple(dispatch_tasks)
        for task in pending_tasks:
            task.cancel()
        if pending_tasks:
            await asyncio.gather(*pending_tasks, return_exceptions=True)
        # A list left open when the viewer goes away would stay open for the agent and other viewers.
        if open_select is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(close_open_select(), _SELECT_CALL_TIMEOUT_SECONDS)
        # Shielded so a cancelled handler still reaches release_user_control below.
        if drag_guard.press_open:
            with CancelScope(shield=True), contextlib.suppress(Exception):
                await asyncio.wait_for(drag_guard.abandon(), _SELECT_CALL_TIMEOUT_SECONDS)
        if controlled_browser_session_id is not None and channel.interactor == "user":
            await release_user_control(channel.organization_id, controlled_browser_session_id, control_holder)


async def _install_embed_browsing_guard(
    browser_state: BrowserState,
    allowed_hosts: list[str],
    browser_session_id: str,
    on_breach: t.Callable[[], t.Awaitable[None]],
) -> t.Callable[[], t.Awaitable[None]]:
    """Keep top-level pages on hosts inside the embed policy for as long as this input channel is open."""
    context = browser_state.browser_context
    if context is None:
        raise RuntimeError("browser session has no context to guard")

    def off_policy(url: str) -> bool:
        parts = urlsplit(url)
        return parts.scheme in ("http", "https") and not is_browsing_host_allowed(parts.hostname, allowed_hosts)

    async def leave(page: Page) -> bool:
        LOG.info("CDP input: embed page left an off-policy host", browser_session_id=browser_session_id)
        try:
            await page.goto("about:blank")
            return True
        except Exception:
            if page.is_closed():
                return True
            LOG.warning(
                "CDP input: could not move an embed page off an off-policy host",
                browser_session_id=browser_session_id,
                exc_info=True,
            )
            return False

    # This is an observer connection, so it must not arm request interception on a browser a run is driving;
    # committed top-level navigations are checked instead.
    async def on_frame_navigated(frame: Frame) -> None:
        if frame.parent_frame is None and off_policy(frame.url) and not await leave(frame.page):
            await on_breach()

    watched: list[Page] = []

    def watch(page: Page) -> None:
        page.on("framenavigated", on_frame_navigated)
        page.once("close", lambda closed: watched.remove(closed) if closed in watched else None)
        watched.append(page)

    # The context's page event fires after a new tab's first navigation has committed.
    async def on_page(page: Page) -> None:
        watch(page)
        if off_policy(page.url) and not await leave(page):
            await on_breach()

    async def remove() -> None:
        with contextlib.suppress(Exception):
            context.remove_listener("page", on_page)
        for page in watched:
            with contextlib.suppress(Exception):
                page.remove_listener("framenavigated", on_frame_navigated)

    try:
        context.on("page", on_page)
        for page in list(context.pages):
            watch(page)
            if off_policy(page.url) and not await leave(page):
                raise RuntimeError("an open tab could not be moved off an off-policy host")
    except BaseException:
        await asyncio.shield(remove())
        raise

    return remove


async def _configure_console_channel(
    channel: CdpInputChannel,
    websocket: WebSocket,
    principal: RequestPrincipal | None,
    organization_id: str,
    resolve_browser_session_id: t.Callable[[], str | None],
    *,
    embedded: bool = False,
    **log_context: str,
) -> None:
    async def console_authorized() -> bool:
        # Running script in the page goes beyond the click, type and paste control an embed grants.
        if embedded:
            return False
        return await app.AGENT_FUNCTION.browser_session_console_enabled(
            principal, organization_id, resolve_browser_session_id()
        )

    channel.console_authorization = console_authorized
    try:
        channel.console_enabled = await console_authorized()
    except Exception:
        LOG.warning("Browser console availability check failed", **log_context, exc_info=True)
    await websocket.send_json({"kind": "console", "available": channel.console_enabled})


@legacy_base_router.websocket("/stream/cdp_input/workflow_run/{workflow_run_id}")
async def cdp_input_stream(
    websocket: WebSocket,
    workflow_run_id: str,
    client_id: str | None = None,
) -> None:
    organization_id = await auth(
        websocket=websocket,
        folder_action="workflow_run.execute",
        folder_resource={"workflow_run_id": workflow_run_id},
        workflow_run_id=workflow_run_id,
    )
    if organization_id is None:
        return

    if not require_client_id(client_id, workflow_run_id=workflow_run_id):
        await _close_ws_safely(websocket, 1002)
        return
    assert client_id is not None

    principal = get_request_principal()
    channel = CdpInputChannel(
        client_id=client_id,
        organization_id=organization_id,
        websocket=websocket,
        run_or_session_id=workflow_run_id,
        principal=principal,
    )

    cdp_session: CDPSession | None = None
    input_session: ActivePageCdpInputSession | None = None
    browser_state: BrowserState | None = None
    reauthorization_task: asyncio.Task[None] | None = None
    stream_registered = False
    try:
        deadline = time.monotonic() + 120
        while True:
            workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
                workflow_run_id=workflow_run_id,
                organization_id=organization_id,
            )
            if not workflow_run or workflow_run.organization_id != organization_id:
                LOG.info("CDP input: workflow run not found", workflow_run_id=workflow_run_id)
                await websocket.close(code=4404, reason="workflow_run_not_found")
                return
            if workflow_run.status == WorkflowRunStatus.running:
                break
            if workflow_run.status.is_final():
                LOG.info("CDP input: workflow run already finalized", workflow_run_id=workflow_run_id)
                await websocket.close(code=4409, reason="workflow_run_closing")
                return
            if workflow_run.status == WorkflowRunStatus.paused:
                break
            if time.monotonic() >= deadline:
                LOG.warning("CDP input: timed out waiting for running status", workflow_run_id=workflow_run_id)
                await websocket.close(code=4408, reason="wait_timeout")
                return
            await asyncio.sleep(1)

        if not try_stream_ref_inc(workflow_run_id):
            LOG.info("CDP input: workflow run cleanup already started", workflow_run_id=workflow_run_id)
            await websocket.close(code=4409, reason="workflow_run_closing")
            return
        stream_registered = True

        browser_state = await wait_for_browser_state(workflow_run_id, "workflow_run")
        if browser_state is None:
            LOG.warning("CDP input: timed out waiting for browser state", workflow_run_id=workflow_run_id)
            await websocket.close(code=4408, reason="browser_state_timeout")
            return

        last_browser_session_id: str | None = None

        async def resolve_browser_session_id() -> str | None:
            persistent_session = await app.PERSISTENT_SESSIONS_MANAGER.get_session_by_runnable_id(
                runnable_id=workflow_run_id,
                organization_id=organization_id,
            )
            return persistent_session.persistent_browser_session_id if persistent_session is not None else None

        try:
            last_browser_session_id = await resolve_browser_session_id()
            if last_browser_session_id is not None and not await app.AGENT_FUNCTION.authorize_browser_session_stream(
                principal, organization_id, last_browser_session_id
            ):
                await _close_ws_safely(websocket, 4403, "browser-session-access-denied")
                return
            reauthorization_required = await app.AGENT_FUNCTION.browser_session_stream_reauthorization_required(
                principal, organization_id
            )
            monitor_required = False
            monitor_hook = getattr(app.AGENT_FUNCTION, "browser_session_stream_enforcement_monitor_required", None)
            if not reauthorization_required and monitor_hook is not None:
                monitor_required = await monitor_hook(principal, organization_id)
            if reauthorization_required or monitor_required:

                async def reauthorize_current_session() -> bool:
                    nonlocal last_browser_session_id
                    browser_session_id = await resolve_browser_session_id()
                    if browser_session_id is None:
                        if last_browser_session_id is not None:
                            return False
                        if isinstance(principal, RequestPrincipal) and principal.api_key_access_mode == "scoped":
                            return await app.AGENT_FUNCTION.reauthorize_workflow_run_stream(
                                principal,
                                organization_id,
                                workflow_run_id,
                                "browser_session.connect",
                                folder_action="workflow_run.execute",
                            )
                        return await app.AGENT_FUNCTION.reauthorize_workflow_run_stream(
                            principal, organization_id, workflow_run_id, "workflow_run.execute"
                        )
                    authorized = await app.AGENT_FUNCTION.reauthorize_browser_session_stream(
                        principal, organization_id, browser_session_id
                    )
                    if authorized:
                        last_browser_session_id = browser_session_id
                    return authorized

                async def should_reauthorize() -> bool:
                    return await app.AGENT_FUNCTION.browser_session_stream_reauthorization_required(
                        principal, organization_id
                    )

                reauthorization_task = asyncio.create_task(
                    _reauthorize_stream_periodically(
                        websocket,
                        reauthorize_current_session,
                        {"workflow_run_id": workflow_run_id, "browser_session_id": last_browser_session_id or "none"},
                        should_reauthorize=should_reauthorize if monitor_required else None,
                    )
                )
        except PermissionError:
            await _close_ws_safely(websocket, 4403, "browser-session-access-denied")
            return
        except Exception:
            LOG.warning(
                "CDP input: browser-session authorization failed",
                workflow_run_id=workflow_run_id,
                exc_info=True,
            )
            await _close_ws_safely(websocket, 1011, "authorization-temporarily-unavailable")
            return

        input_session = ActivePageCdpInputSession(browser_state, workflow_run_id, "workflow_run")
        cdp_session = await input_session.get_session(force_refresh=True)
        if cdp_session is None:
            LOG.warning("CDP input: no working page", workflow_run_id=workflow_run_id)
            await websocket.close(code=4410, reason="no_working_page")
            return
        LOG.info("CDP input channel ready", workflow_run_id=workflow_run_id, client_id=client_id)
        await websocket.send_json({"kind": "ready", "clipboard": True, "navigateDone": True})

        await _configure_console_channel(
            channel,
            websocket,
            principal,
            organization_id,
            lambda: last_browser_session_id,
            workflow_run_id=workflow_run_id,
        )

        await _run_input_loop(
            websocket,
            channel,
            input_session,
            "workflow_run_id",
            workflow_run_id,
            controlled_browser_session_id=last_browser_session_id,
        )

    except ConnectionClosedOK:
        LOG.info("CDP input: WS closed cleanly", workflow_run_id=workflow_run_id)
    except ConnectionClosedError:
        LOG.warning("CDP input: WS connection error", workflow_run_id=workflow_run_id)
    except WebSocketDisconnect:
        LOG.info("CDP input: WS disconnected", workflow_run_id=workflow_run_id)
    except Exception:
        LOG.warning("CDP input: unexpected error", workflow_run_id=workflow_run_id, exc_info=True)
    finally:
        try:
            if reauthorization_task is not None:
                reauthorization_task.cancel()
                await asyncio.gather(reauthorization_task, return_exceptions=True)
        finally:
            try:
                await _close_input_session_and_release_browser_state(
                    input_session, browser_state, "workflow_run", workflow_run_id
                )
            finally:
                if stream_registered:
                    await stream_ref_dec(workflow_run_id)
            await channel.close()
        LOG.info("CDP input channel closed", workflow_run_id=workflow_run_id, client_id=client_id)


@base_router.websocket("/stream/cdp_input/browser_session/{browser_session_id}")
async def cdp_input_browser_session_stream(
    websocket: WebSocket,
    browser_session_id: str,
    client_id: str | None = None,
) -> None:
    organization_id = await auth(
        websocket=websocket,
        folder_action="workflow_run.execute",
        folder_resource={"browser_session_id": browser_session_id},
        allow_embed=True,
        browser_session_id=browser_session_id,
    )
    if organization_id is None:
        return

    if not require_client_id(client_id, browser_session_id=browser_session_id):
        await _close_ws_safely(websocket, 1002)
        return
    assert client_id is not None

    principal = get_request_principal()
    embedded = credentials_from_websocket(websocket).embed_token is not None
    embed_policy: EmbedPolicy | None = None
    try:
        if not await app.AGENT_FUNCTION.authorize_browser_session_stream(
            principal, organization_id, browser_session_id
        ):
            await _close_ws_safely(websocket, 4403, "browser-session-access-denied")
            return
        if embedded:
            embed_policy = await app.DATABASE.browser_sessions.get_embed_policy(organization_id)
        reauthorization_required = await app.AGENT_FUNCTION.browser_session_stream_reauthorization_required(
            principal, organization_id
        )
        monitor_hook = getattr(app.AGENT_FUNCTION, "browser_session_stream_enforcement_monitor_required", None)
        monitor_required = (
            not reauthorization_required and monitor_hook is not None and await monitor_hook(principal, organization_id)
        )
    except PermissionError:
        await _close_ws_safely(websocket, 4403, "browser-session-access-denied")
        return
    except Exception:
        LOG.warning(
            "CDP input: browser-session authorization failed", browser_session_id=browser_session_id, exc_info=True
        )
        await _close_ws_safely(websocket, 1011, "authorization-temporarily-unavailable")
        return

    channel = CdpInputChannel(
        client_id=client_id,
        organization_id=organization_id,
        websocket=websocket,
        run_or_session_id=browser_session_id,
        principal=principal,
    )

    input_session: ActivePageCdpInputSession | None = None
    browser_state: BrowserState | None = None
    reauthorization_task: asyncio.Task[None] | None = None
    remove_browsing_guard: t.Callable[[], t.Awaitable[None]] | None = None
    try:
        if reauthorization_required or monitor_required:

            async def reauthorize_current_session() -> bool:
                return await app.AGENT_FUNCTION.reauthorize_browser_session_stream(
                    principal, organization_id, browser_session_id
                )

            async def should_reauthorize() -> bool:
                return await app.AGENT_FUNCTION.browser_session_stream_reauthorization_required(
                    principal, organization_id
                )

            reauthorization_task = asyncio.create_task(
                _reauthorize_stream_periodically(
                    websocket,
                    reauthorize_current_session,
                    {"browser_session_id": browser_session_id},
                    should_reauthorize=should_reauthorize if monitor_required else None,
                )
            )

        session = await app.PERSISTENT_SESSIONS_MANAGER.get_session(
            session_id=browser_session_id,
            organization_id=organization_id,
        )
        if not session:
            LOG.info("CDP input: browser session not found", browser_session_id=browser_session_id)
            await websocket.close(code=4404, reason="browser_session_not_found")
            return
        if is_final_status(session.status):
            LOG.info("CDP input: browser session already finalized", browser_session_id=browser_session_id)
            await websocket.close(code=4404, reason="browser_session_finalized")
            return

        browser_state = await wait_for_browser_state(
            browser_session_id,
            "browser_session",
            organization_id=organization_id,
        )
        if browser_state is None:
            LOG.warning("CDP input: timed out waiting for browser state", browser_session_id=browser_session_id)
            await websocket.close(code=4408, reason="browser_state_timeout")
            return

        input_session = ActivePageCdpInputSession(
            browser_state, browser_session_id, "browser_session", organization_id=organization_id
        )
        if await input_session.get_session(force_refresh=True) is None:
            LOG.warning("CDP input: no working page", browser_session_id=browser_session_id)
            await websocket.close(code=4410, reason="no_working_page")
            return

        if embed_policy is not None and embed_policy.allowed_browsing_hosts:
            try:
                remove_browsing_guard = await _install_embed_browsing_guard(
                    browser_state,
                    embed_policy.allowed_browsing_hosts,
                    browser_session_id,
                    lambda: _close_ws_safely(websocket, 1011, "embed-policy-unavailable"),
                )
            except Exception:
                LOG.warning(
                    "CDP input: could not enforce embed browsing policy; refusing control",
                    browser_session_id=browser_session_id,
                    exc_info=True,
                )
                await _close_ws_safely(websocket, 1011, "embed-policy-unavailable")
                return

        LOG.info("CDP input channel ready", browser_session_id=browser_session_id, client_id=client_id)
        await websocket.send_json({"kind": "ready", "clipboard": True, "navigateDone": True})

        await _configure_console_channel(
            channel,
            websocket,
            principal,
            organization_id,
            lambda: browser_session_id,
            embedded=embedded,
            browser_session_id=browser_session_id,
        )

        await _run_input_loop(
            websocket,
            channel,
            input_session,
            "browser_session_id",
            browser_session_id,
            controlled_browser_session_id=browser_session_id,
            embed_policy=embed_policy,
        )

    except ConnectionClosedOK:
        LOG.info("CDP input: WS closed cleanly", browser_session_id=browser_session_id)
    except ConnectionClosedError:
        LOG.warning("CDP input: WS connection error", browser_session_id=browser_session_id)
    except WebSocketDisconnect:
        LOG.info("CDP input: WS disconnected", browser_session_id=browser_session_id)
    except Exception:
        LOG.warning("CDP input: unexpected error", browser_session_id=browser_session_id, exc_info=True)
    finally:
        try:
            if reauthorization_task is not None:
                reauthorization_task.cancel()
            if remove_browsing_guard is not None:
                # Shielded: the guard covers the whole browser context, so a cancelled handler must not leave it installed.
                await asyncio.shield(remove_browsing_guard())
            if reauthorization_task is not None:
                await asyncio.gather(reauthorization_task, return_exceptions=True)
        finally:
            await _close_input_session_and_release_browser_state(
                input_session, browser_state, "browser_session", browser_session_id
            )
            await channel.close()
        LOG.info("CDP input channel closed", browser_session_id=browser_session_id, client_id=client_id)

"""
A channel for streaming whole messages between our frontend and our API server.
This channel can access a persistent browser instance through the execution channel.

What this channel looks like:

    [Skyvern App] <--> [API Server]

Channel data:

    JSON over WebSockets. Semantics are fire and forget. Req-resp is built on
    top of that using message types.
"""

import asyncio
import collections
import dataclasses
import enum
import json
import math
import typing as t
import uuid

import structlog
from fastapi import WebSocket, WebSocketDisconnect
from pydantic import BaseModel
from starlette.websockets import WebSocketState
from websockets.exceptions import ConnectionClosedError

from skyvern.forge.sdk.routes.streaming.channels.execution import execution_for_message_channel
from skyvern.forge.sdk.routes.streaming.payload_limits import MAX_CLIPBOARD_PASTE_BYTES, MAX_OUTBOUND_QUEUE_BYTES
from skyvern.forge.sdk.routes.streaming.verify import (
    loop_verify_browser_session,
    loop_verify_workflow_run,
    verify_browser_session,
    verify_workflow_run,
)
from skyvern.forge.sdk.schemas.persistent_browser_sessions import AddressablePersistentBrowserSession
from skyvern.forge.sdk.streaming.registries import (
    ChannelKey,
    add_message_channel,
    del_message_channel,
    get_vnc_channel,
    run_or_session_id,
)
from skyvern.forge.sdk.streaming.user_control import mark_user_control, release_user_control
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRun
from skyvern.forge.ws_flow_control import WRITE_FLOW_CONTROL_SCOPE_KEY

LOG = structlog.get_logger()
_MAX_IN_FLIGHT_CLIPBOARD_TASKS = 2
OUTBOUND_SEND_TIMEOUT_SECONDS = 60.0

Loops = list[asyncio.Task]  # aka "queue-less actors"; or "programs"


class MessageKind(enum.StrEnum):
    ASK_FOR_CLIPBOARD_RESPONSE = "ask-for-clipboard-response"
    BROWSER_TABS = "browser-tabs"
    BROWSER_URL = "browser-url"
    CEDE_CONTROL = "cede-control"
    CLEAR_ALL_DATA = "clear-all-data"
    CLEAR_COOKIES = "clear-cookies"
    CLEAR_HISTORY = "clear-history"
    CLIPBOARD_COPY = "clipboard-copy"
    CLIPBOARD_PASTE = "clipboard-paste"
    ERROR = "error"
    GET_BROWSER_URL = "get-browser-url"
    GO_BACK = "go-back"
    GO_FORWARD = "go-forward"
    NAVIGATE = "navigate"
    RELOAD = "reload"
    SCREENSHOT = "screenshot"
    TAKE_CONTROL = "take-control"
    TAKE_SCREENSHOT = "take-screenshot"


@dataclasses.dataclass
class TabInfo:
    id: str
    title: str
    url: str
    # --
    active: bool = False
    favicon: str | None = None
    isReady: bool = True
    pageNumber: int | None = None


MessageKinds = t.Literal[
    MessageKind.ASK_FOR_CLIPBOARD_RESPONSE,
    MessageKind.BROWSER_TABS,
    MessageKind.BROWSER_URL,
    MessageKind.CEDE_CONTROL,
    MessageKind.CLEAR_ALL_DATA,
    MessageKind.CLEAR_COOKIES,
    MessageKind.CLEAR_HISTORY,
    MessageKind.CLIPBOARD_COPY,
    MessageKind.CLIPBOARD_PASTE,
    MessageKind.ERROR,
    MessageKind.GET_BROWSER_URL,
    MessageKind.GO_BACK,
    MessageKind.GO_FORWARD,
    MessageKind.NAVIGATE,
    MessageKind.RELOAD,
    MessageKind.SCREENSHOT,
    MessageKind.TAKE_CONTROL,
    MessageKind.TAKE_SCREENSHOT,
]


@dataclasses.dataclass
class Message:
    kind: MessageKinds


@dataclasses.dataclass
class MessageInTakeControl(Message):
    kind: t.Literal[MessageKind.TAKE_CONTROL] = MessageKind.TAKE_CONTROL


@dataclasses.dataclass
class MessageInCedeControl(Message):
    kind: t.Literal[MessageKind.CEDE_CONTROL] = MessageKind.CEDE_CONTROL


@dataclasses.dataclass
class MessageInAskForClipboardResponse(Message):
    kind: t.Literal[MessageKind.ASK_FOR_CLIPBOARD_RESPONSE] = MessageKind.ASK_FOR_CLIPBOARD_RESPONSE
    text: str = ""


@dataclasses.dataclass
class MessageInClipboardCopy(Message):
    kind: t.Literal[MessageKind.CLIPBOARD_COPY] = MessageKind.CLIPBOARD_COPY


@dataclasses.dataclass
class MessageInClipboardPaste(Message):
    kind: t.Literal[MessageKind.CLIPBOARD_PASTE] = MessageKind.CLIPBOARD_PASTE
    text: str = ""


@dataclasses.dataclass
class MessageInGetBrowserUrl(Message):
    kind: t.Literal[MessageKind.GET_BROWSER_URL] = MessageKind.GET_BROWSER_URL


@dataclasses.dataclass
class MessageInNavigate(Message):
    kind: t.Literal[MessageKind.NAVIGATE] = MessageKind.NAVIGATE
    url: str = ""


@dataclasses.dataclass
class MessageInReload(Message):
    kind: t.Literal[MessageKind.RELOAD] = MessageKind.RELOAD
    hard: bool = False


@dataclasses.dataclass
class MessageInGoBack(Message):
    kind: t.Literal[MessageKind.GO_BACK] = MessageKind.GO_BACK


@dataclasses.dataclass
class MessageInGoForward(Message):
    kind: t.Literal[MessageKind.GO_FORWARD] = MessageKind.GO_FORWARD


@dataclasses.dataclass
class MessageInTakeScreenshot(Message):
    kind: t.Literal[MessageKind.TAKE_SCREENSHOT] = MessageKind.TAKE_SCREENSHOT


@dataclasses.dataclass
class MessageInClearCookies(Message):
    kind: t.Literal[MessageKind.CLEAR_COOKIES] = MessageKind.CLEAR_COOKIES


@dataclasses.dataclass
class MessageInClearHistory(Message):
    kind: t.Literal[MessageKind.CLEAR_HISTORY] = MessageKind.CLEAR_HISTORY


@dataclasses.dataclass
class MessageInClearAllData(Message):
    kind: t.Literal[MessageKind.CLEAR_ALL_DATA] = MessageKind.CLEAR_ALL_DATA


@dataclasses.dataclass
class MessageOutBrowserUrl(Message):
    kind: t.Literal[MessageKind.BROWSER_URL] = MessageKind.BROWSER_URL
    url: str = ""


@dataclasses.dataclass
class MessageOutScreenshot(Message):
    kind: t.Literal[MessageKind.SCREENSHOT] = MessageKind.SCREENSHOT
    data: str = ""  # base64-encoded PNG payload
    mime_type: str = "image/png"


@dataclasses.dataclass
class MessageOutError(Message):
    """Surfaces a backend handler failure to the frontend so it can toast."""

    kind: t.Literal[MessageKind.ERROR] = MessageKind.ERROR
    failed_kind: str = ""
    message: str = ""


@dataclasses.dataclass
class MessageOutTabInfo(Message):
    kind: t.Literal[MessageKind.BROWSER_TABS] = MessageKind.BROWSER_TABS
    tabs: list[TabInfo] = dataclasses.field(default_factory=list)


MessageIn = (
    MessageInAskForClipboardResponse
    | MessageInCedeControl
    | MessageInClearAllData
    | MessageInClearCookies
    | MessageInClearHistory
    | MessageInClipboardCopy
    | MessageInClipboardPaste
    | MessageInGetBrowserUrl
    | MessageInGoBack
    | MessageInGoForward
    | MessageInNavigate
    | MessageInReload
    | MessageInTakeControl
    | MessageInTakeScreenshot
)


MessageOut = MessageOutBrowserUrl | MessageOutError | MessageOutScreenshot | MessageOutTabInfo


def reify_channel_message(data: dict) -> MessageIn:
    kind = data.get("kind", None)

    match kind:
        case MessageKind.ASK_FOR_CLIPBOARD_RESPONSE:
            text = data.get("text") or ""
            return MessageInAskForClipboardResponse(text=text)
        case MessageKind.CEDE_CONTROL:
            return MessageInCedeControl()
        case MessageKind.CLEAR_ALL_DATA:
            return MessageInClearAllData()
        case MessageKind.CLEAR_COOKIES:
            return MessageInClearCookies()
        case MessageKind.CLEAR_HISTORY:
            return MessageInClearHistory()
        case MessageKind.CLIPBOARD_COPY:
            return MessageInClipboardCopy()
        case MessageKind.CLIPBOARD_PASTE:
            text = data.get("text") or ""
            return MessageInClipboardPaste(text=text)
        case MessageKind.GET_BROWSER_URL:
            return MessageInGetBrowserUrl()
        case MessageKind.GO_BACK:
            return MessageInGoBack()
        case MessageKind.GO_FORWARD:
            return MessageInGoForward()
        case MessageKind.NAVIGATE:
            url = data.get("url") or ""
            return MessageInNavigate(url=url)
        case MessageKind.RELOAD:
            hard = bool(data.get("hard") or False)
            return MessageInReload(hard=hard)
        case MessageKind.TAKE_CONTROL:
            return MessageInTakeControl()
        case MessageKind.TAKE_SCREENSHOT:
            return MessageInTakeScreenshot()
        case _:
            raise ValueError(f"Unknown message kind: '{kind}'")


def message_to_dict(message: MessageOut) -> dict:
    """
    Convert message to dict with enums as their values.
    """

    def convert_value(obj: t.Any) -> t.Any:
        if isinstance(obj, enum.Enum):
            return obj.value
        if isinstance(obj, BaseModel):
            return _replace_non_finite(obj.model_dump(mode="json"))
        if isinstance(obj, list):
            return [convert_value(item) for item in obj]
        if isinstance(obj, dict):
            return {key: convert_value(value) for key, value in obj.items()}
        if isinstance(obj, float) and not math.isfinite(obj):
            return None
        return obj

    return {key: convert_value(value) for key, value in dataclasses.asdict(message).items()}


def _replace_non_finite(obj: t.Any) -> t.Any:
    """NaN/Infinity are not valid JSON; JSON.parse rejects them and drops the whole frame."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, list):
        return [_replace_non_finite(item) for item in obj]
    if isinstance(obj, dict):
        return {key: _replace_non_finite(value) for key, value in obj.items()}
    return obj


@dataclasses.dataclass
class _PendingFrame:
    data: dict
    size: int


class OutboundQueue:
    """Outgoing frames held to a byte budget; a newer screenshot replaces one still waiting to be sent."""

    def __init__(self) -> None:
        self._frames: collections.deque[_PendingFrame] = collections.deque()
        self._pending_bytes = 0
        self._ready = asyncio.Event()
        self.overflowed = asyncio.Event()

    def put(self, message: MessageOut | dict) -> None:
        if self.overflowed.is_set():
            return

        data = message if isinstance(message, dict) else message_to_dict(message)
        # ensure_ascii keeps the length an upper bound on the UTF-8 frame size.
        size = len(json.dumps(data, separators=(",", ":")))

        if data.get("kind") == MessageKind.SCREENSHOT:
            stale = [frame for frame in self._frames if frame.data.get("kind") == MessageKind.SCREENSHOT]
            for frame in stale:
                self._frames.remove(frame)
                self._pending_bytes -= frame.size

        if self._pending_bytes + size > MAX_OUTBOUND_QUEUE_BYTES:
            self._frames.clear()
            self._pending_bytes = 0
            self.overflowed.set()
            return

        self._frames.append(_PendingFrame(data=data, size=size))
        self._pending_bytes += size
        self._ready.set()

    async def get(self) -> dict:
        while not self._frames:
            self._ready.clear()
            await self._ready.wait()

        frame = self._frames.popleft()
        self._pending_bytes -= frame.size
        return frame.data


@dataclasses.dataclass
class MessageChannel:
    """
    A message channel for streaming JSON messages between our frontend and our API server.
    """

    client_id: str
    organization_id: str
    websocket: WebSocket
    # --
    # Every outbound frame goes through here so backend_to_frontend is the single
    # websocket writer. Takes MessageOut or a pre-built dict for out-of-band frames
    # (clipboard) that aren't modeled as MessageOut.
    out_queue: OutboundQueue = dataclasses.field(default_factory=OutboundQueue)
    browser_session: AddressablePersistentBrowserSession | None = None
    workflow_run: WorkflowRun | None = None
    control_holder: str = dataclasses.field(default_factory=lambda: uuid.uuid4().hex)
    # Kept apart from browser_session, which the verify loops clear when a run ends or a lookup fails.
    controlled_browser_session_id: str | None = None
    channel_key: ChannelKey = dataclasses.field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        scope_id = run_or_session_id(self.workflow_run, self.browser_session)
        self.channel_key = (self.organization_id, scope_id, self.client_id)
        add_message_channel(self)

    @property
    def class_name(self) -> str:
        return self.__class__.__name__

    @property
    def identity(self) -> dict[str, str]:
        base = {"organization_id": self.organization_id}

        if self.browser_session:
            return base | {"browser_session_id": self.browser_session.persistent_browser_session_id}

        if self.workflow_run:
            return base | {"workflow_run_id": self.workflow_run.workflow_run_id}

        return base

    async def hold_control(self) -> None:
        if self.browser_session is None:
            return
        browser_session_id = self.browser_session.persistent_browser_session_id
        if self.controlled_browser_session_id != browser_session_id:
            await self.cede_control()
        self.controlled_browser_session_id = browser_session_id
        await mark_user_control(self.organization_id, browser_session_id, self.control_holder)

    async def cede_control(self) -> None:
        held, self.controlled_browser_session_id = self.controlled_browser_session_id, None
        if held is not None:
            await release_user_control(self.organization_id, held, self.control_holder)

    async def close(self, code: int = 1000, reason: str | None = None) -> "MessageChannel":
        LOG.debug(f"{self.class_name} closing message stream.", reason=reason, code=code, **self.identity)

        await self.cede_control()
        self.browser_session = None
        self.workflow_run = None

        try:
            await self.websocket.close(code=code, reason=reason)
        except Exception:
            pass

        del_message_channel(self.channel_key, expected=self)

        return self

    @property
    def is_open(self) -> bool:
        if self.websocket.client_state != WebSocketState.CONNECTED:
            return False

        return True

    def send_nowait(self, *, messages: list[MessageOut]) -> t.Self:
        for message in messages:
            self.out_queue.put(message)

        return self

    async def ask_for_clipboard(self) -> None:
        LOG.info(f"{self.class_name} Sending ask-for-clipboard to message channel", **self.identity)
        # Enqueue rather than write directly: backend_to_frontend is the sole
        # websocket writer, so this can't race the pump mid-frame (this method is
        # called from the VNC channel task, a different task than the pump).
        self.out_queue.put({"kind": "ask-for-clipboard"})

    async def send_copied_text(self, copied_text: str) -> None:
        LOG.info(f"{self.class_name} Sending copied text to message channel", **self.identity)
        self.out_queue.put({"kind": "copied-text", "text": copied_text})


async def loop_stream_messages(message_channel: MessageChannel) -> None:
    """
    Stream messages and their results back and forth.

    Loops until the websocket is closed.
    """

    message_channel.websocket.scope[WRITE_FLOW_CONTROL_SCOPE_KEY] = True
    class_name = message_channel.class_name
    clipboard_tasks: set[asyncio.Task[None]] = set()
    clipboard_task_count = 0

    async def track_clipboard_task(coroutine_factory: t.Callable[[], t.Coroutine[t.Any, t.Any, None]]) -> None:
        nonlocal clipboard_task_count
        try:
            await coroutine_factory()
        finally:
            clipboard_task_count -= 1

    def run_clipboard_task(coroutine_factory: t.Callable[[], t.Coroutine[t.Any, t.Any, None]]) -> bool:
        nonlocal clipboard_task_count
        if clipboard_task_count >= _MAX_IN_FLIGHT_CLIPBOARD_TASKS:
            return False
        clipboard_task_count += 1
        task = asyncio.create_task(track_clipboard_task(coroutine_factory))
        clipboard_tasks.add(task)
        task.add_done_callback(clipboard_tasks.discard)
        return True

    async def send(message: MessageOut) -> None:
        # Single-writer: enqueue only; backend_to_frontend is the sole task that
        # writes to the websocket, so responses and out-of-band messages
        # cannot interleave mid-frame.
        message_channel.send_nowait(messages=[message])

    async def handle_data(data: object) -> None:
        nonlocal class_name
        message: MessageIn

        # receive_json returns whatever the client's JSON parses to — a top-level
        # array/string/number is possible, so the guard is load-bearing.
        if isinstance(data, dict):
            try:
                message = reify_channel_message(data)
            except ValueError:
                LOG.error(f"MessageChannel: cannot reify channel message from data: {data}", **message_channel.identity)
                return
        else:
            LOG.error(
                f"{class_name} cannot handle data: expected dict, got {type(data)}",
                **message_channel.identity,
            )
            return

        async def send_error(failed_kind: MessageKind, reason: str) -> None:
            await send(MessageOutError(failed_kind=str(failed_kind), message=reason))

        async def send_current_browser_url(execute: t.Any) -> None:
            url = await execute.get_current_url()
            await send(MessageOutBrowserUrl(url=url))

        match message.kind:
            case MessageKind.ASK_FOR_CLIPBOARD_RESPONSE:

                async def paste_clipboard_response() -> None:
                    text = message.text

                    paste_byte_len = len(text.encode("utf-8"))
                    if paste_byte_len > MAX_CLIPBOARD_PASTE_BYTES:
                        LOG.warning(
                            f"{class_name} ask-for-clipboard-response paste exceeds size cap; rejecting.",
                            size=paste_byte_len,
                            max_size=MAX_CLIPBOARD_PASTE_BYTES,
                            **message_channel.identity,
                        )
                        await send_error(message.kind, "Clipboard payload too large.")
                        return

                    try:
                        async with execution_for_message_channel(message_channel) as execute:
                            await execute.paste_text(text)
                    except Exception:
                        LOG.exception(
                            f"{class_name} failed to paste clipboard response into browser.",
                            **message_channel.identity,
                        )
                        await send_error(message.kind, "Failed to paste into browser.")

                if not run_clipboard_task(paste_clipboard_response):
                    await send_error(message.kind, "Clipboard is busy; try again.")

            case MessageKind.CEDE_CONTROL:
                vnc_channel = get_vnc_channel(message_channel.channel_key)

                if not vnc_channel:
                    LOG.info(
                        f"{class_name} no vnc channel client found for message channel.",
                        message=message,
                        **message_channel.identity,
                    )
                    return
                vnc_channel.interactor = "agent"
                await message_channel.cede_control()

            case MessageKind.CLEAR_ALL_DATA:
                try:
                    async with execution_for_message_channel(message_channel) as execute:
                        await execute.clear_storage()
                        await execute.clear_cookies()
                except Exception:
                    LOG.exception(
                        f"{class_name} failed to clear all data.",
                        **message_channel.identity,
                    )
                    await send_error(message.kind, "Failed to clear all browsing data.")

            case MessageKind.CLEAR_COOKIES:
                try:
                    async with execution_for_message_channel(message_channel) as execute:
                        await execute.clear_cookies()
                except Exception:
                    LOG.exception(
                        f"{class_name} failed to clear cookies.",
                        **message_channel.identity,
                    )
                    await send_error(message.kind, "Failed to clear cookies.")

            case MessageKind.CLEAR_HISTORY:
                try:
                    async with execution_for_message_channel(message_channel) as execute:
                        await execute.clear_history()
                except Exception:
                    LOG.exception(
                        f"{class_name} failed to clear history.",
                        **message_channel.identity,
                    )
                    await send_error(message.kind, "Failed to clear browsing history.")

            case MessageKind.CLIPBOARD_COPY:

                async def copy_clipboard() -> None:
                    try:
                        async with execution_for_message_channel(message_channel) as execute:
                            copied_text = await execute.get_selected_text()
                            await message_channel.send_copied_text(copied_text)
                    except Exception:
                        LOG.exception(
                            f"{class_name} failed to copy text from browser.",
                            **message_channel.identity,
                        )
                        await send_error(message.kind, "Failed to copy selected text.")

                if not run_clipboard_task(copy_clipboard):
                    await send_error(message.kind, "Clipboard is busy; try again.")

            case MessageKind.CLIPBOARD_PASTE:

                async def paste_clipboard() -> None:
                    text = message.text

                    paste_byte_len = len(text.encode("utf-8"))
                    if paste_byte_len > MAX_CLIPBOARD_PASTE_BYTES:
                        LOG.warning(
                            f"{class_name} clipboard-paste payload exceeds size cap; rejecting.",
                            size=paste_byte_len,
                            max_size=MAX_CLIPBOARD_PASTE_BYTES,
                            **message_channel.identity,
                        )
                        await send_error(message.kind, "Clipboard payload too large.")
                        return

                    try:
                        async with execution_for_message_channel(message_channel) as execute:
                            await execute.paste_text(text)
                    except Exception:
                        LOG.exception(
                            f"{class_name} failed to paste text into browser.",
                            **message_channel.identity,
                        )
                        await send_error(message.kind, "Failed to paste into browser.")

                if not run_clipboard_task(paste_clipboard):
                    await send_error(message.kind, "Clipboard is busy; try again.")

            case MessageKind.GET_BROWSER_URL:
                try:
                    async with execution_for_message_channel(message_channel) as execute:
                        url = await execute.get_current_url()
                        url_message = MessageOutBrowserUrl(url=url)
                        await send(url_message)
                except Exception:
                    LOG.exception(
                        f"{class_name} failed to get browser URL.",
                        **message_channel.identity,
                    )
                    await send_error(message.kind, "Failed to read browser URL.")

            case MessageKind.GO_BACK:
                try:
                    async with execution_for_message_channel(message_channel) as execute:
                        await execute.go_back()
                        await send_current_browser_url(execute)
                except Exception:
                    LOG.exception(
                        f"{class_name} failed to go back.",
                        **message_channel.identity,
                    )
                    await send_error(message.kind, "Couldn't go back.")

            case MessageKind.GO_FORWARD:
                try:
                    async with execution_for_message_channel(message_channel) as execute:
                        await execute.go_forward()
                        await send_current_browser_url(execute)
                except Exception:
                    LOG.exception(
                        f"{class_name} failed to go forward.",
                        **message_channel.identity,
                    )
                    await send_error(message.kind, "Couldn't go forward.")

            case MessageKind.NAVIGATE:
                try:
                    async with execution_for_message_channel(message_channel) as execute:
                        await execute.navigate(message.url)
                        # Push the new URL back so the URL input reflects it immediately,
                        # rather than waiting for the next poll.
                        await send_current_browser_url(execute)
                except ValueError as exc:
                    LOG.warning(
                        f"{class_name} rejected navigate.",
                        url=message.url,
                        error=str(exc),
                        **message_channel.identity,
                    )
                    await send_error(message.kind, str(exc))
                except Exception:
                    # The target URL is user-controlled; log it server-side
                    # but don't reflect it back in the toast. BlockedHost from the
                    # destination check lands here deliberately rather than in the ValueError
                    # branch above: naming the rejected host would let a caller tell "blocked
                    # internal" from "unreachable" and enumerate internal ranges from the toast.
                    LOG.exception(
                        f"{class_name} failed to navigate.",
                        url=message.url,
                        **message_channel.identity,
                    )
                    await send_error(message.kind, "Navigation failed.")

            case MessageKind.RELOAD:
                try:
                    async with execution_for_message_channel(message_channel) as execute:
                        await execute.reload(hard=message.hard)
                        await send_current_browser_url(execute)
                except Exception:
                    LOG.exception(
                        f"{class_name} failed to reload.",
                        hard=message.hard,
                        **message_channel.identity,
                    )
                    await send_error(message.kind, "Failed to reload.")

            case MessageKind.TAKE_CONTROL:
                LOG.info(f"{class_name} processing take-control message.", **message_channel.identity)
                vnc_channel = get_vnc_channel(message_channel.channel_key)

                if not vnc_channel:
                    LOG.warning(
                        f"{class_name} no vnc channel client found for message channel.",
                        message=message,
                        **message_channel.identity,
                    )
                    return
                vnc_channel.interactor = "user"
                await message_channel.hold_control()

            case MessageKind.TAKE_SCREENSHOT:
                try:
                    async with execution_for_message_channel(message_channel) as execute:
                        screenshot_b64 = await execute.take_screenshot()
                        await send(MessageOutScreenshot(data=screenshot_b64))
                except Exception:
                    LOG.exception(
                        f"{class_name} failed to take screenshot.",
                        **message_channel.identity,
                    )
                    await send_error(message.kind, "Failed to capture screenshot.")

            case _:
                t.assert_never(message.kind)

    async def frontend_to_backend() -> None:
        nonlocal class_name

        LOG.debug(f"{class_name} starting frontend-to-backend loop.", **message_channel.identity)

        while message_channel.is_open:
            try:
                data = await message_channel.websocket.receive_json()
                await handle_data(data)
            except WebSocketDisconnect:
                LOG.debug(f"{class_name} frontend disconnected.", **message_channel.identity)
                raise
            except ConnectionClosedError:
                LOG.debug(f"{class_name} frontend closed channel.", **message_channel.identity)
                raise
            except RuntimeError as ex:
                # Starlette raises a bare RuntimeError when receive() races a close.
                if "not connected" in str(ex).lower():
                    LOG.debug(f"{class_name} frontend no longer connected.", **message_channel.identity)
                    return
                LOG.exception(f"{class_name} An unexpected exception occurred.", **message_channel.identity)
                raise
            except Exception:
                LOG.exception(f"{class_name} An unexpected exception occurred.", **message_channel.identity)
                raise

    async def backend_to_frontend() -> None:
        LOG.debug(f"{class_name} starting backend-to-frontend loop.", **message_channel.identity)

        # Sole websocket writer: wakes the moment a message is enqueued instead of
        # polling, and keeps sending while frontend_to_backend awaits a slow
        # command handler (no head-of-line blocking).
        while message_channel.is_open:
            data = await message_channel.out_queue.get()

            if message_channel.websocket.client_state != WebSocketState.CONNECTED:
                return

            try:
                # Not asyncio.wait_for: on Python 3.11 it swallows teardown's cancel
                # when the send finishes at the same moment.
                async with asyncio.timeout(OUTBOUND_SEND_TIMEOUT_SECONDS):
                    await message_channel.websocket.send_json(data)
            except WebSocketDisconnect:
                return
            except TimeoutError:
                LOG.warning(
                    f"{class_name} send did not complete in time; closing message stream.",
                    timeout_seconds=OUTBOUND_SEND_TIMEOUT_SECONDS,
                    **message_channel.identity,
                )
                return
            except Exception:
                # The try only wraps the socket write, so a failure here means the
                # connection is unhealthy (e.g. Starlette's RuntimeError after a
                # close frame) — end the session instead of log-spinning per message.
                LOG.exception("MessageChannel: failed to send data.")
                return

    async def outbound_overflow() -> None:
        await message_channel.out_queue.overflowed.wait()
        LOG.warning(
            f"{class_name} outbound queue exceeded its byte budget; closing message stream.",
            max_bytes=MAX_OUTBOUND_QUEUE_BYTES,
            **message_channel.identity,
        )

    loops = [
        asyncio.create_task(frontend_to_backend()),
        asyncio.create_task(backend_to_frontend()),
        asyncio.create_task(outbound_overflow()),
    ]

    try:
        # FIRST_COMPLETED (not collect's FIRST_EXCEPTION): a clean return from
        # any loop must also tear down its siblings, which otherwise block
        # forever on receive_json()/out_queue.get().
        done, _ = await asyncio.wait(loops, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if task.exception() is not None:
                raise t.cast(Exception, task.exception())
    except (WebSocketDisconnect, ConnectionClosedError):
        # Expected teardown: the frontend closed its live-stream tab. The child loop
        # already logged this at debug (frontend_to_backend) before re-raising it here.
        LOG.debug(f"{class_name} frontend disconnected; ending message channel stream.", **message_channel.identity)
    except Exception:
        LOG.exception(f"{class_name} An exception occurred in loop message channel stream.", **message_channel.identity)
    finally:
        # Cancel every loop on every exit path — including when loop_stream_messages
        # is itself cancelled mid-wait (collect() cancels it when the sibling verify
        # loop raises). asyncio.wait does NOT cancel the tasks it awaits, so without
        # this backend_to_frontend would be stranded on out_queue.get() forever.
        for task in loops:
            task.cancel()
        await asyncio.gather(*loops, return_exceptions=True)
        pending_clipboard_tasks = tuple(clipboard_tasks)
        for task in pending_clipboard_tasks:
            task.cancel()
        if pending_clipboard_tasks:
            await asyncio.gather(*pending_clipboard_tasks, return_exceptions=True)
        LOG.debug(f"{class_name} Closing the message channel stream.", **message_channel.identity)
        await message_channel.close(reason="loop-channel-closed")


async def get_message_channel_for_browser_session(
    client_id: str,
    browser_session_id: str,
    organization_id: str,
    websocket: WebSocket,
) -> tuple[MessageChannel, Loops] | None:
    """
    Return a message channel for a browser session, with a list of loops to run concurrently.
    """

    browser_session = await verify_browser_session(
        browser_session_id=browser_session_id,
        organization_id=organization_id,
    )

    if not browser_session:
        return None

    message_channel = MessageChannel(
        client_id=client_id,
        organization_id=organization_id,
        browser_session=browser_session,
        websocket=websocket,
    )

    loops = [
        asyncio.create_task(loop_verify_browser_session(message_channel)),
        asyncio.create_task(loop_stream_messages(message_channel)),
    ]

    return message_channel, loops


async def get_message_channel_for_workflow_run(
    client_id: str,
    workflow_run_id: str,
    organization_id: str,
    websocket: WebSocket,
) -> tuple[MessageChannel, Loops] | None:
    """
    Return a message channel for a workflow run, with a list of loops to run concurrently.
    """

    LOG.debug("Getting message channel for workflow run.", workflow_run_id=workflow_run_id)

    workflow_run, browser_session = await verify_workflow_run(
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
    )

    if not workflow_run:
        LOG.debug(
            "Message channel: no initial workflow run found.",
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
        )
        return None

    if not browser_session:
        return None

    message_channel = MessageChannel(
        client_id,
        organization_id,
        browser_session=browser_session,
        websocket=websocket,
        workflow_run=workflow_run,
    )

    LOG.debug("Got message channel for workflow run.", message_channel=message_channel)

    loops = [
        asyncio.create_task(loop_verify_workflow_run(message_channel)),
        asyncio.create_task(loop_stream_messages(message_channel)),
    ]

    return message_channel, loops

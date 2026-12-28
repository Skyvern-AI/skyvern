"""A transient page-resolution failure must not drop an already-bound CDP session: the dispatch loop
treats None as "no active page" and silently skips the event while the channel stays open, so the
user keeps interacting with a surface that no longer receives input."""

import asyncio
import json
import socket
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocketDisconnect
from playwright._impl._errors import TargetClosedError
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright
from structlog.testing import capture_logs

from skyvern.forge import app
from skyvern.forge.sdk.cache.local import LocalCache
from skyvern.forge.sdk.ember.demonstration_tap import PageTap
from skyvern.forge.sdk.routes.streaming import cdp_input
from skyvern.forge.sdk.routes.streaming.channels.message import MessageChannel
from skyvern.forge.sdk.streaming.user_control import (
    mark_user_control,
    release_user_control,
    user_controls_browser_session,
)
from tests.unit.conftest import requires_full_chromium


class _FakeSession:
    def __init__(self, name: str, history: dict | None = None) -> None:
        self.name = name
        self.detached = False
        self.sent: list[tuple[str, dict]] = []
        self.history = history

    async def detach(self) -> None:
        self.detached = True

    def on(self, event: str, listener: object) -> None:
        pass

    def remove_listener(self, event: str, listener: object) -> None:
        pass

    async def send(self, method: str, params: dict) -> dict | None:
        self.sent.append((method, params))
        if method == "Page.getNavigationHistory":
            return self.history
        return None


class _FakeContext:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session
        self.pages: list[object] = []

    async def new_cdp_session(self, page: object) -> _FakeSession:
        return self._session


class _FakePage:
    def __init__(self, session: _FakeSession, url: str = "https://example.test/") -> None:
        self.context = _FakeContext(session)
        self.url = url


class _FakeFileInput:
    def __init__(self) -> None:
        self.files: dict[str, str | bytes] | None = None

    async def count(self) -> int:
        return 1

    async def set_input_files(self, files: dict[str, str | bytes]) -> None:
        self.files = files


class _FakeUploadPage:
    def __init__(self) -> None:
        self.input = _FakeFileInput()
        self.selector = ""

    def locator(self, selector: str) -> _FakeFileInput:
        self.selector = selector
        return self.input


class _FakeUploadWebSocket:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, value: dict[str, Any]) -> None:
        self.sent.append(value)


@pytest.mark.asyncio
async def test_file_upload_dispatches_to_the_pages_only_file_input() -> None:
    page = _FakeUploadPage()
    websocket = _FakeUploadWebSocket()

    await cdp_input._dispatch_file_upload_event(
        page,
        {
            "fileName": "equipment_checklist.txt",
            "mimeType": "text/plain",
            "content": "Y2hlY2tsaXN0",
        },
        websocket,  # type: ignore[arg-type]
    )

    assert page.selector == 'input[type="file"]'
    assert page.input.files == {
        "name": "equipment_checklist.txt",
        "mimeType": "text/plain",
        "buffer": b"checklist",
    }
    assert websocket.sent == [{"kind": "file-upload-complete"}]


def _build(monkeypatch: pytest.MonkeyPatch, page: Any) -> tuple[cdp_input.ActivePageCdpInputSession, list[Any]]:
    resolved: list[Any] = [page]

    async def _resolve(*args: Any, **kwargs: Any) -> Any:
        return resolved[0]

    monkeypatch.setattr(cdp_input, "_resolve_working_page", _resolve)
    input_session = cdp_input.ActivePageCdpInputSession(
        browser_state=object(),  # type: ignore[arg-type]
        entity_id="wr_test",
        entity_type="workflow_run",
    )
    return input_session, resolved


@pytest.mark.asyncio
async def test_resolution_failure_keeps_a_bound_session_and_returns_none_before_any_bind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = _FakeSession("first")
    input_session, resolved = _build(monkeypatch, _FakePage(session))

    assert await input_session.get_session() is session

    resolved[0] = None

    assert await input_session.get_session(force_refresh=True) is session
    assert input_session.page_resolution_failed is False
    assert session.detached is False

    unbound_session, _ = _build(monkeypatch, None)

    assert await unbound_session.get_session() is None
    assert unbound_session.page_resolution_failed is True


@pytest.mark.asyncio
async def test_rebinds_when_the_working_page_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    first, second = _FakeSession("first"), _FakeSession("second")
    input_session, resolved = _build(monkeypatch, _FakePage(first))

    assert await input_session.get_session() is first

    resolved[0] = _FakePage(second)

    assert await input_session.get_session(force_refresh=True) is second
    assert first.detached is True


class _FakeNavigablePage:
    """Stands in for the Playwright page `_dispatch_navigate_event` calls `goto()` on."""

    def __init__(
        self,
        response: object = None,
        error: Exception | None = None,
        committed_url_on_error: str | None = None,
        pending_url_on_error: str | None = None,
        reset_error: Exception | None = None,
    ) -> None:
        self.goto_calls: list[str] = []
        self.goto_timeouts: list[float | None] = []
        self._response = response
        self._error = error
        self._committed_url_on_error = committed_url_on_error
        self._pending_url_on_error = pending_url_on_error
        self._pending_url: str | None = None
        self._reset_error = reset_error
        self.url = "about:blank"

    async def goto(self, url: str, *, timeout: float | None = None, wait_until: str | None = None) -> object:
        self.goto_calls.append(url)
        self.goto_timeouts.append(timeout)
        if url == "about:blank" and self._reset_error is not None:
            error, self._reset_error = self._reset_error, None
            raise error
        if self._error is not None:
            error, self._error = self._error, None
            if self._committed_url_on_error is not None:
                self.url = self._committed_url_on_error
            self._pending_url = self._pending_url_on_error
            raise error
        self._pending_url = None
        self.url = url
        return self._response

    def commit_pending_navigation(self) -> None:
        if self._pending_url is not None:
            self.url, self._pending_url = self._pending_url, None


class _FakeInputSession:
    def __init__(self, cdp_session: _FakeSession, page: object = None) -> None:
        self._cdp_session = cdp_session
        self.page = page if page is not None else _FakeNavigablePage()

    async def get_session(self, *, force_refresh: bool = False) -> _FakeSession:
        return self._cdp_session

    async def browser_runs_on_macos(self, cdp_session: _FakeSession) -> bool:
        return False


class _FakeWebSocket:
    """`_run_input_loop` only touches `receive_text`, `send_json`, and `close`."""

    def __init__(self, messages: list[str]) -> None:
        self._messages = list(messages)
        self.sent_json: list[dict] = []
        self.closed: tuple[int, str] | None = None

    async def receive_text(self) -> str:
        if not self._messages:
            raise WebSocketDisconnect()
        return self._messages.pop(0)

    async def send_json(self, data: dict) -> None:
        self.sent_json.append(data)

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed = (code, reason)


class _ControlProbingWebSocket(_FakeWebSocket):
    """Reads whether another process would see the browser as controlled before handing over each message, and closes
    the stream's sibling message socket once the first message is handled."""

    def __init__(self, messages: list[str], sibling: MessageChannel) -> None:
        super().__init__(messages)
        self.sibling = sibling
        self.controlled_before: list[bool] = []

    async def receive_text(self) -> str:
        if len(self.controlled_before) == 1:
            await self.sibling.close()
        self.controlled_before.append(await user_controls_browser_session("org_1", "pbs_test"))
        return await super().receive_text()


@pytest.mark.asyncio
async def test_take_control_is_visible_to_other_processes_until_this_socket_cedes_or_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = LocalCache()
    cache.is_shared = True
    monkeypatch.setattr(app, "CACHE", cache)
    channel = SimpleNamespace(interactor="agent", client_id="c1", organization_id="org_1")
    sibling = MessageChannel(
        client_id="c1",
        organization_id="org_1",
        websocket=AsyncMock(),
        browser_session=SimpleNamespace(persistent_browser_session_id="pbs_test"),  # type: ignore[arg-type]
    )
    take, cede = json.dumps({"kind": "take-control"}), json.dumps({"kind": "cede-control"})
    websocket = _ControlProbingWebSocket([take, cede, take], sibling)

    await cdp_input._run_input_loop(
        websocket,
        channel,
        _FakeInputSession(_FakeSession("s")),
        "browser_session_id",
        "pbs_test",
        controlled_browser_session_id="pbs_test",
    )

    assert websocket.controlled_before == [False, True, False, True]
    assert await user_controls_browser_session("org_1", "pbs_test") is False


@pytest.mark.asyncio
async def test_one_tab_ceding_keeps_another_tabs_take_control(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = LocalCache()
    cache.is_shared = True
    monkeypatch.setattr(app, "CACHE", cache)

    await mark_user_control("org_1", "pbs_test", "tab_a")
    await mark_user_control("org_1", "pbs_test", "tab_b")
    await release_user_control("org_1", "pbs_test", "tab_b")
    assert await user_controls_browser_session("org_1", "pbs_test") is True

    await release_user_control("org_1", "pbs_test", "tab_a")
    assert await user_controls_browser_session("org_1", "pbs_test") is False


class _BlockingWebSocket(_FakeWebSocket):
    def __init__(self, messages: list[str]) -> None:
        super().__init__(messages)
        self.all_received = asyncio.Event()
        self.disconnected = asyncio.Event()
        self.close_calls: list[tuple[int, str]] = []

    async def receive_text(self) -> str:
        if self._messages:
            raw = self._messages.pop(0)
            if not self._messages:
                self.all_received.set()
            return raw
        await self.disconnected.wait()
        raise WebSocketDisconnect()

    async def close(self, code: int = 1000, reason: str = "") -> None:
        await super().close(code, reason)
        self.close_calls.append((code, reason))
        self.disconnected.set()


@pytest.mark.usefixtures("public_dns")
class TestNavigateEvent:
    """SKY-13683: a live-view URL input navigates the remote page over the existing
    cdp_input WebSocket, gated by the same take-control check as mouse/keyboard input,
    and validated through the same SSRF guard every real page navigation goes through.

    The guard refuses a destination it cannot resolve, so these fixture origins need an address
    to get past it; a test that wants the refusal stubs the resolver itself."""

    @pytest.mark.asyncio
    async def test_dropped_when_not_in_control(self) -> None:
        """The interactor gate lives server-side (cdp_input._run_input_loop), not just in
        the frontend hiding the input box -- anyone dialing the websocket directly without
        having taken control must not be able to redirect the page."""
        page = _FakeNavigablePage()
        input_session = _FakeInputSession(_FakeSession("s"), page=page)
        channel = SimpleNamespace(interactor="agent", client_id="c1")
        websocket = _FakeWebSocket([json.dumps({"type": "navigateEvent", "url": "https://example.com"})])

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert page.goto_calls == []
        assert websocket.sent_json == [{"kind": "navigate-done"}]

    @pytest.mark.asyncio
    async def test_dispatches_page_navigate_after_take_control(self) -> None:
        page = _FakeNavigablePage()
        input_session = _FakeInputSession(_FakeSession("s"), page=page)
        channel = SimpleNamespace(interactor="agent", client_id="c1")
        websocket = _FakeWebSocket(
            [
                json.dumps({"kind": "take-control"}),
                json.dumps({"type": "navigateEvent", "url": "https://example.com/path"}),
            ]
        )

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert page.goto_calls == ["https://example.com/path"]
        assert websocket.sent_json == [{"kind": "navigate-done"}]

    @pytest.mark.asyncio
    async def test_navigation_protocol_rejection_resets_and_keeps_input_channel_usable(self) -> None:
        session = _FakeSession("s")
        page = _FakeNavigablePage(
            error=PlaywrightError(
                "Page.goto: Protocol error (Page.navigate): 'Page.navigate' destination is not allowed"
            )
        )
        input_session = _FakeInputSession(session, page=page)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _FakeWebSocket(
            [
                json.dumps({"type": "navigateEvent", "url": "https://refused.example.test"}),
                json.dumps({"type": "mouseEvent", "eventType": "mouseMoved", "x": 10, "y": 20}),
            ]
        )

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert page.goto_calls == ["https://refused.example.test", "about:blank"]
        assert page.goto_timeouts == [None, 5000]
        assert websocket.sent_json == [{"kind": "navigate-error", "reason": "failed"}]
        assert session.sent == [
            (
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseMoved",
                    "x": 10,
                    "y": 20,
                    "button": "none",
                    "buttons": 0,
                    "clickCount": 0,
                    "modifiers": 0,
                },
            )
        ]
        assert websocket.closed is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "error",
        [
            TargetClosedError(),
            PlaywrightError("Target page, context or browser has been closed"),
            PlaywrightError("Page.goto: Connection closed while reading from the driver"),
            PlaywrightError(
                "Page.goto: Protocol error (Page.navigate): Session closed. Most likely the page has been closed."
            ),
        ],
        ids=["target_closed", "canonical_base_error", "driver_pipe_closed", "protocol_session_closed"],
    )
    async def test_target_loss_during_navigation_closes_input_channel(self, error: Exception) -> None:
        session = _FakeSession("s")
        page = _FakeNavigablePage(error=error)
        input_session = _FakeInputSession(session, page=page)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _FakeWebSocket(
            [
                json.dumps({"type": "navigateEvent", "url": "https://example.org"}),
                json.dumps({"type": "mouseEvent", "eventType": "mouseMoved", "x": 10, "y": 20}),
            ]
        )

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert websocket.sent_json == []
        assert websocket.closed == (4411, "dispatch_failed")
        assert session.sent == []

    @pytest.mark.asyncio
    async def test_navigation_timeout_resets_before_error_and_next_input(self) -> None:
        """Pins handler ordering; the fake models, rather than proves, Chromium's contract that a
        later navigation supersedes an earlier pending one."""
        page = _FakeNavigablePage(
            error=PlaywrightTimeoutError("Page.goto: Timeout 30000ms exceeded"),
            pending_url_on_error="http://169.254.169.254/latest/meta-data/",
        )
        input_dispatch_urls: list[str] = []

        class _PageAwareSession(_FakeSession):
            async def send(self, method: str, params: dict) -> dict | None:
                if method.startswith("Input."):
                    input_dispatch_urls.append(page.url)
                return await super().send(method, params)

        class _PendingCommitWebSocket(_FakeWebSocket):
            async def send_json(self, data: dict) -> None:
                await super().send_json(data)
                page.commit_pending_navigation()

        session = _PageAwareSession("s")
        input_session = _FakeInputSession(session, page=page)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _PendingCommitWebSocket(
            [
                json.dumps({"type": "navigateEvent", "url": "https://slow.example.test"}),
                json.dumps({"type": "mouseEvent", "eventType": "mouseMoved", "x": 10, "y": 20}),
            ]
        )

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert page.goto_calls == ["https://slow.example.test", "about:blank"]
        assert input_dispatch_urls == ["about:blank"]
        assert websocket.sent_json == [{"kind": "navigate-error", "reason": "failed"}]
        assert websocket.closed is None

    @pytest.mark.asyncio
    async def test_navigation_failure_after_internal_redirect_resets_before_next_input(self) -> None:
        page = _FakeNavigablePage(
            error=PlaywrightError("Page.goto: Timeout 30000ms exceeded"),
            committed_url_on_error="http://169.254.169.254/latest/meta-data/",
        )
        input_dispatch_urls: list[str] = []

        class _PageAwareSession(_FakeSession):
            async def send(self, method: str, params: dict) -> dict | None:
                if method.startswith("Input."):
                    input_dispatch_urls.append(page.url)
                return await super().send(method, params)

        session = _PageAwareSession("s")
        input_session = _FakeInputSession(session, page=page)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _FakeWebSocket(
            [
                json.dumps({"type": "navigateEvent", "url": "https://redirected.example.test"}),
                json.dumps({"type": "mouseEvent", "eventType": "mouseMoved", "x": 10, "y": 20}),
            ]
        )

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert page.goto_calls == ["https://redirected.example.test", "about:blank"]
        assert input_dispatch_urls == ["about:blank"]
        assert websocket.sent_json == [{"kind": "navigate-error", "reason": "failed"}]
        assert websocket.closed is None

    @pytest.mark.asyncio
    async def test_rejects_blocked_destination_via_the_real_ssrf_guard(self) -> None:
        """Uses the real validate_navigation_destination (no monkeypatch) against a known
        cloud-metadata IP: if the guard call is ever deleted or bypassed, page.goto WOULD
        get dispatched here and this assertion goes red -- that is the point of the test."""
        page = _FakeNavigablePage()
        input_session = _FakeInputSession(_FakeSession("s"), page=page)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _FakeWebSocket(
            [json.dumps({"type": "navigateEvent", "url": "http://169.254.169.254/latest/meta-data/"})]
        )

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert page.goto_calls == []
        assert websocket.sent_json == [{"kind": "navigate-error", "reason": "blocked"}]
        assert websocket.closed is None

    @pytest.mark.asyncio
    async def test_unresolvable_destination_is_refused_without_closing_the_input_channel(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """SKY-18836: the guard refuses a host it cannot resolve, so this path is newly reachable.
        The viewer must get a navigate-error and keep typing; closing the channel would strand the
        session on one dead URL."""

        def no_such_host(*args: object, **kwargs: object) -> list[object]:
            raise socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided, or not known")

        monkeypatch.setattr("skyvern.utils.url_validators.socket.getaddrinfo", no_such_host)
        page = _FakeNavigablePage()
        session = _FakeSession("s")
        input_session = _FakeInputSession(session, page=page)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _FakeWebSocket(
            [
                json.dumps({"type": "navigateEvent", "url": "https://gone.example.com/"}),
                json.dumps({"type": "mouseEvent", "eventType": "mouseMoved", "x": 10, "y": 20}),
            ]
        )

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert page.goto_calls == []
        assert websocket.sent_json == [{"kind": "navigate-error", "reason": "failed"}]
        assert websocket.closed is None
        assert len(session.sent) == 1

    @pytest.mark.asyncio
    async def test_allows_a_public_destination_through_the_real_guard(self) -> None:
        page = _FakeNavigablePage()
        input_session = _FakeInputSession(_FakeSession("s"), page=page)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _FakeWebSocket([json.dumps({"type": "navigateEvent", "url": "https://example.org/"})])

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert page.goto_calls == ["https://example.org/"]
        assert websocket.sent_json == [{"kind": "navigate-done"}]

    @pytest.mark.asyncio
    async def test_normalizes_a_bare_host_before_dispatch(self) -> None:
        """A schemeless entry like `example.org` passes validation because a scheme is
        prepended for the check; the browser must be sent that same normalized value, not
        the raw user text, or a scheme-less string reaching page.goto behaves differently
        (and any dispatch failure would close the whole channel instead of erroring inline)."""
        page = _FakeNavigablePage()
        input_session = _FakeInputSession(_FakeSession("s"), page=page)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _FakeWebSocket([json.dumps({"type": "navigateEvent", "url": "example.org"})])

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert page.goto_calls == ["https://example.org"]
        assert websocket.sent_json == [{"kind": "navigate-done"}]

    @pytest.mark.asyncio
    async def test_navigate_blocked_via_redirect_chain_resets_the_page(self) -> None:
        """page.goto follows redirects at the network layer, so a destination that itself
        passes validate_navigation_destination can still land on a blocked host after a
        redirect. Uses the real revalidate_redirect_chain/validate_navigation_destination
        (no monkeypatch): remove the revalidation call and this test's second assertion on
        goto_calls goes red, since the page would be left sitting on the blocked content."""
        final_request = SimpleNamespace(
            url="http://169.254.169.254/latest/meta-data/",
            redirected_from=SimpleNamespace(url="https://example.org/redirect", redirected_from=None),
        )
        response = SimpleNamespace(request=final_request)
        page = _FakeNavigablePage(response=response)
        input_session = _FakeInputSession(_FakeSession("s"), page=page)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _FakeWebSocket([json.dumps({"type": "navigateEvent", "url": "https://example.org/redirect"})])

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert page.goto_calls == ["https://example.org/redirect", "about:blank"]
        assert websocket.sent_json == [{"kind": "navigate-error", "reason": "blocked"}]

    @pytest.mark.asyncio
    async def test_blocked_redirect_reset_failure_closes_input_channel(self) -> None:
        final_request = SimpleNamespace(
            url="http://169.254.169.254/latest/meta-data/",
            redirected_from=SimpleNamespace(url="https://example.org/redirect", redirected_from=None),
        )
        session = _FakeSession("s")
        page = _FakeNavigablePage(
            response=SimpleNamespace(request=final_request),
            reset_error=PlaywrightTimeoutError("Page.goto: Timeout 5000ms exceeded"),
        )
        input_session = _FakeInputSession(session, page=page)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _FakeWebSocket(
            [
                json.dumps({"type": "navigateEvent", "url": "https://example.org/redirect"}),
                json.dumps({"type": "mouseEvent", "eventType": "mouseMoved", "x": 10, "y": 20}),
            ]
        )

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert page.goto_calls == ["https://example.org/redirect", "about:blank"]
        assert page.goto_timeouts == [None, 5000]
        assert websocket.sent_json == []
        assert websocket.closed == (4411, "dispatch_failed")
        assert session.sent == []


class TestInteractiveInputDispatch:
    def test_key_event_preserves_supported_editing_commands(self) -> None:
        assert cdp_input._validate_key_event(
            {
                "eventType": "rawKeyDown",
                "key": "ArrowLeft",
                "code": "ArrowLeft",
                "modifiers": 4,
                "windowsVirtualKeyCode": 37,
                "commands": ["moveToLeftEndOfLine"],
            }
        ) == {
            "type": "rawKeyDown",
            "key": "ArrowLeft",
            "code": "ArrowLeft",
            "modifiers": 4,
            "windowsVirtualKeyCode": 37,
            "commands": ["moveToLeftEndOfLine"],
        }

    def test_key_event_drops_unknown_editing_commands(self) -> None:
        validated = cdp_input._validate_key_event(
            {
                "eventType": "rawKeyDown",
                "key": "a",
                "code": "KeyA",
                "commands": ["selectAll", "notARealEditingCommand"],
            }
        )

        assert validated is not None
        assert validated["commands"] == ["selectAll"]

    def test_key_event_preserves_word_selection_command(self) -> None:
        validated = cdp_input._validate_key_event(
            {
                "eventType": "rawKeyDown",
                "key": "ArrowRight",
                "code": "ArrowRight",
                "modifiers": 9,
                "windowsVirtualKeyCode": 39,
                "commands": ["moveWordRightAndModifySelection"],
            }
        )

        assert validated is not None
        assert validated["commands"] == ["moveWordRightAndModifySelection"]

    def test_mouse_move_preserves_pressed_buttons(self) -> None:
        assert cdp_input._validate_mouse_event(
            {
                "eventType": "mouseMoved",
                "x": 10,
                "y": 20,
                "button": "left",
                "buttons": 1,
            }
        ) == {
            "type": "mouseMoved",
            "x": 10,
            "y": 20,
            "button": "left",
            "buttons": 1,
            "clickCount": 0,
            "modifiers": 0,
        }

    @pytest.mark.asyncio
    async def test_insert_text_dispatches_through_cdp(self) -> None:
        session = _FakeSession("s")
        input_session = _FakeInputSession(session)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _FakeWebSocket([json.dumps({"type": "insertText", "text": "from local clipboard"})])

        await cdp_input._run_input_loop(
            websocket,
            channel,
            input_session,
            "browser_session_id",
            "pbs_test",
        )

        assert _dispatched(session) == [("Input.insertText", {"text": "from local clipboard"})]

    @pytest.mark.asyncio
    async def test_copy_selected_text_returns_remote_selection(self) -> None:
        class _SelectionWebSocket(_BlockingWebSocket):
            async def send_json(self, data: dict) -> None:
                await super().send_json(data)
                self.disconnected.set()

        class _SelectionSession(_FakeSession):
            async def send(self, method: str, params: dict) -> dict | None:
                self.sent.append((method, params))
                if method == "Runtime.evaluate":
                    return {"result": {"value": "selected remotely"}}
                return None

        session = _SelectionSession("s")
        input_session = _FakeInputSession(session)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _SelectionWebSocket([json.dumps({"type": "copySelection"})])

        await cdp_input._run_input_loop(
            websocket,
            channel,
            input_session,
            "browser_session_id",
            "pbs_test",
        )

        assert websocket.sent_json == [{"kind": "copied-text", "text": "selected remotely"}]

    @pytest.mark.asyncio
    async def test_copy_evaluation_failure_keeps_input_channel_usable(self) -> None:
        class _NavigatingSession(_FakeSession):
            async def send(self, method: str, params: dict) -> dict | None:
                if method == "Runtime.evaluate":
                    raise PlaywrightError("Execution context was destroyed")
                return await super().send(method, params)

        session = _NavigatingSession("s")
        websocket = _FakeWebSocket(
            [
                json.dumps({"type": "copySelection"}),
                json.dumps({"type": "insertText", "text": "still typing"}),
            ]
        )

        await cdp_input._run_input_loop(
            websocket,
            SimpleNamespace(interactor="user", client_id="c1"),
            _FakeInputSession(session),
            "browser_session_id",
            "pbs_test",
        )

        assert websocket.sent_json == [{"kind": "copied-text", "failed": True}]
        assert websocket.closed is None
        assert _dispatched(session) == [("Input.insertText", {"text": "still typing"})]

    @pytest.mark.asyncio
    async def test_copy_cancellation_propagates(self) -> None:
        class _CancelledSession(_FakeSession):
            async def send(self, method: str, params: dict) -> dict | None:
                raise asyncio.CancelledError()

        websocket = _FakeWebSocket([])
        with pytest.raises(asyncio.CancelledError):
            await cdp_input._dispatch_copy_selection(
                _CancelledSession("s"), "browser_session_id", "pbs_test", websocket
            )
        assert websocket.sent_json == []


def _history(current_index: int, *urls: str) -> dict:
    return {
        "currentIndex": current_index,
        "entries": [{"id": i, "url": url} for i, url in enumerate(urls)],
    }


def _dispatched(session: _FakeSession) -> list[tuple[str, dict]]:
    setup_calls = ("Page.getNavigationHistory", "Page.getFrameTree", "Page.enable")
    return [call for call in session.sent if call[0] not in setup_calls]


@pytest.mark.usefixtures("public_dns")
class TestHistoryNavigation:
    """SKY-13724: the live-view browser chrome drives back/forward/reload over the same
    cdp_input socket, behind the same take-control gate, and re-validates the history entry
    it is about to replay rather than trusting that everything in the back stack was safe."""

    @pytest.mark.asyncio
    async def test_back_navigates_to_the_previous_entry(self) -> None:
        session = _FakeSession("s", history=_history(1, "https://example.org/one", "https://example.org/two"))
        input_session = _FakeInputSession(session)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _FakeWebSocket([json.dumps({"type": "goBackEvent"})])

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert _dispatched(session) == [("Page.navigateToHistoryEntry", {"entryId": 0})]
        assert websocket.sent_json == []

    @pytest.mark.asyncio
    async def test_forward_navigates_to_the_next_entry(self) -> None:
        session = _FakeSession("s", history=_history(0, "https://example.org/one", "https://example.org/two"))
        input_session = _FakeInputSession(session)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _FakeWebSocket([json.dumps({"type": "goForwardEvent"})])

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert _dispatched(session) == [("Page.navigateToHistoryEntry", {"entryId": 1})]

    @pytest.mark.asyncio
    async def test_reload_reloads_rather_than_replaying_a_history_entry(self) -> None:
        session = _FakeSession("s", history=_history(0, "https://example.org/one"))
        input_session = _FakeInputSession(session)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _FakeWebSocket([json.dumps({"type": "reloadEvent"})])

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert _dispatched(session) == [("Page.reload", {})]

    @pytest.mark.asyncio
    async def test_back_at_the_start_of_history_is_a_no_op(self) -> None:
        """The frontend leaves the buttons enabled, so the end-of-stack check has to live
        here; walking off the end must not raise and must not close the input channel."""
        session = _FakeSession("s", history=_history(0, "https://example.org/one"))
        input_session = _FakeInputSession(session)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _FakeWebSocket([json.dumps({"type": "goBackEvent"})])

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert _dispatched(session) == []
        assert websocket.sent_json == [{"kind": "navigate-done"}]
        assert websocket.closed is None

    @pytest.mark.asyncio
    async def test_refuses_to_replay_a_blocked_entry_left_in_the_back_stack(self) -> None:
        """A destination blocked mid-redirect resets the page but stays in the history, so
        going back would re-request it. Uses the real validate_navigation_destination (no
        monkeypatch): drop the guard from _dispatch_history_event and this goes red."""
        session = _FakeSession(
            "s",
            history=_history(1, "http://169.254.169.254/latest/meta-data/", "https://example.org/two"),
        )
        input_session = _FakeInputSession(session)
        channel = SimpleNamespace(interactor="user", client_id="c1")
        websocket = _FakeWebSocket([json.dumps({"type": "goBackEvent"})])

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert _dispatched(session) == []
        assert websocket.sent_json == [{"kind": "navigate-error", "reason": "blocked"}]

    @pytest.mark.asyncio
    async def test_dropped_when_not_in_control(self) -> None:
        session = _FakeSession("s", history=_history(1, "https://example.org/one", "https://example.org/two"))
        input_session = _FakeInputSession(session)
        channel = SimpleNamespace(interactor="agent", client_id="c1")
        websocket = _FakeWebSocket([json.dumps({"type": "goBackEvent"})])

        await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

        assert session.sent == []


@pytest.mark.asyncio
async def test_target_closed_background_dispatch_is_dropped_without_closing_input_channel() -> None:
    dispatch_attempted = asyncio.Event()

    class _StaleSession(_FakeSession):
        async def send(self, method: str, params: dict) -> None:
            dispatch_attempted.set()
            raise TargetClosedError("Target page, context or browser has been closed")

    input_session = _FakeInputSession(_StaleSession("s"))
    channel = SimpleNamespace(interactor="user", client_id="c1")
    websocket = _BlockingWebSocket([json.dumps({"type": "wheelEvent", "x": 10, "y": 20, "deltaX": 0, "deltaY": 1})])
    loop_task = asyncio.create_task(
        cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")
    )

    try:
        await asyncio.wait_for(dispatch_attempted.wait(), timeout=0.5)
        await asyncio.sleep(0)
        assert websocket.close_calls == []
    finally:
        websocket.disconnected.set()
        await loop_task


@pytest.mark.asyncio
async def test_background_dispatch_failure_closes_input_channel_once() -> None:
    class _FailingSession(_FakeSession):
        async def send(self, method: str, params: dict) -> None:
            raise RuntimeError("dispatch failed")

    input_session = _FakeInputSession(_FailingSession("s"))
    channel = SimpleNamespace(interactor="user", client_id="c1")
    websocket = _BlockingWebSocket([json.dumps({"type": "wheelEvent", "x": 10, "y": 20, "deltaX": 0, "deltaY": 1})])

    await cdp_input._run_input_loop(websocket, channel, input_session, "browser_session_id", "pbs_test")

    assert websocket.close_calls == [(4411, "dispatch_failed")]


class _ScriptedWebSocket(_FakeWebSocket):
    """Hands over messages as the test pushes them; None disconnects."""

    def __init__(self) -> None:
        super().__init__([])
        self.queue: asyncio.Queue[str | None] = asyncio.Queue()

    async def receive_text(self) -> str:
        raw = await self.queue.get()
        if raw is None:
            raise WebSocketDisconnect()
        return raw


@pytest.mark.asyncio
@requires_full_chromium
@pytest.mark.skipif(
    sys.platform != "linux", reason="macOS draws a <select> list as a native menu CDP keys cannot reach"
)
async def test_live_view_select_picks_are_recorded_and_a_secret_pick_is_cleared() -> None:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, channel="chromium")
        try:
            context = await browser.new_context()
            page = await context.new_page()
            await page.set_content(
                """
                <label for="who">I am</label>
                <select id="who"><option value="">Select one</option><option>Listed</option>
                  <option disabled>Nobody</option><option style="display: none">Hidden</option>
                  <option>Family</option><option>Other</option></select>
                <label for="exp">Expiration month</label>
                <select id="exp" autocomplete="cc-exp-month"><option value="">MM</option><option>01</option></select>
                <label for="color">Color</label>
                <select id="color"><option>Red</option><option>Blue</option></select>
                <select id="blocked" onmousedown="event.preventDefault()"><option>Never listed</option></select>
                """
            )
            tap = PageTap(context)
            await tap.start([page])
            cdp_session = await context.new_cdp_session(page)
            websocket = _ScriptedWebSocket()
            loop_task = asyncio.create_task(
                cdp_input._run_input_loop(
                    websocket,
                    SimpleNamespace(interactor="user", client_id="c1"),
                    _FakeInputSession(cdp_session, page),  # type: ignore[arg-type]
                    "browser_session_id",
                    "pbs_test",
                )
            )

            async def press(selector: str) -> None:
                box = await page.locator(selector).bounding_box()
                assert box is not None
                for event_type in ("mousePressed", "mouseReleased"):
                    await websocket.queue.put(
                        json.dumps(
                            {
                                "type": "mouseEvent",
                                "eventType": event_type,
                                "x": box["x"] + 5,
                                "y": box["y"] + box["height"] / 2,
                                "button": "left",
                                "clickCount": 1,
                            }
                        )
                    )

            async def open_list(selector: str) -> dict:
                await press(selector)
                async with asyncio.timeout(10):
                    while not any(message.get("kind") == "selectPopup" for message in websocket.sent_json):
                        await asyncio.sleep(0.05)
                return websocket.sent_json.pop()

            async def settle(selector: str, value: str) -> None:
                async with asyncio.timeout(10):
                    while await page.locator(selector).input_value() != value:
                        await asyncio.sleep(0.05)

            listed = await open_list("#who")
            assert [option["label"] for option in listed["options"]] == [
                "Select one",
                "Listed",
                "Nobody",
                "Family",
                "Other",
            ]
            await websocket.queue.put(json.dumps({"type": "selectOption", "index": 4}))
            await settle("#who", "Family")

            await open_list("#exp")
            await websocket.queue.put(json.dumps({"type": "selectOption", "index": 1}))
            await settle("#exp", "01")

            # Chrome closes a list at once in a background tab, so the press has to bring the tab forward.
            other_page = await context.new_page()
            await other_page.bring_to_front()
            with capture_logs() as logs:
                await open_list("#color")
                await websocket.queue.put(json.dumps({"type": "selectOption", "index": 1}))
                await settle("#color", "Blue")

                await press("#blocked")
                async with asyncio.timeout(10):
                    while not any(entry["event"] == "CDP input: select list not mirrored" for entry in logs):
                        await asyncio.sleep(0.05)
            # Whole lines are compared: option text, the page address and the pick must stay out of them.
            assert [entry for entry in logs if entry["event"].startswith("CDP input: select list")] == [
                {"event": "CDP input: select list mirrored", "log_level": "info", "browser_session_id": "pbs_test"},
                {
                    "event": "CDP input: select list not mirrored",
                    "log_level": "info",
                    "browser_session_id": "pbs_test",
                    "open_tabs": 2,
                    "brought_to_front": True,
                    "reason": "list_not_open",
                },
            ]

            await open_list("#color")
            await websocket.queue.put(json.dumps({"type": "selectDismiss"}))
            await websocket.queue.put(None)
            await loop_task
            assert not await page.evaluate("document.querySelector('#color').matches(':open')")
            assert await page.locator("#color").input_value() == "Blue"

            await tap.flush()
            payloads = [event.payload for event in tap.drain_events()]
            assert any(
                payload.get("kind") == "select"
                and payload.get("selector") == "#who"
                and payload.get("value") == "Family"
                for payload in payloads
            )
            assert any(
                payload.get("kind") == "secret_select" and payload.get("selector") == "#exp" for payload in payloads
            )
            await tap.stop()
            assert await page.locator("#exp").input_value() == ""
        finally:
            await browser.close()

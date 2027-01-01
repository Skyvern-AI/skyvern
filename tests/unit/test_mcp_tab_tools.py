"""Tests for MCP tab management tools."""

from __future__ import annotations

import asyncio
import socket
import time
from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from skyvern.browser_extension.cdp_adapter import ExtensionCdpAdapter
from skyvern.browser_extension.errors import ExtensionRequestError
from skyvern.browser_extension.runtime import BrowserExtensionRuntime
from skyvern.cli.core import ember_sessions, session_manager
from skyvern.cli.core.browser_ops import NavigateResult
from skyvern.cli.core.result import BrowserContext
from skyvern.cli.core.session_manager import SessionState
from skyvern.cli.mcp_tools import browser as mcp_browser
from skyvern.cli.mcp_tools import tabs as mcp_tabs
from skyvern.forge import app
from skyvern.forge.sdk.cache.factory import CacheFactory
from skyvern.forge.sdk.cache.local import LocalCache
from skyvern.forge.sdk.db.models import PersistentBrowserSessionModel
from skyvern.forge.sdk.db.repositories.browser_sessions import BrowserSessionsRepository
from skyvern.webeye import action_deadline
from tests.unit._mcp_browser_fakes import EventTabPage, RecordingTabRelay


def _make_mock_page(url: str = "https://example.com", title: str = "Example", *, closed: bool = False) -> MagicMock:
    """Create a mock Playwright Page with common attributes."""
    page = MagicMock()
    page.url = url
    page.title = AsyncMock(return_value=title)
    page.is_closed.return_value = closed
    page.close = AsyncMock()
    page.bring_to_front = AsyncMock()
    page.goto = AsyncMock(return_value=None)
    page.wait_for_load_state = AsyncMock()
    return page


def _make_mock_browser(*pages: MagicMock) -> MagicMock:
    """Create a mock SkyvernBrowser with given pages."""
    browser = MagicMock()
    browser._browser_context = MagicMock()
    browser._browser_context.pages = list(pages)
    browser._browser_context.new_page = AsyncMock()
    browser._browser_context.on = MagicMock()
    return browser


def _make_session_state(browser: MagicMock | None = None) -> SessionState:
    """Create a SessionState retained by a caller, as the stdio/global and copilot paths do."""
    state = SessionState()
    state.browser = browser
    state.tab_state_persists = True
    return state


def _patch_get_page(monkeypatch: pytest.MonkeyPatch, page: MagicMock, ctx: BrowserContext) -> AsyncMock:
    """Patch page and browser resolution for tests that use a retained session."""
    skyvern_page = SimpleNamespace(page=page)
    mock = AsyncMock(return_value=(skyvern_page, ctx))
    monkeypatch.setattr(mcp_tabs, "get_page", mock)

    async def _resolve_browser(**_kwargs: object) -> tuple[MagicMock, BrowserContext]:
        state = mcp_tabs.get_current_session()
        return state.browser or MagicMock(), ctx

    monkeypatch.setattr(mcp_tabs, "resolve_browser", _resolve_browser)
    return mock


def _patch_session(monkeypatch: pytest.MonkeyPatch, state: SessionState) -> MagicMock:
    mock = MagicMock(return_value=state)
    monkeypatch.setattr(mcp_tabs, "get_current_session", mock)
    return mock


@pytest.fixture
def public_dns_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    def resolves_to_public(host: str, port: int | None, *args: object, **kwargs: object) -> list[object]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", port or 0))]

    monkeypatch.setattr("skyvern.utils.url_validators.socket.getaddrinfo", resolves_to_public)


# ═══════════════════════════════════════════════════
# skyvern_tab_list
# ═══════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_tab_list_returns_all_tabs(monkeypatch: pytest.MonkeyPatch) -> None:
    page_a = _make_mock_page("https://a.com", "Page A")
    page_b = _make_mock_page("https://b.com", "Page B")
    browser = _make_mock_browser(page_a, page_b)

    ctx = BrowserContext(mode="local")
    _patch_get_page(monkeypatch, page_a, ctx)

    state = _make_session_state(browser)
    state._active_page = page_a
    _patch_session(monkeypatch, state)

    result = await mcp_tabs.skyvern_tab_list()

    assert result["ok"] is True
    tabs = result["data"]["tabs"]
    assert len(tabs) == 2
    assert tabs[0]["url"] == "https://a.com"
    assert tabs[0]["is_active"] is True
    assert tabs[1]["url"] == "https://b.com"
    assert tabs[1]["is_active"] is False
    assert "debugger_attached" not in tabs[0]
    assert "browser_tab_id" not in tabs[0]
    assert result["data"]["count"] == 2


@pytest.mark.asyncio
async def test_tab_list_prefers_implicit_page_over_newer_popup(monkeypatch: pytest.MonkeyPatch) -> None:
    page_a = _make_mock_page("https://a.com", "A")
    popup_b = _make_mock_page("https://b.com", "B")
    popup_c = _make_mock_page("https://c.com", "C")
    browser = _make_mock_browser(page_a, popup_b, popup_c)

    ctx = BrowserContext(mode="local")
    _patch_get_page(monkeypatch, page_a, ctx)
    state = _make_session_state(browser)
    state._active_page = None
    state._implicit_page = page_a
    _patch_session(monkeypatch, state)

    result = await mcp_tabs.skyvern_tab_list()

    assert result["ok"] is True
    assert result["data"]["active_tab_id"] == str(id(page_a))
    assert [tab["is_active"] for tab in result["data"]["tabs"]] == [True, False, False]


@pytest.mark.asyncio
async def test_tab_list_falls_back_when_implicit_page_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    closed_page = _make_mock_page("https://closed.example", "Closed", closed=True)
    remaining_page = _make_mock_page("https://remaining.example", "Remaining")
    browser = _make_mock_browser(closed_page, remaining_page)

    ctx = BrowserContext(mode="local")
    monkeypatch.setattr(mcp_tabs, "resolve_browser", AsyncMock(return_value=(browser, ctx)))
    monkeypatch.setattr(mcp_tabs, "ensure_browser_hooks", MagicMock())
    state = _make_session_state(browser)
    state._implicit_page = closed_page
    _patch_session(monkeypatch, state)

    result = await mcp_tabs.skyvern_tab_list()

    assert result["ok"] is True
    assert result["data"]["active_tab_id"] == str(id(remaining_page))
    assert result["data"]["tabs"][0]["is_active"] is False
    assert result["data"]["tabs"][1]["is_active"] is True


@pytest.mark.asyncio
async def test_tab_list_pins_newest_page_when_no_selection_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    page_a = _make_mock_page("https://a.com", "A")
    page_b = _make_mock_page("https://b.com", "B")
    popup_c = _make_mock_page("https://c.com", "C")
    browser = _make_mock_browser(page_a, page_b)
    ctx = BrowserContext(mode="local")
    state = _make_session_state(browser)
    _patch_session(monkeypatch, state)
    monkeypatch.setattr(mcp_tabs, "resolve_browser", AsyncMock(return_value=(browser, ctx)))
    monkeypatch.setattr(mcp_tabs, "ensure_browser_hooks", MagicMock())

    listed = await mcp_tabs.skyvern_tab_list()

    assert listed["ok"] is True
    assert listed["data"]["active_tab_id"] == str(id(page_b))
    assert state._implicit_page is page_b

    browser._browser_context.pages.append(popup_c)
    page_b_wrapper = SimpleNamespace(page=page_b)
    browser.get_page_for = AsyncMock(return_value=page_b_wrapper)
    browser.get_working_page = AsyncMock(return_value=SimpleNamespace(page=popup_c))
    monkeypatch.setattr(session_manager, "resolve_browser", AsyncMock(return_value=(browser, ctx)))
    monkeypatch.setattr(session_manager, "get_current_session", lambda: state)
    monkeypatch.setattr(session_manager, "ensure_browser_hooks", MagicMock())

    page, _ = await session_manager.get_page()

    assert page is page_b_wrapper
    browser.get_page_for.assert_awaited_once_with(page_b)
    browser.get_working_page.assert_not_awaited()

    listed_again = await mcp_tabs.skyvern_tab_list()

    assert listed_again["ok"] is True
    assert listed_again["data"]["active_tab_id"] == str(id(page_b))


@pytest.mark.asyncio
async def test_tab_list_preserves_selection_lost_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    page_a = _make_mock_page("https://a.com", "A")
    page_b = _make_mock_page("https://b.com", "B")
    browser = _make_mock_browser(page_a, page_b)
    ctx = BrowserContext(mode="local")
    state = _make_session_state(browser)
    state.selection_lost = True
    _patch_session(monkeypatch, state)
    monkeypatch.setattr(mcp_tabs, "resolve_browser", AsyncMock(return_value=(browser, ctx)))
    monkeypatch.setattr(mcp_tabs, "ensure_browser_hooks", MagicMock())

    result = await mcp_tabs.skyvern_tab_list()

    assert result["ok"] is True
    assert result["data"]["active_tab_id"] is None
    assert state.selection_lost is True
    assert state._implicit_page is None


@pytest.mark.asyncio
async def test_tab_list_answers_within_its_bound_when_a_page_title_hangs(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _never_returns() -> str:
        await asyncio.sleep(3600)
        return "Slow"

    hanging = _make_mock_page("https://slow.com", "Slow")
    hanging.title = _never_returns
    browser = _make_mock_browser(hanging)

    ctx = BrowserContext(mode="local")
    _patch_get_page(monkeypatch, hanging, ctx)
    _patch_session(monkeypatch, _make_session_state(browser))
    monkeypatch.setattr(mcp_tabs, "TAB_TITLE_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(action_deadline, "ACTION_DEADLINE_HEADROOM_MS", 50)

    result = await asyncio.wait_for(mcp_tabs.skyvern_tab_list(), timeout=5)

    assert result["ok"] is True
    assert result["data"]["tabs"][0]["title"] == ""
    assert result["data"]["tabs"][0]["url"] == "https://slow.com"


@pytest.mark.asyncio
async def test_tab_list_spends_one_title_budget_across_all_tabs(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _never_returns() -> str:
        await asyncio.sleep(3600)
        return "Slow"

    pages = [_make_mock_page(f"https://slow{i}.com", "Slow") for i in range(3)]
    for page in pages:
        page.title = _never_returns
    browser = _make_mock_browser(*pages)

    ctx = BrowserContext(mode="local")
    _patch_get_page(monkeypatch, pages[0], ctx)
    _patch_session(monkeypatch, _make_session_state(browser))
    monkeypatch.setattr(mcp_tabs, "TAB_TITLE_TIMEOUT_SECONDS", 10.0)
    monkeypatch.setattr(mcp_tabs, "DEFAULT_ACTION_TIMEOUT_MS", 200)
    monkeypatch.setattr(action_deadline, "ACTION_DEADLINE_HEADROOM_MS", 50)

    loop = asyncio.get_running_loop()
    started = loop.time()
    result = await mcp_tabs.skyvern_tab_list()
    elapsed = loop.time() - started

    assert result["ok"] is True
    assert [tab["title"] for tab in result["data"]["tabs"]] == ["", "", ""]
    assert [tab["url"] for tab in result["data"]["tabs"]] == [f"https://slow{i}.com" for i in range(3)]
    assert elapsed < 2.0


@pytest.mark.asyncio
async def test_tab_list_reports_debugger_attachment_only_in_extension_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    page_a = _make_mock_page("https://a.com", "Page A")
    page_b = _make_mock_page("https://b.com", "Page B")
    browser = _make_mock_browser(page_a, page_b)
    ctx = BrowserContext(mode="extension", can_access_localhost=True)
    _patch_get_page(monkeypatch, page_a, ctx)
    _patch_session(monkeypatch, _make_session_state(browser))

    runtime = MagicMock()
    runtime.page_debugger_attached = AsyncMock(side_effect=[True, False])
    runtime.browser_tab_id = {page_a: 17, page_b: None}.get
    monkeypatch.setattr(mcp_tabs.BrowserExtensionRuntime, "instance", MagicMock(return_value=runtime))

    result = await mcp_tabs.skyvern_tab_list()

    assert result["ok"] is True
    assert [tab["debugger_attached"] for tab in result["data"]["tabs"]] == [True, False]
    assert [tab["browser_tab_id"] for tab in result["data"]["tabs"]] == [17, None]
    assert runtime.page_debugger_attached.await_args_list[0].args == (page_a,)
    assert runtime.page_debugger_attached.await_args_list[1].args == (page_b,)


@pytest.mark.asyncio
async def test_tab_list_no_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(mcp_tabs, "resolve_browser", AsyncMock(side_effect=mcp_tabs.BrowserNotAvailableError()))

    result = await mcp_tabs.skyvern_tab_list()

    assert result["ok"] is False
    assert result["error"]["code"] == "NO_ACTIVE_BROWSER"


@pytest.mark.asyncio
async def test_tab_management_recovers_from_stale_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    selected_page = _make_mock_page("https://selected.example", "Selected", closed=True)
    remaining_page = _make_mock_page("https://remaining.example", "Remaining")
    new_page = _make_mock_page("about:blank", "New tab")
    browser = _make_mock_browser(remaining_page)
    ctx = BrowserContext(mode="local")
    state = _make_session_state(browser)
    state._active_page = selected_page
    state.selection_lost = True
    _patch_session(monkeypatch, state)

    resolve = AsyncMock(return_value=(browser, ctx))
    get_page = AsyncMock(side_effect=AssertionError("tab management must not resolve a page"))
    monkeypatch.setattr(mcp_tabs, "resolve_browser", resolve)
    monkeypatch.setattr(mcp_tabs, "get_page", get_page)

    listed = await mcp_tabs.skyvern_tab_list()

    assert listed["ok"] is True
    assert listed["data"]["active_tab_id"] is None
    assert listed["data"]["tabs"][0]["is_active"] is False
    assert state._active_page is selected_page

    switched = await mcp_tabs.skyvern_tab_switch(tab_id=str(id(remaining_page)))

    assert switched["ok"] is True
    assert state._active_page is remaining_page

    state._active_page = selected_page
    browser._browser_context.new_page = AsyncMock(return_value=new_page)
    browser._browser_context.pages = [remaining_page, new_page]
    created = await mcp_tabs.skyvern_tab_new()

    assert created["ok"] is True
    assert state._active_page is new_page
    assert resolve.await_count == 3
    get_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_tab_close_nonselected_tab_does_not_require_stale_selection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    selected_page = _make_mock_page("https://selected.example", "Selected", closed=True)
    target_page = _make_mock_page("https://target.example", "Target")
    browser = _make_mock_browser(target_page)
    ctx = BrowserContext(mode="local")
    state = _make_session_state(browser)
    state._active_page = selected_page
    state.selection_lost = True
    _patch_session(monkeypatch, state)
    monkeypatch.setattr(mcp_tabs, "resolve_browser", AsyncMock(return_value=(browser, ctx)))
    get_page = AsyncMock(side_effect=AssertionError("non-selected tab close must not resolve a page"))
    monkeypatch.setattr(mcp_tabs, "get_page", get_page)

    def _close_side_effect() -> None:
        browser._browser_context.pages = []

    target_page.close = AsyncMock(side_effect=_close_side_effect)
    result = await mcp_tabs.skyvern_tab_close(tab_id=str(id(target_page)))

    assert result["ok"] is True
    assert result["data"]["closed_tab_id"] == str(id(target_page))
    assert state._active_page is selected_page
    assert state.selection_lost is True
    get_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_tab_tool_preserves_page_selection_lost_error(monkeypatch: pytest.MonkeyPatch) -> None:
    active_page = _make_mock_page(closed=True)
    browser = _make_mock_browser(active_page)
    ctx = BrowserContext(mode="local")
    state = _make_session_state(browser)
    state.context = ctx
    state._active_page = active_page
    monkeypatch.setattr(mcp_tabs, "get_current_session", lambda: state)
    monkeypatch.setattr(session_manager, "get_current_session", lambda: state)
    monkeypatch.setattr(session_manager, "resolve_browser", AsyncMock(return_value=(browser, ctx)))

    result = await mcp_tabs.skyvern_tab_close()

    assert result["ok"] is False
    assert result["error"]["code"] == "PAGE_SELECTION_LOST"
    assert result["error"]["message"] == "The active page is closed or detached"
    assert result["error"]["hint"] == "Call skyvern_tab_list, then skyvern_tab_switch or skyvern_tab_new"


# ═══════════════════════════════════════════════════
# skyvern_tab_new
# ═══════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_tab_new_creates_tab(monkeypatch: pytest.MonkeyPatch) -> None:
    existing_page = _make_mock_page("https://old.com", "Old")
    new_page = _make_mock_page("about:blank", "New Tab")
    browser = _make_mock_browser(existing_page)
    browser._browser_context.new_page = AsyncMock(return_value=new_page)

    ctx = BrowserContext(mode="local")
    _patch_get_page(monkeypatch, existing_page, ctx)

    state = _make_session_state(browser)
    state.selection_lost = True
    _patch_session(monkeypatch, state)

    # After new_page(), browser.pages should include both
    browser._browser_context.pages = [existing_page, new_page]

    result = await mcp_tabs.skyvern_tab_new()

    assert result["ok"] is True
    assert "browser_tab_id" not in result["data"]
    assert result["data"]["is_active"] is True
    assert state._active_page is new_page
    assert state.selection_lost is False
    browser._browser_context.new_page.assert_awaited_once()


@pytest.mark.asyncio
async def test_tab_new_initializes_popup_and_inspection_hooks(monkeypatch: pytest.MonkeyPatch) -> None:
    existing_page = _make_mock_page("https://old.com", "Old")
    new_page = _make_mock_page("about:blank", "New Tab")
    popup = _make_mock_page("https://popup.com", "Popup")
    browser = _make_mock_browser(existing_page)
    browser._browser_context.new_page = AsyncMock(return_value=new_page)

    ctx = BrowserContext(mode="local")
    state = _make_session_state(browser)
    state.context = ctx
    session_manager.set_current_session(state)
    monkeypatch.setattr(mcp_tabs, "resolve_browser", AsyncMock(return_value=(browser, ctx)))
    browser.get_page_for = AsyncMock(return_value=SimpleNamespace(page=new_page))

    result = await mcp_tabs.skyvern_tab_new()

    assert result["ok"] is True
    assert browser._browser_context.on.call_count == 1
    page_event_handler = browser._browser_context.on.call_args.args[1]
    handlers = {call.args[0]: call.args[1] for call in existing_page.on.call_args_list}
    assert {"console", "response", "dialog", "pageerror"} <= handlers.keys()

    handlers["console"](SimpleNamespace(type="warning", text="early console", location={}))
    response = SimpleNamespace(
        url="https://api.example.test/data",
        request=SimpleNamespace(method="GET", timing={}, resource_type="fetch"),
        status=200,
        headers={},
    )
    handlers["response"](response)
    assert any(entry["text"] == "early console" for entry in state.console_messages)
    assert any(entry["url"] == "https://api.example.test/data" for entry in state.network_requests)

    browser._browser_context.pages = [existing_page, new_page, popup]
    page_event_handler(popup)

    waited = await mcp_tabs.skyvern_tab_wait_for_new(timeout_ms=1000)

    assert waited["ok"] is True
    assert waited["data"]["tab_id"] == str(id(popup))


@pytest.mark.asyncio
async def test_tab_new_with_url(monkeypatch: pytest.MonkeyPatch, public_dns_resolver: None) -> None:
    existing_page = _make_mock_page()
    new_page = _make_mock_page("https://target.com", "Target")
    browser = _make_mock_browser(existing_page)
    browser._browser_context.new_page = AsyncMock(return_value=new_page)
    browser._browser_context.pages = [existing_page, new_page]

    ctx = BrowserContext(mode="cloud_session", session_id="pbs_test", can_access_localhost=False)
    _patch_get_page(monkeypatch, existing_page, ctx)

    state = _make_session_state(browser)
    _patch_session(monkeypatch, state)
    do_navigate = AsyncMock(
        return_value=NavigateResult(url="https://target.com/", title="Target", load_state="domcontentloaded")
    )
    monkeypatch.setattr(mcp_tabs, "do_navigate", do_navigate)

    result = await mcp_tabs.skyvern_tab_new(url="https://target.com")

    assert result["ok"] is True
    assert result["data"]["title"] == "Target"
    do_navigate.assert_awaited_once_with(
        new_page,
        "https://target.com/",
        timeout=30000,
        wait_until="domcontentloaded",
        can_access_localhost=False,
        is_localhost_destination=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("url", "can_access_localhost"),
    [
        pytest.param("file:///etc/passwd", False, id="file"),
        pytest.param("http://169.254.169.254/", False, id="metadata"),
        pytest.param("http://10.20.30.40/", False, id="private"),
        pytest.param("http://127.0.0.1:8000/", False, id="loopback"),
        pytest.param("http://127.0.0.2/", False, id="alternate-loopback"),
        pytest.param("http://2130706433/", False, id="integer-loopback"),
        pytest.param("http://169.254.169.254/", True, id="metadata-local-context"),
        pytest.param("http://10.20.30.40/", True, id="private-local-context"),
    ],
)
async def test_tab_new_rejects_unsafe_url_before_opening(
    monkeypatch: pytest.MonkeyPatch, url: str, can_access_localhost: bool
) -> None:
    existing_page = _make_mock_page()
    new_page = _make_mock_page()
    browser = _make_mock_browser(existing_page)
    browser._browser_context.new_page = AsyncMock(return_value=new_page)
    ctx = BrowserContext(
        mode="local" if can_access_localhost else "cloud_session",
        session_id=None if can_access_localhost else "pbs_test",
        can_access_localhost=can_access_localhost,
    )
    _patch_get_page(monkeypatch, existing_page, ctx)
    _patch_session(monkeypatch, _make_session_state(browser))

    result = await mcp_tabs.skyvern_tab_new(url=url)

    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    browser._browser_context.new_page.assert_not_awaited()
    new_page.goto.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["http://localhost:3000/", "http://127.0.0.1:8000/"])
async def test_tab_new_allows_local_url_when_context_permits(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    existing_page = _make_mock_page()
    new_page = _make_mock_page(url, "Local")
    browser = _make_mock_browser(existing_page)
    browser._browser_context.new_page = AsyncMock(return_value=new_page)
    browser._browser_context.pages = [existing_page, new_page]
    ctx = BrowserContext(mode="local", can_access_localhost=True)
    _patch_get_page(monkeypatch, existing_page, ctx)
    _patch_session(monkeypatch, _make_session_state(browser))
    do_navigate = AsyncMock(return_value=NavigateResult(url=url, title="Local", load_state="domcontentloaded"))
    monkeypatch.setattr(mcp_tabs, "do_navigate", do_navigate)

    result = await mcp_tabs.skyvern_tab_new(url=url)

    assert result["ok"] is True
    do_navigate.assert_awaited_once_with(
        new_page,
        url,
        timeout=30000,
        wait_until="domcontentloaded",
        can_access_localhost=True,
        is_localhost_destination=True,
    )


@pytest.mark.asyncio
async def test_tab_new_navigation_failure_retains_new_active_tab(
    monkeypatch: pytest.MonkeyPatch, public_dns_resolver: None
) -> None:
    existing_page = _make_mock_page("https://old.com", "Old")
    new_page = _make_mock_page("about:blank", "New Tab")
    browser = _make_mock_browser(existing_page)
    browser._browser_context.new_page = AsyncMock(return_value=new_page)
    browser._browser_context.pages = [existing_page, new_page]

    ctx = BrowserContext(mode="local")
    _patch_get_page(monkeypatch, existing_page, ctx)

    state = _make_session_state(browser)
    state._active_page = existing_page
    _patch_session(monkeypatch, state)
    monkeypatch.setattr(mcp_tabs, "do_navigate", AsyncMock(side_effect=Exception("Navigation failed")))

    result = await mcp_tabs.skyvern_tab_new(url="https://example.com")

    assert result["ok"] is False
    assert result["error"]["code"] == "ACTION_FAILED"
    assert result["error"]["details"] == {"tab_id": str(id(new_page))}
    assert str(id(new_page)) in result["error"]["hint"]
    assert "remains open and active" in result["error"]["hint"]
    assert state._active_page is new_page
    new_page.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_tab_new_page_creation_failure_restores_previous_tab(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing_page = _make_mock_page("https://old.com", "Old")
    browser = _make_mock_browser(existing_page)
    browser._browser_context.new_page = AsyncMock(side_effect=Exception("creation failed"))

    ctx = BrowserContext(mode="local")
    _patch_get_page(monkeypatch, existing_page, ctx)
    state = _make_session_state(browser)
    state._active_page = existing_page
    _patch_session(monkeypatch, state)

    result = await mcp_tabs.skyvern_tab_new()

    assert result["ok"] is False
    assert result["error"]["code"] == "ACTION_FAILED"
    assert "tab_id" not in result["error"]["details"]
    assert "could not be created" in result["error"]["hint"]
    assert "previous active tab was unchanged" in result["error"]["hint"]
    assert state._active_page is existing_page


@pytest.mark.asyncio
async def test_tab_new_navigation_failure_restores_previous_tab_if_new_tab_closes(
    monkeypatch: pytest.MonkeyPatch, public_dns_resolver: None
) -> None:
    existing_page = _make_mock_page("https://old.com", "Old")
    new_page = _make_mock_page("about:blank", "New Tab", closed=True)
    browser = _make_mock_browser(existing_page)
    browser._browser_context.new_page = AsyncMock(return_value=new_page)
    browser._browser_context.pages = [existing_page]

    ctx = BrowserContext(mode="local")
    _patch_get_page(monkeypatch, existing_page, ctx)
    state = _make_session_state(browser)
    state._active_page = existing_page
    _patch_session(monkeypatch, state)
    monkeypatch.setattr(mcp_tabs, "do_navigate", AsyncMock(side_effect=Exception("Navigation failed")))

    result = await mcp_tabs.skyvern_tab_new(url="https://example.com")

    assert result["ok"] is False
    assert result["error"]["code"] == "ACTION_FAILED"
    assert "tab_id" not in result["error"]["details"]
    assert "closed during navigation" in result["error"]["hint"]
    assert state._active_page is existing_page


@pytest.mark.asyncio
async def test_tab_new_navigation_degradation_is_a_warning(
    monkeypatch: pytest.MonkeyPatch, public_dns_resolver: None
) -> None:
    existing_page = _make_mock_page()
    new_page = _make_mock_page("https://target.com", "Ignored title")
    browser = _make_mock_browser(existing_page)
    browser._browser_context.new_page = AsyncMock(return_value=new_page)
    browser._browser_context.pages = [existing_page, new_page]

    ctx = BrowserContext(mode="local")
    _patch_get_page(monkeypatch, existing_page, ctx)
    _patch_session(monkeypatch, _make_session_state(browser))
    monkeypatch.setattr(
        mcp_tabs,
        "do_navigate",
        AsyncMock(return_value=NavigateResult(url="https://target.com/", title="Target", load_state="commit")),
    )

    result = await mcp_tabs.skyvern_tab_new(url="https://target.com")

    assert result["ok"] is True
    assert result["data"]["url"] == "https://target.com/"
    assert result["data"]["title"] == "Target"
    assert result["warnings"]
    assert "domcontentloaded" in result["warnings"][0]
    assert "commit" in result["warnings"][0]
    new_page.title.assert_not_awaited()


# ═══════════════════════════════════════════════════
# skyvern_tab_switch
# ═══════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_tab_switch_by_tab_id(monkeypatch: pytest.MonkeyPatch) -> None:
    page_a = _make_mock_page("https://a.com", "A")
    page_b = _make_mock_page("https://b.com", "B")
    browser = _make_mock_browser(page_a, page_b)

    ctx = BrowserContext(mode="local")
    _patch_get_page(monkeypatch, page_a, ctx)

    state = _make_session_state(browser)
    _patch_session(monkeypatch, state)

    target_id = str(id(page_b))
    state._implicit_page = page_a
    state.selection_lost = True
    result = await mcp_tabs.skyvern_tab_switch(tab_id=target_id)

    assert result["ok"] is True
    assert result["data"]["tab_id"] == target_id
    assert result["data"]["is_active"] is True
    assert state._active_page is page_b
    assert state._implicit_page is None
    assert state.selection_lost is False


@pytest.mark.asyncio
async def test_tab_switch_by_index(monkeypatch: pytest.MonkeyPatch) -> None:
    page_a = _make_mock_page("https://a.com", "A")
    page_b = _make_mock_page("https://b.com", "B")
    browser = _make_mock_browser(page_a, page_b)

    ctx = BrowserContext(mode="local")
    _patch_get_page(monkeypatch, page_a, ctx)

    state = _make_session_state(browser)
    _patch_session(monkeypatch, state)

    result = await mcp_tabs.skyvern_tab_switch(index=1)

    assert result["ok"] is True
    assert state._active_page is page_b


@pytest.mark.asyncio
async def test_tab_switch_no_args(monkeypatch: pytest.MonkeyPatch) -> None:
    """Preflight: must provide tab_id or index."""
    get_page = AsyncMock(side_effect=AssertionError("should not be called"))
    monkeypatch.setattr(mcp_tabs, "get_page", get_page)

    result = await mcp_tabs.skyvern_tab_switch()

    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    get_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_tab_switch_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    page_a = _make_mock_page()
    browser = _make_mock_browser(page_a)

    ctx = BrowserContext(mode="local")
    _patch_get_page(monkeypatch, page_a, ctx)

    state = _make_session_state(browser)
    _patch_session(monkeypatch, state)

    active_before = state._active_page
    result = await mcp_tabs.skyvern_tab_switch(tab_id="nonexistent")

    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert state._active_page is active_before


# ═══════════════════════════════════════════════════
# skyvern_tab_close
# ═══════════════════════════════════════════════════

_CLOSE_ORDERS = ("early", "late", "kept", "during_write_late_detach", "during_write", "denied")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        *_CLOSE_ORDERS,
        "missing_unshared",
        "missing_detached",
        "missing_disconnect",
        "missing_closed",
        "response_first",
        "close_first",
        "reshare_pending",
        "reshare_answered",
        "reshare_timeout",
        "switch",
        "concurrent_close",
        "concurrent_close_failed",
        "concurrent_kept",
        "closed_then_failed",
        "DEBUGGER_DETACHED",
        "TAB_NOT_SCOPED",
        "TAB_NOT_FOUND",
        "deadline",
        "failed",
    ],
)
@pytest.mark.parametrize("broker", [True, False], ids=["broker", "legacy"])
async def test_tab_close_extension_reports_kept_tab(
    monkeypatch: pytest.MonkeyPatch, scenario: str, broker: bool
) -> None:
    """A detach response or page closure alone cannot confirm that the user keeps the tab."""
    relay = RecordingTabRelay()
    runtime = await relay.install(monkeypatch, broker=broker)
    target, sibling = EventTabPage(17), EventTabPage(42)
    hand_back = scenario not in _CLOSE_ORDERS and not scenario.startswith("missing_")
    browser = _make_mock_browser()
    pages = browser._browser_context.pages
    pages.extend([target, sibling] if hand_back else [target])
    target.once("close", pages.remove)
    runtime._page_target_ids[target] = "tab-17"
    runtime._page_target_ids[sibling] = "tab-42"
    ctx = BrowserContext(mode="extension")
    state = _make_session_state(browser)
    state.context = ctx
    state._active_page = sibling if scenario == "response_first" else target
    state._working_frame = MagicMock()
    if not hand_back:
        state._hooked_page_ids.add(id(target))
    _patch_session(monkeypatch, state)
    monkeypatch.setattr(session_manager, "get_current_session", lambda: state)
    monkeypatch.setattr(mcp_tabs, "resolve_browser", AsyncMock(return_value=(browser, ctx)))
    monkeypatch.setattr(mcp_tabs, "get_page", AsyncMock(return_value=(SimpleNamespace(page=target), ctx)))
    if scenario in ("deadline", "during_write", "denied"):
        monkeypatch.setattr(mcp_tabs, "DEFAULT_ACTION_TIMEOUT_MS", 20)
        monkeypatch.setattr(action_deadline, "ACTION_DEADLINE_HEADROOM_MS", 0)

    async def receive_cdp(payload: dict) -> None:
        if payload["method"] == "Target.detachedFromTarget" and payload["params"]["targetId"] == "tab-17":
            target.emit_close()

    if scenario in _CLOSE_ORDERS or scenario == "missing_closed":
        monkeypatch.setattr(runtime._adapter, "_client_ws", SimpleNamespace(closed=False, send_json=receive_cdp))

    async with asyncio.timeout(2):
        if scenario.startswith("reshare_"):
            previous = EventTabPage(17)
            runtime._page_target_ids[previous] = "tab-17"
            close = asyncio.create_task(runtime.close_page_tab(previous))
            await relay.sent.wait()
            if scenario == "reshare_pending":
                first_response = relay.response
                relay.response = asyncio.get_running_loop().create_future()
                relay.sent.clear()
                second_close = asyncio.create_task(runtime.close_page_tab(previous))
                await relay.sent.wait()
            elif scenario == "reshare_answered":
                relay.response.set_result({"kept": True})
                assert await close == {"kept": True}
                await relay.on_event("scope.tabAdded", {"tabId": 17})
            assert await runtime.hand_back_page_tab(previous) == "close_requested"
            await relay.on_event("scope.tabRemoved", {"tabId": 17, "reason": "unshared"})
            previous.emit_close()
            await relay.on_event("scope.tabAdded", {"tabId": 17, "origin": "shared"})
            if scenario == "reshare_pending":
                assert await runtime.hand_back_page_tab(target) == "close_requested"
                relay.response.set_result({"kept": True})
                assert await second_close == {"kept": True}
                assert await runtime.hand_back_page_tab(target) == "close_requested"
                first_response.set_result({"kept": True})
                assert await close == {"kept": True}
            elif scenario == "reshare_timeout":
                relay.response.set_exception(ExtensionRequestError("INTERNAL", "request timed out"))
                with pytest.raises(ExtensionRequestError):
                    await close
                await relay.on_disconnect()
                await relay.hello("0.2.10")
                assert await runtime.hand_back_page_tab(target) == "close_requested"
                return
            relay.sent.clear()
            relay.requests.clear()
            relay.response = asyncio.get_running_loop().create_future()

        tab_id = str(id(target)) if scenario == "response_first" else None
        task = asyncio.create_task(mcp_tabs.skyvern_tab_close(tab_id=tab_id, hand_back=hand_back))
        await relay.sent.wait()
        op = "debugger.detach" if hand_back else "tabs.remove"
        expected_requests: list[tuple[str, dict[str, object]]] = [(op, {"tabId": 17})]
        concurrent_close = scenario in ("concurrent_close", "concurrent_close_failed", "concurrent_kept")
        if scenario == "switch":
            assert (await mcp_tabs.skyvern_tab_switch(tab_id=str(id(sibling))))["ok"]
            state._working_frame = MagicMock()
            session_manager.replace_session_ref_map({"e1": {"selector": "#sibling"}})
        elif scenario == "concurrent_kept":
            expected_requests.append(("tabs.remove", {"tabId": 17}))
            detach_response = relay.response
            relay.response = asyncio.get_running_loop().create_future()
            relay.response.set_result({"kept": True})
            assert await runtime.close_page_tab(target) == {"kept": True}
            relay.response = detach_response
        elif concurrent_close:
            adapter = runtime._adapter
            assert isinstance(adapter, ExtensionCdpAdapter)
            args = {"tabId": 17, "method": "Page.close", "params": {}}
            expected_requests.append(("debugger.send", args))
            detach_response = relay.response
            relay.response = asyncio.get_running_loop().create_future()
            relay.response.set_result({})
            await adapter._send_debugger_command(args, generation=None)
            relay.response = detach_response
        # The extension sends both events before its reply. Playwright can deliver the close on either side of it.
        detach_then_close = concurrent_close or scenario in (
            "close_first",
            "closed_then_failed",
            "switch",
            "reshare_pending",
            "reshare_answered",
        )
        if detach_then_close or scenario in ("response_first", "deadline"):
            await relay.emit_detach(17)
        elif scenario == "DEBUGGER_DETACHED":
            await relay.on_event("debugger.detached", {"tabId": 17, "reason": "quarantined"})
        if detach_then_close or scenario == "DEBUGGER_DETACHED":
            target.emit_close()
            await asyncio.sleep(0)
            assert not task.done()
        if scenario in _CLOSE_ORDERS:
            if scenario == "kept":
                await relay.on_event("scope.tabRemoved", {"tabId": 17, "reason": "unshared"})
                await relay.on_event("debugger.detached", {"tabId": 17, "reason": "controllability_lost"})
                relay.response.set_result({"kept": True})
            elif scenario == "late":
                await relay.on_event("scope.tabRemoved", {"tabId": 17, "reason": "closed"})
                relay.response.set_result({})
            else:
                message = (
                    "The requested tab was not found." if scenario == "denied" else "The controlled tab was closed."
                )
                relay.response.set_exception(ExtensionRequestError("TAB_NOT_FOUND", message))
            await relay.response_received.wait()
            if scenario == "early":
                await relay.on_event("scope.tabRemoved", {"tabId": 17, "reason": "closed"})
            if scenario in ("early", "late", "during_write_late_detach"):
                await relay.on_event("debugger.detached", {"tabId": 17, "reason": "target_closed"})
        elif scenario.startswith("missing_"):
            if scenario == "missing_closed":
                await relay.on_event("debugger.detached", {"tabId": 17, "reason": "controllability_lost"})
                assert target.is_closed()
                await relay.on_event("scope.tabRemoved", {"tabId": 17, "reason": "closed"})
            relay.response.set_exception(ExtensionRequestError("TAB_NOT_FOUND", "request failed"))
            await relay.response_received.wait()
            if scenario == "missing_unshared":
                await relay.on_event("debugger.detached", {"tabId": 17, "reason": "controllability_lost"})
                await relay.on_event("scope.tabRemoved", {"tabId": 17, "reason": "unshared"})
                target.emit_close()
            elif scenario == "missing_detached":
                await relay.emit_detach(17)
                target.emit_close()
            elif scenario == "missing_disconnect":
                await relay.on_disconnect()
                target.emit_close()
                await relay.hello("0.2.10")
                await relay.on_event("scope.tabRemoved", {"tabId": 17, "reason": "closed"})
        elif scenario.isupper() or scenario in ("failed", "closed_then_failed", "concurrent_close_failed"):
            code = scenario if scenario.isupper() else "INTERNAL"
            relay.response.set_exception(ExtensionRequestError(code, "request failed"))
        else:
            relay.response.set_result({})
        if scenario == "response_first":
            await asyncio.sleep(0)
            assert not task.done()
            target.emit_close()
        result = await task
        if scenario == "concurrent_close":
            await relay.on_event("scope.tabAdded", {"tabId": 17, "origin": "shared"})
            reshared = EventTabPage(17)
            runtime._page_target_ids[reshared] = "tab-17"
            assert await runtime.hand_back_page_tab(reshared) == "close_requested"

    assert relay.requests == expected_requests
    assert not target.direct_closes
    if scenario in (
        "missing_unshared",
        "missing_detached",
        "missing_disconnect",
        "during_write_late_detach",
        "during_write",
        "denied",
    ):
        assert result["ok"] is False
        if scenario in ("during_write", "denied"):
            assert result["error"]["code"] == "TIMEOUT"
        else:
            assert result["error"]["code"] == "ACTION_FAILED"
            assert "TAB_NOT_FOUND" in result["error"]["message"]
        assert "closed_tab_id" not in (result.get("data") or {})
        return
    if scenario == "switch":
        assert session_manager.get_session_ref("e1") == {"selector": "#sibling"}
    if scenario in ("response_first", "switch"):
        assert state._active_page is sibling and state._working_frame is not None
    elif target.is_closed() or scenario == "kept":
        assert state._active_page is None and state._working_frame is None
    else:
        assert state._active_page is target
    if target.is_closed() or scenario == "kept":
        assert id(target) not in state._hooked_page_ids
        assert id(target) not in state._hooked_handlers_map

    if scenario in ("early", "late", "missing_closed"):
        assert result["ok"] is True
        assert result["data"] == {"closed_tab_id": str(id(target)), "remaining_tabs": 0}
    elif scenario in ("response_first", "close_first", "switch", "reshare_pending", "reshare_answered"):
        assert result["ok"] is True, result.get("error")
        assert result["data"] == {"handed_back_tab_id": str(id(target)), "browser_tab_id": 17, "remaining_tabs": 1}
        listed = await mcp_tabs.skyvern_tab_list()
        assert listed["data"]["active_tab_id"] == str(id(sibling))
        assert [tab["browser_tab_id"] for tab in listed["data"]["tabs"]] == [42]
        switched = await mcp_tabs.skyvern_tab_switch(tab_id=str(id(sibling)))
        assert switched["ok"] and switched["data"]["title"] == sibling.url
    else:
        assert result["ok"] is False
        assert result["error"]["code"] == "ACTION_FAILED"
        assert "closed_tab_id" not in (result.get("data") or {})
        if scenario == "kept":
            assert result["error"]["message"] == (
                f"Tab {id(target)} was not closed: the page asked to keep unsaved changes. "
                "It stays open and is back with the user."
            )
        elif concurrent_close:
            assert result["error"]["message"] == (
                "This session already asked to close this tab, so it cannot be handed back."
            )
        elif scenario in ("closed_then_failed", "DEBUGGER_DETACHED"):
            assert "lost control" in result["error"]["message"]
        elif scenario.startswith("TAB_"):
            assert "no longer under this session's control" in result["error"]["message"]
        else:
            assert "skyvern_tab_list" in result["error"]["message"]


@pytest.mark.asyncio
async def test_tab_close_active_tab(monkeypatch: pytest.MonkeyPatch) -> None:
    page_a = _make_mock_page("https://a.com", "A")
    page_b = _make_mock_page("https://b.com", "B")
    browser = _make_mock_browser(page_a, page_b)

    ctx = BrowserContext(mode="local")
    _patch_get_page(monkeypatch, page_a, ctx)

    state = _make_session_state(browser)
    state._active_page = page_a
    _patch_session(monkeypatch, state)

    # After close, only page_b remains
    def _close_side_effect() -> None:
        browser._browser_context.pages = [page_b]

    page_a.close = AsyncMock(side_effect=_close_side_effect)

    result = await mcp_tabs.skyvern_tab_close()

    assert result["ok"] is True
    assert result["data"]["closed_tab_id"] == str(id(page_a))
    assert result["data"]["remaining_tabs"] == 1
    assert state._active_page is None
    page_a.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_tab_close_non_active_popup_preserves_implicit_page(monkeypatch: pytest.MonkeyPatch) -> None:
    page_a = _make_mock_page("https://a.com", "A")
    popup_b = _make_mock_page("https://b.com", "B")
    popup_c = _make_mock_page("https://c.com", "C")
    browser = _make_mock_browser(page_a, popup_b, popup_c)

    ctx = BrowserContext(mode="local")
    state = _make_session_state(browser)
    state._active_page = None
    state._implicit_page = page_a
    state._working_frame = MagicMock()
    _patch_session(monkeypatch, state)
    monkeypatch.setattr(mcp_tabs, "resolve_browser", AsyncMock(return_value=(browser, ctx)))
    monkeypatch.setattr(mcp_tabs, "ensure_browser_hooks", MagicMock())
    clear = MagicMock()
    monkeypatch.setattr(mcp_tabs, "clear_session_ref_map", clear)

    def _close_side_effect() -> None:
        browser._browser_context.pages = [page_a, popup_b]

    popup_c.close = AsyncMock(side_effect=_close_side_effect)

    result = await mcp_tabs.skyvern_tab_close(tab_id=str(id(popup_c)))

    assert result["ok"] is True
    assert state._implicit_page is page_a
    assert state._working_frame is not None
    clear.assert_not_called()

    page_a_wrapper = SimpleNamespace(page=page_a)
    browser.get_page_for = AsyncMock(return_value=page_a_wrapper)
    browser.get_working_page = AsyncMock(return_value=SimpleNamespace(page=popup_b))
    monkeypatch.setattr(session_manager, "resolve_browser", AsyncMock(return_value=(browser, ctx)))
    monkeypatch.setattr(session_manager, "get_current_session", lambda: state)
    monkeypatch.setattr(session_manager, "ensure_browser_hooks", MagicMock())

    page, _ = await session_manager.get_page()

    assert page is page_a_wrapper
    browser.get_page_for.assert_awaited_once_with(page_a)
    browser.get_working_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_tab_close_clears_implicit_page_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    page_a = _make_mock_page("https://a.com", "A")
    page_b = _make_mock_page("https://b.com", "B")
    browser = _make_mock_browser(page_a, page_b)

    ctx = BrowserContext(mode="local")
    _patch_get_page(monkeypatch, page_a, ctx)

    state = _make_session_state(browser)
    state._implicit_page = page_a
    state._working_frame = MagicMock()
    _patch_session(monkeypatch, state)
    clear = MagicMock()
    monkeypatch.setattr(mcp_tabs, "clear_session_ref_map", clear)

    def _close_side_effect() -> None:
        browser._browser_context.pages = [page_b]

    page_a.close = AsyncMock(side_effect=_close_side_effect)

    result = await mcp_tabs.skyvern_tab_close(tab_id=str(id(page_a)))

    assert result["ok"] is True
    assert state._implicit_page is None
    assert state._working_frame is None
    clear.assert_called_once_with(session_id=None, cdp_url=None)


@pytest.mark.asyncio
async def test_tab_close_by_index(monkeypatch: pytest.MonkeyPatch) -> None:
    page_a = _make_mock_page("https://a.com", "A")
    page_b = _make_mock_page("https://b.com", "B")
    browser = _make_mock_browser(page_a, page_b)

    ctx = BrowserContext(mode="local")
    _patch_get_page(monkeypatch, page_a, ctx)

    state = _make_session_state(browser)
    state._working_frame = MagicMock()
    _patch_session(monkeypatch, state)
    clear = MagicMock()
    monkeypatch.setattr(mcp_tabs, "clear_session_ref_map", clear)

    def _close_side_effect() -> None:
        browser._browser_context.pages = [page_a]

    page_b.close = AsyncMock(side_effect=_close_side_effect)

    result = await mcp_tabs.skyvern_tab_close(index=1)

    assert result["ok"] is True
    assert result["data"]["closed_tab_id"] == str(id(page_b))
    assert result["data"]["remaining_tabs"] == 1
    assert state._working_frame is None
    clear.assert_called_once_with(session_id=None, cdp_url=None)

    listed = await mcp_tabs.skyvern_tab_list()
    assert listed["ok"] is True
    assert listed["data"]["active_tab_id"] == str(id(page_a))
    assert state._working_frame is None


@pytest.mark.asyncio
async def test_tab_close_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    page_a = _make_mock_page()
    browser = _make_mock_browser(page_a)

    ctx = BrowserContext(mode="local")
    _patch_get_page(monkeypatch, page_a, ctx)

    state = _make_session_state(browser)
    _patch_session(monkeypatch, state)

    result = await mcp_tabs.skyvern_tab_close(tab_id="nonexistent")

    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"


# ═══════════════════════════════════════════════════
# skyvern_tab_wait_for_new
# ═══════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_tab_wait_for_new_from_buffer(monkeypatch: pytest.MonkeyPatch) -> None:
    """If a page event is already buffered, return immediately."""
    page_a = _make_mock_page("https://a.com", "A")
    popup = _make_mock_page("https://popup.com", "Popup")
    browser = _make_mock_browser(page_a, popup)

    ctx = BrowserContext(mode="local")
    monkeypatch.setattr(mcp_tabs, "get_page", AsyncMock(return_value=(SimpleNamespace(page=page_a), ctx)))

    state = _make_session_state(browser)
    state._page_events.append(
        {"tab_id": str(id(popup)), "url": "https://popup.com", "timestamp": time.time(), "page": popup}
    )
    _patch_session(monkeypatch, state)

    result = await mcp_tabs.skyvern_tab_wait_for_new()

    assert result["ok"] is True
    assert result["data"]["url"] == "https://popup.com"
    assert result["data"]["is_active"] is False  # Does NOT auto-switch


@pytest.mark.asyncio
async def test_tab_wait_for_new_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    page_a = _make_mock_page("https://a.com", "A")
    browser = _make_mock_browser(page_a)

    ctx = BrowserContext(mode="local")
    monkeypatch.setattr(mcp_tabs, "get_page", AsyncMock(return_value=(SimpleNamespace(page=page_a), ctx)))

    state = _make_session_state(browser)
    _patch_session(monkeypatch, state)

    result = await mcp_tabs.skyvern_tab_wait_for_new(timeout_ms=1000)

    assert result["ok"] is False
    assert result["error"]["code"] == "TIMEOUT"


@pytest.mark.asyncio
async def test_tab_wait_for_new_arrives_async(monkeypatch: pytest.MonkeyPatch) -> None:
    """Page event arrives after we start waiting."""
    page_a = _make_mock_page("https://a.com", "A")
    popup = _make_mock_page("https://popup.com", "Popup")
    browser = _make_mock_browser(page_a)

    ctx = BrowserContext(mode="local")
    monkeypatch.setattr(mcp_tabs, "get_page", AsyncMock(return_value=(SimpleNamespace(page=page_a), ctx)))

    state = _make_session_state(browser)
    _patch_session(monkeypatch, state)

    async def _simulate_popup() -> None:
        await asyncio.sleep(0.2)
        browser._browser_context.pages = [page_a, popup]
        state._page_events.append(
            {"tab_id": str(id(popup)), "url": "https://popup.com", "timestamp": time.time(), "page": popup}
        )
        state._page_event_signal.set()

    asyncio.create_task(_simulate_popup())

    result = await mcp_tabs.skyvern_tab_wait_for_new(timeout_ms=5000)

    assert result["ok"] is True
    assert result["data"]["url"] == "https://popup.com"


# ═══════════════════════════════════════════════════
# Multi-page inspection hooks
# ═══════════════════════════════════════════════════


# ═══════════════════════════════════════════════════
# SessionState active page tracking
# ═══════════════════════════════════════════════════


# ═══════════════════════════════════════════════════
# Tab resolution helper
# ═══════════════════════════════════════════════════


class TestResolveTab:
    @pytest.mark.parametrize("asked", [{"index": 5}, {}])
    def test_resolve_finds_no_tab(self, asked: dict[str, int]) -> None:
        assert mcp_tabs._resolve_tab([_make_mock_page()], **asked) is None


# ═══════════════════════════════════════════════════
# Session-ownership guards
# ═══════════════════════════════════════════════════


class TestTabStatePersistenceGuards:
    """Tab tools that mutate session state refuse a caller whose state dies with the call."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "scenario",
        [
            "switch",
            "close",
            "stateless",
            "local",
            "no_runtime",
            "empty",
            "missing",
            "0.2.9",
            "0.2.10-beta",
            "disconnect",
            "tool",
            "Page.close",
            "Target.closeTarget",
        ],
    )
    async def test_tab_close_rejects_per_request_state(self, monkeypatch: pytest.MonkeyPatch, scenario: str) -> None:
        """An ineligible hand-back must never create, close or detach a tab."""
        if scenario in ("switch", "close"):
            session_manager.set_stateless_http_mode(True)
            _patch_get_page(monkeypatch, _make_mock_page(), BrowserContext(mode="cloud_session", session_id="pbs_req"))
            session_manager.set_current_session(SessionState(browser=MagicMock()))
            if scenario == "switch":
                result = await mcp_tabs.skyvern_tab_switch(tab_id="123")
            else:
                result = await mcp_tabs.skyvern_tab_close()
            assert result["ok"] is False
            assert result["error"]["code"] == "ACTION_FAILED"
            return

        relay = RecordingTabRelay()
        runtime = await relay.install(monkeypatch, broker=scenario not in ("missing", "disconnect"))
        target = EventTabPage(17)
        runtime._page_target_ids[target] = "tab-17"
        browser = _make_mock_browser()
        if scenario != "empty":
            browser._browser_context.pages.append(target)
        state = _make_session_state(browser)
        state.context = BrowserContext(mode="local" if scenario == "local" else "extension")
        state.tab_state_persists = scenario != "stateless"
        _patch_session(monkeypatch, state)
        monkeypatch.setattr(mcp_tabs, "ensure_browser_hooks", lambda browser: None)
        if scenario in ("tool", "Page.close", "Target.closeTarget"):
            relay.response.set_exception(ExtensionRequestError("INTERNAL", "close failed"))
            if scenario == "tool":
                monkeypatch.setattr(mcp_tabs, "resolve_browser", AsyncMock(return_value=(browser, state.context)))
                failed = await mcp_tabs.skyvern_tab_close(index=0)
                assert not failed["ok"] and failed["error"]["code"] == "ACTION_FAILED"
                assert relay.requests == [("tabs.remove", {"tabId": 17})]
            else:
                adapter = runtime._adapter
                assert isinstance(adapter, ExtensionCdpAdapter)
                args = {"tabId": 17, "method": scenario, "params": {}}
                with pytest.raises(ExtensionRequestError):
                    await adapter._send_debugger_command(args, generation=None)
                assert relay.requests == [("debugger.send", args)]
            relay.requests.clear()
            expected = "already asked to close"
        elif scenario in ("local", "no_runtime"):
            if scenario == "no_runtime":
                monkeypatch.setattr(BrowserExtensionRuntime, "_instance", None)
            expected = "only in extension mode"
        elif scenario == "empty":
            expected = "no tab to hand back"
        elif scenario == "stateless":
            expected = "stateless"
        else:
            if scenario == "disconnect":
                await relay.on_disconnect()
            else:
                await relay.hello(None if scenario == "missing" else scenario)
            expected = "older than 0.2.10"

        def unexpected_resolution(**kwargs: object) -> None:
            pytest.fail("hand-back tried to resolve a browser or create a page")

        monkeypatch.setattr(mcp_tabs, "get_page", unexpected_resolution)
        monkeypatch.setattr(mcp_tabs, "resolve_browser", unexpected_resolution)
        browser._browser_context.new_page = unexpected_resolution
        async with asyncio.timeout(2):
            result = await mcp_tabs.skyvern_tab_close(hand_back=True)
        assert result["ok"] is False
        assert expected in result["error"]["message"]
        if scenario in ("local", "no_runtime", "missing", "0.2.9", "0.2.10-beta", "disconnect"):
            assert result["error"]["message"].endswith("This call did not close it.")
        assert relay.requests == [] and not target.direct_closes

    @pytest.mark.asyncio
    async def test_tab_wait_for_new_rejects_per_request_state(self, monkeypatch: pytest.MonkeyPatch) -> None:
        session_manager.set_stateless_http_mode(True)
        _patch_get_page(monkeypatch, _make_mock_page(), BrowserContext(mode="cloud_session", session_id="pbs_req"))
        result = await mcp_tabs.skyvern_tab_wait_for_new()
        assert result["ok"] is False
        assert result["error"]["code"] == "ACTION_FAILED"

    @pytest.mark.asyncio
    async def test_tab_switch_allows_registered_ember_state(self, monkeypatch: pytest.MonkeyPatch) -> None:
        page_a = _make_mock_page("https://a.com", "A")
        page_b = _make_mock_page("https://b.com", "B")
        owned = SessionState(browser=_make_mock_browser(page_a, page_b), organization_id="org_tabs")
        session_manager.set_stateless_http_mode(True)
        ember_sessions.register_ember_session("pbs_tabs", owned, organization_id="org_tabs")
        ctx = BrowserContext(mode="cloud_session", session_id="pbs_tabs")

        async def _resolve_browser_installing_registered(
            **_kwargs: object,
        ) -> tuple[MagicMock, BrowserContext]:
            session_manager.set_current_session(owned)
            return owned.browser, ctx

        monkeypatch.setattr(mcp_tabs, "resolve_browser", _resolve_browser_installing_registered)
        try:
            result = await mcp_tabs.skyvern_tab_switch(tab_id=str(id(page_b)))
        finally:
            ember_sessions.unregister_ember_session("pbs_tabs", organization_id="org_tabs")

        assert result["ok"] is True
        assert owned.tab_state_persists is True
        assert owned._active_page is page_b


class _HostedSession:
    """A cloud browser session with its database row. Every hosted call makes a connection of its own to it."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, engine: AsyncEngine) -> None:
        self.openers: dict[str, str | None] = {"tab-9": None}
        self.silent: set[str] = set()
        self.front: list[str] = []
        self.closed: list[str] = []
        self.close_hangs = False
        self.runnable_id: str | None = None
        self.runs_started_in: list[str | None] = []
        self.cache = LocalCache()
        self._rows = async_sessionmaker(engine, expire_on_commit=False)
        self._agent = SimpleNamespace(run_task=self._start_run, login=self._start_run)
        skyvern = SimpleNamespace(connect_to_cloud_browser_session=self._connect)
        monkeypatch.setattr(session_manager, "get_skyvern", lambda: skyvern)
        monkeypatch.setattr(CacheFactory, "get_cache", lambda: self.cache)
        sessions = BrowserSessionsRepository(session_factory=self._rows)
        monkeypatch.setattr(app, "DATABASE", SimpleNamespace(browser_sessions=sessions))
        session_manager.set_stateless_http_mode(True)

    def page(self, tab_id: str) -> MagicMock:
        page = _make_mock_page(f"https://example.com/{tab_id}", tab_id)
        page.bring_to_front = AsyncMock(side_effect=lambda: self.front.append(tab_id))

        async def close() -> None:
            if self.close_hangs:
                await asyncio.Event().wait()
            self.closed.append(tab_id)
            del self.openers[tab_id]
            assert self.openers, "Chrome exits with its last tab"
            page.is_closed.return_value = True

        page.close = close
        answer = {"targetInfo": {"targetId": tab_id, "openerId": self.openers[tab_id]}}
        cdp_session = MagicMock(send=AsyncMock(return_value=answer))
        page.context.new_cdp_session = AsyncMock(
            return_value=cdp_session, side_effect=TimeoutError if tab_id in self.silent else None
        )
        return page

    def _open(self, context: MagicMock) -> MagicMock:
        # Its ID sorts below the ones of all older tabs.
        tab_id = f"tab-0{9 - len(self.openers)}"
        self.openers[tab_id] = None
        context.pages.append(self.page(tab_id))
        return context.pages[-1]

    async def _connect(self, _session_id: str) -> MagicMock:
        # Each connection gets page objects of its own, in the order of Chrome's random tab IDs.
        pages = [self.page(tab_id) for tab_id in sorted(self.openers)]
        browser = _make_mock_browser(*pages)
        browser._runnable_id = self.runnable_id
        for page in pages:
            page.context.pages = browser._browser_context.pages
        browser._browser_context.new_page = AsyncMock(side_effect=lambda: self._open(browser._browser_context))
        browser.browser.close = AsyncMock()
        browser.get_page_for = AsyncMock(side_effect=lambda page: SimpleNamespace(page=page, agent=self._agent))
        browser.get_working_page = AsyncMock(return_value=SimpleNamespace(page=pages[-1], agent=self._agent))
        return browser

    async def _start_run(self, **_arguments: object) -> SimpleNamespace:
        self.runs_started_in.append(await self.recorded_tab())
        return SimpleNamespace(
            run_id="wr_1", status="completed", output=None, failure_reason=None, recording_url=None, app_url=None
        )

    async def create_row(self) -> None:
        async with self._rows() as session:
            session.add(
                PersistentBrowserSessionModel(
                    persistent_browser_session_id="pbs_tabs", organization_id="org_tabs", status="running"
                )
            )
            await session.commit()

    async def recorded_tab(self) -> str | None:
        async with self._rows() as session:
            return await session.scalar(select(PersistentBrowserSessionModel.current_target_id))

    async def end_run_in(self, tab_id: str) -> None:
        async with self._rows() as session:
            await session.execute(update(PersistentBrowserSessionModel).values(current_target_id=tab_id))
            await session.commit()

    async def call(self, tool: Callable[..., Awaitable[Any]], **arguments: Any) -> Any:
        async def scoped() -> Any:
            with session_manager.request_session_scope("org_tabs"):
                async with session_manager.stateless_call_connection_scope():
                    return await tool(session_id="pbs_tabs", **arguments)

        return await asyncio.create_task(scoped())

    async def works_in(self) -> str:
        page, _ = await self.call(session_manager.get_page)
        return page.page.url.rsplit("/", 1)[-1]


@pytest.mark.asyncio
async def test_stateless_call_works_in_the_chosen_tab_else_in_the_newest(
    monkeypatch: pytest.MonkeyPatch, sqlite_engine: AsyncEngine
) -> None:
    """Catches a hosted call or run in a random open tab after a link opened one or the client switched tabs, a call
    that takes the front from a run, and a close that ends the browser with its only tab."""
    session = _HostedSession(monkeypatch, sqlite_engine)
    await session.create_row()

    assert await session.works_in() == "tab-9"
    session.openers["tab-4"] = None
    assert await session.works_in() == "tab-4"

    listed = await session.call(mcp_tabs.skyvern_tab_list)
    assert [tab["tab_id"] for tab in listed["data"]["tabs"]] == ["tab-9", "tab-4"]
    assert await session.recorded_tab() is None
    assert (await session.call(mcp_tabs.skyvern_tab_switch, tab_id="tab-9"))["ok"] is True
    assert await session.recorded_tab() == "tab-9"

    session.openers["tab-2"] = "tab-9"
    await session.end_run_in("tab-2")
    session.front.clear()
    assert await session.works_in() == "tab-9"
    assert session.front == ["tab-9"]
    assert await session.recorded_tab() == "tab-2"
    assert (await session.call(mcp_browser.skyvern_run_task, prompt="Read the title"))["ok"] is True
    await session.end_run_in("tab-2")
    assert (await session.call(mcp_browser.skyvern_login, credential_id="cred_1"))["ok"] is True
    assert session.runs_started_in == ["tab-9", "tab-9"]

    del session.openers["tab-9"]
    session.front.clear()
    assert await session.works_in() == "tab-2"
    assert session.front == ["tab-2"]

    session.runnable_id = "wr_2"
    session.openers["tab-5"] = "tab-2"
    session.front.clear()
    assert await session.works_in() == "tab-5"
    assert (await session.call(mcp_tabs.skyvern_tab_switch, tab_id="tab-2"))["ok"] is True
    assert await session.works_in() == "tab-2"
    assert session.front == []

    for tab_id in list(session.openers):
        assert (await session.call(mcp_tabs.skyvern_tab_close, tab_id=tab_id))["ok"] is True
    assert list(session.openers) == ["tab-08"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_dns")
async def test_stateless_call_that_knows_too_little_keeps_the_tabs(
    monkeypatch: pytest.MonkeyPatch, sqlite_engine: AsyncEngine
) -> None:
    """Catches a hosted call that closes a tab the client does not mean, makes the next one work in an old tab or
    reports a switch that is lost, when a tab or the cache fails, two calls overlap or the connection is lost."""
    session = _HostedSession(monkeypatch, sqlite_engine)
    await session.create_row()
    session.openers["tab-4"] = "tab-9"
    assert await session.works_in() == "tab-4"

    async def names_no_tab() -> bool:
        listed = await session.call(mcp_tabs.skyvern_tab_list)
        switched = await session.call(mcp_tabs.skyvern_tab_switch, index=0)
        closed = await session.call(mcp_tabs.skyvern_tab_close, index=0)
        return [(answer["error"] or {}).get("code") for answer in (listed, switched, closed)] == ["RETRY_LATER"] * 3

    session.silent.add("tab-9")
    assert await names_no_tab()
    session.silent.clear()
    with monkeypatch.context() as broken:
        broken.setattr(session.cache, "get", AsyncMock(side_effect=ConnectionError))
        assert await names_no_tab()
    assert session.closed == [] and await session.recorded_tab() is None
    assert await session.works_in() == "tab-4"

    async def opens_a_tab_while_another_call_sees_one(session_id: str) -> None:
        await session_manager.get_page(session_id=session_id)
        session.openers["tab-8"] = None
        assert await session.works_in() == "tab-8"
        session.openers["tab-1"] = None
        session_manager.get_current_session().browser._browser_context.pages.append(session.page("tab-1"))

    await session.call(opens_a_tab_while_another_call_sees_one)
    assert await session.works_in() == "tab-1"

    async def loses_the_connection(session_id: str) -> None:
        await session_manager.get_page(session_id=session_id)
        for page in session_manager.get_current_session().browser._browser_context.pages:
            page.is_closed.return_value = True

    await session.call(loses_the_connection)
    assert await session.works_in() == "tab-1"

    tabs = list(session.openers)
    with monkeypatch.context() as broken:
        broken.setattr(session.cache, "set", AsyncMock(side_effect=ConnectionError))
        switched = await session.call(mcp_tabs.skyvern_tab_switch, tab_id="tab-9")
        opened = await session.call(mcp_tabs.skyvern_tab_new)
        assert [(answer["error"] or {}).get("code") for answer in (switched, opened)] == ["RETRY_LATER"] * 2
        assert list(session.openers) == tabs
        assert await session.works_in() == "tab-1"
        several = await session.call(mcp_tabs.skyvern_open_tabs, urls=["https://example.com"], screenshot=False)
        assert several["ok"] is True and several["warnings"]
        broken.setattr(mcp_tabs, "_TAB_CLOSE_TIMEOUT_SECONDS", 0.01)
        session.close_hangs = True
        async with asyncio.timeout(5):
            assert (await session.call(mcp_tabs.skyvern_tab_new))["error"]["code"] == "RETRY_LATER"
    opened = await session.call(mcp_tabs.skyvern_tab_new)
    assert await session.works_in() == opened["data"]["tab_id"]

    async def opens_several_while_another_call_switches(session_id: str) -> None:
        await session_manager.get_page(session_id=session_id)
        assert (await session.call(mcp_tabs.skyvern_tab_switch, tab_id="tab-9"))["ok"] is True
        await mcp_tabs.skyvern_open_tabs(urls=["https://example.com"], session_id=session_id, screenshot=False)

    await session.call(opens_several_while_another_call_switches)
    assert await session.works_in() == "tab-9"


# ═══════════════════════════════════════════════════
# skyvern_open_tabs
# ═══════════════════════════════════════════════════


def _patch_open_tabs(monkeypatch: pytest.MonkeyPatch) -> tuple[SessionState, MagicMock]:
    existing_page = _make_mock_page("https://old.com", "Old")
    opened_pages = [_make_mock_page("https://a.com", "A"), _make_mock_page("https://b.com", "B")]
    browser = _make_mock_browser(existing_page, *opened_pages)
    browser._browser_context.new_page = AsyncMock(side_effect=list(opened_pages))

    ctx = BrowserContext(mode="local")
    monkeypatch.setattr(mcp_tabs, "get_page", AsyncMock(return_value=(SimpleNamespace(page=existing_page), ctx)))
    state = _make_session_state(browser)
    state._active_page = existing_page
    _patch_session(monkeypatch, state)
    clear = MagicMock()
    monkeypatch.setattr(mcp_tabs, "clear_session_ref_map", clear)
    return state, clear


@pytest.mark.asyncio
async def test_open_tabs_rejects_invalid_wait_until_before_session(monkeypatch: pytest.MonkeyPatch) -> None:
    get_page = AsyncMock(side_effect=AssertionError("get_page must not run"))
    monkeypatch.setattr(mcp_tabs, "get_page", get_page)

    result = await mcp_tabs.skyvern_open_tabs(urls=["https://example.com"], wait_until="networkidle0")

    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    get_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_open_tabs_rejects_more_than_batch_limit_before_session(monkeypatch: pytest.MonkeyPatch) -> None:
    get_page = AsyncMock(side_effect=AssertionError("get_page must not run"))
    monkeypatch.setattr(mcp_tabs, "get_page", get_page)
    urls = [f"https://example.com/{index}" for index in range(41)]

    result = await mcp_tabs.skyvern_open_tabs(urls=urls, screenshot=False)

    assert result["ok"] is False
    assert result["error"]["code"] == "INVALID_INPUT"
    assert "40" in result["error"]["message"]
    get_page.assert_not_awaited()


@pytest.mark.asyncio
async def test_open_tabs_rejects_localhost_before_creating_page(monkeypatch: pytest.MonkeyPatch) -> None:
    existing_page = _make_mock_page("https://old.example", "Old")
    browser = _make_mock_browser(existing_page)
    context = BrowserContext(mode="cloud_session", session_id="pbs_test", can_access_localhost=False)
    monkeypatch.setattr(
        mcp_tabs,
        "get_page",
        AsyncMock(return_value=(SimpleNamespace(page=existing_page), context)),
    )
    state = _make_session_state(browser)
    state._active_page = existing_page
    _patch_session(monkeypatch, state)

    result = await mcp_tabs.skyvern_open_tabs(urls=["http://localhost:8080/private"], screenshot=False)

    assert result["ok"] is True
    assert result["data"]["opened"] == 0
    assert result["data"]["failed"] == 1
    assert "localhost" in result["data"]["tabs"][0]["error"].lower()
    browser._browser_context.new_page.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_dns")
async def test_open_tabs_keeps_success_when_page_leaves_context_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """A tab that closes after loading must still count as opened."""
    existing_page = _make_mock_page("https://old.example", "Old")
    self_closing_page = _make_mock_page("https://done.example", "Done")
    browser = _make_mock_browser(existing_page)
    browser._browser_context.new_page = AsyncMock(return_value=self_closing_page)
    context = BrowserContext(mode="local")
    monkeypatch.setattr(
        mcp_tabs,
        "get_page",
        AsyncMock(return_value=(SimpleNamespace(page=existing_page), context)),
    )
    state = _make_session_state(browser)
    state._active_page = existing_page
    _patch_session(monkeypatch, state)

    result = await mcp_tabs.skyvern_open_tabs(urls=["https://done.example"], screenshot=False)

    assert result["ok"] is True
    assert result["data"]["opened"] == 1
    assert result["data"]["failed"] == 0
    assert result["data"]["tabs"][0]["index"] == 0
    self_closing_page.close.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_dns")
@pytest.mark.parametrize(("first_url", "first_ok"), [("https://a.com", True), ("http://10.0.0.5/", False)])
async def test_open_tabs_clears_the_ref_map_when_it_moves_the_active_tab(
    monkeypatch: pytest.MonkeyPatch, first_url: str, first_ok: bool
) -> None:
    """A refused tab must not prevent the next tab from opening with fresh element references."""
    state, clear = _patch_open_tabs(monkeypatch)
    state.selection_lost = True

    result = await mcp_tabs.skyvern_open_tabs(urls=[first_url, "https://b.com"], screenshot=False, set_active_last=True)

    assert result["ok"] is True, result
    assert [tab["ok"] for tab in result["data"]["tabs"]] == [first_ok, True]
    assert state._active_page is not None
    assert state._active_page.url == "https://b.com"
    assert state.selection_lost is False
    clear.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_dns")
async def test_open_tabs_clears_lost_selection_when_active_tab_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opening a new active tab must clear the previous tab's lost selection."""
    state, _ = _patch_open_tabs(monkeypatch)
    state.selection_lost = True

    result = await mcp_tabs.skyvern_open_tabs(urls=["https://a.com"], screenshot=False, set_active_last=True)

    assert result["ok"] is True
    assert state.selection_lost is False
    assert state._active_page.url == "https://a.com"
    assert state._implicit_page is None


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_dns")
async def test_open_tabs_keeps_lost_selection_when_every_navigation_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed batch must not clear a lost selection."""
    state, _ = _patch_open_tabs(monkeypatch)
    for page in state.browser._browser_context.pages[1:]:
        page.goto.side_effect = RuntimeError("navigation failed")
    state.selection_lost = True

    result = await mcp_tabs.skyvern_open_tabs(
        urls=["https://a.com", "https://b.com"], screenshot=False, set_active_last=True
    )

    assert result["ok"] is True
    assert result["data"]["opened"] == 0
    assert state.selection_lost is True


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_dns")
async def test_open_tabs_closes_page_when_navigation_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failed navigation must not leave an empty tab open."""
    existing_page = _make_mock_page("https://old.com", "Old")
    failed_page = _make_mock_page("https://failed.example", "Failed")
    failed_page.goto.side_effect = RuntimeError("navigation failed")
    browser = _make_mock_browser(existing_page, failed_page)
    browser._browser_context.new_page = AsyncMock(return_value=failed_page)
    ctx = BrowserContext(mode="local")
    monkeypatch.setattr(
        mcp_tabs,
        "get_page",
        AsyncMock(return_value=(SimpleNamespace(page=existing_page), ctx)),
    )
    state = _make_session_state(browser)
    state._active_page = existing_page
    _patch_session(monkeypatch, state)

    result = await mcp_tabs.skyvern_open_tabs(urls=["https://failed.example"], screenshot=False)

    assert result["ok"] is True
    assert result["data"]["opened"] == 0
    assert result["data"]["failed"] == 1
    failed_page.close.assert_awaited_once()
    assert state._active_page is existing_page


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_dns")
async def test_open_tabs_does_not_screenshot_preexisting_tab_when_every_navigation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed batch must not return a screenshot of the previous tab."""
    existing_page = _make_mock_page("https://old.example", "Old")
    failed_page = _make_mock_page("https://failed.example", "Failed")
    failed_page.goto.side_effect = RuntimeError("navigation failed")
    browser = _make_mock_browser(existing_page, failed_page)
    browser._browser_context.new_page = AsyncMock(return_value=failed_page)
    ctx = BrowserContext(mode="local")
    monkeypatch.setattr(
        mcp_tabs,
        "get_page",
        AsyncMock(return_value=(SimpleNamespace(page=existing_page), ctx)),
    )
    state = _make_session_state(browser)
    state._active_page = existing_page
    _patch_session(monkeypatch, state)
    screenshot = AsyncMock()
    monkeypatch.setattr(mcp_tabs, "do_screenshot", screenshot)

    result = await mcp_tabs.skyvern_open_tabs(urls=["https://failed.example"], screenshot=True)

    assert result["ok"] is True
    assert result["data"]["path"] is None
    assert result["artifacts"] == []
    screenshot.assert_not_awaited()

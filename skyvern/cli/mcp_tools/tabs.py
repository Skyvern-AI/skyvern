"""MCP tools for browser tab management.

Provides tools to list, create, switch, close, and wait for browser tabs.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Annotated, Any

import structlog
from pydantic import BaseModel, Field

from skyvern.browser_extension.errors import ExtensionRequestError
from skyvern.browser_extension.runtime import BrowserExtensionRuntime
from skyvern.cli.core.browser_ops import do_navigate, do_screenshot
from skyvern.cli.core.guards import GuardError, validate_wait_until
from skyvern.cli.core.js_dispatch import under_action_deadline
from skyvern.cli.core.localhost import is_localhost_url
from skyvern.cli.core.result import BrowserContext
from skyvern.cli.core.session_manager import BrowserPageSelectionLostError, SessionState, reconcile_extension_selection
from skyvern.config import settings
from skyvern.exceptions import ActionDeadlineExceeded, BlockedHost, SkyvernHTTPException
from skyvern.utils.url_validators import validate_fetch_url

from ._common import ErrorCode, Timer, make_error, make_result, save_artifact
from ._element_state import DEFAULT_ACTION_TIMEOUT_MS, action_deadline_error
from ._session import (
    BrowserNotAvailableError,
    clear_session_ref_map,
    ensure_browser_hooks,
    get_current_session,
    get_page,
    no_browser_error,
    resolve_browser,
)
from .browser import _must_reject_localhost_url

LOG = structlog.get_logger(__name__)

if TYPE_CHECKING:
    from playwright.async_api import Page

    from skyvern.library.skyvern_browser import SkyvernBrowser

_MAX_OPEN_TABS_PER_CALL = 40
TAB_TITLE_TIMEOUT_SECONDS = 5.0
_TAB_CLOSE_TIMEOUT_SECONDS = 2.0
_STATELESS_TAB_MSG = (
    "In stateless HTTP mode, tabs can be switched and closed only in a cloud browser session (session_id), "
    "and skyvern_tab_wait_for_new is not supported."
)
_STATELESS_TAB_HINT = "Connect via stdio transport: `skyvern mcp` (default)."


class TabInfo(BaseModel):
    """Typed descriptor for a browser tab.

    NOTE: In a stateless call tab_id is Chrome's own ID. Elsewhere it is id(page), which can be reused
    after GC; a UUID-based tab ID scheme is planned as a follow-up to eliminate this class of issue.
    """

    tab_id: str
    index: int
    url: str
    title: str = ""
    is_active: bool


def _tab_id(page: Any) -> str:
    tabs = get_current_session().stored_tabs
    return (tabs.id_of(page) if tabs is not None else None) or str(id(page))


async def _open_tabs(state: SessionState, browser: SkyvernBrowser) -> list[Page]:
    """The open tabs in the order of their index. A stateless call has to ask the browser for it."""
    pages = browser._browser_context.pages
    return pages if state.stored_tabs is None else await state.stored_tabs.oldest_first(pages)


def _retry_later(tool: str, ctx: BrowserContext, message: str) -> dict[str, Any]:
    return make_result(
        tool, ok=False, browser_context=ctx, error=make_error(ErrorCode.RETRY_LATER, message, "Try again.")
    )


def _unread_tabs_error(tool: str, state: SessionState, ctx: BrowserContext) -> dict[str, Any] | None:
    """The answer of a stateless call in which an index could mean another tab than the client thinks."""
    if state.stored_tabs is None or state.stored_tabs.known:
        return None
    return _retry_later(tool, ctx, "The browser's tabs could not be read in time. Nothing was changed.")


async def _keep_choice(state: SessionState, page: Page | None, *, put_back: bool = False) -> bool:
    """Whether the client's next calls work in this tab. Only a stateless call has to store the choice for them."""
    return state.stored_tabs is None or await state.stored_tabs.choose(page, put_back=put_back)


def _tab_info(page: Any, *, index: int, is_active: bool) -> TabInfo:
    """Build a TabInfo from a raw Playwright Page (sync — title left empty)."""
    return TabInfo(
        tab_id=_tab_id(page),
        index=index,
        url=page.url,
        is_active=is_active,
    )


async def _tab_info_with_title(page: Any, *, index: int, is_active: bool) -> TabInfo:
    info = _tab_info(page, index=index, is_active=is_active)
    try:
        async with under_action_deadline(budget_ms=int(TAB_TITLE_TIMEOUT_SECONDS * 1000)):
            info.title = await page.title()
    except Exception:
        pass  # title defaults to ""
    return info


def _resolve_tab(
    pages: list[Any],
    *,
    tab_id: str | None = None,
    index: int | None = None,
) -> Any | None:
    """Find a page by tab_id or index. Returns None if not found or closed."""
    if tab_id is not None:
        for p in pages:
            if _tab_id(p) == tab_id:
                return None if p.is_closed() else p
        return None
    if index is not None:
        if 0 <= index < len(pages):
            p = pages[index]
            return None if p.is_closed() else p
        return None
    return None


def _effective_active_page(state: Any, raw_pages: list[Any]) -> Any | None:
    active_page = state._active_page
    if active_page is not None:
        try:
            if active_page.is_closed() or active_page not in raw_pages:
                return None
        except Exception:
            return None
        return active_page

    implicit_page = state._implicit_page
    if implicit_page is not None:
        try:
            if implicit_page in raw_pages and not implicit_page.is_closed():
                return implicit_page
        except Exception:
            pass

    if state.selection_lost:
        return None
    return raw_pages[-1] if raw_pages else None


async def skyvern_tab_list(
    session_id: Annotated[str | None, Field(description="Browser session ID (pbs_...)")] = None,
    cdp_url: Annotated[str | None, Field(description="CDP WebSocket URL")] = None,
) -> dict[str, Any]:
    """List all open browser tabs with their URLs, titles, and active status.

    Returns an array of tabs, each with tab_id (session-scoped identifier for switching),
    index (position), url, title, and is_active flag. Extension sessions also include
    debugger_attached, the locally known debugger attachment state, and browser_tab_id, Chrome's
    own tab number (null if unknown). Pass tab_id, not browser_tab_id, to other tools.
    """
    try:
        browser, ctx = await resolve_browser(session_id=session_id, cdp_url=cdp_url)
    except BrowserNotAvailableError as exc:
        return make_result("skyvern_tab_list", ok=False, error=no_browser_error(exc))

    ensure_browser_hooks(browser)
    while await reconcile_extension_selection(browser, ctx):
        browser, ctx = await resolve_browser(session_id=session_id, cdp_url=cdp_url)
        ensure_browser_hooks(browser)
    state = get_current_session()
    raw_pages = await _open_tabs(state, browser)
    if (unread := _unread_tabs_error("skyvern_tab_list", state, ctx)) is not None:
        return unread
    active_page = _effective_active_page(state, raw_pages)
    if (
        state._active_page is None
        and state._implicit_page is None
        and not state.selection_lost
        and raw_pages
        and active_page is raw_pages[-1]
    ):
        state._implicit_page = active_page
        if ctx.mode == "extension":
            state._selection_generation += 1

    extension_runtime = None
    if ctx.mode == "extension":
        extension_runtime = BrowserExtensionRuntime.instance()

    infos: list[TabInfo] = []
    try:
        async with under_action_deadline(budget_ms=DEFAULT_ACTION_TIMEOUT_MS):
            for i, p in enumerate(raw_pages):
                infos.append(await _tab_info_with_title(p, index=i, is_active=(p is active_page)))
    except ActionDeadlineExceeded:
        # One list call gets one title budget in total, not one per tab against a dead transport.
        infos.extend(
            _tab_info(p, index=i, is_active=(p is active_page)) for i, p in enumerate(raw_pages) if i >= len(infos)
        )

    tabs = []
    for info, p in zip(infos, raw_pages, strict=True):
        tab = info.model_dump()
        if ctx.mode == "extension":
            tab["debugger_attached"] = (
                await extension_runtime.page_debugger_attached(p) if extension_runtime is not None else False
            )
            tab["browser_tab_id"] = extension_runtime.browser_tab_id(p) if extension_runtime is not None else None
        tabs.append(tab)

    return make_result(
        "skyvern_tab_list",
        browser_context=ctx,
        data={
            "tabs": tabs,
            "count": len(tabs),
            "active_tab_id": _tab_id(active_page) if active_page is not None else None,
        },
    )


async def skyvern_tab_new(
    session_id: Annotated[str | None, Field(description="Browser session ID (pbs_...)")] = None,
    cdp_url: Annotated[str | None, Field(description="CDP WebSocket URL")] = None,
    url: Annotated[
        str | None, Field(description="URL to navigate to in the new tab. Opens about:blank if omitted.")
    ] = None,
) -> dict[str, Any]:
    """Open a new browser tab. Optionally navigate to a URL. The new tab becomes the active tab.

    Use skyvern_tab_switch to go back to a previous tab.
    """
    try:
        browser, ctx = await resolve_browser(session_id=session_id, cdp_url=cdp_url)
    except BrowserNotAvailableError as exc:
        return make_result("skyvern_tab_new", ok=False, error=no_browser_error(exc))

    ensure_browser_hooks(browser)
    state = get_current_session()

    if url:
        allow_localhost = ctx.can_access_localhost is True and is_localhost_url(url)
        try:
            url = await asyncio.to_thread(validate_fetch_url, url)
        except BlockedHost as e:
            if not allow_localhost:
                return make_result(
                    "skyvern_tab_new",
                    ok=False,
                    browser_context=ctx,
                    error=make_error(ErrorCode.INVALID_INPUT, str(e), "Use a public HTTP(S) URL", exc=e),
                )
        except SkyvernHTTPException as e:
            return make_result(
                "skyvern_tab_new",
                ok=False,
                browser_context=ctx,
                error=make_error(ErrorCode.INVALID_INPUT, str(e), "Use a valid public HTTP(S) URL", exc=e),
            )

    prev_active = state._active_page
    prev_implicit_page = state._implicit_page
    prev_selection_lost = state.selection_lost
    new_page = None
    page_created = False
    navigate_result = None
    can_access_localhost = ctx.can_access_localhost is True
    is_localhost_destination = is_localhost_url(url) if url else False
    with Timer() as timer:
        try:
            async with under_action_deadline(budget_ms=DEFAULT_ACTION_TIMEOUT_MS):
                new_page = await browser._browser_context.new_page()
                await _open_tabs(state, browser)
                if ctx.mode == "extension" and (runtime := BrowserExtensionRuntime.instance()) is not None:
                    await runtime.page_target_id(new_page)
            if not await _keep_choice(state, new_page):
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(_TAB_CLOSE_TIMEOUT_SECONDS):
                        await new_page.close()
                outcome = "was closed again" if new_page.is_closed() else "may still be open"
                return _retry_later(
                    "skyvern_tab_new", ctx, f"The new tab could not be made the active one in time and {outcome}."
                )
            page_created = True
            state._active_page = new_page
            state._implicit_page = None
            state._selection_generation += 1
            # New tab has no iframes yet — clear stale frame reference
            state._working_frame = None
            clear_session_ref_map(session_id=ctx.session_id, cdp_url=ctx.cdp_url)
            # Drain the event that _on_new_page() buffered for this explicitly
            # created page, so tab_wait_for_new doesn't return it as a popup.
            state._page_events = deque(
                (e for e in state._page_events if e["page"] is not new_page),
                maxlen=state._page_events.maxlen,
            )
            timer.mark("new_page")

            if url:
                navigate_result = await do_navigate(
                    new_page,
                    url,
                    timeout=30000,
                    wait_until="domcontentloaded",
                    can_access_localhost=can_access_localhost,
                    is_localhost_destination=is_localhost_destination,
                )
                timer.mark("navigate")
        except Exception as e:  # noqa: BLE001
            state._selection_generation += 1
            if not page_created:
                state._active_page = prev_active
                state._implicit_page = prev_implicit_page
                state.selection_lost = prev_selection_lost
                hint = (
                    "The previous active tab was left selected; list the tabs before creating another."
                    if isinstance(e, ActionDeadlineExceeded)
                    else "The new tab could not be created; the previous active tab was unchanged."
                )
                details = None
            elif new_page is not None and not new_page.is_closed() and new_page in browser._browser_context.pages:
                state._active_page = new_page
                state.selection_lost = False
                tab_id = _tab_id(new_page)
                hint = f"Tab {tab_id} remains open and active. Check URL or browser state."
                details = {"tab_id": tab_id}
            elif (
                ctx.mode == "extension"
                and new_page is not None
                and new_page.is_closed()
                and (runtime := BrowserExtensionRuntime.instance()) is not None
                and (target_id := runtime.last_page_target_id(new_page)) is not None
                and (record := runtime.tab_reconnect(target_id)) is not None
                and record.state in {"pending", "done"}
            ):
                state._active_page = new_page
                state.selection_lost = False
                hint = "The tab reconnected during navigation; the next tool call uses the reconnected tab."
                details = {"tab_id": _tab_id(new_page)}
            else:
                state._active_page = prev_active
                state._implicit_page = prev_implicit_page
                state.selection_lost = prev_selection_lost
                hint = "The new tab closed during navigation; the previous active tab was restored."
                details = None
                await _keep_choice(state, prev_active, put_back=True)
            if isinstance(e, ActionDeadlineExceeded):
                return make_result(
                    "skyvern_tab_new",
                    ok=False,
                    browser_context=ctx,
                    timing_ms=timer.timing_ms,
                    error=action_deadline_error(e, details=details, suffix=hint),
                )
            code = ErrorCode.ACTION_FAILED
            if isinstance(e, GuardError):
                code = ErrorCode.INVALID_INPUT
                hint = f"{e.hint}. {hint}"
            return make_result(
                "skyvern_tab_new",
                ok=False,
                browser_context=ctx,
                timing_ms=timer.timing_ms,
                error=make_error(code, str(e), hint, details=details, exc=e),
            )

    pages = await _open_tabs(state, browser)
    state.selection_lost = False
    index = pages.index(new_page) if new_page in pages else len(pages) - 1
    if navigate_result is None:
        tab = (await _tab_info_with_title(new_page, index=index, is_active=True)).model_dump()
    else:
        tab = TabInfo(
            tab_id=_tab_id(new_page),
            index=index,
            url=navigate_result.url,
            title=navigate_result.title,
            is_active=True,
        ).model_dump()
    if ctx.mode == "extension":
        runtime = BrowserExtensionRuntime.instance()
        tab["browser_tab_id"] = runtime.browser_tab_id(new_page) if runtime is not None else None

    warnings = []
    if navigate_result is not None and navigate_result.load_state != "domcontentloaded":
        warnings.append(
            "Navigation succeeded but the page never reached 'domcontentloaded'; "
            f"it settled at '{navigate_result.load_state}'. The page is loaded — retrying the navigation will not help."
        )

    return make_result(
        "skyvern_tab_new",
        browser_context=ctx,
        data=tab,
        warnings=warnings,
        timing_ms=timer.timing_ms,
    )


async def skyvern_open_tabs(
    urls: Annotated[
        list[str],
        Field(
            description=f"URLs to open, each in its own new tab (maximum {_MAX_OPEN_TABS_PER_CALL})",
            max_length=_MAX_OPEN_TABS_PER_CALL,
        ),
    ],
    session_id: Annotated[str | None, Field(description="Browser session ID (pbs_...)")] = None,
    cdp_url: Annotated[str | None, Field(description="CDP WebSocket URL")] = None,
    screenshot: Annotated[bool, Field(description="Capture a screenshot of the last opened tab")] = True,
    wait_until: Annotated[
        str,
        Field(description="Page load state to wait for per tab: load, domcontentloaded, networkidle, commit"),
    ] = "domcontentloaded",
    per_tab_timeout_ms: Annotated[
        int,
        Field(description="Max navigation time per tab in ms", ge=1000, le=60000),
    ] = 15000,
    set_active_last: Annotated[
        bool,
        Field(description="Leave the last opened tab as the active tab; default keeps the previously active tab"),
    ] = False,
) -> dict[str, Any]:
    """Open multiple URLs, each in its own new browser tab, in ONE call.

    Navigates each tab to its URL (waiting for wait_until). Use this to open many
    reference/detail pages at once instead of one skyvern_tab_new per page. Per-tab
    failures are reported without aborting the batch. Optionally screenshots the last
    opened tab. By default the previously active tab stays active; set set_active_last
    to leave the last opened tab focused.
    """
    try:
        validate_wait_until(wait_until)
    except GuardError as e:
        return make_result(
            "skyvern_open_tabs",
            ok=False,
            error=make_error(ErrorCode.INVALID_INPUT, str(e), e.hint, exc=e),
        )

    if len(urls) > _MAX_OPEN_TABS_PER_CALL:
        return make_result(
            "skyvern_open_tabs",
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                f"Cannot open more than {_MAX_OPEN_TABS_PER_CALL} tabs in one call",
                f"Pass at most {_MAX_OPEN_TABS_PER_CALL} URLs; the list is not truncated.",
            ),
        )

    try:
        page, ctx = await get_page(session_id=session_id, cdp_url=cdp_url)
    except BrowserNotAvailableError as exc:
        return make_result("skyvern_open_tabs", ok=False, error=no_browser_error(exc))

    state = get_current_session()
    browser = state.browser
    if browser is None:
        return make_result("skyvern_open_tabs", ok=False, error=no_browser_error())

    if not urls:
        return make_result(
            "skyvern_open_tabs",
            browser_context=ctx,
            data={"requested": 0, "opened": 0, "failed": 0, "tabs": [], "path": None},
        )

    prev_active = page.page
    context = browser._browser_context
    created_pages = []
    opened = []
    last_ok = None

    async def navigate(new_page: Page, url: str) -> None:
        if settings.ENABLE_URL_VALIDATION:
            await do_navigate(
                new_page,
                url,
                timeout=per_tab_timeout_ms,
                wait_until=wait_until,
                can_access_localhost=ctx.can_access_localhost is True,
                is_localhost_destination=is_localhost_url(url),
            )
        else:
            await new_page.goto(url, wait_until=wait_until, timeout=per_tab_timeout_ms)

    for url in urls:
        if _must_reject_localhost_url(ctx, url):
            opened.append(
                {
                    "requested_url": url,
                    "final_url": None,
                    "ok": False,
                    "error": "Cloud browsers cannot reach localhost URLs",
                }
            )
            continue

        new_page = None
        try:
            new_page = await context.new_page()
            created_pages.append(new_page)
            if ctx.mode == "extension" and (runtime := BrowserExtensionRuntime.instance()) is not None:
                async with under_action_deadline(budget_ms=per_tab_timeout_ms):
                    await runtime.page_target_id(new_page)
                    await navigate(new_page, url)
            else:
                await navigate(new_page, url)
            pages = await _open_tabs(state, browser)
            index = pages.index(new_page) if new_page in pages else len(pages) - 1
            tab = await _tab_info_with_title(new_page, index=index, is_active=False)
            opened.append({**tab.model_dump(), "requested_url": url, "ok": True})
            last_ok = new_page
        except Exception as e:
            opened.append(
                {
                    "requested_url": url,
                    "final_url": new_page.url if new_page is not None else None,
                    "ok": False,
                    "error": str(e)[:300],
                }
            )
            if new_page is not None:
                with contextlib.suppress(Exception):
                    await new_page.close()
            LOG.warning("skyvern_open_tabs_tab_failed", url=url, error=str(e))

    # Drain events for explicitly created pages so wait_for_new does not see them as popups.
    created_ids = {id(p) for p in created_pages}
    state._page_events = deque(
        (e for e in state._page_events if id(e["page"]) not in created_ids),
        maxlen=state._page_events.maxlen,
    )

    if set_active_last and last_ok is not None:
        state._active_page = last_ok
        clear_session_ref_map(session_id=ctx.session_id, cdp_url=ctx.cdp_url)
        state.selection_lost = False
        state._implicit_page = None
    elif last_ok is not None:
        state._active_page = prev_active
    state._working_frame = None
    state._selection_generation += 1
    warnings = []
    if last_ok is not None and not await _keep_choice(state, state._active_page, put_back=not set_active_last):
        warnings.append(
            f"Tab {_tab_id(state._active_page)} could not be kept as the active one in time. "
            "Call skyvern_tab_switch with this tab_id before the next browser tool, or it can work in another tab."
        )

    shot_path = None
    artifact = None
    if screenshot and last_ok is not None:
        try:
            await asyncio.sleep(0.3)
            wrapped = await browser.get_page_for(last_ok)
            result = await do_screenshot(wrapped)
            ts = datetime.now(timezone.utc).strftime("%H%M%S_%f")
            artifact = save_artifact(
                result.data,
                kind="screenshot",
                filename=f"open_tabs_{ts}.png",
                mime="image/png",
                session_id=ctx.session_id,
            )
            shot_path = artifact.path if artifact else None
        except Exception as e:
            LOG.warning("skyvern_open_tabs_screenshot_failed", error=str(e), exc_info=True)

    n_ok = sum(1 for o in opened if o.get("ok"))
    data = {"requested": len(urls), "opened": n_ok, "failed": len(urls) - n_ok, "tabs": opened, "path": shot_path}
    artifacts = [artifact] if artifact is not None else None
    return make_result("skyvern_open_tabs", browser_context=ctx, data=data, artifacts=artifacts, warnings=warnings)


async def skyvern_tab_switch(
    session_id: Annotated[str | None, Field(description="Browser session ID (pbs_...)")] = None,
    cdp_url: Annotated[str | None, Field(description="CDP WebSocket URL")] = None,
    tab_id: Annotated[str | None, Field(description="Tab ID from skyvern_tab_list to switch to")] = None,
    index: Annotated[int | None, Field(description="Tab index (0-based) to switch to")] = None,
) -> dict[str, Any]:
    """Switch the active browser tab. All subsequent browser tools will operate on this tab.

    Provide either tab_id (from skyvern_tab_list) or index (0-based position).
    Use skyvern_tab_list first to see available tabs and their IDs.
    """
    if tab_id is None and index is None:
        return make_result(
            "skyvern_tab_switch",
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                "Must provide tab_id or index",
                "Use skyvern_tab_list to see available tabs, then pass tab_id or index",
            ),
        )

    try:
        browser, ctx = await resolve_browser(session_id=session_id, cdp_url=cdp_url)
    except BrowserNotAvailableError as exc:
        return make_result("skyvern_tab_switch", ok=False, error=no_browser_error(exc))

    ensure_browser_hooks(browser)
    state = get_current_session()
    if not state.tab_state_persists and state.stored_tabs is None:
        return make_result(
            "skyvern_tab_switch",
            ok=False,
            browser_context=ctx,
            error=make_error(ErrorCode.ACTION_FAILED, _STATELESS_TAB_MSG, _STATELESS_TAB_HINT),
        )

    raw_pages = await _open_tabs(state, browser)
    if (unread := _unread_tabs_error("skyvern_tab_switch", state, ctx)) is not None:
        return unread
    target = _resolve_tab(raw_pages, tab_id=tab_id, index=index)

    if target is None:
        return make_result(
            "skyvern_tab_switch",
            ok=False,
            browser_context=ctx,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                f"Tab not found: tab_id={tab_id}, index={index}",
                "Use skyvern_tab_list to see available tabs",
            ),
        )

    if not await _keep_choice(state, target):
        return _retry_later(
            "skyvern_tab_switch", ctx, "The switch could not be stored in time. The next call can work in another tab."
        )
    state._active_page = target
    state._implicit_page = None
    state._selection_generation += 1
    state.selection_lost = False
    # Switching tabs invalidates any iframe frame reference from the old tab
    state._working_frame = None
    clear_session_ref_map(session_id=ctx.session_id, cdp_url=ctx.cdp_url)

    # bring_to_front is a no-op in headless but helps in headed mode, and the switch itself is
    # already done, so a browser that never answers it or the title read costs the deadline and
    # nothing else: the tab comes back with an empty title.
    tab_index = raw_pages.index(target) if target in raw_pages else 0
    try:
        async with under_action_deadline(budget_ms=DEFAULT_ACTION_TIMEOUT_MS):
            if ctx.mode == "extension" and (runtime := BrowserExtensionRuntime.instance()) is not None:
                await runtime.page_target_id(target)
            try:
                if state.stored_tabs is None or browser._runnable_id is None:
                    await target.bring_to_front()
            except Exception:
                pass
            tab = await _tab_info_with_title(target, index=tab_index, is_active=True)
    except ActionDeadlineExceeded:
        tab = _tab_info(target, index=tab_index, is_active=True)

    return make_result(
        "skyvern_tab_switch",
        browser_context=ctx,
        data=tab.model_dump(),
    )


async def skyvern_tab_close(
    session_id: Annotated[str | None, Field(description="Browser session ID (pbs_...)")] = None,
    cdp_url: Annotated[str | None, Field(description="CDP WebSocket URL")] = None,
    tab_id: Annotated[str | None, Field(description="Tab ID to close. Closes active tab if omitted.")] = None,
    index: Annotated[int | None, Field(description="Tab index (0-based) to close.")] = None,
    hand_back: Annotated[
        bool,
        Field(
            description=(
                "Extension mode only. Give the tab back to the user instead of closing it: "
                "the tab stays open in Chrome and leaves this session's control."
            )
        ),
    ] = False,
) -> dict[str, Any]:
    """Close a browser tab. Closes the active tab if no tab_id or index is given.

    If the last tab is closed, a new blank tab is created automatically.
    If the active tab is closed, the most recent remaining tab becomes active.
    """
    has_explicit_target = tab_id is not None or index is not None
    page = None
    handback_runtime = None
    if hand_back:
        state = get_current_session()
        browser, ctx = state.browser, state.context
        handback_runtime = BrowserExtensionRuntime.instance()
        if (
            session_id
            or cdp_url
            or ctx is None
            or ctx.mode != "extension"
            or browser is None
            or handback_runtime is None
        ):
            return make_result(
                "skyvern_tab_close",
                ok=False,
                error=make_error(
                    ErrorCode.ACTION_FAILED,
                    "hand_back works only in extension mode, where the tab is in the user's own Chrome. "
                    "This call did not close it.",
                    "",
                ),
            )
    elif not has_explicit_target:
        try:
            page, ctx = await get_page(session_id=session_id, cdp_url=cdp_url)
        except BrowserNotAvailableError as exc:
            return make_result("skyvern_tab_close", ok=False, error=no_browser_error(exc))
        browser = get_current_session().browser
        if browser is None:
            return make_result("skyvern_tab_close", ok=False, error=no_browser_error())
    else:
        try:
            browser, ctx = await resolve_browser(session_id=session_id, cdp_url=cdp_url)
        except BrowserNotAvailableError as exc:
            return make_result("skyvern_tab_close", ok=False, error=no_browser_error(exc))

    ensure_browser_hooks(browser)
    state = get_current_session()
    if not state.tab_state_persists and state.stored_tabs is None:
        return make_result(
            "skyvern_tab_close",
            ok=False,
            browser_context=ctx,
            error=make_error(ErrorCode.ACTION_FAILED, _STATELESS_TAB_MSG, _STATELESS_TAB_HINT),
        )

    raw_pages = await _open_tabs(state, browser)
    if (unread := _unread_tabs_error("skyvern_tab_close", state, ctx)) is not None:
        return unread

    if has_explicit_target:
        target = _resolve_tab(raw_pages, tab_id=tab_id, index=index)
        if target is None:
            # Preserve fail-loud semantics when the caller explicitly targets
            # the selected page, even if it disappeared from the context list.
            selected_target = state._active_page is not None and (
                (tab_id is not None and tab_id == _tab_id(state._active_page))
                or (index is not None and 0 <= index < len(raw_pages) and raw_pages[index] is state._active_page)
            )
            if selected_target and not hand_back:
                try:
                    await get_page(session_id=session_id, cdp_url=cdp_url)
                except BrowserNotAvailableError as exc:
                    return make_result("skyvern_tab_close", ok=False, error=no_browser_error(exc))
            return make_result(
                "skyvern_tab_close",
                ok=False,
                browser_context=ctx,
                error=make_error(
                    ErrorCode.INVALID_INPUT,
                    f"Tab not found: tab_id={tab_id}, index={index}",
                    "Use skyvern_tab_list to see available tabs",
                ),
            )
    elif hand_back:
        if not any(not tab.is_closed() for tab in raw_pages):
            return make_result(
                "skyvern_tab_close",
                ok=False,
                browser_context=ctx,
                error=make_error(ErrorCode.ACTION_FAILED, "There is no tab to hand back.", ""),
            )
        target = _effective_active_page(state, raw_pages)
        selected = state._active_page if state._active_page is not None else state._implicit_page
        if target is None or state.selection_lost or (selected is not None and target is not selected):
            return make_result(
                "skyvern_tab_close",
                ok=False,
                error=no_browser_error(BrowserPageSelectionLostError("The active page is closed or detached")),
            )
    elif page is not None:
        target = page.page  # Close the active tab

    if not hand_back and has_explicit_target and target is state._active_page:
        try:
            page, ctx = await get_page(session_id=session_id, cdp_url=cdp_url)
        except BrowserNotAvailableError as exc:
            return make_result("skyvern_tab_close", ok=False, error=no_browser_error(exc))
        target = page.page

    assert target is not None
    target_id = id(target)
    closed_tab_id = _tab_id(target)
    effective_active_page = _effective_active_page(state, raw_pages)
    closing_active = target is effective_active_page or (page is not None and target is page.page)
    selection_generation = state._selection_generation

    def forget_target(*, release_hooks: bool) -> None:
        selected_now = state._active_page if state._active_page is not None else state._implicit_page
        if selected_now is target or (closing_active and state._selection_generation == selection_generation):
            state._active_page = None
            state._implicit_page = None
            state._selection_generation += 1
            # Closed tab's frame reference is no longer valid
            state._working_frame = None
            clear_session_ref_map(session_id=ctx.session_id, cdp_url=ctx.cdp_url)
        elif state._implicit_page is target:
            state._implicit_page = None
            state._selection_generation += 1
        if release_hooks:
            # Clean up inspection hooks for the closed page
            state._hooked_page_ids.discard(target_id)
            state._hooked_handlers_map.pop(target_id, None)

    if handback_runtime is not None:
        try:
            async with under_action_deadline(budget_ms=DEFAULT_ACTION_TIMEOUT_MS):
                outcome = await handback_runtime.hand_back_page_tab(target)
        except Exception as exc:  # noqa: BLE001 - A failed bridge call cannot confirm the hand-back.
            LOG.warning(
                "browser_extension_handback_failed",
                error_type=type(exc).__name__,
                error_code=exc.code if isinstance(exc, ExtensionRequestError) else None,
            )
            if isinstance(exc, ExtensionRequestError) and exc.code in ("TAB_NOT_SCOPED", "TAB_NOT_FOUND"):
                message = "The tab is no longer under this session's control. This call did not close it."
            elif target.is_closed():
                message = "This session lost control of the tab, but the extension did not confirm the hand-back."
            else:
                message = (
                    "The hand-back is not confirmed. The tab may still be under this session's control; "
                    "call skyvern_tab_list to check. This call did not close it."
                )
        else:
            if outcome == "upgrade_required":
                message = (
                    "The Skyvern Agent extension is older than 0.2.10 or its version is unknown. "
                    "Reload the current extension, then try again. This call did not close it."
                )
            elif outcome == "close_requested":
                message = "This session already asked to close this tab, so it cannot be handed back."
            else:
                return make_result(
                    "skyvern_tab_close",
                    browser_context=ctx,
                    data={
                        "handed_back_tab_id": closed_tab_id,
                        "browser_tab_id": outcome,
                        "remaining_tabs": len(browser._browser_context.pages),
                    },
                )
        finally:
            if target.is_closed():
                forget_target(release_hooks=True)
        return make_result(
            "skyvern_tab_close", ok=False, browser_context=ctx, error=make_error(ErrorCode.ACTION_FAILED, message, "")
        )

    try:
        async with under_action_deadline(budget_ms=DEFAULT_ACTION_TIMEOUT_MS):
            if ctx.mode == "extension":
                runtime = BrowserExtensionRuntime.instance()
                if runtime is None:
                    raise RuntimeError("The browser-extension runtime is not available")
                result = await runtime.close_page_tab(target)
                if result.get("kept") is True:
                    forget_target(release_hooks=True)
                    return make_result(
                        "skyvern_tab_close",
                        ok=False,
                        browser_context=ctx,
                        error=make_error(
                            ErrorCode.ACTION_FAILED,
                            f"Tab {closed_tab_id} was not closed: the page asked to keep unsaved changes. "
                            "It stays open and is back with the user.",
                            "",
                        ),
                    )
            else:
                if all(tab is target for tab in browser._browser_context.pages):
                    # Chrome on Linux exits with its last tab, and the cloud session ends with its Chrome.
                    await browser._browser_context.new_page()
                await target.close()
    except ActionDeadlineExceeded as e:
        # The close may land after the deadline, so the selection is dropped either way: the next
        # action re-selects a live tab instead of a page that closed after this reply.
        closed = target.is_closed()
        forget_target(release_hooks=closed)
        suffix = (
            "The tab closed after the deadline and is no longer selected."
            if closed
            else "The tab may still close once the browser answers; the next action selects a live tab."
        )
        return make_result(
            "skyvern_tab_close",
            ok=False,
            browser_context=ctx,
            error=action_deadline_error(e, suffix=suffix),
        )
    except Exception as e:
        return make_result(
            "skyvern_tab_close",
            ok=False,
            browser_context=ctx,
            error=make_error(ErrorCode.ACTION_FAILED, str(e), "Tab may already be closed", exc=e),
        )

    forget_target(release_hooks=True)

    remaining = len(browser._browser_context.pages)

    return make_result(
        "skyvern_tab_close",
        browser_context=ctx,
        data={
            "closed_tab_id": closed_tab_id,
            "remaining_tabs": remaining,
        },
    )


async def skyvern_tab_wait_for_new(
    session_id: Annotated[str | None, Field(description="Browser session ID (pbs_...)")] = None,
    cdp_url: Annotated[str | None, Field(description="CDP WebSocket URL")] = None,
    timeout_ms: Annotated[
        int,
        Field(description="Max time to wait for a new tab in ms. Default 30000 (30s)", ge=1000, le=120000),
    ] = 30000,
) -> dict[str, Any]:
    """Wait for a new browser tab to open (popup, target=_blank link, window.open).

    Checks the event buffer first — if a new tab already opened, returns it immediately.
    Returns one tab per call. If multiple popups may open, call repeatedly to drain them.
    Does NOT auto-switch to the new tab. Use skyvern_tab_switch after if desired.
    """
    state = get_current_session()
    if (
        state.context is not None
        and state.context.mode == "extension"
        and BrowserExtensionRuntime.instance() is not None
    ):
        try:
            async with asyncio.timeout(timeout_ms / 1000.0):
                return await _tab_wait_for_new(session_id, cdp_url, timeout_ms)
        except TimeoutError:
            return make_result(
                "skyvern_tab_wait_for_new",
                ok=False,
                browser_context=state.context,
                error=make_error(
                    ErrorCode.TIMEOUT,
                    f"No new tab opened within {timeout_ms}ms",
                    "Ensure the page action that opens a new tab has been triggered first",
                ),
            )
    return await _tab_wait_for_new(session_id, cdp_url, timeout_ms)


async def _tab_wait_for_new(session_id: str | None, cdp_url: str | None, timeout_ms: int) -> dict[str, Any]:
    try:
        _, ctx = await get_page(session_id=session_id, cdp_url=cdp_url)
    except BrowserNotAvailableError as exc:
        return make_result("skyvern_tab_wait_for_new", ok=False, error=no_browser_error(exc))

    state = get_current_session()
    if not state.tab_state_persists:
        return make_result(
            "skyvern_tab_wait_for_new",
            ok=False,
            browser_context=ctx,
            error=make_error(ErrorCode.ACTION_FAILED, _STATELESS_TAB_MSG, _STATELESS_TAB_HINT),
        )

    browser = state.browser
    if browser is None:
        return make_result("skyvern_tab_wait_for_new", ok=False, error=no_browser_error())

    with Timer() as timer:
        # Check event buffer first — popup may have already opened.
        # Drain closed pages so we don't miss valid events behind them.
        while state._page_events:
            event = state._page_events.popleft()
            raw_page = event["page"]
            if raw_page.is_closed():
                continue
            try:
                replacement = await _is_reconnect_replacement(state, raw_page)
            except asyncio.CancelledError:
                state._page_events.appendleft(event)
                raise
            if not replacement and not raw_page.is_closed():
                pages = browser._browser_context.pages
                idx = pages.index(raw_page) if raw_page in pages else -1
                tab = await _tab_info_with_title(raw_page, index=idx, is_active=False)
                timer.mark("from_buffer")
                return make_result(
                    "skyvern_tab_wait_for_new",
                    browser_context=ctx,
                    data=tab.model_dump(),
                    timing_ms=timer.timing_ms,
                )

        # Wait for a new page event
        try:
            new_page = await asyncio.wait_for(
                _wait_for_page_event(state),
                timeout=timeout_ms / 1000.0,
            )
            timer.mark("waited")
        except asyncio.TimeoutError:
            return make_result(
                "skyvern_tab_wait_for_new",
                ok=False,
                browser_context=ctx,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.TIMEOUT,
                    f"No new tab opened within {timeout_ms}ms",
                    "Ensure the page action that opens a new tab has been triggered first",
                ),
            )

    pages = browser._browser_context.pages
    idx = pages.index(new_page) if new_page in pages else -1
    tab = await _tab_info_with_title(new_page, index=idx, is_active=False)

    return make_result(
        "skyvern_tab_wait_for_new",
        browser_context=ctx,
        data=tab.model_dump(),
        timing_ms=timer.timing_ms,
    )


async def _is_reconnect_replacement(state: SessionState, page: Page) -> bool:
    if state.context is None or state.context.mode != "extension":
        return False
    runtime = BrowserExtensionRuntime.instance()
    return runtime is not None and await runtime.is_reconnect_replacement(page)


async def _wait_for_page_event(state: SessionState) -> Page:
    """Wait for a new page event using asyncio.Event for near-instant response."""
    while True:
        # Clear BEFORE draining the queue to prevent lost wakeups: if _on_new_page
        # fires between the drain and the clear, the set() lands after the clear
        # and the next iteration catches the event.
        state._page_event_signal.clear()
        while state._page_events:
            event = state._page_events.popleft()
            raw_page = event["page"]
            if raw_page.is_closed():
                continue
            try:
                replacement = await _is_reconnect_replacement(state, raw_page)
            except asyncio.CancelledError:
                state._page_events.appendleft(event)
                raise
            if not replacement and not raw_page.is_closed():
                return raw_page
        await state._page_event_signal.wait()

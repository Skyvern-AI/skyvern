"""Release the open tabs that hold up a CDP connect: a driver waits until every tab has replied and has a page."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import structlog
from websockets.asyncio.client import connect

from skyvern.webeye.browser_driver_errors import is_driver_timeout_error
from skyvern.webeye.browser_errors import BrowserUnresponsiveError
from skyvern.webeye.cdp_discovery import resolve_websocket_url
from skyvern.webeye.cdp_errors import CdpError, CdpTargetClosedError, CdpTimeoutError
from skyvern.webeye.cdp_transport import CdpTransport

LOG = structlog.get_logger()

# The first look changes nothing: a page load or a script can just be slow. Later, only a tab that was silent at
# every look is touched.
_FIRST_LOOK_SECONDS = 30.0
_STOP_LOADING_SECONDS = 90.0
_CLOSE_SECONDS = 120.0
_REPLY_SECONDS = 5.0
_DISCONNECT_SECONDS = 1.0


@dataclass
class Tab:
    target_id: str
    session_id: str | None = None
    crashed: bool = False

    def note_crash(self, _event: dict[str, Any]) -> None:
        self.crashed = True


async def list_tabs(browser: CdpTransport) -> list[Tab]:
    targets = (await browser.send("Target.getTargets"))["targetInfos"]
    return [Tab(target["targetId"]) for target in targets if target["type"] == "page"]


async def find_silent_tabs(browser: CdpTransport, tabs: list[Tab]) -> list[Tab]:
    """The tabs for which a driver still waits: they send no reply, or they never got a page."""
    silent = await asyncio.gather(*(_is_silent(browser, tab) for tab in tabs))
    if browser.is_closed:
        raise CdpTargetClosedError("The connection ended before all tabs were asked")
    return [tab for tab, is_silent in zip(tabs, silent, strict=True) if is_silent]


async def _is_silent(browser: CdpTransport, tab: Tab) -> bool:
    try:
        if tab.session_id is None:
            attached = await browser.send("Target.attachToTarget", {"targetId": tab.target_id, "flatten": True})
            tab.session_id = attached["sessionId"]
            browser.on("Inspector.targetCrashed", tab.note_crash, session_id=tab.session_id)
        # Inspector.enable makes the browser report a crash that happened before this connection.
        replies = await asyncio.gather(
            browser.send("Inspector.enable", session_id=tab.session_id),
            _has_page(browser, tab),
            return_exceptions=True,
        )
        return replies[1] is False or isinstance(replies[1], CdpTimeoutError)
    except CdpTimeoutError:
        return True
    except CdpError:
        # An error is a reply too, for example that the tab is gone.
        return False


async def _has_page(browser: CdpTransport, tab: Tab) -> bool:
    """Chrome reports ":" for a tab that never got one: its only load was stopped, was empty or became a download."""
    tree = await browser.send("Page.getFrameTree", session_id=tab.session_id)
    return tree["frameTree"]["frame"]["url"] != ":"


async def stop_loading(browser: CdpTransport, tabs: Iterable[Tab]) -> None:
    """End a stalled page load. The tab keeps its current page; a tab that never got one gets a blank page."""
    await asyncio.gather(
        *(_stop_loading(browser, tab) for tab in tabs if tab.session_id is not None), return_exceptions=True
    )


async def _stop_loading(browser: CdpTransport, tab: Tab) -> None:
    await browser.send("Page.stopLoading", session_id=tab.session_id)
    if not await _has_page(browser, tab):
        await browser.send("Page.navigate", {"url": "about:blank"}, session_id=tab.session_id)


class _Release:
    def __init__(self, address: str, headers: dict[str, str] | None) -> None:
        self._address = address
        self._headers = headers
        self._clock = asyncio.get_running_loop().time
        self._started_at = self._clock()
        self._stopped_at = 0.0
        self._looked = False
        self._error_type: str | None = None
        self._browser_answered = False
        self._browser_silent = False
        self._browser_left = False
        self._tab_count = 0
        self._silent: list[Tab] = []
        self._unreleased: list[Tab] = []
        self._closed_count = 0

    async def run(self) -> None:
        await asyncio.sleep(_FIRST_LOOK_SECONDS)
        self._looked = True
        try:
            address = await resolve_websocket_url(
                self._address, timeout_ms=_REPLY_SECONDS * 1000, headers=self._headers
            )
            # Pings keep the quiet connection open until the tabs are closed; a late pong must not end it.
            socket = await connect(
                address,
                additional_headers=self._headers,
                ping_timeout=None,
                close_timeout=_DISCONNECT_SECONDS,
                max_size=None,
            )
            browser = CdpTransport(socket, default_timeout=_REPLY_SECONDS)
            try:
                await browser.start()
                await self._release_tabs(browser)
            finally:
                self._browser_left = browser.is_closed
                await browser.close()
        except Exception as error:
            # The text of the error can name the browser's address.
            self._error_type = type(error).__name__
            timed_out = isinstance(error, TimeoutError) or isinstance(error.__cause__, TimeoutError)
            self._browser_silent = timed_out and not self._browser_answered

    async def _release_tabs(self, browser: CdpTransport) -> None:
        tabs = await list_tabs(browser)
        self._browser_answered = True
        self._tab_count = len(tabs)
        self._silent = self._unreleased = await find_silent_tabs(browser, tabs)
        if not await self._still_silent(browser, _STOP_LOADING_SECONDS):
            return
        self._stopped_at = self._clock()
        await stop_loading(browser, self._unreleased)
        if not await self._still_silent(browser, _CLOSE_SECONDS):
            return
        closing = {tab.target_id for tab in self._unreleased}
        if closing.issuperset(tab.target_id for tab in await list_tabs(browser)):
            # Without another tab, the browser would exit. The new one has to run before the others go, or the driver
            # returns without any tab.
            blank = await browser.send("Target.createTarget", {"url": "about:blank"})
            await find_silent_tabs(browser, [Tab(blank["targetId"])])
        self._closed_count = len(closing)
        await asyncio.gather(*(browser.send("Target.closeTarget", {"targetId": target_id}) for target_id in closing))
        self._unreleased = []

    async def _still_silent(self, browser: CdpTransport, seconds: float) -> bool:
        """Ask the tabs that were silent so far once more, this long after the connect began."""
        if self._unreleased:
            await asyncio.sleep(self._started_at + seconds - self._clock())
            self._unreleased = await find_silent_tabs(browser, self._unreleased)
        return bool(self._unreleased)

    def explain_timeout(self) -> BrowserUnresponsiveError | None:
        if self._unreleased:
            return BrowserUnresponsiveError("A tab in the browser session did not respond")
        if self._browser_silent:
            return BrowserUnresponsiveError("The session's browser did not respond")
        return None

    def log(self, *, connected: bool) -> None:
        if not self._looked:
            return
        # The driver can return a browser whose connection has just ended.
        connected = connected and not self._browser_left
        released_by: str | None = None
        if connected and self._closed_count:
            released_by = "close"
        elif connected and self._silent:
            at_once = self._clock() - self._stopped_at <= _REPLY_SECONDS
            released_by = "stop_loading" if at_once else "own_reply"
        LOG.info(
            "Looked for silent tabs while a browser connection was waiting",
            connected=connected,
            waited_seconds=round(self._clock() - self._started_at, 1),
            browser_answered=self._browser_answered,
            tab_count=self._tab_count,
            silent_tab_count=len(self._silent),
            crashed_tab_count=sum(tab.crashed for tab in self._silent),
            closed_tab_count=self._closed_count,
            released_by=released_by,
            error_type=self._error_type,
        )


@asynccontextmanager
async def releasing_silent_tabs(address: str, headers: dict[str, str] | None) -> AsyncIterator[None]:
    """Release silent tabs while the connect inside this block waits. Only for the run that holds the browser,
    because a tab that stays silent is closed and its page is lost."""
    release = _Release(address, headers)
    helper = asyncio.create_task(release.run(), name="release-silent-tabs")
    connected = False
    try:
        yield
        connected = True
    except Exception as error:
        explanation = release.explain_timeout() if is_driver_timeout_error(error) else None
        if explanation is None:
            raise
        raise explanation from None
    finally:
        helper.cancel()
        await asyncio.wait({helper})
        release.log(connected=connected)

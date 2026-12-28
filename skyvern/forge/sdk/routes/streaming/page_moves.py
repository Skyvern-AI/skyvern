"""
The moves that a live view makes its page do: open an address, step through the history, reload.

Every socket that moves the page uses these functions, so an address is checked in one place: before the move, and where
the page lands.
"""

import asyncio
import contextlib
import typing as t
import weakref

import structlog
from playwright.async_api import CDPSession, Page

from skyvern.exceptions import BlockedNavigationDestination, FailedToNavigateToUrl, UnresolvableNavigationHost
from skyvern.webeye.browser_errors import is_target_closed_message
from skyvern.webeye.navigation import revalidate_redirect_chain, validate_navigation_destination

LOG = structlog.get_logger()

_NAVIGATION_RESET_TIMEOUT_MS = 5_000
_NAVIGATION_RESET_RETRY_SECONDS = 0.05
# Also ends the wait for a history move whose load never ends.
_HISTORY_LOAD_WAIT_SECONDS = 30.0
# A history move that sets no frame of the session loading moved a frame of another process, or nothing.
_HISTORY_NO_LOAD_SECONDS = 2.0
_HISTORY_SESSION_CHECK_SECONDS = 1.0
_TARGET_CLOSED_ERROR_TYPES = frozenset({"TargetClosedError", "CdpTargetClosedError"})


def is_navigation_target_loss(error: BaseException) -> bool:
    return type(error).__name__ in _TARGET_CLOSED_ERROR_TYPES or is_target_closed_message(str(error))


async def _leave_page(page: Page) -> None:
    await page.goto("about:blank", timeout=_NAVIGATION_RESET_TIMEOUT_MS)


async def open_address(page: Page, url: str, wait_until: t.Literal["commit", "load"] = "load") -> None:
    """Raises BlockedNavigationDestination for a refused address, and FailedToNavigateToUrl when it does not open."""
    # Fail closed before any request reaches the remote browser -- the same choke point
    # every real page.goto in the codebase funnels through (see navigate_with_retry).
    await asyncio.to_thread(validate_navigation_destination, url)
    await settle_landings(page)
    for landings in _landings:
        if landings.page is page:
            # The address takes the place of a step that has not landed yet.
            landings.steps.clear()

    try:
        response = await page.goto(url, wait_until=wait_until)
    except Exception as error:
        if is_navigation_target_loss(error):
            raise
        # A timeout does not cancel Chrome's in-flight navigation. Supersede it before preserving
        # input so a late redirect cannot commit after a one-time page.url validation.
        await _leave_page(page)
        raise FailedToNavigateToUrl(url=url, error_message=str(error)) from error

    try:
        # page.goto follows redirects at the network layer, so a validated public entry point
        # can still land on an internal host -- re-check the followed chain (SKY-13112 pattern).
        await revalidate_redirect_chain(response, validate_navigation_destination)
    # The browser already fetched every hop here, so a hop our resolver cannot answer for is a
    # split-horizon view of a live host rather than a dead one: refused on the same terms.
    except (BlockedNavigationDestination, UnresolvableNavigationHost) as error:
        await _leave_page(page)
        raise BlockedNavigationDestination(url=error.url, reason=error.error_message) from error


class HistoryLoadWatch:
    """Tells when a back, forward or reload ends. Create it before the command so no page event is missed."""

    def __init__(self, landings: "_Landings", main_frame_id: str | None, kinds: tuple[str, ...]) -> None:
        self._landings = landings
        self._cdp_session = cdp_session = landings.cdp_session
        self._main_frame_id = main_frame_id
        self._kinds = kinds
        self._new_document = False
        self._main_frame_moves = False
        self._main_frame_loading = False
        self._inner_frames_loading: set[str] = set()
        self._inner_frame_loaded = False
        self._command_answered = False
        self.saw_a_frame_move = False
        self.got_no_page = False
        self.landing_check: asyncio.Task[BlockedNavigationDestination | None] | None = None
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

    def time_is_up(self) -> None:
        if self._main_frame_moves and not self._new_document:
            self.got_no_page = True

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
            # The browser names the load of a step before it answers the command.
            if not self._command_answered and str(params.get("navigationType")).startswith(self._kinds):
                self._landings.steps[params.get("loaderId")] = self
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
            if self._main_frame_loading and not self._new_document and not self.ended.done():
                self.got_no_page = True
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
        self.got_no_page = "unreachableUrl" in frame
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


class _Landings:
    """Checks the page that each history step or reload of one CDP session lands on.

    It lasts as long as the session, because a page can land after the wait for its step has ended.
    """

    def __init__(self, cdp_session: CDPSession, page: Page) -> None:
        self.cdp_session = cdp_session
        self.page = page
        # The steps that have not landed, by the id that the browser gives to each load.
        self.steps: dict[object, HistoryLoadWatch] = {}
        self.checks: set[asyncio.Task[BlockedNavigationDestination | None]] = set()
        self._newest_landing: dict[str, t.Any] | None = None
        cdp_session.on("Page.frameNavigated", self._on_frame_navigated)
        _landings.add(self)

    def _on_frame_navigated(self, params: dict) -> None:
        frame = params.get("frame")
        if not isinstance(frame, dict) or frame.get("parentId"):
            return
        # What the page opens by itself is not a step, as after a typed address.
        step = self.steps.pop(frame.get("loaderId"), None)
        if step is not None:
            self._newest_landing = frame
            step.landing_check = asyncio.create_task(self._check(frame))
            self.checks.add(step.landing_check)
            step.landing_check.add_done_callback(self.checks.discard)

    async def _check(self, frame: dict[str, t.Any]) -> BlockedNavigationDestination | None:
        """Leaves a page with a refused address, and returns the refusal."""
        # For an address that it could not load, Chrome commits its own error page and names the address here.
        unreachable_url = frame.get("unreachableUrl")
        try:
            await asyncio.to_thread(validate_navigation_destination, unreachable_url or frame["url"])
            return None
        except (BlockedNavigationDestination, UnresolvableNavigationHost) as error:
            if unreachable_url and isinstance(error, UnresolvableNavigationHost):
                return None
            refusal = BlockedNavigationDestination(url=error.url, reason=error.error_message)

        loop = asyncio.get_running_loop()
        give_up_at = loop.time() + _NAVIGATION_RESET_TIMEOUT_MS / 1000
        # A newer step that has landed has taken this page away.
        while frame is self._newest_landing:
            try:
                await _leave_page(self.page)
                break
            except Exception as error:
                # A move that cuts in may get no page, and then this one is still there.
                if "interrupted by another navigation" not in str(error) or loop.time() >= give_up_at:
                    # When the viewer has left, nobody else reads this error.
                    LOG.exception("Live view: failed to reset page after navigation failure")
                    raise
                await asyncio.sleep(_NAVIGATION_RESET_RETRY_SECONDS)
        return refusal


# The listener on a session keeps its entry alive.
_landings: weakref.WeakSet[_Landings] = weakref.WeakSet()


async def settle_landings(page: object) -> None:
    """Wait for the checks that run now. One of them may be about to leave the page."""
    while checks := [check for landings in _landings if landings.page is page for check in landings.checks]:
        await asyncio.wait(checks)


async def _main_frame_id(cdp_session: CDPSession) -> str | None:
    frame_tree = await cdp_session.send("Page.getFrameTree", {})
    try:
        frame_id = frame_tree["frameTree"]["frame"]["id"]
    except (KeyError, TypeError):
        return None
    return frame_id if isinstance(frame_id, str) else None


async def start_history_move(cdp_session: CDPSession, page: Page, offset: int) -> HistoryLoadWatch | None:
    """Step ``offset`` entries through the history, or reload for 0. Returns None when there is no such entry.

    Raises the errors of validate_navigation_destination when the entry's address is refused.
    """
    # Leaving a page changes the history.
    await settle_landings(page)
    history = await cdp_session.send("Page.getNavigationHistory", {})
    entries = history.get("entries") or [] if isinstance(history, dict) else []
    current_index = history.get("currentIndex") if isinstance(history, dict) else None
    if not isinstance(current_index, int):
        return None

    target_index = current_index + offset
    if not 0 <= target_index < len(entries):
        return None

    entry = entries[target_index]
    url = entry.get("url")
    entry_id = entry.get("id")
    if not isinstance(url, str) or not isinstance(entry_id, int):
        return None

    # A destination blocked mid-redirect leaves its entry in the back stack -- open_address
    # resets the page, not the history -- so an entry is checked before it is replayed.
    await asyncio.to_thread(validate_navigation_destination, url)

    landings = next((known for known in _landings if known.cdp_session is cdp_session), None)
    landings = landings or _Landings(cdp_session, page)
    # Chrome names a step "restore" when the entry is from before its last restart.
    kinds = ("history", "restore") if offset else ("reload",)
    watch = HistoryLoadWatch(landings, await _main_frame_id(cdp_session), kinds)
    try:
        # A CDP session gets page events only after it turns the Page domain on.
        await cdp_session.send("Page.enable", {})
        if offset == 0:
            await cdp_session.send("Page.reload", {})
        else:
            await cdp_session.send("Page.navigateToHistoryEntry", {"entryId": entry_id})
    except BaseException:
        watch.close()
        raise
    watch.command_answered()
    return watch


async def finish_history_move(watch: HistoryLoadWatch) -> bool:
    """Wait for the end of the load that start_history_move started. Returns False when the browser got no page.

    Raises BlockedNavigationDestination when the page landed on a refused address, which it has left by then.
    """
    loop = asyncio.get_running_loop()
    started_at = loop.time()
    try:
        while not watch.ended.done():
            waited = loop.time() - started_at
            if waited >= _HISTORY_LOAD_WAIT_SECONDS or (
                waited >= _HISTORY_NO_LOAD_SECONDS and not watch.saw_a_frame_move
            ):
                watch.time_is_up()
                break
            await asyncio.wait({watch.ended}, timeout=_HISTORY_SESSION_CHECK_SECONDS)
            if not watch.ended.done() and not await watch.session_answers():
                break
        # A viewer who leaves meanwhile must not cut the check short.
        if watch.landing_check is not None and (refusal := await asyncio.shield(watch.landing_check)):
            raise refusal
    finally:
        watch.close()
    return not watch.got_no_page

from __future__ import annotations

import asyncio
import contextlib
import random
import time
import uuid
import weakref
from collections import deque
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol, TypedDict, TypeGuard, runtime_checkable
from urllib.parse import urlparse

import structlog
from playwright.async_api import Browser, BrowserContext, Frame, Page, Playwright, Request, Response, async_playwright

from skyvern.config import settings
from skyvern.constants import (
    BROWSER_CLOSE_TIMEOUT,
    BROWSER_CONTEXT_CLOSE_TIMEOUT,
    BROWSER_INTERCEPTOR_DISABLE_TIMEOUT,
    BROWSER_PAGE_CLOSE_TIMEOUT,
    CRASHED_PAGE_CLOSE_ATTEMPTS,
    NAV_ERROR_MAX_BROWSER_DRAWS,
    NAVIGATION_MAX_RETRY_TIME,
    PROXY_TRANSPORT_NAV_MAX_BROWSER_DRAWS,
)
from skyvern.exceptions import (
    BROWSER_CONNECTION_LOST_ERROR_CODE,
    BrowserStateDiagnostic,
    EmptyBrowserContext,
    ExternalBrowserUnavailable,
    FailedToNavigateToUrl,
    FailedToReloadPage,
    FailedToStopLoadingPage,
    MissingBrowserState,
    MissingBrowserStatePage,
    NavigationStartedDownload,
    UnresolvableNavigationHost,
)
from skyvern.forge import app
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.trace import traced
from skyvern.schemas.runs import ProxyLocationInput
from skyvern.webeye import certificate_retry
from skyvern.webeye.actions.actions import Action
from skyvern.webeye.browser_acquisition_sample import (
    begin_browser_acquisition_sample,
    close_browser_acquisition_sample,
    current_browser_acquisition_sample,
)
from skyvern.webeye.browser_artifacts import BrowserArtifacts, DownloadBinding
from skyvern.webeye.browser_diagnostics import _driver_call, _schedule_detach
from skyvern.webeye.browser_engine import BrowserEngineSelection
from skyvern.webeye.browser_factory import (
    BrowserCleanupFunc,
    BrowserContextFactory,
    MachineBrowserAttach,
    machine_browser_for_run,
    resolve_artifact_path,
)
from skyvern.webeye.browser_health import BrowserOperation
from skyvern.webeye.browser_runtime_events import (
    AcquireMode,
    BrowserRuntimeLogContext,
    DisconnectEvidence,
    DisconnectKind,
    RunPhase,
    RuntimeEndReason,
    RuntimeEventReason,
    log_browser_runtime_event,
    with_acquired_browser_runtime,
)
from skyvern.webeye.browser_state import BLANK_PAGE_URLS, BrowserState, PageCrashRecord, is_selectable_page_url
from skyvern.webeye.cdp_download_interceptor import (
    disable_download_interceptor_for_context,
    download_urls_for_page,
    has_download_interceptor_for_context,
)
from skyvern.webeye.display_recorder import DisplayRecorder, release_display_recorder
from skyvern.webeye.document_navigation import DocumentNavigation
from skyvern.webeye.driver_connection import (
    close_driver_connection_on_transport_loss,
    driver_transport_error_future,
    kill_driver_process,
)
from skyvern.webeye.frame_documents import drop_frame_document_recorder
from skyvern.webeye.main_world_eval import default_evaluate_to_main_world
from skyvern.webeye.navigation import (
    StartUrlSiteError,
    driver_nav_error_code,
    is_permanent_navigation_error,
    is_proxy_transport_navigation_error,
    navigate_with_retry,
)
from skyvern.webeye.redacted_screen_mask import cover_opened_redacted_values, mask_redacted_values_on_screen
from skyvern.webeye.run_network_recording import continue_run_recordings
from skyvern.webeye.scraper import scraper
from skyvern.webeye.scraper.scraped_page import CleanupElementTreeFunc, ScrapedPage, ScrapeExcludeFunc
from skyvern.webeye.session_cookies import persist_session_cookies
from skyvern.webeye.utils.page import ScreenshotMode, SkyvernFrame, is_engine_timeout

LOG = structlog.get_logger()

SETTLE_TIME_MS = 750
SETTLE_JITTER_MS = 500
RECOVERABLE_BLANK_PAGE_URLS = {":"}
BROWSER_ADDRESS_RESULT_TIMEOUT_SECONDS = 0.5


class _BrowserConnectionProbeFailed(str):
    """Diagnostic reason whose stale driver may be stopped before replacement."""


class _ReadyLatency(TypedDict, total=False):
    browser_request_to_ready_seconds: float


@dataclass(frozen=True)
class _RuntimeEndObservation:
    context: BrowserContext | None
    driver: Playwright
    diagnostic: BrowserStateDiagnostic
    reason: RuntimeEventReason
    source: Literal["liveness_probe", "browser_event", "driver_event"]
    expected: bool
    kind: DisconnectKind
    evidence: DisconnectEvidence
    close_requested: bool
    run_phase: RunPhase
    # Captured from the observed generation's own artifacts so deferred emission never reads a replacement's id.
    provider_session_id: str | None = None


def browser_context_stopped_reason(context: BrowserContext | None) -> str | None:
    """Why this context's driver is unusable, or None while it still looks live.

    A reused browser state (e.g. a persistent debug session) can have a stopped driver after a
    prior owner's cleanup; page.goto then raises "Connection closed while reading from the
    driver". A bare pw.stop() leaves browser.is_connected() stale and never flips
    _closing_or_closed, so the shared driver Connection's closed-error is inspected too.
    """
    if context is None:
        return "browser_context_missing"
    impl = getattr(context, "_impl_obj", None)
    if getattr(impl, "_closing_or_closed", False) is True:
        return "browser_context_close_called"
    if getattr(impl, "_closed", False) is True:
        return "browser_context_closed"
    connection = getattr(impl, "_connection", None)
    if getattr(connection, "_closed_error", None) is not None:
        return "playwright_driver_connection_closed"
    browser = getattr(context, "browser", None)
    if browser is None:
        return None
    try:
        connected = bool(browser.is_connected())
    except Exception as exc:
        return _BrowserConnectionProbeFailed(f"browser_connection_probe_failed:{type(exc).__name__}")
    return None if connected else "browser_context_disconnected"


def _same_page_ignoring_fragment(left: str | None, right: str | None) -> bool:
    if not left or not right:
        return False
    try:
        left_parsed = urlparse(left)
        right_parsed = urlparse(right)
    except Exception:
        return False
    left_url = left_parsed._replace(fragment="").geturl().rstrip("/")
    right_url = right_parsed._replace(fragment="").geturl().rstrip("/")
    return left_url == right_url


_LIVE_BROWSER_STATES: weakref.WeakSet[RealBrowserState] = weakref.WeakSet()


def local_paths_of_open_browsers() -> list[str]:
    """Local files and folders that a browser still open in this process writes to, whichever run opened it."""
    paths: list[str] = []
    for state in list(_LIVE_BROWSER_STATES):
        try:
            reason = browser_context_stopped_reason(state.browser_context)
            # A failed connection probe cannot tell open from closed, so its files are kept.
            if reason is not None and not isinstance(reason, _BrowserConnectionProbeFailed):
                continue
            paths.extend(state.browser_artifacts.local_paths())
        except Exception:
            LOG.debug("Failed to read an open browser's local paths", exc_info=True)
    return paths


def expect_process_driver_teardown() -> None:
    # A released persistent session keeps its driver cached for reuse, so without this intent a process-wide
    # driver kill reads as a driver that died on its own.
    for state in list(_LIVE_BROWSER_STATES):
        try:
            if state.browser_context is None or not state._connection_status()[0]:
                continue
            state.mark_run_released()
            state._expect_runtime_end("driver_release", state.browser_context)
        except Exception:
            LOG.debug("Failed to record driver teardown intent", exc_info=True)


def _chain_browser_cleanups(first: BrowserCleanupFunc, second: BrowserCleanupFunc) -> BrowserCleanupFunc:
    if first is None or first is second:
        return second
    if second is None:
        return first
    earlier, later = first, second

    async def _both() -> None:
        try:
            await earlier()
        finally:
            await later()

    return _both


# These terminal responses leave the current document in place; ordinary responses still need to commit.
_NO_DOCUMENT_STATUSES = frozenset({204, 205, 304})
# Past this many remembered requests a page's documents' requests are unknown.
_MAX_REMEMBERED_REQUESTS = 512

# Playwright learns of a document commit from the renderer, which can be before the browser has recorded it as the
# current history entry. A reload in that gap reloads the previous entry, so it waits this long for the two to agree.
_COMMITTED_ENTRY_WAIT_SECONDS = 0.5
_COMMITTED_ENTRY_POLL_SECONDS = 0.02


@runtime_checkable
class _FrameIdentified(Protocol):
    """Raw-CDP requests and frames expose their CDP frame id; Playwright's do not."""

    @property
    def frame_id(self) -> str | None: ...


class _MainFrameNavigation:
    """A page's in-flight main-frame document navigation, observed only through browser events.

    While such a navigation is pending, evaluate calls against the page are deferred until it commits,
    so the page's own scripts cannot report it.
    """

    def __init__(self, page: Page, *, observed_from_creation: bool = False, child: Frame | None = None) -> None:
        # Weak, so the browser state's per-page registry does not keep a closed page alive.
        self._page_ref = weakref.ref(page)
        self._request: Request | None = None
        self._request_sent: tuple[Request, ...] | None = None
        self._request_hops: tuple[tuple[Request, ...] | None, ...] = ()
        self.started_at: float | None = None
        # (method, url) -> the requests the page sent with it, in order, for urls admitted to origin capture only, and
        # only while every request the page sent was seen: its HAR holds one entry per request in the same order.
        self._sent: dict[tuple[str, str], list[Request]] = {}
        self._sent_complete = observed_from_creation
        self._remembered = 0
        # Every such request up to the one that committed the main frame's current document, and the same for each of
        # its earlier redirect hops, when that commit was observed for the pending request it answered; None when the
        # document's request is unknown.
        self._committed: tuple[tuple[Request, ...], tuple[tuple[Request, ...] | None, ...]] | None = None
        self.document_id: str | None = None
        self.closed = False
        self._idle = asyncio.Event()
        self._idle.set()
        self._commit_emitter_ref: weakref.ReferenceType[Any] | None = None
        self._handlers: dict[str, Any] = {
            "request": self._on_request,
            "response": self._on_response,
            "requestfailed": self._on_request_failed,
            "close": self._on_gone,
            "crash": self._on_gone,
        }
        if child is not None:
            self._handlers = {}
        attached: list[str] = []
        try:
            if isinstance(page.main_frame, _FrameIdentified):
                # The raw-CDP facade emits this only for Page.frameNavigated (document commits),
                # unlike Playwright's public event, which also includes same-document URL changes.
                self._handlers["framenavigated"] = self._on_cdp_frame_navigated
            else:
                # The same event used by expect_navigation(wait_until="commit") carries the
                # committed request identity. Headers and same-document events cannot prove commit.
                emitter = (child or page.main_frame)._impl_obj._event_emitter
                self._commit_emitter_ref = weakref.ref(emitter)
                emitter.on("navigated", self._on_document_navigated)
            for event, handler in self._handlers.items():
                page.on(event, handler)  # type: ignore[call-overload]
                attached.append(event)
        except Exception:
            self._handlers = {event: self._handlers[event] for event in attached}
            self.detach()
            raise

    @property
    def is_pending(self) -> bool:
        return self._request is not None and not self.closed

    async def wait(self, deadline: float) -> None:
        """Return once nothing is pending or the monotonic ``deadline`` passes."""
        while self.is_pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            try:
                async with asyncio.timeout(remaining):
                    await self._idle.wait()
            except TimeoutError:
                return

    def detach(self) -> None:
        handlers, self._handlers = self._handlers, {}
        # A detached observer can no longer see the navigation; wake any waiter as closed.
        self.closed = True
        self.document_id = None
        self._committed = None
        self._forget_sent()
        self._settle()
        emitter_ref, self._commit_emitter_ref = self._commit_emitter_ref, None
        if emitter_ref is not None and (emitter := emitter_ref()) is not None:
            emitter.remove_listener("navigated", self._on_document_navigated)
        page = self._page_ref()
        if page is None:
            return
        for event, handler in handlers.items():
            try:
                page.remove_listener(event, handler)  # type: ignore[call-overload]
            except Exception:
                LOG.debug("Failed to remove main-frame navigation listener", page_event=event, exc_info=True)

    def _is_main_frame_document(self, request: Request) -> bool:
        if not request.is_navigation_request():
            return False
        page = self._page_ref()
        frame = request.frame
        if page is None or frame is not page.main_frame:
            return False
        # The raw-CDP engine's request.frame falls back to the main frame for a frame id it does not know.
        if isinstance(request, _FrameIdentified) and isinstance(frame, _FrameIdentified):
            return frame.frame_id == request.frame_id
        return True

    @property
    def committed_document(self) -> DocumentNavigation | None:
        return DocumentNavigation.of(*self._committed) if self._committed is not None and not self.closed else None

    def _remember_sent(self, request: Request) -> tuple[Request, ...] | None:
        """The page's requests so far with ``request``'s method and url, when its url is admitted to origin capture and
        the page's requests are all known; nothing is kept for any other url."""
        if not self._sent_complete:
            return None
        try:
            if not scraper.captures_origin(request.url):
                return None
            key = (request.method, request.url)
        except Exception:
            self._forget_sent()
            return None
        if self._remembered >= _MAX_REMEMBERED_REQUESTS:
            self._forget_sent()
            return None
        sent = self._sent.setdefault(key, [])
        sent.append(request)
        self._remembered += 1
        return tuple(sent)

    def _forget_sent(self) -> None:
        self._sent_complete, self._sent, self._remembered = False, {}, 0

    def _on_request(self, request: Request) -> None:
        sent = self._remember_sent(request)
        try:
            if not self._is_main_frame_document(request):
                return
        except Exception:
            return
        if self._request is not None and request.redirected_from is self._request:
            self._request_hops = (*self._request_hops, self._request_sent)
            self._request = request
            self._request_sent = sent
            return
        self._request = request
        self._request_sent = sent
        self._request_hops = ()
        self.started_at = time.monotonic()
        # A fresh event rather than clear(): the browser-API census counts every .clear() call site as a page
        # sink. Only an idle event is replaced, so a waiter never holds a superseded one.
        if self._idle.is_set():
            self._idle = asyncio.Event()

    def _on_response(self, response: Response) -> None:
        if self._request is not None and response.request is self._request and response.status in _NO_DOCUMENT_STATUSES:
            self._settle()

    def _on_document_navigated(self, event: dict[str, Any]) -> None:
        document = event.get("newDocument")
        if "error" in event or document is None:
            return
        self.document_id = getattr(document.get("request"), "_guid", "")
        if self._request is not None and document.get("request") is self._request._impl_obj._channel:
            sent = self._request_sent
            self._committed = (sent, self._request_hops) if sent is not None else None
            self._settle()
        else:
            # A history or untracked commit can name a stale request, or none: its document's request is unknown.
            self._committed = None

    def _on_cdp_frame_navigated(self, frame: Any) -> None:
        page = self._page_ref()
        if page is not None and frame is page.main_frame:
            self.document_id = getattr(frame, "loader_id", None)
            # The raw-CDP engine matches commits by URL only, which cannot tell repeated loads apart.
            self._committed = None
        if (
            page is not None
            and frame is page.main_frame
            and self._request is not None
            and frame.url.split("#", 1)[0] == self._request.url.split("#", 1)[0]
        ):
            self._settle()

    def _on_request_failed(self, request: Request) -> None:
        # Identity-keyed: a superseded navigation's late failure must not settle its replacement.
        if self._request is not None and request is self._request:
            self._settle()

    def _on_gone(self, _page: Page) -> None:
        self.detach()

    def _settle(self) -> None:
        self._request = None
        self._request_sent = None
        self._request_hops = ()
        self.started_at = None
        self._idle.set()


def _navigation_started_download(
    browser_context: BrowserContext | None, page: Page, downloads_before: int, navigation_urls: set[str]
) -> bool:
    # Only a download of this navigation's own main-frame request or redirect hop counts, not another response's.
    # None means no interceptor, before or after a teardown; that is no evidence of a download.
    downloads = download_urls_for_page(browser_context, page)
    return downloads is not None and any(url in navigation_urls for url in downloads[downloads_before:])


def _is_tab_of_inline_action(page: Page) -> bool:
    """Whether the inline action that asks works in this tab, or will look for it by its address."""
    context = skyvern_context.current()
    if context is None:
        return False
    if context.inline_action_page is not None:
        return page is context.inline_action_page
    return page.url == context.inline_action_url


class RealBrowserState(BrowserState):
    def __init__(
        self,
        pw: Playwright,
        browser_context: BrowserContext | None = None,
        page: Page | None = None,
        browser_artifacts: BrowserArtifacts = BrowserArtifacts(),
        browser_cleanup: BrowserCleanupFunc = None,
        release_driver_on_close: bool = False,
        engine_selection: BrowserEngineSelection | None = None,
        browser_context_route_policy_url: str | None = None,
        runtime_event_context: BrowserRuntimeLogContext | None = None,
        defer_runtime_events: bool = False,
        external_browser: bool = False,
    ):
        # A browser the caller owns: this state never closes its pages, context or browser, and never rebuilds it.
        self.external_browser = external_browser
        self._runtime_event_context = runtime_event_context or BrowserRuntimeLogContext.current()
        self._run_released = False
        self._run_http_cache_bound = False
        self._run_http_cache_seed_closed = False
        if engine_selection is not None:
            self._runtime_event_context = replace(self._runtime_event_context, browser_engine=engine_selection.name)
        self._acquisition_reported_context: BrowserRuntimeLogContext | None = None
        self._expected_runtime_ends: weakref.WeakKeyDictionary[BrowserContext, RuntimeEndReason] = (
            weakref.WeakKeyDictionary()
        )
        self.__page = page
        self._browser_address: str | None = None
        self._navigation_run_id: str | None = None
        # An explicitly selected tab (set by NEW_TAB/SWITCH_TAB). When set, it overrides the
        # last-page default in get_working_page so multi-tab targeting is deterministic.
        self.__active_page: Page | None = None
        # Snapshot of the valid pages present when the active tab was pinned. If a page appears
        # that was not in this set, a new tab opened and auto-takes focus (legacy behavior),
        # so the pin is dropped.
        self.__active_page_known_pages: set[Page] = set()
        self.pw = pw
        self._disconnect_listener_contexts: weakref.WeakSet[BrowserContext] = weakref.WeakSet()
        self._driver_listener_contexts: weakref.WeakSet[BrowserContext] = weakref.WeakSet()
        self._disconnect_listener_browser: Browser | None = None
        self._disconnect_listener_browser_context: BrowserContext | None = None
        self._crash_listener_pages: weakref.WeakSet[Page] = weakref.WeakSet()
        self._main_frame_navigations: weakref.WeakKeyDictionary[Page, _MainFrameNavigation] = (
            weakref.WeakKeyDictionary()
        )
        self._crashed_pages: weakref.WeakSet[Page] = weakref.WeakSet()
        self._crashed_targets_closing: weakref.WeakSet[Page] = weakref.WeakSet()
        self._page_crash_records: deque[PageCrashRecord] = deque(maxlen=5)
        self._unreopened_page_crashes: weakref.WeakKeyDictionary[Page, PageCrashRecord] = weakref.WeakKeyDictionary()
        # Cleared while a recovery is producing the working page (opening it, closing crashed targets,
        # restoring its URL): consumers wait for the finished page instead of driving about:blank or
        # opening a tab of their own.
        self._working_page_ready = asyncio.Event()
        self._working_page_ready.set()
        # The crash reaper and the caller whose action just failed both reach for a replacement page
        # at the same moment; single-flight keeps that one page, not one per racer.
        self._reopen_working_page_lock = asyncio.Lock()
        self._recording_close_lock = asyncio.Lock()
        # Browsers without a persistent-session id cannot use the S3 registry. The state is still
        # the exclusive owner across an in-process remote-driver reconnect, so it retains the
        # trusted registration records until the state itself closes.
        self._sessionless_init_script_registrations: list[Any] = []
        # The URL participates in route-policy feature targeting. Keep the value that created the
        # context so a later driver reconnect evaluates the replacement with the same inputs.
        self.browser_context_route_policy_url = browser_context_route_policy_url
        self.browser_context = browser_context
        self.browser_artifacts = browser_artifacts
        self.browser_cleanup = browser_cleanup
        # Stamped for states attached to a caller-provided remote browser
        # (``browser_address``): the local Playwright driver exists solely for
        # this state and must be released on close even when the remote
        # browser is left running.
        self.release_driver_on_close = release_driver_on_close
        # The engine this state's driver was created with, pinned for the state's lifetime so
        # reconnect starts the same engine and error classification stays this run's identity. None
        # for states built outside the per-run seam (legacy/direct construction).
        self.engine_selection = engine_selection
        # One-shot callbacks fired first inside ``close()``. Cleared after
        # firing so re-entry into ``close()`` is safe.
        self._on_close_callbacks: list[Callable[[], Awaitable[None]]] = []
        # Teardown phases detached because they overran their budget. asyncio only holds tasks
        # weakly, so a still-pending detached drain would be eligible for GC ("Task was destroyed
        # but it is pending!"); we own it strongly here until its done-callback discards it.
        self._detached_teardown_tasks: set[asyncio.Task[None]] = set()
        # A release retry after a transient DB failure must not repeat local CDP teardown.
        self._remote_driver_detached = False
        self._browser_state_diagnostic: BrowserStateDiagnostic | None = None
        # The run that saw this browser end unexpectedly, and how. Unlike the diagnostic it survives a context
        # rebuild, so that run never gets the browser back; a later run that reuses this state does not see it.
        self._connection_loss: tuple[str | None, BrowserStateDiagnostic] | None = None
        # The most recent navigate_to_url's HTTP error response (status >= 400) and whether its document is
        # still showing. Task V3 setup reports it on its starting page to the model; v1 ignores it.
        self.last_navigation_error: StartUrlSiteError | None = None
        self.last_navigation_site_error: StartUrlSiteError | None = None
        self._action_site_error: tuple[str, datetime | None, tuple[str, int], StartUrlSiteError] | None = None
        # The proxy this browser was actually built with. Downstream layers see only a flattened
        # sentence, which cannot say which hop it went through.
        self.built_with_proxy_location: ProxyLocationInput = None
        # A read-only state rebuilds its context from a copy of the saved profile, never the stored one.
        self.profile_read_only = False
        # A rebuilt context must launch in the same requested timezone, or its receipt would describe another browser.
        self.timezone_id: str | None = None
        self._ever_connected = browser_context is not None
        self._close_requested = False
        self._runtime_events_deferred = defer_runtime_events
        self._deferred_runtime_end: _RuntimeEndObservation | None = None
        self._deferred_retired_runtime_ends: list[tuple[_RuntimeEndObservation, BrowserRuntimeLogContext]] = []
        self._reconnect_stale_observer: (
            Callable[[BrowserContext | Browser | Playwright, Literal["context", "browser", "driver"]], None] | None
        ) = None
        if browser_context is not None:
            self._register_disconnect_listeners(browser_context)
        _LIVE_BROWSER_STATES.add(self)

    @property
    def browser_context(self) -> BrowserContext | None:
        return self._browser_context

    @browser_context.setter
    def browser_context(self, context: BrowserContext | None) -> None:
        # Every attachment must arm crash reaping, including swaps made from outside this class:
        # an unwatched crashed tab keeps winning get_working_page and strands every later attach.
        self._browser_context = context
        if context is not None:
            self._watch_context_for_crashes(context)
            self._set_run_http_cache()

    def add_on_close(self, callback: Callable[[], Awaitable[None]]) -> None:
        self._on_close_callbacks.append(callback)

    def bind_runtime_event_context(self, context: BrowserRuntimeLogContext) -> None:
        previous = self._runtime_event_context
        # A workflow's tasks share its authority. Reacquiring that same owner must not rotate a live
        # generation (Task V2 acquires before its planned navigation), nor restore a revoked seed.
        same_owner = (
            self._run_http_cache_bound
            and not self._run_released
            and (context.workflow_run_id is not None or context.task_id is not None)
            and previous.workflow_run_id == context.workflow_run_id
            and (context.workflow_run_id is not None or previous.task_id == context.task_id)
            and previous.browser_session_id == (context.browser_session_id or previous.browser_session_id)
        )
        self._run_released = False
        self._run_http_cache_bound = True
        self._runtime_event_context = replace(
            context,
            browser_session_id=context.browser_session_id or self._runtime_event_context.browser_session_id,
        ).with_browser_dimensions_of(self._runtime_event_context)
        if not same_owner:
            self._set_run_http_cache()

    @property
    def runtime_event_context(self) -> BrowserRuntimeLogContext:
        return self._runtime_event_context

    def mark_run_released(self) -> None:
        self._run_released = True
        self._run_http_cache_seed_closed = True
        self._set_run_http_cache()
        app.AGENT_FUNCTION.on_browser_run_released(self.browser_context or self.browser_artifacts)

    # A new owner/context gets a new generation and release turns it off, even when the context outlives its run.
    def _set_run_http_cache(self) -> None:
        if self._browser_context is not None:
            generation = None if self._run_released else uuid.uuid4().hex
            fresh_run = self._run_http_cache_bound and not self._run_released and not self._run_http_cache_seed_closed
            if fresh_run:
                # The seed opportunity belongs to the run owner, not to each replacement context.
                self._run_http_cache_seed_closed = True
            app.AGENT_FUNCTION.set_browser_run_http_cache(self._browser_context, generation, fresh_run=fresh_run)

    @property
    def _run_phase(self) -> RunPhase:
        return "after_release" if self._run_released else "active"

    def record_browser_acquisition(
        self, acquire_mode: AcquireMode, requested_at_monotonic: float | None = None
    ) -> None:
        previous = self._acquisition_reported_context
        current = self._runtime_event_context
        if (
            previous is not None
            and previous.workflow_run_id == current.workflow_run_id
            and (current.workflow_run_id is not None or previous.task_id == current.task_id)
            and previous.browser_session_id == current.browser_session_id
        ):
            return
        self._acquisition_reported_context = self._runtime_event_context
        ready_latency: _ReadyLatency = {}
        # A reuse hands over a browser that was already ready, so it has no request-to-ready latency.
        if requested_at_monotonic is not None and acquire_mode != "reuse":
            ready_latency["browser_request_to_ready_seconds"] = round(time.monotonic() - requested_at_monotonic, 3)
        log_browser_runtime_event(
            LOG,
            "Browser acquired",
            context=self._runtime_event_context,
            event="acquire_result",
            outcome="success",
            acquire_mode=acquire_mode,
            reason="ready",
            observation_source="acquisition",
            expected=True,
            **ready_latency,
        )
        self.publish_runtime_events()

    def publish_runtime_events(self) -> None:
        self._runtime_events_deferred = False
        self._replay_deferred_runtime_end()
        self._observe_current_driver_loss()

    def _expect_runtime_end(self, reason: RuntimeEndReason, context: BrowserContext | None) -> None:
        if context is not None:
            if context is self.browser_context:
                # A completed failure may still have its callback queued when teardown starts.
                self._observe_current_driver_loss()
                connected, stopped_reason = self._connection_status()
                if not connected and stopped_reason is not None:
                    self._record_disconnect(stopped_reason)
            self._expected_runtime_ends[context] = reason

    def add_sessionless_init_script_registration(self, registration: Any) -> None:
        self._sessionless_init_script_registrations.append(registration)

    @property
    def sessionless_init_script_registrations(self) -> tuple[Any, ...]:
        return tuple(self._sessionless_init_script_registrations)

    async def _run_on_close_callbacks(self) -> None:
        callbacks = self._on_close_callbacks
        self._on_close_callbacks = []
        for callback in callbacks:
            try:
                await callback()
            except Exception:
                LOG.debug("on-close callback raised; ignored", exc_info=True)

    async def __assert_page(self) -> Page:
        page = await self.get_working_page()
        if page is not None:
            return page
        recovered_page = await self._reopen_lost_working_page()
        if recovered_page is not None:
            return recovered_page
        pages = (self.browser_context.pages or []) if self.browser_context else []
        detected_at = datetime.now(UTC)
        diagnostic = self.get_browser_state_diagnostic()
        LOG.error(
            "BrowserState has no page",
            urls=[p.url for p in pages],
            browser_session_id=getattr(self.browser_artifacts, "remote_browser_session_id", None),
            detected_at=detected_at.isoformat(),
            disconnect_reason=diagnostic.reason if diagnostic else None,
            disconnect_observed_at=diagnostic.disconnect_observed_at.isoformat() if diagnostic else None,
            disconnect_observation_source=diagnostic.observation_source if diagnostic else None,
        )
        raise MissingBrowserStatePage(diagnostic=diagnostic, detected_at=detected_at)

    async def _reopen_lost_working_page(self) -> Page | None:
        # A tab can die on its own (a download-turned-navigation, a renderer crash) while the
        # context survives. Recover here rather than in each consumer: every caller that needs a
        # page treats "no page" as fatal, so one of them recovering only relocates the failure.
        if (
            self.browser_context is None
            or self.external_browser
            or not self.is_connected()
            or self.get_browser_connection_loss() is not None
        ):
            return None
        async with self._reopen_working_page_lock:
            already_reopened = await self.get_working_page()
            if self.get_browser_connection_loss() is not None:
                return None
            if already_reopened is not None:
                await self._close_crashed_targets()
                return already_reopened
            lost_page = self.__page
            restore_url = lost_page.url if lost_page is not None else ""
            crash = self._unreopened_page_crashes.get(lost_page) if lost_page is not None else None
            if lost_page is not None and crash is None:
                crash = PageCrashRecord(crashed_at=datetime.now(UTC), crashed_url=restore_url, cause="page_lost")
                self._page_crash_records.append(crash)
                self._unreopened_page_crashes[lost_page] = crash
            # A fresh event per recovery rather than clear(): the browser-API census counts every
            # .clear() call site as a page sink.
            ready = self._working_page_ready = asyncio.Event()
            try:
                # Bounded: every get_working_page consumer waits on this recovery, so a hung CDP call must
                # fail it within the bound rather than hold them all.
                try:
                    async with asyncio.timeout(BROWSER_PAGE_CLOSE_TIMEOUT):
                        page = await self.browser_context.new_page()
                except Exception:
                    LOG.warning("Failed to re-open a working page after the previous one was lost", exc_info=True)
                    return None
                await self.set_working_page(page)
                if lost_page is not None:
                    self._unreopened_page_crashes.pop(lost_page, None)
                # Whoever opens the replacement closes the crashed targets, and does it before a restore
                # that can retry for minutes: the reaper may be queued behind this lock.
                await self._close_crashed_targets()
                if restore_url and restore_url not in BLANK_PAGE_URLS:
                    try:
                        await self.navigate_to_url(page=page, url=restore_url)
                        if crash is not None:
                            crash.reopened = True
                    except Exception:
                        LOG.warning(
                            "Re-opened the working page but could not restore the URL it was on",
                            url=restore_url,
                            exc_info=True,
                        )
            finally:
                ready.set()
            LOG.info("Re-opened the working page after it was lost", url=restore_url)
            return page

    async def _close_all_other_pages(self, discard_orphaned_videos: bool = False) -> None:
        if self.external_browser:
            return
        cur_page = await self.get_working_page()
        if not self.browser_context or not cur_page:
            return
        pages = self.browser_context.pages
        for page in pages:
            if page != cur_page:
                # Every crashed page keeps its recording, not just the working one: a crashed tab can
                # still be here with its close in flight or timed out, and there is no way to tell
                # from here which one the run was driving. That keeps a spurious second RECORDING for
                # a crashed non-working tab, which is the cheaper of the two errors — the other is
                # deleting the recording of the run that just crashed.
                if discard_orphaned_videos and page not in self._crashed_pages:
                    # Tombstone before any await: set_popup_video_listener's registration for
                    # this same page may still be in flight, and must observe the tombstone
                    # whenever it resolves rather than re-appending after we remove it below.
                    self.browser_artifacts.discard_page_video(page)
                    await self._discard_video_artifact(page)
                try:
                    async with asyncio.timeout(2):
                        await page.close()
                except asyncio.TimeoutError:
                    LOG.warning("Timeout to close the page. Skip closing the page", url=page.url)
                except Exception:
                    LOG.exception("Error while closing the page", url=page.url)

    def open_pages(self) -> list[Page]:
        return list(self.browser_context.pages) if self.browser_context else []

    async def close_pages_opened_after(self, baseline_pages: set[Page]) -> None:
        # Close only pages opened after baseline_pages was captured; preserve the baseline set
        # (e.g. a pre-loop deliverable tab) and the current working page.
        if not self.browser_context or self.external_browser:
            return
        working_page = await self.get_working_page()
        for page in list(self.browser_context.pages):
            if page in baseline_pages or page is working_page:
                continue
            try:
                async with asyncio.timeout(BROWSER_PAGE_CLOSE_TIMEOUT):
                    await page.close()
            except Exception:
                LOG.warning("Error while closing loop-iteration page", url=page.url)

    async def _discard_video_artifact(self, page: Page) -> None:
        # This page never became the working page — its video must not be registered.
        video = page.video
        if not video:
            return
        page_origin = "unknown"
        try:
            page_origin = urlparse(page.url).hostname or "unknown"
        except Exception:
            pass
        try:
            path = await resolve_artifact_path(video, settings.POPUP_VIDEO_PATH_TIMEOUT_SECONDS)
        except Exception:
            LOG.warning("Could not get video path to discard orphaned artifact", page_origin=page_origin, exc_info=True)
            return
        if path is None:
            # Best-effort: leave the artifact registered rather than raising — the
            # near-empty video is uploaded as-is instead of silently disappearing.
            LOG.warning("Could not get video path to discard orphaned artifact", page_origin=page_origin)
            return
        video_artifacts = self.browser_artifacts.video_artifacts
        filtered = [va for va in video_artifacts if va.video_path != path]
        if len(filtered) != len(video_artifacts):
            LOG.debug("Discarded orphaned video artifact", video_path=path)
        self.browser_artifacts.video_artifacts = filtered

    async def check_and_fix_state(
        self,
        url: str | None = None,
        browser_context_route_policy_url: str | None = None,
        proxy_location: ProxyLocationInput = None,
        task_id: str | None = None,
        workflow_run_id: str | None = None,
        workflow_permanent_id: str | None = None,
        script_id: str | None = None,
        organization_id: str | None = None,
        extra_http_headers: dict[str, str] | None = None,
        cdp_connect_headers: dict[str, str] | None = None,
        browser_address: str | None = None,
        browser_profile_id: str | None = None,
        browser_session_id: str | None = None,
        download_binding: DownloadBinding | None = None,
        display_recording_owner_id: str | None = None,
        reconcile_persistent_init_scripts: bool = False,
        sessionless_init_script_registrations: Collection[Any] = (),
        *,
        before_navigation: Callable[[BrowserState], None] | None = None,
    ) -> None:
        self._refuse_after_connection_loss()
        if self.browser_context is None:
            if self.external_browser:
                raise ExternalBrowserUnavailable.lost()
            attached_session_id = browser_session_id or self._runtime_event_context.browser_session_id
            if attached_session_id and not browser_address:
                await app.AGENT_FUNCTION.refuse_replacement_browser(attached_session_id)
            LOG.info("creating browser context")
            previous_artifacts = self.browser_artifacts
            relaunch_profile = None
            identity = previous_artifacts._local_workflow_profile_identity if previous_artifacts else None
            if (
                previous_artifacts is not None
                and identity
                and previous_artifacts._local_profile_working_dir
                and previous_artifacts._local_profile_context_closed
                and previous_artifacts._local_profile_workflow_pending
                and (workflow_run_id, organization_id, browser_profile_id or identity[2]) == identity
                and not (browser_address or browser_session_id or self.profile_read_only)
            ):
                browser_profile_id = identity[2]
                relaunch_profile = previous_artifacts
            context = skyvern_context.current()
            effective_route_policy_url = (
                browser_context_route_policy_url or self.browser_context_route_policy_url or url
            )
            reconcile_persistent_init_scripts = reconcile_persistent_init_scripts or browser_session_id is not None
            # When recreation omits a binding, preserve the prior artifacts' binding instead of
            # downgrading to RUN_DIR.
            effective_download_binding = download_binding
            if effective_download_binding is None:
                effective_download_binding = (
                    self.browser_artifacts.download_binding if self.browser_artifacts else DownloadBinding.RUN_DIR
                )
            # A replacement can run elsewhere than the browser it replaces (a vendor creator degrading to a
            # local launch), so restamp from what its creator records instead of keeping the old runtime.
            # A relaunch of a run targeted at a machine re-attaches to the machine's browser, never a hosted one.
            machine_attach = await machine_browser_for_run(
                organization_id,
                workflow_run_id,
                task_id,
                browser_address=browser_address,
                browser_session_id=browser_session_id,
            )
            if machine_attach is not None:
                browser_address, cdp_connect_headers = (
                    machine_attach.browser_address,
                    machine_attach.cdp_connect_headers,
                )
                proxy_location, browser_profile_id, relaunch_profile = None, None, None
            sample_token = None if current_browser_acquisition_sample() else begin_browser_acquisition_sample()
            app.AGENT_FUNCTION.note_browser_relaunch(self, "relaunch")
            try:
                (
                    browser_context,
                    browser_artifacts,
                    browser_cleanup,
                ) = await BrowserContextFactory.create_browser_context(
                    self.pw,
                    url=url,
                    _browser_context_route_policy_url=effective_route_policy_url,
                    proxy_location=proxy_location,
                    task_id=task_id,
                    workflow_run_id=workflow_run_id,
                    workflow_permanent_id=workflow_permanent_id,
                    script_id=script_id,
                    organization_id=organization_id,
                    extra_http_headers=extra_http_headers,
                    cdp_connect_headers=cdp_connect_headers,
                    browser_address=browser_address,
                    browser_address_is_server_assigned=bool(context and context.browser_address_is_server_assigned),
                    browser_profile_id=browser_profile_id,
                    profile_read_only=self.profile_read_only,
                    browser_session_id=browser_session_id,
                    engine_selection=self.engine_selection,
                    download_binding=effective_download_binding,
                    display_recording_owner_id=display_recording_owner_id,
                    _reconcile_persistent_init_scripts=reconcile_persistent_init_scripts,
                    _sessionless_init_script_registrations=tuple(sessionless_init_script_registrations),
                    **({"_relaunch_profile": relaunch_profile} if relaunch_profile else {}),
                    **(
                        {"timezone_id": self.timezone_id} if self.timezone_id is not None and not machine_attach else {}
                    ),
                    **(MachineBrowserAttach.ATTACH_ONLY_KWARGS if machine_attach else {}),
                )
                self._runtime_event_context = with_acquired_browser_runtime(self._runtime_event_context)
            finally:
                close_browser_acquisition_sample(sample_token)
            self.built_with_proxy_location = proxy_location
            self.browser_context = browser_context
            self.browser_context_route_policy_url = effective_route_policy_url
            self.browser_artifacts = browser_artifacts
            if self.profile_read_only or (previous_artifacts and previous_artifacts._local_profile_working_dir):
                browser_cleanup = _chain_browser_cleanups(self.browser_cleanup, browser_cleanup)
            if relaunch_profile is not None:
                relaunch_profile._local_profile_working_dir = None
            elif previous_artifacts and previous_artifacts._local_profile_context_closed:
                previous_artifacts._local_profile_workflow_pending = False
            self.browser_cleanup = browser_cleanup
            self._browser_state_diagnostic = None
            self._ever_connected = True
            self._close_requested = False
            self._register_disconnect_listeners(browser_context)
            # Strikes describe the browser that earned them; a replacement starts even.
            skyvern_context.record_browser_success()
            LOG.info("browser context is created")
            await continue_run_recordings(browser_context, previous_artifacts, browser_artifacts)

        working_page = await self.get_working_page()
        if working_page is None:
            page: Page | None = None
            use_existing_page = False
            # Some remote browser sessions bind their capture/streaming to the
            # CDP target that existed at session creation. Opening a new tab
            # and then running _close_all_other_pages detaches that binding
            # from the page the agent actually navigates. Reuse the existing
            # page so the remote session stays aligned with the active target.
            has_remote_browser_session = bool(
                self.browser_artifacts and self.browser_artifacts.remote_browser_session_id
            )
            if (browser_address or has_remote_browser_session or self.external_browser) and len(
                self.browser_context.pages
            ) > 0:
                pages = await self.list_valid_pages()
                if pages:
                    page = pages[-1]
                    use_existing_page = True
            self._refuse_after_connection_loss()
            if page is None:
                page = await self.browser_context.new_page()

            await self.set_working_page(page, 0)
            if not use_existing_page:
                await self._close_all_other_pages(discard_orphaned_videos=True)

            if url and not _same_page_ignoring_fragment(page.url, url):
                if before_navigation is not None:
                    before_navigation(self)
                # The acquiring run covers again once the page is up; this is for what the first page shows.
                await mask_redacted_values_on_screen(self.browser_context, keep_previous=True)
                try:
                    await self.navigate_to_url(page=page, url=url)
                except Exception:
                    # A failed first navigation still leaves the working page; a cancellation starts nothing new.
                    self._note_working_page_ready(page)
                    raise
                else:
                    self._note_working_page_ready(page)
                finally:
                    # Arm ONLY around the optional initial navigate: a successful first navigation records the
                    # target page; a permanent navigation failure still records the current diagnostic/error
                    # page; the original navigation exception propagates unchanged (arm never masks it).
                    self._arm_display_recorder()
                return
            working_page = page

        # No initial navigation ran (page already existed, or no/same URL): arm now that a working page exists.
        self._note_working_page_ready(working_page)
        self._arm_display_recorder()

    def _note_working_page_ready(self, page: Page) -> None:
        # The hook only schedules; it can neither delay nor fail the run, nor mask a navigation error.
        browser_context = self.browser_context
        if browser_context is None:
            return
        try:
            app.AGENT_FUNCTION.note_working_page_ready(browser_context, page)
        except Exception:
            LOG.warning("Failed to report the working page ready", exc_info=True)

    def begin_navigation(self) -> None:
        browser_context = getattr(self, "_browser_context", None)
        interceptor = getattr(browser_context, "_skyvern_cdp_download_interceptor", None)
        consume_auth_challenges = getattr(interceptor, "consume_navigation_auth_challenges", None)
        if consume_auth_challenges is not None:
            consume_auth_challenges()

    async def record_navigation_result(self, error: BaseException | None, url: str | None = None) -> None:
        browser_context = getattr(self, "_browser_context", None)
        interceptor = getattr(browser_context, "_skyvern_cdp_download_interceptor", None)
        consume_auth_challenges = getattr(interceptor, "consume_navigation_auth_challenges", None)
        proxy_auth_rejection_seen, auth_challenge_seen = (
            consume_auth_challenges() if consume_auth_challenges is not None else (False, False)
        )
        context = skyvern_context.current()
        browser_address = getattr(self, "_browser_address", None)
        if not browser_address or context is None or not context.browser_address_is_server_assigned:
            return

        run_id = (
            context.workflow_run_id or getattr(self, "_navigation_run_id", None) or context.task_id or context.run_id
        )
        try:
            if error is None:
                if (
                    url is not None
                    and urlparse(url).scheme.lower() in {"http", "https"}
                    and getattr(interceptor, "proxy_auth_credentials", None)
                ):
                    await asyncio.wait_for(
                        app.AGENT_FUNCTION.record_server_assigned_address_navigation_success(
                            browser_address=browser_address,
                            run_id=run_id,
                        ),
                        timeout=BROWSER_ADDRESS_RESULT_TIMEOUT_SECONDS,
                    )
            else:
                if not getattr(interceptor, "proxy_auth_credentials", None) or (
                    auth_challenge_seen and not proxy_auth_rejection_seen
                ):
                    return
                nav_error_code = (
                    error.nav_error_code
                    if isinstance(error, FailedToNavigateToUrl)
                    else driver_nav_error_code(str(error))
                )
                await asyncio.wait_for(
                    app.AGENT_FUNCTION.record_server_assigned_address_navigation_failure(
                        browser_address=browser_address,
                        nav_error_code=nav_error_code,
                        run_id=run_id,
                        workflow_permanent_id=context.workflow_permanent_id,
                    ),
                    timeout=BROWSER_ADDRESS_RESULT_TIMEOUT_SECONDS,
                )
        except Exception:
            LOG.warning(
                "Failed to record a navigation result against the run's assigned browser address",
                exc_info=True,
            )

    def _arm_display_recorder(self) -> None:
        """Begin the whole-display recorder's timeline once a working page exists (two-phase capture,
        SKY-15466). Exactly-once and ownership-neutral in the recorder; a failed arm is surfaced, never raised."""
        recorder = self.browser_artifacts._display_recorder if self.browser_artifacts else None
        if isinstance(recorder, DisplayRecorder) and not recorder.arm_capture():
            LOG.warning(
                "Whole-display recorder arm signal was not delivered; run may record no frames",
                display_recording_owner_id=recorder.owner_id,
            )

    async def _wait_for_settle(self) -> None:
        total_wait_ms = SETTLE_TIME_MS
        if SETTLE_JITTER_MS > 0:
            total_wait_ms += random.randint(0, SETTLE_JITTER_MS)
        await asyncio.sleep(total_wait_ms / 1000)

    def _site_error_for_response(self, page: Page, response: Response | None) -> StartUrlSiteError | None:
        return self.site_request_error(page, getattr(response, "request", None), getattr(response, "status", None))

    def _error_response(self, page: Page, response: Response | None) -> StartUrlSiteError | None:
        status = getattr(response, "status", None)
        if type(status) is not int or status < 400:
            return None
        return self._response_document(page, getattr(response, "request", None), status)

    @staticmethod
    def observe_action_frame(page: Page, frame: Frame) -> None:
        # Reuse the commit event on the selected child only. Raw CDP frames expose their loader directly.
        if frame is not page.main_frame and not isinstance(frame, _FrameIdentified):
            if not hasattr(frame, "_skyvern_action_navigation"):
                frame._skyvern_action_navigation = _MainFrameNavigation(page, child=frame)  # type: ignore[attr-defined]

    @staticmethod
    async def wait_for_child_action_commit(
        page: Page,
        frame: Frame,
        request: Request,
        *,
        deadline: float,
        wake: asyncio.Event,
        still_retained: Callable[[], bool],
    ) -> bool:
        """Wait only for the captured Playwright request to commit in its existing child tracker."""
        if not isinstance(frame, Frame) or not isinstance(request, Request) or frame is page.main_frame:
            return False
        tracker = getattr(frame, "_skyvern_action_navigation", None)
        emitter = frame._impl_obj._event_emitter
        if tracker is None or tracker._commit_emitter_ref is None or tracker._commit_emitter_ref() is not emitter:
            return False

        def live() -> bool:
            return (
                not page.is_closed()
                and frame.page is page
                and not frame.is_detached()
                and not tracker.closed
                and getattr(frame, "_skyvern_action_navigation", None) is tracker
                and still_retained()
            )

        if tracker.document_id is not None or not live() or asyncio.get_running_loop().time() >= deadline:
            return False
        channel = request._impl_obj._channel
        matched = False

        def committed(event: dict[str, Any]) -> None:
            nonlocal matched
            document = event.get("newDocument")
            if document is None and "error" not in event:
                return  # Same-document notification.
            matched = (
                not wake.is_set()
                and live()
                and "error" not in event
                and document is not None
                and document.get("request") is channel
                and tracker.document_id == request._impl_obj._guid
            )
            wake.set()

        def gone(*_: object) -> None:
            nonlocal matched
            matched = False
            wake.set()

        def frame_detached(detached: Frame) -> None:
            if detached is frame:
                gone()

        def new_request(other: Request) -> None:
            if other is not request and other.is_navigation_request() and other.frame is frame:
                gone()

        def failed(other: Request) -> None:
            if other is request:
                gone()

        registrations: tuple[tuple[Any, str, Callable[..., None]], ...] = (
            (emitter, "navigated", committed),
            (page, "framedetached", frame_detached),
            (page, "close", gone),
            (page, "crash", gone),
            (page, "request", new_request),
            (page, "requestfailed", failed),
        )
        installed = []
        try:
            for sender, name, listener in registrations:
                sender.on(name, listener)
                installed.append((sender, name, listener))
            if not live() or tracker.document_id is not None:
                return False
            try:
                async with asyncio.timeout_at(deadline):
                    await wake.wait()
            except TimeoutError:
                return False
            return matched and live() and tracker.document_id == request._impl_obj._guid
        finally:
            for sender, name, listener in reversed(installed):
                sender.remove_listener(name, listener)

    def site_request_error(
        self, page: Page, request: Request | None, status: int | None, *, frame: Frame | None = None
    ) -> StartUrlSiteError | None:
        if type(status) is not int or not 500 <= status < 600:
            return None
        return self._response_document(page, request, status, frame=frame)

    def _response_document(
        self, page: Page, request: Request | None, status: int, *, frame: Frame | None = None
    ) -> StartUrlSiteError | None:
        document_id = getattr(request, "loader_id", None) or getattr(getattr(request, "_impl_obj", None), "_guid", None)
        if type(document_id) is not str:
            return None
        owner = frame.page if frame is not None else page
        navigation = getattr(self, "_main_frame_navigations", {}).get(owner)
        if frame is not None and frame is not owner.main_frame:
            navigation = getattr(frame, "_skyvern_action_navigation", None)
        if navigation is None and not isinstance(frame, _FrameIdentified):
            return None
        if getattr(navigation, "closed", False):
            return None
        # Playwright announces an owned popup after its first document commits. If no later commit
        # was observed, the capture's exact initial request supplies that commit's identity.
        if owner is not page and navigation is not None and navigation.document_id is None:
            navigation.document_id = getattr(frame, "loader_id", document_id)

        def document_is_current() -> bool:
            current = navigation.document_id if navigation is not None else getattr(frame, "loader_id", None)
            return (
                not owner.is_closed()
                and not getattr(navigation, "closed", False)
                and (frame is None or not frame.is_detached())
                and (frame is not None and frame is not page.main_frame or self.__page is page)
                and current == document_id
            )

        async def is_current() -> bool:
            if navigation is not None and navigation.document_id != document_id:
                return False
            return await self.get_working_page(prune_excess_pages=False) is owner and document_is_current()

        return StartUrlSiteError(status, is_current, document_is_current)

    def record_action_site_error(
        self, task_id: str, started_at: datetime | None, action: Action, evidence: StartUrlSiteError | None
    ) -> int | None:
        self._action_site_error = None
        if evidence and action.step_id is not None and action.action_order is not None:
            self._action_site_error = (task_id, started_at, (action.step_id, action.action_order), evidence)
        return evidence.status if evidence else None

    def revoked_site_action(self, task_id: str, started_at: datetime | None) -> tuple[str, int] | None:
        receipt = getattr(self, "_action_site_error", None)
        if receipt is not None and (task_id, started_at) == receipt[:2] and not receipt[3].document_is_current():
            return receipt[2]
        return None

    async def navigate_to_url(
        self,
        page: Page,
        url: str,
        retry_times: int = NAVIGATION_MAX_RETRY_TIME,
        wait_until: Literal["load", "domcontentloaded", "commit"] = "load",
    ) -> int | None:
        self.last_navigation_site_error = None
        self.last_navigation_error = None
        self._refuse_after_connection_loss()
        cover_opened_redacted_values(page, url)
        site_error: StartUrlSiteError | None = None
        error_response: StartUrlSiteError | None = None

        async def goto(strategy: str) -> object:
            nonlocal site_error, error_response
            response = await certificate_retry.goto(
                page, url, place="start_url", timeout=settings.BROWSER_LOADING_TIMEOUT_MS, wait_until=strategy
            )
            site_error = self._site_error_for_response(page, response)
            error_response = self._error_response(page, response)
            return response

        browser_context = getattr(self, "_browser_context", None)
        downloads_before = len(download_urls_for_page(browser_context, page) or [])
        navigation_urls: set[str] = set()

        def _on_request(request: Request) -> None:
            try:
                if request.is_navigation_request() and request.frame == page.main_frame:
                    navigation_urls.add(request.url)
            except Exception:
                # A service worker's request has no frame, so Playwright raises instead of returning one.
                LOG.debug("Navigation request listener skipped a request", exc_info=True)

        page.on("request", _on_request)
        self.begin_navigation()
        try:
            status = await navigate_with_retry(
                navigate=goto,
                url=url,
                retry_times=retry_times,
                settle=self._wait_for_settle,
                wait_until=wait_until,
                stop_retrying=lambda: self.get_browser_connection_loss() is not None,
                download_started=lambda: _navigation_started_download(
                    browser_context, page, downloads_before, navigation_urls
                ),
                page=page,
            )
        except NavigationStartedDownload:
            # The server answered with a file, so the address and proxy worked.
            await self.record_navigation_result(None, url=url)
            raise
        except Exception as navigation_error:
            await self.record_navigation_result(navigation_error)
            raise
        finally:
            page.remove_listener("request", _on_request)
        self.last_navigation_error = error_response
        self.last_navigation_site_error = site_error
        await self.record_navigation_result(None, url=url)
        await self._wait_for_challenge_solver(page=page)
        return status

    async def _wait_for_challenge_solver(self, page: Page) -> None:
        await app.AGENT_FUNCTION.wait_for_challenge_solver(page=page)

    async def get_working_page(self, *, prune_excess_pages: bool = True) -> Page | None:
        await self._working_page_ready.wait()
        if self.__page is None or self.browser_context is None:
            return None

        context = skyvern_context.current()
        named_tab = context.inline_action_page if context is not None else None
        if named_tab is not None and named_tab in await self.list_valid_pages(max_pages=0):
            return named_tab

        # A caller reading the selection on someone else's behalf passes False so the read itself
        # never closes a tab; max_pages <= 0 lists without pruning, as set_active_page's opt-out does.
        pages = await self.list_valid_pages(settings.BROWSER_MAX_PAGES_NUMBER if prune_excess_pages else 0)
        if len(pages) == 0:
            LOG.info("No http, https or blank page found in the browser context, return None")
            return None

        # Honor a tab explicitly selected via NEW_TAB/SWITCH_TAB while it is still open.
        # A genuinely new tab auto-takes focus, preserving legacy last-page behavior; a
        # recoverable blank marker from a download flow does not break the selected-tab pin.
        active_page = self.__active_page
        if active_page is not None and not active_page.is_closed() and active_page in pages:
            if all(page in self.__active_page_known_pages for page in pages):
                self.__page = active_page
                return active_page

            new_pages = [page for page in pages if page not in self.__active_page_known_pages]
            if new_pages and all(page.url in RECOVERABLE_BLANK_PAGE_URLS for page in new_pages):
                # Do not add marker pages to known_pages; they should remain ignored until closed.
                self.__page = active_page
                return active_page

        # No (or stale) pin: fall back to the newest valid page.
        self.__active_page = None
        self.__active_page_known_pages = set()
        last_page = pages[-1]
        if self.__page == last_page:
            return self.__page
        await self.set_working_page(last_page, len(pages) - 1)
        return last_page

    async def list_valid_pages(self, max_pages: int = settings.BROWSER_MAX_PAGES_NUMBER) -> list[Page]:
        # List all valid pages(blank page, and http/https page) in the browser context, up to max_pages
        # MSEdge CDP bug(?)
        # when using CDP connect to a MSEdge, the download hub will be included in the context.pages
        if self.browser_context is None:
            return []

        pages = [
            http_page
            for http_page in self.browser_context.pages
            if http_page not in self._crashed_pages and is_selectable_page_url(http_page.url)
        ]

        if max_pages <= 0 or self.external_browser or len(pages) <= max_pages:
            return pages

        # Oldest first, skipping the selected tab: a code block can switch to an older tab, and
        # closing it here would leave get_working_page resuming on the newest one. Skipping it costs
        # the next-oldest page instead, so the list still comes back within the cap.
        active_page = self.__active_page
        excess = len(pages) - max_pages
        closing_pages: list[Page] = []
        for page in pages:
            if len(closing_pages) == excess:
                break
            if page is not active_page and not _is_tab_of_inline_action(page):
                closing_pages.append(page)
        closing_ids = {id(page) for page in closing_pages}
        reserved_pages = [page for page in pages if id(page) not in closing_ids]
        LOG.warning(
            "The page number exceeds the limit, closing the oldest pages. It might cause the video missing",
            closing_pages=closing_pages,
        )
        for page in closing_pages:
            try:
                async with asyncio.timeout(BROWSER_PAGE_CLOSE_TIMEOUT):
                    await page.close()
            except Exception:
                LOG.warning("Error while closing the page", exc_info=True)

        return reserved_pages

    async def validate_browser_context(self, page: Page) -> bool:
        # validate the content
        try:
            skyvern_frame = await SkyvernFrame.create_instance(frame=page, engine_selection=self.engine_selection)
            html = await skyvern_frame.get_content()
        except Exception:
            LOG.error(
                "Error happened while getting the first page content",
                exc_info=True,
            )
            return False

        if "Bad gateway error" in html:
            LOG.warning("Bad gateway error on the page, recreate a new browser context with another proxy node")
            return False

        if "client_connect_forbidden_host" in html:
            LOG.warning(
                "capture the client_connect_forbidden_host error on the page, recreate a new browser context with another proxy node"
            )
            return False

        return True

    async def must_get_working_page(self) -> Page:
        return await self.__assert_page()

    async def set_working_page(self, page: Page | None, index: int = 0) -> None:
        self.__page = page
        if page is None:
            self.__active_page = None
            self.__active_page_known_pages = set()

    async def set_active_page(self, page: Page, *, prune_excess_pages: bool = True) -> None:
        self.__active_page = page
        self.__page = page
        # list_valid_pages closes the oldest tabs past the cap, and the snapshot below only needs to
        # know which pages existed. A caller that is pinning a tab on someone else's behalf passes
        # False so pinning never closes a tab; max_pages <= 0 lists without pruning.
        max_pages = settings.BROWSER_MAX_PAGES_NUMBER if prune_excess_pages else 0
        self.__active_page_known_pages = set(await self.list_valid_pages(max_pages))

    async def get_or_create_page(
        self,
        url: str | None = None,
        proxy_location: ProxyLocationInput = None,
        task_id: str | None = None,
        workflow_run_id: str | None = None,
        workflow_permanent_id: str | None = None,
        script_id: str | None = None,
        organization_id: str | None = None,
        extra_http_headers: dict[str, str] | None = None,
        cdp_connect_headers: dict[str, str] | None = None,
        browser_address: str | None = None,
        browser_profile_id: str | None = None,
        browser_session_id: str | None = None,
        navigation_run_id: str | None = None,
        before_navigation: Callable[[BrowserState], None] | None = None,
    ) -> Page:
        if browser_address is not None:
            self._browser_address = browser_address
        if navigation_run_id or workflow_run_id or task_id:
            self._navigation_run_id = navigation_run_id or workflow_run_id or task_id
        page = await self.get_working_page()
        if page is not None:
            return page

        abandoned_cleanup: BrowserCleanupFunc = None

        async def fix_state() -> None:
            nonlocal abandoned_cleanup
            try:
                await self.check_and_fix_state(
                    url=url,
                    proxy_location=proxy_location,
                    task_id=task_id,
                    workflow_run_id=workflow_run_id,
                    workflow_permanent_id=workflow_permanent_id,
                    script_id=script_id,
                    organization_id=organization_id,
                    extra_http_headers=extra_http_headers,
                    cdp_connect_headers=cdp_connect_headers,
                    browser_address=browser_address,
                    browser_profile_id=browser_profile_id,
                    browser_session_id=browser_session_id,
                    before_navigation=before_navigation,
                )
            finally:
                # A draw we walked away from owns a browser, an egress proxy and extension copies, and the
                # rebuild below replaces browser_cleanup with the new launch's. The run makes one cleanup
                # pass, so the abandoned launch's teardown has to ride on the replacement's or it never runs.
                if abandoned_cleanup is not None:
                    self.browser_cleanup = _chain_browser_cleanups(abandoned_cleanup, self.browser_cleanup)
                    abandoned_cleanup = None

        draw = 1
        while True:
            try:
                await fix_state()
                break
            except Exception as e:
                # Recreating the context draws a different proxy node, and no proxy node can invent an
                # address record for a host that has none.
                if isinstance(e, UnresolvableNavigationHost):
                    raise
                error_message = e.error_message if isinstance(e, FailedToNavigateToUrl) else str(e)
                if is_permanent_navigation_error(error_message) or certificate_retry.refused_alike(self.__page):
                    raise
                if "net::ERR" not in error_message:
                    raise
                draws_allowed = (
                    PROXY_TRANSPORT_NAV_MAX_BROWSER_DRAWS
                    if is_proxy_transport_navigation_error(error_message)
                    else NAV_ERROR_MAX_BROWSER_DRAWS
                )
                if draw >= draws_allowed:
                    raise
                if not await self.close_current_open_page():
                    LOG.warning("Failed to close the current open page")
                    raise
                if not (self.profile_read_only or self.browser_artifacts._local_profile_working_dir):
                    abandoned_cleanup = _chain_browser_cleanups(abandoned_cleanup, self.browser_cleanup)
                LOG.info(
                    "Navigation failed before a page was ready; drawing another browser",
                    draw=draw,
                    draws_allowed=draws_allowed,
                    nav_error_code=driver_nav_error_code(error_message),
                )
                draw += 1
        page = await self.__assert_page()

        if not await self.validate_browser_context(await self.get_working_page()):
            if not await self.close_current_open_page():
                LOG.warning("Failed to close the current open page, going to skip the browser context validation")
                return page
            if not (self.profile_read_only or self.browser_artifacts._local_profile_working_dir):
                abandoned_cleanup = self.browser_cleanup
            await fix_state()
            page = await self.__assert_page()
        return page

    def _watch_context_for_crashes(self, context: BrowserContext) -> None:
        if context not in self._disconnect_listener_contexts:
            try:
                context.on("close", self._on_browser_context_closed)
                context.on("page", self._watch_new_page)
                self._disconnect_listener_contexts.add(context)
            except Exception:
                LOG.debug("Failed to register browser context disconnect listener", exc_info=True)

        # The "page" event only fires for tabs opened after registration, and both call sites can
        # attach to a context that already has pages.
        try:
            for existing_page in list(context.pages):
                self._watch_page_for_crash(existing_page)
        except Exception:
            LOG.debug("Failed to sweep existing pages for crash listeners", exc_info=True)

    def _register_disconnect_listeners(self, context: BrowserContext) -> None:
        self._watch_context_for_crashes(context)
        future = driver_transport_error_future(self.pw)
        if future is not None and context not in self._driver_listener_contexts:
            state_ref, context_ref = weakref.ref(self), weakref.ref(context)
            driver = self.pw

            def observe_transport_loss(finished: asyncio.Future[None]) -> None:
                if finished.cancelled() or finished.exception() is None:
                    return
                state, observed_context = state_ref(), context_ref()
                if state is not None and observed_context is not None:
                    state._on_driver_transport_lost(driver, observed_context)

            future.add_done_callback(observe_transport_loss)
            self._driver_listener_contexts.add(context)
        try:
            browser = context.browser
        except Exception:
            LOG.debug("Failed to read browser for disconnect listener registration", exc_info=True)
            return
        if browser is None:
            return
        try:
            if browser is not self._disconnect_listener_browser:
                browser.on("disconnected", self._on_browser_disconnected)
            self._disconnect_listener_browser = browser
            self._disconnect_listener_browser_context = context
        except Exception:
            LOG.debug("Failed to register browser disconnect listener", exc_info=True)

    def _watch_new_page(self, page: Page) -> None:
        # A page opened by new_page() is announced before it sends any request, so its observer sees every one. A popup
        # can send its first request before it is announced, so its requests are never known to be complete.
        try:
            from_creation = page._impl_obj._opener is None
        except Exception:
            from_creation = False
        self._watch_page_for_crash(page, observed_from_creation=from_creation)

    def _watch_page_for_crash(self, page: Page, *, observed_from_creation: bool = False) -> None:
        if page not in self._crash_listener_pages:
            try:
                page.on("crash", self._on_page_crashed)
                self._crash_listener_pages.add(page)
            except Exception:
                LOG.debug("Failed to register page crash listener", exc_info=True)
        self._observe_main_frame_navigation(page, observed_from_creation=observed_from_creation)

    def _observe_main_frame_navigation(self, page: Page, *, observed_from_creation: bool = False) -> None:
        if page in self._main_frame_navigations:
            return
        try:
            self._main_frame_navigations[page] = _MainFrameNavigation(
                page, observed_from_creation=observed_from_creation
            )
            page._skyvern_site_error = weakref.WeakMethod(self._site_error_for_response)  # type: ignore[attr-defined]
        except Exception:
            LOG.debug("Failed to observe main-frame navigation", exc_info=True)

    def _release_main_frame_navigations(self) -> None:
        navigations = list(self._main_frame_navigations.values())
        self._main_frame_navigations = weakref.WeakKeyDictionary()
        for navigation in navigations:
            navigation.detach()

    def committed_document_navigation(self, page: Page) -> DocumentNavigation | None:
        navigation = self._main_frame_navigations.get(page)
        return navigation.committed_document if navigation is not None else None

    async def wait_for_main_frame_navigation(self, page: Page, deadline: float) -> None:
        navigation = self._main_frame_navigations.get(page)
        if navigation is None or navigation.started_at is None or not navigation.is_pending:
            return
        # The navigation's own loading budget also caps the wait, so a later scrape cannot restart it.
        waited_from = time.monotonic()
        await navigation.wait(min(deadline, navigation.started_at + settings.BROWSER_LOADING_TIMEOUT_MS / 1000))
        LOG.info(
            "Waited for an in-flight page navigation before scraping",
            settled=not navigation.is_pending and not navigation.closed,
            waited_ms=int((time.monotonic() - waited_from) * 1000),
        )

    def _on_page_crashed(self, page: Page) -> None:
        # A crashed tab stays in context.pages and keeps winning get_working_page, so later operations
        # and CDP attaches land on a dead target. Closing it lets _reopen_lost_working_page recover.
        if page not in self._crashed_pages and page.context is self.browser_context:
            log_browser_runtime_event(
                LOG,
                "Page crashed; closing the crashed tab so a replacement can be opened",
                context=self._runtime_event_context,
                event="page_crash",
                reason="page_crash",
                observation_source="page_event",
                expected=False,
                run_phase=self._run_phase,
            )
            crash = PageCrashRecord(crashed_at=datetime.now(UTC), crashed_url=page.url, cause="page_crash")
            self._page_crash_records.append(crash)
            self._unreopened_page_crashes[page] = crash
        # Recorded before the close is scheduled: the close is a detached task, and until it lands the
        # crashed page is still in context.pages. Callers in that window must not be handed it.
        self._crashed_pages.add(page)
        if self.external_browser:
            return
        try:
            task = asyncio.get_running_loop().create_task(self._close_crashed_page(page))
        except RuntimeError:
            LOG.debug("No running event loop to close the crashed page on", exc_info=True)
            return
        self._own_detached_task(task, "close_crashed_page")

    async def _close_crashed_page(self, page: Page) -> None:
        self._crashed_pages.add(page)
        context = self.browser_context
        if context is None or any(other is not page and other not in self._crashed_pages for other in context.pages):
            await self._close_crashed_target(page)
            return
        # A headed Chromium on Linux exits when its last tab closes, and a persistent-session pod runs
        # exactly that: closing a crashed only-tab took the whole browser and its CDP endpoint with it,
        # leaving the pod answering 502 until its timeout. Reopen first so the browser always keeps a
        # window; the recovery closes the crashed target the moment a replacement exists, whichever
        # caller opened it. If none can be opened, leave the crashed tab: it is already excluded from
        # selection, and a stranded tab is recoverable where a dead browser is not.
        if await self._reopen_lost_working_page() is None:
            LOG.warning(
                "Could not open a replacement for the crashed last tab; leaving it open so the browser stays alive",
                url=page.url,
            )

    async def _close_crashed_targets(self) -> None:
        for page in list(self._crashed_pages):
            await self._close_crashed_target(page)

    async def _close_crashed_target(self, page: Page) -> None:
        if page in self._crashed_targets_closing:
            return
        self._crashed_targets_closing.add(page)
        # The crash event fires once. Excluding the page from selection keeps this process healthy, but
        # only closing the target unblocks later CDP attaches, so a hung close is retried up to
        # CRASHED_PAGE_CLOSE_ATTEMPTS before the target is reported stranded. Bounded by racing the
        # close rather than by asyncio.timeout, for the reason _run_bounded_detachable already
        # documents: a Playwright close can ignore the cancel a timeout delivers, and that would look
        # like success here and skip the retry. A close that raises has finished, so it is not retried.
        closing: asyncio.Task[None] | None = None
        try:
            for _ in range(CRASHED_PAGE_CLOSE_ATTEMPTS):
                closing = asyncio.ensure_future(page.close())
                done, _pending = await asyncio.wait({closing}, timeout=BROWSER_PAGE_CLOSE_TIMEOUT)
                if closing not in done:
                    closing.cancel()
                    self._own_detached_task(closing, "close_crashed_page_attempt")
                    continue
                error = closing.exception() if not closing.cancelled() else None
                if error is not None:
                    LOG.warning("Error while closing a crashed page", url=page.url, error_type=type(error).__name__)
                return
            LOG.warning("Timeout closing a crashed page; the target stays stranded", url=page.url)
        except asyncio.CancelledError:
            # The owner (a cancelled caller's recovery) leaves mid-close: hand the attempt off and unmark
            # the target so the next reaper or recovery retries instead of skipping a close nobody drives.
            if closing is not None and not closing.done():
                closing.cancel()
                self._own_detached_task(closing, "close_crashed_page_attempt")
            self._crashed_targets_closing.discard(page)
            raise

    def _on_browser_context_closed(self, context: BrowserContext) -> None:
        if context is not self.browser_context:
            if self._reconnect_stale_observer is not None:
                self._reconnect_stale_observer(context, "context")
            return
        self._sessionless_init_script_registrations = []
        self._record_disconnect(
            "browser_context_close_event",
            event="browser_context_close",
            observation_source="browser_event",
        )

    def _on_browser_disconnected(self, browser: Browser) -> None:
        context = self.browser_context
        current_generation = False
        if browser is self._disconnect_listener_browser and context is not None:
            try:
                current_generation = context.browser is browser
            except Exception:
                # The registered event remains authoritative when Playwright's property fails during disconnect.
                current_generation = context is self._disconnect_listener_browser_context
        if not current_generation:
            if self._reconnect_stale_observer is not None:
                self._reconnect_stale_observer(browser, "browser")
            return
        self._record_disconnect(
            "browser_disconnected_event",
            event="browser_disconnected",
            observation_source="browser_event",
        )

    def _on_driver_transport_lost(self, driver: Playwright, context: BrowserContext) -> None:
        if driver is not self.pw or context is not self.browser_context:
            if self._reconnect_stale_observer is not None:
                self._reconnect_stale_observer(driver, "driver")
            return
        self._record_disconnect("playwright_driver_transport_lost", observation_source="driver_event")

    def _observe_current_driver_loss(self) -> None:
        future = driver_transport_error_future(self.pw)
        if (
            self.browser_context is not None
            and future is not None
            and future.done()
            and not future.cancelled()
            and future.exception() is not None
        ):
            self._on_driver_transport_lost(self.pw, self.browser_context)

    def record_connection_probe_failure(
        self, context: BrowserContext | None, driver: Playwright, *, timed_out: bool = False
    ) -> None:
        if context is not self.browser_context or driver is not self.pw:
            return
        self._record_disconnect(
            "browser_round_trip_timeout" if timed_out else "browser_round_trip_failed",
            disconnect_evidence="round_trip_timeout" if timed_out else "round_trip_failure",
        )

    def _classify_disconnect(
        self, reason: str, event: str, evidence: DisconnectEvidence, expected: bool, driver: Playwright
    ) -> tuple[DisconnectKind, DisconnectEvidence]:
        if expected:
            return "intentional_teardown", "teardown_intent"
        future = driver_transport_error_future(driver)
        if future is not None and future.done() and not future.cancelled() and future.exception() is not None:
            return "driver_transport_loss", "transport_error_future"
        if event == "browser_disconnected":
            return "browser_disconnected", "browser_event"
        if event == "browser_context_close":
            return "context_closed", "context_event"
        if reason == "browser_context_disconnected":
            return "browser_disconnected", evidence
        if reason in {"browser_context_close_called", "browser_context_closed"}:
            return "context_closed", evidence
        return "connection_unusable", evidence

    def _record_disconnect(
        self,
        reason: str,
        *,
        event: str = "browser_context_disconnected",
        observation_source: Literal["liveness_probe", "browser_event", "driver_event"] = "liveness_probe",
        disconnect_evidence: DisconnectEvidence = "liveness_state",
    ) -> None:
        if not self._ever_connected:
            return
        observation = self._make_runtime_end_observation(
            reason,
            context=self.browser_context,
            driver=self.pw,
            browser_session_id=self.browser_artifacts.remote_browser_session_id if self.browser_artifacts else None,
            close_requested=self._close_requested,
            event=event,
            observation_source=observation_source,
            disconnect_evidence=disconnect_evidence,
            provider_session_id=self.browser_artifacts.provider_session_id if self.browser_artifacts else None,
        )
        # Before the first-diagnostic dedupe: a probe failure may already have latched the diagnostic.
        self._latch_connection_loss(observation)
        if self._browser_state_diagnostic is not None:
            return
        pending = self._deferred_runtime_end
        if (
            self._runtime_events_deferred
            and pending is not None
            and pending.context is self.browser_context
            and pending.driver is self.pw
        ):
            return
        if self._runtime_events_deferred:
            self._deferred_runtime_end = observation
            return
        self._publish_runtime_end(observation)

    def _make_runtime_end_observation(
        self,
        reason: str,
        *,
        context: BrowserContext | None,
        driver: Playwright,
        browser_session_id: str | None,
        close_requested: bool,
        event: str = "browser_context_disconnected",
        observation_source: Literal["liveness_probe", "browser_event", "driver_event"] = "liveness_probe",
        disconnect_evidence: DisconnectEvidence = "liveness_state",
        provider_session_id: str | None = None,
    ) -> _RuntimeEndObservation:
        disconnect_observed_at = datetime.now(UTC)
        diagnostic = BrowserStateDiagnostic(
            reason=reason,
            disconnect_observed_at=disconnect_observed_at,
            browser_session_id=browser_session_id,
            event=event,
            observation_source=observation_source,
        )
        expected_reason = self._expected_runtime_ends.get(context) if context else None
        runtime_reason: RuntimeEventReason
        if expected_reason is not None:
            runtime_reason = expected_reason
        elif close_requested:
            runtime_reason = "normal_close"
        elif event == "browser_context_close":
            runtime_reason = "context_closed"
        elif event == "browser_disconnected":
            runtime_reason = "browser_disconnected"
        else:
            runtime_reason = "connection_unusable"
        expected = expected_reason is not None or close_requested
        disconnect_kind, disconnect_evidence = self._classify_disconnect(
            reason, event, disconnect_evidence, expected, driver
        )
        return _RuntimeEndObservation(
            context=context,
            driver=driver,
            diagnostic=diagnostic,
            reason=runtime_reason,
            source=observation_source,
            expected=expected,
            kind=disconnect_kind,
            evidence=disconnect_evidence,
            close_requested=close_requested,
            run_phase=self._run_phase,
            provider_session_id=provider_session_id if observation_source == "browser_event" and not expected else None,
        )

    def _replay_deferred_runtime_end(self) -> None:
        if self._runtime_events_deferred:
            return
        retired = self._deferred_retired_runtime_ends
        self._deferred_retired_runtime_ends = []
        for observation, context in retired:
            self._log_runtime_end(observation, context)
        pending = self._deferred_runtime_end
        self._deferred_runtime_end = None
        if pending is not None:
            self._publish_runtime_end(pending)

    def _record_retired_runtime_end(
        self, observation: _RuntimeEndObservation, context: BrowserRuntimeLogContext
    ) -> None:
        # A retired generation keeps its owner but must never latch a diagnostic on the replacement.
        if self._runtime_events_deferred:
            self._deferred_retired_runtime_ends.append((observation, context))
        else:
            self._log_runtime_end(observation, context)

    def _publish_runtime_end(self, observation: _RuntimeEndObservation) -> None:
        if (
            self._browser_state_diagnostic is not None
            or observation.context is not self.browser_context
            or observation.driver is not self.pw
        ):
            return
        self._browser_state_diagnostic = observation.diagnostic
        self._log_runtime_end(observation, self._runtime_event_context)

    def _log_runtime_end(self, observation: _RuntimeEndObservation, context: BrowserRuntimeLogContext) -> None:
        diagnostic = observation.diagnostic
        log_browser_runtime_event(
            LOG,
            "Browser state disconnected",
            context=context,
            event="runtime_ended",
            reason=observation.reason,
            observation_source=observation.source,
            expected=observation.expected,
            run_phase=observation.run_phase,
            disconnect_kind=observation.kind,
            disconnect_evidence=observation.evidence,
            disconnect_reason=diagnostic.reason,
            disconnect_event=diagnostic.event,
            disconnect_observed_at=diagnostic.disconnect_observed_at.isoformat(),
            disconnect_observation_source=observation.source,
            close_requested=observation.close_requested,
            remote_browser_session_id=diagnostic.browser_session_id or observation.provider_session_id,
        )

    def get_browser_state_diagnostic(self) -> BrowserStateDiagnostic | None:
        return self._browser_state_diagnostic

    def _run_owner(self) -> str | None:
        return self._runtime_event_context.workflow_run_id or self._runtime_event_context.task_id

    def _latch_connection_loss(self, observation: _RuntimeEndObservation) -> None:
        owner = self._run_owner()
        # No run owns an unbound or not-yet-published state, so its loss is not a run's terminal fact.
        if (
            owner is None
            or self._runtime_events_deferred
            or observation.source != "browser_event"
            or observation.expected
            or observation.run_phase != "active"
            or observation.context is None
            or observation.context is not self.browser_context
            or observation.driver is not self.pw
            or (self._connection_loss is not None and self._connection_loss[0] == owner)
        ):
            return
        self._connection_loss = (owner, observation.diagnostic)

    @property
    def page_crash_records(self) -> Sequence[PageCrashRecord]:
        return self._page_crash_records

    def get_browser_connection_loss(self) -> BrowserStateDiagnostic | None:
        if self._connection_loss is None or self._connection_loss[0] != self._run_owner():
            return None
        return self._connection_loss[1]

    @property
    def active_run_owner(self) -> str | None:
        return None if self._run_released else self._run_owner()

    def _refuse_after_connection_loss(self) -> None:
        # Reconnect, context rebuild and navigation for the owning run stop here, before any side effect.
        connection_loss = self.get_browser_connection_loss()
        if connection_loss is not None:
            raise MissingBrowserState(
                task_id=self._runtime_event_context.task_id,
                workflow_run_id=self._runtime_event_context.workflow_run_id,
                diagnostic=connection_loss,
                detected_at=datetime.now(UTC),
                failure_reason=BROWSER_CONNECTION_LOST_ERROR_CODE,
            )

    def _connection_status(self) -> tuple[bool, str | None]:
        stopped = browser_context_stopped_reason(self.browser_context)
        return stopped is None, stopped

    def is_connected(self) -> bool:
        connected, reason = self._connection_status()
        if not connected and reason is not None:
            self._record_disconnect(reason)
        return connected

    async def reconnect(
        self,
        proxy_location: ProxyLocationInput = None,
        task_id: str | None = None,
        workflow_run_id: str | None = None,
        workflow_permanent_id: str | None = None,
        browser_context_route_policy_url: str | None = None,
        organization_id: str | None = None,
        extra_http_headers: dict[str, str] | None = None,
        cdp_connect_headers: dict[str, str] | None = None,
        browser_address: str | None = None,
        browser_profile_id: str | None = None,
        browser_session_id: str | None = None,
        stale_context_is_unusable: bool = False,
    ) -> None:
        self._refuse_after_connection_loss()
        # Rebuild through a fresh Playwright driver only after the old connection is known dead or
        # an explicitly unusable connection has completed bounded shutdown.
        stale_pw = self.pw
        stale_context = self.browser_context
        stale_page = self.__page
        stale_active_page = self.__active_page
        stale_active_page_known_pages = self.__active_page_known_pages.copy()
        stale_browser_artifacts = self.browser_artifacts
        stale_browser_cleanup = self.browser_cleanup
        stale_route_policy_url = self.browser_context_route_policy_url
        stale_sessionless_init_script_registrations = self._sessionless_init_script_registrations.copy()
        stale_disconnect_listener_browser = self._disconnect_listener_browser
        stale_disconnect_listener_browser_context = self._disconnect_listener_browser_context
        stale_diagnostic = self._browser_state_diagnostic
        stale_ever_connected = self._ever_connected
        stale_close_requested = self._close_requested
        stale_runtime_events_deferred = self._runtime_events_deferred
        stale_deferred_runtime_end = self._deferred_runtime_end
        stale_runtime_event_context = self._runtime_event_context

        def clear_stale_replacement_intent() -> None:
            if stale_context is not None and self._expected_runtime_ends.get(stale_context) == "driver_replacement":
                self._expected_runtime_ends.pop(stale_context, None)

        def drop_stale_recording() -> None:
            # Nothing reads it after the replacement. A page close that ran into its time limit can leave it behind.
            if stale_browser_artifacts is not None and stale_browser_artifacts.har_path:
                app.AGENT_FUNCTION.on_raw_har_read(stale_browser_artifacts.har_path, stale_context or stale_pw)

        # check_and_fix_state rebuilds through the factory; forward this session's download binding so the
        # creator seam preserves the provider-selected destination on reconnect. The binding is carried
        # forward, never overridden after the fact, so a genuine provider change is not mislabeled.
        prior_download_binding = (
            self.browser_artifacts.download_binding if self.browser_artifacts else DownloadBinding.RUN_DIR
        )
        # Preserve the active whole-display recorder's owner across the rebuild, derived from THIS state's own
        # recorder (never a caller id), so a standalone task/script reconnect re-acquires the SAME recorder
        # instead of a fresh Playwright recording. A different run cannot inherit it (id is this run's own).
        recorder = self.browser_artifacts._display_recorder if self.browser_artifacts else None
        display_recording_owner_id = recorder.owner_id if isinstance(recorder, DisplayRecorder) else None
        effective_route_policy_url = browser_context_route_policy_url or self.browser_context_route_policy_url
        _stale_driver_connected, stale_driver_disconnect_reason = self._connection_status()
        stale_driver_connection_probe_failed = isinstance(stale_driver_disconnect_reason, _BrowserConnectionProbeFailed)
        stale_driver_is_known_disconnected = stale_driver_disconnect_reason in {
            "playwright_driver_connection_closed",
            "browser_context_disconnected",
        }
        if stale_driver_is_known_disconnected and stale_driver_disconnect_reason is not None:
            self._record_disconnect(stale_driver_disconnect_reason)
        stale_context_is_known_unusable = (
            stale_driver_disconnect_reason
            in {
                "browser_context_missing",
                "browser_context_close_called",
                "browser_context_closed",
            }
            or stale_driver_connection_probe_failed
        )
        stale_driver_may_be_live = not stale_driver_is_known_disconnected
        if stale_driver_may_be_live and not (stale_context_is_unusable or stale_context_is_known_unusable):
            raise RuntimeError("Cannot replace a Playwright driver while its connection may still be live")
        if has_download_interceptor_for_context(stale_context):
            if not await self._run_bounded_detachable(
                disable_download_interceptor_for_context(stale_context),
                BROWSER_INTERCEPTOR_DISABLE_TIMEOUT,
                "stale download interceptor disable before reconnect",
            ):
                raise RuntimeError("Failed to retire stale browser download interceptor")
        retain_guard_until_replacement = (
            stale_driver_may_be_live
            and (stale_context_is_unusable or stale_driver_connection_probe_failed)
            and await app.AGENT_FUNCTION.has_retained_browser_egress_guard(stale_context)
        )
        stop_stale_before_replacement = stale_driver_may_be_live and not retain_guard_until_replacement
        retry_stale_shutdown_after_replacement = False
        if stop_stale_before_replacement:
            stale_driver_pre_shutdown_error: BaseException | None = None

            async def stop_stale_driver_before_replacement() -> None:
                nonlocal stale_driver_pre_shutdown_error
                try:
                    self._expect_runtime_end("driver_replacement", stale_context)
                    await stale_pw.stop()
                except BaseException as exc:
                    stale_driver_pre_shutdown_error = exc
                    clear_stale_replacement_intent()
                    raise
                finally:
                    # A cancellation-resistant stop may deliver the close event after
                    # reconnect has already propagated cancellation to its caller.
                    self._sessionless_init_script_registrations = stale_sessionless_init_script_registrations.copy()

            try:
                stale_driver_stopped = await self._run_bounded_detachable(
                    stop_stale_driver_before_replacement(),
                    BROWSER_CLOSE_TIMEOUT,
                    "unusable stale Playwright driver shutdown before reconnect",
                    accept_failure_as_completion=True,
                )
            except BaseException:
                clear_stale_replacement_intent()
                raise
            finally:
                # The stop can synchronously deliver this context's close event before it
                # times out, fails, or observes caller cancellation. Preserve the snapshot
                # for this wrapper's next reconnect even when no replacement is started.
                self._sessionless_init_script_registrations = stale_sessionless_init_script_registrations.copy()
            if stale_driver_pre_shutdown_error is not None:
                retry_stale_shutdown_after_replacement = True
            elif not stale_driver_stopped:
                clear_stale_replacement_intent()
                raise RuntimeError("Failed to stop unusable stale Playwright driver before reconnect")

        def restore_stale_state() -> None:
            self._reconnect_stale_observer = None
            clear_stale_replacement_intent()
            self.pw = stale_pw
            self.browser_context = stale_context
            self.__page = stale_page
            self.__active_page = stale_active_page
            self.__active_page_known_pages = stale_active_page_known_pages
            self.browser_artifacts = stale_browser_artifacts
            self.browser_cleanup = stale_browser_cleanup
            self.browser_context_route_policy_url = stale_route_policy_url
            self._sessionless_init_script_registrations = stale_sessionless_init_script_registrations
            self._disconnect_listener_browser = stale_disconnect_listener_browser
            self._disconnect_listener_browser_context = stale_disconnect_listener_browser_context
            self._browser_state_diagnostic = stale_diagnostic
            self._ever_connected = stale_ever_connected
            self._close_requested = stale_close_requested
            self._runtime_events_deferred = stale_runtime_events_deferred
            self._deferred_runtime_end = stale_deferred_runtime_end
            self._replay_deferred_runtime_end()
            self._observe_current_driver_loss()
            connected, reason = self._connection_status()
            if not connected and reason is not None:
                self._record_disconnect(reason)

        def observe_stale_generation(
            observed: BrowserContext | Browser | Playwright, signal: Literal["context", "browser", "driver", "liveness"]
        ) -> None:
            nonlocal stale_deferred_runtime_end
            if stale_diagnostic is not None or stale_deferred_runtime_end is not None or not stale_ever_connected:
                return
            source: Literal["liveness_probe", "browser_event", "driver_event"] = "browser_event"
            if signal == "context" and observed is stale_context:
                reason, event = "browser_context_close_event", "browser_context_close"
            elif signal == "browser" and observed is stale_disconnect_listener_browser:
                reason, event = "browser_disconnected_event", "browser_disconnected"
            elif signal == "driver" and observed is stale_pw:
                reason, event = "playwright_driver_transport_lost", "browser_context_disconnected"
                source = "driver_event"
            elif signal == "liveness" and observed is stale_context:
                stopped_reason = browser_context_stopped_reason(stale_context)
                if stopped_reason is None:
                    return
                reason, event = stopped_reason, "browser_context_disconnected"
                source = "liveness_probe"
            else:
                return
            stale_deferred_runtime_end = self._make_runtime_end_observation(
                reason,
                context=stale_context,
                driver=stale_pw,
                browser_session_id=stale_browser_artifacts.remote_browser_session_id
                if stale_browser_artifacts
                else None,
                close_requested=stale_close_requested,
                event=event,
                observation_source=source,
                provider_session_id=stale_browser_artifacts.provider_session_id if stale_browser_artifacts else None,
            )

        try:
            if self.engine_selection is not None:
                fresh_pw = await self.engine_selection.start_driver()
            else:
                fresh_pw = await async_playwright().start()
                close_driver_connection_on_transport_loss(fresh_pw)
                default_evaluate_to_main_world(fresh_pw)
        except BaseException:
            stale_diagnostic = self._browser_state_diagnostic
            stale_deferred_runtime_end = self._deferred_runtime_end
            restore_stale_state()
            raise

        # Reconciliation installs the replacement guard before replaying idempotent registrations.
        # A retained guard remains attached until its replacement is ready so an unusable context
        # cannot expose scripts during recovery. Unguarded unusable drivers are stopped above.
        stale_diagnostic = self._browser_state_diagnostic
        stale_deferred_runtime_end = self._deferred_runtime_end
        self._runtime_events_deferred = True
        self._deferred_runtime_end = None
        self._reconnect_stale_observer = observe_stale_generation
        self.pw = fresh_pw
        self.browser_context = None
        try:
            await self.set_working_page(None)
            await self.check_and_fix_state(
                proxy_location=proxy_location,
                task_id=task_id,
                workflow_run_id=workflow_run_id,
                workflow_permanent_id=workflow_permanent_id,
                browser_context_route_policy_url=effective_route_policy_url,
                organization_id=organization_id,
                extra_http_headers=extra_http_headers,
                cdp_connect_headers=cdp_connect_headers,
                browser_address=browser_address,
                browser_profile_id=browser_profile_id,
                browser_session_id=browser_session_id,
                download_binding=prior_download_binding,
                display_recording_owner_id=display_recording_owner_id,
                reconcile_persistent_init_scripts=True,
                sessionless_init_script_registrations=tuple(stale_sessionless_init_script_registrations),
            )
        except BaseException:
            # Restore the old wrapper before any await so cancellation during replacement cleanup
            # cannot leave the partially initialized replacement published on this state.
            restore_stale_state()
            await self._run_bounded_detachable(
                fresh_pw.stop(), BROWSER_CLOSE_TIMEOUT, "new Playwright driver shutdown after failed reconnect"
            )
            raise
        if stale_context is not None and stale_context is not self.browser_context:
            app.AGENT_FUNCTION.on_browser_context_retired(stale_context)

        def observe_stale_loss() -> None:
            stale_transport_error = driver_transport_error_future(stale_pw)
            if (
                stale_transport_error is not None
                and stale_transport_error.done()
                and not stale_transport_error.cancelled()
                and stale_transport_error.exception() is not None
            ):
                observe_stale_generation(stale_pw, "driver")
            elif stale_context is not None:
                observe_stale_generation(stale_context, "liveness")

        # Recheck both at handoff and when the scheduled stop starts; either can precede queued callbacks.
        observe_stale_loss()
        self._reconnect_stale_observer = None
        self._runtime_events_deferred = stale_runtime_events_deferred
        if stale_deferred_runtime_end is not None:
            self._record_retired_runtime_end(stale_deferred_runtime_end, stale_runtime_event_context)
        self._replay_deferred_runtime_end()
        self._observe_current_driver_loss()
        # Pre-handoff shutdown can synchronously deliver the stale context's close event while it
        # is still this state's current context, clearing the live list. The replacement replayed
        # the snapshot above, so retain that same durable state for later reconnects.
        self._sessionless_init_script_registrations = stale_sessionless_init_script_registrations.copy()
        if stop_stale_before_replacement and not retry_stale_shutdown_after_replacement:
            drop_stale_recording()
            return

        stale_runtime_end_reported = stale_diagnostic is not None or stale_deferred_runtime_end is not None

        async def stop_stale_driver() -> None:
            nonlocal stale_runtime_end_reported
            observe_stale_loss()
            if stale_deferred_runtime_end is not None and not stale_runtime_end_reported:
                stale_runtime_end_reported = True
                self._record_retired_runtime_end(stale_deferred_runtime_end, stale_runtime_event_context)
            self._expect_runtime_end("driver_replacement", stale_context)
            try:
                await stale_pw.stop()
                if (
                    stale_context is not None
                    and stale_driver_may_be_live
                    and stale_ever_connected
                    and not stale_runtime_end_reported
                ):
                    stale_runtime_end_reported = True
                    # The replacement owns the listeners now; successful stop is terminal evidence
                    # for the retired generation, never a diagnostic on the replacement.
                    self._record_retired_runtime_end(
                        self._make_runtime_end_observation(
                            "playwright_driver_stopped",
                            context=stale_context,
                            driver=stale_pw,
                            browser_session_id=(
                                stale_browser_artifacts.remote_browser_session_id if stale_browser_artifacts else None
                            ),
                            close_requested=stale_close_requested,
                        ),
                        stale_runtime_event_context,
                    )
            finally:
                clear_stale_replacement_intent()

        stale_driver_shutdown_retry_scheduled = False

        def schedule_stale_driver_shutdown_retry() -> None:
            nonlocal stale_driver_shutdown_retry_scheduled
            if stale_driver_shutdown_retry_scheduled:
                return
            stale_driver_shutdown_retry_scheduled = True
            LOG.warning("Scheduling stale Playwright driver shutdown retry after reconnect")

            async def retry_stale_driver_shutdown() -> None:
                await self._run_bounded_detachable(
                    stop_stale_driver(),
                    BROWSER_CLOSE_TIMEOUT,
                    "retry stale Playwright driver shutdown after reconnect",
                    accept_failure_as_completion=True,
                )

            retry_task = asyncio.create_task(retry_stale_driver_shutdown())
            self._own_detached_task(retry_task, "retry stale Playwright driver shutdown after reconnect")

        def retry_failed_stale_driver_shutdown(finished: asyncio.Task[None]) -> None:
            if finished.cancelled() or finished.exception() is not None:
                # Scheduling from completion serializes the calls even when the first stop ignores
                # cancellation, while a late successful completion needs no retry.
                schedule_stale_driver_shutdown_retry()

        stale_driver_shutdown_task = asyncio.create_task(stop_stale_driver())
        stale_driver_shutdown_task.add_done_callback(retry_failed_stale_driver_shutdown)
        try:
            await self._run_bounded_detachable(
                stale_driver_shutdown_task,
                BROWSER_CLOSE_TIMEOUT,
                "stale Playwright driver shutdown after guarded reconnect",
                # The replacement is already authoritative. The done callback owns any needed
                # retry, so a stale-driver stop failure must not turn the successful handoff into
                # a reconnect failure.
                accept_failure_as_completion=True,
            )
        finally:
            drop_stale_recording()

    @staticmethod
    async def _take_network_recording(
        artifacts: BrowserArtifacts, writer: Playwright | BrowserContext | None = None
    ) -> None:
        if not (path := artifacts.har_path):
            return
        try:
            with contextlib.suppress(FileNotFoundError):
                if artifacts._network_recording is not None:
                    recording = await asyncio.to_thread(Path(path).read_bytes)
                    # A run can take the recording during the read.
                    if artifacts._network_recording is not None:
                        artifacts._network_recording = recording
        except OSError:
            LOG.warning("Failed to read the network recording", exc_info=True)
        finally:
            app.AGENT_FUNCTION.on_raw_har_read(path, writer)

    def _recording_close_guard(self) -> contextlib.AbstractAsyncContextManager[None]:
        # A second close would read the network recording, and stop its driver, while the first one still writes it.
        if self.browser_artifacts is None or not self.browser_artifacts.har_path:
            return contextlib.nullcontext()
        return self._recording_close_lock

    async def close_current_open_page(self) -> bool:
        if self.external_browser:
            return False
        context = None
        try:
            async with asyncio.timeout(BROWSER_CLOSE_TIMEOUT), self._recording_close_guard():
                await self._close_all_other_pages()
                if self.browser_context is not None:
                    context = self.browser_context
                    artifacts = self.browser_artifacts
                    if artifacts._local_profile_workflow_pending and artifacts._local_profile_working_dir:
                        await persist_session_cookies(context, artifacts._local_profile_working_dir, strict=True)
                    self._expect_runtime_end("context_recreation", context)
                    await context.close()
                    artifacts._local_profile_context_closed = True
                    self.browser_context = None
                    await self._take_network_recording(artifacts)
                self._sessionless_init_script_registrations = []
                await self.set_working_page(None)
                return True
        except Exception:
            LOG.warning("Error while closing the current open page", exc_info=True)
            return False
        finally:
            if context is not None and self.browser_context is context:
                self._expected_runtime_ends.pop(context, None)

    async def stop_page_loading(self) -> None:
        page = await self.__assert_page()
        try:
            await SkyvernFrame.evaluate(frame=page, expression="window.stop()")
        except Exception as e:
            LOG.exception(f"Error while stop loading the page: {repr(e)}")
            raise FailedToStopLoadingPage(url=page.url, error_message=repr(e))

    async def new_page(self) -> Page:
        self._refuse_after_connection_loss()
        if self.browser_context is None:
            raise EmptyBrowserContext()
        return await self.browser_context.new_page()

    def _record_reload_timeout(self, error: Exception) -> None:
        """Only a deadline counts toward browser health. A reload that fails for a nameable reason —
        a navigation error, a closed target — says the browser answered."""
        if is_engine_timeout(error, self.engine_selection):
            skyvern_context.record_browser_timeout(BrowserOperation.RELOAD)

    async def _wait_for_browser_to_record_page(self, page: Page) -> None:
        """Wait, bounded, until the browser's current history entry is the page's url, so a reload cannot land on
        the entry before it and submit an auto-submitting form again. Entries with the same url cannot be told apart,
        and an error page is left alone since its url is not its entry's. Any failure lets the reload proceed."""
        if page.url.startswith("chrome-error:"):
            return
        started = time.monotonic()
        deadline = started + _COMMITTED_ENTRY_WAIT_SECONDS
        session = None
        behind_polls = 0
        try:
            session = await _driver_call(
                page.context.new_cdp_session(page), deadline - time.monotonic(), on_late_result=_schedule_detach
            )
            while True:
                history = await _driver_call(session.send("Page.getNavigationHistory"), deadline - time.monotonic())
                entry_url = history["entries"][history["currentIndex"]]["url"]
                if entry_url.split("#", 1)[0] == page.url.split("#", 1)[0]:
                    break
                behind_polls += 1
                if time.monotonic() >= deadline:
                    raise TimeoutError
                await asyncio.sleep(_COMMITTED_ENTRY_POLL_SECONDS)
            if behind_polls:
                LOG.info(
                    "Waited for the browser to record the page before reloading it",
                    waited_ms=int((time.monotonic() - started) * 1000),
                    behind_polls=behind_polls,
                )
        except TimeoutError:
            LOG.warning("The browser had not recorded the page before reloading it", url=page.url)
        except Exception:
            LOG.debug("Could not confirm the browser recorded the page before reloading it", exc_info=True)
        finally:
            if session is not None:
                _schedule_detach(session)

    async def reload_page(
        self,
        degradation: bool = False,
        page: Page | None = None,
        still_wanted: Callable[[Page], Awaitable[bool]] | None = None,
    ) -> bool:
        """Reload the page; False, without reloading, when `still_wanted` says the reload no longer stands."""
        # A caller that pins its own page passes it, since the working-page accessor would reload
        # (and repoint to) the newest tab instead.
        if page is None:
            page = await self.__assert_page()
        await self._wait_for_browser_to_record_page(page)
        # Awaited last, so nothing between its answer and the reload below can change it.
        if still_wanted is not None and not await still_wanted(page):
            LOG.info("Reload withheld: the request for it no longer stands", url=page.url)
            return False
        url = page.url

        if not degradation:
            LOG.info("Reload page", url=url)
            try:
                start_time = time.time()
                await page.reload(timeout=settings.BROWSER_LOADING_TIMEOUT_MS)
                LOG.info("Page loading time", loading_time=time.time() - start_time)
                skyvern_context.record_browser_success()
                await self._wait_for_settle()
                await self._wait_for_challenge_solver(page=page)
            except Exception as e:
                self._record_reload_timeout(e)
                LOG.exception("Error while reload url", error=repr(e))
                raise FailedToReloadPage(url=url, error_message=repr(e))
            return True

        strategies: list[str] = ["load", "domcontentloaded", "commit"]
        for i, strategy in enumerate(strategies):
            try:
                LOG.info("Reload page", url=url, wait_until=strategy, degradation_attempt=i)
                start_time = time.time()
                await page.reload(timeout=settings.BROWSER_LOADING_TIMEOUT_MS, wait_until=strategy)
                LOG.info(
                    "Page loading time",
                    loading_time=time.time() - start_time,
                    wait_until=strategy,
                    degraded=i > 0,
                )
                skyvern_context.record_browser_success()
                await self._wait_for_settle()
                await self._wait_for_challenge_solver(page=page)
                return True
            except Exception as e:
                self._record_reload_timeout(e)
                # A reload that failed after the owning run lost its browser is final; degrading would send another.
                if i < len(strategies) - 1 and self.get_browser_connection_loss() is None:
                    LOG.warning(
                        "Reload timed out, degrading wait strategy",
                        url=url,
                        wait_until=strategy,
                        next_strategy=strategies[i + 1],
                        error=repr(e),
                    )
                    continue
                LOG.warning("Error while reload url after degradation", error=repr(e), exc_info=True)
                raise FailedToReloadPage(url=url, error_message=repr(e))
        # Unreachable: every strategy above returns or raises.
        raise FailedToReloadPage(url=url, error_message="no reload strategy left")

    async def scrape_website(
        self,
        url: str,
        cleanup_element_tree: CleanupElementTreeFunc,
        num_retry: int = 0,
        max_retries: int = settings.MAX_SCRAPING_RETRIES,
        scrape_exclude: ScrapeExcludeFunc | None = None,
        take_screenshots: bool = True,
        # DEPRECATED: visual bounding box overlays are no longer rendered during scraping.
        # The parameter is retained for backwards compatibility and is scheduled for removal.
        # New call sites must not pass ``draw_boxes=True``.
        draw_boxes: bool = False,
        max_screenshot_number: int = settings.MAX_NUM_SCREENSHOTS,
        scroll: bool = True,
        support_empty_page: bool = False,
        wait_seconds: float = 0,
        must_included_tags: list[str] | None = None,
        allow_transient_ui_suppression: bool = False,
        navigation_deadline: float | None = None,
    ) -> ScrapedPage:
        page = await self.get_working_page()
        if page is not None:
            await self._wait_for_challenge_solver(page=page)

        return await scraper.scrape_website(
            browser_state=self,
            url=url,
            cleanup_element_tree=cleanup_element_tree,
            num_retry=num_retry,
            max_retries=max_retries,
            scrape_exclude=scrape_exclude,
            take_screenshots=take_screenshots,
            draw_boxes=draw_boxes,
            max_screenshot_number=max_screenshot_number,
            scroll=scroll,
            support_empty_page=support_empty_page,
            wait_seconds=wait_seconds,
            must_included_tags=must_included_tags,
            allow_transient_ui_suppression=allow_transient_ui_suppression,
            navigation_deadline=navigation_deadline,
        )

    async def close(
        self,
        close_browser_on_completion: bool = True,
        release_driver: bool | None = None,
        *,
        persist_session_state: bool = True,
    ) -> bool:
        if not close_browser_on_completion:
            return await self._close(False, release_driver, persist_session_state=persist_session_state)
        async with self._recording_close_guard():
            # A browser launcher can start a driver of its own. The context knows the driver that writes the recording.
            artifacts, writer = self.browser_artifacts, self.browser_context or self.pw
            try:
                return await self._close(True, release_driver, persist_session_state=persist_session_state)
            finally:
                # A driver that is still writing can recreate the file after deletion, so the hook also gets the writer,
                # unless the caller keeps the driver.
                if artifacts is not None:
                    await self._take_network_recording(artifacts, None if release_driver is False else writer)

    async def _close(
        self,
        close_browser_on_completion: bool = True,
        release_driver: bool | None = None,
        *,
        persist_session_state: bool = True,
    ) -> bool:
        if self.external_browser:
            # A keep-alive close (both controls off) leaves the pages to a later run, which still needs them tracked.
            if close_browser_on_completion or release_driver is not False:
                self._release_main_frame_navigations()
            if close_browser_on_completion:
                await self._run_on_close_callbacks()
            if release_driver is not False:
                try:
                    await self.detach_remote_driver()
                except Exception:
                    # ponytail: one best-effort kill of the local driver process, no retry; a driver that
                    # survives it leaks until this worker exits. Add a retry watcher if that leak is ever seen.
                    kill_driver_process(self.pw)
                    raise
            return False
        # ``release_driver`` decouples the local Playwright driver's lifetime
        # from the remote browser's: callers that retain this state for reuse
        # (persistent sessions, parent/child sharing) must pass False; None
        # defers to ``close_browser_on_completion`` plus the creation-time
        # ``release_driver_on_close`` marker.
        if release_driver is None:
            release_driver = close_browser_on_completion or self.release_driver_on_close
        if close_browser_on_completion or release_driver:
            self._release_main_frame_navigations()
        LOG.info("Closing browser state", sampling=True)

        # Each teardown phase runs in its OWN bounded region so a phase that hangs — a
        # cancellation-resistant download drain, a stuck context close, a raising callback —
        # can never consume the budget a later phase needs. In particular the paid-provider
        # cleanup (Browser Use / Anchor / remote-CDP stop/delete) always gets its own attempt,
        # even when interceptor disable, cookie persistence, or context close hangs or fails.
        # Worst-case wall time is the sum of the per-phase budgets:
        # BROWSER_INTERCEPTOR_DISABLE_TIMEOUT + BROWSER_CONTEXT_CLOSE_TIMEOUT + 2 * BROWSER_CLOSE_TIMEOUT.
        recording_finalized = False
        if close_browser_on_completion or release_driver:
            if self.browser_context is not None:
                await self._run_bounded_detachable(
                    disable_download_interceptor_for_context(self.browser_context),
                    BROWSER_INTERCEPTOR_DISABLE_TIMEOUT,
                    "download interceptor disable",
                )
        if close_browser_on_completion:
            # Only a teardown that closes the context is a requested disconnect; the keep-alive path
            # leaves the browser to a later owner, whose disconnects are still unrequested.
            context = self.browser_context
            self._expect_runtime_end("normal_close", context)
            self._close_requested = True
            teardown_active = False
            teardown_settled = False
            close_phases_finished = False

            def clear_unfinished_close_intent() -> None:
                if (
                    close_phases_finished
                    and context is not None
                    and self.browser_context is context
                    and self._browser_state_diagnostic is None
                    and getattr(getattr(context, "_impl_obj", None), "_closed", False) is not True
                    and self._expected_runtime_ends.get(context) == "normal_close"
                ):
                    self._expected_runtime_ends.pop(context, None)
                    self._close_requested = False

            async def teardown_context() -> None:
                nonlocal teardown_active, teardown_settled
                teardown_active = True
                try:
                    await self._teardown_context(persist_session_state=persist_session_state)
                finally:
                    teardown_active = False
                    teardown_settled = True
                    clear_unfinished_close_intent()

            try:
                recording_finalized = await self._run_bounded_detachable(
                    teardown_context(),
                    BROWSER_CONTEXT_CLOSE_TIMEOUT,
                    "browser context teardown",
                )
                # The display recorder is stopped/finalized on its own, decoupled from context teardown:
                # ``recording_finalized`` reports only that the browser context closed, which is what gates
                # profile persistence. A recorder that exited non-zero mid-run (or needed a forced kill)
                # must not clear that flag and suppress an otherwise-clean run's profile write-back, and a
                # context-teardown failure must not stop us from finalizing the WebM for upload. The stop
                # runs even when teardown failed above, so the recording is always finalized best-effort.
                recorder = self.browser_artifacts._display_recorder if self.browser_artifacts else None
                if isinstance(recorder, DisplayRecorder):
                    await self._run_bounded_detachable(
                        self._stop_display_recorder(recorder),
                        BROWSER_CLOSE_TIMEOUT,
                        "whole-display recorder stop",
                    )
                try:
                    if self.browser_artifacts is not None:
                        writeback = self.browser_artifacts._profile_writeback
                        self.browser_artifacts._profile_writeback = None
                        if (
                            recording_finalized
                            and context is not None
                            and persist_session_state
                            and writeback is not None
                        ):
                            try:
                                await writeback()
                            except Exception:
                                LOG.exception("Failed to write back closed browser profile")
                finally:
                    await self._run_browser_cleanup_bounded()
            finally:
                close_phases_finished = True
                if not teardown_active and (teardown_settled or not recording_finalized):
                    clear_unfinished_close_intent()

        await self._stop_driver_bounded(release_driver)
        return recording_finalized

    async def _stop_display_recorder(self, recorder: DisplayRecorder) -> None:
        if not await release_display_recorder(recorder):
            raise RuntimeError("Whole-display recorder required forced termination")

    async def detach_remote_driver(self, *, join_interceptor_detaches: bool = False) -> None:
        """Release this process's adopted-remote resources without closing the remote browser.

        Unlike ``close(..., release_driver=True)``, failures propagate so the persistent-session
        owner can leave database occupancy intact. The operation is idempotent: a successful
        interceptor disable removes its context binding, while a successful Playwright stop is
        recorded locally for a release retry that only needs to finish the database CAS.
        """
        if self._remote_driver_detached:
            return
        context = self.browser_context
        try:
            async with asyncio.timeout(BROWSER_CLOSE_TIMEOUT):
                if context is not None:
                    interceptor = getattr(context, "_skyvern_cdp_download_interceptor", None)
                    if interceptor is not None:
                        if join_interceptor_detaches:
                            await interceptor.disable(join_detaches=True)
                        else:
                            await interceptor.disable()
                        if getattr(context, "_skyvern_cdp_download_interceptor", None) is interceptor:
                            context._skyvern_cdp_download_interceptor = None  # type: ignore[attr-defined]
                if self.pw is not None:
                    self._expect_runtime_end("deliberate_detach", context)
                    await self.pw.stop()
        except BaseException:
            if context is not None:
                self._expected_runtime_ends.pop(context, None)
            raise
        if context is not None:
            # Stopping the driver emits no context close, which is what drops the recorder otherwise.
            drop_frame_document_recorder(context)
        self._remote_driver_detached = True

    async def _run_bounded_detachable(
        self,
        coro: Awaitable[None],
        timeout: float,
        description: str,
        *,
        accept_failure_as_completion: bool = False,
    ) -> bool:
        # Bound a teardown phase WITHOUT relying on cancellation: a stuck download drain or a real
        # Playwright ``context.close`` blocked by an unresolved paused request can ignore the cancel a
        # plain ``asyncio.timeout`` delivers. We race the phase against ``timeout`` and, if it does not
        # finish, best-effort cancel it and move on so the next phase (crucially the paid-provider
        # cleanup) always runs. The detached phase stays explicitly owned so it is never an orphan.
        task = asyncio.ensure_future(coro)
        try:
            done, _ = await asyncio.wait({task}, timeout=timeout)
        except BaseException:
            # close() itself was cancelled; keep owning the phase so it is not orphaned, then re-raise.
            task.cancel()
            self._own_detached_task(task, description)
            raise
        if task not in done:
            LOG.warning(
                "Teardown phase exceeded its budget; detaching so later teardown still runs",
                phase=description,
                timeout=timeout,
            )
            task.cancel()
            self._own_detached_task(task, description)
            return False
        if task.cancelled():
            return False
        error = task.exception()
        if error is not None:
            LOG.warning("Teardown phase failed", phase=description, error_type=type(error).__name__)
            return accept_failure_as_completion
        return True

    def _own_detached_task(self, task: asyncio.Task[None], description: str) -> None:
        # A cancellation-resistant phase can outlive close(). We hold a strong reference until it
        # finishes (asyncio holds tasks only weakly), and the done-callback retrieves its eventual
        # exception so it is neither an orphan, a GC'd pending task, nor a source of "Task exception
        # was never retrieved". The strong ref is discarded only after completion.
        self._detached_teardown_tasks.add(task)

        def _retrieve(finished: asyncio.Task[None]) -> None:
            try:
                if finished.cancelled():
                    return
                error = finished.exception()
                if error is not None:
                    LOG.debug(
                        "Detached teardown phase raised after detach",
                        phase=description,
                        error_type=type(error).__name__,
                    )
            finally:
                self._detached_teardown_tasks.discard(finished)

        task.add_done_callback(_retrieve)

    async def _teardown_context(self, *, persist_session_state: bool = True) -> None:
        # Only fire on-close observers on a real teardown. Shared / parent-child close calls pass
        # ``close_browser_on_completion=False`` to leave the browser alive for another run; firing
        # callbacks then would stop the surviving run's publisher and freeze its livestream.
        # A superseded attempt's close skips them and the cookie write: it must not touch its successor's state.
        if persist_session_state:
            await self._run_on_close_callbacks()
        if self.browser_context is None:
            return
        LOG.info("Closing browser context and its pages")
        if persist_session_state:
            artifacts = self.browser_artifacts
            session_dir = artifacts.browser_session_dir if artifacts else None
            try:
                strict = {"strict": True} if artifacts is not None and artifacts._profile_writeback is not None else {}
                await persist_session_cookies(self.browser_context, session_dir, **strict)
            except Exception:
                if artifacts is not None:
                    artifacts._profile_writeback = None
                LOG.warning("Failed to persist session cookies during teardown", exc_info=True)
        await self.browser_context.close()
        self._sessionless_init_script_registrations = []
        LOG.info("Main browser context and all its pages are closed")

    async def _run_browser_cleanup_bounded(self) -> None:
        cleanup = self.browser_cleanup
        if cleanup is None or (
            self.browser_context is None
            and not (self.browser_artifacts and self.browser_artifacts._local_profile_context_closed)
        ):
            return
        # One-shot: a re-entrant close() must not stop/delete the paid provider twice.
        self.browser_cleanup = None
        try:
            async with asyncio.timeout(BROWSER_CLOSE_TIMEOUT):
                try:
                    await cleanup()
                    LOG.info("Main browser cleanup is executed")
                except Exception:
                    LOG.warning("Failed to execute browser cleanup", exc_info=True)
        except asyncio.TimeoutError:
            LOG.error("Timeout executing browser cleanup")

    async def _stop_driver_bounded(self, release_driver: bool) -> None:
        try:
            async with asyncio.timeout(BROWSER_CLOSE_TIMEOUT):
                if self.pw and release_driver:
                    context = self.browser_context if not self._close_requested else None
                    try:
                        self._expect_runtime_end("driver_release", context)
                        LOG.info("Stopping playwright")
                        try:
                            await self.pw.stop()
                        except BaseException:
                            if context is not None and self.browser_context is context:
                                self._expected_runtime_ends.pop(context, None)
                            raise
                        LOG.info("Playwright is stopped")
                    except Exception:
                        LOG.warning("Failed to stop playwright", exc_info=True)
        except asyncio.TimeoutError:
            LOG.error("Timeout to close playwright, might leave the broswer opening forever")

    async def take_fullpage_screenshot(
        self,
        file_path: str | None = None,
        before_capture: Callable[[], Awaitable[None]] | None = None,
        after_capture: Callable[[], Awaitable[None]] | None = None,
    ) -> bytes:
        page = await self.__assert_page()
        return await SkyvernFrame.take_scrolling_screenshot(
            page=page,
            file_path=file_path,
            mode=ScreenshotMode.LITE,
            engine_selection=self.engine_selection,
            runtime_context=self._runtime_event_context,
            before_capture=before_capture,
            after_capture=after_capture,
        )

    @traced(name="skyvern.browser.post_action_screenshot")
    async def take_post_action_screenshot(
        self,
        scrolling_number: int,
        file_path: str | None = None,
        page: Page | None = None,
        *,
        animations: Literal["allow", "disabled"] = "disabled",
        caret: Literal["hide", "initial"] = "hide",
        before_capture: Callable[[], Awaitable[None]] | None = None,
        after_capture: Callable[[], Awaitable[None]] | None = None,
    ) -> bytes:
        """`page` is captured as it is; without one, the working page is looked up, and opened again if it was lost."""
        return await SkyvernFrame.take_scrolling_screenshot(
            page=page or await self.__assert_page(),
            file_path=file_path,
            mode=ScreenshotMode.LITE,
            scrolling_number=scrolling_number,
            engine_selection=self.engine_selection,
            runtime_context=self._runtime_event_context,
            keep_partial_on_timeout=True,
            animations=animations,
            caret=caret,
            before_capture=before_capture,
            after_capture=after_capture,
        )


def is_external_browser_state(browser_state: BrowserState | None) -> TypeGuard[RealBrowserState]:
    return isinstance(browser_state, RealBrowserState) and browser_state.external_browser

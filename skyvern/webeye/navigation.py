from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar, Literal, TypeVar
from urllib.parse import urlsplit
from uuid import uuid4

import structlog

from skyvern.config import settings
from skyvern.constants import (
    EGRESS_ATTRIBUTABLE_NAV_ERRORS,
    PERMANENT_NAV_ERRORS,
    PROXY_TRANSPORT_NAV_ERRORS,
    SKIP_INNER_NAV_RETRY_ERRORS,
)
from skyvern.exceptions import (
    NO_ADDRESS_RECORD_NAV_ERROR_CODE,
    BlockedHost,
    BlockedNavigationDestination,
    FailedToNavigateToUrl,
    InvalidUrl,
    NavigationStartedDownload,
    UnreachableNavigationHost,
    UnresolvableNavigationHost,
)
from skyvern.forge import app
from skyvern.forge.sdk.browser_egress_policy import normalize_host, to_ascii_host
from skyvern.forge.sdk.core import skyvern_context
from skyvern.utils.url_validators import (
    HostVerdict,
    canonical_navigation_host,
    classify_host,
    host_has_no_address_record,
)
from skyvern.webeye.internal_address_rules import RefusedNavigation, refused_navigation
from skyvern.webeye.proxy_refusal_receipts import BROWSER_PROXY_REFUSALS, REFUSED_OVER_ISP_TOO

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, CDPSession, Frame, Locator, Page, Request, Response

    from skyvern.webeye.browser_state import BrowserState

LOG = structlog.get_logger()

# Both carry no part of the URL, so a redacting caller can re-raise the refusal verbatim.
_NO_ADDRESS_RECORD_REFUSAL = "refused before dispatch: the resolver reports no address record"
_UNVERIFIABLE_HOST_REASON = "unverifiable host: the destination could not be resolved for review"
# By the status and reason on record. The run page advises United States (ISP) when it finds the first sentence of the
# first one.
PROXY_POLICY_REFUSAL_MESSAGES = {
    (452, "blocked"): "The proxy provider refused this domain. The run could not reach it through the selected proxy.",
    (452, REFUSED_OVER_ISP_TOO): (
        "The proxy provider refused this domain, and the run could not reach it over United States (ISP) either."
    ),
}

_LoadT = TypeVar("_LoadT")
NavigateFunc = Callable[[str], Awaitable[object]]
SettleFunc = Callable[[], Awaitable[None]]
SleepFunc = Callable[[float], Awaitable[None]]

# Targets that never egress: an empty URL (browser_session continuation) and about:blank
# (reconnect to a fresh page). Blocking these would break those flows; pass them through.
_NON_NAVIGATIONAL_TARGETS = frozenset({"", "about:blank"})

# Defensive bound on the redirect walk. Browsers cap redirect chains well below this, so it
# only guards against a pathological/cyclic ``redirected_from`` link, not real navigation.
_MAX_REDIRECT_HOPS = 100

_INTERRUPTED_RETRY_SECONDS = 5.0
_INTERRUPTED_PAUSE_SECONDS = 0.05


@dataclass(frozen=True)
class StartUrlSiteError:
    status: int
    is_current: Callable[[], Awaitable[bool]]
    document_is_current: Callable[[], bool]

    @classmethod
    def from_browser(cls, state: BrowserState) -> StartUrlSiteError | None:
        evidence = getattr(state, "last_navigation_site_error", None)
        return evidence if isinstance(evidence, cls) else None


_DOWNLOAD_NAVIGATION_TARGET_JS = """el => {
    const doc = el.ownerDocument;
    const baseTarget = doc.querySelector('base[target]')?.getAttribute('target') || '';
    const anchor = el.closest('a[href], area[href]');
    let address, method, target;
    if (anchor) {
        address = anchor.getAttribute('href');
        if (!address?.trim() || address.trim().startsWith('#')) return null;
        method = 'GET';
        target = anchor.getAttribute('target') ?? baseTarget;
    } else {
        const submitter = el.closest('button, input') ?? el.closest('label')?.control;
        const form = submitter?.form;
        if (!form || !['submit', 'image'].includes(submitter.type)) return null;
        const effectiveMethod = (submitter.getAttribute('formmethod') ?? form.getAttribute('method') ?? '').toLowerCase();
        if (effectiveMethod === 'dialog') return null;
        address = (submitter.getAttribute('formaction') ?? form.getAttribute('action')) || doc.URL;
        method = effectiveMethod === 'post' ? 'POST' : 'GET_FORM';
        target = submitter.getAttribute('formtarget') ?? form.getAttribute('target') ?? baseTarget;
    }
    const url = new URL(address, el.baseURI);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) return null;
    url.hash = '';
    return [method === 'GET_FORM' ? null : url.href, method, target];
}"""


@dataclass(frozen=True)
class SelfGetNavigationTarget:
    frame: Frame
    locator: Locator
    destination: Frame | None = None
    name: str | None = None


async def read_download_navigation_target(
    locator: Locator, page: Page, realm: Page | Frame, *, allow_new_tab: bool = False
) -> tuple[Frame | None, str, str] | SelfGetNavigationTarget | None:
    """Read a resolved control's native navigation target. Keep the address only in the action's browser observer."""
    try:
        target = await locator.evaluate(_DOWNLOAD_NAVIGATION_TARGET_JS, timeout=1000)
        if target is None:
            return None
        url, method, name = target
        frame = page.main_frame if realm is page else realm
        if method == "GET_FORM":
            if name.lower() in ("", "_self"):
                return SelfGetNavigationTarget(frame, locator)
            if frame is not page.main_frame or name.startswith("_"):
                return None
            matches = [candidate for candidate in page.frames if candidate.name == name]
            if len(matches) == 1 and matches[0].parent_frame is frame:
                return SelfGetNavigationTarget(frame, locator, matches[0], name)
            return None
        if name.lower() == "_blank":
            return (None, url, method) if allow_new_tab else None
        if name.lower() == "_top":
            frame = page.main_frame
        elif name.lower() == "_parent":
            frame = frame.parent_frame or frame
        elif name.lower() not in ("", "_self"):
            frames = [candidate for candidate in page.frames if candidate.name == name]
            if len(frames) != 1:
                return None
            frame = frames[0]
        return frame, url, method
    except Exception as exc:
        LOG.debug("Could not read the control's native navigation target", error_type=type(exc).__name__)
        return None


_WATCH_SELF_GET_JS = """(el, options) => {
    const named = typeof options !== 'string';
    const {binding, iframe, name} = named ? options : {binding: options};
    const submitter = el.closest('button, input') ?? el.closest('label')?.control;
    const form = submitter?.form;
    const doc = el.ownerDocument;
    const win = doc.defaultView;
    let destination = win;
    let targetDocument = doc;
    if (named) {
        try {
            destination = iframe.contentWindow;
            targetDocument = iframe.contentDocument;
            if (!targetDocument || iframe.ownerDocument !== doc || !iframe.isConnected ||
                destination.name !== name) return () => {};
            // Read effective origins through the same browser getter. A child may inherit
            // its origin even though its document URL serializes a different origin.
            const origin = Object.getOwnPropertyDescriptor(win, 'origin')?.get;
            const sourceOrigin = origin?.call(win);
            if (!sourceOrigin || sourceOrigin === 'null' || origin.call(destination) !== sourceOrigin) return () => {};
        } catch {
            return () => {};
        }
    }
    // Both listeners are owned by the source realm, including its abort signal and CDP binding.
    const nav = destination?.navigation;
    const emit = win?.[binding];
    if (!form || !nav || typeof emit !== 'function') return () => {};
    const lifetime = new AbortController();
    const {signal} = lifetime;
    let activation, submission, witnessed, timer, submitPhase;
    const stop = () => {
        lifetime.abort();
        win.clearTimeout(timer);
        if (win[binding] === emit) delete win[binding];
    };
    emit.stop = stop;
    const send = (kind, address) => emit(JSON.stringify({kind, address}));
    const confirm = () => {
        if (witnessed) send(
            witnessed.defaultPrevented || submission?.defaultPrevented || activation?.defaultPrevented ?
                'revoke' : 'confirm'
        );
    };
    doc.addEventListener('click', event => {
        if (!event.composedPath().includes(submitter)) return;
        if (activation || !event.isTrusted) send('revoke');
        else activation = event;
    }, {capture: true, signal});
    doc.addEventListener('submit', event => {
        if (!activation || activation.defaultPrevented || submission || !event.isTrusted ||
            event.target !== form || event.submitter !== submitter) {
            send('revoke');
        } else {
            submission = event;
            if (named) win.queueMicrotask(() => { submitPhase = event.eventPhase; });
        }
    }, {capture: true, signal});
    nav.addEventListener('navigate', event => {
        const method = (submitter.getAttribute('formmethod') ?? form.getAttribute('method') ?? '').toLowerCase();
        const target = submitter.getAttribute('formtarget') ?? form.getAttribute('target') ??
            doc.querySelector('base[target]')?.getAttribute('target') ?? '';
        if (witnessed || !submission || submission.defaultPrevented || !event.isTrusted ||
            !event.userInitiated || event.sourceElement !== submitter || event.destination.sameDocument ||
            event.defaultPrevented || method === 'post' || method === 'dialog' ||
            (named
                ? submitPhase !== Event.CAPTURING_PHASE || target !== name ||
                  !submitter.isConnected || submitter.form !== form ||
                  !iframe.isConnected || iframe.contentDocument !== targetDocument
                : !['', '_self'].includes(target.toLowerCase()))) {
            send('revoke');
            return;
        }
        const address = new URL(event.destination.url);
        if (!['http:', 'https:'].includes(address.protocol) || address.username || address.password) {
            send('revoke');
            return;
        }
        address.hash = '';
        witnessed = event;
        send('start', address.href);
        timer = win.setTimeout(confirm, 0);
    }, {capture: true, signal});
    destination.addEventListener('pagehide', () => {
        if (named && !witnessed) send('revoke');
        else confirm();
    }, {signal});
    if (named) win.addEventListener('pagehide', () => send('revoke'), {signal});
    return stop;
}"""

# Chromium returns the existing world for a name already created in a frame document, so each document holds at most
# one watcher world however many clicks it sees.
_WATCH_WORLD_NAME = "__skyvern_native_get_world"

_COLLECT_WATCHED_NODES_JS = """(binding, type) => {
    const emit = globalThis[binding];
    const nodes = [];
    const take = event => { nodes.push(event.composedPath()[0]); };
    document.addEventListener(type, take, true);
    emit.nodes = () => {
        document.removeEventListener(type, take, true);
        delete emit.nodes;
        return nodes;
    };
    return emit;
}"""

# Runs in the page's own realm, where the driver resolved the button; the event is how it reaches the watcher's world.
# The driver resolves controls through selectors, which do not pierce closed shadow roots, so the button is never hidden
# from the capture listener's composedPath().
_HAND_OVER_WATCHED_NODES_JS = """(el, type) => {
    el.dispatchEvent(new CustomEvent(type, {composed: true}));
}"""

_WATCH_HANDED_OVER_NODES_JS = (
    """function (binding, name, iframe) {
    const [el, ...rest] = this.nodes();
    if (!el || rest.length) throw new Error('unexpected watched nodes');
    ("""
    + _WATCH_SELF_GET_JS
    + """)(el, name ? {binding, iframe, name} : binding);
}"""
)

_UNWATCH_JS = """function (binding) {
    const emit = globalThis[binding];
    if (typeof emit !== 'function') return;
    emit.nodes?.();
    emit.stop?.();
    delete globalThis[binding];
}"""


def _world_result(reply: dict) -> dict:
    if details := reply.get("exceptionDetails"):
        cause = (details.get("exception", {}).get("description") or details.get("text") or "").split("\n", 1)[0]
        raise RuntimeError(
            f"the watcher's isolated world raised at {details.get('lineNumber')}:{details.get('columnNumber')}: "
            f"{cause[:200]}"
        )
    return reply["result"]


class SelfGetNavigation:
    """One dispatch's native navigation witness, private to the browser capture."""

    # Driver calls still awaiting a reply after their observer let go: acquisitions, which dispose their own late reply,
    # and teardown calls past their budget. Each leaves this set when it settles, including when the browser context
    # closes under it.
    _released: ClassVar[set[asyncio.Task[Any]]] = set()

    def __init__(self, target: SelfGetNavigationTarget) -> None:
        self.target = target
        self._binding = f"__skyvern_native_get_{uuid4().hex}"
        self._session: CDPSession | None = None
        self._acquisition: asyncio.Task[None] | None = None
        self._context_id: int | None = None
        self._watcher: str | None = None
        self._watching = False
        self._address: str | None = None
        self._request: Request | None = None
        self._confirmed = False
        self._revoked = False
        self._changed = asyncio.Event()

    async def _acquire_session(self, context: BrowserContext, target: Page | Frame) -> CDPSession | None:
        owner = asyncio.current_task()
        cancellations = owner.cancelling() if owner is not None else 0

        async def acquire() -> None:
            if self._revoked or (owner is not None and owner.cancelling() > cancellations):
                return
            session = await context.new_cdp_session(target)
            if self._revoked:
                with contextlib.suppress(Exception):
                    await session.detach()
                return
            self._session = session

        await self._own_acquisition(acquire)
        return self._session

    async def _own_acquisition(self, acquire: Callable[[], Coroutine[Any, Any, None]]) -> None:
        acquisition = self._acquisition = asyncio.create_task(acquire())
        try:
            await asyncio.shield(acquisition)
        except asyncio.CancelledError:
            # The driver may already hold the request; the acquisition disposes its own late reply, so the caller
            # does not wait for a reply that may never come.
            self._revoked = True
            self._release_acquisition()
            raise
        except Exception:
            self._acquisition = None
            raise
        self._acquisition = None

    def _release_acquisition(self) -> None:
        acquisition, self._acquisition = self._acquisition, None
        if acquisition is None:
            return
        if acquisition.done():
            SelfGetNavigation._settled(acquisition)
            return
        SelfGetNavigation._released.add(acquisition)
        acquisition.add_done_callback(SelfGetNavigation._settled)

    @staticmethod
    def _settled(acquisition: asyncio.Task[Any]) -> None:
        SelfGetNavigation._released.discard(acquisition)
        if not acquisition.cancelled():
            acquisition.exception()

    @staticmethod
    async def _within_teardown_budget(call: Coroutine[Any, Any, Any]) -> None:
        """Gives a teardown driver call 0.25 s. asyncio.wait, unlike wait_for, never waits for a cancelled call to
        acknowledge, so a driver that stops replying cannot hold the caller; an unfinished call is released instead."""
        teardown = asyncio.create_task(call)
        try:
            await asyncio.wait((teardown,), timeout=0.25)
        finally:
            if teardown.done():
                SelfGetNavigation._settled(teardown)
            else:
                SelfGetNavigation._released.add(teardown)
                teardown.add_done_callback(SelfGetNavigation._settled)

    async def arm(self, page: Page) -> None:
        # Imported here: the Task V3 loop imports this module where no browser driver is installed.
        from playwright.async_api import Error as PlaywrightError

        async with asyncio.timeout(1):
            frame = self.target.frame
            root_session = frame is page.main_frame
            if root_session:
                session = await self._acquire_session(page.context, page)
            else:
                try:
                    session = await self._acquire_session(page.context, frame)
                    root_session = True
                except PlaywrightError:
                    session = await self._acquire_session(page.context, page)
            if session is None:
                return
            source_url = frame.url
            tree = (await session.send("Page.getFrameTree"))["frameTree"]
            if root_session:
                frame_id = tree["frame"]["id"]
            else:
                frames = []
                pending = [tree]
                while pending:
                    node = pending.pop()
                    record = node["frame"]
                    if record["url"] + record.get("urlFragment", "") == source_url:
                        frames.append(record["id"])
                    pending.extend(node.get("childFrames", ()))
                if len(frames) != 1:
                    return
                frame_id = frames[0]

            # The watcher runs in an isolated world with Runtime left disabled on this session. Disabling Runtime while
            # a child frame commits leaves that frame without an execution context.
            world = await session.send(
                "Page.createIsolatedWorld", {"frameId": frame_id, "worldName": _WATCH_WORLD_NAME}
            )
            self._context_id = world["executionContextId"]
            if frame.url != source_url:
                return
            session.on("Runtime.bindingCalled", self._receive)
            handover = uuid4().hex
            # One session runs its commands in order, so the collector sees the binding without a second round trip.
            collect = f"({_COLLECT_WATCHED_NODES_JS})({json.dumps(self._binding)}, {json.dumps(handover)})"
            _, collected = await asyncio.gather(
                session.send("Runtime.addBinding", {"name": self._binding, "executionContextId": self._context_id}),
                session.send("Runtime.evaluate", {"contextId": self._context_id, "expression": collect}),
            )
            self._watcher = _world_result(collected)["objectId"]
            iframe: dict[str, str] = {}
            if self.target.destination and root_session:
                # The frame tree omits cross-process children; the watcher then gets no iframe and installs nothing.
                children = [
                    child["frame"]["id"]
                    for child in tree.get("childFrames", ())
                    if child["frame"].get("name") == self.target.name
                ]
                if len(children) == 1:
                    owner = await session.send("DOM.getFrameOwner", {"frameId": children[0]})
                    resolved = await session.send(
                        "DOM.resolveNode",
                        {"backendNodeId": owner["backendNodeId"], "executionContextId": self._context_id},
                    )
                    iframe = {"objectId": resolved["object"]["objectId"]}
            await self.target.locator.evaluate(_HAND_OVER_WATCHED_NODES_JS, handover, timeout=500)
            installed = await session.send(
                "Runtime.callFunctionOn",
                {
                    "objectId": self._watcher,
                    "functionDeclaration": _WATCH_HANDED_OVER_NODES_JS,
                    "arguments": [{"value": self._binding}, {"value": self.target.name}, iframe],
                },
            )
            _world_result(installed)
            self._watching = True

    def quiet(self) -> bool:
        """Watching, and has seen neither the submission's navigation start nor anything revoking the watch."""
        return self._watching and self._address is None and not self._revoked

    def _receive(self, params: dict) -> None:
        if params.get("name") != self._binding or params.get("executionContextId") != self._context_id or self._revoked:
            return
        try:
            message = json.loads(params["payload"])
            kind = message.get("kind")
            if kind == "start" and self._address is None and isinstance(message.get("address"), str):
                self._address = message["address"]
            elif kind == "confirm" and self._address is not None:
                self._confirmed = True
            else:
                self._revoked = True
        except (KeyError, ValueError, TypeError, AttributeError):
            self._revoked = True
        self._changed.set()

    def observe_root(self, request: Request) -> bool:
        if self._revoked or request.frame is not (self.target.destination or self.target.frame):
            return False
        if (
            self._request is None
            and request.is_navigation_request()
            and request.method == "GET"
            and request.url == self._address
        ):
            self._request = request
            self._changed.set()
            return True
        self._revoked = True
        self._changed.set()
        return False

    async def confirmed(self, deadline: float) -> bool:
        with contextlib.suppress(TimeoutError):
            async with asyncio.timeout_at(deadline):
                while not self._revoked and not (self._confirmed and self._request is not None):
                    self._changed.clear()
                    await self._changed.wait()
        return self._confirmed and self._request is not None and not self._revoked

    async def close(self) -> None:
        self._revoked = True
        self._address = None
        self._request = None
        if self._acquisition is None and self._session is None:
            return
        cleanup = asyncio.create_task(self._dispose())
        interrupted = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                interrupted = True
        cleanup.result()
        if interrupted:
            raise asyncio.CancelledError

    async def _dispose(self) -> None:
        self._release_acquisition()
        bounded = SelfGetNavigation._within_teardown_budget
        session, self._session = self._session, None
        watcher, self._watcher = self._watcher, None
        try:
            if session is not None and self._context_id is not None:
                # The world may hold the binding and listeners even if arm was interrupted before the browser answered.
                if watcher is not None:
                    unwatch = session.send(
                        "Runtime.callFunctionOn",
                        {
                            "objectId": watcher,
                            "functionDeclaration": _UNWATCH_JS,
                            "arguments": [{"value": self._binding}],
                        },
                    )
                else:
                    # Without the object id the context id may name another document by now; the unique binding
                    # name keeps the call a no-op there.
                    expression = f"({_UNWATCH_JS})({json.dumps(self._binding)})"
                    unwatch = session.send(
                        "Runtime.evaluate", {"contextId": self._context_id, "expression": expression}
                    )
                await bounded(unwatch)
        finally:
            if session is not None:
                try:
                    await bounded(session.send("Runtime.removeBinding", {"name": self._binding}))
                finally:
                    await bounded(session.detach())


class ClickedPopupNavigation:
    """Join a document request witnessed during dispatch with the opener's actual popup."""

    def __init__(self, opener: Page, url: str, method: str) -> None:
        self.opener = opener
        self._context = opener.context
        self.target = (url, method)
        self.requests: dict[Request, int | None] = {}
        self.popup: Page | None = None
        self._admit_until = float("inf")
        self._witnessed_root = False
        self.ambiguous = False
        self._changed = asyncio.Event()
        try:
            opener.on("popup", self._opened)
            self._context.on("request", self._on_request)
            self._context.on("response", self._on_response)
        except Exception:
            self.close()
            raise

    def _opened(self, page: Page) -> None:
        self.ambiguous |= self.popup is not None
        self.popup = page
        self._changed.set()

    def _on_request(self, request: Request) -> None:
        with contextlib.suppress(Exception):
            if request.resource_type != "document":
                return
            previous = request.redirected_from
            if previous is not None and previous not in self.requests:
                return
            if previous is None and asyncio.get_running_loop().time() >= self._admit_until:
                # A newer root in the bound popup can invalidate evidence without becoming evidence.
                if self.popup is not None and request.frame is self.popup.main_frame:
                    self.ambiguous = True
                    self._changed.set()
                return
            # Frame identity may be unavailable on Chromium's first request for a popup.
            if len(self.requests) < 16:
                self.requests[request] = None
                self._witnessed_root |= previous is None and (request.url, request.method) == self.target
            else:
                self.ambiguous = True
            self._changed.set()

    def _on_response(self, response: Response) -> None:
        with contextlib.suppress(Exception):
            if response.request in self.requests:
                self.requests[response.request] = response.status
                self._changed.set()

    def _target_request(self) -> Request | None:
        if self.popup is None or self.ambiguous:
            return None
        latest = None
        for request in self.requests:
            with contextlib.suppress(Exception):
                if request.frame is not self.popup.main_frame:
                    continue
                if latest is None and (request.url, request.method) != self.target:
                    return None
                if request.redirected_from is not latest:
                    return None
                latest = request
        return latest

    def failure(self) -> tuple[Request, int] | None:
        request = self._target_request()
        if request is not None and (status := self.requests[request]) is not None and 500 <= status < 600:
            return request, status
        return None

    def seal(self) -> None:
        self._admit_until = 0

    async def settle(self, *, admit_until: float = 0, deadline: float | None = None) -> None:
        self._admit_until = min(self._admit_until, admit_until)
        loop = asyncio.get_running_loop()
        response_deadline = loop.time() + 0.25 if deadline is None else deadline
        with contextlib.suppress(TimeoutError):
            while not self.ambiguous:
                request = self._target_request()
                if request is not None and self.requests[request] not in (None, 301, 302, 303, 307, 308):
                    return
                until = response_deadline if self._witnessed_root else self._admit_until
                if loop.time() >= until:
                    return
                self._changed.clear()
                async with asyncio.timeout_at(until):
                    await self._changed.wait()

    def close(self) -> None:
        with contextlib.suppress(Exception):
            self.opener.remove_listener("popup", self._opened)
        with contextlib.suppress(Exception):
            self._context.remove_listener("request", self._on_request)
        with contextlib.suppress(Exception):
            self._context.remove_listener("response", self._on_response)


def validate_navigation_destination(url: str) -> None:
    """Fail closed unless ``url`` targets a verified public http(s) destination.

    Rejects local-resource schemes (``file://`` and anything other than http/https) and
    private, loopback, link-local, metadata, or otherwise-internal hosts, including
    public-looking names that resolve to internal addresses. A host the worker cannot resolve
    is refused too: the browser resolves the name itself, so a split-horizon record can reach an
    internal address the worker's view never shows. Every navigation entry point that funnels
    through navigate_with_retry is guarded identically.
    The host comes from the browser's WHATWG canonicalization, not stdlib urlparse, so
    numeric-IP and backslash authority tricks that resolve to an internal host are caught.
    """
    if url.strip().lower() in _NON_NAVIGATIONAL_TARGETS:
        return

    try:
        host = canonical_navigation_host(url)
    except InvalidUrl as error:
        raise BlockedNavigationDestination(url=url, reason="unsupported scheme or malformed url") from error

    verdict = classify_host(host, resolve_dns=True) if host else HostVerdict.DENY
    if verdict is HostVerdict.ALLOW:
        return
    if verdict is HostVerdict.DENY:
        raise BlockedNavigationDestination(url=url, reason="internal, loopback, link-local, or metadata host")
    # Refusing is the policy decision; naming the target internal would not be. A name the resolver
    # says has no address record is the target's own state, so it keeps the dead-host verdict and
    # error code instead of reading as our egress or our policy having rejected a live site.
    if host and host_has_no_address_record(host):
        raise UnresolvableNavigationHost(url=url, host=host, error_message=_NO_ADDRESS_RECORD_REFUSAL)
    raise BlockedNavigationDestination(url=url, reason=_UNVERIFIABLE_HOST_REASON)


def _navigation_hop_urls(response: object) -> list[str]:
    # ``navigate`` returns the page.goto result as an opaque object; a real Playwright Response
    # exposes the followed redirect chain via ``request.redirected_from``. Duck-type it so the
    # shared helper stays decoupled from playwright and testable with plain fakes.
    urls: list[str] = []
    request = getattr(response, "request", None)
    for _ in range(_MAX_REDIRECT_HOPS):
        if request is None:
            break
        hop_url = getattr(request, "url", None)
        if isinstance(hop_url, str) and hop_url:
            urls.append(hop_url)
        request = getattr(request, "redirected_from", None)
    return urls


async def revalidate_redirect_chain(
    response: object,
    validate: Callable[[str], object],
    reset_page: NavigateFunc | None = None,
) -> None:
    """Re-check every hop the browser followed, plus the final destination.

    ``validate`` must raise the exception family the call site already handles.
    ``BlockedNavigationDestination`` is NOT a ``BlockedHost`` subclass, so passing the wrong
    validator silently reroutes a blocked hop into the caller's success or fallback branch.
    A provided ``reset_page`` is used to clear a refused destination without replacing its error.
    """
    try:
        for hop_url in _navigation_hop_urls(response):
            await asyncio.to_thread(validate, hop_url)
    except BlockedHost:
        if reset_page is not None:
            try:
                await reset_page("about:blank")
            except Exception:
                LOG.exception("Failed to reset page after redirect refusal")
        raise


def refusal_that_ended(error: Exception, opener: Page | Frame | None, since: float) -> RefusedNavigation | None:
    """How Skyvern's own rules ended the load of ``opener`` that began at ``since`` and raised ``error``. None when
    something else ended it. An ad blocker gives the same code."""
    if driver_nav_error_code(str(error)) != "net::ERR_BLOCKED_BY_CLIENT":
        return None
    return refused_navigation(opener, since)


async def explain_refused_redirect(
    load: Awaitable[_LoadT], validate: Callable[[str], object], opener: Page | Frame | None
) -> _LoadT:
    """Await ``load``, a navigation of ``opener``. When the browser itself refused a redirect in it, raise what
    ``validate`` raises for that address, as ``revalidate_redirect_chain`` does after a load, instead of the driver's
    bare error code."""
    began = time.monotonic()
    try:
        return await load
    except Exception as error:
        refused = refusal_that_ended(error, opener, began)
        if refused is not None:
            await asyncio.to_thread(validate, refused.address)
        raise


async def goto_despite_interruption(
    page: Page, url: str, *, timeout: float, is_wanted: Callable[[], bool] = lambda: True
) -> Response | None:
    """``page.goto`` that starts over while another navigation cuts in. Chrome's own error page does that right after a
    load that failed. ``is_wanted`` is False once the caller no longer needs the move."""
    give_up_at = time.monotonic() + _INTERRUPTED_RETRY_SECONDS
    while is_wanted():
        try:
            return await page.goto(url, timeout=timeout)
        except Exception as error:
            if "interrupted by another navigation" not in str(error) or time.monotonic() >= give_up_at:
                raise
            await asyncio.sleep(_INTERRUPTED_PAUSE_SECONDS)
    return None


async def _revalidate_navigation_response(response: object) -> None:
    await revalidate_redirect_chain(response, validate_navigation_destination)


def _navigation_status(response: object) -> int | None:
    # Duck-typed like _navigation_hop_urls: whichever engine's navigation-response object this is, it
    # exposes an int ``status``; anything else (None, a fake without it) yields None.
    status = getattr(response, "status", None)
    return status if isinstance(status, int) else None


# Progressive wait_until degradation. Degrading to `domcontentloaded` and
# then `commit` lets navigation succeed once the DOM or response is ready.
_DEGRADATION_MAP: dict[str, list[str]] = {
    "load": ["load", "domcontentloaded", "commit"],
    "domcontentloaded": ["domcontentloaded", "commit"],
    "commit": ["commit"],
}


# Where the driver writes its code: Playwright leads with it ("Page.goto: net::ERR_X at <url>") and the raw-CDP
# engine ends with it ("navigation to <url> failed: net::ERR_X"). Anywhere else, such as a URL in the call log or
# in an interrupted-navigation message, is text a page or an author chose.
_PLAYWRIGHT_NAV_ERROR_CODE = re.compile(r"(?:[\w.]*: )?(net::ERR_[A-Z0-9_]+)")
_SKYCDP_NAV_ERROR_CODE = re.compile(r"navigation to .* failed: (net::ERR_[A-Z0-9_]+)", re.DOTALL)


def driver_nav_error_code(error_message: str) -> str | None:
    """The ``net::ERR_*`` code the browser reported, read from the driver's own exception message.

    Callers must pass the message of the exception the driver raised, never a value copied out of a run
    or block row: those carry model- and page-authored text that can reproduce any code.
    """
    match = _PLAYWRIGHT_NAV_ERROR_CODE.match(error_message) or _SKYCDP_NAV_ERROR_CODE.fullmatch(error_message)
    return match.group(1) if match else None


def is_skip_inner_retry_error(error_message: str) -> bool:
    return any(pattern in error_message for pattern in SKIP_INNER_NAV_RETRY_ERRORS)


def is_permanent_navigation_error(error_message: str) -> bool:
    return any(pattern in error_message for pattern in PERMANENT_NAV_ERRORS)


def is_proxy_transport_navigation_error(error_message: str) -> bool:
    """Whether the proxy hop itself refused the navigation, before the target was contacted.

    Narrower than ``is_egress_attributable_navigation_error``, which also answers for a name that did
    not resolve and for an untrusted certificate issuer. A different exit can present a different
    certificate even when the proxy hop itself succeeded.
    """
    return any(pattern in error_message for pattern in PROXY_TRANSPORT_NAV_ERRORS)


def is_egress_attributable_navigation_error(error_message: str) -> bool:
    return any(pattern in error_message for pattern in EGRESS_ATTRIBUTABLE_NAV_ERRORS)


def is_egress_attributable_navigation_failure(error: BaseException) -> bool:
    """Whether a navigation failure is attributable to our own egress rather than the target.

    The error code alone does not settle it: a target with no DNS address record, or one the proxy
    provider could not connect to, shows up as a tunnel failure, and ``UnresolvableNavigationHost``
    and ``UnreachableNavigationHost`` are those cases already distinguished. Prefer this over the
    message-only form wherever the exception is in hand.
    """
    if isinstance(error, (UnresolvableNavigationHost, UnreachableNavigationHost)):
        return False
    message = error.error_message if isinstance(error, FailedToNavigateToUrl) else str(error)
    return is_egress_attributable_navigation_error(message)


async def _unresolvable_navigation_host(url: str, error_message: str) -> str | None:
    """The host of ``url`` when an egress-attributable failure was really a dead target.

    A proxied browser delegates hostname resolution to the proxy, so a target whose address record
    is gone comes back as the proxy failing to open a tunnel. Corroborating with our own resolver is
    what separates "the pool cannot reach this host" from "this host no longer exists" -- the latter
    must not redraw a proxy node, page our egress, or tell the customer our network is at fault.
    """
    if not is_egress_attributable_navigation_error(error_message):
        return None
    try:
        host = canonical_navigation_host(url)
    except InvalidUrl:
        return None
    if not host:
        return None
    return host if await asyncio.to_thread(host_has_no_address_record, host) else None


async def _proxy_unreachable_navigation_host(
    url: str, error_message: str, attempt_started_at: float
) -> tuple[str, int] | None:
    """The host of ``url`` and the provider's status when this attempt's tunnel failure was the provider not reaching
    it. Only a refusal recorded for this host after the attempt started counts, so an earlier attempt's answer or
    another host's cannot move a failure of our own egress onto the site."""
    if driver_nav_error_code(error_message) not in PROXY_TRANSPORT_NAV_ERRORS:
        return None
    try:
        host = canonical_navigation_host(url)
    except InvalidUrl:
        return None
    if not host:
        return None
    # Runs while a failure is being raised: losing the attribution is survivable, replacing the failure is not.
    try:
        status = await app.AGENT_FUNCTION.proxy_unreachable_target_status(host=host, since=attempt_started_at)
    except Exception:
        LOG.warning("Failed to read the proxy provider's answer for a failed navigation", exc_info=True)
        return None
    return (host, status) if status is not None else None


async def _proxy_policy_refused_navigation(
    url: str, error_message: str, since_wall: float, browser_context: BrowserContext | None = None
) -> str | None:
    """What the run says when the proxy provider refused the website of this failed navigation, else None."""
    if driver_nav_error_code(error_message) != "net::ERR_TUNNEL_CONNECTION_FAILED":
        return None
    try:
        host = canonical_navigation_host(url)
    except InvalidUrl:
        return None
    if not host:
        return None
    host_key = to_ascii_host(normalize_host(host.removeprefix("[").removesuffix("]"))).lower()
    local_refusal = (
        BROWSER_PROXY_REFUSALS.get(browser_context, {}).get(host_key) if browser_context is not None else None
    )
    if local_refusal is not None and local_refusal[0] >= since_wall:
        return PROXY_POLICY_REFUSAL_MESSAGES.get(local_refusal[1:])
    context = skyvern_context.current()
    if context is None:
        return None
    if not context.browser_session_id:
        return None
    try:
        refusal = await app.AGENT_FUNCTION.proxy_provider_refusal(
            browser_session_id=context.browser_session_id, host=host, since_wall=since_wall
        )
    except Exception:
        LOG.warning("Failed to read a proxy refusal for navigation", exc_info=True)
        return None
    return PROXY_POLICY_REFUSAL_MESSAGES.get((refusal.status, refusal.reason)) if refusal is not None else None


async def reported_nav_error_code(error: BaseException, url: str | None) -> str | None:
    """The driver's code for a navigation raised outside ``navigate_with_retry``.

    A raw driver navigation never reaches the resolver corroboration above, so a target with no
    address record arrives as the run proxy failing to open a tunnel. Corroborating it here answers
    with the dead-host code, which keeps the target's verdict instead of our egress being blamed for
    it -- and instead of the verdict being dropped, which would cost the run its terminal stop.
    """
    if isinstance(error, FailedToNavigateToUrl):
        return error.nav_error_code
    # A user-defined __str__ can raise or return a non-str, and this runs while a failure is being
    # reported: losing the code is survivable, replacing the failure is not.
    try:
        message = str(error)
        code = driver_nav_error_code(message)
    except BaseException:
        return None
    if code is None or url is None:
        return code
    try:
        dead_host = await _unresolvable_navigation_host(url, message)
        return NO_ADDRESS_RECORD_NAV_ERROR_CODE if dead_host else code
    # Exception, not BaseException: a resolver lookup that fails costs the corroboration, but a
    # cancelled run has to stay cancelled rather than be reported as a navigation verdict.
    except Exception:
        return code


async def record_task_nav_error_code(task_id: str, error: BaseException, url: str | None = None) -> None:
    """Keep the driver's code for a failed navigation the task chose. Action paths catch the driver's error
    themselves, so without this an egress fault reads as a defect in the run."""
    context = skyvern_context.current()
    if context is None:
        return
    # Dropped before the current attempt is read, not only on success: an attempt that reports no
    # code of its own would otherwise be judged on the one before it.
    context.task_nav_error_codes.pop(task_id, None)
    code = await reported_nav_error_code(error, url)
    if code:
        context.task_nav_error_codes[task_id] = code


def clear_task_nav_error_code(task_id: str) -> None:
    """Drop a kept code once the task acts again: the earlier failure is no longer what it ends on."""
    context = skyvern_context.current()
    if context is not None:
        context.task_nav_error_codes.pop(task_id, None)


def redact_url_secrets(url: str) -> str:
    """Reduce a URL to scheme and host for display.

    A single-use sign-in link carries its bearer token in the path, query, or fragment, and the
    display value below reaches both the logs and the run's user-visible failure_reason.
    """
    split = urlsplit(url)
    # hostname, not netloc: netloc carries any user:password@ prefix.
    host = split.hostname
    if not split.scheme or not host:
        return "<redacted>"
    port = f":{split.port}" if split.port else ""
    return f"{split.scheme}://{host}{port}/<redacted>"


async def default_navigation_settle() -> None:
    await asyncio.sleep(settings.BROWSER_ACTION_TIMEOUT_MS / 1000)


async def navigate_with_retry(
    navigate: NavigateFunc,
    url: str,
    retry_times: int,
    settle: SettleFunc,
    wait_until: Literal["load", "domcontentloaded", "commit"] = "load",
    sleep: SleepFunc | None = None,
    log_url: str | None = None,
    stop_retrying: Callable[[], bool] | None = None,
    download_started: Callable[[], bool] | None = None,
    page: Page | None = None,
) -> int | None:
    # Returns the final navigation response's HTTP status, or None when the navigation produced no
    # response object. Task V3 reports it to the model as a starting-page fact.
    # Late-bound so a test patching ``asyncio.sleep`` reaches the retry backoff.
    if sleep is None:
        sleep = asyncio.sleep
    degradation = _DEGRADATION_MAP.get(wait_until, [wait_until])
    # Callers navigating to a secret URL pass a redacted display value; validation and the
    # navigation itself still use the real one.
    display_url = log_url if log_url is not None else url

    # A redacting caller also loses the exception chain and traceback: both carry the original
    # message, and a secret URL must not survive in either.
    redacting = log_url is not None

    # Fail closed before any request is dispatched so a blocked target never reaches the browser.
    try:
        await asyncio.to_thread(validate_navigation_destination, url)
    except BlockedNavigationDestination as error:
        # A self-hosted portal's sign-in link can legitimately resolve to a private host, so the
        # refused URL is as much a secret as an accepted one.
        if not redacting:
            raise
        raise BlockedNavigationDestination(url=display_url, reason=error.reason) from None
    except UnresolvableNavigationHost as error:
        if not redacting:
            raise
        raise UnresolvableNavigationHost(
            url=display_url, host=error.host, error_message=_NO_ADDRESS_RECORD_REFUSAL
        ) from None

    # The destination check above can wait on DNS, and the caller's stop (the run's lost browser connection) may
    # have latched meanwhile; nothing is dispatched then.
    if stop_retrying is not None and stop_retrying():
        raise FailedToNavigateToUrl(url=display_url, error_message="the browser connection was lost before navigation")

    for attempt in range(retry_times):
        strategy = degradation[min(attempt, len(degradation) - 1)]
        LOG.info("Trying to navigate to url", url=display_url, retry_time=attempt, wait_until=strategy)
        try:
            start_wall = time.time()
            start_time = time.monotonic()
            response = await explain_refused_redirect(navigate(strategy), validate_navigation_destination, page)
            # Revalidate the followed redirect chain: page.goto follows redirects at the network
            # layer, so a public entry point can still land on an internal host (SKY-13112).
            await _revalidate_navigation_response(response)
            elapsed = time.monotonic() - start_time
            LOG.info("Page loading time", loading_time=elapsed, url=display_url, wait_until=strategy)
            await settle()
            LOG.info("Successfully navigated to url", url=display_url, retry_time=attempt, wait_until=strategy)
            # The status is what lets the Task V3 loop classify a dead/removed starting URL; a
            # navigation with no response object (about:blank, some continuations) yields None.
            return _navigation_status(response)

        except BlockedNavigationDestination as error:
            # Blocked destinations are permanent; retrying re-issues the same request.
            if not redacting:
                raise
            # This one names a refused redirect hop, not the requested url, so redact that hop
            # rather than substituting the caller's display value for it.
            raise BlockedNavigationDestination(url=redact_url_secrets(error.url), reason=error.reason) from None
        except UnresolvableNavigationHost as error:
            # Only redirect revalidation reaches here, and the browser already fetched the hop it
            # refused: our resolver's silence is a split-horizon view of a live host, not the dead
            # target the verdict would otherwise claim.
            raise BlockedNavigationDestination(
                url=redact_url_secrets(error.url) if redacting else error.url,
                reason=_UNVERIFIABLE_HOST_REASON,
            ) from (None if redacting else error)
        except Exception as error:
            error_str = str(error)
            # Playwright names the destination in its own message, so the raw text carries the
            # secret even though the url field is redacted. Match on the raw text, report the safe one.
            safe_error_str = error_str.replace(url, display_url) if log_url is not None else error_str

            # A slow attachment the interceptor is still streaming times out the goto rather than reporting the download.
            if "Download is starting" in error_str or (download_started is not None and download_started()):
                raise NavigationStartedDownload(url=display_url, error_message=safe_error_str) from (
                    None if redacting else error
                )

            if is_skip_inner_retry_error(error_str):
                # The host is the one part of a secret URL that redaction keeps, so naming it is
                # safe for a redacting caller too.
                dead_host = await _unresolvable_navigation_host(url, error_str)
                if dead_host is not None:
                    LOG.warning(
                        "Navigation target has no DNS address record, failing without a proxy retry",
                        url=display_url,
                        host=dead_host,
                        error=safe_error_str,
                    )
                    raise UnresolvableNavigationHost(
                        url=display_url, host=dead_host, error_message=safe_error_str
                    ) from (None if redacting else error)

                unreachable = await _proxy_unreachable_navigation_host(url, error_str, start_time)
                if unreachable is not None:
                    unreachable_host, upstream_status = unreachable
                    LOG.warning(
                        "Navigation target did not accept the proxy provider's connection in time, failing immediately",
                        url=display_url,
                        host=unreachable_host,
                        upstream_status=upstream_status,
                        error=safe_error_str,
                    )
                    raise UnreachableNavigationHost(
                        url=display_url,
                        host=unreachable_host,
                        upstream_status=upstream_status,
                        error_message=safe_error_str,
                        nav_error_code=driver_nav_error_code(error_str),
                    ) from (None if redacting else error)

                refusal_message = await _proxy_policy_refused_navigation(
                    url, error_str, start_wall, getattr(page, "context", None)
                )
                if refusal_message is not None:
                    raise FailedToNavigateToUrl(
                        url="<redacted>",
                        error_message=f"{refusal_message} net::ERR_TUNNEL_CONNECTION_FAILED",
                        nav_error_code="net::ERR_TUNNEL_CONNECTION_FAILED",
                    ) from None

                LOG.warning(
                    "Non-retriable navigation error, failing immediately",
                    url=display_url,
                    error=safe_error_str,
                )
                raise FailedToNavigateToUrl(
                    url=display_url,
                    error_message=safe_error_str,
                    nav_error_code=driver_nav_error_code(error_str),
                ) from (None if redacting else error)

            # The caller's typed stop ends retries too, rechecked after the backoff so a loss latched while sleeping
            # never reaches another dispatch.
            stopped = stop_retrying is not None and stop_retrying()
            if attempt < retry_times - 1 and not stopped:
                LOG.warning(
                    "Error while navigating to url, retrying",
                    exc_info=not redacting,
                    url=display_url,
                    retry_time=attempt,
                    wait_until=strategy,
                    error=safe_error_str,
                )
                await sleep(1)
                stopped = stop_retrying is not None and stop_retrying()
            if attempt >= retry_times - 1 or stopped:
                # Terminal navigation failure is re-raised as FailedToNavigateToUrl and surfaced
                # via the run's failure_reason; logging at error here double-logs an external
                # (site-unreachable) outcome. Keep the traceback, drop the error level.
                LOG.warning(
                    "Failed to navigate after retries",
                    url=display_url,
                    retry_times=retry_times,
                    error=safe_error_str,
                    exc_info=not redacting,
                )
                raise FailedToNavigateToUrl(
                    url=display_url,
                    error_message=safe_error_str,
                    nav_error_code=driver_nav_error_code(error_str),
                ) from (None if redacting else error)

    # Reached only when retry_times <= 0 (the loop never ran); a real navigation returns or raises inside.
    return None

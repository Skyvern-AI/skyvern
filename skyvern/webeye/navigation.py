from __future__ import annotations

import asyncio
import contextlib
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlsplit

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
from skyvern.webeye.proxy_refusal_receipts import BROWSER_PROXY_REFUSALS

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, Frame, Locator, Page, Request, Response

    from skyvern.webeye.browser_state import BrowserState

LOG = structlog.get_logger()

# Both carry no part of the URL, so a redacting caller can re-raise the refusal verbatim.
_NO_ADDRESS_RECORD_REFUSAL = "refused before dispatch: the resolver reports no address record"
_UNVERIFIABLE_HOST_REASON = "unverifiable host: the destination could not be resolved for review"
PROXY_POLICY_REFUSAL_MESSAGE = (
    "The proxy provider refused this domain. The run could not reach it through the selected proxy."
)

NavigateFunc = Callable[[str], Awaitable[object]]
SettleFunc = Callable[[], Awaitable[None]]
SleepFunc = Callable[[float], Awaitable[None]]

# Targets that never egress: an empty URL (browser_session continuation) and about:blank
# (reconnect to a fresh page). Blocking these would break those flows; pass them through.
_NON_NAVIGATIONAL_TARGETS = frozenset({"", "about:blank"})

# Defensive bound on the redirect walk. Browsers cap redirect chains well below this, so it
# only guards against a pathological/cyclic ``redirected_from`` link, not real navigation.
_MAX_REDIRECT_HOPS = 100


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
        // A GET form's final URL contains form values. Leave that request diagnostic.
        if ((submitter.getAttribute('formmethod') ?? form.getAttribute('method') ?? '').toLowerCase() !== 'post')
            return null;
        address = (submitter.getAttribute('formaction') ?? form.getAttribute('action')) || doc.URL;
        method = 'POST';
        target = submitter.getAttribute('formtarget') ?? form.getAttribute('target') ?? baseTarget;
    }
    const url = new URL(address, el.baseURI);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password) return null;
    url.hash = '';
    return [url.href, method, target];
}"""


async def read_download_navigation_target(
    locator: Locator, page: Page, realm: Page | Frame, *, allow_new_tab: bool = False
) -> tuple[Frame | None, str, str] | None:
    """Read a resolved control's native navigation target. Keep the address only in the action's browser observer."""
    try:
        target = await locator.evaluate(_DOWNLOAD_NAVIGATION_TARGET_JS, timeout=1000)
        if target is None:
            return None
        url, method, name = target
        frame = page.main_frame if realm is page else realm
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
    not resolve and for an untrusted certificate issuer. Callers that redraw a proxy to recover want
    this one: those two are not cleared by another draw.
    """
    return any(pattern in error_message for pattern in PROXY_TRANSPORT_NAV_ERRORS)


def is_egress_attributable_navigation_error(error_message: str) -> bool:
    return any(pattern in error_message for pattern in EGRESS_ATTRIBUTABLE_NAV_ERRORS)


def is_egress_attributable_navigation_failure(error: BaseException) -> bool:
    """Whether a navigation failure is attributable to our own egress rather than the target.

    The error code alone does not settle it: a target with no DNS address record makes the run
    proxy report a tunnel failure, and ``UnresolvableNavigationHost`` is that case already
    distinguished. Prefer this over the message-only form wherever the exception is in hand.
    """
    if isinstance(error, UnresolvableNavigationHost):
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
) -> bool:
    if driver_nav_error_code(error_message) != "net::ERR_TUNNEL_CONNECTION_FAILED":
        return False
    try:
        host = canonical_navigation_host(url)
    except InvalidUrl:
        return False
    if not host:
        return False
    host_key = to_ascii_host(normalize_host(host.removeprefix("[").removesuffix("]"))).lower()
    local_refusal = (
        BROWSER_PROXY_REFUSALS.get(browser_context, {}).get(host_key) if browser_context is not None else None
    )
    if local_refusal is not None and local_refusal[0] >= since_wall:
        return local_refusal[1:] == (452, "blocked")
    context = skyvern_context.current()
    if context is None:
        return False
    if not context.browser_session_id:
        return False
    try:
        refusal = await app.AGENT_FUNCTION.proxy_provider_refusal(
            browser_session_id=context.browser_session_id, host=host, since_wall=since_wall
        )
    except Exception:
        LOG.warning("Failed to read a proxy refusal for navigation", exc_info=True)
        return False
    return refusal is not None and refusal.status == 452 and refusal.reason == "blocked"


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
    browser_context: BrowserContext | None = None,
) -> int | None:
    # Returns the final navigation response's HTTP status when one is available (None when the
    # navigation produced no response object). Additive: every caller today ignores the return; the
    # value exists so the Task V3 loop can classify a dead/removed starting URL (a hard 404/410).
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
            response = await navigate(strategy)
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

                if await _proxy_policy_refused_navigation(url, error_str, start_wall, browser_context):
                    raise FailedToNavigateToUrl(
                        url="<redacted>",
                        error_message=f"{PROXY_POLICY_REFUSAL_MESSAGE} net::ERR_TUNNEL_CONNECTION_FAILED",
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

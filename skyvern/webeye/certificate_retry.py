from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Literal, NamedTuple, Protocol
from urllib.parse import urlsplit

import structlog
from playwright.async_api import BrowserContext, Download
from playwright.async_api import Error as DriverError
from playwright.async_api import Frame, Page, Request, Response

from skyvern.utils.contained_effects import contained_effect
from skyvern.webeye.navigation import driver_nav_error_code, validate_navigation_destination

LOG = structlog.get_logger()
CERTIFICATE_REFUSED = "net::ERR_CERT_AUTHORITY_INVALID"
_LOAD_ABORTED = "net::ERR_ABORTED"
RetryOutcome = Literal["loaded", "download", "refused_again", "not_loaded", "none"]
_WaitUntil = Literal["commit", "domcontentloaded", "load", "networkidle"]
_LOAD_END_S = 5.0
_SECURITY_STATE_READ_S = 2.0
_SECURITY_STATE_RETRY_S = 0.3
_EXIT_ATTR = "_skyvern_browser_exit"
_REFUSAL_ATTR = "_skyvern_refusal"
_HELD_ATTR = "_skyvern_held_error_page"
_CONFIRMED_ATTR = "_skyvern_confirmed_refusals"


class BrowserExit(Protocol):
    """The proxy exit that one browser's connections leave through."""

    provider: str
    route: str

    def exit_facts(self, host: str) -> Mapping[str, str]:
        """What the proxy said about the exit of the last tunnel to ``host``."""
        ...

    async def renew(self, url: str) -> bool:
        """Whether the browser's next connections leave through another exit. When those for the page at ``url``
        cannot, all of them keep theirs."""
        ...


def set_browser_exit(context: BrowserContext, browser_exit: BrowserExit) -> None:
    # On the context, so the collector frees both together. An exit reaches its run's pages through its launch's finished
    # tasks, so a module-level weak-key map would never clear.
    vars(context)[_EXIT_ATTR] = browser_exit


@dataclass(eq=False)
class Refusal:
    """The last navigation of one page that the browser refused for its certificate."""

    entry_id: int | None
    host: str | None
    certificate_sha256: str | None
    alike: bool
    outcome: RetryOutcome = "none"
    no_try_reason: str | None = None
    next_error_code: str | None = None


class _Certificate(NamedTuple):
    error_code: str | None = None
    issuer: str | None = None
    sha256: str | None = None


def refused_alike(page: Page | None) -> bool:
    """Whether the page's last load was refused with the certificate of an earlier refusal for the same host, so a
    further try is not worth its cost. It does not say whose certificate that is."""
    refusal: Refusal | None = vars(page).get(_REFUSAL_ATTR) if page is not None else None
    return refusal is not None and refusal.alike


def loaded_again(page: Page) -> bool:
    """Whether the page's last navigation loaded only on its second try, through another exit."""
    refusal: Refusal | None = vars(page).get(_REFUSAL_ATTR)
    return refusal is not None and refusal.outcome == "loaded"


def hold_error_page(page: Page) -> None:
    """Never reload the error page on screen: it can hold a form that somebody else sent. The hold ends when the page
    shows another document."""
    if not page.url.startswith("chrome-error:") or _HELD_ATTR in vars(page):
        return
    vars(page)[_HELD_ATTR] = True

    def navigated(frame: Frame) -> None:
        if frame == page.main_frame:
            vars(page).pop(_HELD_ATTR, None)
            page.remove_listener("framenavigated", navigated)

    page.on("framenavigated", navigated)


def _warn(message: str, error: Exception) -> None:
    # No traceback: a driver message and the navigation error chained to it can both hold the full url.
    LOG.warning(message, error_type=type(error).__name__)


async def read_certificate_state(page: Page) -> dict[str, Any]:
    """Chrome's certificate state for the document on screen. Raises when Chrome cannot answer.
    Chrome sends the tab's visible security state with its reply to Security.enable; the headless shell sends none,
    and it shows no certificate warning to proceed past either."""
    unanswered = False
    for attempt in range(2):
        # Its own session, not the cached one: a session opened before a certificate warning replaced the document is
        # no longer attached to the page.
        try:
            session = await asyncio.wait_for(page.context.new_cdp_session(page), _SECURITY_STATE_READ_S)
        except Exception as error:
            unanswered = unanswered or isinstance(error, TimeoutError)
            if not attempt:
                await asyncio.sleep(_SECURITY_STATE_RETRY_S)
                continue
            if unanswered:
                raise
            # An engine without CDP, which Task V3 already tolerates for document identity. Every engine the browser
            # factory registers is Chromium, which opens one unless its page is already gone.
            _warn("Cannot read the security state on this engine", error)
            return {}
        states: list[dict[str, Any]] = []

        # A plain function: Playwright tags each handler with an attribute, which a builtin method cannot take.
        def listener(event: dict[str, Any], received: list[dict[str, Any]] = states) -> None:
            received.append(event)

        session.on("Security.visibleSecurityStateChanged", listener)
        try:
            await asyncio.wait_for(session.send("Security.enable"), _SECURITY_STATE_READ_S)
        except Exception:
            if attempt:
                raise
            unanswered = True
            # A cross-site navigation can swap the page's target mid-read; one retry rides it out.
            await asyncio.sleep(_SECURITY_STATE_RETRY_S)
            continue
        finally:
            # A crashed tab or an open dialog can leave detach unanswered.
            with contextlib.suppress(Exception):
                await asyncio.wait_for(session.detach(), _SECURITY_STATE_READ_S)
        if not states:
            LOG.info("Got no security state for the page")
            return {}
        return (states[-1].get("visibleSecurityState") or {}).get("certificateSecurityState") or {}
    return {}


async def history_entry(page: Page) -> tuple[int, str] | None:
    for attempt in range(2):
        session = None
        try:
            async with asyncio.timeout(_SECURITY_STATE_READ_S):
                session = await page.context.new_cdp_session(page)
                history = await session.send("Page.getNavigationHistory")
                entry = history["entries"][history["currentIndex"]]
                return int(entry["id"]), str(entry["url"])
        except Exception as error:
            # A target swap can leave this read unanswered too, right after a click.
            if attempt:
                _warn("Cannot read the current browser history entry", error)
        finally:
            if session is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(session.detach(), _SECURITY_STATE_READ_S)
    return None


class _Load(NamedTuple):
    """The addresses that one load asked for, and how it ended when it shows no page of the site."""

    hops: list[str]
    error_page: asyncio.Event
    download: asyncio.Event


@contextlib.contextmanager
def _watch_load(page: Page) -> Iterator[_Load]:
    load = _Load([], asyncio.Event(), asyncio.Event())

    def requested(request: Request) -> None:
        # A service worker's request has no frame.
        with contextlib.suppress(Exception):
            if request.is_navigation_request() and request.frame == page.main_frame:
                load.hops.append(request.url)

    def navigated(frame: Frame) -> None:
        if frame == page.main_frame and frame.url.startswith("chrome-error:"):
            load.error_page.set()

    def downloading(download: Download) -> None:
        # The driver also gives this page the file of a tab that it has only just opened.
        if download.url.partition("#")[0] in load.hops:
            load.download.set()

    page.on("request", requested)
    page.on("framenavigated", navigated)
    page.on("download", downloading)
    try:
        yield load
    finally:
        page.remove_listener("request", requested)
        page.remove_listener("framenavigated", navigated)
        page.remove_listener("download", downloading)


async def _comes(event: asyncio.Event) -> bool:
    # The driver can raise before the error document commits, which interrupts a navigation sent in between.
    try:
        return await asyncio.wait_for(event.wait(), _LOAD_END_S)
    except TimeoutError:
        return False


async def _certificate(page: Page) -> _Certificate:
    try:
        state = await read_certificate_state(page)
        chain = state.get("certificate")
        return _Certificate(
            error_code=state.get("certificateNetworkError"),
            issuer=(state.get("issuer") or "")[:100] or None,
            sha256=hashlib.sha256(base64.b64decode(chain[0])).hexdigest()[:16] if chain else None,
        )
    except Exception as error:
        _warn("Cannot read the refused certificate", error)
        return _Certificate()


def _host(url: str) -> str | None:
    try:
        return urlsplit(url).hostname
    except ValueError:
        return None


def _record(
    page: Page,
    entry: tuple[int | None, str],
    certificate: _Certificate,
    browser_exit: BrowserExit | None,
    previous: Refusal | None,
) -> tuple[Refusal, dict[str, str | None]]:
    entry_id, url = entry
    host = _host(url)
    alike = (
        previous is not None
        and previous.host == host
        and (certificate.sha256 is None or previous.certificate_sha256 in (None, certificate.sha256))
    )
    refusal = Refusal(entry_id, host, certificate.sha256, alike)
    vars(page)[_REFUSAL_ATTR] = refusal
    facts = browser_exit.exit_facts(host) if browser_exit and host else {}
    return refusal, {
        "host": host,
        "certificate_issuer": certificate.issuer,
        "certificate_sha256": certificate.sha256,
        "exit_ip": facts.get("x-exit-ip"),
        "exit_asn": facts.get("x-exit-asn"),
        "exit_country": facts.get("x-exit-country"),
        "proxy_provider": browser_exit.provider if browser_exit else None,
        "proxy_route": browser_exit.route if browser_exit else None,
    }


def _log_refusal(
    details: dict[str, str | None],
    *,
    place: str,
    next_try: RetryOutcome,
    no_try_reason: str | None,
    next_error_code: str | None = None,
) -> None:
    with contained_effect("log a refused certificate"):
        LOG.warning(
            "Browser refused a page's certificate",
            **details,
            place=place,
            next_try=next_try,
            no_try_reason=no_try_reason,
            next_error_code=next_error_code,
        )


async def _prepare_reload(
    page: Page,
    entry: tuple[int, str] | None,
    browser_exit: BrowserExit | None,
    hops: list[str] | None,
) -> str | None:
    """Give the browser another exit. Returns why the page must not be reloaded, or None when it can be."""
    if entry is None:
        return "no_error_page"
    if _HELD_ATTR in vars(page):
        return "not_own_navigation"
    if browser_exit is None:
        return "no_new_exit"
    if hops:
        # The reload's response starts at the refused hop, so the caller's own redirect check cannot see earlier ones.
        earlier = hops[:-1] if hops[-1].partition("#")[0] == entry[1].partition("#")[0] else hops
        try:
            for hop in earlier:
                await asyncio.to_thread(validate_navigation_destination, hop)
        except Exception:
            return "blocked_hop"
    try:
        if not await browser_exit.renew(entry[1]):
            return "no_new_exit"
    except Exception as error:
        _warn("Cannot renew the browser exit", error)
        return "no_new_exit"

    current = await history_entry(page)
    if current is None:
        return "no_error_page"
    if current[0] != entry[0] or not page.url.startswith("chrome-error:"):
        return "page_moved"
    return None


async def _retry(
    page: Page,
    entry: tuple[int, str] | None,
    *,
    place: str,
    timeout: float | None,
    wait_until: _WaitUntil | None,
    hops: list[str] | None = None,
    previous: Refusal | None = None,
) -> tuple[Refusal | None, Response | None]:
    certificate = await _certificate(page) if entry else _Certificate()
    if hops is None and certificate.error_code != CERTIFICATE_REFUSED:
        return None, None

    refused = entry or (None, hops[-1] if hops else "")
    browser_exit: BrowserExit | None = vars(page.context).get(_EXIT_ATTR)
    # Per host, the refusal that another exit repeated with the same certificate. On the context, so a site whose own
    # certificate is bad costs one extra load in the whole browser, not one for each navigation.
    confirmed: dict[str | None, Refusal] = vars(page.context).setdefault(_CONFIRMED_ATTR, {})
    known = confirmed.get(_host(refused[1]))
    refusal, details = _record(page, refused, certificate, browser_exit, known or previous)
    try:
        settled = known is not None and refusal.alike
        refusal.no_try_reason = (
            "same_certificate" if settled else await _prepare_reload(page, entry, browser_exit, hops)
        )
        if refusal.no_try_reason is not None:
            return refusal, None

        refusal.outcome = "not_loaded"
        with _watch_load(page) as load:
            try:
                # A reload repeats only the refused hop, with its method, body and referrer.
                response = await page.reload(timeout=timeout, wait_until=wait_until)
            except Exception as error:
                code = driver_nav_error_code(str(error))
                if code == _LOAD_ABORTED and await _comes(load.download):
                    refusal.outcome = "download"
                    if hops is not None:
                        # The driver says this itself after a goto, and callers read it; after a reload it does not.
                        raise DriverError("Page.goto: Download is starting") from error
                    return refusal, None
                if code not in (None, _LOAD_ABORTED):
                    await _comes(load.error_page)
                if code != CERTIFICATE_REFUSED:
                    refusal.next_error_code = code
                    if hops is not None:
                        raise
                    return refusal, None
                refusal.outcome = "refused_again"
            else:
                refusal.outcome = "loaded"
                return refusal, response
    finally:
        _log_refusal(
            details,
            place=place,
            next_try=refusal.outcome,
            no_try_reason=refusal.no_try_reason,
            next_error_code=refusal.next_error_code,
        )

    # The reload can have been redirected, so the page now refused can be another host's.
    refused = await history_entry(page) or refused
    second, details = _record(page, refused, await _certificate(page), browser_exit, refusal)
    second.outcome = "refused_again"
    # A certificate that could not be read also counts as alike, but it proves nothing about the site.
    if second.alike and refusal.certificate_sha256 and second.certificate_sha256:
        confirmed[second.host] = second
    _log_refusal(details, place=place, next_try="none", no_try_reason="second_try")
    return second, None


async def goto(
    page: Page,
    url: str,
    *,
    place: str,
    timeout: float,
    navigate: Callable[..., Awaitable[Response | None]] | None = None,
    **kwargs: Any,
) -> Response | None:
    """``page.goto``, or the caller's own ``navigate``, plus one reload through another exit when the browser refuses the
    page's certificate. Raises the first load's error, but the reload's own one when that fails for another reason or
    starts a file download."""
    previous: Refusal | None = vars(page).get(_REFUSAL_ATTR)
    if previous is not None:
        # It says nothing about this load. It stays on the page, because a download leaves its error page on screen.
        previous.alike = False
        if previous.outcome == "loaded" or not page.url.startswith("chrome-error:"):
            previous = None
    with _watch_load(page) as load:
        try:
            response = await (navigate or page.goto)(url, timeout=timeout, **kwargs)
            vars(page).pop(_REFUSAL_ATTR, None)
        except Exception as error:
            if driver_nav_error_code(str(error)) != CERTIFICATE_REFUSED:
                raise
            entry = await history_entry(page) if await _comes(load.error_page) else None
            refusal, response = await _retry(
                page,
                entry,
                place=place,
                timeout=timeout,
                wait_until=kwargs.get("wait_until"),
                hops=load.hops or [url],
                previous=previous,
            )
            if refusal is None or refusal.outcome != "loaded":
                raise
    return response


async def reload_refused_page(page: Page, *, place: str, timeout: float | None = None) -> Refusal | None:
    """The same single reload for a page that a click, a form or a script navigated. Returns the page's refused
    navigation, also one that was tried again before, and None for any other page."""
    if not page.url.startswith("chrome-error:"):
        return None
    entry = await history_entry(page)
    if entry is None:
        return None
    refusal: Refusal | None = vars(page).get(_REFUSAL_ATTR)
    if refusal is not None and refusal.entry_id is None and refusal.host == _host(entry[1]):
        # ``goto`` already handled this load, and could not read its history entry then.
        refusal.entry_id = entry[0]
    if refusal is None or refusal.entry_id != entry[0] or refusal.outcome == "loaded":
        refusal, _ = await _retry(page, entry, place=place, timeout=timeout, wait_until="commit")
    return refusal

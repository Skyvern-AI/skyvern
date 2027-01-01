"""Carry websites' local storage between browsers that share no profile directory. A browser shows it only to a page
of the website, so each website is opened on a blank page that is answered locally."""

import asyncio
import contextlib
import itertools
import json
import zipfile
from collections.abc import Awaitable, Callable, Iterable, Mapping
from pathlib import Path
from typing import Any

import structlog
from playwright.async_api import BrowserContext, CDPSession, Page
from pydantic import TypeAdapter
from typing_extensions import TypedDict

from skyvern.utils.url_validators import redacted_url_origin
from skyvern.webeye.profile_cookie_merge import write_private_json

LOG = structlog.get_logger()

# A one-shot seed beside the sign-in cookies, for a profile whose last browser left no profile directory.
SIGNIN_STORAGE_FILENAME = ".skyvern_signin_storage.json"
MAX_SITE_STORAGE_BYTES = 4 * 1024 * 1024
_RESTORE_TIMEOUT_SECONDS = 10
_HISTORY_TIMEOUT_SECONDS = 2
_HIDDEN_TAB_TIMEOUT_SECONDS = 3
_TAB_CLOSE_TIMEOUT_SECONDS = 2
_MAX_TABS = 6

# Invalid Unicode, such as a compressed cache, is left out: it would not come back as it was.
_READ = """([origin, limit]) => {
  if (location.origin !== origin) return null;
  const items = Array.from({ length: localStorage.length }, (_, index) => localStorage.key(index))
    .map(name => ({ name, value: localStorage.getItem(name) }))
    .filter(({ name, value }) => name.isWellFormed() && value.isWellFormed());
  return items.reduce((size, { name, value }) => size + name.length + value.length, 0) > limit ? null : items;
}"""
# What the browser already holds stays: the saved storage can come from a session that started without it, signed out.
_WRITE = """([origin, items]) => {
  if (location.origin !== origin) return null;
  if (localStorage.length) return false;
  for (const { name, value } of items) localStorage.setItem(name, value);
  return true;
}"""


class StorageItem(TypedDict):
    name: str
    value: str


class SiteStorage(TypedDict):
    origin: str
    localStorage: list[StorageItem]


_SITES = TypeAdapter(list[SiteStorage])


class _HiddenTabSession:
    """A CDP session with a tab that the driver has no page for, sent through the driver's session with the browser."""

    def __init__(self, browser: CDPSession, session_id: str) -> None:
        self._browser = browser
        self._session_id = session_id
        self._numbers = itertools.count(1)
        self._replies: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._handlers: dict[str, Callable[[dict[str, Any]], Awaitable[None]]] = {}
        browser.on("Target.receivedMessageFromTarget", self._receive)

    def on(self, event: str, handler: Callable[[dict[str, Any]], Awaitable[None]]) -> None:
        self._handlers[event] = handler

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        number = next(self._numbers)
        reply = self._replies[number] = asyncio.get_running_loop().create_future()
        message = json.dumps({"id": number, "method": method, "params": params or {}})
        await self._browser.send("Target.sendMessageToTarget", {"sessionId": self._session_id, "message": message})
        answer = await reply
        if "error" in answer:
            raise RuntimeError(f"{method} failed in a hidden tab")
        return answer["result"]

    async def _receive(self, event: dict[str, Any]) -> None:
        message = json.loads(event["message"])
        if reply := self._replies.pop(message.get("id"), None):
            if not reply.done():
                reply.set_result(message)
        elif handler := self._handlers.get(message.get("method")):
            await handler(message["params"])


class _BlankTab:
    """A tab in which every page of the website at hand is blank and nothing else loads."""

    def __init__(self, session: CDPSession | _HiddenTabSession) -> None:
        self._session = session
        self._origin = ""

    async def set_up(self) -> None:
        self._session.on("Fetch.requestPaused", self._answer)
        await asyncio.gather(
            self._session.send("Network.enable"),
            # A website's service worker answers before the interception does, so it would run the real website here.
            self._session.send("Network.setBypassServiceWorker", {"bypass": True}),
            self._session.send("Fetch.enable"),
        )

    async def _answer(self, request: dict[str, Any]) -> None:
        answer = {"requestId": request["requestId"]}
        # A tab that has moved on no longer waits for this answer.
        with contextlib.suppress(Exception):
            if request["request"]["url"].startswith(f"{self._origin}/"):
                html = [{"name": "content-type", "value": "text/html"}]
                await self._session.send(
                    "Fetch.fulfillRequest", {**answer, "responseCode": 200, "responseHeaders": html}
                )
            else:
                # Chrome tries https before an http website and comes back to it when that fails.
                await self._session.send("Fetch.failRequest", {**answer, "errorReason": "ConnectionRefused"})

    async def run(self, origin: str, script: str) -> dict[str, Any]:
        self._origin = origin
        await self._session.send("Page.navigate", {"url": origin})
        return await self._session.send("Runtime.evaluate", {"expression": script, "returnByValue": True})


async def _open_websites(context: BrowserContext) -> list[str]:
    """The websites in the open tabs, then those the tabs showed before, then those embedded in their pages."""
    pages = list(context.pages)

    async def earlier_urls(page: Page) -> list[str]:
        try:
            async with asyncio.timeout(_HISTORY_TIMEOUT_SECONDS):
                session = await context.new_cdp_session(page)
                history = await session.send("Page.getNavigationHistory")
        except Exception:
            return []
        return [entry["url"] for entry in reversed(history["entries"])]

    histories = await asyncio.gather(*(earlier_urls(page) for page in pages))
    urls = [page.url for page in pages]
    urls += [url for history in histories for url in history]
    urls += [frame.url for page in pages for frame in page.frames]
    websites = dict.fromkeys(map(redacted_url_origin, urls))
    return [website for website in websites if website.startswith(("http://", "https://"))]


async def _on_blank_tabs(
    context: BrowserContext, scripts: Mapping[str, str], deadline: float, log: structlog.stdlib.BoundLogger
) -> dict[str, Any]:
    """Never raises. A result is None where the script failed or the browser did not open the website, and missing
    where ``deadline`` came first."""
    pending = list(scripts)[::-1]
    results: dict[str, Any] = {}
    visible_tabs = 0
    errors: set[str] = set()
    closing: list[Callable[[], Awaitable[Any]]] = []
    opening = asyncio.Lock()

    async def hidden_tab() -> _BlankTab:
        nonlocal visible_tabs
        if context.browser is None:
            raise RuntimeError("The driver has no browser for this context")
        browser = await context.browser.new_browser_cdp_session()
        creating = asyncio.ensure_future(browser.send("Target.createTarget", {"url": "about:blank", "hidden": True}))

        async def close() -> None:
            # Waits for the tab, because the browser can have made it although its answer came after the time limit.
            try:
                await browser.send("Target.closeTarget", {"targetId": (await creating)["targetId"]})
            finally:
                await browser.detach()

        closing.append(close)
        target = {"targetId": (await asyncio.shield(creating))["targetId"]}
        attached = await browser.send("Target.attachToTarget", {**target, "flatten": False})
        tab = _BlankTab(_HiddenTabSession(browser, attached["sessionId"]))
        info, _ = await asyncio.gather(browser.send("Target.getTargetInfo", target), tab.set_up())
        # A Chrome that does not know hidden tabs has opened a normal one.
        visible_tabs += info["targetInfo"]["type"] == "page"
        return tab

    async def work() -> None:
        nonlocal visible_tabs
        try:
            async with asyncio.timeout(_HIDDEN_TAB_TIMEOUT_SECONDS):
                tab = await hidden_tab()
        except Exception as exc:
            errors.add(type(exc).__name__)
            # Opened one at a time: concurrent new_page calls over CDP close each other's targets.
            async with opening:
                if not pending:
                    return
                opened = asyncio.ensure_future(context.new_page())

                async def close() -> None:
                    await (await opened).close()

                closing.append(close)
                page = await asyncio.shield(opened)
                visible_tabs += 1
            tab = _BlankTab(await context.new_cdp_session(page))
            await tab.set_up()
        while pending:
            origin = pending.pop()
            answer = await tab.run(origin, scripts[origin])
            if "exceptionDetails" in answer:
                # Only that it failed: the text of the exception can name an item.
                errors.add("ScriptError")
                results[origin] = None
            else:
                results[origin] = answer["result"].get("value")

    try:
        async with asyncio.timeout_at(deadline):
            # A tab that fails leaves the remaining websites to the other tabs.
            ended = await asyncio.gather(*(work() for _ in range(min(_MAX_TABS, len(pending)))), return_exceptions=True)
            errors.update(type(error).__name__ for error in ended if error)
    except Exception as exc:
        errors.add(type(exc).__name__)
    finally:
        # Bounded so a dead browser cannot hold up a session's start or end.
        with contextlib.suppress(Exception):
            async with asyncio.timeout(_TAB_CLOSE_TIMEOUT_SECONDS):
                await asyncio.gather(*(close() for close in closing), return_exceptions=True)
    if errors or visible_tabs:
        log.warning(
            "Blank tabs for websites' storage were visible or failed",
            websites=len(scripts),
            websites_reached=len(results),
            visible_tabs=visible_tabs,
            error_types=sorted(errors),
        )
    return results


async def read_site_storage(
    context: BrowserContext,
    saved: Iterable[str],
    *,
    deadline: float,
    log: structlog.stdlib.BoundLogger | None = None,
) -> list[SiteStorage]:
    """Read the websites in the open tabs, then the ``saved`` ones, and return those read by ``deadline``, in that
    order and also the empty ones; never raises."""
    log = (log or LOG).bind(step="read")
    open_websites: list[str] = []
    try:
        async with asyncio.timeout_at(deadline):
            open_websites = await _open_websites(context)
    except Exception as exc:
        log.warning("Could not list the open websites; reading the saved ones", error_type=type(exc).__name__)
    # The saved ones go last: one that is not reached still has its saved storage.
    scripts = {
        origin: f"({_READ})({json.dumps([origin, MAX_SITE_STORAGE_BYTES])})" for origin in [*open_websites, *saved]
    }
    results = await _on_blank_tabs(context, scripts, deadline, log)
    return [
        {"origin": origin, "localStorage": results[origin]} for origin in scripts if results.get(origin) is not None
    ]


async def write_site_storage(
    context: BrowserContext,
    sites: Iterable[SiteStorage],
    *,
    deadline: float,
    log: structlog.stdlib.BoundLogger | None = None,
) -> dict[str, bool | None]:
    """Put each site's storage into a browser that holds none for it; never raises. Of each website reached by
    ``deadline`` it returns whether it was put in, or None if it cannot be put into this browser."""
    scripts = {
        site["origin"]: f"({_WRITE})({json.dumps([site['origin'], site['localStorage']])})"
        for site in sites
        if site["localStorage"]
    }
    return await _on_blank_tabs(context, scripts, deadline, (log or LOG).bind(step="write"))


def savable_site_storage(sites: Iterable[SiteStorage], max_bytes: int = MAX_SITE_STORAGE_BYTES) -> list[SiteStorage]:
    """Leaves out the largest ones first: a login is small, and what outgrows the bound is a website's cache."""
    filled = [site for site in sites if site["localStorage"]]
    fitting: set[str] = set()
    for size, origin in sorted((len(json.dumps(site)) + 2, site["origin"]) for site in filled):
        max_bytes -= size
        if max_bytes < 0:
            break
        fitting.add(origin)
    if len(fitting) < len(filled):
        LOG.warning("Leaving out the storage of some websites", sites=len(filled), kept=len(fitting))
    return [site for site in filled if site["origin"] in fitting]


def write_signin_storage(profile_dir: str, sites: Iterable[SiteStorage]) -> None:
    """Make ``sites`` the profile's sign-in storage seed; with none, the profile has no seed. A failed write is only
    logged, so it never costs the cookies."""
    path = Path(profile_dir, SIGNIN_STORAGE_FILENAME)
    try:
        if kept := savable_site_storage(sites):
            write_private_json(str(path), kept)
        else:
            path.unlink(missing_ok=True)
    except OSError as exc:
        LOG.warning("Could not write the site storage seed", error_type=type(exc).__name__)


def read_signin_storage(profile: Path | zipfile.Path) -> list[SiteStorage]:
    """The sign-in storage seed in a profile's directory or ZIP; an unreadable one counts as none, so it never costs
    the cookies."""
    try:
        with (profile / SIGNIN_STORAGE_FILENAME).open("rb") as seed:
            return _SITES.validate_json(seed.read(MAX_SITE_STORAGE_BYTES))
    except FileNotFoundError:
        return []
    except Exception as exc:
        LOG.warning("Ignoring an unreadable site storage seed", error_type=type(exc).__name__)
        return []


async def restore_signin_storage(browser_context: BrowserContext | None, user_data_dir: str | None) -> None:
    """Put a profile's storage seed back and keep in it only the websites that this browser did not open, so a later
    write-back archives the browser's own storage. Never raises: the browser starts without it."""
    if browser_context is None or not user_data_dir:
        return
    try:
        sites = read_signin_storage(Path(user_data_dir))
        if not sites:
            return
        deadline = asyncio.get_running_loop().time() + _RESTORE_TIMEOUT_SECONDS
        results = await write_site_storage(browser_context, sites, deadline=deadline)
        left = [site for site in sites if results.get(site["origin"]) is None]
        write_signin_storage(user_data_dir, left)
        LOG.info("Restored site storage into browser profile", sites=len(sites), left=len(left), sampling=True)
    except Exception:
        LOG.warning("Failed to restore site storage", exc_info=True)

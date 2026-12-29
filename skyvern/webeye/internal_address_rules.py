"""Chrome rules that refuse an internal address before the request leaves the browser, on every redirect and for every
file that a page loads. They read the address as written: a name that leads to an internal address is found only by the
check after the navigation."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import re
import tempfile
import time
from collections import deque
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import urlsplit

import structlog

from skyvern.config import settings
from skyvern.exceptions import InvalidUrl, SkyvernException
from skyvern.utils.url_validators import canonical_navigation_host

if TYPE_CHECKING:
    from playwright.async_api import BrowserContext, BrowserType, Frame, Page, Request

LOG = structlog.get_logger()

_INTERNAL_DOMAINS = ["internal", "local", "localhost", "svc"]
# Hosts as the browser writes them: the numbers that ``is_blocked_ip`` refuses, and each name without a dot.
# Chrome's RE2 and Python's ``re`` both read these patterns.
_INTERNAL_HOSTS = (
    r"(0|10|127|22[4-9]|2[345][0-9])(\.[0-9]{1,3}){3}",
    r"(169\.254|192\.168|198\.1[89])(\.[0-9]{1,3}){2}",
    r"172\.(1[6-9]|2[0-9]|3[01])(\.[0-9]{1,3}){2}",
    r"100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])(\.[0-9]{1,3}){2}",
    r"(192\.0\.[02]|198\.51\.100|203\.0\.113)\.[0-9]{1,3}",
    # IPv6: all that is outside the public range 2000::/3, and what is reserved inside it.
    r"\[(|[0-9a-f]{1,3}|[014-9a-f][0-9a-f]{3}):[0-9a-f:]*\]",
    r"\[(2001:(db8|1?[0-9a-f]{0,2})|2002|3fff:[0-9a-f]{0,3}):[0-9a-f:]*\]",
    r"[^./:@\[]+",
)
# Chrome leaves out main_frame unless the types are listed.
_RESOURCE_TYPES = [
    "main_frame",
    "sub_frame",
    "stylesheet",
    "script",
    "image",
    "font",
    "object",
    "xmlhttprequest",
    "ping",
    "csp_report",
    "media",
    "websocket",
    "webtransport",
    "webbundle",
    "other",
]
_MANIFEST = {
    "manifest_version": 3,
    "name": "Skyvern address check",
    "version": "1",
    # Without a fixed key, a saved browser profile gets one more entry for this extension at every launch.
    "key": base64.b64encode(b"skyvern address check").decode(),
    "permissions": ["declarativeNetRequest"],
    "declarative_net_request": {
        "rule_resources": [{"id": "internal_addresses", "enabled": True, "path": "rules.json"}]
    },
}
# Chrome refuses port 1 itself, so this request stays in the browser while the rules are not active yet.
_PROBE_URL = "http://skyvern-address-check:1/"
_START_TIMEOUT_SECONDS = 30
_MAX_LOGGED_HOSTS = 50
_MAX_KEPT_NAVIGATIONS = 100
_FAILED_NAVIGATIONS_ATTR = "_skyvern_failed_navigations"


class RefusedNavigation(NamedTuple):
    at: float
    address: str


def _as_written(hosts: Iterable[str]) -> set[str]:
    """``hosts`` as the browser writes them in an address, without the entries that are no host."""
    written = set()
    for host in hosts:
        name = host.strip().strip("[].")
        with contextlib.suppress(InvalidUrl):
            written.add(canonical_navigation_host(f"http://[{name}]" if ":" in name else f"http://{name}"))
    return {host for host in written if host}


def _address_pattern(host: str) -> str:
    return rf"^(https?|wss?)://([^/@]*@)?{host}\.?(:[0-9]*)?/"


def _rules(blocked: set[str], allowed: set[str]) -> list[dict[str, Any]]:
    conditions: list[tuple[str, dict[str, Any]]] = [("block", {"requestDomains": _INTERNAL_DOMAINS})]
    conditions += [("block", {"regexFilter": _address_pattern(host)}) for host in _INTERNAL_HOSTS]
    for action, hosts in (("block", blocked), ("allow", allowed)):
        for dots in sorted({host.count(".") for host in hosts}):
            # Chrome drops a long pattern without an error, so the names are not in it. "requestDomains" also matches
            # their subdomains, so the pattern counts the dots.
            names = sorted(host for host in hosts if host.count(".") == dots)
            pattern = _address_pattern(rf"[^./]+(\.[^./]+){{{dots}}}")
            conditions.append((action, {"requestDomains": names, "regexFilter": pattern}))
    # Between rules of the same priority, Chrome takes "allow" over "block".
    return [
        {"id": number, "action": {"type": action}, "condition": {**condition, "resourceTypes": _RESOURCE_TYPES}}
        for number, (action, condition) in enumerate(conditions, start=1)
    ]


def _is_refused(host: str, blocked: set[str], allowed: set[str]) -> bool:
    if host in allowed:
        return False
    internal = host.rpartition(".")[2] in _INTERNAL_DOMAINS or any(re.fullmatch(p, host) for p in _INTERNAL_HOSTS)
    return internal or host in blocked


def _write_extension(directory: Path, rules: list[dict[str, Any]]) -> None:
    (directory / "rules.json").write_text(json.dumps(rules))
    (directory / "manifest.json").write_text(json.dumps(_MANIFEST))


def _with_extension(options: dict[str, Any], directory: str) -> dict[str, Any]:
    args = list(options.get("args") or ())
    for switch in ("--disable-extensions-except", "--load-extension"):
        # Chrome reads only the last value of a switch, so the paths given before go into ours.
        given = [arg.removeprefix(f"{switch}=") for arg in args if arg.startswith(f"{switch}=")]
        args.append(f"{switch}={','.join([*given[-1:], directory])}")
    options = {**options, "args": args}
    if options.get("headless", True):
        # Playwright's default headless browser is a smaller build that loads no extensions.
        options.setdefault("channel", "chromium")
    return options


async def _wait_until_active(context: BrowserContext) -> None:
    # A page that a saved profile brings back may forbid this request itself.
    blank = next((page for page in context.pages if page.url == "about:blank"), None)
    try:
        async with asyncio.timeout(_START_TIMEOUT_SECONDS):
            page = blank or await context.new_page()
            while True:
                async with page.expect_event(
                    "requestfailed", lambda request: request.url == _PROBE_URL, timeout=0
                ) as failed:
                    await page.evaluate("url => fetch(url, { mode: 'no-cors' }).catch(() => {})", _PROBE_URL)
                if "ERR_BLOCKED_BY_CLIENT" in ((await failed.value).failure or ""):
                    break
                await asyncio.sleep(0.05)
    except TimeoutError:
        raise SkyvernException(
            "The browser did not load the rules that refuse internal addresses, so Skyvern doesn't use it. "
            "ENABLE_URL_VALIDATION turns these rules on."
        ) from None
    if page is not blank:
        await page.close()


def _report_refused_requests(context: BrowserContext, blocked: set[str], allowed: set[str]) -> None:
    logged_hosts: set[str] = set()
    failed: deque[tuple[Request, RefusedNavigation | None]] = deque(maxlen=_MAX_KEPT_NAVIGATIONS)
    # Kept on the context: each request refers to it, so a WeakKeyDictionary would never let a closed browser go.
    vars(context)[_FAILED_NAVIGATIONS_ATTR] = failed

    def on_request_failed(request: Request) -> None:
        by_client = request.url.startswith("http") and "ERR_BLOCKED_BY_CLIENT" in (request.failure or "")
        name = (urlsplit(request.url).hostname or "").rstrip(".") if by_client else ""
        # An ad blocker refuses requests with the same error.
        refused = by_client and _is_refused(f"[{name}]" if ":" in name else name, blocked, allowed)
        if request.is_navigation_request():
            failed.appendleft((request, RefusedNavigation(time.monotonic(), request.url) if refused else None))
        if refused and name not in logged_hosts and len(logged_hosts) < _MAX_LOGGED_HOSTS:
            logged_hosts.add(name)
            LOG.warning(
                "The browser refused a request that the address check doesn't allow. To allow it, add the host to ALLOWED_HOSTS",
                host=name,
                resource_type=request.resource_type,
            )

    context.on("requestfailed", on_request_failed)


def refused_navigation(opener: Page | Frame | None, since: float = 0) -> RefusedNavigation | None:
    """How these rules ended the last failed navigation of a page's main frame, or of a frame. None when it failed for
    another reason, or before ``since``, a value of ``time.monotonic()``."""
    frame = getattr(opener, "main_frame", opener)
    context = getattr(getattr(opener, "page", opener), "context", None)
    for request, refusal in getattr(context, "__dict__", {}).get(_FAILED_NAVIGATIONS_ATTR, ()):
        # The request that opens a tab has no frame before the tab is there, and Playwright raises.
        with contextlib.suppress(Exception):
            if request.frame == frame:
                return refusal if refusal is not None and refusal.at >= since else None
    return None


async def launch_persistent_context(
    chromium: BrowserType, *, allowed_hosts: Iterable[str] = (), **options: Any
) -> BrowserContext:
    """``chromium.launch_persistent_context``, with the rules active before the first page while the address check is
    on. ``allowed_hosts`` are let through in addition to ``ALLOWED_HOSTS``."""
    if not settings.ENABLE_URL_VALIDATION:
        return await chromium.launch_persistent_context(**options)
    blocked, allowed = _as_written(settings.BLOCKED_HOSTS), _as_written([*settings.ALLOWED_HOSTS, *allowed_hosts])
    directory = tempfile.TemporaryDirectory(prefix="skyvern-address-rules-", ignore_cleanup_errors=True)
    try:
        _write_extension(Path(directory.name), _rules(blocked, allowed))
        context = await chromium.launch_persistent_context(**_with_extension(options, directory.name))
    except BaseException:
        directory.cleanup()
        raise
    # An extension's files stay in place for as long as its browser runs.
    context.on("close", lambda _: directory.cleanup())
    try:
        await _wait_until_active(context)
    except BaseException:
        await context.close()
        raise
    _report_refused_requests(context, blocked, allowed)
    return context

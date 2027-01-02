"""What a tab whose address reads about:blank really shows, and how to free one that is stuck on a load."""

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable

import structlog
from playwright.async_api import Page

from skyvern.config import settings
from skyvern.webeye.scraper.scraper import page_is_dead_blank

LOG = structlog.get_logger()

_READ_SECONDS = 1
_POLL_SECONDS = 0.25
_STOP_SECONDS = 5

# Reuse the page probe's document nonce; it is diagnostic, not a security identity.
PAGE_PAINTED_JS = """() => {
    const documentId = window.__skyvern_doc_nonce ||= String(Math.random());
    const body = document.body;
    if (!body) return [documentId, false];
    if (body.innerText.trim()) return [documentId, true];
    for (const element of body.querySelectorAll('*')) {
        const rect = element.getBoundingClientRect();
        if (rect.width > 0 && rect.height > 0 &&
            (!element.checkVisibility || element.checkVisibility({opacityProperty: true, visibilityProperty: true})))
            return [documentId, true];
    }
    return [documentId, false];
}"""


async def tab_shows_nothing(page: Page) -> bool | None:
    """Whether the tab is dead blank and its document paints nothing, or None when it cannot be read. A page made by
    `set_content` or `document.write` keeps the address `about:blank`."""
    if not page_is_dead_blank(page):
        return False
    try:
        async with asyncio.timeout(_READ_SECONDS):
            _, painted = await page.evaluate(PAGE_PAINTED_JS)
    except Exception:
        return None if page_is_dead_blank(page) else False
    return not painted


def blank_tab_fact(shows_nothing: bool | None) -> str:
    if shows_nothing is None:
        return (
            "The tab your tool calls run on is at about:blank and does not answer, so what it shows could not be read."
        )
    return (
        "The tab your tool calls run on is at about:blank and shows nothing: no text and no visible element. No page is "
        "loaded in it, so it says nothing about what the site shows."
    )


async def stop_stalled_load(
    page: Page,
    *,
    downloading: Callable[[], bool],
    download_seconds: float,
    should_stop: Callable[[], Awaitable[bool]],
) -> str | None:
    """Frees a blank tab stuck on a load, because Chrome answers no read of it until the load ends, and returns what the
    model should know of that. A file still arriving is never stopped, only waited for, because that would cut it short."""
    load_seconds = settings.TASK_V3_NAVIGATE_READINESS_TIMEOUT_MS / 1000
    deadline = time.monotonic() + load_seconds
    arriving_since: float | None = None
    while await tab_shows_nothing(page) is None:
        if page.is_closed() or await should_stop():
            return None
        now = time.monotonic()
        if downloading():
            arriving_since = arriving_since or now
            if now - arriving_since >= download_seconds:
                return "A file is still downloading, and this tab does not answer."
            # A saved file frees its tab only once the browser has the body back.
            deadline = now + load_seconds
        elif now >= deadline:
            session = None
            with contextlib.suppress(Exception):
                async with asyncio.timeout(_STOP_SECONDS):
                    session = await page.context.new_cdp_session(page)
                    if not downloading():
                        await session.send("Page.stopLoading")
            if session is not None:
                with contextlib.suppress(Exception):
                    async with asyncio.timeout(_READ_SECONDS):
                        await session.detach()
            if downloading():
                continue
            freed = await tab_shows_nothing(page) is not None
            LOG.warning("task_v3 stopped a load that did not arrive", freed=freed)
            arrival = "A page was still loading in this tab and did not arrive in time"
            return f"{arrival}, so its load was stopped." if freed else f"{arrival}. The tab still does not answer."
        await asyncio.sleep(_POLL_SECONDS)
    return None

"""Enter one code the user typed on a credential card into the code field that card bound, and nothing else."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress

import structlog
from playwright.async_api import BrowserContext, ElementHandle, Page

from skyvern.cli.core.browser_ops import get_observe_document_id
from skyvern.forge.sdk.browser_action_policy import canonicalize_origin
from skyvern.forge.sdk.ember.credential_pause import OneTimeCodeChallenge, OneTimeCodeFailure, OneTimeCodeSubmitted
from skyvern.forge.sdk.ember.tools.scouting import _clean_element_fingerprint, _element_fingerprint_expression

LOG = structlog.get_logger()

ONE_TIME_CODE_ACTION_TIMEOUT_MS = 5000
ONE_TIME_CODE_SUBMIT_SETTLE_SECONDS = 10.0
# A form can give way to a "verifying" view and come back refused, so the code step has to stay gone this long.
ONE_TIME_CODE_LEFT_SECONDS = 2.0
ONE_TIME_CODE_POLL_SECONDS = 0.25

_FIELDS_JS = "[...document.querySelectorAll('input:not([type=hidden]), textarea')]"
# `defaultValue` is where a redrawn form carries a value, and what a page read reports.
_FIELD_TEXTS_JS = (
    f"() => {_FIELDS_JS}.map((el) => [el.value, el.defaultValue, el.checkVisibility({{ checkVisibilityCSS: true }})])"
)
# Through the prototype's setter, since a framework that tracks the element's value ignores a plain assignment.
_EMPTY_JS = (
    "((el) => { el.defaultValue = '';"
    " Object.getOwnPropertyDescriptor(Object.getPrototypeOf(el), 'value').set.call(el, '');"
    " el.dispatchEvent(new Event('input', { bubbles: true })); })"
)
_EMPTY_FIELDS_JS = f"(held) => {_FIELDS_JS}.filter((el, index) => held.includes(index)).forEach({_EMPTY_JS})"
_EMPTY_AND_SHOW_JS = f"(el, shown) => {{ {_EMPTY_JS}(el); el.style.webkitTextSecurity = shown; }}"

# A code field shows its text, so a recording or the live view of this browser would show the code.
_SHOW_AS_DOTS_JS = (
    "(el) => { const shown = el.style.webkitTextSecurity; el.style.webkitTextSecurity = 'disc'; return shown; }"
)


async def _page_for_document(context: BrowserContext, document_id: str) -> Page | None:
    for page in context.pages:
        if not page.is_closed() and await get_observe_document_id(page) == document_id:
            return page
    return None


async def _bound_field(page: Page, challenge: OneTimeCodeChallenge) -> ElementHandle | None:
    origin = canonicalize_origin(page.url)
    if origin is None or origin.canonical != challenge.origin:
        return None
    locator = page.locator(challenge.selector)
    if await locator.count() != 1:
        return None
    handle = await locator.first.element_handle(timeout=ONE_TIME_CODE_ACTION_TIMEOUT_MS)
    if handle is None:
        return None
    # The fingerprint is read off the selector's match, so it describes this handle only when they are one element.
    selector = json.dumps(challenge.selector)
    fingerprint = _element_fingerprint_expression(challenge.selector)
    raw = await handle.evaluate(f"(el) => (document.querySelector({selector}) === el ? {fingerprint} : null)")
    if _clean_element_fingerprint(raw) != challenge.fingerprint:
        return None
    if await get_observe_document_id(page) != challenge.document_id:
        return None
    return handle


async def _connected(handle: ElementHandle) -> bool:
    try:
        return await handle.evaluate("(el) => el.isConnected") is True
    except Exception:
        return False


async def _showing(handle: ElementHandle) -> bool:
    try:
        return await handle.is_visible()
    except Exception:
        return False


def _plain(text: str) -> str:
    """A page can add separators or change case as it shows a code."""
    return "".join(filter(str.isalnum, text)).casefold()


def one_time_code_spellings(code: str) -> set[str]:
    plain = "".join(filter(str.isalnum, code))
    return {code, plain, plain.upper(), plain.lower()}


async def _fields_holding(page: Page, code: str, *, hidden_too: bool) -> list[int]:
    """Compared here, not in the page: after a submit the page can be another site's, which must not get the code."""
    fields = await page.evaluate(_FIELD_TEXTS_JS)
    return [
        index
        for index, (*texts, showing) in enumerate(fields)
        if (showing or hidden_too) and _plain(code) in map(_plain, texts)
    ]


async def _clear(page: Page, handle: ElementHandle, code: str, shown: str) -> None:
    """Empty the filled element, and any field a refusing page drew again with the code in it."""
    with suppress(Exception):
        if await _connected(handle):
            await handle.evaluate(_EMPTY_AND_SHOW_JS, shown)
    with suppress(Exception):
        await page.evaluate(_EMPTY_FIELDS_JS, await _fields_holding(page, code, hidden_too=True))


async def _submit_control(page: Page, challenge: OneTimeCodeChallenge) -> ElementHandle | None:
    if not challenge.submit_selector:
        return None
    with suppress(Exception):
        submit = page.locator(challenge.submit_selector)
        if await submit.count() == 1:
            return await submit.first.element_handle(timeout=ONE_TIME_CODE_ACTION_TIMEOUT_MS)
    return None


async def _submit(page: Page, handle: ElementHandle, submit_control: ElementHandle | None) -> bool:
    # Waiting for the navigation would time out on a slow site after the submit had already gone out.
    try:
        if submit_control is not None:
            await submit_control.click(timeout=ONE_TIME_CODE_ACTION_TIMEOUT_MS, no_wait_after=True)
        else:
            await handle.focus()
            await page.keyboard.press("Enter")
        return True
    except Exception as exc:
        LOG.info("ember_one_time_code_submit_failed", error_type=type(exc).__name__)
        return False


async def _on_code_step(page: Page, handle: ElementHandle, challenge: OneTimeCodeChallenge, code: str) -> bool:
    # A form that is done can be hidden and stay in the page.
    if await _showing(handle):
        return True
    with suppress(Exception):
        await page.wait_for_load_state("domcontentloaded", timeout=ONE_TIME_CODE_ACTION_TIMEOUT_MS)
        return await page.locator(challenge.selector).first.is_visible() or bool(
            await _fields_holding(page, code, hidden_too=False)
        )
    return True


async def _code_step_left(page: Page, handle: ElementHandle, challenge: OneTimeCodeChallenge, code: str) -> bool:
    deadline = time.monotonic() + ONE_TIME_CODE_SUBMIT_SETTLE_SECONDS
    left_at: float | None = None
    while left_at is not None or time.monotonic() < deadline:
        if page.is_closed():
            # A sign-in popup closes itself once it is done; a browser that went away leaves no page.
            return bool(page.context.pages)
        if await _on_code_step(page, handle, challenge, code):
            left_at = None
        elif left_at is None:
            left_at = time.monotonic()
        elif time.monotonic() - left_at >= ONE_TIME_CODE_LEFT_SECONDS:
            return True
        await asyncio.sleep(ONE_TIME_CODE_POLL_SECONDS)
    return False


async def enter_one_time_code(
    context: BrowserContext,
    challenge: OneTimeCodeChallenge,
    code: str,
    claim_live: Callable[[], Awaitable[bool]],
) -> OneTimeCodeSubmitted | OneTimeCodeFailure:
    """Fill the bound field through a document-bound handle, so the code cannot land on a page that replaced it."""
    page = await _page_for_document(context, challenge.document_id)
    handle = await _bound_field(page, challenge) if page is not None else None
    if page is None or handle is None or not await claim_live():
        return "expired"
    shown = await handle.evaluate(_SHOW_AS_DOTS_JS)
    try:
        await handle.fill(code, timeout=ONE_TIME_CODE_ACTION_TIMEOUT_MS)
        submit_dispatched = False
        # Taken before the document check, so a click can only reach the checked document, never the next page.
        submit_control = await _submit_control(page, challenge)
        # A form that commits on the last character has already left; a submit now would act on the next page.
        if await get_observe_document_id(page) == challenge.document_id and await _connected(handle):
            held = _plain(await handle.evaluate("(el) => el.value")) == _plain(code)
            # Enter presses the form's first button, so it never stands in for a named control that is not there.
            if not held or (challenge.submit_selector and submit_control is None):
                return "not_submitted"
            if not await claim_live():
                return "expired"
            submit_dispatched = await _submit(page, handle, submit_control)
        if await _code_step_left(page, handle, challenge, code):
            return OneTimeCodeSubmitted(origin=challenge.origin, submit_dispatched=submit_dispatched)
        if page.is_closed():
            return "unknown"
        return "not_accepted" if submit_dispatched or not await _connected(handle) else "not_submitted"
    finally:
        # Every way out, an exception included, must not leave the code readable on the page.
        await _clear(page, handle, code, shown)

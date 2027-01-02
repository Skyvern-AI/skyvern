"""The one place Task V3 sends pointer and keyboard input to a page.

Each gesture runs the Playwright call each tool made before this module existed, argument for argument. A click,
double click, handle click or drag also records which document and element first received its press. The
TASK_V3_LOGIN_PACE treatment holds the first click, drag or Enter after a password fill until LOGIN_PACE_FLOOR_S after Task V3
started the block.
"""

from __future__ import annotations

import asyncio
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import Any, TypeAlias, TypeVar, cast

import structlog
from playwright.async_api import ElementHandle, FileChooser, FilePayload, Frame, Locator, Page

from skyvern.config import settings
from skyvern.exceptions import GestureNotSent
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.taskv3.press_landing import (
    LANDED_KINDS,
    TARGET_KINDS,
    ArmedPress,
    PressLanded,
    PressReading,
    armed_press_var,
    keep_pressed_words_var,
    press_error_var,
    press_reading,
    press_reading_var,
)
from skyvern.forge.taskv3.run_arms import LOGIN_PACE_FLAG, run_arm_enabled
from skyvern.webeye.action_deadline import cancellable_driver_call
from skyvern.webeye.browser_object_predicates import is_page_like
from skyvern.webeye.redacted_screen_mask import CHOSEN_WORDS_SCRIPT, MOST_CHOSEN_TEXT
from skyvern.webeye.typed_logins import before_typing

LOG = structlog.get_logger()

Realm: TypeAlias = Page | Frame
Target: TypeAlias = str | Locator | ElementHandle

LOGIN_PACE_FLOOR_S = 45.0
_CANCEL_POLL_S = 2.0


# Told of each press right before it is sent: its page or frame, and whether a key sends it. It is no coroutine, so
# that a press can never wait for it, and it must not raise.
BeforePress: TypeAlias = Callable[[Realm, bool], None]
before_press_var: ContextVar[BeforePress | None] = ContextVar("taskv3_before_press", default=None)


def _note_press(realm: Realm, *, by_key: bool = False) -> None:
    note = before_press_var.get()
    if note is not None:
        note(realm, by_key)


class LoginPaceRefused(GestureNotSent):
    """The task was canceled, or the page moved, during the wait, so the held gesture is not sent."""


@dataclass(frozen=True)
class SecretFillAnchor:
    top_url: str | None
    frame: Frame | None
    frame_url: str | None


@dataclass
class _LoginPace:
    origin: float
    should_cancel: Callable[[], Awaitable[bool]] | None = None
    anchor: SecretFillAnchor | None = None
    navigated: bool = False
    unsubscribe: Callable[[], None] | None = None
    done: bool = False
    canceled: bool = False


_login_pace: ContextVar[_LoginPace | None] = ContextVar("taskv3_login_pace", default=None)

T = TypeVar("T")

# Arming and reading share this budget, outside the press itself; an overrun reads `unread`.
_PRESS_READ_BUDGET_S = 3.0
_FRAME_CHAIN_MAX = 32
_LOCATOR_RESOLVE_MS = 200
_ELEMENT_NAME_MAX = 80


def _element_name(name: str) -> str:
    # Masked before the cut: the loop masks whole hidden values only, so a value the cut split would leak its prefix.
    ctx = skyvern_context.current()
    masked = ctx.hide_from_model(name) if ctx is not None else name
    return " ".join(masked.split())[:_ELEMENT_NAME_MAX]


# One capture listener per document keeps the first trusted press. A target document classifies it against the
# target at the moment it lands, since the press can re-render or remove the target.
_ARM_JS = r"""(arg) => {
  let target = arg.el || null;
  if (!target && arg.sel && !arg.outer) { try { target = document.querySelector(arg.sel); } catch (e) { target = null; } }
  window.__tv3_landing = {
    token: arg.token, target, sel: arg.sel || null, outer: !!arg.outer,
    down: null, click: null, hit: null, kind: null, tag: '', name: '', most: arg.most || 0, words: null,
  };
  const state = arg.outer || target ? 'armed' : 'unresolved';
  if (window.__tv3_press_hook) return state;
  window.__tv3_press_hook = 1;
  const wordsOf = @CHOSEN_WORDS@;
  const up = (n) => n.parentNode || n.host || null;
  const within = (outer, node) => {
    for (let n = node; n; n = up(n)) if (n === outer) return true;
    return false;
  };
  const kindOf = (rec, hit) => {
    if (rec.outer) return 'outer_document';
    let t = rec.target && rec.target.isConnected ? rec.target : null;
    if (!t && rec.sel) { try { t = document.querySelector(rec.sel); } catch (e) { t = null; } }
    if (!t) return null;
    rec.pressed = t;
    if (within(t, hit)) return 'target';
    for (let n = hit; n; n = up(n)) if (n.tagName === 'LABEL' && n.control === t) return 'target_label';
    return within(hit, t) ? 'target_container' : 'same_document_other';
  };
  const nameOf = (el) => {
    const attr = ['aria-label', 'title', 'alt'].map((a) => (el.getAttribute(a) || '').trim()).find(Boolean);
    return (attr || (el.innerText || el.textContent || '').trim().split('\n')[0]).trim();
  };
  const record = (key) => (event) => {
    const rec = window.__tv3_landing;
    if (!event.isTrusted || !rec || rec[key]) return;
    let hit = null;
    try { hit = event.composedPath()[0]; } catch (e) { hit = null; }
    if (!hit || hit.nodeType !== 1) return;
    rec[key] = hit;
    if (rec.hit) return;
    rec.hit = hit;
    rec.tag = String(hit.tagName || '').toLowerCase();
    try { rec.name = nameOf(hit); } catch (e) {}
    try { rec.kind = kindOf(rec, hit); } catch (e) {}
    // Before the page's own code can change them.
    try { if (rec.most) rec.words = wordsOf(rec.pressed, rec.most); } catch (e) {}
  };
  addEventListener('pointerdown', record('down'), true);
  addEventListener('mousedown', record('down'), true);
  addEventListener('click', record('click'), true);
  return state;
}""".replace("@CHOSEN_WORDS@", CHOSEN_WORDS_SCRIPT)
_READ_JS = r"""(token) => {
  const rec = window.__tv3_landing;
  if (!rec || rec.token !== token) return null;
  return rec.hit ? { kind: rec.kind, tag: rec.tag, name: rec.name } : { kind: 'none' };
}"""


def top_url(realm: Realm) -> str | None:
    try:
        return cast(Page, realm if is_page_like(realm) else cast(Frame, realm).page).url
    except Exception:
        return None


def start_login_pace(should_cancel: Callable[[], Awaitable[bool]] | None = None) -> None:
    """Start the block's clock at Task V3 start, after the block's navigation has landed (about 10 s after the block
    is created). Later pages of the same login run on the same clock."""
    on = run_arm_enabled(LOGIN_PACE_FLAG, settings.TASK_V3_LOGIN_PACE)
    _login_pace.set(_LoginPace(origin=time.monotonic(), should_cancel=should_cancel) if on else None)


def secret_fill_anchor(realm: Realm) -> SecretFillAnchor:
    """Read before the fill, so a fill that moves the page or the frame does not move the anchor."""
    frame = None if is_page_like(realm) else cast(Frame, realm)
    return SecretFillAnchor(top_url(realm), frame, frame.url if frame is not None else None)


def _unsubscribe(pace: _LoginPace) -> None:
    if pace.unsubscribe is not None:
        pace.unsubscribe()
        pace.unsubscribe = None


def note_secret_fill(realm: Realm, anchor: SecretFillAnchor) -> None:
    pace = _login_pace.get()
    if pace is None or pace.done:
        return
    _unsubscribe(pace)
    pace.anchor, pace.navigated = anchor, False
    try:
        page = cast(Page, realm if is_page_like(realm) else cast(Frame, realm).page)

        # A same-URL reload keeps both URLs, so only the event shows it; a same-URL history write also fires it.
        def _on_navigated(frame: Frame) -> None:
            if frame is anchor.frame or frame.parent_frame is None:
                pace.navigated = True

        page.on("framenavigated", _on_navigated)
        pace.unsubscribe = lambda: page.remove_listener("framenavigated", _on_navigated)
    except Exception:
        LOG.warning("Task V3 login pace could not watch for a reload", exc_info=True)


def _moved_by(pace: _LoginPace, anchor: SecretFillAnchor, realm: Realm) -> str | None:
    """Which check saw the password's document move, or None. An unreadable URL counts as moved."""
    url = top_url(realm)
    if url is None or url != anchor.top_url:
        return "top_url"
    if anchor.frame is not None:
        try:
            if anchor.frame.is_detached():
                return "frame_detached"
            if anchor.frame.url != anchor.frame_url:
                return "frame_url"
        except Exception:
            return "frame_unreadable"
    return "navigated_event" if pace.navigated else None


def _not_held(pace: _LoginPace, reason: str, moved_by: str | None = None) -> None:
    pace.done = True
    _unsubscribe(pace)
    LOG.info(
        "Task V3 login pace submit not held",
        reason=reason,
        nav_s=round(time.monotonic() - pace.origin, 1),
        **({"moved_by": moved_by} if moved_by else {}),
    )


async def _cancel_seen(pace: _LoginPace) -> bool:
    try:
        return pace.should_cancel is not None and await pace.should_cancel()
    except Exception:
        # A failed status read must not refuse a healthy submit; the loop's own poll still catches the cancel.
        return False


async def _hold_submit(realm: Realm) -> None:
    pace = _login_pace.get()
    if pace is not None and pace.canceled:
        # Sticky: a caller that swallows the refusal and sends another gesture must not get the credentials out.
        raise LoginPaceRefused("the task was canceled during the login wait; the gesture was not sent")
    if pace is None or pace.done or (anchor := pace.anchor) is None:
        return
    if moved_by := _moved_by(pace, anchor, realm):
        # The page left the password page before any click or Enter reached here: something else submitted.
        _not_held(pace, "page_moved_before_submit", moved_by)
        return
    waited = max(0.0, LOGIN_PACE_FLOOR_S - (time.monotonic() - pace.origin))
    deadline = time.monotonic() + waited
    try:
        # Sliced so a run canceled, or a page that moved, during the wait never gets the held gesture.
        while (left := deadline - time.monotonic()) > 0:
            await asyncio.sleep(min(left, _CANCEL_POLL_S))
            if await _cancel_seen(pace):
                pace.canceled = True
                _not_held(pace, "canceled_during_wait")
                raise LoginPaceRefused("the task was canceled during the login wait; the gesture was not sent")
            if moved_by := _moved_by(pace, anchor, realm):
                _not_held(pace, "page_moved_during_wait", moved_by)
                raise LoginPaceRefused(
                    "the page changed during the login wait, so the held click or key was not sent; "
                    "observe the page again"
                )
    except asyncio.CancelledError:
        # A caller's timeout (the captcha solver's checkbox click) must not use up the hold the submit needs.
        LOG.info("Task V3 login pace dwell interrupted", nav_s=round(time.monotonic() - pace.origin, 1))
        raise
    pace.done = True
    _unsubscribe(pace)
    LOG.info(
        "Task V3 login pace dwell",
        waited_s=round(waited, 1),
        nav_to_submit_s=round(time.monotonic() - pace.origin, 1),
    )


def end_login_pace() -> None:
    pace = _login_pace.get()
    if pace is not None and pace.anchor is not None and not pace.done:
        _not_held(pace, "no_click_or_enter_after_password")
    if pace is not None:
        _unsubscribe(pace)
    _login_pace.set(None)


async def _bounded(deadline: float, call: Callable[[], Awaitable[T]]) -> T:
    left = deadline - time.monotonic()
    if left <= 0:
        raise TimeoutError("press reading budget spent")
    return await asyncio.wait_for(cancellable_driver_call(call), left)


def _documents_from(start: Realm) -> tuple[Realm, ...]:
    docs: list[Realm] = [start]
    if is_page_like(start):
        return tuple(docs)
    try:
        parent = cast(Frame, start).parent_frame
        while parent is not None and len(docs) < _FRAME_CHAIN_MAX:
            docs.append(parent)
            parent = parent.parent_frame
    except Exception:
        LOG.debug("Task V3 press reading could not walk the frame chain", exc_info=True)
    return tuple(docs)


async def _arm(
    realm: Realm,
    *,
    selector: str | None = None,
    locator: Locator | None = None,
    handle: ElementHandle | None = None,
) -> ArmedPress:
    """Arm the press record in the target's document and every document that contains its frame. A failure here
    never blocks the press: the documents it could not arm read `unread`."""
    started = time.monotonic()
    deadline = started + _PRESS_READ_BUDGET_S
    token = secrets.token_hex(8)
    target = handle
    owned: ElementHandle | None = None
    start: Realm = realm
    try:
        if locator is not None:
            # Short: the press below is what waits for an element still to come.
            target = owned = await _bounded(deadline, partial(locator.element_handle, timeout=_LOCATOR_RESOLVE_MS))
        # A selector is pressed in the realm's own document; a handle or locator may belong to one of its frames.
        if target is not None and selector is None:
            start = await _bounded(deadline, target.owner_frame) or realm
    except asyncio.CancelledError:
        raise
    except Exception:
        LOG.debug("Task V3 press reading could not resolve the target before the press", exc_info=True)
    docs = _documents_from(start)

    async def arm_one(index: int, doc: Realm) -> bool:
        nonlocal owned
        arg = {"token": token, "el": target, "sel": selector} if index == 0 else {"token": token, "outer": True}
        if keep_pressed_words_var.get():
            arg["most"] = MOST_CHOSEN_TEXT
        try:
            state = await _bounded(deadline, partial(doc.evaluate, _ARM_JS, arg))
            # The page's querySelector misses a target behind a shadow root or a driver-only selector; the driver's
            # engine resolves those, at the cost of a handle and its round trips.
            if state == "unresolved" and selector is not None:
                owned = await _bounded(deadline, partial(realm.query_selector, selector))
                if owned is not None:
                    state = await _bounded(deadline, partial(doc.evaluate, _ARM_JS, {**arg, "el": owned}))
            return state in ("armed", "unresolved")
        except asyncio.CancelledError:
            raise
        except Exception:
            return False

    try:
        oks = await asyncio.gather(*(arm_one(index, doc) for index, doc in enumerate(docs)))
    finally:
        if owned is not None:
            try:
                await _bounded(deadline, owned.dispose)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
    return ArmedPress(token, tuple(zip(docs, oks)), _PRESS_READ_BUDGET_S - (time.monotonic() - started))


async def _read(armed: ArmedPress) -> PressReading:
    deadline = time.monotonic() + armed.budget_left_s

    async def read_one(doc: Realm, ok: bool) -> Any:
        if not ok:
            return None
        try:
            return await _bounded(deadline, partial(doc.evaluate, _READ_JS, armed.token))
        except asyncio.CancelledError:
            raise
        except Exception:
            return None

    gots = await asyncio.gather(*(read_one(doc, ok) for doc, ok in armed.docs))
    inner: PressReading | None = None
    unread = not armed.docs
    for index, got in enumerate(gots):
        kind = got.get("kind") if isinstance(got, dict) else None
        if kind == "none":
            continue
        if kind not in LANDED_KINDS or (index > 0) != (kind == "outer_document"):
            unread = True
            continue
        tag = str(got.get("tag") or "")
        name = _element_name(str(got.get("name") or ""))
        reading = PressReading(cast(PressLanded, kind), f'{tag} "{name}"' if name else tag)
        if index > 0:
            return reading
        inner = reading
    if inner is not None:
        return inner
    return PressReading("unread" if unread else "none")


async def read_press_landed() -> PressReading:
    """Read the last armed press of this call, once; later calls return the same reading."""
    armed = armed_press_var.get()
    if armed is None:
        return press_reading_var.get()
    armed_press_var.set(None)
    reading = await _read(armed)
    press_reading_var.set(reading)
    return reading


async def pressed_target(realm: Realm) -> tuple[ElementHandle, list[str]] | None:
    """What the last press of this call went to, also if the press took it off the page, and the words that it had then,
    before the page's own code ran. None if that is unclear."""
    if press_reading().landed not in TARGET_KINDS:
        return None
    deadline = time.monotonic() + 1
    try:
        call = partial(realm.evaluate_handle, "() => (window.__tv3_landing || {}).pressed")
        element = (await _bounded(deadline, call)).as_element()
        words = await _bounded(deadline, partial(realm.evaluate, "() => (window.__tv3_landing || {}).words"))
    except Exception:
        return None
    return (element, [*map(str, words)]) if element and isinstance(words, list) else None


async def _pressed(armed: ArmedPress, send: Callable[[], Awaitable[None]], *, read_now: bool) -> None:
    try:
        await send()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        armed_press_var.set(armed)
        press_error_var.set(exc)
        if read_now:
            await read_press_landed()
        raise
    armed_press_var.set(armed)
    press_error_var.set(None)
    if read_now:
        await read_press_landed()


def _opts(**options: Any) -> dict[str, Any]:
    # Only what the caller passed, so each call carries exactly the keywords the tool always sent.
    return {key: value for key, value in options.items() if value is not None}


async def click(
    realm: Realm,
    target: str | Locator,
    *,
    timeout: float | None = None,
    force: bool | None = None,
    position: dict[str, float] | None = None,
    read_landing: bool = True,
) -> None:
    """``read_landing`` False leaves the reading for the caller's ``read_press_landed``, once it has sampled what
    the press changed."""
    options = _opts(timeout=timeout, force=force, position=position)
    await _hold_submit(realm)
    _note_press(realm)
    if isinstance(target, str):
        armed = await _arm(realm, selector=target)
        await _pressed(armed, partial(realm.click, target, **options), read_now=read_landing)
    else:
        armed = await _arm(realm, locator=target)
        await _pressed(armed, partial(target.click, **options), read_now=read_landing)


async def dblclick(realm: Realm, target: str | Locator, *, timeout: float | None = None) -> None:
    await _hold_submit(realm)
    _note_press(realm)
    if isinstance(target, str):
        armed = await _arm(realm, selector=target)
        await _pressed(armed, partial(realm.dblclick, target, **_opts(timeout=timeout)), read_now=True)
    else:
        armed = await _arm(realm, locator=target)
        await _pressed(armed, partial(target.dblclick, **_opts(timeout=timeout)), read_now=True)


async def click_handle(
    realm: Realm,
    handle: ElementHandle,
    *,
    timeout: float | None = None,
    force: bool | None = None,
    position: dict[str, float] | None = None,
    read_landing: bool = True,
) -> None:
    await _hold_submit(realm)
    _note_press(realm)
    armed = await _arm(realm, handle=handle)
    await _pressed(
        armed, partial(handle.click, **_opts(timeout=timeout, force=force, position=position)), read_now=read_landing
    )


async def hover(realm: Realm, selector: str, *, timeout: float | None = None) -> None:
    await realm.hover(selector, **_opts(timeout=timeout))


async def drag(realm: Realm, source: str, target: str, *, timeout: float | None = None) -> None:
    await _hold_submit(realm)
    armed = await _arm(realm, selector=source)
    await _pressed(armed, partial(realm.drag_and_drop, source, target, **_opts(timeout=timeout)), read_now=True)


async def js_click(realm: Realm, root_query_js: str, arg: Any) -> Any:
    """Click a hidden native control from inside the page. No pointer events, as in v1."""
    await _hold_submit(realm)
    return await realm.evaluate(
        "(arg) => { const _q = "
        + root_query_js
        + "; const el = _q.find(arg.sel) || arg.el;"
        + " if (!el || !el.isConnected) return false; el.click(); return true; }",
        arg,
    )


async def focus(realm: Realm, target: str | Locator, *, timeout: float | None = None) -> None:
    if isinstance(target, str):
        await realm.focus(target, **_opts(timeout=timeout))
    else:
        await target.focus(**_opts(timeout=timeout))


async def fill(realm: Realm, target: Target, value: str, *, timeout: float | None = None) -> None:
    await before_typing(realm, target, value)
    if isinstance(target, str):
        await realm.fill(target, value, **_opts(timeout=timeout))
    else:
        await target.fill(value, **_opts(timeout=timeout))


async def clear(realm: Realm, selector: str, *, timeout: float | None = None) -> None:
    await realm.fill(selector, "", **_opts(timeout=timeout))


async def type_keys(
    realm: Realm,
    target: str | Locator | None,
    text: str,
    *,
    delay: float | None = None,
    timeout: float | None = None,
) -> None:
    """Key events for ``text``. ``target`` None types into whatever holds focus, with no focus of its own;
    ``realm`` is then the page."""
    options = _opts(delay=delay, timeout=timeout)
    await before_typing(realm, target, text)
    if target is None:
        await cast(Page, realm).keyboard.type(text, **options)
    elif isinstance(target, str):
        await realm.type(target, text, **options)
    else:
        await target.press_sequentially(text, **options)


async def press(
    realm: Realm,
    target: str | Locator | ElementHandle | None,
    key: str,
    *,
    timeout: float | None = None,
    before_key: Callable[[], Awaitable[None]] | None = None,
) -> None:
    """A key press, raw as v1's keypress is; ``target`` None presses on ``realm``, the page's, keyboard. ``before_key``
    runs after the login wait and can raise to keep the key from being sent."""
    options = _opts(timeout=timeout)
    if key.endswith("Enter"):
        await _hold_submit(realm)
    if before_key is not None:
        await before_key()
    if key.endswith("Enter"):
        _note_press(realm, by_key=True)
    if target is None:
        await cast(Page, realm).keyboard.press(key, **options)
    elif isinstance(target, str):
        await realm.press(target, key, **options)
    else:
        await target.press(key, **options)


async def select_option(
    realm: Realm,
    selector: str,
    *,
    label: str | list[str] | None = None,
    value: str | list[str] | None = None,
    index: list[int] | None = None,
    timeout: float | None = None,
    force: bool | None = None,
) -> list[str]:
    """The values of the options that the driver picked, in the list's order, read after the page's own handlers ran."""
    if index is not None:
        return await realm.select_option(selector, index=index, **_opts(timeout=timeout, force=force))
    if label is not None:
        return await realm.select_option(selector, label=label, **_opts(timeout=timeout, force=force))
    return await realm.select_option(selector, value=value, **_opts(timeout=timeout, force=force))


async def set_files(chooser: FileChooser, files: str | Sequence[str] | list[FilePayload]) -> None:
    await chooser.set_files(files)


async def cancel_picker(chooser: FileChooser) -> None:
    """Send the event a person's Cancel would, which the browser leaves out for a picker a listener intercepted."""
    await chooser.element.dispatch_event("cancel")


async def set_input_files(target: Locator | ElementHandle, files: str | Sequence[str] | list[FilePayload]) -> None:
    await target.set_input_files(files)


async def wheel(page: Page, delta_x: float, delta_y: float) -> None:
    await page.mouse.wheel(delta_x, delta_y)

"""Captcha-solving tool for the native Task V3 engine.

The tool-loop is main-frame only: a captcha rendered in a cross-origin iframe (Cloudflare Turnstile,
reCAPTCHA) is not enumerated by ``observe``, so the model cannot perceive the gate and re-clicks a dead
submit. This tool gives the loop an explicit ``solve_captcha`` action that drives the shared solver
ladder (which detects the challenge via DOM/iframe markers and operates it), then returns an honest
tri-state so the model stops blind-hammering. Solving routes through the ``AGENT_FUNCTION`` seam, so
this module stays OSS-clean.

An image-text captcha (distorted characters in an image beside a text box) has no widget for the ladder to
find. For that one the model names the image with ``image_selector``; the tool screenshots only that element,
reads it through the OCR seam, and hands the characters back for the model to type -- the model still picks
the image and the field.

Solved and "no challenge detected" are both ``ok`` -- absent is not an error and must not force a
retry -- so every ``ok`` branch here names an ``ok_class``. That is what keeps the tri-state legible
on the tool-call record; ``tool_status`` alone cannot tell a working detector from a blind one.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import re
import time
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from typing import Any
from urllib.parse import urlsplit

import structlog
from playwright.async_api import Error as PlaywrightError

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.antibot_evidence import prompt_evidence_str
from skyvern.forge.sdk.schemas.tasks import Task
from skyvern.forge.taskv3 import input_dispatch
from skyvern.forge.taskv3.loop import (
    PASSIVE_OBSERVATION_DATA_KEY,
    REF_SELECTOR_RE,
    TELL_PAGE_TOOL_NAME,
    ToolRefusal,
    ToolResult,
    ToolSpec,
    current_tool_call_seq,
)
from skyvern.forge.taskv3.run_arms import (
    CAPTCHA_LIMITS_OFF_FLAG,
    GPT6_MIGRATION_FLAG,
    INVISIBLE_CAPTCHA_ABSENT_FLAG,
    run_arm_enabled,
)
from skyvern.forge.taskv3.tools import PageProvider, _invalid_selector_result, _normalize_selector
from skyvern.webeye.utils.captcha_solver import (
    _HCAPTCHA_MARKER_SELECTOR,
    CAPTCHA_IMAGE_TAGS,
    MAX_IMAGE_CAPTCHA_READS,
    ChallengeStatus,
    _recaptcha_token_populated,
    resolve_captcha_image,
    solve_challenge,
)
from skyvern.webeye.utils.challenge_signature import (
    CHALLENGE_VENDOR_FRAME_URL,
    is_passive_recaptcha_badge,
    turnstiles_sentence,
)
from skyvern.webeye.utils.challenge_solve_record import ChallengeSolveRecord

LOG = structlog.get_logger()

_EnterRecording = Callable[[AbstractContextManager[ChallengeSolveRecord]], ChallengeSolveRecord]

# The ladder clamps its bounded arms to _LADDER_BUDGET_SECONDS (110s), but its DOM-checkbox arm relies on
# Playwright's own click timeouts rather than that budget; this ceiling is the hard stop above both, well
# under the run deadline, so a wedged solver cannot outlive the tool. NB: should_cancel is checked by the
# loop BETWEEN tool calls, not inside a handler, so a solve in flight blocks cancellation for up to this
# ceiling (accepted; v1's cascade blocks up to 600s).
_SOLVE_CAPTCHA_CEILING_SECONDS = 120

# Bounds failed solves in a row per task, and separately failed image reads in a row; a success resets its count.
# Counted on every arm, but the CAPTCHA_LIMITS_OFF_FLAG treatment arm refuses nothing.
_MAX_SOLVE_ATTEMPTS = 3
# An extension check with nothing on screen to act on is no failed solve, so a detector that misses a real widget could
# loop; past this many per task each one counts as a failed solve, with the same text to the model.
_MAX_NO_TARGET_REPORTS = 2
# No page observation follows these failures, unlike an unsolved challenge.
_FAILED_SOLVE_SKIP = "queued behind a captcha call that failed; the page has not been read again since"

_PAGE_UNAVAILABLE = "browser page unavailable; cannot attempt a captcha solve right now"

# observe gives no ref to an image. Discovery and selector ambiguity return bounded lists of addresses
# so the model can select the captcha itself.
_MAX_LISTED_IMAGES = 12
_VISIBLE_IMAGE_LIST_TIMEOUT_SECONDS = 1.0
# A conservative static asset cue: no arbitrary directories, escaped characters, or ID-shaped filenames.
_STATIC_IMAGE_PATH = re.compile(r"/?(?:static/)?[a-z]{1,12}(?:-[a-z]{1,8})?\.(?:png|jpe?g|gif|webp|svg|avif|ico)")
_IMAGE_DATA_TYPE = re.compile(r"data:image/(?:png|jpeg|gif|webp|svg\+xml|avif|x-icon)")
# A listed image is addressed by a token for the element handle the listing captured, not by its position: images
# added or removed between the listing and the read must not shift the address onto a different image.
_LISTED_IMAGE_RE = re.compile(r"^\s*image=(\d+)\s*$")
_DESCRIBE_ELEMENT_JS = """el => {
  const r = el.getBoundingClientRect();
  return {tag: el.tagName.toLowerCase(), src: el.getAttribute('src') || '', alt: el.getAttribute('alt') || '',
          w: Math.round(r.width), h: Math.round(r.height), left: Math.round(r.left), top: Math.round(r.top)};
}"""
_GUIDANCE = (
    "\n- If you click submit and the page does not advance (the same form is still shown), or you see a "
    "'verify you are human' / captcha challenge, call `solve_captcha` once BEFORE retrying submit, then "
    "re-observe. A captcha can sit in an iframe you cannot see directly. Do not repeatedly re-click a "
    "submit that is not advancing."
)

_IMAGE_GUIDANCE = (
    "\n- If the captcha is an image of distorted characters with a text box to type them into, read it with "
    "the solver before trying yourself: call `solve_captcha` with `image_selector` set to `img` to list the "
    "page's images, each with an `image=N` address, call it again with the captcha image's `image=N`, and type "
    "the characters it returns into that box."
)

_DESCRIPTION = (
    "Detect and solve a captcha / anti-bot challenge (Cloudflare Turnstile, reCAPTCHA, or hCaptcha) "
    "blocking the page, including one rendered inside an iframe you cannot otherwise interact with. Call "
    "this when a submit does not advance or a 'verify you are human' challenge is present, then "
    "re-observe. Returns whether a captcha was solved, was absent, or could not be solved."
)

_ABSENT = (
    "no captcha challenge was detected in the page or its visible frames; nothing was solved. "
    "Re-observe before calling solve_captcha again."
)

# Google documents a reCAPTCHA response as valid for two minutes and for a single verification.
_TOKEN_WRITTEN_UNCONFIRMED = (
    "a reCAPTCHA token was written into the page, but the page was not rechecked afterwards: whether the site "
    "accepted it is unconfirmed, and the challenge may still be showing. Re-observe the page."
)
_PAGE_NOT_TOLD = (
    " This page also gave Google a function of its own to call once the reCAPTCHA is solved. It has not been called, "
    "so the page may still treat the captcha as open. Calling it can send the page's form. To call it, use "
    f"{TELL_PAGE_TOOL_NAME} with widget="
)
_RECAPTCHA_RESPONSE_LIFETIME = (
    " The page's reCAPTCHA response field holds a value. Google documents responses as expiring 2 minutes "
    "after issuance and usable for one server-side verification. This observation does not establish issuance time, "
    "freshness, consumption, or site acceptance."
)
_RECAPTCHA_RESPONSE_PROBE_TIMEOUT_SECONDS = 1.0
_TELL_PAGE_TIMEOUT_SECONDS = 5.0
# So a form the function sends at once is listed in this call's result.
_TELL_PAGE_SETTLE_SECONDS = 0.5
# A frame below the fold is still shown; one parked left of or above the page is not.
_FRAME_SHOWN_JS = """(frame) => {
  const box = frame.getBoundingClientRect();
  let [right, bottom] = [box.right, box.bottom];
  for (let parent = frame.parentElement; parent; parent = parent.parentElement) {
    right += parent.scrollLeft;
    bottom += parent.scrollTop;
  }
  return frame.checkVisibility({visibilityProperty: true, opacityProperty: true}) &&
    frame.clientWidth > 0 && frame.clientHeight > 0 && right > 0 && bottom > 0;
}"""
# Lists a document's shown reCAPTCHAs, and which of them hold a token we wrote while the function their page passed to
# `grecaptcha.render` waits; Google keeps that function only in its private client registry. With `target`, looks at that
# widget alone and also calls its function with the token.
_PAGE_FUNCTION_JS = """(target) => {
  const named = (path) => path.split('.').reduce((value, key) => value?.[key], window);
  const children = (value) =>
    value && typeof value === 'object' && !(value instanceof Node) ? Object.values(value) : [];
  const shown = SHOWN;
  const covered = (frame) => {
    const box = frame.getBoundingClientRect();
    return ![frame, null].includes(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
  };
  const anchors = 'iframe[name^="a-"][src*="/recaptcha/"]';
  const firstText = (box, selector, read) => [...box.querySelectorAll(selector)]
    .filter((element) => element.checkVisibility({visibilityProperty: true}))
    .map((element) => (read(element) || '').trim()).find(Boolean) || '';
  // What tells the widget's form from the others. Looks no further than that form, nor in a part of the page that holds
  // another form or widget, so nothing of theirs is named.
  const landmarks = (anchor) => {
    const near = {field: '', button: ''};
    for (let box = anchor.parentElement; box; box = box.parentElement) {
      if (box.querySelector('form') || box.querySelectorAll(anchors).length > 1) break;
      near.field ||= firstText(box, 'input:not([type=submit], [type=button], [type=image]), select, textarea',
        (element) => element.labels?.[0]?.innerText || element.ariaLabel || element.placeholder || element.name);
      near.button ||= firstText(box, 'button, input[type=submit], input[type=button], input[type=image], [role=button]',
        (element) => element.innerText || element.value || element.ariaLabel || element.alt);
    }
    return near;
  };
  const waitingFunction = (anchor, name, field) => {
    // Google's own solve sets only the value and calls the function itself; writing a token sets the default text too.
    if (!field?.value || field.value !== field.defaultValue) return null;
    // Writing the token called the function that such an element names in data-callback.
    const declared = anchor.closest('.g-recaptcha[data-sitekey], [data-sitekey][class*="recaptcha" i]');
    if (declared?.dataset.callback) return null;
    const key = new URL(anchor.src).searchParams.get('k');
    const client = children(window.___grecaptcha_cfg?.clients).find((entry) => children(entry).includes(name));
    const options = children(client).flatMap(children).find((value) => value?.sitekey === key);
    const registered = typeof options?.callback === 'string' ? named(options.callback) : options?.callback;
    return typeof registered === 'function' ? {field, registered} : null;
  };
  const widgets = [];
  for (const anchor of document.querySelectorAll(anchors)) {
    const name = anchor.name.slice(2);
    // The name goes to the model, and only Google's own kind of name is passed on.
    if (target ? name !== target : !/^\\w{1,40}$/.test(name)) continue;
    const size = new URL(anchor.src).searchParams.get('size');
    const challenge = document.getElementsByName(`c-${name}`)[0];
    // An idle invisible widget is not one the model answered.
    const frame = challenge && shown(challenge) ? challenge
      : ['normal', 'compact'].includes(size) && shown(anchor) ? anchor : null;
    if (!frame) continue;
    const field = anchor.parentElement?.parentElement?.querySelector('textarea[name^="g-recaptcha"]');
    const waiting = waitingFunction(anchor, name, field);
    widgets.push({name, covered: covered(frame), near: landmarks(anchor), token: Boolean(field?.value), waiting});
  }
  if (target && widgets[0]?.waiting) {
    const {field, registered} = widgets[0].waiting;
    const token = field.value;
    // The field then looks as after Google's own solve, so a second call does not send the form again.
    field.defaultValue = '';
    // After this script returns, so a function that leaves the page or throws does not fail the call.
    setTimeout(() => registered(token), 0);
  }
  return widgets.map(({waiting, ...widget}) => ({...widget, waits: Boolean(waiting)}));
}""".replace("SHOWN", _FRAME_SHOWN_JS)
# GPT-6 migration arm only.
_UNSOLVED_SUBMIT_HINT = (
    " If no submit on this page has been blocked by a challenge yet, an invisible or idle captcha frame often passes "
    "on its own: continue the task, and submit only if the goal asks for it; if a submit is then blocked by a visible "
    "challenge, solve again."
)


def _measured_vendor_frame_on_page(page: Any) -> bool:
    """Read after the solve, like the solver's frame reading, which leaves passive reCAPTCHA badges out."""
    try:
        return any(
            frame.parent_frame is not None
            and CHALLENGE_VENDOR_FRAME_URL.search(frame.url or "")
            and not is_passive_recaptcha_badge(frame.url)
            for frame in page.frames
        )
    except Exception:
        return False


async def _recaptcha_response_present(page: Any) -> bool | None:
    """Whether the page's reCAPTCHA response field holds a value; None when it cannot be read, or on an hCaptcha
    page, which fills the same field for compatibility under its own token rules."""
    try:
        async with asyncio.timeout(_RECAPTCHA_RESPONSE_PROBE_TIMEOUT_SECONDS):
            if await page.locator(_HCAPTCHA_MARKER_SELECTOR).count():
                return None
            return await _recaptcha_token_populated(page)
    except Exception:
        return None


async def _frame_shown(frame: Any) -> bool:
    """Whether the iframes around this document are shown, which the document itself cannot tell."""
    while frame.parent_frame is not None:
        if not await (await frame.frame_element()).evaluate(_FRAME_SHOWN_JS):
            return False
        frame = frame.parent_frame
    return True


async def _page_function(page: Any, target: str | None = None) -> list[dict[str, Any]] | None:
    """The shown reCAPTCHAs of the page and its frames when one waits for a function of the page's own to be called with
    the written token, else []; `target` names the widget to call it for. None when that could not be read, and with
    `target` it may have run."""
    widgets: list[dict[str, Any]] = []
    unread = False
    try:
        async with asyncio.timeout(_TELL_PAGE_TIMEOUT_SECONDS):
            for frame in page.frames:
                try:
                    if await _frame_shown(frame):
                        widgets += await frame.evaluate(_PAGE_FUNCTION_JS, target)
                except PlaywrightError:
                    unread = True
                if target and any(widget["waits"] for widget in widgets):
                    break
    except Exception:
        LOG.info("taskv3 captcha page function could not be read", called=bool(target), exc_info=True)
        unread = True
    if any(widget["waits"] for widget in widgets):
        return widgets
    return None if unread else []


def _page_not_told(widgets: list[dict[str, Any]]) -> str:
    if len(widgets) == 1:
        return f"{_PAGE_NOT_TOLD}{widgets[0]['name']}."
    # Without a landmark the model cannot tell which form a reCAPTCHA belongs to, and calls the function of another one.
    states = ""
    for number, widget in enumerate(widgets, 1):
        near = " and ".join(
            f"the {kind} {json.dumps(' '.join(text.split())[:40], ensure_ascii=False)}"
            for kind, text in widget["near"].items()
            if text
        )
        states += (
            f" reCAPTCHA {number}"
            + (f", by {near}," if near else "")
            + (" is covered by something now and" if widget["covered"] else "")
            + (
                " has a function of its own, which has not been called, so its form may still treat the captcha as open "
                f"(widget={widget['name']})."
                if widget["waits"]
                else f" holds {'the' if widget['token'] else 'no'} token and has no function of its own waiting."
            )
        )
    return (
        f" The page shows {len(widgets)} reCAPTCHAs.{states} Calling such a function can send its form. To call one, "
        f"use {TELL_PAGE_TOOL_NAME} with its widget."
    )


async def _describe_element(locator: Any, *, visible_listing: bool = False) -> str:
    info = await locator.evaluate(_DESCRIBE_ELEMENT_JS)
    description = f"<{info['tag']}> {info['w']}x{info['h']}px"
    alt = str(info["alt"])[:40]
    if alt or not visible_listing:
        description += f" alt={json.dumps(alt, ensure_ascii=False)}"
    src = str(info["src"])
    cue = ""
    if src.startswith("data:"):
        # Report only the allowlisted image media type, never its parameters or body.
        media_type = re.split("[;,]", src, maxsplit=1)[0]
        if _IMAGE_DATA_TYPE.fullmatch(media_type):
            cue = media_type
    elif src:
        with contextlib.suppress(ValueError):
            url = urlsplit(src)
            if url.scheme in {"", "http", "https"} and url.username is None and _STATIC_IMAGE_PATH.fullmatch(url.path):
                cue = url.path
    if cue:
        description += f' src="{cue}"'
    elif src:
        description += f" [source withheld; viewport ({info['left']}, {info['top']}) CSS px]"
    return description


async def _release_image_handles(handles: Iterable[Any]) -> None:
    for handle in handles:
        with contextlib.suppress(Exception):
            await handle.dispose()


def build_captcha_tools(
    task: Task,
    page_provider: PageProvider,
    *,
    organization_id: str | None,
) -> tuple[list[ToolSpec], str]:
    """Return (tools, system-prompt guidance) for captcha handling. Always offered: a captcha can appear
    mid-run on any page, so there is no build-time source to gate on (unlike verification codes)."""
    failed_attempts = 0
    no_target_reports = 0
    # Seconds of each call that ended with a full-page check still there; waiting alone spends no cap.
    check_waits: list[float] = []
    # Image reads keep their own failure streak: nothing that stops an image read (a switched-off or down solver, a
    # timeout, an unreadable image) may spend the widget ladder's cap, and widget failures must not block image reads.
    image_failures = 0
    image_reads = 0
    # token -> (page it was listed on, element handle); a read from another page or tab must not use it.
    listed_images: dict[int, tuple[Any, Any]] = {}
    next_image_token = 1
    # Without a solver the argument is not offered at all, so the tool and prompt are exactly the widget-only ones.
    reads_images = app.AGENT_FUNCTION.supports_image_captcha_ocr()

    def _refuses(limit: str, count: int, cap: int) -> bool:
        if count < cap:
            return False
        refused = not run_arm_enabled(CAPTCHA_LIMITS_OFF_FLAG, settings.TASK_V3_CAPTCHA_LIMITS_OFF)
        LOG.info(
            "taskv3 captcha call past limit",
            captcha_limit=limit,
            count=count,
            refused=refused,
            tool_call_seq=current_tool_call_seq(),
        )
        return refused

    def _too_many(selector: str, count: int) -> ToolResult:
        return ToolResult.error(
            f"image_selector {selector!r} matches {count} elements, too many to list; call again with a narrower "
            "selector, e.g. `form img`.",
            error_class="ambiguous_selector",
        )

    async def _publish_image_listing(
        page: Any, acquired: list[Any], candidates: list[tuple[Any, str]], *, incomplete: bool
    ) -> list[str]:
        nonlocal next_image_token
        selected = {id(handle) for handle, _ in candidates}
        releasing = [handle for handle in acquired if id(handle) not in selected]
        try:
            await _release_image_handles(releasing)
            if incomplete and not candidates:
                return []
            # Once retirement starts, none of the old tokens can safely be addressed.
            releasing = [handle for _, handle in listed_images.values()]
            listed_images.clear()
            await _release_image_handles(releasing)
        except BaseException:
            await _release_image_handles([*releasing, *(handle for handle, _ in candidates)])
            raise

        rows = []
        for handle, description in candidates:
            listed_images[next_image_token] = (page, handle)
            rows.append(f"- image={next_image_token}: {description}")
            next_image_token += 1
        return rows

    async def _visible_image_listing(page: Any) -> tuple[str, bool]:
        pending: list[Any] = []
        candidates: list[tuple[Any, str]] = []
        visible_counts: dict[str, int] = {}
        listed_counts: dict[str, int] = {}
        incomplete = False
        try:
            async with asyncio.timeout(_VISIBLE_IMAGE_LIST_TIMEOUT_SECONDS):
                visible = {tag: page.locator(f"{tag}:visible") for tag in CAPTCHA_IMAGE_TAGS}
                for tag, locator in visible.items():
                    visible_counts[tag] = await locator.count()
                remaining = _MAX_LISTED_IMAGES
                types_left = sum(count > 0 for count in visible_counts.values())
                for tag, locator in visible.items():
                    count = visible_counts[tag]
                    if not count:
                        continue
                    types_left -= 1
                    limit = min(count, remaining - types_left)
                    listed_counts[tag] = 0
                    for index in range(limit):
                        matches = await locator.nth(index).element_handles()
                        if not matches:
                            continue
                        pending.extend(matches)
                        handle = matches[0]
                        box = await handle.bounding_box()
                        if box is not None and await handle.is_visible():
                            candidates.append((handle, await _describe_element(handle, visible_listing=True)))
                            listed_counts[tag] += 1
                    remaining -= listed_counts[tag]

        except Exception:
            incomplete = True
        except BaseException:
            await _release_image_handles(pending)
            raise

        notes = [f"<{tag}> visible snapshot: {count}." for tag, count in visible_counts.items()]
        notes.extend(
            f"<{tag}>: listed {found} of {visible_counts[tag]} observed visible."
            for tag, found in listed_counts.items()
            if found < visible_counts[tag]
        )
        rows = await _publish_image_listing(page, pending, candidates, incomplete=incomplete)
        if rows:
            heading = "Visible candidate discovery was incomplete. " if incomplete else ""
            heading += "Visible image candidates (pass the target's image=N to read it):\n"
            return heading + "\n".join(rows + notes), incomplete
        if incomplete:
            return (
                "\n".join(
                    [
                        "Visible candidate discovery was incomplete and found no usable candidates; re-observe the page.",
                        *notes,
                    ]
                ),
                True,
            )
        return "\n".join(["No visible image candidates were listed.", *notes]), False

    async def _hidden_image_result(page: Any) -> ToolResult:
        summary, _ = await _visible_image_listing(page)
        return ToolResult.error(
            "The selected image is not visible. " + summary,
            error_class="image_not_visible",
        )

    async def _read_image_text(page: Any, selector: str, recording: _EnterRecording) -> ToolResult:
        if listed := _LISTED_IMAGE_RE.match(selector):
            entry = listed_images.get(int(listed.group(1)))
            if entry is None:
                return ToolResult.error(
                    f"{selector!r} is not in the latest image listing; list the images again.",
                    error_class="ref_not_in_latest",
                )
            listed_page, handle = entry
            if listed_page is not page:
                return ToolResult.error(
                    f"{selector!r} was listed on a different page or tab; list the images on this one.",
                    error_class="stale_ref",
                )
            try:
                connected = bool(await handle.evaluate("el => el.isConnected"))
            except Exception:
                connected = False
            if not connected:
                return ToolResult.error(
                    f"{selector!r} is no longer on the page (it may have been refreshed); list the images again.",
                    error_class="stale_ref",
                )
            tag = str(await handle.evaluate("el => el.tagName.toLowerCase()"))
            if tag not in CAPTCHA_IMAGE_TAGS:
                return ToolResult.error(
                    f"{selector!r} is a <{tag}>, not an image; pick the captcha image from the listing.",
                    error_class="other",
                )
            return await _read_target(page, handle, recording, listed=True)
        if REF_SELECTOR_RE.match(selector):
            return ToolResult.error(
                "image_selector takes a CSS selector or a listed image=N; an observe ref names a control, not an "
                "image. Pass image_selector='img' to list the page's images.",
                error_class="invalid_selector",
            )
        selector = _normalize_selector(selector)
        locator = page.locator(selector)
        try:
            count = await locator.count()
        except Exception as exc:
            if invalid := _invalid_selector_result(selector, exc):
                return invalid
            raise
        # Bare img is the advertised discovery request. Read directly when the page has only one
        # matching img, it is visible, and no other visible image type competes with it.
        if selector == "img":
            singleton_visible = await locator.first.is_visible() if count == 1 else None
            other_visible = await page.locator("svg:visible, canvas:visible").count() if singleton_visible else None
            if not singleton_visible or other_visible:
                summary, incomplete = await _visible_image_listing(page)
                facts = f"img selector matched {count} element{'s' if count != 1 else ''}."
                if singleton_visible is not None:
                    facts += f" The sole match was {'visible' if singleton_visible else 'not visible'} when checked."
                if other_visible is not None:
                    facts += (
                        f" The competing SVG/canvas selector matched {other_visible} visible elements when checked."
                    )
                return ToolResult.ok(
                    facts + "\n" + summary,
                    ok_class="image_discovery_incomplete" if incomplete else "image_candidates_listed",
                )
        if count == 0:
            return ToolResult.error(f"no element for image_selector {selector!r}", error_class="stale_selector")
        # Refused before any handle exists, so a gallery or infinite-scroll page costs one count, not a handle each.
        if count > _MAX_LISTED_IMAGES:
            return _too_many(selector, count)
        if count > 1:
            # One snapshot of every match: re-resolving the locator per index could skip or repeat an image that was
            # inserted or removed mid-listing.
            matched = await locator.element_handles()
            if len(matched) > _MAX_LISTED_IMAGES:
                await _publish_image_listing(page, matched, [], incomplete=True)
                return _too_many(selector, len(matched))
            candidates = []
            incomplete = False
            try:
                for handle in matched:
                    candidates.append((handle, await _describe_element(handle)))
            except Exception:
                incomplete = True
            except BaseException:
                await _release_image_handles(matched)
                raise
            rows = await _publish_image_listing(page, matched, candidates, incomplete=incomplete)
            summary = f"image_selector {selector!r} matches {len(matched)} elements (a 0x0 one is not rendered)."
            if incomplete:
                summary += " Candidate discovery was incomplete."
            if rows:
                summary += " Call again with image_selector set to the captcha image's `image=N`:\n" + "\n".join(rows)
            return ToolResult.error(
                summary,
                error_class="ambiguous_selector",
            )
        target = await resolve_captcha_image(locator.first)
        if target is None:
            return ToolResult.error(
                f"image_selector {selector!r} holds no single image, so there is nothing to read; point it at the "
                "captcha image itself.",
                error_class="other",
            )
        handles = await target.element_handles()
        if not handles:
            return ToolResult.error("the selected image is no longer on the page.", error_class="stale_selector")
        try:
            return await _read_target(page, handles[0], recording, listed=False)
        finally:
            await _release_image_handles(handles)

    async def _read_target(page: Any, target: Any, recording: _EnterRecording, *, listed: bool) -> ToolResult:
        nonlocal image_failures, image_reads
        if not await app.AGENT_FUNCTION.image_captcha_ocr_enabled(organization_id=organization_id, url=page.url):
            return ToolResult.error(
                "reading captcha images is turned off for this organization; read the image yourself or report "
                "the captcha as blocking.",
                error_class="other",
            )
        if _refuses("image_reads", image_reads, MAX_IMAGE_CAPTCHA_READS):
            return ToolResult.ok(
                "the captcha image has been read the maximum number of times for this task; do not pass "
                "image_selector again -- report the captcha as blocking or try another approach.",
                ok_class="attempts_exhausted",
            )
        if not await target.is_visible():
            if not await target.evaluate("el => el.isConnected"):
                return ToolResult.error(
                    "the selected image is no longer on the page.",
                    error_class="stale_ref" if listed else "stale_selector",
                )
            return await _hidden_image_result(page)
        image_reads += 1
        record = recording(
            app.AGENT_FUNCTION.challenge_solve_recording("v3", page=page, task=task, organization_id=organization_id)
        )
        # Named in the result so a read of the wrong image (the only img before a form opens is often a logo) is
        # visible to the model rather than silently typed.
        described = await _describe_element(target)
        png = await target.screenshot(timeout=settings.BROWSER_SCREENSHOT_TIMEOUT_MS)
        LOG.info("taskv3 captcha image sent", image_reads=image_reads, tool_call_seq=current_tool_call_seq())
        text = await app.AGENT_FUNCTION.read_image_captcha_text(png, organization_id=organization_id, url=page.url)
        record.image_text_read = bool(text)
        if not text:
            record.unsolved = True
            image_failures += 1
            return ToolResult.error(
                "the solver could not read the captcha image; read it yourself from a screenshot, or load a new "
                "image and try once more.",
                {"stop_batch": _FAILED_SOLVE_SKIP},
            )
        image_failures = 0
        return ToolResult.ok(
            f"read {described}: {text}\nIf that is the captcha image, these are the characters to type into its text "
            "box, replacing anything there. If the page rejects them, load a new image before reading again.",
            ok_class="image_text_read",
        )

    async def _solve_image(image_selector: str) -> ToolResult:
        nonlocal image_failures
        if _refuses("failed_image_reads", image_failures, _MAX_SOLVE_ATTEMPTS):
            return ToolResult.ok(
                "reading the captcha image has already failed the maximum number of times for this task; do not "
                "pass image_selector again -- read the image yourself or report the captcha as blocking.",
                ok_class="attempts_exhausted",
            )
        try:
            page = await page_provider()
        except Exception:
            return ToolResult.error(_PAGE_UNAVAILABLE, error_class="page_unavailable")
        if page is None:
            return ToolResult.error(_PAGE_UNAVAILABLE, error_class="page_unavailable")
        try:
            # The read's record is opened past the guards but closed out here, after the ceiling has turned its
            # cancellation into TimeoutError, so the record sees the same timeout or cancellation the caller does.
            with contextlib.ExitStack() as recording:
                async with asyncio.timeout(_SOLVE_CAPTCHA_CEILING_SECONDS):
                    return await _read_image_text(page, image_selector, recording.enter_context)
        except TimeoutError:
            image_failures += 1
            return ToolResult.error(
                f"reading the captcha image timed out after {_SOLVE_CAPTCHA_CEILING_SECONDS}s; re-check the "
                "page, or report the captcha as blocking.",
                {"stop_batch": _FAILED_SOLVE_SKIP},
                error_class="solve_timed_out",
            )
        except Exception:
            image_failures += 1
            LOG.warning("task_v3 image captcha read failed", task_id=task.task_id, exc_info=True)
            return ToolResult.error(
                "reading the captcha image failed unexpectedly; re-observe the page and continue.",
                {"stop_batch": _FAILED_SOLVE_SKIP},
                error_class="solve_raised",
            )

    def _levers_on() -> bool:
        return run_arm_enabled(GPT6_MIGRATION_FLAG, settings.TASK_V3_GPT6_MIGRATION)

    async def _tell_page(args: dict[str, Any]) -> ToolResult:
        widget = args.get("widget")
        if not isinstance(widget, str) or not widget:
            return ToolRefusal(
                "nothing was called: `widget` is the name that the solve_captcha result gave.", error_class="other"
            ).as_result()
        try:
            page = await page_provider()
        except Exception:
            page = None
        if page is None:
            return ToolResult.error(_PAGE_UNAVAILABLE, error_class="page_unavailable")
        called = await _page_function(page, widget)
        LOG.info(
            "taskv3 captcha page function",
            called=None if called is None else bool(called),
            tool_call_seq=current_tool_call_seq(),
        )
        if called is None:
            return ToolResult.error(
                "the page could not be read, so its function may have been called and may have sent the page's form. "
                "Re-observe before you submit anything.",
                error_class="timeout_other",
            )
        if not called:
            return ToolRefusal(
                "nothing was called: that widget is gone or hidden, or its page is not waiting to be told about a "
                "written token. Re-observe the page.",
                error_class="other",
            ).as_result()
        await asyncio.sleep(_TELL_PAGE_SETTLE_SECONDS)
        return ToolResult.ok(
            "called the page's own function with the reCAPTCHA token. The page may have sent its form: re-observe "
            "before you submit anything.",
            ok_class="page_told",
        )

    async def _solve_captcha(args: dict[str, Any]) -> ToolResult:
        nonlocal failed_attempts, no_target_reports
        image_selector = args.get("image_selector") if reads_images else None
        if isinstance(image_selector, str) and image_selector.strip():
            return await _solve_image(image_selector.strip())
        if _refuses("failed_solves", failed_attempts, _MAX_SOLVE_ATTEMPTS):
            return ToolResult.ok(
                "captcha solve has already failed the maximum number of times for this task; do not call "
                "solve_captcha again — report the captcha as blocking or try another approach.",
                ok_class="attempts_exhausted",
            )
        failed_solves_before = failed_attempts
        try:
            page = await page_provider()
        except Exception:
            return ToolResult.error(_PAGE_UNAVAILABLE, error_class="page_unavailable")
        if page is None:
            return ToolResult.error(_PAGE_UNAVAILABLE, error_class="page_unavailable")

        try:
            # Frame URLs are cached, so this costs no browser round trip. Child frames only, as the solver reads
            # them; it records that a vendor's frame existed before the solve, not that it rendered or was solved.
            vendor_frame_present: bool | None = any(
                frame.parent_frame is not None and CHALLENGE_VENDOR_FRAME_URL.search(frame.url or "")
                for frame in page.frames
            )
        except Exception:
            vendor_frame_present = None

        def record(receipt: dict[str, str | None], recaptcha_response_present: bool | None = None) -> None:
            # Prefixed: `arm` and `status` are already facets other lines write with other meanings.
            fields = {f"solve_{key}": value for key, value in receipt.items()}
            LOG.info(
                "taskv3 captcha solve outcome",
                **fields,
                vendor_frame_present=vendor_frame_present,
                recaptcha_response_present=recaptcha_response_present,
                failed_solves_before=failed_solves_before,
                tool_call_seq=current_tool_call_seq(),
            )

        started_at = time.monotonic()
        try:
            with app.AGENT_FUNCTION.challenge_solve_recording(
                "v3", page=page, task=task, organization_id=organization_id
            ) as solve_record:
                async with asyncio.timeout(_SOLVE_CAPTCHA_CEILING_SECONDS):
                    outcome = await solve_challenge(
                        page,
                        organization_id=organization_id,
                        workflow_run_id=task.workflow_run_id,
                        browser_session_id=task.browser_session_id,
                        probe_child_frames=True,
                        click=functools.partial(input_dispatch.click, page),
                        click_handle=functools.partial(input_dispatch.click_handle, page),
                        report_no_target=True,
                    )
                solve_record.challenge = outcome
        except TimeoutError:
            failed_attempts += 1
            record({"status": "timed_out"})
            return ToolResult.error(
                f"captcha solve timed out after {_SOLVE_CAPTCHA_CEILING_SECONDS}s; the widget may need a "
                "moment or is unsolvable — re-check the page, or report the captcha as blocking.",
                {"stop_batch": _FAILED_SOLVE_SKIP},
                error_class="solve_timed_out",
            )
        except Exception:
            failed_attempts += 1
            LOG.warning("task_v3 solve_captcha failed", task_id=task.task_id, exc_info=True)
            record({"status": "raised"})
            return ToolResult.error(
                "captcha solve failed unexpectedly; re-observe the page and continue.",
                {"stop_batch": _FAILED_SOLVE_SKIP},
                error_class="solve_raised",
            )
        response_present = await _recaptcha_response_present(page) if outcome.status is ChallengeStatus.SOLVED else None
        record(outcome.receipt(), response_present)
        # When the run can report its own error codes, the model reads the recorded solve outcomes at finish.
        evidence = prompt_evidence_str(task) if task.error_code_mapping else None
        recorded = f"\nRecorded challenge solves for this task: {evidence}" if evidence else ""

        if outcome.status in (ChallengeStatus.UNSOLVED, ChallengeStatus.UNSUPPORTED):
            no_target = "extension:no_target" in outcome.attempts
            # A call where no solver acted on a challenge is a no-op, like absent, and does not count, unless it is a
            # "nothing on screen" report past the ones a task gets for free.
            if outcome.acted or (no_target and no_target_reports >= _MAX_NO_TARGET_REPORTS):
                failed_attempts += 1
            check_remains = "extension:challenge_remains" in outcome.attempts
            page_unread = "document" in outcome.unread
            no_target_reports += no_target
            unsolved = outcome.facts("solve_captcha")
            if check_remains:
                check_waits.append(time.monotonic() - started_at)
                unsolved += (
                    " solve_captcha calls in this task that ended with a full-page check still there: "
                    f"{len(check_waits)}, {sum(check_waits):.0f} seconds in all."
                )
            unsolved += recorded
            # Not after a solver acted on a vendor's frame, clicked a checkbox in the page or ran a vendor handler: a
            # visible challenge that failed is not passed by submitting. Not after a challenge found with nothing on
            # screen, a full-page check that is still there or a page that could not be read: the page may need
            # verification before its first submit.
            if (
                _levers_on()
                and not (no_target or check_remains or page_unread)
                and (
                    not outcome.acted
                    or (
                        vendor_frame_present is False
                        and not outcome.page_checkbox_clicked
                        and outcome.handler_vendor is None
                    )
                )
            ):
                unsolved += _UNSOLVED_SUBMIT_HINT
            # Three literal returns rather than one with a computed class: the error-class census reads literals.
            if outcome.status is ChallengeStatus.UNSUPPORTED:
                return ToolResult.error(
                    unsolved, {"stop_batch": _FAILED_SOLVE_SKIP}, error_class="challenge_unsupported"
                )
            # Both unsolved branches need a fresh page read before the next model decision.
            followup = {
                PASSIVE_OBSERVATION_DATA_KEY: True,
                "stop_batch": "queued before the fresh page observation",
            }
            # A challenge frame was seen but no solver arm ran on it.
            if outcome.arm is None and outcome.page_state == "challenged":
                return ToolResult.error(unsolved, followup, error_class="challenge_not_attempted")
            return ToolResult.error(unsolved, followup, error_class="challenge_unsolved")
        if outcome.status is ChallengeStatus.SOLVED:
            # A real solve is progress; clear the failure streak so a later genuine captcha isn't disabled.
            failed_attempts = 0
            lifetime = _RECAPTCHA_RESPONSE_LIFETIME if response_present else ""
            read = (turnstiles_sentence(outcome.turnstiles), outcome.other_captchas_sentence())
            widgets = "".join(f" {sentence}" for sentence in read if sentence)
            waiting_widgets = None
            if outcome.arm == "token":
                waiting_widgets = await _page_function(page)
                LOG.info("taskv3 captcha page function read", waits=bool(waiting_widgets))
            if outcome.arm == "token" and outcome.page_state == "not_rechecked":
                # Writing a token is a change on our side only, so the result must not claim the site accepted it.
                solved = _TOKEN_WRITTEN_UNCONFIRMED
            elif waiting_widgets:
                solved = "a reCAPTCHA token was written into the page."
            elif outcome.other_captchas or not all(turnstile.passed for turnstile in outcome.turnstiles):
                # Another captcha can still be open, so the model decides from the readings whether to submit.
                solved = f"The {outcome.extension_label or 'challenge'} widget has passed."
            else:
                solved = "captcha solved; re-observe the page and continue (e.g. retry submit)."
            if waiting_widgets:
                solved += _page_not_told(waiting_widgets)
            return ToolResult.ok(solved + widgets + lifetime + recorded, ok_class="solved")
        image_hint = (
            " This detects widget captchas only: an image of distorted characters is not detected here -- "
            "pass image_selector='img' to list the page's images and read the captcha one."
            if reads_images
            else ""
        )
        # Neither result shows a challenge that a solver failed on, so neither counts toward the failure cap.
        if outcome.check_incomplete:
            # The solver read no rendered vendor frame and measured them all, so it can say none is on screen. That is
            # a measurement next to the unfinished look, not a verdict that no challenge exists.
            offscreen = ""
            if (
                _measured_vendor_frame_on_page(page)
                and outcome.frames is not None
                and not outcome.frames.rendered
                and not outcome.frames.unmeasured
            ):
                # Logged on both arms so the A/B compares the same calls.
                reported = run_arm_enabled(INVISIBLE_CAPTCHA_ABSENT_FLAG, settings.TASK_V3_INVISIBLE_CAPTCHA_ABSENT)
                LOG.info(
                    "taskv3 captcha vendor frames off screen", reported=reported, tool_call_seq=current_tool_call_seq()
                )
                if reported:
                    offscreen = (
                        " The page has frames whose address names a captcha vendor; none of them is shown on screen "
                        "larger than a placeholder."
                    )
            return ToolResult.ok(
                outcome.facts("solve_captcha")
                + offscreen
                + " Re-observe before calling solve_captcha again."
                + image_hint
                + (_UNSOLVED_SUBMIT_HINT if _levers_on() and outcome.landed_on is None else ""),
                ok_class="check_incomplete",
            )
        # Absent: no challenge is presented, including a widget the page loaded but never showed.
        return ToolResult.ok(_ABSENT + image_hint, ok_class="absent")

    image_parameter = {
        "image_selector": {
            "type": "string",
            "description": (
                "An image-text captcha's image: 'img' (or a narrower CSS selector) lists the main document's images "
                "as image=N, then pass the captcha's image=N. Omit for widget captchas."
            ),
        }
    }
    tool = ToolSpec(
        name="solve_captcha",
        description=_DESCRIPTION
        + (
            " For an image-text captcha, pass image_selector instead: it returns the characters for you to type."
            if reads_images
            else ""
        ),
        parameters={"type": "object", "properties": image_parameter if reads_images else {}},
        handler=_solve_captcha,
        # Recordable, not billable: the solve persists an action row + screenshot for artifact parity
        # (invaluable for debugging a false "solved"), but a captcha solve is anti-bot overhead, not a
        # user-facing navigation step, so it must not consume the action-step budget or bill — and a
        # no-op "absent"/"max attempts" ok must never meter like a real page action.
        recordable=True,
    )
    tell_page = ToolSpec(
        name=TELL_PAGE_TOOL_NAME,
        description=(
            "Call the page's own function for a solved reCAPTCHA with the token that solve_captcha wrote, which can "
            "send the page's form. Only after a solve_captcha result says that function has not been called."
        ),
        parameters={
            "type": "object",
            "properties": {
                "widget": {"type": "string", "description": "The widget name that the solve_captcha result gave."}
            },
            "required": ["widget"],
        },
        handler=_tell_page,
        billable=True,
    )
    return [tool, tell_page], _GUIDANCE + (_IMAGE_GUIDANCE if reads_images else "")

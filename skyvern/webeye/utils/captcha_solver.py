"""Shared captcha-challenge solving ladder.

A bounded, engine-agnostic ladder that detects a visible captcha challenge and drives the platform
solver arms (DOM checkbox, reCAPTCHA anchor in-frame click, the solver extension, and the reCAPTCHA
token route). Detection keys off DOM/iframe markers, so it sees the challenge even when the widget
renders in a cross-origin iframe (the ``<iframe>`` element is a main-frame node a targeted locator can
find), and a visible ``challenges.cloudflare.com`` frame counts too, since a Turnstile mounted under a closed
shadow root is invisible to CSS locators; a caller that opts in with ``probe_child_frames`` also has visible
child frames' documents probed.

Solving routes through the ``AGENT_FUNCTION`` seam (``solver_extension_check`` / ``solve_recaptcha_token``),
so this module stays OSS-clean: the OSS bases return None (no extension, no token request) and the cloud overrides
do the real solve.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import parse_qs, urlparse

import structlog
from playwright.async_api import ElementHandle
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Frame, Locator, Page
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from skyvern.config import settings
from skyvern.exceptions import CaptchaSolveError, GestureNotSent
from skyvern.forge import app
from skyvern.webeye.utils.challenge_signature import (
    ChallengeFrameReading,
    ChallengeVendor,
    LandedPage,
    SolverTimeLimit,
    TurnstileState,
    challenge_frame_reading,
    is_passive_recaptcha_badge,
    turnstile_phrases,
    turnstiles_sentence,
)
from skyvern.webeye.utils.recaptcha_variant import RecaptchaTarget, recaptcha_anchor_target

if TYPE_CHECKING:
    from skyvern.forge.sdk.workflow.models.code_block_recorder import RecordingLocator, RecordingPage

LOG = structlog.get_logger()


class CaptchaChallengeUnsolvedError(Exception):
    """A captcha challenge was present on the page but no solver arm resolved it."""


class ChallengeStatus(StrEnum):
    ABSENT = "absent"
    SOLVED = "solved"
    UNSOLVED = "unsolved"
    UNSUPPORTED = "unsupported"


ChallengeArm = Literal["vendor_handler", "dom_checkbox", "recaptcha_anchor_frame", "extension", "token"]
# An attempt names its arm, except the token arm: Ember's secret scrubber reads "token:" plus text as a credential.
AttemptArm = Literal["vendor_handler", "dom_checkbox", "recaptcha_anchor_frame", "extension", "recaptcha_service"]
# How the ladder clicks a widget; a caller that routes its input elsewhere supplies its own.
ChallengeClick = Callable[[Locator], Awaitable[None]]
ChallengeHandleClick = Callable[[ElementHandle], Awaitable[None]]
ChallengePageState = Literal["clear", "challenged", "not_rechecked"]


_ARM_SENTENCES = {
    "dom_checkbox": "{clicked} the captcha checkbox: {result}.",
    "recaptcha_anchor_frame": "{clicked} the reCAPTCHA checkbox: {result}.",
    "extension": "The solver extension check: {result}.",
    "recaptcha_service": "{requested} a token for the reCAPTCHA: {result}.",
}
_RESULT_WORDS = {
    "not_solved": "not solved",
    "timed_out": "timed out",
    "raised": "failed with an error",
    "timed_out_after_click": "timed out after the click",
    "raised_after_click": "failed with an error after the click",
    "not_sent": "the click was refused before it reached the page",
    "unconfirmed": "it showed checked, but whether that earned a new token could not be told",
    "ambiguous_after_click": "could not establish which widget the challenge belonged to; stopped before fallback",
    "lost_after_click": "could no longer verify the original widget; stopped before fallback",
    "": "cut off before it returned",
}
_CHECKED_RECAPTCHA = "a reCAPTCHA whose checkbox is checked"
_RECAPTCHA_STATES: dict[bool | None, str] = {
    True: _CHECKED_RECAPTCHA,
    False: "a reCAPTCHA whose checkbox is not checked",
    None: "a reCAPTCHA whose checkbox could not be read, so its state is unknown",
}
_VENDOR_PAGE_AFTER = {
    "clear": "no longer showed the challenge",
    "challenged": "still showed the challenge",
    "not_rechecked": "could not be re-read",
}
_UNREAD_PHRASES = {
    "vendor_probe": "the check for a bot-defense vendor page failed",
    "presence_probe": "a probe for a captcha checkbox or widget ran out of time or failed",
    "frame_list": "the page's frames could not be listed",
    "frame_scan": "the scan of child frames stopped at its time limit",
    "frame_probe": "a child frame's probe ran out of time",
    "arm_probe": "a check for a checkbox or widget a solver acts on ran out of time or failed",
    "document": "the page's document could not be read",
    "ladder": "the solve stopped at its time limit",
}
_TOKEN_NOT_REQUESTED = "recaptcha_service:skipped"
_PASSED_BY_ITSELF = "extension:passed_by_itself"
# An extension check that found nothing, found nothing on screen to act on or a widget that had passed, only waited or
# failed, a token route that sent no request, or a click refused before it reached the page is no evidence a solver
# acted on a challenge.
_NO_OP_ATTEMPTS = frozenset(
    {
        "extension:found_none",
        "extension:no_target",
        _PASSED_BY_ITSELF,
        "extension:challenge_remains",
        "extension:raised",
        _TOKEN_NOT_REQUESTED,
        "dom_checkbox:not_sent",
        "recaptcha_anchor_frame:not_sent",
    }
)


@dataclass(frozen=True)
class ChallengeOutcome:
    """What a solve found and did; ``vendor`` is a ``ChallengeVendor`` value or a challenge-signature literal, never
    page text. ``attempts`` holds each arm started, in order, as ``arm:result`` (a bare arm was cut off)."""

    status: ChallengeStatus
    vendor: str | None = None
    arm: ChallengeArm | None = None
    page_state: ChallengePageState = "not_rechecked"
    recaptcha_target: RecaptchaTarget | None = None
    attempts: tuple[str, ...] = ()
    unread: tuple[str, ...] = ()
    frames: ChallengeFrameReading | None = None
    extension_label: str | None = None
    handler_vendor: str | None = None
    landed_on: LandedPage | None = None
    turnstiles: tuple[TurnstileState, ...] = ()
    other_captchas: tuple[str, ...] = ()

    def receipt(self) -> dict[str, str | None]:
        receipt: dict[str, str | None] = {
            "status": self.status.value,
            "vendor": self.vendor,
            "arm": self.arm,
            "page_state": self.page_state,
            "attempts": ",".join(self.attempts) or None,
            "unread": ",".join(self.unread) or None,
        }
        if self.landed_on is not None:
            status = self.landed_on.http_status
            receipt["landed_on"] = self.landed_on.address
            receipt["http_status"] = None if status is None else str(status)
            receipt["landed_after_click"] = "true" if self.landed_on.after_click else "false"
            same_page = self.landed_on.same_page
            receipt["landed_same_page"] = None if same_page is None else str(same_page).lower()
            receipt["landed_unread"] = "true" if self.landed_on.unread else "false"
        if self.turnstiles:
            receipt["turnstiles"] = turnstile_phrases(self.turnstiles)
        if self.other_captchas:
            receipt["other_captchas"] = "; ".join(self.other_captchas)
        return receipt

    @property
    def acted(self) -> bool:
        return any(attempt not in _NO_OP_ATTEMPTS for attempt in self.attempts)

    @property
    def page_checkbox_clicked(self) -> bool:
        return any(
            attempt.partition(":")[0] == "dom_checkbox" and attempt not in _NO_OP_ATTEMPTS for attempt in self.attempts
        )

    @property
    def check_incomplete(self) -> bool:
        return self.status is ChallengeStatus.ABSENT and bool(self.unread)

    def other_captchas_sentence(self) -> str:
        return f"Also on the page: {'; '.join(self.other_captchas)}." if self.other_captchas else ""

    def facts(self, tool: str) -> str:
        """What this solve did and measured, for an unsolved, unsupported or incomplete-absent outcome."""
        if self.landed_on is not None:
            # The reading of the page's frames is newer than the landing's own.
            landed_on = self.landed_on if self.frames is None else replace(self.landed_on, captcha_frame=None)
            facts = f"{tool} could not confirm that the captcha challenge is passed. {landed_on.facts()}"
            return facts if self.frames is None else f"{facts} {self.frames.frames_sentence()}"
        if self.check_incomplete:
            looks = "; ".join(self._unread_phrases(include_frames=True))
            return f"{tool} could not finish checking for a captcha challenge: {looks}. Nothing was solved."
        sentences = [f"{tool} solved nothing."]
        ladder = [
            attempt.partition(":")
            for attempt in self.attempts
            if not attempt.startswith("vendor_handler:") and attempt != _TOKEN_NOT_REQUESTED
        ]
        ladder_arms = {arm for arm, _sep, _result in ladder}
        handler_states = [
            attempt.partition(":")[2] for attempt in self.attempts if attempt.startswith("vendor_handler:")
        ]
        if not ladder and not handler_states:
            # A presence match is markup, not a target, so "to act on" holds after one; any unread look voids it.
            sentences.append(
                "No solver acted, and nothing was clicked."
                if self.unread
                else "No solver ran: its probes found no captcha checkbox or widget to act on."
            )
        for state in handler_states:
            sentences.append(
                f"Handed the challenge page to the {self.handler_vendor} handler; afterwards the page "
                f"{_VENDOR_PAGE_AFTER.get(state, state)}."
            )
        # A deployment's extension can click a checkbox itself, so only one that found nothing, or nothing to click,
        # rules a click out.
        extension_may_have_clicked = any(
            arm == "extension"
            and result not in ("found_none", "no_target", "no_target_spent", "passed_by_itself", "challenge_remains")
            for arm, _sep, result in ladder
        )
        if ladder and not {"dom_checkbox", "recaptcha_anchor_frame"} & ladder_arms and not extension_may_have_clicked:
            sentences.append("No checkbox was clicked.")
        for arm, _sep, result in ladder:
            if arm == "extension" and result == "found_none":
                looked_for = f" for a {self.extension_label} challenge" if self.extension_label else ""
                sentences.append(f"The solver extension checked{looked_for} and found none.")
            elif arm == "extension" and result == "passed_by_itself":
                sentences.append(f"The {self.extension_label or 'challenge'} widget has passed without a click.")
                sentences.append(self.other_captchas_sentence())
            elif arm == "extension" and result == "not_solved":
                sentences.append("The solver extension found a challenge and did not solve it.")
            elif arm == "extension" and result == "challenge_remains":
                sentences.append(
                    f"The solver extension found a full-page {self.extension_label or 'challenge'} check, and it is "
                    "still there."
                )
            elif arm == "extension" and result in ("no_target", "no_target_spent"):
                sentences.append(
                    f"The solver extension found a {self.extension_label or 'challenge'} frame but no checkbox or "
                    "widget on screen to act on."
                )
            else:
                # A route cut off or raising may have stopped before it sent anything.
                finished = result in ("not_solved", "unconfirmed") or result.endswith("_after_click")
                sentences.append(
                    _ARM_SENTENCES[arm].format(
                        clicked="Clicked" if finished else "Tried to click",
                        requested="Requested" if finished else "Tried to request",
                        result=_RESULT_WORDS.get(result, result),
                    )
                )
        sentences.append(turnstiles_sentence(self.turnstiles))
        if ladder and "recaptcha_service" not in ladder_arms:
            sentences.append("No token was requested.")
        if self.status is ChallengeStatus.UNSUPPORTED and self.vendor:
            sentences.append(f"No solver here handles '{self.vendor}' frames.")
        if self.frames is not None:
            sentences.append(self.frames.frames_sentence())
        # The frames sentence already counts unmeasured frames.
        unfinished = self._unread_phrases(include_frames=False)
        if unfinished:
            sentences.append(f"Not finished: {'; '.join(unfinished)}.")
        return " ".join(sentence for sentence in sentences if sentence)

    def _unread_phrases(self, *, include_frames: bool) -> list[str]:
        phrases = []
        for look in self.unread:
            if look == "frame_measure":
                if include_frames and self.frames is not None:
                    phrases.append(self.frames.unmeasured_phrase())
            else:
                phrases.append(_UNREAD_PHRASES[look])
        return phrases


@dataclass
class _SolveLog:
    """The arms a solve started and the looks that did not finish, kept across the ladder's raise."""

    attempts: list[str] = field(default_factory=list)
    unread: list[str] = field(default_factory=list)
    extension_label: str | None = None
    handler_vendor: str | None = None
    landed_on: LandedPage | None = None
    turnstiles: tuple[TurnstileState, ...] = ()
    other_captchas: tuple[str, ...] = ()

    def start(self, arm: AttemptArm) -> None:
        self.attempts.append(arm)

    def end(self, result: str) -> None:
        if self.attempts and ":" not in self.attempts[-1]:
            self.attempts[-1] = f"{self.attempts[-1]}:{result}"

    def fail(self, exc: BaseException, *, clicked: bool = False) -> None:
        if not self.attempts or ":" in self.attempts[-1]:
            # The arm failed while still looking for its target, so that look did not finish.
            self.miss("arm_probe")
            return
        if isinstance(exc, GestureNotSent) and not clicked:
            self.end("not_sent")
            return
        result = "timed_out" if isinstance(exc, (TimeoutError, PlaywrightTimeoutError)) else "raised"
        self.end(f"{result}_after_click" if clicked else result)

    def record(self, arm: AttemptArm, result: str) -> None:
        self.attempts.append(f"{arm}:{result}")

    def drop(self, arm: AttemptArm) -> None:
        if self.attempts and self.attempts[-1] == arm:
            self.attempts.pop()

    def miss(self, look: str) -> None:
        if look not in self.unread:
            self.unread.append(look)

    @property
    def clicked_checkbox(self) -> bool:
        return any(
            attempt.startswith(("dom_checkbox", "recaptcha_anchor_frame")) and attempt not in _NO_OP_ATTEMPTS
            for attempt in self.attempts
        )

    def outcome(
        self,
        status: ChallengeStatus,
        vendor: str | None = None,
        arm: ChallengeArm | None = None,
        page_state: ChallengePageState = "not_rechecked",
        recaptcha_target: RecaptchaTarget | None = None,
        frames: ChallengeFrameReading | None = None,
    ) -> ChallengeOutcome:
        if frames is not None and frames.unmeasured:
            self.miss("frame_measure")
        return ChallengeOutcome(
            status,
            vendor,
            arm,
            page_state,
            recaptcha_target,
            attempts=tuple(self.attempts),
            unread=tuple(self.unread),
            frames=frames,
            extension_label=self.extension_label,
            handler_vendor=self.handler_vendor,
            landed_on=self.landed_on,
            turnstiles=self.turnstiles,
            other_captchas=self.other_captchas,
        )


_CAPTCHA_CHECKBOX_SELECTOR = ", ".join(
    (
        'input[type="checkbox"][id*="captcha" i]',
        'input[type="checkbox"][id*="robot" i]',
        'input[type="checkbox"][name*="captcha" i]',
        '[role="checkbox"][aria-label*="robot" i]',
        '[role="checkbox"][aria-label*="verify" i]',
    )
)
_CAPTCHA_MARKER_SELECTOR = ", ".join(
    (
        ".g-recaptcha",
        ".cf-turnstile",
        ".g-recaptcha[data-sitekey]",
        ".cf-turnstile[data-sitekey]",
        ".h-captcha",
        ".h-captcha[data-sitekey]",
        # The passive badge of invisible reCAPTCHA and v3 offers nothing to solve; a challenge it raises is a bframe.
        'iframe[src*="recaptcha" i]:not([src*="size=invisible" i])',
        'iframe[src*="turnstile" i]',
        'iframe[src*="hcaptcha" i]',
        'iframe[title*="recaptcha" i]:not([src*="size=invisible" i])',
        'iframe[title*="challenge" i]',
    )
)
_HCAPTCHA_MARKER_SELECTOR = ", ".join((".h-captcha", ".h-captcha[data-sitekey]", 'iframe[src*="hcaptcha" i]'))
_RECAPTCHA_MARKER_SELECTOR = ", ".join(
    (
        ".g-recaptcha",
        '[data-sitekey][class*="recaptcha" i]',
        'iframe[src*="recaptcha" i]',
        'iframe[title*="recaptcha" i]',
    )
)
_RECAPTCHA_RESPONSE_SELECTOR = 'textarea[name="g-recaptcha-response"], textarea[id^="g-recaptcha-response"]'
_RECAPTCHA_ANCHOR_HOSTS = ("www.google.com", "www.recaptcha.net")
_RECAPTCHA_ANCHOR_PATHS = ("/recaptcha/api2/anchor", "/recaptcha/enterprise/anchor")
_RECAPTCHA_CHALLENGE_PATHS = ("/recaptcha/api2/bframe", "/recaptcha/enterprise/bframe")
_CLOUDFLARE_CHALLENGE_HOST = "challenges.cloudflare.com"
_RECAPTCHA_ANCHOR_ARM_TIMEOUT_SECONDS = 5
# The extension arm polls a solver over the network; the scout caller has no enclosing bound.
_EXTENSION_ARM_TIMEOUT_SECONDS = 12
# hCaptcha is solved by the extension through an image challenge that takes tens of seconds, so the
# Turnstile-sized bound would cut nearly every solve.
_HCAPTCHA_ARM_TIMEOUT_SECONDS = 90
# A correct solver task returns in ~25s, so this covers one with headroom while cutting the losing task
# of the pair, which only ends at its own 180s timeout.
_TOKEN_ARM_TIMEOUT_SECONDS = 90
_WIDGET_RESET_TIMEOUT_SECONDS = 3
# Whole child-frame scan, on top of each frame's own 1s bound: a frame-heavy page must not spend the ladder's
# budget probing frames before any solver arm starts.
_CHILD_FRAME_SCAN_BUDGET_SECONDS = 3
# The same per-frame and whole-scan caps as the token route's own same-origin frame lookup. That lookup reads frames
# one at a time, so a widget behind several slow frames can pass this concurrent gate and still not be found there.
_RECAPTCHA_FRAME_PROBE_TIMEOUT_SECONDS = 3
_RECAPTCHA_FRAME_SCAN_TIMEOUT_SECONDS = 8
# Sum of the bounded arms on a non-hCaptcha page (anchor 5 + reset 3 + extension 12 + token 90). An active solver's
# owned-challenge wait ends at a phase deadline inside the anchor's share; the token arm is clamped to what remains,
# so a deployment widening the extension arm (resolve_captcha_solver_extension_timeout, or a check that moves its
# SolverTimeLimit) cannot pass the v3 tool's 120s ceiling — the token arm then gets less than a full solve needs, and
# the wider arm gates.
_LADDER_BUDGET_SECONDS = 110
# Phase deadline, from the ladder's start, for waiting on an active solver's own image challenge (17 s). Reaching it is
# not a failed challenge: a readable, empty owned field is reset and the ladder goes on as before.
_OWNED_CHALLENGE_WAIT_SECONDS = _LADDER_BUDGET_SECONDS - _WIDGET_RESET_TIMEOUT_SECONDS - _TOKEN_ARM_TIMEOUT_SECONDS
# Above the few seconds a deployment's probe may wait for a vendor to draw a challenge it just served.
_VENDOR_PROBE_TIMEOUT_SECONDS = 5
_VENDOR_SETTLE_TIMEOUT_MS = 5_000
_VENDOR_CLEAR_WAIT_SECONDS = 10
_VENDOR_CLEAR_POLL_SECONDS = 0.5
# Rendered frames of these vendors have no solver arm, so a failed ladder over one is unsupported, not unsolved.
_UNSUPPORTED_FRAME_VENDORS = frozenset({"arkoselabs", "funcaptcha"})
# Google's widget flips aria-checked after its own animation; a shorter wait reads as unsolved.
_RECAPTCHA_ANCHOR_SETTLE_MS = 2_000
_CAPTCHA_CONTINUE_SELECTOR = ", ".join(
    (
        "[data-challenge-state] button[type='submit']",
        "[data-challenge-state] button.btn-primary",
        "[data-challenge-state] [data-action='verify']",
        "[data-captcha-widget] button[type='submit']",
        "[data-captcha-widget] button.btn-primary",
        "[data-captcha-widget] [data-action='verify']",
    )
)


async def _bounded_locator_count(locator: Any, log: _SolveLog | None = None) -> int:
    try:
        return await asyncio.wait_for(locator.count(), timeout=1.0)
    except Exception:
        LOG.info("CAPTCHA locator count did not complete", arm="presence", exc_info=True)
        if log is not None:
            log.miss("arm_probe")
        return 0


def _intersects_viewport(box: Any, viewport: Any) -> bool:
    """Whether an element box (top-level viewport coordinates) overlaps the viewport; `is_visible()` alone
    accepts an element parked off-screen. An unknown viewport keeps the visibility verdict."""
    if box is None:
        return False
    if viewport is None:
        return True
    return (
        box["x"] < viewport["width"]
        and box["x"] + box["width"] > 0
        and box["y"] < viewport["height"]
        and box["y"] + box["height"] > 0
    )


def _look_unfinished(exc: BaseException, frame: Frame | None) -> bool:
    """Whether a failed probe left a look unread. A child frame that raised or detached is skipped, as a frame with
    nothing to act on; one that timed out may still hold a widget."""
    if frame is None:
        return True
    return isinstance(exc, (TimeoutError, PlaywrightTimeoutError)) and not frame.is_detached()


async def _has_presented_match(
    locator: Locator | RecordingLocator,
    viewport: dict[str, float] | None,
    *,
    arm: str = "presence",
    log: _SolveLog | None = None,
    frame: Frame | None = None,
) -> bool:
    """Whether the locator has a match laid out where a user could act on it. Every match is walked, not a
    prefix: a stale hidden widget can precede the live one, and a candidate that raises is skipped rather than
    read as evidence the page carries no challenge."""
    try:
        async with asyncio.timeout(1.0):
            for index in range(await locator.count()):
                candidate = locator.nth(index)
                try:
                    if not await candidate.is_visible():
                        continue
                    if viewport is None or _intersects_viewport(await candidate.bounding_box(), viewport):
                        return True
                except Exception as exc:
                    LOG.info("CAPTCHA presented-match candidate could not be read", arm=arm, exc_info=True)
                    if log is not None and _look_unfinished(exc, frame):
                        log.miss("presence_probe")
    except Exception as exc:
        LOG.info("CAPTCHA presented-match probe did not complete", arm=arm, exc_info=True)
        if log is not None and _look_unfinished(exc, frame):
            log.miss("presence_probe")
    return False


async def _frame_has_visible_match(
    frame: Any, selector: str | None, viewport: Any, *, challenge_frames: bool = False, log: _SolveLog | None = None
) -> bool:
    try:
        return await _frame_probe(frame, selector, viewport, challenge_frames=challenge_frames, log=log)
    except Exception as exc:
        if log is not None and _look_unfinished(exc, frame):
            log.miss("frame_probe")
        return False


async def _frame_probe(
    frame: Any, selector: str | None, viewport: Any, *, challenge_frames: bool, log: _SolveLog | None
) -> bool:
    challenge_candidate = challenge_frames and (
        _matches_cloudflare_challenge_host(frame.url) or frame.url in ("", "about:blank")
    )
    if selector is None and not challenge_candidate:
        return False
    async with asyncio.timeout(1.0):
        element = await frame.frame_element()
        if not await element.is_visible():
            return False
        # A frame that has not committed its cross-origin navigation still reports the challenge host in the
        # iframe element's `src`, so an uncommitted frame is judged on the attribute instead of `frame.url`.
        if challenge_candidate and (
            _matches_cloudflare_challenge_host(frame.url)
            or _matches_cloudflare_challenge_host(await element.get_attribute("src"))
        ):
            # Turnstile's invisible mode mounts a 1x1 frame that `is_visible()` still accepts; there is nothing
            # to solve in it, so only an on-screen frame with room for an interactive widget counts.
            box = await element.bounding_box()
            return box is not None and box["width"] > 1 and box["height"] > 1 and _intersects_viewport(box, viewport)
        if selector is None:
            return False
        return await _has_presented_match(
            frame.locator(selector), viewport, arm="nested_presence", log=log, frame=frame
        )


async def _visible_child_frame_match(
    page: Page | RecordingPage, selector: str | None, *, challenge_frames: bool = False, log: _SolveLog | None = None
) -> bool:
    """True when a visible child frame holds a visible `selector` match; each frame's probe is bounded, and a
    frame that fails it (detached, wedged, no element) is skipped so one broken frame cannot blind the rest.
    With ``challenge_frames``, a visible challenge-host frame counts on its own, by its committed URL or, before
    that navigation commits, by its iframe ``src``."""
    # A frame probe must never be able to break the ladder: an unreadable page reads as "no nested challenge",
    # logged apart from a clean scan so a systematically blind page type stays countable.
    try:
        main_frame, frames = page.main_frame, list(page.frames)
    except Exception:
        LOG.info("CAPTCHA child-frame scan could not enumerate frames", arm="nested_presence", exc_info=True)
        if log is not None:
            log.miss("frame_list")
        return False
    try:
        viewport = page.viewport_size
    except Exception:
        viewport = None
    # A display-fitted `no_viewport` context reports None; without a size every off-screen frame would pass.
    if not viewport:
        viewport = {"width": settings.BROWSER_WIDTH, "height": settings.BROWSER_HEIGHT}
    # Frames are probed concurrently under one deadline, so the frame that matters is found regardless of
    # where it sits in frame order; a sequential walk let earlier wedged frames spend the budget first.
    probes = [
        asyncio.ensure_future(
            _frame_has_visible_match(f, selector, viewport, challenge_frames=challenge_frames, log=log)
        )
        for f in frames
        if f is not main_frame
    ]
    try:
        # Each frame probe swallows its own failure, so a timeout here is the scan's own budget.
        for probe in asyncio.as_completed(probes, timeout=_CHILD_FRAME_SCAN_BUDGET_SECONDS):
            if await probe:
                return True
    except TimeoutError:
        LOG.info("CAPTCHA child-frame scan stopped at its budget", arm="nested_presence", frames=len(frames))
        if log is not None:
            log.miss("frame_scan")
    finally:
        for probe in probes:
            probe.cancel()
        await asyncio.gather(*probes, return_exceptions=True)
    return False


async def _frame_has_recaptcha_marker(frame: Frame, log: _SolveLog) -> bool:
    try:
        count = await asyncio.wait_for(
            frame.locator(_RECAPTCHA_MARKER_SELECTOR).count(), timeout=_RECAPTCHA_FRAME_PROBE_TIMEOUT_SECONDS
        )
    except Exception as exc:
        LOG.info("CAPTCHA token gate could not read a child frame", arm="token", error_type=type(exc).__name__)
        if _look_unfinished(exc, frame):
            log.miss("frame_probe")
        return False
    return count > 0


async def _same_origin_frame_has_recaptcha(page: Page | RecordingPage, log: _SolveLog) -> bool:
    """Whether a child frame on the page's own origin holds a reCAPTCHA marker. Cross-origin frames are not read:
    the token route never reads them either."""
    try:
        top = urlparse(page.url)
        candidates = [
            frame
            for frame in page.frames
            if frame.parent_frame is not None and urlparse(frame.url)[:2] == (top.scheme, top.netloc)
        ]
    except Exception:
        LOG.info("CAPTCHA token gate could not enumerate frames", arm="token", exc_info=True)
        log.miss("frame_list")
        return False
    probes = [asyncio.ensure_future(_frame_has_recaptcha_marker(frame, log)) for frame in candidates]
    try:
        for probe in asyncio.as_completed(probes, timeout=_RECAPTCHA_FRAME_SCAN_TIMEOUT_SECONDS):
            if await probe:
                return True
    except TimeoutError:
        LOG.info("CAPTCHA token gate frame scan stopped at its budget", arm="token", frames=len(candidates))
        log.miss("frame_scan")
    finally:
        for probe in probes:
            probe.cancel()
        await asyncio.gather(*probes, return_exceptions=True)
    return False


def _matches_cloudflare_challenge_host(frame_url: str | None) -> bool:
    if not frame_url:
        return False
    try:
        hostname = (urlparse(frame_url).hostname or "").lower()
    except ValueError:
        return False
    return hostname == _CLOUDFLARE_CHALLENGE_HOST or hostname.endswith("." + _CLOUDFLARE_CHALLENGE_HOST)


def _is_trusted_recaptcha_anchor_url(frame_url: str | None) -> bool:
    if not frame_url:
        return False
    try:
        parsed = urlparse(frame_url)
    except ValueError:
        return False
    hostname = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and hostname in _RECAPTCHA_ANCHOR_HOSTS and parsed.path in _RECAPTCHA_ANCHOR_PATHS


async def _recaptcha_token_populated(scope: Frame | Page | RecordingPage) -> bool | None:
    try:
        async with asyncio.timeout(1):
            fields = scope.locator(_RECAPTCHA_RESPONSE_SELECTOR)
            for index in range(await fields.count()):
                value = await fields.nth(index).input_value()
                if value and value.strip().lower() not in {"undefined", "null"}:
                    return True
    except (PlaywrightError, TimeoutError):
        return None
    return False


# Google renders a checkbox widget as <box><div><iframe anchor></div><textarea name="g-recaptcha-response"></box>.
# The anchor's own field is that direct-child textarea; the field, its box and the anchor iframe are taken together,
# and any other shape yields nothing instead of a guess.
_OWNED_RESPONSE_FIELD_JS = """iframe => {
  const box = iframe.parentElement && iframe.parentElement.parentElement;
  if (!box) return [];
  const frames = box.querySelectorAll('iframe');
  const fields = box.querySelectorAll('textarea[name="g-recaptcha-response"]');
  if (frames.length !== 1 || frames[0] !== iframe || fields.length !== 1 || fields[0].parentElement !== box) return [];
  return [fields[0], iframe, box];
}"""
# The value counts only while the same field, iframe and box still stand in the same relation as when they were taken.
_OWNED_FIELD_VALUE_JS = """(el, [iframe, box]) => {
  if (!el.isConnected || !iframe.isConnected || el.parentElement !== box) return null;
  if (!iframe.parentElement || iframe.parentElement.parentElement !== box) return null;
  const frames = box.querySelectorAll('iframe');
  const fields = box.querySelectorAll('textarea[name="g-recaptcha-response"]');
  return frames.length === 1 && frames[0] === iframe && fields.length === 1 && fields[0] === el ? el.value : null;
}"""
# (response field, anchor iframe, widget box), all from the same document.
OwnedField = tuple[ElementHandle, ElementHandle, ElementHandle]
OwnedChallengeOutcome = Literal["solved", "closed", "deadline", "ambiguous", "lost"]


async def _release_handles(handles: list[Any], allowance: float = 1.0) -> None:
    """Dispose handles within one shared allowance. A failing or hung dispose is left to the page's own teardown; the
    caller's cancellation still propagates."""
    pending = [handle for handle in handles if handle is not None]
    if not pending or allowance <= 0:
        return
    with contextlib.suppress(Exception):
        async with asyncio.timeout(allowance):
            await asyncio.gather(*(handle.dispose() for handle in pending), return_exceptions=True)


def _is_recaptcha_token(value: str | None) -> bool:
    return bool(value and value.strip() and value.strip().lower() not in {"undefined", "null"})


def _is_trusted_recaptcha_challenge_url(frame_url: str | None) -> bool:
    if not frame_url:
        return False
    try:
        parsed = urlparse(frame_url)
    except ValueError:
        return False
    hostname = (parsed.hostname or "").lower()
    return (
        parsed.scheme == "https" and hostname in _RECAPTCHA_ANCHOR_HOSTS and parsed.path in _RECAPTCHA_CHALLENGE_PATHS
    )


def _trusted_recaptcha_checkbox_count(page: Page | RecordingPage) -> int | None:
    """Trusted checkbox anchors on the page; None when the frames cannot be listed. An invisible or score widget's
    anchor (``size=invisible``) has no checkbox for a click to open a challenge from, so it is not counted."""
    try:
        return sum(
            1
            for frame in page.frames
            if _is_trusted_recaptcha_anchor_url(frame.url)
            and parse_qs(urlparse(frame.url).query).get("size") != ["invisible"]
        )
    except Exception:
        return None


async def _owned_recaptcha_response_field(anchor_frame: Frame) -> OwnedField | None:
    """The anchor's own response field with its iframe and widget box, selected in one evaluation; None when the box is
    not the single-anchor, single-field shape Google renders."""
    held: list[Any] = []
    try:
        async with asyncio.timeout(1.0):
            held.append(await anchor_frame.frame_element())
            selected = await held[0].evaluate_handle(_OWNED_RESPONSE_FIELD_JS)
            held.append(selected)
            properties = await selected.get_properties()
            held.extend(properties.values())
        parts = [properties.get(key) for key in ("0", "1", "2")]
        field, iframe, box = (part.as_element() if part is not None else None for part in parts)
        if field is None or iframe is None or box is None:
            return None
        await _release_handles(
            [handle for handle in held if handle is not field and handle is not iframe and handle is not box]
        )
        # Nothing awaits between dropping these references and returning, so a cancellation cannot strand the owner.
        held = []
        return field, iframe, box
    except Exception:
        return None
    finally:
        if held:
            await _release_handles(held)


async def _owned_field_value(owned: OwnedField) -> str | None:
    """The field's value while the same field, anchor iframe and widget box keep the relation they were taken in, at
    the moment of the read; None when that cannot be confirmed."""
    field, iframe, box = owned
    try:
        async with asyncio.timeout(1):
            value = await field.evaluate(_OWNED_FIELD_VALUE_JS, [iframe, box])
    except Exception:
        return None
    return value if isinstance(value, str) else None


async def _recaptcha_challenge_visible(page: Page | RecordingPage) -> bool | None:
    """Whether a trusted image-challenge frame is on screen; None when the probe could not finish, which is not
    the same as closed."""
    elements: list[ElementHandle] = []
    try:
        try:
            viewport = page.viewport_size
        except Exception:
            viewport = None
        viewport = viewport or {"width": settings.BROWSER_WIDTH, "height": settings.BROWSER_HEIGHT}
        async with asyncio.timeout(1.0):
            for frame in page.frames:
                if not _is_trusted_recaptcha_challenge_url(frame.url):
                    continue
                element = await frame.frame_element()
                elements.append(element)
                if await element.is_visible() and _intersects_viewport(await element.bounding_box(), viewport):
                    return True
        return False
    except Exception:
        return None
    finally:
        await _release_handles(elements)


async def _anchor_checked(anchor: ElementHandle | Locator) -> bool | None:
    try:
        async with asyncio.timeout(1.0):
            return await anchor.get_attribute("aria-checked") == "true"
    except Exception:
        return None


async def _await_owned_challenge(
    page: Page | RecordingPage,
    *,
    frame: Frame,
    anchor: ElementHandle,
    field: OwnedField | None,
    baseline: str | None,
    url_before_click: str,
    deadline: float,
) -> OwnedChallengeOutcome | None:
    """Wait on the image challenge the anchor click opened until it completes, closes, loses its owner or the solve
    deadline passes; None when no challenge is open. Solved needs a fresh value in the anchor's own field plus the
    anchor checked or the challenge confirmed gone, plus the deployment's completion confirmation."""
    visible = await _recaptcha_challenge_visible(page)
    if visible is False:
        if field is not None and baseline is not None:
            value = await _owned_field_value(field)
            if (
                _is_recaptcha_token(value)
                and value != baseline
                and await app.AGENT_FUNCTION.is_captcha_solver_completion_confirmed(page, default_result=True)
            ):
                return "solved"
        return None
    if field is None or baseline is None or _trusted_recaptcha_checkbox_count(page) != 1:
        return "ambiguous"
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return "deadline"
    closed_reads = 0
    window = asyncio.timeout(remaining)
    try:
        async with window:
            while True:
                if frame.is_detached():
                    url_now = urlparse(page.url)._replace(fragment="").geturl()
                    return "solved" if url_now != url_before_click else "lost"
                if _trusted_recaptcha_checkbox_count(page) != 1:
                    return "ambiguous"
                value = await _owned_field_value(field)
                if value is None:
                    return "lost"
                visible = await _recaptcha_challenge_visible(page)
                fresh = _is_recaptcha_token(value) and value != baseline
                if (
                    fresh
                    and (visible is False or await _anchor_checked(anchor) is True)
                    and await app.AGENT_FUNCTION.is_captcha_solver_completion_confirmed(page, default_result=True)
                ):
                    return "solved"
                # A challenge can hide a moment before its token lands, so closed takes two reads in a row.
                closed_reads = closed_reads + 1 if visible is False and not fresh else 0
                if closed_reads >= 2:
                    return "closed"
                await asyncio.sleep(_VENDOR_CLEAR_POLL_SECONDS)
    except TimeoutError:
        if window.expired():
            return "deadline"
        raise


CAPTCHA_IMAGE_TAGS = ("img", "svg", "canvas")
# Each read ships one element's screenshot to a paid OCR vendor, so every caller caps reads per task or block.
# v1 averages about three reads per run on image-captcha forms.
MAX_IMAGE_CAPTCHA_READS = 8


async def resolve_captcha_image(target: Any) -> Any | None:
    """``target`` when it is an image, else its single descendant image; None when it holds no single image.

    ``target`` is a Playwright locator or the CodeBlock recorder's proxy of one."""
    tag = await target.evaluate("el => el.tagName.toLowerCase()", timeout=settings.BROWSER_ACTION_TIMEOUT_MS)
    if tag in CAPTCHA_IMAGE_TAGS:
        return target
    inner = target.locator(", ".join(CAPTCHA_IMAGE_TAGS))
    return inner.first if await inner.count() == 1 else None


async def solve_challenge_ladder(
    page: Page | RecordingPage,
    *,
    organization_id: str | None = None,
    workflow_run_id: str | None = None,
    browser_session_id: str | None = None,
    probe_child_frames: bool = False,
    click: ChallengeClick | None = None,
    click_handle: ChallengeHandleClick | None = None,
) -> bool:
    """``solve_challenge`` as a bool: True when solved, False when no challenge is on the page, and
    CaptchaChallengeUnsolvedError when one is present but unsolved or unsupported."""
    outcome = await solve_challenge(
        page,
        organization_id=organization_id,
        workflow_run_id=workflow_run_id,
        browser_session_id=browser_session_id,
        probe_child_frames=probe_child_frames,
        click=click,
        click_handle=click_handle,
    )
    if outcome.status in (ChallengeStatus.UNSOLVED, ChallengeStatus.UNSUPPORTED):
        raise CaptchaChallengeUnsolvedError("CAPTCHA could not be solved.")
    return outcome.status is ChallengeStatus.SOLVED


async def solve_challenge(
    page: Page | RecordingPage,
    *,
    organization_id: str | None = None,
    workflow_run_id: str | None = None,
    browser_session_id: str | None = None,
    probe_child_frames: bool = False,
    click: ChallengeClick | None = None,
    click_handle: ChallengeHandleClick | None = None,
    report_no_target: bool = False,
    describe_no_target: bool = False,
) -> ChallengeOutcome:
    """Solve a detected challenge inside one captcha-solver lifecycle scope and report what happened. A vendor page
    goes only to its handler and counts as cleared only when a fresh probe finds neither the vendor nor a widget.
    ``report_no_target`` records an extension check that found a challenge with nothing on screen to act on as
    ``extension:no_target``, which is not an act, instead of ``extension:not_solved``; ``describe_no_target`` records it
    as ``extension:no_target_spent``, an act that still says nothing was on screen."""
    async with app.AGENT_FUNCTION.captcha_solver_lifecycle_scope(page):
        start = time.monotonic()
        log = _SolveLog()
        try:
            vendor = await _detect_vendor_challenge_retrying(page)
            vendor_read = True
        except NotImplementedError:
            vendor, vendor_read = None, False
        except Exception as exc:
            LOG.info("CAPTCHA vendor probe did not complete", arm="vendor_handler", error_type=type(exc).__name__)
            log.miss("vendor_probe")
            vendor, vendor_read = None, False
        routed = vendor.value if vendor is not None else None
        if vendor is not None:
            vendor_state: ChallengePageState
            try:
                async with asyncio.timeout(_LADDER_BUDGET_SECONDS - (time.monotonic() - start)):
                    await app.AGENT_FUNCTION.run_vendor_challenge_handler(page, vendor)
                    vendor_state = await _await_vendor_clear(page)
            except Exception as exc:
                LOG.info(
                    "CAPTCHA vendor recheck did not complete",
                    arm="vendor_handler",
                    vendor=routed,
                    error_type=type(exc).__name__,
                )
                vendor_state = "not_rechecked"
            LOG.info("CAPTCHA vendor handler finished", arm="vendor_handler", vendor=routed, page_state=vendor_state)
            log.record("vendor_handler", vendor_state)
            log.handler_vendor = routed
            if vendor_state != "clear":
                return log.outcome(ChallengeStatus.UNSOLVED, routed, "vendor_handler", vendor_state)

        try:
            # The arms are each bounded to fit the budget from ``start``; a vendor handler that spent most of it
            # would otherwise let the remaining unclamped probes and arms run past the caller's ceiling.
            async with asyncio.timeout(_LADDER_BUDGET_SECONDS - (time.monotonic() - start)):
                solved = await _solve_challenge_ladder_impl(
                    page,
                    start=start,
                    log=log,
                    organization_id=organization_id,
                    workflow_run_id=workflow_run_id,
                    browser_session_id=browser_session_id,
                    probe_child_frames=probe_child_frames,
                    click=click or _click_directly,
                    click_handle=click_handle or _click_directly,
                    report_no_target=report_no_target,
                    describe_no_target=describe_no_target,
                )
        except TimeoutError:
            LOG.info("CAPTCHA ladder stopped at its budget", arm="ladder")
            log.miss("ladder")
            return log.outcome(ChallengeStatus.UNSOLVED)
        except CaptchaChallengeUnsolvedError:
            frames = await _rendered_frames(page, log)
            seen = frames.vendor if frames else None
            if seen in _UNSUPPORTED_FRAME_VENDORS:
                return log.outcome(ChallengeStatus.UNSUPPORTED, seen, page_state="challenged", frames=frames)
            return log.outcome(ChallengeStatus.UNSOLVED, seen, frames=frames)
        if solved is not None:
            arm, recaptcha_target = solved
            return log.outcome(ChallengeStatus.SOLVED, arm=arm, recaptcha_target=recaptcha_target)
        frames = await _rendered_frames(page, log)
        if log.landed_on is not None:
            # Neither the vendor probe nor a solver has looked at the page that is there now.
            return log.outcome(ChallengeStatus.ABSENT, frames.vendor if frames else None, frames=frames)
        seen = frames.vendor if frames else None
        if seen is not None:
            status = ChallengeStatus.UNSUPPORTED if seen in _UNSUPPORTED_FRAME_VENDORS else ChallengeStatus.UNSOLVED
            return log.outcome(status, seen, page_state="challenged", frames=frames)
        if vendor is not None:
            return log.outcome(ChallengeStatus.SOLVED, routed, "vendor_handler", "clear")
        return log.outcome(
            ChallengeStatus.ABSENT,
            # A page that moved on during a solver's look is not the one the vendor probe read.
            page_state="clear" if vendor_read and "arm_probe" not in log.unread else "not_rechecked",
            frames=frames,
        )


async def _detect_vendor_challenge(page: Page | RecordingPage) -> ChallengeVendor | None:
    async with asyncio.timeout(_VENDOR_PROBE_TIMEOUT_SECONDS):
        return await app.AGENT_FUNCTION.detect_vendor_challenge(page)


async def _detect_vendor_challenge_retrying(page: Page | RecordingPage) -> ChallengeVendor | None:
    try:
        return await _detect_vendor_challenge(page)
    except NotImplementedError:
        raise
    except Exception as exc:
        LOG.info("CAPTCHA vendor probe failed; retrying once", arm="vendor_handler", error_type=type(exc).__name__)
    return await _detect_vendor_challenge(page)


async def _await_vendor_clear(page: Page | RecordingPage) -> ChallengePageState:
    """Poll the vendor probe until two reads in a row are clear or the wait ends. A vendor may reload some time after
    a passed hold, and a fresh block page's challenge element is empty until its script fills it, so one clear read
    is not enough; a probe that fails mid-navigation reads as not yet."""
    state: ChallengePageState = "not_rechecked"
    clear_reads = 0
    deadline = time.monotonic() + _VENDOR_CLEAR_WAIT_SECONDS
    while True:
        with contextlib.suppress(PlaywrightError):
            await page.wait_for_load_state("load", timeout=_VENDOR_SETTLE_TIMEOUT_MS)
        try:
            if await _detect_vendor_challenge(page) is None:
                clear_reads += 1
                if clear_reads == 2:
                    return "clear"
            else:
                clear_reads = 0
                state = "challenged"
        except Exception as exc:
            clear_reads = 0
            state = "not_rechecked"
            LOG.info("CAPTCHA vendor recheck read failed", arm="vendor_handler", error_type=type(exc).__name__)
        if time.monotonic() >= deadline and clear_reads == 0:
            return state
        await asyncio.sleep(_VENDOR_CLEAR_POLL_SECONDS)


def _child_frames(page: Page | RecordingPage, *, beside_cloudflare: bool) -> list[Frame]:
    """With ``beside_cloudflare``, without the Cloudflare widgets' frames and the ones that hold them."""
    widgets = [frame for frame in page.frames if beside_cloudflare and _matches_cloudflare_challenge_host(frame.url)]
    left_out = [*widgets, *(widget.parent_frame for widget in widgets)]
    return [frame for frame in page.frames if frame.parent_frame is not None and frame not in left_out]


async def _rendered_frames(page: Page | RecordingPage, log: _SolveLog) -> ChallengeFrameReading | None:
    try:
        frames = _child_frames(page, beside_cloudflare=_PASSED_BY_ITSELF in log.attempts)
    except Exception:
        LOG.info("CAPTCHA rendered-frame read could not enumerate frames", arm="ladder", exc_info=True)
        log.miss("frame_list")
        return None
    return await challenge_frame_reading(
        frames, matches_custom_hcaptcha=app.AGENT_FUNCTION.is_custom_hosted_hcaptcha_frame_url
    )


async def _captchas_beside_cloudflare(page: Page | RecordingPage, log: _SolveLog) -> tuple[str, ...]:
    """The captchas beside a Cloudflare widget that has passed: a checkbox in the page that the ladder tried, and the
    ones in other frames."""
    found = []
    if any(attempt.startswith("dom_checkbox") for attempt in log.attempts) and await _has_presented_match(
        page.locator(_CAPTCHA_CHECKBOX_SELECTOR), None
    ):
        found.append("a captcha checkbox")
    frames = _child_frames(page, beside_cloudflare=True)
    in_frames = await asyncio.gather(*(_captcha_in(frame) for frame in frames))
    # The page can move on after the pass, and its frames go with it.
    found += [captcha for frame, captcha in zip(frames, in_frames, strict=True) if captcha and not frame.is_detached()]
    return tuple(dict.fromkeys(found))


async def _captcha_in(frame: Frame) -> str | None:
    """A reCAPTCHA that is not hidden and more than a passive badge, with its state, or a vendor's frame that is on
    screen or was not measured."""
    if _is_trusted_recaptcha_anchor_url(frame.url) and not is_passive_recaptcha_badge(frame.url):
        # The on-screen measurement below would also leave out a reCAPTCHA below the fold, which is still open.
        with contextlib.suppress(Exception):
            async with asyncio.timeout(1.0):
                if not await (await frame.frame_element()).is_visible():
                    return None
        return _RECAPTCHA_STATES[await _anchor_checked(frame.locator("#recaptcha-anchor"))]
    reading = await challenge_frame_reading([frame])
    if reading.vendor is not None:
        return f"a captcha frame ('{reading.vendor}')"
    return "possibly a captcha frame that could not be measured" if reading.unmeasured else None


async def _click_directly(target: Locator | ElementHandle) -> None:
    await target.click()


async def _challenge_presented(page: Page | RecordingPage, probe_child_frames: bool, log: _SolveLog) -> bool:
    # A challenge nested in a child frame only widens this presence check: the ladder's DOM-checkbox arm
    # clicks through a page-level locator and can never drive a nested checkbox.
    return (
        await _has_presented_match(page.locator(_CAPTCHA_CHECKBOX_SELECTOR), None, log=log)
        # No viewport at page level: a marker below the fold of a long form is still a challenge.
        or await _has_presented_match(page.locator(_CAPTCHA_MARKER_SELECTOR), None, log=log)
        or await _visible_child_frame_match(
            page,
            f"{_CAPTCHA_CHECKBOX_SELECTOR}, {_CAPTCHA_MARKER_SELECTOR}" if probe_child_frames else None,
            challenge_frames=True,
            log=log,
        )
    )


async def _solve_challenge_ladder_impl(
    page: Page | RecordingPage,
    *,
    start: float,
    log: _SolveLog,
    organization_id: str | None = None,
    workflow_run_id: str | None = None,
    browser_session_id: str | None = None,
    probe_child_frames: bool = False,
    click: ChallengeClick = _click_directly,
    click_handle: ChallengeHandleClick = _click_directly,
    report_no_target: bool = False,
    describe_no_target: bool = False,
) -> tuple[ChallengeArm, RecaptchaTarget | None] | None:
    """The arm that solved a detected widget and, for the anchor arm, the variant of the widget it clicked; None when
    the cheap probes find none and no solver is called, or when the challenge left before a solver acted. Raises
    CaptchaChallengeUnsolvedError when no arm, each clamped to the budget left since ``start``, clears it."""
    if not await _challenge_presented(page, probe_child_frames, log):
        return None

    checkbox = page.locator(_CAPTCHA_CHECKBOX_SELECTOR)
    if await _bounded_locator_count(checkbox, log) == 1:
        candidate = checkbox.first
        checkbox_clicked = False
        try:
            if await candidate.is_visible() and await candidate.is_enabled():
                log.start("dom_checkbox")
                await click(candidate)
                checkbox_clicked = True
                await page.wait_for_timeout(100)
                if await candidate.is_checked() or await _bounded_locator_count(checkbox) == 0:
                    continuation = page.locator(_CAPTCHA_CONTINUE_SELECTOR)
                    if await _bounded_locator_count(continuation) == 1:
                        continuation_candidate = continuation.first
                        if await continuation_candidate.is_visible() and await continuation_candidate.is_enabled():
                            await click(continuation_candidate)
                            await page.wait_for_timeout(100)
                            if await _bounded_locator_count(checkbox) == 0:
                                log.end("solved")
                                return "dom_checkbox", None
                    else:
                        # Checkbox challenges commonly complete on the checkbox
                        # interaction itself and expose no associated continuation.
                        log.end("solved")
                        return "dom_checkbox", None
                log.end("not_solved")
        except Exception as exc:
            log.fail(exc, clicked=checkbox_clicked)
            LOG.info("CAPTCHA checkbox arm did not solve", arm="dom_checkbox")

    anchor_clicked = False
    anchor_left_token = False
    solver_active = False
    owned_field: OwnedField | None = None
    owned_baseline: str | None = None
    owned_anchor: tuple[Frame, ElementHandle, str, RecaptchaTarget | None] | None = None
    anchor_verdict = "not_solved"
    clicked_state_unknown = False
    anchor_handles: list[ElementHandle] = []
    try:
        # A page-level locator cannot cross into reCAPTCHA's anchor iframe. Click the checkbox in-frame.
        try:
            async with asyncio.timeout(_RECAPTCHA_ANCHOR_ARM_TIMEOUT_SECONDS):
                for frame in page.frames:
                    if not _is_trusted_recaptcha_anchor_url(frame.url):
                        continue
                    anchor = frame.locator("#recaptcha-anchor")
                    if await _bounded_locator_count(anchor, log) != 1:
                        continue
                    candidate = await anchor.first.element_handle()
                    if candidate is not None:
                        anchor_handles.append(candidate)
                    if candidate is None or not (await candidate.is_visible()):
                        continue
                    # The handle is bound to the validated document. If the frame navigates after this
                    # re-check, Playwright detaches the handle instead of clicking the replacement page.
                    if not _is_trusted_recaptcha_anchor_url(frame.url):
                        continue
                    token_scope = frame.parent_frame or page
                    target = recaptcha_anchor_target(frame.url)
                    token_was_populated = await _recaptcha_token_populated(token_scope)
                    if await candidate.get_attribute("aria-checked") == "true":
                        break
                    solver_active = await app.AGENT_FUNCTION.recaptcha_challenge_solver_active(page)
                    if solver_active:
                        owned_field = await _owned_recaptcha_response_field(frame)
                        if owned_field is not None:
                            owned_baseline = await _owned_field_value(owned_field)
                    page_url_before_click = urlparse(page.url)._replace(fragment="").geturl()
                    log.start("recaptcha_anchor_frame")
                    await click_handle(candidate)
                    anchor_clicked = True
                    owned_anchor = (frame, candidate, page_url_before_click, target)
                    LOG.info("CAPTCHA anchor frame clicked", arm="recaptcha_anchor_frame")
                    await page.wait_for_timeout(_RECAPTCHA_ANCHOR_SETTLE_MS)
                    if (
                        frame.is_detached()
                        and urlparse(page.url)._replace(fragment="").geturl() != page_url_before_click
                    ):
                        LOG.info("CAPTCHA anchor frame solved after navigation", arm="recaptcha_anchor_frame")
                        log.end("solved")
                        return "recaptcha_anchor_frame", target
                    token_is_populated = await _recaptcha_token_populated(token_scope)
                    checked = await candidate.get_attribute("aria-checked") == "true"
                    if (
                        checked
                        and token_was_populated is False
                        and token_is_populated is True
                        and await app.AGENT_FUNCTION.is_captcha_solver_completion_confirmed(page, default_result=True)
                    ):
                        LOG.info("CAPTCHA anchor frame solved", arm="recaptcha_anchor_frame")
                        log.end("solved")
                        return "recaptcha_anchor_frame", target
                    token_unknown = token_is_populated is None or (
                        token_is_populated is True and token_was_populated is not False
                    )
                    anchor_verdict = "unconfirmed" if checked and token_unknown else "not_solved"
                    # An inconclusive baseline fails the test above even when the click earned a token,
                    # so read the widget rather than the verdict before deciding a reset is free.
                    anchor_left_token = token_is_populated is True
                    break
        except Exception as exc:
            LOG.info("CAPTCHA anchor frame arm did not solve", arm="recaptcha_anchor_frame")
            if anchor_clicked and solver_active:
                # The click already ran and what it opened was not read, so the owned wait reads it; nothing may
                # reset it or race it on the strength of an unread state.
                timed_out = isinstance(exc, (TimeoutError, PlaywrightTimeoutError))
                anchor_verdict = "timed_out_after_click" if timed_out else "raised_after_click"
                clicked_state_unknown = True
            else:
                log.fail(exc, clicked=anchor_clicked)
                owned_anchor = None

        if owned_anchor is not None:
            outcome = None
            if solver_active:
                # A challenge the click opened is the solve in progress while a deployment solver works it, so the
                # arm waits for its outcome instead of reading the settle as failure and resetting it. Freshness is
                # judged on the anchor's own field, so a token already on the page neither ends nor skips the wait.
                anchor_frame, anchor_handle, url_before_click, anchor_target = owned_anchor
                outcome = await _await_owned_challenge(
                    page,
                    frame=anchor_frame,
                    anchor=anchor_handle,
                    field=owned_field,
                    baseline=owned_baseline,
                    url_before_click=url_before_click,
                    deadline=start + _OWNED_CHALLENGE_WAIT_SECONDS,
                )
                if outcome == "solved":
                    LOG.info("CAPTCHA anchor frame challenge solved", arm="recaptcha_anchor_frame")
                    log.end("solved")
                    return "recaptcha_anchor_frame", anchor_target
            if outcome == "deadline" and owned_field is not None:
                # The solver's window ended with its challenge open. The reset below needs this widget's own field
                # readable and empty; an unreadable or detached field stops here, and a value in it is never reset.
                value = await _owned_field_value(owned_field)
                if value is None:
                    outcome = "lost"
                elif value:
                    anchor_left_token = True
            if outcome in ("ambiguous", "lost"):
                # The live challenge cannot be tied to this widget, so no reset and no other arm may touch it.
                log.end(f"{outcome}_after_click")
                LOG.info("CAPTCHA anchor frame challenge left untouched", arm="recaptcha_anchor_frame", outcome=outcome)
                raise CaptchaChallengeUnsolvedError("CAPTCHA could not be solved.")
            log.end(anchor_verdict)
            if clicked_state_unknown:
                # No challenge is open now, but the click's result was never read: continue to the reset and other
                # arms only once the widget's own field is confirmed empty.
                value = await _owned_field_value(owned_field) if owned_field is not None else None
                if value is None or _is_recaptcha_token(value):
                    LOG.info("CAPTCHA anchor frame left untouched after an unread click", arm="recaptcha_anchor_frame")
                    raise CaptchaChallengeUnsolvedError("CAPTCHA could not be solved.")
    finally:
        await _release_handles(
            [*(owned_field or ()), *anchor_handles], min(1.0, start + _LADDER_BUDGET_SECONDS - time.monotonic())
        )

    # Clicking the anchor escalates to an image challenge whose overlay covers the page and
    # outlives the arm, so every later click lands on it instead of the form. Resetting is the only
    # thing that closes it (Escape does not), and it is skipped when the click left a token behind,
    # because a reset discards one.
    if anchor_clicked and not anchor_left_token:
        # The settle window is approximate and the reset is destructive, so look once more: a solve
        # that landed just past it would otherwise be discarded and escalated all over again.
        anchor_left_token = await _recaptcha_token_populated(page) is True
    if anchor_clicked and not anchor_left_token:
        try:
            async with asyncio.timeout(_WIDGET_RESET_TIMEOUT_SECONDS):
                await page.evaluate(
                    "() => { const g = window.grecaptcha;"
                    " const api = g && g.enterprise && g.enterprise.reset ? g.enterprise : g;"
                    " if (api && api.reset) api.reset(); }"
                )
        except Exception:
            LOG.info("CAPTCHA widget reset did not run", arm="recaptcha_anchor_frame")

    hcaptcha_present = await _bounded_locator_count(page.locator(_HCAPTCHA_MARKER_SELECTOR)) > 0 or (
        probe_child_frames and await _visible_child_frame_match(page, _HCAPTCHA_MARKER_SELECTOR)
    )
    default_extension_timeout = _HCAPTCHA_ARM_TIMEOUT_SECONDS if hcaptcha_present else _EXTENSION_ARM_TIMEOUT_SECONDS
    # Resolved inside the already-entered lifecycle scope so a deployment can widen this arm for a solver
    # it armed on scope entry, instead of cutting a slow legitimate solve at the generic bound.
    extension_timeout = min(
        app.AGENT_FUNCTION.resolve_captcha_solver_extension_timeout(page, default_extension_timeout),
        _LADDER_BUDGET_SECONDS - (time.monotonic() - start),
    )
    extension_unread = False
    if extension_timeout <= 0:
        LOG.info("CAPTCHA extension arm skipped: ladder budget exhausted", arm="extension")
    else:
        log.start("extension")
        try:
            budget_end = asyncio.get_running_loop().time() + _LADDER_BUDGET_SECONDS - (time.monotonic() - start)
            async with asyncio.timeout(extension_timeout) as arm_timeout:
                check = await app.AGENT_FUNCTION.solver_extension_check(
                    page, time_limit=SolverTimeLimit(arm_timeout, latest=budget_end)
                )
            if check is not None:
                log.turnstiles = check.turnstiles
            if check is None:
                log.drop("extension")
            elif check.found and check.solved:
                log.extension_label = check.label
                another_open = False
                if check.passed_by_itself is not None:
                    log.other_captchas = await _captchas_beside_cloudflare(page, log)
                if check.passed_by_itself:
                    # A reCAPTCHA can show checked after a click of ours that earned no confirmed token.
                    another_open = log.clicked_checkbox or not {_CHECKED_RECAPTCHA}.issuperset(log.other_captchas)
                if not another_open:
                    log.end("solved")
                    return "extension", None
                log.end("passed_by_itself")
            elif check.unfinished and check.found:
                log.extension_label = check.label
                log.end("challenge_remains")
            elif check.unfinished:
                log.drop("extension")
                log.miss("arm_probe")
                if check.landed_on is not None:
                    after_click = check.landed_on.after_click or log.clicked_checkbox
                    log.landed_on = replace(check.landed_on, after_click=after_click)
                    return None
                extension_unread = True
            else:
                log.extension_label = check.label
                result = "not_solved" if check.found else "found_none"
                if check.found and check.target_on_screen is False:
                    LOG.info(
                        "CAPTCHA extension found a challenge with nothing on screen to act on",
                        arm="extension",
                        label=check.label,
                        reported=report_no_target,
                    )
                    if report_no_target:
                        result = "no_target"
                    elif describe_no_target:
                        result = "no_target_spent"
                log.end(result)
        except CaptchaSolveError as exc:
            # A deployment's extension raises this when a challenge it found outlived its wait.
            log.turnstiles = exc.turnstiles
            log.end("timed_out")
            LOG.info("CAPTCHA extension arm gave up on a challenge", arm="extension", error_type=type(exc).__name__)
        except Exception as exc:
            log.fail(exc)
            LOG.info("CAPTCHA extension arm did not solve", arm="extension", error_type=type(exc).__name__)

    recaptcha_present = await _bounded_locator_count(page.locator(_RECAPTCHA_MARKER_SELECTOR), log) > 0
    if not recaptcha_present and probe_child_frames:
        recaptcha_present = await _same_origin_frame_has_recaptcha(page, log)
        if recaptcha_present:
            LOG.info("CAPTCHA token arm gate matched a same-origin child frame", arm="token")
    if recaptcha_present:
        remaining = _LADDER_BUDGET_SECONDS - (time.monotonic() - start)
        token_timeout = min(_TOKEN_ARM_TIMEOUT_SECONDS, remaining)
        if token_timeout <= 0:
            LOG.info("CAPTCHA token arm skipped: ladder budget exhausted", arm="token")
        else:
            log.start("recaptcha_service")
            try:
                async with asyncio.timeout(token_timeout):
                    token_solved = await app.AGENT_FUNCTION.solve_recaptcha_token(
                        page,
                        organization_id=organization_id,
                        workflow_run_id=workflow_run_id,
                        browser_session_id=browser_session_id,
                    )
                if token_solved:
                    log.end("solved")
                    log.other_captchas = tuple(
                        each for each in log.other_captchas if each not in _RECAPTCHA_STATES.values()
                    )
                    return "token", None
                log.end("not_solved" if token_solved is False else "skipped")
            except Exception as exc:
                log.fail(exc)
                LOG.info("CAPTCHA token arm did not solve", arm="token")

    if extension_unread and _NO_OP_ATTEMPTS.issuperset(log.attempts):
        # A page that could not be read was often moving on, and its challenge went with it.
        now = await app.AGENT_FUNCTION.page_after_challenge(page)
        if now is not None and now.landed_on is not None:
            log.landed_on = now.landed_on
            return None
        if now is not None and now.found:
            log.extension_label = now.label
            log.record("extension", "challenge_remains")
        elif now is not None:
            log.miss("document")
    raise CaptchaChallengeUnsolvedError("CAPTCHA could not be solved.")

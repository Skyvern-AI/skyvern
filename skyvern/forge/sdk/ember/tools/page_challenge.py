from __future__ import annotations

import asyncio
from typing import Any

import structlog
from playwright.async_api import Page

from skyvern.constants import EMBER_ANTIBOT_CLIENT
from skyvern.forge import app
from skyvern.forge.sdk.ember import demonstration_recorder
from skyvern.forge.sdk.ember.build_test_connect_failure import BuildTestConnectFailure
from skyvern.forge.sdk.ember.context import FRESH_BROWSER_TOOL_NAME
from skyvern.forge.sdk.ember.runtime import (
    AgentContext,
    BrowserSessionReplacement,
    EmberBrowserSessionUnavailable,
    _browser_session_acquisition_failure_result,
    replace_browser_session,
)
from skyvern.forge.sdk.streaming.user_control import user_controls_browser_session
from skyvern.forge.sdk.workflow.models.block import CodeBlockCaptchaError, _code_block_solve_captcha_builtin
from skyvern.webeye.utils.captcha_solver import MAX_IMAGE_CAPTCHA_READS, ChallengeStatus, solve_challenge

from ._shared import browser_is_lost, on_working_page
from .banned_blocks import CAPTCHA_IMAGE_ELEMENTS

LOG = structlog.get_logger()

SOLVE_TOOL_NAME = "solve_page_challenge"
# The detail reaches chat text, which must not name an internal tool.
_SOLVER_SUBJECT = "The challenge solver"

# The ladder bounds its own arms; this is the hard stop above them, matching Task V3's solve_captcha.
SOLVE_CEILING_SECONDS = 120

_FRESH_BROWSER_FACT = "a new browser session with no cookies, storage or challenge history"
_NO_BROWSER = "No browser is open in this chat yet. Navigate to the page first, then solve its challenge."
_NO_PAGE = "This chat's browser has no page open. Navigate to the page first, then solve its challenge."

_OUTCOME_TEXT = {
    "solved": (
        "The solver reported the challenge solved. That is its report, not proof the page moved on: look at "
        "the page again before continuing."
    ),
    "none": "No challenge was detected on the page or its visible frames, so nothing was solved.",
    "unavailable": "Challenge solving is not available for this organization or page, so nothing was attempted.",
}

_IMAGE_OUTCOME_TEXT = {
    "typed": (
        "The image's text was read and typed into the answer field. It is unconfirmed until the page accepts it: "
        "submit, then look at the page again. If the page rejects it, load a new image before reading again."
    ),
    "unsolved": (
        f"Nothing was typed: the image yielded no text, the image selector does not name one {CAPTCHA_IMAGE_ELEMENTS} "
        "(or a container holding exactly one), or the input selector matched no fillable field."
    ),
    "unavailable": "Image OCR is not enabled for this organization, so the image was not read.",
    "read_limit_reached": (
        f"This request has already made {MAX_IMAGE_CAPTCHA_READS} image read attempts, so this one was not read."
    ),
}
_IMAGE_FORM_ARGUMENTS = (
    "Pass both image and input as non-empty selectors for an image CAPTCHA, or neither for a widget."
)


async def solve_page_challenge(
    ctx: AgentContext, *, image: str | None = None, input: str | None = None
) -> dict[str, Any]:
    if (image is None) != (input is None) or any(value is not None and not value.strip() for value in (image, input)):
        return {"ok": False, "error": _IMAGE_FORM_ARGUMENTS}
    session_id = ctx.browser_session_id
    if not session_id:
        return {"ok": False, "error": _NO_BROWSER}

    async def _solve(page: Page) -> dict[str, Any]:
        if image is not None and input is not None:
            result = await _read_image(ctx, page, session_id, image, input)
        else:
            result = await _run_ladder(ctx, page, session_id)
        if result["outcome"] == "unsolved" and browser_is_lost(page):
            raise EmberBrowserSessionUnavailable(session_id)
        # A fresh browser changes whether a site shows a challenge, not whether its image can be read.
        if image is not None:
            return result
        if result["outcome"] == "unsolved":
            ctx.unsolved_page_challenges_by_session_id[session_id] = (
                ctx.unsolved_page_challenges_by_session_id.get(session_id, 0) + 1
            )
        if result["outcome"] in ("unsolved", "unsupported"):
            result["unsolved_challenges_in_this_browser_session"] = ctx.unsolved_page_challenges_by_session_id.get(
                session_id, 0
            )
            if session_id in ctx.browser_session_replacements.values():
                result["fresh_browser_tried_for_this_request"] = True
            else:
                result["untried_in_this_request"] = [f"{FRESH_BROWSER_TOOL_NAME}: {_FRESH_BROWSER_FACT}"]
        return result

    return await on_working_page(ctx, tool_name=SOLVE_TOOL_NAME, no_page_error=_NO_PAGE, act=_solve)


async def _run_ladder(ctx: AgentContext, page: Page, session_id: str) -> dict[str, Any]:
    if not await app.AGENT_FUNCTION.captcha_solving_available(ctx.organization_id, page.url):
        return {"ok": True, "outcome": "unavailable", "detail": _OUTCOME_TEXT["unavailable"]}
    unsolved: dict[str, Any] = {"ok": True, "outcome": "unsolved"}
    try:
        with app.AGENT_FUNCTION.challenge_solve_recording(
            EMBER_ANTIBOT_CLIENT, page=page, organization_id=ctx.organization_id, browser_session_id=session_id
        ) as record:
            async with asyncio.timeout(SOLVE_CEILING_SECONDS):
                challenge = await solve_challenge(
                    page,
                    organization_id=ctx.organization_id,
                    browser_session_id=session_id,
                    probe_child_frames=True,
                )
            record.challenge = challenge
    except TimeoutError:
        return {**unsolved, "timed_out": True, "detail": f"The solver did not finish in {SOLVE_CEILING_SECONDS}s."}
    except Exception:
        LOG.warning("ember solve_page_challenge solver failed", exc_info=True)
        return {**unsolved, "solver_failed": True, "detail": "The solver failed with an internal error."}
    if challenge.check_incomplete:
        outcome, detail = "check_incomplete", challenge.facts(_SOLVER_SUBJECT)
    elif challenge.status is ChallengeStatus.ABSENT:
        outcome, detail = "none", _OUTCOME_TEXT["none"]
    elif challenge.status is ChallengeStatus.SOLVED:
        outcome, detail = "solved", _OUTCOME_TEXT["solved"]
    else:
        outcome, detail = challenge.status.value, challenge.facts(_SOLVER_SUBJECT)
    return {"ok": True, "outcome": outcome, "detail": detail, "challenge": challenge.receipt()}


async def _read_image(ctx: AgentContext, page: Page, session_id: str, image: str, input: str) -> dict[str, Any]:
    if not await app.AGENT_FUNCTION.image_captcha_ocr_enabled(organization_id=ctx.organization_id, url=page.url):
        return {"ok": True, "outcome": "unavailable", "detail": _IMAGE_OUTCOME_TEXT["unavailable"]}
    unsolved: dict[str, Any] = {"ok": True, "outcome": "unsolved", "detail": _IMAGE_OUTCOME_TEXT["unsolved"]}
    # Each read ships a screenshot to a paid OCR vendor, capped per request like a saved block's reads.
    if ctx.image_captcha_reads >= MAX_IMAGE_CAPTCHA_READS:
        return {**unsolved, "read_limit_reached": True, "detail": _IMAGE_OUTCOME_TEXT["read_limit_reached"]}
    ctx.image_captcha_reads += 1
    try:
        # The builtin records into this outer record, so the row names copilot as its client.
        with app.AGENT_FUNCTION.challenge_solve_recording(
            EMBER_ANTIBOT_CLIENT, page=page, organization_id=ctx.organization_id, browser_session_id=session_id
        ):
            async with asyncio.timeout(SOLVE_CEILING_SECONDS):
                await _code_block_solve_captcha_builtin(
                    page, organization_id=ctx.organization_id, browser_session_id=session_id, image=image, input=input
                )
    except CodeBlockCaptchaError:
        return unsolved
    except TimeoutError:
        return {**unsolved, "timed_out": True, "detail": f"The image was not read in {SOLVE_CEILING_SECONDS}s."}
    except Exception:
        LOG.warning("ember solve_page_challenge image read failed", exc_info=True)
        return {**unsolved, "solver_failed": True, "detail": "Reading the image failed with an internal error."}
    return {"ok": True, "outcome": "typed", "detail": _IMAGE_OUTCOME_TEXT["typed"]}


async def studio_browser_in_use(
    ctx: AgentContext,
    browser_session_id: str,
    *,
    check_control: bool = True,
    moving_demonstration_id: str | None = None,
) -> bool:
    """A person holds take-control, demonstrates in it, or a run occupies it. Unreadable counts as in use. The moving
    demonstration follows the replacement, so it counts only while it records."""
    try:
        if check_control and await user_controls_browser_session(ctx.organization_id, browser_session_id):
            return True
        session = await app.PERSISTENT_SESSIONS_MANAGER.get_session(
            session_id=browser_session_id, organization_id=ctx.organization_id
        )
        if session is not None and session.runnable_id:
            return True
        cache = demonstration_recorder.demonstration_cache()
        if cache is None:
            return False
        demonstration = await demonstration_recorder.active_demonstration(
            cache,
            organization_id=ctx.organization_id,
            workflow_permanent_id=ctx.workflow_permanent_id,
            browser_session_id=browser_session_id,
        )
    except Exception:
        LOG.warning("Could not tell whether the studio browser is in use; treating it as in use", exc_info=True)
        return True
    if demonstration is None:
        return False
    demonstration_id, record = demonstration
    return demonstration_id != moving_demonstration_id or record.status != "stopped"


def new_browser_facts(replacement: BrowserSessionReplacement) -> dict[str, Any]:
    facts: dict[str, Any] = {
        "browser_state_lost": (
            "This chat now uses a new browser that starts empty: the old browser's cookies, sign-ins, open tabs "
            "and page are gone."
        ),
        "old_browser_closed": replacement.old_closed,
        "is_studio_browser": replacement.is_studio_browser,
        "studio_browser_kept": replacement.studio_browser_kept,
    }
    if replacement.debug_session_id is not None:
        facts["debug_session_id"] = replacement.debug_session_id
    return facts


async def start_fresh_browser(ctx: AgentContext) -> dict[str, Any]:
    replacement = await replace_browser_session(ctx, studio_browser_in_use=studio_browser_in_use)
    if isinstance(replacement, BuildTestConnectFailure):
        failure = _browser_session_acquisition_failure_result(replacement)
        return {**failure, "previous_browser_kept": True}
    return {"ok": True, **new_browser_facts(replacement)}

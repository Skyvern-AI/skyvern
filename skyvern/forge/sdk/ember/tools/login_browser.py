"""Gives the open browser the fixed IP address of the saved login that is about to sign in."""

from __future__ import annotations

import contextlib
from functools import partial
from http import HTTPStatus
from typing import Any
from uuid import uuid4

import structlog

from skyvern.forge import app
from skyvern.forge.sdk.cache.base import BaseCache
from skyvern.forge.sdk.ember import demonstration_recorder
from skyvern.forge.sdk.ember.ask_user import AskUserArguments, QuestionChoiceInput, QuestionInput, ask_user
from skyvern.forge.sdk.ember.build_test_connect_failure import BuildTestConnectFailure
from skyvern.forge.sdk.ember.context import FRESH_BROWSER_TOOL_NAME, EmberContext, advertises
from skyvern.forge.sdk.ember.credential_resolution import load_credentials
from skyvern.forge.sdk.ember.repair_origin_run import build_test_preview_run
from skyvern.forge.sdk.ember.request_policy import RequestPolicy
from skyvern.forge.sdk.ember.runtime import (
    AgentContext,
    close_browser_session_quietly,
    end_minted_browser_renewals,
    live_working_page,
    replace_browser_session,
    start_browser_driver_release,
    wait_for_driver_releases,
)
from skyvern.forge.sdk.ember.secret_scrub import scrub_secrets_from_text
from skyvern.forge.sdk.ember.streaming_adapter import emit_progress_narration
from skyvern.forge.sdk.ember.turn_origin import TurnOrigin
from skyvern.forge.sdk.schemas.ember import EmberDemonstrationControlRequest, EmberDemonstrationControlResult
from skyvern.forge.sdk.schemas.persistent_browser_sessions import is_external_cdp_session
from skyvern.forge.sdk.streaming.user_control import user_controls_browser_session

from ._shared import _discovery_navigate, _valid_runtime_anchor_url
from .page_challenge import new_browser_facts, studio_browser_in_use

LOG = structlog.get_logger()

_RESTART = "Restart the browser"


async def _open_browser_without_login_ip(ctx: EmberContext, credential_id: str, *, filling: bool) -> str | None:
    """The open browser's session id when it lacks this login's fixed IP address. Records that address, so every
    browser this context starts later has it."""
    if ctx.turn_origin == TurnOrigin.code_block_ai_fallback:
        return None
    try:
        if not await load_credentials(ctx.organization_id, credential_ids=[credential_id]):
            return None
        workflow = ctx.staged_workflow or await app.WORKFLOW_SERVICE.get_workflow_by_permanent_id(
            workflow_permanent_id=ctx.workflow_permanent_id, organization_id=ctx.organization_id
        )
        fixed_ip = await app.WORKFLOW_SERVICE.preview_login_proxy_pin(
            workflow=workflow,
            workflow_run=build_test_preview_run(workflow, ctx.organization_id),
            credential_id=credential_id,
        )
        if fixed_ip is None:
            return None
        if not filling and ctx.login_fixed_ip not in (None, fixed_ip):
            # The login picked before this one still has to sign in, so this one's own fill restarts the browser.
            return None
        session = (
            await app.PERSISTENT_SESSIONS_MANAGER.get_session(ctx.browser_session_id, ctx.organization_id)
            if ctx.browser_session_id
            else None
        )
    except Exception as exc:
        LOG.warning("Could not compare the browser with the login's fixed IP", error_type=type(exc).__name__)
        return None
    ctx.login_fixed_ip = fixed_ip
    if session is None or is_external_cdp_session(session) or session.proxy_session_id == fixed_ip:
        return None
    return ctx.browser_session_id


async def restart_browser_for_login(
    ctx: AgentContext, credential_id: str, tool_call_id: str | None, *, filling: bool = False
) -> dict[str, Any]:
    """Facts for the result of the login tool that is running; empty when the open browser can stay. A fill already
    holds credential_fill_lock."""
    if not isinstance(ctx, EmberContext) or not advertises(ctx, "fill_credential_field"):
        return {}
    # A sibling fill must not sign in while the question is open or before the page has reopened.
    lock: contextlib.AbstractAsyncContextManager[None] = (
        contextlib.nullcontext() if filling else ctx.credential_fill_lock
    )
    async with lock:
        if credential_id in ctx.login_ip_restarts:
            return {}
        old_session_id = await _open_browser_without_login_ip(ctx, credential_id, filling=filling)
        if old_session_id is None:
            return {}
        ctx.login_ip_restarts.add(credential_id)
        facts = await _restart_browser(ctx, old_session_id, tool_call_id or uuid4().hex)
    LOG.info(
        "ember_login_browser_restart",
        credential_id=credential_id,
        restarted=facts["browser_restarted"],
        old_session_id=old_session_id,
        new_session_id=ctx.browser_session_id,
    )
    return facts


async def _restart_browser(ctx: EmberContext, old_session_id: str, tool_call_id: str) -> dict[str, Any]:
    # A browser chosen with use_browser_session is never replaced, so there is nothing to ask about it.
    ask = ctx.running_browser_pin is None and await _person_used_browser(ctx, old_session_id)
    if ask and (kept := await _ask_to_restart(ctx, tool_call_id)):
        return {"browser_restarted": False, "fixed_ip": kept}

    async def in_use(replaced_ctx: AgentContext, session_id: str) -> bool:
        # Someone who first took control while the new browser started has not been asked.
        if not ask and await _person_used_browser(replaced_ctx, session_id):
            return True
        return await studio_browser_in_use(replaced_ctx, session_id, check_control=False)

    page = await live_working_page(ctx)
    url = _valid_runtime_anchor_url(page.url) if page else None
    replacement = await replace_browser_session(ctx, studio_browser_in_use=in_use)
    if isinstance(replacement, BuildTestConnectFailure):
        await _tell_user(
            ctx,
            "I couldn't restart the browser with this login's IP address, so I kept the open one. The website may "
            "block the sign-in.",
        )
        fact = "The restart failed. The open browser still has a different IP address. The user has been told."
        return {"browser_restarted": False, "fixed_ip": fact}
    if replacement.studio_browser_kept is False:
        await _tell_user(ctx, "I restarted the browser with this login's IP address.")
    else:
        await _tell_user(ctx, "I opened a second browser with this login's IP address. Yours stays open.")
    fact = "The browser restarted with this login's IP address. The user has been told."
    if url:
        try:
            reopened = (await _discovery_navigate(ctx, url, wait_until="domcontentloaded")).get("ok")
        except Exception:
            reopened = False
        if reopened:
            fact += " The previous page was opened again, and anything typed on it is gone."
        else:
            fact += " The previous page could not be opened again."
    return {"browser_restarted": True, "fixed_ip": fact, **new_browser_facts(replacement)}


async def _person_used_browser(ctx: AgentContext, session_id: str) -> bool:
    """Whether a person controls this browser or ever did. Unreadable counts as yes."""
    try:
        if await user_controls_browser_session(ctx.organization_id, session_id):
            return True
        row = await app.DATABASE.debug.get_debug_session_by_browser_session_id(
            browser_session_id=session_id, organization_id=ctx.organization_id
        )
    except Exception:
        LOG.warning("Could not tell whether a person used the browser; asking first", exc_info=True)
        return True
    return row is not None and row.user_controlled_at is not None


async def _ask_to_restart(ctx: EmberContext, tool_call_id: str) -> str | None:
    """Why the open browser stays, or None when the person chose the restart."""
    if not advertises(ctx, "ask_user"):
        return "The open browser stayed because a person used it and this turn cannot ask about a restart."
    question = QuestionInput(
        prompt="This login has its own IP address, and this browser uses a different one. The website may block the "
        "sign-in. Restart the browser with the login's address? The page opens again, but you'll have to type and sign "
        "in again.",
        choices=[QuestionChoiceInput(text=_RESTART, recommended=True), QuestionChoiceInput(text="Keep this browser")],
    )
    answer = await ask_user(ctx, AskUserArguments(parts=[question]), tool_call_id)
    part = answer["parts"][0]
    agreed = part["choice"] is not None and part["choice"]["text"] == _RESTART
    words = " ".join(text for text in (part["text"], answer["text"]) if text)
    if agreed and not words:
        return None
    fact = "The user was asked and the open browser stayed, without this login's IP address."
    if words:
        fact += f' They {"chose the restart and " if agreed else ""}wrote "{words}".'
    if agreed and advertises(ctx, FRESH_BROWSER_TOOL_NAME):
        # Their words can take the choice back and a restart cannot be undone, so the model reads them first.
        fact += f" A browser from {FRESH_BROWSER_TOOL_NAME} has that address."
    return scrub_secrets_from_text(ctx, fact)


async def _tell_user(ctx: EmberContext, sentence: str) -> None:
    if ctx.narrator_state is not None:
        await emit_progress_narration(
            narrator_state=ctx.narrator_state,
            stream=ctx.stream,
            progress_text=sentence,
            iteration=ctx.narrator_state.current_iteration,
            client_gone=False,
        )


async def restart_demonstration_for_login(
    cache: BaseCache,
    organization_id: str,
    demonstration_id: str,
    record: demonstration_recorder.DemonstrationRecord,
    credential_id: str,
    *,
    agreed: bool,
) -> EmberDemonstrationControlResult | None:
    """Ask before a recording's browser restarts with this login's fixed IP address, or restart it once the person
    agreed. None when the login can be filled as it is."""
    if record.status != "recording":
        # A recorder that is stopping still fills what is queued, in the browser that it has.
        raise demonstration_recorder.DemonstrationRejection(HTTPStatus.CONFLICT, "Demonstration is not recording")
    ctx = EmberContext(
        organization_id=organization_id,
        workflow_id="",
        workflow_permanent_id=record.workflow_permanent_id,
        workflow_yaml=None,
        browser_session_id=record.browser_session_id,
        stream=demonstration_recorder._NoopStream(),
        request_policy=RequestPolicy(),
    )
    outdated = await _open_browser_without_login_ip(ctx, credential_id, filling=True)
    if agreed and ctx.login_fixed_ip is None:
        # The check failed. Filling now would sign in from the address that the person just declined.
        raise demonstration_recorder.DemonstrationRejection(
            HTTPStatus.SERVICE_UNAVAILABLE, "We couldn't read this login's IP address. Try again."
        )
    if outdated is None:
        return None
    if not agreed:
        return EmberDemonstrationControlResult(seq=0, restart_browser_question=True)
    await demonstration_recorder.append_demonstration_control(
        cache,
        organization_id=organization_id,
        request=EmberDemonstrationControlRequest(demonstration_id=demonstration_id, action="stop"),
        restarting=True,
    )
    stopped = await demonstration_recorder.wait_for_demonstration_stop(cache, organization_id, demonstration_id)
    if stopped is None:
        raise demonstration_recorder.DemonstrationRejection(
            HTTPStatus.CONFLICT, "The recording didn't stop in time. Try again."
        )
    try:
        replacement = await replace_browser_session(
            ctx,
            # The person agreed, and their stopped recording moves along: a run or a new recording keeps the browser.
            studio_browser_in_use=partial(
                studio_browser_in_use, check_control=False, moving_demonstration_id=demonstration_id
            ),
            require_studio=True,
        )
        if isinstance(replacement, BuildTestConnectFailure):
            return EmberDemonstrationControlResult(seq=0, browser_session_id=record.browser_session_id)
        if replacement.debug_session_id is None:
            # The old browser got busy while the new one started, so the recording goes on in the old one.
            if replacement.new_session_id in ctx.minted_browser_sessions:
                await close_browser_session_quietly(organization_id, replacement.new_session_id)
            return EmberDemonstrationControlResult(seq=0, browser_session_id=record.browser_session_id)
        await demonstration_recorder.move_demonstration_to_browser(
            cache,
            organization_id=organization_id,
            demonstration_id=demonstration_id,
            browser_session_id=replacement.new_session_id,
            reopen_url=_valid_runtime_anchor_url(stopped.final_url),
        )
        return EmberDemonstrationControlResult(seq=0, browser_session_id=replacement.new_session_id)
    finally:
        end_minted_browser_renewals(ctx)
        await wait_for_driver_releases(
            [
                start_browser_driver_release(organization_id, attached)
                for attached in ctx.attached_browser_drivers.values()
            ]
        )

"""A running browser this chat switched to: who may use it, whether it can be used now, and its per-turn lease."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import structlog

from skyvern.exceptions import BrowserSessionAlreadyOccupiedError, BrowserSessionOwnershipConflict
from skyvern.forge import app
from skyvern.forge.sdk.ember.context import EmberContext
from skyvern.forge.sdk.ember.runtime import begin_turn_browser_renewal, wait_for_driver_releases
from skyvern.forge.sdk.schemas.ember import EmberChatMessage, EmberChatSender
from skyvern.forge.sdk.schemas.ember_turn_outcome import EmberRunningBrowserSelection
from skyvern.forge.sdk.schemas.persistent_browser_sessions import (
    PersistentBrowserSession,
    is_external_cdp_session,
    unusable_browser_session_error,
)
from skyvern.forge.sdk.services.request_principal import get_request_principal, human_user_id
from skyvern.schemas.browser_session_kind import EMBER_PRESTART_RUNNABLE_TYPE, EMBER_RUNNING_BROWSER_RUNNABLE_TYPE

LOG = structlog.get_logger()

_DETACHED_RELEASES: set[asyncio.Task[None]] = set()


class RunningBrowserState(StrEnum):
    BOUND = "bound"
    UNAVAILABLE = "unavailable"
    BUSY = "busy"
    EXPIRED = "expired"


# One fact for an unknown id and for one this user may not use, so the result cannot tell them apart.
RUNNING_BROWSER_UNUSABLE_FACTS = {
    RunningBrowserState.UNAVAILABLE: (
        "It is not available here: this chat can use only browser sessions the user started themselves, "
        "and this workflow's Studio browser."
    ),
    RunningBrowserState.BUSY: "It is in use by something else right now.",
    RunningBrowserState.EXPIRED: "It is no longer running.",
}


@dataclass(frozen=True)
class RunningBrowserLease:
    session_id: str
    organization_id: str
    runnable_id: str
    generation: str


def latest_running_browser_selection(messages: Sequence[EmberChatMessage]) -> EmberRunningBrowserSelection | None:
    for message in reversed(messages):
        outcome = message.turn_outcome
        if message.sender == EmberChatSender.AI and outcome is not None and outcome.running_browser is not None:
            return outcome.running_browser
    return None


def selected_running_browser_id(messages: Sequence[EmberChatMessage]) -> str | None:
    selection = latest_running_browser_selection(messages)
    return selection.browser_session_id if selection is not None and selection.state == "selected" else None


def _asking_user_id(ctx: EmberContext) -> str | None:
    return human_user_id(get_request_principal(), ctx.organization_id)


async def pin_running_browser(ctx: EmberContext, session_id: str) -> RunningBrowserState:
    """Revalidated for the person asking and leased to this turn, so no other turn or run shares it. When it cannot be
    used, browser tools are refused with the reason rather than given another browser."""
    ctx.running_browser_pin = session_id
    ctx.running_browser_unusable = None
    state = await check_running_browser(
        session_id,
        organization_id=ctx.organization_id,
        workflow_permanent_id=ctx.workflow_permanent_id,
        user_id=_asking_user_id(ctx),
        holder_id=running_browser_lease_holder(ctx),
    )
    if state is RunningBrowserState.BOUND:
        leased = await lease_running_browser(
            session_id, organization_id=ctx.organization_id, holder_id=running_browser_lease_holder(ctx)
        )
        if isinstance(leased, RunningBrowserLease):
            ctx.running_browser_lease_generation = leased.generation
            ctx.browser_session_id = session_id
            LOG.info("ember_running_browser_pinned", session_id=session_id, turn_id=ctx.turn_id)
            await begin_turn_browser_renewal(ctx, session_id)
            return state
        state = leased
    ctx.browser_session_id = None
    ctx.running_browser_unusable = RUNNING_BROWSER_UNUSABLE_FACTS[state]
    LOG.info("ember_running_browser_unusable", session_id=session_id, state=state, turn_id=ctx.turn_id)
    return state


def _take_running_browser_lease(ctx: EmberContext) -> RunningBrowserLease | None:
    pin, generation = ctx.running_browser_pin, ctx.running_browser_lease_generation
    ctx.running_browser_pin = None
    ctx.running_browser_lease_generation = None
    ctx.running_browser_unusable = None
    if pin is None or generation is None:
        return None
    return RunningBrowserLease(pin, ctx.organization_id, running_browser_lease_holder(ctx), generation)


async def _release_taken_lease(lease: RunningBrowserLease | None) -> None:
    # Taken off the context already, so turn-end cleanup no longer sees it: a Stop here must not strand it.
    if lease is not None:
        await asyncio.shield(release_running_browser(lease))


async def use_browser_session(ctx: EmberContext, browser_session_id: str | None) -> dict[str, Any]:
    studio_browser = ctx.studio_browser_session_id
    if browser_session_id is None or browser_session_id == studio_browser:
        previous = _take_running_browser_lease(ctx)
        ctx.browser_session_id = studio_browser
        ctx.running_browser_record = EmberRunningBrowserSelection(state="cleared")
        await _release_taken_lease(previous)
        return {"ok": True, "browser_session_id": studio_browser, "is_studio_browser": True}
    if browser_session_id == ctx.running_browser_pin and ctx.running_browser_lease_generation is not None:
        return {"ok": True, "browser_session_id": browser_session_id, "is_studio_browser": False}
    state = await check_running_browser(
        browser_session_id,
        organization_id=ctx.organization_id,
        workflow_permanent_id=ctx.workflow_permanent_id,
        user_id=_asking_user_id(ctx),
        holder_id=running_browser_lease_holder(ctx),
    )
    if state is RunningBrowserState.BOUND:
        leased = await lease_running_browser(
            browser_session_id, organization_id=ctx.organization_id, holder_id=running_browser_lease_holder(ctx)
        )
        if isinstance(leased, RunningBrowserLease):
            previous = _take_running_browser_lease(ctx)
            ctx.running_browser_pin = browser_session_id
            ctx.running_browser_lease_generation = leased.generation
            ctx.browser_session_id = browser_session_id
            ctx.running_browser_record = EmberRunningBrowserSelection(
                state="selected", browser_session_id=browser_session_id
            )
            LOG.info("ember_running_browser_pinned", session_id=browser_session_id, turn_id=ctx.turn_id)
            await _release_taken_lease(previous)
            await begin_turn_browser_renewal(ctx, browser_session_id)
            return {"ok": True, "browser_session_id": browser_session_id, "is_studio_browser": False}
        state = leased
    return {
        "ok": False,
        "state": str(state),
        "error": f"Browser session {browser_session_id} was not used. {RUNNING_BROWSER_UNUSABLE_FACTS[state]}",
        "browser_session_id_in_use": ctx.browser_session_id,
    }


async def list_running_browsers(ctx: EmberContext) -> dict[str, Any]:
    user_id = _asking_user_id(ctx)
    rows = await app.DATABASE.browser_sessions.get_active_persistent_browser_sessions(ctx.organization_id)
    browsers = []
    for row in rows:
        session_id = row.persistent_browser_session_id
        state = await check_running_browser(
            session_id,
            organization_id=ctx.organization_id,
            workflow_permanent_id=ctx.workflow_permanent_id,
            user_id=user_id,
            holder_id=running_browser_lease_holder(ctx),
        )
        if state in (RunningBrowserState.UNAVAILABLE, RunningBrowserState.EXPIRED):
            continue
        browsers.append(
            {
                "browser_session_id": session_id,
                "started_at": row.started_at.isoformat() if row.started_at else None,
                "in_use_by_something_else": state is RunningBrowserState.BUSY and session_id != ctx.running_browser_pin,
                "is_studio_browser": session_id == ctx.studio_browser_session_id,
                "used_by_this_chat": session_id == ctx.browser_session_id,
            }
        )
    return {"ok": True, "browsers": browsers}


async def _user_may_use(
    row: PersistentBrowserSession, *, organization_id: str, workflow_permanent_id: str, user_id: str
) -> bool:
    session_id = row.persistent_browser_session_id
    debug_session = await app.DATABASE.debug.get_debug_session_by_browser_session_id(
        browser_session_id=session_id,
        organization_id=organization_id,
    )
    if debug_session is not None:
        return debug_session.workflow_permanent_id == workflow_permanent_id and debug_session.user_id == user_id
    return (
        row.created_by == user_id
        and row.created_for_workflow_run_id is None
        and row.created_for_workflow_permanent_id is None
        and row.bound_workflow_permanent_id is None
        and row.bound_key is None
        and row.runnable_type != EMBER_PRESTART_RUNNABLE_TYPE
        and not is_external_cdp_session(row)
        and not await app.AGENT_FUNCTION.browser_session_has_external_downloads(session_id)
    )


def _row_is_running(row: PersistentBrowserSession) -> bool:
    if unusable_browser_session_error(row) is not None or row.cdp_unreachable_at is not None:
        return False
    # A manager that can probe its own registry answers liveness at attach, so an unready row is not yet evidence.
    return row.is_browser_ready or app.PERSISTENT_SESSIONS_MANAGER.can_probe_registered_browser_state()


def running_browser_lease_holder(ctx: EmberContext) -> str:
    """Leases are held per chat, so a turn that starts while the chat's previous turn unwinds can take the browser over."""
    return ctx.workflow_copilot_chat_id or ctx.turn_id


def _held_by(row: PersistentBrowserSession, holder_id: str | None) -> bool:
    return (
        holder_id is not None
        and row.runnable_type == EMBER_RUNNING_BROWSER_RUNNABLE_TYPE
        and row.runnable_id == holder_id
        and row.runnable_generation_id is not None
    )


async def check_running_browser(
    session_id: str,
    *,
    organization_id: str,
    workflow_permanent_id: str,
    user_id: str | None,
    holder_id: str | None = None,
) -> RunningBrowserState:
    """Ownership is decided before liveness or occupancy, so busy and expired are only ever told to someone who may
    use the browser."""
    if user_id is None:
        return RunningBrowserState.UNAVAILABLE
    row = await app.DATABASE.browser_sessions.get_persistent_browser_session(session_id, organization_id)
    if row is None or not await _user_may_use(
        row, organization_id=organization_id, workflow_permanent_id=workflow_permanent_id, user_id=user_id
    ):
        return RunningBrowserState.UNAVAILABLE
    if not _row_is_running(row):
        return RunningBrowserState.EXPIRED
    if (row.runnable_id is not None or row.runnable_type is not None) and not _held_by(row, holder_id):
        return RunningBrowserState.BUSY
    return RunningBrowserState.BOUND


async def _take_over_and_begin(session_id: str, organization_id: str, holder_id: str) -> str:
    row = await app.DATABASE.browser_sessions.get_persistent_browser_session(session_id, organization_id)
    if row is not None and row.runnable_generation_id is not None and _held_by(row, holder_id):
        # Released by generation before the new begin: a begin under the same holder can return the held generation,
        # and the earlier turn's own late release must not free this one.
        await release_running_browser(
            RunningBrowserLease(session_id, organization_id, holder_id, row.runnable_generation_id)
        )
    return await app.PERSISTENT_SESSIONS_MANAGER.begin_session(
        browser_session_id=session_id,
        runnable_type=EMBER_RUNNING_BROWSER_RUNNABLE_TYPE,
        runnable_id=holder_id,
        organization_id=organization_id,
    )


async def lease_running_browser(
    session_id: str, *, organization_id: str, holder_id: str
) -> RunningBrowserLease | RunningBrowserState:
    begin = asyncio.ensure_future(_take_over_and_begin(session_id, organization_id, holder_id))
    try:
        generation = await asyncio.shield(begin)
    except asyncio.CancelledError:
        _release_once_begun(begin, session_id=session_id, organization_id=organization_id, holder_id=holder_id)
        raise
    except (BrowserSessionAlreadyOccupiedError, BrowserSessionOwnershipConflict):
        return RunningBrowserState.BUSY
    return RunningBrowserLease(
        session_id=session_id, organization_id=organization_id, runnable_id=holder_id, generation=generation
    )


def _release_once_begun(begin: asyncio.Future[str], *, session_id: str, organization_id: str, holder_id: str) -> None:
    async def _release() -> None:
        try:
            generation = await begin
        except Exception:
            return
        await release_running_browser(
            RunningBrowserLease(
                session_id=session_id, organization_id=organization_id, runnable_id=holder_id, generation=generation
            )
        )

    task = asyncio.ensure_future(_release())
    _DETACHED_RELEASES.add(task)
    task.add_done_callback(_DETACHED_RELEASES.discard)


def start_running_browser_release(
    lease: RunningBrowserLease, after_driver_releases: Sequence[asyncio.Task[None]]
) -> asyncio.Task[None]:
    """A task, so a cancel landing on the turn's exit cannot skip the release."""

    async def _release_after_drivers() -> None:
        await wait_for_driver_releases(after_driver_releases)
        if not all(release.done() for release in after_driver_releases):
            # Released anyway: nothing reaps an Ember turn's lease, and the ended turn issues no more commands.
            LOG.warning("Releasing the running browser lease before its driver detached", session_id=lease.session_id)
        await release_running_browser(lease)

    task = asyncio.ensure_future(_release_after_drivers())
    _DETACHED_RELEASES.add(task)
    task.add_done_callback(_DETACHED_RELEASES.discard)
    return task


async def release_running_browser(lease: RunningBrowserLease) -> bool:
    """Clears only this turn's lease; the browser stays open for its owner."""
    try:
        released = await app.PERSISTENT_SESSIONS_MANAGER.release_browser_session(
            lease.session_id,
            lease.organization_id,
            expected_runnable_id=lease.runnable_id,
            expected_runnable_generation_id=lease.generation,
        )
    except Exception:
        LOG.warning("Could not release the running browser lease", session_id=lease.session_id, exc_info=True)
        return False
    LOG.info("ember_running_browser_released", session_id=lease.session_id, released=released)
    return released

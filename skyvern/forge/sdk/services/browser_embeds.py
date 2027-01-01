import asyncio
import random
from collections.abc import Coroutine
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from functools import partial

import structlog
from fastapi import HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.agent_functions import record_request_audit_event
from skyvern.forge.sdk.db.repositories.browser_embeds import EmbedLimitReached, EmbedTurnedOff
from skyvern.forge.sdk.routes.browser_sessions import create_standalone_browser_session
from skyvern.forge.sdk.schemas.persistent_browser_sessions import API_BROWSER_SESSION_CREATED_BY
from skyvern.forge.sdk.services.audit_events import AuditEvent
from skyvern.forge.sdk.services.org_auth_service import apply_request_org_context
from skyvern.forge.sdk.services.stream_embed_token import (
    BrowserEmbedClaims,
    BrowserEmbedTokenType,
    EmbedPolicy,
    InvalidEmbedToken,
    combined_embed_policy,
    mint_browser_embed_token,
    verify_browser_embed_token,
)
from skyvern.schemas.browser_embeds import (
    BrowserEmbed,
    BrowserEmbedAccess,
    StartBrowserEmbedRequest,
    StoredBrowserEmbed,
)
from skyvern.schemas.browser_session_close import BrowserSessionCloseReason
from skyvern.schemas.browser_sessions import CreateBrowserSessionRequest
from skyvern.webeye.persistent_session_errors import BrowserSessionCreditAdmissionRefusal

LOG = structlog.get_logger()
SWEEP_SECONDS = 60
NO_STORE = {"Cache-Control": "no-store"}
TOO_MANY_REQUESTS = "Too many requests right now. Try again in a minute."
_sweep_task: asyncio.Task[None] | None = None
_closing: set[asyncio.Task[None]] = set()


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": message}, headers=NO_STORE)


def invalid_token() -> HTTPException:
    return _error(401, "invalid_token", "This token is invalid or has expired.")


def _off() -> HTTPException:
    return _error(410, "turned_off", "This browser was turned off.")


async def _verify(
    token: str, kind: BrowserEmbedTokenType, caller: Request | None = None, *, allow_expired: bool = False
) -> tuple[BrowserEmbedClaims, StoredBrowserEmbed]:
    try:
        claims = verify_browser_embed_token(token, kind, allow_expired=allow_expired)
    except InvalidEmbedToken as exc:
        raise invalid_token() from exc
    key = claims.browser_session_id or claims.browser_embed_id
    if not await app.AGENT_FUNCTION.allow_browser_embed_request(key, caller):
        raise _error(429, "too_many_requests", TOO_MANY_REQUESTS)
    embed = await app.DATABASE.browser_embeds.get(claims.browser_embed_id)
    if embed is None or embed.organization_id != claims.organization_id:
        raise invalid_token()
    if embed.turned_off_at is not None or await app.AGENT_FUNCTION.is_organization_closed(embed.organization_id):
        raise _off()
    return claims, embed


def _access(claims: BrowserEmbedClaims, ends_at: datetime, *, resumed: bool) -> BrowserEmbedAccess:
    ids = (claims.organization_id, claims.browser_embed_id, claims.browser_session_id)
    token, expires = mint_browser_embed_token(BrowserEmbedTokenType.access, *ids)
    resume_token, _ = mint_browser_embed_token(BrowserEmbedTokenType.resume, *ids)
    return BrowserEmbedAccess(
        browser_session_id=claims.browser_session_id,
        token=token,
        resume_token=resume_token,
        expires_at=expires,
        browser_ends_at=ends_at.replace(tzinfo=UTC),
        resumed=resumed,
    )


async def renew(token: str) -> BrowserEmbedAccess:
    # A page that slept in a background tab comes back with an old pass. Its age does not matter: `touch` refuses a
    # browser that was not seen in the last five minutes.
    claims, _ = await _verify(token, BrowserEmbedTokenType.access, allow_expired=True)
    ends_at = await app.DATABASE.browser_embeds.touch(claims)
    if ends_at is None:
        raise _error(410, "browser_ended", "This browser has closed.")
    return _access(claims, ends_at, resumed=True)


def _previous(request: StartBrowserEmbedRequest, embed: StoredBrowserEmbed) -> BrowserEmbedClaims | None:
    if not request.resume_token:
        return None
    try:
        claims = verify_browser_embed_token(request.resume_token, BrowserEmbedTokenType.resume)
    except InvalidEmbedToken:
        return None
    if claims.organization_id != embed.organization_id or claims.browser_embed_id != embed.browser_embed_id:
        return None
    return claims


async def start(request: StartBrowserEmbedRequest, caller: Request) -> BrowserEmbedAccess:
    ticket, embed = await _verify(request.ticket, BrowserEmbedTokenType.ticket, caller)
    org = embed.organization_id
    if not await app.DATABASE.browser_sessions.redeem_embed_token(
        token_id=ticket.token_id, organization_id=org, expires_at=ticket.expires_at
    ):
        raise invalid_token()
    previous = _previous(request, embed)
    replacing = previous.browser_session_id if previous is not None and request.restart else None
    session_id: str | None = None

    async def stage(session: AsyncSession, sid: str) -> None:
        nonlocal session_id
        await app.DATABASE.browser_embeds.stage_session(session, embed, sid, replacing)
        session_id = sid

    try:
        policy = await app.DATABASE.browser_sessions.get_embed_policy(org)
        if combined_embed_policy(policy, EmbedPolicy(embed.allowed_browsing_hosts, embed.allow_file_uploads)) is None:
            raise RuntimeError("No common browsing host")
        if previous is not None and not request.restart:
            ends_at = await app.DATABASE.browser_embeds.touch(previous)
            if ends_at is not None:
                return _access(previous, ends_at, resumed=True)
        manager = app.PERSISTENT_SESSIONS_MANAGER
        if not manager.launches_browser_on_create() or settings.BROWSER_TYPE == "cdp-connect":
            raise RuntimeError("No dedicated browser on create")
        organization = await app.DATABASE.organizations.get_organization(org)
        if organization is None:
            raise RuntimeError("Unknown organization")
        apply_request_org_context(organization)
        create = partial(
            create_standalone_browser_session,
            CreateBrowserSessionRequest(timeout=embed.browser_minutes, needs_live_view=True),
            organization,
            API_BROWSER_SESSION_CREATED_BY,
            stage,
        )
        try:
            browser, _ = await create()
        except BrowserSessionCreditAdmissionRefusal as refusal:
            if replacing is None or not refusal.counts_live_sessions:
                raise
            # The refusal counts the previous browser until it is closed.
            await app.DATABASE.browser_embeds.check_room(embed, replacing)
            await _close_and_wait(org, replacing)
            browser, _ = await create()
        sid = browser.persistent_browser_session_id
        await manager.wait_for_browser_launch(sid, org)
        claims = replace(ticket, browser_session_id=sid)
        deadline = await app.DATABASE.browser_embeds.touch(claims)
        if deadline is None:
            if await app.DATABASE.browser_embeds.stream_policy(claims) is None:
                raise EmbedTurnedOff
            raise RuntimeError("Browser did not start")
    except EmbedLimitReached as exc:
        LOG.info("Browser embed start refused", browser_embed_id=embed.browser_embed_id, reason=str(exc))
        raise _error(
            409, "too_many_browsers", "All browsers for this page are in use. Try again in a few minutes."
        ) from exc
    except EmbedTurnedOff as exc:
        if session_id:
            await _undo_start(org, session_id)
        raise _off() from exc
    except asyncio.CancelledError:
        if session_id:
            _background(_undo_start(org, session_id))
        raise
    except Exception as exc:
        LOG.warning(
            "Browser embed start failed", browser_embed_id=embed.browser_embed_id, session_id=session_id, exc_info=True
        )
        if session_id:
            await _undo_start(org, session_id)
        raise _error(503, "cannot_start", "This browser can't start right now.") from exc
    if replacing:
        _background(manager.close_session(org, replacing, reason=BrowserSessionCloseReason.user_requested))
    await app.AGENT_FUNCTION.record_audit_event(
        None,
        AuditEvent(
            org,
            "browser_embed.start",
            "browser_embed",
            embed.browser_embed_id,
            related_resource_ids=(sid,),
            auth_kind="system",
        ),
    )
    return _access(claims, deadline, resumed=False)


async def _undo_start(org: str, sid: str) -> None:
    try:
        session = await app.DATABASE.browser_sessions.get_persistent_browser_session(sid, org)
        if session is not None and session.completed_at is None:
            await app.PERSISTENT_SESSIONS_MANAGER.close_session(org, sid, reason=BrowserSessionCloseReason.orphaned)
    except Exception:
        LOG.exception("Could not close failed browser embed start", browser_session_id=sid)


async def _close_and_wait(org: str, sid: str) -> None:
    manager = app.PERSISTENT_SESSIONS_MANAGER
    _background(manager.close_session(org, sid, reason=BrowserSessionCloseReason.user_requested))
    for _ in range(20):
        session = await app.DATABASE.browser_sessions.get_persistent_browser_session(sid, org)
        if session is None or session.completed_at is not None:
            return
        await asyncio.sleep(0.5)


async def close_sessions(embed_id: str | None = None) -> None:
    repository = app.DATABASE.browser_embeds
    to_close = iter(await repository.to_close(embed_id=embed_id))

    async def worker() -> None:
        for org, sid, _ in to_close:
            try:
                # By now the visitor can be back, or another process can have closed the browser.
                for _, _, reason in await repository.to_close(session_id=sid):
                    await app.PERSISTENT_SESSIONS_MANAGER.close_session(org, sid, reason=reason)
            except Exception:
                LOG.exception("Could not close embedded browser", browser_session_id=sid)

    async with asyncio.TaskGroup() as group:
        for _ in range(10):
            group.create_task(worker())


def _background(work: Coroutine[object, object, None]) -> None:
    async def run() -> None:
        try:
            await work
        except Exception:
            LOG.exception("Background browser embed close failed")

    task = asyncio.create_task(run())
    _closing.add(task)
    task.add_done_callback(_closing.discard)


async def turn_off(org: str, embed_id: str, actor: str | None) -> BrowserEmbed:
    embed, changed = await app.DATABASE.browser_embeds.turn_off(org, embed_id, actor)
    if embed is None:
        raise HTTPException(404, "Browser embed not found")
    if changed:
        _background(close_sessions(embed_id))
        await record_request_audit_event(org, "browser_embed.turn_off", "browser_embed", embed_id)
    return embed


async def _sweep() -> None:
    await asyncio.sleep(random.uniform(0, 5))
    while True:
        try:
            await close_sessions()
        except Exception:
            LOG.exception("Browser embed cleanup failed")
        await asyncio.sleep(SWEEP_SECONDS)


def start_embed_sweep() -> None:
    global _sweep_task
    if _sweep_task is None or _sweep_task.done():
        _sweep_task = asyncio.create_task(_sweep())


async def stop_embed_sweep() -> None:
    global _sweep_task
    if _sweep_task:
        _sweep_task.cancel()
        with suppress(asyncio.CancelledError):
            await _sweep_task
        _sweep_task = None
    if _closing:
        await asyncio.wait(_closing, timeout=10)

"""Mid-loop pause for copilot BUILD turns blocked on a missing credential.

Parks either inside the ``request_credential`` tool call the model makes, or
between ``Runner.run_streamed`` iterations at the enforcement finalize seam
(see ``run_with_enforcement``) for the run-derived asks, so the SSE connection
stays open while the frontend surfaces a credential-connect card. Resume transport is a
per-turn Redis flag polled directly by the paused coroutine -- the inverse of
the ``/workflow/copilot/cancel`` sidecar watcher, since here the paused loop
itself is the poller rather than a task racing the handler.

The resume path is not authorized by org auth + ``turn_id`` alone. Establishing
the pause writes an *active-pause record*, keyed by (org, chat, turn), that
carries a one-time ``resume_token`` delivered in the ``credential_required``
frame and authenticated chat history for clients advertising card recovery. ``resolve_credential_pause`` -- the only writer of the loop-facing
response flag -- refuses to store a decision unless the caller presents that
token against a still-pending record, and consumes the record on the first
accepted response so a leaked or replayed ``turn_id`` can't resolve the pause.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, Protocol, get_args
from urllib.parse import urlparse

import structlog
from pydantic import ValidationError

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.browser_action_policy import canonicalize_origin
from skyvern.forge.sdk.cache.base import BaseCache
from skyvern.forge.sdk.credential_site_policy import LoginSite, same_release_scope
from skyvern.forge.sdk.ember.config import EmberConfig
from skyvern.forge.sdk.ember.credential_resolution import (
    load_credentials,
    loggable_origin,
    safe_admitted_url,
    url_parts,
)
from skyvern.forge.sdk.ember.diagnosis_repair_contract import DiagnosisFailureType, RepairNextAction
from skyvern.forge.sdk.ember.human_input_wait import pause_human_input
from skyvern.forge.sdk.ember.request_policy import (
    RequestPolicy,
    credential_binding,
    user_provided_site_url_match,
)
from skyvern.forge.sdk.ember.runtime import live_working_page
from skyvern.forge.sdk.ember.steer import take_steer_input, waiting_steer_id
from skyvern.forge.sdk.schemas.credentials import (
    Credential,
    CredentialType,
    CredentialVaultType,
    PasswordCredential,
    TotpType,
)
from skyvern.forge.sdk.schemas.email_forwarding import ManagedAddressSetup
from skyvern.forge.sdk.schemas.ember import (
    CredentialPauseResolvedOutcome,
    CredentialSiteAnswer,
    EmberCredentialPauseResolvedUpdate,
    EmberCredentialRegistration,
    EmberCredentialRequiredUpdate,
    EmberCredentialSiteQuestion,
    EmberStreamMessageType,
    credential_recovery_token_is_valid,
)
from skyvern.forge.sdk.services.request_principal import get_request_principal
from skyvern.forge.sdk.streaming.user_control import mark_user_ever_controlled
from skyvern.forge.sdk.workflow.models.credential_release import login_site_url, saved_site_urls

if TYPE_CHECKING:
    from agents.result import RunResultStreaming

    # Importing the routes package at module scope pulls in routes/ember.py ->
    # agent.py -> enforcement.py, which imports this module -> circular import.
    from skyvern.forge.sdk.core.event_source_stream import EventSourceStream
    from skyvern.forge.sdk.ember.context import EmberContext

LOG = structlog.get_logger()

# Bounds how long after the /credential-response write the stream tab sees the answered card.
CREDENTIAL_RESPONSE_POLL_SECONDS = 0.25

# The active-pause record and loop-facing response flag outlive the wait window
# by this grace so an accepted response is still readable if the resumed loop is
# briefly slow to poll.
CREDENTIAL_PAUSE_RECORD_TTL_GRACE_SECONDS = 300

CREDENTIAL_EMAIL_SETUP_REASON: Literal["credential_email_setup"] = "credential_email_setup"

READ_ONLY_VAULT_NAMES = {
    CredentialVaultType.ONEPASSWORD: "1Password",
    CredentialVaultType.BITWARDEN_CONNECTED: "the connected Bitwarden vault",
}

EMBER_CREDENTIAL_PAUSE_KEY_PREFIX = "copilot_credential_pause"
EMBER_CREDENTIAL_PAUSE_LOCK_KEY_PREFIX = "copilot_credential_pause_lock"
EMBER_CREDENTIAL_RESPONSE_KEY_PREFIX = "copilot_credential_response"
EMBER_ONE_TIME_CODE_FAILURE_KEY_PREFIX = "copilot_one_time_code_failure"


def credential_response_cache_key(organization_id: str, chat_id: str, turn_id: str) -> str:
    return f"{EMBER_CREDENTIAL_RESPONSE_KEY_PREFIX}:{organization_id}:{chat_id}:{turn_id}"


def credential_pause_active_key(organization_id: str, chat_id: str, turn_id: str) -> str:
    return f"{EMBER_CREDENTIAL_PAUSE_KEY_PREFIX}:{organization_id}:{chat_id}:{turn_id}"


def _one_time_code_failure_key(organization_id: str, chat_id: str, turn_id: str) -> str:
    return f"{EMBER_ONE_TIME_CODE_FAILURE_KEY_PREFIX}:{organization_id}:{chat_id}:{turn_id}"


def _credential_pause_lock_key(organization_id: str, chat_id: str, turn_id: str) -> str:
    return f"{EMBER_CREDENTIAL_PAUSE_LOCK_KEY_PREFIX}:{organization_id}:{chat_id}:{turn_id}"


# A Done claim reserves the pause while the profile is saved outside the lock; the save itself is bounded
# tighter so the claim always outlives it. A Generate and save claim reuses the same window.
MANUAL_SIGN_IN_CLAIM_SECONDS = 120
MANUAL_SIGN_IN_SAVE_TIMEOUT_SECONDS = 90


def _credential_pause_record_ttl(timeout_seconds: int) -> timedelta:
    return timedelta(seconds=timeout_seconds + CREDENTIAL_PAUSE_RECORD_TTL_GRACE_SECONDS)


def longest_credential_pause_seconds() -> int:
    """A sign-in can start as the card's wait expires and then hold a Done claim, so all three add up."""
    return (
        settings.EMBER_CREDENTIAL_PAUSE_TIMEOUT_SECONDS
        + settings.EMBER_MANUAL_SIGN_IN_TIMEOUT_SECONDS
        + MANUAL_SIGN_IN_CLAIM_SECONDS
    )


def _longest_credential_pause_record_ttl() -> timedelta:
    return _credential_pause_record_ttl(longest_credential_pause_seconds())


def _new_resume_token() -> str:
    return secrets.token_urlsafe(32)


class CredentialPauseRejection(Exception):
    """Raised by ``resolve_credential_pause`` when a resume attempt is not authorized.

    Carries the HTTP status the route should surface. Kept fastapi-free so this
    module stays importable from the enforcement loop without pulling in routes.
    """

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


@dataclass
class ManualSignIn:
    """What a card that offers signing in yourself needs on Done, recorded server-side when the card is raised."""

    browser_session_id: str
    login_urls: list[str]
    profile_name: str
    started: bool = False


@dataclass(frozen=True)
class SiteQuestion:
    """The site question asked about one picked login, holding the saved sites it was asked from."""

    credential_id: str
    saved_site_urls: tuple[str, ...]
    vault_sourced: bool
    name: str = ""


@dataclass(frozen=True)
class SiteAnswer:
    """``site_a`` is the first of ``saved_sites``, every origin the login was saved for when asked."""

    action: CredentialSiteAnswer
    site_a: str
    site_b: str
    name: str = ""
    saved_sites: tuple[str, ...] = ()

    @property
    def saved_sites_text(self) -> str:
        return ", ".join(self.saved_sites or (self.site_a,))

    def receipt(self) -> dict[str, str | list[str]]:
        return {
            "siteAnswer": self.action,
            "siteA": self.site_a,
            "siteB": self.site_b,
            "name": self.name,
            "savedSites": list(self.saved_sites or (self.site_a,)),
        }


@dataclass(frozen=True)
class OneTimeCodeChallenge:
    """The code field a fill probe saw once in the chat's browser, bound so a card's code reaches only that field."""

    credential_id: str
    browser_session_id: str
    origin: str
    document_id: str
    selector: str
    fingerprint: dict[str, str]
    submit_selector: str | None = None


@dataclass
class _ActivePauseRecord:
    resume_token: str
    status: Literal["pending", "resolving", "consumed"]
    expires_at: datetime
    card: EmberCredentialRequiredUpdate | None = None
    recovery_token_digest: str | None = None
    manual_sign_in: ManualSignIn | None = None
    claim_id: str | None = None
    claim_deadline: datetime | None = None
    registration: EmberCredentialRegistration | None = None
    generated_credential_id: str | None = None
    site_url: str | None = None
    site_question: SiteQuestion | None = None
    one_time_code: OneTimeCodeChallenge | None = None
    update_credential_id: str | None = None
    update_reason: str | None = None

    def live_until(self) -> datetime | None:
        if self.status == "pending":
            return self.expires_at
        if self.status == "resolving":
            return self.claim_deadline
        return None

    def holds_card_for_message(self) -> bool:
        """A saving claim or a sign-in the user started keeps the card open even when a message waits."""
        return self.status == "resolving" or (self.manual_sign_in is not None and self.manual_sign_in.started)


def _encode_record(record: _ActivePauseRecord) -> str:
    sign_in = record.manual_sign_in
    return json.dumps(
        {
            "resume_token": record.resume_token,
            "status": record.status,
            "expires_at": record.expires_at.isoformat(),
            "card": record.card.model_dump(mode="json") if record.card is not None else None,
            "recovery_token_digest": record.recovery_token_digest,
            "manual_sign_in": (
                {
                    "browser_session_id": sign_in.browser_session_id,
                    "login_urls": sign_in.login_urls,
                    "profile_name": sign_in.profile_name,
                    "started": sign_in.started,
                }
                if sign_in is not None
                else None
            ),
            "claim_id": record.claim_id,
            "claim_deadline": record.claim_deadline.isoformat() if record.claim_deadline else None,
            "registration": record.registration.model_dump(mode="json") if record.registration else None,
            "generated_credential_id": record.generated_credential_id,
            "site_url": record.site_url,
            "site_question": (
                {
                    "credential_id": record.site_question.credential_id,
                    "saved_site_urls": list(record.site_question.saved_site_urls),
                    "vault_sourced": record.site_question.vault_sourced,
                    "name": record.site_question.name,
                }
                if record.site_question is not None
                else None
            ),
            "one_time_code": asdict(record.one_time_code) if record.one_time_code is not None else None,
            "update_credential_id": record.update_credential_id,
            "update_reason": record.update_reason,
        }
    )


def _encode_active_pause(
    resume_token: str,
    expires_at: datetime,
    *,
    consumed: bool = False,
    card: EmberCredentialRequiredUpdate | None = None,
    recovery_token_digest: str | None = None,
    manual_sign_in: ManualSignIn | None = None,
    registration: EmberCredentialRegistration | None = None,
    site_url: str | None = None,
    site_question: SiteQuestion | None = None,
    one_time_code: OneTimeCodeChallenge | None = None,
    update_credential_id: str | None = None,
    update_reason: str | None = None,
) -> str:
    return _encode_record(
        _ActivePauseRecord(
            resume_token=resume_token,
            status="consumed" if consumed else "pending",
            expires_at=expires_at,
            card=card,
            recovery_token_digest=recovery_token_digest,
            manual_sign_in=manual_sign_in,
            registration=registration,
            site_url=site_url,
            site_question=site_question,
            one_time_code=one_time_code,
            update_credential_id=update_credential_id,
            update_reason=update_reason,
        )
    )


def _decode_manual_sign_in(data: Any) -> ManualSignIn | None:
    if not isinstance(data, dict):
        return None
    session_id = data.get("browser_session_id")
    login_urls = data.get("login_urls")
    profile_name = data.get("profile_name")
    if (
        not isinstance(session_id, str)
        or not isinstance(profile_name, str)
        or not isinstance(login_urls, list)
        or not all(isinstance(url, str) for url in login_urls)
    ):
        return None
    return ManualSignIn(
        browser_session_id=session_id,
        login_urls=login_urls,
        profile_name=profile_name,
        started=data.get("started") is True,
    )


def _decode_site_question(data: Any) -> SiteQuestion | None:
    if not isinstance(data, dict):
        return None
    credential_id, urls, vault_sourced = (
        data.get("credential_id"),
        data.get("saved_site_urls"),
        data.get("vault_sourced"),
    )
    if (
        not isinstance(credential_id, str)
        or not isinstance(urls, list)
        or not all(isinstance(url, str) for url in urls)
        or not isinstance(vault_sourced, bool)
    ):
        return None
    name = data.get("name")
    return SiteQuestion(
        credential_id=credential_id,
        saved_site_urls=tuple(urls),
        vault_sourced=vault_sourced,
        name=name if isinstance(name, str) else "",
    )


def _decode_one_time_code(data: Any) -> OneTimeCodeChallenge | None:
    if not isinstance(data, dict):
        return None
    fingerprint = data.get("fingerprint")
    submit_selector = data.get("submit_selector")
    keys = ("credential_id", "browser_session_id", "origin", "document_id", "selector")
    texts = [text for key in keys if isinstance(text := data.get(key), str) and text]
    if (
        len(texts) != len(keys)
        or not isinstance(fingerprint, dict)
        or not all(isinstance(key, str) and isinstance(value, str) for key, value in fingerprint.items())
        or not (submit_selector is None or isinstance(submit_selector, str))
    ):
        return None
    credential_id, browser_session_id, origin, document_id, selector = texts
    return OneTimeCodeChallenge(
        credential_id=credential_id,
        browser_session_id=browser_session_id,
        origin=origin,
        document_id=document_id,
        selector=selector,
        fingerprint=fingerprint,
        submit_selector=submit_selector,
    )


def _decode_datetime(raw: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        return None


def _decode_active_pause(raw: Any) -> _ActivePauseRecord | None:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    token = data.get("resume_token")
    record_status = data.get("status")
    if not isinstance(token, str) or record_status not in ("pending", "resolving", "consumed"):
        return None
    expires_at = _decode_datetime(data.get("expires_at"))
    if expires_at is None:
        return None
    try:
        card = EmberCredentialRequiredUpdate.model_validate(data["card"]) if data.get("card") else None
    except ValidationError:
        card = None
    try:
        registration = (
            EmberCredentialRegistration.model_validate(data["registration"]) if data.get("registration") else None
        )
    except ValidationError:
        registration = None
    digest = data.get("recovery_token_digest")
    claim_id = data.get("claim_id")
    generated_credential_id = data.get("generated_credential_id")
    site_url = data.get("site_url")
    update_credential_id = data.get("update_credential_id")
    update_reason = data.get("update_reason")
    return _ActivePauseRecord(
        resume_token=token,
        status=record_status,
        expires_at=expires_at,
        card=card,
        recovery_token_digest=digest if isinstance(digest, str) else None,
        manual_sign_in=_decode_manual_sign_in(data.get("manual_sign_in")),
        claim_id=claim_id if isinstance(claim_id, str) else None,
        claim_deadline=_decode_datetime(data.get("claim_deadline")),
        registration=registration,
        generated_credential_id=generated_credential_id if isinstance(generated_credential_id, str) else None,
        site_url=site_url if isinstance(site_url, str) else None,
        site_question=_decode_site_question(data.get("site_question")),
        one_time_code=_decode_one_time_code(data.get("one_time_code")),
        update_credential_id=update_credential_id if isinstance(update_credential_id, str) else None,
        update_reason=update_reason if isinstance(update_reason, str) else None,
    )


def _validate_pending_pause(record: _ActivePauseRecord | None, resume_token: str) -> _ActivePauseRecord:
    """Shared checks for a resume attempt: a pending, unexpired record bound to this token."""
    if record is None:
        raise CredentialPauseRejection(
            status_code=HTTPStatus.NOT_FOUND,
            detail="No active credential pause for this turn",
        )
    if record.status != "pending":
        raise CredentialPauseRejection(
            status_code=HTTPStatus.CONFLICT,
            detail="Credential pause already resolved",
        )
    # The record's Redis TTL outlives the wait window by design (grace for a
    # slow final poll) -- that's an infra buffer, not permission to accept a
    # response after the waiter gave up and the turn already finalized without
    # it. Enforce the actual deadline the frame told the client about.
    if datetime.now(UTC) >= record.expires_at:
        raise CredentialPauseRejection(
            status_code=HTTPStatus.GONE,
            detail="Credential pause has expired",
        )
    if not resume_token or not secrets.compare_digest(str(resume_token), record.resume_token):
        raise CredentialPauseRejection(
            status_code=HTTPStatus.FORBIDDEN,
            detail="Invalid credential resume token",
        )
    return record


def credential_recovery_token_digest(token: str | None) -> str | None:
    """Hash a 32-byte browser capability without retaining the bearer value."""
    if not isinstance(token, str) or not credential_recovery_token_is_valid(token):
        return None
    return hashlib.sha256(token.encode()).hexdigest()


class _CredentialRecoveryContext(Protocol):
    credential_recovery_armed: bool
    client_supports_credential_pause_recovery: bool
    credential_recovery_token_digest: str | None


def _credential_recovery_enabled(ctx: _CredentialRecoveryContext) -> bool:
    return bool(
        ctx.credential_recovery_armed
        and ctx.client_supports_credential_pause_recovery
        and ctx.credential_recovery_token_digest
    )


async def pending_credential_requests(
    organization_id: str,
    chat_id: str,
    turn_ids: list[str],
    recovery_token: str | None,
) -> list[EmberCredentialRequiredUpdate]:
    digest = credential_recovery_token_digest(recovery_token)
    if digest is None:
        return []
    cards: list[EmberCredentialRequiredUpdate] = []
    for turn_id in turn_ids:
        cache = app.AGENT_FUNCTION.ember_credential_pause_cache(turn_id)
        if cache is None:
            continue
        try:
            raw = await cache.get(credential_pause_active_key(organization_id, chat_id, turn_id))
        except Exception:
            LOG.warning("Failed to recover Ember credential pause", exc_info=True)
            raise
        record = _decode_active_pause(raw)
        if (
            record is None
            or record.card is None
            or record.recovery_token_digest is None
            or not secrets.compare_digest(digest, record.recovery_token_digest)
        ):
            continue
        live_until = record.live_until()
        # A Done being saved still owns the card: if it finds no sign-in, the pause reopens for this tab.
        saving = record.status == "resolving" and live_until is not None and datetime.now(UTC) < live_until
        if not saving:
            try:
                _validate_pending_pause(record, record.resume_token)
            except CredentialPauseRejection:
                continue
        card = record.card
        if (
            card.turn_id == turn_id
            and card.workflow_copilot_chat_id == chat_id
            and card.resume_token == record.resume_token
            and card.expires_at == record.expires_at
        ):
            registration = record.registration
            cards.append(card.model_copy(update={"registration": registration}) if registration else card)
    return cards


async def credential_pause_is_active(organization_id: str, chat_id: str, turn_id: str) -> bool | None:
    """Report whether a live waiter owns the turn, or ``None`` when Redis is unavailable."""
    cache = app.AGENT_FUNCTION.ember_credential_pause_cache(turn_id)
    if cache is None:
        return False
    try:
        record = _decode_active_pause(await cache.get(credential_pause_active_key(organization_id, chat_id, turn_id)))
    except Exception:
        LOG.warning("Failed to inspect Ember credential pause", exc_info=True)
        return None
    live_until = record.live_until() if record is not None else None
    return bool(live_until is not None and datetime.now(UTC) < live_until)


async def check_credential_pause_resumable(
    cache: Any,
    *,
    organization_id: str,
    workflow_copilot_chat_id: str,
    turn_id: str,
    resume_token: str,
) -> None:
    """Read-only precheck: raises the same rejection a resolve would, without consuming anything.

    Lets a caller (the route) validate the token BEFORE doing anything that
    reveals org-scoped information (e.g. a credential-id existence lookup) to
    an unauthenticated-for-this-turn caller who only has org auth.
    """
    active_key = credential_pause_active_key(organization_id, workflow_copilot_chat_id, turn_id)
    record = _decode_active_pause(await cache.get(active_key))
    _validate_pending_pause(record, resume_token)


async def _record_turn_resumed(organization_id: str, chat_id: str, turn_id: str) -> None:
    # Reconcile reads the pause before the turn marker, so stamping first leaves no instant where a
    # resumed turn shows neither a live pause nor a resume and can be reclaimed as abandoned.
    try:
        await app.DATABASE.workflow_params.record_pending_ember_turn_credential_resume(
            organization_id=organization_id,
            workflow_copilot_chat_id=chat_id,
            turn_id=turn_id,
        )
    except Exception:
        LOG.warning("Could not record the credential pause resume on the turn marker", exc_info=True)


async def resolve_credential_pause(
    cache: Any,
    *,
    organization_id: str,
    workflow_copilot_chat_id: str,
    turn_id: str,
    resume_token: str,
    action: Literal["connected", "skip"],
    credential_id: str | None,
    declined_site: bool = False,
) -> None:
    """Validate the resume token against the active pause, consume it, then store the decision.

    The security boundary for resuming a paused turn: org auth alone is not
    enough. The caller must present the one-time ``resume_token`` from the
    ``credential_required`` frame, and (org, chat, turn) must name a still-pending
    active-pause record. Under a per-turn lock, the first accepted response flips
    the record to ``consumed`` before writing the loop-facing flag, so a leaked or
    replayed ``turn_id`` can neither resolve a pause it never opened nor overwrite
    a decision already made.
    """
    active_key = credential_pause_active_key(organization_id, workflow_copilot_chat_id, turn_id)
    lock_key = _credential_pause_lock_key(organization_id, workflow_copilot_chat_id, turn_id)
    await _record_turn_resumed(organization_id, workflow_copilot_chat_id, turn_id)
    async with cache.get_lock(lock_key):
        record = _validate_pending_pause(_decode_active_pause(await cache.get(active_key)), resume_token)
        if action == "connected" and record.update_credential_id not in (None, credential_id):
            raise CredentialPauseRejection(
                status_code=HTTPStatus.CONFLICT,
                detail="This credential card is about a different login",
            )
        site_answer = None
        if declined_site:
            question = _bound_site_question(record, credential_id)
            site_answer = _site_answer("no", record, question)
        ttl = _credential_pause_record_ttl(settings.EMBER_CREDENTIAL_PAUSE_TIMEOUT_SECONDS)
        await cache.set(
            active_key,
            _encode_active_pause(
                record.resume_token, record.expires_at, consumed=True, registration=record.registration
            ),
            ex=ttl,
        )
        await cache.set(
            credential_response_cache_key(organization_id, workflow_copilot_chat_id, turn_id),
            encode_credential_response(action, credential_id, record.resume_token, site_answer=site_answer),
            ex=ttl,
        )


def _site_conflict(detail: str) -> CredentialPauseRejection:
    return CredentialPauseRejection(status_code=HTTPStatus.CONFLICT, detail=detail)


def _bound_site_question(record: _ActivePauseRecord, credential_id: str | None) -> SiteQuestion:
    question = record.site_question
    if question is None or record.site_url is None or question.credential_id != credential_id:
        raise _site_conflict("This card did not ask about that login's site")
    return question


def _site_answer(action: CredentialSiteAnswer, record: _ActivePauseRecord, question: SiteQuestion) -> SiteAnswer:
    saved_sites = tuple(dict.fromkeys(origin for url in question.saved_site_urls if (origin := loggable_origin(url))))
    return SiteAnswer(
        action=action,
        site_a=saved_sites[0] if saved_sites else "",
        site_b=loggable_origin(record.site_url or ""),
        name=question.name,
        saved_sites=saved_sites,
    )


def login_saved_for_site(credential: Credential, site_url: str) -> bool:
    return any(
        same_release_scope(url, site_url) for url in saved_site_urls(credential.tested_url, credential.extra_site_urls)
    )


async def credential_pause_site_url(
    cache: BaseCache, *, organization_id: str, workflow_copilot_chat_id: str, turn_id: str, resume_token: str
) -> str | None:
    """The site a pick on this pending card could be asked about, or None when it asks none."""
    record = _validate_pending_pause(
        _decode_active_pause(
            await cache.get(credential_pause_active_key(organization_id, workflow_copilot_chat_id, turn_id))
        ),
        resume_token,
    )
    return record.site_url


async def email_setup_card_credential_id(
    cache: BaseCache, *, organization_id: str, workflow_copilot_chat_id: str, turn_id: str, resume_token: str
) -> str:
    """The login a pending email-setup card names."""
    record = _validate_pending_pause(
        _decode_active_pause(
            await cache.get(credential_pause_active_key(organization_id, workflow_copilot_chat_id, turn_id))
        ),
        resume_token,
    )
    if record.update_reason != CREDENTIAL_EMAIL_SETUP_REASON or record.update_credential_id is None:
        raise CredentialPauseRejection(
            status_code=HTTPStatus.CONFLICT,
            detail="This credential card does not set up email codes",
        )
    return record.update_credential_id


def _saved_code_method(
    credential: Credential, has_seed: bool
) -> Literal["authenticator", "email", "text", "none", "unknown"]:
    if has_seed or credential.totp_type == TotpType.AUTHENTICATOR:
        return "authenticator"
    if credential.totp_type == TotpType.EMAIL:
        return "email"
    if credential.totp_type == TotpType.TEXT:
        return "text"
    return "none" if credential.totp_type == TotpType.NONE and not credential.totp_identifier else "unknown"


async def read_managed_address_setup(
    organization_id: str, credential_id: str
) -> tuple[ManagedAddressSetup, Credential | None]:
    """Read a saved login's Skyvern-address setup for the current requester, with the login when they may use it."""
    credential: Credential | None = None
    try:
        app.AGENT_FUNCTION.forget_authorization_decisions()
        rows = await load_credentials(organization_id, credential_ids=[credential_id])
        row = next((item for item in rows if item.credential_id == credential_id), None)
        if row is None or row.credential_type != CredentialType.PASSWORD:
            return ManagedAddressSetup(status="unavailable", reason="login_not_accessible"), None
        principal = get_request_principal()
        await app.AGENT_FUNCTION.enforce_credential_use(
            organization_id, credential_id, principal=principal, propagate_lookup_errors=True
        )
        credential = row
        vault_type = credential.vault_type or CredentialVaultType.BITWARDEN
        if vault_type in READ_ONLY_VAULT_NAMES:
            # The live vault item can hold an authenticator secret that this row does not show.
            return ManagedAddressSetup(status="unavailable", reason="login_read_only"), credential
        has_seed = credential.has_totp_seed
        if has_seed is None:
            vault_service = app.CREDENTIAL_VAULT_SERVICES.get(vault_type)
            if vault_service is None:
                return ManagedAddressSetup(status="unavailable", reason="check_failed"), credential
            item = await vault_service.get_credential_item(credential)
            has_seed = isinstance(item.credential, PasswordCredential) and bool(item.credential.totp)
        setup = await app.AGENT_FUNCTION.managed_address_setup(principal, credential, has_seed)
        return setup.model_copy(update={"code_method": _saved_code_method(credential, has_seed)}), credential
    except PermissionError:
        return ManagedAddressSetup(status="unavailable", reason="login_not_accessible"), None
    except Exception as exc:
        # The error text can carry the address, so only its type is logged.
        LOG.warning("ember_credential_email_setup_check_failed", credential_id=credential_id, error=type(exc).__name__)
        return ManagedAddressSetup(status="unavailable", reason="check_failed"), credential


def _site_question_for(
    credential: Credential, site_url: str, vault_sites: list[LoginSite] | None
) -> tuple[EmberCredentialSiteQuestion, SiteQuestion] | None:
    if vault_sites is not None:
        if vault_sites and any(site.admits(site_url) for site in vault_sites):
            return None
        saved = [site.url for site in vault_sites]
    else:
        # Add keeps the tested URL, so a login without one is left to the pause's own checks.
        saved = saved_site_urls(credential.tested_url, credential.extra_site_urls)
        if not credential.tested_url or login_saved_for_site(credential, site_url):
            return None
    question = EmberCredentialSiteQuestion(
        credential_id=credential.credential_id,
        name=credential.name,
        site=loggable_origin(site_url),
        saved_sites=list(dict.fromkeys(origin for url in saved if (origin := loggable_origin(url)))),
        vault_sourced=vault_sites is not None,
    )
    return question, SiteQuestion(
        credential_id=credential.credential_id,
        saved_site_urls=tuple(saved),
        vault_sourced=vault_sites is not None,
        name=credential.name,
    )


async def _lead_site_question(
    ctx: EmberContext, credential_id: str, site_url: str
) -> tuple[EmberCredentialSiteQuestion, SiteQuestion] | None:
    """The site question a recovery card opens with for the login a fill refused, or None when none can be asked."""
    from skyvern.forge.sdk.routes.credentials import vault_login_sites  # circular import

    try:
        await app.AGENT_FUNCTION.enforce_credential_use(
            ctx.organization_id, credential_id, principal=get_request_principal()
        )
        credential = await app.DATABASE.credentials.get_credential(credential_id, organization_id=ctx.organization_id)
        if credential is None:
            return None
        asked_pair = _site_question_for(credential, site_url, await vault_login_sites(credential))
    except Exception:
        # The card then opens as a plain picker, and a pick of this login still asks.
        LOG.info("ember_credential_lead_site_question_unavailable", credential_id=credential_id, exc_info=True)
        return None
    if asked_pair is not None:
        question = asked_pair[0]
        LOG.info(
            "ember_credential_site_question",
            credential_id=credential_id,
            site=question.site,
            saved_sites=question.saved_sites,
            vault_sourced=question.vault_sourced,
            led=True,
        )
    return asked_pair


async def ask_credential_site(
    cache: BaseCache,
    *,
    organization_id: str,
    workflow_copilot_chat_id: str,
    turn_id: str,
    resume_token: str,
    credential: Credential,
    vault_sites: list[LoginSite] | None,
) -> EmberCredentialSiteQuestion | None:
    """Record and return the site question for a picked login, or None; ``vault_sites`` is None unless a vault
    names the login's sites."""
    active_key = credential_pause_active_key(organization_id, workflow_copilot_chat_id, turn_id)
    async with cache.get_lock(_credential_pause_lock_key(organization_id, workflow_copilot_chat_id, turn_id)):
        record = _validate_pending_pause(_decode_active_pause(await cache.get(active_key)), resume_token)
        if record.site_url is None:
            return None
        asked_pair = _site_question_for(credential, record.site_url, vault_sites)
        if asked_pair is None:
            return None
        question, site_question = asked_pair
        card = record.card.model_copy(update={"site_question": question}) if record.card is not None else None
        asked = replace(record, card=card, site_question=site_question)
        await cache.set(active_key, _encode_record(asked), ex=_longest_credential_pause_record_ttl())
        return question


@dataclass(frozen=True)
class SiteChangeClaim:
    claim_id: str
    site_url: str
    question: SiteQuestion
    answer: SiteAnswer


async def claim_credential_site_change(
    cache: BaseCache,
    *,
    organization_id: str,
    workflow_copilot_chat_id: str,
    turn_id: str,
    resume_token: str,
    credential_id: str,
) -> SiteChangeClaim:
    """Reserve the pause for one Allow while the login's sites are saved outside the pause lock."""
    active_key = credential_pause_active_key(organization_id, workflow_copilot_chat_id, turn_id)
    async with cache.get_lock(_credential_pause_lock_key(organization_id, workflow_copilot_chat_id, turn_id)):
        record = _validate_pending_pause(_decode_active_pause(await cache.get(active_key)), resume_token)
        question = _bound_site_question(record, credential_id)
        if question.vault_sourced:
            raise _site_conflict("This login's sites come from a connected vault; add the site there")
        deadline = datetime.now(UTC) + timedelta(seconds=MANUAL_SIGN_IN_CLAIM_SECONDS)
        claim_id = secrets.token_hex(16)
        claimed = replace(record, status="resolving", claim_id=claim_id, claim_deadline=deadline)
        await cache.set(active_key, _encode_record(claimed), ex=_longest_credential_pause_record_ttl())
        return SiteChangeClaim(
            claim_id=claim_id,
            site_url=record.site_url or "",
            question=question,
            answer=_site_answer("add", record, question),
        )


async def finish_credential_site_change(
    cache: BaseCache,
    *,
    organization_id: str,
    workflow_copilot_chat_id: str,
    turn_id: str,
    claim: SiteChangeClaim,
    written: bool,
) -> bool:
    """Connect the login after a site change that may have saved, else reopen the card; False: the claim was lost."""
    active_key = credential_pause_active_key(organization_id, workflow_copilot_chat_id, turn_id)
    if written:
        await _record_turn_resumed(organization_id, workflow_copilot_chat_id, turn_id)
    async with cache.get_lock(_credential_pause_lock_key(organization_id, workflow_copilot_chat_id, turn_id)):
        record = _decode_active_pause(await cache.get(active_key))
        if record is None or record.status != "resolving" or record.claim_id != claim.claim_id:
            return False
        ttl = _longest_credential_pause_record_ttl()
        if not written:
            reopened = replace(record, status="pending", claim_id=None, claim_deadline=None)
            await cache.set(active_key, _encode_record(reopened), ex=ttl)
            return True
        await cache.set(active_key, _encode_active_pause(record.resume_token, record.expires_at, consumed=True), ex=ttl)
        await cache.set(
            credential_response_cache_key(organization_id, workflow_copilot_chat_id, turn_id),
            encode_credential_response(
                "connected", claim.question.credential_id, record.resume_token, site_answer=claim.answer
            ),
            ex=ttl,
        )
        return True


@dataclass(frozen=True)
class SignedInProfile:
    browser_profile_id: str
    profile_name: str
    site: str
    cookie_count: int


@dataclass(frozen=True)
class OneTimeCodeSubmitted:
    """What the route saw after it entered the user's code; never the code."""

    origin: str
    submit_dispatched: bool


OneTimeCodeFailure = Literal["not_accepted", "not_submitted", "not_entered", "expired", "unknown"]


CredentialResponseAction = Literal["connected", "skip", "signed_in", "code_submitted"]


@dataclass
class CredentialPauseResolution:
    action: CredentialResponseAction
    credential: Credential | None = None
    signed_in: SignedInProfile | None = None
    generated: bool = False
    site_answer: SiteAnswer | None = None
    code_submitted: OneTimeCodeSubmitted | None = None
    email_setup: ManagedAddressSetup | None = None


def encode_credential_response(
    action: CredentialResponseAction,
    credential_id: str | None,
    resume_token: str,
    signed_in: SignedInProfile | None = None,
    site_answer: SiteAnswer | None = None,
    code_submitted: OneTimeCodeSubmitted | None = None,
) -> str:
    payload: dict[str, Any] = {"action": action, "credential_id": credential_id, "resume_token": resume_token}
    if code_submitted is not None:
        payload["code_submitted"] = asdict(code_submitted)
    if site_answer is not None:
        payload["site_answer"] = {
            "action": site_answer.action,
            "site_a": site_answer.site_a,
            "site_b": site_answer.site_b,
            "name": site_answer.name,
            "saved_sites": list(site_answer.saved_sites),
        }
    if signed_in is not None:
        payload["signed_in"] = {
            "browser_profile_id": signed_in.browser_profile_id,
            "profile_name": signed_in.profile_name,
            "site": signed_in.site,
            "cookie_count": signed_in.cookie_count,
        }
    return json.dumps(payload)


def _decode_signed_in(data: Any) -> SignedInProfile | None:
    if not isinstance(data, dict):
        return None
    profile_id, name, site, count = (
        data.get("browser_profile_id"),
        data.get("profile_name"),
        data.get("site"),
        data.get("cookie_count"),
    )
    if not (isinstance(profile_id, str) and isinstance(name, str) and isinstance(site, str) and isinstance(count, int)):
        return None
    return SignedInProfile(browser_profile_id=profile_id, profile_name=name, site=site, cookie_count=count)


def _decode_site_answer(data: Any) -> SiteAnswer | None:
    if not isinstance(data, dict):
        return None
    action, site_a, site_b = data.get("action"), data.get("site_a"), data.get("site_b")
    if action not in ("add", "no") or not isinstance(site_a, str) or not isinstance(site_b, str):
        return None
    name, saved_sites = data.get("name"), data.get("saved_sites")
    return SiteAnswer(
        action=action,
        site_a=site_a,
        site_b=site_b,
        name=name if isinstance(name, str) else "",
        saved_sites=tuple(saved_sites)
        if isinstance(saved_sites, list) and all(isinstance(site, str) for site in saved_sites)
        else (),
    )


def _decode_code_submitted(data: Any) -> OneTimeCodeSubmitted | None:
    if not isinstance(data, dict):
        return None
    origin, dispatched = data.get("origin"), data.get("submit_dispatched")
    if not isinstance(origin, str) or not isinstance(dispatched, bool):
        return None
    return OneTimeCodeSubmitted(origin=origin, submit_dispatched=dispatched)


class _CredentialResponse(NamedTuple):
    action: str
    credential_id: str | None
    resume_token: str | None
    signed_in: SignedInProfile | None
    site_answer: SiteAnswer | None
    code_submitted: OneTimeCodeSubmitted | None


def _decode_credential_response(raw: Any) -> _CredentialResponse | None:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("action") not in ("connected", "skip", "signed_in", "code_submitted"):
        return None
    credential_id = data.get("credential_id")
    resume_token = data.get("resume_token")
    return _CredentialResponse(
        action=data["action"],
        credential_id=credential_id if isinstance(credential_id, str) else None,
        resume_token=resume_token if isinstance(resume_token, str) else None,
        signed_in=_decode_signed_in(data.get("signed_in")),
        site_answer=_decode_site_answer(data.get("site_answer")),
        code_submitted=_decode_code_submitted(data.get("code_submitted")),
    )


def sign_in_site(login_urls: list[str]) -> str:
    return next((host for url in login_urls if (host := (urlparse(url).hostname or "").lower())), "")


def manual_sign_in_profile_name(site: str, workflow_title: str | None) -> str:
    title = defang_card_text(workflow_title or "")
    return f"Sign-in for {site} ({title})" if title else f"Sign-in for {site}"


async def start_manual_sign_in(
    cache: BaseCache,
    *,
    organization_id: str,
    workflow_copilot_chat_id: str,
    turn_id: str,
    resume_token: str,
) -> datetime:
    """Restart the pause countdown, once, for a user signing in themselves; returns the new deadline."""
    active_key = credential_pause_active_key(organization_id, workflow_copilot_chat_id, turn_id)
    async with cache.get_lock(_credential_pause_lock_key(organization_id, workflow_copilot_chat_id, turn_id)):
        record = _validate_pending_pause(_decode_active_pause(await cache.get(active_key)), resume_token)
        sign_in = record.manual_sign_in
        if sign_in is None:
            raise CredentialPauseRejection(
                status_code=HTTPStatus.CONFLICT,
                detail="This credential card does not offer signing in yourself",
            )
        try:
            await mark_user_ever_controlled(organization_id, sign_in.browser_session_id)
        except Exception as exc:
            raise CredentialPauseRejection(
                status_code=HTTPStatus.SERVICE_UNAVAILABLE,
                detail="Could not start signing in on this browser. Try again.",
            ) from exc
        if sign_in.started:
            return record.expires_at
        record = _extend_pause(
            replace(record, manual_sign_in=replace(sign_in, started=True)),
            settings.EMBER_MANUAL_SIGN_IN_TIMEOUT_SECONDS,
            signing_in=True,
        )
        await cache.set(active_key, _encode_record(record), ex=_longest_credential_pause_record_ttl())
        return record.expires_at


def _extend_pause(record: _ActivePauseRecord, seconds: int, **card_update: bool) -> _ActivePauseRecord:
    expires_at = max(record.expires_at, datetime.now(UTC) + timedelta(seconds=seconds))
    # The recovered card must carry the record's deadline, or pending_credential_requests drops it.
    card = record.card.model_copy(update={"expires_at": expires_at, **card_update}) if record.card else None
    return replace(record, expires_at=expires_at, card=card)


@dataclass(frozen=True)
class ManualSignInClaim:
    claim_id: str
    resume_token: str
    sign_in: ManualSignIn


async def claim_manual_sign_in(
    cache: BaseCache,
    *,
    organization_id: str,
    workflow_copilot_chat_id: str,
    turn_id: str,
    resume_token: str,
) -> ManualSignInClaim:
    """Reserve a pending sign-in card for one Done while its profile is saved outside the pause lock."""
    active_key = credential_pause_active_key(organization_id, workflow_copilot_chat_id, turn_id)
    async with cache.get_lock(_credential_pause_lock_key(organization_id, workflow_copilot_chat_id, turn_id)):
        record = _validate_pending_pause(_decode_active_pause(await cache.get(active_key)), resume_token)
        if record.manual_sign_in is None:
            raise CredentialPauseRejection(
                status_code=HTTPStatus.CONFLICT,
                detail="This credential card does not offer signing in yourself",
            )
        claim_id = secrets.token_hex(16)
        claimed = replace(
            record,
            status="resolving",
            claim_id=claim_id,
            claim_deadline=datetime.now(UTC) + timedelta(seconds=MANUAL_SIGN_IN_CLAIM_SECONDS),
        )
        await cache.set(active_key, _encode_record(claimed), ex=_longest_credential_pause_record_ttl())
        return ManualSignInClaim(claim_id=claim_id, resume_token=record.resume_token, sign_in=record.manual_sign_in)


async def finish_manual_sign_in(
    cache: BaseCache,
    *,
    organization_id: str,
    workflow_copilot_chat_id: str,
    turn_id: str,
    claim: ManualSignInClaim,
    signed_in: SignedInProfile | None,
) -> bool:
    """Settle a Done claim; False means the claim was lost and the caller must discard the profile."""
    active_key = credential_pause_active_key(organization_id, workflow_copilot_chat_id, turn_id)
    if signed_in is not None:
        await _record_turn_resumed(organization_id, workflow_copilot_chat_id, turn_id)
    async with cache.get_lock(_credential_pause_lock_key(organization_id, workflow_copilot_chat_id, turn_id)):
        record = _decode_active_pause(await cache.get(active_key))
        if record is None or record.status != "resolving" or record.claim_id != claim.claim_id:
            return False
        ttl = _longest_credential_pause_record_ttl()
        if signed_in is None:
            reopened = replace(record, status="pending", claim_id=None, claim_deadline=None)
            await cache.set(active_key, _encode_record(reopened), ex=ttl)
            return True
        await cache.set(active_key, _encode_active_pause(record.resume_token, record.expires_at, consumed=True), ex=ttl)
        await cache.set(
            credential_response_cache_key(organization_id, workflow_copilot_chat_id, turn_id),
            encode_credential_response("signed_in", None, record.resume_token, signed_in=signed_in),
            ex=ttl,
        )
        return True


@dataclass(frozen=True)
class OneTimeCodeClaim:
    claim_id: str
    challenge: OneTimeCodeChallenge
    deadline: datetime


async def one_time_code_challenge(
    cache: BaseCache,
    *,
    organization_id: str,
    workflow_copilot_chat_id: str,
    turn_id: str,
    resume_token: str,
) -> OneTimeCodeChallenge:
    """Read the code field a pending card offers without claiming it."""
    active_key = credential_pause_active_key(organization_id, workflow_copilot_chat_id, turn_id)
    record = _validate_pending_pause(_decode_active_pause(await cache.get(active_key)), resume_token)
    if record.one_time_code is None:
        raise _no_one_time_code_offer()
    return record.one_time_code


def _no_one_time_code_offer() -> CredentialPauseRejection:
    return CredentialPauseRejection(
        status_code=HTTPStatus.CONFLICT, detail="This credential card does not offer entering a one-time code"
    )


async def claim_one_time_code(
    cache: BaseCache,
    *,
    organization_id: str,
    workflow_copilot_chat_id: str,
    turn_id: str,
    resume_token: str,
) -> OneTimeCodeClaim:
    """Spend the card's one code entry and reserve the pause while the code is entered outside the lock."""
    active_key = credential_pause_active_key(organization_id, workflow_copilot_chat_id, turn_id)
    async with cache.get_lock(_credential_pause_lock_key(organization_id, workflow_copilot_chat_id, turn_id)):
        record = _validate_pending_pause(_decode_active_pause(await cache.get(active_key)), resume_token)
        challenge = record.one_time_code
        if challenge is None:
            raise _no_one_time_code_offer()
        claim_id = secrets.token_hex(16)
        deadline = datetime.now(UTC) + timedelta(seconds=MANUAL_SIGN_IN_CLAIM_SECONDS)
        card = record.card.model_copy(update={"one_time_code_offer": False}) if record.card is not None else None
        claimed = replace(
            record, status="resolving", claim_id=claim_id, claim_deadline=deadline, one_time_code=None, card=card
        )
        ttl = _longest_credential_pause_record_ttl()
        # Until the entry reports back, a turn stopped in the middle of it must assume the code was typed.
        await cache.set(
            _one_time_code_failure_key(organization_id, workflow_copilot_chat_id, turn_id), "unknown", ex=ttl
        )
        await cache.set(active_key, _encode_record(claimed), ex=ttl)
        return OneTimeCodeClaim(claim_id=claim_id, challenge=challenge, deadline=deadline)


async def one_time_code_claim_live(
    cache: BaseCache, *, organization_id: str, workflow_copilot_chat_id: str, turn_id: str, claim: OneTimeCodeClaim
) -> bool:
    record = _decode_active_pause(
        await cache.get(credential_pause_active_key(organization_id, workflow_copilot_chat_id, turn_id))
    )
    return (
        record is not None
        and record.status == "resolving"
        and record.claim_id == claim.claim_id
        and datetime.now(UTC) < claim.deadline
    )


async def finish_one_time_code(
    cache: BaseCache,
    *,
    organization_id: str,
    workflow_copilot_chat_id: str,
    turn_id: str,
    claim: OneTimeCodeClaim,
    outcome: OneTimeCodeSubmitted | OneTimeCodeFailure,
) -> bool:
    """Resume the turn after a submitted code, else reopen the card for signing in; False: the claim was lost."""
    active_key = credential_pause_active_key(organization_id, workflow_copilot_chat_id, turn_id)
    if isinstance(outcome, OneTimeCodeSubmitted):
        await _record_turn_resumed(organization_id, workflow_copilot_chat_id, turn_id)
    async with cache.get_lock(_credential_pause_lock_key(organization_id, workflow_copilot_chat_id, turn_id)):
        record = _decode_active_pause(await cache.get(active_key))
        if record is None or record.status != "resolving" or record.claim_id != claim.claim_id:
            return False
        ttl = _longest_credential_pause_record_ttl()
        if not isinstance(outcome, OneTimeCodeSubmitted):
            # Kept apart from the record, which whatever closes the card later overwrites.
            await cache.set(
                _one_time_code_failure_key(organization_id, workflow_copilot_chat_id, turn_id), outcome, ex=ttl
            )
            reopened = replace(record, status="pending", claim_id=None, claim_deadline=None)
            ended = datetime.now(UTC) >= record.expires_at
            await cache.set(
                active_key,
                _encode_active_pause(record.resume_token, record.expires_at, consumed=True)
                if ended
                else _encode_record(reopened),
                ex=ttl,
            )
            return True
        # The waiter reads the response first, so it is written before the record stops reading as live.
        await cache.set(
            credential_response_cache_key(organization_id, workflow_copilot_chat_id, turn_id),
            encode_credential_response("code_submitted", None, record.resume_token, code_submitted=outcome),
            ex=ttl,
        )
        await cache.set(active_key, _encode_active_pause(record.resume_token, record.expires_at, consumed=True), ex=ttl)
        return True


async def one_time_code_failure(ctx: EmberContext) -> OneTimeCodeFailure | None:
    """How this turn's code entry failed, "unknown" from the claim on; a submitted code is told by the resolution."""
    cache = app.AGENT_FUNCTION.ember_credential_pause_cache(ctx.turn_id or "")
    if cache is None:
        return None
    try:
        raw = await cache.get(
            _one_time_code_failure_key(ctx.organization_id, ctx.workflow_copilot_chat_id or "", ctx.turn_id or "")
        )
    except Exception:
        # Read as no entry, a code that was typed would never reach the scrubber.
        LOG.warning("Failed to read how a one-time code entry ended", exc_info=True)
        return "unknown"
    return next((failure for failure in get_args(OneTimeCodeFailure) if failure == raw), None)


@dataclass(frozen=True)
class CredentialGenerationClaim:
    claim_id: str
    registration: EmberCredentialRegistration
    deadline: datetime


async def claim_credential_generation(
    cache: BaseCache,
    *,
    organization_id: str,
    workflow_copilot_chat_id: str,
    turn_id: str,
    resume_token: str,
) -> CredentialGenerationClaim:
    """Reserve a registration card's one Generate and save while the credential is created outside the lock."""
    active_key = credential_pause_active_key(organization_id, workflow_copilot_chat_id, turn_id)
    async with cache.get_lock(_credential_pause_lock_key(organization_id, workflow_copilot_chat_id, turn_id)):
        record = _validate_pending_pause(_decode_active_pause(await cache.get(active_key)), resume_token)
        registration = record.registration
        if registration is None:
            raise CredentialPauseRejection(
                status_code=HTTPStatus.CONFLICT,
                detail="This credential card does not offer generating a credential",
            )
        if registration.attempted:
            raise CredentialPauseRejection(
                status_code=HTTPStatus.CONFLICT,
                detail="This credential card already tried to generate a credential",
            )
        claim_id = secrets.token_hex(16)
        registration = registration.model_copy(update={"attempted": True})
        deadline = datetime.now(UTC) + timedelta(seconds=MANUAL_SIGN_IN_CLAIM_SECONDS)
        claimed = replace(
            record, status="resolving", claim_id=claim_id, claim_deadline=deadline, registration=registration
        )
        await cache.set(active_key, _encode_record(claimed), ex=_longest_credential_pause_record_ttl())
        return CredentialGenerationClaim(claim_id=claim_id, registration=registration, deadline=deadline)


async def finish_credential_generation(
    cache: BaseCache,
    *,
    organization_id: str,
    workflow_copilot_chat_id: str,
    turn_id: str,
    claim: CredentialGenerationClaim,
    credential_id: str | None,
    outcome: Literal["rejected", "unknown"] | None = None,
) -> datetime | None:
    """Connect the created credential, or reopen the card without Generate and with a fresh deadline.

    Returns the pause's deadline, or None when the claim was lost."""
    active_key = credential_pause_active_key(organization_id, workflow_copilot_chat_id, turn_id)
    if credential_id is not None:
        await _record_turn_resumed(organization_id, workflow_copilot_chat_id, turn_id)
    async with cache.get_lock(_credential_pause_lock_key(organization_id, workflow_copilot_chat_id, turn_id)):
        record = _decode_active_pause(await cache.get(active_key))
        if record is None or record.status != "resolving" or record.claim_id != claim.claim_id:
            return None
        ttl = _longest_credential_pause_record_ttl()
        if credential_id is None:
            registration = claim.registration.model_copy(update={"outcome": outcome})
            reopened = _extend_pause(
                replace(record, status="pending", claim_id=None, claim_deadline=None, registration=registration),
                settings.EMBER_CREDENTIAL_PAUSE_TIMEOUT_SECONDS,
            )
            await cache.set(active_key, _encode_record(reopened), ex=ttl)
            return reopened.expires_at
        consumed = _ActivePauseRecord(
            record.resume_token, "consumed", record.expires_at, generated_credential_id=credential_id
        )
        await cache.set(active_key, _encode_record(consumed), ex=ttl)
        await cache.set(
            credential_response_cache_key(organization_id, workflow_copilot_chat_id, turn_id),
            encode_credential_response("connected", credential_id, record.resume_token),
            ex=ttl,
        )
        return record.expires_at


def credential_pause_reason(ctx: Any) -> str | None:
    """Typed-signal-only detector for a run-derived credential ask; reply prose never counts."""
    contract = getattr(ctx, "latest_diagnosis_repair_contract", None)
    if (
        contract is not None
        and contract.repair_decision.next_action == RepairNextAction.ASK
        and contract.diagnosis_result.suspected_failure_type == DiagnosisFailureType.MISSING_CREDENTIAL_OR_INIT
        # MISSING_CREDENTIAL_OR_INIT is a combined category -- diagnosis_repair_contract.py
        # also assigns it to PARAMETER_BINDING_ERROR and org/workflow/browser-session lookup
        # failures that have nothing to do with credentials. Require the specific category so
        # those don't get preempted by a credential card that can't unblock them.
        and "CREDENTIAL_ERROR" in contract.diagnosis_result.root_cause_identity.failure_categories
    ):
        return "missing_credential_run_failure"

    return None


def raw_secret_card_origin(user_url: str) -> str:
    # A pasted URL can carry the secret in its path or query, so only its origin reaches the card; like the
    # fill seam's site check, a URL with userinfo has no admissible origin at all.
    # A schemeless user site (www.example.com/login) is admitted elsewhere with https assumed.
    if canonicalize_origin(user_url if "://" in user_url else f"https://{user_url}") is None:
        return ""
    scheme, separator, rest = safe_admitted_url(user_url).partition("://")
    return f"{scheme}{separator}{rest.split('/', 1)[0]}" if separator else ""


def raw_secret_card_urls(policy: RequestPolicy, login_page_urls: list[str]) -> list[str]:
    """The origins of the user-given sites these URLs match; a model, page or classifier URL alone reaches no card."""
    origins: list[str] = []
    for url in login_page_urls:
        user_url, _ = user_provided_site_url_match(policy, url)
        origin = raw_secret_card_origin(user_url) if user_url else ""
        if origin and origin not in origins:
            origins.append(origin)
    return origins


def credential_pause_transport_ready(ctx: EmberContext, ember_config: EmberConfig | None) -> bool:
    """Whether a card can be shown at all this turn, independent of what is asking for one.

    Excludes the async-only checks (stream disconnect).
    """
    return (
        ember_config is not None
        and ember_config.credential_pause_enabled
        and ctx.client_supports_credential_pause
        # A same-process-only cache (LocalCache) can't coordinate the poller with a
        # /credential-response POST that may land on a different worker -- gate on a
        # cache that's explicitly known to be shared (Redis) rather than merely non-None.
        and bool(getattr(getattr(app, "CACHE", None), "is_shared", False))
    )


def defang_card_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).replace('"', "").strip()[:200]


def _bind_connected_credential_origin(policy: RequestPolicy, credential: Credential) -> str | None:
    """Stamp the origin this ask was formed against, so a card-created credential with
    no ``tested_url`` still has an intended origin at the fill seam. Written directly rather than
    through ``_record_live_page_admission``, which skips already-resolved ids and would stamp
    nothing here.
    """
    ask_urls = policy.credential_ask_login_page_urls or policy.login_page_urls
    by_origin: dict[str, str] = {}
    for url in ask_urls:
        parts = url_parts(url)
        if parts is None:
            continue
        *_, origin = parts
        by_origin[origin] = url
    if len(by_origin) != 1:
        return None
    admitted_url = next(iter(by_origin.values()))
    policy.live_page_admitted_urls[credential.credential_id] = admitted_url
    return admitted_url


def apply_connected_credential_to_policy(ctx: EmberContext, policy: RequestPolicy, credential: Credential) -> None:
    """Record ``credential`` as the explicit answer to the product-owned pause, reopening the run gate
    (and un-latching ``test_after_update_done``) so the resumed run does not re-skip and re-ask."""
    ctx.credential_pause_connected_credential_id = credential.credential_id
    policy.credential_pause_connected_credential_ids.add(credential.credential_id)
    admitted_url = _bind_connected_credential_origin(policy, credential)
    LOG.info(
        "ember_credential_pause_connected",
        credential_id=credential.credential_id,
        bound_origin=loggable_origin(admitted_url) if admitted_url else None,
    )
    if credential.credential_id not in {resolved.credential_id for resolved in policy.resolved_credentials}:
        policy.resolved_credentials.append(credential)
    # The card answer supersedes any login chosen earlier in the turn.
    policy.current_turn_named_credential_ids = {credential.credential_id}
    policy.clarification_reason = "none"
    policy.requires_user_clarification = False
    ctx.test_after_update_done = False
    policy.allow_run_blocks = True


def _apply_signed_in_profile_to_policy(ctx: Any, policy: RequestPolicy, signed_in: SignedInProfile) -> None:
    """Record the user's own sign-in as this turn's answer: its profile may seed this turn's runs, and the
    credential ask is settled, without any credential entering the authority plane."""
    policy.credential_pause_signed_in_profile_id = signed_in.browser_profile_id
    policy.credential_pause_signed_in_site = signed_in.site
    policy.clarification_reason = "none"
    policy.requires_user_clarification = False
    ctx.test_after_update_done = False
    policy.allow_run_blocks = True
    LOG.info(
        "ember_credential_pause_signed_in",
        browser_profile_id=signed_in.browser_profile_id,
        site=signed_in.site,
        cookie_count=signed_in.cookie_count,
    )


def credential_pause_receipt(ctx: EmberContext) -> dict[str, str | list[str]] | None:
    outcome = ctx.credential_pause_outcome
    if not outcome:
        return None
    site_answer = ctx.credential_pause_site_answer
    receipt: dict[str, str | list[str]] = {"outcome": outcome, **(site_answer.receipt() if site_answer else {})}
    if outcome == "connected" and ctx.credential_pause_connected_credential_id:
        receipt["credentialId"] = ctx.credential_pause_connected_credential_id
    signed_in_profile_id = ctx.request_policy.credential_pause_signed_in_profile_id if ctx.request_policy else None
    if outcome == "signed_in" and signed_in_profile_id:
        receipt["browserProfileId"] = signed_in_profile_id
    if ctx.credential_pause_anchor_tool_call_id:
        receipt["anchorToolCallId"] = ctx.credential_pause_anchor_tool_call_id
    return receipt


def signed_in_facts(signed_in: SignedInProfile) -> str:
    return (
        f"The user pressed Done on the credential card after using the live browser on {signed_in.site}. "
        f"Skyvern saved that browser state as browser profile {defang_card_text(signed_in.profile_name)} "
        f"({signed_in.browser_profile_id}) with {signed_in.cookie_count} cookies. Skyvern did not check whether "
        "this browser state is signed in. No credential was provided. "
        "This profile seeds this turn's tests only. Later turns and saved runs start from it only if it is set as "
        "the workflow's browser profile and the user accepts. Sites often end cookie-only sign-ins within minutes "
        "or hours, so saved runs may start signed out."
    )


def _assemble_resume_messages(ctx: Any, text: str) -> list[dict[str, Any]]:
    # Local import avoids a module-load cycle: enforcement.py imports
    # maybe_credential_pause at module scope.
    from skyvern.forge.sdk.ember.enforcement import _assemble_enforcement_messages, _consume_pending_screenshots

    screenshot_msg = _consume_pending_screenshots(ctx)
    return _assemble_enforcement_messages(screenshot_msg, text)


def _connected_resume_text(credential: Credential) -> str:
    safe_name = defang_card_text(credential.name)
    return (
        f"The user connected saved credential {safe_name} ({credential.credential_id}) via the credential card. "
        "Bind it as the credential parameter and continue the build; run the blocks that were skipped or failed "
        "on the missing credential."
    )


def site_answer_unused_text(credential: Credential, site_answer: SiteAnswer) -> str:
    login = f"saved credential {defang_card_text(credential.name)} ({credential.credential_id})"
    if site_answer.action == "no":
        return (
            f"The user chose not to use {login} on {site_answer.site_b}; it stays saved for "
            f"{site_answer.saved_sites_text}. "
            f"Tell the user the sign-in on {site_answer.site_b} still needs a saved login, and keep the credential "
            "parameter placeholder in the draft."
        )
    return (
        f"The user chose to save {login} for {site_answer.site_b}, but the save could not be confirmed, so it was "
        f"not used there. Tell the user to check the login's sites on the Credentials page, and keep the credential "
        "parameter placeholder in the draft."
    )


_SKIP_RESUME_TEXT = (
    "The user chose not to connect a credential on this card. Keep the credential parameter placeholder in the "
    "draft. If you run a test, it may stop at the login step."
)

CARD_CLOSED_BY_MESSAGE_TEXT = "The credential card closed because the user sent a message. No credential was connected."


async def _try_resolve_credential_response(
    response_key: str,
    organization_id: str,
    resume_token: str,
    *,
    cache: BaseCache,
    keep_missing_login: bool = False,
) -> CredentialPauseResolution | None | Literal["pending"]:
    raw = await cache.get(response_key)
    if not raw:
        return "pending"
    decoded = _decode_credential_response(raw)
    if decoded is None:
        return "pending"
    # The response key is per turn, so a card only takes an answer carrying its own token.
    if decoded.resume_token != resume_token:
        return "pending"
    if decoded.action == "skip":
        return CredentialPauseResolution(action="skip")
    if decoded.action == "signed_in":
        signed_in = decoded.signed_in
        return CredentialPauseResolution(action="signed_in", signed_in=signed_in) if signed_in else None
    if decoded.action == "code_submitted":
        submitted = decoded.code_submitted
        return CredentialPauseResolution(action="code_submitted", code_submitted=submitted) if submitted else None
    if not decoded.credential_id:
        return None
    existing = await load_credentials(organization_id, credential_ids=[decoded.credential_id])
    if not existing and not keep_missing_login:
        return None
    return CredentialPauseResolution(
        action="connected", credential=existing[0] if existing else None, site_answer=decoded.site_answer
    )


async def _wait_for_credential_response(
    response_key: str,
    ctx: EmberContext,
    stream: EventSourceStream,
    timeout_seconds: float,
    resume_token: str,
    *,
    cache: BaseCache,
    watch_steer: bool = True,
    keep_missing_login: bool = False,
) -> CredentialPauseResolution | None | Literal["disconnected", "user_message"]:
    recovery_enabled = _credential_recovery_enabled(ctx)
    # Check once before the sleep loop so a card response posted in the brief
    # window before the first poll doesn't cost a full extra poll interval.
    first = await _try_resolve_credential_response(
        response_key, ctx.organization_id, resume_token, cache=cache, keep_missing_login=keep_missing_login
    )
    if first != "pending":
        return first

    deadline = time.monotonic() + timeout_seconds
    while True:
        if time.monotonic() >= deadline:
            # A sign-in the user started, or a Done being saved, moves the record's deadline past ours.
            remaining = await _seconds_left_on_pause(ctx, resume_token, cache)
            if remaining <= 0:
                return None
            deadline = time.monotonic() + remaining
        await asyncio.sleep(CREDENTIAL_RESPONSE_POLL_SECONDS)
        # Resolve before checking disconnect: an already-posted response must win
        # over a disconnect that happened after the POST (e.g. connect-then-refresh),
        # not get discarded as a timeout.
        resolved = await _try_resolve_credential_response(
            response_key, ctx.organization_id, resume_token, cache=cache, keep_missing_login=keep_missing_login
        )
        if resolved != "pending":
            return resolved
        if watch_steer:
            if await waiting_steer_id(ctx) is not None:
                return "user_message"
        else:
            # A message is already waiting and only a saving claim or a started sign-in holds the card open; once
            # that ends without an answer, hand back so the card closes for the message instead of waiting out its expiry.
            record = await _active_pause_record(ctx, resume_token, cache)
            if record is None or not record.holds_card_for_message():
                return "user_message"
        if not recovery_enabled and await stream.is_disconnected():
            return "disconnected"


async def _active_pause_record(ctx: EmberContext, resume_token: str, cache: BaseCache) -> _ActivePauseRecord | None:
    key = credential_pause_active_key(ctx.organization_id, ctx.workflow_copilot_chat_id or "", ctx.turn_id or "")
    record = _decode_active_pause(await cache.get(key))
    return record if record is not None and record.resume_token == resume_token else None


async def _seconds_left_on_pause(ctx: EmberContext, resume_token: str, cache: BaseCache) -> float:
    record = await _active_pause_record(ctx, resume_token, cache)
    live_until = record.live_until() if record is not None else None
    return (live_until - datetime.now(UTC)).total_seconds() if live_until is not None else 0.0


def _manual_sign_in_offer(ctx: EmberContext, login_page_urls: list[str]) -> ManualSignIn | None:
    """A pick or update card offers signing in yourself in the editor's live browser when there is one."""
    site = sign_in_site(login_page_urls)
    if (
        not ctx.browser_session_id
        or not site
        # Only the recovery's own card is "asked"; a card for another site after a declined recovery still offers it.
        or (ctx.credential_origin_recovery is not None and ctx.credential_origin_recovery.state == "asked")
    ):
        return None
    title = ctx.last_workflow.title if ctx.last_workflow is not None else ctx.opening_workflow_title
    return ManualSignIn(
        browser_session_id=ctx.browser_session_id,
        login_urls=list(login_page_urls),
        profile_name=manual_sign_in_profile_name(site, title),
    )


async def _site_question_url(ctx: EmberContext, login_page_url: str, *, recovery: bool) -> str | None:
    """The site a picked login may be saved for from this card: the recovery's refused origin, or a plain card's
    site the browser is on or the user gave, never a site only the model named."""
    try:
        site_url = login_site_url(login_page_url)
    except ValueError:
        return None
    if recovery:
        return site_url
    policy = ctx.request_policy
    observed = list(policy.user_provided_site_urls) if isinstance(policy, RequestPolicy) else []
    page = await live_working_page(ctx)
    if page is not None:
        observed.append(page.url)
    return site_url if any(same_release_scope(site_url, url) for url in observed) else None


async def _run_credential_pause(
    ctx: EmberContext,
    message: str,
    stream: EventSourceStream,
    ember_config: EmberConfig,
    *,
    reason: str,
    login_page_urls: list[str],
    update_credential_id: str | None = None,
    admit_connected: Callable[[Credential], Awaitable[bool]] | None = None,
    anchor_tool_call_id: str | None = None,
    registration: EmberCredentialRegistration | None = None,
    lead_credential_id: str | None = None,
    suggested_credential_id: str | None = None,
    one_time_code: OneTimeCodeChallenge | None = None,
) -> CredentialPauseResolution | None:
    """Send the credential card and wait for the user's decision.

    Returns the resolution, or None to let the caller proceed without one
    (kill-switch off, client can't render the frame, no shared cache,
    unrecoverable client disconnect, or timeout).
    Recovery-capable clients restore the same active card through chat history.
    """
    update_ask = update_credential_id is not None
    email_setup_ask = update_ask and reason == CREDENTIAL_EMAIL_SETUP_REASON
    ctx.credential_registration_outcome = None
    if not credential_pause_transport_ready(ctx, ember_config):
        return None
    if email_setup_ask:
        # Setting up an address can outlast the tab, so this card opens and waits even while the page is reloading.
        ctx.credential_recovery_armed = True
    policy = ctx.request_policy
    if isinstance(policy, RequestPolicy) and policy.raw_secret_redacted_draft:
        login_page_urls = raw_secret_card_urls(policy, login_page_urls)
        if not login_page_urls:
            return None
    # A pause no tool call raised (the end-of-turn ask) renders after the newest row instead.
    if anchor_tool_call_id is None and ctx.narrator_state is not None:
        anchor_tool_call_id = ctx.narrator_state.last_tool_call_id
    # Latched before the async checks, so a declined transport cannot set off the run-derived ask.
    if not update_ask:
        ctx.credential_pause_used = True

    def settle(outcome: str, site_answer: SiteAnswer | None = None) -> None:
        LOG.info("ember_credential_pause_settled", outcome=outcome, update_ask=update_ask)
        # An update card asks to fix a credential already chosen, so the turn keeps its pick card's state unless the
        # user signed in themselves or chose the login on an email-setup card, which answer the turn's ask too.
        # Outcome and anchor change together, so a card cancelled mid-wait leaves the earlier card's receipt intact.
        if (
            update_ask
            and outcome not in ("signed_in", "code_submitted")
            and not (email_setup_ask and outcome == "connected")
        ):
            return
        ctx.credential_pause_outcome = outcome
        ctx.credential_pause_anchor_tool_call_id = anchor_tool_call_id
        ctx.credential_pause_site_answer = site_answer
        receipt = credential_pause_receipt(ctx)
        if receipt is not None:
            ctx.credential_pause_receipts.append(receipt)

    cache = app.AGENT_FUNCTION.ember_credential_pause_cache(ctx.turn_id or "")
    if cache is None:
        settle("declined")
        return None
    recovery_enabled = _credential_recovery_enabled(ctx)
    if not recovery_enabled and await stream.is_disconnected():
        settle("declined")
        return None
    if update_credential_id is not None:
        credential_refs = [update_credential_id]
    else:
        # The FE credential card fetches the full org list itself; these ride the frame as `credential_refs`
        # and seed the picker's "Suggested" group (pinned first), so the user still sees the full list.
        if isinstance(policy, RequestPolicy):
            # Bind an answer to the URLs on this card, never an earlier unanswered ask.
            policy.credential_ask_login_page_urls = list(login_page_urls)
        # A recovery card pins nothing: its ask follows a refusal of the credential already in hand.
        credential_refs = (
            sorted(policy.current_turn_named_credential_ids)
            if isinstance(policy, RequestPolicy) and admit_connected is None
            else []
        )
        # Display-only: the pick still has to come from the user, so the suggestion never enters the policy.
        if suggested_credential_id and admit_connected is None:
            credential_refs = [
                suggested_credential_id,
                *(ref for ref in credential_refs if ref != suggested_credential_id),
            ]
    agents_by_credential_id = ctx.agents_by_credential_id_for_turn
    suggested_credential_usage = (
        {ref: len(agents_by_credential_id[ref]) for ref in credential_refs if ref in agents_by_credential_id}
        if isinstance(agents_by_credential_id, dict)
        else {}
    )
    plain_pick_ask = update_credential_id is None and registration is None and admit_connected is None
    # One origin, as `_bind_connected_credential_origin` requires: the card names the site the click binds.
    # Every URL must parse: the card reads the site from the first one with a more lenient parser.
    ask_origins = [parts[-1] if (parts := url_parts(url)) is not None else None for url in login_page_urls]
    one_site = None not in ask_origins and len(set(ask_origins)) == 1
    # The latest choice: a fill refused for want of a site makes its login the latest, so the card offers that login.
    named_credential_id = (
        policy.latest_chosen_credential_id()
        if isinstance(policy, RequestPolicy) and plain_pick_ask and one_site
        else None
    )
    if named_credential_id is not None and isinstance(policy, RequestPolicy):
        # A login already saved or confirmed for another site is left to the picker, so one click never rebinds it.
        def other_origin(url: str | None) -> bool:
            return bool(url and (parts := url_parts(url)) is not None and parts[-1] != ask_origins[0])

        saved = policy.credential_saved_site_urls(named_credential_id)
        if (
            other_origin(policy.live_page_admitted_urls.get(named_credential_id))
            or other_origin(policy.carried_credential_urls.get(named_credential_id))
            or (saved and all(other_origin(url) for url in saved))
        ):
            named_credential_id = None
    if named_credential_id is not None:
        from skyvern.forge.sdk.ember.tools.credential_fill import _read_vault_named_sites  # circular import

        # The vault entry's sites grant whole-site, so they are compared by site; an unreadable entry offers nothing.
        try:
            vault_sites = await _read_vault_named_sites(ctx, named_credential_id)
        except PermissionError:
            vault_sites = None
        if vault_sites is None or (vault_sites and not any(site.admits(login_page_urls[0]) for site in vault_sites)):
            named_credential_id = None
    site_url = (
        await _site_question_url(ctx, login_page_urls[0], recovery=admit_connected is not None)
        if login_page_urls and (admit_connected is not None or (plain_pick_ask and one_site))
        else None
    )
    lead = (
        await _lead_site_question(ctx, lead_credential_id, site_url)
        if lead_credential_id is not None and admit_connected is not None and site_url is not None
        else None
    )
    timeout_seconds = ember_config.credential_pause_timeout_seconds
    now = datetime.now(UTC)

    organization_id = ctx.organization_id
    chat_id = ctx.workflow_copilot_chat_id or ""
    turn_id = ctx.turn_id or ""
    resume_token = _new_resume_token()
    expires_at = now + timedelta(seconds=timeout_seconds)
    manual_sign_in = None if registration else _manual_sign_in_offer(ctx, login_page_urls)
    # Entering a code is offered beside signing in yourself, on the same browser, so the way through stays open.
    one_time_code = (
        one_time_code
        if one_time_code is not None
        and update_ask
        and reason == "credential_missing_totp"
        and manual_sign_in is not None
        and one_time_code.browser_session_id == manual_sign_in.browser_session_id
        and one_time_code.credential_id == update_credential_id
        and same_release_scope(one_time_code.origin, login_page_urls[0])
        else None
    )
    if manual_sign_in is not None or registration is not None:
        # Signing in or saving a generated credential can outlast the tab, so the card must survive a reload.
        ctx.credential_recovery_armed = True
        recovery_enabled = _credential_recovery_enabled(ctx)
    # Establish the active-pause record before the frame carries the token: the
    # response endpoint refuses to resolve a turn that has no pending record.
    # expires_at is the same deadline the frame tells the client -- the record's
    # own TTL is a separate infra grace, not a resolve-after-timeout allowance.
    card = EmberCredentialRequiredUpdate(
        type=EmberStreamMessageType.CREDENTIAL_REQUIRED,
        turn_id=turn_id,
        workflow_copilot_chat_id=chat_id,
        resume_token=resume_token,
        reason=reason,
        message=message,
        login_page_urls=login_page_urls,
        credential_refs=credential_refs,
        suggested_credential_usage=suggested_credential_usage,
        named_credential_id=named_credential_id,
        timeout_seconds=timeout_seconds,
        expires_at=expires_at,
        anchor_tool_call_id=anchor_tool_call_id,
        sign_in_browser_session_id=manual_sign_in.browser_session_id if manual_sign_in else None,
        credential_binding=credential_binding(policy, update_credential_id)
        if update_credential_id is not None and isinstance(policy, RequestPolicy)
        else None,
        registration=registration,
        site_question=lead[0] if lead else None,
        one_time_code_offer=one_time_code is not None,
        one_time_code_origin=one_time_code.origin if one_time_code is not None else None,
        timestamp=now,
    )
    await cache.set(
        credential_pause_active_key(organization_id, chat_id, turn_id),
        _encode_active_pause(
            resume_token,
            expires_at,
            card=card if recovery_enabled else None,
            recovery_token_digest=ctx.credential_recovery_token_digest if recovery_enabled else None,
            manual_sign_in=manual_sign_in,
            registration=registration,
            site_url=site_url,
            site_question=lead[1] if lead else None,
            one_time_code=one_time_code,
            update_credential_id=update_credential_id,
            update_reason=reason if update_ask else None,
        ),
        ex=_longest_credential_pause_record_ttl()
        if manual_sign_in or registration
        else _credential_pause_record_ttl(timeout_seconds),
    )
    await stream.send(card)
    sign_in_started = False

    async def _invalidate_active_pause_record(
        *, keep_live: bool = False, keep_claimed_only: bool = False
    ) -> CredentialPauseResolution | None | Literal["live"]:
        nonlocal sign_in_started
        # The waiter can exit (disconnect, genuine timeout, cancellation, or an
        # unexpected error) well before expires_at -- invalidate the record so a
        # late POST (e.g. the tab reconnects) gets a clear 409 instead of silently
        # writing a response nobody will read. Uses the SAME lock
        # resolve_credential_pause takes, with one final response check under it:
        # a POST that validated the record as still-pending an instant before this
        # runs would otherwise get a clean 204 for a response the waiter -- already
        # given up -- will never read. Rescue it if it raced in.
        lock_key = _credential_pause_lock_key(organization_id, chat_id, turn_id)
        async with cache.get_lock(lock_key):
            raced_in = await _try_resolve_credential_response(
                response_key, organization_id, resume_token, cache=cache, keep_missing_login=email_setup_ask
            )
            if isinstance(raced_in, CredentialPauseResolution):
                return raced_in
            active_key = credential_pause_active_key(organization_id, chat_id, turn_id)
            record = _decode_active_pause(await cache.get(active_key))
            if record is not None and record.resume_token == resume_token and record.manual_sign_in is not None:
                sign_in_started = sign_in_started or record.manual_sign_in.started
            live_until = record.live_until() if record is not None and record.resume_token == resume_token else None
            # A pending card is live until it expires; a user message ends it unless a claim is still saving
            # or the user is signing in.
            held = record is not None and record.resume_token == resume_token and record.holds_card_for_message()
            still_live = live_until is not None and datetime.now(UTC) < live_until
            if keep_live and still_live and (held or not keep_claimed_only):
                return "live"
            await cache.set(
                active_key,
                _encode_active_pause(
                    resume_token,
                    expires_at,
                    consumed=True,
                    registration=record.registration
                    if record is not None and record.resume_token == resume_token
                    else None,
                ),
                ex=_longest_credential_pause_record_ttl()
                if manual_sign_in or registration
                else _credential_pause_record_ttl(timeout_seconds),
            )
            return None

    response_key = credential_response_cache_key(organization_id, chat_id, turn_id)

    async def answered(
        outcome: CredentialPauseResolvedOutcome,
        credential: Credential | None = None,
        signed_in: SignedInProfile | None = None,
        site_answer: SiteAnswer | None = None,
    ) -> None:
        # Reaches only the tab holding this turn's stream; a reloaded tab reads the turn-end credentialPause stamp.
        await stream.send(
            EmberCredentialPauseResolvedUpdate(
                turn_id=turn_id,
                workflow_copilot_chat_id=chat_id,
                resume_token=resume_token,
                outcome=outcome,
                credential_id=credential.credential_id if credential else None,
                name=credential.name if credential else signed_in.profile_name if signed_in else None,
                browser_profile_id=signed_in.browser_profile_id if signed_in else None,
                site_answer=site_answer.action if site_answer else None,
                site_a=site_answer.site_a if site_answer else None,
                saved_sites=list(site_answer.saved_sites) if site_answer else None,
                site_b=site_answer.site_b if site_answer else None,
                timestamp=datetime.now(UTC),
            )
        )

    invalidated = False
    closed_by_message = False
    resolution: CredentialPauseResolution | None = None
    if not recovery_enabled and await stream.is_disconnected():
        # Legacy clients cannot restore a dropped frame, so preserve their
        # immediate decline when disconnect races the send.
        await _invalidate_active_pause_record()
        settle("declined")
        return None

    try:
        with pause_human_input(ctx, "credential") as human_wait:
            wait_seconds: float = timeout_seconds
            message_waiting = False
            while True:
                # Once a message is known to be waiting, stop re-reading it: the steer stays undelivered
                # until the card closes, so re-checking would return at once on every poll while a claim saves.
                waited = await _wait_for_credential_response(
                    response_key,
                    ctx,
                    stream,
                    wait_seconds,
                    resume_token=resume_token,
                    cache=cache,
                    watch_steer=not message_waiting,
                    keep_missing_login=email_setup_ask,
                )
                if waited is not None and waited != "user_message":
                    resolution = None if isinstance(waited, str) else waited
                    break
                message_waiting = message_waiting or waited == "user_message"
                # The waiter's last look can race a sign-in start or a Done claim; settle that under the lock.
                await _record_turn_resumed(organization_id, chat_id, turn_id)
                settled = await _invalidate_active_pause_record(keep_live=True, keep_claimed_only=message_waiting)
                if isinstance(settled, str):
                    wait_seconds = await _seconds_left_on_pause(ctx, resume_token, cache)
                    continue
                resolution = settled
                invalidated = True
                closed_by_message = resolution is None and message_waiting
                break
            human_wait.unattended = resolution is None and not sign_in_started and not closed_by_message
    except BaseException:
        # Covers CancelledError (a direct BaseException subclass, not Exception)
        # alongside any unexpected failure in the wait loop itself -- the frame's
        # resume token is already live client-side either way, so the record must
        # not be left pending for the same reason as the disconnect/timeout case.
        # Can't act on a rescued resolution mid-unwind, only avoid corrupting state.
        await _invalidate_active_pause_record()
        raise
    await _record_turn_resumed(organization_id, chat_id, turn_id)

    if resolution is None and not invalidated:
        invalidated_resolution = await _invalidate_active_pause_record()
        resolution = invalidated_resolution if isinstance(invalidated_resolution, CredentialPauseResolution) else None
    generated_credential_id: str | None = None
    if registration is not None:
        settled_record = _decode_active_pause(
            await cache.get(credential_pause_active_key(organization_id, chat_id, turn_id))
        )
        if settled_record is None or settled_record.resume_token != resume_token:
            settled_record = None
        settled_registration = settled_record.registration if settled_record is not None else None
        generated_credential_id = settled_record.generated_credential_id if settled_record is not None else None
        if settled_registration is not None:
            ctx.credential_registration_outcome = settled_registration.outcome
            # A create claimed but never finished (the pause ran out mid-create) may still have saved a credential.
            connected = resolution is not None and resolution.action == "connected"
            if settled_registration.attempted and settled_registration.outcome is None and not connected:
                ctx.credential_registration_outcome = "unknown"
        if generated_credential_id is not None or ctx.credential_registration_outcome == "unknown":
            ctx.credential_generation_spent = True
    if closed_by_message:
        ctx.credential_pause_closed_by_message = True
        settle("user_message")
        await answered("user_message")
        return None
    if resolution is None:
        settle("timeout")
        return None
    if resolution.action == "skip":
        settle("skipped")
        if not update_ask:
            # A missing_credential_run_failure pause means the diagnosed run left
            # last_test_ok=False; without clearing it, the resumed reply is intercepted
            # by the generic failed-test nudge instead of honoring the skip decision.
            ctx.last_test_ok = None
        await answered("skipped")
        return resolution

    if resolution.action == "signed_in":
        if resolution.signed_in is None:
            settle("timeout")
            return None
        if update_ask:
            # The run-derived ask must not raise a pick card for a turn the user already signed in on.
            ctx.credential_pause_used = True
        if isinstance(policy, RequestPolicy):
            _apply_signed_in_profile_to_policy(ctx, policy, resolution.signed_in)
        settle("signed_in")
        await answered("signed_in", signed_in=resolution.signed_in)
        return resolution

    if resolution.action == "code_submitted":
        if resolution.code_submitted is None:
            settle("timeout")
            return None
        ctx.credential_pause_used = True
        settle("code_submitted")
        await answered("code_submitted")
        return resolution

    credential = resolution.credential
    if (
        email_setup_ask
        and update_credential_id is not None
        and (credential is None or credential.credential_id == update_credential_id)
    ):
        setup = ManagedAddressSetup(status="unavailable", reason="login_not_accessible")
        if credential is not None:
            # Access can be lost while the card is open, so the choice is recorded only from this read.
            setup, credential = await read_managed_address_setup(organization_id, update_credential_id)
        if credential is None or not isinstance(policy, RequestPolicy):
            await answered("not_admitted")
            return replace(resolution, credential=None, email_setup=setup)
        policy.choose_credential(credential)
        policy.current_turn_named_credential_ids = {credential.credential_id}
        policy.credential_pause_connected_credential_ids.add(credential.credential_id)
        ctx.credential_pause_connected_credential_id = credential.credential_id
        # The run-derived ask must not raise a pick card for a turn whose login the user just chose.
        ctx.credential_pause_used = True
        settle("connected")
        await answered("connected", credential)
        return replace(resolution, credential=credential, email_setup=setup)
    if credential is None:
        settle("timeout")
        return None
    if update_ask:
        # The update card grants no authority: the credential keeps its origin and the request policy is
        # unchanged. It has no picker, so an answer naming another credential is not this update.
        if credential.credential_id != update_credential_id:
            LOG.warning("ember_credential_update_answer_names_another_credential")
            return None
        await answered("connected", credential)
        return resolution
    site_answer = resolution.site_answer
    if site_answer is not None:
        # The answer is read back from the saved row, so a site change that did not land never connects.
        if site_answer.action == "no" or not login_saved_for_site(credential, site_answer.site_b):
            settle("not_admitted", site_answer)
            await answered("not_admitted", site_answer=site_answer)
            return resolution
        if isinstance(policy, RequestPolicy):
            policy.refresh_credential(credential)
            apply_connected_credential_to_policy(ctx, policy, credential)
        settle("connected", site_answer)
        await answered("connected", credential, site_answer=site_answer)
        return resolution
    # A credential this card just generated has no saved site yet; the card's own origin is its only placement.
    is_generated = credential.credential_id == generated_credential_id
    if admit_connected is not None and not is_generated and not await admit_connected(credential):
        settle("not_admitted")
        await answered("not_admitted")
        return resolution
    if isinstance(policy, RequestPolicy):
        apply_connected_credential_to_policy(ctx, policy, credential)
    settle("connected")
    await answered("connected", credential)
    return replace(resolution, generated=True) if is_generated else resolution


def arm_credential_pause_gate(ctx: Any) -> None:
    """Close the gate as soon as a model response is known to contain a ``request_credential`` call.

    Arming inside the tool coroutine would be too late: the SDK runs one response's tool calls as
    concurrent tasks, so a run tool scheduled first would pass an unarmed gate.
    """
    settled = getattr(ctx, "credential_pause_settled", None)
    if settled is None or settled.is_set():
        ctx.credential_pause_settled = asyncio.Event()
        ctx.credential_pause_closed_by_message = False


def release_credential_pause_gate(ctx: Any) -> None:
    settled = getattr(ctx, "credential_pause_settled", None)
    if settled is not None:
        settled.set()


async def request_credential_pause(
    ctx: EmberContext,
    *,
    login_page_url: str,
    message: str,
    stream: EventSourceStream,
    ember_config: EmberConfig,
    update_credential_id: str | None = None,
    update_reason: Literal[
        "credential_missing_totp", "credential_rejected_by_site", "credential_email_setup"
    ] = "credential_missing_totp",
    admit_connected: Callable[[Credential], Awaitable[bool]] | None = None,
    anchor_tool_call_id: str | None = None,
    registration: EmberCredentialRegistration | None = None,
    lead_credential_id: str | None = None,
    suggested_credential_id: str | None = None,
    one_time_code: OneTimeCodeChallenge | None = None,
) -> CredentialPauseResolution | None:
    """Raise the card from the model's own ``request_credential`` call and wait, inline, for the
    answer, so tool calls the model issued alongside it can await ``credential_pause_settled``."""
    arm_credential_pause_gate(ctx)
    ctx.credential_ask_in_flight = True
    update_ask = update_credential_id is not None
    if update_ask and update_reason != CREDENTIAL_EMAIL_SETUP_REASON:
        ctx.credential_totp_update_asked = True
    try:
        return await _run_credential_pause(
            ctx,
            message,
            stream,
            ember_config,
            reason=update_reason
            if update_ask
            else "credential_registration"
            if registration
            else "login_credentials_unresolved",
            login_page_urls=[login_page_url],
            update_credential_id=update_credential_id,
            admit_connected=admit_connected,
            anchor_tool_call_id=anchor_tool_call_id,
            registration=None if update_ask else registration,
            lead_credential_id=lead_credential_id,
            suggested_credential_id=None if update_ask or registration else suggested_credential_id,
            one_time_code=one_time_code if update_ask else None,
        )
    finally:
        ctx.credential_ask_in_flight = False
        release_credential_pause_gate(ctx)


async def await_pending_credential_pause(ctx: Any) -> bool:
    """Wait out a ``request_credential`` ask that is still open, so a run tool the model called in
    parallel with it cannot start a run before the user has answered. Draft edits are not gated:
    they neither run nor sign in.

    Returns True when the ask it waited on closed because the user sent a message, so the run must not start.
    """
    settled = getattr(ctx, "credential_pause_settled", None)
    if settled is None:
        return False
    if settled.is_set():
        return ctx.credential_pause_closed_by_message
    # A call the SDK rejects on its arguments arms the gate without ever reaching the handler that
    # releases it, and the stream cannot exit to run the enforcement backstop while this wait is
    # parked inside it. Bound the wait so that strands one tool call rather than the whole turn.
    bound = longest_credential_pause_seconds() + 30
    try:
        await asyncio.wait_for(settled.wait(), bound)
    except TimeoutError:
        LOG.warning("ember_credential_gate_wait_timed_out")
        settled.set()
        return False
    return ctx.credential_pause_closed_by_message


async def maybe_credential_pause(
    ctx: EmberContext,
    result: RunResultStreaming,
    stream: EventSourceStream,
    ember_config: EmberConfig,
) -> list[dict[str, Any]] | None:
    """Pause a finalizing turn that hit a typed run-derived credential ask.

    Returns the resume messages to re-enter the loop with, or None to let the
    caller finalize normally.
    """
    reason = credential_pause_reason(ctx)
    # A refused cross-site fill owns the card: it asks for its own origin, and a declined one is not asked again.
    if reason is None or ctx.credential_origin_recovery is not None:
        return None
    # The run-derived ask never reopens a card the turn raised; the model's own request_credential can.
    if ctx.credential_pause_used or not credential_pause_transport_ready(ctx, ember_config):
        return None
    # Local import: same module-load-cycle reason as _assemble_resume_messages.
    from skyvern.forge.sdk.ember.enforcement import _parse_normalized_final_response

    parsed = _parse_normalized_final_response(result)
    policy = ctx.request_policy
    resolution = await _run_credential_pause(
        ctx,
        str((parsed or {}).get("user_response") or ""),
        stream,
        ember_config,
        reason=reason,
        login_page_urls=list(policy.login_page_urls) if isinstance(policy, RequestPolicy) else [],
    )
    if resolution is None:
        if ctx.credential_pause_outcome != "user_message":
            return None
        steer_input = await take_steer_input(ctx)
        if not steer_input:
            return None
        return _assemble_resume_messages(ctx, CARD_CLOSED_BY_MESSAGE_TEXT) + steer_input
    if resolution.action == "skip":
        return _assemble_resume_messages(ctx, _SKIP_RESUME_TEXT)
    if resolution.signed_in is not None:
        return _assemble_resume_messages(ctx, signed_in_facts(resolution.signed_in))
    credential = resolution.credential
    if credential is None:
        return None
    if resolution.site_answer is not None and ctx.credential_pause_outcome == "not_admitted":
        return _assemble_resume_messages(ctx, site_answer_unused_text(credential, resolution.site_answer))
    return _assemble_resume_messages(ctx, _connected_resume_text(credential))

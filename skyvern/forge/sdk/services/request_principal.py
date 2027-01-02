import asyncio
import hashlib
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Literal
from urllib.parse import quote, unquote

import structlog
from fastapi import HTTPException
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as ConnectionPoolTimeoutError

from skyvern.forge import app
from skyvern.forge.request_logging import (
    AuthFailureReason,
    get_request_principal_state,
    set_request_auth_failure_reason,
    set_request_principal,
)
from skyvern.forge.sdk.db.exceptions import DatabaseConnectionUnavailableError
from skyvern.forge.sdk.schemas.organizations import OrganizationAuthTokenType

LOG = structlog.get_logger()

# ponytail: a failed identity lookup can hold the request for up to this bound.
BEARER_IDENTITY_TIMEOUT_SECONDS = 2.0


class AuthKind(StrEnum):
    api_key = "api_key"
    scoped_api_key = "scoped_api_key"
    ui_session = "ui_session"
    bearer = "bearer"
    # The key authorized the request; a valid bearer for the same organization supplied the user.
    api_key_and_bearer = "api_key_and_bearer"
    scoped_api_key_and_bearer = "scoped_api_key_and_bearer"
    member_api_key = "member_api_key"
    ui_session_and_bearer = "ui_session_and_bearer"


# A person signed in to the app, as opposed to a key acting for them or the organization.
INTERACTIVE_HUMAN_AUTH_KINDS = frozenset({AuthKind.bearer, AuthKind.ui_session, AuthKind.ui_session_and_bearer})


class BearerIdentityStatus(StrEnum):
    verified = "verified"
    no_bearer = "no_bearer"
    invalid_bearer = "invalid_bearer"
    organization_mismatch = "organization_mismatch"
    identity_provider_unconfigured = "identity_provider_unconfigured"
    lookup_failed = "lookup_failed"
    lookup_timed_out = "lookup_timed_out"


@dataclass(frozen=True)
class BearerIdentity:
    user_id: str
    # As found in the token, never normalized: the claim shapes spell one role differently.
    org_role: str | None = None
    org_role_claim: str | None = None
    token_has_organization_claim: bool | None = None
    app_role: str | None = None
    app_role_is_authoritative: bool = False
    impersonator_user_id: str | None = None


@dataclass(frozen=True)
class BearerIdentityResolution:
    identity: BearerIdentity | None
    status: BearerIdentityStatus


@dataclass(frozen=True)
class APIKeyAuthProfile:
    access_mode: Literal["full_org", "member", "scoped"]
    bound_user_id: str | None
    valid: bool
    scopes: frozenset[str] = frozenset()
    workflow_folder_grants: frozenset[str] = frozenset()
    reach: Literal["organization", "folders"] | None = None
    # A label for the audit log. It never decides what a key may do, so a new name doesn't refuse a cached key.
    name: str | None = field(default=None, compare=False)


@dataclass(frozen=True)
class RequestPrincipal:
    organization_id: str
    auth_kind: AuthKind
    user_id: str | None = None
    org_role: str | None = None
    org_role_claim: str | None = None
    token_has_organization_claim: bool | None = None
    # Last, so callers that build a principal positionally as (organization, kind, user, role) keep their meaning.
    api_key_token_id: str | None = None
    app_role: str | None = None
    app_role_is_authoritative: bool = False
    impersonator_user_id: str | None = None
    api_key_access_mode: str | None = None
    api_key_scopes: frozenset[str] = frozenset()
    api_key_folder_grants: frozenset[str] = frozenset()
    api_key_reach: Literal["organization", "folders"] | None = None
    # Rebuilt from stored ids for work nobody is present for, such as a run group check-back's turn.
    unattended: bool = False
    api_key_name: str | None = None


_SCOPED_API_KEY_ACTOR_PREFIX = "scoped_api_key:"
_MEMBER_API_KEY_ACTOR_PREFIX = "member_api_key:"
UNATTRIBUTED_TASK_ACTOR = "unattributed_task_actor"


def scoped_api_key_actor_id(token_id: str, user_id: str | None = None) -> str:
    encoded_user_id = f":{quote(user_id, safe='')}" if user_id else ""
    return f"{_SCOPED_API_KEY_ACTOR_PREFIX}{token_id}{encoded_user_id}"


def scoped_api_key_id_from_actor(actor_id: str | None) -> str | None:
    if actor_id is None or not actor_id.startswith(_SCOPED_API_KEY_ACTOR_PREFIX):
        return None
    token_id = actor_id.removeprefix(_SCOPED_API_KEY_ACTOR_PREFIX).partition(":")[0]
    return token_id or None


def scoped_api_key_user_id_from_actor(actor_id: str | None) -> str | None:
    if actor_id is None or not actor_id.startswith(_SCOPED_API_KEY_ACTOR_PREFIX):
        return None
    _, separator, encoded_user_id = actor_id.removeprefix(_SCOPED_API_KEY_ACTOR_PREFIX).partition(":")
    return unquote(encoded_user_id) if separator and encoded_user_id else None


def extract_clerk_impersonator_user_id(payload: Mapping[str, object]) -> str | None:
    """Extract Clerk's ``act.sub`` from a signature-verified payload."""
    act_claim = payload.get("act")
    user_id = act_claim.get("sub") if isinstance(act_claim, Mapping) else None
    return user_id if isinstance(user_id, str) and user_id else None


def synthetic_user_id(organization_id: str) -> str:
    return f"{organization_id}_user"


def requesting_user_id(organization_id: str) -> str | None:
    """The actor behind the live request, recorded like a Trigger owner; None for a background job."""
    return trigger_owner_id(get_request_principal(), organization_id)


_ResolutionKey = tuple[str, str | None, str | None, bytes | None]
_request_principal: ContextVar[tuple[_ResolutionKey, RequestPrincipal, BearerIdentityStatus] | None] = ContextVar(
    "request_principal", default=None
)


# Set by the route authorization dependency, which FastAPI resolves before the route's auth dependency.
pending_route_action: ContextVar[str | None] = ContextVar("pending_route_action", default=None)
# The route's handler as "module.function": a check that must name single routes cannot go by an action many share.
pending_route_handler: ContextVar[str | None] = ContextVar("pending_route_handler", default=None)
pending_stream_authorization: ContextVar[bool] = ContextVar("pending_stream_authorization", default=False)


def get_request_principal() -> RequestPrincipal | None:
    request_state = get_request_principal_state()
    if request_state is not None:
        return request_state.principal
    resolved = _request_principal.get()
    return resolved[1] if resolved else None


def bind_rebuilt_principal(principal: RequestPrincipal) -> None:
    """Bind a principal rebuilt from stored ids for work no request carries, marked unattended."""
    _request_principal.set(
        (
            (principal.organization_id, None, None, None),
            replace(principal, unattended=True),
            BearerIdentityStatus.verified,
        )
    )


def is_interactive_human(principal: RequestPrincipal | None) -> bool:
    return principal is not None and principal.auth_kind in INTERACTIVE_HUMAN_AUTH_KINDS and not principal.unattended


def human_user_id(principal: RequestPrincipal | None, organization_id: str) -> str | None:
    """The person behind the request (a bearer user, or the member a member-bound key acts as); None for organization
    API keys, which act for the whole organization."""
    if (
        principal is None
        or principal.organization_id != organization_id
        or principal.auth_kind
        not in {
            AuthKind.bearer,
            AuthKind.ui_session,
            AuthKind.ui_session_and_bearer,
            AuthKind.member_api_key,
            AuthKind.scoped_api_key_and_bearer,
        }
        or principal.user_id is None
        or principal.user_id == synthetic_user_id(organization_id)
    ):
        return None
    return principal.user_id


# API keys, staff impersonation and non-interactive callers never count as an account's owner.
def interactive_human_user_id(principal: RequestPrincipal | None, organization_id: str) -> str | None:
    if principal is None or principal.impersonator_user_id is not None or not is_interactive_human(principal):
        return None
    return human_user_id(principal, organization_id)


def reject_non_admin_api_key_secret_access(principal: RequestPrincipal | None) -> None:
    if not isinstance(principal, RequestPrincipal):
        return
    if (
        principal.auth_kind
        in {
            AuthKind.member_api_key,
            AuthKind.scoped_api_key,
            AuthKind.scoped_api_key_and_bearer,
        }
        or principal.api_key_access_mode == "scoped"
    ):
        raise HTTPException(
            status_code=403, detail="Organization API-key secrets are unavailable to member or scoped keys"
        )


async def resolve_api_key_profile_identity(organization_id: str, token_id: str) -> APIKeyAuthProfile:
    try:
        profile = await app.AGENT_FUNCTION.resolve_api_key_profile(organization_id, token_id)
    except Exception as exc:
        LOG.warning("Failed to resolve API key profile", exc_info=True)
        if isinstance(exc, (OperationalError, ConnectionPoolTimeoutError, DatabaseConnectionUnavailableError)):
            # The database gave no answer, so the key may be good. Clients retry a 503 but give up on a 401.
            raise HTTPException(
                status_code=503, detail="API key validation temporarily unavailable", headers={"Retry-After": "1"}
            ) from None
        set_request_auth_failure_reason(AuthFailureReason.invalid, api_key_token_id=token_id)
        raise HTTPException(status_code=401, detail="Invalid credentials") from None
    if profile is None:
        set_request_auth_failure_reason(AuthFailureReason.not_found, api_key_token_id=token_id)
        raise HTTPException(status_code=401, detail="Invalid credentials")
    if not profile.valid:
        set_request_auth_failure_reason(AuthFailureReason.invalid, api_key_token_id=token_id)
        raise HTTPException(status_code=401, detail="Invalid credentials")
    if (
        profile.access_mode not in {"full_org", "member", "scoped"}
        or (profile.access_mode == "member" and not profile.bound_user_id)
        or (profile.access_mode == "scoped" and profile.reach not in {"organization", "folders"})
        or (profile.access_mode == "scoped" and profile.reach == "folders" and not profile.workflow_folder_grants)
    ):
        set_request_auth_failure_reason(AuthFailureReason.invalid, api_key_token_id=token_id)
        raise HTTPException(status_code=401, detail="Invalid credentials")
    return profile


async def resolve_bearer_identity_with_timeout(
    resolver: Callable[..., Awaitable[BearerIdentityResolution]],
    bearer_token: str,
    organization_id: str,
    *,
    bearer_authenticated: bool,
) -> BearerIdentityResolution:
    try:
        resolution = await asyncio.wait_for(
            resolver(bearer_token, organization_id, bearer_authenticated=bearer_authenticated),
            timeout=BEARER_IDENTITY_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        return BearerIdentityResolution(None, BearerIdentityStatus.lookup_timed_out)
    except HTTPException:
        return BearerIdentityResolution(None, BearerIdentityStatus.invalid_bearer)
    except Exception:
        LOG.warning("Failed to resolve the bearer identity for the request principal", exc_info=True)
        return BearerIdentityResolution(None, BearerIdentityStatus.lookup_failed)
    return (
        resolution
        if isinstance(resolution, BearerIdentityResolution)
        else BearerIdentityResolution(None, BearerIdentityStatus.lookup_failed)
    )


async def _resolve_bearer_identity(
    bearer_token: str, organization_id: str, *, bearer_authenticated: bool
) -> BearerIdentityResolution:
    return await resolve_bearer_identity_with_timeout(
        app.AGENT_FUNCTION.resolve_bearer_identity,
        bearer_token,
        organization_id,
        bearer_authenticated=bearer_authenticated,
    )


def _auth_kind(api_key_type: OrganizationAuthTokenType | None, has_user: bool) -> AuthKind:
    if api_key_type is None:
        return AuthKind.bearer
    if api_key_type == OrganizationAuthTokenType.ui_session:
        return AuthKind.ui_session_and_bearer if has_user else AuthKind.ui_session
    return AuthKind.api_key_and_bearer if has_user else AuthKind.api_key


def _build_request_principal(
    organization_id: str,
    api_key_type: OrganizationAuthTokenType | None,
    api_key_token_id: str | None,
    identity: BearerIdentity | None,
    member_user_id: str | None,
    api_key_profile: APIKeyAuthProfile | None,
) -> RequestPrincipal:
    member_key = member_user_id is not None
    scoped_key = api_key_profile is not None and api_key_profile.access_mode == "scoped"
    if member_key:
        auth_kind = AuthKind.member_api_key
    elif scoped_key:
        auth_kind = AuthKind.scoped_api_key_and_bearer if identity else AuthKind.scoped_api_key
    else:
        auth_kind = _auth_kind(api_key_type, identity is not None)
    return RequestPrincipal(
        organization_id=organization_id,
        auth_kind=auth_kind,
        api_key_token_id=api_key_token_id,
        user_id=member_user_id or (identity.user_id if identity else None),
        org_role="org:member" if member_user_id is not None else (identity.org_role if identity else None),
        org_role_claim=identity.org_role_claim if identity else None,
        token_has_organization_claim=(
            True if member_key else (identity.token_has_organization_claim if identity else None)
        ),
        app_role=identity.app_role if identity else None,
        app_role_is_authoritative=identity.app_role_is_authoritative if identity else False,
        impersonator_user_id=identity.impersonator_user_id if identity else None,
        api_key_access_mode=api_key_profile.access_mode if api_key_profile else None,
        api_key_scopes=api_key_profile.scopes if api_key_profile else frozenset(),
        api_key_folder_grants=api_key_profile.workflow_folder_grants if api_key_profile else frozenset(),
        api_key_reach=api_key_profile.reach if api_key_profile else None,
        api_key_name=api_key_profile.name if api_key_profile else None,
    )


async def resolve_request_principal(
    organization_id: str,
    *,
    api_key_type: OrganizationAuthTokenType | None = None,
    api_key_token_id: str | None = None,
    api_key_profile: APIKeyAuthProfile | None = None,
    api_key_profile_resolved: bool = False,
    bearer_token: str | None = None,
) -> RequestPrincipal:
    """Resolve and role-check the caller; without api_key_type, the caller must already have authenticated the bearer.

    The role lookup skips its sign-out check for a bearer-only call, so an unchecked bearer would keep its role.
    """
    principal = await _resolve_request_principal(
        organization_id,
        api_key_type=api_key_type,
        api_key_token_id=api_key_token_id,
        api_key_profile=api_key_profile,
        api_key_profile_resolved=api_key_profile_resolved,
        bearer_token=bearer_token,
    )
    role_check = app.AGENT_FUNCTION.enforce_request_role
    if pending_stream_authorization.get():
        role_check = getattr(app.AGENT_FUNCTION, "enforce_stream_request_role", role_check)
    await role_check(principal, pending_route_action.get(), _bearer_identity_status())
    return principal


async def enforce_principal_role(principal: RequestPrincipal | None, action: str) -> RequestPrincipal:
    """The role check the route auth dependency runs, for a write reached without that dependency."""
    if principal is None:
        raise HTTPException(status_code=403, detail="This action requires an authenticated requester")
    await app.AGENT_FUNCTION.enforce_request_role(principal, action, _bearer_identity_status())
    return principal


def _bearer_identity_status() -> BearerIdentityStatus | None:
    request_state = get_request_principal_state()
    if request_state is not None and request_state.bearer_identity_status is not None:
        return BearerIdentityStatus(request_state.bearer_identity_status)
    resolved = _request_principal.get()
    return resolved[2] if resolved else None


async def _resolve_request_principal(
    organization_id: str,
    *,
    api_key_type: OrganizationAuthTokenType | None = None,
    api_key_token_id: str | None = None,
    api_key_profile: APIKeyAuthProfile | None = None,
    api_key_profile_resolved: bool = False,
    bearer_token: str | None = None,
) -> RequestPrincipal:
    """Resolve the caller's identity and fail closed when an API-key profile is invalid."""
    member_user_id: str | None = None
    if api_key_type == OrganizationAuthTokenType.api and api_key_token_id:
        if not api_key_profile_resolved:
            api_key_profile = await resolve_api_key_profile_identity(organization_id, api_key_token_id)
        elif api_key_profile is None:
            raise HTTPException(status_code=401, detail="Invalid credentials")
        if api_key_profile.access_mode == "member":
            member_user_id = api_key_profile.bound_user_id

    bearer_hash = hashlib.sha256(bearer_token.encode()).digest() if bearer_token else None
    resolution_key = (
        organization_id,
        api_key_type.value if api_key_type is not None else None,
        api_key_token_id,
        bearer_hash,
    )
    identity_key = (organization_id, bearer_hash)
    request_state = get_request_principal_state()
    if request_state is not None:
        async with request_state.principal_resolution_lock:
            if request_state.principal is not None and member_user_id is None:
                set_request_principal(
                    request_state.principal,
                    identity_key,
                    request_state.bearer_identity_status or BearerIdentityStatus.no_bearer.value,
                )
                return request_state.principal

            identity_result = (
                await _resolve_bearer_identity(bearer_token, organization_id, bearer_authenticated=api_key_type is None)
                if bearer_token and member_user_id is None
                else BearerIdentityResolution(None, BearerIdentityStatus.no_bearer)
            )
            principal = _build_request_principal(
                organization_id,
                api_key_type,
                api_key_token_id,
                identity_result.identity,
                member_user_id,
                api_key_profile,
            )
            set_request_principal(principal, identity_key, identity_result.status.value)
            return principal

    resolved = _request_principal.get()
    if resolved is not None and resolved[0] == resolution_key:
        return resolved[1]

    identity_result = (
        await _resolve_bearer_identity(bearer_token, organization_id, bearer_authenticated=api_key_type is None)
        if bearer_token and member_user_id is None
        else BearerIdentityResolution(None, BearerIdentityStatus.no_bearer)
    )
    principal = _build_request_principal(
        organization_id,
        api_key_type,
        api_key_token_id,
        identity_result.identity,
        member_user_id,
        api_key_profile,
    )
    _request_principal.set((resolution_key, principal, identity_result.status))
    return principal


def api_key_actor_id(organization_id: str) -> str | None:
    """The actor a key authorized the live request as: the org's admin-equivalent synthetic user for an organization
    key, even with a bearer that names a narrower member, or the member a member-bound key acts as; None otherwise."""
    principal = get_request_principal()
    if principal is None or principal.organization_id != organization_id:
        return None
    if principal.api_key_access_mode == "scoped" and principal.api_key_token_id:
        return scoped_api_key_actor_id(principal.api_key_token_id, human_user_id(principal, organization_id))
    if principal.auth_kind == AuthKind.member_api_key:
        return human_user_id(principal, organization_id)
    return (
        synthetic_user_id(organization_id)
        if principal.auth_kind in {AuthKind.api_key, AuthKind.api_key_and_bearer}
        else None
    )


def key_requester_id(principal: RequestPrincipal | None, organization_id: str) -> str | None:
    """Record key provenance separately from the human who owns a resource."""
    if principal is None or principal.organization_id != organization_id:
        return None
    if principal.auth_kind == AuthKind.member_api_key:
        return (
            f"{_MEMBER_API_KEY_ACTOR_PREFIX}{principal.api_key_token_id}"
            if principal.api_key_token_id
            else UNATTRIBUTED_TASK_ACTOR
        )
    if principal.api_key_access_mode == "scoped":
        return (
            scoped_api_key_actor_id(principal.api_key_token_id, human_user_id(principal, organization_id))
            if principal.api_key_token_id
            else UNATTRIBUTED_TASK_ACTOR
        )
    if principal.auth_kind in {AuthKind.api_key, AuthKind.api_key_and_bearer}:
        return synthetic_user_id(organization_id)
    return None


def task_requester_id(organization_id: str) -> str:
    principal = get_request_principal()
    if principal is None or principal.organization_id != organization_id:
        return UNATTRIBUTED_TASK_ACTOR
    if principal.api_key_access_mode == "scoped" and not principal.api_key_token_id:
        return UNATTRIBUTED_TASK_ACTOR
    if principal.auth_kind == AuthKind.member_api_key:
        return (
            f"{_MEMBER_API_KEY_ACTOR_PREFIX}{principal.api_key_token_id}"
            if principal.api_key_token_id
            else UNATTRIBUTED_TASK_ACTOR
        )
    return api_key_actor_id(organization_id) or trigger_owner_id(principal, organization_id) or UNATTRIBUTED_TASK_ACTOR


def member_api_key_id_from_actor(actor_id: str) -> str | None:
    if not actor_id.startswith(_MEMBER_API_KEY_ACTOR_PREFIX):
        return None
    return actor_id.removeprefix(_MEMBER_API_KEY_ACTOR_PREFIX) or None


def trigger_owner_id(principal: RequestPrincipal | None, organization_id: str) -> str | None:
    """Owner recorded on schedules and run groups; an API key records the org's admin-equivalent synthetic user."""
    if principal is None or principal.organization_id != organization_id:
        return None
    if principal.auth_kind in {AuthKind.api_key, AuthKind.api_key_and_bearer}:
        return synthetic_user_id(organization_id)
    # An unidentified UI session stays ownerless, so its runs fail closed in restricted folders.
    return human_user_id(principal, organization_id)

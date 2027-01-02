import asyncio
import hmac
import time
import weakref
from collections.abc import Awaitable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import partial
from typing import Annotated, Any, Protocol

import structlog
from cachetools import TTLCache
from fastapi import Depends, Header, HTTPException, status
from jwt.exceptions import PyJWTError
from opentelemetry import trace
from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.request_logging import (
    AuthFailureReason,
    clear_request_api_key_telemetry,
    get_request_principal_state,
    set_request_api_key_generation,
    set_request_api_key_hint,
    set_request_auth_failure_reason,
    set_request_organization,
)
from skyvern.forge.sdk.api.llm.us_only import hold_context_to_us_only
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.organization_age_cache import remember_organization_created_at
from skyvern.forge.sdk.core.security import (
    ApiKeyGeneration,
    api_key_generation,
    api_key_hint,
    api_key_lookup_digest,
    decode_signed_token,
    stored_api_key_lookup_digests,
    unverified_jti_key_claims,
)
from skyvern.forge.sdk.db.agent_db import AgentDB
from skyvern.forge.sdk.db.exceptions import is_connection_failure
from skyvern.forge.sdk.models import TokenPayload
from skyvern.forge.sdk.schemas.organizations import Organization, OrganizationAuthToken, OrganizationAuthTokenType
from skyvern.forge.sdk.services.request_principal import (
    APIKeyAuthProfile,
    AuthKind,
    get_request_principal,
    human_user_id,
    resolve_api_key_profile_identity,
    resolve_request_principal,
    synthetic_user_id,
)
from skyvern.forge.sdk.workflow.models.tags import CallerType

LOG = structlog.get_logger()

AUTHENTICATION_TTL = 60  # one minute
CACHE_SIZE = 128
SKYVERN_UI_USER_AGENT = "skyvern-ui"
POSTHOG_ATTRIBUTION_HEADER = "X-PostHog-Attribution"
# Older CLIs recognize these errors by their prefixes.
_MISSING_API_KEY_DETAIL = (
    "Invalid credentials. No API key was sent. Send it in the header x-api-key. "
    "On Skyvern Cloud, you get one at https://app.skyvern.com/settings/api-keys"
)
_INVALID_API_KEY_DETAIL = (
    "Could not validate credentials. This API key isn't valid. "
    "On Skyvern Cloud, copy it again from https://app.skyvern.com/settings/api-keys"
)
_API_KEY_VALIDATION_RETRY_EXHAUSTED_MESSAGE = "API key validation temporarily unavailable"
_API_KEY_VALIDATION_MAX_RETRIES = 2
_API_KEY_VALIDATION_RETRY_DELAY_SECONDS = 0.25
_API_KEY_VALIDATION_TIMEOUT_SECONDS = 2.0
_SAFE_JWT_ERROR_REASONS = {
    "Not enough segments",
    "Invalid payload padding",
    "Invalid header padding",
    "Invalid crypto padding",
    "Signature verification failed",
    "Invalid header string: must be a json object",
}


@dataclass
class ApiKeyValidationResult:
    organization: Organization
    payload: TokenPayload
    token: OrganizationAuthToken


class APIKeyStateRejected(HTTPException):
    """An API key failed a fresh database state check."""


def _api_key_fix_hint(*, expired: bool) -> str:
    try:
        agent_function = app.AGENT_FUNCTION
    except RuntimeError:
        # The CDP proxy authenticates API keys without starting a ForgeApp.
        agent_function = None
    hint = agent_function.api_key_fix_hint(expired=expired) if agent_function is not None else None
    return hint or "Use a current API key from your Skyvern server configuration."


def _revoked_api_key_detail() -> str:
    return f"This API key was revoked. {_api_key_fix_hint(expired=False)}"


def _expired_api_key_detail(expires_at: datetime | int | None) -> str:
    when = ""
    # A signed exp claim can still be outside the range datetime accepts.
    try:
        if isinstance(expires_at, int):
            expires_at = datetime.fromtimestamp(expires_at, UTC)
        if expires_at is not None:
            expires_at = expires_at.replace(tzinfo=expires_at.tzinfo or UTC).astimezone(UTC)
            when = f" on {expires_at:%b} {expires_at.day}, {expires_at.year}"
    except (OverflowError, OSError, ValueError):
        pass
    return f"This API key expired{when}. {_api_key_fix_hint(expired=True)}"


@dataclass(frozen=True)
class _CachedOrganizationAuth:
    organization: Organization
    token_id: str
    api_key_profile: APIKeyAuthProfile


def _normalize_api_key_with_flags(raw_api_key: str) -> tuple[str, dict[str, bool]]:
    normalized = raw_api_key
    flags = {
        "api_key_had_whitespace_padding": False,
        "api_key_had_bearer_prefix": False,
        "api_key_had_outer_quotes": False,
    }

    def _strip_and_track(value: str) -> str:
        stripped = value.strip()
        if stripped != value:
            flags["api_key_had_whitespace_padding"] = True
        return stripped

    # At most three wrapper layers matter here: whitespace, Bearer prefix, outer quotes.
    for _ in range(3):
        updated = normalized

        updated = _strip_and_track(updated)

        if updated[:7].lower() == "bearer ":
            flags["api_key_had_bearer_prefix"] = True
            updated = _strip_and_track(updated[7:])

        if len(updated) >= 2 and updated[0] == updated[-1] and updated[0] in {"'", '"'}:
            flags["api_key_had_outer_quotes"] = True
            updated = _strip_and_track(updated[1:-1])

        if updated == normalized:
            break
        normalized = updated

    return normalized, flags


def record_api_key_hint(x_api_key: str | None) -> None:
    if x_api_key is not None:
        set_request_api_key_hint(lambda: api_key_hint(_normalize_api_key_with_flags(x_api_key)[0]))


def _get_api_key_debug_fields(
    raw_api_key: str | None, normalized_api_key: str | None, flags: dict[str, bool] | None
) -> dict[str, bool | int | str | None]:
    if raw_api_key is None or normalized_api_key is None or flags is None:
        return {
            "api_key_original_length": None,
            "api_key_normalized_length": None,
            "api_key_raw_segment_count": None,
            "api_key_normalized_segment_count": None,
            "api_key_had_whitespace_padding": None,
            "api_key_had_bearer_prefix": None,
            "api_key_had_outer_quotes": None,
            "api_key_was_normalized": None,
            "normalized_api_key_decodes": None,
            "normalized_api_key_would_be_expired": None,
            "normalized_api_key_error_type": None,
            "normalized_api_key_error_reason": None,
        }

    debug_fields: dict[str, bool | int | str | None] = {
        "api_key_original_length": len(raw_api_key),
        "api_key_normalized_length": len(normalized_api_key),
        "api_key_raw_segment_count": raw_api_key.count(".") + 1 if raw_api_key else 0,
        "api_key_normalized_segment_count": normalized_api_key.count(".") + 1 if normalized_api_key else 0,
        "api_key_had_whitespace_padding": flags["api_key_had_whitespace_padding"],
        "api_key_had_bearer_prefix": flags["api_key_had_bearer_prefix"],
        "api_key_had_outer_quotes": flags["api_key_had_outer_quotes"],
        "api_key_was_normalized": normalized_api_key != raw_api_key,
        "normalized_api_key_decodes": None,
        "normalized_api_key_would_be_expired": None,
        "normalized_api_key_error_type": None,
        "normalized_api_key_error_reason": None,
    }
    if not normalized_api_key or normalized_api_key == raw_api_key:
        return debug_fields

    try:
        # Diagnostic only: determine whether the token shape is valid regardless of expiry.
        payload = decode_signed_token(normalized_api_key)
        api_key_data = TokenPayload(**payload)
        debug_fields["normalized_api_key_decodes"] = True
        debug_fields["normalized_api_key_would_be_expired"] = api_key_data.exp < time.time()
    # Diagnostic code should never change the main 403 path.
    except Exception as exc:
        debug_fields["normalized_api_key_decodes"] = False
        debug_fields["normalized_api_key_error_type"] = type(exc).__name__
        debug_fields["normalized_api_key_error_reason"] = _get_safe_auth_error_reason(exc)

    return debug_fields


def _get_safe_auth_error_reason(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        locations = [tuple(error["loc"]) for error in exc.errors()]
        return f"{exc.error_count()} validation error(s): {locations}"

    if isinstance(exc, PyJWTError):
        message = str(exc)
        if message in _SAFE_JWT_ERROR_REASONS:
            return message

    return type(exc).__name__


async def get_current_org(
    x_api_key: Annotated[
        str | None,
        Header(
            description="Skyvern API key for authentication. API key can be found at https://app.skyvern.com/settings."
        ),
    ] = None,
    authorization: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_posthog_attribution: Annotated[
        str | None,
        Header(alias=POSTHOG_ATTRIBUTION_HEADER, include_in_schema=False),
    ] = None,
    user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_fern_language: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> Organization:
    if not x_api_key and not authorization:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_MISSING_API_KEY_DETAIL,
        )
    organization = None
    if x_api_key:
        organization = await get_current_org_cached(
            x_api_key,
            app.DATABASE,
            user_agent=user_agent,
            fern_language=x_fern_language,
            authorization=authorization,
        )
    elif authorization:
        organization = await authenticate_helper(
            authorization,
            attribution_header=x_posthog_attribution,
        )

    if organization:
        apply_request_org_context(organization)
        return organization
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Invalid credentials",
    )


def apply_request_org_context(organization: Organization) -> None:
    """Populate skyvern_context, the api.raw_request record, and the OTEL span with the org.

    Every request-scoped auth path funnels through here so a cache hit — which
    short-circuits the per-helper context-setting — still leaves a consistent
    request-scoped identity for downstream routes and for request logging.
    """
    org_age = None
    try:
        org_age = skyvern_context.compute_org_age(organization.created_at)
        # An authenticated org may come from an auth cache rather than a fresh row load.
        remember_organization_created_at(organization.organization_id, organization.created_at)
        ctx = skyvern_context.current()
        if ctx:
            ctx.organization_id = organization.organization_id
            ctx.organization_name = organization.organization_name
            ctx.org_age = org_age
    except Exception:
        pass
    hold_context_to_us_only(organization)
    # The request-logging middleware sits outside skyvern_context, so it needs its own stamp.
    set_request_organization(organization.organization_id, organization.organization_name, org_age)
    if not settings.OTEL_ENABLED:
        return
    try:
        span = trace.get_current_span()
        if span:
            span.set_attribute("organization_id", organization.organization_id)
            if organization.organization_name:
                span.set_attribute("organization_name", organization.organization_name)
    except Exception:
        pass  # OTEL must never fail auth.


async def get_current_org_with_api_key(
    x_api_key: Annotated[str | None, Header()] = None,
    user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_fern_language: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> Organization:
    if not x_api_key:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_MISSING_API_KEY_DETAIL,
        )
    return await get_current_org_cached(
        x_api_key,
        app.DATABASE,
        user_agent=user_agent,
        fern_language=x_fern_language,
    )


def credential_route_token_types() -> tuple[OrganizationAuthTokenType, ...]:
    token_types: tuple[OrganizationAuthTokenType, ...] = (OrganizationAuthTokenType.api,)
    if app.AGENT_FUNCTION.credential_routes_accept_ui_session():
        token_types += (OrganizationAuthTokenType.ui_session,)
    return token_types


async def _get_current_org_for_token_types(
    x_api_key: str | None,
    authorization: str | None,
    token_types: Sequence[OrganizationAuthTokenType],
    *,
    user_agent: str | None = None,
    fern_language: str | None = None,
) -> Organization:
    if authorization:
        try:
            organization = await _authenticate_bearer_organization(authorization)
        except HTTPException:
            if not x_api_key:
                raise
        else:
            bearer_token = extract_bearer_token(authorization)
            scoped_api_key: _CachedOrganizationAuth | None = None
            if x_api_key:
                try:
                    token_payload = _decode_token_before_cache(x_api_key)
                except HTTPException:
                    # Credential routes have always preferred a valid bearer to an invalid extra key.
                    pass
                else:
                    if not _claims_ui_session(token_payload):
                        try:
                            validation = await resolve_org_from_api_key(
                                x_api_key,
                                app.DATABASE,
                                token_types=(OrganizationAuthTokenType.api,),
                                user_agent=user_agent,
                                fern_language=fern_language,
                                allow_scoped_key=True,
                            )
                        except HTTPException:
                            # An invalid extra key does not displace an otherwise valid bearer.
                            pass
                        else:
                            profile = await resolve_api_key_profile_identity(
                                validation.organization.organization_id, validation.token.id
                            )
                            if profile.access_mode == "scoped":
                                scoped_api_key = _CachedOrganizationAuth(
                                    validation.organization, validation.token.id, profile
                                )

            if scoped_api_key:
                if scoped_api_key.organization.organization_id != organization.organization_id:
                    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid credentials")
                await resolve_request_principal(
                    organization.organization_id,
                    api_key_type=OrganizationAuthTokenType.api,
                    api_key_token_id=scoped_api_key.token_id,
                    api_key_profile=scoped_api_key.api_key_profile,
                    api_key_profile_resolved=True,
                    bearer_token=bearer_token,
                )
            else:
                clear_request_api_key_telemetry()
                await resolve_request_principal(organization.organization_id, bearer_token=bearer_token)
            return organization
    if not x_api_key:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_MISSING_API_KEY_DETAIL,
        )
    validation = await resolve_org_from_api_key(
        x_api_key,
        app.DATABASE,
        token_types=token_types,
        user_agent=user_agent,
        fern_language=fern_language,
        allow_scoped_key=True,
    )
    apply_request_org_context(validation.organization)
    api_key_profile = (
        await resolve_api_key_profile_identity(validation.organization.organization_id, validation.token.id)
        if validation.token.token_type == OrganizationAuthTokenType.api
        else None
    )
    await resolve_request_principal(
        validation.organization.organization_id,
        api_key_type=_api_key_type(_decode_token_before_cache(x_api_key)),
        api_key_token_id=(
            validation.token.id if validation.token.token_type == OrganizationAuthTokenType.api else None
        ),
        api_key_profile=api_key_profile,
        api_key_profile_resolved=api_key_profile is not None,
        bearer_token=extract_bearer_token(authorization),
    )
    return validation.organization


async def get_current_org_for_credential_routes(
    # Header declaration must match get_current_org exactly: these dependencies are swapped on
    # published routes, and any difference rewrites the committed OpenAPI document.
    x_api_key: Annotated[
        str | None,
        Header(
            description="Skyvern API key for authentication. API key can be found at https://app.skyvern.com/settings."
        ),
    ] = None,
    authorization: Annotated[str | None, Header(include_in_schema=False)] = None,
    user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_fern_language: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> Organization:
    """Credential-bearing routes: a full API token or an interactive session in cloud.

    Prefers ``authorization`` — unlike get_current_org, which prefers x-api-key — because the
    cloud dashboard sends both and its x-api-key is the ui_session token being excluded there.
    """
    return await _get_current_org_for_token_types(
        x_api_key,
        authorization,
        credential_route_token_types(),
        user_agent=user_agent,
        fern_language=x_fern_language,
    )


async def get_current_org_for_email_forwarding(
    current_org: Organization = Depends(get_current_org_for_credential_routes),
) -> Organization:
    if not await app.AGENT_FUNCTION.ensure_email_forwarding_management_available(current_org.organization_id):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Email 2FA forwarding requires the Pro plan.",
        )
    return current_org


async def get_current_org_with_api_token(
    organization_id: str,
    x_api_key: Annotated[str | None, Header()] = None,
    authorization: Annotated[str | None, Header(include_in_schema=False)] = None,
    user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_fern_language: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> Organization:
    current_org = await _get_current_org_for_token_types(
        x_api_key,
        authorization,
        (OrganizationAuthTokenType.api,),
        user_agent=user_agent,
        fern_language=x_fern_language,
    )
    if organization_id != current_org.organization_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have permission to access this organization",
        )
    return current_org


async def get_current_org_with_authentication(
    authorization: Annotated[str | None, Header()] = None,
    x_posthog_attribution: Annotated[
        str | None,
        Header(alias=POSTHOG_ATTRIBUTION_HEADER, include_in_schema=False),
    ] = None,
) -> Organization:
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid credentials",
        )
    return await authenticate_helper(
        authorization,
        attribution_header=x_posthog_attribution,
    )


def extract_bearer_token(authorization: str | None) -> str | None:
    """Return the bearer token, or None for any other scheme.

    Self-hosted deployments commonly gate the UI origin with HTTP basic auth, so the browser
    attaches ``Authorization: Basic ...`` to same-origin API calls too. Treating that as a
    Skyvern token rejects the request with an auth-method error that hides the real cause.
    """
    if not authorization:
        return None
    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.lower() != "bearer":
        return None
    token = token.strip()
    return token or None


async def authenticate_helper(
    authorization: str,
    attribution_header: str | None = None,
) -> Organization:
    organization = await _authenticate_bearer_organization(authorization, attribution_header)
    await resolve_request_principal(organization.organization_id, bearer_token=extract_bearer_token(authorization))
    return organization


async def _authenticate_bearer_organization(
    authorization: str,
    attribution_header: str | None = None,
) -> Organization:
    token = extract_bearer_token(authorization)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid credentials",
        )
    authentication_function = app.authentication_function
    if not authentication_function:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid authentication method",
        )
    organization = await authentication_function(token, attribution_header)
    if not organization:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid credentials",
        )

    apply_request_org_context(organization)
    return organization


async def get_current_user_id(
    authorization: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_api_key: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
    user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_fern_language: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> str:
    # Try authorization header first, but only if the authentication function is configured
    if authorization and app.authenticate_user_function:
        return await authenticate_user_helper(authorization)

    # Fall back to API key + skyvern-ui user agent
    if x_api_key and x_user_agent == SKYVERN_UI_USER_AGENT:
        organization = await get_current_org_cached(
            x_api_key,
            app.DATABASE,
            user_agent=user_agent,
            fern_language=x_fern_language,
            authorization=authorization,
        )
        if organization:
            return synthetic_user_id(organization.organization_id)

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Invalid credentials",
    )


async def get_debug_session_owner_id(
    current_org: Annotated[Organization, Depends(get_current_org)],
    authorization: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_api_key: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
    user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_fern_language: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> str:
    """The user a debug session belongs to. Unlike get_current_user_id, organization and member API keys qualify
    without the UI user agent; a scoped key without a verified bearer never does, whatever its user agent."""
    principal = get_request_principal()
    if principal is not None and principal.auth_kind == AuthKind.scoped_api_key:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Scoped API keys cannot open a debug session; use an organization or member API key.",
        )
    if authorization and app.authenticate_user_function:
        return await authenticate_user_helper(authorization)
    if principal is not None and principal.organization_id == current_org.organization_id:
        if principal.auth_kind == AuthKind.member_api_key:
            member_user_id = human_user_id(principal, current_org.organization_id)
            if member_user_id:
                return member_user_id
        elif principal.auth_kind == AuthKind.api_key:
            return synthetic_user_id(current_org.organization_id)
    return await get_current_user_id(
        authorization=authorization,
        x_api_key=x_api_key,
        x_user_agent=x_user_agent,
        user_agent=user_agent,
        x_fern_language=x_fern_language,
    )


async def get_current_user_id_or_none(
    authorization: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_api_key: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
    user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_fern_language: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> str | None:
    """Best-effort caller resolution for write attribution; never rejects the request."""
    principal = get_request_principal()
    if principal is not None and principal.auth_kind == AuthKind.member_api_key:
        return human_user_id(principal, principal.organization_id)
    request_identity = get_request_principal_state()
    api_key_telemetry = (
        (
            request_identity.api_key_generation,
            request_identity.auth_failure_reason,
            request_identity.api_key_hint,
            request_identity.api_key_token_id,
        )
        if request_identity is not None
        else None
    )
    try:
        user_id = await get_current_user_id(
            authorization=authorization,
            x_api_key=x_api_key,
            x_user_agent=x_user_agent,
            user_agent=user_agent,
            x_fern_language=x_fern_language,
        )
        # Org auth prefers x-api-key while the user comes from the bearer; only stamp verified members of the key org.
        if user_id and authorization and x_api_key and app.authenticate_user_function:
            key_org = await get_current_org_cached(
                x_api_key,
                app.DATABASE,
                user_agent=user_agent,
                fern_language=x_fern_language,
                authorization=authorization,
            )
            is_member = await app.AGENT_FUNCTION.validate_user_organization_membership(
                user_id=user_id,
                organization_id=key_org.organization_id,
                bearer_token=extract_bearer_token(authorization),
            )
            if not is_member:
                LOG.warning(
                    "Skipping write attribution: bearer user membership in the api key org is not verified",
                    organization_id=key_org.organization_id,
                )
                return None
        return user_id
    except HTTPException:
        return None
    except Exception:
        LOG.warning("Failed to resolve user for write attribution", exc_info=True)
        return None
    finally:
        if request_identity is not None and api_key_telemetry is not None:
            (
                request_identity.api_key_generation,
                request_identity.auth_failure_reason,
                request_identity.api_key_hint,
                request_identity.api_key_token_id,
            ) = api_key_telemetry


async def get_current_user_id_with_authentication(
    authorization: Annotated[str | None, Header()] = None,
) -> str:
    if not authorization:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid credentials",
        )
    return await authenticate_user_helper(authorization)


async def authenticate_user_helper(authorization: str) -> str:
    token = extract_bearer_token(authorization)
    if not token:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid credentials",
        )
    if not app.authenticate_user_function:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid user authentication method",
        )
    user_id = await app.authenticate_user_function(token)
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid credentials",
        )
    return user_id


def _validate_token_expiry(token_payload: TokenPayload) -> None:
    if token_payload.exp <= time.time():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Auth token is expired",
        )


def _api_key_expired(expires_at: datetime | None) -> bool:
    if expires_at is None:
        return False
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return expires_at <= datetime.now(UTC)


class LookupDigestResolver(Protocol):
    def __call__(
        self, organization_id: str, lookup_digest: str, *, include_revoked: bool = False
    ) -> Awaitable[OrganizationAuthToken | None]: ...


def _lookup_digest_resolver(db: AgentDB, resolver: LookupDigestResolver | None) -> LookupDigestResolver:
    return resolver or partial(app.AGENT_FUNCTION.resolve_api_key_by_lookup_digest, db)


async def _resolve_api_key_by_lookup_digest(
    x_api_key: str, organization_id: str, resolver: LookupDigestResolver
) -> OrganizationAuthToken | None:
    for lookup_digest in stored_api_key_lookup_digests(x_api_key):
        token = await resolver(organization_id, lookup_digest)
        if token is not None:
            return token
    return None


@dataclass(frozen=True)
class _ExactMatch:
    """An HS256 API key with a jti, and the stored key that equals it, if there is one."""

    claims: dict[str, Any]
    stored: OrganizationAuthToken | None


# A client that keeps sending a key we do not have costs one lookup per entry lifetime.
_unknown_jti_keys: TTLCache = TTLCache(maxsize=4096, ttl=30)


async def _find_exact_match(
    x_api_key: str, token_types: Sequence[OrganizationAuthTokenType], resolver: LookupDigestResolver
) -> _ExactMatch | None:
    """Look up a key that may be accepted by an exact match. None when only its signature can decide."""
    if settings.API_KEY_JTI_CHECK == "signature" or not x_api_key or OrganizationAuthTokenType.api not in token_types:
        return None
    claims = unverified_jti_key_claims(x_api_key)
    if claims is None:
        return None
    lookup_digest = api_key_lookup_digest(x_api_key)
    if lookup_digest in _unknown_jti_keys:
        return _ExactMatch(claims, None)
    try:
        stored = await resolver(claims["sub"], lookup_digest, include_revoked=True)
    except Exception as exc:
        if settings.API_KEY_JTI_CHECK == "exact_match":
            raise
        LOG.warning("Could not compare the two API key checks", error_type=type(exc).__name__)
        return None
    if stored is None or not hmac.compare_digest(stored.token, x_api_key):
        _unknown_jti_keys[lookup_digest] = True
        return _ExactMatch(claims, None)
    return _ExactMatch(claims, stored)


def _log_if_checks_disagree(exact_match: _ExactMatch | None, signed_key: OrganizationAuthToken | None) -> None:
    if exact_match is None or settings.API_KEY_JTI_CHECK != "compare":
        return
    stored = exact_match.stored
    if (stored and stored.valid) == (signed_key and signed_key.valid):
        return
    LOG.warning(
        "The two API key checks disagree",
        organization_id=exact_match.claims["sub"],
        signature_check_token_id=signed_key.id if signed_key else None,
        exact_match_token_id=stored.id if stored else None,
    )


async def revalidate_api_key_state(
    db: AgentDB,
    *,
    organization_id: str,
    token_id: str,
) -> None:
    key_state = await app.AGENT_FUNCTION.resolve_api_key_state(db, organization_id, token_id)
    if key_state is None:
        return
    valid, expires_at = key_state
    if not valid:
        set_request_auth_failure_reason(AuthFailureReason.revoked, api_key_token_id=token_id)
        raise APIKeyStateRejected(status_code=status.HTTP_403_FORBIDDEN, detail=_revoked_api_key_detail())
    if _api_key_expired(expires_at):
        set_request_auth_failure_reason(AuthFailureReason.expired, api_key_token_id=token_id)
        raise APIKeyStateRejected(status_code=status.HTTP_403_FORBIDDEN, detail=_expired_api_key_detail(expires_at))


def _decode_token_before_cache(x_api_key: str) -> dict[str, object] | None:
    if settings.API_KEY_JTI_CHECK == "exact_match" and (claims := unverified_jti_key_claims(x_api_key)) is not None:
        return claims
    try:
        return decode_signed_token(x_api_key)
    except PyJWTError:
        return None


def _validate_token_expiry_before_cache(payload: dict[str, object] | None) -> None:
    if payload is None:
        return
    try:
        token_payload = TokenPayload(**payload)
    except ValidationError:
        return

    _validate_token_expiry(token_payload)


_api_key_validation_hook_tasks: set[asyncio.Task[None]] = set()


async def _run_api_key_validated_hook(
    organization_id: str,
    token: OrganizationAuthToken,
    user_agent: str | None,
    fern_language: str | None,
) -> None:
    token_id: str | None = None
    try:
        token_id = token.id
        await app.AGENT_FUNCTION.on_api_key_validated(
            organization_id=organization_id,
            token_id=token_id,
            user_agent=user_agent,
            fern_language=fern_language,
        )
    except Exception:
        LOG.debug(
            "API key lifecycle analytics hook failed",
            organization_id=organization_id,
            token_id=token_id,
            exc_info=True,
        )


def _schedule_api_key_validated_hook(
    organization_id: str,
    token: OrganizationAuthToken,
    user_agent: str | None,
    fern_language: str | None,
) -> None:
    hook_coroutine = _run_api_key_validated_hook(
        organization_id,
        token,
        user_agent,
        fern_language,
    )
    try:
        task = asyncio.create_task(hook_coroutine)
    except Exception:
        hook_coroutine.close()
        LOG.debug(
            "Could not schedule API key lifecycle analytics hook",
            organization_id=organization_id,
            exc_info=True,
        )
        return
    _api_key_validation_hook_tasks.add(task)
    task.add_done_callback(_api_key_validation_hook_tasks.discard)


async def resolve_org_from_api_key(
    x_api_key: str,
    db: AgentDB,
    token_types: Sequence[OrganizationAuthTokenType] = (OrganizationAuthTokenType.api,),
    user_agent: str | None = None,
    fern_language: str | None = None,
    *,
    allow_scoped_key: bool = False,
    lookup_digest_resolver: LookupDigestResolver | None = None,
) -> ApiKeyValidationResult:
    """Decode and validate the API key against the database."""
    record_api_key_hint(x_api_key)
    resolver = _lookup_digest_resolver(db, lookup_digest_resolver)
    exact_match = await _find_exact_match(x_api_key, token_types, resolver)
    accepted_match = exact_match if settings.API_KEY_JTI_CHECK == "exact_match" else None
    if accepted_match is not None and accepted_match.stored is None:
        set_request_auth_failure_reason(AuthFailureReason.not_found)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=_INVALID_API_KEY_DETAIL)
    try:
        payload = accepted_match.claims if accepted_match is not None else decode_signed_token(x_api_key)
        api_key_data = TokenPayload(**payload)
    except (PyJWTError, ValidationError) as exc:
        _log_if_checks_disagree(exact_match, None)
        set_request_auth_failure_reason(AuthFailureReason.invalid)
        try:
            if x_api_key is None:
                normalized_api_key = None
                normalization_flags = None
            else:
                normalized_api_key, normalization_flags = _normalize_api_key_with_flags(x_api_key)
            api_key_debug_fields = _get_api_key_debug_fields(x_api_key, normalized_api_key, normalization_flags)
            # Malformed client key rejected with 403 — a client error, not a server fault.
            LOG.warning(
                "Error decoding JWT",
                error_type=type(exc).__name__,
                error_reason=_get_safe_auth_error_reason(exc),
                **api_key_debug_fields,
            )
        except Exception as diagnostic_exc:
            LOG.warning(
                "Diagnostic helper failed during JWT error logging",
                diagnostic_error_type=type(diagnostic_exc).__name__,
            )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_INVALID_API_KEY_DETAIL,
        )
    generation: ApiKeyGeneration | None = None
    if payload.get("token_type") != OrganizationAuthTokenType.ui_session.value:
        generation = api_key_generation(payload)
        set_request_api_key_generation(generation)
    organization = await db.organizations.get_organization(organization_id=api_key_data.sub)
    if not organization:
        if generation is not None:
            set_request_auth_failure_reason(AuthFailureReason.not_found)
        LOG.warning("Organization not found", organization_id=api_key_data.sub)
        raise HTTPException(status_code=404, detail="Organization not found")

    api_key_db_obj: OrganizationAuthToken | None = accepted_match.stored if accepted_match is not None else None
    if (
        api_key_db_obj is None
        and OrganizationAuthTokenType.api in token_types
        and payload.get("token_type") != OrganizationAuthTokenType.ui_session.value
    ):
        api_key_db_obj = await _resolve_api_key_by_lookup_digest(x_api_key, organization.organization_id, resolver)
    # Try token types in priority order and stop at the first valid match.
    if api_key_db_obj is None:
        for token_type in token_types:
            api_key_db_obj = await db.organizations.validate_org_auth_token(
                organization_id=organization.organization_id,
                token_type=token_type,
                token=x_api_key,
                valid=None,
            )
            if api_key_db_obj:
                break
    _log_if_checks_disagree(exact_match, api_key_db_obj)

    if not api_key_db_obj:
        if generation is not None:
            set_request_auth_failure_reason(AuthFailureReason.not_found)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid credentials",
        )

    if (
        api_key_db_obj.token_type == OrganizationAuthTokenType.ui_session
        and payload.get("token_type") != OrganizationAuthTokenType.ui_session.value
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid credentials",
        )

    if api_key_db_obj.key_lookup_digest is not None and api_key_db_obj.valid is False:
        set_request_auth_failure_reason(AuthFailureReason.revoked, api_key_token_id=api_key_db_obj.id)
        raise APIKeyStateRejected(status_code=status.HTTP_403_FORBIDDEN, detail=_revoked_api_key_detail())
    if api_key_db_obj.token_type == OrganizationAuthTokenType.api and _api_key_expired(api_key_db_obj.expires_at):
        set_request_auth_failure_reason(AuthFailureReason.expired, api_key_token_id=api_key_db_obj.id)
        raise APIKeyStateRejected(
            status_code=status.HTTP_403_FORBIDDEN, detail=_expired_api_key_detail(api_key_db_obj.expires_at)
        )

    try:
        _validate_token_expiry(api_key_data)
    except HTTPException:
        # generation is None only for ui_session tokens; every API key, legacy or v2, has one.
        if generation is None:
            raise
        set_request_auth_failure_reason(AuthFailureReason.expired, api_key_token_id=api_key_db_obj.id)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail=_expired_api_key_detail(api_key_data.exp)
        ) from None

    if api_key_db_obj.valid is False:
        if api_key_db_obj.token_type == OrganizationAuthTokenType.ui_session:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Invalid credentials",
            )
        set_request_auth_failure_reason(AuthFailureReason.revoked, api_key_token_id=api_key_db_obj.id)
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=_revoked_api_key_detail(),
        )

    if api_key_db_obj.token_type == OrganizationAuthTokenType.api:
        if not allow_scoped_key:
            profile = await resolve_api_key_profile_identity(organization.organization_id, api_key_db_obj.id)
            if profile.access_mode == "scoped":
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN, detail="Scoped API keys are not supported here"
                )
        _schedule_api_key_validated_hook(
            organization.organization_id,
            api_key_db_obj,
            user_agent,
            fern_language,
        )

    return ApiKeyValidationResult(
        organization=organization,
        payload=api_key_data,
        token=api_key_db_obj,
    )


_current_org_cache: TTLCache = TTLCache(maxsize=CACHE_SIZE, ttl=AUTHENTICATION_TTL)
_CurrentOrgCacheKey = tuple[str, AgentDB]
_current_org_cache_locks: weakref.WeakValueDictionary[_CurrentOrgCacheKey, asyncio.Lock] = weakref.WeakValueDictionary()
_current_org_cache_invalidation_generation = 0


def _get_current_org_cache_lock(cache_key: _CurrentOrgCacheKey) -> asyncio.Lock:
    lock = _current_org_cache_locks.get(cache_key)
    if lock is None:
        lock = asyncio.Lock()
        _current_org_cache_locks[cache_key] = lock
    return lock


async def _revalidate_cached_api_key(
    cache_key: _CurrentOrgCacheKey,
    cached_auth: _CachedOrganizationAuth,
    db: AgentDB,
) -> None:
    last_exc: BaseException | None = None
    for attempt in range(_API_KEY_VALIDATION_MAX_RETRIES + 1):
        try:
            async with asyncio.timeout(_API_KEY_VALIDATION_TIMEOUT_SECONDS) as deadline:
                await revalidate_api_key_state(
                    db,
                    organization_id=cached_auth.organization.organization_id,
                    token_id=cached_auth.token_id,
                )
            return
        except APIKeyStateRejected:
            _current_org_cache.pop(cache_key, None)
            raise
        except TimeoutError as exc:
            if not deadline.expired():
                raise
            last_exc = exc
        except DBAPIError as exc:
            if not is_connection_failure(exc.orig):
                raise
            last_exc = exc
        if attempt < _API_KEY_VALIDATION_MAX_RETRIES:
            await asyncio.sleep(_API_KEY_VALIDATION_RETRY_DELAY_SECONDS)
    LOG.warning(
        "API key validation retries exhausted",
        attempts=_API_KEY_VALIDATION_MAX_RETRIES + 1,
        error_type=type(last_exc).__name__,
    )
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=_API_KEY_VALIDATION_RETRY_EXHAUSTED_MESSAGE
    )


async def _get_current_org_cached(
    x_api_key: str,
    db: AgentDB,
    *,
    user_agent: str | None = None,
    fern_language: str | None = None,
) -> _CachedOrganizationAuth:
    """Validate API-key authentication and cache successful results for one minute."""
    cache_key = (x_api_key, db)
    try:
        cached_auth = _current_org_cache[cache_key]
    except KeyError:
        pass
    else:
        await _revalidate_cached_api_key(cache_key, cached_auth, db)
        return cached_auth

    async with _get_current_org_cache_lock(cache_key):
        # Not `except KeyError`: its message holds the API key, and tracebacks logged below would include it.
        cached_auth = _current_org_cache.get(cache_key)
        if cached_auth is None:
            invalidation_generation = _current_org_cache_invalidation_generation
            validation = await resolve_org_from_api_key(
                x_api_key,
                db,
                user_agent=user_agent,
                fern_language=fern_language,
                allow_scoped_key=True,
            )
            api_key_profile = await resolve_api_key_profile_identity(
                validation.organization.organization_id, validation.token.id
            )
            cached_auth = _CachedOrganizationAuth(
                validation.organization,
                validation.token.id,
                api_key_profile,
            )

            if invalidation_generation == _current_org_cache_invalidation_generation:
                _current_org_cache[cache_key] = cached_auth
            return cached_auth

    await _revalidate_cached_api_key(cache_key, cached_auth, db)
    return cached_auth


def _claims_ui_session(payload: dict[str, object] | None) -> bool:
    return payload is not None and payload.get("token_type") == OrganizationAuthTokenType.ui_session.value


def _api_key_type(payload: dict[str, object] | None) -> OrganizationAuthTokenType:
    # Safe once the key has authenticated: a ui_session row is only accepted with this signed claim.
    return OrganizationAuthTokenType.ui_session if _claims_ui_session(payload) else OrganizationAuthTokenType.api


async def get_current_org_cached(
    x_api_key: str,
    db: AgentDB,
    *,
    user_agent: str | None = None,
    fern_language: str | None = None,
    authorization: str | None = None,
) -> Organization:
    record_api_key_hint(x_api_key)
    payload = _decode_token_before_cache(x_api_key)
    generation = None if _claims_ui_session(payload) or payload is None else api_key_generation(payload)
    if generation is not None:
        set_request_api_key_generation(generation)
    if _claims_ui_session(payload):
        _validate_token_expiry_before_cache(payload)
        validation = await resolve_org_from_api_key(
            x_api_key,
            db,
            token_types=(OrganizationAuthTokenType.ui_session,),
            user_agent=user_agent,
            fern_language=fern_language,
        )
        organization = validation.organization
        token_id = validation.token.id if validation.token.token_type == OrganizationAuthTokenType.api else None
    else:
        try:
            _validate_token_expiry_before_cache(payload)
        except HTTPException:
            if generation is None or payload is None:
                raise
            set_request_auth_failure_reason(AuthFailureReason.expired)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN, detail=_expired_api_key_detail(TokenPayload(**payload).exp)
            ) from None
        cached_auth = await _get_current_org_cached(
            x_api_key,
            db,
            user_agent=user_agent,
            fern_language=fern_language,
        )
        api_key_profile = cached_auth.api_key_profile
        if cached_auth.api_key_profile.access_mode == "member":
            current_profile = await resolve_api_key_profile_identity(
                cached_auth.organization.organization_id, cached_auth.token_id
            )
            if current_profile != cached_auth.api_key_profile:
                raise HTTPException(status_code=401, detail="Invalid credentials")
        organization = cached_auth.organization
        token_id = cached_auth.token_id
    apply_request_org_context(organization)
    await resolve_request_principal(
        organization.organization_id,
        api_key_type=_api_key_type(payload),
        api_key_token_id=token_id,
        api_key_profile=api_key_profile if not _claims_ui_session(payload) else None,
        api_key_profile_resolved=not _claims_ui_session(payload),
        bearer_token=extract_bearer_token(authorization),
    )
    return organization


def invalidate_cached_org(organization_id: str) -> None:
    """Drop every cached ``Organization`` entry whose id matches."""
    global _current_org_cache_invalidation_generation

    _current_org_cache_invalidation_generation += 1
    keys_to_remove = [
        key
        for key, value in list(_current_org_cache.items())
        if isinstance(value, _CachedOrganizationAuth) and value.organization.organization_id == organization_id
    ]
    for key in keys_to_remove:
        _current_org_cache.pop(key, None)


@dataclass(frozen=True)
class CallerContext:
    organization: Organization
    caller_id: str
    caller_type: CallerType


async def get_current_caller_context(
    x_api_key: Annotated[str | None, Header(include_in_schema=False)] = None,
    authorization: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
    user_agent: Annotated[str | None, Header(include_in_schema=False)] = None,
    x_fern_language: Annotated[str | None, Header(include_in_schema=False)] = None,
) -> CallerContext:
    """Resolve the caller identity for write-attribution. Mirrors get_current_org's
    x-api-key-first precedence and OTEL side effects."""
    # x-api-key path FIRST — mirrors get_current_org so clients with both
    # headers (valid key + stale JWT) keep authenticating via the key.
    if x_api_key:
        organization = await get_current_org_cached(
            x_api_key,
            app.DATABASE,
            user_agent=user_agent,
            fern_language=x_fern_language,
            authorization=authorization,
        )
        apply_request_org_context(organization)
        # x-user-agent is spoofable and is NOT an access-control check —
        # it only flips set_by attribution from API_KEY to USER. Real auth
        # is already validated by get_current_org_cached above.
        if x_user_agent == SKYVERN_UI_USER_AGENT:
            return CallerContext(
                organization=organization,
                caller_id=synthetic_user_id(organization.organization_id),
                caller_type=CallerType.USER,
            )
        return CallerContext(
            organization=organization,
            caller_id=organization.organization_id,
            caller_type=CallerType.API_KEY,
        )

    # JWT path needs both callbacks; otherwise we'd accept user-auth then 403
    # on org-auth, confusing the caller with a rejection on valid credentials.
    if authorization and app.authenticate_user_function and app.authentication_function:
        # Both helpers re-decode the same token independently — run them
        # concurrently so JWT validation cost is paid in parallel, not serially.
        user_id, organization = await asyncio.gather(
            authenticate_user_helper(authorization),
            _authenticate_bearer_organization(authorization),
        )
        apply_request_org_context(organization)
        # Resolved here, not in the gathered task: a context write there would not reach this task.
        await resolve_request_principal(organization.organization_id, bearer_token=extract_bearer_token(authorization))
        return CallerContext(
            organization=organization,
            caller_id=user_id,
            caller_type=CallerType.USER,
        )

    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Invalid credentials" if authorization else _MISSING_API_KEY_DETAIL,
    )

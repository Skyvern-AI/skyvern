"""Open source Google OAuth 2.0 connector for Skyvern.

This module implements the OAuth flow Skyvern uses to obtain a Google refresh
token on behalf of an organization, store it encrypted, and mint short-lived
access tokens for downstream API calls (Sheets, Drive, etc.). It is the
backend-agnostic implementation; the cloud deployment layers an in-process
access-token cache on top via ``CloudAgentFunction.get_google_sheets_credentials``.
"""

from __future__ import annotations

import asyncio
import datetime
import hmac
import json
import re
import secrets
import unicodedata
from collections.abc import AsyncIterator, Callable, Iterable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from urllib.parse import urlparse

import httpx
import structlog
from google.auth.exceptions import GoogleAuthError, RefreshError
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import id_token as google_id_token
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow

from skyvern.config import settings
from skyvern.exceptions import FailureWithShortReason
from skyvern.forge import app
from skyvern.forge.sdk.cache.base import AsyncLock, NoopLock
from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType
from skyvern.forge.sdk.db.id import GOOGLE_OAUTH_CREDENTIAL_PREFIX, generate_google_oauth_credential_id

# Lifecycle constants and InvalidConsentNonceError live on the repository (the DB owns
# them); re-export from this module so the cloud shim and existing call sites keep
# importing through ``google_oauth_service`` unchanged.
from skyvern.forge.sdk.db.repositories.google_oauth import (  # noqa: F401
    STATE_ACTIVE,
    STATE_ERROR,
    STATE_PENDING_CONSENT,
    STATE_REVOKED,
    GmailSendUpgradeUnavailableError,
    GoogleCredentialAccess,
    InvalidConsentNonceError,
    PendingConsentContext,
)
from skyvern.forge.sdk.encrypt import encryptor
from skyvern.forge.sdk.encrypt.base import DEFAULT_ENCRYPT_METHOD
from skyvern.forge.sdk.schemas.google_credential_authorization import GoogleCredentialAuthorizationContext
from skyvern.forge.sdk.schemas.google_oauth import (
    DEFAULT_CREDENTIAL_NAME,
    GOOGLE_GMAIL_SEND_SCOPE,
    GoogleOAuthClientConfig,
    GoogleOAuthClientConfigSafe,
    GoogleOAuthCredentialBase,
)
from skyvern.forge.sdk.services import oauth_consent, oauth_redirect_uri
from skyvern.forge.sdk.services.request_principal import synthetic_user_id
from skyvern.forge.sdk.settings_manager import SettingsManager
from skyvern.utils.email_validation import normalize_email_address

LOG = structlog.get_logger()

GOOGLE_AUTHORIZE_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
GOOGLE_REVOKE_ENDPOINT = "https://oauth2.googleapis.com/revoke"

# Spreadsheets + Drive scopes for the picker UX:
# - spreadsheets: read/write sheet cells and create new spreadsheets
# - drive.metadata.readonly: list file metadata (required for the picker search)
GOOGLE_SHEETS_DATA_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
GOOGLE_SHEETS_READONLY_SCOPE = "https://www.googleapis.com/auth/spreadsheets.readonly"
GOOGLE_SHEETS_SCOPES: tuple[str, ...] = (
    GOOGLE_SHEETS_DATA_SCOPE,
    "https://www.googleapis.com/auth/drive.metadata.readonly",
)
GOOGLE_GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
GOOGLE_GMAIL_MODIFY_SCOPE = "https://www.googleapis.com/auth/gmail.modify"
GOOGLE_GMAIL_SCOPES: tuple[str, ...] = (GOOGLE_GMAIL_READONLY_SCOPE,)
# Drive uploads accept pasted folder IDs/URLs. Full Drive remains the capability
# required by those actions; the consent profile also asks for drive.file so the
# browser picker can mint a chosen-files-only token from the same connection.
GOOGLE_DRIVE_SCOPES: tuple[str, ...] = ("https://www.googleapis.com/auth/drive",)
# Only the files a person chooses in the picker or the app creates.
GOOGLE_DRIVE_FILE_SCOPE = "https://www.googleapis.com/auth/drive.file"
GOOGLE_DRIVE_FILE_SCOPES: tuple[str, ...] = (GOOGLE_DRIVE_FILE_SCOPE,)
GOOGLE_DRIVE_CONSENT_SCOPES: frozenset[str] = frozenset((*GOOGLE_DRIVE_SCOPES, GOOGLE_DRIVE_FILE_SCOPE))
# What a Drive step requires; _REQUIRED_SCOPE_RULES says which grants meet it.
GOOGLE_DRIVE_STEP_SCOPES: tuple[str, ...] = (GOOGLE_DRIVE_FILE_SCOPE,)
# openid and email make Google return an ID token, which is the only server-verified account identity.
GOOGLE_GMAIL_SEND_SCOPES: tuple[str, ...] = (GOOGLE_GMAIL_SEND_SCOPE, "openid", "email")
GOOGLE_OAUTH_SCOPE_PROFILE_SHEETS = "google_sheets"
GOOGLE_OAUTH_SCOPE_PROFILE_GMAIL = "gmail"
GOOGLE_OAUTH_SCOPE_PROFILE_DRIVE = "google_drive"
GOOGLE_OAUTH_SCOPE_PROFILE_DRIVE_FILE = "google_drive_file"
GOOGLE_OAUTH_SCOPE_PROFILE_GMAIL_SEND = "gmail_send"
GOOGLE_OAUTH_SCOPE_PROFILE_GMAIL_ORGANIZE = "gmail_organize"
GOOGLE_OAUTH_SCOPE_PROFILE_GMAIL_READ_SEND = "gmail_read_send"
GOOGLE_CALENDAR_EVENTS_SCOPE = "https://www.googleapis.com/auth/calendar.events"
# The calendar list scope feeds the editor's calendar picker; events alone serves the actions.
GOOGLE_CALENDAR_LIST_SCOPE = "https://www.googleapis.com/auth/calendar.calendarlist.readonly"
GOOGLE_CALENDAR_SCOPES: tuple[str, ...] = (GOOGLE_CALENDAR_EVENTS_SCOPE, GOOGLE_CALENDAR_LIST_SCOPE)
GOOGLE_OAUTH_SCOPE_PROFILE_CALENDAR = "google_calendar"
GOOGLE_OAUTH_SCOPE_PROFILES: dict[str, tuple[str, ...]] = {
    GOOGLE_OAUTH_SCOPE_PROFILE_SHEETS: GOOGLE_SHEETS_SCOPES,
    GOOGLE_OAUTH_SCOPE_PROFILE_GMAIL: GOOGLE_GMAIL_SCOPES,
    GOOGLE_OAUTH_SCOPE_PROFILE_DRIVE: (*GOOGLE_DRIVE_SCOPES, GOOGLE_DRIVE_FILE_SCOPE),
    GOOGLE_OAUTH_SCOPE_PROFILE_DRIVE_FILE: GOOGLE_DRIVE_FILE_SCOPES,
    GOOGLE_OAUTH_SCOPE_PROFILE_GMAIL_SEND: GOOGLE_GMAIL_SEND_SCOPES,
    GOOGLE_OAUTH_SCOPE_PROFILE_GMAIL_ORGANIZE: (GOOGLE_GMAIL_MODIFY_SCOPE, "openid", "email"),
    GOOGLE_OAUTH_SCOPE_PROFILE_GMAIL_READ_SEND: (*GOOGLE_GMAIL_SCOPES, *GOOGLE_GMAIL_SEND_SCOPES),
    GOOGLE_OAUTH_SCOPE_PROFILE_CALENDAR: GOOGLE_CALENDAR_SCOPES,
}
_SEND_UPGRADE_SCOPE_PROFILES = frozenset(
    {GOOGLE_OAUTH_SCOPE_PROFILE_GMAIL_SEND, GOOGLE_OAUTH_SCOPE_PROFILE_GMAIL_READ_SEND}
)
# Google reports the short OIDC scope names back as their full URLs.
_GOOGLE_SCOPE_ALIASES = {
    "email": "https://www.googleapis.com/auth/userinfo.email",
    "profile": "https://www.googleapis.com/auth/userinfo.profile",
}
_NARROW_DRIVE_ALLOWED_SCOPES = frozenset(
    {GOOGLE_DRIVE_FILE_SCOPE, "openid", _GOOGLE_SCOPE_ALIASES["email"]},
)


def is_narrow_drive_grant(granted_scopes: Iterable[str] | None) -> bool:
    """True only for a "chosen files only" Drive grant: no scope beyond narrow Drive and the identity scopes."""
    granted = _normalized_scopes(granted_scopes or ())
    return not granted.isdisjoint(GOOGLE_DRIVE_FILE_SCOPES) and granted <= _NARROW_DRIVE_ALLOWED_SCOPES


def grants_drive_steps(granted_scopes: Iterable[str] | None) -> bool:
    granted = _normalized_scopes(granted_scopes or ())
    return not granted.isdisjoint(GOOGLE_DRIVE_SCOPES) or is_narrow_drive_grant(granted)


def grants_sheets_data(granted: Iterable[str] | None) -> bool:
    return not set(granted or ()).isdisjoint({GOOGLE_SHEETS_DATA_SCOPE, *GOOGLE_DRIVE_SCOPES})


def grants_sheets_reads(granted: Iterable[str] | None) -> bool:
    scopes = set(granted or ())
    return not scopes.isdisjoint({GOOGLE_SHEETS_READONLY_SCOPE}) or grants_sheets_data(scopes)


def grants_gmail_organize(granted_scopes: Iterable[str] | None) -> bool:
    return not set(granted_scopes or ()).isdisjoint((GOOGLE_GMAIL_MODIFY_SCOPE, "https://mail.google.com/"))


# Older Sheets connections hold the narrow Drive scope beside their Sheets scopes, so holding it must not make them
# Drive accounts: a requirement for a scope listed here is met by its rule, not by membership.
_REQUIRED_SCOPE_RULES: dict[str, Callable[[Iterable[str] | None], bool]] = {
    GOOGLE_DRIVE_FILE_SCOPE: grants_drive_steps,
    GOOGLE_SHEETS_DATA_SCOPE: grants_sheets_data,
    GOOGLE_SHEETS_READONLY_SCOPE: grants_sheets_reads,
    GOOGLE_GMAIL_READONLY_SCOPE: lambda granted: (
        not set(granted or ()).isdisjoint(
            {GOOGLE_GMAIL_READONLY_SCOPE, "https://www.googleapis.com/auth/gmail.modify", "https://mail.google.com/"}
        )
    ),
    GOOGLE_GMAIL_MODIFY_SCOPE: grants_gmail_organize,
    GOOGLE_CALENDAR_EVENTS_SCOPE: lambda granted: (
        not set(granted or ()).isdisjoint({GOOGLE_CALENDAR_EVENTS_SCOPE, "https://www.googleapis.com/auth/calendar"})
    ),
}

CONSENT_TTL_SECONDS = 600
ORGANIZATION_CLIENT_CONFIG_RESAVE_MESSAGE = (
    "Google OAuth client configuration must be re-saved with exact redirect URIs"
)
GOOGLE_ACCESS_TOKEN_CACHE_LOCK_TIMEOUT_SECONDS = 120
GOOGLE_ACCESS_TOKEN_CACHE_LOCK_BLOCKING_TIMEOUT_SECONDS = 125


def google_access_token_cache_key(organization_id: str, credential_id: str) -> str:
    return f"google:access_token:{organization_id}:{credential_id}"


def google_access_token_cache_lock_key(organization_id: str, credential_id: str) -> str:
    return f"{google_access_token_cache_key(organization_id, credential_id)}:lock"


def google_access_token_cache_lock(
    organization_id: str,
    credential_id: str,
    blocking_timeout: int = GOOGLE_ACCESS_TOKEN_CACHE_LOCK_BLOCKING_TIMEOUT_SECONDS,
) -> AsyncLock | AbstractAsyncContextManager[None]:
    return app.AGENT_FUNCTION.google_oauth_lock(
        google_access_token_cache_lock_key(organization_id, credential_id),
        wait=blocking_timeout,
        lease=GOOGLE_ACCESS_TOKEN_CACHE_LOCK_TIMEOUT_SECONDS,
    )


async def invalidate_google_access_token_cache(organization_id: str, credential_id: str) -> None:
    async with google_access_token_cache_lock(organization_id, credential_id):
        await _invalidate_google_access_token_cache_locked(organization_id, credential_id)


async def _invalidate_google_access_token_cache_locked(organization_id: str, credential_id: str) -> None:
    await app.AGENT_FUNCTION.google_oauth_cache().set(
        google_access_token_cache_key(organization_id, credential_id),
        "",
        ex=datetime.timedelta(seconds=30),
    )


class EncryptionNotConfiguredError(RuntimeError):
    """Raised when Google credentials cannot be stored because AES encryption is disabled."""


class MissingAccessTokenError(RuntimeError):
    """Raised when Google returns a 2xx token response without an access_token."""


class ExpiredRefreshTokenError(MissingAccessTokenError):
    """Raised when Google rejects the stored refresh token (invalid_grant) because it was revoked
    or expired. Subclasses ``MissingAccessTokenError`` so existing reconnect handling still catches
    it, while letting callers flip the credential to a "needs reconnect" state on this signal alone
    (as opposed to a transient transport error)."""

    def __init__(
        self, *args: object, google_error: str | None = None, google_error_description: str | None = None
    ) -> None:
        super().__init__(*args)
        self.google_error = google_error
        self.google_error_description = google_error_description


class InvalidScopeError(MissingAccessTokenError):
    """Raised when Google rejects scopes requested during a refresh."""


class RotatedRefreshTokenPersistenceError(RuntimeError):
    pass


class CredentialNotReauthorizableError(ValueError):
    """Raised when an in-place re-auth targets a credential that does not exist for the org or is
    not in a re-authorizable (active/error) state."""


class InvalidRedirectURIError(ValueError):
    """Raised when the supplied OAuth redirect_uri is not one of the registered redirect URIs."""


class InvalidAppOriginError(ValueError):
    """Raised when the supplied app_origin is not on the GOOGLE_OAUTH_APP_ORIGINS allowlist."""


class UnsupportedScopeProfileError(ValueError):
    """Raised when a caller asks for an unsupported Google OAuth scope profile."""


class OrganizationGoogleOAuthConfigDisabledError(RuntimeError):
    """Raised when org-level Google OAuth client config is disabled for this deployment."""


class ClientConfigMismatchError(ValueError):
    """Raised when a credential's stored OAuth client no longer matches the resolved client config."""


class GoogleCredentialChangedError(ValueError):
    pass


class GoogleCredentialNotAccessibleError(ValueError):
    """Raised when no credential with this id exists that the caller may use."""


class GoogleCredentialNotActiveError(ValueError):
    """Raised when the caller may use the credential but it has to be reconnected first."""


class OrganizationClientConfigUnavailableError(RuntimeError):
    """Raised when a stored org OAuth client config exists (or cannot be ruled out) but cannot be loaded."""


class GmailSendConsentRejection(StrEnum):
    IDENTITY_UNVERIFIED = "identity_unverified"
    SCOPES_NOT_GRANTED = "scopes_not_granted"
    ACCOUNT_MISMATCH = "account_mismatch"


GMAIL_SEND_CONSENT_REJECTION_MESSAGES: dict[GmailSendConsentRejection, str] = {
    GmailSendConsentRejection.IDENTITY_UNVERIFIED: (
        "Google did not return a verified account identity, so sending was not enabled. "
        "The previous connection is unchanged."
    ),
    GmailSendConsentRejection.SCOPES_NOT_GRANTED: (
        "Not every requested permission was granted, so sending was not enabled. The previous connection is unchanged."
    ),
    GmailSendConsentRejection.ACCOUNT_MISMATCH: (
        "A different Google account was used than the one this connection belongs to. "
        "The previous connection is unchanged."
    ),
}

GOOGLE_RECONNECT_CONSENT_REJECTION_MESSAGES: dict[GmailSendConsentRejection, str] = {
    GmailSendConsentRejection.IDENTITY_UNVERIFIED: (
        "Google did not return a verified account identity. Reconnect with the same account and try again. "
        "The previous connection is unchanged."
    ),
    GmailSendConsentRejection.SCOPES_NOT_GRANTED: (
        "Grant every requested Google permission and try again. The previous connection is unchanged."
    ),
    GmailSendConsentRejection.ACCOUNT_MISMATCH: (
        "Reconnect with the same Google account. The previous connection is unchanged."
    ),
}


class GmailSendConsentRejectedError(ValueError):
    def __init__(
        self,
        rejection: GmailSendConsentRejection,
        *,
        gmail_send: bool = True,
        missing_scopes: frozenset[str] = frozenset(),
    ) -> None:
        messages = GMAIL_SEND_CONSENT_REJECTION_MESSAGES if gmail_send else GOOGLE_RECONNECT_CONSENT_REJECTION_MESSAGES
        super().__init__(messages[rejection])
        self.rejection = rejection
        self.missing_scopes = missing_scopes


@dataclass(frozen=True)
class GoogleIdentity:
    subject: str
    email: str


class GmailSendAuthorizationStatus(StrEnum):
    READY = "ready"
    CONFIGURATION = "configuration"
    RECONNECT = "reconnect"
    MISSING_SCOPE = "missing_scope"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class GmailSendAuthorization:
    status: GmailSendAuthorizationStatus
    access_token: str | None = field(default=None, repr=False)
    from_address: str | None = field(default=None, repr=False)


def _refresh_failure(exc: RefreshError) -> MissingAccessTokenError:
    error, _, description = (exc.args[0] if exc.args and isinstance(exc.args[0], str) else "").partition(":")
    for detail in exc.args:
        if isinstance(detail, Mapping):
            error, description = str(detail.get("error") or ""), str(detail.get("error_description") or "")
            break
    if error == "invalid_grant":
        return ExpiredRefreshTokenError(
            f"Google rejected the refresh token: {exc}",
            google_error=error,
            google_error_description=description.strip()[:200] or None,
        )
    if error == "invalid_scope":
        return InvalidScopeError(f"Google rejected the requested scopes: {exc}")
    return MissingAccessTokenError(f"Google token refresh failed: {exc}")


@dataclass(frozen=True)
class GoogleCredentialSecrets:
    """Decrypted credential material needed to mint an access token."""

    refresh_token: str
    scopes: list[str] = field(default_factory=list)
    client_id: str | None = None
    credential_version: datetime.datetime | None = None
    encrypted_refresh_token: str | None = None


@dataclass(frozen=True)
class GoogleRefreshResult:
    access_token: str
    credential_version: datetime.datetime | None
    granted_scopes: tuple[str, ...] | None = None
    expires_at: datetime.datetime | None = None


@dataclass(frozen=True)
class GoogleOAuthClientConfigResolution:
    config: GoogleOAuthClientConfig | None
    source: str
    # A stored org config from before exact redirect URIs (it carries ``redirect_hosts`` or no
    # ``redirect_uris``) still refreshes tokens, but cannot start a consent until it is re-saved.
    requires_resave: bool = False

    def safe(self) -> GoogleOAuthClientConfigSafe:
        return GoogleOAuthClientConfigSafe(
            client_id=self.config.client_id if self.config else None,
            redirect_uris=list(self.config.redirect_uris) if self.config else [],
            app_origins=list(self.config.app_origins) if self.config else [],
            client_secret_configured=bool(self.config and self.config.client_secret),
            configured=self.config is not None,
            source=self.source,
            encryption_enabled=settings.ENABLE_ENCRYPTION,
        )


def _require_encryption() -> None:
    """Google credentials must be encrypted at rest; refuse to write them in plaintext."""
    if not settings.ENABLE_ENCRYPTION:
        raise EncryptionNotConfiguredError(
            "Google OAuth credentials require AES encryption. Set ENABLE_ENCRYPTION=true and "
            "configure ENCRYPTOR_AES_SECRET_KEY/SALT/IV on the deployment."
        )


def _settings_client_config() -> GoogleOAuthClientConfig | None:
    if not settings.GOOGLE_OAUTH_CLIENT_ID or not settings.GOOGLE_OAUTH_CLIENT_SECRET:
        return None
    return GoogleOAuthClientConfig(
        client_id=settings.GOOGLE_OAUTH_CLIENT_ID,
        client_secret=settings.GOOGLE_OAUTH_CLIENT_SECRET,
        redirect_uris=list(settings.GOOGLE_OAUTH_REDIRECT_URIS),
        app_origins=list(settings.GOOGLE_OAUTH_APP_ORIGINS),
    )


def _organization_client_config_enabled() -> bool:
    return SettingsManager.get_settings().ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG


def _require_organization_client_config_enabled() -> None:
    if not _organization_client_config_enabled():
        raise OrganizationGoogleOAuthConfigDisabledError("Organization Google OAuth client config is disabled")


async def resolve_client_config(
    organization_id: str | None = None,
    *,
    strict: bool = True,
) -> GoogleOAuthClientConfigResolution:
    if organization_id and _organization_client_config_enabled():
        try:
            token = await app.DATABASE.organizations.get_valid_org_auth_token(
                organization_id=organization_id,
                token_type=OrganizationAuthTokenType.google_oauth_client_config.value,
            )
        except Exception:
            if strict:
                LOG.warning("Failed to load organization Google OAuth client config", organization_id=organization_id)
                raise OrganizationClientConfigUnavailableError(
                    "Failed to load the organization Google OAuth client config"
                ) from None
            LOG.warning(
                "Failed to load organization Google OAuth client config; falling back to environment for token refresh",
                organization_id=organization_id,
            )
            token = None
        if token is not None:
            if not token.token:
                LOG.warning(
                    "Stored organization Google OAuth client config is empty",
                    organization_id=organization_id,
                )
                raise OrganizationClientConfigUnavailableError(
                    "Stored organization Google OAuth client config is invalid"
                )
            try:
                raw_config = json.loads(token.token)
                org_config = GoogleOAuthClientConfig.model_validate(raw_config)
                return GoogleOAuthClientConfigResolution(
                    config=org_config,
                    source="organization",
                    requires_resave="redirect_hosts" in raw_config or not org_config.redirect_uris,
                )
            except Exception:
                LOG.warning(
                    "Stored organization Google OAuth client config is invalid",
                    organization_id=organization_id,
                )
                raise OrganizationClientConfigUnavailableError(
                    "Stored organization Google OAuth client config is invalid"
                ) from None

    env_config = _settings_client_config()
    return GoogleOAuthClientConfigResolution(config=env_config, source="environment" if env_config else "missing")


async def _invalidate_flipped_access_tokens(organization_id: str, credential_ids: list[str]) -> None:
    if not credential_ids:
        return
    LOG.info(
        "Marked Google OAuth credentials for reconnect after client config change",
        organization_id=organization_id,
        count=len(credential_ids),
    )
    # A cached access token outlives the state flip, so callers would keep using a credential marked for reconnect.
    for credential_id in credential_ids:
        try:
            await _invalidate_google_access_token_cache_locked(organization_id, credential_id)
        except Exception:
            LOG.warning(
                "Failed to invalidate access-token cache after client config change",
                credential_id=credential_id,
                exc_info=True,
            )


class GoogleClientConfigImpactChangedError(ValueError):
    pass


def google_client_config_lock(organization_id: str) -> AsyncLock | AbstractAsyncContextManager[None]:
    return app.AGENT_FUNCTION.google_oauth_lock(
        f"google:client_config:{organization_id}:lock",
        wait=GOOGLE_ACCESS_TOKEN_CACHE_LOCK_BLOCKING_TIMEOUT_SECONDS,
        lease=GOOGLE_ACCESS_TOKEN_CACHE_LOCK_TIMEOUT_SECONDS,
    )


@asynccontextmanager
async def _locked_google_client_config_change(
    organization_id: str, client_id: str | None, expected_affected_count: int | None
) -> AsyncIterator[None]:
    lock = google_client_config_lock(organization_id)
    if isinstance(lock, NoopLock) and app.AGENT_FUNCTION.google_client_config_requires_shared_lock():
        raise ValueError("Google client configuration lock unavailable")
    async with asyncio.timeout(60):
        async with lock:
            affected = set(await app.AGENT_FUNCTION.google_client_config_affected_ids(organization_id, client_id))
            async with AsyncExitStack() as stack:
                for credential_id in sorted(affected):
                    credential_lock = google_access_token_cache_lock(organization_id, credential_id)
                    if (
                        isinstance(credential_lock, NoopLock)
                        and app.AGENT_FUNCTION.google_client_config_requires_shared_lock()
                    ):
                        raise ValueError("Google credential lock unavailable")
                    await stack.enter_async_context(credential_lock)
                current = set(await app.AGENT_FUNCTION.google_client_config_affected_ids(organization_id, client_id))
                if current != affected or (
                    expected_affected_count is not None and len(current) != expected_affected_count
                ):
                    raise GoogleClientConfigImpactChangedError(
                        "The affected account count changed; review it and confirm again."
                    )
                yield


async def save_client_config(
    organization_id: str,
    config: GoogleOAuthClientConfig,
    *,
    expected_affected_count: int | None = None,
) -> GoogleOAuthClientConfigResolution:
    _require_organization_client_config_enabled()
    _require_encryption()
    async with _locked_google_client_config_change(organization_id, config.client_id, expected_affected_count):
        token_payload = config.model_dump_json()
        _, flipped = await app.AGENT_FUNCTION.apply_google_client_config(
            organization_id, config.client_id, token_payload
        )
        await _invalidate_flipped_access_tokens(organization_id, flipped)
    return GoogleOAuthClientConfigResolution(config=config, source="organization")


async def delete_client_config(organization_id: str, *, expected_affected_count: int | None = None) -> bool:
    _require_organization_client_config_enabled()
    env_config = _settings_client_config()
    client_id = env_config.client_id if env_config else None
    async with _locked_google_client_config_change(organization_id, client_id, expected_affected_count):
        invalidated, flipped = await app.AGENT_FUNCTION.apply_google_client_config(organization_id, client_id, None)
        await _invalidate_flipped_access_tokens(organization_id, flipped)
    return bool(invalidated or flipped)


def _require_client_credentials(client_config: GoogleOAuthClientConfig | None = None) -> tuple[str, str]:
    config = client_config or _settings_client_config()
    client_id = config.client_id if config else None
    client_secret = config.client_secret if config else None
    if not client_id or not client_secret:
        raise ValueError("Google OAuth client credentials are not configured")
    return client_id, client_secret


def _coerce_scopes(scopes: str | list[str] | tuple[str, ...] | None) -> list[str]:
    """Accept space- or comma-delimited scope strings, iterables, or None and return a clean list."""
    if scopes is None:
        return list(GOOGLE_SHEETS_SCOPES)
    if isinstance(scopes, str):
        parts = [p for p in scopes.replace(",", " ").split() if p]
    else:
        parts = [p for p in (str(s).strip() for s in scopes) if p]
    return parts or list(GOOGLE_SHEETS_SCOPES)


def scopes_for_profile(scope_profile: str | None) -> list[str]:
    if scope_profile is None:
        scope_profile = GOOGLE_OAUTH_SCOPE_PROFILE_SHEETS
    if scope_profile not in GOOGLE_OAUTH_SCOPE_PROFILES:
        raise UnsupportedScopeProfileError(f"Unsupported Google OAuth scope profile: {scope_profile}")
    return list(GOOGLE_OAUTH_SCOPE_PROFILES[scope_profile])


def _normalized_scopes(scopes: Iterable[str]) -> set[str]:
    return {_GOOGLE_SCOPE_ALIASES.get(scope, scope) for scope in scopes}


def _merge_scopes(*scope_lists: Sequence[str]) -> list[str]:
    return list(dict.fromkeys(scope for scopes in scope_lists for scope in scopes))


def has_required_scopes(
    granted_scopes: list[str] | tuple[str, ...] | None,
    required_scopes: Sequence[str],
) -> bool:
    granted = set(granted_scopes or [])
    return all(
        rule(granted) if (rule := _REQUIRED_SCOPE_RULES.get(scope)) else scope in granted for scope in required_scopes
    )


def _validate_redirect_uri(redirect_uri: str, client_config: GoogleOAuthClientConfig | None = None) -> None:
    """Require an exact match against the registered redirect URIs; defense-in-depth alongside Google's check."""
    registered = client_config.redirect_uris if client_config else settings.GOOGLE_OAUTH_REDIRECT_URIS
    if not registered:
        # No registered URIs + no client_id = OAuth not configured at all → silent
        # pass-through (the consent flow itself will fail later in
        # ``_require_client_credentials``). No registered URIs + client_id = misconfig
        # we must catch up-front so we don't leak a redirect_uri to Google unchecked.
        configured_client_id = client_config.client_id if client_config else settings.GOOGLE_OAUTH_CLIENT_ID
        if configured_client_id:
            raise InvalidRedirectURIError(
                "GOOGLE_OAUTH_REDIRECT_URIS must be configured when GOOGLE_OAUTH_CLIENT_ID is set"
            )
        return
    rejection = oauth_redirect_uri.redirect_uri_rejection(redirect_uri, registered)
    if rejection:
        raise InvalidRedirectURIError(rejection)


def _validate_app_origin(app_origin: str, client_config: GoogleOAuthClientConfig | None = None) -> None:
    """Validate app_origin against the GOOGLE_OAUTH_APP_ORIGINS allowlist.

    Entries are either:
    - Exact-match: full origin string like ``https://app.skyvern.com`` or ``http://localhost:5173``.
      The port (if any) must match exactly — ``https://app.skyvern.com`` does NOT match
      ``https://app.skyvern.com:8443``.
    - Suffix wildcard: ``*.foo.com`` — matches any hostname ending with ``.foo.com`` over https only.
      Wildcards intentionally ignore the port (preview deploys often run on non-default ports);
      ``*.vercel.app`` accepts ``app.vercel.app:3000``. Rejects bare-suffix spoofs
      (``attacker-foo.com``, ``foo.com.evil.com``).

    Fails closed: empty allowlist always raises.
    """
    allowlist = client_config.app_origins if client_config else settings.GOOGLE_OAUTH_APP_ORIGINS
    if not allowlist:
        raise InvalidAppOriginError("GOOGLE_OAUTH_APP_ORIGINS is not configured; app_origin is not accepted")

    if any(char in "\\@?#" or char.isspace() or unicodedata.category(char) == "Cc" for char in app_origin):
        raise InvalidAppOriginError("app_origin must be a plain origin")

    try:
        parsed = urlparse(app_origin)
        scheme = parsed.scheme
        netloc = parsed.netloc
        host = parsed.hostname or ""
        _ = parsed.port
    except Exception as exc:
        raise InvalidAppOriginError(f"Invalid app_origin URL: {exc}")

    if not scheme or not netloc or not host or parsed.path or parsed.params or netloc.endswith(":"):
        raise InvalidAppOriginError(f"app_origin must be a plain origin: {app_origin!r}")

    canonical = f"{scheme}://{netloc}"

    for entry in allowlist:
        stripped = entry.strip()
        if not stripped:
            continue
        if stripped.startswith("*."):
            # Wildcard entry: only match over https
            if scheme != "https":
                continue
            suffix = stripped[1:].lower()  # e.g. ".vercel.app"
            # Match against ``host`` (hostname only, no port) so wildcards like
            # ``*.vercel.app`` accept ``myapp.vercel.app:3000``. Hostname must end
            # with the suffix AND not be the suffix itself (no bare-suffix match).
            if host.endswith(suffix) and host != suffix.lstrip("."):
                return
        else:
            # Exact match
            if canonical == stripped:
                return

    raise InvalidAppOriginError(f"app_origin not allowed: {app_origin!r}")


def build_authorize_url(
    redirect_uri: str,
    state: str,
    scopes: str | list[str] | tuple[str, ...] | None = None,
    code_verifier: str | None = None,
    client_config: GoogleOAuthClientConfig | None = None,
) -> tuple[str, str]:
    """Assemble the Google OAuth 2.0 consent URL the browser should navigate to.

    Self-validates ``redirect_uri`` against the exact registered redirect URIs (defense-in-depth)
    so direct callers cannot bypass the check. ``start_authorization`` also
    validates up-front to avoid leaking a pending DB row on rejection.

    ``code_verifier`` may be supplied so callers that want the verifier
    persisted to the DB before the URL exists can do so atomically; if None,
    the Flow autogenerates one and we return it.
    """
    # Require both halves up-front; otherwise consent completes but /callback fails every time
    # because exchange_code_for_tokens needs the secret for the code -> token roundtrip.
    client_id, client_secret = _require_client_credentials(client_config)
    _validate_redirect_uri(redirect_uri, client_config)

    scope_list = _coerce_scopes(scopes)
    flow = Flow.from_client_config(
        {
            "web": {
                "client_id": client_id,
                "client_secret": client_secret,
                "auth_uri": GOOGLE_AUTHORIZE_ENDPOINT,
                "token_uri": GOOGLE_TOKEN_ENDPOINT,
            }
        },
        scopes=scope_list,
        redirect_uri=redirect_uri,
        state=state,
        autogenerate_code_verifier=code_verifier is None,
    )
    if code_verifier is not None:
        flow.code_verifier = code_verifier
    url, _returned_state = flow.authorization_url(
        access_type="offline",
        prompt="consent",
    )
    # Flow.code_verifier is None when autogenerate is False AND we didn't set
    # it; that path is unreachable here, but raise (not assert) so a future
    # refactor can't silently leak a null verifier into the DB under -O.
    if not flow.code_verifier:
        raise RuntimeError("Flow did not produce a PKCE code_verifier")
    return url, flow.code_verifier


@dataclass(frozen=True)
class GoogleAuthorizationStart:
    authorize_url: str
    state: str
    # The row this consent creates or reconnects; the callback promotes this same id.
    credential_id: str


async def start_authorization(
    organization_id: str,
    redirect_uri: str,
    credential_name: str = DEFAULT_CREDENTIAL_NAME,
    scope_profile: str | None = None,
    app_origin: str | None = None,
    credential_id: str | None = None,
    initiator_id: str | None = None,
    set_account: bool = False,
) -> GoogleAuthorizationStart:
    """Start the consent flow, build the authorize URL, and persist the PKCE verifier.

    When ``credential_id`` is provided, re-authorize that existing connection in place: the fresh
    consent challenge is stamped onto the same row (keeping its live token working) and the callback
    promotes it back to active, so the credential id — and every workflow referencing it — is
    preserved. Otherwise a new pending credential is created.
    """
    _require_encryption()
    resolved_config = await resolve_client_config(organization_id)
    if resolved_config.config is None:
        raise ValueError("Google OAuth client credentials are not configured")
    if resolved_config.requires_resave:
        LOG.warning("Organization Google OAuth client config needs re-saving", organization_id=organization_id)
        raise InvalidRedirectURIError(ORGANIZATION_CLIENT_CONFIG_RESAVE_MESSAGE)
    _validate_redirect_uri(redirect_uri, resolved_config.config)
    if app_origin is not None:
        _validate_app_origin(app_origin, resolved_config.config)
    access = await app.AGENT_FUNCTION.google_credential_access(organization_id, "manage")

    is_plain_reconnect = credential_id is not None and scope_profile is None
    state = oauth_consent.generate_consent_state()
    nonce = oauth_consent.consent_nonce(state, initiator_id)
    # Pre-generate the PKCE verifier so the pending row lands with the verifier
    # populated in a single DB write — a crash mid-flow can no longer leave a
    # pending row that the callback would see as missing the verifier.
    code_verifier = secrets.token_urlsafe(64)
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    consent_expires_at = now + datetime.timedelta(seconds=CONSENT_TTL_SECONDS)

    if credential_id is not None:
        reauth_credential_id = credential_id
        consent_client_id = resolved_config.config.client_id
        # Re-request the scopes already granted (plus any profile) so the same workflow blocks keep working.
        requested_scopes_override = scopes_for_profile(scope_profile) if scope_profile is not None else None
        is_send_upgrade = scope_profile in _SEND_UPGRADE_SCOPE_PROFILES
        is_organize_upgrade = scope_profile == GOOGLE_OAUTH_SCOPE_PROFILE_GMAIL_ORGANIZE

        def adjust_scopes(row: GoogleOAuthCredentialBase, scopes: list[str]) -> list[str]:
            if is_organize_upgrade and not row.google_subject:
                raise GmailSendUpgradeUnavailableError(
                    "This connection has no verified Google account identity. Create a new Gmail connection instead."
                )
            # Without a recorded account the callback cannot prove the same account signed in again, so the user
            # must explicitly choose which account the connection uses (set_account); the callback records it.
            if not (row.google_subject or row.email_address or set_account):
                if is_send_upgrade:
                    raise GmailSendUpgradeUnavailableError(
                        "This connection has no recorded Google account, so sending cannot be added to it. "
                        "Create a new Gmail connection for sending."
                    )
                raise GmailSendUpgradeUnavailableError(
                    "This connection has no recorded Google account, so it cannot be reconnected in place. "
                    "Create a new connection instead."
                )
            if is_plain_reconnect:
                merged = list(row.scopes_granted) or scopes
                if GOOGLE_DRIVE_FILE_SCOPE not in row.scopes_granted and has_required_scopes(
                    row.scopes_granted, GOOGLE_DRIVE_SCOPES
                ):
                    merged = _merge_scopes(merged, (GOOGLE_DRIVE_FILE_SCOPE,))
            else:
                merged = (
                    _merge_scopes(row.scopes_granted, scopes)
                    if is_send_upgrade
                    else _merge_scopes(scopes, row.scopes_granted)
                )
            if GOOGLE_GMAIL_SEND_SCOPE in row.scopes_granted:
                merged = _merge_scopes(merged, GOOGLE_GMAIL_SEND_SCOPES)
            normalized_email_scope = _normalized_scopes(["email"])
            merged = [scope for scope in merged if _normalized_scopes([scope]) != normalized_email_scope]
            merged = _merge_scopes(merged, ("openid", "email"))
            return merged

        async def begin_reauthorization(
            authorization: GoogleCredentialAccess | None,
        ) -> GoogleOAuthCredentialBase | None:
            return await app.DATABASE.google_oauth.begin_reauthorization(
                credential_id=reauth_credential_id,
                organization_id=organization_id,
                consent_nonce=nonce,
                consent_redirect_uri=redirect_uri,
                consent_expires_at=consent_expires_at,
                consent_code_verifier=code_verifier,
                now=now,
                consent_app_origin=app_origin,
                client_id=consent_client_id,
                requested_scopes=requested_scopes_override,
                fallback_scopes=list(GOOGLE_SHEETS_SCOPES),
                adjust_scopes=adjust_scopes,
                access=authorization,
            )

        async with google_access_token_cache_lock(organization_id, credential_id):
            reauth = await begin_reauthorization(access)
            if reauth is None and access is not None:
                claim_access = await app.AGENT_FUNCTION.google_credential_access(organization_id, "claim")
                reauth = await begin_reauthorization(claim_access)
        if reauth is None:
            raise CredentialNotReauthorizableError("Google OAuth credential not found or not in a reconnectable state")
        requested_scopes = _coerce_scopes(reauth.scopes_requested or reauth.scopes_granted)
    else:
        credential_id = generate_google_oauth_credential_id()
        requested_scopes = _merge_scopes(scopes_for_profile(scope_profile), ("openid", "email"))
        await app.DATABASE.google_oauth.insert_pending_credential(
            credential_id=credential_id,
            organization_id=organization_id,
            credential_name=credential_name,
            scopes_requested=requested_scopes,
            consent_nonce=nonce,
            consent_redirect_uri=redirect_uri,
            consent_expires_at=consent_expires_at,
            consent_app_origin=app_origin,
            consent_code_verifier=code_verifier,
            client_id=resolved_config.config.client_id,
            access=access,
        )

    authorize_url, _ = build_authorize_url(
        redirect_uri=redirect_uri,
        state=state,
        scopes=requested_scopes,
        code_verifier=code_verifier,
        client_config=resolved_config.config,
    )

    return GoogleAuthorizationStart(authorize_url=authorize_url, state=state, credential_id=credential_id)


_ADDRESS_IN_TEXT = re.compile(r"[^\s<>()]+@[^\s<>()]+")


def account_name_from_address(email_address: str) -> str:
    local = email_address.rsplit("@", 1)[0]
    words = re.split(r"[._-]+", local)
    return " ".join(word[0].upper() + word[1:] for word in words if word) or local


async def promote_pending_credential(
    organization_id: str,
    state: str,
    initiator_id: str | None,
    refresh_token: str,
    scopes_granted: str | list[str] | tuple[str, ...] | None,
    identity: GoogleIdentity | None = None,
    *,
    credential_id: str,
    is_claim: bool = False,
    consent_client_id: str | None = None,
    default_name: str | None = None,
    share: bool = False,
) -> GoogleOAuthCredentialBase:
    """Encrypt the refresh token and promote the matching pending row to active."""
    nonce = oauth_consent.consent_nonce(state, initiator_id)
    _require_encryption()
    encrypted_token = await encryptor.encrypt(refresh_token, DEFAULT_ENCRYPT_METHOD)
    async with (
        google_client_config_lock(organization_id),
        google_access_token_cache_lock(organization_id, credential_id),
    ):
        if consent_client_id is not None:
            resolved = await resolve_client_config(organization_id)
            if resolved.config is None or resolved.config.client_id != consent_client_id:
                raise InvalidConsentNonceError("Google OAuth client configuration changed; restart consent")
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        credential = await app.DATABASE.google_oauth.promote_pending_to_active(
            organization_id=organization_id,
            credential_id=credential_id,
            nonce=nonce,
            encrypted_refresh_token=encrypted_token,
            encrypted_method=DEFAULT_ENCRYPT_METHOD,
            scopes_granted=_coerce_scopes(scopes_granted),
            now=now,
            initiating_user_id=None if initiator_id == synthetic_user_id(organization_id) else initiator_id,
            google_subject=identity.subject if identity else None,
            email_address=identity.email if identity else None,
            default_name=default_name,
            share=share,
            access=await app.AGENT_FUNCTION.google_credential_access(
                organization_id, "claim" if is_claim else "manage"
            ),
        )
        if credential.id != credential_id:
            raise InvalidConsentNonceError("Unknown or already consumed OAuth consent nonce")
        try:
            await _invalidate_google_access_token_cache_locked(organization_id, credential.id)
        except Exception:
            LOG.warning(
                "Failed to invalidate access-token cache after promotion", credential_id=credential.id, exc_info=True
            )
    return credential


async def mark_credential_expired(
    organization_id: str,
    credential_id: str,
    expected_version: datetime.datetime | None = None,
    *,
    error: ExpiredRefreshTokenError | None = None,
    authorization_context: GoogleCredentialAuthorizationContext | None = None,
) -> None:
    """Flip an active credential to the "needs reconnect" (``error``) state after its refresh token
    is rejected upstream, and invalidate any cached access token. Best-effort: never raises, so the
    token-minting path stays ``token | None``.
    """
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    try:
        async with google_access_token_cache_lock(organization_id, credential_id):
            flipped = await app.DATABASE.google_oauth.mark_needs_reconnect(
                organization_id=organization_id,
                credential_id=credential_id,
                now=now,
                expected_version=expected_version,
                access=await app.AGENT_FUNCTION.google_credential_access(
                    organization_id, "use", credential_id=credential_id, authorization_context=authorization_context
                ),
            )
            if flipped is not None:
                await _invalidate_google_access_token_cache_locked(organization_id, credential_id)
    except Exception:
        LOG.warning(
            "Failed to mark Google OAuth credential as needing reconnect",
            credential_id=credential_id,
            exc_info=True,
        )
        return
    if flipped is None:
        return
    LOG.info(
        "Marked Google OAuth credential as needing reconnect after refresh token was rejected",
        credential_id=credential_id,
        organization_id=organization_id,
        google_error=error.google_error if error else None,
        google_error_description=error.google_error_description if error else None,
    )


async def load_pending_consent_context(
    organization_id: str,
    state: str,
    initiator_id: str | None,
) -> PendingConsentContext | None:
    """Fetch the redirect_uri + PKCE verifier the callback needs to replay to Google."""
    access = await app.AGENT_FUNCTION.google_credential_access(organization_id, "manage")
    pending = await app.DATABASE.google_oauth.load_pending_by_nonce(
        organization_id=organization_id,
        nonce=oauth_consent.consent_nonce(state, initiator_id),
        access=access,
    )
    if pending is None and access is not None:
        pending = await app.DATABASE.google_oauth.load_pending_by_nonce(
            organization_id=organization_id,
            nonce=oauth_consent.consent_nonce(state, initiator_id),
            access=await app.AGENT_FUNCTION.google_credential_access(organization_id, "claim"),
        )
    return pending


async def exchange_code_for_tokens(
    code: str,
    redirect_uri: str,
    code_verifier: str | None,
    organization_id: str | None = None,
    client_config: GoogleOAuthClientConfig | None = None,
) -> dict:
    """Exchange an OAuth authorization code for access and refresh tokens."""
    if client_config is None:
        resolved_config = await resolve_client_config(organization_id)
        client_config = resolved_config.config
    client_id, client_secret = _require_client_credentials(client_config)

    # ``code_verifier`` is passed to ``fetch_token`` (where the PKCE verification
    # actually happens); ``Flow.from_client_config`` ignores the kwarg.
    flow = Flow.from_client_config(
        {
            "web": {
                "client_id": client_id,
                "client_secret": client_secret,
                "auth_uri": GOOGLE_AUTHORIZE_ENDPOINT,
                "token_uri": GOOGLE_TOKEN_ENDPOINT,
            }
        },
        scopes=None,
        redirect_uri=redirect_uri,
    )
    await asyncio.to_thread(flow.fetch_token, code=code, code_verifier=code_verifier)
    creds = flow.credentials
    # creds.scopes reflects what we *requested* on this Flow (None here, since we pass scopes=None at callback);
    # Google's actually-granted scopes live on creds.granted_scopes / flow.oauth2session.token["scope"].
    granted = creds.granted_scopes or flow.oauth2session.token.get("scope") or ""
    if isinstance(granted, (list, tuple)):
        granted = " ".join(granted)
    token_data = {
        "access_token": creds.token,
        "refresh_token": creds.refresh_token,
        "scope": granted,
        "expiry": creds.expiry.isoformat() if creds.expiry else None,
    }
    # Google sends refresh_token_expires_in only when the person gave access for a limited time.
    for key in ("id_token", "refresh_token_expires_in"):
        if value := flow.oauth2session.token.get(key):
            token_data[key] = value
    return token_data


async def verify_google_identity(id_token: str | None, client_id: str) -> GoogleIdentity | None:
    """The account behind an ID token, or None unless its signature, audience and email_verified all hold."""
    if not id_token:
        return None
    try:
        # verify_oauth2_token is synchronous and fetches Google's signing certificates over the network.
        claims = await asyncio.to_thread(
            google_id_token.verify_oauth2_token, id_token, GoogleAuthRequest(), client_id, clock_skew_in_seconds=10
        )
    except Exception as exc:
        LOG.warning("Google ID token verification failed", error_type=type(exc).__name__)
        return None
    subject = claims.get("sub")
    email = claims.get("email")
    if not isinstance(subject, str) or not subject or not isinstance(email, str) or not email:
        return None
    if claims.get("email_verified") is not True:
        return None
    return GoogleIdentity(subject=subject, email=normalize_email_address(email))


def _required_consent_scopes(context: PendingConsentContext, scopes_granted: Sequence[str]) -> set[str]:
    prior_scopes = _normalized_scopes(context.scopes_granted)
    required_scopes = _normalized_scopes(context.scopes_requested) | prior_scopes
    granted_scopes = _normalized_scopes(scopes_granted)
    if not required_scopes.isdisjoint({GOOGLE_GMAIL_MODIFY_SCOPE}) and grants_gmail_organize(granted_scopes):
        required_scopes.remove(GOOGLE_GMAIL_MODIFY_SCOPE)
    if (
        GOOGLE_DRIVE_FILE_SCOPE in required_scopes  # nosemgrep: incomplete-url-substring-sanitization
        and GOOGLE_DRIVE_FILE_SCOPE not in prior_scopes
        and _normalized_scopes(GOOGLE_DRIVE_SCOPES) <= granted_scopes
    ):
        required_scopes.remove(GOOGLE_DRIVE_FILE_SCOPE)
    return required_scopes


async def verify_gmail_send_consent(
    context: PendingConsentContext,
    scopes_granted: Sequence[str],
    id_token: str | None,
    client_id: str,
    *,
    gmail_send: bool = True,
) -> GoogleIdentity | None:
    """Check reconnect consent before anything is written to the connection."""
    if gmail_send:
        identity = await verify_google_identity(id_token, client_id)
        if identity is None:
            raise GmailSendConsentRejectedError(GmailSendConsentRejection.IDENTITY_UNVERIFIED)
    else:
        identity = None
    missing_scopes = frozenset(_required_consent_scopes(context, scopes_granted) - _normalized_scopes(scopes_granted))
    if missing_scopes:
        raise GmailSendConsentRejectedError(
            GmailSendConsentRejection.SCOPES_NOT_GRANTED,
            gmail_send=gmail_send,
            missing_scopes=missing_scopes,
        )
    identity_required = gmail_send or bool(context.google_subject or context.email_address)
    if not identity_required:
        return None
    if identity is None:
        identity = await verify_google_identity(id_token, client_id)
        if identity is None:
            raise GmailSendConsentRejectedError(
                GmailSendConsentRejection.IDENTITY_UNVERIFIED,
                gmail_send=gmail_send,
            )
    if context.google_subject:
        same_account = identity.subject == context.google_subject
    elif context.email_address:
        same_account = identity.email == normalize_email_address(context.email_address)
    else:
        same_account = True
    if not same_account:
        raise GmailSendConsentRejectedError(GmailSendConsentRejection.ACCOUNT_MISMATCH, gmail_send=gmail_send)
    return identity


async def resolve_gmail_send_authorization(organization_id: str, credential_id: str | None) -> GmailSendAuthorization:
    """Mint a send token for exactly this connection, or say why it cannot send."""
    credential_id = (credential_id or "").strip()
    if not credential_id:
        return GmailSendAuthorization(GmailSendAuthorizationStatus.CONFIGURATION)
    row = await app.DATABASE.google_oauth.get_credential(
        organization_id,
        credential_id,
        access=await app.AGENT_FUNCTION.google_credential_access(organization_id, "use", credential_id=credential_id),
    )
    if row is None:
        return GmailSendAuthorization(GmailSendAuthorizationStatus.CONFIGURATION)
    if row.state == STATE_ERROR:
        return GmailSendAuthorization(GmailSendAuthorizationStatus.RECONNECT)
    if row.state != STATE_ACTIVE:
        return GmailSendAuthorization(GmailSendAuthorizationStatus.CONFIGURATION)
    if GOOGLE_GMAIL_SEND_SCOPE not in row.scopes_granted:
        return GmailSendAuthorization(GmailSendAuthorizationStatus.MISSING_SCOPE)
    if not row.google_subject or not row.email_address:
        return GmailSendAuthorization(GmailSendAuthorizationStatus.RECONNECT)

    async def refresh_for_send() -> GoogleRefreshResult:
        current = await app.DATABASE.google_oauth.get_credential(
            organization_id,
            credential_id,
            access=await app.AGENT_FUNCTION.google_credential_access(
                organization_id, "use", credential_id=credential_id
            ),
        )
        if (
            current is None
            or current.google_subject != row.google_subject
            or current.email_address != row.email_address
        ):
            raise GoogleCredentialChangedError("Google credential changed during token refresh")
        credential_secrets = await load_credential_secrets(organization_id, credential_id)
        if credential_secrets.credential_version != row.modified_at:
            raise GoogleCredentialChangedError("Google credential changed during token refresh")
        return await refresh_and_rotate(
            organization_id=organization_id,
            credential_id=credential_id,
            credential_secrets=credential_secrets,
        )

    try:
        refreshed = await app.AGENT_FUNCTION.refresh_google_credential(
            organization_id, credential_id, refresh_for_send, required_scopes=(GOOGLE_GMAIL_SEND_SCOPE,)
        )
    except ExpiredRefreshTokenError as exc:
        await mark_credential_expired(organization_id, credential_id, expected_version=row.modified_at, error=exc)
        return GmailSendAuthorization(GmailSendAuthorizationStatus.RECONNECT)
    except ClientConfigMismatchError:
        return GmailSendAuthorization(GmailSendAuthorizationStatus.RECONNECT)
    except GoogleCredentialChangedError:
        return GmailSendAuthorization(GmailSendAuthorizationStatus.RECONNECT)
    except Exception as exc:
        LOG.warning(
            "Gmail send authorization failed",
            organization_id=organization_id,
            credential_id=credential_id,
            error_type=type(exc).__name__,
        )
        return GmailSendAuthorization(GmailSendAuthorizationStatus.UNAVAILABLE)
    return GmailSendAuthorization(
        GmailSendAuthorizationStatus.READY,
        access_token=refreshed.access_token,
        from_address=row.email_address,
    )


async def refresh_access_token(
    refresh_token: str,
    organization_id: str | None = None,
    client_config: GoogleOAuthClientConfig | None = None,
) -> dict:
    """Exchange a refresh token for a new access token via google-auth."""
    if client_config is None:
        resolved_config = await resolve_client_config(organization_id, strict=False)
        client_config = resolved_config.config
    client_id, client_secret = _require_client_credentials(client_config)

    creds = Credentials(
        token=None,
        refresh_token=refresh_token,
        token_uri=GOOGLE_TOKEN_ENDPOINT,
        client_id=client_id,
        client_secret=client_secret,
    )
    try:
        await asyncio.to_thread(creds.refresh, GoogleAuthRequest())
    except RefreshError as exc:
        raise _refresh_failure(exc) from exc
    except GoogleAuthError as exc:
        raise MissingAccessTokenError(f"Google token refresh failed: {exc}") from exc
    return {
        "access_token": creds.token,
        "expiry": creds.expiry.isoformat() if creds.expiry else None,
    }


async def load_credential_secrets(
    organization_id: str,
    credential_id: str,
    *,
    authorization_context: GoogleCredentialAuthorizationContext | None = None,
) -> GoogleCredentialSecrets:
    """Fetch + decrypt an active credential's refresh token."""
    payload = await app.DATABASE.google_oauth.load_active_ciphertext(
        organization_id=organization_id,
        credential_id=credential_id,
        access=await app.AGENT_FUNCTION.google_credential_access(
            organization_id, "use", credential_id=credential_id, authorization_context=authorization_context
        ),
    )
    if payload is None:
        raise ValueError(f"No active Google OAuth credential found: {credential_id}")
    refresh_token = await encryptor.decrypt(payload.encrypted_refresh_token, payload.encrypted_method)
    return GoogleCredentialSecrets(
        refresh_token=refresh_token,
        scopes=payload.scopes_granted,
        client_id=payload.client_id,
        credential_version=payload.credential_version,
        encrypted_refresh_token=payload.encrypted_refresh_token,
    )


async def access_token_from_secrets(
    credential_secrets: GoogleCredentialSecrets,
    organization_id: str | None = None,
) -> str:
    """Exchange loaded secrets for an access token. Network-only; no DB."""
    if not credential_secrets.refresh_token:
        raise ValueError("OAuth credential is missing refresh_token")
    if organization_id is None:
        token_data = await refresh_access_token(credential_secrets.refresh_token)
    else:
        resolved_config = await resolve_client_config(organization_id, strict=False)
        if credential_secrets.client_id is not None and (
            resolved_config.config is None or resolved_config.config.client_id != credential_secrets.client_id
        ):
            raise ClientConfigMismatchError(
                "Google OAuth client configuration changed since this credential was connected; reconnect the account"
            )
        token_data = await refresh_access_token(
            credential_secrets.refresh_token,
            organization_id=organization_id,
            client_config=resolved_config.config,
        )
    access_token = token_data.get("access_token")
    if not access_token:
        raise MissingAccessTokenError("Google token response did not include access_token")
    return access_token


async def credentials_from_secrets(
    credential_secrets: GoogleCredentialSecrets,
    organization_id: str | None = None,
    requested_scopes: Sequence[str] | None = None,
) -> Credentials:
    """Build a refreshed ``Credentials`` from already-decrypted secrets. Network-only; no DB."""
    resolved_config = await resolve_client_config(organization_id, strict=False)
    if credential_secrets.client_id is not None and (
        resolved_config.config is None or resolved_config.config.client_id != credential_secrets.client_id
    ):
        raise ClientConfigMismatchError(
            "Google OAuth client configuration changed since this credential was connected; reconnect the account"
        )
    client_id, client_secret = _require_client_credentials(resolved_config.config)
    creds = Credentials(
        token=None,
        refresh_token=credential_secrets.refresh_token,
        token_uri=GOOGLE_TOKEN_ENDPOINT,
        client_id=client_id,
        client_secret=client_secret,
        scopes=list(requested_scopes) if requested_scopes is not None else credential_secrets.scopes,
    )
    try:
        await asyncio.to_thread(creds.refresh, GoogleAuthRequest())
    except RefreshError as exc:
        raise _refresh_failure(exc) from exc
    except GoogleAuthError as exc:
        raise MissingAccessTokenError(f"Google token refresh failed: {exc}") from exc
    if not creds.token:
        raise MissingAccessTokenError("Google token response did not include access_token")
    return creds


async def _ciphertext_if_token_unchanged(organization_id: str, credential_id: str, refresh_token: str) -> str | None:
    payload = await app.DATABASE.google_oauth.load_active_ciphertext(
        organization_id=organization_id,
        credential_id=credential_id,
        access=await app.AGENT_FUNCTION.google_credential_access(organization_id, "use", credential_id=credential_id),
    )
    if payload is None:
        return None
    stored_refresh_token = await encryptor.decrypt(payload.encrypted_refresh_token, payload.encrypted_method)
    if not hmac.compare_digest(stored_refresh_token, refresh_token):
        return None
    return payload.encrypted_refresh_token


async def refresh_and_rotate(
    *,
    organization_id: str,
    credential_id: str,
    credential_secrets: GoogleCredentialSecrets,
    requested_scopes: Sequence[str] | None = None,
) -> GoogleRefreshResult:
    if requested_scopes is None:
        creds = await credentials_from_secrets(credential_secrets, organization_id)
    else:
        creds = await credentials_from_secrets(
            credential_secrets,
            organization_id,
            requested_scopes=requested_scopes,
        )
    access_token = creds.token
    if not isinstance(access_token, str) or not access_token:
        raise MissingAccessTokenError("Google token response did not include access_token")

    credential_version = credential_secrets.credential_version
    new_refresh_token = creds.refresh_token
    if (
        isinstance(new_refresh_token, str)
        and new_refresh_token
        and new_refresh_token != credential_secrets.refresh_token
    ):
        try:
            if credential_secrets.encrypted_refresh_token is None:
                raise ValueError("Google OAuth credential is missing its encrypted refresh token")
            encrypted_refresh_token = await encryptor.encrypt(new_refresh_token, DEFAULT_ENCRYPT_METHOD)
            now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)

            async def replace_refresh_token(expected_encrypted_refresh_token: str) -> bool:
                return await app.DATABASE.google_oauth.update_active_refresh_token(
                    organization_id=organization_id,
                    credential_id=credential_id,
                    encrypted_refresh_token=encrypted_refresh_token,
                    encrypted_method=DEFAULT_ENCRYPT_METHOD,
                    now=now,
                    expected_encrypted_refresh_token=expected_encrypted_refresh_token,
                    access=await app.AGENT_FUNCTION.google_credential_access(
                        organization_id, "use", credential_id=credential_id
                    ),
                )

            updated = await replace_refresh_token(credential_secrets.encrypted_refresh_token)
            if not updated:
                # A re-encryption (e.g. the AES-GCM backfill) changes the ciphertext but not the token; retry once
                # against the new ciphertext so the rotated token is not lost.
                current_ciphertext = await _ciphertext_if_token_unchanged(
                    organization_id, credential_id, credential_secrets.refresh_token
                )
                updated = current_ciphertext is not None and await replace_refresh_token(current_ciphertext)
            if not updated:
                raise ValueError("Google OAuth credential changed during refresh-token rotation")
            credential_version = now
        except Exception as exc:
            LOG.exception(
                "Failed to persist rotated Google refresh token",
                organization_id=organization_id,
                credential_id=credential_id,
            )
            raise RotatedRefreshTokenPersistenceError(
                "Failed to persist rotated Google refresh token; reconnect the Google account"
            ) from exc
    granted_scopes = None
    expires_at = None
    if requested_scopes is not None:
        granted_scopes = tuple(creds.granted_scopes) if creds.granted_scopes is not None else None
        expires_at = creds.expiry
    return GoogleRefreshResult(
        access_token=access_token,
        credential_version=credential_version,
        granted_scopes=granted_scopes,
        expires_at=expires_at,
    )


async def get_credentials_for_org(
    organization_id: str, *, authorization_context: GoogleCredentialAuthorizationContext | None = None
) -> list[GoogleOAuthCredentialBase]:
    """List all active Google OAuth credentials for an organization (metadata only)."""
    return await app.DATABASE.google_oauth.list_active_for_org(
        organization_id=organization_id,
        access=await app.AGENT_FUNCTION.google_credential_access(
            organization_id, "list", authorization_context=authorization_context
        ),
    )


async def get_visible_credentials_for_org(organization_id: str) -> list[GoogleOAuthCredentialBase]:
    return await app.DATABASE.google_oauth.list_visible_for_org(
        organization_id=organization_id,
        access=await app.AGENT_FUNCTION.google_credential_access(organization_id, "list"),
    )


def _matches_reference(credential: GoogleOAuthCredentialBase, normalized_reference: str) -> bool:
    if not normalized_reference:
        return False
    return (
        credential.credential_name.strip().casefold() == normalized_reference
        or (credential.email_address or "").strip().casefold() == normalized_reference
    )


@dataclass(frozen=True)
class GoogleConnectionResolution:
    status: str
    reference: str
    credential: GoogleOAuthCredentialBase | None
    candidates: tuple[GoogleOAuthCredentialBase, ...]
    matches: tuple[GoogleOAuthCredentialBase, ...]


def resolve_connection_reference(
    credentials: Sequence[GoogleOAuthCredentialBase], reference: str
) -> GoogleConnectionResolution:
    """Resolve one connection name, account email, or stored id against the rows given.

    Active rows win outright over same-named non-active ones, so a stale connection sharing a name
    with a healthy one never makes it ambiguous.
    """
    reference = reference.strip()
    normalized = reference.casefold()
    matches = [
        credential
        for credential in credentials
        if credential.id == reference or _matches_reference(credential, normalized)
    ]
    active = [credential for credential in matches if credential.state == STATE_ACTIVE]
    candidates = active or matches
    if not candidates:
        status = "not_found"
    elif len({credential.id for credential in candidates}) != 1:
        status = "ambiguous"
    else:
        status = "resolved"
    return GoogleConnectionResolution(
        status=status,
        reference=reference,
        credential=candidates[0] if status == "resolved" else None,
        candidates=tuple(candidates),
        matches=tuple(matches),
    )


async def resolve_credential_reference(organization_id: str, reference: str) -> str:
    """Map a caller-supplied Google connection reference onto a stored credential id.

    The stored id appears nowhere outside the block editor's account dropdown, so a hand-written
    or agent-written block reaches here carrying the connection name or the account email instead.
    Accept all three. Unresolvable references come back unchanged; the caller reports not-found.
    """
    reference = reference.strip()
    if not reference or reference.startswith(f"{GOOGLE_OAUTH_CREDENTIAL_PREFIX}_"):
        return reference

    credentials = await get_visible_credentials_for_org(organization_id)
    resolution = resolve_connection_reference(credentials, reference)
    return resolution.credential.id if resolution.credential is not None else reference


# Two names of this length still fit into the 400 characters that the agent of a later step reads of a failed download.
_REFUSAL_NAME_MAX_CHARS = 64


def _name_in_refusal(name: str) -> str:
    name = " ".join(name.splitlines()).strip()
    return name if len(name) <= _REFUSAL_NAME_MAX_CHARS else f"{name[: _REFUSAL_NAME_MAX_CHARS - 1].rstrip()}…"


async def describe_credential_failure(
    organization_id: str,
    reference: str,
    *,
    visible_reason: str = "Reconnect the Google account: no valid access token.",
) -> str:
    """Explain why ``reference`` produced no access token, in terms the workflow author can act on."""
    return str(await credential_failure(organization_id, reference, visible_reason=visible_reason))


async def credential_failure(organization_id: str, reference: str, *, visible_reason: str) -> ValueError:
    """The same explanation as an error to raise."""
    try:
        credentials = await get_visible_credentials_for_org(organization_id)
    except Exception:
        LOG.warning("Failed to list Google connections while describing a credential failure", exc_info=True)
        return ValueError(visible_reason)
    reference = reference.strip()
    if any(credential.id == reference for credential in credentials):
        return ValueError(visible_reason)

    matches = resolve_connection_reference(credentials, reference).matches
    if len(matches) == 1:
        return ValueError(visible_reason)
    if len(matches) > 1:
        return ValueError(
            f"credential_id '{reference}' matches {len(matches)} connected Google accounts. "
            "Rename them on the Integrations page, or pick the account in the block editor."
        )
    hidden: list[GoogleOAuthCredentialBase] = []
    try:
        access = await app.AGENT_FUNCTION.google_credential_access(organization_id, "list")
        if access is not None:
            hidden = await app.DATABASE.google_oauth.list_hidden_for_org(organization_id, access=access)
    except Exception:
        LOG.warning("Failed to list hidden Google connections while describing a credential failure", exc_info=True)
    hidden_matches = resolve_connection_reference(hidden, reference).matches
    if hidden_matches or (hidden and not credentials):
        account = hidden_matches[0] if len(hidden_matches) == 1 else None
        # Cut first: the search for an address takes quadratic time on a long text without spaces.
        label = (account.credential_name if account else reference)[:200]
        # A person can name an account with its address, which a colleague who runs the step may not know.
        name = _ADDRESS_IN_TEXT.sub(lambda address: account_name_from_address(address[0]), label)
        owner = None
        if account and account.initiating_user_id:
            owner = await app.AGENT_FUNCTION.member_display_name(organization_id, account.initiating_user_id)
        # The names come after the ways out, because some readers get only the start of this text.
        diagnosis = (
            "Couldn't use the Google account.\n"
            "Fix: pick one that everyone in your organization can use, or ask its owner to share it, "
            "or to save the workflow and run it in the app.\n"
            f"Account: “{_name_in_refusal(name)}”, connected by {_name_in_refusal(owner or '') or 'its owner'} "
            "for their own runs only."
        )
        # Programs of customers can look for this earlier wording, so it stays as it is.
        earlier_wording = (
            f"credential_id '{reference}' can't be used by this run: this Google account is personal, so only runs "
            "started by the person who connected it, on a version of the workflow they saved, can use it. If you "
            "connected it, open and save the workflow, then run it again. Runs started with an API key, or by a "
            "schedule made with one, need an account shared with the organization: the person who connected "
            "it chooses Share with organization on the Integrations page."
        )
        return FailureWithShortReason(diagnosis, for_programs=earlier_wording)
    if not credentials:
        return ValueError(
            f"credential_id '{reference}' cannot be resolved: no Google account is connected to this "
            "organization. Connect one on the Integrations page."
        )
    names = ", ".join(f"'{credential.credential_name}'" for credential in credentials)
    return ValueError(
        f"credential_id '{reference}' does not match any connected Google account. "
        f"Connected accounts: {names}. Use one of those names, the account email, or pick the "
        "account in the block editor."
    )


async def update_email_address(
    *,
    organization_id: str,
    credential_id: str,
    email_address: str,
    only_if_null: bool,
    expected_version: datetime.datetime | None = None,
) -> bool:
    async with google_access_token_cache_lock(organization_id, credential_id):
        return await app.DATABASE.google_oauth.update_email_address(
            organization_id=organization_id,
            credential_id=credential_id,
            email_address=email_address,
            only_if_null=only_if_null,
            expected_version=expected_version,
            access=await app.AGENT_FUNCTION.google_credential_access(
                organization_id, "use", credential_id=credential_id
            ),
        )


# google-auth 2.x has no first-class async revoke helper; keep the 10-line httpx POST.
async def _revoke_refresh_token_at_google(refresh_token: str) -> bool:
    """Best-effort call to Google's revoke endpoint. True only when Google confirmed it."""
    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                GOOGLE_REVOKE_ENDPOINT,
                data={"token": refresh_token},
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                timeout=10,
            )
        if response.is_success:
            return True
        LOG.warning(
            "Google token revocation returned non-success",
            status_code=response.status_code,
            body=response.text[:200],
        )
    except Exception as exc:
        LOG.warning("Failed to revoke Google refresh token upstream", error=str(exc))
    return False


async def rename_credential(
    organization_id: str,
    credential_id: str,
    credential_name: str,
) -> GoogleOAuthCredentialBase | None:
    """Rename a visible Google OAuth credential. Returns None for not-found / wrong-state / wrong-org."""
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    return await app.DATABASE.google_oauth.rename_active(
        organization_id=organization_id,
        credential_id=credential_id,
        credential_name=credential_name,
        now=now,
        access=await app.AGENT_FUNCTION.google_credential_access(organization_id, "manage"),
    )


async def revoke_credential(organization_id: str, credential_id: str) -> bool:
    """Mark local row revoked, invalidate access-token cache, and revoke upstream at Google when no other
    connection uses the same account: Google ends the access of all of them at once."""
    async with google_access_token_cache_lock(organization_id, credential_id):
        payload = await app.DATABASE.google_oauth.load_ciphertext_for_revoke(
            organization_id=organization_id,
            credential_id=credential_id,
            access=await app.AGENT_FUNCTION.google_credential_access(organization_id, "manage"),
        )
        if not payload.exists:
            return False

        refresh_token: str | None = None
        if payload.encrypted_refresh_token and payload.encrypted_method:
            try:
                refresh_token = await encryptor.decrypt(payload.encrypted_refresh_token, payload.encrypted_method)
            except Exception as exc:
                LOG.warning(
                    "Failed to decrypt refresh token for upstream revocation",
                    credential_id=credential_id,
                    error=str(exc),
                )

        # Scrub before looking for other connections, so that of two Disconnects at once at least one revokes at Google.
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        revoked_id = await app.DATABASE.google_oauth.mark_revoked_and_scrub(
            organization_id=organization_id,
            credential_id=credential_id,
            now=now,
            access=await app.AGENT_FUNCTION.google_credential_access(organization_id, "manage"),
        )

        if revoked_id is not None:
            try:
                await _invalidate_google_access_token_cache_locked(organization_id, credential_id)
            except Exception:
                LOG.warning(
                    "Failed to invalidate access-token cache on revoke",
                    credential_id=credential_id,
                    exc_info=True,
                )
            google_grant_revoked = False
            if refresh_token:
                try:
                    if not await app.DATABASE.google_oauth.has_other_active_connection(
                        credential_id,
                        google_subject=payload.google_subject,
                        email_address=payload.email_address,
                        client_id=payload.client_id,
                    ):
                        google_grant_revoked = await _revoke_refresh_token_at_google(refresh_token)
                except Exception:
                    LOG.warning(
                        "Failed to look for other connections to the same Google account",
                        credential_id=credential_id,
                        exc_info=True,
                    )
            LOG.info(
                "Revoked Google OAuth credential",
                credential_id=credential_id,
                organization_id=organization_id,
                google_grant_revoked=google_grant_revoked,
            )
            return True
        return False

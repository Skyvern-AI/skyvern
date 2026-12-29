import dataclasses
import datetime
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Protocol

import structlog
from google.oauth2.credentials import Credentials
from sqlalchemy.exc import SQLAlchemyError

from skyvern.forge import app
from skyvern.forge.sdk.db.repositories.google_oauth import STATE_ACTIVE, STATE_ERROR
from skyvern.forge.sdk.schemas.google_credential_authorization import GoogleCredentialAuthorizationContext
from skyvern.forge.sdk.schemas.google_oauth import GoogleOAuthCredentialBase
from skyvern.forge.sdk.services import google_oauth_service


class DrivePickerTokenStatus(StrEnum):
    READY = "ready"
    OWNER_ONLY = "owner_only"
    PICKER_RECONNECT_REQUIRED = "picker_reconnect_required"
    TOKEN_TOO_BROAD = "token_too_broad"
    RECONNECT_REQUIRED = "reconnect_required"
    RETRY_REQUIRED = "retry_required"
    DATABASE_UNAVAILABLE = "database_unavailable"
    CONFIGURATION_UNAVAILABLE = "configuration_unavailable"


class _PickerCredentialChanged(ValueError):
    pass


@dataclass(frozen=True)
class DrivePickerToken:
    status: DrivePickerTokenStatus
    access_token: str | None = field(default=None, repr=False)
    expires_at: datetime.datetime | None = None


async def _owned_credential(
    organization_id: str,
    credential_id: str,
    current_user_id: str | None,
) -> tuple[DrivePickerTokenStatus | None, GoogleOAuthCredentialBase | None]:
    try:
        credential = await app.DATABASE.google_oauth.get_credential(
            organization_id,
            credential_id,
            access=await app.AGENT_FUNCTION.google_credential_access(
                organization_id, "use", credential_id=credential_id
            ),
        )
    except SQLAlchemyError:
        return DrivePickerTokenStatus.DATABASE_UNAVAILABLE, None
    if credential is None or current_user_id is None or credential.initiating_user_id != current_user_id:
        return DrivePickerTokenStatus.OWNER_ONLY, None
    return None, credential


async def resolve_drive_picker_token(
    organization_id: str,
    credential_id: str,
    current_user_id: str | None,
) -> DrivePickerToken:
    status, credential = await _owned_credential(organization_id, credential_id, current_user_id)
    if status is not None:
        return DrivePickerToken(status)
    if credential is None:
        return DrivePickerToken(DrivePickerTokenStatus.OWNER_ONLY)
    if credential.state == STATE_ERROR:
        return DrivePickerToken(DrivePickerTokenStatus.RECONNECT_REQUIRED)
    if credential.state != STATE_ACTIVE:
        return DrivePickerToken(DrivePickerTokenStatus.OWNER_ONLY)
    if google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE not in credential.scopes_granted:
        return DrivePickerToken(DrivePickerTokenStatus.PICKER_RECONNECT_REQUIRED)

    async def refresh_for_picker() -> google_oauth_service.GoogleRefreshResult:
        credential_secrets = await google_oauth_service.load_credential_secrets(organization_id, credential_id)
        if credential_secrets.credential_version != credential.modified_at:
            raise _PickerCredentialChanged
        return await google_oauth_service.refresh_and_rotate(
            organization_id=organization_id,
            credential_id=credential_id,
            credential_secrets=credential_secrets,
            requested_scopes=(google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE,),
        )

    try:
        refreshed = await app.AGENT_FUNCTION.refresh_google_credential(
            organization_id,
            credential_id,
            refresh_for_picker,
            required_scopes=(google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE,),
        )
    except _PickerCredentialChanged:
        return DrivePickerToken(DrivePickerTokenStatus.RETRY_REQUIRED)
    except SQLAlchemyError:
        return DrivePickerToken(DrivePickerTokenStatus.DATABASE_UNAVAILABLE)
    except google_oauth_service.InvalidScopeError:
        return DrivePickerToken(DrivePickerTokenStatus.PICKER_RECONNECT_REQUIRED)
    except google_oauth_service.ExpiredRefreshTokenError as exc:
        try:
            await google_oauth_service.mark_credential_expired(
                organization_id,
                credential_id,
                expected_version=credential.modified_at,
                error=exc,
            )
        except SQLAlchemyError:
            return DrivePickerToken(DrivePickerTokenStatus.DATABASE_UNAVAILABLE)
        return DrivePickerToken(DrivePickerTokenStatus.RECONNECT_REQUIRED)
    except (
        google_oauth_service.ClientConfigMismatchError,
        google_oauth_service.MissingAccessTokenError,
        google_oauth_service.RotatedRefreshTokenPersistenceError,
    ):
        return DrivePickerToken(DrivePickerTokenStatus.RECONNECT_REQUIRED)
    except google_oauth_service.OrganizationClientConfigUnavailableError:
        return DrivePickerToken(DrivePickerTokenStatus.CONFIGURATION_UNAVAILABLE)
    except ValueError:
        return DrivePickerToken(DrivePickerTokenStatus.RECONNECT_REQUIRED)

    if not google_oauth_service.is_narrow_drive_grant(refreshed.granted_scopes):
        return DrivePickerToken(DrivePickerTokenStatus.TOKEN_TOO_BROAD)
    status, current_credential = await _owned_credential(organization_id, credential_id, current_user_id)
    if status is not None:
        return DrivePickerToken(status)
    if current_credential is None:
        return DrivePickerToken(DrivePickerTokenStatus.OWNER_ONLY)
    if current_credential.state == STATE_ERROR:
        return DrivePickerToken(DrivePickerTokenStatus.RECONNECT_REQUIRED)
    if current_credential.state != STATE_ACTIVE:
        return DrivePickerToken(DrivePickerTokenStatus.OWNER_ONLY)
    if current_credential.modified_at != refreshed.credential_version:
        return DrivePickerToken(DrivePickerTokenStatus.RETRY_REQUIRED)
    return DrivePickerToken(
        DrivePickerTokenStatus.READY,
        access_token=refreshed.access_token,
        expires_at=refreshed.expires_at,
    )


LOG = structlog.get_logger()


class GoogleTokenStatus(StrEnum):
    READY = "ready"
    NOT_FOUND = "not_found"
    RECONNECT_REQUIRED = "reconnect_required"
    MISSING_SCOPE = "missing_scope"
    MISSING_TOKEN = "missing_token"
    DATABASE_UNAVAILABLE = "database_unavailable"
    ENCRYPTION_NOT_CONFIGURED = "encryption_not_configured"
    CONFIGURATION_UNAVAILABLE = "configuration_unavailable"
    LOAD_FAILURE = "load_failure"
    OTHER_FAILURE = "other_failure"


@dataclass(frozen=True)
class GoogleTokenResult:
    status: GoogleTokenStatus
    access_token: str | None = field(default=None, repr=False)
    credentials: Credentials | None = field(default=None, repr=False)
    credential_id: str | None = None


class GoogleTokenCacheHook(Protocol):
    def __call__(
        self,
        organization_id: str,
        credential_id: str,
        mint: Callable[[], Awaitable[str]],
        *,
        lock_wait_seconds: int = google_oauth_service.GOOGLE_ACCESS_TOKEN_CACHE_LOCK_BLOCKING_TIMEOUT_SECONDS,
        rejected_token: str | None = None,
        authorization_context: GoogleCredentialAuthorizationContext | None = None,
        required_scopes: list[str] | tuple[str, ...] | None = None,
    ) -> Awaitable[str]: ...


class _GoogleTokenFailure(Exception):
    def __init__(self, result: GoogleTokenResult) -> None:
        self.result = result


def _log_google_token_failure(organization_id: str, credential_id: str) -> None:
    LOG.warning(
        "Failed to resolve Google credential",
        organization_id=organization_id,
        credential_id=credential_id,
        exc_info=True,  # noqa: LOG014
    )


async def _resolve_google_token(
    organization_id: str,
    credential_id: str,
    *,
    operation: Callable[
        [str, Callable[[], Awaitable[google_oauth_service.GoogleCredentialSecrets]]], Awaitable[GoogleTokenResult]
    ],
    required_scopes: list[str] | tuple[str, ...] | None = None,
    resolve_reference: Callable[[str, str], Awaitable[str]] | None = None,
    authorization_context: GoogleCredentialAuthorizationContext | None = None,
) -> GoogleTokenResult:
    # Reconnect and revoke invalidate cache keys by credential id, not connection name.
    resolve_reference = resolve_reference or app.AGENT_FUNCTION.resolve_google_credential_id
    credential_id = await resolve_reference(organization_id, credential_id)
    secrets: google_oauth_service.GoogleCredentialSecrets | None = None

    async def load() -> google_oauth_service.GoogleCredentialSecrets:
        nonlocal secrets
        try:
            secrets = await google_oauth_service.load_credential_secrets(
                organization_id=organization_id,
                credential_id=credential_id,
                **({"authorization_context": authorization_context} if authorization_context else {}),
            )
        except google_oauth_service.EncryptionNotConfiguredError:
            raise _GoogleTokenFailure(GoogleTokenResult(GoogleTokenStatus.ENCRYPTION_NOT_CONFIGURED))
        except ValueError:
            _log_google_token_failure(organization_id, credential_id)
            raise _GoogleTokenFailure(GoogleTokenResult(GoogleTokenStatus.NOT_FOUND))
        except SQLAlchemyError:
            _log_google_token_failure(organization_id, credential_id)
            raise _GoogleTokenFailure(GoogleTokenResult(GoogleTokenStatus.DATABASE_UNAVAILABLE))
        except Exception:  # noqa: BLE001
            _log_google_token_failure(organization_id, credential_id)
            raise _GoogleTokenFailure(GoogleTokenResult(GoogleTokenStatus.LOAD_FAILURE))
        if required_scopes and not google_oauth_service.has_required_scopes(secrets.scopes, required_scopes):
            raise _GoogleTokenFailure(GoogleTokenResult(GoogleTokenStatus.MISSING_SCOPE))
        return secrets

    try:
        result = await operation(credential_id, load)
    except _GoogleTokenFailure as exc:
        result = exc.result
    except google_oauth_service.ExpiredRefreshTokenError as exc:
        await google_oauth_service.mark_credential_expired(
            organization_id,
            credential_id,
            expected_version=secrets.credential_version if secrets is not None else None,
            error=exc,
            **({"authorization_context": authorization_context} if authorization_context else {}),
        )
        result = GoogleTokenResult(GoogleTokenStatus.RECONNECT_REQUIRED)
    except google_oauth_service.MissingAccessTokenError:
        _log_google_token_failure(organization_id, credential_id)
        result = GoogleTokenResult(GoogleTokenStatus.MISSING_TOKEN)
    except google_oauth_service.OrganizationClientConfigUnavailableError:
        _log_google_token_failure(organization_id, credential_id)
        result = GoogleTokenResult(GoogleTokenStatus.CONFIGURATION_UNAVAILABLE)
    except Exception:  # noqa: BLE001
        _log_google_token_failure(organization_id, credential_id)
        result = GoogleTokenResult(GoogleTokenStatus.OTHER_FAILURE)
    return dataclasses.replace(result, credential_id=credential_id)


async def resolve_google_access_token(
    organization_id: str,
    credential_id: str,
    *,
    cache_hook: GoogleTokenCacheHook | None = None,
    lock_wait_seconds: int = google_oauth_service.GOOGLE_ACCESS_TOKEN_CACHE_LOCK_BLOCKING_TIMEOUT_SECONDS,
    rejected_token: str | None = None,
    resolve_reference: Callable[[str, str], Awaitable[str]] | None = None,
    authorization_context: GoogleCredentialAuthorizationContext | None = None,
    required_scopes: list[str] | tuple[str, ...] | None = None,
) -> GoogleTokenResult:
    async def operation(
        resolved_id: str, load: Callable[[], Awaitable[google_oauth_service.GoogleCredentialSecrets]]
    ) -> GoogleTokenResult:
        async def mint() -> str:
            return await google_oauth_service.access_token_from_secrets(await load(), organization_id=organization_id)

        hook = cache_hook or app.AGENT_FUNCTION.get_or_mint_google_access_token
        token = await hook(
            organization_id,
            resolved_id,
            mint,
            lock_wait_seconds=lock_wait_seconds,
            rejected_token=rejected_token,
            authorization_context=authorization_context,
            required_scopes=required_scopes,
        )
        return GoogleTokenResult(GoogleTokenStatus.READY, access_token=token)

    return await _resolve_google_token(
        organization_id,
        credential_id,
        operation=operation,
        resolve_reference=resolve_reference,
        authorization_context=authorization_context,
        required_scopes=required_scopes,
    )


async def resolve_google_credentials(
    organization_id: str,
    credential_id: str,
    *,
    required_scopes: list[str] | tuple[str, ...] | None = None,
    resolve_reference: Callable[[str, str], Awaitable[str]] | None = None,
) -> GoogleTokenResult:
    async def operation(
        resolved_id: str, load: Callable[[], Awaitable[google_oauth_service.GoogleCredentialSecrets]]
    ) -> GoogleTokenResult:
        credentials = await google_oauth_service.credentials_from_secrets(await load(), organization_id=organization_id)
        return GoogleTokenResult(GoogleTokenStatus.READY, credentials=credentials)

    return await _resolve_google_token(
        organization_id,
        credential_id,
        operation=operation,
        required_scopes=required_scopes,
        resolve_reference=resolve_reference,
    )

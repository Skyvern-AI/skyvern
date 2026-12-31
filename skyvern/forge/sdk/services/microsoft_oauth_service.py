from __future__ import annotations

import base64
import datetime
import hashlib
import hmac
import json
import secrets
import unicodedata
from dataclasses import dataclass, field
from urllib.parse import urlencode, urlparse

import httpx
import structlog

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.db.id import generate_microsoft_oauth_credential_id
from skyvern.forge.sdk.db.repositories.microsoft_oauth import (  # noqa: F401
    STATE_ACTIVE,
    STATE_ERROR,
    STATE_PENDING_CONSENT,
    STATE_REVOKED,
    ActiveCredentialCiphertext,
    IncompatibleScopeProfileError,
    InvalidConsentNonceError,
    MicrosoftAccountOwnerRequired,
    PendingConsentContext,
    PowerBIReconnectAccessDenied,
    ReconnectIdentityUnavailableError,
    SharedAccountScopeDenied,
)
from skyvern.forge.sdk.encrypt import encryptor
from skyvern.forge.sdk.encrypt.base import DEFAULT_ENCRYPT_METHOD, EncryptMethod
from skyvern.forge.sdk.schemas.google_credential_authorization import GoogleCredentialAuthorizationContext
from skyvern.forge.sdk.schemas.microsoft_oauth import MicrosoftOAuthCredentialBase
from skyvern.forge.sdk.services import oauth_consent, oauth_redirect_uri
from skyvern.forge.sdk.workflow import secret_encryption
from skyvern.utils.email_validation import SAFE_EMAIL_ADDRESS_PATTERN

LOG = structlog.get_logger()

MICROSOFT_AUTHORIZE_ENDPOINT_TEMPLATE = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize"
MICROSOFT_TOKEN_ENDPOINT_TEMPLATE = "https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token"
_RECONNECT_ERRORS = ("invalid_grant", "interaction_required", "consent_required")

MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL = "outlook_mail"
OUTLOOK_MAIL_SCOPES = ("Mail.Read", "offline_access", "openid", "profile", "User.Read")
MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL_SEND = "outlook_mail_send"
MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL_ORGANIZE = "outlook_mail_organize"
MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL_SEND_ORGANIZE = "outlook_mail_send_organize"
MICROSOFT_OAUTH_SCOPE_PROFILE_POWERBI_DATASET_READ = "powerbi_dataset_read"
POWERBI_DATASET_READ_SCOPE = "https://analysis.windows.net/powerbi/api/Dataset.Read.All"
POWERBI_DATASET_READ_SCOPES = (POWERBI_DATASET_READ_SCOPE, "offline_access", "openid", "profile")
MICROSOFT_OAUTH_SCOPE_PROFILE_ONEDRIVE_FILES = "onedrive_files"
MICROSOFT_OAUTH_SCOPE_PROFILES: dict[str, tuple[str, ...]] = {
    MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL: OUTLOOK_MAIL_SCOPES,
    # Unlike gmail_send it keeps Mail.Read, because the callback refuses any Outlook connection without it.
    MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL_SEND: (*OUTLOOK_MAIL_SCOPES, "Mail.Send"),
    MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL_ORGANIZE: (*OUTLOOK_MAIL_SCOPES, "Mail.ReadWrite"),
    MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL_SEND_ORGANIZE: (*OUTLOOK_MAIL_SCOPES, "Mail.Send", "Mail.ReadWrite"),
    MICROSOFT_OAUTH_SCOPE_PROFILE_POWERBI_DATASET_READ: POWERBI_DATASET_READ_SCOPES,
    MICROSOFT_OAUTH_SCOPE_PROFILE_ONEDRIVE_FILES: (
        "Files.ReadWrite.All",
        "offline_access",
        "openid",
        "profile",
        "User.Read",
    ),
}
# The scope that tells one product's connections from another's. In order: the first profile whose scope a connection
# has names the connection, so a product's plain profile comes before its wider ones.
SCOPE_PROFILE_IDENTIFYING_SCOPES: dict[str, str] = {
    MICROSOFT_OAUTH_SCOPE_PROFILE_POWERBI_DATASET_READ: "Dataset.Read.All",
    MICROSOFT_OAUTH_SCOPE_PROFILE_ONEDRIVE_FILES: "Files.ReadWrite.All",
    MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL: "Mail.Read",
    MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL_SEND: "Mail.Read",
    MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL_ORGANIZE: "Mail.Read",
    MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL_SEND_ORGANIZE: "Mail.Read",
}

CONSENT_TTL_SECONDS = 600
_SAFE_EMAIL_ADDRESS = SAFE_EMAIL_ADDRESS_PATTERN
_REFRESH_TOKEN_FIELD_NAME = "microsoft_oauth_credentials.encrypted_refresh_token"


def microsoft_access_token_cache_key(organization_id: str, credential_id: str) -> str:
    return f"microsoft:access_token:{organization_id}:{credential_id}"


class EncryptionNotConfiguredError(RuntimeError):
    pass


class MissingAccessTokenError(RuntimeError):
    pass


class MicrosoftOAuthError(RuntimeError):
    def __init__(self, message: str, *, status_code: int | None = None, error_code: str | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


class InvalidRedirectURIError(ValueError):
    pass


class InvalidAppOriginError(ValueError):
    pass


class UnsupportedScopeProfileError(ValueError):
    pass


class MicrosoftOAuthAccessDenied(PermissionError):
    pass


class CredentialNotReauthorizableError(ValueError):
    pass


@dataclass(frozen=True)
class MicrosoftCredentialSecrets:
    refresh_token: str
    scopes: list[str] = field(default_factory=list)
    encrypted_refresh_token: str | None = None


class MicrosoftSendRunRefused(Exception):
    pass


@dataclass(frozen=True)
class MicrosoftAuthorizationStart:
    authorize_url: str
    state: str


def _authorize_endpoint() -> str:
    return MICROSOFT_AUTHORIZE_ENDPOINT_TEMPLATE.format(tenant=settings.MICROSOFT_OAUTH_TENANT)


def _token_endpoint() -> str:
    return MICROSOFT_TOKEN_ENDPOINT_TEMPLATE.format(tenant=settings.MICROSOFT_OAUTH_TENANT)


def _require_encryption() -> None:
    if not settings.ENABLE_ENCRYPTION:
        raise EncryptionNotConfiguredError(
            "Microsoft OAuth credentials require AES encryption. Set ENABLE_ENCRYPTION=true and "
            "configure ENCRYPTOR_AES_SECRET_KEY/SALT/IV on the deployment."
        )


def _require_gcm_encryption() -> None:
    if not secret_encryption.encryption_available():
        raise EncryptionNotConfiguredError("Microsoft OAuth token encryption is not configured")


async def _encrypt_refresh_token(refresh_token: str, organization_id: str) -> str:
    _require_gcm_encryption()
    encrypted_token = await secret_encryption.encrypt_secret_field_value(
        refresh_token,
        organization_id=organization_id,
        field_name=_REFRESH_TOKEN_FIELD_NAME,
        full_template_reference_only=True,
    )
    if (
        not isinstance(encrypted_token, str)
        or not secret_encryption.is_encrypted_secret(encrypted_token)
        or encrypted_token == refresh_token
    ):
        raise EncryptionNotConfiguredError("Microsoft OAuth token encryption is not configured")
    return encrypted_token


def _require_client_credentials() -> tuple[str, str]:
    client_id = settings.MICROSOFT_OAUTH_CLIENT_ID
    client_secret = settings.MICROSOFT_OAUTH_CLIENT_SECRET
    if not client_id or not client_secret:
        raise ValueError("Microsoft OAuth client credentials are not configured")
    return client_id, client_secret


def is_configured() -> bool:
    try:
        _require_client_credentials()
        _require_gcm_encryption()
    except (ValueError, EncryptionNotConfiguredError):
        return False
    return bool(oauth_redirect_uri.registered_redirect_uris(settings.MICROSOFT_OAUTH_REDIRECT_URIS or []))


def _coerce_scopes(scopes: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if scopes is None:
        return list(OUTLOOK_MAIL_SCOPES)
    if isinstance(scopes, str):
        parts = [p for p in scopes.replace(",", " ").split() if p]
    else:
        parts = [p for p in (str(s).strip() for s in scopes) if p]
    return parts or list(OUTLOOK_MAIL_SCOPES)


def scopes_for_profile(scope_profile: str | None) -> list[str]:
    if scope_profile is None:
        scope_profile = MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL
    if scope_profile not in MICROSOFT_OAUTH_SCOPE_PROFILES:
        raise UnsupportedScopeProfileError(f"Unsupported Microsoft OAuth scope profile: {scope_profile}")
    return list(MICROSOFT_OAUTH_SCOPE_PROFILES[scope_profile])


def _scope_segment(scope: str) -> str:
    return scope.rsplit("/", 1)[-1]


def has_required_scopes(
    granted_scopes: list[str] | tuple[str, ...] | None,
    required_scopes: list[str] | tuple[str, ...],
) -> bool:
    granted = {_scope_segment(scope) for scope in (granted_scopes or [])}
    if "Mail.ReadWrite" in granted:
        granted.add("Mail.Read")
    return all(_scope_segment(scope) in granted for scope in required_scopes)


def is_powerbi_connection(
    scopes_requested: list[str] | tuple[str, ...] | None,
    scopes_granted: list[str] | tuple[str, ...] | None,
) -> bool:
    return has_required_scopes(scopes_requested, ["Dataset.Read.All"]) or has_required_scopes(
        scopes_granted, ["Dataset.Read.All"]
    )


def has_powerbi_dataset_read_scope(scopes: list[str] | tuple[str, ...] | None) -> bool:
    return any(
        isinstance(scope, str) and scope in {"Dataset.Read.All", POWERBI_DATASET_READ_SCOPE} for scope in scopes or []
    )


def normalize_powerbi_scopes(scopes: list[str] | tuple[str, ...]) -> list[str]:
    return [POWERBI_DATASET_READ_SCOPE if scope == "Dataset.Read.All" else scope for scope in scopes]


def is_powerbi_scope_profile(
    scopes_requested: list[str] | tuple[str, ...] | None,
    scopes_granted: list[str] | tuple[str, ...] | None,
) -> bool:
    return _matches_scope_profile(MICROSOFT_OAUTH_SCOPE_PROFILE_POWERBI_DATASET_READ, scopes_requested, scopes_granted)


def _matches_scope_profile(
    scope_profile: str | None,
    scopes_requested: list[str] | tuple[str, ...] | None,
    scopes_granted: list[str] | tuple[str, ...] | None,
) -> bool:
    requested_powerbi = has_powerbi_dataset_read_scope(scopes_requested)
    granted_powerbi = has_powerbi_dataset_read_scope(scopes_granted)
    requested_mail = has_required_scopes(scopes_requested, ["Mail.Read"])
    granted_mail = has_required_scopes(scopes_granted, ["Mail.Read"])

    if scope_profile == MICROSOFT_OAUTH_SCOPE_PROFILE_POWERBI_DATASET_READ:
        allowed_requested = {*POWERBI_DATASET_READ_SCOPES, "Dataset.Read.All"}
        allowed_granted = {*allowed_requested, "email"}
        requested = set(scopes_requested or [])
        granted = set(scopes_granted or [])
        return (
            requested_powerbi
            and granted_powerbi
            and not requested_mail
            and not granted_mail
            and requested <= allowed_requested
            and granted <= allowed_granted
        )
    if scope_profile in (None, MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL):
        return not is_powerbi_connection(scopes_requested, scopes_granted)
    return False


def scope_profile_from_scopes(scopes: list[str] | tuple[str, ...] | None) -> str:
    return next(
        (
            profile
            for profile, identifying_scope in SCOPE_PROFILE_IDENTIFYING_SCOPES.items()
            if has_required_scopes(scopes, [identifying_scope])
        ),
        MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL,
    )


def base_scopes_by_identifying_scope() -> dict[str, list[str]]:
    """The scopes a plain reconnect asks for, by the scope that identifies the connection's product."""
    base: dict[str, list[str]] = {}
    for profile, identifying_scope in SCOPE_PROFILE_IDENTIFYING_SCOPES.items():
        base.setdefault(identifying_scope, scopes_for_profile(profile))
    return base


def email_from_id_token(id_token: str) -> str | None:
    claims = _claims_from_id_token(id_token)
    if claims is None:
        return None
    for claim in ("email", "preferred_username"):
        value = claims.get(claim)
        if isinstance(value, str):
            candidate = value.strip()
            if _SAFE_EMAIL_ADDRESS.fullmatch(candidate):
                return candidate
    return None


def _claims_from_id_token(id_token: str | None) -> dict[str, object] | None:
    if not isinstance(id_token, str):
        return None
    segments = id_token.split(".")
    if len(segments) != 3:
        return None
    try:
        payload_segment = segments[1]
        payload_bytes = base64.urlsafe_b64decode(f"{payload_segment}{'=' * (-len(payload_segment) % 4)}")
        # Signature verification is omitted because this token comes directly from Microsoft's token endpoint over TLS.
        payload = json.loads(payload_bytes.decode("utf-8"))
    except (IndexError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def identity_from_id_token(id_token: str | None) -> tuple[str | None, str | None]:
    claims = _claims_from_id_token(id_token)
    if claims is None:
        return None, None
    tenant_id, object_id = claims.get("tid"), claims.get("oid")
    return (
        tenant_id if isinstance(tenant_id, str) and tenant_id else None,
        object_id if isinstance(object_id, str) and object_id else None,
    )


def _validate_redirect_uri(redirect_uri: str) -> None:
    registered = settings.MICROSOFT_OAUTH_REDIRECT_URIS
    if not registered:
        if settings.MICROSOFT_OAUTH_CLIENT_ID:
            raise InvalidRedirectURIError(
                "MICROSOFT_OAUTH_REDIRECT_URIS must be configured when MICROSOFT_OAUTH_CLIENT_ID is set"
            )
        return
    rejection = oauth_redirect_uri.redirect_uri_rejection(redirect_uri, registered)
    if rejection:
        raise InvalidRedirectURIError(rejection)


def _validate_app_origin(app_origin: str) -> None:
    allowlist = settings.MICROSOFT_OAUTH_APP_ORIGINS
    if not allowlist:
        raise InvalidAppOriginError("MICROSOFT_OAUTH_APP_ORIGINS is not configured; app_origin is not accepted")

    if any(char in "\\@?#" or char.isspace() or unicodedata.category(char) == "Cc" for char in app_origin):
        raise InvalidAppOriginError("app_origin must be a plain origin")

    try:
        parsed = urlparse(app_origin)
        scheme = parsed.scheme
        netloc = parsed.netloc
        host = parsed.hostname or ""
        _ = parsed.port
    except Exception as exc:
        raise InvalidAppOriginError(f"Invalid app_origin URL: {exc}") from exc

    if not scheme or not netloc or not host or parsed.path or parsed.params or netloc.endswith(":"):
        raise InvalidAppOriginError(f"app_origin must be a plain origin: {app_origin!r}")

    canonical = f"{scheme}://{netloc}"

    for entry in allowlist:
        stripped = entry.strip()
        if not stripped:
            continue
        if stripped.startswith("*."):
            if scheme != "https":
                continue
            suffix = stripped[1:].lower()
            if host.endswith(suffix) and host != suffix.lstrip("."):
                return
        elif canonical == stripped:
            return

    raise InvalidAppOriginError(f"app_origin not allowed: {app_origin!r}")


def _code_challenge_for_verifier(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def build_authorize_url(
    redirect_uri: str,
    state: str,
    scopes: str | list[str] | tuple[str, ...] | None = None,
    code_verifier: str | None = None,
    nonce: str | None = None,
) -> tuple[str, str]:
    client_id, _client_secret = _require_client_credentials()
    _validate_redirect_uri(redirect_uri)

    scope_list = _coerce_scopes(scopes)
    if code_verifier is None:
        code_verifier = secrets.token_urlsafe(64)

    params = {
        "client_id": client_id,
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "response_mode": "query",
        "scope": " ".join(scope_list),
        "state": state,
        "code_challenge": _code_challenge_for_verifier(code_verifier),
        "code_challenge_method": "S256",
        "prompt": "select_account",
    }
    if nonce is not None:
        params["nonce"] = nonce
    return f"{_authorize_endpoint()}?{urlencode(params)}", code_verifier


async def start_authorization(
    organization_id: str,
    redirect_uri: str,
    credential_name: str = "Default",
    scopes_requested: str | list[str] | tuple[str, ...] | None = None,
    scope_profile: str | None = None,
    app_origin: str | None = None,
    credential_id: str | None = None,
    initiator_id: str | None = None,
    oidc_nonce: str | None = None,
) -> MicrosoftAuthorizationStart:
    _require_encryption()
    _validate_redirect_uri(redirect_uri)
    if app_origin is not None:
        _validate_app_origin(app_origin)

    state = oauth_consent.generate_consent_state()
    nonce = oauth_consent.consent_nonce(state, initiator_id)
    code_verifier = secrets.token_urlsafe(64)
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    consent_expires_at = now + datetime.timedelta(seconds=CONSENT_TTL_SECONDS)
    access = await app.AGENT_FUNCTION.microsoft_credential_access(organization_id, "manage")
    if credential_id is not None:
        requested_scopes = scopes_for_profile(scope_profile) if scope_profile is not None else None
        reauthorized = await app.DATABASE.microsoft_oauth.begin_reauthorization(
            credential_id=credential_id,
            organization_id=organization_id,
            consent_nonce=nonce,
            consent_redirect_uri=redirect_uri,
            consent_expires_at=consent_expires_at,
            consent_code_verifier=code_verifier,
            now=now,
            base_scopes=base_scopes_by_identifying_scope(),
            requested_scopes=requested_scopes,
            consent_app_origin=app_origin,
            requesting_user_id=initiator_id,
            access=access,
            can_share=access is None or await app.AGENT_FUNCTION.can_share_microsoft_credentials(organization_id),
        )
        if reauthorized is None:
            raise CredentialNotReauthorizableError(
                "Microsoft OAuth credential not found or not in a reconnectable state"
            )
        requested_scopes = reauthorized.scopes_requested
    else:
        credential_id = generate_microsoft_oauth_credential_id()
        requested_scopes = (
            scopes_for_profile(scope_profile) if scopes_requested is None else _coerce_scopes(scopes_requested)
        )
        await app.DATABASE.microsoft_oauth.insert_pending_credential(
            credential_id=credential_id,
            organization_id=organization_id,
            credential_name=credential_name,
            scopes_requested=requested_scopes,
            consent_nonce=nonce,
            consent_redirect_uri=redirect_uri,
            consent_expires_at=consent_expires_at,
            consent_app_origin=app_origin,
            consent_code_verifier=code_verifier,
            access=access,
        )

    authorize_url, _ = build_authorize_url(
        redirect_uri=redirect_uri,
        state=state,
        scopes=requested_scopes,
        code_verifier=code_verifier,
        nonce=oidc_nonce,
    )

    return MicrosoftAuthorizationStart(authorize_url=authorize_url, state=state)


async def promote_pending_credential(
    organization_id: str,
    state: str,
    initiator_id: str | None,
    refresh_token: str,
    scopes_granted: str | list[str] | tuple[str, ...] | None,
    tenant_id: str | None = None,
    object_id: str | None = None,
    *,
    share: bool = False,
) -> MicrosoftOAuthCredentialBase:
    _require_encryption()
    encrypted_token = await _encrypt_refresh_token(refresh_token, organization_id)
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    credential = await app.DATABASE.microsoft_oauth.promote_pending_to_active(
        organization_id=organization_id,
        nonce=oauth_consent.consent_nonce(state, initiator_id),
        encrypted_refresh_token=encrypted_token,
        encrypted_method=DEFAULT_ENCRYPT_METHOD,
        scopes_granted=_coerce_scopes(scopes_granted),
        initiating_user_id=initiator_id,
        tenant_id=tenant_id,
        object_id=object_id,
        now=now,
        share=share,
    )
    try:
        await app.CACHE.set(
            microsoft_access_token_cache_key(organization_id, credential.id),
            "",
            ex=datetime.timedelta(seconds=30),
        )
    except Exception:
        LOG.warning(
            "Failed to invalidate Microsoft access-token cache after promotion",
            credential_id=credential.id,
            exc_info=True,
        )
    return credential


async def load_pending_consent_context(
    organization_id: str,
    state: str,
    initiator_id: str | None,
) -> PendingConsentContext | None:
    return await app.DATABASE.microsoft_oauth.load_pending_by_nonce(
        organization_id=organization_id,
        nonce=oauth_consent.consent_nonce(state, initiator_id),
    )


async def _post_token_form(data: dict[str, str]) -> dict:
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            response = await client.post(
                _token_endpoint(),
                data=data,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
            )
    except httpx.HTTPError as exc:
        raise MicrosoftOAuthError(f"Microsoft token endpoint failed: {exc}") from exc

    if response.status_code >= 400:
        error = None
        try:
            payload = response.json()
            error = payload.get("error")
        except ValueError:
            payload = {}
        if response.status_code in (400, 401) and error in _RECONNECT_ERRORS:
            raise MicrosoftOAuthError(
                "Microsoft authorization expired or was revoked. Reconnect the Microsoft account.",
                status_code=response.status_code,
                error_code=error,
            )
        detail = payload.get("error_description") or response.text[:200]
        raise MicrosoftOAuthError(
            f"Microsoft token endpoint returned HTTP {response.status_code}: {detail}",
            status_code=response.status_code,
            error_code=error,
        )

    try:
        return response.json()
    except ValueError as exc:
        raise MicrosoftOAuthError("Microsoft token endpoint returned invalid JSON") from exc


async def exchange_code_for_tokens(
    code: str,
    redirect_uri: str,
    code_verifier: str | None,
    scopes: str | list[str] | tuple[str, ...] | None = None,
) -> dict:
    client_id, client_secret = _require_client_credentials()
    if not code_verifier:
        raise MicrosoftOAuthError("OAuth consent row is missing the PKCE verifier")

    token_data = await _post_token_form(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": code_verifier,
            "scope": " ".join(_coerce_scopes(scopes)),
        }
    )
    if not token_data.get("refresh_token"):
        raise MicrosoftOAuthError("Microsoft token response did not include refresh_token")
    if not token_data.get("access_token"):
        raise MissingAccessTokenError("Microsoft token response did not include access_token")
    return token_data


async def refresh_access_token(refresh_token: str, scopes: str | list[str] | tuple[str, ...] | None = None) -> dict:
    client_id, client_secret = _require_client_credentials()
    refresh_scopes = _coerce_scopes(scopes)
    if not has_required_scopes(refresh_scopes, ["offline_access"]):
        refresh_scopes.append("offline_access")
    token_data = await _post_token_form(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "scope": " ".join(refresh_scopes),
        }
    )
    if not token_data.get("access_token"):
        raise MissingAccessTokenError("Microsoft token response did not include access_token")
    return token_data


async def _decrypt_refresh_token(payload: ActiveCredentialCiphertext, organization_id: str) -> str:
    if secret_encryption.is_encrypted_secret(payload.encrypted_refresh_token):
        if not secret_encryption.encryption_available():
            raise EncryptionNotConfiguredError("Microsoft OAuth token encryption is not configured")
        return await secret_encryption.decrypt_secret_field_value(
            payload.encrypted_refresh_token,
            organization_id=organization_id,
            field_name="microsoft_oauth_credentials.encrypted_refresh_token",
        )
    if payload.encrypted_method is None:
        raise ValueError("Microsoft OAuth credential is missing its encryption method")
    return await encryptor.decrypt(payload.encrypted_refresh_token, EncryptMethod(payload.encrypted_method))


async def _ciphertext_if_token_unchanged(organization_id: str, credential_id: str, refresh_token: str) -> str | None:
    payload = await app.DATABASE.microsoft_oauth.load_active_ciphertext(
        organization_id=organization_id,
        credential_id=credential_id,
    )
    if payload is None:
        return None
    stored_refresh_token = await _decrypt_refresh_token(payload, organization_id)
    if not hmac.compare_digest(stored_refresh_token, refresh_token):
        return None
    return payload.encrypted_refresh_token


async def load_credential_secrets(
    organization_id: str,
    credential_id: str,
    *,
    scope_profile: str | None = None,
    authenticated_user_id: str | None = None,
) -> MicrosoftCredentialSecrets:
    payload = await app.DATABASE.microsoft_oauth.load_active_ciphertext(
        organization_id=organization_id,
        credential_id=credential_id,
    )
    if payload is None:
        raise ValueError(f"No active Microsoft OAuth credential found: {credential_id}")
    if not _matches_scope_profile(scope_profile, payload.scopes_requested, payload.scopes_granted):
        raise MicrosoftOAuthAccessDenied("Microsoft OAuth credential does not match the requested profile")
    if scope_profile == MICROSOFT_OAUTH_SCOPE_PROFILE_POWERBI_DATASET_READ and (
        not authenticated_user_id
        or payload.initiating_user_id != authenticated_user_id
        or payload.connection_id != credential_id
    ):
        raise MicrosoftOAuthAccessDenied("Power BI connection is not owned by the authenticated user")
    if (
        scope_profile == MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL
        and authenticated_user_id is not None
        and payload.initiating_user_id != authenticated_user_id
    ):
        raise MicrosoftOAuthAccessDenied("Outlook connection is not owned by the run owner")
    granted_scopes = (
        normalize_powerbi_scopes(payload.scopes_granted)
        if scope_profile == MICROSOFT_OAUTH_SCOPE_PROFILE_POWERBI_DATASET_READ
        else payload.scopes_granted
    )
    refresh_token = await _decrypt_refresh_token(payload, organization_id)
    return MicrosoftCredentialSecrets(
        refresh_token=refresh_token,
        scopes=granted_scopes,
        encrypted_refresh_token=payload.encrypted_refresh_token,
    )


async def validate_credential_access(
    organization_id: str,
    credential_id: str,
    *,
    scope_profile: str | None = None,
    authenticated_user_id: str | None = None,
) -> list[str]:
    """Check an active credential's persisted profile/owner before a cached token can be returned."""
    metadata = await app.DATABASE.microsoft_oauth.load_active_access_metadata(
        organization_id=organization_id,
        credential_id=credential_id,
    )
    if metadata is None:
        raise MicrosoftOAuthAccessDenied("Microsoft OAuth credential is not active")
    if not _matches_scope_profile(scope_profile, metadata.scopes_requested, metadata.scopes_granted):
        raise MicrosoftOAuthAccessDenied("Microsoft OAuth credential does not match the requested profile")
    if scope_profile == MICROSOFT_OAUTH_SCOPE_PROFILE_POWERBI_DATASET_READ and (
        not authenticated_user_id
        or metadata.initiating_user_id != authenticated_user_id
        or metadata.connection_id != credential_id
    ):
        raise MicrosoftOAuthAccessDenied("Power BI connection is not owned by the authenticated user")
    if (
        scope_profile == MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL
        and authenticated_user_id is not None
        and metadata.initiating_user_id != authenticated_user_id
    ):
        raise MicrosoftOAuthAccessDenied("Outlook connection is not owned by the run owner")
    return metadata.scopes_granted


async def access_token_from_secrets(credential_secrets: MicrosoftCredentialSecrets) -> str:
    if not credential_secrets.refresh_token:
        raise ValueError("OAuth credential is missing refresh_token")
    token_data = await refresh_access_token(credential_secrets.refresh_token)
    access_token = token_data.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise MissingAccessTokenError("Microsoft token response did not include access_token")
    return access_token


async def refresh_and_rotate(
    *,
    organization_id: str,
    credential_id: str,
    credential_secrets: MicrosoftCredentialSecrets,
    connection_id: str | None = None,
    initiating_user_id: str | None = None,
    custody_mode: str | None = None,
) -> str:
    if not credential_secrets.refresh_token:
        raise ValueError("OAuth credential is missing refresh_token")
    if not credential_secrets.encrypted_refresh_token:
        raise ValueError("Microsoft OAuth credential is missing its stored refresh token")
    _require_gcm_encryption()
    try:
        token_data = await refresh_access_token(credential_secrets.refresh_token, credential_secrets.scopes)
    except MicrosoftOAuthError as exc:
        if exc.error_code in _RECONNECT_ERRORS:
            await _mark_credential_expired(organization_id, credential_id, credential_secrets.encrypted_refresh_token)
        raise
    access_token = token_data.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise MissingAccessTokenError("Microsoft token response did not include access_token")

    new_refresh_token = token_data.get("refresh_token")
    refresh_token_to_store = (
        new_refresh_token
        if isinstance(new_refresh_token, str) and new_refresh_token
        else credential_secrets.refresh_token
    )
    tenant_id, object_id = identity_from_id_token(token_data.get("id_token"))
    try:
        encrypted_refresh_token = await _encrypt_refresh_token(refresh_token_to_store, organization_id)
        now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)

        async def replace_refresh_token(expected_encrypted_refresh_token: str) -> bool:
            return await app.DATABASE.microsoft_oauth.update_active_refresh_token(
                organization_id=organization_id,
                credential_id=credential_id,
                encrypted_refresh_token=encrypted_refresh_token,
                encrypted_method=DEFAULT_ENCRYPT_METHOD,
                expected_encrypted_refresh_token=expected_encrypted_refresh_token,
                tenant_id=tenant_id,
                object_id=object_id,
                initiating_user_id=initiating_user_id,
                connection_id=connection_id,
                custody_mode=custody_mode,
                now=now,
            )

        updated = await replace_refresh_token(credential_secrets.encrypted_refresh_token)
        if not updated:
            # A re-encryption (e.g. the AES-GCM backfill) changes the ciphertext but not the token; retry once
            # against the new ciphertext so a newly issued refresh token is not dropped.
            current_ciphertext = await _ciphertext_if_token_unchanged(
                organization_id, credential_id, credential_secrets.refresh_token
            )
            updated = current_ciphertext is not None and await replace_refresh_token(current_ciphertext)
        if not updated and any((tenant_id, object_id, initiating_user_id, connection_id, custody_mode)):
            await app.DATABASE.microsoft_oauth.update_active_refresh_token(
                organization_id=organization_id,
                credential_id=credential_id,
                tenant_id=tenant_id,
                object_id=object_id,
                initiating_user_id=initiating_user_id,
                connection_id=connection_id,
                custody_mode=custody_mode,
                now=now,
                touch_modified_at=False,
            )
    except Exception as exc:
        LOG.exception(
            "Failed to persist Microsoft credential refresh",
            organization_id=organization_id,
            credential_id=credential_id,
        )
        raise MicrosoftOAuthError(
            "Failed to persist Microsoft credential refresh; reconnect the Microsoft account"
        ) from exc
    return access_token


async def _mark_credential_expired(
    organization_id: str, credential_id: str, expected_encrypted_refresh_token: str
) -> None:
    """Best-effort: the caller still raises the refresh failure if this cannot persist."""
    try:
        flipped = await app.DATABASE.microsoft_oauth.mark_needs_reconnect(
            organization_id=organization_id,
            credential_id=credential_id,
            expected_encrypted_refresh_token=expected_encrypted_refresh_token,
            now=datetime.datetime.now(datetime.UTC).replace(tzinfo=None),
        )
    except Exception:
        LOG.warning(
            "Failed to mark Microsoft OAuth credential as needing reconnect",
            credential_id=credential_id,
            exc_info=True,
        )
        return
    if flipped:
        LOG.info(
            "Marked Microsoft OAuth credential as needing reconnect",
            credential_id=credential_id,
            organization_id=organization_id,
        )


async def get_visible_credentials_for_org(
    organization_id: str,
    user_id: str | None = None,
) -> list[MicrosoftOAuthCredentialBase]:
    """Active and needs-reconnect credentials, for listing in the UI."""
    return await app.DATABASE.microsoft_oauth.list_visible_for_org(
        organization_id=organization_id,
        user_id=user_id,
        access=await app.AGENT_FUNCTION.microsoft_credential_access(organization_id, "list"),
    )


async def get_credentials_for_org(
    organization_id: str,
    user_id: str | None = None,
    *,
    authorization_context: GoogleCredentialAuthorizationContext | None = None,
) -> list[MicrosoftOAuthCredentialBase]:
    return await app.DATABASE.microsoft_oauth.list_active_for_org(
        organization_id=organization_id,
        user_id=user_id,
        access=await app.AGENT_FUNCTION.microsoft_credential_access(
            organization_id, "list", authorization_context=authorization_context
        ),
    )


async def describe_credential_failure(
    organization_id: str,
    credential_id: str,
    *,
    visible_reason: str = "Reconnect the Outlook account: no valid access token",
) -> str:
    """Explain why ``credential_id`` produced no access token, in terms the workflow author can act on."""
    credential_id = credential_id.strip()
    try:
        access = await app.AGENT_FUNCTION.microsoft_credential_access(organization_id, "use")
        hidden = access is not None and await app.DATABASE.microsoft_oauth.is_hidden(
            organization_id, credential_id, access=access
        )
    except Exception:
        LOG.warning("Failed to look up a Microsoft connection while describing a credential failure", exc_info=True)
        return visible_reason
    return personal_account_refusal(credential_id) if hidden else visible_reason


def personal_account_refusal(credential_id: str) -> str:
    return (
        f"credential_id '{credential_id}' can't be used by this run: this Microsoft account is personal, so only runs "
        "started by the person who connected it, on a version of the workflow they saved, can use it. If you "
        "connected it, open and save the workflow, then run it again. Runs started with an API key, or by a "
        "schedule made with one, need an account shared with the organization: the person who connected "
        "it chooses Share with organization on the Integrations page."
    )


async def update_email_address(
    *,
    organization_id: str,
    credential_id: str,
    email_address: str,
    only_if_null: bool,
) -> bool:
    return await app.DATABASE.microsoft_oauth.update_email_address(
        organization_id=organization_id,
        credential_id=credential_id,
        email_address=email_address,
        only_if_null=only_if_null,
    )


async def rename_credential(
    organization_id: str,
    credential_id: str,
    credential_name: str,
    requesting_user_id: str | None = None,
) -> MicrosoftOAuthCredentialBase | None:
    if not await app.DATABASE.microsoft_oauth.can_manage_credential(
        organization_id=organization_id,
        credential_id=credential_id,
        user_id=requesting_user_id,
        access=await app.AGENT_FUNCTION.microsoft_credential_access(organization_id, "manage"),
    ):
        return None
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    return await app.DATABASE.microsoft_oauth.rename_active(
        organization_id=organization_id,
        credential_id=credential_id,
        credential_name=credential_name,
        now=now,
    )


async def forget_access_token(organization_id: str, credential_id: str) -> None:
    try:
        cache_key = microsoft_access_token_cache_key(organization_id, credential_id)
        await app.CACHE.set(cache_key, "", ex=datetime.timedelta(seconds=30))
    except Exception:
        LOG.warning(
            "Failed to invalidate Microsoft access-token cache on revoke",
            credential_id=credential_id,
            exc_info=True,
        )


async def revoke_credential(
    organization_id: str,
    credential_id: str,
    requesting_user_id: str | None = None,
) -> bool:
    if not await app.DATABASE.microsoft_oauth.can_manage_credential(
        organization_id=organization_id,
        credential_id=credential_id,
        user_id=requesting_user_id,
        access=await app.AGENT_FUNCTION.microsoft_credential_access(organization_id, "manage"),
    ):
        return False
    payload = await app.DATABASE.microsoft_oauth.load_ciphertext_for_revoke(
        organization_id=organization_id,
        credential_id=credential_id,
    )
    if not payload.exists:
        return False

    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    revoked_id = await app.DATABASE.microsoft_oauth.mark_revoked_and_scrub(
        organization_id=organization_id,
        credential_id=credential_id,
        now=now,
    )

    if revoked_id is not None:
        await forget_access_token(organization_id, credential_id)
        LOG.info(
            "Revoked Microsoft OAuth credential",
            credential_id=credential_id,
            organization_id=organization_id,
        )
        return True
    return False

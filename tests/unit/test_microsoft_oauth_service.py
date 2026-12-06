import asyncio
import base64
import datetime
import json
from collections.abc import Awaitable, Callable, Mapping
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from skyvern.forge.sdk.db.base_alchemy_db import BaseAlchemyDB
from skyvern.forge.sdk.db.models import MicrosoftOAuthCredentialModel
from skyvern.forge.sdk.db.repositories.microsoft_oauth import (
    STATE_ACTIVE,
    STATE_ERROR,
    ActiveCredentialCiphertext,
    MicrosoftOAuthRepository,
    PendingConsentContext,
)
from skyvern.forge.sdk.encrypt import Encryptor
from skyvern.forge.sdk.encrypt.aes import AES
from skyvern.forge.sdk.encrypt.aes_gcm import AESGCMEncryptor
from skyvern.forge.sdk.routes import microsoft_oauth as microsoft_oauth_routes
from skyvern.forge.sdk.schemas.microsoft_oauth import (
    CreateMicrosoftOAuthAuthorizeRequest,
    CreateMicrosoftOAuthCallbackRequest,
    MicrosoftOAuthCredentialBase,
)
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.services import microsoft_oauth_service
from skyvern.settings_manager import SettingsManager
from tests.unit.conftest import SqliteEngineFactory

# "rt-legacy" as the retired CBC writer stored it under legacy-test-key / legacy-salt / legacy-iv.
LEGACY_CBC_REFRESH_TOKEN = "vAV6Q7iRBxtfQM2THvF6pQ=="


def _install_microsoft_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]],
) -> None:
    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def fake_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(microsoft_oauth_service.httpx, "AsyncClient", fake_async_client)


def _unsigned_id_token(payload: Mapping[str, object]) -> str:
    encoded = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{encoded}.signature"


def test_build_authorize_url_includes_required_params(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_SECRET", "secret", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_TENANT", "common", raising=False)
    monkeypatch.setattr(
        microsoft_oauth_service.settings,
        "MICROSOFT_OAUTH_REDIRECT_URIS",
        ["https://app/settings/microsoft/callback", "https://app/cb"],
        raising=False,
    )

    url, code_verifier = microsoft_oauth_service.build_authorize_url(
        redirect_uri="https://app/settings/microsoft/callback",
        state="abc123",
    )

    parsed = urlparse(url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == (
        "https://login.microsoftonline.com/common/oauth2/v2.0/authorize"
    )
    params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    assert params["client_id"] == "cid"
    assert params["response_type"] == "code"
    assert params["redirect_uri"] == "https://app/settings/microsoft/callback"
    assert params["response_mode"] == "query"
    assert params["scope"] == " ".join(microsoft_oauth_service.OUTLOOK_MAIL_SCOPES)
    assert "offline_access" in params["scope"].split()
    assert params["state"] == "abc123"
    assert params["code_challenge_method"] == "S256"
    assert params["prompt"] == "select_account"
    assert params["code_challenge"]
    assert code_verifier and len(code_verifier) >= 43


def test_pkce_challenge_derivation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_SECRET", "secret", raising=False)
    monkeypatch.setattr(
        microsoft_oauth_service.settings,
        "MICROSOFT_OAUTH_REDIRECT_URIS",
        ["https://app/settings/microsoft/callback", "https://app/cb"],
        raising=False,
    )

    verifier = "fixed-verifier"
    url, returned_verifier = microsoft_oauth_service.build_authorize_url(
        redirect_uri="https://app/cb",
        state="state",
        code_verifier=verifier,
    )

    params = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    assert returned_verifier == verifier
    assert params["code_challenge"] == microsoft_oauth_service._code_challenge_for_verifier(verifier)
    assert params["code_challenge"] == "7MosA1dS6hiqNcSny0SqUWJbJo82pR0lNczg5YZ-GLI"


def test_scopes_for_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        microsoft_oauth_service.SettingsManager.get_settings(), "WORKFLOW_INTEGRATION_UPDATES_ENABLED", False
    )
    assert microsoft_oauth_service.scopes_for_profile(None) == list(microsoft_oauth_service.OUTLOOK_MAIL_SCOPES)
    assert microsoft_oauth_service.scopes_for_profile("outlook_mail") == list(
        microsoft_oauth_service.OUTLOOK_MAIL_SCOPES
    )
    assert microsoft_oauth_service.scopes_for_profile("powerbi_dataset_read") == list(
        microsoft_oauth_service.POWERBI_DATASET_READ_SCOPES
    )
    assert (
        microsoft_oauth_service.scope_profile_from_scopes([microsoft_oauth_service.POWERBI_DATASET_READ_SCOPE])
        == microsoft_oauth_service.MICROSOFT_OAUTH_SCOPE_PROFILE_POWERBI_DATASET_READ
    )
    with pytest.raises(microsoft_oauth_service.UnsupportedScopeProfileError):
        microsoft_oauth_service.scopes_for_profile("calendar")
    monkeypatch.setattr(
        microsoft_oauth_service.SettingsManager.get_settings(), "WORKFLOW_INTEGRATION_UPDATES_ENABLED", True
    )
    assert "Mail.Send" in microsoft_oauth_service.scopes_for_profile("outlook_mail")
    assert "Mail.Send" not in microsoft_oauth_service.scopes_for_profile("powerbi_dataset_read")


def test_has_required_scopes_matches_trailing_segments() -> None:
    granted = ["https://graph.microsoft.com/Mail.Read", "https://graph.microsoft.com/User.Read"]
    assert microsoft_oauth_service.has_required_scopes(granted, ["Mail.Read"])
    assert microsoft_oauth_service.has_required_scopes(granted, ["https://graph.microsoft.com/Mail.Read"])
    assert microsoft_oauth_service.has_required_scopes(["Mail.Read"], ["https://graph.microsoft.com/Mail.Read"])
    assert not microsoft_oauth_service.has_required_scopes(["Mail.Read"], ["Mail.Send"])


def test_powerbi_profile_allows_only_known_oidc_email_as_an_extra_grant() -> None:
    requested = list(microsoft_oauth_service.POWERBI_DATASET_READ_SCOPES)
    granted = [
        microsoft_oauth_service.POWERBI_DATASET_READ_SCOPE,
        "offline_access",
        "openid",
        "profile",
        "email",
    ]

    assert microsoft_oauth_service.is_powerbi_scope_profile(requested, granted)
    for unapproved_scope in (
        "Mail.Read",
        "https://graph.microsoft.com/Dataset.Read.All",
        "https://example.test/api/Dataset.Read.All",
    ):
        assert not microsoft_oauth_service.is_powerbi_scope_profile(
            requested,
            [*granted, unapproved_scope],
        )
    assert not microsoft_oauth_service.is_powerbi_scope_profile([*requested, "email"], granted)


@pytest.mark.asyncio
async def test_powerbi_credential_secrets_require_the_same_owner_and_exact_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from skyvern.forge import app

    payload = ActiveCredentialCiphertext(
        encrypted_refresh_token="encrypted",
        encrypted_method="aes",
        scopes_granted=["Dataset.Read.All", "email"],
        scopes_requested=list(microsoft_oauth_service.POWERBI_DATASET_READ_SCOPES),
        initiating_user_id="user-owner",
        connection_id="cred-1",
    )
    repository = SimpleNamespace(load_active_ciphertext=AsyncMock(return_value=payload))
    monkeypatch.setattr(app, "DATABASE", SimpleNamespace(microsoft_oauth=repository))
    monkeypatch.setattr(microsoft_oauth_service.secret_encryption, "is_encrypted_secret", lambda _: True)
    monkeypatch.setattr(microsoft_oauth_service.secret_encryption, "encryption_available", lambda: True)
    decrypt = AsyncMock(return_value="refresh-token")
    monkeypatch.setattr(microsoft_oauth_service.secret_encryption, "decrypt_secret_field_value", decrypt)

    with pytest.raises(microsoft_oauth_service.MicrosoftOAuthAccessDenied):
        await microsoft_oauth_service.load_credential_secrets(
            "org-1",
            "cred-1",
            scope_profile="powerbi_dataset_read",
            authenticated_user_id="user-other",
        )
    decrypt.assert_not_awaited()

    secrets = await microsoft_oauth_service.load_credential_secrets(
        "org-1",
        "cred-1",
        scope_profile="powerbi_dataset_read",
        authenticated_user_id="user-owner",
    )
    assert secrets.refresh_token == "refresh-token"
    assert secrets.scopes == [microsoft_oauth_service.POWERBI_DATASET_READ_SCOPE, "email"]

    with pytest.raises(microsoft_oauth_service.MicrosoftOAuthAccessDenied):
        await microsoft_oauth_service.load_credential_secrets("org-1", "cred-1")


@pytest.mark.asyncio
async def test_powerbi_credential_rejects_same_scope_name_from_another_resource(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from skyvern.forge import app

    payload = ActiveCredentialCiphertext(
        encrypted_refresh_token="encrypted",
        encrypted_method="aes",
        scopes_granted=["https://graph.microsoft.com/Dataset.Read.All"],
        scopes_requested=["https://graph.microsoft.com/Dataset.Read.All"],
        initiating_user_id="user-owner",
        connection_id="cred-1",
    )
    repository = SimpleNamespace(load_active_ciphertext=AsyncMock(return_value=payload))
    monkeypatch.setattr(app, "DATABASE", SimpleNamespace(microsoft_oauth=repository))
    decrypt = AsyncMock(return_value="refresh-token")
    monkeypatch.setattr(microsoft_oauth_service.secret_encryption, "is_encrypted_secret", lambda _: True)
    monkeypatch.setattr(microsoft_oauth_service.secret_encryption, "encryption_available", lambda: True)
    monkeypatch.setattr(microsoft_oauth_service.secret_encryption, "decrypt_secret_field_value", decrypt)

    with pytest.raises(microsoft_oauth_service.MicrosoftOAuthAccessDenied):
        await microsoft_oauth_service.load_credential_secrets(
            "org-1",
            "cred-1",
            scope_profile="powerbi_dataset_read",
            authenticated_user_id="user-owner",
        )
    with pytest.raises(microsoft_oauth_service.MicrosoftOAuthAccessDenied):
        await microsoft_oauth_service.load_credential_secrets("org-1", "cred-1")
    decrypt.assert_not_awaited()


def test_email_from_id_token_prefers_email_claim() -> None:
    token = _unsigned_id_token(
        {
            "email": "mailbox@example.test",
            "preferred_username": "upn@example.test",
        }
    )

    assert microsoft_oauth_service.email_from_id_token(token) == "mailbox@example.test"
    tenant_id = "11111111-1111-4111-8111-111111111111"
    object_id = "22222222-2222-4222-8222-222222222222"
    claims: dict[str, object] = {
        "tid": tenant_id,
        "oid": object_id,
        "aud": "client",
        "iss": f"https://login.microsoftonline.com/{tenant_id}/v2.0",
        "exp": 4102444800,
        "nonce": "nonce",
    }
    validate = microsoft_oauth_service.validate_token_endpoint_identity
    assert validate(_unsigned_id_token(claims), "client", nonce="nonce") == (tenant_id, object_id)
    assert validate(_unsigned_id_token(claims), "client", nonce="wrong") is None
    for invalid in ({"aud": "wrong"}, {"iss": "https://invalid.example"}, {"exp": 0}, {"oid": "invalid"}):
        assert validate(_unsigned_id_token(claims | invalid), "client") is None


@pytest.mark.asyncio
async def test_powerbi_authorization_requires_a_real_authenticated_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        microsoft_oauth_routes.app.AGENT_FUNCTION,
        "powerbi_native_connections_available",
        AsyncMock(return_value=True),
    )
    start = AsyncMock()
    monkeypatch.setattr(microsoft_oauth_routes.microsoft_oauth_service, "start_authorization", start)

    with pytest.raises(HTTPException) as exc_info:
        await microsoft_oauth_routes.microsoft_oauth_authorize(
            CreateMicrosoftOAuthAuthorizeRequest(
                redirect_uri="https://app/cb",
                scope_profile="powerbi_dataset_read",
            ),
            SimpleNamespace(organization_id="org_1"),
            None,
        )

    assert exc_info.value.status_code == 403
    start.assert_not_awaited()


@pytest.mark.asyncio
async def test_powerbi_authorization_is_disabled_until_catalog_entry_is_live(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        microsoft_oauth_routes.app.AGENT_FUNCTION,
        "powerbi_native_connections_available",
        AsyncMock(return_value=False),
    )
    start = AsyncMock()

    with pytest.raises(HTTPException, match="Power BI connections are not currently available") as exc_info:
        await microsoft_oauth_routes.microsoft_oauth_authorize(
            CreateMicrosoftOAuthAuthorizeRequest(
                redirect_uri="https://app/cb",
                scope_profile="powerbi_dataset_read",
            ),
            SimpleNamespace(organization_id="org_1"),
            "user-owner",
        )

    assert exc_info.value.status_code == 403
    start.assert_not_awaited()


@pytest.mark.asyncio
async def test_powerbi_authorization_binds_the_authenticated_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        microsoft_oauth_routes.app.AGENT_FUNCTION,
        "powerbi_native_connections_available",
        AsyncMock(return_value=True),
    )
    start = AsyncMock(return_value=SimpleNamespace(authorize_url="https://login.example.test", state="state"))
    monkeypatch.setattr(microsoft_oauth_routes.microsoft_oauth_service, "start_authorization", start)

    response = await microsoft_oauth_routes.microsoft_oauth_authorize(
        CreateMicrosoftOAuthAuthorizeRequest(
            redirect_uri="https://app/cb",
            scope_profile="powerbi_dataset_read",
        ),
        SimpleNamespace(organization_id="org_1"),
        "user-owner",
    )

    assert response.authorize_url == "https://login.example.test"
    start.assert_awaited_once_with(
        organization_id="org_1",
        redirect_uri="https://app/cb",
        credential_name="Default",
        scope_profile="powerbi_dataset_read",
        app_origin=None,
        credential_id=None,
        initiator_id="user-owner",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "status_code"),
    [
        (
            microsoft_oauth_service.CredentialNotReauthorizableError(
                "Microsoft OAuth credential not found or not in a reconnectable state"
            ),
            404,
        ),
        (
            microsoft_oauth_service.IncompatibleScopeProfileError(
                "Microsoft Graph and Power BI permissions require separate connections. Connect a separate account."
            ),
            409,
        ),
        (
            microsoft_oauth_service.ReconnectIdentityUnavailableError(
                "This Microsoft connection has no recorded account identity. Create a new connection instead."
            ),
            409,
        ),
        (microsoft_oauth_service.PowerBIReconnectAccessDenied("Only the owner can reconnect this connection"), 403),
    ],
)
async def test_microsoft_reconnect_authorize_maps_safe_failures(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    status_code: int,
) -> None:
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "start_authorization",
        AsyncMock(side_effect=error),
    )

    with pytest.raises(HTTPException) as rejected:
        await microsoft_oauth_routes.microsoft_oauth_authorize(
            CreateMicrosoftOAuthAuthorizeRequest(
                redirect_uri="https://app/cb",
                credential_id="msoac_existing",
            ),
            SimpleNamespace(organization_id="org_1"),
            "user-1",
        )

    assert rejected.value.status_code == status_code
    assert rejected.value.detail == str(error)


@pytest.mark.asyncio
async def test_powerbi_callback_requires_authenticated_consent_owner_before_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        microsoft_oauth_routes.app.AGENT_FUNCTION,
        "powerbi_native_connections_available",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "load_pending_consent_context",
        AsyncMock(
            return_value=PendingConsentContext(
                credential_id="cred_1",
                consent_redirect_uri="https://app/cb",
                consent_code_verifier="verifier",
                scopes_requested=list(microsoft_oauth_service.POWERBI_DATASET_READ_SCOPES),
            )
        ),
    )
    exchange = AsyncMock()
    monkeypatch.setattr(microsoft_oauth_routes.microsoft_oauth_service, "exchange_code_for_tokens", exchange)

    with pytest.raises(HTTPException) as exc_info:
        await microsoft_oauth_routes.microsoft_oauth_callback(
            CreateMicrosoftOAuthCallbackRequest(code="code", state="state"),
            SimpleNamespace(organization_id="org_1"),
            None,
        )

    assert exc_info.value.status_code == 403
    exchange.assert_not_awaited()


@pytest.mark.asyncio
async def test_powerbi_callback_is_disabled_until_catalog_entry_is_live(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        microsoft_oauth_routes.app.AGENT_FUNCTION,
        "powerbi_native_connections_available",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "load_pending_consent_context",
        AsyncMock(
            return_value=PendingConsentContext(
                credential_id="cred_1",
                consent_redirect_uri="https://app/cb",
                consent_code_verifier="verifier",
                scopes_requested=list(microsoft_oauth_service.POWERBI_DATASET_READ_SCOPES),
            )
        ),
    )
    exchange = AsyncMock()
    monkeypatch.setattr(microsoft_oauth_routes.microsoft_oauth_service, "exchange_code_for_tokens", exchange)

    with pytest.raises(HTTPException, match="Power BI connections are not currently available") as exc_info:
        await microsoft_oauth_routes.microsoft_oauth_callback(
            CreateMicrosoftOAuthCallbackRequest(code="code", state="state"),
            SimpleNamespace(organization_id="org_1"),
            "user-owner",
        )

    assert exc_info.value.status_code == 403
    exchange.assert_not_awaited()


@pytest.mark.asyncio
async def test_powerbi_callback_promotes_only_the_restricted_owner_bound_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        microsoft_oauth_routes.app.AGENT_FUNCTION,
        "powerbi_native_connections_available",
        AsyncMock(return_value=True),
    )
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    requested_scopes = list(microsoft_oauth_service.POWERBI_DATASET_READ_SCOPES)
    credential = MicrosoftOAuthCredentialBase(
        id="cred_1",
        organization_id="org_1",
        credential_name="Power BI",
        state="active",
        scopes_requested=requested_scopes,
        scopes_granted=[microsoft_oauth_service.POWERBI_DATASET_READ_SCOPE, "email"],
        created_at=now,
        modified_at=now,
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "load_pending_consent_context",
        AsyncMock(
            return_value=PendingConsentContext(
                credential_id="cred_1",
                consent_redirect_uri="https://app/cb",
                consent_code_verifier="verifier",
                scopes_requested=requested_scopes,
            )
        ),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "exchange_code_for_tokens",
        AsyncMock(
            return_value={
                "refresh_token": "refresh-token",
                "access_token": "access-token",
                "scope": "Dataset.Read.All email openid profile offline_access",
                "id_token": "id-token",
            }
        ),
    )
    promote = AsyncMock(return_value=credential)
    monkeypatch.setattr(microsoft_oauth_routes.microsoft_oauth_service, "promote_pending_credential", promote)
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "email_from_id_token",
        MagicMock(return_value="bi-owner@example.test"),
    )
    graph = AsyncMock()
    monkeypatch.setattr(microsoft_oauth_routes.outlook, "fetch_primary_account_email", graph)
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "update_email_address",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(microsoft_oauth_routes, "record_request_audit_event", AsyncMock())

    response = await microsoft_oauth_routes.microsoft_oauth_callback(
        CreateMicrosoftOAuthCallbackRequest(code="code", state="state"),
        SimpleNamespace(organization_id="org_1"),
        "user-owner",
    )

    assert response.credential.id == "cred_1"
    assert response.credential.email_address == "bi-owner@example.test"
    promote.assert_awaited_once()
    assert promote.await_args.kwargs["initiator_id"] == "user-owner"
    assert promote.await_args.kwargs["scopes_granted"] == [
        microsoft_oauth_service.POWERBI_DATASET_READ_SCOPE,
        "email",
        "openid",
        "profile",
        "offline_access",
    ]
    graph.assert_not_awaited()
    monkeypatch.setattr(
        microsoft_oauth_routes.app.AGENT_FUNCTION,
        "powerbi_native_connections_available",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.app.AGENT_FUNCTION,
        "powerbi_identity_reconnect_available",
        AsyncMock(return_value=True),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.app.AGENT_FUNCTION,
        "finish_identity_reconnect",
        AsyncMock(return_value=True),
    )
    reconnected = await microsoft_oauth_routes.microsoft_oauth_callback(
        CreateMicrosoftOAuthCallbackRequest(code="code", state="reconnect.synthetic"),
        SimpleNamespace(organization_id="org_1"),
        "user-owner",
    )
    assert reconnected.credential.id == "cred_1"
    monkeypatch.setattr(
        microsoft_oauth_routes.app.AGENT_FUNCTION,
        "powerbi_identity_reconnect_available",
        AsyncMock(return_value=False),
    )
    with pytest.raises(HTTPException) as denied:
        await microsoft_oauth_routes.microsoft_oauth_callback(
            CreateMicrosoftOAuthCallbackRequest(code="code", state="reconnect.synthetic"),
            SimpleNamespace(organization_id="org_1"),
            "user-owner",
        )
    assert denied.value.status_code == 403


@pytest.mark.parametrize(
    ("preferred_username", "expected"),
    [
        ("upn@example.test", "upn@example.test"),
        ("tenant.onmicrosoft.com", None),
    ],
)
def test_email_from_id_token_requires_email_shaped_preferred_username(
    preferred_username: str,
    expected: str | None,
) -> None:
    token = _unsigned_id_token({"preferred_username": preferred_username})

    assert microsoft_oauth_service.email_from_id_token(token) == expected


def test_validate_redirect_uri_requires_exact_registered_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        microsoft_oauth_service.settings,
        "MICROSOFT_OAUTH_REDIRECT_URIS",
        ["https://app.skyvern.com/integrations/microsoft/callback"],
        raising=False,
    )

    microsoft_oauth_service._validate_redirect_uri("https://app.skyvern.com/integrations/microsoft/callback")

    for redirect_uri in (
        "https://evil.example.com/integrations/microsoft/callback",
        "https://app.skyvern.com/other/callback",
        "https://app.skyvern.com/integrations/microsoft/callback?next=x",
        "https://app.skyvern.com/integrations/microsoft/callback#frag",
        "https://app.skyvern.com:8443/integrations/microsoft/callback",
        "https://app.skyvern.com@evil.example.com/integrations/microsoft/callback",
        "https://app.skyvern.com/integrations/microsoft/../microsoft/callback",
        "https://app.skyvern.com/integrations/microsoft/%2e%2e/microsoft/callback",
        "http://app.skyvern.com/integrations/microsoft/callback",
    ):
        with pytest.raises(microsoft_oauth_service.InvalidRedirectURIError):
            microsoft_oauth_service._validate_redirect_uri(redirect_uri)


def test_validate_redirect_uri_rejects_http_on_registered_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        microsoft_oauth_service.settings,
        "MICROSOFT_OAUTH_REDIRECT_URIS",
        [
            "https://app.skyvern.com/integrations/microsoft/callback",
            "http://app.skyvern.com/integrations/microsoft/callback",
        ],
        raising=False,
    )
    with pytest.raises(microsoft_oauth_service.InvalidRedirectURIError, match="https"):
        microsoft_oauth_service._validate_redirect_uri("http://app.skyvern.com/integrations/microsoft/callback")


def test_validate_redirect_uri_loopback_requires_registered_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        microsoft_oauth_service.settings,
        "MICROSOFT_OAUTH_REDIRECT_URIS",
        ["http://localhost:5173/integrations/microsoft/callback"],
        raising=False,
    )
    microsoft_oauth_service._validate_redirect_uri("http://localhost:5173/integrations/microsoft/callback")
    for redirect_uri in (
        "http://localhost:8080/integrations/microsoft/callback",
        "http://localhost:8080/other",
        "http://127.0.0.1:5173/integrations/microsoft/callback",
        "https://localhost:5173/integrations/microsoft/callback",
    ):
        with pytest.raises(microsoft_oauth_service.InvalidRedirectURIError):
            microsoft_oauth_service._validate_redirect_uri(redirect_uri)


@pytest.mark.asyncio
async def test_start_authorization_rejects_unregistered_redirect_uri_before_storing_consent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_SECRET", "secret", raising=False)
    monkeypatch.setattr(
        microsoft_oauth_service.settings,
        "MICROSOFT_OAUTH_REDIRECT_URIS",
        ["https://app.skyvern.com/integrations/microsoft/callback"],
        raising=False,
    )
    repo = SimpleNamespace(insert_pending_credential=AsyncMock(), begin_reauthorization=AsyncMock())
    monkeypatch.setattr(microsoft_oauth_service.app, "DATABASE", SimpleNamespace(microsoft_oauth=repo), raising=False)

    with pytest.raises(microsoft_oauth_service.InvalidRedirectURIError):
        await microsoft_oauth_service.start_authorization(
            organization_id="org_1",
            redirect_uri="https://evil.example.com/integrations/microsoft/callback",
        )
    repo.insert_pending_credential.assert_not_awaited()
    repo.begin_reauthorization.assert_not_awaited()


def test_validate_app_origin_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        microsoft_oauth_service.settings,
        "MICROSOFT_OAUTH_APP_ORIGINS",
        ["https://app.example.org", "*.example.com"],
        raising=False,
    )

    microsoft_oauth_service._validate_app_origin("https://app.example.org")
    microsoft_oauth_service._validate_app_origin("https://preview.example.com:3000")

    for origin in (
        "https://example.com",
        "https://evil.example.org",
        "https://evil.example\\@preview.example.com",
        "https://evil.example@preview.example.com",
        "https://preview.example.com\\path",
        "https://preview.example.com/",
        "https://app.example.org/path",
        "https://preview.example.com?",
        "https://preview.example.com#",
        "https://preview.example.com\t",
        "https://preview.example.com\x80",
        "https://preview.example.com:invalid",
        "https://preview.example.com:",
    ):
        with pytest.raises(microsoft_oauth_service.InvalidAppOriginError):
            microsoft_oauth_service._validate_app_origin(origin)


@pytest.mark.asyncio
async def test_exchange_code_for_tokens_posts_form(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_SECRET", "secret", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_TENANT", "tenant-1", raising=False)
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["content_type"] = request.headers["content-type"]
        captured["body"] = request.content.decode()
        return httpx.Response(
            200,
            json={
                "access_token": "at",
                "refresh_token": "rt",
                "expires_in": 3600,
                "scope": "Mail.Read User.Read",
                "id_token": "id",
            },
        )

    _install_microsoft_transport(monkeypatch, handler)

    result = await microsoft_oauth_service.exchange_code_for_tokens(
        code="code-1",
        redirect_uri="https://app/cb",
        code_verifier="verifier-1",
    )

    assert result["access_token"] == "at"
    assert result["refresh_token"] == "rt"
    assert captured["url"] == "https://login.microsoftonline.com/tenant-1/oauth2/v2.0/token"
    assert captured["content_type"] == "application/x-www-form-urlencoded"
    form = {k: v[0] for k, v in parse_qs(captured["body"]).items()}
    assert form["client_id"] == "cid"
    assert form["client_secret"] == "secret"
    assert form["grant_type"] == "authorization_code"
    assert form["code"] == "code-1"
    assert form["redirect_uri"] == "https://app/cb"
    assert form["code_verifier"] == "verifier-1"
    assert form["scope"] == " ".join(microsoft_oauth_service.OUTLOOK_MAIL_SCOPES)


@pytest.mark.asyncio
async def test_exchange_code_for_tokens_requires_refresh_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_SECRET", "secret", raising=False)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "at", "scope": "Mail.Read"})

    _install_microsoft_transport(monkeypatch, handler)

    with pytest.raises(microsoft_oauth_service.MicrosoftOAuthError, match="refresh_token"):
        await microsoft_oauth_service.exchange_code_for_tokens(
            code="code-1",
            redirect_uri="https://app/cb",
            code_verifier="verifier-1",
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scopes", "expected_scopes"),
    [
        (["Mail.Read"], ["Mail.Read", "offline_access"]),
        (
            ["Mail.Read", "https://graph.microsoft.com/offline_access"],
            ["Mail.Read", "https://graph.microsoft.com/offline_access"],
        ),
        (
            [microsoft_oauth_service.POWERBI_DATASET_READ_SCOPE, "email"],
            [microsoft_oauth_service.POWERBI_DATASET_READ_SCOPE, "email", "offline_access"],
        ),
    ],
)
async def test_refresh_access_token_posts_form_and_ignores_rotation(
    monkeypatch: pytest.MonkeyPatch,
    scopes: list[str],
    expected_scopes: list[str],
) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_SECRET", "secret", raising=False)
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["body"] = request.content.decode()
        return httpx.Response(
            200,
            json={
                "access_token": "at-refreshed",
                "refresh_token": "rt-rotated",
                "expires_in": 3600,
                "scope": "Mail.Read",
            },
        )

    _install_microsoft_transport(monkeypatch, handler)

    result = await microsoft_oauth_service.refresh_access_token("rt-1", scopes=scopes)

    assert result["access_token"] == "at-refreshed"
    assert result["refresh_token"] == "rt-rotated"
    form = {k: v[0] for k, v in parse_qs(captured["body"]).items()}
    assert form["grant_type"] == "refresh_token"
    assert form["refresh_token"] == "rt-1"
    assert form["scope"].split() == expected_scopes


@pytest.mark.asyncio
async def test_promote_pending_credential_stores_refresh_token_as_gcm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SECRET_KEY", "gcm-test-key", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SALT", "gcm-test-salt", raising=False)
    promote_pending_to_active = AsyncMock()
    repository = SimpleNamespace(promote_pending_to_active=promote_pending_to_active)
    monkeypatch.setattr(microsoft_oauth_service.app, "DATABASE", SimpleNamespace(microsoft_oauth=repository))
    cache = SimpleNamespace(set=AsyncMock())
    monkeypatch.setattr(microsoft_oauth_service.app, "CACHE", cache)
    promote_pending_to_active.return_value = SimpleNamespace(id="msoac-1")

    await microsoft_oauth_service.promote_pending_credential(
        organization_id="org-1",
        state="state",
        initiator_id="user-1",
        refresh_token="rt-new",
        scopes_granted=["Mail.Read"],
    )

    persisted = promote_pending_to_active.await_args.kwargs
    assert persisted["encrypted_refresh_token"].startswith("skyvern_enc:aesgcm-v1:")
    assert persisted["encrypted_method"] == microsoft_oauth_service.DEFAULT_ENCRYPT_METHOD
    cache.set.assert_awaited_once()
    assert cache.set.await_args.args[0] == microsoft_oauth_service.microsoft_access_token_cache_key("org-1", "msoac-1")
    assert (
        await microsoft_oauth_service.secret_encryption.decrypt_secret_field_value(
            persisted["encrypted_refresh_token"],
            organization_id="org-1",
            field_name="microsoft_oauth_credentials.encrypted_refresh_token",
        )
        == "rt-new"
    )


@pytest.mark.asyncio
async def test_promote_pending_credential_fails_closed_without_gcm_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SECRET_KEY", "", raising=False)
    promote_pending_to_active = AsyncMock()
    repository = SimpleNamespace(promote_pending_to_active=promote_pending_to_active)
    monkeypatch.setattr(microsoft_oauth_service.app, "DATABASE", SimpleNamespace(microsoft_oauth=repository))

    with pytest.raises(microsoft_oauth_service.EncryptionNotConfiguredError):
        await microsoft_oauth_service.promote_pending_credential(
            organization_id="org-1",
            state="state",
            initiator_id="user-1",
            refresh_token="rt-new",
            scopes_granted=["Mail.Read"],
        )

    promote_pending_to_active.assert_not_awaited()


@pytest.mark.asyncio
async def test_refresh_and_rotate_persists_rotated_refresh_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_SECRET", "secret", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SECRET_KEY", "gcm-test-key", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SALT", "gcm-test-salt", raising=False)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "access_token": "at-refreshed",
                "refresh_token": "rt-rotated",
                "expires_in": 3600,
                "scope": "Mail.Read",
            },
        )

    _install_microsoft_transport(monkeypatch, handler)
    update_active_refresh_token = AsyncMock()
    repository = SimpleNamespace(update_active_refresh_token=update_active_refresh_token)
    monkeypatch.setattr(microsoft_oauth_service.app, "DATABASE", SimpleNamespace(microsoft_oauth=repository))

    access_token = await microsoft_oauth_service.refresh_and_rotate(
        organization_id="org-1",
        credential_id="cred-1",
        credential_secrets=microsoft_oauth_service.MicrosoftCredentialSecrets(
            refresh_token="rt-original",
            scopes=["Mail.Read"],
            encrypted_refresh_token="stored-ciphertext",
        ),
    )

    assert access_token == "at-refreshed"
    update_active_refresh_token.assert_awaited_once()
    assert update_active_refresh_token.await_args is not None
    kwargs = update_active_refresh_token.await_args.kwargs
    assert kwargs["organization_id"] == "org-1"
    assert kwargs["credential_id"] == "cred-1"
    assert kwargs["encrypted_refresh_token"].startswith("skyvern_enc:aesgcm-v1:")
    assert (
        await microsoft_oauth_service.secret_encryption.decrypt_secret_field_value(
            kwargs["encrypted_refresh_token"],
            organization_id="org-1",
            field_name="microsoft_oauth_credentials.encrypted_refresh_token",
        )
        == "rt-rotated"
    )
    assert kwargs["encrypted_method"] == microsoft_oauth_service.DEFAULT_ENCRYPT_METHOD
    assert isinstance(kwargs["now"], datetime.datetime)


@pytest.mark.asyncio
async def test_refresh_and_rotate_propagates_rotated_token_persist_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SECRET_KEY", "gcm-test-key", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SALT", "gcm-test-salt", raising=False)
    monkeypatch.setattr(
        microsoft_oauth_service,
        "refresh_access_token",
        AsyncMock(return_value={"access_token": "at-refreshed", "refresh_token": "rt-rotated"}),
    )
    repository = SimpleNamespace(
        update_active_refresh_token=AsyncMock(side_effect=RuntimeError("database unavailable"))
    )
    monkeypatch.setattr(microsoft_oauth_service.app, "DATABASE", SimpleNamespace(microsoft_oauth=repository))

    message = "Failed to persist Microsoft credential refresh; reconnect the Microsoft account"
    with pytest.raises(microsoft_oauth_service.MicrosoftOAuthError, match=message):
        await microsoft_oauth_service.refresh_and_rotate(
            organization_id="org-1",
            credential_id="cred-1",
            credential_secrets=microsoft_oauth_service.MicrosoftCredentialSecrets(
                refresh_token="rt-original",
                scopes=["Mail.Read"],
                encrypted_refresh_token="stored-ciphertext",
            ),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("refresh_token", ["rt-original", None])
async def test_refresh_and_rotate_reencrypts_without_new_refresh_token(
    monkeypatch: pytest.MonkeyPatch,
    refresh_token: str | None,
) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_SECRET", "secret", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SECRET_KEY", "gcm-test-key", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SALT", "gcm-test-salt", raising=False)
    response_json: dict[str, str | int] = {
        "access_token": "at-refreshed",
        "expires_in": 3600,
        "scope": "Mail.Read",
    }
    if refresh_token is not None:
        response_json["refresh_token"] = refresh_token

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=response_json)

    _install_microsoft_transport(monkeypatch, handler)
    update_active_refresh_token = AsyncMock()
    repository = SimpleNamespace(update_active_refresh_token=update_active_refresh_token)
    monkeypatch.setattr(microsoft_oauth_service.app, "DATABASE", SimpleNamespace(microsoft_oauth=repository))

    access_token = await microsoft_oauth_service.refresh_and_rotate(
        organization_id="org-1",
        credential_id="cred-1",
        credential_secrets=microsoft_oauth_service.MicrosoftCredentialSecrets(
            refresh_token="rt-original",
            scopes=["Mail.Read"],
            encrypted_refresh_token="stored-ciphertext",
        ),
    )

    assert access_token == "at-refreshed"
    update_active_refresh_token.assert_awaited_once()
    persisted = update_active_refresh_token.await_args.kwargs["encrypted_refresh_token"]
    assert persisted.startswith("skyvern_enc:aesgcm-v1:")
    assert (
        await microsoft_oauth_service.secret_encryption.decrypt_secret_field_value(
            persisted,
            organization_id="org-1",
            field_name="microsoft_oauth_credentials.encrypted_refresh_token",
        )
        == "rt-original"
    )


@pytest.mark.asyncio
async def test_no_rotation_response_cannot_overwrite_concurrent_refresh_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SECRET_KEY", "gcm-test-key", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SALT", "gcm-test-salt", raising=False)
    stored_ciphertext = "stored-ciphertext-before-refresh"
    first_refresh_started = asyncio.Event()
    rotated_token_persisted = asyncio.Event()
    calls = 0

    async def refresh_access_token(*_: Any, **__: Any) -> dict[str, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            first_refresh_started.set()
            await rotated_token_persisted.wait()
            return {"access_token": "at-after-rotation"}
        return {"access_token": "at-rotated", "refresh_token": "rt-rotated"}

    async def load_active_ciphertext(**_: Any) -> ActiveCredentialCiphertext:
        return ActiveCredentialCiphertext(
            encrypted_refresh_token=stored_ciphertext, encrypted_method="aes_gcm", scopes_granted=["Mail.Read"]
        )

    async def update_active_refresh_token(**kwargs: Any) -> bool:
        nonlocal stored_ciphertext
        if kwargs["expected_encrypted_refresh_token"] != stored_ciphertext:
            return False
        stored_ciphertext = kwargs["encrypted_refresh_token"]
        rotated_token_persisted.set()
        return True

    monkeypatch.setattr(microsoft_oauth_service, "refresh_access_token", refresh_access_token)
    monkeypatch.setattr(
        microsoft_oauth_service.app,
        "DATABASE",
        SimpleNamespace(
            microsoft_oauth=SimpleNamespace(
                update_active_refresh_token=update_active_refresh_token,
                load_active_ciphertext=load_active_ciphertext,
            )
        ),
    )
    secrets = microsoft_oauth_service.MicrosoftCredentialSecrets(
        refresh_token="rt-original",
        scopes=["Mail.Read"],
        encrypted_refresh_token="stored-ciphertext-before-refresh",
    )
    no_rotation_refresh = asyncio.create_task(
        microsoft_oauth_service.refresh_and_rotate(
            organization_id="org-1",
            credential_id="cred-1",
            credential_secrets=secrets,
        )
    )
    await first_refresh_started.wait()
    rotated_refresh = asyncio.create_task(
        microsoft_oauth_service.refresh_and_rotate(
            organization_id="org-1",
            credential_id="cred-1",
            credential_secrets=secrets,
        )
    )

    assert await asyncio.gather(no_rotation_refresh, rotated_refresh) == ["at-after-rotation", "at-rotated"]
    assert (
        await microsoft_oauth_service.secret_encryption.decrypt_secret_field_value(
            stored_ciphertext,
            organization_id="org-1",
            field_name="microsoft_oauth_credentials.encrypted_refresh_token",
        )
        == "rt-rotated"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("losing_refresh_token", ["rt-original", "rt-losing-rotation"])
async def test_refresh_returns_access_token_after_losing_token_cas(
    monkeypatch: pytest.MonkeyPatch,
    losing_refresh_token: str,
) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SECRET_KEY", "gcm-test-key", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SALT", "gcm-test-salt", raising=False)
    stored_ciphertext = "stored-ciphertext-before-refresh"
    winner_persisted = asyncio.Event()
    calls = 0

    async def refresh_access_token(*_: Any, **__: Any) -> dict[str, str]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"access_token": "at-winner", "refresh_token": "rt-rotated"}
        await winner_persisted.wait()
        return {"access_token": "at-loser", "refresh_token": losing_refresh_token}

    async def load_active_ciphertext(**_: Any) -> ActiveCredentialCiphertext:
        return ActiveCredentialCiphertext(
            encrypted_refresh_token=stored_ciphertext, encrypted_method="aes_gcm", scopes_granted=["Mail.Read"]
        )

    async def update_active_refresh_token(**kwargs: Any) -> bool:
        nonlocal stored_ciphertext
        if kwargs["expected_encrypted_refresh_token"] != stored_ciphertext:
            return False
        stored_ciphertext = kwargs["encrypted_refresh_token"]
        winner_persisted.set()
        return True

    monkeypatch.setattr(microsoft_oauth_service, "refresh_access_token", refresh_access_token)
    monkeypatch.setattr(
        microsoft_oauth_service.app,
        "DATABASE",
        SimpleNamespace(
            microsoft_oauth=SimpleNamespace(
                update_active_refresh_token=update_active_refresh_token,
                load_active_ciphertext=load_active_ciphertext,
            )
        ),
    )
    secrets = microsoft_oauth_service.MicrosoftCredentialSecrets(
        refresh_token="rt-original",
        scopes=["Mail.Read"],
        encrypted_refresh_token="stored-ciphertext-before-refresh",
    )
    winner = asyncio.create_task(
        microsoft_oauth_service.refresh_and_rotate(
            organization_id="org-1",
            credential_id="cred-1",
            credential_secrets=secrets,
        )
    )
    await winner_persisted.wait()
    loser = asyncio.create_task(
        microsoft_oauth_service.refresh_and_rotate(
            organization_id="org-1",
            credential_id="cred-1",
            credential_secrets=secrets,
        )
    )

    assert await asyncio.gather(winner, loser) == ["at-winner", "at-loser"]
    assert (
        await microsoft_oauth_service.secret_encryption.decrypt_secret_field_value(
            stored_ciphertext,
            organization_id="org-1",
            field_name="microsoft_oauth_credentials.encrypted_refresh_token",
        )
        == "rt-rotated"
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("registered_encryption")
async def test_rotated_token_survives_backfill_reencrypting_the_row_mid_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SECRET_KEY", "gcm-test-key", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SALT", "gcm-test-salt", raising=False)
    deployment_encryptor = Encryptor()
    deployment_encryptor.add_encrypt_method(AES(secret_key="legacy-test-key", salt="legacy-salt", iv="legacy-iv"))
    deployment_encryptor.add_encrypt_method(AESGCMEncryptor(secret_key="legacy-test-key", salt="legacy-salt"))
    monkeypatch.setattr(microsoft_oauth_service, "encryptor", deployment_encryptor)
    row = {
        "ciphertext": LEGACY_CBC_REFRESH_TOKEN,
        "method": "aes",
    }

    async def load_active_ciphertext(**_: Any) -> ActiveCredentialCiphertext:
        return ActiveCredentialCiphertext(
            encrypted_refresh_token=row["ciphertext"], encrypted_method=row["method"], scopes_granted=["Mail.Read"]
        )

    async def update_active_refresh_token(**kwargs: Any) -> bool:
        if kwargs["expected_encrypted_refresh_token"] != row["ciphertext"]:
            return False
        row.update(ciphertext=kwargs["encrypted_refresh_token"], method=kwargs["encrypted_method"].value)
        return True

    async def refresh_access_token(*_: Any, **__: Any) -> dict[str, str]:
        # The GCM backfill rewrites the row after the refresh read it but before the refresh writes.
        row.update(
            ciphertext=await deployment_encryptor.encrypt("rt-legacy", microsoft_oauth_service.EncryptMethod.AES_GCM),
            method="aes_gcm",
        )
        return {"access_token": "at-fresh", "refresh_token": "rt-rotated"}

    monkeypatch.setattr(
        microsoft_oauth_service.app,
        "DATABASE",
        SimpleNamespace(
            microsoft_oauth=SimpleNamespace(
                load_active_ciphertext=load_active_ciphertext,
                update_active_refresh_token=update_active_refresh_token,
            )
        ),
    )
    monkeypatch.setattr(microsoft_oauth_service, "refresh_access_token", refresh_access_token)

    secrets = await microsoft_oauth_service.load_credential_secrets("org-1", "cred-1")
    access_token = await microsoft_oauth_service.refresh_and_rotate(
        organization_id="org-1", credential_id="cred-1", credential_secrets=secrets
    )

    assert access_token == "at-fresh"
    assert (await microsoft_oauth_service.load_credential_secrets("org-1", "cred-1")).refresh_token == "rt-rotated"


@pytest.mark.asyncio
async def test_legacy_cbc_credential_refreshes_and_is_rewritten_as_gcm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SECRET_KEY", "gcm-test-key", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SALT", "gcm-test-salt", raising=False)
    legacy_aes = AES(secret_key="legacy-test-key", salt="legacy-salt", iv="legacy-iv")
    legacy_encryptor = Encryptor()
    legacy_encryptor.add_encrypt_method(legacy_aes)
    ciphertext = LEGACY_CBC_REFRESH_TOKEN
    update_active_refresh_token = AsyncMock()
    repository = SimpleNamespace(
        load_active_ciphertext=AsyncMock(
            return_value=ActiveCredentialCiphertext(
                encrypted_refresh_token=ciphertext,
                encrypted_method="aes",
                scopes_granted=["Mail.Read"],
            )
        ),
        update_active_refresh_token=update_active_refresh_token,
    )
    monkeypatch.setattr(microsoft_oauth_service.app, "DATABASE", SimpleNamespace(microsoft_oauth=repository))
    monkeypatch.setattr(microsoft_oauth_service, "encryptor", legacy_encryptor)
    refresh = AsyncMock(return_value={"access_token": "at-fresh", "refresh_token": "rt-rotated"})
    monkeypatch.setattr(
        microsoft_oauth_service,
        "refresh_access_token",
        refresh,
    )

    secrets = await microsoft_oauth_service.load_credential_secrets("org-1", "cred-1")
    access_token = await microsoft_oauth_service.refresh_and_rotate(
        organization_id="org-1",
        credential_id="cred-1",
        credential_secrets=secrets,
        connection_id="cred-1",
        initiating_user_id="user-1",
        custody_mode="cloud_held",
    )

    assert secrets.refresh_token == "rt-legacy"
    assert access_token == "at-fresh"
    refresh.assert_awaited_once_with("rt-legacy", ["Mail.Read"])
    update_active_refresh_token.assert_awaited_once()
    persisted = update_active_refresh_token.await_args.kwargs
    assert persisted["encrypted_method"] == microsoft_oauth_service.DEFAULT_ENCRYPT_METHOD
    assert persisted["encrypted_refresh_token"].startswith("skyvern_enc:aesgcm-v1:")
    assert persisted["connection_id"] == "cred-1"
    assert persisted["initiating_user_id"] == "user-1"
    assert persisted["custody_mode"] == "cloud_held"

    repository.load_active_ciphertext.return_value = ActiveCredentialCiphertext(
        encrypted_refresh_token=persisted["encrypted_refresh_token"],
        encrypted_method="aes",
        scopes_granted=["Mail.Read"],
    )
    reloaded = await microsoft_oauth_service.load_credential_secrets("org-1", "cred-1")
    assert reloaded.refresh_token == "rt-rotated"


@pytest.mark.asyncio
async def test_gcm_credential_refresh_remains_readable_as_gcm(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SECRET_KEY", "gcm-test-key", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SALT", "gcm-test-salt", raising=False)
    ciphertext = await microsoft_oauth_service.secret_encryption.encrypt_secret_field_value(
        "rt-gcm",
        organization_id="org-1",
        field_name="microsoft_oauth_credentials.encrypted_refresh_token",
    )
    repository = SimpleNamespace(
        load_active_ciphertext=AsyncMock(
            return_value=ActiveCredentialCiphertext(
                encrypted_refresh_token=ciphertext,
                encrypted_method="aes",
                scopes_granted=["Mail.Read"],
            )
        ),
        update_active_refresh_token=AsyncMock(),
    )
    monkeypatch.setattr(microsoft_oauth_service.app, "DATABASE", SimpleNamespace(microsoft_oauth=repository))
    monkeypatch.setattr(
        microsoft_oauth_service,
        "refresh_access_token",
        AsyncMock(return_value={"access_token": "at-fresh", "refresh_token": "rt-gcm-rotated"}),
    )

    secrets = await microsoft_oauth_service.load_credential_secrets("org-1", "cred-1")
    await microsoft_oauth_service.refresh_and_rotate(
        organization_id="org-1",
        credential_id="cred-1",
        credential_secrets=secrets,
    )

    persisted = repository.update_active_refresh_token.await_args.kwargs["encrypted_refresh_token"]
    assert persisted.startswith("skyvern_enc:aesgcm-v1:")
    repository.load_active_ciphertext.return_value = ActiveCredentialCiphertext(
        encrypted_refresh_token=persisted,
        encrypted_method="aes",
        scopes_granted=["Mail.Read"],
    )
    reloaded = await microsoft_oauth_service.load_credential_secrets("org-1", "cred-1")
    assert reloaded.refresh_token == "rt-gcm-rotated"


@pytest.mark.asyncio
async def test_legacy_cbc_credential_remains_readable_without_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    legacy_aes = AES(secret_key="legacy-test-key", salt="legacy-salt", iv="legacy-iv")
    legacy_encryptor = Encryptor()
    legacy_encryptor.add_encrypt_method(legacy_aes)
    ciphertext = LEGACY_CBC_REFRESH_TOKEN
    repository = SimpleNamespace(
        load_active_ciphertext=AsyncMock(
            return_value=ActiveCredentialCiphertext(
                encrypted_refresh_token=ciphertext,
                encrypted_method="aes",
                scopes_granted=["Mail.Read"],
            )
        )
    )
    monkeypatch.setattr(microsoft_oauth_service.app, "DATABASE", SimpleNamespace(microsoft_oauth=repository))
    monkeypatch.setattr(microsoft_oauth_service, "encryptor", legacy_encryptor)

    secrets = await microsoft_oauth_service.load_credential_secrets("org-1", "cred-1")

    assert secrets.refresh_token == "rt-legacy"


@pytest.mark.asyncio
async def test_refresh_fails_closed_without_gcm_key_and_leaves_legacy_row_untouched(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    legacy_aes = AES(secret_key="legacy-test-key", salt="legacy-salt", iv="legacy-iv")
    legacy_encryptor = Encryptor()
    legacy_encryptor.add_encrypt_method(legacy_aes)
    old_ciphertext = LEGACY_CBC_REFRESH_TOKEN
    update_active_refresh_token = AsyncMock()
    repository = SimpleNamespace(
        load_active_ciphertext=AsyncMock(
            return_value=ActiveCredentialCiphertext(
                encrypted_refresh_token=old_ciphertext,
                encrypted_method="aes",
                scopes_granted=["Mail.Read"],
            )
        ),
        update_active_refresh_token=update_active_refresh_token,
    )
    refresh = AsyncMock(return_value={"access_token": "at-fresh", "refresh_token": "rt-rotated"})
    monkeypatch.setattr(microsoft_oauth_service.app, "DATABASE", SimpleNamespace(microsoft_oauth=repository))
    monkeypatch.setattr(microsoft_oauth_service, "encryptor", legacy_encryptor)
    monkeypatch.setattr(microsoft_oauth_service, "refresh_access_token", refresh)
    monkeypatch.setattr(microsoft_oauth_service.secret_encryption, "encryption_available", lambda: False)

    secrets = await microsoft_oauth_service.load_credential_secrets("org-1", "cred-1")
    with pytest.raises(microsoft_oauth_service.EncryptionNotConfiguredError):
        await microsoft_oauth_service.refresh_and_rotate(
            organization_id="org-1",
            credential_id="cred-1",
            credential_secrets=secrets,
        )

    refresh.assert_not_awaited()
    update_active_refresh_token.assert_not_awaited()
    assert repository.load_active_ciphertext.return_value.encrypted_refresh_token == old_ciphertext


@pytest.mark.asyncio
async def test_gcm_credentials_are_dual_read_and_missing_key_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ciphertext = "skyvern_enc:aesgcm-v1:not-used"
    repository = SimpleNamespace(
        load_active_ciphertext=AsyncMock(
            return_value=ActiveCredentialCiphertext(
                encrypted_refresh_token=ciphertext,
                encrypted_method="aes",
                scopes_granted=["Mail.Read"],
            )
        )
    )
    monkeypatch.setattr(microsoft_oauth_service.app, "DATABASE", SimpleNamespace(microsoft_oauth=repository))
    decrypt = AsyncMock(return_value="rt-gcm")
    monkeypatch.setattr(microsoft_oauth_service.secret_encryption, "encryption_available", lambda: True)
    monkeypatch.setattr(microsoft_oauth_service.secret_encryption, "decrypt_secret_field_value", decrypt)

    secrets = await microsoft_oauth_service.load_credential_secrets("org-1", "cred-1")

    assert secrets.refresh_token == "rt-gcm"
    decrypt.assert_awaited_once_with(
        ciphertext,
        organization_id="org-1",
        field_name="microsoft_oauth_credentials.encrypted_refresh_token",
    )

    monkeypatch.setattr(microsoft_oauth_service.secret_encryption, "encryption_available", lambda: False)
    decrypt.reset_mock()
    with pytest.raises(microsoft_oauth_service.EncryptionNotConfiguredError):
        await microsoft_oauth_service.load_credential_secrets("org-1", "cred-1")
    decrypt.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_grant_raises_reconnect_message_and_expires_the_credential(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_SECRET", "secret", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SECRET_KEY", "gcm-test-key", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "ENCRYPTOR_AES_SALT", "gcm-test-salt", raising=False)
    token_error = {"status": 400, "error": "invalid_grant"}

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(token_error["status"], json={"error": token_error["error"], "error_description": "x"})

    _install_microsoft_transport(monkeypatch, handler)

    with pytest.raises(microsoft_oauth_service.MicrosoftOAuthError, match="Reconnect") as exc_info:
        await microsoft_oauth_service.refresh_access_token("rt-1")

    assert exc_info.value.status_code == 400
    assert exc_info.value.error_code == "invalid_grant"

    engine = sqlite_engine_factory()
    repo = MicrosoftOAuthRepository(BaseAlchemyDB(engine).Session, debug_enabled=False)
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    async with engine.begin() as conn:
        await conn.execute(
            MicrosoftOAuthCredentialModel.__table__.insert().values(
                id="cred-1",
                organization_id="org-1",
                credential_name="Default",
                state=STATE_ACTIVE,
                encrypted_refresh_token="stored-ciphertext",
                encrypted_method="aes_gcm",
                created_at=now,
                modified_at=now,
            )
        )
    monkeypatch.setattr(microsoft_oauth_service.app, "DATABASE", SimpleNamespace(microsoft_oauth=repo))
    secrets = microsoft_oauth_service.MicrosoftCredentialSecrets(
        refresh_token="rt-1", scopes=["Mail.Read"], encrypted_refresh_token="stored-ciphertext"
    )

    async def stored_states() -> list[tuple[str, str]]:
        return [(credential.id, credential.state) for credential in await repo.list_visible_for_org("org-1")]

    token_error.update(status=503, error="temporarily_unavailable")
    with pytest.raises(microsoft_oauth_service.MicrosoftOAuthError):
        await microsoft_oauth_service.refresh_and_rotate(
            organization_id="org-1", credential_id="cred-1", credential_secrets=secrets
        )
    assert await stored_states() == [("cred-1", STATE_ACTIVE)]

    token_error.update(status=400, error="invalid_grant")
    with pytest.raises(microsoft_oauth_service.MicrosoftOAuthError, match="Reconnect"):
        await microsoft_oauth_service.refresh_and_rotate(
            organization_id="org-1", credential_id="cred-1", credential_secrets=secrets
        )
    assert await stored_states() == [("cred-1", STATE_ERROR)]


@pytest.mark.asyncio
async def test_callback_rejects_missing_mail_read_before_promoting(monkeypatch: pytest.MonkeyPatch) -> None:
    promote = AsyncMock()
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "load_pending_consent_context",
        AsyncMock(
            return_value=PendingConsentContext(
                credential_id="cred_1",
                consent_redirect_uri="https://app/cb",
                consent_code_verifier="verifier",
                consent_app_origin="https://app",
                scopes_requested=["Mail.Read", "offline_access"],
            )
        ),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "exchange_code_for_tokens",
        AsyncMock(return_value={"refresh_token": "rt", "scope": "User.Read offline_access"}),
    )
    monkeypatch.setattr(microsoft_oauth_routes.microsoft_oauth_service, "promote_pending_credential", promote)

    with pytest.raises(HTTPException) as exc_info:
        await microsoft_oauth_routes.microsoft_oauth_callback(
            CreateMicrosoftOAuthCallbackRequest(code="code", state="state"),
            SimpleNamespace(organization_id="org_1"),
            "user_1",
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == (
        "Microsoft did not grant Mail.Read. Please re-connect and accept all requested permissions."
    )
    promote.assert_not_awaited()


@pytest.mark.asyncio
async def test_outlook_reconnect_same_account_promotes_existing_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    credential = MicrosoftOAuthCredentialBase(
        id="msoac_existing",
        organization_id="org_1",
        credential_name="Outlook",
        state="active",
        scopes_requested=["Mail.Read", "User.Read", "offline_access", "openid", "profile"],
        scopes_granted=["Mail.Read", "User.Read", "offline_access"],
        created_at=now,
        modified_at=now,
    )
    context = PendingConsentContext(
        credential_id=credential.id,
        consent_redirect_uri="https://app/cb",
        consent_code_verifier="verifier",
        state=microsoft_oauth_service.STATE_ACTIVE,
        scopes_requested=credential.scopes_requested,
        scopes_granted=credential.scopes_granted,
        tenant_id="tenant-1",
        object_id="object-1",
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "load_pending_consent_context",
        AsyncMock(return_value=context),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "exchange_code_for_tokens",
        AsyncMock(
            return_value={
                "refresh_token": "refresh-new",
                "access_token": "access-new",
                "scope": "Mail.Read User.Read offline_access",
                "id_token": _unsigned_id_token({"tid": "tenant-1", "oid": "object-1"}),
            }
        ),
    )
    promote = AsyncMock(return_value=credential)
    monkeypatch.setattr(microsoft_oauth_routes.microsoft_oauth_service, "promote_pending_credential", promote)
    monkeypatch.setattr(microsoft_oauth_routes.outlook, "fetch_primary_account_email", AsyncMock(return_value=None))
    monkeypatch.setattr(microsoft_oauth_routes, "record_request_audit_event", AsyncMock())

    response = await microsoft_oauth_routes.microsoft_oauth_callback(
        CreateMicrosoftOAuthCallbackRequest(code="code", state="state"),
        SimpleNamespace(organization_id="org_1"),
        "user-1",
    )

    assert response.credential.id == "msoac_existing"
    promote.assert_awaited_once()
    assert promote.await_args.kwargs["tenant_id"] == "tenant-1"
    assert promote.await_args.kwargs["object_id"] == "object-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["wrong-object", "partial-grant", "missing-send"])
async def test_outlook_reconnect_rejection_does_not_promote(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    context = PendingConsentContext(
        credential_id="msoac_existing",
        consent_redirect_uri="https://app/cb",
        consent_code_verifier="verifier",
        state=microsoft_oauth_service.STATE_ACTIVE,
        scopes_requested=["Mail.Read", "User.Read", "offline_access", "openid", "profile"]
        + (["Mail.Send"] if failure == "missing-send" else []),
        scopes_granted=["Mail.Read", "User.Read", "offline_access"],
        tenant_id="tenant-1",
        object_id="object-1",
    )
    object_id = "object-2" if failure == "wrong-object" else "object-1"
    scopes = "Mail.Read offline_access" if failure == "partial-grant" else "Mail.Read User.Read offline_access"
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "load_pending_consent_context",
        AsyncMock(return_value=context),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "exchange_code_for_tokens",
        AsyncMock(
            return_value={
                "refresh_token": "refresh-new",
                "access_token": "access-new",
                "scope": scopes,
                "id_token": _unsigned_id_token({"tid": "tenant-1", "oid": object_id}),
            }
        ),
    )
    promote = AsyncMock()
    monkeypatch.setattr(microsoft_oauth_routes.microsoft_oauth_service, "promote_pending_credential", promote)

    with pytest.raises(HTTPException) as rejected:
        await microsoft_oauth_routes.microsoft_oauth_callback(
            CreateMicrosoftOAuthCallbackRequest(code="code", state="state"),
            SimpleNamespace(organization_id="org_1"),
            "user-1",
        )

    assert rejected.value.status_code == 409
    promote.assert_not_awaited()


@pytest.mark.parametrize(
    ("graph_email", "claim_email", "expected_email"),
    [
        ("Mailbox@Example.Test", "upn@example.test", "mailbox@example.test"),
        (None, "Claim@Example.Test", "claim@example.test"),
    ],
)
@pytest.mark.asyncio
async def test_microsoft_oauth_callback_prefers_graph_mail_then_falls_back_to_claim(
    monkeypatch: pytest.MonkeyPatch,
    graph_email: str | None,
    claim_email: str,
    expected_email: str,
) -> None:
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    credential = MicrosoftOAuthCredentialBase(
        id="msoac_1",
        organization_id="org_1",
        credential_name="Default",
        state="active",
        scopes_requested=["Mail.Read"],
        scopes_granted=["Mail.Read"],
        email_address="old@example.test",
        created_at=now,
        modified_at=now,
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "load_pending_consent_context",
        AsyncMock(
            return_value=PendingConsentContext(
                credential_id=credential.id,
                consent_redirect_uri="https://app/cb",
                consent_code_verifier="verifier",
                scopes_requested=["Mail.Read", "offline_access"],
            )
        ),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "exchange_code_for_tokens",
        AsyncMock(
            return_value={
                "refresh_token": "refresh-token",
                "access_token": "access-token",
                "scope": "Mail.Read offline_access",
                "id_token": "id-token",
            }
        ),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "promote_pending_credential",
        AsyncMock(return_value=credential),
    )
    email_from_id_token = MagicMock(return_value=claim_email)
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "email_from_id_token",
        email_from_id_token,
    )
    fetch_primary_account_email = AsyncMock(return_value=graph_email)
    monkeypatch.setattr(
        microsoft_oauth_routes.outlook,
        "fetch_primary_account_email",
        fetch_primary_account_email,
    )
    update_email_address = AsyncMock(return_value=True)
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "update_email_address",
        update_email_address,
    )

    response = await microsoft_oauth_routes.microsoft_oauth_callback(
        CreateMicrosoftOAuthCallbackRequest(code="code", state="state"),
        SimpleNamespace(organization_id="org_1"),
        "user_1",
    )

    assert response.credential.email_address == expected_email
    fetch_primary_account_email.assert_awaited_once_with(access_token="access-token")
    if graph_email is None:
        email_from_id_token.assert_called_once_with("id-token")
    else:
        email_from_id_token.assert_not_called()
    update_email_address.assert_awaited_once_with(
        organization_id="org_1",
        credential_id="msoac_1",
        email_address=expected_email,
        only_if_null=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 408, 429, 503])
async def test_microsoft_oauth_callback_preserves_email_on_transient_graph_failure(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    credential = MicrosoftOAuthCredentialBase(
        id="msoac_1",
        organization_id="org_1",
        credential_name="Default",
        state="active",
        scopes_requested=["Mail.Read"],
        scopes_granted=["Mail.Read"],
        email_address="correct@example.test",
        created_at=now,
        modified_at=now,
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "load_pending_consent_context",
        AsyncMock(
            return_value=PendingConsentContext(
                credential_id=credential.id,
                consent_redirect_uri="https://app/cb",
                consent_code_verifier="verifier",
                scopes_requested=["Mail.Read", "offline_access"],
            )
        ),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "exchange_code_for_tokens",
        AsyncMock(
            return_value={
                "refresh_token": "refresh-token",
                "access_token": "access-token",
                "scope": "Mail.Read offline_access",
                "id_token": "id-token",
            }
        ),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "promote_pending_credential",
        AsyncMock(return_value=credential),
    )
    email_from_id_token = MagicMock(return_value="upn@example.test")
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "email_from_id_token",
        email_from_id_token,
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.outlook,
        "fetch_primary_account_email",
        AsyncMock(
            side_effect=microsoft_oauth_routes.outlook.OutlookAPIError(
                status=status,
                code="upstream_unavailable",
                message="temporary failure",
            )
        ),
    )
    update_email_address = AsyncMock(return_value=True)
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "update_email_address",
        update_email_address,
    )

    response = await microsoft_oauth_routes.microsoft_oauth_callback(
        CreateMicrosoftOAuthCallbackRequest(code="code", state="state"),
        SimpleNamespace(organization_id="org_1"),
        "user_1",
    )

    assert response.credential.email_address == "correct@example.test"
    email_from_id_token.assert_not_called()
    update_email_address.assert_not_awaited()


@pytest.mark.asyncio
async def test_microsoft_oauth_callback_falls_back_to_claim_on_non_transient_graph_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    credential = MicrosoftOAuthCredentialBase(
        id="msoac_1",
        organization_id="org_1",
        credential_name="Default",
        state="active",
        scopes_requested=["Mail.Read"],
        scopes_granted=["Mail.Read"],
        email_address=None,
        created_at=now,
        modified_at=now,
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "load_pending_consent_context",
        AsyncMock(
            return_value=PendingConsentContext(
                credential_id=credential.id,
                consent_redirect_uri="https://app/cb",
                consent_code_verifier="verifier",
                scopes_requested=["Mail.Read", "offline_access"],
            )
        ),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "exchange_code_for_tokens",
        AsyncMock(
            return_value={
                "refresh_token": "refresh-token",
                "access_token": "access-token",
                "scope": "Mail.Read offline_access",
                "id_token": "id-token",
            }
        ),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "promote_pending_credential",
        AsyncMock(return_value=credential),
    )
    email_from_id_token = MagicMock(return_value="Claim@Example.Test")
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "email_from_id_token",
        email_from_id_token,
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.outlook,
        "fetch_primary_account_email",
        AsyncMock(
            side_effect=microsoft_oauth_routes.outlook.OutlookAPIError(
                status=403,
                code="mailbox_not_enabled",
                message="mailbox unavailable",
            )
        ),
    )
    update_email_address = AsyncMock(return_value=True)
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "update_email_address",
        update_email_address,
    )

    response = await microsoft_oauth_routes.microsoft_oauth_callback(
        CreateMicrosoftOAuthCallbackRequest(code="code", state="state"),
        SimpleNamespace(organization_id="org_1"),
        "user_1",
    )

    assert response.credential.email_address == "claim@example.test"
    email_from_id_token.assert_called_once_with("id-token")
    update_email_address.assert_awaited_once_with(
        organization_id="org_1",
        credential_id="msoac_1",
        email_address="claim@example.test",
        only_if_null=False,
    )


@pytest.mark.asyncio
async def test_fetch_primary_account_email_raises_transport_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("connection failed", request=request)

    monkeypatch.setattr(microsoft_oauth_routes.outlook.asyncio, "sleep", AsyncMock())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(microsoft_oauth_routes.outlook.OutlookAPIError) as exc_info:
            await microsoft_oauth_routes.outlook.fetch_primary_account_email(
                access_token="access-token",
                client=client,
            )

    assert exc_info.value.status == 503
    assert exc_info.value.code == "upstream_unavailable"
    assert attempts == 3


@pytest.mark.parametrize("status", [400, 429, 503])
@pytest.mark.asyncio
async def test_fetch_primary_account_email_raises_graph_errors(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
) -> None:
    monkeypatch.setattr(
        microsoft_oauth_routes.outlook,
        "_get_json",
        AsyncMock(
            side_effect=microsoft_oauth_routes.outlook.OutlookAPIError(
                status=status,
                code="temporary",
                message="temporary failure",
            )
        ),
    )

    with pytest.raises(microsoft_oauth_routes.outlook.OutlookAPIError):
        await microsoft_oauth_routes.outlook.fetch_primary_account_email(
            access_token="access-token",
            client=AsyncMock(),
        )


@pytest.mark.asyncio
async def test_fetch_primary_account_email_does_not_fall_back_to_upn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    get_json = AsyncMock(
        return_value={
            "mail": None,
            "userPrincipalName": "upn@example.test",
        }
    )
    monkeypatch.setattr(microsoft_oauth_routes.outlook, "_get_json", get_json)

    result = await microsoft_oauth_routes.outlook.fetch_primary_account_email(
        access_token="access-token",
        client=AsyncMock(),
    )

    assert result is None
    assert get_json.await_args is not None
    assert get_json.await_args.kwargs["params"] == {"$select": "mail"}


@pytest.mark.asyncio
async def test_microsoft_email_backfill_randomizes_candidates_and_uses_null_guard(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    credentials = [
        MicrosoftOAuthCredentialBase(
            id=f"msoac_{index}",
            organization_id="org_1",
            credential_name="Default",
            state="active",
            scopes_requested=["Mail.Read"],
            scopes_granted=["Mail.Read"],
            created_at=now,
            modified_at=now,
        )
        for index in range(5)
    ]
    selected = [credentials[3], credentials[1], credentials[4]]
    sample = MagicMock(return_value=selected)
    monkeypatch.setattr(microsoft_oauth_routes, "_EMAIL_BACKFILL_FAILURES", {})
    monkeypatch.setattr(microsoft_oauth_routes.random, "sample", sample)
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "load_credential_secrets",
        AsyncMock(side_effect=lambda **kwargs: kwargs["credential_id"]),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "refresh_and_rotate",
        AsyncMock(
            side_effect=lambda *, organization_id, credential_id, credential_secrets: f"token-{credential_secrets}"
        ),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.outlook,
        "fetch_primary_account_email",
        AsyncMock(side_effect=lambda access_token: f"{access_token}@Example.Test"),
    )
    update_email_address = AsyncMock(side_effect=[True, False, True])
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "update_email_address",
        update_email_address,
    )

    await microsoft_oauth_routes._backfill_microsoft_email_addresses(
        organization_id="org_1",
        credentials=credentials,
    )

    sample.assert_called_once_with(credentials, k=3)
    assert [awaited.kwargs["credential_id"] for awaited in update_email_address.await_args_list] == [
        credential.id for credential in selected
    ]
    assert all(awaited.kwargs["only_if_null"] is True for awaited in update_email_address.await_args_list)
    assert selected[0].email_address == "token-msoac_3@example.test"
    assert selected[1].email_address is None
    assert selected[2].email_address == "token-msoac_4@example.test"
    assert microsoft_oauth_routes._EMAIL_BACKFILL_FAILURES == {}

    api = FastAPI()
    api.include_router(microsoft_oauth_routes.microsoft_oauth_router, prefix="/microsoft")
    organization = Organization(organization_id="org_1", organization_name="Example", created_at=now, modified_at=now)
    api.dependency_overrides[microsoft_oauth_routes.org_auth_service.get_current_org_for_credential_routes] = lambda: (
        organization
    )
    api.dependency_overrides[microsoft_oauth_routes.org_auth_service.get_current_user_id_or_none] = lambda: "user_1"
    no_grant = credentials[0].model_copy(update={"id": "msoac_no", "scopes_granted": ["User.Read"]})
    unknown = credentials[0].model_copy(update={"id": "msoac_unknown", "scopes_granted": []})
    engine = sqlite_engine_factory()
    repo = MicrosoftOAuthRepository(BaseAlchemyDB(engine).Session, debug_enabled=False)
    async with engine.begin() as connection:
        await connection.execute(
            MicrosoftOAuthCredentialModel.__table__.insert(),
            [
                {
                    "id": credential_id,
                    "organization_id": org_id,
                    "credential_name": "Default",
                    "state": "active",
                    "initiating_user_id": owner,
                    "created_at": now,
                    "modified_at": now,
                }
                for credential_id, org_id, owner in (
                    (credentials[0].id, "org_1", "user_1"),
                    (no_grant.id, "org_1", "user_2"),
                    (unknown.id, "org_1", None),
                    ("different-org", "org_2", "user_1"),
                )
            ],
        )
    monkeypatch.setattr(microsoft_oauth_routes.app, "DATABASE", SimpleNamespace(microsoft_oauth=repo))
    from skyvern.forge.agent_functions import AgentFunction

    monkeypatch.setattr(microsoft_oauth_routes.app, "AGENT_FUNCTION", AgentFunction())
    assert await repo.outlook_send_visible_owners("org_1", "user_1") == {
        credentials[0].id: True,
        unknown.id: False,
    }
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "get_visible_credentials_for_org",
        AsyncMock(return_value=[credentials[0], no_grant, unknown]),
    )
    run_settings = SettingsManager.get_settings().model_copy()
    monkeypatch.setattr(SettingsManager, "get_settings", staticmethod(lambda: run_settings))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://test") as client:
        monkeypatch.setattr(microsoft_oauth_routes.settings, "WORKFLOW_INTEGRATION_UPDATES_ENABLED", False)
        monkeypatch.setattr(run_settings, "WORKFLOW_INTEGRATION_UPDATES_ENABLED", False)
        disabled = await client.get("/microsoft/oauth/credentials")
        assert disabled.status_code == 200
        assert "action_fit" not in disabled.json()
        disabled_send = await client.get("/microsoft/oauth/credentials?outlook_send_only=true")
        assert disabled_send.json() == disabled.json()
        monkeypatch.setattr(microsoft_oauth_routes.settings, "WORKFLOW_INTEGRATION_UPDATES_ENABLED", True)
        monkeypatch.setattr(run_settings, "WORKFLOW_INTEGRATION_UPDATES_ENABLED", True)
        enabled = await client.get("/microsoft/oauth/credentials")
        assert enabled.status_code == 200
        body = enabled.json()
        fits = body.pop("action_fit")
        assert body == disabled.json()
        assert fits[credentials[0].id]["outlook.read_inbox"] == "yes"
        assert fits[no_grant.id]["outlook.read_inbox"] == "no"
        assert fits[unknown.id]["outlook.read_inbox"] == "unknown"
        self_hosted_send = await client.get("/microsoft/oauth/credentials?outlook_send_only=true")
        assert self_hosted_send.json() == enabled.json()
        monkeypatch.setattr(
            microsoft_oauth_routes.app.AGENT_FUNCTION,
            "outlook_send_visible_owners",
            repo.outlook_send_visible_owners,
        )
        send = await client.get("/microsoft/oauth/credentials?outlook_send_only=true")
        assert send.status_code == 200
        assert [(item["id"], item["state"]) for item in send.json()["credentials"]] == [
            (credentials[0].id, "active"),
            (unknown.id, "error"),
        ]
        monkeypatch.setattr(microsoft_oauth_routes.settings, "WORKFLOW_INTEGRATION_UPDATES_ENABLED", False)
        overridden = await client.get("/microsoft/oauth/credentials?outlook_send_only=true")
        assert [(item["id"], item["state"]) for item in overridden.json()["credentials"]] == [
            (credentials[0].id, "active"),
            (unknown.id, "error"),
        ]


@pytest.mark.asyncio
async def test_microsoft_email_backfill_does_not_retry_failed_resolution_within_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    credential = MicrosoftOAuthCredentialBase(
        id="msoac_failed",
        organization_id="org_1",
        credential_name="Default",
        state="active",
        scopes_requested=["Mail.Read"],
        scopes_granted=["Mail.Read"],
        created_at=now,
        modified_at=now,
    )
    monkeypatch.setattr(microsoft_oauth_routes, "_EMAIL_BACKFILL_FAILURES", {})
    monotonic_time = [100.0]
    monkeypatch.setattr(microsoft_oauth_routes.time, "monotonic", lambda: monotonic_time[0])
    load_secrets = AsyncMock(return_value="secrets")
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "load_credential_secrets",
        load_secrets,
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "refresh_and_rotate",
        AsyncMock(return_value="access-token"),
    )
    monkeypatch.setattr(
        microsoft_oauth_routes.outlook,
        "fetch_primary_account_email",
        AsyncMock(return_value=None),
    )

    await microsoft_oauth_routes._backfill_microsoft_email_addresses(
        organization_id="org_1",
        credentials=[credential],
    )
    await microsoft_oauth_routes._backfill_microsoft_email_addresses(
        organization_id="org_1",
        credentials=[credential],
    )

    load_secrets.assert_awaited_once()

    monotonic_time[0] = 3701.0
    await microsoft_oauth_routes._backfill_microsoft_email_addresses(
        organization_id="org_1",
        credentials=[credential],
    )

    assert load_secrets.await_count == 2


@pytest.mark.asyncio
async def test_microsoft_email_backfill_caches_cancelled_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    credential = MicrosoftOAuthCredentialBase(
        id="msoac_slow",
        organization_id="org_1",
        credential_name="Default",
        state="active",
        scopes_requested=["Mail.Read"],
        scopes_granted=["Mail.Read"],
        created_at=now,
        modified_at=now,
    )
    monkeypatch.setattr(microsoft_oauth_routes, "_EMAIL_BACKFILL_FAILURES", {})
    load_secrets = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(
        microsoft_oauth_routes.microsoft_oauth_service,
        "load_credential_secrets",
        load_secrets,
    )

    with pytest.raises(asyncio.CancelledError):
        await microsoft_oauth_routes._backfill_microsoft_email_addresses(
            organization_id="org_1",
            credentials=[credential],
        )
    await microsoft_oauth_routes._backfill_microsoft_email_addresses(
        organization_id="org_1",
        credentials=[credential],
    )

    load_secrets.assert_awaited_once()


@pytest.mark.asyncio
async def test_microsoft_oauth_callback_rejects_state_redeemed_by_another_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A consent challenge is redeemable only by the caller that started it."""
    rows: dict[str, dict[str, Any]] = {}

    async def insert_pending_credential(**kwargs: Any) -> SimpleNamespace:
        rows[kwargs["consent_nonce"]] = kwargs
        return SimpleNamespace(id=kwargs["credential_id"])

    async def load_pending_by_nonce(organization_id: str, nonce: str, **_: Any) -> Any:
        row = rows.get(nonce)
        if row is None or row["organization_id"] != organization_id:
            return None
        return PendingConsentContext(
            credential_id=row["credential_id"],
            consent_redirect_uri=row["consent_redirect_uri"],
            consent_code_verifier=row["consent_code_verifier"],
            scopes_requested=row["scopes_requested"],
        )

    monkeypatch.setattr(microsoft_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(microsoft_oauth_service.settings, "MICROSOFT_OAUTH_CLIENT_SECRET", "csecret", raising=False)
    monkeypatch.setattr(
        microsoft_oauth_service.settings,
        "MICROSOFT_OAUTH_REDIRECT_URIS",
        ["https://app/settings/microsoft/callback", "https://app/cb"],
        raising=False,
    )
    monkeypatch.setattr(
        microsoft_oauth_service.app,
        "DATABASE",
        SimpleNamespace(
            microsoft_oauth=SimpleNamespace(
                insert_pending_credential=insert_pending_credential,
                load_pending_by_nonce=load_pending_by_nonce,
            )
        ),
        raising=False,
    )
    exchange_mock = AsyncMock()
    monkeypatch.setattr(microsoft_oauth_routes.microsoft_oauth_service, "exchange_code_for_tokens", exchange_mock)

    start = await microsoft_oauth_service.start_authorization(
        organization_id="org_1",
        redirect_uri="https://app/cb",
        initiator_id="user_initiator",
    )

    with pytest.raises(HTTPException) as exc_info:
        await microsoft_oauth_routes.microsoft_oauth_callback(
            CreateMicrosoftOAuthCallbackRequest(code="code", state=start.state),
            SimpleNamespace(organization_id="org_1"),
            "user_other",
        )

    assert exc_info.value.status_code == 400
    # Reject before spending the one-time authorization code.
    exchange_mock.assert_not_awaited()
    # The challenge stays redeemable by the caller that started it.
    assert len(rows) == 1

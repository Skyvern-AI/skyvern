"""Tests that update_credential() accepts user_context and save_browser_session_intent
on CredentialRepository."""

import asyncio
import errno
import os
from contextlib import AsyncExitStack
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import BackgroundTasks, HTTPException
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine

from skyvern.config import settings
from skyvern.forge import app as forge_app
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.forge_app import ForgeApp
from skyvern.forge.sdk.artifact.storage.base import BrowserProfileSnapshot
from skyvern.forge.sdk.credential_site_policy import MAX_EXTRA_SITE_URLS, MAX_SITE_URL_LENGTH
from skyvern.forge.sdk.db.agent_db import AgentDB
from skyvern.forge.sdk.db.exceptions import CredentialSitesChangedError
from skyvern.forge.sdk.db.repositories.browser_sessions import BrowserSessionsRepository
from skyvern.forge.sdk.db.repositories.credentials import CredentialRepository
from skyvern.forge.sdk.executor import background_task_executor
from skyvern.forge.sdk.executor.async_executor import CredentialProfileCreation
from skyvern.forge.sdk.routes import credentials as credentials_routes
from skyvern.forge.sdk.schemas.credentials import (
    CreateCredentialRequest,
    Credential,
    CredentialItem,
    CredentialType,
    CredentialVaultType,
    NonEmptyCreditCardCredential,
    NonEmptyPasswordCredential,
    PasswordCredential,
)
from skyvern.forge.sdk.schemas.credentials import TestLoginRequest as LoginTestRequest
from skyvern.forge.sdk.schemas.credentials import (
    TotpType,
    UpdateCredentialRequest,
)
from skyvern.forge.sdk.services.credential import credential_creation_service
from skyvern.forge.sdk.services.credential.credential_vault_service import CredentialVaultService
from skyvern.forge.sdk.services.credential.skyvern_credential_vault_service import SkyvernCredentialVaultService
from skyvern.forge.sdk.workflow.models.credential_release import normalize_extra_site_urls
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunStatus
from skyvern.schemas.proxy_pinning import apply_proxy_pin_update as _apply_proxy_pin_update
from skyvern.schemas.proxy_pinning import (
    generate_proxy_session_id,
    is_proxy_session_id,
)
from skyvern.schemas.runs import ProxyLocation
from skyvern.webeye.browser_artifacts import BrowserArtifacts, CredentialProfileFinalizer
from tests.unit.conftest import MockAsyncSessionCtx, make_mock_session
from tests.unit.credential_profile_save import make_credential_profile_run
from tests.unit.scoped_asyncio import ScopedAsyncio


def _make_credential_repo(mock_credential: MagicMock) -> CredentialRepository:
    mock_session = make_mock_session(mock_credential)
    return CredentialRepository(session_factory=lambda: MockAsyncSessionCtx(mock_session))


def _make_browser_sessions_repo(mock_browser_profile: MagicMock) -> BrowserSessionsRepository:
    mock_session = make_mock_session(mock_browser_profile)
    return BrowserSessionsRepository(session_factory=lambda: MockAsyncSessionCtx(mock_session))


def _make_password_credential(**overrides: object) -> Credential:
    defaults: dict[str, object] = {
        "credential_id": "cred_123",
        "organization_id": "org_123",
        "name": "test",
        "vault_type": CredentialVaultType.AZURE_VAULT,
        "item_id": "item_123",
        "credential_type": CredentialType.PASSWORD,
        "username": "user@example.com",
        "totp_type": TotpType.NONE,
        "totp_identifier": None,
        "card_last4": None,
        "card_brand": None,
        "secret_label": None,
        "browser_profile_id": None,
        "auto_profile_disabled": None,
        "tested_url": None,
        "user_context": None,
        "save_browser_session_intent": False,
        "folder_id": None,
        "proxy_location": None,
        "proxy_session_id": None,
        "created_at": datetime(2026, 1, 1),
        "modified_at": datetime(2026, 1, 1),
        "deleted_at": None,
    }
    defaults.update(overrides)
    return Credential(**defaults)


# --- CredentialRepository tests ---


@pytest.mark.asyncio
async def test_credential_vault_service_create_db_credential_passes_proxy_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_credential = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(forge_app.DATABASE.credentials, "create_credential", create_credential)

    data = CreateCredentialRequest(
        name="test",
        credential_type=CredentialType.PASSWORD,
        credential={"username": "user@example.com", "password": "pw"},
        proxy_location=ProxyLocation.RESIDENTIAL_ISP,
        tested_url="https://example.com/login",
    )

    await CredentialVaultService._create_db_credential(
        organization_id="org_123",
        data=data,
        item_id="item_123",
        vault_type=CredentialVaultType.AZURE_VAULT,
    )

    create_credential.assert_awaited_once()
    assert create_credential.await_args.kwargs["proxy_location"] == ProxyLocation.RESIDENTIAL_ISP
    assert create_credential.await_args.kwargs["proxy_session_id"] is None
    assert create_credential.await_args.kwargs["tested_url"] == "https://example.com/login"


@pytest.mark.asyncio
async def test_create_credential_response_includes_generated_proxy_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    proxy_session_id = generate_proxy_session_id("cred_123")
    stored_credential = _make_password_credential(
        proxy_location=ProxyLocation.RESIDENTIAL_ISP,
        proxy_session_id=proxy_session_id,
        tested_url="https://example.com/login",
        totp_type=TotpType.AUTHENTICATOR,
    )
    vault_service = SimpleNamespace(create_credential=AsyncMock(return_value=stored_credential))
    monkeypatch.setattr(
        credential_creation_service, "get_credential_vault_service", AsyncMock(return_value=vault_service)
    )

    data = CreateCredentialRequest(
        name="test",
        credential_type=CredentialType.PASSWORD,
        credential={"username": "user@example.com", "password": "pw"},
        proxy_location=ProxyLocation.RESIDENTIAL_ISP,
    )

    response = await credentials_routes.create_credential(
        background_tasks=BackgroundTasks(),
        data=data,
        current_org=SimpleNamespace(organization_id="org_123"),
    )

    assert response.proxy_location == ProxyLocation.RESIDENTIAL_ISP
    assert response.proxy_session_id == proxy_session_id
    assert response.tested_url == "https://example.com/login"
    assert response.credential.totp_type == TotpType.AUTHENTICATOR


@pytest.mark.asyncio
async def test_credential_vault_service_update_db_credential_persists_tested_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update_credential = AsyncMock(return_value=MagicMock())
    update_credential_vault_data = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential_vault_data", update_credential_vault_data)

    data = CreateCredentialRequest(
        name="test",
        credential_type=CredentialType.PASSWORD,
        credential={"username": "user@example.com", "password": "pw"},
        tested_url="https://example.com/login",
    )
    credential = SimpleNamespace(credential_id="cred_123", organization_id="org_123")
    await CredentialVaultService._update_db_credential(credential=credential, data=data, item_id="item_123")

    update_credential.assert_not_awaited()
    update_credential_vault_data.assert_awaited_once()
    assert update_credential_vault_data.await_args.kwargs["tested_url"] == "https://example.com/login"


@pytest.mark.asyncio
async def test_credential_vault_service_update_db_credential_skips_tested_url_when_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update_credential = AsyncMock(return_value=MagicMock())
    update_credential_vault_data = AsyncMock(return_value=MagicMock())
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential_vault_data", update_credential_vault_data)

    data = CreateCredentialRequest(
        name="test",
        credential_type=CredentialType.PASSWORD,
        credential={"username": "user@example.com", "password": "pw"},
        tested_url=None,
    )
    credential = SimpleNamespace(credential_id="cred_123", organization_id="org_123")
    await CredentialVaultService._update_db_credential(credential=credential, data=data, item_id="item_123")

    update_credential.assert_not_awaited()
    update_credential_vault_data.assert_awaited_once()
    assert update_credential_vault_data.await_args.kwargs["tested_url"] is None


@pytest.mark.asyncio
async def test_create_credential_then_get_credential_returns_tested_url(monkeypatch: pytest.MonkeyPatch) -> None:
    stored_credential = _make_password_credential(tested_url="https://example.com/login")
    vault_service = SimpleNamespace(create_credential=AsyncMock(return_value=stored_credential))
    monkeypatch.setattr(
        credential_creation_service, "get_credential_vault_service", AsyncMock(return_value=vault_service)
    )
    monkeypatch.setattr(
        forge_app.DATABASE.credentials,
        "get_credential",
        AsyncMock(return_value=stored_credential),
    )

    create_data = CreateCredentialRequest(
        name="test",
        credential_type=CredentialType.PASSWORD,
        credential={"username": "user@example.com", "password": "pw"},
        tested_url="https://example.com/login",
    )
    create_response = await credentials_routes.create_credential(
        background_tasks=BackgroundTasks(),
        data=create_data,
        current_org=SimpleNamespace(organization_id="org_123"),
    )
    get_response = await credentials_routes.get_credential(
        credential_id="cred_123",
        current_org=SimpleNamespace(organization_id="org_123"),
    )

    assert create_response.tested_url == "https://example.com/login"
    assert get_response.tested_url == "https://example.com/login"


@pytest.mark.asyncio
async def test_repo_create_credential_clears_incompatible_proxy_pin() -> None:
    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.flush = AsyncMock()
    mock_session.commit = AsyncMock()
    mock_session.refresh = AsyncMock()
    repo = CredentialRepository(session_factory=lambda: MockAsyncSessionCtx(mock_session))

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.create_credential(
            organization_id="org_123",
            name="test",
            vault_type=CredentialVaultType.AZURE_VAULT,
            item_id="item_123",
            credential_type=CredentialType.PASSWORD,
            username="user@example.com",
            totp_type="none",
            card_last4=None,
            card_brand=None,
            proxy_location=ProxyLocation.NONE,
            proxy_session_id="abc1234567",
        )

    stored_credential = mock_session.add.call_args.args[0]
    assert stored_credential.proxy_location == ProxyLocation.NONE.value
    assert stored_credential.proxy_session_id is None


@pytest.mark.asyncio
async def test_repo_create_credential_persists_tested_url() -> None:
    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.flush = AsyncMock()
    mock_session.commit = AsyncMock()
    mock_session.refresh = AsyncMock()
    repo = CredentialRepository(session_factory=lambda: MockAsyncSessionCtx(mock_session))

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.create_credential(
            organization_id="org_123",
            name="test",
            vault_type=CredentialVaultType.AZURE_VAULT,
            item_id="item_123",
            credential_type=CredentialType.PASSWORD,
            username="user@example.com",
            totp_type="none",
            card_last4=None,
            card_brand=None,
            tested_url="https://example.com/login",
        )

    stored_credential = mock_session.add.call_args.args[0]
    assert stored_credential.tested_url == "https://example.com/login"


@pytest.mark.asyncio
async def test_repo_update_credential_accepts_user_context() -> None:
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.user_context = None
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            user_context="Click SSO button first",
        )

    assert mock_credential.user_context == "Click SSO button first"


@pytest.mark.asyncio
async def test_repo_update_credential_accepts_save_browser_session_intent() -> None:
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.save_browser_session_intent = False
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            save_browser_session_intent=True,
        )

    assert mock_credential.save_browser_session_intent is True


@pytest.mark.asyncio
async def test_repo_update_credential_accepts_auto_profile_disabled() -> None:
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.auto_profile_disabled = False
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            auto_profile_disabled=True,
        )

    assert mock_credential.auto_profile_disabled is True


@pytest.mark.asyncio
async def test_repo_update_credential_accepts_tested_url() -> None:
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.tested_url = None
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            tested_url="https://example.com/login",
        )

    assert mock_credential.tested_url == "https://example.com/login"


@pytest.mark.asyncio
async def test_repo_update_credential_unset_params_not_applied() -> None:
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.user_context = "existing"
    mock_credential.save_browser_session_intent = True
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
        )

    assert mock_credential.user_context == "existing"
    assert mock_credential.save_browser_session_intent is True


@pytest.mark.asyncio
async def test_repo_update_credential_explicit_null_browser_profile_id_unlinks() -> None:
    # SKY-12724 item 1: choosing Auto sends browser_profile_id=null, which must unlink the profile.
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.browser_profile_id = "bp_existing"
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            browser_profile_id=None,
        )

    assert mock_credential.browser_profile_id is None


@pytest.mark.asyncio
async def test_repo_update_credential_omitted_browser_profile_id_untouched() -> None:
    # Omitting browser_profile_id (a rename, a pin change) must leave the existing link intact.
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.browser_profile_id = "bp_existing"
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            name="renamed",
        )

    assert mock_credential.browser_profile_id == "bp_existing"


@pytest.mark.asyncio
async def test_repo_update_credential_tested_url_none_preserves_existing_value() -> None:
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.tested_url = "https://example.com/existing"
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            tested_url=None,
        )

    assert mock_credential.tested_url == "https://example.com/existing"


@pytest.mark.asyncio
async def test_route_pin_only_update_does_not_pass_browser_profile_id(monkeypatch: pytest.MonkeyPatch) -> None:
    # SKY-12724 regression (Codex): a pin-only POST /credentials/{id}/update must NOT pass
    # browser_profile_id (its omitted default None) into the repo, which would unlink the saved profile.
    existing = SimpleNamespace(
        vault_type=CredentialVaultType.BITWARDEN,
        item_id="item_1",
        organization_id="o_test",
        browser_profile_id="bp_existing",
        credential_id="cred_1",
    )
    conflict = AsyncMock(return_value=existing)
    vault_service = SimpleNamespace(update_credential=AsyncMock(return_value=existing))
    fake_app = SimpleNamespace(
        DATABASE=SimpleNamespace(credentials=SimpleNamespace(get_credential=AsyncMock(return_value=existing))),
        CREDENTIAL_VAULT_SERVICES={CredentialVaultType.BITWARDEN: vault_service},
        AGENT_FUNCTION=AgentFunction(),
    )
    monkeypatch.setattr(credentials_routes, "app", fake_app)
    monkeypatch.setattr(credentials_routes, "_update_credential_or_profile_conflict", conflict)
    monkeypatch.setattr(credentials_routes, "_clear_cached_totp_code_preview", lambda **kwargs: None)
    monkeypatch.setattr(credentials_routes, "_normalize_authenticator_totp_for_organization_or_raise", AsyncMock())
    monkeypatch.setattr(credentials_routes, "_convert_to_response", lambda c: c)

    req = CreateCredentialRequest(
        name="c",
        credential_type=CredentialType.PASSWORD,
        credential={"username": "u@e.com", "password": "pw"},
        pin_saved_session_ip=True,
    )
    await credentials_routes.update_credential(
        background_tasks=BackgroundTasks(),
        credential_id="cred_1",
        data=req,
        current_org=SimpleNamespace(organization_id="o_test"),  # type: ignore[arg-type]
    )

    conflict.assert_awaited_once()
    assert "browser_profile_id" not in conflict.await_args.kwargs
    assert conflict.await_args.kwargs["pin_saved_session_ip"] is True


@pytest.mark.asyncio
async def test_repo_update_credential_generates_proxy_session_id_for_proxy_location() -> None:
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.proxy_location = None
    mock_credential.proxy_session_id = None
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            proxy_location=ProxyLocation.RESIDENTIAL_ISP,
        )

    assert mock_credential.proxy_location == ProxyLocation.RESIDENTIAL_ISP.value
    assert mock_credential.proxy_session_id is not None
    assert is_proxy_session_id(mock_credential.proxy_session_id)


@pytest.mark.asyncio
async def test_repo_update_credential_rotates_proxy_session_id_when_requested() -> None:
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.proxy_location = ProxyLocation.RESIDENTIAL_ISP.value
    mock_credential.proxy_session_id = "existing-pin"
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            proxy_location=ProxyLocation.RESIDENTIAL_ISP,
            rotate_proxy_session_id=True,
        )

    assert mock_credential.proxy_location == ProxyLocation.RESIDENTIAL_ISP.value
    assert mock_credential.proxy_session_id is not None
    assert mock_credential.proxy_session_id != "existing-pin"
    assert is_proxy_session_id(mock_credential.proxy_session_id)


@pytest.mark.asyncio
async def test_repo_update_credential_vault_data_persists_proxy_pin() -> None:
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.proxy_location = None
    mock_credential.proxy_session_id = None
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential_vault_data(
            credential_id="cred_123",
            organization_id="org_123",
            item_id="item_123",
            name="test",
            credential_type="password",
            proxy_location=ProxyLocation.RESIDENTIAL_ISP,
        )

    assert mock_credential.proxy_location == ProxyLocation.RESIDENTIAL_ISP.value
    assert mock_credential.proxy_session_id is not None
    assert is_proxy_session_id(mock_credential.proxy_session_id)


@pytest.mark.asyncio
async def test_repo_update_credential_vault_data_writes_tested_url_only_when_provided() -> None:
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.tested_url = "https://old.example.com/login"
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential_vault_data(
            credential_id="cred_123",
            organization_id="org_123",
            item_id="item_123",
            name="test",
            credential_type="password",
        )
        assert mock_credential.tested_url == "https://old.example.com/login"

        await repo.update_credential_vault_data(
            credential_id="cred_123",
            organization_id="org_123",
            item_id="item_123",
            name="test",
            credential_type="password",
            tested_url="https://new.example.com/login",
        )
        assert mock_credential.tested_url == "https://new.example.com/login"


@pytest.mark.asyncio
async def test_repo_update_credential_preserves_existing_proxy_pin_on_resave() -> None:
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.proxy_location = ProxyLocation.RESIDENTIAL_ISP.value
    mock_credential.proxy_session_id = "support-shared-login@example.com"
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            proxy_location=ProxyLocation.RESIDENTIAL_ISP,
        )

    assert mock_credential.proxy_location == ProxyLocation.RESIDENTIAL_ISP.value
    assert mock_credential.proxy_session_id == "support-shared-login@example.com"


@pytest.mark.asyncio
async def test_repo_update_credential_explicit_null_session_id_clears_location() -> None:
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.proxy_location = ProxyLocation.RESIDENTIAL_ISP.value
    mock_credential.proxy_session_id = "abc1234567"
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            proxy_session_id=None,
        )

    assert mock_credential.proxy_location is None
    assert mock_credential.proxy_session_id is None


@pytest.mark.asyncio
async def test_repo_update_credential_non_isp_location_clears_stale_proxy_pin() -> None:
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.proxy_location = ProxyLocation.RESIDENTIAL_ISP.value
    mock_credential.proxy_session_id = "abc1234567"
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            proxy_location=ProxyLocation.RESIDENTIAL,
        )

    assert mock_credential.proxy_location == ProxyLocation.RESIDENTIAL.value
    assert mock_credential.proxy_session_id is None


@pytest.mark.asyncio
async def test_repo_update_browser_profile_preserves_existing_proxy_pin_on_resave() -> None:
    mock_profile = MagicMock()
    mock_profile.name = "Profile"
    mock_profile.proxy_location = ProxyLocation.RESIDENTIAL_ISP.value
    mock_profile.proxy_session_id = "support-shared-login@example.com"
    repo = _make_browser_sessions_repo(mock_profile)

    with patch("skyvern.forge.sdk.schemas.browser_profiles.BrowserProfile.model_validate", return_value=MagicMock()):
        await repo.update_browser_profile(
            profile_id="bp_123",
            organization_id="org_123",
            proxy_location=ProxyLocation.RESIDENTIAL_ISP,
        )

    assert mock_profile.proxy_location == ProxyLocation.RESIDENTIAL_ISP.value
    assert mock_profile.proxy_session_id == "support-shared-login@example.com"


@pytest.mark.asyncio
async def test_repo_update_browser_profile_rotates_proxy_session_id_when_requested() -> None:
    mock_profile = MagicMock()
    mock_profile.name = "Profile"
    mock_profile.proxy_location = ProxyLocation.RESIDENTIAL_ISP.value
    mock_profile.proxy_session_id = "existing-pin"
    repo = _make_browser_sessions_repo(mock_profile)

    with patch("skyvern.forge.sdk.schemas.browser_profiles.BrowserProfile.model_validate", return_value=MagicMock()):
        await repo.update_browser_profile(
            profile_id="bp_123",
            organization_id="org_123",
            proxy_location=ProxyLocation.RESIDENTIAL_ISP,
            rotate_proxy_session_id=True,
        )

    assert mock_profile.proxy_location == ProxyLocation.RESIDENTIAL_ISP.value
    assert mock_profile.proxy_session_id is not None
    assert mock_profile.proxy_session_id != "existing-pin"
    assert is_proxy_session_id(mock_profile.proxy_session_id)


@pytest.mark.asyncio
async def test_repo_update_browser_profile_explicit_null_session_id_clears_location() -> None:
    mock_profile = MagicMock()
    mock_profile.name = "Profile"
    mock_profile.proxy_location = ProxyLocation.RESIDENTIAL_ISP.value
    mock_profile.proxy_session_id = "abc1234567"
    repo = _make_browser_sessions_repo(mock_profile)

    with patch("skyvern.forge.sdk.schemas.browser_profiles.BrowserProfile.model_validate", return_value=MagicMock()):
        await repo.update_browser_profile(
            profile_id="bp_123",
            organization_id="org_123",
            proxy_session_id=None,
        )

    assert mock_profile.proxy_location is None
    assert mock_profile.proxy_session_id is None


@pytest.mark.asyncio
async def test_repo_update_browser_profile_non_isp_location_clears_stale_proxy_pin() -> None:
    mock_profile = MagicMock()
    mock_profile.name = "Profile"
    mock_profile.proxy_location = ProxyLocation.RESIDENTIAL_ISP.value
    mock_profile.proxy_session_id = "abc1234567"
    repo = _make_browser_sessions_repo(mock_profile)

    with patch("skyvern.forge.sdk.schemas.browser_profiles.BrowserProfile.model_validate", return_value=MagicMock()):
        await repo.update_browser_profile(
            profile_id="bp_123",
            organization_id="org_123",
            proxy_location=ProxyLocation.RESIDENTIAL,
        )

    assert mock_profile.proxy_location == ProxyLocation.RESIDENTIAL.value
    assert mock_profile.proxy_session_id is None


@pytest.mark.asyncio
async def test_repo_create_browser_profile_clears_incompatible_proxy_pin() -> None:
    mock_session = AsyncMock()
    mock_session.add = MagicMock()
    mock_session.commit = AsyncMock()
    mock_session.refresh = AsyncMock()
    repo = BrowserSessionsRepository(session_factory=lambda: MockAsyncSessionCtx(mock_session))

    with patch("skyvern.forge.sdk.schemas.browser_profiles.BrowserProfile.model_validate", return_value=MagicMock()):
        await repo.create_browser_profile(
            organization_id="org_123",
            name="Profile",
            proxy_location=ProxyLocation.NONE,
            proxy_session_id="abc1234567",
        )

    stored_profile = mock_session.add.call_args.args[0]
    assert stored_profile.proxy_location == ProxyLocation.NONE.value
    assert stored_profile.proxy_session_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("credential_pin", "profile_pin", "expected_events"),
    [
        pytest.param(
            "abc1234567", None, ["store", "update_profile", "mark_verified", "update_credential"], id="new-profile-pin"
        ),
        pytest.param(None, None, ["store", "mark_verified", "update_credential"], id="unpinned-credential"),
        pytest.param(
            "credential-pin", "profile-pin", ["store", "mark_verified", "update_credential"], id="preserve-existing-pin"
        ),
    ],
)
async def test_browser_profile_resave_proxy_pin(
    credential_pin: str | None, profile_pin: str | None, expected_events: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[str] = []

    async def store_browser_profile(**_kwargs: object) -> None:
        events.append("store")

    async def update_browser_profile(**_kwargs: object) -> SimpleNamespace:
        events.append("update_profile")
        return SimpleNamespace()

    async def mark_verified_login(**_kwargs: object) -> None:
        events.append("mark_verified")

    async def update_credential(**_kwargs: object) -> SimpleNamespace:
        events.append("update_credential")
        return SimpleNamespace()

    monkeypatch.setattr(
        forge_app.DATABASE.workflow_runs,
        "get_workflow_run",
        AsyncMock(
            return_value=SimpleNamespace(
                status=WorkflowRunStatus.completed, browser_profile_id=None, browser_sink_profile_id=None
            )
        ),
    )
    monkeypatch.setattr(
        forge_app.STORAGE,
        "retrieve_browser_session_snapshot",
        AsyncMock(return_value=BrowserProfileSnapshot("/tmp/session")),
    )
    monkeypatch.setattr(forge_app.STORAGE, "store_browser_profile", store_browser_profile)
    monkeypatch.setattr(
        forge_app.DATABASE.credentials,
        "get_credential",
        AsyncMock(
            return_value=SimpleNamespace(
                proxy_location=ProxyLocation.RESIDENTIAL_ISP if credential_pin else None,
                proxy_session_id=credential_pin,
            )
        ),
    )
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)
    profile = SimpleNamespace(browser_profile_id="bp_existing")
    if profile_pin is not None:
        profile.proxy_session_id = profile_pin
    monkeypatch.setattr(forge_app.DATABASE.browser_sessions, "get_browser_profile", AsyncMock(return_value=profile))
    monkeypatch.setattr(forge_app.DATABASE.browser_sessions, "update_browser_profile", update_browser_profile)
    monkeypatch.setattr(forge_app.DATABASE.browser_sessions, "mark_verified_login", mark_verified_login)

    await credentials_routes._create_browser_profile_after_workflow(
        credential_id="cred_123",
        workflow_run_id="wr_123",
        workflow_id="wf_123",
        workflow_permanent_id="wp_123",
        organization_id="org_123",
        credential_name="test",
        test_url="https://example.com/login",
        existing_browser_profile_id="bp_existing",
    )

    assert events == expected_events


@pytest.mark.asyncio
@pytest.mark.parametrize("encrypted", [False, True])
async def test_credential_browser_profile_save_reads_managed_profile_blob(
    monkeypatch: pytest.MonkeyPatch, encrypted: bool
) -> None:
    create_browser_profile = AsyncMock(return_value=SimpleNamespace(browser_profile_id="bp_created"))
    update_credential = AsyncMock(return_value=SimpleNamespace())
    store_browser_profile = AsyncMock()
    retrieve_profile = AsyncMock(return_value=BrowserProfileSnapshot("/tmp/managed_profile", encrypted))
    retrieve_session = AsyncMock()

    monkeypatch.setattr(
        forge_app.DATABASE.workflow_runs,
        "get_workflow_run",
        AsyncMock(
            return_value=SimpleNamespace(
                status=WorkflowRunStatus.completed,
                browser_profile_id="bp_managed",
                workflow_permanent_id="wpid_123",
                browser_sink_profile_id=None,
            )
        ),
    )
    monkeypatch.setattr(
        forge_app.DATABASE.workflows,
        "get_workflow",
        AsyncMock(return_value=SimpleNamespace(workflow_permanent_id="wpid_123")),
    )
    monkeypatch.setattr(
        forge_app.DATABASE.browser_sessions,
        "get_browser_profile",
        AsyncMock(return_value=SimpleNamespace(is_managed=True, workflow_permanent_id="wpid_123")),
    )
    monkeypatch.setattr(forge_app.STORAGE, "retrieve_browser_profile_snapshot", retrieve_profile)
    monkeypatch.setattr(forge_app.STORAGE, "retrieve_browser_session_snapshot", retrieve_session)
    monkeypatch.setattr(forge_app.STORAGE, "store_browser_profile", store_browser_profile)
    monkeypatch.setattr(
        forge_app.DATABASE.credentials,
        "get_credential",
        AsyncMock(return_value=SimpleNamespace(proxy_location=None, proxy_session_id=None)),
    )
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)
    monkeypatch.setattr(forge_app.DATABASE.browser_sessions, "create_browser_profile", create_browser_profile)

    await credentials_routes._create_browser_profile_after_workflow(
        credential_id="cred_123",
        workflow_run_id="wr_123",
        workflow_id="wf_123",
        workflow_permanent_id="wpid_123",
        organization_id="org_123",
        credential_name="test",
        test_url="https://example.com/login",
    )

    retrieve_profile.assert_awaited_once_with(organization_id="org_123", profile_id="bp_managed")
    retrieve_session.assert_not_awaited()
    store_browser_profile.assert_awaited_once_with(
        organization_id="org_123",
        profile_id="bp_created",
        directory="/tmp/managed_profile",
        require_encryption=encrypted,
    )
    update_credential.assert_awaited_once()


@pytest.mark.asyncio
async def test_credential_browser_profile_save_falls_back_to_legacy_archive_for_managed_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    create_browser_profile = AsyncMock(return_value=SimpleNamespace(browser_profile_id="bp_created"))
    update_credential = AsyncMock(return_value=SimpleNamespace())
    store_browser_profile = AsyncMock()
    retrieve_profile = AsyncMock(return_value=None)
    retrieve_session = AsyncMock(return_value=BrowserProfileSnapshot("/tmp/legacy_session"))
    get_storage_key = AsyncMock(return_value="wpid_123")

    monkeypatch.setattr(
        forge_app.DATABASE.workflow_runs,
        "get_workflow_run",
        AsyncMock(
            return_value=SimpleNamespace(
                status=WorkflowRunStatus.completed,
                browser_profile_id="bp_managed",
                workflow_permanent_id="wpid_123",
                browser_sink_profile_id=None,
            )
        ),
    )
    monkeypatch.setattr(
        forge_app.DATABASE.workflows,
        "get_workflow",
        AsyncMock(
            return_value=SimpleNamespace(
                workflow_permanent_id="wpid_123", workflow_definition=SimpleNamespace(blocks=[], parameters=[])
            )
        ),
    )
    monkeypatch.setattr(
        forge_app.DATABASE.browser_sessions,
        "get_browser_profile",
        AsyncMock(return_value=SimpleNamespace(is_managed=True, workflow_permanent_id="wpid_123")),
    )
    monkeypatch.setattr(forge_app.WORKFLOW_SERVICE, "get_workflow_browser_session_storage_key", get_storage_key)
    monkeypatch.setattr(forge_app.STORAGE, "retrieve_browser_profile_snapshot", retrieve_profile)
    monkeypatch.setattr(forge_app.STORAGE, "retrieve_browser_session_snapshot", retrieve_session)
    monkeypatch.setattr(forge_app.STORAGE, "store_browser_profile", store_browser_profile)
    monkeypatch.setattr(
        forge_app.DATABASE.credentials,
        "get_credential",
        AsyncMock(return_value=SimpleNamespace(proxy_location=None, proxy_session_id=None)),
    )
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)
    monkeypatch.setattr(forge_app.DATABASE.browser_sessions, "create_browser_profile", create_browser_profile)

    await credentials_routes._create_browser_profile_after_workflow(
        credential_id="cred_123",
        workflow_run_id="wr_123",
        workflow_id="wf_123",
        workflow_permanent_id="wpid_123",
        organization_id="org_123",
        credential_name="test",
        test_url="https://example.com/login",
    )

    retrieve_profile.assert_awaited_once_with(organization_id="org_123", profile_id="bp_managed")
    retrieve_session.assert_awaited_once_with(organization_id="org_123", workflow_permanent_id="wpid_123")
    store_browser_profile.assert_awaited_once_with(
        organization_id="org_123",
        profile_id="bp_created",
        directory="/tmp/legacy_session",
        require_encryption=False,
    )


# --- rider: credential browser_profile_id (plain/unowned validation) + pin_saved_session_ip ---


@pytest.mark.asyncio
async def test_repo_update_credential_accepts_pin_saved_session_ip() -> None:
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.pin_saved_session_ip = False
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            pin_saved_session_ip=True,
        )

    assert mock_credential.pin_saved_session_ip is True


@pytest.mark.asyncio
async def test_validate_browser_profile_id_rejects_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(forge_app.DATABASE.browser_sessions, "get_browser_profile", AsyncMock(return_value=None))
    with pytest.raises(HTTPException) as exc:
        await credentials_routes._validate_credential_browser_profile_id("bp_x", "org_123")
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_validate_browser_profile_id_rejects_managed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        forge_app.DATABASE.browser_sessions,
        "get_browser_profile",
        AsyncMock(return_value=SimpleNamespace(is_managed=True, workflow_permanent_id="wpid_x")),
    )
    with pytest.raises(HTTPException) as exc:
        await credentials_routes._validate_credential_browser_profile_id("bp_x", "org_123")
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_validate_browser_profile_id_accepts_source_bound_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    # A saved profile tied to its source workflow links; folder access is checked when a run uses it.
    monkeypatch.setattr(
        forge_app.DATABASE.browser_sessions,
        "get_browser_profile",
        AsyncMock(return_value=SimpleNamespace(is_managed=False, workflow_permanent_id="wpid_other")),
    )
    monkeypatch.setattr(
        forge_app.DATABASE.credentials, "get_browser_profile_credential_links", AsyncMock(return_value={})
    )

    assert await credentials_routes._validate_credential_browser_profile_id("bp_x", "org_123") is None


@pytest.mark.asyncio
async def test_validate_browser_profile_id_rejects_other_credential_owned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        forge_app.DATABASE.browser_sessions,
        "get_browser_profile",
        AsyncMock(return_value=SimpleNamespace(is_managed=False, workflow_permanent_id=None)),
    )
    monkeypatch.setattr(
        forge_app.DATABASE.credentials,
        "get_browser_profile_credential_links",
        AsyncMock(return_value={"bp_x": [("cred_other", None)]}),
    )
    with pytest.raises(HTTPException) as exc:
        await credentials_routes._validate_credential_browser_profile_id("bp_x", "org_123")
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_validate_browser_profile_id_accepts_plain_unowned(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        forge_app.DATABASE.browser_sessions,
        "get_browser_profile",
        AsyncMock(return_value=SimpleNamespace(is_managed=False, workflow_permanent_id=None)),
    )
    monkeypatch.setattr(
        forge_app.DATABASE.credentials,
        "get_browser_profile_credential_links",
        AsyncMock(return_value={}),
    )
    # No raise.
    await credentials_routes._validate_credential_browser_profile_id("bp_x", "org_123")


@pytest.mark.asyncio
async def test_validate_browser_profile_id_allows_relink_to_same_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        forge_app.DATABASE.browser_sessions,
        "get_browser_profile",
        AsyncMock(return_value=SimpleNamespace(is_managed=False, workflow_permanent_id=None)),
    )
    monkeypatch.setattr(
        forge_app.DATABASE.credentials,
        "get_browser_profile_credential_links",
        AsyncMock(return_value={"bp_x": [("cred_self", None)]}),
    )
    # Re-linking the profile a credential already owns is a no-op, not a conflict.
    await credentials_routes._validate_credential_browser_profile_id(
        "bp_x", "org_123", current_credential_id="cred_self"
    )


def _stored_credential(
    browser_profile_id: str | None = None,
    pin: bool = False,
    auto_profile_disabled: bool | None = None,
) -> Credential:
    return Credential(
        credential_id="cred_123",
        organization_id="org_123",
        name="test",
        vault_type=CredentialVaultType.AZURE_VAULT,
        item_id="item_123",
        credential_type=CredentialType.PASSWORD,
        username="user@example.com",
        card_last4=None,
        card_brand=None,
        secret_label=None,
        browser_profile_id=browser_profile_id,
        auto_profile_disabled=auto_profile_disabled,
        pin_saved_session_ip=pin,
        created_at=datetime(2026, 1, 1),
        modified_at=datetime(2026, 1, 1),
    )


@pytest.mark.asyncio
async def test_create_credential_links_validated_browser_profile_id(monkeypatch: pytest.MonkeyPatch) -> None:
    vault_service = SimpleNamespace(create_credential=AsyncMock(return_value=_stored_credential()))
    monkeypatch.setattr(
        credential_creation_service, "get_credential_vault_service", AsyncMock(return_value=vault_service)
    )
    monkeypatch.setattr(
        forge_app.DATABASE.browser_sessions,
        "get_browser_profile",
        AsyncMock(return_value=SimpleNamespace(is_managed=False, workflow_permanent_id=None)),
    )
    monkeypatch.setattr(
        forge_app.DATABASE.credentials,
        "get_browser_profile_credential_links",
        AsyncMock(return_value={}),
    )
    update_credential = AsyncMock(return_value=_stored_credential(browser_profile_id="bp_plain", pin=True))
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)

    data = CreateCredentialRequest(
        name="test",
        credential_type=CredentialType.PASSWORD,
        credential={"username": "user@example.com", "password": "pw"},
        browser_profile_id="bp_plain",
        pin_saved_session_ip=True,
    )

    response = await credentials_routes.create_credential(
        background_tasks=BackgroundTasks(),
        data=data,
        current_org=SimpleNamespace(organization_id="org_123"),
    )

    update_credential.assert_awaited_once()
    kwargs = update_credential.await_args.kwargs
    assert kwargs["browser_profile_id"] == "bp_plain"
    assert kwargs["pin_saved_session_ip"] is True
    assert response.browser_profile_id == "bp_plain"
    assert response.pin_saved_session_ip is True


@pytest.mark.asyncio
async def test_create_credential_persists_auto_profile_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    vault_service = SimpleNamespace(create_credential=AsyncMock(return_value=_stored_credential()))
    monkeypatch.setattr(
        credential_creation_service, "get_credential_vault_service", AsyncMock(return_value=vault_service)
    )
    update_credential = AsyncMock(return_value=_stored_credential(auto_profile_disabled=True))
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)

    response = await credentials_routes.create_credential(
        background_tasks=BackgroundTasks(),
        data=CreateCredentialRequest(
            name="test",
            credential_type=CredentialType.PASSWORD,
            credential={"username": "user", "password": "pw"},
            auto_profile_disabled=True,
        ),
        current_org=SimpleNamespace(organization_id="org_123"),
    )

    assert update_credential.await_args.kwargs["auto_profile_disabled"] is True
    assert response.auto_profile_disabled is True


@pytest.mark.asyncio
async def test_create_credential_rejects_managed_browser_profile_id(monkeypatch: pytest.MonkeyPatch) -> None:
    vault_create = AsyncMock(return_value=_stored_credential())
    vault_service = SimpleNamespace(create_credential=vault_create)
    monkeypatch.setattr(
        credential_creation_service, "get_credential_vault_service", AsyncMock(return_value=vault_service)
    )
    monkeypatch.setattr(
        forge_app.DATABASE.browser_sessions,
        "get_browser_profile",
        AsyncMock(return_value=SimpleNamespace(is_managed=True, workflow_permanent_id="wpid_x")),
    )
    update_credential = AsyncMock()
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)

    data = CreateCredentialRequest(
        name="test",
        credential_type=CredentialType.PASSWORD,
        credential={"username": "user@example.com", "password": "pw"},
        browser_profile_id="bp_managed",
    )

    with pytest.raises(HTTPException) as exc:
        await credentials_routes.create_credential(
            background_tasks=BackgroundTasks(),
            data=data,
            current_org=SimpleNamespace(organization_id="org_123"),
        )
    assert exc.value.status_code == 400
    # Validation rejects BEFORE provisioning — no orphan credential/vault item is created.
    vault_create.assert_not_awaited()
    update_credential.assert_not_awaited()


@pytest.mark.asyncio
async def test_rename_credential_sets_pin_and_validated_browser_profile_id(monkeypatch: pytest.MonkeyPatch) -> None:
    from skyvern.forge.sdk.schemas.credentials import UpdateCredentialRequest

    monkeypatch.setattr(
        forge_app.DATABASE.credentials,
        "get_credential",
        AsyncMock(return_value=_stored_credential()),
    )
    monkeypatch.setattr(
        forge_app.DATABASE.browser_sessions,
        "get_browser_profile",
        AsyncMock(return_value=SimpleNamespace(is_managed=False, workflow_permanent_id=None)),
    )
    monkeypatch.setattr(
        forge_app.DATABASE.credentials,
        "get_browser_profile_credential_links",
        AsyncMock(return_value={}),
    )
    update_credential = AsyncMock(return_value=_stored_credential(browser_profile_id="bp_plain", pin=True))
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)

    data = UpdateCredentialRequest(browser_profile_id="bp_plain", pin_saved_session_ip=True)

    await credentials_routes.rename_credential(
        credential_id="cred_123",
        data=data,
        current_org=SimpleNamespace(organization_id="org_123"),
    )

    kwargs = update_credential.await_args.kwargs
    assert kwargs["browser_profile_id"] == "bp_plain"
    assert kwargs["pin_saved_session_ip"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("disabled", [True, False])
async def test_rename_credential_sets_auto_profile_disabled_without_unlinking(
    monkeypatch: pytest.MonkeyPatch,
    disabled: bool,
) -> None:
    existing = _stored_credential(browser_profile_id="bp_existing", auto_profile_disabled=not disabled)
    updated = _stored_credential(browser_profile_id="bp_existing", auto_profile_disabled=disabled)
    update_credential = AsyncMock(return_value=updated)
    monkeypatch.setattr(forge_app.DATABASE.credentials, "get_credential", AsyncMock(return_value=existing))
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)

    response = await credentials_routes.rename_credential(
        credential_id="cred_123",
        data=UpdateCredentialRequest(auto_profile_disabled=disabled),
        current_org=SimpleNamespace(organization_id="org_123"),
    )

    assert update_credential.await_args.kwargs["auto_profile_disabled"] is disabled
    assert "browser_profile_id" not in update_credential.await_args.kwargs
    assert response.browser_profile_id == "bp_existing"
    assert response.auto_profile_disabled is disabled


def test_credential_route_treats_null_advanced_key_as_no_explicit_identity() -> None:
    update_kwargs: dict[str, object] = {}

    _apply_proxy_pin_update(
        update_kwargs,
        proxy_location_was_set=True,
        proxy_location=ProxyLocation.RESIDENTIAL_ISP,
        proxy_session_id_was_set=True,
        proxy_session_id=None,
    )

    assert update_kwargs == {"proxy_location": ProxyLocation.RESIDENTIAL_ISP}


def test_credential_route_passes_rotate_proxy_session_id_intent() -> None:
    update_kwargs: dict[str, object] = {}

    _apply_proxy_pin_update(
        update_kwargs,
        proxy_location_was_set=True,
        proxy_location=ProxyLocation.RESIDENTIAL_ISP,
        proxy_session_id_was_set=False,
        proxy_session_id=None,
        rotate_proxy_session_id=True,
    )

    assert update_kwargs == {
        "proxy_location": ProxyLocation.RESIDENTIAL_ISP,
        "rotate_proxy_session_id": True,
    }


@pytest.mark.asyncio
async def test_rename_credential_route_passes_tested_url(monkeypatch: pytest.MonkeyPatch) -> None:
    existing = _make_password_credential(tested_url="https://example.com/original")
    updated = _make_password_credential(name="renamed", tested_url="https://example.com/new")
    update_credential = AsyncMock(return_value=updated)
    monkeypatch.setattr(forge_app.DATABASE.credentials, "get_credential", AsyncMock(return_value=existing))
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)

    response = await credentials_routes.rename_credential(
        credential_id="cred_123",
        data=credentials_routes.UpdateCredentialRequest(
            name="renamed",
            tested_url="https://example.com/new",
        ),
        current_org=SimpleNamespace(organization_id="org_123"),
    )

    update_credential.assert_awaited_once()
    assert update_credential.await_args.kwargs["tested_url"] == "https://example.com/new"
    assert response.tested_url == "https://example.com/new"


def _vault_naming(monkeypatch: pytest.MonkeyPatch, existing: Credential, login_uris: list[str]) -> None:
    item = CredentialItem(
        item_id=existing.item_id,
        name=existing.name,
        credential_type=CredentialType.PASSWORD,
        credential=PasswordCredential(username="user@example.com", password="pw"),
        login_uris=login_uris,
    )
    vault_service = SimpleNamespace(get_credential_item=AsyncMock(return_value=item))
    monkeypatch.setattr(ForgeApp, "CREDENTIAL_VAULT_SERVICES", {existing.vault_type: vault_service}, raising=False)


@pytest.mark.asyncio
async def test_an_extra_sites_edit_from_a_stale_copy_of_the_login_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    existing = _make_password_credential(tested_url="https://example.com/login")
    _vault_naming(monkeypatch, existing, [])
    update_credential = AsyncMock(side_effect=CredentialSitesChangedError("cred_123"))
    monkeypatch.setattr(forge_app.DATABASE.credentials, "get_credential", AsyncMock(return_value=existing))
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)

    with pytest.raises(HTTPException) as excinfo:
        await credentials_routes.rename_credential(
            credential_id="cred_123",
            data=credentials_routes.UpdateCredentialRequest(
                extra_site_urls=[
                    "https://example.org/login?next=1#x",
                    "https://www.example.com/",
                    "https://example.org/",
                ],
                expected_site_urls=["https://example.com/login"],
            ),
            current_org=SimpleNamespace(organization_id="org_123"),
        )

    assert excinfo.value.status_code == 409
    assert update_credential.await_args.kwargs["extra_site_urls"] == ["https://example.org/login"]
    assert update_credential.await_args.kwargs["expected_site_urls"] == ["https://example.com/login"]


@pytest.mark.asyncio
async def test_extra_sites_on_a_login_without_a_tested_url_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    update_credential = AsyncMock()
    existing = _make_password_credential(tested_url=None)
    _vault_naming(monkeypatch, existing, [])
    monkeypatch.setattr(forge_app.DATABASE.credentials, "get_credential", AsyncMock(return_value=existing))
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)

    with pytest.raises(HTTPException) as excinfo:
        await credentials_routes.rename_credential(
            credential_id="cred_123",
            data=credentials_routes.UpdateCredentialRequest(extra_site_urls=["https://example.org/login"]),
            current_org=SimpleNamespace(organization_id="org_123"),
        )

    assert excinfo.value.status_code == 422
    update_credential.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "site_url",
    ["ftp://example.org/login", "https://user:pw@example.org/login", "javascript:alert(1)"],
    ids=["not-http", "userinfo", "script-url"],
)
async def test_an_extra_site_that_is_not_a_plain_web_url_is_refused(
    monkeypatch: pytest.MonkeyPatch, site_url: str
) -> None:
    update_credential = AsyncMock()
    existing = _make_password_credential(tested_url="https://example.com/login")
    _vault_naming(monkeypatch, existing, [])
    monkeypatch.setattr(forge_app.DATABASE.credentials, "get_credential", AsyncMock(return_value=existing))
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)

    with pytest.raises(HTTPException) as excinfo:
        await credentials_routes.rename_credential(
            credential_id="cred_123",
            data=credentials_routes.UpdateCredentialRequest(extra_site_urls=[site_url]),
            current_org=SimpleNamespace(organization_id="org_123"),
        )

    assert excinfo.value.status_code == 422
    update_credential.assert_not_awaited()


@pytest.mark.parametrize(
    "extra_site_urls",
    [
        [f"https://login.example{index}.test/login" for index in range(MAX_EXTRA_SITE_URLS + 1)],
        ["https://login.example.test/" + "a" * MAX_SITE_URL_LENGTH],
    ],
    ids=["too-many-sites", "site-url-too-long"],
)
def test_an_extra_sites_edit_over_the_limits_is_refused_before_any_work(extra_site_urls: list[str]) -> None:
    allowed = [f"https://login.example{index}.test/login" for index in range(MAX_EXTRA_SITE_URLS)]
    assert credentials_routes.UpdateCredentialRequest(extra_site_urls=allowed).extra_site_urls == allowed
    with pytest.raises(ValidationError):
        credentials_routes.UpdateCredentialRequest(extra_site_urls=extra_site_urls)


def test_adding_a_site_past_the_limit_is_refused() -> None:
    full = [f"https://login.example{index}.test/login" for index in range(MAX_EXTRA_SITE_URLS)]
    assert normalize_extra_site_urls("https://portal.example.com/login", full) == full
    with pytest.raises(ValueError, match="at most"):
        normalize_extra_site_urls("https://portal.example.com/login", [*full, "https://login.example.org/login"])


@pytest.mark.asyncio
async def test_extra_sites_on_a_login_whose_vault_names_its_sites_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    existing = _make_password_credential(tested_url="https://example.com/login")
    _vault_naming(monkeypatch, existing, ["https://example.com/"])
    update_credential = AsyncMock()
    monkeypatch.setattr(forge_app.DATABASE.credentials, "get_credential", AsyncMock(return_value=existing))
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)

    with pytest.raises(HTTPException) as excinfo:
        await credentials_routes.rename_credential(
            credential_id="cred_123",
            data=credentials_routes.UpdateCredentialRequest(extra_site_urls=["https://example.org/login"]),
            current_org=SimpleNamespace(organization_id="org_123"),
        )

    assert excinfo.value.status_code == 422
    update_credential.assert_not_awaited()


def test_generate_proxy_session_id_rejects_empty_entity_id() -> None:
    with pytest.raises(ValueError, match="empty entity id"):
        generate_proxy_session_id("   ")


@pytest.mark.asyncio
async def test_repo_update_credential_clears_proxy_session_id_with_proxy_location() -> None:
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.proxy_location = ProxyLocation.RESIDENTIAL_ISP.value
    mock_credential.proxy_session_id = "abc1234567"
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            proxy_location=None,
        )

    assert mock_credential.proxy_location is None
    assert mock_credential.proxy_session_id is None


@pytest.mark.asyncio
async def test_update_credential_route_applies_validated_browser_profile_and_pin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    existing = _stored_credential()
    monkeypatch.setattr(forge_app.DATABASE.credentials, "get_credential", AsyncMock(return_value=existing))
    monkeypatch.setattr(
        forge_app.DATABASE.browser_sessions,
        "get_browser_profile",
        AsyncMock(return_value=SimpleNamespace(is_managed=False, workflow_permanent_id=None)),
    )
    monkeypatch.setattr(
        forge_app.DATABASE.credentials,
        "get_browser_profile_credential_links",
        AsyncMock(return_value={}),
    )
    vault_service = SimpleNamespace(
        update_credential=AsyncMock(return_value=_stored_credential()),
        post_delete_credential_item=AsyncMock(),
    )
    monkeypatch.setattr(ForgeApp, "CREDENTIAL_VAULT_SERVICES", {existing.vault_type: vault_service}, raising=False)
    update_credential = AsyncMock(return_value=_stored_credential(browser_profile_id="bp_plain", pin=True))
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)
    monkeypatch.setattr(credentials_routes, "_clear_cached_totp_code_preview", lambda **_kwargs: None)

    data = CreateCredentialRequest(
        name="test",
        credential_type=CredentialType.PASSWORD,
        credential=NonEmptyPasswordCredential(username="user@example.com", password="pw"),
        browser_profile_id="bp_plain",
        pin_saved_session_ip=True,
        auto_profile_disabled=True,
    )

    response = await credentials_routes.update_credential(
        background_tasks=BackgroundTasks(),
        credential_id="cred_123",
        data=data,
        current_org=SimpleNamespace(organization_id="org_123"),
    )

    kwargs = update_credential.await_args.kwargs
    assert kwargs["browser_profile_id"] == "bp_plain"
    assert kwargs["pin_saved_session_ip"] is True
    assert kwargs["auto_profile_disabled"] is True
    assert response.browser_profile_id == "bp_plain"
    assert response.pin_saved_session_ip is True


@pytest.mark.asyncio
async def test_repo_update_credential_mints_proxy_session_when_pin_turned_on() -> None:
    # F4: turning the pin on with no proxy session provisions a residential-ISP sticky session, so the
    # pin is not a silent no-op. The create route routes pin_saved_session_ip through this same call.
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.pin_saved_session_ip = False
    mock_credential.proxy_location = None
    mock_credential.proxy_session_id = None
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            pin_saved_session_ip=True,
        )

    assert mock_credential.pin_saved_session_ip is True
    assert mock_credential.proxy_location == ProxyLocation.RESIDENTIAL_ISP.value
    assert mock_credential.proxy_session_id is not None
    assert is_proxy_session_id(mock_credential.proxy_session_id)


@pytest.mark.asyncio
async def test_repo_update_credential_pin_keeps_existing_proxy_session() -> None:
    # Turning the pin on when a proxy session already exists mints nothing new (idempotent).
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.pin_saved_session_ip = False
    mock_credential.proxy_location = ProxyLocation.RESIDENTIAL_ISP.value
    mock_credential.proxy_session_id = "existing-pin"
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            pin_saved_session_ip=True,
        )

    assert mock_credential.proxy_session_id == "existing-pin"


@pytest.mark.asyncio
async def test_repo_update_credential_disables_pin_without_reminting() -> None:
    # H: an explicit pin_saved_session_ip=False disables the pin (and never mints a proxy session).
    mock_credential = MagicMock()
    mock_credential.name = "test"
    mock_credential.pin_saved_session_ip = True
    mock_credential.proxy_location = ProxyLocation.RESIDENTIAL_ISP.value
    mock_credential.proxy_session_id = "existing-pin"
    repo = _make_credential_repo(mock_credential)

    with patch("skyvern.forge.sdk.schemas.credentials.Credential.model_validate", return_value=MagicMock()):
        await repo.update_credential(
            credential_id="cred_123",
            organization_id="org_123",
            pin_saved_session_ip=False,
        )

    assert mock_credential.pin_saved_session_ip is False
    assert mock_credential.proxy_session_id == "existing-pin"


@pytest.mark.asyncio
async def test_update_credential_conflict_translates_to_400(monkeypatch: pytest.MonkeyPatch) -> None:
    # G: the atomic partial-unique backstop. A concurrent link that slips past the read-check hits the
    # DB unique constraint; the route translates it into the same 400 as the friendly read-check.

    orig = Exception('duplicate key value violates unique constraint "uq_credentials_browser_profile_id"')
    monkeypatch.setattr(
        forge_app.DATABASE.credentials,
        "update_credential",
        AsyncMock(side_effect=IntegrityError("UPDATE credentials", {}, orig)),
    )
    with pytest.raises(HTTPException) as exc:
        await credentials_routes._update_credential_or_profile_conflict(
            credential_id="cred_123", organization_id="org_123", browser_profile_id="bp_x"
        )
    assert exc.value.status_code == 400
    assert "already linked to another credential" in exc.value.detail


@pytest.mark.asyncio
async def test_update_credential_conflict_reraises_unrelated_integrity_error(monkeypatch: pytest.MonkeyPatch) -> None:
    orig = Exception('null value in column "name" violates not-null constraint')
    monkeypatch.setattr(
        forge_app.DATABASE.credentials,
        "update_credential",
        AsyncMock(side_effect=IntegrityError("UPDATE credentials", {}, orig)),
    )
    with pytest.raises(IntegrityError):
        await credentials_routes._update_credential_or_profile_conflict(
            credential_id="cred_123", organization_id="org_123", browser_profile_id="bp_x"
        )


@pytest.mark.asyncio
async def test_validate_browser_profile_id_rejects_soft_deleted_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        forge_app.DATABASE.browser_sessions,
        "get_browser_profile",
        AsyncMock(return_value=SimpleNamespace(is_managed=False, workflow_permanent_id=None)),
    )
    monkeypatch.setattr(
        forge_app.DATABASE.credentials,
        "get_browser_profile_credential_links",
        AsyncMock(return_value={"bp_x": [("cred_deleted", "folder_restricted")]}),
    )
    with pytest.raises(HTTPException, match="already linked to another credential"):
        await credentials_routes._validate_credential_browser_profile_id("bp_x", "org_123")


@pytest.mark.asyncio
async def test_create_credential_profile_alone_does_not_reset_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    # K: supplying a browser_profile_id without a pin field must NOT reset the pin — pass None (leave
    # unchanged), not the request model's default False.
    vault_service = SimpleNamespace(create_credential=AsyncMock(return_value=_stored_credential()))
    monkeypatch.setattr(
        credential_creation_service, "get_credential_vault_service", AsyncMock(return_value=vault_service)
    )
    monkeypatch.setattr(
        forge_app.DATABASE.browser_sessions,
        "get_browser_profile",
        AsyncMock(return_value=SimpleNamespace(is_managed=False, workflow_permanent_id=None)),
    )
    monkeypatch.setattr(
        forge_app.DATABASE.credentials,
        "get_browser_profile_credential_links",
        AsyncMock(return_value={}),
    )
    update_credential = AsyncMock(return_value=_stored_credential(browser_profile_id="bp_plain"))
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)

    data = CreateCredentialRequest(
        name="test",
        credential_type=CredentialType.PASSWORD,
        credential={"username": "user@example.com", "password": "pw"},
        browser_profile_id="bp_plain",  # pin_saved_session_ip omitted
    )

    await credentials_routes.create_credential(
        background_tasks=BackgroundTasks(),
        data=data,
        current_org=SimpleNamespace(organization_id="org_123"),
    )

    assert update_credential.await_args.kwargs["pin_saved_session_ip"] is None


def test_update_run_sequentially_documents_drain_before_enable_window() -> None:
    # The false->true toggle does not retroactively serialize runs that were already active when the
    # flag flipped on (they were never stamped with the credential). That adoption-window limitation is
    # documented on the field rather than enforced with a broad active-run scan; pin the warning so the
    # contract is not silently dropped.
    description = UpdateCredentialRequest.model_fields["run_sequentially"].description or ""
    assert "after this flag is enabled" in description
    assert "Drain" in description


def test_oss_agent_function_does_not_support_sequential_credentials() -> None:
    assert AgentFunction().supports_sequential_credentials() is False


@pytest.mark.asyncio
async def test_oss_route_rejects_enabling_sequential_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    existing = _make_password_credential(run_sequentially=False)
    update_credential = AsyncMock(return_value=_make_password_credential(run_sequentially=True))
    monkeypatch.setattr(forge_app.DATABASE.credentials, "get_credential", AsyncMock(return_value=existing))
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)
    monkeypatch.setattr(
        forge_app,
        "AGENT_FUNCTION",
        SimpleNamespace(supports_sequential_credentials=lambda: False),
    )

    with pytest.raises(HTTPException) as exc:
        await credentials_routes.rename_credential(
            credential_id="cred_123",
            data=UpdateCredentialRequest(run_sequentially=True),
            current_org=SimpleNamespace(organization_id="org_123"),
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Sequential credential execution is not supported by this deployment"
    update_credential.assert_not_awaited()


@pytest.mark.asyncio
async def test_oss_route_allows_disabling_sequential_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    existing = _make_password_credential(run_sequentially=True)
    updated = _make_password_credential(run_sequentially=False)
    update_credential = AsyncMock(return_value=updated)
    monkeypatch.setattr(forge_app.DATABASE.credentials, "get_credential", AsyncMock(return_value=existing))
    monkeypatch.setattr(forge_app.DATABASE.credentials, "update_credential", update_credential)
    monkeypatch.setattr(
        forge_app,
        "AGENT_FUNCTION",
        SimpleNamespace(
            supports_sequential_credentials=lambda: False,
            should_lock_credential_write=AsyncMock(return_value=False),
            record_audit_event=AsyncMock(),
        ),
    )

    response = await credentials_routes.rename_credential(
        credential_id="cred_123",
        data=UpdateCredentialRequest(run_sequentially=False),
        current_org=SimpleNamespace(organization_id="org_123"),
    )

    assert response.run_sequentially is False
    assert update_credential.await_args.kwargs["run_sequentially"] is False


def test_password_credential_accepts_empty_password() -> None:
    credential = NonEmptyPasswordCredential(username="user@example.com", password="")
    assert credential.password == ""

    request = CreateCredentialRequest.model_validate(
        {
            "name": "passwordless login",
            "credential_type": "password",
            "credential": {"username": "user@example.com", "password": ""},
        }
    )
    assert isinstance(request.credential, NonEmptyPasswordCredential)
    assert request.credential.password == ""


def test_password_credential_omitted_password_stored_as_empty() -> None:
    request = CreateCredentialRequest.model_validate(
        {
            "name": "passwordless login",
            "credential_type": "password",
            "credential": {"username": "user@example.com"},
        }
    )
    assert isinstance(request.credential, NonEmptyPasswordCredential)
    assert request.credential.password == ""


def test_password_credential_still_rejects_empty_username() -> None:
    with pytest.raises(ValidationError):
        NonEmptyPasswordCredential(username="", password="pw")
    with pytest.raises(ValidationError):
        CreateCredentialRequest.model_validate(
            {
                "name": "bad login",
                "credential_type": "password",
                "credential": {"username": "", "password": ""},
            }
        )


def test_credit_card_and_secret_credentials_still_reject_empty_values() -> None:
    with pytest.raises(ValidationError):
        NonEmptyCreditCardCredential(
            card_number="",
            card_cvv="123",
            card_exp_month="12",
            card_exp_year="2030",
            card_brand="visa",
            card_holder_name="Jane Doe",
        )
    with pytest.raises(ValidationError):
        CreateCredentialRequest.model_validate(
            {
                "name": "bad secret",
                "credential_type": "secret",
                "credential": {"secret_value": ""},
            }
        )


@pytest.mark.asyncio
async def test_update_credential_route_accepts_blanking_password(monkeypatch: pytest.MonkeyPatch) -> None:
    existing = _stored_credential()
    monkeypatch.setattr(forge_app.DATABASE.credentials, "get_credential", AsyncMock(return_value=existing))
    vault_service = SimpleNamespace(
        update_credential=AsyncMock(return_value=_stored_credential()),
        post_delete_credential_item=AsyncMock(),
    )
    monkeypatch.setattr(ForgeApp, "CREDENTIAL_VAULT_SERVICES", {existing.vault_type: vault_service}, raising=False)
    monkeypatch.setattr(credentials_routes, "_clear_cached_totp_code_preview", lambda **_kwargs: None)

    data = CreateCredentialRequest.model_validate(
        {
            "name": "test",
            "credential_type": "password",
            "credential": {"username": "user@example.com", "password": ""},
        }
    )

    response = await credentials_routes.update_credential(
        background_tasks=BackgroundTasks(),
        credential_id="cred_123",
        data=data,
        current_org=SimpleNamespace(organization_id="org_123"),
    )

    written = vault_service.update_credential.await_args.kwargs["data"]
    assert isinstance(written.credential, NonEmptyPasswordCredential)
    assert written.credential.password == ""
    assert written.credential.username == "user@example.com"
    assert response.credential_id == "cred_123"


class _PreservingVaultService(CredentialVaultService):
    """Vault stub that runs the real omitted-field preservation, like every concrete vault does."""

    def __init__(self, stored: PasswordCredential) -> None:
        self.stored = stored
        self.written: PasswordCredential | None = None

    async def create_credential(
        self,
        organization_id: str,
        data: CreateCredentialRequest,
        created_by: str | None = None,
        is_passkey_setup_pending: bool = False,
    ) -> Credential:
        raise NotImplementedError

    async def update_credential(self, credential: Credential, data: CreateCredentialRequest) -> Credential:
        assert isinstance(data.credential, PasswordCredential)
        self.written = await self._preserve_omitted_password_fields(
            credential=credential,
            updated_credential=data.credential,
        )
        return credential

    async def delete_credential(self, credential: Credential) -> None:
        raise NotImplementedError

    async def get_credential_item(self, db_credential: Credential) -> CredentialItem:
        return CredentialItem(
            item_id=db_credential.item_id,
            name=db_credential.name,
            credential_type=CredentialType.PASSWORD,
            credential=self.stored,
        )


async def _update_password_credential_via_route(
    monkeypatch: pytest.MonkeyPatch,
    credential_payload: dict[str, object],
) -> _PreservingVaultService:
    existing = _stored_credential()
    monkeypatch.setattr(forge_app.DATABASE.credentials, "get_credential", AsyncMock(return_value=existing))
    vault_service = _PreservingVaultService(
        PasswordCredential(
            username="user@example.com",
            password="stored-password",
            metadata={"tenant": "north"},
        )
    )
    monkeypatch.setattr(ForgeApp, "CREDENTIAL_VAULT_SERVICES", {existing.vault_type: vault_service}, raising=False)
    monkeypatch.setattr(credentials_routes, "_clear_cached_totp_code_preview", lambda **_kwargs: None)

    await credentials_routes.update_credential(
        background_tasks=BackgroundTasks(),
        credential_id="cred_123",
        data=CreateCredentialRequest.model_validate(
            {"name": "test", "credential_type": "password", "credential": credential_payload}
        ),
        current_org=SimpleNamespace(organization_id="org_123"),
    )
    return vault_service


@pytest.mark.asyncio
async def test_update_credential_route_preserves_omitted_password(monkeypatch: pytest.MonkeyPatch) -> None:
    # An overwrite that only renames or re-sends the username must not destroy the stored password.
    vault_service = await _update_password_credential_via_route(monkeypatch, {"username": "renamed@example.com"})

    assert vault_service.written is not None
    assert vault_service.written.password == "stored-password"
    assert vault_service.written.username == "renamed@example.com"
    assert vault_service.written.metadata == {"tenant": "north"}


@pytest.mark.asyncio
async def test_update_credential_route_blanks_explicitly_empty_password(monkeypatch: pytest.MonkeyPatch) -> None:
    vault_service = await _update_password_credential_via_route(
        monkeypatch, {"username": "user@example.com", "password": ""}
    )

    assert vault_service.written is not None
    assert vault_service.written.password == ""


@pytest.mark.asyncio
async def test_update_credential_route_overwrites_supplied_password(monkeypatch: pytest.MonkeyPatch) -> None:
    vault_service = await _update_password_credential_via_route(
        monkeypatch, {"username": "user@example.com", "password": "rotated-password"}
    )

    assert vault_service.written is not None
    assert vault_service.written.password == "rotated-password"


def test_login_test_request_accepts_empty_password() -> None:
    # The inline Test button must work for the password-less credentials this endpoint can now store.
    assert LoginTestRequest(url="https://example.com/login", username="user@example.com", password="").password == ""
    assert LoginTestRequest(url="https://example.com/login", username="user@example.com").password == ""
    with pytest.raises(ValidationError):
        LoginTestRequest(url="https://example.com/login", username="", password="")


@pytest.mark.asyncio
async def test_create_credential_records_the_caller_as_creator(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sqlite_engine: AsyncEngine
) -> None:
    db = AgentDB("sqlite+aiosqlite:///:memory:", db_engine=sqlite_engine)
    org = await db.organizations.create_organization(organization_name="Creator Org")
    monkeypatch.setattr(settings, "LOCAL_CREDENTIAL_VAULT_PATH", str(tmp_path))
    monkeypatch.setattr(settings, "LOCAL_CREDENTIAL_VAULT_KEY", None)
    monkeypatch.setattr(forge_app.DATABASE, "credentials", db.credentials)
    monkeypatch.setattr(
        credential_creation_service,
        "get_credential_vault_service",
        AsyncMock(return_value=SkyvernCredentialVaultService()),
    )

    await credentials_routes.create_credential(
        background_tasks=BackgroundTasks(),
        data=CreateCredentialRequest(
            name="Login",
            credential_type=CredentialType.PASSWORD,
            credential={"username": "user@example.com", "password": "pw"},
        ),
        current_org=org,
        current_user_id="user_creator",
    )
    [listed] = await credentials_routes.get_credentials(
        current_org=org, page=1, page_size=10, vault_type=None, credential_type=None, search=None, folder_id=None
    )

    assert listed.created_by == "user_creator"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario",
    [
        "captured-writer",
        "upload-error-false",
        "upload-error-null",
        "upload-error-temporary",
        "upload-error-linked",
        "competing-link",
        "competing-unlink",
        "dangling-link",
        "unlink-before-capture",
        "link-aba",
        "incomplete-capture",
        "writeback-fallback",
        "capture-put-fails-fallback",
        "publish-name-conflict",
        "publish-lock-failure",
        "publish-cancel-precommit",
        "publish-commit-lost-reply",
        "publish-commit-ambiguous",
        "publish-cancel-at-commit",
        "publish-cancel-lost-reply",
        "dispatch_failure_unlinked",
        "dispatch_failure_linked",
    ],
)
async def test_background_credential_first_save(
    scenario: str, monkeypatch: pytest.MonkeyPatch, sqlite_engine: AsyncEngine, tmp_path: Path
) -> None:
    owner = await make_credential_profile_run(sqlite_engine, monkeypatch, tmp_path)
    if scenario.startswith("dispatch_failure_"):
        credential_id = owner.credential.credential_id
        linked_id = None
        if scenario == "dispatch_failure_linked":
            linked = await owner.db.browser_sessions.create_browser_profile(owner.org_id, "User-selected profile")
            linked_id = linked.browser_profile_id

        async def reject_dispatch(**_options: object) -> None:
            if linked_id is not None:
                await owner.db.credentials.update_credential(credential_id, owner.org_id, browser_profile_id=linked_id)
            raise RuntimeError("synthetic dispatch failure")

        monkeypatch.setattr(
            credentials_routes.AsyncExecutorFactory,
            "get_executor",
            lambda: SimpleNamespace(execute_workflow=reject_dispatch),
        )
        vault = SimpleNamespace(create_credential=AsyncMock(return_value=owner.credential))
        monkeypatch.setattr(credentials_routes, "_get_credential_vault_service", AsyncMock(return_value=vault))
        poll_delay = credentials_routes.asyncio.sleep
        polls = 0

        async def count_poll_delay(seconds: float) -> None:
            nonlocal polls
            polls += 1
            await poll_delay(seconds)

        monkeypatch.setattr(credentials_routes, "asyncio", ScopedAsyncio(sleep=count_poll_delay))
        try:
            with pytest.raises(RuntimeError, match="synthetic dispatch failure"):
                await credentials_routes.test_login(
                    background_tasks=BackgroundTasks(),
                    data=LoginTestRequest(url=owner.test_url, username="synthetic@example.invalid", password=""),
                    current_org=owner.org,
                    current_user_id=None,
                )
            before_timeout = await owner.credential_row()
            assert before_timeout.is_test_login_temporary is True
            assert before_timeout.deleted_at is None
            assert before_timeout.browser_profile_id == linked_id
        finally:
            owner.settled.set()
            await asyncio.gather(*tuple(owner.pending))

        assert polls == 120
        run = await owner.db.workflow_runs.get_workflow_run(owner.run.workflow_run_id, owner.org_id)
        assert run is not None and run.status == owner.run.status and not run.status.is_final()
        credential = await owner.credential_row()
        assert credential.browser_profile_id == linked_id
        if linked_id is None:
            assert credential.deleted_at is not None
            assert credential.item_id not in owner.vault_items
        else:
            assert credential.deleted_at is None
            assert credential.item_id in owner.vault_items
        return
    if scenario.startswith("publish-"):
        directory = owner.cookies_directory("direct-capture", b"confirmed cookies")
        lost_reply = scenario in {"publish-commit-lost-reply", "publish-cancel-lost-reply"}
        fault = None
        if scenario == "publish-name-conflict":
            competing = await owner.db.browser_sessions.create_browser_profile(
                owner.org_id, f"Profile - {owner.credential.name} ({owner.credential.credential_id})"
            )
            await owner.storage.store_browser_profile(owner.org_id, competing.browser_profile_id, str(directory))
            previous_objects = owner.transport.objects.copy()
            expected_error = IntegrityError
        elif scenario == "publish-lock-failure":
            expected_error = OperationalError
        else:
            create_profile = owner.db.browser_sessions.create_browser_profile
            fault = (
                asyncio.CancelledError(scenario)
                if scenario.startswith("publish-cancel-")
                else RuntimeError("synthetic commit acknowledgement lost")
            )
            expected_error = type(fault)

            async def create_with_commit_fault(**kwargs):
                profile = await create_profile(**kwargs)
                if scenario == "publish-cancel-precommit":
                    raise fault
                session = kwargs["session"]
                commit = session.commit

                async def commit_with_fault() -> None:
                    if lost_reply:
                        await commit()
                    raise fault

                monkeypatch.setattr(session, "commit", commit_with_fault)
                return profile

            monkeypatch.setattr(owner.db.browser_sessions, "create_browser_profile", create_with_commit_fault)
        async with AsyncExitStack() as stack:
            if scenario == "publish-lock-failure":
                lock = await stack.enter_async_context(sqlite_engine.connect())
                await lock.exec_driver_sql("BEGIN IMMEDIATE")
            with pytest.raises(expected_error) as error:
                await credential_creation_service.save_new_credential_capture(
                    storage=owner.storage,
                    creation=CredentialProfileCreation(owner.credential.credential_id, None),
                    organization_id=owner.org_id,
                    directory=str(directory),
                    writer="msedge",
                    test_url=owner.test_url,
                )
        if fault is not None:
            assert error.value is fault
        credential = await owner.credential_row()
        profiles = await owner.profile_rows()
        if scenario == "publish-name-conflict":
            assert "browser_profiles.organization_id, browser_profiles.name" in str(error.value)
            assert [profile.browser_profile_id for profile in profiles] == [competing.browser_profile_id]
            assert credential.browser_profile_id is None and credential.tested_url is None
            assert owner.transport.objects == previous_objects
        elif scenario in {"publish-lock-failure", "publish-cancel-precommit"}:
            if scenario == "publish-lock-failure":
                assert "database is locked" in str(error.value)
            assert len(owner.transport.profile_uploads) == 1
            assert not profiles and credential.browser_profile_id is None and credential.tested_url is None
            assert not owner.transport.objects
        else:
            assert len(owner.transport.objects) == 1
            profile_id = Path(owner.transport.profile_uploads[0][1]).stem
            assert owner.transport.saved_cookies(profile_id) == b"confirmed cookies"
            if lost_reply:
                (profile,) = profiles
                assert profile.browser_profile_id == credential.browser_profile_id == profile_id
                assert profile.source_browser_type == "msedge" and credential.tested_url == owner.test_url
            else:
                assert not profiles and credential.browser_profile_id is None and credential.tested_url is None
        return
    competing_id = await owner.configure_upload(scenario)
    executor = background_task_executor.BackgroundTaskExecutor()
    monkeypatch.setattr(background_task_executor, "acquire_run_lease", AsyncMock(return_value=True))
    monkeypatch.setattr(background_task_executor, "queue_initial_attempt", AsyncMock(return_value=True))
    monkeypatch.setattr(background_task_executor, "initialize_skyvern_state_file", AsyncMock())
    monkeypatch.setattr(background_task_executor, "prepare_org_llm_runtime", AsyncMock())

    async def run_browser_body(*, credential_profile_finalizer: CredentialProfileFinalizer, **_options: object) -> None:
        if scenario == "unlink-before-capture":
            await owner.db.credentials.update_credential(
                owner.credential.credential_id, owner.org_id, browser_profile_id=None
            )
        if scenario in {"incomplete-capture", "writeback-fallback", "capture-put-fails-fallback"}:
            directory = owner.cookies_directory("closed-browser", b"session archive cookies")
            (directory / "Local State").write_text("synthetic readable state")
            capture = BrowserArtifacts(browser_session_dir=str(directory))
            denied = []
            if scenario == "incomplete-capture":
                capture._credential_profile_writer = "msedge"
                scandir = os.scandir

                def deny_network(path):
                    if not isinstance(path, int) and Path(path) == directory / "Default" / "Network":
                        denied.append(path)
                        raise PermissionError(errno.EACCES, "synthetic unreadable cookie directory", path)
                    return scandir(path)

                monkeypatch.setattr(os, "scandir", deny_network)
            elif scenario == "capture-put-fails-fallback":
                capture._credential_profile_writer = "msedge"

                async def fail_capture_put() -> None:
                    if len(owner.transport.profile_uploads) == 1:
                        raise OSError("synthetic first capture PUT failed")

                owner.transport.before_profile_upload = fail_capture_put
            await owner.finish_capture(credential_profile_finalizer, capture, write_back=True)
            if scenario == "incomplete-capture":
                assert len(denied) == 2
        else:
            await owner.finish_capture(credential_profile_finalizer, write_back=scenario == "link-aba")

    monkeypatch.setattr(owner.service, "execute_workflow_with_retries", run_browser_body)
    await owner.invoke(executor)
    await owner.assert_save_attempt(
        scenario, competing_id, from_saved_session=scenario in {"writeback-fallback", "capture-put-fails-fallback"}
    )

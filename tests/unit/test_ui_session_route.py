from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, status
from fastapi.testclient import TestClient

from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType
from skyvern.forge.sdk.routes import ui_session
from tests.unit.shared_route_app import shared_route_app


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    return TestClient(shared_route_app(monkeypatch))


@pytest.mark.parametrize("prefix", ["/v1", "/api/v1"])
def test_ui_session_route_mints_from_api_key_only(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
) -> None:
    caller_key = "caller-api-key-canary"
    organization_id = "org-ui-session-route"
    minted_token = "minted-ui-session-canary"
    expires_at = 1_893_456_789

    async def resolve_org(
        api_key: str,
        _db: object,
        token_types: tuple[OrganizationAuthTokenType, ...],
        **_kwargs: object,
    ) -> object:
        assert api_key == caller_key
        assert token_types == (OrganizationAuthTokenType.api,)
        return SimpleNamespace(organization=SimpleNamespace(organization_id=organization_id))

    mint_token = AsyncMock(return_value=(SimpleNamespace(token=minted_token), expires_at))
    authorizations: list[tuple[str, str | None]] = []

    async def authorize_mint(authorized_organization_id: str, bearer_token: str | None) -> None:
        authorizations.append((authorized_organization_id, bearer_token))

    monkeypatch.setattr(ui_session, "resolve_org_from_api_key", resolve_org)
    monkeypatch.setattr(ui_session, "create_org_ui_session_token", mint_token)
    monkeypatch.setattr(ui_session.app.AGENT_FUNCTION, "authorize_ui_session_mint", authorize_mint)

    response = client.post(
        f"{prefix}/ui-session",
        headers={"x-api-key": caller_key, "Authorization": "Bearer user-token-canary"},
    )

    assert response.status_code == status.HTTP_200_OK
    assert response.headers["cache-control"] == "no-store"
    assert set(response.json()) == {"token", "expires_at"}
    assert response.json()["token"] == minted_token
    assert response.json()["expires_at"] == expires_at
    assert authorizations == [(organization_id, "user-token-canary")]
    mint_token.assert_awaited_once_with(organization_id)


def test_ui_session_route_returns_not_found_when_org_disappears(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    caller_key = "caller-api-key-canary"
    organization_id = "missing-org-id"
    organizations = SimpleNamespace(get_organization=AsyncMock(return_value=None))
    database = SimpleNamespace(organizations=organizations)

    async def resolve_org(
        api_key: str,
        _db: object,
        token_types: tuple[OrganizationAuthTokenType, ...],
        **_kwargs: object,
    ) -> object:
        assert api_key == caller_key
        assert token_types == (OrganizationAuthTokenType.api,)
        return SimpleNamespace(organization=SimpleNamespace(organization_id=organization_id))

    monkeypatch.setattr(ui_session.app, "DATABASE", database)
    monkeypatch.setattr(ui_session, "resolve_org_from_api_key", resolve_org)

    response = client.post("/v1/ui-session", headers={"x-api-key": caller_key})

    assert response.status_code == status.HTTP_404_NOT_FOUND
    assert response.json() == {"detail": "Organization not found"}
    organizations.get_organization.assert_awaited_once_with(organization_id)


def test_ui_session_route_rejects_ui_session_credential(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_credential = "ui-session-credential-canary"

    async def reject_session(
        api_key: str,
        _db: object,
        token_types: tuple[OrganizationAuthTokenType, ...],
        **_kwargs: object,
    ) -> object:
        assert api_key == session_credential
        assert token_types == (OrganizationAuthTokenType.api,)
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid credentials")

    mint_token = AsyncMock()
    monkeypatch.setattr(ui_session, "resolve_org_from_api_key", reject_session)
    monkeypatch.setattr(ui_session, "create_org_ui_session_token", mint_token)

    response = client.post("/v1/ui-session", headers={"x-api-key": session_credential})

    assert response.status_code == status.HTTP_403_FORBIDDEN
    mint_token.assert_not_awaited()

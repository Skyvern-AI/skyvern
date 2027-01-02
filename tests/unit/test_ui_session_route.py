from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException, status
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

from skyvern.exceptions import SkyvernHTTPException
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.api_app import handle_skyvern_http_exception
from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType
from skyvern.forge.sdk.routes import ui_session
from tests.unit.shared_route_app import shared_route_app


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    fastapi_app = shared_route_app(monkeypatch)
    fastapi_app.add_exception_handler(SkyvernHTTPException, handle_skyvern_http_exception)
    return TestClient(fastapi_app)


class _VerifyingAgentFunction(AgentFunction):
    async def authorize_ui_session_mint(self, organization_id: str, bearer_token: str | None) -> None:
        if (organization_id, bearer_token) != ("org-ui-session-route", "verified-user-canary"):
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Sign in to start a UI session")


@pytest.mark.parametrize("prefix", ["/v1", "/api/v1"])
@pytest.mark.parametrize(
    ("agent_function", "authorization", "refusal"),
    [
        pytest.param(AgentFunction(), None, None, id="no-credential"),
        pytest.param(AgentFunction(), "Basic dXNlcjpwYXNz", None, id="basic-auth-from-a-proxy"),
        pytest.param(
            AgentFunction(), "Bearer unknown-user-canary", "sign_in_not_supported", id="build-cannot-verify-credential"
        ),
        pytest.param(_VerifyingAgentFunction(), "Bearer verified-user-canary", None, id="build-verifies-credential"),
    ],
)
def test_ui_session_route_refuses_a_credential_the_build_cannot_verify(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
    prefix: str,
    agent_function: AgentFunction,
    authorization: str | None,
    refusal: str | None,
) -> None:
    """Catches a build that accepts a sign-in credential it did not verify."""
    caller_key = "caller-api-key-canary"
    organization_id = "org-ui-session-route"
    expires_at = 1_893_456_789
    minted_for: list[str] = []

    async def resolve_org(
        api_key: str,
        _db: object,
        token_types: tuple[OrganizationAuthTokenType, ...],
        **_kwargs: object,
    ) -> object:
        assert api_key == caller_key
        assert token_types == (OrganizationAuthTokenType.api,)
        return SimpleNamespace(
            organization=SimpleNamespace(organization_id=organization_id), token=SimpleNamespace(id="oat_1")
        )

    async def mint_token(minted_organization_id: str) -> tuple[object, int]:
        minted_for.append(minted_organization_id)
        return SimpleNamespace(token=f"session-for-{minted_organization_id}"), expires_at

    monkeypatch.setattr(ui_session, "resolve_org_from_api_key", resolve_org)
    monkeypatch.setattr(ui_session, "create_org_ui_session_token", mint_token)
    monkeypatch.setattr(ui_session.app, "AGENT_FUNCTION", agent_function)

    headers = {"x-api-key": caller_key}
    if authorization:
        headers["Authorization"] = authorization
    with capture_logs() as logs:
        response = client.post(f"{prefix}/ui-session", headers=headers)

    if refusal:
        assert response.status_code == status.HTTP_401_UNAUTHORIZED
        assert response.json()["error_code"] == refusal
        assert minted_for == []
        assert any(record["log_level"] == "warning" for record in logs)
        assert "unknown-user-canary" not in f"{logs}{response.text}"
        return
    assert response.status_code == status.HTTP_200_OK
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"token": f"session-for-{organization_id}", "expires_at": expires_at}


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
        return SimpleNamespace(
            organization=SimpleNamespace(organization_id=organization_id), token=SimpleNamespace(id="oat_1")
        )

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

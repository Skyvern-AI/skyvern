from __future__ import annotations

import asyncio
import base64
import hashlib
import json
from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException
from fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.types import Message

from skyvern.cli.core import client as client_mod
from skyvern.cli.core import ember_sessions, mcp_http_auth, session_manager
from skyvern.cli.core.result import BrowserContext
from skyvern.forge import request_logging

_TEST_BASE_URL = "http://testserver"


@pytest.fixture(autouse=True)
def _reset_auth_context() -> Iterator[None]:
    client_mod._api_key_override.set(None)
    session_manager._current_session.set(None)
    session_manager._global_session = None
    ember_sessions._ember_sessions.clear()
    session_manager._organization_sessions.clear()
    session_manager._current_organization_id.set(None)
    session_manager.set_stateless_http_mode(False)
    mcp_http_auth._auth_db = None
    mcp_http_auth._api_key_validation_cache.clear()
    mcp_http_auth._API_KEY_CACHE_TTL_SECONDS = 30.0
    mcp_http_auth._API_KEY_CACHE_MAX_SIZE = 1024
    mcp_http_auth._MAX_VALIDATION_RETRIES = 2
    mcp_http_auth._RETRY_DELAY_SECONDS = 0.0  # no delay in tests
    mcp_http_auth.set_scoped_mcp_resources_enabled(False)
    try:
        yield
    finally:
        mcp_http_auth.set_scoped_mcp_resources_enabled(False)


async def _echo_request_context(request: Request) -> JSONResponse:
    return JSONResponse(
        {
            "api_key": client_mod.get_active_api_key(),
            "organization_id": getattr(request.state, "organization_id", None),
        }
    )


def _build_validation(
    organization_id: str,
) -> mcp_http_auth.MCPAPIKeyValidation:
    return mcp_http_auth.MCPAPIKeyValidation(
        organization_id=organization_id,
        token_type=mcp_http_auth.OrganizationAuthTokenType.api,
    )


def _build_resolved_validation(
    organization_id: str,
) -> SimpleNamespace:
    return SimpleNamespace(
        organization=SimpleNamespace(organization_id=organization_id),
        token=SimpleNamespace(
            id="oat_test",
            token_type=mcp_http_auth.OrganizationAuthTokenType.api,
            key_lookup_digest=None,
        ),
    )


def _build_test_app() -> Starlette:
    return Starlette(
        routes=[Route("/mcp", endpoint=_echo_request_context, methods=["GET", "HEAD", "POST"])],
        middleware=[Middleware(mcp_http_auth.MCPAPIKeyMiddleware)],
    )


def _jwtish_token(
    *,
    header: dict[str, object] | None = None,
    payload: dict[str, object] | None = None,
) -> str:
    def _encode(segment: dict[str, object]) -> str:
        return base64.urlsafe_b64encode(json.dumps(segment, separators=(",", ":")).encode()).rstrip(b"=").decode()

    encoded_header = _encode(header or {"alg": "RS256", "typ": "JWT"})
    encoded_payload = _encode(payload or {"sub": "user_123"})
    return f"{encoded_header}.{encoded_payload}.signature"


async def _request(
    app: Starlette,
    method: str,
    path: str,
    **kwargs: object,
) -> httpx.Response:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=_TEST_BASE_URL) as client:
        return await client.request(method, path, **kwargs)


def _stub_auth_db(monkeypatch: pytest.MonkeyPatch, db: object) -> None:
    monkeypatch.setattr(mcp_http_auth, "get_auth_db", lambda: db)


def _expected_oauth_challenge(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(mcp_http_auth.settings, "SKYVERN_BASE_URL", "https://api.skyvern.com")
    return mcp_http_auth._oauth_challenge_header()


@pytest.mark.asyncio
async def test_mcp_http_auth_rejects_missing_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _build_test_app()
    expected_challenge = _expected_oauth_challenge(monkeypatch)

    response = await _request(app, "POST", "/mcp", json={})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"
    assert response.json()["error"]["message"] == mcp_http_auth._MISSING_CREDENTIALS_MESSAGE
    assert "Configure" in response.json()["error"]["message"]
    assert response.headers["www-authenticate"] == expected_challenge
    assert response.headers["access-control-expose-headers"] == "WWW-Authenticate"


@pytest.mark.parametrize("api_key", ["", "   "])
@pytest.mark.asyncio
async def test_mcp_http_auth_rejects_empty_api_key_without_oauth_challenge(
    monkeypatch: pytest.MonkeyPatch,
    api_key: str,
) -> None:
    validate_api_key = AsyncMock(side_effect=AssertionError("empty API key should not be validated"))
    monkeypatch.setattr(mcp_http_auth, "validate_mcp_api_key", validate_api_key)
    app = _build_test_app()

    response = await _request(app, "POST", "/mcp", headers={"x-api-key": api_key}, json={})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"
    assert response.json()["error"]["message"] == mcp_http_auth._EMPTY_API_KEY_MESSAGE
    assert "Configure" in response.json()["error"]["message"]
    assert "www-authenticate" not in response.headers
    validate_api_key.assert_not_awaited()


@pytest.mark.parametrize("bearer_token", ["", "   "])
@pytest.mark.asyncio
async def test_mcp_http_auth_rejects_empty_bearer_with_oauth_challenge(
    monkeypatch: pytest.MonkeyPatch,
    bearer_token: str,
) -> None:
    validate_oauth_token = AsyncMock(side_effect=AssertionError("empty Bearer token should not be validated"))
    validate_api_key = AsyncMock(side_effect=AssertionError("empty Bearer token should not be validated"))
    monkeypatch.setattr(mcp_http_auth, "validate_mcp_oauth_token", validate_oauth_token)
    monkeypatch.setattr(mcp_http_auth, "validate_mcp_api_key", validate_api_key)
    app = _build_test_app()
    expected_challenge = _expected_oauth_challenge(monkeypatch)

    response = await _request(app, "POST", "/mcp", headers={"authorization": f"Bearer {bearer_token}"}, json={})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"
    assert response.json()["error"]["message"] == mcp_http_auth._EMPTY_BEARER_MESSAGE
    assert "Configure" in response.json()["error"]["message"]
    assert response.headers["www-authenticate"] == expected_challenge
    assert response.headers["access-control-expose-headers"] == "WWW-Authenticate"
    validate_oauth_token.assert_not_awaited()
    validate_api_key.assert_not_awaited()


@pytest.mark.asyncio
async def test_mcp_http_auth_head_request_exposes_oauth_challenge(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _build_test_app()
    expected_challenge = _expected_oauth_challenge(monkeypatch)

    response = await _request(app, "HEAD", "/mcp")

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == expected_challenge
    assert response.headers["access-control-expose-headers"] == "WWW-Authenticate"


@pytest.mark.asyncio
async def test_mcp_http_auth_allows_health_checks_without_api_key() -> None:
    app = _build_test_app()

    response = await _request(app, "GET", "/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


@pytest.mark.asyncio
async def test_mcp_http_auth_rejects_invalid_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mcp_http_auth,
        "validate_mcp_api_key",
        AsyncMock(side_effect=HTTPException(status_code=403, detail="Invalid credentials")),
    )
    app = _build_test_app()

    response = await _request(app, "POST", "/mcp", headers={"x-api-key": "bad-key"}, json={})

    assert response.status_code == 401
    assert response.json()["error"]["code"] == "UNAUTHORIZED"
    assert response.json()["error"]["message"] == mcp_http_auth._INVALID_API_KEY_MESSAGE
    assert "Configure" in response.json()["error"]["message"]
    assert "www-authenticate" not in response.headers


@pytest.mark.asyncio
async def test_mcp_http_auth_returns_500_on_non_auth_http_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mcp_http_auth,
        "validate_mcp_api_key",
        AsyncMock(side_effect=HTTPException(status_code=500, detail="db down")),
    )
    app = _build_test_app()

    response = await _request(app, "POST", "/mcp", headers={"x-api-key": "sk_live_abc"}, json={})

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"


@pytest.mark.asyncio
async def test_mcp_http_auth_returns_503_on_transient_validation_exhaustion(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mcp_http_auth,
        "validate_mcp_api_key",
        AsyncMock(side_effect=HTTPException(status_code=503, detail="API key validation temporarily unavailable")),
    )
    app = _build_test_app()

    response = await _request(app, "POST", "/mcp", headers={"x-api-key": "sk_live_abc"}, json={})

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert response.json()["error"]["message"] == "API key validation temporarily unavailable"


@pytest.mark.asyncio
async def test_mcp_http_auth_returns_500_on_unexpected_validation_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mcp_http_auth,
        "validate_mcp_api_key",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    app = _build_test_app()

    response = await _request(app, "POST", "/mcp", headers={"x-api-key": "sk_live_abc"}, json={})

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"


@pytest.mark.asyncio
async def test_mcp_http_auth_sets_request_scoped_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mcp_http_auth,
        "validate_mcp_api_key",
        AsyncMock(return_value=_build_validation("org_123")),
    )
    app = _build_test_app()

    response = await _request(app, "POST", "/mcp", headers={"x-api-key": "sk_live_abc"}, json={})

    assert response.status_code == 200
    assert response.json() == {
        "api_key": "sk_live_abc",
        "organization_id": "org_123",
    }
    assert client_mod.get_active_api_key() != "sk_live_abc"


@pytest.mark.asyncio
async def test_stateful_http_session_is_scoped_to_authenticated_organization_with_exact_session_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = "pbs_owned_session"
    first_browser = SimpleNamespace(owner="first")
    denied_connection = AsyncMock(side_effect=PermissionError("session is not owned by this organization"))
    monkeypatch.setattr(
        session_manager,
        "get_skyvern",
        lambda: SimpleNamespace(connect_to_cloud_browser_session=denied_connection),
    )

    async def session_endpoint(request: Request) -> JSONResponse:
        payload = await request.json()
        if payload["action"] == "seed":
            state = session_manager.SessionState(
                browser=first_browser,
                context=BrowserContext(mode="cloud_session", session_id=session_id),
                api_key_hash=session_manager.active_api_key_hash(),
            )
            session_manager.set_current_session(state)
            ember_sessions.register_ember_session(session_id, state, organization_id="org_first")
            return JSONResponse({"owner": first_browser.owner})

        try:
            browser, _ = await session_manager.resolve_browser(session_id=payload["session_id"])
        except PermissionError:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        return JSONResponse({"owner": browser.owner})

    app = Starlette(
        routes=[Route("/mcp", endpoint=session_endpoint, methods=["POST"])],
        middleware=[Middleware(mcp_http_auth.MCPAPIKeyMiddleware)],
    )
    shared_api_key = "sk_shared_test_key"
    validate_oauth_token = AsyncMock(
        side_effect=[
            SimpleNamespace(validation=_build_validation("org_first"), api_key=shared_api_key),
            SimpleNamespace(validation=_build_validation("org_second"), api_key=shared_api_key),
        ]
    )
    monkeypatch.setattr(mcp_http_auth, "validate_mcp_oauth_token", validate_oauth_token)

    first_response = await _request(
        app,
        "POST",
        "/mcp",
        headers={"authorization": f"Bearer {_jwtish_token(payload={'sub': 'first'})}"},
        json={"action": "seed"},
    )
    second_response = await _request(
        app,
        "POST",
        "/mcp",
        headers={"authorization": f"Bearer {_jwtish_token(payload={'sub': 'second'})}"},
        json={"action": "resolve", "session_id": session_id},
    )

    assert first_response.status_code == 200
    assert second_response.status_code == 403
    assert denied_connection.await_count == 1
    assert session_manager._current_session.get() is None


def test_stateful_fastmcp_transport_rejects_exact_session_id_from_another_organization(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = FastMCP("session-owner-test")

    @server.tool
    async def session_owner() -> str:
        return session_manager._current_organization_id.get() or "missing"

    validations = {
        "sk_org_first": _build_validation("org_first"),
        "sk_org_first_rotated": _build_validation("org_first"),
        "sk_org_second": _build_validation("org_second"),
    }

    async def validate_api_key(api_key: str, **_: object) -> mcp_http_auth.MCPAPIKeyValidation:
        return validations[api_key]

    monkeypatch.setattr(mcp_http_auth, "validate_mcp_api_key", validate_api_key)
    app = server.http_app(
        path="/",
        middleware=[Middleware(mcp_http_auth.MCPAPIKeyMiddleware)],
        stateless_http=False,
        json_response=True,
    )
    initialize_request = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }
    tool_request = {
        "jsonrpc": "2.0",
        "id": 2,
        "method": "tools/call",
        "params": {"name": "session_owner", "arguments": {}},
    }
    headers = {
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
    }

    with TestClient(app) as client:
        initialize_response = client.post(
            "/",
            headers={**headers, "x-api-key": "sk_org_first"},
            json=initialize_request,
        )
        session_id = initialize_response.headers["mcp-session-id"]
        rotated_credential_response = client.post(
            "/",
            headers={
                **headers,
                "x-api-key": "sk_org_first_rotated",
                "mcp-session-id": session_id,
            },
            json=tool_request,
        )
        hijack_response = client.post(
            "/",
            headers={
                **headers,
                "x-api-key": "sk_org_second",
                "mcp-session-id": session_id,
            },
            json=tool_request,
        )

    assert initialize_response.status_code == 200
    assert rotated_credential_response.status_code == 404
    assert rotated_credential_response.json()["error"]["message"] == "Session not found"
    assert hijack_response.status_code == 404
    assert hijack_response.json()["error"]["message"] == "Session not found"
    assert session_manager._current_session.get() is None
    assert session_manager._current_organization_id.get() is None


def test_stateless_transport_serves_both_protocol_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    """An SDK upgrade must not lock out initialize clients, nor cut off a running tool when the connection drops."""
    server = FastMCP("protocol-version-test")
    tool_started = asyncio.Event()
    finished: list[str] = []

    @server.tool
    async def slow(version: str) -> None:
        tool_started.set()
        await asyncio.sleep(0.2)
        finished.append(version)

    monkeypatch.setattr(mcp_http_auth, "validate_mcp_api_key", AsyncMock(return_value=_build_validation("org_pv")))
    middleware = [Middleware(mcp_http_auth.MCPAPIKeyMiddleware)]
    app = server.http_app(path="/", middleware=middleware, stateless_http=True, json_response=True)

    headers = {
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
        "x-api-key": "sk_pv",
    }
    modern_meta = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientInfo": {"name": "test-client", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    with TestClient(app) as client:
        discovery_response = client.post(
            "/",
            headers={
                **headers,
                "mcp-protocol-version": "2026-07-28",
                "mcp-method": "server/discover",
            },
            json={
                "jsonrpc": "2.0",
                "id": "discover-1",
                "method": "server/discover",
                "params": {"_meta": modern_meta},
            },
        )
        legacy_response = client.post(
            "/",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test-client", "version": "1"},
                },
            },
        )
        legacy_tools_response = client.post(
            "/",
            headers={**headers, "mcp-protocol-version": "2025-11-25"},
            json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
        )

    assert discovery_response.status_code == 200
    assert discovery_response.json()["result"]["supportedVersions"] == ["2026-07-28"]
    assert legacy_response.status_code == 200
    assert legacy_response.json()["result"]["protocolVersion"] == "2025-11-25"
    assert legacy_tools_response.status_code == 200
    assert [tool["name"] for tool in legacy_tools_response.json()["result"]["tools"]] == ["slow"]

    streaming_app = server.http_app(path="/", middleware=middleware, stateless_http=True)

    async def leave_during_call(version: str) -> None:
        tool_started.clear()
        params = {"name": "slow", "arguments": {"version": version}, "_meta": modern_meta}
        body = json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": params}).encode()
        call_headers = {**headers, "mcp-protocol-version": version, "mcp-method": "tools/call", "mcp-name": "slow"}
        messages: Iterator[Message] = iter([{"type": "http.request", "body": body}, {"type": "http.disconnect"}])

        async def receive() -> Message:
            message = next(messages)
            if message["type"] == "http.disconnect":
                await tool_started.wait()
            return message

        async def send(_message: Message) -> None:
            pass

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/",
            "query_string": b"",
            "headers": [(name.encode(), value.encode()) for name, value in call_headers.items()],
        }
        await streaming_app(scope, receive, send)

    with TestClient(streaming_app) as client:
        client.portal.call(leave_during_call, "2025-11-25")
        client.portal.call(leave_during_call, "2026-07-28")

    assert finished == ["2025-11-25", "2026-07-28"]


@pytest.mark.asyncio
async def test_validate_mcp_api_key_uses_ttl_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0
    revalidate_calls = 0

    async def _resolve(_api_key: str, _db: object, **_: object) -> object:
        nonlocal calls
        calls += 1
        return _build_resolved_validation("org_cached")

    async def _revalidate(*_: object, **__: object) -> None:
        nonlocal revalidate_calls
        revalidate_calls += 1
        return None

    monkeypatch.setattr(mcp_http_auth, "resolve_org_from_api_key", _resolve)
    monkeypatch.setattr(mcp_http_auth, "revalidate_api_key_state", _revalidate, raising=False)
    _stub_auth_db(monkeypatch, object())

    first = await mcp_http_auth.validate_mcp_api_key("sk_test_cache")
    second = await mcp_http_auth.validate_mcp_api_key("sk_test_cache")

    assert first.organization_id == "org_cached"
    assert second.organization_id == "org_cached"
    assert calls == 1
    assert revalidate_calls == 1


@pytest.mark.asyncio
async def test_validate_mcp_api_key_cache_expires(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def _resolve(_api_key: str, _db: object, **_: object) -> object:
        nonlocal calls
        calls += 1
        return _build_resolved_validation(f"org_{calls}")

    monkeypatch.setattr(mcp_http_auth, "resolve_org_from_api_key", _resolve)
    _stub_auth_db(monkeypatch, object())

    first = await mcp_http_auth.validate_mcp_api_key("sk_test_cache_expire")
    cache_key = mcp_http_auth.cache_key("sk_test_cache_expire")
    mcp_http_auth._api_key_validation_cache[cache_key] = (first, 0.0)
    second = await mcp_http_auth.validate_mcp_api_key("sk_test_cache_expire")

    assert first.organization_id == "org_1"
    assert second.organization_id == "org_2"
    assert calls == 2


@pytest.mark.asyncio
async def test_validate_mcp_api_key_negative_caches_auth_failures(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def _resolve(api_key: str, _db: object, **_: object) -> object:
        nonlocal calls
        calls += 1
        raise HTTPException(status_code=401, detail="Invalid credentials")

    monkeypatch.setattr(mcp_http_auth, "resolve_org_from_api_key", _resolve)
    _stub_auth_db(monkeypatch, object())

    with pytest.raises(HTTPException, match="Invalid credentials"):
        await mcp_http_auth.validate_mcp_api_key("sk_test_auth_failure")

    with pytest.raises(HTTPException, match="Invalid API key"):
        await mcp_http_auth.validate_mcp_api_key("sk_test_auth_failure")

    assert calls == 1


@pytest.mark.asyncio
async def test_validate_mcp_api_key_retries_transient_failure_without_negative_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_calls = 0
    revalidate_calls = 0

    async def _resolve(_api_key: str, _db: object, **_: object) -> object:
        nonlocal resolve_calls
        resolve_calls += 1
        if resolve_calls == 1:
            raise RuntimeError("transient db error")
        validation = _build_resolved_validation("org_recovered")
        validation.token.key_lookup_digest = "present"
        return validation

    async def _revalidate(*_: object, **__: object) -> None:
        nonlocal revalidate_calls
        revalidate_calls += 1
        if revalidate_calls == 1:
            raise RuntimeError("transient db error")

    monkeypatch.setattr(mcp_http_auth, "resolve_org_from_api_key", _resolve)
    monkeypatch.setattr(mcp_http_auth, "revalidate_api_key_state", _revalidate, raising=False)
    _stub_auth_db(monkeypatch, object())

    recovered_org = await mcp_http_auth.validate_mcp_api_key("sk_test_transient")
    cached_org = await mcp_http_auth.validate_mcp_api_key("sk_test_transient")

    cache_key = mcp_http_auth.cache_key("sk_test_transient")
    assert mcp_http_auth._api_key_validation_cache[cache_key][0].organization_id == "org_recovered"

    assert recovered_org.organization_id == "org_recovered"
    assert cached_org.organization_id == "org_recovered"
    assert resolve_calls == 2
    assert revalidate_calls == 2


@pytest.mark.asyncio
async def test_validate_mcp_api_key_cache_keeps_keys_apart_without_key_stretching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _no_key_stretching(*_: object, **__: object) -> bytes:
        raise AssertionError("the API-key cache fingerprint must not run a key-derivation function per request")

    monkeypatch.setattr(hashlib, "pbkdf2_hmac", _no_key_stretching)
    # Real API keys share a long JWT header prefix, so a fingerprint that truncates its input would collide here.
    shared_prefix = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9."
    orgs_by_key = {shared_prefix + "a": "org_a", shared_prefix + "b": "org_b"}
    invalid_key = shared_prefix + "c"
    resolved_keys: list[str] = []

    async def _resolve(api_key: str, _db: object, **_: object) -> object:
        resolved_keys.append(api_key)
        if api_key not in orgs_by_key:
            raise HTTPException(status_code=401, detail="Invalid credentials")
        return _build_resolved_validation(orgs_by_key[api_key])

    monkeypatch.setattr(mcp_http_auth, "resolve_org_from_api_key", _resolve)
    monkeypatch.setattr(mcp_http_auth, "revalidate_api_key_state", AsyncMock(return_value=None))
    _stub_auth_db(monkeypatch, object())

    for _ in range(2):
        for api_key, organization_id in orgs_by_key.items():
            assert (await mcp_http_auth.validate_mcp_api_key(api_key)).organization_id == organization_id
        with pytest.raises(HTTPException) as exc_info:
            await mcp_http_auth.validate_mcp_api_key(invalid_key)
        assert exc_info.value.status_code == 401

    assert sorted(resolved_keys) == sorted([*orgs_by_key, invalid_key])


def test_profile_to_mcp_url_normalizes_base_variants() -> None:
    # Canonical form has no trailing slash so the advertised MCP resource URI
    # matches what clients send during RFC 8707 audience / RFC 9728
    # protected-resource comparison.
    assert mcp_http_auth._canonical_mcp_url("https://api.skyvern.com") == "https://api.skyvern.com/mcp"
    assert mcp_http_auth._canonical_mcp_url("https://api.skyvern.com/") == "https://api.skyvern.com/mcp"
    assert mcp_http_auth._canonical_mcp_url("https://api.skyvern.com/mcp") == "https://api.skyvern.com/mcp"
    assert mcp_http_auth._canonical_mcp_url("https://api.skyvern.com/mcp/") == "https://api.skyvern.com/mcp"


def test_resource_metadata_url_normalizes_base_variants() -> None:
    assert (
        mcp_http_auth._canonical_resource_metadata_url("https://api.skyvern.com")
        == "https://api.skyvern.com/.well-known/oauth-protected-resource/mcp"
    )
    assert (
        mcp_http_auth._canonical_resource_metadata_url("https://api.skyvern.com/mcp/")
        == "https://api.skyvern.com/.well-known/oauth-protected-resource/mcp"
    )


def test_validate_token_audience_rejects_wrong_resource() -> None:
    with pytest.raises(HTTPException, match="Token audience is not valid for this MCP resource"):
        mcp_http_auth._validate_token_audience(
            {"aud": ["https://some-other-resource.example.com/mcp/"]},
            "https://api.skyvern.com/mcp/",
        )


def test_validate_token_audience_tolerates_trailing_slash_mismatch() -> None:
    # Token audience minted against the slashed form must still validate when
    # the canonical (slashless) expected_resource is used, and vice versa.
    mcp_http_auth._validate_token_audience(
        {"aud": ["https://api.skyvern.com/mcp/"]},
        "https://api.skyvern.com/mcp",
    )
    mcp_http_auth._validate_token_audience(
        {"aud": ["https://api.skyvern.com/mcp"]},
        "https://api.skyvern.com/mcp/",
    )


def test_validate_token_audience_rejects_scoped_resource_suffix_by_default() -> None:
    with pytest.raises(HTTPException, match="Token audience is not valid for this MCP resource"):
        mcp_http_auth._validate_token_audience(
            {"aud": ["https://api.skyvern.com/mcp/x/operate"]},
            "https://api.skyvern.com/mcp",
        )


def test_validate_token_audience_tolerates_scoped_resource_suffix_when_enabled() -> None:
    mcp_http_auth.set_scoped_mcp_resources_enabled(True)
    mcp_http_auth._validate_token_audience(
        {"aud": ["https://api.skyvern.com/mcp/x/operate"]},
        "https://api.skyvern.com/mcp",
    )
    mcp_http_auth._validate_token_audience(
        {"aud": ["https://api.skyvern.com/mcp"]},
        "https://api.skyvern.com/mcp/x/operate",
    )


@pytest.mark.parametrize(
    "audience",
    [
        "https://evil.example/mcp/x/operate",
        "https://api.skyvern.com/mcp/x/../admin",
        "https://api.skyvern.com/mcp/x//operate",
        "https://api.skyvern.com/mcp/x/OPERATE",
        "https://api.skyvern.com/mcp/x/a/x/b",
    ],
)
def test_validate_token_audience_rejects_invalid_scoped_resource_suffix(audience: str) -> None:
    with pytest.raises(HTTPException, match="Token audience is not valid for this MCP resource"):
        mcp_http_auth._validate_token_audience({"aud": [audience]}, "https://api.skyvern.com/mcp")


def test_validate_token_resource_claim_tolerates_trailing_slash_mismatch() -> None:
    # Same normalization applies to the RFC 8707 `resource` claim.
    mcp_http_auth._validate_token_resource_claims(
        {"resource": "https://api.skyvern.com/mcp/"},
        "https://api.skyvern.com/mcp",
    )
    mcp_http_auth._validate_token_resource_claims(
        {"resource": "https://api.skyvern.com/mcp"},
        "https://api.skyvern.com/mcp/",
    )


def test_validate_token_resource_claim_rejects_scoped_resource_suffix_by_default() -> None:
    with pytest.raises(HTTPException, match="Token resource is not valid for this MCP resource"):
        mcp_http_auth._validate_token_resource_claims(
            {"resource": "https://api.skyvern.com/mcp/x/browser/"},
            "https://api.skyvern.com/mcp",
        )


def test_validate_token_resource_claim_tolerates_scoped_resource_suffix_when_enabled() -> None:
    mcp_http_auth.set_scoped_mcp_resources_enabled(True)
    mcp_http_auth._validate_token_resource_claims(
        {"resource": "https://api.skyvern.com/mcp/x/browser/"},
        "https://api.skyvern.com/mcp",
    )
    mcp_http_auth._validate_token_resource_claims(
        {"resource": "https://api.skyvern.com/mcp"},
        "https://api.skyvern.com/mcp/x/browser/",
    )


def test_validate_token_audience_rejects_missing_aud() -> None:
    # Payload without any `aud` key at all must reject — the `any(...)` check
    # on an empty audience list cannot match the expected resource.
    with pytest.raises(HTTPException, match="Token audience is not valid for this MCP resource"):
        mcp_http_auth._validate_token_audience({}, "https://api.skyvern.com/mcp")


def test_validate_token_audience_rejects_none_aud() -> None:
    with pytest.raises(HTTPException, match="Token audience is not valid for this MCP resource"):
        mcp_http_auth._validate_token_audience({"aud": None}, "https://api.skyvern.com/mcp")


def test_validate_token_audience_rejects_empty_list_aud() -> None:
    with pytest.raises(HTTPException, match="Token audience is not valid for this MCP resource"):
        mcp_http_auth._validate_token_audience({"aud": []}, "https://api.skyvern.com/mcp")


def test_validate_token_audience_filters_non_string_list_items() -> None:
    # Non-string items inside the `aud` array are silently dropped (per the
    # asymmetry documented in _validate_token_audience); with only garbage in
    # the list, there is nothing to match against the expected resource.
    with pytest.raises(HTTPException, match="Token audience is not valid for this MCP resource"):
        mcp_http_auth._validate_token_audience({"aud": [42, None, {}]}, "https://api.skyvern.com/mcp")


def test_validate_token_audience_rejects_different_path_despite_normalization() -> None:
    # Guards against a future refactor broadening rstrip normalization into a
    # prefix / startswith check. `/mcp-other/` is not a slash-variant of
    # `/mcp` and must be rejected.
    with pytest.raises(HTTPException, match="Token audience is not valid for this MCP resource"):
        mcp_http_auth._validate_token_audience(
            {"aud": ["https://api.skyvern.com/mcp-other/"]},
            "https://api.skyvern.com/mcp",
        )


def test_validate_token_resource_claim_rejects_different_path_despite_normalization() -> None:
    # Same boundary guard for the `resource` claim.
    with pytest.raises(HTTPException, match="Token resource is not valid for this MCP resource"):
        mcp_http_auth._validate_token_resource_claims(
            {"resource": "https://api.skyvern.com/mcp-other/"},
            "https://api.skyvern.com/mcp",
        )


def test_validate_token_resource_claim_rejects_non_string_claim() -> None:
    # Explicit type guard: a non-string `resource` claim is a malformed token,
    # not a slash-variant of the expected value, and gets its own error detail
    # so the cause is obvious in logs.
    with pytest.raises(HTTPException, match="Token resource claim must be a string"):
        mcp_http_auth._validate_token_resource_claims(
            {"resource": 42},
            "https://api.skyvern.com/mcp",
        )


def test_looks_like_jwt_rejects_dotted_opaque_token() -> None:
    assert mcp_http_auth._looks_like_jwt("opaque.with.dots") is False


def test_validate_oauth_token_contract_rejects_invalid_issuer() -> None:
    with pytest.raises(HTTPException, match="Token issuer is not valid for this MCP resource"):
        mcp_http_auth._validate_oauth_token_contract(
            {
                "iss": "https://wrong-issuer.example.com",
                "aud": ["https://api.skyvern.com/mcp/"],
            },
            expected_resource="https://api.skyvern.com/mcp/",
            expected_issuer="https://clerk.example.com",
        )


def test_validate_oauth_token_contract_rejects_wrong_audience() -> None:
    # Guards the `verify_aud=False` decode path: a token whose `aud` points at a
    # different resource must still fail _validate_oauth_token_contract, since
    # PyJWT's built-in audience check is intentionally skipped in favor of the
    # slash-normalizing comparison here.
    with pytest.raises(HTTPException, match="Token audience is not valid for this MCP resource"):
        mcp_http_auth._validate_oauth_token_contract(
            {
                "iss": "https://clerk.example.com",
                "aud": ["https://other-service.example.com"],
            },
            expected_resource="https://api.skyvern.com/mcp/",
            expected_issuer="https://clerk.example.com",
        )


def test_validate_oauth_token_contract_rejects_mismatched_resource_claim() -> None:
    with pytest.raises(HTTPException, match="Token resource is not valid for this MCP resource"):
        mcp_http_auth._validate_oauth_token_contract(
            {
                "iss": "https://clerk.example.com",
                "aud": ["https://api.skyvern.com/mcp/"],
                "resource": "https://api.skyvern.com/other/",
            },
            expected_resource="https://api.skyvern.com/mcp/",
            expected_issuer="https://clerk.example.com",
        )


def test_validate_oauth_token_contract_accepts_valid_jwt_claims() -> None:
    mcp_http_auth._validate_oauth_token_contract(
        {
            "iss": "https://clerk.example.com/",
            "aud": ["https://api.skyvern.com/mcp/"],
            "resource": "https://api.skyvern.com/mcp/",
        },
        expected_resource="https://api.skyvern.com/mcp/",
        expected_issuer="https://clerk.example.com",
    )


@pytest.mark.asyncio
async def test_validate_mcp_oauth_token_rejects_wrong_audience_on_full_jwt_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from jwt.algorithms import RSAAlgorithm

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    public_jwk = json.loads(RSAAlgorithm.to_jwk(private_key.public_key()))
    token = jwt.encode(
        {
            "iss": "https://clerk.example.com",
            "aud": ["https://other-service.example.com"],
            "resource": "https://api.skyvern.com/mcp/",
            "sub": "user_123",
            "org_id": "clerk_org_jwt",
        },
        private_key,
        algorithm="RS256",
        headers={"typ": "JWT"},
    )
    fake_db = SimpleNamespace(
        get_organization_entities=AsyncMock(),
        get_valid_org_auth_token=AsyncMock(),
    )
    _stub_auth_db(monkeypatch, fake_db)
    monkeypatch.setattr(mcp_http_auth, "_get_oauth_issuer_url", lambda: "https://clerk.example.com")
    monkeypatch.setattr(mcp_http_auth.settings, "SKYVERN_BASE_URL", "https://api.skyvern.com")
    monkeypatch.setattr(
        mcp_http_auth,
        "app",
        SimpleNamespace(
            AGENT_FUNCTION=SimpleNamespace(
                get_mcp_oauth_jwt_key=AsyncMock(return_value=public_jwk),
            )
        ),
    )

    with pytest.raises(HTTPException, match="Token audience is not valid for this MCP resource"):
        await mcp_http_auth.validate_mcp_oauth_token(token)

    fake_db.get_organization_entities.assert_not_awaited()
    fake_db.get_valid_org_auth_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_fetch_oauth_userinfo_returns_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mcp_http_auth,
        "aiohttp_request",
        AsyncMock(return_value=(200, {}, {"sub": "user_123", "email": "user@example.com"})),
    )

    payload = await mcp_http_auth._fetch_oauth_userinfo("opaque-token", "https://clerk.example.com")

    assert payload == {"sub": "user_123", "email": "user@example.com"}
    mcp_http_auth.aiohttp_request.assert_awaited_once_with(
        "GET",
        "https://clerk.example.com/oauth/userinfo",
        headers={"Authorization": "Bearer opaque-token"},
    )


@pytest.mark.asyncio
async def test_validate_mcp_oauth_token_rejects_opaque_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Opaque (non-JWT) bearer tokens cannot be audience-validated; we reject with 401."""
    fetch_userinfo = AsyncMock(return_value={"sub": "user_123"})
    monkeypatch.setattr(mcp_http_auth, "_fetch_oauth_userinfo", fetch_userinfo)
    monkeypatch.setattr(
        mcp_http_auth,
        "_get_oauth_issuer_url",
        lambda: "https://clerk.example.com",
    )
    monkeypatch.setattr(mcp_http_auth.settings, "SKYVERN_BASE_URL", "https://api.skyvern.com")

    with pytest.raises(HTTPException) as exc_info:
        await mcp_http_auth.validate_mcp_oauth_token("opaque-token")

    assert exc_info.value.status_code == 401
    assert "Opaque Bearer tokens" in exc_info.value.detail
    # The reject path must never call userinfo — we decide purely on shape.
    fetch_userinfo.assert_not_awaited()


@pytest.mark.asyncio
async def test_validate_mcp_oauth_token_rejects_dotted_opaque_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A token with dots but not a valid JWT header is still opaque and must be rejected."""
    fetch_userinfo = AsyncMock(return_value={"sub": "user_123"})
    monkeypatch.setattr(mcp_http_auth, "_fetch_oauth_userinfo", fetch_userinfo)
    monkeypatch.setattr(
        mcp_http_auth,
        "_get_oauth_issuer_url",
        lambda: "https://clerk.example.com",
    )
    monkeypatch.setattr(mcp_http_auth.settings, "SKYVERN_BASE_URL", "https://api.skyvern.com")

    with pytest.raises(HTTPException) as exc_info:
        await mcp_http_auth.validate_mcp_oauth_token("opaque.with.dots")

    assert exc_info.value.status_code == 401
    fetch_userinfo.assert_not_awaited()


@pytest.mark.asyncio
async def test_validate_mcp_oauth_token_does_not_negative_cache_503_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """A 503 from Clerk JWKS fetch must not be cached — the next call should retry."""
    monkeypatch.setattr(
        mcp_http_auth,
        "_get_oauth_issuer_url",
        lambda: "https://clerk.example.com",
    )
    _stub_auth_db(monkeypatch, object())
    monkeypatch.setattr(mcp_http_auth, "_looks_like_jwt", lambda _token: True)
    monkeypatch.setattr(
        mcp_http_auth,
        "app",
        SimpleNamespace(
            AGENT_FUNCTION=SimpleNamespace(
                get_mcp_oauth_jwt_key=AsyncMock(side_effect=RuntimeError("clerk down")),
            )
        ),
    )

    jwt_token = _jwtish_token()
    with pytest.raises(HTTPException) as exc_info:
        await mcp_http_auth.validate_mcp_oauth_token(jwt_token)

    assert exc_info.value.status_code == 503
    assert mcp_http_auth._oauth_cache_key(jwt_token) not in mcp_http_auth._api_key_validation_cache


@pytest.mark.asyncio
async def test_validate_mcp_oauth_token_negative_caches_401_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """An invalid-signature 401 should be negative-cached so repeated bad tokens are cheap."""
    import jwt
    from jwt.exceptions import InvalidSignatureError

    def _fake_decode(*_args: object, **_kwargs: object) -> dict[str, object]:
        raise InvalidSignatureError("bad signature")

    monkeypatch.setattr(jwt, "PyJWK", lambda key: key)
    monkeypatch.setattr(jwt, "decode", _fake_decode)
    monkeypatch.setattr(
        mcp_http_auth,
        "_get_oauth_issuer_url",
        lambda: "https://clerk.example.com",
    )
    _stub_auth_db(monkeypatch, object())
    monkeypatch.setattr(mcp_http_auth, "_looks_like_jwt", lambda _token: True)
    monkeypatch.setattr(
        mcp_http_auth,
        "app",
        SimpleNamespace(
            AGENT_FUNCTION=SimpleNamespace(
                get_mcp_oauth_jwt_key=AsyncMock(return_value="jwk"),
                resolve_mcp_oauth_member_api_key=AsyncMock(return_value=None),
            )
        ),
    )

    jwt_token = _jwtish_token()
    with pytest.raises(HTTPException) as exc_info:
        await mcp_http_auth.validate_mcp_oauth_token(jwt_token)

    assert exc_info.value.status_code == 401
    assert mcp_http_auth._oauth_cache_key(jwt_token) in mcp_http_auth._api_key_validation_cache


@pytest.mark.asyncio
async def test_validate_mcp_oauth_token_returns_401_when_cloud_jwk_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mcp_http_auth,
        "_get_oauth_issuer_url",
        lambda: "https://clerk.example.com",
    )
    _stub_auth_db(monkeypatch, object())
    monkeypatch.setattr(mcp_http_auth, "_looks_like_jwt", lambda _token: True)
    monkeypatch.setattr(
        mcp_http_auth,
        "app",
        SimpleNamespace(
            AGENT_FUNCTION=SimpleNamespace(
                get_mcp_oauth_jwt_key=AsyncMock(return_value=None),
            )
        ),
    )

    with pytest.raises(HTTPException) as exc_info:
        await mcp_http_auth.validate_mcp_oauth_token("header.payload.signature")

    assert exc_info.value.status_code == 401
    assert exc_info.value.detail == "OAuth authentication requires cloud deployment"


@pytest.mark.asyncio
async def test_validate_mcp_oauth_token_passes_clock_skew_leeway_to_pyjwt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import jwt

    captured: dict[str, object] = {}

    def _fake_jwk(key: object) -> object:
        captured["jwk_key"] = key
        return key

    def _fake_decode(token: str, signing_key: object, **kwargs: object) -> dict[str, object]:
        captured["token"] = token
        captured["signing_key"] = signing_key
        captured["kwargs"] = kwargs
        return {
            "iss": "https://clerk.example.com",
            "aud": ["https://api.skyvern.com/mcp/"],
            "resource": "https://api.skyvern.com/mcp/",
            "sub": "user_123",
            "org_id": "clerk_org_jwt",
        }

    fake_db = SimpleNamespace(
        get_organization_entities=AsyncMock(return_value=[SimpleNamespace(organization_id="org_jwt")]),
        get_valid_org_auth_token=AsyncMock(return_value=SimpleNamespace(id="oat_jwt", token="sk_live_from_jwt")),
    )
    monkeypatch.setattr(jwt, "PyJWK", _fake_jwk)
    monkeypatch.setattr(jwt, "decode", _fake_decode)
    _stub_auth_db(monkeypatch, fake_db)
    monkeypatch.setattr(mcp_http_auth, "_looks_like_jwt", lambda _token: True)
    monkeypatch.setattr(mcp_http_auth, "_get_oauth_issuer_url", lambda: "https://clerk.example.com")
    monkeypatch.setattr(mcp_http_auth.settings, "SKYVERN_BASE_URL", "https://api.skyvern.com")
    monkeypatch.setattr(
        mcp_http_auth,
        "app",
        SimpleNamespace(
            AGENT_FUNCTION=SimpleNamespace(
                get_mcp_oauth_jwt_key=AsyncMock(return_value="jwk"),
                resolve_mcp_oauth_member_api_key=AsyncMock(return_value=None),
                ensure_api_key_issuance_allowed=AsyncMock(return_value=None),
            )
        ),
    )

    resolution = await mcp_http_auth.validate_mcp_oauth_token(_jwtish_token())

    assert resolution.api_key == "sk_live_from_jwt"
    assert resolution.api_key_token_id == "oat_jwt"
    assert resolution.user_id == "user_123"
    assert captured["kwargs"]["leeway"] == mcp_http_auth._TOKEN_CLOCK_SKEW_SECONDS
    assert captured["kwargs"]["options"] == {"verify_aud": False}
    fake_db.get_organization_entities.assert_awaited_once_with("clerk_org_jwt", "organization")


@pytest.mark.asyncio
async def test_validate_mcp_oauth_token_returns_role_403_without_negative_caching(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import jwt

    def _fake_decode(*_args: object, **_kwargs: object) -> dict[str, object]:
        return {
            "iss": "https://clerk.example.com",
            "aud": ["https://api.skyvern.com/mcp/"],
            "resource": "https://api.skyvern.com/mcp/",
            "sub": "user_123",
            "org_id": "clerk_org_jwt",
        }

    resolve_member_key = AsyncMock(side_effect=mcp_http_auth.MCPOrgRoleRequiredError)
    fake_db = SimpleNamespace(
        get_organization_entities=AsyncMock(return_value=[SimpleNamespace(organization_id="org_jwt")]),
        get_valid_org_auth_token=AsyncMock(return_value=None),
    )
    create_org_api_token = AsyncMock(return_value=SimpleNamespace(id="oat_stray", token="sk_stray"))
    record_audit_event = AsyncMock()
    monkeypatch.setattr(jwt, "PyJWK", lambda key: key)
    monkeypatch.setattr(jwt, "decode", _fake_decode)
    _stub_auth_db(monkeypatch, fake_db)
    monkeypatch.setattr(mcp_http_auth, "_looks_like_jwt", lambda _token: True)
    monkeypatch.setattr(mcp_http_auth, "_get_oauth_issuer_url", lambda: "https://clerk.example.com")
    monkeypatch.setattr(mcp_http_auth.settings, "SKYVERN_BASE_URL", "https://api.skyvern.com")
    monkeypatch.setattr(
        mcp_http_auth,
        "app",
        SimpleNamespace(
            AGENT_FUNCTION=SimpleNamespace(
                get_mcp_oauth_jwt_key=AsyncMock(return_value="jwk"),
                resolve_mcp_oauth_member_api_key=resolve_member_key,
                record_audit_event=record_audit_event,
            )
        ),
    )
    monkeypatch.setattr("skyvern.forge.sdk.services.org_auth_token_service.create_org_api_token", create_org_api_token)

    for _ in range(2):
        with pytest.raises(mcp_http_auth.MCPOrgRoleRequiredError) as exc_info:
            await mcp_http_auth.validate_mcp_oauth_token(_jwtish_token())
        assert exc_info.value.status_code == 403
        assert "Admin or Member" in exc_info.value.detail

    assert resolve_member_key.await_count == 2
    fake_db.get_valid_org_auth_token.assert_not_awaited()
    create_org_api_token.assert_not_awaited()
    record_audit_event.assert_not_awaited()
    assert mcp_http_auth._oauth_cache_key(_jwtish_token()) not in mcp_http_auth._api_key_validation_cache


@pytest.mark.asyncio
async def test_mcp_http_auth_accepts_opaque_bearer_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mcp_http_auth,
        "validate_mcp_oauth_token",
        AsyncMock(
            return_value=mcp_http_auth._OAuthResolution(
                api_key="sk_live_opaque",
                validation=_build_validation("org_opaque"),
            )
        ),
    )
    app = _build_test_app()

    response = await _request(app, "POST", "/mcp", headers={"authorization": "Bearer opaque-token"}, json={})

    assert response.status_code == 200
    assert response.json() == {
        "api_key": "sk_live_opaque",
        "organization_id": "org_opaque",
    }


@pytest.mark.asyncio
async def test_mcp_http_auth_falls_back_to_api_key_after_invalid_oauth_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        mcp_http_auth,
        "validate_mcp_oauth_token",
        AsyncMock(side_effect=HTTPException(status_code=401, detail="Invalid Bearer token")),
    )
    monkeypatch.setattr(
        mcp_http_auth,
        "validate_mcp_api_key",
        AsyncMock(return_value=_build_validation("org_from_api_key")),
    )
    app = _build_test_app()

    response = await _request(
        app,
        "POST",
        "/mcp",
        headers={"authorization": "Bearer sk_live_proxy_token"},
        json={},
    )

    assert response.status_code == 200
    assert response.json() == {
        "api_key": "sk_live_proxy_token",
        "organization_id": "org_from_api_key",
    }


@pytest.mark.asyncio
async def test_mcp_http_auth_returns_403_for_unsupported_org_role_without_api_key_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    role_error = mcp_http_auth.MCPOrgRoleRequiredError()
    validate_api_key = AsyncMock(side_effect=HTTPException(status_code=401, detail="Invalid API key"))
    monkeypatch.setattr(mcp_http_auth, "validate_mcp_oauth_token", AsyncMock(side_effect=role_error))
    monkeypatch.setattr(mcp_http_auth, "validate_mcp_api_key", validate_api_key)
    app = _build_test_app()

    response = await _request(app, "POST", "/mcp", headers={"authorization": "Bearer a.b.c"}, json={})

    assert response.status_code == 403
    assert response.json() == {
        "error": {"code": "FORBIDDEN", "message": role_error.detail},
    }
    validate_api_key.assert_not_awaited()


@pytest.mark.parametrize(
    ("headers", "oauth_error"),
    [
        ({"x-api-key": "sk_live_probe"}, None),
        (
            {"authorization": "Bearer sk_live_probe"},
            HTTPException(status_code=401, detail="Invalid Bearer token"),
        ),
    ],
)
@pytest.mark.asyncio
async def test_mcp_http_auth_passes_request_headers_to_api_key_resolver(
    monkeypatch: pytest.MonkeyPatch,
    headers: dict[str, str],
    oauth_error: HTTPException | None,
) -> None:
    captured: dict[str, object] = {}

    async def _resolve(_api_key: str, _db: object, **kwargs: object) -> object:
        captured.update(kwargs)
        return _build_resolved_validation("org_probe")

    monkeypatch.setattr(mcp_http_auth, "resolve_org_from_api_key", _resolve)
    _stub_auth_db(monkeypatch, object())
    if oauth_error is not None:
        monkeypatch.setattr(mcp_http_auth, "validate_mcp_oauth_token", AsyncMock(side_effect=oauth_error))
    app = _build_test_app()

    response = await _request(
        app,
        "POST",
        "/mcp",
        headers={**headers, "User-Agent": "probe-agent/1.0", "X-Fern-Language": "python"},
        json={},
    )

    assert response.status_code == 200
    assert captured["user_agent"] == "probe-agent/1.0"
    assert captured["fern_language"] == "python"


@pytest.mark.asyncio
async def test_mcp_http_auth_returns_503_when_clerk_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mcp_http_auth,
        "validate_mcp_oauth_token",
        AsyncMock(side_effect=HTTPException(status_code=503, detail="Authentication service temporarily unavailable")),
    )
    # API-key fallback also rejects the token; we must still surface 503 because
    # the OAuth path was the authoritative validator for a JWT-shaped token.
    monkeypatch.setattr(
        mcp_http_auth,
        "validate_mcp_api_key",
        AsyncMock(side_effect=HTTPException(status_code=401, detail="Invalid API key")),
    )
    app = _build_test_app()

    response = await _request(app, "POST", "/mcp", headers={"authorization": "Bearer a.b.c"}, json={})

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
    assert response.json()["error"]["message"] == "Authentication service temporarily unavailable"


@pytest.mark.asyncio
async def test_mcp_http_auth_falls_back_to_api_key_after_oauth_service_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A raw API key in the Bearer slot must still authenticate when Clerk is degraded."""
    monkeypatch.setattr(
        mcp_http_auth,
        "validate_mcp_oauth_token",
        AsyncMock(side_effect=HTTPException(status_code=503, detail="Authentication service temporarily unavailable")),
    )
    monkeypatch.setattr(
        mcp_http_auth,
        "validate_mcp_api_key",
        AsyncMock(return_value=_build_validation("org_recovered")),
    )
    app = _build_test_app()

    response = await _request(
        app,
        "POST",
        "/mcp",
        headers={"authorization": "Bearer sk_live_proxy_token"},
        json={},
    )

    assert response.status_code == 200
    assert response.json() == {
        "api_key": "sk_live_proxy_token",
        "organization_id": "org_recovered",
    }


@pytest.mark.asyncio
async def test_mcp_http_auth_returns_500_when_oauth_validation_crashes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        mcp_http_auth,
        "validate_mcp_oauth_token",
        AsyncMock(side_effect=RuntimeError("boom")),
    )
    validate_mcp_api_key = AsyncMock(return_value=_build_validation("org_should_not_run"))
    monkeypatch.setattr(mcp_http_auth, "validate_mcp_api_key", validate_mcp_api_key)
    app = _build_test_app()

    response = await _request(app, "POST", "/mcp", headers={"authorization": "Bearer a.b.c"}, json={})

    assert response.status_code == 500
    assert response.json()["error"]["code"] == "INTERNAL_ERROR"
    validate_mcp_api_key.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_oauth_subject_to_org_logs_missing_db_methods(monkeypatch: pytest.MonkeyPatch) -> None:
    debug_log = Mock()
    monkeypatch.setattr(mcp_http_auth.LOG, "debug", debug_log)

    with pytest.raises(HTTPException, match="OAuth authentication requires cloud deployment"):
        await mcp_http_auth._resolve_oauth_subject_to_org({"sub": "user_123"}, object())

    debug_log.assert_called_once()


@pytest.mark.asyncio
async def test_resolve_oauth_subject_to_org_uses_explicit_org_id() -> None:
    fake_db = SimpleNamespace(
        get_organization_entities=AsyncMock(return_value=[SimpleNamespace(organization_id="skyvern_org_123")]),
        get_valid_org_auth_token=AsyncMock(return_value=SimpleNamespace(id="oat_org_123", token="sk_live_org_123")),
    )

    resolution = await mcp_http_auth._resolve_oauth_subject_to_org(
        {"sub": "user_123", "org_id": "clerk_org_123"},
        fake_db,
    )

    assert resolution.api_key == "sk_live_org_123"
    assert resolution.validation.organization_id == "skyvern_org_123"
    assert resolution.api_key_token_id == "oat_org_123"
    assert resolution.user_id == "user_123"
    fake_db.get_organization_entities.assert_awaited_once_with("clerk_org_123", "organization")
    fake_db.get_valid_org_auth_token.assert_awaited_once_with(
        "skyvern_org_123", mcp_http_auth.OrganizationAuthTokenType.api
    )


@pytest.mark.asyncio
async def test_resolve_oauth_subject_to_org_uses_compact_clerk_org_claim() -> None:
    fake_db = SimpleNamespace(
        get_organization_entities=AsyncMock(return_value=[SimpleNamespace(organization_id="skyvern_org_compact")]),
        get_valid_org_auth_token=AsyncMock(return_value=SimpleNamespace(id="oat_compact", token="sk_live_compact")),
    )

    resolution = await mcp_http_auth._resolve_oauth_subject_to_org(
        {"sub": "user_123", "o": {"id": "clerk_org_compact"}},
        fake_db,
    )

    assert resolution.api_key == "sk_live_compact"
    assert resolution.validation.organization_id == "skyvern_org_compact"
    assert resolution.api_key_token_id == "oat_compact"
    fake_db.get_organization_entities.assert_awaited_once_with("clerk_org_compact", "organization")


@pytest.mark.asyncio
async def test_resolve_oauth_subject_to_org_rejects_missing_explicit_org_context() -> None:
    fake_db = SimpleNamespace(
        get_organization_entities=AsyncMock(return_value=[SimpleNamespace(organization_id="first_org")]),
        get_valid_org_auth_token=AsyncMock(return_value=SimpleNamespace(token="sk_live_first")),
    )

    with pytest.raises(
        mcp_http_auth.MissingOrgContextError,
        match="Bearer token missing organization context",
    ) as exc_info:
        await mcp_http_auth._resolve_oauth_subject_to_org({"sub": "user_123"}, fake_db)

    assert exc_info.value.status_code == 401
    fake_db.get_organization_entities.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_oauth_subject_to_org_does_not_choose_first_user_membership() -> None:
    fake_db = SimpleNamespace(
        get_organization_entities=AsyncMock(
            return_value=[
                SimpleNamespace(organization_id="first_org"),
                SimpleNamespace(organization_id="second_org"),
            ]
        ),
        get_valid_org_auth_token=AsyncMock(return_value=SimpleNamespace(token="sk_live_first")),
    )

    with pytest.raises(
        mcp_http_auth.MissingOrgContextError,
        match="Bearer token missing organization context",
    ):
        await mcp_http_auth._resolve_oauth_subject_to_org({"sub": "user_with_many_orgs"}, fake_db)

    fake_db.get_organization_entities.assert_not_awaited()
    fake_db.get_valid_org_auth_token.assert_not_awaited()


def test_get_auth_db_uses_agent_function_builder(monkeypatch: pytest.MonkeyPatch) -> None:
    built_db = object()
    builder = Mock(return_value=built_db)

    monkeypatch.setattr(
        mcp_http_auth,
        "app",
        SimpleNamespace(
            AGENT_FUNCTION=SimpleNamespace(build_mcp_auth_db=builder),
        ),
    )
    monkeypatch.setattr(mcp_http_auth, "_auth_db", None)

    db = mcp_http_auth.get_auth_db()

    assert db is built_db
    builder.assert_called_once_with(
        mcp_http_auth.settings.DATABASE_STRING,
        debug_enabled=mcp_http_auth.settings.DEBUG_MODE,
    )


@pytest.mark.asyncio
async def test_validate_mcp_api_key_concurrent_callers_all_succeed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Multiple concurrent callers for the same key all succeed; the cache
    collapses subsequent calls after the first one populates it."""
    calls = 0

    async def _resolve(_api_key: str, _db: object, **_: object) -> object:
        nonlocal calls
        calls += 1
        return _build_resolved_validation("org_concurrent")

    monkeypatch.setattr(mcp_http_auth, "resolve_org_from_api_key", _resolve)
    monkeypatch.setattr(mcp_http_auth, "revalidate_api_key_state", AsyncMock(return_value=None))
    _stub_auth_db(monkeypatch, object())

    results = await asyncio.gather(*[mcp_http_auth.validate_mcp_api_key("test-key-concurrent") for _ in range(5)])
    assert all(r.organization_id == "org_concurrent" for r in results)
    # First call populates cache; remaining may or may not hit DB depending on
    # scheduling, but all must succeed.
    assert calls >= 1


@pytest.mark.asyncio
async def test_validate_mcp_api_key_returns_503_after_retry_exhaustion(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = 0

    async def _resolve(_api_key: str, _db: object, **_: object) -> object:
        nonlocal calls
        calls += 1
        raise RuntimeError("persistent db outage")

    monkeypatch.setattr(mcp_http_auth, "_MAX_VALIDATION_RETRIES", 2)
    monkeypatch.setattr(mcp_http_auth, "resolve_org_from_api_key", _resolve)
    _stub_auth_db(monkeypatch, object())

    with pytest.raises(HTTPException, match="temporarily unavailable") as exc_info:
        await mcp_http_auth.validate_mcp_api_key("sk_test_transient_exhausted")

    assert exc_info.value.status_code == 503
    assert calls == 3  # initial + 2 retries


@pytest.mark.asyncio
async def test_close_auth_db_disposes_engine() -> None:
    dispose = AsyncMock()
    mcp_http_auth._auth_db = SimpleNamespace(engine=SimpleNamespace(dispose=dispose))
    mcp_http_auth._api_key_validation_cache["k"] = ("org", 123.0)

    await mcp_http_auth.close_auth_db()

    dispose.assert_awaited_once()
    assert mcp_http_auth._auth_db is None
    assert mcp_http_auth._api_key_validation_cache == {}


@pytest.mark.asyncio
async def test_mcp_request_logs_name_the_authenticated_organization(monkeypatch: pytest.MonkeyPatch) -> None:
    """Catches MCP auth not naming the organization to the request log, which also logs bodies an org opted out of."""
    organizations = {"key-a": "org_a", "key-b": "org_b"}

    async def validate_oauth(token: str, **_kwargs: object) -> mcp_http_auth._OAuthResolution:
        if token != "oauth-token":
            raise HTTPException(status_code=401, detail="Invalid Bearer token")
        return mcp_http_auth._OAuthResolution(validation=_build_validation("org_oauth"), api_key="key-oauth")

    async def validate_key(api_key: str, **_kwargs: object) -> mcp_http_auth.MCPAPIKeyValidation:
        if api_key not in organizations:
            raise HTTPException(status_code=401, detail="Invalid API key")
        return _build_validation(organizations[api_key])

    all_in_flight = asyncio.Barrier(3)

    async def endpoint(_request: Request) -> JSONResponse:
        await asyncio.wait_for(all_in_flight.wait(), timeout=5)
        return JSONResponse({})

    records: list[dict[str, object]] = []

    def record(event: str, **fields: object) -> None:
        if event == "api.raw_request":
            records.append(fields)

    monkeypatch.setattr(mcp_http_auth, "validate_mcp_oauth_token", validate_oauth)
    monkeypatch.setattr(mcp_http_auth, "validate_mcp_api_key", validate_key)
    monkeypatch.setattr(request_logging, "LOG", SimpleNamespace(info=record, warning=record, error=record))
    monkeypatch.setattr(request_logging.settings, "LOG_RAW_API_REQUESTS", True)
    monkeypatch.setattr(
        request_logging.app.AGENT_FUNCTION,
        "should_log_request_bodies",
        lambda organization_id: organization_id != "org_b",
    )
    app = Starlette(
        routes=[Route("/mcp/{caller}", endpoint=endpoint, methods=["POST"])],
        middleware=[
            Middleware(request_logging.RequestLoggingMiddleware),
            Middleware(mcp_http_auth.MCPAPIKeyMiddleware),
        ],
    )

    await asyncio.gather(
        _request(app, "POST", "/mcp/oauth", headers={"authorization": "Bearer oauth-token"}, json={}),
        _request(app, "POST", "/mcp/bearer-key", headers={"authorization": "Bearer key-a"}, json={}),
        _request(app, "POST", "/mcp/x-api-key", headers={"x-api-key": "key-b"}, json={}),
        _request(app, "POST", "/mcp/rejected", headers={"x-api-key": "unknown"}, json={}),
    )

    assert {r["path"]: (r["status_code"], r.get("organization_id"), "body" in r) for r in records} == {
        "/mcp/oauth": (200, "org_oauth", True),
        "/mcp/bearer-key": (200, "org_a", True),
        "/mcp/x-api-key": (200, "org_b", False),
        "/mcp/rejected": (401, None, True),
    }

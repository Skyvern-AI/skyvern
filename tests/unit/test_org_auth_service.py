import asyncio
import base64
import hashlib
import hmac
import json
from collections.abc import Callable, Iterator
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from time import time as current_time
from types import SimpleNamespace
from typing import Annotated
from unittest.mock import AsyncMock, MagicMock

import httpx
import jwt
import psycopg.errors
import pytest
import structlog
from fastapi import Depends, FastAPI, HTTPException, WebSocket
from fastapi.testclient import TestClient
from freezegun import freeze_time
from pydantic import SecretStr
from sqlalchemy.exc import OperationalError
from sqlalchemy.exc import TimeoutError as ConnectionPoolTimeoutError

from skyvern.config import settings
from skyvern.forge import request_logging
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.request_logging import RequestLoggingMiddleware
from skyvern.forge.sdk.core import security
from skyvern.forge.sdk.core.organization_age_cache import cached_org_age
from skyvern.forge.sdk.core.security import assert_signing_key_usable, create_access_token
from skyvern.forge.sdk.db.repositories import workflow_run_groups as workflow_run_groups_repository
from skyvern.forge.sdk.routes.streaming.auth import auth as streaming_auth
from skyvern.forge.sdk.schemas.organizations import Organization, OrganizationAuthToken, OrganizationAuthTokenType
from skyvern.forge.sdk.services import org_auth_service, org_auth_token_service, request_principal
from skyvern.forge.sdk.services.org_auth_service import (
    CallerContext,
    _get_api_key_debug_fields,
    _normalize_api_key_with_flags,
)
from skyvern.forge.sdk.services.request_principal import (
    APIKeyAuthProfile,
    AuthKind,
    BearerIdentity,
    BearerIdentityResolution,
    BearerIdentityStatus,
    RequestPrincipal,
    get_request_principal,
    scoped_api_key_actor_id,
)
from skyvern.services import workflow_run_group_service as group_service
from tests.unit.conftest import RUN_GROUP_ORG as ORG
from tests.unit.conftest import RUN_GROUP_WPID as WPID
from tests.unit.conftest import GroupEnv
from tests.unit.shared_route_app import shared_route_app


def test_authenticated_org_age_is_cached_for_lines_that_only_name_the_org() -> None:
    # An authenticated org may come from an auth cache rather than a fresh row load, so auth records its age too.
    now = datetime.now(UTC)
    organization = Organization(
        organization_id="o_100000000000000006",
        organization_name="Auth",
        created_at=now - timedelta(days=4, hours=1),
        modified_at=now,
    )

    org_auth_service.apply_request_org_context(organization)

    assert cached_org_age(organization.organization_id) == 4


@pytest.mark.parametrize(
    ("raw_api_key", "expected_flags"),
    [
        ("  token.value.parts  \n", {"api_key_had_whitespace_padding"}),
        ('"token.value.parts"', {"api_key_had_outer_quotes"}),
        ("Bearer token.value.parts", {"api_key_had_bearer_prefix"}),
        ('"Bearer token.value.parts"', {"api_key_had_bearer_prefix", "api_key_had_outer_quotes"}),
        (
            'Bearer " token.value.parts "',
            {"api_key_had_whitespace_padding", "api_key_had_bearer_prefix", "api_key_had_outer_quotes"},
        ),
    ],
    ids=["whitespace", "quotes", "bearer", "quoted-bearer", "bearer-quotes-whitespace"],
)
def test_normalize_api_key_strips_wrappers_and_says_which(raw_api_key: str, expected_flags: set[str]) -> None:
    """Catches a log line that cannot say why a pasted key was refused."""
    normalized, flags = _normalize_api_key_with_flags(raw_api_key)
    debug_fields = _get_api_key_debug_fields(raw_api_key, normalized, flags)

    assert normalized == "token.value.parts"
    assert {name for name, value in debug_fields.items() if name.startswith("api_key_had_") and value} == expected_flags
    assert debug_fields["api_key_was_normalized"] is True
    assert debug_fields["api_key_normalized_segment_count"] == 3


def test_debug_fields_report_no_shadow_decode_for_unchanged_value() -> None:
    raw_api_key = "token.value.parts"
    normalized, flags = _normalize_api_key_with_flags(raw_api_key)
    debug_fields = _get_api_key_debug_fields(raw_api_key, normalized, flags)

    assert normalized == "token.value.parts"
    assert debug_fields["api_key_was_normalized"] is False
    assert debug_fields["normalized_api_key_decodes"] is None
    assert debug_fields["normalized_api_key_would_be_expired"] is None
    assert debug_fields["normalized_api_key_error_type"] is None


def test_keys_minted_for_one_org_with_the_same_expiry_are_distinct() -> None:
    first = create_access_token("o_test", expires_delta=timedelta(hours=1))
    second = create_access_token("o_test", expires_delta=timedelta(hours=1))
    claims = [
        jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.SIGNATURE_ALGORITHM]) for token in (first, second)
    ]

    assert first != second
    assert claims[0]["sub"] == claims[1]["sub"] == "o_test"
    assert security.api_key_generation(claims[0]) == "v2"
    assert security.api_key_generation({"sub": "o_test", "exp": claims[0]["exp"]}) == "legacy"


def test_debug_fields_show_when_normalized_token_would_decode(monkeypatch) -> None:
    token = create_access_token("o_test")
    monkeypatch.setattr(org_auth_service.time, "time", lambda: 0)
    raw_api_key = f"Bearer {token}"
    normalized, flags = _normalize_api_key_with_flags(raw_api_key)
    debug_fields = _get_api_key_debug_fields(raw_api_key, normalized, flags)

    assert debug_fields["api_key_had_bearer_prefix"] is True
    assert debug_fields["normalized_api_key_decodes"] is True
    assert debug_fields["normalized_api_key_would_be_expired"] is False
    assert debug_fields["normalized_api_key_error_type"] is None


@pytest.mark.asyncio
async def test_scoped_group_dispatch_preserves_key_actor(
    run_group_env: GroupEnv, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_id = "oat_scoped_group"
    principal = RequestPrincipal(ORG, AuthKind.scoped_api_key, api_key_token_id=token_id, api_key_access_mode="scoped")
    monkeypatch.setattr(workflow_run_groups_repository, "get_request_principal", lambda: principal)
    group = await run_group_env.database.workflow_run_groups.create_group(
        organization_id=ORG,
        workflow_permanent_id=WPID,
        requested_version=1,
        workflow_id="wf_1",
        submission_key="scoped-key-group",
        input_fingerprint="fingerprint",
        items=[("item", {})],
    )
    await group_service.advance_workflow_run_group(group.workflow_run_group_id)
    child_id = (await run_group_env.database.workflow_run_groups.get_items(group.workflow_run_group_id))[
        0
    ].workflow_run_id
    child = await run_group_env.database.workflow_runs.get_workflow_run(child_id)
    assert child is not None and child.requested_by == scoped_api_key_actor_id(token_id)

    principal = RequestPrincipal(
        ORG,
        AuthKind.member_api_key,
        "user_member",
        "org:member",
        api_key_token_id="oat_member",
        api_key_access_mode="member",
    )
    monkeypatch.setattr(workflow_run_groups_repository, "get_request_principal", lambda: principal)
    group = await run_group_env.database.workflow_run_groups.create_group(
        organization_id=ORG,
        workflow_permanent_id=WPID,
        requested_version=1,
        workflow_id="wf_1",
        submission_key="member-key-group",
        input_fingerprint="fingerprint",
        items=[("item", {})],
    )
    await group_service.advance_workflow_run_group(group.workflow_run_group_id)
    item = (await run_group_env.database.workflow_run_groups.get_items(group.workflow_run_group_id))[0]
    child = await run_group_env.database.workflow_runs.get_workflow_run(item.workflow_run_id)
    assert child is not None
    assert child.created_by == "user_member"
    assert child.requested_by == "member_api_key:oat_member"


def test_debug_fields_show_when_normalized_token_still_fails() -> None:
    raw_api_key = '"Bearer definitely-not-a-jwt"'
    normalized, flags = _normalize_api_key_with_flags(raw_api_key)
    debug_fields = _get_api_key_debug_fields(raw_api_key, normalized, flags)

    assert normalized == "definitely-not-a-jwt"
    assert debug_fields["normalized_api_key_decodes"] is False
    assert debug_fields["normalized_api_key_error_type"] == "DecodeError"
    assert debug_fields["normalized_api_key_error_reason"] == "Not enough segments"


def test_debug_fields_reports_validation_error_for_missing_claims() -> None:
    raw_api_key = f"Bearer {jwt.encode({}, settings.SECRET_KEY, algorithm='HS256')}"
    normalized, flags = _normalize_api_key_with_flags(raw_api_key)
    debug_fields = _get_api_key_debug_fields(raw_api_key, normalized, flags)

    assert debug_fields["normalized_api_key_decodes"] is False
    assert debug_fields["normalized_api_key_error_type"] == "ValidationError"
    assert debug_fields["normalized_api_key_error_reason"] == "2 validation error(s): [('sub',), ('exp',)]"


def test_debug_fields_handles_none_inputs() -> None:
    debug_fields = _get_api_key_debug_fields(None, None, None)

    assert debug_fields["api_key_original_length"] is None
    assert debug_fields["normalized_api_key_decodes"] is None
    assert debug_fields["normalized_api_key_error_type"] is None
    assert debug_fields["normalized_api_key_error_reason"] is None


@pytest.mark.asyncio
async def test_resolve_org_from_api_key_logs_decode_error_reason(monkeypatch) -> None:
    logged: dict[str, object] = {}

    def fake_warning(_message: str, **kwargs: object) -> None:
        logged.update(kwargs)

    monkeypatch.setattr(org_auth_service.LOG, "warning", fake_warning)

    identity_token = request_logging._request_identity.set(request_logging._RequestIdentity())
    try:
        with pytest.raises(HTTPException) as exc_info:
            await org_auth_service.resolve_org_from_api_key("definitely-not-a-jwt", SimpleNamespace(), ())
        identity_fields = request_logging._identity_log_fields()
    finally:
        request_logging._request_identity.reset(identity_token)

    assert exc_info.value.status_code == 403
    assert logged["error_type"] == "DecodeError"
    assert logged["error_reason"] == "Not enough segments"
    assert identity_fields["auth_failure_reason"] == "invalid"
    assert "api_key_generation" not in identity_fields


@pytest.mark.asyncio
async def test_resolve_org_from_api_key_returns_403_when_diagnostic_helper_fails(monkeypatch) -> None:
    warnings: dict[str, object] = {}

    def fake_warning(_message: str, **kwargs: object) -> None:
        warnings.update(kwargs)

    monkeypatch.setattr(org_auth_service.LOG, "warning", fake_warning)

    def fail_helper(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("boom")

    monkeypatch.setattr(org_auth_service, "_get_api_key_debug_fields", fail_helper)

    with pytest.raises(HTTPException) as exc_info:
        await org_auth_service.resolve_org_from_api_key("definitely-not-a-jwt", SimpleNamespace(), ())

    assert exc_info.value.status_code == 403
    assert warnings["diagnostic_error_type"] == "RuntimeError"


def _make_org(organization_id: str, name: str = "test-org") -> Organization:
    now = datetime.utcnow()
    return Organization(
        organization_id=organization_id,
        organization_name=name,
        created_at=now,
        modified_at=now,
    )


def _make_auth_token(token: str, *, valid: bool) -> OrganizationAuthToken:
    now = datetime.utcnow()
    return OrganizationAuthToken(
        id="oat_test",
        organization_id="org-a",
        token_type=OrganizationAuthTokenType.api,
        token=token,
        valid=valid,
        created_at=now,
        modified_at=now,
    )


class _RotatingAuthOrganizations:
    def __init__(self, api_keys: dict[str, bool]) -> None:
        self.api_keys = api_keys
        self.organization = _make_org("org-a")
        self.validate_calls = 0

    async def get_organization(self, organization_id: str) -> Organization | None:
        return self.organization if organization_id == self.organization.organization_id else None

    async def validate_org_auth_token(
        self,
        organization_id: str,
        token_type: OrganizationAuthTokenType,
        token: str,
        valid: bool | None = True,
    ) -> OrganizationAuthToken | None:
        self.validate_calls += 1
        assert organization_id == "org-a"
        assert token_type == OrganizationAuthTokenType.api
        assert valid is None
        token_valid = self.api_keys.get(token)
        return _make_auth_token(token, valid=token_valid) if token_valid is not None else None

    def rotate_api_key(self, old_api_key: str, replacement_api_key: str) -> None:
        self.api_keys[old_api_key] = False
        self.api_keys[replacement_api_key] = True


class _AuthDatabase:
    def __init__(self, organizations: _RotatingAuthOrganizations) -> None:
        self.organizations = organizations


@pytest.mark.asyncio
async def test_get_current_org_cached_rejects_rotated_key_before_cache_invalidation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_api_key = create_access_token("org-a", expires_delta=timedelta(hours=1))
    replacement_api_key = create_access_token("org-a", expires_delta=timedelta(hours=2))
    organizations = _RotatingAuthOrganizations({old_api_key: True})
    db = _AuthDatabase(organizations)

    original_organization = await org_auth_service.get_current_org_cached(old_api_key, db)

    attempts = 0
    connection_error = OperationalError(
        "SELECT valid, expires_at",
        {},
        psycopg.errors.ConnectionFailure("server closed the connection unexpectedly"),
    )

    async def transient_then_valid(_db: object, organization_id: str, token_id: str) -> tuple[bool, None]:
        nonlocal attempts
        assert organization_id == "org-a"
        assert token_id == "oat_test"
        attempts += 1
        if attempts < 3:
            raise connection_error
        return True, None

    monkeypatch.setattr(org_auth_service, "_API_KEY_VALIDATION_RETRY_DELAY_SECONDS", 0, raising=False)
    monkeypatch.setattr(
        org_auth_service.app.AGENT_FUNCTION,
        "resolve_api_key_state",
        transient_then_valid,
        raising=False,
    )
    assert await org_auth_service.get_current_org_cached(old_api_key, db) == original_organization
    assert attempts == 3

    attempts = 0

    async def persistent_error(_db: object, _organization_id: str, _token_id: str) -> tuple[bool, None]:
        nonlocal attempts
        attempts += 1
        raise connection_error

    monkeypatch.setattr(
        org_auth_service.app.AGENT_FUNCTION,
        "resolve_api_key_state",
        persistent_error,
        raising=False,
    )
    with pytest.raises(HTTPException) as unavailable:
        await org_auth_service.get_current_org_cached(old_api_key, db)
    assert unavailable.value.status_code == 503
    assert unavailable.value.detail == "API key validation temporarily unavailable"
    assert attempts == 3
    assert (old_api_key, db) in org_auth_service._current_org_cache

    attempts = 0

    statement_timeout = OperationalError(
        "SELECT valid, expires_at",
        {},
        psycopg.errors.QueryCanceled("canceling statement due to statement timeout"),
    )

    async def non_connection_error(_db: object, _organization_id: str, _token_id: str) -> tuple[bool, None]:
        nonlocal attempts
        attempts += 1
        raise statement_timeout

    monkeypatch.setattr(
        org_auth_service.app.AGENT_FUNCTION,
        "resolve_api_key_state",
        non_connection_error,
        raising=False,
    )
    with pytest.raises(OperationalError) as raised:
        await org_auth_service.get_current_org_cached(old_api_key, db)
    assert raised.value is statement_timeout
    assert attempts == 1

    attempts = 0

    async def stalled_read(_db: object, _organization_id: str, _token_id: str) -> tuple[bool, None]:
        nonlocal attempts
        attempts += 1
        await asyncio.Event().wait()
        return True, None

    monkeypatch.setattr(org_auth_service, "_API_KEY_VALIDATION_TIMEOUT_SECONDS", 0.001, raising=False)
    monkeypatch.setattr(
        org_auth_service.app.AGENT_FUNCTION,
        "resolve_api_key_state",
        stalled_read,
        raising=False,
    )
    with pytest.raises(HTTPException) as timed_out:
        await org_auth_service.get_current_org_cached(old_api_key, db)
    assert timed_out.value.status_code == 503
    assert attempts == 3

    organizations.rotate_api_key(old_api_key, replacement_api_key)

    async def resolve_api_key_state(_db: object, organization_id: str, token_id: str) -> tuple[bool, None]:
        assert organization_id == "org-a"
        assert token_id == "oat_test"
        return False, None

    monkeypatch.setattr(
        org_auth_service.app.AGENT_FUNCTION,
        "resolve_api_key_state",
        resolve_api_key_state,
        raising=False,
    )

    with pytest.raises(HTTPException) as cached_error:
        await org_auth_service.get_current_org_cached(old_api_key, db)
    assert cached_error.value.status_code == 403
    assert organizations.validate_calls == 1
    assert (old_api_key, db) not in org_auth_service._current_org_cache

    org_auth_service.invalidate_cached_org("org-a")

    replacement_organization = await org_auth_service.get_current_org_cached(replacement_api_key, db)
    assert original_organization.organization_id == replacement_organization.organization_id == "org-a"

    identity_token = request_logging._request_identity.set(request_logging._RequestIdentity())
    try:
        with pytest.raises(HTTPException) as exc_info:
            await org_auth_service.get_current_org_cached(old_api_key, db)
        revoked_fields = request_logging._identity_log_fields()

        unknown_api_key = create_access_token("org-a", expires_delta=timedelta(hours=3))
        with pytest.raises(HTTPException):
            await org_auth_service.get_current_org_cached(unknown_api_key, db)
        not_found_fields = request_logging._identity_log_fields()
    finally:
        request_logging._request_identity.reset(identity_token)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail.startswith("This API key was revoked.")
    assert organizations.validate_calls == 4
    assert revoked_fields["api_key_generation"] == "v2"
    assert revoked_fields["auth_failure_reason"] == "revoked"
    assert not_found_fields["api_key_generation"] == "v2"
    assert not_found_fields["auth_failure_reason"] == "not_found"


@pytest.mark.asyncio
async def test_get_current_org_cached_preserves_token_id_on_cache_miss_and_hit(monkeypatch) -> None:
    api_key = create_access_token("org-a", expires_delta=timedelta(hours=1))
    organizations = _RotatingAuthOrganizations({api_key: True})
    db = _AuthDatabase(organizations)
    agent_function = AgentFunction()
    profile_lookup = AsyncMock(return_value=APIKeyAuthProfile("full_org", None, True))
    monkeypatch.setattr(agent_function, "resolve_api_key_profile", profile_lookup)
    monkeypatch.setattr(org_auth_service.app, "AGENT_FUNCTION", agent_function)
    request_principal._request_principal.set(None)

    await org_auth_service.get_current_org_cached(api_key, db)
    principal_on_miss = get_request_principal()
    assert principal_on_miss is not None
    assert principal_on_miss.api_key_token_id == "oat_test"
    assert principal_on_miss.api_key_access_mode == "full_org"

    request_principal._request_principal.set(None)
    await org_auth_service.get_current_org_cached(api_key, db)
    principal_on_hit = get_request_principal()

    assert principal_on_hit is not None
    assert principal_on_hit.api_key_token_id == "oat_test"
    assert organizations.validate_calls == 1
    profile_lookup.assert_awaited_once_with("org-a", "oat_test")


@pytest.mark.asyncio
async def test_get_current_org_cached_coalesces_concurrent_cache_misses(monkeypatch) -> None:
    cache = org_auth_service._current_org_cache
    cache.clear()
    organization = _make_org("org-a")
    validation_started = asyncio.Event()
    release_validation = asyncio.Event()
    resolve_calls = 0
    revalidation_calls = 0
    connection_error = OperationalError(
        "SELECT valid, expires_at",
        {},
        psycopg.errors.ConnectionFailure("server closed the connection unexpectedly"),
    )

    async def resolve_api_key(_api_key: str, _db: object, **_: object) -> SimpleNamespace:
        nonlocal resolve_calls
        resolve_calls += 1
        validation_started.set()
        await release_validation.wait()
        return SimpleNamespace(organization=organization, token=_make_auth_token(_api_key, valid=True))

    monkeypatch.setattr(org_auth_service, "resolve_org_from_api_key", resolve_api_key)
    db = object()
    cache_key = ("api-key", db)

    async def revalidate_after_wait(_db: object, _organization_id: str, _token_id: str) -> tuple[bool, None]:
        nonlocal revalidation_calls
        revalidation_calls += 1
        assert not org_auth_service._get_current_org_cache_lock(cache_key).locked()
        if revalidation_calls == 1:
            raise connection_error
        return True, None

    monkeypatch.setattr(org_auth_service, "_API_KEY_VALIDATION_RETRY_DELAY_SECONDS", 0, raising=False)
    monkeypatch.setattr(
        org_auth_service.app.AGENT_FUNCTION,
        "resolve_api_key_state",
        revalidate_after_wait,
        raising=False,
    )
    first_request = asyncio.create_task(org_auth_service.get_current_org_cached("api-key", db))
    await validation_started.wait()
    second_request = asyncio.create_task(org_auth_service.get_current_org_cached("api-key", db))

    try:
        await asyncio.sleep(0)
        assert resolve_calls == 1
    finally:
        release_validation.set()
        results = await asyncio.gather(first_request, second_request)
        cache.clear()

    assert results == [organization, organization]
    assert revalidation_calls == 2


@pytest.mark.asyncio
async def test_get_current_org_cached_does_not_recache_after_invalidation_during_validation(monkeypatch) -> None:
    cache = org_auth_service._current_org_cache
    cache.clear()
    organization = _make_org("org-a")
    validation_started = asyncio.Event()
    release_validation = asyncio.Event()
    resolve_calls = 0

    async def resolve_api_key(_api_key: str, _db: object, **_: object) -> SimpleNamespace:
        nonlocal resolve_calls
        resolve_calls += 1
        if resolve_calls == 1:
            validation_started.set()
            await release_validation.wait()
        return SimpleNamespace(organization=organization, token=_make_auth_token(_api_key, valid=True))

    monkeypatch.setattr(org_auth_service, "resolve_org_from_api_key", resolve_api_key)
    db = object()
    in_flight_request = asyncio.create_task(org_auth_service.get_current_org_cached("api-key", db))
    await validation_started.wait()
    org_auth_service.invalidate_cached_org("org-a")
    release_validation.set()
    await in_flight_request

    await org_auth_service.get_current_org_cached("api-key", db)

    assert resolve_calls == 2
    cache.clear()


def test_invalidate_cached_org_drops_only_matching_entries() -> None:
    cache = org_auth_service._current_org_cache
    cache.clear()
    org_a = _make_org("org-a")
    org_b = _make_org("org-b")
    profile = APIKeyAuthProfile("full_org", None, True)
    cache[("api-key-a", "db")] = org_auth_service._CachedOrganizationAuth(org_a, "token-a", profile)
    cache[("api-key-a-rotated", "db")] = org_auth_service._CachedOrganizationAuth(org_a, "token-a-rotated", profile)
    cache[("api-key-b", "db")] = org_auth_service._CachedOrganizationAuth(org_b, "token-b", profile)

    org_auth_service.invalidate_cached_org("org-a")

    assert ("api-key-a", "db") not in cache
    assert ("api-key-a-rotated", "db") not in cache
    assert ("api-key-b", "db") in cache
    cache.clear()


def test_invalidate_cached_org_is_noop_when_id_absent() -> None:
    cache = org_auth_service._current_org_cache
    cache.clear()
    org = _make_org("org-a")
    cache[("api-key", "db")] = org_auth_service._CachedOrganizationAuth(
        org, "token-a", APIKeyAuthProfile("full_org", None, True)
    )

    org_auth_service.invalidate_cached_org("never-seen")

    assert ("api-key", "db") in cache
    cache.clear()


class _FakeOrganizationsRepository:
    def __init__(self, organization: Organization) -> None:
        self.organization = organization
        self.tokens: dict[tuple[OrganizationAuthTokenType, str], OrganizationAuthToken] = {}
        self.rows: dict[str, OrganizationAuthToken] = {}
        self.create_calls = 0
        self.validation_calls = 0
        self.validation_token_types: list[OrganizationAuthTokenType] = []

    async def get_organization(self, organization_id: str) -> Organization | None:
        if organization_id == self.organization.organization_id:
            return self.organization
        return None

    async def create_org_auth_token(
        self,
        organization_id: str,
        token_type: OrganizationAuthTokenType,
        token: str,
    ) -> OrganizationAuthToken:
        now = datetime.utcnow()
        self.create_calls += 1
        auth_token = OrganizationAuthToken(
            id=f"test-token-id-{self.create_calls}",
            organization_id=organization_id,
            token_type=token_type,
            token=token,
            valid=True,
            created_at=now,
            modified_at=now,
        )
        self.tokens[(token_type, token)] = auth_token
        self.rows[auth_token.id] = auth_token
        return auth_token

    async def get_valid_org_auth_token(
        self,
        organization_id: str,
        token_type: str,
    ) -> OrganizationAuthToken | None:
        return next(
            (
                token
                for token in self.rows.values()
                if token.organization_id == organization_id and token.token_type.value == token_type and token.valid
            ),
            None,
        )

    async def get_valid_org_auth_tokens(
        self,
        organization_id: str,
        token_type: OrganizationAuthTokenType,
    ) -> list[OrganizationAuthToken]:
        return sorted(
            (
                token
                for token in self.rows.values()
                if token.organization_id == organization_id and token.token_type == token_type and token.valid
            ),
            key=lambda token: token.created_at,
            reverse=True,
        )

    async def delete_org_auth_tokens(
        self,
        organization_id: str,
        token_type: OrganizationAuthTokenType,
        token_ids: list[str],
    ) -> None:
        for token_id in token_ids:
            token = self.rows.get(token_id)
            if token is None or token.organization_id != organization_id or token.token_type != token_type:
                continue
            self.rows.pop(token_id)
            if self.tokens.get((token_type, token.token)) is token:
                self.tokens.pop((token_type, token.token))

    async def validate_org_auth_token(
        self,
        organization_id: str,
        token_type: OrganizationAuthTokenType,
        token: str,
        valid: bool | None = None,
    ) -> OrganizationAuthToken | None:
        self.validation_calls += 1
        self.validation_token_types.append(token_type)
        auth_token = self.tokens.get((token_type, token))
        if auth_token is None or auth_token.organization_id != organization_id:
            return None
        if valid is not None and auth_token.valid is not valid:
            return None
        return auth_token


class _FakeAgentDB:
    def __init__(self, organizations: _FakeOrganizationsRepository) -> None:
        self.organizations = organizations


@pytest.fixture(autouse=True)
def _clear_current_org_cache(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(org_auth_service.app, "AGENT_FUNCTION", AgentFunction())
    org_auth_service._current_org_cache.clear()
    yield
    org_auth_service._current_org_cache.clear()


async def _mint_ui_session_token(
    monkeypatch: pytest.MonkeyPatch,
    *,
    valid: bool = True,
) -> tuple[str, _FakeAgentDB, _FakeOrganizationsRepository]:
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-ui-session-secret-canary-value")
    monkeypatch.setattr(settings, "UI_SESSION_TOKEN_TTL_MINUTES", 2)
    monkeypatch.setattr(org_auth_service.app, "AGENT_FUNCTION", AgentFunction())
    organization = _make_org("org-ui-session")
    repository = _FakeOrganizationsRepository(organization)
    db = _FakeAgentDB(repository)
    monkeypatch.setattr(org_auth_token_service.app, "DATABASE", db)

    auth_token, _ = await org_auth_token_service.create_org_ui_session_token(organization.organization_id)
    auth_token.valid = valid
    return auth_token.token, db, repository


async def _mint_api_token(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[str, _FakeAgentDB, _FakeOrganizationsRepository]:
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-api-route-secret-canary")
    monkeypatch.setattr(org_auth_service.app, "AGENT_FUNCTION", AgentFunction())
    organization = _make_org("org-api-route")
    repository = _FakeOrganizationsRepository(organization)
    db = _FakeAgentDB(repository)
    token = create_access_token(organization.organization_id, expires_delta=timedelta(hours=1))
    await repository.create_org_auth_token(
        organization_id=organization.organization_id,
        token_type=OrganizationAuthTokenType.api,
        token=token,
    )
    monkeypatch.setattr(org_auth_service.app, "DATABASE", db)
    return token, db, repository


def _organization_routes_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    return TestClient(shared_route_app(monkeypatch))


@pytest.mark.asyncio
async def test_freshly_minted_ui_session_token_authenticates(monkeypatch: pytest.MonkeyPatch) -> None:
    issued_after = current_time()

    token, db, repository = await _mint_ui_session_token(monkeypatch)
    payload = jwt.decode(
        token,
        settings.SECRET_KEY,
        algorithms=[settings.SIGNATURE_ALGORITHM],
        options={"verify_exp": False},
    )

    assert payload["token_type"] == OrganizationAuthTokenType.ui_session.value
    assert payload["exp"] == pytest.approx(issued_after + 120, abs=2)
    assert repository.tokens[(OrganizationAuthTokenType.ui_session, token)].valid is True

    organization = await org_auth_service.get_current_org_cached(token, db)

    assert organization.organization_id == "org-ui-session"
    assert repository.validation_token_types == [OrganizationAuthTokenType.ui_session]


@pytest.mark.asyncio
async def test_expired_ui_session_token_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    token, db, repository = await _mint_ui_session_token(monkeypatch)
    payload = jwt.decode(
        token,
        settings.SECRET_KEY,
        algorithms=[settings.SIGNATURE_ALGORITHM],
        options={"verify_exp": False},
    )
    monkeypatch.setattr(org_auth_service.time, "time", lambda: payload["exp"] + 1)

    with pytest.raises(HTTPException) as exc_info:
        await org_auth_service.get_current_org_cached(token, db)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Auth token is expired"
    assert repository.validation_calls == 0


@pytest.mark.asyncio
async def test_ui_session_expiry_is_checked_before_cached_authentication(monkeypatch: pytest.MonkeyPatch) -> None:
    token, db, repository = await _mint_ui_session_token(monkeypatch)
    payload = jwt.decode(
        token,
        settings.SECRET_KEY,
        algorithms=[settings.SIGNATURE_ALGORITHM],
        options={"verify_exp": False},
    )

    organization = await org_auth_service.get_current_org_cached(token, db)
    validation_calls = repository.validation_calls
    assert organization.organization_id == "org-ui-session"

    monkeypatch.setattr(org_auth_service.time, "time", lambda: payload["exp"] + 1)
    with pytest.raises(HTTPException) as exc_info:
        await org_auth_service.get_current_org_cached(token, db)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Auth token is expired"
    assert repository.validation_calls == validation_calls


API_KEY_SECRET = "unit-test-api-key-signing-secret-canary-value-of-at-least-sixty-four-bytes"
OTHER_SECRET = "unit-test-secret-that-no-setting-holds-canary-value-of-at-least-sixty-four-bytes"


JTI = "0123456789abcdef0123456789abcdef"
JTI_CHECKS = ["signature", "compare", "exact_match"]
CHECKS_DISAGREE = "The two API key checks disagree"


def _sign_key(algorithm: str, secret: str, *, lifetime: timedelta = timedelta(hours=1), jti: str | None = JTI) -> str:
    claims = {"exp": datetime.now(UTC) + lifetime, "sub": "o_signed_key"} | ({"jti": jti} if jti else {})
    return jwt.encode(claims, secret, algorithm=algorithm)


def _relabel_key(key: str, algorithm: str) -> str:
    header = base64.urlsafe_b64encode(json.dumps({"alg": algorithm, "typ": "JWT"}).encode()).decode().rstrip("=")
    return ".".join([header, *key.split(".")[1:]])


class _DigestLookupAgentFunction(AgentFunction):
    """Finds stored keys by their digest, as the cloud does."""

    def __init__(self, keys_by_digest: dict[str, OrganizationAuthToken]) -> None:
        self.keys_by_digest = keys_by_digest
        self.lookups: list[str] = []

    async def resolve_api_key_by_lookup_digest(
        self, db: object, organization_id: str, lookup_digest: str, *, include_revoked: bool = False
    ) -> OrganizationAuthToken | None:
        self.lookups.append(lookup_digest)
        stored = self.keys_by_digest.get(lookup_digest)
        if stored is None or stored.organization_id != organization_id or not (stored.valid or include_revoked):
            return None
        return stored


async def _store_signed_key(
    monkeypatch: pytest.MonkeyPatch, key: str, jti_check: str = "signature"
) -> tuple[_FakeAgentDB, OrganizationAuthToken]:
    monkeypatch.setattr(settings, "API_KEY_SIGNING_SECRET", SecretStr(API_KEY_SECRET))
    monkeypatch.setattr(settings, "API_KEY_JTI_CHECK", jti_check)
    monkeypatch.setattr(org_auth_service, "_unknown_jti_keys", {})
    repository = _FakeOrganizationsRepository(_make_org("o_signed_key"))
    stored = await repository.create_org_auth_token("o_signed_key", OrganizationAuthTokenType.api, key)
    lifecycle = security.api_key_lifecycle(key)
    monkeypatch.setattr(
        org_auth_service.app,
        "AGENT_FUNCTION",
        _DigestLookupAgentFunction({lifecycle[1]: stored} if lifecycle is not None else {}),
    )
    return _FakeAgentDB(repository), stored


@pytest.mark.asyncio
@pytest.mark.parametrize("jti_check", JTI_CHECKS)
@pytest.mark.parametrize(
    ("algorithm", "secret", "jti", "generation"),
    [("HS256", None, None, "legacy"), ("HS256", None, JTI, "v2"), ("HS512", API_KEY_SECRET, JTI, "v2")],
    ids=["hs256-without-jti", "hs256", "hs512"],
)
async def test_expired_api_token_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
    algorithm: str,
    secret: str | None,
    jti: str | None,
    generation: str,
    jti_check: str,
) -> None:
    """Catches a decoder that returns before the expiry check for one kind of key."""
    key = _sign_key(algorithm, secret or settings.SECRET_KEY, lifetime=timedelta(seconds=-1), jti=jti)
    db, _ = await _store_signed_key(monkeypatch, key, jti_check)

    identity_token = request_logging._request_identity.set(request_logging._RequestIdentity())
    try:
        with pytest.raises(HTTPException) as excinfo:
            await org_auth_service.get_current_org_cached(key, db)
        identity_fields = request_logging._identity_log_fields()
    finally:
        request_logging._request_identity.reset(identity_token)

    assert excinfo.value.status_code == 403
    assert excinfo.value.detail.startswith("This API key expired on ")
    assert db.organizations.validation_calls == 0
    assert identity_fields["api_key_generation"] == generation
    assert identity_fields["auth_failure_reason"] == "expired"


@pytest.mark.asyncio
@pytest.mark.parametrize("jti_check", JTI_CHECKS)
@pytest.mark.parametrize(
    ("algorithm", "secret", "jti"),
    [("HS256", None, None), ("HS256", None, JTI), ("HS512", API_KEY_SECRET, JTI)],
    ids=["hs256-without-jti", "hs256", "hs512"],
)
async def test_api_token_authenticates_until_it_is_revoked(
    monkeypatch: pytest.MonkeyPatch, algorithm: str, secret: str | None, jti: str | None, jti_check: str
) -> None:
    """Catches a check that refuses one kind of key, or that trusts its signature without the stored row."""
    key = _sign_key(algorithm, secret or settings.SECRET_KEY, jti=jti)
    db, stored = await _store_signed_key(monkeypatch, key, jti_check)

    with structlog.testing.capture_logs() as logs:
        assert (await org_auth_service.get_current_org_cached(key, db)).organization_id == "o_signed_key"

        stored.valid = False
        org_auth_service._current_org_cache.clear()
        with pytest.raises(HTTPException) as exc_info:
            await org_auth_service.get_current_org_cached(key, db)
    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == org_auth_service._revoked_api_key_detail()
    assert [log for log in logs if log["event"] == CHECKS_DISAGREE] == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "forge",
    [
        pytest.param(lambda: _sign_key("HS256", OTHER_SECRET), id="hs256-unknown-secret"),
        pytest.param(lambda: _sign_key("HS512", OTHER_SECRET), id="hs512-unknown-secret"),
        pytest.param(lambda: _sign_key("HS256", API_KEY_SECRET), id="hs256-with-the-hs512-secret"),
        pytest.param(lambda: _sign_key("HS512", settings.SECRET_KEY), id="hs512-with-secret-key"),
        pytest.param(lambda: _sign_key("HS384", settings.SECRET_KEY), id="hs384"),
        pytest.param(lambda: _relabel_key(_sign_key("HS256", settings.SECRET_KEY), "HS512"), id="hs256-as-hs512"),
        pytest.param(lambda: _relabel_key(_sign_key("HS512", API_KEY_SECRET), "HS256"), id="hs512-as-hs256"),
        pytest.param(lambda: _relabel_key(_sign_key("HS512", API_KEY_SECRET), "none"), id="none"),
        pytest.param(lambda: jwt.encode({"sub": "o_signed_key", "exp": 4102444800}, "", "none"), id="unsigned"),
        pytest.param(lambda: _sign_key("HS256", settings.SECRET_KEY)[:-3], id="hs256-cut-off"),
        pytest.param(lambda: _sign_key("HS512", API_KEY_SECRET)[:-43], id="hs512-cut-off-to-the-hs256-length"),
    ],
)
async def test_api_token_passes_only_with_the_secret_that_its_alg_names(
    monkeypatch: pytest.MonkeyPatch, forge: Callable[[], str]
) -> None:
    """Catches a decoder that tries both secrets or trusts an alg it does not know: the stored row matches here, so
    only the signature check can refuse the key."""
    key = forge()
    db, _ = await _store_signed_key(monkeypatch, key)

    with pytest.raises(HTTPException) as exc_info:
        await org_auth_service.get_current_org_cached(key, db)

    assert exc_info.value.status_code == 403
    assert security.api_key_lifecycle(key) is None
    assert security.api_key_generation_from_token(key) is None


def test_stored_keys_are_found_by_the_digests_they_were_stored_with(monkeypatch: pytest.MonkeyPatch) -> None:
    """Catches a change of a digest's secret, context or hash: stored keys would not be found by their digest."""
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-digest-secret-canary-value")
    monkeypatch.setattr(settings, "API_KEY_SIGNING_SECRET", SecretStr(API_KEY_SECRET))
    hs256_key = _sign_key("HS256", settings.SECRET_KEY)
    hs512_key = _sign_key("HS512", API_KEY_SECRET)

    def keyed(key: str, secret: str) -> str:
        return hmac.new(secret.encode(), b"skyvern-api-key-lookup-v1\0" + key.encode(), hashlib.sha256).hexdigest()

    without_secret = hashlib.sha256(b"skyvern-api-key-exact-match-v1\0" + hs256_key.encode()).hexdigest()
    assert security.stored_api_key_lookup_digests(hs256_key) == (without_secret, keyed(hs256_key, settings.SECRET_KEY))
    assert security.stored_api_key_lookup_digests(hs512_key) == (keyed(hs512_key, API_KEY_SECRET),)
    for key in (hs256_key, hs512_key):
        lifecycle = security.api_key_lifecycle(key)
        assert lifecycle is not None and lifecycle[1] == security.stored_api_key_lookup_digests(key)[0]


def _change_claims(key: str, **claims: object) -> str:
    header, _, signature = key.split(".")
    changed = jwt.decode(key, options={"verify_signature": False}) | claims
    return ".".join([header, base64.urlsafe_b64encode(json.dumps(changed).encode()).decode().rstrip("="), signature])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("jti", "present", "accepted_by"),
    [
        pytest.param(JTI, lambda key: key, {"exact_match"}, id="stored-key"),
        pytest.param(None, lambda key: key, set(), id="stored-key-without-jti"),
        pytest.param("1", lambda key: key, set(), id="stored-key-with-a-short-jti"),
        pytest.param(JTI, lambda key: _sign_key("HS256", OTHER_SECRET, jti=JTI[::-1]), set(), id="made-up-key"),
        pytest.param(JTI, lambda key: key[:-43] + "A" * 43, set(), id="other-signature"),
        pytest.param(JTI, lambda key: key + "A" * 43, set(), id="longer-signature"),
        pytest.param(JTI, lambda key: _change_claims(key, exp=4102444800), set(), id="later-end-date"),
        pytest.param(JTI, lambda key: _change_claims(key, sub="o_other"), set(), id="other-organization"),
        pytest.param(JTI, lambda key: _change_claims(key, token_type="ui_session"), set(), id="ui-session-claim"),
    ],
)
async def test_without_a_valid_signature_only_an_exact_match_with_a_jti_passes(
    monkeypatch: pytest.MonkeyPatch, jti: str | None, present: Callable[[str], str], accepted_by: set[str]
) -> None:
    """Catches an exact match that lets in a key we did not store, or one without a jti, which a holder of SECRET_KEY
    can rebuild."""
    stored_key = _sign_key("HS256", settings.SECRET_KEY, jti=jti)
    key = present(stored_key)
    for jti_check in JTI_CHECKS:
        db, stored = await _store_signed_key(monkeypatch, stored_key, jti_check)
        # Every digest the key could be stored under leads to the row, so only the check itself can refuse the key.
        agent_function = org_auth_service.app.AGENT_FUNCTION
        agent_function.keys_by_digest = {
            digest: stored for digest in security.stored_api_key_lookup_digests(stored_key)
        }
        org_auth_service._current_org_cache.clear()

        with structlog.testing.capture_logs() as logs, monkeypatch.context() as other_secret:
            other_secret.setattr(settings, "SECRET_KEY", OTHER_SECRET[::-1])
            outcomes = []
            for _ in range(2):
                try:
                    outcomes.append((await org_auth_service.get_current_org_cached(key, db)).organization_id)
                except HTTPException as exc:
                    outcomes.append(exc.status_code)

        assert outcomes == ["o_signed_key" if jti_check in accepted_by else 403] * 2
        assert db.organizations.validation_calls == 0
        assert accepted_by or len(agent_function.lookups) <= 1
        disagreements = [log for log in logs if log["event"] == CHECKS_DISAGREE]
        assert bool(disagreements) is (jti_check == "compare" and "exact_match" in accepted_by)
        assert all(key.rpartition(".")[2] not in str(log) for log in logs)


@pytest.mark.asyncio
async def test_compare_reports_a_key_that_an_exact_match_would_refuse(monkeypatch: pytest.MonkeyPatch) -> None:
    """Catches a switch to the exact match while stored keys still lack the digest it needs: they would all get 403."""
    key = _sign_key("HS256", settings.SECRET_KEY)
    db, stored = await _store_signed_key(monkeypatch, key, "compare")
    org_auth_service.app.AGENT_FUNCTION.keys_by_digest = {}

    with structlog.testing.capture_logs() as logs:
        assert (await org_auth_service.get_current_org_cached(key, db)).organization_id == "o_signed_key"

    assert [log for log in logs if log["event"] == CHECKS_DISAGREE] == [
        {
            "event": CHECKS_DISAGREE,
            "log_level": "warning",
            "organization_id": "o_signed_key",
            "signature_check_token_id": stored.id,
            "exact_match_token_id": None,
        }
    ]


@pytest.mark.asyncio
async def test_cached_api_authentication_decodes_once_before_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-cached-api-secret-canary-value")
    organization = _make_org("org-api-token-cached")
    repository = _FakeOrganizationsRepository(organization)
    db = _FakeAgentDB(repository)
    token = create_access_token(organization.organization_id, expires_delta=timedelta(hours=1))
    await repository.create_org_auth_token(
        organization_id=organization.organization_id,
        token_type=OrganizationAuthTokenType.api,
        token=token,
    )
    await org_auth_service.get_current_org_cached(token, db)

    decode = security.jwt.decode
    decode_calls = 0

    def count_decode(*args: object, **kwargs: object) -> dict:
        nonlocal decode_calls
        decode_calls += 1
        return decode(*args, **kwargs)

    monkeypatch.setattr(security.jwt, "decode", count_decode)

    resolved_organization = await org_auth_service.get_current_org_cached(token, db)

    assert resolved_organization.organization_id == organization.organization_id
    assert decode_calls == 1


@pytest.mark.asyncio
async def test_repeated_ui_session_mints_keep_token_rows_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-bounded-ui-session-secret-canary")
    monkeypatch.setattr(settings, "UI_SESSION_TOKEN_TTL_MINUTES", 2)
    organization = _make_org("org-ui-session-bounded")
    repository = _FakeOrganizationsRepository(organization)
    db = _FakeAgentDB(repository)
    monkeypatch.setattr(org_auth_token_service.app, "DATABASE", db)

    with freeze_time("2030-01-01T00:00:00Z") as frozen_time:
        first_token, _ = await org_auth_token_service.create_org_ui_session_token(organization.organization_id)
        for _ in range(5):
            reused_token, _ = await org_auth_token_service.create_org_ui_session_token(organization.organization_id)
            assert reused_token.token == first_token.token
        assert repository.create_calls == 1

        for _ in range(6):
            frozen_time.tick(delta=timedelta(seconds=61))
            await org_auth_token_service.create_org_ui_session_token(organization.organization_id)

    assert len(repository.rows) <= 2


@pytest.mark.asyncio
async def test_revoking_a_ui_session_token_takes_effect_despite_the_auth_cache(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token, db, repository = await _mint_ui_session_token(monkeypatch)

    # Authenticate once so a cached entry would exist for this token.
    organization = await org_auth_service.get_current_org_cached(token, db)
    assert organization.organization_id == "org-ui-session"

    for auth_token in repository.tokens.values():
        auth_token.valid = False

    with pytest.raises(HTTPException) as exc_info:
        await org_auth_service.get_current_org_cached(token, db)

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_revoked_ui_session_token_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    token, db, _ = await _mint_ui_session_token(monkeypatch, valid=False)

    with pytest.raises(HTTPException) as exc_info:
        await org_auth_service.get_current_org_cached(token, db)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Invalid credentials"


@pytest.mark.asyncio
async def test_ui_session_token_is_not_accepted_by_api_only_resolver(monkeypatch: pytest.MonkeyPatch) -> None:
    token, db, _ = await _mint_ui_session_token(monkeypatch)

    with pytest.raises(HTTPException) as exc_info:
        await org_auth_service.resolve_org_from_api_key(token, db)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Invalid credentials"


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", "/"])
async def test_self_hosted_api_key_route_rejects_ui_session_token(
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
) -> None:
    token, _, _ = await _mint_ui_session_token(monkeypatch)

    with _organization_routes_client(monkeypatch) as client:
        response = client.get(
            f"/api/v1/organizations/org-ui-session/apikeys{suffix}",
            headers={"x-api-key": token},
        )

    assert response.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", "/"])
async def test_api_key_route_accepts_api_token(
    monkeypatch: pytest.MonkeyPatch,
    suffix: str,
) -> None:
    token, _, _ = await _mint_api_token(monkeypatch)

    with _organization_routes_client(monkeypatch) as client:
        response = client.get(
            f"/api/v1/organizations/org-api-route/apikeys{suffix}",
            headers={"x-api-key": token},
        )

    assert response.status_code == 200
    assert len(response.json()["api_keys"]) == 1


@pytest.mark.asyncio
async def test_scoped_key_cannot_retrieve_full_org_secret_from_legacy_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token, _, _ = await _mint_api_token(monkeypatch)
    monkeypatch.setattr(
        org_auth_service.app.AGENT_FUNCTION,
        "resolve_api_key_profile",
        AsyncMock(
            return_value=APIKeyAuthProfile(
                "scoped", None, True, scopes=frozenset({"api_key.list"}), reach="organization"
            )
        ),
    )

    with _organization_routes_client(monkeypatch) as client:
        response = client.get(
            "/api/v1/organizations/org-api-route/apikeys",
            headers={"x-api-key": token},
        )

    assert response.status_code == 403


@pytest.mark.asyncio
async def test_raw_api_key_validation_denies_scoped_keys_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    token, db, _ = await _mint_api_token(monkeypatch)
    monkeypatch.setattr(
        org_auth_service.app.AGENT_FUNCTION,
        "resolve_api_key_profile",
        AsyncMock(return_value=APIKeyAuthProfile("scoped", None, True, reach="organization")),
    )

    with pytest.raises(HTTPException) as exc_info:
        await org_auth_service.resolve_org_from_api_key(token, db)

    assert exc_info.value.status_code == 403


@pytest.mark.asyncio
async def test_self_hosted_credential_gate_accepts_ui_session_token(monkeypatch: pytest.MonkeyPatch) -> None:
    token, db, _ = await _mint_ui_session_token(monkeypatch)
    agent_function = AgentFunction()

    async def reject_digest_lookup(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("UI sessions must not enter the API key digest path")

    monkeypatch.setattr(agent_function, "resolve_api_key_by_lookup_digest", reject_digest_lookup)
    monkeypatch.setattr(org_auth_service.app, "AGENT_FUNCTION", agent_function)
    monkeypatch.setattr(org_auth_service.app, "DATABASE", db)

    organization = await org_auth_service.get_current_org_for_credential_routes(x_api_key=token)

    assert organization.organization_id == "org-ui-session"


@pytest.mark.asyncio
async def test_ordinary_organization_route_accepts_ui_session_token(monkeypatch: pytest.MonkeyPatch) -> None:
    token, _, _ = await _mint_ui_session_token(monkeypatch)

    with _organization_routes_client(monkeypatch) as client:
        response = client.get(
            "/api/v1/organizations/me",
            headers={"x-api-key": token},
        )

    assert response.status_code == 200
    assert response.json()["organization_id"] == "org-ui-session"


@pytest.mark.parametrize(
    ("expires_at", "expected"),
    [(float("nan"), None), (float("inf"), None), (float("-inf"), None), (10**1000, 10**1000)],
)
def test_ui_session_expiration_accepts_only_finite_values(expires_at: float, expected: int | None) -> None:
    claims = {"sub": "org-ui-session", "token_type": OrganizationAuthTokenType.ui_session.value, "exp": expires_at}
    token = jwt.encode(claims, settings.SECRET_KEY, algorithm="HS256")

    assert org_auth_token_service._ui_session_expiration(SimpleNamespace(token=token), "org-ui-session") == expected


@pytest.mark.asyncio
async def test_ui_session_row_without_signed_type_claim_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "SECRET_KEY", "unit-test-missing-claim-secret-canary")
    organization = _make_org("org-ui-session")
    repository = _FakeOrganizationsRepository(organization)
    db = _FakeAgentDB(repository)
    token = create_access_token(organization.organization_id, expires_delta=timedelta(minutes=2))
    await repository.create_org_auth_token(
        organization_id=organization.organization_id,
        token_type=OrganizationAuthTokenType.ui_session,
        token=token,
    )

    with pytest.raises(HTTPException) as exc_info:
        await org_auth_service.get_current_org_cached(token, db)

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Invalid credentials"


def test_credential_bearing_routes_use_the_deployment_aware_gate() -> None:
    import inspect
    from typing import Annotated, get_args, get_origin

    from skyvern.forge.sdk.routes import agent_protocol
    from skyvern.forge.sdk.routes import credentials as credentials_routes
    from skyvern.forge.sdk.routes import custom_llms, google_oauth, microsoft_oauth

    # Every module holding credential- or credential-config-bearing routes. Enumerated from the
    # modules rather than listed by name, so a newly added route fails this test instead of silently
    # defaulting to the permissive dependency. Intentional exemptions must be named with a reason.
    # cloud/ modules are covered by the cloud test suite; this file syncs to the OSS repo where they do
    # not exist.
    CREDENTIAL_ROUTE_MODULES = (
        credentials_routes,
        custom_llms,
        google_oauth,
        microsoft_oauth,
    )
    EXEMPT_FROM_CREDENTIAL_GATE: dict[str, str] = {}

    def route_dependencies(handler: object) -> set[object]:
        # Both declaration styles count: `x = Depends(dep)` and `Annotated[T, Depends(dep)]`. Reading
        # only defaults makes every Annotated route invisible, which is how the OAuth modules stayed
        # ungated while this test reported green.
        dependencies: set[object] = set()
        for parameter in inspect.signature(handler).parameters.values():
            if parameter.default is not inspect.Parameter.empty:
                dependencies.add(getattr(parameter.default, "dependency", None))
            if get_origin(parameter.annotation) is Annotated:
                for metadata in get_args(parameter.annotation)[1:]:
                    dependencies.add(getattr(metadata, "dependency", None))
        return dependencies

    def is_org_authed_route(handler: object, module: object) -> bool:
        if not callable(handler) or getattr(handler, "__module__", None) != module.__name__:
            return False
        return bool(
            route_dependencies(handler)
            & {
                org_auth_service.get_current_org,
                org_auth_service.get_current_org_for_credential_routes,
            }
        )

    credential_route_handlers = {
        f"{module.__name__}.{name}": handler
        for module in CREDENTIAL_ROUTE_MODULES
        for name, handler in vars(module).items()
        if is_org_authed_route(handler, module)
    }
    assert credential_route_handlers, "found no credential routes to check — the enumeration broke"

    for name, handler in sorted(credential_route_handlers.items()):
        if name in EXEMPT_FROM_CREDENTIAL_GATE:
            continue
        dependencies = route_dependencies(handler)
        assert org_auth_service.get_current_org_for_credential_routes in dependencies, (
            f"{name} must use the deployment-aware credential gate"
        )
        assert org_auth_service.get_current_org not in dependencies, (
            f"{name} still accepts a ui_session token via the ungated dependency"
        )

    api_key_route_dependencies = {
        getattr(parameter.default, "dependency", None)
        for parameter in inspect.signature(agent_protocol.get_api_keys).parameters.values()
        if parameter.default is not inspect.Parameter.empty
    }
    assert org_auth_service.get_current_org_with_api_token in api_key_route_dependencies
    assert org_auth_service.get_current_org_for_credential_routes not in api_key_route_dependencies

    api_key_resolver_dependencies = {
        getattr(parameter.default, "dependency", None)
        for parameter in inspect.signature(org_auth_service.get_current_org_with_api_token).parameters.values()
        if parameter.default is not inspect.Parameter.empty
    }
    assert org_auth_service.get_current_org_for_credential_routes not in api_key_resolver_dependencies


@pytest.mark.asyncio
async def test_get_current_org_forwards_optional_attribution_header_to_authentication_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    organization = _make_org("org-attribution")
    calls: list[tuple[str, str | None]] = []

    async def authentication_callback(
        token: str,
        attribution_header: str | None = None,
    ) -> Organization:
        calls.append((token, attribution_header))
        return organization

    monkeypatch.setattr(
        org_auth_service,
        "app",
        SimpleNamespace(authentication_function=authentication_callback),
    )

    resolved = await org_auth_service.get_current_org(
        authorization="Bearer clerk-token",
        x_posthog_attribution="encoded-attribution",
    )

    assert resolved == organization
    assert calls == [("clerk-token", "encoded-attribution")]


def test_get_current_org_with_authentication_forwards_optional_attribution_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    organization = _make_org("org-attribution-authentication")
    calls: list[tuple[str, str | None]] = []

    async def authentication_callback(
        token: str,
        attribution_header: str | None = None,
    ) -> Organization:
        calls.append((token, attribution_header))
        return organization

    monkeypatch.setattr(
        org_auth_service,
        "app",
        SimpleNamespace(authentication_function=authentication_callback),
    )

    fastapi_app = FastAPI()

    @fastapi_app.get("/organization")
    async def get_organization(
        current_organization: Organization = Depends(org_auth_service.get_current_org_with_authentication),
    ) -> Organization:
        return current_organization

    parameters = fastapi_app.openapi()["paths"]["/organization"]["get"]["parameters"]
    assert all(parameter["name"] != org_auth_service.POSTHOG_ATTRIBUTION_HEADER for parameter in parameters)

    with TestClient(fastapi_app) as client:
        attributed_response = client.get(
            "/organization",
            headers={
                "Authorization": "Bearer clerk-token",
                org_auth_service.POSTHOG_ATTRIBUTION_HEADER: "encoded-attribution",
            },
        )
        un_attributed_response = client.get(
            "/organization",
            headers={"Authorization": "Bearer clerk-token"},
        )

    assert attributed_response.status_code == 200
    assert un_attributed_response.status_code == 200
    assert calls == [
        ("clerk-token", "encoded-attribution"),
        ("clerk-token", None),
    ]


@pytest.mark.asyncio
async def test_authenticate_helper_requires_attribution_aware_callback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    organization = _make_org("org-legacy")
    tokens: list[str] = []

    async def authentication_callback(token: str) -> Organization:
        tokens.append(token)
        return organization

    monkeypatch.setattr(
        org_auth_service,
        "app",
        SimpleNamespace(authentication_function=authentication_callback),
    )

    with pytest.raises(TypeError, match="positional argument"):
        await org_auth_service.authenticate_helper(
            "Bearer clerk-token",
            attribution_header="encoded-attribution",
        )

    assert tokens == []


@pytest.mark.asyncio
async def test_basic_auth_header_is_not_treated_as_a_skyvern_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A self-hosted UI origin gated by HTTP basic auth sends Basic credentials to the API too."""
    calls: list[str] = []

    async def authentication_callback(token: str, attribution_header: str | None = None) -> Organization:
        calls.append(token)
        return _make_org("org-basic")

    monkeypatch.setattr(
        org_auth_service,
        "app",
        SimpleNamespace(authentication_function=authentication_callback),
    )

    with pytest.raises(HTTPException) as excinfo:
        await org_auth_service.get_current_org(authorization="Basic dXNlcjpwYXNzd29yZA==")

    assert excinfo.value.status_code == 403
    assert excinfo.value.detail == "Invalid credentials"
    assert calls == []


@pytest.mark.asyncio
async def test_basic_auth_header_does_not_shadow_a_valid_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    organization = _make_org("org-basic-with-key")

    async def resolve(x_api_key: str, db: object, **_: object) -> Organization:
        return organization

    monkeypatch.setattr(org_auth_service, "get_current_org_cached", resolve)
    monkeypatch.setattr(
        org_auth_service,
        "app",
        SimpleNamespace(authentication_function=None, DATABASE=object()),
    )

    resolved = await org_auth_service.get_current_org(
        x_api_key="skyvern-api-key",
        authorization="Basic dXNlcjpwYXNzd29yZA==",
    )

    assert resolved == organization


def test_bearer_scheme_is_matched_case_insensitively() -> None:
    assert org_auth_service.extract_bearer_token("bearer token-canary") == "token-canary"
    assert org_auth_service.extract_bearer_token("BEARER token-canary") == "token-canary"
    assert org_auth_service.extract_bearer_token("Basic token-canary") is None
    assert org_auth_service.extract_bearer_token("token-canary") is None
    assert org_auth_service.extract_bearer_token("Bearer ") is None


_PRINCIPAL_FIELDS = ("auth_kind", "user_id", "org_role", "org_role_claim", "token_has_organization_claim")
_NO_USER = {
    "user_id": None,
    "org_role": None,
    "org_role_claim": None,
    "token_has_organization_claim": None,
    "app_role": None,
    "app_role_is_authoritative": False,
    "impersonator_user_id": None,
}
_ADMIN = {
    "user_id": "user_admin",
    "org_role": "org:admin",
    "org_role_claim": "org_role",
    "token_has_organization_claim": None,
    "app_role": None,
    "app_role_is_authoritative": False,
    "impersonator_user_id": None,
}
_MEMBER = {
    "user_id": "user_member",
    "org_role": "member",
    "org_role_claim": "o.rol",
    "token_has_organization_claim": None,
    "app_role": None,
    "app_role_is_authoritative": False,
    "impersonator_user_id": None,
}
_ROLELESS = {
    "user_id": "user_roleless",
    "org_role": None,
    "org_role_claim": None,
    "token_has_organization_claim": None,
    "app_role": None,
    "app_role_is_authoritative": False,
    "impersonator_user_id": None,
}


class _StubIdentityProvider(AgentFunction):
    """Stands in for a deployment's identity provider: maps a bearer token to the user it proves."""

    def __init__(self) -> None:
        self.resolved: list[tuple[str, str]] = []

    async def resolve_bearer_identity(
        self, bearer_token: str, organization_id: str, *, bearer_authenticated: bool = False
    ) -> BearerIdentityResolution:
        self.resolved.append((bearer_token, organization_id))
        if bearer_token == "stale-bearer":
            raise HTTPException(status_code=403, detail="Auth token is expired")
        if bearer_token == "broken-bearer":
            raise RuntimeError("identity provider lookup failed")
        identity = {"admin-bearer": _ADMIN, "member-bearer": _MEMBER, "roleless-bearer": _ROLELESS}.get(bearer_token)
        if identity:
            return BearerIdentityResolution(BearerIdentity(**identity), BearerIdentityStatus.verified)
        return BearerIdentityResolution(None, BearerIdentityStatus.organization_mismatch)


def _principal_app() -> FastAPI:
    fastapi_app = FastAPI()
    fastapi_app.add_middleware(RequestLoggingMiddleware)

    def principal() -> dict[str, object] | None:
        resolved = get_request_principal()
        if resolved is None:
            return None
        values = asdict(resolved)
        for field in (
            "api_key_token_id",
            "api_key_access_mode",
            "api_key_scopes",
            "api_key_folder_grants",
            "api_key_reach",
            "api_key_name",
            "unattended",
        ):
            values.pop(field, None)
        return values

    @fastapi_app.post("/org")
    async def org(_: Organization = Depends(org_auth_service.get_current_org)) -> dict[str, object] | None:
        return principal()

    @fastapi_app.post("/stable-response")
    async def stable_response(
        _: Annotated[Organization, Depends(org_auth_service.get_current_org)],
    ) -> dict[str, str]:
        return {"result": "unchanged"}

    @fastapi_app.post("/credential")
    async def credential(
        _: Organization = Depends(org_auth_service.get_current_org_for_credential_routes),
    ) -> dict[str, object] | None:
        return principal()

    @fastapi_app.post("/organizations/{organization_id}/api-token")
    async def api_token(
        _: Organization = Depends(org_auth_service.get_current_org_with_api_token),
    ) -> dict[str, object] | None:
        return principal()

    @fastapi_app.post("/caller")
    async def caller(
        _: CallerContext = Depends(org_auth_service.get_current_caller_context),
    ) -> dict[str, object] | None:
        return principal()

    @fastapi_app.post("/authentication")
    async def authentication(
        _: Organization = Depends(org_auth_service.get_current_org_with_authentication),
    ) -> dict[str, object] | None:
        return principal()

    @fastapi_app.post("/org-and-user")
    async def org_and_user(
        _: Organization = Depends(org_auth_service.get_current_org),
        __: str | None = Depends(org_auth_service.get_current_user_id_or_none),
    ) -> dict[str, object] | None:
        return principal()

    @fastapi_app.post("/credential-and-user")
    async def credential_and_user(
        current_org: Annotated[Organization, Depends(org_auth_service.get_current_org_for_credential_routes)],
        user_id: Annotated[str | None, Depends(org_auth_service.get_current_user_id_or_none)],
    ) -> dict[str, object]:
        return {"organization_id": current_org.organization_id, "user_id": user_id, "principal": principal()}

    @fastapi_app.post("/anonymous")
    async def anonymous() -> dict[str, object] | None:
        return principal()

    @fastapi_app.websocket("/stream")
    async def stream(websocket: WebSocket) -> None:
        await streaming_auth(websocket, folder_action="workflow_run.read", folder_resource={"workflow_run_id": "wr_1"})
        await websocket.send_json(principal())
        await websocket.close()

    return fastapi_app


@pytest.fixture
def raw_request_log(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    log = MagicMock()
    monkeypatch.setattr(request_logging, "LOG", log)
    monkeypatch.setattr(request_logging.settings, "LOG_RAW_API_REQUESTS", True)
    return log


def _logged_principals(log: MagicMock, extra_fields: tuple[str, ...] = ()) -> list[dict[str, object]]:
    assert all(call.args == ("api.raw_request",) for call in log.info.call_args_list)
    return [
        {
            field: call.kwargs[field]
            for field in ("organization_id", *_PRINCIPAL_FIELDS, *extra_fields)
            if field in call.kwargs
        }
        for call in log.info.call_args_list
    ]


def _logged_principal_snapshot(principal: dict[str, object]) -> dict[str, object]:
    return {field: principal[field] for field in ("organization_id", *_PRINCIPAL_FIELDS)}


def _principal_payload(organization_id: str, expected: dict[str, object]) -> dict[str, object]:
    return {"organization_id": organization_id, **expected}


def _use_bearer_authentication(monkeypatch: pytest.MonkeyPatch, organization: Organization | None) -> None:
    """Configure bearer authentication for ``organization``, or none at all as in a self-hosted deployment."""

    async def authenticate(token: str, attribution_header: str | None = None) -> Organization | None:
        return None if token == "stale-bearer" else organization

    async def authenticate_user(token: str) -> str | None:
        return None if token == "stale-bearer" else f"user-of-{token}"

    configured = organization is not None
    monkeypatch.setattr(org_auth_service.app, "authentication_function", authenticate if configured else None)
    monkeypatch.setattr(org_auth_service.app, "authenticate_user_function", authenticate_user if configured else None)


async def _principal_credentials(
    monkeypatch: pytest.MonkeyPatch,
    key_type: str | None,
    authorization: str | None,
) -> tuple[dict[str, str], str, _StubIdentityProvider]:
    headers = {"Authorization": authorization} if authorization else {}
    if key_type == "api":
        headers["x-api-key"], _, repository = await _mint_api_token(monkeypatch)
    elif key_type == "ui_session":
        headers["x-api-key"], db, repository = await _mint_ui_session_token(monkeypatch)
        monkeypatch.setattr(org_auth_service.app, "DATABASE", db)
    else:
        repository = _FakeOrganizationsRepository(_make_org("org-bearer-only"))
    _use_bearer_authentication(monkeypatch, None if key_type else repository.organization)
    identity_provider = _StubIdentityProvider()
    monkeypatch.setattr(org_auth_service.app, "AGENT_FUNCTION", identity_provider)
    return headers, repository.organization.organization_id, identity_provider


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("key_type", "authorization", "expected"),
    [
        ("api", None, {"auth_kind": "api_key", **_NO_USER}),
        ("ui_session", None, {"auth_kind": "ui_session", **_NO_USER}),
        ("api", "Bearer admin-bearer", {"auth_kind": "api_key_and_bearer", **_ADMIN}),
        ("ui_session", "Bearer member-bearer", {"auth_kind": "ui_session_and_bearer", **_MEMBER}),
        ("ui_session", "Bearer roleless-bearer", {"auth_kind": "ui_session_and_bearer", **_ROLELESS}),
        ("ui_session", "Bearer stale-bearer", {"auth_kind": "ui_session", **_NO_USER}),
        ("ui_session", "Bearer bearer-of-another-organization", {"auth_kind": "ui_session", **_NO_USER}),
        ("ui_session", "Bearer broken-bearer", {"auth_kind": "ui_session", **_NO_USER}),
        ("api", "Basic dXNlcjpwYXNzd29yZA==", {"auth_kind": "api_key", **_NO_USER}),
        (None, "Bearer admin-bearer", {"auth_kind": "bearer", **_ADMIN}),
        (None, "Bearer roleless-bearer", {"auth_kind": "bearer", **_ROLELESS}),
        (None, "Bearer bearer-of-another-organization", {"auth_kind": "bearer", **_NO_USER}),
    ],
    ids=[
        "api-key-only",
        "ui-session-only",
        "api-key-and-valid-bearer",
        "ui-session-and-valid-bearer",
        "ui-session-and-bearer-without-a-role-claim",
        "ui-session-and-stale-bearer",
        "ui-session-and-bearer-of-another-organization",
        "ui-session-and-failing-identity-lookup",
        "api-key-and-basic-authorization",
        "bearer-only-with-a-role-claim",
        "bearer-only-without-a-role-claim",
        "bearer-only-without-a-proven-user",
    ],
)
async def test_raw_request_record_carries_the_request_principal(
    monkeypatch: pytest.MonkeyPatch,
    raw_request_log: MagicMock,
    key_type: str | None,
    authorization: str | None,
    expected: dict[str, object],
) -> None:
    headers, organization_id, _ = await _principal_credentials(monkeypatch, key_type, authorization)

    with TestClient(_principal_app()) as client:
        response = client.post("/org", headers=headers)

    principal = _principal_payload(organization_id, expected)
    assert response.status_code == 200
    assert response.json() == principal
    expected_log = _logged_principal_snapshot(principal)
    if key_type == "api":
        expected_log["api_key_generation"] = "v2"
    assert _logged_principals(raw_request_log, ("api_key_generation", "auth_failure_reason")) == [expected_log]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("path", "key_type", "authorization", "expected"),
    [
        (path, key_type, authorization, expected)
        for path in ("/org", "/credential", "/organizations/{organization_id}/api-token", "/caller", "/authentication")
        for key_type, authorization, expected in (
            ("api", "Bearer admin-bearer", {"auth_kind": "api_key_and_bearer", **_ADMIN}),
            ("api", "Bearer stale-bearer", {"auth_kind": "api_key", **_NO_USER}),
            (None, "Bearer admin-bearer", {"auth_kind": "bearer", **_ADMIN}),
        )
        if key_type is None or path != "/authentication"
    ]
    + [
        (path, "ui_session", "Bearer member-bearer", {"auth_kind": "ui_session_and_bearer", **_MEMBER})
        for path in ("/credential", "/caller")
    ],
)
async def test_every_org_auth_dependency_resolves_the_principal_without_changing_the_outcome(
    monkeypatch: pytest.MonkeyPatch,
    raw_request_log: MagicMock,
    path: str,
    key_type: str | None,
    authorization: str,
    expected: dict[str, object],
) -> None:
    # The base agent function, which the stub inherits, lets credential routes accept a ui_session token.
    headers, organization_id, _ = await _principal_credentials(monkeypatch, key_type, authorization)
    if authorization == "Bearer stale-bearer":
        # A deployment with bearer authentication configured rejects the stale bearer and falls back to the key.
        _use_bearer_authentication(monkeypatch, _make_org(organization_id))

    with TestClient(_principal_app()) as client:
        response = client.post(path.format(organization_id=organization_id), headers=headers)

    principal = _principal_payload(organization_id, expected)
    assert response.status_code == 200
    assert response.json() == principal
    assert _logged_principals(raw_request_log) == [_logged_principal_snapshot(principal)]


@pytest.mark.asyncio
async def test_credential_route_intersects_scoped_api_key_with_valid_bearer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers, organization_id, identity_provider = await _principal_credentials(
        monkeypatch, "api", "Bearer admin-bearer"
    )
    _use_bearer_authentication(monkeypatch, _make_org(organization_id))
    monkeypatch.setattr(
        identity_provider,
        "resolve_api_key_profile",
        AsyncMock(
            return_value=APIKeyAuthProfile(
                "scoped",
                None,
                True,
                scopes=frozenset({"workflow_run.read"}),
                workflow_folder_grants=frozenset({"folder_1"}),
                reach="organization",
            )
        ),
    )

    with TestClient(_principal_app()) as client:
        response = client.post("/credential", headers=headers)

    assert response.status_code == 200
    assert response.json() == _principal_payload(
        organization_id,
        {
            "auth_kind": "scoped_api_key_and_bearer",
            **_ADMIN,
        },
    )
    assert identity_provider.resolved == [("admin-bearer", organization_id)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("lookup_error", "expected"),
    [
        (RuntimeError("profile lookup unavailable"), (401, None)),
        (OperationalError("SELECT", {}, psycopg.OperationalError("max clients reached")), (503, "1")),
        (ConnectionPoolTimeoutError("QueuePool limit reached"), (503, "1")),
    ],
    ids=["unexpected-error", "connection-refused", "pool-exhausted"],
)
async def test_credential_route_fails_closed_when_validated_key_profile_lookup_fails(
    monkeypatch: pytest.MonkeyPatch, lookup_error: Exception, expected: tuple[int, str | None]
) -> None:
    headers, organization_id, identity_provider = await _principal_credentials(
        monkeypatch, "api", "Bearer admin-bearer"
    )
    _use_bearer_authentication(monkeypatch, _make_org(organization_id))
    profile_lookup = AsyncMock(side_effect=lookup_error)
    monkeypatch.setattr(identity_provider, "resolve_api_key_profile", profile_lookup)
    app = FastAPI()
    handler_calls = 0

    @app.post("/credential")
    async def credential(
        _: Annotated[Organization, Depends(org_auth_service.get_current_org_for_credential_routes)],
    ) -> dict[str, bool]:
        nonlocal handler_calls
        handler_calls += 1
        return {"handler_called": True}

    with TestClient(app) as client:
        response = client.post("/credential", headers=headers)

    assert (response.status_code, response.headers.get("retry-after")) == expected
    assert handler_calls == 0
    profile_lookup.assert_awaited_once_with(organization_id, "test-token-id-1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "profile",
    [APIKeyAuthProfile("full_org", None, True), APIKeyAuthProfile("member", "user_key", True), None],
    ids=["full-org", "member", "invalid-extra-key"],
)
async def test_credential_route_keeps_bearer_preference_for_non_scoped_api_keys(
    monkeypatch: pytest.MonkeyPatch,
    raw_request_log: MagicMock,
    profile: APIKeyAuthProfile | None,
) -> None:
    headers, organization_id, identity_provider = await _principal_credentials(
        monkeypatch, "api", "Bearer admin-bearer"
    )
    _use_bearer_authentication(monkeypatch, _make_org(organization_id))
    if profile is None:
        headers["x-api-key"] = "definitely-not-a-jwt"
    else:
        monkeypatch.setattr(identity_provider, "resolve_api_key_profile", AsyncMock(return_value=profile))

    path = "/credential-and-user" if profile is None else "/credential"
    with TestClient(_principal_app()) as client:
        response = client.post(path, headers=headers)

    assert response.status_code == 200
    principal = _principal_payload(organization_id, {"auth_kind": "bearer", **_ADMIN})
    assert response.json() == (
        {"organization_id": organization_id, "user_id": None, "principal": principal} if profile is None else principal
    )
    assert _logged_principals(raw_request_log, ("api_key_generation", "auth_failure_reason")) == [
        _logged_principal_snapshot(principal)
    ]


@pytest.mark.asyncio
async def test_two_users_behind_one_key_each_get_their_own_principal_across_a_cache_hit(
    monkeypatch: pytest.MonkeyPatch,
    raw_request_log: MagicMock,
) -> None:
    headers, organization_id, _ = await _principal_credentials(monkeypatch, "api", None)
    repository = org_auth_service.app.DATABASE.organizations

    with TestClient(_principal_app()) as client:
        responses = [
            client.post("/org", headers={**headers, "Authorization": f"Bearer {bearer}"})
            for bearer in ("admin-bearer", "member-bearer")
        ]

    assert repository.validation_calls == 1, "the second request must be served from the key cache"
    principals = [
        _principal_payload(organization_id, {"auth_kind": "api_key_and_bearer", **user}) for user in (_ADMIN, _MEMBER)
    ]
    assert [response.json() for response in responses] == principals
    assert _logged_principals(raw_request_log) == [_logged_principal_snapshot(principal) for principal in principals]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bearer_organization_id", "expected_conflict"),
    [("org-bearer-authority", True), ("org-ui-session", False)],
    ids=["different-orgs", "same-org"],
)
async def test_credential_route_principal_conflict_tracks_organization_or_bearer(
    monkeypatch: pytest.MonkeyPatch,
    raw_request_log: MagicMock,
    bearer_organization_id: str,
    expected_conflict: bool,
) -> None:
    headers, _, identity_provider = await _principal_credentials(monkeypatch, "ui_session", "Bearer admin-bearer")
    bearer_organization = _make_org(bearer_organization_id)

    async def authenticate(_token: str, _attribution_header: str | None = None) -> Organization:
        return bearer_organization

    async def authenticate_user(_token: str) -> str:
        return "user_admin"

    monkeypatch.setattr(org_auth_service.app, "authentication_function", authenticate)
    monkeypatch.setattr(org_auth_service.app, "authenticate_user_function", authenticate_user)

    with TestClient(_principal_app()) as client:
        response = client.post("/credential-and-user", headers=headers)

    expected_principal = {
        **_principal_payload(bearer_organization.organization_id, {"auth_kind": "bearer", **_ADMIN}),
    }
    assert response.status_code == 200
    assert response.json() == {
        "organization_id": bearer_organization.organization_id,
        "user_id": None,
        "principal": expected_principal,
    }
    assert identity_provider.resolved == [("admin-bearer", bearer_organization.organization_id)]
    log = raw_request_log.info.call_args.kwargs
    assert log["organization_id"] == bearer_organization.organization_id
    assert log["user_id"] == "user_admin"
    assert log["principal_resolution_conflict"] is expected_conflict


@pytest.mark.asyncio
async def test_credential_route_principal_is_stable_when_raw_request_logging_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    headers, _, identity_provider = await _principal_credentials(monkeypatch, "ui_session", "Bearer admin-bearer")
    bearer_organization = _make_org("org-ui-session")

    async def authenticate(_token: str, _attribution_header: str | None = None) -> Organization:
        return bearer_organization

    async def authenticate_user(_token: str) -> str:
        return "user_admin"

    monkeypatch.setattr(org_auth_service.app, "authentication_function", authenticate)
    monkeypatch.setattr(org_auth_service.app, "authenticate_user_function", authenticate_user)
    monkeypatch.setattr(request_logging.settings, "LOG_RAW_API_REQUESTS", False)

    with TestClient(_principal_app()) as client:
        response = client.post("/credential-and-user", headers=headers)

    assert response.status_code == 200
    assert response.json() == {
        "organization_id": bearer_organization.organization_id,
        "user_id": None,
        "principal": {
            **_principal_payload(bearer_organization.organization_id, {"auth_kind": "bearer", **_ADMIN}),
        },
    }
    assert identity_provider.resolved == [("admin-bearer", bearer_organization.organization_id)]


@pytest.mark.asyncio
async def test_concurrent_principal_resolutions_keep_one_canonical_result(
    monkeypatch: pytest.MonkeyPatch,
    raw_request_log: MagicMock,
) -> None:
    identity_provider = _StubIdentityProvider()
    first_lookup_started = asyncio.Event()
    release_first_lookup = asyncio.Event()

    async def resolve_identity(
        bearer_token: str, organization_id: str, *, bearer_authenticated: bool = False
    ) -> BearerIdentityResolution:
        identity_provider.resolved.append((bearer_token, organization_id))
        if bearer_token == "admin-bearer":
            first_lookup_started.set()
            await release_first_lookup.wait()
            return BearerIdentityResolution(BearerIdentity(**_ADMIN), BearerIdentityStatus.verified)
        return BearerIdentityResolution(BearerIdentity(**_MEMBER), BearerIdentityStatus.verified)

    monkeypatch.setattr(org_auth_service.app, "AGENT_FUNCTION", identity_provider)
    monkeypatch.setattr(identity_provider, "resolve_bearer_identity", resolve_identity)
    fastapi_app = _principal_app()

    @fastapi_app.post("/concurrent-principals")
    async def concurrent_principals() -> list[dict[str, object]]:
        first_task = asyncio.create_task(
            request_principal.resolve_request_principal("org-a", bearer_token="admin-bearer")
        )
        await asyncio.wait_for(first_lookup_started.wait(), timeout=1)
        second_task = asyncio.create_task(
            request_principal.resolve_request_principal("org-a", bearer_token="member-bearer")
        )
        await asyncio.sleep(0)
        release_first_lookup.set()
        first, second = await asyncio.wait_for(asyncio.gather(first_task, second_task), timeout=1)
        return [
            {
                key: sorted(value) if isinstance(value, frozenset) else value
                for key, value in asdict(principal).items()
                if key
                not in {
                    "api_key_token_id",
                    "api_key_access_mode",
                    "api_key_scopes",
                    "api_key_folder_grants",
                    "api_key_reach",
                    "api_key_name",
                    "unattended",
                }
            }
            for principal in (first, second)
        ]

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=fastapi_app), base_url="http://test") as client:
        response = await client.post("/concurrent-principals")

    expected = _principal_payload("org-a", {"auth_kind": "bearer", **_ADMIN})
    assert response.status_code == 200
    assert response.json() == [expected, expected]
    assert identity_provider.resolved == [("admin-bearer", "org-a")]
    assert raw_request_log.info.call_args.kwargs["user_id"] == "user_admin"
    assert raw_request_log.info.call_args.kwargs["principal_resolution_conflict"] is True


@pytest.mark.asyncio
async def test_fallback_principal_is_recomputed_when_its_resolution_key_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    identity_provider = _StubIdentityProvider()
    monkeypatch.setattr(org_auth_service.app, "AGENT_FUNCTION", identity_provider)
    context_token = request_principal._request_principal.set(None)
    try:
        first = await request_principal.resolve_request_principal("org-a", bearer_token="admin-bearer")
        second = await request_principal.resolve_request_principal("org-b", bearer_token="member-bearer")
    finally:
        request_principal._request_principal.reset(context_token)

    assert first.organization_id == "org-a"
    assert first.user_id == "user_admin"
    assert second.organization_id == "org-b"
    assert second.user_id == "user_member"
    assert identity_provider.resolved == [("admin-bearer", "org-a"), ("member-bearer", "org-b")]


@pytest.mark.asyncio
async def test_a_hanging_identity_lookup_cannot_hold_up_an_authenticated_request(
    monkeypatch: pytest.MonkeyPatch,
    raw_request_log: MagicMock,
) -> None:
    headers, organization_id, identity_provider = await _principal_credentials(
        monkeypatch, "api", "Bearer admin-bearer"
    )

    async def hang(
        bearer_token: str, organization_id: str, *, bearer_authenticated: bool = False
    ) -> BearerIdentityResolution:
        await asyncio.Event().wait()
        return BearerIdentityResolution(None, BearerIdentityStatus.lookup_failed)

    monkeypatch.setattr(identity_provider, "resolve_bearer_identity", hang)
    monkeypatch.setattr(request_principal, "BEARER_IDENTITY_TIMEOUT_SECONDS", 0.05)

    with TestClient(_principal_app()) as client:
        response = client.post("/org", headers=headers)

    assert response.status_code == 200
    assert response.json() == _principal_payload(organization_id, {"auth_kind": "api_key", **_NO_USER})
    assert raw_request_log.info.call_args.kwargs["bearer_identity_status"] == "lookup_timed_out"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("authorization", "identity_provider", "expected_reason"),
    [
        (None, "configured", "no_bearer"),
        ("Bearer stale-bearer", "configured", "invalid_bearer"),
        ("Bearer bearer-of-another-organization", "configured", "organization_mismatch"),
        ("Bearer admin-bearer", "unconfigured", "identity_provider_unconfigured"),
        ("Bearer broken-bearer", "configured", "lookup_failed"),
    ],
    ids=["no-bearer", "stale-bearer", "foreign-organization", "no-identity-provider", "lookup-failed"],
)
async def test_raw_request_records_why_a_bearer_user_is_absent(
    monkeypatch: pytest.MonkeyPatch,
    raw_request_log: MagicMock,
    authorization: str | None,
    identity_provider: str,
    expected_reason: str,
) -> None:
    headers, _, _ = await _principal_credentials(monkeypatch, "api", authorization)
    if identity_provider == "unconfigured":
        monkeypatch.setattr(org_auth_service.app, "AGENT_FUNCTION", AgentFunction())

    with TestClient(_principal_app()) as client:
        response = client.post("/org", headers=headers)

    assert response.status_code == 200
    assert response.json()["user_id"] is None
    assert response.json()["org_role"] is None
    assert raw_request_log.info.call_args.kwargs["bearer_identity_status"] == expected_reason


@pytest.mark.asyncio
async def test_unexpected_identity_lookup_failure_is_logged_without_rejecting_request(
    monkeypatch: pytest.MonkeyPatch,
    raw_request_log: MagicMock,
) -> None:
    lookup_log = MagicMock()
    monkeypatch.setattr(request_principal, "LOG", lookup_log, raising=False)
    headers, organization_id, _ = await _principal_credentials(monkeypatch, "api", "Bearer broken-bearer")

    with TestClient(_principal_app()) as client:
        response = client.post("/org", headers=headers)

    assert response.status_code == 200
    assert response.json() == _principal_payload(organization_id, {"auth_kind": "api_key", **_NO_USER})
    assert raw_request_log.info.call_args.kwargs["bearer_identity_status"] == "lookup_failed"
    lookup_log.warning.assert_called_once()
    assert lookup_log.warning.call_args.kwargs["exc_info"] is True


@pytest.mark.asyncio
async def test_websocket_handshake_auth_resolves_the_principal(monkeypatch: pytest.MonkeyPatch) -> None:
    headers, organization_id, _ = await _principal_credentials(monkeypatch, "api", None)

    with (
        TestClient(_principal_app()) as client,
        client.websocket_connect(
            "/stream",
            subprotocols=["skyvern.v1", f"apikey.{headers['x-api-key']}", "bearer.member-bearer"],
        ) as websocket,
    ):
        principal = websocket.receive_json()

    assert principal == _principal_payload(organization_id, {"auth_kind": "api_key_and_bearer", **_MEMBER})


@pytest.mark.asyncio
async def test_principal_does_not_leak_into_a_later_unauthenticated_request(
    monkeypatch: pytest.MonkeyPatch,
    raw_request_log: MagicMock,
) -> None:
    headers, _, _ = await _principal_credentials(monkeypatch, "api", "Bearer admin-bearer")

    with TestClient(_principal_app()) as client:
        client.post("/org", headers=headers)
        response = client.post("/anonymous")

    assert response.json() is None
    assert not set(_PRINCIPAL_FIELDS) & set(raw_request_log.info.call_args.kwargs)


@pytest.mark.parametrize(
    ("secret_key", "api_key_secret", "refused_setting"),
    [
        ("q3Zt9vJxR2mN8kL0pWfYcH7sA1dE5gU6iO4bT2nVwXy", None, None),
        ("-----BEGIN PUBLIC KEY-----\nMIIB\n-----END PUBLIC KEY-----", None, "SECRET_KEY"),
        ('{"kty":"oct","k":"abc"}', None, "SECRET_KEY"),
        ("secret_placeholder", None, "SECRET_KEY"),
        ("PLACEHOLDER", None, None),
        ("secret_placeholder\n", None, "SECRET_KEY"),
        ("PLACEHOLDER", API_KEY_SECRET, None),
        ("PLACEHOLDER", API_KEY_SECRET[:63], "API_KEY_SIGNING_SECRET"),
        ("PLACEHOLDER", f"-----BEGIN PUBLIC KEY-----\n{API_KEY_SECRET}\n-----END PUBLIC KEY-----", "API_KEY_SIGNING_"),
        (API_KEY_SECRET, API_KEY_SECRET, "API_KEY_SIGNING_SECRET must differ from SECRET_KEY"),
    ],
)
def test_signing_key_shape_is_checked_at_startup(
    monkeypatch: pytest.MonkeyPatch, secret_key: str, api_key_secret: str | None, refused_setting: str | None
) -> None:
    monkeypatch.setattr(settings, "SECRET_KEY", secret_key)
    monkeypatch.setattr(settings, "API_KEY_SIGNING_SECRET", SecretStr(api_key_secret) if api_key_secret else None)
    if refused_setting is None:
        assert_signing_key_usable()
    else:
        with pytest.raises(RuntimeError, match=f"^{refused_setting}") as exc_info:
            assert_signing_key_usable()
        assert api_key_secret is None or api_key_secret not in str(exc_info.value)

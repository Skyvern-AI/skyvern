"""Tests for DELETE /browser_profiles/{profile_id} (soft-delete and permanent delete)."""

from __future__ import annotations

import shutil
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncEngine

from skyvern.exceptions import BrowserProfileNotFound, SkyvernHTTPException
from skyvern.forge import app as forge_app
from skyvern.forge.sdk.artifact.storage.local import LocalStorage
from skyvern.forge.sdk.db.agent_db import AgentDB
from skyvern.forge.sdk.db.models import BrowserProfileModel, CredentialModel
from skyvern.forge.sdk.services import org_auth_service
from tests.unit.shared_route_app import shared_route_app


def _build_client(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, SimpleNamespace]:
    async def _fake_org() -> SimpleNamespace:
        return SimpleNamespace(organization_id="org_oss")

    # delete_browser_profile atomically soft-deletes + detaches credentials, returning the cleared ids.
    mocks = SimpleNamespace(
        get_db_profile=AsyncMock(return_value=SimpleNamespace(browser_profile_id="bp_123")),
        delete_db_profile=AsyncMock(return_value=["cred_1"]),
        hard_delete_db_profile=AsyncMock(return_value=["cred_1"]),
        delete_profile_blob=AsyncMock(),
    )
    monkeypatch.setattr(forge_app.DATABASE.browser_sessions, "get_browser_profile", mocks.get_db_profile)
    monkeypatch.setattr(forge_app.DATABASE.browser_sessions, "delete_browser_profile", mocks.delete_db_profile)
    monkeypatch.setattr(
        forge_app.DATABASE.browser_sessions, "hard_delete_browser_profile", mocks.hard_delete_db_profile
    )
    monkeypatch.setattr(forge_app.STORAGE, "delete_browser_profile", mocks.delete_profile_blob)

    fastapi_app = shared_route_app(monkeypatch)
    fastapi_app.dependency_overrides[org_auth_service.get_current_org] = _fake_org

    @fastapi_app.exception_handler(SkyvernHTTPException)
    async def _handle(request: Request, exc: SkyvernHTTPException) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    return TestClient(fastapi_app), mocks


def test_delete_reaps_profile_blob(monkeypatch: pytest.MonkeyPatch) -> None:
    client, mocks = _build_client(monkeypatch)

    response = client.delete("/v1/browser_profiles/bp_123/")

    assert response.status_code == 204
    mocks.delete_db_profile.assert_awaited_once_with(profile_id="bp_123", organization_id="org_oss")
    mocks.delete_profile_blob.assert_awaited_once_with(organization_id="org_oss", profile_id="bp_123")
    mocks.hard_delete_db_profile.assert_not_awaited()


def test_delete_succeeds_when_blob_already_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    client, mocks = _build_client(monkeypatch)
    mocks.delete_profile_blob.side_effect = RuntimeError("object not found / s3 error")

    response = client.delete("/v1/browser_profiles/bp_123/")

    assert response.status_code == 204
    mocks.delete_profile_blob.assert_awaited_once()


def test_delete_missing_profile_does_not_reap_blob(monkeypatch: pytest.MonkeyPatch) -> None:
    client, mocks = _build_client(monkeypatch)
    mocks.delete_db_profile.side_effect = BrowserProfileNotFound(profile_id="bp_missing")

    response = client.delete("/v1/browser_profiles/bp_missing/")

    assert response.status_code == 404
    mocks.delete_profile_blob.assert_not_awaited()


def test_permanent_delete_hard_deletes_storage_then_row(monkeypatch: pytest.MonkeyPatch) -> None:
    client, mocks = _build_client(monkeypatch)

    response = client.delete("/v1/browser_profiles/bp_123?permanent=true")

    assert response.status_code == 204
    mocks.get_db_profile.assert_awaited_once_with(
        profile_id="bp_123",
        organization_id="org_oss",
        include_deleted=True,
    )
    mocks.delete_profile_blob.assert_awaited_once_with(
        organization_id="org_oss",
        profile_id="bp_123",
        hard_delete=True,
    )
    mocks.hard_delete_db_profile.assert_awaited_once_with(profile_id="bp_123", organization_id="org_oss")
    mocks.delete_db_profile.assert_not_awaited()


def test_permanent_delete_missing_profile_returns_404_without_touching_storage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, mocks = _build_client(monkeypatch)
    mocks.get_db_profile.return_value = None

    response = client.delete("/v1/browser_profiles/bp_missing?permanent=true")

    assert response.status_code == 404
    mocks.delete_profile_blob.assert_not_awaited()
    mocks.hard_delete_db_profile.assert_not_awaited()


def test_permanent_delete_fails_and_preserves_row_on_storage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    client, mocks = _build_client(monkeypatch)
    mocks.delete_profile_blob.side_effect = RuntimeError("storage unavailable")

    response = client.delete("/v1/browser_profiles/bp_123?permanent=true")

    assert response.status_code == 500
    mocks.delete_profile_blob.assert_awaited_once_with(
        organization_id="org_oss",
        profile_id="bp_123",
        hard_delete=True,
    )
    mocks.hard_delete_db_profile.assert_not_awaited()


def _build_sqlite_client(
    monkeypatch: pytest.MonkeyPatch,
    db: AgentDB,
    storage: LocalStorage,
    org_id: str = "org_perm_test",
) -> TestClient:
    async def _fake_org() -> SimpleNamespace:
        return SimpleNamespace(organization_id=org_id)

    monkeypatch.setattr(forge_app, "DATABASE", db)
    monkeypatch.setattr(forge_app, "STORAGE", storage)

    fastapi_app = shared_route_app(monkeypatch)
    fastapi_app.dependency_overrides[org_auth_service.get_current_org] = _fake_org

    @fastapi_app.exception_handler(SkyvernHTTPException)
    async def _handle(request: Request, exc: SkyvernHTTPException) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    return TestClient(fastapi_app)


def _seed_local_profile_data(storage: LocalStorage, org_id: str, profile_id: str) -> Path:
    stored_dir, _ = storage._profile_paths(org_id, profile_id)
    stored_dir.mkdir(parents=True, exist_ok=True)
    (stored_dir / "Cookies").write_text("session=secret", encoding="utf-8")
    return stored_dir


@pytest.mark.asyncio
async def test_permanent_delete_live_and_soft_deleted_profiles_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    org_id = "org_perm_test"
    db = AgentDB("sqlite+aiosqlite://", db_engine=sqlite_engine)
    storage = LocalStorage(artifact_path=str(tmp_path / "artifacts"))

    async with db.Session() as session:
        session.add_all(
            [
                BrowserProfileModel(browser_profile_id="bp_live", organization_id=org_id, name="Live profile"),
                BrowserProfileModel(
                    browser_profile_id="bp_soft",
                    organization_id=org_id,
                    name="Soft-deleted profile",
                    deleted_at=datetime.now(tz=UTC).replace(tzinfo=None),
                ),
                CredentialModel(
                    credential_id="cred_linked",
                    organization_id=org_id,
                    item_id="it_cred_linked",
                    name="Linked cred",
                    credential_type="password",
                    browser_profile_id="bp_live",
                ),
            ]
        )
        await session.commit()

    live_dir = _seed_local_profile_data(storage, org_id, "bp_live")
    soft_dir = _seed_local_profile_data(storage, org_id, "bp_soft")
    client = _build_sqlite_client(monkeypatch, db, storage, org_id=org_id)

    # 1. Permanent delete of a live profile removes row, stored data, and detaches linked credentials.
    resp_live = client.delete("/v1/browser_profiles/bp_live?permanent=true")
    assert resp_live.status_code == 204
    assert not live_dir.exists()
    assert await db.browser_sessions.get_browser_profile("bp_live", org_id, include_deleted=True) is None
    assert (await db.credentials.get_credential("cred_linked", org_id)).browser_profile_id is None
    assert client.get("/v1/browser_profiles/bp_live").status_code == 404

    # 2. Second permanent delete of the same id returns 404.
    assert client.delete("/v1/browser_profiles/bp_live?permanent=true").status_code == 404

    # 3. Permanent delete of an already soft-deleted profile succeeds and purges row + stored data.
    resp_soft = client.delete("/v1/browser_profiles/bp_soft?permanent=true")
    assert resp_soft.status_code == 204
    assert not soft_dir.exists()
    assert await db.browser_sessions.get_browser_profile("bp_soft", org_id, include_deleted=True) is None


@pytest.mark.asyncio
async def test_permanent_delete_storage_failure_is_retryable_end_to_end(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine: AsyncEngine,
    tmp_path: Path,
) -> None:
    org_id = "org_perm_retry"
    db = AgentDB("sqlite+aiosqlite://", db_engine=sqlite_engine)
    storage = LocalStorage(artifact_path=str(tmp_path / "artifacts"))

    async with db.Session() as session:
        session.add(BrowserProfileModel(browser_profile_id="bp_retry", organization_id=org_id, name="Retry profile"))
        await session.commit()

    profile_dir = _seed_local_profile_data(storage, org_id, "bp_retry")
    client = _build_sqlite_client(monkeypatch, db, storage, org_id=org_id)

    real_rmtree = shutil.rmtree
    should_fail = True

    def flaky_rmtree(path: object, *args: object, **kwargs: object) -> None:
        if should_fail:
            raise PermissionError("simulated storage failure")
        real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", flaky_rmtree)

    # First attempt fails: row and stored data remain intact.
    resp_fail = client.delete("/v1/browser_profiles/bp_retry?permanent=true")
    assert resp_fail.status_code == 500
    assert profile_dir.exists()
    assert await db.browser_sessions.get_browser_profile("bp_retry", org_id, include_deleted=True) is not None

    # Once storage recovers, retrying permanent delete completes and removes both row and stored data.
    should_fail = False
    resp_ok = client.delete("/v1/browser_profiles/bp_retry?permanent=true")
    assert resp_ok.status_code == 204
    assert not profile_dir.exists()
    assert await db.browser_sessions.get_browser_profile("bp_retry", org_id, include_deleted=True) is None

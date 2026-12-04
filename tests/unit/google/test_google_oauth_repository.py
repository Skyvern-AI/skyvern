import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from skyvern.forge import app
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.sdk.db.base_alchemy_db import BaseAlchemyDB
from skyvern.forge.sdk.db.models import Base, GoogleOAuthCredentialModel  # noqa: F401 - registers model on Base
from skyvern.forge.sdk.db.repositories.google_oauth import (
    DISPATCH_FAILED,
    STATE_ACTIVE,
    STATE_ERROR,
    STATE_PENDING_CONSENT,
    STATE_REVOKED,
    GoogleCredentialAccess,
    GoogleOAuthRepository,
)
from skyvern.forge.sdk.encrypt import encryptor
from skyvern.forge.sdk.encrypt.base import EncryptMethod
from skyvern.forge.sdk.integrations.google import tokens as google_tokens
from skyvern.forge.sdk.routes import google_drive as google_drive_routes
from skyvern.forge.sdk.routes import google_oauth as google_oauth_routes
from skyvern.forge.sdk.schemas.google_oauth import (
    CreateGoogleOAuthAuthorizeRequest,
    CreateGoogleOAuthCallbackRequest,
    GoogleOAuthCredentialBase,
)
from skyvern.forge.sdk.services import google_oauth_service, org_auth_service
from skyvern.forge.sdk.services.request_principal import AuthKind, RequestPrincipal
from tests.unit.conftest import SqliteEngineFactory


@pytest_asyncio.fixture
async def engine(sqlite_engine_factory: SqliteEngineFactory) -> AsyncEngine:
    return sqlite_engine_factory()


@pytest_asyncio.fixture
async def repo(engine: AsyncEngine) -> GoogleOAuthRepository:
    db = BaseAlchemyDB(engine)
    return GoogleOAuthRepository(db.Session, debug_enabled=False)


async def _seed_credentials_for_list_tests(engine: AsyncEngine) -> None:
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    async with engine.begin() as conn:
        await conn.execute(
            GoogleOAuthCredentialModel.__table__.insert(),
            [
                {
                    "id": "gcred_active",
                    "organization_id": "o_test",
                    "credential_name": "Active",
                    "state": STATE_ACTIVE,
                    "created_at": now,
                    "modified_at": now,
                },
                {
                    "id": "gcred_error",
                    "organization_id": "o_test",
                    "credential_name": "Error",
                    "state": STATE_ERROR,
                    "created_at": now,
                    "modified_at": now,
                },
                {
                    "id": "gcred_pending",
                    "organization_id": "o_test",
                    "credential_name": "Pending",
                    "state": STATE_PENDING_CONSENT,
                    "created_at": now,
                    "modified_at": now,
                },
                {
                    "id": "gcred_revoked",
                    "organization_id": "o_test",
                    "credential_name": "Revoked",
                    "state": STATE_REVOKED,
                    "created_at": now,
                    "modified_at": now,
                },
                {
                    "id": "gcred_other_org",
                    "organization_id": "o_other",
                    "credential_name": "Other",
                    "state": STATE_ACTIVE,
                    "created_at": now,
                    "modified_at": now,
                },
            ],
        )


@pytest.mark.asyncio
async def test_list_visible_for_org_returns_active_and_error_only(
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
) -> None:
    await _seed_credentials_for_list_tests(engine)

    credentials = await repo.list_visible_for_org("o_test")

    assert {(credential.id, credential.state) for credential in credentials} == {
        ("gcred_active", STATE_ACTIVE),
        ("gcred_error", STATE_ERROR),
    }


@pytest.mark.asyncio
async def test_list_active_for_org_excludes_error(
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
) -> None:
    await _seed_credentials_for_list_tests(engine)

    credentials = await repo.list_active_for_org("o_test")

    assert [(credential.id, credential.state) for credential in credentials] == [("gcred_active", STATE_ACTIVE)]


@pytest.mark.asyncio
async def test_insert_pending_credential_returns_schema_without_greenlet_error(
    repo: GoogleOAuthRepository,
) -> None:
    expires_at = datetime.datetime.utcnow() + datetime.timedelta(minutes=10)
    result = await repo.insert_pending_credential(
        credential_id="gcred_abc",
        organization_id="o_test",
        credential_name="Default",
        scopes_requested=["https://www.googleapis.com/auth/spreadsheets"],
        consent_nonce="nonce-xyz",
        consent_redirect_uri="http://localhost:8080/integrations/google/callback",
        consent_expires_at=expires_at,
        consent_code_verifier="ver-abc",
    )

    assert isinstance(result, GoogleOAuthCredentialBase)
    assert result.id == "gcred_abc"
    assert result.organization_id == "o_test"
    assert result.credential_name == "Default"
    assert result.provider == "google"
    assert result.state == STATE_PENDING_CONSENT
    assert result.scopes_requested == ["https://www.googleapis.com/auth/spreadsheets"]
    assert result.scopes_granted == []
    assert result.created_at is not None
    assert result.modified_at is not None


@pytest.mark.asyncio
async def test_promote_pending_to_active_returns_schema_without_greenlet_error(
    repo: GoogleOAuthRepository,
) -> None:
    expires_at = datetime.datetime.utcnow() + datetime.timedelta(minutes=10)
    await repo.insert_pending_credential(
        credential_id="gcred_promote",
        organization_id="o_test",
        credential_name="Default",
        scopes_requested=["https://www.googleapis.com/auth/spreadsheets"],
        consent_nonce="nonce-promote",
        consent_redirect_uri="http://localhost:8080/integrations/google/callback",
        consent_expires_at=expires_at,
        consent_code_verifier="ver-promote",
    )

    result = await repo.promote_pending_to_active(
        organization_id="o_test",
        nonce="nonce-promote",
        encrypted_refresh_token="cipher-value",
        encrypted_method=EncryptMethod.AES,
        scopes_granted=["https://www.googleapis.com/auth/spreadsheets"],
        now=datetime.datetime.utcnow(),
    )

    assert isinstance(result, GoogleOAuthCredentialBase)
    assert result.id == "gcred_promote"
    assert result.state == "active"
    assert result.scopes_granted == ["https://www.googleapis.com/auth/spreadsheets"]


@pytest.mark.asyncio
async def test_rename_active_returns_schema_without_greenlet_error(
    repo: GoogleOAuthRepository,
) -> None:
    expires_at = datetime.datetime.utcnow() + datetime.timedelta(minutes=10)
    await repo.insert_pending_credential(
        credential_id="gcred_rename",
        organization_id="o_test",
        credential_name="Old Name",
        scopes_requested=["https://www.googleapis.com/auth/spreadsheets"],
        consent_nonce="nonce-rename",
        consent_redirect_uri="http://localhost:8080/integrations/google/callback",
        consent_expires_at=expires_at,
        consent_code_verifier="ver-rename",
    )
    await repo.promote_pending_to_active(
        organization_id="o_test",
        nonce="nonce-rename",
        encrypted_refresh_token="cipher-value",
        encrypted_method=EncryptMethod.AES,
        scopes_granted=["https://www.googleapis.com/auth/spreadsheets"],
        now=datetime.datetime.utcnow(),
    )

    renamed = await repo.rename_active(
        organization_id="o_test",
        credential_id="gcred_rename",
        credential_name="New Name",
        now=datetime.datetime.utcnow(),
    )

    assert renamed is not None
    assert isinstance(renamed, GoogleOAuthCredentialBase)
    assert renamed.credential_name == "New Name"
    assert renamed.state == "active"

    await repo.mark_needs_reconnect(
        organization_id="o_test",
        credential_id="gcred_rename",
        now=datetime.datetime.utcnow(),
    )
    renamed_while_expired = await repo.rename_active(
        organization_id="o_test",
        credential_id="gcred_rename",
        credential_name="Reconnect Me",
        now=datetime.datetime.utcnow(),
    )

    assert renamed_while_expired is not None
    assert renamed_while_expired.credential_name == "Reconnect Me"
    assert renamed_while_expired.state == STATE_ERROR


@pytest.mark.asyncio
async def test_consent_app_origin_round_trips_through_load_pending_by_nonce(
    repo: GoogleOAuthRepository,
) -> None:
    """consent_app_origin written by insert_pending_credential is returned by load_pending_by_nonce."""
    expires_at = datetime.datetime.utcnow() + datetime.timedelta(minutes=10)
    await repo.insert_pending_credential(
        credential_id="gcred_app_origin",
        organization_id="o_test",
        credential_name="Default",
        scopes_requested=["https://www.googleapis.com/auth/spreadsheets"],
        consent_nonce="nonce-app-origin",
        consent_redirect_uri="https://app-staging.skyvern.com/integrations/google/callback",
        consent_expires_at=expires_at,
        consent_code_verifier="ver-app-origin",
        consent_app_origin="https://skyvern-cloud-git-branch-skyvern.vercel.app",
    )

    from skyvern.forge.sdk.db.repositories.google_oauth import PendingConsentContext

    ctx = await repo.load_pending_by_nonce(organization_id="o_test", nonce="nonce-app-origin")
    assert ctx is not None
    assert isinstance(ctx, PendingConsentContext)
    assert ctx.consent_app_origin == "https://skyvern-cloud-git-branch-skyvern.vercel.app"


@pytest.mark.asyncio
async def test_consent_app_origin_defaults_to_none_for_backward_compat(
    repo: GoogleOAuthRepository,
) -> None:
    """Omitting consent_app_origin (pre-existing callers) stores and returns None."""
    expires_at = datetime.datetime.utcnow() + datetime.timedelta(minutes=10)
    await repo.insert_pending_credential(
        credential_id="gcred_no_origin",
        organization_id="o_test",
        credential_name="Default",
        scopes_requested=["https://www.googleapis.com/auth/spreadsheets"],
        consent_nonce="nonce-no-origin",
        consent_redirect_uri="https://app-staging.skyvern.com/integrations/google/callback",
        consent_expires_at=expires_at,
        consent_code_verifier="ver-no-origin",
        # consent_app_origin intentionally omitted
    )

    ctx = await repo.load_pending_by_nonce(organization_id="o_test", nonce="nonce-no-origin")
    assert ctx is not None
    assert ctx.consent_app_origin is None


@pytest.mark.asyncio
async def test_pending_client_id_round_trips_through_load_pending_by_nonce(
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
) -> None:
    expires_at = datetime.datetime.utcnow() + datetime.timedelta(minutes=10)
    await repo.insert_pending_credential(
        credential_id="gcred_client_id",
        organization_id="o_test",
        credential_name="Default",
        scopes_requested=["https://www.googleapis.com/auth/spreadsheets"],
        consent_nonce="nonce-client-id",
        consent_redirect_uri="https://app-staging.skyvern.com/integrations/google/callback",
        consent_expires_at=expires_at,
        consent_code_verifier="ver-client-id",
        client_id="client-old",
    )
    await repo.insert_pending_credential(
        credential_id="gcred_legacy_client_id",
        organization_id="o_test",
        credential_name="Default",
        scopes_requested=["https://www.googleapis.com/auth/spreadsheets"],
        consent_nonce="nonce-legacy-client-id",
        consent_redirect_uri="https://app-staging.skyvern.com/integrations/google/callback",
        consent_expires_at=expires_at,
        consent_code_verifier="ver-legacy-client-id",
    )

    async with engine.connect() as conn:
        stored_client_id = (
            await conn.execute(
                select(GoogleOAuthCredentialModel.client_id).where(
                    GoogleOAuthCredentialModel.id == "gcred_client_id",
                )
            )
        ).scalar_one()

    bound_ctx = await repo.load_pending_by_nonce(organization_id="o_test", nonce="nonce-client-id")
    legacy_ctx = await repo.load_pending_by_nonce(organization_id="o_test", nonce="nonce-legacy-client-id")

    assert stored_client_id == "client-old"
    assert bound_ctx is not None
    assert bound_ctx.client_id == "client-old"
    assert legacy_ctx is not None
    assert legacy_ctx.client_id is None


@pytest.mark.asyncio
async def test_load_active_ciphertext_returns_stored_client_id_and_legacy_none(
    repo: GoogleOAuthRepository,
) -> None:
    expires_at = datetime.datetime.utcnow() + datetime.timedelta(minutes=10)
    await repo.insert_pending_credential(
        credential_id="gcred_active_client_id",
        organization_id="o_test",
        credential_name="Default",
        scopes_requested=["https://www.googleapis.com/auth/spreadsheets"],
        consent_nonce="nonce-active-client-id",
        consent_redirect_uri="https://app-staging.skyvern.com/integrations/google/callback",
        consent_expires_at=expires_at,
        consent_code_verifier="ver-active-client-id",
        client_id="client-active",
    )
    await repo.insert_pending_credential(
        credential_id="gcred_active_legacy",
        organization_id="o_test",
        credential_name="Default",
        scopes_requested=["https://www.googleapis.com/auth/spreadsheets"],
        consent_nonce="nonce-active-legacy",
        consent_redirect_uri="https://app-staging.skyvern.com/integrations/google/callback",
        consent_expires_at=expires_at,
        consent_code_verifier="ver-active-legacy",
    )
    for nonce in ("nonce-active-client-id", "nonce-active-legacy"):
        await repo.promote_pending_to_active(
            organization_id="o_test",
            nonce=nonce,
            encrypted_refresh_token=f"cipher-{nonce}",
            encrypted_method=EncryptMethod.AES,
            scopes_granted=["https://www.googleapis.com/auth/spreadsheets"],
            now=datetime.datetime.utcnow(),
        )

    bound_payload = await repo.load_active_ciphertext(
        organization_id="o_test",
        credential_id="gcred_active_client_id",
    )
    legacy_payload = await repo.load_active_ciphertext(
        organization_id="o_test",
        credential_id="gcred_active_legacy",
    )

    assert bound_payload is not None
    assert bound_payload.client_id == "client-active"
    assert legacy_payload is not None
    assert legacy_payload.client_id is None


@pytest.mark.asyncio
async def test_load_pending_by_nonce_filters_expired_rows(
    repo: GoogleOAuthRepository,
) -> None:
    """Expired consent rows must not load — otherwise the callback exchanges Google's
    one-time auth code before the nonce is rejected, forcing the user to restart."""
    expired_at = datetime.datetime.utcnow() - datetime.timedelta(minutes=1)
    await repo.insert_pending_credential(
        credential_id="gcred_expired",
        organization_id="o_test",
        credential_name="Default",
        scopes_requested=["https://www.googleapis.com/auth/spreadsheets"],
        consent_nonce="nonce-expired",
        consent_redirect_uri="https://app/callback",
        consent_expires_at=expired_at,
        consent_code_verifier="ver-expired",
    )

    ctx = await repo.load_pending_by_nonce(organization_id="o_test", nonce="nonce-expired")
    assert ctx is None


async def _seed_active_credential(
    repo: GoogleOAuthRepository,
    credential_id: str,
    nonce: str,
    *,
    client_id: str | None = None,
    scopes: list[str] | None = None,
) -> None:
    expires_at = datetime.datetime.utcnow() + datetime.timedelta(minutes=10)
    await repo.insert_pending_credential(
        credential_id=credential_id,
        organization_id="o_test",
        credential_name="Default",
        scopes_requested=scopes or ["https://www.googleapis.com/auth/spreadsheets"],
        consent_nonce=nonce,
        consent_redirect_uri="https://app/callback",
        consent_expires_at=expires_at,
        consent_code_verifier=f"ver-{credential_id}",
        client_id=client_id,
    )
    await repo.promote_pending_to_active(
        organization_id="o_test",
        nonce=nonce,
        encrypted_refresh_token=f"cipher-{credential_id}",
        encrypted_method=EncryptMethod.AES,
        scopes_granted=scopes or ["https://www.googleapis.com/auth/spreadsheets"],
        now=datetime.datetime.utcnow(),
    )


@pytest.mark.asyncio
async def test_begin_reauthorization_stamps_consent_without_disturbing_live_token(
    repo: GoogleOAuthRepository,
) -> None:
    await _seed_active_credential(repo, "gcred_reauth", "nonce-initial", client_id="client-old")
    reauth_at = datetime.datetime.utcnow()

    result = await repo.begin_reauthorization(
        credential_id="gcred_reauth",
        organization_id="o_test",
        consent_nonce="nonce-reauth",
        consent_redirect_uri="https://app/callback",
        consent_expires_at=reauth_at + datetime.timedelta(minutes=10),
        consent_code_verifier="ver-reauth",
        now=reauth_at,
        consent_app_origin="https://app",
        client_id="client-new",
    )

    assert result is not None
    assert result.id == "gcred_reauth"
    # State is untouched and the live token still resolves, so referencing workflows keep working.
    assert result.state == STATE_ACTIVE
    payload = await repo.load_active_ciphertext(organization_id="o_test", credential_id="gcred_reauth")
    assert payload is not None
    assert payload.encrypted_refresh_token == "cipher-gcred_reauth"
    # The new consent challenge is now loadable by its nonce for the callback.
    ctx = await repo.load_pending_by_nonce(organization_id="o_test", nonce="nonce-reauth")
    assert ctx is not None
    assert ctx.credential_id == "gcred_reauth"
    assert ctx.consent_code_verifier == "ver-reauth"
    assert ctx.client_id == "client-new"


@pytest.mark.asyncio
async def test_begin_reauthorization_persists_granted_scopes_for_legacy_credential(
    repo: GoogleOAuthRepository,
) -> None:
    gmail_scopes = ["https://www.googleapis.com/auth/gmail.readonly"]
    expires_at = datetime.datetime.utcnow() + datetime.timedelta(minutes=10)
    await repo.insert_pending_credential(
        credential_id="gcred_legacy_scopes",
        organization_id="o_test",
        credential_name="Default",
        scopes_requested=[],
        consent_nonce="nonce-initial",
        consent_redirect_uri="https://app/callback",
        consent_expires_at=expires_at,
        consent_code_verifier="ver-initial",
    )
    await repo.promote_pending_to_active(
        organization_id="o_test",
        nonce="nonce-initial",
        encrypted_refresh_token="cipher-legacy",
        encrypted_method=EncryptMethod.AES,
        scopes_granted=gmail_scopes,
        now=datetime.datetime.utcnow(),
    )

    result = await repo.begin_reauthorization(
        credential_id="gcred_legacy_scopes",
        organization_id="o_test",
        consent_nonce="nonce-reauth",
        consent_redirect_uri="https://app/callback",
        consent_expires_at=expires_at,
        consent_code_verifier="ver-reauth",
        now=datetime.datetime.utcnow(),
        requested_scopes=None,
        fallback_scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )

    assert result is not None
    assert result.scopes_requested == gmail_scopes


@pytest.mark.asyncio
async def test_begin_reauthorization_promotes_in_place_preserving_id(
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
) -> None:
    await _seed_active_credential(repo, "gcred_inplace", "nonce-initial")
    async with engine.begin() as conn:
        await conn.execute(
            GoogleOAuthCredentialModel.__table__.update()
            .where(GoogleOAuthCredentialModel.id == "gcred_inplace")
            .values(email_address="account@example.test", google_subject="subject-1")
        )
    await repo.mark_needs_reconnect(
        organization_id="o_test",
        credential_id="gcred_inplace",
        now=datetime.datetime.utcnow(),
    )
    reauth_at = datetime.datetime.utcnow()
    await repo.begin_reauthorization(
        credential_id="gcred_inplace",
        organization_id="o_test",
        consent_nonce="nonce-reauth",
        consent_redirect_uri="https://app/callback",
        consent_expires_at=reauth_at + datetime.timedelta(minutes=10),
        consent_code_verifier="ver-reauth",
        now=reauth_at,
    )

    promoted = await repo.promote_pending_to_active(
        organization_id="o_test",
        nonce="nonce-reauth",
        encrypted_refresh_token="cipher-rotated",
        encrypted_method=EncryptMethod.AES,
        scopes_granted=["https://www.googleapis.com/auth/spreadsheets"],
        now=datetime.datetime.utcnow(),
    )

    assert promoted.id == "gcred_inplace"
    assert promoted.state == STATE_ACTIVE
    payload = await repo.load_active_ciphertext(organization_id="o_test", credential_id="gcred_inplace")
    assert payload is not None
    assert payload.encrypted_refresh_token == "cipher-rotated"
    stored = await repo.get_credential("o_test", "gcred_inplace")
    assert stored is not None
    assert (stored.email_address, stored.google_subject) == ("account@example.test", "subject-1")


@pytest.mark.asyncio
async def test_begin_reauthorization_returns_none_for_non_reauthorizable_rows(
    repo: GoogleOAuthRepository,
) -> None:
    await _seed_active_credential(repo, "gcred_ok", "nonce-ok")
    await repo.mark_revoked_and_scrub(
        organization_id="o_test",
        credential_id="gcred_ok",
        now=datetime.datetime.utcnow(),
    )
    now = datetime.datetime.utcnow()
    common = dict(
        organization_id="o_test",
        consent_nonce="nonce-x",
        consent_redirect_uri="https://app/callback",
        consent_expires_at=now + datetime.timedelta(minutes=10),
        consent_code_verifier="ver-x",
        now=now,
    )

    revoked = await repo.begin_reauthorization(credential_id="gcred_ok", **common)
    missing = await repo.begin_reauthorization(credential_id="gcred_missing", **common)

    assert revoked is None
    assert missing is None


@pytest.mark.asyncio
async def test_mark_needs_reconnect_flips_active_only(
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
) -> None:
    await _seed_active_credential(repo, "gcred_active", "nonce-active")
    await _seed_active_credential(repo, "gcred_revoked", "nonce-revoked")
    await repo.mark_revoked_and_scrub(
        organization_id="o_test",
        credential_id="gcred_revoked",
        now=datetime.datetime.utcnow(),
    )

    flipped = await repo.mark_needs_reconnect(
        organization_id="o_test",
        credential_id="gcred_active",
        now=datetime.datetime.utcnow(),
    )
    # Second call is a no-op: the row is already error, not active.
    flipped_again = await repo.mark_needs_reconnect(
        organization_id="o_test",
        credential_id="gcred_active",
        now=datetime.datetime.utcnow(),
    )
    revoked_noop = await repo.mark_needs_reconnect(
        organization_id="o_test",
        credential_id="gcred_revoked",
        now=datetime.datetime.utcnow(),
    )

    assert flipped == "gcred_active"
    assert flipped_again is None
    assert revoked_noop is None
    async with engine.connect() as conn:
        states = dict(
            (
                await conn.execute(
                    select(GoogleOAuthCredentialModel.id, GoogleOAuthCredentialModel.state).where(
                        GoogleOAuthCredentialModel.id.in_(["gcred_active", "gcred_revoked"])
                    )
                )
            ).all()
        )
    assert states == {"gcred_active": STATE_ERROR, "gcred_revoked": STATE_REVOKED}


@pytest.mark.asyncio
async def test_stale_refresh_cannot_expire_reauthorized_credential(
    repo: GoogleOAuthRepository,
) -> None:
    await _seed_active_credential(repo, "gcred_race", "nonce-initial")
    stale_payload = await repo.load_active_ciphertext(
        organization_id="o_test",
        credential_id="gcred_race",
    )
    assert stale_payload is not None

    reauth_at = stale_payload.credential_version + datetime.timedelta(seconds=1)
    await repo.begin_reauthorization(
        credential_id="gcred_race",
        organization_id="o_test",
        consent_nonce="nonce-reauth",
        consent_redirect_uri="https://app/callback",
        consent_expires_at=reauth_at + datetime.timedelta(minutes=10),
        consent_code_verifier="ver-reauth",
        now=reauth_at,
    )
    await repo.promote_pending_to_active(
        organization_id="o_test",
        nonce="nonce-reauth",
        encrypted_refresh_token="cipher-new",
        encrypted_method=EncryptMethod.AES,
        scopes_granted=["https://www.googleapis.com/auth/spreadsheets"],
        now=reauth_at + datetime.timedelta(seconds=1),
    )

    flipped = await repo.mark_needs_reconnect(
        organization_id="o_test",
        credential_id="gcred_race",
        now=reauth_at + datetime.timedelta(seconds=2),
        expected_version=stale_payload.credential_version,
    )

    assert flipped is None
    visible = await repo.list_visible_for_org("o_test")
    assert visible[0].state == STATE_ACTIVE


@pytest.mark.asyncio
async def test_mark_active_mismatched_client_as_error_flips_only_mismatched_bound_active_rows(
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
) -> None:
    expires_at = datetime.datetime.utcnow() + datetime.timedelta(minutes=10)
    rows = [
        ("gcred_flip", "nonce-flip", "old"),
        ("gcred_match", "nonce-match", "new"),
        ("gcred_legacy", "nonce-legacy", None),
        ("gcred_pending", "nonce-pending", "old"),
        ("gcred_revoked", "nonce-revoked", "old"),
    ]
    for credential_id, nonce, client_id in rows:
        await repo.insert_pending_credential(
            credential_id=credential_id,
            organization_id="o_test",
            credential_name="Default",
            scopes_requested=["https://www.googleapis.com/auth/spreadsheets"],
            consent_nonce=nonce,
            consent_redirect_uri="https://app/callback",
            consent_expires_at=expires_at,
            consent_code_verifier=f"ver-{credential_id}",
            client_id=client_id,
        )
    for nonce in ("nonce-flip", "nonce-match", "nonce-legacy", "nonce-revoked"):
        await repo.promote_pending_to_active(
            organization_id="o_test",
            nonce=nonce,
            encrypted_refresh_token="cipher-value",
            encrypted_method=EncryptMethod.AES,
            scopes_granted=["https://www.googleapis.com/auth/spreadsheets"],
            now=datetime.datetime.utcnow(),
        )
    await repo.mark_revoked_and_scrub(
        organization_id="o_test",
        credential_id="gcred_revoked",
        now=datetime.datetime.utcnow(),
    )

    changed = await repo.mark_active_mismatched_client_as_error(
        organization_id="o_test",
        new_client_id="new",
        now=datetime.datetime.utcnow(),
    )

    async with engine.connect() as conn:
        states = dict(
            (
                await conn.execute(
                    select(GoogleOAuthCredentialModel.id, GoogleOAuthCredentialModel.state).where(
                        GoogleOAuthCredentialModel.id.in_(
                            ["gcred_flip", "gcred_match", "gcred_legacy", "gcred_pending", "gcred_revoked"]
                        )
                    )
                )
            ).all()
        )

    assert changed == ["gcred_flip"]
    assert states == {
        "gcred_flip": STATE_ERROR,
        "gcred_match": STATE_ACTIVE,
        "gcred_legacy": STATE_ACTIVE,
        "gcred_pending": STATE_PENDING_CONSENT,
        "gcred_revoked": STATE_REVOKED,
    }


@pytest.mark.asyncio
async def test_mark_active_mismatched_client_as_error_with_no_new_client_flips_all_bound_active_rows(
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
) -> None:
    expires_at = datetime.datetime.utcnow() + datetime.timedelta(minutes=10)
    rows = [
        ("gcred_bound_1", "nonce-bound-1", "old-1"),
        ("gcred_bound_2", "nonce-bound-2", "old-2"),
        ("gcred_unbound", "nonce-unbound", None),
    ]
    for credential_id, nonce, client_id in rows:
        await repo.insert_pending_credential(
            credential_id=credential_id,
            organization_id="o_test",
            credential_name="Default",
            scopes_requested=["https://www.googleapis.com/auth/spreadsheets"],
            consent_nonce=nonce,
            consent_redirect_uri="https://app/callback",
            consent_expires_at=expires_at,
            consent_code_verifier=f"ver-{credential_id}",
            client_id=client_id,
        )
        await repo.promote_pending_to_active(
            organization_id="o_test",
            nonce=nonce,
            encrypted_refresh_token="cipher-value",
            encrypted_method=EncryptMethod.AES,
            scopes_granted=["https://www.googleapis.com/auth/spreadsheets"],
            now=datetime.datetime.utcnow(),
        )

    changed = await repo.mark_active_mismatched_client_as_error(
        organization_id="o_test",
        new_client_id=None,
        now=datetime.datetime.utcnow(),
    )

    async with engine.connect() as conn:
        states = dict(
            (
                await conn.execute(
                    select(GoogleOAuthCredentialModel.id, GoogleOAuthCredentialModel.state).where(
                        GoogleOAuthCredentialModel.id.in_(["gcred_bound_1", "gcred_bound_2", "gcred_unbound"])
                    )
                )
            ).all()
        )

    assert sorted(changed) == ["gcred_bound_1", "gcred_bound_2"]
    assert states == {
        "gcred_bound_1": STATE_ERROR,
        "gcred_bound_2": STATE_ERROR,
        "gcred_unbound": STATE_ACTIVE,
    }


@pytest.mark.asyncio
async def test_update_email_address_only_if_null_does_not_overwrite_existing_address(
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
) -> None:
    modified_at = datetime.datetime(2026, 7, 30, 12, 0, 0)
    async with engine.begin() as conn:
        await conn.execute(
            GoogleOAuthCredentialModel.__table__.insert().values(
                id="gcred_email",
                organization_id="o_test",
                credential_name="Default",
                state=STATE_ACTIVE,
                email_address="fresh@example.test",
                created_at=modified_at,
                modified_at=modified_at,
            )
        )

    updated = await repo.update_email_address(
        organization_id="o_test",
        credential_id="gcred_email",
        email_address="stale@example.test",
        only_if_null=True,
    )

    async with engine.connect() as conn:
        stored = (
            await conn.execute(
                select(
                    GoogleOAuthCredentialModel.email_address,
                    GoogleOAuthCredentialModel.modified_at,
                ).where(GoogleOAuthCredentialModel.id == "gcred_email")
            )
        ).one()

    assert stored.email_address == "fresh@example.test"
    assert stored.modified_at == modified_at
    assert updated is False


@pytest.mark.asyncio
async def test_update_email_address_authoritative_write_preserves_cas_version(
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
) -> None:
    modified_at = datetime.datetime(2026, 7, 30, 12, 0, 0)
    async with engine.begin() as conn:
        await conn.execute(
            GoogleOAuthCredentialModel.__table__.insert().values(
                id="gcred_email",
                organization_id="o_test",
                credential_name="Default",
                state=STATE_ACTIVE,
                email_address="old@example.test",
                created_at=modified_at,
                modified_at=modified_at,
            )
        )

    updated = await repo.update_email_address(
        organization_id="o_test",
        credential_id="gcred_email",
        email_address="fresh@example.test",
        only_if_null=False,
        expected_version=modified_at,
    )

    async with engine.connect() as conn:
        stored = (
            await conn.execute(
                select(
                    GoogleOAuthCredentialModel.email_address,
                    GoogleOAuthCredentialModel.modified_at,
                ).where(GoogleOAuthCredentialModel.id == "gcred_email")
            )
        ).one()

    assert stored.email_address == "fresh@example.test"
    assert stored.modified_at == modified_at
    assert updated is True


@pytest.mark.asyncio
async def test_update_email_address_backfill_stale_version_is_noop(
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
) -> None:
    current_version = datetime.datetime(2026, 7, 30, 12, 5, 0)
    stale_version = datetime.datetime(2026, 7, 30, 12, 0, 0)
    async with engine.begin() as conn:
        await conn.execute(
            GoogleOAuthCredentialModel.__table__.insert().values(
                id="gcred_email",
                organization_id="o_test",
                credential_name="Default",
                state=STATE_ACTIVE,
                email_address=None,
                created_at=stale_version,
                modified_at=current_version,
            )
        )

    updated = await repo.update_email_address(
        organization_id="o_test",
        credential_id="gcred_email",
        email_address="stale@example.test",
        only_if_null=True,
        expected_version=stale_version,
    )

    async with engine.connect() as conn:
        stored = (
            await conn.execute(
                select(
                    GoogleOAuthCredentialModel.email_address,
                    GoogleOAuthCredentialModel.modified_at,
                ).where(GoogleOAuthCredentialModel.id == "gcred_email")
            )
        ).one()

    assert stored.email_address is None
    assert stored.modified_at == current_version
    assert updated is False


@pytest.mark.asyncio
async def test_mark_revoked_and_scrub_clears_email_address(
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
) -> None:
    await _seed_active_credential(repo, "gcred_revoke_email", "nonce-revoke-email")
    await repo.update_email_address(
        organization_id="o_test",
        credential_id="gcred_revoke_email",
        email_address="account@example.test",
        only_if_null=False,
    )

    await repo.mark_revoked_and_scrub(
        organization_id="o_test",
        credential_id="gcred_revoke_email",
        now=datetime.datetime.utcnow(),
    )

    async with engine.connect() as conn:
        stored = (
            await conn.execute(
                select(
                    GoogleOAuthCredentialModel.state,
                    GoogleOAuthCredentialModel.email_address,
                ).where(GoogleOAuthCredentialModel.id == "gcred_revoke_email")
            )
        ).one()

    assert stored.state == STATE_REVOKED
    assert stored.email_address is None


@pytest.mark.asyncio
async def test_update_active_refresh_token_uses_token_identity_guard_across_rename(
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
) -> None:
    credential_version = datetime.datetime(2026, 7, 30, 12, 0, 0)
    rotated_at = datetime.datetime(2026, 7, 30, 12, 5, 0)
    async with engine.begin() as conn:
        await conn.execute(
            GoogleOAuthCredentialModel.__table__.insert().values(
                id="gcred_rotation",
                organization_id="o_test",
                credential_name="Default",
                state=STATE_ACTIVE,
                encrypted_refresh_token="encrypted-old",
                encrypted_method=EncryptMethod.AES.value,
                created_at=credential_version,
                modified_at=credential_version,
            )
        )

    renamed = await repo.rename_active(
        organization_id="o_test",
        credential_id="gcred_rotation",
        credential_name="Renamed",
        now=datetime.datetime(2026, 7, 30, 12, 2, 0),
    )
    updated = await repo.update_active_refresh_token(
        organization_id="o_test",
        credential_id="gcred_rotation",
        encrypted_refresh_token="encrypted-rotated",
        encrypted_method=EncryptMethod.AES,
        now=rotated_at,
        expected_encrypted_refresh_token="encrypted-old",
    )
    stale_update = await repo.update_active_refresh_token(
        organization_id="o_test",
        credential_id="gcred_rotation",
        encrypted_refresh_token="encrypted-stale",
        encrypted_method=EncryptMethod.AES,
        now=datetime.datetime(2026, 7, 30, 12, 10, 0),
        expected_encrypted_refresh_token="encrypted-old",
    )

    async with engine.connect() as conn:
        stored = (
            await conn.execute(
                select(
                    GoogleOAuthCredentialModel.encrypted_refresh_token,
                    GoogleOAuthCredentialModel.modified_at,
                ).where(GoogleOAuthCredentialModel.id == "gcred_rotation")
            )
        ).one()

    assert renamed is not None
    assert renamed.credential_name == "Renamed"
    assert updated is True
    assert stale_update is False
    assert stored.encrypted_refresh_token == "encrypted-rotated"
    assert stored.modified_at == rotated_at


@pytest.mark.asyncio
@pytest.mark.usefixtures("registered_encryption")
@pytest.mark.parametrize(
    ("rewritten_refresh_token", "rotation_persisted"),
    [
        pytest.param("rt-original", True, id="re-encrypted-same-token"),
        pytest.param("rt-concurrent", False, id="rotated-by-another-refresh"),
    ],
)
async def test_refresh_rotation_survives_reencryption_between_read_and_write(
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    rewritten_refresh_token: str,
    rotation_persisted: bool,
) -> None:
    credential_version = datetime.datetime(2026, 7, 30, 12, 0, 0)
    async with engine.begin() as conn:
        await conn.execute(
            GoogleOAuthCredentialModel.__table__.insert().values(
                id="gcred_rotation",
                organization_id="o_test",
                credential_name="Default",
                state=STATE_ACTIVE,
                # "rt-original" as the retired CBC writer stored it for the registered_encryption deployment.
                encrypted_refresh_token="yS/54s7S50IRsXn0xjoW2g==",
                encrypted_method=EncryptMethod.AES.value,
                created_at=credential_version,
                modified_at=credential_version,
            )
        )
    monkeypatch.setattr(app, "DATABASE", SimpleNamespace(google_oauth=repo))
    secrets = await google_oauth_service.load_credential_secrets("o_test", "gcred_rotation")

    # The GCM backfill (or a concurrent refresh) rewrites the row after the refresh read it.
    async with engine.begin() as conn:
        await conn.execute(
            update(GoogleOAuthCredentialModel)
            .where(GoogleOAuthCredentialModel.id == "gcred_rotation")
            .values(
                encrypted_refresh_token=await encryptor.encrypt(rewritten_refresh_token, EncryptMethod.AES_GCM),
                encrypted_method=EncryptMethod.AES_GCM.value,
            )
        )
    monkeypatch.setattr(
        google_oauth_service,
        "credentials_from_secrets",
        AsyncMock(return_value=SimpleNamespace(token="at-refreshed", refresh_token="rt-rotated")),
    )

    if rotation_persisted:
        await google_oauth_service.refresh_and_rotate(
            organization_id="o_test", credential_id="gcred_rotation", credential_secrets=secrets
        )
    else:
        with pytest.raises(google_oauth_service.RotatedRefreshTokenPersistenceError):
            await google_oauth_service.refresh_and_rotate(
                organization_id="o_test", credential_id="gcred_rotation", credential_secrets=secrets
            )

    stored = await google_oauth_service.load_credential_secrets("o_test", "gcred_rotation")
    assert stored.refresh_token == ("rt-rotated" if rotation_persisted else rewritten_refresh_token)


@pytest.mark.asyncio
async def test_post_rotation_version_allows_email_backfill(
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
) -> None:
    credential_version = datetime.datetime(2026, 7, 30, 12, 0, 0)
    rotated_at = datetime.datetime(2026, 7, 30, 12, 5, 0)
    async with engine.begin() as conn:
        await conn.execute(
            GoogleOAuthCredentialModel.__table__.insert().values(
                id="gcred_rotation_email",
                organization_id="o_test",
                credential_name="Default",
                state=STATE_ACTIVE,
                encrypted_refresh_token="encrypted-old",
                encrypted_method=EncryptMethod.AES.value,
                created_at=credential_version,
                modified_at=credential_version,
            )
        )

    rotated = await repo.update_active_refresh_token(
        organization_id="o_test",
        credential_id="gcred_rotation_email",
        encrypted_refresh_token="encrypted-rotated",
        encrypted_method=EncryptMethod.AES,
        now=rotated_at,
        expected_encrypted_refresh_token="encrypted-old",
    )
    email_updated = await repo.update_email_address(
        organization_id="o_test",
        credential_id="gcred_rotation_email",
        email_address="account@example.test",
        only_if_null=True,
        expected_version=rotated_at,
    )

    async with engine.connect() as conn:
        stored = (
            await conn.execute(
                select(
                    GoogleOAuthCredentialModel.email_address,
                    GoogleOAuthCredentialModel.modified_at,
                ).where(GoogleOAuthCredentialModel.id == "gcred_rotation_email")
            )
        ).one()

    assert rotated is True
    assert email_updated is True
    assert stored.email_address == "account@example.test"
    assert stored.modified_at == rotated_at


GMAIL_SEND_SCOPE = google_oauth_service.GOOGLE_GMAIL_SEND_SCOPE
GMAIL_READONLY_SCOPE = google_oauth_service.GOOGLE_GMAIL_READONLY_SCOPE
GMAIL_MODIFY_SCOPE = google_oauth_service.GOOGLE_GMAIL_MODIFY_SCOPE
IDENTITY_GRANT = ["openid", "https://www.googleapis.com/auth/userinfo.email"]
SEND_GRANT = [GMAIL_SEND_SCOPE, *IDENTITY_GRANT]
READ_SEND_GRANT = [GMAIL_READONLY_SCOPE, *SEND_GRANT]


async def _seed_gmail_connection(
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
    scopes: list[str],
    *,
    email: str | None = "sender@example.test",
    subject: str | None = None,
) -> None:
    await _seed_active_credential(repo, "goac_gmail", "seed-nonce", scopes=scopes)
    async with engine.begin() as conn:
        await conn.execute(
            GoogleOAuthCredentialModel.__table__.update().values(email_address=email, google_subject=subject)
        )


async def _stored_connection(engine: AsyncEngine, credential_id: str = "goac_gmail") -> GoogleOAuthCredentialModel:
    async with engine.connect() as conn:
        return (
            await conn.execute(select(GoogleOAuthCredentialModel).where(GoogleOAuthCredentialModel.id == credential_id))
        ).one()


@pytest.fixture
def gmail_send_oauth(monkeypatch: pytest.MonkeyPatch, repo: GoogleOAuthRepository) -> SimpleNamespace:
    monkeypatch.setattr(app.AGENT_FUNCTION, "google_gmail_organize_available", AsyncMock(return_value=True))
    organizations = SimpleNamespace(get_valid_org_auth_token=AsyncMock(return_value=None))
    monkeypatch.setattr(app, "DATABASE", SimpleNamespace(google_oauth=repo, organizations=organizations))
    monkeypatch.setattr(app, "CACHE", SimpleNamespace(set=AsyncMock()), raising=False)
    monkeypatch.setattr(app.AGENT_FUNCTION, "google_credential_access", AgentFunction().google_credential_access)
    monkeypatch.setattr(app.AGENT_FUNCTION, "refresh_google_credential", AgentFunction().refresh_google_credential)
    monkeypatch.setattr(google_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "csecret", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_REDIRECT_URIS", ["https://x/cb"], raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=False),
    )
    env = SimpleNamespace(
        claims={"sub": "subject-1", "email": "Sender@Example.Test", "email_verified": True},
        exchange=AsyncMock(),
        refresh=AsyncMock(return_value=google_oauth_service.GoogleRefreshResult("access-token", None)),
        fetch_profile_email=AsyncMock(return_value="profile@example.test"),
    )

    def verify_oauth2_token(id_token: str, request: object, audience: str, **_: object) -> dict[str, object]:
        assert audience == "cid"
        return env.claims

    monkeypatch.setattr(google_oauth_service.google_id_token, "verify_oauth2_token", verify_oauth2_token)
    encryptor = SimpleNamespace(encrypt=AsyncMock(return_value="enc-new"), decrypt=AsyncMock(return_value="old"))
    monkeypatch.setattr(google_oauth_service, "encryptor", encryptor)
    monkeypatch.setattr(google_oauth_service, "invalidate_google_access_token_cache", AsyncMock())
    monkeypatch.setattr(google_oauth_service, "exchange_code_for_tokens", env.exchange)
    monkeypatch.setattr(google_oauth_service, "refresh_and_rotate", env.refresh)
    monkeypatch.setattr(google_oauth_routes, "record_request_audit_event", AsyncMock())
    monkeypatch.setattr(google_oauth_routes.google_gmail_service, "fetch_profile_email", env.fetch_profile_email)
    monkeypatch.setattr(AgentFunction, "on_integration_connected", AsyncMock())
    return env


async def _start_consent(
    *, credential_id: str | None = None, scope_profile: str | None = "gmail_send", set_account: bool = False
) -> tuple[str, list[str]]:
    start = await google_oauth_service.start_authorization(
        organization_id="o_test",
        redirect_uri="https://x/cb",
        credential_id=credential_id,
        scope_profile=scope_profile,
        initiator_id="user_1",
        set_account=set_account,
    )
    return start.state, parse_qs(urlparse(start.authorize_url).query)["scope"][0].split()


async def _finish_consent(
    env: SimpleNamespace, state: str, granted: list[str], *, with_id_token: bool = True
) -> GoogleOAuthCredentialBase:
    env.exchange.return_value = {
        "refresh_token": "refresh-new",
        "access_token": "access-new",
        "scope": " ".join(granted),
        **({"id_token": "id-token"} if with_id_token else {}),
    }
    response = await google_oauth_routes.google_oauth_callback(
        CreateGoogleOAuthCallbackRequest(code="code", state=state),
        current_org=SimpleNamespace(organization_id="o_test"),
        current_user_id="user_1",
    )
    return response.credential


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("principal", "scenario", "expected_status", "expected_code"),
    [
        pytest.param(
            RequestPrincipal("o_test", AuthKind.api_key),
            "ready",
            403,
            "picker_owner_only",
            id="organization-api-key",
        ),
        pytest.param(
            RequestPrincipal("o_test", AuthKind.member_api_key, "user_1"),
            "ready",
            403,
            "picker_owner_only",
            id="member-api-key",
        ),
        pytest.param(
            RequestPrincipal("o_test", AuthKind.bearer, "user_1", impersonator_user_id="user_support"),
            "ready",
            403,
            "picker_owner_only",
            id="impersonated-bearer",
        ),
        pytest.param(RequestPrincipal("o_test", AuthKind.bearer, "user_1"), "ready", 200, None, id="owner-bearer"),
        pytest.param(
            RequestPrincipal("o_test", AuthKind.bearer, "user_1"),
            "error-state",
            409,
            "reconnect_required",
            id="owner-error-state",
        ),
        pytest.param(
            RequestPrincipal("o_test", AuthKind.bearer, "user_1"),
            "revoked-state",
            403,
            "picker_owner_only",
            id="owner-revoked-state",
        ),
        pytest.param(
            RequestPrincipal("o_test", AuthKind.bearer, "user_1"),
            "missing-secrets",
            409,
            "reconnect_required",
            id="owner-missing-secrets",
        ),
        pytest.param(
            RequestPrincipal("o_test", AuthKind.bearer, "user_1"),
            "expired-refresh",
            409,
            "reconnect_required",
            id="owner-expired-refresh",
        ),
        pytest.param(
            RequestPrincipal("o_test", AuthKind.bearer, "user_1"),
            "version-race",
            409,
            "picker_retry_required",
            id="owner-version-race",
        ),
        pytest.param(
            RequestPrincipal("o_test", AuthKind.bearer, "user_1"),
            "owner-change",
            403,
            "picker_owner_only",
            id="owner-changes-during-refresh",
        ),
        pytest.param(
            RequestPrincipal("o_test", AuthKind.bearer, "user_1"),
            "audit-failure",
            503,
            None,
            id="strict-audit-failure",
        ),
    ],
)
async def test_drive_picker_token_route_enforces_security_boundaries(
    gmail_send_oauth: SimpleNamespace,
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    principal: RequestPrincipal,
    scenario: str,
    expected_status: int,
    expected_code: str | None,
) -> None:
    """Non-owners and staff impersonation never receive a cached Drive picker token."""
    scopes = [*google_oauth_service.GOOGLE_DRIVE_SCOPES, google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE]
    await _seed_active_credential(repo, "goac_picker", "nonce-picker", scopes=scopes)
    values: dict[str, object] = {"initiating_user_id": "user_1"}
    if scenario == "error-state":
        values["state"] = STATE_ERROR
    elif scenario == "revoked-state":
        values["state"] = STATE_REVOKED
    elif scenario == "missing-secrets":
        values["encrypted_refresh_token"] = None
    async with engine.begin() as conn:
        await conn.execute(
            update(GoogleOAuthCredentialModel).where(GoogleOAuthCredentialModel.id == "goac_picker").values(**values)
        )
    gmail_send_oauth.requested_scopes = []

    async def refresh(
        *,
        organization_id: str,
        credential_id: str,
        credential_secrets: google_oauth_service.GoogleCredentialSecrets,
        requested_scopes: tuple[str, ...] | None = None,
    ) -> google_oauth_service.GoogleRefreshResult:
        assert (organization_id, credential_id) == ("o_test", "goac_picker")
        gmail_send_oauth.requested_scopes.append(tuple(requested_scopes or ()))
        if scenario == "expired-refresh":
            raise google_oauth_service.ExpiredRefreshTokenError("expired")
        if scenario in {"version-race", "owner-change"}:
            assert credential_secrets.credential_version is not None
            updated_values: dict[str, object]
            if scenario == "version-race":
                updated_values = {"modified_at": credential_secrets.credential_version + datetime.timedelta(seconds=1)}
            else:
                updated_values = {"initiating_user_id": "user_2"}
            async with engine.begin() as conn:
                await conn.execute(
                    update(GoogleOAuthCredentialModel)
                    .where(GoogleOAuthCredentialModel.id == "goac_picker")
                    .values(**updated_values)
                )
        return google_oauth_service.GoogleRefreshResult(
            "picker-token",
            credential_secrets.credential_version,
            granted_scopes=(google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE,),
        )

    monkeypatch.setattr(google_oauth_service, "refresh_and_rotate", refresh)
    audit_events: list[tuple[str, str, str, str | None]] = []

    async def record_audit_event(
        organization_id: str,
        action: str,
        resource_type: str,
        resource_id: str | None,
    ) -> None:
        if scenario == "audit-failure":
            raise RuntimeError("audit unavailable")
        audit_events.append((organization_id, action, resource_type, resource_id))

    monkeypatch.setattr(google_drive_routes, "get_request_principal", lambda: principal)
    monkeypatch.setattr(google_drive_routes, "record_request_audit_event_strict", record_audit_event)
    api = FastAPI()
    api.include_router(google_drive_routes.google_drive_router, prefix="/v1/integrations/google/drive")
    api.dependency_overrides[org_auth_service.get_current_org_for_credential_routes] = lambda: SimpleNamespace(
        organization_id="o_test"
    )

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api), base_url="http://skyvern.test") as client:
        response = await client.post(
            "/v1/integrations/google/drive/picker-token",
            json={"credential_id": "goac_picker"},
        )

    assert response.status_code == expected_status
    assert response.headers["Cache-Control"] == "no-store"
    if expected_code is not None:
        assert response.json()["detail"]["code"] == expected_code
    if expected_status == 200:
        assert response.json()["access_token"] == "picker-token"
        assert gmail_send_oauth.requested_scopes == [(google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE,)]
        assert audit_events == [("o_test", "google_oauth.picker_token", "google_oauth_credential", "goac_picker")]
    elif scenario == "audit-failure":
        assert "access_token" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope_profile", "asked", "granted", "gmail_send_ready"),
    [
        ("gmail_send", [GMAIL_SEND_SCOPE, "openid", "email"], SEND_GRANT, True),
        ("gmail_organize", [GMAIL_MODIFY_SCOPE, "openid", "email"], [GMAIL_MODIFY_SCOPE, *IDENTITY_GRANT], False),
        (
            "gmail_organize",
            [GMAIL_MODIFY_SCOPE, "openid", "email"],
            ["https://mail.google.com/", *IDENTITY_GRANT],
            False,
        ),
        ("gmail_read_send", [GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE, "openid", "email"], READ_SEND_GRANT, True),
        (
            "google_drive",
            [
                *google_oauth_service.GOOGLE_DRIVE_SCOPES,
                google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE,
                "openid",
                "email",
            ],
            [*google_oauth_service.GOOGLE_DRIVE_SCOPES, *IDENTITY_GRANT],
            False,
        ),
    ],
)
async def test_new_connection_asks_for_its_profile_and_records_the_verified_account(
    gmail_send_oauth: SimpleNamespace,
    engine: AsyncEngine,
    scope_profile: str,
    asked: list[str],
    granted: list[str],
    gmail_send_ready: bool,
) -> None:
    state, requested = await _start_consent(scope_profile=scope_profile)
    credential = await _finish_consent(gmail_send_oauth, state, granted)

    stored = await _stored_connection(engine, credential.id)
    assert requested == asked
    assert credential.gmail_send_ready is gmail_send_ready
    assert (GMAIL_READONLY_SCOPE in credential.scopes_granted) == (scope_profile == "gmail_read_send")
    assert (stored.email_address, stored.google_subject) == ("sender@example.test", "subject-1")
    gmail_send_oauth.fetch_profile_email.assert_not_awaited()
    assert "google_subject" not in credential.model_dump()


@pytest.mark.asyncio
async def test_gmail_send_upgrade_keeps_the_connection_id_and_prior_grants(
    gmail_send_oauth: SimpleNamespace, repo: GoogleOAuthRepository, engine: AsyncEngine
) -> None:
    await _seed_gmail_connection(repo, engine, [GMAIL_READONLY_SCOPE])

    state, requested = await _start_consent(credential_id="goac_gmail")
    credential = await _finish_consent(gmail_send_oauth, state, READ_SEND_GRANT)

    stored = await _stored_connection(engine)
    assert requested == [GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE, "openid", "email"]
    assert (credential.id, credential.gmail_send_ready) == ("goac_gmail", True)
    assert {GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE} <= set(stored.scopes_granted)
    assert (stored.encrypted_refresh_token, stored.google_subject) == ("enc-new", "subject-1")

    organize_grants = [GMAIL_MODIFY_SCOPE, *READ_SEND_GRANT]
    state, _ = await _start_consent(credential_id="goac_gmail", scope_profile="gmail_organize")
    gmail_send_oauth.claims["sub"] = "subject-2"
    with pytest.raises(HTTPException) as rejected:
        await _finish_consent(gmail_send_oauth, state, organize_grants)
    assert rejected.value.status_code == 409
    assert (await _stored_connection(engine)).scopes_granted == stored.scopes_granted

    gmail_send_oauth.claims["sub"] = "subject-1"
    state, requested = await _start_consent(credential_id="goac_gmail", scope_profile="gmail_organize")
    upgraded = await _finish_consent(gmail_send_oauth, state, organize_grants)
    assert upgraded.id == "goac_gmail"
    assert GMAIL_MODIFY_SCOPE in requested and set(organize_grants) <= set(upgraded.scopes_granted)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("granted", "claims", "with_id_token", "stored_subject"),
    [
        pytest.param([GMAIL_READONLY_SCOPE, *IDENTITY_GRANT], {}, True, None, id="send-denied"),
        pytest.param(READ_SEND_GRANT, {"email": "other@example.test"}, True, None, id="account-switch"),
        pytest.param(READ_SEND_GRANT, {"sub": "subject-2"}, True, "subject-1", id="same-address-other-account"),
        pytest.param(READ_SEND_GRANT, {"email_verified": False}, True, None, id="unverified"),
        pytest.param(READ_SEND_GRANT, {}, False, None, id="no-id-token"),
    ],
)
async def test_gmail_send_rejected_upgrade_leaves_the_connection_as_it_was(
    gmail_send_oauth: SimpleNamespace,
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
    granted: list[str],
    claims: dict[str, object],
    with_id_token: bool,
    stored_subject: str | None,
) -> None:
    await _seed_gmail_connection(repo, engine, [GMAIL_READONLY_SCOPE], subject=stored_subject)
    before = await _stored_connection(engine)
    gmail_send_oauth.claims.update(claims)

    state, _ = await _start_consent(credential_id="goac_gmail")
    with pytest.raises(HTTPException) as rejected:
        await _finish_consent(gmail_send_oauth, state, granted, with_id_token=with_id_token)

    after = await _stored_connection(engine)
    assert rejected.value.status_code == 409
    assert (after.state, after.scopes_granted, after.email_address, after.google_subject) == (
        before.state,
        before.scopes_granted,
        before.email_address,
        before.google_subject,
    )
    assert after.encrypted_refresh_token == before.encrypted_refresh_token
    authorization = await google_oauth_service.resolve_gmail_send_authorization("o_test", "goac_gmail")
    assert authorization.status == google_oauth_service.GmailSendAuthorizationStatus.MISSING_SCOPE
    gmail_send_oauth.refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_gmail_read_send_new_connection_saves_nothing_when_send_is_not_approved(
    gmail_send_oauth: SimpleNamespace, repo: GoogleOAuthRepository, monkeypatch: pytest.MonkeyPatch
) -> None:
    state, _ = await _start_consent(scope_profile="gmail_read_send")

    with pytest.raises(HTTPException) as rejected:
        await _finish_consent(gmail_send_oauth, state, [GMAIL_READONLY_SCOPE, *IDENTITY_GRANT])

    assert rejected.value.status_code == 409
    assert await repo.list_visible_for_org("o_test") == []

    state, _ = await _start_consent(scope_profile="gmail_organize")
    with pytest.raises(HTTPException) as rejected:
        await _finish_consent(gmail_send_oauth, state, IDENTITY_GRANT)
    assert rejected.value.status_code == 409
    assert await repo.list_visible_for_org("o_test") == []

    state, _ = await _start_consent(scope_profile="gmail_organize")
    with pytest.raises(HTTPException) as unverified:
        await _finish_consent(gmail_send_oauth, state, [GMAIL_MODIFY_SCOPE, *IDENTITY_GRANT], with_id_token=False)
    assert unverified.value.status_code == 409
    assert await repo.list_visible_for_org("o_test") == []

    state, _ = await _start_consent(scope_profile="gmail_organize")
    monkeypatch.setattr(app.AGENT_FUNCTION, "google_gmail_organize_available", AsyncMock(return_value=False))
    with pytest.raises(HTTPException) as disabled:
        await _finish_consent(gmail_send_oauth, state, [GMAIL_MODIFY_SCOPE, *IDENTITY_GRANT])
    assert disabled.value.status_code == 404
    assert await repo.list_visible_for_org("o_test") == []


@pytest.mark.asyncio
async def test_gmail_send_cancelled_upgrade_is_not_requested_again_by_a_plain_reconnect(
    gmail_send_oauth: SimpleNamespace, repo: GoogleOAuthRepository, engine: AsyncEngine
) -> None:
    await _seed_gmail_connection(repo, engine, [GMAIL_READONLY_SCOPE])
    await _start_consent(credential_id="goac_gmail")
    assert GMAIL_SEND_SCOPE in (await _stored_connection(engine)).scopes_requested

    _, requested = await _start_consent(credential_id="goac_gmail", scope_profile=None)

    assert requested == [GMAIL_READONLY_SCOPE, "openid", "email"]
    assert (await _stored_connection(engine)).scopes_granted == [GMAIL_READONLY_SCOPE]


@pytest.mark.asyncio
async def test_plain_reconnect_requests_only_existing_grants_and_promotes_in_place(
    gmail_send_oauth: SimpleNamespace,
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
) -> None:
    spreadsheets_scope, drive_metadata_scope = google_oauth_service.GOOGLE_SHEETS_SCOPES
    await _seed_gmail_connection(repo, engine, [spreadsheets_scope], email=None, subject="subject-1")
    async with engine.begin() as conn:
        await conn.execute(
            update(GoogleOAuthCredentialModel)
            .where(GoogleOAuthCredentialModel.id == "goac_gmail")
            .values(scopes_requested=[spreadsheets_scope, drive_metadata_scope])
        )

    state, requested = await _start_consent(credential_id="goac_gmail", scope_profile=None)
    credential = await _finish_consent(gmail_send_oauth, state, [spreadsheets_scope, "openid", "email"])

    stored = await _stored_connection(engine)
    assert requested == [spreadsheets_scope, "openid", "email"]
    assert (credential.id, credential.state) == ("goac_gmail", STATE_ACTIVE)
    assert stored.scopes_granted == [spreadsheets_scope, "openid", "email"]
    assert stored.google_subject == "subject-1"


@pytest.mark.asyncio
async def test_gmail_send_connection_keeps_send_when_reconnected_with_the_read_profile(
    gmail_send_oauth: SimpleNamespace, repo: GoogleOAuthRepository, engine: AsyncEngine
) -> None:
    await _seed_gmail_connection(repo, engine, READ_SEND_GRANT, subject="subject-1")

    _, requested = await _start_consent(credential_id="goac_gmail", scope_profile="gmail")

    assert requested == [GMAIL_READONLY_SCOPE, GMAIL_SEND_SCOPE, "openid", "email"]


@pytest.mark.asyncio
async def test_gmail_send_connection_uses_generic_rejection_when_added_drive_scope_is_declined(
    gmail_send_oauth: SimpleNamespace, repo: GoogleOAuthRepository, engine: AsyncEngine
) -> None:
    await _seed_gmail_connection(repo, engine, READ_SEND_GRANT, subject="subject-1")
    state, _ = await _start_consent(credential_id="goac_gmail", scope_profile="google_drive")
    before = await _stored_connection(engine)

    with pytest.raises(HTTPException) as rejected:
        await _finish_consent(gmail_send_oauth, state, READ_SEND_GRANT)

    after = await _stored_connection(engine)
    assert rejected.value.status_code == 409
    assert "send" not in rejected.value.detail.lower()
    assert (
        after.encrypted_refresh_token,
        after.state,
        after.scopes_requested,
        after.scopes_granted,
        after.email_address,
        after.google_subject,
        after.consent_nonce,
    ) == (
        before.encrypted_refresh_token,
        before.state,
        before.scopes_requested,
        before.scopes_granted,
        before.email_address,
        before.google_subject,
        before.consent_nonce,
    )


@pytest.mark.asyncio
async def test_gmail_send_upgrade_is_refused_for_a_connection_with_no_stored_identity(
    gmail_send_oauth: SimpleNamespace, repo: GoogleOAuthRepository, engine: AsyncEngine
) -> None:
    sheets_scopes = list(google_oauth_service.GOOGLE_SHEETS_SCOPES)
    await _seed_gmail_connection(repo, engine, sheets_scopes, email=None)

    with pytest.raises(HTTPException) as refused:
        await google_oauth_routes.google_oauth_authorize(
            CreateGoogleOAuthAuthorizeRequest(
                redirect_uri="https://x/cb", credential_id="goac_gmail", scope_profile="gmail_send"
            ),
            current_org=SimpleNamespace(organization_id="o_test"),
            current_user_id="user_1",
        )

    stored = await _stored_connection(engine)
    assert refused.value.status_code == 409
    assert (stored.consent_nonce, stored.scopes_requested) == (None, sheets_scopes)

    async with engine.begin() as conn:
        await conn.execute(GoogleOAuthCredentialModel.__table__.update().values(email_address="sender@example.test"))
    with pytest.raises(google_oauth_service.GmailSendUpgradeUnavailableError):
        await _start_consent(credential_id="goac_gmail", scope_profile="gmail_organize")
    assert (await _stored_connection(engine)).consent_nonce is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("existing_grants", "scope_profile", "expected_requested", "actual_grants"),
    [
        pytest.param(
            list(google_oauth_service.GOOGLE_SHEETS_SCOPES),
            "google_drive",
            [
                *google_oauth_service.GOOGLE_DRIVE_SCOPES,
                google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE,
                *google_oauth_service.GOOGLE_SHEETS_SCOPES,
                "openid",
                "email",
            ],
            [
                *google_oauth_service.GOOGLE_SHEETS_SCOPES,
                *google_oauth_service.GOOGLE_DRIVE_SCOPES,
                google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE,
                *IDENTITY_GRANT,
            ],
            id="profile-unions-existing-sheets",
        ),
        pytest.param(
            list(google_oauth_service.GOOGLE_SHEETS_SCOPES),
            "google_drive",
            [
                *google_oauth_service.GOOGLE_DRIVE_SCOPES,
                google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE,
                *google_oauth_service.GOOGLE_SHEETS_SCOPES,
                "openid",
                "email",
            ],
            [
                *google_oauth_service.GOOGLE_SHEETS_SCOPES,
                *google_oauth_service.GOOGLE_DRIVE_SCOPES,
                *IDENTITY_GRANT,
            ],
            id="profile-upgrade-declines-picker",
        ),
        pytest.param(
            [*google_oauth_service.GOOGLE_SHEETS_SCOPES, *google_oauth_service.GOOGLE_DRIVE_SCOPES],
            None,
            [
                *google_oauth_service.GOOGLE_SHEETS_SCOPES,
                *google_oauth_service.GOOGLE_DRIVE_SCOPES,
                google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE,
                "openid",
                "email",
            ],
            [
                *google_oauth_service.GOOGLE_SHEETS_SCOPES,
                *google_oauth_service.GOOGLE_DRIVE_SCOPES,
                google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE,
                *IDENTITY_GRANT,
            ],
            id="plain-legacy-drive-adds-picker",
        ),
        pytest.param(
            [*google_oauth_service.GOOGLE_SHEETS_SCOPES, *google_oauth_service.GOOGLE_DRIVE_SCOPES],
            None,
            [
                *google_oauth_service.GOOGLE_SHEETS_SCOPES,
                *google_oauth_service.GOOGLE_DRIVE_SCOPES,
                google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE,
                "openid",
                "email",
            ],
            [
                *google_oauth_service.GOOGLE_SHEETS_SCOPES,
                *google_oauth_service.GOOGLE_DRIVE_SCOPES,
                *IDENTITY_GRANT,
            ],
            id="plain-legacy-drive-declines-picker",
        ),
        pytest.param(
            [*google_oauth_service.GOOGLE_SHEETS_SCOPES, *google_oauth_service.GOOGLE_DRIVE_SCOPES],
            "google_drive",
            [
                *google_oauth_service.GOOGLE_DRIVE_SCOPES,
                google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE,
                *google_oauth_service.GOOGLE_SHEETS_SCOPES,
                "openid",
                "email",
            ],
            [
                *google_oauth_service.GOOGLE_SHEETS_SCOPES,
                *google_oauth_service.GOOGLE_DRIVE_SCOPES,
                *IDENTITY_GRANT,
            ],
            id="profile-legacy-drive-declines-picker",
        ),
    ],
)
async def test_google_drive_reconnect_keeps_id_and_unions_existing_sheets_grants(
    gmail_send_oauth: SimpleNamespace,
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
    existing_grants: list[str],
    scope_profile: str | None,
    expected_requested: list[str],
    actual_grants: list[str],
) -> None:
    await _seed_gmail_connection(repo, engine, existing_grants, subject="subject-1")

    state, requested = await _start_consent(credential_id="goac_gmail", scope_profile=scope_profile)
    credential = await _finish_consent(gmail_send_oauth, state, actual_grants)

    stored = await _stored_connection(engine)
    assert requested == expected_requested
    assert (credential.id, credential.state) == ("goac_gmail", STATE_ACTIVE)
    assert stored.scopes_granted == actual_grants
    assert (stored.email_address, stored.google_subject) == ("sender@example.test", "subject-1")

    wrong_owner = await google_tokens.resolve_drive_picker_token("o_test", "goac_gmail", "user_2")
    assert wrong_owner.status == google_tokens.DrivePickerTokenStatus.OWNER_ONLY

    if google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE not in actual_grants:
        picker = await google_tokens.resolve_drive_picker_token("o_test", "goac_gmail", "user_1")
        assert picker.status == google_tokens.DrivePickerTokenStatus.PICKER_RECONNECT_REQUIRED
        return

    gmail_send_oauth.refresh.return_value = google_oauth_service.GoogleRefreshResult(
        "picker-token",
        stored.modified_at,
        granted_scopes=(google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE,),
    )
    picker = await google_tokens.resolve_drive_picker_token("o_test", "goac_gmail", "user_1")
    assert (picker.status, picker.access_token) == (google_tokens.DrivePickerTokenStatus.READY, "picker-token")

    for granted_scopes in (
        None,
        (google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE, google_oauth_service.GOOGLE_DRIVE_SCOPES[0]),
    ):
        gmail_send_oauth.refresh.return_value = google_oauth_service.GoogleRefreshResult(
            "discarded-token",
            stored.modified_at,
            granted_scopes=granted_scopes,
        )
        picker = await google_tokens.resolve_drive_picker_token("o_test", "goac_gmail", "user_1")
        assert (picker.status, picker.access_token) == (google_tokens.DrivePickerTokenStatus.TOKEN_TOO_BROAD, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "existing_grants", "scope_profile", "missing_scope"),
    [
        pytest.param(
            "new-connection-partial-grant",
            None,
            "google_drive",
            google_oauth_service.GOOGLE_DRIVE_SCOPES[0],
            id="new-drive-partial-grant",
        ),
        pytest.param(
            "wrong-account",
            list(google_oauth_service.GOOGLE_SHEETS_SCOPES),
            "google_drive",
            None,
            id="wrong-account",
        ),
        pytest.param(
            "wrong-account-with-set-account",
            list(google_oauth_service.GOOGLE_SHEETS_SCOPES),
            "google_drive",
            None,
            id="wrong-account-with-set-account",
        ),
        pytest.param(
            "partial-grant",
            list(google_oauth_service.GOOGLE_SHEETS_SCOPES),
            "google_drive",
            google_oauth_service.GOOGLE_DRIVE_SCOPES[0],
            id="profile-upgrade-partial-grant",
        ),
        pytest.param(
            "partial-grant",
            [*google_oauth_service.GOOGLE_SHEETS_SCOPES, *google_oauth_service.GOOGLE_DRIVE_SCOPES],
            None,
            google_oauth_service.GOOGLE_DRIVE_SCOPES[0],
            id="plain-reconnect-missing-existing-drive-grant",
        ),
        pytest.param(
            "send-declined",
            [
                *google_oauth_service.GOOGLE_SHEETS_SCOPES,
                *google_oauth_service.GOOGLE_DRIVE_SCOPES,
                google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE,
            ],
            "gmail_send",
            GMAIL_SEND_SCOPE,
            id="send-upgrade-on-drive-connection-declines-only-send",
        ),
    ],
)
async def test_google_drive_consent_rejection_leaves_connection_unchanged_or_uncreated(
    gmail_send_oauth: SimpleNamespace,
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
    failure: str,
    existing_grants: list[str] | None,
    scope_profile: str | None,
    missing_scope: str | None,
) -> None:
    sheets_scopes = list(google_oauth_service.GOOGLE_SHEETS_SCOPES)
    drive_scope = google_oauth_service.GOOGLE_DRIVE_SCOPES[0]
    drive_file_scope = google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE
    before = None
    if existing_grants is not None:
        await _seed_gmail_connection(repo, engine, existing_grants, subject="subject-1")
        before = await _stored_connection(engine)
    state, _ = await _start_consent(
        credential_id="goac_gmail" if before is not None else None,
        scope_profile=scope_profile,
        set_account=failure == "wrong-account-with-set-account",
    )
    grants = [*sheets_scopes, drive_scope, drive_file_scope, *SEND_GRANT]
    if failure.startswith("wrong-account"):
        gmail_send_oauth.claims["sub"] = "subject-2"
    else:
        assert missing_scope is not None
        grants.remove(missing_scope)

    with pytest.raises(HTTPException) as rejected:
        await _finish_consent(gmail_send_oauth, state, grants)

    assert rejected.value.status_code == 409
    if before is None:
        assert "Google Drive access" in rejected.value.detail
        assert "sending" not in rejected.value.detail
        assert "previous connection" not in rejected.value.detail
        assert await repo.list_visible_for_org("o_test") == []
        return
    if failure == "send-declined":
        assert "sending was not enabled" in rejected.value.detail
        assert "Google Drive" not in rejected.value.detail

    after = await _stored_connection(engine)
    assert (
        after.encrypted_refresh_token,
        after.state,
        after.scopes_granted,
        after.email_address,
        after.google_subject,
    ) == (
        before.encrypted_refresh_token,
        before.state,
        before.scopes_granted,
        before.email_address,
        before.google_subject,
    )


@pytest.mark.asyncio
async def test_google_reconnect_replaces_older_consent_nonce_without_changing_connection(
    gmail_send_oauth: SimpleNamespace,
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
) -> None:
    sheets_scopes = list(google_oauth_service.GOOGLE_SHEETS_SCOPES)
    await _seed_gmail_connection(repo, engine, sheets_scopes, subject="subject-1")
    before = await _stored_connection(engine)
    older_state, _ = await _start_consent(credential_id="goac_gmail", scope_profile="google_drive")
    await _start_consent(credential_id="goac_gmail", scope_profile="google_drive")
    gmail_send_oauth.exchange.reset_mock()

    with pytest.raises(HTTPException) as rejected:
        await _finish_consent(
            gmail_send_oauth,
            older_state,
            [*sheets_scopes, *google_oauth_service.GOOGLE_DRIVE_SCOPES, *IDENTITY_GRANT],
        )

    after = await _stored_connection(engine)
    assert rejected.value.status_code == 400
    gmail_send_oauth.exchange.assert_not_awaited()
    assert (
        after.encrypted_refresh_token,
        after.state,
        after.scopes_granted,
        after.email_address,
        after.google_subject,
    ) == (
        before.encrypted_refresh_token,
        before.state,
        before.scopes_granted,
        before.email_address,
        before.google_subject,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_profile", [None, "google_drive"])
async def test_google_connection_without_a_recorded_account_cannot_be_reconnected_in_place(
    gmail_send_oauth: SimpleNamespace,
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
    scope_profile: str | None,
) -> None:
    sheets_scopes = list(google_oauth_service.GOOGLE_SHEETS_SCOPES)
    await _seed_gmail_connection(repo, engine, sheets_scopes, email=None, subject=None)
    before = await _stored_connection(engine)

    with pytest.raises(HTTPException) as rejected:
        await google_oauth_routes.google_oauth_authorize(
            CreateGoogleOAuthAuthorizeRequest(
                redirect_uri="https://x/cb",
                credential_id="goac_gmail",
                scope_profile=scope_profile,
            ),
            current_org=SimpleNamespace(organization_id="o_test"),
            current_user_id="user_1",
        )

    after = await _stored_connection(engine)
    assert rejected.value.status_code == 409
    assert (after.encrypted_refresh_token, after.state, after.consent_nonce) == (
        before.encrypted_refresh_token,
        before.state,
        before.consent_nonce,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_profile", [None, "google_drive"])
async def test_set_account_reconnect_records_identity_on_the_existing_connection(
    gmail_send_oauth: SimpleNamespace,
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
    scope_profile: str | None,
) -> None:
    sheets_scopes = list(google_oauth_service.GOOGLE_SHEETS_SCOPES)
    profile_scopes = google_oauth_service.scopes_for_profile(scope_profile) if scope_profile else []
    await _seed_gmail_connection(repo, engine, sheets_scopes, email=None, subject=None)

    start = await google_oauth_routes.google_oauth_authorize(
        CreateGoogleOAuthAuthorizeRequest(
            redirect_uri="https://x/cb",
            credential_id="goac_gmail",
            scope_profile=scope_profile,
            set_account=True,
        ),
        current_org=SimpleNamespace(organization_id="o_test"),
        current_user_id="user_1",
    )
    requested = parse_qs(urlparse(start.authorize_url).query)["scope"][0].split()
    credential = await _finish_consent(gmail_send_oauth, start.state, [*requested[:-2], *IDENTITY_GRANT])

    stored = await _stored_connection(engine)
    assert set(requested) == {*sheets_scopes, *profile_scopes, "openid", "email"}
    assert (credential.id, credential.account_recorded) == ("goac_gmail", True)
    assert (stored.email_address, stored.google_subject) == ("sender@example.test", "subject-1")


@pytest.mark.asyncio
async def test_set_account_reconnect_without_an_id_token_leaves_the_connection_unchanged(
    gmail_send_oauth: SimpleNamespace,
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
) -> None:
    sheets_scopes = list(google_oauth_service.GOOGLE_SHEETS_SCOPES)
    await _seed_gmail_connection(repo, engine, sheets_scopes, email=None, subject=None)
    state, _ = await _start_consent(
        credential_id="goac_gmail",
        scope_profile=None,
        set_account=True,
    )
    before = await _stored_connection(engine)

    with pytest.raises(HTTPException) as rejected:
        await _finish_consent(gmail_send_oauth, state, [*sheets_scopes, *IDENTITY_GRANT], with_id_token=False)

    after = await _stored_connection(engine)
    assert rejected.value.status_code == 409
    assert rejected.value.detail == (
        "Google did not return a verified account. Try again. The previous connection is unchanged."
    )
    assert (
        after.encrypted_refresh_token,
        after.state,
        after.scopes_granted,
        after.email_address,
        after.google_subject,
    ) == (
        before.encrypted_refresh_token,
        before.state,
        before.scopes_granted,
        before.email_address,
        before.google_subject,
    )


@pytest.mark.asyncio
async def test_new_sheets_connection_records_its_account_so_it_can_be_reconnected(
    gmail_send_oauth: SimpleNamespace, engine: AsyncEngine
) -> None:
    sheets_scopes = list(google_oauth_service.GOOGLE_SHEETS_SCOPES)
    state, requested = await _start_consent(scope_profile="google_sheets")
    credential = await _finish_consent(gmail_send_oauth, state, [*sheets_scopes, "openid", "email"])

    stored = await _stored_connection(engine, credential.id)
    assert requested == [*sheets_scopes, "openid", "email"]
    assert (stored.email_address, stored.google_subject) == ("sender@example.test", "subject-1")


@pytest.mark.asyncio
async def test_gmail_send_authorization_reconnects_when_the_connection_changes_between_its_two_reads(
    gmail_send_oauth: SimpleNamespace,
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _seed_gmail_connection(repo, engine, SEND_GRANT, subject="subject-1")
    load_active_ciphertext = repo.load_active_ciphertext

    async def reconnect_then_load(
        organization_id: str, credential_id: str, *, access: GoogleCredentialAccess | None = None
    ) -> object:
        await repo.update_active_refresh_token(
            organization_id=organization_id,
            credential_id=credential_id,
            encrypted_refresh_token="enc-other-account",
            encrypted_method=EncryptMethod.AES,
            now=datetime.datetime.now(datetime.UTC).replace(tzinfo=None) + datetime.timedelta(seconds=5),
            expected_encrypted_refresh_token="cipher-goac_gmail",
        )
        return await load_active_ciphertext(organization_id=organization_id, credential_id=credential_id, access=access)

    monkeypatch.setattr(repo, "load_active_ciphertext", reconnect_then_load)

    authorization = await google_oauth_service.resolve_gmail_send_authorization("o_test", "goac_gmail")

    assert authorization.status == google_oauth_service.GmailSendAuthorizationStatus.RECONNECT
    gmail_send_oauth.refresh.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refresh_error", "expected", "state_after"),
    [
        (google_oauth_service.ExpiredRefreshTokenError("revoked"), "reconnect", STATE_ERROR),
        (google_oauth_service.MissingAccessTokenError("token endpoint timed out"), "unavailable", STATE_ACTIVE),
        (google_oauth_service.ClientConfigMismatchError("configuration changed"), "reconnect", STATE_ACTIVE),
    ],
    ids=["rejected-token", "temporary-failure", "oauth-client-changed"],
)
async def test_gmail_send_authorization_asks_for_a_reconnect_only_when_reconnecting_fixes_it(
    gmail_send_oauth: SimpleNamespace,
    repo: GoogleOAuthRepository,
    engine: AsyncEngine,
    refresh_error: Exception,
    expected: str,
    state_after: str,
) -> None:
    await _seed_gmail_connection(repo, engine, SEND_GRANT, subject="subject-1")
    gmail_send_oauth.refresh.side_effect = refresh_error

    authorization = await google_oauth_service.resolve_gmail_send_authorization("o_test", "goac_gmail")

    assert (authorization.status.value, authorization.access_token) == (expected, None)
    assert (await _stored_connection(engine)).state == state_after


@pytest.mark.asyncio
async def test_gmail_send_dispatch_rejected_attempt_is_reclaimed_once_per_reading(repo: GoogleOAuthRepository) -> None:
    claim = await repo.claim_gmail_send_dispatch(
        organization_id="o_test",
        workflow_run_id="wr_1",
        execution_key="key",
        block_label="send",
        credential_id="goac_gmail",
    )
    assert claim is not None

    async def reclaim(observed_modified_at: datetime.datetime) -> bool:
        return await repo.reclaim_failed_gmail_send_dispatch(
            gmail_send_dispatch_id=claim.gmail_send_dispatch_id,
            observed_modified_at=observed_modified_at,
            credential_id="goac_gmail",
        )

    async def reject() -> None:
        await repo.finalize_gmail_send_dispatch(
            gmail_send_dispatch_id=claim.gmail_send_dispatch_id, status=DISPATCH_FAILED
        )

    while_the_send_is_in_flight = await reclaim(claim.modified_at)
    await reject()
    read_by_two_executions = await repo.get_gmail_send_dispatch("wr_1", "key")
    assert read_by_two_executions is not None
    first_reader = await reclaim(read_by_two_executions.modified_at)
    await reject()
    stale_reader = await reclaim(read_by_two_executions.modified_at)

    assert (while_the_send_is_in_flight, first_reader, stale_reader) == (False, True, False)

"""Tests for the on-demand artifact signed-URL endpoint (SKY-12541).

GET /v1/artifacts/{artifact_id}/signed-url mints a short-lived signed content
URL at the point of use, so consumers never depend on the long-lived URLs
embedded in earlier API responses.
"""

import asyncio
import json
import time
from datetime import datetime, timezone
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from skyvern.config import settings
from skyvern.forge import app as forge_app
from skyvern.forge.api_app import SecurityHeadersMiddleware
from skyvern.forge.sdk.artifact.manager import ArtifactManager
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
from skyvern.forge.sdk.artifact.signing import (
    ARTIFACT_URL_ON_DEMAND_EXPIRY_SECONDS,
    SENSITIVE_ARTIFACT_URL_EXPIRY_SECONDS,
)
from skyvern.forge.sdk.artifact.storage.s3 import S3Storage
from skyvern.forge.sdk.schemas.organizations import Organization
from tests.unit.shared_route_app import shared_route_app

_KEYRING_JSON = json.dumps({"current_kid": "k1", "keys": {"k1": {"secret": "0" * 64}}})


def _make_artifact(artifact_id: str = "a_1", organization_id: str = "o_1") -> Artifact:
    now = datetime.now(timezone.utc)
    return Artifact(
        artifact_id=artifact_id,
        artifact_type=ArtifactType.SCREENSHOT_ACTION,
        uri=f"s3://bucket/{artifact_id}.png",
        organization_id=organization_id,
        task_id="tsk_1",
        step_id="stp_1",
        created_at=now,
        modified_at=now,
    )


def _make_org(organization_id: str = "o_1") -> Organization:
    now = datetime.now(timezone.utc)
    return Organization(
        organization_id=organization_id,
        organization_name="org",
        created_at=now,
        modified_at=now,
    )


def _patch_app() -> Any:
    # The artifact routes check the owning run's workflow folder, which awaits the agent function.
    return patch(
        "skyvern.forge.sdk.routes.agent_protocol.app",
        **{
            "AGENT_FUNCTION.should_check_browser_session_artifacts": AsyncMock(return_value=False),
            "AGENT_FUNCTION.accessible_workflow_folder_ids": AsyncMock(return_value=None),
            "AGENT_FUNCTION.enforce_folder_access": AsyncMock(),
        },
    )


def _make_client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    return TestClient(shared_route_app(monkeypatch))


class TestGetArtifactSignedUrl:
    def test_mints_short_lived_signed_url(self, monkeypatch: pytest.MonkeyPatch) -> None:
        artifact = _make_artifact()
        with (
            patch.object(settings, "ARTIFACT_CONTENT_HMAC_KEYRING", _KEYRING_JSON),
            patch.object(settings, "SKYVERN_BASE_URL", "http://testserver"),
            _patch_app() as app_module,
            patch(
                "skyvern.forge.sdk.services.org_auth_service.get_current_org_cached",
                new=AsyncMock(return_value=_make_org()),
            ),
        ):
            app_module.DATABASE.artifacts.get_artifact_by_id = AsyncMock(return_value=artifact)
            from skyvern.forge.sdk.artifact.manager import ArtifactManager

            app_module.ARTIFACT_MANAGER.resolve_share_url = ArtifactManager.resolve_share_url.__get__(ArtifactManager())

            before = int(time.time())
            resp = _make_client(monkeypatch).get("/v1/artifacts/a_1/signed-url", headers={"x-api-key": "key"})
            after = int(time.time())

        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["artifact_id"] == "a_1"
        parsed = urlparse(body["signed_url"])
        assert parsed.path == "/v1/artifacts/a_1/content"
        qs = parse_qs(parsed.query)
        expiry = int(qs["expiry"][0])
        assert before + ARTIFACT_URL_ON_DEMAND_EXPIRY_SECONDS <= expiry <= after + ARTIFACT_URL_ON_DEMAND_EXPIRY_SECONDS
        assert body["expires_at"] == expiry

    def test_short_ttl_is_minutes_not_hours(self) -> None:
        assert 60 <= ARTIFACT_URL_ON_DEMAND_EXPIRY_SECONDS <= 15 * 60

    def test_unknown_artifact_returns_404(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with (
            patch.object(settings, "ARTIFACT_CONTENT_HMAC_KEYRING", _KEYRING_JSON),
            _patch_app() as app_module,
            patch(
                "skyvern.forge.sdk.services.org_auth_service.get_current_org_cached",
                new=AsyncMock(return_value=_make_org()),
            ),
        ):
            app_module.DATABASE.artifacts.get_artifact_by_id = AsyncMock(return_value=None)
            resp = _make_client(monkeypatch).get("/v1/artifacts/a_missing/signed-url", headers={"x-api-key": "key"})
        assert resp.status_code == 404

    def test_requires_authentication(self, monkeypatch: pytest.MonkeyPatch) -> None:
        with patch.object(settings, "ARTIFACT_CONTENT_HMAC_KEYRING", _KEYRING_JSON):
            resp = _make_client(monkeypatch).get("/v1/artifacts/a_1/signed-url")
        assert resp.status_code == 403

    def test_org_scoping_uses_callers_org(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The artifact lookup must be scoped to the authenticated org."""
        artifact = _make_artifact()
        with (
            patch.object(settings, "ARTIFACT_CONTENT_HMAC_KEYRING", _KEYRING_JSON),
            patch.object(settings, "SKYVERN_BASE_URL", "http://testserver"),
            _patch_app() as app_module,
            patch(
                "skyvern.forge.sdk.services.org_auth_service.get_current_org_cached",
                new=AsyncMock(return_value=_make_org("o_2")),
            ),
        ):
            app_module.DATABASE.artifacts.get_artifact_by_id = AsyncMock(return_value=artifact)
            from skyvern.forge.sdk.artifact.manager import ArtifactManager

            app_module.ARTIFACT_MANAGER.resolve_share_url = ArtifactManager.resolve_share_url.__get__(ArtifactManager())
            resp = _make_client(monkeypatch).get("/v1/artifacts/a_1/signed-url", headers={"x-api-key": "key"})

        assert resp.status_code == 200
        app_module.DATABASE.artifacts.get_artifact_by_id.assert_awaited_once_with(
            artifact_id="a_1", organization_id="o_2"
        )


class TestMintedUrlAgainstContentEndpoint:
    def _mint_and_fetch(
        self, monkeypatch: pytest.MonkeyPatch, *, age_seconds: int, range_header: str | None = None
    ) -> "TestClient.Response":
        """Mint a short-lived URL, then fetch content ``age_seconds`` later (patched clock)."""
        artifact = _make_artifact()
        real_time = time.time
        with (
            patch.object(settings, "ARTIFACT_CONTENT_HMAC_KEYRING", _KEYRING_JSON),
            patch.object(settings, "SKYVERN_BASE_URL", "http://testserver"),
            _patch_app() as app_module,
            patch(
                "skyvern.forge.sdk.services.org_auth_service.get_current_org_cached",
                new=AsyncMock(return_value=_make_org()),
            ),
        ):
            app_module.DATABASE.artifacts.get_artifact_by_id = AsyncMock(return_value=artifact)
            app_module.DATABASE.artifacts.get_artifact_by_id_no_org = AsyncMock(return_value=artifact)
            app_module.ARTIFACT_MANAGER.retrieve_artifact = AsyncMock(return_value=b"0123456789")
            from skyvern.forge.sdk.artifact.manager import ArtifactManager

            app_module.ARTIFACT_MANAGER.resolve_share_url = ArtifactManager.resolve_share_url.__get__(ArtifactManager())

            client = _make_client(monkeypatch)
            minted = client.get("/v1/artifacts/a_1/signed-url", headers={"x-api-key": "key"})
            assert minted.status_code == 200, minted.text
            signed_url = minted.json()["signed_url"].replace("http://testserver", "")

            headers = {"Range": range_header} if range_header else {}
            with patch("skyvern.forge.sdk.artifact.signing.time.time", new=lambda: real_time() + age_seconds):
                return client.get(signed_url, headers=headers)

    def test_fresh_minted_url_serves_content(self, monkeypatch: pytest.MonkeyPatch) -> None:
        resp = self._mint_and_fetch(monkeypatch, age_seconds=0)
        assert resp.status_code == 200
        assert resp.content == b"0123456789"

    def test_expired_minted_url_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        resp = self._mint_and_fetch(monkeypatch, age_seconds=ARTIFACT_URL_ON_DEMAND_EXPIRY_SECONDS + 5)
        assert resp.status_code == 403

    def test_fresh_minted_url_serves_range_requests(self, monkeypatch: pytest.MonkeyPatch) -> None:
        resp = self._mint_and_fetch(monkeypatch, age_seconds=0, range_header="bytes=2-5")
        assert resp.status_code == 206
        assert resp.content == b"2345"

    def test_range_request_past_expiry_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Playback continuation past the TTL boundary must re-mint — the URL itself dies."""
        resp = self._mint_and_fetch(
            monkeypatch,
            age_seconds=ARTIFACT_URL_ON_DEMAND_EXPIRY_SECONDS + 5,
            range_header="bytes=2-5",
        )
        assert resp.status_code == 403

    def test_tampered_artifact_id_is_rejected(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A signature minted for one artifact must not authorize another (replay/splice)."""
        artifact = _make_artifact()
        with (
            patch.object(settings, "ARTIFACT_CONTENT_HMAC_KEYRING", _KEYRING_JSON),
            patch.object(settings, "SKYVERN_BASE_URL", "http://testserver"),
            _patch_app() as app_module,
            patch(
                "skyvern.forge.sdk.services.org_auth_service.get_current_org_cached",
                new=AsyncMock(return_value=_make_org()),
            ),
        ):
            app_module.DATABASE.artifacts.get_artifact_by_id = AsyncMock(return_value=artifact)
            app_module.DATABASE.artifacts.get_artifact_by_id_no_org = AsyncMock(return_value=artifact)
            app_module.ARTIFACT_MANAGER.retrieve_artifact = AsyncMock(return_value=b"content")
            from skyvern.forge.sdk.artifact.manager import ArtifactManager

            app_module.ARTIFACT_MANAGER.resolve_share_url = ArtifactManager.resolve_share_url.__get__(ArtifactManager())
            client = _make_client(monkeypatch)
            minted = client.get("/v1/artifacts/a_1/signed-url", headers={"x-api-key": "key"})
            signed_url = minted.json()["signed_url"].replace("http://testserver", "")
            spliced = signed_url.replace("/artifacts/a_1/", "/artifacts/a_other/")
            resp = client.get(spliced)
        assert resp.status_code == 403


class TestSensitiveArtifactEmbeddedUrl:
    """Screenshots/recordings embedded in API and webhook payloads (SKY-12527).

    Those URLs are not minted on demand, so they carry the capped TTL rather
    than the org's — and stop authorizing anything once it lapses.
    """

    def _embedded_url_and_client(
        self, artifact: Artifact, monkeypatch: pytest.MonkeyPatch
    ) -> tuple[str, TestClient, "AsyncMock"]:
        with (
            patch.object(settings, "ARTIFACT_CONTENT_HMAC_KEYRING", _KEYRING_JSON),
            patch.object(settings, "SKYVERN_BASE_URL", "http://testserver"),
            patch("skyvern.forge.sdk.artifact.manager.app") as manager_app,
        ):
            from skyvern.forge.sdk.artifact.manager import ArtifactManager

            manager = ArtifactManager()
            manager_app.DATABASE.organizations.get_organization = AsyncMock(return_value=_make_org())
            url = asyncio.run(manager.get_share_link(artifact))
        return url, _make_client(monkeypatch), AsyncMock(return_value=artifact)

    def _fetch(self, artifact: Artifact, url: str, client: TestClient, age_seconds: int) -> "TestClient.Response":
        real_time = time.time
        with (
            patch.object(settings, "ARTIFACT_CONTENT_HMAC_KEYRING", _KEYRING_JSON),
            _patch_app() as app_module,
            patch("skyvern.forge.sdk.artifact.signing.time.time", new=lambda: real_time() + age_seconds),
        ):
            app_module.DATABASE.artifacts.get_artifact_by_id_no_org = AsyncMock(return_value=artifact)
            app_module.ARTIFACT_MANAGER.retrieve_artifact = AsyncMock(return_value=b"secret-pixels")
            return client.get(url.replace("http://testserver", ""))

    def test_embedded_screenshot_url_expires_within_the_sensitive_window(self, monkeypatch: pytest.MonkeyPatch) -> None:
        artifact = _make_artifact()
        url, client, _ = self._embedded_url_and_client(artifact, monkeypatch)
        expiry = int(parse_qs(urlparse(url).query)["expiry"][0])
        assert expiry - int(time.time()) <= SENSITIVE_ARTIFACT_URL_EXPIRY_SECONDS

        assert self._fetch(artifact, url, client, age_seconds=0).status_code == 200
        replayed = self._fetch(artifact, url, client, age_seconds=SENSITIVE_ARTIFACT_URL_EXPIRY_SECONDS + 5)
        assert replayed.status_code == 403

    def test_expired_screenshot_url_is_not_revived_by_dropping_the_signature(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Stripping sig/kid/expiry falls back to the org-auth path, which needs credentials."""
        artifact = _make_artifact()
        url, client, _ = self._embedded_url_and_client(artifact, monkeypatch)
        unsigned = url.replace("http://testserver", "").split("?")[0]
        with patch.object(settings, "ARTIFACT_CONTENT_HMAC_KEYRING", _KEYRING_JSON):
            resp = client.get(unsigned)
        assert resp.status_code in (401, 403)


class TestKeyringUnsetFallback:
    @pytest.mark.parametrize(("storage_type", "status"), [("s3", 200), ("s3cloud", 503)])
    def test_existing_artifact_renewal_when_keyring_is_unavailable(
        self, monkeypatch: pytest.MonkeyPatch, storage_type: str, status: int
    ) -> None:
        artifact = _make_artifact()
        storage = S3Storage()
        direct = "https://bucket.s3.amazonaws.com/a_1.png?X-Amz-Signature=abc"
        monkeypatch.setattr(settings, "SKYVERN_STORAGE_TYPE", storage_type)
        monkeypatch.setattr(forge_app, "STORAGE", storage)
        monkeypatch.setattr(storage.async_client, "create_presigned_urls", AsyncMock(return_value=[direct]))
        with (
            patch.object(settings, "ARTIFACT_CONTENT_HMAC_KEYRING", None),
            _patch_app() as app_module,
            patch(
                "skyvern.forge.sdk.services.org_auth_service.get_current_org_cached",
                new=AsyncMock(return_value=_make_org()),
            ),
        ):
            app_module.DATABASE.artifacts.get_artifact_by_id = AsyncMock(return_value=artifact)
            app_module.ARTIFACT_MANAGER = ArtifactManager()
            resp = _make_client(monkeypatch).get("/v1/artifacts/a_1/signed-url", headers={"x-api-key": "key"})

        assert resp.status_code == status
        body = resp.json()
        if status == 200:
            assert body["signed_url"] == direct
            assert body["expires_at"] is None
        else:
            assert "signed_url" not in body


class TestArtifactContentCsp:
    @pytest.mark.parametrize(
        ("artifact_type", "expected_csp"),
        [
            (
                ArtifactType.HTML_SCRAPE,
                "sandbox; default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
            ),
            (ArtifactType.SCREENSHOT_ACTION, "frame-ancestors 'none'"),
        ],
    )
    def test_scraped_html_is_sandboxed_through_security_middleware(
        self, artifact_type: ArtifactType, expected_csp: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        artifact = _make_artifact().model_copy(update={"artifact_type": artifact_type})
        test_app = shared_route_app(monkeypatch)
        test_app.add_middleware(SecurityHeadersMiddleware)
        with (
            _patch_app() as app_module,
            patch(
                "skyvern.forge.sdk.services.org_auth_service.get_current_org_cached",
                new=AsyncMock(return_value=_make_org()),
            ),
        ):
            app_module.DATABASE.artifacts.get_artifact_by_id = AsyncMock(return_value=artifact)
            app_module.ARTIFACT_MANAGER.retrieve_artifact = AsyncMock(return_value=b"<script>alert(1)</script>")
            resp = TestClient(test_app).get("/v1/artifacts/a_1/content", headers={"x-api-key": "key"})

        assert resp.status_code == 200
        # Exact-string assertion is intentional: the CSP is security-critical.
        assert resp.headers["Content-Security-Policy"] == expected_csp

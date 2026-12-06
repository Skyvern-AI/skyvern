from __future__ import annotations

import asyncio
import contextlib
import io
import json
import uuid
import zipfile
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlsplit

import boto3
import httpx
import pytest
import zstandard as zstd
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncEngine

from skyvern.config import settings
from skyvern.constants import DOWNLOAD_FILE_PREFIX
from skyvern.forge import app as forge_app
from skyvern.forge.sdk.artifact.manager import ArtifactManager
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
from skyvern.forge.sdk.artifact.signing import (
    S3ArtifactFallback,
    parse_keyring,
    sign_artifact_url,
    sign_s3_artifact_fallback_url,
)
from skyvern.forge.sdk.artifact.storage.azure import AzureStorage
from skyvern.forge.sdk.artifact.storage.gcs import GcsStorage
from skyvern.forge.sdk.artifact.storage.s3 import S3Storage
from skyvern.forge.sdk.artifact.utils import browser_cell_download_artifact_id
from skyvern.forge.sdk.db.agent_db import AgentDB
from skyvern.forge.sdk.db.models import PersistentBrowserSessionModel
from skyvern.forge.sdk.routes import agent_protocol
from skyvern.forge.sdk.routes.agent_protocol import _parse_range_header
from tests.unit.forge.sdk.artifact.storage.test_s3_storage import audit_storage_bodies  # noqa: F401
from tests.unit.forge.sdk.artifact.storage.test_s3_storage_moto import moto_server  # noqa: F401
from tests.unit.shared_route_app import shared_route_app

CONTENT = b"0123456789" * 100  # 1000 bytes for predictable slicing


def _build_client(monkeypatch: pytest.MonkeyPatch, *, content: bytes = CONTENT) -> TestClient:
    async def _fake_org(**_: object) -> SimpleNamespace:
        return SimpleNamespace(organization_id="org_oss")

    now = datetime.now(UTC)
    artifact = Artifact(
        artifact_id="a_42",
        artifact_type=ArtifactType.RECORDING,
        uri="s3://bucket/path/recording.webm",
        organization_id="org_oss",
        created_at=now,
        modified_at=now,
    )

    artifacts_db = MagicMock()
    artifacts_db.get_artifact_by_id = AsyncMock(return_value=artifact)
    artifacts_db.get_artifact_by_id_no_org = AsyncMock(return_value=artifact)
    monkeypatch.setattr(forge_app.DATABASE, "artifacts", artifacts_db)
    monkeypatch.setattr(
        forge_app.ARTIFACT_MANAGER,
        "retrieve_artifact",
        AsyncMock(return_value=content),
    )
    # The endpoint calls get_current_org directly (not via Depends), so patch
    # the symbol on the route module rather than the service module.
    from skyvern.forge.sdk.routes import agent_protocol

    monkeypatch.setattr(agent_protocol.org_auth_service, "get_current_org", _fake_org)

    return TestClient(shared_route_app(monkeypatch))


class TestParseRangeHeader:
    @pytest.mark.parametrize("header", [None, "", "items=0-99"], ids=["absent", "empty", "other-unit"])
    def test_absent_or_non_bytes_header_returns_none(self, header: str | None) -> None:
        assert _parse_range_header(header, 1000) is None

    def test_full_range(self) -> None:
        assert _parse_range_header("bytes=0-99", 1000) == (0, 99)

    def test_open_ended_range(self) -> None:
        assert _parse_range_header("bytes=500-", 1000) == (500, 999)

    def test_open_ended_range_from_zero(self) -> None:
        assert _parse_range_header("bytes=0-", 1000) == (0, 999)

    def test_suffix_range_last_n_bytes(self) -> None:
        assert _parse_range_header("bytes=-100", 1000) == (900, 999)

    def test_suffix_range_larger_than_content_clamps_to_zero(self) -> None:
        assert _parse_range_header("bytes=-5000", 1000) == (0, 999)

    def test_end_beyond_content_is_clamped(self) -> None:
        assert _parse_range_header("bytes=900-9999", 1000) == (900, 999)

    @pytest.mark.parametrize("header", ["bytes=2000-3000", "bytes=500-100"], ids=["past-eof", "inverted"])
    def test_unsatisfiable_range_returns_sentinel(self, header: str) -> None:
        assert _parse_range_header(header, 1000) == (-1, -1)

    def test_multipart_range_returns_none(self) -> None:
        # Multipart ranges (RFC 7233 §4.1) are valid but we don't implement them.
        assert _parse_range_header("bytes=0-100,200-300", 1000) is None

    def test_malformed_returns_none(self) -> None:
        assert _parse_range_header("bytes=abc", 1000) is None
        assert _parse_range_header("bytes=", 1000) is None
        assert _parse_range_header("bytes=10-abc", 1000) is None

    def test_zero_length_content(self) -> None:
        assert _parse_range_header("bytes=0-0", 0) == (-1, -1)

    def test_suffix_zero_returns_none(self) -> None:
        assert _parse_range_header("bytes=-0", 1000) is None

    def test_negative_position_treated_as_malformed(self) -> None:
        # "0--1" parses to start=0, end=-1; per RFC 7233 §3.1 malformed Range
        # headers must be ignored, not treated as unsatisfiable.
        assert _parse_range_header("bytes=0--1", 1000) is None
        assert _parse_range_header("bytes=-1-100", 1000) is None
        assert _parse_range_header("bytes=+5-100", 1000) is None

    def test_non_ascii_digits_rejected(self) -> None:
        # RFC 5234 byte-pos is ASCII DIGIT only; Unicode decimal digits like
        # Devanagari (० १) pass str.isdigit() but must not be accepted.
        assert _parse_range_header("bytes=०-१", 1000) is None
        assert _parse_range_header("bytes=0-१", 1000) is None
        assert _parse_range_header("bytes=-१", 1000) is None

    def test_case_insensitive_unit(self) -> None:
        # HTTP field tokens are case-insensitive (RFC 7230 §3.2.6).
        assert _parse_range_header("Bytes=0-99", 1000) == (0, 99)
        assert _parse_range_header("BYTES=500-", 1000) == (500, 999)

    def test_leading_whitespace_tolerated(self) -> None:
        assert _parse_range_header("  bytes=0-99", 1000) == (0, 99)


class TestArtifactContentRangeRequests:
    def test_no_range_returns_full_content_with_accept_ranges(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _build_client(monkeypatch)
        response = client.get("/v1/artifacts/a_42/content")

        assert response.status_code == 200
        assert response.content == CONTENT
        assert response.headers["accept-ranges"] == "bytes"
        assert "content-range" not in {k.lower() for k in response.headers}

    def test_range_request_returns_206_partial_content(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _build_client(monkeypatch)
        response = client.get("/v1/artifacts/a_42/content", headers={"Range": "bytes=10-19"})

        assert response.status_code == 206
        assert response.content == CONTENT[10:20]
        assert response.headers["content-range"] == f"bytes 10-19/{len(CONTENT)}"
        assert response.headers["accept-ranges"] == "bytes"

    @pytest.mark.parametrize(("header", "start"), [("bytes=900-", 900), ("bytes=-50", 950)])
    def test_ranges_ending_at_object_boundary(self, monkeypatch: pytest.MonkeyPatch, header: str, start: int) -> None:
        client = _build_client(monkeypatch)
        response = client.get("/v1/artifacts/a_42/content", headers={"Range": header})

        assert response.status_code == 206
        assert response.content == CONTENT[start:]
        assert response.headers["content-range"] == f"bytes {start}-999/{len(CONTENT)}"

    def test_unsatisfiable_range_returns_416(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = _build_client(monkeypatch)
        response = client.get("/v1/artifacts/a_42/content", headers={"Range": "bytes=5000-6000"})

        assert response.status_code == 416
        assert response.headers["content-range"] == f"bytes */{len(CONTENT)}"

    @pytest.mark.parametrize("backend", ["azure", "gcs"])
    @pytest.mark.parametrize(
        ("range_header", "status", "body"),
        [(None, 200, CONTENT), ("bytes=10-19", 206, CONTENT[10:20]), ("bytes=5000-6000", 416, b"")],
    )
    def test_azure_and_gcs_serve_whole_and_range_content(
        self, monkeypatch: pytest.MonkeyPatch, backend: str, range_header: str | None, status: int, body: bytes
    ) -> None:
        client = _build_client(monkeypatch)
        storage = AzureStorage("c", "acct", "a2V5") if backend == "azure" else GcsStorage("b", "project")
        storage.async_client = None  # type: ignore[assignment]  # the route must not reach the provider SDK
        monkeypatch.setattr(forge_app, "STORAGE", storage)
        response = client.get("/v1/artifacts/a_42/content", headers={"Range": range_header} if range_header else {})

        assert (response.status_code, response.content) == (status, body)

    def test_invalid_range_falls_through_to_200(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # Per RFC 7233 §3.1, unparseable Range headers MUST be ignored.
        client = _build_client(monkeypatch)
        response = client.get("/v1/artifacts/a_42/content", headers={"Range": "bytes=garbage"})

        assert response.status_code == 200
        assert response.content == CONTENT
        assert response.headers["accept-ranges"] == "bytes"


STREAM_BUCKET = "artifact-content-route"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "status"),
    [
        ("allowed", 200),
        ("dot-segment", 404),
        ("missing", 404),
        ("deleted", 404),
        ("other-organization", 404),
        ("permission-denied", 403),
        ("signing-unavailable", 503),
    ],
)
async def test_session_fallback_renewal_checks_current_access_and_object_scope(
    monkeypatch: pytest.MonkeyPatch, sqlite_engine: AsyncEngine, scenario: str, status: int
) -> None:
    database = AgentDB(str(sqlite_engine.url), db_engine=sqlite_engine)
    monkeypatch.setattr(forge_app, "DATABASE", database)
    monkeypatch.setattr(settings, "AWS_S3_BUCKET_ARTIFACTS", STREAM_BUCKET)
    monkeypatch.setattr(settings, "SKYVERN_BASE_URL", "http://testserver")
    signing = '{"current_kid":"fixture","keys":{"fixture":{"secret":"fictional-testing-key"}}}'
    monkeypatch.setattr(
        settings, "ARTIFACT_CONTENT_HMAC_KEYRING", None if scenario == "signing-unavailable" else signing
    )

    organization_id = "org_fixture"
    session_id = "pbs_fixture"
    if scenario != "missing":
        async with database.Session() as session:
            session.add(
                PersistentBrowserSessionModel(
                    persistent_browser_session_id=session_id,
                    organization_id=organization_id,
                    deleted_at=datetime.now(UTC).replace(tzinfo=None) if scenario == "deleted" else None,
                )
            )
            await session.commit()

    monkeypatch.setattr(
        forge_app.AGENT_FUNCTION,
        "can_access_browser_session_artifacts",
        AsyncMock(return_value=scenario != "permission-denied"),
    )
    filename = "recording.mp4"
    name_in_key = "folder/../recording.mp4" if scenario == "dot-segment" else filename
    key = f"v1/{settings.ENV}/{organization_id}/browser_sessions/{session_id}/videos/{name_in_key}"
    saved = sign_s3_artifact_fallback_url(
        "http://testserver",
        fallback=S3ArtifactFallback(STREAM_BUCKET, key, organization_id, filename, ArtifactType.RECORDING, session_id),
        keyring=parse_keyring(signing),
        expiry_seconds=-60,
    )
    route_app = shared_route_app(monkeypatch)
    route_app.dependency_overrides[agent_protocol.org_auth_service.get_current_org] = lambda: SimpleNamespace(
        organization_id="org_other" if scenario == "other-organization" else organization_id
    )
    path = urlsplit(saved).path.removesuffix("/content") + "/signed-url"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=route_app), base_url="http://testserver") as client:
        response = await client.get(path)

    assert response.status_code == status
    if status == 200:
        assert response.json()["expires_at"] > int(datetime.now(UTC).timestamp())
        assert urlsplit(response.json()["signed_url"]).path.startswith("/v1/artifacts/s3-session-")
    else:
        assert "signed_url" not in response.json()


@pytest.fixture
def stream_bucket(moto_server: str, no_env_proxy: None) -> Any:  # noqa: F811
    client = boto3.client(
        "s3",
        aws_access_key_id="testing",
        aws_secret_access_key="testing",
        region_name=settings.AWS_REGION,
        endpoint_url=moto_server,
    )
    with contextlib.suppress(client.exceptions.BucketAlreadyOwnedByYou):
        client.create_bucket(Bucket=STREAM_BUCKET)
    return client


@pytest.fixture
def s3_backed_storage(
    monkeypatch: pytest.MonkeyPatch,
    moto_server: str,  # noqa: F811
    stream_bucket: Any,
) -> S3Storage:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.delenv("AWS_SESSION_TOKEN", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    storage = S3Storage(bucket=STREAM_BUCKET, endpoint_url=moto_server)
    monkeypatch.setattr(forge_app, "STORAGE", storage)
    monkeypatch.setattr(forge_app, "ARTIFACT_MANAGER", ArtifactManager())
    return storage


def _store_artifact(
    s3: Any,
    data: bytes,
    *,
    artifact_type: ArtifactType = ArtifactType.DOWNLOAD,
    filename: str = "report.zip",
    bundle_key: str | None = None,
) -> Artifact:
    key = f"objects/{uuid.uuid4().hex}/{filename}"
    s3.put_object(Bucket=STREAM_BUCKET, Key=key, Body=data)
    now = datetime.utcnow()
    return Artifact(
        artifact_id="a_stored",
        artifact_type=artifact_type,
        uri=f"s3://{STREAM_BUCKET}/{key}",
        bundle_key=bundle_key,
        organization_id="org_oss",
        created_at=now,
        modified_at=now,
    )


def _artifact_route_app(monkeypatch: pytest.MonkeyPatch, artifact: Artifact) -> FastAPI:
    async def _fake_org(**_: object) -> SimpleNamespace:
        return SimpleNamespace(organization_id="org_oss")

    artifacts_db = MagicMock()
    artifacts_db.get_artifact_by_id = AsyncMock(return_value=artifact)
    artifacts_db.get_artifact_by_id_no_org = AsyncMock(return_value=artifact)
    monkeypatch.setattr(forge_app.DATABASE, "artifacts", artifacts_db)
    monkeypatch.setattr(agent_protocol.org_auth_service, "get_current_org", _fake_org)
    return shared_route_app(monkeypatch)


def _asgi_get_scope(path: str) -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": b"",
        "headers": [(b"host", b"testserver"), (b"x-api-key", b"synthetic")],
        "client": ("127.0.0.1", 50000),
        "server": ("testserver", 80),
    }


class TestArtifactContentFromS3:
    @pytest.mark.parametrize(
        ("source", "range_header", "status", "body", "content_range"),
        [
            pytest.param("row", None, 200, CONTENT, None, id="full"),
            pytest.param("row", "bytes=10-19", 206, CONTENT[10:20], "bytes 10-19/1000", id="range"),
            pytest.param("row", "bytes=900-", 206, CONTENT[900:], "bytes 900-999/1000", id="open-ended"),
            pytest.param("row", "bytes=-50", 206, CONTENT[-50:], "bytes 950-999/1000", id="suffix"),
            pytest.param("row", "bytes=990-5000", 206, CONTENT[990:], "bytes 990-999/1000", id="end-clamped"),
            pytest.param("row", "bytes=5000-6000", 416, b"", "bytes */1000", id="unsatisfiable"),
            pytest.param("row", "bytes=garbage", 200, CONTENT, None, id="ignored"),
            pytest.param("run-download", None, 200, CONTENT, None, id="cloud-run-fallback"),
            pytest.param(
                "session-download", "bytes=-50", 206, CONTENT[-50:], "bytes 950-999/1000", id="session-download"
            ),
            pytest.param("session-video", "bytes=10-19", 206, CONTENT[10:20], "bytes 10-19/1000", id="session-video"),
            pytest.param("session-video", "bytes=5000-", 416, b"", "bytes */1000", id="session-video-unsatisfiable"),
            pytest.param("session-cell", None, 200, CONTENT, None, id="registered-cell"),
            pytest.param("self-hosted-run-download", None, 200, CONTENT, None, id="self-hosted-keyring-run"),
            pytest.param("self-hosted-session-download", None, 200, CONTENT, None, id="self-hosted-keyring-download"),
            pytest.param("self-hosted-session-video", None, 200, CONTENT, None, id="self-hosted-keyring-video"),
            pytest.param("standalone-run-download", None, 200, CONTENT, None, id="standalone-keyring-run"),
        ],
    )
    def test_plain_object_is_read_in_bounded_chunks_with_unchanged_range_semantics(
        self,
        monkeypatch: pytest.MonkeyPatch,
        s3_backed_storage: S3Storage,
        stream_bucket: Any,
        storage_bodies: SimpleNamespace,
        source: str,
        range_header: str | None,
        status: int,
        body: bytes,
        content_range: str | None,
    ) -> None:
        artifact = _store_artifact(stream_bucket, CONTENT)
        org_auth_dependency = agent_protocol.org_auth_service.get_current_org
        route_app = _artifact_route_app(monkeypatch, artifact)
        with TestClient(route_app, follow_redirects=False) as client:
            url = "/v1/artifacts/a_stored/content"
            cell_mint_path = None
            if source != "row":
                self_hosted = source.startswith("self-hosted-")
                standalone = source.startswith("standalone-")
                source = source.removeprefix("self-hosted-").removeprefix("standalone-")
                is_video = source == "session-video"
                organization_id = "org_oss"
                resource_id = uuid.uuid4().hex
                filename = "clip.mp4" if is_video else "report.pdf"
                run_prefix = f"{DOWNLOAD_FILE_PREFIX}/{settings.ENV}/{organization_id}/wr_{resource_id}"
                session_id = f"pbs_{resource_id}"
                session_prefix = f"v1/{settings.ENV}/{organization_id}/browser_sessions/{session_id}"
                if source == "run-download":
                    key = f"{run_prefix}/{filename}"
                    issue = s3_backed_storage.get_downloaded_files
                    owner_id = f"wr_{resource_id}"
                elif is_video:
                    key = f"{session_prefix}/videos/{filename}"
                    issue = s3_backed_storage.get_shared_recordings_in_browser_session
                    owner_id = session_id
                else:
                    folder = f"cell/{uuid.uuid4()}" if source == "session-cell" else "2026-01-01"
                    key = f"{session_prefix}/downloads/{folder}/{filename}"
                    issue = s3_backed_storage.get_shared_downloaded_files_in_browser_session
                    owner_id = session_id
                stream_bucket.put_object(Bucket=STREAM_BUCKET, Key=key, Body=CONTENT)
                monkeypatch.setattr(settings, "AWS_S3_BUCKET_ARTIFACTS", STREAM_BUCKET)
                monkeypatch.setattr(settings, "AWS_S3_BUCKET_UPLOADS", STREAM_BUCKET)
                monkeypatch.setattr(settings, "INFRA_PROVIDER", "standalone" if standalone else "aws")
                monkeypatch.setattr(settings, "SKYVERN_STORAGE_TYPE", "s3" if self_hosted or standalone else "s3cloud")
                monkeypatch.setattr(settings, "SKYVERN_BASE_URL", "http://testserver")
                signing_config = '{"current_kid":"fixture","keys":{"fixture":{"secret":"fictional-testing-key"}}}'
                monkeypatch.setattr(settings, "ARTIFACT_CONTENT_HMAC_KEYRING", signing_config)
                lookup_failure = AsyncMock(side_effect=RuntimeError("fictional artifact lookup failure"))
                forge_app.DATABASE.artifacts.list_artifacts_for_run_by_type = lookup_failure
                forge_app.DATABASE.artifacts.list_artifacts_for_browser_session_by_type = lookup_failure
                if source == "session-cell":
                    uri = f"s3://{STREAM_BUCKET}/{key}"
                    cell = artifact.model_copy(
                        update={
                            "artifact_id": browser_cell_download_artifact_id(uri),
                            "uri": uri,
                            "browser_session_id": session_id,
                            "download_filename": filename,
                        }
                    )
                    forge_app.DATABASE.artifacts.list_artifacts_for_browser_session_by_type = AsyncMock(
                        side_effect=[
                            RuntimeError("fictional first lookup failure"),
                            [cell],
                            RuntimeError("fictional first lookup failure after row removal"),
                            [],
                        ]
                    )
                    monkeypatch.setattr(
                        forge_app.DATABASE.browser_sessions,
                        "get_persistent_browser_session",
                        AsyncMock(return_value=SimpleNamespace(browser_vendor="skyvern_sandbox")),
                    )
                    forge_app.DATABASE.artifacts.get_artifact_by_id.return_value = cell
                    forge_app.DATABASE.artifacts.get_artifact_by_id_no_org.return_value = cell
                monkeypatch.setattr(
                    forge_app.ARTIFACT_MANAGER, "resolve_artifact_url_expiry_seconds", AsyncMock(return_value=3600)
                )
                assert client.portal is not None
                (file,) = client.portal.call(issue, organization_id, owner_id)
                url = file.url
                parsed = urlsplit(url)
                if self_hosted:
                    assert parsed.hostname == "127.0.0.1"
                    direct = httpx.get(url, trust_env=False)
                    assert direct.status_code == 200 and direct.content == CONTENT
                    return
                assert parsed.netloc == "testserver" and parsed.path.startswith("/v1/artifacts/")
                if source == "session-cell":
                    assert file.artifact_id == cell.artifact_id
                    assert parsed.path == f"/v1/artifacts/{cell.artifact_id}/content"
                    cell_mint_path = parsed.path.removesuffix("/content") + "/signed-url"
                head = client.head(url)
                assert head.status_code == 200 and head.content == b""
                assert head.headers["content-length"] == str(len(CONTENT))
                assert filename in head.headers["content-disposition"]
                assert client.get(f"{url}x").status_code == 403
                if is_video and status == 206:
                    assert client.get(parsed.path).status_code == 403
                    keyring = parse_keyring(signing_config)
                    expired_url = sign_artifact_url("", parsed.path.split("/")[-2], keyring, expiry_seconds=-60)
                    assert client.get(expired_url).status_code == 403
                if source.startswith("session-") and source != "session-cell":
                    monkeypatch.setattr(
                        forge_app.DATABASE.browser_sessions,
                        "get_persistent_browser_session",
                        AsyncMock(return_value=SimpleNamespace()),
                    )
                    mint_path = parsed.path.removesuffix("/content") + "/signed-url"
                    route_app.dependency_overrides[org_auth_dependency] = lambda: SimpleNamespace(
                        organization_id="org_other"
                    )
                    assert client.get(mint_path).status_code == 404
                    route_app.dependency_overrides[org_auth_dependency] = lambda: SimpleNamespace(
                        organization_id=organization_id
                    )
                    refreshed = client.get(mint_path)
                    assert refreshed.status_code == 200
                    url = refreshed.json()["signed_url"]
                if cell_mint_path:
                    route_app.dependency_overrides[org_auth_dependency] = lambda: SimpleNamespace(
                        organization_id=organization_id
                    )
                    assert client.get(cell_mint_path).status_code == 200
            response = client.get(url, headers={"Range": range_header} if range_header else {})
            if cell_mint_path:
                forge_app.DATABASE.artifacts.get_artifact_by_id.return_value = None
                forge_app.DATABASE.artifacts.get_artifact_by_id_no_org.return_value = None
                assert stream_bucket.head_object(Bucket=STREAM_BUCKET, Key=key)["ContentLength"] == len(CONTENT)
                assert client.get(cell_mint_path).status_code == 404
                assert client.get(url).status_code == 404
                assert client.portal.call(issue, organization_id, owner_id) == []

        assert response.status_code == status
        assert response.content == body
        assert response.headers.get("content-range") == content_range
        assert response.headers["content-length"] == str(len(body))
        assert response.headers["accept-ranges"] == "bytes"
        if source == "session-video":
            assert response.headers["content-disposition"].startswith("inline;")
            if status != 416:
                assert response.headers["content-type"] == "video/mp4"
        else:
            assert response.headers["content-disposition"].startswith("attachment;")
        # GiB-sized downloads killed API tasks: no read may be unbounded, and a slice reads only its bytes.
        assert all(amount is not None for amount, _ in storage_bodies.reads)
        assert sum(size for _, size in storage_bodies.reads) == len(body)

    @pytest.mark.parametrize(
        ("kind", "range_header", "auth", "status"),
        [
            pytest.param("bundle-member", None, "org", 200, id="bundle-full"),
            pytest.param("bundle-member", "bytes=5-14", "org", 206, id="bundle-member-range"),
            pytest.param("bundle-member", "bytes=5000-", "org", 416, id="bundle-member-unsatisfiable"),
            pytest.param("bundle-member", "bytes=5-14", "signature", 206, id="bundle-valid-signature"),
            pytest.param("bundle-member", None, "invalid-signature", 403, id="bundle-invalid-signature"),
            pytest.param("compressed-har", "bytes=5-14", "org", 206, id="legacy-har-member-coordinates"),
        ],
    )
    def test_decoded_artifacts_keep_member_coordinate_ranges_and_auth(
        self,
        monkeypatch: pytest.MonkeyPatch,
        s3_backed_storage: S3Storage,
        stream_bucket: Any,
        storage_bodies: SimpleNamespace,
        kind: str,
        range_header: str | None,
        auth: str,
        status: int,
    ) -> None:
        if kind == "bundle-member":
            served = b"<html><body>bundled member page</body></html>"
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("scrape.html", served)
                zf.writestr("other.txt", b"another member")
            artifact = _store_artifact(
                stream_bucket,
                archive.getvalue(),
                artifact_type=ArtifactType.HTML_SCRAPE,
                filename="step_archive.zip",
                bundle_key="scrape.html",
            )
        else:
            served = b'{"log": {"version": "1.2", "entries": []}}' * 20
            artifact = _store_artifact(
                stream_bucket,
                zstd.ZstdCompressor(level=3).compress(served),
                artifact_type=ArtifactType.HAR,
                filename="network.har.zst",
            )

        url = "/v1/artifacts/a_stored/content"
        if auth != "org":
            keyring = json.dumps({"current_kid": "test", "keys": {"test": {"secret": "fixture-only" * 4}}})
            monkeypatch.setattr(settings, "ARTIFACT_CONTENT_HMAC_KEYRING", keyring)
            url = sign_artifact_url("", artifact.artifact_id, parse_keyring(keyring))
            if auth == "invalid-signature":
                url += "x"

        with TestClient(_artifact_route_app(monkeypatch, artifact)) as client:
            response = client.get(url, headers={"Range": range_header} if range_header else {})

        assert response.status_code == status
        if status == 200:
            assert response.content == served
        elif status == 206:
            assert response.content == served[5:15]
            assert response.headers["content-range"] == f"bytes 5-14/{len(served)}"
        elif status == 416:
            assert response.content == b""
            assert response.headers["content-range"] == f"bytes */{len(served)}"
        else:
            assert not storage_bodies.reads and storage_bodies.closes == 0

    def test_range_read_of_an_object_replaced_after_sizing_serves_one_version(
        self,
        monkeypatch: pytest.MonkeyPatch,
        s3_backed_storage: S3Storage,
        stream_bucket: Any,
    ) -> None:
        artifact = _store_artifact(stream_bucket, CONTENT)
        replacement = b"abcdefghij" * 300
        sized_versions: list[Any] = []
        stat_artifact = s3_backed_storage.stat_artifact

        async def stat_then_replace(stored: Artifact) -> Any:
            version = await stat_artifact(stored)
            if not sized_versions:
                key = stored.uri.removeprefix(f"s3://{STREAM_BUCKET}/")
                stream_bucket.put_object(Bucket=STREAM_BUCKET, Key=key, Body=replacement)
            sized_versions.append(version)
            return version

        monkeypatch.setattr(s3_backed_storage, "stat_artifact", stat_then_replace)
        with TestClient(_artifact_route_app(monkeypatch, artifact)) as client:
            response = client.get("/v1/artifacts/a_stored/content", headers={"Range": "bytes=0-9"})

        assert response.status_code == 206
        assert response.content == replacement[:10]
        assert response.headers["content-range"] == f"bytes 0-9/{len(replacement)}"
        assert [version.size for version in sized_versions] == [len(CONTENT), len(replacement)]

    @pytest.mark.asyncio
    async def test_client_disconnect_stops_reading_and_closes_the_storage_body(
        self,
        monkeypatch: pytest.MonkeyPatch,
        s3_backed_storage: S3Storage,
        stream_bucket: Any,
        storage_bodies: SimpleNamespace,
    ) -> None:
        large = bytes(range(256)) * 32 * 1024  # 8 MiB
        fastapi_app = _artifact_route_app(monkeypatch, _store_artifact(stream_bucket, large))
        first_body_sent = asyncio.Event()
        sent: list[dict[str, Any]] = []
        request_delivered = False

        async def receive() -> dict[str, Any]:
            nonlocal request_delivered
            if not request_delivered:
                request_delivered = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await first_body_sent.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, Any]) -> None:
            sent.append(message)
            if message["type"] == "http.response.body" and message.get("body"):
                first_body_sent.set()
            # A served send is an await point (BaseHTTPMiddleware passes each message through a memory stream).
            # Without one, anyio skips delivering the disconnect's cancellation while every local S3 read is complete.
            await asyncio.sleep(0)

        await fastapi_app(_asgi_get_scope("/v1/artifacts/a_stored/content"), receive, send)

        assert sent[0]["status"] == 200
        assert 0 < sum(len(message.get("body", b"")) for message in sent[1:]) < len(large)
        assert sum(size for _, size in storage_bodies.reads) < len(large)
        assert storage_bodies.closes == 1
        assert all(shared.leases == 0 for shared in s3_backed_storage.async_client._shared_s3_clients.values())

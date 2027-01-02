import base64
import hashlib
import os
import uuid
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import parse_qs, urlparse

import azure.core.exceptions as azure_exceptions
import pytest
from azure.core import MatchConditions
from structlog.testing import capture_logs

import skyvern.forge.sdk.artifact.storage.azure as azure_module
import skyvern.forge.sdk.artifact.storage.base as base_module
from skyvern.config import settings
from skyvern.exceptions import DownloadSaveIncompleteError
from skyvern.forge.sdk.api.azure import StandardBlobTier
from skyvern.forge.sdk.api.real_azure import RealAsyncAzureStorageClient
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
from skyvern.forge.sdk.artifact.storage.azure import AzureStorage
from skyvern.forge.sdk.artifact.storage.base import SENSITIVE_SHARE_URL_EXPIRY_HOURS, DownloadParts
from skyvern.forge.sdk.artifact.storage.recording_test_helpers import fake_prepared_recording
from skyvern.forge.sdk.artifact.utils import browser_cell_download_artifact_id
from skyvern.forge.sdk.workflow.context_manager import WorkflowContextManager
from skyvern.forge.sdk.workflow.service import WorkflowService
from tests.unit.conftest import FakeWorkflowRunAttemptsRepository
from tests.unit.helpers import PINNED_READ_CASES, make_pdf, unique_stored_pdf_ids

# Test constants
TEST_CONTAINER = "test-azure-container"
TEST_ORGANIZATION_ID = "test-org-123"
TEST_BROWSER_SESSION_ID = "bs_test_123"


class AzureStorageForTests(AzureStorage):
    """Test subclass that overrides org-specific methods and bypasses client init."""

    async_client: Any  # Allow mock attribute access

    def __init__(self, container: str) -> None:
        # Don't call super().__init__ to avoid creating real RealAsyncAzureStorageClient
        self.container = container
        self.async_client = AsyncMock()

    async def _get_storage_tier_for_org(self, organization_id: str) -> StandardBlobTier:
        return StandardBlobTier.HOT

    async def _get_tags_for_org(self, organization_id: str) -> dict[str, str]:
        return {"test": "tag"}


@pytest.fixture
def azure_storage() -> AzureStorageForTests:
    """Create AzureStorage with mocked async_client."""
    return AzureStorageForTests(container=TEST_CONTAINER)


@pytest.fixture(autouse=True)
def mock_browser_session_artifact_create(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub out the DB-side artifact-row inserts for browser-session files.

    Mirrors the s3 storage test fixture — see SKY-8861 follow-up. Patches
    the module-level ``app`` reference in ``azure.py`` because the forge
    app isn't initialized in these storage-only tests. Covers both
    download and recording artifact creators.
    """

    fake_app = MagicMock()
    fake_app.ARTIFACT_MANAGER.create_browser_session_download_artifact = AsyncMock(return_value="a_test")
    fake_app.ARTIFACT_MANAGER.create_browser_session_recording_artifact = AsyncMock(return_value="a_test")
    fake_app.ARTIFACT_MANAGER.create_download_artifact = AsyncMock(return_value="a_test")
    fake_app.WORKFLOW_CONTEXT_MANAGER = WorkflowContextManager()
    fake_app.DATABASE.workflow_run_attempts = FakeWorkflowRunAttemptsRepository()
    monkeypatch.setattr(azure_module, "app", fake_app)


@pytest.mark.asyncio
class TestAzureStorageBrowserSessionFiles:
    """Test AzureStorage browser session file methods."""

    async def test_sync_browser_session_file_with_date(
        self, azure_storage: AzureStorageForTests, tmp_path: Path
    ) -> None:
        """Test syncing a file with date in path (videos/har)."""
        test_file = tmp_path / "recording.webm"
        test_file.write_bytes(b"fake video data")
        prepared_file = tmp_path / "recording.mp4"
        prepared_file.write_bytes(b"fake mp4 data")

        with patch(
            "skyvern.forge.sdk.artifact.storage.azure.prepare_recording_for_upload",
            lambda path: fake_prepared_recording(path, str(prepared_file)),
        ):
            with patch("skyvern.forge.sdk.artifact.storage.azure.sync_run_recording_clips", new=AsyncMock()):
                uri = await azure_storage.sync_browser_session_file(
                    organization_id=TEST_ORGANIZATION_ID,
                    browser_session_id=TEST_BROWSER_SESSION_ID,
                    artifact_type="videos",
                    local_file_path=str(test_file),
                    remote_path="recording.webm",
                    date="2025-01-15",
                )

        expected_uri = f"azure://{TEST_CONTAINER}/v1/{settings.ENV}/{TEST_ORGANIZATION_ID}/browser_sessions/{TEST_BROWSER_SESSION_ID}/videos/2025-01-15/recording.mp4"
        assert uri == expected_uri
        azure_storage.async_client.upload_file_from_path.assert_called_once_with(
            expected_uri, str(prepared_file), tier=StandardBlobTier.HOT, tags={"test": "tag"}
        )

    async def test_sync_browser_session_file_without_date(
        self, azure_storage: AzureStorageForTests, tmp_path: Path
    ) -> None:
        """Test syncing a file without date (downloads category)."""
        test_file = tmp_path / "document.pdf"
        test_file.write_bytes(b"fake download data")

        uri = await azure_storage.sync_browser_session_file(
            organization_id=TEST_ORGANIZATION_ID,
            browser_session_id=TEST_BROWSER_SESSION_ID,
            artifact_type="downloads",
            local_file_path=str(test_file),
            remote_path="document.pdf",
            date=None,
        )

        expected_uri = f"azure://{TEST_CONTAINER}/v1/{settings.ENV}/{TEST_ORGANIZATION_ID}/browser_sessions/{TEST_BROWSER_SESSION_ID}/downloads/document.pdf"
        assert uri == expected_uri

    async def test_browser_session_file_exists_returns_true(self, azure_storage: AzureStorageForTests) -> None:
        """Test browser_session_file_exists returns True when file exists."""
        azure_storage.async_client.get_object_info.return_value = {"LastModified": "2025-01-15"}

        exists = await azure_storage.browser_session_file_exists(
            organization_id=TEST_ORGANIZATION_ID,
            browser_session_id=TEST_BROWSER_SESSION_ID,
            artifact_type="videos",
            remote_path="exists.webm",
            date="2025-01-15",
        )

        assert exists is True

    async def test_browser_session_file_exists_returns_false_on_exception(
        self, azure_storage: AzureStorageForTests
    ) -> None:
        """Test browser_session_file_exists returns False when exception is raised."""
        azure_storage.async_client.get_object_info.side_effect = Exception("Not found")

        exists = await azure_storage.browser_session_file_exists(
            organization_id=TEST_ORGANIZATION_ID,
            browser_session_id=TEST_BROWSER_SESSION_ID,
            artifact_type="videos",
            remote_path="nonexistent.webm",
            date="2025-01-15",
        )

        assert exists is False

    async def test_delete_browser_session_file(self, azure_storage: AzureStorageForTests) -> None:
        """Test deleting a browser session file."""
        await azure_storage.delete_browser_session_file(
            organization_id=TEST_ORGANIZATION_ID,
            browser_session_id=TEST_BROWSER_SESSION_ID,
            artifact_type="videos",
            remote_path="to_delete.webm",
            date="2025-01-15",
        )

        expected_uri = f"azure://{TEST_CONTAINER}/v1/{settings.ENV}/{TEST_ORGANIZATION_ID}/browser_sessions/{TEST_BROWSER_SESSION_ID}/videos/2025-01-15/to_delete.webm"
        azure_storage.async_client.delete_file.assert_called_once_with(expected_uri)

    async def test_file_exists_returns_true(self, azure_storage: AzureStorageForTests) -> None:
        """Test file_exists returns True when file exists."""
        azure_storage.async_client.get_object_info.return_value = {"LastModified": "2025-01-15"}
        uri = f"azure://{TEST_CONTAINER}/test/file.txt"

        exists = await azure_storage.file_exists(uri)

        assert exists is True

    async def test_file_exists_returns_false_on_exception(self, azure_storage: AzureStorageForTests) -> None:
        """Test file_exists returns False when exception is raised (404)."""
        azure_storage.async_client.get_object_info.side_effect = Exception("Not found")
        uri = f"azure://{TEST_CONTAINER}/nonexistent/file.txt"

        exists = await azure_storage.file_exists(uri)

        assert exists is False

    async def test_assert_managed_file_access_accepts_org_scoped_uploads(
        self, azure_storage: AzureStorageForTests
    ) -> None:
        legacy_uri = (
            f"azure://{settings.AZURE_STORAGE_CONTAINER_UPLOADS}/{settings.ENV}/{TEST_ORGANIZATION_ID}/file.pdf"
        )
        downloads_uri = (
            f"azure://{settings.AZURE_STORAGE_CONTAINER_UPLOADS}/"
            f"downloads/{settings.ENV}/{TEST_ORGANIZATION_ID}/wr_123/file.pdf"
        )

        azure_storage.assert_managed_file_access(legacy_uri, TEST_ORGANIZATION_ID)
        azure_storage.assert_managed_file_access(downloads_uri, TEST_ORGANIZATION_ID)

    async def test_assert_managed_file_access_accepts_artifact_container(
        self, azure_storage: AzureStorageForTests
    ) -> None:
        artifact_uri = (
            f"azure://{settings.AZURE_STORAGE_CONTAINER_ARTIFACTS}/v1/{settings.ENV}/{TEST_ORGANIZATION_ID}/"
            "workflow_runs/wr_123/wrb_456/2026-03-23T17:57:58.370827_a_789_pdf.pdf"
        )
        azure_storage.assert_managed_file_access(artifact_uri, TEST_ORGANIZATION_ID)

    async def test_assert_managed_file_access_rejects_other_org(self, azure_storage: AzureStorageForTests) -> None:
        uri = f"azure://{settings.AZURE_STORAGE_CONTAINER_UPLOADS}/{settings.ENV}/o_other/file.pdf"
        with pytest.raises(PermissionError, match="No permission to access storage URI"):
            azure_storage.assert_managed_file_access(uri, TEST_ORGANIZATION_ID)

    async def test_assert_managed_file_access_rejects_other_org_artifact_container(
        self, azure_storage: AzureStorageForTests
    ) -> None:
        uri = (
            f"azure://{settings.AZURE_STORAGE_CONTAINER_ARTIFACTS}/v1/{settings.ENV}/o_other/"
            "workflow_runs/wr_123/wrb_456/artifact.pdf"
        )
        with pytest.raises(PermissionError, match="No permission to access storage URI"):
            azure_storage.assert_managed_file_access(uri, TEST_ORGANIZATION_ID)

    @pytest.mark.parametrize(
        ("stored", "name"),
        [(b"uploaded file content", "file.pdf"), (None, "nonexistent/file.txt")],
    )
    async def test_download_managed_file(
        self, azure_storage: AzureStorageForTests, stored: bytes | None, name: str
    ) -> None:
        """A managed file is returned as stored, and a non-existent one comes back as None."""
        azure_storage.async_client.download_file.return_value = stored
        uri = f"azure://{settings.AZURE_STORAGE_CONTAINER_UPLOADS}/{settings.ENV}/{TEST_ORGANIZATION_ID}/{name}"

        downloaded = await azure_storage.download_managed_file(uri, TEST_ORGANIZATION_ID)

        assert downloaded == stored
        azure_storage.async_client.download_file.assert_called_once_with(uri, log_exception=False)

    async def test_download_managed_file_rejects_other_org(self, azure_storage: AzureStorageForTests) -> None:
        uri = f"azure://{settings.AZURE_STORAGE_CONTAINER_UPLOADS}/{settings.ENV}/o_other/file.pdf"

        with pytest.raises(PermissionError, match="No permission to access storage URI"):
            await azure_storage.download_managed_file(uri, TEST_ORGANIZATION_ID)
        with pytest.raises(PermissionError, match="No permission to access storage URI"):
            await azure_storage.read_managed_file_head(uri, TEST_ORGANIZATION_ID, 64)
        with pytest.raises(PermissionError, match="No permission to access storage URI"):
            await azure_storage.presign_managed_file(
                uri, TEST_ORGANIZATION_ID, expiry_seconds=60, inline_content_type="image/png"
            )

    async def test_storage_type_property(self, azure_storage: AzureStorageForTests) -> None:
        """Test storage_type returns 'azure'."""
        assert azure_storage.storage_type == "azure"


class TestAzureStorageBuildUri:
    """Test Azure URI building methods."""

    @pytest.mark.parametrize(
        ("artifact_type", "remote_path", "date", "tail"),
        [
            ("videos", "file.webm", "2025-01-15", "videos/2025-01-15/file.webm"),
            ("downloads", "file.pdf", None, "downloads/file.pdf"),
        ],
    )
    def test_build_browser_session_uri(
        self,
        azure_storage: AzureStorageForTests,
        artifact_type: str,
        remote_path: str,
        date: str | None,
        tail: str,
    ) -> None:
        """The URI has a date segment only when a date is given."""
        uri = azure_storage._build_browser_session_uri(
            organization_id=TEST_ORGANIZATION_ID,
            browser_session_id=TEST_BROWSER_SESSION_ID,
            artifact_type=artifact_type,
            remote_path=remote_path,
            date=date,
        )

        prefix = f"azure://{TEST_CONTAINER}/v1/{settings.ENV}/{TEST_ORGANIZATION_ID}/browser_sessions/{TEST_BROWSER_SESSION_ID}"
        assert uri == f"{prefix}/{tail}"


@pytest.mark.asyncio
async def test_get_downloaded_files_legacy_listing_attributes_and_scopes_attempt_files(
    azure_storage: AzureStorageForTests, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = "wr_retry"
    attempt_one_modified_at = datetime(2026, 9, 7, 11, 0, tzinfo=UTC)
    attempt_two_started_at = datetime(2026, 9, 7, 12, 0, tzinfo=UTC)
    blob_modified_at = datetime(2026, 9, 7, 12, 1, tzinfo=UTC)
    old_key = f"downloads/local/{settings.ENV}/{TEST_ORGANIZATION_ID}/{run_id}/old.pdf"
    current_key = f"downloads/local/{settings.ENV}/{TEST_ORGANIZATION_ID}/{run_id}/current.pdf"
    old_uri = f"azure://{settings.AZURE_STORAGE_CONTAINER_UPLOADS}/{old_key}"
    old_artifact = Artifact(
        artifact_id="a_old",
        artifact_type=ArtifactType.DOWNLOAD,
        uri=old_uri,
        organization_id=TEST_ORGANIZATION_ID,
        run_id=run_id,
        workflow_run_id=run_id,
        created_at=attempt_one_modified_at,
        modified_at=attempt_one_modified_at,
    )

    async def get_object_info(uri: str) -> dict[str, Any]:
        return {
            "Metadata": {"sha256_checksum": f"sha-{uri.rsplit('/', 1)[-1]}"},
            "ContentLength": 10,
            "LastModified": blob_modified_at,
        }

    azure_storage.async_client.list_files = AsyncMock(return_value=[old_key, current_key])
    azure_storage.async_client.get_object_info = AsyncMock(side_effect=get_object_info)
    azure_storage.async_client.create_sas_urls = AsyncMock(
        side_effect=lambda uris, **_: [f"https://signed.test/{uri.rsplit('/', 1)[-1]}" for uri in uris]
    )
    cell_uri = (
        f"azure://{settings.AZURE_STORAGE_CONTAINER_ARTIFACTS}/v1/{settings.ENV}/{TEST_ORGANIZATION_ID}"
        f"/browser_sessions/{TEST_BROWSER_SESSION_ID}/downloads/cell/{uuid.UUID(int=7)}/report.pdf"
    )
    cell_artifact = Artifact(
        artifact_id=browser_cell_download_artifact_id(cell_uri),
        artifact_type=ArtifactType.DOWNLOAD,
        uri=cell_uri,
        organization_id=TEST_ORGANIZATION_ID,
        run_id=run_id,
        workflow_run_id=run_id,
        browser_session_id=TEST_BROWSER_SESSION_ID,
        download_filename="named-report.pdf",
        created_at=attempt_one_modified_at,
        modified_at=attempt_one_modified_at,
    )
    rows = AsyncMock(return_value=[old_artifact, cell_artifact])
    monkeypatch.setattr(
        "skyvern.forge.sdk.artifact.storage.azure.app.DATABASE.artifacts.list_artifacts_for_run_by_type", rows
    )

    with patch.object(settings, "ARTIFACT_CONTENT_HMAC_KEYRING", None):
        files = await azure_storage.get_downloaded_files(TEST_ORGANIZATION_ID, run_id)

    assert len(files) == 3
    cell_file, old_file, current_file = files
    assert (cell_file.artifact_id, cell_file.filename) == (cell_artifact.artifact_id, "named-report.pdf")
    assert cell_file.url == "https://signed.test/report.pdf"
    assert old_file.artifact_id == "a_old"
    assert old_file.modified_at == attempt_one_modified_at
    assert current_file.artifact_id is None
    assert current_file.modified_at == blob_modified_at
    rows.assert_awaited_once_with(
        run_id=run_id,
        organization_id=TEST_ORGANIZATION_ID,
        artifact_type=ArtifactType.DOWNLOAD,
    )

    scoped = WorkflowService()._filter_downloaded_files_to_attempt(
        files,
        attempt_rows=[SimpleNamespace(attempt_number=2, started_at=attempt_two_started_at)],
        attempt_number=2,
        artifact_ids=set(),
    )
    assert [file_info.filename for file_info in scoped] == ["current.pdf"]


AZURE_CONTENT_TYPE_TEST_CASES = [
    # (filename, expected_content_type, artifact_type, date)
    ("video.webm", "video/webm", "videos", "2025-01-15"),
    ("data.json", "application/json", "har", "2025-01-15"),
    ("network.har", "application/json", "har", "2025-01-15"),
    ("screenshot.png", "image/png", "downloads", None),
    ("output.txt", "text/plain", "downloads", None),
    ("debug.log", "text/plain", "downloads", None),
]


@pytest.mark.asyncio
class TestAzureStorageContentType:
    """Test Azure Storage content type guessing.

    Tests at two levels:
    1. High-level: sync_browser_session_file interface with artifact_type/date
    2. Low-level: RealAsyncAzureStorageClient to verify ContentSettings is passed
    """

    @pytest.mark.parametrize("filename,expected_content_type,artifact_type,date", AZURE_CONTENT_TYPE_TEST_CASES)
    async def test_content_type_guessing(
        self,
        tmp_path: Path,
        filename: str,
        expected_content_type: str,
        artifact_type: str,
        date: str | None,
    ) -> None:
        """Test that RealAsyncAzureStorageClient sets correct content type based on extension."""
        test_file = tmp_path / filename
        test_file.write_bytes(b"test content")

        with patch.object(RealAsyncAzureStorageClient, "_get_blob_service_client") as mock_get_client:
            mock_container_client = MagicMock()
            mock_container_client.upload_blob = AsyncMock()
            mock_container_client.exists = AsyncMock(return_value=True)
            mock_blob_service = MagicMock()
            mock_blob_service.get_container_client.return_value = mock_container_client
            mock_get_client.return_value = mock_blob_service

            client = RealAsyncAzureStorageClient(account_name="test", account_key="testkey")
            client._verified_containers.add("test-container")

            await client.upload_file_from_path(
                uri=f"azure://test-container/path/{filename}",
                file_path=str(test_file),
            )

            call_kwargs = mock_container_client.upload_blob.call_args.kwargs
            assert call_kwargs["content_settings"] is not None
            assert call_kwargs["content_settings"].content_type == expected_content_type


def make_artifact(uri: str, artifact_type: ArtifactType = ArtifactType.SCREENSHOT) -> Artifact:
    return Artifact(
        artifact_id="a_1",
        artifact_type=artifact_type,
        uri=uri,
        organization_id=TEST_ORGANIZATION_ID,
        created_at=datetime.utcnow(),
        modified_at=datetime.utcnow(),
    )


@pytest.mark.asyncio
class TestAzureShareLinkSensitiveCap:
    """Sensitive artifact types get hour-capped SAS URLs (SKY-12527)."""

    async def test_share_links_route_sensitive_types_to_capped_expiry(
        self, azure_storage: AzureStorageForTests
    ) -> None:
        recording = make_artifact(f"azure://{TEST_CONTAINER}/rec.webm", artifact_type=ArtifactType.RECORDING)
        download = make_artifact(f"azure://{TEST_CONTAINER}/file.pdf", artifact_type=ArtifactType.DOWNLOAD)

        async def fake_sas(
            uris: list[str], expiry_seconds: int = 86400, attachment_filenames: list[str | None] | None = None
        ) -> list[str]:
            suffix = "&attachment" if attachment_filenames is not None else ""
            return [f"{uri}?s={expiry_seconds}{suffix}" for uri in uris]

        azure_storage.async_client.create_sas_urls = AsyncMock(side_effect=fake_sas)
        urls = await azure_storage.get_share_links([recording, download])
        assert urls == [
            f"{recording.uri}?s={SENSITIVE_SHARE_URL_EXPIRY_HOURS * 3600}",
            f"{download.uri}?s=86400&attachment",
        ]


@pytest.mark.asyncio
async def test_download_sas_urls_sign_an_octet_stream_attachment() -> None:
    client = RealAsyncAzureStorageClient(account_name="acct", account_key=base64.b64encode(b"k" * 32).decode())

    forced = await client.create_sas_urls(["azure://c/dir/page #1.html"], attachment_filenames=[None])
    inline = await client.create_sas_urls(["azure://c/dir/shot.png"])

    assert forced is not None and inline is not None
    assert urlparse(forced[0]).path == "/c/dir/page%20%231.html"
    query = parse_qs(urlparse(forced[0]).query)
    assert query["rscd"] == ["attachment; filename=\"page #1.html\"; filename*=UTF-8''page%20%231.html"]
    assert query["rsct"] == ["application/octet-stream"]
    assert "rscd" not in parse_qs(urlparse(inline[0]).query)


@pytest.mark.asyncio
async def test_a_managed_file_sas_expires_at_the_exact_lifetime_under_an_hour(
    azure_storage: AzureStorageForTests,
) -> None:
    azure_storage.async_client = RealAsyncAzureStorageClient(
        account_name="acct", account_key=base64.b64encode(b"k" * 32).decode()
    )
    uri = f"azure://{settings.AZURE_STORAGE_CONTAINER_UPLOADS}/{settings.ENV}/{TEST_ORGANIZATION_ID}/doc/shot.png"

    before = datetime.now(UTC).replace(microsecond=0)
    url = await azure_storage.presign_managed_file(
        uri, TEST_ORGANIZATION_ID, expiry_seconds=1799, inline_content_type="image/png"
    )
    after = datetime.now(UTC)

    assert url is not None
    expiry = datetime.strptime(parse_qs(urlparse(url).query)["se"][0], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert before + timedelta(seconds=1799) <= expiry <= after + timedelta(seconds=1799)


@pytest.mark.asyncio
async def test_save_downloaded_files_partial_upload_failure_raises_after_saving_the_rest(
    azure_storage: AzureStorageForTests, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "downloads" / "wr_partial"
    run_dir.mkdir(parents=True)
    (run_dir / "a.pdf").write_bytes(b"first")
    (run_dir / "b.pdf").write_bytes(b"second")
    monkeypatch.setattr("skyvern.forge.sdk.api.files.settings.DOWNLOAD_PATH", str(tmp_path / "downloads"))

    uploaded: list[str] = []

    async def _upload(*, uri: str, file_path: str, **kwargs: object) -> None:
        if uri.endswith("/a.pdf"):
            raise RuntimeError("transient 503")
        uploaded.append(uri)

    monkeypatch.setattr(azure_storage.async_client, "upload_file_from_path", _upload)

    monkeypatch.setattr(base_module.app.DATABASE.workflow_runs, "get_workflow_run", AsyncMock(return_value=None))

    with pytest.raises(DownloadSaveIncompleteError) as raised:
        await azure_storage.save_downloaded_files(organization_id=TEST_ORGANIZATION_ID, run_id="wr_partial")

    assert raised.value.skipped_files == ["a.pdf"]
    assert [uri.rsplit("/", 1)[-1] for uri in uploaded] == ["b.pdf"]


@pytest.mark.asyncio
async def test_save_downloaded_files_retry_skips_stale_files_and_versions_fresh_redownloads(
    azure_storage: AzureStorageForTests, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_id = "wr_retry"
    run_dir = tmp_path / "downloads" / run_id
    run_dir.mkdir(parents=True)
    stale_file = run_dir / "only-attempt-1.pdf"
    fresh_file = run_dir / "report.pdf"
    stale_file.write_bytes(b"same bytes")
    fresh_file.write_bytes(b"same bytes")
    monkeypatch.setattr("skyvern.forge.sdk.api.files.settings.DOWNLOAD_PATH", str(tmp_path / "downloads"))

    attempt_started_at = datetime.now(UTC) - timedelta(seconds=1)
    os.utime(stale_file, (attempt_started_at.timestamp() - 60, attempt_started_at.timestamp() - 60))
    os.utime(fresh_file, (attempt_started_at.timestamp() + 1, attempt_started_at.timestamp() + 1))
    checksum = hashlib.sha256(b"same bytes").hexdigest()
    base_uri = (
        f"azure://{settings.AZURE_STORAGE_CONTAINER_UPLOADS}/downloads/{settings.ENV}/{TEST_ORGANIZATION_ID}/{run_id}"
    )
    rows = [
        make_artifact(f"{base_uri}/{stale_file.name}", artifact_type=ArtifactType.DOWNLOAD).model_copy(
            update={"checksum": checksum, "modified_at": attempt_started_at - timedelta(seconds=60)}
        ),
        make_artifact(f"{base_uri}/{fresh_file.name}", artifact_type=ArtifactType.DOWNLOAD).model_copy(
            update={"checksum": checksum, "modified_at": attempt_started_at - timedelta(seconds=60)}
        ),
    ]

    async def _list_rows(**kwargs: object) -> list[Artifact]:
        return rows

    async def _save_row(*, uri: str, **kwargs: object) -> str:
        for row_index, row in enumerate(rows):
            if row.uri == uri:
                rows[row_index] = row.model_copy(update={"modified_at": datetime.now(UTC)})
                return row.artifact_id
        rows.append(
            make_artifact(uri, artifact_type=ArtifactType.DOWNLOAD).model_copy(
                update={"artifact_id": "a_retry", "modified_at": datetime.now(UTC)}
            )
        )
        return rows[-1].artifact_id

    attempts_repository = FakeWorkflowRunAttemptsRepository(
        [SimpleNamespace(attempt_number=2, started_at=attempt_started_at)]
    )
    monkeypatch.setattr(azure_storage.async_client, "upload_file_from_path", AsyncMock())
    monkeypatch.setattr(
        azure_module,
        "app",
        fake_app := SimpleNamespace(
            ARTIFACT_MANAGER=SimpleNamespace(create_download_artifact=AsyncMock(side_effect=_save_row)),
            WORKFLOW_CONTEXT_MANAGER=WorkflowContextManager(),
            DATABASE=SimpleNamespace(
                artifacts=SimpleNamespace(list_artifacts_for_run_by_type=_list_rows),
                workflow_run_attempts=attempts_repository,
                workflow_runs=SimpleNamespace(get_workflow_run=AsyncMock(return_value=None)),
            ),
        ),
    )
    monkeypatch.setattr(base_module, "app", fake_app)

    await azure_storage.save_downloaded_files(organization_id=TEST_ORGANIZATION_ID, run_id=run_id)

    assert attempts_repository.requested_workflow_run_ids == [run_id]
    assert azure_storage.async_client.upload_file_from_path.await_args.kwargs["uri"] == (
        f"{base_uri}/attempts/2/{fresh_file.name}"
    )
    assert len(rows) == 3
    assert all(row.modified_at < attempt_started_at for row in rows[:2])
    registered = [
        call.kwargs["filename"] for call in azure_module.app.ARTIFACT_MANAGER.create_download_artifact.await_args_list
    ]
    assert registered == [fresh_file.name]
    attempt_two_listing = [row.uri.rsplit("/", 1)[-1] for row in rows if row.modified_at >= attempt_started_at]
    assert attempt_two_listing == [fresh_file.name]


class _AzureBlobs:
    """azure-storage-blob fake: blob properties, and chunked downloads that fail once the ETag no longer matches."""

    def __init__(self, contents: list[bytes]) -> None:
        self.blobs = {f"o_1/a_{i}.pdf": (data, f"etag-{i}") for i, data in enumerate(contents)}
        self.replaced_after_stat: set[str] = set()

    def get_container_client(self, _container: str) -> SimpleNamespace:
        return SimpleNamespace(get_blob_client=self._blob)

    def _blob(self, path: str) -> SimpleNamespace:
        async def get_blob_properties() -> SimpleNamespace:
            data, etag = self.blobs[path]
            if path in self.replaced_after_stat:
                self.blobs[path] = (data, etag + "-new")
            return SimpleNamespace(size=len(data), etag=etag, content_settings=None, last_modified=None, metadata={})

        async def download_blob(*, etag: str, match_condition: Any) -> SimpleNamespace:
            data, current = self.blobs[path]
            if etag != current:
                raise azure_exceptions.ResourceModifiedError("The condition specified was not met.")

            async def chunks() -> Any:
                for start in range(0, len(data), 100):
                    yield data[start : start + 100]

            return SimpleNamespace(size=len(data), chunks=chunks)

        return SimpleNamespace(get_blob_properties=get_blob_properties, download_blob=download_blob)


@pytest.mark.parametrize("case, expected", PINNED_READ_CASES)
@pytest.mark.asyncio
async def test_azure_downloads_list_each_pdf_content_once_only_from_etag_pinned_reads(
    monkeypatch: pytest.MonkeyPatch, case: str, expected: list[str]
) -> None:
    pdf = make_pdf("Invoice 1001")
    blobs = _AzureBlobs([pdf, make_pdf("Invoice 1002") if case == "differs" else pdf, make_pdf("Statement 2002")])
    if case == "replaced":
        blobs.replaced_after_stat.add("o_1/a_1.pdf")
    elif case == "missing":
        del blobs.blobs["o_1/a_1.pdf"]
    elif case == "oversize":
        monkeypatch.setattr(settings, "BROWSER_DOWNLOAD_MAX_FILE_SIZE_BYTES", len(pdf) - 1)
    storage = AzureStorageForTests(container=TEST_CONTAINER)
    storage.async_client = RealAsyncAzureStorageClient(
        account_name="acct", account_key=base64.b64encode(b"k" * 32).decode()
    )
    monkeypatch.setattr(storage.async_client, "_get_blob_service_client", lambda: blobs)
    claimed = [pdf, pdf, make_pdf("Statement 2002")]

    assert await unique_stored_pdf_ids(monkeypatch, storage, "azure://c/o_1", claimed) == expected


class _BlobsThatRefuseOverwrite:
    """azure-storage-blob fake with if-absent writes: a second write to a path raises ResourceExistsError."""

    def __init__(self) -> None:
        self.blobs: dict[str, tuple[bytes, dict[str, str]]] = {}
        self.staged: dict[tuple[str, str], bytes] = {}

    def get_container_client(self, _container: str) -> SimpleNamespace:
        async def exists() -> bool:
            return True

        async def upload_blob(*, name: str, data: bytes, overwrite: bool, metadata: dict[str, str], **_: Any) -> None:
            assert overwrite is False
            if name in self.blobs:
                raise azure_exceptions.ResourceExistsError("The specified blob already exists.")
            self.blobs[name] = (data, metadata)

        def get_blob_client(name: str) -> SimpleNamespace:
            async def get_blob_properties() -> SimpleNamespace:
                data, metadata = self.blobs[name]
                return SimpleNamespace(size=len(data), metadata=metadata)

            async def stage_block(block_id: str, data: bytes, **_: Any) -> None:
                self.staged[(name, block_id)] = data

            async def commit_block_list(
                blocks: list[Any], *, metadata: dict[str, str], match_condition: MatchConditions, **_: Any
            ) -> None:
                assert match_condition == MatchConditions.IfMissing
                if name in self.blobs:
                    raise azure_exceptions.ResourceExistsError("The specified blob already exists.")
                self.blobs[name] = (b"".join(self.staged[(name, block.id)] for block in blocks), metadata)

            return SimpleNamespace(
                get_blob_properties=get_blob_properties, stage_block=stage_block, commit_block_list=commit_block_list
            )

        return SimpleNamespace(exists=exists, upload_blob=upload_blob, get_blob_client=get_blob_client)


@pytest.mark.asyncio
async def test_a_cell_download_is_stored_once_registered_and_never_overwritten(monkeypatch: pytest.MonkeyPatch) -> None:
    """Cells on Azure record the files their browser downloaded: written if absent, the same bytes again are a no-op, different
    bytes under the same download id are refused, and a name that could escape its folder never reaches storage."""
    blobs = _BlobsThatRefuseOverwrite()
    container = settings.AZURE_STORAGE_CONTAINER_ARTIFACTS  # the container managed-file access is scoped to
    storage = AzureStorageForTests(container=container)
    storage.async_client = RealAsyncAzureStorageClient(
        account_name="acct", account_key=base64.b64encode(b"k" * 32).decode()
    )
    monkeypatch.setattr(storage.async_client, "_get_blob_service_client", lambda: blobs)
    registered: list[dict[str, Any]] = []

    async def register(**values: Any) -> None:
        registered.append(values)

    download_id = uuid.uuid4()
    observed_at = datetime.now(UTC)

    async def store(data: bytes | DownloadParts, filename: str = "invoice.pdf") -> str:
        return await storage.store_observed_session_download(
            organization_id=TEST_ORGANIZATION_ID,
            browser_session_id=TEST_BROWSER_SESSION_ID,
            download_id=download_id,
            filename=filename,
            data=data,
            run_id=None,
            observed_at=observed_at,
            register=register,
        )

    artifact_id = await store(b"first")
    blob_path = (
        f"v1/{settings.ENV}/{TEST_ORGANIZATION_ID}/browser_sessions/{TEST_BROWSER_SESSION_ID}/downloads/cell/"
        f"{download_id}/invoice.pdf"
    )
    assert blobs.blobs[blob_path] == (b"first", {"sha256_checksum": hashlib.sha256(b"first").hexdigest()})
    assert registered[-1]["artifact_id"] == artifact_id
    assert registered[-1]["uri"] == f"azure://{container}/{blob_path}"
    assert registered[-1]["file_size"] == len(b"first")

    assert await store(b"first") == artifact_id  # a retry of the same capture
    with pytest.raises(ValueError, match="differs"):
        await store(b"second")
    assert blobs.blobs[blob_path][0] == b"first"
    for bad_name in ("", "..", "a/b.pdf", "a\\b.pdf"):
        with pytest.raises(ValueError, match="requires a filename"):
            await store(b"x", bad_name)
    assert len(registered) == 2

    def in_parts(*chunks: bytes, broken: bool = False) -> DownloadParts:
        async def parts() -> AsyncGenerator[bytes, None]:
            for chunk in chunks:
                yield chunk
            if broken:
                raise ConnectionError("the source went away")

        data = b"".join(chunks)
        return DownloadParts(len(data), hashlib.sha256(data).hexdigest(), parts())

    with pytest.raises(ConnectionError):
        await store(in_parts(b"lar", b"ge", broken=True), "large.pdf")
    large_path = blob_path.replace("invoice.pdf", "large.pdf")
    assert large_path not in blobs.blobs and len(registered) == 2
    large_id = await store(in_parts(b"lar", b"ge"), "large.pdf")
    assert await store(in_parts(b"lar", b"ge"), "large.pdf") == large_id
    assert blobs.blobs[large_path] == (b"large", {"sha256_checksum": hashlib.sha256(b"large").hexdigest()})
    assert registered[-1]["file_size"] == len(b"large")
    with pytest.raises(ValueError, match="differs"):
        await store(in_parts(b"oth", b"er"), "large.pdf")
    assert blobs.blobs[large_path][0] == b"large" and len(registered) == 4


@pytest.mark.asyncio
async def test_managed_file_head_reads_only_the_requested_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    data = b"\x89PNG" + b"\x00" * 100_000
    served: list[int] = []

    async def download_blob(offset: int = 0, length: int | None = None) -> SimpleNamespace:
        chunk = data[offset : None if length is None else offset + length]
        served.append(len(chunk))

        async def readall() -> bytes:
            return chunk

        return SimpleNamespace(readall=readall)

    blobs = SimpleNamespace(
        get_container_client=lambda _c: SimpleNamespace(
            get_blob_client=lambda _p: SimpleNamespace(download_blob=download_blob)
        )
    )
    storage = AzureStorageForTests(container=TEST_CONTAINER)
    storage.async_client = RealAsyncAzureStorageClient(
        account_name="acct", account_key=base64.b64encode(b"k" * 32).decode()
    )
    monkeypatch.setattr(storage.async_client, "_get_blob_service_client", lambda: blobs)
    uri = f"azure://{settings.AZURE_STORAGE_CONTAINER_UPLOADS}/{settings.ENV}/{TEST_ORGANIZATION_ID}/shot.png"

    head = await storage.read_managed_file_head(uri, TEST_ORGANIZATION_ID, 64)

    assert head == data[:64]
    assert served == [64]


@pytest.mark.asyncio
async def test_a_failed_managed_file_head_read_logs_one_warning(azure_storage: AzureStorageForTests) -> None:
    azure_storage.async_client.download_file.return_value = None
    uri = f"azure://{settings.AZURE_STORAGE_CONTAINER_UPLOADS}/{settings.ENV}/{TEST_ORGANIZATION_ID}/shot.png"

    with capture_logs() as logs:
        assert await azure_storage.read_managed_file_head(uri, TEST_ORGANIZATION_ID, 64) is None

    assert [(log["log_level"], log["uri"]) for log in logs] == [("warning", uri)]

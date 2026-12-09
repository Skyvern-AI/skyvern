import asyncio
import datetime
import json
import mimetypes
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock, call
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.elements import BindParameter

from skyvern.exceptions import DownloadFileMaxSizeExceeded
from skyvern.forge import app
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType
from skyvern.forge.sdk.encrypt.base import DEFAULT_ENCRYPT_METHOD, EncryptMethod
from skyvern.forge.sdk.experimentation import drive_shared_drive_search
from skyvern.forge.sdk.experimentation.drive_shared_drive_search import DRIVE_SHARED_DRIVE_SEARCH_FLAG
from skyvern.forge.sdk.experimentation.sheets_save_as_sheet import SHEETS_SAVE_AS_SHEET_FLAG
from skyvern.forge.sdk.routes import google_oauth as google_oauth_routes
from skyvern.forge.sdk.schemas.google_oauth import (
    CreateGoogleOAuthAuthorizeRequest,
    CreateGoogleOAuthCallbackRequest,
    GoogleOAuthCredentialBase,
    UpdateGoogleOAuthClientConfigRequest,
    UpdateGoogleOAuthCredentialRequest,
)
from skyvern.forge.sdk.services import google_drive_service, google_oauth_service, oauth_consent
from skyvern.forge.sdk.services.request_principal import AuthKind, RequestPrincipal
from skyvern.forge.sdk.settings_manager import SettingsManager
from skyvern.forge.sdk.workflow.models import block as block_module
from skyvern.forge.sdk.workflow.models.block import FileUploadBlock
from skyvern.forge.sdk.workflow.models.parameter import OutputParameter
from skyvern.schemas.workflows import FileStorageType, FileUploadDestination
from tests.unit.conftest import as_requester


def _unwrap_bind(value: Any) -> Any:
    """SQLAlchemy wraps literal values passed to .values(...) in BindParameter; unwrap for equality checks."""
    return value.value if isinstance(value, BindParameter) else value


def _default_scopes_list() -> list[str]:
    return list(google_oauth_service.GOOGLE_SHEETS_SCOPES)


def _install_google_drive_transport(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[httpx.Request], httpx.Response | Awaitable[httpx.Response]],
) -> None:
    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient

    def fake_async_client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = transport
        return real_client(*args, **kwargs)

    monkeypatch.setattr(google_drive_service.httpx, "AsyncClient", fake_async_client)


def test_coerce_scopes_accepts_strings_and_iterables() -> None:
    assert google_oauth_service._coerce_scopes("https://a/scope https://b/scope") == [
        "https://a/scope",
        "https://b/scope",
    ]
    assert google_oauth_service._coerce_scopes("https://a/scope, https://b/scope") == [
        "https://a/scope",
        "https://b/scope",
    ]
    assert google_oauth_service._coerce_scopes(["https://a", " https://b "]) == ["https://a", "https://b"]
    assert google_oauth_service._coerce_scopes(None) == _default_scopes_list()
    assert google_oauth_service._coerce_scopes("") == _default_scopes_list()


def test_google_oauth_scope_profiles_are_exact() -> None:
    assert google_oauth_service.GOOGLE_SHEETS_SCOPES == (
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive.metadata.readonly",
    )
    assert google_oauth_service.GOOGLE_GMAIL_SCOPES == ("https://www.googleapis.com/auth/gmail.readonly",)
    assert google_oauth_service.GOOGLE_DRIVE_SCOPES == ("https://www.googleapis.com/auth/drive",)
    for scope in (
        google_oauth_service.GOOGLE_GMAIL_READONLY_SCOPE,
        "https://www.googleapis.com/auth/gmail.modify",
        "https://mail.google.com/",
    ):
        assert google_oauth_service.has_required_scopes([scope], google_oauth_service.GOOGLE_GMAIL_SCOPES)
        assert not google_oauth_service.has_required_scopes([scope], [google_oauth_service.GOOGLE_GMAIL_SEND_SCOPE])
    assert not google_oauth_service.has_required_scopes([], google_oauth_service.GOOGLE_GMAIL_SCOPES)
    assert not google_oauth_service.has_required_scopes(
        [google_oauth_service.GOOGLE_GMAIL_SEND_SCOPE], google_oauth_service.GOOGLE_GMAIL_SCOPES
    )


def test_gmail_send_scope_profile_is_separate_from_the_existing_profiles() -> None:
    for profile in ("google_sheets", "gmail", "google_drive"):
        assert google_oauth_service.GOOGLE_GMAIL_SEND_SCOPE not in google_oauth_service.scopes_for_profile(profile)


def test_sheets_credentials_granted_drive_file_still_satisfy_the_sheets_profile() -> None:
    """Credentials consented before drive.file left the profile must keep working without reconsent."""
    granted_with_drive_file = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive.file",
        "https://www.googleapis.com/auth/drive.metadata.readonly",
    ]
    assert google_oauth_service.has_required_scopes(
        granted_with_drive_file,
        google_oauth_service.GOOGLE_SHEETS_SCOPES,
    )


def test_google_drive_scope_profile_uses_full_drive_scope_for_folder_uploads() -> None:
    scopes = google_oauth_service.scopes_for_profile("google_drive")
    assert scopes == [
        "https://www.googleapis.com/auth/drive",
        google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE,
    ]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("folder_123", "folder_123"),
        ("https://drive.google.com/drive/u/0/folders/folder_123", "folder_123"),
    ],
)
def test_google_drive_extract_folder_id(value: str, expected: str) -> None:
    assert google_drive_service.extract_folder_id(value) == expected


@pytest.mark.parametrize("value", [None, "", "   "])
def test_google_drive_extract_folder_id_treats_blank_as_my_drive_root(value: str | None) -> None:
    assert google_drive_service.extract_folder_id(value) is None


@pytest.mark.parametrize(
    ("value", "error"),
    [
        ("https://drive.google.com/file/d/file_123/view", "folder URL"),
        ("https://attacker.example.com/folders/folder_123", r"https://\*\.google\.com"),
    ],
)
def test_google_drive_extract_folder_id_rejects_non_folder_or_non_google_url(value: str, error: str) -> None:
    with pytest.raises(ValueError, match=error):
        google_drive_service.extract_folder_id(value)


def _drive_upload_metadata_and_media_type(request: Any) -> tuple[dict[str, Any], str]:
    if isinstance(request, google_drive_service.GoogleDriveResumableInitiateRequest):
        return json.loads(request.content), request.headers["X-Upload-Content-Type"]
    boundary = request.headers["Content-Type"].split("boundary=", 1)[1].encode()
    metadata_part, media_part = request.content.split(b"--" + boundary)[1:3]
    media_type = media_part.split(b"\r\n\r\n", 1)[0].split(b"Content-Type: ", 1)[1].decode()
    return json.loads(metadata_part.split(b"\r\n\r\n", 1)[1].rstrip(b"\r\n")), media_type


_XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
_SHEET_METADATA = {"name": "report", "mimeType": google_drive_service.GOOGLE_SHEET_MIME_TYPE, "parents": ["folder_1"]}


@pytest.mark.parametrize("builder_name", ["build_multipart_upload_request", "build_resumable_initiate_request"])
@pytest.mark.parametrize(
    ("file_name", "folder_id", "save_as_sheet", "host_mime_file", "expected_metadata", "expected_media_type"),
    [
        ("report.txt", None, False, True, {"name": "report.txt"}, "text/plain"),
        ("report.csv", "folder_1", True, True, _SHEET_METADATA, "text/csv"),
        ("report.xlsx", "folder_1", True, True, _SHEET_METADATA, _XLSX_MEDIA_TYPE),
        ("report.pdf", "folder_1", True, True, {"name": "report.pdf", "parents": ["folder_1"]}, "application/pdf"),
        ("report.xlsx", "folder_1", True, False, _SHEET_METADATA, _XLSX_MEDIA_TYPE),
        ("REPORT.XLSX", "folder_1", True, False, {**_SHEET_METADATA, "name": "REPORT"}, _XLSX_MEDIA_TYPE),
        (
            "report.xlsx",
            "folder_1",
            False,
            False,
            {"name": "report.xlsx", "parents": ["folder_1"]},
            "application/octet-stream",
        ),
    ],
)
def test_google_drive_upload_metadata(
    monkeypatch: pytest.MonkeyPatch,
    builder_name: str,
    file_name: str,
    folder_id: str | None,
    save_as_sheet: bool,
    host_mime_file: bool,
    expected_metadata: dict[str, Any],
    expected_media_type: str,
    tmp_path,
) -> None:
    if not host_mime_file:
        # A host without /etc/mime.types knows only Python's built-in table, which has no .xlsx entry.
        monkeypatch.setattr(google_drive_service, "guess_type", mimetypes.MimeTypes(filenames=()).guess_type)
    source = tmp_path / file_name
    source.write_text("hello-drive")

    request = getattr(google_drive_service, builder_name)(
        access_token="at-1",
        file_path=str(source),
        folder_id=folder_id,
        save_as_sheet=save_as_sheet,
    )

    assert _drive_upload_metadata_and_media_type(request) == (expected_metadata, expected_media_type)
    assert parse_qs(urlparse(request.target_url).query)["supportsAllDrives"] == ["true"]


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("file_123", "file_123"),
        ("https://drive.google.com/file/d/file_123/view?usp=sharing", "file_123"),
        ("https://docs.google.com/document/d/doc_123", "doc_123"),
        ("https://docs.google.com/document/d/doc_123/edit?tab=t.0#heading=h.1", "doc_123"),
        ("https://docs.google.com/document/u/1/d/doc_123/edit", "doc_123"),
        ("https://drive.google.com/open?id=file_123", "file_123"),
        ("https://drive.google.com/uc?id=file_123&export=download", "file_123"),
    ],
)
def test_google_drive_extract_file_id(value: str, expected: str) -> None:
    assert google_drive_service.extract_file_id(value) == expected


def test_google_drive_extract_file_reference_preserves_resource_key() -> None:
    reference = google_drive_service.extract_file_reference(
        "https://drive.google.com/file/d/file_123/view?resourcekey=resource_key_123"
    )

    assert reference.file_id == "file_123"
    assert reference.resource_key == "resource_key_123"


@pytest.mark.parametrize(
    "value",
    [
        "https://docs.google.com/spreadsheets/d/sheet_123/edit",
        "https://docs.google.com/document/d/e/2PACX-public_123/pub",
        "https://docs.google.com/file/d/file_123/view",
        "https://drive.google.com/document/d/doc_123/edit",
        "https://drive.google.com/open?id=file_123&id=file_456",
        "https://docs.google.com/open?id=file_123",
    ],
)
def test_google_drive_extract_file_id_rejects_non_drive_docs_links(value: str) -> None:
    with pytest.raises(ValueError):
        google_drive_service.extract_file_id(value)


def test_google_drive_extract_file_id_rejects_non_drive_host() -> None:
    with pytest.raises(ValueError, match="drive.google.com"):
        google_drive_service.extract_file_id("https://attacker.example.com/file/d/file_123/view")


@pytest.mark.asyncio
async def test_google_drive_downloads_private_file_with_bearer_token(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    requests: list[httpx.Request] = []
    payload = b"private-drive"

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.headers["Authorization"] == "Bearer at-1"
        assert request.headers["X-Goog-Drive-Resource-Keys"] == "file_123/resource_key_123"
        if request.url.params.get("alt") == "media" and request.url.params.get("redirected") != "true":
            return httpx.Response(
                307,
                headers={
                    "Location": (
                        "https://www.googleapis.com/drive/v3/files/file_123"
                        "?alt=media&supportsAllDrives=true&redirected=true"
                    )
                },
            )
        if request.url.params.get("alt") == "media":
            return httpx.Response(200, content=payload, headers={"Content-Length": str(len(payload))})
        return httpx.Response(
            200,
            json={
                "id": "file_123",
                "name": "../private report.pdf",
                "mimeType": "application/pdf",
                "size": str(len(payload)),
            },
        )

    _install_google_drive_transport(monkeypatch, handler)
    output_dir = tmp_path / "downloads"

    downloaded_path = await google_drive_service.download_file(
        access_token="at-1",
        file_id="file_123",
        resource_key="resource_key_123",
        output_dir=str(output_dir),
        max_size_mb=1,
    )

    assert Path(downloaded_path) == output_dir / "private report.pdf"
    assert Path(downloaded_path).read_bytes() == payload
    assert len(requests) == 3
    assert requests[0].url.params["fields"] == "id,name,mimeType,size"
    assert requests[0].url.params["supportsAllDrives"] == "true"
    assert requests[1].url.params["alt"] == "media"
    assert requests[1].url.params["supportsAllDrives"] == "true"
    assert requests[2].url.params["redirected"] == "true"


@pytest.mark.asyncio
async def test_google_drive_download_strips_bearer_token_on_cross_origin_redirect(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    requests: list[httpx.Request] = []
    payload = b"private-drive"

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "drive.usercontent.google.com":
            assert "Authorization" not in request.headers
            return httpx.Response(200, content=payload)

        assert request.headers["Authorization"] == "Bearer at-1"
        if request.url.params.get("alt") == "media":
            return httpx.Response(
                302,
                headers={"Location": "https://drive.usercontent.google.com/download?id=file_123"},
            )
        return httpx.Response(
            200,
            json={
                "id": "file_123",
                "name": "private.pdf",
                "mimeType": "application/pdf",
                "size": str(len(payload)),
            },
        )

    _install_google_drive_transport(monkeypatch, handler)

    downloaded_path = await google_drive_service.download_file(
        access_token="at-1",
        file_id="file_123",
        output_dir=str(tmp_path / "downloads"),
        max_size_mb=1,
    )

    assert Path(downloaded_path).read_bytes() == payload
    assert [request.url.host for request in requests] == [
        "www.googleapis.com",
        "www.googleapis.com",
        "drive.usercontent.google.com",
    ]


@pytest.mark.asyncio
async def test_google_drive_download_retries_transient_metadata_and_media_responses(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    attempts = {"metadata": 0, "media": 0}
    sleep = AsyncMock()

    async def handler(request: httpx.Request) -> httpx.Response:
        request_type = "media" if request.url.params.get("alt") == "media" else "metadata"
        attempts[request_type] += 1
        if attempts[request_type] == 1:
            return httpx.Response(
                503 if request_type == "metadata" else 429,
                json={"error": {"code": 503, "message": "retry"}},
                headers={"Retry-After": "0"},
            )
        if request_type == "media":
            return httpx.Response(200, content=b"private-drive")
        return httpx.Response(
            200,
            json={
                "id": "file_123",
                "name": "private.pdf",
                "mimeType": "application/pdf",
            },
        )

    monkeypatch.setattr(google_drive_service.settings, "GOOGLE_DRIVE_API_MAX_RETRIES", 3)
    monkeypatch.setattr(google_drive_service, "_sleep", sleep)
    _install_google_drive_transport(monkeypatch, handler)

    downloaded_path = await google_drive_service.download_file(
        access_token="at-1",
        file_id="file_123",
        output_dir=str(tmp_path / "downloads"),
        max_size_mb=1,
    )

    assert Path(downloaded_path).read_bytes() == b"private-drive"
    assert attempts == {"metadata": 2, "media": 2}
    assert sleep.await_args_list == [call(0.0), call(0.0)]


@pytest.mark.asyncio
async def test_google_drive_download_retries_transient_transport_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    attempts = {"metadata": 0, "media": 0}
    sleep = AsyncMock()

    class FailingBody(httpx.AsyncByteStream):
        def __init__(self, request: httpx.Request) -> None:
            self.request = request

        async def __aiter__(self) -> Any:
            yield b"stale-partial-bytes"
            raise httpx.ReadTimeout("transient Drive failure", request=self.request)

    async def handler(request: httpx.Request) -> httpx.Response:
        request_type = "media" if request.url.params.get("alt") == "media" else "metadata"
        attempts[request_type] += 1
        if request_type == "metadata" and attempts[request_type] == 1:
            raise httpx.ConnectError("transient Drive failure", request=request)
        if request_type == "media" and attempts[request_type] == 1:
            return httpx.Response(200, request=request, stream=FailingBody(request))
        if request_type == "media":
            return httpx.Response(200, content=b"private-drive")
        return httpx.Response(
            200,
            json={
                "id": "file_123",
                "name": "private.pdf",
                "mimeType": "application/pdf",
            },
        )

    monkeypatch.setattr(google_drive_service.settings, "GOOGLE_DRIVE_API_MAX_RETRIES", 3)
    monkeypatch.setattr(google_drive_service, "_sleep", sleep)
    _install_google_drive_transport(monkeypatch, handler)

    downloaded_path = await google_drive_service.download_file(
        access_token="at-1",
        file_id="file_123",
        output_dir=str(tmp_path / "downloads"),
        max_size_mb=1,
    )

    assert Path(downloaded_path).read_bytes() == b"private-drive"
    assert attempts == {"metadata": 2, "media": 2}
    assert sleep.await_count == 2


@pytest.mark.asyncio
async def test_google_drive_download_stops_after_retry_budget(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    attempts = 0
    sleep = AsyncMock()

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.Response(
            503,
            json={"error": {"code": 503, "message": "still unavailable"}},
            headers={"Retry-After": "0"},
        )

    monkeypatch.setattr(google_drive_service.settings, "GOOGLE_DRIVE_API_MAX_RETRIES", 2)
    monkeypatch.setattr(google_drive_service, "_sleep", sleep)
    _install_google_drive_transport(monkeypatch, handler)

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        await google_drive_service.download_file(
            access_token="at-1",
            file_id="file_123",
            output_dir=str(tmp_path / "downloads"),
            max_size_mb=1,
        )

    assert exc_info.value.status == 503
    assert attempts == 2
    sleep.assert_awaited_once_with(0.0)


@pytest.mark.asyncio
async def test_google_drive_download_uses_unique_name_for_sanitized_collision(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    names = {
        "file_a": "Q4 (final).pdf",
        "file_b": "Q4 final.pdf",
    }

    async def handler(request: httpx.Request) -> httpx.Response:
        file_id = request.url.path.rsplit("/", 1)[-1]
        if request.url.params.get("alt") == "media":
            return httpx.Response(200, content=file_id.encode())
        return httpx.Response(
            200,
            json={
                "id": file_id,
                "name": names[file_id],
                "mimeType": "application/pdf",
            },
        )

    _install_google_drive_transport(monkeypatch, handler)
    output_dir = tmp_path / "downloads"

    first_path = await google_drive_service.download_file(
        access_token="at-1",
        file_id="file_a",
        output_dir=str(output_dir),
        max_size_mb=1,
    )
    second_path = await google_drive_service.download_file(
        access_token="at-1",
        file_id="file_b",
        output_dir=str(output_dir),
        max_size_mb=1,
    )

    assert Path(first_path).name == "Q4 final.pdf"
    assert Path(second_path).name == "Q4 final (1).pdf"
    assert Path(first_path).read_bytes() == b"file_a"
    assert Path(second_path).read_bytes() == b"file_b"


@pytest.mark.asyncio
async def test_google_drive_download_exports_google_doc_as_markdown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/export"):
            return httpx.Response(200, content=b"# Plan\n")
        return httpx.Response(
            200,
            json={"id": "doc_123", "name": "Plan", "mimeType": "application/vnd.google-apps.document"},
        )

    _install_google_drive_transport(monkeypatch, handler)
    output_dir = tmp_path / "downloads"

    downloaded_path = await google_drive_service.download_file(
        access_token="at-1",
        file_id="doc_123",
        output_dir=str(output_dir),
        max_size_mb=1,
    )

    assert Path(downloaded_path) == output_dir / "Plan.md"
    assert Path(downloaded_path).read_bytes() == b"# Plan\n"
    assert requests[-1].url.path == "/drive/v3/files/doc_123/export"
    assert requests[-1].url.params["mimeType"] == "text/markdown"
    assert requests[-1].headers["Authorization"] == "Bearer at-1"


@pytest.mark.asyncio
async def test_google_drive_download_surfaces_doc_export_size_limit_without_retry(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    export_attempts = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal export_attempts
        if request.url.path.endswith("/export"):
            export_attempts += 1
            return httpx.Response(
                403,
                json={
                    "error": {
                        "code": 403,
                        "message": "This file is too large to be exported.",
                        "errors": [{"reason": "exportSizeLimitExceeded"}],
                    }
                },
            )
        return httpx.Response(
            200,
            json={"id": "doc_123", "name": "Big", "mimeType": "application/vnd.google-apps.document"},
        )

    _install_google_drive_transport(monkeypatch, handler)

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        await google_drive_service.download_file(
            access_token="at-1",
            file_id="doc_123",
            output_dir=str(tmp_path / "downloads"),
            max_size_mb=1,
        )

    assert exc_info.value.code == "exportSizeLimitExceeded"
    assert "too large to be exported" in str(exc_info.value)
    assert export_attempts == 1
    assert not any((tmp_path / "downloads").iterdir())


@pytest.mark.asyncio
async def test_google_drive_download_reports_other_native_files_as_not_downloadable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "id": "native_123",
                "name": "Native sheet",
                "mimeType": "application/vnd.google-apps.spreadsheet",
            },
        )

    _install_google_drive_transport(monkeypatch, handler)

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        await google_drive_service.download_file(
            access_token="at-1",
            file_id="native_123",
            output_dir=str(tmp_path / "downloads"),
            max_size_mb=1,
        )

    assert exc_info.value.code == "fileNotDownloadable"
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_google_drive_download_rejects_declared_oversize_before_streaming(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    requests: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "id": "file_123",
                "name": "large.bin",
                "mimeType": "application/octet-stream",
                "size": str(2 * 1024 * 1024),
            },
        )

    _install_google_drive_transport(monkeypatch, handler)
    output_dir = tmp_path / "downloads"

    with pytest.raises(DownloadFileMaxSizeExceeded):
        await google_drive_service.download_file(
            access_token="at-1",
            file_id="file_123",
            output_dir=str(output_dir),
            max_size_mb=1,
        )

    assert len(requests) == 1
    assert not output_dir.exists()


@pytest.mark.asyncio
async def test_google_drive_download_removes_partial_file_when_stream_exceeds_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    payload = b"x" * (1024 * 1024 + 1)

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("alt") == "media":
            return httpx.Response(200, content=payload)
        return httpx.Response(
            200,
            json={
                "id": "file_123",
                "name": "large.bin",
                "mimeType": "application/octet-stream",
            },
        )

    _install_google_drive_transport(monkeypatch, handler)
    output_dir = tmp_path / "downloads"

    with pytest.raises(DownloadFileMaxSizeExceeded):
        await google_drive_service.download_file(
            access_token="at-1",
            file_id="file_123",
            output_dir=str(output_dir),
            max_size_mb=1,
        )

    assert output_dir.exists()
    assert list(output_dir.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("file_name", "save_as_sheet", "organization_id", "resumable", "expected_name", "converts"),
    [
        ("report.txt", False, "o_flag_off", False, "report.txt", False),
        ("report.csv", True, "o_flag_on", False, "report", True),
        ("report.xlsx", True, "o_flag_on", False, "report", True),
        ("report.xlsx", True, "o_flag_on", True, "report", True),
        ("report.pdf", True, "o_flag_on", False, "report.pdf", False),
        ("report.csv", False, "o_flag_on", False, "report.csv", False),
        ("report.csv", False, "o_flag_off", False, "report.csv", False),
        ("report.csv", True, "o_flag_off", False, None, False),
        ("report.pdf", True, "o_flag_off", False, None, False),
    ],
)
async def test_file_upload_block_uploads_to_drive(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    file_name: str,
    save_as_sheet: bool,
    organization_id: str,
    resumable: bool,
    expected_name: str | None,
    converts: bool,
) -> None:
    download_dir = tmp_path / "downloads"
    download_dir.mkdir()
    (download_dir / file_name).write_text("hello,drive")
    drive_creates: list[SimpleNamespace] = []
    chunk_media_types: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        content = await request.aread()
        if request.method == "PUT":
            chunk_media_types.append(request.headers["Content-Type"])
        if request.method == "POST":
            drive_creates.append(SimpleNamespace(url=request.url, headers=request.headers, content=content))
            if resumable:
                return httpx.Response(
                    200,
                    headers={"Location": "https://www.googleapis.com/upload/drive/v3/files?upload_id=session_1"},
                )
        return httpx.Response(
            200,
            json={"id": "file_123", "webViewLink": "https://drive.google.com/file/d/file_123/view"},
        )

    async def flag_for_one_org(feature_name: str, distinct_id: str, properties: dict | None = None) -> bool:
        return (
            feature_name == SHEETS_SAVE_AS_SHEET_FLAG
            and distinct_id == "o_flag_on"
            and properties == {"organization_id": distinct_id}
        )

    async def build_block_result(self: FileUploadBlock, **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(**kwargs)

    _install_google_drive_transport(monkeypatch, handler)
    if resumable:
        monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 4)
        # A host without /etc/mime.types: Python's built-in table has no .xlsx entry.
        monkeypatch.setattr(google_drive_service, "guess_type", mimetypes.MimeTypes(filenames=()).guess_type)
    monkeypatch.setattr(app.EXPERIMENTATION_PROVIDER, "is_feature_enabled_cached", flag_for_one_org)
    monkeypatch.setattr(
        app.AGENT_FUNCTION, "upload_file_to_customer_storage", AgentFunction().upload_file_to_customer_storage
    )
    monkeypatch.setattr(block_module, "resolve_account_token", AsyncMock(return_value="at-1"))
    monkeypatch.setattr(block_module, "get_path_for_workflow_download_directory", lambda _run_id: download_dir)
    monkeypatch.setattr(block_module, "get_download_retry_started_at", AsyncMock(return_value=None))
    monkeypatch.setattr(block_module.skyvern_context, "current", lambda: None)
    monkeypatch.setattr(
        FileUploadBlock,
        "get_workflow_run_context",
        lambda self, _run_id: MagicMock(
            organization_id=organization_id, get_original_secret_value_or_none=MagicMock(return_value=None)
        ),
    )
    monkeypatch.setattr(FileUploadBlock, "format_potential_template_parameters", lambda self, _context: None)
    monkeypatch.setattr(FileUploadBlock, "record_output_parameter_value", AsyncMock())
    monkeypatch.setattr(FileUploadBlock, "build_block_result", build_block_result)
    now = datetime.datetime.now(datetime.UTC)
    block = FileUploadBlock(
        label="save",
        output_parameter=OutputParameter(
            output_parameter_id="op_1", workflow_id="w_1", key="save_output", created_at=now, modified_at=now
        ),
        storage_type=FileStorageType.GOOGLE_DRIVE,
        google_credential_id="cred_1",
        google_drive_folder_id="folder_123",
        google_drive_save_as_sheet=save_as_sheet,
    )

    result = await block.execute(workflow_run_id="wr_1", workflow_run_block_id="wrb_1", organization_id=organization_id)

    if expected_name is None:
        assert result.success is False
        assert "Save as Google Sheet is not available for this organization" in result.failure_reason
        assert drive_creates == []
        return
    assert result.success is True
    assert result.output_parameter_value == ["https://drive.google.com/file/d/file_123/view"]
    (create,) = drive_creates
    assert create.headers["Authorization"] == "Bearer at-1"
    assert create.url.params["uploadType"] == ("resumable" if resumable else "multipart")
    assert create.url.params["supportsAllDrives"] == "true"
    if resumable:
        metadata, media_type = json.loads(create.content), create.headers["X-Upload-Content-Type"]
        assert chunk_media_types == [media_type]
    else:
        assert str(create.headers["Content-Type"]).startswith("multipart/related; boundary=skyvern-")
        metadata, media_type = _drive_upload_metadata_and_media_type(create)
    expected_metadata: dict[str, Any] = {"name": expected_name, "parents": ["folder_123"]}
    if converts:
        expected_metadata["mimeType"] = google_drive_service.GOOGLE_SHEET_MIME_TYPE
    assert metadata == expected_metadata
    suffix = Path(file_name).suffix
    expected_media_type = google_drive_service.SHEET_CONVERTIBLE_MEDIA_TYPES[suffix] if converts else None
    assert media_type == (expected_media_type or mimetypes.guess_type(file_name)[0] or "application/octet-stream")


@pytest.mark.asyncio
async def test_google_drive_uploads_zero_byte_file_as_multipart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    source = tmp_path / "empty"
    source.write_bytes(b"")
    requests: list[str] = []
    real_client = httpx.AsyncClient

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.params["uploadType"])
        assert request.method == "POST"
        assert await request.aread()
        return httpx.Response(200, json={"id": "file_empty"})

    _install_google_drive_transport(monkeypatch, handler)

    uploaded = await google_drive_service.upload_file(
        access_token="at-1",
        file_path=str(source),
        folder_id="folder_123",
    )

    assert uploaded.id == "file_empty"
    assert requests == ["multipart"]

    created_requests: list[httpx.Request] = []

    async def create_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200, json={"id": "folder_123", "mimeType": google_drive_service.GOOGLE_FOLDER_MIME_TYPE}
            )
        await request.aread()
        created_requests.append(request)
        if request.url.params.get("uploadType") == "resumable":
            return httpx.Response(200, headers={"Location": "https://www.googleapis.com/upload/session"})
        return httpx.Response(200, json={"id": "new_file", "webViewLink": "https://drive.google.com/file/d/new_file"})

    monkeypatch.setattr(google_drive_service.httpx, "AsyncClient", real_client)
    _install_google_drive_transport(monkeypatch, create_handler)
    for file_type, mime_type, media_type, content in (
        ("Google Sheet", google_drive_service.GOOGLE_SHEET_MIME_TYPE, "text/csv", 'a,b\n"c,d",e'),
        ("Google Doc", google_drive_service.GOOGLE_DOC_MIME_TYPE, "text/plain", " first\nsecond "),
        ("Text file", "text/plain", "text/plain", "plain text"),
    ):
        result = await google_drive_service.create_file(
            access_token="at-1", parent_folder="folder_123", name="Report", file_type=file_type, content=content
        )
        request = created_requests[-1]
        assert result == {
            "id": "new_file",
            "name": "Report",
            "web_view_link": "https://drive.google.com/file/d/new_file",
            "parent_id": "folder_123",
        }
        assert _drive_upload_metadata_and_media_type(request) == (
            {"name": "Report", "mimeType": mime_type, "parents": ["folder_123"]},
            media_type,
        )
        assert content.encode() in request.content

    await google_drive_service.create_file(
        access_token="at-1", parent_folder="folder_123", name="Blank", file_type="Google Sheet", content=""
    )
    assert json.loads(created_requests[-1].content) == {
        "name": "Blank",
        "mimeType": google_drive_service.GOOGLE_SHEET_MIME_TYPE,
        "parents": ["folder_123"],
    }
    large_content = "a" * (google_drive_service.DRIVE_MULTIPART_FILE_MAX_BYTES + 1)
    await google_drive_service.create_file(
        access_token="at-1", parent_folder="folder_123", name="Large", file_type="Google Sheet", content=large_content
    )
    initiation, chunk = created_requests[-2:]
    assert json.loads(initiation.content) == {
        "name": "Large",
        "mimeType": google_drive_service.GOOGLE_SHEET_MIME_TYPE,
        "parents": ["folder_123"],
    }
    assert initiation.headers["X-Upload-Content-Type"] == "text/csv"
    assert chunk.content == large_content.encode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("file_size", "expected_mode"),
    [
        (google_drive_service.DRIVE_MULTIPART_FILE_MAX_BYTES, "multipart"),
        (google_drive_service.DRIVE_MULTIPART_FILE_MAX_BYTES + 1, "resumable"),
        (google_drive_service.DRIVE_MULTIPART_UPLOAD_MAX_BYTES, "resumable"),
    ],
)
async def test_google_drive_upload_boundary_selects_expected_mode(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    file_size: int,
    expected_mode: str,
) -> None:
    source = tmp_path / "boundary.bin"
    source.write_bytes(b"x" * file_size)
    session_uri = "https://www.googleapis.com/upload/session"
    requests: list[tuple[str, str]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        upload_type = request.url.params.get("uploadType", "session")
        requests.append((request.method, upload_type))
        if upload_type == "resumable":
            return httpx.Response(200, headers={"Location": session_uri})
        return httpx.Response(200, json={"id": "file_boundary"})

    _install_google_drive_transport(monkeypatch, handler)

    uploaded = await google_drive_service.upload_file(
        access_token="at-1",
        file_path=str(source),
        folder_id="folder_123",
    )

    assert uploaded.id == "file_boundary"
    if expected_mode == "multipart":
        assert requests == [("POST", "multipart")]
    else:
        assert requests == [("POST", "resumable"), ("PUT", "session")]


@pytest.mark.asyncio
async def test_google_drive_upload_does_not_retry_retryable_create_response(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    source = tmp_path / "report.txt"
    source.write_text("hello-drive")
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls > 1:
            return httpx.Response(
                200, json={"id": "file_123", "webViewLink": "https://drive.google.com/file/d/123/view"}
            )
        return httpx.Response(503, headers={"Retry-After": "0"}, json={"error": {"message": "try later"}})

    _install_google_drive_transport(monkeypatch, handler)
    # Keep the backoff mock module-local so unrelated asyncio users cannot look like upload retries.
    process_sleep = asyncio.sleep
    sleep_mock = AsyncMock()
    monkeypatch.setattr(google_drive_service, "_sleep", sleep_mock)
    assert asyncio.sleep is process_sleep

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        await google_drive_service.upload_file(
            access_token="at-1",
            file_path=str(source),
            folder_id="folder_123",
        )

    assert exc_info.value.status == 503
    assert calls == 1
    sleep_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "reason", "expected_hint"),
    [
        (403, "insufficientFilePermissions", "role must be Contributor or higher"),
        (403, "teamDriveMembershipRequired", "role must be Contributor or higher"),
        (404, "notFound", "cannot see this Drive folder or file"),
    ],
)
@pytest.mark.parametrize("organization_id", ["o_flag_on", "o_flag_off"])
async def test_google_drive_upload_explains_shared_drive_access_errors_only_for_flagged_org(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    status: int,
    reason: str,
    expected_hint: str,
    organization_id: str,
) -> None:
    source = tmp_path / "report.txt"
    source.write_text("hello-drive")
    raw_google_message = "File not found: folder_123."

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, json={"error": {"message": raw_google_message, "errors": [{"reason": reason}]}})

    async def flag_for_one_org(feature_name: str, distinct_id: str, properties: dict | None = None) -> bool:
        return feature_name == DRIVE_SHARED_DRIVE_SEARCH_FLAG and distinct_id == "o_flag_on"

    _install_google_drive_transport(monkeypatch, handler)
    monkeypatch.setattr(app.EXPERIMENTATION_PROVIDER, "is_feature_enabled_cached", flag_for_one_org)
    destination = FileUploadDestination(
        storage_type=FileStorageType.GOOGLE_DRIVE,
        customer_uri="https://drive.google.com/drive/folders/folder_123",
        sdk_uri="https://drive.google.com/drive/folders/folder_123",
        google_access_token="at-1",
        google_drive_folder_id="folder_123",
    )

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        await AgentFunction().upload_file_to_customer_storage(
            file_path=str(source), destination=destination, organization_id=organization_id
        )

    assert exc_info.value.status == status
    assert exc_info.value.code == reason
    if organization_id == "o_flag_on":
        assert expected_hint in exc_info.value.message
        assert reason in exc_info.value.message
        assert "folder_123" not in "".join(traceback.format_exception(exc_info.value))
    else:
        assert exc_info.value.message == raw_google_message


@pytest.mark.asyncio
async def test_google_drive_upload_retries_connection_failures_before_request(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    source = tmp_path / "report.txt"
    source.write_text("hello-drive")
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise httpx.ConnectError("connect failed", request=request)
        return httpx.Response(200, json={"id": "file_123", "webViewLink": "https://drive.google.com/file/d/123/view"})

    _install_google_drive_transport(monkeypatch, handler)
    sleep_mock = AsyncMock()
    monkeypatch.setattr(google_drive_service, "_sleep", sleep_mock)

    uploaded = await google_drive_service.upload_file(
        access_token="at-1",
        file_path=str(source),
        folder_id="folder_123",
    )

    assert uploaded.id == "file_123"
    assert calls == 2
    sleep_mock.assert_awaited_once_with(1.0)


@pytest.mark.asyncio
async def test_google_drive_upload_does_not_retry_ambiguous_transport_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    source = tmp_path / "report.txt"
    source.write_text("hello-drive")
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("read timed out", request=request)

    _install_google_drive_transport(monkeypatch, handler)
    sleep_mock = AsyncMock()
    monkeypatch.setattr(google_drive_service, "_sleep", sleep_mock)

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        await google_drive_service.upload_file(
            access_token="at-1",
            file_path=str(source),
            folder_id="folder_123",
        )

    assert exc_info.value.status == 503
    assert exc_info.value.code == "ambiguous_upload_status"
    assert calls == 1
    sleep_mock.assert_not_awaited()


def test_google_drive_multipart_builder_rejects_files_over_google_limit(tmp_path) -> None:
    source = tmp_path / "large.bin"
    source.write_bytes(b"x" * (google_drive_service.DRIVE_MULTIPART_UPLOAD_MAX_BYTES + 1))

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        google_drive_service.build_multipart_upload_request(
            access_token="at-1",
            file_path=str(source),
            folder_id="folder_123",
        )

    assert exc_info.value.status == 413
    assert exc_info.value.code == "file_too_large"


def test_google_drive_should_use_resumable_upload(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 4)
    threshold_file = tmp_path / "threshold.bin"
    threshold_file.write_bytes(b"1234")
    large_file = tmp_path / "large.bin"
    large_file.write_bytes(b"12345")

    assert google_drive_service.should_use_resumable_upload(str(threshold_file)) is False
    assert google_drive_service.should_use_resumable_upload(str(large_file)) is True


def test_google_drive_file_near_multipart_cap_uses_resumable(tmp_path) -> None:
    boundary_file = tmp_path / "boundary.bin"
    boundary_file.write_bytes(b"x" * google_drive_service.DRIVE_MULTIPART_UPLOAD_MAX_BYTES)
    small_file = tmp_path / "small.bin"
    small_file.write_bytes(b"hello-drive")

    assert google_drive_service.should_use_resumable_upload(str(boundary_file)) is True
    assert google_drive_service.should_use_resumable_upload(str(small_file)) is False


@pytest.mark.parametrize(
    ("range_header", "expected"),
    [
        ("bytes=0-262143", 262144),
        (None, 0),
        ("", 0),
        ("malformed", 0),
    ],
)
def test_google_drive_parse_resumable_range_offset(range_header: str | None, expected: int) -> None:
    assert google_drive_service.parse_resumable_range_offset(range_header) == expected


def test_google_drive_is_retryable_resumable_status() -> None:
    for status_code in (429, 500, 502, 503, 504):
        assert google_drive_service.is_retryable_resumable_status(status_code) is True
    for status_code in (200, 308, 400, 403, 404):
        assert google_drive_service.is_retryable_resumable_status(status_code) is False


@pytest.mark.parametrize(
    ("status_code", "body_text", "expected"),
    [
        (429, None, True),
        (503, None, True),
        (403, '{"error":{"errors":[{"reason":"rateLimitExceeded"}]}}', True),
        (403, '{"error":{"errors":[{"reason":"insufficientPermissions"}]}}', False),
        (403, None, False),
        (200, None, False),
    ],
)
def test_google_drive_is_retryable_resumable_response(
    status_code: int,
    body_text: str | None,
    expected: bool,
) -> None:
    assert google_drive_service.is_retryable_resumable_response(status_code, body_text) is expected


def test_google_drive_builds_resumable_chunk_headers() -> None:
    assert google_drive_service.build_resumable_chunk_headers(
        content_type="application/octet-stream",
        start=262144,
        end=524287,
        total=700000,
        chunk_len=262144,
    ) == {
        "Content-Type": "application/octet-stream",
        "Content-Length": "262144",
        "Content-Range": "bytes 262144-524287/700000",
    }


def test_google_drive_builds_resumable_status_query_headers() -> None:
    assert google_drive_service.build_resumable_status_query_headers(total=700000) == {
        "Content-Range": "bytes */700000",
        "Content-Length": "0",
    }


@pytest.mark.asyncio
async def test_google_drive_uploads_resumable_for_large_files(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 4)
    monkeypatch.setattr(google_drive_service, "DRIVE_RESUMABLE_CHUNK_BYTES", 4)
    source = tmp_path / "report.txt"
    file_bytes = b"hello-drive"
    source.write_bytes(file_bytes)
    session_uri = "https://www.googleapis.com/upload/drive/v3/files?uploadType=resumable&upload_id=sess_1"
    requests: list[tuple[str, str]] = []
    chunks: list[bytes] = []
    content_ranges: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requests.append((request.method, url))
        if request.method == "POST":
            assert "uploadType=resumable" in url
            assert request.url.params["fields"] == "id,name,webViewLink"
            assert request.url.params["supportsAllDrives"] == "true"
            assert request.headers["Authorization"] == "Bearer at-1"
            assert request.headers["Content-Type"] == "application/json; charset=UTF-8"
            assert request.headers["X-Upload-Content-Type"] == "text/plain"
            assert request.headers["X-Upload-Content-Length"] == str(len(file_bytes))
            assert await request.aread() == b'{"name":"report.txt","parents":["folder_123"]}'
            return httpx.Response(200, headers={"Location": session_uri})

        assert request.method == "PUT"
        assert url == session_uri
        assert request.headers["Content-Type"] == "text/plain"
        assert "Transfer-Encoding" not in request.headers
        assert "Authorization" not in request.headers
        chunk = await request.aread()
        content_range = request.headers["Content-Range"]
        chunks.append(chunk)
        content_ranges.append(content_range)
        assert request.headers["Content-Length"] == str(len(chunk))
        if content_range != f"bytes 8-10/{len(file_bytes)}":
            end = int(content_range.split("-", 1)[1].split("/", 1)[0])
            return httpx.Response(308, headers={"Range": f"bytes=0-{end}"})
        return httpx.Response(
            200,
            json={
                "id": "file_789",
                "name": "report.txt",
                "webViewLink": "https://drive.google.com/file/d/file_789/view",
            },
        )

    _install_google_drive_transport(monkeypatch, handler)

    uploaded = await google_drive_service.upload_file(
        access_token="at-1",
        file_path=str(source),
        folder_id="folder_123",
    )

    assert uploaded.id == "file_789"
    assert [method for method, _url in requests] == ["POST", "PUT", "PUT", "PUT"]
    assert requests[1][1] == session_uri
    assert b"".join(chunks) == file_bytes
    assert content_ranges == [
        f"bytes 0-3/{len(file_bytes)}",
        f"bytes 4-7/{len(file_bytes)}",
        f"bytes 8-10/{len(file_bytes)}",
    ]


@pytest.mark.asyncio
async def test_google_drive_resumable_initiation_accepts_201_and_uploads_multiple_chunks(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    monkeypatch.setattr(google_drive_service, "DRIVE_RESUMABLE_CHUNK_BYTES", 3)
    source = tmp_path / "payload"
    file_bytes = b"0123456789"
    source.write_bytes(file_bytes)
    session_uri = "https://www.googleapis.com/upload/session"
    chunks: list[bytes] = []
    content_ranges: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            assert request.headers["X-Upload-Content-Type"] == "application/octet-stream"
            return httpx.Response(201, headers={"Location": session_uri})
        assert request.headers["Content-Type"] == "application/octet-stream"
        chunk = await request.aread()
        content_range = request.headers["Content-Range"]
        chunks.append(chunk)
        content_ranges.append(content_range)
        if content_range != f"bytes 9-9/{len(file_bytes)}":
            end = int(content_range.split("-", 1)[1].split("/", 1)[0])
            return httpx.Response(308, headers={"Range": f"bytes=0-{end}"})
        return httpx.Response(200, json={"id": "file_chunked"})

    _install_google_drive_transport(monkeypatch, handler)

    uploaded = await google_drive_service.upload_file(
        access_token="at-1",
        file_path=str(source),
        folder_id="folder_123",
    )

    assert uploaded.id == "file_chunked"
    assert b"".join(chunks) == file_bytes
    assert content_ranges == ["bytes 0-2/10", "bytes 3-5/10", "bytes 6-8/10", "bytes 9-9/10"]


@pytest.mark.asyncio
async def test_google_drive_resumable_204_without_location_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    source = tmp_path / "payload.bin"
    source.write_bytes(b"large")
    requests: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.method)
        return httpx.Response(204)

    _install_google_drive_transport(monkeypatch, handler)

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        await google_drive_service.upload_file(
            access_token="at-1",
            file_path=str(source),
            folder_id="folder_123",
        )

    assert exc_info.value.code == "missing_resumable_session"
    assert requests == ["POST"]


@pytest.mark.asyncio
async def test_google_drive_resumable_initiation_rejects_redirect(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    source = tmp_path / "payload.bin"
    source.write_bytes(b"large")
    session_uri = "https://www.googleapis.com/upload/session"
    requests: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.method)
        return httpx.Response(302, headers={"Location": session_uri})

    _install_google_drive_transport(monkeypatch, handler)

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        await google_drive_service.upload_file(
            access_token="at-1",
            file_path=str(source),
            folder_id="folder_123",
        )

    assert exc_info.value.status == 302
    assert requests == ["POST"]


@pytest.mark.asyncio
async def test_google_drive_resumable_final_response_missing_id_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    source = tmp_path / "payload.bin"
    source.write_bytes(b"large")
    session_uri = "https://www.googleapis.com/upload/session"

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, headers={"Location": session_uri})
        return httpx.Response(200, json={"name": "payload.bin"})

    _install_google_drive_transport(monkeypatch, handler)

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        await google_drive_service.upload_file(
            access_token="at-1",
            file_path=str(source),
            folder_id="folder_123",
        )

    assert exc_info.value.code == "malformed_response"


@pytest.mark.asyncio
async def test_google_drive_resumable_missing_web_view_link_uses_fallback(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    source = tmp_path / "payload.bin"
    source.write_bytes(b"large")
    session_uri = "https://www.googleapis.com/upload/session"

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, headers={"Location": session_uri})
        return httpx.Response(200, json={"id": "file_without_link"})

    _install_google_drive_transport(monkeypatch, handler)
    destination = FileUploadDestination(
        storage_type=FileStorageType.GOOGLE_DRIVE,
        customer_uri="https://drive.google.com/drive/folders/folder_123",
        sdk_uri="https://drive.google.com/drive/folders/folder_123",
        google_access_token="at-1",
        google_drive_folder_id="folder_123",
    )

    result = await AgentFunction().upload_file_to_customer_storage(
        file_path=str(source),
        destination=destination,
    )

    assert result == "https://drive.google.com/file/d/file_without_link/view"


@pytest.mark.asyncio
async def test_google_drive_resumable_initiation_retries_connect_error(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    source = tmp_path / "payload.bin"
    source.write_bytes(b"large")
    session_uri = "https://www.googleapis.com/upload/session"
    post_calls = 0
    put_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_calls, put_calls
        if request.method == "POST":
            post_calls += 1
            if post_calls == 1:
                raise httpx.ConnectError("connect failed", request=request)
            return httpx.Response(200, headers={"Location": session_uri})
        put_calls += 1
        return httpx.Response(200, json={"id": "file_retry"})

    _install_google_drive_transport(monkeypatch, handler)
    sleep_mock = AsyncMock()
    monkeypatch.setattr(google_drive_service, "_sleep", sleep_mock)

    uploaded = await google_drive_service.upload_file(
        access_token="at-1",
        file_path=str(source),
        folder_id="folder_123",
    )

    assert uploaded.id == "file_retry"
    assert post_calls == 2
    assert put_calls == 1
    sleep_mock.assert_awaited_once_with(1.0)


@pytest.mark.asyncio
async def test_google_drive_resumable_initiation_does_not_retry_read_timeout(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    source = tmp_path / "payload.bin"
    source.write_bytes(b"large")
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise httpx.ReadTimeout("read timed out", request=request)

    _install_google_drive_transport(monkeypatch, handler)
    sleep_mock = AsyncMock()
    monkeypatch.setattr(google_drive_service, "_sleep", sleep_mock)

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        await google_drive_service.upload_file(
            access_token="at-1",
            file_path=str(source),
            folder_id="folder_123",
        )

    assert exc_info.value.code == "ambiguous_upload_status"
    assert calls == 1
    sleep_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_google_drive_resumable_resumes_after_put_transport_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    monkeypatch.setattr(google_drive_service, "DRIVE_RESUMABLE_CHUNK_BYTES", 4)
    source = tmp_path / "payload.bin"
    file_bytes = b"abcdefghijkl"
    source.write_bytes(file_bytes)
    session_uri = "https://www.googleapis.com/upload/session"
    post_calls = 0
    content_ranges: list[str] = []
    query_calls = 0
    failed_once = False

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal failed_once, post_calls, query_calls
        if request.method == "POST":
            post_calls += 1
            return httpx.Response(200, headers={"Location": session_uri})
        content_range = request.headers["Content-Range"]
        content_ranges.append(content_range)
        if content_range == f"bytes */{len(file_bytes)}":
            query_calls += 1
            assert request.headers["Content-Length"] == "0"
            assert await request.aread() == b""
            return httpx.Response(308, headers={"Range": "bytes=0-7"})

        chunk = await request.aread()
        if content_range == f"bytes 0-3/{len(file_bytes)}":
            assert chunk == file_bytes[0:4]
            return httpx.Response(308, headers={"Range": "bytes=0-3"})
        if content_range == f"bytes 4-7/{len(file_bytes)}" and not failed_once:
            failed_once = True
            assert chunk == file_bytes[4:8]
            raise httpx.ReadTimeout("read timed out", request=request)
        assert content_range == f"bytes 8-11/{len(file_bytes)}"
        assert chunk == file_bytes[8:12]
        return httpx.Response(200, json={"id": "file_resumed"})

    _install_google_drive_transport(monkeypatch, handler)

    uploaded = await google_drive_service.upload_file(
        access_token="at-1",
        file_path=str(source),
        folder_id="folder_123",
    )

    assert uploaded.id == "file_resumed"
    assert post_calls == 1
    assert query_calls == 1
    assert content_ranges == ["bytes 0-3/12", "bytes 4-7/12", "bytes */12", "bytes 8-11/12"]


@pytest.mark.asyncio
async def test_google_drive_resumable_requeries_offset_after_double_transport_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    monkeypatch.setattr(google_drive_service, "DRIVE_RESUMABLE_CHUNK_BYTES", 4)
    source = tmp_path / "payload.bin"
    file_bytes = b"abcdefgh"
    source.write_bytes(file_bytes)
    session_uri = "https://www.googleapis.com/upload/session"
    content_ranges: list[str] = []
    query_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal query_calls
        if request.method == "POST":
            return httpx.Response(200, headers={"Location": session_uri})
        content_range = request.headers["Content-Range"]
        content_ranges.append(content_range)
        if content_range == f"bytes */{len(file_bytes)}":
            query_calls += 1
            if query_calls == 1:
                raise httpx.ReadTimeout("status query timed out", request=request)
            return httpx.Response(308, headers={"Range": "bytes=0-3"})
        if content_range == f"bytes 0-3/{len(file_bytes)}":
            raise httpx.ReadTimeout("chunk response timed out", request=request)
        assert content_range == f"bytes 4-7/{len(file_bytes)}"
        return httpx.Response(200, json={"id": "file_requeried"})

    _install_google_drive_transport(monkeypatch, handler)
    sleep_mock = AsyncMock()
    monkeypatch.setattr(google_drive_service, "_sleep", sleep_mock)

    uploaded = await google_drive_service.upload_file(
        access_token="at-1",
        file_path=str(source),
        folder_id="folder_123",
    )

    assert uploaded.id == "file_requeried"
    assert content_ranges == ["bytes 0-3/8", "bytes */8", "bytes */8", "bytes 4-7/8"]
    sleep_mock.assert_awaited_once_with(1.0)


@pytest.mark.asyncio
async def test_google_drive_resumable_resumes_after_chunk_5xx(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    monkeypatch.setattr(google_drive_service, "DRIVE_RESUMABLE_CHUNK_BYTES", 4)
    source = tmp_path / "payload.bin"
    file_bytes = b"abcdefgh"
    source.write_bytes(file_bytes)
    session_uri = "https://www.googleapis.com/upload/session"
    chunk_ranges: list[str] = []
    query_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal query_calls
        if request.method == "POST":
            return httpx.Response(200, headers={"Location": session_uri})
        content_range = request.headers["Content-Range"]
        if content_range == f"bytes */{len(file_bytes)}":
            query_calls += 1
            return httpx.Response(308, headers={"Range": "bytes=0-3"})

        chunk_ranges.append(content_range)
        if content_range == f"bytes 0-3/{len(file_bytes)}":
            return httpx.Response(503, text="temporarily unavailable")
        assert content_range == f"bytes 4-7/{len(file_bytes)}"
        return httpx.Response(200, json={"id": "file_resumed_after_503"})

    _install_google_drive_transport(monkeypatch, handler)

    uploaded = await google_drive_service.upload_file(
        access_token="at-1",
        file_path=str(source),
        folder_id="folder_123",
    )

    assert uploaded.id == "file_resumed_after_503"
    assert query_calls == 1
    assert chunk_ranges == ["bytes 0-3/8", "bytes 4-7/8"]


@pytest.mark.asyncio
async def test_google_drive_resumable_resumes_after_chunk_429(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    monkeypatch.setattr(google_drive_service, "DRIVE_RESUMABLE_CHUNK_BYTES", 4)
    source = tmp_path / "payload.bin"
    file_bytes = b"abcdefgh"
    source.write_bytes(file_bytes)
    session_uri = "https://www.googleapis.com/upload/session"
    chunk_ranges: list[str] = []
    query_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal query_calls
        if request.method == "POST":
            return httpx.Response(200, headers={"Location": session_uri})
        content_range = request.headers["Content-Range"]
        if content_range == f"bytes */{len(file_bytes)}":
            query_calls += 1
            return httpx.Response(308, headers={"Range": "bytes=0-3"})

        chunk_ranges.append(content_range)
        if content_range == f"bytes 0-3/{len(file_bytes)}":
            return httpx.Response(429, text="rate limited")
        assert content_range == f"bytes 4-7/{len(file_bytes)}"
        return httpx.Response(200, json={"id": "file_resumed_after_429"})

    _install_google_drive_transport(monkeypatch, handler)
    sleep_mock = AsyncMock()
    monkeypatch.setattr(google_drive_service, "_sleep", sleep_mock)

    uploaded = await google_drive_service.upload_file(
        access_token="at-1",
        file_path=str(source),
        folder_id="folder_123",
    )

    assert uploaded.id == "file_resumed_after_429"
    assert query_calls == 1
    assert chunk_ranges == ["bytes 0-3/8", "bytes 4-7/8"]
    sleep_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_google_drive_resumable_resumes_after_chunk_rate_limit_403(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    monkeypatch.setattr(google_drive_service, "DRIVE_RESUMABLE_CHUNK_BYTES", 4)
    source = tmp_path / "payload.bin"
    file_bytes = b"abcdefgh"
    source.write_bytes(file_bytes)
    session_uri = "https://www.googleapis.com/upload/session"
    content_ranges: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, headers={"Location": session_uri})
        content_range = request.headers["Content-Range"]
        content_ranges.append(content_range)
        if content_range == f"bytes */{len(file_bytes)}":
            return httpx.Response(308, headers={"Range": "bytes=0-3"})
        if content_range == f"bytes 0-3/{len(file_bytes)}":
            return httpx.Response(
                403,
                json={"error": {"errors": [{"reason": "userRateLimitExceeded"}], "message": "rate limited"}},
            )
        assert content_range == f"bytes 4-7/{len(file_bytes)}"
        return httpx.Response(200, json={"id": "file_resumed_after_403"})

    _install_google_drive_transport(monkeypatch, handler)
    sleep_mock = AsyncMock()
    monkeypatch.setattr(google_drive_service, "_sleep", sleep_mock)

    uploaded = await google_drive_service.upload_file(
        access_token="at-1",
        file_path=str(source),
        folder_id="folder_123",
    )

    assert uploaded.id == "file_resumed_after_403"
    assert content_ranges == ["bytes 0-3/8", "bytes */8", "bytes 4-7/8"]
    sleep_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_google_drive_resumable_non_rate_limit_403_is_fatal(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    monkeypatch.setattr(google_drive_service, "DRIVE_RESUMABLE_CHUNK_BYTES", 4)
    source = tmp_path / "payload.bin"
    source.write_bytes(b"abcdefgh")
    session_uri = "https://www.googleapis.com/upload/session"
    chunk_ranges: list[str] = []
    query_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal query_calls
        if request.method == "POST":
            return httpx.Response(200, headers={"Location": session_uri})
        content_range = request.headers["Content-Range"]
        if content_range == "bytes */8":
            query_calls += 1
            return httpx.Response(308, headers={"Range": "bytes=0-3"})

        chunk_ranges.append(content_range)
        return httpx.Response(
            403,
            json={"error": {"message": "forbidden", "errors": [{"reason": "insufficientPermissions"}]}},
        )

    _install_google_drive_transport(monkeypatch, handler)

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        await google_drive_service.upload_file(
            access_token="at-1",
            file_path=str(source),
            folder_id="folder_123",
        )

    assert exc_info.value.status == 403
    assert query_calls == 0
    assert chunk_ranges == ["bytes 0-3/8"]


@pytest.mark.asyncio
async def test_google_drive_resumable_commit_but_response_lost_does_not_exhaust(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    monkeypatch.setattr(google_drive_service, "DRIVE_RESUMABLE_CHUNK_BYTES", 2)
    monkeypatch.setattr(google_drive_service.settings, "GOOGLE_DRIVE_API_MAX_RETRIES", 3)
    source = tmp_path / "payload.bin"
    file_bytes = b"abcdefgh"
    source.write_bytes(file_bytes)
    session_uri = "https://www.googleapis.com/upload/session"
    committed_offset = 0
    chunk_calls = 0
    query_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal chunk_calls, committed_offset, query_calls
        if request.method == "POST":
            return httpx.Response(200, headers={"Location": session_uri})
        content_range = request.headers["Content-Range"]
        if content_range == f"bytes */{len(file_bytes)}":
            query_calls += 1
            if committed_offset == len(file_bytes):
                return httpx.Response(200, json={"id": "file_committed"})
            return httpx.Response(308, headers={"Range": f"bytes=0-{committed_offset - 1}"})

        chunk_calls += 1
        start_text, remainder = content_range.removeprefix("bytes ").split("-", 1)
        end_text = remainder.split("/", 1)[0]
        assert int(start_text) == committed_offset
        committed_offset = int(end_text) + 1
        raise httpx.ReadTimeout("read timed out", request=request)

    _install_google_drive_transport(monkeypatch, handler)

    uploaded = await google_drive_service.upload_file(
        access_token="at-1",
        file_path=str(source),
        folder_id="folder_123",
    )

    assert uploaded.id == "file_committed"
    assert chunk_calls == 4
    assert query_calls == 4


@pytest.mark.asyncio
async def test_google_drive_resumable_final_chunk_completion_reconciled_after_lost_response(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    monkeypatch.setattr(google_drive_service, "DRIVE_RESUMABLE_CHUNK_BYTES", 4)
    monkeypatch.setattr(google_drive_service.settings, "GOOGLE_DRIVE_API_MAX_RETRIES", 1)
    source = tmp_path / "payload.bin"
    file_bytes = b"abcdefgh"
    source.write_bytes(file_bytes)
    session_uri = "https://www.googleapis.com/upload/session"
    chunk_ranges: list[str] = []
    query_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal query_calls
        if request.method == "POST":
            return httpx.Response(200, headers={"Location": session_uri})
        content_range = request.headers["Content-Range"]
        if content_range == f"bytes */{len(file_bytes)}":
            query_calls += 1
            return httpx.Response(200, json={"id": "file_completed"})

        chunk_ranges.append(content_range)
        if content_range == f"bytes 0-3/{len(file_bytes)}":
            return httpx.Response(308, headers={"Range": "bytes=0-3"})
        assert content_range == f"bytes 4-7/{len(file_bytes)}"
        raise httpx.ReadTimeout("read timed out", request=request)

    _install_google_drive_transport(monkeypatch, handler)

    uploaded = await google_drive_service.upload_file(
        access_token="at-1",
        file_path=str(source),
        folder_id="folder_123",
    )

    assert uploaded.id == "file_completed"
    assert query_calls == 1
    assert chunk_ranges == ["bytes 0-3/8", "bytes 4-7/8"]


@pytest.mark.asyncio
async def test_google_drive_resumable_non_advancing_308_bails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    monkeypatch.setattr(google_drive_service, "DRIVE_RESUMABLE_CHUNK_BYTES", 4)
    monkeypatch.setattr(google_drive_service.settings, "GOOGLE_DRIVE_API_MAX_RETRIES", 2)
    source = tmp_path / "payload.bin"
    source.write_bytes(b"abcdefgh")
    session_uri = "https://www.googleapis.com/upload/session"
    chunk_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal chunk_calls
        if request.method == "POST":
            return httpx.Response(200, headers={"Location": session_uri})
        chunk_calls += 1
        return httpx.Response(308, headers={"Range": "bytes=0-3"})

    _install_google_drive_transport(monkeypatch, handler)
    sleep_mock = AsyncMock()
    monkeypatch.setattr(google_drive_service, "_sleep", sleep_mock)

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        await asyncio.wait_for(
            google_drive_service.upload_file(
                access_token="at-1",
                file_path=str(source),
                folder_id="folder_123",
            ),
            timeout=1,
        )

    assert exc_info.value.status == 503
    assert exc_info.value.code == "resumable_upload_failed"
    assert chunk_calls == 3
    sleep_mock.assert_awaited_once_with(1.0)


@pytest.mark.asyncio
async def test_google_drive_resumable_malformed_range_after_progress_does_not_rewind(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    monkeypatch.setattr(google_drive_service, "DRIVE_RESUMABLE_CHUNK_BYTES", 4)
    monkeypatch.setattr(google_drive_service.settings, "GOOGLE_DRIVE_API_MAX_RETRIES", 2)
    source = tmp_path / "payload.bin"
    source.write_bytes(b"abcdefgh")
    session_uri = "https://www.googleapis.com/upload/session"
    content_ranges: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, headers={"Location": session_uri})
        content_ranges.append(request.headers["Content-Range"])
        if len(content_ranges) == 1:
            return httpx.Response(308, headers={"Range": "bytes=0-3"})
        return httpx.Response(308)

    _install_google_drive_transport(monkeypatch, handler)
    sleep_mock = AsyncMock()
    monkeypatch.setattr(google_drive_service, "_sleep", sleep_mock)

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        await google_drive_service.upload_file(
            access_token="at-1",
            file_path=str(source),
            folder_id="folder_123",
        )

    assert exc_info.value.code == "resumable_upload_failed"
    assert content_ranges == ["bytes 0-3/8", "bytes 4-7/8", "bytes 4-7/8"]
    sleep_mock.assert_awaited_once_with(1.0)


@pytest.mark.asyncio
async def test_google_drive_resumable_query_reports_already_complete(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    monkeypatch.setattr(google_drive_service, "DRIVE_RESUMABLE_CHUNK_BYTES", 4)
    source = tmp_path / "payload.bin"
    file_bytes = b"abcdefgh"
    source.write_bytes(file_bytes)
    session_uri = "https://www.googleapis.com/upload/session"
    chunk_ranges: list[str] = []
    query_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal query_calls
        if request.method == "POST":
            return httpx.Response(200, headers={"Location": session_uri})
        content_range = request.headers["Content-Range"]
        if content_range == f"bytes */{len(file_bytes)}":
            query_calls += 1
            return httpx.Response(200, json={"id": "file_already_complete"})

        chunk_ranges.append(content_range)
        if content_range == f"bytes 0-3/{len(file_bytes)}":
            return httpx.Response(308, headers={"Range": "bytes=0-3"})
        raise httpx.ReadTimeout("read timed out", request=request)

    _install_google_drive_transport(monkeypatch, handler)

    uploaded = await google_drive_service.upload_file(
        access_token="at-1",
        file_path=str(source),
        folder_id="folder_123",
    )

    assert uploaded.id == "file_already_complete"
    assert query_calls == 1
    assert chunk_ranges == ["bytes 0-3/8", "bytes 4-7/8"]


@pytest.mark.asyncio
async def test_google_drive_resumable_exhausts_attempts_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 1)
    monkeypatch.setattr(google_drive_service, "DRIVE_RESUMABLE_CHUNK_BYTES", 4)
    monkeypatch.setattr(google_drive_service.settings, "GOOGLE_DRIVE_API_MAX_RETRIES", 3)
    source = tmp_path / "payload.bin"
    source.write_bytes(b"abcdefgh")
    session_uri = "https://www.googleapis.com/upload/session"
    chunk_calls = 0
    query_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal chunk_calls, query_calls
        if request.method == "POST":
            return httpx.Response(200, headers={"Location": session_uri})
        if request.headers["Content-Range"] == "bytes */8":
            query_calls += 1
            raise httpx.ReadTimeout("status query timed out", request=request)
        chunk_calls += 1
        raise httpx.ReadTimeout("read timed out", request=request)

    _install_google_drive_transport(monkeypatch, handler)
    sleep_mock = AsyncMock()
    monkeypatch.setattr(google_drive_service, "_sleep", sleep_mock)

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        await google_drive_service.upload_file(
            access_token="at-1",
            file_path=str(source),
            folder_id="folder_123",
        )

    assert exc_info.value.status == 503
    assert exc_info.value.code == "resumable_upload_failed"
    assert chunk_calls == 1
    assert query_calls == 3
    sleep_mock.assert_has_awaits([call(1.0), call(2.0)])
    assert sleep_mock.await_count == 2


@pytest.mark.asyncio
async def test_google_drive_resumable_missing_location_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 4)
    source = tmp_path / "report.txt"
    source.write_text("hello-drive")

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        return httpx.Response(200)

    _install_google_drive_transport(monkeypatch, handler)

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        await google_drive_service.upload_file(
            access_token="at-1",
            file_path=str(source),
            folder_id="folder_123",
        )

    assert exc_info.value.status == 502
    assert exc_info.value.code == "missing_resumable_session"


@pytest.mark.asyncio
async def test_google_drive_resumable_malformed_final_response_raises(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
) -> None:
    monkeypatch.setattr(google_drive_service, "DRIVE_MULTIPART_FILE_MAX_BYTES", 4)
    source = tmp_path / "report.txt"
    source.write_text("hello-drive")
    session_uri = "https://www.googleapis.com/upload/session"

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, headers={"Location": session_uri})
        assert request.method == "PUT"
        return httpx.Response(200, content=b"not json")

    _install_google_drive_transport(monkeypatch, handler)

    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        await google_drive_service.upload_file(
            access_token="at-1",
            file_path=str(source),
            folder_id="folder_123",
        )

    assert exc_info.value.code == "malformed_response"


def test_google_drive_extracts_resumable_session_uri_case_insensitively() -> None:
    assert (
        google_drive_service.extract_resumable_session_uri({"location": "https://www.googleapis.com/upload/session"})
        == "https://www.googleapis.com/upload/session"
    )


def test_google_drive_resumable_session_uri_accepts_googleapis_subdomain() -> None:
    session_uri = "https://storage.googleapis.com/upload/session"

    assert google_drive_service.extract_resumable_session_uri({"Location": session_uri}) == session_uri


@pytest.mark.parametrize(
    "session_uri",
    [
        "https://googleapis.com.evil.com/upload",
        "https://user@evil.com/upload",
        "https://user@www.googleapis.com/upload",
        "https://www.googleapis.com:444/upload",
        "https://evil.example.com/upload",
        "http://www.googleapis.com/upload",
    ],
)
def test_google_drive_resumable_session_uri_rejects_ssrf_variants(session_uri: str) -> None:
    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        google_drive_service.extract_resumable_session_uri({"Location": session_uri})

    assert exc_info.value.code == "invalid_resumable_session"


@pytest.mark.asyncio
async def test_google_drive_list_folder_lists_at_most_the_cap_in_one_call(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    cap = google_drive_service.DRIVE_LIST_FOLDER_MAX_RESULTS
    page_sizes: list[int] = []
    resource_key_headers: list[str | None] = []
    empty_pages: list[bool] = []
    search_requests: list[dict[str, str]] = []
    searching = [True]
    search_mode = ["invoice"]

    def handler(request: httpx.Request) -> httpx.Response:
        resource_key_headers.append(request.headers.get("X-Goog-Drive-Resource-Keys"))
        if request.url.path == "/drive/v3/files/folder_1":
            return httpx.Response(
                200,
                json={
                    "id": "folder_1",
                    "mimeType": google_drive_service.GOOGLE_FOLDER_MIME_TYPE,
                    **({"driveId": "drive_1"} if searching else {}),
                },
            )
        assert request.url.path == "/drive/v3/files"
        if searching:
            search_requests.append(dict(request.url.params))
            if search_mode[0] == "missing":
                return httpx.Response(200, json={"files": []})
            if search_mode[0] == "incomplete":
                return httpx.Response(200, json={"files": [], "incompleteSearch": True})
            if search_mode[0] == "page_limit":
                return httpx.Response(200, json={"files": [], "nextPageToken": "next"})
            if "pageToken" not in request.url.params:
                return httpx.Response(
                    200, json={"files": [{"id": "other", "name": "Unrelated"}], "nextPageToken": "next"}
                )
            name = "HelloWorld" if search_mode[0] == "substring" else "Monthly invoice's report"
            return httpx.Response(200, json={"files": [{"id": "file_1", "name": name}]})
        page_size = int(request.url.params["pageSize"])
        page_sizes.append(page_size)
        if empty_pages:
            return httpx.Response(200, json={"files": [], "nextPageToken": "again"})
        # Like Drive, return at most 1,000 items a page, from a folder that always has more.
        files = [
            {"id": f"f{len(page_sizes)}_{i}", "name": "item", "resourceKey": "child_key"}
            for i in range(min(page_size, 1000))
        ]
        return httpx.Response(200, json={"files": files, "nextPageToken": f"page_{len(page_sizes)}"})

    _install_google_drive_transport(monkeypatch, handler)

    found = await google_drive_service.find_files(
        access_token="token", name="invoice's", folder="folder_1", kind="Files and folders", max_results=10
    )
    assert found["count"] == 1 and found["items"][0]["id"] == "file_1"
    assert search_requests[0]["q"] == "trashed = false and 'folder_1' in parents"
    assert search_requests[0]["corpora"] == "drive" and search_requests[1]["pageToken"] == "next"
    search_mode[0] = "substring"
    substring = await google_drive_service.find_files(
        access_token="token", name="world", folder="", kind="Files", max_results=1
    )
    assert substring["count"] == 1 and substring["items"][0]["name"] == "HelloWorld"
    search_mode[0] = "missing"
    missing = await google_drive_service.find_files(
        access_token="token", name="missing", folder="", kind="Folders", max_results=10
    )
    assert missing == {"items": [], "count": 0}
    assert search_requests[-1]["corpora"] == "allDrives" and "mimeType =" in search_requests[-1]["q"]
    search_mode[0] = "incomplete"
    with pytest.raises(google_drive_service.GoogleDriveAPIError) as incomplete:
        await google_drive_service.find_files(
            access_token="token", name="incomplete", folder="", kind="Files", max_results=10
        )
    assert incomplete.value.code == "incompleteSearch" and "mimeType !=" in search_requests[-1]["q"]
    search_mode[0] = "page_limit"
    with pytest.raises(google_drive_service.GoogleDriveAPIError) as search_limit:
        await google_drive_service.find_files(
            access_token="token", name="world", folder="", kind="Files", max_results=1
        )
    assert search_limit.value.code == "pageLimitExceeded"
    search_mode[0] = "invoice"

    from skyvern.forge.sdk.integrations import action_runners

    async def search_token(*args: Any, **kwargs: Any) -> str:
        return "token"

    monkeypatch.setattr(action_runners, "resolve_account_token", search_token)
    monkeypatch.setattr(SettingsManager.get_settings(), "WORKFLOW_INTEGRATION_UPDATES_ENABLED", False)
    with pytest.raises(action_runners.ActionRunFailed, match="not available"):
        await action_runners.run_google_drive_folder_action("org", "account", "search", {"name_contains": "invoice"})
    monkeypatch.setattr(SettingsManager.get_settings(), "WORKFLOW_INTEGRATION_UPDATES_ENABLED", True)
    output = await action_runners.run_google_drive_folder_action(
        "org", "account", "search", {"name_contains": "invoice"}
    )
    assert output["items"][0]["id"] == "file_1"
    with pytest.raises(action_runners.ActionRunFailed, match="not available"):
        await action_runners.run_google_drive_folder_action(
            "org",
            "broker",
            "search",
            {"name_contains": "invoice"},
            action_runners.ActionRunContext("run", "block", "token", True),
        )
    searching.clear()
    resource_key_headers.clear()

    listed = await google_drive_service.list_folder(access_token="token", folder="folder_1", max_results=50_000)

    assert max(page_sizes) <= cap
    assert (listed["count"], len(listed["files"]), listed["has_more"]) == (cap, cap, True)
    assert set(resource_key_headers) == {None} and "resource_key" not in listed["files"][0]
    resource_key_headers.clear()
    keyed = await google_drive_service.list_folder(
        access_token="token", folder="folder_1", max_results=1, resource_key="folder_key", include_resource_keys=True
    )
    assert set(resource_key_headers) == {"folder_1/folder_key"} and len(resource_key_headers) == 2
    assert keyed["files"][0]["resource_key"] == "child_key"
    folder_link = "https://drive.google.com/drive/folders/folder_1?resourcekey=link_key"
    for explicit_key, expected_header in ((None, "folder_1/link_key"), ("folder_key", "folder_1/folder_key")):
        resource_key_headers.clear()
        await google_drive_service.list_folder(
            access_token="token", folder=folder_link, max_results=1, resource_key=explicit_key
        )
        assert resource_key_headers == [expected_header, expected_header]
    with pytest.raises(ValueError, match="resource key"):
        await google_drive_service.list_folder(access_token="token", folder="folder_1", resource_key="bad!")
    page_sizes.clear()
    empty_pages.append(True)
    with pytest.raises(google_drive_service.GoogleDriveAPIError) as page_limit:
        await google_drive_service.list_folder(access_token="token", folder="folder_1")
    assert page_limit.value.code == "pageLimitExceeded" and "pages without finishing" in str(page_limit.value)
    assert len(page_sizes) == google_drive_service.DRIVE_LIST_FOLDER_MAX_PAGES
    assert (
        await google_drive_service.get_item(
            access_token="token", item="https://drive.google.com/drive/folders/folder_1"
        )
    )["id"] == "folder_1"

    from skyvern.forge.sdk.routes import google_drive as drive_routes

    async def mint(*args: Any, **kwargs: Any) -> str:
        return "token"

    monkeypatch.setattr(drive_routes, "_mint_access_token", mint)
    item_response = await drive_routes.get_item(
        item_id="folder_1", credential_id="account", current_org=SimpleNamespace(organization_id="org")
    )
    assert item_response.model_dump() == {
        "id": "folder_1",
        "name": "folder_1",
        "is_folder": True,
        "web_view_link": None,
    }
    resource_key_headers.clear()
    await drive_routes.get_item(
        item_id="folder_1",
        credential_id="account",
        current_org=SimpleNamespace(organization_id="org"),
        resource_key="item_key",
    )
    assert resource_key_headers == ["folder_1/item_key"]
    with pytest.raises(HTTPException) as bad_resource_key:
        await drive_routes.get_item(
            item_id="folder_1",
            credential_id="account",
            current_org=SimpleNamespace(organization_id="org"),
            resource_key="bad!",
        )
    assert bad_resource_key.value.status_code == 400

    async def nango_ids(_organization_id: str, connection_ids: set[str]) -> set[str]:
        return {connection_id for connection_id in connection_ids if connection_id == "connected-drive"}

    async def nango_item(**kwargs: Any) -> dict[str, Any]:
        return {"id": kwargs["item"], "name": "from-nango", "mimeType": "application/pdf"}

    async def nango_files(**_kwargs: Any) -> google_drive_service.DriveFilesPage:
        return google_drive_service.DriveFilesPage(
            files=[{"id": "nango-file", "name": "from-nango", "is_folder": False}],
            next_page_token="nango-next",
        )

    monkeypatch.setattr(app.AGENT_FUNCTION, "nango_connection_ids", nango_ids)
    monkeypatch.setattr(app.AGENT_FUNCTION, "get_nango_google_drive_item", nango_item)
    monkeypatch.setattr(app.AGENT_FUNCTION, "list_nango_google_drive_files", nango_files)
    monkeypatch.setattr(
        drive_routes,
        "get_request_principal",
        lambda: SimpleNamespace(organization_id="org"),
    )
    monkeypatch.setattr(drive_shared_drive_search, "drive_shared_drive_search_enabled", AsyncMock(return_value=False))
    nango_item_response = await drive_routes.get_item(
        item_id="nango-file", credential_id="connected-drive", current_org=SimpleNamespace(organization_id="org")
    )
    nango_list_response = await drive_routes.list_files(
        credential_id="connected-drive", current_org=SimpleNamespace(organization_id="org")
    )
    assert nango_item_response.model_dump() == {
        "id": "nango-file",
        "name": "from-nango",
        "is_folder": False,
        "web_view_link": None,
    }
    assert nango_list_response.model_dump(exclude_unset=True) == {
        "files": [{"id": "nango-file", "name": "from-nango"}],
        "next_page_token": "user:nango-next",
    }

    async def database_unavailable(*_args: Any, **_kwargs: Any) -> set[str]:
        raise SQLAlchemyError("database unavailable")

    monkeypatch.setattr(app.AGENT_FUNCTION, "nango_connection_ids", database_unavailable)
    for route_call in (
        drive_routes.get_item(
            item_id="folder_1", credential_id="account", current_org=SimpleNamespace(organization_id="org")
        ),
        drive_routes.list_files(credential_id="account", current_org=SimpleNamespace(organization_id="org")),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await route_call
        assert (exc_info.value.status_code, exc_info.value.detail, exc_info.value.headers) == (
            503,
            "Database unavailable",
            {"Cache-Control": "no-store"},
        )
    monkeypatch.setattr(app.AGENT_FUNCTION, "nango_connection_ids", nango_ids)

    # A folder download must follow pages, skip subfolders unless requested, deduplicate, and report failures.
    from skyvern.forge.sdk.integrations import action_runners
    from skyvern.forge.sdk.integrations.google import drive_download

    native_references: list[str] = []

    async def token(organization_id: str, connection_id: str, required_scopes: list[str], *, api: str) -> str:
        native_references.append(connection_id)
        return "token"

    async def credentials(*args: Any, **kwargs: Any) -> list[Any]:
        return [
            SimpleNamespace(
                id="account",
                credential_name="Work Drive",
                email_address="ops@example.com",
                state=google_oauth_service.STATE_ACTIVE,
                scopes_granted=list(google_oauth_service.GOOGLE_DRIVE_SCOPES),
            )
        ]

    async def item(*, access_token: str, item: str) -> dict[str, Any]:
        if item == "bad":
            raise google_drive_service.GoogleDriveAPIError(status=403, code="forbidden", message="private")
        return {
            "id": item,
            "mimeType": google_drive_service.GOOGLE_FOLDER_MIME_TYPE if item in ("root", "sub") else "application/pdf",
        }

    def listed(
        item_id: str, *, is_folder: bool = False, grant: str | None = None, resource_key: str | None = None
    ) -> dict[str, Any]:
        return {
            "id": item_id,
            "name": item_id if is_folder else f"{item_id}.pdf",
            "mime_type": google_drive_service.GOOGLE_FOLDER_MIME_TYPE if is_folder else "application/pdf",
            "size": None if is_folder else 4,
            "is_folder": is_folder,
            **({"selection_grant": grant} if grant else {}),
            **({"resource_key": resource_key} if resource_key else {}),
        }

    async def folder(
        *, access_token: str, folder: str, max_results: int, page_token: str | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        if folder == "root" and page_token is None:
            return {"files": [listed("a"), listed("sub", is_folder=True)], "next_page_token": "next"}
        if folder == "root":
            return {"files": [listed("bad"), listed("a")]}
        return {"files": [listed("c")]}

    async def download(*, file_id: str, output_dir: str, **kwargs: Any) -> str:
        if file_id == "bad":
            raise google_drive_service.GoogleDriveAPIError(status=403, code="forbidden", message="private")
        path = Path(output_dir) / file_id
        path.write_text("data")
        return str(path)

    monkeypatch.setattr(action_runners, "resolve_account_token", token)
    monkeypatch.setattr(drive_download, "resolve_account_token", token)
    monkeypatch.setattr(google_oauth_service, "get_visible_credentials_for_org", credentials)
    monkeypatch.setattr(google_drive_service, "get_item", item)
    monkeypatch.setattr(google_drive_service, "list_folder", folder)
    monkeypatch.setattr(google_drive_service, "download_file", download)
    native_folder = await action_runners.run_google_drive_folder_action(
        "org",
        "ops@example.com",
        "list_folder",
        {"google_drive_folder_id": "root", "_nango_drive": False},
    )
    native_download = await drive_download.download_selected_items(
        organization_id="org",
        connection_id="Work Drive",
        references=["a"],
        recursive=False,
        output_dir=str(tmp_path),
    )
    native_folder_download = await drive_download.download_selected_items(
        organization_id="org",
        connection_id="Work Drive",
        references=["root"],
        recursive=False,
        output_dir=str(tmp_path),
    )
    assert native_folder["files"][0]["id"] == "a"
    assert {file["id"] for file in native_download["files"]} == {"a"}
    assert {file["id"] for file in native_folder_download["files"]} == {"a"}
    assert native_folder_download["errors"] == [{"item": "bad", "error": "forbidden"}]
    assert native_references == ["ops@example.com", "Work Drive", "Work Drive"]

    async def nango_download(**kwargs: Any) -> str:
        return await download(file_id=kwargs["file_id"], output_dir=kwargs["output_dir"])

    monkeypatch.setattr(app.AGENT_FUNCTION, "get_google_drive_item_for_run", nango_item)
    monkeypatch.setattr(app.AGENT_FUNCTION, "download_google_drive_file_for_run", nango_download)
    nango_downloaded = await drive_download.download_selected_items(
        organization_id="org",
        connection_id="connected-drive",
        references=["nango-file"],
        recursive=False,
        output_dir=str(tmp_path),
        workflow_run_id="wr",
        workflow_run_block_id="wrb",
        hop_token="hop",
        nango_drive=True,
    )
    assert {file["id"] for file in nango_downloaded["files"]} == {"nango-file"}
    assert native_references == ["ops@example.com", "Work Drive", "Work Drive"]

    async def nango_recursive_item(**kwargs: Any) -> dict[str, Any]:
        item_id = google_drive_service.extract_item_reference(kwargs["item"]).file_id
        if item_id == "child":
            raise AssertionError("listed children must not be fetched again")
        return {
            "id": item_id,
            "mimeType": google_drive_service.GOOGLE_FOLDER_MIME_TYPE if item_id == "nango-root" else "application/pdf",
        }

    async def nango_recursive_list(**kwargs: Any) -> dict[str, Any]:
        if (kwargs["folder"], kwargs["selection_grant"], kwargs["resource_key"]) != ("nango-root", None, "root-key"):
            raise google_drive_service.GoogleDriveAPIError(status=404, code="not_found", message="not found")
        return {"files": [listed("child", grant="child-grant", resource_key="child-key")]}

    async def nango_recursive_download(**kwargs: Any) -> str:
        if (kwargs["file_id"], kwargs["selection_grant"], kwargs["resource_key"]) != (
            "child",
            "child-grant",
            "child-key",
        ):
            raise google_drive_service.GoogleDriveAPIError(status=404, code="not_found", message="not found")
        return await download(file_id=kwargs["file_id"], output_dir=kwargs["output_dir"])

    monkeypatch.setattr(app.AGENT_FUNCTION, "get_google_drive_item_for_run", nango_recursive_item)
    monkeypatch.setattr(app.AGENT_FUNCTION, "list_google_drive_folder_for_run", nango_recursive_list)
    monkeypatch.setattr(app.AGENT_FUNCTION, "download_google_drive_file_for_run", nango_recursive_download)
    nango_recursive = await drive_download.download_selected_items(
        organization_id="org",
        connection_id="connected-drive",
        references=["https://drive.google.com/drive/folders/nango-root?resourcekey=root-key"],
        recursive=True,
        output_dir=str(tmp_path),
        workflow_run_id="wr",
        workflow_run_block_id="wrb",
        hop_token="hop",
        nango_drive=True,
    )
    assert {file["id"] for file in nango_recursive["files"]} == {"child"}
    assert nango_recursive["errors"] == []

    with monkeypatch.context() as disconnected:
        disconnected.setattr(
            drive_download,
            "download_selected_items",
            AsyncMock(return_value={"files": [], "errors": [{"item": "child", "error": "connection_not_restorable"}]}),
        )
        with pytest.raises(action_runners.ActionRunFailed) as refusal:
            await drive_download.run_drive_download(
                "org",
                "connected-drive",
                "download",
                {"items": ["child"]},
                action_runners.ActionRunContext("run", "block", "token", True),
            )
        assert (
            refusal.value.reason
            == "Connect the account directly on the Integrations page, then ensure it is selected again in your workflow."
        )
        assert (
            refusal.value.output is not None
            and refusal.value.output["errors"][0]["error"] == "connection_not_restorable"
        )

    for recursive, expected in ((False, {"a"}), (True, {"a", "c"})):
        result = await drive_download.download_selected_items(
            organization_id="org",
            connection_id="account",
            references=["root"],
            recursive=recursive,
            output_dir=str(tmp_path),
        )
        assert {file["id"] for file in result["files"]} == expected
        assert result["errors"] == [{"item": "bad", "error": "forbidden"}]

    async def narrow_credentials(*args: Any, **kwargs: Any) -> list[Any]:
        return [
            SimpleNamespace(
                id="account",
                state=google_oauth_service.STATE_ACTIVE,
                scopes_granted=[google_oauth_service.GOOGLE_DRIVE_FILE_SCOPE],
            )
        ]

    monkeypatch.setattr(google_oauth_service, "get_visible_credentials_for_org", narrow_credentials)
    result = await drive_download.download_selected_items(
        organization_id="org", connection_id="account", references=["root"], recursive=True, output_dir=str(tmp_path)
    )
    assert result == {"files": [], "errors": [{"item": "root", "error": "folder_requires_full_drive_scope"}]}


def test_google_drive_maps_insufficient_scope_to_reconnect() -> None:
    response = httpx.Response(
        403,
        json={
            "error": {
                "message": "Request had insufficient authentication scopes.",
                "errors": [{"reason": "insufficientPermissions"}],
            }
        },
    )
    with pytest.raises(google_drive_service.GoogleDriveAPIError) as exc_info:
        google_drive_service._raise_for_error(response)

    assert exc_info.value.status == 403
    assert exc_info.value.code == "reconnect_required"


@pytest.mark.asyncio
async def test_resolve_client_config_prefers_org_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    config = google_oauth_service.GoogleOAuthClientConfig(
        client_id="org-client",
        client_secret="org-secret",
        redirect_uris=["https://oss.example.com/integrations/google/callback"],
        app_origins=["https://oss.example.com"],
    )
    organizations = SimpleNamespace(
        get_valid_org_auth_token=AsyncMock(return_value=SimpleNamespace(token=config.model_dump_json()))
    )
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(organizations=organizations),
        raising=False,
    )

    resolved = await google_oauth_service.resolve_client_config("org_1")

    assert resolved.source == "organization"
    assert resolved.config == config
    organizations.get_valid_org_auth_token.assert_awaited_once()


@pytest.mark.asyncio
async def test_resolve_client_config_ignores_org_token_when_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "env-client", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "env-secret", raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=False),
    )
    organizations = SimpleNamespace(get_valid_org_auth_token=AsyncMock())
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(organizations=organizations),
        raising=False,
    )

    resolved = await google_oauth_service.resolve_client_config("org_1")

    assert resolved.source == "environment"
    assert resolved.config is not None
    assert resolved.config.client_id == "env-client"
    organizations.get_valid_org_auth_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_client_config_returns_missing_without_org_token_or_env_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "", raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    organizations = SimpleNamespace(get_valid_org_auth_token=AsyncMock(return_value=None))
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(organizations=organizations),
        raising=False,
    )

    resolved = await google_oauth_service.resolve_client_config("org_1")

    assert resolved.source == "missing"
    assert resolved.config is None
    organizations.get_valid_org_auth_token.assert_awaited_once()


@pytest.mark.asyncio
async def test_resolve_client_config_fails_closed_for_invalid_org_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    monkeypatch.setattr(
        google_oauth_service,
        "_settings_client_config",
        lambda: pytest.fail("environment config must not be consulted"),
    )
    organizations = SimpleNamespace(get_valid_org_auth_token=AsyncMock(return_value=SimpleNamespace(token="not-json")))
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(organizations=organizations),
        raising=False,
    )

    with pytest.raises(
        google_oauth_service.OrganizationClientConfigUnavailableError,
        match="Stored organization Google OAuth client config is invalid",
    ):
        await google_oauth_service.resolve_client_config("org_1")


@pytest.mark.asyncio
@pytest.mark.parametrize("strict", [True, False])
async def test_resolve_client_config_fails_closed_for_empty_org_token_payload(
    monkeypatch: pytest.MonkeyPatch,
    strict: bool,
) -> None:
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    monkeypatch.setattr(
        google_oauth_service,
        "_settings_client_config",
        lambda: pytest.fail("environment config must not be consulted"),
    )
    organizations = SimpleNamespace(get_valid_org_auth_token=AsyncMock(return_value=SimpleNamespace(token="")))
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(organizations=organizations),
        raising=False,
    )

    with pytest.raises(
        google_oauth_service.OrganizationClientConfigUnavailableError,
        match="Stored organization Google OAuth client config is invalid",
    ):
        await google_oauth_service.resolve_client_config("org_1", strict=strict)


@pytest.mark.asyncio
async def test_resolve_client_config_fails_closed_when_org_token_load_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    monkeypatch.setattr(
        google_oauth_service,
        "_settings_client_config",
        lambda: pytest.fail("environment config must not be consulted"),
    )
    organizations = SimpleNamespace(
        get_valid_org_auth_token=AsyncMock(side_effect=RuntimeError("database unavailable"))
    )
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(organizations=organizations),
        raising=False,
    )

    with pytest.raises(
        google_oauth_service.OrganizationClientConfigUnavailableError,
        match="Failed to load the organization Google OAuth client config",
    ):
        await google_oauth_service.resolve_client_config("org_1")


@pytest.mark.asyncio
async def test_resolve_client_config_non_strict_falls_back_to_env_when_org_token_load_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "env-client", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "env-secret", raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    organizations = SimpleNamespace(
        get_valid_org_auth_token=AsyncMock(side_effect=RuntimeError("database unavailable"))
    )
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(organizations=organizations),
        raising=False,
    )
    warning_calls: list[tuple[str, dict[str, object]]] = []

    def warning(event: str, **kwargs: object) -> None:
        warning_calls.append((event, kwargs))

    monkeypatch.setattr(google_oauth_service, "LOG", SimpleNamespace(warning=warning))

    resolved = await google_oauth_service.resolve_client_config("org_1", strict=False)

    assert resolved.source == "environment"
    assert resolved.config is not None
    assert resolved.config.client_id == "env-client"
    assert warning_calls == [
        (
            "Failed to load organization Google OAuth client config; falling back to environment for token refresh",
            {"organization_id": "org_1"},
        )
    ]


@pytest.mark.asyncio
async def test_resolve_client_config_non_strict_fails_closed_for_invalid_org_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    monkeypatch.setattr(
        google_oauth_service,
        "_settings_client_config",
        lambda: pytest.fail("environment config must not be consulted"),
    )
    organizations = SimpleNamespace(get_valid_org_auth_token=AsyncMock(return_value=SimpleNamespace(token="not-json")))
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(organizations=organizations),
        raising=False,
    )

    with pytest.raises(
        google_oauth_service.OrganizationClientConfigUnavailableError,
        match="Stored organization Google OAuth client config is invalid",
    ):
        await google_oauth_service.resolve_client_config("org_1", strict=False)


@pytest.mark.asyncio
async def test_resolve_client_config_falls_back_to_env_without_org_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "env-client", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "env-secret", raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    organizations = SimpleNamespace(get_valid_org_auth_token=AsyncMock(return_value=None))
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(organizations=organizations),
        raising=False,
    )

    resolved = await google_oauth_service.resolve_client_config("org_1")

    assert resolved.source == "environment"
    assert resolved.config is not None
    assert resolved.config.client_id == "env-client"


@pytest.mark.asyncio
async def test_save_client_config_requires_encryption(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    monkeypatch.setattr(google_oauth_service.settings, "ENABLE_ENCRYPTION", False, raising=False)
    organizations = SimpleNamespace(replace_org_auth_token=AsyncMock())
    google_oauth = SimpleNamespace(mark_active_mismatched_client_as_error=AsyncMock())
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(organizations=organizations, google_oauth=google_oauth),
        raising=False,
    )

    with pytest.raises(google_oauth_service.EncryptionNotConfiguredError):
        await google_oauth_service.save_client_config(
            "org_1",
            google_oauth_service.GoogleOAuthClientConfig(client_id="cid", client_secret="secret"),
        )
    organizations.replace_org_auth_token.assert_not_awaited()
    google_oauth.mark_active_mismatched_client_as_error.assert_not_awaited()


@pytest.mark.asyncio
async def test_save_client_config_requires_org_config_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "ENABLE_ENCRYPTION", False, raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=False),
    )
    organizations = SimpleNamespace(replace_org_auth_token=AsyncMock())
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(organizations=organizations),
        raising=False,
    )

    with pytest.raises(google_oauth_service.OrganizationGoogleOAuthConfigDisabledError):
        await google_oauth_service.save_client_config(
            "org_1",
            google_oauth_service.GoogleOAuthClientConfig(client_id="cid", client_secret="secret"),
        )
    organizations.replace_org_auth_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_save_client_config_uses_aes_gcm(monkeypatch: pytest.MonkeyPatch) -> None:
    agent = google_oauth_service.app.AGENT_FUNCTION
    base_agent = AgentFunction()
    for name in ("google_client_config_affected_ids", "apply_google_client_config"):
        monkeypatch.setattr(agent, name, getattr(base_agent, name))
    monkeypatch.setattr(google_oauth_service.app, "CACHE", SimpleNamespace(), raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    monkeypatch.setattr(google_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    replace_mock = AsyncMock()
    mark_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(
            organizations=SimpleNamespace(replace_org_auth_token=replace_mock),
            google_oauth=SimpleNamespace(
                mark_active_mismatched_client_as_error=mark_mock,
                list_active_mismatched_client_ids=AsyncMock(return_value=[]),
            ),
        ),
        raising=False,
    )

    config = google_oauth_service.GoogleOAuthClientConfig(client_id="cid", client_secret="secret")
    resolved = await google_oauth_service.save_client_config("org_1", config)

    assert resolved.source == "organization"
    assert resolved.config == config
    replace_mock.assert_awaited_once()
    assert replace_mock.await_args.kwargs["encrypted_method"] is DEFAULT_ENCRYPT_METHOD
    mark_mock.assert_awaited_once()
    assert mark_mock.await_args.kwargs["organization_id"] == "org_1"
    assert mark_mock.await_args.kwargs["new_client_id"] == "cid"
    assert isinstance(mark_mock.await_args.kwargs["now"], datetime.datetime)


@pytest.mark.asyncio
async def test_save_client_config_does_not_mark_mismatched_when_save_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(google_oauth_service.app, "AGENT_FUNCTION", AgentFunction(), raising=False)
    monkeypatch.setattr(google_oauth_service.app, "CACHE", SimpleNamespace(), raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    monkeypatch.setattr(google_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    replace_mock = AsyncMock(side_effect=RuntimeError("save failed"))
    mark_mock = AsyncMock()
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(
            organizations=SimpleNamespace(replace_org_auth_token=replace_mock),
            google_oauth=SimpleNamespace(
                mark_active_mismatched_client_as_error=mark_mock,
                list_active_mismatched_client_ids=AsyncMock(return_value=[]),
            ),
        ),
        raising=False,
    )

    with pytest.raises(RuntimeError, match="save failed"):
        await google_oauth_service.save_client_config(
            "org_1",
            google_oauth_service.GoogleOAuthClientConfig(client_id="cid", client_secret="secret"),
        )

    replace_mock.assert_awaited_once()
    mark_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_delete_client_config_invalidates_org_token_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.app, "AGENT_FUNCTION", AgentFunction(), raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "env-client", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "env-secret", raising=False)
    invalidate_mock = AsyncMock()
    mark_mock = AsyncMock(return_value=["goac_1"])
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(
            organizations=SimpleNamespace(invalidate_org_auth_tokens=invalidate_mock),
            google_oauth=SimpleNamespace(
                mark_active_mismatched_client_as_error=mark_mock,
                list_active_mismatched_client_ids=AsyncMock(return_value=["goac_1"]),
            ),
        ),
        raising=False,
    )
    cached_tokens = {google_oauth_service.google_access_token_cache_key("org_1", "goac_1"): "AT-cached"}

    async def cache_set(key: str, value: str, ex: Any = None) -> None:
        cached_tokens[key] = value

    monkeypatch.setattr(google_oauth_service.app, "CACHE", SimpleNamespace(set=cache_set), raising=False)

    await google_oauth_service.delete_client_config("org_1")

    invalidate_mock.assert_awaited_once_with(
        organization_id="org_1",
        token_type=OrganizationAuthTokenType.google_oauth_client_config,
    )
    mark_mock.assert_awaited_once()
    assert mark_mock.await_args.kwargs["organization_id"] == "org_1"
    assert mark_mock.await_args.kwargs["new_client_id"] == "env-client"
    assert isinstance(mark_mock.await_args.kwargs["now"], datetime.datetime)
    # The credential just marked for reconnect must not keep serving its cached access token.
    assert cached_tokens == {google_oauth_service.google_access_token_cache_key("org_1", "goac_1"): ""}


@pytest.mark.asyncio
async def test_delete_client_config_marks_mismatched_against_missing_env_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(google_oauth_service.app, "AGENT_FUNCTION", AgentFunction(), raising=False)
    monkeypatch.setattr(google_oauth_service.app, "CACHE", SimpleNamespace(), raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "", raising=False)
    invalidate_mock = AsyncMock()
    mark_mock = AsyncMock(return_value=[])
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(
            organizations=SimpleNamespace(invalidate_org_auth_tokens=invalidate_mock),
            google_oauth=SimpleNamespace(
                mark_active_mismatched_client_as_error=mark_mock,
                list_active_mismatched_client_ids=AsyncMock(return_value=[]),
            ),
        ),
        raising=False,
    )

    await google_oauth_service.delete_client_config("org_1")

    invalidate_mock.assert_awaited_once_with(
        organization_id="org_1",
        token_type=OrganizationAuthTokenType.google_oauth_client_config,
    )
    mark_mock.assert_awaited_once()
    assert mark_mock.await_args.kwargs["organization_id"] == "org_1"
    assert mark_mock.await_args.kwargs["new_client_id"] is None


@pytest.mark.asyncio
async def test_delete_client_config_requires_org_config_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=False),
    )
    invalidate_mock = AsyncMock()
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(organizations=SimpleNamespace(invalidate_org_auth_tokens=invalidate_mock)),
        raising=False,
    )

    with pytest.raises(google_oauth_service.OrganizationGoogleOAuthConfigDisabledError):
        await google_oauth_service.delete_client_config("org_1")
    invalidate_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_client_config_does_not_reuse_environment_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        google_oauth_routes.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    env_config = google_oauth_service.GoogleOAuthClientConfig(
        client_id="env-client",
        client_secret="env-secret",
        redirect_uris=["https://env.example.com/integrations/google/callback"],
    )
    save_mock = AsyncMock()
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "resolve_client_config",
        AsyncMock(
            return_value=google_oauth_service.GoogleOAuthClientConfigResolution(
                config=env_config,
                source="environment",
            )
        ),
    )
    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "save_client_config", save_mock)

    with pytest.raises(HTTPException) as exc_info:
        await google_oauth_routes.update_google_oauth_client_config(
            UpdateGoogleOAuthClientConfigRequest(
                client_id="org-client",
                redirect_uris=["https://org.example.com/integrations/google/callback"],
            ),
            current_org=SimpleNamespace(organization_id="org_1"),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Google OAuth client secret is required"
    save_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_client_config_does_not_reuse_organization_secret_when_client_id_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        google_oauth_routes.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    org_config = google_oauth_service.GoogleOAuthClientConfig(
        client_id="old-client",
        client_secret="old-secret",
        redirect_uris=["https://org.example.com/integrations/google/callback"],
    )
    save_mock = AsyncMock()
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "resolve_client_config",
        AsyncMock(
            return_value=google_oauth_service.GoogleOAuthClientConfigResolution(
                config=org_config,
                source="organization",
            )
        ),
    )
    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "save_client_config", save_mock)

    with pytest.raises(HTTPException) as exc_info:
        await google_oauth_routes.update_google_oauth_client_config(
            UpdateGoogleOAuthClientConfigRequest(
                client_id="new-client",
                redirect_uris=["https://org.example.com/integrations/google/callback"],
            ),
            current_org=SimpleNamespace(organization_id="org_1"),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Google OAuth client secret is required"
    save_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "status_code", "detail"),
    [
        ({"redirect_hosts": ["org.example.com"]}, 400, "Host-only redirect entries are no longer accepted"),
        ({"redirect_uris": []}, 400, "Host-only redirect entries are no longer accepted"),
        ({"redirect_uris": ["http://org.example.com/integrations/google/callback"]}, 422, "https"),
        ({"redirect_uris": ["https://org.example.com/integrations/google/callback?next=x"]}, 422, "query"),
    ],
)
async def test_update_client_config_rejects_redirect_entries_that_are_not_exact_uris(
    monkeypatch: pytest.MonkeyPatch, payload: dict[str, list[str]], status_code: int, detail: str
) -> None:
    monkeypatch.setattr(
        google_oauth_routes.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    save_mock = AsyncMock()
    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "save_client_config", save_mock)

    with pytest.raises(HTTPException) as exc_info:
        await google_oauth_routes.update_google_oauth_client_config(
            UpdateGoogleOAuthClientConfigRequest.model_validate(
                {"client_id": "org-client", "client_secret": "org-secret", **payload}
            ),
            current_org=SimpleNamespace(organization_id="org_1"),
        )

    assert exc_info.value.status_code == status_code
    assert detail in exc_info.value.detail
    save_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_update_client_config_allows_repair_when_stored_config_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        google_oauth_routes.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    unavailable_error = google_oauth_service.OrganizationClientConfigUnavailableError(
        "Stored organization Google OAuth client config is invalid"
    )
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "resolve_client_config",
        AsyncMock(side_effect=unavailable_error),
    )
    saved_config = google_oauth_service.GoogleOAuthClientConfig(
        client_id="replacement-client",
        client_secret="replacement-secret",
        redirect_uris=["https://org.example.com/integrations/google/callback"],
    )
    save_mock = AsyncMock(
        return_value=google_oauth_service.GoogleOAuthClientConfigResolution(
            config=saved_config,
            source="organization",
        )
    )
    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "save_client_config", save_mock)
    monkeypatch.setattr(app.AGENT_FUNCTION, "count_google_client_config_impact", AsyncMock(return_value=1))

    with pytest.raises(HTTPException) as changed:
        await google_oauth_routes.update_google_oauth_client_config(
            UpdateGoogleOAuthClientConfigRequest(
                client_id="replacement-client",
                client_secret="replacement-secret",
                redirect_uris=["https://org.example.com/integrations/google/callback"],
                confirmed_affected_count=0,
            ),
            current_org=SimpleNamespace(organization_id="org_1"),
        )
    assert changed.value.status_code == 409

    response = await google_oauth_routes.update_google_oauth_client_config(
        UpdateGoogleOAuthClientConfigRequest(
            client_id="replacement-client",
            client_secret="replacement-secret",
            redirect_uris=["https://org.example.com/integrations/google/callback"],
            confirmed_affected_count=1,
        ),
        current_org=SimpleNamespace(organization_id="org_1"),
    )

    assert response.config.source == "organization"


@pytest.mark.asyncio
async def test_update_client_config_requires_secret_when_stored_config_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        google_oauth_routes.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    unavailable_error = google_oauth_service.OrganizationClientConfigUnavailableError(
        "Stored organization Google OAuth client config is invalid"
    )
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "resolve_client_config",
        AsyncMock(side_effect=unavailable_error),
    )
    save_mock = AsyncMock()
    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "save_client_config", save_mock)

    with pytest.raises(HTTPException) as exc_info:
        await google_oauth_routes.update_google_oauth_client_config(
            UpdateGoogleOAuthClientConfigRequest(
                client_id="replacement-client",
                redirect_uris=["https://org.example.com/integrations/google/callback"],
            ),
            current_org=SimpleNamespace(organization_id="org_1"),
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Google OAuth client secret is required"
    save_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_client_config_returns_503_when_org_config_is_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        google_oauth_routes.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    unavailable_error = google_oauth_service.OrganizationClientConfigUnavailableError(
        "Failed to load the organization Google OAuth client config"
    )
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "resolve_client_config",
        AsyncMock(side_effect=unavailable_error),
    )

    with pytest.raises(HTTPException) as exc_info:
        await google_oauth_routes.get_google_oauth_client_config(current_org=SimpleNamespace(organization_id="org_1"))

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Failed to load the organization Google OAuth client config"


@pytest.mark.asyncio
async def test_config_route_handlers_return_404_when_org_config_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        google_oauth_routes.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=False),
    )
    current_org = SimpleNamespace(organization_id="org_1")

    with pytest.raises(HTTPException) as get_exc_info:
        await google_oauth_routes.get_google_oauth_client_config(current_org=current_org)
    assert get_exc_info.value.status_code == 404

    with pytest.raises(HTTPException) as delete_exc_info:
        await google_oauth_routes.delete_google_oauth_client_config(current_org=current_org)
    assert delete_exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_authorize_route_forwards_credential_id_for_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    start_mock = AsyncMock(
        return_value=google_oauth_service.GoogleAuthorizationStart(
            authorize_url="https://auth", state="st", credential_id="goac_existing"
        )
    )
    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "start_authorization", start_mock)

    request = CreateGoogleOAuthAuthorizeRequest(redirect_uri="https://x/cb", credential_id="goac_existing")
    response = await google_oauth_routes.google_oauth_authorize(
        request=request,
        current_org=SimpleNamespace(organization_id="org_1"),
        current_user_id="user_1",
    )

    assert response.authorize_url == "https://auth"
    assert response.credential_id == "goac_existing"
    assert start_mock.await_args.kwargs["credential_id"] == "goac_existing"
    assert start_mock.await_args.kwargs["initiator_id"] == "user_1"

    async def deny_ownerless(**_: Any) -> Any:
        raise PermissionError("Google credential access denied")

    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "start_authorization", deny_ownerless)
    with pytest.raises(HTTPException) as denied:
        await google_oauth_routes.google_oauth_authorize(
            request=request,
            current_org=SimpleNamespace(organization_id="org_1"),
            current_user_id=None,
        )
    assert denied.value.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"scope_profile": "gmail_read_send"},
        {"scope_profile": "google_drive"},
        {"scope_profile": "google_drive", "native_scopes": ["https://www.googleapis.com/auth/gmail.readonly"]},
    ],
)
async def test_authorize_route_starts_a_new_gmail_or_drive_connection_with_google_sign_in(
    monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any]
) -> None:
    case = {
        "scope_profile": "gmail",
        "credential_id": None,
        "connected": True,
        "native_scopes": None,
        "user_id": "user_1",
        "native_list_fails": False,
        **changes,
    }
    start_mock = AsyncMock(
        return_value=google_oauth_service.GoogleAuthorizationStart(
            authorize_url="https://auth", state="st", credential_id="goac_existing"
        )
    )
    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "start_authorization", start_mock)
    for available in ("nango_gmail_catalog_available", "nango_google_drive_catalog_available"):
        monkeypatch.setattr(app.AGENT_FUNCTION, available, AsyncMock(return_value=case["connected"]))
    sheets = SimpleNamespace(scopes_requested=list(google_oauth_service.GOOGLE_SHEETS_SCOPES), scopes_granted=[])
    visible = [sheets]
    if case["native_scopes"]:
        visible.append(SimpleNamespace(scopes_requested=[], scopes_granted=case["native_scopes"]))
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "get_visible_credentials_for_org",
        AsyncMock(side_effect=RuntimeError("db down"))
        if case["native_list_fails"]
        else AsyncMock(return_value=visible),
    )

    request = CreateGoogleOAuthAuthorizeRequest(
        redirect_uri="https://x/cb", scope_profile=case["scope_profile"], credential_id=case["credential_id"]
    )
    response = await google_oauth_routes.google_oauth_authorize(
        request=request, current_org=SimpleNamespace(organization_id="org_1"), current_user_id=case["user_id"]
    )
    assert response.authorize_url == "https://auth"


@pytest.mark.asyncio
async def test_authorize_route_returns_404_when_credential_not_reauthorizable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "start_authorization",
        AsyncMock(side_effect=google_oauth_service.CredentialNotReauthorizableError("nope")),
    )

    request = CreateGoogleOAuthAuthorizeRequest(redirect_uri="https://x/cb", credential_id="goac_missing")
    with pytest.raises(HTTPException) as exc_info:
        await google_oauth_routes.google_oauth_authorize(
            request=request,
            current_org=SimpleNamespace(organization_id="org_1"),
            current_user_id="user_1",
        )
    assert exc_info.value.status_code == 404


def test_build_authorize_url_includes_required_params(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "csecret", raising=False)
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_REDIRECT_URIS",
        ["https://app/settings/google/callback"],
        raising=False,
    )

    url, code_verifier = google_oauth_service.build_authorize_url(
        redirect_uri="https://app/settings/google/callback",
        state="abc123",
    )

    parsed = urlparse(url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == google_oauth_service.GOOGLE_AUTHORIZE_ENDPOINT
    params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    assert params["response_type"] == "code"
    assert params["client_id"] == "cid"
    assert params["redirect_uri"] == "https://app/settings/google/callback"
    assert params["scope"] == " ".join(google_oauth_service.GOOGLE_SHEETS_SCOPES)
    assert params["access_type"] == "offline"
    assert params["prompt"] == "consent"
    assert "include_granted_scopes" not in params
    assert params["state"] == "abc123"
    # PKCE: a code_challenge must be on the URL and the verifier returned for replay.
    assert params["code_challenge_method"] == "S256"
    assert params["code_challenge"]
    assert code_verifier and len(code_verifier) >= 43


@pytest.mark.parametrize("profile", ["google_sheets", "gmail", "google_drive"])
def test_build_authorize_url_uses_exact_scope_profile(
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "csecret", raising=False)
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_REDIRECT_URIS",
        ["https://app/settings/google/callback"],
        raising=False,
    )
    scopes = google_oauth_service.scopes_for_profile(profile)

    url, _ = google_oauth_service.build_authorize_url(
        redirect_uri="https://app/settings/google/callback",
        state="abc123",
        scopes=scopes,
    )

    params = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
    assert params["scope"] == " ".join(scopes)
    assert "include_granted_scopes" not in params


def test_build_authorize_url_passes_autogenerate_code_verifier_explicitly(monkeypatch: pytest.MonkeyPatch) -> None:
    """Explicit ``autogenerate_code_verifier=True`` so a library default flip can't silently drop PKCE."""
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "csecret", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_REDIRECT_URIS", ["https://x/cb"], raising=False)

    captured: dict = {}

    class _FakeFlow:
        code_verifier = "ver-fake"

        def authorization_url(self, **_kwargs):
            return "https://accounts.google.com/o/oauth2/v2/auth", "state"

        @classmethod
        def from_client_config(cls, *args, **kwargs):
            captured["kwargs"] = kwargs
            return cls()

    monkeypatch.setattr(google_oauth_service, "Flow", _FakeFlow)

    google_oauth_service.build_authorize_url(redirect_uri="https://x/cb", state="s")

    assert captured["kwargs"].get("autogenerate_code_verifier") is True


def test_build_authorize_url_without_client_id_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", None, raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "csecret", raising=False)

    with pytest.raises(ValueError, match="client credentials"):
        google_oauth_service.build_authorize_url(redirect_uri="https://x", state="s")


def test_build_authorize_url_without_client_secret_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", None, raising=False)

    with pytest.raises(ValueError, match="client credentials"):
        google_oauth_service.build_authorize_url(redirect_uri="https://x", state="s")


def test_build_authorize_url_rejects_redirect_uri_not_in_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defense-in-depth: build_authorize_url must self-validate redirect_uri so direct callers
    (outside start_authorization) cannot bypass the registered-URI check."""
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "csecret", raising=False)
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_REDIRECT_URIS",
        ["https://app.skyvern.com/integrations/google/callback"],
        raising=False,
    )

    with pytest.raises(google_oauth_service.InvalidRedirectURIError):
        google_oauth_service.build_authorize_url(
            redirect_uri="https://evil.example.com/callback",
            state="abc",
        )


def test_build_authorize_url_rejects_http_for_non_loopback_host(monkeypatch: pytest.MonkeyPatch) -> None:
    """An http URI on the registered host must be rejected even when called directly."""
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "csecret", raising=False)
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_REDIRECT_URIS",
        ["https://app.skyvern.com/integrations/google/callback"],
        raising=False,
    )

    with pytest.raises(google_oauth_service.InvalidRedirectURIError, match="https"):
        google_oauth_service.build_authorize_url(
            redirect_uri="http://app.skyvern.com/integrations/google/callback",
            state="abc",
        )


@pytest.mark.asyncio
async def test_start_authorization_persists_verifier_and_returns_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "csecret", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_REDIRECT_URIS", ["https://x/cb"], raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    monkeypatch.setattr(google_oauth_service, "generate_google_oauth_credential_id", lambda: "goac_test")

    insert_mock = AsyncMock(return_value=SimpleNamespace(id="goac_test", organization_id="org_1"))
    fake_repo = SimpleNamespace(insert_pending_credential=insert_mock)
    organizations = SimpleNamespace(get_valid_org_auth_token=AsyncMock(return_value=None))
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(google_oauth=fake_repo, organizations=organizations),
        raising=False,
    )

    result = await google_oauth_service.start_authorization(
        organization_id="org_1",
        redirect_uri="https://x/cb",
        credential_name="my-cred",
        initiator_id="user_1",
    )

    assert result.authorize_url.startswith(google_oauth_service.GOOGLE_AUTHORIZE_ENDPOINT)
    assert result.state
    assert result.credential_id == "goac_test"
    insert_mock.assert_awaited_once()
    insert_kwargs = insert_mock.await_args.kwargs
    assert insert_kwargs["organization_id"] == "org_1"
    assert insert_kwargs["credential_name"] == "my-cred"
    assert insert_kwargs["consent_redirect_uri"] == "https://x/cb"
    assert insert_kwargs["consent_nonce"] == oauth_consent.consent_nonce(result.state, "user_1")
    # The value handed to Google must never be the value we look rows up by.
    assert insert_kwargs["consent_nonce"] != result.state
    assert insert_kwargs["client_id"] == "cid"
    # The verifier must be in the same insert as everything else — no second
    # round-trip — so a crash mid-flow can't leave a verifier-less pending row.
    assert insert_kwargs["consent_code_verifier"]
    assert len(insert_kwargs["consent_code_verifier"]) >= 43


@pytest.mark.asyncio
async def test_start_authorization_rejects_unregistered_redirect_uri_before_storing_consent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "csecret", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_REDIRECT_URIS", [_REGISTERED_REDIRECT_URI])
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    repo = SimpleNamespace(insert_pending_credential=AsyncMock(), begin_reauthorization=AsyncMock())
    organizations = SimpleNamespace(get_valid_org_auth_token=AsyncMock(return_value=None))
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(google_oauth=repo, organizations=organizations),
        raising=False,
    )

    with pytest.raises(google_oauth_service.InvalidRedirectURIError):
        await google_oauth_service.start_authorization(
            organization_id="org_1",
            redirect_uri="https://evil.example.com/integrations/google/callback",
        )
    repo.insert_pending_credential.assert_not_awaited()
    repo.begin_reauthorization.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_authorization_requires_resave_of_legacy_org_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """An org config stored with the old host allowlist must not start a consent, but must still refresh tokens."""
    monkeypatch.setattr(google_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    legacy_token = json.dumps(
        {
            "client_id": "org-client",
            "client_secret": "org-secret",
            "redirect_hosts": ["org.example.com"],
            "app_origins": ["https://org.example.com"],
        }
    )
    insert_mock = AsyncMock()
    organizations = SimpleNamespace(
        get_valid_org_auth_token=AsyncMock(return_value=SimpleNamespace(token=legacy_token))
    )
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(
            google_oauth=SimpleNamespace(insert_pending_credential=insert_mock), organizations=organizations
        ),
        raising=False,
    )

    with pytest.raises(google_oauth_service.InvalidRedirectURIError, match="must be re-saved with exact redirect URIs"):
        await google_oauth_service.start_authorization(
            organization_id="org_1",
            redirect_uri="https://org.example.com/integrations/google/callback",
        )
    insert_mock.assert_not_awaited()

    resolved = await google_oauth_service.resolve_client_config("org_1", strict=False)
    assert resolved.config is not None
    assert resolved.config.client_id == "org-client"


@pytest.mark.asyncio
async def test_start_authorization_refuses_without_encryption(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "ENABLE_ENCRYPTION", False, raising=False)
    fake_repo = SimpleNamespace(insert_pending_credential=AsyncMock())
    monkeypatch.setattr(google_oauth_service.app, "DATABASE", SimpleNamespace(google_oauth=fake_repo), raising=False)

    with pytest.raises(google_oauth_service.EncryptionNotConfiguredError):
        await google_oauth_service.start_authorization(
            organization_id="org_1",
            redirect_uri="https://x/cb",
        )
    fake_repo.insert_pending_credential.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_authorization_reconnect_reauthorizes_in_place(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.app, "AGENT_FUNCTION", AgentFunction(), raising=False)
    monkeypatch.setattr(google_oauth_service.app, "CACHE", SimpleNamespace(), raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "csecret", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_REDIRECT_URIS", ["https://x/cb"], raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    id_mock = MagicMock(return_value="goac_should_not_be_used")
    monkeypatch.setattr(google_oauth_service, "generate_google_oauth_credential_id", id_mock)

    reauth_scopes = ["https://www.googleapis.com/auth/spreadsheets"]
    reauth_mock = AsyncMock(
        return_value=SimpleNamespace(id="goac_existing", scopes_requested=reauth_scopes),
    )
    insert_mock = AsyncMock()
    fake_repo = SimpleNamespace(begin_reauthorization=reauth_mock, insert_pending_credential=insert_mock)
    organizations = SimpleNamespace(get_valid_org_auth_token=AsyncMock(return_value=None))
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(google_oauth=fake_repo, organizations=organizations),
        raising=False,
    )

    result = await google_oauth_service.start_authorization(
        organization_id="org_1",
        redirect_uri="https://x/cb",
        credential_id="goac_existing",
        initiator_id="user_1",
    )

    assert result.authorize_url.startswith(google_oauth_service.GOOGLE_AUTHORIZE_ENDPOINT)
    # Re-auth reuses the existing row; it must not mint a new id or insert a new pending row.
    insert_mock.assert_not_awaited()
    id_mock.assert_not_called()
    reauth_mock.assert_awaited_once()
    kwargs = reauth_mock.await_args.kwargs
    assert kwargs["credential_id"] == "goac_existing"
    assert kwargs["consent_nonce"] == oauth_consent.consent_nonce(result.state, "user_1")
    assert kwargs["consent_nonce"] != result.state
    assert kwargs["client_id"] == "cid"
    # The originally granted scopes are re-requested so the reconnected credential stays usable.
    assert "scope=" in result.authorize_url


@pytest.mark.asyncio
async def test_start_authorization_reconnect_falls_back_to_legacy_granted_scopes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(google_oauth_service.app, "AGENT_FUNCTION", AgentFunction(), raising=False)
    monkeypatch.setattr(google_oauth_service.app, "CACHE", SimpleNamespace(), raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "csecret", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_REDIRECT_URIS", ["https://x/cb"], raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    gmail_scope = "https://www.googleapis.com/auth/gmail.readonly"
    reauth_mock = AsyncMock(
        return_value=SimpleNamespace(
            id="goac_existing",
            scopes_requested=[],
            scopes_granted=[gmail_scope],
        ),
    )
    organizations = SimpleNamespace(get_valid_org_auth_token=AsyncMock(return_value=None))
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(
            google_oauth=SimpleNamespace(begin_reauthorization=reauth_mock),
            organizations=organizations,
        ),
        raising=False,
    )

    result = await google_oauth_service.start_authorization(
        organization_id="org_1",
        redirect_uri="https://x/cb",
        credential_id="goac_existing",
    )

    assert parse_qs(urlparse(result.authorize_url).query)["scope"] == [gmail_scope]
    assert reauth_mock.await_args.kwargs["fallback_scopes"] == list(google_oauth_service.GOOGLE_SHEETS_SCOPES)


@pytest.mark.asyncio
async def test_start_authorization_reconnect_raises_when_not_reauthorizable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(google_oauth_service.app, "AGENT_FUNCTION", AgentFunction(), raising=False)
    monkeypatch.setattr(google_oauth_service.app, "CACHE", SimpleNamespace(), raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "csecret", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_REDIRECT_URIS", ["https://x/cb"], raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    fake_repo = SimpleNamespace(begin_reauthorization=AsyncMock(return_value=None))
    organizations = SimpleNamespace(get_valid_org_auth_token=AsyncMock(return_value=None))
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(google_oauth=fake_repo, organizations=organizations),
        raising=False,
    )

    with pytest.raises(google_oauth_service.CredentialNotReauthorizableError):
        await google_oauth_service.start_authorization(
            organization_id="org_1",
            redirect_uri="https://x/cb",
            credential_id="goac_missing",
        )


@pytest.mark.asyncio
async def test_refresh_access_token_wraps_transient_google_auth_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from google.auth.exceptions import TransportError

    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "secret", raising=False)

    class _FakeCreds:
        def __init__(self, **_kwargs) -> None:
            self.token = None
            self.expiry = None

        def refresh(self, _request) -> None:
            raise TransportError("connection reset")

    monkeypatch.setattr(google_oauth_service, "Credentials", _FakeCreds)

    # A transient transport error is NOT an expired token — it must stay a plain
    # MissingAccessTokenError so callers don't wrongly flip the credential to needs-reconnect.
    with pytest.raises(google_oauth_service.MissingAccessTokenError, match="refresh failed") as excinfo:
        await google_oauth_service.refresh_access_token("rt-1")
    assert not isinstance(excinfo.value, google_oauth_service.ExpiredRefreshTokenError)


@pytest.mark.asyncio
async def test_mark_credential_expired_flips_and_invalidates_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    mark_mock = AsyncMock(return_value="goac_1")
    fake_repo = SimpleNamespace(mark_needs_reconnect=mark_mock)
    monkeypatch.setattr(google_oauth_service.app, "DATABASE", SimpleNamespace(google_oauth=fake_repo), raising=False)
    fake_cache = SimpleNamespace(set=AsyncMock())
    monkeypatch.setattr(google_oauth_service.app, "CACHE", fake_cache, raising=False)

    credential_version = datetime.datetime(2026, 4, 20)
    await google_oauth_service.mark_credential_expired(
        "org_1",
        "goac_1",
        expected_version=credential_version,
    )

    mark_mock.assert_awaited_once()
    assert mark_mock.await_args.kwargs["credential_id"] == "goac_1"
    assert mark_mock.await_args.kwargs["expected_version"] == credential_version
    fake_cache.set.assert_awaited_once()
    assert fake_cache.set.await_args.args[0] == google_oauth_service.google_access_token_cache_key("org_1", "goac_1")


@pytest.mark.asyncio
async def test_mark_credential_expired_noop_when_not_active(monkeypatch: pytest.MonkeyPatch) -> None:
    mark_mock = AsyncMock(return_value=None)
    fake_repo = SimpleNamespace(mark_needs_reconnect=mark_mock)
    monkeypatch.setattr(google_oauth_service.app, "DATABASE", SimpleNamespace(google_oauth=fake_repo), raising=False)
    fake_cache = SimpleNamespace(set=AsyncMock())
    monkeypatch.setattr(google_oauth_service.app, "CACHE", fake_cache, raising=False)

    await google_oauth_service.mark_credential_expired("org_1", "goac_1")

    mark_mock.assert_awaited_once()
    # Nothing flipped ⇒ no cache churn.
    fake_cache.set.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("initiator_id", "expected_initiator_id"),
    [("user_1", "user_1"), ("org_1_user", None), (None, None)],
)
async def test_promote_pending_credential_encrypts_and_calls_repo(
    monkeypatch: pytest.MonkeyPatch, initiator_id: str | None, expected_initiator_id: str | None
) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    encrypt_mock = AsyncMock(return_value="ENC::rt")
    monkeypatch.setattr(google_oauth_service, "encryptor", SimpleNamespace(encrypt=encrypt_mock))

    promoted_schema = SimpleNamespace(id="goac_1", organization_id="org_1")
    promote_mock = AsyncMock(return_value=promoted_schema)
    fake_repo = SimpleNamespace(promote_pending_to_active=promote_mock)
    monkeypatch.setattr(google_oauth_service.app, "DATABASE", SimpleNamespace(google_oauth=fake_repo), raising=False)
    fake_cache = SimpleNamespace(set=AsyncMock())
    monkeypatch.setattr(google_oauth_service.app, "CACHE", fake_cache, raising=False)

    result = await google_oauth_service.promote_pending_credential(
        organization_id="org_1",
        credential_id="goac_1",
        state="state-xyz",
        initiator_id=initiator_id,
        refresh_token="rt-plain",
        scopes_granted="https://a https://b",
    )

    assert result is promoted_schema
    encrypt_mock.assert_awaited_once_with("rt-plain", DEFAULT_ENCRYPT_METHOD)
    promote_mock.assert_awaited_once()
    kwargs = promote_mock.await_args.kwargs
    assert kwargs["organization_id"] == "org_1"
    assert kwargs["nonce"] == oauth_consent.consent_nonce("state-xyz", initiator_id)
    assert kwargs["nonce"] != "state-xyz"
    assert kwargs["encrypted_refresh_token"] == "ENC::rt"
    assert kwargs["encrypted_method"] == DEFAULT_ENCRYPT_METHOD
    assert kwargs["scopes_granted"] == ["https://a", "https://b"]
    assert kwargs["initiating_user_id"] == expected_initiator_id
    # A re-auth reuses the credential id, so a token cached before rotation must be dropped.
    fake_cache.set.assert_awaited_once()
    cache_key = fake_cache.set.await_args.args[0]
    assert cache_key == google_oauth_service.google_access_token_cache_key("org_1", "goac_1")


@pytest.mark.asyncio
async def test_load_pending_consent_context_delegates_to_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    from skyvern.forge.sdk.db.repositories.google_oauth import PendingConsentContext

    expected = PendingConsentContext(
        credential_id="goac_1",
        consent_redirect_uri="https://x/cb",
        consent_code_verifier="ver-abc",
    )
    seen: list[tuple[str, str, object]] = []

    async def load_pending_by_nonce(organization_id: str, nonce: str, *, access: object) -> Any:
        seen.append((organization_id, nonce, access))
        return expected

    fake_repo = SimpleNamespace(load_pending_by_nonce=load_pending_by_nonce)
    monkeypatch.setattr(google_oauth_service.app, "DATABASE", SimpleNamespace(google_oauth=fake_repo), raising=False)

    result = await google_oauth_service.load_pending_consent_context(
        organization_id="org_1",
        state="state-xyz",
        initiator_id="user_1",
    )
    assert result is expected
    assert seen == [("org_1", oauth_consent.consent_nonce("state-xyz", "user_1"), None)]


class _FakeOAuth2Session:
    def __init__(self, token: dict | None = None) -> None:
        self.token = token or {}


class _FakeFlow:
    """Mirrors the real google-auth-oauthlib Flow surface exchange_code_for_tokens touches."""

    def __init__(self, credentials: Any, session_token: dict | None, captured: dict) -> None:
        self.credentials = credentials
        self.oauth2session = _FakeOAuth2Session(token=session_token)
        self._captured = captured

    def fetch_token(self, code: str, code_verifier: str | None = None) -> None:
        self._captured["code"] = code
        self._captured["fetch_token_code_verifier"] = code_verifier


def _install_fake_flow(
    monkeypatch: pytest.MonkeyPatch,
    *,
    credentials: Any,
    session_token: dict | None,
) -> dict:
    captured: dict = {}

    class _FlowFactory:
        @classmethod
        def from_client_config(
            cls, client_config: dict, scopes=None, redirect_uri=None, state=None, code_verifier=None
        ) -> _FakeFlow:
            captured["client_config"] = client_config
            captured["scopes"] = scopes
            captured["redirect_uri"] = redirect_uri
            captured["init_code_verifier"] = code_verifier
            return _FakeFlow(credentials=credentials, session_token=session_token, captured=captured)

    monkeypatch.setattr(google_oauth_service, "Flow", _FlowFactory)
    return captured


@pytest.mark.asyncio
async def test_exchange_code_for_tokens_uses_granted_scopes(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real google-auth leaves Credentials.scopes=None when Flow is built with scopes=None;
    the granted scope lives on Credentials.granted_scopes (passed through from the token response)."""
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "secret", raising=False)

    creds = SimpleNamespace(
        token="at-from-flow",
        refresh_token="rt-from-flow",
        scopes=None,
        granted_scopes="https://a/scope https://b/scope",
        expiry=None,
    )
    captured = _install_fake_flow(
        monkeypatch,
        credentials=creds,
        session_token={"scope": "https://a/scope https://b/scope", "access_token": "at-from-flow"},
    )

    result = await google_oauth_service.exchange_code_for_tokens(
        code="abc", redirect_uri="https://x/cb", code_verifier="ver-xyz"
    )

    assert result == {
        "access_token": "at-from-flow",
        "refresh_token": "rt-from-flow",
        "scope": "https://a/scope https://b/scope",
        "expiry": None,
    }
    assert captured["code"] == "abc"
    assert captured["redirect_uri"] == "https://x/cb"
    assert captured["client_config"]["web"]["client_id"] == "cid"
    assert captured["client_config"]["web"]["client_secret"] == "secret"
    # ``Flow.from_client_config`` ignores ``code_verifier`` — PKCE actually replays
    # via ``fetch_token``, so only the fetch-time verifier matters.
    assert captured["fetch_token_code_verifier"] == "ver-xyz"


@pytest.mark.asyncio
async def test_exchange_code_for_tokens_accepts_granted_scopes_sequence(monkeypatch: pytest.MonkeyPatch) -> None:
    """Future-proof: if upstream starts handing back granted_scopes as a list, we must still serialize it."""
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "secret", raising=False)

    creds = SimpleNamespace(
        token="at",
        refresh_token="rt",
        scopes=None,
        granted_scopes=["https://a/scope", "https://b/scope"],
        expiry=None,
    )
    _install_fake_flow(monkeypatch, credentials=creds, session_token={"scope": "", "access_token": "at"})

    result = await google_oauth_service.exchange_code_for_tokens(
        code="abc", redirect_uri="https://x/cb", code_verifier="v"
    )
    assert result["scope"] == "https://a/scope https://b/scope"


@pytest.mark.asyncio
async def test_exchange_code_for_tokens_falls_back_to_session_token_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    """Belt-and-suspenders: if a library variant leaves granted_scopes empty, read the raw token response."""
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "secret", raising=False)

    creds = SimpleNamespace(
        token="at",
        refresh_token="rt",
        scopes=None,
        granted_scopes=None,
        expiry=None,
    )
    _install_fake_flow(
        monkeypatch,
        credentials=creds,
        session_token={"scope": "https://a/scope", "access_token": "at"},
    )

    result = await google_oauth_service.exchange_code_for_tokens(
        code="abc", redirect_uri="https://x/cb", code_verifier="v"
    )
    assert result["scope"] == "https://a/scope"


@pytest.mark.asyncio
async def test_exchange_code_for_tokens_uses_provided_client_config_without_resolving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    resolve_mock = AsyncMock()
    monkeypatch.setattr(google_oauth_service, "resolve_client_config", resolve_mock)
    config = google_oauth_service.GoogleOAuthClientConfig(
        client_id="provided-client",
        client_secret="provided-secret",
    )
    creds = SimpleNamespace(
        token="at",
        refresh_token="rt",
        scopes=None,
        granted_scopes="https://a/scope",
        expiry=None,
    )
    captured = _install_fake_flow(
        monkeypatch,
        credentials=creds,
        session_token={"scope": "https://a/scope", "access_token": "at"},
    )

    result = await google_oauth_service.exchange_code_for_tokens(
        code="abc",
        redirect_uri="https://x/cb",
        code_verifier="v",
        organization_id="org_1",
        client_config=config,
    )

    assert result["access_token"] == "at"
    assert captured["client_config"]["web"]["client_id"] == "provided-client"
    assert captured["client_config"]["web"]["client_secret"] == "provided-secret"
    resolve_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_exchange_code_raises_without_client_creds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", None, raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", None, raising=False)

    with pytest.raises(ValueError, match="client credentials"):
        await google_oauth_service.exchange_code_for_tokens("code", "https://x/cb", code_verifier="v")


@pytest.mark.asyncio
async def test_revoke_credential_loads_decrypts_revokes_upstream_marks(monkeypatch: pytest.MonkeyPatch) -> None:
    from skyvern.forge.sdk.db.repositories.google_oauth import RevocableCiphertext

    load_mock = AsyncMock(
        return_value=RevocableCiphertext(
            exists=True,
            encrypted_refresh_token="ENC::token",
            encrypted_method=EncryptMethod.AES,
        )
    )
    mark_mock = AsyncMock(return_value="goac_1")
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(
            google_oauth=SimpleNamespace(
                load_ciphertext_for_revoke=load_mock,
                mark_revoked_and_scrub=mark_mock,
            )
        ),
        raising=False,
    )

    decrypt_mock = AsyncMock(return_value="refresh-123")
    monkeypatch.setattr(google_oauth_service, "encryptor", SimpleNamespace(decrypt=decrypt_mock))
    upstream_mock = AsyncMock()
    monkeypatch.setattr(google_oauth_service, "_revoke_refresh_token_at_google", upstream_mock)

    fake_cache = SimpleNamespace(set=AsyncMock())
    monkeypatch.setattr(google_oauth_service.app, "CACHE", fake_cache, raising=False)

    revoked = await google_oauth_service.revoke_credential(organization_id="org_1", credential_id="goac_1")
    assert revoked is True
    decrypt_mock.assert_awaited_once_with("ENC::token", EncryptMethod.AES)
    upstream_mock.assert_awaited_once_with("refresh-123")
    mark_mock.assert_awaited_once()


@pytest.mark.asyncio
async def test_revoke_credential_missing_returns_false(monkeypatch: pytest.MonkeyPatch) -> None:
    from skyvern.forge.sdk.db.repositories.google_oauth import RevocableCiphertext

    load_mock = AsyncMock(return_value=RevocableCiphertext(exists=False))
    upstream_mock = AsyncMock()
    mark_mock = AsyncMock()
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(
            google_oauth=SimpleNamespace(
                load_ciphertext_for_revoke=load_mock,
                mark_revoked_and_scrub=mark_mock,
            )
        ),
        raising=False,
    )
    monkeypatch.setattr(google_oauth_service, "_revoke_refresh_token_at_google", upstream_mock)
    monkeypatch.setattr(google_oauth_service.app, "CACHE", SimpleNamespace(), raising=False)

    revoked = await google_oauth_service.revoke_credential(organization_id="o", credential_id="c")
    assert revoked is False
    upstream_mock.assert_not_awaited()
    mark_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_revoke_google_endpoint_swallows_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    transport = httpx.MockTransport(handler)
    real_client = httpx.AsyncClient
    monkeypatch.setattr(
        google_oauth_service.httpx,
        "AsyncClient",
        lambda *a, **kw: real_client(transport=transport),
    )

    await google_oauth_service._revoke_refresh_token_at_google("rt")


@pytest.mark.asyncio
async def test_load_credential_secrets_decrypts_repo_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    from skyvern.forge.sdk.db.repositories.google_oauth import ActiveCredentialCiphertext

    credential_version = datetime.datetime(2026, 4, 20)
    payload = ActiveCredentialCiphertext(
        encrypted_refresh_token="ENC::rt",
        encrypted_method=EncryptMethod.AES,
        scopes_granted=["https://a", "https://b"],
        client_id="client-1",
        credential_version=credential_version,
    )
    fake_repo = SimpleNamespace(load_active_ciphertext=AsyncMock(return_value=payload))
    monkeypatch.setattr(google_oauth_service.app, "DATABASE", SimpleNamespace(google_oauth=fake_repo), raising=False)

    decrypt_mock = AsyncMock(return_value="refresh-123")
    monkeypatch.setattr(google_oauth_service, "encryptor", SimpleNamespace(decrypt=decrypt_mock))

    secrets = await google_oauth_service.load_credential_secrets(
        organization_id="org_1",
        credential_id="goac_1",
    )

    assert secrets.refresh_token == "refresh-123"
    assert secrets.scopes == ["https://a", "https://b"]
    assert secrets.client_id == "client-1"
    assert secrets.credential_version == credential_version
    assert secrets.encrypted_refresh_token == "ENC::rt"
    decrypt_mock.assert_awaited_once_with("ENC::rt", EncryptMethod.AES)


@pytest.mark.asyncio
async def test_load_credential_secrets_raises_when_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_repo = SimpleNamespace(load_active_ciphertext=AsyncMock(return_value=None))
    monkeypatch.setattr(google_oauth_service.app, "DATABASE", SimpleNamespace(google_oauth=fake_repo), raising=False)

    with pytest.raises(ValueError, match="No active Google OAuth credential"):
        await google_oauth_service.load_credential_secrets(
            organization_id="org_1",
            credential_id="goac_missing",
        )


@pytest.mark.asyncio
async def test_get_credentials_for_org_delegates_to_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    from skyvern.forge.sdk.schemas.google_credential_authorization import (
        GoogleCredentialAccessDecision,
        GoogleCredentialAuthorizationContext,
    )
    from skyvern.forge.sdk.services.request_principal import AuthKind, RequestPrincipal

    creds = [SimpleNamespace(id="goac_1"), SimpleNamespace(id="goac_2")]
    seen: list[tuple[str, object]] = []

    async def list_active(organization_id: str, *, access: object) -> Any:
        seen.append((organization_id, access))
        return creds

    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(google_oauth=SimpleNamespace(list_active_for_org=list_active)),
        raising=False,
    )

    result = await google_oauth_service.get_credentials_for_org(organization_id="org_1")
    assert result is creds
    assert seen == [("org_1", None)]
    principal = RequestPrincipal("org_1", AuthKind.bearer, "user_1", "member")
    for context in (
        GoogleCredentialAuthorizationContext(),
        GoogleCredentialAuthorizationContext(principal=principal),
        GoogleCredentialAuthorizationContext(workflow_run_id="run_1"),
        GoogleCredentialAuthorizationContext(principal=principal, workflow_run_id="run_1"),
    ):
        result = await AgentFunction().authorize_google_credential("org_1", "goac_1", "use", context)
        assert result.decision == GoogleCredentialAccessDecision.SHARED


@pytest.mark.asyncio
async def test_get_visible_credentials_for_org_delegates_to_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    credentials = [SimpleNamespace(id="goac_active", state="active"), SimpleNamespace(id="goac_error", state="error")]
    seen: list[tuple[str, object]] = []

    async def list_visible(organization_id: str, *, access: object) -> Any:
        seen.append((organization_id, access))
        return credentials

    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(google_oauth=SimpleNamespace(list_visible_for_org=list_visible)),
        raising=False,
    )

    result = await google_oauth_service.get_visible_credentials_for_org(organization_id="org_1")

    assert result is credentials
    assert seen == [("org_1", None)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("principal", "connected_by_you"),
    [
        (RequestPrincipal("org_1", AuthKind.ui_session, user_id="u_owner"), True),
        (RequestPrincipal("org_1", AuthKind.ui_session, user_id="u_other"), False),
        (RequestPrincipal("org_1", AuthKind.ui_session, user_id="u_owner", impersonator_user_id="u_staff"), False),
        (RequestPrincipal("org_1", AuthKind.api_key), False),
    ],
)
async def test_list_google_oauth_credentials_surfaces_error_state(
    monkeypatch: pytest.MonkeyPatch, principal: RequestPrincipal, connected_by_you: bool
) -> None:
    monkeypatch.setattr(app.AGENT_FUNCTION, "google_gmail_organize_available", AsyncMock(return_value=False))
    monkeypatch.setattr(
        google_oauth_routes.SettingsManager.get_settings(),
        "ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG",
        True,
    )
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    credential = GoogleOAuthCredentialBase(
        id="goac_error",
        organization_id="org_1",
        credential_name="Needs reconnect",
        state="error",
        scopes_granted=["https://www.googleapis.com/auth/gmail.readonly"],
        initiating_user_id="u_owner",
        created_at=now,
        modified_at=now,
    )
    list_mock = AsyncMock(return_value=[credential])
    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "get_visible_credentials_for_org", list_mock)

    with as_requester(principal):
        response = await google_oauth_routes.list_google_oauth_credentials(
            current_org=SimpleNamespace(organization_id="org_1")
        )

    assert response.credentials == [credential]
    assert response.credentials[0].state == "error"
    body = response.model_dump(mode="json")
    assert response.gmail_organize_available is False
    assert credential.gmail_organize_upgrade_ready is False
    assert credential.model_copy(update={"state": "active", "google_subject": "subject-1"}).gmail_organize_upgrade_ready
    # Pickers read each account's fit by credential id, from that credential's own grant.
    fits = body["action_fit"]["goac_error"]
    assert (fits["gmail.read_inbox"], fits["gmail.send_email"]) == ("yes", "no")
    # Only the person who connected the account, signed in themselves, is told it is theirs; a personal
    # account's connector id never leaves.
    assert body["connected_by_you"] == {"goac_error": connected_by_you}
    assert "u_owner" not in json.dumps(body)
    list_mock.assert_awaited_once_with(organization_id="org_1")


@pytest.mark.asyncio
async def test_access_token_from_secrets_calls_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    refresh_mock = AsyncMock(return_value={"access_token": "at-456"})
    monkeypatch.setattr(google_oauth_service, "refresh_access_token", refresh_mock)

    secrets = google_oauth_service.GoogleCredentialSecrets(
        refresh_token="rt-1",
        scopes=["https://a"],
    )

    token = await google_oauth_service.access_token_from_secrets(secrets)

    assert token == "at-456"
    refresh_mock.assert_awaited_once_with("rt-1")


@pytest.mark.asyncio
async def test_access_token_from_secrets_raises_on_client_config_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    resolve_mock = AsyncMock(
        return_value=google_oauth_service.GoogleOAuthClientConfigResolution(
            config=google_oauth_service.GoogleOAuthClientConfig(client_id="new", client_secret="secret"),
            source="organization",
        )
    )
    refresh_mock = AsyncMock()
    monkeypatch.setattr(google_oauth_service, "resolve_client_config", resolve_mock)
    monkeypatch.setattr(google_oauth_service, "refresh_access_token", refresh_mock)

    secrets = google_oauth_service.GoogleCredentialSecrets(refresh_token="rt-1", client_id="old")

    with pytest.raises(google_oauth_service.ClientConfigMismatchError, match="configuration changed"):
        await google_oauth_service.access_token_from_secrets(secrets, organization_id="org_1")

    resolve_mock.assert_awaited_once_with("org_1", strict=False)
    refresh_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_client_id", ["client-1", None])
async def test_access_token_from_secrets_passes_resolved_config_to_refresh(
    monkeypatch: pytest.MonkeyPatch,
    stored_client_id: str | None,
) -> None:
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    config = google_oauth_service.GoogleOAuthClientConfig(client_id="client-1", client_secret="secret")
    resolve_mock = AsyncMock(
        return_value=google_oauth_service.GoogleOAuthClientConfigResolution(config=config, source="organization")
    )
    refresh_mock = AsyncMock(return_value={"access_token": "at-456"})
    monkeypatch.setattr(google_oauth_service, "resolve_client_config", resolve_mock)
    monkeypatch.setattr(google_oauth_service, "refresh_access_token", refresh_mock)

    secrets = google_oauth_service.GoogleCredentialSecrets(refresh_token="rt-1", client_id=stored_client_id)

    token = await google_oauth_service.access_token_from_secrets(secrets, organization_id="org_1")

    assert token == "at-456"
    resolve_mock.assert_awaited_once_with("org_1", strict=False)
    refresh_mock.assert_awaited_once_with("rt-1", organization_id="org_1", client_config=config)


@pytest.mark.asyncio
async def test_access_token_from_secrets_falls_back_to_env_when_org_config_load_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "env-client", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "env-secret", raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    organizations = SimpleNamespace(
        get_valid_org_auth_token=AsyncMock(side_effect=RuntimeError("database unavailable"))
    )
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(organizations=organizations),
        raising=False,
    )
    captured: dict[str, object] = {}

    class _FakeCreds:
        def __init__(self, **kwargs: object) -> None:
            captured["init_kwargs"] = kwargs
            self.token: str | None = None
            self.expiry = None

        def refresh(self, request: object) -> None:
            captured["refresh_request"] = request
            self.token = "at-refreshed"

    monkeypatch.setattr(google_oauth_service, "Credentials", _FakeCreds)
    secrets = google_oauth_service.GoogleCredentialSecrets(refresh_token="rt-1", scopes=["https://a"])

    token = await google_oauth_service.access_token_from_secrets(secrets, organization_id="org_1")

    assert token == "at-refreshed"
    init_kwargs = captured["init_kwargs"]
    assert isinstance(init_kwargs, dict)
    assert init_kwargs["client_id"] == "env-client"
    assert init_kwargs["client_secret"] == "env-secret"
    assert "refresh_request" in captured
    organizations.get_valid_org_auth_token.assert_awaited_once()


@pytest.mark.asyncio
async def test_access_token_from_secrets_missing_access_token_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    refresh_mock = AsyncMock(return_value={"scope": "foo"})
    monkeypatch.setattr(google_oauth_service, "refresh_access_token", refresh_mock)

    secrets = google_oauth_service.GoogleCredentialSecrets(refresh_token="rt", scopes=[])

    with pytest.raises(google_oauth_service.MissingAccessTokenError):
        await google_oauth_service.access_token_from_secrets(secrets)


@pytest.mark.asyncio
async def test_refresh_and_rotate_persists_google_refresh_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    credential_version = datetime.datetime(2026, 7, 30, 12, 0, 0)
    secrets = google_oauth_service.GoogleCredentialSecrets(
        refresh_token="rt-original",
        scopes=["https://a"],
        credential_version=credential_version,
        encrypted_refresh_token="encrypted-rt-original",
    )
    monkeypatch.setattr(
        google_oauth_service,
        "credentials_from_secrets",
        AsyncMock(return_value=SimpleNamespace(token="at-refreshed", refresh_token="rt-rotated")),
    )
    update_active_refresh_token = AsyncMock(return_value=True)
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(
            google_oauth=SimpleNamespace(update_active_refresh_token=update_active_refresh_token),
        ),
        raising=False,
    )
    encrypt = AsyncMock(return_value="encrypted-rt-rotated")
    monkeypatch.setattr(google_oauth_service, "encryptor", SimpleNamespace(encrypt=encrypt))

    result = await google_oauth_service.refresh_and_rotate(
        organization_id="org_1",
        credential_id="goac_1",
        credential_secrets=secrets,
    )

    assert result.access_token == "at-refreshed"
    encrypt.assert_awaited_once_with("rt-rotated", DEFAULT_ENCRYPT_METHOD)
    assert update_active_refresh_token.await_args is not None
    assert update_active_refresh_token.await_args.kwargs["expected_encrypted_refresh_token"] == "encrypted-rt-original"
    assert result.credential_version == update_active_refresh_token.await_args.kwargs["now"]


@pytest.mark.asyncio
async def test_refresh_and_rotate_preserves_version_without_refresh_token_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    credential_version = datetime.datetime(2026, 7, 30, 12, 0, 0)
    secrets = google_oauth_service.GoogleCredentialSecrets(
        refresh_token="rt-original",
        scopes=["https://a"],
        credential_version=credential_version,
        encrypted_refresh_token="encrypted-rt-original",
    )
    monkeypatch.setattr(
        google_oauth_service,
        "credentials_from_secrets",
        AsyncMock(return_value=SimpleNamespace(token="at-refreshed", refresh_token="rt-original")),
    )
    update_active_refresh_token = AsyncMock(return_value=True)
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(
            google_oauth=SimpleNamespace(update_active_refresh_token=update_active_refresh_token),
        ),
        raising=False,
    )

    result = await google_oauth_service.refresh_and_rotate(
        organization_id="org_1",
        credential_id="goac_1",
        credential_secrets=secrets,
    )

    assert result == google_oauth_service.GoogleRefreshResult(
        access_token="at-refreshed",
        credential_version=credential_version,
    )
    update_active_refresh_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_refresh_and_rotate_rejects_failed_google_token_persistence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secrets = google_oauth_service.GoogleCredentialSecrets(
        refresh_token="rt-original",
        credential_version=datetime.datetime(2026, 7, 30, 12, 0, 0),
        encrypted_refresh_token="encrypted-rt-original",
    )
    monkeypatch.setattr(
        google_oauth_service,
        "credentials_from_secrets",
        AsyncMock(return_value=SimpleNamespace(token="at-refreshed", refresh_token="rt-rotated")),
    )
    update_active_refresh_token = AsyncMock(return_value=False)
    # Another refresh already stored a different token, so the miss is a real conflict, not a re-encryption.
    load_active_ciphertext = AsyncMock(
        return_value=SimpleNamespace(
            encrypted_refresh_token="encrypted-rt-other", encrypted_method=EncryptMethod.AES_GCM
        )
    )
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(
            google_oauth=SimpleNamespace(
                update_active_refresh_token=update_active_refresh_token,
                load_active_ciphertext=load_active_ciphertext,
            ),
        ),
        raising=False,
    )
    monkeypatch.setattr(
        google_oauth_service,
        "encryptor",
        SimpleNamespace(
            encrypt=AsyncMock(return_value="encrypted-rt-rotated"),
            decrypt=AsyncMock(return_value="rt-other"),
        ),
    )

    with pytest.raises(
        google_oauth_service.RotatedRefreshTokenPersistenceError,
        match="reconnect the Google account",
    ):
        await google_oauth_service.refresh_and_rotate(
            organization_id="org_1",
            credential_id="goac_1",
            credential_secrets=secrets,
        )

    update_active_refresh_token.assert_awaited_once()


_REGISTERED_REDIRECT_URI = "https://app.skyvern.com/integrations/google/callback"


def test_validate_redirect_uri_requires_exact_registered_uri(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_REDIRECT_URIS", [_REGISTERED_REDIRECT_URI])

    google_oauth_service._validate_redirect_uri(_REGISTERED_REDIRECT_URI)

    for redirect_uri in (
        "HTTPS://APP.skyvern.com/integrations/google/callback",
        "https://app.skyvern.com:443/integrations/google/callback",
        "https://evil.example.com/integrations/google/callback",
        "https://app.skyvern.com/integrations/google/callback/other",
        "https://app.skyvern.com/other/callback",
        "https://app.skyvern.com/integrations/google/callback?next=x",
        "https://app.skyvern.com/integrations/google/callback#frag",
        "https://app.skyvern.com:8443/integrations/google/callback",
        "https://app.skyvern.com@evil.example.com/integrations/google/callback",
        "https://app.skyvern.com/integrations/google/../google/callback",
        "https://app.skyvern.com/integrations/google/%2e%2e/google/callback",
        "https://app.skyvern.com/integrations/google/%2e/callback",
        "https://app.skyvern.com/integrations/google/%2E%2E/google/callback",
        "https://app.skyvern.com/integrations/google/.%2E/google/callback",
        "https://app.skyvern.com/integrations/google/call%62ack",
        "https://app.skyvern.com/integ\trations/google/callback",
        "https://app.skyvern.com/integ\rrations/google/callback",
        "https://app.skyvern.com/integ\nrations/google/callback",
        "https://app.skyvern.com/integrations/google/callback ",
    ):
        with pytest.raises(google_oauth_service.InvalidRedirectURIError):
            google_oauth_service._validate_redirect_uri(redirect_uri)


def test_validate_redirect_uri_rejects_http_on_registered_host(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_REDIRECT_URIS",
        [_REGISTERED_REDIRECT_URI, "http://app.skyvern.com/integrations/google/callback"],
    )
    with pytest.raises(google_oauth_service.InvalidRedirectURIError, match="https"):
        google_oauth_service._validate_redirect_uri("http://app.skyvern.com/integrations/google/callback")


def test_validate_redirect_uri_loopback_requires_registered_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """A web-application client gets no RFC 8252 loopback port variance."""
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_REDIRECT_URIS",
        ["http://localhost:5173/integrations/google/callback"],
    )
    google_oauth_service._validate_redirect_uri("http://localhost:5173/integrations/google/callback")
    for redirect_uri in (
        "http://localhost:8080/integrations/google/callback",
        "http://localhost:8080/other",
        "http://127.0.0.1:5173/integrations/google/callback",
        "https://localhost:5173/integrations/google/callback",
    ):
        with pytest.raises(google_oauth_service.InvalidRedirectURIError):
            google_oauth_service._validate_redirect_uri(redirect_uri)


def test_validate_redirect_uri_uses_organization_registered_uris(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_REDIRECT_URIS", [_REGISTERED_REDIRECT_URI])
    client_config = google_oauth_service.GoogleOAuthClientConfig(
        client_id="org-client",
        client_secret="org-secret",
        redirect_uris=["https://org.example.com/integrations/google/callback"],
    )

    google_oauth_service._validate_redirect_uri("https://org.example.com/integrations/google/callback", client_config)
    with pytest.raises(google_oauth_service.InvalidRedirectURIError):
        google_oauth_service._validate_redirect_uri(_REGISTERED_REDIRECT_URI, client_config)
    with pytest.raises(google_oauth_service.InvalidRedirectURIError):
        google_oauth_service._validate_redirect_uri("https://org.example.com/other", client_config)


def test_validate_redirect_uri_empty_allowlist_dev_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    """No registered URIs + no client_id = dev fallback; keeps local dev ergonomic."""
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_REDIRECT_URIS", [], raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", None, raising=False)
    google_oauth_service._validate_redirect_uri("https://anywhere.example.com/cb")


def test_validate_redirect_uri_empty_allowlist_raises_when_client_id_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No registered URIs + client_id configured = misconfigured prod; must fail closed."""
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_REDIRECT_URIS", [], raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    with pytest.raises(google_oauth_service.InvalidRedirectURIError):
        google_oauth_service._validate_redirect_uri(_REGISTERED_REDIRECT_URI)


@pytest.mark.asyncio
async def test_refresh_access_token_uses_credentials_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "secret", raising=False)

    captured: dict = {}

    class _FakeCreds:
        def __init__(self, **kwargs) -> None:
            captured["init_kwargs"] = kwargs
            self.token: str | None = None
            self.expiry = None

        def refresh(self, request) -> None:
            captured["refresh_request_type"] = type(request).__name__
            self.token = "at-refreshed"

    monkeypatch.setattr(google_oauth_service, "Credentials", _FakeCreds)

    result = await google_oauth_service.refresh_access_token("rt-1")

    assert result == {"access_token": "at-refreshed", "expiry": None}
    assert captured["init_kwargs"]["refresh_token"] == "rt-1"
    assert captured["init_kwargs"]["client_id"] == "cid"
    assert captured["init_kwargs"]["token_uri"] == google_oauth_service.GOOGLE_TOKEN_ENDPOINT
    assert captured["refresh_request_type"] == "Request"


@pytest.mark.asyncio
async def test_refresh_access_token_wraps_google_auth_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from google.auth.exceptions import RefreshError

    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "secret", raising=False)

    class _FakeCreds:
        def __init__(self, **_kwargs) -> None:
            self.token = None
            self.expiry = None

        def refresh(self, _request) -> None:
            raise RefreshError("invalid_grant")

    monkeypatch.setattr(google_oauth_service, "Credentials", _FakeCreds)

    # invalid_grant surfaces as a RefreshError; classify it as an expired refresh token so callers
    # can flip the credential to "needs reconnect" rather than treat it as a transient failure.
    with pytest.raises(google_oauth_service.ExpiredRefreshTokenError, match="rejected the refresh token"):
        await google_oauth_service.refresh_access_token("rt-bad")


@pytest.mark.asyncio
async def test_refresh_access_token_does_not_expire_credential_for_invalid_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from google.auth.exceptions import RefreshError

    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "secret", raising=False)

    class _FakeCreds:
        def __init__(self, **_kwargs) -> None:
            self.token = None
            self.expiry = None

        def refresh(self, _request) -> None:
            raise RefreshError("invalid_client: client authentication failed", {"error": "invalid_client"})

    monkeypatch.setattr(google_oauth_service, "Credentials", _FakeCreds)

    with pytest.raises(google_oauth_service.MissingAccessTokenError, match="refresh failed") as excinfo:
        await google_oauth_service.refresh_access_token("rt-valid")
    assert not isinstance(excinfo.value, google_oauth_service.ExpiredRefreshTokenError)


@pytest.mark.asyncio
async def test_credentials_from_secrets_wraps_google_auth_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from google.auth.exceptions import RefreshError

    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "secret", raising=False)

    class _FakeCreds:
        def __init__(self, **_kwargs) -> None:
            self.token = None

        def refresh(self, _request) -> None:
            raise RefreshError(
                "invalid_grant: Token has been expired or revoked.",
                {"error": "invalid_grant"},
            )

    monkeypatch.setattr(google_oauth_service, "Credentials", _FakeCreds)

    secrets = google_oauth_service.GoogleCredentialSecrets(refresh_token="rt-1", scopes=["https://a"])
    with pytest.raises(google_oauth_service.ExpiredRefreshTokenError, match="rejected the refresh token"):
        await google_oauth_service.credentials_from_secrets(secrets)


@pytest.mark.asyncio
async def test_credentials_from_secrets_raises_on_client_config_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    resolve_mock = AsyncMock(
        return_value=google_oauth_service.GoogleOAuthClientConfigResolution(
            config=google_oauth_service.GoogleOAuthClientConfig(client_id="new", client_secret="secret"),
            source="organization",
        )
    )
    monkeypatch.setattr(google_oauth_service, "resolve_client_config", resolve_mock)

    class _UnexpectedCreds:
        def __init__(self, **_kwargs) -> None:
            raise AssertionError("Credentials should not be constructed")

    monkeypatch.setattr(google_oauth_service, "Credentials", _UnexpectedCreds)

    secrets = google_oauth_service.GoogleCredentialSecrets(
        refresh_token="rt-1",
        scopes=["https://a"],
        client_id="old",
    )
    with pytest.raises(google_oauth_service.ClientConfigMismatchError, match="configuration changed"):
        await google_oauth_service.credentials_from_secrets(secrets, organization_id="org_1")

    resolve_mock.assert_awaited_once_with("org_1", strict=False)


@pytest.mark.asyncio
async def test_credentials_from_secrets_allows_matching_client_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    config = google_oauth_service.GoogleOAuthClientConfig(client_id="client-1", client_secret="secret")
    resolve_mock = AsyncMock(
        return_value=google_oauth_service.GoogleOAuthClientConfigResolution(config=config, source="organization")
    )
    monkeypatch.setattr(google_oauth_service, "resolve_client_config", resolve_mock)
    captured: dict = {}

    class _FakeCreds:
        def __init__(self, **kwargs) -> None:
            captured["init_kwargs"] = kwargs
            self.token: str | None = None

        def refresh(self, request) -> None:
            self.token = "at-refreshed"

    monkeypatch.setattr(google_oauth_service, "Credentials", _FakeCreds)

    secrets = google_oauth_service.GoogleCredentialSecrets(
        refresh_token="rt-decoded",
        scopes=["https://a"],
        client_id="client-1",
    )
    creds = await google_oauth_service.credentials_from_secrets(secrets, organization_id="org_1")

    assert creds.token == "at-refreshed"
    assert captured["init_kwargs"]["client_id"] == "client-1"
    assert captured["init_kwargs"]["client_secret"] == "secret"
    resolve_mock.assert_awaited_once_with("org_1", strict=False)


@pytest.mark.asyncio
async def test_credentials_from_secrets_returns_refreshed_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "secret", raising=False)

    captured: dict = {}

    class _FakeCreds:
        def __init__(self, **kwargs) -> None:
            captured["init_kwargs"] = kwargs
            self.token: str | None = None

        def refresh(self, request) -> None:
            self.token = "at-refreshed"

    monkeypatch.setattr(google_oauth_service, "Credentials", _FakeCreds)

    secrets = google_oauth_service.GoogleCredentialSecrets(
        refresh_token="rt-decoded",
        scopes=["https://a", "https://b"],
    )
    creds = await google_oauth_service.credentials_from_secrets(secrets)

    assert creds.token == "at-refreshed"
    assert captured["init_kwargs"]["refresh_token"] == "rt-decoded"
    assert captured["init_kwargs"]["scopes"] == ["https://a", "https://b"]


def test_update_google_oauth_credential_request_strips_whitespace() -> None:
    request = UpdateGoogleOAuthCredentialRequest(credential_name="  Personal Gmail  ")
    assert request.credential_name == "Personal Gmail"


def test_update_google_oauth_credential_request_rejects_blank() -> None:
    with pytest.raises(ValidationError):
        UpdateGoogleOAuthCredentialRequest(credential_name="   ")


def test_update_google_oauth_credential_request_rejects_empty() -> None:
    with pytest.raises(ValidationError):
        UpdateGoogleOAuthCredentialRequest(credential_name="")


def test_update_google_oauth_credential_request_enforces_max_length() -> None:
    with pytest.raises(ValidationError):
        UpdateGoogleOAuthCredentialRequest(credential_name="x" * 129)


@pytest.mark.asyncio
async def test_google_oauth_callback_rejects_changed_client_before_exchange(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from skyvern.forge.sdk.db.repositories.google_oauth import PendingConsentContext

    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    load_mock = AsyncMock(
        return_value=PendingConsentContext(
            credential_id="goac_1",
            consent_redirect_uri="https://x/cb",
            consent_code_verifier="verifier",
            client_id="old-client",
        )
    )
    resolve_mock = AsyncMock(
        return_value=google_oauth_service.GoogleOAuthClientConfigResolution(
            config=google_oauth_service.GoogleOAuthClientConfig(client_id="new-client", client_secret="secret"),
            source="organization",
        )
    )
    exchange_mock = AsyncMock()
    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "load_pending_consent_context", load_mock)
    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "resolve_client_config", resolve_mock)
    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "exchange_code_for_tokens", exchange_mock)

    with pytest.raises(HTTPException) as exc_info:
        await google_oauth_routes.google_oauth_callback(
            CreateGoogleOAuthCallbackRequest(code="code", state="nonce"),
            current_org=SimpleNamespace(organization_id="org_1"),
            current_user_id="user_1",
        )

    assert exc_info.value.status_code == 409
    assert (
        exc_info.value.detail
        == "Google OAuth client configuration changed since consent started; restart the connection"
    )
    load_mock.assert_awaited_once_with(organization_id="org_1", state="nonce", initiator_id="user_1")
    resolve_mock.assert_awaited_once_with("org_1")
    exchange_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("context_client_id", "resolved_client_id"),
    [
        ("old-client", "old-client"),
        (None, None),
    ],
)
async def test_google_oauth_callback_allows_matching_or_legacy_client(
    monkeypatch: pytest.MonkeyPatch,
    context_client_id: str | None,
    resolved_client_id: str | None,
) -> None:
    from skyvern.forge.sdk.db.repositories.google_oauth import PendingConsentContext

    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    load_mock = AsyncMock(
        return_value=PendingConsentContext(
            credential_id="goac_1",
            consent_redirect_uri="https://x/cb",
            consent_code_verifier="verifier",
            client_id=context_client_id,
        )
    )
    resolved_config = (
        google_oauth_service.GoogleOAuthClientConfig(client_id=resolved_client_id, client_secret="secret")
        if resolved_client_id
        else None
    )
    resolve_mock = AsyncMock(
        return_value=google_oauth_service.GoogleOAuthClientConfigResolution(
            config=resolved_config,
            source="organization" if resolved_config else "missing",
        )
    )
    exchange_mock = AsyncMock(
        return_value={
            "refresh_token": "refresh-token",
            "scope": "https://www.googleapis.com/auth/spreadsheets",
        }
    )
    credential = GoogleOAuthCredentialBase(
        id="goac_1",
        organization_id="org_1",
        credential_name="Default",
        provider="google",
        state="active",
        scopes_requested=[],
        scopes_granted=["https://www.googleapis.com/auth/spreadsheets"],
        created_at=datetime.datetime.utcnow(),
        modified_at=datetime.datetime.utcnow(),
    )
    promoted: list[dict[str, Any]] = []

    async def promote(**kwargs: Any) -> GoogleOAuthCredentialBase:
        promoted.append(kwargs)
        return credential

    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "load_pending_consent_context", load_mock)
    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "resolve_client_config", resolve_mock)
    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "exchange_code_for_tokens", exchange_mock)
    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "promote_pending_credential", promote)

    response = await google_oauth_routes.google_oauth_callback(
        CreateGoogleOAuthCallbackRequest(code="code", state="nonce"),
        current_org=SimpleNamespace(organization_id="org_1"),
        current_user_id="user_1",
    )

    assert response.credential.id == "goac_1"
    exchange_mock.assert_awaited_once_with(
        code="code",
        redirect_uri="https://x/cb",
        code_verifier="verifier",
        organization_id="org_1",
        client_config=resolved_config,
    )
    assert promoted == [
        {
            "organization_id": "org_1",
            "state": "nonce",
            "initiator_id": "user_1",
            "refresh_token": "refresh-token",
            "scopes_granted": ["https://www.googleapis.com/auth/spreadsheets"],
            "identity": None,
            "credential_id": "goac_1",
            "is_claim": False,
            "consent_client_id": context_client_id,
        }
    ]


@pytest.mark.asyncio
async def test_google_oauth_callback_email_capture_is_authoritative(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from skyvern.forge.sdk.db.repositories.google_oauth import PendingConsentContext

    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    gmail_scope = google_oauth_service.GOOGLE_GMAIL_SCOPES[0]
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    credential = GoogleOAuthCredentialBase(
        id="goac_1",
        organization_id="org_1",
        credential_name="Default",
        provider="google",
        state="active",
        scopes_requested=[gmail_scope],
        scopes_granted=[gmail_scope],
        email_address="old@example.test",
        created_at=now,
        modified_at=now,
    )
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "load_pending_consent_context",
        AsyncMock(
            return_value=PendingConsentContext(
                credential_id=credential.id,
                consent_redirect_uri="https://x/cb",
                consent_code_verifier="verifier",
            )
        ),
    )
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "resolve_client_config",
        AsyncMock(
            return_value=google_oauth_service.GoogleOAuthClientConfigResolution(
                config=None,
                source="missing",
            )
        ),
    )
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "exchange_code_for_tokens",
        AsyncMock(
            return_value={
                "refresh_token": "refresh-token",
                "access_token": "access-token",
                "scope": gmail_scope,
            }
        ),
    )
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "promote_pending_credential",
        AsyncMock(return_value=credential),
    )
    monkeypatch.setattr(
        google_oauth_routes.google_gmail_service,
        "fetch_profile_email",
        AsyncMock(return_value="Fresh@Example.Test"),
    )
    update_email_address = AsyncMock(return_value=True)
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "update_email_address",
        update_email_address,
    )

    response = await google_oauth_routes.google_oauth_callback(
        CreateGoogleOAuthCallbackRequest(code="code", state="nonce"),
        current_org=SimpleNamespace(organization_id="org_1"),
        current_user_id="user_1",
    )

    assert response.credential.email_address == "fresh@example.test"
    update_email_address.assert_awaited_once_with(
        organization_id="org_1",
        credential_id="goac_1",
        email_address="fresh@example.test",
        only_if_null=False,
        expected_version=now,
    )


@pytest.mark.asyncio
async def test_google_email_backfill_uses_post_rotation_version_and_normalizes_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pre_rotation_version = datetime.datetime(2026, 7, 30, 12, 0, 0)
    post_rotation_version = datetime.datetime(2026, 7, 30, 12, 1, 0)
    credential = GoogleOAuthCredentialBase(
        id="goac_rotated",
        organization_id="org_1",
        credential_name="Default",
        provider="google",
        state="active",
        scopes_requested=list(google_oauth_service.GOOGLE_GMAIL_SCOPES),
        scopes_granted=list(google_oauth_service.GOOGLE_GMAIL_SCOPES),
        created_at=pre_rotation_version,
        modified_at=pre_rotation_version,
    )
    monkeypatch.setattr(google_oauth_routes, "_EMAIL_BACKFILL_FAILURES", {})
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "load_credential_secrets",
        AsyncMock(return_value="secrets"),
    )
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "refresh_and_rotate",
        AsyncMock(
            return_value=google_oauth_service.GoogleRefreshResult(
                access_token="access-token",
                credential_version=post_rotation_version,
            )
        ),
    )
    monkeypatch.setattr(
        google_oauth_routes.google_gmail_service,
        "fetch_profile_email",
        AsyncMock(return_value="Rotated@Example.Test"),
    )
    update_email_address = AsyncMock(return_value=True)
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "update_email_address",
        update_email_address,
    )

    await google_oauth_routes._backfill_google_email_addresses(
        organization_id="org_1",
        credentials=[credential],
    )

    update_email_address.assert_awaited_once_with(
        organization_id="org_1",
        credential_id="goac_rotated",
        email_address="rotated@example.test",
        only_if_null=True,
        expected_version=post_rotation_version,
    )
    assert credential.email_address == "rotated@example.test"


@pytest.mark.asyncio
async def test_google_email_backfill_randomizes_candidates_and_uses_null_and_version_guards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    credentials = [
        GoogleOAuthCredentialBase(
            id=f"goac_{index}",
            organization_id="org_1",
            credential_name="Default",
            provider="google",
            state="active",
            scopes_requested=list(google_oauth_service.GOOGLE_GMAIL_SCOPES),
            scopes_granted=list(google_oauth_service.GOOGLE_GMAIL_SCOPES),
            created_at=now,
            modified_at=now + datetime.timedelta(seconds=index),
        )
        for index in range(5)
    ]
    selected = [credentials[4], credentials[2], credentials[0]]
    sample = MagicMock(return_value=selected)
    monkeypatch.setattr(google_oauth_routes, "_EMAIL_BACKFILL_FAILURES", {})
    monkeypatch.setattr(google_oauth_routes.random, "sample", sample)
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "load_credential_secrets",
        AsyncMock(side_effect=lambda **kwargs: kwargs["credential_id"]),
    )
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "refresh_and_rotate",
        AsyncMock(
            side_effect=lambda *, organization_id, credential_id, credential_secrets: (
                google_oauth_service.GoogleRefreshResult(
                    access_token=f"token-{credential_secrets}",
                    credential_version=next(item.modified_at for item in selected if item.id == credential_id),
                )
            )
        ),
    )
    monkeypatch.setattr(
        google_oauth_routes.google_gmail_service,
        "fetch_profile_email",
        AsyncMock(side_effect=lambda access_token: f"{access_token}@example.test"),
    )
    update_email_address = AsyncMock(side_effect=[True, False, True])
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "update_email_address",
        update_email_address,
    )

    await google_oauth_routes._backfill_google_email_addresses(
        organization_id="org_1",
        credentials=credentials,
    )

    sample.assert_called_once_with(credentials, k=3)
    assert [awaited.kwargs["credential_id"] for awaited in update_email_address.await_args_list] == [
        credential.id for credential in selected
    ]
    assert all(awaited.kwargs["only_if_null"] is True for awaited in update_email_address.await_args_list)
    assert [awaited.kwargs["expected_version"] for awaited in update_email_address.await_args_list] == [
        credential.modified_at for credential in selected
    ]
    assert selected[0].email_address == "token-goac_4@example.test"
    assert selected[1].email_address is None
    assert selected[2].email_address == "token-goac_0@example.test"
    assert google_oauth_routes._EMAIL_BACKFILL_FAILURES == {}


@pytest.mark.asyncio
async def test_google_email_backfill_does_not_retry_failed_resolution_within_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    credential = GoogleOAuthCredentialBase(
        id="goac_failed",
        organization_id="org_1",
        credential_name="Default",
        provider="google",
        state="active",
        scopes_requested=list(google_oauth_service.GOOGLE_GMAIL_SCOPES),
        scopes_granted=list(google_oauth_service.GOOGLE_GMAIL_SCOPES),
        created_at=now,
        modified_at=now,
    )
    monkeypatch.setattr(google_oauth_routes, "_EMAIL_BACKFILL_FAILURES", {})
    monotonic_time = [100.0]
    monkeypatch.setattr(google_oauth_routes.time, "monotonic", lambda: monotonic_time[0])
    load_secrets = AsyncMock(return_value="secrets")
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "load_credential_secrets",
        load_secrets,
    )
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "refresh_and_rotate",
        AsyncMock(
            return_value=google_oauth_service.GoogleRefreshResult(
                access_token="access-token",
                credential_version=now,
            )
        ),
    )
    monkeypatch.setattr(
        google_oauth_routes.google_gmail_service,
        "fetch_profile_email",
        AsyncMock(return_value=None),
    )

    await google_oauth_routes._backfill_google_email_addresses(
        organization_id="org_1",
        credentials=[credential],
    )
    await google_oauth_routes._backfill_google_email_addresses(
        organization_id="org_1",
        credentials=[credential],
    )

    load_secrets.assert_awaited_once()

    monotonic_time[0] = 3701.0
    await google_oauth_routes._backfill_google_email_addresses(
        organization_id="org_1",
        credentials=[credential],
    )

    assert load_secrets.await_count == 2


@pytest.mark.asyncio
async def test_google_email_backfill_caches_cancelled_resolution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
    credential = GoogleOAuthCredentialBase(
        id="goac_slow",
        organization_id="org_1",
        credential_name="Default",
        provider="google",
        state="active",
        scopes_requested=list(google_oauth_service.GOOGLE_GMAIL_SCOPES),
        scopes_granted=list(google_oauth_service.GOOGLE_GMAIL_SCOPES),
        created_at=now,
        modified_at=now,
    )
    monkeypatch.setattr(google_oauth_routes, "_EMAIL_BACKFILL_FAILURES", {})
    load_secrets = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(
        google_oauth_routes.google_oauth_service,
        "load_credential_secrets",
        load_secrets,
    )

    with pytest.raises(asyncio.CancelledError):
        await google_oauth_routes._backfill_google_email_addresses(
            organization_id="org_1",
            credentials=[credential],
        )
    await google_oauth_routes._backfill_google_email_addresses(
        organization_id="org_1",
        credentials=[credential],
    )

    load_secrets.assert_awaited_once()


@pytest.mark.asyncio
async def test_rename_credential_delegates_to_repo(monkeypatch: pytest.MonkeyPatch) -> None:
    renamed = SimpleNamespace(id="goac_1", credential_name="Personal Gmail")
    rename_mock = AsyncMock(return_value=renamed)
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(google_oauth=SimpleNamespace(rename_active=rename_mock)),
        raising=False,
    )

    result = await google_oauth_service.rename_credential(
        organization_id="org_1",
        credential_id="goac_1",
        credential_name="Personal Gmail",
    )
    assert result is renamed
    rename_mock.assert_awaited_once()
    kwargs = rename_mock.await_args.kwargs
    assert kwargs["organization_id"] == "org_1"
    assert kwargs["credential_id"] == "goac_1"
    assert kwargs["credential_name"] == "Personal Gmail"


@pytest.mark.asyncio
async def test_rename_credential_returns_none_when_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    rename_mock = AsyncMock(return_value=None)
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(google_oauth=SimpleNamespace(rename_active=rename_mock)),
        raising=False,
    )
    result = await google_oauth_service.rename_credential(
        organization_id="org_1",
        credential_id="goac_missing",
        credential_name="Anything",
    )
    assert result is None


def test_require_scopes_from_token_returns_scope_when_present() -> None:
    from skyvern.forge.sdk.routes import google_oauth as oauth_route

    assert oauth_route._require_scopes_from_token({"scope": "https://a https://b"}) == ["https://a", "https://b"]


def test_require_scopes_from_token_raises_on_missing_scope() -> None:
    from fastapi import HTTPException

    from skyvern.forge.sdk.routes import google_oauth as oauth_route

    with pytest.raises(HTTPException) as excinfo:
        oauth_route._require_scopes_from_token({})
    assert excinfo.value.status_code == 400
    assert "scope" in excinfo.value.detail.lower()


def test_require_scopes_from_token_raises_on_empty_scope_string() -> None:
    """Google returns an empty scope string on partial consent; must fail closed, not default."""
    from fastapi import HTTPException

    from skyvern.forge.sdk.routes import google_oauth as oauth_route

    with pytest.raises(HTTPException) as excinfo:
        oauth_route._require_scopes_from_token({"scope": ""})
    assert excinfo.value.status_code == 400
    assert "scope" in excinfo.value.detail.lower()


def test_require_scopes_from_token_raises_on_whitespace_only_scope() -> None:
    from fastapi import HTTPException

    from skyvern.forge.sdk.routes import google_oauth as oauth_route

    with pytest.raises(HTTPException):
        oauth_route._require_scopes_from_token({"scope": "   "})


# ---------------------------------------------------------------------------
# _validate_app_origin tests
# ---------------------------------------------------------------------------


def test_validate_app_origin_exact_match_https(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_APP_ORIGINS",
        ["https://app.skyvern.com"],
        raising=False,
    )
    google_oauth_service._validate_app_origin("https://app.skyvern.com")


def test_validate_app_origin_exact_match_http_localhost(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_APP_ORIGINS",
        ["http://localhost:5173"],
        raising=False,
    )
    google_oauth_service._validate_app_origin("http://localhost:5173")


def test_validate_app_origin_rejects_non_matching_exact(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_APP_ORIGINS",
        ["https://app.skyvern.com"],
        raising=False,
    )
    with pytest.raises(google_oauth_service.InvalidAppOriginError, match="not allowed"):
        google_oauth_service._validate_app_origin("https://evil.example.com")


def test_validate_app_origin_suffix_wildcard_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_APP_ORIGINS",
        ["*.vercel.app"],
        raising=False,
    )
    google_oauth_service._validate_app_origin("https://skyvern-cloud-git-main-skyvern.vercel.app")


def test_validate_app_origin_suffix_wildcard_matches_with_port(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_APP_ORIGINS",
        ["*.example.com", "https://app.example.org"],
        raising=False,
    )
    google_oauth_service._validate_app_origin("https://preview.example.com:3000")
    google_oauth_service._validate_app_origin("https://app.example.org")
    for origin in (
        "https://evil.example\\@preview.example.com",
        "https://evil.example@preview.example.com",
        "https://preview.example.com\\path",
        "https://preview.example.com/",
        "https://app.example.org/path",
        "https://preview.example.com?",
        "https://preview.example.com#",
        "https://preview.example.com\t",
        "https://preview.example.com\x80",
        "https://preview.example.com:invalid",
        "https://preview.example.com:",
    ):
        with pytest.raises(google_oauth_service.InvalidAppOriginError):
            google_oauth_service._validate_app_origin(origin)


def test_validate_app_origin_suffix_wildcard_rejects_bare_suffix(monkeypatch: pytest.MonkeyPatch) -> None:
    """'vercel.app' itself must not match '*.vercel.app'."""
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_APP_ORIGINS",
        ["*.vercel.app"],
        raising=False,
    )
    with pytest.raises(google_oauth_service.InvalidAppOriginError):
        google_oauth_service._validate_app_origin("https://vercel.app")


def test_validate_app_origin_suffix_wildcard_rejects_spoof_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    """'attacker-vercel.app' must not match '*.vercel.app'."""
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_APP_ORIGINS",
        ["*.vercel.app"],
        raising=False,
    )
    with pytest.raises(google_oauth_service.InvalidAppOriginError):
        google_oauth_service._validate_app_origin("https://attacker-vercel.app")


def test_validate_app_origin_suffix_wildcard_rejects_spoof_suffix(monkeypatch: pytest.MonkeyPatch) -> None:
    """'vercel.app.evil.com' must not match '*.vercel.app'."""
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_APP_ORIGINS",
        ["*.vercel.app"],
        raising=False,
    )
    with pytest.raises(google_oauth_service.InvalidAppOriginError):
        google_oauth_service._validate_app_origin("https://vercel.app.evil.com")


def test_validate_app_origin_wildcard_requires_https(monkeypatch: pytest.MonkeyPatch) -> None:
    """Wildcard entries only match https, not http."""
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_APP_ORIGINS",
        ["*.vercel.app"],
        raising=False,
    )
    with pytest.raises(google_oauth_service.InvalidAppOriginError):
        google_oauth_service._validate_app_origin("http://skyvern-cloud-git-main-skyvern.vercel.app")


def test_validate_app_origin_empty_allowlist_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_APP_ORIGINS", [], raising=False)
    with pytest.raises(google_oauth_service.InvalidAppOriginError, match="not configured"):
        google_oauth_service._validate_app_origin("https://app.skyvern.com")


@pytest.mark.asyncio
async def test_start_authorization_persists_app_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "csecret", raising=False)
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_REDIRECT_URIS",
        ["https://app-staging.skyvern.com/integrations/google/callback"],
        raising=False,
    )
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_APP_ORIGINS", ["*.vercel.app"], raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )
    monkeypatch.setattr(google_oauth_service, "generate_google_oauth_credential_id", lambda: "goac_test2")

    insert_mock = AsyncMock(return_value=SimpleNamespace(id="goac_test2", organization_id="org_1"))
    fake_repo = SimpleNamespace(insert_pending_credential=insert_mock)
    organizations = SimpleNamespace(get_valid_org_auth_token=AsyncMock(return_value=None))
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(google_oauth=fake_repo, organizations=organizations),
        raising=False,
    )

    result = await google_oauth_service.start_authorization(
        organization_id="org_1",
        redirect_uri="https://app-staging.skyvern.com/integrations/google/callback",
        credential_name="Test",
        app_origin="https://skyvern-cloud-git-branch-skyvern.vercel.app",
    )

    assert result.state
    insert_mock.assert_awaited_once()
    insert_kwargs = insert_mock.await_args.kwargs
    assert insert_kwargs["consent_app_origin"] == "https://skyvern-cloud-git-branch-skyvern.vercel.app"


@pytest.mark.asyncio
async def test_start_authorization_rejects_bad_app_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(google_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "csecret", raising=False)
    monkeypatch.setattr(
        google_oauth_service.settings,
        "GOOGLE_OAUTH_REDIRECT_URIS",
        ["https://app-staging.skyvern.com/integrations/google/callback"],
        raising=False,
    )
    monkeypatch.setattr(
        google_oauth_service.settings, "GOOGLE_OAUTH_APP_ORIGINS", ["https://app.skyvern.com"], raising=False
    )
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=True),
    )

    insert_mock = AsyncMock()
    fake_repo = SimpleNamespace(insert_pending_credential=insert_mock)
    organizations = SimpleNamespace(get_valid_org_auth_token=AsyncMock(return_value=None))
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(google_oauth=fake_repo, organizations=organizations),
        raising=False,
    )

    with pytest.raises(google_oauth_service.InvalidAppOriginError):
        await google_oauth_service.start_authorization(
            organization_id="org_1",
            redirect_uri="https://app-staging.skyvern.com/integrations/google/callback",
            app_origin="https://evil.example.com",
        )
    insert_mock.assert_not_awaited()


def test_google_oauth_credential_response_exposes_app_origin() -> None:
    import datetime

    from skyvern.forge.sdk.schemas.google_oauth import GoogleOAuthCredentialBase, GoogleOAuthCredentialResponse

    cred = GoogleOAuthCredentialBase(
        id="goac_1",
        organization_id="o_1",
        credential_name="Default",
        provider="google",
        state="active",
        scopes_requested=[],
        scopes_granted=[],
        created_at=datetime.datetime.utcnow(),
        modified_at=datetime.datetime.utcnow(),
    )
    resp = GoogleOAuthCredentialResponse(credential=cred, app_origin="https://foo.vercel.app")
    assert resp.app_origin == "https://foo.vercel.app"

    resp_no_origin = GoogleOAuthCredentialResponse(credential=cred)
    assert resp_no_origin.app_origin is None


class _ConsentRepoDouble:
    """In-memory stand-in for the consent-nonce lifecycle: insert, look up, consume once."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    async def insert_pending_credential(self, **kwargs: Any) -> SimpleNamespace:
        self.rows[kwargs["consent_nonce"]] = kwargs
        return SimpleNamespace(id=kwargs["credential_id"], organization_id=kwargs["organization_id"])

    async def load_pending_by_nonce(
        self,
        organization_id: str,
        nonce: str,
        now: datetime.datetime | None = None,
        *,
        access: Any = None,
    ) -> Any:
        from skyvern.forge.sdk.db.repositories.google_oauth import PendingConsentContext

        row = self.rows.get(nonce)
        if row is None or row["organization_id"] != organization_id:
            return None
        return PendingConsentContext(
            credential_id=row["credential_id"],
            consent_redirect_uri=row["consent_redirect_uri"],
            consent_code_verifier=row["consent_code_verifier"],
            consent_app_origin=row.get("consent_app_origin"),
            client_id=row.get("client_id"),
        )

    async def promote_pending_to_active(
        self,
        organization_id: str,
        nonce: str,
        **kwargs: Any,
    ) -> GoogleOAuthCredentialBase:
        row = self.rows.pop(nonce, None)
        if row is None or row["organization_id"] != organization_id:
            raise google_oauth_service.InvalidConsentNonceError("Unknown or already consumed OAuth consent nonce")
        return GoogleOAuthCredentialBase(
            id=row["credential_id"],
            organization_id=organization_id,
            credential_name=row["credential_name"],
            provider="google",
            state=google_oauth_service.STATE_ACTIVE,
            scopes_requested=row["scopes_requested"],
            scopes_granted=list(kwargs["scopes_granted"]),
            created_at=datetime.datetime.utcnow(),
            modified_at=datetime.datetime.utcnow(),
        )


def _install_consent_flow_doubles(monkeypatch: pytest.MonkeyPatch, repo: _ConsentRepoDouble) -> AsyncMock:
    monkeypatch.setattr(google_oauth_service.settings, "ENABLE_ENCRYPTION", True, raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_ID", "cid", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_CLIENT_SECRET", "csecret", raising=False)
    monkeypatch.setattr(google_oauth_service.settings, "GOOGLE_OAUTH_REDIRECT_URIS", ["https://x/cb"], raising=False)
    monkeypatch.setattr(
        google_oauth_service.SettingsManager,
        "get_settings",
        lambda: SimpleNamespace(ENABLE_ORGANIZATION_GOOGLE_OAUTH_CLIENT_CONFIG=False),
    )
    monkeypatch.setattr(
        google_oauth_service.app,
        "DATABASE",
        SimpleNamespace(google_oauth=repo, organizations=SimpleNamespace(get_valid_org_auth_token=AsyncMock())),
        raising=False,
    )
    monkeypatch.setattr(google_oauth_service, "encryptor", SimpleNamespace(encrypt=AsyncMock(return_value="ENC::rt")))
    monkeypatch.setattr(google_oauth_service.app, "CACHE", SimpleNamespace(set=AsyncMock()), raising=False)
    exchange_mock = AsyncMock(
        return_value={
            "access_token": "at",
            "refresh_token": "rt",
            "scope": "https://www.googleapis.com/auth/spreadsheets",
        }
    )
    monkeypatch.setattr(google_oauth_routes.google_oauth_service, "exchange_code_for_tokens", exchange_mock)
    return exchange_mock


@pytest.mark.asyncio
async def test_google_oauth_callback_rejects_state_redeemed_by_another_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A consent challenge is redeemable only by the caller that started it."""
    repo = _ConsentRepoDouble()
    exchange_mock = _install_consent_flow_doubles(monkeypatch, repo)

    start = await google_oauth_service.start_authorization(
        organization_id="org_1",
        redirect_uri="https://x/cb",
        initiator_id="user_initiator",
    )

    with pytest.raises(HTTPException) as exc_info:
        await google_oauth_routes.google_oauth_callback(
            CreateGoogleOAuthCallbackRequest(code="code", state=start.state),
            current_org=SimpleNamespace(organization_id="org_1"),
            current_user_id="user_other",
        )

    assert exc_info.value.status_code == 400
    # Reject before spending the one-time authorization code.
    exchange_mock.assert_not_awaited()
    # The challenge stays redeemable by the caller that started it.
    assert len(repo.rows) == 1


@pytest.mark.asyncio
async def test_google_oauth_callback_consumes_state_and_rejects_replay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _ConsentRepoDouble()
    _install_consent_flow_doubles(monkeypatch, repo)

    start = await google_oauth_service.start_authorization(
        organization_id="org_1",
        redirect_uri="https://x/cb",
        initiator_id="user_initiator",
    )

    response = await google_oauth_routes.google_oauth_callback(
        CreateGoogleOAuthCallbackRequest(code="code", state=start.state),
        current_org=SimpleNamespace(organization_id="org_1"),
        current_user_id="user_initiator",
    )
    assert response.credential.state == google_oauth_service.STATE_ACTIVE

    with pytest.raises(HTTPException) as exc_info:
        await google_oauth_routes.google_oauth_callback(
            CreateGoogleOAuthCallbackRequest(code="code", state=start.state),
            current_org=SimpleNamespace(organization_id="org_1"),
            current_user_id="user_initiator",
        )
    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["", "not-a-real-state"])
async def test_google_oauth_callback_rejects_unusable_state(
    monkeypatch: pytest.MonkeyPatch,
    state: str,
) -> None:
    repo = _ConsentRepoDouble()
    exchange_mock = _install_consent_flow_doubles(monkeypatch, repo)
    await google_oauth_service.start_authorization(
        organization_id="org_1",
        redirect_uri="https://x/cb",
        initiator_id="user_initiator",
    )

    with pytest.raises(HTTPException) as exc_info:
        await google_oauth_routes.google_oauth_callback(
            CreateGoogleOAuthCallbackRequest(code="code", state=state),
            current_org=SimpleNamespace(organization_id="org_1"),
            current_user_id="user_initiator",
        )

    assert exc_info.value.status_code == 400
    exchange_mock.assert_not_awaited()


def _connection(connection_id: str, name: str, state: str = "active", email: str | None = None) -> Any:
    now = datetime.datetime(2026, 9, 1)
    return GoogleOAuthCredentialBase(
        id=connection_id,
        organization_id="org_1",
        credential_name=name,
        email_address=email,
        state=state,
        scopes_requested=[],
        scopes_granted=["https://www.googleapis.com/auth/spreadsheets"],
        created_at=now,
        modified_at=now,
    )


@pytest.mark.parametrize(
    ("reference", "expected_status", "expected_id"),
    [
        ("Sheets Writer", "resolved", "goac_active"),
        ("sheets writer", "resolved", "goac_active"),
        ("writer@example.test", "resolved", "goac_active"),
        ("Shared Account", "ambiguous", None),
        ("No Such Connection", "not_found", None),
    ],
)
def test_connection_reference_resolution_prefers_active_rows_and_reports_ambiguity(
    reference: str,
    expected_status: str,
    expected_id: str | None,
) -> None:
    rows = [
        _connection("goac_active", "Sheets Writer", email="writer@example.test"),
        _connection("goac_stale", "sheets writer", state="error"),
        _connection("goac_twin_a", "Shared Account"),
        _connection("goac_twin_b", "shared account"),
    ]

    resolution = google_oauth_service.resolve_connection_reference(rows, reference)

    assert resolution.status == expected_status
    assert (resolution.credential.id if resolution.credential else None) == expected_id

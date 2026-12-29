import asyncio
import hashlib
import html
import json
import mimetypes
import os
import re
import shutil
import tempfile
import threading
import time
import zipfile
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, TypeAlias
from urllib.parse import parse_qsl, unquote, urlencode, urlparse

import aiohttp
import filetype
import structlog
from multidict import CIMultiDict, CIMultiDictProxy
from yarl import URL

from skyvern.config import settings
from skyvern.constants import (
    BROWSER_DOWNLOAD_TIMEOUT,
    BROWSER_DOWNLOADING_SUFFIX,
    MAX_IN_MEMORY_FILE_MB,
    REPO_ROOT_DIR,
)
from skyvern.exceptions import (
    BlockedHost,
    DownloadFileMaxSizeExceeded,
    DownloadFileMaxWaitingTime,
    GoogleDriveFileNotAccessible,
    HttpException,
    SkyvernHTTPException,
)
from skyvern.forge import app
from skyvern.forge.sdk.artifact.signing import parse_artifact_content_url
from skyvern.forge.sdk.artifact.storage.base import is_file_from_retry_attempt
from skyvern.forge.sdk.browser_action_policy import canonicalize_origin
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.aiohttp_helper import (
    SSRFGuardedResolver,
    _url_origin,
    prepare_redirect_credentials,
    ssrf_guarded_tcp_connector,
    validate_and_pin_fetch_url,
    validate_and_pin_redirect_url,
)
from skyvern.forge.sdk.core.hashing import diagnostic_fingerprint
from skyvern.forge.sdk.core.http_request_authorization import (
    GuardedHTTPResponseLimitExceeded,
    RedirectHopAuthorization,
    RedirectHopAuthorizer,
    authorize_request_hop_once,
    with_call_redirect_policy,
)
from skyvern.forge.sdk.db.id import is_uploaded_file_id
from skyvern.forge.sdk.services.artifact_reference_access import check_managed_file_reference
from skyvern.services import uploaded_file_service
from skyvern.utils.stoppable_file import StoppableFile
from skyvern.utils.url_validators import (
    MAX_SAFE_REDIRECTS,
    SAFE_REDIRECT_STATUS_CODES,
    encode_url,
    validate_fetch_host_header,
)

if TYPE_CHECKING:
    from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
    from skyvern.webeye.session_downloads import SessionDownloadWatch

LOG = structlog.get_logger()

_LOCAL_DOWNLOAD_ROOTS: set[str] = {os.path.realpath(os.path.join(settings.ARTIFACT_STORAGE_PATH, "downloads"))}
_GUARDED_FILE_REQUEST_TIMEOUT_SECONDS = 300.0

_FileVersion: TypeAlias = tuple[int, int, int, int, int]
_FILE_TIMESTAMP_TICK_NS = 20_000_000
_MAX_KNOWN_CHECKSUMS = 10_000
_sha256_by_file_version: dict[_FileVersion, str] = {}
_sha256_lock = threading.Lock()
_DEFAULT_RELAY_DOWNLOAD_LIMIT_BYTES = 500 * 1024 * 1024


def register_local_download_root(download_root: str) -> None:
    _LOCAL_DOWNLOAD_ROOTS.add(os.path.realpath(download_root))


def local_file_requires_organization(file_url: str) -> bool:
    scheme = urlparse(file_url).scheme
    if scheme not in ("", "file"):
        return False
    path = parse_uri_to_path(file_url) if scheme == "file" else file_url
    return not Path(path).resolve().is_relative_to((Path(REPO_ROOT_DIR) / "downloads").resolve())


async def resolve_uploaded_file_id(file_id: str, organization_id: str | None) -> str:
    """Turn a file id into the storage URI holding its bytes.

    The URI comes from the ``uploaded_files`` row rather than from input, and the org scope is
    part of the lookup, so a caller can only ever name their own organization's files.
    """
    if organization_id is None:
        raise PermissionError(f"No permission to access file: {file_id}")
    storage_uri = await uploaded_file_service.resolve_file_reference(
        file_id=file_id.strip(), organization_id=organization_id
    )
    if storage_uri is None:
        raise FileNotFoundError(f"File not found: {file_id}")
    return storage_uri


async def uploaded_file_id_for_local_uri(url: str, organization_id: str | None) -> str | None:
    """The file id behind a local-storage upload's ``file://`` URI, or None when it is not one.

    Local storage hands its upload URI to clients (the run form submits it), but the org's storage
    tree also holds artifacts and browser-session files, so only a live ``uploaded_files`` row for
    this exact URI and organization makes it readable as an upload.
    """
    if organization_id is None or urlparse(url).scheme != "file" or not _storage_manages_file(url, organization_id):
        return None
    return await uploaded_file_service.file_id_for_storage_uri(storage_uri=url, organization_id=organization_id)


_CONTENT_DISPOSITION_EXT_FILENAME_RE = re.compile(r"filename\*\s*=\s*UTF-8''([^;]+)", re.IGNORECASE)
_CONTENT_DISPOSITION_FILENAME_RE = re.compile(r'filename\s*=\s*(?:"([^"]*)"|([^;\s]+))', re.IGNORECASE)


def _filename_from_content_disposition(content_disposition: str) -> str | None:
    """RFC 6266 filename: the UTF-8 ``filename*`` form first, then a quoted or unquoted ``filename``."""
    if match := _CONTENT_DISPOSITION_EXT_FILENAME_RE.search(content_disposition):
        return unquote(match.group(1).strip())
    if match := _CONTENT_DISPOSITION_FILENAME_RE.search(content_disposition):
        return match.group(1) if match.group(1) is not None else match.group(2)
    return None


def get_file_name_and_suffix_from_headers(headers: CIMultiDictProxy[str] | dict[str, str]) -> tuple[str, str]:
    file_stem = ""
    file_suffix: str | None = ""
    # retrieve the stem and suffix from Content-Disposition
    content_disposition = headers.get("Content-Disposition")
    if content_disposition:
        filename = _filename_from_content_disposition(content_disposition)
        if filename:
            file_stem = Path(filename).stem
            file_suffix = Path(filename).suffix

    if file_suffix:
        return file_stem, file_suffix

    # retrieve the suffix from Content-Type
    content_type = headers.get("Content-Type")
    if content_type:
        if file_suffix := mimetypes.guess_extension(content_type.split(";")[0].strip()):
            return file_stem, file_suffix

    return file_stem, file_suffix or ""


def extract_google_drive_file_id(url: str) -> str | None:
    """Extract file ID from Google Drive URL."""
    # Handle format: https://drive.google.com/file/d/{file_id}/view
    match = re.search(r"/file/d/([a-zA-Z0-9_-]+)", url)
    if match:
        return match.group(1)
    return None


_GOOGLE_DRIVE_DOWNLOAD_HOSTS = ("drive.google.com", "drive.usercontent.google.com")
_GOOGLE_DRIVE_INTERSTITIAL_MAX_BYTES = 1024 * 1024
_GOOGLE_DRIVE_FORM_RE = re.compile(r'<form[^>]*\baction="([^"]+)"[^>]*>(.*?)</form>', re.IGNORECASE | re.DOTALL)
_GOOGLE_DRIVE_INPUT_RE = re.compile(r"<input\b[^>]*>", re.IGNORECASE)


def _is_google_drive_download_url(url: str) -> bool:
    return (urlparse(url).hostname or "").lower() in _GOOGLE_DRIVE_DOWNLOAD_HOSTS


def _extract_google_drive_interstitial_url(body: str) -> str | None:
    """Continuation URL from Drive's large-file/virus-scan interstitial form, or None when the
    HTML is a sign-in / permission-denied page carrying no download form."""
    for form_match in _GOOGLE_DRIVE_FORM_RE.finditer(body):
        action = html.unescape(form_match.group(1))
        params: dict[str, str] = {}
        for input_tag in _GOOGLE_DRIVE_INPUT_RE.findall(form_match.group(2)):
            name_match = re.search(r'\bname="([^"]*)"', input_tag, re.IGNORECASE)
            if not name_match:
                continue
            value_match = re.search(r'\bvalue="([^"]*)"', input_tag, re.IGNORECASE)
            params[html.unescape(name_match.group(1))] = html.unescape(value_match.group(1)) if value_match else ""
        # The confirm token distinguishes the download form from unrelated forms (e.g. sign-in).
        if "confirm" not in params:
            continue
        query = urlencode(params)
        if not query:
            return action
        return f"{action}&{query}" if "?" in action else f"{action}?{query}"

    link_match = re.search(r'href="([^"]*/uc\?[^"]*\bconfirm=[^"]*)"', body, re.IGNORECASE)
    if link_match:
        return html.unescape(link_match.group(1))
    return None


def _is_html_content_type(content_type: str | None) -> bool:
    if not content_type:
        return False
    return content_type.split(";")[0].strip().lower() == "text/html"


async def _read_bounded_chunks_text(chunks: AsyncIterator[bytes], max_bytes: int) -> str:
    body = bytearray()
    async for chunk in chunks:
        body.extend(chunk)
        if len(body) >= max_bytes:
            break
    return bytes(body).decode("utf-8", errors="replace")


def is_valid_mime_type(file_path: str) -> bool:
    mime_type, _ = mimetypes.guess_type(file_path)
    return mime_type is not None


def _determine_download_filename(
    filename: str | None,
    response_headers: CIMultiDictProxy[str] | dict[str, str],
    url: str,
) -> str:
    """Determine the filename for a downloaded file."""
    if filename:
        file_name = filename
        if not os.path.splitext(file_name)[1]:
            content_type = response_headers.get("Content-Type", "")
            if content_type:
                ext = mimetypes.guess_extension(content_type.split(";")[0].strip())
                if ext:
                    file_name = file_name + ext
        return sanitize_filename(file_name)

    file_name = ""
    file_suffix = ""
    header_stem = ""
    try:
        header_stem, file_suffix = get_file_name_and_suffix_from_headers(response_headers)
        file_name = header_stem
        if not file_suffix:
            LOG.warning("No extension name retrieved from HTTP headers")
    except Exception:
        LOG.exception("Failed to retrieve the file extension from HTTP headers")

    query_params = dict(parse_qsl(urlparse(url).query))
    if "download" in query_params:
        file_name = query_params["download"]

    if not file_name:
        LOG.info("No file name retrieved from HTTP headers, using the file name from the URL")
        file_name = os.path.basename(urlparse(url).path) or "download"

    # A Content-Disposition stem never carries its own suffix, even a lookalike ("data.csv" of "data.csv.pdf").
    if file_suffix and ((header_stem and file_name == header_stem) or not is_valid_mime_type(file_name)):
        LOG.info("No file extension detected, adding the extension from HTTP headers")
        file_name = file_name + file_suffix

    return sanitize_filename(file_name)


_MAX_FILENAME_BYTES = 255
_MAX_STAGING_SIBLINGS = 256


def _sibling_filename(name: str, attempt: int) -> str:
    """`report.pdf` -> `report (2).pdf`, keeping the extension and staying under NAME_MAX.

    The extension is load-bearing: SKY-11982 was a fleet-wide upload regression caused by
    attaching extensionless files that target-site validators reject.
    """
    stem, suffix = os.path.splitext(name)
    # splitext reads a leading dot as a dotfile, not an extension, so ".pdf" arrives as all stem.
    # Counting there would hand the site ".pdf (1)" and drop the extension a validator reads.
    if not suffix and name.startswith("."):
        stem, suffix = "", name
    marker = f" ({attempt})"
    # The result must fit NAME_MAX whatever it is built from: os.link raises ENAMETOOLONG rather
    # than FileExistsError, which would escape the retry below and fail a download the overwriting
    # path completed. A suffix wide enough to crowd out the budget is not an extension, so it is
    # capped before the stem is given the remainder.
    suffix = suffix.encode()[: _MAX_FILENAME_BYTES // 2].decode(errors="ignore")
    room = max(_MAX_FILENAME_BYTES - len(marker.encode()) - len(suffix.encode()), 0)
    stem = stem.encode()[:room].decode(errors="ignore")
    return f"{stem}{marker}{suffix}" if stem else f"{marker.strip()}{suffix}"


def _same_contents(left: Path, right: Path) -> bool:
    """Compared directly rather than with `filecmp.cmp`, whose process-global cache is keyed on
    (paths, size, mtime) and is shared by every thread, so a reused temp name could answer for a
    file it no longer describes."""
    if left.stat().st_size != right.stat().st_size:
        return False
    with left.open("rb") as left_file, right.open("rb") as right_file:
        while True:
            left_chunk, right_chunk = left_file.read(65536), right_file.read(65536)
            if left_chunk != right_chunk:
                return False
            if not left_chunk:
                return True


def _publish_preserving_existing(source: Path, preferred: Path) -> Path:
    """Publish `source` at `preferred` without ever mutating a file already staged there.

    The invariant: once this function has returned a path, that path's contents never change.
    A staged path may already be held by the browser — a file chooser pins the file by identity
    at selection time and re-validates it at submit, so replacing it underneath makes the submit
    fail with ERR_UPLOAD_FILE_CHANGED (SKY-16614).

    `os.link` publishes atomically and fails instead of replacing, so a name is only ever claimed
    once. A byte-identical file already staged is reused rather than duplicated, which keeps the
    common case — the same source staged repeatedly in one run — on one file under its real name.
    """
    for attempt in range(_MAX_STAGING_SIBLINGS):
        candidate = preferred if attempt == 0 else preferred.with_name(_sibling_filename(preferred.name, attempt))
        try:
            os.link(source, candidate)
            return candidate
        except FileExistsError:
            try:
                if candidate.is_file() and _same_contents(source, candidate):
                    return candidate
            except OSError:
                continue
    # Every pretty name beside it is taken by different content. A private directory always has
    # room and keeps the real filename, which the target site reads; failing the download here
    # would be a worse answer than a longer path.
    private = Path(tempfile.mkdtemp(dir=preferred.parent))
    os.link(source, private / preferred.name)
    return private / preferred.name


def _publish_bytes_preserving_existing(data: bytes, file_name: str, staging_dir: str | None = None) -> str:
    """Stage `data` under its real name in the temp dir without truncating a file already there.

    The managed-storage branch otherwise opens a deterministic path with mode "wb", which rewrites
    an already-staged file in place — same inode, new size and mtime, which is exactly the tuple a
    file chooser re-validates at submit (SKY-16614).
    """
    temp_dir = staging_dir or settings.TEMP_PATH
    create_folder_if_not_exist(temp_dir)
    safe_file_name = sanitize_filename(file_name)
    preferred = os.path.join(temp_dir, safe_file_name)
    if not os.path.abspath(preferred).startswith(os.path.abspath(temp_dir) + os.sep):
        raise ValueError(f"Unsafe filename in temporary file creation: {safe_file_name!r}")
    staging = tempfile.NamedTemporaryFile(mode="wb", dir=temp_dir, delete=False)
    staged = Path(staging.name)
    try:
        with staging as handle:
            handle.write(data)
        return str(_publish_preserving_existing(staged, Path(preferred)))
    finally:
        staged.unlink(missing_ok=True)


def _raise_download_response_for_status(response: aiohttp.ClientResponse) -> None:
    if response.status < HTTPStatus.BAD_REQUEST:
        return

    raise aiohttp.ClientResponseError(
        request_info=response.request_info,
        history=response.history,
        status=response.status,
        message=response.reason,
        headers=response.headers,
    )


def _raise_relay_download_response_for_status(status: int, headers: dict[str, str]) -> None:
    if status < HTTPStatus.BAD_REQUEST:
        return

    redacted_url = URL("https://redacted.invalid/")
    response_headers = CIMultiDictProxy(CIMultiDict(headers))
    raise aiohttp.ClientResponseError(
        request_info=aiohttp.RequestInfo(redacted_url, "GET", response_headers),
        history=(),
        status=status,
        headers=response_headers,
    )


@dataclass(frozen=True, slots=True)
class GuardedFileRedirect:
    """Internal hop result surfaced only through the authorization dispatcher."""

    location: str
    set_cookies: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class GuardedFileResponse:
    """Bounded response returned by :func:`fetch_file_bytes` to a trusted adapter."""

    body: bytes
    content_type: str
    filename: str
    status: int | None = None


GuardedFileFetchHopResult: TypeAlias = GuardedFileRedirect | GuardedFileResponse


def _origin_authorizable_url(url: str) -> str:
    """Return *url* with query/fragment backslashes percent-encoded so the origin guard does not
    refuse a benign Windows-style path carried there. Scheme, authority, and path keep their
    backslashes so this stays fail-closed on an authority-parse divergence; at the download seam that
    is defense-in-depth, because validate_and_pin (AnyHttpUrl/WHATWG) already normalizes authority and
    path backslashes before the origin check. Only for the origin check — never the fetched URL."""
    cut = len(url)
    for separator in ("?", "#"):
        index = url.find(separator)
        if index != -1 and index < cut:
            cut = index
    if cut == len(url):
        return url
    return url[:cut] + url[cut:].replace("\\", "%5C")


async def fetch_file_bytes(
    url: str,
    *,
    max_size_mb: int = 100,
    headers: dict[str, str] | None = None,
    filename: str | None = None,
    allowed_redirect_origin: str | None = None,
    authorize_request_hop: RedirectHopAuthorizer[GuardedFileFetchHopResult],
    download_scope: str | None = None,
    approved_initial_url: str | None = None,
    normalize_query_backslashes: bool = False,
    check_active: Callable[[], None] | None = None,
) -> GuardedFileResponse:
    """Fetch a bounded HTTP file through the validated, pinned, per-hop authorization seam.

    This helper accepts HTTP(S) only. It validates and pins each target before invoking
    ``authorize_request_hop``; validation failures therefore consume no approval and perform no
    network request. The body is intentionally bounded because it is returned in memory.
    """
    if not url or not url.strip():
        raise ValueError("Download URL is empty — no file download was triggered by the browser")
    if max_size_mb <= 0:
        raise ValueError("max_size_mb must be greater than zero")

    check_active = check_active or (lambda: None)
    check_active()
    validate_fetch_host_header(headers)
    resolver = SSRFGuardedResolver()
    current_url = await validate_and_pin_fetch_url(url, resolver)
    check_active()
    origin_source = _origin_authorizable_url(current_url) if normalize_query_backslashes else current_url
    if canonicalize_origin(origin_source) is None:
        raise HttpException(400, "[redacted]", "URL has no browser-canonicalizable HTTP origin")
    if allowed_redirect_origin is not None and _url_origin(current_url) != _url_origin(allowed_redirect_origin):
        raise HttpException(400, "[redacted]", "Cross-origin redirect blocked by policy")

    # The run-scoped authorizer canonicalizes target_url/initial_url via canonicalize_effect_target,
    # which refuses a backslash exactly like the precheck above. Present it the same query-normalized
    # form; current_url below stays raw so the encoded wire request and SSRF pinning are unchanged.
    authz_initial_url = (
        _origin_authorizable_url(approved_initial_url)
        if normalize_query_backslashes and approved_initial_url is not None
        else approved_initial_url
    )

    request_headers = dict(headers or {})
    request_cookies: dict[str, str] | None = None
    source_url: str | None = None
    max_size_bytes = max_size_mb * 1024 * 1024
    relay_limit_bytes = min(max_size_bytes, _DEFAULT_RELAY_DOWNLOAD_LIMIT_BYTES)
    async with aiohttp.ClientSession(connector=ssrf_guarded_tcp_connector(resolver)) as session:
        for _ in range(MAX_SAFE_REDIRECTS + 1):
            check_active()
            encoded_url = encode_url(current_url)
            authz_target_url = _origin_authorizable_url(current_url) if normalize_query_backslashes else current_url

            async def dispatch(_resolved_values: tuple[str, ...]) -> GuardedFileFetchHopResult:
                check_active()
                try:
                    async with app.AGENT_FUNCTION.relay_http_download_hop(
                        target_url=encoded_url,
                        headers=request_headers,
                        cookies=request_cookies,
                        timeout_seconds=_GUARDED_FILE_REQUEST_TIMEOUT_SECONDS,
                        response_limit_bytes=relay_limit_bytes,
                        resolved_ips=lambda: resolver.pinned_ips_for_url(current_url),
                    ) as relay_response:
                        if relay_response is not None:
                            check_active()
                            location = relay_response.header("location")
                            if relay_response.status_code in SAFE_REDIRECT_STATUS_CODES and location:
                                return GuardedFileRedirect(location=location, set_cookies=relay_response.set_cookies)
                            _raise_relay_download_response_for_status(
                                relay_response.status_code, relay_response.headers
                            )
                            response_headers = CIMultiDictProxy(CIMultiDict(relay_response.headers))
                            body = bytearray()
                            async for chunk in relay_response.body:
                                check_active()
                                body.extend(chunk)
                                if len(body) > relay_limit_bytes:
                                    raise DownloadFileMaxSizeExceeded(relay_limit_bytes // (1024 * 1024))
                            return GuardedFileResponse(
                                body=bytes(body),
                                content_type=response_headers.get("Content-Type", ""),
                                filename=_determine_download_filename(filename, response_headers, current_url),
                                status=relay_response.status_code,
                            )
                except GuardedHTTPResponseLimitExceeded as exc:
                    raise DownloadFileMaxSizeExceeded(relay_limit_bytes // (1024 * 1024)) from exc
                async with session.get(
                    URL(encoded_url, encoded=True),
                    headers=request_headers,
                    cookies=request_cookies,
                    allow_redirects=False,
                ) as response:
                    check_active()
                    location = response.headers.get("Location")
                    if response.status in SAFE_REDIRECT_STATUS_CODES and location:
                        return GuardedFileRedirect(location=location)

                    _raise_download_response_for_status(response)
                    if response.content_length and response.content_length > max_size_bytes:
                        raise DownloadFileMaxSizeExceeded(max_size_mb)

                    body = bytearray()
                    chunks = response.content.iter_chunked(1024).__aiter__()
                    while True:
                        check_active()
                        try:
                            chunk = await anext(chunks)
                        except StopAsyncIteration:
                            break
                        check_active()
                        body.extend(chunk)
                        if len(body) > max_size_bytes:
                            raise DownloadFileMaxSizeExceeded(max_size_mb)

                    return GuardedFileResponse(
                        body=bytes(body),
                        content_type=response.headers.get("Content-Type", ""),
                        filename=_determine_download_filename(filename, response.headers, current_url),
                        status=response.status,
                    )

            result = await authorize_request_hop_once(
                authorize_request_hop,
                RedirectHopAuthorization(
                    source_url=source_url,
                    target_url=authz_target_url,
                    method="GET",
                    download_scope=download_scope,
                    initial_url=authz_initial_url,
                ),
                dispatch,
            )
            check_active()
            if isinstance(result, GuardedFileResponse):
                return result

            next_url = await validate_and_pin_redirect_url(current_url, result.location, resolver)
            check_active()
            next_origin_source = _origin_authorizable_url(next_url) if normalize_query_backslashes else next_url
            if canonicalize_origin(next_origin_source) is None:
                raise HttpException(400, "[redacted]", "Redirect has no browser-canonicalizable HTTP origin")
            if allowed_redirect_origin is not None and _url_origin(next_url) != _url_origin(allowed_redirect_origin):
                raise HttpException(400, "[redacted]", "Cross-origin redirect blocked by policy")
            request_headers, request_cookies = prepare_redirect_credentials(
                request_headers,
                request_cookies,
                current_url,
                next_url,
                cookie_jar=session.cookie_jar,
                set_cookies=result.set_cookies,
            )
            source_url, current_url = current_url, next_url

    raise HttpException(400, "[redacted]", "Too many redirects while downloading file")


def _resolve_legacy_download_path(candidate_path: str, *, organization_id: str | None = None) -> str:
    """Resolve a legacy file:// path inside repository downloads or registered download snapshots.

    Containment is checked on the realpath with commonpath, so dot segments, percent-decoded dot
    segments, symlinks, and sibling directories such as ``downloads-evil`` cannot escape. The
    startswith tests are implied by commonpath; they are the form CodeQL's py/path-injection accepts.
    """
    allowed_dir = os.path.realpath(os.path.join(REPO_ROOT_DIR, "downloads"))
    resolved_path = os.path.realpath(candidate_path)
    try:
        if os.path.commonpath((allowed_dir, resolved_path)) == allowed_dir and resolved_path.startswith(allowed_dir):
            return resolved_path
    except ValueError:
        pass
    if (
        organization_id
        and organization_id not in (".", "..")
        and not os.path.isabs(organization_id)
        and "/" not in organization_id
        and "\\" not in organization_id
    ):
        for root in _LOCAL_DOWNLOAD_ROOTS:
            root = os.path.realpath(root)
            try:
                organization_root = os.path.realpath(os.path.join(root, settings.ENV, organization_id))
                if (
                    os.path.commonpath((root, organization_root)) == root
                    and os.path.commonpath((root, resolved_path)) == root
                    and os.path.commonpath((organization_root, resolved_path)) == organization_root
                    and resolved_path.startswith(organization_root)
                ):
                    return resolved_path
            except ValueError:
                continue
    LOG.warning(
        "Legacy local file path traversal blocked",
        candidate_path=candidate_path,
        resolved_path=resolved_path,
        allowed_dir=allowed_dir,
    )
    raise PermissionError("Local file path is outside the downloads directory")


def validate_download_url(url: str, organization_id: str | None = None) -> bool:
    """Validate if a URL is supported for downloading.

    Security validation for URL downloads to prevent:
    - File system access outside allowed directories
    - Access to local file system in non-local environments
    - Unsupported or dangerous URL schemes

    Args:
        url: The URL to validate

    Returns:
        True if valid, False otherwise.
    """
    try:
        # A file id resolves to an org-scoped storage URI at download time, and that URI is
        # re-checked against the org prefix before any bytes are read.
        if is_uploaded_file_id(url):
            return organization_id is not None

        parsed_url = urlparse(url)
        scheme = parsed_url.scheme.lower()

        # Allow http/https URLs (includes Google Drive which uses https)
        if scheme in ("http", "https"):
            return True

        if scheme in ("s3", "gs", "azure"):
            try:
                if organization_id is None:
                    return False
                app.STORAGE.assert_managed_file_access(url, organization_id)
                return True
            except (PermissionError, RuntimeError):
                return False

        if scheme == "file":
            # An uploaded file is named by its id, handled above. A raw path is a legacy local-only
            # value: sharing the organization's storage prefix does not authorize reading it, since
            # those prefixes also hold artifacts and browser-session files.
            if settings.ENV != "local":
                return False

            # Validate the file path is within allowed directories
            try:
                _resolve_legacy_download_path(parse_uri_to_path(url), organization_id=organization_id)
                return True
            except (ValueError, PermissionError):
                return False

        # Reject unsupported schemes
        return False

    except Exception:
        return False


def _storage_manages_file(url: str, organization_id: str | None) -> bool:
    """Whether the configured storage backend owns this file:// URI for this organization.

    Ownership skips the legacy downloads-directory guard, so only an explicit True counts: a
    backend, stub, or mock that merely fails to raise must never authorize an arbitrary path.
    """
    if organization_id is None:
        return False
    try:
        return app.STORAGE.manages_local_file_uri(url, organization_id) is True
    except Exception:
        return False


async def download_file(
    url: str,
    max_size_mb: int | None = None,
    headers: dict[str, str] | None = None,
    output_dir: str | None = None,
    filename: str | None = None,
    organization_id: str | None = None,
    allowed_redirect_origin: str | None = None,
    authorize_request_hop: RedirectHopAuthorizer[str | GuardedFileRedirect] | None = None,
    authorize_redirect: Callable[[str], bool] | None = None,
    preserve_existing_files: bool = False,
    staging_dir: str | None = None,
    *,
    limit_managed_file_size: bool = False,
    require_managed_file_size: bool = False,
) -> str:
    authorize_redirect = with_call_redirect_policy(authorize_redirect)
    if not url or not url.strip():
        raise ValueError("Download URL is empty — no file download was triggered by the browser")

    # Resolved before the try below so a missing or cross-org file id fails loudly instead of
    # falling through to the HTTP fetch path with an id as the URL.
    url = await uploaded_file_id_for_local_uri(url, organization_id) or url
    names_uploaded_file = is_uploaded_file_id(url)
    if names_uploaded_file:
        url = await resolve_uploaded_file_id(url, organization_id)

    requested_url = url
    try:
        # Check if URL is a Google Drive link
        if _is_google_drive_download_url(url if "://" in url else f"https://{url}"):
            file_id = extract_google_drive_file_id(url)
            if file_id:
                # Convert to direct download URL
                url = f"https://drive.google.com/uc?export=download&id={file_id}"
                LOG.info("Converting Google Drive link to direct download", url=url)
        is_google_drive_download = _is_google_drive_download_url(url)

        # Check if URL is a storage URI handled by the configured storage backend. A file:// URI
        # reaches storage only when it came from an uploaded file's id: the org's storage prefixes
        # also hold artifacts and browser-session files, so sharing a prefix authorizes nothing.
        parsed = urlparse(url)
        if parsed.scheme in ("s3", "gs", "azure") or (
            parsed.scheme == "file" and names_uploaded_file and _storage_manages_file(url, organization_id)
        ):
            if organization_id is None:
                raise PermissionError(f"No permission to access storage URI: {url}")

            app.STORAGE.assert_managed_file_access(url, organization_id)
            await check_managed_file_reference(url, organization_id)
            managed_limit_mb = max_size_mb if limit_managed_file_size else None
            if managed_limit_mb:
                # Checked from storage metadata so an oversized object is refused before its bytes are loaded.
                managed_size = await app.STORAGE.managed_file_size(url, organization_id)
                if managed_size is None and require_managed_file_size:
                    raise DownloadFileMaxSizeExceeded(managed_limit_mb)
                if managed_size is not None and managed_size > managed_limit_mb * 1024 * 1024:
                    raise DownloadFileMaxSizeExceeded(managed_limit_mb)

            LOG.info(
                "Downloading managed storage file",
                url=url,
                organization_id=organization_id,
                storage_type=getattr(app.STORAGE, "storage_type", None),
            )
            data = await app.STORAGE.download_managed_file(url, organization_id)
            if data is None:
                raise Exception(f"Failed to download managed storage file: {url}")
            if managed_limit_mb and len(data) > managed_limit_mb * 1024 * 1024:
                raise DownloadFileMaxSizeExceeded(managed_limit_mb)
            # A local upload's URI percent-encodes its name, which can triple a non-ASCII name's
            # length past the filesystem limit; the decoded name is the one storage already wrote.
            filename = unquote(parsed.path.rsplit("/", 1)[-1]) if parsed.scheme == "file" else url.split("/")[-1]
            if preserve_existing_files:
                published = await asyncio.to_thread(_publish_bytes_preserving_existing, data, filename, staging_dir)
                LOG.info(f"Downloaded file to {published}")
                return published
            temp_file = create_named_temporary_file(
                delete=False, file_name=filename, temp_dir=make_run_temp_directory(prefix=DOWNLOAD_TEMP_DIR_PREFIX)
            )
            LOG.info(f"Downloaded file to {temp_file.name}")
            temp_file.write(data)
            return temp_file.name

        # Check if URL is a file:// URI
        # we only support to download local files when the environment is local
        # and the file is in the skyvern downloads directory
        if url.startswith("file://") and settings.ENV == "local":
            local_path = _resolve_legacy_download_path(parse_uri_to_path(url), organization_id=organization_id)
            LOG.info("Downloading file from local file system", url=url)
            return local_path

        validate_fetch_host_header(headers)
        resolver = SSRFGuardedResolver()
        current_url = await validate_and_pin_fetch_url(url, resolver)
        if canonicalize_origin(current_url) is None:
            raise HttpException(400, "[redacted]", "URL has no browser-canonicalizable HTTP origin")
        if allowed_redirect_origin is not None and _url_origin(current_url) != _url_origin(allowed_redirect_origin):
            raise HttpException(400, "[redacted]", "Cross-origin redirect blocked by policy")
        # The Drive rewrite and scheme normalization above can move the first request off the URL
        # the caller judged, so the caller's policy sees the URL actually dispatched.
        if authorize_redirect is not None and not authorize_redirect(current_url):
            raise HttpException(400, "[redacted]", "Request blocked by policy")
        request_headers = dict(headers or {})
        request_cookies: dict[str, str] | None = None
        source_url: str | None = None
        async with aiohttp.ClientSession(connector=ssrf_guarded_tcp_connector(resolver)) as session:
            LOG.info("Starting guarded file download")

            async def consume_response_body(
                response_headers: CIMultiDictProxy[str] | dict[str, str],
                content_length: int | None,
                chunks: AsyncIterator[bytes],
                size_limit_mb: int | None,
            ) -> str | GuardedFileRedirect:
                if is_google_drive_download and _is_html_content_type(response_headers.get("Content-Type")):
                    # Drive quirk: an HTML response is an interstitial or access-denied page, never the file.
                    interstitial_body = await _read_bounded_chunks_text(chunks, _GOOGLE_DRIVE_INTERSTITIAL_MAX_BYTES)
                    continuation_url = _extract_google_drive_interstitial_url(interstitial_body)
                    if continuation_url is None:
                        raise GoogleDriveFileNotAccessible(url=requested_url)
                    LOG.info("Following Google Drive download interstitial", url=current_url)
                    return GuardedFileRedirect(location=continuation_url)
                if size_limit_mb and content_length and content_length > size_limit_mb * 1024 * 1024:
                    raise DownloadFileMaxSizeExceeded(size_limit_mb)

                if output_dir:
                    download_dir_path = Path(output_dir)
                    download_dir_path.mkdir(parents=True, exist_ok=True)
                else:
                    download_dir_path = Path(make_run_temp_directory(prefix=DOWNLOAD_TEMP_DIR_PREFIX))

                download_dir_resolved = download_dir_path.resolve()
                file_name = _determine_download_filename(filename, response_headers, url)
                allowed_dir = os.path.realpath(download_dir_resolved)
                resolved_final_path = os.path.realpath(os.path.join(allowed_dir, file_name))
                if (
                    resolved_final_path == allowed_dir
                    or not resolved_final_path.startswith(allowed_dir + os.sep)
                    or os.path.dirname(resolved_final_path) != allowed_dir
                ):
                    raise ValueError(f"Unsafe filename derived from download: {file_name!r}")
                final_path = Path(resolved_final_path)

                temp_file = tempfile.NamedTemporaryFile(mode="wb", dir=download_dir_resolved, delete=False)
                file_path = Path(temp_file.name).resolve()
                if file_path != download_dir_resolved and not file_path.is_relative_to(download_dir_resolved):
                    temp_file.close()
                    raise ValueError("Unsafe temporary file path created for download")

                LOG.info("Downloading file to temporary path", file_path=str(file_path))
                try:
                    with temp_file as f:
                        total_bytes_downloaded = 0
                        async for chunk in chunks:
                            f.write(chunk)
                            total_bytes_downloaded += len(chunk)
                            if size_limit_mb and total_bytes_downloaded > size_limit_mb * 1024 * 1024:
                                raise DownloadFileMaxSizeExceeded(size_limit_mb)

                    if preserve_existing_files:
                        # Off the loop: a name collision compares whole files, and this
                        # loop also drives every live browser session in the worker.
                        final_path = await asyncio.to_thread(_publish_preserving_existing, file_path, final_path)
                        # Linking leaves the temp name behind, unlike replace. Cleanup, not
                        # publication: the file is staged, so failing to remove the spent
                        # name must not fail the download.
                        try:
                            file_path.unlink(missing_ok=True)
                        except OSError:
                            LOG.warning("Failed to remove the temp download file", file_path=str(file_path))
                    else:
                        file_path.replace(final_path)
                except BaseException:
                    file_path.unlink(missing_ok=True)
                    raise

                LOG.info(f"File downloaded successfully to {final_path}")
                return str(final_path)

            for _ in range(MAX_SAFE_REDIRECTS + 1):
                encoded_url = encode_url(current_url)

                async def dispatch(_resolved_values: tuple[str, ...]) -> str | GuardedFileRedirect:
                    relay_limit_bytes = min(
                        max_size_mb * 1024 * 1024 if max_size_mb else _DEFAULT_RELAY_DOWNLOAD_LIMIT_BYTES,
                        _DEFAULT_RELAY_DOWNLOAD_LIMIT_BYTES,
                    )
                    relay_limit_mb = relay_limit_bytes // (1024 * 1024)
                    try:
                        async with app.AGENT_FUNCTION.relay_http_download_hop(
                            organization_id=organization_id,
                            target_url=encoded_url,
                            headers=request_headers,
                            cookies=request_cookies,
                            timeout_seconds=_GUARDED_FILE_REQUEST_TIMEOUT_SECONDS,
                            response_limit_bytes=relay_limit_bytes,
                            resolved_ips=lambda: resolver.pinned_ips_for_url(current_url),
                        ) as relay_response:
                            if relay_response is not None:
                                location = relay_response.header("location")
                                if relay_response.status_code in SAFE_REDIRECT_STATUS_CODES and location:
                                    return GuardedFileRedirect(
                                        location=location, set_cookies=relay_response.set_cookies
                                    )
                                _raise_relay_download_response_for_status(
                                    relay_response.status_code, relay_response.headers
                                )
                                response_headers = CIMultiDictProxy(CIMultiDict(relay_response.headers))
                                result = await consume_response_body(
                                    response_headers, None, relay_response.body, relay_limit_mb
                                )
                                if isinstance(result, GuardedFileRedirect):
                                    return GuardedFileRedirect(result.location, relay_response.set_cookies)
                                return result
                    except GuardedHTTPResponseLimitExceeded as exc:
                        raise DownloadFileMaxSizeExceeded(relay_limit_mb) from exc

                    async with session.get(
                        URL(encoded_url, encoded=True),
                        headers=request_headers,
                        cookies=request_cookies,
                        allow_redirects=False,
                    ) as response:
                        location = response.headers.get("Location")
                        if response.status in SAFE_REDIRECT_STATUS_CODES and location:
                            return GuardedFileRedirect(location=location)

                        _raise_download_response_for_status(response)
                        return await consume_response_body(
                            response.headers,
                            response.content_length,
                            response.content.iter_chunked(1024).__aiter__(),
                            max_size_mb,
                        )

                authorization = RedirectHopAuthorization(
                    source_url=source_url,
                    target_url=current_url,
                    method="GET",
                )
                result = (
                    await authorize_request_hop_once(authorize_request_hop, authorization, dispatch)
                    if authorize_request_hop is not None
                    else await dispatch(())
                )
                if isinstance(result, str):
                    return result

                next_url = await validate_and_pin_redirect_url(current_url, result.location, resolver)
                if canonicalize_origin(next_url) is None:
                    raise HttpException(400, "[redacted]", "Redirect has no browser-canonicalizable HTTP origin")
                if allowed_redirect_origin is not None and _url_origin(next_url) != _url_origin(
                    allowed_redirect_origin
                ):
                    raise HttpException(400, "[redacted]", "Cross-origin redirect blocked by policy")
                if authorize_redirect is not None and not authorize_redirect(next_url):
                    raise HttpException(400, "[redacted]", "Redirect blocked by policy")
                request_headers, request_cookies = prepare_redirect_credentials(
                    request_headers,
                    request_cookies,
                    current_url,
                    next_url,
                    cookie_jar=session.cookie_jar,
                    set_cookies=result.set_cookies,
                )
                source_url, current_url = current_url, next_url
            raise SkyvernHTTPException(
                message=f"Too many redirects while downloading file: {current_url}",
                status_code=HTTPStatus.BAD_REQUEST,
            )
    except aiohttp.ClientResponseError as e:
        # Re-raised and handled at the action/block boundary; server rejections are external.
        LOG.warning("Failed to download file", status_code=e.status)
        raise
    except DownloadFileMaxSizeExceeded as e:
        LOG.warning(f"Failed to download file, max size exceeded: {e.max_size}", exc_info=True)
        raise
    except GoogleDriveFileNotAccessible:
        # User-actionable sharing problem on the customer's file, not a platform fault.
        LOG.warning("Google Drive download returned an HTML page instead of file content", url=requested_url)
        raise
    except PermissionError as e:
        LOG.warning(
            "Rejected storage URI download",
            url=url,
            organization_id=organization_id,
            reason=str(e),
        )
        raise
    except aiohttp.InvalidURL:
        # Malformed customer-provided URL - a client-data error, not a platform fault.
        LOG.warning("Failed to download file, invalid URL", exc_info=True)
        raise
    except BlockedHost:
        # SSRF guard rejected the customer-provided host; policy outcome, kept at warning.
        LOG.warning("Failed to download file, blocked host", exc_info=True)
        raise
    except Exception:
        # Dominated by the requested host erroring, which the run record already carries; a genuine
        # defect in this path therefore surfaces at warning, not error.
        LOG.warning("Failed to download file", exc_info=True)
        raise


async def resolve_local_or_download_file(
    file_url: str,
    run_id: str | None,
    organization_id: str | None = None,
    max_size_mb: int | None = None,
) -> str:
    """Resolve a file input to a local path.

    Run-local paths are validated against the run's download directory; anything else is downloaded.
    Callers load the file into memory, so without ``max_size_mb`` it may have at most MAX_IN_MEMORY_FILE_MB.
    """
    limit_mb = MAX_IN_MEMORY_FILE_MB if max_size_mb is None else max_size_mb
    parsed_url = urlparse(file_url)
    local_path: str | None = file_url if file_url.startswith("/") else None
    if parsed_url.scheme == "file":
        candidate_path = parse_uri_to_path(file_url)
        download_root = Path(settings.DOWNLOAD_PATH).absolute()
        candidate = Path(candidate_path)
        local_download_root = False
        if (
            organization_id
            and organization_id not in (".", "..")
            and not os.path.isabs(organization_id)
            and "/" not in organization_id
            and "\\" not in organization_id
        ):
            resolved_candidate = candidate.resolve()
            local_download_root = any(
                resolved_candidate.is_relative_to((Path(root) / settings.ENV / organization_id).resolve())
                for root in _LOCAL_DOWNLOAD_ROOTS
            )
        if not local_download_root and (
            candidate.is_relative_to(download_root) or candidate.resolve().is_relative_to(download_root.resolve())
        ):
            # Preserve org-scoped local uploads; other files under DOWNLOAD_PATH must be run-scoped.
            file_id = await uploaded_file_id_for_local_uri(file_url, organization_id)
            if file_id is not None:
                file_url = file_id
            else:
                local_path = candidate_path

    # Explicit local paths are run-scoped; arbitrary strings must not be treated as paths instead of URLs.
    if local_path is not None:
        resolved = validate_local_file_path(local_path, run_id)
        if not os.path.isfile(resolved):
            raise FileNotFoundError(f"Local file not found: {local_path}")
        if os.path.getsize(resolved) > limit_mb * 1024 * 1024:
            raise DownloadFileMaxSizeExceeded(limit_mb)
        return resolved
    parsed = parse_artifact_content_url(file_url, settings.SKYVERN_BASE_URL)
    if parsed is not None:
        file_url = await app.ARTIFACT_MANAGER.remint_content_url_if_unverified(parsed, organization_id) or file_url
    return await download_file(
        file_url,
        max_size_mb=limit_mb,
        organization_id=organization_id,
        limit_managed_file_size=max_size_mb is None,
    )


def zip_files(files_path: str, zip_file_path: str) -> str:
    with zipfile.ZipFile(zip_file_path, "w", zipfile.ZIP_DEFLATED) as zipf:
        for root, dirs, files in os.walk(files_path):
            for file in files:
                file_path = os.path.join(root, file)
                arcname = os.path.relpath(file_path, files_path)  # Relative path within the zip
                zipf.write(file_path, arcname)

    return zip_file_path


def unzip_files(zip_file_path: str, output_dir: str, skip_member: Callable[[str], bool] | None = None) -> None:
    with zipfile.ZipFile(zip_file_path, "r") as zip_ref:
        if skip_member is None:
            zip_ref.extractall(output_dir)
        else:
            zip_ref.extractall(
                output_dir, members=[info for info in zip_ref.infolist() if not skip_member(info.filename)]
            )


def unzip_bytes_to_temp_directory(
    zip_bytes: bytes, prefix: str, skip_member: Callable[[str], bool] | None = None
) -> str:
    """Extract a downloaded archive into a fresh temp directory and return its path.

    The archive must be CLOSED before ZipFile reopens it by path: a write smaller than the io buffer
    (~8KB) is otherwise still unflushed, so ZipFile sees an empty file and raises BadZipFile.
    """
    temp_dir = make_run_temp_directory(prefix=prefix)
    with create_named_temporary_file(delete=False) as temp_zip_file:
        temp_zip_file.write(zip_bytes)
        temp_zip_file_path = temp_zip_file.name
    try:
        unzip_files(temp_zip_file_path, temp_dir, skip_member)
    finally:
        # Cookie-bearing archives must not accumulate in TEMP_PATH on every retrieve.
        os.unlink(temp_zip_file_path)
    return temp_dir


_REMOTE_URL_PREFIXES = ("http://", "https://", "s3://", "gs://", "azure://", "www.")


def is_remote_url(path: str) -> bool:
    """Return True if the path is a remote URL (HTTP, S3, GCS, Azure) rather than a local filesystem path."""
    return path.startswith(_REMOTE_URL_PREFIXES)


def validate_local_file_path(candidate_path: str, run_id: str | None) -> str:
    """Validate that a local file path is within the workflow's download directory.

    Uses os.path.realpath() to resolve symlinks and '..' traversal before checking
    containment. Raises PermissionError if the path resolves outside the allowed directory.

    Returns the resolved canonical path on success.
    """
    if run_id is None:
        raise PermissionError("File access denied: no workflow run ID provided")

    if not candidate_path:
        LOG.warning("Empty path provided for file access validation", run_id=run_id)
        raise PermissionError(f"File access denied: path must not be empty for run {run_id}")

    allowed_dir = os.path.realpath(os.path.join(settings.DOWNLOAD_PATH, str(run_id)))
    resolved = os.path.realpath(candidate_path)

    # The resolved path must be the allowed dir itself or a child of it. The bare prefix test is implied by that; it is
    # the containment form CodeQL's py/path-injection query accepts.
    if not resolved.startswith(allowed_dir) or (
        resolved != allowed_dir and not resolved.startswith(allowed_dir + os.sep)
    ):
        LOG.warning(
            "Path traversal attempt blocked",
            candidate_path=candidate_path,
            resolved_path=resolved,
            allowed_dir=allowed_dir,
            run_id=run_id,
        )
        raise PermissionError(f"File access denied: path is outside the allowed download directory for run {run_id}")

    return resolved


def get_path_for_workflow_download_directory(run_id: str | None) -> Path:
    return Path(get_download_dir(run_id=run_id))


def download_dir_path_for_run(run_id: str | None) -> Path:
    return Path(settings.DOWNLOAD_PATH) / str(run_id)


def get_download_dir(run_id: str | None) -> str:
    download_dir = str(download_dir_path_for_run(run_id))
    os.makedirs(download_dir, exist_ok=True)
    return download_dir


MAX_OBSERVED_DOWNLOAD_ENTRY_FINGERPRINTS = 10
DOWNLOAD_VISIBILITY_DUMP_ENV = "SKYVERN_DOWNLOAD_VISIBILITY_DUMP"

DownloadVisibilityFields: TypeAlias = dict[str, int | bool | str | list[str] | None]


class DownloadDirObservation(NamedTuple):
    entry_count: int
    total_bytes: int
    in_flight_count: int
    newest_mtime_ns: int
    entry_fps: tuple[str, ...]
    entry_fps_truncated: bool
    dir_missing: bool
    read_failed: bool


def observe_download_dir(path: Path) -> DownloadDirObservation:
    """Privacy-safe snapshot of a download directory for diagnostics.

    Never raises and never carries an entry name or an OS error message: a failed read is reported
    as a flag so a logged zero is not mistaken for an empty directory.
    """
    entry_count = 0
    total_bytes = 0
    in_flight_count = 0
    newest_mtime_ns = 0
    entry_fps: list[str] = []
    read_failed = False
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                entry_count += 1
                if entry.name.endswith(BROWSER_DOWNLOADING_SUFFIX):
                    in_flight_count += 1
                if len(entry_fps) < MAX_OBSERVED_DOWNLOAD_ENTRY_FINGERPRINTS:
                    entry_fps.append(diagnostic_fingerprint(entry.name))
                try:
                    entry_stat = entry.stat()
                except OSError:
                    read_failed = True
                else:
                    total_bytes += entry_stat.st_size
                    newest_mtime_ns = max(newest_mtime_ns, entry_stat.st_mtime_ns)
    except FileNotFoundError:
        return DownloadDirObservation(0, 0, 0, 0, (), False, True, False)
    except (OSError, ValueError):
        # scandir raises ValueError, not OSError, on a path holding an embedded null byte.
        return DownloadDirObservation(0, 0, 0, 0, (), False, False, True)
    return DownloadDirObservation(
        entry_count=entry_count,
        total_bytes=total_bytes,
        in_flight_count=in_flight_count,
        newest_mtime_ns=newest_mtime_ns,
        entry_fps=tuple(entry_fps),
        entry_fps_truncated=entry_count > len(entry_fps),
        dir_missing=False,
        read_failed=read_failed,
    )


def _observation_fields(prefix: str, observation: DownloadDirObservation | None) -> DownloadVisibilityFields:
    names = DownloadDirObservation._fields
    if observation is None:
        return {f"{prefix}_{name}": None for name in names}
    fields: DownloadVisibilityFields = {}
    for name in names:
        value = getattr(observation, name)
        fields[f"{prefix}_{name}"] = list(value) if isinstance(value, tuple) else value
    return fields


def _observation_advanced(before: DownloadDirObservation, after: DownloadDirObservation) -> bool | None:
    """None when either side could not be read: its counters are partial, so a comparison would invent movement."""
    if before.read_failed or after.read_failed:
        return None
    return (
        after.entry_count > before.entry_count
        or after.total_bytes > before.total_bytes
        or after.newest_mtime_ns > before.newest_mtime_ns
    )


def classify_download_visibility(
    *,
    pre: DownloadDirObservation,
    settled: DownloadDirObservation | None,
    post: DownloadDirObservation,
    alt_pre: DownloadDirObservation | None,
    alt_post: DownloadDirObservation | None,
    listed_run_id: str,
    workflow_run_id: str,
    download_binding_kind: str | None,
) -> DownloadVisibilityFields:
    """Emitted fields for one registration boundary: when bytes landed, and whether they landed elsewhere.

    Movement is read from newest_mtime_ns as well as counts and bytes so a same-name same-size
    overwrite still registers, and the alternate directory is read as a pre-to-post delta so files
    a sibling block left behind cannot look like a location mismatch.
    """
    alt_entry_delta: int | None = None
    alt_bytes_delta: int | None = None
    alt_moved: bool | None = None
    if alt_pre is not None and alt_post is not None and not (alt_pre.read_failed or alt_post.read_failed):
        alt_entry_delta = alt_post.entry_count - alt_pre.entry_count
        alt_bytes_delta = alt_post.total_bytes - alt_pre.total_bytes
        alt_moved = _observation_advanced(alt_pre, alt_post)
    fields: DownloadVisibilityFields = {
        "listed_run_id": listed_run_id,
        "download_run_id_differs": listed_run_id != workflow_run_id,
        "download_binding_kind": download_binding_kind,
        "landed_between_snapshots": _observation_advanced(pre, post),
        "landed_during_settle": _observation_advanced(pre, settled) if settled is not None else None,
        "landed_after_settle": _observation_advanced(settled, post) if settled is not None else None,
        "alt_entry_delta": alt_entry_delta,
        "alt_bytes_delta": alt_bytes_delta,
        "alt_moved": alt_moved,
    }
    for prefix, observation in (
        ("pre", pre),
        ("settled", settled),
        ("post", post),
        ("alt_pre", alt_pre),
        ("alt_post", alt_post),
    ):
        fields.update(_observation_fields(prefix, observation))
    return fields


def dump_download_visibility_inputs(name: str, payload: dict[str, Any]) -> None:
    """Append classifier inputs as JSONL under DOWNLOAD_VISIBILITY_DUMP_ENV, for offline replay.

    Inert unless that env var names a directory.
    """
    dump_dir = os.environ.get(DOWNLOAD_VISIBILITY_DUMP_ENV)
    if not dump_dir:
        return
    try:
        os.makedirs(dump_dir, exist_ok=True)
        with open(os.path.join(dump_dir, f"{name}.jsonl"), "a", encoding="utf-8") as handle:
            handle.write(json.dumps(payload) + "\n")
    except (OSError, TypeError, ValueError):
        LOG.warning("Failed to append download visibility dump", dump_name=name)


RUN_TEMP_NAMESPACE = "runs"
DOWNLOAD_TEMP_DIR_PREFIX = "skyvern_downloads_"
LARGE_OUTPUTS_TEMP_DIR_PREFIX = "large-outputs-"


def _is_single_path_component(value: str) -> bool:
    return bool(value) and value not in (".", "..") and Path(value).name == value


def resolve_run_dir(root: str, organization_id: str, run_id: str, *, within: str | None = None) -> str:
    """The run's own folder under ``root``, ``<root>/<org>/<run>``, without creating it.

    Every file a run produces lives in its organization and run folder of the root it belongs to, so
    activity teardown deletes the finishing run's folders and the stale sweep reaps aged ones by run
    identity alone. Both components must be single plain path elements because this path is fed to
    rmtree by identity, and the folder must resolve inside ``within`` (default ``root``); otherwise this
    raises ValueError.
    """
    if not _is_single_path_component(organization_id) or not _is_single_path_component(run_id):
        raise ValueError("organization_id and run_id must be single path components")
    run_dir = os.path.join(root, organization_id, run_id)
    # A symlinked ancestor would put run dirs outside the root, beyond the reapers' reach, and would let
    # teardown delete a foreign directory.
    if not Path(run_dir).resolve().is_relative_to(Path(within or root).resolve()):
        raise ValueError("run dir resolves outside its root")
    return run_dir


def get_run_dir(root: str, organization_id: str, run_id: str, *, within: str | None = None) -> str:
    """``resolve_run_dir``, created on first use."""
    run_dir = resolve_run_dir(root, organization_id, run_id, within=within)
    os.makedirs(run_dir, exist_ok=True)
    return run_dir


def get_run_temp_dir(organization_id: str, run_id: str) -> str:
    """The run's own scratch directory, ``TEMP_PATH/runs/<org>/<run>``; see ``get_run_dir``."""
    return get_run_dir(
        os.path.join(settings.TEMP_PATH, RUN_TEMP_NAMESPACE), organization_id, run_id, within=settings.TEMP_PATH
    )


def current_run_identity() -> tuple[str, str] | None:
    """The (organization_id, run_id) whose folders the current run's files go in, or None outside a run."""
    context = skyvern_context.current()
    run_id = resolve_run_download_id(context)
    if context is None or not context.organization_id or not run_id:
        return None
    if not _is_single_path_component(context.organization_id) or not _is_single_path_component(run_id):
        return None
    return context.organization_id, run_id


def get_current_run_dir(root: str | None) -> str | None:
    """``<root>/<org>/<run>`` for the run in context; None without a root, a run, or a usable folder."""
    identity = current_run_identity()
    if not root or identity is None:
        return None
    try:
        return get_run_dir(root, *identity)
    except (ValueError, OSError):
        LOG.warning("Could not create the run's folder; using the shared layout", root=root, exc_info=True)
        return None


def make_run_temp_directory(prefix: str) -> str:
    """A fresh temp directory in the current run's temp folder, or at the top of TEMP_PATH outside a run."""
    identity = current_run_identity()
    if identity is not None:
        try:
            return tempfile.mkdtemp(prefix=prefix, dir=get_run_temp_dir(*identity))
        except (ValueError, OSError):
            LOG.warning("Could not create the run's temp folder; using the top of TEMP_PATH", exc_info=True)
    return make_temp_directory(prefix=prefix)


def resolve_run_download_id(context: "SkyvernContext | None", fallback_run_id: str | None = None) -> str | None:
    # Canonical key for a run's download dir: the producer (rebind) and consumers (FileUploadBlock,
    # download listener) must resolve the same key, or downloaded files are silently lost.
    if context:
        if context.run_id:
            return context.run_id
        if context.workflow_run_id:
            return context.workflow_run_id
        if context.task_id:
            return context.task_id
    return fallback_run_id


# The CDP download interceptor names its in-flight temp file ``<final>.<uuid4().hex>.crdownload`` (32
# lowercase hex chars) before hard-linking to ``<final>``; Chrome-native downloads use ``<final>.crdownload``.
# Stripped after the ``.crdownload`` suffix, this collapses both temp shapes to the same ``<final>`` identity.
_INTERCEPTOR_TEMP_IDENTITY_RE = re.compile(r"\.[0-9a-f]{32}$")


def normalize_download_identity(file: str) -> str:
    """Collapse an in-flight download temp name to its settled ``<final>`` identity: Chrome-native
    ``<final>.crdownload`` and the interceptor's ``<final>.<32-lowercase-hex>.crdownload`` both map to
    ``<final>``; an already-final name is returned unchanged. Lets a file counted mid-flight and again once
    settled read as one identity rather than a new arrival."""
    if not file.endswith(BROWSER_DOWNLOADING_SUFFIX):
        return file
    return _INTERCEPTOR_TEMP_IDENTITY_RE.sub("", file.removesuffix(BROWSER_DOWNLOADING_SUFFIX))


def list_files_in_directory(
    directory: Path, recursive: bool = False, *, attempt_started_at: datetime | None = None
) -> list[str]:
    listed_files: list[str] = []
    for root, dirs, files in os.walk(directory):
        for file in files:
            path = os.path.join(root, file)
            if attempt_started_at is None or is_file_from_retry_attempt(path, attempt_started_at):
                listed_files.append(path)
        if not recursive:
            break

    return listed_files


PENDING_EXTENSION_RENAME_WAIT_SECONDS = 3.0
PENDING_EXTENSION_RENAME_POLL_SECONDS = 0.1
_BROWSER_DOWNLOAD_ID_RE = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def may_be_renamed(path: str) -> bool:
    """True while the download listener may still give this file its final name: it renames a finished ``<guid>`` file
    in place moments after the browser is done with it."""
    if not _BROWSER_DOWNLOAD_ID_RE.fullmatch(Path(path).name):
        return False
    try:
        file_stat = os.stat(path)
    except OSError:
        return True
    return time.time() - max(file_stat.st_mtime, file_stat.st_ctime) < PENDING_EXTENSION_RENAME_WAIT_SECONDS


async def wait_for_pending_renames(download_dir: Path, may_rename: Callable[[str], bool] = may_be_renamed) -> None:
    """Give each finished file at the top of ``download_dir``, also one that arrives during the wait, a short time to
    get its final name. A file that never gets another name keeps the one it has."""
    deadline = time.monotonic() + 2 * PENDING_EXTENSION_RENAME_WAIT_SECONDS
    while any(map(may_rename, list_files_in_directory(download_dir))) and time.monotonic() < deadline:
        await asyncio.sleep(PENDING_EXTENSION_RENAME_POLL_SECONDS)


async def downloads_to_save(
    download_dir: str, files: Mapping[str, str] | None, retry_attempt_started_at: datetime | None
) -> list[tuple[str, str]]:
    """Each file to save as (key under the run's download prefix, local path): without ``files``, the settled files at
    the top of the download directory, a name before its numbered copies; with it, each name in the folder its path has
    inside that directory, else at the top."""
    if files is not None:
        root = Path(download_dir).resolve()
        entries = []
        for name, path in files.items():
            source = Path(path).resolve()
            if name != os.path.basename(name) or name in {"", ".", ".."} or not source.is_file():
                LOG.warning("Run file not saved: bad name or missing file", run_file=name, path=path)
                continue
            folder = source.parent.relative_to(root) if source.is_relative_to(root) else Path()
            entries.append(((folder / name).as_posix(), str(source)))
        return entries
    await wait_for_pending_renames(Path(download_dir))
    paths = list_files_in_directory(Path(download_dir), attempt_started_at=retry_attempt_started_at)
    return [
        (os.path.basename(path), path)
        for path in sorted(paths, key=lambda path: (len(path), path))
        if not path.endswith(BROWSER_DOWNLOADING_SUFFIX) and os.path.isfile(path)
    ]


def list_downloading_files_in_directory(
    directory: Path, downloading_suffix: str = BROWSER_DOWNLOADING_SUFFIX, *, attempt_started_at: datetime | None = None
) -> list[str]:
    # check if there's any file is still downloading
    downloading_files: list[str] = []
    for file in list_files_in_directory(directory, attempt_started_at=attempt_started_at):
        path = Path(file)
        if path.suffix == downloading_suffix:
            downloading_files.append(file)
    return downloading_files


async def wait_for_download_finished(
    downloading_files: list[str],
    timeout: float = BROWSER_DOWNLOAD_TIMEOUT,
    *,
    session_downloads: "SessionDownloadWatch | None" = None,
) -> None:
    session_ids: set[str] = set()
    cur_downloading_files = downloading_files
    try:
        async with asyncio.timeout(timeout):
            while cur_downloading_files or session_downloads is not None:
                if session_downloads is not None:
                    session_ids = {download.download_id for download in await session_downloads.awaited()}
                    if not session_ids:
                        session_downloads = None
                        continue
                new_downloading_files: list[str] = []
                for path in cur_downloading_files:
                    # Check for cloud storage URIs (S3, GCS, or Azure)
                    parsed = urlparse(path)
                    if parsed.scheme in ("s3", "gs", "azure"):
                        if not await app.STORAGE.file_exists(path):
                            LOG.debug(
                                "downloading file is not found in cloud storage, means the file finished downloading",
                                path=path,
                            )
                            continue
                    else:
                        if not Path(path).exists():
                            LOG.debug(
                                "downloading file is not found in the local file system, means the file finished downloading",
                                path=path,
                            )
                            continue
                    new_downloading_files.append(path)
                cur_downloading_files = new_downloading_files
                await asyncio.sleep(1)
    except asyncio.TimeoutError:
        if session_downloads is not None:
            session_downloads.waited_out |= session_ids
        raise DownloadFileMaxWaitingTime(downloading_files=cur_downloading_files)


async def check_downloading_files_and_wait_for_download_to_complete(
    download_dir: Path,
    organization_id: str,
    browser_session_id: str | None = None,
    timeout: float = BROWSER_DOWNLOAD_TIMEOUT,
    *,
    attempt_started_at: datetime | None = None,
) -> None:
    # check if there's any file is still downloading
    downloading_files = list_downloading_files_in_directory(download_dir, attempt_started_at=attempt_started_at)
    if browser_session_id:
        files_in_browser_session = await app.STORAGE.list_downloading_files_in_browser_session(
            organization_id=organization_id, browser_session_id=browser_session_id
        )
        downloading_files = downloading_files + files_in_browser_session

    if len(downloading_files) == 0:
        return

    LOG.info(
        "File downloading hasn't completed, wait for a while",
        downloading_files=downloading_files,
    )
    try:
        await wait_for_download_finished(
            downloading_files=downloading_files,
            timeout=timeout,
        )
    except DownloadFileMaxWaitingTime as e:
        LOG.warning(
            "There're several long-time downloading files, these files might be broken",
            downloading_files=e.downloading_files,
        )


def get_number_of_files_in_directory(directory: Path, recursive: bool = False) -> int:
    return len(list_files_in_directory(directory, recursive))


def sanitize_filename(filename: str) -> str:
    return "".join(c for c in filename if c.isalnum() or c in ["-", "_", ".", "%", " "])


def guess_extension_from_file(file_path: str | Path | bytes) -> str:
    """Infer a file's extension (with leading dot) from its magic bytes, or "" if unreadable/unknown."""
    try:
        kind = filetype.guess(file_path if isinstance(file_path, bytes) else str(file_path))
    except OSError:
        return ""
    return f".{kind.extension}" if kind else ""


def rename_file(file_path: str, new_file_name: str) -> str:
    try:
        new_file_name = sanitize_filename(new_file_name)
        new_file_path = os.path.join(os.path.dirname(file_path), new_file_name)
        os.rename(file_path, new_file_path)
        return new_file_path
    except Exception:
        LOG.exception(f"Failed to rename file {file_path} to {new_file_name}")
        return file_path


def _file_version(stat: os.stat_result) -> _FileVersion:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def known_sha256_for_file(file_path: str) -> str | None:
    """The file's checksum if this process already read these bytes, without reading them again."""
    version = _file_version(os.stat(file_path))
    with _sha256_lock:
        return _sha256_by_file_version.get(version)


async def calculate_sha256_in_thread(file_path: str) -> str:
    """Off the event loop. Cancelling the caller also stops the read, which a thread would otherwise finish."""
    stop = threading.Event()
    try:
        return await asyncio.to_thread(calculate_sha256_for_file, file_path, stop)
    except asyncio.CancelledError:
        stop.set()
        raise


def calculate_sha256_for_file(file_path: str, stop: threading.Event | None = None) -> str:
    """The file's SHA-256. An unchanged file is read once per process."""
    if known := known_sha256_for_file(file_path):
        return known
    with StoppableFile(file_path, stop) as f:
        before = os.fstat(f.fileno())
        # A write within one timestamp tick of the previous one leaves the same times, so a file changed that
        # recently cannot be recognized later.
        settled = time.time_ns() - before.st_ctime_ns > _FILE_TIMESTAMP_TICK_NS
        checksum = hashlib.file_digest(f, "sha256").hexdigest()
        version = _file_version(before)
        unchanged = version == _file_version(os.fstat(f.fileno()))
    if settled and unchanged:
        with _sha256_lock:
            if len(_sha256_by_file_version) >= _MAX_KNOWN_CHECKSUMS:
                del _sha256_by_file_version[next(iter(_sha256_by_file_version))]
            _sha256_by_file_version[version] = checksum
    return checksum


def create_folder_if_not_exist(dir: str) -> None:
    path = Path(dir)
    path.mkdir(parents=True, exist_ok=True)


def get_skyvern_temp_dir() -> str:
    temp_dir = settings.TEMP_PATH
    create_folder_if_not_exist(temp_dir)
    return temp_dir


def make_temp_directory(
    suffix: str | None = None,
    prefix: str | None = None,
) -> str:
    temp_dir = settings.TEMP_PATH
    create_folder_if_not_exist(temp_dir)
    return tempfile.mkdtemp(suffix=suffix, prefix=prefix, dir=temp_dir)


def is_temp_working_dir(path: str) -> bool:
    """A working copy under the Skyvern temp root — a fresh temp dir or a storage extraction (S3/GCS/
    Azure) — is safe to delete. LocalStorage.retrieve_browser_profile returns the LIVE profile dir
    (outside TEMP_PATH); deleting that erases saved state. Fail closed on any doubt — leaking a temp
    dir beats destroying live state."""
    try:
        return Path(path).resolve().is_relative_to(Path(settings.TEMP_PATH).resolve())
    except Exception:
        return False


def discard_temp_working_dir(path: str | None) -> None:
    if path and is_temp_working_dir(path):
        shutil.rmtree(path, ignore_errors=True)


def create_named_temporary_file(
    delete: bool = True, file_name: str | None = None, temp_dir: str | None = None
) -> tempfile._TemporaryFileWrapper:
    temp_dir = temp_dir or settings.TEMP_PATH
    create_folder_if_not_exist(temp_dir)

    if file_name:
        # Sanitize the filename to remove any dangerous characters
        safe_file_name = sanitize_filename(file_name)
        # Create file with exact name (without random characters). The normalized path is the one
        # checked and opened, so the containment check covers the path actually written.
        file_path = os.path.abspath(os.path.join(temp_dir, safe_file_name))
        if not file_path.startswith(os.path.abspath(temp_dir) + os.sep):
            raise ValueError(f"Unsafe filename in temporary file creation: {safe_file_name!r}")
        # Open in binary mode and return a NamedTemporaryFile-like object
        file = open(file_path, "wb")
        return tempfile._TemporaryFileWrapper(file, file_path, delete=delete)

    return tempfile.NamedTemporaryFile(dir=temp_dir, delete=delete)


def clean_up_dir(dir: str) -> None:
    if not os.path.exists(dir):
        return

    if os.path.isfile(dir):
        os.unlink(dir)
        return

    for item in os.listdir(dir):
        item_path = os.path.join(dir, item)
        if os.path.isfile(item_path) or os.path.islink(item_path):
            os.unlink(item_path)
        elif os.path.isdir(item_path):
            shutil.rmtree(item_path)

    return


def clean_up_skyvern_temp_dir() -> None:
    return clean_up_dir(get_skyvern_temp_dir())


def parse_uri_to_path(uri: str) -> str:
    parsed_uri = urlparse(uri)
    if parsed_uri.scheme != "file":
        raise ValueError(f"Invalid URI scheme: {parsed_uri.scheme} expected: file")
    path = parsed_uri.netloc + parsed_uri.path
    return unquote(path)

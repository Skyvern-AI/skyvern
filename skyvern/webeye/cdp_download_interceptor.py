"""
CDP Fetch Download Interceptor

Intercepts download responses via the CDP Fetch domain and saves files locally.
Used for remote CDP browsers where Browser.setDownloadBehavior with a local
downloadPath does not work (e.g., Playwright bug #38805 — remote Windows Chrome
ignoring Linux paths).

Flow:
1. Enable Fetch interception for each page:
   - Response stage: detect and intercept downloads
   - Request stage: mediate every active request before dispatch and enable proxy auth challenges
2. On each paused request:
   - Request stage → authorize, then continue or fail closed before dispatch
   - Response non-download → Fetch.continueResponse (pass through)
   - Response download → extract body via stream → save to disk → Fetch.fulfillRequest
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import codecs
import csv
import errno
import hashlib
import inspect
import io
import itertools
import json
import os
import re
import stat
import threading
import time
import uuid
import weakref
import zipfile
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Collection, Coroutine, Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, TYPE_CHECKING, Any, Literal, NamedTuple
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlsplit, urlunsplit

import aiohttp
import structlog
from playwright.async_api import Browser, BrowserContext, CDPSession, Page

from skyvern.constants import (
    BROWSER_DOWNLOADING_SUFFIX,
    BROWSER_INTERCEPTOR_DISABLE_TIMEOUT,
    BROWSER_PAGE_CLOSE_TIMEOUT,
)
from skyvern.errors.errors import (
    BROWSER_DOWNLOAD_FAILED_CODE,
    BROWSER_DOWNLOAD_FAILED_REASON,
    BROWSER_DOWNLOAD_LIMIT_EXCEEDED_CODE,
    BROWSER_DOWNLOAD_PARTIAL_FAILURE_CODE,
)
from skyvern.exceptions import DownloadFileMaxSizeExceeded, redact_cdp_endpoint_urls
from skyvern.forge.sdk.api import files as file_api
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.hashing import diagnostic_fingerprint
from skyvern.forge.sdk.core.http_request_authorization import (
    RunScopedRedirectHopAuthorizer,
    deny_unenrolled_redirect_hop,
    is_unenrolled_redirect_hop_authorizer,
)
from skyvern.forge.sdk.services.file_download_utils import download_name_candidates
from skyvern.settings_manager import SettingsManager
from skyvern.webeye.action_deadline import cancellable_driver_call
from skyvern.webeye.browser_download_events import BROWSER_DOWNLOAD_WILL_BEGIN, set_browser_download_behavior
from skyvern.webeye.browser_response_capture import BrowserResponseAdmission, BrowserResponseCapture
from skyvern.webeye.utils.page import BlobTooLargeError, SkyvernFrame

if TYPE_CHECKING:
    from skyvern.forge.sdk.api.files import GuardedFileFetchHopResult
    from skyvern.forge.sdk.browser_network_egress_monitor import BrowserNetworkEgressMonitor
    from skyvern.forge.sdk.core.http_request_authorization import RedirectHopAuthorizer

LOG = structlog.get_logger()
RECOVERY_MARKER_HEADER = "x-skyvern-recovery-marker"

CDP_DOWNLOAD_HTTP_SINK_KIND = "browser.download.http"

_DETACHED_DISABLE_TASKS: set[asyncio.Task[None]] = set()
_SETTLING_STREAM_SENDS: set[asyncio.Future[Any]] = set()


def _own_detached_task(task: asyncio.Task[None], *, event: str, phase: str | None = None) -> None:
    """Keep a cancellation-resistant teardown task alive and retrieve its eventual error."""
    _DETACHED_DISABLE_TASKS.add(task)

    def retrieve(task: asyncio.Task[None]) -> None:
        try:
            if not task.cancelled():
                error = task.exception()
                if error is not None:
                    log_context: dict[str, Any] = {"error_type": type(error).__name__}
                    if phase is not None:
                        log_context["phase"] = phase
                    LOG.warning(event, **log_context)
        finally:
            _DETACHED_DISABLE_TASKS.discard(task)

    task.add_done_callback(retrieve)


_SIGNED_URL_QUERY_PARAMS = {
    "signature",
    "sig",
    "awsaccesskeyid",
    "x-amz-algorithm",
    "x-amz-credential",
    "x-amz-date",
    "x-amz-expires",
    "x-amz-signedheaders",
    "x-amz-signature",
    "x-amz-security-token",
    "x-goog-algorithm",
    "x-goog-credential",
    "x-goog-date",
    "x-goog-expires",
    "x-goog-signedheaders",
    "x-goog-signature",
    "expires",
}
_CLOUDFRONT_COMPANION_QUERY_PARAMS = {"policy", "key-pair-id"}
_AZURE_SAS_QUERY_PARAMS = {
    "sp",
    "st",
    "se",
    "spr",
    "sv",
    "sr",
    "si",
    "sip",
    "srt",
    "ss",
    "skoid",
    "sktid",
    "skt",
    "ske",
    "sks",
    "skv",
}


def _download_failure_key(filename: str, url: str = "", *, content_digest: str = "") -> str | None:
    if not filename:
        return None
    if url[:7].lower() == "http://" or url[:8].lower() == "https://":
        parsed = urlsplit(url)
        query = parse_qsl(parsed.query, keep_blank_values=True)
        query_names = {name.casefold() for name, _ in query}
        if query_names & _SIGNED_URL_QUERY_PARAMS:
            rotating_params = _SIGNED_URL_QUERY_PARAMS
            if "sig" in query_names:
                rotating_params = rotating_params | _AZURE_SAS_QUERY_PARAMS
            if {"signature", "key-pair-id"} <= query_names:
                rotating_params = rotating_params | _CLOUDFRONT_COMPANION_QUERY_PARAMS
            # Signed URLs rotate credentials and expiry without changing the file; retain content-bearing params.
            stable_query = sorted((name, value) for name, value in query if name.casefold() not in rotating_params)
            url = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(stable_query), ""))
    digest = hashlib.sha256()
    for component in (filename.casefold(), url, content_digest):
        for offset in range(0, len(component), 8192):
            digest.update(component[offset : offset + 8192].encode())
        digest.update(b"\0")
    return f"cdp:{digest.hexdigest()}"


def _own_detached_disable(task: asyncio.Task[None]) -> None:
    _own_detached_task(task, event="Previous CDP download interceptor disable failed after detach")


_DOWNLOAD_SETTINGS = SettingsManager.get_settings()
MAX_FILE_SIZE_BYTES = _DOWNLOAD_SETTINGS.BROWSER_DOWNLOAD_MAX_FILE_SIZE_BYTES
MAX_RUN_DOWNLOAD_BYTES = _DOWNLOAD_SETTINGS.BROWSER_DOWNLOAD_MAX_RUN_SIZE_BYTES
MAX_DOWNLOAD_FILES_PER_RUN = _DOWNLOAD_SETTINGS.BROWSER_DOWNLOAD_MAX_FILES_PER_RUN
# Browser.downloadWillBegin is fire-and-forget. Bound its admitted queue and serialize processing so
# a page cannot make the worker buffer many direct-download responses concurrently.
MAX_PENDING_BROWSER_DOWNLOAD_TASKS = 64
# ``Browser.downloadWillBegin`` carries the complete URL. A data URL can therefore retain hundreds
# of MiB before its task reaches the serialized worker. Bound the aggregate queued event text as
# well as task count; 4x the accepted payload cap admits one worst-case encoded payload while
# preventing a burst from retaining one such URL per task.
MAX_PENDING_BROWSER_DOWNLOAD_EVENT_BYTES = 4 * MAX_FILE_SIZE_BYTES + 64 * 1024
# Browser.downloadWillBegin can arrive just after the triggering Playwright action resolves. Hold a
# short post-action admission window before declaring quiescence; the outer CodeBlock timeout still
# bounds this and all subsequent handler work.
BROWSER_DOWNLOAD_EVENT_ADMISSION_GRACE_SECONDS = 0.25
_ARTIFACT_SCOPE_GENERATION_EVENT_KEY = "_skyvernArtifactScopeGeneration"
_REPLAY_CANDIDATE_EPOCH_EVENT_KEY = "_skyvernReplayCandidateEpoch"
_BROWSER_DOWNLOAD_GENERATION_EVENT_KEY = "_skyvernBrowserDownloadGeneration"
# Each CDP session detach gets its own bounded cleanup task. This is deliberately shorter than
# the interceptor's whole-disable budget so a stalled target cannot delay browser-monitor cleanup
# or make a replacement bind race an unfinished teardown.
CDP_SESSION_DETACH_TIMEOUT_SECONDS = BROWSER_PAGE_CLOSE_TIMEOUT

# At/above this size a captured download is streamed straight to a temp file and the browser is
# fulfilled with an empty body, instead of buffering the whole body in RAM and base64-replaying it —
# which can OOM the browser target (SKY-12642). Set just below the largest download that completed on
# the local browser stack (~67.6 MiB); larger PDFs crashed that local native-download stack,
# and a separate local harness reproduced the interceptor replay materializing ~4/3x the body as base64.
# Those are local-stack / replay-harness observations, not interceptor-path production measurements.
STREAM_TO_DISK_THRESHOLD_BYTES = 64 * 1024 * 1024  # 64 MiB
# Hard ceiling for a streamed captured download. Above this we abort: clean up the temp file, save no
# artifact, and fail the paused request so the browser neither hangs nor materializes the body.
MAX_STREAMED_FILE_SIZE_BYTES = 512 * 1024 * 1024  # 512 MiB
# IO.read chunk size for the streaming path — larger than a per-page render buffer to cut CDP round
# trips on large files (the cdp_proxy websocket is max_size=None, base64 inflation stays well bounded).
STREAM_IO_READ_CHUNK_SIZE = 256 * 1024  # 256 KiB
# Inactivity bound applied to every CDP send made while holding the single-active extraction lock —
# takeResponseBodyAsStream, each IO.read, fulfill (body replay or empty), failRequest, and IO.close. A
# healthy call completes well within this even over a slow remote-CDP transport; one that stalls past it is
# treated as dead so the extraction aborts instead of holding the lock forever (which would deadlock later
# captures and hang teardown's task drain).
STREAM_IO_READ_TIMEOUT_SECONDS = 120.0
# Bound same-origin browser fetches used to recover downloads independently of the generic
# browser action timeout; valid authenticated transfers may take longer than five seconds.
DOWNLOAD_RECOVERY_TIMEOUT_MS = 30_000


@dataclass
class _StreamOutcome:
    """Result of streaming a captured response body. `streamed` = already on disk (empty-body fulfill);
    `buffered` = held in memory below the threshold (legacy full replay)."""

    mode: Literal["buffered", "streamed"]
    data: bytes | None
    save_path: Path | None
    total_bytes: int
    duplicate: bool = False


@dataclass
class _ConfinedTemporaryFile:
    directory: Path
    directory_fd: int
    name: str
    handle: IO[bytes]


class _StreamStartError(Exception):
    """Fetch.takeResponseBodyAsStream failed before any body bytes were consumed (body not taken)."""


class _StreamAborted(Exception):
    """A streamed download exceeded its configured bound; its temp file was cleaned up."""

    def __init__(self, total_bytes: int, max_size_bytes: int) -> None:
        super().__init__(f"streamed download exceeded {max_size_bytes} bytes ({total_bytes} read)")
        self.total_bytes = total_bytes
        self.max_size_bytes = max_size_bytes


@dataclass
class _ReplayCandidate:
    attempt: _DownloadAttempt
    data: bytes
    filename: str
    content_type: str
    scope_generation: int
    observations: str
    admitted_epoch: int
    admission: BrowserResponseAdmission | None = None


class _DownloadScopeInvalidated(Exception):
    """An in-flight capture reached publication after its run binding was revoked or rotated."""


@dataclass(frozen=True)
class _DownloadAttempt:
    number: int
    intent: Literal["requested", "unsolicited"]
    request_tokens: tuple[int, ...]
    failure_key: str | None = None
    # The admitted Browser.downloadWillBegin event this attempt captures, when it came from one.
    browser_event_generation: int | None = None
    # The address whose response this attempt captures, when it came from one.
    response_url: str | None = None
    began: float = field(default_factory=time.monotonic)
    browser_download_id: str | None = None


# Resource types that should NEVER be treated as downloads.
# Sub-resources (Font, Stylesheet, etc.) are loaded by the page, not user-initiated.
# Real user downloads come through as "Document" (link click / navigation).
NON_DOWNLOAD_RESOURCE_TYPES = frozenset(
    {
        "Font",
        "Stylesheet",
        "Script",
        "Image",
        "Media",
        "Manifest",
        "SignedExchange",
        "Ping",
        "Preflight",
        "CSPViolationReport",
        "Prefetch",
    }
)

# XHR/Fetch are programmatic JS API calls that sometimes carry Content-Disposition:
# attachment (e.g. Google APIs on JSON responses). We don't fully block them —
# instead, we only allow them through if there's an explicit attachment header,
# and rely on NON_DOWNLOAD_CONTENT_TYPES to filter out API false-positives.
# Without an explicit attachment header, we skip XHR/Fetch to avoid MIME-only
# false positives.
XHR_FETCH_RESOURCE_TYPES = frozenset({"XHR", "Fetch"})

# Content types that are clearly API / data responses, never user-facing downloads,
# even if the server includes Content-Disposition: attachment.
NON_DOWNLOAD_CONTENT_TYPES = frozenset(
    {
        "application/json",
        "application/xml",
        "text/xml",
        "application/grpc",
        "application/grpc-web",
        "application/grpc-web+proto",
    }
)

# MIME types that are almost always downloads (even without Content-Disposition)
DOWNLOAD_MIME_TYPES = frozenset(
    {
        "application/octet-stream",
        "application/zip",
        "application/x-zip-compressed",
        "application/gzip",
        "application/x-gzip",
        "application/x-tar",
        "application/x-7z-compressed",
        "application/x-rar-compressed",
        "application/x-msdownload",
        "application/x-download",
        "application/force-download",
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        "application/vnd.ms-excel",
        "application/msword",
        "text/csv",
        "application/csv",
    }
)

# Literal Content-Type strings that some misconfigured servers send verbatim for
# file bytes (e.g. the literal "application/*"). Matched by exact string equality,
# NOT wildcard/prefix semantics. Only eligible for XHR/Fetch responses with
# Content-Length >= MIN_XHR_DOWNLOAD_BYTES; non-XHR responses must rely on stronger
# signals (attachment header or known download MIME).
GENERIC_DOWNLOAD_CONTENT_TYPE_LITERALS = frozenset(
    {
        "application/*",
    }
)

# Minimum response size (bytes) for XHR/Fetch responses with generic binary MIME to be
# treated as downloads, even without Content-Disposition: attachment.
MIN_XHR_DOWNLOAD_BYTES = 1024  # 1 KB

DOWNLOAD_EXTENSION_BY_MIME_TYPE = {
    "application/pdf": ".pdf",
}

# Endings that count as a file type, in a configured name and in the site's. Any other text after the last dot belongs
# to the name (a date, "No. 2", "N.A"), unless it is the file's real type.
_KNOWN_FILE_TYPES = frozenset(
    (
        "pdf doc docx docm dotx odt rtf txt log epub xls xlsx xlsm xlsb xltx ods csv tsv ppt pptx pptm ppsx odp vsdx "
        "json jsonl xml yaml yml parquet html htm mht mhtml url eml msg ics vcf p7m p7s kml kmz geojson dwg dxf "
        "pages numbers key pbix twbx xps pkpass eps dot dotm xlt xltm xlam pot potx potm pps ppsm vsdm "
        "ofx qfx qbo qif iif bai ach edi x12 era 835 837 dat "
        "jpg jpeg jfif png gif tif tiff bmp webp svg heic heif avif mp3 m4a wav ogg mp4 m4v mov webm avi mkv "
        "zip gz tgz bz2 xz tar 7z rar exe msi dmg pkg deb rpm apk jar iso bin"
    ).split()
)
# Such content is always the type itself. Other content can be another program's own file: a .sketch is a zip.
_TELLING_CONTENT_TYPES = frozenset((".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".jpg", ".png", ".gif"))
# Endings of a website's own pages, which say nothing about the file that the page sends.
_WEB_PAGE_TYPES = frozenset("asp aspx ashx asmx axd php jsp jspx jspa jsf faces do action cgi cfm pl svc nsf".split())

_FILENAME_PATH_SEPARATOR_RE = re.compile(r"[\\/]+")
_FILENAME_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[\\/]")

# The variable a download filename template uses to keep the site's own name, e.g.
# "{{ fund }}_{{ original_filename }}". It renders to a marker rather than to the name itself,
# because the name only exists once the download lands; the marker is substituted at rename time.
# Built from unreserved characters so the percent-encoding the renderer applies leaves it intact.
ORIGINAL_FILENAME_TEMPLATE_VARIABLE = "original_filename"
ORIGINAL_FILENAME_MARKER = "__skyvern_original_filename__"
_ORIGINAL_FILENAME_JINJA_RE = re.compile(r"\{\{\s*" + ORIGINAL_FILENAME_TEMPLATE_VARIABLE + r"\s*\}\}")
_MAX_DOWNLOAD_FILENAME_BYTES = 255
_DATA_URL_TOKEN = r"[!#$%&'*+.^_`|~A-Za-z0-9-]+"
_DATA_URL_MEDIA_TYPE_RE = re.compile(rf"^{_DATA_URL_TOKEN}/{_DATA_URL_TOKEN}$")
_DATA_URL_PARAMETER_NAME_RE = re.compile(rf"^{_DATA_URL_TOKEN}$")
_DATA_URL_MAX_METADATA_LENGTH = 16 * 1024
_DATA_URL_HASH_CHUNK_SIZE = 64 * 1024

# Substrings that identify a CDP interception which was already resolved/cancelled, or whose
# target/frame detached, before our async handler could respond — a benign race between
# Fetch.requestPaused firing and us sending continue/fulfill (common for telemetry requests
# cancelled by navigation). Retrying is futile; these must not surface as error-level failures.
# Matched case-insensitively against the raised error message.
_STALE_INTERCEPTION_ERROR_SUBSTRINGS = (
    "invalid interceptionid",
    "target closed",
    "session closed",
    "has been closed",
)


def _is_stale_interception_error(error: BaseException) -> bool:
    message = str(error).lower()
    return any(substr in message for substr in _STALE_INTERCEPTION_ERROR_SUBSTRINGS)


def redacted_exception_origin(error: BaseException) -> str:
    """Name the frame that raised ``error`` as ``module:function:line``.

    Exception messages and tracebacks on the download path can carry the credential-bearing
    download URL, so this reports only where a failure came from and never what it said.
    """
    traceback = error.__traceback__
    if traceback is None:
        return "unknown"
    while traceback.tb_next is not None:
        traceback = traceback.tb_next
    code = traceback.tb_frame.f_code
    module = traceback.tb_frame.f_globals.get("__name__")
    return f"{module if isinstance(module, str) else code.co_filename}:{code.co_name}:{traceback.tb_lineno}"


# A CDP protocol error names the rejected method and the state that rejected it well inside this
# bound; past it the text is a traceback tail rather than the diagnosis.
_CDP_ERROR_DETAIL_MAX_CHARS = 300


def _redacted_cdp_error_detail(error: BaseException) -> str:
    """``error``'s message with every URL replaced and the length bounded.

    Every playwright protocol error is class ``Error``, so the class name alone does not say which
    CDP call was rejected or why; the message does. Messages on this path can embed the
    credential-bearing download URL or the remote-browser endpoint, so no URL survives.
    """
    return redact_cdp_endpoint_urls(str(error))[:_CDP_ERROR_DETAIL_MAX_CHARS]


def _redacted_request_origin(url: str) -> str:
    """Reduce a request URL to ``scheme://host`` for logging.

    authRequired events carry the full request URL, which on the download path can be a signed
    URL whose query and userinfo are credentials. Uses ``hostname`` (not ``netloc``) so any
    ``user:pass@`` userinfo and the port are dropped along with the path, query, and fragment.
    Never raises: a non-string (e.g. a null ``url``), malformed URL, or bad port yields a
    placeholder rather than an exception, since callers rely on this for failure attribution.
    """
    if not isinstance(url, str):
        # ``urlparse`` raises TypeError/AttributeError on non-strings, which ``except ValueError``
        # below would not catch; a malformed CDP event can carry a non-string ``request.url``.
        return "<non-string>"
    try:
        parsed = urlparse(url)
        scheme = parsed.scheme
        host = parsed.hostname
    except ValueError:
        return "<unparseable>"
    if host and ":" in host:
        # ``hostname`` strips the brackets from an IPv6 literal; restore them so the origin is
        # a valid, unambiguous ``scheme://[addr]`` rather than ``scheme://addr:with:colons``.
        host = f"[{host}]"
    if scheme and host:
        return f"{scheme}://{host}"
    if host:
        return host
    return "<unknown>"


def _parse_headers(raw_headers: list[dict[str, str]]) -> dict[str, str]:
    """Convert CDP header list [{name, value}] to a lowercase-keyed dict (last value wins)."""
    result: dict[str, str] = {}
    for h in raw_headers:
        result[h["name"].lower()] = h["value"]
    return result


def _parse_content_length(headers: dict[str, str]) -> int | None:
    """Extract Content-Length as int, or None if absent/invalid."""
    val = headers.get("content-length")
    if val is None:
        return None
    try:
        return int(val)
    except ValueError:
        return None


def _normalized_content_type(content_type: str) -> str:
    return content_type.split(";")[0].strip().lower()


def _download_extension_for_content_type(content_type: str) -> str:
    return DOWNLOAD_EXTENSION_BY_MIME_TYPE.get(_normalized_content_type(content_type), "")


def _download_identity(url: str) -> str:
    if not url.lower().startswith("data:"):
        return url
    digest = hashlib.sha256()
    for offset in range(0, len(url), _DATA_URL_HASH_CHUNK_SIZE):
        digest.update(url[offset : offset + _DATA_URL_HASH_CHUNK_SIZE].encode())
    return f"data:sha256:{digest.hexdigest()}"


def _bounded_data_url_comma(url: str) -> int:
    comma_index = url.find(",", 5, 6 + _DATA_URL_MAX_METADATA_LENGTH)
    if comma_index < 0 or comma_index == len(url) - 1:
        raise ValueError("missing or empty payload")
    _, is_base64 = _parse_data_url_metadata(url, comma_index)
    max_payload_length = 12 * ((MAX_FILE_SIZE_BYTES + 2) // 3) if is_base64 else 3 * MAX_FILE_SIZE_BYTES
    if len(url) > comma_index + 1 + max_payload_length:
        raise ValueError("encoded payload exceeds size limit")
    return comma_index


def _parse_data_url_metadata(url: str, comma_index: int) -> tuple[str, bool]:
    metadata_length = comma_index - 5
    if metadata_length > _DATA_URL_MAX_METADATA_LENGTH:
        raise ValueError("metadata exceeds size limit")
    metadata = url[5:comma_index]
    parts = metadata.split(";")
    media_type = parts[0]
    if media_type and not _DATA_URL_MEDIA_TYPE_RE.fullmatch(media_type):
        raise ValueError("invalid media type")

    is_base64 = False
    for index, part in enumerate(parts[1:], start=1):
        if part.lower() == "base64":
            if is_base64 or index != len(parts) - 1:
                raise ValueError("misplaced or duplicate base64 marker")
            is_base64 = True
            continue
        name, separator, value = part.partition("=")
        if not separator or not value or not _DATA_URL_PARAMETER_NAME_RE.fullmatch(name):
            raise ValueError("invalid media type parameter")

    return media_type or "text/plain", is_base64


def _percent_decoded_payload_length(url: str, payload_start: int, max_length: int) -> int:
    decoded_length = 0
    index = payload_start
    while index < len(url):
        character = url[index]
        if ord(character) > 127:
            raise ValueError("payload must be ASCII")
        if character == "%":
            if index + 2 >= len(url) or not all(
                char in "0123456789abcdefABCDEF" for char in url[index + 1 : index + 3]
            ):
                raise ValueError("invalid percent escape")
            index += 3
        else:
            index += 1
        decoded_length += 1
        if decoded_length > max_length:
            raise ValueError("decoded payload exceeds size limit")
    return decoded_length


def _percent_decode_payload(url: str, payload_start: int, decoded_length: int) -> bytearray:
    decoded = bytearray()
    index = payload_start
    while index < len(url):
        if url[index] == "%":
            decoded.append(int(url[index + 1 : index + 3], 16))
            index += 3
        else:
            decoded.append(ord(url[index]))
            index += 1
    if len(decoded) != decoded_length:
        raise ValueError("decoded payload length mismatch")
    return decoded


_HTML_FILENAME_EXTENSIONS = frozenset({".html", ".htm", ".xhtml"})
_HTML_START_TAG_RE = re.compile(rb"^<(?:html|head|body)(?:[\t\n\f\r ]|>)")
_HTML_TABLE_ROOT_RE = re.compile(rb"^<table(?:[\t\n\f\r />])", re.IGNORECASE)
_HTML_TABLE_GRID_TAG_RE = re.compile(rb"<(?P<closing>/)?(?P<tag>table|tr|td|th)\b[^<>]*>", re.IGNORECASE)
_HTML_FORM_BLOCK_RE = re.compile(rb"<form\b[^<>]*>.*?(?:</form\s*>|$)", re.IGNORECASE | re.DOTALL)
_HTML_RAW_TEXT_START_RE = re.compile(rb"<(?P<tag>script|style)\b[^<>]*>", re.IGNORECASE)
_HTML_RAW_TEXT_END_RE = {
    b"script": re.compile(rb"</script\s*>", re.IGNORECASE),
    b"style": re.compile(rb"</style\s*>", re.IGNORECASE),
}
_HTML_PASSWORD_INPUT_RE = re.compile(rb"<input\b[^<>]*\btype\s*=\s*['\"]?password\b", re.IGNORECASE)
_HTML_LOGIN_FORM_HINT_RE = re.compile(
    rb"(?:\btype\s*=\s*['\"]?password\b|\baction\s*=\s*['\"][^'\"]*"
    rb"(?:login|signin|auth(?:enticate|entication)?)\b[^'\"]*|\b(?:log[\s-]*in|sign[\s-]*in|authenticate)\b)",
    re.IGNORECASE,
)
_HTML_TABLE_START_LIMIT = 8
_XML_ENCODING_RE = re.compile(rb"<\?xml\b[^>]*\bencoding\s*=\s*['\"]([a-z0-9._-]+)['\"]", re.IGNORECASE)
_PAYLOAD_SNIFF_BYTES = 4096
_HTML_TABLE_SNIFF_BYTES = 64 * 1024
_SPREADSHEETML_NAMESPACE = "urn:schemas-microsoft-com:office:spreadsheet"
_XML_TEXT_ENCODINGS = {
    "ascii": "ascii",
    "us-ascii": "ascii",
    "utf-8": "utf-8-sig",
    "utf8": "utf-8-sig",
    "utf-8-sig": "utf-8-sig",
    "utf-16": "utf-16",
    "utf-16-le": "utf-16-le",
    "utf-16-be": "utf-16-be",
    "windows-1252": "cp1252",
    "cp1252": "cp1252",
    "iso-8859-1": "iso8859-1",
    "latin-1": "latin-1",
    "latin1": "latin-1",
}


def _body_starts_with_html(data: bytes) -> bool:
    head = data[:_PAYLOAD_SNIFF_BYTES].removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    while True:
        if head.startswith(b"<!--"):
            marker_end = head.find(b"-->")
            if marker_end < 0:
                return False
            head = head[marker_end + 3 :].lstrip()
            continue
        if head.startswith(b"<?"):
            marker_end = head.find(b"?>")
            if marker_end < 0:
                return False
            head = head[marker_end + 2 :].lstrip()
            continue
        break
    head = head[:64]
    return head.startswith(b"<!doctype html") or bool(_HTML_START_TAG_RE.match(head))


def _body_has_html_table(data: bytes) -> bool:
    # shortcut: scans 64 KiB and at most 8 tables, increase if exports place the data grid later.
    head = data[:_HTML_TABLE_SNIFF_BYTES].removeprefix(b"\xef\xbb\xbf").lstrip()
    if not (_body_starts_with_html(head) or _HTML_TABLE_ROOT_RE.match(head)):
        return False

    visible = bytearray(head)
    cursor = 0
    while (tag_start := head.find(b"<", cursor)) >= 0:
        if head.startswith(b"<!--", tag_start):
            comment_end = head.find(b"-->", tag_start + 4)
            end = len(head) if comment_end < 0 else comment_end + 3
        else:
            raw_text_start = _HTML_RAW_TEXT_START_RE.match(head, tag_start)
            if raw_text_start is None:
                cursor = tag_start + 1
                continue
            raw_text_end = _HTML_RAW_TEXT_END_RE[raw_text_start.group("tag").lower()].search(head, raw_text_start.end())
            end = len(head) if raw_text_end is None else raw_text_end.end()
        visible[tag_start:end] = b" " * (end - tag_start)
        cursor = end

    head = bytes(visible)
    if _HTML_PASSWORD_INPUT_RE.search(head) or any(
        _HTML_LOGIN_FORM_HINT_RE.search(form.group()) for form in _HTML_FORM_BLOCK_RE.finditer(head)
    ):
        return False

    table_starts = 0
    table_depth = populated_rows = row_cells = 0
    in_row = False
    for tag in _HTML_TABLE_GRID_TAG_RE.finditer(head):
        name = tag.group("tag").lower()
        closing = tag.group("closing") is not None
        if name == b"table":
            if closing:
                if table_depth and in_row and row_cells:
                    populated_rows += 1
                    if populated_rows > 1:
                        return True
                in_row = False
                row_cells = 0
                table_depth = max(0, table_depth - 1)
                if table_depth == 0:
                    populated_rows = 0
            else:
                table_starts += 1
                if table_starts > _HTML_TABLE_START_LIMIT:
                    break
                if table_depth == 0:
                    populated_rows = 0
                    in_row = False
                    row_cells = 0
                table_depth += 1
        elif table_depth and name == b"tr":
            if closing:
                if in_row and row_cells:
                    populated_rows += 1
                    if populated_rows > 1:
                        return True
                in_row = False
                row_cells = 0
            else:
                if in_row and row_cells:
                    populated_rows += 1
                    if populated_rows > 1:
                        return True
                in_row = True
                row_cells = 0
        elif table_depth and in_row and not closing and name in {b"td", b"th"}:
            row_cells += 1
            if row_cells > 1:
                return True
    return bool(table_depth and in_row and row_cells and populated_rows > 0)


def _decode_payload_text_sample(data: bytes) -> str | None:
    head = data[:_PAYLOAD_SNIFF_BYTES]
    if head.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ["utf-16"]
    elif head.startswith(b"<\x00?\x00x\x00m\x00l\x00"):
        encodings = ["utf-16-le"]
    elif head.startswith(b"\x00<\x00?\x00x\x00m\x00l"):
        encodings = ["utf-16-be"]
    else:
        xml_declaration = _XML_ENCODING_RE.match(head.removeprefix(b"\xef\xbb\xbf").lstrip())
        if xml_declaration:
            declared = xml_declaration.group(1).decode("ascii").lower().replace("_", "-")
            encoding = _XML_TEXT_ENCODINGS.get(declared)
            if encoding is None:
                return None
            encodings = [encoding]
        else:
            encodings = ["utf-8-sig", "cp1252"]
    for encoding in encodings:
        try:
            decoder = codecs.getincrementaldecoder(encoding)()
            return decoder.decode(head, final=False)
        except Exception:
            continue
    return None


def _looks_like_spreadsheetml_xml(data: bytes) -> bool:
    sample = _decode_payload_text_sample(data)
    if sample is None:
        return False
    return _SPREADSHEETML_NAMESPACE in sample


def _looks_like_delimited_text(data: bytes) -> bool:
    sample = _decode_payload_text_sample(data)
    if sample is None:
        return False
    # JSON error envelopes can look like CSV because their properties are comma-terminated.
    if sample.lstrip().startswith(("{", "[")):
        return False
    if any(ord(char) < 0x20 and char not in "\t\r\n" for char in sample):
        return False
    for delimiter in (",", "\t"):
        rows = []
        try:
            for row in csv.reader(io.StringIO(sample), delimiter=delimiter, strict=True):
                if row:
                    rows.append(row)
        except csv.Error:
            # A bounded sample can end inside a quoted field; earlier complete rows still identify the export.
            pass
        if any(len(previous) > 1 and len(previous) == len(current) for previous, current in zip(rows, rows[1:])):
            return True
    return False


def _looks_like_legacy_xls_text(data: bytes) -> bool:
    return _body_has_html_table(data) or _looks_like_spreadsheetml_xml(data) or _looks_like_delimited_text(data)


def _sniff_payload_type(data: bytes) -> str:
    """Return a bounded, fixed-vocabulary payload label suitable for logs."""
    sample = data[:_PAYLOAD_SNIFF_BYTES]
    if not sample:
        return "empty"
    if _body_has_html_table(sample):
        return "html_table"
    if _body_starts_with_html(sample):
        return "html"
    if _looks_like_spreadsheetml_xml(sample):
        return "spreadsheetml_xml"
    if _looks_like_delimited_text(sample):
        return "delimited_text"
    if _looks_like_pdf(sample):
        return "pdf"
    if sample.startswith(_OLE_COMPOUND_FILE_MAGIC):
        return "ole_container"
    if sample.startswith(b"PK"):
        return "zip"
    stripped = sample.removeprefix(b"\xef\xbb\xbf").lstrip()
    if stripped.startswith((b"{", b"[")):
        return "json"
    if stripped.startswith(b"<?xml"):
        return "xml"
    if _decode_payload_text_sample(sample) is None:
        return "binary"
    return "text"


def _payload_is_html_login_masquerade(
    data: bytes,
    content_type: str,
    filename: str,
    *,
    allow_typed_extensionless_html: bool = False,
    allow_legacy_xls_html_table: bool = True,
) -> bool:
    """True when a download's bytes are an HTML document but the download does not claim to be HTML.

    A session-gated download endpoint fetched without the browser's auth cookies answers with its
    HTML login/session-gate page (HTTP 200) instead of the file. Saving that under the requested
    binary name (e.g. ``*.zip``) yields a "successful" but corrupt download, so callers reject it.
    A genuine binary payload or an honest ``.html`` download is left untouched.
    """
    # The body is the ground truth: sniff it rather than trusting Content-Type, so a real binary
    # a server mislabels as text/html is not wrongly discarded.
    suffix = Path(filename).suffix.lower()
    if suffix in _HTML_FILENAME_EXTENSIONS:
        return False
    if suffix == ".xls" and _body_has_html_table(data):
        return not allow_legacy_xls_html_table
    if not _body_starts_with_html(data):
        return False
    if suffix:
        return True
    normalized_ct = _normalized_content_type(content_type)
    if allow_typed_extensionless_html and "html" in normalized_ct:
        return False
    if filename:
        return True
    # Nameless download: an HTML body only masquerades if the Content-Type still claims a
    # non-HTML (binary) type. A nameless HTML-or-typeless response makes no binary claim, so
    # saving the HTML is honest, not corrupt.
    return bool(normalized_ct) and "html" not in normalized_ct


# Signatures / container structure that identify each validated download type. A body lacking them
# cannot be that type, so saving it under the claimed name yields an unopenable "successful" file.
_PDF_HEADER_RE = re.compile(rb"%PDF-\d\.\d")
_PDF_HEADER_SEARCH_BYTES = 1024
_PDF_INDIRECT_OBJECT_RE = re.compile(rb"\b\d+\s+\d+\s+obj\b")
_OLE_COMPOUND_FILE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"  # legacy Excel .xls and other OLE docs

# Exactly one canonical format per download; the filename extension wins over Content-Type. Only
# these formats are validated. CSV is deliberately absent: it has no reliable signature, so
# validating it would risk false positives on legitimate downloads.
_DOWNLOAD_FORMAT_BY_EXTENSION = {".pdf": "pdf", ".xlsx": "xlsx", ".xls": "xls", ".zip": "zip"}
_CSV_CONTENT_TYPES = ("text/csv", "application/csv")
# A CSV replay up to this size is held for the run to select instead of being saved; a larger one is saved as before.
REPLAY_CANDIDATE_MAX_BYTES = 64 * 1024
# Process-wide, so a handle from a replaced browser context can never name a later context's candidate.
_REPLAY_CANDIDATE_HANDLES = itertools.count(1)


def next_download_candidate_handle() -> str:
    """One handle namespace for every download candidate a finish can select, whatever holds its bytes."""
    return f"c{next(_REPLAY_CANDIDATE_HANDLES)}"


# Passed when a caller has no admission-time epoch: the epoch at entry stands in for it.
_CANDIDATE_EPOCH_AT_ENTRY = -1

_DOWNLOAD_FORMAT_BY_CONTENT_TYPE = {
    "application/pdf": "pdf",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    "application/zip": "zip",
    "application/x-zip-compressed": "zip",
}
# application/vnd.ms-excel also labels text exports, so only a .xls filename claims legacy XLS.


def _looks_like_pdf(data: bytes) -> bool:
    """True when a versioned PDF header starts within the first 1024 bytes, as PDF readers accept. After a printable
    preamble, the header must also start a line and an indirect object must follow within the sniffed bytes: no JSON
    line starts with "%", and prose that quotes the marker has no object after it."""
    match = _PDF_HEADER_RE.search(data[: _PDF_HEADER_SEARCH_BYTES + 7])
    if match is None or match.start() >= _PDF_HEADER_SEARCH_BYTES:
        return False
    preamble = data[: match.start()]
    if all(byte <= 0x20 or byte >= 0x7F for byte in preamble):
        return True
    return (
        preamble.endswith((b"\n", b"\r"))
        and _PDF_INDIRECT_OBJECT_RE.search(data, match.end(), _PAYLOAD_SNIFF_BYTES) is not None
    )


def _is_valid_zip(data: bytes) -> bool:
    """True when the bytes are a structurally valid ZIP archive (including an empty archive)."""
    return zipfile.is_zipfile(io.BytesIO(data))


def _is_valid_xlsx(data: bytes) -> bool:
    """True when the bytes are a ZIP whose central directory holds the OOXML spreadsheet core parts."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            names = set(archive.namelist())
    except (zipfile.BadZipFile, OSError, ValueError, NotImplementedError):
        # Parsing untrusted bytes fails closed to "not XLSX" rather than escaping the download guard:
        # BadZipFile (bad structure), OSError (I/O), ValueError (covers UnicodeDecodeError from a
        # UTF-8-flagged non-UTF-8 entry name), NotImplementedError (out-of-range extract_version).
        return False
    return "[Content_Types].xml" in names and "xl/workbook.xml" in names


_DOWNLOAD_FORMAT_VALIDATORS: dict[str, Callable[[bytes], bool]] = {
    "pdf": _looks_like_pdf,
    "xls": lambda data: data.startswith(_OLE_COMPOUND_FILE_MAGIC),
    "zip": _is_valid_zip,
    "xlsx": _is_valid_xlsx,
}


def _claimed_download_format(content_type: str, filename: str) -> str | None:
    """The single validated format a download claims. A filename extension is authoritative: when
    present it names the type by itself, so a non-validated extension such as ``.csv`` is never
    revalidated via Content-Type (e.g. a CSV served as ``application/vnd.ms-excel`` must not be
    checked as XLS). Content-Type is consulted only for a nameless/extensionless download. Returns
    None when nothing recognized is claimed."""
    suffix = Path(filename).suffix.lower()
    if suffix:
        return _DOWNLOAD_FORMAT_BY_EXTENSION.get(suffix)
    return _DOWNLOAD_FORMAT_BY_CONTENT_TYPE.get(_normalized_content_type(content_type))


def _claims_csv(content_type: str, filename: str) -> bool:
    """Same precedence as :func:`_claimed_download_format`: an extension decides, Content-Type only when nameless."""
    suffix = Path(filename).suffix.lower()
    if suffix:
        return suffix == ".csv"
    return _normalized_content_type(content_type) in _CSV_CONTENT_TYPES


def _replay_candidate_observations(data: bytes, content_type: str | None, status: int | None) -> str:
    """Structural facts about held replay bytes. Built only from fixed vocabulary and counts: no body text, member
    name, value, header, filename or URL reaches it, because the line goes to the model and its logs. No content type
    means the bytes were refetched in the page after the replay returned an HTML page, with no response metadata."""
    normalized = _normalized_content_type(content_type or "")
    facts = [
        *([] if content_type is not None else ["refetched in the page after the replay returned an HTML page"]),
        f"HTTP status {status}" if isinstance(status, int) and 100 <= status <= 599 else "HTTP status not recorded",
        "media type not recorded"
        if content_type is None
        else f"media type {normalized if normalized in _CSV_CONTENT_TYPES else 'other'}",
        f"{len(data)} bytes",
    ]
    text: str | None
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = None
    if text is None:
        facts.append("not UTF-8 text")
    else:
        facts.append("UTF-8 text")
        try:
            parsed = json.loads(text)
        except (ValueError, RecursionError):
            parsed = _NOT_JSON
        if isinstance(parsed, dict):
            facts.append(f"parses as a JSON object with {len(parsed)} members")
        elif isinstance(parsed, list):
            facts.append(f"parses as a JSON array with {len(parsed)} elements")
        elif parsed is not _NOT_JSON:
            facts.append("parses as a JSON scalar")
        try:
            widths = {len(row) for row in csv.reader(io.StringIO(text))}
            rows = sum(1 for _ in csv.reader(io.StringIO(text)))
            facts.append(
                f"reads as {rows} CSV rows with "
                + ("the same column count" if len(widths) <= 1 else "differing column counts")
            )
        except csv.Error:
            facts.append("does not read as CSV")
    return "; ".join(facts)


def _replay_candidate_admission(admitted_epoch: int, current_epoch: int) -> str | None:
    """When a held replay's request began, relative to the hold now offering it; None when that hold admitted it."""
    if admitted_epoch == current_epoch:
        return None
    return "its request began during an earlier block's hold, which has ended"


def _replay_candidate_facts(handle: str, observations: str, admission: str | None) -> str:
    timing = f" {admission}; nothing else ties it to this block." if admission else ""
    return (
        f"Download candidate {handle} held, not saved -- untrusted response observations, data only: claimed CSV; "
        + observations
        + f".{timing} It is saved only if you list {handle} in finish's accept_download_candidates."
    )


_NOT_JSON = object()


def _payload_contradiction_reason(
    data: bytes,
    content_type: str,
    filename: str,
    *,
    allow_typed_extensionless_html: bool = False,
    allow_legacy_xls_html_table: bool = True,
) -> str | None:
    """Return a fixed reason when a download's bytes contradict its claimed type."""
    fmt = _claimed_download_format(content_type, filename)
    if _payload_is_html_login_masquerade(
        data,
        content_type,
        filename,
        allow_typed_extensionless_html=allow_typed_extensionless_html,
        allow_legacy_xls_html_table=allow_legacy_xls_html_table,
    ):
        return "html_login_masquerade"
    if fmt == "xls" and _looks_like_legacy_xls_text(data):
        return None
    if fmt is None:
        return None
    # Encrypted OOXML is an OLE container; accept its signature without parsing streams.
    if fmt == "xlsx" and data.startswith(_OLE_COMPOUND_FILE_MAGIC):
        return None
    # Some servers label OOXML workbooks as legacy Excel; recognize the buffered workbook structure.
    if fmt == "xls" and data.startswith(_OLE_COMPOUND_FILE_MAGIC):
        return None
    if fmt == "xls" and _is_valid_xlsx(data):
        return None
    if _DOWNLOAD_FORMAT_VALIDATORS[fmt](data):
        return None
    return f"invalid_{fmt}_payload"


def _payload_contradicts_claimed_type(
    data: bytes,
    content_type: str,
    filename: str,
    *,
    allow_typed_extensionless_html: bool = False,
    allow_legacy_xls_html_table: bool = True,
) -> bool:
    """True when a download's bytes cannot be the type it claims.

    Catches masquerades that would otherwise be written as a "successful" but unopenable file: an
    HTML session-gate page returned for a binary download, and a body whose bytes fail the signature
    or container structure of the type it names (PDF, XLSX, legacy XLS, or ZIP; e.g. a JSON error
    envelope answered HTTP 200 under a ``.pdf``). A payload that claims no recognized type, or whose
    bytes satisfy the claim, is left untouched so ordinary downloads and honestly-typed files are
    unaffected. CSV is intentionally not validated (no reliable signature).
    """
    return (
        _payload_contradiction_reason(
            data,
            content_type,
            filename,
            allow_typed_extensionless_html=allow_typed_extensionless_html,
            allow_legacy_xls_html_table=allow_legacy_xls_html_table,
        )
        is not None
    )


def _streamed_payload_contradiction_reason(payload: IO[bytes], content_type: str, filename: str) -> str | None:
    fmt = _claimed_download_format(content_type, filename)
    payload.seek(0)
    prefix = payload.read(_HTML_TABLE_SNIFF_BYTES if fmt == "xls" else _PAYLOAD_SNIFF_BYTES)
    payload.seek(0)
    if _payload_is_html_login_masquerade(prefix, content_type, filename, allow_typed_extensionless_html=True):
        return "html_login_masquerade"
    if fmt == "xls" and _looks_like_legacy_xls_text(prefix):
        return None
    if fmt is None:
        return None
    zip_signature_matches = True
    if fmt in {"zip", "xls", "xlsx"}:
        # is_zipfile checks the bounded EOCD tail without enumerating or decompressing members.
        zip_signature_matches = zipfile.is_zipfile(payload)
        payload.seek(0)
    contradicted = (
        (fmt == "pdf" and not _looks_like_pdf(prefix))
        or (fmt == "xls" and not (prefix.startswith(_OLE_COMPOUND_FILE_MAGIC) or zip_signature_matches))
        or (fmt == "zip" and not zip_signature_matches)
        or (fmt == "xlsx" and not (zip_signature_matches or prefix.startswith(_OLE_COMPOUND_FILE_MAGIC)))
    )
    return f"invalid_{fmt}_payload" if contradicted else None


def _streamed_payload_contradicts_claimed_type(payload: IO[bytes], content_type: str, filename: str) -> bool:
    return _streamed_payload_contradiction_reason(payload, content_type, filename) is not None


class PayloadRejection(NamedTuple):
    reason: str
    size: int
    sniffed_type: str


def claimed_type_rejection(path: Path, claimed_filename: str) -> PayloadRejection | None:
    """Why a saved file's content contradicts the type its name claims. A large file is checked without loading it."""
    with path.open("rb") as payload:
        size = os.fstat(payload.fileno()).st_size
        if size >= STREAM_TO_DISK_THRESHOLD_BYTES:
            reason = _streamed_payload_contradiction_reason(payload, "", claimed_filename)
        else:
            reason = _payload_contradiction_reason(
                payload.read(), "", claimed_filename, allow_typed_extensionless_html=True
            )
        if reason is None:
            return None
        payload.seek(0)
        return PayloadRejection(reason, size, _sniff_payload_type(payload.read(_PAYLOAD_SNIFF_BYTES)))


def normalize_download_filename(filename: str, content_type: str = "") -> str:
    """Sanitize a server-provided filename and add a trusted extension when missing."""
    filename = unquote(filename).strip()
    filename = _FILENAME_CONTROL_CHAR_RE.sub("", filename)
    if not filename:
        return ""

    path_segments = [segment for segment in _FILENAME_PATH_SEPARATOR_RE.split(filename) if segment]
    has_path_traversal = (
        filename.startswith(("/", "\\"))
        or bool(_WINDOWS_DRIVE_RE.match(filename))
        or any(segment == ".." for segment in path_segments)
    )
    if has_path_traversal:
        filename = next((segment for segment in reversed(path_segments) if segment not in {".", ".."}), "")
    else:
        filename = _FILENAME_PATH_SEPARATOR_RE.sub("_", filename)

    filename = filename.strip(" .")
    if not filename or Path(filename).suffix:
        return filename

    extension = _download_extension_for_content_type(content_type)
    if extension:
        return f"{filename}{extension}"
    return filename


def browser_saved_download_name(filename: str) -> str:
    """The basename Chrome saves for ``filename``. Escape ``%`` so the sanitizer cannot URL-decode a literal ``%20``."""
    return normalize_download_filename(filename.replace("%", "%25"))


_LAST_DOWNLOAD_NUMBER = re.compile(r" \(\d+\)(?=(\.[^.\s]*)*$)")


def monitor_saved_download_name(filename: str, content_type: str = "") -> str:
    """The basename this monitor would save ``filename`` under, or "" when it is not a usable basename.

    It percent-decodes, so names that differ only by escaping land on one file.
    """
    try:
        return _validated_download_basename(filename, content_type)
    except ValueError:
        return ""


def bounded_download_name(filename: str) -> str:
    """The name this monitor would save, cut to what a file name can hold. A page chooses it, and decoding it or taking
    its numbers off costs the square of its length."""
    return _truncate_utf8_to_bytes(monitor_saved_download_name(filename[:4096]), _MAX_DOWNLOAD_FILENAME_BYTES)


def unnumbered_download_name(filename: str, known: Collection[str] = ()) -> str:
    """The name this monitor would save, without its " (1)"s, or up to the first name in ``known``. A provider can number
    the records of one name, and a site its own files, so "a (1).pdf" can be a download of that name or the second one of
    "a.pdf"."""
    name = bounded_download_name(filename)
    while name not in known and (shorter := _LAST_DOWNLOAD_NUMBER.sub("", name)) != name:
        name = shorter
    return name


def _validated_download_basename(filename: str, content_type: str = "") -> str:
    decoded_filename = filename.strip()
    while True:
        next_filename = unquote(decoded_filename)
        if next_filename == decoded_filename:
            break
        decoded_filename = next_filename
    if not decoded_filename:
        return ""
    if (
        decoded_filename in {".", ".."}
        or bool(_FILENAME_CONTROL_CHAR_RE.search(decoded_filename))
        or "/" in decoded_filename
        or "\\" in decoded_filename
        or bool(_WINDOWS_DRIVE_RE.match(decoded_filename))
        or Path(decoded_filename).is_absolute()
    ):
        raise ValueError("download filename must be a basename")
    return normalize_download_filename(decoded_filename, content_type)


def _marked_download_suffix(download_suffix: str) -> str:
    """``download_suffix`` with every ``original_filename`` reference reduced to the marker.

    The renderer normally produces the marker, but the cached-script path bakes the author's
    filename template into generated code as a literal and never renders it, so the raw
    ``{{ original_filename }}`` spelling has to resolve here too.
    """
    return _ORIGINAL_FILENAME_JINJA_RE.sub(ORIGINAL_FILENAME_MARKER, download_suffix)


def _may_be_file_type(extension: str) -> bool:
    """Whether a filename's ending can name a file type: a number or a web page's own ending cannot."""
    file_type = extension[1:].lower()
    return file_type in _KNOWN_FILE_TYPES or (
        file_type.isalnum() and not file_type.isdigit() and file_type not in _WEB_PAGE_TYPES
    )


def real_download_extension(original_filename: str, file_path: str | Path) -> str:
    """The downloaded file's type: the ending of the site's name, unless the content shows that it is another one."""
    site_extension = Path(original_filename).suffix
    site_type = site_extension[1:].lower()
    # An Illustrator file (.ai) holds a PDF.
    if site_type in _KNOWN_FILE_TYPES or site_type == "ai":
        return site_extension
    content_extension = file_api.guess_extension_from_file(file_path)
    if not content_extension or (_may_be_file_type(site_extension) and content_extension not in _TELLING_CONTENT_TYPES):
        return site_extension
    LOG.info(
        "Recovered missing download file extension from file content",
        filename_fp=diagnostic_fingerprint(Path(file_path).name),
        extension=content_extension,
    )
    return content_extension


def _split_file_type(name: str, source_extension: str) -> tuple[str, str]:
    """``name`` without its file type, and that type; "" when the text after its last dot belongs to the name."""
    extension = Path(name).suffix
    is_file_type = ORIGINAL_FILENAME_MARKER not in extension and (
        not _may_be_file_type(source_extension)
        or extension.lower() == source_extension.lower()
        or extension[1:].lower() in _KNOWN_FILE_TYPES
    )
    return (name[: -len(extension)], extension) if extension and is_file_type else (name, "")


def _download_suffix_stem_and_extension(download_suffix: str, source_extension: str) -> tuple[str, str]:
    name = Path(_marked_download_suffix(download_suffix)).name  # defensive: never let a suffix escape the dir
    stem, suffix_ext = _split_file_type(name, source_extension)
    return stem, suffix_ext or source_extension or ""


def original_filename_stem(original_filename: str | None, source_extension: str) -> str:
    """``original_filename`` reduced to a stem safe to substitute into a download name.

    The site chooses this name, so it goes through the same sanitization as a server-provided
    filename; its extension is dropped because the final name's extension is resolved separately.
    Truncated because a site-controlled basename can exceed the filesystem's 255-byte component limit.
    """
    name = normalize_download_filename(Path(original_filename or "").name)
    extension = Path(name).suffix
    stem, _ = _split_file_type(name, extension if extension[1:].lower() in _WEB_PAGE_TYPES else source_extension)
    return _truncate_utf8_to_bytes(stem, _MAX_DOWNLOAD_FILENAME_BYTES).strip(" .")


def _truncate_utf8_to_bytes(value: str, max_bytes: int) -> str:
    return value.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")


def append_download_extension_if_missing(filename: str, extension: str) -> str:
    """Preserve a recovered source extension when a download-time name has none."""
    if not extension or Path(filename).suffix.lower() == extension.lower():
        return filename
    return f"{filename}{extension}"


def _unique_download_filename(stem: str, extension: str, existing_names: set[str]) -> str:
    existing_names = {file_api.sanitize_filename(Path(name).name) for name in existing_names}
    stem = file_api.sanitize_filename(stem).strip(" .") or "download"
    extension = file_api.sanitize_filename(extension)
    counter = 1
    while True:
        counter_suffix = "" if counter == 1 else f"_{counter - 1}"
        bounded_extension = _truncate_utf8_to_bytes(
            extension, _MAX_DOWNLOAD_FILENAME_BYTES - len(counter_suffix.encode("utf-8"))
        )
        bounded_stem = _truncate_utf8_to_bytes(
            stem,
            _MAX_DOWNLOAD_FILENAME_BYTES - len(counter_suffix.encode("utf-8")) - len(bounded_extension.encode("utf-8")),
        ).strip(" .")
        candidate = file_api.sanitize_filename(f"{bounded_stem}{counter_suffix}{bounded_extension}")
        if candidate not in existing_names:
            return candidate
        counter += 1


def unique_download_filename(filename: str, source_extension: str, existing_names: set[str]) -> str:
    """Ensure a final download-time name and recovered extension do not overwrite a file."""
    candidate = append_download_extension_if_missing(Path(filename).name, source_extension)
    extension = (
        candidate[-len(source_extension) :]
        if source_extension and candidate.lower().endswith(source_extension.lower())
        else ""
    )
    stem = candidate[: -len(extension)] if extension else candidate
    return _unique_download_filename(stem, extension, existing_names)


def download_filename_from_suffix(
    download_suffix: str,
    source_extension: str,
    existing_names: set[str],
    original_filename: str | None = None,
) -> str:
    """Filename for a download whose block configured ``download_suffix``"""
    stem, ext = _download_suffix_stem_and_extension(download_suffix, source_extension)
    if ORIGINAL_FILENAME_MARKER in stem:
        stem = stem.replace(ORIGINAL_FILENAME_MARKER, original_filename_stem(original_filename, source_extension))
    return _unique_download_filename(stem, ext, existing_names)


def is_download_response(headers: dict[str, str], status_code: int, resource_type: str = "") -> bool:
    """
    Determine if a response is a file download.

    Checks:
    0. Skip anything that is not a final 2xx body (errors, redirects, 304)
    1. Skip sub-resource types (Font, Stylesheet, Script, Image, etc.)
    2. Skip API content types (application/json, etc.)
    3. For XHR/Fetch: require BOTH attachment header AND download MIME type
       (prevents false positives like Google's text/plain + attachment XHR responses)
       Exception: generic binary MIME types (like application/*) where the server
       does not set a specific Content-Type but the response carries meaningful
       bytes (Content-Length >= MIN_XHR_DOWNLOAD_BYTES).
    4. Content-Disposition contains "attachment"
    5. Content-Type is a known download MIME type
    """
    # A 3xx/304 carries no body to take, and Chromium refuses takeResponseBodyAsStream while an
    # interception sits in its redirect stage. Claiming a redirect as a download therefore fails the
    # request and the browser never follows it; passing it through captures the final response instead.
    if status_code >= 300:
        return False

    return has_download_response_headers(headers, resource_type)


def has_download_response_headers(headers: dict[str, str], resource_type: str = "") -> bool:
    """Check whether response headers identify a downloadable body, without considering status."""
    if resource_type in NON_DOWNLOAD_RESOURCE_TYPES:
        return False

    content_disposition = headers.get("content-disposition", "")
    content_type = _normalized_content_type(headers.get("content-type", ""))

    if content_type in NON_DOWNLOAD_CONTENT_TYPES:
        return False

    is_attachment = "attachment" in content_disposition.lower()
    is_download_mime = content_type in DOWNLOAD_MIME_TYPES
    is_generic_binary = content_type in GENERIC_DOWNLOAD_CONTENT_TYPE_LITERALS

    # XHR/Fetch require both signals to avoid false positives
    # (e.g. Google async requests: text/plain + attachment; filename="f.txt")
    if resource_type in XHR_FETCH_RESOURCE_TYPES:
        # Primary path: attachment header + known download MIME
        if is_attachment and is_download_mime:
            return True
        # Secondary path: generic binary MIME with evidence of actual file content.
        # Some sites (e.g. report exports) return XHR file responses with
        # Content-Type: application/* and no Content-Disposition header.
        content_length = _parse_content_length(headers)
        if is_generic_binary and content_length is not None and content_length >= MIN_XHR_DOWNLOAD_BYTES:
            return True
        return False

    if is_attachment:
        return True

    if is_download_mime:
        return True

    return False


def extract_filename(headers: dict[str, str], url: str) -> str:
    """
    Extract filename from response headers or URL.

    Priority:
    1. Content-Disposition filename*= (RFC 5987, UTF-8)
    2. Content-Disposition filename=
    3. URL path last segment (if it has an extension)
    4. Empty string (caller is responsible for fallback via _resolve_save_path)
    """
    content_disposition = headers.get("content-disposition", "")

    if content_disposition:
        # Try RFC 5987 filename*= first
        match = re.search(r"filename\*\s*=\s*(?:UTF-8|utf-8)''(.+?)(?:;|$)", content_disposition)
        if match:
            return unquote(match.group(1).strip())

        # Try regular filename=
        match = re.search(r'filename\s*=\s*"?([^";]+)"?', content_disposition)
        if match:
            return match.group(1).strip()

    # Try URL path
    parsed = urlparse(url)
    path_segments = [s for s in parsed.path.split("/") if s]
    if path_segments:
        last_segment = unquote(path_segments[-1])
        if "." in last_segment:
            return last_segment

    return ""


class BrowserDownload(NamedTuple):
    """A download the browser began. ``name`` is the suggested one as this monitor would save it, and ``file`` the one in
    the run's folder that holds its bytes."""

    event: int
    name: str
    file: str | None
    began: float


class DownloadRepeat(NamedTuple):
    """A download of a file the run already had, and the ``time.monotonic()`` at which it began."""

    # The file it repeats, or every file that it can be when that is not known. Empty when only ``unread`` is known.
    files: tuple[str, ...]
    began: float
    # False for one seen only as a response, which can be a document that the page just showed again.
    by_browser: bool
    # Set when the other channel saw this file last, at that time. It is the same download unless an action came between.
    pair_began: float | None = None
    # False while the download can still be another document, which the run does not have.
    settled: bool = True
    # Whether a copy that the provider lists under its name could not be read.
    unread: bool = False
    # Set while not ``settled``, because no file stands for the download then.
    name: str = ""


class _SavedFile(NamedTuple):
    """A saved file and what tells it from a later file of the same name, because a finished block renames its files."""

    path: Path
    inode: int
    modified: int

    @classmethod
    def at(cls, path: Path) -> _SavedFile | None:
        """None when the file is already gone, so that remembering a file never fails its save."""
        try:
            stat = path.stat()
        except OSError:
            return None
        return cls(path, stat.st_ino, stat.st_mtime_ns)

    def is_unchanged(self) -> bool:
        return self == self.at(self.path)


class DownloadTally(NamedTuple):
    """Counts since the last accounting reset; a different generation means the counts restarted."""

    generation: str
    saved: int
    unsolicited_failures: dict[str, int]
    pending: bool
    # Held candidates the model left unselected; each is also counted in unsolicited_failures.
    discarded_candidates: int = 0
    # Unlike pending, which is also true while any page response is being inspected, true only while a
    # browser download or a download capture is open. A capture held for a model's verdict is not downloading.
    downloading: bool = False
    # Oldest first.
    repeats: tuple[DownloadRepeat, ...] = ()


def unsaved_downloads_since(before: DownloadTally | None, now: DownloadTally | None) -> dict[str, int]:
    """Browser downloads not saved since `before`, by reason. A limit refusal keeps its own handling, and a held
    candidate the model left unselected is a choice, not a failure."""
    if now is None:
        return {}
    base = before if before is not None and before.generation == now.generation else None
    seen = base.unsolicited_failures if base is not None else {}
    unsaved = {
        reason: total - seen.get(reason, 0)
        for reason, total in now.unsolicited_failures.items()
        if not reason.endswith("_limit")
    }
    discarded = now.discarded_candidates - (base.discarded_candidates if base is not None else 0)
    unsaved["capture_failed"] = unsaved.get("capture_failed", 0) - discarded
    return {reason: count for reason, count in unsaved.items() if count > 0}


def download_limits() -> dict[str, int]:
    """The enforced limit behind each limit rejection reason."""
    return {
        "file_count_limit": MAX_DOWNLOAD_FILES_PER_RUN,
        "run_size_limit": MAX_RUN_DOWNLOAD_BYTES,
        "file_size_limit": min(MAX_FILE_SIZE_BYTES, MAX_STREAMED_FILE_SIZE_BYTES),
    }


class CDPDownloadInterceptor:
    """
    Intercepts download responses via the CDP Fetch domain and optionally handles
    proxy authentication via Fetch.authRequired.

    Flow:
    1. Enable Fetch interception (Response stage for downloads; Request stage + handleAuthRequests for proxy auth)
    2. On each paused request:
       - Request stage → Fetch.continueRequest (pass through)
       - Response non-download → Fetch.continueResponse (pass through)
       - Response download → extract body → save to disk → Fetch.fulfillRequest
    """

    _MAX_ACTIVE_RECOVERY_MARKERS = 64
    _MAX_RECOVERY_REQUEST_IDS = 128

    def __init__(
        self,
        output_dir: str | None = None,
        proxy_username: str | None = None,
        proxy_password: str | None = None,
        *,
        network_egress_monitor: BrowserNetworkEgressMonitor,
        redirect_hop_authorizer: RedirectHopAuthorizer[GuardedFileFetchHopResult],
        max_replay_body_bytes: int | None = None,
        replay_attachments: bool = True,
    ) -> None:
        if network_egress_monitor is None or redirect_hop_authorizer is None:
            raise TypeError("browser download required collaborators must be enrolled")
        # A relayed browser can't take a replay past its message bound; the file is already saved either way.
        self._max_replay_body_bytes = max_replay_body_bytes
        # A browser that denies downloads gains nothing from an attachment's bytes; inline documents still render.
        self._replay_attachments = replay_attachments
        self._output_dir: Path | None = Path(output_dir) if output_dir else None
        self._download_directory_identities: dict[Path, tuple[int, int]] = {}
        self._proxy_username: str | None = proxy_username
        self._proxy_password: str | None = proxy_password
        self._recovery_marker = uuid.uuid4().hex
        self._active_recovery_markers: set[str] = set()
        # Recovery execution is serialized per interceptor; this tracks markers owned by the
        # encompassing helper call while it retries across pages.
        self._active_recovery_call_markers: set[str] = set()
        self._network_egress_monitor = network_egress_monitor
        self._redirect_hop_authorizer = redirect_hop_authorizer
        self._download_scope = (
            redirect_hop_authorizer.download_scope
            if isinstance(redirect_hop_authorizer, RunScopedRedirectHopAuthorizer)
            else None
        )
        self._cdp_sessions: list[CDPSession] = []
        self._download_urls_by_page: weakref.WeakKeyDictionary[Page, list[str]] = weakref.WeakKeyDictionary()
        self._active_request_interceptors: dict[CDPSession, tuple[Page, Callable[[Page], None]]] = {}
        self._recovery_request_ids: OrderedDict[tuple[CDPSession, str], str] = OrderedDict()
        self._enrolling_pages: list[Page] = []
        self._enabled = False
        self._download_index = 0
        # Track auth attempts per requestId to prevent infinite retry loops
        # when proxy credentials are rejected (407 → ProvideCredentials → 407 → …)
        self._auth_attempts: dict[str, int] = {}
        self._auth_challenge_seen = False
        self._proxy_auth_rejection_seen = False
        # Track URLs already downloaded (dedup between Fetch interception and browser download monitor)
        self._downloaded_urls: set[str] = set()
        self._browser_downloads_by_file: dict[Path, set[str | None]] = {}
        self._numbered_download_names: set[str] = set()
        self._artifact_scope_lock = threading.Lock()
        self._artifact_scope_generation = 0
        self._artifact_scope_valid = True
        # Off outside a Task V3 download block, which turns it on so the model, not the harness, decides on a CSV
        # whose bytes no signature can vouch for.
        self._replay_candidate_mode = False
        # Bumped on every mode change: a replay admitted under one block's mode belongs to that block only.
        self._replay_candidate_epoch = 0
        self._replay_candidates: dict[str, _ReplayCandidate] = {}
        self._browser_download_processing_lock = asyncio.Lock()
        # Serialize CDP download body extraction: at most one capture streams/buffers at a time per
        # interceptor, so concurrent large downloads cannot each write up to the cap and exhaust the
        # worker's ephemeral disk. Bounds in-flight disk use to a single capture (<= the stream cap).
        self._download_extraction_lock = asyncio.Lock()
        self._browser_download_monitor_lock = asyncio.Lock()
        self._browser_download_tasks: set[asyncio.Task[None]] = set()
        self._browser_download_task_event_bytes: dict[asyncio.Task[None], int] = {}
        self._pending_browser_download_event_bytes = 0
        self._browser_download_generation = 0
        self._browser_downloads: dict[int, BrowserDownload] = {}
        # What a blob: or data: address saved, by address and suggested name; its bytes can never change.
        self._fixed_captures: dict[tuple[str, str], _SavedFile | None] = {}
        # What the latest response from an address saved. It answers for one browser event only, because the same
        # address can serve other bytes the next time.
        self._response_captures: dict[str, _SavedFile | None] = {}
        self._accepting_browser_downloads = False
        self._browser_download_listener: Any | None = None
        self._browser_session: CDPSession | None = None
        self._browser_response_capture: BrowserResponseCapture | None = None
        self._response_close_listener: Callable[..., None] | None = None
        self._browser_context: BrowserContext | None = None
        self._page_context: BrowserContext | None = None
        self._page_listener: Any | None = None
        self._page_enable_tasks: set[asyncio.Task[None]] = set()
        self._accepting_pages = False
        self._cdp_handler_tasks: set[asyncio.Task[None]] = set()
        # Bumped when a Fetch handler is scheduled; settle drains these to quiescence (a download capture
        # runs inside one, and a just-scheduled handler may not have created its .crdownload yet) so
        # artifact collection can't finalize before a queued/scheduled capture lands and omit it.
        self._cdp_handler_generation = 0
        self._accepting_cdp_handlers = True
        self._telemetry_browser_session_id: str | None = None
        self._telemetry_provider = "unknown"
        self._reset_download_accounting()

    def _reset_download_accounting(self) -> None:
        self._download_accounting_generation = uuid.uuid4().hex
        self._unsolicited_download_failure_totals: dict[str, int] = {}
        self._discarded_candidate_total = 0
        self._download_attempt_counter = 0
        self._download_request_counter = 0
        self._run_download_file_count = 0
        self._run_download_bytes = 0
        self._captured_download_count = 0
        self._active_download_attempts: dict[int, _DownloadAttempt] = {}
        self._browser_download_attempt: _DownloadAttempt | None = None
        self._active_requested_downloads: dict[int, set[str]] = {}
        self._active_requested_download_key_reasons: dict[int, dict[str, list[str]]] = {}
        self._active_requested_download_unkeyed_failures: dict[int, set[str]] = {}
        self._requested_download_names: dict[int, set[str]] = {}
        self._unsolicited_download_failures: dict[str, int] = {}
        self._artifact_outcome_recorded = False
        self._repeats: list[DownloadRepeat] = []
        # Files whose latest download was seen on one channel only: whether that was a response, and when it began.
        self._unpaired_downloads: dict[str, tuple[bool, float]] = {}

    def begin_requested_download(self) -> int:
        self._download_request_counter += 1
        token = self._download_request_counter
        self._active_requested_downloads[token] = set()
        self._active_requested_download_key_reasons[token] = {}
        self._active_requested_download_unkeyed_failures[token] = set()
        return token

    def finish_requested_download(self, token: int, *, include_failure_keys: bool = False) -> dict[str, Any] | None:
        failures = self._active_requested_downloads.pop(token, set())
        keyed_failures = self._active_requested_download_key_reasons.pop(token, {})
        unkeyed_failures = self._active_requested_download_unkeyed_failures.pop(token, set())
        in_flight = [attempt for attempt in self._active_download_attempts.values() if token in attempt.request_tokens]
        failure_keys = [key for key, reasons in keyed_failures.items() for _ in reasons]
        failure_keys.extend(attempt.failure_key for attempt in in_flight if attempt.failure_key is not None)
        has_unkeyed_failure = bool(unkeyed_failures) or any(attempt.failure_key is None for attempt in in_flight)
        has_in_flight_attempt = bool(in_flight)
        if not failures and not has_in_flight_attempt:
            return None
        if any(reason.endswith("_limit") for reason in failures):
            error: dict[str, Any] = {
                "error_code": BROWSER_DOWNLOAD_LIMIT_EXCEEDED_CODE,
                "reasoning": "The requested browser download exceeded the configured limit.",
                "error_type": "SYSTEM_DEFINED_ERROR",
            }
        else:
            error = {
                "error_code": BROWSER_DOWNLOAD_FAILED_CODE,
                "reasoning": BROWSER_DOWNLOAD_FAILED_REASON,
                "error_type": "SYSTEM_DEFINED_ERROR",
            }
        if include_failure_keys:
            if failure_keys:
                error["_failure_keys"] = sorted(failure_keys)
            if has_unkeyed_failure:
                error["_has_unkeyed_failure"] = True
        return error

    def requested_download_names(self, token: int) -> frozenset[str]:
        """The names in the run of the files that the downloads of this request brought."""
        return frozenset(self._requested_download_names.get(token, ()))

    def _note_requested_file(self, attempt: _DownloadAttempt, save_path: Path) -> None:
        for token in attempt.request_tokens:
            self._requested_download_names.setdefault(token, set()).add(save_path.name)

    def consume_unsolicited_download_error(self) -> dict[str, Any] | None:
        # States only what this call observed: whether the run ends up with a file is unknown here,
        # and the row is persisted for readers that never consult the download count.
        if not self._unsolicited_download_failures:
            return None
        reasons = dict(sorted(self._unsolicited_download_failures.items()))
        self._unsolicited_download_failures.clear()
        failed_count = sum(reasons.values())
        subject = "A browser download" if failed_count == 1 else f"{failed_count} browser downloads"
        return {
            "error_code": BROWSER_DOWNLOAD_PARTIAL_FAILURE_CODE,
            "reasoning": f"{subject} could not be saved.",
            "error_type": "SYSTEM_DEFINED_ERROR",
            "details": {"failed_download_count": failed_count, "reasons": reasons},
        }

    def download_tally(self) -> DownloadTally:
        return DownloadTally(
            generation=self._download_accounting_generation,
            saved=self._captured_download_count,
            unsolicited_failures=dict(self._unsolicited_download_failure_totals),
            pending=self.has_pending_download_activity(),
            discarded_candidates=self._discarded_candidate_total,
            downloading=bool(
                self._browser_download_tasks
                or self._active_download_attempts.keys()
                - {candidate.attempt.number for candidate in self._replay_candidates.values()}
            ),
            repeats=tuple(self._repeats),
        )

    def record_artifact_outcome(
        self,
        *,
        registered_file_count: int,
        outcome: Literal["registered", "partial", "failed", "unknown"],
        error: str | None = None,
        captured_file_count: int | None = None,
    ) -> tuple[Literal["registered", "partial", "failed", "unknown"], str | None]:
        captured_file_count = self._captured_download_count if captured_file_count is None else captured_file_count
        if outcome == "registered" and registered_file_count < captured_file_count:
            outcome = "partial"
            error = error or "artifact_count_mismatch"
        if self._artifact_outcome_recorded:
            return outcome, error
        self._artifact_outcome_recorded = True
        LOG.info(
            "browser.download_artifact_outcome",
            run_id=self.download_scope,
            browser_session_id=self._telemetry_browser_session_id,
            provider=self._telemetry_provider,
            attempt_counter=self._download_attempt_counter,
            captured_file_count=captured_file_count,
            registered_file_count=registered_file_count,
            artifact_outcome=outcome,
            error=error,
            run_file_count=self._run_download_file_count,
            run_download_bytes=self._run_download_bytes,
        )
        return outcome, error

    def _new_download_attempt(
        self,
        content_length: int | None = None,
        *,
        failure_key: str | None = None,
        browser_event_generation: int | None = None,
        response_url: str | None = None,
        browser_download_id: str | None = None,
    ) -> _DownloadAttempt | None:
        self._download_attempt_counter += 1
        request_tokens = tuple(self._active_requested_downloads)
        attempt = _DownloadAttempt(
            number=self._download_attempt_counter,
            intent="requested" if request_tokens else "unsolicited",
            request_tokens=request_tokens,
            failure_key=failure_key,
            browser_event_generation=browser_event_generation,
            response_url=response_url,
            browser_download_id=browser_download_id,
        )
        if self._run_download_file_count >= MAX_DOWNLOAD_FILES_PER_RUN:
            self._record_download_failure(attempt, "file_count_limit", reserved=False)
            return None
        if self._run_download_bytes >= MAX_RUN_DOWNLOAD_BYTES:
            self._record_download_failure(attempt, "run_size_limit", reserved=False)
            return None
        if content_length is not None and content_length > MAX_FILE_SIZE_BYTES:
            self._record_download_failure(attempt, "file_size_limit", reserved=False)
            return None
        if content_length is not None and self._run_download_bytes + content_length > MAX_RUN_DOWNLOAD_BYTES:
            self._record_download_failure(attempt, "run_size_limit", reserved=False)
            return None
        self._run_download_file_count += 1
        self._active_download_attempts[attempt.number] = attempt
        return attempt

    def _reject_download_attempt(self, reason: str) -> None:
        self._download_attempt_counter += 1
        request_tokens = tuple(self._active_requested_downloads)
        self._record_download_failure(
            _DownloadAttempt(
                number=self._download_attempt_counter,
                intent="requested" if request_tokens else "unsolicited",
                request_tokens=request_tokens,
            ),
            reason,
            reserved=False,
        )

    def _reserve_download_bytes(self, attempt: _DownloadAttempt, size: int) -> bool:
        if size > MAX_FILE_SIZE_BYTES:
            self._record_download_failure(attempt, "file_size_limit")
            return False
        if self._run_download_bytes + size > MAX_RUN_DOWNLOAD_BYTES:
            self._record_download_failure(attempt, "run_size_limit")
            return False
        self._run_download_bytes += size
        return True

    def _record_download_saved(
        self, attempt: _DownloadAttempt, save_path: Path | None = None, address: str | None = None
    ) -> None:
        if self._active_download_attempts.get(attempt.number) is not attempt:
            return
        if save_path is not None:
            self._browser_downloads_by_file[save_path] = {attempt.browser_download_id, address}
            self._note_requested_file(attempt, save_path)
        del self._active_download_attempts[attempt.number]
        self._captured_download_count += 1
        self._record_attempt_file(attempt, save_path, new=True)
        self._resolve_download_failure(attempt)
        self._log_download_attempt(attempt, capture_outcome="saved", artifact_outcome="pending", error=None)

    def _resolve_download_failure(self, attempt: _DownloadAttempt) -> None:
        if attempt.intent != "requested" or attempt.failure_key is None:
            return
        resolved_active_failure = False
        for token in attempt.request_tokens:
            keyed_failures = self._active_requested_download_key_reasons.get(token)
            if keyed_failures is None:
                continue
            reasons = keyed_failures.get(attempt.failure_key)
            if reasons and not resolved_active_failure:
                reasons.pop()
                resolved_active_failure = True
                if not reasons:
                    keyed_failures.pop(attempt.failure_key, None)
            failures = self._active_requested_downloads.get(token)
            if failures is not None:
                failures.clear()
                failures.update(self._active_requested_download_unkeyed_failures.get(token, set()))
                failures.update(reason for reasons in keyed_failures.values() for reason in reasons)
        context = skyvern_context.current()
        if not resolved_active_failure and context is not None and context.task_id:
            context.resolve_download_failure(context.task_id, attempt.failure_key)

    def resolve_requested_capture_failure(self, url: str, suggested_filename: str) -> bool:
        """Settle one active requested capture failure for this download after another path saved its file.

        Only ``capture_failed`` is settled: limit, queue and unkeyed failures stay, and a finished request is gone.
        """
        failure_key = _download_failure_key(suggested_filename, url)
        if failure_key is None:
            return False
        for token, keyed_failures in self._active_requested_download_key_reasons.items():
            reasons = keyed_failures.get(failure_key)
            if not reasons or "capture_failed" not in reasons:
                continue
            reasons.remove("capture_failed")
            if not reasons:
                keyed_failures.pop(failure_key, None)
            failures = self._active_requested_downloads.get(token)
            if failures is not None:
                failures.clear()
                failures.update(self._active_requested_download_unkeyed_failures.get(token, set()))
                failures.update(reason for reasons in keyed_failures.values() for reason in reasons)
            return True
        return False

    def _release_download_file_slot(self, attempt: _DownloadAttempt) -> bool:
        if self._active_download_attempts.get(attempt.number) is not attempt:
            return False
        del self._active_download_attempts[attempt.number]
        self._run_download_file_count -= 1
        return True

    def _existing_file_is_identical(
        self,
        save_path: Path,
        data: bytes | bytearray | IO[bytes],
        *,
        content_type: str | None = None,
        claimed_filename: str | None = None,
    ) -> bool:
        """True when a pinned single-link file matches ``data`` and, when claims are supplied, passes the publication type guard.

        Opened O_NOFOLLOW; a symlink, hard link, or size mismatch is rejected before any content read, and
        the read is bounded to ``len(data)`` so an oversized collision can't bypass the size limit —
        matching the confinement ``_publish_confined_temporary_file`` enforces.
        """
        size = len(data) if isinstance(data, (bytes, bytearray)) else os.fstat(data.fileno()).st_size
        expected_identity = self._download_directory_identities.get(save_path.parent)
        if expected_identity is None:
            return False
        try:
            directory_fd = self._open_download_directory(save_path.parent)
        except OSError:
            return False
        try:
            directory_stat = os.fstat(directory_fd)
            if (directory_stat.st_dev, directory_stat.st_ino) != expected_identity:
                return False
            flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
            file_descriptor = os.open(save_path.name, flags, dir_fd=directory_fd)
            try:
                existing = os.fdopen(file_descriptor, "rb")
            except BaseException:
                os.close(file_descriptor)
                raise
            with existing:
                existing_stat = os.fstat(existing.fileno())
                if (
                    not stat.S_ISREG(existing_stat.st_mode)
                    or existing_stat.st_nlink != 1
                    or existing_stat.st_size != size
                ):
                    return False
                if isinstance(data, (bytes, bytearray)):
                    if existing.read(size) != data:
                        return False
                else:
                    data.seek(0)
                    remaining = size
                    while remaining:
                        chunk = data.read(min(STREAM_IO_READ_CHUNK_SIZE, remaining))
                        if not chunk or existing.read(len(chunk)) != chunk:
                            return False
                        remaining -= len(chunk)
                if content_type is None and claimed_filename is None:
                    return True
                validation_filename = save_path.name if claimed_filename is None else claimed_filename
                if not isinstance(data, (bytes, bytearray)) or size >= STREAM_TO_DISK_THRESHOLD_BYTES:
                    return not _streamed_payload_contradicts_claimed_type(
                        existing, content_type or "", validation_filename
                    )
                return not _payload_contradicts_claimed_type(
                    bytes(data), content_type or "", validation_filename, allow_typed_extensionless_html=True
                )
        except OSError:
            return False
        finally:
            os.close(directory_fd)

    def _discard_duplicate_download(self, attempt: _DownloadAttempt, save_path: Path | None = None) -> None:
        """Release the duplicate's file slot with no capture failure; its bytes stay charged to the run budget so identical replays still hit MAX_RUN_DOWNLOAD_BYTES."""
        if self._release_download_file_slot(attempt):
            self._record_attempt_file(attempt, save_path, new=False)
            if save_path is not None:
                self._browser_downloads_by_file.setdefault(save_path, set()).add(attempt.browser_download_id)
                self._note_requested_file(attempt, save_path)
            self._resolve_download_failure(attempt)

    def _record_attempt_file(self, attempt: _DownloadAttempt, save_path: Path | None, *, new: bool) -> None:
        if save_path is None:
            return
        if attempt.browser_event_generation is not None:
            self.record_browser_download_file(attempt.browser_event_generation, save_path.name, new=new)
        elif attempt.response_url is not None:
            self._response_captures[attempt.response_url] = _SavedFile.at(save_path)
            self._count_download(save_path.name, attempt.began, from_response=True, new=new)

    def record_browser_download_file(self, event: int, file: str, *, new: bool) -> None:
        """``file`` in the run's folder holds the bytes of the download that ``event`` began. ``new`` when that download
        wrote the file, not when an identical one was already there."""
        download = self._browser_downloads.get(event)
        if download is not None and download.file != file:
            self._browser_downloads[event] = download._replace(file=file)
            self._count_download(file, download.began, from_response=False, new=new)

    def record_unmatched_repeat(
        self, event: int, files: tuple[str, ...], *, settled: bool, unread: bool = False
    ) -> None:
        """The download that ``event`` began holds the bytes of one of ``files``, and it is not known which. Until it is
        ``settled``, it can also be another document that is still missing, and ``files`` can be empty."""
        if (download := self._browser_downloads.get(event)) is not None:
            name = "" if settled else download.name
            self._repeats.append(
                DownloadRepeat(files, download.began, by_browser=True, settled=settled, unread=unread, name=name)
            )

    def _count_download(self, file: str, began: float, *, from_response: bool, new: bool) -> None:
        if not new:
            other_channel, pair_began = self._unpaired_downloads.pop(file, (from_response, None))
            paired = other_channel != from_response
            if paired:
                self._repeats = [
                    repeat._replace(by_browser=True)
                    if (repeat.files, repeat.began) == ((file,), pair_began)
                    else repeat
                    for repeat in self._repeats
                ]
            repeat = DownloadRepeat((file,), began, not from_response, pair_began if paired else None)
            if self._repeats and self._repeats[-1].began == began and self._repeats[-1].settled:
                # The provider's copy showed that this download repeats a newer file than the one first matched.
                self._repeats[-1] = repeat
            else:
                self._repeats.append(repeat)
            if paired:
                return
        self._unpaired_downloads[file] = (from_response, began)

    def _record_captured_address(self, address: str, event: int | None) -> None:
        """Give a browser event skipped as already captured the file its address saved, while that file is there."""
        captured = self._response_captures.pop(address, None)
        download = self._browser_downloads.get(event) if event is not None else None
        if download is None:
            return
        captured = captured or self._fixed_captures.get((address, download.name))
        if captured is not None and captured.path.parent == self._output_dir and captured.is_unchanged():
            self.record_browser_download_file(download.event, captured.path.name, new=False)

    def publish_download_bytes(
        self,
        data: bytes | bytearray,
        suggested_filename: str,
        content_type: str = "",
    ) -> Path | None:
        """Admit and atomically publish bytes captured outside the CDP response handlers."""
        attempt = self._new_download_attempt(
            len(data),
            failure_key=_download_failure_key(suggested_filename, content_digest=hashlib.sha256(data).hexdigest()),
        )
        if attempt is None:
            return None
        if self._output_dir is None or not self._reserve_download_bytes(attempt, len(data)):
            if self._output_dir is None:
                self._record_download_failure(attempt, "capture_failed")
            return None
        try:
            save_path, filename = self._resolve_save_path(suggested_filename, content_type, data=data)
            scope_active = self._artifact_scope_is_active(self._artifact_scope_generation)
            claimed_filename = filename if suggested_filename else ""
            if scope_active and self._existing_file_is_identical(
                save_path,
                data,
                content_type=content_type,
                claimed_filename=claimed_filename,
            ):
                self._discard_duplicate_download(attempt, save_path)
                LOG.info(
                    "CDP download deduplicated; identical file already saved",
                    save_path_fp=diagnostic_fingerprint(str(save_path)),
                    size=len(data),
                )
                return save_path
            self._atomically_write_bytes(
                save_path,
                data,
                self._artifact_scope_generation,
                content_type,
                claimed_filename=claimed_filename,
            )
        except (OSError, ValueError, _DownloadScopeInvalidated):
            self._record_download_failure(attempt, "capture_failed")
            return None
        self._record_download_saved(attempt, save_path)
        return save_path

    def _record_download_failure(
        self, attempt: _DownloadAttempt, reason: str, *, reserved: bool = True, discarded_candidate: bool = False
    ) -> None:
        if reserved and not self._release_download_file_slot(attempt):
            return
        if attempt.request_tokens:
            for token in attempt.request_tokens:
                failures = self._active_requested_downloads.get(token)
                if failures is not None:
                    failures.add(reason)
                    if attempt.failure_key is None:
                        self._active_requested_download_unkeyed_failures.setdefault(token, set()).add(reason)
                    else:
                        self._active_requested_download_key_reasons.setdefault(token, {}).setdefault(
                            attempt.failure_key, []
                        ).append(reason)
        else:
            self._unsolicited_download_failures[reason] = self._unsolicited_download_failures.get(reason, 0) + 1
            self._unsolicited_download_failure_totals[reason] = (
                self._unsolicited_download_failure_totals.get(reason, 0) + 1
            )
            self._discarded_candidate_total += int(discarded_candidate)
        self._log_download_attempt(
            attempt,
            capture_outcome="failed",
            artifact_outcome="not_created",
            error=reason,
        )

    def _log_download_attempt(
        self,
        attempt: _DownloadAttempt,
        *,
        capture_outcome: Literal["saved", "failed"],
        artifact_outcome: Literal["pending", "not_created"],
        error: str | None,
    ) -> None:
        LOG.info(
            "browser.download_attempt_outcome",
            run_id=self.download_scope,
            browser_session_id=self._telemetry_browser_session_id,
            provider=self._telemetry_provider,
            attempt=attempt.number,
            attempt_counter=self._download_attempt_counter,
            intent=attempt.intent,
            capture_outcome=capture_outcome,
            artifact_outcome=artifact_outcome,
            error=error,
            run_file_count=self._run_download_file_count,
            run_download_bytes=self._run_download_bytes,
        )

    def set_download_dir(self, download_dir: str) -> None:
        """Set or update the download directory. Can be called after init when run_id becomes available.

        On a genuine directory change (persistent/adopted reuse across runs), drop ``_downloaded_urls``:
        each entry names a file already written into the prior dir, so keeping it would skip an
        identical download in the new run's dir and leave its artifact missing (SKY-12769). A same-dir
        rebind keeps the set for idempotency. Synchronous by contract, so the clear needs no lock.
        """
        new_output_dir = Path(download_dir)
        dir_changed = self._output_dir is not None and self._output_dir != new_output_dir
        self._output_dir = new_output_dir
        # Clear on the logical scope change, before mkdir: a failing mkdir must not leave the new
        # scope carrying the prior run's identities, where a same-dir retry (dir_changed=False)
        # would never clear them.
        if dir_changed:
            self._forget_captured_addresses()
            self._reset_download_accounting()
        self._output_dir.mkdir(parents=True, exist_ok=True)
        self._remember_download_directory(self._output_dir)
        LOG.info("CDP download interceptor download dir set", download_dir=download_dir, dir_changed=dir_changed)

    @property
    def proxy_auth_credentials(self) -> tuple[str, str] | None:
        """Credentials already entrusted to this context's request-stage CDP owner."""
        if self._proxy_username and self._proxy_password:
            return self._proxy_username, self._proxy_password
        return None

    def consume_navigation_auth_challenges(self) -> tuple[bool, bool]:
        challenges = (self._proxy_auth_rejection_seen, self._auth_challenge_seen)
        self._proxy_auth_rejection_seen = False
        self._auth_challenge_seen = False
        return challenges

    def rebind_download_scope(
        self,
        *,
        download_dir: str,
        redirect_hop_authorizer: RedirectHopAuthorizer[GuardedFileFetchHopResult],
    ) -> None:
        """Rotate a persistent interceptor's directory and redirect-hop authority as one scope."""
        self._cancel_response_captures()
        # Held bytes belong to the run being replaced and never outlive it.
        self._discard_replay_candidates()
        new_output_dir = Path(download_dir)
        new_output_dir.mkdir(parents=True, exist_ok=True)
        self._remember_download_directory(new_output_dir)
        dir_changed = self._output_dir is not None and self._output_dir != new_output_dir
        with self._artifact_scope_lock:
            self._output_dir, self._redirect_hop_authorizer = new_output_dir, redirect_hop_authorizer
            self._download_scope = (
                redirect_hop_authorizer.download_scope
                if isinstance(redirect_hop_authorizer, RunScopedRedirectHopAuthorizer)
                else None
            )
            self._artifact_scope_generation += 1
            self._artifact_scope_valid = True
            self._recovery_marker = uuid.uuid4().hex
            if dir_changed:
                self._forget_captured_addresses()
            self._reset_download_accounting()
            if self._browser_session is not None and self._browser_download_listener is not None:
                self._accepting_browser_downloads = True
        LOG.info("CDP download interceptor scope rebound", download_dir=download_dir, dir_changed=dir_changed)

    def invalidate_download_scope(self) -> None:
        """Revoke run authority after an interrupted/failed persistent-session rebind."""
        self._discard_replay_candidates()
        with self._artifact_scope_lock:
            self._redirect_hop_authorizer = deny_unenrolled_redirect_hop
            self._download_scope = None
            self._artifact_scope_generation += 1
            self._artifact_scope_valid = False
            self._accepting_browser_downloads = False
        for task in tuple(self._browser_download_tasks):
            task.cancel()
        self._cancel_response_captures()
        LOG.warning("CDP download interceptor run scope invalidated")

    def _forget_captured_addresses(self) -> None:
        self._downloaded_urls.clear()
        self._browser_downloads.clear()
        self._fixed_captures.clear()
        self._response_captures.clear()
        self._browser_downloads_by_file.clear()
        self._numbered_download_names.clear()

    def _cancel_response_captures(self) -> None:
        capture = self._browser_response_capture
        if capture is None:
            return
        capture.fence_pending_downloads()
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        for task, request_id in tuple(capture.handlers.items()):
            # A task cancelled before its first instruction cannot release its paused response.
            if task is not current and request_id in capture.started_requests:
                task.cancel()

    def set_replay_candidate_mode(self, enabled: bool) -> bool:
        """Returns whether this call changed the mode. Ending a hold keeps what it held: a candidate is discarded only
        by a model's verdict or when its run scope ends."""
        changed = enabled != self._replay_candidate_mode
        if changed:
            self._replay_candidate_epoch += 1
        self._replay_candidate_mode = enabled
        return changed

    def _discard_replay_candidates(self) -> None:
        for handle in list(self._replay_candidates):
            self._discard_replay_candidate(handle)

    def _current_candidate_epoch(self) -> int:
        # Stamped even while no block holds candidates, so a replay admitted then is known to be outside any hold.
        return self._replay_candidate_epoch

    def replay_candidates(self) -> dict[str, str]:
        """Held candidates' fact lines by handle; one whose run scope ended is discarded here."""
        for handle, candidate in list(self._replay_candidates.items()):
            if not self._artifact_scope_is_active(candidate.scope_generation) or (
                candidate.admission is not None and not candidate.admission.is_active()
            ):
                self._discard_replay_candidate(handle)
        return {
            handle: _replay_candidate_facts(
                handle,
                candidate.observations,
                _replay_candidate_admission(candidate.admitted_epoch, self._replay_candidate_epoch),
            )
            for handle, candidate in self._replay_candidates.items()
        }

    def resolve_replay_candidates(self, accepted: frozenset[str]) -> list[str]:
        """Save the accepted candidates' original bytes and discard every other held candidate; returns those saved.
        An accepted candidate whose write failed stays held, so the selection can be retried."""
        saved: list[str] = []
        for handle in list(self._replay_candidates):
            outcome = self._publish_replay_candidate(handle) if handle in accepted else "discard"
            if outcome == "saved":
                saved.append(handle)
            elif outcome == "discard":
                self._discard_replay_candidate(handle, unselected=handle not in accepted)
        return saved

    def _discard_replay_candidate(self, handle: str, *, unselected: bool = False) -> None:
        candidate = self._replay_candidates.pop(handle)
        self._record_download_failure(candidate.attempt, "capture_failed", discarded_candidate=unselected)
        if candidate.admission is not None:
            self._schedule_cdp_handler(candidate.admission.release())

    def _publish_replay_candidate(self, handle: str) -> Literal["saved", "failed", "discard"]:
        candidate = self._replay_candidates[handle]
        if not self._artifact_scope_is_active(candidate.scope_generation) or (
            candidate.admission is not None and not candidate.admission.is_active()
        ):
            return "discard"
        save_path, filename = self._resolve_save_path(candidate.filename, candidate.content_type, data=candidate.data)
        if self._existing_file_is_identical(
            save_path,
            candidate.data,
            content_type=candidate.content_type,
            claimed_filename=filename if candidate.filename else "",
        ):
            del self._replay_candidates[handle]
            self._discard_duplicate_download(candidate.attempt, save_path)
            if candidate.admission is not None:
                self._schedule_cdp_handler(candidate.admission.release())
            return "saved"
        try:
            self._atomically_write_bytes(
                save_path,
                candidate.data,
                candidate.scope_generation,
                candidate.content_type,
                claimed_filename=filename if candidate.filename else "",
                admission=candidate.admission,
            )
        except _DownloadScopeInvalidated:
            return "discard"
        except (OSError, ValueError) as exc:
            # Type only: a filesystem error names the candidate's private filename.
            LOG.warning(
                "CDP download selected replay candidate could not be saved",
                handle=handle,
                error_type=type(exc).__name__,
            )
            return "failed"
        del self._replay_candidates[handle]
        LOG.info(
            "CDP download saved (selected replay candidate)",
            filename_fp=diagnostic_fingerprint(filename),
            size=len(candidate.data),
            save_path_fp=diagnostic_fingerprint(str(save_path)),
            download_index=self._download_index,
            method="guarded_http",
        )
        self._record_download_saved(candidate.attempt, save_path)
        if candidate.admission is not None:
            self._schedule_cdp_handler(candidate.admission.release())
        return "saved"

    def _artifact_scope_is_active(self, generation: int) -> bool:
        return self._artifact_scope_valid and generation == self._artifact_scope_generation

    @property
    def artifact_scope_generation(self) -> int:
        """The run scope downloads are bound to now; a rebind or invalidation moves it on."""
        return self._artifact_scope_generation

    def artifact_scope_is_active(self, generation: int) -> bool:
        return self._artifact_scope_is_active(generation)

    def _register_recovery_marker(self, marker: str) -> bool:
        if marker in self._active_recovery_markers:
            return True
        if len(self._active_recovery_markers) >= self._MAX_ACTIVE_RECOVERY_MARKERS:
            LOG.warning("Recovery marker capacity exhausted; denying new recovery")
            return False
        self._active_recovery_markers.add(marker)
        return True

    def _register_recovery_request(self, session: CDPSession, request_id: str, marker: str) -> bool:
        key = (session, request_id)
        if key in self._recovery_request_ids:
            return self._recovery_request_ids[key] == marker
        if len(self._recovery_request_ids) >= self._MAX_RECOVERY_REQUEST_IDS:
            LOG.warning("Recovery request capacity exhausted; denying new recovery")
            return False
        self._recovery_request_ids[key] = marker
        return True

    def _discard_recovery_request(self, session: CDPSession, request_id: str) -> None:
        marker = self._recovery_request_ids.pop((session, request_id), None)
        if (
            marker is not None
            and marker not in self._recovery_request_ids.values()
            and marker not in self._active_recovery_call_markers
        ):
            self._active_recovery_markers.discard(marker)

    def _discard_unowned_recovery_marker(self, marker: str) -> None:
        """Release a marker that was never associated with a paused request."""
        if marker not in self._recovery_request_ids.values() and marker not in self._active_recovery_call_markers:
            self._active_recovery_markers.discard(marker)

    def _drop_session_recovery_state(self, session: CDPSession) -> None:
        for key in [k for k in self._recovery_request_ids if k[0] is session]:
            self._recovery_request_ids.pop(key)
        for marker in tuple(self._active_recovery_markers):
            if marker not in self._recovery_request_ids.values() and marker not in self._active_recovery_call_markers:
                self._active_recovery_markers.discard(marker)

    @property
    def download_scope(self) -> str | None:
        """Return the currently enrolled run scope for ownership-bound consumers."""
        with self._artifact_scope_lock:
            return self._download_scope

    def is_monitoring_browser_downloads(self) -> bool:
        """True while the monitor owns the context's setDownloadBehavior binding (no downloadPath, eventsEnabled,
        saving over HTTP), so re-sending allow/downloadPath would disable it on remote CDP."""
        return self._browser_session is not None

    def download_urls_for_page(self, page: Page) -> list[str]:
        return list(self._download_urls_by_page.get(page, ()))

    def has_pending_download_activity(self) -> bool:
        """True while a browser-download or CDP Fetch handler is scheduled or in flight. A file this
        interceptor writes next cannot be tied to a later action's own click while any is outstanding."""
        return bool(
            self._browser_download_tasks or self._cdp_handler_tasks or self._pending_browser_download_event_bytes
        )

    async def prove_pre_action_download_quiescence(self) -> bool:
        """Bounded pre-action quiescence gate for the v4 false-click lifecycle. Always admit one
        ``BROWSER_DOWNLOAD_EVENT_ADMISSION_GRACE_SECONDS`` window -- admitting an older browser-download/CDP
        event in flight when the sets read empty -- then return True only when nothing is scheduled or in
        flight, never draining a capture to its deadline (caller fails open)."""
        await asyncio.sleep(BROWSER_DOWNLOAD_EVENT_ADMISSION_GRACE_SECONDS)
        return not self.has_pending_download_activity()

    def _resolve_save_path(
        self, filename: str = "", content_type: str = "", data: bytes | bytearray | None = None
    ) -> tuple[Path, str]:
        """Return the save path and the validated filename, numbering the path when other bytes occupy it."""
        assert self._output_dir is not None
        self._output_dir.mkdir(parents=True, exist_ok=True)
        self._remember_download_directory(self._output_dir)

        self._download_index += 1
        filename = _validated_download_basename(filename, content_type)
        if not filename:
            filename = f"download_{uuid.uuid4().hex[:8]}{_download_extension_for_content_type(content_type)}"

        # download_suffix is NOT applied here: this runs inside CDP callbacks that don't carry the
        # step's SkyvernContext, so the suffix could be stale. Run-dir files are renamed to
        # download_suffix by _finalize_downloaded_files_for_task instead.
        save_path = self._output_dir / filename
        if save_path.exists():
            LOG.warning(
                "Download filename collision detected",
                filename_fp=diagnostic_fingerprint(filename),
                save_path_fp=diagnostic_fingerprint(str(save_path)),
            )
        if data is not None:
            save_path = self._free_save_path(save_path, data)

        return save_path, filename

    def _free_save_path(self, save_path: Path, data: bytes | bytearray | IO[bytes]) -> Path:
        free_path = save_path
        for name in download_name_candidates(save_path.name):
            free_path = save_path.with_name(name)
            if not self._holds_other_content(free_path, data):
                break
        if free_path != save_path:
            self._numbered_download_names.add(free_path.name)
        return free_path

    def _holds_other_content(self, path: Path, data: bytes | bytearray | IO[bytes]) -> bool:
        try:
            entry = path.lstat()
        except OSError:
            return False
        return stat.S_ISREG(entry.st_mode) and entry.st_nlink == 1 and not self._existing_file_is_identical(path, data)

    def saved_browser_download(self, download_id: str) -> Path | None:
        """The file saved for the browser download with this id, or for this blob or data address."""
        return next((path for path, ids in self._browser_downloads_by_file.items() if download_id in ids), None)

    def _record_repeated_address(self, address: str, download_id: str | None) -> None:
        saved = self.saved_browser_download(address)
        if saved is not None:
            self._browser_downloads_by_file[saved].add(download_id)

    @property
    def numbered_download_names(self) -> frozenset[str]:
        """The names this run's files got because the website's name was taken."""
        return frozenset(self._numbered_download_names)

    async def enable_for_page(self, page: Page) -> None:
        """Create a CDP session for the given page and enable Fetch interception.

        When proxy credentials are configured, also enables Fetch.authRequired handling
        at the page level — matching Playwright's internal approach (CRNetworkManager).
        Playwright uses Request-stage interception with handleAuthRequests to receive
        proxy 407 challenges via Fetch.authRequired.
        """
        if any(candidate is page for candidate in self._enrolling_pages) or any(
            registered_page is page for registered_page, _ in self._active_request_interceptors.values()
        ):
            raise RuntimeError("CDP interception is already active or enrolling for this page")
        self._enrolling_pages.append(page)
        try:
            await self._enable_for_page(page)
        finally:
            self._enrolling_pages = [candidate for candidate in self._enrolling_pages if candidate is not page]

    async def _enable_for_page(self, page: Page) -> None:
        self._accepting_cdp_handlers = True
        cdp_session = await page.context.new_cdp_session(page)
        cdp_session.on("Fetch.requestPaused", lambda event: self._on_request_paused(event, cdp_session))

        has_proxy_auth = bool(self._proxy_username and self._proxy_password)

        if has_proxy_auth:
            cdp_session.on("Fetch.authRequired", lambda event: self._on_auth_required(event, cdp_session))

        # Request-stage interception is the last boundary before browser credentials go on the
        # wire. It is mandatory even without proxy auth; the active request must consume the
        # monitor's exact one-shot slot before Fetch.continueRequest can dispatch it.
        patterns: list[dict[str, str]] = [
            {"requestStage": "Response"},
            {"urlPattern": "*", "requestStage": "Request"},
        ]

        try:
            await cdp_session.send(
                "Fetch.enable",
                {
                    "patterns": patterns,
                    "handleAuthRequests": has_proxy_auth,
                },
            )
            self._network_egress_monitor.register_active_request_interceptor(page=page, owner=self)

            def close_listener(closed_page: Page) -> None:
                # This listener is bound to `page`, so a close event carrying any other page means
                # the registration is misrouted and the monitor can no longer be trusted to describe
                # this page's egress. Normal self-close takes the plain unregister path.
                if closed_page is not page:
                    self._network_egress_monitor.invalidate()
                self._unregister_active_request_interceptor(cdp_session)

            self._active_request_interceptors[cdp_session] = (page, close_listener)
            if page.is_closed() is True:
                raise RuntimeError("page closed during interceptor registration")
            page.on("close", close_listener)
        except BaseException:
            self._accepting_cdp_handlers = False
            if cdp_session in self._active_request_interceptors:
                self._unregister_active_request_interceptor(cdp_session)
            self._network_egress_monitor.invalidate()
            try:
                await cdp_session.send("Fetch.disable")
            except Exception:
                pass
            raise
        self._cdp_sessions.append(cdp_session)
        self._enabled = True
        LOG.info(
            "CDP Fetch interception enabled for page",
            page_url=page.url,
            session_count=len(self._cdp_sessions),
            output_dir=str(self._output_dir),
            proxy_auth_enabled=has_proxy_auth,
        )

    def _unregister_active_request_interceptor(self, cdp_session: CDPSession) -> None:
        registration = self._active_request_interceptors.pop(cdp_session, None)
        self._drop_session_recovery_state(cdp_session)
        if registration is None:
            return
        page, close_listener = registration
        try:
            page.remove_listener("close", close_listener)
        except Exception:
            pass
        try:
            self._network_egress_monitor.unregister_active_request_interceptor(page=page, owner=self)
        except Exception as error:
            self._network_egress_monitor.invalidate()
            LOG.error("Failed to unregister active request interceptor", error_type=type(error).__name__)

    async def enable_browser_download_monitor(
        self,
        browser: Browser,
        browser_context: BrowserContext,
        *,
        native_download_behavior: Literal["deny", "default"] = "deny",
    ) -> None:
        """Monitor browser-initiated downloads and save them directly via HTTP.

        Many sites trigger downloads via mechanisms that bypass CDP Fetch
        (e.g., new tab for signed URL, <a download>, blob URLs). The browser's
        download manager handles these directly — no page-level network request occurs.

        This method uses Browser-level CDP events to detect such downloads,
        then downloads the file directly via HTTP using the BrowserContext's
        APIRequestContext (which shares cookies and outlives individual pages).
        """
        async with self._browser_download_monitor_lock:
            if self._browser_session is not None:
                LOG.warning("Browser download monitor already enabled, skipping")
                return

            browser_session = await browser.new_browser_cdp_session()
            try:
                # Deny browser-native downloads — we download files ourselves via HTTP.
                # Using "deny" instead of "allowAndName" avoids needing a downloadPath, which is
                # critical for remote CDP browsers: downloadPath is interpreted on the browser's
                # filesystem, not the client's, so a local tempdir path would be invalid.
                # Browser.downloadWillBegin events still fire with eventsEnabled=True, giving us
                # the URL to download directly. A provider that keeps its own copy of native saves
                # asks for "default" instead, which also sends no downloadPath.
                await set_browser_download_behavior(browser_session, native_download_behavior)
            except BaseException:
                try:
                    await browser_session.detach()
                except Exception:
                    pass
                raise

            def download_listener(event: dict[str, Any]) -> None:
                self._schedule_browser_download_handler(event)

            browser_session.on(BROWSER_DOWNLOAD_WILL_BEGIN, download_listener)
            self._browser_session = browser_session
            self._browser_context = browser_context
            self._browser_download_listener = download_listener
            self._accepting_browser_downloads = True
            LOG.info("Browser download monitor enabled")

    async def enable_browser_response_capture(
        self,
        browser: Browser,
        browser_context: BrowserContext,
        *,
        resource_types: Sequence[str] | None = None,
    ) -> None:
        """Pause responses browser-wide to save downloads. ``resource_types`` narrows the pause to those CDP resource
        types (for example navigations only) where each pause is a slow round trip."""
        if self._browser_response_capture is not None or self._page_context is not browser_context:
            raise RuntimeError("Browser response capture requires an exclusively bound context")
        session = await browser.new_browser_cdp_session()
        capture = BrowserResponseCapture(browser, browser_context, session, self._artifact_scope_lock)
        try:
            await capture.enroll()
            self._browser_response_capture = capture

            def closed(*_: object) -> None:
                capture.close()
                self.invalidate_download_scope()

            self._response_close_listener = closed
            browser_context.on("close", closed)
            browser.on("disconnected", closed)

            def paused(event: dict[str, Any]) -> None:
                headers = _parse_headers(event.get("responseHeaders", []))
                status = event.get("responseStatusCode")
                if isinstance(status, int) and self._captures_browser_response(
                    headers, status, event.get("resourceType", "")
                ):
                    with self._artifact_scope_lock:
                        capture.pending_downloads[event["requestId"]] = capture.download_key(event)
                task = self._schedule_cdp_handler(
                    self._handle_browser_response(event, capture, self._artifact_scope_generation)
                )
                if task is not None and event["requestId"] in capture.pending_downloads:
                    capture.handlers[task] = event["requestId"]
                    task.add_done_callback(lambda done: capture.handlers.pop(done, None))

            session.on("Fetch.requestPaused", paused)
            patterns: list[dict[str, str]] = (
                [{"requestStage": "Response"}]
                if resource_types is None
                else [{"requestStage": "Response", "resourceType": t} for t in resource_types]
            )
            await session.send("Fetch.enable", {"patterns": patterns, "handleAuthRequests": False})
            LOG.info("Browser response capture enabled")
        except BaseException:
            capture.close()
            self.invalidate_download_scope()
            if self._response_close_listener is not None:
                browser_context.remove_listener("close", self._response_close_listener)
                browser.remove_listener("disconnected", self._response_close_listener)
                self._response_close_listener = None
            await session.detach()
            raise

    async def _handle_browser_response(
        self, event: dict[str, Any], capture: BrowserResponseCapture, generation: int
    ) -> None:
        admission: BrowserResponseAdmission | None = None
        request_id = event["requestId"]
        capture.started_requests.add(request_id)
        key = capture.download_key(event)
        try:
            headers = _parse_headers(event.get("responseHeaders", []))
            status = event.get("responseStatusCode")
            if isinstance(status, int) and self._captures_browser_response(
                headers, status, event.get("resourceType", "")
            ):
                admission = await capture.admit(
                    event.get("frameId"), lambda: self._browser_response_scope_is_active(capture, generation)
                )
                if admission is not None and admission.is_active():
                    with self._artifact_scope_lock:
                        capture.blocked_downloads.discard(key)
                    await self._handle_download(
                        capture.session,
                        request_id,
                        event.get("request", {}).get("url", ""),
                        headers,
                        status,
                        event.get("responseHeaders", []),
                        generation,
                        admission,
                    )
                    if not admission.is_active():
                        capture.fence_download(key)
                    return
                capture.fence_download(key)
            await self._continue_response(capture.session, request_id)
        except asyncio.CancelledError:
            capture.fence_download(key)
            if admission is not None and admission.stream_taken:
                await self._fail_request(capture.session, request_id, error_reason="Aborted")
            else:
                try:
                    # The cancelled handler needs a fresh task to issue and own its cleanup call.
                    await asyncio.wait_for(
                        asyncio.create_task(
                            cancellable_driver_call(lambda: self._continue_response(capture.session, request_id))
                        ),
                        timeout=CDP_SESSION_DETACH_TIMEOUT_SECONDS,
                    )
                except TimeoutError:
                    LOG.warning("Browser response continuation timed out during cancellation")
            raise
        except Exception:
            capture.fence_download(key)
            if admission is not None and admission.stream_taken:
                await self._fail_request(capture.session, request_id)
            else:
                await self._continue_response(capture.session, request_id)
        finally:
            with self._artifact_scope_lock:
                capture.pending_downloads.pop(request_id, None)
            capture.started_requests.discard(request_id)
            if admission is not None:
                await admission.release()

    def _browser_response_scope_is_active(self, capture: BrowserResponseCapture, generation: int) -> bool:
        return (
            self._browser_response_capture is capture
            and self._page_context is capture.context
            and getattr(capture.context, "_skyvern_cdp_download_interceptor", None) is self
            and self._artifact_scope_is_active(generation)
        )

    @property
    def browser_download_event_count(self) -> int:
        return self._browser_download_generation

    def browser_downloads_since(self, event: int) -> tuple[BrowserDownload, ...]:
        """The downloads the browser began after ``event``, oldest first."""
        return tuple(download for number, download in self._browser_downloads.items() if number > event)

    async def bind_to_context(
        self,
        browser_context: BrowserContext,
        *,
        enable_page_interception: bool = True,
    ) -> None:
        """Bind ownership to a context, optionally enrolling page-level Fetch.

        Adopted persistent sessions use ownership-only mode: this keeps browser-download recovery
        and run-scope rebind available without displacing the browser's provider-owned proxy auth.
        """
        bind_lock = getattr(browser_context, "_skyvern_cdp_download_interceptor_bind_lock", None)
        if not isinstance(bind_lock, asyncio.Lock):
            bind_lock = asyncio.Lock()
            browser_context._skyvern_cdp_download_interceptor_bind_lock = bind_lock  # type: ignore[attr-defined]

        async with bind_lock:
            existing: CDPDownloadInterceptor | None = getattr(
                browser_context, "_skyvern_cdp_download_interceptor", None
            )
            if existing is self and self._page_context is browser_context:
                current_page_interception = self._page_listener is not None
                if current_page_interception == enable_page_interception:
                    return
                raise RuntimeError("CDP download interceptor binding mode cannot change in place")
            if existing is not None and existing is not self:
                try:
                    await self._disable_for_rebind(existing)
                except BaseException:
                    await self._disable_after_failed_bind()
                    raise

            self._page_context = browser_context
            if enable_page_interception:

                def page_listener(page: Page) -> None:
                    if not self._accepting_pages:
                        return
                    task = asyncio.create_task(self.enable_for_page(page))
                    self._page_enable_tasks.add(task)
                    task.add_done_callback(self._page_enable_done)

                self._page_listener = page_listener
                self._accepting_pages = True
                browser_context.on("page", page_listener)
            else:
                self._page_listener = None
                self._accepting_pages = False
            browser_context._skyvern_cdp_download_interceptor = self  # type: ignore[attr-defined]

    async def _disable_for_rebind(self, existing: CDPDownloadInterceptor) -> None:
        task = asyncio.create_task(existing.disable())
        try:
            done, _ = await asyncio.wait({task}, timeout=BROWSER_INTERCEPTOR_DISABLE_TIMEOUT)
        except BaseException:
            task.cancel()
            _own_detached_disable(task)
            raise
        if task in done:
            await task
            return
        LOG.warning(
            "Previous CDP download interceptor disable exceeded rebind budget",
            timeout=BROWSER_INTERCEPTOR_DISABLE_TIMEOUT,
        )
        task.cancel()
        _own_detached_disable(task)
        raise TimeoutError("Previous CDP download interceptor teardown did not complete")

    async def _disable_after_failed_bind(self) -> None:
        """Tear down a pre-enabled replacement before exposing a rebind failure."""
        task = asyncio.create_task(self.disable())
        try:
            done, _ = await asyncio.wait({task}, timeout=BROWSER_INTERCEPTOR_DISABLE_TIMEOUT)
        except BaseException:
            task.cancel()
            _own_detached_task(task, event="Replacement CDP download interceptor disable failed after detach")
            raise
        if task in done:
            try:
                await task
            except Exception as error:
                LOG.warning("Replacement CDP download interceptor disable failed", error_type=type(error).__name__)
            return
        LOG.warning(
            "Replacement CDP download interceptor disable exceeded rebind budget; detaching",
            timeout=BROWSER_INTERCEPTOR_DISABLE_TIMEOUT,
        )
        task.cancel()
        _own_detached_task(task, event="Replacement CDP download interceptor disable failed after detach")

    def _page_enable_done(self, task: asyncio.Task[None]) -> None:
        self._page_enable_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            LOG.warning("Failed to enable CDP interception for page", error_type=type(error).__name__)

    def _cdp_handler_done(self, task: asyncio.Task[None]) -> None:
        self._cdp_handler_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            LOG.warning("CDP interception handler failed", error_type=type(error).__name__)

    def _browser_download_done(self, task: asyncio.Task[None]) -> None:
        event_bytes = self._browser_download_task_event_bytes.pop(task, 0)
        self._pending_browser_download_event_bytes = max(
            0,
            self._pending_browser_download_event_bytes - event_bytes,
        )
        self._browser_download_tasks.discard(task)
        if task.cancelled():
            return
        error = task.exception()
        if error is not None:
            LOG.warning("Browser download handler failed", error_type=type(error).__name__)

    @staticmethod
    async def _drain_tasks(tasks: set[asyncio.Task[None]]) -> None:
        snapshot = tuple(tasks)
        if not snapshot:
            return
        try:
            await asyncio.wait(snapshot)
        except BaseException:
            for task in snapshot:
                task.cancel()
            await asyncio.gather(*snapshot, return_exceptions=True)
            raise

    @staticmethod
    async def _detach_sessions(
        sessions: tuple[CDPSession, ...], *, phase: str, join: bool = False
    ) -> asyncio.CancelledError | None:
        """Detach every session without letting one stalled target block later teardown."""
        tasks = tuple(asyncio.create_task(session.detach()) for session in sessions)
        if not tasks:
            return None
        if join:
            return await CDPDownloadInterceptor._join_session_detaches(tasks)
        try:
            done, pending = await asyncio.wait(tasks, timeout=CDP_SESSION_DETACH_TIMEOUT_SECONDS)
        except asyncio.CancelledError as caught_cancellation:
            for task in tasks:
                if task.done():
                    if not task.cancelled():
                        task.exception()
                    continue
                task.cancel()
                _own_detached_task(
                    task,
                    event="CDP download interceptor teardown phase failed after detach",
                    phase=phase,
                )
            return caught_cancellation

        if pending:
            LOG.warning(
                "CDP download interceptor teardown phase exceeded its budget; detaching",
                phase=phase,
                timeout=CDP_SESSION_DETACH_TIMEOUT_SECONDS,
            )
            for task in pending:
                task.cancel()
                _own_detached_task(
                    task,
                    event="CDP download interceptor teardown phase failed after detach",
                    phase=phase,
                )

        detach_cancellation: asyncio.CancelledError | None = None
        for task in done:
            if task.cancelled():
                detach_cancellation = detach_cancellation or asyncio.CancelledError()
            else:
                task.exception()  # Detach failures are best-effort, but must be retrieved.
        return detach_cancellation

    @staticmethod
    async def _join_session_detaches(tasks: tuple[asyncio.Task[None], ...]) -> asyncio.CancelledError | None:
        cancellation: asyncio.CancelledError | None = None
        timed_out = False
        try:
            _, pending = await asyncio.wait(tasks, timeout=CDP_SESSION_DETACH_TIMEOUT_SECONDS)
            timed_out = bool(pending)
        except asyncio.CancelledError as caught:
            cancellation = caught
            pending = {task for task in tasks if not task.done()}
        for task in pending:
            task.cancel()
        while pending:
            try:
                _, pending = await asyncio.wait(pending)
            except asyncio.CancelledError as caught:
                cancellation = cancellation or caught
        failure: BaseException | None = None
        for task in tasks:
            if task.cancelled():
                if not timed_out:
                    cancellation = cancellation or asyncio.CancelledError()
            else:
                error = task.exception()
                failure = failure or error
        if timed_out:
            raise TimeoutError("Browser interceptor detach did not acknowledge")
        if cancellation is not None:
            return cancellation
        if failure is not None:
            raise failure
        return None

    async def _handle_browser_download(self, event: dict[str, Any]) -> None:
        artifact_scope_generation = event.get(_ARTIFACT_SCOPE_GENERATION_EVENT_KEY)
        if not isinstance(artifact_scope_generation, int):
            artifact_scope_generation = self._artifact_scope_generation
        async with self._browser_download_processing_lock:
            capture = self._browser_response_capture
            admission = None
            try:
                if capture is not None:
                    if capture.blocks_recovery(event):
                        return
                    admission = await capture.admit(
                        event.get("frameId"),
                        lambda: (
                            self._browser_response_scope_is_active(capture, artifact_scope_generation)
                            and not capture.blocks_recovery(event)
                        ),
                    )
                    if admission is None or not admission.is_active() or capture.blocks_recovery(event):
                        return
                if admission is None:
                    await self._handle_browser_download_serialized(event, artifact_scope_generation)
                else:
                    await self._handle_browser_download_serialized(event, artifact_scope_generation, admission)
            finally:
                if admission is not None and not any(
                    candidate.admission is admission for candidate in self._replay_candidates.values()
                ):
                    await admission.release()

    @staticmethod
    def _check_response_admission(admission: BrowserResponseAdmission | None) -> None:
        if admission is not None and not admission.is_active():
            raise _DownloadScopeInvalidated

    async def _handle_browser_download_serialized(
        self,
        event: dict[str, Any],
        artifact_scope_generation: int,
        admission: BrowserResponseAdmission | None = None,
    ) -> None:
        """Handle Browser.downloadWillBegin — save the file from its URL."""
        # Stamped at admission, like the scope generation, so a block that ends while this waits keeps ownership.
        candidate_epoch = event.get(_REPLAY_CANDIDATE_EPOCH_EVENT_KEY, _CANDIDATE_EPOCH_AT_ENTRY)
        if candidate_epoch is not None and not isinstance(candidate_epoch, int):
            candidate_epoch = None
        is_data_url = False
        attempt: _DownloadAttempt | None = None
        try:
            self._check_response_admission(admission)
            url = event.get("url", "")
            suggested_filename = event.get("suggestedFilename", "")
            LOG.info(
                "Browser download detected",
                url_scheme=urlparse(url).scheme.lower(),
                suggested_filename_fp=diagnostic_fingerprint(suggested_filename),
            )
            if not url:
                LOG.warning("Empty download URL, skipping")
                self._reject_download_attempt("capture_failed")
                return

            guid = event.get("guid")
            browser_download_id = guid if isinstance(guid, str) else None
            is_data_url = url.lower().startswith("data:")
            if not is_data_url and url in self._downloaded_urls:
                LOG.debug("URL already captured via Fetch, skipping direct download")
                self._record_repeated_address(url, browser_download_id)
                self._record_captured_address(url, event.get(_BROWSER_DOWNLOAD_GENERATION_EVENT_KEY))
                return

            event_generation = event.get(_BROWSER_DOWNLOAD_GENERATION_EVENT_KEY)
            attempt = self._new_download_attempt(
                failure_key=_download_failure_key(suggested_filename, url),
                browser_event_generation=event_generation if isinstance(event_generation, int) else None,
                browser_download_id=browser_download_id,
            )
            if attempt is None:
                return
            self._browser_download_attempt = attempt
            if is_data_url:
                await self._download_data_url(url, suggested_filename, artifact_scope_generation, admission)
                return

            if url.startswith("blob:"):
                # blob: URLs are in-memory browser references — not fetchable over HTTP. When the
                # page builds the file client-side (e.g. Blob + createObjectURL), the CDP Fetch
                # path never sees a network response, so read the bytes back from a same-origin
                # page instead of dropping the download.
                await self._download_blob_url(url, suggested_filename, artifact_scope_generation, admission)
            elif url.startswith("http"):
                await self._download_url_directly(
                    url,
                    suggested_filename,
                    artifact_scope_generation,
                    candidate_epoch=candidate_epoch,
                    admission=admission,
                )
            else:
                LOG.warning("Download URL scheme not supported, skipping", scheme=urlparse(url).scheme)
                self._record_download_failure(attempt, "unsupported_scheme")
        except asyncio.CancelledError:
            if attempt is not None:
                self._record_download_failure(attempt, "capture_failed")
            raise
        except Exception as exc:
            if attempt is not None:
                self._record_download_failure(attempt, "capture_failed")
            if is_data_url:
                LOG.warning("Error handling data URL download event", error_type=type(exc).__name__)
            else:
                LOG.warning("Error handling browser download event", error_type=type(exc).__name__)
        finally:
            self._browser_download_attempt = None

    async def _run_data_worker(self, function: Any, *args: Any) -> tuple[Any, bool]:
        worker = asyncio.create_task(asyncio.to_thread(function, *args))
        try:
            return await asyncio.shield(worker), False
        except asyncio.CancelledError:
            try:
                return await worker, True
            except BaseException as worker_error:
                raise asyncio.CancelledError from worker_error

    async def _download_data_url(
        self,
        url: str,
        suggested_filename: str,
        artifact_scope_generation: int | None = None,
        admission: BrowserResponseAdmission | None = None,
    ) -> bool:
        attempt = self._browser_download_attempt
        if attempt is None:
            attempt = self._new_download_attempt(failure_key=_download_failure_key(suggested_filename, url))
            if attempt is None:
                return False
        if not self._output_dir:
            LOG.warning("No output_dir set, skipping data URL download")
            self._record_download_failure(attempt, "capture_failed")
            return False

        try:
            self._check_response_admission(admission)
            comma_index = _bounded_data_url_comma(url)
            decoded, cancelled = await self._run_data_worker(self._decode_data_url, url, comma_index)
            download_identity, content_type, data = decoded
            if cancelled:
                raise asyncio.CancelledError
            self._check_response_admission(admission)
            if download_identity in self._downloaded_urls:
                LOG.debug("Data URL already captured, skipping", identity=download_identity)
                self._record_repeated_address(download_identity, attempt.browser_download_id)
                self._release_download_file_slot(attempt)
                self._record_captured_address(download_identity, attempt.browser_event_generation)
                return False
            save_path, filename = self._resolve_save_path(suggested_filename, content_type, data=data)
            if not self._reserve_download_bytes(attempt, len(data)):
                return False
            if artifact_scope_generation is None:
                artifact_scope_generation = self._artifact_scope_generation
            _, cancelled = await self._run_data_worker(
                self._atomically_write_bytes,
                save_path,
                data,
                artifact_scope_generation,
                content_type,
                None,
                filename if suggested_filename else "",
                admission,
            )
            # A rebind may have cleared the dedupe set and repointed _output_dir while this write
            # was off-loop. The file published into save_path's dir; only record its identity if
            # that dir is still the current scope, else it would skip an identical download in the
            # new run's dir (SKY-12769).
            if save_path.parent == self._output_dir:
                self._downloaded_urls.add(download_identity)
                name = monitor_saved_download_name(suggested_filename)
                self._fixed_captures[download_identity, name] = _SavedFile.at(save_path)
        except (ValueError, binascii.Error, OSError, _DownloadScopeInvalidated) as exc:
            LOG.warning("Malformed data URL download, skipping", reason=str(exc))
            reason = "file_size_limit" if "size limit" in str(exc) else "capture_failed"
            self._record_download_failure(attempt, reason)
            return False

        LOG.info(
            "CDP download saved (data URL)",
            filename_fp=diagnostic_fingerprint(filename),
            content_type=content_type,
            size=len(data),
            save_path_fp=diagnostic_fingerprint(str(save_path)),
            download_index=self._download_index,
        )
        self._record_download_saved(attempt, save_path, download_identity)
        if cancelled:
            raise asyncio.CancelledError
        return True

    def _decode_data_url(self, url: str, comma_index: int) -> tuple[str, str, bytes | bytearray]:
        content_type, is_base64 = _parse_data_url_metadata(url, comma_index)
        payload_start = comma_index + 1
        max_encoded_size = 4 * ((MAX_FILE_SIZE_BYTES + 2) // 3) if is_base64 else MAX_FILE_SIZE_BYTES
        decoded_length = _percent_decoded_payload_length(url, payload_start, max_encoded_size)
        percent_decoded = _percent_decode_payload(url, payload_start, decoded_length)
        data: bytes | bytearray
        if is_base64:
            data = base64.b64decode(percent_decoded, validate=True)
        else:
            data = percent_decoded

        if not data:
            raise ValueError("empty decoded payload")
        if len(data) > MAX_FILE_SIZE_BYTES:
            raise ValueError("decoded payload exceeds size limit")

        return _download_identity(url), content_type, data

    @staticmethod
    def _open_download_directory(directory: Path) -> int:
        required_flags = ("O_DIRECTORY", "O_NOFOLLOW")
        if any(not hasattr(os, flag) for flag in required_flags):
            raise OSError(errno.ENOTSUP, "confined download writes are unsupported")
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        flags |= getattr(os, "O_CLOEXEC", 0)
        return os.open(directory, flags)

    def _remember_download_directory(self, directory: Path) -> None:
        directory_fd = self._open_download_directory(directory)
        try:
            directory_stat = os.fstat(directory_fd)
            identity = (directory_stat.st_dev, directory_stat.st_ino)
            expected_identity = self._download_directory_identities.setdefault(directory, identity)
            if identity != expected_identity:
                raise OSError(errno.ESTALE, "download directory changed after binding")
        finally:
            os.close(directory_fd)

    def _open_confined_temporary_file(self, save_path: Path) -> _ConfinedTemporaryFile:
        expected_identity = self._download_directory_identities.get(save_path.parent)
        if expected_identity is None:
            raise OSError(errno.ESTALE, "download directory is not bound")

        directory_fd = self._open_download_directory(save_path.parent)
        try:
            directory_stat = os.fstat(directory_fd)
            if (directory_stat.st_dev, directory_stat.st_ino) != expected_identity:
                raise OSError(errno.ESTALE, "download directory changed after binding")

            temporary_name = f"{save_path.name}.{uuid.uuid4().hex}{BROWSER_DOWNLOADING_SUFFIX}"
            flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            flags |= getattr(os, "O_CLOEXEC", 0)
            file_descriptor = os.open(temporary_name, flags, 0o600, dir_fd=directory_fd)
            try:
                handle = os.fdopen(file_descriptor, "w+b")
            except BaseException:
                os.close(file_descriptor)
                os.unlink(temporary_name, dir_fd=directory_fd)
                raise
        except BaseException:
            os.close(directory_fd)
            raise
        return _ConfinedTemporaryFile(
            directory=save_path.parent,
            directory_fd=directory_fd,
            name=temporary_name,
            handle=handle,
        )

    def _publish_confined_temporary_file(
        self,
        temporary_file: _ConfinedTemporaryFile,
        filename: str,
        content_type: str = "",
        status_code: int | None = None,
        claimed_filename: str | None = None,
        streamed: bool = False,
        artifact_scope_generation: int | None = None,
        admission: BrowserResponseAdmission | None = None,
        deduplicate: bool = False,
    ) -> bool:
        temporary_file.handle.flush()
        source_stat = os.fstat(temporary_file.handle.fileno())
        if not stat.S_ISREG(source_stat.st_mode) or source_stat.st_nlink != 1:
            raise OSError(errno.EPERM, "download temporary file must be a regular single-link file")
        if isinstance(status_code, int) and not isinstance(status_code, bool) and status_code >= 400:
            raise ValueError("download response has an error status")
        validation_filename = filename if claimed_filename is None else claimed_filename
        if streamed or source_stat.st_size >= STREAM_TO_DISK_THRESHOLD_BYTES:
            if _streamed_payload_contradicts_claimed_type(temporary_file.handle, content_type, validation_filename):
                raise ValueError("download payload contradicts its claimed type")
        else:
            temporary_file.handle.seek(0)
            payload = temporary_file.handle.read()
            temporary_file.handle.seek(0)
            if _payload_contradicts_claimed_type(
                payload, content_type, validation_filename, allow_typed_extensionless_html=True
            ):
                raise ValueError("download payload contradicts its claimed type")
        # Validation stays outside the lock shared by scope, context, target and frame revocation.
        try:
            with self._artifact_scope_lock:
                if artifact_scope_generation is not None and not self._artifact_scope_is_active(
                    artifact_scope_generation
                ):
                    raise _DownloadScopeInvalidated
                self._check_response_admission(admission)
                os.link(
                    temporary_file.name,
                    filename,
                    src_dir_fd=temporary_file.directory_fd,
                    dst_dir_fd=temporary_file.directory_fd,
                    follow_symlinks=False,
                )
        except FileExistsError:
            with self._artifact_scope_lock:
                if artifact_scope_generation is not None and not self._artifact_scope_is_active(
                    artifact_scope_generation
                ):
                    raise _DownloadScopeInvalidated
                self._check_response_admission(admission)
            if not deduplicate or not self._existing_file_is_identical(
                temporary_file.directory / filename,
                temporary_file.handle,
                content_type=content_type,
                claimed_filename=validation_filename,
            ):
                raise
            with self._artifact_scope_lock:
                if artifact_scope_generation is not None and not self._artifact_scope_is_active(
                    artifact_scope_generation
                ):
                    raise _DownloadScopeInvalidated
                self._check_response_admission(admission)
            return False

        try:
            # The pre-link nlink check is not atomic with os.link, so re-read the source inode:
            # the temp name plus the name we just published are the only two links that may exist.
            # A third means someone aliased the inode inside that window.
            published_stat = os.fstat(temporary_file.handle.fileno())
            if published_stat.st_nlink != 2:
                raise OSError(errno.EPERM, "download temporary file gained an unexpected link during publication")

            destination_flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
            destination_flags |= getattr(os, "O_CLOEXEC", 0)
            destination_fd = os.open(filename, destination_flags, dir_fd=temporary_file.directory_fd)
            with os.fdopen(destination_fd, "rb") as destination:
                destination_stat = os.fstat(destination.fileno())
                if not stat.S_ISREG(destination_stat.st_mode) or (
                    destination_stat.st_dev,
                    destination_stat.st_ino,
                ) != (source_stat.st_dev, source_stat.st_ino):
                    raise OSError(errno.ESTALE, "download destination changed during publication")
        except BaseException:
            # Rolls back the link created above. os.link refuses collisions, so this name did not
            # exist before this call; unlinking it assumes the confined directory grants no other
            # writer the right to claim `filename` mid-publication.
            os.unlink(filename, dir_fd=temporary_file.directory_fd)
            raise
        return True

    @staticmethod
    def _cleanup_confined_temporary_file(temporary_file: _ConfinedTemporaryFile) -> None:
        try:
            temporary_file.handle.close()
        finally:
            try:
                os.unlink(temporary_file.name, dir_fd=temporary_file.directory_fd)
            finally:
                os.close(temporary_file.directory_fd)

    def _atomically_write_bytes(
        self,
        save_path: Path,
        data: bytes | bytearray,
        artifact_scope_generation: int | None = None,
        content_type: str = "",
        status_code: int | None = None,
        claimed_filename: str | None = None,
        admission: BrowserResponseAdmission | None = None,
        deduplicate: bool = False,
    ) -> bool:
        with self._artifact_scope_lock:
            if artifact_scope_generation is not None and not self._artifact_scope_is_active(artifact_scope_generation):
                raise _DownloadScopeInvalidated
            self._check_response_admission(admission)
        temporary_file = self._open_confined_temporary_file(save_path)
        try:
            temporary_file.handle.write(data)
            streamed = len(data) >= STREAM_TO_DISK_THRESHOLD_BYTES
            return self._publish_confined_temporary_file(
                temporary_file,
                save_path.name,
                content_type,
                status_code,
                claimed_filename,
                streamed,
                artifact_scope_generation,
                admission,
                deduplicate,
            )
        finally:
            self._cleanup_confined_temporary_file(temporary_file)

    def _held_as_candidate(
        self,
        attempt: _DownloadAttempt,
        data: bytes,
        filename: str,
        content_type: str,
        scope_generation: int,
        candidate_epoch: int | None,
        observed_type: str | None,
        status: int | None,
        admission: BrowserResponseAdmission | None = None,
    ) -> bool:
        """Whether claimed-CSV bytes were held for the model instead of saved. Only a request a block's hold admitted
        is a candidate: the epoch starts with no hold and moves on every change, so an odd epoch is a hold. One that
        lands after its hold ended is held unowned, saying so; one admitted outside any hold saves as before."""
        if candidate_epoch is None or len(data) > REPLAY_CANDIDATE_MAX_BYTES or not candidate_epoch % 2:
            return False
        self._check_response_admission(admission)
        if not self._artifact_scope_is_active(scope_generation):
            LOG.info("CDP download replay candidate outlived its run scope; discarded", size=len(data))
            self._record_download_failure(attempt, "capture_failed")
            return True
        handle = next_download_candidate_handle()
        self._replay_candidates[handle] = _ReplayCandidate(
            attempt=attempt,
            data=data,
            filename=filename,
            content_type=content_type,
            scope_generation=scope_generation,
            observations=_replay_candidate_observations(data, observed_type, status),
            admitted_epoch=candidate_epoch,
            admission=admission,
        )
        LOG.info("CDP download held as a replay candidate", handle=handle, size=len(data))
        return True

    async def _download_url_directly(
        self,
        url: str,
        suggested_filename: str,
        artifact_scope_generation: int | None = None,
        *,
        candidate_epoch: int | None = _CANDIDATE_EPOCH_AT_ENTRY,
        admission: BrowserResponseAdmission | None = None,
    ) -> None:
        """Download through the validated, pinned, per-hop-authorized shared fetch seam.

        This seam is the only transport; there is deliberately no raw fallback, so a fetch that the
        guard rejects (or that fails for any other reason) drops the download rather than retrying
        it unmediated.
        """
        if candidate_epoch == _CANDIDATE_EPOCH_AT_ENTRY:
            candidate_epoch = self._current_candidate_epoch()
        attempt = self._browser_download_attempt
        if attempt is None:
            attempt = self._new_download_attempt(failure_key=_download_failure_key(suggested_filename, url))
            if attempt is None:
                return
        if not self._output_dir:
            LOG.warning("No output_dir set, skipping direct download")
            self._record_download_failure(attempt, "capture_failed")
            return
        if self._browser_context is None:
            LOG.error("Browser download context is unenrolled")
            self._record_download_failure(attempt, "capture_failed")
            return
        if is_unenrolled_redirect_hop_authorizer(self._redirect_hop_authorizer):
            LOG.error("Redirect hop authorization is unenrolled for this browser session, dropping direct download")
            self._record_download_failure(attempt, "capture_failed")
            return

        remaining_run_bytes = MAX_RUN_DOWNLOAD_BYTES - self._run_download_bytes
        direct_fetch_limit_bytes = min(MAX_FILE_SIZE_BYTES, remaining_run_bytes)
        direct_fetch_limit_mb = direct_fetch_limit_bytes // (1024 * 1024)
        direct_fetch_limit_reason = (
            "run_size_limit" if remaining_run_bytes <= MAX_FILE_SIZE_BYTES else "file_size_limit"
        )
        if direct_fetch_limit_mb < 1:
            self._record_download_failure(attempt, direct_fetch_limit_reason)
            return

        t0 = time.monotonic()
        try:
            self._check_response_admission(admission)
            validated_filename = _validated_download_basename(suggested_filename)
            cookie_header = await self._cookie_header_for_url(url)
            self._check_response_admission(admission)
            headers = {"Cookie": cookie_header} if cookie_header else None
            lifetime_kwargs: dict[str, Any] = (
                {"check_active": lambda: self._check_response_admission(admission)} if admission is not None else {}
            )
            response = await file_api.fetch_file_bytes(  # type: ignore[attr-defined]
                url,
                max_size_mb=direct_fetch_limit_mb,
                headers=headers,
                filename=validated_filename or None,
                authorize_request_hop=self._redirect_hop_authorizer,
                download_scope=self._download_scope,
                approved_initial_url=url,
                normalize_query_backslashes=True,
                **lifetime_kwargs,
            )
        except Exception as exc:
            # The download URL is credential-bearing and can reappear inside an exception message
            # (aiohttp embeds it), so the raise site stands in for the message and traceback.
            #
            # This try also covers _validated_download_basename and _cookie_header_for_url, so a
            # first-party defect lands here too. Only the transport failure set is site-caused and
            # safe to lower; anything else keeps error, because nothing watches warn on this service
            # and a defect downgraded here would be invisible. Unknown types stay at error by
            # construction -- the test is a whitelist, so it fails toward visibility.
            site_caused = isinstance(exc, (aiohttp.ClientError, asyncio.TimeoutError, DownloadFileMaxSizeExceeded))
            emit = LOG.warning if site_caused else LOG.error
            emit(
                "Guarded direct download failed",
                error_type=type(exc).__name__,
                error_origin=redacted_exception_origin(exc),
            )
            reason = (
                direct_fetch_limit_reason if type(exc).__name__ == "DownloadFileMaxSizeExceeded" else "capture_failed"
            )
            self._record_download_failure(attempt, reason)
            return

        self._check_response_admission(admission)
        data = response.body
        content_type = response.content_type
        response_filename = response.filename
        if not isinstance(data, bytes) or not isinstance(content_type, str) or not isinstance(response_filename, str):
            LOG.error("Guarded direct download returned an invalid response")
            self._record_download_failure(attempt, "capture_failed")
            return
        response_status = response.status
        if not isinstance(response_status, int) or isinstance(response_status, bool):
            response_status = None
        if not self._reserve_download_bytes(attempt, len(data)):
            return

        normalized_filename = _validated_download_basename(response_filename, content_type)
        normalized_content_type = _normalized_content_type(content_type)
        allow_legacy_xls_html_table = bool(normalized_content_type) and normalized_content_type != "text/html"
        payload_rejection_reason = _payload_contradiction_reason(
            data,
            content_type,
            normalized_filename,
            allow_legacy_xls_html_table=allow_legacy_xls_html_table,
        )
        if (response_status is not None and response_status >= 400) or payload_rejection_reason is not None:
            # A browser-context fetch preserves same-origin session/request state; retain the
            # guard if recovery is unavailable or also contradicts the claimed type.
            if artifact_scope_generation is None:
                artifact_scope_generation = self._artifact_scope_generation
            if admission is None:
                recovered = await self._fetch_download_bytes_in_page(
                    url,
                    content_type,
                    normalized_filename,
                    recovery_allowance_bytes=remaining_run_bytes,
                    allow_legacy_xls_html_table=allow_legacy_xls_html_table,
                )
            else:
                recovered = await self._fetch_download_bytes_in_page(
                    url,
                    content_type,
                    normalized_filename,
                    recovery_allowance_bytes=remaining_run_bytes,
                    allow_legacy_xls_html_table=allow_legacy_xls_html_table,
                    admission=admission,
                )
            self._check_response_admission(admission)
            if not self._artifact_scope_is_active(artifact_scope_generation):
                return
            if (
                recovered is not None
                and _payload_contradiction_reason(
                    recovered,
                    content_type,
                    normalized_filename,
                    allow_legacy_xls_html_table=allow_legacy_xls_html_table,
                )
                is None
            ):
                # The masquerade bytes were reserved above; release them before reserving the real
                # payload so this attempt is charged against the run-size budget only once.
                self._run_download_bytes -= len(data)
                if not self._reserve_download_bytes(attempt, len(recovered)):
                    return
                if _claims_csv(content_type, normalized_filename) and self._held_as_candidate(
                    attempt,
                    recovered,
                    suggested_filename,
                    "",
                    artifact_scope_generation,
                    candidate_epoch,
                    None,
                    None,
                    admission,
                ):
                    return
                save_path, filename = self._resolve_save_path(response_filename, content_type, data=recovered)
                if self._existing_file_is_identical(
                    save_path,
                    recovered,
                    content_type=content_type,
                    claimed_filename=filename if response_filename else "",
                ):
                    self._discard_duplicate_download(attempt, save_path)
                    LOG.info(
                        "CDP download deduplicated; identical file already saved",
                        filename_fp=diagnostic_fingerprint(filename),
                        size=len(recovered),
                        save_path_fp=diagnostic_fingerprint(str(save_path)),
                        download_index=self._download_index,
                    )
                    return
                self._atomically_write_bytes(
                    save_path,
                    recovered,
                    artifact_scope_generation,
                    content_type,
                    claimed_filename=filename if response_filename else "",
                    admission=admission,
                )
                LOG.info(
                    "CDP download saved (in-page same-origin fetch)",
                    filename_fp=diagnostic_fingerprint(filename),
                    size=len(recovered),
                    save_path_fp=diagnostic_fingerprint(str(save_path)),
                    download_index=self._download_index,
                    method="in_page_same_origin_fetch",
                )
                self._record_download_saved(attempt, save_path)
                return
            LOG.error(
                "Direct download payload does not match its claimed type; not saving "
                "(an error page or session-gate response returned in place of the file)",
                content_type=_normalized_content_type(content_type),
                claimed_format=_claimed_download_format(content_type, normalized_filename),
                reason="http_error_status"
                if response_status is not None and response_status >= 400
                else payload_rejection_reason,
                size=len(data),
                sniffed_type=_sniff_payload_type(data),
            )
            self._record_download_failure(attempt, "capture_failed")
            return

        if artifact_scope_generation is None:
            artifact_scope_generation = self._artifact_scope_generation
        if _claims_csv(content_type, normalized_filename) and self._held_as_candidate(
            attempt,
            data,
            response_filename,
            content_type,
            artifact_scope_generation,
            candidate_epoch,
            content_type,
            response_status,
            admission,
        ):
            return

        save_path, filename = self._resolve_save_path(response_filename, content_type, data=data)
        scope_active = self._artifact_scope_is_active(artifact_scope_generation)
        if scope_active and self._existing_file_is_identical(
            save_path,
            data,
            content_type=content_type,
            claimed_filename=filename if response_filename else "",
        ):
            self._discard_duplicate_download(attempt, save_path)
            LOG.info(
                "CDP download deduplicated; identical file already saved",
                filename_fp=diagnostic_fingerprint(filename),
                size=len(data),
                save_path_fp=diagnostic_fingerprint(str(save_path)),
                download_index=self._download_index,
            )
            return

        self._atomically_write_bytes(
            save_path,
            data,
            artifact_scope_generation,
            content_type,
            response_status,
            filename if response_filename else "",
            admission,
        )

        elapsed_ms = (time.monotonic() - t0) * 1000
        LOG.info(
            "CDP download saved (direct HTTP)",
            filename_fp=diagnostic_fingerprint(filename),
            size=len(data),
            duration_ms=round(elapsed_ms, 1),
            save_path_fp=diagnostic_fingerprint(str(save_path)),
            download_index=self._download_index,
            method="guarded_http",
        )
        self._record_download_saved(attempt, save_path)

    async def _cookie_header_for_url(self, url: str) -> str:
        if self._browser_context is None:
            return ""
        try:
            cookies = await self._browser_context.cookies(url)
        except Exception:
            return ""
        parts: list[str] = []
        for cookie in cookies:
            name = cookie.get("name")
            value = cookie.get("value")
            if (
                isinstance(name, str)
                and name
                and isinstance(value, str)
                and not _FILENAME_CONTROL_CHAR_RE.search(name)
                and not _FILENAME_CONTROL_CHAR_RE.search(value)
            ):
                parts.append(f"{name}={value}")
        return "; ".join(parts)

    async def _fetch_download_bytes_in_page(
        self,
        url: str,
        content_type: str = "",
        filename: str = "",
        recovery_allowance_bytes: int | None = None,
        allow_legacy_xls_html_table: bool = True,
        admission: BrowserResponseAdmission | None = None,
    ) -> bytes | None:
        """Read bytes through a same-origin HTTPS browser-context fetch, failing closed.

        Returns the first page whose body satisfies the download's claimed type (the same predicate
        the save guard applies), so when a download click opened a popup, an HTML gate page does not
        mask the real file another page holds.
        """
        if self._browser_context is None:
            return None
        if urlparse(url).scheme.lower() != "https":
            return None
        remaining_run_bytes = MAX_RUN_DOWNLOAD_BYTES - self._run_download_bytes
        max_size_bytes = min(
            MAX_FILE_SIZE_BYTES,
            recovery_allowance_bytes if recovery_allowance_bytes is not None else remaining_run_bytes,
        )
        if max_size_bytes < 1:
            return None
        call_owned_recovery_markers: set[str] = set()
        lifetime_kwargs: dict[str, Any] = (
            {"check_active": lambda: self._check_response_admission(admission)} if admission is not None else {}
        )
        try:
            for page in list(self._browser_context.pages):
                self._check_response_admission(admission)
                active_session = next(
                    (
                        session
                        for session, (registered_page, _) in self._active_request_interceptors.items()
                        if registered_page is page
                    ),
                    None,
                )
                recovery_marker: str | None = self._recovery_marker if active_session is not None else None
                if recovery_marker is not None:
                    if not self._register_recovery_marker(recovery_marker):
                        continue
                    self._active_recovery_call_markers.add(recovery_marker)
                    call_owned_recovery_markers.add(recovery_marker)
                try:
                    data = await SkyvernFrame.read_http_url_bytes(
                        page=page,
                        url=url,
                        max_size_bytes=max_size_bytes,
                        timeout_ms=DOWNLOAD_RECOVERY_TIMEOUT_MS,
                        headers={RECOVERY_MARKER_HEADER: recovery_marker} if recovery_marker is not None else None,
                        redirect="error",
                        **lifetime_kwargs,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception:
                    self._check_response_admission(admission)
                    LOG.debug("same-origin download recovery failed for browser page", exc_info=True)
                    continue
                self._check_response_admission(admission)
                if data is None:
                    continue
                claimed_format = _claimed_download_format(content_type, filename)
                if _body_starts_with_html(data) and not (
                    allow_legacy_xls_html_table and claimed_format == "xls" and _body_has_html_table(data)
                ):
                    continue
                if not _payload_contradicts_claimed_type(
                    data,
                    content_type,
                    filename,
                    allow_legacy_xls_html_table=allow_legacy_xls_html_table,
                ):
                    return data
        finally:
            for marker in call_owned_recovery_markers:
                self._active_recovery_call_markers.discard(marker)
                self._discard_unowned_recovery_marker(marker)
        return None

    async def _download_blob_url(
        self,
        url: str,
        suggested_filename: str,
        artifact_scope_generation: int | None = None,
        admission: BrowserResponseAdmission | None = None,
    ) -> None:
        """Save a blob: URL download by reading its bytes back from a same-origin page.

        blob: URLs are in-memory references owned by the document that created them, so they
        can't be fetched over HTTP. ``SkyvernFrame.read_blob_url_bytes`` runs the shared blob
        read-back script inside a same-origin frame. Best-effort: a page may revoke the object
        URL before we read it.
        """
        attempt = self._browser_download_attempt
        if attempt is None:
            attempt = self._new_download_attempt(failure_key=_download_failure_key(suggested_filename, url))
            if attempt is None:
                return
        if not self._output_dir or self._browser_context is None:
            LOG.warning(
                "Cannot read blob download: no output dir or browser context",
                url_scheme=urlparse(url).scheme.lower(),
                suggested_filename_fp=diagnostic_fingerprint(suggested_filename),
            )
            self._record_download_failure(attempt, "capture_failed")
            return

        # probe=True: this fans out over every open page as a best-effort fallback, so the
        # shared reader must not emit ERROR logs for pages that don't own the blob's origin.
        data: bytes | None = None
        content_type = ""
        lifetime_kwargs: dict[str, Any] = (
            {"check_active": lambda: self._check_response_admission(admission)} if admission is not None else {}
        )
        for page in list(self._browser_context.pages):
            self._check_response_admission(admission)
            try:
                blob_result = await SkyvernFrame.read_blob_url_bytes_and_content_type(
                    page=page,
                    blob_url=url,
                    max_size_bytes=MAX_FILE_SIZE_BYTES,
                    probe=True,
                    raise_too_large=True,
                    **lifetime_kwargs,
                )
            except BlobTooLargeError:
                self._record_download_failure(attempt, "file_size_limit")
                return
            self._check_response_admission(admission)
            if blob_result is not None:
                data, content_type = blob_result
                break

        if data is None:
            LOG.warning(
                "Could not read blob download from any page",
                url_scheme=urlparse(url).scheme.lower(),
                suggested_filename_fp=diagnostic_fingerprint(suggested_filename),
            )
            self._record_download_failure(attempt, "capture_failed")
            return
        # Fulfilling a large response with an empty body can make the page re-emit a 0-byte blob under
        # the same name. Never save it, or an empty file would appear beside the real download.
        if not data:
            LOG.warning(
                "Blob download is empty, skipping to avoid clobbering a captured artifact",
                url_scheme=urlparse(url).scheme.lower(),
                suggested_filename_fp=diagnostic_fingerprint(suggested_filename),
            )
            self._record_download_failure(attempt, "capture_failed")
            return
        # Defense-in-depth: read_blob_url_bytes already rejects oversized blobs in-page before
        # serialization, but guard again in case a caller passes no limit.
        if not self._reserve_download_bytes(attempt, len(data)):
            return
        save_path, filename = self._resolve_save_path(suggested_filename, data=data)
        if artifact_scope_generation is None:
            artifact_scope_generation = self._artifact_scope_generation
        scope_active = self._artifact_scope_is_active(artifact_scope_generation)
        if scope_active and self._existing_file_is_identical(
            save_path,
            data,
            content_type=content_type,
            claimed_filename=filename if suggested_filename else "",
        ):
            self._discard_duplicate_download(attempt, save_path)
            LOG.info(
                "CDP download deduplicated; identical file already saved",
                filename_fp=diagnostic_fingerprint(filename),
                size=len(data),
                save_path_fp=diagnostic_fingerprint(str(save_path)),
                download_index=self._download_index,
            )
            return
        self._atomically_write_bytes(
            save_path,
            data,
            artifact_scope_generation,
            content_type,
            claimed_filename=filename if suggested_filename else "",
            admission=admission,
        )
        self._downloaded_urls.add(url)
        self._fixed_captures[url, monitor_saved_download_name(suggested_filename)] = _SavedFile.at(save_path)
        LOG.info(
            "CDP download saved (blob)",
            filename_fp=diagnostic_fingerprint(filename),
            size=len(data),
            save_path_fp=diagnostic_fingerprint(str(save_path)),
            download_index=self._download_index,
        )
        self._record_download_saved(attempt, save_path, url)

    async def disable(self, *, join_detaches: bool = False) -> None:
        """Disable Fetch interception on all CDP sessions and clean up browser monitor."""
        capture = self._browser_response_capture
        if capture is not None:
            capture.close()
            if self._response_close_listener is not None:
                capture.context.remove_listener("close", self._response_close_listener)
                capture.browser.remove_listener("disconnected", self._response_close_listener)
            self._cancel_response_captures()
        self.set_replay_candidate_mode(False)
        self._discard_replay_candidates()
        self._accepting_pages = False
        page_context = self._page_context
        page_listener = self._page_listener
        if page_context is not None and page_listener is not None:
            try:
                page_context.remove_listener("page", page_listener)
            except Exception:
                pass
        self._page_listener = None
        async with self._browser_download_monitor_lock:
            self._accepting_browser_downloads = False
            browser_session = self._browser_session
            listener = self._browser_download_listener
            if browser_session is not None and listener is not None:
                remove_listener = getattr(browser_session, "remove_listener", None)
                if remove_listener is not None:
                    try:
                        remove_listener("Browser.downloadWillBegin", listener)
                    except Exception:
                        pass
            self._browser_download_listener = None

        detach_cancellation: asyncio.CancelledError | None = None
        # A joined detach failure is raised only after every phase below has torn down, so a retry finds no
        # half-detached interceptor.
        join_failure: Exception | None = None

        async def detach(sessions: tuple[CDPSession, ...], phase: str) -> asyncio.CancelledError | None:
            nonlocal join_failure
            try:
                return await self._detach_sessions(sessions, phase=phase, join=join_detaches)
            except Exception as error:
                join_failure = join_failure or error
                return None

        try:
            await self._drain_tasks(self._page_enable_tasks)
        except asyncio.CancelledError as cancellation:
            detach_cancellation = cancellation
        try:
            await self._drain_tasks(self._browser_download_tasks)
        except asyncio.CancelledError as cancellation:
            detach_cancellation = detach_cancellation or cancellation

        if browser_session is not None:
            browser_detach_cancellation = await detach((browser_session,), "browser CDP session detach")
            if detach_cancellation is None:
                detach_cancellation = browser_detach_cancellation
        self._browser_session = None
        self._browser_context = None

        self._accepting_cdp_handlers = False
        try:
            await self._drain_tasks(self._cdp_handler_tasks)
        finally:
            if capture is not None:
                try:
                    await asyncio.wait_for(capture.session.send("Fetch.disable"), CDP_SESSION_DETACH_TIMEOUT_SECONDS)
                except Exception:
                    pass
                capture_cancellation = await detach((capture.session,), "browser response session detach")
                if join_detaches and detach_cancellation is None:
                    detach_cancellation = capture_cancellation
                self._browser_response_capture = None
                self._response_close_listener = None
            # Admission is closed, so this sweep also frees what the drains above landed, even when they were cancelled.
            self._discard_replay_candidates()
            self._recovery_request_ids.clear()
            self._active_recovery_markers.clear()
            sessions = tuple(self._cdp_sessions)
            for cdp_session in sessions:
                self._unregister_active_request_interceptor(cdp_session)
            for cdp_session in sessions:
                try:
                    await cdp_session.send("Fetch.disable")
                except Exception as error:
                    if _is_stale_interception_error(error):
                        LOG.debug(
                            "CDP Fetch interception was already stale at disable (benign race)",
                            error_type=type(error).__name__,
                        )
                        continue
                    self._network_egress_monitor.invalidate()
                    LOG.warning("Failed to disable CDP Fetch interception", error_type=type(error).__name__)
            page_detach_cancellation = await detach(sessions, "page CDP session detach")
            if detach_cancellation is None:
                detach_cancellation = page_detach_cancellation
            self._cdp_sessions.clear()
        session_count = len(sessions)
        if page_context is not None and getattr(page_context, "_skyvern_cdp_download_interceptor", None) is self:
            page_context._skyvern_cdp_download_interceptor = None  # type: ignore[attr-defined]
        self._page_context = None

        self._enabled = False
        LOG.info(
            "CDP Fetch interception disabled",
            session_count=session_count,
            downloads_intercepted=self._download_index,
        )
        if detach_cancellation is not None:
            raise detach_cancellation
        if join_failure is not None:
            raise join_failure

    @asynccontextmanager
    async def settle_browser_downloads(self, *, keep_producers: bool = False) -> AsyncIterator[None]:
        """Drain browser downloads to a stable admission snapshot; `keep_producers` leaves them running if cancelled."""
        async with self._browser_download_monitor_lock:
            await self._drain_browser_downloads_to_quiescence(keep_producers=keep_producers)
            try:
                yield
            except BaseException:
                tasks = tuple(self._browser_download_tasks)
                for task in tasks:
                    task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                raise
            else:
                await self._drain_browser_downloads_to_quiescence(
                    admit_browser_events=True, keep_producers=keep_producers
                )

    async def _drain_browser_downloads_to_quiescence(
        self, *, admit_browser_events: bool = False, keep_producers: bool = False
    ) -> None:
        if admit_browser_events and self._browser_session is not None and self._accepting_browser_downloads:
            await asyncio.sleep(BROWSER_DOWNLOAD_EVENT_ADMISSION_GRACE_SECONDS)
        while True:
            generation = self._browser_download_generation
            cdp_generation = self._cdp_handler_generation
            if self._browser_download_tasks:
                tasks = tuple(self._browser_download_tasks)
                await (asyncio.wait(tasks) if keep_producers else asyncio.gather(*tasks, return_exceptions=True))
            # A download capture runs inside a _cdp_handler_task, and a second Fetch.requestPaused may be
            # scheduled but not yet classified as a download (no .crdownload yet → invisible to the
            # file-snapshot waiter). Wait for in-flight/scheduled handlers too, or collection could finalize
            # before a queued/just-scheduled capture lands and omit it. Use a NON-cancelling wait: a
            # settle-timeout cancellation here must never cancel a handler task — gather would cancel its
            # children and destroy an in-flight capture's temp file. Only teardown (which follows with
            # Fetch.disable) may cancel handlers. The per-call send/read/close timeouts keep a dead handler
            # from making this hang.
            cdp_snapshot = tuple(self._cdp_handler_tasks)
            if cdp_snapshot:
                await asyncio.wait(cdp_snapshot)
            await asyncio.sleep(0)
            if (
                generation == self._browser_download_generation
                and cdp_generation == self._cdp_handler_generation
                and not self._browser_download_tasks
                and not self._cdp_handler_tasks
            ):
                return

    def _schedule_browser_download_handler(self, event: dict[str, Any]) -> None:
        if not self._accepting_browser_downloads:
            return
        event_url = event.get("url", "")
        event_bytes = len(event_url) if isinstance(event_url, str) else 0
        if (
            event_bytes > MAX_PENDING_BROWSER_DOWNLOAD_EVENT_BYTES
            or self._pending_browser_download_event_bytes + event_bytes > MAX_PENDING_BROWSER_DOWNLOAD_EVENT_BYTES
        ):
            LOG.warning(
                "Browser download handler queue byte budget exceeded; dropping event",
                pending_event_bytes=self._pending_browser_download_event_bytes,
                event_bytes=event_bytes,
                event_byte_limit=MAX_PENDING_BROWSER_DOWNLOAD_EVENT_BYTES,
            )
            self._reject_download_attempt("queue_limit")
            return
        if len(self._browser_download_tasks) >= MAX_PENDING_BROWSER_DOWNLOAD_TASKS:
            LOG.warning(
                "Browser download handler queue is full; dropping event",
                pending_count=len(self._browser_download_tasks),
                pending_limit=MAX_PENDING_BROWSER_DOWNLOAD_TASKS,
            )
            self._reject_download_attempt("queue_limit")
            return
        self._browser_download_generation += 1
        suggested_filename = event.get("suggestedFilename")
        name = bounded_download_name(suggested_filename) if isinstance(suggested_filename, str) else ""
        self._browser_downloads[self._browser_download_generation] = BrowserDownload(
            self._browser_download_generation, name, None, time.monotonic()
        )
        admitted_event = dict(event)
        admitted_event[_ARTIFACT_SCOPE_GENERATION_EVENT_KEY] = self._artifact_scope_generation
        admitted_event[_REPLAY_CANDIDATE_EPOCH_EVENT_KEY] = self._current_candidate_epoch()
        admitted_event[_BROWSER_DOWNLOAD_GENERATION_EVENT_KEY] = self._browser_download_generation
        task = asyncio.create_task(self._handle_browser_download(admitted_event))
        self._browser_download_tasks.add(task)
        self._browser_download_task_event_bytes[task] = event_bytes
        self._pending_browser_download_event_bytes += event_bytes
        task.add_done_callback(self._browser_download_done)

    def _on_request_paused(self, event: dict[str, Any], cdp_session: CDPSession) -> None:
        """Handle Fetch.requestPaused — schedule async handler with the originating session."""
        self._schedule_cdp_handler(self._handle_request_paused(event, cdp_session, self._artifact_scope_generation))

    def _on_auth_required(self, event: dict[str, Any], cdp_session: CDPSession) -> None:
        """Handle Fetch.authRequired — schedule async handler with the originating session."""
        self._schedule_cdp_handler(self._handle_auth_required(event, cdp_session))

    def _schedule_cdp_handler(self, handler: Coroutine[Any, Any, None]) -> asyncio.Task[None] | None:
        if not self._accepting_cdp_handlers:
            handler.close()
            return None
        self._cdp_handler_generation += 1
        task = asyncio.create_task(handler)
        self._cdp_handler_tasks.add(task)
        task.add_done_callback(self._cdp_handler_done)
        return task

    async def _handle_auth_required(self, event: dict[str, Any], cdp_session: CDPSession) -> None:
        """Handle proxy 407 auth challenges via CDP Fetch.continueWithAuth.

        Only responds to proxy auth challenges (source == "Proxy") when credentials are available
        and the request hasn't already been retried (to prevent infinite loops when credentials
        are rejected). All other auth challenges are cancelled to prevent hanging.
        """
        # ``requestId`` is read off the event dict (never raises) and the attribution fields start at
        # safe defaults, so the except block can always attribute the failure. The nested authChallenge
        # /request extraction runs inside the try: a malformed event (either field null) raises there and
        # is caught into the attributed error log below, rather than escaping to _cdp_handler_done's
        # unattributed warning.
        request_id = event.get("requestId")
        source = ""
        request_origin = "<unknown>"
        self._auth_challenge_seen = True

        try:
            # Reduce a present request URL to its origin first: a malformed ``authChallenge`` (null) raises
            # during source extraction below, and computing the origin beforehand keeps a usable, redacted
            # origin in the attributed error log instead of collapsing it to the placeholder.
            request_origin = _redacted_request_origin(event.get("request", {}).get("url", ""))
            auth_challenge = event.get("authChallenge", {})
            source = auth_challenge.get("source", "")
            if request_id is None:
                # A challenge with no requestId cannot be answered (continueWithAuth needs it);
                # fail into the attributed error log rather than sending a malformed response.
                raise KeyError("requestId")
            # Defensive: this handler is only registered when credentials are present,
            # but we still check to guard against future refactors.
            attempts = self._auth_attempts.get(request_id, 0)
            if source == "Proxy" and self._proxy_username and self._proxy_password and attempts < 1:
                self._auth_attempts[request_id] = attempts + 1
                LOG.info(
                    "CDP proxy auth challenge received, providing credentials",
                    request_origin=request_origin,
                    challenge_origin=_redacted_request_origin(auth_challenge.get("origin", "")),
                )
                await cdp_session.send(
                    "Fetch.continueWithAuth",
                    {
                        "requestId": request_id,
                        "authChallengeResponse": {
                            "response": "ProvideCredentials",
                            "username": self._proxy_username,
                            "password": self._proxy_password,
                        },
                    },
                )
            else:
                # Clean up attempt tracking for this request
                self._auth_attempts.pop(request_id, None)
                if source == "Proxy" and self._proxy_username and self._proxy_password and attempts >= 1:
                    self._proxy_auth_rejection_seen = True
                if attempts >= 1:
                    LOG.warning(
                        "CDP proxy auth credentials rejected, cancelling to prevent retry loop",
                        request_origin=request_origin,
                        challenge_source=source,
                        attempts=attempts,
                    )
                else:
                    LOG.warning(
                        "CDP auth challenge received, cancelling (non-proxy or no credentials)",
                        request_origin=request_origin,
                        challenge_source=source,
                    )
                await cdp_session.send(
                    "Fetch.continueWithAuth",
                    {
                        "requestId": request_id,
                        "authChallengeResponse": {"response": "CancelAuth"},
                    },
                )
        except Exception as e:
            LOG.error(
                "Error handling CDP auth challenge",
                # ``cdp_request_id``, not ``request_id``: the ``add_log_context`` processor
                # overwrites ``request_id`` with the inherited run context after the kwargs merge,
                # so a per-challenge value logged under that key is silently replaced in production
                # (concurrent challenges would all collapse to the same context id). A distinct key
                # survives the merge and keeps each failing challenge attributable.
                cdp_request_id=request_id,
                # ``challenge_source``, not ``source``: ``escape_reserved_log_keys`` rewrites the reserved
                # ``source`` key to ``event_source`` under JSON_LOGGING (production), so the authored name
                # would not be the queryable field. A non-reserved key lands unchanged.
                challenge_source=source,
                request_origin=request_origin,
                error_type=type(e).__name__,
                error_origin=redacted_exception_origin(e),
            )

    async def _handle_request_paused(
        self,
        event: dict[str, Any],
        cdp_session: CDPSession,
        artifact_scope_generation: int | None = None,
    ) -> None:
        """Async handler for paused requests.

        Handles both Request-stage and Response-stage events:
        - Request stage (no responseStatusCode): authorize before continuing, otherwise abort.
        - Response stage: check for downloads and intercept if needed.
        """
        request_id = event["requestId"]
        response_status = event.get("responseStatusCode")
        url = event.get("request", {}).get("url", "<unknown>")

        try:
            response_error_reason = event.get("responseErrorReason")
            if response_status is None and response_error_reason is not None:
                self._discard_recovery_request(cdp_session, request_id)
                await self._fail_request(
                    cdp_session,
                    request_id,
                    error_reason=response_error_reason if isinstance(response_error_reason, str) else "Failed",
                )
                return
            # Request stage: authorize before continueRequest can put browser credentials on the
            # wire. A missing, failed, or negative collaborator is unenrolled and fails closed.
            if response_status is None:
                request = event.get("request", {})
                raw_request_headers = request.get("headers", {})
                if isinstance(raw_request_headers, list):
                    normalized_headers = {
                        str(h.get("name", "")).lower(): h.get("value", "")
                        for h in raw_request_headers
                        if isinstance(h, dict)
                    }
                elif isinstance(raw_request_headers, dict):
                    normalized_headers = {str(k).lower(): v for k, v in raw_request_headers.items()}
                else:
                    normalized_headers = {}
                marker_value = normalized_headers.get(RECOVERY_MARKER_HEADER)
                try:
                    monitor = self._network_egress_monitor
                    authorized = monitor is not None and monitor.authorize_request(
                        method=request.get("method", ""),
                        url=request.get("url", ""),
                        resource_type=event.get("resourceType", "").lower(),
                        frame=event.get("frameId"),
                    )
                except Exception:
                    authorized = False
                if not authorized:
                    await self._fail_request(
                        cdp_session,
                        request_id,
                        error_reason="BlockedByClient",
                    )
                    return
                redirected_request_id = event.get("redirectedRequestId")
                marked_recovery = marker_value is not None and marker_value in self._active_recovery_markers
                if redirected_request_id is not None and marked_recovery:
                    await self._fail_request(cdp_session, request_id, error_reason="BlockedByClient")
                    return
                if marker_value is not None and not marked_recovery:
                    await self._fail_request(cdp_session, request_id, error_reason="BlockedByClient")
                    return
                continue_params: dict[str, Any] = {"requestId": request_id}
                if marker_value is not None:
                    header_items = (
                        raw_request_headers.items()
                        if isinstance(raw_request_headers, dict)
                        else ((h.get("name"), h.get("value")) for h in raw_request_headers if isinstance(h, dict))
                    )
                    continue_params["headers"] = [
                        {"name": str(name), "value": str(value)}
                        for name, value in header_items
                        if str(name).lower() != RECOVERY_MARKER_HEADER
                    ]
                    if not self._register_recovery_request(cdp_session, request_id, marker_value):
                        await self._fail_request(cdp_session, request_id, error_reason="BlockedByClient")
                        return
                try:
                    await cdp_session.send("Fetch.continueRequest", continue_params)
                except Exception:
                    self._discard_recovery_request(cdp_session, request_id)
                    raise
                return

            # Response stage: check for downloads
            raw_response_headers = event.get("responseHeaders", [])
            response_headers = _parse_headers(raw_response_headers)
            resource_type = event.get("resourceType", "")
            recovery_key = (cdp_session, request_id)
            recovery_marker = self._recovery_request_ids.get(recovery_key)
            marked_recovery = recovery_marker is not None
            if marked_recovery:
                self._discard_recovery_request(cdp_session, request_id)

            LOG.debug(
                "CDP Fetch response paused",
                resource_type=resource_type,
                status_code=response_status,
                content_type=response_headers.get("content-type", ""),
                content_disposition=response_headers.get("content-disposition", ""),
            )

            if marked_recovery:
                if 300 <= int(response_status) < 400:
                    await self._fail_request(cdp_session, request_id, error_reason="BlockedByClient")
                else:
                    await self._continue_response(cdp_session, request_id)
            elif is_download_response(response_headers, response_status, resource_type) and self._passes_inline(
                response_headers
            ):
                LOG.info(
                    "CDP inline response passed through uncaptured: the relay can't replay it",
                    resource_type=resource_type,
                    content_length=response_headers.get("content-length"),
                )
                await self._continue_response(cdp_session, request_id)
            elif is_download_response(response_headers, response_status, resource_type):
                LOG.info(
                    "CDP download response detected",
                    resource_type=resource_type,
                    status_code=response_status,
                    content_type=response_headers.get("content-type", ""),
                    content_disposition=response_headers.get("content-disposition", ""),
                )
                await self._handle_download(
                    cdp_session,
                    request_id,
                    url,
                    response_headers,
                    response_status,
                    raw_response_headers,
                    artifact_scope_generation,
                )
            else:
                await self._continue_response(cdp_session, request_id)
        except Exception as e:
            if _is_stale_interception_error(e):
                # The interception was resolved/cancelled or its target detached before we
                # responded (SKY-11964). Retrying continue/fulfill would fail identically, so
                # drop it quietly — real download flows aren't stalled by a request that no
                # longer exists.
                LOG.debug(
                    "CDP interception went stale before response (benign race)",
                    request_id=request_id,
                    error_type=type(e).__name__,
                )
                return
            LOG.error(
                "Error handling CDP request",
                request_id=request_id,
                error_type=type(e).__name__,
            )
            # For Response-stage errors (e.g. download handling failed), try to let the
            # response through so the request doesn't hang indefinitely.
            # Request-stage errors don't need recovery here — either continueRequest already
            # succeeded (and retrying would fail on an already-continued request), or it
            # failed (and retrying the same call won't help).
            if response_status is not None:
                try:
                    await self._continue_response(cdp_session, request_id)
                except Exception:
                    pass

    async def _continue_response(self, cdp_session: CDPSession, request_id: str) -> None:
        """Let a non-download response pass through to the browser."""
        await cdp_session.send("Fetch.continueResponse", {"requestId": request_id})

    async def _handle_download(
        self,
        cdp_session: CDPSession,
        request_id: str,
        url: str,
        headers: dict[str, str],
        response_status: int,
        raw_response_headers: list[dict[str, str]],
        artifact_scope_generation: int | None = None,
        admission: BrowserResponseAdmission | None = None,
    ) -> None:
        """Capture a download to disk and complete the browser side.

        Small responses (< STREAM_TO_DISK_THRESHOLD_BYTES) are buffered and replayed to the browser
        unchanged. Large responses stream straight to a temp file and are fulfilled with an empty body,
        so the browser never materializes a large base64 payload (the OOM in SKY-12642)."""
        if artifact_scope_generation is None:
            artifact_scope_generation = self._artifact_scope_generation
        if not self._artifact_scope_is_active(artifact_scope_generation):
            LOG.warning("CDP download scope changed before capture; passing response through")
            await self._continue_response(cdp_session, request_id)
            return

        # Mark before any cap fast-fail so Browser.downloadWillBegin cannot race to re-fetch the same body.
        self._downloaded_urls.add(url)
        self._response_captures.pop(url, None)
        registration = self._active_request_interceptors.get(cdp_session)
        if registration is not None:
            self._download_urls_by_page.setdefault(registration[0], []).append(url)
        content_length = _parse_content_length(headers)
        raw_filename = extract_filename(headers, url)
        attempt = self._new_download_attempt(
            content_length, failure_key=_download_failure_key(raw_filename, url), response_url=url
        )
        if attempt is None:
            await self._fail_request(cdp_session, request_id, url=url)
            return
        if not self._output_dir:
            LOG.warning("CDP download intercepted but no output_dir set, passing through")
            self._record_download_failure(attempt, "capture_failed")
            await self._continue_response(cdp_session, request_id)
            return

        content_type = _normalized_content_type(headers.get("content-type", ""))
        try:
            save_path, filename = self._resolve_save_path(raw_filename, content_type)
            claimed_filename = filename if raw_filename else ""
        except (OSError, ValueError) as error:
            LOG.error("Unsafe CDP download output path", error_type=type(error).__name__)
            self._downloaded_urls.add(url)
            self._record_download_failure(attempt, "capture_failed")
            await self._fail_request(cdp_session, request_id, url=url)
            return

        LOG.info(
            "CDP download detected",
            filename=filename,
            content_type=content_type,
            content_length=content_length,
        )

        t0 = time.monotonic()
        remaining_run_bytes = max(0, MAX_RUN_DOWNLOAD_BYTES - self._run_download_bytes)
        stream_max_bytes = min(MAX_FILE_SIZE_BYTES, MAX_STREAMED_FILE_SIZE_BYTES, remaining_run_bytes)
        stream_limit_reason = (
            "run_size_limit"
            if remaining_run_bytes < min(MAX_FILE_SIZE_BYTES, MAX_STREAMED_FILE_SIZE_BYTES)
            else "file_size_limit"
        )
        if content_length is not None and content_length > stream_max_bytes:
            self._record_download_failure(attempt, stream_limit_reason)
            await self._fail_request(cdp_session, request_id, filename=filename, url=url)
            return

        # Known-large → stream to disk from the first chunk. Unknown/known-small → buffer, but spill to
        # disk the instant streamed bytes cross the threshold (never assume a missing/lying size is small).
        start_on_disk = content_length is not None and content_length >= STREAM_TO_DISK_THRESHOLD_BYTES

        # Serialize extraction so only one download streams/buffers at a time per interceptor: concurrent
        # captures cannot each write up to the cap and exhaust the worker's ephemeral disk. This capture
        # runs inside a _cdp_handler_task, which settle drains to quiescence — so a queued/scheduled capture
        # is waited on before artifact collection even before it owns a .crdownload. The lock releases on
        # every exit (success, error, abort, cancellation).
        try:
            async with self._download_extraction_lock:
                if not self._artifact_scope_is_active(artifact_scope_generation) or (
                    admission is not None and not admission.is_active()
                ):
                    await self._continue_response(cdp_session, request_id)
                    return
                try:
                    try:
                        outcome = await self._stream_response_body(
                            cdp_session,
                            request_id,
                            save_path,
                            content_type=content_type,
                            status_code=response_status,
                            claimed_filename=claimed_filename,
                            start_on_disk=start_on_disk,
                            artifact_scope_generation=artifact_scope_generation,
                            max_size_bytes=stream_max_bytes,
                            admission=admission,
                        )
                    except _StreamAborted as e:
                        LOG.error(
                            "CDP download exceeds stream cap, aborting",
                            filename=filename,
                            total_bytes=e.total_bytes,
                            cap=e.max_size_bytes,
                        )
                        self._record_download_failure(attempt, stream_limit_reason)
                        await self._fail_request(cdp_session, request_id, filename=filename, url=url)
                        return
                    except _StreamStartError as e:
                        # The body was never taken. We do NOT fall back to getResponseBody: it returns the whole
                        # decoded body in one shot, so a lying/understated Content-Length could materialize an
                        # unbounded payload and OOM the process — the exact failure this streaming path removes.
                        # Fail the request instead so nothing is ever materialized.
                        cause = e.__cause__ or e
                        LOG.error(
                            "takeResponseBodyAsStream failed, failing request (no whole-body fallback)",
                            filename=filename,
                            error_type=type(cause).__name__,
                            error_detail=_redacted_cdp_error_detail(cause),
                            status_code=response_status,
                        )
                        self._record_download_failure(attempt, "capture_failed")
                        await self._fail_request(cdp_session, request_id, filename=filename, url=url)
                        return
                except Exception as e:
                    # The stream was taken and then failed mid-body (body consumed → continueResponse invalid).
                    LOG.error(
                        "Failed to extract CDP download",
                        filename=filename,
                        content_type=content_type,
                        content_length=content_length,
                        error_type=type(e).__name__,
                    )
                    self._record_download_failure(attempt, "capture_failed")
                    await self._fail_request(cdp_session, request_id, filename=filename, url=url)
                    return

                if not self._reserve_download_bytes(attempt, outcome.total_bytes):
                    if outcome.save_path is not None and not outcome.duplicate:
                        outcome.save_path.unlink(missing_ok=True)
                    await self._fail_request(cdp_session, request_id, filename=filename, url=url)
                    return
                await self._finalize_download(
                    cdp_session,
                    request_id,
                    response_status,
                    raw_response_headers,
                    outcome,
                    save_path,
                    filename,
                    content_type,
                    response_status,
                    claimed_filename,
                    url,
                    t0,
                    artifact_scope_generation,
                    attempt,
                    admission,
                )
        finally:
            # Reservation precedes the lock; settle queued revocation and cancellation too.
            self._record_download_failure(attempt, "capture_failed")

    async def _fulfill_with_body(
        self,
        cdp_session: CDPSession,
        request_id: str,
        response_status: int,
        raw_response_headers: list[dict[str, str]],
        body: bytes,
    ) -> None:
        """Fulfill a request by replaying the original response with the extracted body.

        This allows both server-side capture AND browser-side download to happen.
        """
        await asyncio.wait_for(
            cdp_session.send(
                "Fetch.fulfillRequest",
                {
                    "requestId": request_id,
                    "responseCode": response_status,
                    "responseHeaders": raw_response_headers,
                    "body": base64.b64encode(body).decode(),
                },
            ),
            timeout=STREAM_IO_READ_TIMEOUT_SECONDS,
        )

    def _captures_browser_response(self, headers: dict[str, str], status: int, resource_type: str) -> bool:
        if not is_download_response(headers, status, resource_type):
            return False
        return not self._passes_inline(headers)

    def _passes_inline(self, headers: dict[str, str]) -> bool:
        """An inline PDF that may decode past the replay bound goes to the browser untouched so Chrome still renders it;
        every other download type is captured, since Chrome would only try (and be denied) to download it."""
        if self._replay_attachments or self._max_replay_body_bytes is None:
            return False
        if headers.get("content-disposition", "").strip().lower().startswith("attachment"):
            return False
        if _normalized_content_type(headers.get("content-type", "")) != "application/pdf":
            return False
        if headers.get("content-encoding", "identity").strip().lower() not in ("", "identity"):
            return True
        length = _parse_content_length(headers)
        return length is None or length > self._max_replay_body_bytes

    def _should_replay_body(self, body: bytes, raw_response_headers: list[dict[str, str]]) -> bool:
        if self._max_replay_body_bytes is not None and len(body) > self._max_replay_body_bytes:
            return False
        if not self._replay_attachments:
            disposition = _parse_headers(raw_response_headers).get("content-disposition", "")
            if disposition.strip().lower().startswith("attachment"):
                return False
        return True

    async def _fulfill_without_body(
        self,
        cdp_session: CDPSession,
        request_id: str,
        response_status: int,
        raw_response_headers: list[dict[str, str]],
    ) -> None:
        """Fulfill a captured download with an empty body (Content-Length forced to 0).

        The bytes are already on disk and the browser download is denied, so the browser never needs
        them. A stale non-zero Content-Length — or a Content-Encoding/Transfer-Encoding for a body that
        is not there — would make the browser wait for or try to decode bytes that never arrive, so
        those headers are dropped. Content-Disposition is deliberately kept: dropping it turns an empty
        200 on a Document request into a committed navigation to a blank page.
        """
        dropped = {"content-length", "content-encoding", "transfer-encoding", "content-range"}
        response_headers = [h for h in raw_response_headers if h.get("name", "").lower() not in dropped]
        response_headers.append({"name": "Content-Length", "value": "0"})
        await asyncio.wait_for(
            cdp_session.send(
                "Fetch.fulfillRequest",
                {
                    "requestId": request_id,
                    "responseCode": response_status,
                    "responseHeaders": response_headers,
                    "body": "",
                },
            ),
            timeout=STREAM_IO_READ_TIMEOUT_SECONDS,
        )

    async def _fail_request(
        self,
        cdp_session: CDPSession,
        request_id: str,
        *,
        filename: str = "",
        url: str = "",
        error_reason: str = "Aborted",
    ) -> None:
        """Terminate a paused download whose body was taken or is oversized.

        Once the response body stream is taken, Fetch.continueResponse is invalid, so failRequest is the
        sanctioned way to end the request without a hung Fetch or browser materialization. errorReason
        "Aborted" makes an aborted Document navigation silently ignored rather than painting an error page.
        """
        try:
            await asyncio.wait_for(
                cdp_session.send("Fetch.failRequest", {"requestId": request_id, "errorReason": error_reason}),
                timeout=STREAM_IO_READ_TIMEOUT_SECONDS,
            )
        except Exception as e:
            if _is_stale_interception_error(e):
                LOG.debug(
                    "failRequest hit stale interception (benign race)",
                    filename=filename,
                    error_type=type(e).__name__,
                )
            else:
                LOG.warning("failRequest failed", filename=filename, error_type=type(e).__name__)

    async def _finalize_download(
        self,
        cdp_session: CDPSession,
        request_id: str,
        response_status: int,
        raw_response_headers: list[dict[str, str]],
        outcome: _StreamOutcome,
        save_path: Path,
        filename: str,
        content_type: str,
        status_code: int,
        claimed_filename: str,
        url: str,
        t0: float,
        artifact_scope_generation: int,
        attempt: _DownloadAttempt,
        admission: BrowserResponseAdmission | None = None,
    ) -> None:
        """Persist a buffered body (if any) and complete the browser side: empty fulfill for large
        downloads, full replay for small ones."""
        duplicate = outcome.duplicate
        if outcome.mode == "buffered":
            data = outcome.data or b""
            try:
                save_path = self._free_save_path(save_path, data)
                # Off-loop the write so a large buffered body never blocks the event loop,
                # matching the data-URL path (_download_data_url).
                published, cancelled = await self._run_data_worker(
                    self._atomically_write_bytes,
                    save_path,
                    data,
                    artifact_scope_generation,
                    content_type,
                    status_code,
                    claimed_filename,
                    admission,
                    True,
                )
            except _DownloadScopeInvalidated:
                LOG.warning("CDP download scope changed before buffered publication; failing request")
                self._record_download_failure(attempt, "capture_failed")
                await self._fail_request(cdp_session, request_id)
                return
            except Exception as e:
                LOG.error("Failed to save CDP download", filename=filename, error_type=type(e).__name__)
                self._record_download_failure(attempt, "capture_failed")
                await self._fail_request(cdp_session, request_id, filename=filename, url=url)
                return
            duplicate = published is False
            elapsed_ms = (time.monotonic() - t0) * 1000
            LOG.info(
                "CDP download deduplicated" if duplicate else "CDP download saved",
                filename=filename,
                size=len(data),
                duration_ms=round(elapsed_ms, 1),
                save_path=str(save_path),
                extraction_method="buffered",
                download_index=self._download_index,
            )
            body: bytes | None = data
        else:
            save_path = outcome.save_path or save_path
            elapsed_ms = (time.monotonic() - t0) * 1000
            LOG.info(
                "CDP download deduplicated" if duplicate else "CDP download saved",
                filename=filename,
                size=outcome.total_bytes,
                duration_ms=round(elapsed_ms, 1),
                save_path=str(save_path),
                extraction_method="streamed",
                download_index=self._download_index,
            )
            body = None

        if duplicate:
            self._discard_duplicate_download(attempt, save_path)
        else:
            self._record_download_saved(attempt, save_path)
        if outcome.mode == "buffered" and cancelled:
            raise asyncio.CancelledError

        try:
            if body is None or not self._should_replay_body(body, raw_response_headers):
                await self._fulfill_without_body(cdp_session, request_id, response_status, raw_response_headers)
            else:
                await self._fulfill_with_body(cdp_session, request_id, response_status, raw_response_headers, body)
        except Exception as e:
            # The file is already saved; only the browser-side completion failed. A stale interception
            # here (target navigated/closed) is a benign race, not an error.
            if _is_stale_interception_error(e):
                LOG.debug(
                    "fulfillRequest hit stale interception after download (benign race)",
                    filename=filename,
                    error_type=type(e).__name__,
                )
            else:
                LOG.warning("fulfillRequest failed after download", filename=filename, error_type=type(e).__name__)

    def _open_stream_temp_file(self, save_path: Path) -> _ConfinedTemporaryFile:
        """Open a descriptor-bound ``.crdownload`` temp file for streaming (hard-link publication;
        the suffix also makes the download waiter block until the stream completes)."""
        return self._open_confined_temporary_file(save_path)

    @staticmethod
    def _write_chunks(handle: IO[bytes], chunks: list[bytes]) -> None:
        for chunk in chunks:
            handle.write(chunk)

    async def _stream_response_body(
        self,
        cdp_session: CDPSession,
        request_id: str,
        save_path: Path,
        *,
        content_type: str,
        status_code: int,
        claimed_filename: str,
        start_on_disk: bool,
        artifact_scope_generation: int,
        max_size_bytes: int | None = None,
        admission: BrowserResponseAdmission | None = None,
    ) -> _StreamOutcome:
        """Read the response body via Fetch.takeResponseBodyAsStream + IO.read into either memory
        (small) or a temp file (large), enforcing the threshold and hard cap.

        Buffered chunks spill to a temp file the moment total bytes cross STREAM_TO_DISK_THRESHOLD_BYTES,
        after which no whole-body ``bytes`` is ever built. Raises _StreamStartError if the stream can't be
        taken (body untouched) and _StreamAborted if the cap is exceeded (temp cleaned up)."""
        if max_size_bytes is None:
            max_size_bytes = MAX_STREAMED_FILE_SIZE_BYTES
        if not self._artifact_scope_is_active(artifact_scope_generation) or (
            admission is not None and not admission.is_active()
        ):
            raise _DownloadScopeInvalidated

        async def send_settled(method: str, params: dict[str, Any]) -> dict[str, Any]:
            # A disconnect cancels a pending stream command just as it rejects the reply, and Playwright leaves a reply
            # unretrieved when the cancel lands right after it, so the send runs in a task nothing cancels and a cancel
            # only ends this wait. Shield stops observing that task once cancelled, so the callback retrieves it.
            sending = asyncio.ensure_future(cdp_session.send(method, params))
            _SETTLING_STREAM_SENDS.add(sending)
            sending.add_done_callback(_SETTLING_STREAM_SENDS.discard)
            sending.add_done_callback(lambda done: done.cancelled() or done.exception())
            return await asyncio.shield(sending)

        async def send_stream_command(method: str, params: dict[str, Any]) -> dict[str, Any]:
            if not self._artifact_scope_is_active(artifact_scope_generation):
                raise _DownloadScopeInvalidated
            if admission is not None and method == "Fetch.takeResponseBodyAsStream":
                if not await admission.refresh():
                    raise _DownloadScopeInvalidated
                admission.stream_taken = True
            self._check_response_admission(admission)
            return await send_settled(method, params)

        try:
            result = await asyncio.wait_for(
                cancellable_driver_call(
                    lambda: send_stream_command("Fetch.takeResponseBodyAsStream", {"requestId": request_id})
                ),
                timeout=STREAM_IO_READ_TIMEOUT_SECONDS,
            )
            stream_handle = result["stream"]
        except Exception as e:
            raise _StreamStartError() from e

        close_task: asyncio.Task[None] | None = None

        async def issue_close() -> None:
            owner = asyncio.current_task()

            def disconnected(*_: object) -> None:
                if owner is not None:
                    owner.cancel()

            if admission is not None:
                admission.owner.browser.on("disconnected", disconnected)
                admission.owner.context.on("close", disconnected)
            try:
                if admission is not None and not admission.owner.browser.is_connected():
                    return
                await asyncio.wait_for(
                    cancellable_driver_call(lambda: send_settled("IO.close", {"handle": stream_handle})),
                    timeout=STREAM_IO_READ_TIMEOUT_SECONDS,
                )
            except Exception:
                pass
            finally:
                if admission is not None:
                    admission.owner.browser.remove_listener("disconnected", disconnected)
                    admission.owner.context.remove_listener("close", disconnected)

        async def close_stream() -> None:
            nonlocal close_task
            if close_task is None:
                if admission is not None and not admission.owner.browser.is_connected():
                    return
                close_task = asyncio.create_task(issue_close())
            cancelled = False
            # Cancellation must not abandon a protocol reply that disconnect may already have completed.
            while not close_task.done():
                try:
                    await asyncio.shield(close_task)
                except asyncio.CancelledError:
                    cancelled = True
            close_task.result()
            if cancelled:
                raise asyncio.CancelledError

        buffer: list[bytes] | None = None if start_on_disk else []
        temp_file: _ConfinedTemporaryFile | None = None
        total = 0

        try:
            if start_on_disk:
                temp_file = self._open_stream_temp_file(save_path)

            while True:
                if not self._artifact_scope_is_active(artifact_scope_generation) or (
                    admission is not None and not admission.is_active()
                ):
                    raise _DownloadScopeInvalidated
                # Bound each read so a stalled IO.read can't hold the extraction lock (and hang teardown's
                # drain) indefinitely; on timeout the stream is aborted and the temp cleaned up in finally.
                read_result = await asyncio.wait_for(
                    cancellable_driver_call(
                        lambda: send_stream_command(
                            "IO.read", {"handle": stream_handle, "size": STREAM_IO_READ_CHUNK_SIZE}
                        )
                    ),
                    timeout=STREAM_IO_READ_TIMEOUT_SECONDS,
                )
                data = read_result.get("data", "")
                if not self._artifact_scope_is_active(artifact_scope_generation) or (
                    admission is not None and not admission.is_active()
                ):
                    raise _DownloadScopeInvalidated
                is_base64 = read_result.get("base64Encoded", False)
                eof = read_result.get("eof", False)

                if data:
                    chunk = base64.b64decode(data) if is_base64 else data.encode("utf-8")
                    total += len(chunk)
                    if total > max_size_bytes:
                        raise _StreamAborted(total, max_size_bytes)

                    if temp_file is None:
                        assert buffer is not None
                        buffer.append(chunk)
                        if total >= STREAM_TO_DISK_THRESHOLD_BYTES:
                            # Spill to disk: this one-shot flush writes the whole buffered ≤64 MiB in a
                            # single loop iteration (no interleaved IO.read await), so off-load it via
                            # _run_data_worker to keep it off the event loop. The worker is shielded, so
                            # on cancellation the write finishes before the sync finally removes the temp.
                            temp_file = self._open_stream_temp_file(save_path)
                            spilled, buffer = buffer, None
                            _, cancelled = await self._run_data_worker(self._write_chunks, temp_file.handle, spilled)
                            # Release the spilled chunks (up to the threshold) now they are on disk, so a
                            # slow subsequent stream never retains a whole buffered copy in memory.
                            del spilled
                            if cancelled:
                                raise asyncio.CancelledError
                    else:
                        temp_file.handle.write(chunk)

                if eof:
                    break

            # Close the remote stream before publishing the final path. This leaves no await between
            # publication and returning the outcome, so cancellation cannot leave a saved file uncounted.
            await close_stream()

            if temp_file is not None:
                temp_file.handle.flush()
                save_path = self._free_save_path(save_path, temp_file.handle)
                published = self._publish_confined_temporary_file(
                    temp_file,
                    save_path.name,
                    content_type,
                    status_code,
                    claimed_filename,
                    streamed=True,
                    artifact_scope_generation=artifact_scope_generation,
                    admission=admission,
                    deduplicate=True,
                )
                return _StreamOutcome(
                    mode="streamed", data=None, save_path=save_path, total_bytes=total, duplicate=not published
                )
            return _StreamOutcome(mode="buffered", data=b"".join(buffer or []), save_path=None, total_bytes=total)
        finally:
            # Sync cleanup first (uninterruptible): close the temp handle and remove any unfinalized temp
            # file, so no partial artifact survives an error, abort, or cancellation. Publication creates
            # the final hard link; the temporary name is always removed here.
            if temp_file is not None:
                try:
                    self._cleanup_confined_temporary_file(temp_file)
                except Exception:
                    pass
            await close_stream()


@asynccontextmanager
async def settle_browser_downloads_for_context(
    browser_context: BrowserContext | None, *, keep_producers: bool = False
) -> AsyncIterator[None]:
    interceptor: CDPDownloadInterceptor | None = (
        getattr(browser_context, "_skyvern_cdp_download_interceptor", None) if browser_context is not None else None
    )
    if interceptor is None:
        yield
        return
    # Existing callers keep their exact call; only a caller that keeps producers passes the flag.
    async with interceptor.settle_browser_downloads(**({"keep_producers": True} if keep_producers else {})):
        yield


async def false_click_download_attribution_is_quiescent(browser_context: BrowserContext | None) -> bool:
    """Bounded pre-action quiescence gate for the v4 false-click download lifecycle. True when no
    interceptor is bound (no queued handler can mint a misattributable file) or the bound interceptor
    proves quiescence within one admission grace; False fails the caller open."""
    interceptor = (
        getattr(browser_context, "_skyvern_cdp_download_interceptor", None) if browser_context is not None else None
    )
    if not isinstance(interceptor, CDPDownloadInterceptor):
        return True
    return await interceptor.prove_pre_action_download_quiescence()


def is_monitoring_browser_downloads_for_context(browser_context: BrowserContext | None) -> bool:
    interceptor = (
        getattr(browser_context, "_skyvern_cdp_download_interceptor", None) if browser_context is not None else None
    )
    return isinstance(interceptor, CDPDownloadInterceptor) and interceptor.is_monitoring_browser_downloads()


def has_download_interceptor_for_context(browser_context: BrowserContext | None) -> bool:
    interceptor = (
        getattr(browser_context, "_skyvern_cdp_download_interceptor", None) if browser_context is not None else None
    )
    return isinstance(interceptor, CDPDownloadInterceptor)


def publish_download_bytes_for_context(
    browser_context: BrowserContext | None,
    data: bytes | bytearray,
    suggested_filename: str,
    content_type: str = "",
) -> tuple[bool, Path | None]:
    interceptor = (
        getattr(browser_context, "_skyvern_cdp_download_interceptor", None) if browser_context is not None else None
    )
    if not isinstance(interceptor, CDPDownloadInterceptor):
        return False, None
    return True, interceptor.publish_download_bytes(data, suggested_filename, content_type)


def begin_requested_download_for_context(browser_context: BrowserContext | None) -> int | None:
    interceptor = (
        getattr(browser_context, "_skyvern_cdp_download_interceptor", None) if browser_context is not None else None
    )
    return interceptor.begin_requested_download() if isinstance(interceptor, CDPDownloadInterceptor) else None


def finish_requested_download_for_context(
    browser_context: BrowserContext | None,
    token: int | None,
) -> dict[str, Any] | None:
    if browser_context is None or token is None:
        return None
    interceptor = getattr(browser_context, "_skyvern_cdp_download_interceptor", None)
    if not isinstance(interceptor, CDPDownloadInterceptor):
        return None
    error = interceptor.finish_requested_download(token, include_failure_keys=True)
    context = skyvern_context.current()
    if error is not None:
        failure_keys = error.pop("_failure_keys", [])
        has_unkeyed_failure = error.pop("_has_unkeyed_failure", False)
        if context is not None and context.task_id:
            for failure_key in failure_keys:
                context.record_download_failure(context.task_id, error["reasoning"], failure_key)
            if not failure_keys or has_unkeyed_failure:
                context.record_download_failure(context.task_id, error["reasoning"])
    return error


DOWNLOAD_CAPTURE_UNAVAILABLE_REASON = "Downloads could not be captured in this browser, so no file was saved."


def mark_download_capture_unavailable(browser_context: BrowserContext) -> None:
    browser_context._skyvern_download_capture_unavailable = True  # type: ignore[attr-defined]


def download_capture_unavailable(browser_context: BrowserContext | None) -> bool:
    return getattr(browser_context, "_skyvern_download_capture_unavailable", False) is True


def consume_unsolicited_download_error_for_context(browser_context: BrowserContext | None) -> dict[str, Any] | None:
    interceptor = (
        getattr(browser_context, "_skyvern_cdp_download_interceptor", None) if browser_context is not None else None
    )
    return interceptor.consume_unsolicited_download_error() if isinstance(interceptor, CDPDownloadInterceptor) else None


def download_urls_for_page(browser_context: BrowserContext | None, page: Page) -> list[str] | None:
    """URLs of the downloads the interceptor has started saving from responses to this page, oldest first; one is
    listed before its response is fulfilled, so a slow attachment shows while its navigation is still waiting."""
    interceptor = _interceptor_for_context(browser_context)
    return interceptor.download_urls_for_page(page) if interceptor is not None else None


def _interceptor_for_context(browser_context: BrowserContext | None) -> CDPDownloadInterceptor | None:
    interceptor = (
        getattr(browser_context, "_skyvern_cdp_download_interceptor", None) if browser_context is not None else None
    )
    return interceptor if isinstance(interceptor, CDPDownloadInterceptor) else None


def browser_download_monitor_for_context(browser_context: BrowserContext | None) -> CDPDownloadInterceptor | None:
    interceptor = _interceptor_for_context(browser_context)
    return interceptor if interceptor is not None and interceptor.is_monitoring_browser_downloads() else None


def set_replay_candidate_mode_for_context(browser_context: BrowserContext | None, enabled: bool) -> bool:
    interceptor = _interceptor_for_context(browser_context)
    return interceptor.set_replay_candidate_mode(enabled) if interceptor is not None else False


# The holds the current run scope began, on whichever contexts it was handed, so it ends exactly those when it exits.
_REPLAY_CANDIDATE_HOLDS: ContextVar[list[BrowserContext] | None] = ContextVar("replay_candidate_holds", default=None)


@contextmanager
def replay_candidate_holds(*, own: bool) -> Iterator[None]:
    """A run scope whose holds end when it exits. `own` gives it a frame of its own; otherwise it joins an open one."""
    if not own and _REPLAY_CANDIDATE_HOLDS.get() is not None:
        yield
        return
    holds: list[BrowserContext] = []
    token = _REPLAY_CANDIDATE_HOLDS.set(holds)
    try:
        yield
    finally:
        end_replay_candidate_holds()
        _REPLAY_CANDIDATE_HOLDS.reset(token)


def begin_replay_candidate_hold(browser_context: BrowserContext | None) -> bool:
    """Holds candidates on `browser_context`; True when the caller must end the hold itself, as no run scope is open."""
    if not set_replay_candidate_mode_for_context(browser_context, True):
        return False
    holds = _REPLAY_CANDIDATE_HOLDS.get()
    if holds is None:
        return True
    assert browser_context is not None
    holds.append(browser_context)
    return False


def end_replay_candidate_holds() -> None:
    holds = _REPLAY_CANDIDATE_HOLDS.get()
    while holds:
        set_replay_candidate_mode_for_context(holds.pop(), False)


def replay_candidates_for_context(browser_context: BrowserContext | None) -> dict[str, str]:
    interceptor = _interceptor_for_context(browser_context)
    return interceptor.replay_candidates() if interceptor is not None else {}


def resolve_replay_candidates_for_context(
    browser_context: BrowserContext | None, accepted: frozenset[str]
) -> list[str]:
    interceptor = _interceptor_for_context(browser_context)
    return interceptor.resolve_replay_candidates(accepted) if interceptor is not None else []


def download_tally_for_context(browser_context: BrowserContext | None) -> DownloadTally | None:
    interceptor = (
        getattr(browser_context, "_skyvern_cdp_download_interceptor", None) if browser_context is not None else None
    )
    return interceptor.download_tally() if isinstance(interceptor, CDPDownloadInterceptor) else None


def record_download_artifact_outcome_for_context(
    browser_context: BrowserContext | None,
    *,
    registered_file_count: int,
    outcome: Literal["registered", "partial", "failed", "unknown"],
    error: str | None = None,
    captured_file_count: int | None = None,
) -> tuple[Literal["registered", "partial", "failed", "unknown"], str | None] | None:
    interceptor = (
        getattr(browser_context, "_skyvern_cdp_download_interceptor", None) if browser_context is not None else None
    )
    if isinstance(interceptor, CDPDownloadInterceptor):
        return interceptor.record_artifact_outcome(
            registered_file_count=registered_file_count,
            outcome=outcome,
            error=error,
            captured_file_count=captured_file_count,
        )
    return None


async def disable_download_interceptor_for_context(browser_context: BrowserContext | None) -> None:
    if browser_context is None:
        return
    interceptor: CDPDownloadInterceptor | None = getattr(browser_context, "_skyvern_cdp_download_interceptor", None)
    if interceptor is None:
        return
    browser_context._skyvern_cdp_download_interceptor = None  # type: ignore[attr-defined]
    await interceptor.disable()


async def bind_download_interceptor_to_context(
    interceptor: CDPDownloadInterceptor,
    browser_context: BrowserContext,
    *,
    enable_page_interception: bool = True,
) -> None:
    binding = interceptor.bind_to_context(
        browser_context,
        enable_page_interception=enable_page_interception,
    )
    if inspect.isawaitable(binding):
        await binding

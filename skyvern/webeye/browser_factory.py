from __future__ import annotations

import asyncio
import functools
import json
import os
import pathlib
import platform
import re
import shutil
import socket
import subprocess
import time
import uuid
import weakref
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Awaitable, Callable, ClassVar, Literal, Mapping, Protocol, cast
from urllib.parse import parse_qsl, urlparse

import psutil
import structlog
import websockets
from playwright.async_api import (
    Browser,
    BrowserContext,
    ConsoleMessage,
    Download,
)
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import (
    Page,
    Playwright,
    Request,
    Route,
    Video,
)

from skyvern.config import settings
from skyvern.constants import (
    BROWSER_DOWNLOAD_TIMEOUT,
    BROWSER_DOWNLOADING_SUFFIX,
    SAVE_DOWNLOADED_FILES_TIMEOUT,
    SKYVERN_DIR,
)
from skyvern.exceptions import (
    BrowserSettingsUnsupported,
    DesktopMachineBrowserUnavailable,
    UnknownBrowserType,
    UnknownErrorWhileCreatingBrowserContext,
)
from skyvern.forge import app
from skyvern.forge.sdk.api.files import (
    discard_temp_working_dir,
    get_current_run_dir,
    get_download_dir,
    is_temp_working_dir,
    make_run_temp_directory,
    resolve_run_download_id,
)
from skyvern.forge.sdk.artifact.storage.base import BrowserProfileSnapshot
from skyvern.forge.sdk.artifact.storage.local import LocalStorage
from skyvern.forge.sdk.browser_network_egress_monitor import BrowserNetworkEgressMonitor
from skyvern.forge.sdk.core.aiohttp_helper import aiohttp_get_json
from skyvern.forge.sdk.core.hashing import diagnostic_fingerprint
from skyvern.forge.sdk.core.http_request_authorization import (
    RunScopedRedirectHopAuthorizer,
    deny_unenrolled_redirect_hop,
)
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext, _file_identity, current, ensure_context
from skyvern.forge.sdk.services.file_download_utils import publish_unique_download
from skyvern.schemas.runs import ProxyLocation, ProxyLocationInput, get_tzinfo_from_proxy
from skyvern.utils.url_validators import redact_url_query, redacted_url_origin, signed_url_ttl_remaining_seconds
from skyvern.webeye import internal_address_rules
from skyvern.webeye.attach_only import forbid
from skyvern.webeye.attach_only import is_enforcing as attach_only_enforcing
from skyvern.webeye.browser_acquisition_sample import (
    ACQUIRE_MODE_ATTACH,
    ACQUIRE_MODE_CREATE,
    note_resolved_acquire_mode,
)
from skyvern.webeye.browser_artifacts import BrowserArtifacts, DownloadBinding, VideoArtifact
from skyvern.webeye.browser_engine import BrowserEngineBootstrapError
from skyvern.webeye.cdp_connection import (
    build_cdp_connect_headers,
)
from skyvern.webeye.cdp_connection import connect_over_cdp_with_diagnostics as _connect_over_cdp_with_diagnostics
from skyvern.webeye.cdp_connection import (
    merge_cdp_connect_headers,
    parse_default_cdp_connect_headers,
    redact_cdp_url,
)
from skyvern.webeye.cdp_download_interceptor import (
    CDPDownloadInterceptor,
    bind_download_interceptor_to_context,
    browser_saved_download_name,
    monitor_saved_download_name,
)
from skyvern.webeye.cdp_retry import connect_over_checked_cdp_address
from skyvern.webeye.dialog_handler import set_dialog_handler
from skyvern.webeye.display_recorder import (
    DisplayRecorderAcquisition,
    carry_display_recording,
    prepare_local_display_recording,
    release_display_recorder,
    release_started_display_recording,
)
from skyvern.webeye.frame_documents import ensure_frame_document_recorder
from skyvern.webeye.native_downloads import (
    DOWNLOAD_FAILURE_READ_TIMEOUT_SECONDS,
    NativeDownloadAttempt,
    NativeDownloads,
    SavedDownload,
    native_downloads_for_context,
    record_listener_save,
    record_named_download,
)
from skyvern.webeye.playwright_input import register_playwright_input_context
from skyvern.webeye.profile_cookie_merge import clear_banked_cookies
from skyvern.webeye.profile_download_state import strip_download_history_state
from skyvern.webeye.session_cookies import (
    restore_banked_cookies,
    restore_session_cookies,
    restore_signin_cookies,
)
from skyvern.webeye.site_storage import restore_signin_storage

LOG = structlog.get_logger()


BrowserCleanupFunc = Callable[[], Awaitable[None]] | None
# Playwright defaults a ".har" path to content="embed", which holds every response body in the driver's
# JS heap for the life of the context and serializes them all in one JSON.stringify at close, so long runs
# blow the ~3 GB V8 heap there and the driver dies with every task on it. "omit" keeps the HAR bounded by
# request count instead.
HAR_CONTENT_POLICY: Literal["omit"] = "omit"
# Header to signal fresh browser context creation (stripped before sending to websites)
# When set to "true", creates a new incognito-like context instead of reusing existing ones
FRESH_CONTEXT_HEADER = "X-Skyvern-Fresh-Context"


@dataclass
class ParsedBrowserHeaders:
    """Result of parsing extra HTTP headers for internal Skyvern headers."""

    headers: dict[str, str]  # Headers to pass to browser (internal headers stripped)
    use_fresh_context: bool  # Whether to create a fresh browser context
    enable_download: bool  # Whether download interception is enabled


def parse_extra_headers(extra_http_headers: dict[str, str] | None) -> ParsedBrowserHeaders:
    """Parse extra HTTP headers and extract internal Skyvern headers.

    Extracts internal headers (case-insensitive) and returns a copy of headers
    without them, along with the extracted values.

    Args:
        extra_http_headers: Original headers dict (not mutated)

    Returns:
        ParsedBrowserHeaders with stripped headers and extracted values
    """
    headers: dict[str, str] = {}
    use_fresh_context = False
    enable_download = False

    if extra_http_headers:
        for key, value in extra_http_headers.items():
            key_lower = key.lower()
            if key_lower == FRESH_CONTEXT_HEADER.lower():
                use_fresh_context = value.lower() == "true"
            elif key_lower == "enable_download":
                enable_download = bool(value)
            else:
                headers[key] = value

    return ParsedBrowserHeaders(
        headers=headers,
        use_fresh_context=use_fresh_context,
        enable_download=enable_download,
    )


# RFC 7230 field-name token: the only characters Chromium accepts in a header name.
_VALID_HEADER_NAME_RE = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")
# Chromium rejects the whole batch if any value carries these header-injection chars.
_INVALID_HEADER_VALUE_RE = re.compile(r"[\r\n\x00]")


def sanitize_browser_headers(headers: dict[str, str] | None) -> dict[str, str] | None:
    """Drop entries whose name or value is malformed, so one bad header can't make Chromium
    reject the whole Network.setExtraHTTPHeaders batch and fail the launch."""
    if not headers:
        return None
    sanitized: dict[str, str] = {}
    for name, value in headers.items():
        if not isinstance(name, str) or not _VALID_HEADER_NAME_RE.fullmatch(name):
            LOG.warning("Dropping invalid extra HTTP header name before browser launch", header_name=name)
            continue
        if not isinstance(value, str) or _INVALID_HEADER_VALUE_RE.search(value):
            LOG.warning("Dropping extra HTTP header with invalid value before browser launch", header_name=name)
            continue
        sanitized[name] = value
    return sanitized or None


def _browser_origin(url: str | None) -> tuple[str, str, int] | None:
    if not url:
        return None
    try:
        parsed = urlparse(url)
        hostname = parsed.hostname
        port = parsed.port
    except ValueError:
        return None

    scheme = parsed.scheme.lower()
    if scheme not in {"http", "https"} or hostname is None:
        return None
    if port is None:
        port = 80 if scheme == "http" else 443
    return scheme, hostname.lower(), port


def _partition_browser_headers(
    extra_http_headers: dict[str, str] | None,
) -> tuple[dict[str, str] | None, dict[str, str] | None]:
    if not extra_http_headers:
        return None, None

    parsed_headers = parse_extra_headers(extra_http_headers).headers
    caller_headers = app.AGENT_FUNCTION.strip_proxy_session_extra_http_headers(parsed_headers) or {}
    browser_internal_headers = {name: value for name, value in extra_http_headers.items() if name not in caller_headers}
    return sanitize_browser_headers(browser_internal_headers), sanitize_browser_headers(caller_headers)


async def _apply_origin_scoped_headers(
    browser_context: BrowserContext,
    *,
    target_url: str | None,
    headers: dict[str, str] | None,
    route_handlers_allowed: bool | None,
) -> None:
    scoped_headers = sanitize_browser_headers(headers)
    if not scoped_headers:
        return

    if route_handlers_allowed is not True:
        LOG.warning("Omitting caller HTTP headers because browser context route handlers are not permitted")
        return

    target_origin = _browser_origin(target_url)
    if target_origin is None:
        LOG.warning("Omitting caller HTTP headers because the browser target URL has no valid HTTP origin")
        return

    normalized_headers = {name.lower(): (name, value) for name, value in scoped_headers.items()}
    baseline_headers: dict[str, tuple[str, str] | None] = {}

    async def apply_headers(route: Route, request: Request) -> None:
        request_origin = _browser_origin(request.url)
        request_headers = await request.all_headers()
        request_header_names = {name.lower(): name for name in request_headers}

        if request_origin == target_origin:
            for normalized_name, (name, value) in normalized_headers.items():
                existing_name = request_header_names.get(normalized_name)
                if normalized_name not in baseline_headers:
                    if existing_name is not None and request_headers[existing_name] != value:
                        baseline_headers[normalized_name] = (existing_name, request_headers[existing_name])
                    else:
                        baseline_headers[normalized_name] = None
                if existing_name is not None:
                    request_headers.pop(existing_name)
                request_headers[name] = value
            await route.fallback(headers=request_headers)
            return

        changed = False
        for normalized_name, (_, scoped_value) in normalized_headers.items():
            existing_name = request_header_names.get(normalized_name)
            if existing_name is None:
                continue

            baseline = baseline_headers.get(normalized_name)
            if normalized_name in baseline_headers:
                request_headers.pop(existing_name)
                if baseline is not None:
                    baseline_name, baseline_value = baseline
                    request_headers[baseline_name] = baseline_value
                changed = True
            elif request_headers[existing_name] == scoped_value:
                request_headers.pop(existing_name)
                changed = True

        if changed:
            await route.fallback(headers=request_headers)
        else:
            await route.fallback()

    app.AGENT_FUNCTION.on_origin_scoped_headers_route_installed(browser_context, target_origin)
    await browser_context.route("**/*", apply_headers)


async def _capture_seed_profile_state(
    browser_context: BrowserContext, browser_artifacts: BrowserArtifacts, kwargs: dict[str, Any]
) -> None:
    """Snapshot what the seed profile held at run start — its cookies (post-restore, pre-navigation) plus
    a stored-archive fingerprint — so the write-back freshness guard can contribute only this run's own
    cookie changes when the stored profile moved under it. Best-effort: never break browser creation."""
    browser_profile_id = kwargs.get("browser_profile_id")
    organization_id = kwargs.get("organization_id")
    if not browser_profile_id or not organization_id or not browser_artifacts.browser_session_dir:
        return
    try:
        cookies = await browser_context.cookies()
        browser_artifacts.record_seed_profile_state(
            [dict(cookie) for cookie in cookies], browser_artifacts._seed_profile_etag
        )
        if browser_artifacts._seed_profile_encrypted and browser_artifacts._seed_profile_etag is None:
            browser_artifacts.mark_seed_capture_failed()
    except Exception:
        LOG.warning("Failed to capture seed profile state for the write-back freshness guard", exc_info=True)
        browser_artifacts.mark_seed_capture_failed()


def set_browser_console_log(
    browser_context: BrowserContext, browser_artifacts: BrowserArtifacts, organization_id: str | None = None
) -> None:
    if not BrowserContextFactory.may_record(organization_id):
        return
    if browser_artifacts.browser_console_log_path is None:
        log_folder = get_current_run_dir(settings.LOG_PATH) or f"{settings.LOG_PATH}/{datetime.utcnow():%Y-%m-%d}"
        log_path = f"{log_folder}/{uuid.uuid4()}.log"
        try:
            os.makedirs(os.path.dirname(log_path), exist_ok=True)
            # create the empty log file
            with open(log_path, "w") as _:
                pass
        except Exception:
            LOG.warning(
                "Failed to create browser log file",
                log_path=log_path,
                exc_info=True,
            )
            return
        browser_artifacts.browser_console_log_path = log_path

    async def browser_console_log(msg: ConsoleMessage) -> None:
        current_time = datetime.now().strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        key_values = " ".join([f"{key}={value}" for key, value in msg.location.items()])
        format_log = f"{current_time}[{msg.type}]{msg.text} {key_values}\n"
        await browser_artifacts.append_browser_console_log(format_log)

    LOG.info("browser console log is saved", log_path=browser_artifacts.browser_console_log_path)
    browser_context.on("console", browser_console_log)


async def resolve_artifact_path(source: Video | Download, timeout_seconds: float) -> str | None:
    """Await source.path() without ever cancelling a shared artifact future another awaiter may hold.

    Patchright's Video resolves path() from one future shared across awaiters, so a bare
    timeout-cancel on any awaiter poisons it for the others (SKY-12852 / SKY-12860). Download.path()
    resolves via a fresh per-call future today and is not exposed, but is routed here too so a pin
    bump that reintroduces a shared Download future cannot revive that orphan-hang class.
    """
    path_task = asyncio.ensure_future(source.path())
    # Consume the task's eventual outcome even when it outlives this wait (timeout / caller
    # cancelled), so a late PlaywrightError on page close doesn't log "Task exception was
    # never retrieved".
    path_task.add_done_callback(_consume_abandoned_task_result)
    try:
        raw_path = await asyncio.wait_for(asyncio.shield(path_task), timeout_seconds)
    except TimeoutError:
        # path_task keeps waiting harmlessly; the shared future stays live for other awaiters.
        return None
    except asyncio.CancelledError:
        # path_task.cancelled() is direct evidence the shared artifact future was
        # cancelled by another awaiter (shield keeps caller cancellation from reaching
        # it); current_task().cancelling() is a counter that can read stale-nonzero
        # after any caught-but-not-uncancelled CancelledError.
        if path_task.cancelled():
            return None
        raise
    return str(raw_path) if raw_path is not None else None


def _consume_abandoned_task_result(task: asyncio.Task) -> None:
    if not task.cancelled():
        task.exception()


_DOWNLOADS_CANCELLED_BY_SKYVERN: weakref.WeakSet[Download] = weakref.WeakSet()


def mark_download_cancelled_by_skyvern(download: Download) -> None:
    _DOWNLOADS_CANCELLED_BY_SKYVERN.add(download)


def was_download_cancelled_by_skyvern(download: Download) -> bool:
    return download in _DOWNLOADS_CANCELLED_BY_SKYVERN


async def read_download_failure(download: Download) -> str | None:
    """Return the browser's failure string for a download, or None if it finished or is unreadable.

    Chromium deletes the partial file when it aborts a transfer, so an aborted download and a
    completed one look identical from a directory listing; this is the only authoritative signal.
    Never raises — callers use it to report an outcome, not to control the download.
    """
    try:
        async with asyncio.timeout(DOWNLOAD_FAILURE_READ_TIMEOUT_SECONDS):
            return await download.failure()
    except Exception:
        return None


def set_popup_video_listener(browser_context: BrowserContext, browser_artifacts: BrowserArtifacts) -> None:
    tracked_paths: set[str] = set()

    async def _on_page(page: Page) -> None:
        try:
            video = page.video
            if not video:
                return
            video_path_or_none = await resolve_artifact_path(video, settings.POPUP_VIDEO_PATH_TIMEOUT_SECONDS)
            if video_path_or_none is None:
                try:
                    page_origin = urlparse(page.url).hostname or "unknown"
                except Exception:
                    page_origin = "unknown"
                LOG.warning("Popup video path resolution timed out", page_origin=page_origin)
                return
            # The await above may have raced a discard (RealBrowserState closing this page
            # before it ever became the working page) — honor it even though it landed after.
            if browser_artifacts.is_page_video_discarded(page):
                return
            video_path = video_path_or_none
            # After the await, another handler may have already registered this path
            if video_path in tracked_paths:
                return
            for va in browser_artifacts.video_artifacts:
                if va.video_path == video_path:
                    tracked_paths.add(video_path)
                    return
            tracked_paths.add(video_path)
            browser_artifacts.video_artifacts.append(VideoArtifact(video_path=video_path))
        except PlaywrightError:
            LOG.debug("Failed to register popup page video", exc_info=True)
        except Exception:
            LOG.warning("Failed to register popup page video", exc_info=True)

    browser_context.on("page", _on_page)

    # Register pages that already exist (e.g. the initial page from launch_persistent_context)
    for page in browser_context.pages:
        asyncio.ensure_future(_on_page(page))


def _completed_file_suffix(name: str) -> str:
    # Storage treats the in-progress suffix as a partial, so a finished file named "x.crdownload" must not take it.
    suffix = Path(name).suffix
    return "" if suffix == BROWSER_DOWNLOADING_SUFFIX else suffix


def _url_file_suffix(url: str) -> str:
    parsed = urlparse(url)
    names = [value for key, value in parse_qsl(parsed.query) if key.lower() == "filename"]
    return next(filter(None, map(_completed_file_suffix, [*names, parsed.path])), "")


def _rename_completed_download(
    file_path: Path, download: Download, *, use_website_name: bool, browser_spelling: bool
) -> Path:
    """Give a finished ``<guid>`` file the name the website sent, or only its extension when that name is not wanted or
    not usable."""
    suffix = _completed_file_suffix(download.suggested_filename) or _url_file_suffix(download.url)
    if use_website_name and browser_spelling:
        name = browser_saved_download_name(download.suggested_filename)
    else:
        name = monitor_saved_download_name(download.suggested_filename) if use_website_name else ""
        if name and not Path(name).suffix:
            name = f"{name}{suffix}"
    # A storage address loses a "?" at its end, so `a.pdf?` and `a.pdf` would be stored as one file.
    name = name.rstrip("?")
    if name and not name.endswith(BROWSER_DOWNLOADING_SUFFIX):
        # A name too long for the file system raises here and falls back to the extension alone.
        with suppress(OSError):
            return publish_unique_download(file_path, file_path.parent, name)
    return file_path.rename(f"{file_path}{suffix}") if suffix else file_path


def set_download_file_listener(
    browser_context: BrowserContext,
    download_timeout: float | None = None,
    browser_artifacts: BrowserArtifacts | None = None,
    use_website_name: bool = False,
    **kwargs: Any,
) -> None:
    async def save_download(
        download: Download,
        context: SkyvernContext | None,
        owner_task_id: str | None,
        residential_egress: bool,
        observer: NativeDownloads | None,
        attempt: NativeDownloadAttempt | None,
        bound_dirs: tuple[Path, ...],
    ) -> SavedDownload | None:
        download_started_at = time.monotonic()
        failed = False
        self_cancelled = False
        # An unreadable terminal state stays pending: only a known outcome may release the wait.
        settled = True
        resolved = False
        workflow_run_id = (context.workflow_run_id if context else None) or kwargs.get("workflow_run_id")
        task_id = owner_task_id or (context.task_id if context else None) or kwargs.get("task_id")
        # Read when the download starts, not when the context is built: one browser serves many tasks.
        timeout_seconds = (
            download_timeout or (context.download_timeout if context else None) or BROWSER_DOWNLOAD_TIMEOUT
        )
        try:
            # Route path() through resolve_artifact_path so a timeout can never cancel a shared
            # artifact future (see resolve_artifact_path). Everything after the await is synchronous
            # filesystem work, so it does not need to run under a timeout.
            resolved_path = await resolve_artifact_path(download, timeout_seconds)
            if resolved_path is None:
                # The action that owns this download reports the timeout as a typed failure, so this
                # listener-side line is a duplicate of a condition the step already surfaces.
                LOG.warning(
                    "timeout to download file, going to cancel the download",
                    workflow_run_id=workflow_run_id,
                    task_id=task_id,
                    timeout_seconds=timeout_seconds,
                )
                mark_download_cancelled_by_skyvern(download)
                await download.cancel()
                self_cancelled = await read_download_failure(download) is not None
                settled = self_cancelled
                return None
            resolved = True
            if context and owner_task_id:
                context.download_completed_task_ids.add(owner_task_id)
            file_path = observer.locate(Path(resolved_path)) if observer is not None else Path(resolved_path)
            if not file_path.exists():
                # On an adopted persistent session the bytes live on the run connection, not
                # this worker connection; saving is the run side's job, so skip rather than crash.
                LOG.debug(
                    "Download artifact absent on this connection; skipping worker-side rename",
                    workflow_run_id=workflow_run_id,
                    task_id=task_id,
                    suggested_filename_fp=diagnostic_fingerprint(download.suggested_filename),
                )
                return None
            if file_path.suffix:
                return SavedDownload(file_path, _file_identity(str(file_path)))

            named_path = _rename_completed_download(
                file_path,
                download,
                use_website_name=use_website_name,
                browser_spelling=file_path.parent in bound_dirs,
            )
            saved = SavedDownload(named_path, _file_identity(str(named_path)))
            record_named_download(
                browser_context, named_path, browser_name=file_path.name, suggested_name=download.suggested_filename
            )
            LOG.info(
                "Renamed a completed download",
                workflow_run_id=workflow_run_id,
                task_id=task_id,
                suggested_filename_fp=diagnostic_fingerprint(download.suggested_filename),
                filename_fp=diagnostic_fingerprint(named_path.name),
                url=redact_url_query(download.url),
            )
            return saved

        except asyncio.CancelledError:
            settled = False
            raise
        except Exception:
            # An aborted transfer surfaces here as a path() error; reporting it as a rename failure
            # sends triage to the wrong subsystem and hides that no file was ever saved.
            try:
                failure = await read_download_failure(download)
            except asyncio.CancelledError:
                settled = False
                raise
            if (
                failure == "canceled"
                and not was_download_cancelled_by_skyvern(download)
                and not download.page.is_closed()
                and context
                and owner_task_id
                and residential_egress
            ):
                context.residential_download_interrupted_task_ids.add(owner_task_id)
            if failure is not None:
                failed = True
                self_cancelled = was_download_cancelled_by_skyvern(download)
                LOG.warning(
                    "Browser aborted the download before any file was saved",
                    workflow_run_id=workflow_run_id,
                    task_id=task_id,
                    failure=failure,
                    url=redact_url_query(download.url),
                    seconds_since_download_event=time.monotonic() - download_started_at,
                    url_origin=redacted_url_origin(download.url),
                    signed_url_ttl_remaining_s=signed_url_ttl_remaining_seconds(download.url, datetime.now(UTC)),
                )
                return None
            settled = resolved
            LOG.exception(
                "Failed to add file extension name to downloaded file",
                workflow_run_id=workflow_run_id,
                task_id=task_id,
            )
            return None

        finally:
            if observer is not None and settled:
                observer.finished(download, attempt, failed=failed, self_cancelled=self_cancelled)

    def on_download(download: Download) -> asyncio.Task[SavedDownload | None]:
        # Snapshot the task synchronously at event delivery; the context can change before the coroutine runs.
        # Callback kwargs can belong to an older task or run and cannot establish ownership.
        context = current()
        owner_task_id = context.task_id if context else None
        residential_egress = False
        try:
            state = app.BROWSER_MANAGER.get_for_task(owner_task_id) if owner_task_id else None
            # Workflow blocks register their browser under the run id only. A plain lookup avoids aliasing the task.
            if state is None and owner_task_id and context and context.workflow_run_id:
                state = app.BROWSER_MANAGER.get_for_workflow_run(context.workflow_run_id)
            if state is None or state.browser_context is not browser_context:
                owner_task_id = None
            elif owner_task_id:
                residential_egress = app.AGENT_FUNCTION.is_residential_browser_egress(browser_context)
        except Exception:
            owner_task_id = None
        observer = browser_artifacts.native_downloads if browser_artifacts is not None else None
        if observer is not None and observer.context is not browser_context:
            observer = None
        bound_dirs = observer.bound_dirs if observer is not None else ()
        attempt = observer.started(download) if observer is not None else None
        task = asyncio.create_task(
            save_download(download, context, owner_task_id, residential_egress, observer, attempt, bound_dirs)
        )
        if observer is not None:
            record_listener_save(download, task)
        return task

    def listen_to_new_page(page: Page) -> None:
        page.on("download", on_download)

    browser_context.on("page", listen_to_new_page)
    for page in browser_context.pages:
        listen_to_new_page(page)
    observer = browser_artifacts.native_downloads if browser_artifacts is not None else None
    if observer is not None and observer.context is browser_context:
        observer.listeners_registered()


async def start_unreported_download_renamer(cdp_port: int, download_dir: str) -> asyncio.Task[None] | None:
    """Playwright drops ``Browser.downloadWillBegin`` for a tab that is still uninitialized and has no opener (e.g. one
    an outside CDP client opens straight to an attachment), so add the suggested extension to its ``<guid>`` file."""
    cdp: websockets.ClientConnection | None = None

    async def call(
        connection: websockets.ClientConnection, message_id: int, method: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        await connection.send(json.dumps({"id": message_id, "method": method, "params": params}))
        reply = json.loads(await connection.recv())
        if "error" in reply:
            raise RuntimeError(f"{method} failed: {reply['error']}")
        return reply["result"]

    try:
        version = await aiohttp_get_json(f"http://127.0.0.1:{cdp_port}/json/version", timeout=5)
        cdp = await websockets.connect(version["webSocketDebuggerUrl"])
        # Only the session that enabled download events receives them, and detaching reverts that session's binding,
        # so enable them on a throwaway context and leave the default context's binding to Playwright.
        throwaway = await call(cdp, 1, "Target.createBrowserContext", {"disposeOnDetach": True})
        await call(
            cdp,
            2,
            "Browser.setDownloadBehavior",
            {"behavior": "deny", "browserContextId": throwaway["browserContextId"], "eventsEnabled": True},
        )
    except Exception:
        LOG.warning("Failed to listen for unreported downloads", exc_info=True)
        if cdp is not None:
            await cdp.close()
        return None
    return asyncio.create_task(_rename_unreported_downloads(cdp, Path(download_dir)))


async def _rename_unreported_downloads(cdp: websockets.ClientConnection, download_dir: Path) -> None:
    suggested_filenames: dict[str, str] = {}
    async with cdp:
        with suppress(websockets.ConnectionClosed):
            async for message in cdp:
                # Nothing awaits this task, so an escaping error would silently stop renaming for the session.
                try:
                    _add_suggested_extension(json.loads(message), suggested_filenames, download_dir)
                except Exception:
                    LOG.warning("Failed to add file extension to an unreported download", exc_info=True)


def _add_suggested_extension(event: dict[str, Any], suggested_filenames: dict[str, str], download_dir: Path) -> None:
    params = event.get("params", {})
    if event.get("method") == "Browser.downloadWillBegin":
        suggested_filenames[params["guid"]] = params["suggestedFilename"]
    if event.get("method") != "Browser.downloadProgress" or params["state"] == "inProgress":
        return
    suffix = _completed_file_suffix(suggested_filenames.pop(params["guid"], ""))
    file_path = download_dir / params["guid"]
    # set_download_file_listener also checks and renames without awaiting in between, so on one event loop whichever
    # runs second finds the file already renamed and skips it.
    if params["state"] != "completed" or not suffix or not file_path.exists():
        return
    LOG.info("Add extension according to suggested filename", filepath=f"{file_path}{suffix}")
    file_path.rename(f"{file_path}{suffix}")


def initialize_download_dir() -> str:
    context = ensure_context()
    return get_download_dir(resolve_run_download_id(context))


async def rebind_download_dir(browser: Browser | None, run_id: str | None, *, page: Page | None = None) -> None:
    if not run_id:
        # No run_id means no run-scoped dir to bind to, so the session keeps its current download
        # binding. Adoption callers always pass a run id, so warn on the unexpected miss.
        LOG.warning("rebind_download_dir skipped: missing run_id")
        return
    download_dir = get_download_dir(run_id)

    if browser is not None:
        rebind_contexts = list(browser.contexts)
    elif page is not None:
        rebind_contexts = [page.context]
    else:
        LOG.warning("rebind_download_dir skipped: no browser or page to bind", run_id=run_id)
        return

    rebound_interceptors = 0
    monitor_owns_binding = False
    for context in rebind_contexts:
        bind_lock = getattr(context, "_skyvern_cdp_download_interceptor_bind_lock", None)
        if not isinstance(bind_lock, asyncio.Lock):
            bind_lock = asyncio.Lock()
            context._skyvern_cdp_download_interceptor_bind_lock = bind_lock  # type: ignore[attr-defined]
        async with bind_lock:
            interceptor: CDPDownloadInterceptor | None = getattr(context, "_skyvern_cdp_download_interceptor", None)
            if interceptor is not None:
                try:
                    async with asyncio.timeout(SAVE_DOWNLOADED_FILES_TIMEOUT):
                        async with interceptor.settle_browser_downloads():
                            pass
                    interceptor.rebind_download_scope(
                        download_dir=download_dir,
                        redirect_hop_authorizer=RunScopedRedirectHopAuthorizer(run_id),
                    )
                    context._skyvern_download_run_id = run_id  # type: ignore[attr-defined]
                    rebound_interceptors += 1
                    if interceptor.is_monitoring_browser_downloads():
                        monitor_owns_binding = True
                except BaseException:
                    # Once this attempt owns the binding, any failed settlement or rotation must
                    # revoke the old authority before adoption callers can retain the context.
                    interceptor.invalidate_download_scope()
                    context._skyvern_download_run_id = None  # type: ignore[attr-defined]
                    raise

    setdownloadbehavior_applied = False
    if any(getattr(context, "_skyvern_external_browser", False) is True for context in rebind_contexts):
        # Browser-wide and on the caller's machine: it would redirect their own downloads to a worker path.
        LOG.info("setDownloadBehavior skipped: registered external browser", run_id=run_id)
        return
    if monitor_owns_binding:
        # The download monitor holds a downloadPath-free {eventsEnabled:True} policy and saves files over HTTP
        # (remote CDP has no valid downloadPath). Re-sending allow/downloadPath would disable it, so
        # only its run-scoped dir is rebound above.
        LOG.info(
            "setDownloadBehavior skipped: download monitor owns binding",
            download_dir=download_dir,
            run_id=run_id,
            rebound_interceptors=rebound_interceptors,
            monitor_owns_binding=monitor_owns_binding,
        )
        return

    try:
        if browser is not None:
            cdp_session = await browser.new_browser_cdp_session()
        elif page is not None:
            # launch_persistent_context browsers expose no owning Browser, so acquire the CDP session
            # through the context.
            cdp_session = await page.context.new_cdp_session(page)
        else:
            return
        observers = []
        for context in rebind_contexts:
            observer = native_downloads_for_context(context)
            if observer is not None:
                observers.append(observer)
        behavior = "allowAndName" if observers else "allow"
        await cdp_session.send(
            "Browser.setDownloadBehavior",
            {
                "behavior": behavior,
                "downloadPath": download_dir,
            },
        )
        for observer in observers:
            observer.bound_to(download_dir)
        # Deliberately never detached: Chromium scopes setDownloadBehavior to the session that set
        # it and reverts the binding when that session detaches, so this session must outlive the
        # run's downloads. The interceptor's monitor_owns_binding is the same invariant.
        setdownloadbehavior_applied = True
    except Exception:
        # Fail open: a rebind/setDownloadBehavior failure must never break a browser launch or run.
        # Downloads keep their launch-time binding.
        LOG.warning(
            "setDownloadBehavior rebind failed; keeping current download binding",
            download_dir=download_dir,
            run_id=run_id,
            rebound_interceptors=rebound_interceptors,
            exc_info=True,
        )
        return

    LOG.info(
        "setDownloadBehavior applied",
        behavior=behavior,
        download_dir=download_dir,
        run_id=run_id,
        rebound_interceptors=rebound_interceptors,
        setdownloadbehavior_applied=setdownloadbehavior_applied,
        monitor_owns_binding=monitor_owns_binding,
    )


async def _apply_download_behaviour(browser: Browser) -> None:
    context = ensure_context()
    await rebind_download_dir(browser, resolve_run_download_id(context))


def _resolve_download_binding(kwargs: dict[str, Any]) -> DownloadBinding:
    """Read the optional caller-threaded download binding from loosely-typed creator kwargs.

    ``**kwargs`` values carry no static type, so narrow to DownloadBinding and fall back to the RUN_DIR
    default for any absent or unexpected value — keeping the generic browser_address path type-safe.
    """
    binding = kwargs.get("download_binding")
    return binding if isinstance(binding, DownloadBinding) else DownloadBinding.RUN_DIR


class BrowserContextCreator(Protocol):
    def __call__(
        self, playwright: Playwright, proxy_location: ProxyLocationInput = None, **kwargs: dict[str, Any]
    ) -> Awaitable[tuple[BrowserContext, BrowserArtifacts, BrowserCleanupFunc]]: ...


@dataclass(frozen=True)
class MachineBrowserAttach:
    browser_address: str
    cdp_connect_headers: dict[str, str]

    # Dials only the machine's address; machine_attach tells a gated creator to refuse rather than substitute a browser.
    ATTACH_ONLY_KWARGS: ClassVar[Mapping[str, Any]] = MappingProxyType(
        {"_browser_type_override": "cdp-connect", "machine_attach": True}
    )


async def machine_browser_for_run(
    organization_id: str | None,
    workflow_run_id: str | None,
    task_id: str | None,
    *,
    browser_address: str | None,
    browser_session_id: str | None,
) -> MachineBrowserAttach | None:
    """The machine's browser a run targeted at a desktop machine must attach to; None for any other run."""
    if browser_address or browser_session_id or not organization_id:
        return None
    context = current()
    run_id = workflow_run_id or (context.workflow_run_id if context else None)
    target = await app.AGENT_FUNCTION.get_run_target_browser(organization_id, run_id, task_id)
    if target is None:
        return None
    LOG.info("Attaching to a desktop machine's browser", workflow_run_id=run_id, task_id=task_id)
    return MachineBrowserAttach(*target)


class BrowserContextFactory:
    _creators: dict[str, BrowserContextCreator] = {}
    _validator: Callable[[Page], Awaitable[bool]] | None = None

    @staticmethod
    def get_subdir() -> str:
        curr_context = current()
        if curr_context and curr_context.task_id:
            return curr_context.task_id
        elif curr_context and curr_context.request_id:
            return curr_context.request_id
        return str(uuid.uuid4())

    @staticmethod
    def may_record(organization_id: str | None = None) -> bool:
        context = current()
        return app.AGENT_FUNCTION.may_record_runs(organization_id or (context.organization_id if context else None))

    @staticmethod
    def records_har(organization_id: str | None = None) -> bool:
        if not BrowserContextFactory.may_record(organization_id):
            return False
        if settings.BROWSER_HAR_RECORDING_ENABLED:
            return True
        context = current()
        return context is not None and context.organization_id in settings.BROWSER_HAR_RECORDING_FOR

    @staticmethod
    def update_chromium_browser_preferences(
        user_data_dir: str,
        download_dir: str,
        preference_template_path: str | None = None,
    ) -> None:
        preference_dst_folder = f"{user_data_dir}/Default"
        os.makedirs(preference_dst_folder, exist_ok=True)

        preference_dst_file = f"{preference_dst_folder}/Preferences"
        preference_template = preference_template_path or f"{SKYVERN_DIR}/webeye/chromium_preferences.json"

        preference_file_content = ""
        with open(preference_template) as f:
            preference_file_content = f.read()
            preference_file_content = preference_file_content.replace("MASK_SAVEFILE_DEFAULT_DIRECTORY", download_dir)
            preference_file_content = preference_file_content.replace("MASK_DOWNLOAD_DEFAULT_DIRECTORY", download_dir)
        with open(preference_dst_file, "w") as f:
            f.write(preference_file_content)

    @staticmethod
    def build_browser_args(
        proxy_location: ProxyLocationInput = None,
        cdp_port: int | None = None,
        extra_http_headers: dict[str, str] | None = None,
        timezone_id: str | None = None,
        organization_id: str | None = None,
        may_record: bool | None = None,
    ) -> dict[str, Any]:
        if may_record is None:
            may_record = BrowserContextFactory.may_record(organization_id)
        # Inside a run, its recordings and HAR go in <root>/<org>/<run>, which the run's teardown deletes.
        today = datetime.utcnow().strftime("%Y-%m-%d")
        video_dir: str | None = None
        if may_record:
            video_dir = get_current_run_dir(settings.VIDEO_PATH) or f"{settings.VIDEO_PATH}/{today}"
        har_dir: str | None = None
        if may_record and BrowserContextFactory.records_har(organization_id):
            har_folder = get_current_run_dir(settings.HAR_PATH) or f"{settings.HAR_PATH}/{today}"
            har_dir = f"{har_folder}/{BrowserContextFactory.get_subdir()}.har"

        extension_paths = []
        if settings.EXTENSIONS and settings.EXTENSIONS_BASE_PATH:
            try:
                os.makedirs(settings.EXTENSIONS_BASE_PATH, exist_ok=True)

                extension_paths = [str(Path(settings.EXTENSIONS_BASE_PATH) / ext) for ext in settings.EXTENSIONS]
                LOG.info("Extensions paths constructed", extension_paths=extension_paths)
            except Exception as e:
                LOG.error("Error constructing extension paths", error=str(e))

        browser_args = [
            "--disable-blink-features=AutomationControlled",
            "--disk-cache-size=1",
            "--start-maximized",
            "--kiosk-printing",
        ]

        if cdp_port:
            browser_args.append(f"--remote-debugging-port={cdp_port}")

        if extension_paths:
            joined_paths = ",".join(extension_paths)
            browser_args.extend([f"--disable-extensions-except={joined_paths}", f"--load-extension={joined_paths}"])
            LOG.info("Extensions added to browser args", extensions=joined_paths)

        browser_args.extend(settings.BROWSER_ADDITIONAL_ARGS)
        args = {
            "color_scheme": "no-preference",
            "args": browser_args,
            "ignore_default_args": [
                "--enable-automation",
            ],
            "record_har_path": har_dir,
            "record_har_content": HAR_CONTENT_POLICY,
            "record_video_dir": video_dir,
            "viewport": {
                "width": settings.BROWSER_WIDTH,
                "height": settings.BROWSER_HEIGHT,
            },
            "extra_http_headers": sanitize_browser_headers(extra_http_headers),
        }
        if may_record and settings.BROWSER_RECORDING_WIDTH and settings.BROWSER_RECORDING_HEIGHT:
            args["record_video_size"] = {
                "width": settings.BROWSER_RECORDING_WIDTH,
                "height": settings.BROWSER_RECORDING_HEIGHT,
            }
        if settings.BROWSER_LOCALE:
            args["locale"] = settings.BROWSER_LOCALE

        if timezone_id is not None:
            args["timezone_id"] = timezone_id
        elif isinstance(proxy_location, ProxyLocation):
            if tz_info := get_tzinfo_from_proxy(proxy_location=proxy_location):
                args["timezone_id"] = tz_info.key
        return args

    @staticmethod
    def build_browser_artifacts(
        video_artifacts: list[VideoArtifact] | None = None,
        har_path: str | None = None,
        traces_dir: str | None = None,
        browser_session_dir: str | None = None,
        browser_console_log_path: str | None = None,
    ) -> BrowserArtifacts:
        return BrowserArtifacts(
            video_artifacts=video_artifacts or [],
            har_path=har_path,
            traces_dir=traces_dir,
            browser_session_dir=browser_session_dir,
            browser_console_log_path=browser_console_log_path,
        )

    @classmethod
    def register_type(cls, browser_type: str, creator: BrowserContextCreator) -> None:
        cls._creators[browser_type] = creator

    @classmethod
    async def create_browser_context(
        cls, playwright: Playwright, **kwargs: Any
    ) -> tuple[BrowserContext, BrowserArtifacts, BrowserCleanupFunc]:
        reconcile_persistent_init_scripts = bool(kwargs.pop("_reconcile_persistent_init_scripts", False))
        sessionless_init_script_registrations = tuple(kwargs.pop("_sessionless_init_script_registrations", ()))
        route_policy_url = cast(str | None, kwargs.pop("_browser_context_route_policy_url", None))
        browser_type = cast(str | None, kwargs.pop("_browser_type_override", None)) or settings.BROWSER_TYPE
        browser_context: BrowserContext | None = None
        cleanup_func: BrowserCleanupFunc = None
        local_profile_copy: str | None = None
        relaunch = cast(BrowserArtifacts | None, kwargs.get("_relaunch_profile"))
        started_display_recorder = None
        requested_profile_id = cast(str | None, kwargs.get("browser_profile_id"))
        profile_org_id = cast(str | None, kwargs.get("organization_id"))
        profile_read_only = bool(kwargs.get("profile_read_only"))
        workflow_run_id = cast(str | None, kwargs.get("workflow_run_id"))
        workflow_owns_save = bool(workflow_run_id)
        session_owns_save = bool(kwargs.get("browser_session_id"))
        browser_internal_headers, scoped_headers = _partition_browser_headers(kwargs.get("extra_http_headers"))
        creator_kwargs = {**kwargs, "extra_http_headers": browser_internal_headers}
        try:
            creator = cls._creators.get(browser_type)
            if not creator:
                raise UnknownBrowserType()
            local_storage = None
            if (
                requested_profile_id
                and profile_org_id
                and not kwargs.get("browser_address")
                and isinstance(app.STORAGE, LocalStorage)
            ):
                local_storage = app.STORAGE
            browser_context, browser_artifacts, cleanup_func = await creator(playwright, **creator_kwargs)
            # The creator acquired the whole-display recorder before creating the context
            # (prepare_local_display_recording) and stashed the acquisition. Register a NEWLY-started recorder
            # for the outer cleanup below so a later context-setup failure releases it; a reused/adopted recorder
            # (started=False) belongs to a live owner and is deliberately left running.
            acquisition = browser_artifacts._display_recorder_acquisition
            if isinstance(acquisition, DisplayRecorderAcquisition) and acquisition.started:
                started_display_recorder = acquisition.recorder
            browser_artifacts._display_recorder_acquisition = None
            if relaunch is not None:
                capture_seed = browser_artifacts._capture_profile_seed
                if capture_seed is None or capture_seed[0] is not browser_context:
                    raise RuntimeError("Replacement browser did not apply the workflow's working profile")
                browser_artifacts._seed_profile_etag = relaunch._seed_profile_etag
                browser_artifacts._seed_cookie_snapshot = relaunch._seed_cookie_snapshot
                browser_artifacts._seed_capture_failed = relaunch._seed_capture_failed
                browser_artifacts._run_performed_fresh_login = relaunch._run_performed_fresh_login
            if requested_profile_id and browser_artifacts.applied_browser_profile_id != requested_profile_id:
                LOG.warning(
                    "Browser profile was requested but not applied by the chosen browser creator — "
                    "run continues without the saved profile",
                    browser_profile_id=requested_profile_id,
                    browser_type=browser_type,
                    workflow_run_id=kwargs.get("workflow_run_id"),
                    task_id=kwargs.get("task_id"),
                    organization_id=kwargs.get("organization_id"),
                )
            elif local_storage is not None:
                local_profile_copy = local_profile_working_copy(
                    profile_org_id, requested_profile_id, browser_artifacts.browser_session_dir
                )
                browser_artifacts._local_profile_working_dir = local_profile_copy
                if local_profile_copy:
                    browser_artifacts._local_profile_workflow_pending = workflow_owns_save and not profile_read_only
                    if workflow_run_id and not profile_read_only and profile_org_id and requested_profile_id:
                        browser_artifacts._local_workflow_profile_identity = (
                            workflow_run_id,
                            profile_org_id,
                            requested_profile_id,
                        )
                    cleanup_func = _profile_copy_cleanup(local_profile_copy, cleanup_func, browser_artifacts)
            if (
                local_profile_copy is None
                and workflow_owns_save
                and browser_artifacts.applied_browser_profile_id is None
                and (working_dir := browser_artifacts._local_profile_working_dir)
                and is_temp_working_dir(working_dir)
            ):
                local_profile_copy = working_dir
                browser_artifacts._local_profile_workflow_pending = not profile_read_only
                cleanup_func = _profile_copy_cleanup(working_dir, cleanup_func, browser_artifacts)
            strict_restore = (
                local_profile_copy
                and not profile_read_only
                and (browser_artifacts._seed_profile_encrypted or settings.SKYVERN_ENCRYPT_BROWSER_PROFILES)
            )
            restore_options = {"strict": True} if strict_restore else {}
            await restore_session_cookies(browser_context, browser_artifacts.browser_session_dir, **restore_options)
            apply_banked_cookies = False
            if relaunch is None:
                await restore_signin_cookies(browser_context, browser_artifacts.browser_session_dir, **restore_options)
                await restore_signin_storage(browser_context, browser_artifacts.browser_session_dir)
                # Banked login state takes precedence over older saved cookies at the initial launch.
                apply_banked_cookies = await app.AGENT_FUNCTION.should_apply_banked_cookies(profile_org_id)
                if apply_banked_cookies:
                    await restore_banked_cookies(
                        browser_context, browser_artifacts.browser_session_dir, **restore_options
                    )
                    await _capture_seed_profile_state(browser_context, browser_artifacts, kwargs)
            if settings.BROWSER_LOGS_ENABLED:
                set_browser_console_log(
                    browser_context=browser_context,
                    browser_artifacts=browser_artifacts,
                    organization_id=profile_org_id,
                )
            # Playwright popup/page video is the ONLY producer of video_artifacts here, so register it whenever no
            # whole-display recorder was acquired (an eligible-but-refused acquisition must still fall back). Gate
            # on the attach-only WORKER mode, not BROWSER_TYPE (Playwright records a connect_over_cdp context it
            # created regardless of who launched the browser).
            if not attach_only_enforcing() and browser_artifacts._display_recorder is None:
                set_popup_video_listener(browser_context=browser_context, browser_artifacts=browser_artifacts)
            set_download_file_listener(
                browser_context=browser_context,
                browser_artifacts=browser_artifacts,
                use_website_name=True,
                **kwargs,
            )
            ensure_frame_document_recorder(browser_context)
            set_dialog_handler(browser_context=browser_context)
            route_handlers_allowed = None
            if scoped_headers or route_policy_url is not None:
                route_policy_kwargs = {
                    **kwargs,
                    "url": route_policy_url or kwargs.get("url"),
                    "_fail_on_error": reconcile_persistent_init_scripts,
                }
                route_handlers_allowed = await app.AGENT_FUNCTION.browser_context_route_handlers_allowed(
                    **route_policy_kwargs
                )
            extension_kwargs = {
                **kwargs,
                "_browser_context_route_handlers_allowed": route_handlers_allowed,
                "_reconcile_persistent_init_scripts": reconcile_persistent_init_scripts,
                "_sessionless_init_script_registrations": sessionless_init_script_registrations,
            }
            await app.AGENT_FUNCTION.setup_browser_context_extensions(
                browser_context=browser_context,
                **extension_kwargs,
            )
            await _apply_origin_scoped_headers(
                browser_context,
                target_url=cast(str | None, kwargs.get("url")),
                headers=scoped_headers,
                route_handlers_allowed=route_handlers_allowed,
            )
            register_playwright_input_context(
                browser_context,
                strict_selectors=cast(bool, kwargs.get("strict_selectors", False)),
            )

            proxy_location: ProxyLocationInput = kwargs.get("proxy_location")
            if isinstance(proxy_location, ProxyLocation):
                context = ensure_context()
                context.tz_info = get_tzinfo_from_proxy(proxy_location)

            if (
                local_storage is not None
                and profile_org_id
                and requested_profile_id
                and browser_artifacts.applied_browser_profile_id == requested_profile_id
                and not (profile_read_only or workflow_owns_save or browser_artifacts._seed_load_failed)
                and (local_profile_copy or apply_banked_cookies)
            ):
                directory = local_profile_copy or browser_artifacts.browser_session_dir
                assert directory is not None
                save = functools.partial(
                    local_storage.write_back_browser_profile,
                    profile_org_id,
                    requested_profile_id,
                    seed_etag=browser_artifacts._seed_profile_etag,
                )

                async def writeback() -> None:
                    if apply_banked_cookies:
                        clear_banked_cookies(directory)
                    if local_profile_copy and (
                        not browser_artifacts._seed_profile_encrypted
                        or browser_artifacts._seed_profile_etag is not None
                    ):
                        await save(directory)

                if not session_owns_save:
                    browser_artifacts._profile_writeback = writeback
                else:
                    browser_artifacts._local_profile_reuse_save = writeback
            # The whole-display recorder was already acquired by the creator before context creation and
            # consumed into ``started_display_recorder`` above; nothing to acquire here.
            return browser_context, browser_artifacts, cleanup_func
        except BaseException as e:
            # Close the context FIRST (unmap the window) so the display fence is never freed while the window is
            # still mapped; a close cancel is latched so the recorder still releases and cancellation wins after.
            close_cancelled = False
            if browser_context is not None:
                try:
                    app.AGENT_FUNCTION.on_browser_context_abandoned(browser_context)
                except Exception as exc:
                    LOG.warning("Failed to report an abandoned browser context", error_type=type(exc).__name__)
                # FIXME: sometimes it can't close the browser context?
                LOG.error("unexpected error happens after created browser context, going to close the context")
                try:
                    await close_abandoned_context(browser_context, browser_artifacts)
                except asyncio.CancelledError:
                    close_cancelled = True
                except Exception:
                    LOG.warning("Failed to close browser context after creation failure", exc_info=True)
            if started_display_recorder is not None:
                try:
                    await release_display_recorder(started_display_recorder)
                except asyncio.CancelledError:
                    close_cancelled = True  # release finishes-then-re-raises; still run cleanup_func, cancel wins
                except Exception:
                    LOG.warning("Failed to release display recorder after creation failure", exc_info=True)
            if cleanup_func:
                with suppress(Exception):
                    await cleanup_func()
            if relaunch is None:
                discard_temp_working_dir(local_profile_copy)

            if close_cancelled:
                raise asyncio.CancelledError()
            if not isinstance(e, Exception) or isinstance(
                e,
                (
                    UnknownBrowserType,
                    BrowserEngineBootstrapError,
                    BrowserSettingsUnsupported,
                    DesktopMachineBrowserUnavailable,
                ),
            ):
                raise e

            raise UnknownErrorWhileCreatingBrowserContext(browser_type, e) from e


def _forbidden_in_attach_only_worker(what: str) -> Callable[[Any], Any]:
    """Mark a browser creator that starts a process, so an attach-only worker fails rather than tries.

    The startup check already refuses a launching BROWSER_TYPE, but a creator can also be reached
    through a runtime override or a compliance-driven degrade. This is the second line: by the time
    one of these is called the worker has no browser binary to launch anyway, and a named failure is
    far cheaper to diagnose than whatever the missing executable produces.
    """

    def decorate(creator: Any) -> Any:
        @functools.wraps(creator)
        async def guarded(*args: Any, **kwargs: Any) -> Any:
            forbid(what)
            return await creator(*args, **kwargs)

        return guarded

    return decorate


def _is_display_server_error(error: Exception) -> bool:
    """Return True if the worker cannot initialize the browser display/graphics stack.

    These errors appear when a headed browser is launched on a worker node
    without a usable display/graphics environment. Retrying with a fresh profile
    will not help — the fix is environment-side (display/EGL/SwiftShader support)
    rather than profile-side.
    """
    error_str = str(error).lower()
    display_indicators = [
        "missing x server",
        "xserver running",
        "no display",
        "$display",
        "the platform failed to initialize",
        "no suitable egl configs found",
        "failed to get config for surface",
        "collectgraphicsinfo failed",
        "glcontext::createoffscreenglsurface failed",
        "exiting gpu process due to errors during initialization",
    ]
    return any(indicator in error_str for indicator in display_indicators)


def _is_browser_profile_corruption_error(error: Exception) -> bool:
    """Return True if the error is consistent with a corrupted or bloated browser profile.

    These errors appear when launch_persistent_context fails to start Chrome because
    the user_data_dir is in a bad state (corrupted files, oversized cache, lock files
    from a prior crash, etc.).  The error text comes from Playwright's CDP driver.
    """
    if _is_display_server_error(error):
        return False

    error_str = str(error).lower()
    corruption_indicators = [
        "connection closed while reading from the driver",
        "target closed",
        "browser has been closed",
        "failed to launch",
        "unable to open database",
    ]
    return any(indicator in error_str for indicator in corruption_indicators)


def _get_cdp_port(kwargs: dict) -> int | None:
    raw_cdp_port = kwargs.get("cdp_port")
    if isinstance(raw_cdp_port, (int, str)):
        try:
            return int(raw_cdp_port)
        except (ValueError, TypeError):
            return None
    return None


def _is_port_in_use(port: int) -> bool:
    """Check if a port is already in use."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        try:
            s.bind(("localhost", port))
            return False
        except OSError:
            return True


def _is_chrome_running() -> bool:
    """Check if Chrome is already running."""
    chrome_process_names = ["chrome", "google-chrome", "google chrome"]
    for proc in psutil.process_iter(["name"]):
        try:
            proc_name = proc.info["name"].lower()
            if proc_name == "chrome_crashpad_handler":
                continue
            if any(chrome_name in proc_name for chrome_name in chrome_process_names):
                return True
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            pass
    return False


def local_profile_working_copy(
    organization_id: str | None, profile_id: str | None, directory: str | None
) -> str | None:
    if (
        organization_id
        and profile_id
        and directory
        and isinstance(app.STORAGE, LocalStorage)
        and app.STORAGE.is_browser_profile_working_copy(organization_id, profile_id, directory)
    ):
        return directory
    return None


def _profile_copy_cleanup(
    copy_dir: str | None, cleanup: BrowserCleanupFunc = None, artifacts: BrowserArtifacts | None = None
) -> BrowserCleanupFunc:
    if copy_dir is None:
        return cleanup

    async def _discard() -> None:
        try:
            if cleanup:
                await cleanup()
        finally:
            if artifacts is not None:
                artifacts._local_profile_context_closed = True
            if artifacts is None or (
                artifacts._local_profile_working_dir == copy_dir and not artifacts._local_profile_workflow_pending
            ):
                await asyncio.to_thread(discard_temp_working_dir, copy_dir)

    return _discard


async def restore_session_profile(
    organization_id: str,
    profile_id: str,
    on_snapshot: Callable[[BrowserProfileSnapshot], None] | None,
    *,
    read_only: bool = False,
) -> str | None:
    snapshot = await app.STORAGE.retrieve_browser_profile_snapshot(
        organization_id, profile_id, **({"copy": True} if read_only else {})
    )
    if snapshot is None:
        return None
    if on_snapshot is not None:
        on_snapshot(snapshot)
    return snapshot.directory


# The event loop holds only weak references to its tasks.
_ABANDONED_CLOSES: set[asyncio.Task[None]] = set()


async def close_abandoned_context(context: BrowserContext, artifacts: BrowserArtifacts) -> None:
    """Close a context whose creation failed. The close writes its network recording, which nothing reads.
    A cancelled wait does not stop the driver, so the close runs to its end and the file is deleted then."""

    def finish(close: asyncio.Task[None]) -> None:
        _ABANDONED_CLOSES.discard(close)
        if not close.cancelled():
            close.exception()  # A cancelled caller never sees it, and asyncio would report it as lost.
        if artifacts.har_path:
            app.AGENT_FUNCTION.on_raw_har_read(artifacts.har_path, None)

    close = asyncio.ensure_future(context.close())
    _ABANDONED_CLOSES.add(close)
    close.add_done_callback(finish)
    await asyncio.shield(close)


def cleanup_local_profile_on_launch_failure(creator: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    @functools.wraps(creator)
    async def launch(*args: Any, **kwargs: Any) -> Any:
        copies: list[BrowserProfileSnapshot] = []
        launched: list[tuple[BrowserContext, BrowserArtifacts]] = []

        def discard_copies() -> None:
            for copy in copies:
                if (
                    copy.encrypted
                    or copy.legacy_local_copy
                    or not isinstance(app.STORAGE, LocalStorage)
                    or local_profile_working_copy(
                        kwargs.get("organization_id"), kwargs.get("browser_profile_id"), copy.directory
                    )
                ):
                    discard_temp_working_dir(copy.directory)

        kwargs["_track_profile_copy"] = copies.append
        kwargs["_discard_profile_copies"] = discard_copies
        kwargs["_track_launched_context"] = launched.append
        try:
            context, artifacts, cleanup = await creator(*args, **kwargs)
        except BaseException:
            try:
                if launched:
                    context, artifacts = launched[0]
                    try:
                        with suppress(Exception):
                            await close_abandoned_context(context, artifacts)
                    finally:
                        await release_started_display_recording(artifacts)
            finally:
                discard_copies()
            raise
        for copy in copies:
            if copy.directory == artifacts.browser_session_dir:
                artifacts._seed_profile_encrypted = copy.encrypted
                if artifacts.applied_browser_profile_id == kwargs.get("browser_profile_id"):
                    artifacts._seed_profile_etag = copy.version
                if (
                    (copy.encrypted or copy.legacy_local_copy)
                    and kwargs.get("workflow_run_id")
                    and artifacts.applied_browser_profile_id is None
                ):
                    artifacts._local_profile_working_dir = copy.directory
            elif copy.encrypted or copy.legacy_local_copy:
                discard_temp_working_dir(copy.directory)

        # Some creators also attach over CDP. Only the launch path can attest to the seed.
        if not any(owned is context and record is artifacts for owned, record in launched):
            return context, artifacts, cleanup
        relaunch = cast(BrowserArtifacts | None, kwargs.get("_relaunch_profile"))
        if relaunch is not None:
            if (
                relaunch._local_profile_working_dir is None
                or artifacts.browser_session_dir != relaunch._local_profile_working_dir
                or artifacts.applied_browser_profile_id != kwargs.get("browser_profile_id")
            ):
                return context, artifacts, cleanup
            artifacts._seed_profile_encrypted = relaunch._seed_profile_encrypted
        artifacts._capture_profile_seed = (context, artifacts._seed_profile_encrypted)
        return context, artifacts, cleanup

    return launch


async def _retrieve_chromium_profile(organization_id: str, profile_id: str, kwargs: dict[str, Any]) -> str | None:
    if relaunch := kwargs.get("_relaunch_profile"):
        return relaunch._local_profile_working_dir
    return await restore_session_profile(
        organization_id,
        profile_id,
        kwargs["_track_profile_copy"],
        read_only=bool(kwargs.get("profile_read_only") or kwargs.get("_profile_export_fork")),
    )


@_forbidden_in_attach_only_worker("a local headless Chromium launch")
@cleanup_local_profile_on_launch_failure
async def _create_headless_chromium(
    playwright: Playwright,
    proxy_location: ProxyLocationInput = None,
    extra_http_headers: dict[str, str] | None = None,
    cdp_connect_headers: dict[str, str] | None = None,
    **kwargs: Any,
) -> tuple[BrowserContext, BrowserArtifacts, BrowserCleanupFunc]:
    if browser_address := kwargs.get("browser_address"):
        return await _connect_to_cdp_browser(
            playwright,
            remote_browser_url=str(browser_address),
            extra_http_headers=extra_http_headers,
            cdp_connect_headers=cdp_connect_headers,
            apply_download_behaviour=True,
            validate_browser_address=True,
            download_binding=_resolve_download_binding(kwargs),
            organization_id=cast(str | None, kwargs.get("organization_id")),
        )

    # Check for browser_profile_id and load from storage if available
    browser_profile_id = cast(str | None, kwargs.get("browser_profile_id"))
    organization_id_for_profile = cast(str | None, kwargs.get("organization_id"))
    user_data_dir: str | None = None
    loaded_from_saved_profile = False

    if browser_profile_id and organization_id_for_profile:
        profile_dir = await _retrieve_chromium_profile(organization_id_for_profile, browser_profile_id, kwargs)
        if profile_dir:
            user_data_dir = profile_dir
            loaded_from_saved_profile = True
            strip_download_history_state(
                profile_dir, browser_profile_id=browser_profile_id, organization_id=organization_id_for_profile
            )
            LOG.info(
                "Using browser profile",
                browser_profile_id=browser_profile_id,
                profile_dir=profile_dir,
            )
        else:
            LOG.warning(
                "Browser profile not found, using temp directory",
                browser_profile_id=browser_profile_id,
                organization_id=organization_id_for_profile,
            )

    read_only_copy = user_data_dir if loaded_from_saved_profile and kwargs.get("profile_read_only") else None
    if not user_data_dir:
        user_data_dir = make_run_temp_directory(prefix="skyvern_browser_")

    download_dir = initialize_download_dir()
    BrowserContextFactory.update_chromium_browser_preferences(
        user_data_dir=user_data_dir,
        download_dir=download_dir,
    )
    cdp_port: int | None = _get_cdp_port(kwargs)
    browser_args = BrowserContextFactory.build_browser_args(
        proxy_location=proxy_location,
        cdp_port=cdp_port,
        extra_http_headers=extra_http_headers,
        timezone_id=cast(str | None, kwargs.get("timezone_id")),
        organization_id=organization_id_for_profile,
    )
    browser_args.update(
        {
            "user_data_dir": user_data_dir,
            "downloads_path": download_dir,
        }
    )
    browser_artifacts = BrowserContextFactory.build_browser_artifacts(
        har_path=browser_args["record_har_path"],
        browser_session_dir=user_data_dir,
    )
    if loaded_from_saved_profile:
        browser_artifacts.applied_browser_profile_id = browser_profile_id
    try:
        try:
            browser_context = await internal_address_rules.launch_persistent_context(
                playwright.chromium, **browser_args
            )
        except Exception as launch_error:
            if (
                loaded_from_saved_profile
                and not kwargs.get("_relaunch_profile")
                and _is_browser_profile_corruption_error(launch_error)
            ):
                LOG.warning(
                    "Browser launch failed with saved profile — profile may be corrupted, falling back to fresh profile",
                    browser_profile_id=browser_profile_id,
                    organization_id=organization_id_for_profile,
                    error=str(launch_error),
                )
                kwargs["_discard_profile_copies"]()
                read_only_copy = None
                fallback_dir = make_run_temp_directory(prefix="skyvern_browser_")
                BrowserContextFactory.update_chromium_browser_preferences(
                    user_data_dir=fallback_dir,
                    download_dir=download_dir,
                )
                browser_args["user_data_dir"] = fallback_dir
                browser_artifacts = BrowserContextFactory.build_browser_artifacts(
                    har_path=browser_args["record_har_path"],
                    browser_session_dir=fallback_dir,
                )
                browser_artifacts.mark_seed_load_failed()
                browser_context = await internal_address_rules.launch_persistent_context(
                    playwright.chromium, **browser_args
                )
            else:
                raise
    except BaseException:
        if not loaded_from_saved_profile or browser_artifacts._seed_load_failed:
            discard_temp_working_dir(browser_args["user_data_dir"])
        raise
    kwargs["_track_launched_context"]((browser_context, browser_artifacts))
    browser_artifacts.note_requested_launch_args(browser_args.get("args"))
    browser_artifacts.attach_native_downloads(
        NativeDownloads.attach(
            browser_context,
            download_dir=download_dir,
            before_activity=(
                not loaded_from_saved_profile
                and not settings.EXTENSIONS
                and not settings.BROWSER_ADDITIONAL_ARGS
                and not cdp_port
            ),
        )
    )
    return browser_context, browser_artifacts, _profile_copy_cleanup(read_only_copy)


@_forbidden_in_attach_only_worker("a local headful Chromium launch")
@cleanup_local_profile_on_launch_failure
async def _create_headful_chromium(
    playwright: Playwright,
    proxy_location: ProxyLocationInput = None,
    extra_http_headers: dict[str, str] | None = None,
    cdp_connect_headers: dict[str, str] | None = None,
    **kwargs: Any,
) -> tuple[BrowserContext, BrowserArtifacts, BrowserCleanupFunc]:
    if browser_address := kwargs.get("browser_address"):
        return await _connect_to_cdp_browser(
            playwright,
            remote_browser_url=str(browser_address),
            extra_http_headers=extra_http_headers,
            cdp_connect_headers=cdp_connect_headers,
            apply_download_behaviour=True,
            validate_browser_address=True,
            download_binding=_resolve_download_binding(kwargs),
            organization_id=cast(str | None, kwargs.get("organization_id")),
        )

    # Check for browser_profile_id and load from storage if available
    browser_profile_id = cast(str | None, kwargs.get("browser_profile_id"))
    organization_id_for_profile = cast(str | None, kwargs.get("organization_id"))
    user_data_dir: str | None = None
    loaded_from_saved_profile = False

    if browser_profile_id and organization_id_for_profile:
        profile_dir = await _retrieve_chromium_profile(organization_id_for_profile, browser_profile_id, kwargs)
        if profile_dir:
            user_data_dir = profile_dir
            loaded_from_saved_profile = True
            strip_download_history_state(
                profile_dir, browser_profile_id=browser_profile_id, organization_id=organization_id_for_profile
            )
            LOG.info(
                "Using browser profile",
                browser_profile_id=browser_profile_id,
                profile_dir=profile_dir,
            )
        else:
            LOG.warning(
                "Browser profile not found, using temp directory",
                browser_profile_id=browser_profile_id,
                organization_id=organization_id_for_profile,
            )

    read_only_copy = user_data_dir if loaded_from_saved_profile and kwargs.get("profile_read_only") else None
    if not user_data_dir:
        user_data_dir = make_run_temp_directory(prefix="skyvern_browser_")

    download_dir = initialize_download_dir()
    BrowserContextFactory.update_chromium_browser_preferences(
        user_data_dir=user_data_dir,
        download_dir=download_dir,
    )
    cdp_port: int | None = _get_cdp_port(kwargs)
    browser_args = BrowserContextFactory.build_browser_args(
        proxy_location=proxy_location,
        cdp_port=cdp_port,
        extra_http_headers=extra_http_headers,
        timezone_id=cast(str | None, kwargs.get("timezone_id")),
        organization_id=organization_id_for_profile,
    )
    browser_args.update(
        {
            "user_data_dir": user_data_dir,
            "downloads_path": download_dir,
            "headless": False,
        }
    )
    browser_artifacts = BrowserContextFactory.build_browser_artifacts(
        har_path=browser_args["record_har_path"],
        browser_session_dir=user_data_dir,
    )
    if loaded_from_saved_profile:
        browser_artifacts.applied_browser_profile_id = browser_profile_id
    # Acquire the whole-display recorder BEFORE the context is created; the Playwright record_video_* args are
    # popped ONLY if a live recorder is obtained, so a refusal/startup failure keeps Playwright per-page
    # recording (exactly one recording either way).
    await prepare_local_display_recording(
        browser_args,
        browser_artifacts,
        owner_id_override=cast(str | None, kwargs.get("display_recording_owner_id")),
        workflow_run_id=cast(str | None, kwargs.get("workflow_run_id")),
        task_id=cast(str | None, kwargs.get("task_id")),
        script_id=cast(str | None, kwargs.get("script_id")),
    )
    # Outer BaseException holder: release the already-started whole-display recorder for ANY escape (including a
    # Temporal CancelledError) from launch through return, so the bridge/flock/registry never leak (SKY-15466).
    try:
        try:
            browser_context = await internal_address_rules.launch_persistent_context(
                playwright.chromium, **browser_args
            )
        except Exception as launch_error:
            if (
                loaded_from_saved_profile
                and not kwargs.get("_relaunch_profile")
                and _is_browser_profile_corruption_error(launch_error)
            ):
                LOG.warning(
                    "Browser launch failed with saved profile — profile may be corrupted, falling back to fresh profile",
                    browser_profile_id=browser_profile_id,
                    organization_id=organization_id_for_profile,
                    error=str(launch_error),
                )
                kwargs["_discard_profile_copies"]()
                read_only_copy = None
                fallback_dir = make_run_temp_directory(prefix="skyvern_browser_")
                BrowserContextFactory.update_chromium_browser_preferences(
                    user_data_dir=fallback_dir,
                    download_dir=download_dir,
                )
                browser_args["user_data_dir"] = fallback_dir
                fallback_artifacts = BrowserContextFactory.build_browser_artifacts(
                    har_path=browser_args["record_har_path"],
                    browser_session_dir=fallback_dir,
                )
                fallback_artifacts.mark_seed_load_failed()
                # Recorder already started before the first launch; carry it onto the rebuilt artifacts so it is not
                # orphaned. record_video_* was already popped from the shared browser_args, so no double recording.
                carry_display_recording(browser_artifacts, fallback_artifacts)
                browser_artifacts = fallback_artifacts
                browser_context = await internal_address_rules.launch_persistent_context(
                    playwright.chromium, **browser_args
                )
            else:
                raise
    except BaseException:
        await release_started_display_recording(browser_artifacts)
        raise
    kwargs["_track_launched_context"]((browser_context, browser_artifacts))
    browser_artifacts.note_requested_launch_args(browser_args.get("args"))
    browser_artifacts.attach_native_downloads(
        NativeDownloads.attach(
            browser_context,
            download_dir=download_dir,
            before_activity=(
                not loaded_from_saved_profile
                and not settings.EXTENSIONS
                and not settings.BROWSER_ADDITIONAL_ARGS
                and not cdp_port
            ),
        )
    )
    return browser_context, browser_artifacts, _profile_copy_cleanup(read_only_copy)


def default_user_data_dir() -> pathlib.Path:
    p = platform.system()
    if p == "Darwin":
        return pathlib.Path("~/Library/Application Support/Google/Chrome").expanduser()
    if p == "Windows":
        return pathlib.Path(os.environ["LOCALAPPDATA"]) / "Google" / "Chrome" / "User Data"
    # Assume Linux/Unix
    return pathlib.Path("~/.config/google-chrome").expanduser()


def is_valid_chromium_user_data_dir(directory: str) -> bool:
    """Check if a directory is a valid Chromium user data directory.

    A valid Chromium user data directory should:
    1. Exist
    2. Not be empty
    3. Contain a 'Default' directory
    4. Have a 'Preferences' file in the 'Default' directory
    """
    if not os.path.exists(directory):
        return False

    default_dir = os.path.join(directory, "Default")
    preferences_file = os.path.join(default_dir, "Preferences")

    return os.path.isdir(directory) and os.path.isdir(default_dir) and os.path.isfile(preferences_file)


async def _create_cdp_connection_browser(
    playwright: Playwright,
    proxy_location: ProxyLocationInput = None,
    extra_http_headers: dict[str, str] | None = None,
    cdp_connect_headers: dict[str, str] | None = None,
    **kwargs: dict,
) -> tuple[BrowserContext, BrowserArtifacts, BrowserCleanupFunc]:
    if kwargs.get("timezone_id"):
        raise BrowserSettingsUnsupported()
    if browser_address := kwargs.get("browser_address"):
        # Dialing a caller-supplied CDP endpoint is an attach, not a session creation.
        note_resolved_acquire_mode(ACQUIRE_MODE_ATTACH)
        return await _connect_to_cdp_browser(
            playwright,
            remote_browser_url=str(browser_address),
            extra_http_headers=extra_http_headers,
            cdp_connect_headers=cdp_connect_headers,
            apply_download_behaviour=True,
            validate_browser_address=not kwargs.get("browser_address_is_local_proxy"),
            download_binding=_resolve_download_binding(kwargs),
            organization_id=cast(str | None, kwargs.get("organization_id")),
        )

    # Default with no per-run address: attach to an already-running or configured remote CDP endpoint
    # (settings.BROWSER_REMOTE_DEBUGGING_URL). Overridden to create only where this invocation
    # actually launches a new Chrome process below, so the heuristic's no-address "create" guess for a
    # fixed cdp-connect worker does not mislabel a configured-endpoint attach.
    note_resolved_acquire_mode(ACQUIRE_MODE_ATTACH)
    browser_type = settings.BROWSER_TYPE
    browser_path = settings.CHROME_EXECUTABLE_PATH
    spawn_args: list[str] | None = None

    if browser_type == "cdp-connect" and browser_path:
        LOG.info("Local browser path is given. Connecting to local browser with CDP", browser_path=browser_path)
        # First check if the debugging port is running and can be used
        if not _is_port_in_use(9222):
            LOG.info("Port 9222 is not in use, starting Chrome", browser_path=browser_path)
            # Check if Chrome is already running
            if _is_chrome_running():
                raise Exception(
                    "Chrome is already running. Please close all Chrome instances before starting with remote debugging."
                )
            # check if ./tmp/user_data_dir exists and if it's a valid Chromium user data directory
            try:
                if os.path.exists("./tmp/user_data_dir") and not is_valid_chromium_user_data_dir("./tmp/user_data_dir"):
                    LOG.info("Removing invalid user data directory")
                    shutil.rmtree("./tmp/user_data_dir")
                    shutil.copytree(default_user_data_dir(), "./tmp/user_data_dir")
                elif not os.path.exists("./tmp/user_data_dir"):
                    LOG.info("Copying default user data directory")
                    shutil.copytree(default_user_data_dir(), "./tmp/user_data_dir")
                else:
                    LOG.info("User data directory is valid")
            except FileExistsError:
                # If directory exists, remove it first then copy
                shutil.rmtree("./tmp/user_data_dir")
                shutil.copytree(default_user_data_dir(), "./tmp/user_data_dir")
            # This invocation launches a new Chrome process, so it is a genuine create — recorded
            # before the launch so a launch failure inherits create rather than the default attach.
            note_resolved_acquire_mode(ACQUIRE_MODE_CREATE)
            spawn_args = [
                browser_path,
                "--remote-debugging-port=9222",
                "--no-first-run",
                "--no-default-browser-check",
                "--user-data-dir=./tmp/user_data_dir",
                "--remote-debugging-address=0.0.0.0",
            ]
            browser_process = subprocess.Popen(
                spawn_args,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            # Add small delay to allow browser to start
            time.sleep(1)
            if browser_process.poll() is not None:
                raise Exception(f"Failed to open browser. browser_path: {browser_path}")
        else:
            LOG.info("Port 9222 is in use, using existing browser")

    result = await _connect_to_cdp_browser(
        playwright,
        settings.BROWSER_REMOTE_DEBUGGING_URL,
        extra_http_headers=extra_http_headers,
        cdp_connect_headers=cdp_connect_headers,
        validate_browser_address=False,
        organization_id=cast(str | None, kwargs.get("organization_id")),
    )
    # Only a Chrome started here and dialed at its own debugging endpoint is this invocation's browser.
    if spawn_args is not None and _dials_spawned_chrome(settings.BROWSER_REMOTE_DEBUGGING_URL):
        result[1].note_spawned_local_browser()
        result[1].note_requested_launch_args(spawn_args)
    return result


def _dials_spawned_chrome(endpoint: str) -> bool:
    # The port check and the spawn are IPv4 only, so ::1, a resolved name, or another or missing port may reach a
    # different browser.
    parsed = urlparse(endpoint)
    try:
        port = parsed.port
    except ValueError:
        return False
    return parsed.hostname == "127.0.0.1" and port == 9222


async def _connect_to_cdp_browser(
    playwright: Playwright,
    remote_browser_url: str,
    extra_http_headers: dict[str, str] | None = None,
    cdp_connect_headers: dict[str, str] | None = None,
    apply_download_behaviour: bool = False,
    validate_browser_address: bool = True,
    download_binding: DownloadBinding = DownloadBinding.RUN_DIR,
    organization_id: str | None = None,
) -> tuple[BrowserContext, BrowserArtifacts, BrowserCleanupFunc]:
    parsed_headers = parse_extra_headers(extra_http_headers)

    browser_args = BrowserContextFactory.build_browser_args(
        extra_http_headers=parsed_headers.headers if parsed_headers.headers else None,
        organization_id=organization_id,
    )

    browser_artifacts = BrowserContextFactory.build_browser_artifacts(
        har_path=browser_args["record_har_path"],
    )
    # Single chokepoint for OSS remote-CDP creation; stamp the marker so
    # RealBrowserManager attaches the CDP frame publisher.
    browser_artifacts.needs_cdp_frame_publisher = True
    # Carry the caller's binding onto the fresh artifacts so a reconnect that rebuilds through this
    # generic path preserves the provider-selected destination by construction, not by a later relabel.
    browser_artifacts.download_binding = download_binding

    LOG.info("Connecting browser CDP connection", remote_browser_url=redact_cdp_url(remote_browser_url))
    cdp_headers = merge_cdp_connect_headers(
        default_headers=parse_default_cdp_connect_headers(settings.BROWSER_REMOTE_DEBUGGING_CONNECT_HEADERS),
        per_row_headers=cdp_connect_headers,
        managed_host_header=build_cdp_connect_headers(settings.BROWSER_REMOTE_DEBUGGING_HOST_HEADER) or {},
    )
    if validate_browser_address and settings.ENABLE_URL_VALIDATION:
        browser = await connect_over_checked_cdp_address(
            playwright,
            remote_browser_url,
            headers=cdp_headers or None,
            timeout_ms=settings.BROWSER_CDP_CONNECT_TIMEOUT_MS,
        )
    else:
        browser = await _connect_over_cdp_with_diagnostics(
            playwright,
            remote_browser_url,
            headers=cdp_headers or None,
            timeout_ms=settings.BROWSER_CDP_CONNECT_TIMEOUT_MS,
            validate_browser_address=validate_browser_address,
        )

    if apply_download_behaviour and DownloadBinding.is_session_owned(download_binding):
        # Provider-owned remote binding: preserve the provider-selected destination. Re-sending a
        # run-scoped download path here would overwrite it, so leave the binding untouched.
        LOG.info(
            "Skipping run-dir download rebind on CDP connect: preserving provider-selected destination",
            remote_browser_url=redact_cdp_url(remote_browser_url),
        )
    elif apply_download_behaviour:
        try:
            await _apply_download_behaviour(browser)
        except Exception:
            # Fail open: a download-behaviour rebind failure must never break a browser launch.
            LOG.warning("Failed to apply download behaviour on browser launch", exc_info=True)

    # Decide whether to create fresh context or reuse existing one
    contexts = browser.contexts
    browser_context = None

    if parsed_headers.use_fresh_context or not contexts:
        LOG.info(
            "Creating new browser context",
            fresh_context_requested=parsed_headers.use_fresh_context,
            existing_contexts=len(contexts),
        )
        browser_context = await browser.new_context(
            record_video_dir=browser_args["record_video_dir"],
            record_video_size=browser_args.get("record_video_size"),
            viewport=browser_args["viewport"],
            extra_http_headers=browser_args["extra_http_headers"],
        )
        browser_artifacts.note_cdp_context(browser_context, "new", browser_args["viewport"])
    else:
        LOG.info("Reusing existing browser context", existing_contexts=len(contexts))
        browser_context = contexts[0]
        browser_artifacts.note_cdp_context(browser_context, "existing")

    # Enable CDPDownloadInterceptor when enable_download is set.
    # This captures downloads via the Fetch domain and saves them locally.
    if parsed_headers.enable_download and download_binding is not DownloadBinding.CELL_SESSION:
        download_dir = initialize_download_dir()
        # No run-scoped network authority is threaded into this OSS creator; the interceptor stays
        # unenrolled, which fails closed on every intercepted request rather than defaulting open.
        interceptor = CDPDownloadInterceptor(
            output_dir=download_dir,
            network_egress_monitor=BrowserNetworkEgressMonitor.unenrolled(),
            redirect_hop_authorizer=deny_unenrolled_redirect_hop,
        )

        # Enable interception on all existing pages
        for page in browser_context.pages:
            try:
                await interceptor.enable_for_page(page)
            except Exception:
                LOG.warning("Failed to enable CDP intercept on page", page_url=page.url, exc_info=True)

        await bind_download_interceptor_to_context(interceptor, browser_context)
        browser_context._skyvern_cdp_download_active = True  # type: ignore[attr-defined]
        LOG.info(
            "CDP download interceptor enabled",
            download_dir=download_dir,
            existing_page_count=len(browser_context.pages),
        )

    LOG.info(
        "Launched browser CDP connection",
        remote_browser_url=redact_cdp_url(remote_browser_url),
    )
    return browser_context, browser_artifacts, None


def _resolve_blood_browser_executable() -> str | None:
    raw = settings.BLOOD_BROWSER_PATH or os.getenv("BLOOD_BROWSER_PATH") or shutil.which("blood-browser")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def _find_free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _terminate_process(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3.0)
    except (subprocess.TimeoutExpired, OSError):
        with suppress(OSError, subprocess.TimeoutExpired):
            proc.kill()
            proc.wait(timeout=2.0)


def _spawn_blood_browser(spawn_args: list[str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        spawn_args,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


async def _wait_for_blood_cdp(proc: subprocess.Popen[bytes], port: int, timeout_s: float = 10.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"blood-browser exited early with code {proc.returncode}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.25):
                return
        except OSError:
            await asyncio.sleep(0.05)
    raise TimeoutError(f"Timed out waiting for blood-browser CDP on 127.0.0.1:{port}")


async def _create_blood_browser(
    playwright: Playwright,
    **kwargs: Any,
) -> tuple[BrowserContext, BrowserArtifacts, BrowserCleanupFunc]:
    extra_http_headers = kwargs.get("extra_http_headers")
    cdp_connect_headers = kwargs.get("cdp_connect_headers")
    if kwargs.get("browser_address"):
        note_resolved_acquire_mode(ACQUIRE_MODE_ATTACH)
        return await _connect_to_cdp_browser(
            playwright,
            kwargs["browser_address"],
            extra_http_headers=extra_http_headers,
            cdp_connect_headers=cdp_connect_headers,
            apply_download_behaviour=True,
            validate_browser_address=not kwargs.get("browser_address_is_local_proxy"),
            download_binding=_resolve_download_binding(kwargs),
            organization_id=cast(str | None, kwargs.get("organization_id")),
        )

    executable = _resolve_blood_browser_executable()
    if not executable:
        raise RuntimeError(
            "Blood Browser executable not found. Install it from "
            "https://github.com/context-dot-dev/blood-browser or set BLOOD_BROWSER_PATH."
        )

    note_resolved_acquire_mode(ACQUIRE_MODE_CREATE)
    port = _find_free_local_port()
    spawn_args = [executable, "serve", "--cdp", "--host", "127.0.0.1", "--port", str(port)]
    proc = await asyncio.to_thread(_spawn_blood_browser, spawn_args)
    try:
        await _wait_for_blood_cdp(proc, port)
        browser_context, browser_artifacts, cdp_cleanup = await _connect_to_cdp_browser(
            playwright,
            f"http://127.0.0.1:{port}",
            extra_http_headers=extra_http_headers,
            cdp_connect_headers=cdp_connect_headers,
            apply_download_behaviour=False,
            validate_browser_address=False,
            download_binding=_resolve_download_binding(kwargs),
            organization_id=cast(str | None, kwargs.get("organization_id")),
        )
    except Exception:
        await asyncio.to_thread(_terminate_process, proc)
        raise

    browser_artifacts.note_spawned_local_browser()
    browser_artifacts.note_requested_launch_args(spawn_args)

    async def _cleanup_blood_browser() -> None:
        if cdp_cleanup is not None:
            await cdp_cleanup()
        await asyncio.to_thread(_terminate_process, proc)

    return browser_context, browser_artifacts, _cleanup_blood_browser


BrowserContextFactory.register_type("chromium-headless", _create_headless_chromium)
BrowserContextFactory.register_type("chromium-headful", _create_headful_chromium)
BrowserContextFactory.register_type("cdp-connect", _create_cdp_connection_browser)
BrowserContextFactory.register_type("blood-browser", _create_blood_browser)

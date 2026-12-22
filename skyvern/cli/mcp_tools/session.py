from __future__ import annotations

import os
import re
from contextlib import suppress
from typing import Annotated, Any, Literal

import structlog
from pydantic import Field

from skyvern.browser_extension.errors import BrowserExtensionBrokerError
from skyvern.browser_extension.protocol import ERROR_CODES
from skyvern.browser_extension.runtime import (
    BrowserExtensionRuntime,
    broker_mode_enabled,
    release_broker_place_after_session_close,
)
from skyvern.cli.core.action_log import drain_action_log_events
from skyvern.cli.core.api_key_hash import hash_api_key_for_cache
from skyvern.cli.core.client import get_active_api_key
from skyvern.cli.core.session_manager import (
    BrowserSessionConnectionError,
    BrowserSessionNotFoundError,
    CdpUrlNotAllowedError,
    _extension_browser_is_connected,
    _matches_current,
    is_stateless_http_mode,
    no_browser_error,
)
from skyvern.cli.core.session_ops import (
    coerce_proxy_location,
    do_session_close,
    do_session_create,
    do_session_list,
    session_detail_fields,
)
from skyvern.cli.core.trajectory_store import delete_session_trajectories
from skyvern.client.types.extensions import Extensions
from skyvern.schemas.browser_session_timeouts import DEFAULT_TIMEOUT, MAX_TIMEOUT, MIN_TIMEOUT
from skyvern.schemas.runs import proxy_location_to_request

from ._common import BrowserContext, ErrorCode, Timer, make_error, make_result
from ._session import (
    SessionState,
    clear_session_ref_map,
    close_current_session,
    get_current_session,
    get_skyvern,
    resolve_browser,
    set_current_session,
)
from ._validation import validate_browser_session_id

LOG = structlog.get_logger(__name__)


async def _release_extension_broker_place() -> None:
    try:
        await release_broker_place_after_session_close()
    except Exception:
        LOG.warning("browser_extension_broker_place_release_failed", exc_info=True)


def _extension_not_connected_guidance(*, pairing_opened: bool) -> str:
    if pairing_opened:
        return (
            "Skyvern browser extension is not connected. A pairing tab was opened in Chrome. Approve pairing in "
            "the Skyvern Agent confirmation tab (one click), then retry."
        )
    return (
        "Skyvern browser extension is not connected and the pairing tab could not be opened automatically. Run "
        "`skyvern browser extension-pair`, approve pairing in the Skyvern Agent confirmation tab (one click), "
        "and retry."
    )


def _broker_extension_not_connected_guidance(*, pairing_opened: bool, approved: bool) -> str:
    if pairing_opened:
        return (
            "Skyvern browser extension is not connected. A pairing tab was opened in Chrome. Approve pairing in "
            "the Skyvern Agent confirmation tab (one click), then retry."
        )
    if approved:
        return (
            "Skyvern browser extension is not connected. This agent is already approved, so no pairing is needed. "
            "Keep Chrome open with the Skyvern Agent extension enabled, then retry."
        )
    return (
        "Skyvern browser extension is not connected. Keep Chrome and the Skyvern extension open, then retry. "
        "To open the one-click pairing page, run `skyvern browser extension-pair`."
    )


def _broker_extension_not_connected_hint() -> str:
    return (
        "Verify that Chrome is running and the Skyvern Agent extension is enabled. "
        "The extension checks for the broker every 30 seconds."
    )


def _extension_build_mismatch_warning(status: dict[str, Any] | None) -> str | None:
    if status is None or status.get("extensionBuild") != "stale":
        return None
    reported = BrowserExtensionRuntime.describe_reported_build_hash(status)
    return (
        f"Skyvern browser extension build is stale (extension {reported} vs "
        f"broker {status.get('extensionBuildHash')}). Reload the unpacked extension in chrome://extensions."
    )


def _browser_extension_start_hint(error: Exception) -> str:
    if isinstance(error, BrowserExtensionBrokerError):
        if error.code in {"INVALID_READINESS", "STARTUP_TIMEOUT"}:
            return (
                "Inspect ~/.skyvern/run/browser-extension/<port>/startup.log, stop any stale Skyvern MCP "
                "process, and retry."
            )
        if error.code == "BROKER_BUSY":
            return (
                "The Chrome bridge is busy, or other agent sessions hold every place. "
                "Close browser sessions you no longer need, or end idle agent sessions, then retry."
            )
        if error.code == "PORT_IN_USE":
            return (
                "Stop the process using the configured localhost port, or set SKYVERN_BROWSER_EXTENSION_PORT "
                "to a free port and use the same port in the Skyvern Agent popup."
            )
    return "Failed to start or connect to the Skyvern browser extension"


# Keep this explicit and sorted. It covers the CDP domains used by the adapter and
# accepted by the extension protocol without treating arbitrary dotted text as a method.
_SESSION_DIAGNOSTIC_CDP_DOMAINS = (
    "Accessibility",
    "Animation",
    "Browser",
    "CSS",
    "Console",
    "Debugger",
    "DOM",
    "DOMDebugger",
    "DOMSnapshot",
    "DOMStorage",
    "Emulation",
    "Fetch",
    "IO",
    "Input",
    "Inspector",
    "Log",
    "Network",
    "Overlay",
    "Page",
    "Performance",
    "Profiler",
    "Runtime",
    "Security",
    "Storage",
    "Target",
)
_SESSION_DIAGNOSTIC_METHOD_RE = re.compile(
    rf"(?<![A-Za-z0-9_.])((?:{'|'.join(_SESSION_DIAGNOSTIC_CDP_DOMAINS)})\.[a-z][A-Za-z]+)(?![A-Za-z0-9_.])"
)
# ERROR_CODES is the extension protocol's complete allowlist. RESOURCE_LIMIT is emitted by the
# broker while admitting extension requests, before the extension can return an error code.
_SESSION_DIAGNOSTIC_ERROR_CODES = frozenset((*ERROR_CODES, "RESOURCE_LIMIT"))
_SESSION_DIAGNOSTIC_CODE_RE = re.compile(
    rf"(?<![A-Za-z0-9_])({'|'.join(re.escape(code) for code in sorted(_SESSION_DIAGNOSTIC_ERROR_CODES, key=len, reverse=True))})"
    r"(?![A-Za-z0-9_])"
)


def _session_create_diagnostic(error: Exception) -> str:
    detail = error.raw_detail if isinstance(error, BrowserSessionConnectionError) else str(error)
    diagnostic_parts = [type(error).__name__]
    method_match = _SESSION_DIAGNOSTIC_METHOD_RE.search(detail)
    if method_match is not None:
        diagnostic_parts.append(method_match.group(1))
    code_match = _SESSION_DIAGNOSTIC_CODE_RE.search(detail)
    if code_match is not None:
        diagnostic_parts.append(code_match.group(1))
    return ": ".join(diagnostic_parts)


def _session_api_key_hash() -> str | None:
    api_key = get_active_api_key()
    if not api_key:
        return None
    return hash_api_key_for_cache(api_key)


def _should_default_to_cdp() -> tuple[bool, str | None]:
    """Check if BROWSER_TYPE is cdp-connect and return the configured debugging URL."""
    browser_type = os.environ.get("BROWSER_TYPE", "")
    if browser_type == "cdp-connect":
        cdp_url = os.environ.get("BROWSER_REMOTE_DEBUGGING_URL", "http://127.0.0.1:9222")
        return True, cdp_url
    return False, None


def _should_default_to_extension() -> bool:
    return os.environ.get("BROWSER_TYPE", "") == "extension-connect"


def _session_create_data(
    session_id: str | None,
    timeout_minutes: int | None,
    generate_browser_profile: bool,
    app_url: str | None = None,
) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if app_url is not None:
        data["app_url"] = app_url
    data["session_id"] = session_id
    data["timeout_minutes"] = timeout_minutes
    if generate_browser_profile:
        data["generate_browser_profile"] = True
    return data


async def skyvern_browser_session_create(
    timeout: Annotated[
        int | None, Field(description=f"Session timeout in minutes (min {MIN_TIMEOUT}, max {MAX_TIMEOUT})")
    ] = DEFAULT_TIMEOUT,
    proxy_location: Annotated[
        str | dict[str, Any] | None,
        Field(
            description=(
                "Proxy location as a legacy enum string like RESIDENTIAL, or a GeoTarget object like "
                '{"country":"US","subdivision":"CA","city":"San Francisco"}.'
            )
        ),
    ] = None,
    extensions: Annotated[
        list[Extensions] | None,
        Field(description='Browser extensions to install, for example ["captcha-solver"].'),
    ] = None,
    browser_profile_id: Annotated[
        str | None,
        Field(
            description=(
                "Browser profile ID to load into the cloud session, restoring persisted cookies, localStorage, "
                "and other profile state. Browser profile IDs start with bp_."
            )
        ),
    ] = None,
    generate_browser_profile: Annotated[
        bool,
        Field(
            description=(
                "When true, this session opts into exporting its browser profile when it closes. To turn that "
                "export into a reusable profile, call skyvern_browser_profile_create(name=..., browser_session_id=...) "
                "after the session closes. Sessions that don't load a profile and don't set this flag normally skip "
                "the export."
            )
        ),
    ] = False,
    browser_type: Annotated[
        Literal["msedge", "chrome", "stealth-chromium"] | None,
        Field(description="Cloud browser engine: msedge, chrome, or stealth-chromium. Null uses the default."),
    ] = None,
    local: Annotated[bool, Field(description="Launch local browser instead of cloud")] = False,
    headless: Annotated[bool, Field(description="Run local browser in headless mode")] = False,
    use_shared_tab: Annotated[
        bool,
        Field(
            description=(
                "Browser-extension broker mode only; the legacy relay ignores it. Start in a tab that the user shared "
                "with Skyvern (the lowest-numbered free shared tab) instead of a new tab."
            )
        ),
    ] = False,
) -> dict[str, Any]:
    """Create a new browser session to start interacting with websites. Cloud session results include app_url to watch the run live. Creates a cloud-hosted browser by default with geographic proxy support. This must be called before using any browser tools (navigate, click, extract, etc.).

    This tool CREATES a new session and returns its id; it takes no session_id, url, steps, or selector.
    To load a URL, run a sequence of steps, or act on an EXISTING session, first create the session, then
    call skyvern_navigate(url=..., session_id=...), skyvern_execute(steps=[...], session_id=...), or the
    click/type tools with that session_id.

    Use local=true for a local Chromium instance.
    The session persists across tool calls until explicitly closed.
    When the server runs in browser-extension mode, the session is implicit: no session_id is
    returned and browser tools are called without one.
    """
    if _should_default_to_extension() and not local:
        if browser_type is not None:
            return make_result(
                "skyvern_browser_session_create",
                ok=False,
                error=make_error(
                    ErrorCode.INVALID_INPUT,
                    "browser_type requires a cloud session",
                    "Drop browser_type; the extension uses the browser it is installed in.",
                ),
            )
        with Timer() as timer:
            if is_stateless_http_mode():
                return make_result(
                    "skyvern_browser_session_create",
                    ok=False,
                    timing_ms=timer.timing_ms,
                    error=make_error(
                        ErrorCode.SDK_ERROR,
                        "The Skyvern browser extension requires the MCP server to run on the stdio transport. "
                        "Restart with: skyvern mcp --browser-extension",
                        "",
                    ),
                )
            try:
                broker_mode = broker_mode_enabled()
                runtime = await BrowserExtensionRuntime.get_or_start()
                pairing_opened = False
                client_approved = False
                if not await runtime.wait_for_extension(8.0):
                    # An approved client only needs the extension to finish its reconnect
                    # backoff, which reaches 30s; the approval click would travel over that
                    # same socket, so a pairing page cannot help it and only costs a tab.
                    client_approved = broker_mode and await runtime.is_client_approved()
                    if not client_approved:
                        # One-step pairing: open the approval page now and wait for the
                        # user's single click instead of failing and demanding a retry.
                        pairing_opened = await runtime.begin_pairing()
                    if pairing_opened:
                        remaining_wait = 30.0
                    elif broker_mode:
                        remaining_wait = 27.0
                    else:
                        remaining_wait = 2.0
                    if not await runtime.wait_for_extension(remaining_wait):
                        guidance = (
                            _broker_extension_not_connected_guidance(
                                pairing_opened=pairing_opened,
                                approved=client_approved,
                            )
                            if broker_mode
                            else _extension_not_connected_guidance(pairing_opened=pairing_opened)
                        )
                        timer.mark("sdk")
                        return make_result(
                            "skyvern_browser_session_create",
                            ok=False,
                            timing_ms=timer.timing_ms,
                            error=make_error(
                                ErrorCode.BROWSER_NOT_FOUND,
                                guidance,
                                _broker_extension_not_connected_hint() if broker_mode else "",
                            ),
                        )
            except Exception as e:
                return make_result(
                    "skyvern_browser_session_create",
                    ok=False,
                    timing_ms=timer.timing_ms,
                    error=make_error(
                        ErrorCode.SDK_ERROR,
                        str(e),
                        _browser_extension_start_hint(e),
                    ),
                )

            try:
                current = get_current_session()
                if not (
                    _matches_current(current, extension_runtime=runtime)
                    and current.browser is not None
                    and _extension_browser_is_connected(current.browser)
                ):
                    runtime.set_shared_tab_start(use_shared_tab)
                browser, ctx = await resolve_browser(extension_runtime=runtime)
                timer.mark("sdk")
            except Exception as e:
                if runtime.extension_connected:
                    return make_result(
                        "skyvern_browser_session_create",
                        ok=False,
                        timing_ms=timer.timing_ms,
                        error=make_error(
                            ErrorCode.SDK_ERROR,
                            _session_create_diagnostic(e),
                            "The extension is connected, but browser setup failed. Retry session creation. If it fails "
                            "again, reload the Skyvern Agent extension and include this diagnostic when reporting the issue.",
                        ),
                    )
                guidance = (
                    _broker_extension_not_connected_guidance(pairing_opened=False, approved=client_approved)
                    if broker_mode
                    else _extension_not_connected_guidance(pairing_opened=False)
                )
                return make_result(
                    "skyvern_browser_session_create",
                    ok=False,
                    timing_ms=timer.timing_ms,
                    error=make_error(
                        ErrorCode.BROWSER_NOT_FOUND,
                        guidance,
                        _broker_extension_not_connected_hint() if broker_mode else "",
                    ),
                )
        try:
            build_status = await runtime.broker_build_status()
        except Exception:
            build_status = None
        browser_tab_id = None
        with suppress(Exception):
            state = get_current_session()
            # A closed selection must not fall back to another tab: the next call can still resolve it.
            page = state._active_page or state._implicit_page
            if page is None and not state.selection_lost:
                page = browser._browser_context.pages[-1]
            if page is not None:
                await runtime.page_target_id(page)
                browser_tab_id = runtime.browser_tab_id(page)
        build_warning = _extension_build_mismatch_warning(build_status)
        return make_result(
            "skyvern_browser_session_create",
            browser_context=ctx,
            data={
                "browser": "extension",
                "session": "implicit",
                "browser_tab_id": browser_tab_id,
                "note": "Extension sessions are implicit; call browser tools without a session_id.",
            },
            warnings=[build_warning] if build_warning else None,
            timing_ms=timer.timing_ms,
        )

    use_cdp, cdp_url = _should_default_to_cdp()
    if use_cdp and not local and cdp_url:
        if browser_profile_id is not None or generate_browser_profile or browser_type is not None:
            return make_result(
                "skyvern_browser_session_create",
                ok=False,
                error=make_error(
                    ErrorCode.INVALID_INPUT,
                    "browser_profile_id, generate_browser_profile and browser_type require a cloud session",
                    "Unset BROWSER_TYPE=cdp-connect, or drop the browser profile and browser_type options.",
                ),
            )
        with Timer() as timer:
            try:
                _browser, ctx = await resolve_browser(cdp_url=cdp_url)
                timer.mark("sdk")
            except Exception as e:
                return make_result(
                    "skyvern_browser_session_create",
                    ok=False,
                    timing_ms=timer.timing_ms,
                    error=make_error(
                        ErrorCode.SDK_ERROR,
                        str(e),
                        f"Failed to connect to local browser at {cdp_url}. "
                        "Make sure Chrome is running with remote debugging enabled.",
                    ),
                )
        return make_result(
            "skyvern_browser_session_create",
            browser_context=ctx,
            data={"local": True, "cdp_url": cdp_url},
            timing_ms=timer.timing_ms,
        )

    with Timer() as timer:
        try:
            if is_stateless_http_mode() and local:
                return make_result(
                    "skyvern_browser_session_create",
                    ok=False,
                    error=make_error(
                        ErrorCode.INVALID_INPUT,
                        "Local browser sessions are not supported in stateless HTTP mode",
                        "Use cloud sessions for remote MCP transport",
                    ),
                )

            if local and (browser_profile_id is not None or generate_browser_profile or browser_type is not None):
                return make_result(
                    "skyvern_browser_session_create",
                    ok=False,
                    error=make_error(
                        ErrorCode.INVALID_INPUT,
                        "browser_profile_id, generate_browser_profile and browser_type require a cloud session",
                        "Remove local=true, or drop the browser profile and browser_type options.",
                    ),
                )

            skyvern = get_skyvern()
            if is_stateless_http_mode():
                proxy = proxy_location_to_request(coerce_proxy_location(proxy_location))
                create_kwargs: dict[str, Any] = {"timeout": timeout or 60, "proxy_location": proxy}
                if extensions is not None:
                    create_kwargs["extensions"] = extensions
                if browser_profile_id is not None:
                    create_kwargs["browser_profile_id"] = browser_profile_id
                if browser_type is not None:
                    create_kwargs["browser_type"] = browser_type
                if generate_browser_profile:
                    create_kwargs["generate_browser_profile"] = True
                session = await skyvern.create_browser_session(**create_kwargs)
                timer.mark("sdk")
                ctx = BrowserContext(
                    mode="cloud_session",
                    session_id=session.browser_session_id,
                    can_access_localhost=False,
                )
                return make_result(
                    "skyvern_browser_session_create",
                    browser_context=ctx,
                    data=_session_create_data(
                        session.browser_session_id,
                        timeout or 60,
                        generate_browser_profile,
                        app_url=session.app_url,
                    ),
                    timing_ms=timer.timing_ms,
                )

            browser, result = await do_session_create(
                skyvern,
                timeout=timeout or 60,
                proxy_location=coerce_proxy_location(proxy_location),
                extensions=extensions,
                browser_profile_id=browser_profile_id,
                generate_browser_profile=generate_browser_profile,
                browser_type=browser_type,
                local=local,
                headless=headless,
                # Keep the MCP process from claiming the session's initial page.
                # Code blocks connect through the backend's persistent-session manager,
                # so an MCP-side CDP connection here can leave that manager with zero pages.
                connect_browser=local,
            )
            timer.mark("sdk")

            if result.local:
                ctx = BrowserContext(mode="local", can_access_localhost=True)
            else:
                ctx = BrowserContext(
                    mode="cloud_session",
                    session_id=result.session_id,
                    can_access_localhost=False,
                )
            set_current_session(SessionState(browser=browser, context=ctx, api_key_hash=_session_api_key_hash()))

            app_url = result.app_url if browser is None else browser.app_url

        except ValueError as e:
            return make_result(
                "skyvern_browser_session_create",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.SDK_ERROR,
                    str(e),
                    "Cloud sessions require SKYVERN_API_KEY. Check your environment.",
                ),
            )
        except Exception as e:
            return make_result(
                "skyvern_browser_session_create",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(ErrorCode.SDK_ERROR, str(e), "Failed to create browser session"),
            )

    if result.local:
        return make_result(
            "skyvern_browser_session_create",
            browser_context=ctx,
            data={"local": True, "headless": result.headless},
            timing_ms=timer.timing_ms,
        )

    return make_result(
        "skyvern_browser_session_create",
        browser_context=ctx,
        data=_session_create_data(
            result.session_id,
            result.timeout_minutes,
            generate_browser_profile,
            app_url=app_url,
        ),
        timing_ms=timer.timing_ms,
    )


async def _fetch_session_recording_data(skyvern: Any, sid: str | None) -> dict[str, Any]:
    """Best-effort fetch of recording data from a closed session."""
    if not sid:
        return {}
    try:
        session = await skyvern.get_browser_session(sid)
        recordings = [{"url": r.url, "filename": r.filename} for r in (session.recordings or [])]
        downloaded_files = [{"url": f.url, "filename": f.filename} for f in (session.downloaded_files or [])]
        return {
            "app_url": session.app_url,
            "recordings": recordings,
            "downloaded_files": downloaded_files,
        }
    except Exception:
        return {}


def _session_close_data(session_id: str | None, closed: bool, recording_data: dict[str, Any]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    if "app_url" in recording_data:
        data["app_url"] = recording_data["app_url"]
    data["session_id"] = session_id
    data["closed"] = closed
    if "recordings" in recording_data:
        recordings = recording_data["recordings"]
        data["recordings"] = recordings
        data["recording_url"] = recordings[0]["url"] if recordings else None
    if "downloaded_files" in recording_data:
        data["downloaded_files"] = recording_data["downloaded_files"]
    return data


async def skyvern_browser_session_close(
    session_id: Annotated[str | None, Field(description="Session ID to close (uses current if not specified)")] = None,
) -> dict[str, Any]:
    """Close a browser session when you're done. Frees cloud resources.

    Returns session_id and closed status, plus app_url for the live view and recording_url alongside the recordings list.
    Closes the specified session or the current active session.
    """
    if session_id and (err := validate_browser_session_id(session_id, "skyvern_browser_session_close")):
        return err

    current = get_current_session()
    await drain_action_log_events()
    closed_id: str | None = None

    with Timer() as timer:
        try:
            if session_id:
                matching_cloud_session = (
                    current.context is not None
                    and current.context.mode == "cloud_session"
                    and current.context.session_id == session_id
                )

                skyvern = get_skyvern()
                result = None
                close_error: Exception | None = None
                try:
                    result = await do_session_close(skyvern, session_id)
                    clear_session_ref_map(session_id=session_id)
                    delete_session_trajectories(session_id)
                except Exception as e:
                    close_error = e

                # A cloud session connects its browser lazily, so the matching session may
                # have no local browser to tear down.
                if matching_cloud_session and current.browser is not None:
                    try:
                        await current.browser.close()
                    except Exception as browser_err:
                        if close_error is not None:
                            raise browser_err from close_error
                        raise
                    finally:
                        set_current_session(SessionState())
                elif current.context and current.context.session_id == session_id:
                    set_current_session(SessionState())

                if close_error is not None:
                    raise close_error
                if result is None:
                    raise RuntimeError("Expected session close result after successful close operation")

                timer.mark("sdk")
                recording_data = await _fetch_session_recording_data(skyvern, session_id)
                return make_result(
                    "skyvern_browser_session_close",
                    data=_session_close_data(result.session_id, result.closed, recording_data),
                    timing_ms=timer.timing_ms,
                )

            if current.browser is None and current.context and current.context.session_id:
                skyvern = get_skyvern()
                closed_id = current.context.session_id
                try:
                    result = await do_session_close(skyvern, closed_id)
                finally:
                    clear_session_ref_map(session_id=closed_id)
                    delete_session_trajectories(closed_id)
                    set_current_session(SessionState())
                timer.mark("sdk")
                recording_data = await _fetch_session_recording_data(skyvern, closed_id)
                return make_result(
                    "skyvern_browser_session_close",
                    data=_session_close_data(result.session_id, result.closed, recording_data),
                    timing_ms=timer.timing_ms,
                )

            if current.browser is None:
                # A failed session_create can leave a connected broker client with no session.
                await _release_extension_broker_place()
                return make_result(
                    "skyvern_browser_session_close",
                    ok=False,
                    error=make_error(
                        ErrorCode.NO_ACTIVE_BROWSER,
                        "No active session to close",
                        "Provide a session_id or create a session first",
                    ),
                )

            closed_id = current.context.session_id if current.context else None
            is_extension_session = current.context is not None and current.context.mode == "extension"
            try:
                await close_current_session()
            finally:
                if is_extension_session:
                    await _release_extension_broker_place()
            timer.mark("sdk")

        except Exception as e:
            return make_result(
                "skyvern_browser_session_close",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(ErrorCode.SDK_ERROR, str(e), "Failed to close session"),
            )

    skyvern = get_skyvern()
    recording_data = await _fetch_session_recording_data(skyvern, closed_id)
    return make_result(
        "skyvern_browser_session_close",
        data=_session_close_data(closed_id, True, recording_data),
        timing_ms=timer.timing_ms,
    )


async def skyvern_browser_session_list() -> dict[str, Any]:
    """List all active browser sessions. Use to find available sessions to connect to. Returns every
    active session in one call — it takes no arguments and does not paginate (no page/page_size)."""
    with Timer() as timer:
        try:
            skyvern = get_skyvern()
            sessions = await do_session_list(skyvern)
            timer.mark("sdk")

            session_data = [
                {
                    "session_id": s.session_id,
                    "status": s.status,
                    "started_at": s.started_at,
                    "timeout": s.timeout,
                    "runnable_id": s.runnable_id,
                    "available": s.available,
                }
                for s in sessions
            ]

        except ValueError as e:
            return make_result(
                "skyvern_browser_session_list",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.SDK_ERROR,
                    str(e),
                    "Listing sessions requires SKYVERN_API_KEY",
                ),
            )
        except Exception as e:
            return make_result(
                "skyvern_browser_session_list",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(ErrorCode.SDK_ERROR, str(e), "Failed to list sessions"),
            )

    current = get_current_session()
    current_id = current.context.session_id if current.context else None

    return make_result(
        "skyvern_browser_session_list",
        data={
            "sessions": session_data,
            "count": len(session_data),
            "current_session_id": current_id,
        },
        timing_ms=timer.timing_ms,
    )


async def skyvern_browser_session_get(
    session_id: Annotated[str, "Browser session ID to get details for"],
) -> dict[str, Any]:
    """Get details about a specific browser session -- status, timeout, availability.

    The result includes app_url for the live view and recording_url for the first recording.
    """
    if err := validate_browser_session_id(session_id, "skyvern_browser_session_get"):
        return err

    with Timer() as timer:
        try:
            skyvern = get_skyvern()
            session = await skyvern.get_browser_session(session_id)
            timer.mark("sdk")
        except Exception as e:
            return make_result(
                "skyvern_browser_session_get",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(ErrorCode.BROWSER_NOT_FOUND, str(e), "Check the session ID is correct"),
            )

    current = get_current_session()
    is_current = current.context and current.context.session_id == session_id

    recordings = [{"url": r.url, "filename": r.filename} for r in (session.recordings or [])]
    downloaded_files = [{"url": f.url, "filename": f.filename} for f in (session.downloaded_files or [])]

    recording_url = recordings[0]["url"] if recordings else None
    return make_result(
        "skyvern_browser_session_get",
        browser_context=BrowserContext(mode="cloud_session", session_id=session_id) if is_current else None,
        data={
            "app_url": session.app_url,
            "session_id": session.browser_session_id,
            "status": session.status,
            "started_at": session.started_at.isoformat() if session.started_at else None,
            "completed_at": session.completed_at.isoformat() if session.completed_at else None,
            "timeout": session.timeout,
            "runnable_id": session.runnable_id,
            "is_current": is_current,
            "recordings": recordings,
            "recording_url": recording_url,
            "downloaded_files": downloaded_files,
            **session_detail_fields(session),
        },
        timing_ms=timer.timing_ms,
    )


async def skyvern_browser_session_connect(
    session_id: Annotated[str | None, Field(description="Cloud session ID (pbs_...)")] = None,
    cdp_url: Annotated[str | None, Field(description="CDP WebSocket URL")] = None,
) -> dict[str, Any]:
    """Connect to an existing browser -- a cloud session by ID or any browser via CDP URL.

    Use this to resume work in a previously created session or attach to an external browser.
    """
    if session_id and (err := validate_browser_session_id(session_id, "skyvern_browser_session_connect")):
        return err

    if not session_id and not cdp_url:
        return make_result(
            "skyvern_browser_session_connect",
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                "Must provide session_id or cdp_url",
                "Specify which browser to connect to",
            ),
        )

    with Timer() as timer:
        try:
            browser, ctx = await resolve_browser(session_id=session_id, cdp_url=cdp_url)
            timer.mark("sdk")
        except (CdpUrlNotAllowedError, BrowserSessionNotFoundError) as e:
            return make_result(
                "skyvern_browser_session_connect",
                ok=False,
                timing_ms=timer.timing_ms,
                error=no_browser_error(e),
            )
        except Exception as e:
            return make_result(
                "skyvern_browser_session_connect",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(ErrorCode.BROWSER_NOT_FOUND, str(e), "Check the session ID or CDP URL is valid"),
            )

    return make_result(
        "skyvern_browser_session_connect",
        browser_context=ctx,
        data={"connected": True},
        timing_ms=timer.timing_ms,
    )

import asyncio
import base64
import binascii
import dataclasses
import json
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from typing import TypedDict
from urllib.parse import urlparse

import structlog
from fastapi import Depends, HTTPException, Path, Query, Request, Response, status
from pydantic import ValidationError

from skyvern import analytics
from skyvern.config import settings
from skyvern.exceptions import (
    TOO_MANY_STARTING_BROWSER_SESSIONS_ERROR_CODE,
    BrowserSessionExtensionUnconfirmed,
    BrowserSessionNotExtendable,
    ExternalBrowserUnavailable,
)
from skyvern.forge import app
from skyvern.forge.agent_functions import STANDALONE_BROWSER_SESSION_FEATURE_NAME
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
from skyvern.forge.sdk.core.permissions.permission_checker_factory import PermissionCheckerFactory
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now
from skyvern.forge.sdk.routes.agent_protocol import _project_run_list_for_role, _redact_workflow_run_list
from skyvern.forge.sdk.routes.code_samples import (
    CLOSE_BROWSER_SESSION_CODE_SAMPLE_PYTHON,
    CLOSE_BROWSER_SESSION_CODE_SAMPLE_TS,
    CREATE_BROWSER_SESSION_CODE_SAMPLE_PYTHON,
    CREATE_BROWSER_SESSION_CODE_SAMPLE_TS,
    EXTEND_BROWSER_SESSION_CODE_SAMPLE_CURL,
    EXTEND_BROWSER_SESSION_CODE_SAMPLE_PYTHON,
    GET_BROWSER_SESSION_CODE_SAMPLE_PYTHON,
    GET_BROWSER_SESSION_CODE_SAMPLE_TS,
    GET_BROWSER_SESSIONS_CODE_SAMPLE_PYTHON,
    GET_BROWSER_SESSIONS_CODE_SAMPLE_TS,
)
from skyvern.forge.sdk.routes.pagination import MAX_PAGE
from skyvern.forge.sdk.routes.routers import base_router
from skyvern.forge.sdk.routes.streaming.auth import bind_embed_token_principal
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.schemas.persistent_browser_sessions import (
    API_BROWSER_SESSION_CREATED_BY,
    BeforeSessionCommit,
    PersistentBrowserSession,
    PersistentBrowserSessionStatus,
    is_external_cdp_session,
    is_final_status,
)
from skyvern.forge.sdk.services import org_auth_service
from skyvern.forge.sdk.services.browser_session_redaction import (
    BrowserSessionAddressResponse,
    redact_browser_session_addresses,
)
from skyvern.forge.sdk.services.request_principal import AuthKind, RequestPrincipal, get_request_principal
from skyvern.forge.sdk.services.request_reads import note_artifact_reads
from skyvern.forge.sdk.services.route_authorization import require_request_actions
from skyvern.forge.sdk.services.stream_embed_token import (
    EmbedPermission,
    EmbedPolicy,
    InvalidEmbedToken,
    mint_embed_bootstrap_token,
    mint_embed_viewer_token,
    verify_embed_bootstrap_token,
)
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRun
from skyvern.schemas.action_log import (
    ACTION_LOG_DEFAULT_PAGE_SIZE,
    ACTION_LOG_MAX_BODY_BYTES,
    ACTION_LOG_MAX_PAGE_SIZE,
    ActionLogBatchRequest,
    ActionLogBatchResponse,
    ActionLogEvent,
    ActionLogPage,
    sanitize_action_log_event,
)
from skyvern.schemas.browser_session_kind import BrowserSessionKind
from skyvern.schemas.browser_session_metadata import BrowserSessionMetadata, BrowserSessionWorkflowMetadata
from skyvern.schemas.browser_session_timeouts import (
    MAX_EXTENDED_TIMEOUT,
    MAX_TIMEOUT,
    max_lifetime_exceeded_warning,
    max_timeout_exceeded_warning,
)
from skyvern.schemas.browser_sessions import (
    BrowserSessionEmbedTokenResponse,
    CreateBrowserSessionEmbedTokenRequest,
    CreateBrowserSessionRequest,
    EmbedSettings,
    ExchangeBrowserSessionEmbedTokenRequest,
    ExchangeBrowserSessionEmbedTokenResponse,
    ExtendBrowserSessionRequest,
    RegisterExternalBrowserSessionRequest,
    UpdateBrowserSessionRequest,
)
from skyvern.schemas.proxy_pinning import should_generate_proxy_session_id
from skyvern.schemas.runs import ProxyLocation
from skyvern.utils.json_response import CompactJSONResponse
from skyvern.webeye.external_cdp_sessions import (
    close_expired_external_cdp_sessions,
    connect_external_cdp_browser,
    seal_cdp_url,
)
from skyvern.webeye.schemas import BrowserSessionResponse

LOG = structlog.get_logger(__name__)


class _CreateSessionOptions(TypedDict, total=False):
    before_commit: BeforeSessionCommit
    enable_external_downloads: bool
    egress_route_id: str


MAX_OPEN_EXTERNAL_BROWSER_SESSIONS = 5
MAX_EXTERNAL_REGISTRATION_ATTEMPTS_PER_MINUTE = 10
# ponytail: a per-process bound on in-flight registration probes; a shared limiter if API pods cannot each absorb 4.
_REGISTRATION_PROBES = asyncio.Semaphore(4)

_ACTION_LOG_MAX_PAST_AGE = timedelta(days=7)
_ACTION_LOG_MAX_FUTURE_SKEW = timedelta(minutes=5)
_ACTION_LOG_MAX_CURSOR_LENGTH = 256


def _browser_session_not_found() -> HTTPException:
    return HTTPException(status_code=404, detail={"code": "browser_session_not_found"})


async def _redact_browser_session_addresses(
    responses: Sequence[BrowserSessionAddressResponse],
    organization_id: str,
    *,
    task_v2_browser_session_id: str | None = None,
) -> None:
    await redact_browser_session_addresses(
        responses,
        organization_id,
        app.AGENT_FUNCTION,
        get_request_principal(),
        task_v2_browser_session_id=task_v2_browser_session_id,
    )


async def _filter_credential_inaccessible_sessions(
    sessions: list[PersistentBrowserSession], organization_id: str
) -> list[PersistentBrowserSession]:
    if not sessions:
        return []
    principal = get_request_principal()
    if await app.AGENT_FUNCTION.redact_inaccessible_browser_session_artifacts(principal, organization_id):
        return sessions
    profile_ids = {session.browser_profile_id for session in sessions if session.browser_profile_id}
    try:
        profile_accessible_ids = {session.persistent_browser_session_id for session in sessions}
        if principal is None:
            profile_accessible_ids = {
                session.persistent_browser_session_id for session in sessions if not session.browser_profile_id
            }
        elif profile_ids and await app.AGENT_FUNCTION.credential_folders_restricted(organization_id):
            links_by_profile = await app.DATABASE.credentials.get_browser_profile_credential_links(
                profile_ids, organization_id
            )
            credential_ids = {credential_id for links in links_by_profile.values() for credential_id, _ in links}
            accessible_credential_ids = await app.AGENT_FUNCTION.accessible_credential_ids(
                principal, "credential.use", credential_ids
            )
            profile_accessible_ids = {
                session.persistent_browser_session_id
                for session in sessions
                if not session.browser_profile_id
                or {credential_id for credential_id, _ in links_by_profile.get(session.browser_profile_id, [])}
                <= accessible_credential_ids
            }
        run_credential_accessible_ids = await app.AGENT_FUNCTION.accessible_browser_session_ids(
            principal,
            organization_id,
            {session.persistent_browser_session_id for session in sessions},
        )
    except Exception:
        LOG.warning(
            "Browser session credential authorization failed; denying",
            organization_id=organization_id,
            exc_info=True,
        )
        return []
    return [
        session
        for session in sessions
        if session.persistent_browser_session_id in profile_accessible_ids
        and session.persistent_browser_session_id in run_credential_accessible_ids
    ]


async def _read_action_log_body(request: Request) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > ACTION_LOG_MAX_BODY_BYTES:
                raise HTTPException(status_code=413, detail={"code": "action_log_body_too_large"})
        except ValueError:
            pass

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > ACTION_LOG_MAX_BODY_BYTES:
            raise HTTPException(status_code=413, detail={"code": "action_log_body_too_large"})
    return bytes(body)


def _validate_action_log_timestamps(events: list[ActionLogEvent]) -> None:
    now = datetime.now(timezone.utc)
    earliest = now - _ACTION_LOG_MAX_PAST_AGE
    latest = now + _ACTION_LOG_MAX_FUTURE_SKEW
    if any(event.occurred_at < earliest or event.occurred_at > latest for event in events):
        raise HTTPException(status_code=422, detail={"code": "invalid_action_log_timestamp"})


def _encode_action_log_cursor(artifact: Artifact) -> str:
    created_at = artifact.created_at
    if created_at.tzinfo is not None:
        created_at = created_at.astimezone(timezone.utc).replace(tzinfo=None)
    value = json.dumps([created_at.isoformat(), artifact.artifact_id], separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def _decode_action_log_cursor(cursor: str | None) -> tuple[datetime | None, str | None]:
    if cursor is None:
        return None, None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        created_at_raw, artifact_id = json.loads(base64.urlsafe_b64decode(padded).decode())
        if not isinstance(created_at_raw, str) or not isinstance(artifact_id, str) or not artifact_id:
            raise ValueError
        created_at = datetime.fromisoformat(created_at_raw)
        if created_at.tzinfo is not None:
            created_at = created_at.astimezone(timezone.utc).replace(tzinfo=None)
        return created_at, artifact_id
    except (binascii.Error, json.JSONDecodeError, UnicodeDecodeError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=422, detail={"code": "invalid_action_log_cursor"}) from exc


@base_router.get(
    "/browser_sessions/history",
    include_in_schema=False,
)
@base_router.get(
    "/browser_sessions/history/",
    include_in_schema=False,
)
async def get_browser_sessions_all(
    current_org: Organization = Depends(org_auth_service.get_current_org),
    page: int = Query(1, ge=1, le=MAX_PAGE, description="Page number for pagination"),
    page_size: int = Query(10, ge=1, le=100, description="Number of items per page"),
) -> list[BrowserSessionResponse]:
    """Get all browser sessions for the organization"""
    analytics.capture("skyvern-oss-agent-browser-sessions-get-all")

    async with app.DATABASE.Session.reading():
        browser_sessions = await app.DATABASE.browser_sessions.get_persistent_browser_sessions_history(
            current_org.organization_id,
            page=page,
            page_size=page_size,
        )
        browser_sessions = await _filter_credential_inaccessible_sessions(browser_sessions, current_org.organization_id)

        responses = await BrowserSessionResponse.from_browser_sessions(
            browser_sessions, app.STORAGE, organization_id=current_org.organization_id
        )
        await _redact_browser_session_addresses(responses, current_org.organization_id)
        return responses


@base_router.get(
    "/browser_sessions/{session_id}/metadata", response_model=BrowserSessionMetadata, include_in_schema=False
)
async def get_browser_session_metadata(
    session_id: str = Path(..., pattern=r"^pbs_[0-9]{1,20}$"),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> BrowserSessionMetadata:
    """Read stored metadata without reconciling or contacting browser infrastructure."""
    session = await app.DATABASE.browser_sessions.get_persistent_browser_session(
        session_id, current_org.organization_id
    )
    if session is None:
        raise _browser_session_not_found()
    session_status = session.status
    if session_status is None:
        raise HTTPException(status_code=503, detail={"code": "browser_session_metadata_unavailable"})
    runs = await app.DATABASE.workflow_runs.get_workflow_metadata_for_browser_session(
        session_id, current_org.organization_id
    )
    return BrowserSessionMetadata(
        browser_session_id=session.persistent_browser_session_id,
        organization_id=session.organization_id,
        status=PersistentBrowserSessionStatus(session_status),
        created_at=session.created_at,
        completed_at=session.completed_at,
        runnable_id=session.runnable_id,
        associated_workflow_runs=[BrowserSessionWorkflowMetadata.model_validate(run) for run in runs[:100]],
        association_index_complete=len(runs) <= 100,
    )


@base_router.post(
    "/browser_sessions",
    response_model=BrowserSessionResponse,
    tags=["Browser Sessions"],
    openapi_extra={
        "x-fern-sdk-method-name": "create_browser_session",
        "x-fern-examples": [
            {
                "code-samples": [
                    {"sdk": "python", "code": CREATE_BROWSER_SESSION_CODE_SAMPLE_PYTHON},
                    {"sdk": "typescript", "code": CREATE_BROWSER_SESSION_CODE_SAMPLE_TS},
                ]
            }
        ],
    },
    description="Create a browser session that persists across multiple runs",
    summary="Create a session",
    responses={
        200: {"description": "Successfully created browser session"},
        400: {"description": "Invalid request"},
        403: {"description": "Unauthorized - Invalid or missing authentication"},
        404: {"description": "Browser profile not found"},
        429: {
            "description": "Too many browser sessions are starting for this organization at once. "
            "Retry after the number of seconds in the Retry-After header.",
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["detail", "error_code"],
                        "properties": {
                            "detail": {"type": "string"},
                            "error_code": {"type": "string", "enum": [TOO_MANY_STARTING_BROWSER_SESSIONS_ERROR_CODE]},
                        },
                    }
                }
            },
        },
    },
)
@base_router.post(
    "/browser_sessions/",
    response_model=BrowserSessionResponse,
    include_in_schema=False,
)
async def create_browser_session(
    browser_session_request: CreateBrowserSessionRequest = CreateBrowserSessionRequest(),
    current_org: Organization = Depends(org_auth_service.get_current_org),
    user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
) -> BrowserSessionResponse:
    browser_session, timeout_warning = await create_standalone_browser_session(
        browser_session_request, current_org, user_id if user_id is not None else API_BROWSER_SESSION_CREATED_BY
    )
    response = await BrowserSessionResponse.from_browser_session(browser_session)
    response.warning = timeout_warning
    await _redact_browser_session_addresses([response], current_org.organization_id)
    return response


async def create_standalone_browser_session(
    browser_session_request: CreateBrowserSessionRequest,
    current_org: Organization,
    created_by: str,
    before_commit: BeforeSessionCommit | None = None,
) -> tuple[PersistentBrowserSession, str | None]:
    timeout_minutes = browser_session_request.timeout
    timeout_warning: str | None = None
    if timeout_minutes is not None and timeout_minutes > MAX_TIMEOUT:
        timeout_warning = max_timeout_exceeded_warning(timeout_minutes)
        LOG.info(
            "Capping requested browser session timeout to the maximum",
            requested_timeout_minutes=timeout_minutes,
            capped_timeout_minutes=MAX_TIMEOUT,
            organization_id=current_org.organization_id,
        )
        timeout_minutes = MAX_TIMEOUT
    proxy_location = browser_session_request.proxy_location
    proxy_session_id = browser_session_request.proxy_session_id
    egress_route_id = browser_session_request.egress_route_id
    if browser_session_request.browser_profile_id:
        profile = await app.DATABASE.browser_sessions.get_browser_profile(
            browser_session_request.browser_profile_id,
            current_org.organization_id,
        )
        if not profile:
            raise HTTPException(
                status_code=404,
                detail=f"Browser profile {browser_session_request.browser_profile_id} not found",
            )
        # Many clients send null for a field that nobody set, so null counts as left out.
        if (
            egress_route_id is None
            and proxy_session_id is None
            and (proxy_location is None or should_generate_proxy_session_id(proxy_location))
        ):
            proxy_location = proxy_location or profile.proxy_location
            proxy_session_id = profile.proxy_session_id
    # With an egress route, the manager refuses any proxy the caller also named.
    if egress_route_id is None:
        if proxy_session_id and proxy_location is None:
            proxy_location = ProxyLocation.RESIDENTIAL_ISP
        if proxy_session_id and not should_generate_proxy_session_id(proxy_location):
            raise HTTPException(
                status_code=400,
                detail="proxy_session_id is only supported with RESIDENTIAL_ISP proxy_location",
            )

    await PermissionCheckerFactory.get_instance().check_browser_session_access(current_org)
    await app.AGENT_FUNCTION.validate_enterprise_feature_access(
        organization_id=current_org.organization_id,
        feature_names={STANDALONE_BROWSER_SESSION_FEATURE_NAME},
    )
    create_options: _CreateSessionOptions = {}
    if browser_session_request.enable_external_downloads:
        create_options["enable_external_downloads"] = True
    if egress_route_id is not None:
        create_options["egress_route_id"] = egress_route_id
    if before_commit is not None:
        create_options["before_commit"] = before_commit
    async with app.AGENT_FUNCTION.browser_session_create_admission(organization_id=current_org.organization_id):
        browser_session = await app.PERSISTENT_SESSIONS_MANAGER.create_session(
            organization_id=current_org.organization_id,
            url=browser_session_request.url,
            timeout_minutes=timeout_minutes,
            proxy_location=proxy_location,
            proxy_session_id=proxy_session_id,
            extensions=browser_session_request.extensions,
            browser_type=browser_session_request.browser_type,
            browser_profile_id=browser_session_request.browser_profile_id,
            generate_browser_profile=browser_session_request.generate_browser_profile,
            needs_live_view=browser_session_request.needs_live_view,
            created_by=created_by,
            session_kind=BrowserSessionKind.api,
            **create_options,
            browser_settings=browser_session_request.browser_settings,
            bot_protection=browser_session_request.bot_protection,
        )
    return browser_session, timeout_warning


@base_router.post(
    "/browser_sessions/external",
    response_model=BrowserSessionResponse,
    include_in_schema=False,
)
@base_router.post(
    "/browser_sessions/external/",
    response_model=BrowserSessionResponse,
    include_in_schema=False,
)
async def register_external_browser_session(
    request: RegisterExternalBrowserSessionRequest,
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> BrowserSessionResponse:
    organization_id = current_org.organization_id
    browser_sessions = app.DATABASE.browser_sessions
    try:
        sealed_cdp_url = await seal_cdp_url(request.cdp_url)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Registering an external browser needs encryption enabled on this deployment (ENABLE_ENCRYPTION).",
        )
    if _REGISTRATION_PROBES.locked():
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many external browser registrations are in progress. Retry shortly.",
        )
    async with _REGISTRATION_PROBES:
        # Not every deployment runs a reaper, so expired registrations are closed here rather than counted.
        await close_expired_external_cdp_sessions(browser_sessions, organization_id)
        reserved = await browser_sessions.reserve_external_cdp_session(
            organization_id,
            request.timeout,
            max_open=MAX_OPEN_EXTERNAL_BROWSER_SESSIONS,
            max_attempts_per_minute=MAX_EXTERNAL_REGISTRATION_ATTEMPTS_PER_MINUTE,
        )
        if reserved is None:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"An organization can hold {MAX_OPEN_EXTERNAL_BROWSER_SESSIONS} external browser registrations "
                f"at once and attempt {MAX_EXTERNAL_REGISTRATION_ATTEMPTS_PER_MINUTE} per minute. Close one or wait, "
                "then retry.",
            )
        session_id = reserved.persistent_browser_session_id
        try:
            probe = await connect_external_cdp_browser(request.cdp_url)
            try:
                await probe.close()
            except Exception as error:
                # A peer the probe cannot detach from would strand a driver on every later attach too.
                LOG.warning("Failed to detach the registration probe", error_type=type(error).__name__)
                raise ExternalBrowserUnavailable("connection failed") from None
        except Exception:
            await browser_sessions.update_persistent_browser_session(
                session_id, status="failed", organization_id=organization_id, completed_at=naive_utc_now()
            )
            raise
    browser_session = await browser_sessions.update_persistent_browser_session(
        session_id, status="running", organization_id=organization_id, upstream_cdp_url=sealed_cdp_url
    )
    LOG.info(
        "Registered external CDP browser session",
        browser_session_id=session_id,
        organization_id=organization_id,
        cdp_host=urlparse(request.cdp_url).hostname,
        timeout_minutes=request.timeout,
    )
    response = await BrowserSessionResponse.from_browser_session(browser_session)
    await _redact_browser_session_addresses([response], organization_id)
    return response


@base_router.post(
    "/browser_sessions/{browser_session_id}/close",
    tags=["Browser Sessions"],
    openapi_extra={
        "x-fern-sdk-method-name": "close_browser_session",
        "x-fern-examples": [
            {
                "code-samples": [
                    {"sdk": "python", "code": CLOSE_BROWSER_SESSION_CODE_SAMPLE_PYTHON},
                    {"sdk": "typescript", "code": CLOSE_BROWSER_SESSION_CODE_SAMPLE_TS},
                ]
            }
        ],
    },
    description="Close a session. Once closed, the session cannot be used again.",
    summary="Close a session",
    responses={
        200: {"description": "Successfully closed browser session"},
        404: {"description": "Browser session not found"},
        403: {"description": "Unauthorized - Invalid or missing authentication"},
    },
)
@base_router.post(
    "/browser_sessions/{browser_session_id}/close/",
    include_in_schema=False,
)
async def close_browser_session(
    browser_session_id: str = Path(
        ...,
        description="The ID of the browser session to close. completed_at, recordings, downloads and the browser profile are written when the session's cleanup finishes, which can be after this call returns. browser_session_id starts with `pbs_`",
        examples=["pbs_123456"],
    ),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> CompactJSONResponse:
    # Keep the owned-row read for 404; the manager still runs for completed rows because it owns the revocation barrier.
    browser_session = await app.DATABASE.browser_sessions.get_persistent_browser_session(
        browser_session_id,
        current_org.organization_id,
    )
    if not browser_session:
        raise HTTPException(status_code=404, detail=f"Browser session {browser_session_id} not found")
    await app.PERSISTENT_SESSIONS_MANAGER.close_session(
        current_org.organization_id,
        browser_session_id,
        wait_for_close_ack=True,
    )
    LOG.info(
        "Browser session close acknowledged",
        browser_session_id=browser_session_id,
        organization_id=current_org.organization_id,
        close_stage="ack",
    )
    return CompactJSONResponse(
        content={"message": "Browser session closed"},
        status_code=200,
        media_type="application/json",
    )


@base_router.post(
    "/browser_sessions/{browser_session_id}/extend",
    response_model=BrowserSessionResponse,
    tags=["Browser Sessions"],
    openapi_extra={
        "x-fern-sdk-method-name": "extend_browser_session",
        "x-fern-examples": [
            {
                "code-samples": [
                    {"sdk": "python", "code": EXTEND_BROWSER_SESSION_CODE_SAMPLE_PYTHON},
                    {"sdk": "curl", "code": EXTEND_BROWSER_SESSION_CODE_SAMPLE_CURL},
                ]
            }
        ],
    },
    description=(
        f"Extend a live browser session by a number of minutes. Sessions are created with a timeout of at most "
        f"{MAX_TIMEOUT} minutes and can be extended, one or more times, up to a total lifetime of "
        f"{MAX_EXTENDED_TIMEOUT} minutes ({MAX_EXTENDED_TIMEOUT // 60} hours). The minutes are added to the "
        "session's current deadline. A request for more than the remaining headroom is granted the remainder, and "
        "the response carries a warning. The response's `timeout` is the session's new total budget in minutes, "
        "counted from when the session started."
    ),
    summary="Extend a session",
    responses={
        200: {"description": "Successfully extended browser session"},
        404: {"description": "Browser session not found"},
        403: {"description": "Unauthorized - Invalid or missing authentication"},
        409: {
            "description": (
                "Conflict - the browser session is closing or has ended, is about to expire, is already at its "
                "maximum lifetime, or runs on infrastructure whose lifetime is fixed at creation"
            )
        },
        202: {
            "description": (
                "Accepted - the extension was requested but its effect could not be confirmed yet. The body "
                "carries the session as last recorded and a `warning`; read `timeout` back with a GET rather "
                "than retrying, because each retry adds again."
            )
        },
    },
)
@base_router.post(
    "/browser_sessions/{browser_session_id}/extend/",
    response_model=BrowserSessionResponse,
    include_in_schema=False,
)
async def extend_browser_session(
    request: ExtendBrowserSessionRequest,
    browser_session_id: str = Path(
        ..., description="The ID of the browser session. browser_session_id starts with `pbs_`", examples=["pbs_123456"]
    ),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> BrowserSessionResponse:
    existing = await app.PERSISTENT_SESSIONS_MANAGER.get_session(browser_session_id, current_org.organization_id)
    if not existing:
        raise HTTPException(status_code=404, detail=f"Browser session {browser_session_id} not found")
    if is_final_status(existing.status):
        raise HTTPException(
            status_code=409,
            detail=f"Browser session {browser_session_id} has already ended and can no longer be extended.",
        )
    if is_external_cdp_session(existing):
        raise HTTPException(
            status_code=409,
            detail=f"Browser session {browser_session_id} is a registered external browser whose lifetime is fixed.",
        )
    try:
        extension = await app.PERSISTENT_SESSIONS_MANAGER.extend_session(
            browser_session_id, current_org.organization_id, request.additional_minutes
        )
    except BrowserSessionNotExtendable as ex:
        raise HTTPException(status_code=409, detail=str(ex)) from ex
    except BrowserSessionExtensionUnconfirmed as ex:
        # The signal landed, so a retry would add again. 202 is the one status the SDK never retries
        # on its own, and the session row catches up on its next renewal.
        current = await app.PERSISTENT_SESSIONS_MANAGER.get_session(browser_session_id, current_org.organization_id)
        unconfirmed = await BrowserSessionResponse.from_browser_session(current or existing)
        unconfirmed.warning = (
            f"{ex} Do not retry: the extension was requested and will apply; read the session's timeout "
            "back with a GET."
        )
        await _redact_browser_session_addresses([unconfirmed], current_org.organization_id)
        return CompactJSONResponse(status_code=202, content=unconfirmed.model_dump(mode="json"))
    # No storage: an extension needs neither the download nor the recording listing, and each costs an S3 call.
    response = await BrowserSessionResponse.from_browser_session(extension.session)
    if extension.granted_minutes < request.additional_minutes:
        response.warning = max_lifetime_exceeded_warning(
            request.additional_minutes, extension.granted_minutes, extension.session.timeout_minutes
        )
    await _redact_browser_session_addresses([response], current_org.organization_id)
    return response


@base_router.patch(
    "/browser_sessions/{browser_session_id}",
    response_model=BrowserSessionResponse,
    tags=["Browser Sessions"],
    openapi_extra={
        "x-fern-sdk-method-name": "update_browser_session",
    },
    description=(
        "Update a live browser session. Currently supports toggling generate_browser_profile, which is read "
        "when the session ends to decide whether to save its browser profile. A session hosted by an external "
        "browser provider fixes it at creation and returns 409."
    ),
    summary="Update a session",
    responses={
        200: {"description": "Successfully updated browser session"},
        404: {"description": "Browser session not found"},
        403: {"description": "Unauthorized - Invalid or missing authentication"},
        409: {
            "description": "Conflict - browser session is closing or has already ended, or its generate_browser_profile "
            "was fixed when it was created"
        },
    },
)
@base_router.patch(
    "/browser_sessions/{browser_session_id}/",
    response_model=BrowserSessionResponse,
    include_in_schema=False,
)
async def update_browser_session(
    request: UpdateBrowserSessionRequest,
    browser_session_id: str = Path(
        ..., description="The ID of the browser session. browser_session_id starts with `pbs_`", examples=["pbs_123456"]
    ),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> BrowserSessionResponse:
    existing = await app.PERSISTENT_SESSIONS_MANAGER.get_session(browser_session_id, current_org.organization_id)
    if not existing:
        raise HTTPException(status_code=404, detail=f"Browser session {browser_session_id} not found")
    # The flag is read at teardown, so toggling it after the session has ended has no effect and
    # would make a later profile-creation attempt treat the missing archive as a transient upload.
    if is_final_status(existing.status):
        raise HTTPException(
            status_code=409,
            detail=f"Browser session {browser_session_id} has already ended and can no longer be updated.",
        )
    if request.generate_browser_profile != existing.generate_browser_profile and (
        app.AGENT_FUNCTION.browser_session_profile_capture_fixed(existing)
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Browser session {browser_session_id} was started with generate_browser_profile="
                f"{str(existing.generate_browser_profile).lower()}, which cannot change after creation. "
                "Create a new session with generate_browser_profile set to capture a browser profile."
            ),
        )
    updated = await app.DATABASE.browser_sessions.set_open_persistent_browser_session_profile_generation(
        browser_session_id, current_org.organization_id, request.generate_browser_profile
    )
    if updated is None:
        raise HTTPException(
            status_code=409,
            detail=f"Browser session {browser_session_id} is closing or has ended and can no longer be updated.",
        )
    response = await BrowserSessionResponse.from_browser_session(updated, app.STORAGE)
    await _redact_browser_session_addresses([response], current_org.organization_id)
    return response


_EMBED_TOKEN_MINTER_AUTH_KINDS = frozenset({AuthKind.api_key, AuthKind.scoped_api_key, AuthKind.member_api_key})


@base_router.get("/embed_settings", response_model=EmbedSettings, include_in_schema=False)
async def get_embed_settings(
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> EmbedSettings:
    policy = await app.DATABASE.browser_sessions.get_embed_policy(current_org.organization_id)
    return EmbedSettings(**dataclasses.asdict(policy))


@base_router.put("/embed_settings", response_model=EmbedSettings, include_in_schema=False)
async def update_embed_settings(
    settings_update: EmbedSettings,
    current_org: Organization = Depends(org_auth_service.get_current_org),
    _request_authorization: None = Depends(require_request_actions(frozenset({"organization.settings.update"}))),
) -> EmbedSettings:
    policy = await app.DATABASE.browser_sessions.set_embed_policy(
        current_org.organization_id, EmbedPolicy(**settings_update.model_dump())
    )
    LOG.info(
        "Updated embed settings",
        organization_id=current_org.organization_id,
        allowed_browsing_hosts=policy.allowed_browsing_hosts,
        allow_file_uploads=policy.allow_file_uploads,
    )
    return EmbedSettings(**dataclasses.asdict(policy))


async def _authorize_embed_stream(
    principal: RequestPrincipal,
    organization_id: str,
    browser_session_id: str,
    permission: EmbedPermission,
) -> None:
    session = await app.PERSISTENT_SESSIONS_MANAGER.get_session(browser_session_id, organization_id)
    if not session:
        raise HTTPException(status_code=404, detail=f"Browser session {browser_session_id} not found")
    if is_final_status(session.status):
        raise HTTPException(status_code=409, detail=f"Browser session {browser_session_id} has already ended.")
    folder_action = "workflow_run.execute" if permission == EmbedPermission.control else "workflow_run.read"
    try:
        allowed = await app.AGENT_FUNCTION.authorize_browser_session_stream(
            principal, organization_id, browser_session_id
        )
        if allowed:
            await app.AGENT_FUNCTION.enforce_folder_access(
                principal, folder_action, {"browser_session_id": browser_session_id}
            )
            await app.AGENT_FUNCTION.enforce_browser_session_credential_use(principal, browser_session_id)
    except (HTTPException, PermissionError):
        allowed = False
    if not allowed:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This API key cannot stream this session.")


@base_router.post(
    "/browser_sessions/{browser_session_id}/embed_tokens",
    response_model=BrowserSessionEmbedTokenResponse,
    include_in_schema=False,
)
async def create_browser_session_embed_token(
    request: CreateBrowserSessionEmbedTokenRequest,
    response: Response,
    browser_session_id: str = Path(..., examples=["pbs_123456"]),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> BrowserSessionEmbedTokenResponse:
    principal = get_request_principal()
    # Embeds re-resolve the minting key on every connect, which needs a key and no signed-in user alongside it.
    if (
        principal is None
        or principal.auth_kind not in _EMBED_TOKEN_MINTER_AUTH_KINDS
        or principal.api_key_token_id is None
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Embed tokens must be created from your backend with an x-api-key and no Authorization header.",
        )
    organization_id = current_org.organization_id
    await _authorize_embed_stream(principal, organization_id, browser_session_id, request.permission)

    token, expires_at = mint_embed_bootstrap_token(
        organization_id=organization_id,
        browser_session_id=browser_session_id,
        permission=request.permission,
        api_key_token_id=principal.api_key_token_id,
        parent_origin=request.parent_origin,
        viewer_ttl=timedelta(seconds=request.ttl_seconds),
    )
    LOG.info(
        "Issued browser session embed token",
        browser_session_id=browser_session_id,
        organization_id=organization_id,
        permission=request.permission.value,
        parent_origin=request.parent_origin,
        expires_at=expires_at.isoformat(),
    )
    response.headers["Cache-Control"] = "no-store"
    return BrowserSessionEmbedTokenResponse(
        token=token,
        expires_at=expires_at,
        permission=request.permission,
        parent_origin=request.parent_origin,
        embed_url=f"{settings.SKYVERN_APP_URL.rstrip('/')}/embed/browser-sessions/{browser_session_id}",
    )


@base_router.post(
    "/browser_sessions/{browser_session_id}/embed_tokens/exchange",
    response_model=ExchangeBrowserSessionEmbedTokenResponse,
    include_in_schema=False,
)
async def exchange_browser_session_embed_token(
    request: ExchangeBrowserSessionEmbedTokenRequest,
    response: Response,
    browser_session_id: str = Path(..., examples=["pbs_123456"]),
) -> ExchangeBrowserSessionEmbedTokenResponse:
    response.headers["Cache-Control"] = "no-store"
    rejected = HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Embed token is invalid or was used.")
    try:
        claims = verify_embed_bootstrap_token(request.token)
    except InvalidEmbedToken as exc:
        LOG.info("Rejecting embed token exchange with an invalid token.", reason=str(exc))
        raise rejected from exc
    if claims.browser_session_id != browser_session_id:
        raise rejected
    if not await bind_embed_token_principal(claims):
        raise rejected
    principal = get_request_principal()
    if principal is None:
        raise rejected
    await _authorize_embed_stream(principal, claims.organization_id, browser_session_id, claims.permission)
    # Redeem last so a failed check leaves the token usable for a retry.
    if not await app.DATABASE.browser_sessions.redeem_embed_token(
        token_id=claims.token_id, organization_id=claims.organization_id, expires_at=claims.expires_at
    ):
        LOG.warning(
            "Rejecting replayed embed token",
            organization_id=claims.organization_id,
            browser_session_id=browser_session_id,
        )
        raise rejected

    token, expires_at = mint_embed_viewer_token(claims)
    return ExchangeBrowserSessionEmbedTokenResponse(token=token, expires_at=expires_at, permission=claims.permission)


@base_router.get(
    "/browser_sessions/{browser_session_id}",
    response_model=BrowserSessionResponse,
    tags=["Browser Sessions"],
    openapi_extra={
        "x-fern-sdk-method-name": "get_browser_session",
        "x-fern-examples": [
            {
                "code-samples": [
                    {"sdk": "python", "code": GET_BROWSER_SESSION_CODE_SAMPLE_PYTHON},
                    {"sdk": "typescript", "code": GET_BROWSER_SESSION_CODE_SAMPLE_TS},
                ]
            }
        ],
    },
    description="Get details about a specific browser session, including the browser address for cdp connection.",
    summary="Get a session",
    responses={
        200: {"description": "Successfully retrieved browser session details"},
        404: {"description": "Browser session not found"},
        403: {"description": "Unauthorized - Invalid or missing authentication"},
        503: {
            "description": "Downloaded files could not be returned",
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["detail"],
                        "properties": {
                            "detail": {
                                "type": "object",
                                "required": ["code", "retryable"],
                                "properties": {
                                    "code": {"type": "string", "enum": ["downloaded_files_unavailable"]},
                                    "retryable": {"type": "boolean"},
                                },
                            }
                        },
                    }
                }
            },
        },
    },
)
@base_router.get(
    "/browser_sessions/{browser_session_id}/",
    response_model=BrowserSessionResponse,
    include_in_schema=False,
)
async def get_browser_session(
    browser_session_id: str = Path(
        ..., description="The ID of the browser session. browser_session_id starts with `pbs_`", examples=["pbs_123456"]
    ),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> BrowserSessionResponse:
    analytics.capture("skyvern-oss-agent-browser-session-get")
    # Polled every few seconds per live session; a dead runtime shows up on a later poll.
    browser_session = await app.PERSISTENT_SESSIONS_MANAGER.get_session(
        browser_session_id,
        current_org.organization_id,
        reconcile_in_background=True,
    )
    if not browser_session:
        raise HTTPException(status_code=404, detail=f"Browser session {browser_session_id} not found")
    response = await BrowserSessionResponse.from_browser_session(
        browser_session,
        app.STORAGE,
        fail_download_lookup=True,
        concurrent_listings=True,
    )
    await _redact_browser_session_addresses([response], current_org.organization_id)
    return response


@base_router.get(
    "/browser_sessions/{browser_session_id}/workflow_runs",
    response_model=list[WorkflowRun],
    include_in_schema=False,
)
@base_router.get(
    "/browser_sessions/{browser_session_id}/workflow_runs/",
    response_model=list[WorkflowRun],
    include_in_schema=False,
)
async def get_workflow_runs_for_browser_session(
    browser_session_id: str = Path(
        ..., description="The ID of the browser session. browser_session_id starts with `pbs_`", examples=["pbs_123456"]
    ),
    page: int = Query(1, ge=1, le=MAX_PAGE, description="Page number for pagination"),
    page_size: int = Query(10, ge=1, le=100, description="Number of items per page"),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> list[WorkflowRun]:
    browser_session = await app.PERSISTENT_SESSIONS_MANAGER.get_session(
        browser_session_id,
        current_org.organization_id,
    )
    if not browser_session:
        raise HTTPException(status_code=404, detail=f"Browser session {browser_session_id} not found")
    workflow_runs = await app.WORKFLOW_SERVICE.get_workflow_runs_for_browser_session(
        browser_session_id=browser_session_id,
        organization_id=current_org.organization_id,
        page=page,
        page_size=page_size,
    )
    workflow_runs = await _redact_workflow_run_list(workflow_runs, current_org.organization_id)
    await _redact_browser_session_addresses(workflow_runs, current_org.organization_id)
    return await _project_run_list_for_role(workflow_runs)


@base_router.get(
    "/browser_sessions",
    response_model=list[BrowserSessionResponse],
    tags=["Browser Sessions"],
    openapi_extra={
        "x-fern-sdk-method-name": "get_browser_sessions",
        "x-fern-examples": [
            {
                "code-samples": [
                    {"sdk": "python", "code": GET_BROWSER_SESSIONS_CODE_SAMPLE_PYTHON},
                    {"sdk": "typescript", "code": GET_BROWSER_SESSIONS_CODE_SAMPLE_TS},
                ]
            }
        ],
    },
    description="Get all active browser sessions for the organization",
    summary="Get active browser sessions",
    responses={
        200: {"description": "Successfully retrieved all active browser sessions"},
        403: {"description": "Unauthorized - Invalid or missing authentication"},
    },
)
@base_router.get(
    "/browser_sessions/",
    response_model=list[BrowserSessionResponse],
    include_in_schema=False,
)
async def get_browser_sessions(
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> list[BrowserSessionResponse]:
    """Get all active browser sessions for the organization"""
    analytics.capture("skyvern-oss-agent-browser-sessions-get")
    async with app.DATABASE.Session.reading():
        browser_sessions = await app.PERSISTENT_SESSIONS_MANAGER.get_active_sessions(current_org.organization_id)
        visible_ids = await app.DATABASE.browser_sessions.get_folder_visible_browser_session_ids(
            current_org.organization_id,
            [browser_session.persistent_browser_session_id for browser_session in browser_sessions],
        )
        visible_sessions = [
            browser_session
            for browser_session in browser_sessions
            if browser_session.persistent_browser_session_id in visible_ids
        ]
        visible_sessions = await _filter_credential_inaccessible_sessions(visible_sessions, current_org.organization_id)
        responses = await BrowserSessionResponse.from_browser_sessions(
            visible_sessions, app.STORAGE, organization_id=current_org.organization_id
        )
        await _redact_browser_session_addresses(responses, current_org.organization_id)
        return responses


@base_router.post(
    "/browser_sessions/{browser_session_id}/action_logs",
    response_model=ActionLogBatchResponse,
    include_in_schema=False,
)
async def create_browser_session_action_logs(
    request: Request,
    browser_session_id: str = Path(..., description="The ID of the browser session.", examples=["pbs_123456"]),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> ActionLogBatchResponse:
    body = await _read_action_log_body(request)
    try:
        batch = ActionLogBatchRequest.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail={"code": "invalid_action_log_batch"}) from exc
    events = [sanitize_action_log_event(event) for event in batch.events]
    _validate_action_log_timestamps(events)

    # Ownership is all this needs (closed sessions still accept logs), so no runtime reconciliation.
    browser_session = await app.DATABASE.browser_sessions.get_persistent_browser_session(
        browser_session_id,
        current_org.organization_id,
    )
    if browser_session is None:
        raise _browser_session_not_found()

    for event in events:
        await app.ARTIFACT_MANAGER.create_browser_session_action_log_artifact(
            organization_id=current_org.organization_id,
            browser_session_id=browser_session_id,
            event=event,
        )
    return ActionLogBatchResponse(accepted=len(events))


@base_router.get(
    "/browser_sessions/{browser_session_id}/action_logs",
    response_model=ActionLogPage,
    include_in_schema=False,
)
async def get_browser_session_action_logs(
    browser_session_id: str = Path(..., description="The ID of the browser session.", examples=["pbs_123456"]),
    cursor: str | None = Query(default=None, max_length=_ACTION_LOG_MAX_CURSOR_LENGTH),
    page_size: int = Query(default=ACTION_LOG_DEFAULT_PAGE_SIZE, ge=1, le=ACTION_LOG_MAX_PAGE_SIZE),
    current_org: Organization = Depends(org_auth_service.get_current_org),
) -> ActionLogPage:
    browser_session = await app.DATABASE.browser_sessions.get_persistent_browser_session(
        browser_session_id,
        current_org.organization_id,
    )
    if browser_session is None:
        raise _browser_session_not_found()
    if not await app.AGENT_FUNCTION.can_access_browser_session_artifacts(
        get_request_principal(), current_org.organization_id, browser_session_id
    ):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail={"code": "browser_session_artifacts_forbidden"}
        )

    created_after, artifact_id_after = _decode_action_log_cursor(cursor)
    artifacts = await app.DATABASE.artifacts.list_artifacts_for_browser_session_by_type_after(
        browser_session_id=browser_session_id,
        organization_id=current_org.organization_id,
        artifact_type=ArtifactType.BROWSER_SESSION_ACTION_LOG,
        created_after=created_after,
        artifact_id_after=artifact_id_after,
        limit=page_size,
    )
    page_artifacts = artifacts
    events: list[ActionLogEvent] = []
    seen_event_ids: set[str] = set()
    for artifact in page_artifacts:
        data = await app.ARTIFACT_MANAGER.retrieve_artifact(artifact)
        if data is None:
            LOG.warning(
                "Browser session action log artifact is unavailable",
                artifact_id=artifact.artifact_id,
                browser_session_id=browser_session_id,
            )
            continue
        try:
            event = sanitize_action_log_event(ActionLogEvent.model_validate_json(data))
            event_id = str(event.event_id)
            if event_id in seen_event_ids:
                continue
            seen_event_ids.add(event_id)
            events.append(event)
            note_artifact_reads((artifact,))
        except ValidationError:
            LOG.warning(
                "Browser session action log artifact is invalid",
                artifact_id=artifact.artifact_id,
                browser_session_id=browser_session_id,
            )

    events.sort(key=lambda event: event.order_key)
    next_cursor = _encode_action_log_cursor(page_artifacts[-1]) if page_artifacts else None
    return ActionLogPage(events=events, next_cursor=next_cursor)

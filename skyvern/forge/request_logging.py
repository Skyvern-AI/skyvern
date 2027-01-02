from __future__ import annotations

import asyncio
import json
import re
import sys
import time
import typing
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import StrEnum
from functools import lru_cache, partial

import structlog
from fastapi.dependencies.utils import get_flat_params
from fastapi.routing import APIRoute
from opentelemetry import trace
from pydantic import AliasChoices, BaseModel
from starlette.concurrency import iterate_in_threadpool
from starlette.datastructures import Headers
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import ClientDisconnect
from starlette.responses import Response

from skyvern import analytics
from skyvern.config import settings
from skyvern.constants import SKYVERN_CLI_USER_AGENT, SKYVERN_MCP_USER_AGENT
from skyvern.forge import app
from skyvern.forge.log_redaction import (
    REDACTED,
    is_url_log_key,
    redact_sensitive_fields,
    strip_url_queries_in_printed_object,
    strip_url_queries_in_text,
    strip_url_query,
)
from skyvern.forge.payload_limits import RequestBodyTooLarge, read_request_body_limited
from skyvern.forge.request_privacy import private_logging_scope, private_request_audit, private_request_path
from skyvern.forge.sdk.core.security import ApiKeyGeneration, ApiKeyHint
from skyvern.forge.sdk.forge_log import exception_log_fields

if typing.TYPE_CHECKING:  # pragma: no cover - import only for type hints
    from typing import Awaitable, Callable

    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.types import Message, Receive, Scope, Send

    from skyvern.forge.sdk.services.request_principal import RequestPrincipal

LOG = structlog.get_logger()

_SENSITIVE_ENDPOINTS = {
    "PUT /v1/webhooks/headers",
    # The internal Power BI hops carry a run capability and customer query/result data.
    "POST /api/v1/internal/powerbi/native-query",
    # Removed, but a worker from an earlier release still calls it.
    "POST /api/v1/internal/powerbi/query",
    "POST /api/v1/internal/gmail/inbox",
    "POST /api/v1/internal/gmail/organize",
    "POST /api/v1/internal/gmail/send",
    "POST /api/v1/internal/gmail/attachment",
    "POST /api/v1/internal/gmail/native/inbox",
    "POST /api/v1/internal/gmail/native/organize",
    "POST /api/v1/internal/gmail/native/attachment",
    "POST /api/v1/internal/gmail/trigger-read",
    "POST /api/v1/internal/integrations/actions/capability",
    "POST /api/v1/internal/integrations/actions/run",
    # A connected app's records, and the text a caller sends to it.
    "GET /api/v1/integrations/actions",
    "POST /api/v1/integrations/actions/run",
    "POST /api/v1/internal/gmail/login-code",
    # Agent reports can contain credentials before route redaction.
    "POST /v1/agent_feedback",
    "GET /api/v1/users/me/onboarding",
    "POST /api/v1/users/me/onboarding",
    "POST /api/v1/credentials",
    "POST /v1/credentials",
    "POST /v1/credentials/onepassword/create",
    "POST /v1/credentials/azure_credential/create",
    "POST /v1/credentials/totp",
    "POST /v1/otp-bound/credentials/totp",
    "POST /api/v1/totp",
    "GET /v1/credentials/totp",
    "PUT /v1/google/oauth/config",
    "PUT /api/v1/google/oauth/config",
    "POST /v1/google/oauth/callback",
    "POST /api/v1/google/oauth/callback",
    "POST /v1/integrations/google/drive/picker-token",
    "POST /api/v1/integrations/google/drive/picker-token",
    "POST /v1/recipes/jobs/apply",
    "POST /v1/browser_sessions/external",
    # Editor-assist bodies carry workflow YAML and code, which can hold secrets.
    "POST /v1/workflow/suggest-goal",
    "POST /v1/workflow/convert-yaml-to-blocks",
    # Plain-language requests, generated DAX and preview rows are customer content.
    "POST /v1/powerbi/dax-assist/suggest",
    "POST /v1/powerbi/dax-assist/preview",
    "POST /api/v1/powerbi/dax-assist/suggest",
    "POST /api/v1/powerbi/dax-assist/preview",
    # Payment-provider events carry customer billing details (name, email, address, card metadata).
    "POST /api/v1/stripe_webhook",
    # Identity-provider session events embed the full user record (email, name, linked Google account).
    "POST /api/v1/clerk-webhook",
    # Invitations carry the invitee's email address.
    "POST /v1/organizations/rbac/invitations",
    "POST /api/v1/organizations/rbac/invitations",
    "POST /api/v1/internal/gmail/capability",
    "POST /api/v1/internal/gmail/native/capability",
    "POST /api/v1/internal/gmail/trigger-capability",
    "POST /api/v1/internal/drive/get",
    "POST /api/v1/internal/drive/list",
    "POST /api/v1/internal/drive/download",
}
# A caller can send a key under any header name, so only these headers are logged.
_LOGGED_HEADERS = frozenset(
    {
        "accept",
        "accept-encoding",
        "accept-language",
        "cache-control",
        "connection",
        "content-encoding",
        "content-length",
        "content-type",
        "host",
        "mcp-method",
        "mcp-protocol-version",
        "origin",
        "sec-ch-ua",
        "sec-ch-ua-mobile",
        "sec-ch-ua-platform",
        "sec-fetch-dest",
        "sec-fetch-mode",
        "sec-fetch-site",
        "traceparent",
        "user-agent",
        "webhook-id",
        "webhook-timestamp",
        "x-amzn-trace-id",
        "x-fern-language",
        "x-fern-runtime",
        "x-fern-runtime-version",
        "x-fern-sdk-name",
        "x-fern-sdk-version",
        "x-forwarded-for",
        "x-forwarded-host",
        "x-forwarded-port",
        "x-forwarded-proto",
        "x-load-test-id",
        "x-max-iterations-override",
        "x-max-steps-override",
        "x-ms-client-request-id",
        "x-ms-workflow-id",
        "x-ms-workflow-run-id",
        "x-request-id",
        "x-skyvern-event-id",
        "x-skyvern-timestamp",
        "x-user-agent",
    }
)
# Covers /events and every sender-specific receiver, such as /standard-webhook-events.
SIGNED_TRIGGER_RECEIVER_ENDPOINT = re.compile(r"^POST /(?:api/)?v1/triggers/[^/]+/(?:[a-z]+-)*events$")
_APP_EVENT_RECEIVER_ENDPOINT = re.compile(r"^POST /(?:api/)?v1/app-events/[^/]+$")
_AD_ATTRIBUTION_WITHDRAWAL_ENDPOINT = re.compile(r"^POST /(?:api/)?v1/ad-attribution/withdraw$")
_SENSITIVE_ENDPOINT_PATTERNS = (
    re.compile(r"^POST /(?:api/)?v1/ad-attribution(?:/withdraw)?$"),
    re.compile(r"^(?:POST|PUT) /(?:api/)?v1/(?:otp-bound/)?credentials(?:/.*)?$"),
    re.compile(r"^(?:GET|POST|PUT|DELETE) /(?:api/)?v1/email-forwarding(?:/.*)?$"),
    # What people and their AI employees write to each other.
    re.compile(r"^(?:GET|POST|PUT|PATCH) /(?:api/)?v1/employee(?:s|-questions)(?:/.*)?$"),
    re.compile(r"^POST /(?:api/)?v1/email/(?:inbound/[^/]+|sns-inbound)$"),
    # Twilio credentials and inbound SMS codes must stay opaque even with malformed bodies.
    re.compile(r"^(?:POST|PUT|PATCH|DELETE) /(?:api/)?v1/(?:integrations/twilio|sms)(?:/.*)?$"),
    # MCP arguments and results can contain arbitrary secrets, including malformed JSON.
    re.compile(r"^[^ ]+ /mcp(?:/.*)?$", re.DOTALL),
    # OAuth grants carry form-encoded client secrets, codes and pending session ids, and their responses carry tokens.
    re.compile(r"^POST /oauth/(?:token|consent|callback|session)$"),
    # Key connection saves carry an app's API key.
    re.compile(r"^(?:POST|PUT) /(?:api/)?v1/integrations/oauth/[^/]+/connections(?:/[^/]+/key)?$"),
    re.compile(r"^(?:POST|PUT) /(?:api/)?v1/integrations/mcp-servers(?:/.*)?$", re.DOTALL),
    # These answers hold their own credential: the path of a hosted payment session, or a machine's enrollment code.
    re.compile(
        r"^POST /(?:api/)?v1/(?:billing/(?:portal|checkout|change-tier|credit-packs|trial/charge/cancel)|checkout/.+"
        r"|desktop-machines/enrollment-codes)$"
    ),
    # Marketplace service routes return freshly minted client secrets.
    re.compile(r"^POST /(?:api/)?v1/marketplace(?:/.*)?$"),
    # Embed token exchanges carry a bootstrap credential.
    re.compile(r"^POST /(?:api/)?v1/browser_embeds/(?:start|renew)$"),
    re.compile(r"^GET /(?:api/)?v1/browser_embeds/[^/]+/view$"),
    re.compile(r"^POST /(?:api/)?v1/browser_sessions/[^/]+/embed_tokens/exchange$"),
    # Account deletion confirmations carry the emailed single-use token.
    re.compile(
        r"^POST /(?:api/)?v1/(?:organizations/[^/]+/account-deletion|internal/account-deletion/[^/]+)/[^/]+/confirm$"
    ),
    # A trigger's body can hold a password.
    re.compile(r"^(?:POST|PUT|PATCH) /(?:api/)?v1/triggers(?:/[^/]+)?$"),
    # Signed trigger events contain arbitrary caller-provided payloads.
    SIGNED_TRIGGER_RECEIVER_ENDPOINT,
    _APP_EVENT_RECEIVER_ENDPOINT,
    # Skyplane authority calls carry runtime capabilities, tool arguments, agent feedback text and delivered files.
    re.compile(r"^[^ ]+ /api/v1/skyplane(?:/.*)?$"),
    # Ember chat bodies can hold pasted credentials before the route's safety screen runs.
    re.compile(r"^POST /v1/(?:workflow/copilot|ember)/.+$"),
)
# These take an agent's definition or a text for one, and the answer to a refused request quotes it. The folder route
# answers with the whole agent, too.
_DEFINITION_ENDPOINT_PATTERNS = (
    re.compile(r"^POST /(?:api/)?v1/workflows(?:/[^/]+)?(?:/validate)?$"),
    re.compile(r"^PUT /(?:api/)?v1/workflows/[^/]+(?:/folder)?$"),
    re.compile(r"^POST /(?:api/)?v1/(?:(?:prompts|suggest)/[^/]+|generate/task|feedback|utilities/curl-to-http)$"),
)
# Only these routes keep a cleaned text of the request in the log, by the rule that every answer follows: ids, status,
# timing and run settings keep their values, URLs keep only query names, and every other value is blanked.
_RUN_PAYLOAD_ENDPOINT_PATTERNS = (
    *_DEFINITION_ENDPOINT_PATTERNS,
    re.compile(r"^POST /(?:api/)?v1/(?:otp-bound/)?run/(?:tasks|agents|workflows)(?:/.*)?$"),
    re.compile(r"^POST /api/v[12]/(?:otp-bound/)?tasks$"),
    re.compile(r"^POST /(?:api/)?v1/(?:otp-bound/)?workflows/[^/]+/run$"),
    re.compile(r"^POST /(?:api/)?v1/(?:otp-bound/)?workflows/runs/[^/]+/(?:retry|continue)$"),
    re.compile(r"^POST /(?:api/)?v1/sdk/run_action$"),
    re.compile(r"^POST /(?:api/)?v1/scripts/[^/]+/(?:run|blocks|review)$"),
    re.compile(r"^POST /(?:api/)?v1/workflow_run_groups$"),
    re.compile(r"^POST /(?:api/)?v1/desktop-machines/[^/]+/workflow-runs$"),
    re.compile(r"^(?:POST|PUT) /(?:api/)?v1/workflows/[^/]+/schedules(?:/.*)?$"),
    # Webhook replays return the run's delivered payload.
    re.compile(r"^POST /(?:api/)?v1/(?:runs|tasks)/[^/]+/retry_webhook$"),
    re.compile(r"^POST /(?:api/)?v1/internal/runs/[^/]+/test-webhook$"),
)
_RUN_PAYLOAD_KEPT_KEYS = frozenset(
    {
        "status",
        "status_code",
        "run_type",
        "task_type",
        "engine",
        "run_with",
        "browser_type",
        "proxy_location",
        "browser_seed_source",
        "created_at",
        "modified_at",
        "queued_at",
        "started_at",
        "finished_at",
        "next_attempt_at",
        "attempt",
        "step_count",
        "latency_ms",
        "max_steps",
        "max_screenshot_scrolls",
        "max_elapsed_time_minutes",
        "download_timeout",
        "cron_expression",
        "timezone",
        "error_code",
        "detail",
        "block_labels",
    }
)
# Keys whose objects and lists are walked; their own scalar values are blanked like any other.
_RUN_PAYLOAD_CONTAINER_KEYS = frozenset({"items", "run_request", "errors", "attempts", "script_run"})
# Kept under `detail`. The `input` and `ctx` that a FastAPI validation error echoes are blanked.
_ERROR_DETAIL_KEPT_KEYS = frozenset({"type", "loc", "msg", "code", "message"})
_RUN_PAYLOAD_ID_RE = re.compile(r"^[a-z]{1,5}_[0-9]+$")
_RUN_PAYLOAD_URL_RE = re.compile(r"(?:[a-z][a-z0-9+.-]*:/)?/\S*", re.IGNORECASE)
_RUN_PAYLOAD_ROOT = object()
_STRIPE_WEBHOOK_ENDPOINT = "POST /api/v1/stripe_webhook"
_ROUTE_OWNED_REQUEST_BODY_ENDPOINT_PATTERNS = (
    _APP_EVENT_RECEIVER_ENDPOINT,
    re.compile(r"^POST /(?:api/)?v1/email/(?:inbound/[^/]+|sns-inbound)$"),
    re.compile(
        r"^POST /api/v1/internal/gmail/(?:inbox|attachment|send|organize|trigger-read|native/(?:inbox|attachment|organize))$"
    ),
    re.compile(r"^POST /api/v1/(?:clerk-webhook|csp-report|email/(?:resend-webhook|unsubscribe))$"),
    re.compile(r"^POST /api/v1/internal/integrations/actions/run$"),
    re.compile(r"^POST /v1/browser_sessions/[^/]+/action_logs$"),
    re.compile(r"^[^ ]+ /api/v1/skyplane/(?!authority/(?:file-delivery|result-delivery)$).+$"),
    # The route is gone, but old benchmark checkouts still POST screenshot batches here; never buffer them for the log.
    re.compile(r"^POST /api/v1/eval/browser-sessions/[^/]+/artifacts$"),
)
_MULTIPART_REQUEST_BODY_ENDPOINTS = frozenset({"POST /v1/recipes/seo/backlinks"})
# Binary bodies streamed on purpose; buffering them for the log would hold a whole file in memory.
_STREAMING_RESPONSE_ENDPOINTS = frozenset(
    {"POST /api/v1/internal/gmail/attachment", "POST /api/v1/internal/gmail/native/attachment"}
)
_STREAMING_RESPONSE_ENDPOINTS = _STREAMING_RESPONSE_ENDPOINTS.union({"POST /api/v1/internal/drive/download"})
# These routes write their own rate-capped log line; a raw line per request would bypass that cap.
_SELF_LOGGED_ENDPOINTS = frozenset({"POST /api/v1/csp-report"})
_MAX_BODY_LENGTH = 1000
_READ_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_HTTP_METHODS = _READ_METHODS | {"POST", "PUT", "PATCH", "DELETE"}
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})
_SDK_USER_AGENTS = {"skyvern-sdk", SKYVERN_MCP_USER_AGENT, SKYVERN_CLI_USER_AGENT}
_SDK_RUNTIMES = {
    "python",
    "cpython",
    "node",
    "browser",
    "web-worker",
    "deno",
    "bun",
    "react-native",
    "workerd",
    "edge-runtime",
    "unknown",
}
# 404/405 are dominated by internet scanners and MCP clients probing GET for an SSE stream;
# there is nothing to act on, so they stay out of the warn tier.
_ROUTINE_CLIENT_ERROR_STATUSES = frozenset({404, 405})
_MAX_RESPONSE_READ_BYTES = 1024 * 1024  # 1 MB — skip logging bodies larger than this
_BINARY_PLACEHOLDER = "<binary>"
_LOGGABLE_CONTENT_TYPES = {"text/", "application/json"}
_STREAMING_CONTENT_TYPES = ("text/event-stream", "application/x-ndjson")
_BROWSER_DOWNLOAD_ENDPOINT_RE = re.compile(r"^/v1/browser_sessions/pbs_[0-9]{1,20}/downloads/[A-Za-z0-9_-]{1,100}/?$")
_ACTION_LOG_ENDPOINT_RE = re.compile(r"^/v1/browser_sessions/[^/]+/action_logs/?$")
_raw_request_exception_logger: ContextVar[typing.Callable[[int], None] | None] = ContextVar(
    "raw_request_exception_logger", default=None
)
_raw_request_stream_success_logger: ContextVar[typing.Callable[[int, str], None] | None] = ContextVar(
    "raw_request_stream_success_logger", default=None
)


class AuthFailureReason(StrEnum):
    invalid = "invalid"
    revoked = "revoked"
    expired = "expired"
    not_found = "not_found"


@dataclass
class _RequestIdentity:
    start_time: float = field(default_factory=time.monotonic)
    error_code: str | None = None
    organization_id: str | None = None
    organization_name: str | None = None
    org_age: int | None = None
    integration_platform: str | None = None
    principal: RequestPrincipal | None = None
    principal_resolution_key: tuple[str, bytes | None] | None = None
    principal_resolution_conflict: bool = False
    bearer_identity_status: str | None = None
    api_key_generation: ApiKeyGeneration | None = None
    auth_failure_reason: AuthFailureReason | None = None
    # Called only for a refused key, so successful requests never parse it.
    api_key_hint: typing.Callable[[], ApiKeyHint | None] | None = None
    api_key_token_id: str | None = None
    principal_resolution_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    load_shed: bool = False


_request_identity: ContextVar[_RequestIdentity | None] = ContextVar("raw_request_identity", default=None)


def get_request_principal_state() -> _RequestIdentity | None:
    return _request_identity.get()


def set_request_organization(
    organization_id: str | None,
    organization_name: str | None = None,
    org_age: int | None = None,
) -> None:
    """Attribute the in-flight ``api.raw_request`` record to the authenticated organization.

    Auth resolves in a child task of this middleware, and a ContextVar rebound there never
    reaches the middleware that emits the record. Mutating the holder bound before
    ``call_next`` does, because the child inherits the same object.
    """
    identity = _request_identity.get()
    if identity is None:
        return
    if organization_id:
        if identity.principal is not None and organization_id != identity.principal.organization_id:
            identity.principal_resolution_conflict = True
            return
        identity.organization_id = organization_id
    if organization_name:
        identity.organization_name = organization_name
    if org_age is not None:
        identity.org_age = org_age


def set_request_api_key_generation(generation: ApiKeyGeneration) -> None:
    identity = _request_identity.get()
    if identity is not None:
        identity.api_key_generation = generation


def set_request_api_key_hint(hint: typing.Callable[[], ApiKeyHint | None]) -> None:
    identity = _request_identity.get()
    if identity is not None:
        identity.api_key_hint = hint


def set_request_auth_failure_reason(reason: AuthFailureReason, *, api_key_token_id: str | None = None) -> None:
    identity = _request_identity.get()
    if identity is not None:
        identity.auth_failure_reason = reason
        identity.api_key_token_id = api_key_token_id


def clear_request_api_key_telemetry() -> None:
    identity = _request_identity.get()
    if identity is not None:
        identity.api_key_generation = None
        identity.auth_failure_reason = None
        identity.api_key_hint = None
        identity.api_key_token_id = None


def mark_request_load_shed() -> None:
    """Log this request's 503 at warning level: the server shed it on purpose under load, before doing any work."""
    identity = _request_identity.get()
    if identity is not None:
        identity.load_shed = True


def set_request_principal(
    principal: RequestPrincipal,
    resolution_key: tuple[str, bytes | None],
    bearer_identity_status: str,
) -> None:
    identity = _request_identity.get()
    if identity is None:
        return
    # The bound member key takes precedence over any bearer principal observed earlier in this request.
    if principal.auth_kind == "member_api_key":
        identity.principal = principal
        identity.principal_resolution_key = resolution_key
        identity.bearer_identity_status = bearer_identity_status
    elif identity.principal is None:
        identity.principal = principal
        identity.principal_resolution_key = resolution_key
        identity.bearer_identity_status = bearer_identity_status
    elif identity.principal_resolution_key != resolution_key:
        identity.principal_resolution_conflict = True


def _identity_log_fields() -> dict[str, str | int | bool | None]:
    identity = _request_identity.get()
    if identity is None:
        return {}
    fields: dict[str, str | int | bool | None] = {}
    if identity.organization_id:
        fields["organization_id"] = identity.organization_id
    if identity.organization_name:
        fields["organization_name"] = identity.organization_name
    if identity.org_age is not None:
        fields["org_age"] = identity.org_age
    if identity.integration_platform is not None:
        fields["integration_platform"] = identity.integration_platform
    if identity.api_key_generation is not None:
        fields["api_key_generation"] = identity.api_key_generation.value
    if identity.auth_failure_reason is not None:
        fields["auth_failure_reason"] = identity.auth_failure_reason.value
        hint = identity.api_key_hint() if identity.api_key_hint is not None else None
        if hint is not None:
            fields["api_key_suffix"] = hint.suffix
            fields["api_key_claimed_organization_id"] = hint.claimed_organization_id
        if identity.api_key_token_id is not None:
            fields["api_key_token_id"] = identity.api_key_token_id
    if identity.principal is not None:
        # Explicit nulls: "resolved, no user" must stay distinguishable from an unauthenticated request.
        fields["auth_kind"] = identity.principal.auth_kind.value
        fields["user_id"] = identity.principal.user_id
        fields["org_role"] = identity.principal.org_role
        fields["org_role_claim"] = identity.principal.org_role_claim
        fields["token_has_organization_claim"] = identity.principal.token_has_organization_claim
        fields["bearer_identity_status"] = identity.bearer_identity_status
        fields["principal_resolution_conflict"] = identity.principal_resolution_conflict
    return fields


def _should_log_request_bodies() -> bool:
    identity = _request_identity.get()
    if identity is None or identity.organization_id is None:
        return True
    return app.AGENT_FUNCTION.should_log_request_bodies(identity.organization_id)


def _schedule_validation_error_code(status_code: int, response_body: str) -> str | None:
    if status_code != 400:
        return None
    try:
        response = json.loads(response_body)
    except json.JSONDecodeError:
        return None
    detail = response.get("detail") if isinstance(response, dict) else None
    if isinstance(detail, str) and detail.startswith("Missing schedule parameters for workflow "):
        return "missing_schedule_parameters"
    return None


def _sdk_version(value: str | None) -> str | None:
    # The browser SDK sends the entire navigator.userAgent as its runtime version.
    if value and len(value) <= 48 and re.fullmatch(r"v?\d+(?:\.\d+){0,3}(?:-(?:alpha|beta|rc)\.?\d*)?", value):
        return value
    return None


def _sdk_client_kind(name: str | None, language: str, user_agent: str, *, loopback: bool) -> str:
    if user_agent == SKYVERN_MCP_USER_AGENT:
        # The hosted MCP server calls this API over loopback for each tool call.
        return "mcp-hosted" if loopback else "mcp"
    if user_agent == SKYVERN_CLI_USER_AGENT:
        return "cli"
    if language == "python" or name == "skyvern":
        return "python-sdk"
    if language in {"javascript", "typescript"} or name == "@skyvern/client":
        return "node-sdk"
    if user_agent == "skyvern-sdk" and name is None and not language:
        return "sdk"
    return "other"


def _capture_sdk_api_call(scope: Scope, status_code: int | None, *, completed: bool) -> None:
    if not settings.SKYVERN_DEVELOPER_TELEMETRY:
        return
    try:
        path = scope["path"].rstrip("/")
        if (
            path == "/mcp"
            or path.startswith("/mcp/")
            or path in {"/health", "/healthz", "/heartbeat", "/v1/heartbeat", "/api/v1/heartbeat"}
        ):
            return
        headers = Headers(scope=scope)
        user_agent = headers.get("x-user-agent", "").lower()
        name = headers.get("x-fern-sdk-name")
        if name is None and user_agent not in _SDK_USER_AGENTS:
            return

        identity = _request_identity.get()
        organization_id = identity.organization_id if identity is not None else None
        # Unauthenticated requests have no organization and do not belong in per-organization usage.
        if identity is None or not organization_id:
            return
        language = headers.get("x-fern-language", "")
        runtime = headers.get("x-fern-runtime", "")
        data = {
            "$process_person_profile": False,
            "organization_id": organization_id,
            "sdk_name": name if name in {"skyvern", "@skyvern/client"} else None,
            "sdk_version": _sdk_version(headers.get("x-fern-sdk-version")),
            "sdk_language": language if language.lower() in {"python", "javascript", "typescript"} else None,
            "sdk_runtime": runtime if runtime.lower() in _SDK_RUNTIMES else None,
            "sdk_runtime_version": _sdk_version(headers.get("x-fern-runtime-version")),
            "x_user_agent": user_agent if user_agent in _SDK_USER_AGENTS else None,
            "client_kind": _sdk_client_kind(
                name, language.lower(), user_agent, loopback=(scope.get("client") or ("",))[0] in _LOOPBACK_HOSTS
            ),
            "method": scope["method"] if scope["method"] in _HTTP_METHODS else "OTHER",
            "route": getattr(scope.get("route"), "path", None),
            "status_code": status_code,
            "ok": completed and status_code is not None and status_code < 400,
            "duration_ms": (time.monotonic() - identity.start_time) * 1000,
            "environment": settings.ENV,
        }
        if identity.error_code:
            data["error_code"] = identity.error_code
        analytics.capture(
            "sdk_api_call",
            data=data,
            distinct_id=f"org:{organization_id}" if organization_id else None,
            api_key=settings.MCP_POSTHOG_PROJECT_API_KEY,
            host=settings.MCP_POSTHOG_PROJECT_HOST,
            developer_telemetry=True,
        )
    except Exception as exc:  # noqa: BLE001
        LOG.debug("SDK telemetry capture failed", error_type=type(exc).__name__)


def integration_platform_from_user_agent(user_agent: str | None) -> str | None:
    if not isinstance(user_agent, str) or not user_agent.strip():
        return None

    value = user_agent.casefold()
    if re.search(r"(?<![\w-])zapier(?![\w-])", value):
        return "zapier"
    if re.search(r"(?<![\w-])n8n(?![\w-])", value):
        return "n8n"
    if value.startswith("make/") or re.search(r"\bmake\.com\b", value) or "integromat" in value:
        return "make"
    if re.search(r"(?<![\w-])workato(?![\w-])", value):
        return "workato"
    return "other"


def _sanitize_headers(headers: typing.Mapping[str, str]) -> dict[str, str]:
    return {
        name: strip_url_queries_in_text(value) for name, value in headers.items() if name.lower() in _LOGGED_HEADERS
    }


def _client_ip_from_headers(headers: typing.Mapping[str, str]) -> str | None:
    # First hop may be client-supplied (spoofable); acceptable for Datadog alert grouping.
    value = headers.get("x-forwarded-for")
    if not value:
        return None
    first_hop = value.split(",")[0].strip()
    return first_hop or None


def _is_fixture_endpoint(request: Request) -> bool:
    return request.url.path.rstrip("/") == "/api/v1/eval-fixtures" or request.url.path.startswith(
        "/api/v1/eval-fixtures/"
    )


def _is_sensitive_endpoint(request: Request) -> bool:
    endpoint = f"{request.method.upper()} {request.url.path.rstrip('/')}"
    return (
        private_request_path(request.scope) is not None
        or _is_fixture_endpoint(request)
        or endpoint in _SENSITIVE_ENDPOINTS
        or any(pattern.fullmatch(endpoint) for pattern in _SENSITIVE_ENDPOINT_PATTERNS)
        or (request.method.upper() == "POST" and _ACTION_LOG_ENDPOINT_RE.fullmatch(request.url.path) is not None)
    )


def _matches_endpoint(request: Request, patterns: tuple[re.Pattern[str], ...]) -> bool:
    # register_agent_route_aliases serves every /workflows route under /agents with the same handler, so the
    # patterns are matched against the /workflows spelling of the path.
    path = "/".join("workflows" if segment == "agents" else segment for segment in request.url.path.split("/"))
    endpoint = f"{request.method.upper()} {path.rstrip('/')}"
    return any(pattern.fullmatch(endpoint) for pattern in patterns)


def _is_run_payload_endpoint(request: Request) -> bool:
    return _matches_endpoint(request, _RUN_PAYLOAD_ENDPOINT_PATTERNS)


def _detail_quotes_text(request: Request, status_code: int | None) -> bool:
    """Whether the ``detail`` of an answer can quote the page, a typed value or the definition that was refused."""
    if request.url.path.rstrip("/").endswith("/sdk/run_action"):
        return True
    return status_code in (None, 400, 422) and _matches_endpoint(request, _DEFINITION_ENDPOINT_PATTERNS)


def _blank_run_payload_fields(key: object, value: typing.Any, parent: object = None) -> typing.Any:
    if value is None or isinstance(value, bool):
        return value
    if key == "other_fields":
        return value if isinstance(value, int) else REDACTED
    kept = key in _RUN_PAYLOAD_KEPT_KEYS or (parent == "detail" and key in _ERROR_DETAIL_KEPT_KEYS)
    walked = kept or key is _RUN_PAYLOAD_ROOT or key in _RUN_PAYLOAD_CONTAINER_KEYS
    is_url = is_url_log_key(key)
    is_id = isinstance(key, str) and key.endswith(("_id", "_ids"))
    if isinstance(value, dict):
        if not walked:
            return REDACTED
        return {item_key: _blank_run_payload_fields(item_key, item, key) for item_key, item in value.items()}
    if isinstance(value, list):
        if not (walked or is_url or is_id):
            return REDACTED
        return [_blank_run_payload_fields(key, item, parent) for item in value]
    if isinstance(value, str):
        if is_url:
            return strip_url_query(value) if _RUN_PAYLOAD_URL_RE.fullmatch(value) else REDACTED
        if is_id:
            return value if _RUN_PAYLOAD_ID_RE.fullmatch(value) else REDACTED
    return value if kept and isinstance(value, (str, int, float)) else REDACTED


def _route_owns_request_body(request: Request) -> bool:
    endpoint = f"{request.method.upper()} {request.url.path.rstrip('/')}"
    if (
        SIGNED_TRIGGER_RECEIVER_ENDPOINT.fullmatch(endpoint)
        or _AD_ATTRIBUTION_WITHDRAWAL_ENDPOINT.fullmatch(endpoint)
        or endpoint == _STRIPE_WEBHOOK_ENDPOINT
        or any(pattern.fullmatch(endpoint) for pattern in _ROUTE_OWNED_REQUEST_BODY_ENDPOINT_PATTERNS)
    ):
        return True
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    return endpoint in _MULTIPART_REQUEST_BODY_ENDPOINTS and media_type == "multipart/form-data"


@lru_cache(maxsize=1)
def _declared_names(app: Starlette | None) -> frozenset[str]:
    """The field and parameter names that the routes of ``app`` declare, and the parts of a request they stand in."""
    names = {"body", "query", "path", "header", "cookie"}
    annotations: list[type[typing.Any] | None] = []
    for route in app.routes if app else ():
        if isinstance(route, APIRoute):
            names.update(param.alias for param in get_flat_params(route.dependant))
            if route.body_field is not None:
                annotations.append(route.body_field.field_info.annotation)
            # A route that reads its body by hand describes it here instead.
            for content in (route.openapi_extra or {}).get("requestBody", {}).get("content", {}).values():
                names.update(content.get("schema", {}).get("properties", ()))
    models: set[type[typing.Any]] = set()
    while annotations:
        annotation = annotations.pop()
        if not (isinstance(annotation, type) and issubclass(annotation, BaseModel)):
            annotations.extend(typing.get_args(annotation))
        elif annotation not in models:
            models.add(annotation)
            for name, field_info in annotation.model_fields.items():
                alias = field_info.validation_alias
                spellings = alias.choices if isinstance(alias, AliasChoices) else (alias,)
                names.update({name, *(spelling for spelling in spellings if isinstance(spelling, str))})
                annotations.append(field_info.annotation)
    # Both keep their value in a log line: `detail` is for our own answers, `other_fields` for the count.
    return frozenset(names - {"detail", "other_fields"})


def _count_other_fields(item: dict[str, typing.Any], declared: frozenset[str]) -> dict[str, typing.Any]:
    fields = {name: value for name, value in item.items() if name in declared}
    return fields if len(fields) == len(item) else {**fields, "other_fields": len(item) - len(fields)}


def _describe_body(body: bytes, declared: frozenset[str]) -> str:
    """The size of a request text and its field names; a name that no route of ours declares is only counted."""
    summary: dict[str, int | list[str]] = {"size": len(body)}
    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        return json.dumps(summary)
    if isinstance(parsed, dict):
        fields = [name for name in parsed if name in declared]
        summary.update(fields=fields, other_fields=len(parsed) - len(fields))
    return json.dumps(summary)


def _sanitize_body(request: Request, body: bytes, content_type: str | None) -> str:
    if _is_sensitive_endpoint(request):
        return REDACTED
    if not body:
        return ""
    if content_type and not (content_type.startswith("text/") or content_type.startswith("application/json")):
        return _BINARY_PLACEHOLDER
    declared = _declared_names(request.scope.get("app"))
    if _is_run_payload_endpoint(request):
        count_other_fields = partial(_count_other_fields, declared=declared)
        text = _redact_loggable_body(body.decode("utf-8", errors="replace"), count_other_fields)
    else:
        text = _describe_body(body, declared)
    if len(text) > _MAX_BODY_LENGTH:
        return text[:_MAX_BODY_LENGTH] + "...[truncated]"
    return text


def _strip_url_queries(value: typing.Any, key: object = None) -> typing.Any:
    if isinstance(value, str):
        if is_url_log_key(key):
            value = strip_url_query(value)
        if "=" not in value and "://" not in value and ":\\" not in value:
            return value
        # The "<" of a masked token would end the URL and keep what follows it.
        return strip_url_queries_in_printed_object(value.replace("=<redacted>", "=redacted"))
    if isinstance(value, dict):
        return {_strip_url_queries(name): _strip_url_queries(item, name) for name, item in value.items()}
    if isinstance(value, list):
        return [_strip_url_queries(item, key) for item in value]
    return value


def _blank_detail(item: dict[str, typing.Any]) -> dict[str, typing.Any]:
    return {**item, "detail": REDACTED} if "detail" in item else item


def _blank_other_names_in_loc(item: dict[str, typing.Any], declared: frozenset[str]) -> dict[str, typing.Any]:
    """A validation error's ``loc`` quotes the field names of the refused request."""
    if "loc" not in item:
        return item
    if not isinstance(item["loc"], list):
        return {**item, "loc": REDACTED}
    return {**item, "loc": [part if isinstance(part, int) or part in declared else REDACTED for part in item["loc"]]}


def _redact_loggable_body(text: str, object_hook: Callable[[dict[str, typing.Any]], dict[str, typing.Any]]) -> str:
    try:
        parsed = json.loads(text, object_hook=object_hook)
        # Always re-serialize: json.loads keeps only the last of duplicate keys, so the raw text can hold more.
        blanked = _blank_run_payload_fields(_RUN_PAYLOAD_ROOT, parsed)
        return json.dumps(_strip_url_queries(redact_sensitive_fields(blanked)))
    except (ValueError, TypeError, RecursionError):
        # ValueError also covers integers past the interpreter's digit limit, not only malformed JSON.
        return REDACTED


def _is_loggable_content_type(content_type: str | None) -> bool:
    if not content_type:
        return True  # assume text when header is missing
    return any(content_type.startswith(prefix) for prefix in _LOGGABLE_CONTENT_TYPES)


def _sanitize_response_body(
    request: Request, body_str: str | None, content_type: str | None, status_code: int | None = None
) -> str:
    if _is_sensitive_endpoint(request):
        return REDACTED
    if body_str is None:
        return _BINARY_PLACEHOLDER
    if not body_str:
        return ""
    if not _is_loggable_content_type(content_type):
        return _BINARY_PLACEHOLDER
    if _detail_quotes_text(request, status_code):
        text = _redact_loggable_body(body_str, _blank_detail)
    else:
        declared = _declared_names(request.scope.get("app"))
        text = _redact_loggable_body(body_str, partial(_blank_other_names_in_loc, declared=declared))
    if len(text) > _MAX_BODY_LENGTH:
        return text[:_MAX_BODY_LENGTH] + "...[truncated]"
    return text


async def _get_response_body_str(response: Response) -> str | None:
    """Read and reconstitute the response body for logging.

    Returns ``None`` when the body is binary or exceeds
    ``_MAX_RESPONSE_READ_BYTES`` to avoid buffering large payloads
    solely for logging purposes.
    """
    if int(response.headers.get("content-length", "0")) > _MAX_RESPONSE_READ_BYTES:
        return None

    response_body = b""
    async for chunk in response.body_iterator:
        response_body += chunk
    response.body_iterator = iterate_in_threadpool(iter([response_body]))

    if len(response_body) > _MAX_RESPONSE_READ_BYTES:
        return None

    try:
        return response_body.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _log_unhandled_request(
    status_code: int,
    *,
    method: str,
    path: str,
    client_ip: str | None,
    body: str,
    headers: dict[str, str],
    start_time: float,
) -> None:
    """Emit the raw-request row after the server error handler selects a response."""
    exc = sys.exc_info()[1]
    try:
        body_fields = {"body": body} if _should_log_request_bodies() else {}
        # No traceback: the server error handler already logs it, and with one this row can pass the
        # container log driver's 16 KiB line limit and be split into fragments that lose every field.
        LOG.error(
            "api.raw_request",
            method=method,
            path=path,
            status_code=status_code,
            client_ip=client_ip,
            headers=headers,
            duration_seconds=time.monotonic() - start_time,
            **body_fields,
            **(exception_log_fields(exc) if exc is not None else {}),
            **_identity_log_fields(),
        )
    except Exception:
        pass


def _log_request(
    status_code: int,
    response_body: str,
    *,
    method: str,
    path: str,
    client_ip: str | None,
    body: str,
    headers: dict[str, str],
    start_time: float,
) -> None:
    identity = _request_identity.get()
    if status_code == 503 and identity is not None and identity.load_shed:
        log_method = LOG.warning
    elif status_code >= 500:
        log_method = LOG.error
    elif status_code >= 400 and status_code not in _ROUTINE_CLIENT_ERROR_STATUSES:
        log_method = LOG.warning
    else:
        log_method = LOG.info

    try:
        body_fields = (
            {
                "body": body,
                "response_body": response_body,
                # backwards-compat: keep error_body for existing Datadog queries
                "error_body": response_body if status_code >= 400 else None,
            }
            if _should_log_request_bodies()
            else {}
        )
        error_code = _schedule_validation_error_code(status_code, response_body)
        if identity is not None:
            identity.error_code = error_code
        log_method(
            "api.raw_request",
            method=method,
            path=path,
            status_code=status_code,
            client_ip=client_ip,
            headers=headers,
            duration_seconds=time.monotonic() - start_time,
            error_code=error_code,
            **body_fields,
            **_identity_log_fields(),
        )
    except Exception:
        pass


def log_raw_request_exception(status_code: int) -> None:
    """Log an unhandled request once its outer error handler has chosen the status."""
    logger = _raw_request_exception_logger.get()
    _raw_request_exception_logger.set(None)
    if logger is not None:
        logger(status_code)


async def log_raw_request_middleware(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
    integration_platform = integration_platform_from_user_agent(request.headers.get("user-agent"))
    identity = _RequestIdentity(integration_platform=integration_platform)
    _request_identity.set(identity)
    start_time = identity.start_time
    body_buffered = True
    try:
        if _is_fixture_endpoint(request):
            bounded = bytearray()
            async with asyncio.timeout(2):
                async for chunk in request.stream():
                    if len(bounded) + len(chunk) > 4096:
                        return Response(status_code=413)
                    bounded.extend(chunk)
            body_bytes = bytes(bounded)
        elif _route_owns_request_body(request):
            # Route-level body limits must see the unconsumed request stream.
            body_bytes = b""
            body_buffered = False
        else:
            body_bytes = await read_request_body_limited(request, settings.MAX_API_REQUEST_BODY_SIZE)
    except RequestBodyTooLarge:
        return Response(status_code=413)
    except TimeoutError:
        return Response(status_code=408)
    except ClientDisconnect:
        # The client closed the connection before the body finished streaming, so no
        # response will reach it. Short-circuit with a benign 499 instead of letting
        # the disconnect escape this BaseHTTPMiddleware (which wraps it in an
        # ExceptionGroup) and surface as an unhandled error in tracking.
        LOG.info("api.client_disconnect", method=request.method, path=request.url.path)
        return Response(status_code=499)
    # ensure downstream handlers can access body again
    if body_buffered:
        try:
            request._body = body_bytes  # type: ignore[attr-defined]
        except Exception:
            pass

    if not settings.LOG_RAW_API_REQUESTS:
        return await call_next(request)

    url_path = request.url.path
    http_method = request.method
    request_headers = dict(request.headers)
    sanitized_headers = _sanitize_headers(request_headers)
    client_ip = _client_ip_from_headers(request_headers)
    body_text = _sanitize_body(request, body_bytes, request.headers.get("content-type"))
    request_logger = partial(
        _log_unhandled_request,
        method=http_method,
        path=url_path,
        client_ip=client_ip,
        body=body_text,
        headers=sanitized_headers,
        start_time=start_time,
    )
    _raw_request_exception_logger.set(request_logger)

    response = await call_next(request)
    resp_content_type = response.headers.get("content-type", "")
    is_streaming_response = (
        any(content_type in resp_content_type for content_type in _STREAMING_CONTENT_TYPES)
        or f"{http_method} {url_path.rstrip('/')}" in _STREAMING_RESPONSE_ENDPOINTS
        or (
            http_method == "GET"
            and response.status_code == 200
            and _BROWSER_DOWNLOAD_ENDPOINT_RE.fullmatch(url_path) is not None
        )
    )

    # Skip successful reads and self-logged routes before buffering the response body; 4xx/5xx and
    # mutating paths keep logging, and sensitive endpoints always keep
    # their redacted audit line.
    log_success = not (
        response.status_code < 400
        and (
            (
                http_method in _READ_METHODS
                and not settings.LOG_RAW_API_REQUESTS_SUCCESSFUL_READS
                and not _is_sensitive_endpoint(request)
            )
            or f"{http_method} {url_path.rstrip('/')}" in _SELF_LOGGED_ENDPOINTS
        )
    )
    if is_streaming_response:
        _raw_request_stream_success_logger.set(
            partial(
                _log_request,
                method=http_method,
                path=url_path,
                client_ip=client_ip,
                body=body_text,
                headers=sanitized_headers,
                start_time=start_time,
            )
            if log_success
            else None
        )
        return response

    if not log_success:
        _raw_request_exception_logger.set(None)
        return response

    raw_response_body = await _get_response_body_str(response)
    _log_request(
        response.status_code,
        _sanitize_response_body(request, raw_response_body, resp_content_type, response.status_code),
        method=http_method,
        path=url_path,
        client_ip=client_ip,
        body=body_text,
        headers=sanitized_headers,
        start_time=start_time,
    )
    _raw_request_exception_logger.set(None)
    return response


class RequestLoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        return await log_raw_request_middleware(request, call_next)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await super().__call__(scope, receive, send)
            return

        if audit_path := private_request_path(scope):
            with private_logging_scope(audit_path):
                identity = _request_identity.set(_RequestIdentity())
                try:
                    await self._private_request(scope, receive, send, audit_path=audit_path)
                finally:
                    _request_identity.reset(identity)
            return

        # BaseHTTPMiddleware raises a started stream's error only after dispatch returns.
        # Keep the client-visible status here so that error is still countable.
        response_status: int | None = None
        completed = False

        async def send_with_response_status(message: Message) -> None:
            nonlocal response_status
            if message["type"] == "http.response.start":
                response_status = message["status"]
                if (
                    response_status == 200
                    and scope["method"] == "GET"
                    and getattr(scope.get("route"), "name", None) == "get_run"
                ):
                    span = trace.get_current_span()
                    if span.is_recording():
                        for name, value in message.get("headers", ()):
                            if name == b"content-length" and len(value) <= 18 and value.isdigit():
                                span.set_attribute("skyvern.sdk_run.response_bytes", int(value))
                                break
            await send(message)

        try:
            await super().__call__(scope, receive, send_with_response_status)
        except Exception:
            if response_status is not None:
                log_raw_request_exception(response_status)
            else:
                response_status = 500
            raise
        else:
            completed = True
            stream_success_logger = _raw_request_stream_success_logger.get()
            if response_status is not None and stream_success_logger is not None:
                stream_success_logger(response_status, "<streaming>")
            _raw_request_exception_logger.set(None)
        finally:
            _raw_request_stream_success_logger.set(None)
            _capture_sdk_api_call(scope, response_status, completed=completed)

    async def _private_request(self, scope: Scope, receive: Receive, send: Send, *, audit_path: str) -> None:
        start = time.monotonic()
        status: int | None = None
        complete = False
        outcome = "complete"

        async def opaque_send(message: Message) -> None:
            nonlocal status, complete
            await send(message)
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body" and not message.get("more_body", False):
                complete = True

        try:
            try:
                # Passing receive/send directly keeps payload bytes out of the logger's buffers.
                await self.app(scope, receive, opaque_send)
            except ClientDisconnect:
                outcome = "disconnected"
                if status is None:
                    try:
                        await Response(status_code=499)(scope, receive, opaque_send)
                    except Exception:
                        pass
            except Exception:
                outcome = "stream_failed" if status is not None else "failed"
                if status is None:
                    try:
                        await Response(
                            b'{"detail":"private_request_failed"}', status_code=500, media_type="application/json"
                        )(scope, receive, opaque_send)
                    except Exception:
                        pass
                elif not complete:
                    try:
                        await send({"type": "http.response.body", "body": b"", "more_body": False})
                    except Exception:
                        pass
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            if settings.LOG_RAW_API_REQUESTS:
                code = status
                log = (
                    LOG.error
                    if outcome != "complete" or (code is not None and code >= 500)
                    else LOG.warning
                    if code is not None and code >= 400
                    else LOG.info
                )
                try:
                    with private_request_audit():
                        log(
                            "api.raw_request",
                            method=scope["method"] if scope["method"] in _HTTP_METHODS else "OTHER",
                            path=audit_path,
                            status_code=code,
                            duration_seconds=time.monotonic() - start,
                            outcome=outcome,
                        )
                except Exception:
                    pass

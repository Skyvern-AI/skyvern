"""Bounded-retry wrapper around ``app.AGENT_FUNCTION.deliver_webhook``."""

from __future__ import annotations

import asyncio
import errno
import json
import random
import socket
import ssl
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Literal
from urllib.parse import urlparse

import httpx
import structlog

from skyvern.exceptions import BlockedHost, InvalidUrl, UnresolvableHost
from skyvern.forge import app
from skyvern.forge.sdk.core.security import generate_skyvern_webhook_signature
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunStatus
from skyvern.schemas.run_enums import WebhookDeliveryStatus
from skyvern.services.webhook_headers import (
    UnreadableWebhookHeaders,
    WebhookHeadersError,
    WebhookHeadersLoadError,
    get_organization_webhook_headers,
    headers_for_url,
    merge_webhook_headers,
)
from skyvern.utils.url_validators import BLOCKED_HOST_ALLOWLIST_HINT, validate_fetch_url_with_resolved_ips

LOG = structlog.get_logger()

NON_5XX_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset(
    {
        403,  # included for intermittent WAF/proxy denials; permanent auth failures stay observable via status_code in the retry log
        408,
        425,
        429,
    }
)

_RETRY_LATER_STATUS_CODES: frozenset[int] = frozenset({408, 425, 429})
_LOCAL_RESOURCE_ERRNOS: frozenset[int] = frozenset({errno.EMFILE, errno.ENFILE, errno.ENOBUFS, errno.ENOMEM})

WEBHOOK_DELIVERY_MAX_ATTEMPTS = 3
WEBHOOK_DELIVERY_RETRY_BASE_DELAY_SECONDS = 1.0
WEBHOOK_DELIVERY_MAX_RETRY_AFTER_SECONDS = 30.0
# The share of the workflow webhook grace (retry_policy.WEBHOOK_FALLBACK_GRACE_SECONDS) that one delivery's retries may
# use; bound_webhook_request lets the request in flight run one request window past it, which the grace leaves room for.
WEBHOOK_DELIVERY_BUDGET_SECONDS = 150.0
HIDDEN_RECEIVER_BODY = (
    "The response is hidden because the request carried your organization's webhook headers. "
    "Check your receiver's logs."
)
OMITTED_WEBHOOK_OUTPUT_REASON = "webhook_receiver_rejected_payload_size"
# After a 413 the block outputs take at most this share of the bytes they took in the refused request. The share is
# of the outputs, not of the whole body, so fields that cannot be left out never force small outputs out.
REDUCED_WEBHOOK_OUTPUTS_DIVISOR = 4

# Given the request body a receiver refused as too large, returns a smaller signed body and its signature headers,
# or None when nothing more can be left out.
ReduceWebhookPayload = Callable[[str], Awaitable[tuple[str, dict[str, str]] | None]]


# The paths that send a run's final webhook without an attempt claim; a skipped send logs which one it was.
FinalWebhookFinalizer = Literal[
    "api_cancel",
    "worker_cleanup",
    "webhook_activity",
    "timeout_sweep",
    "orphan_reaper",
    "terminal_side_effects",
    "failed_before_execution",
    "sequential_credential_rejection",
    "replay",
]


@dataclass(frozen=True)
class PreparedWorkflowWebhook:
    """Process-local signed workflow webhook request.

    Do not return this object from Temporal activities or workflows; signed_payload
    can be large and must not be persisted in Temporal history.
    """

    workflow_id: str
    workflow_run_id: str
    organization_id: str
    webhook_callback_url: str
    signed_payload: str
    headers: dict[str, str]
    execution_status: WorkflowRunStatus | None = None
    execution_finished_at: datetime | None = None
    # Whether the payload still has the top-level `outputs` key, the older copy of `output`.
    legacy_keys_present: bool | None = None
    reduce_payload: ReduceWebhookPayload | None = field(default=None, repr=False, compare=False)


@dataclass
class WebhookDeliveryAttempts:
    count: int = 0
    # Connects to a relay in front of the target (the cloud NAT egress proxy) retried without spending an attempt.
    proxy_hop_retries: int = 0
    # time.monotonic() by which every retry, including relay hop retries, must fit, and after which a request in flight
    # gets one more request window; set by deliver_webhook_with_retries.
    deadline: float | None = None

    def has_budget_for(self, seconds: float) -> bool:
        return self.deadline is None or time.monotonic() + seconds <= self.deadline


@asynccontextmanager
async def bound_webhook_request(
    attempts: WebhookDeliveryAttempts | None, request_window_seconds: float
) -> AsyncIterator[None]:
    # httpx timeouts are per operation, so a response dripped just under them never times out on its own.
    if attempts is None or attempts.deadline is None:
        yield
        return
    cap = max(attempts.deadline + request_window_seconds - time.monotonic(), 0.0)
    try:
        async with asyncio.timeout(cap):
            yield
    except TimeoutError as exc:
        raise httpx.ReadTimeout(f"Webhook request did not finish before its delivery deadline ({cap:.0f}s)") from exc


def is_retryable_status(status_code: int) -> bool:
    return status_code in NON_5XX_RETRYABLE_STATUS_CODES or 500 <= status_code < 600


def classify_exhausted_webhook_delivery(url: str | None) -> WebhookDeliveryStatus:
    """Classify an exhausted final webhook from its URL alone, before any delivery evidence exists.

    A structurally invalid target is a customer configuration failure; anything else stays
    ``unattributed`` until ``refine_exhausted_webhook_delivery`` sees the final attempt.
    """
    if not url:
        return WebhookDeliveryStatus.exhausted_customer_config
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return WebhookDeliveryStatus.exhausted_customer_config
    return WebhookDeliveryStatus.exhausted_unattributed


def refine_exhausted_webhook_delivery(
    projection: WebhookDeliveryStatus | None,
    *,
    status_code: int | None = None,
    error: BaseException | None = None,
) -> WebhookDeliveryStatus | None:
    """Attribute an unattributed exhaustion from the final attempt's response status or exception chain.

    Evidence that does not say whose fault the failure is (5xx, 408/425/429, timeouts) stays unattributed.
    """
    if projection != WebhookDeliveryStatus.exhausted_unattributed:
        return projection
    if error is not None:
        return _attribute_delivery_error(error)
    if status_code is not None and 300 <= status_code < 500 and status_code not in _RETRY_LATER_STATUS_CODES:
        return WebhookDeliveryStatus.exhausted_customer_config
    return projection


def _attribute_delivery_error(error: BaseException) -> WebhookDeliveryStatus:
    # deliver_webhook returns the target's own status as a response, so an HTTPStatusError or
    # ProxyError can only come from a hop in front of the target, such as the NAT egress proxy.
    if isinstance(error, (WebhookHeadersError, httpx.ProxyError, httpx.HTTPStatusError)):
        return WebhookDeliveryStatus.exhausted_platform
    if isinstance(error, BlockedHost) and not isinstance(error, UnresolvableHost):
        return WebhookDeliveryStatus.exhausted_customer_config
    chain = list(_exception_chain(error))
    if any(_is_local_resource_exhaustion(link) for link in chain):
        return WebhookDeliveryStatus.exhausted_platform
    if any(_is_customer_endpoint_failure(link) for link in chain):
        return WebhookDeliveryStatus.exhausted_customer_config
    return WebhookDeliveryStatus.exhausted_unattributed


def _exception_chain(error: BaseException) -> Iterator[BaseException]:
    # httpx raises from httpcore, which carries the socket/ssl error only as implicit __context__;
    # anyio groups per-address connect failures in an ExceptionGroup.
    seen: set[int] = set()
    pending = [error]
    while pending:
        current = pending.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        pending.extend(link for link in (current.__cause__, current.__context__) if link is not None)


def _is_local_resource_exhaustion(error: BaseException) -> bool:
    # gaierror and SSLError reuse the errno slot for their own code spaces.
    return (
        isinstance(error, OSError)
        and not isinstance(error, (socket.gaierror, ssl.SSLError))
        and error.errno in _LOCAL_RESOURCE_ERRNOS
    )


def _is_customer_endpoint_failure(error: BaseException) -> bool:
    if isinstance(error, socket.gaierror):
        return error.errno == socket.EAI_NONAME
    return isinstance(error, (ConnectionRefusedError, ssl.SSLCertVerificationError))


def describe_delivery_error(exc: Exception) -> str:
    if isinstance(exc, WebhookHeadersError):
        return str(exc)
    # httpx timeout exceptions stringify to "", which made both persisted
    # failure reasons and retry logs unactionable.
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def format_no_response_failure_reason(exc: Exception) -> str:
    reason = f"Webhook delivery failed before receiving a response: {describe_delivery_error(exc)}"
    if isinstance(exc, BlockedHost) and not isinstance(exc, UnresolvableHost):
        return f"{reason} {BLOCKED_HOST_ALLOWLIST_HINT}"
    return reason


def format_http_failure_reason(status_code: int, body: str) -> str:
    return f"Webhook failed with status code {status_code}, error message: {body}"


def format_http_log_reason(status_code: int) -> str:
    return f"Webhook failed with status code {status_code}"


def stored_http_failure_reason(organization_id: str | None, status_code: int, body: str) -> str:
    # A receiver can repeat in its answer what the webhook sent it.
    if app.AGENT_FUNCTION.may_record_runs(organization_id):
        return format_http_failure_reason(status_code, body)
    return format_http_log_reason(status_code)


def stored_no_response_failure_reason(organization_id: str | None, exc: Exception) -> str:
    # A protocol error quotes the part of the receiver's answer that is not valid HTTP.
    if isinstance(exc, httpx.ProtocolError) and not app.AGENT_FUNCTION.may_record_runs(organization_id):
        exc = type(exc)("")
    return format_no_response_failure_reason(exc)


def http_status_class(status_code: int | None) -> str:
    if status_code is None:
        return "no_response"
    if 200 <= status_code < 600:
        return f"{status_code // 100}xx"
    return "other"


def log_workflow_webhook_delivery_finalized(
    *,
    workflow_run_id: str,
    delivery_outcome: WebhookDeliveryStatus,
    status_code: int | None,
    attempts: int,
    finished_at: datetime | None,
    replay: bool = False,
    proxy_hop_retries: int = 0,
) -> None:
    delivery_seconds = None
    if finished_at is not None:
        finished = finished_at if finished_at.tzinfo else finished_at.replace(tzinfo=timezone.utc)
        delivery_seconds = (datetime.now(timezone.utc) - finished).total_seconds()
    LOG.info(
        "Workflow webhook delivery finalized",
        workflow_run_id=workflow_run_id,
        delivery_outcome=delivery_outcome.value,
        http_status_class=http_status_class(status_code),
        attempts=attempts,
        proxy_hop_retries=proxy_hop_retries,
        delivery_seconds=delivery_seconds,
        replay=replay,
    )


def status_code_from_exception(exc: Exception) -> int | None:
    # A proxy-hop failure surfaces as httpx.HTTPStatusError with a populated response
    # (e.g. the NAT egress proxy raising for a 5xx); expose that status on the log only.
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code
    return None


def _parse_retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        return max(float(stripped), 0.0)
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(stripped)
    except (TypeError, ValueError):
        return None
    if target is None:
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=timezone.utc)
    return max((target - datetime.now(timezone.utc)).total_seconds(), 0.0)


def _compute_backoff_delay(attempt: int, base_delay_seconds: float, response: httpx.Response | None) -> float:
    hinted = _parse_retry_after(response.headers.get("Retry-After")) if response is not None else None
    if hinted is not None:
        return min(hinted, WEBHOOK_DELIVERY_MAX_RETRY_AFTER_SECONDS)
    return base_delay_seconds * (2**attempt) + random.uniform(0, base_delay_seconds)


def _hide_receiver_body(response: httpx.Response, custom_headers: dict[str, str]) -> httpx.Response:
    if not custom_headers:
        return response
    # A receiver can repeat a secret header value in its response, in any encoding.
    return httpx.Response(
        response.status_code,
        headers={name: value for name, value in response.headers.items() if name == "retry-after"},
        text=HIDDEN_RECEIVER_BODY,
    )


def _json_bytes(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))


def omit_largest_webhook_outputs(payload: dict[str, Any], *, run_id: str) -> int:
    """Replace the largest block outputs with a marker until the outputs are small enough; returns how many."""
    containers = [payload[name] for name in ("output", "outputs") if isinstance(payload.get(name), dict)]
    sizes: dict[str, int] = {}
    outputs_bytes = 0
    for container in containers:
        for key, value in container.items():
            if isinstance(value, dict) and value.get("reason") == OMITTED_WEBHOOK_OUTPUT_REASON:
                continue
            size = _json_bytes(value)
            outputs_bytes += size
            sizes[key] = max(sizes.get(key, 0), size)
    excess = outputs_bytes - outputs_bytes // REDUCED_WEBHOOK_OUTPUTS_DIVISOR
    omitted = 0
    for key, size in sorted(sizes.items(), key=lambda item: item[1], reverse=True):
        if excess <= 0:
            break
        marker = {
            "omitted": True,
            "reason": OMITTED_WEBHOOK_OUTPUT_REASON,
            "output_key": key,
            "original_size_bytes": size,
            "retrieve": f"GET /v1/runs/{run_id}",
        }
        marker_size = _json_bytes(marker)
        if size <= marker_size:
            break
        for container in containers:
            if key in container:
                excess -= _json_bytes(container[key]) - marker_size
                container[key] = dict(marker)
        omitted += 1
    return omitted


def _reduce_and_sign_workflow_webhook(
    refused_payload: str, run_id: str, api_key: str
) -> tuple[str, dict[str, str]] | None:
    payload = json.loads(refused_payload)
    if not omit_largest_webhook_outputs(payload, run_id=run_id):
        return None
    signed = generate_skyvern_webhook_signature(payload=payload, api_key=api_key)
    return signed.signed_payload, signed.headers


def workflow_webhook_payload_reducer(run_id: str, api_key: str) -> ReduceWebhookPayload:
    async def reduce_payload(refused_payload: str) -> tuple[str, dict[str, str]] | None:
        return await asyncio.to_thread(_reduce_and_sign_workflow_webhook, refused_payload, run_id, api_key)

    return reduce_payload


async def deliver_webhook_with_retries(
    url: str,
    payload: str,
    headers: dict[str, str],
    timeout_seconds: float,
    organization_id: str | None,
    run_id: str | None,
    max_attempts: int = WEBHOOK_DELIVERY_MAX_ATTEMPTS,
    base_delay_seconds: float = WEBHOOK_DELIVERY_RETRY_BASE_DELAY_SECONDS,
    attempts: WebhookDeliveryAttempts | None = None,
    reduce_payload: ReduceWebhookPayload | None = None,
) -> httpx.Response:
    parsed_url = urlparse(url)
    if parsed_url.scheme not in ("http", "https") or not parsed_url.netloc:
        # Reject scheme-less/host-less targets before the outbound call so the
        # failure is classified as invalid input rather than a raw
        # httpx.UnsupportedProtocol from the transport.
        raise InvalidUrl(url)

    if attempts is None:
        attempts = WebhookDeliveryAttempts()
    attempts.deadline = time.monotonic() + WEBHOOK_DELIVERY_BUDGET_SECONDS
    last_response: httpx.Response | None = None
    last_exc: Exception | None = None

    config = None
    for attempt in range(max_attempts):
        attempts.count = attempt + 1
        custom_headers: dict[str, str] = {}
        try:
            if config is None:
                try:
                    async with asyncio.timeout(attempts.deadline - time.monotonic()):
                        config = await get_organization_webhook_headers(organization_id)
                except UnreadableWebhookHeaders:
                    raise
                except Exception:  # noqa: BLE001 - never expose stored content from a failed read.
                    raise WebhookHeadersLoadError() from None
            validated_url, resolved_ips = await asyncio.to_thread(validate_fetch_url_with_resolved_ips, url)
            custom_headers = headers_for_url(config, validated_url)
            response = await app.AGENT_FUNCTION.deliver_webhook(
                url=validated_url,
                payload=payload,
                headers=merge_webhook_headers(headers, custom_headers),
                timeout_seconds=timeout_seconds,
                organization_id=organization_id,
                run_id=run_id,
                resolved_ips=resolved_ips,
                attempts=attempts,
            )
            response = _hide_receiver_body(response, custom_headers)
            last_response = response
            last_exc = None
            if 200 <= response.status_code < 300:
                return response
            if (
                response.status_code == 413
                and reduce_payload is not None
                and attempt < max_attempts - 1
                and attempts.has_budget_for(timeout_seconds)
            ):
                refused_bytes = len(payload.encode("utf-8"))
                reduced = await reduce_payload(payload)
                if reduced is None:
                    LOG.info(
                        "Not resending webhook after a 413; no block output is left to leave out",
                        url=url,
                        run_id=run_id,
                        organization_id=organization_id,
                        refused_payload_bytes=refused_bytes,
                    )
                else:
                    payload, headers = reduced
                    LOG.info(
                        "Resending webhook with its largest outputs left out after the receiver answered 413",
                        url=url,
                        run_id=run_id,
                        organization_id=organization_id,
                        attempt=attempt + 1,
                        refused_payload_bytes=refused_bytes,
                        reduced_payload_bytes=len(payload.encode("utf-8")),
                    )
                    continue
            if not is_retryable_status(response.status_code):
                return response
        except httpx.HTTPStatusError as exc:
            # NAT egress proxy client calls resp.raise_for_status(), so a proxy-side
            # 5xx surfaces here rather than as a returned Response.
            exc.response = _hide_receiver_body(exc.response, custom_headers)
            last_response = exc.response
            last_exc = exc
            if not is_retryable_status(exc.response.status_code):
                raise
        except (
            WebhookHeadersLoadError,
            httpx.TimeoutException,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
            httpx.ProxyError,
            UnresolvableHost,
        ) as exc:
            last_response = None
            last_exc = exc

        if attempt < max_attempts - 1:
            delay = _compute_backoff_delay(attempt, base_delay_seconds, last_response)
            status_code = last_response.status_code if last_response is not None else None
            if last_response is not None:
                error_reason = format_http_log_reason(last_response.status_code)
            elif last_exc is not None:
                error_reason = format_no_response_failure_reason(last_exc)
            else:
                error_reason = None
            if not attempts.has_budget_for(delay + timeout_seconds):
                LOG.info(
                    "Not retrying webhook delivery; its time budget cannot fit another attempt",
                    url=url,
                    run_id=run_id,
                    organization_id=organization_id,
                    attempt=attempt + 1,
                    max_attempts=max_attempts,
                    status_code=status_code,
                    error=describe_delivery_error(last_exc) if last_exc is not None else None,
                    error_reason=error_reason,
                    budget_seconds=WEBHOOK_DELIVERY_BUDGET_SECONDS,
                    proxy_hop_retries=attempts.proxy_hop_retries,
                )
                break
            log_fn = LOG.warning if status_code == 403 else LOG.info
            log_fn(
                "Retrying webhook delivery after transient failure",
                url=url,
                run_id=run_id,
                organization_id=organization_id,
                attempt=attempt + 1,
                max_attempts=max_attempts,
                status_code=status_code,
                error=describe_delivery_error(last_exc) if last_exc is not None else None,
                error_reason=error_reason,
                sleep_seconds=delay,
                retry_after_present=last_response is not None and "Retry-After" in last_response.headers,
            )
            await asyncio.sleep(delay)

    if last_exc is not None:
        raise last_exc
    if last_response is None:
        raise RuntimeError("deliver_webhook_with_retries exited without a response or exception")
    return last_response

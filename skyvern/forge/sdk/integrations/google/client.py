import asyncio
import json
import threading
import weakref
from functools import partial
from typing import Any, TypeVar

import httpx

from skyvern.config import settings
from skyvern.forge.sdk.integrations.http import (
    RECONNECT_REQUIRED_CODE,
    RETRYABLE_STATUSES,
    ProviderAPIError,
    request_capped,
    send_with_retry,
)

RATE_LIMIT_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded"})

_RATE_LIMIT_REASONS_CASEFOLDED = frozenset(reason.lower() for reason in RATE_LIMIT_REASONS)
_MISSING_SCOPE_REASONS = frozenset({"insufficientPermissions", "insufficientScopes"})


class GoogleAPIError(ProviderAPIError):
    pass


_GoogleAPIErrorT = TypeVar("_GoogleAPIErrorT", bound=GoogleAPIError)

# httpx pools connections on the event loop that opened them, so each loop keeps its own client.
_CLIENTS_BY_LOOP: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, httpx.AsyncClient] = weakref.WeakKeyDictionary()
_CLIENTS_BY_LOOP_LOCK = threading.Lock()


def _shared_client() -> httpx.AsyncClient:
    loop = asyncio.get_running_loop()
    with _CLIENTS_BY_LOOP_LOCK:
        client = _CLIENTS_BY_LOOP.get(loop)
        if client is None or client.is_closed:
            for closed_loop in [known for known in _CLIENTS_BY_LOOP if known.is_closed()]:
                del _CLIENTS_BY_LOOP[closed_loop]
            client = httpx.AsyncClient(timeout=settings.GOOGLE_SHEETS_API_TIMEOUT_SECONDS)
            _CLIENTS_BY_LOOP[loop] = client
        return client


def reset_shared_clients() -> None:
    """Forget every loop's client so the next request builds one from the current ``httpx.AsyncClient``."""
    with _CLIENTS_BY_LOOP_LOCK:
        _CLIENTS_BY_LOOP.clear()


def is_rate_limit_reason(reason: str) -> bool:
    return reason.lower() in _RATE_LIMIT_REASONS_CASEFOLDED


def is_rate_limit_refusal(status_code: int, body_text: str | None) -> bool:
    if status_code != 403 or not body_text:
        return False
    try:
        payload = json.loads(body_text)
    except ValueError:
        return False
    error = payload.get("error") if isinstance(payload, dict) else None
    errors = error.get("errors") if isinstance(error, dict) else None
    if not isinstance(errors, list):
        return False
    return any(isinstance(item, dict) and is_rate_limit_reason(str(item.get("reason", ""))) for item in errors)


def is_retryable(outcome: httpx.Response | httpx.TransportError) -> bool:
    if isinstance(outcome, httpx.TransportError):
        return True
    status = outcome.status_code
    return status in RETRYABLE_STATUSES or (status == 403 and is_rate_limit_refusal(status, outcome.text))


async def request(
    method: str,
    url: str,
    *,
    access_token: str,
    params: dict[str, Any] | None = None,
    json: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    max_attempts: int = 3,
    max_wait_seconds: float | None = None,
    max_bytes: int | None = None,
    error_class: type[GoogleAPIError] = GoogleAPIError,
) -> httpx.Response:
    """Send with retries and return the response unraised; a transport failure raises ``error_class``. A body larger than
    ``max_bytes`` is not read to its end and raises ``ResponseTooLargeError``."""
    client = _shared_client()
    send = client.request if max_bytes is None else partial(request_capped, client, max_bytes=max_bytes)
    request_headers = {**(headers or {}), "Authorization": f"Bearer {access_token}"}
    try:
        # No timeout= here: httpx reads timeout=None as no timeout, not as the client's default.
        return await send_with_retry(
            lambda: send(method, url, params=params, json=json, headers=request_headers),
            max_attempts=max_attempts,
            is_retryable=is_retryable,
            base_seconds=1.0,
            factor=2.0,
            max_seconds=max_wait_seconds,
        )
    except httpx.TransportError as exc:
        raise error_class(status=503, code="upstream_unavailable", message=f"Google transport failure: {exc}") from exc


def error_from_response(
    response: httpx.Response,
    error_class: type[_GoogleAPIErrorT],
    *,
    default_message: str,
    body_text_when_message_missing: bool,
) -> _GoogleAPIErrorT:
    """A missing-scope 403 becomes reconnect_required; a body that is not JSON always falls back to its text."""
    status = response.status_code
    try:
        payload: Any = response.json() or {}
    except ValueError:
        return error_class(status=status, code=None, message=response.text[:500] or default_message)
    fallback = (response.text[:500] or default_message) if body_text_when_message_missing else default_message
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict):
        return error_class(status=status, code=None, message=fallback)
    message = error.get("message") or fallback
    details = error.get("errors")
    code = details[0].get("reason") if isinstance(details, list) and details and isinstance(details[0], dict) else None
    if status == 403 and code in _MISSING_SCOPE_REASONS:
        code = RECONNECT_REQUIRED_CODE
    return error_class(status=status, code=code, message=message)

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

try:
    from opentelemetry.instrumentation import utils as instrumentation
except ModuleNotFoundError as exc:
    # The standalone server can install the API without the instrumentation package.
    if exc.name != "opentelemetry.instrumentation":
        raise
    instrumentation = None

RECONNECT_REQUIRED_CODE = "reconnect_required"
RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
# These fail before any byte of the request leaves, so a write is known not to have been sent.
NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)


@contextmanager
def untraced() -> Iterator[None]:
    """HTTP spans keep the URL's path, which can hold secrets."""
    if instrumentation is None:
        yield
        return
    with instrumentation.suppress_instrumentation(), instrumentation.suppress_http_instrumentation():
        yield


class ProviderAPIError(RuntimeError):
    # A sentence for the user on what the step had already finished; a runner adds it to the failure reason.
    finished_before = ""

    def __init__(self, *, status: int, code: str | None, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class ResponseTooLargeError(Exception):
    pass


async def request_capped(
    client: httpx.AsyncClient, method: str, url: str, *, max_bytes: int, **kwargs: Any
) -> httpx.Response:
    """Like ``client.request``, but stops reading and raises ResponseTooLargeError once the body passes ``max_bytes``."""
    async with client.stream(method, url, **kwargs) as response:
        content_length = response.headers.get("Content-Length", "")
        if content_length.isdigit() and int(content_length) > max_bytes:
            raise ResponseTooLargeError
        body = bytearray()
        # aiter_bytes yields decoded bytes, so a compressed response is held to its expanded size.
        async for chunk in response.aiter_bytes():
            body.extend(chunk)
            if len(body) > max_bytes:
                raise ResponseTooLargeError
    # The body is already decoded; keeping the encoding headers would make httpx decode it a second time.
    kept_headers = [
        (name, value)
        for name, value in response.headers.multi_items()
        if name.lower() not in {"content-encoding", "content-length", "transfer-encoding"}
    ]
    return httpx.Response(
        response.status_code,
        headers=kept_headers,
        content=bytes(body),
        request=response.request,
    )


def retry_after_seconds(retry_after: str | None) -> float | None:
    """Seconds to wait from a numeric or HTTP-date ``Retry-After`` value, or None when it gives no wait."""
    if not retry_after:
        return None
    value = retry_after.strip()
    try:
        return max(0.0, float(value))
    except ValueError:
        pass
    try:
        target = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if target.tzinfo is None:
        target = target.replace(tzinfo=UTC)
    return max(0.0, (target - datetime.now(UTC)).total_seconds())


def compute_backoff(
    attempt: int,
    retry_after: str | None,
    *,
    base_seconds: float,
    factor: float,
    max_seconds: float | None = None,
) -> float:
    delay = retry_after_seconds(retry_after)
    if delay is None:
        delay = base_seconds * (factor ** (attempt - 1))
    return delay if max_seconds is None else min(delay, max_seconds)


async def send_with_retry(
    send: Callable[[], Awaitable[httpx.Response]],
    *,
    max_attempts: int,
    is_retryable: Callable[[httpx.Response | httpx.TransportError], bool],
    base_seconds: float,
    factor: float,
    max_seconds: float | None = None,
) -> httpx.Response:
    """Return the last response or raise the last transport error; any other exception propagates unretried. A response
    that asks for a longer pause than ``max_seconds`` is returned at once."""
    for attempt in range(1, max_attempts):
        try:
            response = await send()
        except httpx.TransportError as exc:
            if not is_retryable(exc):
                raise
            retry_after = None
        else:
            if not is_retryable(response):
                return response
            retry_after = response.headers.get("Retry-After")
            if max_seconds is not None and (retry_after_seconds(retry_after) or 0) > max_seconds:
                return response
        await asyncio.sleep(
            compute_backoff(attempt, retry_after, base_seconds=base_seconds, factor=factor, max_seconds=max_seconds)
        )
    return await send()

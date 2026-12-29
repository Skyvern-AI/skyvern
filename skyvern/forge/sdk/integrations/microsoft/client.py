from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import Any, TypeVar

import aiofiles
import httpx

from skyvern.exceptions import DownloadFileMaxSizeExceeded
from skyvern.forge.sdk.integrations.http import (
    RECONNECT_REQUIRED_CODE,
    RETRYABLE_STATUSES,
    ProviderAPIError,
    send_with_retry,
)

try:
    from opentelemetry.instrumentation import utils as instrumentation
except ModuleNotFoundError as exc:
    # The standalone server can install the API without the instrumentation package.
    if exc.name != "opentelemetry.instrumentation":
        raise
    instrumentation = None

GRAPH_API_BASE = "https://graph.microsoft.com/v1.0"


class GraphAPIError(ProviderAPIError):
    pass


_GraphAPIErrorT = TypeVar("_GraphAPIErrorT", bound=GraphAPIError)


def is_retryable(outcome: httpx.Response | httpx.TransportError) -> bool:
    return isinstance(outcome, httpx.TransportError) or outcome.status_code in RETRYABLE_STATUSES


@contextmanager
def _untraced() -> Iterator[None]:
    """HTTP spans keep the URL's path, which here holds file names, sharing links and upload session secrets."""
    if instrumentation is None:
        yield
        return
    with instrumentation.suppress_instrumentation(), instrumentation.suppress_http_instrumentation():
        yield


async def _send(
    send: Callable[[httpx.AsyncClient], Awaitable[httpx.Response]], *, max_attempts: int, timeout: float
) -> httpx.Response:
    try:
        with _untraced():
            async with httpx.AsyncClient(timeout=timeout) as client:
                return await send_with_retry(
                    lambda: send(client),
                    max_attempts=max_attempts,
                    is_retryable=is_retryable,
                    base_seconds=0.5,
                    factor=3.0,
                )
    except httpx.TransportError as exc:
        # httpx can quote the URL in its message, so only the error's type is kept.
        raise GraphAPIError(
            status=503,
            code="upstream_unavailable",
            message=f"Microsoft Graph transport failure ({type(exc).__name__})",
        ) from None


async def request(
    method: str,
    url: str,
    *,
    access_token: str | None,
    params: dict[str, Any] | None = None,
    json: dict[str, Any] | None = None,
    content: bytes | None = None,
    headers: dict[str, str] | None = None,
    max_attempts: int = 3,
    timeout: float = 30.0,
) -> httpx.Response:
    """Send with retries and return the response unraised; a transport failure raises ``GraphAPIError``. Without an
    ``access_token`` no ``Authorization`` header is sent, as an upload session's own URL requires."""
    request_headers = dict(headers or {})
    if access_token is not None:
        request_headers["Authorization"] = f"Bearer {access_token}"
    return await _send(
        lambda client: client.request(method, url, params=params, json=json, content=content, headers=request_headers),
        max_attempts=max_attempts,
        timeout=timeout,
    )


async def save_to_file(address: str, path: str, *, max_size_mb: int, timeout: float = 60.0) -> None:
    """Stream a short-lived address that needs no token to ``path``. The address opens the file for anyone who has it,
    so no token is sent to it and no error quotes it."""

    async def fetch(client: httpx.AsyncClient) -> httpx.Response:
        async with client.stream("GET", address, follow_redirects=True) as response:
            if response.is_success:
                written = 0
                async with aiofiles.open(path, "wb") as file:
                    async for chunk in response.aiter_bytes():
                        written += len(chunk)
                        if written > max_size_mb * 1024 * 1024:
                            raise DownloadFileMaxSizeExceeded(max_size_mb)
                        await file.write(chunk)
            return response

    response = await _send(fetch, max_attempts=3, timeout=timeout)
    if not response.is_success:
        raise GraphAPIError(
            status=response.status_code, code="download_failed", message="Microsoft did not return the file"
        )


def error_from_response(
    response: httpx.Response,
    error_class: type[_GraphAPIErrorT] = GraphAPIError,  # type: ignore[assignment]
    reconnect_codes: frozenset[str] = frozenset(),
) -> _GraphAPIErrorT:
    """A 401 becomes reconnect_required, and so does a 403 whose code, in any letter case, is in ``reconnect_codes``."""
    status = response.status_code
    message = response.text[:500] or "Microsoft Graph API error"
    try:
        payload: Any = response.json()
    except ValueError:
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    code = None
    if isinstance(error, dict):
        code = error.get("code")
        message = error.get("message") or message
    if status == 401 or (status == 403 and isinstance(code, str) and code.casefold() in reconnect_codes):
        code = RECONNECT_REQUIRED_CODE
    return error_class(status=status, code=code, message=message)

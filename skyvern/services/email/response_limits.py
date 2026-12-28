import asyncio
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, TypeVar

import httpx

from skyvern.services.email.types import EmailMessage

# Bodies in a mailbox are sender-controlled, so a provider response and the bodies one read keeps are both bounded.
EMAIL_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
EMAIL_MAX_RETAINED_BODY_BYTES = 16 * 1024 * 1024

_ItemT = TypeVar("_ItemT")
_ResultT = TypeVar("_ResultT")


class ResponseTooLargeError(Exception):
    pass


async def get_capped(
    client: httpx.AsyncClient,
    url: str,
    *,
    params: dict[str, Any] | None,
    headers: dict[str, str],
    max_bytes: int | None,
) -> httpx.Response:
    if max_bytes is None:
        return await client.get(url, params=params, headers=headers)
    async with client.stream("GET", url, params=params, headers=headers) as response:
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


def body_bytes(message: EmailMessage) -> int:
    return (
        len(message.body_text.encode())
        + len((message.body_html or "").encode())
        + sum(len((attachment.embedded_data or "").encode()) for attachment in message.attachments)
    )


async def run_side_by_side(
    run: Callable[[_ItemT], Awaitable[_ResultT]], items: Iterable[_ItemT], *, at_once: int
) -> list[_ResultT]:
    """Results keep the order of the items. The first failure stops the rest."""
    slots = asyncio.Semaphore(at_once)

    async def run_one(item: _ItemT) -> _ResultT:
        async with slots:
            return await run(item)

    tasks = [asyncio.create_task(run_one(item)) for item in items]
    try:
        return await asyncio.gather(*tasks)
    finally:
        # gather leaves the other tasks running after a failure, on a client that is about to close.
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

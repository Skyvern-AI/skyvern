from typing import Any

import httpx

from skyvern.services.email.types import EmailMessage

# Bodies in a mailbox are sender-controlled, so a provider response and the bodies one read keeps are both bounded.
EMAIL_MAX_RESPONSE_BYTES = 16 * 1024 * 1024
EMAIL_MAX_RETAINED_BODY_BYTES = 16 * 1024 * 1024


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

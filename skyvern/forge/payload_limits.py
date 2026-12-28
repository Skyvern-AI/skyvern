from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from starlette.requests import Request

MAX_FILE_UPLOAD_WS_JSON_OVERHEAD_BYTES = 1 * 1024 * 1024
MIN_SHARED_WS_CONTENT_BYTES = 32 * 1024 * 1024


class RequestBodyTooLarge(Exception):
    pass


async def read_request_body_limited(request: Request, limit_bytes: int) -> bytes:
    declared = request.headers.get("content-length", "")
    normalized_declared = declared.lstrip("0") or "0"
    limit_text = str(limit_bytes)
    if declared.isdigit() and (
        len(normalized_declared) > len(limit_text)
        or (len(normalized_declared) == len(limit_text) and normalized_declared > limit_text)
    ):
        raise RequestBodyTooLarge

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit_bytes:
            raise RequestBodyTooLarge
        body.extend(chunk)
    return bytes(body)


def max_file_upload_ws_message_size(max_file_size_bytes: int) -> int:
    # Base64 expands content to 4/3 its size; leave 1 MiB for the JSON envelope.
    # The shared WebSocket limit never drops below 32 MiB of content.
    content_bytes = max(max_file_size_bytes, MIN_SHARED_WS_CONTENT_BYTES)
    return ((content_bytes + 2) // 3) * 4 + MAX_FILE_UPLOAD_WS_JSON_OVERHEAD_BYTES

import asyncio
import base64
import binascii
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime, timezone
from math import ceil
from typing import Any, cast

import httpx
import structlog

from skyvern.forge.sdk.integrations.google.client import (
    RATE_LIMIT_REASONS,
    RETRYABLE_STATUSES,
    GoogleAPIError,
    error_from_response,
    is_rate_limit_refusal,
)
from skyvern.forge.sdk.integrations.http import ResponseTooLargeError, compute_backoff
from skyvern.services.email.response_limits import EMAIL_MAX_RESPONSE_BYTES, get_capped

GMAIL_API_BASE = "https://gmail.googleapis.com/gmail/v1"
GMAIL_RATE_LIMIT_REASONS = RATE_LIMIT_REASONS
_MAX_ATTEMPTS = 3
_MAX_BACKOFF_SECONDS = 5.0
LOG = structlog.get_logger()


class GmailAPIError(GoogleAPIError):
    pass


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


def _newer_than_query(created_after: datetime | None, now: datetime | None = None) -> str:
    if not created_after:
        return "newer_than:1d"
    seconds = max(1, ((now or datetime.now(timezone.utc)) - _as_utc(created_after)).total_seconds())
    days = max(1, ceil(seconds / 86_400))
    return f"newer_than:{days}d"


def _internal_date(message: Mapping[str, Any]) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(message["internalDate"]) / 1000, tz=timezone.utc)
    except (KeyError, TypeError, ValueError, OSError):
        return None


def matching_label_id(labels: Mapping[str, object], label: str) -> str | None:
    """The id of a label matched by id or name in any case."""
    return next(
        (
            str(item["id"])
            for item in cast(list[dict[str, object]], labels.get("labels") or [])
            if str(item.get("id", "")).casefold() == label.casefold()
            or str(item.get("name", "")).casefold() == label.casefold()
        ),
        None,
    )


def received_after_query(received_after: datetime, now: datetime | None = None) -> str:
    """newer_than: in whole days plus after: in epoch seconds; callers still drop by internalDate."""
    return f"{_newer_than_query(received_after, now)} after:{int(_as_utc(received_after).timestamp()) - 1}"


def raw_message_passes(raw: Mapping[str, Any], *, skip_label_id: str | None, received_after: datetime | None) -> bool:
    if skip_label_id is not None:
        label_ids = raw.get("labelIds")
        if isinstance(label_ids, list) and skip_label_id in label_ids:
            return False
    if received_after is not None:
        internal_date = _internal_date(raw)
        if internal_date is None or internal_date < _as_utc(received_after):
            return False
    return True


def _compute_backoff(attempt: int, retry_after: str | None) -> float:
    return compute_backoff(attempt, retry_after, base_seconds=0.5, factor=3, max_seconds=_MAX_BACKOFF_SECONDS)


async def _send(request: Callable[[], Awaitable[httpx.Response]]) -> httpx.Response:
    """Send a request again after a transport failure, a retryable status or a rate-limit refusal."""
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            response = await request()
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            if attempt == _MAX_ATTEMPTS:
                raise GmailAPIError(
                    status=503,
                    code="upstream_unavailable",
                    message=f"Gmail transport failure: {exc}",
                ) from exc
            await asyncio.sleep(_compute_backoff(attempt, None))
            continue
        retryable = not response.is_success and (
            response.status_code in RETRYABLE_STATUSES or is_rate_limit_refusal(response.status_code, response.text)
        )
        if not retryable or attempt == _MAX_ATTEMPTS:
            return response
        await asyncio.sleep(_compute_backoff(attempt, response.headers.get("Retry-After")))
    raise GmailAPIError(status=503, code="upstream_unavailable", message="Gmail transport failure")


async def get_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    access_token: str,
    params: dict[str, Any] | None = None,
    max_response_bytes: int | None = EMAIL_MAX_RESPONSE_BYTES,
) -> dict[str, Any]:
    try:
        response = await _send(
            lambda: get_capped(
                client,
                url,
                params=params,
                headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
                max_bytes=max_response_bytes,
            )
        )
    except ResponseTooLargeError:
        # The code callers already treat as one skippable message, never a reason to retry.
        raise GmailAPIError(
            status=413, code="message_too_large", message="Gmail response exceeded the read size limit"
        ) from None
    if response.is_success:
        # Gmail answers 204 without a body when a message search selects fields and nothing matches.
        if response.status_code == 204 and url == f"{GMAIL_API_BASE}/users/me/messages":
            return {}
        return response.json() or {}

    raise error_from_response(
        response, GmailAPIError, default_message="Gmail API error", body_text_when_message_missing=True
    )


async def create_label(client: httpx.AsyncClient, access_token: str, name: str, *, shown: bool = True) -> None:
    """Make a label. A label with this name that is already there counts as made."""
    response = await _send(
        lambda: client.post(
            f"{GMAIL_API_BASE}/users/me/labels",
            headers={"Authorization": f"Bearer {access_token}"},
            json={
                "name": name,
                "labelListVisibility": "labelShow" if shown else "labelHide",
                "messageListVisibility": "show" if shown else "hide",
            },
        )
    )
    # 409: the label is there, also when an earlier attempt or another request made it.
    if response.is_success or response.status_code == 409:
        return
    raise error_from_response(
        response, GmailAPIError, default_message="Gmail API error", body_text_when_message_missing=True
    )


async def insert_raw_message(
    client: httpx.AsyncClient, access_token: str, mime_bytes: bytes, label_ids: list[str]
) -> None:
    """Insert into this mailbox without sending. A lost response must not repeat the write."""
    try:
        response = await client.post(
            f"{GMAIL_API_BASE}/users/me/messages",
            headers={"Authorization": f"Bearer {access_token}"},
            json={"raw": base64.urlsafe_b64encode(mime_bytes).decode("ascii"), "labelIds": label_ids},
        )
    except httpx.TransportError:
        raise GmailAPIError(status=503, code="outcome_unknown", message="Gmail insert not confirmed") from None
    if not response.is_success:
        raise GmailAPIError(status=response.status_code, code="insert_failed", message="Gmail insert not confirmed")


async def batch_modify_message_labels(
    client: httpx.AsyncClient, access_token: str, message_ids: list[str], *, add: list[str], remove: list[str]
) -> None:
    try:
        response = await client.post(
            f"{GMAIL_API_BASE}/users/me/messages/batchModify",
            headers={"Authorization": f"Bearer {access_token}"},
            json={"ids": message_ids, "addLabelIds": add, "removeLabelIds": remove},
        )
    except httpx.TransportError:
        raise GmailAPIError(status=503, code="outcome_unknown", message="Gmail label change not confirmed") from None
    if not response.is_success:
        raise GmailAPIError(
            status=response.status_code, code="modify_failed", message="Gmail label change not confirmed"
        )


async def modify_message_labels(
    client: httpx.AsyncClient, access_token: str, message_id: str, *, add: list[str], remove: list[str]
) -> None:
    response = await _send(
        lambda: client.post(
            f"{GMAIL_API_BASE}/users/me/messages/{message_id}/modify",
            headers={"Authorization": f"Bearer {access_token}"},
            json={"addLabelIds": add, "removeLabelIds": remove},
        )
    )
    if not response.is_success:
        raise error_from_response(
            response, GmailAPIError, default_message="Gmail label change failed", body_text_when_message_missing=False
        )


def decode(data: str | None) -> str:
    if not data:
        return ""
    exception_type: str | None = None
    try:
        decoded = base64.urlsafe_b64decode(f"{data}{'=' * (-len(data) % 4)}").decode("utf-8", errors="replace")
    except (binascii.Error, UnicodeDecodeError, ValueError) as exc:
        decoded = ""
        exception_type = type(exc).__name__
    if not decoded:
        log_fields: dict[str, int | str] = {"encoded_length": len(data)}
        if exception_type:
            log_fields["exception_type"] = exception_type
        LOG.warning("Gmail body data decoded to empty content", **log_fields)
    return decoded


def body_text(decoded: str, mime_type: str) -> str:
    if mime_type != "text/html":
        return decoded

    from skyvern.forge.sdk.api.email import _plain_text

    return _plain_text(decoded).strip()


def payload_text(payload: dict[str, Any]) -> list[str]:
    texts: list[str] = []
    raw_body = payload.get("body")
    body = raw_body if isinstance(raw_body, dict) else {}
    decoded = decode(body.get("data"))
    mime_type = str(payload.get("mimeType") or "").lower()
    if decoded and mime_type in {"text/plain", "text/html"}:
        texts.append(body_text(decoded, mime_type))
    for part in payload.get("parts") or []:
        if isinstance(part, dict):
            texts.extend(payload_text(part))
    return texts

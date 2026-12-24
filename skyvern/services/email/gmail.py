import asyncio
import base64
import binascii
import json
import re
import uuid
from collections.abc import Awaitable, Callable, Collection
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import getaddresses, parseaddr, parsedate_to_datetime
from enum import StrEnum
from typing import Any
from urllib.parse import quote

import httpx

from skyvern.schemas.emails import GmailSendErrorCode, GmailSendOutcome, is_gmail_system_label
from skyvern.services.email.gmail_client import (
    GMAIL_API_BASE,
    GmailAPIError,
    decode,
    get_json,
    matching_label_id,
    payload_text,
    raw_message_passes,
    received_after_query,
)
from skyvern.services.email.response_limits import (
    EMAIL_MAX_RETAINED_BODY_BYTES,
    body_bytes,
    run_side_by_side,
)
from skyvern.services.email.types import EmailAttachment, EmailMessage

GMAIL_SEND_URL = "https://gmail.googleapis.com/upload/gmail/v1/users/me/messages/send"
GMAIL_SEND_TIMEOUT_SECONDS = 120.0
# Gmail's documented ceiling for an uploaded message.
GMAIL_MAX_MESSAGE_BYTES = 35 * 1024 * 1024
# Gmail limits the requests that a mailbox takes at a time, but names no number.
_READS_AT_ONCE = 4
# About 1,200 recipients with their names. Some longer lists take very long to read.
_MAX_RECIPIENTS_CHARS = 64 * 1024
_QUOTED = r'"(?:[^"\\]|\\.)*"'
# A comma in a quoted name, a comment or angle brackets does not end a recipient.
_WHOLE_RECIPIENTS = re.compile(
    rf'(?:(?:[^",(<]|{_QUOTED}|\((?:[^()]|\([^()]*\))*\)|<(?:[^"<>]|{_QUOTED})*>)*,)*', re.DOTALL
)
# Each side needs a letter or a digit. U+FFFD, or "?" in the domain, stands for text that could not be read.
_COMPLETE_ADDRESS = re.compile(r"[^\s@\ufffd]*[^\W_][^\s@\ufffd]*@[^\s@?\ufffd]*[^\W_][^\s@?\ufffd]*")
_MAX_ADDRESS_CHARS = 320
# google.rpc.Code names: the only provider text kept from a rejected send.
_GOOGLE_RPC_CODES = frozenset(
    {
        "CANCELLED",
        "UNKNOWN",
        "INVALID_ARGUMENT",
        "DEADLINE_EXCEEDED",
        "NOT_FOUND",
        "ALREADY_EXISTS",
        "PERMISSION_DENIED",
        "RESOURCE_EXHAUSTED",
        "FAILED_PRECONDITION",
        "ABORTED",
        "OUT_OF_RANGE",
        "UNIMPLEMENTED",
        "INTERNAL",
        "UNAVAILABLE",
        "DATA_LOSS",
        "UNAUTHENTICATED",
    }
)
# The only statuses read as "not sent". A send recorded as failed may be attempted again, so any other
# status, including 408 and 409, stays unknown.
_REJECTED_STATUS_ERROR_CODES = {
    400: GmailSendErrorCode.PROVIDER_REJECTED,
    401: GmailSendErrorCode.RECONNECT,
    403: GmailSendErrorCode.PROVIDER_REJECTED,
    404: GmailSendErrorCode.PROVIDER_REJECTED,
    413: GmailSendErrorCode.ATTACHMENT_TOO_LARGE,
    429: GmailSendErrorCode.RATE_LIMITED,
}


@dataclass(frozen=True)
class GmailLabel:
    id: str
    name: str
    is_system: bool


# A folder field holds a system label's ID or another label's full name, as _resolve_label_id reads it.
_PICKABLE_SYSTEM_LABELS = {
    "INBOX": "Inbox",
    "STARRED": "Starred",
    "IMPORTANT": "Important",
    "SENT": "Sent",
    "SPAM": "Spam",
    "TRASH": "Trash",
}


async def list_labels(client: httpx.AsyncClient, access_token: str) -> list[GmailLabel]:
    payload = await get_json(client, f"{GMAIL_API_BASE}/users/me/labels", access_token=access_token)
    return [
        GmailLabel(id=item["id"], name=item["name"], is_system=item.get("type") == "system")
        for item in payload.get("labels") or []
        if isinstance(item, dict) and isinstance(item.get("id"), str) and isinstance(item.get("name"), str)
    ]


async def list_label_choices(access_token: str, client: httpx.AsyncClient | None = None) -> list[tuple[str, str]]:
    """The value a folder field stores and the name a person reads, for each label a step can use."""
    if client is None:
        async with httpx.AsyncClient(timeout=20.0) as owned_client:
            labels = await list_labels(owned_client, access_token)
    else:
        labels = await list_labels(client, access_token)
    ids = {label.id for label in labels}
    # A person's label with a system label's name would resolve to the system label, so it is left out.
    names = (label.name for label in labels if not label.is_system and not is_gmail_system_label(label.name))
    return [
        *((label_id, name) for label_id, name in _PICKABLE_SYSTEM_LABELS.items() if label_id in ids),
        *((name, name) for name in sorted(names, key=str.casefold)),
    ]


async def _resolve_label_id(client: httpx.AsyncClient, access_token: str, label: str) -> str:
    normalized = label.strip() or "INBOX"
    if is_gmail_system_label(normalized):
        return normalized.upper()
    for item in await list_labels(client, access_token):
        if item.name.casefold() == normalized.casefold():
            return item.id
    raise GmailAPIError(status=404, code="folder_not_found", message=f"Gmail folder not found: {label}")


def _quote_gmail_value(value: str) -> str | None:
    sanitized = value.replace("\\", "").replace('"', "").strip()
    if not sanitized:
        return None
    return f'"{sanitized}"'


def _build_folder_query(
    sender: str | None,
    subject: str | None,
    newer_than_days: int | None,
    *,
    unread_only: bool = False,
    received_after: datetime | None = None,
) -> str:
    query_parts: list[str] = ["is:unread"] if unread_only else []
    if sender:
        quoted_sender = _quote_gmail_value(sender)
        if quoted_sender:
            query_parts.append(f"from:{quoted_sender}")
    if subject:
        quoted_subject = _quote_gmail_value(subject)
        if quoted_subject:
            query_parts.append(f"subject:{quoted_subject}")
    if newer_than_days is not None:
        query_parts.append(f"newer_than:{max(1, newer_than_days)}d")
    if received_after is not None:
        query_parts.append(received_after_query(received_after))
    return " ".join(query_parts)


async def skip_label_id(client: httpx.AsyncClient, access_token: str, skip_label: str) -> str:
    labels = await get_json(client, f"{GMAIL_API_BASE}/users/me/labels", access_token=access_token)
    label_id = matching_label_id(labels, skip_label.strip())
    if label_id is None:
        raise GmailAPIError(status=404, code="label_not_found", message=f"Gmail label not found: {skip_label}")
    return label_id


def _payload_text_by_mime(payload: dict[str, Any], mime_types: set[str]) -> list[str]:
    texts: list[str] = []
    raw_body = payload.get("body")
    body = raw_body if isinstance(raw_body, dict) else {}
    decoded = decode(body.get("data"))
    mime_type = str(payload.get("mimeType") or "").lower()
    if decoded and mime_type in mime_types:
        texts.append(decoded)
    for part in payload.get("parts") or []:
        if isinstance(part, dict):
            texts.extend(_payload_text_by_mime(part, mime_types))
    return texts


def _attachments(payload: dict[str, Any]) -> list[EmailAttachment]:
    attachments: list[EmailAttachment] = []
    filename = payload.get("filename")
    raw_body = payload.get("body")
    body = raw_body if isinstance(raw_body, dict) else {}
    attachment_id = body.get("attachmentId")
    embedded_data = body.get("data") if not isinstance(attachment_id, str) else None
    headers = {
        header["name"].casefold(): header["value"]
        for header in payload.get("headers") or []
        if isinstance(header, dict) and isinstance(header.get("name"), str) and isinstance(header.get("value"), str)
    }
    disposition = headers.get("content-disposition", "").split(";", 1)[0].strip().casefold()
    named = isinstance(filename, str) and bool(filename)
    if (named or disposition == "attachment") and (isinstance(attachment_id, str) or isinstance(embedded_data, str)):
        size = body.get("size")
        mime_type = payload.get("mimeType")
        # Content-ID alone marks a related part, but an explicit disposition wins: senders that
        # stamp a Content-ID on a real attachment would otherwise have it skipped as inline.
        is_inline = disposition == "inline" or (not disposition and bool(headers.get("content-id", "").strip()))
        attachments.append(
            EmailAttachment(
                name=filename if isinstance(filename, str) and filename else "attachment",
                mime_type=mime_type if isinstance(mime_type, str) else None,
                size=size if isinstance(size, int) else None,
                attachment_id=attachment_id if isinstance(attachment_id, str) else None,
                is_inline=is_inline,
                embedded_data=embedded_data if isinstance(embedded_data, str) else None,
            )
        )
    for part in payload.get("parts") or []:
        if isinstance(part, dict):
            attachments.extend(_attachments(part))
    return attachments


def _headers(payload: dict[str, Any]) -> dict[str, str]:
    return {
        h["name"].lower(): h["value"]
        for h in payload.get("headers") or []
        if isinstance(h, dict) and isinstance(h.get("name"), str) and isinstance(h.get("value"), str)
    }


def first_header(payload: dict[str, Any], name: str) -> str:
    """Google adds its own headers above the ones that the sender wrote, so only the first one can be trusted."""
    return next(
        (h.get("value") or "" for h in payload.get("headers") or [] if (h.get("name") or "").lower() == name), ""
    )


def _sender(header: str) -> tuple[str, str]:
    """The name and the address. Both are empty if Python cannot read them."""
    with suppress(Exception):
        return parseaddr(header)
    return "", ""


def _recipients(header: str) -> list[str]:
    if len(header) > _MAX_RECIPIENTS_CHARS:
        whole = _WHOLE_RECIPIENTS.match(header, 0, _MAX_RECIPIENTS_CHARS)
        header = whole[0][:-1] if whole else ""
    with suppress(Exception):
        return [address for _, address in getaddresses([header]) if address]
    return []


def _is_own_domain(payload: dict[str, Any], from_email: str) -> bool:
    domain = from_email.rpartition("@")[2]
    mailbox_domain = first_header(payload, "delivered-to").strip().lower().rpartition("@")[2]
    return bool(domain) and domain == mailbox_domain and domain not in {"gmail.com", "googlemail.com"}


def authentication_results(payload: dict[str, Any]) -> list[list[str]]:
    """Return each sender authentication verdict and its fields from the trusted mail server."""
    results = first_header(payload, "authentication-results")
    checks: list[list[str]] = [[]]
    depth = 0
    tokens = r'\\.|(?:[\w-]+\.[\w-]+\s*=\s*)?(?:"(?:\\.|[^"\\])*"|[^\s();"\\]+)|[();"]'
    for token in re.findall(tokens, results):
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
            if depth < 0:
                return []
        elif depth or token.startswith("\\"):
            continue
        elif token == ";":
            checks.append([])
        elif token == '"':
            return []
        elif not token.startswith('"'):
            name, separator, value = token.partition("=")
            name, value = name.rstrip().lower(), value.lstrip()
            if value.startswith('"'):
                value = re.sub(r"\\(.)", r"\1", value[1:-1])
            # The signature prefix is case-sensitive.
            checks[-1].append(name + separator + (value if name == "header.b" else value.lower()))
    if depth:
        return []
    server = " ".join(checks[0])
    if server.strip().lower() != "mx.google.com":
        return []
    return [fields for fields in checks[1:] if fields]


def _is_from_colleague(payload: dict[str, Any], headers: dict[str, str], from_email: str) -> bool:
    """A direct email from the mailbox's own domain that passed Google's check of that domain.

    A group passes on mail from outside under its own address, so mail from a list does not count.
    """
    if not _is_own_domain(payload, from_email) or "list-id" in headers:
        return False
    domain = from_email.rpartition("@")[2]
    return any(
        fields[:1] == ["dmarc=pass"] and f"header.from={domain}" in fields for fields in authentication_results(payload)
    )


def _group_sender(payload: dict[str, Any], headers: dict[str, str], from_email: str) -> str | None:
    """Who sent an email to a Google Group that put its own address in From.

    Any sender can write these headers, so they count only when From is a group of the mailbox's own domain.
    """
    if (
        not _is_own_domain(payload, from_email)
        or "x-google-group-id" not in headers
        or f"<{from_email.replace('@', '.')}>" not in (headers.get("list-id") or "").lower()
    ):
        return None
    return _sender(headers.get("x-original-from") or "")[1] or None


def _date_header_to_iso(value: str | None) -> str | None:
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC).isoformat()
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def _message_from_gmail(
    message: dict[str, Any], include_body: bool, *, include_attachments: bool = False
) -> EmailMessage | None:
    message_id = message.get("id")
    if not isinstance(message_id, str):
        return None
    raw_payload = message.get("payload")
    payload = raw_payload if isinstance(raw_payload, dict) else {}
    headers = _headers(payload)
    from_name, from_email = _sender(headers.get("from") or "")
    body_text = ""
    body_html = None
    if include_body:
        text_parts = _payload_text_by_mime(payload, {"text/plain"})
        html_parts = _payload_text_by_mime(payload, {"text/html"})
        body_text = "\n".join(text_parts) if text_parts else "\n".join(payload_text(payload))
        body_html = "\n".join(html_parts) if html_parts else None
    attachments = _attachments(payload) if include_body or include_attachments else []
    raw_label_ids = message.get("labelIds")
    label_ids = raw_label_ids if isinstance(raw_label_ids, list) else []
    thread_id = message.get("threadId") if isinstance(message.get("threadId"), str) else None
    link_id = thread_id or message_id
    return EmailMessage(
        id=message_id,
        thread_id=thread_id,
        subject=headers.get("subject") or "",
        from_email=from_email,
        group_sender_email=_group_sender(payload, headers, from_email.lower()),
        is_from_colleague=_is_from_colleague(payload, headers, from_email.lower()),
        from_name=from_name or None,
        to=_recipients(headers.get("to") or ""),
        cc=_recipients(headers.get("cc") or ""),
        date=_date_header_to_iso(headers.get("date")),
        snippet=message.get("snippet") if isinstance(message.get("snippet"), str) else "",
        body_text=body_text,
        body_html=body_html,
        has_attachments=bool(attachments) if include_body or include_attachments else None,
        attachments=attachments,
        is_read="UNREAD" not in label_ids,
        web_link=f"https://mail.google.com/mail/u/0/#all/{link_id}",
    )


def _clamp_max_results(max_results: int) -> int:
    return max(1, min(max_results, 100))


def complete_address(address: str) -> str | None:
    """The address, or None if it is not complete. A bare domain names nobody."""
    address = address.strip()
    return address if len(address) <= _MAX_ADDRESS_CHARS and _COMPLETE_ADDRESS.fullmatch(address) else None


def sender_address(message: EmailMessage) -> str | None:
    """Who sent an email, or None without a complete address."""
    return complete_address(message.group_sender_email or message.from_email)


def is_listed_sender(message: EmailMessage, senders: Collection[str]) -> bool:
    """Whether a list of lowercase addresses and domains names who sent an email. A domain covers its subdomains."""
    for address in filter(None, (message.group_sender_email, message.from_email)):
        address = address.strip().lower()
        domain = address.rpartition("@")[2]
        if any(sender in (address, domain) or domain.endswith(f".{sender}") for sender in senders):
            return True
    return False


class KnownSender(StrEnum):
    colleague = "colleague"
    no_address = "no_address"
    written_to = "written_to"
    written_in_thread = "written_in_thread"


async def known_sender(read: Callable[..., Awaitable[dict[str, Any]]], message: EmailMessage) -> KnownSender | None:
    """How the mailbox owner knows who sent an email, or None for a stranger.

    ``read`` gets a path below ``users/me`` and its ``params``.
    """
    if message.is_from_colleague:
        return KnownSender.colleague
    sender = _quote_gmail_value(message.group_sender_email or message.from_email)
    if sender is None:
        return KnownSender.no_address
    if sender_address(message):
        sent = await read("messages", params={"q": f"in:sent to:{sender}", "maxResults": 1})
        if sent.get("messages"):
            return KnownSender.written_to
    if not message.thread_id:
        return None
    thread = await read(
        f"threads/{quote(message.thread_id, safe='')}", params={"format": "minimal", "fields": "messages(labelIds)"}
    )
    if any("SENT" in (item.get("labelIds") or []) for item in thread.get("messages") or []):
        return KnownSender.written_in_thread
    return None


async def list_folder_messages(
    *,
    access_token: str,
    label: str = "INBOX",
    sender: str | None = None,
    subject: str | None = None,
    newer_than_days: int | None = None,
    unread_only: bool = False,
    skip_label: str | None = None,
    received_after: datetime | None = None,
    max_results: int = 25,
    include_body: bool = True,
    include_attachments: bool = False,
    exclude_ids: Collection[str] = (),
    exclude_label_ids: Collection[str] = (),
    client: httpx.AsyncClient | None = None,
) -> list[EmailMessage]:
    async def _list(client_: httpx.AsyncClient) -> list[EmailMessage]:
        label_id = await _resolve_label_id(client_, access_token, label)
        skipped_label_id = await skip_label_id(client_, access_token, skip_label) if skip_label else None
        max_results_clamped = _clamp_max_results(max_results)
        # ponytail: a client-side filter judges only the newest 100 listed; the help text asks for a time bound.
        check_metadata = skipped_label_id is not None or received_after is not None or bool(exclude_label_ids)
        filters_client_side = check_metadata or bool(exclude_ids)

        def passes(raw: dict[str, Any]) -> bool:
            return raw_message_passes(raw, skip_label_id=skipped_label_id, received_after=received_after) and not any(
                label_id in (raw.get("labelIds") or []) for label_id in exclude_label_ids
            )

        params: dict[str, Any] = {
            "labelIds": label_id,
            "maxResults": 100 if filters_client_side else max_results_clamped,
            "includeSpamTrash": "true" if label_id in {"SPAM", "TRASH"} else "false",
        }
        query = _build_folder_query(
            sender, subject, newer_than_days, unread_only=unread_only, received_after=received_after
        )
        if query:
            params["q"] = query
        payload = await get_json(
            client_,
            f"{GMAIL_API_BASE}/users/me/messages",
            access_token=access_token,
            params=params,
        )
        message_ids = [
            ref["id"]
            for ref in (payload.get("messages") or [])[:100]
            if isinstance(ref, dict) and isinstance(ref.get("id"), str) and ref["id"] not in exclude_ids
        ]
        retained_body_bytes = 0

        async def read(message_id: str) -> EmailMessage | None:
            nonlocal retained_body_bytes
            url = f"{GMAIL_API_BASE}/users/me/messages/{quote(message_id, safe='')}"
            try:
                message = await get_json(
                    client_,
                    url,
                    access_token=access_token,
                    params={"format": "full" if include_body or include_attachments else "metadata"},
                )
            except GmailAPIError as exc:
                if exc.code != "message_too_large":
                    raise
                if check_metadata and not passes(
                    await get_json(client_, url, access_token=access_token, params={"format": "metadata"})
                ):
                    return None
                # Same marker the connected-account read uses, so the block lists it as skipped.
                return EmailMessage(id=message_id, attachment_list_error="message_too_large")
            if not passes(message):
                return None
            # Reading a large email takes seconds, and other work waits for this event loop.
            normalized = await asyncio.to_thread(
                _message_from_gmail, message, include_body, include_attachments=include_attachments
            )
            if normalized:
                retained_body_bytes += body_bytes(normalized)
                if retained_body_bytes > EMAIL_MAX_RETAINED_BODY_BYTES:
                    raise GmailAPIError(
                        status=413,
                        code="inbox_too_large",
                        message="The matching emails are too large to read together; lower max_results or "
                        "narrow the sender, subject or date filters",
                    )
            return normalized

        messages: list[EmailMessage] = []
        while message_ids and (missing := max_results_clamped - len(messages)) > 0:
            # Only as many as are still missing: each read counts against the mailbox's limit per minute.
            batch, message_ids = message_ids[:missing], message_ids[missing:]
            messages += [message for message in await run_side_by_side(read, batch, at_once=_READS_AT_ONCE) if message]
        return messages

    try:
        if client is None:
            async with httpx.AsyncClient(timeout=20.0) as owned_client:
                return await _list(owned_client)
        return await _list(client)
    except GmailAPIError as exc:
        if include_attachments and exc.status == 401 and exc.code != "reconnect_required":
            raise GmailAPIError(
                status=exc.status,
                code="reconnect_required",
                message="Gmail attachment access requires reconnecting",
            ) from exc
        raise


async def download_attachment(
    *,
    access_token: str,
    message_id: str,
    attachment_id: str,
    max_size_bytes: int | None = None,
    client: httpx.AsyncClient | None = None,
) -> bytes:
    async def _download(client_: httpx.AsyncClient) -> bytes:
        try:
            payload = await get_json(
                client_,
                f"{GMAIL_API_BASE}/users/me/messages/{quote(message_id, safe='')}/attachments/{quote(attachment_id, safe='')}",
                access_token=access_token,
                # base64 of the largest allowed file, plus room for the JSON envelope around it.
                max_response_bytes=(
                    4 * ((max_size_bytes + 2) // 3) + 64 * 1024 if max_size_bytes is not None else None
                ),
            )
        except GmailAPIError as exc:
            if exc.code == "message_too_large":
                raise GmailAPIError(
                    status=413, code="file_size_limit", message="Gmail attachment exceeds the download limit"
                ) from None
            if exc.status == 401 and exc.code != "reconnect_required":
                raise GmailAPIError(
                    status=exc.status,
                    code="reconnect_required",
                    message="Gmail attachment access requires reconnecting",
                ) from exc
            raise
        except (ValueError, TypeError, AttributeError) as exc:
            raise GmailAPIError(
                status=502, code="invalid_attachment", message="Gmail returned invalid attachment data"
            ) from exc
        if not isinstance(payload, dict):
            raise GmailAPIError(status=502, code="invalid_attachment", message="Gmail returned invalid attachment data")
        data = payload.get("data")
        if not isinstance(data, str):
            raise GmailAPIError(status=502, code="invalid_attachment", message="Gmail returned invalid attachment data")
        return decode_attachment_data(data, max_size_bytes=max_size_bytes)

    if client is None:
        async with httpx.AsyncClient(timeout=20.0) as owned_client:
            return await _download(owned_client)
    return await _download(client)


def decode_attachment_data(data: str, *, max_size_bytes: int | None = None) -> bytes:
    if max_size_bytes is not None and len(data) > 4 * ((max_size_bytes + 2) // 3):
        raise GmailAPIError(status=413, code="file_size_limit", message="Gmail attachment exceeds the download limit")
    try:
        encoded = data.encode("ascii") + b"=" * (-len(data) % 4)
        content = base64.b64decode(encoded, altchars=b"-_", validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise GmailAPIError(
            status=502, code="invalid_attachment", message="Gmail returned invalid attachment data"
        ) from exc
    if max_size_bytes is not None and len(content) > max_size_bytes:
        raise GmailAPIError(status=413, code="file_size_limit", message="Gmail attachment exceeds the download limit")
    return content


@dataclass(frozen=True)
class GmailSendResult:
    outcome: GmailSendOutcome
    provider_message_id: str | None = None
    error_code: GmailSendErrorCode | None = None
    provider_status: int | None = None
    provider_reason: str | None = None


def _response_object(response: httpx.Response) -> dict[str, Any]:
    try:
        payload = response.json()
    except ValueError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _response_error(response: httpx.Response) -> dict[str, Any]:
    error = _response_object(response).get("error")
    return error if isinstance(error, dict) else {}


def _accepted_message_id(response: httpx.Response) -> str | None:
    message_id = _response_object(response).get("id")
    return message_id if isinstance(message_id, str) and message_id else None


async def send_raw_message(
    access_token: str, mime_bytes: bytes, client: httpx.AsyncClient | None = None, *, thread_id: str | None = None
) -> GmailSendResult:
    """Send one RFC 822 message with exactly one HTTP attempt."""

    async def _post(client_: httpx.AsyncClient) -> httpx.Response:
        content = mime_bytes
        content_type = "message/rfc822"
        if thread_id:
            boundary = f"skyvern_{uuid.uuid4().hex}"
            metadata = json.dumps({"threadId": thread_id}).encode("utf-8")
            content = (
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode()
                + metadata
                + f"\r\n--{boundary}\r\nContent-Type: message/rfc822\r\n\r\n".encode()
                + mime_bytes
                + f"\r\n--{boundary}--\r\n".encode()
            )
            content_type = f'multipart/related; boundary="{boundary}"'
        return await client_.post(
            GMAIL_SEND_URL,
            params={"uploadType": "multipart" if thread_id else "media"},
            content=content,
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": content_type},
            timeout=GMAIL_SEND_TIMEOUT_SECONDS,
        )

    # Never retried: after a timeout, a dropped connection or a 5xx, Gmail may already have accepted the message.
    try:
        if client is not None:
            response = await _post(client)
        else:
            async with httpx.AsyncClient() as owned_client:
                response = await _post(owned_client)
    except Exception:
        return GmailSendResult(GmailSendOutcome.UNKNOWN, error_code=GmailSendErrorCode.OUTCOME_UNKNOWN)

    status = response.status_code
    if 200 <= status < 300:
        message_id = _accepted_message_id(response)
        if message_id is not None:
            return GmailSendResult(GmailSendOutcome.ACCEPTED, provider_message_id=message_id)
        return GmailSendResult(
            GmailSendOutcome.UNKNOWN, error_code=GmailSendErrorCode.OUTCOME_UNKNOWN, provider_status=status
        )
    error_code = _REJECTED_STATUS_ERROR_CODES.get(status)
    if error_code is not None:
        rpc_code = _response_error(response).get("status")
        return GmailSendResult(
            GmailSendOutcome.FAILED,
            error_code=error_code,
            provider_status=status,
            provider_reason=rpc_code if rpc_code in _GOOGLE_RPC_CODES else None,
        )
    return GmailSendResult(
        GmailSendOutcome.UNKNOWN, error_code=GmailSendErrorCode.OUTCOME_UNKNOWN, provider_status=status
    )

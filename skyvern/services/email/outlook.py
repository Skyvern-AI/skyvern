import asyncio
import base64
import re
from collections.abc import AsyncIterator, Collection, Coroutine, Mapping
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage as MimeMessage
from email.utils import getaddresses, parsedate_to_datetime
from functools import partial
from typing import Any, Literal
from urllib.parse import parse_qs, quote, urlparse

import httpx
import structlog

from skyvern.forge.sdk.integrations.http import ResponseTooLargeError
from skyvern.forge.sdk.integrations.microsoft.client import (
    GRAPH_API_BASE,
    RETRYABLE_STATUSES,
    GraphAPIError,
    error_from_response,
)
from skyvern.forge.sdk.integrations.public_mail_domains import PUBLIC_MAIL_DOMAINS
from skyvern.schemas.emails import (
    GMAIL_ORGANIZE_UNCERTAIN_ERROR_CODE,
    OUTLOOK_ORGANIZE_FORBIDDEN_FOLDERS,
    OUTLOOK_ORGANIZE_FORBIDDEN_REASON,
    OUTLOOK_ORGANIZE_FORBIDDEN_TARGETS,
    EmailOrganizeAction,
    GmailSendErrorCode,
    GmailSendOutcome,
)
from skyvern.services.email.addressed import AddressedMail, AddressedMessage, addressed_body_text, mail_client
from skyvern.services.email.gmail import GmailSendResult, KnownSender, authentication_checks, sender_address
from skyvern.services.email.response_limits import (
    EMAIL_MAX_RESPONSE_BYTES,
    EMAIL_MAX_RETAINED_BODY_BYTES,
    body_bytes,
    get_capped,
    run_side_by_side,
)
from skyvern.services.email.types import EmailAttachment, EmailMessage
from skyvern.utils.email_validation import SAFE_EMAIL_ADDRESS_PATTERN

LOG = structlog.get_logger()
IMMUTABLE_ID_HEADERS = {"Prefer": 'IdType="ImmutableId"'}
_MAX_SUBJECT_FILTER_PAGES = 10
_MAX_SUBJECT_FILTER_FETCHED = 250
_MAX_ATTACHMENT_PAGES = 4
# Microsoft Graph takes four requests at a time from one app for a mailbox: two leave room for another run.
_READS_AT_ONCE = 2
_MAX_FOLDER_SEARCH_DEPTH = 5
# Exchange Online's own limit.
_MAX_FOLDER_DEPTH = 300
_MAX_FOLDER_SEARCH_FOLDERS = 500
_PERMISSIVE_RECEIVED_DATETIME_LOWER_BOUND = "1900-01-01T00:00:00Z"
_RECONNECT_ERROR_CODES = frozenset(
    {"invalidauthenticationtoken", "accessdenied", "erroraccessdenied", "authorization_requestdenied"}
)
_MAX_ATTEMPTS = 3
_MAX_BACKOFF_SECONDS = 5.0
# Microsoft Graph refuses an upload session under 3 MB and a request over 4 MB, and base64 grows a file by a third.
# From this size the session is tried first, and a refused one falls back to a single request.
_SINGLE_REQUEST_MAX_BYTES = 2_900_000
_UPLOAD_SESSION_MIN_BYTES = 3 * 1024 * 1024
# Microsoft Graph refuses an upload request over 4 MB.
_UPLOAD_CHUNK_BYTES = 3 * 1024 * 1024
_WELL_KNOWN_FOLDERS = OUTLOOK_ORGANIZE_FORBIDDEN_FOLDERS | {"inbox", "archive", "clutter"}
_MAX_OTP_SEARCH_PAGES = 4
_MAX_OTP_SEARCH_FETCHED = 100
_OTP_EXCLUDED_FOLDER_IDS_STATE_KEY = "otp_excluded_folder_ids"
_OTP_MAILBOX_IDENTITIES_STATE_KEY = "otp_mailbox_identities"
_SAFE_EMAIL_IDENTIFIER = SAFE_EMAIL_ADDRESS_PATTERN
_OTP_KEYWORD_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(?:verification|verify|code|passcode|otp|2fa|one(?:[\s-]+)time|password|"
    r"sign(?:[\s-]+)in|signin|log(?:[\s-]+)in|login|(?:magic|access)(?:[\s-]+)link)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# Plus addresses usually serve one site, so broader terms are less likely to match unrelated mail.
_PLUS_ADDRESS_OTP_KEYWORD_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])(?:activate|activation|confirm|confirmation)(?![A-Za-z0-9])",
    re.IGNORECASE,
)
# Only EOP-stripped headers are trusted for recipient matching.
_DELIVERY_HEADER_NAMES = {
    "x-ms-exchange-organization-originalenveloperecipient",
    "x-ms-exchange-organization-originalenveloperecipients",
    "x-ms-exchange-organization-originalto",
}


@dataclass(frozen=True)
class OutlookMessageCandidate:
    message_id: str
    content: str
    received_datetime: datetime


@dataclass(frozen=True)
class NewMessagesPage:
    # An ID and when that email was received, or None if Graph did not say.
    messages: list[tuple[str, datetime | None]]
    row_count: int
    # Where the next page starts or, after the last one, the emails that come in from now on.
    link: str
    is_last: bool


@dataclass(frozen=True)
class NewMessage:
    id: str
    received_at: datetime | None
    is_draft: bool
    sender: str
    internet_message_id: str | None
    # In lowercase.
    header_names: frozenset[str]
    # None unless it was asked for.
    metadata: EmailMessage | None
    property_value: str | None = None


class OutlookAPIError(GraphAPIError):
    organized_count = 0


class OutlookDraftFailed(RuntimeError):
    """The email never reached its send request, so nothing was sent."""

    def __init__(self, error_code: GmailSendErrorCode, provider_status: int | None = None) -> None:
        super().__init__(error_code.value)
        self.result = GmailSendResult(GmailSendOutcome.FAILED, error_code=error_code, provider_status=provider_status)


async def send_raw_message(
    access_token: str, mime_bytes: bytes, client: httpx.AsyncClient | None = None
) -> GmailSendResult:
    async with mail_client(client, timeout_seconds=None) as http:
        return await _request_send(
            http,
            f"{GRAPH_API_BASE}/me/sendMail",
            content=base64.b64encode(mime_bytes),
            headers={"Authorization": f"Bearer {access_token}", "Content-Type": "text/plain"},
        )


async def _request_send(
    client: httpx.AsyncClient, url: str, *, headers: dict[str, str], content: bytes = b""
) -> GmailSendResult:
    try:
        response = await client.post(url, content=content, headers=headers, timeout=120.0)
    except httpx.HTTPError:
        return GmailSendResult(GmailSendOutcome.UNKNOWN, error_code=GmailSendErrorCode.OUTCOME_UNKNOWN)
    if response.status_code == 202:
        return GmailSendResult(GmailSendOutcome.ACCEPTED)
    errors = {
        400: GmailSendErrorCode.PROVIDER_REJECTED,
        401: GmailSendErrorCode.RECONNECT,
        403: GmailSendErrorCode.RECONNECT,
        413: GmailSendErrorCode.ATTACHMENT_TOO_LARGE,
        429: GmailSendErrorCode.RATE_LIMITED,
    }
    error = errors.get(response.status_code)
    return GmailSendResult(
        GmailSendOutcome.FAILED if error else GmailSendOutcome.UNKNOWN,
        error_code=error or GmailSendErrorCode.OUTCOME_UNKNOWN,
        provider_status=response.status_code,
    )


async def _write_before_send(
    client: httpx.AsyncClient, method: str, url: str, *, repeatable: bool = True, **request: Any
) -> httpx.Response:
    """One write that precedes the send request. A write that is not repeatable is retried only when Graph refused it."""
    retryable = RETRYABLE_STATUSES if repeatable else {429}
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        retry_after = None
        try:
            response = await client.request(method, url, timeout=120.0, **request)
        except httpx.HTTPError:
            if not repeatable or attempt == _MAX_ATTEMPTS:
                raise OutlookDraftFailed(GmailSendErrorCode.INTERNAL_ERROR) from None
        else:
            status = response.status_code
            if response.is_success:
                return response
            if status not in retryable or attempt == _MAX_ATTEMPTS:
                error_code = GmailSendErrorCode.PROVIDER_REJECTED
                if status in (401, 403):
                    error_code = GmailSendErrorCode.RECONNECT
                elif status == 429:
                    error_code = GmailSendErrorCode.RATE_LIMITED
                elif status >= 500:
                    error_code = GmailSendErrorCode.INTERNAL_ERROR
                raise OutlookDraftFailed(error_code, status)
            retry_after = response.headers.get("Retry-After")
        await asyncio.sleep(_compute_backoff(attempt, retry_after))
    raise OutlookDraftFailed(GmailSendErrorCode.INTERNAL_ERROR)


def _response_text(response: httpx.Response, key: str) -> str:
    try:
        value = response.json().get(key)
    except (ValueError, AttributeError):
        value = None
    if not isinstance(value, str) or not value:
        raise OutlookDraftFailed(GmailSendErrorCode.INTERNAL_ERROR, response.status_code)
    return value


def _draft_json(message: MimeMessage) -> dict[str, Any]:
    body = message.get_body(preferencelist=("html", "plain"))
    draft: dict[str, Any] = {
        "subject": str(message["Subject"] or ""),
        "body": {
            "contentType": "html" if body is not None and body.get_content_subtype() == "html" else "text",
            "content": body.get_content() if body is not None else "",
        },
        "internetMessageHeaders": [
            {"name": name, "value": str(value)} for name, value in message.items() if name.lower().startswith("x-")
        ],
    }
    for header, field in (("To", "toRecipients"), ("Cc", "ccRecipients"), ("Bcc", "bccRecipients")):
        draft[field] = [
            {"emailAddress": {"address": address, **({"name": name} if name else {})}}
            for name, address in getaddresses(message.get_all(header, []))
            if address
        ]
    return draft


async def _attach_to_draft(client: httpx.AsyncClient, draft_url: str, auth: dict[str, str], part: MimeMessage) -> None:
    content = part.get_payload(decode=True)
    if not isinstance(content, bytes):
        raise OutlookDraftFailed(GmailSendErrorCode.ATTACHMENT_INVALID)
    name = part.get_filename() or "attachment"

    async def attach_in_one_request() -> None:
        attachment = {
            "@odata.type": "#microsoft.graph.fileAttachment",
            "name": name,
            "contentType": part.get_content_type(),
            "contentBytes": base64.b64encode(content).decode(),
        }
        await _write_before_send(
            client, "POST", f"{draft_url}/attachments", repeatable=False, headers=auth, json=attachment
        )

    if len(content) < _SINGLE_REQUEST_MAX_BYTES:
        await attach_in_one_request()
        return
    item = {
        "attachmentType": "file",
        "name": name,
        "size": len(content),
        "contentType": part.get_content_type(),
    }
    try:
        session = await _write_before_send(
            client, "POST", f"{draft_url}/attachments/createUploadSession", headers=auth, json={"AttachmentItem": item}
        )
    except OutlookDraftFailed as exc:
        if len(content) >= _UPLOAD_SESSION_MIN_BYTES or exc.result.provider_status != 400:
            raise
        await attach_in_one_request()
        return
    # The upload URL carries its own authorization, and Microsoft asks for no Authorization header on it.
    upload_url = _response_text(session, "uploadUrl")
    start = failures = 0
    while start < len(content):
        chunk = content[start : start + _UPLOAD_CHUNK_BYTES]
        try:
            await _write_before_send(
                client,
                "PUT",
                upload_url,
                repeatable=False,
                content=chunk,
                headers={
                    "Content-Type": "application/octet-stream",
                    "Content-Range": f"bytes {start}-{start + len(chunk) - 1}/{len(content)}",
                },
            )
        except OutlookDraftFailed as exc:
            failures += 1
            status = exc.result.provider_status
            if failures == _MAX_ATTEMPTS or (status is not None and status not in RETRYABLE_STATUSES - {429}):
                raise
            await asyncio.sleep(_compute_backoff(failures, None))
            start = await _next_upload_start(client, upload_url, start, len(content))
        else:
            start += len(chunk)
            failures = 0


async def _next_upload_start(client: httpx.AsyncClient, upload_url: str, start: int, size: int) -> int:
    """Where to resume after a chunk whose response was lost: Graph refuses a range that it already holds."""
    try:
        response = await client.get(upload_url, timeout=120.0)
        expected = int(str(response.json()["nextExpectedRanges"][0]).split("-")[0])
    except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
        return start
    return expected if response.is_success and start <= expected < size else start


async def _delete_draft(client: httpx.AsyncClient, draft_url: str, auth: dict[str, str]) -> None:
    try:
        await _write_before_send(client, "DELETE", draft_url, headers=auth)
    except OutlookDraftFailed as exc:
        LOG.warning("Outlook draft of an unsent email could not be deleted", provider_status=exc.result.provider_status)


async def _run_to_end(operation: Coroutine[Any, Any, None]) -> None:
    """Finish a cleanup even when the caller is cancelled again; the caller re-raises what it was handling."""
    task = asyncio.ensure_future(operation)
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue


async def create_draft_with_attachments(
    access_token: str, message: MimeMessage, client: httpx.AsyncClient | None = None
) -> str:
    """Create a draft holding the whole email and return its id. A failure or cancellation deletes the draft."""
    auth = {"Authorization": f"Bearer {access_token}"}
    async with mail_client(client, timeout_seconds=None) as http:
        creating = asyncio.ensure_future(
            _write_before_send(
                http, "POST", f"{GRAPH_API_BASE}/me/messages", repeatable=False, headers=auth, json=_draft_json(message)
            )
        )

        async def discard() -> None:
            # A cancellation can land while the create request is in flight, and only its response names the draft.
            try:
                draft_id = _response_text(await creating, "id")
            except OutlookDraftFailed:
                return
            await _delete_draft(http, _draft_url(draft_id), auth)

        try:
            draft_id = _response_text(await asyncio.shield(creating), "id")
            for part in message.iter_attachments():
                await _attach_to_draft(http, _draft_url(draft_id), auth, part)
        except BaseException:
            await _run_to_end(discard())
            raise
        return draft_id


def _draft_url(draft_id: str) -> str:
    return f"{GRAPH_API_BASE}/me/messages/{quote(draft_id, safe='')}"


async def send_draft(access_token: str, draft_id: str, client: httpx.AsyncClient | None = None) -> GmailSendResult:
    auth = {"Authorization": f"Bearer {access_token}"}
    async with mail_client(client, timeout_seconds=None) as http:
        result = await _request_send(http, f"{_draft_url(draft_id)}/send", headers=auth)
        # An unknown outcome keeps the draft: it may still be on its way out.
        if result.outcome == GmailSendOutcome.FAILED:
            await _run_to_end(_delete_draft(http, _draft_url(draft_id), auth))
        return result


def _compute_backoff(attempt: int, retry_after: str | None) -> float:
    if retry_after:
        value = retry_after.strip()
        try:
            return min(max(0.0, float(value)), _MAX_BACKOFF_SECONDS)
        except ValueError:
            pass
        try:
            target = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            target = None
        if target is not None:
            if target.tzinfo is None:
                target = target.replace(tzinfo=UTC)
            delta = (target - datetime.now(UTC)).total_seconds()
            return min(max(0.0, delta), _MAX_BACKOFF_SECONDS)
    return min(0.5 * (3 ** (attempt - 1)), _MAX_BACKOFF_SECONDS)


async def _get_json(
    client: httpx.AsyncClient,
    url: str,
    *,
    access_token: str,
    params: dict[str, Any] | None = None,
    prefer: tuple[str, ...] | None = None,
) -> dict[str, Any]:
    response: httpx.Response | None = None
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
            if prefer:
                headers["Prefer"] = ", ".join([*client.headers.get_list("Prefer"), *prefer])
            response = await get_capped(client, url, params=params, headers=headers, max_bytes=EMAIL_MAX_RESPONSE_BYTES)
        except ResponseTooLargeError:
            raise OutlookAPIError(
                status=413,
                code="response_too_large",
                message="Microsoft Graph response exceeded the read size limit; lower max_results or narrow "
                "the sender, subject or date filters",
            ) from None
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            if attempt == _MAX_ATTEMPTS:
                raise OutlookAPIError(
                    status=503,
                    code="upstream_unavailable",
                    message=f"Microsoft Graph transport failure: {exc}",
                ) from exc
            await asyncio.sleep(_compute_backoff(attempt, None))
            continue
        if response.is_success or response.status_code not in RETRYABLE_STATUSES or attempt == _MAX_ATTEMPTS:
            break
        await asyncio.sleep(_compute_backoff(attempt, response.headers.get("Retry-After")))

    if response is None:
        raise OutlookAPIError(status=503, code="upstream_unavailable", message="Microsoft Graph transport failure")
    if response.is_success:
        return response.json() or {}
    raise error_from_response(response, OutlookAPIError, _RECONNECT_ERROR_CODES)


async def download_attachment(
    *,
    access_token: str,
    message_id: str,
    attachment_id: str,
    max_size_bytes: int,
    client: httpx.AsyncClient | None = None,
) -> bytes:
    async def _download(client_: httpx.AsyncClient) -> bytes:
        url = (
            f"{GRAPH_API_BASE}/me/messages/{quote(message_id, safe='')}/attachments/"
            f"{quote(attachment_id, safe='')}/$value"
        )
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                async with client_.stream(
                    "GET",
                    url,
                    headers={"Authorization": f"Bearer {access_token}", "Accept": "application/octet-stream"},
                ) as response:
                    if response.status_code in RETRYABLE_STATUSES and attempt < _MAX_ATTEMPTS:
                        retry_after = response.headers.get("Retry-After")
                    elif response.is_success:
                        body = bytearray()
                        chunks = response.aiter_bytes()
                        try:
                            async for chunk in chunks:
                                body.extend(chunk)
                                if len(body) > max_size_bytes:
                                    raise OutlookAPIError(
                                        status=413,
                                        code="file_size_limit",
                                        message="Outlook attachment exceeded the configured download limit",
                                    )
                        finally:
                            await chunks.aclose()
                        return bytes(body)
                    else:
                        await response.aread()
                        raise OutlookAPIError(
                            status=response.status_code,
                            code=error_from_response(response, OutlookAPIError, _RECONNECT_ERROR_CODES).code,
                            message=f"Microsoft Graph attachment fetch failed (HTTP {response.status_code})",
                        )
            except (httpx.TransportError, httpx.TimeoutException) as exc:
                if attempt == _MAX_ATTEMPTS:
                    raise OutlookAPIError(
                        status=503, code="upstream_unavailable", message="Microsoft Graph attachment fetch failed"
                    ) from exc
                retry_after = None
            await asyncio.sleep(_compute_backoff(attempt, retry_after))
        raise OutlookAPIError(
            status=503, code="upstream_unavailable", message="Microsoft Graph attachment fetch failed"
        )

    if client is None:
        async with httpx.AsyncClient(timeout=20.0) as owned_client:
            return await _download(owned_client)
    return await _download(client)


async def fetch_primary_account_email(
    *,
    access_token: str,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    async def _fetch(client_: httpx.AsyncClient) -> str | None:
        payload = await _get_json(
            client_,
            f"{GRAPH_API_BASE}/me",
            access_token=access_token,
            params={"$select": "mail"},
        )
        if not isinstance(payload, dict):
            return None
        value = payload.get("mail")
        if isinstance(value, str):
            candidate = value.strip()
            if _SAFE_EMAIL_IDENTIFIER.fullmatch(candidate):
                return candidate
        return None

    if client is not None:
        return await _fetch(client)
    async with httpx.AsyncClient(timeout=20.0) as owned_client:
        return await _fetch(owned_client)


def _clamp_max_results(max_results: int) -> int:
    return max(1, min(max_results, 100))


def _escape_odata_string(value: str) -> str:
    return value.replace("'", "''")


def _validated_next_link(raw_next_link: Any) -> str | None:
    if not isinstance(raw_next_link, str) or not raw_next_link:
        return None
    try:
        parsed = urlparse(raw_next_link)
        hostname = parsed.hostname
    except ValueError:
        LOG.warning("Ignoring malformed Outlook pagination URL", next_link_host=None)
        return None
    if parsed.scheme != "https" or hostname is None or hostname.casefold() != "graph.microsoft.com":
        LOG.warning(
            "Ignoring untrusted Outlook pagination URL",
            next_link_host=hostname,
        )
        return None
    return raw_next_link


async def _find_folder_id_by_display_name(
    client: httpx.AsyncClient,
    access_token: str,
    url: str,
    display_name: str,
) -> str | None:
    payload = await _get_json(
        client,
        url,
        access_token=access_token,
        params={
            "$filter": f"displayName eq '{_escape_odata_string(display_name)}'",
            "$select": "id,displayName",
        },
    )
    for item in payload.get("value") or []:
        folder_id = item.get("id") if isinstance(item, dict) else None
        if isinstance(folder_id, str) and folder_id:
            return folder_id
    return None


async def _search_folder_tree_by_display_name(
    client: httpx.AsyncClient,
    access_token: str,
    display_name: str,
    skipped_folder_id: str | None,
) -> str | None:
    queue: list[tuple[str, dict[str, Any] | None, int]] = [
        (f"{GRAPH_API_BASE}/me/mailFolders", {"$select": "id,displayName"}, 0)
    ]
    visited = 0
    target = display_name.casefold()
    while queue and visited < _MAX_FOLDER_SEARCH_FOLDERS:
        url, params, depth = queue.pop(0)
        payload = await _get_json(client, url, access_token=access_token, params=params)
        items = payload.get("value")
        for item in items if isinstance(items, list) else []:
            if visited >= _MAX_FOLDER_SEARCH_FOLDERS or not isinstance(item, dict):
                break
            visited += 1
            folder_id = item.get("id")
            folder_name = item.get("displayName")
            if isinstance(folder_id, str) and isinstance(folder_name, str) and folder_id != skipped_folder_id:
                if folder_name.casefold() == target:
                    return folder_id
                if depth < _MAX_FOLDER_SEARCH_DEPTH:
                    queue.append(
                        (
                            f"{GRAPH_API_BASE}/me/mailFolders/{quote(folder_id, safe='')}/childFolders",
                            {"$select": "id,displayName"},
                            depth + 1,
                        )
                    )
        next_link = _validated_next_link(payload.get("@odata.nextLink"))
        if next_link and visited < _MAX_FOLDER_SEARCH_FOLDERS:
            queue.insert(0, (next_link, None, depth))
    return None


def _folder_not_found(folder: str) -> OutlookAPIError:
    return OutlookAPIError(status=404, code="folder_not_found", message=f"Outlook folder not found: {folder}")


async def resolve_folder_id(
    client: httpx.AsyncClient, access_token: str, folder: str, *, skip_deleted: bool = False
) -> str:
    normalized = folder.strip() or "inbox"
    lower = normalized.lower()
    if lower in _WELL_KNOWN_FOLDERS:
        return lower
    if "/" in normalized:
        segments = [segment.strip() for segment in normalized.split("/") if segment.strip()]
        if segments:
            folder_id = await _find_folder_id_by_display_name(
                client,
                access_token,
                f"{GRAPH_API_BASE}/me/mailFolders",
                segments[0],
            )
            for segment in segments[1:]:
                if not folder_id:
                    break
                folder_id = await _find_folder_id_by_display_name(
                    client,
                    access_token,
                    f"{GRAPH_API_BASE}/me/mailFolders/{quote(folder_id, safe='')}/childFolders",
                    segment,
                )
            if folder_id:
                return folder_id
        raise _folder_not_found(folder)
    folder_id = await _find_folder_id_by_display_name(
        client,
        access_token,
        f"{GRAPH_API_BASE}/me/mailFolders",
        normalized,
    )
    if folder_id:
        return folder_id
    # Outlook keeps a folder that a person deleted in Deleted Items, with its name and its emails.
    deleted_items = await well_known_folder_id(client, access_token, "deleteditems") if skip_deleted else None
    folder_id = await _search_folder_tree_by_display_name(client, access_token, normalized, deleted_items)
    if folder_id:
        return folder_id
    raise _folder_not_found(folder)


async def well_known_folder_id(client: httpx.AsyncClient, access_token: str, name: str) -> str | None:
    try:
        payload = await _get_json(
            client, f"{GRAPH_API_BASE}/me/mailFolders/{name}", access_token=access_token, params={"$select": "id"}
        )
    except OutlookAPIError as exc:
        if exc.status == 404:
            return None
        raise
    folder_id = payload.get("id")
    if not isinstance(folder_id, str) or not folder_id:
        raise OutlookAPIError(status=502, code="organize_failed", message="Could not verify the destination folder.")
    return folder_id


async def verified_folder_id(client: httpx.AsyncClient, access_token: str, target: str, destination: str) -> str:
    """Refuses Sent Items and the like, and every folder in them, whatever the mailbox calls them."""
    root_id, *forbidden_ids = await run_side_by_side(
        partial(well_known_folder_id, client, access_token),
        ("msgfolderroot", *OUTLOOK_ORGANIZE_FORBIDDEN_FOLDERS),
        at_once=_READS_AT_ONCE,
    )
    forbidden_name = target.casefold() in OUTLOOK_ORGANIZE_FORBIDDEN_TARGETS
    folder_id = destination
    target_id = destination
    for depth in range(_MAX_FOLDER_DEPTH):
        if forbidden_name or folder_id in forbidden_ids:
            raise OutlookAPIError(
                status=400,
                code="folder_not_allowed",
                message=f"{OUTLOOK_ORGANIZE_FORBIDDEN_REASON} Nothing was changed.",
            )
        folder = await _get_json(
            client,
            f"{GRAPH_API_BASE}/me/mailFolders/{quote(folder_id, safe='')}",
            access_token=access_token,
            params={"$select": "id,parentFolderId"},
        )
        resolved_id = folder.get("id")
        if not isinstance(resolved_id, str) or not resolved_id:
            break
        if depth == 0:
            target_id = resolved_id
        parent_id = folder.get("parentFolderId")
        if parent_id in (None, "", root_id, "root", "msgfolderroot"):
            return target_id
        if not isinstance(parent_id, str):
            break
        folder_id = parent_id
    raise OutlookAPIError(status=400, code="organize_failed", message="Could not verify the destination folder.")


async def _write(
    client: httpx.AsyncClient, access_token: str, method: Literal["POST", "PATCH"], url: str, body: dict[str, object]
) -> httpx.Response:
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            response = await client.request(method, url, headers={"Authorization": f"Bearer {access_token}"}, json=body)
        except httpx.HTTPError:
            response = None
        if response is None or response.is_server_error:
            raise OutlookAPIError(
                status=503 if response is None else response.status_code,
                code=GMAIL_ORGANIZE_UNCERTAIN_ERROR_CODE,
                message="Outlook did not confirm the change to this email.",
            )
        if response.status_code != 429 or attempt == _MAX_ATTEMPTS:
            break
        await asyncio.sleep(_compute_backoff(attempt, response.headers.get("Retry-After")))

    if not response.is_success:
        raise OutlookAPIError(
            status=response.status_code,
            code="organize_failed",
            message=f"Outlook could not change this email (HTTP {response.status_code}).",
        )
    return response


def _written_message_id(response: httpx.Response) -> str | None:
    try:
        message = response.json()
    except (ValueError, RecursionError):
        return None
    message_id = message.get("id") if isinstance(message, dict) else None
    return message_id if isinstance(message_id, str) else None


async def _change_message(
    client: httpx.AsyncClient, access_token: str, message_id: str, body: dict[str, object]
) -> str | None:
    url = f"{GRAPH_API_BASE}/me/messages/{quote(message_id, safe='')}"
    if "destinationId" in body:
        return _written_message_id(await _write(client, access_token, "POST", f"{url}/move", body))
    await _write(client, access_token, "PATCH", url, body)
    return message_id


async def set_property(
    client: httpx.AsyncClient, *, access_token: str, message_id: str, property_id: str, value: str
) -> None:
    await _change_message(
        client, access_token, message_id, {"singleValueExtendedProperties": [{"id": property_id, "value": value}]}
    )


async def create_inbox_message(
    client: httpx.AsyncClient,
    *,
    access_token: str,
    subject: str,
    html: str,
    sender: tuple[str, str],
    to: str,
    received_at: datetime,
    properties: Mapping[str, str],
) -> str:
    name, address = sender
    author = {"emailAddress": {"name": name, "address": address}}
    received = _graph_datetime_parameter(received_at.replace(microsecond=0))
    response = await _write(
        client,
        access_token,
        "POST",
        f"{GRAPH_API_BASE}/me/mailFolders/inbox/messages",
        {
            "subject": subject,
            "body": {"contentType": "html", "content": html},
            "from": author,
            "sender": author,
            "toRecipients": [{"emailAddress": {"address": to}}],
            "singleValueExtendedProperties": [
                {"id": "Integer 0x0E07", "value": "4"},
                {"id": "SystemTime 0x0039", "value": received},
                {"id": "SystemTime 0x0E06", "value": received},
                *({"id": key, "value": value} for key, value in properties.items()),
            ],
        },
    )
    message_id = _written_message_id(response)
    if not message_id:
        raise OutlookAPIError(
            status=502,
            code=GMAIL_ORGANIZE_UNCERTAIN_ERROR_CODE,
            message="Outlook did not return the ID of the new email.",
        )
    return message_id


def mailbox_client(*, headers: Mapping[str, str] | None = None) -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=20.0, headers=headers)


async def organize_messages(
    *,
    access_token: str,
    messages: list[EmailMessage],
    action: EmailOrganizeAction,
    label: str | None,
    folder: str,
    immutable_ids: bool = False,
) -> list[str]:
    target = (label or "").strip()
    message_ids: list[str] = []
    async with mailbox_client(headers=IMMUTABLE_ID_HEADERS if immutable_ids else None) as client:
        destination = "archive"
        if action == EmailOrganizeAction.MOVE:
            try:
                destination = await resolve_folder_id(client, access_token, target)
                target_id = await verified_folder_id(client, access_token, target, destination)
            except OutlookAPIError as exc:
                if exc.code in ("folder_not_found", "folder_not_allowed"):
                    exc.code = "organize_failed"
                raise
            source = folder.strip().casefold() or "inbox"
            if target.casefold() == source or any(message.parent_folder_id == target_id for message in messages):
                raise OutlookAPIError(
                    status=400,
                    code="organize_failed",
                    message="Choose a destination folder different from the source folder.",
                )
        for index, message in enumerate(messages):
            body: dict[str, object]
            if action == EmailOrganizeAction.LABEL:
                categories = message.categories.copy()
                if not any(category.casefold() == target.casefold() for category in categories):
                    categories.append(target)
                body = {"categories": categories}
            elif action == EmailOrganizeAction.MARK_READ:
                body = {"isRead": True}
            else:
                body = {"destinationId": destination}
            try:
                message_id = await _change_message(client, access_token, message.id, body)
            except OutlookAPIError as exc:
                exc.organized_count = index
                if index:
                    exc.code = GMAIL_ORGANIZE_UNCERTAIN_ERROR_CODE
                raise
            if not message_id:
                error = OutlookAPIError(
                    status=502,
                    code=GMAIL_ORGANIZE_UNCERTAIN_ERROR_CODE,
                    message="Outlook moved the email but did not return its new ID.",
                )
                error.organized_count = index + 1
                raise error
            message_ids.append(message_id)
    return message_ids


def _email_address(value: dict[str, Any] | None) -> tuple[str, str | None]:
    if not isinstance(value, dict):
        return "", None
    email_address = value.get("emailAddress")
    if not isinstance(email_address, dict):
        return "", None
    address = email_address.get("address")
    name = email_address.get("name")
    return (address if isinstance(address, str) else "", name if isinstance(name, str) else None)


def _recipient_addresses(recipients: list[Any] | None) -> list[str]:
    addresses: list[str] = []
    for recipient in recipients or []:
        if not isinstance(recipient, dict):
            continue
        address, _ = _email_address(recipient)
        if address:
            addresses.append(address)
    return addresses


def _as_utc(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def _graph_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return _as_utc(parsed)


def _graph_datetime_parameter(value: datetime) -> str:
    return _as_utc(value).isoformat().replace("+00:00", "Z")


def _normalize_email_address(value: str) -> str:
    normalized = value.strip()
    if normalized[:5].casefold() == "smtp:":
        normalized = normalized[5:].strip()
    return normalized.casefold()


def _message_recipient_addresses(message: dict[str, Any]) -> set[str]:
    addresses: set[str] = set()
    for field in ("toRecipients", "ccRecipients", "bccRecipients"):
        raw_recipients = message.get(field)
        recipients = raw_recipients if isinstance(raw_recipients, list) else []
        addresses.update(
            normalized
            for address in _recipient_addresses(recipients)
            if (normalized := _normalize_email_address(address))
        )

    raw_headers = message.get("internetMessageHeaders")
    headers = raw_headers if isinstance(raw_headers, list) else []
    for header in headers:
        if not isinstance(header, dict):
            continue
        name = header.get("name")
        value = header.get("value")
        if not isinstance(name, str) or name.casefold() not in _DELIVERY_HEADER_NAMES or not isinstance(value, str):
            continue
        addresses.update(
            normalized for _, address in getaddresses([value]) if (normalized := _normalize_email_address(address))
        )
    return addresses


def _mailbox_identity_set(payload: dict[str, Any]) -> set[str]:
    raw_values: list[str] = []
    for field in ("mail", "userPrincipalName"):
        value = payload.get(field)
        if isinstance(value, str):
            raw_values.append(value)
    for field in ("proxyAddresses",):
        values = payload.get(field)
        if isinstance(values, list):
            raw_values.extend(value for value in values if isinstance(value, str))
    return {normalized for value in raw_values if (normalized := _normalize_email_address(value))}


async def mailbox_addresses(client: httpx.AsyncClient, *, access_token: str) -> set[str]:
    payload = await _get_json(
        client,
        f"{GRAPH_API_BASE}/me",
        access_token=access_token,
        params={"$select": "mail,userPrincipalName,proxyAddresses"},
    )
    return _mailbox_identity_set(payload)


async def _load_mailbox_identities(client: httpx.AsyncClient, access_token: str) -> tuple[set[str], bool]:
    try:
        return await mailbox_addresses(client, access_token=access_token), True
    except (OutlookAPIError, ValueError) as exc:
        if isinstance(exc, OutlookAPIError) and exc.code == "reconnect_required":
            raise
        LOG.warning(
            "Failed to resolve Outlook mailbox identities for OTP search",
            status=exc.status if isinstance(exc, OutlookAPIError) else None,
            code=exc.code if isinstance(exc, OutlookAPIError) else None,
        )
        return set(), False


async def _load_well_known_folder_id(
    client: httpx.AsyncClient,
    access_token: str,
    folder: str,
    *,
    log_otp_failures: bool = True,
) -> tuple[str | None, bool]:
    try:
        payload = await _get_json(
            client,
            f"{GRAPH_API_BASE}/me/mailFolders/{folder}",
            access_token=access_token,
            params={"$select": "id"},
        )
    except (OutlookAPIError, ValueError) as exc:
        # Only the OTP search goes on without the folder.
        if not log_otp_failures or (isinstance(exc, OutlookAPIError) and exc.code == "reconnect_required"):
            raise
        LOG.warning(
            "Failed to resolve excluded Outlook folder for OTP search",
            folder=folder,
            status=exc.status if isinstance(exc, OutlookAPIError) else None,
            code=exc.code if isinstance(exc, OutlookAPIError) else None,
        )
        return None, False
    folder_id = payload.get("id")
    resolved_folder_id = folder_id if isinstance(folder_id, str) and folder_id else None
    return resolved_folder_id, resolved_folder_id is not None


async def _load_excluded_folder_ids(
    client: httpx.AsyncClient, access_token: str, *, log_otp_failures: bool = True
) -> tuple[set[str], bool]:
    folder_results = await asyncio.gather(
        *(
            _load_well_known_folder_id(client, access_token, folder, log_otp_failures=log_otp_failures)
            for folder in ("junkemail", "deleteditems", "sentitems")
        )
    )
    return (
        {folder_id for folder_id, _ in folder_results if folder_id},
        all(succeeded for _, succeeded in folder_results),
    )


def _cached_string_set(state: dict, key: str) -> set[str] | None:
    if key not in state:
        return None
    value = state[key]
    if not isinstance(value, (list, set, tuple)):
        return set()
    return {item for item in value if isinstance(item, str)}


async def _otp_search_state(
    client: httpx.AsyncClient,
    access_token: str,
    state: dict,
) -> tuple[set[str], set[str], bool]:
    excluded_folder_ids = _cached_string_set(state, _OTP_EXCLUDED_FOLDER_IDS_STATE_KEY)
    mailbox_identities = _cached_string_set(state, _OTP_MAILBOX_IDENTITIES_STATE_KEY)
    exclusions_resolved = excluded_folder_ids is not None
    if excluded_folder_ids is None:
        excluded_folder_ids, exclusions_resolved = await _load_excluded_folder_ids(client, access_token)
        if exclusions_resolved:
            state[_OTP_EXCLUDED_FOLDER_IDS_STATE_KEY] = excluded_folder_ids
    if mailbox_identities is None:
        mailbox_identities, succeeded = await _load_mailbox_identities(client, access_token)
        if succeeded:
            state[_OTP_MAILBOX_IDENTITIES_STATE_KEY] = mailbox_identities
    return excluded_folder_ids, mailbox_identities, exclusions_resolved


def _otp_scan_metadata(
    message: dict[str, Any],
    *,
    cutoff: datetime,
    excluded_folder_ids: set[str],
) -> tuple[str, datetime] | None:
    message_id = message.get("id")
    if not isinstance(message_id, str) or not message_id:
        return None
    received_datetime = _graph_datetime(message.get("receivedDateTime"))
    if received_datetime is None or received_datetime < cutoff or message.get("isDraft") is True:
        return None
    parent_folder_id = message.get("parentFolderId")
    if isinstance(parent_folder_id, str) and parent_folder_id in excluded_folder_ids:
        return None
    return message_id, received_datetime


def _otp_candidate(
    message: dict[str, Any],
    *,
    message_id: str,
    received_datetime: datetime,
    plus_address: str | None = None,
) -> tuple[OutlookMessageCandidate, set[str]] | None:
    raw_subject = message.get("subject")
    subject = raw_subject if isinstance(raw_subject, str) else ""
    raw_preview = message.get("bodyPreview")
    preview = raw_preview if isinstance(raw_preview, str) else ""
    raw_body = message.get("body")
    body = raw_body.get("content") if isinstance(raw_body, dict) else ""
    body_content = body if isinstance(body, str) else ""
    searchable_content = f"{subject}\n{preview}\n{body_content}"
    recipients = _message_recipient_addresses(message)
    # Mail sent to the run's plus address can be in any language, so it needs none of the words.
    if not (
        (plus_address is not None and plus_address in recipients)
        or _OTP_KEYWORD_PATTERN.search(searchable_content)
        or (plus_address is not None and _PLUS_ADDRESS_OTP_KEYWORD_PATTERN.search(searchable_content))
    ):
        return None
    content = "\n".join(
        part
        for part in (
            f"Subject: {subject}" if subject else "",
            f"Snippet: {preview}" if preview else "",
            f"Body:\n{body_content}" if body_content else "",
        )
        if part
    ).strip()
    if not content:
        return None
    return (
        OutlookMessageCandidate(
            message_id=message_id,
            content=content,
            received_datetime=received_datetime,
        ),
        recipients,
    )


def _otp_message_has_body_content(message: dict[str, Any]) -> bool:
    body = message.get("body")
    if not isinstance(body, dict):
        return False
    content = body.get("content")
    return isinstance(content, str) and bool(content)


async def _hydrate_otp_message_body(
    client: httpx.AsyncClient,
    *,
    access_token: str,
    message: dict[str, Any],
    prefer: tuple[str, ...],
) -> dict[str, Any] | None:
    if _otp_message_has_body_content(message):
        return message
    message_id = message.get("id")
    if not isinstance(message_id, str) or not message_id:
        return message
    payload = await _get_json(
        client,
        f"{GRAPH_API_BASE}/me/messages/{quote(message_id, safe='')}",
        access_token=access_token,
        params={"$select": "id,subject,bodyPreview,body,receivedDateTime"},
        prefer=prefer,
    )
    if not isinstance(payload.get("body"), dict):
        return None
    hydrated = dict(message)
    for field in ("subject", "bodyPreview", "body", "receivedDateTime"):
        if field in payload:
            hydrated[field] = payload[field]
    return hydrated


async def search_recent_otp_messages(
    *,
    access_token: str,
    totp_identifier: str,
    created_after: datetime | None = None,
    max_results: int = 10,
    client: httpx.AsyncClient | None = None,
    state: dict | None = None,
    excluded_message_ids: Collection[str] | None = None,
) -> list[OutlookMessageCandidate]:
    identifier = totp_identifier.strip()
    if not _SAFE_EMAIL_IDENTIFIER.fullmatch(identifier):
        return []
    is_plus_address = "+" in identifier.split("@", 1)[0]
    cutoff = _as_utc(created_after) if created_after else datetime.now(UTC) - timedelta(hours=24)
    excluded_ids = set(excluded_message_ids or ())
    max_results_clamped = max(1, min(max_results, 20))
    page_size = max(25, min(50, max_results_clamped * 5))
    params: dict[str, Any] = {
        "$filter": f"receivedDateTime ge {_graph_datetime_parameter(cutoff - timedelta(seconds=1))}",
        "$orderby": "receivedDateTime desc",
        "$select": (
            "id,parentFolderId,isDraft,subject,bodyPreview,receivedDateTime,"
            "toRecipients,ccRecipients,bccRecipients,internetMessageHeaders"
        ),
        "$top": page_size,
    }
    prefer = ('IdType="ImmutableId"', 'outlook.body-content-type="html"')

    async def _search(client_: httpx.AsyncClient) -> list[OutlookMessageCandidate]:
        lookup_state = state if state is not None else {}
        excluded_folder_ids, mailbox_identities, exclusions_resolved = await _otp_search_state(
            client_, access_token, lookup_state
        )
        if not exclusions_resolved:
            # Scanning without exclusions would parse attacker-influenceable junk mail.
            LOG.warning("Skipping Outlook OTP scan; folder exclusions unresolved")
            return []
        normalized_identifier = _normalize_email_address(identifier)
        strong_candidates: list[OutlookMessageCandidate] = []
        fallback_candidates: list[OutlookMessageCandidate] = []
        request_url: str | None = f"{GRAPH_API_BASE}/me/messages"
        request_params: dict[str, Any] | None = params
        page_count = 0
        fetched_count = 0
        truncated = False

        while request_url and len(strong_candidates) < max_results_clamped:
            payload = await _get_json(
                client_,
                request_url,
                access_token=access_token,
                params=request_params,
                prefer=prefer,
            )
            page_count += 1
            raw_items = payload.get("value")
            items = raw_items if isinstance(raw_items, list) else []
            for index, item in enumerate(items):
                if fetched_count >= _MAX_OTP_SEARCH_FETCHED:
                    truncated = True
                    break
                fetched_count += 1
                if not isinstance(item, dict):
                    continue
                scan_metadata = _otp_scan_metadata(
                    item,
                    cutoff=cutoff,
                    excluded_folder_ids=excluded_folder_ids,
                )
                if scan_metadata is None:
                    continue
                message_id, received_datetime = scan_metadata
                if message_id in excluded_ids:
                    continue
                observable_recipients = _message_recipient_addresses(item)
                could_match = normalized_identifier in observable_recipients or (
                    normalized_identifier in mailbox_identities and not observable_recipients
                )
                if could_match and not _otp_message_has_body_content(item):
                    try:
                        hydrated_item = await _hydrate_otp_message_body(
                            client_,
                            access_token=access_token,
                            message=item,
                            prefer=prefer,
                        )
                    except (OutlookAPIError, ValueError) as exc:
                        if isinstance(exc, OutlookAPIError) and exc.code == "reconnect_required":
                            raise
                        LOG.warning(
                            "Failed to hydrate Outlook OTP message body",
                            status=exc.status if isinstance(exc, OutlookAPIError) else None,
                            code=exc.code if isinstance(exc, OutlookAPIError) else None,
                        )
                        # Skipping avoids burning the candidate's one-shot seen-key on a bodyless parse.
                        continue
                    if hydrated_item is None:
                        LOG.warning("Failed to hydrate Outlook OTP message body")
                        # Skipping avoids burning the candidate's one-shot seen-key on a bodyless parse.
                        continue
                    item = hydrated_item
                candidate_match = _otp_candidate(
                    item,
                    message_id=message_id,
                    received_datetime=received_datetime,
                    plus_address=normalized_identifier if is_plus_address else None,
                )
                if candidate_match is None:
                    continue
                candidate, observable_recipients = candidate_match
                if normalized_identifier in observable_recipients:
                    strong_candidates.append(candidate)
                    if len(strong_candidates) >= max_results_clamped:
                        break
                elif normalized_identifier in mailbox_identities and not observable_recipients:
                    fallback_candidates.append(candidate)
                if index + 1 < len(items) and fetched_count >= _MAX_OTP_SEARCH_FETCHED:
                    truncated = True
                    break
            if len(strong_candidates) >= max_results_clamped:
                break
            next_link = _validated_next_link(payload.get("@odata.nextLink"))
            if next_link is None:
                break
            if page_count >= _MAX_OTP_SEARCH_PAGES or fetched_count >= _MAX_OTP_SEARCH_FETCHED:
                truncated = True
                break
            request_url = next_link
            request_params = None

        if truncated:
            LOG.debug(
                "Truncated Outlook OTP pagination",
                pages=page_count,
                fetched=fetched_count,
                max_pages=_MAX_OTP_SEARCH_PAGES,
                max_fetched=_MAX_OTP_SEARCH_FETCHED,
            )
        strong_candidates.sort(key=lambda item: item.received_datetime, reverse=True)
        fallback_candidates.sort(key=lambda item: item.received_datetime, reverse=True)
        return (strong_candidates + fallback_candidates)[:max_results_clamped]

    if client is None:
        async with httpx.AsyncClient(timeout=20.0) as owned_client:
            return await _search(owned_client)
    return await _search(client)


async def list_attachment_metadata(
    client: httpx.AsyncClient,
    *,
    access_token: str,
    message_id: str,
    allow_partial: bool = False,
) -> tuple[list[EmailAttachment], bool]:
    attachments: list[EmailAttachment] = []
    request_url: str | None = f"{GRAPH_API_BASE}/me/messages/{quote(message_id, safe='')}/attachments"
    request_params: dict[str, Any] | None = {"$select": "id,name,contentType,size,isInline"}
    page_count = 0
    raw_next_link: object = None
    try:
        while request_url and page_count < _MAX_ATTACHMENT_PAGES:
            payload = await _get_json(client, request_url, access_token=access_token, params=request_params)
            page_count += 1
            for item in payload.get("value") or []:
                if not isinstance(item, dict):
                    continue
                name = item.get("name")
                if not isinstance(name, str) or not name:
                    continue
                size = item.get("size")
                attachment_id = item.get("id")
                content_type = item.get("contentType")
                attachments.append(
                    EmailAttachment(
                        name=name,
                        mime_type=content_type if isinstance(content_type, str) else None,
                        size=size if isinstance(size, int) else None,
                        attachment_id=attachment_id if isinstance(attachment_id, str) else None,
                        is_inline=bool(item.get("isInline")),
                    )
                )
            raw_next_link = payload.get("@odata.nextLink")
            request_url = _validated_next_link(raw_next_link)
            request_params = None
    except OutlookAPIError as exc:
        if exc.code == "reconnect_required" or not allow_partial:
            raise
        LOG.warning("Failed to fetch Outlook message attachments", status=exc.status, code=exc.code)
        return attachments, True
    # A page cap or a rejected continuation both leave attachments unlisted.
    return attachments, bool(raw_next_link)


async def _attachments(
    client: httpx.AsyncClient,
    *,
    access_token: str,
    message_id: str,
    raise_errors: bool = False,
) -> list[EmailAttachment]:
    attachments, incomplete = await list_attachment_metadata(
        client, access_token=access_token, message_id=message_id, allow_partial=not raise_errors
    )
    if incomplete and raise_errors:
        raise OutlookAPIError(
            status=413,
            code="attachment_list_truncated",
            message="Not every attachment on the message could be listed for download",
        )
    return attachments


def _message_headers(message: dict[str, Any]) -> list[tuple[str, str]]:
    return [
        (header["name"], header["value"] if isinstance(header.get("value"), str) else "")
        for header in message.get("internetMessageHeaders") or []
        if isinstance(header, dict) and isinstance(header.get("name"), str)
    ]


def _message_from_graph(
    message: dict[str, Any],
    attachments: list[EmailAttachment],
    *,
    include_body: bool,
) -> EmailMessage | None:
    message_id = message.get("id")
    if not isinstance(message_id, str):
        return None
    from_email, from_name = _email_address(message.get("from") if isinstance(message.get("from"), dict) else None)
    body_text = ""
    body_html = None
    raw_body = message.get("body")
    body = raw_body if include_body and isinstance(raw_body, dict) else {}
    body_content = body.get("content")
    if isinstance(body_content, str):
        if str(body.get("contentType") or "").lower() == "html":
            body_html = body_content
        else:
            body_text = body_content
    return EmailMessage(
        id=message_id,
        thread_id=message.get("conversationId") if isinstance(message.get("conversationId"), str) else None,
        subject=message.get("subject") if isinstance(message.get("subject"), str) else "",
        from_email=from_email,
        from_name=from_name,
        to=_recipient_addresses(message.get("toRecipients") if isinstance(message.get("toRecipients"), list) else []),
        cc=_recipient_addresses(message.get("ccRecipients") if isinstance(message.get("ccRecipients"), list) else []),
        date=message.get("receivedDateTime") if isinstance(message.get("receivedDateTime"), str) else None,
        snippet=message.get("bodyPreview") if isinstance(message.get("bodyPreview"), str) else "",
        body_text=body_text,
        body_html=body_html,
        has_attachments=bool(message.get("hasAttachments")),
        attachments=attachments,
        is_read=bool(message.get("isRead", True)),
        categories=[c for c in message.get("categories") or [] if isinstance(c, str)],
        parent_folder_id=message.get("parentFolderId"),
        web_link=message.get("webLink") if isinstance(message.get("webLink"), str) else None,
    )


def _filter_expression(
    sender: str | None,
    newer_than_days: int | None,
    *,
    unread_only: bool = False,
    received_after: datetime | None = None,
) -> str | None:
    cutoff = received_after
    if newer_than_days is not None:
        days_cutoff = datetime.now(UTC) - timedelta(days=max(0, newer_than_days))
        cutoff = days_cutoff if cutoff is None else max(_as_utc(cutoff), days_cutoff)
    filters: list[str] = []
    if sender:
        filters.append(f"from/emailAddress/address eq '{_escape_odata_string(sender)}'")
    if unread_only:
        filters.append("isRead eq false")
    if not filters and cutoff is None:
        return None
    # Graph refuses $orderby receivedDateTime unless receivedDateTime leads $filter (InefficientFilter).
    lower_bound = _graph_datetime_parameter(cutoff) if cutoff is not None else _PERMISSIVE_RECEIVED_DATETIME_LOWER_BOUND
    return " and ".join([f"receivedDateTime ge {lower_bound}", *filters])


def _has_category(message: dict[str, Any], category: str | None) -> bool:
    if not category:
        return False
    raw_categories = message.get("categories")
    categories = raw_categories if isinstance(raw_categories, list) else []
    wanted = category.strip().casefold()
    return any(isinstance(item, str) and item.casefold() == wanted for item in categories)


def _subject_matches(message: dict[str, Any], subject_filter: str | None) -> bool:
    if not subject_filter:
        return True
    raw_subject = message.get("subject")
    item_subject = raw_subject if isinstance(raw_subject, str) else ""
    return subject_filter in item_subject.lower()


def _message_fields(include_body: bool, *, include_headers: bool = False) -> str:
    select_fields = [
        "id",
        "conversationId",
        "subject",
        "from",
        "toRecipients",
        "ccRecipients",
        "receivedDateTime",
        "bodyPreview",
        "hasAttachments",
        "isRead",
        "webLink",
        "categories",
        "parentFolderId",
    ]
    if include_body:
        select_fields.append("body")
    if include_headers:
        select_fields.append("internetMessageHeaders")
    return ",".join(select_fields)


async def get_message(
    *,
    access_token: str,
    message_id: str,
    include_body: bool,
    include_attachments: bool,
    source_folder: str | None = None,
    source_folder_id: str | None = None,
    include_headers: bool = False,
    client: httpx.AsyncClient | None = None,
) -> EmailMessage | None:
    """None if the email is not in the folder named `source_folder` or, without a name, in `source_folder_id`."""
    async with nullcontext(client) if client is not None else mailbox_client(headers=IMMUTABLE_ID_HEADERS) as http:
        folder_id = (
            await resolve_folder_id(http, access_token, source_folder, skip_deleted=True)
            if source_folder
            else source_folder_id
        )
        if folder_id is not None and folder_id in _WELL_KNOWN_FOLDERS:
            well_known = folder_id
            folder_id = await well_known_folder_id(http, access_token, well_known)
            if not folder_id:
                raise _folder_not_found(source_folder or well_known)
        try:
            raw = await _get_json(
                http,
                f"{GRAPH_API_BASE}/me/messages/{quote(message_id, safe='')}",
                access_token=access_token,
                params={"$select": _message_fields(include_body, include_headers=include_headers)},
            )
            if folder_id is not None:
                if raw.get("parentFolderId") != folder_id:
                    return None
                # A folder that a person deleted keeps its ID and its emails inside Deleted Items.
                if folder_id == source_folder_id:
                    await verified_folder_id(http, access_token, "", folder_id)
            attachments = (
                await _attachments(http, access_token=access_token, message_id=message_id, raise_errors=True)
                if include_attachments and raw.get("hasAttachments")
                else []
            )
        except OutlookAPIError as exc:
            if exc.code == "folder_not_allowed":
                raise _folder_not_found(
                    "the folder where the trigger found this email was deleted, or moved into a folder such as Junk Email."
                ) from None
            if exc.status == 404:
                return None
            raise
        message = _message_from_graph(raw, attachments, include_body=include_body)
        if message is not None and include_headers:
            message.headers = _message_headers(raw)
        return message


def _rows(page: dict[str, Any]) -> list[dict[str, Any]]:
    rows = page.get("value")
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise _malformed("list of emails")
    return rows


def _malformed(answer: str) -> OutlookAPIError:
    return OutlookAPIError(
        status=502, code="malformed_response", message=f"Microsoft Graph returned a malformed {answer}."
    )


async def _message_rows(
    client: httpx.AsyncClient, access_token: str, url: str, params: dict[str, object]
) -> AsyncIterator[dict[str, Any]]:
    page = await _get_json(client, url, access_token=access_token, params=params)
    while True:
        for row in _rows(page):
            yield row
        link = _validated_next_link(page.get("@odata.nextLink"))
        if link is None:
            return
        page = await _get_json(client, link, access_token=access_token)


async def folder_messages(
    client: httpx.AsyncClient,
    *,
    access_token: str,
    folder: str,
    received_after: datetime,
    received_before: datetime | None = None,
) -> AsyncIterator[EmailMessage]:
    folder_id = await resolve_folder_id(client, access_token, folder)
    url = f"{GRAPH_API_BASE}/me/mailFolders/{quote(folder_id, safe='')}/messages"
    query = f"receivedDateTime ge {_graph_datetime_parameter(received_after.replace(microsecond=0))}"
    if received_before is not None:
        upper = _as_utc(received_before)
        if upper.microsecond:
            upper = upper.replace(microsecond=0) + timedelta(seconds=1)
        query += f" and receivedDateTime lt {_graph_datetime_parameter(upper)}"
    params = {
        "$filter": query,
        "$orderby": "receivedDateTime desc",
        "$select": _message_fields(False),
        "$top": 100,
    }
    async for row in _message_rows(client, access_token, url, params):
        if message := _message_from_graph(row, [], include_body=False):
            yield message


async def marked_messages(
    client: httpx.AsyncClient,
    *,
    access_token: str,
    property_id: str,
    received_after: datetime,
    value: str | None = None,
) -> list[EmailMessage]:
    since = _graph_datetime_parameter(received_after.replace(microsecond=0))
    comparison = "ne null" if value is None else f"eq '{_escape_odata_string(value)}'"
    params = {
        "$filter": (
            f"receivedDateTime ge {since} and singleValueExtendedProperties/Any("
            f"ep: ep/id eq '{_escape_odata_string(property_id)}' and ep/value {comparison})"
        ),
        "$select": _message_fields(False),
        "$top": 100,
    }
    return [
        message
        async for row in _message_rows(client, access_token, f"{GRAPH_API_BASE}/me/messages", params)
        if (message := _message_from_graph(row, [], include_body=False)) is not None
    ]


async def unmarked_message_folder_id(
    client: httpx.AsyncClient, *, access_token: str, message_id: str, property_id: str
) -> str | None:
    """None if the email carries the property."""
    raw = await _get_json(
        client,
        f"{GRAPH_API_BASE}/me/messages/{quote(message_id, safe='')}",
        access_token=access_token,
        params={
            "$select": "parentFolderId",
            "$expand": f"singleValueExtendedProperties($filter=id eq '{_escape_odata_string(property_id)}')",
        },
    )
    return None if raw.get("singleValueExtendedProperties") else raw.get("parentFolderId")


async def list_folder_messages(
    *,
    access_token: str,
    folder: str = "inbox",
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
    client: httpx.AsyncClient | None = None,
) -> list[EmailMessage]:
    async def _list(client_: httpx.AsyncClient, widen: bool) -> list[EmailMessage]:
        folder_id = await resolve_folder_id(client_, access_token, folder)
        max_results_clamped = _clamp_max_results(max_results)
        params: dict[str, Any] = {
            "$top": min(100, max_results_clamped + len(exclude_ids)) if widen else max_results_clamped,
            "$orderby": "receivedDateTime desc",
            "$select": _message_fields(include_body),
        }
        filter_expression = _filter_expression(
            sender, newer_than_days, unread_only=unread_only, received_after=received_after
        )
        if filter_expression:
            params["$filter"] = filter_expression
        subject_filter = subject.lower() if subject else None
        messages: list[EmailMessage] = []
        page_count = 0
        fetched_count = 0
        request_url: str | None = f"{GRAPH_API_BASE}/me/mailFolders/{quote(folder_id, safe='')}/messages"
        request_params: dict[str, Any] | None = params
        truncated = False
        retained_body_bytes = 0

        async def list_attachments(item: dict[str, Any]) -> tuple[list[EmailAttachment], str | None]:
            if not (include_body or include_attachments) or not item.get("hasAttachments"):
                return [], None
            try:
                return await _attachments(
                    client_, access_token=access_token, message_id=item["id"], raise_errors=include_attachments
                ), None
            except OutlookAPIError as exc:
                if exc.code == "reconnect_required":
                    raise
                # Recorded rather than raised: only a message that later matches should fail the block.
                return [], exc.code or "attachment_list_failed"

        while request_url and len(messages) < max_results_clamped:
            payload = await _get_json(client_, request_url, access_token=access_token, params=request_params)
            page_count += 1
            raw_items = payload.get("value")
            items = raw_items if isinstance(raw_items, list) else []
            selected: list[dict[str, Any]] = []
            for item in items:
                if fetched_count >= _MAX_SUBJECT_FILTER_FETCHED:
                    truncated = True
                    break
                fetched_count += 1
                if (
                    not isinstance(item, dict)
                    or not isinstance(item.get("id"), str)
                    or item["id"] in exclude_ids
                    or not _subject_matches(item, subject_filter)
                    or _has_category(item, skip_label)
                ):
                    continue
                selected.append(item)
                if len(messages) + len(selected) >= max_results_clamped:
                    break
            listed = await run_side_by_side(list_attachments, selected, at_once=_READS_AT_ONCE)
            for item, (item_attachments, attachment_list_error) in zip(selected, listed):
                message = _message_from_graph(item, item_attachments, include_body=include_body)
                if message:
                    retained_body_bytes += body_bytes(message)
                    if retained_body_bytes > EMAIL_MAX_RETAINED_BODY_BYTES:
                        raise OutlookAPIError(
                            status=413,
                            code="inbox_too_large",
                            message="The matching emails are too large to read together; lower max_results or "
                            "narrow the sender, subject or date filters",
                        )
                    message.attachment_list_error = attachment_list_error
                    messages.append(message)
            if not (subject_filter or skip_label or exclude_ids) or len(messages) >= max_results_clamped or truncated:
                break
            if page_count >= _MAX_SUBJECT_FILTER_PAGES:
                truncated = True
                break
            request_url = _validated_next_link(payload.get("@odata.nextLink"))
            request_params = None
        if truncated:
            LOG.debug(
                "Truncated Outlook subject pagination",
                pages=page_count,
                fetched=fetched_count,
                max_pages=_MAX_SUBJECT_FILTER_PAGES,
                max_fetched=_MAX_SUBJECT_FILTER_FETCHED,
            )
        return messages

    async def _read(client_: httpx.AsyncClient) -> list[EmailMessage]:
        if exclude_ids:
            try:
                return await _list(client_, widen=True)
            except OutlookAPIError as exc:
                # A page widened by judged emails can pass the response cap when bodies are large.
                if exc.code != "response_too_large":
                    raise
        return await _list(client_, widen=False)

    if client is None:
        async with httpx.AsyncClient(timeout=20.0) as owned_client:
            return await _read(owned_client)
    return await _read(client)


_NEW_MESSAGE_FIELDS = "id,from,receivedDateTime,isDraft,internetMessageId,internetMessageHeaders"
_NEW_MESSAGE_METADATA_FIELDS = (
    f"{_NEW_MESSAGE_FIELDS},conversationId,toRecipients,subject,bodyPreview,hasAttachments,isRead,categories"
)


def _delta_link(value: object) -> str:
    link = _validated_next_link(value)
    if link is None:
        raise ValueError("invalid_delta_link")
    return link


async def check_folder(client: httpx.AsyncClient, *, access_token: str, folder_id: str) -> None:
    """Raises if the folder cannot be read. Unlike a listing, this is quick however many emails the folder holds."""
    url = f"{GRAPH_API_BASE}/me/mailFolders/{quote(folder_id, safe='')}"
    await _get_json(client, url, access_token=access_token, params={"$select": "id"})


async def list_new_messages(
    client: httpx.AsyncClient,
    *,
    access_token: str,
    folder_id: str,
    received_since: datetime,
    link: str | None = None,
) -> NewMessagesPage | None:
    """One page of the emails that came into a folder, or None if Graph no longer accepts the link."""
    if link:
        url, params = _delta_link(link), None
    else:
        url = f"{GRAPH_API_BASE}/me/mailFolders/{quote(folder_id, safe='')}/messages/delta"
        params = {
            "changeType": "created",
            "$select": "id,receivedDateTime",
            "$filter": f"receivedDateTime ge {_graph_datetime_parameter(received_since.replace(microsecond=0))}",
        }
    try:
        page = await _get_json(client, url, access_token=access_token, params=params, prefer=("odata.maxpagesize=100",))
    except OutlookAPIError as exc:
        if link and (exc.status == 410 or (exc.code or "").casefold() == "syncstatenotfound"):
            return None
        raise
    messages = []
    for row in page["value"]:
        if not isinstance(row, dict) or "@removed" in row:
            continue
        message_id = row.get("id")
        if isinstance(message_id, str) and message_id:
            messages.append((message_id, _graph_datetime(row.get("receivedDateTime"))))
    is_last = "@odata.nextLink" not in page
    return NewMessagesPage(
        messages=messages,
        row_count=len(page["value"]),
        link=_delta_link(page.get("@odata.deltaLink" if is_last else "@odata.nextLink")),
        is_last=is_last,
    )


async def get_new_message(
    client: httpx.AsyncClient,
    *,
    access_token: str,
    message_id: str,
    include_metadata: bool,
    property_id: str | None = None,
) -> NewMessage | None:
    """What decides whether an email is new and who sent it, or None if Graph's answer is malformed."""
    params = {"$select": _NEW_MESSAGE_METADATA_FIELDS if include_metadata else _NEW_MESSAGE_FIELDS}
    if property_id is not None:
        params["$expand"] = f"singleValueExtendedProperties($filter=id eq '{_escape_odata_string(property_id)}')"
    raw = await _get_json(
        client,
        f"{GRAPH_API_BASE}/me/messages/{quote(message_id, safe='')}",
        access_token=access_token,
        params=params,
    )
    if not isinstance(raw, dict) or not isinstance(raw.get("id"), str) or not raw["id"]:
        return None
    metadata = None
    if include_metadata:
        try:
            metadata = _message_from_graph(raw, [], include_body=False)
        except Exception:  # noqa: BLE001 - malformed provider metadata must not block the mailbox.
            return None
    sender, _ = _email_address(raw.get("from"))
    internet_message_id = raw.get("internetMessageId")
    property_value = None
    if property_id is not None:
        for prop in raw.get("singleValueExtendedProperties") or []:
            if isinstance(prop, dict) and str(prop.get("id")).casefold() == property_id.casefold():
                property_value = prop.get("value")
                break
    return NewMessage(
        id=raw["id"],
        received_at=_graph_datetime(raw.get("receivedDateTime")),
        is_draft=bool(raw.get("isDraft")),
        sender=sender,
        internet_message_id=internet_message_id if isinstance(internet_message_id, str) else None,
        header_names=frozenset(
            str(header.get("name")).casefold()
            for header in raw.get("internetMessageHeaders") or []
            if isinstance(header, dict)
        ),
        metadata=metadata,
        property_value=property_value if isinstance(property_value, str) else None,
    )


async def _has_sent_message(
    client: httpx.AsyncClient, access_token: str, field: Literal["conversationId", "internetMessageId"], value: str
) -> bool:
    page = await _get_json(
        client,
        f"{GRAPH_API_BASE}/me/mailFolders/sentitems/messages",
        access_token=access_token,
        params={"$filter": f"{field} eq '{_escape_odata_string(value)}'", "$select": "id", "$top": 1},
    )
    return bool(_rows(page))


async def has_sent_copy(client: httpx.AsyncClient, *, access_token: str, internet_message_id: str) -> bool:
    return await _has_sent_message(client, access_token, "internetMessageId", internet_message_id)


def authentication_results(message: EmailMessage) -> list[list[str]]:
    """The verdicts of the mailbox's own provider. Microsoft puts its header on top, names no server in it and
    starts it with the SPF result. Any other header came with the email."""
    top = next((value for name, value in message.headers if name.casefold() == "authentication-results"), "")
    checks = authentication_checks(top)
    return checks if checks and checks[0] and checks[0][0].startswith("spf=") else []


def _is_colleague(message: EmailMessage, domain: str) -> bool:
    if any(name.casefold() == "list-id" for name, _ in message.headers):
        return False
    auth_as = next(
        (value for name, value in message.headers if name.casefold() == "x-ms-exchange-organization-authas"), ""
    )
    return auth_as.strip().casefold() == "internal" or any(
        fields[:1] == ["dmarc=pass"] and f"header.from={domain}" in fields for fields in authentication_results(message)
    )


def sender_for_lookup(message: EmailMessage) -> tuple[str | None, str | None]:
    """The address to search for in Sent Items and the domain eligible for the colleague check."""
    address = sender_address(message)
    if not address or not _SAFE_EMAIL_IDENTIFIER.fullmatch(address) or "*" in address or "?" in address:
        return None, None
    address = address.casefold()
    domain = address.rpartition("@")[2]
    if domain in PUBLIC_MAIL_DOMAINS or domain.partition(".")[0] in {"outlook", "hotmail", "live"}:
        return address, None
    return address, domain


async def known_sender(
    client: httpx.AsyncClient, *, access_token: str, message: EmailMessage, own_addresses: set[str]
) -> KnownSender | None:
    address, domain = sender_for_lookup(message)
    if not address:
        return KnownSender.no_address
    if domain and any(own.casefold().endswith(f"@{domain}") for own in own_addresses):
        raw = await _get_json(
            client,
            f"{GRAPH_API_BASE}/me/messages/{quote(message.id, safe='')}",
            access_token=access_token,
            params={"$select": "id,internetMessageHeaders"},
        )
        if _is_colleague(EmailMessage(id=message.id, headers=_message_headers(raw)), domain):
            return KnownSender.colleague

    url = f"{GRAPH_API_BASE}/me/mailFolders/sentitems/messages"
    params = {
        "$search": f'"recipients:{address}"',
        "$select": "toRecipients,ccRecipients,bccRecipients",
        "$top": 100,
    }
    # The URL contains the sender's address.
    async with mail_client(client, timeout_seconds=None) as http:
        async for row in _message_rows(http, access_token, url, params):
            recipients = _message_recipient_addresses(row)
            if not recipients:
                raise _malformed("sent email")
            if address in recipients:
                return KnownSender.written_to
    if message.thread_id and await _has_sent_message(client, access_token, "conversationId", message.thread_id):
        return KnownSender.written_in_thread
    return None


async def get_message_body(client: httpx.AsyncClient, *, access_token: str, message_id: str) -> tuple[str, str] | None:
    """The body and its content type, as plain text where Graph can convert it. None if Graph's answer has no body."""
    raw = await _get_json(
        client,
        f"{GRAPH_API_BASE}/me/messages/{quote(message_id, safe='')}",
        access_token=access_token,
        params={"$select": "body"},
        prefer=('outlook.body-content-type="text"',),
    )
    body = raw.get("body")
    if not isinstance(body, dict) or not isinstance(content := body.get("content"), str):
        return None
    return content, str(body.get("contentType")).casefold()


_ADDRESSED_FIELDS = "id,parentFolderId,isDraft,receivedDateTime,toRecipients,ccRecipients"
_LIST_UNSUBSCRIBE_PROPERTY = "String 0x1045"
_GRAPH_SEARCH_LIMIT = 1000


def _addressed_next_page(link: str, search: str) -> bool:
    parsed = urlparse(link)
    params = parse_qs(parsed.query, keep_blank_values=True)
    return (
        link.partition("?")[0] == f"{GRAPH_API_BASE}/me/messages"
        and params.get("$search") == [search]
        and params.get("$select") == [_ADDRESSED_FIELDS]
        and params.keys() <= {"$search", "$select", "$top", "$skip", "$skiptoken"}
    )


async def _read_addressed_message(
    client: httpx.AsyncClient, access_token: str, message_id: str, received: datetime
) -> AddressedMessage:
    message = await _get_json(
        client,
        f"{GRAPH_API_BASE}/me/messages/{quote(message_id, safe='')}",
        access_token=access_token,
        params={
            "$select": "subject,body",
            "$expand": f"singleValueExtendedProperties($filter=id eq '{_LIST_UNSUBSCRIBE_PROPERTY}')",
        },
        prefer=('IdType="ImmutableId"', 'outlook.body-content-type="html"'),
    )
    body = message["body"]
    text = body["content"]
    if body["contentType"].casefold() == "html":
        text = addressed_body_text(text, "text/html")
    return AddressedMessage(
        id=message_id,
        received_at=received,
        subject=message.get("subject") or "",
        text=text,
        has_list_unsubscribe=any(
            prop.get("id", "").casefold() == _LIST_UNSUBSCRIBE_PROPERTY.casefold()
            for prop in message.get("singleValueExtendedProperties", [])
        ),
    )


async def list_messages_to_address(
    *,
    access_token: str,
    address: str,
    start: datetime,
    end: datetime | None = None,
    limit: int = 100,
    client: httpx.AsyncClient | None = None,
) -> AddressedMail:
    address = address.strip(" \t\r\n")
    start = _as_utc(start)
    end = _as_utc(end) if end else None
    if (
        not _SAFE_EMAIL_IDENTIFIER.fullmatch(address)
        or "*" in address
        or "?" in address
        or limit < 1
        or (end and end <= start)
    ):
        return AddressedMail(incomplete=True)
    address = address.lower()
    search = f"recipients:{address} AND received>={start.date()}"
    if end:
        search += f" AND received<={end.date()}"
    search = f'"{search}"'
    result = AddressedMail()

    async def search_pages(http: httpx.AsyncClient) -> None:
        excluded, resolved = await _load_excluded_folder_ids(http, access_token, log_otp_failures=False)
        if not resolved:
            result.incomplete = True
            return
        url = f"{GRAPH_API_BASE}/me/messages"
        params: dict[str, Any] | None = {"$search": search, "$select": _ADDRESSED_FIELDS, "$top": min(100, limit)}
        pages: set[str] = set()
        seen: set[str] = set()
        scanned = 0
        while True:
            page = await _get_json(
                http, url, access_token=access_token, params=params, prefer=('IdType="ImmutableId"',)
            )
            for item in page["value"]:
                if scanned >= limit:
                    result.incomplete = True
                    return
                scanned += 1
                folder_id = item.get("parentFolderId")
                message_id = item.get("id")
                received = _graph_datetime(item.get("receivedDateTime"))
                if (
                    not isinstance(message_id, str)
                    or not message_id
                    or not isinstance(folder_id, str)
                    or not folder_id
                    or not isinstance(item.get("isDraft"), bool)
                    or received is None
                ):
                    result.incomplete = True
                    continue
                if item["isDraft"] or folder_id in excluded or message_id in seen:
                    continue
                if received < start or (end and received >= end):
                    continue
                seen.add(message_id)
                recipients = {
                    _email_address(recipient)[0].strip(" \t\r\n")
                    for field in ("toRecipients", "ccRecipients")
                    for recipient in item.get(field, [])
                }
                if "" in recipients:
                    result.incomplete = True
                if not any(recipient.isascii() and recipient.lower() == address for recipient in recipients):
                    continue
                with result.capture_failure():
                    result.add(await _read_addressed_message(http, access_token, message_id, received))
                    if result.over_budget:
                        return
            link = page.get("@odata.nextLink")
            if scanned >= _GRAPH_SEARCH_LIMIT:
                result.incomplete = True
                return
            if not link:
                return
            if scanned >= limit or link in pages or len(pages) >= limit or not _addressed_next_page(link, search):
                result.incomplete = True
                return
            pages.add(link)
            url, params = link, None

    with result.capture_failure():
        async with mail_client(client) as http:
            await search_pages(http)
    result.messages.sort(key=lambda message: message.received_at, reverse=True)
    LOG.info("Searched Outlook for addressed messages", messages=len(result.messages))
    return result

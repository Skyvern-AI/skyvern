import asyncio
import re
from collections.abc import Collection
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import httpx
import structlog

from skyvern.services.email import gmail_client
from skyvern.services.email.gmail_client import _as_utc, _internal_date, _newer_than_query
from skyvern.utils.email_validation import SAFE_EMAIL_ADDRESS_PATTERN

GMAIL_API_BASE = gmail_client.GMAIL_API_BASE
GmailAPIError = gmail_client.GmailAPIError
LOG = structlog.get_logger()

_OTP_QUERY_TERMS = (
    '(verification OR verify OR code OR passcode OR otp OR 2fa OR one-time OR password OR "sign in" OR "sign-in" '
    'OR signin OR "log in" OR "log-in" OR login OR "magic link" OR "access link")'
)
# Plus addresses usually serve one site, so broader terms are less likely to match unrelated mail.
_PLUS_ADDRESS_OTP_QUERY_TERMS = _OTP_QUERY_TERMS[:-1] + " OR activate OR activation OR confirm OR confirmation)"
_SAFE_EMAIL_QUERY_IDENTIFIER = SAFE_EMAIL_ADDRESS_PATTERN
_GOOGLE_AUTHSERV_ID = "mx.google.com"
_AUTH_RESULTS_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*"')
_AUTH_RESULTS_COMMENT = re.compile(r"\([^()]*\)")
# Each capture is the whole first domain token, and _is_within_site refuses a token with any other character:
# a check that read only the token's start would take "site.example_x.attacker.test" for "site.example".
_DKIM_PASS_DOMAIN = re.compile(r"\s*dkim\s*=\s*pass\b.*?\bheader\.(?:d=|i=[^@\s;]*@)(\S*)", re.IGNORECASE | re.DOTALL)
_DMARC_PASS_DOMAIN = re.compile(r"\s*dmarc\s*=\s*pass\b.*?\bheader\.from=(\S*)", re.IGNORECASE | re.DOTALL)
_DOMAIN_NAME = re.compile(r"[a-z0-9.-]+", re.IGNORECASE)
# One Gmail call can retry for about a minute, so a slow Spam search must not hold Inbox results past a caller's wait.
_SPAM_SEARCH_TIMEOUT_SECONDS = 10
_MAX_EXTERNALIZED_TEXT_PART_FETCHES = 4
_MAX_EXTERNALIZED_TEXT_PART_BYTES = 256 * 1024
_decode = gmail_client.decode
_get_json = gmail_client.get_json
_payload_text = gmail_client.payload_text


@dataclass(frozen=True)
class GmailMessageCandidate:
    message_id: str
    content: str
    internal_date: datetime | None = None
    hydration_failed: bool = False


@dataclass
class GmailOTPSearchCounts:
    """What one search listed. Counts only: a Spam message that fails the sender check is counted, never read."""

    inbox_listed: int = 0
    spam_listed: int = 0
    sender_check_passed: int = 0


@dataclass(frozen=True)
class _BodyExtraction:
    texts: tuple[str, ...]
    externalized_parts_fetched: int
    externalized_parts_failed: int
    externalized_parts_skipped: int


async def fetch_profile_email(
    *,
    access_token: str,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    async def _fetch(client_: httpx.AsyncClient) -> str | None:
        payload = await _get_json(
            client_,
            f"{GMAIL_API_BASE}/users/me/profile",
            access_token=access_token,
        )
        if not isinstance(payload, dict):
            return None
        value = payload.get("emailAddress")
        if not isinstance(value, str):
            return None
        candidate = value.strip()
        return candidate if _SAFE_EMAIL_QUERY_IDENTIFIER.fullmatch(candidate) else None

    try:
        if client is not None:
            return await _fetch(client)
        async with httpx.AsyncClient(timeout=20.0) as owned_client:
            return await _fetch(owned_client)
    except (GmailAPIError, ValueError) as exc:
        log_fields: dict[str, str | int | None] = {"exception_type": type(exc).__name__}
        if isinstance(exc, GmailAPIError):
            log_fields.update(status=exc.status, code=exc.code)
        LOG.warning("Failed to fetch Gmail profile email", **log_fields)
        return None


def _is_plus_address(identifier: str) -> bool:
    return "+" in identifier.strip().split("@", 1)[0]


def _build_query(totp_identifier: str, *, created_after: datetime | None = None) -> str | None:
    identifier = totp_identifier.strip()
    if not _SAFE_EMAIL_QUERY_IDENTIFIER.fullmatch(identifier):
        return None
    quoted = '"' + identifier.replace("\\", "\\\\").replace('"', '\\"') + '"'
    terms = _PLUS_ADDRESS_OTP_QUERY_TERMS if _is_plus_address(identifier) else _OTP_QUERY_TERMS
    return f"{_newer_than_query(created_after)} {terms} (to:{quoted} OR deliveredto:{quoted})"


def _is_within_site(domain: str, site: str) -> bool:
    if not _DOMAIN_NAME.fullmatch(domain):
        return False
    host, site = domain.casefold().rstrip("."), site.casefold()
    return host == site or host.endswith("." + site)


def _google_sender_check_names_site(headers: list[Any], site: str) -> bool:
    """Whether the topmost Authentication-Results header is Gmail's own and shows a DKIM pass and a DMARC pass for
    ``site``, a registrable domain. Only the topmost header counts: a lower one can come from the sender."""
    value = next(
        (
            header.get("value")
            for header in headers
            if isinstance(header, dict) and str(header.get("name", "")).casefold() == "authentication-results"
        ),
        None,
    )
    # A backslash escape can hide a quote or a parenthesis from the stripping below, so the check refuses it.
    if not isinstance(value, str) or "\\" in value:
        return False
    # Quoted strings go first: a quoted sender address can hold ";", "(" or "=" and must not shape the results.
    text = _AUTH_RESULTS_QUOTED.sub('""', value)
    while (stripped := _AUTH_RESULTS_COMMENT.sub(" ", text)) != text:
        text = stripped
    if any(char in text.replace('""', "") for char in '"()'):
        return False
    authserv_id, *results = text.split(";")
    if authserv_id.strip().casefold() != _GOOGLE_AUTHSERV_ID:
        return False
    return all(
        any(
            (match := pattern.match(result)) is not None and _is_within_site(match.group(1), site) for result in results
        )
        for pattern in (_DKIM_PASS_DOMAIN, _DMARC_PASS_DOMAIN)
    )


def _externalized_text_parts(payload: dict[str, Any]) -> list[tuple[str, int | None, str]]:
    externalized_parts: list[tuple[str, int | None, str]] = []
    raw_body = payload.get("body")
    body = raw_body if isinstance(raw_body, dict) else {}
    mime_type = str(payload.get("mimeType") or "").lower()
    attachment_id = body.get("attachmentId")
    if (
        mime_type in {"text/plain", "text/html"}
        and not payload.get("filename")
        and not body.get("data")
        and isinstance(attachment_id, str)
        and attachment_id
    ):
        size = body.get("size")
        externalized_parts.append((attachment_id, size if isinstance(size, int) else None, mime_type))
    for part in payload.get("parts") or []:
        if isinstance(part, dict):
            externalized_parts.extend(_externalized_text_parts(part))
    return externalized_parts


async def _extract_otp_body_texts(
    client: httpx.AsyncClient,
    *,
    access_token: str,
    message_id: str,
    payload: dict[str, Any],
) -> _BodyExtraction:
    texts = list(_payload_text(payload))
    fetched = 0
    failed = 0
    skipped = 0
    attempts = 0
    # Shared per-message budget so the assembled content stays bounded for the parse prompt.
    remaining = _MAX_EXTERNALIZED_TEXT_PART_BYTES
    for attachment_id, size, mime_type in _externalized_text_parts(payload):
        if size is not None and size > remaining:
            skipped += 1
            continue
        if attempts >= _MAX_EXTERNALIZED_TEXT_PART_FETCHES:
            skipped += 1
            continue
        attempts += 1
        try:
            body = await _get_json(
                client,
                (
                    f"{GMAIL_API_BASE}/users/me/messages/{quote(message_id, safe='')}/attachments/"
                    f"{quote(attachment_id, safe='')}"
                ),
                access_token=access_token,
            )
        except (GmailAPIError, ValueError) as exc:
            if isinstance(exc, GmailAPIError) and exc.code == "reconnect_required":
                raise
            log_fields: dict[str, str | int | None] = {
                "message_id": message_id,
                "exception_type": type(exc).__name__,
            }
            if isinstance(exc, GmailAPIError):
                log_fields.update(status=exc.status, code=exc.code)
            LOG.warning("Failed to fetch externalized Gmail OTP body part", **log_fields)
            failed += 1
            continue
        if not isinstance(body, dict):
            LOG.warning("Malformed externalized Gmail OTP body part", message_id=message_id)
            failed += 1
            continue
        data = body.get("data")
        response_size = body.get("size")
        if isinstance(response_size, int) and response_size > remaining:
            LOG.warning("Rejected oversized externalized Gmail OTP body part", message_id=message_id)
            failed += 1
            continue
        if not isinstance(data, str) or not data:
            LOG.warning("Malformed externalized Gmail OTP body part", message_id=message_id)
            failed += 1
            continue
        if len(data) > 4 * ((remaining + 2) // 3):
            LOG.warning("Rejected oversized externalized Gmail OTP body data", message_id=message_id)
            failed += 1
            continue
        decoded = _decode(data)
        if not decoded:
            failed += 1
            continue
        texts.append(gmail_client.body_text(decoded, mime_type))
        fetched += 1
        remaining -= len(decoded)
    return _BodyExtraction(
        texts=tuple(texts),
        externalized_parts_fetched=fetched,
        externalized_parts_failed=failed,
        externalized_parts_skipped=skipped,
    )


def _candidate(
    message: dict[str, Any], body_texts: tuple[str, ...], *, hydration_failed: bool = False
) -> GmailMessageCandidate | None:
    message_id = message.get("id")
    if not isinstance(message_id, str):
        return None
    raw_payload = message.get("payload")
    payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
    headers = {
        h["name"].lower(): h["value"]
        for h in payload.get("headers") or []
        if isinstance(h, dict) and isinstance(h.get("name"), str) and isinstance(h.get("value"), str)
    }
    snippet = message.get("snippet") if isinstance(message.get("snippet"), str) else None
    content = "\n".join(
        part
        for part in [
            f"Subject: {headers['subject']}" if headers.get("subject") else "",
            f"Snippet: {snippet}" if snippet else "",
            "\n".join(body_texts),
        ]
        if part
    ).strip()
    return (
        GmailMessageCandidate(
            message_id=message_id,
            content=content,
            internal_date=_internal_date(message),
            hydration_failed=hydration_failed,
        )
        if content
        else None
    )


async def search_recent_otp_messages(
    *,
    access_token: str,
    totp_identifier: str,
    created_after: datetime | None = None,
    max_results: int = 10,
    client: httpx.AsyncClient | None = None,
    excluded_message_ids: Collection[str] | None = None,
    spam_sender_site: str | None = None,
    counts: GmailOTPSearchCounts | None = None,
) -> list[GmailMessageCandidate]:
    """With ``spam_sender_site`` (the run's registrable domain), a plus address is also searched in Spam, and a Spam
    message is read only after Google's own sender check names that site. ``counts`` receives what was listed."""
    counts = counts if counts is not None else GmailOTPSearchCounts()
    query = _build_query(totp_identifier, created_after=created_after)
    if query is None:
        return []
    cutoff = _as_utc(created_after) if created_after else None
    excluded_ids = set(excluded_message_ids or ())
    spam_site = spam_sender_site if _is_plus_address(totp_identifier) else None

    async def _get_message(
        client_: httpx.AsyncClient, message_id: str, params: dict[str, str]
    ) -> dict[str, Any] | None:
        """The message, or None when Gmail refuses it as too large."""
        try:
            return await _get_json(
                client_,
                f"{GMAIL_API_BASE}/users/me/messages/{quote(message_id, safe='')}",
                access_token=access_token,
                params=params,
            )
        except GmailAPIError as exc:
            if exc.code != "message_too_large":
                raise
            return None

    async def _sender_check_passes(client_: httpx.AsyncClient, message_id: str, site: str) -> bool | None:
        """None when Gmail refuses the message as too large, so no check ran."""
        message = await _get_message(
            client_, message_id, {"format": "metadata", "metadataHeaders": "Authentication-Results"}
        )
        if message is None:
            return None
        payload = message.get("payload")
        headers = payload.get("headers") if isinstance(payload, dict) else None
        return _google_sender_check_names_site(headers if isinstance(headers, list) else [], site)

    async def _search(client_: httpx.AsyncClient, site: str | None = None) -> list[GmailMessageCandidate]:
        payload = await _get_json(
            client_,
            f"{GMAIL_API_BASE}/users/me/messages",
            access_token=access_token,
            params={
                "q": f"in:spam {query}" if site else query,
                "maxResults": max(1, min(max_results, 20)),
                "includeSpamTrash": "true" if site else "false",
            },
        )
        candidates_: list[GmailMessageCandidate] = []
        for ref in (payload.get("messages") or [])[:max_results]:
            message_id = ref.get("id") if isinstance(ref, dict) else None
            if not isinstance(message_id, str):
                continue
            if message_id in excluded_ids:
                continue
            if site:
                passed = await _sender_check_passes(client_, message_id, site)
                if passed is None:
                    continue
                # Counted after the check returns, so a check that raises or times out is not counted as a refusal.
                counts.spam_listed += 1
                if not passed:
                    continue
                counts.sender_check_passed += 1
            else:
                counts.inbox_listed += 1
            message = await _get_message(client_, message_id, {"format": "full"})
            if message is None:
                continue
            internal_date = _internal_date(message)
            if not internal_date:
                LOG.debug("Skipping Gmail OTP candidate without internalDate", message_id=message_id)
                continue
            if cutoff and internal_date < cutoff:
                continue
            raw_message_payload = message.get("payload")
            message_payload = raw_message_payload if isinstance(raw_message_payload, dict) else {}
            extraction = await _extract_otp_body_texts(
                client_,
                access_token=access_token,
                message_id=message_id,
                payload=message_payload,
            )
            candidate = _candidate(
                message,
                extraction.texts,
                hydration_failed=(
                    extraction.externalized_parts_failed > 0 and extraction.externalized_parts_fetched == 0
                ),
            )
            LOG.info(
                "Fetched Gmail OTP candidate",
                message_id=message_id,
                content_length=len(candidate.content) if candidate else 0,
                body_parts_extracted=len(extraction.texts),
                externalized_parts_fetched=extraction.externalized_parts_fetched,
                externalized_parts_failed=extraction.externalized_parts_failed,
                externalized_parts_skipped=extraction.externalized_parts_skipped,
            )
            if not candidate:
                continue
            candidates_.append(candidate)
        return candidates_

    async with nullcontext(client) if client is not None else httpx.AsyncClient(timeout=20.0) as http_client:
        candidates = await _search(http_client)
        if spam_site:
            try:
                candidates += await asyncio.wait_for(_search(http_client, spam_site), _SPAM_SEARCH_TIMEOUT_SECONDS)
            except GmailAPIError as exc:
                # The Spam search only adds to the Inbox search; its failure must not hide what that found.
                if exc.code == "reconnect_required":
                    raise
                LOG.warning("Gmail Spam search for OTP messages failed", status=exc.status, code=exc.code)
            except (TimeoutError, ValueError) as exc:
                LOG.warning("Gmail Spam search for OTP messages failed", error_type=type(exc).__name__)
        LOG.info(
            "Searched Gmail for OTP messages",
            inbox_messages=counts.inbox_listed,
            spam_searched=spam_site is not None,
            spam_messages=counts.spam_listed,
            sender_check_passed=counts.sender_check_passed,
        )
    return sorted(
        candidates, key=lambda item: item.internal_date or datetime.min.replace(tzinfo=timezone.utc), reverse=True
    )

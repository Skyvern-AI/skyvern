"""Record whether a delivered login code's message names the run's website (SKY-12230). Nothing acts on the result."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Coroutine, Iterable
from dataclasses import dataclass
from itertools import islice
from typing import Literal

import structlog
import tldextract
from playwright.async_api import Page

from skyvern.config import settings
from skyvern.exceptions import InvalidUrl
from skyvern.forge import app
from skyvern.forge.sdk.schemas.email_forwarding import ForwardedMailSender
from skyvern.forge.sdk.schemas.totp_codes import RawTOTPCode, TOTPCode
from skyvern.services.email_forwarding import NormalizedInboundEmail, extract_email_body
from skyvern.utils.contained_effects import contained_effect
from skyvern.utils.url_validators import canonical_navigation_host

LOG = structlog.get_logger()

_DOMAIN_EXTRACT = tldextract.TLDExtract(suffix_list_urls=(), include_psl_private_domains=True)
_HOST_PATTERN = re.compile(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+")
_URL_PATTERN = re.compile(r"""https?://[^\s"'<>)\]}]+""", re.IGNORECASE)
_BODY_FROM_PATTERN = re.compile(r"\bFrom[ \t]*:[^\n@]{0,200}@([A-Za-z0-9.-]+)", re.IGNORECASE)
_HTML_PATTERN = re.compile(r"<(?:html|body|table|div|a\s+href)\b", re.IGNORECASE)
_MAX_MATCHES = 200
_MAX_LOGGED_DOMAINS = 20
_MAX_CODE_ONLY_LENGTH = 10
_TIMEOUT_SECONDS = 10.0
_pending: set[asyncio.Task[None]] = set()

OTPCaller = Literal[
    "agent_step",
    "agent_resend",
    "cached_script",
    "script_ai_input",
    "cua",
    "task_v3",
    "code_block",
    "other",
]


@dataclass(frozen=True)
class SiteComparison:
    result: str
    reason: str | None
    sender_domains: frozenset[str] = frozenset()
    body_from_domains: frozenset[str] = frozenset()
    link_domains: frozenset[str] = frozenset()

    @property
    def sender_and_link_domains(self) -> frozenset[str]:
        return (self.body_from_domains or self.sender_domains) & self.link_domains


def _registrable_domain(host: str | None) -> str | None:
    host = (host or "").rsplit("@", 1)[-1].strip().casefold().rstrip(".")
    return (_DOMAIN_EXTRACT(host).top_domain_under_public_suffix or None) if _HOST_PATTERN.fullmatch(host) else None


def _url_domain(url: str | None) -> str | None:
    try:
        return _registrable_domain(canonical_navigation_host(url)) if url else None
    except InvalidUrl:
        return None


def read_page_url(page: Page | None) -> str | None:
    """Read the page's URL for the record only, so a page that cannot answer never costs the caller its code."""
    with contained_effect("read the page URL for the login code site comparison"):
        return page.url if page is not None else None
    return None


def _domains(values: Iterable[str | None]) -> frozenset[str]:
    return frozenset(value for value in values if value)


def compare_message_site(
    content: str, *, run_domains: frozenset[str], sender: str | None, mailbox_addresses: Iterable[str | None]
) -> SiteComparison:
    """Compare the websites a message names with the run's.

    No site list tells a mail, link-tracking or login provider from the site itself. Instead, another site counts as
    named only when a sender and a link agree on it and no other domain appears; anything less is ``ambiguous``.
    """
    if len(content) > settings.TOTP_RAW_CONTENT_MAX_LENGTH:
        # The cut can fall inside a host, which would then name a different domain.
        content = content[: settings.TOTP_RAW_CONTENT_MAX_LENGTH].rsplit(None, 1)[0]
    urls: Iterable[str] = (match.group().rstrip(".,;:!?") for match in _URL_PATTERN.finditer(content))
    if _HTML_PATTERN.search(content):
        # Raw HTML also holds schema and image addresses, which name no site.
        message = NormalizedInboundEmail(
            recipients=[], sender="", subject="", text="", html=content, external_message_id=None
        )
        content, links = extract_email_body(message)
        urls = [link["url"] for link in links]
    mailboxes = _domains(_registrable_domain(address) for address in mailbox_addresses if address and "@" in address)
    sender_domains = _domains([_registrable_domain(sender)])
    body_from_domains = _domains(
        _registrable_domain(match.group(1)) for match in islice(_BODY_FROM_PATTERN.finditer(content), _MAX_MATCHES)
    )
    link_domains = _domains(_url_domain(url) for url in islice(urls, _MAX_MATCHES))

    # A From line in the body means the header sender only forwarded the message, as does the mailbox's own domain.
    named = ((body_from_domains or sender_domains) - mailboxes) | link_domains
    reason: str | None = None
    if not named:
        result, reason = "no_site", "no_domain"
    elif not run_domains:
        result, reason = "ambiguous", "run_site_unknown"
    elif named & run_domains:
        result = "match"
    elif len(named) > 1:
        result, reason = "ambiguous", "several_domains"
    elif named <= (body_from_domains or sender_domains) and named <= link_domains:
        result = "mismatch"
    else:
        result, reason = "ambiguous", "sender_and_link_do_not_agree"
    return SiteComparison(result, reason, sender_domains, body_from_domains, link_domains)


def _source_label(poll_source: str, row: TOTPCode | RawTOTPCode | None, code_only: bool) -> str:
    """Name the source without logging ``row.source``, which an API caller can set to any text."""
    if row is None:
        return poll_source
    if row.source in ("email_forwarding", "twilio"):
        return row.source
    return "connected_email" if code_only and row.source in ("gmail", "outlook") else "api_push"


async def _record(
    row: TOTPCode | RawTOTPCode | None,
    *,
    code: str,
    poll_source: str,
    otp_caller: OTPCaller,
    start_url: str | None,
    page_url: str | None,
    organization_id: str,
    task_id: str | None,
    workflow_run_id: str | None,
) -> None:
    content = (row.content or "").strip() if row else ""
    code_only = len(content) <= _MAX_CODE_ONLY_LENGTH or content == code
    source = _source_label(poll_source, row, code_only)
    if start_url is None and task_id:
        task = await app.DATABASE.tasks.get_task(task_id, organization_id=organization_id)
        start_url = task.url if task else None
    start_domain, page_domain = _url_domain(start_url), _url_domain(page_url)
    mail: ForwardedMailSender | None = None
    if row is None or code_only:
        comparison = SiteComparison("no_site", "no_message")
    else:
        if source == "email_forwarding":
            mail = await app.DATABASE.email_forwarding.get_forwarded_mail_sender(row.totp_code_id, organization_id)
        comparison = await asyncio.to_thread(
            compare_message_site,
            content,
            run_domains=_domains([start_domain, page_domain]),
            sender=mail.sender if mail else None,
            # A forwarded code's identifier can be the sender's own address, so it does not name the mailbox.
            mailbox_addresses=[mail.forwarding_address, mail.original_recipient] if mail else [row.totp_identifier],
        )
    LOG.info(
        "Login code site comparison",
        site_result=comparison.result,
        site_reason=comparison.reason,
        otp_source=source,
        otp_caller=otp_caller,
        sender_domains=sorted(comparison.sender_domains),
        body_from_domains=sorted(comparison.body_from_domains)[:_MAX_LOGGED_DOMAINS],
        link_domains=sorted(comparison.link_domains)[:_MAX_LOGGED_DOMAINS],
        sender_and_link_domains=sorted(comparison.sender_and_link_domains)[:_MAX_LOGGED_DOMAINS],
        origin_check=mail.origin_check if mail else None,
        run_start_domain=start_domain,
        run_page_domain=page_domain,
        run_page_evidence="domain" if page_domain else "no_domain" if page_url else "not_available",
        organization_id=organization_id,
        workflow_run_id=workflow_run_id,
        task_id=task_id,
        totp_code_id=row.totp_code_id if row else None,
    )


async def _contained(record: Coroutine[None, None, None], **ids: str | None) -> None:
    with contained_effect("compare a login code's site with the run's", **ids):
        await asyncio.wait_for(record, _TIMEOUT_SECONDS)


def record_code_site(
    row: TOTPCode | RawTOTPCode | None,
    *,
    code: str,
    poll_source: str,
    otp_caller: OTPCaller,
    start_url: str | None,
    page_url: str | None,
    organization_id: str,
    task_id: str | None,
    workflow_run_id: str | None,
) -> None:
    """Compare and log in the background, so the delivery neither waits for the comparison nor sees it fail."""
    with contained_effect("start the login code site comparison", workflow_run_id=workflow_run_id):
        task = asyncio.create_task(
            _contained(
                _record(
                    row,
                    code=code,
                    poll_source=poll_source,
                    otp_caller=otp_caller,
                    start_url=start_url,
                    page_url=page_url,
                    organization_id=organization_id,
                    task_id=task_id,
                    workflow_run_id=workflow_run_id,
                ),
                organization_id=organization_id,
                task_id=task_id,
                workflow_run_id=workflow_run_id,
            )
        )
        _pending.add(task)
        task.add_done_callback(_pending.discard)

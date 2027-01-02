import asyncio
import difflib
import hashlib
import json
import re
from collections import Counter
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, AsyncIterator, Iterator, Sequence
from urllib.parse import urljoin, urlsplit

import structlog
import tldextract
from pydantic import BaseModel, Field, ValidationError

if TYPE_CHECKING:
    from skyvern.forge.agent_functions import TOTPVerificationResponse
    from skyvern.forge.sdk.schemas.tasks import Task
    from skyvern.forge.sdk.workflow.context_manager import WorkflowRunContext
    from skyvern.forge.sdk.workflow.models.workflow import WorkflowRun

from skyvern.config import settings
from skyvern.exceptions import (
    BlockedHost,
    FailedToGetTOTPVerificationCode,
    InvalidUrl,
    MailboxNeedsReconnect,
    MailboxProvider,
    NoTOTPVerificationCodeFound,
    SkyvernHTTPException,
    UnresolvableHost,
)
from skyvern.forge import app
from skyvern.forge.prompts import prompt_engine
from skyvern.forge.sdk.api.llm.api_handler_factory import get_org_aware_secondary_llm_api_handler
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.aiohttp_helper import DEFAULT_REQUEST_TIMEOUT
from skyvern.forge.sdk.core.security import generate_skyvern_webhook_signature
from skyvern.forge.sdk.db.datetime_utils import to_naive_utc
from skyvern.forge.sdk.db.enums import WorkflowRunStatus, WorkflowRunTriggerType
from skyvern.forge.sdk.schemas.organizations import OrganizationAuthToken
from skyvern.forge.sdk.schemas.totp_codes import OTPType, RawTOTPCode, TOTPCode
from skyvern.forge.sdk.services.credentials import (
    generate_totp_code,
    is_totp_sentinel,
    is_unresolved_totp_placeholder,
    parse_totp_config,
    wait_for_fresh_totp_window,
)
from skyvern.services.otp_email import (
    EmailOTPVerificationContext,
    GmailOTPSource,
    OutlookOTPSource,
    find_lost_mailbox,
)
from skyvern.services.otp_site_check import OTPCaller, record_code_site
from skyvern.utils.contained_effects import contained_effect
from skyvern.utils.phone_validation import normalize_identifier
from skyvern.utils.url_validators import (
    BLOCKED_HOST_ALLOWLIST_HINT,
    SAFE_REDIRECT_STATUS_CODES,
    canonical_navigation_host,
    validate_fetch_url_with_resolved_ips,
)

LOG = structlog.get_logger()

_RAW_OTP_REPARSE_LIMIT = 3
# The LLM sometimes answers "no code" for a message that holds one, so a wait reads a stored message up to this often.
_STORED_OTP_MAX_READINGS = 3
# A slow reading takes up to 20 s, and the next tick comes 10 s after it. A later reread could delay the last read.
_REREAD_MARGIN = timedelta(seconds=30)

# How far before its call a magic_link() poll may look. A link's email is often sent while the
# triggering click is still settling, so a strict call-time anchor filters out the very link the
# poll awaits; a spent link from earlier in the run only re-surfaces inside this interval.
MAGIC_LINK_ANCHOR_GRACE = timedelta(seconds=60)


@dataclass
class RawOTPVerificationContext:
    misses: set[tuple[str, OTPType]] = field(default_factory=set)
    # How often a stored message was read without the expected value. A miss is not read again in this wait.
    readings: Counter[tuple[str, OTPType]] = field(default_factory=Counter)
    # Types that were present but rejected for not matching expected_otp_type; lets a caller
    # that times out say which kind of OTP did arrive instead of only that none matched.
    observed_otp_types: set[OTPType] = field(default_factory=set)
    # Every stored row the queries returned, before any run, task or expiry filter. Rows Skyvern
    # persisted from its own inbox search are in here too, so this is not a forwarded/pushed count.
    # A row in here was returned, not necessarily parsed: the reparse budget stops the scan early.
    seen_row_ids: set[str] = field(default_factory=set)
    # False until the stored-code queries return once, so a wait that times out first can say the
    # store went unchecked instead of claiming it was empty.
    store_queried: bool = False
    # Rows the lookup passed over, by reason. Sets of row ids, so a row skipped on every tick counts once.
    other_run_row_ids: set[str] = field(default_factory=set)
    expired_row_ids: set[str] = field(default_factory=set)
    rejected_row_ids: set[str] = field(default_factory=set)
    other_credential_row_ids: set[str] = field(default_factory=set)
    # A strict request reads only codes bound to this run's request, so "nothing stored" would overstate.
    strict_request: bool = False
    # Saved versions that stored codes name: does this run, or a run above it, execute their agent? That never changes.
    named_versions: dict[str, bool] = field(default_factory=dict)
    # The stored row whose value the last read returned. It holds the message, so it stays out of the repr.
    delivered_row: TOTPCode | RawTOTPCode | None = field(default=None, repr=False)
    # A person was asked for the code, and the countdown that they saw ran out.
    person_wait_over: bool = False


_OTP_NOUN_BY_TYPE = {
    OTPType.TOTP: "code",
    OTPType.MAGIC_LINK: "sign-in link",
}


def _inbox_sources(email_context: EmailOTPVerificationContext) -> list[tuple[str, str]]:
    builtin_sources = (("Gmail", GmailOTPSource.name), ("Outlook", OutlookOTPSource.name))
    builtin_names = {source_name for _, source_name in builtin_sources}
    return [
        *builtin_sources,
        *(
            (context.label, source_name)
            for source_name, context in email_context.per_source.items()
            if source_name not in builtin_names and context.label
        ),
    ]


def _needs_reconnect_fact(label: str, count: int) -> str:
    if count == 1:
        return (
            f"1 {label} inbox connected to this organization needs reconnecting in Integrations, "
            "and codes sent to it cannot be read until it is reconnected"
        )
    return (
        f"{count} {label} inboxes connected to this organization need reconnecting in "
        "Integrations, and codes sent to them cannot be read until they are reconnected"
    )


def inbox_reconnect_facts(email_context: EmailOTPVerificationContext) -> str:
    """Counts and labels only, like ``otp_sources_checked``; empty when no inbox needs reconnecting."""
    facts = []
    for label, source_name in _inbox_sources(email_context):
        source = email_context.per_source.get(source_name)
        if source is not None and source.needs_reconnect_count:
            facts.append(_needs_reconnect_fact(label, source.needs_reconnect_count))
    return "; ".join(facts)


def otp_sources_checked(
    totp_identifier: str,
    expected_otp_type: OTPType,
    email_context: EmailOTPVerificationContext,
    raw_context: RawOTPVerificationContext,
    *,
    webhook_checked: bool = False,
    webhook_fact: str | None = None,
) -> str:
    """Counts only: addresses, credential ids, identifiers and codes must never reach this text."""
    # Leading facts come first because every downstream cap slices a prefix.
    if webhook_fact:
        lead_facts = [webhook_fact]
    else:
        lead_facts = ["verification webhook returned no code"] if webhook_checked else []
    if email_context.gmail_restriction_reason:
        lead_facts.insert(0, email_context.gmail_restriction_reason)
    inbox_facts: list[str] = []
    # An identifier without an "@" never reaches the inbox search, so no mailbox fact holds for it.
    inboxes_apply = "@" in totp_identifier
    connected_everywhere_empty = inboxes_apply
    sources: list[tuple[str, str]] = []
    if inboxes_apply:
        sources = _inbox_sources(email_context)
        for label, source_name in sources:
            source = email_context.per_source.get(source_name)
            if source is not None and source.rerun_required:
                connected_everywhere_empty = False
                lead_facts.append(
                    f"1 {label} inbox changed after this run started, so only a new run can read codes sent to it"
                )
            needs_reconnect = source.needs_reconnect_count if source is not None else 0
            if needs_reconnect:
                connected_everywhere_empty = False
                lead_facts.append(_needs_reconnect_fact(label, needs_reconnect))
        # Absent inboxes go last, so a downstream prefix cap keeps the facts about inboxes that were searched.
        absent_inbox_facts: list[str] = []
        for label, source_name in sources:
            source = email_context.per_source.get(source_name)
            if source is None:
                inbox_facts.append(f"{label} inboxes not checked")
                connected_everywhere_empty = False
            elif source.permission_missing:
                # Not an absent inbox: the step may have one connected that it was never permitted to read.
                inbox_facts.append(f"{label} not available to this Login step")
                connected_everywhere_empty = False
            elif source.credential_ids is None:
                inbox_facts.append(f"{label} inbox list never loaded")
                connected_everywhere_empty = False
            elif not source.credential_ids:
                if source.credential_list_refresh_failed:
                    inbox_facts.append(f"{label} inbox list not refreshed")
                    connected_everywhere_empty = False
                elif not source.needs_reconnect_count:
                    absent_inbox_facts.append(f"no {label} inbox available to this run")
            else:
                connected_everywhere_empty = False
                connected = set(source.credential_ids)
                inboxes = len(connected)
                # Counted here rather than pruned on refresh: the message sets also drive dedupe,
                # and forgetting a key would parse the same message again.
                messages = sum(1 for credential_id, _ in source.seen_message_keys if credential_id in connected)
                unreadable = sum(1 for credential_id, _ in source.unreadable_message_keys if credential_id in connected)
                capped = source.messages_evicted
                shown = f"{messages}+" if capped else str(messages)
                if messages and unreadable:
                    reached = messages + unreadable
                    # One count carries both: an appended clause would not survive the shortest
                    # consumer, and a bare checked count hides the candidates the parser refused.
                    read_fact = f"{shown} of {reached}{'+' if capped else ''} messages read"
                elif messages:
                    read_fact = f"{shown} message{'s' if messages != 1 else ''} checked"
                elif source.failed_credential_ids:
                    read_fact = "search failed"
                elif unreadable:
                    read_fact = f"{unreadable} message{'s' if unreadable != 1 else ''} could not be read"
                else:
                    read_fact = "no messages read"
                spam_refused = sum(
                    count
                    for credential_id, count in source.spam_refused_by_credential.items()
                    if credential_id in connected
                )
                if spam_refused:
                    # Inside the inbox clause, so "no messages read" never stands alone while code mail lies in Spam.
                    read_fact += (
                        f", {spam_refused} Spam message{'s' if spam_refused != 1 else ''} left unread "
                        "(sender not verified for this site)"
                    )
                plural = "es" if inboxes != 1 else ""
                # Coverage shares the clause with the read fact, which on its own would hide an inbox
                # that failed or was still in flight whenever a sibling inbox answered.
                searched = len(source.completed_credential_ids & connected)
                coverage = (
                    f"{searched} of {inboxes} {label} inbox{plural} searched"
                    if searched < inboxes
                    else f"{inboxes} {label} inbox{plural} connected"
                )
                inbox_facts.append(f"{coverage}, {read_fact}")
        inbox_facts += absent_inbox_facts
    # Rows bound to another run come from a separate lookup, so "found" must count them too.
    rows = len(raw_context.seen_row_ids | raw_context.other_run_row_ids)
    noun = _OTP_NOUN_BY_TYPE.get(expected_otp_type, "OTP")
    store_empty = raw_context.store_queried and not rows
    if not lead_facts and connected_everywhere_empty and store_empty:
        labels = [label for label, _ in sources]
        named = f"{', '.join(labels[:-1])} or {labels[-1]}"
        return f"No {noun} has been stored and no {named} inbox is available to this run."
    if not lead_facts and not raw_context.store_queried and all(fact.endswith("not checked") for fact in inbox_facts):
        return "No delivery source was checked before the wait ended."
    if not raw_context.store_queried:
        row_fact = f"stored {noun}s not checked"
    elif rows:
        # "found", not "checked": the reparse budget stops the scan before every row is parsed.
        row_fact = f"{rows} stored OTP message{'s' if rows != 1 else ''} found"
    elif raw_context.strict_request:
        row_fact = f"no eligible {noun} bound to this run's request was found"
    else:
        row_fact = f"no {noun} has been stored"
    # The skipped rows are of every stored type, raw messages included, so they share the found count's noun.
    skip_facts = [
        f"{count} stored OTP message{'s' if count != 1 else ''} {reason}"
        for count, reason in (
            (len(raw_context.other_run_row_ids), "belonged to another run"),
            (len(raw_context.expired_row_ids), "had expired"),
            (
                len(raw_context.rejected_row_ids),
                "was already tried" if len(raw_context.rejected_row_ids) == 1 else "were already tried",
            ),
            (len(raw_context.other_credential_row_ids), "belonged to another credential"),
        )
        if count
    ]
    return f"Sources checked: {'; '.join([*lead_facts, *inbox_facts, row_fact, *skip_facts])}."


@dataclass(frozen=True)
class MagicLinkSurfacing:
    """Lets a code poll hand back a stored sign-in link bound to this run or task, for a caller that can open
    one. Links created before ``created_after`` are never handed back, and a link in ``spent_values`` retires
    itself and every older link."""

    created_after: datetime | None
    spent_values: frozenset[str]


@dataclass
class WebhookOTPVerificationContext:
    """What ``totp_verification_url`` actually answered across a whole poll.

    An endpoint that never once returns the documented 200 + JSON object is
    broken, not merely slow to receive a code. Only the status codes and their
    counts are kept, so the summary is safe to surface in a failure_reason.
    """

    responses: int = 0
    contract_satisfied: bool = False
    statuses: Counter[int] = field(default_factory=Counter)
    requests_started: int = 0
    unreachable_requests: int = 0
    refused_requests: int = 0
    refusal_detail: str | None = None
    # Kinds the webhook answered that the caller did not ask for.
    observed_otp_types: set[OTPType] = field(default_factory=set)

    def record_request_failure(self, error: Exception) -> None:
        if isinstance(error, TOTPWebhookRedirectRefused):
            self.refused_requests += 1
            self.refusal_detail = str(error)
        elif isinstance(error, BlockedHost) and not isinstance(error, UnresolvableHost):
            self.refused_requests += 1
            self.refusal_detail = BLOCKED_HOST_ALLOWLIST_HINT
        else:
            self.unreachable_requests += 1

    def record(self, status_code: int, *, contract_satisfied: bool) -> None:
        self.responses += 1
        self.statuses[status_code] += 1
        if contract_satisfied:
            self.contract_satisfied = True

    def never_conformed(self) -> bool:
        return self.responses > 0 and not self.contract_satisfied

    def summary(self) -> str:
        breakdown = ",".join(
            f"{status}x{count}" for status, count in sorted(self.statuses.items(), key=lambda kv: (-kv[1], kv[0]))
        )
        return f"webhook_responses={self.responses} http_status={breakdown}"

    def wait_fact(self) -> str:
        """What the webhook did during a wait that ended without a code; counts and fixed text only."""
        facts: list[str] = []
        if self.never_conformed():
            facts.append(f"2FA verification webhook never returned the documented response ({self.summary()})")
        elif self.responses:
            facts.append(
                f"2FA verification webhook answered {self.responses} time{'s' if self.responses != 1 else ''} "
                "without a usable code"
            )
        if self.refused_requests:
            facts.append(
                f"{self.refused_requests} request{'s' if self.refused_requests != 1 else ''} to the 2FA "
                f"verification webhook blocked ({(self.refusal_detail or '').rstrip('.')})"
            )
        if self.unreachable_requests:
            facts.append(
                f"2FA verification webhook could not be reached ({self.unreachable_requests} failed "
                f"request{'s' if self.unreachable_requests != 1 else ''})"
            )
        if self.requests_started > self.responses + self.refused_requests + self.unreachable_requests:
            facts.append("a request to the 2FA verification webhook was still pending when the wait ended")
        return "; ".join(facts) or "2FA verification webhook was not called before the wait ended"


_MFA_PARAMETER_KEY_HINTS = ("mfa", "otp", "verification")
# Keys that contain an MFA hint but are TOTP *metadata*, not actual OTP codes.
# "totpidentifier" matches "otp" but carries a lookup key, not a 6-digit code.
_MFA_METADATA_KEY_HINTS = ("identifier", "url", "secret", "seed", "key")
_NON_ALNUM_PATTERN = re.compile(r"[^a-z0-9]")
# OTP/magic-link values are copied verbatim from the source, never re-typed by the LLM: a high-entropy
# JWT loses one character to the classic rn->m confusion and its signature breaks. URL boundaries stop at
# whitespace and HTML/quote delimiters so an href="...">Sign body doesn't swallow the trailing markup.
_BARE_URL_PATTERN = re.compile(r"""^https?://[^\s"'<>)\]}]+$""", re.IGNORECASE)
_URL_IN_TEXT_PATTERN = re.compile(r"""https?://[^\s"'<>)\]}]+""", re.IGNORECASE)
# Every HTML spelling of a query-separating "&": named, decimal and hex. The semicolon is required so a
# plain-text parameter named after a legacy entity (?copy=1, ?amp=1) is left byte-exact.
_AMPERSAND_ENTITY_PATTERN = re.compile(r"&(?:amp|#0*38|#x0*26);", re.IGNORECASE)
_OTP_CODE_PATTERN = re.compile(r"\b\d{4,8}\b")
_CODE_SEPARATOR_PATTERN = re.compile(r"[\s\-]")
# A code as the source displays it, so a prefix of one is never mistaken for a whole one. A hyphen binds
# into the token ("AB-12" is one code, not "AB"). A space joins only equal-sized groups of 3-4 digits, the
# shape used to make a code readable ("123 456"); anything else keeps its own token, so a code followed by
# an unrelated number ("123456 10 minutes") is never welded into a value that appears nowhere in the source.
_CODE_CANDIDATE_PATTERN = re.compile(
    r"(?<![A-Za-z0-9])\d{3,4}(?:[ \t]\d{3,4})+(?![A-Za-z0-9])|[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*"
)
_DOMAIN_EXTRACT = tldextract.TLDExtract(suffix_list_urls=(), include_psl_private_domains=True)
# HTML-to-text output can glue a code to the next word ("482913This"), which the tokenizer reads as one token.
# Six digits minimum keeps a footer year glued to the company name ("2026Example") out of the candidates.
_GLUED_DIGIT_RUN_PATTERN = re.compile(r"(?<![A-Za-z0-9])([0-9]{6,8})(?=[A-Z][a-z])")
_ALL_DIGITS_PATTERN = re.compile(r"[0-9]+")
# A word of the text can be stuck to a code: "PIN482913", "482913This", "482913Expires10". One letter, two capitals, or
# two letters between digits belong to the code: "B482913", "AB1234", "482913Ab56".
_WORD_BEFORE = r"(?:(?<=[A-Za-z][a-z])|(?<=[A-Z]{3}))(?<![0-9][A-Za-z]{2})"
_WORD_AFTER = r"(?=[A-Za-z][a-z]|[A-Z]{3})(?![A-Za-z]{2}[0-9])"
_DIGITS_AT_WORD_PATTERN = re.compile(
    rf"{_WORD_BEFORE}[0-9]{{4,8}}(?:{_WORD_AFTER}|(?![A-Za-z0-9]))|(?<![A-Za-z0-9])[0-9]{{4,8}}{_WORD_AFTER}"
)
TOTP_WEBHOOK_EXPECTED_RESPONSE_SHAPE = '{"verification_code":"123456"}'
# Recovers the verification_code value when the surrounding JSON is malformed
# (e.g. unescaped quotes inside a relayed email). Assumes verification_code is
# the final field, which is the common shape; the closing brace anchor is a
# best-effort recovery boundary, not a strict JSON parser.
_VERIFICATION_CODE_FIELD_PATTERN = re.compile(r'"verification_code"\s*:\s*"(?P<value>.*)"\s*}\s*\Z', re.DOTALL)
_REDACTED_OTP_BODY_PLACEHOLDER = "[REDACTED_OTP_BODY]"
_REDACTED_OTP_IDENTIFIER_PLACEHOLDER = "[REDACTED_OTP_IDENTIFIER]"
_TOTP_WEBHOOK_NON_JSON_RESPONSE_REASON = "totp_webhook_non_json_response"
_TOTP_WEBHOOK_REQUEST_FAILED_REASON = "totp_webhook_request_failed"
_SAFE_TOTP_ERROR_REASON_PREFIXES = (_TOTP_WEBHOOK_NON_JSON_RESPONSE_REASON, _TOTP_WEBHOOK_REQUEST_FAILED_REASON)
_TOTP_WEBHOOK_REQUEST_MAX_ATTEMPTS = 3
_TOTP_WEBHOOK_REQUEST_RETRY_TIMEOUT_SECONDS = 5
_TOTP_WEBHOOK_MAX_REDIRECTS = 3

MFANavigationPayload = dict | list | str | None
_TOTPWebhookPostResponse = tuple[int, dict[str, str], Any, bool]


class _TOTPWebhookRequestError(Exception):
    pass


class TOTPWebhookRedirectRefused(Exception):
    """Carries a fixed, URL-free message, so it is safe to surface in a failure reason."""


class OTPValue(BaseModel):
    value: str = Field(..., description="The value of the OTP code.")
    type: OTPType | None = Field(None, description="The type of the OTP code.")
    from_credential_seed: bool = Field(default=False, exclude=True, repr=False)
    # The credential whose seed generated the code, so a caller can keep the code bound to that credential.
    credential_parameter_key: str | None = Field(default=None, exclude=True, repr=False)

    def get_otp_type(self) -> OTPType:
        if self.type:
            return self.type
        value = self.value.strip().lower()
        if value.startswith("https://") or value.startswith("http://"):
            return OTPType.MAGIC_LINK
        return OTPType.TOTP


class OTPResultParsedByLLM(BaseModel):
    reasoning: str = Field(..., description="The reasoning of the OTP code.")
    otp_type: OTPType | None = Field(None, description="The type of the OTP code.")
    otp_value_found: bool = Field(..., description="Whether the OTP value is found.")
    otp_number: int | None = Field(None, description="The number that stands in front of the OTP value in the prompt.")
    otp_value: str | None = Field(None, description="The OTP value, when it has no number.")


_DECLINED_PATTERN = re.compile(
    r"\bI(?:\s+(?:can(?:no|.?)t|won.?t|will not|am unable|decline)|.m unable)\b"
    r"(?!\s+(?:to\s+)?(?:find|locate|see|determine)\b)",
    re.IGNORECASE,
)


def _otp_miss_reason(otp_result: OTPResultParsedByLLM) -> str:
    """Name why a reading gave no value. The LLM's reasoning can quote the message, so the log gets only this name."""
    if otp_result.otp_value_found:
        return "position wrong"
    return "declined" if _DECLINED_PATTERN.search(otp_result.reasoning) else "no code"


def _clean_url(url: str) -> str:
    """Normalize a URL pulled from message text to what a browser would actually navigate to: strip
    trailing sentence punctuation a prose body attaches ("...verify.") and decode the ampersands an HTML
    href carries, so a query separator is the real & rather than the encoded source bytes. A full
    html.unescape would corrupt a plain-text link whose query parameter is a legacy entity (&copy=1)."""
    return _AMPERSAND_ENTITY_PATTERN.sub("&", url).rstrip(".,;:!?")


def _number_otp_candidates(content: str) -> tuple[str, dict[int, str]]:
    """Number the links and the possible codes, because an LLM that has to repeat a sign-in code often declines."""
    candidates: dict[int, str] = {}

    def number(candidate: str) -> str:
        candidates[len(candidates) + 1] = candidate
        return f"<<{len(candidates)}>>{candidate}"

    def number_code(match: re.Match[str]) -> str:
        token = match.group()
        code = _CODE_SEPARATOR_PATTERN.sub("", token)
        if len(code) < 4 or not (code.isupper() or any(char.isdigit() for char in code)):
            return token
        digit_runs = _DIGITS_AT_WORD_PATTERN.findall(token)
        if not digit_runs:
            return number(token)
        # HTML-to-text output can glue a code to a word ("Code482913This"); only the LLM can tell that from a code.
        return f"{number(token)} (digits only: {', '.join(map(number, digit_runs))})"

    # A marker that the message holds itself must not pass for one of ours.
    content = re.sub("<(?=<)", "< ", content)
    parts = re.split(rf"({_URL_IN_TEXT_PATTERN.pattern})", content, flags=re.IGNORECASE)
    numbered = [
        number(part) if index % 2 else _CODE_CANDIDATE_PATTERN.sub(number_code, part)
        for index, part in enumerate(parts)
    ]
    return "".join(numbered), candidates


def _clean_otp(value: str) -> str:
    return _clean_url(value) if "://" in value else _CODE_SEPARATOR_PATTERN.sub("", value)


def _located_otp_value(content: str, candidates: dict[int, str], otp_result: OTPResultParsedByLLM) -> str | None:
    """Take the OTP out of ``content``; None when the LLM found none or named a string that cannot be one."""
    if not otp_result.otp_value_found:
        return None
    if otp_result.otp_number is not None:
        located = candidates.get(otp_result.otp_number)
    else:
        located = otp_result.otp_value
    if not located:
        return None
    if otp_result.otp_type not in (None, OTPType.MAGIC_LINK if "://" in located else OTPType.TOTP):
        return None
    value = _clean_otp(located)
    if otp_result.otp_number is None:
        # The LLM wrote this value itself, so it must be a whole string of the message. A code in a link does not count.
        strings = [*candidates.values(), *_CODE_CANDIDATE_PATTERN.findall(_URL_IN_TEXT_PATTERN.sub(" ", content))]
        if value not in map(_clean_otp, strings):
            return None
    return value


def _verbatim_otp_value(content: str, otp_type: OTPType | None, llm_value: str | None) -> str | None:
    """Return an OTP/magic-link value copied byte-for-byte from ``content``. The LLM is trusted to LOCATE
    the value, never to transcribe it: the stored value is always a COMPLETE candidate extracted from the
    source (a whole URL for magic links, a whole digit run for codes), selected as the one closest to what
    the LLM returned. This defeats one-character corruption AND truncation of a long token, and — when a
    message carries several URLs (logo, unsubscribe) or number runs (order #, year) — recovers the one the
    LLM actually located rather than the first in the text."""
    if not llm_value:
        return None

    if otp_type == OTPType.MAGIC_LINK or (
        otp_type is None and llm_value.strip().lower().startswith(("http://", "https://"))
    ):
        urls = [_clean_url(url) for url in _URL_IN_TEXT_PATTERN.findall(content)]
        cleaned_value = _clean_url(llm_value)
        if cleaned_value in urls:
            return cleaned_value
        closest = difflib.get_close_matches(cleaned_value, urls, n=1, cutoff=0.5)
        return closest[0] if closest else None

    # Codes: accept only a value equal to a WHOLE candidate from the source, compared with display
    # separators removed ("123 456", "123-456") so a correctly-read code is kept as the digits the site
    # expects. A truncation equals no whole candidate, so it reaches digit-run recovery instead of storage.
    stripped_value = _CODE_SEPARATOR_PATTERN.sub("", llm_value)
    if not stripped_value:
        return None
    # The same code quoted twice (subject and body) is one candidate, not two competing ones.
    candidates = list(
        dict.fromkeys(
            _CODE_SEPARATOR_PATTERN.sub("", candidate) for candidate in _CODE_CANDIDATE_PATTERN.findall(content)
        )
    )
    if stripped_value in candidates:
        return stripped_value
    numeric_candidates = [candidate for candidate in candidates if _OTP_CODE_PATTERN.fullmatch(candidate)]
    # A truncation is a prefix of the code it came from, so resolve prefixes before similarity: scoring
    # alone ranks a shorter unrelated number ("1234" from an order line) above the code it truncated.
    # Several prefix matches means the source cannot say which code was located; return nothing.
    prefixed = [candidate for candidate in numeric_candidates if candidate.startswith(stripped_value)]
    if prefixed:
        return prefixed[0] if len(prefixed) == 1 else None
    # Glued runs rank below whole tokens and stand in only for an all-digit read no longer than themselves, so
    # a read that kept an alphanumeric code's letters or later digits ("482913Ab56") never shrinks to "482913".
    if _ALL_DIGITS_PATTERN.fullmatch(stripped_value):
        glued_runs = [
            run for run in dict.fromkeys(_GLUED_DIGIT_RUN_PATTERN.findall(content)) if len(run) >= len(stripped_value)
        ]
        if stripped_value in glued_runs:
            return stripped_value
        prefixed = [run for run in glued_runs if run.startswith(stripped_value)]
        if prefixed:
            return prefixed[0] if len(prefixed) == 1 else None
        numeric_candidates = list(dict.fromkeys([*numeric_candidates, *glued_runs]))
    # Approximate recovery never guesses: an equally-similar runner-up ("123456" and "123457" against a
    # misread "123458") means the source cannot say which code was located, so let polling retry instead.
    scored = sorted(
        (
            (difflib.SequenceMatcher(None, candidate, stripped_value).ratio(), candidate)
            for candidate in numeric_candidates
        ),
        reverse=True,
    )
    if not scored or scored[0][0] < 0.6:
        return None
    if len(scored) > 1 and scored[1][0] == scored[0][0]:
        return None
    return scored[0][1]


def _registrable_url_domain(url: str, *, host_fallback: bool = True) -> str | None:
    try:
        hostname = canonical_navigation_host(url)
    except InvalidUrl:
        return None
    if not hostname:
        return None
    extracted = _DOMAIN_EXTRACT(hostname)
    return extracted.top_domain_under_public_suffix or (hostname.casefold() if host_fallback else None)


registrable_url_domain = _registrable_url_domain


def _forwarded_magic_link_matches_task_site(otp_value: OTPValue, source: str | None, task_url: str | None) -> bool:
    if source != "email_forwarding" or otp_value.get_otp_type() != OTPType.MAGIC_LINK:
        return True
    if task_url is None:
        return False
    link_domain = _registrable_url_domain(otp_value.value)
    task_domain = _registrable_url_domain(task_url)
    return link_domain is not None and task_domain is not None and link_domain == task_domain


def looks_like_magic_link(content: str) -> bool:
    """Whether a message body is a bare sign-in link, decided without an LLM call.

    Used to explain a wrong-verb timeout: an enforced parse returns None rather than the
    other OTP type, so the type that did arrive is otherwise unrecoverable.
    """
    return bool(_BARE_URL_PATTERN.match(content.strip()))


async def parse_otp_login(
    content: str,
    organization_id: str,
    enforced_otp_type: OTPType | None = None,
    reading: int = 1,
) -> OTPValue | None:
    # A bare magic-link URL is the entire message: store it verbatim and skip the LLM entirely, so a
    # high-entropy token is never re-transcribed (the rn->m corruption that breaks its signature).
    stripped_content = content.strip()
    if enforced_otp_type in (None, OTPType.MAGIC_LINK) and _BARE_URL_PATTERN.match(stripped_content):
        return OTPValue(value=_clean_url(stripped_content), type=OTPType.MAGIC_LINK)
    prompt_content, candidates = _number_otp_candidates(content) if enforced_otp_type else (content, {})
    prompt = prompt_engine.load_prompt(
        "parse-otp-login",
        content=prompt_content,
        enforced_otp_type=enforced_otp_type.value if enforced_otp_type else None,
    )
    resp = await get_org_aware_secondary_llm_api_handler(default=app.SECONDARY_LLM_API_HANDLER)(
        prompt=prompt, prompt_name="parse-otp-login", organization_id=organization_id
    )
    try:
        otp_result = OTPResultParsedByLLM.model_validate(resp)
    except ValidationError as e:
        # Off-schema JSON from a successful LLM call is unparseable content (-> caller's 400
        # path), not a backend outage (-> 502). Log the exception type only; the raw response
        # can carry OTP/PII.
        LOG.warning(
            "OTP login parser returned off-schema response",
            organization_id=organization_id,
            exception_type=type(e).__name__,
        )
        return None
    if enforced_otp_type:
        value = _located_otp_value(content, candidates, otp_result)
    elif otp_result.otp_value_found:
        value = _verbatim_otp_value(content, otp_result.otp_type, otp_result.otp_value)
    else:
        value = None
    LOG.info(
        "OTP Login Parser Response",
        enforced_otp_type=enforced_otp_type,
        otp_type=otp_result.otp_type,
        otp_value_found=otp_result.otp_value_found,
        otp_length=len(value) if value else 0,
        miss_reason=None if value else _otp_miss_reason(otp_result),
        reading=reading,
    )
    return OTPValue(value=value, type=otp_result.otp_type) if value else None


def _is_mfa_like_parameter_key(key: object) -> bool:
    """Return True when a payload key appears to represent an MFA/OTP code value.

    Excludes TOTP metadata keys (identifier, url, secret, etc.) that contain an
    MFA hint but carry lookup/config data rather than an actual verification code.
    """
    normalized_key = _NON_ALNUM_PATTERN.sub("", str(key).lower())
    if any(meta in normalized_key for meta in _MFA_METADATA_KEY_HINTS):
        return False
    return any(hint in normalized_key for hint in _MFA_PARAMETER_KEY_HINTS)


def extract_totp_from_navigation_inputs(navigation_payload: MFANavigationPayload) -> OTPValue | None:
    return next(iter_totp_from_navigation_inputs(navigation_payload), None)


def iter_totp_from_navigation_inputs(navigation_payload: MFANavigationPayload) -> Iterator[OTPValue]:
    """Extract inline OTP or magic-link content from runtime navigation inputs.

    Runtime inline OTP extraction is intentionally payload-only.
    """
    if not isinstance(navigation_payload, (dict, list)):
        return

    traversal_stack: list[dict | list | str] = [navigation_payload]
    visited_container_ids: set[int] = set()

    while traversal_stack:
        current_item = traversal_stack.pop()

        if isinstance(current_item, str):
            otp_type = (
                OTPType.MAGIC_LINK if current_item.strip().lower().startswith(("https://", "http://")) else OTPType.TOTP
            )
            yield OTPValue(value=current_item, type=otp_type)
            continue

        current_id = id(current_item)
        if current_id in visited_container_ids:
            continue
        visited_container_ids.add(current_id)

        if isinstance(current_item, list):
            for item in reversed(current_item):
                if isinstance(item, (dict, list)):
                    traversal_stack.append(item)
            continue

        for key, value in reversed(list(current_item.items())):
            if isinstance(value, (dict, list)):
                traversal_stack.append(value)
            if not _is_mfa_like_parameter_key(key):
                continue
            if not isinstance(value, str):
                continue
            candidate_value = value.strip()
            # Payloads only carry the placeholder form of an unresolved credential TOTP
            # (raw vault markers like BW_TOTP live behind secret resolution), so match the
            # exact placeholder rather than the broader is_unresolved_totp_value predicate.
            if candidate_value and not is_unresolved_totp_placeholder(candidate_value):
                traversal_stack.append(candidate_value)

    return


def _get_header_value(headers: dict[str, str], header_name: str) -> str | None:
    for key, value in headers.items():
        if key.lower() == header_name.lower():
            return value
    return None


def _format_content_type_for_error(content_type: str | None) -> str:
    if content_type is None:
        return "<absent>"
    media_type = content_type.split(";", maxsplit=1)[0].strip().lower()
    if not media_type or "/" not in media_type or len(media_type) > 100:
        return "<present>"
    return media_type


def _response_body_preview(response_body: Any) -> str:
    body = response_body if isinstance(response_body, str) else str(response_body)
    body_start = body.lstrip()[:1]
    json_like = body_start in {"{", "["}
    return f"{_REDACTED_OTP_BODY_PLACEHOLDER}(length={len(body)},json_like={str(json_like).lower()})"


def _schema_only_otp_error_reason(reason: str | None) -> str:
    if reason and reason.startswith(_SAFE_TOTP_ERROR_REASON_PREFIXES):
        return reason
    return _TOTP_WEBHOOK_REQUEST_FAILED_REASON


def describe_webhook_contract_failure(webhook_diagnostics: str | None) -> str:
    """Failure_reason clause for a totp_verification_url that answered every poll
    without ever returning the documented body. Empty when the endpoint conformed,
    so callers can append it unconditionally."""
    if not webhook_diagnostics:
        return ""
    return (
        f" The endpoint responded to every poll but never returned the expected "
        f"{TOTP_WEBHOOK_EXPECTED_RESPONSE_SHAPE} body ({webhook_diagnostics})."
    )


def describe_sources_checked(sources_checked: str | None) -> str:
    """Failure_reason clause naming the sources a timed-out poll tried. Empty when there is none, so callers can
    append it unconditionally."""
    return f" {sources_checked}" if sources_checked else ""


def redact_otp_identifier_for_log(totp_identifier: str | None) -> str | None:
    return _REDACTED_OTP_IDENTIFIER_PLACEHOLDER if totp_identifier else None


def _totp_webhook_contract_error_reason(
    *,
    status_code: int,
    content_type: str | None,
    response_body: Any,
) -> str:
    return (
        f"{_TOTP_WEBHOOK_NON_JSON_RESPONSE_REASON} "
        f"http_status={status_code} "
        f"content_type={_format_content_type_for_error(content_type)} "
        f"body_preview={_response_body_preview(response_body)!r} "
        f"expected_response_shape={TOTP_WEBHOOK_EXPECTED_RESPONSE_SHAPE}"
    )


def _coerce_totp_response_body(body: str) -> tuple[Any, bool]:
    """Decode a TOTP webhook body into a JSON value, tolerating the malformations
    customers produce when relaying a raw OTP email into ``verification_code``.

    Returns ``(value, True)`` when a JSON value is recovered, else ``(body, False)``.
    The downstream extractor runs the value through the LLM, so an imperfectly
    recovered string is still useful — better than failing the whole login.
    """
    try:
        return json.loads(body), True
    except (json.JSONDecodeError, ValueError):
        pass
    # Literal control characters (raw email newlines/tabs) are the most common
    # malformation; strict=False tolerates them inside string values.
    try:
        return json.loads(body, strict=False), True
    except (json.JSONDecodeError, ValueError):
        pass
    match = _VERIFICATION_CODE_FIELD_PATTERN.search(body)
    if match is not None:
        return {"verification_code": match.group("value")}, True
    return body, False


async def _request_totp_following_redirects(
    *,
    url: str,
    payload: str,
    headers: dict[str, str],
    timeout: int,
    organization_id: str,
) -> "TOTPVerificationResponse":
    # Redirects are followed here rather than by the HTTP client so every hop is validated and pinned
    # like the first. Method rewriting matches the earlier aiohttp client: 303, and 301/302 after a
    # POST, continue as a GET without the body.
    method = "POST"
    current_url, resolved_ips = await asyncio.to_thread(validate_fetch_url_with_resolved_ips, url)
    for hop in range(_TOTP_WEBHOOK_MAX_REDIRECTS + 1):
        response = await app.AGENT_FUNCTION.post_totp_verification_request(
            url=current_url,
            payload=payload if method == "POST" else "",
            headers=headers if method == "POST" else _headers_without_body(headers),
            timeout_seconds=timeout,
            organization_id=organization_id,
            resolved_ips=resolved_ips,
            method=method,
        )
        location = _get_header_value(response.headers, "Location")
        if response.status_code not in SAFE_REDIRECT_STATUS_CODES or not location:
            return response
        if hop == _TOTP_WEBHOOK_MAX_REDIRECTS:
            raise TOTPWebhookRedirectRefused(f"more than {_TOTP_WEBHOOK_MAX_REDIRECTS} redirects")
        next_url = urljoin(current_url, location)
        if urlsplit(current_url).scheme == "https" and urlsplit(next_url).scheme != "https":
            raise TOTPWebhookRedirectRefused("redirect from https to http refused")
        if _origin(next_url) != _origin(current_url):
            # 307/308 would re-send the signed payload to the new host unchanged.
            if response.status_code in (307, 308):
                raise TOTPWebhookRedirectRefused("cross-origin 307/308 redirect refused")
            headers = _headers_without_credentials(headers)
        current_url, resolved_ips = await asyncio.to_thread(validate_fetch_url_with_resolved_ips, next_url)
        if response.status_code == 303 or (response.status_code in (301, 302) and method == "POST"):
            method = "GET"
    raise AssertionError("unreachable")


def _request_failure_detail(error: Exception) -> str:
    # Other exception messages can carry the endpoint URL or response details, so only known-safe text is surfaced.
    if isinstance(error, TOTPWebhookRedirectRefused):
        return f" detail={error}"
    if isinstance(error, BlockedHost) and not isinstance(error, UnresolvableHost):
        return f" detail={BLOCKED_HOST_ALLOWLIST_HINT}"
    return ""


def _origin(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return parts.scheme.lower(), parts.netloc.lower()


_CROSS_ORIGIN_REDIRECT_HEADERS = frozenset({"content-type", "accept", "user-agent"})


def _headers_without_credentials(headers: dict[str, str]) -> dict[str, str]:
    # Signatures, auth and any custom headers are meant for the configured endpoint, not a host it redirects to.
    return {key: value for key, value in headers.items() if key.lower() in _CROSS_ORIGIN_REDIRECT_HEADERS}


def _headers_without_body(headers: dict[str, str]) -> dict[str, str]:
    return {key: value for key, value in headers.items() if key.lower() not in ("content-type", "content-length")}


async def _post_totp_verification_url(
    *,
    url: str,
    signed_payload: str,
    headers: dict[str, str],
    organization_id: str,
    max_attempts: int = _TOTP_WEBHOOK_REQUEST_MAX_ATTEMPTS,
    retry_timeout: float = _TOTP_WEBHOOK_REQUEST_RETRY_TIMEOUT_SECONDS,
    timeout: int = DEFAULT_REQUEST_TIMEOUT,
) -> _TOTPWebhookPostResponse:
    # Routed through app.AGENT_FUNCTION so cloud egresses via the NAT proxy
    # (static IP), matching webhook and file-upload delivery.
    for attempt in range(max_attempts):
        try:
            response = await _request_totp_following_redirects(
                url=url,
                payload=signed_payload,
                headers=headers,
                timeout=timeout,
                organization_id=organization_id,
            )
            # Content-Type gate: only trust an explicit non-JSON header to mean
            # "this is not JSON". Missing header (e.g. proxy responses, which
            # don't preserve upstream headers) falls through to tolerant JSON
            # parsing — customer TOTP endpoints contractually return JSON.
            content_type = response.headers.get("content-type", "").lower()
            if content_type and "json" not in content_type:
                return response.status_code, response.headers, response.body, False
            parsed, is_json = _coerce_totp_response_body(response.body)
            return response.status_code, response.headers, parsed, is_json
        except Exception as e:
            # A refused target stays refused; a resolver failure may be transient, so it retries.
            if isinstance(e, TOTPWebhookRedirectRefused) or (
                isinstance(e, SkyvernHTTPException) and not isinstance(e, UnresolvableHost)
            ):
                raise
            # Avoid exc_info here because network exceptions can include the
            # webhook URL or response details; keep retry logs diagnostic but sanitized.
            LOG.debug(
                "TOTP webhook request attempt failed",
                attempt=attempt + 1,
                max_attempts=max_attempts,
                exception_type=type(e).__name__,
            )
            if attempt < max_attempts - 1 and retry_timeout > 0:
                await asyncio.sleep(retry_timeout)
    raise _TOTPWebhookRequestError("Failed post request to TOTP verification URL")


def _credential_totp_secret(workflow_run_context: "WorkflowRunContext", credential_key: str) -> str | None:
    if not workflow_run_context.is_registered_credential_parameter_key(credential_key):
        return None
    value = workflow_run_context.values.get(credential_key)
    if not isinstance(value, dict):
        return None
    totp_secret_id = value.get("totp")
    if not totp_secret_id or not isinstance(totp_secret_id, str):
        return None
    totp_secret_key = workflow_run_context.totp_secret_value_key(totp_secret_id)
    return workflow_run_context.get_original_secret_value_or_none(totp_secret_key) or None


def try_generate_totp_for_credential(
    workflow_run_context: "WorkflowRunContext",
    credential_key: str,
    workflow_run_id: str,
) -> OTPValue | None:
    totp_secret = _credential_totp_secret(workflow_run_context, credential_key)
    if not totp_secret:
        return None
    try:
        code = generate_totp_code(totp_secret)
    except Exception:
        LOG.warning(
            "Failed to generate TOTP from credential secret",
            workflow_run_id=workflow_run_id,
            credential_key=credential_key,
            exc_info=True,
        )
        return None
    LOG.info(
        "Generated TOTP from credential secret",
        workflow_run_id=workflow_run_id,
        credential_key=credential_key,
    )
    try:
        workflow_run_context.register_runtime_otp_value(code)
    except Exception:
        LOG.debug(
            "Failed to register runtime TOTP for redaction",
            workflow_run_id=workflow_run_id,
            credential_key=credential_key,
            exc_info=True,
        )
    return OTPValue(value=code, type=OTPType.TOTP, from_credential_seed=True, credential_parameter_key=credential_key)


def is_usable_credential_totp_placeholder(
    workflow_run_context: "WorkflowRunContext",
    placeholder: object,
    *,
    active_credential_parameter_key: str | None,
    allowed_credential_parameter_keys: Sequence[str] | None,
) -> bool:
    """Whether ``placeholder`` is the TOTP field of a credential this task may use, holding a vault sentinel
    backed by a parseable TOTP secret -- i.e. a code can be generated for it here."""
    if not isinstance(placeholder, str) or placeholder not in workflow_run_context.secrets:
        return False
    key = workflow_run_context.find_credential_parameter_key_for_secret(placeholder)
    if not key or workflow_run_context.values.get(key, {}).get("totp") != placeholder:
        return False
    if allowed_credential_parameter_keys is not None and key not in allowed_credential_parameter_keys:
        return False
    if active_credential_parameter_key is not None and active_credential_parameter_key != key:
        return False
    if not is_totp_sentinel(workflow_run_context.get_original_secret_value_or_none(placeholder)):
        return False
    secret_key = workflow_run_context.totp_secret_value_key(placeholder)
    if secret_key not in workflow_run_context.secrets:
        return False
    secret = workflow_run_context.get_original_secret_value_or_none(secret_key)
    return bool(secret and parse_totp_config(secret))


def has_credential_totp_candidate(
    workflow_run_id: str | None,
    allowed_credential_parameter_keys: Sequence[str] | None = None,
) -> bool:
    """Return True when try_generate_totp_from_credential would have a credential to consult.

    Mirrors try_generate_totp_from_credential's selection: active-with-TOTP if an
    active credential is recorded, else exactly one TOTP-bearing candidate.
    Used to drive prompt gating and classifier branches without actually
    generating a code. ``allowed_credential_parameter_keys`` restricts the candidates
    to the originating block's linked credentials (SKY-15181); None means unrestricted.
    """
    if not workflow_run_id:
        return False

    # has_* first: get_workflow_run_context raises (not returns falsy) when the context isn't
    # registered, so guarding on its truthiness alone would let that raise escape the caller.
    if not app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(workflow_run_id):
        return False
    workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)

    current_context = skyvern_context.current()
    active_credential_key = current_context.active_credential_parameter_key if current_context else None
    if (
        active_credential_key
        and allowed_credential_parameter_keys is not None
        and active_credential_key not in allowed_credential_parameter_keys
    ):
        # A credential typed by an earlier block must not answer this block's OTP prompt
        # (SKY-15181); the scan below may still find a credential the block itself links.
        active_credential_key = None
    if active_credential_key:
        if not workflow_run_context.is_registered_credential_parameter_key(active_credential_key):
            return False
        value = workflow_run_context.values.get(active_credential_key)
        return isinstance(value, dict) and isinstance(value.get("totp"), str)

    candidate_keys = [
        key
        for key, value in workflow_run_context.values.items()
        if isinstance(value, dict)
        and isinstance(value.get("totp"), str)
        and workflow_run_context.is_registered_credential_parameter_key(key)
        and (allowed_credential_parameter_keys is None or key in allowed_credential_parameter_keys)
    ]
    return len(candidate_keys) == 1


def try_generate_totp_from_credential(
    workflow_run_id: str | None,
    allowed_credential_parameter_keys: Sequence[str] | None = None,
) -> OTPValue | None:
    """Generate a TOTP only for the credential the agent is currently typing into.

    Falls back to single-credential heuristic when no active credential is recorded.
    ``allowed_credential_parameter_keys`` restricts both paths to the originating block's
    linked credentials (SKY-15181); None means unrestricted (bare tasks, cached scripts).
    """
    selected = _select_totp_credential(workflow_run_id, allowed_credential_parameter_keys)
    if selected is None:
        return None
    workflow_run_context, credential_key, workflow_run_id = selected
    return try_generate_totp_for_credential(workflow_run_context, credential_key, workflow_run_id)


async def _generate_totp_from_credential_in_fresh_window(
    workflow_run_id: str | None,
    allowed_credential_parameter_keys: Sequence[str] | None,
    min_remaining_seconds: int,
) -> OTPValue | None:
    """`try_generate_totp_from_credential`, but a code that would have fewer than ``min_remaining_seconds``
    left in its step is generated in the next step instead."""
    selected = _select_totp_credential(workflow_run_id, allowed_credential_parameter_keys)
    if selected is None:
        return None
    workflow_run_context, credential_key, workflow_run_id = selected
    totp_secret = _credential_totp_secret(workflow_run_context, credential_key)
    if totp_secret:
        await wait_for_fresh_totp_window(totp_secret, min_remaining_seconds=min_remaining_seconds)
    return try_generate_totp_for_credential(workflow_run_context, credential_key, workflow_run_id)


def _select_totp_credential(
    workflow_run_id: str | None,
    allowed_credential_parameter_keys: Sequence[str] | None,
) -> tuple["WorkflowRunContext", str, str] | None:
    if not workflow_run_id:
        return None

    # has_* first: get_workflow_run_context raises (not returns falsy) when the context isn't
    # registered, so guarding on its truthiness alone would let that raise escape resolve_otp_value.
    if not app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(workflow_run_id):
        return None
    workflow_run_context = app.WORKFLOW_CONTEXT_MANAGER.get_workflow_run_context(workflow_run_id)

    current_context = skyvern_context.current()
    active_credential_key = current_context.active_credential_parameter_key if current_context else None

    if (
        active_credential_key
        and allowed_credential_parameter_keys is not None
        and active_credential_key not in allowed_credential_parameter_keys
    ):
        # A credential typed by an earlier block must not answer this block's OTP prompt
        # (SKY-15181); the scan below may still find a credential the block itself links.
        LOG.info(
            "Ignoring credential not linked to this task's block for OTP resolution",
            workflow_run_id=workflow_run_id,
            active_credential_parameter_key=active_credential_key,
            allowed_credential_parameter_keys=list(allowed_credential_parameter_keys),
        )
        active_credential_key = None

    if active_credential_key:
        return workflow_run_context, active_credential_key, workflow_run_id

    candidate_keys = [
        key
        for key, value in workflow_run_context.values.items()
        if isinstance(value, dict)
        and isinstance(value.get("totp"), str)
        and workflow_run_context.is_registered_credential_parameter_key(key)
    ]
    if allowed_credential_parameter_keys is not None:
        excluded = [key for key in candidate_keys if key not in allowed_credential_parameter_keys]
        if excluded:
            LOG.info(
                "Skipping credential-TOTP not linked to this task's block",
                workflow_run_id=workflow_run_id,
                excluded_credential_keys=excluded,
                allowed_credential_parameter_keys=list(allowed_credential_parameter_keys),
            )
        candidate_keys = [key for key in candidate_keys if key in allowed_credential_parameter_keys]
    if len(candidate_keys) != 1:
        if len(candidate_keys) > 1:
            LOG.info(
                "Skipping credential-TOTP: multiple credentials with TOTP and no active credential",
                workflow_run_id=workflow_run_id,
                candidate_credential_keys=candidate_keys,
            )
        return None
    return workflow_run_context, candidate_keys[0], workflow_run_id


# Facetable rollout sentinel for SKY-15181: fires only when block scoping flips a run from
# worked-by-accident to no-OTP-source at all. Datadog queries key on the literal event string.
SCOPE_SUPPRESSED_LEGACY_CREDENTIAL_EVENT = (
    "Block-scoped credential-TOTP suppressed a cross-block credential with no fallback OTP source"
)


def _warn_if_scope_suppresses_legacy_credential(
    task: "Task",
    expected_otp_type: OTPType | None,
    allowed_credential_parameter_keys: Sequence[str] | None,
) -> None:
    """Detect the SKY-15181 regression shape: the legacy run-scoped selection would have answered
    this prompt with a cross-block credential, the block scope excludes it, and the task has no
    polling fallback — so a run that used to pass by accident will now fail. Detection only; the
    workflow's fix is linking the credential to the OTP-handling block."""
    if allowed_credential_parameter_keys is None or expected_otp_type not in (None, OTPType.TOTP):
        return
    if task.totp_verification_url or task.totp_identifier:
        return
    if has_credential_totp_candidate(task.workflow_run_id, allowed_credential_parameter_keys):
        return
    if not has_credential_totp_candidate(task.workflow_run_id):
        return
    LOG.warning(
        SCOPE_SUPPRESSED_LEGACY_CREDENTIAL_EVENT,
        task_id=task.task_id,
        workflow_run_id=task.workflow_run_id,
        allowed_credential_parameter_keys=list(allowed_credential_parameter_keys),
    )


def has_otp_source(
    task: "Task",
    expected_otp_type: OTPType | None = None,
    allowed_credential_parameter_keys: Sequence[str] | None = None,
) -> bool:
    """Return True when resolve_otp_value would consult at least one source for this task.

    Mirrors resolve_otp_value's waterfall (payload of the expected type -> credential TOTP ->
    webhook/email/DB poll) without resolving a code, so callers can decide whether to offer code
    handling at all.
    """
    payload_otp_value = extract_totp_from_navigation_inputs(task.navigation_payload)
    if payload_otp_value is not None and (
        expected_otp_type is None or payload_otp_value.get_otp_type() == expected_otp_type
    ):
        return True
    # A credential-TOTP candidate can only ever yield a TOTP code, so it's a source only when the
    # caller isn't expecting some other OTP type (e.g. a magic link).
    if expected_otp_type in (None, OTPType.TOTP) and has_credential_totp_candidate(
        task.workflow_run_id, allowed_credential_parameter_keys
    ):
        return True
    has_polling_source = bool((task.totp_verification_url or task.totp_identifier) and task.organization_id)
    if not has_polling_source:
        # This False makes the v3 code tool answer that no code source is configured.
        _warn_if_scope_suppresses_legacy_credential(task, expected_otp_type, allowed_credential_parameter_keys)
    return has_polling_source


def _exclude_rejected_otp(
    otp_value: OTPValue | None,
    rejected_code_hash: str | None,
    multi_field_expected_digits: int | None = None,
    *,
    task_id: str | None = None,
) -> OTPValue | None:
    if otp_value is not None:
        skyvern_context.register_multi_field_totp_candidate(otp_value.value, task_id=task_id)
    if otp_value is not None and multi_field_expected_digits is not None:
        normalized = skyvern_context.normalize_multi_field_totp_code(
            otp_value.value, multi_field_expected_digits, task_id=task_id
        )
        if normalized is None:
            return None
        otp_value = otp_value.model_copy(update={"value": normalized})
    if otp_value and _matches_rejected_code(otp_value.value, rejected_code_hash):
        return None
    return otp_value


def _matches_rejected_code(value: str, rejected_code_hash: str | None) -> bool:
    return bool(rejected_code_hash) and hashlib.sha256(value.encode()).hexdigest() == rejected_code_hash


async def resolve_otp_value(
    task: "Task",
    expected_otp_type: OTPType | None = None,
    max_wait_seconds: float | None = None,
    poll_started_at: datetime | None = None,
    allowed_credential_parameter_keys: Sequence[str] | None = None,
    created_after: datetime | None = None,
    rejected_code_hash: str | None = None,
    multi_field_expected_digits: int | None = None,
    *,
    person_max_wait_seconds: float | None = None,
    ask_person: bool = True,
    min_remaining_seconds: int = 0,
    surface_magic_link: MagicLinkSurfacing | None = None,
    email_context: EmailOTPVerificationContext | None = None,
    raw_context: RawOTPVerificationContext | None = None,
    webhook_context: WebhookOTPVerificationContext | None = None,
    page_url: str | None = None,
    otp_caller: OTPCaller = "other",
) -> OTPValue | None:
    """Resolve the OTP value to use for a verification step.

    Priority is payload -> credential-backed TOTP -> webhook polling; a payload
    value of another type than ``expected_otp_type`` is skipped rather than
    returned, so the later sources are still consulted. The workflow-run
    metadata lookup needed by polling is performed lazily so payload/credential
    resolutions do not touch the database. Polling raises
    NoTOTPVerificationCodeFound or FailedToGetTOTPVerificationCode on timeout;
    those propagate so callers can build the right terminate action. Returns
    None when no source is configured. ``min_remaining_seconds`` > 0 makes a
    credential-generated code wait for a TOTP step with at least that long left;
    polled and payload codes never wait. ``page_url`` and ``otp_caller`` are only recorded, never
    used to choose a code.
    """
    otp_value = extract_totp_from_navigation_inputs(task.navigation_payload)
    otp_value = _exclude_rejected_otp(otp_value, rejected_code_hash, multi_field_expected_digits, task_id=task.task_id)
    if otp_value and (expected_otp_type is None or otp_value.get_otp_type() == expected_otp_type):
        return otp_value

    if min_remaining_seconds > 0 and expected_otp_type in (None, OTPType.TOTP):
        otp_value = await _generate_totp_from_credential_in_fresh_window(
            task.workflow_run_id, allowed_credential_parameter_keys, min_remaining_seconds
        )
    else:
        otp_value = try_generate_totp_from_credential(task.workflow_run_id, allowed_credential_parameter_keys)
    # A credential TOTP can only ever be a TOTP, so it's a match only when the caller isn't
    # expecting some other OTP type (e.g. a magic link) -- mirrors has_otp_source's gate.
    otp_value = _exclude_rejected_otp(otp_value, rejected_code_hash, multi_field_expected_digits, task_id=task.task_id)
    if otp_value and expected_otp_type in (None, OTPType.TOTP):
        return otp_value

    if (task.totp_verification_url or task.totp_identifier) and task.organization_id:
        workflow_id: str | None = None
        workflow_permanent_id: str | None = None
        # Codes forwarded into the DB share a single totp_identifier across runs with no
        # run_id, so a stale code from a prior run can be handed to this one. Anchoring to
        # the run's start time disqualifies any code that predates this run. A strict code is
        # bound to this run's request instead, and may arrive while the reserved run has not started.
        run_started_at: datetime | None = None
        if task.workflow_run_id:
            workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(task.workflow_run_id)
            if workflow_run:
                workflow_id = workflow_run.workflow_id
                workflow_permanent_id = workflow_run.workflow_permanent_id
                if task.otp_request_id is None:
                    run_started_at = workflow_run.started_at
        return await poll_otp_value(
            organization_id=task.organization_id,
            task_id=task.task_id,
            workflow_id=workflow_id,
            workflow_run_id=task.workflow_run_id,
            workflow_permanent_id=workflow_permanent_id,
            otp_request_id=task.otp_request_id,
            totp_verification_url=task.totp_verification_url,
            totp_identifier=task.totp_identifier,
            created_after=created_after or run_started_at,
            rejected_code_hash=rejected_code_hash,
            expected_otp_type=expected_otp_type,
            task_url=task.url,
            max_wait_seconds=max_wait_seconds,
            person_max_wait_seconds=person_max_wait_seconds,
            ask_person=ask_person,
            poll_started_at=poll_started_at,
            multi_field_expected_digits=multi_field_expected_digits,
            surface_magic_link=surface_magic_link,
            email_context=email_context,
            raw_context=raw_context,
            webhook_context=webhook_context,
            page_url=page_url,
            otp_caller=otp_caller,
        )

    _warn_if_scope_suppresses_legacy_credential(task, expected_otp_type, allowed_credential_parameter_keys)
    return None


_CODE_WAIT_INBOX_FACTS_TTL_SECONDS = 3600


def _code_wait_inbox_facts_key(organization_id: str, workflow_run_id: str) -> str:
    return f"otp_wait:inbox_reconnect:{organization_id}:{workflow_run_id}"


async def _publish_code_wait_inbox_facts(organization_id: str, workflow_run_id: str, facts: str) -> None:
    try:
        await app.CACHE.set(
            _code_wait_inbox_facts_key(organization_id, workflow_run_id),
            facts,
            ex=_CODE_WAIT_INBOX_FACTS_TTL_SECONDS,
        )
    except Exception:
        LOG.warning(
            "Could not publish the code wait's inbox facts",
            organization_id=organization_id,
            workflow_run_id=workflow_run_id,
            exc_info=True,
        )


async def read_code_wait_inbox_facts(organization_id: str, workflow_run_id: str) -> str | None:
    """The run's latest ``inbox_reconnect_facts`` while it waits for a code; None when there are none or unknown."""
    try:
        stored = await app.CACHE.get(_code_wait_inbox_facts_key(organization_id, workflow_run_id))
    except Exception:
        LOG.warning(
            "Could not read the code wait's inbox facts",
            organization_id=organization_id,
            workflow_run_id=workflow_run_id,
            exc_info=True,
        )
        return None
    return stored if isinstance(stored, str) and stored else None


def _other_inbox_connected(context: EmailOTPVerificationContext) -> bool:
    """Whether another inbox may deliver the code; one whose state is unknown counts."""
    return any(
        source.credential_ids != []
        or source.credential_list_refresh_failed
        or source.permission_missing
        or source.rerun_required
        for source in context.per_source.values()
    )


async def _mailbox_needing_reconnect(
    organization_id: str, totp_identifier: str, context: EmailOTPVerificationContext
) -> MailboxProvider | None:
    """The provider of this address's inbox if we can't read it any more and its codes never came another way."""
    connections = [
        source.mailboxes
        for source in context.per_source.values()
        if source.mailboxes is not None and not source.credential_list_refresh_failed
    ]
    lost = find_lost_mailbox(totp_identifier, connections)
    if lost is None or await app.DATABASE.otp.has_other_otp_delivery(organization_id, totp_identifier):
        return None
    return lost[0]


_ASK_PERSON_AFTER = timedelta(seconds=60)
# How long the app leaves a wait to an inbox or a phone number that may bring the code. It's one call of Task V3,
# so the agent can ask the site to send the code again before a person is asked.
_OTHER_SOURCES_FIRST = timedelta(minutes=2)
# The app counts down this long from the start that a run gives it.
APP_COUNTDOWN = timedelta(minutes=15)
TYPED_IN_APP_SOURCE = "manual_ui"
# A code that came another way within this time is expected to come that way again.
_OTHER_DELIVERY_WINDOW = timedelta(days=30)
_code_notice_run_id: ContextVar[str | None] = ContextVar("code_notice_run_id", default=None)


@asynccontextmanager
async def _code_notice_ends_with_the_wait() -> AsyncIterator[None]:
    token = _code_notice_run_id.set(None)
    try:
        yield
    finally:
        workflow_run_id = _code_notice_run_id.get()
        _code_notice_run_id.reset(token)
        if workflow_run_id:
            with contained_effect("take the code notice back", workflow_run_id=workflow_run_id):
                await app.DATABASE.workflow_runs.update_workflow_run(
                    workflow_run_id, waiting_for_verification_code=False
                )


async def _read_run(workflow_run_id: str) -> "WorkflowRun | None":
    with contained_effect("read the run that needs a code", workflow_run_id=workflow_run_id):
        return await app.DATABASE.workflow_runs.get_workflow_run(workflow_run_id)
    return None


async def _person_started_run(workflow_run_id: str) -> bool:
    """Whether a person in the app, or Ember for them, started the run, so somebody is there to type a code."""
    workflow_run = await _read_run(workflow_run_id)
    return workflow_run is not None and (
        workflow_run.trigger_type == WorkflowRunTriggerType.manual or workflow_run.copilot_session_id is not None
    )


async def app_asks_person(
    workflow_run_id: str | None,
    totp_identifier: str | None,
    totp_verification_url: str | None,
    otp_request_id: str | None,
) -> bool:
    """Whether the app asks a person for this run's code. A webhook brings its own, and a strict request takes no
    typed one."""
    return bool(
        workflow_run_id
        and totp_identifier
        and not totp_verification_url
        and otp_request_id is None
        and await _person_started_run(workflow_run_id)
    )


async def end_code_wait_after(workflow_run: "WorkflowRun", seconds: float) -> None:
    """End the run's wait for a typed code early. The app's countdown and the wait both take their end from the row."""
    started_at = datetime.utcnow() + timedelta(seconds=seconds) - APP_COUNTDOWN
    shown = workflow_run.verification_code_polling_started_at
    if shown is not None and shown - started_at > timedelta(seconds=1):
        await app.DATABASE.workflow_runs.update_workflow_run(
            workflow_run.workflow_run_id, verification_code_polling_started_at=started_at
        )


def _register_typed_code(otp_value: OTPValue, workflow_run_id: str | None) -> OTPValue:
    """The run types this code itself: a model gets a placeholder for it, and so cannot drop a space from it."""
    joined = skyvern_context.strip_multi_field_totp_code_separators(otp_value.value)
    if joined.isdigit():
        otp_value = otp_value.model_copy(update={"value": joined})
    run_context = app.WORKFLOW_CONTEXT_MANAGER.workflow_run_contexts.get(workflow_run_id) if workflow_run_id else None
    if run_context is not None:
        # A page with a box for each character takes the code without its separators.
        for code in {otp_value.value, joined} - {""}:
            run_context.register_typed_code(code)
    return otp_value


async def _code_may_come_by_itself(
    organization_id: str, totp_identifier: str, email_context: EmailOTPVerificationContext, *, or_overwritten: bool
) -> bool:
    # The codes counted below came through the inbox that is lost.
    if email_context.lost_mailbox_reported:
        return False
    if any(source.credential_ids for source in email_context.per_source.values()):
        return True
    if await app.DATABASE.sms.get_active_phone_number_by_number(totp_identifier, organization_id=organization_id):
        return True
    return await app.DATABASE.otp.has_untyped_otp_code_since(
        organization_id,
        totp_identifier,
        datetime.utcnow() - _OTHER_DELIVERY_WINDOW,
        # Its codes keep their address for one day only, so a login that runs once a week has none left to count.
        or_overwritten=or_overwritten and not app.AGENT_FUNCTION.may_record_runs(organization_id),
    )


@_code_notice_ends_with_the_wait()
async def poll_otp_value(
    organization_id: str,
    task_id: str | None = None,
    workflow_id: str | None = None,
    workflow_run_id: str | None = None,
    workflow_permanent_id: str | None = None,
    otp_request_id: str | None = None,
    totp_verification_url: str | None = None,
    totp_identifier: str | None = None,
    created_after: datetime | None = None,
    expected_otp_type: OTPType | None = None,
    task_url: str | None = None,
    email_context: EmailOTPVerificationContext | None = None,
    raw_context: RawOTPVerificationContext | None = None,
    webhook_context: WebhookOTPVerificationContext | None = None,
    max_wait_seconds: float | None = None,
    poll_started_at: datetime | None = None,
    rejected_code_hash: str | None = None,
    multi_field_expected_digits: int | None = None,
    *,
    person_max_wait_seconds: float | None = None,
    ask_person: bool = True,
    surface_magic_link: MagicLinkSurfacing | None = None,
    leave_wrong_kind_webhook_value_unclaimed: bool = False,
    page_url: str | None = None,
    otp_caller: OTPCaller = "other",
) -> OTPValue | None:
    """Poll until an OTP of ``expected_otp_type`` arrives or the wall-clock budget expires.

    ``max_wait_seconds`` shortens the budget below VERIFICATION_CODE_POLLING_TIMEOUT_MINS so a caller
    can poll in bounded slices and still receive the timeout diagnostics, instead of cancelling this
    coroutine mid-request; such a caller passes the first slice's start as ``poll_started_at`` so the
    email lower bound does not advance past a message that landed between slices. A caller that
    cancels this early (``asyncio.wait_for``) can pass its own contexts and then read
    ``observed_otp_types`` off them to report which kind of OTP did arrive.

    While a run that a person started waits for a code, the app can ask that person for it and count down to
    the end of the wait. From then on ``person_max_wait_seconds`` holds instead of ``max_wait_seconds``. An engine
    whose model reads the code itself passes ``ask_person=False``.
    """
    run_context: WorkflowRunContext | None = None
    if totp_identifier:
        run_context = (
            app.WORKFLOW_CONTEXT_MANAGER.workflow_run_contexts.get(workflow_run_id) if workflow_run_id else None
        )
        await app.AGENT_FUNCTION.enforce_totp_identifier_credential_use(
            organization_id,
            totp_identifier,
            workflow_run_id=workflow_run_id,
            requested_by=run_context.requested_by if run_context else None,
        )

    app_asks = ask_person and await app_asks_person(
        workflow_run_id, totp_identifier, totp_verification_url, otp_request_id
    )
    person_run_id = workflow_run_id if app_asks and expected_otp_type != OTPType.MAGIC_LINK else None
    # The app shows a secret input's placeholder in place of its value, and sends the code back with it.
    placeholder = (
        run_context.secret_input_placeholder(totp_identifier)
        if person_run_id and totp_identifier and run_context is not None
        else None
    )
    longest_wait = timedelta(minutes=settings.VERIFICATION_CODE_POLLING_TIMEOUT_MINS)
    if person_run_id:
        context = skyvern_context.current()
        if context is not None and context.max_elapsed_deadline is not None:
            run_seconds_left = max(0.0, context.max_elapsed_deadline - asyncio.get_running_loop().time())
            longest_wait = min(longest_wait, timedelta(seconds=run_seconds_left))
    timeout = longest_wait
    if max_wait_seconds is not None:
        timeout = min(timeout, timedelta(seconds=max_wait_seconds))
    start_datetime = datetime.utcnow()
    timeout_datetime = start_datetime + timeout
    email_created_after = created_after or poll_started_at or start_datetime
    db_created_after = created_after
    LOG.info(
        "Polling otp value",
        task_id=task_id,
        workflow_run_id=workflow_run_id,
        workflow_permanent_id=workflow_permanent_id,
    )
    consecutive_failures = 0
    last_error_reason: str | None = None
    org_token: OrganizationAuthToken | None = None
    email_otp_context = email_context if email_context is not None else EmailOTPVerificationContext()
    email_otp_context.spam_sender_site = _registrable_url_domain(task_url, host_fallback=False) if task_url else None
    raw_otp_context = raw_context if raw_context is not None else RawOTPVerificationContext()
    webhook_otp_context = webhook_context if webhook_context is not None else WebhookOTPVerificationContext()
    sleep_seconds = min(10.0, timeout.total_seconds())
    source = "not_polled"
    # Unset rather than "", so a call's first inbox search or code overwrites a value an earlier slice published.
    published_inbox_facts: str | None = None
    # The last tick lands up to 10 s before the deadline, so a window of any length is read once more at the deadline.
    read_at_deadline = timeout.total_seconds() <= 0
    told_person = False
    show_notice_at: datetime | None = None
    notice_is_out = False
    last_read_at: datetime | None = None
    while True:
        await asyncio.sleep(sleep_seconds)
        waiting_run = await _read_run(person_run_id) if person_run_id else None
        if waiting_run is not None:
            if waiting_run.status in (WorkflowRunStatus.canceled, WorkflowRunStatus.timed_out):
                raise NoTOTPVerificationCodeFound(
                    task_id=task_id, workflow_run_id=workflow_run_id, workflow_id=workflow_id or workflow_permanent_id
                )
            if notice_is_out and waiting_run.verification_code_polling_started_at is not None:
                timeout_datetime = min(
                    timeout_datetime, waiting_run.verification_code_polling_started_at + APP_COUNTDOWN
                )
        now = datetime.utcnow()
        sleep_seconds = min(10.0, max(0.0, (timeout_datetime - now).total_seconds()))
        # A code that arrives on its own comes within a minute; ask a person only once a read made past that mark
        # came back empty, so a code that just landed isn't asked for.
        if (
            workflow_run_id
            and not person_run_id
            and not told_person
            and last_read_at is not None
            and last_read_at - start_datetime >= _ASK_PERSON_AFTER
        ):
            told_person = True
            with contained_effect("tell a person the run needs a code", workflow_run_id=workflow_run_id):
                await app.AGENT_FUNCTION.on_run_waiting_for_person(
                    organization_id=organization_id,
                    workflow_run_id=workflow_run_id,
                    need="magic_link" if expected_otp_type == OTPType.MAGIC_LINK else "verification_code",
                )
        last_read_at = now
        if now >= timeout_datetime and read_at_deadline:
            raw_otp_context.person_wait_over = notice_is_out
            if person_run_id and totp_identifier and run_context is not None:
                run_context.ask_person_at_once_for.add(totp_identifier)
            if totp_identifier and workflow_run_id and otp_request_id is None and raw_otp_context.store_queried:
                await _record_other_run_codes(
                    organization_id,
                    totp_identifier,
                    workflow_run_id,
                    raw_otp_context,
                    include_raw=expected_otp_type is not None,
                )
            # The webhook-only poll never reads the store or the inboxes, so the webhook diagnostics cover it.
            sources_checked = (
                otp_sources_checked(
                    totp_identifier,
                    expected_otp_type or OTPType.TOTP,
                    email_otp_context,
                    raw_otp_context,
                    webhook_checked=webhook_otp_context.responses > 0,
                )
                if totp_identifier
                else None
            )
            if consecutive_failures > 0 and last_error_reason is not None:
                LOG.warning(
                    "Polling otp value timed out while webhook was still failing",
                    consecutive_failures=consecutive_failures,
                    last_error_reason=last_error_reason,
                    otp_poll_source=source,
                    otp_sources_checked=sources_checked,
                )
                raise FailedToGetTOTPVerificationCode(
                    task_id=task_id,
                    workflow_run_id=workflow_run_id,
                    workflow_id=workflow_id or workflow_permanent_id,
                    reason=last_error_reason,
                )
            if totp_identifier and not totp_verification_url:
                lost_provider = await _mailbox_needing_reconnect(organization_id, totp_identifier, email_otp_context)
                if lost_provider:
                    raise MailboxNeedsReconnect(
                        lost_provider, other_inbox_connected=_other_inbox_connected(email_otp_context)
                    )
            # An endpoint that answered every poll without ever speaking the documented
            # shape is a customer-side contract break. Without this the timeout reads as
            # "your endpoint had no code", which is indistinguishable from never having
            # been called at all.
            webhook_diagnostics: str | None = None
            if webhook_otp_context.never_conformed():
                webhook_diagnostics = webhook_otp_context.summary()
                LOG.warning(
                    "Polling otp value timed out; totp_verification_url never returned the documented response",
                    webhook_diagnostics=webhook_diagnostics,
                    expected_response_shape=TOTP_WEBHOOK_EXPECTED_RESPONSE_SHAPE,
                    otp_poll_source=source,
                    otp_sources_checked=sources_checked,
                    task_id=task_id,
                    workflow_run_id=workflow_run_id,
                )
            else:
                LOG.warning("Polling otp value timed out", otp_poll_source=source, otp_sources_checked=sources_checked)
            raise NoTOTPVerificationCodeFound(
                task_id=task_id,
                workflow_run_id=workflow_run_id,
                workflow_id=workflow_id or workflow_permanent_id,
                webhook_diagnostics=webhook_diagnostics,
                sources_checked=sources_checked,
            )
        read_at_deadline = now >= timeout_datetime
        otp_value: OTPValue | None = None
        try:
            # Keep an explicit webhook as the primary source. Email sources and
            # DB are intentional backstops only when the webhook has no code yet.
            if totp_verification_url:
                if org_token is None:
                    # The org token is only needed for webhook polling. Email
                    # and DB-only polling should not fail on missing webhook auth.
                    org_token = await app.DATABASE.organizations.get_webhook_signing_api_key(organization_id)
                if not org_token:
                    LOG.error("Failed to get organization token when trying to get otp value")
                    return None
                source = "verification_url"
                otp_value = await _get_otp_value_from_url(
                    organization_id,
                    totp_verification_url,
                    org_token.token,
                    task_id=task_id,
                    workflow_run_id=workflow_run_id,
                    workflow_permanent_id=workflow_permanent_id,
                    otp_request_id=otp_request_id,
                    context=webhook_otp_context,
                    expected_otp_type=expected_otp_type,
                    # A hanging endpoint's retries would hold the read at the deadline far past it.
                    max_attempts=1 if read_at_deadline else _TOTP_WEBHOOK_REQUEST_MAX_ATTEMPTS,
                )
                wrong_kind = (
                    otp_value is not None
                    and expected_otp_type is not None
                    and otp_value.get_otp_type() != expected_otp_type
                )
                if otp_value is not None and wrong_kind:
                    webhook_otp_context.observed_otp_types.add(otp_value.get_otp_type())
                if (
                    otp_request_id is not None
                    and otp_value is not None
                    and not (wrong_kind and leave_wrong_kind_webhook_value_unclaimed)
                ):
                    # A strict webhook response is not consumable until this exact
                    # original owner wins the durable insert-and-claim race. Filter a
                    # code the caller already rejected before recording the response,
                    # so a later distinct resend can still win for this marker.
                    otp_value = _exclude_rejected_otp(
                        otp_value,
                        rejected_code_hash,
                        multi_field_expected_digits,
                        task_id=task_id,
                    )
                    if otp_value is not None and not await app.DATABASE.otp.claim_strict_webhook_otp_code(
                        organization_id=organization_id,
                        otp_request_id=otp_request_id,
                        content=otp_value.value,
                        code=otp_value.value,
                        otp_type=otp_value.get_otp_type(),
                        task_id=task_id,
                        workflow_run_id=workflow_run_id,
                    ):
                        otp_value = None
            otp_value = _exclude_rejected_otp(
                otp_value, rejected_code_hash, multi_field_expected_digits, task_id=task_id
            )
            if otp_value is None and totp_identifier and otp_request_id is None:
                source = "connected_email"
                otp_value = await _get_otp_value_from_email(
                    organization_id=organization_id,
                    totp_identifier=totp_identifier,
                    workflow_id=workflow_id,
                    workflow_run_id=workflow_run_id,
                    created_after=email_created_after,
                    expected_otp_type=expected_otp_type,
                    context=email_otp_context,
                )
            otp_value = _exclude_rejected_otp(
                otp_value, rejected_code_hash, multi_field_expected_digits, task_id=task_id
            )
            if otp_value is None and totp_identifier:
                # Preserve the historical DB behavior: callers that omit
                # created_after may still read codes inserted before this poll began.
                source = "stored_code"
                for stored_for in filter(None, (totp_identifier, placeholder)):
                    otp_value = await _get_otp_value_from_db(
                        organization_id,
                        stored_for,
                        task_id=task_id,
                        workflow_id=workflow_id,
                        workflow_run_id=workflow_run_id,
                        otp_request_id=otp_request_id,
                        created_after=db_created_after,
                        expected_otp_type=expected_otp_type,
                        raw_context=raw_otp_context,
                        task_url=task_url,
                        rejected_code_hash=rejected_code_hash,
                        multi_field_expected_digits=multi_field_expected_digits,
                        surface_magic_link=surface_magic_link,
                        may_reread=read_at_deadline or timeout_datetime - now > _REREAD_MARGIN,
                        hide_typed_code=app_asks,
                    )
                    if otp_value is not None:
                        break
        except FailedToGetTOTPVerificationCode as e:
            consecutive_failures += 1
            last_error_reason = _schema_only_otp_error_reason(e.reason)
            LOG.warning(
                "OTP fetch failed, will retry until wall-clock timeout",
                consecutive_failures=consecutive_failures,
                last_error_reason=last_error_reason,
                task_id=task_id,
                workflow_run_id=workflow_run_id,
            )
            continue
        consecutive_failures = 0
        last_error_reason = None
        otp_value = _exclude_rejected_otp(otp_value, rejected_code_hash, multi_field_expected_digits, task_id=task_id)
        if workflow_run_id and (otp_value or email_otp_context.per_source):
            inbox_facts = "" if otp_value else inbox_reconnect_facts(email_otp_context)
            if inbox_facts != published_inbox_facts:
                published_inbox_facts = inbox_facts
                await _publish_code_wait_inbox_facts(organization_id, workflow_run_id, inbox_facts)
        if otp_value:
            LOG.info(
                "Got otp value",
                otp_poll_source=source,
                task_id=task_id,
                workflow_run_id=workflow_run_id,
                workflow_permanent_id=workflow_permanent_id,
                otp_type=otp_value.get_otp_type().value,
                otp_length=len(otp_value.value),
            )
            if otp_value.get_otp_type() == OTPType.TOTP:
                delivered_row = raw_otp_context.delivered_row if source == "stored_code" else None
                record_code_site(
                    delivered_row,
                    code=otp_value.value,
                    poll_source=source,
                    otp_caller=otp_caller,
                    start_url=task_url,
                    page_url=page_url,
                    organization_id=organization_id,
                    task_id=task_id,
                    workflow_run_id=workflow_run_id,
                )
                typed = delivered_row is not None and delivered_row.source == TYPED_IN_APP_SOURCE
                if totp_identifier and run_context is not None:
                    if typed:
                        run_context.ask_person_at_once_for.add(totp_identifier)
                    else:
                        run_context.ask_person_at_once_for.discard(totp_identifier)
                if typed and person_run_id:
                    return _register_typed_code(otp_value, workflow_run_id)
            return otp_value
        if (
            totp_identifier
            and not totp_verification_url
            and not email_otp_context.lost_mailbox_reported
            and not _other_inbox_connected(email_otp_context)
        ):
            lost_provider = await _mailbox_needing_reconnect(organization_id, totp_identifier, email_otp_context)
            if lost_provider:
                raise MailboxNeedsReconnect(lost_provider, other_inbox_connected=False)
        if person_run_id and totp_identifier and not notice_is_out and not read_at_deadline:
            with contained_effect("show the code notice", workflow_run_id=person_run_id):
                ends_at = timeout_datetime
                if person_max_wait_seconds is not None:
                    ends_at = start_datetime + min(longest_wait, timedelta(seconds=person_max_wait_seconds))
                if show_notice_at is None:
                    at_once = run_context is not None and totp_identifier in run_context.ask_person_at_once_for
                    others_first = not at_once and await _code_may_come_by_itself(
                        organization_id,
                        totp_identifier,
                        email_otp_context,
                        # An overwritten code may be another login's, so it must not use up a whole wait.
                        or_overwritten=ends_at - start_datetime > _OTHER_SOURCES_FIRST,
                    )
                    show_notice_at = start_datetime + _OTHER_SOURCES_FIRST if others_first else now
                if show_notice_at <= now < ends_at:
                    _code_notice_run_id.set(person_run_id)
                    await app.DATABASE.workflow_runs.update_workflow_run(
                        person_run_id,
                        waiting_for_verification_code=True,
                        verification_code_identifier=placeholder or totp_identifier,
                        # Set back so that the countdown ends when this wait does.
                        verification_code_polling_started_at=ends_at - APP_COUNTDOWN,
                    )
                    timeout_datetime = ends_at
                    notice_is_out = True
                    # The email about the wait links to the page that shows the field.
                    with contained_effect("tell a person the run needs a code", workflow_run_id=person_run_id):
                        await app.AGENT_FUNCTION.on_run_waiting_for_person(
                            organization_id=organization_id, workflow_run_id=person_run_id, need="verification_code"
                        )


# The other-run lookup runs after the poll deadline, so it gets a short budget of its own.
_OTHER_RUN_LOOKUP_TIMEOUT_SECONDS = 2.0


async def _record_other_run_codes(
    organization_id: str,
    totp_identifier: str,
    workflow_run_id: str,
    raw_context: RawOTPVerificationContext,
    *,
    include_raw: bool,
) -> None:
    """Finds, for the timeout text only, codes another workflow run owns, which the run-scoped reads never return;
    the window is the code lifespan, because an earlier run's live code is still another run's code. A failed or slow
    lookup leaves the fact out rather than delaying or changing the timeout."""
    try:
        row_ids = await asyncio.wait_for(
            app.DATABASE.otp.get_other_run_otp_code_ids(
                organization_id=organization_id,
                totp_identifier=totp_identifier,
                workflow_run_id=workflow_run_id,
                include_raw=include_raw,
            ),
            timeout=_OTHER_RUN_LOOKUP_TIMEOUT_SECONDS,
        )
    except Exception as e:
        LOG.warning("Could not count one-time codes bound to other runs", exception_type=type(e).__name__)
        return
    raw_context.other_run_row_ids.update(row_ids)


async def _get_otp_value_from_url(
    organization_id: str,
    url: str,
    api_key: str,
    task_id: str | None = None,
    workflow_run_id: str | None = None,
    workflow_permanent_id: str | None = None,
    otp_request_id: str | None = None,
    context: WebhookOTPVerificationContext | None = None,
    expected_otp_type: OTPType | None = None,
    max_attempts: int = _TOTP_WEBHOOK_REQUEST_MAX_ATTEMPTS,
) -> OTPValue | None:
    request_data = {}
    if task_id:
        request_data["task_id"] = task_id
    if workflow_run_id:
        request_data["workflow_run_id"] = workflow_run_id
    if workflow_permanent_id:
        request_data["workflow_permanent_id"] = workflow_permanent_id
    if otp_request_id:
        request_data["otp_request_id"] = otp_request_id
    signed_data = generate_skyvern_webhook_signature(
        payload=request_data,
        api_key=api_key,
    )
    if context is not None:
        context.requests_started += 1
    try:
        status_code, response_headers, response_body, is_json_response = await _post_totp_verification_url(
            url=url,
            signed_payload=signed_data.signed_payload,
            headers=signed_data.headers,
            organization_id=organization_id,
            max_attempts=max_attempts,
        )
    except Exception as e:
        LOG.warning(
            "Failed to get otp value from url",
            exception_type=type(e).__name__,
        )
        if context is not None:
            context.record_request_failure(e)
        raise FailedToGetTOTPVerificationCode(
            task_id=task_id,
            workflow_run_id=workflow_run_id,
            workflow_id=workflow_permanent_id,
            reason=f"{_TOTP_WEBHOOK_REQUEST_FAILED_REASON} exception_type={type(e).__name__}{_request_failure_detail(e)}",
        )
    content_type = _get_header_value(response_headers, "Content-Type")
    if context is not None:
        context.record(
            status_code,
            contract_satisfied=status_code == 200
            and is_json_response
            and isinstance(response_body, dict)
            and isinstance(response_body.get("verification_code"), str | None),
        )
    if status_code != 200:
        LOG.warning(
            "TOTP webhook returned non-200 response",
            http_status=status_code,
            content_type=content_type,
            body_preview=_response_body_preview(response_body),
        )
        return None

    if not is_json_response:
        reason = _totp_webhook_contract_error_reason(
            status_code=status_code,
            content_type=content_type,
            response_body=response_body,
        )
        LOG.error(
            "TOTP webhook returned non-JSON response",
            http_status=status_code,
            content_type=content_type,
            body_preview=_response_body_preview(response_body),
            expected_response_shape=TOTP_WEBHOOK_EXPECTED_RESPONSE_SHAPE,
        )
        raise FailedToGetTOTPVerificationCode(
            task_id=task_id,
            workflow_run_id=workflow_run_id,
            workflow_id=workflow_permanent_id,
            reason=reason,
        )

    if not isinstance(response_body, dict):
        LOG.warning(
            "TOTP webhook response body is not a JSON object",
            http_status=status_code,
            content_type=content_type,
            response_json_type=type(response_body).__name__,
            expected_response_shape=TOTP_WEBHOOK_EXPECTED_RESPONSE_SHAPE,
        )
        return None

    if otp_request_id is not None and response_body.get("otp_request_id") != otp_request_id:
        LOG.warning(
            "TOTP webhook response did not echo the strict request marker",
            http_status=status_code,
            content_type=content_type,
            response_keys=list(response_body.keys()),
        )
        return None

    content = response_body.get("verification_code", None)
    # A non-string would fail OTPValue validation, and that error text carries the value. A JSON number is
    # not read as its digits: it cannot carry a code's leading zeros.
    if not content or not isinstance(content, str):
        LOG.warning(
            "No verification_code found in TOTP webhook response",
            http_status=status_code,
            content_type=content_type,
            verification_code_type=type(content).__name__,
            response_keys=list(response_body.keys()),
            expected_response_shape=TOTP_WEBHOOK_EXPECTED_RESPONSE_SHAPE,
        )
        return None

    otp_value: OTPValue | None = OTPValue(value=content, type=OTPType.TOTP)
    if isinstance(content, str) and len(content) > 10:
        try:
            otp_value = await parse_otp_login(content, organization_id, enforced_otp_type=expected_otp_type)
        except Exception as e:
            otp_value = None
            LOG.warning(
                "Failed to parse OTP content by LLM call",
                exception_type=type(e).__name__,
                content_length=len(content),
            )
        if otp_value is not None and expected_otp_type is not None and otp_value.get_otp_type() != expected_otp_type:
            # The enforcement is only a prompt instruction, so a parse can still answer with the
            # other kind of OTP. The expected one may still arrive within the polling budget.
            if context is not None:
                context.observed_otp_types.add(otp_value.get_otp_type())
            LOG.warning(
                "TOTP webhook returned an OTP of another type; continuing to poll",
                expected_otp_type=expected_otp_type.value,
                otp_type=otp_value.get_otp_type().value,
                task_id=task_id,
                workflow_run_id=workflow_run_id,
            )
            return None

    if not otp_value:
        if context is not None and expected_otp_type is OTPType.TOTP and looks_like_magic_link(content):
            context.observed_otp_types.add(OTPType.MAGIC_LINK)
        LOG.warning(
            "Failed to parse otp login from the totp url",
            content_length=len(content) if isinstance(content, str) else None,
            expected_otp_type=expected_otp_type.value if expected_otp_type else None,
            # An enforced parse reports "not found" rather than the type it did see, so a link
            # answering a code poll is only visible by its shape.
            content_is_bare_link=looks_like_magic_link(content) if isinstance(content, str) else None,
        )
        return None

    return otp_value


async def _get_otp_value_from_email(
    organization_id: str,
    totp_identifier: str,
    workflow_id: str | None = None,
    workflow_run_id: str | None = None,
    created_after: datetime | None = None,
    expected_otp_type: OTPType | None = None,
    context: EmailOTPVerificationContext | None = None,
) -> OTPValue | None:
    return await app.AGENT_FUNCTION.get_otp_value_from_email(
        organization_id=organization_id,
        totp_identifier=totp_identifier,
        workflow_id=workflow_id,
        workflow_run_id=workflow_run_id,
        created_after=created_after,
        expected_otp_type=expected_otp_type,
        context=context,
    )


def _surfaceable_link(
    row: TOTPCode,
    surfacing: MagicLinkSurfacing | None,
    *,
    task_id: str | None,
    workflow_run_id: str | None,
    expected_otp_type: OTPType | None,
) -> bool:
    if surfacing is None or expected_otp_type != OTPType.TOTP or row.otp_type != OTPType.MAGIC_LINK:
        return False
    # Unscoped rows are never handed back: an identifier shared across runs carries other sites' links.
    bound_to_execution = (row.workflow_run_id is not None and row.workflow_run_id == workflow_run_id) or (
        row.task_id is not None and row.task_id == task_id
    )
    if not bound_to_execution:
        return False
    anchor = to_naive_utc(surfacing.created_after)
    created_at = to_naive_utc(row.created_at)
    return anchor is None or (created_at is not None and created_at >= anchor)


async def _get_otp_value_from_db(
    organization_id: str,
    totp_identifier: str,
    task_id: str | None = None,
    workflow_id: str | None = None,
    workflow_run_id: str | None = None,
    otp_request_id: str | None = None,
    created_after: datetime | None = None,
    expected_otp_type: OTPType | None = None,
    raw_context: RawOTPVerificationContext | None = None,
    task_url: str | None = None,
    rejected_code_hash: str | None = None,
    multi_field_expected_digits: int | None = None,
    *,
    surface_magic_link: MagicLinkSurfacing | None = None,
    may_reread: bool = True,
    hide_typed_code: bool = False,
) -> OTPValue | None:
    context = raw_context or RawOTPVerificationContext()
    if otp_request_id is not None:
        context.strict_request = True
        claimed = await app.DATABASE.otp.claim_otp_code(
            organization_id=organization_id,
            totp_identifier=totp_identifier,
            otp_request_id=otp_request_id,
            task_id=task_id,
            workflow_id=workflow_id,
            workflow_run_id=workflow_run_id,
            otp_type=expected_otp_type,
            created_after=created_after,
        )
        context.store_queried = True
        if claimed is None:
            return None
        context.seen_row_ids.add(claimed.totp_code_id)
        claimed_value = _exclude_rejected_otp(
            OTPValue(value=claimed.code, type=claimed.otp_type),
            rejected_code_hash,
            multi_field_expected_digits,
            task_id=task_id,
        )
        if claimed_value is None:
            if _matches_rejected_code(claimed.code, rejected_code_hash):
                context.rejected_row_ids.add(claimed.totp_code_id)
            await app.DATABASE.otp.reject_claimed_otp_code(
                totp_code_id=claimed.totp_code_id,
                organization_id=organization_id,
                task_id=task_id,
                workflow_run_id=workflow_run_id,
            )
            return None
        if not _forwarded_magic_link_matches_task_site(claimed_value, claimed.source, task_url):
            await app.DATABASE.otp.reject_claimed_otp_code(
                totp_code_id=claimed.totp_code_id,
                organization_id=organization_id,
                task_id=task_id,
                workflow_run_id=workflow_run_id,
            )
            return None
        context.delivered_row = claimed
        return claimed_value

    # Email/SMS deliveries can arrive through /v1/credentials/totp without run
    # scope, so include both exact run matches and unscoped rows in SQL.
    totp_codes = await app.DATABASE.otp.get_otp_codes(
        organization_id=organization_id,
        totp_identifier=totp_identifier,
        workflow_run_id=workflow_run_id,
        include_unscoped_workflow_run=workflow_run_id is not None,
        created_after=created_after,
    )
    raw_rows: list[RawTOTPCode] = []
    if expected_otp_type is not None:
        raw_rows = await app.DATABASE.otp.get_raw_otp_codes(
            organization_id=organization_id,
            totp_identifier=totp_identifier,
            workflow_run_id=workflow_run_id,
            include_unscoped_workflow_run=workflow_run_id is not None,
            created_after=created_after,
            excluded_ids={row_id for row_id, otp_type in context.misses if otp_type == expected_otp_type},
        )
    context.seen_row_ids.update(row.totp_code_id for row in totp_codes)
    context.seen_row_ids.update(row.totp_code_id for row in raw_rows)
    context.store_queried = True

    # The parsed repository groups run-scoped rows ahead of unscoped forwarded
    # messages, and raw rows come from a separate query. Re-establish global
    # recency across both sets: a resend may invalidate an older link or code
    # regardless of its scope or initial parse status.
    candidates: list[tuple[TOTPCode | RawTOTPCode, bool]] = [
        *((row, False) for row in totp_codes),
        *((row, True) for row in raw_rows),
    ]
    candidates.sort(key=lambda candidate: candidate[0].created_at, reverse=True)
    # A lookup for a forwarding address also finds group mail, which is filed under the group. Where folders or roles
    # limit credentials, one on the group keeps that mail, because this run was checked for the asked address only.
    groups = {normalize_identifier(row.totp_identifier) for row, _ in candidates if "@" in row.totp_identifier}
    kept_groups: set[str] = set()
    for group in groups - {normalize_identifier(totp_identifier)}:
        try:
            await app.AGENT_FUNCTION.enforce_task_totp_credential_use(None, organization_id, group)
        except PermissionError:
            kept_groups.add(group)
    kept_row_ids = {
        row.totp_code_id for row, _ in candidates if normalize_identifier(row.totp_identifier) in kept_groups
    }
    candidates = [row for row in candidates if row[0].totp_code_id not in kept_row_ids]
    # A wait outlasts the lookup window, so a kept row still counts later; one that only a failed check kept does not.
    context.other_credential_row_ids |= kept_row_ids
    context.other_credential_row_ids -= {row.totp_code_id for row, _ in candidates}
    # Each save of an agent makes a new version, so a code and a waiting run of one agent may name different ones.
    versions = {row.workflow_id for row, _ in candidates if row.workflow_id} - {workflow_id}
    if workflow_run_id and (unknown_versions := versions - context.named_versions.keys()):
        own_versions = await app.DATABASE.otp.get_workflow_ids_of_run_agents(
            organization_id=organization_id, workflow_run_id=workflow_run_id, workflow_ids=unknown_versions
        )
        context.named_versions.update({version: version in own_versions for version in unknown_versions})
    other_agents_versions = {version for version in versions if not context.named_versions.get(version)}
    # A message without a result is read again after all others, one per tick and the newest first, so it delays no
    # first reading. An older message whose code is stored, or is found at its first reading, still wins over it.
    walk = [(row, is_raw, False) for row, is_raw in candidates]
    if may_reread:
        walk += [
            (row, is_raw, True)
            for row, is_raw in candidates
            if (row.totp_code_id, expected_otp_type) in context.readings
        ]
    attempts = 0
    surfacing = surface_magic_link
    for row, is_raw, is_reread in walk:
        if (
            (row.workflow_run_id and workflow_run_id and row.workflow_run_id != workflow_run_id)
            # A task without a run has no agent to compare, so a code that names this task reaches it anyway.
            or (row.workflow_id in other_agents_versions and (workflow_run_id or not row.task_id))
            or (row.task_id and row.task_id != task_id)
        ):
            context.other_run_row_ids.add(row.totp_code_id)
            continue
        if row.expired_at and row.expired_at < datetime.utcnow():
            context.expired_row_ids.add(row.totp_code_id)
            continue
        link_to_surface: OTPValue | None = None
        if not is_raw:
            parsed_row = row
            stored_otp_value = _exclude_rejected_otp(
                OTPValue(value=parsed_row.code, type=parsed_row.otp_type),
                rejected_code_hash,
                multi_field_expected_digits,
                task_id=task_id,
            )
            if stored_otp_value is None:
                if _matches_rejected_code(parsed_row.code, rejected_code_hash):
                    context.rejected_row_ids.add(row.totp_code_id)
                continue
            if expected_otp_type is None or stored_otp_value.get_otp_type() == expected_otp_type:
                if not _forwarded_magic_link_matches_task_site(stored_otp_value, parsed_row.source, task_url):
                    continue
                context.delivered_row = parsed_row
                return stored_otp_value
            context.observed_otp_types.add(stored_otp_value.get_otp_type())
            # The text of a code that a person typed is the code itself: a reparse would only show it to a model.
            only_typed_code = (
                hide_typed_code
                and parsed_row.source == TYPED_IN_APP_SOURCE
                and stored_otp_value.get_otp_type() == OTPType.TOTP
                and (parsed_row.content or "").strip() == parsed_row.code
            )
            if surfacing is not None and parsed_row.code in surfacing.spent_values:
                # Every link older than one the caller already opened or passed over is stale: a resend replaced it.
                surfacing = None
            if _surfaceable_link(
                parsed_row,
                surfacing,
                task_id=task_id,
                workflow_run_id=workflow_run_id,
                expected_otp_type=expected_otp_type,
            ) and _forwarded_magic_link_matches_task_site(stored_otp_value, parsed_row.source, task_url):
                link_to_surface = stored_otp_value
                # A bare link has no code in it to find, so the reparse below could only miss.
                if not parsed_row.content or looks_like_magic_link(parsed_row.content):
                    return link_to_surface
            if not parsed_row.content or only_typed_code:
                continue
        if expected_otp_type is None:
            continue
        cache_key = (row.totp_code_id, expected_otp_type)
        if cache_key in context.misses or is_reread != (cache_key in context.readings):
            continue
        if attempts >= (1 if is_reread else _RAW_OTP_REPARSE_LIMIT):
            # Defer unchecked newer content to the next tick instead of
            # returning a potentially invalidated older value.
            return None
        attempts += 1
        try:
            otp_value = await parse_otp_login(
                row.content,
                organization_id,
                enforced_otp_type=expected_otp_type,
                reading=context.readings[cache_key] + 1,
            )
        except Exception as e:
            LOG.warning(
                "Raw OTP reparse failed" if is_raw else "Parsed OTP content reparse failed",
                totp_code_id=row.totp_code_id,
                otp_type=expected_otp_type,
                exception_type=type(e).__name__,
            )
            # Do not return an older value after a transient failure: a newer
            # message may have invalidated it. Leave this row uncached so the
            # next polling tick retries the newest content.
            return None
        if otp_value is None or otp_value.get_otp_type() != expected_otp_type:
            context.readings[cache_key] += 1
            if context.readings[cache_key] >= _STORED_OTP_MAX_READINGS:
                context.misses.add(cache_key)
            if otp_value is not None:
                context.observed_otp_types.add(otp_value.get_otp_type())
            if link_to_surface is not None:
                return link_to_surface
            continue
        if not _forwarded_magic_link_matches_task_site(otp_value, row.source, task_url):
            context.misses.add(cache_key)
            continue
        if _matches_rejected_code(otp_value.value, rejected_code_hash):
            context.rejected_row_ids.add(row.totp_code_id)
        otp_value = _exclude_rejected_otp(otp_value, rejected_code_hash, multi_field_expected_digits, task_id=task_id)
        if otp_value is None:
            context.misses.add(cache_key)
            if link_to_surface is not None:
                return link_to_surface
            continue
        if is_raw:
            await app.DATABASE.otp.promote_raw_otp_code(
                totp_code_id=row.totp_code_id,
                organization_id=organization_id,
                code=otp_value.value,
                otp_type=expected_otp_type,
            )
            LOG.info(
                "Promoted raw OTP content",
                organization_id=organization_id,
                totp_code_id=row.totp_code_id,
                otp_type=expected_otp_type,
                content_length=len(row.content),
            )
        else:
            LOG.info(
                "Reparsed stored OTP content",
                organization_id=organization_id,
                totp_code_id=row.totp_code_id,
                otp_type=expected_otp_type,
                content_length=len(row.content),
            )
        context.delivered_row = row
        return otp_value
    return None

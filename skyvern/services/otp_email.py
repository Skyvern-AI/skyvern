from __future__ import annotations

from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Protocol, TypeAlias

import httpx
from google.oauth2.credentials import Credentials

from skyvern.exceptions import MailboxProvider
from skyvern.forge.sdk.schemas.totp_codes import OTPType
from skyvern.forge.sdk.services import google_gmail_service, google_oauth_service, microsoft_oauth_service
from skyvern.services.email import outlook
from skyvern.utils.email_validation import SAFE_EMAIL_ADDRESS_PATTERN

if TYPE_CHECKING:
    from skyvern.forge.agent_functions import AgentFunction
    from skyvern.forge.sdk.schemas.google_oauth import GoogleOAuthCredentialBase
    from skyvern.forge.sdk.schemas.microsoft_oauth import MicrosoftOAuthCredentialBase

    MailboxCredential: TypeAlias = GoogleOAuthCredentialBase | MicrosoftOAuthCredentialBase

MAX_SEEN_EMAIL_MESSAGE_IDS = 500
MAX_HYDRATION_FAILURE_WITHHOLDS = 2
SEO_PERSONAL_MAILBOX_REASON = "This SEO run can read codes only from a shared mailbox; choose a shared account."
_HYDRATION_FAILURE_COUNTS_STATE_KEY = "gmail_hydration_failure_counts"


@dataclass(frozen=True)
class EmailOTPCandidate:
    message_id: str
    content: str


class EmailOTPSearchError(Exception):
    def __init__(
        self,
        message: str,
        *,
        source: str,
        status: int | None = None,
        code: str | None = None,
    ) -> None:
        super().__init__(message)
        self.source = source
        self.status = status
        self.code = code


@dataclass
class EmailOTPSourceContext:
    """Per-source polling cache passed through the AgentFunction hook."""

    credential_ids: list[str] | None = None
    credential_ids_loaded_at: datetime | None = None
    # Set while a refresh is in flight and left set if it never returns, so an empty cached list is
    # not reported as a current absence of inboxes.
    credential_list_refresh_failed: bool = False
    last_searched_at_by_credential: dict[str, datetime] = field(default_factory=dict)
    # Credentials whose most recent search raised. Cleared once a search returns, so a wait that
    # ends here can say the mailbox was unreachable rather than empty.
    failed_credential_ids: set[str] = field(default_factory=set)
    # Credentials whose search returned at least once. A wait cancelled mid-search leaves the
    # credential out of here, which is the only way to tell an unfinished search from an empty one.
    completed_credential_ids: set[str] = field(default_factory=set)
    # Candidates the parser rejected. They are deliberately left out of seen_message_keys so a later
    # tick retries them, so this is keyed by message to keep a retried one from counting twice.
    unreadable_message_keys: set[tuple[str, str]] = field(default_factory=set)
    # Spam messages that failed the sender check in each credential's latest search, a lower bound when that
    # search fails or times out. They are never read.
    spam_refused_by_credential: dict[str, int] = field(default_factory=dict)
    seen_message_keys: set[tuple[str, str]] = field(default_factory=set)
    seen_message_key_order: deque[tuple[str, str]] = field(default_factory=deque)
    # Eviction is recorded rather than inferred from the set size: the cap spans every credential,
    # so filtering to the connected ones can leave a count below it that is still a lower bound.
    messages_evicted: bool = False
    # Set by the same list call as credential_ids, so it can lag a reconnect by one refresh interval.
    needs_reconnect_count: int = 0
    mailboxes: MailboxConnections | None = field(default=None, repr=False)
    # Set by a source a deployment adds, naming it in wait diagnostics; the built-in sources are named there.
    label: str | None = None
    # Set by a source whose access changed after the run started, so only a new run can read that inbox.
    rerun_required: bool = False
    # Set by a source that applies to this step but holds no permission to read any inbox for it.
    permission_missing: bool = False
    provider_state: dict[str, dict] = field(default_factory=dict)
    spam_sender_site: str | None = None
    get_private_recipient: google_gmail_service.PrivateRecipientLookup | None = field(default=None, repr=False)

    async def load_mailboxes(self, organization_id: str, provider: MailboxProvider) -> list[str]:
        self.mailboxes = await mailbox_connections(organization_id, provider)
        self.needs_reconnect_count = len(self.mailboxes.lost)
        return self.mailboxes.active_ids

    def has_seen_message(self, credential_id: str, message_id: str) -> bool:
        return (credential_id, message_id) in self.seen_message_keys

    def seen_message_ids_for_credential(self, credential_id: str) -> set[str]:
        return {
            message_id
            for candidate_credential_id, message_id in self.seen_message_keys
            if candidate_credential_id == credential_id
        }

    def remember_message(self, credential_id: str, message_id: str) -> None:
        key = (credential_id, message_id)
        if key in self.seen_message_keys:
            return
        self.seen_message_keys.add(key)
        self.seen_message_key_order.append(key)
        while len(self.seen_message_key_order) > MAX_SEEN_EMAIL_MESSAGE_IDS:
            self.seen_message_keys.discard(self.seen_message_key_order.popleft())
            self.messages_evicted = True


@dataclass
class EmailOTPVerificationContext:
    """Whole-poll cache: one EmailOTPSourceContext per source name."""

    per_source: dict[str, EmailOTPSourceContext] = field(default_factory=dict)
    gmail_restriction_reason: str | None = None
    spam_sender_site: str | None = None
    # Types seen but rejected for not matching the caller's expected_otp_type. A rejected
    # message is never persisted, so this is the only surviving record that a wrong-verb
    # caller waited out its budget while the other kind of OTP was sitting in the inbox.
    observed_otp_types: set[OTPType] = field(default_factory=set)
    # The caller has already named this login's lost mailbox, so the poll now waits its whole time for a person's code.
    lost_mailbox_reported: bool = False

    def for_source(self, source_name: str) -> EmailOTPSourceContext:
        context = self.per_source.get(source_name)
        if context is None:
            context = self.per_source[source_name] = EmailOTPSourceContext(spam_sender_site=self.spam_sender_site)
        return context


class EmailOTPSource(Protocol):
    name: str

    async def list_credential_ids(self, organization_id: str, context: EmailOTPSourceContext) -> list[str]: ...

    async def search_recent_otp_messages(
        self,
        *,
        organization_id: str,
        credential_id: str,
        totp_identifier: str,
        created_after: datetime | None,
        max_results: int,
        context: EmailOTPSourceContext,
        client: httpx.AsyncClient,
    ) -> list[EmailOTPCandidate]: ...


class _GoogleCredentialGetter(Protocol):
    async def __call__(
        self,
        organization_id: str,
        credential_id: str,
        required_scopes: list[str] | None = None,
        rejected_token: str | None = None,
    ) -> Credentials | None: ...


class _MicrosoftCredentialGetter(Protocol):
    async def __call__(
        self,
        organization_id: str,
        credential_id: str,
        required_scopes: list[str] | None = None,
        *,
        force_refresh: bool = False,
    ) -> str | None: ...


def _mailbox_address(address: str) -> str:
    local, _, domain = address.strip().casefold().partition("@")
    return f"{local.partition('+')[0]}@{domain}"


@dataclass(frozen=True, repr=False)
class MailboxConnections:
    provider: MailboxProvider
    active_ids: list[str]
    active_addresses: set[str]
    lost: list[MailboxCredential]


async def mailbox_connections(organization_id: str, provider: MailboxProvider) -> MailboxConnections:
    """Active inbox IDs and connections that need reconnecting, newest first."""
    rows: Sequence[MailboxCredential]
    if provider == "gmail":
        rows = [
            row
            for row in await google_oauth_service.get_visible_credentials_for_org(organization_id)
            if google_oauth_service.has_required_scopes(row.scopes_granted, google_oauth_service.GOOGLE_GMAIL_SCOPES)
        ]
    else:
        rows = [
            row
            for row in await microsoft_oauth_service.get_visible_credentials_for_org(organization_id)
            if microsoft_oauth_service.has_required_scopes(row.scopes_granted, ["Mail.Read"])
        ]

    active_ids: list[str] = []
    active_addresses: set[str] = set()
    inactive: list[MailboxCredential] = []
    for credential in rows:
        if credential.state == google_oauth_service.STATE_ACTIVE:
            active_ids.append(credential.id)
            if credential.email_address:
                active_addresses.add(_mailbox_address(credential.email_address))
        else:
            inactive.append(credential)
    lost = [
        row for row in inactive if not row.email_address or _mailbox_address(row.email_address) not in active_addresses
    ]
    return MailboxConnections(provider, active_ids, active_addresses, lost)


def find_lost_mailbox(
    address: str, connections: Sequence[MailboxConnections], *, provider: MailboxProvider | None = None
) -> tuple[MailboxProvider, MailboxCredential] | None:
    if not SAFE_EMAIL_ADDRESS_PATTERN.fullmatch(address.strip()):
        return None
    mailbox = _mailbox_address(address)
    if any(mailbox in group.active_addresses for group in connections):
        return None
    for group in connections:
        if provider is not None and group.provider != provider:
            continue
        for row in group.lost:
            if row.email_address and _mailbox_address(row.email_address) == mailbox:
                return group.provider, row
    return None


class GmailOTPSource:
    name = "gmail"

    def __init__(self, get_credentials: _GoogleCredentialGetter) -> None:
        self._get_credentials = get_credentials

    async def list_credential_ids(self, organization_id: str, context: EmailOTPSourceContext) -> list[str]:
        return await context.load_mailboxes(organization_id, "gmail")

    async def search_recent_otp_messages(
        self,
        *,
        organization_id: str,
        credential_id: str,
        totp_identifier: str,
        created_after: datetime | None,
        max_results: int,
        context: EmailOTPSourceContext,
        client: httpx.AsyncClient,
    ) -> list[EmailOTPCandidate]:
        excluded_message_ids = context.seen_message_ids_for_credential(credential_id)
        rejected_token: str | None = None
        while True:
            credentials = await self._get_credentials(
                organization_id=organization_id,
                credential_id=credential_id,
                required_scopes=list(google_oauth_service.GOOGLE_GMAIL_SCOPES),
                rejected_token=rejected_token,
            )
            if not credentials or not credentials.token:
                # Google may have just ended this connection, so the next tick reads the list again.
                context.credential_ids_loaded_at = None
                raise EmailOTPSearchError("no usable Gmail credentials", source=self.name)
            counts = google_gmail_service.GmailOTPSearchCounts()
            try:
                candidates = await google_gmail_service.search_recent_otp_messages(
                    access_token=credentials.token,
                    totp_identifier=totp_identifier,
                    created_after=created_after,
                    max_results=max_results,
                    client=client,
                    excluded_message_ids=excluded_message_ids,
                    spam_sender_site=context.spam_sender_site,
                    get_private_recipient=context.get_private_recipient,
                    counts=counts,
                )
                break
            except google_gmail_service.GmailAPIError as exc:
                if exc.status != 401 or rejected_token:
                    raise EmailOTPSearchError(
                        str(exc),
                        source=self.name,
                        status=exc.status,
                        code=exc.code,
                    ) from exc
                rejected_token = credentials.token
        context.spam_refused_by_credential[credential_id] = (
            counts.spam_listed - counts.sender_check_passed - counts.private_recipient_matched
        )
        withhold_counts: dict[str, int] = context.provider_state.setdefault(credential_id, {}).setdefault(
            _HYDRATION_FAILURE_COUNTS_STATE_KEY, {}
        )
        results: list[EmailOTPCandidate] = []
        for candidate in candidates:
            if candidate.message_id in excluded_message_ids:
                continue
            if candidate.hydration_failed:
                withholds = withhold_counts.get(candidate.message_id, 0)
                if withholds < MAX_HYDRATION_FAILURE_WITHHOLDS:
                    # Withhold while hydration can still recover, then degrade to parsing
                    # the assembled content so a permanent failure cannot stall the poll.
                    withhold_counts[candidate.message_id] = withholds + 1
                    continue
            results.append(
                EmailOTPCandidate(
                    message_id=candidate.message_id,
                    content=candidate.content,
                )
            )
        return results


class OutlookOTPSource:
    name = "outlook"

    def __init__(self, get_credentials: _MicrosoftCredentialGetter) -> None:
        self._get_credentials = get_credentials

    async def list_credential_ids(self, organization_id: str, context: EmailOTPSourceContext) -> list[str]:
        return await context.load_mailboxes(organization_id, "outlook")

    async def search_recent_otp_messages(
        self,
        *,
        organization_id: str,
        credential_id: str,
        totp_identifier: str,
        created_after: datetime | None,
        max_results: int,
        context: EmailOTPSourceContext,
        client: httpx.AsyncClient,
    ) -> list[EmailOTPCandidate]:
        excluded_message_ids = context.seen_message_ids_for_credential(credential_id)
        force_refresh = False
        while True:
            access_token = await self._get_credentials(
                organization_id=organization_id,
                credential_id=credential_id,
                required_scopes=["Mail.Read"],
                force_refresh=force_refresh,
            )
            if not access_token:
                context.credential_ids_loaded_at = None
                raise EmailOTPSearchError("no usable Outlook credentials", source=self.name)
            try:
                candidates = await outlook.search_recent_otp_messages(
                    access_token=access_token,
                    totp_identifier=totp_identifier,
                    created_after=created_after,
                    max_results=max_results,
                    client=client,
                    state=context.provider_state.setdefault(credential_id, {}),
                    excluded_message_ids=excluded_message_ids,
                )
                break
            except outlook.OutlookAPIError as exc:
                if exc.status != 401 or force_refresh:
                    raise EmailOTPSearchError(
                        str(exc),
                        source=self.name,
                        status=exc.status,
                        code=exc.code,
                    ) from exc
                force_refresh = True
        return [
            EmailOTPCandidate(
                message_id=candidate.message_id,
                content=candidate.content,
            )
            for candidate in candidates
        ]


def build_email_otp_sources(agent_function: AgentFunction) -> list[EmailOTPSource]:
    return [
        GmailOTPSource(agent_function.get_google_workspace_credentials),
        OutlookOTPSource(agent_function.get_microsoft_credentials),
        *agent_function.get_extra_email_otp_sources(),
    ]

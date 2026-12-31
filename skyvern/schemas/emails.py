import re
from collections.abc import Mapping
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated, NamedTuple

from pydantic import AfterValidator, BaseModel, Field

DEFAULT_EMAIL_SENDER = "hello@skyvern.com"
GMAIL_ORGANIZE_UNCERTAIN_ERROR_CODE = "gmail_organize_uncertain"
GMAIL_TRIGGER_EMAIL_UNAVAILABLE_ERROR_CODE = "gmail_trigger_email_unavailable"
OUTLOOK_TRIGGER_EMAIL_UNAVAILABLE_ERROR_CODE = "outlook_trigger_email_unavailable"


class OutlookTriggerEmail(NamedTuple):
    message_id: str
    # The ID of the folder in which the trigger found the email, or a well-known name such as `inbox`.
    folder_id: str
    counts_only: bool


class EmailBodyFormat(StrEnum):
    TEXT = "text"
    HTML = "html"


class EmailTransport(StrEnum):
    SMTP = "smtp"
    GMAIL = "gmail"
    OUTLOOK = "outlook"


class GmailHopRefusal(StrEnum):
    """Why a run got no capability for a connected Gmail account, recorded per block when the run is prepared."""

    run_not_supported = "run_not_supported"
    account_unavailable = "account_unavailable"
    resave_required = "resave_required"
    owner_unconfirmed = "owner_unconfirmed"
    ember_test_run = "copilot_test_run"
    organize_unavailable = "organize_unavailable"
    organize_scope_required = "organize_scope_required"
    trigger_email_unavailable = "trigger_email_unavailable"


CONNECTED_ACCOUNT_RESAVE_REASON = (
    "This Gmail account can be used only by whoever last saved this workflow and every workflow that triggered it. "
    "Have the person this run belongs to open and save each of them — for a schedule, whoever last created or changed "
    "the schedule; for an event trigger, whoever last changed its mapping or secret."
)
CONNECTED_ACCOUNT_OWNER_UNCONFIRMED_REASON = (
    "This Gmail account was not used because Skyvern could not confirm the person this run acts for. That person "
    "(who started the run, or last changed its schedule or trigger) must still be a member, and a Trigger block may pass "
    "this workflow only its own inputs. If both hold, run it again."
)

CONNECTED_ACCOUNT_EMBER_TEST_RUN_REASON = (
    "Ember test runs can't use this {provider} account, including runs started with Test end-to-end; save the"
    " workflow and run it to use this account."
)


class EmailOrganizeAction(StrEnum):
    """One change an Email Inbox block applies to every email it matched."""

    LABEL = "label"
    ARCHIVE = "archive"
    MOVE = "move"
    MARK_READ = "mark_read"


# Actions that name a target label; the rest must not.
ORGANIZE_ACTIONS_WITH_LABEL = frozenset({EmailOrganizeAction.LABEL, EmailOrganizeAction.MOVE})


def normal_sender(entry: str) -> str:
    """The one form in which a kept sender is checked, stored, and compared."""
    return entry.strip().lower().removeprefix("@")


# Lowercase, and only what a sender can hold: a comma, a bracket, "mailto:" or a star would never match any email.
EMAIL_SENDER_OR_DOMAIN = re.compile(
    r"(?:[\w.!#$%&'+/=?^`|~-]+@)?(?:[a-z0-9_](?:[a-z0-9_-]*[a-z0-9_])?\.)+[a-z](?:[a-z0-9-]*[a-z0-9])?"
)
GMAIL_SYSTEM_LABELS = frozenset({"INBOX", "SENT", "DRAFT", "SPAM", "TRASH", "STARRED", "IMPORTANT", "UNREAD"})
GMAIL_IMMUTABLE_LABELS = frozenset({"SENT", "DRAFT"})
GMAIL_ORGANIZE_FORBIDDEN_TARGETS = GMAIL_IMMUTABLE_LABELS | {"SPAM", "TRASH"}
OUTLOOK_ORGANIZE_FORBIDDEN_FOLDERS = frozenset({"deleteditems", "junkemail", "drafts", "sentitems", "outbox"})
OUTLOOK_ORGANIZE_FORBIDDEN_TARGETS = OUTLOOK_ORGANIZE_FORBIDDEN_FOLDERS | {"deleted items", "junk email", "sent items"}
OUTLOOK_ORGANIZE_FORBIDDEN_REASON = "Deleted Items, Junk Email, Drafts, Sent Items and Outbox cannot be move targets."
ORGANIZE_MESSAGE_ID_REASON = (
    "Label, archive, move and mark-read steps cannot take a message ID: a typed ID or one from run data could change "
    "any email in the mailbox. To change the email that started the run, turn on Use the email that started this "
    "agent (`trigger_email: true`)."
)
TRIGGER_EMAIL_NATIVE_ONLY_REASON = "trigger_email needs a native Gmail or Outlook account"
INBOX_FILTER_FIELDS = ("unread_only", "skip_label", "received_since_run_start", "received_after", "max_wait_seconds")
INBOX_FILTERS_WITH_ONE_EMAIL_REASON = (
    "Unread only, skip label, received after and wait search the inbox, so they do not apply to one email: remove the "
    "message ID, or turn off Use the email that started this agent."
)
SKIP_KNOWN_SENDERS_REASON = (
    "Leave people you know alone works on a step that organizes email in a Gmail or Outlook account connected on "
    "the Integrations page."
)
CHECKED_LABEL_REASON = (
    "checked_label needs a prompt, a time bound (received_after or newer_than_days), and a step that organizes email in "
    "a Gmail account connected on the Integrations page. It does not go with trigger_email, received_since_run_start, "
    "skip_label, max_wait_seconds or download_attachments."
)
CHECKED_LABEL_NAME_REASON = (
    "checked_label must be the literal name of a Gmail label that a person made, and not the label or folder that this "
    "step uses already."
)
RECEIVED_AFTER_UNPARSEABLE_REASON = (
    "Received after is not a date and time. Use ISO 8601, such as 2026-12-07T09:00:00-08:00."
)


def is_gmail_system_label(label: str) -> bool:
    normalized = label.upper()
    return normalized in GMAIL_SYSTEM_LABELS or normalized.startswith("CATEGORY_")


def sets_inbox_filter(values: Mapping[str, object]) -> bool:
    # `is False`, not `== False`: a wait of 0 is set (and refused), not unset.
    return any(
        (value := values.get(name)) is not None and value is not False and value != "" for name in INBOX_FILTER_FIELDS
    )


def parse_received_after(value: str) -> datetime | None:
    """An ISO 8601 date and time in UTC; one with no offset is read as UTC."""
    try:
        parsed = datetime.fromisoformat(value.strip())
        return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


class GmailSendOutcome(StrEnum):
    ACCEPTED = "accepted"
    FAILED = "failed"
    UNKNOWN = "unknown"


class GmailSendErrorCode(StrEnum):
    CONFIGURATION = "configuration"
    MISSING_SCOPE = "missing_scope"
    RECONNECT = "reconnect"
    NO_RECIPIENTS = "no_recipients"
    INVALID_RECIPIENT = "invalid_recipient"
    INVALID_HEADER = "invalid_header"
    ATTACHMENT_INVALID = "attachment_invalid"
    ATTACHMENT_TOO_LARGE = "attachment_too_large"
    TEMPLATE_ERROR = "template_error"
    PROVIDER_REJECTED = "provider_rejected"
    RATE_LIMITED = "rate_limited"
    OUTCOME_UNKNOWN = "outcome_unknown"
    INTERNAL_ERROR = "internal_error"


def _replace_unpaired_surrogates(text: str) -> str:
    # Provider JSON can carry lone surrogates, which Postgres JSONB output rejects.
    return text.encode("utf-8", "replace").decode("utf-8")


ProviderText = Annotated[str, AfterValidator(_replace_unpaired_surrogates)]


class EmailAttachment(BaseModel):
    name: ProviderText
    mime_type: str | None = None
    size: int | None = None
    attachment_id: str | None = None
    is_inline: bool = Field(default=False, exclude=True)
    # Gmail stores small attachment bytes in body.data instead of issuing an attachmentId.
    embedded_data: str | None = Field(default=None, exclude=True, repr=False)
    # Opaque proof, issued with the listing, that a connected-account download targets a listed attachment.
    download_grant: str | None = Field(default=None, exclude=True, repr=False)


class EmailMessage(BaseModel):
    id: str
    thread_id: str | None = None
    subject: ProviderText = ""
    from_email: ProviderText = ""
    # A Google Group can put its own address in From; this is who sent the email to the group.
    group_sender_email: ProviderText | None = Field(default=None, exclude=True)
    is_from_colleague: bool = Field(default=False, exclude=True)
    headers: list[tuple[str, str]] = Field(default_factory=list, exclude=True, repr=False)
    from_name: ProviderText | None = None
    to: list[ProviderText] = Field(default_factory=list)
    cc: list[ProviderText] = Field(default_factory=list)
    date: str | None = None
    snippet: ProviderText = ""
    body_text: ProviderText = ""
    body_html: ProviderText | None = None
    has_attachments: bool | None = None
    attachments: list[EmailAttachment] = Field(default_factory=list)
    # Provider error code when attachments were requested but could not all be listed.
    attachment_list_error: str | None = Field(default=None, exclude=True)
    is_read: bool = True
    categories: list[str] = Field(default_factory=list, exclude=True)
    parent_folder_id: str | None = Field(default=None, exclude=True)
    web_link: str | None = None
    # Opaque proof, issued with a connected-account listing, that an organize call targets a listed email.
    organize_grant: str | None = Field(default=None, exclude=True, repr=False)
    # The same for a call that only adds the step's checked label. An email that must stay has this grant alone.
    check_grant: str | None = Field(default=None, exclude=True, repr=False)
    keep_rule: str | None = Field(default=None, exclude=True)

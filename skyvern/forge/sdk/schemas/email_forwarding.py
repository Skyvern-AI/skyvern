import json
import re
from datetime import datetime
from enum import StrEnum
from typing import Literal

import structlog
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from skyvern.forge.sdk.db.models import OrganizationInboundEmailModel
from skyvern.forge.sdk.encrypt.base import TokenDecryptionError
from skyvern.forge.sdk.encrypt.totp_fields import decrypt_totp_field
from skyvern.utils.email_validation import SAFE_EMAIL_ADDRESS_PATTERN, normalize_email_address

_MAX_EMAIL_ADDRESS_BYTES = 254
_SENDER_ALLOWLIST_ENTRY_PATTERN = re.compile(
    r"(?:[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@)?"
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    r"(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
)


class ForwardingMatchMode(StrEnum):
    DEDICATED = "dedicated"
    ORIGINAL_RECIPIENT = "original_recipient"
    # The Google Groups X-Original-Sender header, else From, never a registered forwarding address.
    ORIGINAL_SENDER = "original_sender"
    # An identifier an LLM reads from the email by the address's identifier_instruction, else the address.
    EXTRACTED = "extracted"


class ForwardingAddressStatus(StrEnum):
    PENDING = "pending"
    ACTIVE = "active"
    DISABLED = "disabled"
    REVOKED = "revoked"


class ManagedAddressSetup(BaseModel):
    """Whether a saved login receives its codes at a live Skyvern address. Never carries the address."""

    status: Literal["ready", "setup_required", "unavailable"]
    reason: (
        Literal[
            "address_detached",
            "other_code_method",
            "not_offered",
            "plan",
            "role_denied",
            "login_not_accessible",
            "login_read_only",
            "address_disabled",
            "address_revoked",
            "address_limit",
            "check_failed",
        ]
        | None
    ) = None
    code_method: Literal["authenticator", "email", "text", "none", "unknown"] = "unknown"


class InboundEmailCategory(StrEnum):
    OTP = "otp"
    PROVIDER_CONFIRMATION = "provider_confirmation"
    DROPPED_SPAM = "dropped_spam"
    DROPPED_OTHER = "dropped_other"


def _validated_email_address(value: str) -> str:
    normalized = normalize_email_address(value)
    if len(normalized.encode("utf-8")) > _MAX_EMAIL_ADDRESS_BYTES or not SAFE_EMAIL_ADDRESS_PATTERN.fullmatch(
        normalized
    ):
        raise ValueError("email_address must be a valid address no longer than 254 bytes")
    return normalized


class EmailConfigCreate(BaseModel):
    daily_inbound_cap: int = Field(default=500, ge=1, le=100_000)
    drop_flagged_spam: bool = True


class EmailConfig(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    email_config_id: str
    organization_id: str
    mode: str
    daily_inbound_cap: int
    drop_flagged_spam: bool
    created_at: datetime
    modified_at: datetime


class EmailConfigInternal(EmailConfig):
    webhook_secret_hash: str | None


class EmailConfigWithSecret(EmailConfig):
    receiver_url: str


_FULL_ADDRESS_PATTERN = re.compile(r"[^@\s]+@[^@\s]+")
# The allowlist names the relay group so mail sent straight to the address is dropped; it filters, not authenticates.
ORIGINAL_SENDER_ALLOWLIST_REQUIRED = (
    "match_mode=original_sender or extracted requires a sender_allowlist of full addresses naming the relay group"
)


IDENTIFIER_INSTRUCTION_MAX_LENGTH = 500
EXTRACTED_INSTRUCTION_REQUIRED = "match_mode=extracted requires an identifier_instruction"
IDENTIFIER_INSTRUCTION_MODE_ONLY = "identifier_instruction can only be used with match_mode=extracted"


def validate_match_mode_settings(
    match_mode: str, sender_allowlist: list[str] | None, identifier_instruction: str | None
) -> None:
    if match_mode in (ForwardingMatchMode.ORIGINAL_SENDER, ForwardingMatchMode.EXTRACTED) and not (
        original_sender_allowlist_valid(sender_allowlist)
    ):
        raise ValueError(ORIGINAL_SENDER_ALLOWLIST_REQUIRED)
    if match_mode == ForwardingMatchMode.EXTRACTED and not (identifier_instruction or "").strip():
        raise ValueError(EXTRACTED_INSTRUCTION_REQUIRED)
    if match_mode != ForwardingMatchMode.EXTRACTED and identifier_instruction is not None:
        raise ValueError(IDENTIFIER_INSTRUCTION_MODE_ONLY)


def original_sender_allowlist_valid(sender_allowlist: list[str] | None) -> bool:
    return bool(sender_allowlist) and all(
        _FULL_ADDRESS_PATTERN.fullmatch(entry.strip()) for entry in sender_allowlist or []
    )


class ForwardingAddressCreate(BaseModel):
    email_config_id: str
    email_address: str
    credential_id: str | None = None
    match_mode: ForwardingMatchMode = ForwardingMatchMode.DEDICATED
    sender_allowlist: list[str] | None = Field(
        default=None,
        max_length=50,
        description=(
            "Anti-noise filter over the sender-asserted From/Return-Path values, matched as "
            "exact addresses or registrable domains. It is not an authentication boundary: "
            "forwarded mail preserves whatever the original hop asserted, and this receiver "
            "does not verify DKIM/SPF itself. Authenticity comes from the secret receiver URL "
            "and the registered-address lookup."
        ),
    )
    identifier_instruction: str | None = Field(default=None, max_length=IDENTIFIER_INSTRUCTION_MAX_LENGTH)

    @field_validator("email_address")
    @classmethod
    def validate_email_address(cls, value: str) -> str:
        return _validated_email_address(value)

    @field_validator("sender_allowlist")
    @classmethod
    def normalize_allowlist(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        normalized: list[str] = []
        for entry in value:
            if len(entry) > 253:
                raise ValueError("sender_allowlist entries cannot exceed 253 characters")
            if any(ord(char) < 32 or ord(char) == 127 for char in entry):
                raise ValueError("sender_allowlist entries cannot contain control characters")
            normalized_entry = entry.strip().casefold().lstrip("@")
            if not normalized_entry:
                raise ValueError("sender_allowlist entries cannot be empty")
            if not _SENDER_ALLOWLIST_ENTRY_PATTERN.fullmatch(normalized_entry):
                raise ValueError("sender_allowlist entries must be valid domains or email addresses")
            normalized.append(normalized_entry)
        return list(dict.fromkeys(normalized))

    @field_validator("identifier_instruction")
    @classmethod
    def strip_identifier_instruction(cls, value: str | None) -> str | None:
        return value.strip() or None if value is not None else None

    @model_validator(mode="after")
    def validate_credential_match_mode(self) -> "ForwardingAddressCreate":
        if self.credential_id is not None and self.match_mode != ForwardingMatchMode.DEDICATED:
            raise ValueError(f"credential_id cannot be used with match_mode={self.match_mode}")
        validate_match_mode_settings(self.match_mode, self.sender_allowlist, self.identifier_instruction)
        return self


class ForwardingAddressRotate(BaseModel):
    email_address: str

    @field_validator("email_address")
    @classmethod
    def validate_email_address(cls, value: str) -> str:
        return _validated_email_address(value)


class ForwardingAddress(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    forwarding_address_id: str
    organization_id: str
    email_config_id: str
    email_address: str
    org_slug: str
    match_mode: ForwardingMatchMode
    credential_id: str | None
    sender_allowlist: list[str] | None
    identifier_instruction: str | None = None
    status: ForwardingAddressStatus
    last_received_at: datetime | None
    has_pending_confirmation: bool = False
    created_at: datetime
    modified_at: datetime


class ForwardingAddressRotation(BaseModel):
    revoked: ForwardingAddress
    replacement: ForwardingAddress


class InboundEmail(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    inbound_email_id: str
    organization_id: str
    forwarding_address_id: str
    external_message_id: str | None
    from_address: str
    original_recipient: str | None
    original_sender: str | None = None
    subject: str
    body_text: str
    links: list[dict[str, str]]
    category: InboundEmailCategory
    verdicts: dict[str, str] | None
    totp_code_id: str | None
    created_at: datetime


class ForwardedMailSender(BaseModel):
    sender: str
    original_recipient: str | None
    forwarding_address: str
    origin_check: str | None


UNDECRYPTABLE_INBOUND_EMAIL_SUBJECT = "(This email could not be decrypted)"
LOG = structlog.get_logger()


async def inbound_email_from_row(row: OrganizationInboundEmailModel) -> InboundEmail:
    """An email whose marked fields do not decrypt keeps its place with a placeholder, so inbox paging stays exact."""
    if not row.fields_encrypted:
        return InboundEmail.model_validate(row)
    values = {name: getattr(row, name) for name in InboundEmail.model_fields}
    try:
        if row.links_ciphertext is None:
            raise ValueError("a marked row has no links ciphertext")
        values["subject"] = await decrypt_totp_field(row.subject)
        values["body_text"] = await decrypt_totp_field(row.body_text)
        values["links"] = json.loads(await decrypt_totp_field(row.links_ciphertext))
        return InboundEmail.model_validate(values)
    except (TokenDecryptionError, ValueError):
        # pydantic's ValidationError is a ValueError, so a decrypted value of the wrong shape lands here too.
        LOG.warning(
            "An inbound email does not decrypt",
            inbound_email_id=row.inbound_email_id,
            organization_id=row.organization_id,
        )
        return InboundEmail.model_validate(
            {**values, "subject": UNDECRYPTABLE_INBOUND_EMAIL_SUBJECT, "body_text": "", "links": []}
        )

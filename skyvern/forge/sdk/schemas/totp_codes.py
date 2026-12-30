from datetime import datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from skyvern.forge.sdk.db.models import TOTPCodeModel
from skyvern.forge.sdk.encrypt.totp_fields import decrypt_totp_field
from skyvern.forge.sdk.utils.sanitization import sanitize_postgres_text


class TOTPCodeBase(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    totp_identifier: str | None = Field(
        default=None,
        description="The identifier of the TOTP code. It can be the email address, phone number, or the identifier of the user.",
        examples=["john.doe@example.com", "4155555555", "user_123"],
    )
    task_id: str | None = Field(
        default=None,
        description="The task_id the totp code is for. It can be the task_id of the task that the TOTP code is for.",
        examples=["task_123456"],
    )
    workflow_id: str | None = Field(
        default=None,
        description="The ID of the agent that the TOTP code is for (`wpid_...`), or of one of its saved versions (`w_...`). Without `workflow_run_id` or `task_id`, the code reaches the waiting runs of that agent, and the runs that they started. The response repeats the ID that you sent. The list of codes shows the ID of a saved version.",
        examples=["wpid_123456"],
    )
    workflow_run_id: str | None = Field(
        default=None,
        description="The workflow run id that the TOTP code is for. It can be the workflow run id of the workflow run that the TOTP code is for.",
        examples=["wr_123456"],
    )
    otp_request_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        pattern=r"^otpr_[A-Za-z0-9_-]+$",
        description=(
            "Explicit request marker for strict run-bound delivery. Omit this field to retain legacy behavior."
        ),
        examples=["otpr_example"],
    )
    source: str | None = Field(
        default=None,
        description="An optional field. The source of the TOTP code. e.g. email, sms, etc.",
        examples=["email", "sms", "app"],
    )
    content: str | None = Field(
        default=None,
        description="The content of the TOTP code. It can be the email content that contains the TOTP code, or the sms message that contains the TOTP code. Skyvern will automatically extract the TOTP code from the content.",
        examples=["Hello, your verification code is 123456"],
    )

    expired_at: datetime | None = Field(
        default=None,
        description="The timestamp when the TOTP code expires",
        examples=["2025-01-01T00:00:00Z"],
    )


class OTPType(StrEnum):
    TOTP = "totp"
    MAGIC_LINK = "magic_link"


class TOTPCodeCreate(TOTPCodeBase):
    totp_identifier: str = Field(
        ...,
        description="The identifier of the TOTP code. It can be the email address, phone number, or the identifier of the user.",
        examples=["john.doe@example.com", "4155555555", "user_123"],
    )
    content: str = Field(
        ...,
        description="The content of the TOTP code. It can be the email content that contains the TOTP code, or the sms message that contains the TOTP code. Skyvern will automatically extract the TOTP code from the content.",
        examples=["Hello, your verification code is 123456"],
    )
    type: OTPType | None = Field(
        default=None,
        description="Deprecated compatibility field. Skyvern auto-detects the OTP type from content, so this value does not constrain extraction.",
        examples=["totp", "magic_link"],
        deprecated=True,
    )

    @field_validator("content")
    @classmethod
    def sanitize_content(cls, value: str) -> str:
        """Remove NUL (0x00) bytes from content to avoid PostgreSQL DataError."""
        return sanitize_postgres_text(value)


class TOTPCode(TOTPCodeCreate):
    totp_code_id: str = Field(..., description="The skyvern ID of the TOTP code.")
    code: str = Field(..., description="The TOTP code extracted from the content.")
    organization_id: str = Field(..., description="The ID of the organization that the TOTP code is for.")
    created_at: datetime = Field(..., description="The timestamp when the TOTP code was created.")
    modified_at: datetime = Field(..., description="The timestamp when the TOTP code was modified.")
    otp_type: OTPType | None = Field(None, description="The type of the OTP code.")
    claimed_by_task_id: str | None = None
    claimed_by_workflow_run_id: str | None = None
    claimed_at: datetime | None = None
    rejected_at: datetime | None = None


class RawTOTPCode(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    totp_code_id: str
    totp_identifier: str
    organization_id: str
    content: str
    task_id: str | None
    workflow_id: str | None
    workflow_run_id: str | None
    otp_request_id: str | None = None
    source: str | None
    created_at: datetime
    expired_at: datetime | None


class VerificationCodeRequest(BaseModel):
    """A run that waits for a code that a person has to type."""

    workflow_run_id: str
    workflow_title: str
    verification_code_polling_started_at: datetime


async def totp_code_from_row(row: TOTPCodeModel) -> TOTPCode:
    totp_code = TOTPCode.model_validate(row)
    if row.fields_encrypted:
        totp_code.code = await decrypt_totp_field(totp_code.code)
        totp_code.content = await decrypt_totp_field(totp_code.content)
    return totp_code


async def raw_totp_code_from_row(row: TOTPCodeModel) -> RawTOTPCode:
    raw_code = RawTOTPCode.model_validate(row)
    if row.fields_encrypted:
        raw_code.content = await decrypt_totp_field(raw_code.content)
    return raw_code


class RawTOTPCodeAccepted(TOTPCode):
    status: Literal["raw_pending"] = "raw_pending"

    @classmethod
    def from_raw_row(cls, raw_row: RawTOTPCode) -> "RawTOTPCodeAccepted":
        return cls(
            totp_code_id=raw_row.totp_code_id,
            totp_identifier=raw_row.totp_identifier,
            organization_id=raw_row.organization_id,
            content=raw_row.content,
            code="",
            task_id=raw_row.task_id,
            workflow_id=raw_row.workflow_id,
            workflow_run_id=raw_row.workflow_run_id,
            source=raw_row.source,
            created_at=raw_row.created_at,
            modified_at=raw_row.created_at,
            expired_at=raw_row.expired_at,
        )


class ForwardedEmailWithoutCode(RawTOTPCodeAccepted):
    """An email in a forwarding inbox that no run has read a code from. It never carries the email's text."""

    forwarding_address_id: str

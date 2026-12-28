import re
from datetime import datetime
from typing import Any, Literal, Self, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    EmailStr,
    Field,
    ModelWrapValidatorHandler,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_core import InitErrorDetails

from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType
from skyvern.forge.sdk.schemas.sms import PhoneNumberStatus
from skyvern.utils.organization_slug import is_valid_org_slug


class Organization(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    organization_id: str
    organization_name: str
    slug: str | None = None
    webhook_callback_url: str | None = None
    max_steps_per_run: int | None = None
    max_steps_per_workflow_run: int | None = None
    max_retries_per_step: int | None = None
    domain: str | None = None
    bw_organization_id: str | None = None
    bw_collection_ids: list[str] | None = None
    artifact_url_expiry_seconds: int | None = Field(
        None,
        description=(
            "Per-org override for the lifetime of signed /v1/artifacts/{id}/content URLs, "
            "in seconds. None means use the global default (12 hours). When set, every signed "
            "URL minted for artifacts owned by this org is valid for this many seconds. "
            "Bounded between 1 hour (3600) and 7 days (604800)."
        ),
    )
    default_llm_key: str | None = None
    default_secondary_llm_key: str | None = None

    created_at: datetime
    modified_at: datetime


class OrganizationAuthTokenBase(BaseModel):
    id: str
    organization_id: str
    token_type: OrganizationAuthTokenType
    valid: bool
    expires_at: datetime | None = None
    last_used_at: datetime | None = None
    key_lookup_digest: str | None = Field(default=None, exclude=True)
    created_at: datetime
    modified_at: datetime


class OrganizationAuthToken(OrganizationAuthTokenBase):
    token: str


OnePasswordTokenSource = Literal["organization", "instance_default"]


class OrganizationAuthTokenMetadata(OrganizationAuthTokenBase):
    @classmethod
    def from_token(cls, token: OrganizationAuthToken) -> "OrganizationAuthTokenMetadata":
        return cls(
            id=token.id,
            organization_id=token.organization_id,
            token_type=token.token_type,
            valid=token.valid,
            expires_at=token.expires_at,
            last_used_at=token.last_used_at,
            key_lookup_digest=token.key_lookup_digest,
            created_at=token.created_at,
            modified_at=token.modified_at,
        )


class AzureClientSecretCredential(BaseModel):
    tenant_id: str
    client_id: str
    client_secret: str


class AzureOrganizationAuthToken(OrganizationAuthTokenBase):
    """Represents OrganizationAuthToken for Azure; defined by 3 fields: tenant_id, client_id, and client_secret"""

    credential: AzureClientSecretCredential


class BitwardenCredential(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    email: EmailStr = Field(..., description="Bitwarden account email")
    master_password: str = Field(..., min_length=1, repr=False, description="Bitwarden master password")
    client_id: str | None = None
    client_secret: str | None = Field(default=None, repr=False)

    @field_validator("client_id", "client_secret", mode="before")
    @classmethod
    def normalize_api_key_field(cls, value: Any) -> Any:
        return value.strip() or None if isinstance(value, str) else value


class BitwardenCredentialSafe(BaseModel):
    """Response-safe view of BitwardenCredential — passwords and client secrets are never returned."""

    email: EmailStr
    client_id: str | None = None


class BitwardenOrganizationAuthToken(OrganizationAuthTokenBase):
    """Bitwarden account email and master password, with an optional personal API key."""

    credential: BitwardenCredential


class BitwardenOrganizationAuthTokenSafe(OrganizationAuthTokenBase):
    """Response-safe view — omits master_password and client_secret for security."""

    credential: BitwardenCredentialSafe


class CreateBitwardenCredentialRequest(BaseModel):
    """Request model for creating or updating a Bitwarden credential."""

    credential: BitwardenCredential


class BitwardenCredentialResponse(BaseModel):
    """Response model for Bitwarden credential operations.

    The master_password is never returned in API responses for security.
    To update credentials, submit a new POST request with the full credential.
    """

    token: BitwardenOrganizationAuthTokenSafe = Field(
        ...,
        description="The Bitwarden credential (master_password redacted for security)",
    )


class BitwardenCredentialStatus(BaseModel):
    id: str
    token_type: str
    valid: bool
    created_at: datetime
    modified_at: datetime


class BitwardenCredentialStatusResponse(BaseModel):
    token: BitwardenCredentialStatus


def _twilio_error_without_inputs(error: ValidationError) -> ValidationError:
    # hide_input_in_errors only affects text; remove inputs from structured errors too.
    return ValidationError.from_exception_data(
        error.title,
        cast(list[InitErrorDetails], error.errors(include_input=False, include_url=False)),
        hide_input=True,
    )


def _validate_twilio_without_error_inputs(value: object, handler: ModelWrapValidatorHandler[BaseModel]) -> BaseModel:
    try:
        return handler(value)
    except ValidationError as error:
        raise _twilio_error_without_inputs(error) from None


class _TwilioJSONModel(BaseModel):
    @classmethod
    def model_validate_json(cls, json_data: str | bytes | bytearray, **kwargs: Any) -> Self:
        # Malformed JSON fails before model validators can remove secret inputs.
        try:
            return super().model_validate_json(json_data, **kwargs)
        except ValidationError as error:
            raise _twilio_error_without_inputs(error) from None


class TwilioCredential(_TwilioJSONModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    account_sid: str
    api_key_sid: str | None = None
    api_key_secret: str | None = Field(default=None, repr=False)
    auth_token: str | None = Field(default=None, repr=False)

    @field_validator("account_sid")
    @classmethod
    def validate_account_sid(cls, value: str) -> str:
        if re.fullmatch(r"AC[0-9a-fA-F]{32}", value) is None:
            raise ValueError("Twilio account_sid must match AC followed by 32 hexadecimal characters")
        return value

    @field_validator("api_key_sid")
    @classmethod
    def validate_api_key_sid(cls, value: str | None) -> str | None:
        if value is not None and re.fullmatch(r"SK[0-9a-fA-F]{32}", value) is None:
            raise ValueError("Twilio api_key_sid must match SK followed by 32 hexadecimal characters")
        return value

    @field_validator("api_key_secret", "auth_token")
    @classmethod
    def validate_secret(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("Twilio secrets must not be blank")
        return value

    @model_validator(mode="after")
    def validate_authentication(self) -> "TwilioCredential":
        has_api_key_sid = self.api_key_sid is not None
        has_api_key_secret = self.api_key_secret is not None
        if has_api_key_sid != has_api_key_secret:
            raise ValueError("Provide both api_key_sid and api_key_secret")
        if self.auth_token or (has_api_key_sid and has_api_key_secret):
            return self
        raise ValueError("Provide auth_token or both api_key_sid and api_key_secret")

    _hide_validation_inputs = model_validator(mode="wrap")(_validate_twilio_without_error_inputs)


class TwilioCredentialSafe(_TwilioJSONModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    account_sid: str
    api_key_sid: str | None = None
    has_api_key_secret: bool
    has_auth_token: bool

    _hide_validation_inputs = model_validator(mode="wrap")(_validate_twilio_without_error_inputs)


class OrganizationPhoneNumberResponse(BaseModel):
    """Safe phone-number metadata without provider routing or cost secrets."""

    model_config = ConfigDict(from_attributes=True)
    phone_number_id: str
    organization_id: str
    sms_config_id: str
    phone_number: str
    provider: str
    credential_id: str | None = None
    price_cents: int | None = None
    billing_exempt: bool = False
    status: PhoneNumberStatus
    cancel_at: datetime | None = None
    quarantined_until: datetime | None = None
    created_at: datetime
    modified_at: datetime
    deleted_at: datetime | None = None


class TwilioOrganizationAuthToken(OrganizationAuthTokenBase, _TwilioJSONModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    credential: TwilioCredential

    _hide_validation_inputs = model_validator(mode="wrap")(_validate_twilio_without_error_inputs)


class CreateTwilioCredentialRequest(_TwilioJSONModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    credential: TwilioCredential

    _hide_validation_inputs = model_validator(mode="wrap")(_validate_twilio_without_error_inputs)


class TwilioCredentialResponse(_TwilioJSONModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    credential: TwilioCredentialSafe | None = None

    _hide_validation_inputs = model_validator(mode="wrap")(_validate_twilio_without_error_inputs)


class CreateOnePasswordTokenRequest(BaseModel):
    """Request model for creating or updating a 1Password service account token."""

    token: str = Field(
        min_length=1,
        description="The 1Password service account token",
        examples=["op_1234567890abcdef"],
    )


class CreateOnePasswordTokenResponse(BaseModel):
    """Response model for 1Password token operations."""

    token: OrganizationAuthTokenMetadata = Field(
        ...,
        description="Metadata for the created or updated 1Password service account token",
    )


class OnePasswordTokenStatusResponse(BaseModel):
    configured: bool
    source: OnePasswordTokenSource | None
    instance_default_available: bool
    modified_at: datetime | None


class ClearOrganizationAuthTokenResponse(BaseModel):
    """Response model for clearing an organization auth token."""

    success: bool = Field(..., description="Whether the token was cleared successfully")


class AzureClientSecretCredentialResponse(BaseModel):
    """Response model for Azure ClientSecretCredential operations."""

    token: AzureOrganizationAuthToken = Field(
        ...,
        description="The created or updated Azure ClientSecretCredential",
    )


class CreateAzureClientSecretCredentialRequest(BaseModel):
    """Request model for creating or updating an Azure ClientSecretCredential."""

    credential: AzureClientSecretCredential


class CustomCredentialServiceConfig(BaseModel):
    """Configuration for custom credential service."""

    api_base_url: str = Field(
        ...,
        description="Base URL for the custom credential API",
        examples=["https://credentials.company.com/api/v1/credentials"],
    )
    api_token: str = Field(
        ...,
        description="API token for authenticating with the custom credential service",
        examples=["your_api_token_here"],
    )


class CustomCredentialServiceStatusResponse(BaseModel):
    configured: bool


class CustomCredentialServiceConfigResponse(BaseModel):
    """Response model for custom credential service operations."""

    token: OrganizationAuthToken = Field(
        ...,
        description="The created or updated custom credential service configuration",
    )


class TestConnectionResponse(BaseModel):
    """Response model for the custom credential service connection test."""

    success: bool


class CreateCustomCredentialServiceConfigRequest(BaseModel):
    """Request model for creating or updating custom credential service configuration."""

    config: CustomCredentialServiceConfig


class GetOrganizationsResponse(BaseModel):
    organizations: list[Organization]


class GetOrganizationAPIKeysResponse(BaseModel):
    api_keys: list[OrganizationAuthToken]


class OrganizationUpdate(BaseModel):
    slug: str | None = Field(
        default=None,
        description="Set a stable organization slug. Omit this field to keep the current slug. Explicit null is rejected.",
    )
    max_steps_per_run: int | None = Field(default=None, ge=1)
    max_steps_per_workflow_run: int | None = Field(default=None, ge=1)
    clear_max_steps_per_workflow_run: bool = Field(
        False,
        description=(
            "When true, resets ``max_steps_per_workflow_run`` to NULL — there will be no "
            "run-level cap, only the per-block ``max_steps_per_run`` ceiling. Mutually "
            "exclusive with a non-null value in ``max_steps_per_workflow_run`` (the clear "
            "flag wins)."
        ),
    )
    # 0 is a valid "disable retries" value — see ForgeAgent.execute_step.
    max_retries_per_step: int | None = Field(default=None, ge=0)
    webhook_callback_url: str | None = None
    artifact_url_expiry_seconds: int | None = Field(
        None,
        description=(
            "Per-org override for the lifetime of signed /v1/artifacts/{id}/content URLs, "
            "in seconds. Bounded between 1 hour (3600) and 7 days (604800). Pass null to "
            "leave the current value unchanged. To explicitly clear the override (and fall "
            "back to the global 12-hour default) set ``clear_artifact_url_expiry_seconds`` "
            "to true."
        ),
    )
    clear_artifact_url_expiry_seconds: bool = Field(
        False,
        description=(
            "When true, resets ``artifact_url_expiry_seconds`` to NULL — the org will use "
            "the global 12-hour default. Mutually exclusive with a non-null value in "
            "``artifact_url_expiry_seconds`` (the clear flag wins)."
        ),
    )
    default_llm_key: str | None = Field(
        None,
        description=(
            "Custom LLM registry key to use as the org's Smart LLM. Pass null to leave the current value unchanged. "
            "Set ``clear_default_llm_key`` to true to use the Skyvern Default."
        ),
    )
    clear_default_llm_key: bool = Field(
        False,
        description=(
            "When true, resets ``default_llm_key`` to NULL so the org uses the Skyvern Default. Mutually exclusive "
            "with a non-null value in ``default_llm_key`` (the clear flag wins)."
        ),
    )
    default_secondary_llm_key: str | None = Field(
        None,
        description=(
            "Custom LLM registry key to use as the org's Fast LLM. Pass null to leave the current value unchanged. "
            "Set ``clear_default_secondary_llm_key`` to true to use the Skyvern Default."
        ),
    )
    clear_default_secondary_llm_key: bool = Field(
        False,
        description=(
            "When true, resets ``default_secondary_llm_key`` to NULL so the org uses the Skyvern Default. Mutually "
            "exclusive with a non-null value in ``default_secondary_llm_key`` (the clear flag wins)."
        ),
    )

    @field_validator("slug")
    @classmethod
    def validate_slug(cls, value: str | None) -> str | None:
        if value is not None and not is_valid_org_slug(value):
            raise ValueError("slug must match ^[a-z0-9-]{1,20}$")
        return value

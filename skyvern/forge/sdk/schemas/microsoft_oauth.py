from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, field_validator


class MicrosoftOAuthCredentialBase(BaseModel):
    id: str
    organization_id: str
    credential_name: str
    email_address: str | None = None
    state: str
    scopes_requested: list[str] = Field(default_factory=list)
    scopes_granted: list[str] = Field(default_factory=list)
    initiating_user_id: str | None = Field(default=None, exclude=True, repr=False)
    is_shared: bool = False
    can_make_personal: bool = False
    can_share: bool = False
    created_at: datetime
    modified_at: datetime


class MicrosoftOAuthCredentialResponse(BaseModel):
    credential: MicrosoftOAuthCredentialBase
    app_origin: str | None = None


class MicrosoftOAuthCredentialListResponse(BaseModel):
    credentials: list[MicrosoftOAuthCredentialBase]
    action_fit: dict[str, dict[str, Literal["yes", "no", "unknown"]]] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    connected_by_you: dict[str, bool] = Field(default_factory=dict)
    shared_by: dict[str, str] = Field(default_factory=dict)


class CreateMicrosoftOAuthAuthorizeRequest(BaseModel):
    redirect_uri: str = Field(..., description="Redirect URI the consent flow will return to")
    credential_name: str = Field(default="Default", description="Human-readable name for this credential")
    credential_id: str | None = Field(
        default=None,
        description="Existing Microsoft OAuth credential to reconnect in place.",
    )
    scope_profile: str | None = Field(
        default=None,
        description="Microsoft OAuth scope profile to request: a key of the scope profiles in "
        "microsoft_oauth_service. Defaults to outlook_mail; an unknown name is refused with 400.",
        examples=["outlook_mail", "outlook_mail_send", "outlook_mail_organize", "powerbi_dataset_read"],
    )
    app_origin: str | None = Field(
        default=None,
        description="Origin the callback should bounce back to. Must be on the MICROSOFT_OAUTH_APP_ORIGINS allowlist.",
    )


class MicrosoftOAuthAuthorizeResponse(BaseModel):
    authorize_url: str
    state: str


class CreateMicrosoftOAuthCallbackRequest(BaseModel):
    code: str = Field(..., description="Authorization code from Microsoft OAuth consent flow")
    state: str = Field(..., description="State token returned by Microsoft; must match a pending authorize request")


class UpdateMicrosoftOAuthCredentialRequest(BaseModel):
    credential_name: str = Field(
        ...,
        min_length=1,
        max_length=128,
        description="New human-readable name for this credential",
    )

    @field_validator("credential_name")
    @classmethod
    def _strip_and_reject_blank(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("credential_name must not be blank")
        return stripped

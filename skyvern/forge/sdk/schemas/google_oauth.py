from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field, computed_field, field_validator

STATE_ACTIVE = "active"
GOOGLE_GMAIL_SEND_SCOPE = "https://www.googleapis.com/auth/gmail.send"


class GoogleOAuthClientConfig(BaseModel):
    client_id: str = Field(..., min_length=1)
    client_secret: str = Field(..., min_length=1)
    redirect_uris: list[str] = Field(default_factory=list)
    app_origins: list[str] = Field(default_factory=list)

    @field_validator("client_id", "client_secret")
    @classmethod
    def _strip_required_string(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("value must not be blank")
        return stripped

    @field_validator("redirect_uris", "app_origins")
    @classmethod
    def _strip_list_values(cls, values: list[str]) -> list[str]:
        return [item.strip() for item in values if item and item.strip()]


class GoogleOAuthClientConfigSafe(BaseModel):
    client_id: str | None = None
    redirect_uris: list[str] = Field(default_factory=list)
    app_origins: list[str] = Field(default_factory=list)
    client_secret_configured: bool = False
    configured: bool = False
    source: str = "missing"
    encryption_enabled: bool = False


class GoogleOAuthClientConfigResponse(BaseModel):
    config: GoogleOAuthClientConfigSafe


class UpdateGoogleOAuthClientConfigRequest(BaseModel):
    client_id: str = Field(..., min_length=1)
    confirmed_affected_count: int | None = Field(default=None, ge=0)
    client_secret: str | None = Field(
        default=None,
        description="Google OAuth client secret. Omit or leave blank to preserve the current organization-level secret.",
    )
    redirect_uris: list[str] = Field(default_factory=list)
    app_origins: list[str] = Field(default_factory=list)

    @field_validator("client_id")
    @classmethod
    def _strip_client_id(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("client_id must not be blank")
        return stripped

    @field_validator("client_secret")
    @classmethod
    def _strip_optional_secret(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("redirect_uris", "app_origins")
    @classmethod
    def _strip_update_list_values(cls, values: list[str]) -> list[str]:
        return [item.strip() for item in values if item and item.strip()]


class GoogleOAuthCredentialBase(BaseModel):
    id: str
    organization_id: str
    credential_name: str
    email_address: str | None = None
    google_subject: str | None = Field(default=None, exclude=True)
    provider: str = "google"
    state: str
    scopes_requested: list[str] = Field(default_factory=list)
    scopes_granted: list[str] = Field(default_factory=list)
    initiating_user_id: str | None = Field(default=None, exclude=True, repr=False)
    is_shared: bool = False
    can_make_personal: bool = False
    can_share: bool = False
    created_at: datetime
    modified_at: datetime

    @computed_field  # type: ignore[prop-decorator]
    @property
    def valid(self) -> bool:
        return self.state == STATE_ACTIVE

    @computed_field  # type: ignore[prop-decorator]
    @property
    def gmail_send_ready(self) -> bool:
        return (
            self.state == STATE_ACTIVE
            and {GOOGLE_GMAIL_SEND_SCOPE}.issubset(self.scopes_granted)
            and bool(self.google_subject)
            and bool(self.email_address)
        )

    @computed_field  # type: ignore[prop-decorator]
    @property
    def gmail_organize_upgrade_ready(self) -> bool:
        return self.state == STATE_ACTIVE and bool(self.google_subject)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def account_recorded(self) -> bool:
        return bool(self.google_subject or self.email_address)


class GoogleOAuthCredentialResponse(BaseModel):
    credential: GoogleOAuthCredentialBase
    app_origin: str | None = None


class GoogleOAuthCredentialListResponse(BaseModel):
    credentials: list[GoogleOAuthCredentialBase]
    gmail_organize_available: bool = False
    # Per credential id, its fit for each catalog action keyed "<integration id>.<action id>". Labels only.
    action_fit: dict[str, dict[str, Literal["yes", "no", "unknown"]]] = Field(default_factory=dict)
    # Per credential id, whether the signed-in person connected it; never the user id itself.
    connected_by_you: dict[str, bool] = Field(default_factory=dict)
    # Per shared credential id, the user id of whoever connected it; personal accounts never appear here.
    shared_by: dict[str, str] = Field(default_factory=dict)


class CreateGoogleOAuthAuthorizeRequest(BaseModel):
    redirect_uri: str = Field(..., description="Redirect URI the consent flow will return to")
    credential_name: str = Field(default="Default", description="Human-readable name for this credential")
    scope_profile: (
        Literal["google_sheets", "gmail", "google_drive", "gmail_send", "gmail_read_send", "gmail_organize"] | None
    ) = Field(
        default=None,
        description="Allowed Google OAuth scope profile to request. Defaults to google_sheets. "
        "gmail_read_send connects one account for both reading and sending. "
        "gmail_send or gmail_read_send with credential_id adds that permission to the connection and keeps "
        "its existing grants. gmail_organize adds permission to organize messages.",
        examples=["google_sheets", "gmail", "google_drive", "gmail_send", "gmail_read_send", "gmail_organize"],
    )
    app_origin: str | None = Field(
        default=None,
        description="Origin the callback should bounce back to (e.g. a Vercel preview URL). "
        "Must be on the GOOGLE_OAUTH_APP_ORIGINS allowlist.",
    )
    credential_id: str | None = Field(
        default=None,
        description="Existing credential to re-authenticate in place. When set, the connection keeps "
        "its identity so workflows referencing it continue to work without edits.",
    )
    set_account: bool = False


class GoogleOAuthAuthorizeResponse(BaseModel):
    authorize_url: str
    state: str
    credential_id: str = Field(
        ..., description="The connection this sign-in creates or reconnects; only it can be this attempt's result."
    )


class CreateGoogleOAuthCallbackRequest(BaseModel):
    code: str = Field(..., description="Authorization code from Google OAuth consent flow")
    state: str = Field(..., description="State token returned by Google; must match a pending authorize request")


class UpdateGoogleOAuthCredentialRequest(BaseModel):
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

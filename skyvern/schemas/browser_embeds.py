from datetime import UTC, datetime
from ipaddress import IPv6Address
from typing import Self
from urllib.parse import urlsplit

import idna
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from skyvern.forge.sdk.services.stream_embed_token import normalize_browsing_hosts, normalize_parent_origin


class BrowserEmbedSettings(BaseModel):
    # A misspelled limit must fail, because its default allows more.
    model_config = ConfigDict(extra="forbid")
    allowed_browsing_hosts: list[str] = Field(default_factory=list)
    allow_file_uploads: bool = True
    max_open_browsers: int = Field(default=25, ge=1, le=2_147_483_647)
    browser_minutes: int = Field(default=240, ge=5, le=240)

    _validate_hosts = field_validator("allowed_browsing_hosts")(normalize_browsing_hosts)


class UpdateBrowserEmbedRequest(BrowserEmbedSettings):
    @model_validator(mode="after")
    def require_a_change(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("Send at least one setting to change.")
        return self


class CreateBrowserEmbedRequest(BrowserEmbedSettings):
    parent_origin: str

    @field_validator("parent_origin")
    @classmethod
    def validate_origin(cls, value: str) -> str:
        origin = normalize_parent_origin(value)
        parts = urlsplit(origin)
        host = parts.hostname or ""
        # This host also becomes a CSP source. Reject wildcards and directive delimiters.
        if ":" in host:
            if "%" in host:
                raise ValueError("Invalid host")
            host = f"[{IPv6Address(host)}]"
        else:
            host = idna.encode(host, uts46=True).decode("ascii")
        port = f":{parts.port}" if parts.port is not None else ""
        return f"{parts.scheme}://{host}{port}"


class BrowserEmbed(CreateBrowserEmbedRequest):
    model_config = ConfigDict(from_attributes=True)
    browser_embed_id: str
    created_at: datetime
    turned_off_at: datetime | None

    @field_validator("created_at", "turned_off_at")
    @classmethod
    def utc(cls, value: datetime | None) -> datetime | None:
        return value.replace(tzinfo=UTC) if value else None


class StoredBrowserEmbed(BrowserEmbed):
    organization_id: str


class StartBrowserEmbedRequest(BaseModel):
    ticket: str = Field(repr=False)
    resume_token: str | None = Field(default=None, repr=False)
    restart: bool = False


class RenewBrowserEmbedRequest(BaseModel):
    token: str = Field(repr=False)


class BrowserEmbedAccess(BaseModel):
    browser_session_id: str
    token: str = Field(repr=False)
    resume_token: str = Field(repr=False)
    expires_at: datetime
    browser_ends_at: datetime
    resumed: bool

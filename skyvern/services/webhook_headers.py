import json
import re

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, ValidationError

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType
from skyvern.forge.sdk.encrypt.base import DEFAULT_ENCRYPT_METHOD, TokenDecryptionError
from skyvern.utils.secret_headers import SECRET_HEADER_MASK, resolve_masked_headers

WEBHOOK_HEADERS_MAX_COUNT = 10
WEBHOOK_HEADER_ORIGINS_MAX_COUNT = 10
# Both token columns are indexed: PostgreSQL refuses an index entry over about 2,700 bytes, and encryption adds a third.
WEBHOOK_HEADERS_MAX_STORED_BYTES = 1800

_RESERVED = {
    "content-type",
    "content-length",
    "accept-encoding",
    "connection",
    "host",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}


class WebhookHeadersConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    origins: list[str]
    headers: dict[str, str] = Field(repr=False)


class InvalidWebhookHeaders(ValueError):
    pass


class WebhookHeadersError(Exception):
    pass


class WebhookHeadersLoadError(WebhookHeadersError):
    def __init__(self) -> None:
        super().__init__("Skyvern could not load your organization's webhook headers.")


class UnreadableWebhookHeaders(WebhookHeadersError):
    def __init__(self) -> None:
        super().__init__(
            "Skyvern could not read your organization's saved webhook headers. Save them again in Settings."
        )


def _origin(url: str) -> str:
    parsed = AnyHttpUrl(url)
    port = "" if parsed.port == {"http": 80, "https": 443}[parsed.scheme] else f":{parsed.port}"
    return f"{parsed.scheme}://{parsed.host}{port}"


def _normalize_origins(origins: list[str]) -> list[str]:
    if len(origins) > WEBHOOK_HEADER_ORIGINS_MAX_COUNT:
        raise InvalidWebhookHeaders(f"At most {WEBHOOK_HEADER_ORIGINS_MAX_COUNT} webhook origins are allowed.")
    normalized = []
    for index, origin in enumerate(origins, 1):
        try:
            authority = re.fullmatch(r"https?://[^/?#@\\\s\x00-\x1f\x7f]+/?", origin, re.IGNORECASE)
            if not authority or origin.rstrip("/").endswith(":"):
                raise ValueError
            normalized.append(_origin(origin))
        except ValueError:
            raise InvalidWebhookHeaders(
                f"Address {index} must look like https://gateway.example.com, with no path."
            ) from None
    return normalized


def _validate_headers(headers: dict[str, str]) -> None:
    if len(headers) > WEBHOOK_HEADERS_MAX_COUNT:
        raise InvalidWebhookHeaders(f"At most {WEBHOOK_HEADERS_MAX_COUNT} webhook headers are allowed.")
    seen = set()
    for name, value in headers.items():
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name):
            raise InvalidWebhookHeaders(f"Header name {name!r} is invalid. Use letters, digits, and hyphens.")
        key = name.lower()
        if key in _RESERVED or key.startswith("x-skyvern-"):
            raise InvalidWebhookHeaders(f"Webhook header {name} is reserved.")
        if key in seen:
            raise InvalidWebhookHeaders(f"Duplicate webhook header {name}.")
        seen.add(key)
        if not re.fullmatch(r"[ -~]+", value) or value != value.strip():
            raise InvalidWebhookHeaders(
                f"The value of header {name} can hold only letters, digits, and common symbols, "
                "with no space at the start or the end."
            )


async def get_organization_webhook_headers(organization_id: str | None) -> WebhookHeadersConfig:
    if organization_id is None:
        return WebhookHeadersConfig(origins=[], headers={})
    try:
        row = await app.DATABASE.organizations.get_valid_org_auth_token(organization_id, "webhook_headers")
        if row is None:
            return WebhookHeadersConfig(origins=[], headers={})
        config = WebhookHeadersConfig.model_validate_json(row.token)
        if (
            not config.headers
            or not config.origins
            or SECRET_HEADER_MASK in config.headers.values()
            or len(row.token.encode()) > WEBHOOK_HEADERS_MAX_STORED_BYTES
            or _normalize_origins(config.origins) != config.origins
        ):
            raise UnreadableWebhookHeaders()
        _validate_headers(config.headers)
        return config
    except (TokenDecryptionError, ValueError):
        raise UnreadableWebhookHeaders() from None


async def set_organization_webhook_headers(
    organization_id: str, origins: list[str], headers: dict[str, str]
) -> tuple[WebhookHeadersConfig, bool]:
    origins = _normalize_origins(origins)
    token_type = OrganizationAuthTokenType.webhook_headers
    if not headers:
        count = await app.DATABASE.organizations.invalidate_org_auth_tokens(organization_id, token_type)
        return WebhookHeadersConfig(origins=[], headers={}), count > 0

    if not origins:
        raise InvalidWebhookHeaders("At least one webhook origin is required.")
    _validate_headers(headers)
    if SECRET_HEADER_MASK in headers.values():
        stored = await get_organization_webhook_headers(organization_id)
        headers = resolve_masked_headers(headers, stored.headers, field_name="headers") or {}
        for origin in origins:
            if origin not in stored.origins:
                raise InvalidWebhookHeaders(f"To add the address {origin}, send every header value again.")
        if stored.headers == headers and stored.origins == origins:
            return stored, False

    token = json.dumps({"origins": origins, "headers": headers})
    if len(token.encode()) > WEBHOOK_HEADERS_MAX_STORED_BYTES:
        raise InvalidWebhookHeaders(
            f"Stored webhook headers and origins cannot exceed {WEBHOOK_HEADERS_MAX_STORED_BYTES} bytes."
        )
    await app.DATABASE.organizations.replace_org_auth_token(
        organization_id,
        token_type,
        token,
        encrypted_method=DEFAULT_ENCRYPT_METHOD if settings.ENABLE_ENCRYPTION else None,
    )
    return WebhookHeadersConfig(origins=origins, headers=headers), True


def headers_for_url(config: WebhookHeadersConfig, url: str) -> dict[str, str]:
    if not config.headers:
        return {}
    try:
        return config.headers if _origin(url) in config.origins else {}
    except ValidationError:
        return {}


def merge_webhook_headers(signed_headers: dict[str, str], custom_headers: dict[str, str]) -> dict[str, str]:
    signed_names = {name.lower() for name in signed_headers}
    return {name: value for name, value in custom_headers.items() if name.lower() not in signed_names} | signed_headers

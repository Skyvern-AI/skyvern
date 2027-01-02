import hashlib
import hmac
import json

import structlog

from skyvern.forge import app
from skyvern.forge.sdk.core.signing_secrets import SigningScope, signing_secrets
from skyvern.forge.sdk.encrypt import VERSIONED_CIPHERTEXT_PREFIX, encryptor
from skyvern.forge.sdk.encrypt.base import DEFAULT_ENCRYPT_METHOD, TokenDecryptionError
from skyvern.forge.sdk.utils.sanitization import sanitize_postgres_text

LOG = structlog.get_logger()
_TOTP_CODE_DIGEST_DOMAIN = b"totp-code-digest-v1"
_plaintext_write_logged = False


async def encrypt_totp_field(value: str) -> str:
    ciphertext = await encryptor.encrypt(value, DEFAULT_ENCRYPT_METHOD)
    return f"{VERSIONED_CIPHERTEXT_PREFIX}{DEFAULT_ENCRYPT_METHOD.value}:{ciphertext}"


def _encryption_available() -> bool:
    global _plaintext_write_logged
    if encryptor.supports(DEFAULT_ENCRYPT_METHOD):
        return True
    if not _plaintext_write_logged:
        _plaintext_write_logged = True
        LOG.warning("No AES-GCM key is registered; one-time codes are stored as plain text in this process")
    app.AGENT_FUNCTION.report_plaintext_totp_write()
    return False


async def stored_totp_fields(code: str | None, content: str) -> dict[str, str | bool | None]:
    """Column values for a new totp_codes row; plaintext with no marker where this process has no AES-GCM key."""
    content = sanitize_postgres_text(content)
    if not _encryption_available():
        return {"code": code, "content": content, "fields_encrypted": None}
    return {
        "code": await encrypt_totp_field(code) if code is not None else None,
        "content": await encrypt_totp_field(content),
        "fields_encrypted": True,
    }


async def stored_inbound_email_fields(
    subject: str, body_text: str, links: list[dict[str, str]]
) -> dict[str, str | bool | list[dict[str, str]] | None]:
    """Column values for a new organization_inbound_emails row; plaintext with no marker where this process has no
    AES-GCM key."""
    if not _encryption_available():
        return {
            "subject": subject,
            "body_text": body_text,
            "links": links,
            "links_ciphertext": None,
            "fields_encrypted": None,
        }
    return {
        "subject": await encrypt_totp_field(subject),
        "body_text": await encrypt_totp_field(body_text),
        "links": [],
        "links_ciphertext": await encrypt_totp_field(json.dumps(links)),
        "fields_encrypted": True,
    }


async def decrypt_totp_field(value: str) -> str:
    try:
        return await encryptor.decrypt_unlabeled(value)
    except ValueError:
        # The encryptor raises ValueError when this process has no reader registered for the stored method.
        raise TokenDecryptionError("Failed to decrypt token") from None


def totp_code_digest(organization_id: str, code: str) -> str:
    key = hmac.new(
        signing_secrets(SigningScope.shared)[0].encode("utf-8"), _TOTP_CODE_DIGEST_DOMAIN, hashlib.sha256
    ).digest()
    return hmac.new(key, f"{organization_id}|{code}".encode(), hashlib.sha256).hexdigest()

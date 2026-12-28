"""The bytes an enrolled desktop device signs (ADR 0036). Kept free of app imports so a stand-in device can sign too."""

import hashlib


def desktop_challenge_message(credential_id: str, machine_id: str, nonce: str) -> bytes:
    """The exact newline-delimited ASCII bytes an enrolled device signs for a handshake."""
    return f"skyvern-desktop-auth-v1\n{credential_id}\n{machine_id}\n{nonce}".encode("ascii")


def desktop_fallback_message(
    method: str, path: str, body: bytes, connection_epoch: int, request_id: str, nonce: str
) -> bytes:
    """The exact bytes an enrolled device signs for each HTTPS fallback poll or POST."""
    digest = hashlib.sha256(body).hexdigest()
    return (
        f"skyvern-desktop-fallback-v1\n{method}\n{path}\n{digest}\n{connection_epoch}\n{request_id}\n{nonce}".encode()
    )

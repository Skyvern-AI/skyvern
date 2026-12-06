import hashlib
import json
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

LegacyCredentialProvider = Literal["gmail", "google_drive", "powerbi"]
CONNECT_ACCOUNT_DIRECTLY = (
    "Connect the account directly on the Integrations page, then ensure it is selected again in your workflow."
)


class CredentialResolutionDenial(StrEnum):
    reconnect = "reconnect"
    not_moved = "not_moved"
    native_connection_required = "native_connection_required"


@dataclass(frozen=True)
class MigratedCredential:
    legacy_connection_id: str
    generation: int
    custody_version: str | None = field(default=None, compare=False)
    granted_scopes: tuple[str, ...] = field(default=(), compare=False)
    authority_digest: str | None = field(default=None, compare=False)


def custody_authority_digest(
    *,
    legacy_connection_id: str,
    organization_id: str,
    owner_user_id: str,
    provider: str,
    state: str,
    generation: int,
    config_revision: str,
    provider_config_key: str,
    identity_kind: str | None,
    identity_hash: str | None,
    source_identity_hash: str | None,
    granted_scopes: tuple[str, ...],
    attestation_id: int | None,
    client_id: str,
    tenant_id: str | None,
    object_id: str | None,
) -> str:
    fields = (
        legacy_connection_id,
        organization_id,
        owner_user_id,
        provider,
        state,
        generation,
        config_revision,
        provider_config_key,
        identity_kind,
        identity_hash,
        source_identity_hash,
        sorted(set(granted_scopes)),
        attestation_id,
        client_id,
        tenant_id,
        object_id,
    )
    payload = json.dumps(fields, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(b"skyvern-custody-authority-v1\0" + payload).hexdigest()


ResolvedCredential = MigratedCredential | CredentialResolutionDenial

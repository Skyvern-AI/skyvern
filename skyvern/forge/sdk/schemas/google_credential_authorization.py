from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from skyvern.forge.sdk.services.request_principal import RequestPrincipal


class GoogleCredentialAccessDecision(StrEnum):
    PERSONAL = "personal"
    SHARED = "shared"
    DENIED = "denied"


@dataclass(frozen=True)
class GoogleCredentialAuthorizationContext:
    principal: RequestPrincipal | None = None
    workflow_run_id: str | None = None


@dataclass(frozen=True)
class GoogleCredentialAuthorization:
    decision: GoogleCredentialAccessDecision
    credential_id: str
    actor_user_id: str | None = None
    credential_owner_user_id: str | None = None
    credential_version: datetime | None = None


class GoogleCredentialAuthorizer(Protocol):
    async def authorize_google_credential(
        self,
        organization_id: str,
        credential_id: str,
        action: Literal["list", "use", "manage", "revoke_departed_owner"],
        context: GoogleCredentialAuthorizationContext,
    ) -> GoogleCredentialAuthorization:
        """List/use accept one principal or run; management and admin actions require one principal.

        Cloud denies contexts with both or neither; open source uses organization-scoped access.
        """
        ...

    async def invalidate_google_client_config(
        self, organization_id: str, context: GoogleCredentialAuthorizationContext
    ) -> int: ...

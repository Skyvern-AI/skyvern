from __future__ import annotations

import asyncio
import functools
import json
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, get_args

import structlog
from pydantic import BaseModel

from skyvern.forge import app
from skyvern.forge.sdk.integrations.catalog import all_integration_entries, entry_action
from skyvern.forge.sdk.schemas.ember_turn_outcome import ConnectedAccountChoice
from skyvern.forge.sdk.schemas.google_oauth import STATE_ACTIVE, GoogleOAuthCredentialBase
from skyvern.forge.sdk.schemas.microsoft_oauth import MicrosoftOAuthCredentialBase
from skyvern.forge.sdk.services import google_drive_service, google_oauth_service, microsoft_oauth_service
from skyvern.schemas.workflows import (
    BLOCK_YAML_SUBCLASSES,
    CONNECTED_ACCOUNT_ACTS_MARK,
    CONNECTED_ACCOUNT_CONDITION_MARK,
    CONNECTED_ACCOUNT_SCHEMA_MARK,
    BlockType,
)

LOG = structlog.get_logger()

ConnectionProvider = Literal["google", "microsoft", "nango"]

# ponytail: org_connections lists only Connected Gmail among Nango accounts, so other blocks' Nango fields stay
# outside the approval check; add a block type here once its owned Nango rows join org_connections.
_LISTED_NANGO_BLOCK_TYPES = frozenset({BlockType.SEND_EMAIL, BlockType.EMAIL_INBOX})


_Condition = dict[str, tuple[Any, Any]]


@dataclass(frozen=True)
class _MarkedField:
    name: str
    condition: _Condition
    # True: every use acts. A condition: the block also uses the field, to act, wherever that condition holds.
    acts: bool | _Condition

    def used(self, met: Callable[[_Condition], bool], *, acting_only: bool) -> bool:
        if isinstance(self.acts, dict):
            return met(self.acts) or (not acting_only and met(self.condition))
        return (self.acts or not acting_only) and met(self.condition)


def _matches_condition(actual: Any, expected: Any) -> bool:
    return actual in expected if isinstance(expected, (list, tuple)) else actual == expected


def _marked_fields(model: type[BaseModel]) -> tuple[_MarkedField, ...]:
    marked: list[_MarkedField] = []
    for name, info in model.model_fields.items():
        extra = info.json_schema_extra
        if not isinstance(extra, dict) or extra.get(CONNECTED_ACCOUNT_SCHEMA_MARK) is not True:
            continue
        condition = extra.get(CONNECTED_ACCOUNT_CONDITION_MARK)
        condition = dict(condition) if isinstance(condition, dict) else {}
        block_type = model.model_fields["block_type"].default
        if condition.get("credential_source") == "nango" and block_type not in _LISTED_NANGO_BLOCK_TYPES:
            continue

        def with_defaults(raw: dict[str, Any]) -> _Condition:
            return {
                key: (value, model.model_fields[key].default if key in model.model_fields else None)
                for key, value in raw.items()
            }

        acts = extra.get(CONNECTED_ACCOUNT_ACTS_MARK)
        marked.append(
            _MarkedField(
                name, with_defaults(condition), with_defaults(acts) if isinstance(acts, dict) else acts is True
            )
        )
    return tuple(marked)


@functools.cache
def _connected_account_fields() -> dict[str, tuple[_MarkedField, ...]]:
    return {
        BlockType(model.model_fields["block_type"].default).value: marked
        for model in get_args(BLOCK_YAML_SUBCLASSES)
        if (marked := _marked_fields(model))
    }


def settable_connected_account_fields(
    model: type[BaseModel], settable: Collection[str], *, acting_only: bool = False
) -> tuple[str, ...]:
    """The marked fields of `model` the block can read when a caller sets only the `settable` fields: each mark's
    condition is met by a settable field or by its default. With `acting_only`, only those marked as acting."""

    def met(condition: _Condition) -> bool:
        return all(key in settable or _matches_condition(default, value) for key, (value, default) in condition.items())

    return tuple(field.name for field in _marked_fields(model) if field.used(met, acting_only=acting_only))


def _integration_action_acts(block: Mapping[str, Any]) -> bool:
    # An unknown action counts as acting, so its account still gets the stricter approval.
    found = entry_action(
        all_integration_entries(),
        str(block.get("integration_id")),
        str(block.get("action_id")),
    )
    return found is None or found[1].acts


def connected_account_fields(block: Mapping[str, Any], *, acting_only: bool = False) -> tuple[str, ...]:
    """The marked fields this block reads, given the sibling values each mark's condition names. With
    `acting_only`, only those acting on the outside world: the schema's mark, or an integration action's `acts`."""
    acts = block.get("block_type") == BlockType.INTEGRATION_ACTION.value and _integration_action_acts(block)

    def met(condition: _Condition) -> bool:
        return all(_matches_condition(block.get(key, default), value) for key, (value, default) in condition.items())

    return tuple(
        field.name
        for field in _connected_account_fields().get(str(block.get("block_type")), ())
        if field.used(met, acting_only=acting_only and not acts)
    )


def as_run_block(block: Mapping[str, Any]) -> Mapping[str, Any]:
    """An integration_action block seen as the existing block it runs, with the same field precedence the block uses
    at run time; any other block, or an action that runs no existing block, comes back unchanged."""
    if block.get("block_type") != BlockType.INTEGRATION_ACTION.value:
        return block
    found = entry_action(all_integration_entries(), str(block.get("integration_id")), str(block.get("action_id")))
    kind, _, block_type = found[1].runs_via.partition(":") if found else ("", "", "")
    if found is None or kind != "block":
        return block
    pins = {
        name: schema["const"] for name, schema in found[1].inputs.get("properties", {}).items() if "const" in schema
    }
    inputs = block.get("inputs")
    view = {**block, **pins, **(inputs if isinstance(inputs, dict) else {}), "block_type": block_type}
    account_fields = connected_account_fields(view)
    if account_fields and block.get("connection_id"):
        view[account_fields[0]] = block["connection_id"]
    return view


def _download_reads_no_drive_file(block: Mapping[str, Any]) -> bool:
    """A File Download reads its account only for a `url` the run's own Drive parser accepts. A templated `url` is
    undecided until the run, so it still counts as a read."""
    if block.get("block_type") != BlockType.FILE_DOWNLOAD.value:
        return False
    url = block.get("url")
    if not isinstance(url, str) or not url.strip():
        return True
    # Every Jinja marker the run renders ({{ }}, {% %}, {# #}) opens with a brace.
    if "{" in url:
        return False
    try:
        google_drive_service.extract_file_reference(url)
    except ValueError:
        return True
    return False


def block_connection_refs(block: Mapping[str, Any], *, acting_only: bool = False) -> list[str]:
    """The values of the block fields the block schema marks as connected-account ids, as written."""
    acting_only = acting_only or _download_reads_no_drive_file(block)
    return [
        value.strip()
        for field in connected_account_fields(block, acting_only=acting_only)
        if isinstance(value := block.get(field), str) and value.strip()
    ]


@dataclass(frozen=True)
class OrgConnection:
    id: str
    provider: ConnectionProvider
    name: str
    email_address: str | None
    state: str
    scopes_granted: tuple[str, ...]
    # A Google sign-in account that belongs to one person and is not shared with the organization.
    personal: bool = False
    # The person who connected the account; None when no one person did.
    owner_user_id: str | None = None

    @property
    def active(self) -> bool:
        return self.state == STATE_ACTIVE

    def usable_by(self, user_id: str | None) -> bool:
        """The organization shares this account, or it is `user_id`'s own. Only a Google row records sharing; any other
        row with no recorded owner may still be one person's."""
        if user_id is not None and self.owner_user_id == user_id:
            return True
        return self.provider == "google" and not self.personal

    @property
    def agent_step_usable(self) -> bool:
        # A Nango hop token is minted only for a saved block, so the agent step never offers a Nango account (ADR 0033).
        return self.provider != "nango"

    def choice(self) -> ConnectedAccountChoice:
        return ConnectedAccountChoice(
            connection_id=self.id, name=self.name, state=self.state, email_address=self.email_address
        )

    def facts(self) -> dict[str, Any]:
        return {
            "connection_id": self.id,
            "provider": self.provider,
            "name": self.name,
            "email_address": self.email_address,
            "state": self.state,
            "scopes_granted": list(self.scopes_granted),
        }


def _connection(
    row: GoogleOAuthCredentialBase | MicrosoftOAuthCredentialBase, provider: ConnectionProvider
) -> OrgConnection:
    return OrgConnection(
        id=row.id,
        provider=provider,
        name=row.credential_name,
        email_address=row.email_address,
        state=row.state,
        scopes_granted=tuple(row.scopes_granted),
        personal=isinstance(row, GoogleOAuthCredentialBase)
        and not row.is_shared
        and row.initiating_user_id is not None,
        owner_user_id=row.initiating_user_id or None,
    )


async def _no_connections() -> list[OrgConnection]:
    return []


async def _own_nango_connections(organization_id: str, user_id: str) -> list[OrgConnection]:
    gmail, drive = await asyncio.gather(
        app.AGENT_FUNCTION.own_connected_gmail_connections(organization_id, user_id),
        app.AGENT_FUNCTION.own_connected_google_drive_connections(organization_id, user_id),
    )
    return [*gmail, *drive]


class IncompleteConnectionRead(Exception):
    """A provider's rows could not be read. `connections` holds the providers that did load; only an id lookup may
    use them, because a name that looks unique among them can still match a row in the provider that failed."""

    def __init__(self, connections: list[OrgConnection], failed: frozenset[str]) -> None:
        super().__init__("a connected-account provider could not be read")
        self.connections = connections
        self.failed = failed


async def org_connections(organization_id: str, user_id: str | None = None) -> list[OrgConnection]:
    """Every connection `user_id` may see in the org, as one flat list. Nango connections are the user's own."""
    # Not integrations_for_org: it files accounts under catalog entries by scope, and this list must not.
    own_nango: Awaitable[list[OrgConnection]] = (
        _own_nango_connections(organization_id, user_id) if user_id else _no_connections()
    )
    reads: list[Sequence[Any] | BaseException] = list(
        await asyncio.gather(
            google_oauth_service.get_visible_credentials_for_org(organization_id),
            microsoft_oauth_service.get_credentials_for_org(organization_id, user_id=user_id),
            own_nango,
            return_exceptions=True,
        )
    )
    providers: tuple[ConnectionProvider, ...] = ("google", "microsoft", "nango")
    connections: list[OrgConnection] = []
    failure: BaseException | None = None
    failed: set[str] = set()
    for provider, rows in zip(providers, reads):
        if isinstance(rows, BaseException):
            if not isinstance(rows, Exception):
                raise rows
            LOG.warning(
                "org_connections_provider_read_failed",
                organization_id=organization_id,
                provider=provider,
                exc_info=rows,
            )
            failure = rows
            failed.add(provider)
            continue
        if provider == "nango":
            connections.extend(rows)
        else:
            connections.extend(_connection(row, provider) for row in rows if row.organization_id == organization_id)
    if failure is not None:
        raise IncompleteConnectionRead(connections, frozenset(failed)) from failure
    return connections


# A run Copilot starts offers its agent steps only the accounts the chat approved, recorded here at dispatch.
_RUN_ACCOUNTS_TTL_SECONDS = 3 * 24 * 60 * 60


def _run_accounts_key(organization_id: str, workflow_run_id: str) -> str:
    return f"agent_step_run_accounts:{organization_id}:{workflow_run_id}"


async def record_run_connection_ids(organization_id: str, workflow_run_id: str, connection_ids: Sequence[str]) -> None:
    await app.CACHE.set(
        _run_accounts_key(organization_id, workflow_run_id),
        json.dumps(list(connection_ids)),
        ex=_RUN_ACCOUNTS_TTL_SECONDS,
    )


async def run_connection_ids(organization_id: str, workflow_run_id: str) -> set[str] | None:
    """The accounts recorded for a Copilot run; None only when nothing was recorded. A record that cannot be read
    offers no account, whatever the reader's own setting."""
    try:
        raw = await app.CACHE.get(_run_accounts_key(organization_id, workflow_run_id))
    except Exception:
        LOG.warning("agent_step_run_accounts_read_failed", workflow_run_id=workflow_run_id, exc_info=True)
        return set()
    if not raw:
        return None
    try:
        ids = json.loads(raw)
    except (TypeError, ValueError):
        return set()
    return {i for i in ids if isinstance(i, str)} if isinstance(ids, list) else set()


async def agent_step_org_connections(organization_id: str, user_id: str | None) -> list[OrgConnection]:
    """The connections an agent step may be offered. A Nango-only read failure hides nothing it could use."""
    try:
        connections = await org_connections(organization_id, user_id)
    except IncompleteConnectionRead as incomplete:
        if not incomplete.failed <= {"nango"}:
            raise
        connections = incomplete.connections
    return [connection for connection in connections if connection.agent_step_usable]


async def org_connections_by_id(organization_id: str, user_id: str | None = None) -> list[OrgConnection]:
    """For lookups by id only: when one provider cannot be read, the rows that did load still find their ids."""
    try:
        return await org_connections(organization_id, user_id)
    except IncompleteConnectionRead as incomplete:
        return incomplete.connections


@dataclass(frozen=True)
class UseHop:
    """The account's provider token stays behind the hop: the block calls its hop path instead of using a token."""

    credential_source: Literal["nango"] = "nango"


AccountAccess = str | UseHop | None
AccessFn = Callable[[str, str, list[str] | None], Awaitable[AccountAccess]]
# Each API's own backend is registered under the API's name.
AccountApi = Literal["google", "microsoft"]


@dataclass(frozen=True)
class AccountBackend:
    access: AccessFn
    # The provider APIs a token from this backend can call; a block pinned to an API only reaches these backends.
    apis: frozenset[AccountApi]


async def _google_access(organization_id: str, account_id: str, required_scopes: list[str] | None) -> AccountAccess:
    # Without scopes there is no grant gate, so a missing permission comes back as Google's own error at call time.
    if required_scopes is None:
        return await app.AGENT_FUNCTION.get_google_sheets_credentials(
            organization_id=organization_id, credential_id=account_id
        )
    credentials = await app.AGENT_FUNCTION.get_google_workspace_credentials(
        organization_id=organization_id, credential_id=account_id, required_scopes=required_scopes
    )
    return credentials.token if credentials else None


async def _microsoft_access(organization_id: str, account_id: str, required_scopes: list[str] | None) -> AccountAccess:
    return await app.AGENT_FUNCTION.get_microsoft_credentials(
        organization_id=organization_id, credential_id=account_id, required_scopes=required_scopes
    )


async def _nango_access(organization_id: str, account_id: str, required_scopes: list[str] | None) -> AccountAccess:
    return UseHop()


# A Nango account's token never leaves the hop, so no block can call a provider API with it directly.
ACCOUNT_BACKENDS: dict[str, AccountBackend] = {
    "google": AccountBackend(_google_access, frozenset({"google"})),
    "microsoft": AccountBackend(_microsoft_access, frozenset({"microsoft"})),
    "nango": AccountBackend(_nango_access, frozenset()),
}


async def _known_account(organization_id: str, account_ref: str, api: AccountApi) -> OrgConnection | None:
    ref = account_ref.strip()
    return next(
        (
            connection
            for connection in await org_connections_by_id(organization_id)
            if connection.id == ref
            and connection.provider in ACCOUNT_BACKENDS
            and api in ACCOUNT_BACKENDS[connection.provider].apis
        ),
        None,
    )


async def resolve_account_access(
    organization_id: str,
    account_ref: str,
    required_scopes: list[str] | None = None,
    *,
    api: AccountApi,
) -> AccountAccess:
    """What a block needs to use the connected account `account_ref`, from the backend its provider names.
    A block that calls one provider's API passes `api`, so only an account whose token can call it resolves."""
    if [name for name, backend in ACCOUNT_BACKENDS.items() if api in backend.apis] == [api]:
        # Only the API's own backend can serve it, so reading the org's accounts could not change the answer.
        return await ACCOUNT_BACKENDS[api].access(organization_id, account_ref, required_scopes)
    try:
        account = await _known_account(organization_id, account_ref, api)
    except Exception:
        LOG.warning("connected_account_lookup_failed", organization_id=organization_id, exc_info=True)
        account = None
    if account is not None:
        return await ACCOUNT_BACKENDS[account.provider].access(organization_id, account.id, required_scopes)
    # Not a known id (a hand-written name or email, or an unreadable account list): the API's own backend
    # resolves the reference itself.
    return await ACCOUNT_BACKENDS[api].access(organization_id, account_ref, required_scopes)


async def resolve_account_token(
    organization_id: str, account_ref: str, required_scopes: list[str] | None = None, *, api: AccountApi
) -> str | None:
    access = await resolve_account_access(organization_id, account_ref, required_scopes, api=api)
    if isinstance(access, UseHop):
        LOG.warning("connected_account_needs_hop", organization_id=organization_id, api=api)
        return None
    return access or None

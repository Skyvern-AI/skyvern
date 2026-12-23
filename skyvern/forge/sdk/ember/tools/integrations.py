from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any, Literal, cast

import structlog
from fastapi import HTTPException
from pydantic import JsonValue

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.ember.blocker_signal import stash_blocker_signal
from skyvern.forge.sdk.ember.connected_accounts import ConnectionCardPayload, request_user_id
from skyvern.forge.sdk.ember.context import CREATE_GOOGLE_SHEET_TOOL_NAME, EmberContext
from skyvern.forge.sdk.ember.request_policy import RequestPolicy
from skyvern.forge.sdk.ember.runtime import AgentContext
from skyvern.forge.sdk.ember.secret_scrub import scrub_secrets_from_structure
from skyvern.forge.sdk.ember.tools.credentials import (
    _connection_approval_blocker_signal,
    admitted_connection_ids,
    clear_connection_denials,
    connected_account_choices,
)
from skyvern.forge.sdk.integrations.catalog import (
    IntegrationAccount,
    IntegrationEntry,
    OAuthProvider,
    action_credential_backends,
    connect_via,
    ember_payload,
    entry_credential_backends,
    integrations_for_org,
)
from skyvern.forge.sdk.integrations.connected_accounts import OrgConnection, org_connections_by_id
from skyvern.forge.sdk.integrations.google import client as google_client
from skyvern.forge.sdk.schemas.ember import EmberCreatedSpreadsheet
from skyvern.forge.sdk.schemas.google_oauth import STATE_ACTIVE, GoogleOAuthCredentialBase
from skyvern.forge.sdk.services import google_oauth_service, google_sheets_service, microsoft_oauth_service
from skyvern.forge.sdk.services.request_principal import enforce_principal_role, get_request_principal, human_user_id
from skyvern.forge.sdk.settings_manager import SettingsManager
from skyvern.schemas.google_sheets import (
    GoogleSheetsAPIError,
    build_a1,
    column_index_to_letter,
    extract_sheet_gid,
    extract_spreadsheet_id,
    is_plain_cell_range,
)

LOG = structlog.get_logger()

_SHEET_READ_TIMEOUT_SECONDS = 5.0
_SHEET_MAX_ROWS = 50
_SHEET_MAX_COLUMNS = 26
_SHEET_MAX_CELL_CHARS = 200
_SHEET_MAX_TABS = 50
_SHEET_MAX_VALUE_CHARS = 12_000
_SHEET_ERROR_MESSAGE_MAX_CHARS = 200
_SHEET_METADATA_FIELDS = "properties(title),sheets(properties(sheetId,title,gridProperties(rowCount,columnCount)))"
_SHEET_VALUES_FIELDS = "sheets(data(rowData(values(formattedValue))))"

SheetConnectionStatus = Literal["opened", "no_access", "token_unavailable", "error"]


async def _list_integrations(params: dict[str, Any], ctx: AgentContext) -> dict[str, Any]:
    user_id = human_user_id(get_request_principal(), ctx.organization_id)
    entries = await integrations_for_org(ctx.organization_id, user_id=user_id)
    integration_id = params.get("integration_id")
    if not integration_id:
        integrations = [ember_payload(entry, schemas=False) for entry in entries]
    else:
        integrations = [ember_payload(entry) for entry in entries if entry.id == integration_id]
        if not integrations:
            return {
                "ok": False,
                "error": f"No integration has the id `{integration_id}`; call without `integration_id` to list them.",
            }
    return {"ok": True, "data": {"integrations": integrations, "count": len(integrations)}}


def _setup_url(entry: IntegrationEntry) -> str | None:
    if entry.kind == "external":
        return entry.learn_more_url
    path = app.AGENT_FUNCTION.integration_setup_path(entry)
    return f"{settings.SKYVERN_APP_URL.rstrip('/')}{path}" if path else None


async def _request_connection(
    integration_id: str, connection_id: str | None, ctx: EmberContext, action_id: str | None = None
) -> dict[str, Any]:
    user_id = human_user_id(get_request_principal(), ctx.organization_id)
    entry = next(
        (
            entry
            for entry in await integrations_for_org(ctx.organization_id, user_id=user_id)
            if entry.id == integration_id
        ),
        None,
    )
    if entry is None:
        return {
            "ok": False,
            "error": f"No integration has the id `{integration_id}`; use an `id` from list_integrations.",
        }
    entry_backends = entry_credential_backends(entry)
    action_backends = entry_backends
    connected_gmail_only = False
    if action_id is not None:
        action = next((action for action in entry.actions if action.id == action_id), None)
        if action is None:
            return {
                "ok": False,
                "error": f"`{integration_id}` has no action `{action_id}`; use an action `id` from list_integrations.",
            }
        action_backends = action_credential_backends(entry, action)
        # block_inputs pins a fixed block field as a JSON-schema `const`.
        credential_source = action.inputs.get("properties", {}).get("credential_source") or {}
        connected_gmail_only = entry.id == "gmail" and credential_source.get("const") == "nango"
        if connected_gmail_only:
            action_backends = frozenset({"nango"})
    # A plain later call for the same entry replaces its card, so it keeps a Connected-Gmail-only card's restriction;
    # a call naming an action decides for itself.
    connected_gmail_only = connected_gmail_only or (
        action_id is None
        and any(c["integrationId"] == entry.id and c.get("connectedGmailOnly") for c in ctx.connection_cards)
    )
    # A new Connected Gmail account cannot be added; only a usable or repairable existing one gets a card.
    if (
        connected_gmail_only
        and entry.accounts_unavailable != "read_failed"
        and _own_connected_gmail(entry, connected_gmail_only, allow_reconnect=True) is None
    ):
        kept = [c for c in ctx.connection_cards if c["integrationId"] != entry.id]
        withdrawn = len(kept) < len(ctx.connection_cards)
        ctx.connection_cards = kept
        return {
            "ok": True,
            "data": {
                "status": "not_offered",
                "integration_id": entry.id,
                "action_id": action_id,
                "reason": "This action runs only with an existing Connected Gmail account, and new Connected Gmail "
                "accounts can't be added."
                if "nango" in (entry.additional_credential_backends or [])
                else "This action runs only with a Connected Gmail account, and Connected Gmail is not "
                "available to this organization.",
                **({"earlier_card_withdrawn": True} if withdrawn else {}),
            },
        }
    target: OrgConnection | None = None
    if connection_id is not None:
        connections = await org_connections_by_id(ctx.organization_id, request_user_id(ctx.organization_id))
        target = next((connection for connection in connections if connection.id == connection_id), None)
    # A Google reconnect keeps the row and adds the entry's profile to its grants; Microsoft has no in-place
    # reconnect from chat. A Google sign-in account cannot gain a Connected Gmail action, so it is not reconnected
    # for one.
    reconnect_in_place = (
        not connected_gmail_only and target is not None and target.provider == entry.oauth_provider == "google"
    )
    has_native_drive_account = any(account.provider == "google" for account in entry.accounts or [])
    if (
        entry.id == "google_drive"
        and action_id is not None
        and action_backends == frozenset({"native"})
        and "nango" in entry_backends
        and user_id is not None
        and entry.native_accounts_unavailable != "read_failed"
        and not has_native_drive_account
        and not reconnect_in_place
        and connect_via(entry) == "broker"
    ):
        kept = [c for c in ctx.connection_cards if c["integrationId"] != entry.id]
        withdrawn = len(kept) < len(ctx.connection_cards)
        ctx.connection_cards = kept
        available_action_ids = [
            candidate.id for candidate in entry.actions if "nango" in action_credential_backends(entry, candidate)
        ]
        return {
            "ok": True,
            "data": {
                "status": "not_offered",
                "integration_id": entry.id,
                "action_id": action_id,
                "reason": "This action requires a native Google Drive account, but new Drive connections use "
                "Connected Google Drive in this organization.",
                "available_action_ids": available_action_ids,
                **({"earlier_card_withdrawn": True} if withdrawn else {}),
            },
        }
    unavailable = {"accounts_unavailable": entry.accounts_unavailable} if entry.accounts_unavailable else {}
    # A not_enabled entry's page shows it as unavailable on this deployment, so it is no way through.
    offered_elsewhere = entry.status == "live" and entry.accounts_unavailable != "not_enabled"
    setup_url = _setup_url(entry) if offered_elsewhere else None
    if setup_url is not None:
        return {
            "ok": True,
            "data": {
                "status": "setup_page",
                "integration_id": entry.id,
                "kind": entry.kind,
                "url": setup_url,
                "accounts": _offered_accounts(entry, action_backends),
                **unavailable,
            },
        }
    if entry.status != "live" or entry.oauth_provider not in ("google", "microsoft"):
        return {
            "ok": True,
            "data": {"status": "not_offered", "integration_status": entry.status, "kind": entry.kind, **unavailable},
        }
    organize = action_id in {"label_email", "archive_email", "move_email", "mark_email_read"}
    native_gmail_organize = entry.id == "gmail" and organize and "native" in action_backends
    scope_profile = entry.oauth_scope_profile
    required_scopes = list(entry.required_scopes or [])
    if native_gmail_organize:
        scope_profile = google_oauth_service.GOOGLE_OAUTH_SCOPE_PROFILE_GMAIL_ORGANIZE
        required_scopes = [google_oauth_service.GOOGLE_GMAIL_MODIFY_SCOPE]
    elif entry.id == "outlook":
        previous: list[str] = next(
            (c["requiredScopes"] for c in ctx.connection_cards if c["integrationId"] == entry.id), []
        )
        send = action_id == "send_email" or "Mail.Send" in previous
        organize = organize or "Mail.ReadWrite" in previous
        if send and organize:
            scope_profile = microsoft_oauth_service.MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL_SEND_ORGANIZE
        elif organize:
            scope_profile = microsoft_oauth_service.MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL_ORGANIZE
        elif send:
            scope_profile = microsoft_oauth_service.MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL_SEND
        if send:
            required_scopes.append("Mail.Send")
        if organize:
            required_scopes.append("Mail.ReadWrite")
    card: ConnectionCardPayload = {
        "integrationId": entry.id,
        "integrationName": entry.name,
        # Narrowed to google or microsoft by the live-entry check above.
        "provider": cast(OAuthProvider, entry.oauth_provider),
        "scopeProfile": scope_profile,
        "requiredScopes": required_scopes
        if native_gmail_organize
        else list(entry.capability_scopes or required_scopes),
        "reconnectConnectionId": connection_id if reconnect_in_place else None,
        "credentialBackends": sorted(action_backends),
    }
    if connected_gmail_only:
        card["connectedGmailOnly"] = True
    ctx.connection_cards = [*(c for c in ctx.connection_cards if c["integrationId"] != entry.id), card]
    accounts = _offered_accounts(entry, action_backends)
    if (
        entry.id == "outlook"
        and accounts is not None
        and (
            "Mail.ReadWrite" in required_scopes
            or ("Mail.Send" in required_scopes and SettingsManager.get_settings().WORKFLOW_INTEGRATION_UPDATES_ENABLED)
        )
    ):
        owners = await app.AGENT_FUNCTION.outlook_send_visible_owners(ctx.organization_id, user_id)
        if owners is not None:
            accounts = [
                account if owners[account["connection_id"]] else {**account, "state": "error"}
                for account in accounts
                if account["connection_id"] in owners
            ]
    data: dict[str, Any] = {
        "status": "offered",
        "integration_id": entry.id,
        "provider": entry.oauth_provider,
        "reconnect_in_place": reconnect_in_place,
        "accounts": accounts,
        **unavailable,
    }
    # Connected Gmail grants its own fixed mailbox access, not the entry's required_scopes.
    if connected_gmail_only:
        data["connected_gmail_only"] = True
    else:
        data["required_scopes"] = required_scopes
    if connection_id is not None:
        data["connection"] = target.facts() if target is not None else {"connection_id": connection_id, "found": False}
    adds_gmail_account = connection_id is None or connected_gmail_only
    if (
        entry.id == "gmail"
        and adds_gmail_account
        and (own_gmail := _own_connected_gmail(entry, connected_gmail_only)) is not None
    ):
        data["connected_gmail_limit"] = {
            "connection_id": own_gmail.connection_id,
            "can_add_another": False,
            "rule": "Connected Gmail allows one active account per user, and this user already has theirs. The card "
            "shows that account and cannot add a second one. To use a different Gmail account, the user reconnects "
            "or disconnects this one on the Integrations page.",
        }
    return {"ok": True, "data": data}


def _offered_accounts(entry: IntegrationEntry, backends: frozenset[str]) -> list[dict[str, Any]] | None:
    # Only an entry that runs on more than one backend narrows its accounts to the ones the action can use.
    if entry.accounts is None or len(entry_credential_backends(entry)) < 2:
        return ember_payload(entry)["accounts"]
    return [
        account.model_dump(exclude_none=True)
        for account in entry.accounts
        if ("nango" if account.provider == "nango" else "native") in backends
    ]


def _own_connected_gmail(
    entry: IntegrationEntry, connected_gmail_only: bool, *, allow_reconnect: bool = False
) -> IntegrationAccount | None:
    # The shared precedence table decides the card's flow: a native one (an org with native Gmail) can add accounts.
    if entry.id != "gmail" or "nango" not in (entry.additional_credential_backends or []):
        return None
    if not connected_gmail_only and connect_via(entry) != "broker":
        return None
    accounts = entry.accounts or []
    return next(
        (
            account
            for account in accounts
            if account.provider == "nango"
            and (
                account.state == STATE_ACTIVE
                or (allow_reconnect and account.state == "needs_reconnect" and account.sign_in_failed)
            )
        ),
        None,
    )


def _sheets_capable(connections: list[GoogleOAuthCredentialBase]) -> list[GoogleOAuthCredentialBase]:
    return [
        connection
        for connection in connections
        if connection.state == STATE_ACTIVE
        and google_oauth_service.GOOGLE_SHEETS_DATA_SCOPE in connection.scopes_granted
    ]


@dataclass(frozen=True)
class _SheetOpenAttempt:
    status: SheetConnectionStatus
    reason: str | None = None
    access_token: str | None = field(default=None, repr=False)
    metadata: dict[str, Any] | None = None


@dataclass(frozen=True)
class _SheetTab:
    title: str
    gid: int
    row_count: int
    column_count: int


def _sheet_error_reason(error: GoogleSheetsAPIError, access_token: str) -> str:
    code = f" {error.code}" if error.code else ""
    message = error.message.replace(access_token, "[token]")[:_SHEET_ERROR_MESSAGE_MAX_CHARS]
    return f"{error.status}{code}: {message}"


async def _open_sheet_through_connection(
    organization_id: str, connection_id: str, spreadsheet_id: str
) -> _SheetOpenAttempt:
    access_token = await app.AGENT_FUNCTION.get_google_sheets_credentials(organization_id, connection_id)
    if access_token is None:
        return _SheetOpenAttempt("token_unavailable")
    try:
        metadata = await google_sheets_service.values_get(
            access_token=access_token,
            spreadsheet_id=spreadsheet_id,
            ranges="",
            fields=_SHEET_METADATA_FIELDS,
        )
    except GoogleSheetsAPIError as error:
        reason = _sheet_error_reason(error, access_token)
        # A 404 stays per connection: a sheet one account cannot find may still open through another.
        if error.status == 404 or (error.status == 403 and error.code != google_client.RECONNECT_REQUIRED_CODE):
            return _SheetOpenAttempt("no_access", reason=reason)
        return _SheetOpenAttempt("error", reason=reason)
    return _SheetOpenAttempt("opened", access_token=access_token, metadata=metadata)


async def _bounded_sheet_open(organization_id: str, connection_id: str, spreadsheet_id: str) -> _SheetOpenAttempt:
    try:
        return await asyncio.wait_for(
            _open_sheet_through_connection(organization_id, connection_id, spreadsheet_id),
            timeout=_SHEET_READ_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        return _SheetOpenAttempt("error", reason="timeout")
    except Exception as error:
        LOG.warning(
            "ember_read_google_sheet_open_failed",
            organization_id=organization_id,
            connection_id=connection_id,
            exc_info=True,
        )
        return _SheetOpenAttempt("error", reason=type(error).__name__)


def _sheet_tabs(metadata: dict[str, Any]) -> list[_SheetTab]:
    tabs: list[_SheetTab] = []
    for sheet in metadata.get("sheets") or []:
        properties = sheet.get("properties") or {}
        if properties.get("sheetId") is None or properties.get("title") is None:
            continue
        grid = properties.get("gridProperties") or {}
        tabs.append(
            _SheetTab(
                title=str(properties["title"]),
                gid=int(properties["sheetId"]),
                row_count=int(grid.get("rowCount") or 0),
                column_count=int(grid.get("columnCount") or 0),
            )
        )
    return tabs


def _first_rows_range(tab: _SheetTab) -> str | None:
    if not tab.row_count or not tab.column_count:
        return None
    last_column = column_index_to_letter(min(tab.column_count, _SHEET_MAX_COLUMNS) - 1)
    return build_a1(tab.title, f"A1:{last_column}{min(tab.row_count, _SHEET_MAX_ROWS)}")


def _bounded_sheet_values(payload: dict[str, Any]) -> tuple[list[list[str]], bool]:
    # Picked by its data, so a response that also lists other tabs cannot read as an empty range.
    grids: list[dict[str, Any]] = next(
        (sheet["data"] for sheet in payload.get("sheets") or [] if sheet.get("data")), []
    )
    row_data = (grids[0].get("rowData") or []) if grids else []
    rows: list[list[str]] = []
    truncated = len(row_data) > _SHEET_MAX_ROWS
    used_chars = 0
    for row in row_data[:_SHEET_MAX_ROWS]:
        cells = row.get("values") or []
        truncated = truncated or len(cells) > _SHEET_MAX_COLUMNS
        values: list[str] = []
        for cell in cells[:_SHEET_MAX_COLUMNS]:
            text = str(cell.get("formattedValue") or "")
            truncated = truncated or len(text) > _SHEET_MAX_CELL_CHARS
            text = text[:_SHEET_MAX_CELL_CHARS]
            # Counted as serialized: non-ASCII text is escaped to several characters in the tool result.
            used_chars += len(json.dumps(text))
            if used_chars > _SHEET_MAX_VALUE_CHARS:
                return ([*rows, values] if values else rows), True
            values.append(text)
        rows.append(values)
    return rows, truncated


async def _read_sheet_values(
    access_token: str, spreadsheet_id: str, tabs: list[_SheetTab], gid: int | None, requested_range: str | None
) -> dict[str, Any]:
    gid_tab = next((tab for tab in tabs if tab.gid == gid), None)
    plain_cells = requested_range is not None and is_plain_cell_range(requested_range.upper())
    if gid is not None and gid_tab is None and (plain_cells or not requested_range):
        return {"values_error": f"gid {gid} in the URL matches no tab of this spreadsheet."}
    first_rows_tab: _SheetTab | None = None
    if requested_range:
        # A plain cell range with no tab prefix reads the first tab, so the tab the URL names is made explicit.
        on_gid_tab = build_a1(gid_tab.title, requested_range) if gid_tab is not None and plain_cells else None
        values_range: str | None = on_gid_tab or requested_range
    else:
        first_rows_tab = gid_tab if gid_tab is not None else (tabs[0] if tabs else None)
        values_range = _first_rows_range(first_rows_tab) if first_rows_tab is not None else None
    if values_range is None:
        return {}
    try:
        payload = await asyncio.wait_for(
            google_sheets_service.values_get(
                access_token=access_token,
                spreadsheet_id=spreadsheet_id,
                ranges=values_range,
                fields=_SHEET_VALUES_FIELDS,
            ),
            timeout=_SHEET_READ_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        return {"range": values_range, "values_error": "timeout"}
    except GoogleSheetsAPIError as error:
        return {"range": values_range, "values_error": _sheet_error_reason(error, access_token)}
    except ValueError as error:
        return {"range": values_range, "values_error": type(error).__name__}
    values, truncated = _bounded_sheet_values(payload)
    if first_rows_tab is not None:
        truncated = (
            truncated
            or (len(values) == _SHEET_MAX_ROWS and first_rows_tab.row_count > _SHEET_MAX_ROWS)
            or (
                first_rows_tab.column_count > _SHEET_MAX_COLUMNS
                and any(len(row) == _SHEET_MAX_COLUMNS for row in values)
            )
        )
    return {"range": values_range, "values": values, "truncated": truncated}


async def _read_google_sheet(params: dict[str, Any], ctx: AgentContext) -> dict[str, Any]:
    spreadsheet_url = str(params.get("spreadsheet_url") or "")
    try:
        spreadsheet_id = extract_spreadsheet_id(spreadsheet_url)
    except ValueError:
        return {"ok": False, "error": "spreadsheet_url is not a Google Sheets URL."}
    policy = ctx.request_policy if isinstance(ctx.request_policy, RequestPolicy) else None
    user_provided = policy is not None and spreadsheet_id in policy.user_provided_spreadsheet_ids
    if not user_provided and not any(
        created.spreadsheet_id == spreadsheet_id for created in await _chat_created_spreadsheets(ctx)
    ):
        return {
            "ok": False,
            "error": "This spreadsheet is not in a URL the user wrote in this chat, so it was not read.",
        }

    visible = await google_oauth_service.get_visible_credentials_for_org(ctx.organization_id)
    requested_connection_id = params.get("connection_id")
    connections: list[dict[str, Any]] = []
    if requested_connection_id:
        # A named connection is tried whatever its scopes, so the result is Google's answer, not a scope guess.
        eligible = [
            connection
            for connection in visible
            if connection.id == requested_connection_id and connection.state == STATE_ACTIVE
        ]
        if not eligible:
            connections.append({"connection_id": str(requested_connection_id), "status": "not_eligible"})
    else:
        eligible = _sheets_capable(visible)

    attempts = await asyncio.gather(
        *(_bounded_sheet_open(ctx.organization_id, connection.id, spreadsheet_id) for connection in eligible)
    )
    for connection, attempt in zip(eligible, attempts):
        row: dict[str, Any] = {
            "connection_id": connection.id,
            "name": connection.credential_name,
            "status": attempt.status,
        }
        if connection.email_address:
            row["email_address"] = connection.email_address
        if attempt.reason:
            row["reason"] = attempt.reason
        connections.append(row)

    data: dict[str, Any] = {"spreadsheet_id": spreadsheet_id, "connections": connections}
    opened = next(
        ((connection, attempt) for connection, attempt in zip(eligible, attempts) if attempt.status == "opened"),
        None,
    )
    access_token = opened[1].access_token if opened is not None else None
    if opened is not None and access_token is not None:
        connection, attempt = opened
        metadata = attempt.metadata or {}
        tabs = _sheet_tabs(metadata)
        title = (metadata.get("properties") or {}).get("title")
        data["title"] = str(title)[:_SHEET_MAX_CELL_CHARS] if title is not None else None
        data["tabs"] = [
            {"title": tab.title, "gid": tab.gid, "row_count": tab.row_count, "column_count": tab.column_count}
            for tab in tabs[:_SHEET_MAX_TABS]
        ]
        if len(tabs) > _SHEET_MAX_TABS:
            data["tabs_total"] = len(tabs)
        data["read_through"] = connection.id
        requested_range = params.get("range")
        data.update(
            await _read_sheet_values(
                access_token,
                spreadsheet_id,
                tabs,
                extract_sheet_gid(spreadsheet_url),
                str(requested_range) if requested_range else None,
            )
        )
    scrubbed: dict[str, Any] = scrub_secrets_from_structure(ctx, data)
    return {"ok": True, "data": scrubbed}


def _sheet_create_result(
    ctx: AgentContext,
    record: EmberCreatedSpreadsheet,
    status: Literal["created", "already_created"],
    first_sheet_name: str | None = None,
) -> dict[str, JsonValue]:
    clear_connection_denials(ctx, raised_by_create=True)
    data: dict[str, JsonValue] = {"status": status, **record.model_dump()}
    if first_sheet_name:
        data["first_sheet_name"] = first_sheet_name
    return {"ok": True, "data": data}


def _sheet_outcome_unknown(title: str, account: str, reason: str) -> dict[str, JsonValue]:
    return {
        "ok": False,
        "outcome_unknown": True,
        "error": f"Google did not confirm whether the spreadsheet was created ({reason}). A spreadsheet titled "
        f"'{title}' may now exist in {account}'s Drive; ask the user to check there. This chat will not create "
        "another sheet with this title in this account.",
    }


async def _chat_created_spreadsheets(ctx: AgentContext) -> list[EmberCreatedSpreadsheet]:
    if not isinstance(ctx, EmberContext) or ctx.workflow_copilot_chat_id is None:
        return []
    return await app.DATABASE.workflow_params.list_ember_created_spreadsheets(
        ctx.organization_id, ctx.workflow_copilot_chat_id
    )


async def _create_google_sheet(title: str, connection_id: str, ctx: AgentContext) -> dict[str, JsonValue]:
    result = await _attempt_google_sheet_create(title, connection_id, ctx)
    data = result.get("data")
    result["data"] = {
        **(data if isinstance(data, dict) else {}),
        "created_this_chat": [
            created.model_dump() for created in await _chat_created_spreadsheets(ctx) if created.spreadsheet_id
        ],
    }
    return result


async def _attempt_google_sheet_create(title: str, connection_id: str, ctx: AgentContext) -> dict[str, JsonValue]:
    title = title.strip()
    connection_id = connection_id.strip()
    if not title or not connection_id:
        return {"ok": False, "error": "Nothing was created: title and connection_id are both required."}
    principal = get_request_principal()
    if principal is None:
        return {"ok": False, "error": "Nothing was created: creating a Google Sheet needs a signed-in requester."}
    try:
        await enforce_principal_role(principal, "google_sheet.create")
    except HTTPException as exc:
        if exc.status_code == 403:
            detail = exc.detail.get("message") if isinstance(exc.detail, dict) else exc.detail
            reason = f" ({detail})" if isinstance(detail, str) and detail else ""
            return {
                "ok": False,
                "error": "Nothing was created: the person in this chat does not have the google_sheet.create "
                f"permission, which creating a Google Sheet needs{reason}. An Admin can grant it.",
            }
        return {
            "ok": False,
            "error": f"Nothing was created: permissions could not be verified just now ({exc.status_code}).",
        }

    connections = await org_connections_by_id(ctx.organization_id, request_user_id(ctx.organization_id))
    google_accounts = [
        connection for connection in connections if connection.provider == "google" and connection.active
    ]
    connection = next((account for account in google_accounts if account.id == connection_id), None)
    if connection is None:
        return {
            "ok": False,
            "error": "Nothing was created: connection_id is not an active Google connection of this organization.",
            "data": {"google_connections": [account.facts() for account in google_accounts]},
        }

    policy = ctx.request_policy if isinstance(ctx.request_policy, RequestPolicy) else None
    admitted = await admitted_connection_ids(
        [connection_id],
        tool_activity=ctx.tool_activity,
        organization_id=ctx.organization_id,
        request_policy=policy,
        listing_admits=(),
        admit_bound=[connection_id],
    )
    blocker = _connection_approval_blocker_signal(
        [connection_id],
        policy,
        admitted_ids=admitted,
        action="create the Google Sheet",
        blocked_tool=CREATE_GOOGLE_SHEET_TOOL_NAME,
        acting_refs=[connection_id],
    )
    if blocker is not None:
        error = stash_blocker_signal(ctx, blocker)
        if ctx.blocker_signal is blocker:
            ctx.connected_account_recovery_choices = (
                await connected_account_choices(
                    ctx.organization_id,
                    [{"block_type": "google_sheets_write", "credential_id": connection_id}],
                    [connection_id],
                )
                or []
            )
        return {"ok": False, "error": error}

    chat_id = ctx.workflow_copilot_chat_id if isinstance(ctx, EmberContext) else None
    if chat_id is None:
        return {"ok": False, "error": "Nothing was created: there is no chat to record the new sheet in."}
    account = connection.email_address or connection.name
    access_token = await app.AGENT_FUNCTION.get_google_sheets_credentials(ctx.organization_id, connection_id)
    if access_token is None:
        return {
            "ok": False,
            "error": f"Nothing was created: no access token could be minted for {account}. The user reconnects "
            "that account, then this can be tried again.",
        }

    # The claim is held on the chat row, so every later or concurrent turn, on any pod, sees it before creating.
    prior = await app.DATABASE.workflow_params.claim_ember_spreadsheet_create(
        ctx.organization_id, chat_id, title, connection_id
    )
    if prior is not None:
        if prior.spreadsheet_id is not None:
            return _sheet_create_result(ctx, prior, "already_created")
        return _sheet_outcome_unknown(title, account, "an earlier create for this title in this chat was not confirmed")
    try:
        created = await google_sheets_service.create_spreadsheet(access_token, title)
    except GoogleSheetsAPIError as error:
        reason = _sheet_error_reason(error, access_token)
        refused = 400 <= error.status < 500 and error.status not in (408, 429)
        LOG.warning(
            "ember_create_google_sheet_failed",
            organization_id=ctx.organization_id,
            connection_id=connection_id,
            status=error.status,
            outcome="refused" if refused else "unknown",
        )
        if refused:
            await app.DATABASE.workflow_params.settle_ember_spreadsheet_create(
                ctx.organization_id, chat_id, title, connection_id, None
            )
            return {"ok": False, "error": f"Google refused the create, so nothing was created: {reason}"}
        return _sheet_outcome_unknown(title, account, reason)
    except Exception as error:
        LOG.warning(
            "ember_create_google_sheet_failed",
            organization_id=ctx.organization_id,
            connection_id=connection_id,
            exc_info=True,
        )
        return _sheet_outcome_unknown(title, account, type(error).__name__)

    record = EmberCreatedSpreadsheet(
        title=title,
        connection_id=connection_id,
        spreadsheet_id=created.id,
        spreadsheet_url=created.web_view_link or f"https://docs.google.com/spreadsheets/d/{created.id}/edit",
    )
    try:
        await app.DATABASE.workflow_params.settle_ember_spreadsheet_create(
            ctx.organization_id, chat_id, title, connection_id, record
        )
    except Exception:
        # The claim stays, so later turns report this create as unconfirmed instead of making a second sheet.
        LOG.warning(
            "ember_create_google_sheet_record_failed",
            organization_id=ctx.organization_id,
            connection_id=connection_id,
            spreadsheet_id=created.id,
            exc_info=True,
        )
    LOG.info(
        "ember_google_sheet_created",
        organization_id=ctx.organization_id,
        connection_id=connection_id,
        spreadsheet_id=created.id,
    )
    return _sheet_create_result(ctx, record, "created", created.first_sheet_name)

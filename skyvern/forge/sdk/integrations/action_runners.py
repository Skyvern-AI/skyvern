"""Catalog actions that run as our own code, not a workflow block (``runs_via: runner:<name>``). Only the
integration_action block calls a runner; no workflow definition can name one."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import structlog

from skyvern.constants import EMBER_TEST_RUN_UNSUPPORTED_CODE
from skyvern.forge import app
from skyvern.forge.sdk.integrations.catalog import (
    DRIVE_CREATE_FILE_ACTION,
    action_credential_backends,
    all_integration_entries,
    lookup_action,
    runner_action,
)
from skyvern.forge.sdk.integrations.connected_accounts import (
    AccountApi,
    UseHop,
    org_connections_by_id,
    resolve_account_token,
)
from skyvern.forge.sdk.integrations.credential_resolution import CONNECT_ACCOUNT_DIRECTLY
from skyvern.forge.sdk.integrations.google import calendar as google_calendar
from skyvern.forge.sdk.integrations.google.client import RECONNECT_REQUIRED_CODE, is_rate_limit_reason
from skyvern.forge.sdk.integrations.google.drive_download import run_drive_download
from skyvern.forge.sdk.integrations.http import ProviderAPIError
from skyvern.forge.sdk.schemas.google_drive import (
    GOOGLE_DRIVE_EMBER_TEST_RUN_REASON,
    GOOGLE_DRIVE_LITERAL_SELECTION_REASON,
    GOOGLE_DRIVE_OWNER_UNCONFIRMED_REASON,
    GOOGLE_DRIVE_RESAVE_REASON,
    GOOGLE_DRIVE_RUN_NOT_SUPPORTED_REASON,
    GoogleDriveHopRefusal,
)
from skyvern.forge.sdk.services import google_drive_service, google_oauth_service

LOG = structlog.get_logger()


class ActionRunFailed(Exception):
    """A refusal or failure whose message is already written for the person running the block."""

    def __init__(self, reason: str, output: dict[str, Any] | None = None, error_code: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.output = output
        self.error_code = error_code


@dataclass(frozen=True)
class ActionRunContext:
    workflow_run_id: str
    workflow_run_block_id: str
    hop_token: str | None
    broker_connection: bool
    hop_refusal: str | None = None


ActionRunner = Callable[[str, str, str, Mapping[str, Any], ActionRunContext], Awaitable[dict[str, Any]]]


def _text(inputs: Mapping[str, Any], name: str) -> str:
    value = inputs.get(name)
    return value.strip() if isinstance(value, str) else ""


def google_drive_hop_refusal(context: ActionRunContext) -> ActionRunFailed | None:
    if context.broker_connection and not context.hop_token:
        if context.hop_refusal == GoogleDriveHopRefusal.reconnect:
            return ActionRunFailed(CONNECT_ACCOUNT_DIRECTLY, error_code="reconnect_required")
        if context.hop_refusal == GoogleDriveHopRefusal.ember_test_run:
            return ActionRunFailed(
                GOOGLE_DRIVE_EMBER_TEST_RUN_REASON,
                error_code=EMBER_TEST_RUN_UNSUPPORTED_CODE,
            )
        if context.hop_refusal == GoogleDriveHopRefusal.run_not_supported:
            return ActionRunFailed(GOOGLE_DRIVE_RUN_NOT_SUPPORTED_REASON)
        if context.hop_refusal == GoogleDriveHopRefusal.owner_unconfirmed:
            return ActionRunFailed(GOOGLE_DRIVE_OWNER_UNCONFIRMED_REASON)
        if context.hop_refusal == GoogleDriveHopRefusal.unsafe_selection_input_source:
            return ActionRunFailed(GOOGLE_DRIVE_LITERAL_SELECTION_REASON)
        if context.hop_refusal == GoogleDriveHopRefusal.resave_required:
            return ActionRunFailed(GOOGLE_DRIVE_RESAVE_REASON, error_code="workflow_owner_resave_required")
    return None


async def run_google_drive_folder_action(
    organization_id: str,
    connection_id: str,
    action_id: str,
    inputs: Mapping[str, Any],
    context: ActionRunContext | None = None,
) -> dict[str, Any]:
    """List a folder, create a subfolder or move an item through one connected Google account of the organization."""
    if lookup_action("google_drive", action_id)[0] == "hidden":
        raise ActionRunFailed("Google Drive: this connected account is not available for this action yet.")
    # Minted for this organization's own connection, so both ends of a move go through one account of the
    # organization running the block.
    context = context or ActionRunContext("", "", None, False)
    if refusal := google_drive_hop_refusal(context):
        raise refusal
    found = runner_action("google_drive", action_id)
    if context.broker_connection and (found is None or "nango" not in action_credential_backends(*found)):
        raise ActionRunFailed("Google Drive: this connected account is not available for this action yet.")
    access = (
        UseHop()
        if context.broker_connection
        else await resolve_account_token(
            organization_id,
            connection_id,
            list(google_oauth_service.GOOGLE_DRIVE_STEP_SCOPES),
            api="google",
        )
    )
    if not access:
        raise ActionRunFailed(await google_oauth_service.describe_credential_failure(organization_id, connection_id))
    access_token = access if isinstance(access, str) else ""
    try:
        if action_id == "list_folder":
            if isinstance(access, UseHop):
                output = await app.AGENT_FUNCTION.list_google_drive_folder_for_run(
                    organization_id=organization_id,
                    workflow_run_id=context.workflow_run_id,
                    workflow_run_block_id=context.workflow_run_block_id,
                    connection_id=connection_id,
                    hop_token=context.hop_token,
                    folder=_text(inputs, "google_drive_folder_id"),
                    max_results=int(inputs.get("max_results") or 100),
                )
            else:
                output = await google_drive_service.list_folder(
                    access_token=access,
                    folder=_text(inputs, "google_drive_folder_id"),
                    max_results=int(inputs.get("max_results") or 100),
                )
        elif action_id == "search":
            output = await google_drive_service.find_files(
                access_token=access_token,
                name=_text(inputs, "name_contains"),
                folder=_text(inputs, "folder_id"),
                kind=_text(inputs, "kind") or "Files",
                max_results=int(inputs.get("max_results") or 10),
            )
        elif action_id == "create_folder":
            output = await google_drive_service.create_folder(
                access_token=access_token,
                parent_folder=_text(inputs, "parent_folder_id"),
                name=_text(inputs, "folder_name"),
            )
        elif action_id == "create_file":
            content = inputs.get("content")
            output = await google_drive_service.create_file(
                access_token=access_token,
                parent_folder=_text(inputs, "folder_id"),
                name=_text(inputs, "file_name"),
                file_type=(
                    _text(inputs, "file_type") or DRIVE_CREATE_FILE_ACTION.inputs["properties"]["file_type"]["default"]
                ),
                content=content if isinstance(content, str) else "",
            )
        else:
            output = await google_drive_service.move_file(
                access_token=access_token,
                item=_text(inputs, "file_id"),
                destination_folder=_text(inputs, "destination_folder_id"),
            )
    except ValueError as e:
        raise ActionRunFailed(f"Google Drive: {e}.", {"error": "invalid_input"}) from None
    except google_drive_service.GoogleDriveAPIError as e:
        # Codes and counts only: a Drive item's name is the customer's data.
        LOG.info(
            "Google Drive folder action failed",
            operation=action_id,
            organization_id=organization_id,
            status_code=e.status,
            reason=e.code,
        )
        raise ActionRunFailed(e.message, {"error": e.code or "drive_error", "status_code": e.status}) from None
    LOG.info(
        "Google Drive folder action finished",
        operation=action_id,
        organization_id=organization_id,
        item_count=output.get("count"),
    )
    return output


@dataclass(frozen=True)
class ProductActions:
    """One product on a provider sign-in: its calls by action id, its picker lists by kind and its error sentences."""

    entry_id: str
    api: AccountApi
    calls: Mapping[str, google_calendar.ActionCall]
    options: Mapping[str, google_calendar.OptionsCall]
    error_messages: Mapping[str, str]


PRODUCTS: tuple[ProductActions, ...] = (
    ProductActions(
        "google_calendar", "google", google_calendar.CALLS, google_calendar.OPTIONS, google_calendar.ERROR_MESSAGES
    ),
)


def _check_option_kinds_unique(products: tuple[ProductActions, ...]) -> None:
    owners: dict[tuple[str, str], str] = {}
    for product in products:
        for kind in product.options:
            if (product.api, kind) in owners:
                raise RuntimeError(f"{product.entry_id} and {owners[product.api, kind]} both list {kind!r}")
            owners[product.api, kind] = product.entry_id


_check_option_kinds_unique(PRODUCTS)


def action_error(entry_name: str, error: ProviderAPIError, overrides: Mapping[str, str]) -> str:
    """A sentence for a provider refusal. Never the provider's own message: it can echo IDs and names."""
    code, status = error.code, error.status
    if code and code in overrides:
        return overrides[code]
    if code == RECONNECT_REQUIRED_CODE or status == 401:
        sentence = f"Reconnect this account with {entry_name} access, then run again."
    elif status == 429 or (code and is_rate_limit_reason(code)):
        sentence = f"{entry_name} is limiting requests from this account. Run again in a few minutes."
    elif status == 403:
        sentence = f"The connected account cannot do this in {entry_name}."
    elif status == 404:
        sentence = f"{entry_name} cannot find this item, or the connected account cannot see it. Check the ID or link."
    else:
        sentence = f"{entry_name} could not complete this request (HTTP {status})."
    return f"{sentence} (reason: {code})" if code else sentence


async def _product_token(organization_id: str, connection_id: str, api: AccountApi, scopes: list[str]) -> str:
    token = await resolve_account_token(organization_id, connection_id, scopes, api=api)
    if token:
        return token
    if api == "google":
        raise ActionRunFailed(await google_oauth_service.describe_credential_failure(organization_id, connection_id))
    raise ActionRunFailed("Reconnect this Microsoft account with this app's access, or choose another account.")


def product_runner(product: ProductActions) -> ActionRunner:
    async def run(
        organization_id: str,
        connection_id: str,
        action_id: str,
        inputs: Mapping[str, Any],
        context: ActionRunContext | None = None,
    ) -> dict[str, Any]:
        found = runner_action(product.entry_id, action_id)
        call = product.calls.get(action_id)
        if found is None or call is None:
            raise ActionRunFailed(f"{product.entry_id}: unknown action {action_id!r}.")
        entry, action = found
        token = await _product_token(organization_id, connection_id, product.api, list(action.needs))
        try:
            output = await call(token, inputs, organization_id, context.workflow_run_id if context else "")
        except ValueError as e:
            raise ActionRunFailed(str(e), {"error": "invalid_input"}) from None
        except ProviderAPIError as e:
            LOG.info(
                "Integration action failed",
                integration=product.entry_id,
                operation=action_id,
                organization_id=organization_id,
                status_code=e.status,
                reason=e.code,
            )
            raise ActionRunFailed(
                f"{entry.name}: {action_error(entry.name, e, product.error_messages)}",
                {"error": e.code or "provider_error", "status_code": e.status},
                error_code=RECONNECT_REQUIRED_CODE if e.code == RECONNECT_REQUIRED_CODE else None,
            ) from None
        LOG.info(
            "Integration action finished",
            integration=product.entry_id,
            operation=action_id,
            organization_id=organization_id,
            item_count=output.get("count"),
        )
        return output

    return run


async def connection_options(
    organization_id: str, user_id: str | None, provider: str, connection_id: str, kind: str, parent: str | None
) -> tuple[list[dict[str, str]], bool]:
    """Picker choices of ``kind`` read with a Google or Microsoft account ``user_id`` may use."""
    product = next((p for p in PRODUCTS if p.api == provider and kind in p.options), None)
    if product is None:
        raise ActionRunFailed(f"{provider} has no list of {kind} choices.")
    connection = next(
        (found for found in await org_connections_by_id(organization_id, user_id) if found.id == connection_id), None
    )
    if (
        connection is None
        or not connection.active
        or connection.provider != provider
        or not connection.usable_by(user_id)
    ):
        raise LookupError(connection_id)
    entry = next(entry for entry in all_integration_entries() if entry.id == product.entry_id)
    token = await _product_token(organization_id, connection_id, product.api, list(entry.required_scopes or []))
    try:
        return await product.options[kind](token, parent)
    except ProviderAPIError as e:
        raise ActionRunFailed(f"{entry.name}: {action_error(entry.name, e, product.error_messages)}") from None


ACTION_RUNNERS: dict[str, ActionRunner] = {
    "google_drive_folder": run_google_drive_folder_action,
    "google_drive_download": run_drive_download,
    **{product.entry_id: product_runner(product) for product in PRODUCTS},
}

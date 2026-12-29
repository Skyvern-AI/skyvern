from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from functools import partial
from typing import Any, Literal

import structlog
from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from pydantic.alias_generators import to_camel

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType
from skyvern.forge.sdk.integrations.google import calendar as google_calendar
from skyvern.forge.sdk.schemas.google_oauth import GOOGLE_GMAIL_SEND_SCOPE, GoogleOAuthCredentialBase
from skyvern.forge.sdk.schemas.microsoft_oauth import MicrosoftOAuthCredentialBase
from skyvern.forge.sdk.services import google_oauth_service, microsoft_oauth_service
from skyvern.forge.sdk.settings_manager import SettingsManager
from skyvern.schemas.emails import INBOX_FILTER_FIELDS, ORGANIZE_ACTIONS_WITH_LABEL, EmailOrganizeAction
from skyvern.schemas.workflows import (
    BlockType,
    BlockYAML,
    EmailInboxBlockYAML,
    FileDownloadBlockYAML,
    FileDownloadTarget,
    FileStorageType,
    FileUploadBlockYAML,
    GoogleSheetsReadBlockYAML,
    GoogleSheetsWriteBlockYAML,
    PowerBIQueryBlockYAML,
    SendEmailBlockYAML,
)

LOG = structlog.get_logger()

IntegrationStatus = Literal["live", "comingSoon"]
# "trigger": the entry only offers triggers, so there is nothing to connect.
IntegrationKind = Literal["oauth", "credential_form", "external", "internal", "trigger"]
IntegrationCategory = Literal[
    "Workspace",
    "Communication",
    "Docs",
    "Payments",
    "CRM",
    "Automation",
    "Agent Orchestrators",
    "Credentials",
]
# Our own OAuth in this package. Cloud code adds its providers through AGENT_FUNCTION.get_cloud_oauth_providers().
OAuthProvider = Literal["google", "microsoft"]
AccountsUnavailable = Literal["not_enabled", "read_failed"]
IntegrationUnavailableReason = Literal["hipaa"]
OAUTH_ACCOUNT_PROVIDERS: frozenset[str] = frozenset({"google", "microsoft"})
ACCOUNT_READ_TIMEOUT_SECONDS = 5.0


class IntegrationAccount(BaseModel):
    connection_id: str | None = None
    provider: str
    name: str | None = None
    email_address: str | None = None
    state: str
    scopes_granted: list[str] | None = None
    source: Literal["organization", "instance_default"] | None = None
    # Read by the page's status only; Gmail send also needs the account's recorded Google identity.
    gmail_send_ready: bool | None = Field(default=None, exclude=True)


_CATALOG_MODEL_CONFIG = ConfigDict(alias_generator=to_camel, populate_by_name=True, frozen=True)


class IntegrationAction(BaseModel):
    model_config = _CATALOG_MODEL_CONFIG

    id: str
    name: str
    description: str
    inputs: dict[str, Any]
    outputs: dict[str, Any] = Field(default_factory=dict)
    # Provider scope strings, compared against IntegrationAccount.scopes_granted.
    needs: list[str] = Field(default_factory=list)
    acts: bool = False
    # "block:<BlockType value>", the existing block that runs the action, or "runner:<name>", our own code in
    # action_runners.ACTION_RUNNERS or a runner that cloud code supplies.
    runs_via: str
    agent_step: Literal["tool", "saved_block_only"] = "tool"
    requires_workflow_integration_updates_enabled: bool = Field(default=False, exclude=True)
    # How a caller with no workflow of its own runs the action. "needs_run": our own code that keeps files on a run, as
    # every block does, or parses them, which belongs in a worker. "never": it needs what earlier steps left on the run,
    # a signed-in person, or a saved workflow.
    standalone: Literal["needs_run", "never"] | None = Field(default=None, exclude=True)


class TriggerEventField(BaseModel):
    model_config = _CATALOG_MODEL_CONFIG

    pointer: str
    label: str
    # Missing or null in some events.
    optional: bool = False


class IntegrationTrigger(BaseModel):
    model_config = _CATALOG_MODEL_CONFIG

    id: str
    name: str
    description: str
    # One plain sentence for people. The description is written for Ember, whose payload leaves this out.
    summary: str
    source_kind: str
    settings_schema: dict[str, Any] | None
    # Values that are saved with the trigger and never shown again, each a write-only text.
    secrets_schema: dict[str, Any] | None = None
    example_event: dict[str, Any]
    event_fields: list[TriggerEventField] = Field(default_factory=list)
    needs: list[str] = Field(default_factory=list)
    fires_on_its_own: bool


class IntegrationEntry(BaseModel):
    model_config = _CATALOG_MODEL_CONFIG

    id: str
    name: str
    category: IntegrationCategory
    description: str
    keywords: list[str] = Field(default_factory=list)
    status: IntegrationStatus
    kind: IntegrationKind
    logo: str
    # A built-in OAuthProvider, or a provider id that cloud code supplies.
    oauth_provider: str | None = None
    oauth_scope_profile: str | None = None
    required_scopes: list[str] | None = None
    capability_scopes: list[str] | None = None
    credential_form_id: str | None = None
    learn_more_url: str | None = None
    to: str | None = None
    # The page numbers these sentences and shows text between backticks as code.
    setup_steps: list[str] = Field(default_factory=list, exclude_if=lambda steps: not steps)
    # The page groups entries by kind and keeps this order inside each group.
    position: int = Field(exclude=True)
    actions: list[IntegrationAction] = Field(default_factory=list)
    triggers: list[IntegrationTrigger] = Field(default_factory=list)
    accounts: list[IntegrationAccount] | None = None
    accounts_unavailable: AccountsUnavailable | None = None
    # Set only on the page's list: the page shows the entry's managed connection as disabled, with this reason.
    unavailable_reason: IntegrationUnavailableReason | None = None


def serialize_oauth_account(
    credential: GoogleOAuthCredentialBase | MicrosoftOAuthCredentialBase, provider: OAuthProvider
) -> dict[str, Any]:
    return oauth_account(credential, provider).model_dump(exclude_none=True)


def oauth_account(
    credential: GoogleOAuthCredentialBase | MicrosoftOAuthCredentialBase, provider: OAuthProvider
) -> IntegrationAccount:
    # Named fields rather than a model dump: both source models are token-free today,
    # so a dump would start leaking the day either one gains a token field.
    return IntegrationAccount(
        connection_id=credential.id,
        provider=provider,
        name=credential.credential_name,
        email_address=credential.email_address or None,
        state=credential.state,
        scopes_granted=list(credential.scopes_granted),
        gmail_send_ready=credential.gmail_send_ready if isinstance(credential, GoogleOAuthCredentialBase) else None,
    )


def page_payload(entry: IntegrationEntry) -> dict[str, Any]:
    excluded = {"accounts", "accounts_unavailable"}
    if entry.status == "comingSoon" and entry.kind == "oauth":
        excluded.update({"oauth_provider", "oauth_scope_profile", "required_scopes"})
    return entry.model_dump(by_alias=True, exclude_none=True, exclude=excluded)


# Most of an entry's size. Listing them for every entry goes past what Ember reads from one tool result.
_SCHEMA_FIELDS: dict[str, Any] = {
    "actions": {"__all__": {"inputs", "outputs"}},
    "triggers": {"__all__": {"settings_schema", "secrets_schema", "example_event", "event_fields", "summary"}},
}


def ember_payload(entry: IntegrationEntry, *, schemas: bool = True) -> dict[str, Any]:
    excluded: dict[str, Any] = {
        "accounts": True,
        "keywords": True,
        "logo": True,
        "setup_steps": True,
        "triggers": {"__all__": {"secrets_schema", "event_fields", "summary"}},
    }
    data = entry.model_dump(exclude_none=True, exclude=excluded if schemas else excluded | _SCHEMA_FIELDS)
    data["accounts"] = None if entry.accounts is None else [a.model_dump(exclude_none=True) for a in entry.accounts]
    return data


def entry_action(
    entries: Sequence[IntegrationEntry], integration_id: str, action_id: str
) -> tuple[IntegrationEntry, IntegrationAction] | None:
    for entry in entries:
        if entry.id == integration_id:
            for action in entry.actions:
                if action.id == action_id:
                    return entry, action
    return None


def block_inputs(yaml_class: type[BlockYAML], fields: Sequence[str], **fixed: str) -> dict[str, Any]:
    """JSON schema of the block fields a user fills; each fixed field is pinned with const."""
    schema = yaml_class.model_json_schema()
    properties: dict[str, Any] = {name: schema["properties"][name] for name in fields}
    properties |= {name: {"const": value, "default": value} for name, value in fixed.items()}
    inputs: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "required": [name for name in fields if name in schema.get("required", [])],
    }
    # Only the definitions a kept field reaches; pydantic always serializes refs as "#/$defs/<name>".
    defs = schema.get("$defs", {})
    used: dict[str, Any] = {}
    reached = json.dumps(properties)
    while names := [name for name in defs if name not in used and f'"#/$defs/{name}"' in reached]:
        used |= {name: defs[name] for name in names}
        reached = json.dumps([defs[name] for name in names])
    if used:
        inputs["$defs"] = used
    return inputs


def _block(block_type: BlockType) -> str:
    return f"block:{block_type.value}"


_EMAIL_INBOX_FIELDS = (
    "folder",
    "prompt",
    "sender",
    "subject",
    "newer_than_days",
    "max_results",
    "include_body",
    "download_attachments",
    *INBOX_FILTER_FIELDS,
)


def _read_inbox_action(email_client: str, needs: list[str]) -> IntegrationAction:
    return IntegrationAction(
        id="read_inbox",
        name="Read inbox",
        description="Find emails by sender, subject or age and read them, optionally with attachments.",
        inputs=block_inputs(EmailInboxBlockYAML, _EMAIL_INBOX_FIELDS, email_client=email_client),
        needs=needs,
        runs_via=_block(BlockType.EMAIL_INBOX),
    )


_ORGANIZE_FIELDS = ("folder", "prompt", "sender", "subject", "newer_than_days", "max_results", *INBOX_FILTER_FIELDS)


_ORGANIZE_ACTION_IDS = frozenset({"label_email", "archive_email", "move_email", "mark_email_read"})


def _organize_actions(email_client: Literal["gmail", "outlook"]) -> list[IntegrationAction]:
    outlook = email_client == "outlook"
    build = partial(_organize_action, email_client)
    return [
        build(
            "label_email",
            EmailOrganizeAction.LABEL,
            "Categorize email" if outlook else "Label email",
            "Find emails by sender, subject or age and add a category to each."
            if outlook
            else "Find emails by sender, subject or age and add an existing label to each.",
        ),
        build(
            "archive_email",
            EmailOrganizeAction.ARCHIVE,
            "Archive email",
            "Find emails by sender, subject or age and archive each.",
        ),
        build(
            "move_email",
            EmailOrganizeAction.MOVE,
            "Move email",
            "Find emails by sender, subject or age and move each to an existing folder."
            if outlook
            else "Find emails by sender, subject or age and move each from its folder to an existing label.",
        ),
        build(
            "mark_email_read",
            EmailOrganizeAction.MARK_READ,
            "Mark email read",
            "Find emails by sender, subject or age and mark each read.",
        ),
    ]


def _organize_action(
    email_client: str, action_id: str, action: EmailOrganizeAction, name: str, description: str
) -> IntegrationAction:
    outlook = email_client == "outlook"
    inputs = block_inputs(
        EmailInboxBlockYAML,
        (
            *_ORGANIZE_FIELDS,
            *(("organize_label",) if action in ORGANIZE_ACTIONS_WITH_LABEL else ()),
            "trigger_email",
            "skip_known_senders",
        ),
        email_client=email_client,
        **({"credential_source": "native"} if outlook else {}),
        organize_action=action.value,
    )
    if action in ORGANIZE_ACTIONS_WITH_LABEL:
        label = inputs["properties"]["organize_label"]
        title = "Label to add" if action == EmailOrganizeAction.LABEL else "Move to label"
        help_text = "Pick an existing label; it cannot come from an earlier step."
        if outlook:
            title = "Category" if action == EmailOrganizeAction.LABEL else "Destination folder"
            help_text = (
                "Enter the category name. Existing categories stay on the email."
                if action == EmailOrganizeAction.LABEL
                else "The name of an existing folder, such as Receipts or Archive. It cannot come from an earlier step."
            )
        inputs["properties"]["organize_label"] = {
            **label["anyOf"][0],
            "title": title,
            "description": help_text,
            "pattern": r"\S",
        }
        inputs["required"].append("organize_label")
    return IntegrationAction(
        id=action_id,
        name=name,
        description=description,
        inputs=inputs,
        needs=["Mail.ReadWrite"] if outlook else [google_oauth_service.GOOGLE_GMAIL_MODIFY_SCOPE],
        acts=True,
        runs_via=_block(BlockType.EMAIL_INBOX),
        agent_step="saved_block_only",
        standalone="never",
    )


def oauth_account_providers() -> frozenset[str]:
    return OAUTH_ACCOUNT_PROVIDERS | app.AGENT_FUNCTION.get_cloud_oauth_providers()


def listed_oauth_accounts(integrations: Sequence[Any]) -> list[dict[str, Any]]:
    # Older captures listed the accounts themselves as rows; current results nest them per entry.
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    providers = oauth_account_providers()
    for item in integrations:
        if not isinstance(item, dict):
            continue
        nested = item.get("accounts") if "accounts" in item else [item]
        for account in nested if isinstance(nested, list) else []:
            if not isinstance(account, dict) or account.get("provider") not in providers:
                continue
            connection_id = account.get("connection_id")
            if not isinstance(connection_id, str) or connection_id in seen:
                continue
            seen.add(connection_id)
            rows.append(account)
    return rows


_DRIVE_FOLDER_HELP = "A folder ID or link, a shared drive's ID for its top level, or root for My Drive."
# Every text input of these actions is required: a move names both ends, and nothing defaults to a folder.
_DRIVE_TEXT_INPUTS: dict[str, dict[str, str]] = {
    "google_drive_folder_id": {
        "format": "google_drive_folder",
        "title": "Folder",
        "description": _DRIVE_FOLDER_HELP,
    },
    "parent_folder_id": {
        "format": "google_drive_folder",
        "title": "Parent folder",
        "description": _DRIVE_FOLDER_HELP,
    },
    "folder_name": {"title": "Folder name", "description": "Name of the new folder."},
    "file_id": {
        "format": "google_drive_file",
        "title": "File or folder to move",
        "description": "The file's or folder's ID or Drive link.",
    },
    "destination_folder_id": {
        "format": "google_drive_folder",
        "title": "Destination folder",
        "description": _DRIVE_FOLDER_HELP,
    },
}


def _drive_field(
    inputs: dict[str, Any], field: str, *, title: str, description: str, fmt: str | None = None
) -> dict[str, Any]:
    properties = inputs["properties"]
    prop = {**properties[field]}
    if fmt is not None:
        prop["format"] = fmt
    prop["title"] = title
    prop["description"] = description
    return {
        **inputs,
        "properties": {
            **properties,
            field: prop,
        },
    }


def _drive_folder_action(
    action_id: str,
    name: str,
    description: str,
    fields: tuple[str, ...],
    *,
    acts: bool,
    **extra: dict[str, Any],
) -> IntegrationAction:
    properties: dict[str, Any] = {
        field: {"type": "string", **_DRIVE_TEXT_INPUTS[field], "pattern": r"\S"} for field in fields
    }
    return IntegrationAction(
        id=action_id,
        name=name,
        description=description,
        inputs={"type": "object", "properties": properties | extra, "required": list(fields)},
        needs=list(google_oauth_service.GOOGLE_DRIVE_SCOPES),
        acts=acts,
        runs_via="runner:google_drive_folder",
    )


_GOOGLE_DRIVE_ENTRY_ID = "google_drive"
DRIVE_FOLDER_ACTIONS: tuple[IntegrationAction, ...] = (
    _drive_folder_action(
        "list_folder",
        "List folder",
        "List the files and folders directly inside a Google Drive folder, including one in a shared drive.",
        ("google_drive_folder_id",),
        acts=False,
        max_results={"type": "integer", "minimum": 1, "maximum": 1000, "default": 100, "title": "Max results"},
    ),
    _drive_folder_action(
        "create_folder",
        "Create subfolder",
        "Create a folder inside a Google Drive folder, including one in a shared drive.",
        ("parent_folder_id", "folder_name"),
        acts=True,
    ),
    _drive_folder_action(
        "move_file",
        "Move file",
        "Move a file or folder into another Google Drive folder, within or between My Drive and shared drives.",
        ("file_id", "destination_folder_id"),
        acts=True,
    ),
)

DRIVE_CREATE_FILE_ACTION = IntegrationAction(
    id="create_file",
    name="Create file",
    description="Create a Google Sheet, Google Doc or text file in a folder.",
    inputs={
        "type": "object",
        "properties": {
            "folder_id": {
                "type": "string",
                "title": "Folder",
                "format": "google_drive_folder",
                "description": _DRIVE_FOLDER_HELP,
                "pattern": r"\S",
            },
            "file_name": {
                "type": "string",
                "title": "File name",
                "description": "Name of the new file.",
                "pattern": r"\S",
            },
            "file_type": {
                "type": "string",
                "title": "File type",
                "description": "Google Sheet, Google Doc or Text file.",
                "enum": ["Google Sheet", "Google Doc", "Text file"],
                "default": "Google Sheet",
            },
            "content": {
                "type": "string",
                "title": "Content",
                "description": "Text written into the new file. Leave empty for a blank file. Sheets import CSV: commas separate cells and lines separate rows.",
            },
        },
        "required": ["folder_id", "file_name"],
    },
    outputs={
        "type": "object",
        "properties": {
            "id": {"type": "string", "title": "File ID"},
            "name": {"type": "string", "title": "File name"},
            "web_view_link": {"type": "string", "title": "File link"},
            "parent_id": {"type": "string", "title": "Parent folder ID"},
        },
    },
    needs=list(google_oauth_service.GOOGLE_DRIVE_SCOPES),
    acts=True,
    runs_via="runner:google_drive_folder",
    requires_workflow_integration_updates_enabled=True,
)

DRIVE_FIND_ACTION = IntegrationAction(
    id="search",
    name="Find a file or folder",
    description="Looks up a file or folder by name while the agent runs, when its ID is not known in advance.",
    inputs={
        "type": "object",
        "properties": {
            "name_contains": {
                "type": "string",
                "title": "Name contains",
                "pattern": r"\S",
                "description": "Finds files and folders whose name contains this text, newest first.",
            },
            "folder_id": {"type": "string", "title": "Look in", "format": "google_drive_folder"},
            "kind": {
                "type": "string",
                "title": "Find",
                "enum": ["Files", "Folders", "Files and folders"],
                "default": "Files",
            },
            "max_results": {"type": "integer", "title": "Max results", "minimum": 1, "maximum": 100, "default": 10},
        },
        "required": ["name_contains"],
    },
    outputs={
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "title": "Items",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "title": "File ID"},
                        "name": {"type": "string", "title": "File name"},
                        "web_view_link": {"type": ["string", "null"], "title": "File link"},
                    },
                },
            },
            "count": {"type": "integer", "title": "Count"},
        },
    },
    needs=list(google_oauth_service.GOOGLE_DRIVE_SCOPES),
    runs_via="runner:google_drive_folder",
    requires_workflow_integration_updates_enabled=True,
)

# One output value of a run holds 2 MB, and a character takes up to four bytes.
DRIVE_READ_MAX_CHARS = 500_000
DRIVE_READ_FILE_ACTION = IntegrationAction(
    id="read_file",
    name="Read file",
    description="Read the text of a Google Doc, a PDF, a Word file or a text file.",
    inputs={
        "type": "object",
        "properties": {
            "file_id": {
                "type": "string",
                "title": "File",
                "format": "google_drive_file",
                "pattern": r"\S",
                "description": "The file's ID or its Drive link.",
            },
            "offset": {
                "type": "integer",
                "title": "Start at character",
                "minimum": 0,
                "default": 0,
                "description": "Leave empty for the beginning. A part's next_offset is where the next part starts.",
            },
            "max_chars": {
                "type": "integer",
                "title": "Max characters",
                "minimum": 1,
                "maximum": DRIVE_READ_MAX_CHARS,
                "description": "The longest text to return. Leave empty for as much as fits.",
            },
        },
        "required": ["file_id"],
    },
    outputs={
        "type": "object",
        "properties": {
            "id": {"type": "string", "title": "File ID"},
            "name": {"type": "string", "title": "File name"},
            "web_view_link": {"type": ["string", "null"], "title": "File link"},
            "text": {"type": "string", "title": "Text"},
            "total_chars": {"type": "integer", "title": "Characters in the file"},
            "next_offset": {
                "type": ["integer", "null"],
                "title": "Next start",
                "description": "Where the next part starts. Empty when the text ends here.",
            },
        },
    },
    needs=list(google_oauth_service.GOOGLE_DRIVE_SCOPES),
    runs_via="runner:google_drive_folder",
    requires_workflow_integration_updates_enabled=True,
    standalone="needs_run",
)

_GOOGLE_CALENDAR_ENTRY_ID = "google_calendar"
_CALENDAR_NEEDS = [google_oauth_service.GOOGLE_CALENDAR_EVENTS_SCOPE]
_CALENDAR_FIELD: dict[str, Any] = {
    "type": "string",
    "title": "Calendar",
    "description": "A calendar from the list, primary for the account's own calendar, or a calendar ID",
    # The editor offers the connected account's calendars for a "connection_option" field (/options/{kind}).
    "format": "connection_option",
    "x-option-kind": "calendars",
    "default": "primary",
}
_EVENT_ID_FIELD: dict[str, Any] = {
    "type": "string",
    "title": "Event",
    "description": "An event ID, or the event's Google Calendar link.",
    "pattern": r"\S",
}
_EMAIL_LIST: dict[str, Any] = {"type": "array", "items": {"type": "string", "format": "email"}}
_CALENDAR_EVENT_PROPERTIES: dict[str, Any] = {
    "id": {"type": "string", "title": "Event ID"},
    "summary": {"type": ["string", "null"], "title": "Title"},
    "description": {"type": ["string", "null"], "title": "Description"},
    "location": {"type": ["string", "null"], "title": "Location"},
    "start": {"type": ["string", "null"], "title": "Start"},
    "end": {"type": ["string", "null"], "title": "End"},
    "html_link": {"type": ["string", "null"], "title": "Event link"},
    "status": {"type": ["string", "null"], "title": "Status"},
    "organizer_email": {"type": ["string", "null"], "title": "Organizer"},
    "attendees": {
        "type": "array",
        "title": "Guests",
        "items": {
            "type": "object",
            "properties": {
                "email": {"type": "string", "title": "Email"},
                "response_status": {"type": ["string", "null"], "title": "Response"},
            },
        },
    },
    "meet_link": {"type": ["string", "null"], "title": "Meet link"},
}
_CALENDAR_EVENT_OUTPUT: dict[str, Any] = {"type": "object", "properties": _CALENDAR_EVENT_PROPERTIES}


def _send_updates_field(default: str) -> dict[str, Any]:
    return {
        "type": "string",
        "title": "Notify guests",
        "description": "all emails every guest, externalOnly only guests outside your organization, none no one.",
        "enum": list(google_calendar.SEND_UPDATES_CHOICES),
        "default": default,
    }


def _calendar_action(
    action_id: str,
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str],
    *,
    acts: bool,
    outputs: dict[str, Any],
) -> IntegrationAction:
    calendar = {**_CALENDAR_FIELD, "x-option-kind": "writable_calendars"} if acts else _CALENDAR_FIELD
    return IntegrationAction(
        id=action_id,
        name=name,
        description=description,
        inputs={"type": "object", "properties": {"calendar_id": calendar, **properties}, "required": required},
        outputs=outputs,
        needs=list(_CALENDAR_NEEDS),
        acts=acts,
        runs_via=f"runner:{_GOOGLE_CALENDAR_ENTRY_ID}",
        agent_step="saved_block_only",
    )


CALENDAR_ACTIONS: tuple[IntegrationAction, ...] = (
    _calendar_action(
        "find_events",
        "Find events",
        "Find events on a calendar by text and time window, soonest first.",
        {
            "query": {
                "type": "string",
                "title": "Search text",
                "description": "Text in the event's title, description, location or guests.",
            },
            "time_min": {
                "type": "string",
                "title": "Ends after",
                "description": "RFC 3339 date and time, such as 2026-01-15T09:00:00Z. Leave empty for now.",
            },
            "time_max": {
                "type": "string",
                "title": "Starts before",
                "description": "RFC 3339 date and time, such as 2026-02-15T00:00:00Z.",
            },
            "max_results": {"type": "integer", "title": "Max results", "minimum": 1, "maximum": 250, "default": 25},
        },
        [],
        acts=False,
        outputs={
            "type": "object",
            "properties": {
                "events": {"type": "array", "title": "Events", "items": _CALENDAR_EVENT_OUTPUT},
                "count": {"type": "integer", "title": "Count"},
                "has_more": {"type": "boolean", "title": "More events"},
            },
        },
    ),
    _calendar_action(
        "get_event",
        "Get event",
        "Read one event, with its guests.",
        {"event_id": _EVENT_ID_FIELD},
        ["event_id"],
        acts=False,
        outputs=_CALENDAR_EVENT_OUTPUT,
    ),
    _calendar_action(
        "create_event",
        "Create event",
        "Create an event on a calendar the account can edit.",
        {
            "summary": {"type": "string", "title": "Title", "pattern": r"\S"},
            "start": {
                "type": "string",
                "title": "Start",
                "description": "A date (2026-01-15) for an all-day event, or a date and time (2026-01-15T09:00-05:00).",
                "pattern": r"\S",
            },
            "end": {
                "type": "string",
                "title": "End",
                "description": "Required with a time. An all-day event ends the next day unless you give a date.",
            },
            "time_zone": {
                "type": "string",
                "title": "Time zone",
                "description": "IANA time zone, such as America/New_York. Required when a time has no offset.",
            },
            "description": {"type": "string", "title": "Description"},
            "location": {"type": "string", "title": "Location"},
            "attendees": {**_EMAIL_LIST, "title": "Guests", "description": "Email addresses of the guests."},
            "send_updates": _send_updates_field("none"),
        },
        ["summary", "start"],
        acts=True,
        outputs=_CALENDAR_EVENT_OUTPUT,
    ),
    _calendar_action(
        "add_guests",
        "Add guests",
        "Add guests to an event and keep its current guests. By default Google emails each new guest an invitation.",
        {
            "event_id": _EVENT_ID_FIELD,
            "emails": {**_EMAIL_LIST, "title": "Guests", "description": "Email addresses to add.", "minItems": 1},
            "send_updates": _send_updates_field("all"),
        },
        ["event_id", "emails"],
        acts=True,
        outputs={
            "type": "object",
            "properties": {
                **_CALENDAR_EVENT_PROPERTIES,
                "added": {"type": "array", "title": "Guests added", "items": {"type": "string"}},
            },
        },
    ),
)

_ONEDRIVE_ENTRY_ID = "onedrive"
_ONEDRIVE_NEEDS = ["Files.ReadWrite.All"]
_ONEDRIVE_FOLDER_FIELD: dict[str, Any] = {
    "type": "string",
    "description": (
        "Open the folder in OneDrive or SharePoint, choose Copy link, and paste the link, or pick a folder"
    ),
    "format": "connection_option",
    "x-option-kind": "folders",
}
_ONEDRIVE_ITEM_PROPERTIES: dict[str, Any] = {
    "id": {
        "type": "string",
        "title": "ID",
        "description": "A folder's ID can be used as the folder of another OneDrive and SharePoint step.",
    },
    "name": {"type": ["string", "null"], "title": "Name"},
    "web_url": {"type": ["string", "null"], "title": "Link"},
}
_ONEDRIVE_FILE_SIZE: dict[str, Any] = {"type": ["integer", "null"], "title": "Size in bytes"}


def _onedrive_action(
    action_id: str,
    name: str,
    description: str,
    properties: dict[str, Any],
    required: list[str],
    *,
    acts: bool,
    outputs: dict[str, Any],
    standalone: Literal["needs_run", "never"] | None = None,
) -> IntegrationAction:
    return IntegrationAction(
        id=action_id,
        name=name,
        description=description,
        inputs={"type": "object", "properties": properties, "required": required},
        outputs={"type": "object", "properties": outputs},
        needs=list(_ONEDRIVE_NEEDS),
        acts=acts,
        runs_via=f"runner:{_ONEDRIVE_ENTRY_ID}",
        agent_step="saved_block_only",
        standalone=standalone,
    )


ONEDRIVE_ACTIONS: tuple[IntegrationAction, ...] = (
    _onedrive_action(
        "upload_files",
        "Upload files",
        "Upload this run's files to a OneDrive or SharePoint folder. A file already there with the same name is kept.",
        {
            "folder": {**_ONEDRIVE_FOLDER_FIELD, "title": "Folder"},
            "file_names": {
                "type": "array",
                "items": {"type": "string"},
                "title": "File names",
                "description": (
                    'Names of this run\'s files to upload, as a list, for example ["report.pdf"]. '
                    "Leave empty to upload every file this run downloaded."
                ),
            },
        },
        ["folder"],
        acts=True,
        outputs={
            "files": {
                "type": "array",
                "title": "Files",
                "items": {
                    "type": "object",
                    "properties": {**_ONEDRIVE_ITEM_PROPERTIES, "size": _ONEDRIVE_FILE_SIZE},
                },
            },
            "count": {"type": "integer", "title": "Count"},
        },
        standalone="never",
    ),
    _onedrive_action(
        "list_folder",
        "List folder",
        "List the files and folders in a OneDrive or SharePoint folder.",
        {
            "folder": {**_ONEDRIVE_FOLDER_FIELD, "title": "Folder"},
            "max_results": {"type": "integer", "title": "Max results", "minimum": 1, "maximum": 1000, "default": 100},
        },
        ["folder"],
        acts=False,
        outputs={
            "files": {
                "type": "array",
                "title": "Files and folders",
                "items": {
                    "type": "object",
                    "properties": {
                        **_ONEDRIVE_ITEM_PROPERTIES,
                        "size": _ONEDRIVE_FILE_SIZE,
                        "is_folder": {"type": "boolean", "title": "Is a folder"},
                        "modified_at": {"type": ["string", "null"], "title": "Modified"},
                    },
                },
            },
            "count": {"type": "integer", "title": "Count"},
            "has_more": {"type": "boolean", "title": "More items"},
        },
    ),
    _onedrive_action(
        "create_folder",
        "Create folder",
        "Create a folder in a OneDrive or SharePoint folder. If the name is taken, the new folder gets another name.",
        {
            "parent_folder": {**_ONEDRIVE_FOLDER_FIELD, "title": "Parent folder"},
            "folder_name": {"type": "string", "title": "Folder name", "pattern": r"\S"},
        },
        ["parent_folder", "folder_name"],
        acts=True,
        outputs=_ONEDRIVE_ITEM_PROPERTIES,
    ),
    _onedrive_action(
        "download_files",
        "Download files",
        "Download files from OneDrive or SharePoint into this run, so later steps can read, upload or email them.",
        {
            "items": {
                "type": "array",
                "items": {"type": "string", "minLength": 1},
                "title": "Files and folders",
                "description": (
                    "Links to files or folders, as a list. In OneDrive or SharePoint, choose Copy link on each one. "
                    "An ID from List folder works too. A folder gives the files directly in it, not its subfolders."
                ),
                "minItems": 1,
                "maxItems": 1000,
            },
        },
        ["items"],
        acts=False,
        outputs={
            "files": {
                "type": "array",
                "title": "Files",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "title": "ID"},
                        "filename": {"type": "string", "title": "File name in this run"},
                        "url": {"type": "string", "title": "Link"},
                    },
                },
            },
            "downloaded_file_urls": {"type": "array", "title": "File links", "items": {"type": "string"}},
            "errors": {
                "type": "array",
                "title": "Errors",
                "items": {
                    "type": "object",
                    "properties": {
                        "item": {"type": "string", "title": "Item"},
                        "error": {"type": "string", "title": "Reason"},
                    },
                },
            },
        },
        standalone="needs_run",
    ),
)

_GOOGLE_GMAIL_ENTRY_ID = "gmail"

_EMAIL_OUTPUTS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "emails": {
            "type": "array",
            "title": "Emails",
            "items": {
                "type": "object",
                "title": "Email",
                "properties": {
                    "id": {"type": "string", "title": "Message ID"},
                    "thread_id": {"type": ["string", "null"], "title": "Thread ID"},
                    "date": {"type": ["string", "null"], "title": "Date"},
                    "from_email": {"type": "string", "title": "From"},
                    "from_name": {"type": ["string", "null"], "title": "From name"},
                    "to": {"type": "array", "title": "To", "items": {"type": "string"}},
                    "cc": {"type": "array", "title": "Cc", "items": {"type": "string"}},
                    "subject": {"type": "string", "title": "Subject"},
                    "snippet": {"type": "string", "title": "Preview"},
                    "body_text": {"type": "string", "title": "Body"},
                    "body_html": {"type": ["string", "null"], "title": "Body HTML"},
                    "has_attachments": {"type": ["boolean", "null"], "title": "Has attachments"},
                    "is_read": {"type": "boolean", "title": "Is read"},
                    "web_link": {"type": ["string", "null"], "title": "Web link"},
                    "attachments": {
                        "type": "array",
                        "title": "Attachments",
                        "items": {
                            "type": "object",
                            "title": "Attachment",
                            "properties": {
                                "name": {"type": "string", "title": "Name"},
                                "mime_type": {"type": ["string", "null"], "title": "MIME type"},
                                "size": {"type": ["integer", "null"], "title": "Size"},
                                "file_name": {"type": "string", "title": "Saved file name"},
                                "file_path": {"type": "string", "title": "Saved file path"},
                                "url": {"type": "string", "title": "Saved file link"},
                                "download_error": {"type": "string", "title": "Download error"},
                            },
                        },
                    },
                },
            },
        },
        "matched_count": {"type": "integer", "title": "Matched count"},
        "candidate_count": {"type": "integer", "title": "Candidate count"},
        "folder": {"type": ["string", "null"], "title": "Folder"},
        "downloaded_files": {"type": "array", "title": "Downloaded files", "items": {"type": "object"}},
        "downloaded_file_urls": {"type": "array", "title": "Downloaded file links", "items": {"type": "string"}},
        "skipped_messages": {"type": "array", "title": "Skipped messages", "items": {"type": "object"}},
    },
}
_SEND_OUTPUTS: dict[str, Any] = {
    "success": {"type": "boolean", "title": "Sent"},
    "transport": {"type": "string", "title": "Sent through"},
    "outcome": {"type": "string", "title": "Outcome"},
    "error_code": {"type": ["string", "null"], "title": "Error code"},
    "replayed": {"type": "boolean", "title": "Replayed"},
    "to": {"type": "array", "title": "To", "items": {"type": "string"}},
    "cc": {"type": "array", "title": "Cc", "items": {"type": "string"}},
    "bcc": {"type": "array", "title": "Bcc", "items": {"type": "string"}},
    "subject": {"type": "string", "title": "Subject"},
    "attachments": {"type": "array", "title": "Attachments", "items": {"type": "string"}},
}
_ACTION_OUTPUTS: dict[tuple[str, str], dict[str, Any]] = {
    ("google_sheets", "read_rows"): {
        "type": "object",
        "properties": {"range": {"type": "string", "title": "Range"}},
    },
    ("google_sheets", "write_rows"): {
        "type": "object",
        "properties": {"rows_written": {"type": "integer", "title": "Rows written"}},
    },
    ("google_drive", "upload_files"): {"type": "array", "title": "Uploaded file links", "items": {"type": "string"}},
    ("google_drive", "download_files"): {
        "type": "object",
        "properties": {
            "downloaded_file_urls": {"type": "array", "title": "Downloaded file links", "items": {"type": "string"}},
        },
    },
    ("google_drive", "create_folder"): {
        "type": "object",
        "properties": {
            "id": {"type": "string", "title": "Folder ID"},
            "web_view_link": {"type": ["string", "null"], "title": "Folder link"},
            "name": {"type": "string", "title": "Folder name"},
            "parent_id": {"type": "string", "title": "Parent folder ID"},
            "shared_drive_id": {"type": ["string", "null"], "title": "Shared drive ID"},
        },
    },
    ("google_drive", "list_folder"): {
        "type": "object",
        "properties": {
            "files": {
                "type": "array",
                "title": "Items",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "title": "File ID"},
                        "name": {"type": "string", "title": "File name"},
                        "web_view_link": {"type": ["string", "null"], "title": "File link"},
                    },
                },
            },
            "count": {"type": "integer", "title": "Count"},
            "folder_id": {"type": "string", "title": "Folder ID"},
            "has_more": {"type": "boolean", "title": "Has more"},
        },
    },
    ("google_drive", "move_file"): {
        "type": "object",
        "properties": {
            "id": {"type": "string", "title": "File ID"},
            "name": {"type": "string", "title": "File name"},
            "web_view_link": {"type": ["string", "null"], "title": "File link"},
            "parent_id": {"type": "string", "title": "Parent folder ID"},
            "previous_parent_ids": {
                "type": "array",
                "title": "Previous parent folder IDs",
                "items": {"type": "string"},
            },
            "moved": {"type": "boolean", "title": "Moved"},
        },
    },
    ("gmail", "read_inbox"): _EMAIL_OUTPUTS,
    ("outlook", "read_inbox"): _EMAIL_OUTPUTS,
    ("gmail", "send_email"): {
        "type": "object",
        "properties": {
            "provider_message_id": {"type": ["string", "null"], "title": "Message ID"},
            **_SEND_OUTPUTS,
        },
    },
    ("outlook", "send_email"): {"type": "object", "properties": _SEND_OUTPUTS},
}
for _action_id in ("label_email", "archive_email", "move_email", "mark_email_read"):
    _ACTION_OUTPUTS[("outlook", _action_id)] = _ACTION_OUTPUTS[("gmail", _action_id)] = {
        "type": "object",
        "properties": {
            **_EMAIL_OUTPUTS["properties"],
            "organized_count": {"type": "integer", "title": "Organized count"},
        },
    }

SKYVERN_INTEGRATIONS: tuple[IntegrationEntry, ...] = (
    IntegrationEntry(
        id="google_sheets",
        name="Google Sheets",
        category="Workspace",
        description="Read and write Google Sheets in your agents.",
        keywords=["spreadsheet", "workbook", "cells", "rows", "data", "google workspace"],
        status="live",
        kind="oauth",
        logo="google_sheets",
        oauth_provider="google",
        oauth_scope_profile="google_sheets",
        required_scopes=list(google_oauth_service.GOOGLE_SHEETS_SCOPES),
        capability_scopes=[google_oauth_service.GOOGLE_SHEETS_DATA_SCOPE],
        position=0,
        actions=[
            IntegrationAction(
                id="read_rows",
                name="Read rows",
                description="Read rows from a sheet, keyed by the header row when there is one.",
                inputs=block_inputs(
                    GoogleSheetsReadBlockYAML, ("spreadsheet_url", "sheet_name", "range", "has_header_row")
                ),
                needs=[google_oauth_service.GOOGLE_SHEETS_DATA_SCOPE],
                runs_via=_block(BlockType.GOOGLE_SHEETS_READ),
            ),
            IntegrationAction(
                id="write_rows",
                name="Write rows",
                description="Append rows to a sheet or update a range.",
                inputs=block_inputs(
                    GoogleSheetsWriteBlockYAML,
                    (
                        "spreadsheet_url",
                        "sheet_name",
                        "range",
                        "write_mode",
                        "values",
                        "column_mapping",
                        "create_sheet_if_missing",
                    ),
                ),
                needs=[google_oauth_service.GOOGLE_SHEETS_DATA_SCOPE],
                acts=True,
                runs_via=_block(BlockType.GOOGLE_SHEETS_WRITE),
            ),
        ],
    ),
    IntegrationEntry(
        id=_GOOGLE_GMAIL_ENTRY_ID,
        name="Gmail",
        category="Communication",
        description="Read emails, including verification codes, and send emails from your agents.",
        keywords=[
            "email",
            "mail",
            "inbox",
            "2fa",
            "otp",
            "verification",
            "read verification codes",
            "magic link",
            "google mail",
            "send",
            "report",
            "notification",
        ],
        status="live",
        kind="oauth",
        logo="gmail",
        oauth_provider="google",
        oauth_scope_profile="gmail",
        required_scopes=list(google_oauth_service.GOOGLE_GMAIL_SCOPES),
        position=1,
        actions=[
            _read_inbox_action("gmail", [google_oauth_service.GOOGLE_GMAIL_READONLY_SCOPE]),
            IntegrationAction(
                id="send_email",
                name="Send email",
                description="Send an email, or reply in a thread, from the connected Gmail account.",
                inputs=block_inputs(
                    SendEmailBlockYAML,
                    (
                        "recipients",
                        "subject",
                        "body",
                        "body_format",
                        "file_attachments",
                        "cc",
                        "bcc",
                        "reply_to_message_id",
                    ),
                    transport="gmail",
                ),
                needs=[GOOGLE_GMAIL_SEND_SCOPE],
                acts=True,
                runs_via=_block(BlockType.SEND_EMAIL),
            ),
            *_organize_actions("gmail"),
        ],
    ),
    IntegrationEntry(
        id="outlook",
        name="Outlook",
        category="Communication",
        description="Read emails, including verification codes, send emails and organize messages in Outlook.",
        keywords=["email", "mail", "inbox", "2fa", "otp", "verification", "magic link", "microsoft office 365 o365"],
        status="live",
        kind="oauth",
        logo="outlook",
        oauth_provider="microsoft",
        oauth_scope_profile=microsoft_oauth_service.MICROSOFT_OAUTH_SCOPE_PROFILE_OUTLOOK_MAIL,
        required_scopes=["Mail.Read"],
        position=2,
        actions=[
            _read_inbox_action("outlook", ["Mail.Read"]),
            IntegrationAction(
                id="send_email",
                name="Send email",
                description="Send an email from the connected Outlook account.",
                inputs=block_inputs(
                    SendEmailBlockYAML,
                    ("recipients", "subject", "body", "body_format", "file_attachments", "cc", "bcc"),
                    transport="outlook",
                ),
                needs=["Mail.Send"],
                acts=True,
                runs_via=_block(BlockType.SEND_EMAIL),
                requires_workflow_integration_updates_enabled=True,
            ),
            *_organize_actions("outlook"),
        ],
    ),
    IntegrationEntry(
        id="twilio",
        name="Twilio",
        category="Communication",
        description=(
            "Connected and enabled Twilio numbers deliver SMS 2FA codes automatically. "
            "Push codes for other numbers through the 2FA API or UI."
        ),
        keywords=["sms", "2fa", "otp", "verification", "phone number", "text message"],
        status="live",
        kind="credential_form",
        logo="message",
        credential_form_id="twilio",
        position=4,
    ),
    IntegrationEntry(
        id=_GOOGLE_DRIVE_ENTRY_ID,
        name="Google Drive",
        category="Workspace",
        description="Upload workflow files and downloaded files to Google Drive folders.",
        keywords=["cloud storage", "files", "folders", "upload", "download", "shared drive", "google workspace"],
        status="live",
        kind="oauth",
        logo="google_drive",
        oauth_provider="google",
        oauth_scope_profile="google_drive",
        required_scopes=list(google_oauth_service.GOOGLE_DRIVE_SCOPES),
        position=6,
        actions=[
            IntegrationAction(
                id="upload_files",
                name="Upload files",
                description="Upload this run's downloaded files to a Google Drive folder.",
                inputs=_drive_field(
                    _drive_field(
                        _drive_field(
                            block_inputs(
                                FileUploadBlockYAML,
                                ("google_drive_folder_id", "prompt", "path"),
                                storage_type=FileStorageType.GOOGLE_DRIVE.value,
                            ),
                            "google_drive_folder_id",
                            fmt="google_drive_folder",
                            title="Save to folder",
                            description=_DRIVE_FOLDER_HELP,
                        ),
                        "prompt",
                        fmt="textarea",
                        title="Files to upload",
                        description="Describe which downloaded files to upload. Leave empty to upload all downloaded files.",
                    ),
                    "path",
                    title="Path (not used for Drive)",
                    description="Not used when uploading to Google Drive. Kept so older workflows still load.",
                ),
                needs=list(google_oauth_service.GOOGLE_DRIVE_SCOPES),
                acts=True,
                runs_via=_block(BlockType.FILE_UPLOAD),
                standalone="never",
            ),
            IntegrationAction(
                id="download_files",
                name="Save website downloads to Drive",
                description="Open a website, download the files you describe, and save them to a Google Drive folder.",
                inputs=_drive_field(
                    _drive_field(
                        _drive_field(
                            block_inputs(
                                FileDownloadBlockYAML,
                                ("url", "navigation_goal", "google_drive_folder_id"),
                                download_target=FileDownloadTarget.GOOGLE_DRIVE.value,
                            ),
                            "url",
                            fmt="uri",
                            title="Website",
                            description=(
                                "Where Skyvern starts. Leave empty to continue from the previous step's page."
                            ),
                        ),
                        "navigation_goal",
                        fmt="textarea",
                        title="What to download",
                        description=("Describe the file to find and download, e.g. 'the latest invoice PDF'."),
                    ),
                    "google_drive_folder_id",
                    fmt="google_drive_folder",
                    title="Save to folder",
                    description=_DRIVE_FOLDER_HELP,
                ),
                needs=list(google_oauth_service.GOOGLE_DRIVE_SCOPES),
                acts=True,
                runs_via=_block(BlockType.FILE_DOWNLOAD),
                agent_step="saved_block_only",
            ),
            *DRIVE_FOLDER_ACTIONS,
            DRIVE_CREATE_FILE_ACTION,
            DRIVE_FIND_ACTION,
            DRIVE_READ_FILE_ACTION,
            IntegrationAction(
                id="download_from_drive",
                name="Download from Google Drive",
                description="Download selected Drive files or folders into this workflow.",
                inputs={
                    "type": "object",
                    "properties": {
                        "items": {
                            "type": "array",
                            "title": "Files and folders",
                            "description": "Drive file or folder IDs or links.",
                            "items": {"type": "string", "format": "google_drive_file", "minLength": 1},
                            "minItems": 1,
                            "maxItems": 1000,
                        },
                        "recursive": {
                            "type": "boolean",
                            "title": "Include subfolders",
                            "default": False,
                        },
                    },
                    "required": ["items"],
                },
                outputs={
                    "type": "object",
                    "properties": {
                        "downloaded_file_urls": {"type": "array", "items": {"type": "string"}},
                        "files": {"type": "array", "items": {"type": "object"}},
                        "errors": {"type": "array", "items": {"type": "object"}},
                    },
                },
                needs=list(google_oauth_service.GOOGLE_DRIVE_SCOPES),
                acts=False,
                runs_via="runner:google_drive_download",
                standalone="needs_run",
            ),
        ],
    ),
    IntegrationEntry(
        id=_GOOGLE_CALENDAR_ENTRY_ID,
        name="Google Calendar",
        category="Workspace",
        description="Find, read and create Google Calendar events and add guests from your agents.",
        keywords=["calendar", "events", "meetings", "invites", "guests", "schedule", "google workspace"],
        status="live",
        kind="oauth",
        logo="google_calendar",
        oauth_provider="google",
        oauth_scope_profile=google_oauth_service.GOOGLE_OAUTH_SCOPE_PROFILE_CALENDAR,
        required_scopes=list(google_oauth_service.GOOGLE_CALENDAR_SCOPES),
        capability_scopes=list(_CALENDAR_NEEDS),
        position=7,
        actions=list(CALENDAR_ACTIONS),
    ),
    IntegrationEntry(
        id=_ONEDRIVE_ENTRY_ID,
        name="OneDrive and SharePoint",
        category="Workspace",
        description="Upload files to and download files from OneDrive and SharePoint, and list and create folders.",
        keywords=["microsoft 365", "office 365", "files", "folder", "upload", "download", "document library"],
        status="comingSoon",
        kind="oauth",
        logo="onedrive",
        oauth_provider="microsoft",
        oauth_scope_profile=microsoft_oauth_service.MICROSOFT_OAUTH_SCOPE_PROFILE_ONEDRIVE_FILES,
        required_scopes=list(_ONEDRIVE_NEEDS),
        position=7,
        actions=list(ONEDRIVE_ACTIONS),
    ),
    IntegrationEntry(
        id="mcp",
        name="MCP",
        category="Agent Orchestrators",
        description="Connect AI clients like Claude, Cursor, and Codex to Skyvern over the Model Context Protocol.",
        keywords=["model context protocol", "claude", "cursor", "codex", "ai client", "tool server"],
        status="live",
        kind="internal",
        logo="robot",
        to="/integrations/mcp",
        position=8,
    ),
    IntegrationEntry(
        id="onepassword",
        name="1Password",
        category="Credentials",
        description="Use your 1Password service account to inject credentials into agent logins.",
        keywords=["password manager", "vault", "secrets", "credentials", "service account", "login"],
        status="live",
        kind="credential_form",
        logo="onepassword",
        credential_form_id="onepassword",
        position=13,
    ),
    IntegrationEntry(
        id="bitwarden",
        name="Bitwarden",
        category="Credentials",
        description="Use your Bitwarden vault to source credentials in agent logins.",
        keywords=["password manager", "vault", "secrets", "credentials", "passwords", "login"],
        status="live",
        kind="credential_form",
        logo="bitwarden",
        credential_form_id="bitwarden",
        position=14,
    ),
    IntegrationEntry(
        id="azure_key_vault",
        name="Azure Key Vault",
        category="Credentials",
        description="Pull secrets from Azure Key Vault using a client secret credential.",
        keywords=["microsoft azure", "secrets", "credentials", "key management", "cloud vault", "client secret"],
        status="live",
        kind="credential_form",
        logo="azure_key_vault",
        credential_form_id="azure_key_vault",
        position=15,
    ),
    IntegrationEntry(
        id="custom_credential_service",
        name="Custom Credential Service",
        category="Credentials",
        description="Point Skyvern at your own HTTP API for credential management.",
        keywords=["credentials", "secrets", "passwords", "api", "http", "custom integration"],
        status="live",
        kind="credential_form",
        logo="key",
        credential_form_id="custom_credential_service",
        position=16,
    ),
    IntegrationEntry(
        id="powerbi",
        name="Power BI",
        category="Workspace",
        description="Run read-only DAX queries against Power BI datasets.",
        keywords=["microsoft", "dataset", "model", "dax", "analytics"],
        status="comingSoon",
        kind="oauth",
        logo="powerbi",
        oauth_provider="microsoft",
        oauth_scope_profile=microsoft_oauth_service.MICROSOFT_OAUTH_SCOPE_PROFILE_POWERBI_DATASET_READ,
        required_scopes=["Dataset.Read.All"],
        position=17,
        actions=[
            IntegrationAction(
                id="query",
                name="Run DAX query",
                description="Run one read-only DAX query against a Power BI dataset.",
                inputs=block_inputs(PowerBIQueryBlockYAML, ("dataset_id", "query", "max_rows")),
                runs_via=_block(BlockType.POWERBI_QUERY),
                agent_step="saved_block_only",
                standalone="never",
            ),
        ],
    ),
    IntegrationEntry(
        id="email_forwarding",
        name="Email forwarding",
        category="Communication",
        description="Receive verification emails without connecting a mailbox.",
        keywords=["2FA", "OTP", "forwarding", "email"],
        status="live",
        kind="internal",
        logo="envelope",
        to="/settings#email-forwarding",
        position=18,
    ),
)


def action_released(action: IntegrationAction) -> bool:
    return (
        not action.requires_workflow_integration_updates_enabled
        or SettingsManager.get_settings().WORKFLOW_INTEGRATION_UPDATES_ENABLED
    )


def released_integrations() -> tuple[IntegrationEntry, ...]:
    return tuple(
        entry.model_copy(update={"actions": [action for action in entry.actions if action_released(action)]})
        for entry in SKYVERN_INTEGRATIONS
    )


def lookup_action(
    integration_id: str, action_id: str
) -> tuple[Literal["released", "hidden", "uncatalogued"], tuple[IntegrationEntry, IntegrationAction] | None]:
    found = entry_action(SKYVERN_INTEGRATIONS, integration_id, action_id)
    if found is None:
        return "uncatalogued", None
    return ("released" if action_released(found[1]) else "hidden"), found


AccountsById = dict[str, list[IntegrationAccount] | AccountsUnavailable]
AccountSource = Callable[[str], Awaitable[AccountsById]]


def _has_scopes(scopes: Collection[str], required: Collection[str]) -> bool:
    return all(
        google_oauth_service.has_required_scopes(list(scopes), [scope])
        if scope == google_oauth_service.GOOGLE_GMAIL_READONLY_SCOPE
        else scope in scopes
        for scope in required
    )


def _gmail_fallback(credential: GoogleOAuthCredentialBase, entry: IntegrationEntry) -> bool:
    if entry.id != _GOOGLE_GMAIL_ENTRY_ID:
        return False
    # A cancelled send upgrade leaves the send scope requested but not granted; it still belongs with Gmail.
    return google_oauth_service.has_required_scopes(
        credential.scopes_granted, google_oauth_service.GOOGLE_GMAIL_SCOPES
    ) or GOOGLE_GMAIL_SEND_SCOPE in {
        *credential.scopes_granted,
        *credential.scopes_requested,
    }


def _page_shows_under(credential: GoogleOAuthCredentialBase, entry: IntegrationEntry) -> bool:
    required = entry.required_scopes or []
    if credential.scopes_requested:
        fits = _has_scopes(credential.scopes_requested, required)
    else:
        fits = _has_scopes(credential.scopes_granted, entry.capability_scopes or required)
    return fits or _gmail_fallback(credential, entry)


def _can_serve(credential: GoogleOAuthCredentialBase, entry: IntegrationEntry) -> bool:
    required = entry.required_scopes or []
    return (bool(credential.scopes_requested) and _has_scopes(credential.scopes_requested, required)) or _has_scopes(
        credential.scopes_granted, entry.capability_scopes or required
    )


def google_entry_ids_for_credential(
    credential: GoogleOAuthCredentialBase, entries: Sequence[IntegrationEntry]
) -> set[str]:
    shown = {entry.id for entry in entries if _page_shows_under(credential, entry)}
    # The page shows a legacy Sheets-only grant under no tile, but Copilot can still bind it.
    return shown or {entry.id for entry in entries if _can_serve(credential, entry)}


def _entries_for_provider(provider: OAuthProvider) -> list[IntegrationEntry]:
    return [entry for entry in SKYVERN_INTEGRATIONS if entry.status == "live" and entry.oauth_provider == provider]


IntegrationState = Literal["connected", "needs_attention", "setup_incomplete", "available", "unavailable", "unknown"]


def connect_via(entry: IntegrationEntry) -> Literal["native"] | None:
    return None if entry.oauth_provider is None else "native"


def account_state(entry: IntegrationEntry, account: IntegrationAccount) -> str:
    # A native Google grant missing this app's scopes is active but cannot serve it, as the page's partial-grant check.
    if account.provider != "google" or account.state != google_oauth_service.STATE_ACTIVE:
        return account.state
    granted = account.scopes_granted or []
    if entry.id == _GOOGLE_GMAIL_ENTRY_ID:
        serves = (
            google_oauth_service.has_required_scopes(granted, google_oauth_service.GOOGLE_GMAIL_SCOPES)
            or account.gmail_send_ready is True
        )
    else:
        serves = _has_scopes(granted, entry.capability_scopes or entry.required_scopes or [])
    return account.state if serves else "needs_reconnect"


def integration_state(entry: IntegrationEntry) -> IntegrationState | None:
    """One answer for the page: None when the entry has nothing to connect in this org."""
    if entry.unavailable_reason is not None:
        return "unavailable"
    states = {account_state(entry, account) for account in entry.accounts or []}
    if google_oauth_service.STATE_ACTIVE in states:
        return "connected"
    if entry.accounts_unavailable == "read_failed":
        return "unknown"
    if entry.accounts is None:
        return None
    if states & {"needs_reconnect", "error"}:
        return "needs_attention"
    if states & {"pending_consent", "pending_verification"}:
        return "setup_incomplete"
    return "available"


def status_payload(entry: IntegrationEntry) -> dict[str, Any] | None:
    state = integration_state(entry)
    if state is None:
        return None
    return {
        "id": entry.id,
        "state": state,
        "connectVia": connect_via(entry),
        # States only: the route shares the catalog's read permission, which does not cover account names or emails.
        "accounts": [
            {"state": account_state(entry, account)}
            for account in entry.accounts or []
            if account.state != google_oauth_service.STATE_REVOKED
        ],
    }


async def _google_accounts(organization_id: str) -> AccountsById:
    credentials = await google_oauth_service.get_visible_credentials_for_org(organization_id)
    entries = _entries_for_provider("google")
    placements = [(credential, google_entry_ids_for_credential(credential, entries)) for credential in credentials]
    return {
        entry.id: [oauth_account(credential, "google") for credential, ids in placements if entry.id in ids]
        for entry in entries
    }


async def _microsoft_accounts(
    organization_id: str, user_id: str | None = None, entries: Sequence[IntegrationEntry] | None = None
) -> AccountsById:
    entries = _entries_for_provider("microsoft") if entries is None else entries
    if not entries:
        return {}
    credentials = await microsoft_oauth_service.get_visible_credentials_for_org(organization_id, user_id=user_id)
    return {
        entry.id: [
            oauth_account(credential, "microsoft")
            for credential in credentials
            if microsoft_oauth_service.has_required_scopes(
                credential.scopes_requested or credential.scopes_granted, entry.required_scopes or []
            )
        ]
        for entry in entries
    }


async def _configured(organization_id: str, token_type: OrganizationAuthTokenType) -> bool:
    return await app.DATABASE.organizations.has_valid_org_auth_token(organization_id, token_type)


def _vault_source(entry_id: str, token_type: OrganizationAuthTokenType) -> AccountSource:
    async def accounts(organization_id: str) -> AccountsById:
        configured = await _configured(organization_id, token_type)
        return {entry_id: [IntegrationAccount(provider=entry_id, state="active")] if configured else []}

    return accounts


async def _onepassword_accounts(organization_id: str) -> AccountsById:
    if await _configured(organization_id, OrganizationAuthTokenType.onepassword_service_account):
        return {"onepassword": [IntegrationAccount(provider="onepassword", state="active", source="organization")]}
    if settings.OP_SERVICE_ACCOUNT_TOKEN and await app.AGENT_FUNCTION.is_onepassword_instance_default_allowed(
        organization_id
    ):
        return {"onepassword": [IntegrationAccount(provider="onepassword", state="active", source="instance_default")]}
    return {"onepassword": []}


async def _twilio_accounts(organization_id: str) -> AccountsById:
    if not SettingsManager.get_settings().TWILIO_SMS_2FA_ENABLED:
        return {"twilio": "not_enabled"}
    return await _vault_source("twilio", OrganizationAuthTokenType.twilio_credential)(organization_id)


_ACCOUNT_SOURCES: tuple[tuple[frozenset[str], AccountSource], ...] = (
    (frozenset(entry.id for entry in _entries_for_provider("google")), _google_accounts),
    (frozenset({"twilio"}), _twilio_accounts),
    (frozenset({"onepassword"}), _onepassword_accounts),
    (frozenset({"bitwarden"}), _vault_source("bitwarden", OrganizationAuthTokenType.bitwarden_credential)),
    (
        frozenset({"azure_key_vault"}),
        _vault_source("azure_key_vault", OrganizationAuthTokenType.azure_client_secret_credential),
    ),
    (
        frozenset({"custom_credential_service"}),
        _vault_source("custom_credential_service", OrganizationAuthTokenType.custom_credential_service),
    ),
)


async def read_account_source(organization_id: str, entry_ids: frozenset[str], source: AccountSource) -> AccountsById:
    try:
        async with asyncio.timeout(ACCOUNT_READ_TIMEOUT_SECONDS):
            return await source(organization_id)
    except Exception:
        LOG.warning(
            "Integration account source failed",
            organization_id=organization_id,
            entry_ids=sorted(entry_ids),
            exc_info=True,
        )
        return dict.fromkeys(entry_ids, "read_failed")


def with_accounts(
    entry: IntegrationEntry,
    accounts: list[IntegrationAccount] | None,
    unavailable: AccountsUnavailable | None,
) -> IntegrationEntry:
    # One source being off must not hide the accounts another source found for the same entry.
    if accounts is not None and unavailable == "not_enabled":
        unavailable = None
    return entry.model_copy(
        update={
            "accounts": accounts,
            "accounts_unavailable": unavailable,
        }
    )


def integration_entries(
    email_forwarding_available: bool = True,
    gmail_organize_available: bool = False,
    hidden_ids: frozenset[str] = frozenset(),
    powerbi_available: bool = False,
    unavailable: Mapping[str, IntegrationUnavailableReason] | None = None,
) -> list[IntegrationEntry]:
    added_triggers = app.AGENT_FUNCTION.get_cloud_integration_triggers()
    entries = [
        entry.model_copy(update={"triggers": [*entry.triggers, *added_triggers[entry.id]]})
        if entry.id in added_triggers
        else entry
        for entry in [*SKYVERN_INTEGRATIONS, *app.AGENT_FUNCTION.get_cloud_integration_entries()]
    ]
    entries = [
        entry.model_copy(update={"actions": [action for action in entry.actions if action_released(action)]})
        for entry in entries
    ]
    if SettingsManager.get_settings().WORKFLOW_INTEGRATION_UPDATES_ENABLED:
        entries = [
            entry.model_copy(
                update={
                    "actions": [
                        action.model_copy(
                            update={
                                "outputs": _ACTION_OUTPUTS[(entry.id, action.id)],
                                **(
                                    {"name": "Create folder"}
                                    if (entry.id, action.id) == ("google_drive", "create_folder")
                                    else {}
                                ),
                            }
                        )
                        if (entry.id, action.id) in _ACTION_OUTPUTS
                        else action
                        for action in entry.actions
                    ]
                }
            )
            for entry in entries
        ]
        entries = [
            entry.model_copy(
                update={
                    "actions": [
                        action.model_copy(
                            update={
                                "inputs": block_inputs(
                                    EmailInboxBlockYAML, (*_EMAIL_INBOX_FIELDS, "message_id"), email_client="gmail"
                                )
                            }
                        )
                        if entry.id == "gmail" and action.id == "read_inbox"
                        else action
                        for action in entry.actions
                    ]
                }
            )
            for entry in entries
        ]
    if not email_forwarding_available:
        hidden_ids = hidden_ids | {"email_forwarding"}
    unavailable = unavailable or {}
    entries = [
        entry.model_copy(update={"unavailable_reason": unavailable[entry.id]}) if entry.id in unavailable else entry
        for entry in entries
        if entry.id not in hidden_ids or entry.id in unavailable
    ]
    if not gmail_organize_available:
        entries = [
            entry.model_copy(
                update={"actions": [action for action in entry.actions if action.id not in _ORGANIZE_ACTION_IDS]}
            )
            if entry.id == _GOOGLE_GMAIL_ENTRY_ID
            else entry
            for entry in entries
        ]
    if powerbi_available:
        entries = [entry.model_copy(update={"status": "live"}) if entry.id == "powerbi" else entry for entry in entries]
    return sorted(entries, key=lambda entry: entry.position)


def runner_action(integration_id: str, action_id: str) -> tuple[IntegrationEntry, IntegrationAction] | None:
    """A built-in action that runs as our own code (``runner:``), with its entry; None for any other action."""
    for entry in SKYVERN_INTEGRATIONS:
        for action in entry.actions:
            if entry.id == integration_id and action.id == action_id and action.runs_via.startswith("runner:"):
                return entry, action
    return None


def all_integration_entries() -> list[IntegrationEntry]:
    """Every entry with every action it can have, for lookups that must not depend on an org's availability gates."""
    return integration_entries(
        powerbi_available=True,
        gmail_organize_available=True,
    )


async def _unavailable_reasons(organization_id: str) -> dict[str, IntegrationUnavailableReason]:
    try:
        return await app.AGENT_FUNCTION.integration_unavailable_reasons(organization_id)
    except Exception:
        LOG.warning(
            "Integration unavailable reasons failed; leaving those entries as they were",
            organization_id=organization_id,
            exc_info=True,
        )
        return {}


async def integration_entries_for_org(
    organization_id: str,
    *,
    include_unavailable: bool = False,
    include_trigger_only: bool = False,
) -> list[IntegrationEntry]:
    try:
        email_forwarding_available = await app.AGENT_FUNCTION.ensure_email_forwarding_available(
            organization_id, fresh=False
        )
    except HTTPException as e:
        if e.status_code != 404:
            LOG.warning(
                "Email forwarding availability check failed; omitting it from the integration catalog",
                organization_id=organization_id,
                exc_info=True,
            )
        email_forwarding_available = False
    except Exception:
        LOG.warning(
            "Email forwarding availability check failed; omitting it from the integration catalog",
            organization_id=organization_id,
            exc_info=True,
        )
        email_forwarding_available = False
    try:
        gmail_organize_available = (await app.AGENT_FUNCTION.google_gmail_organize_available()) is True
    except Exception:  # noqa: BLE001 - unavailable permissions must not break the catalog.
        gmail_organize_available = False
    try:
        powerbi_available = await app.AGENT_FUNCTION.powerbi_native_connections_available(organization_id)
    except Exception:  # noqa: BLE001 - availability failures leave Power BI dark.
        powerbi_available = False
    entries = integration_entries(
        email_forwarding_available=email_forwarding_available,
        gmail_organize_available=gmail_organize_available,
        hidden_ids=await app.AGENT_FUNCTION.hidden_integration_ids(organization_id),
        powerbi_available=powerbi_available,
        unavailable=await _unavailable_reasons(organization_id) if include_unavailable else None,
    )
    # Neither the page nor Copilot's integration list has a use for an entry with nothing to connect yet;
    # Copilot reads the triggers that the organization can see through its trigger tools.
    return [entry for entry in entries if include_trigger_only or entry.kind != "trigger"]


def integration_is_live(integration_id: str) -> bool:
    return any(entry.id == integration_id and entry.status == "live" for entry in SKYVERN_INTEGRATIONS)


async def integrations_for_org(organization_id: str, user_id: str | None = None) -> list[IntegrationEntry]:
    entries_read = asyncio.ensure_future(integration_entries_for_org(organization_id))

    async def microsoft_reader() -> AccountsById:
        # The org's own catalog: an entry this org has live, such as native Power BI, gets its Microsoft accounts.
        microsoft_entries = [
            entry for entry in await entries_read if entry.status == "live" and entry.oauth_provider == "microsoft"
        ]
        return await read_account_source(
            organization_id,
            frozenset(entry.id for entry in microsoft_entries),
            partial(_microsoft_accounts, user_id=user_id, entries=microsoft_entries),
        )

    reads = await asyncio.gather(
        *(read_account_source(organization_id, entry_ids, source) for entry_ids, source in _ACCOUNT_SOURCES),
        microsoft_reader(),
        app.AGENT_FUNCTION.get_cloud_integration_accounts(organization_id, user_id),
    )
    entries = await entries_read
    accounts: dict[str, list[IntegrationAccount]] = {}
    unavailable: dict[str, AccountsUnavailable] = {}
    for found in reads:
        for entry_id, value in found.items():
            if isinstance(value, list):
                accounts.setdefault(entry_id, []).extend(value)
            else:
                if unavailable.get(entry_id) != "read_failed":
                    unavailable[entry_id] = value
    return [
        with_accounts(
            entry,
            accounts.get(entry.id),
            unavailable.get(entry.id),
        )
        for entry in entries
    ]

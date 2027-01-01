"""Data-flow labels for agent step tools and the check that reads them (ADR 0040), log-only unless enforcing."""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from email.utils import getaddresses
from functools import partial
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qsl, urlsplit

import structlog
from yarl import URL

from skyvern.forge.sdk.agents.skills import READ_SKILL_RESOURCE_TOOL_NAME
from skyvern.forge.sdk.api.email import normalize_recipients
from skyvern.forge.sdk.db.id import is_uploaded_file_id
from skyvern.forge.sdk.ember.input_references import block_read_keys
from skyvern.forge.sdk.integrations.catalog import SKYVERN_INTEGRATIONS, entry_action
from skyvern.forge.sdk.workflow.models.agent_step_tools import (
    CATALOG_ACTION_TOOLS,
    DEDICATED_BLOCK_TOOLS,
    RUN_BLOCK_TYPES,
    RUN_TOOL_DESCRIPTIONS,
    AgentStepToolOption,
    action_block_type,
    tool_options,
)
from skyvern.schemas.agent_step_tool_names import BROWSER_TOOL_NAMES, catalog_tool_name
from skyvern.schemas.emails import INBOX_FILTER_FIELDS
from skyvern.schemas.google_sheets import extract_spreadsheet_id
from skyvern.schemas.workflows import AgentStepApprovedDestinations, BlockType
from skyvern.utils.secret_redaction import SENSITIVE_HEADER_NAMES, SENSITIVE_QUERY_PARAM_NAMES

if TYPE_CHECKING:
    from skyvern.forge.sdk.workflow.models.block import Block

LOG = structlog.get_logger()

DATA_FLOW_FLAG = "AGENT_STEP_DATA_FLOW_RULE"
# Shows the approvals, the opt-in and the warning in the editor, so logging can be on where the editor is unchanged.
DATA_FLOW_EDITOR_FLAG = "AGENT_STEP_DATA_FLOW_EDITOR"
# Read only where DATA_FLOW_FLAG is on. Off is shadow mode: every call is logged and none is refused.
DATA_FLOW_ENFORCE_FLAG = "AGENT_STEP_DATA_FLOW_ENFORCE"
REFUSED = "destination_not_approved_after_private_read"
PROMPT = "prompt"
# Template names that hold earlier blocks' outputs, besides each block's own label and output key.
OUTPUT_NAMESPACES = frozenset({"workflow_run_outputs", "workflow_run_summary", "current_item", "current_value"})


@dataclass(frozen=True)
class DataFlow:
    # Its result can hold the owner's private data.
    reads_private: bool = False
    # Arguments that name where data goes.
    destinations: tuple[str, ...] = ()
    # Every other argument, listed so a new argument cannot join a tool unclassified.
    other: tuple[str, ...] = ()
    # It can send anywhere whatever its arguments say, so no per-argument approval can bound it.
    open: bool = False
    # Reads one of the owner's connected accounts. _unclassified() checks catalog actions; block tools set it by hand.
    account: bool = False


_INBOX = DataFlow(
    reads_private=True,
    account=True,
    other=(
        "email_client",
        "folder",
        "prompt",
        "sender",
        "subject",
        "newer_than_days",
        "max_results",
        "include_body",
        "download_attachments",
        *INBOX_FILTER_FIELDS,
    ),
)
_FILE_URL = ("file_url",)

# Keyed by the name a step offers the tool under. A fetch and a browser tool read private data only on some calls
# (see _private_source).
TOOL_DATA_FLOW: dict[str, DataFlow] = {
    "browser_task": DataFlow(
        destinations=("url",), other=("navigation_goal", "data_extraction_goal", "data_schema", "files"), open=True
    ),
    # After a sign-in the browser shows private pages.
    "login": DataFlow(reads_private=True, destinations=("url",), other=("credential",), open=True),
    "file_download": DataFlow(destinations=("url",), other=("navigation_goal", "download_timeout"), open=True),
    # The query goes only to the search provider, which never fetches a URL written in it.
    "web_search": DataFlow(other=("query", "num_results", "prompt", "json_schema")),
    "code": DataFlow(reads_private=True, other=("code",), open=True),
    "text_prompt": DataFlow(other=("prompt", "json_schema")),
    "download_to_s3": DataFlow(destinations=("url",)),
    "upload_to_s3": DataFlow(other=("path",)),
    "file_upload": DataFlow(
        destinations=(
            "s3_bucket",
            "endpoint_url",
            "azure_storage_account_name",
            "azure_blob_container_name",
            "google_drive_folder_id",
            "sftp_host",
            "sftp_port",
            # Picks which of the owner's accounts receives the file.
            "google_credential_id",
        ),
        other=(
            "storage_type",
            "aws_access_key_id",
            "aws_secret_access_key",
            "region_name",
            "azure_storage_account_key",
            "azure_tenant_id",
            "azure_client_id",
            "azure_client_secret",
            "sftp_username",
            "sftp_password",
            "sftp_private_key",
            "sftp_private_key_passphrase",
            "sftp_remote_path",
            "sftp_host_key",
            "prompt",
            "path",
        ),
    ),
    "send_email": DataFlow(
        # SMTP can blind-copy the sender, and a remote attachment URL is fetched before the send.
        destinations=("sender", "recipients", "cc", "bcc", "file_attachments"),
        # credential_id picks the account that sends; the recipients are where the data goes.
        other=("subject", "body", "body_format", "transport", "credential_id"),
    ),
    "file_url_parser": DataFlow(destinations=_FILE_URL, other=("file_type", "json_schema", "worksheet")),
    "wait": DataFlow(other=("wait_sec",)),
    "http_request": DataFlow(
        destinations=("url", "files"),
        other=(
            "method",
            "headers",
            "body",
            "timeout",
            "follow_redirects",
            "download_filename",
            "save_response_as_file",
            "max_retries",
            "retry_delay_seconds",
            "retry_non_idempotent",
        ),
    ),
    "human_interaction": DataFlow(
        destinations=("recipients",),
        other=("instructions", "positive_descriptor", "negative_descriptor", "timeout_seconds", "subject", "body"),
    ),
    "print_page": DataFlow(
        other=("include_timestamp", "custom_filename", "format", "landscape", "print_background"),
    ),
    "pdf_fill": DataFlow(destinations=_FILE_URL, other=("prompt", "payload")),
    "split_pdf": DataFlow(destinations=_FILE_URL, other=("prompt",)),
    "email_inbox": replace(_INBOX, other=(*_INBOX.other, "credential_id")),
    "data_export": DataFlow(other=("data", "data_schema", "file_name")),
    "gmail__read_inbox": replace(_INBOX, other=(*_INBOX.other, "connection_id")),
    "outlook__read_inbox": replace(_INBOX, other=(*_INBOX.other, "connection_id")),
    # spreadsheet_url only picks which of the account's sheets to read.
    "google_sheets__read_rows": DataFlow(
        reads_private=True,
        account=True,
        other=("spreadsheet_url", "sheet_name", "range", "has_header_row", "connection_id"),
    ),
    "google_sheets__write_rows": DataFlow(
        destinations=("spreadsheet_url",),
        other=(
            "sheet_name",
            "range",
            "write_mode",
            "values",
            "column_mapping",
            "create_sheet_if_missing",
            "connection_id",
        ),
    ),
    "gmail__send_email": DataFlow(
        # A reply with no recipients goes to the address the original email names.
        destinations=("recipients", "cc", "bcc", "file_attachments", "reply_to_message_id"),
        other=("subject", "body", "body_format", "transport", "connection_id"),
    ),
    "outlook__send_email": DataFlow(
        destinations=("recipients", "cc", "bcc", "file_attachments"),
        other=("subject", "body", "body_format", "transport", "connection_id"),
    ),
    "google_drive__upload_files": DataFlow(
        # With no folder, connection_id alone picks which of the owner's accounts receives the files.
        destinations=("google_drive_folder_id", "connection_id"),
        other=("prompt", "path", "storage_type"),
    ),
    "google_drive__list_folder": DataFlow(
        reads_private=True, account=True, other=("google_drive_folder_id", "max_results", "connection_id")
    ),
    "google_drive__search": DataFlow(
        reads_private=True, account=True, other=("name_contains", "folder_id", "kind", "max_results", "connection_id")
    ),
    "google_drive__read_file": DataFlow(
        reads_private=True, account=True, other=("file_id", "offset", "max_chars", "connection_id")
    ),
    "google_drive__download_from_drive": DataFlow(
        reads_private=True, account=True, other=("items", "recursive", "connection_id")
    ),
    # Each writes into the chosen account's Drive, which another person may share; connection_id picks the account.
    "google_drive__create_folder": DataFlow(destinations=("parent_folder_id", "connection_id"), other=("folder_name",)),
    "google_drive__create_file": DataFlow(
        destinations=("folder_id", "connection_id"), other=("content", "file_name", "file_type")
    ),
    # The result names the moved item and its old folders.
    "google_drive__move_file": DataFlow(
        reads_private=True,
        account=True,
        destinations=("destination_folder_id", "connection_id"),
        other=("file_id",),
    ),
    # Reads private data only when it returns a value (see _private_source).
    "read_run_data": DataFlow(reads_private=True, other=("name", "offset")),
    "page_goto": DataFlow(destinations=("url",)),
    "page_click": DataFlow(other=("prompt",), open=True),
    "page_fill": DataFlow(other=("prompt", "value"), open=True),
    "page_extract": DataFlow(other=("prompt", "schema")),
    "load_skill": DataFlow(other=("name",)),
    READ_SKILL_RESOURCE_TOOL_NAME: DataFlow(other=("name", "path")),
}


def lists_account_read(tools: Collection[str] | None) -> bool:
    return any(flow.account for name in tools or () if (flow := TOOL_DATA_FLOW.get(name)))


def _unclassified() -> list[str]:
    block_tools = {**DEDICATED_BLOCK_TOOLS, **RUN_BLOCK_TYPES}
    arguments: dict[str, set[str]] = {
        **{name: set(tool.arguments) for name, (_, tool) in block_tools.items()},
        **{
            name: {*action.inputs.get("properties", action.inputs), "connection_id"}
            for name, (_, action) in CATALOG_ACTION_TOOLS.items()
        },
    }
    problems = sorted({*arguments, *RUN_TOOL_DESCRIPTIONS, READ_SKILL_RESOURCE_TOOL_NAME} ^ set(TOOL_DATA_FLOW))
    for name, expected in arguments.items():
        if (flow := TOOL_DATA_FLOW.get(name)) and (wrong := expected ^ {*flow.destinations, *flow.other}):
            problems.append(f"{name}: {sorted(wrong)}")
    # A catalog action reads through a connected account, so a private read there must be in the enforced scope.
    problems += [
        f"{name}: reads_private without account"
        for name in CATALOG_ACTION_TOOLS
        if (flow := TOOL_DATA_FLOW.get(name)) and flow.reads_private and not flow.account
    ]
    problems += [
        f"{name}: account without reads_private"
        for name, flow in TOOL_DATA_FLOW.items()
        if flow.account and not flow.reads_private
    ]
    return problems


if _problems := _unclassified():
    raise RuntimeError(
        "TOOL_DATA_FLOW must label every agent step tool, put each of its arguments in destinations or other, and "
        "mark every catalog action that reads private data as an account read: "
        f"{_problems}"
    )


_FETCH_TOOLS = frozenset({"http_request", "file_url_parser", "pdf_fill", "split_pdf"})
# print_page is here because it saves the signed-in page as a run file. login is private by its label.
_BROWSER_TOOLS = BROWSER_TOOL_NAMES - {"login"}


def _plain_name(name: object) -> str:
    return str(name).lower().replace("_", "").replace("-", "")


# The redactor's exact names, so the two lists cannot drift, plus signed-URL parameters. Its header endings stay out.
_CREDENTIAL_HEADERS = frozenset(
    _plain_name(name) for name in (*SENSITIVE_HEADER_NAMES, "api-key", "x-auth-token", "private-token")
)
_CREDENTIAL_QUERY = frozenset(
    _plain_name(name)
    for name in (
        *SENSITIVE_QUERY_PARAM_NAMES,
        "x-amz-signature",
        "x-amz-security-token",
        "x-goog-signature",
        "sig",
        "signature",
        "key",
    )
)
_FILE_WRITING_ARGUMENTS = ("download_attachments", "save_response_as_file", "complete_on_download")
# With no file selector these upload the run's whole download directory.
_UPLOAD_TOOLS = frozenset({"file_upload", "google_drive__upload_files"})
# The tool whose label a saved block of each type takes. A code block is left out: see label_outputs.
_BLOCK_TOOLS: dict[BlockType, str] = {
    **{
        action_block_type(action): name
        for name, (_, action) in CATALOG_ACTION_TOOLS.items()
        if action.runs_via.startswith("block:")
    },
    **{
        block_type: name
        for name, (block_type, _) in {**DEDICATED_BLOCK_TOOLS, **RUN_BLOCK_TYPES}.items()
        if block_type != BlockType.CODE
    },
    **dict.fromkeys(
        (
            BlockType.TaskV2,
            BlockType.NAVIGATION,
            BlockType.ACTION,
            BlockType.EXTRACTION,
            BlockType.VALIDATION,
            BlockType.GOTO_URL,
        ),
        "browser_task",
    ),
    BlockType.PDF_PARSER: "file_url_parser",
}


def _private_source(
    tool: str,
    flow: DataFlow,
    arguments: dict[str, Any],
    own_results: Collection[str] = (),
    signed_in: bool = False,
    private_files: bool = False,
) -> str | None:
    """Why this call's result can hold private data, or None."""
    if tool == "read_run_data":
        # Without name it lists names only, and a name of this step's own earlier call pages a result it already has.
        name = str(arguments.get("name") or "")
        fresh = bool(name) and name not in own_results and name.removesuffix("_output") not in own_results
        return "run_data" if fresh else None
    if flow.reads_private:
        return "label"
    if tool in _BROWSER_TOOLS:
        return "signed_in_browser" if signed_in else None
    if tool not in _FETCH_TOOLS:
        return None
    headers = arguments.get("headers")
    if isinstance(headers, dict) and any(_plain_name(name) in _CREDENTIAL_HEADERS for name in headers):
        return "credential_header"
    url = arguments.get("url" if tool == "http_request" else "file_url")
    if not isinstance(url, str) or not url.strip():
        return None
    # Anything but a web URL names a file the run or the owner already holds. A saved block's template is neither.
    if tool != "http_request" and not url.startswith(("http://", "https://")) and "{{" not in url:
        return "private_run_file" if private_files else "run_file"
    with suppress(ValueError):
        parts = urlsplit(url)
        if (
            parts.username
            or parts.password
            or any(_plain_name(key) in _CREDENTIAL_QUERY for key, _ in parse_qsl(parts.query))
        ):
            return "credential_url"
    return None


def _entries(value: object) -> object:
    return [value] if isinstance(value, str) else list(value.values()) if isinstance(value, dict) else value


def _sends_file(tool: str, flow: DataFlow, call: dict[str, Any], private_files: bool) -> bool:
    """Whether this call reads a file and sends it before it returns, so taint set after it is too late."""
    # A browser task handed a run file can upload it to any page.
    if tool in _UPLOAD_TOOLS or (tool in _BROWSER_TOOLS and call.get("files")):
        return private_files
    # A move shares an existing file of the owner's with the target folder's members in one call.
    if tool == "google_drive__move_file":
        return True
    for name in ("file_attachments", "files"):
        entries = _entries(call.get(name)) if name in flow.destinations else None
        if not entries:
            continue
        # Anything but a web URL names a run file, and a web URL that carries credentials is a private fetch.
        if not isinstance(entries, list) or any(
            not isinstance(entry, str)
            or (url := _web_url(entry)) is None
            or _private_source("http_request", DataFlow(), {"url": url})
            for entry in entries
        ):
            return True
    return False


def block_reads(
    blocks: Sequence[Block],
    parameters: Collection[str],
    system_prompts: Sequence[str] = (),
    notes: Mapping[str, str] | None = None,
) -> tuple[dict[str, dict[str, Any]], dict[str, set[str]]]:
    """Each block's saved fields, and the parameters, outputs and namespaces it reads.

    The saved definition does not change within a run, and this parses every field of every block, so it is worked
    out once per run. The workflow system prompts count as read by every block that does not opt out of them.
    """
    dumps = {block.label: block.model_dump() for block in blocks}
    names = {*parameters, *dumps, *(f"{label}_output" for label in dumps), *OUTPUT_NAMESPACES}
    reads = {
        block.label: block_read_keys(
            {
                **dumps[block.label],
                "_system_prompts": () if block.ignore_workflow_system_prompt else list(system_prompts),
                "_notes": (notes or {}).get(block.label),
            },
            names,
        )
        for block in blocks
    }
    return dumps, reads


def _unlabelled_integration_read(integration_id: str, action_id: str) -> bool:
    # A saved-block-only action has no label, so one that does not change the account counts as a read.
    found = entry_action(SKYVERN_INTEGRATIONS, integration_id, action_id)
    return catalog_tool_name(integration_id, action_id) not in TOOL_DATA_FLOW and not (found and found[1].acts)


def label_outputs(
    blocks: Sequence[Block],
    ran: Collection[str],
    parameters: Collection[str],
    tainted_steps: Collection[str],
    signed_in: bool,
    dumps: Mapping[str, dict[str, Any]],
    reads: Mapping[str, Collection[str]],
) -> tuple[set[str], bool]:
    """The output names left unlabelled, and whether the run holds a private run file.

    Read from the saved definitions, not from what ran: a templated URL is judged as written, a browser signed in now
    counts as signed in for every browser block, and which run file a block wrote is not known.
    """
    private = set(tainted_steps) & set(dumps)
    private_files = False
    for block in blocks:
        tool, arguments = _BLOCK_TOOLS.get(block.block_type), dumps[block.label]
        unlabelled_read = block.block_type == BlockType.POWERBI_QUERY
        if block.block_type == BlockType.INTEGRATION_ACTION:
            integration_id, action_id = str(arguments.get("integration_id")), str(arguments.get("action_id"))
            tool, arguments = catalog_tool_name(integration_id, action_id), arguments.get("inputs") or {}
            unlabelled_read = _unlabelled_integration_read(integration_id, action_id)
        flow = TOOL_DATA_FLOW.get(tool or "")
        source = _private_source(tool, flow, arguments, signed_in=signed_in) if tool and flow else None
        if source or unlabelled_read:
            private.add(block.label)
        if source and block.label in ran:
            # A PDF tool writes a private file only when it fetched one, not when it read a run file.
            private_files |= (
                tool in ("file_download", "print_page", "google_drive__download_from_drive")
                or (tool in ("pdf_fill", "split_pdf") and source.startswith("credential"))
                or any(arguments.get(name) for name in _FILE_WRITING_ARGUMENTS)
            )
        private_files |= tool == "onedrive__download_files" and block.label in ran
    # A tainted earlier step that could download from Drive may have left the owner's files in the run's directory.
    private_files |= any(
        block.block_type == BlockType.AGENT_STEP
        and block.label in ran
        and block.label in tainted_steps
        and "google_drive__download_from_drive" in (dumps[block.label].get("tools") or ())
        for block in blocks
    )
    # A code block reads the page with its cookies and any run file, so those two decide its label.
    if signed_in or private_files:
        private |= {block.label for block in blocks if block.block_type == BlockType.CODE}
    ran = set(ran)
    unsaved_outputs = bool(ran - set(dumps))
    # Labels follow the data: a block that reads a parameter or a labelled output is labelled too.
    while grown := {
        label
        for label, read in reads.items()
        if label not in private
        and set(read)
        & {
            *parameters,
            *private,
            *(f"{other}_output" for other in private),
            # A namespace holds the outputs produced so far, so reading one reads whatever labelled block ran.
            *(OUTPUT_NAMESPACES if private & ran or unsaved_outputs else ()),
        }
    }:
        private |= grown
    public = set(dumps) - private
    # A namespace holds the outputs produced so far, so it is unlabelled while no labelled block ran. An output of no saved
    # block, such as a child block an earlier agent step ran, is never unlabelled.
    namespaces = () if private & ran or unsaved_outputs else OUTPUT_NAMESPACES
    return {*public, *(f"{label}_output" for label in public), *namespaces}, private_files


def account_outputs(
    blocks: Sequence[Block],
    ran: Collection[str],
    dumps: Mapping[str, dict[str, Any]],
    reads: Mapping[str, Collection[str]],
    aliases: Mapping[str, str] | None = None,
) -> set[str]:
    """The output names that hold data read from a connected account, by the block that read it or one fed by it."""
    sources: set[str] = set()
    for block in blocks:
        arguments = dumps[block.label]
        tool = _BLOCK_TOOLS.get(block.block_type)
        if block.block_type == BlockType.INTEGRATION_ACTION:
            integration_id, action_id = str(arguments.get("integration_id")), str(arguments.get("action_id"))
            tool = catalog_tool_name(integration_id, action_id)
            if _unlabelled_integration_read(integration_id, action_id):
                sources.add(block.label)
        if (
            block.block_type == BlockType.POWERBI_QUERY
            or (block.block_type == BlockType.AGENT_STEP and lists_account_read(arguments.get("tools")))
            or ((flow := TOOL_DATA_FLOW.get(tool or "")) and flow.account)
        ):
            sources.add(block.label)
    # A loop's output holds its children's per-iteration outputs.
    while grown := {
        label
        for label, dump in dumps.items()
        if label not in sources and any(child.get("label") in sources for child in dump.get("loop_blocks") or ())
    }:
        sources |= grown

    def names() -> set[str]:
        found = {
            *sources,
            *(f"{label}_output" for label in sources),
            *(OUTPUT_NAMESPACES if sources & set(ran) else ()),
        }
        # A context parameter takes its source's value, so it holds the same account data under its own key.
        while grown := {key for key, source in (aliases or {}).items() if key not in found and source in found}:
            found |= grown
        return found

    while grown := {label for label, read in reads.items() if label not in sources and set(read) & names()}:
        sources |= grown
    return names()


_RECIPIENT_FIELDS = ("recipient_domains", "recipient_addresses")
# The approval fields that judge each destination argument. A destination argument not listed here has none.
_APPROVAL_FIELDS: dict[str, tuple[str, ...]] = {
    "url": ("url_hosts",),
    "file_url": ("url_hosts",),
    "files": ("url_hosts",),
    "file_attachments": ("attachment_url_hosts",),
    "spreadsheet_url": ("spreadsheet_ids",),
    **dict.fromkeys(("sender", "recipients", "cc", "bcc"), _RECIPIENT_FIELDS),
}


def _approval_fields(tool: str, flow: DataFlow) -> list[str]:
    if flow.open or tool in BROWSER_TOOL_NAMES:
        return []
    return list(dict.fromkeys(field for name in flow.destinations for field in _APPROVAL_FIELDS.get(name, ())))


def tool_options_with_data_flow() -> list[AgentStepToolOption]:
    """The tools an author chooses from, with the labels the editor's destination warning reads."""
    return [
        option.model_copy(
            update={
                "reads_private": flow.reads_private,
                "open_destination": flow.open or bool(flow.destinations),
                "approval_fields": _approval_fields(option.name, flow),
            }
        )
        for option in tool_options()
        for flow in [TOOL_DATA_FLOW.get(option.name, DataFlow())]
    ]


def _web_url(value: str, fetches_bare: bool = False) -> str | None:
    """The URL a file argument is fetched from, or None when it names a run file. A bare www. host is fetched as https.

    Any other scheme, or a URL with none, is returned as it is, so its host is judged and it cannot pass as a run file.
    The tools that take file_url download any value that is not a local path, a storage URI or an uploaded file id.
    """
    value = value.strip()
    if value.lower().startswith("www."):
        return f"https://{value}"
    try:
        parts = urlsplit(value)
    except ValueError:
        return value
    if value.startswith("//") or parts.scheme not in ("", "s3", "gs", "azure", "file"):
        return value
    if parts.scheme == "file":
        return value if parts.netloc else None
    if fetches_bare and not parts.scheme and not value.startswith("/") and not is_uploaded_file_id(value):
        return f"https://{value}"
    return None


def _url_host(url: str) -> str | None:
    # A backslash or a space is read differently by different URL parsers, so such a URL is not judged.
    if any(char in url for char in "\\ \t\r\n"):
        return None
    try:
        # The encoded host is the one the client connects to. Decoding and re-encoding it can name another domain.
        host = URL(url).raw_host
    except ValueError:
        return None
    return host.lower() if host else None


def _host_approved(host: str | None, approved: Sequence[str] | None) -> bool:
    if not host:
        return False
    return any(
        host == pattern or (pattern.startswith("*.") and host.endswith(pattern[1:]))
        for pattern in (entry.strip().lower() for entry in approved or ())
        if pattern
    )


def _url_approved(hosts: Sequence[str] | None, url: str) -> bool:
    return _host_approved(_url_host(url), hosts)


def _inside_approval(approval: AgentStepApprovedDestinations, call: dict[str, Any], named: Sequence[str]) -> bool:
    """Whether every destination argument this call names is inside the approval; one it cannot judge is outside."""
    for name in named:
        if name == "reply_to_message_id":
            # A reply with no recipients goes to an address the original email names, which nobody approved.
            if not call.get("recipients"):
                return False
            continue
        values, fields = _entries(call[name]), _APPROVAL_FIELDS.get(name)
        if not fields or not isinstance(values, list) or not all(isinstance(entry, str) for entry in values):
            return False
        if fields == _RECIPIENT_FIELDS:
            # Split as the send blocks split them. Only bare addresses are judged: a display name is where two
            # parsers can read different recipients.
            written = [entry.lower() for entry in normalize_recipients(values)]
            addresses = [address.strip().lower() for _, address in getaddresses(written)]
            domains, exact = approval.recipient_domains or (), approval.recipient_addresses or ()
            if (
                not written
                or written != addresses
                or not all(
                    address.count("@") == 1 and (address in exact or address.split("@")[1] in domains)
                    for address in addresses
                )
            ):
                return False
        elif name == "spreadsheet_url":
            try:
                if any(extract_spreadsheet_id(entry) not in (approval.spreadsheet_ids or ()) for entry in values):
                    return False
            except ValueError:
                return False
        else:
            hosts = approval.attachment_url_hosts if name == "file_attachments" else approval.url_hosts
            for entry in values:
                # Anything but a web URL in a file argument names a run file, which is fetched from nowhere.
                url = entry.strip() if name == "url" else _web_url(entry, fetches_bare=name == "file_url")
                if url is not None and not _url_approved(hosts, url):
                    return False
    return True


def _refusal(tool: str, named: Sequence[str]) -> str:
    return json.dumps({"status": "skipped", "error": REFUSED, "tool": tool, "destination_arguments": list(named)})


def unchecked_refusal(tool: str) -> str | None:
    """The refusal for a call the check failed to judge, or None for a tool that names no destination."""
    flow = TOOL_DATA_FLOW.get(tool)
    if tool != "run_block" and not (flow and (flow.open or flow.destinations)):
        return None
    return _refusal(tool, flow.destinations if flow else ())


def observe_call(
    tool: str,
    arguments: str,
    private_read: str | None,
    own_results: Collection[str] = (),
    signed_in: bool = False,
    private_files: bool = False,
    approved: Mapping[str, AgentStepApprovedDestinations] | None = None,
    opted_in: bool = False,
    enforce: bool = False,
    **context: object,
) -> tuple[str | None, str | None, tuple[str, Callable[[str], bool]] | None]:
    """Judge one call before it runs, and log the verdict with tool and argument names, never values.

    Returns what first read private data, if anything, the refusal to give back instead of running the call when
    enforcing, and for an approved call its tool and the test for each URL it downloads or is redirected to.
    """
    try:
        call = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return private_read, None, None
    if not isinstance(call, dict):
        return private_read, None, None
    if tool == "run_block":
        tool, call = str(call.get("block_type")), call.get("arguments")
        if not isinstance(call, dict):
            return private_read, None, None
    flow = TOOL_DATA_FLOW.get(tool)
    if flow is None:
        return private_read, None, None
    hop_allowed: tuple[str, Callable[[str], bool]] | None = None
    # A tool that reads and can send within one call is judged even on a clean step.
    source = _private_source(tool, flow, call, own_results, signed_in, private_files)
    sends_file = _sends_file(tool, flow, call, private_files)
    if private_read or (source and flow.open) or sends_file:
        named = [name for name in flow.destinations if call.get(name)]
        # An upload that names no destination still sends, to the default account or store.
        if flow.open or named or tool in _UPLOAD_TOOLS:
            approval = None if flow.open or tool in BROWSER_TOOL_NAMES else (approved or {}).get(tool)
            if opted_in:
                event = "opted_in"
            elif approval and named and _inside_approval(approval, call, named):
                event = "approved"
                fields = _approval_fields(tool, flow)
                hosts = approval.attachment_url_hosts if "attachment_url_hosts" in fields else approval.url_hosts
                if {"attachment_url_hosts", "url_hosts"} & set(fields):
                    hop_allowed = tool, partial(_url_approved, hosts)
            else:
                event = "would_refuse" if private_read else "gated_up_front"
            refused = enforce and event in ("would_refuse", "gated_up_front")
            LOG.info(
                f"agent_step.data_flow.{'refused' if refused else event}",
                tool=tool,
                destination_arguments=named,
                open=flow.open,
                private_read=private_read,
                **({"up_front": not private_read} if refused else {}),
                **context,
            )
            # A refused call does not run, so it reads nothing.
            if refused:
                return private_read, _refusal(tool, named), None
    # The first tool read is logged on a step its prompt already tainted, so a narrower start rule can be scored.
    # A file sender that ran can hand back what it read from the file, so it taints like any other read.
    source = source or ("sent_file" if sends_file else None)
    if source and private_read in (None, PROMPT):
        LOG.info("agent_step.data_flow.tainted", cause="tool", tool=tool, source=source, **context)
        return tool if private_read is None else f"{PROMPT}+{tool}", None, hop_allowed
    return private_read, None, hop_allowed


def observe_prompt(
    roots: set[str],
    parameters: set[str],
    secrets: set[str],
    block_outputs: set[str],
    unlabelled: Collection[str] = (),
    unlabelled_narrowed: Collection[str] = (),
    **context: object,
) -> str | None:
    """Log whether the step starts with private input, and return what the prompt read, if anything.

    roots are the names the prompt template reads, found with the environment that renders it. unlabelled are the
    output names label_outputs left unlabelled, and unlabelled_narrowed the same with only secret parameters private.
    """
    named = roots & (parameters - block_outputs)
    outputs, secret, plain = bool(roots & block_outputs), bool(named & secrets), bool(named - secrets)
    if not (outputs or named):
        return None
    LOG.info(
        "agent_step.data_flow.tainted",
        cause="prompt",
        block_outputs=outputs,
        private_block_outputs=bool(roots & (block_outputs - set(unlabelled))),
        private_block_outputs_narrowed=bool(roots & (block_outputs - set(unlabelled_narrowed))),
        secret_parameters=secret,
        plain_parameters=plain,
        **context,
    )
    return PROMPT

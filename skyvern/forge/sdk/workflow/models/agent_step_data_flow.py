"""Data-flow labels for agent step tools and the log-only check that reads them (ADR 0040, shadow mode)."""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import dataclass, replace

import structlog

from skyvern.forge.sdk.agents.skills import READ_SKILL_RESOURCE_TOOL_NAME
from skyvern.forge.sdk.workflow.models.agent_step_tools import (
    CATALOG_ACTION_TOOLS,
    DEDICATED_BLOCK_TOOLS,
    RUN_BLOCK_TYPES,
    RUN_TOOL_DESCRIPTIONS,
)

LOG = structlog.get_logger()

DATA_FLOW_FLAG = "AGENT_STEP_DATA_FLOW_RULE"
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


_INBOX = DataFlow(
    reads_private=True,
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
    ),
)
_FILE_URL = ("file_url",)

# Keyed by the name a step offers the tool under. Not labelled yet: a fetch that sends credentials, a browser that
# was signed in before the step, and block outputs.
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
        # SMTP blind-copies the sender, and a remote attachment URL is fetched before the send.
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
        reads_private=True, other=("spreadsheet_url", "sheet_name", "range", "has_header_row", "connection_id")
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
    # Reads private data only when it returns a value (see _reads_private).
    "read_run_data": DataFlow(reads_private=True, other=("name", "offset")),
    "page_goto": DataFlow(destinations=("url",)),
    "page_click": DataFlow(other=("prompt",), open=True),
    "page_fill": DataFlow(other=("prompt", "value"), open=True),
    "page_extract": DataFlow(other=("prompt", "schema")),
    "load_skill": DataFlow(other=("name",)),
    READ_SKILL_RESOURCE_TOOL_NAME: DataFlow(other=("name", "path")),
}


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
    return problems


if _problems := _unclassified():
    raise RuntimeError(
        "TOOL_DATA_FLOW must label every agent step tool and put each of its arguments in destinations or other: "
        f"{_problems}"
    )


def _reads_private(tool: str, flow: DataFlow, arguments: dict[str, object], own_results: Collection[str]) -> bool:
    if tool != "read_run_data":
        return flow.reads_private
    # Without name it lists names only, and a name of this step's own earlier call pages a result it already has.
    name = str(arguments.get("name") or "")
    return bool(name) and name not in own_results and name.removesuffix("_output") not in own_results


def observe_call(
    tool: str, arguments: str, private_read: str | None, own_results: Collection[str] = (), **context: object
) -> str | None:
    """Log what the rule would refuse for this call, and return what first read private data, if anything.

    Logs carry tool and argument names, never values.
    """
    try:
        call = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return private_read
    if not isinstance(call, dict):
        return private_read
    if tool == "run_block":
        tool, call = str(call.get("block_type")), call.get("arguments")
        if not isinstance(call, dict):
            return private_read
    flow = TOOL_DATA_FLOW.get(tool)
    if flow is None:
        return private_read
    # A tool that reads and can send within one call is counted even on a clean step.
    reads = _reads_private(tool, flow, call, own_results)
    if private_read or (reads and flow.open):
        named = [name for name in flow.destinations if call.get(name)]
        if flow.open or named:
            LOG.info(
                "agent_step.data_flow.would_refuse" if private_read else "agent_step.data_flow.gated_up_front",
                tool=tool,
                destination_arguments=named,
                open=flow.open,
                private_read=private_read,
                **context,
            )
    # The first tool read is logged on a step its prompt already tainted, so a narrower start rule can be scored.
    if reads and private_read in (None, PROMPT):
        LOG.info("agent_step.data_flow.tainted", cause="tool", tool=tool, **context)
        return tool if private_read is None else f"{PROMPT}+{tool}"
    return private_read


def observe_prompt(
    roots: set[str], parameters: set[str], secrets: set[str], block_outputs: set[str], **context: object
) -> str | None:
    """Log whether the step starts with private input, and return what the prompt read, if anything.

    roots are the names the prompt template reads, found with the environment that renders it.
    """
    named = roots & (parameters - block_outputs)
    outputs, secret, plain = bool(roots & block_outputs), bool(named & secrets), bool(named - secrets)
    if not (outputs or named):
        return None
    LOG.info(
        "agent_step.data_flow.tainted",
        cause="prompt",
        block_outputs=outputs,
        secret_parameters=secret,
        plain_parameters=plain,
        **context,
    )
    return PROMPT

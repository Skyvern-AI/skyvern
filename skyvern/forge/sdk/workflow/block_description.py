from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from skyvern.exceptions import InvalidUrl
from skyvern.schemas.workflows import BlockType
from skyvern.utils.url_validators import canonical_navigation_host

if TYPE_CHECKING:
    from skyvern.forge.sdk.workflow.models.block import Block

_TASK_FIELDS = ("navigation_goal", "data_extraction_goal", "complete_criterion", "terminate_criterion", "url")

# The description prompt goes to an LLM and into its logs, and it holds the block type plus the fields named here.
# List a field only if the block sends its text, with any parameter value filled into it, to an LLM to run,
# or if it is an enum, a number or a flag.
BLOCK_DESCRIPTION_FIELDS: dict[BlockType, tuple[str, ...] | None] = {
    BlockType.TASK: _TASK_FIELDS,
    BlockType.NAVIGATION: _TASK_FIELDS,
    BlockType.ACTION: _TASK_FIELDS,
    BlockType.EXTRACTION: _TASK_FIELDS,
    BlockType.LOGIN: _TASK_FIELDS,
    BlockType.VALIDATION: _TASK_FIELDS,
    BlockType.COMPUTER_USE: _TASK_FIELDS,
    BlockType.FILE_DOWNLOAD: (*_TASK_FIELDS, "download_target"),
    BlockType.GOTO_URL: ("url",),
    BlockType.TaskV2: ("prompt", "url"),
    BlockType.AGENT_STEP: ("prompt",),
    BlockType.TEXT_PROMPT: ("prompt",),
    BlockType.PDF_FILL: ("prompt",),
    BlockType.SPLIT_PDF: ("prompt",),
    BlockType.EMAIL_INBOX: ("email_client", "organize_action", "prompt"),
    BlockType.FILE_UPLOAD: ("storage_type", "prompt"),
    BlockType.DOWNLOAD_TO_S3: ("url",),
    BlockType.HTTP_REQUEST: ("method",),
    BlockType.SEND_EMAIL: ("transport",),
    BlockType.FILE_URL_PARSER: ("file_type",),
    BlockType.GOOGLE_SHEETS_WRITE: ("write_mode",),
    BlockType.WORKFLOW_TRIGGER: ("wait_for_completion",),
    BlockType.WAIT: ("wait_sec",),
    BlockType.CONDITIONAL: ("branch_conditions",),
    BlockType.PRINT_PAGE: ("capture_format",),
    BlockType.HUMAN_INTERACTION: (),
    BlockType.PDF_PARSER: (),
    BlockType.GOOGLE_SHEETS_READ: (),
    BlockType.POWERBI_QUERY: (),
    BlockType.INTEGRATION_ACTION: (),
    BlockType.TERMINATE: (),
    BlockType.DATA_EXPORT: (),
    BlockType.UPLOAD_TO_S3: (),
    # No description is written for these.
    BlockType.CODE: None,
    BlockType.FOR_LOOP: None,
    BlockType.WHILE_LOOP: None,
    BlockType.WEB_SEARCH: None,
}

_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE", "POST", "PATCH"})


def _site(url: Any) -> str | None:
    # The host as a browser reads it: the standard library takes a backslash path for part of the host.
    try:
        host = canonical_navigation_host(url) if isinstance(url, str) else None
    except InvalidUrl:
        return None
    return f"{urlparse(url).scheme or 'https'}://{host}" if host else None


def _http_method(method: Any) -> str | None:
    return method.upper() if isinstance(method, str) and method.upper() in _HTTP_METHODS else None


def _conditions_in_words(branches: Any) -> list[str] | None:
    criteria = [branch.get("criteria") or {} for branch in branches or []]
    return [item["expression"] for item in criteria if item.get("criteria_type") == "prompt"] or None


# A URL's path, query string, fragment and user info can hold a token, and a method is free text.
# Of a conditional's branches, only a condition written in words goes to an LLM when the block runs.
_CUT_DOWN: dict[str, Callable[[Any], Any]] = {
    "url": _site,
    "method": _http_method,
    "branch_conditions": _conditions_in_words,
}


def block_description_prompt_data(block: Block) -> dict[str, Any] | None:
    fields = BLOCK_DESCRIPTION_FIELDS.get(block.block_type)
    if fields is None:
        return None
    values = block.model_dump(mode="json", include=set(fields))
    data: dict[str, Any] = {"block_type": block.block_type.value}
    for name in fields:
        value = _CUT_DOWN[name](values.get(name)) if name in _CUT_DOWN else values.get(name)
        if value is not None:
            data[name] = value
    return data

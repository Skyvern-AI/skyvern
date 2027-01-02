"""Skyvern MCP block tools — discover block types and schemas for workflow definitions.

Tools for listing available workflow block types and retrieving their Pydantic schemas,
knowledge base descriptions, and minimal examples. These tools do not require a browser
session or API connection — they serve pure metadata from the codebase.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any

import structlog
from playwright.async_api import Page
from pydantic import Field, TypeAdapter, ValidationError

from skyvern.forge import app
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.workflow.exceptions import InvalidWaitBlockTime
from skyvern.schemas.workflows import (
    AGENT_STEP_BLOCK_SUMMARY,
    AGENT_STEP_NOT_ENABLED_MESSAGE,
    BLOCK_TYPE_MAP,
    BLOCK_YAML_TYPES,
    BlockType,
    BlockYAML,
    ForLoopBlockYAML,
    WaitBlockYAML,
    WhileLoopBlockYAML,
    require_wait_sec_range,
    wait_sec_range,
)

from ._common import ErrorCode, make_error, make_result

LOG = structlog.get_logger(__name__)


def _powerbi_queries_available() -> bool:
    from skyvern.forge.sdk.integrations.catalog import integration_is_live  # noqa: PLC0415

    return integration_is_live("powerbi")


async def _agent_step_enabled() -> bool:
    """True when this process cannot check the org (stdio, or no forge app): the server's save check decides then."""
    context = skyvern_context.current()
    organization_id = context.organization_id if context else None
    try:
        organization_id = organization_id or app.AGENT_FUNCTION.get_mcp_request_organization_id()
        if not organization_id:
            return True
        return await app.AGENT_FUNCTION.agent_step_enabled(organization_id)
    except (RuntimeError, ValueError):
        return True


async def _available_block_summaries() -> dict[str, str]:
    available = dict(BLOCK_SUMMARIES)
    if not _powerbi_queries_available():
        available.pop(BlockType.POWERBI_QUERY.value)
    if not await _agent_step_enabled():
        available.pop(BlockType.AGENT_STEP.value)
    # ponytail: desktop machines have no published client yet, so no agent is offered this block.
    available.pop(BlockType.COMPUTER_USE.value)
    return available


def _contains_block_type(value: Any, block_type: str) -> bool:
    if isinstance(value, list):
        return any(_contains_block_type(block, block_type) for block in value if isinstance(block, dict))
    if not isinstance(value, dict):
        return False
    if value.get("block_type") == block_type:
        return True
    if value.get("block_type") not in {BlockType.FOR_LOOP.value, BlockType.WHILE_LOOP.value}:
        return False
    return _contains_block_type(value.get("loop_blocks", []), block_type)


def _out_of_range_wait(block: BlockYAML) -> WaitBlockYAML | None:
    if isinstance(block, WaitBlockYAML):
        lo, hi = wait_sec_range()
        return None if lo <= block.wait_sec <= hi else block
    if isinstance(block, (ForLoopBlockYAML, WhileLoopBlockYAML)):
        return next(filter(None, map(_out_of_range_wait, block.loop_blocks)), None)
    return None


# ---------------------------------------------------------------------------
# One-line summaries
# ---------------------------------------------------------------------------

BLOCK_SUMMARIES: dict[str, str] = {
    "navigation": "Take actions on a page: fill forms, click buttons, navigate multi-step flows (most common)",
    "extraction": "Extract structured data from the current page",
    "for_loop": "Iterate over a list, executing nested blocks for each item",
    "while_loop": "Repeat a sequence of blocks while a condition stays true (pagination, polling, retry-until)",
    "conditional": "Branch based on Jinja2 expressions or AI prompts",
    "code": "Run Python code for data transformation",
    "text_prompt": "LLM text generation without a browser",
    "action": "Perform a single focused action on the current page",
    "login": "Handle authentication flows including username/password and TOTP/2FA",
    "wait": "Pause workflow execution for a specified duration",
    "terminate": "End the workflow run as terminated with a reason and an optional error code, e.g. as a conditional branch target",
    "validation": "Validate page state with complete/terminate criteria",
    "http_request": "Call an external HTTP API",
    "web_search": "Search Google or Exa and optionally process the results with a prompt",
    "send_email": "Send an email via SMTP or from a connected Gmail account",
    "file_download": "Download a file from a page",
    "file_upload": "Send the run's downloaded files to S3, Azure, Google Drive or SFTP: every file so far, unless "
    "prompt picks some",
    "goto_url": "Navigate directly to a URL without additional instructions",
    "download_to_s3": "Download a URL directly to S3 storage",
    "data_export": "Write schema-defined workflow records to a Parquet file",
    "upload_to_s3": "Upload local content to S3",
    "file_url_parser": "Parse a file (CSV/Excel/PDF/image/DOCX) from a URL. A ZIP archive returns its files; each "
    "is saved as one of the run's downloaded files and has a file_path that file_url_parser and split_pdf take as "
    "file_url.",
    "pdf_parser": "Extract structured data from a PDF document",
    "human_interaction": "Pause workflow for human approval via email",
    "print_page": "Save the current page as a PDF (default) or, with capture_format png, a full-page screenshot with "
    "secret fields masked. The file is one of the run's downloaded files; a later step reads file_path, filename or "
    "downloaded_file_urls from the block's output.",
    "pdf_fill": "Fill a PDF form (AcroForm fields, or flat PDFs via OCR overlay) from a prompt and structured payload",
    "split_pdf": "Split one PDF into multiple PDFs by prompt and save each to S3",
    "workflow_trigger": "Trigger another workflow by permanent ID, with optional payload and wait-for-completion",
    "google_sheets_read": "Read rows from a Google Sheet as structured data (list of dicts)",
    "email_inbox": "Read matching messages from a Gmail or Outlook inbox",
    "google_sheets_write": "Write rows to a Google Sheet (append new rows or update existing cells)",
    "powerbi_query": "Run one read-only DAX query against a user's authorized Power BI dataset",
    "agent_step": AGENT_STEP_BLOCK_SUMMARY,
    "integration_action": "Run one integration catalog action (e.g. Google Sheets read rows) as a connected account",
    "computer_use": "Run a computer-use goal on the run's enrolled desktop machine",
}

# ---------------------------------------------------------------------------
# Minimal examples for common block types
# ---------------------------------------------------------------------------

BLOCK_EXAMPLES: dict[str, dict[str, Any]] = {
    "navigation": {
        "block_type": "navigation",
        "label": "search_and_open",
        "url": "https://example.com/search",
        "title": "Search and Open Result",
        "navigation_goal": "Search for {{ query }} and click the first result",
        "parameter_keys": ["query"],
    },
    "extraction": {
        "block_type": "extraction",
        "label": "extract_products",
        "title": "Extract Product List",
        "data_extraction_goal": "Extract all products with name, price, and stock status",
        "data_schema": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "price": {"type": "number"},
                    "in_stock": {"type": "boolean"},
                },
            },
        },
    },
    "data_export": {
        "block_type": "data_export",
        "label": "export_records",
        "data": "{{ extract_records_output.extracted_information }}",
        "data_schema": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "name": {"type": "string"},
                    "price": {"type": "number"},
                },
            },
        },
        "file_name": "records",
    },
    "for_loop": {
        "block_type": "for_loop",
        "label": "process_each_url",
        "loop_over_parameter_key": "urls",
        "loop_blocks": [
            {
                "block_type": "goto_url",
                "label": "open_url",
                "url": "{{ current_value }}",
            }
        ],
    },
    "while_loop": {
        "block_type": "while_loop",
        "label": "paginate_results",
        # Bootstrap idiom: ``current_index == 0`` short-circuits the OR on the first
        # iteration, before ``extract_page`` exists. From iteration 1 onward, the previous
        # extraction's ``has_next_page`` flag drives the loop.
        "condition": {
            "criteria_type": "jinja2_template",
            "expression": "{{ current_index == 0 or extract_page.has_next_page }}",
        },
        "loop_blocks": [
            {
                "block_type": "extraction",
                "label": "extract_page",
                "data_extraction_goal": "Extract all rows on the current page and whether a 'Next' button is enabled",
                "data_schema": {
                    "type": "object",
                    "properties": {
                        "rows": {"type": "array", "items": {"type": "object"}},
                        "has_next_page": {"type": "boolean"},
                    },
                },
            },
            {
                "block_type": "action",
                "label": "click_next",
                "navigation_goal": "Click the 'Next' button to advance to the next page",
            },
        ],
    },
    "conditional": {
        "block_type": "conditional",
        "label": "route_by_status",
        "branch_conditions": [
            {
                "criteria": {
                    "criteria_type": "jinja2_template",
                    "expression": "{{ status == 'active' }}",
                },
                "next_block_label": "handle_active",
                "is_default": False,
            },
            {"is_default": True, "next_block_label": "handle_inactive"},
        ],
    },
    "login": {
        "block_type": "login",
        "label": "login_to_portal",
        "url": "https://portal.example.com/login",
        "parameter_keys": ["my_credentials"],
        "complete_criterion": "URL contains '/dashboard'",
    },
    "action": {
        "block_type": "action",
        "label": "accept_terms",
        "url": "https://example.com/checkout",
        "navigation_goal": "Check the terms checkbox",
    },
    "wait": {
        "block_type": "wait",
        "label": "wait_for_processing",
        "wait_sec": 30,
    },
    "terminate": {
        "block_type": "terminate",
        "label": "stop_account_not_found",
        "reason": "No account matches {{ account_number }}",
        "error_code": "ACCOUNT_NOT_FOUND",
    },
    "text_prompt": {
        "block_type": "text_prompt",
        "label": "summarize_results",
        "prompt": "Summarize {{ raw_results }} into a short customer-facing update",
        "parameter_keys": ["raw_results"],
        "json_schema": {
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
            },
        },
    },
    "code": {
        "block_type": "code",
        "label": "collect_post_titles",
        "prompt": "Open the news page and collect the top post titles",
        "code": (
            'await page.goto("https://example.com/news")\n'
            'titles = await page.locator("h2.title").all_text_contents()\n'
            'return {"titles": titles}'
        ),
    },
    "goto_url": {
        "block_type": "goto_url",
        "label": "open_cart",
        "url": "https://example.com/cart",
    },
    "workflow_trigger": {
        "block_type": "workflow_trigger",
        "label": "trigger_sub_workflow",
        "workflow_permanent_id": "wpid_xxx",
        "payload": {"url": "{{ some_parameter }}"},
        "wait_for_completion": True,
    },
    "pdf_fill": {
        "block_type": "pdf_fill",
        "label": "fill_application_pdf",
        "file_url": "{{ source_pdf_output }}",
        "prompt": "Fill the application using the applicant payload.",
        "payload": "{{ applicant | json }}",
        "parameter_keys": ["source_pdf_output", "applicant"],
    },
    "split_pdf": {
        "block_type": "split_pdf",
        "label": "split_combined_pdf",
        "file_url": "{{ source_pdf_output }}",
        "prompt": "Split this combined PDF into one file per document; name each by document type.",
        "parameter_keys": ["source_pdf_output"],
    },
    "human_interaction": {
        "block_type": "human_interaction",
        "label": "approve_order",
        "timeout_seconds": 3600,
        "recipients": ["ops@example.com"],
        "subject": "Approval needed before the order is submitted",
        "body": "A workflow run is paused and needs someone to approve the order before it is submitted.",
        "instructions": "Review the order total and line items, then approve to submit or reject to cancel the run.",
        "positive_descriptor": "Approve order",
        "negative_descriptor": "Cancel",
    },
    "google_sheets_read": {
        "block_type": "google_sheets_read",
        "label": "read_sheet_data",
        "spreadsheet_url": "https://docs.google.com/spreadsheets/d/SPREADSHEET_ID/edit",
        "sheet_name": "Sheet1",
        "range": "A1:D100",
        "credential_id": "{{ google_credential_id }}",
        "has_header_row": True,
    },
    "email_inbox": {
        "block_type": "email_inbox",
        "label": "find_invoice_email",
        "email_client": "gmail",
        "credential_id": "{{ gmail_credential_id }}",
        "folder": "INBOX",
        "prompt": "Find invoice approval emails that need a reply.",
    },
    "google_sheets_write": {
        "block_type": "google_sheets_write",
        "label": "write_sheet_data",
        "spreadsheet_url": "https://docs.google.com/spreadsheets/d/SPREADSHEET_ID/edit",
        "sheet_name": "Sheet1",
        "range": "A1",
        "credential_id": "{{ google_credential_id }}",
        "write_mode": "append",
        "values": "[[{{ extract_metric.output.metric | tojson }}]]",
    },
    "web_search": {
        "block_type": "web_search",
        "label": "find_annual_report",
        "query": "site:example.com annual report {{ fiscal_year }}",
        "provider": "auto",
        "num_results": 5,
        "parameter_keys": ["fiscal_year"],
    },
    "agent_step": {
        "block_type": "agent_step",
        "label": "find_support_contact",
        "prompt": "Find the support email address of {{ vendor_name }} and return it",
        "data_schema": {
            "type": "object",
            "properties": {"support_email": {"type": "string"}},
            "required": ["support_email"],
        },
        "tools": ["web_search", "page_goto", "page_extract"],
        "max_turns": 15,
        "parameter_keys": ["vendor_name"],
    },
    "integration_action": {
        "block_type": "integration_action",
        "label": "read_orders_sheet",
        "integration_id": "google_sheets",
        "action_id": "read_rows",
        "connection_id": "{{ google_connection_id }}",
        "inputs": {
            "spreadsheet_url": "https://docs.google.com/spreadsheets/d/SPREADSHEET_ID/edit",
            "sheet_name": "Orders",
            "range": "A1:D100",
            "has_header_row": True,
        },
    },
    "powerbi_query": {
        "block_type": "powerbi_query",
        "label": "query_sales_dataset",
        "connection_id": "CONNECTION_ID",
        "dataset_id": "{{ dataset_id }}",
        "query": "EVALUATE TOPN(100, 'Sales')",
        "max_rows": 100,
        "parameter_keys": ["dataset_id"],
    },
}

# ---------------------------------------------------------------------------
# Knowledge base parsing (lazy, cached)
# ---------------------------------------------------------------------------

_KB_PATH = Path(__file__).resolve().parents[2] / "forge" / "prompts" / "skyvern" / "workflow_knowledge_base.txt"

_HEADER_RE = re.compile(r"^\*\*\s+(.+?)\s+\((\w+)\)\s+\*\*$")

# Retired topic ids that still resolve, so a client or prompt that names one keeps working.
WORKFLOW_KNOWLEDGE_TOPIC_ALIASES = {
    "task_block_task_not_available_in_workflow_copilot": "task_block_task_not_available_in_ember",
}

WORKFLOW_KNOWLEDGE_TOPIC_HEADERS: dict[str, str] = {
    "workflow_structure_overview": "** WORKFLOW STRUCTURE OVERVIEW **",
    "workflow_parameters": "** WORKFLOW PARAMETERS **",
    "common_block_fields": "** COMMON BLOCK FIELDS **",
    "choosing_a_block": "** CHOOSING A BLOCK (use the most specific block that fits the step) **",
    "navigation_block": "** NAVIGATION BLOCK (navigation) **",
    "url_block": "** URL BLOCK (goto_url) **",
    "action_block": "** ACTION BLOCK (action) **",
    "task_block_task_not_available_in_ember": "** TASK BLOCK (task) — NOT AVAILABLE IN EMBER **",
    "task_v2_block_task_v2_deprecated": "** TASK V2 BLOCK (task_v2) — DEPRECATED **",
    "for_loop_block": "** FOR LOOP BLOCK (for_loop) **",
    "while_loop_block": "** WHILE LOOP BLOCK (while_loop) **",
    "conditional_block": "** CONDITIONAL BLOCK (conditional) **",
    "login_block": "** LOGIN BLOCK (login) **",
    "validation_block": "** VALIDATION BLOCK (validation) **",
    "wait_block": "** WAIT BLOCK (wait) **",
    "extraction_block": "** EXTRACTION BLOCK (extraction) **",
    "file_download_block": "** FILE DOWNLOAD BLOCK (file_download) **",
    "cloud_storage_block": "** CLOUD STORAGE BLOCK (file_upload) **",
    "file_parser_block": "** FILE PARSER BLOCK (file_url_parser) **",
    "send_email_block": "** SEND EMAIL BLOCK (send_email) **",
    "human_interaction_block": "** HUMAN INTERACTION BLOCK (human_interaction) **",
    "captcha_solver": "** CAPTCHA SOLVER (captcha_solver) **",
    "proxy_location": "** PROXY LOCATION AND BROWSER PROFILE (proxy_location) **",
    "text_prompt_block": "** TEXT PROMPT BLOCK (text_prompt) **",
    "http_request_block": "** HTTP REQUEST BLOCK (http_request) **",
    "google_sheets_write_block": "** GOOGLE SHEETS WRITE BLOCK (google_sheets_write) **",
    "agent_step_block": "** AGENT STEP BLOCK (agent_step) **",
    "web_search_block": "** WEB SEARCH BLOCK (web_search) **",
    "terminate_block": "** TERMINATE BLOCK (terminate) **",
    "data_export_block": "** DATA EXPORT BLOCK (data_export) **",
    "integration_action_block": "** INTEGRATION ACTION BLOCK (integration_action) **",
    "powerbi_query_block": "** POWER BI QUERY BLOCK (powerbi_query) **",
    "parameter_templating": "** PARAMETER TEMPLATING **",
    "error_handling_and_retries": "** ERROR HANDLING AND RETRIES **",
    "workflow_execution_flow": "** WORKFLOW EXECUTION FLOW **",
    "notes_between_blocks": "** NOTES BETWEEN BLOCKS **",
    "best_practices": "** BEST PRACTICES **",
    "common_patterns": "** COMMON PATTERNS **",
    "validation_rules": "** VALIDATION RULES **",
    "complete_workflow_example": "** COMPLETE WORKFLOW EXAMPLE **",
}

_kb_cache: dict[str, dict[str, Any]] | None = None
_knowledge_topic_cache: dict[str, dict[str, str]] | None = None

CODE_BLOCK_RUNTIME_TOPIC = "code_block_runtime"
NOTES_KNOWLEDGE_TOPIC = "notes_between_blocks"
AGENT_STEP_KNOWLEDGE_TOPIC = "agent_step_block"
POWERBI_QUERY_KNOWLEDGE_TOPIC = "powerbi_query_block"


def unavailable_knowledge_topics() -> frozenset[str]:
    """Topics about a block that skyvern_block_schema also hides until its integration is live."""
    return frozenset() if _powerbi_queries_available() else frozenset({POWERBI_QUERY_KNOWLEDGE_TOPIC})


def _code_block_runtime_topic() -> dict[str, str]:
    """Render the names a CodeBlock may use from the executor's own namespace declaration."""
    # Keep workflow model imports deferred for the lightweight-install import contract.
    from skyvern.forge.sdk.workflow.models.block import CodeBlock  # noqa: PLC0415
    from skyvern.forge.sdk.workflow.models.code_block_recorder import (  # noqa: PLC0415
        _LOCATOR_ACTION_MAP,
        _LOCATOR_FACTORY_METHODS,
        _PAGE_ACTION_MAP,
    )

    def on_page(name: str) -> bool:
        # The secure runner refuses page.set_input_files; only the locator form is supported.
        return hasattr(Page, name) and name != "set_input_files"

    factories = sorted({"locator", *_LOCATOR_FACTORY_METHODS})
    locator_actions = sorted(_LOCATOR_ACTION_MAP)
    safe_vars = CodeBlock.build_safe_vars()
    builtin_names = sorted(name for name in safe_vars["__builtins__"] if not name.startswith("__"))
    shims = {name: sorted(vars(value)) for name, value in safe_vars.items() if isinstance(value, SimpleNamespace)}
    helpers = sorted(name for name in safe_vars if not name.startswith("__") and name not in shims)
    lines = [
        "Names a code block's Python may use. The runtime binds everything listed here. The only importable "
        "modules are the shims below; `import re` binds the shim, and any other import is rejected.",
        "",
        "Builtins: " + ", ".join(builtin_names),
        "",
        "Module shims (only the listed attributes exist, e.g. datetime.datetime.now(), not datetime.now()):",
        *(f"- {name}: {', '.join(attrs)}" for name, attrs in sorted(shims.items())),
        "",
        "Helpers: page, " + ", ".join(helpers),
        "",
        "Page: `page` is a Playwright async Page.",
        "Locator factories build a selector and make no browser call. On page or a locator: "
        + ", ".join(name for name in factories if on_page(name))
        + "; on a locator only: "
        + ", ".join(name for name in factories if not on_page(name)),
        "`await page.evaluate(js, arg=None)` runs JavaScript in the page and returns a JSON-serializable result; "
        "one call can read many elements.",
        "Recorded as timeline actions, each with a screenshot: "
        + ", ".join([*(f"page.{name}" for name in sorted(_PAGE_ACTION_MAP)), "page.keyboard.press"])
        + "; on page or a locator: "
        + ", ".join(name for name in locator_actions if on_page(name))
        + "; on a locator only: "
        + ", ".join(name for name in locator_actions if not on_page(name)),
        "Read methods such as inner_text, get_attribute, count, is_visible and wait_for run without a recorded action.",
        "",
        "For a date in a template field use {{current_date}}; inside code use datetime.date.today() "
        "or datetime.datetime.now(datetime.UTC).",
    ]
    return {"topic": CODE_BLOCK_RUNTIME_TOPIC, "title": "CODE BLOCK RUNTIME", "content": "\n".join(lines)}


def _parse_knowledge_topics() -> dict[str, dict[str, str]]:
    """Index the knowledge document by its authored top-level sections."""
    global _knowledge_topic_cache
    if _knowledge_topic_cache is not None:
        return _knowledge_topic_cache

    try:
        text = _KB_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        LOG.warning("workflow_knowledge_base_not_found", path=str(_KB_PATH))
        _knowledge_topic_cache = {}
        return _knowledge_topic_cache

    topics: dict[str, dict[str, str]] = {}
    header_to_topic = {header: topic for topic, header in WORKFLOW_KNOWLEDGE_TOPIC_HEADERS.items()}
    current_topic: str | None = None
    current_lines: list[str] = []

    def store_current() -> None:
        if current_topic is None:
            return
        header = WORKFLOW_KNOWLEDGE_TOPIC_HEADERS[current_topic]
        topics[current_topic] = {
            "topic": current_topic,
            "title": header.removeprefix("** ").removesuffix(" **"),
            "content": "\n".join(current_lines).strip(),
        }

    for line in text.splitlines():
        next_topic = header_to_topic.get(line.strip())
        if next_topic is not None:
            store_current()
            current_topic = next_topic
            current_lines = [line]
        elif current_topic is not None:
            current_lines.append(line)
    store_current()

    missing_topics = set(WORKFLOW_KNOWLEDGE_TOPIC_HEADERS).difference(topics)
    if missing_topics:
        LOG.error("workflow_knowledge_topics_missing", topics=sorted(missing_topics), path=str(_KB_PATH))
        topics = {}

    _knowledge_topic_cache = topics
    return topics


def _parse_knowledge_base() -> dict[str, dict[str, Any]]:
    """Parse the knowledge base file into per-block-type sections.

    Returns a dict mapping block_type string -> {description, use_cases, raw_section}.
    Results are cached in the module-level ``_kb_cache`` variable.
    """
    global _kb_cache
    if _kb_cache is not None:
        return _kb_cache

    result: dict[str, dict[str, Any]] = {}

    try:
        text = _KB_PATH.read_text(encoding="utf-8")
    except FileNotFoundError:
        LOG.warning("workflow_knowledge_base_not_found", path=str(_KB_PATH))
        _kb_cache = result
        return result

    sections: list[tuple[str, str]] = []
    current_block_type: str | None = None
    current_lines: list[str] = []

    for line in text.splitlines():
        match = _HEADER_RE.match(line.strip())
        if match:
            if current_block_type is not None:
                sections.append((current_block_type, "\n".join(current_lines)))
            current_block_type = match.group(2).lower()
            current_lines = []
        elif current_block_type is not None:
            current_lines.append(line)

    if current_block_type is not None:
        sections.append((current_block_type, "\n".join(current_lines)))

    for block_type, raw in sections:
        description_lines: list[str] = []
        use_cases: list[str] = []
        in_use_cases = False
        in_purpose = False

        for line in raw.splitlines():
            stripped = line.strip()

            if stripped.startswith("Purpose:"):
                in_purpose = True
                in_use_cases = False
                desc = stripped[len("Purpose:") :].strip()
                if desc:
                    description_lines.append(desc)
                continue

            if stripped == "Use Cases:":
                in_use_cases = True
                in_purpose = False
                continue

            # Any other header-like line ends the current section
            if stripped and stripped.endswith(":") and not stripped.startswith("- "):
                in_use_cases = False
                in_purpose = False
                continue

            if in_purpose and stripped:
                description_lines.append(stripped)

            if in_use_cases and stripped.startswith("- "):
                use_cases.append(stripped[2:].strip())

        result[block_type] = {
            "description": " ".join(description_lines) if description_lines else None,
            "use_cases": use_cases if use_cases else None,
        }

    _kb_cache = result
    return result


# ---------------------------------------------------------------------------
# Tool
# ---------------------------------------------------------------------------


async def skyvern_workflow_knowledge(
    topics: Annotated[
        list[str] | None,
        Field(
            description=(
                "Knowledge topic IDs to retrieve. Omit to list every topic. Common IDs include "
                "workflow_parameters, parameter_templating, workflow_execution_flow, choosing_a_block, "
                "common_patterns, best_practices, captcha_solver, proxy_location, and code_block_runtime "
                "(the builtins, module shims, helpers, and page object a code block's Python may use, "
                "including which page calls are recorded as actions)."
            )
        ),
    ] = None,
) -> dict[str, Any]:
    """Read authoritative Skyvern workflow concepts and authoring guidance.

    Use this before answering questions about workflow structure, parameters, execution,
    authoring patterns, or block selection. Omit topics to discover every available topic ID.
    For exact fields of a specific block type, use skyvern_block_schema instead.
    """

    action = "skyvern_workflow_knowledge"
    knowledge = {
        topic: section for topic, section in _parse_knowledge_topics().items() if topic != NOTES_KNOWLEDGE_TOPIC
    }
    if not knowledge:
        return make_result(
            action,
            ok=False,
            error=make_error(
                ErrorCode.SDK_ERROR,
                "Workflow knowledge is unavailable.",
                "Use get_block_schema for exact block fields and retry workflow knowledge later.",
            ),
        )
    knowledge = {**knowledge, CODE_BLOCK_RUNTIME_TOPIC: _code_block_runtime_topic()}
    if not await _agent_step_enabled():
        knowledge.pop(AGENT_STEP_KNOWLEDGE_TOPIC)
    for topic in unavailable_knowledge_topics():
        knowledge.pop(topic)
    catalog = list(knowledge)

    if topics is None:
        return make_result(action, data={"topics": catalog, "count": len(catalog)})

    if not topics:
        return make_result(
            action,
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                "At least one workflow knowledge topic is required.",
                "Omit topics to list the available catalog.",
            ),
        )

    requested = list(dict.fromkeys(topic.strip().lower() for topic in topics))
    unknown = [topic for topic in requested if WORKFLOW_KNOWLEDGE_TOPIC_ALIASES.get(topic, topic) not in knowledge]
    if unknown:
        return make_result(
            action,
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                f"Unknown workflow knowledge topic(s): {', '.join(unknown)}",
                f"Available topics: {', '.join(catalog)}",
            ),
        )

    return make_result(
        action,
        data={
            "sections": {topic: knowledge[WORKFLOW_KNOWLEDGE_TOPIC_ALIASES.get(topic, topic)] for topic in requested}
        },
    )


async def skyvern_block_schema(
    block_type: Annotated[
        str | None,
        Field(
            description="Block type to get schema for (e.g., 'navigation', 'extraction', 'for_loop'). Omit to list all available types."
        ),
    ] = None,
) -> dict[str, Any]:
    """Get the schema for a workflow block type, or list all available types if block_type is omitted.

    Accepts ONLY a block_type string (e.g. 'navigation'); it does NOT accept a block definition or a
    format argument. To check a full block definition you have authored, use skyvern_block_validate
    (block_json=...) instead."""

    action = "skyvern_block_schema"

    if block_type is None:
        block_types = await _available_block_summaries()
        return make_result(
            action,
            data={
                "block_types": block_types,
                "count": len(block_types),
                "hint": "Call skyvern_block_schema(block_type='navigation') for the full schema of a specific type",
            },
        )

    normalized = block_type.strip().lower()

    task_redirect = normalized in ("task", "task_v2")
    if task_redirect:
        normalized = "navigation"

    if normalized == BlockType.POWERBI_QUERY.value and not _powerbi_queries_available():
        return make_result(
            action,
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                "Power BI queries are not currently available.",
                f"Available types: {', '.join(sorted(await _available_block_summaries()))}.",
            ),
        )

    if normalized == BlockType.AGENT_STEP.value and not await _agent_step_enabled():
        return make_result(
            action,
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                AGENT_STEP_NOT_ENABLED_MESSAGE,
                f"Available types: {', '.join(sorted(await _available_block_summaries()))}.",
            ),
        )

    cls = BLOCK_TYPE_MAP.get(normalized)
    if cls is None:
        return make_result(
            action,
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                f"Unknown block type: {block_type!r}",
                f"Available types: {', '.join(sorted(await _available_block_summaries()))}."
                " Note: 'task' is also accepted (deprecated alias for 'navigation')",
            ),
        )

    kb = _parse_knowledge_base()
    kb_entry = kb.get(normalized, {})

    warnings = (
        [
            f"'{block_type}' is deprecated. Showing 'navigation' schema instead. Use 'navigation' for actions (requires navigation_goal) and 'extraction' for data extraction (requires data_extraction_goal + data_schema)."
        ]
        if task_redirect
        else []
    )

    # WaitBlockYAML keeps its 0 default so saved definitions still parse.
    schema = _without_internal_properties(cls.model_json_schema())
    example = BLOCK_EXAMPLES.get(normalized)
    if example is not None and normalized == BlockType.WAIT.value:
        require_wait_sec_range(schema)
        example = {**example, "wait_sec": min(example["wait_sec"], wait_sec_range()[1])}
    nested_wait_schema = schema.get("$defs", {}).get(WaitBlockYAML.__name__)
    if nested_wait_schema is not None:
        require_wait_sec_range(nested_wait_schema)

    return make_result(
        action,
        data={
            "block_type": normalized,
            "summary": BLOCK_SUMMARIES.get(normalized, ""),
            "description": kb_entry.get("description"),
            "use_cases": kb_entry.get("use_cases"),
            "schema": schema,
            "example": example,
        },
        warnings=warnings,
    )


def _without_internal_properties(value: Any) -> Any:
    """Drop ``x-internal`` properties anywhere in a JSON schema, as the public OpenAPI doc does."""
    if isinstance(value, dict):
        properties = value.get("properties")
        internal = (
            {name for name, prop in properties.items() if isinstance(prop, dict) and prop.get("x-internal")}
            if isinstance(properties, dict)
            else set()
        )
        cleaned = {key: _without_internal_properties(child) for key, child in value.items() if key != "properties"}
        if isinstance(properties, dict):
            cleaned["properties"] = {
                name: _without_internal_properties(prop) for name, prop in properties.items() if name not in internal
            }
        if internal and isinstance(cleaned.get("required"), list):
            cleaned["required"] = [name for name in cleaned["required"] if name not in internal]
        return cleaned
    if isinstance(value, list):
        return [_without_internal_properties(child) for child in value]
    return value


# ---------------------------------------------------------------------------
# Block validation adapter (lazy)
# ---------------------------------------------------------------------------

# BLOCK_YAML_TYPES is a large Union of ~23 block models; mypy/pyright cannot resolve it as a TypeAdapter generic argument
_block_adapter: TypeAdapter[BLOCK_YAML_TYPES] | None = None  # type: ignore[type-arg]


def _get_block_adapter() -> TypeAdapter[BLOCK_YAML_TYPES]:  # type: ignore[type-arg]
    global _block_adapter
    if _block_adapter is None:
        _block_adapter = TypeAdapter(BLOCK_YAML_TYPES)
    return _block_adapter


# ---------------------------------------------------------------------------
# Validate tool
# ---------------------------------------------------------------------------


async def skyvern_block_validate(
    block_json: Annotated[
        str,
        Field(description="JSON string of a single block definition to validate"),
    ],
) -> dict[str, Any]:
    """Validate a single workflow block definition (pass it as a JSON string in block_json) before using
    it in skyvern_workflow_create. Returns field-level errors. To look up the schema or fields for a
    block type first, use skyvern_block_schema(block_type=...)."""
    action = "skyvern_block_validate"

    try:
        raw = json.loads(block_json)
    except (json.JSONDecodeError, TypeError) as exc:
        return make_result(
            action,
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                f"Invalid JSON: {exc}",
                "Provide a valid JSON string representing a block definition",
            ),
        )

    if not isinstance(raw, dict):
        return make_result(
            action,
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                f"Expected a JSON object, got {type(raw).__name__}",
                "Provide a JSON object with at least block_type and label fields",
            ),
        )

    if not _powerbi_queries_available() and _contains_block_type(raw, BlockType.POWERBI_QUERY.value):
        return make_result(
            action,
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                "Power BI queries are not currently available.",
                "Use a currently available block type from skyvern_block_schema.",
            ),
        )

    if _contains_block_type(raw, BlockType.AGENT_STEP.value) and not await _agent_step_enabled():
        return make_result(
            action,
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                AGENT_STEP_NOT_ENABLED_MESSAGE,
                "Use a currently available block type from skyvern_block_schema.",
            ),
        )

    adapter = _get_block_adapter()
    try:
        block = adapter.validate_python(raw)
        bad_wait = _out_of_range_wait(block)
        if bad_wait is not None:
            lo, hi = wait_sec_range()
            return make_result(
                action,
                ok=False,
                error=make_error(
                    ErrorCode.INVALID_INPUT,
                    str(InvalidWaitBlockTime(bad_wait.label, bad_wait.wait_sec, hi)),
                    f"Set wait_sec to a whole number of seconds from {lo} to {hi}.",
                ),
            )
        warnings = []
        if block.block_type in ("task", "task_v2"):
            warnings.append(
                f"'{block.block_type}' block type is deprecated. Use 'navigation' for actions and 'extraction' for data extraction."
            )
        if raw.get("block_type") == "code" and "prompt" not in raw:
            warnings.append(
                "Code block omits 'prompt'. Workflow create, or workflow update when adding this code block under a "
                'new label, will inject the missing default `prompt: ""`; existing code block labels are not migrated.'
            )
        return make_result(
            action,
            data={
                "valid": True,
                "block_type": block.block_type,
                "label": block.label,
                "field_count": len([f for f in block.model_fields_set if f != "block_type"]),
            },
            warnings=warnings,
        )
    except ValidationError as exc:
        errors = []
        for err in exc.errors():
            loc = " → ".join(str(p) for p in err["loc"]) if err["loc"] else "(root)"
            errors.append(f"{loc}: {err['msg']}")
        return make_result(
            action,
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                f"Block validation failed ({len(exc.errors())} error{'s' if len(exc.errors()) != 1 else ''}): "
                + "; ".join(errors[:5]),
                "Fix the fields listed above. Call skyvern_block_schema(block_type='navigation') to see the correct schema. Use 'navigation' for actions and 'extraction' for data extraction — do NOT use the deprecated 'task' type.",
            ),
        )

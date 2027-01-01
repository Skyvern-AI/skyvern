from __future__ import annotations

import asyncio
import copy
import json
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, get_args

import structlog
import yaml
from fastapi import HTTPException
from pydantic import JsonValue, ValidationError, validate_call

from skyvern.cli.core.client import reset_api_key_override, set_api_key_override
from skyvern.cli.core.guards import VALID_WAIT_UNTIL
from skyvern.cli.core.js_dispatch import outer_cap_seconds
from skyvern.cli.mcp_tools._element_state import DEFAULT_ACTION_TIMEOUT_MS, DEFAULT_DIRECT_ACTION_TIMEOUT_MS
from skyvern.cli.mcp_tools.blocks import (
    AGENT_STEP_KNOWLEDGE_TOPIC,
    BLOCK_EXAMPLES,
    CODE_BLOCK_RUNTIME_TOPIC,
    NOTES_KNOWLEDGE_TOPIC,
    WORKFLOW_KNOWLEDGE_TOPIC_ALIASES,
    WORKFLOW_KNOWLEDGE_TOPIC_HEADERS,
    _parse_knowledge_topics,
    unavailable_knowledge_topics,
)
from skyvern.cli.mcp_tools.schedule import (
    schedule_writes_override,
    skyvern_schedule_cancel,
    skyvern_schedule_create,
    skyvern_schedule_disable,
    skyvern_schedule_enable,
    skyvern_schedule_update,
)
from skyvern.config import settings
from skyvern.constants import MAX_PDF_SECTIONED_TEXT_CHARS, MAX_PDF_SECTIONS, MAX_PDF_TEXT_CHARS
from skyvern.forge import app
from skyvern.forge.sdk.ember.agent_context import ScoutedDragDestination, ScoutedInteraction, ScoutedSelectorCandidate
from skyvern.forge.sdk.ember.block_type_aliases import normalize_ember_block_type_alias
from skyvern.forge.sdk.ember.composition_browser_expressions import scout_control_state_expression
from skyvern.forge.sdk.ember.config import (
    AuthoringCapability,
    BlockAuthoringPolicy,
    authoring_capability_from_policy,
)
from skyvern.forge.sdk.ember.context import (
    USER_FACING_REASON_PARAM,
    USER_FACING_REASON_SCHEMA,
    EmberContext,
    advertises,
    ember_sees_notes,
)
from skyvern.forge.sdk.ember.credential_resolution import is_resolved_page_url
from skyvern.forge.sdk.ember.enforcement import (
    requested_output_paths_for_derivation,
)
from skyvern.forge.sdk.ember.mcp_adapter import (
    BROWSER_TARGET_PARAM,
    BROWSER_TARGET_PARAM_NAME,
    POST_HOOK_HELD_PAGE_FACTS,
    PreHook,
    SchemaOverlay,
    reported_source_url,
    scrub_model_facing_tool_result,
    stamp_page_facts,
)
from skyvern.forge.sdk.ember.output_extraction_plan import (
    requested_output_designation_capability,
    unbound_candidate_relations,
)
from skyvern.forge.sdk.ember.output_utils import (
    mark_mcp_result_untrusted_for_llm,
    sanitize_tool_result_for_llm,
)
from skyvern.forge.sdk.ember.page_identity import safe_page_origin
from skyvern.forge.sdk.ember.request_policy import (
    CREDENTIAL_BINDING_FACTS,
    RequestPolicy,
    credential_binding,
    resolve_credential_for_live_page,
)
from skyvern.forge.sdk.ember.request_slots import is_canonical_request_slot_path
from skyvern.forge.sdk.ember.result_evidence import COMPOSITION_INSPECTION_TOOL_NAME, EVALUATE_TOOL_NAME
from skyvern.forge.sdk.ember.runtime import (
    AgentContext,
    browser_valid_tab_count,
    current_demonstrated_action,
    live_working_page,
    mcp_to_ember,
    tab_switch_refusal,
)
from skyvern.forge.sdk.ember.screenshot_utils import viewport_visible_effect
from skyvern.forge.sdk.ember.secret_scrub import (
    registered_scrub_values,
    scrub_secrets_from_structure,
    scrub_secrets_from_text,
)
from skyvern.forge.sdk.services.request_principal import enforce_principal_role, get_request_principal
from skyvern.forge.sdk.workflow.block_notes import CARRIED_FIELDS, remove_note_fields
from skyvern.forge.sdk.workflow.models.agent_step_tools import CONNECTED_ACCOUNT_ARGUMENTS, tool_descriptions
from skyvern.forge.sdk.workflow.models.block import (
    CLEAR_BROWSER_DATA_HELPER_CONTRACT,
    OPEN_PAGE_HELPER_CONTRACT,
    open_page_cap_reached,
)
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunStatus
from skyvern.forge.sdk.workflow.reached_download_target import download_claim_helper_contract
from skyvern.forge.sdk.workflow.schedules import MIN_SCHEDULE_INTERVAL_SECONDS
from skyvern.forge.sdk.workflow.web_search import WEB_SEARCH_HELPER_CONTRACT
from skyvern.forge.sdk.workflow.web_search_client import (
    KnowledgeGraph,
    LocalResult,
    SearchProvider,
    SearchResponse,
    SearchResult,
    ShoppingResult,
)
from skyvern.schemas.workflows import (
    AGENT_STEP_BLOCK_SUMMARY,
    BLOCK_IMAGE_FIELDS,
    AgentStepBlockYAML,
    TaskBlockYAML,
)
from skyvern.utils.raw_secret_redaction import redact_raw_secrets_for_prompt
from skyvern.utils.secret_headers import SECRET_HEADER_MASK
from skyvern.utils.secret_redaction import redact_credential_shapes_from_bytes
from skyvern.webeye.dialog_handler import DIALOG_POLICY_HELPER_CONTRACT

from ._shared import (
    _DISCOVERY_PER_CALL_TIMEOUT_SECONDS,
    _composition_get_structured_evidence,
    _fallback_page_info,
    attribute_navigation_failure,
)
from .banned_blocks import (
    _AGENT_FAMILY_BLOCK_TYPES,
    _CODE_ONLY_TARGET_EVIDENCE_KEYS,
    _TASK_V3_ENGINE,
    AGENT_FAMILY_BLOCK_SUMMARIES,
    AUTHORING_FAMILY_GUIDANCE,
    CODE_BLOCK_SUMMARY,
    _authoring_violation_reject_message,
    _banned_block_types_for_capability,
    _block_authoring_violations,
    _code_only_browser_schema_guidance,
    _code_only_browser_unavailable_summary,
    _ember_authoring_capability,
    _ember_banned_block_alternatives,
    _ember_banned_block_types,
    _ember_block_policy,
    _record_code_native_pending_capability,
    _render_block_policy_detail,
    workflow_run_names,
)
from .credentials import (
    _agents_by_credential_id,
    _credential_run_approval_error,
    _extract_credential_ids_from_tool_value,
    choose_saved_credentials,
    org_credentials_for_turn,
    run_credential_gate,
)
from .page_observation import (
    _record_composition_page_observation,
    _resolve_url_title,
)
from .scouting import (
    _SCOUT_RESULT_CHAR_CAP,
    _arm_scout_challenge_listener,
    _arm_scout_download_listener,
    _arm_scout_popup_listener,
    _attach_evaluate_page_facts,
    _attach_scout_observation_step,
    _attach_scout_page_summary,
    _capture_post_interaction_screenshot,
    _capture_scout_pre_action,
    _capture_scout_source_url,
    _clear_pending_browser_interaction_observation,
    _clear_pending_scout_selector_facts,
    _close_scout_challenge_baseline,
    _consume_scout_source_url,
    _mark_pending_browser_interaction_observation,
    _maybe_attach_observed_challenge,
    _maybe_attach_observed_download_target,
    _maybe_attach_observed_render_target,
    _page_evidence_location_fingerprint,
    _page_evidence_names_obstruction,
    _prenav_ambiguity_for_selector,
    _prenav_role_name_for_selector,
    _record_scout_trajectory_fact,
    _record_scouted_interaction,
    _register_scout_interaction_observation,
    _release_scout_challenge_listeners,
    _resolve_scout_role_name,
    _scout_act_observe_page_evidence,
    _scout_session_download_names,
    _shed_scout_page_summary_section,
    _start_scout_challenge_settle,
    _take_viewport_frame,
    read_page_state_on_page,
    record_signed_out_page_observation,
)
from .workflow_update import proposal_is_displayable

LOG = structlog.get_logger()


async def _tab_new_pre_hook(
    _params: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any] | None:
    open_tabs = await browser_valid_tab_count(ctx)
    if open_tabs is not None and open_page_cap_reached(open_tabs):
        return {
            "ok": False,
            "error": (
                f"{open_tabs} tabs are open; the browser's limit is {settings.BROWSER_MAX_PAGES_NUMBER}. "
                "Close a tab with skyvern_tab_close first."
            ),
        }
    return None


async def _tab_switch_pre_hook(
    params: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any] | None:
    # A demonstrated switch is a recorded fact; the live tab list may have changed since.
    if current_demonstrated_action() is not None:
        return None
    raw_index = params.get("index")
    index: int | None = None
    if isinstance(raw_index, int):
        index = raw_index
    elif isinstance(raw_index, str) and raw_index.isdigit():
        index = int(raw_index)
    raw_tab_id = params.get("tab_id")
    error = await tab_switch_refusal(ctx, tab_id=raw_tab_id if isinstance(raw_tab_id, str) else None, index=index)
    return {"ok": False, "error": error} if error else None


def _selector_from_tool_data(data: dict[str, Any], *, prefer_resolved_when_empty: bool = False) -> str:
    raw_selector = data.get("selector")
    selector = raw_selector if isinstance(raw_selector, str) else ""
    if prefer_resolved_when_empty and not selector.strip():
        resolved_selector = data.get("resolved_selector")
        selector = resolved_selector if isinstance(resolved_selector, str) else ""
    return selector.strip()


def _selector_candidates_from_tool_data(data: dict[str, Any]) -> list[ScoutedSelectorCandidate]:
    """Return every selector identity the browser tool produced, without choosing among them."""
    candidates: list[ScoutedSelectorCandidate] = []
    raw_candidates = data.get("selector_candidates")
    if isinstance(raw_candidates, list):
        for raw_candidate in raw_candidates:
            if not isinstance(raw_candidate, dict):
                continue
            selector = str(raw_candidate.get("selector") or "").strip()
            source = str(raw_candidate.get("source") or "browser").strip()
            raw_count = raw_candidate.get("match_count")
            match_count = (
                raw_count if isinstance(raw_count, int) and not isinstance(raw_count, bool) and raw_count >= 0 else None
            )
            if selector and not any(candidate["selector"] == selector for candidate in candidates):
                candidates.append({"selector": selector, "source": source, "match_count": match_count})
    for key, source in (("selector", "requested"), ("resolved_selector", "resolved")):
        value = data.get(key)
        if not isinstance(value, str) or not value.strip():
            continue
        selector = value.strip()
        if any(candidate["selector"] == selector for candidate in candidates):
            continue
        candidates.append({"selector": selector, "source": source, "match_count": None})
    return candidates


def _merge_selector_candidates(
    observed: list[ScoutedSelectorCandidate], pending: list[ScoutedSelectorCandidate] | None
) -> list[ScoutedSelectorCandidate]:
    merged = list(pending or [])
    for candidate in observed:
        existing = next((item for item in merged if item["selector"] == candidate["selector"]), None)
        if existing is None:
            merged.append(candidate)
        elif existing["match_count"] is None and candidate["match_count"] is not None:
            existing["match_count"] = candidate["match_count"]
    return merged


def _effective_target_text(selector: str, role: str = "", accessible_name: str = "") -> str:
    label = accessible_name.strip() if isinstance(accessible_name, str) else ""
    role_text = role.strip() if isinstance(role, str) else ""
    if label and role_text:
        return f"{role_text} {label}"
    return label or selector


def _failed_click_attempted_control(
    *,
    selector: str,
    selector_candidates: list[ScoutedSelectorCandidate] | None,
    selector_match_count: int | None,
    role: str,
    accessible_name: str,
    role_name_match_count: int | None,
    ambiguous: bool,
) -> dict[str, Any]:
    control: dict[str, Any] = {
        "selector": selector,
        "effective_target": _effective_target_text(selector, role, accessible_name),
    }
    if selector_candidates:
        control["selector_candidates"] = selector_candidates
    if selector_match_count is not None:
        control["selector_match_count"] = selector_match_count
    if role:
        control["role"] = role
    if accessible_name:
        control["accessible_name"] = accessible_name
    if role_name_match_count is not None:
        control["role_name_match_count"] = role_name_match_count
    if ambiguous:
        control["ambiguous"] = True
    return control


_FAILED_CLICK_ENRICHMENT_TEXT_MAX_CHARS = 160
_FAILED_CLICK_TRUNCATION_SUFFIX = "... [truncated]"


def _bound_failed_click_result(ctx: AgentContext, result: dict[str, Any]) -> None:
    """Bound the complete model-visible failure while retaining typed control/error facts."""

    scrubbed = scrub_model_facing_tool_result(ctx, result)
    if isinstance(scrubbed, dict) and scrubbed is not result:
        result.clear()
        result.update(scrubbed)

    def model_visible_size() -> int:
        sanitized = sanitize_tool_result_for_llm("click", result)
        return len(json.dumps(mark_mcp_result_untrusted_for_llm(sanitized)))

    def bound_enrichment_text(
        container: dict[str, Any],
        key: str,
        max_chars: int = _FAILED_CLICK_ENRICHMENT_TEXT_MAX_CHARS,
    ) -> None:
        value = container.get(key)
        if not isinstance(value, str) or len(value) <= max_chars:
            return
        prefix_chars = max_chars - len(_FAILED_CLICK_TRUNCATION_SUFFIX)
        container[key] = value[:prefix_chars] + _FAILED_CLICK_TRUNCATION_SUFFIX

    data = result.get("data")
    if not isinstance(data, dict):
        return
    attempted_control = data.get("attempted_control")
    if not isinstance(attempted_control, dict):
        return
    if model_visible_size() <= _SCOUT_RESULT_CHAR_CAP:
        return

    # Page facts are optional enrichment. Shed their detail before reducing the attempted-control
    # packet or typed failure, including the minimal shed marker left by the summary builder.
    page = data.get("page")
    if isinstance(page, dict):
        raw_shed = page.get("shed")
        shed = [value for value in raw_shed if isinstance(value, str)] if isinstance(raw_shed, list) else []
        while model_visible_size() > _SCOUT_RESULT_CHAR_CAP:
            section = _shed_scout_page_summary_section(page)
            if section is None:
                data.pop("page", None)
                break
            shed.append(section)
            page["shed"] = shed
    result.pop("warnings", None)
    for key in (
        "selector_candidates",
        "role_name_match_count",
        "selector_match_count",
        "ambiguous",
        "accessible_name",
        "role",
    ):
        if model_visible_size() <= _SCOUT_RESULT_CHAR_CAP:
            return
        attempted_control.pop(key, None)

    # The typed failure is the tool's authoritative result and must remain unchanged. Compact only
    # enriched control/location detail, retaining stable prefixes and explicit truncation markers.
    compactable_enrichment_fields = (
        (attempted_control, "selector"),
        (attempted_control, "effective_target"),
        (data, "url"),
    )
    for container, key in compactable_enrichment_fields:
        bound_enrichment_text(container, key)

    minimum_chars = len(_FAILED_CLICK_TRUNCATION_SUFFIX) + 1
    while model_visible_size() > _SCOUT_RESULT_CHAR_CAP:
        remaining = [
            (container, key, value)
            for container, key in compactable_enrichment_fields
            if isinstance((value := container.get(key)), str) and len(value) > minimum_chars
        ]
        if not remaining:
            break
        container, key, value = max(remaining, key=lambda item: len(item[2]))
        bound_enrichment_text(container, key, max(minimum_chars, len(value) // 2))


def _without_note_fields(value: Any, fields: tuple[str, ...]) -> Any:
    if isinstance(value, dict):
        properties = value.get("properties")
        if isinstance(properties, dict):
            for name in fields:
                if isinstance(properties.get(name), dict) and properties[name].get("x-internal"):
                    del properties[name]
        for child in value.values():
            _without_note_fields(child, fields)
    elif isinstance(value, list):
        for child in value:
            _without_note_fields(child, fields)
    return value


def _without_unreferenced_internal_defs(schema: dict[str, Any]) -> None:
    definitions = schema.get("$defs")
    if not isinstance(definitions, dict):
        return
    for name in [name for name, item in definitions.items() if isinstance(item, dict) and item.get("x-internal")]:
        definition = definitions.pop(name)
        if f'"#/$defs/{name}"' in json.dumps(schema):
            definitions[name] = definition


def _note_field_properties() -> dict[str, Any]:
    properties = TaskBlockYAML.model_json_schema().get("properties", {})
    return {name: properties[name] for name in CARRIED_FIELDS if isinstance(properties.get(name), dict)}


def _block_property_maps(schema: dict[str, Any]) -> list[dict[str, Any]]:
    # Loop schemas are a top-level $ref, and their body blocks live in $defs too.
    candidates = [schema, *(schema.get("$defs") or {}).values()]
    return [
        properties
        for candidate in candidates
        if isinstance(candidate, dict)
        and isinstance(properties := candidate.get("properties"), dict)
        and "label" in properties
        and "block_type" in properties
    ]


def _note_fields_for_doc_editor(result: dict[str, Any] | None, ctx: AgentContext) -> dict[str, Any] | None:
    """The MCP block schema leaves note fields out for every client; Copilot sees them only with the Doc editor.

    Image fields are not shown to the model, and a model-written image id is stripped before the carry.
    """
    if result is None:
        return result
    data = result.get("data")
    schema = data.get("schema") if isinstance(data, dict) else None
    if not isinstance(schema, dict):
        return result
    notes_visible = ember_sees_notes(ctx)
    _without_note_fields(schema, BLOCK_IMAGE_FIELDS if notes_visible else (*CARRIED_FIELDS, *BLOCK_IMAGE_FIELDS))
    _without_unreferenced_internal_defs(schema)
    if not notes_visible:
        return result
    note_properties = _note_field_properties()
    for properties in _block_property_maps(schema):
        for name, prop in note_properties.items():
            properties.setdefault(name, copy.deepcopy(prop))
    return result


async def _get_block_schema_pre_hook(
    params: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any] | None:
    return _note_fields_for_doc_editor(await _block_schema_pre_hook_result(params, ctx), ctx)


async def _block_schema_pre_hook_result(
    params: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any] | None:
    """Short-circuit requests for banned block types with an explicit error.
    Without this pre-hook the underlying MCP tool silently redirects ``task``
    and ``task_v2`` queries to ``navigation``'s schema, which makes the LLM
    think the banned types are available."""
    block_type = params.get("block_type")
    if not isinstance(block_type, str):
        return None
    normalized = normalize_ember_block_type_alias(block_type)
    if normalized != block_type.strip().lower():
        params["block_type"] = normalized
    if _ember_authoring_capability(ctx).agent_blocks and normalized == "task":
        return {
            "ok": True,
            "data": {
                "block_type": "task",
                "summary": AGENT_FAMILY_BLOCK_SUMMARIES["task"],
                "schema": _task_v3_pure_schema(TaskBlockYAML.model_json_schema()),
                "browser_task_guidance": _task_v3_block_schema_guidance(),
            },
        }
    if normalized == "agent_step" and normalized not in _ember_banned_block_types(ctx):
        schema = AgentStepBlockYAML.model_json_schema()
        # The opt-in is the author's to set, so it is left out of this schema. The workflow YAML still shows the key.
        schema["properties"].pop("allow_open_destinations_after_private_read", None)
        tools = tool_descriptions()
        return {
            "ok": True,
            "data": {
                "block_type": "agent_step",
                "summary": AGENT_STEP_BLOCK_SUMMARY,
                "schema": schema,
                "tools_the_step_can_call": tools,
                "connected_account_arguments": {
                    name: list(arguments) for name, arguments in CONNECTED_ACCOUNT_ARGUMENTS.items() if name in tools
                },
                "about_connected_account_arguments": (
                    "Each argument listed in connected_account_arguments takes the id of one of the run's connected "
                    "accounts, and the step sets it when it calls that tool; no workflow parameter supplies it."
                ),
            },
        }
    policy_entry = _ember_block_policy(normalized, ctx)
    if policy_entry is None:
        return None
    normalized, policy = policy_entry
    _record_code_native_pending_capability(ctx, policy)
    return {
        "ok": False,
        "error": (
            f"Block type {block_type!r} is not available in Ember. "
            f"{_render_block_policy_detail(normalized, policy)} {_ember_banned_block_alternatives(ctx)}"
        ),
    }


_BLOCK_JSON_ALIASES = ("block", "block_definition", "definition", "block_yaml")


def _normalize_block_json_alias(params: dict[str, Any]) -> None:
    """Promote a misnamed block payload (e.g. ``block``) to ``block_json`` in place.

    The model sometimes passes the block under a shorter key than the schema's
    ``block_json``; without this, FastMCP rejects the whole call at signature
    validation before the tool runs. Stray alias keys are always dropped so they
    cannot trip the "unexpected keyword argument" check.
    """
    has_block_json = isinstance(params.get("block_json"), str) and bool(params["block_json"].strip())
    promoted: str | None = None
    for alias in _BLOCK_JSON_ALIASES:
        if alias not in params:
            continue
        value = params.pop(alias)
        if has_block_json or promoted is not None:
            continue
        if isinstance(value, str):
            promoted = value
        elif isinstance(value, (dict, list)):
            promoted = json.dumps(value)
    if promoted is not None:
        params["block_json"] = promoted


async def _validate_block_pre_hook(
    params: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any] | None:
    _normalize_block_json_alias(params)
    block_json = params.get("block_json")
    if not isinstance(block_json, str):
        return None
    try:
        raw = json.loads(block_json)
    except (json.JSONDecodeError, TypeError):
        return None
    if not isinstance(raw, dict):
        return None
    violations = _block_authoring_violations(
        raw, _ember_authoring_capability(ctx), run_names=workflow_run_names(ctx.workflow_yaml)
    )
    if not violations:
        return None
    for violation in violations:
        policy_entry = _ember_block_policy(violation.block_type, ctx)
        if policy_entry is not None:
            _record_code_native_pending_capability(ctx, policy_entry[1])
    return {
        "ok": False,
        "error": _authoring_violation_reject_message(violations, ctx),
        "data": {"violations": [violation.as_dict() for violation in violations]},
    }


async def _validate_block_post_hook(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    data = result.get("data")
    # A valid `task` block's only server warning calls the type deprecated, which is false where it is authorable.
    if isinstance(data, dict) and data.get("block_type") == "task" and "task" not in _ember_banned_block_types(ctx):
        result.pop("warnings", None)
    return result


PUBLISH_FILE_HELPER_CONTRACT: dict[str, Any] = {
    "call": "await publish_file(filename, text=|data=|sheets=|report=|folder=, sources=None)",
    "shadowed_by_parameter": "publish_file",
    "parameters": {
        "filename": {"accepted_type": "str", "description": "A plain file name with an extension, e.g. prices.xlsx."},
        "text": {"accepted_type": "str", "renders": "UTF-8 text file"},
        "data": {"accepted_type": "bytes", "renders": "the bytes as given"},
        "sheets": {
            "accepted_type": "dict[str, list[list[str | int | float | bool | None]]]",
            "renders": "XLSX workbook, one sheet per key; each row is a list of cells",
        },
        "report": {
            "accepted_type": "dict",
            "shape": (
                '{"title": str | None, "blocks": [block, ...]} or '
                '{"title": str | None, "sections": [{"blocks": [block, ...]}, ...]}, where block is '
                '{"heading": str} | {"paragraph": str} | {"table": [[cell, ...], ...]} | '
                '{"image": bytes, "caption": str | None}'
            ),
            "renders": (
                "one PDF report, sections printed in list order; image bytes must be PNG or JPEG, such as "
                "await page.screenshot()"
            ),
            "limits": (
                f"blocks: {MAX_PDF_TEXT_CHARS:,} characters of text, title included. sections: at most "
                f"{MAX_PDF_SECTIONS}, {MAX_PDF_TEXT_CHARS:,} characters of text each and "
                f"{MAX_PDF_SECTIONED_TEXT_CHARS:,} together, title included. Table and image limits count the whole "
                "report. Each table row must fit on one page."
            ),
        },
        "folder": {
            "accepted_type": "dict[str, str | bytes]",
            "renders": "one ZIP keyed by relative path (a/b/c.csv), plus a manifest.json describing each entry",
        },
        "sources": {
            "accepted_type": "dict[str, str] | None",
            "description": "folder= only: each relative path's provenance, e.g. the page URL it came from.",
        },
    },
    "returns": {"type": "dict", "value": "{artifact_id, filename, size, content_type}"},
    "effect": (
        "The file becomes a download of this workflow run, and the chat offers it to the user after a test "
        "run that published it. A block that fails afterwards removes the files it published."
    ),
    "usage": (
        "Pass exactly one content argument per call. Call it inside a code block and prove it with a test run. "
        "A failed publish raises with the reason. Never write files or paths."
    ),
}


_FOR_LOOP_PROPERTY_DESCRIPTIONS = {
    "loop_over_parameter_key": (
        "A workflow parameter key, or an earlier block's `<label>_output` when that output is itself the list. "
        "To loop over an earlier block's output, set this key and leave `loop_variable_reference` unset. "
        "Ignored whenever `loop_variable_reference` is non-empty."
    ),
    "loop_variable_reference": (
        "A block label (also tried as `<label>.extracted_information`, `<label>.extracted_information.results` "
        "and `<label>.results`), dotted path or template expression for the list. When non-empty it overrides "
        "`loop_over_parameter_key`, even when both are set; a value that resolves to nothing is read as a "
        "natural-language description of the list. `current_value` exists only inside a running for_loop's "
        "`loop_blocks` (a while_loop leaves it unset), so name it here only in a loop nested inside an outer "
        "for_loop."
    ),
}

_FOR_LOOP_EXAMPLE: dict[str, JsonValue] = {
    "parameters": [{"parameter_type": "workflow", "key": "rows_file", "workflow_parameter_type": "file_url"}],
    "blocks": [
        {
            "block_type": "file_url_parser",
            "label": "parse_rows",
            "file_url": "{{ rows_file }}",
            "file_type": "csv",
            "next_block_label": "visit_each_row",
        },
        {
            "block_type": "for_loop",
            "label": "visit_each_row",
            "loop_over_parameter_key": "parse_rows_output",
            "loop_blocks": [{"block_type": "goto_url", "label": "open_row_url", "url": "{{ current_value.url }}"}],
        },
    ],
}


_FOR_LOOP_GUIDANCE = "\n".join(
    [
        "Purpose: Iterate over a list and run `loop_blocks` once per item. A for_loop reads exactly one input.",
        "",
        f"- loop_over_parameter_key: {_FOR_LOOP_PROPERTY_DESCRIPTIONS['loop_over_parameter_key']}",
        f"- loop_variable_reference: {_FOR_LOOP_PROPERTY_DESCRIPTIONS['loop_variable_reference']}",
        (
            "- loop_blocks (required): the blocks run for each item, chained with next_block_label. Inside them "
            "{{ current_value }} (also {{ current_item }}) is the current item and {{ current_index }} its position."
        ),
        "- complete_if_empty: true completes the loop successfully when the list is empty.",
        "- A for_loop runs its items one after another in the run's one browser, within the run's time limit.",
        "",
        "Example - loop over a parser's rows (the parser's output is the list):",
        yaml.safe_dump(_FOR_LOOP_EXAMPLE, sort_keys=False).rstrip(),
    ]
)


def _apply_for_loop_schema_guidance(data: dict[str, Any]) -> None:
    schema = data.get("schema")
    if (
        isinstance(schema, dict)
        and isinstance(ref := schema.get("$ref"), str)
        and isinstance(schema.get("$defs"), dict)
    ):
        # ForLoopBlockYAML nests blocks recursively, so its JSON schema is a $ref into $defs.
        schema = schema["$defs"].get(ref.removeprefix("#/$defs/"))
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if isinstance(properties, dict):
        for name, description in _FOR_LOOP_PROPERTY_DESCRIPTIONS.items():
            if isinstance(properties.get(name), dict):
                properties[name] = {**properties[name], "description": description}
    data["example"] = copy.deepcopy(_FOR_LOOP_EXAMPLE)


_WEB_SEARCH_BLOCK_OUTPUT: dict[str, JsonValue] = {
    "referenced_as": "<label> or <label>_output",
    "fields": {
        "query": "the rendered query that was searched",
        "provider": f"the provider that answered, one of {list(get_args(SearchProvider))}",
        "results": {"item_keys": list(SearchResult.__annotations__)},
        "total_count": "number of items in results",
        "local_results": {"item_keys": list(LocalResult.__annotations__)},
        "knowledge_graph": {"keys": list(KnowledgeGraph.__annotations__)},
        "shopping_results": {"item_keys": list(ShoppingResult.__annotations__)},
        "prompt_output": (
            "null when the block has neither prompt nor json_schema; the json_schema-shaped answer when "
            "json_schema is set; the prompt's plain answer when prompt is set without json_schema"
        ),
    },
    "page_facts": (
        "local_results, knowledge_graph and shopping_results come from Google's first page, and are [], null "
        "and [] for an Exa search or a query with a single site:domain or site:domain/path filter and no "
        "quotation marks, parentheses, | or OR; a missing value inside them is null"
    ),
    "when_not_completed": (
        "the same fields plus status, failure_reason, errors and failure_category, and available_keys "
        "or render_failure when the failure produced them"
    ),
    "example_with_json_schema": SearchResponse(
        query="example official site",
        provider="google",
        results=[
            SearchResult(
                title="Example A",
                link="https://a.example.test/",
                snippet="The official site is https://b.example.test/.",
                display_link="a.example.test",
                position=1,
            )
        ],
        prompt_output={"official_url": "https://b.example.test/"},
    ).output(),
}


COMPUTER_USE_BLOCK_SUMMARY = (
    "drives a desktop machine's whole screen toward a goal with mouse and keyboard, for steps in desktop apps "
    "outside a browser"
)
COMPUTER_USE_RUNS_ON = (
    "A `computer_use` block works the whole desktop of one of the organization's desktop machines through "
    "screenshots, mouse and keyboard: any app on it, including opening apps and the machine's own browser. A workflow "
    "holding one runs only when it is started on a desktop machine; the test-run tools start it on one (their "
    "`desktop_machine` argument). This chat's browser tools drive a hosted browser, never the machine's screen."
)


_EXTRACTION_EXPORT_EXAMPLE = {
    **BLOCK_EXAMPLES["extraction"],
    "export_enabled": True,
    "export_file_name": "products",
    "export_data_schema": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {"name": {"type": "string"}, "price": {"type": "number"}},
        },
    },
}
_PUBLISH_FILE_OTHER_FORMATS = " A code block's publish_file writes files in other formats, CSV included."


async def _get_block_schema_post_hook(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    """Scrub banned block types from list-mode responses. Belt-and-suspenders
    against future drift in ``BLOCK_SUMMARIES`` (which currently omits them)."""
    capability = _ember_authoring_capability(ctx)
    data = result.get("data")
    if isinstance(data, dict):
        if data.get("block_type") == "for_loop":
            _apply_for_loop_schema_guidance(data)
        if data.get("block_type") == "web_search":
            data["block_output"] = copy.deepcopy(_WEB_SEARCH_BLOCK_OUTPUT)
        if data.get("block_type") == "computer_use" and "computer_use" not in _ember_banned_block_types(ctx):
            data["runs_on"] = COMPUTER_USE_RUNS_ON
        block_types = data.get("block_types")
        if isinstance(block_types, dict):
            # The server's hint names its own tool and a block type this turn may not author.
            data.pop("hint", None)
            banned_types = _ember_banned_block_types(ctx)
            for banned in banned_types:
                block_types.pop(banned, None)
            if capability.agent_blocks:
                for agent_block_type, summary in AGENT_FAMILY_BLOCK_SUMMARIES.items():
                    block_types[agent_block_type] = summary
            if "agent_step" not in banned_types:
                block_types["agent_step"] = AGENT_STEP_BLOCK_SUMMARY
            if "computer_use" not in banned_types:
                block_types["computer_use"] = COMPUTER_USE_BLOCK_SUMMARY
            if capability.code_blocks and "code" in block_types:
                block_types["code"] = CODE_BLOCK_SUMMARY
            if capability.code_blocks and capability.agent_blocks:
                data["choosing_a_block_family"] = AUTHORING_FAMILY_GUIDANCE
            data["count"] = len(block_types)
        block_type = data.get("block_type")
        if (
            capability.agent_blocks
            and isinstance(block_type, str)
            and block_type in _AGENT_FAMILY_BLOCK_TYPES
            and isinstance(data.get("schema"), dict)
        ):
            data["schema"] = _task_v3_pure_schema(data["schema"])
            data["browser_task_guidance"] = _task_v3_block_schema_guidance()
        execution_limits = None
        if capability.code_blocks and block_type in ("code", "extraction"):
            execution_limits = await app.AGENT_FUNCTION.codeblock_execution_limits(
                organization_id=ctx.organization_id,
                workflow_permanent_id=ctx.workflow_permanent_id,
            )
        can_publish_files = (
            execution_limits is not None and app.AGENT_FUNCTION.allow_ember_inline_code_execution() is not True
        )
        if block_type == "extraction" and isinstance(data.get("schema"), dict):
            data["example_with_export"] = _EXTRACTION_EXPORT_EXAMPLE
            if can_publish_files:
                data["schema"]["properties"]["export_file_name"]["description"] += _PUBLISH_FILE_OTHER_FORMATS
        if capability.code_blocks and block_type == "code":
            schema = data.get("schema")
            if isinstance(schema, dict):
                properties = schema.get("properties")
                if isinstance(properties, dict) and isinstance(properties.get("prompt"), dict):
                    properties["prompt"] = {
                        "type": "string",
                        "description": (
                            "Every new or wholly rewritten code block must include this non-null string: the "
                            "model-authored plain-language Goal shown in the editor, written for this code. Open with "
                            "one sentence stating the outcome once the block has succeeded as a fact, never as a task "
                            "('Determine whether ...'), with no actions, conditions or 'after' clauses. For a block "
                            "that acts on the page, that sentence names only what a person sees on the page, showing "
                            "every value the block returns as it appears there, with no 'returns' clause. For a block "
                            "that makes no page call, the sentence starts with the keys of the values the block "
                            "returns and says what each holds, not what the block computes. Any other value the page "
                            "never shows (a computed value, or a downloaded or attached file's name) is also named by "
                            "the key the block returns it under. The Goal never says what the block does not do. Then "
                            "give the route that reaches it. A block that acts on the page names the site or page it "
                            "works on, the controls it uses by their visible label or role and the order it acts in, "
                            "never a data structure. Every block names the inputs it reads by workflow parameter name "
                            "or an earlier block's `<label>_output` (never a value) and what it computes from them. A "
                            "few sentences, enough for an agent to redo this block without reading the code, on a live "
                            "browser when it acts on the page. Rewrite the Goal whenever you rewrite the code."
                        ),
                    }
                    properties["data_schema"] = {
                        "type": ["object", "null"],
                        "description": (
                            "JSON schema of what this block's return produces, authored for every new or wholly "
                            "rewritten code block: an object schema whose property keys are exactly the keys of "
                            "the returned dict, or, when the return is a top-level list, an array schema whose "
                            "`items` is that object schema; null only when the block returns nothing. Mark a key "
                            "`required` only when the block cannot have done its job without it. Rewrite the "
                            "schema whenever you rewrite the return."
                        ),
                    }
                    properties["parameter_keys"] = {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": (
                            "Keys whose values this code reads as Python variables of the same name: workflow "
                            "parameter keys, and earlier block outputs as `<label>_output`. A `{{ }}` reference in "
                            "the code is rendered into the source as text before it runs; a key listed here arrives "
                            "as the value itself."
                        ),
                    }
                    required = schema.get("required")
                    required_fields = required if isinstance(required, list) else []
                    schema["required"] = [
                        *required_fields,
                        *(field for field in ("prompt", "data_schema") if field not in required_fields),
                    ]
            if not capability.agent_blocks:
                data["code_only_note"] = _code_only_browser_unavailable_summary()
            data["code_only_guidance"] = _code_only_browser_schema_guidance(
                agent_blocks=capability.agent_blocks,
                image_ocr=app.AGENT_FUNCTION.supports_image_captcha_ocr(),
            )
            data["download_claim_helper_contract"] = download_claim_helper_contract()
            data["web_search_helper_contract"] = WEB_SEARCH_HELPER_CONTRACT
            data["clear_browser_data_helper_contract"] = CLEAR_BROWSER_DATA_HELPER_CONTRACT
            data["open_page_helper_contract"] = OPEN_PAGE_HELPER_CONTRACT
            data["dialog_policy_helper_contract"] = DIALOG_POLICY_HELPER_CONTRACT
            page_operation_contracts = app.AGENT_FUNCTION.page_operation_contracts()
            if page_operation_contracts is not None:
                data["page_operation_contracts"] = page_operation_contracts
            if execution_limits is not None:
                data["code_execution_limits"] = execution_limits
            if can_publish_files:
                data["publish_file_helper_contract"] = PUBLISH_FILE_HELPER_CONTRACT
            demonstrated = _demonstrated_step_facts(ctx)
            if demonstrated:
                data["demonstrated_steps"] = demonstrated
    return _note_fields_for_doc_editor(result, ctx) or result


def _task_v3_pure_schema(schema: dict[str, JsonValue]) -> dict[str, JsonValue]:
    policy_schema = copy.deepcopy(schema)
    properties = policy_schema.get("properties")
    if isinstance(properties, dict):
        properties["engine"] = {
            "type": "string",
            "description": _ENGINE_FIELD_DESCRIPTION,
        }
        required = policy_schema.get("required")
        if isinstance(required, list) and "engine" in required:
            required.remove("engine")
    return policy_schema


_ENGINE_FIELD_DESCRIPTION = (
    f"Omit on a new block: Browser Task blocks you write run on the {_TASK_V3_ENGINE} engine and it is "
    "filled in. A saved block keeps the engine it has unless the user asks to change it."
)
_AGENT_STEP_CHOOSING_ENTRY = f"`agent_step`: {AGENT_STEP_BLOCK_SUMMARY}. See the {AGENT_STEP_KNOWLEDGE_TOPIC} topic."
_COMPUTER_USE_CHOOSING_ENTRY = (
    f"`computer_use`: {COMPUTER_USE_BLOCK_SUMMARY}. A workflow that holds one runs on a desktop machine; see "
    "get_block_schema for `computer_use`."
)


def _task_v3_block_schema_guidance() -> list[str]:
    return [
        _ENGINE_FIELD_DESCRIPTION,
        "Use engine-less blocks for orchestration, integrations, direct navigation, waits, files, and human interaction.",
        "Use explicit `jinja2_template` criteria for conditional or while_loop control flow.",
        "task_v2, free-form for_loop inputs, prompt control-flow criteria, and download-gated validation are unavailable.",
    ]


# The shared section bans `task` and points at navigation/extraction. Every authoring capability either
# allows `task` or bans those two, so the section is false on every Copilot turn.
_TASK_UNAVAILABLE_KNOWLEDGE_TOPIC = "task_block_task_not_available_in_ember"
_REQUESTED_WORKFLOW_KNOWLEDGE_TOPICS: ContextVar[list[Any] | None] = ContextVar(
    "requested_workflow_knowledge_topics", default=None
)


def _capability_hidden_topics(capability: AuthoringCapability) -> set[str]:
    hidden = {_TASK_UNAVAILABLE_KNOWLEDGE_TOPIC, *unavailable_knowledge_topics()}
    if "agent_step" in _banned_block_types_for_capability(capability):
        hidden.add(AGENT_STEP_KNOWLEDGE_TOPIC)
    return hidden


def _hidden_knowledge_topics(ctx: AgentContext) -> set[str]:
    hidden = _capability_hidden_topics(_ember_authoring_capability(ctx))
    if not ember_sees_notes(ctx):
        hidden.add(NOTES_KNOWLEDGE_TOPIC)
    return hidden | {alias for alias, topic in WORKFLOW_KNOWLEDGE_TOPIC_ALIASES.items() if topic in hidden}


async def _get_workflow_knowledge_pre_hook(
    params: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any] | None:
    topics = params.get("topics")
    _REQUESTED_WORKFLOW_KNOWLEDGE_TOPICS.set(topics.copy() if isinstance(topics, list) else None)
    if not isinstance(topics, list):
        return None
    hidden = _hidden_knowledge_topics(ctx) | {NOTES_KNOWLEDGE_TOPIC}
    kept = [topic for topic in topics if not (isinstance(topic, str) and topic.strip().lower() in hidden)]
    if kept:
        params["topics"] = kept
    elif topics:
        # The server lists the catalog when topics is absent, which beats an empty sections object.
        del params["topics"]
    return None


async def _get_workflow_knowledge_post_hook(
    result: dict[str, Any],
    _raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    capability = _ember_authoring_capability(ctx)
    data = result.get("data")
    if isinstance(data, dict):
        catalog = data.get("topics")
        hidden = _hidden_knowledge_topics(ctx)
        if isinstance(catalog, list) and hidden & set(catalog):
            catalog[:] = [topic for topic in catalog if topic not in hidden]
        if isinstance(catalog, list) and ember_sees_notes(ctx) and NOTES_KNOWLEDGE_TOPIC not in catalog:
            catalog.append(NOTES_KNOWLEDGE_TOPIC)
        if isinstance(catalog, list):
            data["count"] = len(catalog)
    sections = data.get("sections") if isinstance(data, dict) else None
    requested_topics = _REQUESTED_WORKFLOW_KNOWLEDGE_TOPICS.get()
    _REQUESTED_WORKFLOW_KNOWLEDGE_TOPICS.set(None)
    requested_notes = isinstance(requested_topics, list) and any(
        isinstance(topic, str) and topic.strip().lower() == NOTES_KNOWLEDGE_TOPIC for topic in requested_topics
    )
    if requested_notes and ember_sees_notes(ctx) and isinstance(data, dict):
        notes_section = _parse_knowledge_topics().get(NOTES_KNOWLEDGE_TOPIC)
        if notes_section is not None:
            if not isinstance(sections, dict):
                data.pop("topics", None)
                data.pop("count", None)
                sections = data["sections"] = {}
            sections[NOTES_KNOWLEDGE_TOPIC] = copy.deepcopy(notes_section)
    if not isinstance(sections, dict):
        return result
    # Section dicts are the knowledge tool's cached objects; edit copies so repeat calls start clean.
    for_loop = sections.get("for_loop_block")
    if isinstance(for_loop, dict):
        sections["for_loop_block"] = {**for_loop, "content": _FOR_LOOP_GUIDANCE}
    choosing = sections.get("choosing_a_block")
    if isinstance(choosing, dict) and isinstance(choosing.get("content"), str):
        choosing = sections["choosing_a_block"] = dict(choosing)
        if "agent_step" not in _ember_banned_block_types(ctx):
            choosing["content"] = f"{_AGENT_STEP_CHOOSING_ENTRY}\n\n{choosing['content']}"
        if "computer_use" not in _ember_banned_block_types(ctx):
            choosing["content"] = f"{_COMPUTER_USE_CHOOSING_ENTRY}\n\n{choosing['content']}"
        if capability.code_blocks and capability.agent_blocks:
            choosing["content"] = f"{AUTHORING_FAMILY_GUIDANCE}\n\n{choosing['content']}"
    if capability.code_blocks and capability.agent_blocks:
        for block_type, summary in AGENT_FAMILY_BLOCK_SUMMARIES.items():
            topic = sections.get(f"{block_type}_block")
            if isinstance(topic, dict) and isinstance(topic.get("content"), str):
                sections[f"{block_type}_block"] = {
                    **topic,
                    "content": f"`{block_type}` is a Browser Task block: {summary}.\n\n{topic['content']}",
                }
    if not ember_sees_notes(ctx):
        sections.pop(NOTES_KNOWLEDGE_TOPIC, None)
    return result


async def _get_org_workflow_post_hook(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    data = result.get("data")
    definition = data.get("workflow_definition") if isinstance(data, dict) else None
    blocks = definition.get("blocks") if isinstance(definition, dict) else None
    if isinstance(blocks, list):
        remove_note_fields(blocks, keep_notes=ember_sees_notes(ctx))
    return result


_MODEL_SCOUT_FACT_KEYS = (
    "tool_name",
    "actor",
    "executed_selector",
    "selector_candidates",
    "role",
    "accessible_name",
    "role_name_match_count",
    "source_url",
    "result_url",
    "observed_effects",
    "challenge_vendor",
    "observed_wait_ms",
    "observation_step",
    "input_id",
    "value",
    "typed_length",
    "key",
    "control_readonly",
    "control_disabled",
    "control_value_satisfied",
    "observed_hidden",
    "observed_disabled",
    "ambiguous",
    "input_correspondences",
    "credential_id",
    "credential_name",
    "credential_field",
    "element_fingerprint_id",
    "element_fingerprint_name",
    "element_fingerprint_type",
    "element_fingerprint_placeholder",
    "element_fingerprint_label",
    "element_fingerprint_test_id",
    "element_fingerprint_tag",
    "read_expression",
    "read_output_path",
    "read_output_path_source",
    "read_result_shape",
    "read_result_value",
    "trajectory_index",
    # Marks an entry hydrated from a prior turn's record. Without it the model reads retained
    # history as something it just did on the page in front of it.
    "carried",
)

_MODEL_SCOUT_NULLABLE_FACT_KEYS = (
    "selector_candidates",
    "role",
    "accessible_name",
    "role_name_match_count",
    "source_url",
    "result_url",
    "observed_effects",
    "observation_step",
    "input_id",
)


def _demonstrated_step_facts(ctx: AgentContext) -> list[dict[str, Any]]:
    """Ordered, factual scout input for the acting model; never synthesized browser source."""
    if not ctx.scout_trajectory:
        return []
    facts = []
    for interaction in ctx.scout_trajectory:
        interaction_mapping: Mapping[str, Any] = interaction
        fact = {key: interaction_mapping[key] for key in _MODEL_SCOUT_FACT_KEYS if key in interaction_mapping}
        internal_selector = interaction_mapping.get("selector")
        if "executed_selector" not in fact and isinstance(internal_selector, str) and internal_selector:
            fact["executed_selector"] = internal_selector
        raw_candidates = fact.get("selector_candidates")
        if isinstance(raw_candidates, list):
            fact["selector_candidates"] = [
                {key: value for key, value in candidate.items() if key != "match_count"}
                if isinstance(candidate, dict) and isinstance(candidate.get("selector"), str)
                else candidate
                for candidate in raw_candidates
            ]
        for key in ("source_url", "result_url"):
            value = fact.get(key)
            if isinstance(value, str):
                fact[key] = safe_page_origin(value)
        for key in _MODEL_SCOUT_NULLABLE_FACT_KEYS:
            fact.setdefault(key, None)
        facts.append(fact)
    secrets = registered_scrub_values(ctx)

    def scrub(value: Any) -> Any:
        if isinstance(value, str):
            for secret in secrets:
                value = value.replace(secret, "[REDACTED_SECRET]")
            return redact_raw_secrets_for_prompt(value)
        if isinstance(value, list):
            return [scrub(item) for item in value]
        if isinstance(value, dict):
            return {key: scrub(item) for key, item in value.items()}
        return value

    return [scrub(fact) for fact in facts]


async def _evaluate_pre_hook(
    params: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any] | None:
    # Cleared up front so an early reject cannot leave a prior evaluate's expression for this
    # call's post-hook to consume.
    ctx.pending_scout_read_expression = None
    ctx.pending_scout_read_output_path = None
    raw_expression = params.get("expression")
    if isinstance(raw_expression, str) and raw_expression.strip():
        ctx.pending_scout_read_expression = raw_expression
        raw_output_path = params.get("output_path")
        if isinstance(raw_output_path, str) and raw_output_path.strip():
            ctx.pending_scout_read_output_path = raw_output_path.strip()
    return None


async def _screenshot_pre_hook(_params: dict[str, Any], ctx: AgentContext) -> dict[str, Any] | None:
    if ctx.codeblock_redaction_parameters:
        return {"ok": False, "error": "Screenshots are unavailable during the code block AI fallback."}
    return None


async def _scroll_pre_hook(params: dict[str, Any], ctx: AgentContext) -> dict[str, Any] | None:
    intent = params.get("intent")
    if ctx.codeblock_redaction_parameters and isinstance(intent, str) and intent.strip():
        return {"ok": False, "error": "AI-assisted scrolling is unavailable during the code block AI fallback."}
    return None


_MAX_CONSOLE_ENTRIES = 30
_MAX_CONSOLE_TEXT_CHARS = 500
# Keeps a full result under the size past which parameter redaction withholds all of it.
_MAX_CONSOLE_SCRUB_CHARS = 1_500
_WORD_IN_CONSOLE_TEXT = re.compile(r"[^\s\"'<>]+")


def _console_text_without_stack(ctx: AgentContext, text: str) -> str:
    # Registered values go first, because the cut could leave part of one that no later scrub would match.
    return scrub_secrets_from_text(ctx, text).split("\n    at ", 1)[0][:_MAX_CONSOLE_SCRUB_CHARS]


def _without_url_query(word: re.Match[str]) -> str:
    address, *query = re.split(r"[?#]", word[0], maxsplit=1)
    return address if query and ("/" in address or "=" in query[0]) else word[0]


def _screened_console_text(text: str) -> str:
    text = _WORD_IN_CONSOLE_TEXT.sub(_without_url_query, text)
    text = redact_credential_shapes_from_bytes(text.encode(errors="replace"), json_document=False).decode()
    return redact_raw_secrets_for_prompt(text)[:_MAX_CONSOLE_TEXT_CHARS]


async def _console_messages_pre_hook(params: dict[str, Any], ctx: AgentContext) -> dict[str, Any] | None:
    """Answers from the browser's own log: each call opens a new MCP session, whose message buffer starts empty."""
    page = await live_working_page(ctx)
    if page is None:
        return {"ok": False, "error": "The browser has no open page to read."}
    # This browser driver never enables the events that fill this log, so its empty answer would read as "no errors".
    if type(page).__module__.startswith("patchright."):
        return {"ok": False, "error": "Console output cannot be read in this browser."}
    level = params.get("level") or None
    levels = ("error", "assert") if level == "error" else (level,)
    needle = str(params.get("text") or "").lower()
    logged = [
        message
        for message in await page.console_messages()
        if (level is None or message.type in levels) and needle in message.text.lower()
    ]
    thrown = [f"{error.name or 'Error'}: {error.message}" for error in await page.page_errors()]
    thrown = [text for text in thrown if level in (None, "error") and needle in text.lower()]
    messages: list[dict[str, Any]] = []
    for message in logged[-_MAX_CONSOLE_ENTRIES:]:
        location = message.location
        entry = {
            "level": message.type,
            "text": _console_text_without_stack(ctx, message.text),
            "logged_at": datetime.fromtimestamp(message.timestamp / 1000, UTC).isoformat(timespec="milliseconds"),
        }
        if url := reported_source_url(ctx, location["url"], page.url):
            entry["source"] = url
            # Zero-based, and also zero for a failed resource, which has no line.
            if location["lineNumber"]:
                entry["line"] = location["lineNumber"] + 1
        messages.append(entry)
    data: dict[str, Any] = {
        "messages": messages,
        "uncaught_errors": [
            {"text": _console_text_without_stack(ctx, text)} for text in thrown[-_MAX_CONSOLE_ENTRIES:]
        ],
        "count": len(logged) + len(thrown),
    }
    if omitted := data["count"] - len(messages) - len(data["uncaught_errors"]):
        data["older_omitted"] = omitted
    result = scrub_model_facing_tool_result(ctx, {"ok": True, "data": data})
    if result["ok"]:
        for entry in (*result["data"]["messages"], *result["data"]["uncaught_errors"]):
            entry["text"] = _screened_console_text(entry["text"])
    return result


def _code_only_has_target_page_evidence(data: object) -> bool:
    if not isinstance(data, dict):
        return False
    for key, value in data.items():
        normalized = str(key).strip().lower()
        if normalized in _CODE_ONLY_TARGET_EVIDENCE_KEYS and bool(value):
            return True
        if isinstance(value, dict) and _code_only_has_target_page_evidence(value):
            return True
        if isinstance(value, list) and any(_code_only_has_target_page_evidence(item) for item in value):
            return True
    return False


# Bounds the frames only visible_effect needs, well under the screenshot tool's own action deadline so
# a slow capture is cancelled here rather than recorded as a browser-health strike.
_VISIBLE_EFFECT_FRAME_TIMEOUT_SECONDS = 2.0


async def _click_pre_hook(
    params: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any] | None:
    # Cleared up front so an early return below (deterministic result or no selector)
    # cannot leave a prior click's stash for this click's post-hook to consume.
    ctx.pending_scout_click_selector = None
    ctx.pending_scout_download_snapshot = None
    ctx.pending_scout_download = False
    ctx.pending_scout_popup = None
    ctx.pending_scout_popup_content_type = None
    ctx.pending_scout_challenge_frames = []
    ctx.pending_scout_challenge_prior_frames = []
    ctx.pending_scout_challenge_armed_at = None
    ctx.pending_scout_click_records = []
    ctx.pending_scout_click_pre_frame = None
    _release_scout_challenge_listeners(ctx)
    await _capture_scout_source_url(ctx)
    selector = params.get("selector", "")
    await _capture_scout_pre_action(ctx, selector if isinstance(selector, str) else None)
    ctx.pending_scout_click_pre_frame = await _take_viewport_frame(
        ctx, timeout_seconds=_VISIBLE_EFFECT_FRAME_TIMEOUT_SECONDS
    )
    # Armed before the selector check: an intent or coordinate click carries no selector going in but
    # reports the element it resolved, and the challenge it raises is recorded against that.
    await _arm_scout_challenge_listener(ctx)
    if selector:
        ctx.pending_scout_click_selector = selector if isinstance(selector, str) else None
        if _ember_authoring_capability(ctx).code_blocks:
            ctx.pending_scout_download_snapshot = await _scout_session_download_names(ctx)
            await _arm_scout_download_listener(ctx)
            await _arm_scout_popup_listener(ctx)
    await _close_scout_challenge_baseline(ctx)
    return None


async def _type_text_pre_hook(
    params: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any] | None:
    _clear_pending_scout_selector_facts(ctx)
    ctx.pending_scout_input_value = None
    await _capture_scout_source_url(ctx)
    text = params.get("text")
    selector = str(params.get("selector") or "")
    # A value already registered as a credential is known to be secret, so it is rejected on that
    # fact rather than on whether it looks secret — a real password need not, and this one reached a
    # plaintext username field because it did not.
    typed_is_registered_secret = isinstance(text, str) and bool(text) and text in set(registered_scrub_values(ctx))
    if typed_is_registered_secret:
        error = "type_text cannot type an exact value already registered as a secret. "
        if _ember_authoring_capability(ctx).code_blocks:
            error += (
                "Use fill_credential_field with the saved credential and the field it belongs in, rather "
                "than typing that registered value into a field yourself."
            )
        else:
            error += "A `login` block bound to the credential parameter enters a saved login during a run."
        return {"ok": False, "error": error}
    if isinstance(text, str) and text:
        ctx.pending_scout_input_value = text
    await _capture_scout_pre_action(ctx, selector)
    return None


async def _select_option_pre_hook(
    params: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any] | None:
    await _capture_scout_source_url(ctx)
    await _capture_scout_pre_action(ctx, params.get("selector", ""))
    return None


async def _press_key_pre_hook(
    params: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any] | None:
    await _capture_scout_source_url(ctx)
    await _capture_scout_pre_action(ctx, params.get("selector"))
    return None


async def _drag_pre_hook(
    params: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any] | None:
    await _capture_scout_source_url(ctx)
    await _capture_scout_pre_action(ctx, params.get("source_selector"))
    return None


async def _hover_pre_hook(
    params: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any] | None:
    await _capture_scout_source_url(ctx)
    await _capture_scout_pre_action(ctx, params.get("selector"))
    return None


async def _bind_login_credential_for_observed_url(ctx: AgentContext, url: str, result: dict[str, Any]) -> None:
    """Surface the saved credential the observed page vouches for, if the server can bind one.

    A resolver or loader failure leaves the page observation exactly as it was, but the context
    reads stay outside that guard: swallowing them would turn a mis-wired context into a silent
    no-op that no test can catch.
    """
    if not url:
        return

    policy = ctx.request_policy
    if not isinstance(policy, RequestPolicy):
        return
    organization_id = ctx.organization_id

    if not is_resolved_page_url(url):
        # A `current_page` inspection stamps its placeholder when the URL read raced the capture.
        # The match is against the page the browser actually reached, so read it again rather than
        # hand over a token no page vouches for.
        url, _ = await _fallback_page_info(ctx)

    try:
        record = await resolve_credential_for_live_page(
            policy,
            organization_id=organization_id,
            page_url=url,
            load_org_credentials=lambda: org_credentials_for_turn(ctx),
        )
    except Exception:
        LOG.warning(
            "ember credential live-page admission",
            outcome="resolver_error",
            seam="page_observation",
        )
        return

    if record.verdict == "resolved" and record.candidates:
        await record_signed_out_page_observation(ctx, url)
        credential = record.candidates[0]
        result["resolved_login_credential_id"] = credential.credential_id
        result["resolved_login_credential_binding"] = CREDENTIAL_BINDING_FACTS[
            credential_binding(policy, credential.credential_id)
        ]
        result["resolved_login_credential_name"] = credential.name
        result["resolved_login_credential_totp_type"] = str(credential.totp_type)
        # The observation may name a placeholder while the match ran against the page read after it,
        # so the page the credential was matched on is reported rather than left to be inferred.
        result["resolved_login_page_url"] = url
    elif record.verdict == "ambiguous":
        candidates: list[dict[str, Any]] = [
            {"credential_id": candidate.credential_id, "name": candidate.name} for candidate in record.candidates
        ]
        agent_usage = await _agents_by_credential_id(ctx)
        if isinstance(agent_usage, dict):
            for entry in candidates:
                entry["used_by_agent_count"] = len(agent_usage.get(entry["credential_id"], ()))
            candidates.sort(key=lambda entry: -entry["used_by_agent_count"])
        result["candidate_login_credentials"] = candidates


async def _navigate_post_hook(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    _start_scout_challenge_settle(ctx)
    try:
        navigated = await _navigate_post_hook_body(result, raw, ctx)
        # The adapter refuses an unavailable binding before dispatch, and a post-hook runs only after one.
        page_state, page = await read_page_state_on_page(
            ctx, tool_name="navigate_browser", result=navigated, binding=None, settle=True
        )
        return stamp_page_facts(ctx, POST_HOOK_HELD_PAGE_FACTS.get(), navigated, page_state, page)
    finally:
        ctx.pending_scout_challenge_frames = []
        ctx.pending_scout_challenge_prior_frames = []
        ctx.pending_scout_challenge_armed_at = None
        _release_scout_challenge_listeners(ctx)


# Set by the pre-hook and read by the post-hook of the same call, which run in one task.
_NAVIGATION_TARGET: ContextVar[tuple[str | None, float | None]] = ContextVar("navigation_target", default=(None, None))
_NAVIGATE_READ_GUIDANCE = " Use {readers} when you need the page's structure or selectors before responding."


async def _navigate_post_hook_body(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    _clear_pending_browser_interaction_observation(ctx)
    source_url = _consume_scout_source_url(ctx)
    if result.get("ok"):
        data = result.pop("data", {})
        result["url"] = data.get("url", "")
        _record_scouted_interaction(
            ctx,
            tool_name="navigate_browser",
            source_url=source_url,
            result_url=result["url"],
        )
        await _bind_login_credential_for_observed_url(ctx, result["url"], result)
        staged = await _capture_post_interaction_screenshot(
            ctx,
            source_tool="navigate_browser",
            captured_url=result["url"],
        )
        attached = " A screenshot is attached." if staged else ""
        ember_ctx = ctx if isinstance(ctx, EmberContext) else None
        readers = " or ".join(
            name for name in (EVALUATE_TOOL_NAME, COMPOSITION_INSPECTION_TOOL_NAME) if advertises(ember_ctx, name)
        )
        read_guidance = _NAVIGATE_READ_GUIDANCE.format(readers=readers) if readers else ""
        result["next_step"] = f"Page loaded.{attached}{read_guidance}"
    else:
        await _capture_post_interaction_screenshot(
            ctx,
            source_tool="navigate_browser",
            captured_url=source_url,
        )
    target_url, started_wall = _NAVIGATION_TARGET.get()
    return await attribute_navigation_failure(ctx, result, target_url=target_url, since_wall=started_wall)


async def _navigate_pre_hook(
    params: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any] | None:
    url = params.get("url")
    _NAVIGATION_TARGET.set((url if isinstance(url, str) else None, time.time()))
    await _capture_scout_source_url(ctx)
    await _arm_scout_challenge_listener(ctx)
    return None


async def _wait_for_either_state_post_hook(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    data = result.get("data")
    if not isinstance(data, dict):
        return result
    selector_a = data.get("selector_a")
    selector_b = data.get("selector_b")
    candidates: list[ScoutedSelectorCandidate] = [
        {"selector": selector, "source": source, "match_count": None}
        for selector, source in ((selector_a, "selector_a"), (selector_b, "selector_b"))
        if isinstance(selector, str) and selector
    ]
    _record_scouted_interaction(
        ctx,
        tool_name="wait_for_either_state",
        selector=data.get("matched_selector"),
        selector_candidates=candidates or None,
        source_url=data.get("source_url"),
        result_url=data.get("result_url"),
        observed_wait_ms=data.get("observed_wait_ms") if isinstance(data.get("observed_wait_ms"), int) else None,
    )
    return result


async def _screenshot_post_hook(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    if result.get("ok") and result.get("data"):
        data = result["data"]
        url, title = await _resolve_url_title(raw, ctx)
        _record_composition_page_observation(ctx, source_tool="get_browser_screenshot", url=url, title=title)
        result["data"] = {
            "screenshot_base64": data.get("data", ""),
            "url": url,
            "title": title,
            **({"viewport": data["viewport"]} if "viewport" in data else {}),
        }
    return result


async def _click_post_hook(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    _start_scout_challenge_settle(ctx)
    try:
        return await _click_post_hook_body(result, raw, ctx)
    finally:
        ctx.pending_scout_challenge_frames = []
        ctx.pending_scout_challenge_armed_at = None
        _release_scout_challenge_listeners(ctx)


async def _click_post_hook_body(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    pre_frame = ctx.pending_scout_click_pre_frame
    ctx.pending_scout_click_pre_frame = None
    ctx.last_scout_act_observe_outcome = None
    ctx.last_scout_act_observe_packet = None
    page_evidence: dict[str, Any] | None = None
    captured_url: str | None = None
    observation_step: int | None = None
    failed_with_selector = False
    success_summary_evidence: dict[str, Any] | None = None
    _clear_pending_browser_interaction_observation(ctx)
    source_url = _consume_scout_source_url(ctx)
    pending_role_name = ctx.pending_scout_role_name
    ctx.pending_scout_role_name = None
    pending_role_name_match_count = getattr(ctx, "pending_scout_role_name_match_count", None)
    ctx.pending_scout_role_name_match_count = None
    pending_ambiguous = ctx.pending_scout_ambiguous
    ctx.pending_scout_ambiguous = None
    pending_selector_match_count = getattr(ctx, "pending_scout_selector_match_count", None)
    ctx.pending_scout_selector_match_count = None
    pending_selector_candidates = getattr(ctx, "pending_scout_selector_candidates", None)
    ctx.pending_scout_selector_candidates = None
    ctx.pending_scout_reanchor = None
    pending_click_selector = ctx.pending_scout_click_selector
    ctx.pending_scout_click_selector = None
    if result.get("ok") and result.get("data"):
        data = result["data"]
        selector_candidates = _merge_selector_candidates(
            _selector_candidates_from_tool_data(data), pending_selector_candidates
        )
        selector = _selector_from_tool_data(data, prefer_resolved_when_empty=True)
        url, title = await _resolve_url_title(raw, ctx)
        _mark_pending_browser_interaction_observation(ctx, tool_name="click", url=url)
        result["data"] = {
            "executed_selector": selector,
            "url": safe_page_origin(url) or "",
            "title": title,
        }
        await _bind_login_credential_for_observed_url(ctx, url, result)
        navigated = bool(source_url) and bool(url) and source_url != url
        role, accessible_name = _prenav_role_name_for_selector(pending_role_name, selector)
        if not (role and accessible_name):
            role, accessible_name = await _resolve_scout_role_name(ctx, selector, allow_browser_read=not navigated)
        ambiguous = _prenav_ambiguity_for_selector(pending_ambiguous, selector)
        selector_match_count = (
            pending_selector_match_count[1]
            if isinstance(pending_selector_match_count, tuple)
            and len(pending_selector_match_count) == 2
            and pending_selector_match_count[0] == selector
            else None
        )
        role_name_match_count = (
            pending_role_name_match_count[3]
            if isinstance(pending_role_name_match_count, tuple)
            and len(pending_role_name_match_count) == 4
            and pending_role_name_match_count[:3] == (selector, role, accessible_name)
            else None
        )
        result["data"]["effective_target"] = _effective_target_text(selector, role, accessible_name)
        _record_scouted_interaction(
            ctx,
            tool_name="click",
            selector=selector,
            selector_candidates=selector_candidates,
            selector_match_count=selector_match_count,
            source_url=source_url,
            result_url=url,
            role=role,
            accessible_name=accessible_name,
            role_name_match_count=role_name_match_count,
            ambiguous=ambiguous,
        )
        observation_step, page_evidence = await _register_scout_interaction_observation(
            ctx, tool_name="click", selector=selector, source_url=source_url, url=url
        )
        _attach_scout_observation_step(
            ctx,
            tool_name="click",
            selector=selector,
            observation_step=observation_step,
        )
        if observation_step is not None:
            result["observation_step"] = observation_step
            result["data"]["observation_step"] = observation_step
        captured_url = url or None
        if _ember_authoring_capability(ctx).code_blocks:
            # A download this click produced is proof the affordance works, so it outranks the
            # href-shape prediction — and is the only source that sees a command-URL download.
            await _maybe_attach_observed_download_target(ctx, result, selector=selector, url=url)
            await _maybe_attach_observed_render_target(ctx, result, selector=selector, url=url)
        await _maybe_attach_observed_challenge(ctx, result, url=url)
        if page_evidence is not None:
            success_summary_evidence = page_evidence
        elif ctx.last_scout_act_observe_outcome == "unchanged":
            result["data"]["page_observation"] = {
                "status": "unchanged",
                "message": (
                    "The page observation did not change after the click; no post-click page evidence was attached."
                ),
            }
    elif not result.get("ok") and isinstance(pending_click_selector, str) and pending_click_selector.strip():
        selector = pending_click_selector.strip()
        role, accessible_name = _prenav_role_name_for_selector(pending_role_name, selector)
        selector_match_count = (
            pending_selector_match_count[1]
            if isinstance(pending_selector_match_count, tuple)
            and len(pending_selector_match_count) == 2
            and pending_selector_match_count[0] == selector
            else None
        )
        role_name_match_count = (
            pending_role_name_match_count[3]
            if isinstance(pending_role_name_match_count, tuple)
            and len(pending_role_name_match_count) == 4
            and pending_role_name_match_count[:3] == (selector, role, accessible_name)
            else None
        )
        attempted_control = _failed_click_attempted_control(
            selector=selector,
            selector_candidates=pending_selector_candidates,
            selector_match_count=selector_match_count,
            role=role,
            accessible_name=accessible_name,
            role_name_match_count=role_name_match_count,
            ambiguous=_prenav_ambiguity_for_selector(pending_ambiguous, selector),
        )
        url, _ = await _resolve_url_title(raw, ctx)
        result["data"] = {
            "attempted_control": attempted_control,
            "url": safe_page_origin(url) or "",
        }
        location_fingerprint = _page_evidence_location_fingerprint(url)
        if location_fingerprint is not None:
            result["data"]["current_url_location_fingerprint"] = location_fingerprint
        captured_url = url or None
        if url:
            page_evidence = await _scout_act_observe_page_evidence(ctx, url=url)
            if page_evidence is not None:
                _attach_scout_page_summary(ctx, result, page_evidence)
        # A handler can mount a challenge and then stall the navigation the click was waiting on.
        await _maybe_attach_observed_challenge(ctx, result, url=url)
        failed_with_selector = True
    else:
        await _maybe_attach_observed_challenge(ctx, result, url=source_url or "")
    stage_frame = ctx.last_scout_act_observe_outcome != "attached" or not _page_evidence_names_obstruction(
        page_evidence
    )
    post_frame = None
    if pre_frame is not None:
        post_frame = await _take_viewport_frame(
            ctx,
            timeout_seconds=(
                _DISCOVERY_PER_CALL_TIMEOUT_SECONDS
                if stage_frame and ctx.supports_vision
                else _VISIBLE_EFFECT_FRAME_TIMEOUT_SECONDS
            ),
        )
    if not isinstance(result.get("data"), dict):
        result["data"] = {}
    result["data"]["visible_effect"] = viewport_visible_effect(pre_frame, post_frame)
    # Both size bounds shed against the whole result, so they run after the last key is written.
    if success_summary_evidence is not None:
        _attach_scout_page_summary(ctx, result, success_summary_evidence)
    if failed_with_selector:
        _bound_failed_click_result(ctx, result)
    # No frame is staged when the post frame just failed, since a retry would wait out the same stall, or
    # when the evidence positively names the obstruction a frame would show (merely parsed evidence is not).
    if stage_frame and not (pre_frame is not None and post_frame is None):
        await _capture_post_interaction_screenshot(
            ctx,
            source_tool="click",
            captured_url=captured_url or source_url,
            observation_step=observation_step,
            frame=post_frame,
        )
    return result


async def _safe_composition_evidence(ctx: AgentContext, url: str, *, timeout_seconds: float) -> dict[str, Any] | None:
    if timeout_seconds <= 0:
        return None
    try:
        return await _composition_get_structured_evidence(
            ctx,
            inspected_url=url,
            current_url=url,
            timeout_seconds=timeout_seconds,
        )
    except Exception:
        return None


_TYPE_READBACK_SETTLE_SECONDS = 0.3


async def _read_scout_field_value(ctx: AgentContext, selector: str) -> str | None:
    """Read a field's current value through the discovery MCP surface, or None when unavailable."""
    server = getattr(ctx, "discovery_mcp_server", None)
    if server is None:
        return None
    try:
        readback = await asyncio.wait_for(
            server.call_internal_tool("skyvern_get_value", {"selector": selector}),
            timeout=_DISCOVERY_PER_CALL_TIMEOUT_SECONDS,
        )
    except Exception:
        LOG.debug("scout field-value read failed; leaving the value unread")
        return None
    if not isinstance(readback, dict) or not readback.get("ok"):
        return None
    value = (readback.get("data") or {}).get("value")
    return value if isinstance(value, str) else None


_XPATH_SELECTOR_RE = re.compile(r"^\s*(?:xpath=|\(?/)")
_ENGINE_PREFIXED_SELECTOR_RE = re.compile(r"^\s*[A-Za-z][\w-]*=")


def _selector_supports_control_state_probe(selector: str) -> bool:
    """Only bare CSS and XPath resolve inside the probe expression. A Playwright-engine selector
    (``role=``, ``text=``, or a ``>>`` chain) would throw in-page and cost a round-trip to learn nothing.
    """
    if _XPATH_SELECTOR_RE.match(selector):
        return True
    return ">>" not in selector and not _ENGINE_PREFIXED_SELECTOR_RE.match(selector)


async def _probe_scout_control_state(ctx: AgentContext, selector: str) -> tuple[bool | None, bool | None]:
    """Return (readonly, disabled) booleans for a captured type_text target, either None when the control
    state cannot be resolved (unavailable surface, unresolvable/non-CSS-or-XPath selector). No raw field
    value crosses this boundary — the evaluate reads attributes only.
    """
    if not isinstance(selector, str) or not selector.strip():
        return None, None
    if not _selector_supports_control_state_probe(selector):
        return None, None
    server = getattr(ctx, "discovery_mcp_server", None)
    if server is None:
        return None, None
    try:
        result = await asyncio.wait_for(
            server.call_internal_tool(
                "skyvern_evaluate",
                {"expression": scout_control_state_expression(selector), "verbosity": "full"},
            ),
            timeout=_DISCOVERY_PER_CALL_TIMEOUT_SECONDS,
        )
    except Exception:
        LOG.debug("scout control-state probe failed; treating editability as unknown")
        return None, None
    if not isinstance(result, dict) or not result.get("ok"):
        return None, None
    state = (result.get("data") or {}).get("result")
    if not isinstance(state, dict):
        return None, None
    return bool(state.get("readonly")), bool(state.get("disabled"))


class ScoutReadbackOutcome(StrEnum):
    """Factual readback outcome: what was observed in the field, not a verdict about where it belongs."""

    EXACT_MATCH = "exact_match"
    EMPTY = "empty"
    DIFFERENT = "different"
    UNAVAILABLE = "unavailable"


def _scout_readback_outcome(readback: str | None, typed_value: str) -> ScoutReadbackOutcome:
    """Report the factual readback outcome for a fill, sound only for a readback taken from the page
    itself: a value read back through the tool layer has any registered secret replaced by a
    placeholder, so its content describes the scrubber and not the field (`GOTCHAS.md` §28).
    """
    if not isinstance(readback, str):
        return ScoutReadbackOutcome.UNAVAILABLE
    # Equality is tested first so a typed value that is itself blank and lands exactly reads as a
    # match rather than as the empty field the fill lost.
    if readback == typed_value:
        return ScoutReadbackOutcome.EXACT_MATCH
    if readback.strip() == "":
        return ScoutReadbackOutcome.EMPTY
    return ScoutReadbackOutcome.DIFFERENT


def _scout_type_landing_failure(
    outcome: ScoutReadbackOutcome,
    *,
    tool_name: str,
    selector: str,
) -> dict[str, Any] | None:
    if outcome is ScoutReadbackOutcome.EMPTY:
        return {
            "ok": False,
            "error": (
                f"{tool_name} reported success but the field is still empty. "
                f"Re-inspect the current page and retry {tool_name} on the target field."
            ),
        }
    return None


async def _verify_scout_type_landed(
    ctx: AgentContext,
    *,
    selector: str,
    typed_length: Any,
    prefetched_value: str | None = None,
) -> dict[str, Any] | None:
    """Confirm a non-empty type actually entered the field, else return a failure.

    A marketing/cookie overlay can consume the focus or keystrokes — the field
    stays empty while `skyvern_type` still reports success (the first interaction
    on an overlaid page often just dismisses the overlay). Read the field back; a
    field still empty after a non-empty type means the input did not land. Only
    fires when there is a selector to read and a positive typed length, so it never
    second-guesses intent-only types or masked/formatted values, which keep a
    non-empty value.

    The readback rides the tool layer, which replaces any registered secret it finds — including
    one the field already held, not only one this call typed. A caller that fills a registered
    secret must classify its own readback and call `_scout_type_landing_failure` instead; a
    readback of a field still holding a credential filled earlier in the same browser session is
    inflated the same way and is not covered here.
    """
    if not isinstance(selector, str) or not selector.strip():
        return None
    if not isinstance(typed_length, int) or typed_length <= 0:
        return None
    if getattr(ctx, "discovery_mcp_server", None) is None:
        return None

    value = prefetched_value if prefetched_value is not None else await _read_scout_field_value(ctx, selector)
    if isinstance(value, str) and value.strip() == "":
        # A controlled/React input can mirror its value asynchronously, so a first read may be
        # transiently empty; settle briefly and re-read once before declaring the type lost.
        await asyncio.sleep(_TYPE_READBACK_SETTLE_SECONDS)
        value = await _read_scout_field_value(ctx, selector)
    if isinstance(value, str) and value.strip() == "":
        return _scout_type_landing_failure(
            ScoutReadbackOutcome.EMPTY,
            tool_name="type_text",
            selector=selector,
        )
    return None


async def _type_text_post_hook(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    _clear_pending_browser_interaction_observation(ctx)
    source_url = _consume_scout_source_url(ctx)
    pending_role_name = getattr(ctx, "pending_scout_role_name", None)
    ctx.pending_scout_role_name = None
    pending_role_name_match_count = getattr(ctx, "pending_scout_role_name_match_count", None)
    ctx.pending_scout_role_name_match_count = None
    pending_selector_match_count = getattr(ctx, "pending_scout_selector_match_count", None)
    ctx.pending_scout_selector_match_count = None
    pending_selector_candidates = getattr(ctx, "pending_scout_selector_candidates", None)
    ctx.pending_scout_selector_candidates = None
    pending_input_value = ctx.pending_scout_input_value
    ctx.pending_scout_input_value = None
    if result.get("ok") and result.get("data"):
        data = result["data"]
        selector_candidates = _merge_selector_candidates(
            _selector_candidates_from_tool_data(data), pending_selector_candidates
        )
        selector = _selector_from_tool_data(data)
        typed_length = data.get("text_length", 0)
        url, _ = await _resolve_url_title(raw, ctx)
        result["data"] = {
            "executed_selector": selector,
            "typed_length": typed_length,
            "url": url,
        }
        has_landing_probe = (
            isinstance(selector, str) and bool(selector.strip()) and isinstance(typed_length, int) and typed_length > 0
        )
        demonstrated_action = current_demonstrated_action()
        if demonstrated_action is not None:
            field_value = demonstrated_action.readback
        elif has_landing_probe:
            field_value = await _read_scout_field_value(ctx, selector)
        else:
            field_value = None
        control_readonly, control_disabled = (
            await _probe_scout_control_state(ctx, selector) if has_landing_probe else (None, None)
        )
        is_readonly_or_disabled = bool(control_readonly) or bool(control_disabled)
        landing_failure = await _verify_scout_type_landed(
            ctx, selector=selector, typed_length=typed_length, prefetched_value=field_value
        )
        if landing_failure is not None and not is_readonly_or_disabled:
            return landing_failure
        _mark_pending_browser_interaction_observation(ctx, tool_name="type_text", url=url)
        role, accessible_name = await _resolve_scout_role_name(ctx, selector)
        if not (role and accessible_name):
            role, accessible_name = _prenav_role_name_for_selector(pending_role_name, selector)
        selector_match_count = (
            pending_selector_match_count[1]
            if isinstance(pending_selector_match_count, tuple)
            and len(pending_selector_match_count) == 2
            and pending_selector_match_count[0] == selector
            else None
        )
        role_name_match_count = (
            pending_role_name_match_count[3]
            if isinstance(pending_role_name_match_count, tuple)
            and len(pending_role_name_match_count) == 4
            and pending_role_name_match_count[:3] == (selector, role, accessible_name)
            else None
        )
        value_landed = (
            isinstance(typed_length, int)
            and typed_length > 0
            and isinstance(pending_input_value, str)
            and len(pending_input_value) == typed_length
        )
        input_id = f"input_{uuid.uuid4().hex}" if value_landed else ""
        input_value = pending_input_value if value_landed and isinstance(pending_input_value, str) else ""
        if is_readonly_or_disabled and isinstance(pending_input_value, str):
            settled_value = field_value
            if settled_value is not None and settled_value != pending_input_value:
                await asyncio.sleep(_TYPE_READBACK_SETTLE_SECONDS)
                settled_value = await _read_scout_field_value(ctx, selector)
            control_value_satisfied: bool | None = (
                settled_value == pending_input_value if settled_value is not None else None
            )
        else:
            control_value_satisfied = None
        _record_scouted_interaction(
            ctx,
            tool_name="type_text",
            selector=selector,
            selector_candidates=selector_candidates,
            selector_match_count=selector_match_count,
            source_url=source_url,
            result_url=url,
            typed_length=typed_length,
            input_id=input_id,
            input_value=input_value,
            role=role,
            accessible_name=accessible_name,
            role_name_match_count=role_name_match_count,
            control_readonly=control_readonly,
            control_disabled=control_disabled,
            control_value_satisfied=control_value_satisfied,
        )
        observation_step, page_evidence = await _register_scout_interaction_observation(
            ctx, tool_name="type_text", selector=selector, source_url=source_url, url=url
        )
        _attach_scout_observation_step(
            ctx,
            tool_name="type_text",
            selector=selector,
            observation_step=observation_step,
        )
        if observation_step is not None:
            result["observation_step"] = observation_step
            result["data"]["observation_step"] = observation_step
        if page_evidence is not None:
            _attach_scout_page_summary(ctx, result, page_evidence)
    return result


# composition_evidence caps a captured value_text at 240 chars, so a witness longer than that cannot
# match one and is only page text riding along in the trajectory.
_WITNESSED_READ_VALUE_MAX_CHARS = 240


def _sole_scalar_leaf(result: object) -> object | None:
    """The one scalar anywhere inside a result, or None if it holds none or more than one.

    A read that answers with a value often returns it wrapped — a one-key dict, a one-element list —
    and the wrapper says nothing about which element on the page carries it. More than one scalar
    means the read described a page instead of answering with a value, so the whole structure is
    walked; stopping early would call a shallow scalar sole while a deeper one went unseen.
    """
    found: object | None = None
    pending: list[object] = [result]
    while pending:
        current = pending.pop()
        if isinstance(current, (str, int, float)):
            if found is not None:
                return None
            found = current
        elif isinstance(current, dict):
            pending.extend(current.values())
        elif isinstance(current, (list, tuple, set)):
            pending.extend(current)
    return found


def _witnessed_scalar_value(result: object) -> str:
    """The scalar a read returned, so a later binding can find what still carries it."""
    scalar = _sole_scalar_leaf(result)
    if scalar is None or isinstance(scalar, bool):
        return ""
    text = str(scalar).strip()
    if not text or len(text) > _WITNESSED_READ_VALUE_MAX_CHARS:
        return ""
    # Redacted text cannot support the exact match this exists for, so a value redaction would alter
    # is dropped rather than kept in a form nothing can bind.
    if redact_raw_secrets_for_prompt(text) != text:
        return ""
    return text


def _record_scouted_read(
    ctx: AgentContext,
    *,
    expression: str,
    data: dict[str, Any],
    url: str,
    declared_output_path: str | None = None,
) -> ScoutedInteraction | None:
    """Keep a read the scout proved on the live page so authoring replays it instead of guessing a
    locator for a value it has already seen. A structured result is kept as readily as a scalar: the
    shape is what a later binding needs. Naming never gates keeping the evidence."""
    result = data.get("result")
    if not expression or result is None or result == "":
        return None
    if isinstance(result, (list, dict)) and not result:
        return None
    output_path = "output.scouted_read"
    witnessed = _witnessed_scalar_value(result)
    policy = ctx.request_policy
    requested: set[str] = set()
    if isinstance(policy, RequestPolicy):
        # Derivation's set, not the graded criteria projected to output_path: rekeying clears that
        # field while the criterion stays graded, so a witnessed value stayed anonymous and
        # completion verification had nothing for an outcome the scout had already seen.
        requested = requested_output_paths_for_derivation(ctx)
        named = sorted(path for path in requested if not is_canonical_request_slot_path(path))
        # A rekeyed requested output carries a digest instead of a word, which still keys the
        # producer to the criterion it has to satisfy. Reading into an anonymous path instead leaves
        # completion verification with no evidence for an outcome the scout already demonstrated.
        candidates = named or sorted(requested)
        # Owning the requested output takes a value the read actually observed, not merely being the
        # only path on offer: a read that came back holding no single value describes the page, and
        # promoting it leaves the run claiming an answer nothing witnessed.
        if len(candidates) == 1 and witnessed:
            output_path = candidates[0]
    # Counting candidates can only attribute a read when the turn requests a single output; a request
    # for several fields needs the reader to say which one it just read.
    if declared_output_path and (
        declared_output_path in requested or (not requested and declared_output_path.startswith("output."))
    ):
        output_path = declared_output_path
    # The same tool inspects a page and reads a value, so attribution by elimination promotes an
    # inspection to the requested output. Report what owning the output by declaration alone would
    # bind, so the cost of that rule is known before it decides anything.
    LOG.info(
        "ember_scouted_read_attribution",
        declared=bool(declared_output_path),
        attributed_by="declaration" if declared_output_path == output_path else "elimination",
        bound_output_path_present=bool(output_path),
        declaration_only_output_path_present=bool(declared_output_path),
        requested_output_count=len(requested),
        read_result_present=result is not None,
    )
    interaction: ScoutedInteraction = {
        "tool_name": "read_value",
        "read_expression": expression,
        "read_output_path": output_path,
        "read_output_path_source": "declared" if declared_output_path == output_path else "elimination",
        "read_result_shape": type(result).__name__,
    }
    if witnessed:
        interaction["read_result_value"] = witnessed
    if url:
        interaction["source_url"] = url
        interaction["result_url"] = url
    return _record_scout_trajectory_fact(ctx, interaction)


def _unread_requested_output_paths(ctx: AgentContext) -> list[str]:
    """Requested outputs no read has yet answered with a value.

    A read that only gathered candidates still names the path it was aiming at, so counting every
    read as a claim made probing indistinguishable from progress: the turn could inspect a tile
    repeatedly and reach authoring with nothing bound to the output it was asked for.
    """
    # The same set derivation binds and the offer names: rekeying clears a criterion's output_path while it stays
    # graded, so projecting the graded criteria alone loses the path the binder still owes (SKY-13226).
    requested = requested_output_paths_for_derivation(ctx)
    if not requested:
        return []
    claimed = {
        str(interaction.get("read_output_path") or "")
        for interaction in ctx.scout_trajectory
        if interaction.get("tool_name") == "read_value" and interaction.get("read_result_value") is not None
    }
    return sorted(requested - claimed)


async def _evaluate_post_hook(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    ctx.scout_observation_contract = None
    # Scrubbed before anything below records the read into the scout trajectory.
    result = scrub_secrets_from_structure(ctx, result)
    data = result.get("data")
    if not result.get("ok") or not isinstance(data, dict) or not data:
        return result
    data.pop("sdk_equivalent", None)
    if "url" not in data:
        url, _ = await _resolve_url_title(raw, ctx)
        if url:
            data["url"] = url
    url = str(data.get("url") or "")
    title = str(data.get("title") or "")
    if not title:
        _, title = await _resolve_url_title(raw, ctx)
    observation_step = _record_composition_page_observation(
        ctx,
        source_tool="evaluate",
        url=url,
        title=title,
        observed_data=data,
        append_to_flow=True,
        reached_via="auto",
    )
    if observation_step is not None:
        result["observation_step"] = observation_step
        data["observation_step"] = observation_step
    # The MCP response never echoes the expression; the pre-hook stashed it from the invocation.
    read_expression = ctx.pending_scout_read_expression or ""
    ctx.pending_scout_read_expression = None
    declared_output_path = ctx.pending_scout_read_output_path
    ctx.pending_scout_read_output_path = None
    recorded = _record_scouted_read(
        ctx,
        expression=read_expression,
        data=data,
        url=url,
        declared_output_path=declared_output_path,
    )
    if recorded is not None:
        LOG.info(
            "ember_scouted_read_recorded",
            read_result_present=bool(recorded.get("read_result_shape")),
            read_output_path_present=bool(recorded.get("read_output_path")),
            witnessed_value_kept=bool(recorded.get("read_result_value")),
            trajectory_len=len(ctx.scout_trajectory),
        )
        claimed_path = str(recorded.get("read_output_path") or "")
        if claimed_path.startswith("output.") and not recorded.get("read_result_value"):
            data["claimed_output_without_a_single_value"] = claimed_path
            data["requested_output_designation_capability"] = requested_output_designation_capability([claimed_path])
            LOG.info(
                "ember_scouted_read_claimed_output_without_value",
                read_output_path_present=bool(claimed_path),
                read_result_present=bool(recorded.get("read_result_shape")),
            )
    unread_requested = _unread_requested_output_paths(ctx)
    if unread_requested:
        data["requested_outputs_still_unread"] = unread_requested
        LOG.info("ember_requested_output_unread_after_read", unread_count=len(unread_requested))
    if _ember_authoring_capability(ctx).code_blocks and _code_only_has_target_page_evidence(data):
        ctx.code_only_target_page_evidence_seen = True
    await _attach_evaluate_page_facts(ctx, result, url=url)
    if data.get("claimed_output_without_a_single_value"):
        candidates = unbound_candidate_relations(ctx.flow_evidence)
        if candidates:
            data["requested_output_designation_candidates"] = [
                {"label": label, "value_text": value} for label, value in candidates
            ]
    await _widen_thin_evaluate_result(ctx, result, url=url)
    return result


_THIN_EVALUATE_RESULT_CHARS = 400


async def _widen_thin_evaluate_result(ctx: AgentContext, result: dict[str, Any], *, url: str) -> None:
    """Carry the page's visible text back when a read returned almost nothing.

    A narrow read that lands on the wrong one of several similarly named elements comes back short
    and plausible, and the next guess is narrow again. A page's whole visible text is usually the
    size of a few such reads, so answering the thin one with it ends the guessing.
    """
    data = result.get("data")
    if not isinstance(data, dict) or "page_visible_text" in data:
        return
    if len(json.dumps(data, default=str)) > _THIN_EVALUATE_RESULT_CHARS:
        return
    evidence = await _safe_composition_evidence(ctx, url, timeout_seconds=_DISCOVERY_PER_CALL_TIMEOUT_SECONDS)
    excerpt = (evidence or {}).get("visible_text_excerpt")
    if isinstance(excerpt, str) and excerpt.strip():
        data["page_visible_text"] = excerpt


async def _scroll_post_hook(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    if result.get("ok") and result.get("data"):
        data = result["data"]
        url, _ = await _resolve_url_title(raw, ctx)
        result["data"] = {
            "direction": data.get("direction", ""),
            "amount": data.get("pixels") or data.get("amount"),
            "url": url,
        }
    return result


async def _select_option_post_hook(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    _clear_pending_browser_interaction_observation(ctx)
    source_url = _consume_scout_source_url(ctx)
    pending_role_name = getattr(ctx, "pending_scout_role_name", None)
    ctx.pending_scout_role_name = None
    pending_role_name_match_count = getattr(ctx, "pending_scout_role_name_match_count", None)
    ctx.pending_scout_role_name_match_count = None
    pending_ambiguous = ctx.pending_scout_ambiguous
    ctx.pending_scout_ambiguous = None
    pending_selector_match_count = getattr(ctx, "pending_scout_selector_match_count", None)
    ctx.pending_scout_selector_match_count = None
    pending_selector_candidates = getattr(ctx, "pending_scout_selector_candidates", None)
    ctx.pending_scout_selector_candidates = None
    ctx.pending_scout_reanchor = None
    if result.get("ok") and result.get("data"):
        data = result["data"]
        selector_candidates = _merge_selector_candidates(
            _selector_candidates_from_tool_data(data), pending_selector_candidates
        )
        selector = _selector_from_tool_data(data)
        url, _ = await _resolve_url_title(raw, ctx)
        _mark_pending_browser_interaction_observation(ctx, tool_name="select_option", url=url)
        result["data"] = {
            "executed_selector": selector,
            "value": data.get("value", ""),
            "url": url,
        }
        role, accessible_name = _prenav_role_name_for_selector(pending_role_name, selector)
        if not (role and accessible_name):
            role, accessible_name = await _resolve_scout_role_name(ctx, selector)
        ambiguous = _prenav_ambiguity_for_selector(pending_ambiguous, selector)
        selector_match_count = (
            pending_selector_match_count[1]
            if isinstance(pending_selector_match_count, tuple)
            and len(pending_selector_match_count) == 2
            and pending_selector_match_count[0] == selector
            else None
        )
        role_name_match_count = (
            pending_role_name_match_count[3]
            if isinstance(pending_role_name_match_count, tuple)
            and len(pending_role_name_match_count) == 4
            and pending_role_name_match_count[:3] == (selector, role, accessible_name)
            else None
        )
        _record_scouted_interaction(
            ctx,
            tool_name="select_option",
            selector=selector,
            selector_candidates=selector_candidates,
            selector_match_count=selector_match_count,
            source_url=source_url,
            result_url=url,
            value=data.get("value", ""),
            role=role,
            accessible_name=accessible_name,
            role_name_match_count=role_name_match_count,
            ambiguous=ambiguous,
        )
        observation_step, page_evidence = await _register_scout_interaction_observation(
            ctx, tool_name="select_option", selector=selector, source_url=source_url, url=url
        )
        _attach_scout_observation_step(
            ctx,
            tool_name="select_option",
            selector=selector,
            observation_step=observation_step,
        )
        if observation_step is not None:
            result["observation_step"] = observation_step
            result["data"]["observation_step"] = observation_step
        if page_evidence is not None:
            _attach_scout_page_summary(ctx, result, page_evidence)
    return result


async def _drag_post_hook(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    _clear_pending_browser_interaction_observation(ctx)
    source_url = _consume_scout_source_url(ctx)
    pending_role_name = ctx.pending_scout_role_name
    pending_selector_candidates = ctx.pending_scout_selector_candidates
    _clear_pending_scout_selector_facts(ctx)
    if not (result.get("ok") and result.get("data")):
        return result
    data = result["data"]
    selector = str(data.get("source_selector") or "")
    target_selector = str(data.get("target_selector") or "")
    url, _ = await _resolve_url_title(raw, ctx)
    _mark_pending_browser_interaction_observation(ctx, tool_name="drag", url=url)
    result["data"] = {
        "source_selector": selector,
        "target_selector": target_selector,
        "mode": data.get("mode"),
        "url": url,
    }
    demonstrated_action = current_demonstrated_action()
    role, accessible_name = _prenav_role_name_for_selector(pending_role_name, selector)
    if not (role and accessible_name):
        role, accessible_name = await _resolve_scout_role_name(
            ctx, selector, allow_browser_read=demonstrated_action is None
        )
    target_role_name = (
        demonstrated_action.target_packet.get("role_name")
        if demonstrated_action and demonstrated_action.target_packet
        else None
    )
    if isinstance(target_role_name, dict):
        target_role = str(target_role_name.get("role") or "")
        target_name = str(target_role_name.get("accessible_name") or "")
    else:
        target_role, target_name = await _resolve_scout_role_name(
            ctx, target_selector, allow_browser_read=demonstrated_action is None
        )
    destination: ScoutedDragDestination = {"selector": target_selector}
    if target_role:
        destination["role"] = target_role
    if target_name:
        destination["accessible_name"] = target_name
    _record_scouted_interaction(
        ctx,
        tool_name="drag",
        selector=selector,
        selector_candidates=pending_selector_candidates,
        source_url=source_url,
        result_url=url,
        destination=destination,
        role=role,
        accessible_name=accessible_name,
    )
    observation_step, page_evidence = await _register_scout_interaction_observation(
        ctx, tool_name="drag", selector=selector, source_url=source_url, url=url
    )
    _attach_scout_observation_step(ctx, tool_name="drag", selector=selector, observation_step=observation_step)
    if observation_step is not None:
        result["observation_step"] = observation_step
        result["data"]["observation_step"] = observation_step
    if page_evidence is not None:
        _attach_scout_page_summary(ctx, result, page_evidence)
    return result


async def _hover_post_hook(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    _clear_pending_browser_interaction_observation(ctx)
    ctx.last_scout_act_observe_outcome = None
    ctx.last_scout_act_observe_packet = None
    source_url = _consume_scout_source_url(ctx)
    pending_role_name = ctx.pending_scout_role_name
    pending_selector_candidates = ctx.pending_scout_selector_candidates
    _clear_pending_scout_selector_facts(ctx)
    if not (result.get("ok") and result.get("data")):
        return result
    selector = str(result["data"].get("selector") or "")
    url, _ = await _resolve_url_title(raw, ctx)
    _mark_pending_browser_interaction_observation(ctx, tool_name="hover", url=url)
    result["data"] = {"selector": selector, "url": url}
    role, accessible_name = _prenav_role_name_for_selector(pending_role_name, selector)
    if not (role and accessible_name):
        role, accessible_name = await _resolve_scout_role_name(
            ctx, selector, allow_browser_read=current_demonstrated_action() is None
        )
    _record_scouted_interaction(
        ctx,
        tool_name="hover",
        selector=selector,
        selector_candidates=pending_selector_candidates,
        source_url=source_url,
        result_url=url,
        role=role,
        accessible_name=accessible_name,
    )
    observation_step, page_evidence = await _register_scout_interaction_observation(
        ctx, tool_name="hover", selector=selector, source_url=source_url, url=url
    )
    _attach_scout_observation_step(ctx, tool_name="hover", selector=selector, observation_step=observation_step)
    if observation_step is not None:
        result["observation_step"] = observation_step
        result["data"]["observation_step"] = observation_step
    if page_evidence is not None:
        _attach_scout_page_summary(ctx, result, page_evidence)
    return result


async def _press_key_post_hook(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    _clear_pending_browser_interaction_observation(ctx)
    source_url = _consume_scout_source_url(ctx)
    pending_role_name = getattr(ctx, "pending_scout_role_name", None)
    ctx.pending_scout_role_name = None
    pending_role_name_match_count = getattr(ctx, "pending_scout_role_name_match_count", None)
    ctx.pending_scout_role_name_match_count = None
    pending_ambiguous = getattr(ctx, "pending_scout_ambiguous", None)
    ctx.pending_scout_ambiguous = None
    pending_reanchor = getattr(ctx, "pending_scout_reanchor", None)
    ctx.pending_scout_reanchor = None
    pending_selector_match_count = getattr(ctx, "pending_scout_selector_match_count", None)
    ctx.pending_scout_selector_match_count = None
    pending_selector_candidates = getattr(ctx, "pending_scout_selector_candidates", None)
    ctx.pending_scout_selector_candidates = None
    if result.get("ok") and result.get("data"):
        data = result["data"]
        selector_candidates = _merge_selector_candidates(
            _selector_candidates_from_tool_data(data), pending_selector_candidates
        )
        selector = _selector_from_tool_data(data)
        url, _ = await _resolve_url_title(raw, ctx)
        _mark_pending_browser_interaction_observation(ctx, tool_name="press_key", url=url)
        result["data"] = {
            "key": data.get("key", ""),
            "executed_selector": selector,
            "url": url,
        }
        await _bind_login_credential_for_observed_url(ctx, url, result)
        role, accessible_name = _prenav_role_name_for_selector(pending_role_name, selector)
        if not (role and accessible_name):
            role, accessible_name = await _resolve_scout_role_name(ctx, selector)
        ambiguous = _prenav_ambiguity_for_selector(pending_ambiguous, selector)
        # Consume the optional uniqueness re-anchor without replacing a non-unique observed identity.
        _prenav_role_name_for_selector(pending_reanchor, selector)
        role_name_match_count = (
            pending_role_name_match_count[3]
            if isinstance(pending_role_name_match_count, tuple)
            and len(pending_role_name_match_count) == 4
            and pending_role_name_match_count[:3] == (selector, role, accessible_name)
            else None
        )
        _record_scouted_interaction(
            ctx,
            tool_name="press_key",
            selector=selector,
            selector_candidates=selector_candidates,
            selector_match_count=(
                pending_selector_match_count[1]
                if isinstance(pending_selector_match_count, tuple)
                and len(pending_selector_match_count) == 2
                and pending_selector_match_count[0] == selector
                else None
            ),
            source_url=source_url,
            result_url=url,
            key=data.get("key", ""),
            role=role,
            accessible_name=accessible_name,
            role_name_match_count=role_name_match_count,
            ambiguous=ambiguous,
        )
        observation_step, page_evidence = await _register_scout_interaction_observation(
            ctx, tool_name="press_key", selector=selector, source_url=source_url, url=url
        )
        _attach_scout_observation_step(
            ctx,
            tool_name="press_key",
            selector=selector,
            observation_step=observation_step,
        )
        if observation_step is not None:
            result["observation_step"] = observation_step
            result["data"]["observation_step"] = observation_step
        if page_evidence is not None:
            _attach_scout_page_summary(ctx, result, page_evidence)
    return result


def get_skyvern_mcp_alias_map() -> dict[str, str]:
    return {
        "get_workflow_knowledge": "skyvern_workflow_knowledge",
        "get_block_schema": "skyvern_block_schema",
        "validate_block": "skyvern_block_validate",
        "list_org_workflows": "skyvern_workflow_list",
        "get_org_workflow": "skyvern_workflow_get",
        "navigate_browser": "skyvern_navigate",
        "get_browser_screenshot": "skyvern_screenshot",
        "evaluate": "skyvern_evaluate",
        "click": "skyvern_click",
        "type_text": "skyvern_type",
        "scroll": "skyvern_scroll",
        "console_messages": "skyvern_console_messages",
        "select_option": "skyvern_select_option",
        "press_key": "skyvern_press_key",
        "drag": "skyvern_drag",
        "hover": "skyvern_hover",
        "wait_for_either_state": "skyvern_wait_for_either_state",
        # These frame and tab controls already use their user-facing MCP names.
        "skyvern_frame_list": "skyvern_frame_list",
        "skyvern_frame_switch": "skyvern_frame_switch",
        "skyvern_frame_main": "skyvern_frame_main",
        "skyvern_tab_list": "skyvern_tab_list",
        "skyvern_tab_new": "skyvern_tab_new",
        "skyvern_tab_switch": "skyvern_tab_switch",
        "skyvern_tab_close": "skyvern_tab_close",
        "list_workflow_schedules": "skyvern_schedule_list_for_workflow",
        "get_workflow_schedule": "skyvern_schedule_get",
        "create_workflow_schedule": "skyvern_schedule_create",
        "update_workflow_schedule": "skyvern_schedule_update",
        "enable_workflow_schedule": "skyvern_schedule_enable",
        "disable_workflow_schedule": "skyvern_schedule_disable",
        "cancel_workflow_schedule": "skyvern_schedule_cancel",
        "delete_workflow_schedule": "skyvern_schedule_delete",
        "list_browser_profiles": "skyvern_browser_profile_list",
        "get_browser_profile": "skyvern_browser_profile_get",
        "create_browser_profile": "skyvern_browser_profile_create",
        "list_workflow_runs": "skyvern_workflow_run_list",
    }


PENDING_PROPOSAL_FACT = (
    "this chat has a workflow change that is not saved yet, and only the saved version runs. The user saves the "
    "change by accepting it, or rejects it to keep the saved version."
)

_PENDING_PROPOSAL_SCHEDULE_ERROR = f"No schedule was created: {PENDING_PROPOSAL_FACT}"


async def _schedule_parameters_credential_pre_hook(
    params: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any] | None:
    # A schedule dispatches unattended runs of the saved definition, so it needs the same approval as a run now.
    parameters = params.get("parameters")
    schedule_id = params.get("workflow_schedule_id")
    has_masked_values = isinstance(parameters, dict) and SECRET_HEADER_MASK in parameters.values()
    if parameters is None or has_masked_values:
        schedule = (
            await app.DATABASE.schedules.get_workflow_schedule_by_id(
                workflow_schedule_id=schedule_id, organization_id=ctx.organization_id
            )
            if isinstance(schedule_id, str)
            else None
        )
        stored = (schedule.parameters if schedule is not None else None) or {}
        if parameters is None:
            parameters = stored
        else:
            # Read results mask every value, so a masked value sent back means "keep the stored one".
            parameters = {
                key: stored[key] if value == SECRET_HEADER_MASK else value
                for key, value in parameters.items()
                if value != SECRET_HEADER_MASK or key in stored
            }
            params["parameters"] = parameters
    workflow = (
        await app.DATABASE.workflows.get_workflow_by_permanent_id(
            workflow_permanent_id=ctx.workflow_permanent_id, organization_id=ctx.organization_id
        )
        if ctx.workflow_permanent_id
        else None
    )
    if workflow is None:
        credential_ids = _extract_credential_ids_from_tool_value(parameters or {})
        await choose_saved_credentials(ctx, credential_ids)
        error = _credential_run_approval_error(credential_ids, ctx.request_policy)
        return {"ok": False, "error": error} if error is not None else None
    gate = await run_credential_gate(
        ctx,
        workflow.workflow_definition,
        labels=None,
        run_parameters=parameters if isinstance(parameters, dict) else None,
        action="schedule the workflow",
        blocked_tool="workflow_schedule",
        # ADR 0038: a schedule runs unattended, so only an account the user picked or saved may bind.
        listing_admits_reads=False,
    )
    return {"ok": False, "error": gate.error} if gate.error is not None else None


async def _chat_has_pending_proposal(ctx: AgentContext) -> bool:
    if ctx.has_staged_proposal:
        return True
    # The chat row, not the turn's restore outcome: a restore can decline a proposal that stays pending.
    chat_id = ctx.workflow_copilot_chat_id if isinstance(ctx, EmberContext) else None
    if not chat_id:
        return False
    chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
        organization_id=ctx.organization_id,
        workflow_copilot_chat_id=chat_id,
    )
    return chat is not None and await proposal_is_displayable(
        chat.proposed_workflow,
        chat.workflow_permanent_id,
        ctx.organization_id,
    )


async def _create_workflow_schedule_pre_hook(
    params: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any] | None:
    if await _chat_has_pending_proposal(ctx):
        return {"ok": False, "error": _PENDING_PROPOSAL_SCHEDULE_ERROR}
    return await _schedule_parameters_credential_pre_hook(params, ctx)


async def _workflow_schedule_post_hook(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    _mask_schedule_parameter_values(result.get("data"))
    return result


def _mask_schedule_parameter_values(value: object) -> None:
    # Stored inputs can hold secrets this chat never saw, and the scrubber only knows values it has seen.
    if isinstance(value, dict):
        if "workflow_schedule_id" in value and isinstance(value.get("parameters"), dict):
            value["parameters"] = dict.fromkeys(value["parameters"], SECRET_HEADER_MASK)
        for item in value.values():
            _mask_schedule_parameter_values(item)
    elif isinstance(value, list):
        for item in value:
            _mask_schedule_parameter_values(item)


_RUN_LIST_FIELDS = ("run_id", "status", "created_at", "trigger_type", "parent_run_id")


async def _workflow_run_list_post_hook(
    result: dict[str, Any],
    raw: dict[str, Any],
    ctx: AgentContext,
) -> dict[str, Any]:
    result = await _workflow_schedule_post_hook(result, raw, ctx)
    data = result.get("data")
    if isinstance(data, dict) and isinstance(data.get("runs"), list):
        # A past run's outputs and failure reason can hold secrets this chat never saw, and the scrubber
        # only knows values it has seen, so a bulk listing leaves them out.
        data["runs"] = [
            {key: run[key] for key in _RUN_LIST_FIELDS if key in run} for run in data["runs"] if isinstance(run, dict)
        ]
    return result


_SCHEDULE_ROLE_DENIED_ERROR = (
    "Nothing was changed: your role can view schedules but can't change them. Ask an Admin to make this change."
)


def _schedule_denial_error(exc: HTTPException) -> str:
    if isinstance(exc.detail, dict) and exc.detail.get("error_code") == "workflow_folder_access_denied":
        return "Nothing was changed: ask a folder admin for edit access to this workflow's folder."
    message = exc.detail.get("message") if isinstance(exc.detail, dict) else exc.detail
    return f"Nothing was changed: {message}" if isinstance(message, str) and message else _SCHEDULE_ROLE_DENIED_ERROR


def _schedule_role_pre_hook(action: str, inner: PreHook | None) -> PreHook:
    # A route reached in-process or with the chat's key would not judge the chat user, so judge them here.
    async def pre_hook(params: dict[str, Any], ctx: AgentContext) -> dict[str, Any] | None:
        try:
            principal = await enforce_principal_role(get_request_principal(), action)
            # The cloud folder guard is installed on the HTTP routes, which an in-process write never passes through;
            # like it, check every resource the arguments name, not only the chat's workflow.
            await app.AGENT_FUNCTION.enforce_folder_access_for_references(
                principal, action, {**params, "workflow_permanent_id": ctx.workflow_permanent_id}
            )
        except HTTPException as exc:
            return {"ok": False, "error": _schedule_denial_error(exc)}
        return await inner(params, ctx) if inner is not None else None

    # The tool-surface fingerprint reads pre-hooks by qualified name; name the action and inner hook in it.
    pre_hook.__qualname__ = f"{pre_hook.__qualname__}[{action}:{getattr(inner, '__qualname__', None)}]"
    return pre_hook


async def _run_schedule_write(
    tool: Callable[..., Awaitable[dict[str, Any]]], ctx: AgentContext, args: dict[str, Any]
) -> dict[str, Any]:
    # Over HTTP the write would carry the chat user's API key and mark the schedule key-made, which refuses its runs
    # personal accounts; run in-process, the schedule is recorded as the chat's signed-in person.
    # Circular import: schedule_writes imports the routes package, which imports the Copilot agent and these hooks.
    from skyvern.forge.sdk.ember.schedule_writes import ChatRequestScheduleWrites, validation_errors

    # Another member steered or answered this turn, or recorded or added to the demonstration it replays, so the write is
    # not the starter's own request: it goes over HTTP with the turn's key, key-made for an API key and ownerless for the
    # dashboard's session key, so either way its runs get no personal accounts.
    # A context that cannot say whether it was steered is treated as steered.
    steered = not isinstance(ctx, EmberContext) or ctx.steered_by_another
    writes = None
    if not steered:
        organization = await app.DATABASE.organizations.get_organization(ctx.organization_id)
        if organization is None:
            return {"ok": False, "error": "Nothing was changed: this organization could not be loaded."}
        writes = ChatRequestScheduleWrites(organization)
    token = schedule_writes_override.set(writes)
    key_token = set_api_key_override(ctx.api_key) if steered else None
    try:
        return await tool(workflow_permanent_id=ctx.workflow_permanent_id, **args)
    # The shared tool turns every failure of its own call into a result, so this is argument validation, before a write.
    except ValidationError as exc:
        return {"ok": False, "error": f"Nothing was changed: invalid arguments {validation_errors(exc)}"}
    finally:
        if key_token is not None:
            reset_api_key_override(key_token)
        schedule_writes_override.reset(token)


def _in_process_schedule_write(
    tool: Callable[..., Awaitable[dict[str, Any]]], hidden: frozenset[str], inner: PreHook | None
) -> PreHook:
    # The write's result is returned as the pre-hook's refusal, so the adapter's dispatch, post-hook and timing log
    # never run for it; the post-hook is applied here instead.
    # The signature MCP registers the tool with, so arguments are checked as an MCP call would check them.
    validated_tool = validate_call(tool)

    async def pre_hook(params: dict[str, Any], ctx: AgentContext) -> dict[str, Any] | None:
        if inner is not None and (refusal := await inner(params, ctx)) is not None:
            return refusal
        args = {key: value for key, value in params.items() if key not in hidden}
        raw = await _run_schedule_write(validated_tool, ctx, args)
        try:
            return await _workflow_schedule_post_hook(mcp_to_ember(raw), raw, ctx)
        except Exception:  # noqa: BLE001 - fails closed like the adapter's post_hook_fails_closed path
            LOG.warning("Schedule write post-hook failed", tool=tool.__name__, exc_info=True)
            outcome = "reported success" if raw.get("ok") else "reported an error"
            return {
                "ok": False,
                "error": f"The schedule change reached the server, which {outcome}, but its result is withheld.",
            }

    pre_hook.__qualname__ = f"{pre_hook.__qualname__}[{tool.__name__}:{getattr(inner, '__qualname__', None)}]"
    return pre_hook


def _workflow_schedule_overlay(
    description: str,
    *,
    hide_params: frozenset[str] = frozenset(),
    param_patches: dict[str, dict[str, Any]] | None = None,
    pre_hook: PreHook | None = None,
    mutates: bool = True,
    role_action: str | None = None,
    in_process: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> SchemaOverlay:
    if mutates and role_action is None:
        raise ValueError("A schedule write overlay needs role_action so the chat user's role is checked")
    if in_process is not None and not mutates:
        raise ValueError("An in-process schedule write must be a mutating overlay so its role is checked")
    hidden = hide_params | {"workflow_permanent_id"}
    if in_process is not None:
        pre_hook = _in_process_schedule_write(in_process, hidden, pre_hook)
    return SchemaOverlay(
        description=description,
        hide_params=hidden,
        param_patches=param_patches or {},
        binds_chat_workflow=True,
        requires_run_authority=mutates,
        pre_hook=_schedule_role_pre_hook(role_action, pre_hook) if role_action is not None else pre_hook,
        post_hook=_workflow_schedule_post_hook,
        post_hook_fails_closed=True,
    )


_CREATE_BROWSER_PROFILE_DESCRIPTION = (
    "Save a new browser profile from a finished browser's cookies and storage, so later runs of a workflow "
    "that selects it start with that state. The name must come from the user; if the user gave none, ask. "
    "Names are unique in the organization, so list profiles with that name as search_key before creating. "
    "Pass exactly one source. browser_session_id: a session started with generate_browser_profile that has "
    "since closed; the profile holds that session's exact final state. workflow_run_id: a saved run of a "
    "workflow that persists its browser session; the profile copies that workflow's latest saved browser "
    "state at call time, not a snapshot of that run, so a later run of the workflow changes what is copied. "
    "After any failed create, list profiles with that name. "
    "Creating a profile does not select it. Set the workflow's browser_profile_id only when the user asked, "
    "and never to a profile found after a failed create unless the user confirms it."
)
_EVALUATE_DESCRIPTION = (
    "Execute JavaScript in the browser and return the result. Use it to inspect DOM state and read "
    "values. JavaScript run here can also change the page, but this tool records no scouted interaction, "
    "so a change made through it leaves nothing to author from -- act with the browser action tools and "
    "read with this one."
)


def _workflow_knowledge_topics_patch(hidden: set[str], notes_visible: bool) -> dict[str, Any]:
    topic_ids = [
        *(
            topic
            for topic in WORKFLOW_KNOWLEDGE_TOPIC_HEADERS
            if topic not in hidden and topic != NOTES_KNOWLEDGE_TOPIC
        ),
        CODE_BLOCK_RUNTIME_TOPIC,
        *([NOTES_KNOWLEDGE_TOPIC] if notes_visible else []),
    ]
    return {
        "anyOf": [
            {"type": "array", "items": {"type": "string", "enum": topic_ids}},
            {"type": "null"},
        ],
        "description": "Knowledge topic IDs to retrieve. Omit to list every topic.",
    }


_ACTION_TIMEOUT_PATCH: dict[str, Any] = {
    "description": (
        "Max time to wait for the element in ms. "
        f"Defaults to {DEFAULT_DIRECT_ACTION_TIMEOUT_MS} for deterministic selector-only/direct calls and "
        f"{DEFAULT_ACTION_TIMEOUT_MS} for AI/fallback paths."
    )
}

_EVALUATE_OVERLAY_TIMEOUT_SECONDS = outer_cap_seconds(DEFAULT_ACTION_TIMEOUT_MS)


def _normalized_authoring_capability(
    capability: AuthoringCapability | BlockAuthoringPolicy | str | None,
) -> AuthoringCapability:
    if isinstance(capability, AuthoringCapability):
        return capability
    return authoring_capability_from_policy(capability)


def _workflow_knowledge_description(capability: AuthoringCapability) -> str:
    topics_lead = (
        f"Topic {CODE_BLOCK_RUNTIME_TOPIC} covers the builtins, module shims, helpers, and page object a code "
        "block's Python may use, including which page calls are recorded as actions; omit"
        if capability.code_blocks
        else "Omit"
    )
    return (
        "Read authoritative Skyvern workflow concepts and authoring guidance. Use this before answering "
        "questions about workflow structure, parameters, execution, authoring patterns, or block selection. "
        f"{topics_lead} topics to list every available ID. Request only the relevant sections. For exact fields of a "
        "specific block type, use get_block_schema instead."
    )


def _block_schema_availability_note(
    capability: AuthoringCapability | BlockAuthoringPolicy | str | None = None,
) -> str:
    """Name the rejected types from the same table the schema pre-hook rejects on. The set depends on
    the turn's authoring capability, which a static prompt line cannot track."""
    banned = _banned_block_types_for_capability(_normalized_authoring_capability(capability))
    note = f"Unavailable for this turn and rejected on request: {', '.join(sorted(banned))}."
    # agent_step and computer_use are in no model's training data, so a turn that never lists block types would
    # not know they exist.
    if "agent_step" not in banned:
        note = (
            f"{note} Also available this turn: `agent_step`, {AGENT_STEP_BLOCK_SUMMARY}. It signs in with a saved "
            "login once a credential parameter is in its parameter_keys (the editor's Inputs) and `login` is in its "
            "tools."
        )
    if "computer_use" not in banned:
        note = f"{note} Also available this turn: `computer_use`, {COMPUTER_USE_BLOCK_SUMMARY}."
    return note


def _build_skyvern_mcp_overlays(
    capability: AuthoringCapability | BlockAuthoringPolicy | str | None = None,
    *,
    notes_visible: bool = False,
    browser_timezone_known: bool = False,
) -> dict[str, SchemaOverlay]:
    normalized_capability = _normalized_authoring_capability(capability)
    if browser_timezone_known:
        schedule_timing = (
            "Cadence must come from the user, never from an assumption. The IANA timezone is the one that the user "
            "named, or else the one of the browser that they are chatting from."
        )
    else:
        schedule_timing = (
            "Cadence and IANA timezone must come from the user; if either is missing, ask rather than assume UTC or "
            "local time."
        )
    overlays = {
        "get_workflow_knowledge": SchemaOverlay(
            description=_workflow_knowledge_description(normalized_capability),
            description_suffix=_block_schema_availability_note(capability),
            param_patches={
                "topics": _workflow_knowledge_topics_patch(
                    _capability_hidden_topics(normalized_capability), notes_visible
                )
            },
            pre_hook=_get_workflow_knowledge_pre_hook,
            post_hook=_get_workflow_knowledge_post_hook,
        ),
        "get_block_schema": SchemaOverlay(
            description=(
                "Get the schema for a workflow block type, or list the available types when block_type is omitted."
            ),
            description_suffix=_block_schema_availability_note(capability),
            pre_hook=_get_block_schema_pre_hook,
            post_hook=_get_block_schema_post_hook,
        ),
        "validate_block": SchemaOverlay(
            description=(
                "Check one workflow block definition, passed as a JSON string in block_json, against its block "
                "type's schema. It does not run the block. Returns field-level errors."
            ),
            hide_params=frozenset({"code_only"}),
            pre_hook=_validate_block_pre_hook,
            post_hook=_validate_block_post_hook,
        ),
        "list_org_workflows": SchemaOverlay(
            description=(
                "Search this organization's saved workflows. `search` matches workflow titles, workflow IDs, "
                "folder titles, and parameter keys, descriptions and default values; it does not match the URLs "
                "a workflow's blocks visit. Reach for it when the user refers to one of their existing workflows, "
                "or before building for a site the org may already automate. Pass the workflow_permanent_id -- "
                "not workflow_id -- to "
                "get_org_workflow for the full definition."
            ),
            hide_params=frozenset({"query"}),
        ),
        "get_org_workflow": SchemaOverlay(
            description=(
                "Read one saved workflow's full definition. workflow_id must be the wpid_... value that "
                "list_org_workflows returns as workflow_permanent_id; pass version=<n> for an earlier saved "
                "version. Use it to copy an existing workflow's structure into a new build. "
                "Read-only; it does not change the current draft."
            ),
            post_hook=_get_org_workflow_post_hook,
        ),
        "navigate_browser": SchemaOverlay(
            description=(
                "Navigate the browser to a URL. "
                "Use this to reset browser state or navigate to a starting page before running blocks."
            ),
            hide_params=frozenset({"session_id", "cdp_url"}),
            param_patches={
                "wait_until": {
                    "anyOf": [{"type": "string", "enum": list(VALID_WAIT_UNTIL)}, {"type": "null"}],
                    "description": "Wait condition. Use networkidle for JS-heavy pages",
                }
            },
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
            pre_hook=_navigate_pre_hook,
            post_hook=_navigate_post_hook,
        ),
        "get_browser_screenshot": SchemaOverlay(
            description=(
                "Take a screenshot of the current browser session. "
                "Returns a base64-encoded PNG image. "
                "Use this to see what the browser looks like after running blocks."
            ),
            hide_params=frozenset({"session_id", "cdp_url", "selector"}),
            forced_args={"inline": True},
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
            pre_hook=_screenshot_pre_hook,
            post_hook=_screenshot_post_hook,
        ),
        "evaluate": SchemaOverlay(
            description=_EVALUATE_DESCRIPTION,
            hide_params=frozenset({"session_id", "cdp_url"}),
            ember_params={
                "output_path": {
                    "type": "string",
                    "description": (
                        "The requested output this read fills, such as 'output.visitors'. Set it "
                        "whenever the expression reads a value the user asked for, so the workflow "
                        "returns that value under that name. Read each requested value in its own "
                        "call rather than one expression returning several. Naming a path says the "
                        "expression evaluates to that one value, which is what lets the workflow "
                        "find it again; an expression that gathers candidates is exploration, so "
                        "leave the path off and name it on the follow-up read of the value itself."
                    ),
                },
                BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM,
            },
            requires_browser=True,
            timeout=_EVALUATE_OVERLAY_TIMEOUT_SECONDS,
            pre_hook=_evaluate_pre_hook,
            post_hook=_evaluate_post_hook,
        ),
        "click": SchemaOverlay(
            description=(
                "Click an element in the browser by CSS selector or XPath, or by x/y coordinates. The click is instant and "
                "deterministic. Derive the selector from page evidence. When a shared "
                "class matches many elements (e.g. one button per result row), scope the "
                "selector to the specific item (its container or a unique attribute). If a "
                "selector does not resolve, inspect the page again and derive a better one."
            ),
            hide_params=frozenset({"session_id", "cdp_url", "button", "click_count", "intent"}),
            param_patches={"timeout": _ACTION_TIMEOUT_PATCH},
            forced_args={"selector_mode": "direct"},
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
            pre_hook=_click_pre_hook,
            post_hook=_click_post_hook,
        ),
        "type_text": SchemaOverlay(
            description=(
                "Type text into an input element with Skyvern's active input event strategy while "
                "targeting the supplied selector directly. Derive the selector from page evidence; "
                "if it does not resolve, "
                "inspect the page again and derive a better one. "
                "Optionally clear the field first. Use this for form filling. "
                "NEVER type a raw secret value (for example, a password) received in chat."
            ),
            # input_method is the Chrome-extension fill; its description names clear, intent and delay,
            # none of which this surface exposes under those names.
            hide_params=frozenset({"session_id", "cdp_url", "delay", "intent", "input_method"}),
            param_patches={"timeout": _ACTION_TIMEOUT_PATCH},
            forced_args={"selector_mode": "direct"},
            required_overrides=["text"],
            arg_transforms={"clear_first": "clear"},
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
            pre_hook=_type_text_pre_hook,
            post_hook=_type_text_post_hook,
        ),
        "scroll": SchemaOverlay(
            description=(
                "Scroll the page in a direction (up/down/left/right) by pixel amount, "
                "or scroll a specific element into view using intent or selector. "
                "Use this to reveal content below the fold."
            ),
            hide_params=frozenset({"session_id", "cdp_url"}),
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
            pre_hook=_scroll_pre_hook,
            post_hook=_scroll_post_hook,
        ),
        "console_messages": SchemaOverlay(
            description=(
                "Read what the current tab has logged since its page last loaded: console messages, including "
                "resources that failed to load, and uncaught JavaScript errors. Newest last. level='error' returns "
                "only errors. This is a read-only diagnostic tool."
            ),
            hide_params=frozenset({"session_id", "cdp_url", "clear"}),
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
            pre_hook=_console_messages_pre_hook,
        ),
        "select_option": SchemaOverlay(
            description=(
                "Select an option from a <select> dropdown. Provide the value to select and a "
                "CSS selector to target the element precisely. For free-text inputs, use "
                "type_text instead."
            ),
            hide_params=frozenset({"session_id", "cdp_url", "timeout", "intent"}),
            forced_args={"selector_mode": "direct"},
            required_overrides=["value"],
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
            pre_hook=_select_option_pre_hook,
            post_hook=_select_option_post_hook,
        ),
        "press_key": SchemaOverlay(
            description=(
                "Press a keyboard key (Enter, Tab, Escape, ArrowDown, etc.). "
                "Optionally focus an element first via CSS selector. "
                "Use for form submission, tab navigation, or closing dialogs."
            ),
            hide_params=frozenset({"session_id", "cdp_url", "intent"}),
            param_patches={"timeout": _ACTION_TIMEOUT_PATCH},
            required_overrides=["key"],
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
            pre_hook=_press_key_pre_hook,
            post_hook=_press_key_post_hook,
        ),
        "drag": SchemaOverlay(
            description=(
                "Drag one element and drop it onto another, such as a card onto a column or a file onto a "
                "drop zone. Both elements are CSS selectors. This cannot draw or follow a freehand path."
            ),
            hide_params=frozenset({"session_id", "cdp_url", "source_intent", "target_intent"}),
            param_patches={"timeout": _ACTION_TIMEOUT_PATCH},
            required_overrides=["source_selector", "target_selector"],
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
            pre_hook=_drag_pre_hook,
            post_hook=_drag_post_hook,
        ),
        "hover": SchemaOverlay(
            description=(
                "Move the pointer over an element and leave it there, such as a menu that opens on hover or a "
                "control that only appears while the pointer is over its row. `selector` is a CSS selector."
            ),
            hide_params=frozenset({"session_id", "cdp_url", "intent"}),
            param_patches={"timeout": _ACTION_TIMEOUT_PATCH},
            required_overrides=["selector"],
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
            pre_hook=_hover_pre_hook,
            post_hook=_hover_post_hook,
        ),
        "wait_for_either_state": SchemaOverlay(
            description=(
                "Find out which of two states the page settled into, such as a sign-in form or an already "
                "signed-in view, or a challenge or the page behind it. Returns as soon as either selector reaches "
                "`state`, with `matched_selector` naming the one that did, so you can branch on it without "
                "inspecting the page again."
            ),
            hide_params=frozenset({"session_id", "cdp_url"}),
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
            post_hook=_wait_for_either_state_post_hook,
        ),
        "skyvern_frame_list": SchemaOverlay(
            description="List all frames (including iframes) on the current page.",
            hide_params=frozenset({"session_id", "cdp_url"}),
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
        ),
        "skyvern_frame_switch": SchemaOverlay(
            description=(
                "Switch into an iframe, chosen by CSS selector, name or index, so later browser actions target "
                "elements inside it until you switch back to the main frame. The selection belongs to the tab it "
                "was made in; after changing tabs, return to that tab, switch back to the main frame, then switch in "
                "again."
            ),
            hide_params=frozenset({"session_id", "cdp_url"}),
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
        ),
        "skyvern_frame_main": SchemaOverlay(
            description=(
                "Switch back to the main page frame after working inside an iframe, so later browser actions "
                "target the main page again."
            ),
            hide_params=frozenset({"session_id", "cdp_url"}),
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
        ),
        "skyvern_tab_list": SchemaOverlay(
            description="List the open browser tabs. Listing changes nothing.",
            hide_params=frozenset({"session_id", "cdp_url"}),
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
        ),
        "skyvern_tab_new": SchemaOverlay(
            description=(
                "Open a new browser tab, navigating it to url when one is given, and make it the active tab. "
                f"Other tabs stay open. The browser holds at most {settings.BROWSER_MAX_PAGES_NUMBER} tabs; at "
                "that count the call fails and says so."
            ),
            hide_params=frozenset({"session_id", "cdp_url"}),
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
            pre_hook=_tab_new_pre_hook,
        ),
        "skyvern_tab_switch": SchemaOverlay(
            description=(
                "Make the tab named by tab_id (from skyvern_tab_list) or index the active tab that the other "
                "browser tools act on; the result reports the tab that is now active."
            ),
            hide_params=frozenset({"session_id", "cdp_url"}),
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
            pre_hook=_tab_switch_pre_hook,
        ),
        "skyvern_tab_close": SchemaOverlay(
            description=(
                "Close one browser tab, the one named by tab_id (from skyvern_tab_list) or index, or the active "
                "tab when neither is given. skyvern_tab_list reports which tab is active afterwards."
            ),
            hide_params=frozenset({"session_id", "cdp_url", "hand_back"}),
            ember_params={BROWSER_TARGET_PARAM_NAME: BROWSER_TARGET_PARAM},
            requires_browser=True,
        ),
        "list_workflow_runs": SchemaOverlay(
            description=(
                "List the saved runs of the workflow open in this chat, newest first. Ember test runs are "
                "left out, and so are child runs unless include_child_runs=true. Filter by status, e.g. "
                'status=["terminated"]. Read '
                "one run's blocks and failure with get_run_results(workflow_run_id=<run_id>)."
            ),
            # search_key and error_code match stored run values, so matching run IDs would confirm guessed secrets.
            hide_params=frozenset({"workflow_id", "search_key", "error_code"}),
            param_patches={
                "status": {
                    "anyOf": [
                        {"type": "array", "items": {"type": "string", "enum": [s.value for s in WorkflowRunStatus]}},
                        {"type": "null"},
                    ]
                }
            },
            binds_chat_workflow=True,
            binds_chat_workflow_param="workflow_id",
            post_hook=_workflow_run_list_post_hook,
            post_hook_fails_closed=True,
        ),
        "list_workflow_schedules": _workflow_schedule_overlay(
            "List the schedules of the workflow open in this chat, with each wfs_ ID. Check it before creating "
            "or changing a schedule, and again afterwards to confirm.",
            mutates=False,
        ),
        "get_workflow_schedule": _workflow_schedule_overlay(
            "Read one schedule of the workflow open in this chat by wfs_ ID, with its next run times.",
            mutates=False,
        ),
        "create_workflow_schedule": _workflow_schedule_overlay(
            f"Schedule the saved workflow open in this chat. {schedule_timing} Leave name unset unless the user "
            "gave one. Ask before duplicating a listed schedule. Cadence is a cron expression, interval_seconds, "
            "which runs a fixed elapsed interval counted from first_fire_at (cron cannot express an elapsed interval), "
            "or run_at to run once at the user's instant, given as ISO 8601 with the "
            "user's UTC offset. The result carries the saved schedule: its wfs_ ID, timezone, enabled state and "
            "next run, and for a one-time schedule its run_at and dispatch_status.",
            param_patches={
                "interval_seconds": {
                    "description": (
                        f"Run every N seconds (minimum {MIN_SCHEDULE_INTERVAL_SECONDS}), e.g. 259200 for every 72 "
                        "hours. Set exactly one of this, cron_expression or run_at."
                    )
                }
            },
            pre_hook=_create_workflow_schedule_pre_hook,
            role_action="workflow_schedule.create",
            in_process=skyvern_schedule_create,
        ),
        "update_workflow_schedule": _workflow_schedule_overlay(
            "Change a schedule by wfs_ ID, passing only the fields that change; parameters, name and paused "
            "state are kept. Send name or clear_name only when the user asks to rename it, even if the name "
            f"mentions the old time. Parameter values read back as {SECRET_HEADER_MASK}; send "
            f"{SECRET_HEADER_MASK} for a key to keep its stored "
            "value. A one-time schedule keeps run_at as its cadence and can change only until it fires. Ask which "
            "one when several could match.",
            hide_params=frozenset({"exact"}),
            param_patches={
                "interval_seconds": {
                    "description": (
                        f"New fixed interval in seconds (minimum {MIN_SCHEDULE_INTERVAL_SECONDS}); switches a cron "
                        "schedule."
                    )
                }
            },
            pre_hook=_schedule_parameters_credential_pre_hook,
            role_action="workflow_schedule.update",
            in_process=skyvern_schedule_update,
        ),
        "enable_workflow_schedule": _workflow_schedule_overlay(
            "Resume a paused schedule by wfs_ ID. Ask which one when several could match.",
            pre_hook=_schedule_parameters_credential_pre_hook,
            role_action="workflow_schedule.update",
            in_process=skyvern_schedule_enable,
        ),
        "disable_workflow_schedule": _workflow_schedule_overlay(
            "Pause a schedule by wfs_ ID without deleting it. Ask which one when several could match.",
            role_action="workflow_schedule.update",
            in_process=skyvern_schedule_disable,
        ),
        "cancel_workflow_schedule": _workflow_schedule_overlay(
            "Cancel a one-time schedule by wfs_ ID before it fires; it stays listed with dispatch_status canceled. "
            "Pause or delete a recurring schedule instead. Ask which one when several could match.",
            role_action="workflow_schedule.cancel",
            in_process=skyvern_schedule_cancel,
        ),
        "delete_workflow_schedule": _workflow_schedule_overlay(
            "Delete a schedule by wfs_ ID; irreversible. Pass force=true only when the user clearly asked to "
            "remove that schedule, then list schedules to confirm it is gone.",
            role_action="workflow_schedule.delete",
        ),
        "list_browser_profiles": SchemaOverlay(
            description=(
                "List this organization's saved browser profiles. search_key matches a substring of the name "
                "or description. Profile names are unique in the organization. Listing changes nothing."
            ),
        ),
        "get_browser_profile": SchemaOverlay(
            description="Read one saved browser profile by bp_ ID.",
        ),
        "create_browser_profile": SchemaOverlay(
            description=_CREATE_BROWSER_PROFILE_DESCRIPTION,
            requires_run_authority=True,
        ),
    }

    for name in get_skyvern_mcp_alias_map():
        overlays.setdefault(name, SchemaOverlay())
    for overlay in overlays.values():
        overlay.ember_params = {
            **overlay.ember_params,
            USER_FACING_REASON_PARAM: dict(USER_FACING_REASON_SCHEMA),
        }
    return overlays

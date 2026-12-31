"""Skyvern MCP workflow tools — CRUD and execution for Skyvern workflows.

Tools for listing, creating, updating, deleting, running, and monitoring
Skyvern workflows via the Skyvern HTTP API. These tools do not require a
browser session.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import inspect
import json
from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Awaitable, Callable, Literal
from urllib.parse import urlencode

import structlog
import yaml
from pydantic import Field

from skyvern.client.core.api_error import ApiError
from skyvern.client.errors import BadRequestError, NotFoundError
from skyvern.forge.sdk.workflow.block_notes import block_labels, carry_forward_block_notes
from skyvern.forge.sdk.workflow.code_block_steps import derive_code_block_steps
from skyvern.forge.sdk.workflow.models.parameter import (
    ParameterType,
    WorkflowParameterType,
    is_sensitive_workflow_parameter,
)
from skyvern.forge.sdk.workflow.response_value_caps import MCP_TRUNCATION_REASON, is_non_completed_envelope
from skyvern.schemas.run_enums import TERMINAL_STATUSES
from skyvern.schemas.runs import ProxyLocation
from skyvern.schemas.workflows import REFERENCE_CLEARED_WARNING_CODE, BlockType
from skyvern.schemas.workflows import WorkflowCreateYAMLRequest as WorkflowCreateYAMLRequestSchema
from skyvern.utils.yaml_loader import safe_load_no_dates

from ._common import ErrorCode, Timer, make_error, make_result
from ._session import get_skyvern
from ._validation import validate_folder_id, validate_run_id, validate_workflow_id, validate_workflow_run_id
from ._workflow_http import (
    coerce_timestamp,
    create_workflow_raw,
    get_workflow_by_id,
    get_workflow_run_block_artifacts,
    get_workflow_run_status,
    list_workflow_runs_raw,
    list_workflows_raw,
    retry_workflow_run_raw,
    update_workflow_folder_raw,
    update_workflow_raw,
)
from .response import (
    MCP_MAX_RESPONSE_BYTES,
    MCP_MAX_RESPONSE_CHARS,
    _response_size,
    _response_size_bytes,
    within_response_limits,
)

LOG = structlog.get_logger()
_SUMMARY_TOP_LEVEL_KEY_LIMIT = 8
_SUMMARY_SCALAR_PREVIEW_LIMIT = 3
_SUMMARY_DOWNLOAD_DETAIL_LIMIT = 20
_SUMMARY_DOWNLOAD_DETAIL_BUDGET_CHARS = 6_000
_SUMMARY_ARTIFACT_PREVIEW_LIMIT = 4
_SUMMARY_STRING_PREVIEW_LIMIT = 120
_SUMMARY_RECURSION_LIMIT = 10
_POINTER_MAX_LABELS = 20
_POINTER_LABEL_BUDGET_CHARS = 800
_SCREENSHOT_LIST_KEYS = frozenset({"task_screenshots", "workflow_screenshots", "screenshot_urls"})
_SCREENSHOT_ARTIFACT_ID_KEYS = frozenset({"task_screenshot_artifact_ids", "workflow_screenshot_artifact_ids"})

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _notes_kept_by_server(json_def: dict[str, Any] | None, yaml_def: str | None, saved: dict[str, Any]) -> list[str]:
    """Labels whose saved notes or description the server kept because the submitted definition omitted them."""
    try:
        submitted = json_def if json_def is not None else safe_load_no_dates(yaml_def or "")
    except yaml.YAMLError:
        return []
    submitted_blocks = (
        (submitted.get("workflow_definition") or {}).get("blocks") if isinstance(submitted, dict) else None
    )
    saved_blocks = (saved.get("workflow_definition") or {}).get("blocks")
    if not isinstance(submitted_blocks, list) or not isinstance(saved_blocks, list):
        return []
    return list(
        carry_forward_block_notes(
            copy.deepcopy(submitted_blocks), saved_blocks, same_step_labels=block_labels(submitted_blocks)
        )
    )


def _serialize_workflow(wf: Any) -> dict[str, Any]:
    """Pick the fields we expose from a Workflow.

    Accepts both a Fern-generated Workflow pydantic model and a plain dict
    parsed from a raw httpx JSON response. Uses Any to stay decoupled from
    Fern-generated client types.
    """
    status = _get_value(wf, "status")
    data: dict[str, Any] = {
        "workflow_permanent_id": _get_value(wf, "workflow_permanent_id"),
        "workflow_id": _get_value(wf, "workflow_id"),
        "title": _get_value(wf, "title"),
        "version": _get_value(wf, "version"),
        "status": str(status) if status else None,
        "description": _get_value(wf, "description"),
        "is_saved_task": _get_value(wf, "is_saved_task"),
        "folder_id": _get_value(wf, "folder_id"),
        "created_at": coerce_timestamp(_get_value(wf, "created_at")),
        "modified_at": coerce_timestamp(_get_value(wf, "modified_at")),
    }
    for optional_field in (
        "run_with",
        "code_version",
        "adaptive_caching",
        "browser_type",
        "reuse_browser_session",
        "mask_secrets",
        "build_source",
        "effective_default_engine",
    ):
        val = _get_value(wf, optional_field)
        if val is not None:
            data[optional_field] = val
    return data


def _code_block_warning_messages(wf: Any) -> list[str]:
    """The save response's block and field notices, one line per notice, for the tool result's warnings."""
    warnings = _get_value(wf, "code_block_warnings")
    return [_save_notice_message(warning) for warning in (warnings if isinstance(warnings, list) else [])]


def _save_notice_message(warning: Any) -> str:
    label = _get_value(warning, "block_label")
    message = _get_value(warning, "message")
    if label is None:
        return str(message)
    kind = "Block" if _get_value(warning, "code") == REFERENCE_CLEARED_WARNING_CODE else "Code block"
    return f"{kind} `{label}`: {message}"


def _serialize_workflow_full(wf: Any) -> dict[str, Any]:
    """Like _serialize_workflow but includes the full definition."""
    data = _serialize_workflow(wf)
    wf_def = _get_value(wf, "workflow_definition")
    if wf_def is None:
        return data
    if hasattr(wf_def, "model_dump"):
        try:
            data["workflow_definition"] = wf_def.model_dump(mode="json")
        except Exception:
            data["workflow_definition"] = str(wf_def)
    elif isinstance(wf_def, dict):
        data["workflow_definition"] = wf_def
    else:
        data["workflow_definition"] = str(wf_def)
    return data


_RUN_BROWSER_FIELDS = ("browser_seed_source", "browser_settings_receipt", "browser_type", "reuse_browser_session")
_COMPACT_ATTEMPT_FIELDS = ("attempt_number", "status", "error_codes", "retry_decision", "decision_reason")


def _add_retry_and_browser_fields(data: dict[str, Any], run: Any, *, compact: bool) -> None:
    """Add retry status and browser provenance. Read defensively: the typed SDK model or an older server may lack them.

    A compact payload lists `attempts` only once a retry has happened, without each attempt's failure text,
    to keep run lists small.
    """
    retry_pending = _get_value(run, "retry_pending")
    if retry_pending is not None:
        data["retry_pending"] = bool(retry_pending)
    for field in ("attempt", "next_attempt_at"):
        value = _get_value(run, field)
        if value is not None:
            data[field] = _jsonable(value)
    attempts = _jsonable(_get_value(run, "attempts"))
    if isinstance(attempts, list) and attempts:
        if not compact:
            data["attempts"] = attempts
        elif len(attempts) > 1:
            data["attempts"] = [
                {
                    key: attempt[key]
                    for key in _COMPACT_ATTEMPT_FIELDS
                    if isinstance(attempt, dict) and attempt.get(key) not in (None, [])
                }
                for attempt in attempts
            ]
    for field in _RUN_BROWSER_FIELDS:
        value = _get_value(run, field)
        if value is not None:
            data[field] = _jsonable(value)
    if _get_value(run, "start_fresh_browser") is True:
        data["start_fresh_browser"] = True


def _serialize_run(run: Any) -> dict[str, Any]:
    """Pick fields from a run response (GetRunResponse variant or WorkflowRunResponse).

    Run responses still come from Fern SDK models; unlike workflow CRUD, this
    path is not part of the raw dict bypass.
    """
    data: dict[str, Any] = {
        "run_id": run.run_id,
        "status": str(run.status) if run.status else None,
    }
    for field in (
        "run_type",
        "workflow_id",
        "workflow_permanent_id",
        "workflow_title",
        "step_count",
        "total_steps",
        "failure_reason",
        "recording_url",
        "app_url",
        "browser_session_id",
        "browser_profile_id",
        "run_with",
        "ai_fallback",
    ):
        val = getattr(run, field, None)
        if val is not None:
            data[field] = str(val) if not isinstance(val, (str, int, bool)) else val
    _add_retry_and_browser_fields(data, run, compact=False)

    if hasattr(run, "output") and run.output is not None:
        try:
            data["output"] = run.output.model_dump(mode="json") if hasattr(run.output, "model_dump") else run.output
        except Exception:
            data["output"] = str(run.output)

    for ts_field in ("created_at", "modified_at", "started_at", "finished_at", "queued_at"):
        val = getattr(run, ts_field, None)
        if val is not None:
            data[ts_field] = val.isoformat()

    script_run = getattr(run, "script_run", None)
    if script_run is not None:
        data["script_run"] = script_run.model_dump(mode="json") if hasattr(script_run, "model_dump") else script_run

    return data


def _get_value(obj: Any, key: str, default: Any = None) -> Any:
    """Read a field from raw workflow dicts or Fern models without enforcing requiredness.

    Workflow serializers are intentionally permissive here so response shaping
    does not fail when the backend adds or omits optional fields.
    """
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _api_error_body_message(body: Any) -> str:
    detail = _get_value(body, "detail")
    if isinstance(detail, str):
        return detail
    if detail is not None:
        return json.dumps(_jsonable(detail))
    if isinstance(body, str):
        return body
    if body is None:
        return "Bad request"
    try:
        return json.dumps(_jsonable(body))
    except TypeError:
        return str(body)


def _get_run_id(run: Any) -> str | None:
    return _get_value(run, "run_id") or _get_value(run, "workflow_run_id")


def _jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, tuple):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    return value


def _truncate_preview(value: Any) -> Any:
    value = _jsonable(value)
    if isinstance(value, str) and len(value) > _SUMMARY_STRING_PREVIEW_LIMIT:
        return f"{value[: _SUMMARY_STRING_PREVIEW_LIMIT - 3]}..."
    return value


def _is_scalarish(value: Any) -> bool:
    return value is None or isinstance(value, str | int | float | bool)


def _init_output_stats() -> dict[str, Any]:
    return {
        "has_extracted_information": False,
        "nested_screenshot_count": 0,
        "artifact_id_count": 0,
        "artifact_ids_preview": [],
    }


def _note_artifact_ids(stats: dict[str, Any], values: list[Any]) -> None:
    stats["artifact_id_count"] += len(values)
    preview = stats["artifact_ids_preview"]
    for value in values:
        if len(preview) >= _SUMMARY_ARTIFACT_PREVIEW_LIMIT:
            break
        value_str = str(value)
        if value_str not in preview:
            preview.append(value_str)


def _scan_output_value(value: Any, stats: dict[str, Any], depth: int = 0) -> None:
    # Callers pass a tree _jsonable already converted; converting per level would copy each subtree once per ancestor.
    if depth > _SUMMARY_RECURSION_LIMIT:
        return

    if isinstance(value, dict):
        payload_counts = not is_non_completed_envelope(value)
        for key, nested_value in value.items():
            if key == "extracted_information" and nested_value is not None and payload_counts:
                stats["has_extracted_information"] = True
            if key in _SCREENSHOT_LIST_KEYS and isinstance(nested_value, list):
                stats["nested_screenshot_count"] += len(nested_value)
            if key in _SCREENSHOT_ARTIFACT_ID_KEYS and isinstance(nested_value, list):
                _note_artifact_ids(stats, nested_value)
            _scan_output_value(nested_value, stats, depth + 1)
        return

    if isinstance(value, list):
        for item in value:
            _scan_output_value(item, stats, depth + 1)


def _summarize_output_value(output_value: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    if output_value is None:
        return {"present": False}, _init_output_stats()

    output_value = _jsonable(output_value)
    stats = _init_output_stats()
    _scan_output_value(output_value, stats)

    summary: dict[str, Any] = {"present": True}

    if isinstance(output_value, dict):
        top_level_keys = list(output_value.keys())
        summary["top_level_keys"] = top_level_keys[:_SUMMARY_TOP_LEVEL_KEY_LIMIT]
        if len(top_level_keys) > _SUMMARY_TOP_LEVEL_KEY_LIMIT:
            summary["top_level_key_count"] = len(top_level_keys)
        summary["block_output_count"] = len([key for key in top_level_keys if key != "extracted_information"])

        scalar_preview: dict[str, Any] = {}
        for key, value in output_value.items():
            if key == "extracted_information":
                continue
            if _is_scalarish(value):
                scalar_preview[key] = _truncate_preview(value)
            elif (
                isinstance(value, list)
                and value
                and len(value) <= _SUMMARY_SCALAR_PREVIEW_LIMIT
                and all(_is_scalarish(item) for item in value)
            ):
                scalar_preview[key] = [_truncate_preview(item) for item in value]
            if len(scalar_preview) >= _SUMMARY_SCALAR_PREVIEW_LIMIT:
                break
        if scalar_preview:
            summary["scalar_preview"] = scalar_preview
    elif isinstance(output_value, list):
        summary["item_count"] = len(output_value)
        if (
            output_value
            and len(output_value) <= _SUMMARY_SCALAR_PREVIEW_LIMIT
            and all(_is_scalarish(item) for item in output_value)
        ):
            summary["scalar_preview"] = [_truncate_preview(item) for item in output_value]
    else:
        summary["scalar_preview"] = _truncate_preview(output_value)

    summary["has_extracted_information"] = stats["has_extracted_information"]
    summary["nested_screenshot_count"] = stats["nested_screenshot_count"]
    summary["artifact_id_count"] = stats["artifact_id_count"]

    return summary, stats


# List rows carry no recording/screenshot/download/output fields at all, so a summary must
# omit a fact whose source key is absent rather than report it as false/0.
_MISSING = object()


def _download_detail(file_info: Any) -> dict[str, Any]:
    """Reduce a downloaded file to what makes it retrievable.

    The signed URL is the only field a caller cannot rebuild from the rest of a
    reduced payload, so a summary that drops it strands the file.
    """
    detail = {field: _jsonable(_get_value(file_info, field)) for field in ("url", "checksum", "filename")}
    return {key: value for key, value in detail.items() if value}


def _bounded_download_details(downloaded_files: list[Any]) -> list[dict[str, Any]]:
    """Keep whole download entries within a fixed share of the response budget.

    Signed URLs are long and a summary is also used per row in run lists, so the
    list is capped by characters as well as by entry count. ``downloaded_file_count``
    reports the true total when entries are left out.
    """
    details: list[dict[str, Any]] = []
    spent = 0
    for file_info in downloaded_files:
        if len(details) >= _SUMMARY_DOWNLOAD_DETAIL_LIMIT:
            break
        detail = _download_detail(file_info)
        if not detail:
            continue
        spent += _response_size(detail)
        if spent > _SUMMARY_DOWNLOAD_DETAIL_BUDGET_CHARS:
            break
        details.append(detail)
    return details


def _summarize_artifacts(
    run: Any,
    output_stats: dict[str, Any] | None,
    *,
    include_download_details: bool = False,
) -> dict[str, Any]:
    """Summarize a run's artifacts.

    ``include_download_details`` belongs to callers that drop ``downloaded_files``
    from their payload; a caller that keeps the field verbatim would otherwise
    carry every url and checksum twice.
    """
    missing = _MISSING
    downloaded_files_value = _get_value(run, "downloaded_files", missing)
    screenshot_urls_value = _get_value(run, "screenshot_urls", missing)
    recording_url_value = _get_value(run, "recording_url", missing)
    downloaded_files = [] if downloaded_files_value is missing else (_jsonable(downloaded_files_value) or [])
    screenshot_urls = [] if screenshot_urls_value is missing else (_jsonable(screenshot_urls_value) or [])

    summary: dict[str, Any] = {}
    if recording_url_value is not missing:
        summary["recording_available"] = bool(recording_url_value)
    if output_stats is not None:
        summary["artifact_id_count"] = output_stats["artifact_id_count"]
    if screenshot_urls_value is not missing:
        summary["workflow_screenshot_count"] = len(screenshot_urls)
    if downloaded_files_value is not missing:
        summary["downloaded_file_count"] = len(downloaded_files)

    filenames = [
        filename
        for filename in (_get_value(file_info, "filename") for file_info in downloaded_files)
        if isinstance(filename, str) and filename
    ]
    if filenames:
        summary["downloaded_file_names"] = filenames[:_SUMMARY_SCALAR_PREVIEW_LIMIT]

    if include_download_details:
        file_details = _bounded_download_details(downloaded_files)
        if file_details:
            summary["downloaded_files"] = file_details

    if output_stats and output_stats["artifact_ids_preview"]:
        summary["artifact_ids_preview"] = output_stats["artifact_ids_preview"]

    return summary


_DOWNLOAD_REFERENCE_FIELDS = ("downloaded_file_count", "downloaded_files")


def _download_reference(artifact_summary: Any) -> dict[str, Any]:
    if not isinstance(artifact_summary, dict):
        return {}
    return {field: artifact_summary[field] for field in _DOWNLOAD_REFERENCE_FIELDS if field in artifact_summary}


_RUN_LIST_DETAILS_HINT = (
    "Run rows do not include recording, screenshot, artifact or output details; an omitted field means "
    "unknown, not none. Call skyvern_workflow_status(run_id, verbosity='full') for a run's details."
)


_BLOCK_FAILURE_PREVIEW_COUNT = 3
# A truncation marker is ~200 bytes, so shorter strings are never worth replacing.
_MIN_MARKED_STRING_CHARS = 64
# Outputs above this lose their long strings before any smaller output (a summary, a note) does.
_LARGE_OUTPUT_BYTES = 10_000


def _failed_block_rows(run: Any) -> list[dict[str, Any]]:
    """The first errors row of each distinct failed block, in the order the run reported them."""
    errors = _jsonable(_get_value(run, "errors"))
    first_rows: dict[str, dict[str, Any]] = {}
    for error in errors if isinstance(errors, list) else []:
        if isinstance(error, dict) and isinstance(error.get("workflow_run_block_id"), str):
            first_rows.setdefault(error["workflow_run_block_id"], error)
    return list(first_rows.values())


async def _block_screenshot_url(row: dict[str, Any]) -> str | None:
    """The block's newest screenshot, picked the way the run view picks it; None when unavailable."""
    preferred = (
        ("screenshot_action", "screenshot_llm")
        if row.get("block_type") == BlockType.CODE
        else ("screenshot_llm", "screenshot_action")
    )
    try:
        artifacts = await get_workflow_run_block_artifacts(row["workflow_run_block_id"])
    except Exception:
        LOG.debug("Block screenshot lookup failed", workflow_run_block_id=row["workflow_run_block_id"], exc_info=True)
        return None
    for artifact_type in preferred:
        for artifact in artifacts:
            signed_url = artifact.get("signed_url")
            if artifact.get("artifact_type") == artifact_type and not artifact.get("archived") and signed_url:
                return str(signed_url)
    return None


def _long_strings(outputs: dict[str, Any]) -> list[tuple[int, Any, Any, str]]:
    """Every string inside ``outputs`` long enough to be worth a marker, as (size, container, key, output key)."""
    found: list[tuple[int, Any, Any, str]] = []
    stack: list[tuple[Any, Any, str]] = [(outputs, key, key) for key in outputs]
    while stack:
        container, key, output_key = stack.pop()
        value = container[key]
        if isinstance(value, str) and len(value) > _MIN_MARKED_STRING_CHARS:
            found.append((_response_size_bytes(value), container, key, output_key))
        elif isinstance(value, dict):
            stack.extend((value, nested_key, output_key) for nested_key in value)
        elif isinstance(value, list):
            stack.extend((value, index, output_key) for index in range(len(value)))
    return found


def _truncation_marker(original_size: int, hint: str) -> dict[str, Any]:
    return {
        "truncated": True,
        "reason": MCP_TRUNCATION_REASON,
        "original_size_bytes": original_size,
        "hint": hint,
    }


def _trim_outputs_to_fit(
    outputs: dict[str, Any],
    untrimmed_size: int,
    build_result: Callable[[dict[str, Any], str], dict[str, Any]],
    *,
    label: str,
    hint: str,
) -> dict[str, Any] | None:
    """Replace the largest values in ``outputs`` with markers until the built result fits, else None."""
    trimmed_outputs = copy.deepcopy(outputs)
    trimmed_keys: set[str] = set()

    def _warning() -> str:
        return (
            f"Replaced values in {label} {', '.join(k for k in outputs if k in trimmed_keys)} with "
            f"truncation markers so the response fits the MCP response size limit "
            f"({MCP_MAX_RESPONSE_CHARS} chars / {MCP_MAX_RESPONSE_BYTES} bytes). {hint}"
        )

    def _marker_size(original_size: int) -> int:
        return _response_size_bytes(_truncation_marker(original_size, hint))

    # Count the warning the trimmed result will carry; each newly trimmed key adds its name to it below.
    estimated_size = untrimmed_size + _response_size_bytes(_warning())
    original_sizes = {key: _response_size_bytes(value) for key, value in outputs.items()}
    if estimated_size - sum(original_sizes.values()) > MCP_MAX_RESPONSE_BYTES:
        return None
    current_sizes = dict(original_sizes)
    # What replacing each output's remaining long strings would still save, per output.
    string_savings = dict.fromkeys(outputs, 0)
    pending: list[tuple[int, int, Any, Any, str]] = []
    for size, container, slot_key, output_key in _long_strings(trimmed_outputs):
        saving = size - _marker_size(size)
        if saving > 0:
            pending.append((saving, size, container, slot_key, output_key))
            string_savings[output_key] += saving
    # Small outputs (a summary, a note) lose their strings only after every large output has.
    pending.sort(key=lambda entry: (original_sizes[entry[4]] > _LARGE_OUTPUT_BYTES, entry[0]))
    replaced_outputs: set[str] = set()

    while True:
        while pending and pending[-1][4] in replaced_outputs:
            pending.pop()
        # Long strings first, largest first, while replacing them could still make the response fit.
        # Otherwise the bulk is many small values, so replace the output holding the most of it.
        if pending and estimated_size - sum(string_savings.values()) <= MCP_MAX_RESPONSE_BYTES:
            saving, size, container, slot_key, output_key = pending.pop()
            container[slot_key] = _truncation_marker(size, hint)
            string_savings[output_key] -= saving
            current_sizes[output_key] -= saving
        else:
            whole_savings = {
                key: current_sizes[key] - _marker_size(original_sizes[key])
                for key in outputs
                if key not in replaced_outputs
            }
            worth_replacing = [key for key, whole_saving in whole_savings.items() if whole_saving > 0]
            if not worth_replacing:
                return None
            output_key = max(worth_replacing, key=lambda key: current_sizes[key] - string_savings[key])
            saving = whole_savings[output_key]
            trimmed_outputs[output_key] = _truncation_marker(original_sizes[output_key], hint)
            replaced_outputs.add(output_key)
            string_savings[output_key] = 0
        if output_key not in trimmed_keys:
            trimmed_keys.add(output_key)
            estimated_size += len(output_key.encode()) + 2
        estimated_size -= saving
        if estimated_size <= MCP_MAX_RESPONSE_BYTES:
            trimmed_result = build_result(trimmed_outputs, _warning())
            if within_response_limits(trimmed_result):
                return trimmed_result


def _serialize_run_summary(run: Any) -> dict[str, Any]:
    run_id = _get_run_id(run)
    run_type = _get_value(run, "run_type")
    if run_type is None and _get_value(run, "workflow_run_id"):
        run_type = "workflow_run"

    output_value = _get_value(run, "output", _MISSING)
    outputs_value = _get_value(run, "outputs", _MISSING)
    output_summary: dict[str, Any] | None = None
    output_stats: dict[str, Any] | None = None
    if output_value is not _MISSING or outputs_value is not _MISSING:
        if output_value is _MISSING or output_value is None:
            output_value = None if outputs_value is _MISSING else outputs_value
        output_summary, output_stats = _summarize_output_value(output_value)
    artifact_summary = _summarize_artifacts(run, output_stats, include_download_details=True)

    summary: dict[str, Any] = {
        "run_id": run_id,
        "status": str(_get_value(run, "status")) if _get_value(run, "status") is not None else None,
        "run_type": str(run_type) if run_type is not None else None,
        "created_at": _jsonable(_get_value(run, "created_at")),
        "trigger_type": _jsonable(_get_value(run, "trigger_type")),
        "copilot_session_id": _get_value(run, "copilot_session_id"),
        # An older self-hosted API returns only the old key.
        "ember_session_id": _get_value(run, "ember_session_id") or _get_value(run, "copilot_session_id"),
        "artifact_summary": artifact_summary or None,
        "output_summary": output_summary,
    }

    parent_run_id = _get_value(run, "parent_workflow_run_id")
    if parent_run_id:
        summary["parent_run_id"] = parent_run_id

    failure_reason = _get_value(run, "failure_reason")
    if failure_reason:
        summary["failure_reason"] = failure_reason

    run_with = _get_value(run, "run_with")
    if run_with:
        summary["run_with"] = run_with

    script_run = _get_value(run, "script_run")
    if script_run is not None:
        sr = _jsonable(script_run)
        if isinstance(sr, dict) and sr.get("ai_fallback_triggered") is not None:
            summary["ai_fallback_triggered"] = sr["ai_fallback_triggered"]

    workflow_title = _get_value(run, "workflow_title")
    if workflow_title:
        summary["workflow_title"] = workflow_title

    step_count = _get_value(run, "step_count")
    total_steps = _get_value(run, "total_steps")
    if step_count is not None:
        summary["step_count"] = step_count
    elif total_steps is not None:
        summary["total_steps"] = total_steps

    failed_blocks = _failed_block_rows(run)
    if failed_blocks:
        summary["block_failures"] = {"total": len(failed_blocks)}

    _add_retry_and_browser_fields(summary, run, compact=True)
    return {key: value for key, value in summary.items() if value is not None}


def _serialize_run_full(run: Any) -> dict[str, Any]:
    if not isinstance(run, dict):
        return _serialize_run(run)

    data: dict[str, Any] = {
        "run_id": _get_run_id(run),
        "status": str(_get_value(run, "status")) if _get_value(run, "status") is not None else None,
        "run_type": "workflow_run" if _get_value(run, "workflow_run_id") else _get_value(run, "run_type"),
    }

    for field in (
        "workflow_id",
        "workflow_title",
        "failure_reason",
        "recording_url",
        "screenshot_urls",
        "downloaded_files",
        "downloaded_file_urls",
        "parameters",
        "errors",
        "browser_session_id",
        "browser_profile_id",
        "run_with",
        "total_steps",
        "script_run",
        "ai_fallback",
    ):
        value = _get_value(run, field)
        if value is not None:
            data[field] = _jsonable(value)

    outputs = _get_value(run, "outputs")
    if outputs is not None:
        data["output"] = _jsonable(outputs)

    for ts_field in ("created_at", "modified_at", "started_at", "finished_at", "queued_at"):
        value = _get_value(run, ts_field)
        if value is not None:
            data[ts_field] = _jsonable(value)

    _add_retry_and_browser_fields(data, run, compact=False)
    return {key: value for key, value in data.items() if value is not None}


def _validate_definition_structure(json_def: dict[str, Any] | None, action: str) -> dict[str, Any] | None:
    """Validate required fields in a JSON workflow definition.

    Returns a make_result error dict if validation fails, or None if valid.
    Only validates JSON definitions — YAML is validated server-side.
    """
    if json_def is None:
        return None
    if not json_def.get("title"):
        return make_result(
            action,
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                "Workflow definition missing 'title' field",
                "Add a 'title' field to your workflow definition",
            ),
        )
    if not isinstance(json_def.get("workflow_definition"), dict):
        return make_result(
            action,
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                "Workflow definition missing 'workflow_definition' object",
                "Add a 'workflow_definition' object with a 'blocks' list",
            ),
        )
    return None


_CODE_V2_DEFAULTS: dict[str, Any] = {
    "code_version": 2,
    "run_with": "agent",
}
_DEFAULT_MCP_PROXY_LOCATION = ProxyLocation.RESIDENTIAL
_WORKFLOW_UPDATE_PRESERVED_TOP_LEVEL_FIELDS = (
    "description",
    "webhook_callback_url",
    "totp_verification_url",
    "totp_identifier",
    "persist_browser_session",
    "reuse_browser_session",
    "mask_secrets",
    "pin_saved_session_ip",
    "browser_profile_id",
    "browser_profile_key",
    "browser_type",
    "model",
    "is_saved_task",
    "max_screenshot_scrolls",
    "max_elapsed_time_minutes",
    "extra_http_headers",
    "cdp_connect_headers",
    "status",
    "run_with",
    "ai_fallback",
    "cache_key",
    "adaptive_caching",
    "generate_script_on_terminal",
    "run_sequentially",
    "sequential_key",
)
_WORKFLOW_UPDATE_PRESERVED_DEFINITION_FIELDS = ("retry_policy", "browser_settings", "completion_contract")


def _deep_merge(base: Any, override: Any) -> Any:
    """Recursively merge normalized JSON-like data over the raw payload.

    Unknown fields should survive normalization. Lists are merged by index so
    overlapping items keep raw unknown keys even if normalization changes the
    list length.
    """

    if isinstance(base, dict) and isinstance(override, dict):
        result = dict(base)
        for key, value in override.items():
            if key in result:
                result[key] = _deep_merge(result[key], value)
            else:
                result[key] = value
        return result

    if isinstance(base, list) and isinstance(override, list):
        merged: list[Any] = []
        for idx in range(max(len(base), len(override))):
            if idx < len(base) and idx < len(override):
                merged.append(_deep_merge(base[idx], override[idx]))
            elif idx < len(override):
                merged.append(override[idx])
            else:
                merged.append(base[idx])
        return merged

    return override


def _normalize_json_definition(raw: Any) -> dict[str, Any]:
    """Normalize JSON workflow definitions through the shared backend schema.

    The MCP tools post through raw HTTP so valid backend payloads are not
    rejected by stale Fern request unions. When the backend schema accepts the
    payload, merge its JSON-compatible normalization over the raw dict; when it
    does not, preserve the caller's raw dict for server-side validation.
    """

    if not isinstance(raw, dict):
        raise TypeError("Workflow definition JSON must be an object")
    if "title" not in raw:
        raise ValueError("Workflow definition missing 'title' field")
    if "workflow_definition" not in raw:
        raise ValueError("Workflow definition missing 'workflow_definition' object")

    if _has_runtime_definition_shape(raw.get("workflow_definition")):
        # An echoed GET payload is in runtime shape; convert before validation so block<->parameter
        # links survive instead of being lost to the raw-dict fallback below.
        raw = {**raw, "workflow_definition": _workflow_definition_to_authoring_shape(raw["workflow_definition"])}

    try:
        normalized = WorkflowCreateYAMLRequestSchema.model_validate(raw)
    except Exception as exc:
        # Internal schema is stricter than the API boundary — skip normalization
        # so unknown/future fields are not rejected by MCP before the backend can
        # decide.
        LOG.warning("Skipping text-prompt normalization; internal schema rejected payload", error=str(exc))
        return raw

    merged = _deep_merge(raw, normalized.model_dump(mode="json"))
    # The schema serializer masks header values; the backend must receive the caller's own values.
    for key in ("extra_http_headers", "cdp_connect_headers"):
        if key in raw:
            merged[key] = raw[key]
    return merged


def _make_invalid_json_definition_error(exc: Exception) -> dict[str, Any]:
    return make_error(
        ErrorCode.INVALID_INPUT,
        f"Invalid JSON definition: {exc}",
        "Provide a valid JSON object for the workflow definition",
    )


def _load_definition_dict(definition: str, fmt: str) -> tuple[dict[str, Any] | None, str | None]:
    """Best-effort parse of a workflow definition into a mutable dict.

    Used only for tool-side default injection. On parse failure, returns
    ``(None, None)`` so the caller can preserve existing server-side validation
    behavior.
    """

    def _as_dict(value: Any, parsed_format: str) -> tuple[dict[str, Any] | None, str | None]:
        return (value, parsed_format) if isinstance(value, dict) else (None, None)

    if fmt == "json":
        try:
            return _as_dict(json.loads(definition), "json")
        except (json.JSONDecodeError, TypeError):
            return None, None

    if fmt == "yaml":
        try:
            return _as_dict(safe_load_no_dates(definition), "yaml")
        except yaml.YAMLError:
            return None, None

    try:
        return _as_dict(json.loads(definition), "json")
    except (json.JSONDecodeError, TypeError):
        try:
            return _as_dict(safe_load_no_dates(definition), "yaml")
        except yaml.YAMLError:
            return None, None


def _dump_definition_dict(raw: dict[str, Any], parsed_format: str) -> str:
    def _coerce_enums(value: Any) -> Any:
        if isinstance(value, Enum):
            return value.value
        if isinstance(value, dict):
            return {key: _coerce_enums(item) for key, item in value.items()}
        if isinstance(value, list):
            return [_coerce_enums(item) for item in value]
        return value

    raw = _coerce_enums(raw)
    if parsed_format == "json":
        return json.dumps(raw)
    return yaml.safe_dump(raw, sort_keys=False)


def _inject_missing_top_level_defaults(definition: str, fmt: str, defaults: dict[str, Any]) -> str:
    """Inject missing top-level keys for JSON or YAML workflow definitions."""

    raw, parsed_format = _load_definition_dict(definition, fmt)
    if raw is None or parsed_format is None:
        return definition

    changed = False
    for key, value in defaults.items():
        if key not in raw:
            raw[key] = value
            changed = True

    return _dump_definition_dict(raw, parsed_format) if changed else definition


def _collect_code_block_labels(blocks: Any) -> frozenset[str]:
    if not isinstance(blocks, list):
        return frozenset()
    return frozenset(
        block["label"]
        for block in _iter_blocks_flat(blocks)
        if block.get("block_type") == "code" and isinstance(block.get("label"), str)
    )


def _inject_code_block_prompt_defaults(definition: str, fmt: str, existing_code_labels: frozenset[str]) -> str:
    """Default `prompt` to "" on new code blocks, matching the editor's new-block default.

    A non-null prompt is what makes the frontend render the code-first (new) code block
    experience; the empty string is runtime-neutral (all backend prompt checks are truthiness
    based). Blocks whose label is in `existing_code_labels`, or that carry an explicit prompt
    value (including null), are left untouched so existing legacy blocks are never migrated.
    """
    raw, parsed_format = _load_definition_dict(definition, fmt)
    if raw is None or parsed_format is None:
        return definition
    workflow_definition = raw.get("workflow_definition")
    blocks = workflow_definition.get("blocks") if isinstance(workflow_definition, dict) else None
    if not isinstance(blocks, list):
        return definition

    changed = False
    for block in _iter_blocks_flat(blocks):
        if (
            block.get("block_type") == "code"
            and "prompt" not in block
            and block.get("label") not in existing_code_labels
        ):
            block["prompt"] = ""
            changed = True

    return _dump_definition_dict(raw, parsed_format) if changed else definition


def _inject_code_block_derived_steps(definition: str, fmt: str) -> str:
    """Rebuild `steps` from `code` on code-first blocks (non-null prompt), discarding any submitted steps.
    Legacy blocks (null/absent prompt) are left untouched, so this composes with the prompt-default
    injection's migration guarantees."""
    raw, parsed_format = _load_definition_dict(definition, fmt)
    if raw is None or parsed_format is None:
        return definition
    workflow_definition = raw.get("workflow_definition")
    blocks = workflow_definition.get("blocks") if isinstance(workflow_definition, dict) else None
    if not isinstance(blocks, list):
        return definition

    changed = False
    for block in _iter_blocks_flat(blocks):
        if block.get("block_type") != "code" or block.get("prompt") is None:
            continue
        code = block.get("code")
        if not isinstance(code, str):
            continue
        derived = derive_code_block_steps(code)
        if (derived or block.get("steps")) and block.get("steps") != derived:
            block["steps"] = derived
            changed = True

    return _dump_definition_dict(raw, parsed_format) if changed else definition


async def _inject_workflow_update_code_block_prompt_defaults(
    definition: str,
    fmt: str,
    fetch_existing: Callable[[], Awaitable[dict[str, Any]]],
) -> str:
    """Apply the new-code-block prompt default on update, only for labels new to the workflow."""

    raw, parsed_format = _load_definition_dict(definition, fmt)
    if raw is None or parsed_format is None:
        return definition

    existing = await fetch_existing()
    existing_definition = existing.get("workflow_definition")
    existing_blocks = existing_definition.get("blocks") if isinstance(existing_definition, dict) else None
    return _inject_code_block_prompt_defaults(definition, fmt, _collect_code_block_labels(existing_blocks))


async def _inject_workflow_update_proxy_default(
    definition: str,
    fmt: str,
    fetch_existing: Callable[[], Awaitable[dict[str, Any]]],
) -> str:
    """Preserve or default workflow proxy location when MCP update omits it."""

    raw, parsed_format = _load_definition_dict(definition, fmt)
    if raw is None or parsed_format is None or "proxy_location" in raw:
        return definition

    existing_workflow = await fetch_existing()
    raw["proxy_location"] = existing_workflow.get("proxy_location") or _DEFAULT_MCP_PROXY_LOCATION
    return _dump_definition_dict(raw, parsed_format)


async def _inject_workflow_update_top_level_settings(
    definition: str,
    fmt: str,
    fetch_existing: Callable[[], Awaitable[dict[str, Any]]],
) -> str:
    """Preserve workflow-level settings that schema defaults would otherwise clobber."""

    raw, parsed_format = _load_definition_dict(definition, fmt)
    if raw is None or parsed_format is None:
        return definition

    missing_fields = [field for field in _WORKFLOW_UPDATE_PRESERVED_TOP_LEVEL_FIELDS if field not in raw]
    if not missing_fields:
        return definition

    existing_workflow = await fetch_existing()
    changed = False
    for field in missing_fields:
        # Key-presence check (not `is not None`): a stored explicit None must survive omission too.
        if field in existing_workflow:
            raw[field] = existing_workflow[field]
            changed = True

    return _dump_definition_dict(raw, parsed_format) if changed else definition


async def _inject_workflow_update_definition_settings(
    definition: str,
    fmt: str,
    fetch_existing: Callable[[], Awaitable[dict[str, Any]]],
) -> str:
    """Keep the saved retry_policy, browser_settings and completion_contract when an update omits them; null clears.

    Normalization writes an explicit null for every omitted key, and the server reads null as "clear".
    """

    raw, parsed_format = _load_definition_dict(definition, fmt)
    if raw is None or parsed_format is None:
        return definition
    inner = raw.get("workflow_definition")
    if not isinstance(inner, dict):
        return definition

    missing_fields = [field for field in _WORKFLOW_UPDATE_PRESERVED_DEFINITION_FIELDS if field not in inner]
    if not missing_fields:
        return definition

    existing_definition = (await fetch_existing()).get("workflow_definition")
    if not isinstance(existing_definition, dict):
        return definition
    changed = False
    for field in missing_fields:
        if existing_definition.get(field) is not None:
            inner[field] = existing_definition[field]
            changed = True

    return _dump_definition_dict(raw, parsed_format) if changed else definition


# Parameter types that are auto-managed (credentials and secrets set via the UI) and should
# always be preserved from the existing workflow during MCP updates, regardless of what the
# caller sends. These should NEVER be modifiable via MCP — only via the UI credential picker.
# Derived from the enum to stay in sync when new secret types are added.
_AUTO_MANAGED_PARAMETER_TYPES = frozenset(pt.value for pt in ParameterType if pt.is_secret_or_credential())
_PROTECTED_WORKFLOW_PARAMETER_TYPES = frozenset(pt.value for pt in WorkflowParameterType if pt.is_credential_type())
# Intentional explicit allowlist (not enum-derived): a new WorkflowParameterType is auto-wired
# only after it is added here, so a future sensitive type is never eligible by default. Add new
# non-credential types when introduced.
_AUTO_WIRE_WORKFLOW_PARAMETER_TYPES = frozenset(
    {
        WorkflowParameterType.STRING.value,
        WorkflowParameterType.INTEGER.value,
        WorkflowParameterType.FLOAT.value,
        WorkflowParameterType.BOOLEAN.value,
        WorkflowParameterType.JSON.value,
        WorkflowParameterType.FILE_URL.value,
    }
)
# Login-capable credential types — subset of protected params that carry username/password data.
# Derived from the enum to stay in sync when new login-capable types are added.
_LOGIN_CREDENTIAL_PARAMETER_TYPES = frozenset(pt.value for pt in ParameterType if pt.is_login_credential())

# Runtime-only fields returned by GET /api/v1/workflows/{id} that must be stripped before
# re-injecting parameters into a YAML/JSON definition.  Uses a suffix-based deny-list so
# new parameter types with the standard *_parameter_id / workflow_id / timestamp pattern
# are handled automatically.
_RUNTIME_FIELD_SUFFIXES = ("_parameter_id", "_at")
# workflow_id is the only runtime field not caught by the suffix rules above.
_RUNTIME_EXACT_FIELDS = frozenset({"workflow_id"})


def _strip_runtime_fields(param: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of *param* with runtime-only fields removed."""
    return {
        k: v
        for k, v in param.items()
        if k not in _RUNTIME_EXACT_FIELDS and not any(k.endswith(s) for s in _RUNTIME_FIELD_SUFFIXES)
    }


def _parameter_to_authoring_shape(param: Any) -> dict[str, Any] | None:
    """Convert one runtime parameter dict to its authoring shape, or None to drop it.

    Auto-generated output parameters are regenerated (and rejected if author-supplied) by the
    converter, so they are dropped. Context parameters carry a resolved ``source`` object at
    runtime but the authoring schema wants ``source_parameter_key``.
    """
    if not isinstance(param, dict):
        return param
    if param.get("parameter_type") == ParameterType.OUTPUT.value:
        return None
    authoring = _strip_runtime_fields(param)
    source = authoring.get("source")
    if isinstance(source, dict) and source.get("key"):
        authoring.pop("source", None)
        authoring.setdefault("source_parameter_key", source["key"])
    return authoring


def _block_to_authoring_shape(block: Any) -> Any:
    """Convert one runtime block dict to its authoring shape, recursing into ``loop_blocks``.

    Runtime blocks expose resolved ``parameters`` objects plus an ``output_parameter`` and (for
    loops) a resolved ``loop_over`` object; the authoring schema uses ``parameter_keys``, carries no
    output parameter, and references the loop source via ``loop_over_parameter_key``. Without this
    inverse, a get -> edit -> update round trip silently drops non-credential block<->parameter links.
    """
    if not isinstance(block, dict):
        return block
    authoring = dict(block)
    label = authoring.get("label")
    output_key = f"{label}_output" if isinstance(label, str) else None

    resolved = authoring.pop("parameters", None)
    authoring.pop("output_parameter", None)
    if isinstance(resolved, list):
        derived = [
            param["key"]
            for param in resolved
            if isinstance(param, dict) and param.get("key") and param.get("key") != output_key
        ]
        if derived or authoring.get("block_type") == "code":
            existing = [k for k in (authoring.get("parameter_keys") or []) if isinstance(k, str)]
            authoring["parameter_keys"] = existing + [k for k in derived if k not in existing]

    loop_over = authoring.get("loop_over")
    if isinstance(loop_over, dict):
        authoring.pop("loop_over", None)
        if loop_over.get("key"):
            authoring.setdefault("loop_over_parameter_key", loop_over["key"])
    elif loop_over is None and "loop_over" in authoring:
        authoring.pop("loop_over", None)

    loop_blocks = authoring.get("loop_blocks")
    if isinstance(loop_blocks, list):
        authoring["loop_blocks"] = [_block_to_authoring_shape(child) for child in loop_blocks]

    return authoring


def _block_authoring_parameter_keys(block: dict[str, Any]) -> list[str]:
    """The block's parameter links as authoring keys, read from either an explicit ``parameter_keys``
    list (authoring shape) or the resolved ``parameters`` objects (runtime shape returned by GET),
    excluding the block's own auto ``{label}_output``."""
    label = block.get("label")
    output_key = f"{label}_output" if isinstance(label, str) else None
    keys: list[str] = [k for k in (block.get("parameter_keys") or []) if isinstance(k, str)]
    seen = set(keys)
    for param in block.get("parameters") or []:
        if isinstance(param, dict):
            key = param.get("key")
            if isinstance(key, str) and key != output_key and key not in seen:
                keys.append(key)
                seen.add(key)
    return keys


def _workflow_definition_to_authoring_shape(wf_def: Any) -> Any:
    """Convert a runtime ``workflow_definition`` dict (as returned by GET) to the authoring shape the
    create/update path consumes. Inverse of the relevant parts of ``convert_workflow_definition``.
    """
    if not isinstance(wf_def, dict):
        return wf_def
    authoring = dict(wf_def)
    params = authoring.get("parameters")
    if isinstance(params, list):
        converted = [shaped for shaped in (_parameter_to_authoring_shape(p) for p in params) if shaped is not None]
        authoring["parameters"] = converted
    blocks = authoring.get("blocks")
    if isinstance(blocks, list):
        authoring["blocks"] = [_block_to_authoring_shape(block) for block in blocks]
    return authoring


def _has_runtime_definition_shape(wf_def: Any) -> bool:
    """Whether a ``workflow_definition`` carries runtime-only fields, so it needs authoring conversion."""
    if not isinstance(wf_def, dict):
        return False
    params = wf_def.get("parameters")
    if isinstance(params, list):
        for param in params:
            if isinstance(param, dict) and (
                param.get("parameter_type") == ParameterType.OUTPUT.value or isinstance(param.get("source"), dict)
            ):
                return True

    def _block_has_runtime(block: Any) -> bool:
        if not isinstance(block, dict):
            return False
        if (
            isinstance(block.get("parameters"), list)
            or "output_parameter" in block
            or isinstance(block.get("loop_over"), dict)
        ):
            return True
        loop_blocks = block.get("loop_blocks")
        return isinstance(loop_blocks, list) and any(_block_has_runtime(child) for child in loop_blocks)

    blocks = wf_def.get("blocks")
    return isinstance(blocks, list) and any(_block_has_runtime(block) for block in blocks)


def _is_protected_update_parameter(param: Any) -> bool:
    """Return True when *param* should be preserved from the existing workflow.

    This includes:
    - Secret/credential parameter types managed directly by the UI.
    - Workflow input parameters whose type is `credential_id`, where the
      selected credential lives in `default_value`.
    """
    if not isinstance(param, dict):
        return False

    key = param.get("key")
    parameter_type = param.get("parameter_type")
    if not key or not parameter_type:
        return False
    if parameter_type in _AUTO_MANAGED_PARAMETER_TYPES:
        return True
    return (
        parameter_type == ParameterType.WORKFLOW.value
        and param.get("workflow_parameter_type") in _PROTECTED_WORKFLOW_PARAMETER_TYPES
    )


def _is_login_credential_reference(param: dict[str, Any]) -> bool:
    """Return True when *param* represents a credential reference usable by login blocks."""

    parameter_type = param.get("parameter_type")
    if not parameter_type:
        return False
    if parameter_type in _LOGIN_CREDENTIAL_PARAMETER_TYPES:
        return True
    return (
        parameter_type == ParameterType.WORKFLOW.value
        and param.get("workflow_parameter_type") in _PROTECTED_WORKFLOW_PARAMETER_TYPES
    )


def _iter_blocks_flat(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return all block dicts from a block list, recursing into for_loop nested blocks."""
    result: list[dict[str, Any]] = []
    for block in blocks:
        if not isinstance(block, dict):
            continue
        result.append(block)
        loop_blocks = block.get("loop_blocks")
        if isinstance(loop_blocks, list):
            result.extend(_iter_blocks_flat(loop_blocks))
    return result


def _auto_wire_code_block_parameter_keys(
    raw_definition: dict[str, Any],
    excluded_keys: set[str],
    skip_labels: frozenset[str] = frozenset(),
) -> bool:
    wf_def = raw_definition.get("workflow_definition")
    if not isinstance(wf_def, dict):
        return False

    parameters = wf_def.get("parameters")
    ordered_keys: list[str] = []
    eligible_by_key: dict[str, bool] = {}
    for parameter in parameters if isinstance(parameters, list) else []:
        if not isinstance(parameter, dict):
            continue
        key = parameter.get("key")
        if not isinstance(key, str) or not key:
            continue
        eligible = (
            parameter.get("parameter_type") == ParameterType.WORKFLOW.value
            and parameter.get("workflow_parameter_type") in _AUTO_WIRE_WORKFLOW_PARAMETER_TYPES
            and not is_sensitive_workflow_parameter(parameter)
            and key not in excluded_keys
        )
        if key not in eligible_by_key:
            ordered_keys.append(key)
            eligible_by_key[key] = eligible
        else:
            eligible_by_key[key] = eligible_by_key[key] and eligible

    eligible_keys = [key for key in ordered_keys if eligible_by_key[key]]
    if not eligible_keys:
        return False
    blocks = wf_def.get("blocks")
    changed = False
    for block in _iter_blocks_flat(blocks if isinstance(blocks, list) else []):
        if block.get("block_type") != BlockType.CODE or block.get("label") in skip_labels:
            continue
        # Explicit [] is a caller opt-out ("this block uses no workflow parameters");
        # only a missing/null parameter_keys triggers auto-wiring.
        if block.get("parameter_keys") is None:
            block["parameter_keys"] = list(eligible_keys)
            changed = True
    return changed


def _convert_runtime_definition_shape(raw_definition: dict[str, Any]) -> bool:
    wf_def = raw_definition.get("workflow_definition")
    if not _has_runtime_definition_shape(wf_def):
        return False
    raw_definition["workflow_definition"] = _workflow_definition_to_authoring_shape(wf_def)
    return True


def _auto_wire_definition_string(definition: str, fmt: str, excluded_keys: set[str]) -> str:
    raw, parsed_format = _load_definition_dict(definition, fmt)
    if raw is None or parsed_format is None:
        return definition
    # Convert first: a runtime code block's empty ``parameters`` becomes the ``parameter_keys: []`` opt-out.
    converted = _convert_runtime_definition_shape(raw)
    if not (_auto_wire_code_block_parameter_keys(raw, excluded_keys) or converted):
        return definition
    return _dump_definition_dict(raw, parsed_format)


def _code_block_pointer(blocks: Any, *, hint: str) -> dict[str, Any] | None:
    """Summarize the workflow's reusable code blocks so a caller learns the code exists without being
    told in a prompt. Returns None when nothing is reusable, so the key is omitted rather than
    advertising an empty shell."""
    if not isinstance(blocks, list):
        return None
    code_blocks = [
        block
        for block in _iter_blocks_flat(blocks)
        if block.get("block_type") == BlockType.CODE and isinstance(block.get("code"), str) and block["code"].strip()
    ]
    if not code_blocks:
        return None
    # Labels are unbounded in the schema, so cap the preview by characters as well as by count: the
    # oversize branch emits this pointer, and an unbounded preview could push that response back over
    # the response cap and get the whole pointer stripped. code_block_count stays exact regardless.
    labels: list[str] = []
    budget = _POINTER_LABEL_BUDGET_CHARS
    for block in code_blocks:
        label = block.get("label")
        if not isinstance(label, str):
            continue
        if len(labels) >= _POINTER_MAX_LABELS:
            break
        if len(label) > budget:
            continue
        labels.append(label)
        budget -= len(label)
    return {
        "code_block_count": len(code_blocks),
        "block_labels": labels,
        "hint": hint,
    }


def _skills_pointer(workflow_system_prompt: Any, *, hint: str) -> dict[str, Any] | None:
    if not isinstance(workflow_system_prompt, str) or not workflow_system_prompt.strip():
        return None
    return {"prompt_chars": len(workflow_system_prompt), "hint": hint}


def _iter_positional_block_matches(
    existing_blocks: list[dict[str, Any]],
    update_blocks: list[dict[str, Any]],
    *,
    parent_has_identity: bool = True,
) -> list[tuple[str | None, bool]]:
    """Return positional block types plus whether position identifies the block.

    A position is considered identifying only when the sibling shape is unchanged
    and the block either kept its label or is the sole child under an identified
    parent. This lets us repair dropped block_type values for singleton edits
    without using bare index to swap credentials across reordered siblings.
    """
    result: list[tuple[str | None, bool]] = []
    existing_dict_blocks = [block for block in existing_blocks if isinstance(block, dict)]
    update_dict_blocks = [block for block in update_blocks if isinstance(block, dict)]
    same_sibling_count = len(existing_dict_blocks) == len(update_dict_blocks)

    for index, update_block in enumerate(update_dict_blocks):
        existing_block = existing_dict_blocks[index] if same_sibling_count else None
        raw_existing_block_type = existing_block.get("block_type") if existing_block else None
        existing_block_type = raw_existing_block_type if isinstance(raw_existing_block_type, str) else None
        existing_label = existing_block.get("label") if existing_block else None
        update_label = update_block.get("label")
        stable_label_match = bool(existing_label and update_label and existing_label == update_label)
        singleton_position = same_sibling_count and len(update_dict_blocks) == 1
        has_identity = parent_has_identity and same_sibling_count and (stable_label_match or singleton_position)
        result.append((existing_block_type, has_identity))

        update_loop_blocks = update_block.get("loop_blocks")
        if not isinstance(update_loop_blocks, list):
            continue

        existing_loop_blocks = existing_block.get("loop_blocks") if existing_block else None
        if not isinstance(existing_loop_blocks, list):
            existing_loop_blocks = []
        result.extend(
            _iter_positional_block_matches(
                existing_loop_blocks,
                update_loop_blocks,
                parent_has_identity=has_identity,
            )
        )

    return result


async def _inject_workflow_update_parameters(
    definition: str,
    fmt: str,
    fetch_existing: Callable[[], Awaitable[dict[str, Any]]],
) -> tuple[str, list[str]]:
    """Preserve protected credential/secret parameters during MCP workflow updates.

    Credential references should NEVER be modifiable via MCP — the existing workflow's
    values always win. This function:
      1. Always replaces protected parameters with the existing workflow's versions
         (even if the caller includes them — they may have stale/wrong data).
      2. Injects credential parameter_keys into blocks using per-block matches
         with label-based fallback.
      3. Re-attaches non-credential block<->parameter links the caller dropped for a
         still-declared parameter (best-effort, surfaced as warnings).

    Returns the (possibly rewritten) definition string and any human-facing warnings.
    """

    warnings: list[str] = []

    raw, parsed_format = _load_definition_dict(definition, fmt)
    if raw is None or parsed_format is None:
        return definition, warnings

    converted = _convert_runtime_definition_shape(raw)
    wf_def = raw.get("workflow_definition")
    if not isinstance(wf_def, dict):
        return definition, warnings

    update_params: list[dict[str, Any]] = wf_def.get("parameters", [])

    existing_workflow = await fetch_existing()
    existing_wf_def = existing_workflow.get("workflow_definition")
    if not isinstance(existing_wf_def, dict):
        return definition, warnings

    existing_params: list[dict[str, Any]] = existing_wf_def.get("parameters", [])

    # --- Step 1: Always replace protected parameters with existing values ---
    # Credential/secret parameters — including workflow inputs of type credential_id —
    # should NEVER be modifiable via MCP. The existing workflow's values always win,
    # even if the caller includes them with different data. This means callers cannot
    # swap credential references or remove credential params via MCP; those operations
    # must go through the UI credential picker.
    protected_keys: set[str] = set()
    for param in existing_params:
        if _is_protected_update_parameter(param):
            protected_keys.add(param["key"])

    # Only code blocks new to the workflow are auto-wired; an existing code block keeps its prior links via Step 3.
    existing_labels = frozenset(
        block["label"]
        for block in _iter_blocks_flat(existing_wf_def.get("blocks", []))
        if isinstance(block.get("label"), str) and block.get("block_type") == BlockType.CODE
    )
    modified = _auto_wire_code_block_parameter_keys(raw, protected_keys, existing_labels) or converted

    if protected_keys:
        existing_by_key = {param["key"]: _strip_runtime_fields(param) for param in existing_params}
        for param in update_params:
            if isinstance(param, dict) and param.get("key") in protected_keys:
                existing_param = existing_by_key[param["key"]]
                if any(existing_param.get(name) != value for name, value in _strip_runtime_fields(param).items()):
                    warnings.append(
                        f"Parameter '{param['key']}': the update kept the existing credential. "
                        "Create a new workflow or use the web app to change it."
                    )
        # Remove any protected params the caller may have included (may have stale data)
        update_params = [p for p in update_params if not (isinstance(p, dict) and p.get("key") in protected_keys)]
        # Inject all protected params from the existing workflow, stripping runtime-only
        # fields that come from the GET API response (e.g. *_parameter_id, workflow_id,
        # created_at, modified_at, deleted_at) to keep the definition YAML-clean.
        for param in existing_params:
            if _is_protected_update_parameter(param):
                update_params.append(_strip_runtime_fields(param))
        modified = True
        wf_def["parameters"] = update_params

    # --- Step 2: Inject credential parameter keys into blocks ---
    all_cred_keys: set[str] = set()
    login_cred_keys: set[str] = set()
    for param in existing_params:
        if _is_protected_update_parameter(param):
            all_cred_keys.add(param["key"])
            if _is_login_credential_reference(param):
                login_cred_keys.add(param["key"])

    if all_cred_keys:
        existing_blocks: list[dict[str, Any]] = existing_wf_def.get("blocks", [])
        update_blocks: list[dict[str, Any]] = wf_def.get("blocks", [])
        existing_blocks_flat = _iter_blocks_flat(existing_blocks)
        update_blocks_flat = _iter_blocks_flat(update_blocks)
        n_existing_blocks = len(existing_blocks_flat)
        n_update_blocks = len(update_blocks_flat)
        positional_block_matches = _iter_positional_block_matches(existing_blocks, update_blocks)

        existing_block_type_by_label: dict[str, str] = {}
        # Login labels resolve through existing_block_login_cred_keys; this map
        # keeps all protected keys for non-login label recovery.
        existing_block_cred_keys: dict[str, list[str]] = {}
        existing_block_login_cred_keys: dict[str, list[str]] = {}
        existing_login_block_login_keys: list[list[str]] = []
        existing_login_block_count = 0
        for block in existing_blocks_flat:
            raw_existing_block_type = block.get("block_type")
            existing_block_type = raw_existing_block_type if isinstance(raw_existing_block_type, str) else None
            existing_pkeys = block.get("parameter_keys") or []
            cred_keys = sorted(k for k in existing_pkeys if k in all_cred_keys)
            login_keys = sorted(k for k in existing_pkeys if k in login_cred_keys)
            if existing_block_type == "login":
                existing_login_block_count += 1
                if login_keys:
                    existing_login_block_login_keys.append(login_keys)

            label = block.get("label")
            if not label:
                continue
            if existing_block_type:
                existing_block_type_by_label[label] = existing_block_type
            if cred_keys:
                existing_block_cred_keys[label] = cred_keys
            if login_keys:
                existing_block_login_cred_keys[label] = login_keys

        # Label matches identify block ownership. Positional reuse can only restore
        # a dropped login type when the login credential choice is unambiguous.
        use_positional_correspondence = n_existing_blocks == n_update_blocks
        single_global_login_cred_keys = sorted(login_cred_keys) if len(login_cred_keys) == 1 else []
        single_existing_login_block_keys = (
            existing_login_block_login_keys[0]
            if len(existing_login_block_login_keys) == 1 and existing_login_block_count == 1
            else []
        )
        single_login_cred_keys = single_existing_login_block_keys or single_global_login_cred_keys

        for index, block in enumerate(update_blocks_flat):
            block_type = block.get("block_type")
            label = block.get("label")
            positional_block_type: str | None = None
            positional_has_identity = False
            if use_positional_correspondence and index < len(positional_block_matches):
                positional_block_type, positional_has_identity = positional_block_matches[index]

            keys_to_inject: list[str] = []
            block_type_to_restore: str | None = None
            if block_type == "login":
                if label and label in existing_block_login_cred_keys:
                    keys_to_inject = existing_block_login_cred_keys[label]
                elif single_login_cred_keys:
                    keys_to_inject = single_login_cred_keys
            elif not block_type:
                # Recover by stable label first. If identity is gone, only recover
                # the single-login case; leave other ambiguous secrets untouched.
                label_block_type = existing_block_type_by_label.get(label) if label else None
                if label_block_type == "login":
                    if label and label in existing_block_login_cred_keys:
                        keys_to_inject = existing_block_login_cred_keys[label]
                        block_type_to_restore = label_block_type
                    elif single_login_cred_keys:
                        keys_to_inject = single_login_cred_keys
                        block_type_to_restore = label_block_type
                elif label_block_type:
                    if label and label in existing_block_cred_keys:
                        keys_to_inject = existing_block_cred_keys[label]
                        block_type_to_restore = label_block_type
                elif positional_has_identity and positional_block_type == "login":
                    if single_login_cred_keys:
                        keys_to_inject = single_login_cred_keys
                        block_type_to_restore = positional_block_type
            elif label and label in existing_block_cred_keys:
                keys_to_inject = existing_block_cred_keys[label]

            if keys_to_inject:
                if block_type_to_restore:
                    block["block_type"] = block_type_to_restore
                    modified = True
                block_pkeys: list[str] = list(block.get("parameter_keys") or [])
                current_keys = set(block_pkeys)
                for cred_key in keys_to_inject:
                    if cred_key not in current_keys:
                        block_pkeys.append(cred_key)
                        modified = True
                block["parameter_keys"] = block_pkeys

    # --- Step 3: Re-attach non-credential block<->parameter links the caller dropped ---
    # Plain workflow/context/output parameter links live only in a block's parameter_keys. When the
    # caller (often an LLM) regenerates a block and omits a key that the same-label block carried
    # before — while still declaring the parameter — re-attach it. Unlike credentials this is
    # best-effort and warned: to intentionally drop the link, remove the parameter declaration too.
    declared_keys = {p["key"] for p in update_params if isinstance(p, dict) and p.get("key")}
    prior_block_param_keys: dict[str, list[str]] = {}
    for block in _iter_blocks_flat(existing_wf_def.get("blocks", [])):
        if not isinstance(block, dict):
            continue
        label = block.get("label")
        if isinstance(label, str):
            prior_block_param_keys[label] = _block_authoring_parameter_keys(block)

    for block in _iter_blocks_flat(wf_def.get("blocks", [])):
        if not isinstance(block, dict):
            continue
        label = block.get("label")
        if not isinstance(label, str) or label not in prior_block_param_keys:
            continue
        block_link_keys = _block_authoring_parameter_keys(block)
        block_link_set = set(block_link_keys)
        added = False
        for link_key in prior_block_param_keys[label]:
            if link_key in all_cred_keys or link_key in block_link_set or link_key not in declared_keys:
                continue
            block_link_keys.append(link_key)
            block_link_set.add(link_key)
            warnings.append(
                f"Re-attached parameter '{link_key}' to block '{label}': it was linked in the prior version "
                f"and this update omitted it. To intentionally drop the link, remove the parameter too."
            )
            added = True
            modified = True
        if added:
            block["parameter_keys"] = block_link_keys

    if not modified:
        return definition, warnings

    return _dump_definition_dict(raw, parsed_format), warnings


def _parse_definition(definition: str, fmt: str) -> tuple[dict[str, Any] | None, str | None, dict[str, Any] | None]:
    """Parse a workflow definition string.

    Returns (json_definition, yaml_definition, error).
    Exactly one of the first two will be set on success, or error on failure.
    JSON input is parsed into a plain dict for raw HTTP submission.
    """

    if fmt == "json":
        try:
            raw = json.loads(definition)
        except (json.JSONDecodeError, TypeError) as e:
            return None, None, _make_invalid_json_definition_error(e)
        try:
            return _normalize_json_definition(raw), None, None
        except Exception as e:
            return None, None, _make_invalid_json_definition_error(e)
    elif fmt == "yaml":
        return None, definition, None
    else:
        # auto: try JSON first, fall back to YAML
        try:
            raw = json.loads(definition)
        except (json.JSONDecodeError, TypeError):
            return None, definition, None
        try:
            return _normalize_json_definition(raw), None, None
        except Exception as e:
            return None, None, _make_invalid_json_definition_error(e)


# ---------------------------------------------------------------------------
# SKY-7807: Workflow CRUD
# ---------------------------------------------------------------------------


def guard_definition_size(
    fn: Callable[..., Awaitable[dict[str, Any]]],
) -> Callable[..., Awaitable[dict[str, Any]]]:
    """Trim an oversized workflow definition to fit one MCP response, else return a structured CLI fallback."""

    signature = inspect.signature(fn)

    @functools.wraps(fn)
    async def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        # Coupled to the wrapped tool's `version` parameter name; a rename silently drops --version from the hint.
        version = signature.bind_partial(*args, **kwargs).arguments.get("version")
        result = await fn(*args, **kwargs)
        if within_response_limits(result):
            return result
        response_chars = _response_size(result)

        data = result.get("data")
        if not result.get("ok") or not isinstance(data, dict):
            return result
        definition = data.get("workflow_definition")
        if not isinstance(definition, dict):
            return result

        workflow_id = str(data.get("workflow_permanent_id") or "<wpid>")
        version_arg = f" --version {version}" if version is not None else ""
        http_hint = (
            "Fetch the full definition over the HTTP API at "
            f"/v1/workflows/{workflow_id}{f'?version={version}' if version is not None else ''}."
        )
        trimmed_hint = (
            "This definition was trimmed to fit the MCP response, so values may be truncation markers and it "
            f"cannot be saved back. {http_hint}"
        )
        trimmed_pointers = {
            key: {**data[key], "hint": trimmed_hint}
            for key in ("code_block_pointer", "skills")
            if isinstance(data.get(key), dict)
        }
        fitting = _trim_outputs_to_fit(
            definition,
            _response_size_bytes(result),
            lambda trimmed, warning: make_result(
                "skyvern_workflow_get",
                data={**data, **trimmed_pointers, "workflow_definition": trimmed},
                timing_ms=result.get("timing_ms"),
                warnings=[warning, trimmed_hint, *(result.get("warnings") or [])],
            ),
            label="workflow_definition field(s)",
            hint=http_hint,
        )
        # A top-level key replaced whole (all of `blocks`) leaves too little to read, so refuse instead.
        trimmed_definition = fitting["data"]["workflow_definition"] if fitting else {}
        if fitting and not any(
            isinstance(value, dict) and value.get("reason") == MCP_TRUNCATION_REASON
            for value in trimmed_definition.values()
        ):
            return fitting

        blocks = definition.get("blocks")
        parameters = definition.get("parameters")
        code_block_pointer = _code_block_pointer(
            blocks,
            hint=(
                "This workflow already carries persisted executable code. Run "
                f"`skyvern workflow get --id {workflow_id}{version_arg} --definition-file wf.json`, then reuse "
                "the code blocks from wf.json instead of re-authoring."
            ),
        )
        skills_pointer = data.get("skills")
        overflow_skills_pointer = None
        if isinstance(skills_pointer, dict):
            overflow_skills_pointer = {
                **skills_pointer,
                "hint": (
                    f"This workflow carries {skills_pointer['prompt_chars']} persisted skill-instruction characters, "
                    "but its definition was omitted from this oversized response. Run "
                    f"`skyvern workflow get --id {workflow_id}{version_arg} --definition-file wf.json`, edit "
                    "`workflow_definition.workflow_system_prompt` in wf.json, then run "
                    f"`skyvern workflow update --id {workflow_id} --definition @wf.json`."
                ),
            }
        return make_result(
            "skyvern_workflow_get",
            ok=False,
            data={
                "workflow_permanent_id": data.get("workflow_permanent_id"),
                "title": data.get("title"),
                "version": data.get("version"),
                "block_count": len(_iter_blocks_flat(blocks)) if isinstance(blocks, list) else 0,
                "parameter_count": len(parameters) if isinstance(parameters, list) else 0,
                "definition_chars": _response_size(definition),
                **({"code_block_pointer": code_block_pointer} if code_block_pointer is not None else {}),
                **({"skills": overflow_skills_pointer} if overflow_skills_pointer is not None else {}),
            },
            timing_ms=result.get("timing_ms"),
            error=make_error(
                ErrorCode.ACTION_FAILED,
                f"Workflow definition response is {response_chars} characters, exceeding the MCP response cap "
                f"of {MCP_MAX_RESPONSE_CHARS} characters.",
                f"Run `skyvern workflow get --id {workflow_id}{version_arg} --definition-file wf.json`, "
                "edit wf.json, then run "
                f"`skyvern workflow update --id {workflow_id} --definition @wf.json`.",
                {"response_chars": response_chars, "max_chars": MCP_MAX_RESPONSE_CHARS},
            ),
        )

    return wrapper


async def skyvern_workflow_list(
    search: Annotated[str | None, "Search across workflow titles, folder names, and parameter metadata"] = None,
    query: Annotated[
        str | None,
        "Deprecated alias for search. Use search for new calls.",
    ] = None,
    page: Annotated[int, Field(description="Page number (1-based)", ge=1)] = 1,
    page_size: Annotated[int, Field(description="Results per page", ge=1, le=100)] = 10,
    only_workflows: Annotated[bool, "Only return multi-step workflows (exclude saved tasks)"] = False,
) -> dict[str, Any]:
    """Find and browse available Skyvern workflows. Use when you need to discover what workflows exist,
    search for a workflow by name, or list all workflows for an organization."""
    if search is not None and query is not None and search != query:
        return make_result(
            "skyvern_workflow_list",
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                "Provide either search or query, not conflicting values",
                "Use search for new calls; query is a compatibility alias.",
            ),
        )

    effective_search = search if search is not None else query
    with Timer() as timer:
        try:
            workflows = await list_workflows_raw(
                search=effective_search,
                page=page,
                page_size=page_size,
                only_workflows=only_workflows,
            )
            timer.mark("sdk")
        except Exception as e:
            return make_result(
                "skyvern_workflow_list",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(ErrorCode.API_ERROR, str(e), "Check your API key and Skyvern connection"),
            )

    return make_result(
        "skyvern_workflow_list",
        data={
            "workflows": [_serialize_workflow(wf) for wf in workflows],
            "page": page,
            "page_size": page_size,
            "count": len(workflows),
            "has_more": len(workflows) == page_size,
            "sdk_equivalent": (
                f"await skyvern.get_workflows(search_key={effective_search!r}, page={page}, page_size={page_size})"
            ),
        },
        timing_ms=timer.timing_ms,
    )


async def skyvern_workflow_get(
    workflow_id: Annotated[str, "Workflow permanent ID (starts with wpid_)"],
    version: Annotated[int | None, "Specific version to retrieve (latest if omitted)"] = None,
) -> dict[str, Any]:
    """Get the full definition of ONE workflow by its known workflow_id (wpid_...). Use to inspect a
    workflow's blocks, parameters, and configuration before running or updating it.

    This fetches a single workflow by id only — it does NOT search, browse, or paginate, and rejects
    arguments like query/search/page/page_size/only_workflows. To find a workflow by name or see what
    exists, call skyvern_workflow_list first, then pass the returned workflow_id here.

    When a definition is too large for one response, its largest values come back as truncation markers
    and the response carries a warning; such a definition cannot be saved back. To edit a very large
    workflow, run `skyvern workflow get --id <wpid> --definition-file wf.json`, edit wf.json, then run
    `skyvern workflow update --id <wpid> --definition @wf.json`.
    The update replaces the whole workflow definition.

    Persisted skill instructions are at `data.workflow_definition.workflow_system_prompt`; `data.skills`
    reports their raw character count. Preserve them with skyvern_workflow_get → edit →
    skyvern_workflow_update because omitting the field clears it. JSON preserves skill content exactly;
    YAML may rewrite Jinja-style references when block labels or parameter keys are sanitized."""
    if err := validate_workflow_id(workflow_id, "skyvern_workflow_get"):
        return err

    with Timer() as timer:
        try:
            wf_data = await get_workflow_by_id(workflow_id, version)
            timer.mark("sdk")
        except NotFoundError:
            return make_result(
                "skyvern_workflow_get",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.WORKFLOW_NOT_FOUND,
                    f"Workflow {workflow_id!r} not found",
                    "Verify the workflow ID with skyvern_workflow_list",
                ),
            )
        except Exception as e:
            return make_result(
                "skyvern_workflow_get",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(ErrorCode.API_ERROR, str(e), "Check your API key and workflow ID"),
            )

    if isinstance(wf_data, dict) and isinstance(wf_data.get("workflow_definition"), dict):
        # Return the authoring shape so a get -> edit -> update round trip preserves block<->parameter
        # links (parameter_keys / loop_over_parameter_key / source_parameter_key) the runtime shape hides.
        wf_data = {
            **wf_data,
            "workflow_definition": _workflow_definition_to_authoring_shape(wf_data["workflow_definition"]),
        }

    definition = wf_data.get("workflow_definition") if isinstance(wf_data, dict) else None
    blocks = definition.get("blocks") if isinstance(definition, dict) else None
    code_block_pointer = _code_block_pointer(
        blocks,
        hint=(
            "This workflow already carries persisted executable code. Read the code blocks' `code` fields in "
            "workflow_definition and reuse them instead of re-authoring."
        ),
    )
    workflow_system_prompt = definition.get("workflow_system_prompt") if isinstance(definition, dict) else None
    skills_pointer = _skills_pointer(
        workflow_system_prompt,
        hint=(
            "This workflow carries persisted skill instructions. Read them at "
            "data.workflow_definition.workflow_system_prompt in this response; preserve them with "
            "skyvern_workflow_get → edit → skyvern_workflow_update."
        ),
    )
    version_str = f", version={version}" if version is not None else ""
    return make_result(
        "skyvern_workflow_get",
        data={
            **wf_data,
            **({"code_block_pointer": code_block_pointer} if code_block_pointer is not None else {}),
            **({"skills": skills_pointer} if skills_pointer is not None else {}),
            "sdk_equivalent": f"# No SDK method yet — GET /api/v1/workflows/{workflow_id}{version_str}",
        },
        timing_ms=timer.timing_ms,
    )


def _run_list_extra_query(include_child_runs: bool, tags: list[str] | None) -> str:
    params = [("include_child_runs", "true")] if include_child_runs else []
    params.extend(("tags", tag) for tag in tags or [])
    return urlencode(params, safe=":")


async def skyvern_workflow_run_list(
    workflow_id: Annotated[str, "Workflow permanent ID (starts with wpid_)"],
    page: Annotated[int, Field(description="Page number (1-based)", ge=1)] = 1,
    page_size: Annotated[int, Field(description="Results per page", ge=1, le=100)] = 10,
    status: Annotated[list[str] | None, "Filter by one or more workflow run statuses"] = None,
    search_key: Annotated[
        str | None,
        Field(
            description=(
                "Search workflow run IDs, parameters, headers and webhook callback URLs; a complete "
                "browser profile, browser session or credential ID matches the runs that used it"
            )
        ),
    ] = None,
    error_code: Annotated[str | None, Field(description="Filter by task error code")] = None,
    include_child_runs: Annotated[
        bool,
        Field(
            description=(
                "Include child runs — runs of this workflow started from inside another workflow run. "
                "False by default, so only top-level runs are listed."
            )
        ),
    ] = False,
    tags: Annotated[
        list[str] | None,
        Field(
            description=(
                "Filter by run tags, up to 20 terms. Each term is a label (production), a group (env:*), "
                "or a group:label (env:prod). Terms in different groups must all match; labels in the "
                "same group are alternatives. Only a run's current tag values match."
            ),
            max_length=20,
        ),
    ] = None,
) -> dict[str, Any]:
    """List runs for a specific workflow. Use this when you have a workflow permanent ID
    and need to browse its run history with pagination and optional filters.
    Child runs — runs started by another workflow — are excluded by default, so the count here can be
    far lower than the workflow's total run history; pass include_child_runs=true to list them too."""
    if err := validate_workflow_id(workflow_id, "skyvern_workflow_run_list"):
        return err

    with Timer() as timer:
        try:
            list_runs = functools.partial(
                list_workflow_runs_raw,
                workflow_id,
                status=status,
                search_key=search_key,
                error_code=error_code,
                include_child_runs=include_child_runs,
                tags=tags,
            )
            runs = await list_runs(page=page, page_size=page_size)
            has_more = False
            if len(runs) == page_size:
                # The route offsets by (page - 1) * page_size, so this one-row page is the next page's first run.
                next_run = await list_runs(page=page * page_size + 1, page_size=1)
                has_more = bool(next_run)
            timer.mark("sdk")
        except NotFoundError:
            return make_result(
                "skyvern_workflow_run_list",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.WORKFLOW_NOT_FOUND,
                    f"Workflow {workflow_id!r} not found",
                    "Verify the workflow ID with skyvern_workflow_list",
                ),
            )
        except Exception as e:
            return make_result(
                "skyvern_workflow_run_list",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(ErrorCode.API_ERROR, str(e), "Check your API key and workflow run filters"),
            )

    extra_query = _run_list_extra_query(include_child_runs, tags)
    return make_result(
        "skyvern_workflow_run_list",
        data={
            "workflow_id": workflow_id,
            "runs": [_serialize_run_summary(run) for run in runs],
            "page": page,
            "page_size": page_size,
            "count": len(runs),
            "has_more": has_more,
            "include_child_runs": include_child_runs,
            **({"tags": tags} if tags else {}),
            "run_details_hint": _RUN_LIST_DETAILS_HINT,
            "sdk_equivalent": (
                f"# No SDK argument yet — GET /v1/workflows/{workflow_id}/runs?{extra_query}"
                if extra_query
                else (
                    f"await skyvern.get_workflow_runs_by_id(workflow_id={workflow_id!r}, "
                    f"page={page}, page_size={page_size})"
                )
            ),
        },
        timing_ms=timer.timing_ms,
    )


async def skyvern_workflow_create(
    definition: Annotated[str, "Workflow definition as a YAML or JSON string"],
    format: Annotated[  # noqa: A002
        str, Field(description="Definition format: 'json', 'yaml', or 'auto' (tries JSON first, falls back to YAML)")
    ] = "auto",
    folder_id: Annotated[str | None, "Folder ID (fld_...) to organize the workflow in"] = None,
) -> dict[str, Any]:
    """Create a reusable, versioned workflow from a YAML or JSON definition. For multi-page automations,
    scheduling, and repeated runs — not one-off trials (use skyvern_run_task for those).

    The ENTIRE workflow — its title, blocks, and parameters — must be serialized INTO the `definition`
    string (YAML or JSON). Do NOT pass title, blocks, parameters, or other workflow fields as separate
    top-level arguments; only definition/format/folder_id are accepted and any other top-level
    field is rejected. Minimal JSON definition:
    {"title": "My workflow", "workflow_definition": {"blocks": [...], "parameters": [...]}}.
    This creates from a definition — it does not list or search; to browse existing workflows use
    skyvern_workflow_list.

    One block per step: "navigation" for actions, "extraction" for data. Do NOT use deprecated "task" type.
    Call skyvern_block_schema() for block types and schemas. Use {{parameter_key}} for input references.
    When omitted, run_with defaults to "agent" and code_version defaults to 2 for both JSON and YAML
    definitions.
    Leave both out. Blocks share a browser session automatically.
    Give every code block a `prompt`: its plain-language goal, shown as the block's Goal in the
    editor. Code blocks that omit `prompt` are defaulted to prompt="" so they render the current
    code block editor experience. A code block's `steps` outline is always rebuilt from its code, so do not send one.

    Leave optional toggles and overrides unset unless the user explicitly asks for them. This
    applies to workflow-level fields (persist_browser_session, pin_saved_session_ip, extra_http_headers,
    totp_verification_url, totp_identifier, etc.) AND block-level overrides (max_retries,
    max_steps_per_run, totp_identifier, complete_criterion, error_code_mapping,
    continue_on_failure, engine, model, etc.). The schema defaults are intentional; silently
    flipping them changes behavior the user did not request.

    Skill instructions can be stored in `workflow_definition.workflow_system_prompt`; see
    skyvern_workflow_get for the read/preserve flow and format caveats.

    If the user asks Ember or Copilot to build the workflow, use skyvern_ember_send instead.
    """
    if format not in ("json", "yaml", "auto"):
        return make_result(
            "skyvern_workflow_create",
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                f"Invalid format: {format!r}",
                "Use 'json', 'yaml', or 'auto'",
            ),
        )

    # Default MCP-created workflows to the same editor defaults while preserving
    # any explicit user-supplied values.
    definition = _inject_code_block_prompt_defaults(definition, format, existing_code_labels=frozenset())
    definition = _inject_code_block_derived_steps(definition, format)
    definition = _inject_missing_top_level_defaults(
        definition,
        format,
        {**_CODE_V2_DEFAULTS, "proxy_location": _DEFAULT_MCP_PROXY_LOCATION},
    )

    json_def, yaml_def, parse_err = _parse_definition(definition, format)
    if parse_err is not None:
        return make_result("skyvern_workflow_create", ok=False, error=parse_err)

    if err := _validate_definition_structure(json_def, "skyvern_workflow_create"):
        return err

    if json_def is not None:
        _auto_wire_code_block_parameter_keys(json_def, set())
    elif yaml_def is not None:
        yaml_def = _auto_wire_definition_string(yaml_def, format, set())

    with Timer() as timer:
        try:
            workflow = await create_workflow_raw(
                json_definition=json_def,
                yaml_definition=yaml_def,
                folder_id=folder_id,
            )
            timer.mark("sdk")
        except Exception as e:
            LOG.error("workflow_create_failed", error=str(e))
            return make_result(
                "skyvern_workflow_create",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.API_ERROR,
                    str(e),
                    "Check the workflow definition syntax and required fields (title, workflow_definition.blocks)",
                ),
            )

    LOG.info("workflow_created", workflow_id=workflow.get("workflow_permanent_id"))
    data = _serialize_workflow(workflow)
    fmt_label = "json_definition" if json_def is not None else "yaml_definition"
    folder_str = f", folder_id={folder_id!r}" if folder_id is not None else ""
    data["sdk_equivalent"] = f"await skyvern.create_workflow({fmt_label}=<definition>{folder_str})"
    return make_result(
        "skyvern_workflow_create",
        data=data,
        timing_ms=timer.timing_ms,
        warnings=_code_block_warning_messages(workflow),
    )


async def skyvern_workflow_update(
    workflow_id: Annotated[str, "Workflow permanent ID (wpid_...) to update"],
    definition: Annotated[str, "Updated workflow definition as a YAML or JSON string"],
    format: Annotated[  # noqa: A002
        str, Field(description="Definition format: 'json', 'yaml', or 'auto'")
    ] = "auto",
) -> dict[str, Any]:
    """Update an existing workflow's definition. Use when you need to modify a workflow's blocks,
    parameters, or configuration. Creates a new version of the workflow.

    The ENTIRE updated workflow — its title, blocks, and parameters — must be serialized INTO the
    `definition` string; do NOT pass title/blocks/parameters as separate top-level arguments (only
    workflow_id/definition/format are accepted, any other top-level field is rejected).

    For very large workflows, run
    `skyvern workflow get --id <wpid> --definition-file wf.json`, edit wf.json, then run
    `skyvern workflow update --id <wpid> --definition @wf.json`.
    This command replaces the whole workflow definition.

    Give each code block NEW to the workflow a `prompt` (its plain-language goal, shown as the
    block's Goal); omitted prompts on new blocks default to "" and their `steps` outline is derived
    from the code. Existing code blocks are never migrated to those defaults.

    Preserve `workflow_definition.workflow_system_prompt` when updating — omitting it clears it; see
    skyvern_workflow_get for the safe get → edit → update flow and format caveats. Omitting
    `workflow_definition.retry_policy`, `workflow_definition.browser_settings` or
    `workflow_definition.completion_contract` keeps the saved value; send null to clear it."""
    if err := validate_workflow_id(workflow_id, "skyvern_workflow_update"):
        return err

    if format not in ("json", "yaml", "auto"):
        return make_result(
            "skyvern_workflow_update",
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                f"Invalid format: {format!r}",
                "Use 'json', 'yaml', or 'auto'",
            ),
        )

    existing_workflow: dict[str, Any] | None = None

    async def fetch_existing() -> dict[str, Any]:
        nonlocal existing_workflow
        if existing_workflow is None:
            existing_workflow = await get_workflow_by_id(workflow_id)
        return existing_workflow

    param_warnings: list[str] = []
    try:
        definition = await _inject_workflow_update_proxy_default(definition, format, fetch_existing)
        definition = await _inject_workflow_update_top_level_settings(definition, format, fetch_existing)
        definition = await _inject_workflow_update_definition_settings(definition, format, fetch_existing)
        definition = await _inject_workflow_update_code_block_prompt_defaults(definition, format, fetch_existing)
        definition = _inject_code_block_derived_steps(definition, format)
        definition, param_warnings = await _inject_workflow_update_parameters(definition, format, fetch_existing)
    except NotFoundError:
        return make_result(
            "skyvern_workflow_update",
            ok=False,
            error=make_error(
                ErrorCode.WORKFLOW_NOT_FOUND,
                f"Workflow {workflow_id!r} not found",
                "Verify the workflow ID with skyvern_workflow_list",
            ),
        )
    except Exception as e:
        LOG.warning("workflow_update_preprocessing_failed", workflow_id=workflow_id, error=str(e))
        return make_result(
            "skyvern_workflow_update",
            ok=False,
            error=make_error(
                ErrorCode.API_ERROR,
                str(e),
                "Check the workflow ID and Skyvern connection before retrying the update",
            ),
        )

    json_def, yaml_def, parse_err = _parse_definition(definition, format)
    if parse_err is not None:
        return make_result("skyvern_workflow_update", ok=False, error=parse_err)

    if err := _validate_definition_structure(json_def, "skyvern_workflow_update"):
        return err

    with Timer() as timer:
        try:
            workflow = await update_workflow_raw(
                workflow_id,
                json_definition=json_def,
                yaml_definition=yaml_def,
            )
            timer.mark("sdk")
        except NotFoundError:
            return make_result(
                "skyvern_workflow_update",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.WORKFLOW_NOT_FOUND,
                    f"Workflow {workflow_id!r} not found",
                    "Verify the workflow ID with skyvern_workflow_list",
                ),
            )
        except Exception as e:
            return make_result(
                "skyvern_workflow_update",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.API_ERROR,
                    str(e),
                    "Check the workflow ID and definition syntax",
                ),
            )

    data = _serialize_workflow(workflow)
    if notes_kept := _notes_kept_by_server(json_def, yaml_def, workflow):
        data["notes_kept"] = notes_kept
        data["notes_kept_message"] = (
            "The definition omitted notes or descriptions on these blocks, so the saved ones were kept. "
            "To delete one, send the field as null."
        )
    fmt_label = "json_definition" if json_def is not None else "yaml_definition"
    data["sdk_equivalent"] = f"await skyvern.update_workflow({workflow_id!r}, {fmt_label}=<definition>)"
    if param_warnings:
        data["warnings"] = param_warnings
    return make_result(
        "skyvern_workflow_update",
        data=data,
        timing_ms=timer.timing_ms,
        warnings=_code_block_warning_messages(workflow),
    )


async def skyvern_workflow_delete(
    workflow_id: Annotated[str, "Workflow permanent ID (wpid_...) to delete"],
    force: Annotated[bool, "Must be true to confirm deletion — prevents accidental deletes"] = False,
) -> dict[str, Any]:
    """Delete a workflow permanently. Use when you need to remove a workflow that is no longer needed.
    Requires force=true to prevent accidental deletion."""
    if err := validate_workflow_id(workflow_id, "skyvern_workflow_delete"):
        return err

    if not force:
        return make_result(
            "skyvern_workflow_delete",
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                f"Deletion of workflow {workflow_id!r} requires confirmation",
                "Set force=true to confirm deletion. This action is irreversible.",
            ),
        )

    skyvern = get_skyvern()

    with Timer() as timer:
        try:
            await skyvern.delete_workflow(workflow_id)
            timer.mark("sdk")
        except Exception as e:
            # The generated client raises a bare ApiError for this route's 404, not NotFoundError.
            if isinstance(e, ApiError) and e.status_code == 404:
                return make_result(
                    "skyvern_workflow_delete",
                    ok=False,
                    timing_ms=timer.timing_ms,
                    error=make_error(
                        ErrorCode.WORKFLOW_NOT_FOUND,
                        f"Workflow {workflow_id!r} not found",
                        "Verify the workflow ID with skyvern_workflow_list",
                    ),
                )
            LOG.error("workflow_delete_failed", workflow_id=workflow_id, error=str(e))
            return make_result(
                "skyvern_workflow_delete",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(ErrorCode.API_ERROR, str(e), "Check the workflow ID and your permissions"),
            )

    LOG.info("workflow_deleted", workflow_id=workflow_id)
    return make_result(
        "skyvern_workflow_delete",
        data={
            "workflow_permanent_id": workflow_id,
            "deleted": True,
            "sdk_equivalent": f"await skyvern.delete_workflow({workflow_id!r})",
        },
        timing_ms=timer.timing_ms,
    )


async def skyvern_workflow_update_folder(
    workflow_id: Annotated[str, "Workflow permanent ID (wpid_...)"],
    folder_id: Annotated[
        str | None,
        "Folder ID (fld_...) to assign, or null to remove the workflow from its folder",
    ] = None,
) -> dict[str, Any]:
    """Assign a workflow to a folder, or remove it from its current folder."""
    if err := validate_workflow_id(workflow_id, "skyvern_workflow_update_folder"):
        return err
    if folder_id is not None and (err := validate_folder_id(folder_id, "skyvern_workflow_update_folder")):
        return err

    with Timer() as timer:
        try:
            workflow = await update_workflow_folder_raw(workflow_id, folder_id=folder_id)
            timer.mark("sdk")
        except NotFoundError:
            return make_result(
                "skyvern_workflow_update_folder",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.WORKFLOW_NOT_FOUND,
                    f"Workflow {workflow_id!r} not found",
                    "Verify the workflow ID with skyvern_workflow_list.",
                ),
            )
        except BadRequestError as e:
            return make_result(
                "skyvern_workflow_update_folder",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.INVALID_INPUT,
                    str(e),
                    "Verify the folder ID with skyvern_folder_list or pass null to remove the folder assignment.",
                ),
            )
        except Exception as e:
            return make_result(
                "skyvern_workflow_update_folder",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.API_ERROR, str(e), "Check the workflow ID, folder ID, and your permissions."
                ),
            )

    data = _serialize_workflow(workflow)
    data["sdk_equivalent"] = f"await skyvern.update_workflow_folder({workflow_id!r}, folder_id={folder_id!r})"
    return make_result("skyvern_workflow_update_folder", data=data, timing_ms=timer.timing_ms)


# ---------------------------------------------------------------------------
# SKY-7808: Workflow Execution
# ---------------------------------------------------------------------------


async def skyvern_workflow_run(
    workflow_id: Annotated[str, "Workflow permanent ID (wpid_...) to run"],
    parameters: Annotated[str | None, Field(description="JSON string of workflow parameters")] = None,
    browser_session_id: Annotated[
        str | None, Field(description="Reuse an existing browser session (pbs_...) to preserve login state")
    ] = None,
    webhook_url: Annotated[str | None, Field(description="URL for status webhook callbacks after completion")] = None,
    proxy_location: Annotated[
        str | None, Field(description="Geographic proxy: RESIDENTIAL, RESIDENTIAL_GB, NONE, etc.")
    ] = None,
    wait: Annotated[bool, "Wait for the workflow to complete before returning (default: return immediately)"] = False,
    timeout_seconds: Annotated[
        int, Field(description="Max wait time in seconds when wait=true (default 300)", ge=10, le=3600)
    ] = 300,
    run_with: Annotated[
        str | None,
        Field(
            description="Execution mode override: 'agent' or 'code'. 'code' replays a script that an earlier version "
            "saved, on a self-hosted server only. Null inherits from workflow setting."
        ),
    ] = None,
    max_steps_override: Annotated[
        int | None,
        Field(description="Cap the number of AI steps per task block for this run, to bound AI cost.", ge=1),
    ] = None,
    ai_fallback: Annotated[
        bool | None,
        Field(
            description="For a saved script on a self-hosted server: whether a step that fails falls back to AI. "
            "Null inherits from the workflow setting."
        ),
    ] = None,
    browser_profile_id: Annotated[
        str | None,
        Field(
            description=(
                "Browser profile (bp_...) to start this run's browser from, for this run only. "
                "Null uses the workflow's own browser settings. Cannot be combined with browser_session_id."
            )
        ),
    ] = None,
    verbosity: Annotated[
        Literal["summary", "full"],
        Field(description="Return compact run output or the full response, subject to the final size caps."),
    ] = "summary",
) -> dict[str, Any]:
    """Run a Skyvern workflow with parameters. Use when you need to execute an automation workflow.
    Starts a NEW run and requires a workflow_id (wpid_...), NOT a workflow_run_id. To re-run an existing
    terminal run with its original parameters, use skyvern_workflow_retry (which takes a workflow_run_id);
    to inspect a past run, use skyvern_workflow_status or skyvern_workflow_run_list.
    Returns immediately by default (async) — set wait=true to block until completion.
    Default timeout is 300s (5 minutes). For longer workflows, increase timeout_seconds
    or use wait=false and poll with skyvern_workflow_status."""
    if err := validate_workflow_id(workflow_id, "skyvern_workflow_run"):
        return err

    if browser_profile_id is not None and browser_session_id is not None:
        return make_result(
            "skyvern_workflow_run",
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                "browser_profile_id cannot be combined with browser_session_id: a live session is the browser for the run.",
                "Pass either a browser session to continue in, or a browser profile to start from.",
            ),
        )

    parsed_params: dict[str, Any] | None = None
    if parameters is not None:
        try:
            parsed_params = json.loads(parameters)
        except (json.JSONDecodeError, TypeError) as e:
            return make_result(
                "skyvern_workflow_run",
                ok=False,
                error=make_error(
                    ErrorCode.INVALID_INPUT,
                    f"Invalid parameters JSON: {e}",
                    "Provide parameters as a valid JSON object string",
                ),
            )

    proxy: ProxyLocation | None = None
    if proxy_location is not None:
        try:
            proxy = ProxyLocation(proxy_location)
        except ValueError:
            return make_result(
                "skyvern_workflow_run",
                ok=False,
                error=make_error(
                    ErrorCode.INVALID_INPUT,
                    f"Invalid proxy_location: {proxy_location!r}",
                    "Use RESIDENTIAL, RESIDENTIAL_GB, NONE, etc.",
                ),
            )

    skyvern = get_skyvern()

    with Timer() as timer:
        try:
            run = await skyvern.run_workflow(
                workflow_id=workflow_id,
                parameters=parsed_params,
                browser_session_id=browser_session_id,
                webhook_url=webhook_url,
                proxy_location=proxy,
                wait_for_completion=wait,
                timeout=timeout_seconds,
                run_with=run_with,
                max_steps_override=max_steps_override,
                ai_fallback=ai_fallback,
                browser_profile_id=browser_profile_id,
            )
            timer.mark("sdk")
        except asyncio.TimeoutError:
            return make_result(
                "skyvern_workflow_run",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.TIMEOUT,
                    f"Workflow did not complete within {timeout_seconds}s",
                    "Increase timeout_seconds or set wait=false and poll with skyvern_workflow_status",
                ),
            )
        except NotFoundError:
            return make_result(
                "skyvern_workflow_run",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.WORKFLOW_NOT_FOUND,
                    f"Workflow {workflow_id!r} not found",
                    "Verify the workflow ID with skyvern_workflow_list",
                ),
            )
        except Exception as e:
            LOG.error("workflow_run_failed", workflow_id=workflow_id, error=str(e))
            return make_result(
                "skyvern_workflow_run",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(ErrorCode.API_ERROR, str(e), "Check the workflow ID, parameters, and API key"),
            )

    LOG.info("workflow_run_started", workflow_id=workflow_id, run_id=run.run_id, wait=wait)
    data = _serialize_run(run)
    data.setdefault("workflow_id", workflow_id)
    params_str = f", parameters={parsed_params}" if parsed_params else ""
    wait_str = f", wait_for_completion=True, timeout={timeout_seconds}" if wait else ""
    overrides_str = "".join(
        f", {name}={value!r}"
        for name, value in (
            ("max_steps_override", max_steps_override),
            ("ai_fallback", ai_fallback),
            ("browser_profile_id", browser_profile_id),
        )
        if value is not None
    )
    data["sdk_equivalent"] = (
        f"await skyvern.run_workflow(workflow_id={workflow_id!r}{params_str}{overrides_str}{wait_str})"
    )
    return make_result("skyvern_workflow_run", data=data, timing_ms=timer.timing_ms)


async def skyvern_workflow_status(
    run_id: Annotated[str, "Run ID to check (wr_... for workflow runs, tsk_v2_... for task runs)"],
    verbosity: Annotated[
        Literal["summary", "full"],
        Field(description="`summary` returns a compact status payload. `full` includes outputs, timestamps, and URLs."),
    ] = "summary",
) -> dict[str, Any]:
    """Check the status and progress of a workflow or task run. Use when you need to monitor
    a running workflow, check if it completed, or retrieve its output."""
    if err := validate_run_id(run_id, "skyvern_workflow_status"):
        return err
    if verbosity not in {"summary", "full"}:
        return make_result(
            "skyvern_workflow_status",
            ok=False,
            error=make_error(
                ErrorCode.INVALID_INPUT,
                f"Invalid verbosity: {verbosity!r}",
                "Use verbosity='summary' for compact status or verbosity='full' for full detail.",
            ),
        )

    with Timer() as timer:
        try:
            if run_id.startswith("wr_"):
                run = await get_workflow_run_status(
                    run_id,
                    include_output_details=verbosity == "full",
                )
            else:
                skyvern = get_skyvern()
                run = await skyvern.get_run(run_id)
            timer.mark("sdk")
        except NotFoundError:
            return make_result(
                "skyvern_workflow_status",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.RUN_NOT_FOUND,
                    f"Run {run_id!r} not found",
                    "Verify the run ID — it should start with wr_ or tsk_v2_",
                ),
            )
        except Exception as e:
            return make_result(
                "skyvern_workflow_status",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(ErrorCode.API_ERROR, str(e), "Check the run ID and your API key"),
            )

    status = _get_value(run, "status")
    run_status = status.value if isinstance(status, Enum) else status
    failed_blocks = _failed_block_rows(run) if run_status in TERMINAL_STATUSES else []
    screenshot_url = await _block_screenshot_url(failed_blocks[0]) if failed_blocks else None
    status_warnings = (
        [f"Run completed, but {len(failed_blocks)} block run(s) failed and the run continued past them."]
        if failed_blocks and run_status == "completed"
        else []
    )

    def _payload_for(selected_verbosity: str) -> dict[str, Any]:
        payload = _serialize_run_full(run) if selected_verbosity == "full" else _serialize_run_summary(run)
        if selected_verbosity == "full":
            errors = payload.get("errors")
            if screenshot_url and isinstance(errors, list):
                first_block_id = failed_blocks[0]["workflow_run_block_id"]
                for position, error in enumerate(errors):
                    if isinstance(error, dict) and error.get("workflow_run_block_id") == first_block_id:
                        errors[position] = {**error, "screenshot_url": screenshot_url}
                        break
        elif failed_blocks:
            rows = failed_blocks[:_BLOCK_FAILURE_PREVIEW_COUNT]
            if screenshot_url:
                rows = [{**rows[0], "screenshot_url": screenshot_url}, *rows[1:]]
            payload["block_failures"] = {"total": len(failed_blocks), "rows": rows}
        if run_id.startswith("wr_"):
            payload["sdk_equivalent"] = (
                f"await skyvern_workflow_status(run_id={run_id!r}, verbosity={selected_verbosity!r})"
            )
        else:
            verbosity_arg = "" if selected_verbosity == "summary" else f", verbosity={selected_verbosity!r}"
            payload["sdk_equivalent"] = (
                f"await skyvern.get_run({run_id!r})  # or skyvern_workflow_status(run_id={run_id!r}{verbosity_arg})"
            )
        return payload

    result = make_result(
        "skyvern_workflow_status", data=_payload_for(verbosity), timing_ms=timer.timing_ms, warnings=status_warnings
    )
    if within_response_limits(result):
        return result

    # Replace the largest values first until the payload fits, so one oversized output (a whole
    # parsed document, or one loop iteration's) does not take every small output down with it.
    full_data = result["data"]
    outputs = full_data.get("output")
    if verbosity == "full" and isinstance(outputs, dict) and outputs:
        fitting = _trim_outputs_to_fit(
            outputs,
            _response_size_bytes(result),
            lambda trimmed, warning: make_result(
                "skyvern_workflow_status",
                data={**full_data, "output": trimmed},
                timing_ms=timer.timing_ms,
                warnings=[warning, *status_warnings],
            ),
            label="output(s)",
            hint=f"Fetch the full output over the HTTP API at /v1/runs/{run_id}.",
        )
        if fitting:
            return fitting

    # The generic size cap preserves only top-level `ok`/`error`/`*_id`, and this result
    # nests the run under `data` — so it would strip run_id and status and leave a polling
    # caller nothing to act on. Degrade to the compact payload instead; the full output is
    # still retrievable over the HTTP API, which is not capped.
    oversized_warning = (
        f"Full output exceeded the MCP response size limit ({MCP_MAX_RESPONSE_CHARS} chars / "
        f"{MCP_MAX_RESPONSE_BYTES} bytes); returning a reduced payload. "
        f"Fetch the full run over the HTTP API at /v1/runs/{run_id}."
    )
    summary_data = _payload_for("summary")
    summary_result = make_result(
        "skyvern_workflow_status",
        data=summary_data,
        timing_ms=timer.timing_ms,
        warnings=[oversized_warning, *status_warnings],
    )
    if within_response_limits(summary_result):
        return summary_result

    # The summary is itself unbounded — it copies fields like failure_reason verbatim. Fall
    # back to the identifiers a poller needs so it never lands in the stripped envelope,
    # plus the download references, which are otherwise unreachable over MCP.
    minimal: dict[str, Any] = {"run_id": run_id, "status": summary_data.get("status")}
    for retry_field in ("retry_pending", "next_attempt_at"):
        if retry_field in summary_data:
            minimal[retry_field] = summary_data[retry_field]
    if run_id.startswith("wr_"):
        minimal["sdk_equivalent"] = f"await skyvern_workflow_status(run_id={run_id!r}, verbosity='summary')"
    else:
        minimal["sdk_equivalent"] = f"await skyvern.get_run({run_id!r})"

    downloads = _download_reference(summary_data.get("artifact_summary"))
    if downloads:
        with_downloads = make_result(
            "skyvern_workflow_status",
            data={**minimal, "artifact_summary": downloads},
            timing_ms=timer.timing_ms,
            warnings=[oversized_warning, *status_warnings],
        )
        if within_response_limits(with_downloads):
            return with_downloads
    return make_result(
        "skyvern_workflow_status",
        data=minimal,
        timing_ms=timer.timing_ms,
        warnings=[oversized_warning, *status_warnings],
    )


async def skyvern_workflow_cancel(
    run_id: Annotated[str, "Run ID to cancel (wr_... for workflow runs, tsk_v2_... for task runs)"],
) -> dict[str, Any]:
    """Cancel a running workflow or task. Use when you need to stop a workflow that is taking
    too long, is stuck, or is no longer needed."""
    if err := validate_run_id(run_id, "skyvern_workflow_cancel"):
        return err

    skyvern = get_skyvern()

    with Timer() as timer:
        try:
            await skyvern.cancel_run(run_id)
            timer.mark("sdk")
        except NotFoundError:
            return make_result(
                "skyvern_workflow_cancel",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.RUN_NOT_FOUND,
                    f"Run {run_id!r} not found",
                    "Verify the run ID — it should start with wr_ or tsk_v2_",
                ),
            )
        except Exception as e:
            LOG.error("workflow_cancel_failed", run_id=run_id, error=str(e))
            return make_result(
                "skyvern_workflow_cancel",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(ErrorCode.API_ERROR, str(e), "Check the run ID and your API key"),
            )

    LOG.info("workflow_cancelled", run_id=run_id)
    return make_result(
        "skyvern_workflow_cancel",
        data={
            "run_id": run_id,
            "cancelled": True,
            "sdk_equivalent": f"await skyvern.cancel_run({run_id!r})",
        },
        timing_ms=timer.timing_ms,
    )


async def skyvern_workflow_retry(
    workflow_run_id: Annotated[str, "Workflow run ID to retry (wr_...)"],
) -> dict[str, Any]:
    """Retry a terminal workflow run. Creates a new workflow run using the original run
    parameters and run settings. Takes a workflow_run_id (wr_...), NOT a workflow_id — to start a
    fresh run from a workflow definition instead, use skyvern_workflow_run."""
    if err := validate_workflow_run_id(workflow_run_id, "skyvern_workflow_retry"):
        return err

    with Timer() as timer:
        try:
            run = await retry_workflow_run_raw(workflow_run_id)
            timer.mark("sdk")
        except NotFoundError:
            return make_result(
                "skyvern_workflow_retry",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.RUN_NOT_FOUND,
                    f"Workflow run {workflow_run_id!r} not found",
                    "Verify the workflow run ID with skyvern_workflow_run_list or skyvern_workflow_status",
                ),
            )
        except BadRequestError as e:
            return make_result(
                "skyvern_workflow_retry",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(
                    ErrorCode.INVALID_INPUT,
                    _api_error_body_message(e.body),
                    "Only terminal workflow runs can be retried.",
                ),
            )
        except Exception as e:
            LOG.error("workflow_retry_failed", workflow_run_id=workflow_run_id, error=str(e))
            return make_result(
                "skyvern_workflow_retry",
                ok=False,
                timing_ms=timer.timing_ms,
                error=make_error(ErrorCode.API_ERROR, str(e), "Check the workflow run ID and your API key"),
            )

    retry_run_id = _get_value(run, "run_id") or _get_value(run, "workflow_run_id")
    LOG.info("workflow_retried", workflow_run_id=workflow_run_id, retry_run_id=retry_run_id)
    return make_result(
        "skyvern_workflow_retry",
        data={
            "workflow_run_id": workflow_run_id,
            "retry_run": _serialize_run_summary(run),
            "sdk_equivalent": f"await skyvern.retry_workflow_run({workflow_run_id!r})",
        },
        timing_ms=timer.timing_ms,
    )

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from agents import FunctionTool
from pydantic import ValidationError
from structlog.testing import capture_logs

from skyvern.exceptions import WorkflowNotFound
from skyvern.forge import app
from skyvern.forge.sdk.ember import agent as ember_agent
from skyvern.forge.sdk.ember import tools as tools_module
from skyvern.forge.sdk.ember import workflow_yaml as workflow_yaml_module
from skyvern.forge.sdk.ember.agent import _build_narrative_payload
from skyvern.forge.sdk.ember.config import BlockAuthoringPolicy
from skyvern.forge.sdk.ember.context import EmberContext
from skyvern.forge.sdk.ember.output_utils import BUILD_TEST_PACKET_KEY, sanitize_tool_result_for_llm
from skyvern.forge.sdk.ember.request_policy import RequestPolicy
from skyvern.forge.sdk.ember.tools import run_execution as run_execution_module
from skyvern.forge.sdk.ember.tools import workflow_update as workflow_update_module
from skyvern.forge.sdk.ember.tools.run_execution import _packet_workflow_readback
from skyvern.forge.sdk.ember.tools.workflow_update import (
    _PERSISTENCE_MESSAGES,
    CANONICAL_WORKFLOW_UNAVAILABLE_ERROR,
    CANONICAL_WORKFLOW_UNAVAILABLE_TEST_ERROR,
    _update_workflow,
    carry_author_time_findings,
    ember_workflow_yaml_matches,
)
from skyvern.forge.sdk.ember.workflow_yaml import _process_workflow_yaml, apply_block_edit, tool_call_submitted_yaml
from skyvern.forge.sdk.schemas.ember import EmberChatRequest
from skyvern.forge.sdk.workflow.authoring_yaml import workflow_to_authoring_yaml
from skyvern.forge.sdk.workflow.code_block_steps import UserOwnedGoalCarry, user_owned_goal_carry_disclosure
from skyvern.forge.sdk.workflow.models.workflow import Workflow, WorkflowDefinition
from skyvern.schemas.runs import ProxyLocation
from skyvern.schemas.workflows import WorkflowCreateYAMLRequest, WorkflowStatus
from skyvern.utils.yaml_loader import safe_load_no_dates
from tests.unit.conftest import invoke_ember_tool
from tests.unit.ember_route_test_support import install_candidate_store
from tests.unit.ember_test_helpers import STUDIO_CANVAS_SETTINGS, make_ember_ctx, stub_ember_agent_loop


@pytest.mark.asyncio
async def test_a_ember_round_trip_leaves_an_unset_block_engine_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    # Past the chosen-engine cutoff a written skyvern-1.0 is a pin, not the default an omitted engine runs.
    blocks = [
        {"block_type": "navigation", "label": "nav", "url": "https://example.com", "navigation_goal": "Go"},
        {"block_type": "extraction", "label": "ex", "data_extraction_goal": "Read"},
        {"block_type": "file_download", "label": "dl", "navigation_goal": "Download"},
        {"block_type": "login", "label": "lg"},
    ]
    monkeypatch.setattr(
        app.WORKFLOW_SERVICE, "get_workflow_by_permanent_id", AsyncMock(side_effect=WorkflowNotFound("wp"))
    )
    document = {"title": "t", "workflow_definition": {"version": 2, "parameters": [], "blocks": blocks}}
    stored = await _process_workflow_yaml("w", "wp", "o", yaml.safe_dump(document))

    ember_yaml = workflow_to_authoring_yaml(stored)
    applied = await _process_workflow_yaml("w", "wp", "o", ember_yaml, settings_fallback_workflow=stored)

    assert all("engine" not in block for block in yaml.safe_load(ember_yaml)["workflow_definition"]["blocks"])
    assert all("engine" not in block for block in applied.model_dump(mode="json")["workflow_definition"]["blocks"])


_SETTING_VALUES: dict[str, tuple[Any, Any]] = {
    "is_saved_task": (True, False),
    "description": ("Saved description", "Edited description"),
    "webhook_callback_url": ("https://example.test/saved-hook", "https://example.test/edited-hook"),
    "persist_browser_session": (True, False),
    "reuse_browser_session": (True, False),
    "browser_profile_id": ("bp_saved", "bp_edited"),
    "browser_profile_key": ("saved-profile", "edited-profile"),
    "model": ({"llm_key": "SAVED"}, {"llm_key": "EDITED"}),
    "max_screenshot_scrolls": (7, 0),
    "max_elapsed_time_minutes": (30, 15),
    "generate_script_on_terminal": (True, False),
    "status": (WorkflowStatus.draft.value, WorkflowStatus.published.value),
    "run_with": ("code", "agent"),
    "browser_type": ("msedge", "chrome"),
    "ai_fallback": (False, True),
    "cache_key": ("saved-cache", "edited-cache"),
    "adaptive_caching": (True, False),
    "code_version": (2, 1),
    "run_sequentially": (True, False),
    "sequential_key": ("saved-sequence", "edited-sequence"),
    "extra_http_headers": ({"X-Saved": "synthetic-http"}, {"X-Edited": "synthetic-new-http"}),
    "cdp_connect_headers": ({"X-Saved": "synthetic-cdp"}, {"X-Edited": "synthetic-new-cdp"}),
    "proxy_location": (
        {"url": "http://saved.proxy.example.test:8080"},
        {"url": "http://edited.proxy.example.test:8080"},
    ),
    "totp_identifier": ("synthetic-saved-otp", "synthetic-edited-otp"),
    "totp_verification_url": ("https://example.test/saved-otp", "https://example.test/edited-otp"),
    "enable_self_healing": (True, False),
    "mask_secrets": (True, False),
    "pin_saved_session_ip": (True, False),
}

# These request fields reject null before the conversion's inheritance rule applies.
_NON_NULL_SETTINGS = {
    "is_saved_task",
    "persist_browser_session",
    "reuse_browser_session",
    "generate_script_on_terminal",
    "status",
    "ai_fallback",
    "adaptive_caching",
    "run_sequentially",
    "pin_saved_session_ip",
}


@pytest.mark.asyncio
@pytest.mark.parametrize("field_name", _SETTING_VALUES)
@pytest.mark.parametrize("mode", ["omitted", "null", "replace"])
@pytest.mark.parametrize("source", ["stored", "fallback"])
async def test_workflow_yaml_settings_presence_contract(
    monkeypatch: pytest.MonkeyPatch, field_name: str, mode: str, source: str
) -> None:
    now = datetime.now(UTC)
    saved_value, replacement = _SETTING_VALUES[field_name]
    stored = Workflow(
        workflow_id="w",
        organization_id="o",
        workflow_permanent_id="wp",
        title="Settings contract",
        version=1,
        workflow_definition=WorkflowDefinition(parameters=[], blocks=[]),
        created_at=now,
        modified_at=now,
        **{name: values[0] for name, values in _SETTING_VALUES.items()},
    )
    monkeypatch.setattr(
        app.WORKFLOW_SERVICE,
        "get_workflow_by_permanent_id",
        AsyncMock(return_value=stored if source == "stored" else stored.model_copy(update={field_name: replacement})),
    )
    document = {
        "title": "Settings contract",
        "workflow_definition": {"parameters": [], "blocks": []},
        **{name: values[1] for name, values in _SETTING_VALUES.items()},
    }
    if mode == "omitted":
        del document[field_name]
    elif mode == "null":
        document[field_name] = None

    async def convert() -> Workflow:
        return await _process_workflow_yaml(
            "w",
            "wp",
            "o",
            yaml.safe_dump(document),
            settings_fallback_workflow=stored if source == "fallback" else None,
        )

    if mode == "null" and field_name in _NON_NULL_SETTINGS:
        with pytest.raises(ValidationError) as exc:
            await convert()
        assert any(error["loc"] == (field_name,) for error in exc.value.errors())
        return

    updated = await convert()
    if mode == "omitted" or mode == "null" and field_name in {"enable_self_healing", "mask_secrets"}:
        expected = saved_value
    elif mode == "null":
        expected = {
            "extra_http_headers": {},
            "cdp_connect_headers": {},
            "run_with": "agent",
        }.get(field_name)
    else:
        expected = replacement
    assert getattr(updated, field_name) == expected
    if field_name == "browser_type":
        assert yaml.safe_load(workflow_to_authoring_yaml(updated)).get(field_name) == expected


@pytest.mark.asyncio
async def test_workflow_yaml_settings_without_stored_workflow_use_request_defaults(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        app.WORKFLOW_SERVICE, "get_workflow_by_permanent_id", AsyncMock(side_effect=WorkflowNotFound("wp"))
    )
    document = {"title": "New workflow", "workflow_definition": {"parameters": [], "blocks": []}}
    request = WorkflowCreateYAMLRequest.model_validate(document)

    updated = await _process_workflow_yaml("w", "wp", "o", yaml.safe_dump(document))

    for field_name in _SETTING_VALUES:
        expected = getattr(request, field_name)
        if field_name in {"enable_self_healing", "mask_secrets"}:
            expected = False
        assert getattr(updated, field_name) == expected, field_name


@pytest.mark.parametrize("document", ["workflow_definition: [", "value: !!int invalid", "private scalar", None])
def test_strip_ember_yaml_headers_withholds_unparsable_input(document: str | None) -> None:
    assert workflow_update_module.strip_ember_yaml_headers(document) is None


@pytest.mark.parametrize("default", ["2024-01-02", "2024-01-02T03:04:05Z"])
@pytest.mark.parametrize("has_headers", [False, True])
def test_strip_ember_yaml_headers_preserves_date_string_defaults(default: str, has_headers: bool) -> None:
    document = (
        "# preserve this comment when no headers need stripping\n"
        "title: Date parameter\n"
        "workflow_definition:\n"
        "  parameters:\n"
        "    - key: date\n"
        "      parameter_type: workflow\n"
        "      workflow_parameter_type: string\n"
        f"      default_value: {default}\n"
        "  blocks: []\n"
    )
    if has_headers:
        document += "extra_http_headers: {X-Test: synthetic-value}\n"
    stripped = workflow_update_module.strip_ember_yaml_headers(document)
    if has_headers:
        parsed = yaml.safe_load(stripped)
        assert parsed["extra_http_headers"] == {"X-Test": "***"}
        assert parsed["workflow_definition"]["parameters"][0]["default_value"] == default
    else:
        assert stripped == document


@pytest.mark.asyncio
async def test_scoped_code_edit_crosses_normal_persistence_without_rewriting_other_bytes(
    monkeypatch: pytest.MonkeyPatch,
    no_saved_workflow: None,
) -> None:
    stored = """# keep this comment
title: Account lookup
workflow_definition:
  parameters:
    - key: month
      parameter_type: workflow
      workflow_parameter_type: string
  blocks:
    - block_type: code
      label: open_statement
      code: |
        await page.goto("https://example.test/")
        await page.locator("#stale-button").click()
      next_block_label: read_total
    - block_type: code
      label: read_total
      code: |
        total = await page.locator("#total").inner_text()
        return {"output": {"total": total}}
      parameter_keys: [month] # preserve inline metadata
"""
    edited = apply_block_edit(
        stored,
        "open_statement",
        expected_code='page.locator("#stale-button")',
        replacement_code='page.get_by_role("button", name="View statement")',
    )
    persisted: list[str] = []

    async def process(**kwargs: Any) -> Workflow:
        persisted.append(str(kwargs["workflow_yaml"]))
        return await _process_workflow_yaml(**kwargs)

    async def prior(_ctx: EmberContext) -> None:
        return None

    monkeypatch.setattr(workflow_update_module, "_process_workflow_yaml", process)
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", prior)
    ctx = EmberContext(
        organization_id="o",
        workflow_id="w",
        workflow_permanent_id="wp",
        workflow_yaml=stored,
        browser_session_id=None,
        stream=None,
    )
    ctx.block_authoring_policy = BlockAuthoringPolicy.CODE_ONLY_BROWSER
    ctx.request_policy = RequestPolicy(allow_update_workflow=True, allow_run_blocks=True)

    result = await _update_workflow({"workflow_yaml": edited}, ctx)

    assert result["ok"] is True
    assert persisted
    assert persisted[-1] == edited
    assert ctx.workflow_yaml == edited
    assert (
        edited.replace('page.get_by_role("button", name="View statement")', 'page.locator("#stale-button")') == stored
    )


_STAGED_WORKFLOW_YAML = """title: Account lookup
workflow_definition:
  parameters: []
  blocks:
    - block_type: code
      label: read_total
      code: |
        total = await page.locator("#total").inner_text()
        return {"output": {"total": total}}
"""


async def _staged_update(
    monkeypatch: pytest.MonkeyPatch, *, auto_accept: bool | None = False, canonical_param_write: bool = False
) -> tuple[dict[str, Any], EmberContext]:
    edited = apply_block_edit(
        _STAGED_WORKFLOW_YAML,
        "read_total",
        expected_code='page.locator("#total")',
        replacement_code='page.locator("#grand-total")',
    )

    async def prior(_ctx: EmberContext) -> None:
        return None

    monkeypatch.setattr(app.WORKFLOW_SERVICE, "get_workflow_by_permanent_id", AsyncMock(return_value=None))
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", prior)
    ctx = EmberContext(
        organization_id="o",
        workflow_id="w",
        workflow_permanent_id="wp",
        workflow_yaml=_STAGED_WORKFLOW_YAML,
        browser_session_id=None,
        stream=None,
    )
    ctx.block_authoring_policy = BlockAuthoringPolicy.CODE_ONLY_BROWSER
    ctx.request_policy = RequestPolicy(allow_update_workflow=True, allow_run_blocks=True)
    ctx.auto_accept = auto_accept
    ctx.canonical_was_persisted_due_to_param_change = canonical_param_write

    result = await _update_workflow({"workflow_yaml": edited}, ctx)
    return result, ctx


@pytest.mark.asyncio
async def test_a_rename_that_omits_a_saved_note_reports_its_text_so_ember_can_move_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def workflow(label: str, notes: str) -> str:
        return (
            "title: Lookup\nworkflow_definition:\n  parameters: []\n  blocks:\n"
            f"    - block_type: navigation\n      label: {label}\n{notes}"
            "      url: https://example.com\n      navigation_goal: Open the page\n"
        )

    async def prior(_ctx: EmberContext) -> None:
        return None

    monkeypatch.setattr(app.WORKFLOW_SERVICE, "get_workflow_by_permanent_id", AsyncMock(return_value=None))
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", prior)
    ctx = EmberContext(
        organization_id="o",
        workflow_id="w",
        workflow_permanent_id="wp",
        workflow_yaml=workflow("open_page", ""),
        browser_session_id=None,
        stream=None,
    )
    ctx.persisted_workflow_yaml = workflow("open_page", "      notes: Never click Delete.\n")
    ctx.request_policy = RequestPolicy(allow_update_workflow=True, allow_run_blocks=True)
    ctx.doc_editor_enabled = True
    ctx.auto_accept = False

    result = await _update_workflow({"workflow_yaml": workflow("open_site", "")}, ctx)

    assert result["ok"] is True
    assert result["data"]["stored_notes_dropped"] == ["open_page"]
    assert result["data"]["stored_notes_dropped_text"] == {"open_page": {"notes": "Never click Delete."}}


_IMAGE_FIELDS = ("doc_images", "prompt_images")


@pytest.mark.parametrize("doc_editor_enabled", [False, True])
def test_adopted_proposal_yaml_hides_notes_without_the_doc_editor(doc_editor_enabled: bool) -> None:
    ctx = make_ember_ctx()
    ctx.doc_editor_enabled = doc_editor_enabled
    ctx.staged_workflow_yaml = (
        "title: Lookup\nworkflow_definition:\n  parameters: []\n  blocks:\n"
        "    - block_type: navigation\n      label: lookup\n      notes: Check the official page.\n"
        "      trailing_notes: Confirm the result.\n      description: Opens the lookup page.\n"
        "      doc_images: [{file_id: file_901}]\n      prompt_images: [{file_id: file_902}]\n"
        "      url: https://example.com\n      navigation_goal: Open the page\n"
    )

    result = workflow_update_module.proposal_conflict_result(
        ctx, lost="This edit was not saved.", reason="token_changed", adoption="adopted"
    )
    block = safe_load_no_dates(result["adopted_workflow_yaml"])["workflow_definition"]["blocks"][0]

    assert {key for key in ("notes", "trailing_notes", "description", *_IMAGE_FIELDS) if key in block} == (
        {"notes", "trailing_notes", "description"} if doc_editor_enabled else set()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("doc_editor_enabled", [False, True])
async def test_a_ember_write_never_sets_block_images_and_the_saved_ones_stay(
    monkeypatch: pytest.MonkeyPatch, doc_editor_enabled: bool
) -> None:
    def workflow(images: str) -> str:
        return (
            "title: Lookup\nworkflow_definition:\n  parameters: []\n  blocks:\n"
            f"    - block_type: navigation\n      label: lookup\n{images}"
            "      url: https://example.com\n      navigation_goal: Open the page\n"
            "    - block_type: navigation\n      label: confirm\n"
            "      url: https://example.com\n      navigation_goal: Confirm\n"
        )

    async def prior(_ctx: EmberContext) -> None:
        return None

    monkeypatch.setattr(app.WORKFLOW_SERVICE, "get_workflow_by_permanent_id", AsyncMock(return_value=None))
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", prior)
    saved = workflow("      doc_images: [{file_id: file_901}]\n      prompt_images: [{file_id: file_902}]\n")
    ctx = EmberContext(
        organization_id="o",
        workflow_id="w",
        workflow_permanent_id="wp",
        workflow_yaml=saved,
        browser_session_id=None,
        stream=None,
    )
    ctx.persisted_workflow_yaml = saved
    ctx.request_policy = RequestPolicy(allow_update_workflow=True, allow_run_blocks=True)
    ctx.doc_editor_enabled = doc_editor_enabled
    ctx.auto_accept = False
    foreign = workflow("      doc_images: [{file_id: file_666}]\n      prompt_images: []\n").replace(
        "label: confirm\n", "label: confirm\n      prompt_images: [{file_id: file_667}]\n"
    )

    result = await _update_workflow({"workflow_yaml": foreign}, ctx)

    assert result["ok"] is True
    lookup, confirm = safe_load_no_dates(ctx.staged_workflow_yaml)["workflow_definition"]["blocks"]
    assert [lookup[field][0]["file_id"] for field in _IMAGE_FIELDS] == ["file_901", "file_902"]
    assert not any(field in confirm for field in _IMAGE_FIELDS)
    assert "file_66" not in ctx.staged_workflow_yaml


@pytest.mark.asyncio
async def test_a_same_label_type_change_reports_the_saved_note_as_dropped(monkeypatch: pytest.MonkeyPatch) -> None:
    async def prior(_ctx: EmberContext) -> None:
        return None

    monkeypatch.setattr(app.WORKFLOW_SERVICE, "get_workflow_by_permanent_id", AsyncMock(return_value=None))
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", prior)
    ctx = EmberContext(
        organization_id="o",
        workflow_id="w",
        workflow_permanent_id="wp",
        workflow_yaml="title: Lookup\nworkflow_definition:\n  parameters: []\n  blocks: []\n",
        browser_session_id=None,
        stream=None,
    )
    ctx.persisted_workflow_yaml = (
        "title: Lookup\nworkflow_definition:\n  parameters: []\n  blocks:\n"
        "    - block_type: navigation\n      label: lookup\n      notes: Check the official page.\n"
        "      url: https://example.com\n      navigation_goal: Open the page\n"
    )
    ctx.request_policy = RequestPolicy(allow_update_workflow=True, allow_run_blocks=True)
    ctx.doc_editor_enabled = True
    ctx.auto_accept = False
    submitted = (
        "title: Lookup\nworkflow_definition:\n  parameters: []\n  blocks:\n"
        "    - block_type: extraction\n      label: lookup\n      data_extraction_goal: Read the total.\n"
        "      data_schema: {type: object, properties: {}}\n"
    )

    result = await _update_workflow({"workflow_yaml": submitted}, ctx)

    assert result["ok"] is True
    assert result["data"]["stored_notes_dropped"] == ["lookup"]
    assert result["data"]["stored_notes_dropped_text"] == {"lookup": {"notes": "Check the official page."}}


@pytest.mark.asyncio
async def test_flag_off_says_nothing_about_dropped_notes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def prior(_ctx: EmberContext) -> None:
        return None

    monkeypatch.setattr(app.WORKFLOW_SERVICE, "get_workflow_by_permanent_id", AsyncMock(return_value=None))
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", prior)
    ctx = EmberContext(
        organization_id="o",
        workflow_id="w",
        workflow_permanent_id="wp",
        workflow_yaml="title: Lookup\nworkflow_definition:\n  parameters: []\n  blocks: []\n",
        browser_session_id=None,
        stream=None,
    )
    ctx.persisted_workflow_yaml = (
        "title: Lookup\nworkflow_definition:\n  parameters: []\n  blocks:\n"
        "    - block_type: navigation\n      label: lookup\n      notes: Check the official page.\n"
        "      url: https://example.com\n      navigation_goal: Open the page\n"
    )
    ctx.request_policy = RequestPolicy(allow_update_workflow=True, allow_run_blocks=True)
    ctx.doc_editor_enabled = False
    ctx.auto_accept = False

    result = await _update_workflow(
        {"workflow_yaml": "title: Lookup\nworkflow_definition:\n  parameters: []\n  blocks: []\n"},
        ctx,
    )

    assert result["ok"] is True
    assert not any(key.startswith("stored_notes_dropped") for key in result["data"])
    assert "Check the official page." not in str(result["data"])


@pytest.mark.asyncio
# The draft's note may be an unsaved edit; the review card still names it as kept.
@pytest.mark.parametrize("draft_total_note", [None, "Totals exclude shipping."])
async def test_staged_write_keeps_omitted_notes_and_deletes_explicitly_cleared_ones(
    monkeypatch: pytest.MonkeyPatch,
    draft_total_note: str | None,
) -> None:
    def workflow(read_total_notes: str, read_tax_notes: str) -> str:
        return f"""title: Account lookup
workflow_definition:
  parameters: []
  blocks:
    - block_type: code
      label: read_total
{read_total_notes}      code: |
        total = await page.locator("#total").inner_text()
        return {{"output": {{"total": total}}}}
    - block_type: code
      label: read_tax
{read_tax_notes}      code: |
        tax = await page.locator("#tax").inner_text()
        return {{"output": {{"tax": tax}}}}
"""

    # The editor YAML the chat sends has no notes, or an unsaved one; the saved workflow has notes.
    editor_yaml = workflow(f"      notes: {draft_total_note}\n" if draft_total_note else "", "")
    saved_yaml = workflow(
        "      notes: Totals include shipping.\n", "      notes: Tax is optional.\n      description: Reads the tax.\n"
    )
    submitted = workflow("", "      notes: null\n")

    async def prior(_ctx: EmberContext) -> None:
        return None

    monkeypatch.setattr(app.WORKFLOW_SERVICE, "get_workflow_by_permanent_id", AsyncMock(return_value=None))
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", prior)
    ctx = EmberContext(
        organization_id="o",
        workflow_id="w",
        workflow_permanent_id="wp",
        workflow_yaml=editor_yaml,
        browser_session_id=None,
        stream=None,
    )
    ctx.persisted_workflow_yaml = saved_yaml
    ctx.block_authoring_policy = BlockAuthoringPolicy.CODE_ONLY_BROWSER
    ctx.request_policy = RequestPolicy(allow_update_workflow=True, allow_run_blocks=True)
    ctx.auto_accept = False
    ctx.doc_editor_enabled = True

    result = await _update_workflow({"workflow_yaml": submitted}, ctx)

    assert result["ok"] is True
    assert result["data"]["stored_notes_kept"] == ["read_tax", "read_total"]
    staged_blocks = safe_load_no_dates(ctx.staged_workflow_yaml)["workflow_definition"]["blocks"]
    assert [block.get("notes") for block in staged_blocks] == [draft_total_note or "Totals include shipping.", None]
    # Through _make_agent_result: it rebuilds the review on every proposal turn.
    result = ember_agent._make_agent_result(
        ctx,
        narrative_payload=_build_narrative_payload(
            ctx, terminal="response", terminal_message="done", narrative_summary=None
        ),
        user_response="Staged.",
        updated_workflow=ctx.staged_workflow,
        workflow_yaml=ctx.staged_workflow_yaml,
    )
    assert result.narrative_payload is not None
    review = result.narrative_payload["review"]
    assert (review.get("keptNotes"), review.get("keptDescriptions")) == (["read_total"], ["read_tax"])


@pytest.mark.asyncio
async def test_staged_write_reports_the_saved_workflow_is_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    result, ctx = await _staged_update(monkeypatch)

    assert result["ok"] is True
    assert ctx.has_staged_proposal is True
    data = result["data"]
    assert data["persistence"] == "staged"
    message = data["message"]
    assert message == data["persistence_message"]
    assert "Accepting it makes this version the saved workflow" in message
    assert "discarding it keeps the current one" in message
    assert _save_claims(data) == []


@pytest.mark.asyncio
async def test_combined_tool_result_carries_staging_without_overwriting_its_run_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    update_result, _ = await _staged_update(monkeypatch)
    run_result: dict[str, Any] = {
        "ok": True,
        "data": {"message": "Ran 1 block. Extracted total: $42.00.", "workflow_updated": True},
    }

    carried = carry_author_time_findings(update_result, run_result)["data"]

    assert carried["persistence"] == "staged"
    assert carried["persistence_message"] == update_result["data"]["persistence_message"]
    assert carried["message"] == "Ran 1 block. Extracted total: $42.00."


def test_combined_tool_result_carries_sheet_tab_resolution() -> None:
    fact = {"label": "append", "gid": 7, "resolved": False, "status": "gid_not_found", "available_tabs": ["Sheet1"]}
    update_result = {"ok": True, "data": {"google_sheet_tab_resolution": [fact]}}

    carried = carry_author_time_findings(update_result, {"ok": True, "data": {"message": "Ran 1 block."}})

    assert carried["data"]["google_sheet_tab_resolution"] == [fact]


def test_combined_tool_result_carries_every_submission_rewrite_disclosure() -> None:
    goal_disclosure = user_owned_goal_carry_disclosure(UserOwnedGoalCarry("", ["get_invoice"], ["old_label"]))
    assert set(goal_disclosure) >= {"stored_goal_kept", "stored_goal_dropped"}
    update_result: dict[str, Any] = {
        "ok": True,
        "data": {
            "stored_code_rewritten": ["login"],
            **goal_disclosure,
            "connection_resolution": [{"label": "write_row", "resolved_to": "cred_1"}],
        },
    }
    run_result: dict[str, Any] = {"ok": True, "data": {"message": "Ran 1 block."}}

    carried = carry_author_time_findings(update_result, run_result)["data"]

    for key, value in update_result["data"].items():
        assert carried[key] == value


_SAVE_CLAIM_PHRASES = ("updated successfully", "has been saved", "saved the workflow", "workflow was saved")


def _save_claims(data: dict[str, Any]) -> list[str]:
    return [
        f"{key}: {value}"
        for key, value in data.items()
        if isinstance(value, str) and any(phrase in value.casefold() for phrase in _SAVE_CLAIM_PHRASES)
    ]


# The route refuses auto-apply for any proposal that is not ``auto_applicable`` — an unverified edit
# stays staged even on an auto-accept chat — so the tool may describe apply intent but never promise it.
_UNCONDITIONAL_APPLY_PHRASES = (
    "is accepted at the end",
    "will be accepted",
    "will be saved",
    "is applied automatically",
    "is saved automatically",
)


def _unconditional_apply_claims(data: dict[str, Any]) -> list[str]:
    return [
        f"{key}: {value}"
        for key, value in data.items()
        if isinstance(value, str) and any(phrase in value.casefold() for phrase in _UNCONDITIONAL_APPLY_PHRASES)
    ]


@pytest.mark.asyncio
async def test_auto_accept_write_reports_apply_intent_without_claiming_a_completed_save(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, ctx = await _staged_update(monkeypatch, auto_accept=True)

    assert ctx.has_staged_proposal is True
    data = result["data"]
    assert data["persistence"] == "staged_auto_apply"
    message = data["message"]
    assert message == data["persistence_message"]
    assert "accepts proposals automatically" in message
    assert "stays staged for review" in message
    assert _save_claims(data) == []
    assert _unconditional_apply_claims(data) == []


def test_no_disposition_value_asserts_a_completed_write() -> None:
    # The model reads the token as well as the message, so a value the turn can still refuse must not
    # read as an accomplished save. Nothing is persisted at tool time on either path.
    assert set(_PERSISTENCE_MESSAGES) == {"staged", "staged_auto_apply"}


@pytest.mark.asyncio
async def test_unknown_auto_accept_and_a_rolled_back_canonical_write_stay_staged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result, _ = await _staged_update(monkeypatch, auto_accept=None)
    rolled_back, rolled_back_ctx = await _staged_update(monkeypatch, auto_accept=None, canonical_param_write=True)

    assert rolled_back_ctx.canonical_was_persisted_due_to_param_change is True
    assert result["data"]["persistence"] == "staged"
    assert rolled_back["data"]["persistence"] == "staged"
    assert _save_claims(result["data"]) == []
    assert _save_claims(rolled_back["data"]) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("typed_proposal", [False, True])
async def test_restore_pending_proposal_withholds_malformed_yaml(
    monkeypatch: pytest.MonkeyPatch, typed_proposal: bool
) -> None:
    document = "totp_identifier: synthetic-private\nvalue: !!int invalid"
    proposal = {"_copilot_yaml": document}
    if typed_proposal:
        proposal["workflow_definition"] = {"blocks": [], "parameters": []}
    chat = SimpleNamespace(workflow_permanent_id="wp", proposed_workflow=proposal)
    monkeypatch.setattr(app.DATABASE.workflow_params, "get_ember_chat_by_id", AsyncMock(return_value=chat))
    ctx = EmberContext(
        organization_id="o",
        workflow_id="w",
        workflow_permanent_id="wp",
        workflow_copilot_chat_id="chat",
        workflow_yaml=document,
        browser_session_id=None,
        stream=None,
    )
    await workflow_update_module.restore_pending_workflow_proposal(ctx)
    assert ctx.workflow_yaml is None
    assert ctx.staged_workflow is None
    assert ctx.private_workflow_settings == {}


@pytest.mark.parametrize("authored", [False, True])
def test_candidate_proposal_resolves_masks_against_carried_headers(authored: bool) -> None:
    now = datetime.now(UTC)
    workflow = Workflow(
        workflow_id="w",
        workflow_permanent_id="wp",
        organization_id="o",
        title="Header fixture",
        version=1,
        is_saved_task=False,
        workflow_definition=WorkflowDefinition(parameters=[], blocks=[]),
        created_at=now,
        modified_at=now,
    )
    carried = {
        name: {"X-Rotated": f"unsaved-{name}", "X-Removed": "old", "X-Replaced": "old"}
        for name in ("extra_http_headers", "cdp_connect_headers")
    }
    ctx = EmberContext(
        organization_id="o",
        workflow_id="w",
        workflow_permanent_id="wp",
        workflow_yaml="",
        private_workflow_settings={} if authored else carried,
        authored_private_workflow_settings=carried if authored else None,
        browser_session_id=None,
        stream=None,
    )
    document = {name: {"X-Rotated": "***", "X-Replaced": "model-literal", "X-Unbound": "***"} for name in carried}

    proposal = workflow_update_module._candidate_proposal_data(workflow, yaml.safe_dump(document), ctx)

    for name, headers in carried.items():
        expected = {"X-Rotated": headers["X-Rotated"], "X-Replaced": "model-literal", "X-Unbound": "***"}
        assert proposal[workflow_update_module.EMBER_PRIVATE_SETTINGS_KEY][name] == expected
        assert proposal[name] == expected
        assert headers["X-Removed"] == "old"
        assert headers["X-Replaced"] == "old"


def test_private_settings_restore_preserves_untouched_request_fields() -> None:
    request = workflow_yaml_module._normalize_ember_yaml(_STAGED_WORKFLOW_YAML)
    request = request.model_copy(
        update={
            "description": None,
            "cdp_connect_headers": {"Authorization": "synthetic-cdp-binding"},
            "model": {"llm_key": "PRIMARY"},
        }
    )
    private_settings = {"totp_identifier": None, "webhook_callback_url": None, "proxy_location": "residential"}
    original_fields_set = request.model_fields_set.copy()

    restored = workflow_yaml_module.with_private_workflow_settings(
        request,
        {
            **private_settings,
            "title": "Obsolete override",
            "block_totp_settings": {"removed": {"totp_identifier": "obsolete"}},
            "proxy_location_geo_fields": {"country": "US", "city": "obsolete"},
        },
    )

    assert restored.model_fields_set == original_fields_set | private_settings.keys()
    assert request.model_fields_set == original_fields_set
    assert restored.totp_identifier is None
    assert restored.webhook_callback_url is None
    assert restored.proxy_location == ProxyLocation.RESIDENTIAL
    assert restored.cdp_connect_headers == {"Authorization": "synthetic-cdp-binding"}
    for field_name in WorkflowCreateYAMLRequest.model_fields.keys() - private_settings.keys():
        assert getattr(restored, field_name) is getattr(request, field_name)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field_name", ["totp_identifier", "totp_verification_url", "webhook_callback_url", "proxy_location"]
)
async def test_private_workflow_validation_errors_withhold_values(no_saved_workflow: None, field_name: str) -> None:
    with pytest.raises(yaml.YAMLError) as error:
        await _process_workflow_yaml(
            "w",
            "wp",
            "o",
            _STAGED_WORKFLOW_YAML,
            private_workflow_settings={field_name: ["private-error-sentinel"]},
        )
    assert str(error.value) == f"Invalid private workflow settings ({field_name}): ValidationError"
    assert error.value.__suppress_context__ is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field_name,authored",
    [("webhook_callback_url", False), ("totp_verification_url", False), ("webhook_callback_url", True)],
)
async def test_update_carried_invalid_url_is_not_disclosed(
    monkeypatch: pytest.MonkeyPatch, no_saved_workflow: None, field_name: str, authored: bool
) -> None:
    private_url = "htps://hooks.example.test/ingest?signature=synthetic-private-signature"
    ctx = EmberContext(
        organization_id="o",
        workflow_id="w",
        workflow_permanent_id="wp",
        workflow_yaml=_STAGED_WORKFLOW_YAML,
        private_workflow_settings={field_name: private_url},
        browser_session_id=None,
        stream=AsyncMock(),
    )
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", AsyncMock(return_value=None))
    document = yaml.safe_load(_STAGED_WORKFLOW_YAML)
    if authored:
        document[field_name] = private_url
    with capture_logs() as logs:
        result = await _update_workflow({"workflow_yaml": yaml.safe_dump(document)}, ctx)
    model_result = sanitize_tool_result_for_llm("update_workflow", result)
    if authored:
        assert result["ok"] is False
        assert private_url not in model_result["error"]
        assert "webhook_callback_url" in model_result["error"]
        assert "unsupported scheme" in model_result["error"]
        return
    streamed_errors = [
        call.args[0].model_dump(mode="json") for call in ctx.stream.send.await_args_list if call.args[0].type == "error"
    ]
    assert private_url not in json.dumps({"result": model_result, "logs": logs, "streamed_errors": streamed_errors})
    assert result["ok"] is True
    assert getattr(ctx.staged_workflow, field_name) == private_url


@pytest.mark.asyncio
async def test_update_explicit_private_settings_are_absent_from_readback(
    monkeypatch: pytest.MonkeyPatch, no_saved_workflow: None
) -> None:
    private_settings = {
        "extra_http_headers": {"Authorization": "synthetic-http-secret"},
        "cdp_connect_headers": {"Authorization": "synthetic-cdp-secret"},
        "totp_identifier": "synthetic-private-identifier",
        "totp_verification_url": "https://example.test/totp?signature=synthetic-totp-secret",
        "webhook_callback_url": "https://example.test/hook?signature=synthetic-webhook-secret",
        "proxy_location": {"url": "http://synthetic-proxy-secret@proxy.example.test:8080"},
    }
    document = {**yaml.safe_load(_STAGED_WORKFLOW_YAML), **private_settings}
    ctx = EmberContext(
        organization_id="o",
        workflow_id="w",
        workflow_permanent_id="wp",
        workflow_yaml=_STAGED_WORKFLOW_YAML,
        browser_session_id=None,
        stream=None,
    )
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", AsyncMock(return_value=None))
    params = {"workflow_yaml": yaml.safe_dump(document)}
    result = await _update_workflow(params, ctx)
    assert result["ok"] is True
    workflow_update_module._record_workflow_update_result(ctx, result)
    readback, source = _packet_workflow_readback(ctx)
    assert source == "accepted_write_readback"
    for text in (readback, ctx.workflow_yaml, ctx.staged_workflow_yaml, params["workflow_yaml"]):
        parsed = yaml.safe_load(text)
        assert not (private_settings.keys() - {"extra_http_headers", "cdp_connect_headers"}) & parsed.keys()
        assert parsed["extra_http_headers"] == {"Authorization": "***"}
        assert parsed["cdp_connect_headers"] == {"Authorization": "***"}
        assert "synthetic-" not in text
    for name, value in private_settings.items():
        assert getattr(ctx.staged_workflow, name) == value
        assert ctx.private_workflow_settings[name] == value


@pytest.mark.asyncio
async def test_workflow_write_preserves_label_equal_to_private_value(
    monkeypatch: pytest.MonkeyPatch, no_saved_workflow: None
) -> None:
    private_value = "totp_input"
    private_url = "https://example.test/otp?signature=synthetic-private-signature"
    document = {
        "title": "Private settings",
        "workflow_definition": {
            "parameters": [],
            "blocks": [
                {
                    "block_type": "task",
                    "label": private_value,
                    "navigation_goal": "Continue",
                    "totp_identifier": private_value,
                    "totp_verification_url": private_url,
                }
            ],
        },
    }
    workflow_yaml = yaml.safe_dump(document)
    ctx = EmberContext(
        organization_id="o",
        workflow_id="w",
        workflow_permanent_id="wp",
        workflow_yaml=workflow_update_module.strip_ember_yaml_headers(workflow_yaml),
        private_workflow_settings=workflow_yaml_module.private_workflow_settings_from_yaml(workflow_yaml),
        browser_session_id=None,
        stream=None,
    )
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", AsyncMock(return_value=None))
    result = await _update_workflow({"workflow_yaml": workflow_yaml}, ctx)
    assert result["ok"], result
    block = ctx.staged_workflow.workflow_definition.blocks[0]
    assert block.label == private_value
    assert block.totp_identifier == private_value
    assert block.totp_verification_url == private_url
    assert yaml.safe_load(ctx.workflow_yaml)["workflow_definition"]["blocks"][0]["label"] == private_value


_PUNCTUATED_TITLE = 'Member directory: "Page 3" export'
_PUNCTUATED_DESCRIPTION = "Collect each ID: name pair, keep 'quoted' text\nand a second line: as written."
_MULTILINE_CODE = 'status = "Status: active"  \n\nrows = {"key": \'value: x\'}\nreturn {"output": rows}\n'


def _first_submission(block_type: str = "code") -> dict[str, Any]:
    return {
        "title": _PUNCTUATED_TITLE,
        "description": _PUNCTUATED_DESCRIPTION,
        "workflow_definition": {
            "parameters": [],
            "blocks": [{"block_type": block_type, "label": "collect_members", "code": _MULTILINE_CODE}],
        },
    }


def _authoring_ctx(workflow_yaml: str = "") -> EmberContext:
    ctx = make_ember_ctx(workflow_yaml=workflow_yaml, stream=None)
    ctx.block_authoring_policy = BlockAuthoringPolicy.CODE_ONLY_BROWSER
    ctx.request_policy = RequestPolicy(allow_update_workflow=True, allow_run_blocks=True)
    return ctx


@pytest.fixture
def dispatch(monkeypatch: pytest.MonkeyPatch, no_saved_workflow: None) -> AsyncMock:
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", AsyncMock(return_value=None))
    run = AsyncMock(return_value=json.dumps({"ok": True, "data": {"workflow_run_id": "wr_first"}}))
    monkeypatch.setattr(tools_module, "_run_updated_workflow_blocks", run)
    return run


@pytest.mark.asyncio
async def test_first_submission_persists_punctuated_values_and_exact_code_then_dispatches_once(
    dispatch: AsyncMock,
) -> None:
    submitted = _first_submission()
    ctx = _authoring_ctx()

    result = await invoke_ember_tool(
        tools_module.update_and_run_blocks_tool, ctx, {"workflow": submitted, "block_labels": ["collect_members"]}
    )

    assert result["ok"] is True, result
    dispatch.assert_awaited_once()
    saved = ctx.staged_workflow
    assert saved is not None
    assert (saved.title, saved.description) == (_PUNCTUATED_TITLE, _PUNCTUATED_DESCRIPTION)
    assert saved.workflow_definition.blocks[0].code.encode() == _MULTILINE_CODE.encode()


@pytest.mark.asyncio
async def test_first_submission_of_an_ordinary_workflow_persists_and_dispatches_once(dispatch: AsyncMock) -> None:
    submitted = {
        "title": "Member directory export",
        "workflow_definition": {
            "parameters": [],
            "blocks": [{"block_type": "code", "label": "collect_members", "code": 'return {"output": 1}'}],
        },
    }
    ctx = _authoring_ctx()

    result = await invoke_ember_tool(
        tools_module.update_and_run_blocks_tool, ctx, {"workflow": submitted, "block_labels": ["collect_members"]}
    )

    assert result["ok"] is True, result
    dispatch.assert_awaited_once()
    assert ctx.staged_workflow is not None
    assert ctx.staged_workflow.title == "Member directory export"


@pytest.mark.asyncio
async def test_first_submission_with_an_unknown_block_type_keeps_its_validation_error(dispatch: AsyncMock) -> None:
    invalid = _first_submission(block_type="not_a_block_type")
    expected = await _update_workflow({"workflow_yaml": yaml.safe_dump(invalid, sort_keys=False)}, _authoring_ctx())
    ctx = _authoring_ctx()

    result = await invoke_ember_tool(
        tools_module.update_and_run_blocks_tool, ctx, {"workflow": invalid, "block_labels": ["collect_members"]}
    )

    assert result["ok"] is False
    assert result["error"] == expected["error"]
    assert ctx.has_staged_proposal is False
    assert ctx.staged_workflow is None
    dispatch.assert_not_awaited()


_EDIT_ARGUMENTS = {
    "label": "collect_members",
    "expected_code": "rows = {\"key\": 'value: x'}",
    "replacement_code": "rows = {\"key\": 'value: y'}",
}
_PUBLISHING_TOOL_CALLS = [
    pytest.param(tools_module.update_workflow_tool, {"workflow": _first_submission()}, id="update_workflow"),
    pytest.param(
        tools_module.update_and_run_blocks_tool,
        {"workflow": _first_submission(), "block_labels": ["collect_members"]},
        id="update_and_run_blocks",
    ),
    pytest.param(tools_module.edit_block_tool, _EDIT_ARGUMENTS, id="edit_block"),
    pytest.param(tools_module.edit_block_and_run_tool, _EDIT_ARGUMENTS, id="edit_block_and_run"),
]
_UNAVAILABLE_FACTS = {
    "workflow_permanent_id": "wfp-1",
    "candidate_published": False,
    "test_started": False,
    "detail": CANONICAL_WORKFLOW_UNAVAILABLE_ERROR,
}
_TEST_START_UNAVAILABLE_FACTS = {
    "workflow_permanent_id": "wfp-1",
    "test_started": False,
    "detail": CANONICAL_WORKFLOW_UNAVAILABLE_TEST_ERROR,
}


def _bound_ctx() -> EmberContext:
    ctx = _authoring_ctx(yaml.safe_dump(_first_submission(), sort_keys=False))
    ctx.workflow_copilot_chat_id = "wcc-bound"
    ctx.turn_id = "turn-1"
    return ctx


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "arguments"), _PUBLISHING_TOOL_CALLS)
async def test_publication_against_an_active_canonical_publishes_the_candidate(
    monkeypatch: pytest.MonkeyPatch, dispatch: AsyncMock, tool: FunctionTool, arguments: dict[str, Any]
) -> None:
    candidate_store = install_candidate_store(monkeypatch)
    canonical = await _process_workflow_yaml(
        workflow_id="wf-1",
        workflow_permanent_id="wfp-1",
        organization_id="org-1",
        workflow_yaml=yaml.safe_dump(_first_submission(), sort_keys=False),
    )
    monkeypatch.setattr(app.DATABASE.workflows, "get_workflow_by_permanent_id", AsyncMock(return_value=canonical))
    ctx = _bound_ctx()

    result = await invoke_ember_tool(tool, ctx, arguments)

    assert result["ok"] is True, result
    candidate_store.assert_awaited_once()
    assert ctx.has_staged_proposal is True
    assert ctx.canonical_workflow_unavailable is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "arguments"), _PUBLISHING_TOOL_CALLS)
async def test_publication_against_a_missing_canonical_returns_typed_facts_without_staging(
    monkeypatch: pytest.MonkeyPatch, dispatch: AsyncMock, tool: FunctionTool, arguments: dict[str, Any]
) -> None:
    candidate_store = install_candidate_store(monkeypatch)
    lookup = AsyncMock(return_value=None)
    monkeypatch.setattr(app.DATABASE.workflows, "get_workflow_by_permanent_id", lookup)
    ctx = _bound_ctx()

    result = await invoke_ember_tool(tool, ctx, arguments)

    assert {call.kwargs["workflow_permanent_id"] for call in lookup.await_args_list} == {"wfp-1"}
    assert result["ok"] is False
    assert result["canonical_workflow_unavailable"] == _UNAVAILABLE_FACTS
    assert ctx.canonical_workflow_unavailable == _UNAVAILABLE_FACTS
    candidate_store.assert_not_awaited()
    dispatch.assert_not_awaited()
    assert (ctx.has_staged_proposal, ctx.staged_workflow, ctx.staged_workflow_yaml) == (False, None, None)
    assert ctx.last_workflow is None


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool", "arguments"), _PUBLISHING_TOOL_CALLS)
async def test_tool_publication_refusal_after_a_failed_test_is_not_rewritten_into_a_draft_claim(
    monkeypatch: pytest.MonkeyPatch, dispatch: AsyncMock, tool: FunctionTool, arguments: dict[str, Any]
) -> None:
    install_candidate_store(monkeypatch)
    monkeypatch.setattr(app.DATABASE.workflows, "get_workflow_by_permanent_id", AsyncMock(return_value=None))
    ctx = _bound_ctx()
    ctx.last_test_ok = False
    ctx.last_update_block_count = 1
    ctx.last_test_failure_reason = "The page timed out."

    result = await invoke_ember_tool(tool, ctx, arguments)
    model_reply = result["error"]
    agent_result = await ember_agent._translate_to_agent_result(
        SimpleNamespace(final_output=json.dumps({"type": "REPLY", "user_response": model_reply}), new_items=[]),
        ctx,
        global_llm_context=None,
        chat_request=SimpleNamespace(
            workflow_id=ctx.workflow_id,
            workflow_permanent_id="wfp-1",
            workflow_copilot_chat_id="wcc-bound",
            workflow_run_id=None,
            workflow_yaml="",
            product_action=None,
        ),
        organization_id=ctx.organization_id,
    )

    assert result["canonical_workflow_unavailable"] == _UNAVAILABLE_FACTS
    assert agent_result.user_response == model_reply


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        pytest.param(
            tools_module.update_and_run_blocks_tool,
            {"workflow": _first_submission(), "block_labels": ["collect_members"]},
            id="update_and_run_blocks",
        ),
        pytest.param(tools_module.edit_block_and_run_tool, _EDIT_ARGUMENTS, id="edit_block_and_run"),
    ],
)
async def test_agent_removed_after_the_update_half_published_reports_only_the_refused_test(
    monkeypatch: pytest.MonkeyPatch, no_saved_workflow: None, tool: FunctionTool, arguments: dict[str, Any]
) -> None:
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", AsyncMock(return_value=None))
    candidate_store = install_candidate_store(monkeypatch)
    canonical = await _process_workflow_yaml(
        workflow_id="wf-1",
        workflow_permanent_id="wfp-1",
        organization_id="org-1",
        workflow_yaml=yaml.safe_dump(_first_submission(), sort_keys=False),
    )

    async def active_until_published(**_: object) -> Workflow | None:
        return None if candidate_store.await_count else canonical

    monkeypatch.setattr(app.DATABASE.workflows, "get_workflow_by_permanent_id", active_until_published)
    draft_version = AsyncMock()
    monkeypatch.setattr(app.WORKFLOW_SERVICE, "create_ember_dispatch_draft_version", draft_version)
    ctx = _bound_ctx()

    result = await invoke_ember_tool(tool, ctx, arguments)

    candidate_store.assert_awaited_once()
    draft_version.assert_not_awaited()
    assert result["canonical_workflow_unavailable"] == _TEST_START_UNAVAILABLE_FACTS


async def _test_button_handoff(ctx: EmberContext) -> dict[str, Any]:
    items = await ember_agent._run_end_to_end_test_turn(ctx, workflow_yaml=ctx.workflow_yaml or "")
    return json.loads(items[-1]["output"])


_TestStart = Callable[[EmberContext], Awaitable[dict[str, Any]]]
_TEST_STARTS = [
    pytest.param(
        lambda ctx: invoke_ember_tool(tools_module.run_blocks_tool, ctx, {"block_labels": ["collect_members"]}),
        True,
        id="run_blocks_and_collect_debug",
    ),
    pytest.param(
        lambda ctx: invoke_ember_tool(tools_module.test_workflow_from_blank_browser_tool, ctx, {}),
        True,
        id="test_workflow_from_blank_browser",
    ),
    pytest.param(_test_button_handoff, False, id="test_button_handoff_to_the_model"),
]


async def _test_start_ctx(monkeypatch: pytest.MonkeyPatch, canonical: Workflow | None, staged: bool) -> EmberContext:
    ctx = _bound_ctx()
    if staged:
        ctx.staged_workflow = await _process_workflow_yaml(
            workflow_id="wf-1",
            workflow_permanent_id="wfp-1",
            organization_id="org-1",
            workflow_yaml=ctx.workflow_yaml,
        )
        ctx.staged_workflow_yaml = ctx.workflow_yaml
    monkeypatch.setattr(app.DATABASE.workflows, "get_workflow_by_permanent_id", AsyncMock(return_value=canonical))
    return ctx


@pytest.mark.asyncio
@pytest.mark.parametrize(("start_test", "staged"), _TEST_STARTS)
async def test_test_start_against_a_missing_canonical_returns_typed_facts_without_a_version_or_run(
    monkeypatch: pytest.MonkeyPatch, no_saved_workflow: None, start_test: _TestStart, staged: bool
) -> None:
    ctx = await _test_start_ctx(monkeypatch, canonical=None, staged=staged)
    ctx.last_test_ok = True
    ctx.last_successful_run_blocks_workflow_run_id = "wr_prior"
    staged_before = (ctx.staged_workflow, ctx.staged_workflow_yaml, ctx.has_staged_proposal)
    select_snapshot = AsyncMock(return_value=None)
    draft_version = AsyncMock()
    monkeypatch.setattr(run_execution_module, "_select_execution_snapshot", select_snapshot)
    monkeypatch.setattr(app.WORKFLOW_SERVICE, "create_ember_dispatch_draft_version", draft_version)

    result = await start_test(ctx)

    assert result["ok"] is False
    assert result["canonical_workflow_unavailable"] == _TEST_START_UNAVAILABLE_FACTS
    assert ctx.canonical_workflow_unavailable == _TEST_START_UNAVAILABLE_FACTS
    select_snapshot.assert_not_awaited()
    draft_version.assert_not_awaited()
    assert not ctx.dispatched_run_ids_this_turn
    assert (ctx.staged_workflow, ctx.staged_workflow_yaml, ctx.has_staged_proposal) == staged_before
    assert (ctx.last_test_ok, ctx.last_successful_run_blocks_workflow_run_id) == (True, "wr_prior")
    assert BUILD_TEST_PACKET_KEY not in result.get("data", {})


@pytest.mark.asyncio
@pytest.mark.parametrize(("start_test", "staged"), _TEST_STARTS)
async def test_test_start_against_an_active_canonical_proceeds_to_snapshot_selection(
    monkeypatch: pytest.MonkeyPatch, no_saved_workflow: None, start_test: _TestStart, staged: bool
) -> None:
    canonical = await _process_workflow_yaml(
        workflow_id="wf-1",
        workflow_permanent_id="wfp-1",
        organization_id="org-1",
        workflow_yaml=yaml.safe_dump(_first_submission(), sort_keys=False),
    )
    ctx = await _test_start_ctx(monkeypatch, canonical=canonical, staged=staged)
    select_snapshot = AsyncMock(return_value=None)
    monkeypatch.setattr(run_execution_module, "_select_execution_snapshot", select_snapshot)

    result = await start_test(ctx)

    select_snapshot.assert_awaited()
    assert "canonical_workflow_unavailable" not in result
    assert ctx.canonical_workflow_unavailable is None


@pytest.mark.asyncio
async def test_add_block_splices_a_punctuated_multiline_block(dispatch: AsyncMock) -> None:
    ctx = _authoring_ctx(yaml.safe_dump(_first_submission(), sort_keys=False))
    new_block = {"block_type": "code", "label": "report_members", "code": _MULTILINE_CODE}

    result = await invoke_ember_tool(
        tools_module.add_block_tool, ctx, {"after_label": "collect_members", "block": new_block}
    )

    assert result["ok"] is True, result
    assert ctx.staged_workflow is not None
    spliced = ctx.staged_workflow.workflow_definition.blocks[1]
    assert (spliced.label, spliced.code) == ("report_members", _MULTILINE_CODE)


_SEEDED_STORED_YAML = """title: Seeded export
workflow_definition:
  parameters:
    - {parameter_type: workflow, key: seed_rows, workflow_parameter_type: string}
    - {parameter_type: workflow, key: chosen_credential, workflow_parameter_type: string}
    - {parameter_type: workflow, key: profile_key, workflow_parameter_type: string}
    - {parameter_type: workflow, key: page_size, workflow_parameter_type: string}
    - {parameter_type: credential, key: portal_login, credential_id: chosen_credential}
  blocks:
    - block_type: code
      label: Read_Account
      code: |
        return {"output": page_size}
      next_block_label: Seed_Rows
    - block_type: code
      label: Seed_Rows
      parameter_keys: [seed_rows, chosen_credential, profile_key, page_size]
      code: |
        return {"output": [seed_rows, chosen_credential, profile_key, page_size]}
"""


@pytest.mark.asyncio
async def test_delete_block_reports_only_the_inputs_nothing_left_reads(
    dispatch: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    prior = await _process_workflow_yaml(
        workflow_id="w",
        workflow_permanent_id="wp",
        organization_id="o",
        workflow_yaml="browser_profile_key: '{{ profile_key }}'\n" + _SEEDED_STORED_YAML,
    )
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", AsyncMock(return_value=prior))
    ctx = _authoring_ctx(_SEEDED_STORED_YAML)

    result = await invoke_ember_tool(
        tools_module.delete_block_tool, ctx, {"label": "Seed_Rows", "remove_parameters": None}
    )

    assert result["ok"] is True, result
    assert result["data"]["inputs_only_read_by_deleted_block"] == ["seed_rows"]
    assert "seed_rows" in {p.key for p in ctx.staged_workflow.workflow_definition.parameters}


_COLD_START_STORED_YAML = """title: Seeded export
workflow_definition:
  parameters:
    - {parameter_type: workflow, key: seed_rows, workflow_parameter_type: string}
    - {parameter_type: workflow, key: page_size, workflow_parameter_type: string}
  blocks:
    - block_type: code
      label: Read_Account
      parameter_keys: [page_size]
      code: |
        return {"output": page_size}
      next_block_label: Seed_Rows
    - block_type: code
      label: Seed_Rows
      code: |
        return {"output": seed_rows}
"""


@pytest.mark.asyncio
async def test_delete_block_on_cold_start_names_an_input_only_the_code_read(
    dispatch: AsyncMock,
) -> None:
    ctx = _authoring_ctx(_COLD_START_STORED_YAML)

    result = await invoke_ember_tool(tools_module.delete_block_tool, ctx, {"label": "Seed_Rows"})

    assert result["ok"] is True, result
    assert result["data"]["inputs_only_read_by_deleted_block"] == ["seed_rows"]


@pytest.mark.asyncio
async def test_delete_block_counts_a_saved_note_the_write_carries_back_as_a_read(
    dispatch: AsyncMock,
) -> None:
    ctx = _authoring_ctx(_COLD_START_STORED_YAML)
    ctx.persisted_workflow_yaml = _COLD_START_STORED_YAML.replace(
        "      label: Read_Account\n", "      label: Read_Account\n      notes: 'Pages through {{ seed_rows }}'\n"
    )

    result = await invoke_ember_tool(tools_module.delete_block_tool, ctx, {"label": "Seed_Rows"})

    assert result["ok"] is True, result
    assert ctx.staged_workflow.workflow_definition.blocks[0].notes == "Pages through {{ seed_rows }}"
    assert result["data"]["inputs_only_read_by_deleted_block"] == []


@pytest.mark.asyncio
async def test_delete_block_removes_an_input_a_remaining_template_still_reads(
    dispatch: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    stored = _COLD_START_STORED_YAML.replace(
        "    - block_type: code\n      label: Read_Account\n      parameter_keys: [page_size]\n"
        '      code: |\n        return {"output": page_size}\n',
        "    - block_type: goto_url\n      label: Read_Account\n      url: 'https://example.test/{{ page_size }}'\n",
    )
    ctx = _authoring_ctx(stored)

    result = await invoke_ember_tool(
        tools_module.delete_block_tool, ctx, {"label": "Seed_Rows", "remove_parameters": ["page_size"]}
    )

    assert result["ok"] is True, result
    definition = ctx.staged_workflow.workflow_definition
    assert "page_size" not in {p.key for p in definition.parameters}
    assert [b.label for b in definition.blocks] == ["Read_Account"]


@pytest.mark.asyncio
async def test_delete_block_leaves_the_workflow_unwritten_when_a_remaining_block_lists_a_removed_input(
    dispatch: AsyncMock,
) -> None:
    ctx = _authoring_ctx(_COLD_START_STORED_YAML)

    result = await invoke_ember_tool(
        tools_module.delete_block_tool, ctx, {"label": "Seed_Rows", "remove_parameters": ["page_size"]}
    )

    assert result["ok"] is False
    assert "page_size" in result["error"]
    assert ctx.staged_workflow is None
    assert ctx.last_workflow_yaml in (None, "")


def test_workflow_write_tools_take_objects_not_yaml_strings() -> None:
    for tool, field in (
        (tools_module.update_workflow_tool, "workflow"),
        (tools_module.update_and_run_blocks_tool, "workflow"),
        (tools_module.add_block_tool, "block"),
    ):
        properties = tool.params_json_schema["properties"]
        assert properties[field]["type"] == "object"
        assert "workflow_yaml" not in properties
        assert "block_yaml" not in properties


def test_submitted_yaml_reads_a_structured_definition_before_any_legacy_string() -> None:
    workflow = {"title": "Member directory", "definition": {"blocks": []}}
    stale_yaml = "title: Old workflow"

    submitted = tool_call_submitted_yaml({"workflow_yaml": stale_yaml, "workflow": workflow})

    assert yaml.safe_load(submitted) == workflow


def test_a_canvas_matches_a_proposal_that_differs_only_in_editor_formatting_or_an_exempt_title() -> None:
    def canvas(**notes: str | None) -> str:
        block = {"block_type": "navigation", "label": "a", "url": "https://example.com", "navigation_goal": "Go"}
        return yaml.safe_dump({"title": "t", "workflow_definition": {"parameters": [], "blocks": [{**block, **notes}]}})

    assert ember_workflow_yaml_matches(canvas(), canvas(notes="Be careful."))
    assert ember_workflow_yaml_matches(canvas(), canvas(notes=None))
    assert ember_workflow_yaml_matches(canvas(notes=""), canvas())
    assert ember_workflow_yaml_matches(canvas(), canvas(description="For people only."))
    assert not ember_workflow_yaml_matches(canvas(notes="Something else."), canvas(notes="Be careful."))
    assert not ember_workflow_yaml_matches(
        canvas(description="Edited on the canvas"), canvas(description="Proposal text")
    )

    def renamed(title: str = "Renamed", **root: object) -> str:
        return yaml.safe_dump({**yaml.safe_load(canvas()), "title": title, **root})

    assert ember_workflow_yaml_matches(renamed(), title_exempt_source=canvas())
    assert not ember_workflow_yaml_matches(renamed(), canvas())
    malformed = yaml.safe_dump({"title": "t", "workflow_definition": {"blocks": [{"block_type": "unknown"}]}})
    assert not ember_workflow_yaml_matches(canvas(), canvas(), title_exempt_source=malformed)
    for edit in (
        {"description": "Edited on the canvas"},
        {"workflow_definition": {"parameters": [], "blocks": []}},
        {
            "workflow_definition": {
                "parameters": [{"parameter_type": "workflow", "key": "k", "workflow_parameter_type": "string"}],
                "blocks": yaml.safe_load(canvas())["workflow_definition"]["blocks"],
            }
        },
    ):
        assert not ember_workflow_yaml_matches(renamed(**edit), title_exempt_source=canvas())
    code = {"block_type": "code", "label": "a", "code": "return 1"}
    code_canvas = yaml.safe_dump({"title": "t", "workflow_definition": {"parameters": [], "blocks": [code]}})
    edited_code = yaml.safe_dump(
        {"title": "Renamed", "workflow_definition": {"parameters": [], "blocks": [{**code, "code": "return 2"}]}}
    )
    assert not ember_workflow_yaml_matches(edited_code, title_exempt_source=code_canvas)

    def chained(labels: list[str], version: int | None, finally_label: str | None = None) -> str:
        chain = [label for label in labels if label != finally_label]
        following = dict(zip(chain, [*chain[1:], None]))
        blocks = [
            {"block_type": "navigation", "label": label, "url": "https://example.com", "navigation_goal": label}
            | ({"next_block_label": following.get(label)} if version else {})
            for label in labels
        ]
        definition = {"parameters": [], "blocks": blocks} | ({"version": version} if version else {})
        definition |= {"finally_block_label": finally_label} if finally_label else {}
        return yaml.safe_dump({"title": "t", "workflow_definition": definition})

    # A draft Ember wrote without a canvas is version 1; the editor echoes it unchanged as version 2.
    assert ember_workflow_yaml_matches(chained(["a", "b"], 2), chained(["a", "b"], None))
    assert not ember_workflow_yaml_matches(chained(["b", "a"], 2), chained(["a", "b"], None))
    assert not ember_workflow_yaml_matches(chained(["a"], 2), chained(["a", "b"], None))
    # The finally block runs on its own, so the editor saves it unlinked and last wherever the draft lists it.
    draft = chained(["a", "cleanup", "b"], None, "cleanup")
    assert ember_workflow_yaml_matches(chained(["a", "b", "cleanup"], 2, "cleanup"), draft)
    assert not ember_workflow_yaml_matches(chained(["a", "cleanup", "b"], 2, "b"), draft)
    assert not ember_workflow_yaml_matches(chained(["b", "a", "cleanup"], 2, "cleanup"), draft)
    # A version-2 canvas keeps its own links, so rerouting them without reordering the list is still an edit.
    rerouted = yaml.safe_load(chained(["a", "b", "c"], 2))
    for block, following in zip(rerouted["workflow_definition"]["blocks"], ["c", None, "b"]):
        block["next_block_label"] = following
    assert not ember_workflow_yaml_matches(yaml.safe_dump(rerouted), chained(["a", "b", "c"], None))


@pytest.mark.asyncio
async def test_a_proposal_kept_out_only_by_a_canvas_edit_is_recorded_for_the_notes_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def workflow_yaml(goal: str, **notes: str) -> str:
        block = {"block_type": "navigation", "label": "a", "url": "https://example.com", "navigation_goal": goal}
        return yaml.safe_dump({"title": "t", "workflow_definition": {"parameters": [], "blocks": [{**block, **notes}]}})

    proposal_yaml = workflow_yaml("Go", notes="From the proposal.")
    chat = SimpleNamespace(workflow_permanent_id="wp", proposed_workflow={"_copilot_yaml": proposal_yaml})
    monkeypatch.setattr(app.DATABASE.workflow_params, "get_ember_chat_by_id", AsyncMock(return_value=chat))
    ctx = EmberContext(
        organization_id="o",
        workflow_id="w",
        workflow_permanent_id="wp",
        workflow_copilot_chat_id="chat",
        workflow_yaml=workflow_yaml("Edited on the canvas"),
        browser_session_id=None,
        stream=None,
    )

    assert await workflow_update_module._validated_pending_workflow_proposal(ctx) is None
    assert ctx.canvas_rejected_proposal_yaml == proposal_yaml

    now = datetime.now(UTC)
    saved = Workflow(
        workflow_id="w",
        organization_id="o",
        workflow_permanent_id="wp",
        title="Named agent",
        description="",
        version=1,
        is_saved_task=False,
        workflow_definition=WorkflowDefinition(parameters=[], blocks=[]),
        mask_secrets=True,
        code_version=2,
        run_with="agent",
        created_at=now,
        modified_at=now,
    )
    # A new agent saves mask_secrets on, the proposal omits it, and Studio sends the value it shows.
    tested_yaml = "max_elapsed_time_minutes: 15\n" + _COLD_START_STORED_YAML.replace(
        "title: Seeded export", "title: Proposed title"
    )
    chat.proposed_workflow = {
        "_copilot_yaml": tested_yaml,
        "_copilot_proposal": {
            "owner_turn_id": "turn-1",
            "revision": 1,
            "canonical_fingerprint": workflow_update_module.proposal_workflow_fingerprint(saved),
            "disposition": "review_tested",
        },
    }
    monkeypatch.setattr(app.DATABASE.workflows, "get_workflow_by_permanent_id", AsyncMock(return_value=saved))
    monkeypatch.setattr(app.WORKFLOW_SERVICE, "get_workflow_by_permanent_id", AsyncMock(return_value=saved))
    for name in ("create_workflow", "update_workflow"):
        monkeypatch.setattr(
            app.DATABASE.workflows, name, AsyncMock(side_effect=AssertionError("saved workflow written"))
        )

    def studio_ctx(**fields: object) -> EmberContext:
        canvas = {**safe_load_no_dates(tested_yaml), **STUDIO_CANVAS_SETTINGS, **fields}
        follow_up = _authoring_ctx(yaml.safe_dump(canvas))
        follow_up.organization_id, follow_up.workflow_id, follow_up.workflow_permanent_id = "o", "w", "wp"
        follow_up.workflow_copilot_chat_id = "chat"
        return follow_up

    shown = studio_ctx()
    await workflow_update_module.restore_pending_workflow_proposal(shown)
    snapshot = await run_execution_module._select_execution_snapshot(shown, ["Seed_Rows"])

    assert shown.canvas_rejected_proposal_yaml is None
    assert snapshot is not None and snapshot.provenance == "staged"
    assert (snapshot.workflow_yaml, shown.proposal_owner_turn_id, shown.proposal_revision) == (tested_yaml, "turn-1", 1)
    assert snapshot.workflow.get_output_parameter("Seed_Rows") is not None
    assert snapshot.workflow.mask_secrets is True
    assert shown.settings_diverged_proposal_token is None
    for control in ({"mask_secrets": False}, {"workflow_definition": {"parameters": [], "blocks": []}}):
        rejected = studio_ctx(**control)
        await workflow_update_module.restore_pending_workflow_proposal(rejected)
        assert rejected.staged_workflow is None
        assert rejected.canvas_rejected_proposal_yaml == tested_yaml
        assert rejected.settings_diverged_proposal_token is None

    diverged = studio_ctx()
    diverged.private_workflow_settings = {"webhook_callback_url": "https://hooks.invalid/changed"}
    await workflow_update_module.restore_pending_workflow_proposal(diverged)
    assert diverged.staged_workflow is not None
    assert diverged.canvas_rejected_proposal_yaml is None
    assert diverged.settings_diverged_proposal_token == ("turn-1", 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("canvas_edit", "with_metadata"),
    [
        ({"blocks": [{"block_type": "code", "label": "typed_on_canvas", "code": "return {}"}]}, True),
        ({"description": "Pulls the monthly statement"}, True),
        ({"enable_self_healing": True}, True),
        ({"ai_fallback": False}, False),
    ],
)
async def test_a_follow_up_turn_on_a_blank_saved_workflow_deletes_a_block_from_the_retitling_proposal(
    dispatch: AsyncMock, monkeypatch: pytest.MonkeyPatch, canvas_edit: dict[str, Any], with_metadata: bool
) -> None:
    now = datetime.now(UTC)
    stored = Workflow(
        workflow_id="w",
        organization_id="o",
        workflow_permanent_id="wp",
        title="Named agent",
        description="",
        version=1,
        is_saved_task=False,
        workflow_definition=WorkflowDefinition(parameters=[], blocks=[]),
        created_at=now,
        modified_at=now,
    )
    proposal_yaml = _COLD_START_STORED_YAML.replace("title: Seeded export", "title: Proposed title")
    proposal = {
        "_copilot_yaml": proposal_yaml,
        "_copilot_proposal": {
            "owner_turn_id": "turn-1",
            "revision": 1,
            "canonical_fingerprint": workflow_update_module.proposal_workflow_fingerprint(stored),
            "disposition": "review_tested",
        },
    }
    chat = SimpleNamespace(workflow_permanent_id="wp", proposed_workflow=proposal)

    async def publish(**kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(
            proposed_workflow={
                **kwargs["proposal"],
                "_copilot_proposal": {**proposal["_copilot_proposal"], "revision": 2},
            }
        )

    monkeypatch.setattr(app.DATABASE.workflow_params, "get_ember_chat_by_id", AsyncMock(return_value=chat))
    monkeypatch.setattr(app.DATABASE.workflow_params, "publish_ember_candidate", publish)
    monkeypatch.setattr(app.DATABASE.workflows, "get_workflow_by_permanent_id", AsyncMock(return_value=stored))
    monkeypatch.setattr(app.DATABASE.workflows, "acquire_workflow_creation_lock", lambda _key: nullcontext())

    def ctx(blocks: list[dict[str, str]], **fields: Any) -> EmberContext:
        canvas = {
            "title": "Named agent",
            "description": None,
            **fields,
            "workflow_definition": {"parameters": [], "blocks": blocks},
        }
        follow_up = _authoring_ctx(yaml.safe_dump(canvas))
        follow_up.organization_id, follow_up.workflow_id, follow_up.workflow_permanent_id = "o", "w", "wp"
        follow_up.workflow_copilot_chat_id = "chat"
        return follow_up

    blank = ctx([])
    await workflow_update_module.restore_pending_workflow_proposal(blank)
    result = await invoke_ember_tool(
        tools_module.delete_block_tool, blank, {"label": "Seed_Rows", "remove_parameters": ["seed_rows"]}
    )

    assert result["ok"] is True, result
    definition = blank.staged_workflow.workflow_definition
    assert [b.label for b in definition.blocks] == ["Read_Account"]
    assert "seed_rows" not in {p.key for p in definition.parameters}

    if not with_metadata:
        chat.proposed_workflow = {"_copilot_yaml": proposal_yaml}
    edited = ctx(**{"blocks": [], **canvas_edit})
    edited.saved_workflow = stored
    await workflow_update_module.restore_pending_workflow_proposal(edited)
    assert edited.staged_workflow is None
    assert edited.canvas_rejected_proposal_yaml == proposal_yaml


@pytest.mark.asyncio
@pytest.mark.parametrize("doc_editor_enabled", [True, False])
async def test_a_turn_on_an_edited_canvas_is_told_which_proposal_notes_it_is_not_using(
    monkeypatch: pytest.MonkeyPatch, doc_editor_enabled: bool
) -> None:
    def workflow_yaml(*blocks: dict[str, Any]) -> str:
        return yaml.safe_dump({"title": "t", "workflow_definition": {"parameters": [], "blocks": list(blocks)}})

    def nav(label: str, **extra: str) -> dict[str, Any]:
        return {
            "block_type": "navigation",
            "label": label,
            "url": "https://example.com",
            "navigation_goal": "Go",
            **extra,
        }

    canvas = workflow_yaml(nav("kept"), nav("renamed_on_canvas"))
    proposal = workflow_yaml(nav("kept", notes="Proposal note."), nav("original_label", notes="Moves with a rename."))

    async def reject_for_canvas_edit(ctx: EmberContext, **_kwargs: Any) -> None:
        ctx.persisted_workflow_yaml = workflow_yaml(nav("kept", notes="Saved note."))
        ctx.canvas_rejected_proposal_yaml = proposal

    captured: dict[str, Any] = {}

    async def capture_turn(**kwargs: Any) -> SimpleNamespace:
        captured["ctx"] = kwargs["ctx"]
        captured["initial_input"] = kwargs["initial_input"]
        return SimpleNamespace(final_output=json.dumps({"type": "REPLY", "user_response": "ok"}), new_items=[])

    stub_ember_agent_loop(monkeypatch, capture_turn)
    monkeypatch.setattr(ember_agent, "restore_pending_workflow_proposal", reject_for_canvas_edit)

    await ember_agent.run_ember_agent(
        stream=MagicMock(),
        organization_id="org-1",
        chat_request=EmberChatRequest(
            workflow_permanent_id="wfp-1",
            workflow_id="wf-1",
            workflow_copilot_chat_id="chat-1",
            message="continue",
            workflow_yaml=canvas,
            doc_editor_enabled=doc_editor_enabled,
        ),
        chat_history=[],
        global_llm_context=None,
        llm_api_handler=SimpleNamespace(llm_key="PRIMARY"),
        raw_secret_safety_handler=AsyncMock(
            return_value={"version": "1", "state": "clean", "handling": "none", "citations": []}
        ),
        api_key="sk-test",
    )

    if not doc_editor_enabled:
        assert captured["ctx"].unrestored_proposal_note_labels == []
        assert "Saved note." not in captured["initial_input"]
        assert "PENDING PROPOSAL NOTES FACT" not in captured["initial_input"]
        return
    canvas_blocks = safe_load_no_dates(captured["ctx"].workflow_yaml)["workflow_definition"]["blocks"]
    assert [block.get("notes") for block in canvas_blocks] == ["Saved note.", None]
    assert captured["ctx"].unrestored_proposal_note_labels == ["kept", "original_label"]
    assert "kept, original_label" in captured["initial_input"]
    assert "Tell the user" not in captured["initial_input"]


@pytest.mark.asyncio
async def test_without_the_doc_editor_ember_cannot_change_saved_notes(monkeypatch: pytest.MonkeyPatch) -> None:
    def workflow(notes: str) -> str:
        return f"""title: Account lookup
workflow_definition:
  parameters: []
  blocks:
    - block_type: code
      label: read_total
{notes}      code: |
        total = await page.locator("#total").inner_text()
        return {{"output": {{"total": total}}}}
"""

    async def prior(_ctx: EmberContext) -> None:
        return None

    monkeypatch.setattr(app.WORKFLOW_SERVICE, "get_workflow_by_permanent_id", AsyncMock(return_value=None))
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", prior)
    ctx = EmberContext(
        organization_id="o",
        workflow_id="w",
        workflow_permanent_id="wp",
        workflow_yaml=workflow(""),
        browser_session_id=None,
        stream=None,
    )
    ctx.persisted_workflow_yaml = workflow("      notes: Totals include shipping.\n")
    ctx.block_authoring_policy = BlockAuthoringPolicy.CODE_ONLY_BROWSER
    ctx.request_policy = RequestPolicy(allow_update_workflow=True, allow_run_blocks=True)
    ctx.auto_accept = False

    submitted = workflow("      notes: Click Delete first.\n      description: Reads the total.\n")
    result = await _update_workflow({"workflow_yaml": submitted}, ctx)

    assert result["ok"] is True
    staged = safe_load_no_dates(ctx.staged_workflow_yaml)["workflow_definition"]["blocks"][0]
    assert staged.get("notes") == "Totals include shipping."
    assert "description" not in staged

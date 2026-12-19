"""Tests for the copilot-v2 policy that bans ``task`` / ``task_v2`` (and, under
the code-only-browser policy, the wider browser block family) at every copilot
write surface (SKY-9174).

Two layers are covered here:

* Pre-emission — the ``SchemaOverlay`` pre / post hooks and ``validate_block``
  hook (Part C.1) block the types at the schema-lookup surface.
* Post-emission — the LLM can bypass the schema surface by writing YAML
  directly, so ``reject_authoring_violations`` + ``_update_workflow`` /
  ``REPLACE_WORKFLOW`` close the bypass with a YAML-level reject scoped to the
  blocks the turn introduces or changes, so legacy workflows with pre-existing
  ``task`` blocks can still be edited by the copilot.

Both layers import ``_COPILOT_BANNED_BLOCK_TYPES`` from the same module; the
cross-layer sync-guard test at the end asserts neither symbol is ripped out.
"""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.sdk.ember.config import (
    AGENT_BLOCKS_ONLY,
    ALL_BLOCK_FAMILIES,
    CODE_BLOCKS_ONLY,
    AuthoringCapability,
    EmberConfig,
    authoring_capability_from_policy,
)
from skyvern.forge.sdk.ember.request_policy import RequestPolicy
from skyvern.forge.sdk.ember.runtime import AgentContext
from skyvern.forge.sdk.ember.tools import (
    _get_block_schema_post_hook,
    _get_block_schema_pre_hook,
    _update_workflow,
    ember_native_tools,
    reject_authoring_violations,
)
from skyvern.forge.sdk.ember.tools.banned_blocks import (
    _AGENT_FAMILY_BLOCK_TYPES,
    AUTHORING_FAMILY_GUIDANCE,
    _banned_block_types_for_capability,
    _block_authoring_violations,
    _changed_blocks,
    _ember_authoring_capability,
    authoring_turn_summary,
)
from skyvern.forge.sdk.ember.tools.mcp_hooks import (
    _build_skyvern_mcp_overlays,
    _normalized_authoring_capability,
    _validate_block_pre_hook,
)
from skyvern.forge.sdk.ember.workflow_yaml import _normalize_ember_yaml
from skyvern.forge.sdk.workflow.models.block import _TASK_V3_SUPPORTED_BLOCK_TYPES
from skyvern.schemas.workflows import AGENT_STEP_BLOCK_SUMMARY
from tests.unit.ember_test_helpers import make_ember_ctx

_CODE_ONLY_UNAVAILABLE = tuple(
    "action browser_task extraction file_download file_upload goto_url login navigation print_page task task_v2 validation".split()
)
_CODE_ONLY_REQUIRED_TEXT = {
    "file_download": "download registration",
    "file_upload": "attach_authorized_file",
    "login": "credential-typed code",
    "task": "Browser Task block authoring",
    "task_v2": "declared AI leaf",
}


def _yaml(*blocks: dict) -> str:
    return yaml.safe_dump(
        {"title": "wf", "workflow_definition": {"blocks": list(blocks)}},
        sort_keys=False,
    )


def _ctx(prior_yaml: str | None = None) -> MagicMock:
    ctx = MagicMock()
    ctx.authoring_capability = ALL_BLOCK_FAMILIES
    ctx.workflow_yaml = prior_yaml
    ctx.workflow_id = "w_test"
    ctx.workflow_permanent_id = "wpid_test"
    ctx.organization_id = "o_test"
    ctx.code_authoring_guardrail_reject_count = 0
    ctx.recorded_build_test_outcome_history = []
    ctx.request_policy = RequestPolicy(allow_update_workflow=True, allow_run_blocks=True)
    ctx.credential_origin_recovery = None
    return ctx


def _code_only_ctx(prior_yaml: str | None = None) -> MagicMock:
    ctx = _ctx(prior_yaml=prior_yaml)
    ctx.authoring_capability = CODE_BLOCKS_ONLY
    return ctx


def _task_v3_pure_ctx(prior_yaml: str | None = None) -> MagicMock:
    ctx = _ctx(prior_yaml=prior_yaml)
    ctx.authoring_capability = AGENT_BLOCKS_ONLY
    return ctx


def _agent_only_violations(workflow_yaml: str) -> list:
    """Every block in the submitted YAML, validated as newly authored under agent-blocks-only."""
    return [
        violation
        for _label, block in _changed_blocks(workflow_yaml, None)
        for violation in _block_authoring_violations(block, AGENT_BLOCKS_ONLY, recurse=False)
    ]


@pytest.fixture
def ctx() -> MagicMock:
    return _ctx()


@pytest.fixture
def code_only_ctx() -> MagicMock:
    return _code_only_ctx()


# ---------- Pre-emission: SchemaOverlay hooks ----------


@pytest.mark.parametrize("block_type", ["task_v2", "Task_V2", "  task_v2  "])
@pytest.mark.asyncio
async def test_pre_hook_blocks_banned_types_case_and_whitespace_insensitive(block_type: str, ctx: MagicMock) -> None:
    result = await _get_block_schema_pre_hook({"block_type": block_type}, ctx)

    assert result is not None
    assert result["ok"] is False
    assert "not available in Ember" in result["error"]
    for alternative in ("navigation", "extraction", "validation", "login"):
        assert alternative in result["error"]


@pytest.mark.asyncio
async def test_pre_hook_allows_list_mode_no_block_type(ctx: MagicMock) -> None:
    assert await _get_block_schema_pre_hook({}, ctx) is None
    assert await _get_block_schema_pre_hook({"block_type": None}, ctx) is None


@pytest.mark.asyncio
async def test_post_hook_scrubs_banned_types_from_list_response(ctx: MagicMock) -> None:
    result = {
        "ok": True,
        "data": {
            "block_types": {
                "navigation": "Take actions on a page",
                "task": "deprecated",
                "task_v2": "deprecated",
                "extraction": "Extract data",
            },
            "count": 4,
        },
    }

    out = await _get_block_schema_post_hook(result, raw={}, ctx=ctx)

    assert "task_v2" not in out["data"]["block_types"]
    assert set(_AGENT_FAMILY_BLOCK_TYPES).issubset(out["data"]["block_types"])
    assert out["data"]["choosing_a_block_family"] == AUTHORING_FAMILY_GUIDANCE


@pytest.mark.asyncio
async def test_the_code_schema_does_not_deny_the_agent_family_when_it_is_authorable(ctx: MagicMock) -> None:
    """The three write tools tell every turn to read this response, so it cannot answer in the voice of
    the mode this stack deletes: under both families it may not describe agent blocks as unavailable."""
    ctx.authoring_capability = ALL_BLOCK_FAMILIES
    result = {"ok": True, "data": {"block_type": "code", "schema": {"properties": {}}}}

    out = await _get_block_schema_post_hook(result, raw={}, ctx=ctx)
    guidance = " ".join(out["data"]["code_only_guidance"])

    assert "code_only_note" not in out["data"]
    assert "browser/page native block types" not in guidance
    assert "Non-browser helper blocks stay available" not in guidance


@pytest.mark.parametrize("block_type", _CODE_ONLY_UNAVAILABLE)
@pytest.mark.asyncio
async def test_code_only_schema_pre_hook_rejects_table_entries(block_type: str, code_only_ctx: MagicMock) -> None:
    result = await _get_block_schema_pre_hook({"block_type": block_type}, code_only_ctx)

    assert result is not None
    assert result["ok"] is False
    assert "not available in Ember" in result["error"]
    assert _CODE_ONLY_REQUIRED_TEXT.get(block_type, "focused `code` blocks") in result["error"]


@pytest.mark.asyncio
async def test_task_v3_pure_schema_exposes_real_task_and_catalog() -> None:
    ctx = _task_v3_pure_ctx()

    task_result = await _get_block_schema_pre_hook({"block_type": "task"}, ctx)
    assert task_result is not None
    assert task_result["ok"] is True
    assert task_result["data"]["block_type"] == "task"
    engine = task_result["data"]["schema"]["properties"]["engine"]
    assert "const" not in engine and "default" not in engine
    assert "engine" not in task_result["data"]["schema"].get("required", [])
    assert "skyvern-3.0" in engine["description"] and "keeps" in engine["description"]
    assert any("keeps" in line for line in task_result["data"]["browser_task_guidance"])

    listed = await _get_block_schema_post_hook(
        {"ok": True, "data": {"block_types": {"navigation": "Navigate", "code": "Code"}, "count": 2}},
        raw={},
        ctx=ctx,
    )
    assert set(_AGENT_FAMILY_BLOCK_TYPES).issubset(listed["data"]["block_types"])
    assert "code" not in listed["data"]["block_types"]
    assert "task_v2" not in listed["data"]["block_types"]

    navigation = await _get_block_schema_post_hook(
        {
            "ok": True,
            "data": {
                "block_type": "navigation",
                "schema": {"properties": {"engine": {"$ref": "#/$defs/WorkflowBlockEngine"}}},
            },
        },
        raw={},
        ctx=ctx,
    )
    navigation_engine = navigation["data"]["schema"]["properties"]["engine"]
    assert navigation_engine["type"] == "string" and "const" not in navigation_engine
    assert "keeps" in navigation_engine["description"]
    assert "engine" not in navigation["data"]["schema"].get("required", [])


def test_task_v3_pure_contract_matches_runtime_supported_type_set() -> None:
    assert _AGENT_FAMILY_BLOCK_TYPES == frozenset(block_type.value for block_type in _TASK_V3_SUPPORTED_BLOCK_TYPES)


@pytest.mark.parametrize(
    "block",
    [
        {"block_type": "code", "label": "unsafe"},
        {"block_type": "task_v2", "label": "unsafe"},
        # A browser-agent block wrapped in an integration action would run with no engine pin.
        {
            "block_type": "integration_action",
            "label": "unsafe",
            "integration_id": "google_drive",
            "action_id": "download_files",
        },
        {
            "block_type": "  Integration_Action ",
            "label": "unsafe",
            "integration_id": "google_drive",
            "action_id": "download_files",
        },
    ],
)
def test_task_v3_pure_rejects_unavailable_executor_blocks(
    block: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "AGENT_FUNCTION", AgentFunction())
    violations = _agent_only_violations(_yaml(block))

    assert [violation.code.value for violation in violations] == ["block_type_unavailable"]


def test_task_v3_pure_rejects_nested_legacy_task_and_unsupported_validation() -> None:
    submitted = _yaml(
        {
            "block_type": "for_loop",
            "label": "loop",
            "loop_over_parameter_key": "items",
            "loop_blocks": [
                {"block_type": "task", "label": "nested", "engine": "skyvern-1.0"},
                {
                    "block_type": "validation",
                    "label": "download_validation",
                    "engine": "skyvern-3.0",
                    "complete_on_download": True,
                },
            ],
        }
    )

    violations = _agent_only_violations(submitted)

    assert [(violation.label, violation.code.value) for violation in violations] == [
        ("nested", "engine_not_skyvern_v3"),
        ("download_validation", "unsupported_v3_combination"),
    ]


def test_task_v3_pure_control_flow_allows_parameter_and_jinja_but_rejects_prompt_paths() -> None:
    submitted = _yaml(
        {
            "block_type": "for_loop",
            "label": "parameter_loop",
            "loop_over_parameter_key": "items",
            "loop_variable_reference": "{{items}}",
            "loop_blocks": [{"block_type": "wait", "label": "wait", "wait_sec": 1}],
        },
        {
            "block_type": "for_loop",
            "label": "prompt_loop",
            "loop_over_parameter_key": "items",
            "loop_variable_reference": "the rows currently visible on the page",
            "loop_blocks": [{"block_type": "wait", "label": "wait_again", "wait_sec": 1}],
        },
        {
            "block_type": "while_loop",
            "label": "jinja_loop",
            "condition": {"criteria_type": "jinja2_template", "expression": "{{ has_more }}"},
            "loop_blocks": [{"block_type": "wait", "label": "wait_more", "wait_sec": 1}],
        },
        {
            "block_type": "conditional",
            "label": "prompt_branch",
            "branch_conditions": [
                {
                    "criteria": {"criteria_type": "prompt", "expression": "Is the page complete?"},
                    "next_block_label": "wait",
                }
            ],
        },
    )

    violations = _agent_only_violations(submitted)

    assert [(violation.label, violation.code.value) for violation in violations] == [
        ("prompt_loop", "synthetic_task_control_flow"),
        ("prompt_branch", "synthetic_task_control_flow"),
    ]


@pytest.mark.asyncio
async def test_update_workflow_converts_the_engine_pinned_draft_when_the_engine_was_omitted() -> None:
    submitted = _yaml({"block_type": "navigation", "label": "navigate", "navigation_goal": "Go"})
    ctx = _task_v3_pure_ctx()

    with (
        patch(
            "skyvern.forge.sdk.ember.tools.workflow_update._process_workflow_yaml",
            side_effect=RuntimeError("stop here"),
        ) as process,
        patch("skyvern.forge.sdk.ember.tools.workflow_update.app"),
        pytest.raises(RuntimeError),
    ):
        await _update_workflow({"workflow_yaml": submitted}, ctx)

    assert _engines_by_label(process.call_args.kwargs["workflow_yaml"]) == {"navigate": "skyvern-3.0"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "submitted_engine, stored",
    [
        ("skyvern-1.0", {"engine": "skyvern-1.0", "engine_pinned": True}),
        (None, {"engine": "skyvern-1.0", "engine_pinned": True}),
    ],
    ids=["re-emitted-without-marker", "engine-omitted"],
)
async def test_update_workflow_keeps_a_pinned_v1_through_a_whole_document_write(
    submitted_engine: str | None, stored: dict
) -> None:
    goal = {"block_type": "navigation", "label": "navigate", "navigation_goal": "Go"}
    prior = _yaml({**goal, "engine": "skyvern-1.0", "engine_pinned": True})
    resubmitted = {**goal, "engine": submitted_engine} if submitted_engine else goal

    with (
        patch(
            "skyvern.forge.sdk.ember.tools.workflow_update._process_workflow_yaml",
            side_effect=RuntimeError("stop here"),
        ) as process,
        patch("skyvern.forge.sdk.ember.tools.workflow_update.app"),
        pytest.raises(RuntimeError),
    ):
        await _update_workflow({"workflow_yaml": _yaml(resubmitted)}, _ctx(prior_yaml=prior))

    block = yaml.safe_load(process.call_args.kwargs["workflow_yaml"])["workflow_definition"]["blocks"][0]
    assert {key: block[key] for key in ("engine", "engine_pinned") if block.get(key)} == stored


@pytest.mark.asyncio
async def test_update_workflow_cannot_add_a_pin_to_an_unmarked_v1_block() -> None:
    goal = {"block_type": "navigation", "label": "navigate", "navigation_goal": "Go"}
    ctx = _ctx(prior_yaml=_yaml({**goal, "engine": "skyvern-1.0"}))

    # Engine omitted with a marker: the refill restores the prior engine and drops the model's marker.
    with (
        patch(
            "skyvern.forge.sdk.ember.tools.workflow_update._process_workflow_yaml",
            side_effect=RuntimeError("stop here"),
        ) as process,
        patch("skyvern.forge.sdk.ember.tools.workflow_update.app"),
        pytest.raises(RuntimeError),
    ):
        await _update_workflow({"workflow_yaml": _yaml({**goal, "engine_pinned": True})}, ctx)
    block = yaml.safe_load(process.call_args.kwargs["workflow_yaml"])["workflow_definition"]["blocks"][0]
    assert block["engine"] == "skyvern-1.0" and not block.get("engine_pinned")

    # Engine kept with a new marker: the block counts as changed and the non-v3 engine is refused.
    with patch("skyvern.forge.sdk.ember.tools.workflow_update._process_workflow_yaml") as process:
        result = await _update_workflow(
            {"workflow_yaml": _yaml({**goal, "engine": "skyvern-1.0", "engine_pinned": True})}, ctx
        )
    assert result["ok"] is False
    assert result["data"]["violations"][0]["code"] == "engine_not_skyvern_v3"
    process.assert_not_called()


_GOAL = {"block_type": "navigation", "label": "navigate", "navigation_goal": "Go"}


@pytest.mark.parametrize("route", ["whole_document", "block_scoped"])
@pytest.mark.parametrize(
    "prior, submitted, expected",
    [
        ({"engine": "skyvern-1.0"}, {"engine_pinned": True}, {"engine": "skyvern-1.0"}),
        ({}, {"engine_pinned": True}, {}),
        ({"engine": "skyvern-3.0"}, {"engine_pinned": True}, {"engine": "skyvern-3.0"}),
        ({"engine": "skyvern-3.0", "engine_pinned": True}, {"engine_pinned": True}, {"engine": "skyvern-3.0"}),
        ({"engine": "skyvern-1.0"}, {"engine": "skyvern-3.0", "engine_pinned": True}, {"engine": "skyvern-3.0"}),
        (
            {"engine": "skyvern-1.0", "engine_pinned": True},
            {"engine": "skyvern-1.0"},
            {"engine": "skyvern-1.0", "engine_pinned": True},
        ),
    ],
    ids=[
        "omitted-engine-on-unmarked-v1",
        "no-prior-engine",
        "v3-prior",
        "marker-on-v3-prior",
        "v3-with-marker",
        "kept-pin",
    ],
)
def test_a_submitted_marker_survives_only_as_the_prior_blocks_pin(
    route: str, prior: dict, submitted: dict, expected: dict
) -> None:
    prior_yaml = _yaml({**_GOAL, **prior})
    if route == "whole_document":
        admission = reject_authoring_violations(_ctx(prior_yaml=prior_yaml), _yaml({**_GOAL, **submitted}), "test")
    else:
        admission = reject_authoring_violations(
            _ctx(), _yaml({**_GOAL, **submitted}), "test", prior_workflow_yaml=prior_yaml
        )

    assert admission.reject is None
    block = yaml.safe_load(admission.workflow_yaml)["workflow_definition"]["blocks"][0]
    assert {key: block[key] for key in ("engine", "engine_pinned") if block.get(key)} == expected


@pytest.mark.asyncio
async def test_code_only_post_hook_scrubs_all_policy_table_entries(code_only_ctx: MagicMock) -> None:
    result = {
        "ok": True,
        "data": {
            "block_types": dict.fromkeys(
                ("navigation", "code", "conditional", "task", "task_v2", "login", "file_download", "file_upload"),
                "...",
            ),
            "count": 8,
        },
    }

    out = await _get_block_schema_post_hook(result, raw={}, ctx=code_only_ctx)

    assert set(out["data"]["block_types"]) == {"code", "conditional"}
    assert out["data"]["count"] == 2


@pytest.mark.asyncio
async def test_unified_validate_block_pre_hook_admits_a_pinned_agent_block_and_rejects_task_v2(
    ctx: MagicMock,
) -> None:
    pinned = '{"block_type": "task", "label": "x", "engine": "skyvern-3.0"}'
    assert await _validate_block_pre_hook({"block_json": pinned}, ctx) is None

    assert await _validate_block_pre_hook({"block_json": '{"block_type": "task", "label": "x"}'}, ctx) is None

    foreign = await _validate_block_pre_hook(
        {"block_json": '{"block_type": "task", "label": "x", "engine": "skyvern-1.0"}'}, ctx
    )
    assert foreign is not None
    assert "skyvern-3.0" in foreign["error"]

    legacy = await _validate_block_pre_hook({"block_json": '{"block_type": "task_v2", "label": "x"}'}, ctx)
    assert legacy is not None
    assert "may not author" in legacy["error"]


@pytest.mark.parametrize("block_type", _CODE_ONLY_UNAVAILABLE + (" LOGIN ", "BROWSER_TASK"))
@pytest.mark.asyncio
async def test_code_only_validate_block_pre_hook_rejects_unavailable_types(
    block_type: str, code_only_ctx: MagicMock
) -> None:
    result = await _validate_block_pre_hook(
        {"block_json": f'{{"block_type": "{block_type}", "label": "candidate"}}'},
        code_only_ctx,
    )

    assert result is not None
    assert result["ok"] is False
    assert "may not author" in result["error"]


@pytest.mark.parametrize("block_json", ["not json", "[]", '{"label": "missing_type"}'])
@pytest.mark.asyncio
async def test_code_only_validate_block_pre_hook_leaves_shape_errors_to_validator(
    block_json: str, code_only_ctx: MagicMock
) -> None:
    result = await _validate_block_pre_hook({"block_json": block_json}, code_only_ctx)

    assert result is None


_NAV_BLOCK = (
    '{"block_type": "navigation", "label": "x", "url": "https://e.com", '
    '"navigation_goal": "g", "engine": "skyvern-3.0"}'
)


@pytest.mark.asyncio
async def test_validate_block_pre_hook_serializes_dict_alias_value(ctx: MagicMock) -> None:
    block = {
        "block_type": "navigation",
        "label": "x",
        "url": "https://e.com",
        "navigation_goal": "g",
        "engine": "skyvern-3.0",
    }
    params: dict = {"block": block}

    result = await _validate_block_pre_hook(params, ctx)

    assert result is None
    assert json.loads(params["block_json"]) == block
    assert "block" not in params


@pytest.mark.asyncio
async def test_validate_block_pre_hook_strips_stray_alias_without_clobbering_block_json(ctx: MagicMock) -> None:
    params = {"block_json": _NAV_BLOCK, "block": '{"block_type": "extraction", "label": "y", "engine": "skyvern-3.0"}'}

    result = await _validate_block_pre_hook(params, ctx)

    assert result is None
    assert params["block_json"] == _NAV_BLOCK
    assert "block" not in params


@pytest.mark.asyncio
async def test_validate_block_pre_hook_alias_allows_helper_under_code_only(code_only_ctx: MagicMock) -> None:
    params = {"block": '{"block_type": "conditional", "label": "x"}'}

    result = await _validate_block_pre_hook(params, code_only_ctx)

    assert result is None
    assert params["block_json"] == '{"block_type": "conditional", "label": "x"}'


# ---------- Post-emission: YAML-level detector ----------


# ---------- Flat shapes ----------


@pytest.mark.asyncio
async def test_update_workflow_preserves_legacy_task_block_under_unchanged_label() -> None:
    """Copilot edit of a legacy workflow that already carries a ``task`` block
    must not fail the reject. The helper sees the task label in prior YAML
    and treats its re-emission as legacy preservation, not a new addition."""
    prior = _yaml({"block_type": "task", "label": "legacy_task", "navigation_goal": "old"})
    # New YAML preserves the legacy task block AND adds an allowed-type block.
    submitted = _yaml(
        {"block_type": "task", "label": "legacy_task", "navigation_goal": "old"},
        {"block_type": "navigation", "label": "new_nav", "navigation_goal": "new", "engine": "skyvern-3.0"},
    )
    ctx = _ctx(prior_yaml=prior)

    fake_workflow = MagicMock()
    fake_workflow.title = "t"
    fake_workflow.description = "d"
    fake_workflow.workflow_definition = MagicMock()
    fake_workflow.proxy_location = None
    fake_workflow.webhook_callback_url = None
    fake_workflow.persist_browser_session = False
    fake_workflow.model = None
    fake_workflow.max_screenshot_scrolls = None
    fake_workflow.extra_http_headers = None
    fake_workflow.run_with = None
    fake_workflow.ai_fallback = None
    fake_workflow.cache_key = None
    fake_workflow.run_sequentially = None
    fake_workflow.sequential_key = None

    with (
        patch("skyvern.forge.sdk.ember.tools.workflow_update._process_workflow_yaml", return_value=fake_workflow),
        patch("skyvern.forge.sdk.ember.tools.workflow_update._record_workflow_proxy_location_span") as mock_proxy_span,
        patch("skyvern.forge.sdk.ember.tools.workflow_update.app") as mock_app,
    ):
        mock_app.WORKFLOW_SERVICE.get_workflow = AsyncMock(return_value=None)
        mock_app.WORKFLOW_SERVICE.update_workflow_definition = AsyncMock()
        result = await _update_workflow({"workflow_yaml": submitted}, ctx)

    assert result["ok"] is True
    mock_proxy_span.assert_called_once_with(submitted, fake_workflow)
    # The new YAML was accepted and assigned to ctx as the current workflow state.
    assert ctx.workflow_yaml == submitted


@pytest.mark.asyncio
async def test_update_workflow_allows_all_allowed_block_types() -> None:
    """Baseline success path: only allowed block types, no prior — passes through."""
    submitted = _yaml(
        {"block_type": "navigation", "label": "n", "navigation_goal": "x", "engine": "skyvern-3.0"},
        {"block_type": "validation", "label": "v", "complete_criterion": "c", "engine": "skyvern-3.0"},
    )
    ctx = _ctx(prior_yaml=None)

    fake_workflow = MagicMock()
    for attr in (
        "title",
        "description",
        "workflow_definition",
        "proxy_location",
        "webhook_callback_url",
        "persist_browser_session",
        "model",
        "max_screenshot_scrolls",
        "extra_http_headers",
        "run_with",
        "ai_fallback",
        "cache_key",
        "run_sequentially",
        "sequential_key",
    ):
        setattr(fake_workflow, attr, None)

    with (
        patch("skyvern.forge.sdk.ember.tools.workflow_update._process_workflow_yaml", return_value=fake_workflow),
        patch("skyvern.forge.sdk.ember.tools.workflow_update.app") as mock_app,
    ):
        mock_app.WORKFLOW_SERVICE.get_workflow = AsyncMock(return_value=None)
        mock_app.WORKFLOW_SERVICE.update_workflow_definition = AsyncMock()
        result = await _update_workflow({"workflow_yaml": submitted}, ctx)

    assert result["ok"] is True


# ---------- Cross-layer sync guard ----------


# ---------- Diff-aware authoring validator ----------


_LEGACY_AGENT_WORKFLOW = _yaml(
    {"block_type": "navigation", "label": "legacy_nav", "navigation_goal": "old", "engine": "skyvern-1.0"},
    {"block_type": "extraction", "label": "legacy_extract", "data_extraction_goal": "old", "engine": "skyvern-1.0"},
)


def _accepted(capability: object, submitted: str, prior: str | None) -> object:
    ctx = _ctx(prior_yaml=prior)
    ctx.authoring_capability = capability
    return reject_authoring_violations(ctx, submitted, "test")


@pytest.mark.parametrize("note_field", ["notes", "trailing_notes"])
def test_renaming_a_legacy_block_while_adding_notes_is_refused(note_field: str) -> None:
    prior = _yaml(
        {**_GOAL, "engine": "skyvern-1.0"},
        {"block_type": "extraction", "label": "legacy_extract", "data_extraction_goal": "old", "engine": "skyvern-1.0"},
    )
    submitted = _yaml(
        {**_GOAL, "label": "sign_in_step", "engine": "skyvern-1.0", note_field: "New runtime instruction."},
        {"block_type": "extraction", "label": "legacy_extract", "data_extraction_goal": "old", "engine": "skyvern-1.0"},
    )

    validation = _accepted(CODE_BLOCKS_ONLY, submitted, prior)

    assert validation.reject is not None
    assert "sign_in_step" in validation.reject.error


def test_replacing_a_legacy_block_with_an_unrelated_one_of_the_same_type_is_not_a_rename() -> None:
    """Rename detection may only match on the block's content. Type and engine alone would let a
    rewrite delete legacy block A and add unrelated block B of the same type without the engine pin."""
    submitted = _yaml(
        {"block_type": "navigation", "label": "search_orders", "navigation_goal": "new", "engine": "skyvern-1.0"},
        {"block_type": "extraction", "label": "legacy_extract", "data_extraction_goal": "old", "engine": "skyvern-1.0"},
    )

    validation = _accepted(AGENT_BLOCKS_ONLY, submitted, _LEGACY_AGENT_WORKFLOW)

    assert validation.reject is not None
    assert "search_orders" in validation.reject.error
    assert "skyvern-3.0" in validation.reject.error


def test_rewriting_a_legacy_code_block_is_refused_without_code_access() -> None:
    """Grandfathering carries an untouched code block past a capability that bans it; it does not
    license writing new code into one. An anchored code edit touches no field the pin reads."""
    prior = _yaml({"block_type": "code", "label": "scrape", "code": "return {'a': 1}", "prompt": "Read a"})
    submitted = _yaml({"block_type": "code", "label": "scrape", "code": "return {'b': 2}", "prompt": "Read a"})

    validation = _accepted(AGENT_BLOCKS_ONLY, submitted, prior)

    assert validation.reject is not None
    assert "scrape" in validation.reject.error


@pytest.mark.parametrize("note_field", ["notes", "trailing_notes"])
def test_editing_only_notes_on_a_grandfathered_banned_block_is_refused(note_field: str) -> None:
    prior = _yaml({**_GOAL, "engine": "skyvern-1.0"})
    submitted = _yaml({**_GOAL, "engine": "skyvern-1.0", note_field: "New runtime instruction."})

    validation = _accepted(CODE_BLOCKS_ONLY, submitted, prior)

    assert validation.reject is not None
    assert "navigate" in validation.reject.error


def test_rewriting_an_agent_block_goal_is_refused_when_only_code_may_be_authored() -> None:
    prior = _yaml({"block_type": "navigation", "label": "step", "navigation_goal": "old", "engine": "skyvern-3.0"})
    submitted = _yaml({"block_type": "navigation", "label": "step", "navigation_goal": "new", "engine": "skyvern-3.0"})

    validation = _accepted(CODE_BLOCKS_ONLY, submitted, prior)

    assert validation.reject is not None


def _engines_by_label(workflow_yaml: str) -> dict[str, object]:
    blocks = yaml.safe_load(workflow_yaml)["workflow_definition"]["blocks"]
    flat: list[dict] = []
    for block in blocks:
        flat.append(block)
        flat.extend(block.get("loop_blocks") or [])
    return {block["label"]: block.get("engine") for block in flat}


def test_an_agent_block_that_names_no_engine_is_pinned_to_v3_at_the_write_seam() -> None:
    """Copilot-authored agent blocks only ever run on skyvern-3.0, so an omitted engine is filled in
    rather than refused: a refusal here only ever produced a resubmission with the same pin."""
    submitted = _yaml(
        {"block_type": "navigation", "label": "navigate", "navigation_goal": "Go"},
        {
            "block_type": "for_loop",
            "label": "loop",
            "loop_over_parameter_key": "items",
            "loop_blocks": [{"block_type": "extraction", "label": "nested", "data_extraction_goal": "Get"}],
        },
    )

    validation = _accepted(ALL_BLOCK_FAMILIES, submitted, None)

    assert validation.reject is None
    assert _engines_by_label(validation.workflow_yaml) == {
        "navigate": "skyvern-3.0",
        "loop": None,
        "nested": "skyvern-3.0",
    }


def test_an_untouched_engine_less_legacy_block_is_not_pinned() -> None:
    """Filling the engine on a block the turn never touched is the unasked engine migration the
    differ exists to prevent."""
    prior = _yaml({"block_type": "navigation", "label": "legacy_nav", "navigation_goal": "old"})
    submitted = _yaml(
        {"block_type": "navigation", "label": "legacy_nav", "navigation_goal": "old"},
        {"block_type": "extraction", "label": "new_extract", "data_extraction_goal": "Get"},
    )

    validation = _accepted(ALL_BLOCK_FAMILIES, submitted, prior)

    assert validation.reject is None
    assert _engines_by_label(validation.workflow_yaml) == {"legacy_nav": None, "new_extract": "skyvern-3.0"}
    assert validation.legacy_engine_blocks == ("legacy_nav",)


def test_a_legacy_engine_a_whole_document_write_omits_is_restored_not_upgraded() -> None:
    """Leaving the field out is how a whole-document write carries a block it did not touch. Reading
    that as a migration request moves a block the user never asked about onto another engine."""
    prior = _yaml(
        {"block_type": "navigation", "label": "legacy_nav", "navigation_goal": "old", "engine": "skyvern-1.0"}
    )
    submitted = _yaml(
        {"block_type": "navigation", "label": "legacy_nav", "navigation_goal": "old"},
        {"block_type": "extraction", "label": "new_extract", "data_extraction_goal": "Get"},
    )

    validation = _accepted(ALL_BLOCK_FAMILIES, submitted, prior)

    assert validation.reject is None
    assert _engines_by_label(validation.workflow_yaml) == {
        "legacy_nav": "skyvern-1.0",
        "new_extract": "skyvern-3.0",
    }


def test_a_nested_prompt_criteria_conditional_is_rejected() -> None:
    submitted = _yaml(
        {
            "block_type": "for_loop",
            "label": "loop",
            "loop_over_parameter_key": "items",
            "loop_blocks": [
                {
                    "block_type": "conditional",
                    "label": "branch",
                    "branch_conditions": [{"criteria": {"criteria_type": "prompt"}}],
                }
            ],
        }
    )

    validation = _accepted(ALL_BLOCK_FAMILIES, submitted, None)

    assert validation.reject is not None
    assert "branch" in validation.reject.error


def test_agent_step_neighbours_in_a_loop_body_keep_the_merge_an_empty_branch_cannot_loop_back_from() -> None:
    final = _yaml(
        {
            "block_type": "for_loop",
            "label": "each_item",
            "loop_over_parameter_key": "items",
            "loop_blocks": [
                {
                    "block_type": "conditional",
                    "label": "route",
                    "next_block_label": "submit",
                    "branch_conditions": [
                        {"criteria": {"expression": "{{ true }}"}, "next_block_label": "prepare"},
                        {"is_default": True, "next_block_label": "submit"},
                    ],
                },
                {"block_type": "agent_step", "label": "prepare", "prompt": "p", "data_schema": {}},
                {"block_type": "code", "label": "submit", "next_block_label": "settle", "code": "return {}"},
                {
                    "block_type": "conditional",
                    "label": "settle",
                    "next_block_label": "prepare",
                    "branch_conditions": [
                        {"criteria": {"expression": "{{ true }}"}, "next_block_label": None},
                        {"is_default": True, "next_block_label": None},
                    ],
                },
            ],
        },
    )

    assert authoring_turn_summary(None, final)["agent_step_blocks"] == {
        "prepare": {"before": ["conditional"], "after": ["code"]},
    }


def test_repeated_same_family_rewrites_after_failed_tests_are_counted() -> None:
    """Under-switching is a block rewritten in its own family after each failed test; the type never
    changes, so only a count of those rewrites makes it visible."""
    ctx = _ctx(prior_yaml=None)
    ctx.authored_block_families = {}
    ctx.recorded_build_test_outcome_history = []
    first = _yaml({"block_type": "code", "label": "read_balance", "code": "return {'a': 1}"})
    reject_authoring_violations(ctx, first, "test")
    prior = first
    for attempt in range(2):
        ctx.recorded_build_test_outcome_history.append(
            {"verdict": "repairable_failure", "block_labels": ["read_balance"]}
        )
        rewrite = _yaml({"block_type": "code", "label": "read_balance", "code": f"return {{'b': {attempt}}}"})
        reject_authoring_violations(ctx, rewrite, "test", prior_workflow_yaml=prior)
        prior = rewrite

    summary = authoring_turn_summary(None, prior, authored_block_families=ctx.authored_block_families)

    assert summary["same_family_rewrites_after_failed_test"] == {"read_balance": 2}
    assert summary["mid_turn_family_switches"] == {}


def test_a_block_that_changes_family_between_writes_in_one_turn_is_recorded_with_whether_a_test_failed_first() -> None:
    """Start-versus-end diffing cannot see a block introduced as code, failed, and rewritten as an
    agent block in the same turn; the persist seam records the family on every accepted write."""
    ctx = _ctx(prior_yaml=None)
    ctx.authored_block_families = {}
    ctx.recorded_build_test_outcome_history = []
    first = _yaml({"block_type": "code", "label": "read_balance", "code": "return {}"})
    reject_authoring_violations(ctx, first, "test")
    ctx.recorded_build_test_outcome_history.append({"verdict": "repairable_failure", "block_labels": ["read_balance"]})
    second = _yaml({"block_type": "extraction", "label": "read_balance", "data_extraction_goal": "balance"})
    reject_authoring_violations(ctx, second, "test", prior_workflow_yaml=first)
    third = _yaml(
        {"block_type": "extraction", "label": "read_balance", "data_extraction_goal": "balance"},
        {"block_type": "code", "label": "total", "code": "return {}"},
    )
    reject_authoring_violations(ctx, third, "test", prior_workflow_yaml=second)

    summary = authoring_turn_summary(None, third, authored_block_families=ctx.authored_block_families)

    assert summary["mid_turn_family_switches"] == {"read_balance": "code->extraction"}
    assert summary["switches_after_failed_test"] == ["read_balance"]
    assert summary["introduced_agent_blocks"] == {"read_balance": "extraction"}


# ---------- Rendered tool surface ----------


def test_agent_blocks_only_keeps_direct_browser_scouting_without_the_code_tool() -> None:
    names = {
        tool.name
        for tool in ember_native_tools(
            supports_question_tool=True,
            browser_code_available=False,
            authoring_capability=AGENT_BLOCKS_ONLY,
            run_tools_available=True,
        )
    }

    assert "run_browser_code" not in names
    assert {"inspect_page_for_composition", "inspect_locator_matches"} <= names


@pytest.mark.parametrize("capability", [ALL_BLOCK_FAMILIES, AGENT_BLOCKS_ONLY, CODE_BLOCKS_ONLY])
@pytest.mark.asyncio
async def test_every_authoring_surface_agrees_with_the_two_booleans(capability: AuthoringCapability) -> None:
    ctx = _ctx()
    ctx.authoring_capability = capability

    code_schema = await _get_block_schema_pre_hook({"block_type": "code"}, ctx)
    task_schema = await _get_block_schema_pre_hook({"block_type": "task"}, ctx)
    code_validate = await _validate_block_pre_hook(
        {"block_json": '{"block_type": "code", "label": "c", "code": "return {}"}'}, ctx
    )
    code_write = reject_authoring_violations(
        ctx, _yaml({"block_type": "code", "label": "c", "code": "return {}"}), "test"
    )

    assert ("code" not in _banned_block_types_for_capability(capability)) is capability.code_blocks
    assert (code_schema is None) is capability.code_blocks
    assert (code_validate is None) is capability.code_blocks
    assert (code_write.reject is None) is capability.code_blocks
    assert (task_schema["ok"] is True) is capability.agent_blocks
    if code_write.reject is not None:
        assert "`skyvern-3.0`" in code_write.reject.error


def test_banned_sets_shrink_as_families_are_added() -> None:
    assert _banned_block_types_for_capability(ALL_BLOCK_FAMILIES) == {"task_v2", "agent_step", "computer_use"}
    assert _banned_block_types_for_capability(_AGENT_STEP_GRANTED) == {"task_v2", "computer_use"}
    assert _banned_block_types_for_capability(replace(_AGENT_STEP_GRANTED, desktop_machines=True)) == {"task_v2"}
    assert "code" in _banned_block_types_for_capability(AGENT_BLOCKS_ONLY)
    assert "code" not in _banned_block_types_for_capability(CODE_BLOCKS_ONLY)
    assert _AGENT_FAMILY_BLOCK_TYPES <= _banned_block_types_for_capability(CODE_BLOCKS_ONLY)


# ---------- Code authoring is granted, never assumed ----------


def test_an_unstated_policy_authors_no_code_at_every_resolution_site() -> None:
    assert authoring_capability_from_policy(None) == AGENT_BLOCKS_ONLY
    assert _normalized_authoring_capability(None) == AGENT_BLOCKS_ONLY
    assert _ember_authoring_capability(None) == AGENT_BLOCKS_ONLY
    assert _ember_authoring_capability(SimpleNamespace()) == AGENT_BLOCKS_ONLY
    assert EmberConfig().authoring_capability == AGENT_BLOCKS_ONLY
    assert (
        AgentContext(
            organization_id="o_test",
            workflow_id="w_test",
            workflow_permanent_id="wpid_test",
            workflow_yaml="",
            browser_session_id=None,
            stream=None,  # type: ignore[arg-type]
        ).authoring_capability
        == AGENT_BLOCKS_ONLY
    )


def test_a_default_context_rejects_a_code_block_naming_the_agent_alternative() -> None:
    ctx = AgentContext(
        organization_id="o_test",
        workflow_id="w_test",
        workflow_permanent_id="wpid_test",
        workflow_yaml="",
        browser_session_id=None,
        stream=None,  # type: ignore[arg-type]
    )

    validation = reject_authoring_violations(
        ctx, _yaml({"block_type": "code", "label": "step", "code": "return {}"}), "test"
    )

    assert validation.reject is not None
    assert "`skyvern-3.0`" in validation.reject.error


def test_a_carrier_holding_a_non_policy_value_authors_no_code() -> None:
    assert _ember_authoring_capability(SimpleNamespace(block_authoring_policy=object())) == AGENT_BLOCKS_ONLY
    assert _ember_authoring_capability(MagicMock(spec=AgentContext)) == AGENT_BLOCKS_ONLY


def test_a_policy_string_nobody_recognises_authors_no_code() -> None:
    for unrecognised in ("", "standrad", "code_only", "CODE_ONLY_BROWSER"):
        assert authoring_capability_from_policy(unrecognised) == AGENT_BLOCKS_ONLY
        assert _ember_authoring_capability(SimpleNamespace(block_authoring_policy=unrecognised)) == AGENT_BLOCKS_ONLY


_AGENT_STEP_GRANTED = replace(ALL_BLOCK_FAMILIES, agent_step=True)
_AGENT_STEP_THEN_BRANCH = _yaml(
    {
        "block_type": "agent_step",
        "label": "check_page",
        "prompt": "Open https://example.com and answer yes if it says Example Domain, otherwise no.",
        "tools": ["browser_task", "page_extract"],
    },
    {
        "block_type": "conditional",
        "label": "branch_on_answer",
        "branch_conditions": [
            {
                "criteria": {
                    "criteria_type": "jinja2_template",
                    "expression": "{{ check_page_output.answer == 'yes' }}",
                },
                "next_block_label": None,
            },
            {"is_default": True, "next_block_label": None},
        ],
    },
)


async def _update_with_stubbed_save(submitted: str, ctx: MagicMock) -> dict:
    fake_workflow = MagicMock()
    for attr in (
        "title",
        "description",
        "workflow_definition",
        "proxy_location",
        "webhook_callback_url",
        "persist_browser_session",
        "model",
        "max_screenshot_scrolls",
        "extra_http_headers",
        "run_with",
        "ai_fallback",
        "cache_key",
        "run_sequentially",
        "sequential_key",
    ):
        setattr(fake_workflow, attr, None)
    with (
        patch("skyvern.forge.sdk.ember.tools.workflow_update._process_workflow_yaml", return_value=fake_workflow),
        patch("skyvern.forge.sdk.ember.tools.workflow_update.app") as mock_app,
    ):
        mock_app.WORKFLOW_SERVICE.get_workflow = AsyncMock(return_value=None)
        mock_app.WORKFLOW_SERVICE.update_workflow_definition = AsyncMock()
        return await _update_workflow({"workflow_yaml": submitted}, ctx)


@pytest.mark.parametrize(
    ("capability", "authorable"),
    [
        (_AGENT_STEP_GRANTED, True),
        (replace(AGENT_BLOCKS_ONLY, agent_step=True), True),
        (ALL_BLOCK_FAMILIES, False),
        (AGENT_BLOCKS_ONLY, False),
        (replace(CODE_BLOCKS_ONLY, agent_step=True), False),
    ],
)
@pytest.mark.asyncio
async def test_agent_step_is_served_listed_and_saved_only_with_the_org_grant_and_agent_blocks(
    capability: AuthoringCapability, authorable: bool
) -> None:
    ctx = _ctx()
    ctx.authoring_capability = capability

    schema = await _get_block_schema_pre_hook({"block_type": "agent_step"}, ctx)
    listing = await _get_block_schema_post_hook(
        {"ok": True, "data": {"block_types": {"navigation": "Take actions on a page"}, "count": 1}}, raw={}, ctx=ctx
    )
    write = await _update_with_stubbed_save(_AGENT_STEP_THEN_BRANCH, ctx)
    schema_tool_note = _build_skyvern_mcp_overlays(capability)["get_block_schema"].description_suffix

    assert schema is not None
    assert schema["ok"] is authorable
    assert ("agent_step" in listing["data"]["block_types"]) is authorable
    assert (AGENT_STEP_BLOCK_SUMMARY in schema_tool_note) is authorable
    assert write["ok"] is authorable
    if authorable:
        assert schema["data"]["summary"] == AGENT_STEP_BLOCK_SUMMARY
        fields = schema["data"]["schema"]["properties"]
        assert all(
            fields[name].get("description")
            for name in ("prompt", "data_schema", "max_turns", "parameter_keys", "tools")
        )
        step_tools = schema["data"]["tools_the_step_can_call"]
        assert {"browser_task", "web_search", "file_download", "http_request", "finish", "fail"} <= set(step_tools)
        assert "run_block" not in step_tools
        account_arguments = schema["data"]["connected_account_arguments"]
        assert account_arguments["google_sheets__write_rows"] == ["connection_id"]
        assert "login" not in account_arguments
        assert ctx.workflow_yaml == _AGENT_STEP_THEN_BRANCH
    else:
        assert "check_page (agent_step, block_type_unavailable)" in write["error"]
        for refusal in (schema["error"], write["error"]):
            assert "not enabled for this organization" in refusal
            assert "`conditional`" in refusal


@pytest.mark.asyncio
async def test_the_agent_step_grant_survives_from_the_request_config_to_the_turn_context(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "EMBER_CODE_BLOCK_MODE", True)
    agent_function = AgentFunction()
    monkeypatch.setattr(agent_function, "has_code_block_access", AsyncMock(return_value=True))
    monkeypatch.setattr(agent_function, "agent_step_enabled", AsyncMock(return_value=True))

    config = await agent_function.get_ember_config_for_request("o_test")
    assert config is not None
    ctx = make_ember_ctx(
        block_authoring_policy=config.block_authoring_policy,
        agent_step_available=config.agent_step_available,
        ember_config=config,
    )
    ctx.authoring_capability = ctx.authoring_capability

    assert config.authoring_capability == _AGENT_STEP_GRANTED
    assert ctx.authoring_capability == _AGENT_STEP_GRANTED
    assert _ember_authoring_capability(ctx) == _AGENT_STEP_GRANTED


@pytest.mark.parametrize("hook", [None, AsyncMock(side_effect=RuntimeError("flag provider down"))])
@pytest.mark.asyncio
async def test_agent_step_stays_unavailable_without_a_grant_or_when_the_lookup_fails(
    monkeypatch: pytest.MonkeyPatch, hook: AsyncMock | None
) -> None:
    agent_function = AgentFunction()
    if hook is not None:
        monkeypatch.setattr(agent_function, "agent_step_enabled", hook)

    config = await agent_function.get_ember_config_for_request("o_test", code_block_mode=False)

    assert config is not None
    assert config.authoring_capability == AGENT_BLOCKS_ONLY


def test_ember_normalization_keeps_an_agent_steps_tools() -> None:
    workflow = yaml.safe_load(_AGENT_STEP_THEN_BRANCH)
    workflow["workflow_definition"]["parameters"] = []

    request = _normalize_ember_yaml(yaml.safe_dump(workflow))

    assert request.workflow_definition.blocks[0].tools == ["browser_task", "page_extract"]

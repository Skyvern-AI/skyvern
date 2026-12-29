"""Persistence custody tests for model-authored Workflow Copilot code blocks.

The accepted path is lossless: deterministic code synthesis, selector substitution, metadata
scaffolding, and output-envelope insertion are not persistence responsibilities. Existing hard
safety checks may reject a submission, including one that newly writes a recorded secret value.
"""

from __future__ import annotations

import asyncio
import json
import textwrap
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn
from unittest.mock import AsyncMock

import pytest
from agents import FunctionTool

from skyvern.forge import app
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.sdk.db.exceptions import EmberProposalConflictError
from skyvern.forge.sdk.ember import tools as tools_module
from skyvern.forge.sdk.ember.agent_context import CredentialOriginRecovery, CredentialOriginRecoveryState
from skyvern.forge.sdk.ember.browser_code_contract import ExecutedBrowserCodeSourceResolution
from skyvern.forge.sdk.ember.code_block_preflight import CodeBlockScanFinding
from skyvern.forge.sdk.ember.config import BlockAuthoringPolicy
from skyvern.forge.sdk.ember.context import EmberContext
from skyvern.forge.sdk.ember.output_utils import sanitize_block_label_for_display
from skyvern.forge.sdk.ember.request_policy import (
    CompletionCriterion,
    RequestPolicy,
)
from skyvern.forge.sdk.ember.secret_scrub import register_secret_field_value, register_secret_scrub_value
from skyvern.forge.sdk.ember.tools import workflow_update as workflow_update_module
from skyvern.forge.sdk.ember.tools.guardrails import _authority_tool_error
from skyvern.forge.sdk.ember.tools.workflow_update import (
    READINESS_WAIT_ADVISORY_REASON_CODE,
    WRAPPER_SCOPE_ADVISORY_REASON_CODE,
    CodeArtifactCompletionCriterion,
    _accepted_code_delta,
    _advisory_labels_by_diagnostic,
    _author_time_findings,
    _changed_code_blocks,
    _update_workflow,
    carry_author_time_findings,
    record_edited_block_labels,
)
from skyvern.forge.sdk.ember.workflow_credential_utils import parse_workflow_yaml, workflow_blocks
from skyvern.forge.sdk.ember.workflow_yaml import (
    apply_block_edit,
    delete_block_from_workflow,
)
from skyvern.forge.sdk.schemas.ember import EMBER_PROPOSAL_CODE_ARTIFACT_METADATA_KEY, EMBER_PROPOSAL_YAML_KEY
from skyvern.utils.secret_scrub import REDACTED_SECRET_PLACEHOLDER, encoded_secret_variants
from skyvern.utils.yaml_loader import dump_workflow_yaml, safe_load_no_dates
from tests.unit._ember_workflow_fakes import fake_workflow


def _yaml(body: str) -> str:
    return textwrap.dedent(body).strip() + "\n"


def _ctx(
    workflow_yaml: str = "", *, policy: BlockAuthoringPolicy = BlockAuthoringPolicy.CODE_ONLY_BROWSER
) -> EmberContext:
    ctx = EmberContext(
        organization_id="o",
        workflow_id="w",
        workflow_permanent_id="wp",
        workflow_yaml=workflow_yaml,
        browser_session_id=None,
        stream=None,
    )
    ctx.block_authoring_policy = policy
    ctx.request_policy = RequestPolicy(allow_update_workflow=True, allow_run_blocks=False)
    return ctx


def _code_yaml(
    code: str,
    *,
    label: str = "submit_search",
    prompt: str | None = "The page shows the result.",
    user_owned_goal: bool | None = None,
    goal_needs_regeneration: bool | None = None,
) -> str:
    indented = "\n".join(f"          {line}" for line in textwrap.dedent(code).strip().splitlines())
    prompt_line = f"    prompt: {json.dumps(prompt, ensure_ascii=False)}\n" if prompt is not None else ""
    owned_lines = ""
    if user_owned_goal is not None:
        owned_lines += f"    user_owned_goal: {str(user_owned_goal).lower()}\n"
    if goal_needs_regeneration is not None:
        owned_lines += f"    goal_needs_regeneration: {str(goal_needs_regeneration).lower()}\n"
    return (
        "title: Search\n"
        "workflow_definition:\n"
        "  blocks:\n"
        "  - block_type: code\n"
        f"    label: {label}\n"
        f"{prompt_line}"
        f"{owned_lines}"
        "    waits_for_page: true\n"
        "    code: |\n"
        f"{indented}\n"
    )


def _single_code(workflow_yaml: str) -> str:
    parsed = parse_workflow_yaml(workflow_yaml)
    assert isinstance(parsed, dict)
    blocks = [block for block in workflow_blocks(parsed) if block.get("block_type") == "code"]
    assert len(blocks) == 1
    return str(blocks[0]["code"])


def test_code_artifact_criterion_preserves_registered_download_declaration() -> None:
    criterion = CodeArtifactCompletionCriterion.model_validate(
        {
            "id": "deliver_statement",
            "text": "The requested statement is delivered as a registered file.",
            "deliverable_kind": "registered_download",
        }
    )

    assert criterion.model_dump(mode="json", exclude_none=True)["deliverable_kind"] == "registered_download"


def _stub_successful_update(monkeypatch: pytest.MonkeyPatch, persisted: list[str] | None = None) -> None:
    async def _process(**kwargs: object) -> SimpleNamespace:
        if persisted is not None:
            persisted.append(str(kwargs["workflow_yaml"]))
        return fake_workflow(
            workflow_definition=SimpleNamespace(blocks=[SimpleNamespace(label="submit_search")]),
        )

    async def _prior(_ctx: EmberContext) -> None:
        return None

    monkeypatch.setattr(workflow_update_module, "_process_workflow_yaml", _process)
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", _prior)


@pytest.mark.asyncio
async def test_concurrent_writes_stash_their_diffs_under_their_own_call_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The originating call id must reach the stash as a parameter, not via shared context.

    The stash runs after the workflow is persisted, so when the id was read back off a field on
    ``CopilotContext`` a sibling authoring call could overwrite it in the awaits between — and the
    patch stashed under the wrong call, putting one write's code on another write's row. This
    drives two real ``_update_workflow`` calls whose persists interleave.
    """
    gate = asyncio.Event()
    first_entered = asyncio.Event()

    async def _process(**kwargs: object) -> SimpleNamespace:
        label = "alpha" if "alpha" in str(kwargs["workflow_yaml"]) else "beta"
        if label == "alpha":
            # Suspend the first write mid-persist so the second runs to completion inside it.
            first_entered.set()
            await gate.wait()
        return fake_workflow(
            workflow_definition=SimpleNamespace(blocks=[SimpleNamespace(label=label)]),
        )

    async def _prior(_ctx: EmberContext) -> None:
        return None

    monkeypatch.setattr(workflow_update_module, "_process_workflow_yaml", _process)
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", _prior)

    ctx = _ctx()

    async def write(call_id: str, label: str, code: str) -> None:
        await _update_workflow(
            {"workflow_yaml": _code_yaml(code, label=label), "code_artifact_metadata": []},
            ctx,
            originating_call_id=call_id,
        )

    alpha = asyncio.create_task(write("c1", "alpha", 'return {"output": {"a": 1}}'))
    await first_entered.wait()
    await write("c2", "beta", 'return {"output": {"b": 2}}')
    gate.set()
    await alpha

    assert [d["label"] for d in ctx.pending_code_write_diffs["c1"]] == ["alpha"]
    assert [d["label"] for d in ctx.pending_code_write_diffs["c2"]] == ["beta"]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["pending", "asked", "declined"])
async def test_origin_recovery_withdraws_neither_the_save_nor_the_run(
    monkeypatch: pytest.MonkeyPatch, state: CredentialOriginRecoveryState
) -> None:
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    ctx = _ctx()
    ctx.credential_origin_recovery = CredentialOriginRecovery("https://idp.example.test", state, "cred_service")
    submitted = _code_yaml('return {"output": {"ok": True}}')

    result = await _update_workflow({"workflow_yaml": submitted, "code_artifact_metadata": []}, ctx)

    assert result["ok"] is True
    assert persisted == [submitted]
    for tool_name in ("run_blocks_and_collect_debug", "edit_block_and_run", "update_and_run_blocks"):
        assert _authority_tool_error(ctx, tool_name) is None


@pytest.mark.asyncio
async def test_accept_path_persists_model_yaml_and_code_exactly(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    ctx = _ctx()
    submitted = _code_yaml(
        """
        await page.locator("body").wait_for(state="visible", timeout=45000)
        await page.get_by_role("button", name="Search", exact=True).click()
        result = (await page.get_by_role("status").inner_text()).strip()
        return {"output": {"result": result}}
        """
    )

    result = await _update_workflow(
        {"workflow_yaml": submitted, "code_artifact_metadata": []},
        ctx,
    )

    assert result["ok"] is True
    assert persisted == [submitted]
    assert ctx.workflow_yaml == submitted
    assert _single_code(ctx.workflow_yaml) == _single_code(submitted)
    assert result["data"]["stored_code"]["submit_search"] == _single_code(submitted)
    assert 'page.locator("body").wait_for(state="visible", timeout=45000)' in _single_code(ctx.workflow_yaml)
    assert [finding["reason_code"] for finding in result["data"]["findings"]] == ["code_block_readiness_wait_advisory"]
    assert "imposed_substitutions" not in result["data"]


@pytest.mark.asyncio
async def test_accept_path_preserves_model_authored_goal_prompt_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    authored_prompt = 'Open the result, then return its visible "Status" — unchanged.'
    submitted = _code_yaml(
        'return {"output": {"status": await page.get_by_role("status").inner_text()}}',
        prompt=authored_prompt,
    )
    ctx = _ctx()

    result = await _update_workflow(
        {"workflow_yaml": submitted, "code_artifact_metadata": []},
        ctx,
    )

    assert result["ok"] is True
    assert persisted == [submitted]
    assert persisted[0].encode() == submitted.encode()
    submitted_block = workflow_blocks(parse_workflow_yaml(submitted))[0]
    persisted_block = workflow_blocks(parse_workflow_yaml(persisted[0]))[0]
    assert submitted_block["prompt"] == authored_prompt
    assert persisted_block["prompt"] == authored_prompt


@pytest.mark.asyncio
async def test_accept_path_does_not_synthesize_an_omitted_goal_prompt(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    submitted = _code_yaml('return {"output": {"status": "complete"}}', prompt=None)
    assert "prompt:" not in submitted
    ctx = _ctx()

    result = await _update_workflow(
        {"workflow_yaml": submitted, "code_artifact_metadata": []},
        ctx,
    )

    assert result["ok"] is True
    assert persisted == [submitted]
    assert persisted[0].encode() == submitted.encode()
    submitted_block = workflow_blocks(parse_workflow_yaml(submitted))[0]
    persisted_block = workflow_blocks(parse_workflow_yaml(persisted[0]))[0]
    assert "prompt" not in submitted_block
    assert "prompt" not in persisted_block


_DATA_ONLY_WITHOUT_GOAL_YAML = (
    Path(__file__).parent / "ember" / "fixtures" / "data_only_code_block_without_goal.yaml"
).read_text()
_DATA_ONLY_DECLARED_GOAL = (
    "within_six_months, days_since_release and release_date describe whether the latest release is under six "
    "months old. Computed from find_release_output's release_date versus today."
)


@pytest.mark.asyncio
async def test_a_missing_goal_takes_the_declared_goal_from_a_rejected_row_but_a_user_owned_goal_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row = {
        "block_label": "check_recency",
        "declared_goal": _DATA_ONLY_DECLARED_GOAL,
        "completion_criteria": [{"id": "c1", "text": "Returns within_six_months boolean", "terminal": True}],
    }
    owned_definition = safe_load_no_dates(_DATA_ONLY_WITHOUT_GOAL_YAML)
    owned_block = next(block for block in workflow_blocks(owned_definition) if block.get("label") == "check_recency")
    owned_block.update(prompt="The person's own Goal.", user_owned_goal=True)

    saved_prompts: list[object] = []
    for prior_yaml in ("", dump_workflow_yaml(owned_definition)):
        persisted: list[str] = []
        _stub_successful_update(monkeypatch, persisted)
        ctx = _ctx(prior_yaml, policy=BlockAuthoringPolicy.STANDARD)
        ctx.agent_step_available = True

        result = await _update_workflow(
            {"workflow_yaml": _DATA_ONLY_WITHOUT_GOAL_YAML, "code_artifact_metadata": [row]},
            ctx,
        )

        assert result["ok"] is True
        assert "check_recency" not in (ctx.code_artifact_metadata or {})
        saved_block = next(
            block
            for block in workflow_blocks(parse_workflow_yaml(persisted[0]))
            if block.get("label") == "check_recency"
        )
        saved_prompts.append(saved_block.get("prompt"))

    assert saved_prompts == [_DATA_ONLY_DECLARED_GOAL, "The person's own Goal."]


def _user_owned_goal_yaml(*, prompt: str, code: str, needs_regeneration: bool) -> str:
    return _code_yaml(code, prompt=prompt, user_owned_goal=True, goal_needs_regeneration=needs_regeneration)


@pytest.mark.asyncio
async def test_accept_path_keeps_the_user_written_goal_in_the_staged_yaml(monkeypatch: pytest.MonkeyPatch) -> None:
    human_goal = "Download last month's invoice as a PDF"
    prior = _user_owned_goal_yaml(
        prompt=human_goal,
        code='return {"output": {"status": "pending"}}',
        needs_regeneration=True,
    )
    _stub_successful_update(monkeypatch)
    submitted = _code_yaml(_REBUILT_CODE, prompt="Check the order status")
    ctx = _ctx(prior)

    result = await _update_workflow(
        {"workflow_yaml": submitted, "code_artifact_metadata": [_rebuild_artifact_row()]},
        ctx,
    )

    assert result["ok"] is True
    staged_block = workflow_blocks(parse_workflow_yaml(ctx.staged_workflow_yaml))[0]
    assert staged_block["prompt"] == human_goal
    assert staged_block["code"].strip() == _REBUILT_CODE
    assert staged_block["user_owned_goal"] is True
    assert staged_block["goal_needs_regeneration"] is False
    assert result["data"]["stored_goal_kept"] == ["submit_search"]


_REBUILT_CODE = 'await page.get_by_role("link", name="Invoice").click()\nreturn {"records": [{"number": "123"}]}'


def _rebuild_artifact_row(label: str = "submit_search") -> dict[str, object]:
    return {
        "block_label": label,
        "artifact_id": f"code_artifact:{label}",
        "declared_goal": "The invoice PDF is downloaded.",
        "claimed_outcomes": [
            {
                "id": "claim:invoice",
                "scope": "outcome",
                "text": "The invoice number is read",
                "status": "observed_not_verified",
                "depends_on": ["dependency:page"],
                "covered_criteria": ["criterion:invoice"],
                "goal_value_paths": ["records[].number"],
                "observation_refs": ["obs1"],
            }
        ],
        "page_dependencies": [
            {"id": "dependency:page", "scope": "page", "status": "observed_not_verified", "observation_refs": ["obs1"]}
        ],
        "completion_criteria": [{"id": "criterion:invoice", "text": "The invoice is found", "level": "terminal"}],
        "terminal_verifier_expectations": [
            {
                "id": "expectation:invoice",
                "text": "The invoice number is returned",
                "criteria_ids": ["criterion:invoice"],
                "goal_value_paths": ["records[].number"],
            }
        ],
        "observation_refs": [
            {
                "observation_ref": "obs1",
                "dependency_id": "dependency:page",
                "status": "observed_not_verified",
                "source_tool": "scout_interaction",
            }
        ],
    }


@pytest.mark.asyncio
async def test_a_metadata_row_that_names_the_block_clears_the_rebuild_even_when_normalization_drops_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prior = _user_owned_goal_yaml(
        prompt="Download last month's invoice as a PDF",
        code='return {"output": {"status": "pending"}}',
        needs_regeneration=True,
    )
    _stub_successful_update(monkeypatch)
    submitted = _code_yaml('await page.get_by_role("link", name="Invoice").click()', prompt="Check the order status")
    ctx = _ctx(prior)
    bare_row = {"block_label": "submit_search", "declared_goal": "The invoice PDF is downloaded."}

    result = await _update_workflow(
        {"workflow_yaml": submitted, "code_artifact_metadata": [bare_row]},
        ctx,
    )

    assert result["ok"] is True
    assert "submit_search" not in (ctx.code_artifact_metadata or {})
    assert workflow_blocks(parse_workflow_yaml(ctx.staged_workflow_yaml))[0]["goal_needs_regeneration"] is False


@pytest.mark.asyncio
async def test_accept_path_leaves_the_rebuild_pending_when_no_artifact_claims_the_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    human_goal = "Download last month's invoice as a PDF"
    prior = _user_owned_goal_yaml(
        prompt=human_goal,
        code='return {"output": {"status": "pending"}}',
        needs_regeneration=True,
    )
    _stub_successful_update(monkeypatch)
    submitted = _code_yaml('await page.get_by_role("link", name="Invoice").click()', prompt="Check the order status")
    ctx = _ctx(prior)

    result = await _update_workflow(
        {"workflow_yaml": submitted, "code_artifact_metadata": []},
        ctx,
    )

    assert result["ok"] is True
    staged_block = workflow_blocks(parse_workflow_yaml(ctx.staged_workflow_yaml))[0]
    assert staged_block["prompt"] == human_goal
    assert staged_block["goal_needs_regeneration"] is True


@pytest.mark.asyncio
async def test_a_block_scoped_code_edit_clears_the_rebuild_without_an_artifact_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    human_goal = "Download last month's invoice as a PDF"
    prior = _user_owned_goal_yaml(
        prompt=human_goal,
        code='return {"output": {"status": "pending"}}',
        needs_regeneration=True,
    )
    _stub_successful_update(monkeypatch)
    submitted = _code_yaml('await page.get_by_role("link", name="Invoice").click()', prompt="Check the order status")
    ctx = _ctx(prior)

    result = await _update_workflow(
        {
            "workflow_yaml": submitted,
            "_preserve_code_block_associations": True,
            "_rebuilt_block_labels": ["submit_search"],
        },
        ctx,
    )

    assert result["ok"] is True
    staged_block = workflow_blocks(parse_workflow_yaml(ctx.staged_workflow_yaml))[0]
    assert staged_block["prompt"] == human_goal
    assert staged_block["goal_needs_regeneration"] is False


async def _edit_block(ctx: EmberContext, **edit: object) -> dict[str, object]:
    raw = await tools_module.edit_block_tool.on_invoke_tool(
        SimpleNamespace(context=ctx, tool_name="edit_block"),
        json.dumps({"label": "submit_search", **edit}),
    )
    return json.loads(raw)


def _staged_rebuild_flag(ctx: EmberContext) -> bool:
    return bool(workflow_blocks(parse_workflow_yaml(ctx.staged_workflow_yaml))[0]["goal_needs_regeneration"])


@pytest.mark.asyncio
async def test_edit_block_clears_the_rebuild_only_when_it_replaces_the_code(monkeypatch: pytest.MonkeyPatch) -> None:
    prior = _user_owned_goal_yaml(
        prompt="Download last month's invoice as a PDF",
        code='return {"output": {"status": "pending"}}',
        needs_regeneration=True,
    )
    _stub_successful_update(monkeypatch)
    monkeypatch.setattr(tools_module, "_get_prior_workflow_definition", AsyncMock(return_value=None))

    ctx = _ctx(prior)
    result = await _edit_block(ctx, fields={"continue_on_failure": True})
    assert result["ok"] is True, result
    assert _staged_rebuild_flag(ctx) is True

    ctx = _ctx(prior)
    result = await _edit_block(ctx, expected_code='"pending"', replacement_code='"done"')
    assert result["ok"] is True, result
    assert _staged_rebuild_flag(ctx) is False

    ctx = _ctx(prior)
    result = await _edit_block(ctx, fields={"code": 'return {"output": {"status": "done"}}'})
    assert result["ok"] is True, result
    assert _staged_rebuild_flag(ctx) is False


@pytest.mark.asyncio
async def test_a_block_edit_whose_publish_is_refused_names_no_block(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_successful_update(monkeypatch)
    monkeypatch.setattr(tools_module, "_get_prior_workflow_definition", AsyncMock(return_value=None))
    monkeypatch.setattr(
        workflow_update_module,
        "publish_workflow_candidate",
        AsyncMock(side_effect=EmberProposalConflictError("candidate changed", reason="token_changed")),
    )
    monkeypatch.setattr(workflow_update_module, "adopt_stored_workflow_candidate", AsyncMock(return_value="kept"))
    ctx = _ctx(_code_yaml('return {"status": "pending"}'))

    result = await _edit_block(ctx, expected_code='"pending"', replacement_code='"done"')

    assert result["ok"] is False
    assert ctx.edited_block_labels_this_turn == []


@pytest.mark.asyncio
async def test_a_stop_while_the_draft_is_announced_still_leaves_the_edit_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_successful_update(monkeypatch)
    monkeypatch.setattr(tools_module, "_get_prior_workflow_definition", AsyncMock(return_value=None))
    monkeypatch.setattr(workflow_update_module, "maybe_emit_design_end", AsyncMock(side_effect=asyncio.CancelledError))
    ctx = _ctx(_code_yaml('return {"status": "pending"}'))
    ctx.stream = SimpleNamespace()

    with pytest.raises(asyncio.CancelledError):
        await _edit_block(ctx, expected_code='"pending"', replacement_code='"done"')

    assert ctx.edited_block_labels_this_turn == ["submit_search"]


@pytest.mark.asyncio
async def test_a_recorded_block_label_never_carries_a_registered_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_successful_update(monkeypatch)
    monkeypatch.setattr(tools_module, "_get_prior_workflow_definition", AsyncMock(return_value=None))
    secret = "live-portal-password-9182"
    ctx = _ctx(_code_yaml('return {"status": "pending"}', label=f"login_{secret}"))
    register_secret_scrub_value(ctx, secret)

    raw = await tools_module.edit_block_tool.on_invoke_tool(
        SimpleNamespace(context=ctx, tool_name="edit_block"),
        json.dumps({"label": f"login_{secret}", "expected_code": '"pending"', "replacement_code": '"done"'}),
    )

    assert json.loads(raw)["ok"] is True
    assert ctx.edited_block_labels_this_turn == [
        sanitize_block_label_for_display(f"login_{REDACTED_SECRET_PLACEHOLDER}")
    ]


def _code_blocks_yaml(code_by_label: dict[str, str]) -> str:
    blocks = "".join(
        f"  - block_type: code\n    label: {label}\n    code: |\n      {code}\n"
        for label, code in code_by_label.items()
    )
    return f"title: Search\nworkflow_definition:\n  blocks:\n{blocks}"


_PENDING_CODE = 'return {"status": "pending"}'
_TWO_BLOCKS = _code_blocks_yaml({"open_page": 'return {"output": "opened"}', "submit_search": _PENDING_CODE})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("opening_yaml", "write", "expected_labels"),
    [
        (_code_yaml(_PENDING_CODE), {"expected_code": '"pending"', "replacement_code": '"pending"'}, []),
        (_TWO_BLOCKS, {"expected_code": '"pending"', "replacement_code": '"done"'}, ["submit_search"]),
        (_code_yaml(_PENDING_CODE), _code_yaml(_PENDING_CODE), []),
        (
            _code_yaml(_PENDING_CODE),
            _code_yaml(_PENDING_CODE, prompt="The page shows the saved row."),
            ["submit_search"],
        ),
        (
            _code_blocks_yaml(
                {
                    "open_page": 'return {"output": "opened"}',
                    "fill_and_save": 'return {"output": "pending"}',
                    "old_export": 'return {"output": "csv"}',
                }
            ),
            _code_blocks_yaml(
                {"open_page": 'return {"output": "opened"}', "fill_and_save": 'return {"output": "saved"}'}
            ),
            ["fill_and_save", "old_export"],
        ),
    ],
    ids=[
        "block-edit-no-op",
        "block-edit-names-only-its-block",
        "identical-resubmit",
        "prompt-only-change",
        "changed-and-dropped",
    ],
)
async def test_a_write_names_exactly_the_blocks_it_changed(
    monkeypatch: pytest.MonkeyPatch,
    opening_yaml: str,
    write: dict[str, str] | str,
    expected_labels: list[str],
) -> None:
    _stub_successful_update(monkeypatch)
    monkeypatch.setattr(tools_module, "_get_prior_workflow_definition", AsyncMock(return_value=None))
    ctx = _ctx(opening_yaml)

    if isinstance(write, str):
        result = await _update_workflow({"workflow_yaml": write, "code_artifact_metadata": []}, ctx)
    else:
        result = await _edit_block(ctx, **write)

    assert result["ok"] is True
    assert ctx.edited_block_labels_this_turn == expected_labels


def test_a_save_that_changes_only_workflow_settings_still_follows_any_earlier_run() -> None:
    opening = _code_yaml(_PENDING_CODE)
    ctx = _ctx(opening)
    ctx.record_dispatched_run("wr_before")

    record_edited_block_labels(ctx, opening, opening)
    assert not ctx.edited_after_dispatch("wr_before")

    record_edited_block_labels(ctx, opening, opening.replace("title: Search", "title: Search v2"))
    assert ctx.edited_block_labels_this_turn == []
    assert ctx.edited_after_dispatch("wr_before")


@pytest.mark.asyncio
async def test_promoting_an_executed_source_clears_the_rebuild_for_that_block(monkeypatch: pytest.MonkeyPatch) -> None:
    prior = _user_owned_goal_yaml(
        prompt="Download last month's invoice as a PDF",
        code='return {"output": {"status": "pending"}}',
        needs_regeneration=True,
    )
    _stub_successful_update(monkeypatch)
    executed = 'await page.get_by_role("link", name="Invoice").click()'
    monkeypatch.setattr(
        tools_module,
        "resolve_executed_browser_code_source",
        lambda _ctx, _reference: ExecutedBrowserCodeSourceResolution(status="valid", source=executed),
    )
    ctx = _ctx(prior)
    update_params: dict[str, Any] = {"workflow_yaml": _code_yaml("", prompt="Check the order status")}

    assert tools_module._promote_executed_sources(ctx, update_params, {"submit_search": "ref"}) is None
    result = await _update_workflow(update_params, ctx)

    assert result["ok"] is True, result
    assert _single_code(ctx.staged_workflow_yaml).strip() == executed
    assert _staged_rebuild_flag(ctx) is False


@pytest.mark.asyncio
async def test_a_goal_the_ember_cannot_build_from_is_never_refused_at_author_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unbuildable_goal = "Open the Quarterly Rebates tab that this site does not have and export it"
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    submitted = _code_yaml('return {"output": {"status": "done"}}', prompt=unbuildable_goal)
    ctx = _ctx()

    result = await _update_workflow(
        {"workflow_yaml": submitted, "code_artifact_metadata": []},
        ctx,
    )

    assert result["ok"] is True
    assert "error" not in result
    assert persisted
    assert workflow_blocks(parse_workflow_yaml(ctx.staged_workflow_yaml))[0]["prompt"] == unbuildable_goal


@pytest.mark.asyncio
async def test_accept_path_leaves_a_model_owned_goal_alone_when_a_prior_goal_differs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prior = _code_yaml('return {"output": {"status": "pending"}}', prompt="Check the order status")
    _stub_successful_update(monkeypatch)
    submitted = _code_yaml('return {"output": {"status": "done"}}', prompt="Report the final order status")
    ctx = _ctx(prior)

    result = await _update_workflow(
        {"workflow_yaml": submitted, "code_artifact_metadata": []},
        ctx,
    )

    assert result["ok"] is True
    assert ctx.staged_workflow_yaml == submitted
    assert "stored_goal_kept" not in result["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("metadata_rows", "expected"),
    [
        pytest.param([], True, id="code-only-write-keeps-the-hand-edit-flag"),
        pytest.param([_rebuild_artifact_row()], None, id="a-declared-goal-clears-it"),
    ],
)
async def test_a_hand_edited_model_owned_block_clears_its_flag_only_when_the_write_declares_its_goal(
    monkeypatch: pytest.MonkeyPatch, metadata_rows: list[dict[str, object]], expected: bool | None
) -> None:
    prior = _code_yaml('return {"output": {"status": "pending"}}', prompt="Check the order status").replace(
        "    code: |", "    code_edited_by_hand: true\n    code: |"
    )
    _stub_successful_update(monkeypatch)
    ctx = _ctx(prior)

    result = await _update_workflow(
        {"workflow_yaml": _code_yaml(_REBUILT_CODE), "code_artifact_metadata": metadata_rows},
        ctx,
    )

    assert result["ok"] is True
    staged_block = workflow_blocks(parse_workflow_yaml(ctx.staged_workflow_yaml))[0]
    assert staged_block.get("code_edited_by_hand") is expected


@pytest.mark.asyncio
async def test_an_edit_stores_text_that_holds_login_values_byte_for_byte(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    username = "demo_portal_user"
    password = "live-portal-password-9182"
    goal = f"Sign in with {password} and download the invoice"
    parameters = (
        "  parameters:\n"
        "  - key: notify_email\n"
        "    parameter_type: workflow\n"
        "    workflow_parameter_type: string\n"
        f"    default_value: {username}\n"
        "  - key: token_scope\n"
        "    parameter_type: workflow\n"
        "    workflow_parameter_type: string\n"
        f"    default_value: api://{username}/.default\n"
    )
    open_reports = _code_yaml('return {"output": {"status": "pending"}}', label="open_reports").split("  blocks:\n")[1]
    prior = (
        _user_owned_goal_yaml(
            prompt=goal, code='return {"output": {"status": "pending"}}', needs_regeneration=True
        ).replace("  blocks:\n", parameters + "  blocks:\n")
        + open_reports
    )
    ctx = _ctx(prior)
    ctx.persisted_workflow_yaml = prior
    register_secret_scrub_value(ctx, username)
    register_secret_scrub_value(ctx, password)
    register_secret_field_value(ctx, password)
    edited_open_reports = _code_yaml('return {"output": {"status": "open"}}', label="open_reports").split(
        "  blocks:\n"
    )[1]
    submitted = (
        _code_yaml('return {"output": {"status": "pending"}}', prompt="Check the order status").replace(
            "  blocks:\n", parameters + "  blocks:\n"
        )
        + edited_open_reports
    )

    result = await _update_workflow({"workflow_yaml": submitted, "code_artifact_metadata": []}, ctx)

    assert result["ok"] is True
    stored = safe_load_no_dates(persisted[0])["workflow_definition"]
    defaults = {parameter["key"]: parameter["default_value"] for parameter in stored["parameters"]}
    assert defaults == {"notify_email": username, "token_scope": f"api://{username}/.default"}
    assert {block["label"]: block["prompt"] for block in stored["blocks"]}["submit_search"] == goal


@pytest.mark.asyncio
async def test_requested_output_contract_does_not_rewrite_model_code(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_successful_update(monkeypatch)
    ctx = _ctx()
    ctx.request_policy = RequestPolicy(
        allow_update_workflow=True,
        allow_run_blocks=False,
        completion_criteria=[
            CompletionCriterion(
                id="record_id",
                outcome="Return the record id.",
                output_path="output.record_id",
                level="run",
                method_mandated=False,
                kind="outcome",
            )
        ],
    )
    submitted = _code_yaml(
        'record_id = "{{ business_name }}"\nreturn {"output": {"record_id": record_id}}',
        label="extract_record",
    )

    result = await _update_workflow(
        {"workflow_yaml": submitted},
        ctx,
    )

    assert result["ok"] is True
    assert _single_code(ctx.workflow_yaml) == (
        'record_id = "{{ business_name }}"\nreturn {"output": {"record_id": record_id}}\n'
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "other_file",
    [
        None,
        "of_the_saved_agent",
        "in_the_submitted_text",
        "of_the_same_step",
        "of_a_step_that_is_gone",
        "of_the_same_step_in_the_submitted_text",
        "of_the_saved_agent_that_promises_both",
    ],
)
async def test_model_declared_download_contract_is_written_into_proposed_yaml(
    monkeypatch: pytest.MonkeyPatch, other_file: str | None
) -> None:
    """Catches a declared file that drops another step's promise or keeps the one it replaces: runs end wrongly."""
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    ctx = _ctx()
    submitted = _code_yaml('return {"attempted": True}', label="download_statement")
    declared = {"id": "deliver_statement", "kind": "registered_download", "min_count": 1}
    others = [{"id": "monthly_report", "kind": "generated_file", "min_count": 1}] if other_file else []
    contract = {"schema_version": 1, "criteria": others}
    if other_file == "of_the_saved_agent_that_promises_both":
        contract["criteria"] = [declared, *others]
    old_step = {"of_the_saved_agent": None, "of_a_step_that_is_gone": "write_report"}.get(
        other_file or "", "download_statement"
    )
    if other_file and other_file.endswith("in_the_submitted_text"):
        submitted = submitted.replace("  blocks:", f"  completion_contract: {json.dumps(contract)}\n  blocks:")
    if other_file and other_file.startswith("of_"):
        ctx.saved_workflow = fake_workflow(workflow_definition=SimpleNamespace(completion_contract=contract))
        if old_step:
            old_yaml = _code_yaml('return {"written": True}', label=old_step)
            ctx.workflow_yaml = ctx.prior_ember_workflow_yaml = old_yaml
    replaced = other_file in ("of_the_same_step", "of_a_step_that_is_gone")
    normalized_metadata = {
        "download_statement": {
            "block_label": "download_statement",
            "completion_criteria": [
                {
                    "id": "deliver_statement",
                    "text": "The requested statement is delivered as a registered file.",
                    "deliverable_kind": "registered_download",
                }
            ],
        }
    }
    monkeypatch.setattr(
        workflow_update_module,
        "_normalize_code_artifact_metadata_detailed",
        lambda *args, **kwargs: workflow_update_module.CodeArtifactNormalization(
            normalized_metadata,
            None,
            [],
            [],
        ),
    )

    result = await _update_workflow(
        {"workflow_yaml": submitted, "code_artifact_metadata": normalized_metadata},
        ctx,
    )

    assert result["ok"] is True
    parsed = parse_workflow_yaml(ctx.workflow_yaml)
    assert parsed["workflow_definition"]["completion_contract"] == {
        "schema_version": 1,
        "criteria": [declared, *([] if replaced else others)],
    }
    assert result["data"].get("completion_contract_dropped") == (others if replaced else None)
    assert _single_code(ctx.workflow_yaml) == _single_code(submitted)
    assert persisted == [ctx.workflow_yaml]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "deleted_by", ["block_edit", "full_rewrite", "full_rewrite_after_refused_edit", "later_turn_on_a_saved_agent"]
)
async def test_deleting_download_block_removes_its_model_declared_contract(
    monkeypatch: pytest.MonkeyPatch, deleted_by: str
) -> None:
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    ctx = _ctx()
    prior_contract = {
        "schema_version": 1,
        "criteria": [{"id": "deliver_statement", "kind": "registered_download", "min_count": 1}],
    }
    ctx.workflow_yaml = _yaml(
        f"""
        title: Search
        workflow_definition:
          completion_contract: {json.dumps(prior_contract)}
          blocks:
          - block_type: code
            label: download_statement
            code: |
              return {{"attempted": True}}
          - block_type: code
            label: keep_status
            code: |
              return {{"status": "ready"}}
        """
    )
    ctx.draft_declared_contract = prior_contract
    delivery = {
        "id": "deliver_statement",
        "text": "The requested statement is delivered as a registered file.",
        "deliverable_kind": "registered_download",
    }
    ctx.code_artifact_metadata = {
        "download_statement": {
            "block_label": "download_statement",
            "completion_criteria": [] if deleted_by == "full_rewrite_after_refused_edit" else [delivery],
        }
    }
    if deleted_by == "block_edit":
        submitted = delete_block_from_workflow(ctx.workflow_yaml, "download_statement")
    else:
        submitted = _code_yaml('return {"status": "ready"}', label="keep_status")
    later_turn = deleted_by == "later_turn_on_a_saved_agent"
    if later_turn:
        ctx.saved_workflow = fake_workflow(workflow_definition=SimpleNamespace(completion_contract=prior_contract))
        ctx.workflow_yaml = _code_yaml('return {"attempted": True}', label="download_statement")
        ctx.draft_declared_contract, ctx.code_artifact_metadata = None, {}
    normalized_metadata = {
        "keep_status": {
            "block_label": "keep_status",
            "completion_criteria": [{"id": "return_status", "text": "Return the current status."}],
        }
    }
    monkeypatch.setattr(
        workflow_update_module,
        "_normalize_code_artifact_metadata_detailed",
        lambda *args, **kwargs: workflow_update_module.CodeArtifactNormalization(
            normalized_metadata,
            None,
            [],
            [],
        ),
    )

    result = await _update_workflow(
        {"workflow_yaml": submitted, "code_artifact_metadata": normalized_metadata},
        ctx,
    )

    assert result["ok"] is True
    parsed = parse_workflow_yaml(ctx.workflow_yaml)
    if later_turn:
        assert "completion_contract" not in parsed["workflow_definition"]
        assert result["data"]["completion_contract_kept"] == prior_contract["criteria"]
    else:
        assert parsed["workflow_definition"]["completion_contract"] is None
        assert "completion_contract_kept" not in result["data"]
        assert result["data"]["completion_contract_dropped"] == prior_contract["criteria"]
    assert set(ctx.code_artifact_metadata) == {"keep_status"}
    assert persisted == [ctx.workflow_yaml]
    if later_turn:
        parsed["title"] = "Find"
        parsed["workflow_definition"]["blocks"][0]["code"] += "\n"
        result = await _update_workflow({"workflow_yaml": dump_workflow_yaml(parsed)}, ctx)
        assert result["ok"] is True and "completion_contract_kept" not in result["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "edit",
    [
        "step_deleted",
        "step_renamed",
        "null_sent",
        "step_rewritten",
        "other_step_rewritten",
        "title",
        "refused_before",
        "second_file_stated",
        "other_file_stated",
        "one_of_its_two_files_stated",
    ],
)
async def test_later_message_tells_what_its_edit_does_to_the_file_promise_of_a_waiting_draft(
    monkeypatch: pytest.MonkeyPatch, edit: str
) -> None:
    """Catches a file promise that outlives its step: every run of the accepted agent then ends as terminated."""
    _stub_successful_update(monkeypatch)
    criteria = [{"id": "statement", "kind": "generated_file", "min_count": 1}]
    other = [{"id": "receipt", "kind": "generated_file", "min_count": 1}]
    promised = criteria + other if edit == "one_of_its_two_files_stated" else criteria
    contract = {"schema_version": 1, "criteria": promised}
    stated = {
        "second_file_stated": {"schema_version": 1, "criteria": criteria + other},
        "other_file_stated": {"schema_version": 1, "criteria": other},
        "one_of_its_two_files_stated": {"schema_version": 1, "criteria": other},
    }.get(edit)
    waiting = _yaml(
        f"""
        title: Search
        workflow_definition:
          completion_contract: {json.dumps(contract)}
          blocks:
          - block_type: code
            label: write_statement
            code: |
              return {{"written": True}}
          - block_type: code
            label: keep_status
            code: |
              return {{"status": "ready"}}
        """
    )
    files = ["other_file"] if edit == "refused_before" else [item["id"] for item in promised]
    declared = [{"id": file, "deliverable_kind": "generated_file"} for file in files]
    proposal = {
        EMBER_PROPOSAL_YAML_KEY: waiting,
        EMBER_PROPOSAL_CODE_ARTIFACT_METADATA_KEY: {"write_statement": {"completion_criteria": declared}},
    }
    monkeypatch.setattr(workflow_update_module, "_stored_candidate_proposal", AsyncMock(return_value=proposal))
    monkeypatch.setattr(
        app.DATABASE.workflows, "get_workflow_by_permanent_id", AsyncMock(return_value=None), raising=False
    )
    ctx = _ctx()
    await workflow_update_module.restore_pending_workflow_proposal(ctx)
    submitted = {
        "step_deleted": lambda: delete_block_from_workflow(waiting, "write_statement"),
        "step_renamed": lambda: apply_block_edit(waiting, "write_statement", fields={"label": "send_statement"}),
        "null_sent": lambda: waiting.replace(json.dumps(contract), "null").replace("True", "False"),
        "step_rewritten": lambda: waiting.replace("True", "False"),
        "other_step_rewritten": lambda: waiting.replace("ready", "done"),
        "title": lambda: waiting.replace("title: Search", "title: Find"),
        "refused_before": lambda: delete_block_from_workflow(waiting, "write_statement"),
    }.get(edit, lambda: waiting.replace(json.dumps(contract), json.dumps(stated)))()

    result = await _update_workflow({"workflow_yaml": submitted}, ctx)

    assert result["ok"] is True
    after_run = carry_author_time_findings(result, {})
    gone = edit in ("step_deleted", "step_renamed", "null_sent", "other_file_stated", "one_of_its_two_files_stated")
    told = {"second_file_stated": other, "other_file_stated": other}.get(edit)
    if edit in ("step_rewritten", "refused_before"):
        told = criteria
    left = parse_workflow_yaml(ctx.workflow_yaml)["workflow_definition"]["completion_contract"]
    assert left == (stated or (None if gone else contract))
    for data in (result["data"], after_run.get("data", {})):
        assert data.get("completion_contract_dropped") == (criteria if gone else None)
        assert data.get("completion_contract_kept") == told


@pytest.mark.asyncio
async def test_unsafe_code_is_rejected_without_persisting(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    ctx = _ctx()
    submitted = _code_yaml(
        """
        import requests
        await page.goto("https://example.com")
        """
    )

    result = await _update_workflow({"workflow_yaml": submitted}, ctx)

    assert result["ok"] is False
    assert result["block_id"] == "code_safety"
    assert persisted == []
    assert ctx.workflow_yaml == ""


@pytest.mark.asyncio
async def test_a_recorded_password_new_in_a_code_block_is_refused_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    ctx = _ctx()
    secret = "fake-pa55w0rd-7x9"
    register_secret_scrub_value(ctx, secret)
    register_secret_field_value(ctx, secret)
    submitted = _code_yaml(f'await page.locator("#password").fill("{secret}")')

    result = await _update_workflow({"workflow_yaml": submitted}, ctx)

    assert result["ok"] is False
    assert result["block_id"] == "credential_scout"
    assert persisted == []
    assert ctx.workflow_yaml == ""
    assert "`submit_search`" in result["error"]
    assert not any(form in json.dumps(result) for form in encoded_secret_variants(secret))

    held = _code_yaml(f'await page.locator("#password").fill("{secret}")', label="held_login")
    ctx.workflow_yaml = held
    ctx.persisted_workflow_yaml = _code_yaml('await page.locator("#submit").click()', label="held_login")
    copied = held + held.split("  blocks:\n", 1)[1].replace("label: held_login", "label: copied_login")

    result = await _update_workflow({"workflow_yaml": copied}, ctx)

    assert result["block_id"] == "credential_scout"
    assert persisted == []
    assert ctx.workflow_yaml == held
    assert "`copied_login`" in result["error"]
    assert "`held_login`" not in result["error"]


@pytest.mark.asyncio
async def test_exact_source_promotion_persists_when_the_code_is_unchanged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    ctx = _ctx()
    source = 'await page.locator("#submit").click()\n'
    submitted = _code_yaml(source)

    result = await _update_workflow(
        {
            "workflow_yaml": submitted,
            "_expected_exact_code_by_label": {"submit_search": source},
        },
        ctx,
    )

    assert result["ok"] is True
    assert len(persisted) == 1
    assert _single_code(persisted[0]) == source
    assert _single_code(ctx.workflow_yaml) == source


@pytest.mark.asyncio
async def test_exact_source_promotion_rejects_a_source_the_workflow_file_cannot_keep(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    ctx = _ctx()
    source = "label = 'a\u0085b'\nreturn {\"label\": label}\n"
    submitted = _code_yaml("return {}").replace("    code: |\n      return {}\n", f"    code: {json.dumps(source)}\n")

    result = await _update_workflow(
        {
            "workflow_yaml": submitted,
            "_expected_exact_code_by_label": {"submit_search": source},
        },
        ctx,
    )

    assert result["ok"] is False
    assert result["error_code"] == "executed_source_changed_before_persistence"
    assert "credential" not in result["error"]
    assert persisted == []
    assert ctx.workflow_yaml == ""


@pytest.mark.asyncio
async def test_run_path_rejects_changed_raw_load_balancer_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _ctx()
    workflow_yaml = _code_yaml('return {"public_form_exists": False}', label="validate_public_path")
    raw_webhook_url = "https://service-123.elb.us-east-1.amazonaws.com/hook"
    workflow_yaml += f"webhook_callback_url: {raw_webhook_url}\n"

    async def _prior(_ctx: EmberContext) -> SimpleNamespace:
        return SimpleNamespace(webhook_callback_url="https://webhook.example.com/hook")

    async def _process(**_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(webhook_callback_url=raw_webhook_url)

    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", _prior)
    monkeypatch.setattr(workflow_update_module, "_process_workflow_yaml", _process)

    result = await _update_workflow(
        {"workflow_yaml": workflow_yaml},
        ctx,
    )

    assert result["ok"] is False
    assert "stable custom hostname" in result["error"]


def test_no_persistence_synthesis_exports_remain() -> None:
    names = set(vars(workflow_update_module))
    assert "_maybe_impose_synthesized_code_block" not in names
    assert "_maybe_impose_synthesized_code_block_decision" not in names
    assert "_impose_output_contract_envelope_after_steering" not in names
    assert "_scaffold_metadata_contract_for_update" not in names
    assert "_apply_scouted_typed_default_promotions" not in names


def test_no_output_contract_actuation_meta_plane_exports_remain() -> None:
    names = set(vars(workflow_update_module))
    assert "_grant_output_contract_advisory_run" not in names
    assert "consume_output_contract_advisory_grant_for_run" not in names
    assert "consume_output_contract_advisory_grant_for_run_result" not in names
    assert "record_output_contract_run_output_evidence" not in names


class TestBodyReadinessAdvisoryDelivery:
    _BODY_WAIT = 'body = page.locator("body")\nawait body.wait_for(state="visible", timeout=30000)\n'

    def _oversized_block(self) -> str:
        padding = "\n".join(f'value_{index} = "{index}"' for index in range(6000))
        return f'{self._BODY_WAIT}{padding}\nreturn {{"ok": True}}\n'

    def _findings(self, prior: str | None, accepted: str) -> list[dict[str, object]]:
        return _author_time_findings(
            schema_incompatibility=None,
            metadata_violations=[],
            code_block_diagnostics=_advisory_labels_by_diagnostic(_changed_code_blocks(prior, accepted), accepted),
        )

    def test_budget_withheld_block_still_carries_the_advisory(self) -> None:
        accepted = _code_yaml(self._oversized_block(), label="read_summary")

        stored_code, withheld = _accepted_code_delta(_changed_code_blocks(None, accepted))
        findings = self._findings(None, accepted)

        assert stored_code == {}
        assert withheld
        assert [finding["reason_code"] for finding in findings] == ["code_block_readiness_wait_advisory"]
        assert "`read_summary`" in str(findings[0]["summary"])


@pytest.mark.asyncio
async def test_wrapper_scope_advisory_is_its_own_finding_on_a_draft_that_persists_and_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    ctx = _ctx()
    submitted = _code_yaml(
        """
        await page.locator("body").wait_for(state="visible", timeout=45000)
        matches = 0

        async def count_match():
            global matches
            matches += 1

        for _ in range(3):
            await count_match()
        return {"output": {"matches": matches}}
        """
    )

    result = await _update_workflow(
        {"workflow_yaml": submitted, "code_artifact_metadata": []},
        ctx,
    )

    assert result["ok"] is True
    assert persisted == [submitted]
    findings = result["data"]["findings"]
    assert [finding["reason_code"] for finding in findings] == [
        READINESS_WAIT_ADVISORY_REASON_CODE,
        WRAPPER_SCOPE_ADVISORY_REASON_CODE,
    ]
    assert "`global matches` at line 5 inside `count_match`" in findings[1]["summary"]
    assert "`submit_search`" in findings[1]["summary"]
    run_result = {"ok": False, "data": {"workflow_run_id": "wr_x", "overall_status": "failed"}}
    carried = carry_author_time_findings(result, run_result)["data"]
    assert carried["findings"] == findings
    assert carried["workflow_run_id"] == "wr_x"


@pytest.mark.asyncio
async def test_scanner_advisory_findings_never_block_a_save(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    ctx = _ctx()
    finding = CodeBlockScanFinding(rule_id="exfiltrate-sensitive-data", line=1, message="Sends data off-page.")

    async def _scan(
        code: str, *, organization_id: str | None = None, timeout_seconds: float = 3.0
    ) -> list[CodeBlockScanFinding]:
        return [finding]

    monkeypatch.setattr(app.AGENT_FUNCTION, "scan_code_block_source", _scan)
    submitted = _code_yaml('await page.goto("https://example.com")\nreturn {"ok": True}')

    result = await _update_workflow(
        {"workflow_yaml": submitted, "code_artifact_metadata": []},
        ctx,
    )

    assert result["ok"] is True
    assert persisted == [submitted]
    scanner_findings = [f for f in result["data"]["findings"] if f["reason_code"] == "code_block_scanner_advisory"]
    assert len(scanner_findings) == 1
    assert "`submit_search`" in scanner_findings[0]["summary"]
    assert (
        "Flagged by scanner rule `exfiltrate-sensitive-data` at line 1. Sends data off-page."
        in scanner_findings[0]["summary"]
    )


@pytest.mark.asyncio
async def test_scanner_failure_never_blocks_a_save(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    ctx = _ctx()

    async def _scan(code: str, *, organization_id: str | None = None, timeout_seconds: float = 3.0) -> NoReturn:
        raise RuntimeError("scanner unavailable")

    monkeypatch.setattr(app.AGENT_FUNCTION, "scan_code_block_source", _scan)
    submitted = _code_yaml('await page.goto("https://example.com")\nreturn {"ok": True}')

    result = await _update_workflow(
        {"workflow_yaml": submitted, "code_artifact_metadata": []},
        ctx,
    )

    assert result["ok"] is True
    assert persisted == [submitted]
    assert all(f["reason_code"] != "code_block_scanner_advisory" for f in result["data"].get("findings", []))


@pytest.mark.asyncio
async def test_oss_base_hook_yields_no_scanner_findings(monkeypatch: pytest.MonkeyPatch) -> None:
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    ctx = _ctx()
    monkeypatch.setattr(app.AGENT_FUNCTION, "scan_code_block_source", AgentFunction().scan_code_block_source)
    submitted = _code_yaml('await page.goto("https://example.com")\nreturn {"ok": True}')

    result = await _update_workflow(
        {"workflow_yaml": submitted, "code_artifact_metadata": []},
        ctx,
    )

    assert result["ok"] is True
    assert persisted == [submitted]
    assert all(f["reason_code"] != "code_block_scanner_advisory" for f in result["data"].get("findings", []))


@pytest.mark.asyncio
@pytest.mark.parametrize("placeholder", ['""', "|"], ids=["empty string", "empty block scalar"])
async def test_executed_source_fills_an_empty_code_block_byte_for_byte(
    monkeypatch: pytest.MonkeyPatch, placeholder: str
) -> None:
    _stub_successful_update(monkeypatch)
    ctx = _ctx()
    executed = 'rows = await page.locator("tr").count()\nreturn {"rows": rows}'
    draft = (
        "title: Search\n"
        "workflow_definition:\n"
        "  blocks:\n"
        "  - block_type: code\n"
        "    label: count_rows\n"
        f"    code: {placeholder}\n"
    )
    promoted = apply_block_edit(draft, "count_rows", expected_code="", replacement_code=executed)

    result = await _update_workflow(
        {
            "workflow_yaml": promoted,
            "code_artifact_metadata": [],
            "_expected_exact_code_by_label": {"count_rows": executed},
        },
        ctx,
    )

    assert result["ok"] is True, result
    assert _single_code(ctx.workflow_yaml) == executed


_PRIOR_SIX_BLOCK_WORKFLOW = _yaml(
    """
    title: Support contact
    workflow_definition:
      blocks:
      - block_type: task
        engine: skyvern-3.0
        label: open_support_page
        url: https://example.test/support
        navigation_goal: Open the support page.
      - block_type: task
        engine: skyvern-3.0
        label: read_support_contact
        url: ''
        navigation_goal: Find the support contact.
        data_extraction_goal: Extract the support email address.
      - block_type: task
        engine: skyvern-3.0
        label: confirm_contact_present
        url: ''
        navigation_goal: Confirm the support contact section is present.
      - block_type: navigation
        label: open_ticket_form
        url: https://example.test/tickets/new
        navigation_goal: Open the new ticket form.
      - block_type: for_loop
        label: each_ticket
        loop_over_parameter_key: tickets
        loop_blocks:
        - block_type: task
          engine: skyvern-3.0
          label: read_ticket
          url: ''
          navigation_goal: Read the ticket.
    """
)
_DROPPED_BY_SINGLE_CODE_WRITE = [
    "confirm_contact_present",
    "each_ticket",
    "open_support_page",
    "open_ticket_form",
    "read_ticket",
]
_RETYPED_BY_SINGLE_CODE_WRITE = {"read_support_contact": {"from": "task", "to": "code"}}


async def _public_update(monkeypatch: pytest.MonkeyPatch, ctx: EmberContext, submitted: str) -> dict[str, object]:
    monkeypatch.setattr(tools_module, "_get_prior_workflow_definition", AsyncMock(return_value=None))
    raw = await tools_module.update_workflow_tool.on_invoke_tool(
        SimpleNamespace(context=ctx, tool_name="update_workflow"),
        json.dumps({"workflow": safe_load_no_dates(submitted)}),
    )
    return json.loads(raw)


@pytest.mark.asyncio
async def test_a_write_that_drops_and_retypes_prior_blocks_persists_and_names_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    persisted: list[str] = []
    _stub_successful_update(monkeypatch, persisted)
    ctx = _ctx(_PRIOR_SIX_BLOCK_WORKFLOW, policy=BlockAuthoringPolicy.STANDARD)
    submitted = _code_yaml('await page.goto("https://example.test/support")', label="read_support_contact")

    result = await _public_update(monkeypatch, ctx, submitted)

    assert result["ok"] is True
    assert persisted and "read_support_contact" in persisted[0]
    data = result["data"]
    assert data["dropped_prior_blocks"] == _DROPPED_BY_SINGLE_CODE_WRITE
    assert data["block_type_changes"] == _RETYPED_BY_SINGLE_CODE_WRITE

    run_result = {"ok": True, "data": {"workflow_run_id": "wr_x", "overall_status": "completed"}}
    carried = carry_author_time_findings(result, run_result)["data"]
    assert carried["dropped_prior_blocks"] == _DROPPED_BY_SINGLE_CODE_WRITE
    assert carried["block_type_changes"] == _RETYPED_BY_SINGLE_CODE_WRITE


@pytest.mark.asyncio
async def test_a_write_linking_to_a_missing_block_names_the_dropped_link(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_successful_update(monkeypatch)
    ctx = _ctx(_PRIOR_SIX_BLOCK_WORKFLOW, policy=BlockAuthoringPolicy.STANDARD)
    submitted = (
        _code_yaml('await page.goto("https://example.test/support")').replace(
            "workflow_definition:\n", "workflow_definition:\n  parameters: []\n"
        )
        + "    next_block_label: never_added\n"
    )

    result = await _public_update(monkeypatch, ctx, submitted)

    assert result["ok"] is True
    dropped = [{"block": "submit_search", "branch_index": None, "target": "never_added", "now": None}]
    assert result["data"]["dropped_next_block_links"] == dropped
    run_result = {"ok": True, "data": {"workflow_run_id": "wr_x", "overall_status": "completed"}}
    assert carry_author_time_findings(result, run_result)["data"]["dropped_next_block_links"] == dropped


@pytest.mark.asyncio
async def test_a_write_that_keeps_every_prior_block_names_no_drop_or_type_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_successful_update(monkeypatch)
    ctx = _ctx(_PRIOR_SIX_BLOCK_WORKFLOW, policy=BlockAuthoringPolicy.STANDARD)
    submitted = _PRIOR_SIX_BLOCK_WORKFLOW.replace("block_type: navigation", "block_type: browser_task") + (
        '  - block_type: code\n    label: record_contact\n    code: |\n      return {"ok": True}\n'
    )

    result = await _public_update(monkeypatch, ctx, submitted)

    assert result["ok"] is True
    assert "dropped_prior_blocks" not in result["data"]
    assert "block_type_changes" not in result["data"]


@pytest.mark.asyncio
async def test_a_second_write_in_a_turn_diffs_against_the_last_in_turn_definition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_successful_update(monkeypatch)
    ctx = _ctx(_PRIOR_SIX_BLOCK_WORKFLOW, policy=BlockAuthoringPolicy.STANDARD)
    ctx.last_workflow_yaml = _yaml(
        """
        title: Support contact
        workflow_definition:
          blocks:
          - block_type: task
            engine: skyvern-3.0
            label: read_support_contact
            url: ''
            navigation_goal: Find the support contact.
          - block_type: task
            engine: skyvern-3.0
            label: confirm_contact_present
            url: ''
            navigation_goal: Confirm the support contact section is present.
        """
    )
    submitted = _code_yaml('await page.goto("https://example.test/support")', label="read_support_contact")

    result = await _public_update(monkeypatch, ctx, submitted)

    assert result["ok"] is True
    assert result["data"]["dropped_prior_blocks"] == ["confirm_contact_present"]
    assert result["data"]["block_type_changes"] == _RETYPED_BY_SINGLE_CODE_WRITE


@pytest.mark.asyncio
async def test_a_write_that_waited_on_a_sibling_write_diffs_against_what_it_replaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sibling that published and released the lock, but whose tool call has not returned yet, is
    still the definition this write replaces; its blocks must not vanish unreported."""
    _stub_successful_update(monkeypatch)
    ctx = _ctx(_PRIOR_SIX_BLOCK_WORKFLOW, policy=BlockAuthoringPolicy.STANDARD)
    ctx.last_workflow_yaml = _PRIOR_SIX_BLOCK_WORKFLOW
    sibling_wrote = _yaml(
        """
        title: Support contact
        workflow_definition:
          blocks:
          - block_type: task
            engine: skyvern-3.0
            label: read_support_contact
            url: ''
            navigation_goal: Find the support contact.
          - block_type: navigation
            label: added_by_sibling
            url: https://example.test/tickets/new
            navigation_goal: Open the new ticket form.
        """
    )

    sibling = await workflow_update_module._update_workflow({"workflow_yaml": sibling_wrote}, ctx)
    assert sibling["ok"] is True
    submitted = _code_yaml('await page.goto("https://example.test/support")', label="read_support_contact")

    result = await _public_update(monkeypatch, ctx, submitted)

    assert result["ok"] is True
    assert result["data"]["dropped_prior_blocks"] == ["added_by_sibling"]
    assert result["data"]["block_type_changes"] == _RETYPED_BY_SINGLE_CODE_WRITE


@pytest.mark.asyncio
async def test_block_edits_sent_in_one_response_compose_on_each_other(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _process(**kwargs: object) -> SimpleNamespace:
        # Yield mid-persist, as a real save does, so the sibling calls overlap.
        await asyncio.sleep(0)
        return fake_workflow(workflow_definition=SimpleNamespace(blocks=[]))

    async def _prior(_ctx: EmberContext) -> None:
        return None

    monkeypatch.setattr(workflow_update_module, "_process_workflow_yaml", _process)
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", _prior)
    monkeypatch.setattr(tools_module, "_get_prior_workflow_definition", AsyncMock(return_value=None))
    ctx = _ctx(
        _yaml(
            """
            title: Search
            workflow_definition:
              blocks:
              - block_type: code
                label: first
                code: |
                  return {"output": {"step": "first"}}
              - block_type: code
                label: second
                code: |
                  return {"output": {"step": "second"}}
            """
        ),
        policy=BlockAuthoringPolicy.STANDARD,
    )

    async def invoke(tool: FunctionTool, arguments: dict[str, object]) -> dict[str, object]:
        raw = await tool.on_invoke_tool(SimpleNamespace(context=ctx, tool_name=tool.name), json.dumps(arguments))
        return json.loads(raw)

    results = await asyncio.gather(
        invoke(
            tools_module.add_block_tool,
            {
                "after_label": "second",
                "block": {"block_type": "code", "label": "third", "code": 'return {"output": {"step": "third"}}'},
            },
        ),
        invoke(
            tools_module.edit_block_tool, {"label": "first", "expected_code": '"first"', "replacement_code": '"one"'}
        ),
        invoke(
            tools_module.edit_block_tool, {"label": "second", "expected_code": '"second"', "replacement_code": '"two"'}
        ),
    )

    assert [result["ok"] for result in results] == [True, True, True], results
    stored = {
        block["label"]: str(block["code"]) for block in workflow_blocks(parse_workflow_yaml(ctx.last_workflow_yaml))
    }
    assert list(stored) == ["first", "second", "third"]
    assert '"one"' in stored["first"]
    assert '"two"' in stored["second"]

"""The author-time refusal capability: three hard blocks, one decision point.

OSS-synced: only example.* / RFC-2606 placeholder targets and synthetic labels.
"""

from __future__ import annotations

import inspect
import textwrap
from types import SimpleNamespace

import pytest

from skyvern.forge.sdk.ember import blocker_signal as blocker_signal_module
from skyvern.forge.sdk.ember.author_time_block import (
    AUTHOR_TIME_HARD_BLOCKS,
    BANNED_BLOCKS_BLOCK_ID,
    CODE_SAFETY_BLOCK_ID,
    CREDENTIAL_SCOUT_BLOCK_ID,
)
from skyvern.forge.sdk.ember.config import BlockAuthoringPolicy
from skyvern.forge.sdk.ember.context import EmberContext
from skyvern.forge.sdk.ember.request_policy import RequestPolicy
from skyvern.forge.sdk.ember.schema_incompatibility import (
    SCHEMA_INCOMPATIBILITY_REASON_CODE,
    SchemaIncompatibility,
)
from skyvern.forge.sdk.ember.tools import _update_workflow
from skyvern.forge.sdk.ember.tools import blockers as blockers_module
from skyvern.forge.sdk.ember.tools import workflow_update as workflow_update_module

_BLOCKERS_SOURCE = inspect.getsource(blockers_module)
_BLOCKER_SIGNAL_SOURCE = inspect.getsource(blocker_signal_module)


def _yaml(body: str) -> str:
    return textwrap.dedent(body).strip() + "\n"


_UNSAFE_CODE_YAML = _yaml(
    """
    title: Registry lookup
    workflow_definition:
      blocks:
      - block_type: code
        label: search_registry
        code: |
          import requests
          requests.get("https://example.com")
    """
)

_BANNED_BLOCK_YAML = _yaml(
    """
    title: Registry lookup
    workflow_definition:
      blocks:
      - block_type: task_v2
        label: do_the_thing
        prompt: Find the widget
    """
)

_CONFLICT_MARKER_YAML = (
    "<<<<<<< HEAD\n"
    "title: Registry lookup\n"
    "=======\n"
    "title: Registry lookup v2\n"
    ">>>>>>> theirs\n"
    "workflow_definition:\n"
    "  blocks:\n"
    "  - block_type: code\n"
    "    label: search_registry\n"
    "    code: |\n"
    '      await page.goto("https://example.com/search")\n'
)

_CREDENTIAL_LOGIN_YAML = _yaml(
    """
    title: Portal login
    workflow_definition:
      blocks:
      - block_type: code
        label: portal_login
        code: |
          await page.goto("https://example.com/login")
          await page.locator("#submit").click()
    """
)


def _ctx() -> EmberContext:
    ctx = EmberContext(
        organization_id="o",
        workflow_id="w",
        workflow_permanent_id="wp",
        workflow_yaml="",
        browser_session_id=None,
        stream=SimpleNamespace(),  # type: ignore[arg-type]
    )
    ctx.block_authoring_policy = BlockAuthoringPolicy.CODE_ONLY_BROWSER
    ctx.request_policy = RequestPolicy(allow_update_workflow=True, allow_run_blocks=True)
    ctx.scout_trajectory = [
        {
            "tool_name": "click",
            "selector": "#search-submit",
            "source_url": "https://example.com/search",
            "trajectory_index": 0,
        }
    ]
    return ctx


def _stub_persist(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake_process_workflow_yaml(**_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(
            workflow_definition=SimpleNamespace(blocks=[SimpleNamespace(label="search_registry")]),
            proxy_location=None,
            webhook_callback_url=None,
        )

    async def _fake_get_prior_workflow(_ctx: EmberContext) -> None:
        return None

    monkeypatch.setattr(workflow_update_module, "_process_workflow_yaml", _fake_process_workflow_yaml)
    monkeypatch.setattr(workflow_update_module, "_get_prior_workflow", _fake_get_prior_workflow)


@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_code_safety_still_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_persist(monkeypatch)
    ctx = _ctx()

    result = await _update_workflow({"workflow_yaml": _UNSAFE_CODE_YAML}, ctx)

    assert result["ok"] is False
    assert result["block_id"] == CODE_SAFETY_BLOCK_ID
    assert ctx.has_staged_proposal is False


@pytest.mark.asyncio
async def test_banned_block_type_still_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_persist(monkeypatch)
    ctx = _ctx()
    ctx.block_authoring_policy = BlockAuthoringPolicy.STANDARD

    result = await _update_workflow({"workflow_yaml": _BANNED_BLOCK_YAML}, ctx)

    assert result["ok"] is False
    assert result["block_id"] == BANNED_BLOCKS_BLOCK_ID
    assert ctx.has_staged_proposal is False


@pytest.mark.asyncio
async def test_credential_reference_validation_still_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_persist(monkeypatch)
    ctx = _ctx()
    ctx.scout_trajectory = []

    async def _unresolved(*_a: object, **_k: object) -> str:
        return "Credential `cred_missing` was not found in this organization."

    monkeypatch.setattr(workflow_update_module, "_credential_reference_validation_error", _unresolved)

    result = await _update_workflow({"workflow_yaml": _CREDENTIAL_LOGIN_YAML}, ctx)

    assert result["ok"] is False
    assert result["block_id"] == CREDENTIAL_SCOUT_BLOCK_ID
    assert ctx.has_staged_proposal is False


@pytest.mark.asyncio
async def test_unparseable_yaml_is_an_honest_error_not_a_block(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_persist(monkeypatch)
    ctx = _ctx()

    result = await _update_workflow({"workflow_yaml": _CONFLICT_MARKER_YAML}, ctx)

    assert result["ok"] is False
    assert "block_id" not in result
    assert ctx.blocker_signal is None
    assert ctx.turn_halt is None


def test_author_time_findings_label_a_persisted_draft_without_refusing_it() -> None:
    """The finding bucket is the whole replacement for the deleted refusals: two reason codes,
    each carrying a summary, and an empty list when the draft is clean."""
    assert workflow_update_module._author_time_findings(schema_incompatibility=None, metadata_violations=[]) == []

    incompat = SchemaIncompatibility(
        block_label="extract_registry_row",
        incompatible_paths=["output.serial_number"],
        known_output_paths=["output.title"],
    )
    findings = workflow_update_module._author_time_findings(
        schema_incompatibility=incompat,
        metadata_violations=["missing declared goal for extract_registry_row"],
    )

    assert [finding["reason_code"] for finding in findings] == [
        SCHEMA_INCOMPATIBILITY_REASON_CODE,
        "code_artifact_metadata_incomplete",
    ]
    assert all(finding["summary"] for finding in findings)
    assert findings[0]["schema_incompatibility"]["incompatible_paths"] == ["output.serial_number"]
    # A finding is a label, never an identity that could refuse.
    for finding in findings:
        assert finding["reason_code"] not in AUTHOR_TIME_HARD_BLOCKS

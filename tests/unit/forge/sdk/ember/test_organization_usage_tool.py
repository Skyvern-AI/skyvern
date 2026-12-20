from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from skyvern.forge import app
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.sdk.ember.output_utils import format_tool_result_for_user
from skyvern.forge.sdk.ember.tools import (
    BROWSER_BOUND_TOOL_NAMES,
    get_organization_usage_quota_tool,
)
from skyvern.forge.sdk.ember.turn_origin import TurnOrigin
from tests.unit.conftest import make_ember_context

TOOL_NAME = "get_organization_usage_quota"


@pytest.mark.asyncio
async def test_a_deployment_without_billing_reports_every_field_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app, "AGENT_FUNCTION", AgentFunction())
    ctx = make_ember_context()

    raw = await get_organization_usage_quota_tool.on_invoke_tool(
        SimpleNamespace(context=ctx, tool_name=TOOL_NAME),
        "{}",
    )
    payload = json.loads(raw)

    assert payload["ok"] is True
    data = payload["data"]
    assert data["credits_note"]
    assert data["billing_page_path"] is None
    assert [value for key, value in data.items() if key != "credits_note"] == [None] * (len(data) - 1)
    assert format_tool_result_for_user(TOOL_NAME, payload) == ""


def test_the_tool_takes_no_arguments_and_needs_no_browser() -> None:
    schema = get_organization_usage_quota_tool.params_json_schema

    assert schema.get("properties", {}) == {}
    assert schema.get("required", []) == []
    assert schema["additionalProperties"] is False
    assert TOOL_NAME not in BROWSER_BOUND_TOOL_NAMES


@pytest.mark.asyncio
async def test_a_self_heal_turn_cannot_read_account_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app, "AGENT_FUNCTION", AgentFunction())
    ctx = make_ember_context()
    ctx.turn_origin = TurnOrigin.code_block_ai_fallback

    payload = json.loads(
        await get_organization_usage_quota_tool.on_invoke_tool(
            SimpleNamespace(context=ctx, tool_name=TOOL_NAME),
            "{}",
        )
    )

    assert payload["ok"] is False
    assert payload["error"]

"""Tests for generic agent context message and tool-result helpers."""

from __future__ import annotations

from typing import Any

from skyvern.forge.sdk.agents.context import (
    pair_tool_calls_with_outputs,
    sanitize_agent_tool_result_for_llm,
)


def _call(call_id: str, name: str = "inspect_page") -> dict[str, Any]:
    return {"type": "function_call", "call_id": call_id, "name": name, "arguments": "{}"}


def _output(call_id: str, text: str = "ok") -> dict[str, Any]:
    return {"type": "function_call_output", "call_id": call_id, "output": text}


def test_pair_tool_calls_reseats_a_result_that_drifted_past_an_assistant_turn() -> None:
    """The call stays put and its result lands after a later message."""
    items = [
        {"role": "user", "content": "goal"},
        _call("a"),
        _call("b"),
        _output("b"),
        {"type": "message", "content": "thinking out loud"},
        _output("a"),
    ]

    repaired = pair_tool_calls_with_outputs(items)

    assert [item.get("type") or item.get("role") for item in repaired] == [
        "user",
        "function_call",
        "function_call_output",
        "function_call",
        "function_call_output",
        "message",
    ]
    assert repaired[1]["call_id"] == "a"
    assert repaired[2]["call_id"] == "a"


def test_pair_tool_calls_keeps_every_result_it_moves() -> None:
    items = [_call("a"), {"type": "message", "content": "m"}, _output("a", "browser work worth keeping")]

    repaired = pair_tool_calls_with_outputs(items)

    outputs = [item for item in repaired if item.get("type") == "function_call_output"]
    assert [item["output"] for item in outputs] == ["browser work worth keeping"]


def test_pair_tool_calls_leaves_lone_halves_where_they_are() -> None:
    """Ordering repair never prunes: a partial slice of history is a valid input here."""
    items = [
        _call("a"),
        {"type": "message", "content": "m"},
        _output("a"),
        _output("orphan"),
        _call("never_answered"),
    ]

    repaired = pair_tool_calls_with_outputs(items)

    assert [item.get("call_id") or item.get("type") for item in repaired] == [
        "a",
        "a",
        "message",
        "orphan",
        "never_answered",
    ]


def test_sanitize_agent_tool_result_for_llm_shapes_configured_fields_without_mutating_original() -> None:
    raw = {
        "ok": True,
        "action": "inspect_page",
        "data": {
            "content": "a" * 30,
            "sdk_equivalent": "await page.content()",
            "screenshot_base64": "iVBORw0KGgo" + "A" * 200,
            "nested": [{"html": "b" * 30}],
        },
    }

    sanitized = sanitize_agent_tool_result_for_llm(
        tool_name="inspect_page",
        result=raw,
        drop_top_level_keys={"action"},
        drop_data_keys={"sdk_equivalent"},
        replacement_fields={"screenshot_base64": "[image omitted]"},
        large_fields={"content", "html"},
        max_chars=10,
    )

    assert "action" not in sanitized
    assert "sdk_equivalent" not in sanitized["data"]
    assert sanitized["data"]["screenshot_base64"] == "[image omitted]"
    assert sanitized["data"]["content"] == "a" * 10 + "\n... [truncated]"
    assert sanitized["data"]["nested"][0]["html"] == "b" * 10 + "\n... [truncated]"
    assert raw["action"] == "inspect_page"
    assert raw["data"]["content"] == "a" * 30
    assert raw["data"]["nested"][0]["html"] == "b" * 30

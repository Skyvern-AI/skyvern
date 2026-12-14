"""Unit tests for the MCP response transformation boundary."""

from __future__ import annotations

import ast
import importlib.util
import inspect
import json
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from skyvern.cli.mcp_tools import response as response_module
from skyvern.cli.mcp_tools.response import MCP_MAX_RESPONSE_CHARS, response_transformed
from skyvern.cli.mcp_tools.response_distillation import TransformResult, TransformTier, distill_value


def test_distill_value_compacts_structured_values_without_mutation() -> None:
    payload = {
        "ok": False,
        "error": {"code": "PARTIAL", "message": "Some rows were unavailable"},
        "workflow_id": "wf_123",
        "rows": [{"index": index, "body": "x" * 500} for index in range(8)],
    }
    original = deepcopy(payload)

    first = distill_value(payload)
    second = distill_value(payload)

    assert first == second
    assert first.tier is TransformTier.STRUCTURED
    assert first.complete is False
    assert first.fallback_reason == "content_summarized"
    assert payload == original
    assert first.value["ok"] is False
    assert first.value["error"] == payload["error"]
    assert first.value["workflow_id"] == "wf_123"
    assert first.value["rows"]["_length"] == 8
    assert first.value["rows"]["_omitted_items"] == 3
    assert first.value["rows"]["_examples"][0]["body"].endswith("chars omitted]")


def test_distill_value_does_not_replace_payload_shape_metadata_keys() -> None:
    payload = {
        "_key_count": "source-count",
        "_omitted_keys": "source-omissions",
        **{f"row_{index}": index for index in range(30)},
    }

    result = distill_value(payload)

    assert result.complete is False
    assert result.value["_key_count"] == "source-count"
    assert result.value["_omitted_keys"] == "source-omissions"
    assert result.value["__key_count"] == 32
    assert result.value["__omitted_keys"] == 8


def test_distill_value_parses_yaml_without_converting_dates() -> None:
    result = distill_value("ok: true\ncreated_at: 2023-10-27T10:00:00Z\nitems:\n  - id: row_1\n  - id: row_2\n")

    assert result.tier is TransformTier.STRUCTURED
    assert result.complete is True
    assert result.value["created_at"] == "2023-10-27T10:00:00Z"
    assert isinstance(result.value["created_at"], str)
    assert result.value["items"] == [{"id": "row_1"}, {"id": "row_2"}]


def test_distill_value_uses_degraded_tier_for_json_prefix() -> None:
    result = distill_value('{"ok": true, "items": [1, 2, 3]} trailing diagnostic text')

    assert result.tier is TransformTier.DEGRADED
    assert result.complete is False
    assert result.value == {"items": [1, 2, 3], "ok": True}
    assert result.fallback_reason == "trailing_content_after_json_prefix"


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        pytest.param("plain prose", "scalar_only_parse", id="scalar-yaml"),
        pytest.param("{not valid", "parse_failed", id="failed-parse"),
        pytest.param('{"key": 1, "key": 2}', "ambiguous_duplicate_key", id="duplicate-json-key"),
        pytest.param("key: 1\nkey: 2\n", "ambiguous_duplicate_key", id="duplicate-yaml-key"),
        pytest.param('{"value": NaN}', "unsafe_non_finite_number", id="unsafe-json-number"),
        pytest.param(
            "source: &shared\n  value: 1\ncopy: *shared\n",
            "aliased_or_recursive",
            id="yaml-alias",
        ),
    ],
)
def test_distill_value_passes_through_untrusted_or_ambiguous_strings(payload: str, reason: str) -> None:
    result = distill_value(payload)

    assert result.value is payload
    assert result.tier is TransformTier.PASSTHROUGH
    assert result.complete is True
    assert result.fallback_reason == reason


def test_distill_value_passes_through_recursive_input() -> None:
    payload: dict[str, Any] = {"ok": True}
    payload["self"] = payload

    result = distill_value(payload)

    assert result.value is payload
    assert result.tier is TransformTier.PASSTHROUGH
    assert result.complete is True
    assert result.fallback_reason == "aliased_or_recursive"


@pytest.mark.asyncio
async def test_response_transformed_full_mode_bypasses_formatter_and_preserves_signature() -> None:
    formatter = Mock()

    @response_transformed(formatter=formatter)
    async def example_tool(query: str, verbosity: str = "concise") -> dict[str, Any]:
        return {"ok": True, "query": query, "body": "unchanged"}

    result = await example_tool("needle", verbosity="full")

    assert result == {"ok": True, "query": "needle", "body": "unchanged"}
    formatter.assert_not_called()
    assert example_tool.__name__ == "example_tool"
    assert str(inspect.signature(example_tool)) == "(query: 'str', verbosity: 'str' = 'concise') -> 'dict[str, Any]'"


@pytest.mark.asyncio
async def test_response_transformed_full_mode_still_applies_size_cap() -> None:
    formatter = Mock()

    @response_transformed(formatter=formatter)
    async def large_tool(*, verbosity: str = "concise") -> dict[str, Any]:
        return {"ok": True, "run_id": "run_123", "body": "x" * (MCP_MAX_RESPONSE_CHARS + 100)}

    result = await large_tool(verbosity="full")

    formatter.assert_not_called()
    assert result["_truncated"] is True
    assert result["ok"] is False
    assert result["error"]["code"] == "RESPONSE_TOO_LARGE"
    assert result["run_id"] == "run_123"


@pytest.mark.asyncio
async def test_response_transformed_runs_tool_formatter_before_generic_compaction() -> None:
    original = {"raw": "tool payload" + ("x" * 10_000)}

    def formatter(value: Any) -> TransformResult[Any]:
        assert value is original
        return TransformResult(
            value={
                "ok": True,
                "workflow_id": "wf_123",
                "selected_rows": [{"value": "x" * 500, "index": index} for index in range(9)],
            },
            tier=TransformTier.STRUCTURED,
            complete=False,
            fallback_reason="tool_summary",
        )

    @response_transformed(formatter=formatter, recovery_hint="Request the next page for all rows.")
    async def formatted_tool() -> dict[str, Any]:
        return original

    result = await formatted_tool()

    assert result["ok"] is True
    assert result["workflow_id"] == "wf_123"
    assert result["selected_rows"]["_length"] == 9
    assert result["selected_rows"]["_omitted_items"] == 4
    assert result["_response_distillation"] == {
        "complete": False,
        "tier": "structured",
        "recovery_hint": "Request the next page for all rows.",
        "fallback_reason": "tool_summary",
    }


@pytest.mark.asyncio
async def test_response_transformed_logs_metrics_without_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = Mock()
    monkeypatch.setattr(response_module, "LOG", logger)
    secret = "private-payload-value"

    @response_transformed()
    async def metrics_tool() -> dict[str, Any]:
        return {"ok": True, "details": f"{secret}-" + ("x" * 500)}

    await metrics_tool()

    logger.info.assert_called_once()
    call = logger.info.call_args
    assert call.args == ("mcp_response_distilled",)
    assert set(call.kwargs) == {
        "tool",
        "tier",
        "original_chars",
        "output_chars",
        "savings_percentage",
        "fallback_reason",
    }
    assert call.kwargs["tool"] == "metrics_tool"
    assert call.kwargs["tier"] == "structured"
    assert isinstance(call.kwargs["savings_percentage"], float)
    assert secret not in repr(call)


@pytest.mark.asyncio
async def test_input_marker_cannot_suppress_the_boundary_completeness_marker() -> None:
    payload = {
        "ok": True,
        "_response_distillation": {"complete": True, "source": "input"},
        "rows": [{"id": index, "body": "x" * 500} for index in range(8)],
    }

    @response_transformed()
    async def tool() -> dict[str, Any]:
        return payload

    result = await tool()

    assert result["_response_distillation"]["complete"] is False
    assert result["_response_distillation"] != payload["_response_distillation"]


@pytest.mark.asyncio
async def test_response_transformed_harvests_anchors_after_degraded_json_prefix() -> None:
    payload = {
        "ok": True,
        "data": {
            "result": json.dumps({"items": [{"body": "x" * 500} for _ in range(9)]})
            + ' diagnostic request_id="req-tail" https://host/recover',
        },
    }

    @response_transformed()
    async def degraded_tool() -> dict[str, Any]:
        return payload

    result = await degraded_tool()

    assert ["request_id", "req-tail"] in result["_response_anchors"]["values"]
    assert ["result", "https://host/recover"] in result["_response_anchors"]["values"]


@pytest.mark.asyncio
async def test_response_transformed_compacts_before_applying_cap_and_preserves_anchors() -> None:
    payload = {
        "ok": False,
        "error": {"code": "PARTIAL", "message": "Some records failed"},
        "workflow_id": "wf_123",
        "rows": [{"index": index, "body": ("x" * 30_000) + str(index)} for index in range(6)],
    }
    assert len(json.dumps(payload)) > MCP_MAX_RESPONSE_CHARS

    @response_transformed()
    async def large_structured_tool() -> dict[str, Any]:
        return payload

    result = await large_structured_tool()

    assert "_truncated" not in result
    assert result["ok"] is False
    assert result["error"] == payload["error"]
    assert result["workflow_id"] == "wf_123"
    assert result["rows"]["_length"] == 6
    assert result["_response_distillation"]["complete"] is False
    assert len(json.dumps(result, ensure_ascii=False)) < MCP_MAX_RESPONSE_CHARS


def test_yaml_scalars_stay_verbatim_strings() -> None:
    """PyYAML implements YAML 1.1 scalar coercion for times, booleans, numbers, and nulls.
    A distilled summary of free-form page text must keep those values as extracted."""
    lines = [
        "Departure: 10:30",
        "Duration: 1:45",
        "Confirmed: yes",
        "Code: 007",
        "NullValue: null",
        "UpperNullValue: NULL",
        "TildeValue: ~",
    ] + [f"field_{index}: value_{index}" for index in range(40)]
    result = distill_value("\n".join(lines))

    assert result.tier is not TransformTier.PASSTHROUGH
    assert result.value["Departure"] == "10:30"
    assert result.value["Duration"] == "1:45"
    assert result.value["Confirmed"] == "yes"
    assert result.value["Code"] == "007"
    assert result.value["NullValue"] == "null"
    assert result.value["UpperNullValue"] == "NULL"
    assert result.value["TildeValue"] == "~"


def test_explicit_yaml_scalar_tags_stay_verbatim_strings() -> None:
    lines = [
        "IntegerValue: !!int 007",
        "BooleanValue: !!bool yes",
        "FloatValue: !!float 1.20",
        "NullValue: !!null null",
    ] + [f"field_{index}: value_{index}" for index in range(40)]

    result = distill_value("\n".join(lines))

    assert result.tier is not TransformTier.PASSTHROUGH
    assert result.value["IntegerValue"] == "007"
    assert result.value["BooleanValue"] == "yes"
    assert result.value["FloatValue"] == "1.20"
    assert result.value["NullValue"] == "null"


def test_yaml_keys_colliding_after_resolver_stripping_pass_through() -> None:
    """With coercing resolvers stripped, `10:` and `"10":` both resolve to the string
    key "10"; the duplicate-key guard must fingerprint with the same loader that
    parses, or one value is silently overwritten."""
    result = distill_value('10: first\n"10": second\nother: keep')

    assert result.tier is TransformTier.PASSTHROUGH
    assert result.fallback_reason == "ambiguous_duplicate_key"
    assert result.value == '10: first\n"10": second\nother: keep'


def test_yaml_comment_syntax_passes_through_verbatim() -> None:
    """YAML drops `#`-comments, so parsing prose like an address would truncate the
    scalar mid-value while reporting complete=True. Such text must pass through."""
    text = "Address: 500 Main St #204\nCity: Springfield\nZip: 02139"
    result = distill_value(text)

    assert result.tier is TransformTier.PASSTHROUGH
    assert result.fallback_reason == "yaml_comment_ambiguity"
    assert result.value == text


def test_anchor_walk_refuses_yaml_alias_bombs() -> None:
    alias_bomb = "base: &base [x, y, z]\nexpanded: [" + ", ".join("*base" for _ in range(2_000)) + "]"

    containers, _ = response_module._structured_container(alias_bomb)
    anchors = response_module._response_anchors({"body": alias_bomb})

    assert containers == []
    assert anchors["values"] == []


def test_anchor_scan_is_bounded_for_large_brace_heavy_text() -> None:
    containers, remainder = response_module._structured_container("{" * 70_000)

    assert containers == []
    assert len(remainder) == response_module._MAX_ANCHOR_SCAN_CHARS == 64_000


def test_extraction_default_verbosity_supports_full_and_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    env_name = "SKYVERN_MCP_EXTRACTION_DEFAULT_VERBOSITY"

    assert response_module.extraction_default_verbosity({env_name: "full"}) == "full"
    assert response_module.extraction_default_verbosity({env_name: "summary"}) == "summary"
    with pytest.raises(ValueError, match="must be 'full' or 'summary'"):
        response_module.extraction_default_verbosity({env_name: "compact"})

    # The default is read from the environment once, at import; run the module's source again under the env
    # instead of paying a fresh interpreter's import of the whole browser tool module.
    monkeypatch.setenv(env_name, "summary")
    spec = importlib.util.spec_from_file_location("_extraction_verbosity_probe", response_module.__file__)
    assert spec is not None and spec.loader is not None
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    assert probe.EXTRACTION_DEFAULT_VERBOSITY == "summary"

    # Each extraction-class tool's default must be that constant itself; a literal in a signature would ignore the env.
    browser_spec = importlib.util.find_spec("skyvern.cli.mcp_tools.browser")
    assert browser_spec is not None and browser_spec.origin is not None
    browser_tree = ast.parse(Path(browser_spec.origin).read_text(encoding="utf-8"))
    imported = {
        alias.name
        for node in browser_tree.body
        if isinstance(node, ast.ImportFrom) and node.level == 1 and node.module == "response"
        for alias in node.names
    }
    tools = {
        node.name: node
        for node in browser_tree.body
        if isinstance(node, ast.AsyncFunctionDef) and node.name in response_module.EXTRACTION_TOOL_NAMES
    }
    assert set(tools) == set(response_module.EXTRACTION_TOOL_NAMES)
    for name, tool in tools.items():
        positional = [*tool.args.posonlyargs, *tool.args.args]
        defaults = {
            arg.arg: value
            for arg, value in [
                *zip(positional[len(positional) - len(tool.args.defaults) :], tool.args.defaults),
                *zip(tool.args.kwonlyargs, tool.args.kw_defaults),
            ]
            if value is not None
        }
        default = defaults.get("verbosity")
        assert isinstance(default, ast.Name) and default.id == "EXTRACTION_DEFAULT_VERBOSITY", name
    assert "EXTRACTION_DEFAULT_VERBOSITY" in imported

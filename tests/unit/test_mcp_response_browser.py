"""Tests for evaluate/extract MCP response distillation."""

from __future__ import annotations

import json
from copy import deepcopy
from typing import Any
from unittest.mock import AsyncMock

import pytest

from skyvern.cli.core.result import BrowserContext
from skyvern.cli.mcp_tools import browser as mcp_browser
from skyvern.cli.mcp_tools.response import MCP_MAX_RESPONSE_CHARS, response_transformed
from skyvern.cli.mcp_tools.response_browser import format_browser_response
from skyvern.cli.mcp_tools.response_distillation import TransformTier
from tests.unit._mcp_browser_fakes import make_mock_page, patch_get_page


def _size(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, default=str))


def _envelope(key: str, value: Any) -> dict[str, Any]:
    return {
        "ok": True,
        "action": f"skyvern_{'evaluate' if key == 'result' else 'extract'}",
        "data": {key: value, "sdk_equivalent": "unchanged()", "other": {"keep": True}},
        "artifacts": [],
        "warnings": ["keep this warning"],
        "error": None,
    }


def test_format_evaluate_nested_array_preserves_envelope_and_does_not_mutate() -> None:
    payload = _envelope(
        "result",
        {
            "title": "Synthetic catalog",
            "rows": [
                {"row_id": f"row_{index}", "cells": [f"cell-{index}-{column}" * 80 for column in range(8)]}
                for index in range(12)
            ],
        },
    )
    before = deepcopy(payload)

    transformed = format_browser_response(payload)

    assert payload == before
    assert transformed.tier is TransformTier.STRUCTURED
    assert transformed.complete is False
    assert transformed.value["ok"] is True
    assert transformed.value["warnings"] == payload["warnings"]
    assert transformed.value["error"] is None
    assert transformed.value["data"]["sdk_equivalent"] == "unchanged()"
    assert transformed.value["data"]["other"] == {"keep": True}
    summary = transformed.value["data"]["result"]
    assert summary["title"] == "Synthetic catalog"
    assert summary["rows"]["_length"] == 12
    assert len(summary["rows"]["_examples"]) == 5
    assert _size(summary) <= _size(payload["data"]["result"])


@pytest.mark.parametrize(("key", "value"), [("result", None), ("extracted", None), ("result", 42), ("extracted", True)])
def test_format_preserves_none_and_small_scalars(key: str, value: Any) -> None:
    response = _envelope(key, value)

    transformed = format_browser_response(response)

    assert transformed.tier is TransformTier.PASSTHROUGH
    assert transformed.value is response
    assert transformed.value["data"][key] is value


@pytest.mark.asyncio
async def test_wrapped_evaluate_defaults_to_full_and_summary_is_opt_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw = [{"index": index, "body": "browser value " * 100} for index in range(12)]
    page = make_mock_page()
    page.evaluate = AsyncMock(return_value=raw)
    patch_get_page(monkeypatch, mcp_browser, page, BrowserContext(mode="cloud_session", session_id="pbs_test"))
    wrapped = response_transformed(
        formatter=format_browser_response,
        recovery_hint='Retry with verbosity="full" to recover the raw value (subject to the response-size cap).',
    )(mcp_browser.skyvern_evaluate)

    full = await wrapped(expression="document.querySelectorAll('*')")
    summary = await wrapped(expression="document.querySelectorAll('*')", verbosity="summary")

    assert full["data"]["result"] == raw
    assert "_response_distillation" not in full
    assert summary["data"]["result"]["_length"] == 12
    assert summary["_response_distillation"]["complete"] is False
    assert "verbosity" in summary["_response_distillation"]["recovery_hint"]


@pytest.mark.asyncio
async def test_inline_screenshot_and_final_url_survive_distillation_byte_exact() -> None:
    inline_base64 = "iVBORw0KGgo" + "A" * 10_000
    final_url = "https://example.test/final?" + "&".join(f"parameter_{index}=value_{index}" for index in range(40))
    raw = _envelope(
        "extracted", {"records": [{"id": index, "details": "extracted value " * 1_000} for index in range(10)]}
    )
    raw["action"] = "skyvern_extract_and_screenshot"
    raw["data"]["url"] = final_url
    raw["data"]["screenshot"] = {"data": inline_base64, "format": "png", "width": 1280, "height": 720}
    raw["artifacts"] = [{"kind": "screenshot", "path": "/tmp/shot.png", "mime": "image/png"}]
    assert _size(raw) > MCP_MAX_RESPONSE_CHARS

    async def tool() -> dict[str, Any]:
        return raw

    wrapped = response_transformed(formatter=format_browser_response)(tool)
    result = await wrapped()

    assert result["data"]["url"] == final_url
    assert result["data"]["screenshot"]["data"] == inline_base64
    assert result["artifacts"] == raw["artifacts"]
    assert "_response_distillation" in result
    assert result["data"]["extracted"] != raw["data"]["extracted"]


@pytest.mark.asyncio
async def test_formatter_exception_falls_back_to_raw_response_and_cap() -> None:
    """A transform failure must never break a successful tool call: the raw response
    falls through (capped), with no exception escaping the decorator."""

    def exploding_formatter(response: Any) -> Any:
        raise ValueError("formatter bug")

    raw = {"ok": True, "data": {"value": 7}}

    async def tool() -> dict[str, Any]:
        return raw

    wrapped = response_transformed(formatter=exploding_formatter)(tool)
    result = await wrapped()

    assert result == raw

"""Tests for MCP page JS error tool (skyvern_get_errors) and pageerror hook."""

from __future__ import annotations

import time
from collections import deque
from unittest.mock import AsyncMock

import pytest

from skyvern.cli.core.result import BrowserContext
from skyvern.cli.mcp_tools import inspection as mcp_inspection
from tests.unit._mcp_browser_fakes import make_mock_page as _make_mock_page
from tests.unit._mcp_browser_fakes import make_session_state as _make_session_state
from tests.unit._mcp_browser_fakes import patch_get_page

# ═══════════════════════════════════════════════════
# pageerror hook registration
# ═══════════════════════════════════════════════════


# ═══════════════════════════════════════════════════
# skyvern_get_errors — happy path
# ═══════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_get_errors_clear(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _make_mock_page()
    ctx = BrowserContext(mode="local")
    patch_get_page(monkeypatch, mcp_inspection, page, ctx)

    errors = deque(maxlen=1000)
    errors.append({"message": "Error 1", "timestamp": time.time(), "page_url": "https://example.com", "tab_id": "1"})
    errors.append({"message": "Error 2", "timestamp": time.time(), "page_url": "https://example.com", "tab_id": "1"})
    state = _make_session_state(page_errors=errors)
    monkeypatch.setattr(mcp_inspection, "get_current_session", lambda: state)
    monkeypatch.setattr("skyvern.cli.core.session_manager.is_stateless_http_mode", lambda: False)

    result = await mcp_inspection.skyvern_get_errors(clear=True)

    assert result["ok"] is True
    assert result["data"]["count"] == 2
    assert len(state.page_errors) == 0


@pytest.mark.asyncio
async def test_get_errors_clear_with_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    page = _make_mock_page()
    ctx = BrowserContext(mode="local")
    patch_get_page(monkeypatch, mcp_inspection, page, ctx)

    errors = deque(maxlen=1000)
    errors.append(
        {"message": "TypeError: null", "timestamp": time.time(), "page_url": "https://example.com", "tab_id": "1"}
    )
    errors.append(
        {"message": "ReferenceError: x", "timestamp": time.time(), "page_url": "https://example.com", "tab_id": "1"}
    )
    state = _make_session_state(page_errors=errors)
    monkeypatch.setattr(mcp_inspection, "get_current_session", lambda: state)
    monkeypatch.setattr("skyvern.cli.core.session_manager.is_stateless_http_mode", lambda: False)

    result = await mcp_inspection.skyvern_get_errors(text="TypeError", clear=True)

    assert result["ok"] is True
    assert result["data"]["count"] == 1
    # Only the matched one was removed; the other remains
    assert len(state.page_errors) == 1
    assert "ReferenceError" in state.page_errors[0]["message"]


# ═══════════════════════════════════════════════════
# skyvern_get_errors — error cases
# ═══════════════════════════════════════════════════


@pytest.mark.asyncio
async def test_get_errors_no_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    from skyvern.cli.mcp_tools._session import BrowserNotAvailableError

    monkeypatch.setattr(mcp_inspection, "get_page", AsyncMock(side_effect=BrowserNotAvailableError()))
    monkeypatch.setattr("skyvern.cli.core.session_manager.is_stateless_http_mode", lambda: False)

    result = await mcp_inspection.skyvern_get_errors()
    assert result["ok"] is False


@pytest.mark.asyncio
async def test_get_errors_stateless_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("skyvern.cli.core.session_manager.is_stateless_http_mode", lambda: True)

    result = await mcp_inspection.skyvern_get_errors()
    assert result["ok"] is False
    assert "stateless" in result["error"]["message"].lower()

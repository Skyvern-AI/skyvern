"""Tests for AgentFunction._maybe_close_magic_link_page fallback."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from skyvern.forge.agent_functions import AgentFunction


def _make_task(task_id: str = "tsk_test") -> MagicMock:
    task = MagicMock()
    task.task_id = task_id
    return task


def _make_page(*, closed: bool = False, inner_text: str = "") -> MagicMock:
    page = MagicMock()
    page.is_closed.return_value = closed
    page.url = "https://example.com/confirmation"
    page.inner_text = AsyncMock(return_value=inner_text)
    page.close = AsyncMock()
    return page


def _make_context(task_id: str, page: MagicMock | None, *, has_page: bool | None = None) -> MagicMock:
    ctx = MagicMock()
    ctx.magic_link_pages = {task_id: page} if page else {}
    # Default: has_page = True if page is provided and not closed
    if has_page is None:
        has_page = page is not None and not page.is_closed()
    ctx.has_magic_link_page.return_value = has_page
    return ctx


@pytest.mark.asyncio
async def test_no_context() -> None:
    """Should return silently when no SkyvernContext exists."""
    agent_fn = AgentFunction()
    with patch("skyvern.forge.agent_functions.skyvern_context") as mock_ctx:
        mock_ctx.current.return_value = None
        await agent_fn._maybe_close_magic_link_page(_make_task())
    # No exception raised


@pytest.mark.asyncio
async def test_no_magic_link_page() -> None:
    """Should return silently when no magic link page is tracked for this task."""
    agent_fn = AgentFunction()
    ctx = _make_context("tsk_test", None)
    with patch("skyvern.forge.agent_functions.skyvern_context") as mock_ctx:
        mock_ctx.current.return_value = ctx
        await agent_fn._maybe_close_magic_link_page(_make_task())


@pytest.mark.asyncio
async def test_inner_text_failure() -> None:
    """Should skip auto-close when reading page text fails."""
    agent_fn = AgentFunction()
    page = _make_page()
    page.inner_text = AsyncMock(side_effect=Exception("page crashed"))
    ctx = _make_context("tsk_test", page)
    with patch("skyvern.forge.agent_functions.skyvern_context") as mock_ctx:
        mock_ctx.current.return_value = ctx
        await agent_fn._maybe_close_magic_link_page(_make_task())
    assert "tsk_test" in ctx.magic_link_pages
    page.close.assert_not_called()

"""Final extraction reuses results only within the same workflow run."""

import asyncio
from collections import OrderedDict
from unittest.mock import AsyncMock, MagicMock

from skyvern.forge.sdk.cache import extraction_cache
from skyvern.webeye.actions import handler
from tests.unit.test_extract_information_retry_bypass import (
    _make_scraped_page,
    _make_task,
    _stub_handler_dependencies,
)


def test_same_workflow_reextracts_in_new_run(monkeypatch) -> None:
    """A later run must see fresh extraction instead of the prior run's result."""
    calls: list[int] = []
    _stub_handler_dependencies(monkeypatch, calls, "same-key")
    monkeypatch.setattr(extraction_cache, "_CACHE", OrderedDict())

    unexpected_hooks: list[str] = []

    class LocalExtractionFunctions:
        collect_virtualized_grid_rows = AsyncMock(return_value=None)
        should_shadow_extraction_cache_hit = AsyncMock(return_value=False)

        def __getattr__(self, name: str) -> None:
            unexpected_hooks.append(name)
            raise AttributeError(name)

    monkeypatch.setattr(handler.app, "AGENT_FUNCTION", LocalExtractionFunctions())

    async def model(**_kwargs):
        calls.append(1)
        return {"docs": [f"fresh-{len(calls)}.pdf"]}

    monkeypatch.setattr(handler.LLMAPIHandlerFactory, "get_override_llm_api_handler", lambda *_args, **_kwargs: model)

    async def extract(run_id: str):
        return await handler.extract_information_for_navigation_goal(
            task=_make_task(run_id, workflow_permanent_id="wpid_test"),
            step=MagicMock(retry_index=0),
            scraped_page=_make_scraped_page(),
            page=MagicMock(),
        )

    first = asyncio.run(extract("wr_first"))
    repeat = asyncio.run(extract("wr_first"))
    assert first.scraped_data == repeat.scraped_data == {"docs": ["fresh-1.pdf"]}
    assert calls == [1]

    next_run = asyncio.run(extract("wr_second"))
    assert next_run.scraped_data == {"docs": ["fresh-2.pdf"]}
    assert calls == [1, 1]
    assert unexpected_hooks == []

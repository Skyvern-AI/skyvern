"""Summary extraction caches within a run and recomputes for a new run."""

import asyncio
from collections import OrderedDict
from unittest.mock import MagicMock

from skyvern.forge import agent as agent_module


def test_summary_is_cached_only_within_run(monkeypatch) -> None:
    """Exercise the real result cache through the extract-action entry point."""
    calls = 0
    unexpected_hooks: list[str] = []

    class LocalSummaryFunctions:
        def __getattr__(self, name: str) -> None:
            unexpected_hooks.append(name)
            raise AttributeError(name)

    async def fake_llm(**kwargs):
        nonlocal calls
        calls += 1
        return {"summary": f"fresh-{calls}"}

    monkeypatch.setattr(agent_module.extraction_cache, "_CACHE", OrderedDict())
    monkeypatch.setattr(agent_module.app, "EXTRACTION_LLM_API_HANDLER", fake_llm)
    monkeypatch.setattr(agent_module.app, "AGENT_FUNCTION", LocalSummaryFunctions())

    def extract(run_id: str):
        context = MagicMock(tz_info=None, workflow_run_id=run_id, workflow_permanent_id="wpid_test")
        monkeypatch.setattr(agent_module.skyvern_context, "ensure_context", lambda: context)
        task = MagicMock(
            data_extraction_goal="Extract documents",
            extracted_information_schema={"type": "object"},
            workflow_run_id=run_id,
            workflow_permanent_id="wpid_test",
            workflow_system_prompt=None,
            organization_id="o_test",
            task_id="tsk_test",
        )
        return asyncio.run(
            agent_module.ForgeAgent.create_extract_action(
                task=task, step=MagicMock(step_id="stp_test", order=0), scraped_page=MagicMock()
            )
        )

    assert extract("wr_first").reasoning == "fresh-1"
    assert extract("wr_first").reasoning == "fresh-1"
    assert extract("wr_second").reasoning == "fresh-2"
    assert calls == 2
    assert unexpected_hooks == []

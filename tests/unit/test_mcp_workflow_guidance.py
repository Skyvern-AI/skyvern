from __future__ import annotations

import pytest

from skyvern.cli.mcp_tools import mcp


@pytest.mark.asyncio
async def test_expected_prompts_registered() -> None:
    prompts = await mcp.list_prompts()
    prompt_names = {prompt.name for prompt in prompts}
    # Deliberately additive-only: this guards that core prompts remain
    # registered without breaking when new prompts are introduced later.
    assert {"build_workflow", "debug_automation", "extract_data", "qa_test"} <= prompt_names

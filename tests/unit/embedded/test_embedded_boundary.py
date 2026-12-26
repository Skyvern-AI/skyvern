"""Regression tests for the embedded mode bootstrap boundary.

They do NOT require an LLM key or Playwright — they test infrastructure only.
"""

import subprocess
import sys

import pytest


@pytest.mark.asyncio
async def test_unique_llm_key_no_collision() -> None:
    """Sequential clients (create -> close -> create again) each register their own LLM key and drop it on close."""
    from skyvern import Skyvern
    from skyvern.config import settings
    from skyvern.forge.sdk.api.llm.config_registry import LLMConfigRegistry
    from skyvern.forge.sdk.api.llm.models import LLMConfig

    config = LLMConfig(
        model_name="gpt-4o-mini",
        required_env_vars=[],
        supports_vision=True,
        add_assistant_prefix=False,
    )

    skyvern1 = Skyvern.local(use_in_memory_db=True, llm_config=config)
    try:
        await skyvern1.get_workflows()
        llm_key = settings.LLM_KEY
        assert llm_key.startswith("CUSTOM_LLM_")
        assert LLMConfigRegistry.is_registered(llm_key)
    finally:
        await skyvern1.aclose()
    assert not LLMConfigRegistry.is_registered(llm_key)

    # The slot is free again, and the second client boots lazily on its first request with a key of its own.
    skyvern2 = Skyvern.local(use_in_memory_db=True, llm_config=config)
    try:
        await skyvern2.get_workflows()
        second_key = settings.LLM_KEY
        assert second_key.startswith("CUSTOM_LLM_") and second_key != llm_key
        assert LLMConfigRegistry.is_registered(second_key)
    finally:
        await skyvern2.aclose()
    assert not LLMConfigRegistry.is_registered(second_key)
    # aclose() must be idempotent.
    await skyvern2.aclose()


@pytest.mark.asyncio
async def test_second_client_fails_fast() -> None:
    """Creating a second embedded client WHILE the first is still open raises."""
    from skyvern import Skyvern

    skyvern1 = Skyvern.local(use_in_memory_db=True)
    try:
        with pytest.raises(RuntimeError, match="already active"):
            Skyvern.local(use_in_memory_db=True)
    finally:
        await skyvern1.aclose()


def test_local_starts_without_server_only_packages() -> None:
    """skyvern[local] does not install openai-agents or fastmcp, so starting up must not import them."""
    script = """
import sys

sys.modules["agents"] = None
sys.modules["fastmcp"] = None
from skyvern import Skyvern

Skyvern.local(use_in_memory_db=True)
"""
    subprocess.run([sys.executable, "-c", script], check=True, timeout=120)

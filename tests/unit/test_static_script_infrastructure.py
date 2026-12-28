"""Tests for static script infrastructure: mode='direct', BLOCK_MAP resolution, nativeSel."""

from __future__ import annotations

import types
from unittest.mock import MagicMock

import pytest

# ---------------------------------------------------------------------------
# nativeSel (JavaScript helper) — test via a Python reimplementation
# ---------------------------------------------------------------------------


def _native_sel(sel: str | None) -> str | None:
    """Python reimplementation of nativeSel() from the platform form fields JS extension."""
    import re

    if not sel:
        return None
    result = re.sub(r":visible", "", sel)
    result = re.sub(r':has-text\("[^"]*"\)', "", result)
    return result.strip() or None


class TestNativeSel:
    def test_no_pseudo_selectors(self) -> None:
        assert _native_sel('input[type="text"]') == 'input[type="text"]'


# ---------------------------------------------------------------------------
# BLOCK_MAP resolution logic
# ---------------------------------------------------------------------------


class TestBlockMapResolution:
    """Test the BLOCK_MAP matching logic from ensure_static_script."""

    def _resolve(
        self,
        blocks: list[tuple[str, str]],
        module_attrs: list[str],
        block_map: dict[str, str],
    ) -> dict[str, str]:
        """Simulate the BLOCK_MAP resolution loop from agent_functions.py.

        Args:
            blocks: List of (label, block_type) tuples
            module_attrs: Function names available on the module
            block_map: The BLOCK_MAP dict

        Returns:
            Dict mapping block_label -> cache_key
        """
        result: dict[str, str] = {}
        module = types.ModuleType("test_module")
        for attr in module_attrs:
            setattr(module, attr, lambda: None)

        for label, block_type in blocks:
            if not label:
                continue
            if hasattr(module, label):
                cache_key = label
            else:
                cache_key = block_map.get(block_type, None)
            if not cache_key or not hasattr(module, cache_key):
                continue
            result[label] = cache_key
        return result

    def test_no_label_skipped(self) -> None:
        result = self._resolve(
            blocks=[("", "login")],
            module_attrs=["create_account"],
            block_map={"login": "create_account"},
        )
        assert result == {}


# ---------------------------------------------------------------------------
# mode="direct" on click() and fill()
# ---------------------------------------------------------------------------


class TestModeDirectClick:
    """Test that mode='direct' short-circuits before backward compat / validation."""

    @pytest.mark.asyncio
    async def test_direct_click_requires_selector(self) -> None:
        from skyvern.core.script_generations.skyvern_page import SkyvernPage

        page = MagicMock()
        skyvern_page = SkyvernPage.__new__(SkyvernPage)
        skyvern_page.page = page

        with pytest.raises(ValueError, match="mode='direct' requires a selector"):
            await skyvern_page.click(mode="direct")

    @pytest.mark.asyncio
    async def test_direct_fill_requires_selector(self) -> None:
        from skyvern.core.script_generations.skyvern_page import SkyvernPage

        page = MagicMock()
        skyvern_page = SkyvernPage.__new__(SkyvernPage)
        skyvern_page.page = page

        with pytest.raises(ValueError, match="mode='direct' requires a selector"):
            await skyvern_page.fill(value="test", mode="direct")

    @pytest.mark.asyncio
    async def test_direct_fill_requires_value(self) -> None:
        from skyvern.core.script_generations.skyvern_page import SkyvernPage

        page = MagicMock()
        skyvern_page = SkyvernPage.__new__(SkyvernPage)
        skyvern_page.page = page

        with pytest.raises(ValueError, match="mode='direct' requires a value"):
            await skyvern_page.fill(selector="input", mode="direct")


# ---------------------------------------------------------------------------
# Consecutive validation failure limit
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Stale static-pin block migration: cache_key extraction from run_signature
# ---------------------------------------------------------------------------


class TestRunSignatureCacheKey:
    """A static (marker) pin re-imports the live platform module, so a persisted
    block whose cache_key the module no longer defines must be detectable and
    dropped — otherwise it runs the agent with the placeholder goal
    ``Static script: <cache_key>`` instead of the block's real prompt."""

    def test_extracts_cache_key_from_run_task_signature(self) -> None:
        from skyvern.forge.sdk.workflow.service import _run_signature_cache_key

        signature = (
            "await skyvern.run_task(\n"
            "    label = 'Ensure Account',\n"
            "    cache_key = 'create_account',\n"
            "    prompt = 'Static script: create_account',\n"
            ")"
        )
        assert _run_signature_cache_key(signature) == "create_account"

    def test_extracts_double_quoted_cache_key(self) -> None:
        from skyvern.forge.sdk.workflow.service import _run_signature_cache_key

        assert _run_signature_cache_key('await skyvern.run_task(cache_key="fill_application")') == "fill_application"

    def test_returns_none_without_cache_key_kwarg(self) -> None:
        from skyvern.forge.sdk.workflow.service import _run_signature_cache_key

        assert _run_signature_cache_key("await skyvern.fill_application(page, context)") is None

    def test_returns_none_for_empty_signature(self) -> None:
        from skyvern.forge.sdk.workflow.service import _run_signature_cache_key

        assert _run_signature_cache_key(None) is None
        assert _run_signature_cache_key("") is None

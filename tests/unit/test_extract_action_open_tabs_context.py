"""Tests for the open-tabs context section and CLOSE_PAGE gate in extract-action prompts."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from skyvern.forge.agent import ForgeAgent
from skyvern.forge.prompts import prompt_engine
from skyvern.webeye.utils.page import build_open_tabs_context

_BASE_KWARGS: dict[str, Any] = {
    "navigation_goal": "close the stuck tab and continue",
    "navigation_payload_str": "{}",
    "starting_url": "https://example.test/start",
    "current_url": "https://example.test/form",
    "data_extraction_goal": None,
    "action_history": "[]",
    "error_code_mapping_str": None,
    "local_datetime": "2026-05-14T00:00:00Z",
    "verification_code_check": False,
    "complete_criterion": None,
    "terminate_criterion": None,
    "recent_dialog_messages_str": None,
    "elements": "<html></html>",
}


class TestClosePageGate:
    @pytest.mark.parametrize("template", ["extract-action", "extract-action-static"])
    def test_close_page_shown_when_enabled(self, template: str) -> None:
        rendered = prompt_engine.load_prompt(
            template,
            show_close_page_action=True,
            open_tabs_context="Tab 0: https://a.test\nTab 1 [current]: https://b.test",
            **_BASE_KWARGS,
        )
        assert '"CLOSE_PAGE"' in rendered
        assert "closes the current tab" in rendered.lower()
        # close-by-index is documented even when SWITCH_TAB is unavailable
        assert "tab_index" in rendered

    @pytest.mark.parametrize("template", ["extract-action", "extract-action-static"])
    def test_no_close_page_when_disabled(self, template: str) -> None:
        rendered = prompt_engine.load_prompt(
            template,
            show_close_page_action=False,
            open_tabs_context=None,
            **_BASE_KWARGS,
        )
        assert '"CLOSE_PAGE"' not in rendered


class TestCacheVariant:
    def test_cp_tag_present_when_close_page_enabled(self) -> None:
        result = ForgeAgent._build_extract_action_cache_variant(
            verification_code_check=False,
            show_close_page_action=True,
            complete_criterion=None,
        )
        assert "cp" in result

    def test_cp_tag_absent_when_close_page_disabled(self) -> None:
        result = ForgeAgent._build_extract_action_cache_variant(
            verification_code_check=False,
            show_close_page_action=False,
            complete_criterion=None,
        )
        assert "cp" not in result

    def test_std_when_no_flags(self) -> None:
        result = ForgeAgent._build_extract_action_cache_variant(
            verification_code_check=False,
            show_close_page_action=False,
            complete_criterion=None,
        )
        assert result == "std"

    def test_vc_and_cp_combined(self) -> None:
        result = ForgeAgent._build_extract_action_cache_variant(
            verification_code_check=True,
            show_close_page_action=True,
            complete_criterion=None,
        )
        assert "vc" in result
        assert "cp" in result

    def test_complete_criterion_variant_keys_on_presence_only(self) -> None:
        first = ForgeAgent._build_extract_action_cache_variant(
            verification_code_check=False,
            show_close_page_action=False,
            complete_criterion="The first outcome is visible",
        )
        second = ForgeAgent._build_extract_action_cache_variant(
            verification_code_check=False,
            show_close_page_action=False,
            complete_criterion="A different outcome is visible",
        )
        absent = ForgeAgent._build_extract_action_cache_variant(
            verification_code_check=False,
            show_close_page_action=False,
            complete_criterion=None,
        )

        assert first == second
        assert first != absent

    def test_guidance_text_has_a_stable_collision_resistant_tag(self) -> None:
        first = ForgeAgent._build_extract_action_cache_variant(
            verification_code_check=False,
            show_close_page_action=False,
            complete_criterion=None,
            extra_action_guidance="Use verification method A.",
        )
        repeated = ForgeAgent._build_extract_action_cache_variant(
            verification_code_check=False,
            show_close_page_action=False,
            complete_criterion=None,
            extra_action_guidance="Use verification method A.",
        )
        second = ForgeAgent._build_extract_action_cache_variant(
            verification_code_check=False,
            show_close_page_action=False,
            complete_criterion=None,
            extra_action_guidance="Use verification method B.",
        )

        assert first == repeated
        assert first.startswith("g")
        assert len(first) == 9
        assert first != second


class TestTabCacheVariant:
    def test_nt_and_st_tags_present_when_enabled(self) -> None:
        result = ForgeAgent._build_extract_action_cache_variant(
            verification_code_check=False,
            show_close_page_action=False,
            complete_criterion=None,
            show_new_tab_action=True,
            show_switch_tab_action=True,
        )
        assert "nt" in result
        assert "st" in result

    def test_tab_tags_absent_by_default(self) -> None:
        result = ForgeAgent._build_extract_action_cache_variant(
            verification_code_check=False,
            show_close_page_action=False,
            complete_criterion=None,
        )
        assert result == "std"


class TestBuildOpenTabsContext:
    @pytest.mark.asyncio
    async def test_handles_title_failure_gracefully(self) -> None:
        page0 = MagicMock()
        page0.url = "https://example.test/main"
        page0.title = AsyncMock(side_effect=Exception("page crashed"))

        page1 = MagicMock()
        page1.url = "https://example.test/viewer"
        page1.title = AsyncMock(return_value="Viewer")

        browser_state = MagicMock()
        browser_state.list_valid_pages = AsyncMock(return_value=[page0, page1])

        result = await build_open_tabs_context(browser_state, page1)
        assert result is not None
        assert "Tab 0: https://example.test/main" in result
        assert "(Main Page)" not in result
        assert "Tab 1 [current]: https://example.test/viewer (Viewer)" in result

"""Tests for the flag-gated stable-prefix ordering of extract-action prompts (SKY-9983)."""

from typing import Any

import pytest

from skyvern.forge.prompts import prompt_engine

_BASE_KWARGS: dict[str, Any] = {
    "navigation_goal": "goal-sentinel",
    "navigation_payload_str": "payload-sentinel",
    "starting_url": "https://start.test",
    "current_url": "https://current.test/page",
    "data_extraction_goal": None,
    "action_history": "history-sentinel",
    "error_code_mapping_str": None,
    "local_datetime": "2026-08-02T00:00:00Z",
    "verification_code_check": False,
    "complete_criterion": None,
    "terminate_criterion": None,
    "elements": "elements-sentinel",
    "recent_dialog_messages_str": "dialog-sentinel",
    "open_tabs_context": "tabs-sentinel",
    "show_close_page_action": True,
    "show_switch_tab_action": True,
}

TEMPLATES = ["extract-action", "extract-action-dynamic"]


def _render(template: str, **overrides: Any) -> str:
    return prompt_engine.load_prompt(template, **{**_BASE_KWARGS, **overrides})


@pytest.mark.parametrize("template", TEMPLATES)
class TestDefaultOrdering:
    def test_flag_false_matches_flag_absent(self, template: str) -> None:
        assert _render(template) == _render(template, stable_prefix_ordering=False)


@pytest.mark.parametrize("template", TEMPLATES)
class TestStablePrefixOrdering:
    def test_elements_render_before_per_step_sections(self, template: str) -> None:
        rendered = _render(template, stable_prefix_ordering=True)
        elements_at = rendered.index("elements-sentinel")
        assert rendered.index("Current URL: https://current.test/page") < elements_at
        assert elements_at < rendered.index("history-sentinel")
        assert elements_at < rendered.index("dialog-sentinel")
        assert elements_at < rendered.index("tabs-sentinel")

    def test_untrusted_values_stay_inside_delimiters(self, template: str) -> None:
        rendered = _render(
            template,
            stable_prefix_ordering=True,
            complete_criterion="criterion-sentinel",
            complete_criterion_is_untrusted=True,
        )
        begin = rendered.index("BEGIN_UNTRUSTED_WEB_PAGE_DATA")
        end = rendered.index("END_UNTRUSTED_WEB_PAGE_DATA")
        for sentinel in (
            "criterion-sentinel",
            "https://current.test/page",
            "elements-sentinel",
            "history-sentinel",
            "dialog-sentinel",
            "tabs-sentinel",
        ):
            assert begin < rendered.index(sentinel) < end, sentinel

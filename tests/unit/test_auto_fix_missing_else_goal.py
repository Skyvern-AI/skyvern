"""Tests for ``_auto_fix_missing_else`` goal-required behavior."""

from __future__ import annotations

import pytest

from skyvern.services.script_reviewer import AutoFixMissingElseGoalError, ScriptReviewer

CLASSIFY_NO_ELSE_CODE = """
async def block_fn(page, context):
    state = await page.classify(options={"a": "page A"})
    if state == "a":
        await page.click(selector="#a-button")
"""


class TestAutoFixMissingElseGoal:
    def setup_method(self) -> None:
        self.reviewer = ScriptReviewer()

    def test_raises_on_missing_goal_when_else_needs_injection(self) -> None:
        with pytest.raises(AutoFixMissingElseGoalError):
            self.reviewer._auto_fix_missing_else(CLASSIFY_NO_ELSE_CODE, None)

    def test_raises_on_empty_string_goal(self) -> None:
        with pytest.raises(AutoFixMissingElseGoalError):
            self.reviewer._auto_fix_missing_else(CLASSIFY_NO_ELSE_CODE, "")

    def test_real_goal_threaded_into_injected_else(self) -> None:
        fixed = self.reviewer._auto_fix_missing_else(
            CLASSIFY_NO_ELSE_CODE,
            "Click the A button on the search results page",
        )
        assert fixed is not None
        assert "else:" in fixed
        assert "page.element_fallback" in fixed
        assert "Click the A button on the search results page" in fixed
        # And the placeholder string must NOT appear.
        assert "Complete the navigation task for this block" not in fixed

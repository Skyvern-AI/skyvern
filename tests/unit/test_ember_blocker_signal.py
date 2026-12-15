from __future__ import annotations

import pytest

from skyvern.forge.sdk.ember.blocker_signal import (
    _LEAK_DENY_TOKENS,
    BlockerKind,
    EmberToolBlockerSignal,
    assert_clean_user_facing_text,
    contains_internal_machinery_leak,
    maybe_clear_blocker_signal_on_tool_success,
)


def _make(
    *,
    kind: BlockerKind = "authority_denied",
    cleared_by_tools: frozenset[str] = frozenset(),
    internal_reason_code: str = "some_reason",
    blocked_tool: str = "update_workflow",
    renders_final_reply: bool = True,
) -> EmberToolBlockerSignal:
    return EmberToolBlockerSignal(
        blocker_kind=kind,
        agent_steering_text="Take this recovery step.",
        user_facing_reason="I couldn't do that on this turn.",
        recovery_hint="report_blocker_to_user",
        cleared_by_tools=cleared_by_tools,
        internal_reason_code=internal_reason_code,
        blocked_tool=blocked_tool,
        classifier_mode="docs_answer",
        renders_final_reply=renders_final_reply,
    )


@pytest.mark.parametrize("token", _LEAK_DENY_TOKENS)
def test_assert_clean_raises_on_each_deny_token(token: str) -> None:
    with pytest.raises(ValueError):
        assert_clean_user_facing_text(f"prefix {token} suffix")


def test_assert_clean_raises_on_blocked_tool_substring() -> None:
    with pytest.raises(ValueError):
        assert_clean_user_facing_text("calling get_run_results was wrong", blocked_tool="get_run_results")


def test_assert_clean_raises_on_internal_budget_vocabulary() -> None:
    with pytest.raises(ValueError):
        assert_clean_user_facing_text("The run exceeded the 6s per-tool-call budget while still making progress.")


def test_assert_clean_raises_on_raw_run_id() -> None:
    with pytest.raises(ValueError):
        assert_clean_user_facing_text("Run ID: wr_538438176486379954. Outcome is uncertain.")


class _Ctx:
    blocker_signal: EmberToolBlockerSignal | None = None
    latest_tool_blocker_signal: EmberToolBlockerSignal | None = None
    tool_blocker_signals: list[EmberToolBlockerSignal]

    def __init__(self) -> None:
        self.tool_blocker_signals = []


def test_maybe_clear_on_tool_success_clears_when_in_cleared_by_tools() -> None:
    ctx = _Ctx()
    ctx.blocker_signal = _make(cleared_by_tools=frozenset({"update_workflow"}))
    maybe_clear_blocker_signal_on_tool_success(ctx, "update_workflow")
    assert ctx.blocker_signal is None


def test_deny_list_is_case_insensitive() -> None:
    """A future template that drops or flips casing on a leak phrase must
    still be caught — agent prompts have used both ``Do NOT`` and ``do not``."""
    with pytest.raises(ValueError):
        assert_clean_user_facing_text("Do not run that step again")
    with pytest.raises(ValueError):
        assert_clean_user_facing_text("DO NOT RUN that step again")
    with pytest.raises(ValueError):
        assert_clean_user_facing_text("safe_REASON_code=foo")


def test_model_validator_rejects_leaky_user_facing_at_construction() -> None:
    with pytest.raises(ValueError):
        EmberToolBlockerSignal(
            blocker_kind="authority_denied",
            agent_steering_text="agent steering — anything goes here",
            user_facing_reason="DO NOT RUN this — talk to user first",
            recovery_hint="report_blocker_to_user",
        )


def test_model_validator_rejects_blocked_tool_name_in_user_facing() -> None:
    with pytest.raises(ValueError):
        EmberToolBlockerSignal(
            blocker_kind="tool_error",
            agent_steering_text="x",
            user_facing_reason="couldn't call get_run_results on this turn",
            recovery_hint="report_blocker_to_user",
            blocked_tool="get_run_results",
        )


def test_model_validator_blocked_tool_check_is_case_insensitive() -> None:
    with pytest.raises(ValueError):
        EmberToolBlockerSignal(
            blocker_kind="tool_error",
            agent_steering_text="x",
            user_facing_reason="I had to call Update_Workflow",
            recovery_hint="report_blocker_to_user",
            blocked_tool="update_workflow",
        )


def test_inline_sequential_credential_fence_relays_an_id_free_reason() -> None:
    from skyvern.forge.sdk.ember.tools.run_execution import _inline_sequential_credential_fence_failure

    result = _inline_sequential_credential_fence_failure(
        workflow_run_id="wr_1234567890",
        sequential_credential_id="cred_1",
        dispatch_to_worker=False,
        block_labels=["b1"],
        labels_to_execute=["b1"],
        frontier_start_label=None,
    )

    assert result is not None
    for field in ("failure_reason", "user_facing_summary"):
        text = result["data"][field]
        assert "wr_1234567890" not in text
        assert contains_internal_machinery_leak(text) is False
        assert_clean_user_facing_text(text)

    assert "wr_1234567890" in result["error"]


@pytest.mark.parametrize(
    ("text", "leaks"),
    [
        ("Click download_skills to export the list", False),
        ("Open the preload_skill_resources page", False),
        ("Call load_skill next", True),
        ("Then read_skill_resource for the form", True),
    ],
)
def test_skill_tool_names_count_as_leaks_only_as_whole_identifiers(text: str, leaks: bool) -> None:
    assert contains_internal_machinery_leak(text) is leaks

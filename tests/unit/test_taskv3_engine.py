"""Unit tests for the native Task V3 engine (prompt + tools + loop assembly).

Reuses the scripted fake LLMCaller from the loop test and the fake Playwright page
from the tools test, so the engine's wiring is exercised without a real LLM or browser.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import litellm
import pytest
import yarl
from structlog.testing import capture_logs

from skyvern.config import settings
from skyvern.exceptions import FailedToNavigateToUrl, MissingBrowserStatePage
from skyvern.forge import app
from skyvern.forge.sdk.agents.skills import SkillSession
from skyvern.forge.sdk.api.llm import api_handler_factory
from skyvern.forge.sdk.api.llm.api_handler_factory import (
    LLM_RETRY_CHAIN_EXHAUSTED_MESSAGE,
    LLMAPIHandlerFactory,
    LLMCaller,
)
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import EnrichTreeMode, SkyvernContext
from skyvern.forge.sdk.workflow.context_manager import (
    RANDOM_SECRET_ID_PREFIX,
    WorkflowContextManager,
    WorkflowRunContext,
)
from skyvern.forge.sdk.workflow.models.parameter import CredentialParameter
from skyvern.forge.taskv3 import engine as engine_mod
from skyvern.forge.taskv3 import loop as loop_mod
from skyvern.forge.taskv3 import tools as tools_mod
from skyvern.forge.taskv3.engine import (
    BRANCH_CHECK_SYSTEM_PROMPT,
    DEFAULT_MAX_TOOL_CALLS,
    DEFAULT_MAX_TURNS,
    MAX_TOOL_CALLS_PER_ACTION_STEP,
    MAX_TURNS_PER_ACTION_STEP,
    OPAQUE_URL_GUIDANCE,
    PAGE_FREE_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    SYSTEM_PROMPT_WITH_PASSWORD_TOOL,
    coerce_v3_parameters,
    model_input_token_limit,
    run_task_v3_agent_loop,
    taskv3_runaway_backstops,
)
from skyvern.forge.taskv3.goal_check import (
    INSTRUCTIONS_MAX_CHARS,
    TERMINATE_PREMISE_PROMPT_NAME,
    UNLISTED_REASK_PROMPT_NAME,
)
from skyvern.forge.taskv3.goal_composition import CodeTypedValue, GoalSources, StartingPage
from skyvern.forge.taskv3.llm_call_params import reasoning_effort_with_summary
from skyvern.forge.taskv3.loop import (
    BROWSER_LOST_GUARD,
    CODE_DELIVERED_DATA_KEY,
    CODE_TOOL_NAME,
    PERCEPTION_RETAIN_CHARS_HIGH,
    LoopOutcome,
    SemanticCommitStats,
    ToolResult,
    ToolSpec,
    _ProgressEvidence,
)
from skyvern.forge.taskv3.opaque_refs import OpaqueUrlRefs, mask_opaque_urls
from skyvern.forge.taskv3.run_arms import ANSWER_AUDIT_LOG_ONLY_FLAG, APPLICATION_CONTEXT_FLAG
from skyvern.forge.taskv3.skills import TaskV3Skills
from skyvern.forge.taskv3.tools import PAGE_UNAVAILABLE_ERROR, DownloadFailureWatch
from skyvern.forge.taskv3.turn_dom import TurnDomCapture
from skyvern.schemas.llm import LLMConfig, LLMRouterConfig, LLMRouterModelConfig
from skyvern.schemas.workflows import BlockType
from skyvern.utils.prompt_engine import PROMPT_HARD_CEILING_TOKENS
from skyvern.utils.token_counter import count_tokens
from skyvern.webeye.actions.handler import get_actual_value_of_parameter_if_secret
from tests.unit.ember_test_helpers import available_skill
from tests.unit.helpers import fallback_receipts
from tests.unit.scoped_asyncio import ScopedAsyncio
from tests.unit.test_taskv3_loop import _ScriptedCaller
from tests.unit.test_taskv3_tools import (
    _SURFACE_OFF_TOOL_NAMES,
    _DownloadFakePage,
    _FakePage,
    _fixed_page_provider,
)


@pytest.mark.asyncio
async def test_engine_completes_after_acting() -> None:
    # observe -> type -> finish(completed): the first finish is accepted (no forced extra turn).
    script = [
        [("observe", {})],
        [("type", {"selector": "#first", "text": "John"})],
        [("finish", {"status": "completed", "reason": "filled, ready to submit"})],
    ]
    caller = _ScriptedCaller(script)
    page = _FakePage()
    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(page),
        llm_caller=caller,
        goal="Fill the application form and stop before submitting.",
        parameters={"first_name": "John"},
        starting_url="https://example.test/apply",
    )
    assert outcome.status == "completed"
    assert outcome.reason == "filled, ready to submit"
    assert outcome.turns == 3
    # The fill actually dispatched to the page.
    assert any(c[0] == "fill" and c[1]["selector"] == "#first" for c in page.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["completed", "failed"])
@pytest.mark.parametrize("startup", [None, "current", "recovered", "inherited"])
async def test_engine_accepts_first_finish(verdict: str, startup: str | None) -> None:
    script = [[("finish", {"status": verdict, "reason": "done"})]]
    caller = _ScriptedCaller(script)
    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=caller,
        goal="noop",
        block_type=BlockType.ACTION if startup else None,
        initial_navigation_status=504 if startup in ("current", "recovered") else None,
        initial_target_document_check=AsyncMock(return_value=startup == "current") if startup != "inherited" else None,
    )
    assert outcome.status == verdict and outcome.turns == caller.calls == 1
    assert outcome.target_site_failure_status == (504 if startup == "current" and verdict == "failed" else None)


@pytest.mark.asyncio
async def test_navigate_through_a_payload_ref_redirect_masks_the_landing_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """A payload ref that redirects hands its provenance to the landing URL: the real navigate tool
    derives a ref for it, the engine's context holds the same dict, and the boundary masks it."""
    import skyvern.utils.url_validators as urlv

    monkeypatch.setattr(urlv, "validate_fetch_url", lambda url: url)  # no DNS in unit tests
    signed = "https://files.example.test/uploads/deadbeef/resume.pdf?token=eyJhbGciOiJIUzI1NiJ9.c2lnbmVk.QQ"
    landing = "https://cdn.example.test/blob/resume.pdf?X-Amz-Signature=0123456789abcdef0123456789abcdef"

    class _RedirectingPage(_FakePage):
        async def goto(self, url: str, timeout: int | None = None, wait_until: str | None = None) -> None:
            await super().goto(url, timeout, wait_until)
            self.url = landing

    token = mask_opaque_urls({"file": signed}).masked["file"]
    caller = _ScriptedCaller([[("navigate", {"url": token})], [("finish", {"status": "completed", "reason": "done"})]])
    ctx = SkyvernContext(task_id="tsk_redirect")
    skyvern_context.set(ctx)
    try:
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_RedirectingPage()),
            llm_caller=caller,
            goal="g",
            parameters={"file": signed},
        )
    finally:
        skyvern_context.reset()
    navigate_message = next(m["content"] for m in caller.message_history if m.get("role") == "tool")
    assert "0123456789abcdef" not in navigate_message and navigate_message.startswith("navigated to opaque_url_")
    assert landing in ctx.opaque_url_refs.values()


@pytest.mark.asyncio
async def test_engine_overwrites_opaque_url_refs_so_a_prior_blocks_refs_never_bleed() -> None:
    """The masking boundary reads ctx.opaque_url_refs, and one SkyvernContext is shared across every
    task block in a workflow run. The engine must OVERWRITE that field with the current task's refs —
    the minted set, or empty when the task mints none — never merge or leave a prior block's stale
    entry. Otherwise a later block masks a URL to a token only the earlier block's resolver can
    reverse, which the model then cannot round-trip back through a tool call."""
    signed = "https://files.example.test/uploads/deadbeef/resume.pdf?token=eyJhbGciOiJIUzI1NiJ9.c2lnbmVk.QQ"
    ctx = SkyvernContext(task_id="tsk_prior")
    ctx.opaque_url_refs = {"opaque_url_stale00": "https://old.example.test/x?token=STALE"}
    skyvern_context.set(ctx)
    try:
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=_ScriptedCaller([[("finish", {"status": "completed", "reason": "done"})]]),
            goal="g",
            parameters={"file": signed},
        )
        # Overwritten with exactly this task's refs; the prior block's stale entry is gone.
        assert ctx.opaque_url_refs == mask_opaque_urls({"file": signed}).refs
        assert "opaque_url_stale00" not in ctx.opaque_url_refs

        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=_ScriptedCaller([[("finish", {"status": "completed", "reason": "done"})]]),
            goal="g",
            parameters={"first_name": "John"},
        )
        # A task that mints no refs resets the field to empty, not the previous task's refs.
        assert ctx.opaque_url_refs == {}
    finally:
        skyvern_context.reset()


@pytest.mark.asyncio
async def test_engine_terminate_accepted_immediately() -> None:
    script = [[("finish", {"status": "terminated", "reason": "CAPTCHA blocks the form"})]]
    caller = _ScriptedCaller(script)
    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()), llm_caller=caller, goal="apply"
    )
    assert outcome.status == "terminated" and outcome.turns == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("asks_person", [False, True], ids=["own-key-only", "both-kinds-of-login"])
async def test_engine_exposes_browser_and_finish_tools_no_task_ecosystem(asks_person: bool) -> None:
    """Catches a typed code that can't be split over inputs because another login of the block has its own key."""
    caller = _ScriptedCaller([[("finish", {"status": "completed", "reason": "x"})]])
    await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=caller,
        goal="x",
        asks_person=asks_person,
        credential_totp_usable=True,
    )
    sent = {t["function"]["name"]: t["function"] for t in (caller.sent_tools or [])}
    assert {"observe", "type", "click", "file_upload", "finish"} <= set(sent)
    assert not ({"act", "extract", "validate", "run_task", "login"} & set(sent))
    assert ("characters" in sent["type"]["parameters"]["properties"]) is asks_person


@pytest.mark.asyncio
@pytest.mark.parametrize("llm_route_arm", ["treatment", "control", None])
async def test_engine_finished_line_carries_the_llm_route_arm_the_caller_recorded(llm_route_arm: str | None) -> None:
    caller = _ScriptedCaller([[("finish", {"status": "completed", "reason": "done"})]])
    caller.llm_key = "ANY_ROUTE"
    with capture_logs() as logs:
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()), llm_caller=caller, goal="x", llm_route_arm=llm_route_arm
        )

    finished = next(entry for entry in logs if entry["event"] == "taskv3 engine loop finished")
    assert (finished["llm_key"], finished["llm_route_arm"]) == ("ANY_ROUTE", llm_route_arm)


@pytest.mark.asyncio
async def test_engine_joins_the_turn_page_read_after_each_model_call_and_logs_its_totals() -> None:
    saved: list[bytes] = []

    def store(_step: Any, html: bytes) -> str:
        saved.append(html)
        return f"a_{len(saved)}"

    turn_dom = TurnDomCapture(AsyncMock(return_value="<p>page</p>"), store)

    async def on_turn_start(turn: int) -> None:
        turn_dom.start(SimpleNamespace(step_id=f"turn-{turn}"), turn)

    caller = _ScriptedCaller([[("observe", {})], [("finish", {"status": "completed", "reason": "done"})]])
    with capture_logs() as logs:
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=caller,
            goal="x",
            on_turn_start=on_turn_start,
            turn_dom=turn_dom,
        )

    finished = next(entry for entry in logs if entry["event"] == "taskv3 engine loop finished")
    assert (finished["dom_arm"], finished["dom_captures"], finished["dom_stored"], finished["dom_deduped"]) == (
        True,
        2,
        1,
        1,
    )
    assert saved == [b"<p>page</p>"]


@pytest.mark.asyncio
async def test_engine_records_billable_actions() -> None:
    # observe/finish are not billable; type + click are — so per-action billing counts 2.
    script = [
        [("observe", {})],
        [("type", {"selector": "#first", "text": "John"})],
        [("click", {"selector": "#submit"})],
        [("finish", {"status": "completed", "reason": "done"})],
    ]
    caller = _ScriptedCaller(script)
    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()), llm_caller=caller, goal="apply"
    )
    assert outcome.status == "completed"
    assert outcome.billable_actions == ["type", "click"]


@pytest.mark.asyncio
async def test_engine_wires_budget_and_retry_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    # The engine must pass real cost ceilings + transient-retry policy to the loop by default,
    # so the wired path (which passes neither) inherits them. Pins the defaults against regression.
    from skyvern.forge.sdk.api.llm.exceptions import LLMProviderErrorRetryableTask
    from skyvern.forge.taskv3 import engine as engine_mod
    from skyvern.forge.taskv3.loop import LoopOutcome

    captured: dict[str, object] = {}
    tool_kwargs: dict[str, object] = {}
    real_build = engine_mod.build_browser_tools

    def capturing_build(*args: Any, **kwargs: Any) -> Any:
        tool_kwargs.update(kwargs)
        return real_build(*args, **kwargs)

    async def _capture(**kwargs: object) -> LoopOutcome:
        captured.update(kwargs)
        return LoopOutcome(status="completed", reason="ok")

    monkeypatch.setattr(engine_mod, "build_browser_tools", capturing_build)
    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", _capture)
    await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=_ScriptedCaller([]),
        goal="x",
        swapped_literal_tokens=frozenset({"placeholder_u"}),
    )

    # Both the re-submit and secret-entered checks (loop) and the release guard (tools) read the swapped set.
    assert captured["swapped_literal_tokens"] == tool_kwargs["swapped_literal_tokens"] == frozenset({"placeholder_u"})
    assert captured["max_tokens"] == engine_mod.DEFAULT_MAX_TOKENS
    assert captured["deadline_seconds"] == engine_mod.DEFAULT_DEADLINE_SECONDS
    assert captured["max_call_retries"] == engine_mod.DEFAULT_MAX_CALL_RETRIES
    assert captured["retryable_call_exceptions"] == (LLMProviderErrorRetryableTask,)


@pytest.mark.asyncio
@pytest.mark.parametrize("marks", [False, True])
async def test_engine_passes_claude_cache_marks_through_to_the_loop(
    monkeypatch: pytest.MonkeyPatch, marks: bool
) -> None:
    from skyvern.forge.taskv3 import engine as engine_mod
    from skyvern.forge.taskv3.loop import LoopOutcome

    captured: dict[str, object] = {}

    async def _capture(**kwargs: object) -> LoopOutcome:
        captured.update(kwargs)
        return LoopOutcome(status="completed", reason="ok")

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", _capture)
    await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=_ScriptedCaller([]),
        goal="x",
        anthropic_cache_markers=marks,
    )

    assert captured["anthropic_cache_markers"] is marks


@pytest.mark.asyncio
@pytest.mark.parametrize("page_free", [False, True])
async def test_engine_samples_a_single_actions_effect_with_the_action_effect_fingerprint(
    monkeypatch: pytest.MonkeyPatch, page_free: bool
) -> None:
    # The settle fingerprint drops a frame that will not answer, which would read as the action having an effect.
    from skyvern.forge.taskv3 import engine as engine_mod
    from skyvern.forge.taskv3.loop import LoopOutcome

    captured: dict[str, object] = {}

    async def _capture(**kwargs: object) -> LoopOutcome:
        captured.update(kwargs)
        return LoopOutcome(status="completed", reason="ok")

    async def unmasked() -> str:
        return "unmasked"

    async def masked() -> str:
        return "masked"

    async def action_effect() -> str:
        return "action_effect"

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", _capture)
    await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=_ScriptedCaller([]),
        goal="x",
        page_free=page_free,
        page_fingerprint=unmasked,
        settle_fingerprint=masked,
        action_effect_fingerprint=action_effect,
    )

    assert captured["action_effect_fingerprint"] is (None if page_free else action_effect)


@pytest.mark.asyncio
@pytest.mark.parametrize("single_action_block", [True, False])
async def test_engine_forwards_single_action_block_to_the_loop(
    monkeypatch: pytest.MonkeyPatch, single_action_block: bool
) -> None:
    from skyvern.forge.taskv3 import engine as engine_mod
    from skyvern.forge.taskv3.loop import LoopOutcome

    captured: dict[str, object] = {}

    async def _capture(**kwargs: object) -> LoopOutcome:
        captured.update(kwargs)
        return LoopOutcome(status="completed", reason="ok")

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", _capture)
    await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=_ScriptedCaller([]),
        goal="x",
        single_action_block=single_action_block,
        block_completion_judge=_achieving_judge([]),
        download_settle=None if single_action_block else _no_download_pending,
    )

    assert captured["single_action_block"] is single_action_block
    assert (captured["block_completion_check"] is not None) is single_action_block
    assert captured["completes_on_download"] is (not single_action_block)


def _achieving_judge(prompts: list[str]):
    async def judge(prompt: str) -> dict[str, object]:
        prompts.append(prompt)
        return {"verdict": "achieved", "quote": "", "missing": ""}

    return judge


async def _run_then_judge_block(
    monkeypatch: pytest.MonkeyPatch,
    judge: Any,
    *,
    script: list[list[tuple[str, dict[str, Any]]]] | None = None,
    **kwargs: Any,
) -> tuple[Any, list[Any]]:
    """Run the real loop on a single-action block, then ask its completion judge once, as the step cap would."""
    real_loop = engine_mod.run_agent_tool_loop
    verdicts: list[Any] = []

    async def _loop_then_judge(**loop_kwargs: Any) -> Any:
        outcome = await real_loop(**loop_kwargs)
        if loop_kwargs["block_completion_check"] is not None:
            verdicts.append(await loop_kwargs["block_completion_check"]())
        return outcome

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", _loop_then_judge)
    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=_ScriptedCaller(script or [[("finish", {"status": "completed", "reason": "done"})]]),
        single_action_block=True,
        block_completion_judge=judge,
        **kwargs,
    )
    return outcome, verdicts


@pytest.mark.asyncio
async def test_engine_block_completion_judge_skips_after_a_secret_typed_in_this_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The secret's field can still be on screen and pixels cannot be redacted.
    from skyvern.forge.taskv3 import engine as engine_mod
    from skyvern.forge.taskv3.goal_check import TrailEntry
    from skyvern.forge.taskv3.loop import LoopOutcome

    prompts: list[str] = []
    verdicts: list[Any] = []

    async def _capture(**kwargs: Any) -> LoopOutcome:
        kwargs["tool_trail"].record(
            TrailEntry(
                tool="type", status="ok", content="typed", perception=False, page_changing=True, secret_entered=True
            )
        )
        verdicts.append(await kwargs["block_completion_check"]())
        return LoopOutcome(status="completed", reason="ok")

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", _capture)
    await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=_ScriptedCaller([]),
        goal="x",
        single_action_block=True,
        block_completion_judge=_achieving_judge(prompts),
    )

    [verdict] = verdicts
    assert verdict.skipped_reason == "secret_entered" and not prompts


def test_runaway_backstops_scale_with_action_step_budget() -> None:
    # No action-step budget -> the guards are the engine's fixed defaults.
    defaults = (DEFAULT_MAX_TURNS, DEFAULT_MAX_TOOL_CALLS, engine_mod.DEFAULT_MAX_TOKENS)
    assert taskv3_runaway_backstops(None) == defaults
    assert taskv3_runaway_backstops(0) == defaults
    # Small cap: the fixed floors dominate, so a productive run keeps its historical headroom.
    assert taskv3_runaway_backstops(10) == defaults
    # Large cap: all guards scale up so the action-step budget -- not the guards -- bounds the run.
    big = 80
    assert taskv3_runaway_backstops(big) == (
        big * MAX_TURNS_PER_ACTION_STEP,
        big * MAX_TOOL_CALLS_PER_ACTION_STEP,
        big * engine_mod.MAX_TOKENS_PER_ACTION_STEP,
    )
    # Monotonic: a larger cap never yields smaller guards.
    t_small, c_small, k_small = taskv3_runaway_backstops(20)
    t_big, c_big, k_big = taskv3_runaway_backstops(80)
    assert t_big >= t_small and c_big >= c_small and k_big >= k_small


def test_runaway_backstops_token_ceiling_anchored_to_the_floor() -> None:
    # The per-step token allowance is anchored so a budget at the action-step floor keeps exactly
    # the historical 1.5M ceiling; only budgets above the floor get a proportionally higher one.
    assert taskv3_runaway_backstops(engine_mod.MIN_ACTION_STEPS)[2] == engine_mod.DEFAULT_MAX_TOKENS
    assert taskv3_runaway_backstops(2 * engine_mod.MIN_ACTION_STEPS)[2] == 2 * engine_mod.DEFAULT_MAX_TOKENS


def test_runaway_backstops_token_ceiling_is_bounded() -> None:
    # The token guard is a runaway BACKSTOP, not a budget: a caller-supplied step cap is not
    # bounded at the route layer, so an extreme value must not carry the token ceiling away
    # with it — the scaling clamps at a hard maximum.
    assert engine_mod.MAX_TOKENS_CEILING == 4 * engine_mod.DEFAULT_MAX_TOKENS
    assert taskv3_runaway_backstops(5000)[2] == engine_mod.MAX_TOKENS_CEILING
    # Turn/tool-call guards keep their pre-existing proportional scaling.
    assert taskv3_runaway_backstops(5000)[0] == 5000 * MAX_TURNS_PER_ACTION_STEP


@pytest.mark.asyncio
async def test_engine_page_lost_fails_cleanly_not_hang() -> None:
    # A provider that never resolves a page (browser truly gone): every browser tool call errors
    # with a browser-lost reason, and the loop's existing action-step/turn backstops guarantee a
    # bounded, clean failure -- no hang, and no new termination mechanism was needed for it.
    async def gone_provider() -> Any:
        return None

    script = [[("click", {"selector": "#x"})]] * 10  # keeps retrying; would never finish on its own
    caller = _ScriptedCaller(script)
    outcome = await run_task_v3_agent_loop(
        page_provider=gone_provider,
        llm_caller=caller,
        goal="apply",
        max_action_steps=2,
        max_turns=20,
    )
    assert outcome.status == "budget_exhausted"
    tool_messages = [m for m in outcome.messages if m.get("role") == "tool"]
    assert any(m["content"] == PAGE_UNAVAILABLE_ERROR for m in tool_messages)


@pytest.mark.parametrize(
    "payload, expected",
    [
        ({"full_name": "Ada", "email": "a@x.test"}, {"full_name": "Ada", "email": "a@x.test"}),
        # JSON object stored as a string (single-encoded): parsed so the profile reaches the model
        # instead of being dropped to None by an isinstance(dict) check (the org-at-0% regression).
        ('{"full_name": "Ada", "email": "a@x.test"}', {"full_name": "Ada", "email": "a@x.test"}),
        # Double-encoded (json.dumps of the single-encoded string): both layers unwrapped.
        (json.dumps('{"full_name": "Ada", "email": "a@x.test"}'), {"full_name": "Ada", "email": "a@x.test"}),
        (None, None),
        ("", None),
        ("   ", None),
        ("null", None),  # JSON null is genuinely no payload, not {"task_data": None}
        ("just a plain string", {"task_data": "just a plain string"}),
        (["a", "b"], {"task_data": ["a", "b"]}),
    ],
)
def test_coerce_v3_parameters_surfaces_payload_regardless_of_type(payload: object, expected: object) -> None:
    assert coerce_v3_parameters(payload) == expected


@pytest.mark.asyncio
async def test_page_free_mode_has_no_browser_tools_and_page_free_prompt() -> None:
    # Structural, not advisory: a page-free run exposes no perception/action tools, its system
    # prompt never instructs observing, and an attempted observe is an unknown tool.
    script = [[("observe", {})], [("finish", {"status": "completed", "reason": "criteria hold"})]]
    caller = _ScriptedCaller(script)

    async def no_page() -> Any:
        raise AssertionError("page provider must never be consulted in page-free mode")

    outcome = await run_task_v3_agent_loop(
        page_provider=no_page,
        llm_caller=caller,
        goal="assess",
        page_free=True,
        max_action_steps=2,
        max_turns=6,
    )
    assert outcome.status == "completed"
    tool_messages = [m["content"] for m in outcome.messages if m.get("role") == "tool"]
    assert any("unknown_tool: observe" in c for c in tool_messages)
    system_message = next(m for m in outcome.messages if m.get("role") == "system")
    assert "NO browser tools" in system_message["content"]
    assert "Perceive with" not in system_message["content"]


@pytest.mark.asyncio
async def test_engine_defers_completion_while_delayed_render_settles(monkeypatch: pytest.MonkeyPatch) -> None:
    # Regression for the fixture's delayed-states pattern: a panel's data loads AFTER a delay, and
    # a completion verdict issued mid-render must be deferred until two DOM samples match. The fake
    # page mutates its fingerprint once (the delayed load landing), like the fixture's
    # loading -> loaded transition.
    monkeypatch.setattr("skyvern.forge.taskv3.loop.asyncio.sleep", AsyncMock(return_value=None))
    samples = iter(["loading-shell", "loaded-panel", "loaded-panel", "loaded-panel"])

    async def page_fingerprint() -> str | None:
        return next(samples, "loaded-panel")

    async def provider() -> Any:
        return object()

    script = [
        [("finish", {"status": "completed", "reason": "panel visible"})],
        [("finish", {"status": "completed", "reason": "panel content confirmed"})],
    ]
    caller = _ScriptedCaller(script)
    outcome = await run_task_v3_agent_loop(
        page_provider=provider,
        llm_caller=caller,
        goal="open the panel",
        page_fingerprint=page_fingerprint,
        max_action_steps=2,
        max_turns=8,
    )
    assert outcome.status == "completed"
    assert outcome.reason == "panel content confirmed"


@pytest.mark.asyncio
async def test_page_free_mode_finishes_without_settle_probe_or_completion_gate() -> None:
    # Page-free runs have no page to settle or to gate: finish(completed) is immediate and the
    # provider is never consulted.
    async def no_page() -> Any:
        raise AssertionError("provider must not be consulted in page-free mode")

    gate_calls = 0

    async def refusing_gate() -> bool:
        nonlocal gate_calls
        gate_calls += 1
        return False

    script = [[("finish", {"status": "completed", "reason": "criteria hold"})]]
    caller = _ScriptedCaller(script)
    outcome = await run_task_v3_agent_loop(
        page_provider=no_page,
        llm_caller=caller,
        goal="assess",
        page_free=True,
        completion_gate=refusing_gate,
        max_action_steps=2,
        max_turns=8,
    )
    assert (outcome.status, outcome.reason, outcome.gate_passed) == ("completed", "criteria hold", False)
    assert gate_calls == 0


@pytest.mark.asyncio
async def test_bare_run_finishes_without_settle_probe() -> None:
    # Fenced: without a page_fingerprint sampler (the bare-task default) finish(completed) never
    # consults the page, preserving the live bare-task arm's finish path.
    sample_calls = 0

    async def counting_fingerprint() -> str | None:
        nonlocal sample_calls
        sample_calls += 1
        return "fp"

    async def provider() -> Any:
        return object()

    script = [[("finish", {"status": "completed", "reason": "done"})]]
    caller = _ScriptedCaller(script)
    outcome = await run_task_v3_agent_loop(
        page_provider=provider, llm_caller=caller, goal="g", max_action_steps=2, max_turns=4
    )
    assert outcome.status == "completed"
    assert sample_calls == 0


@pytest.mark.asyncio
async def test_engine_call_kwargs_carry_only_the_step_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from skyvern.forge.taskv3 import engine as engine_mod
    from skyvern.forge.taskv3.loop import LoopOutcome

    captured: dict[str, object] = {}

    async def _capture(**kwargs: object) -> LoopOutcome:
        captured.update(kwargs)
        return LoopOutcome(status="completed", reason="ok")

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", _capture)

    await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()), llm_caller=_ScriptedCaller([]), goal="x"
    )
    # None, not {} -- the loop splats **(call_kwargs or {}).
    assert captured["call_kwargs"] is None

    step = object()
    captured.clear()
    await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()), llm_caller=_ScriptedCaller([]), goal="x", step=step
    )
    assert captured["call_kwargs"] == {"step": step}


@pytest.mark.asyncio
async def test_engine_requests_reasoning_summary_for_bridge_routed_model(monkeypatch: pytest.MonkeyPatch) -> None:
    # Only gpt-5.6 models are routed through litellm's chat->responses bridge, which is the only
    # path that accepts the dict form of reasoning_effort -- so only those calls should carry it.
    from skyvern.forge.taskv3.loop import LoopOutcome
    from skyvern.schemas.llm import LLMConfig

    captured: dict[str, object] = {}

    async def _capture(**kwargs: object) -> LoopOutcome:
        captured.update(kwargs)
        return LoopOutcome(status="completed", reason="ok")

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", _capture)

    caller = _ScriptedCaller([])
    caller.uses_openai_responses_bridge = lambda: LLMAPIHandlerFactory.uses_openai_responses_bridge(caller.llm_config)
    caller.llm_config = LLMConfig(
        model_name="gpt-5.6-luna",
        required_env_vars=[],
        supports_vision=True,
        add_assistant_prefix=False,
        reasoning_effort="high",
    )
    await run_task_v3_agent_loop(page_provider=_fixed_page_provider(_FakePage()), llm_caller=caller, goal="x")

    # The configured effort is preserved verbatim, never hardcoded.
    assert captured["call_kwargs"] == {"reasoning_effort": {"effort": "high", "summary": "auto"}}


@pytest.mark.asyncio
async def test_engine_requests_reasoning_summary_for_gpt56_dispatched_router_deployment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # litellm bridges from the DISPATCHED model string, so a router deployment qualifies only when
    # its litellm model is gpt-5.6-named; an opaque alias must not (litellm would not bridge it).
    from skyvern.forge.taskv3.loop import LoopOutcome
    from skyvern.schemas.llm import LLMRouterConfig, LLMRouterModelConfig

    captured: dict[str, object] = {}

    async def _capture(**kwargs: object) -> LoopOutcome:
        captured.update(kwargs)
        return LoopOutcome(status="completed", reason="ok")

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", _capture)

    caller = _ScriptedCaller([])
    caller.uses_openai_responses_bridge = lambda: LLMAPIHandlerFactory.uses_openai_responses_bridge(caller.llm_config)
    caller.llm_config = LLMRouterConfig(
        model_name="azure-gpt-5-6-sol-flex-fallback-router",
        required_env_vars=[],
        supports_vision=True,
        add_assistant_prefix=False,
        model_list=[
            LLMRouterModelConfig(
                model_name="azure-gpt-5-6-sol-flex",
                litellm_params={"model": "azure/gpt-5.6-sol-deployment"},
                model_info={"model_name": "azure/gpt-5.6-sol"},
            ),
        ],
        main_model_group="azure-gpt-5-6-sol-flex",
        reasoning_effort="medium",
    )
    await run_task_v3_agent_loop(page_provider=_fixed_page_provider(_FakePage()), llm_caller=caller, goal="x")

    assert captured["call_kwargs"] == {"reasoning_effort": {"effort": "medium", "summary": "auto"}}

    captured.clear()
    caller.llm_config.model_list[0].litellm_params["model"] = "azure/some-opaque-deployment-name"
    await run_task_v3_agent_loop(page_provider=_fixed_page_provider(_FakePage()), llm_caller=caller, goal="x")
    assert "reasoning_effort" not in (captured.get("call_kwargs") or {})


@pytest.mark.asyncio
async def test_engine_omits_reasoning_summary_for_non_bridge_model(monkeypatch: pytest.MonkeyPatch) -> None:
    from skyvern.forge.taskv3.loop import LoopOutcome
    from skyvern.schemas.llm import LLMConfig

    captured: dict[str, object] = {}

    async def _capture(**kwargs: object) -> LoopOutcome:
        captured.update(kwargs)
        return LoopOutcome(status="completed", reason="ok")

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", _capture)

    caller = _ScriptedCaller([])
    caller.uses_openai_responses_bridge = lambda: LLMAPIHandlerFactory.uses_openai_responses_bridge(caller.llm_config)
    caller.llm_config = LLMConfig(
        model_name="claude-fable-5",
        required_env_vars=[],
        supports_vision=True,
        add_assistant_prefix=False,
        reasoning_effort="high",
    )
    await run_task_v3_agent_loop(page_provider=_fixed_page_provider(_FakePage()), llm_caller=caller, goal="x")

    # A plain dict reasoning_effort on a non-bridge model 400s ("Unknown parameter: 'reasoning'"),
    # so this model must never get it -- and no other call kwarg applies here either.
    assert captured["call_kwargs"] is None


@pytest.mark.asyncio
async def test_engine_wires_failure_evidence_gate() -> None:
    # End-to-end wiring: the engine's own ActivityRecency reaches both the loop (which records the
    # solve_captcha attempt) and the finish tool (which holds the failure verdict for one evidence
    # turn). Without either half the first finish(failed) would be accepted immediately.
    async def solve_captcha_handler(args: Any) -> ToolResult:
        return ToolResult.error("a captcha challenge is present but could not be solved this attempt")

    captcha_tool = ToolSpec(
        name="solve_captcha",
        description="solve_captcha",
        parameters={"type": "object", "properties": {}},
        handler=solve_captcha_handler,
        recordable=True,
    )

    async def page_fingerprint() -> str | None:
        return "fp"

    async def provider() -> Any:
        return object()

    script = [
        [("solve_captcha", {})],
        [("finish", {"status": "failed", "reason": "could_not_pass_captcha"})],
        [("finish", {"status": "failed", "reason": "still blocked, re-verified"})],
    ]
    caller = _ScriptedCaller(script)
    outcome = await run_task_v3_agent_loop(
        page_provider=provider,
        llm_caller=caller,
        goal="apply",
        page_fingerprint=page_fingerprint,
        extra_tools=[captcha_tool],
        max_action_steps=4,
        max_turns=8,
    )
    assert outcome.status == "failed"
    assert outcome.reason == "still blocked, re-verified"


@pytest.mark.asyncio
async def test_engine_forwards_the_page_probe_and_document_identity_and_withholds_them_from_page_free_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Drop either kwarg on the way in and a guard fails open with every loop-level test still green: the
    # loop classifies every unflagged error as non-poisoning, and the finish tool converts a re-ask
    # without comparing the document before and after its judge.
    from skyvern.forge.taskv3 import engine as engine_mod
    from skyvern.forge.taskv3.loop import LoopOutcome

    captured: list[tuple[object, object]] = []
    finish_identities: list[object] = []
    real_make = engine_mod.make_finish_tool

    def _capture_finish(*args: Any, **kwargs: Any) -> Any:
        finish_identities.append(kwargs.get("document_identity"))
        return real_make(*args, **kwargs)

    async def _capture(**kwargs: object) -> LoopOutcome:
        captured.append((kwargs.get("page_probe"), finish_identities[-1]))
        return LoopOutcome(status="completed", reason="ok")

    async def probe() -> str | None:
        return "doc-1"

    async def identity() -> str | None:
        return "doc-1|frame-1"

    monkeypatch.setattr(engine_mod, "make_finish_tool", _capture_finish)
    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", _capture)
    for page_free in (False, True):
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=_ScriptedCaller([]),
            goal="x",
            page_probe=probe,
            document_identity=identity,
            page_free=page_free,
        )
    assert captured == [(probe, identity), (None, None)]


@pytest.mark.asyncio
async def test_engine_forwards_the_page_fingerprint_and_withholds_it_from_page_free_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The innerHTML fingerprint sampler also drives the loop's page-state stall detector (not just
    # make_finish_tool's settle gate) -- drop it anywhere on the way to run_agent_tool_loop and the
    # detector silently loses its rendered-content signal.
    from skyvern.forge.taskv3 import engine as engine_mod
    from skyvern.forge.taskv3.loop import LoopOutcome

    captured: list[object] = []
    finish_samplers: list[object] = []
    real_make = engine_mod.make_finish_tool

    def _capture_finish(*args: Any, **kwargs: Any) -> Any:
        finish_samplers.append(kwargs.get("page_fingerprint"))
        return real_make(*args, **kwargs)

    async def _capture(**kwargs: object) -> LoopOutcome:
        captured.append(kwargs.get("page_fingerprint"))
        return LoopOutcome(status="completed", reason="ok")

    async def fingerprint() -> str | None:
        return "markup-1"

    async def settle() -> str | None:
        return "markup-#"

    monkeypatch.setattr(engine_mod, "make_finish_tool", _capture_finish)
    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", _capture)
    for settle_sampler, page_free in ((None, False), (settle, False), (settle, True)):
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=_ScriptedCaller([]),
            goal="x",
            page_fingerprint=fingerprint,
            settle_fingerprint=settle_sampler,
            page_free=page_free,
        )
    assert captured == [fingerprint, fingerprint, None]
    # The settle gate reads the tick-masked sampler when one is given; stall telemetry keeps the raw one.
    assert finish_samplers == [fingerprint, settle, None]


@pytest.mark.asyncio
async def test_engine_wires_the_pending_gate_and_withholds_it_from_page_free_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The gate needs BOTH halves to reach their destinations and to share one record: the loop writes
    # the clicked control into the watch, the finish tool reads it. Wire either half to a different
    # object, or arm them for a page-free run (which has no page to ask) and disarm them for an
    # ordinary one, and nothing else in the suite would notice.
    from skyvern.forge.taskv3 import engine as engine_mod
    from skyvern.forge.taskv3.loop import SubmitWatch

    finish_args: list[tuple[Any, Any]] = []
    loop_watches: list[Any] = []
    real_make = engine_mod.make_finish_tool
    real_loop = engine_mod.run_agent_tool_loop

    def capturing_make(*args: Any, **kwargs: Any) -> Any:
        finish_args.append((kwargs.get("pending_marker"), kwargs.get("submit_watch")))
        return real_make(*args, **kwargs)

    async def capturing_loop(**kwargs: Any) -> LoopOutcome:
        loop_watches.append(kwargs.get("submit_watch"))
        return await real_loop(**kwargs)

    monkeypatch.setattr(engine_mod, "make_finish_tool", capturing_make)
    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", capturing_loop)

    async def provider() -> Any:
        return object()

    async def pending_marker(selector: str) -> str | None:
        return "the submit control still reads 'Submitting…'"

    script = [[("finish", {"status": "completed", "reason": "done"})]]
    await run_task_v3_agent_loop(
        page_provider=provider,
        llm_caller=_ScriptedCaller(script),
        goal="apply",
        pending_marker=pending_marker,
        max_action_steps=2,
        max_turns=4,
    )
    await run_task_v3_agent_loop(
        page_provider=provider,
        llm_caller=_ScriptedCaller([[("finish", {"status": "completed", "reason": "criteria hold"})]]),
        goal="assess",
        page_free=True,
        pending_marker=pending_marker,
        max_action_steps=2,
        max_turns=4,
    )
    assert [marker for marker, _watch in finish_args] == [pending_marker, None], finish_args
    watches = [watch for _marker, watch in finish_args]
    assert isinstance(watches[0], SubmitWatch), watches
    assert watches[1] is None, watches
    assert loop_watches[0] is watches[0], (loop_watches, watches)
    assert loop_watches[1] is None, loop_watches


@pytest.mark.asyncio
async def test_engine_shares_one_semantic_commit_stats_between_the_browser_tools_and_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The counter needs BOTH halves on ONE record: the browser tools increment it, the loop's
    # terminal record reads it. Wire either half to a different object and every production run
    # reports 0 opportunities / 0 accepts forever, and nothing else in the suite would notice.
    tool_stats: list[Any] = []
    loop_stats: list[Any] = []
    real_build = engine_mod.build_browser_tools
    real_loop = engine_mod.run_agent_tool_loop

    def capturing_build(*args: Any, **kwargs: Any) -> Any:
        tool_stats.append(kwargs.get("semantic_commit_stats"))
        return real_build(*args, **kwargs)

    async def capturing_loop(**kwargs: Any) -> LoopOutcome:
        loop_stats.append(kwargs.get("semantic_commit_stats"))
        return await real_loop(**kwargs)

    monkeypatch.setattr(engine_mod, "build_browser_tools", capturing_build)
    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", capturing_loop)

    await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=_ScriptedCaller([[("finish", {"status": "completed", "reason": "done"})]]),
        goal="apply",
        max_action_steps=2,
        max_turns=4,
    )
    assert isinstance(tool_stats[0], SemanticCommitStats), tool_stats
    assert loop_stats[0] is tool_stats[0], (loop_stats, tool_stats)


@pytest.mark.asyncio
async def test_engine_omits_semantic_commit_stats_when_the_verify_kill_switch_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The tier only ever increments under TASK_V3_SEMANTIC_COMMIT_VERIFY, so with the kill switch
    # off a live object makes every page-ful run emit 0 opportunities for a tier that is turned
    # off — the denominator drag omission exists to prevent. The switch and the omission contract
    # have to agree, or flipping the switch silently corrupts the accept rate instead of ending it.
    monkeypatch.setattr(settings, "TASK_V3_SEMANTIC_COMMIT_VERIFY", False)
    loop_stats: list[Any] = []
    real_loop = engine_mod.run_agent_tool_loop

    async def capturing_loop(**kwargs: Any) -> LoopOutcome:
        loop_stats.append(kwargs.get("semantic_commit_stats"))
        return await real_loop(**kwargs)

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", capturing_loop)
    await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=_ScriptedCaller([[("finish", {"status": "completed", "reason": "done"})]]),
        goal="apply",
        max_action_steps=2,
        max_turns=4,
    )
    assert loop_stats == [None], loop_stats


@pytest.mark.parametrize(
    ("supports_vision", "enrich_tree_mode", "expected_width"),
    [
        pytest.param(True, EnrichTreeMode.CONTROL, 768, id="vision"),
        pytest.param(False, EnrichTreeMode.CONTROL, 0, id="non_vision_model"),
        pytest.param(True, EnrichTreeMode.ENRICHED_TREE_NO_IMAGES, 0, id="no_images_policy"),
    ],
)
@pytest.mark.asyncio
async def test_engine_reads_the_observe_screenshot_width_only_when_the_model_receives_images(
    monkeypatch: pytest.MonkeyPatch, supports_vision: bool, enrich_tree_mode: EnrichTreeMode, expected_width: int
) -> None:
    widths: list[int] = []
    real_build = engine_mod.build_browser_tools

    def capturing_build(*args: Any, **kwargs: Any) -> Any:
        widths.append(kwargs["observe_screenshot_width"])
        return real_build(*args, **kwargs)

    width_setting = AsyncMock(return_value=768)
    monkeypatch.setattr(app.AGENT_FUNCTION, "task_v3_observe_screenshot_width", width_setting)
    monkeypatch.setattr(engine_mod, "build_browser_tools", capturing_build)
    caller = _ScriptedCaller([[("observe", {})], [("finish", {"status": "completed", "reason": "done"})]])
    caller.llm_config = SimpleNamespace(supports_vision=supports_vision)
    page = _FakePage()
    page.screenshot = AsyncMock(return_value=b"")
    skyvern_context.set(SkyvernContext(organization_id="o_width", enrich_tree_mode=enrich_tree_mode))
    try:
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(page), llm_caller=caller, goal="g", organization_id="o_width"
        )
    finally:
        skyvern_context.reset()

    assert widths == [expected_width]
    assert width_setting.await_count == (1 if expected_width else 0)
    assert page.screenshot.await_count == (1 if expected_width else 0)
    observe_tool = next(t for t in caller.sent_tools or [] if t["function"]["name"] == "observe")
    assert observe_tool["function"]["description"] == (
        tools_mod._OBSERVE_DESCRIPTION_BASE
        + tools_mod._OBSERVE_DESCRIPTION_FRAME_REACH
        + (tools_mod._OBSERVE_DESCRIPTION_SCREENSHOT if expected_width else "")
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("in_skill", [False, True], ids=["payload", "skill"])
async def test_signed_url_reaches_model_only_as_a_token(monkeypatch: pytest.MonkeyPatch, in_skill: bool) -> None:
    # A presigned file URL reaches the model only as its opaque_url_ token in the payload or a loaded skill; the tools
    # resolve that token to the untouched bytes (navigate's goto, file_upload's download), and the
    # finish output is un-masked so the customer never sees the token. An address that a text of the task holds is
    # filled in, also with a single placeholder or cut at a separator; one on another host, cut inside a name or the
    # host, or with the token inside goes out as the model wrote it, and the reply says so. A token at the start gets
    # its link back. An address with placeholders of two credentials leaves the active one as it was.
    segment = ("0123456789abcdef" * 3)[:40]
    host_and_path = f"https://files.example.test/uploads/{segment}/resume.pdf"
    credential_value = "AKIAEXAMPLE0123456%2F20260824%2Fus-east-1%2Fs3%2Faws4_request"
    signature = "f1e2d3c4b5a697887766554433221100aabbccddeeff00112233445566778899"
    signed_url = (
        f"{host_and_path}?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential={credential_value}"
        f"&X-Amz-Date=20260824T000000Z&X-Amz-Expires=3600&X-Amz-SignedHeaders=host&X-Amz-Signature={signature}"
    )
    plain_url = "https://portfolio.example.test/placeholder_ab12_x?y=placeholder_ab12_y"
    folder_url = f"https://files.example.test/uploads/{segment}/"
    long_url = "https://placeholder_ab12_u:placeholder_ab12_v@site.example.test:8443/placeholder_ab12_w_old?z=1"
    single_url = "https://portfolio.example.test/?y=placeholder_ab12_y"
    parameters = {
        "first_name": "Jo",
        "resume_url": signed_url,
        "folder_url": folder_url,
        "links": [plain_url, long_url, single_url],
    }
    token, folder_token = mask_opaque_urls(parameters).refs
    url_with_token = f"https://other.example.test/?file={token}"
    goal_url, prompt_url, error_url, own_url = (
        plain_url.replace("portfolio", place) for place in ("goal", "prompt", "error", "own")
    )
    given = [plain_url, goal_url, prompt_url, error_url, own_url, single_url, long_url.partition("?")[0]]
    not_given = [
        plain_url.replace("portfolio", "other"),
        long_url.replace("example.test", "example.test.evil.example"),
        *(long_url.partition(cut)[0] for cut in (".test", ":8443", "@", "_old")),
        url_with_token,
    ]
    skills = None
    if in_skill:
        del parameters["resume_url"]
        skill = available_skill("resume", "organization", f"Upload {signed_url} as the resume.")
        skills = TaskV3Skills(SkillSession([skill], agent="task_v3"))

    import skyvern.utils.url_validators as urlv

    monkeypatch.setattr(urlv, "validate_fetch_url", lambda url: url)

    captured_source: dict[str, str] = {}

    async def fake_download_file(source: str, output_dir: str | None = None, **kwargs: object) -> str:
        captured_source["source"] = source
        request_info = aiohttp.RequestInfo(
            url=yarl.URL(signed_url), method="GET", headers={}, real_url=yarl.URL(signed_url)
        )
        raise aiohttp.ClientResponseError(request_info=request_info, history=(), status=400, message="Bad Request")

    import skyvern.forge.sdk.api.files as files_module

    monkeypatch.setattr(files_module, "download_file", fake_download_file)

    script = [
        *([("navigate", {"url": url})] for url in (*given, *not_given)),
        *([("navigate", {"url": url})] for url in (token, f"{token}&tab=2", f"{folder_token}orders/5")),
        [("file_upload", {"selector": "#cv", "file": url_with_token})],
        [("file_upload", {"selector": "#cv", "file": token})],
        [
            (
                "finish",
                {
                    "status": "failed",
                    "reason": f"upload of {token} was rejected",
                    "extracted_output": {"uploaded": [token], "note": f"used {token}"},
                },
            )
        ],
    ]
    if in_skill:
        script.insert(0, [("load_skill", {"name": "resume"})])
    caller = _ScriptedCaller(script)
    page = _FakePage()
    run = WorkflowRunContext("t", "w_1", "wpid_1", "wr_1", None)
    run.secrets.update({f"placeholder_ab12_{name}": name for name in "xyuvw"})
    for key, names in {"portfolio": "xy", "site": "u", "gateway": "vw"}.items():
        run.parameters[key] = CredentialParameter.model_construct(key=key)
        run.values[key] = {name: f"placeholder_ab12_{name}" for name in names}
    manager = WorkflowContextManager()
    manager.workflow_run_contexts["wr_1"] = run
    monkeypatch.setattr(app, "WORKFLOW_CONTEXT_MANAGER", manager)
    ctx = SkyvernContext(workflow_run_id="wr_1", task_id="tsk_1")
    skyvern_context.set(ctx)
    try:
        outcome = await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(page),
            llm_caller=caller,
            goal=f"Apply to the role at {goal_url} and upload the attached resume.",
            goal_instructions=f"Start at {prompt_url}.",
            error_code_mapping={"CLOSED": f"The role at {error_url} is closed."},
            starting_url=own_url,
            parameters=parameters,
            skills=skills,
            resolve_typed_text=lambda text: get_actual_value_of_parameter_if_secret("wr_1", text),
        )
        assert ctx.runtime_secret_values == set()  # the customer's own URL is never enrolled in redaction
        assert ctx.active_credential_parameter_key == "portfolio"
    finally:
        skyvern_context.reset()

    assert captured_source["source"] == signed_url  # the real bytes reached the download call
    opened = [call[1]["url"] for call in page.calls if call[0] == "goto"]
    filled_in = [url.replace("placeholder_ab12_", "") for url in given]
    assert opened == [*filled_in, *not_given, signed_url, f"{signed_url}&tab=2", f"{folder_url}orders/5"]
    replies = [m["content"] for m in outcome.messages if m.get("role") == "tool"]
    told = [arguments for [(_, arguments)], reply in zip(script, replies) if "was not filled in" in reply]
    assert told == [*({"url": url} for url in not_given), {"selector": "#cv", "file": url_with_token}]

    user_prompt = next(m["content"] for m in outcome.messages if m.get("role") == "user")
    shown = next(m["content"] for m in outcome.messages if m.get("name") == "load_skill") if in_skill else user_prompt
    assert signature not in user_prompt + shown and credential_value not in user_prompt + shown
    assert token in shown
    assert plain_url in user_prompt  # nosemgrep: incomplete-url-substring-sanitization

    assert outcome.status == "failed"
    assert signed_url in outcome.reason  # nosemgrep: incomplete-url-substring-sanitization
    assert token not in outcome.reason
    assert outcome.extracted_output == {"uploaded": [signed_url], "note": f"used {signed_url}"}


_SIGNED_START = (
    "https://files.example.test/postings/closed.pdf?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Expires=2700"
    "&X-Amz-Signature=00112233445566778899aabbccddeeff99887766554433221100ffeeddccbbaa"
)


@pytest.mark.parametrize(
    ("starting_page", "fact"),
    [
        (StartingPage(status=404), "The starting page first answered HTTP 404. That is the first response only."),
        (
            StartingPage(
                error=FailedToNavigateToUrl(
                    url=_SIGNED_START, error_message=f"net::ERR_CONNECTION_REFUSED at {_SIGNED_START} as hunter2"
                )
            ),
            "The starting page did not load: net::ERR_CONNECTION_REFUSED at {token} as [withheld: sign-in link]",
        ),
    ],
    ids=["http_status", "load_error"],
)
@pytest.mark.asyncio
async def test_a_failed_start_reaches_the_model_beside_its_start_url_through_the_masking_boundary(
    starting_page: StartingPage, fact: str
) -> None:
    token = OpaqueUrlRefs(masked=None, refs={}).derive(_SIGNED_START)
    ctx = SkyvernContext(task_id="tsk_start")
    ctx.register_secret_value("hunter2", hide_from_model=True)
    skyvern_context.set(ctx)
    try:
        outcome = await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=_ScriptedCaller([[("finish", {"status": "completed", "reason": "found it elsewhere"})]]),
            goal="Read the posting.",
            parameters=None,
            starting_url=_SIGNED_START,
            starting_page=starting_page,
        )
    finally:
        skyvern_context.reset()

    user_prompt = next(m["content"] for m in outcome.messages if m.get("role") == "user")
    assert f"You start on: {token}\n{fact.format(token=token)}" in user_prompt
    assert "X-Amz-Signature" not in user_prompt and "hunter2" not in user_prompt


@pytest.mark.asyncio
async def test_signed_url_rendered_into_model_facing_text_reaches_model_only_as_a_resolvable_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A workflow template renders a file parameter into the goal, the system guidance, the block URL and an error
    # code's description, with no payload carrying it. Each must get the same treatment as the payload: token in,
    # real URL out.
    signature = "f1e2d3c4b5a697887766554433221100aabbccddeeff00112233445566778899"
    cover_signature = "99887766554433221100ffeeddccbbaa00112233445566778899aabbccddeeff"
    query = "?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Date=20260824T000000Z&X-Amz-Expires=2700&X-Amz-SignedHeaders=host"
    signed_url = f"https://files.example.test/uploads/0123456789abcdef/resume.pdf{query}&X-Amz-Signature={signature}"
    cover_url = (
        f"https://files.example.test/uploads/0123456789abcdef/cover.pdf{query}&X-Amz-Signature={cover_signature}"
    )
    start_signature = "00112233445566778899aabbccddeeff99887766554433221100ffeeddccbbaa"
    start_url = f"https://files.example.test/uploads/O'Brien/posting.pdf{query}&X-Amz-Signature={start_signature}"
    code_signature = "aabbccddeeff99887766554433221100ffeeddccbbaa00112233445566778899"
    code_url = f"https://files.example.test/uploads/0123456789abcdef/notice.pdf{query}&X-Amz-Signature={code_signature}"
    plain_url = "https://portfolio.example.test/jo"
    goal = f"Fill out the application.\n\nresume: {signed_url}\nportfolio: {plain_url}.\n"
    # Distinct URLs, so each token can only resolve through the refs minted from its own text.
    token = OpaqueUrlRefs(masked=None, refs={}).mint_in_text(signed_url)
    cover_token = OpaqueUrlRefs(masked=None, refs={}).mint_in_text(cover_url)
    code_token = OpaqueUrlRefs(masked=None, refs={}).mint_in_text(code_url)
    # The apostrophe is a legal path character that ends a prose URL match.
    start_token = OpaqueUrlRefs(masked=None, refs={}).derive(start_url)
    assert len({token, cover_token, code_token, start_token}) == 4 and cover_token.startswith("opaque_url_")

    import skyvern.utils.url_validators as urlv

    monkeypatch.setattr(urlv, "validate_fetch_url", lambda url: url)
    captured_sources: list[str] = []

    async def fake_download_file(source: str, output_dir: str | None = None, **kwargs: object) -> str:
        captured_sources.append(source)
        request_info = aiohttp.RequestInfo(url=yarl.URL(source), method="GET", headers={}, real_url=yarl.URL(source))
        raise aiohttp.ClientResponseError(request_info=request_info, history=(), status=400, message="Bad Request")

    import skyvern.forge.sdk.api.files as files_module

    monkeypatch.setattr(files_module, "download_file", fake_download_file)

    caller = _ScriptedCaller(
        [
            [("file_upload", {"selector": "#cv", "file": token})],
            [("file_upload", {"selector": "#cover", "file": cover_token})],
            [("file_upload", {"selector": "#notice", "file": code_token})],
            [("navigate", {"url": start_token})],
            [("finish", {"status": "failed", "reason": "upload rejected"})],
        ]
    )
    page = _FakePage()
    skyvern_context.set(SkyvernContext(task_id="tsk_goal"))
    try:
        outcome = await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(page),
            llm_caller=caller,
            goal=goal,
            parameters=None,
            starting_url=start_url,
            extra_system_guidance=f"Always attach the cover letter at {cover_url}",
            error_code_mapping={"CLOSED": f"The posting shows the notice at {code_url}"},
        )
    finally:
        skyvern_context.reset()

    user_prompt = next(m["content"] for m in outcome.messages if m.get("role") == "user")
    assert f"resume: {token}\n" in user_prompt
    assert f"You start on: {start_token}" in user_prompt
    assert f"portfolio: {plain_url}." in user_prompt  # nosemgrep: incomplete-url-substring-sanitization
    system_prompt = next(m["content"] for m in outcome.messages if m.get("role") == "system")
    assert f"Always attach the cover letter at {cover_token}" in system_prompt
    assert OPAQUE_URL_GUIDANCE in system_prompt
    (finish,) = (t["function"] for t in caller.sent_tools or [] if t["function"]["name"] == "finish")
    offered = finish["parameters"]["properties"]["error_code"]
    assert offered["enum"] == ["CLOSED", "NONE_OF_THESE"]
    assert f"- CLOSED: The posting shows the notice at {code_token}" in offered["description"]
    sent = json.dumps([outcome.messages, caller.sent_tools])
    assert all(sig not in sent for sig in (signature, cover_signature, code_signature, start_signature))
    assert captured_sources == [signed_url, cover_url, code_url]
    assert page.url == start_url


@pytest.mark.asyncio
@pytest.mark.parametrize(("block_type", "navigates"), [("validation", False), ("extraction", True), ("action", True)])
async def test_only_a_validation_block_is_refused_navigation(
    monkeypatch: pytest.MonkeyPatch, block_type: str, navigates: bool
) -> None:
    import skyvern.utils.url_validators as urlv

    monkeypatch.setattr(urlv, "validate_fetch_url", lambda url: url)
    start_url, other_url = "https://portal.example.test/case", "https://portal.example.test/other"
    caller = _ScriptedCaller(
        [[("navigate", {"url": other_url})], [("finish", {"status": "completed", "reason": "checked"})]]
    )
    page = _FakePage()
    page.url = start_url
    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(page),
        llm_caller=caller,
        goal="Check the case.",
        starting_url=start_url,
        block_type=block_type,
    )

    assert page.url == (other_url if navigates else start_url)
    navigate_result = next(m["content"] for m in outcome.messages if m.get("role") == "tool")
    assert navigate_result.startswith("refused") is not navigates


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("start_url", "from_page", "shown"),
    [
        ("https://portal.example.test/case?ticket=q8ZtR2vXk9LmP4sWb7NcY1hJd6FgT3aE", False, None),
        ("https://portal.example.test/case/42", False, "https://portal.example.test/case/42"),
        (
            "https://portal.example.test/results?ticket=7&name=jane",
            False,
            "https://portal.example.test/results?ticket=7&name=jane",
        ),
        # Read off the page an earlier block left, where a form may have put its values in the query.
        ("https://portal.example.test/results?ticket=7&name=jane", True, "https://portal.example.test/results?…"),
        ("https://portal.example.test/case/42", True, "https://portal.example.test/case/42"),
        ("https://portal.example.test/case?ticket=q8ZtR2vXk9LmP4sWb7NcY1hJd6FgT3aE", True, None),
        # An address whose own query is the marker was not withheld by anything.
        ("https://portal.example.test/results?…", True, "https://portal.example.test/results?…"),
    ],
)
async def test_a_start_url_the_browser_is_on_is_not_offered_as_a_destination(
    start_url: str, from_page: bool, shown: str | None
) -> None:
    caller = _ScriptedCaller([[("finish", {"status": "completed", "reason": "checked"})]])
    page = _FakePage()
    page.url = start_url
    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(page),
        llm_caller=caller,
        goal="Check that the case is open.",
        starting_url=start_url,
        starting_url_is_current=True,
        starting_url_from_page=from_page,
    )

    user_prompt = next(m["content"] for m in outcome.messages if m.get("role") == "user")
    assert "You start on" not in user_prompt
    # Labeled where the address is shown, outside it, exactly when this display withheld its query.
    withheld = shown is not None and shown != start_url
    # A signed address shows as its token either way.
    shown = shown or OpaqueUrlRefs(masked=None, refs={}).derive(start_url)
    assert f"You are already on this page ({shown})" in user_prompt
    assert ("ticket=" in user_prompt) is ("ticket=7" in shown)
    label = " (query withheld: incomplete, not an address to navigate to or return as a link)"
    assert (f"({shown}){label}" in user_prompt) is withheld
    assert user_prompt.count("query withheld") == withheld


@pytest.mark.asyncio
async def test_business_identifier_value_under_a_non_signing_key_stays_readable() -> None:
    # A token-shaped VALUE under an ordinary business KEY (order id, not a signing param) must never be
    # tokenized: neither in the payload nor in ordinary page content the model reads.
    order_id = "ORD2026AUG24X7Q1A"
    order_url = f"https://shop.example.test/orders?orderId={order_id}"
    parameters = {"order_url": order_url}

    class _OrderPage(_FakePage):
        async def content(self) -> str:
            return f"<html><body>Order {order_id} shipped</body></html>"

    script = [
        [("get_html", {})],
        [("finish", {"status": "completed", "reason": "done"})],
    ]
    caller = _ScriptedCaller(script)
    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_OrderPage()),
        llm_caller=caller,
        goal="check order status",
        parameters=parameters,
    )
    user_message = next(m for m in outcome.messages if m.get("role") == "user")["content"]
    assert order_url in user_message  # nosemgrep: incomplete-url-substring-sanitization
    assert "opaque_url_" not in user_message

    tool_messages = {m["name"]: m["content"] for m in outcome.messages if m.get("role") == "tool"}
    assert f"Order {order_id} shipped" in tool_messages["get_html"]


@pytest.mark.asyncio
async def test_hash_route_job_url_is_not_masked() -> None:
    # A SPA hash-route job URL is an ordinary payload value, not a signed URL: it must reach the
    # model verbatim in the user prompt, not as an opaque_url_ token.
    job_url = "https://careers.example.test/#/jobs/software-engineer-2026"
    parameters = {"job_url": job_url}
    caller = _ScriptedCaller([[("finish", {"status": "completed", "reason": "done"})]])
    ctx = SkyvernContext(task_id="tsk_2")
    skyvern_context.set(ctx)
    try:
        outcome = await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=caller,
            goal="Apply using the given job URL.",
            parameters=parameters,
        )
    finally:
        skyvern_context.reset()

    transcript = json.dumps(outcome.messages)
    assert job_url in transcript  # nosemgrep: incomplete-url-substring-sanitization
    assert "opaque_url_" not in transcript


@pytest.mark.asyncio
async def test_page_free_mode_does_not_mask_signed_urls() -> None:
    # Page-free mode has no tools to resolve an opaque_url_ token, so every model-facing URL stays verbatim.
    signed_url = "https://files.example.test/uploads/x?token=eyJhbGciOiJIUzI1NiJ9c2lnbmVkQ29ycmVjdEhvcnNl"
    caller = _ScriptedCaller([[("finish", {"status": "completed", "reason": "criteria hold"})]])
    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),  # never consulted: page_free has no tools
        llm_caller=caller,
        goal=f"assess {signed_url}",
        starting_url=signed_url,
        page_free=True,
        parameters={"u": signed_url},
        max_turns=4,
    )
    user_message = next(m for m in outcome.messages if m.get("role") == "user")["content"]
    assert f"assess {signed_url}" in user_message  # nosemgrep: incomplete-url-substring-sanitization
    assert "opaque_url_" not in user_message


@pytest.mark.asyncio
async def test_engine_forwards_download_hooks_without_a_download_order(monkeypatch: pytest.MonkeyPatch) -> None:
    loop_kwargs: dict[str, Any] = {}
    finish_kwargs: dict[str, Any] = {}
    watches: list[DownloadFailureWatch] = []
    closed: list[DownloadFailureWatch] = []

    class RecordingWatch(DownloadFailureWatch):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            watches.append(self)

        def close(self) -> None:
            closed.append(self)
            super().close()

    async def fake_loop(**kwargs: Any) -> LoopOutcome:
        loop_kwargs.update(kwargs)
        return LoopOutcome(status="completed", reason="ok")

    real_make_finish_tool = engine_mod.make_finish_tool

    def capturing_make_finish_tool(*args: Any, **kwargs: Any) -> Any:
        finish_kwargs.update(kwargs)
        return real_make_finish_tool(*args, **kwargs)

    tools_kwargs: dict[str, Any] = {}
    real_build = engine_mod.build_browser_tools

    def capturing_build(*args: Any, **kwargs: Any) -> Any:
        tools_kwargs.update(kwargs)
        return real_build(*args, **kwargs)

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", fake_loop)
    monkeypatch.setattr(engine_mod, "make_finish_tool", capturing_make_finish_tool)
    monkeypatch.setattr(engine_mod, "DownloadFailureWatch", RecordingWatch)
    monkeypatch.setattr(engine_mod, "build_browser_tools", capturing_build)

    async def probe() -> None:
        return None

    await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=_ScriptedCaller([]),
        goal="download the file",
        download_wait=probe,
        download_settle=_no_download_pending,
    )
    assert tools_kwargs["download_wait"] is probe
    assert finish_kwargs["download_settle"] is _no_download_pending
    download_prompt = loop_kwargs["system_prompt"]
    # One staged_downloads set is shared between the loop and the finish tool -- a name staged via
    # a billable tool call must be visible to the SAME finish-tool settle hook, not a divergent copy.
    assert loop_kwargs["staged_downloads"] is finish_kwargs["staged_downloads"]
    assert isinstance(loop_kwargs["staged_downloads"], set)
    [watch] = watches
    assert watch in closed
    assert finish_kwargs["download_facts"] is watch.facts

    await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()), llm_caller=_ScriptedCaller([]), goal="download the file"
    )
    assert len(watches) == 1
    assert finish_kwargs["download_facts"] is None
    assert (
        download_prompt.split("\n\nToday's date is")[0] == loop_kwargs["system_prompt"].split("\n\nToday's date is")[0]
    )


@pytest.mark.asyncio
async def test_engine_hands_an_unsaved_download_completion_back_once_through_the_finish_tool() -> None:
    reads: list[int] = []

    async def unsaved_downloads() -> dict[str, int]:
        reads.append(1)
        return {"capture_failed": 1}

    async def untold_downloads(_batch: str) -> dict[str, str]:
        return {"refused:g1": "The file big.bin was not saved."}

    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=_ScriptedCaller(
            [
                [("finish", {"status": "completed", "reason": "the export finished"})],
                [("finish", {"status": "failed", "reason": "the browser did not save the export"})],
            ]
        ),
        goal="download the file",
        download_settle=_no_download_pending,
        unsaved_downloads=unsaved_downloads,
        untold_downloads=untold_downloads,
    )

    assert outcome.status == "failed"
    assert reads == [1]
    results = [str(m["content"]) for m in outcome.messages if m.get("role") == "tool" and m.get("name") == "finish"]
    assert len(results) == 2, results
    assert "capture_failed: 1" in results[0] and "The file big.bin was not saved." in results[0]


@pytest.mark.asyncio
async def test_engine_drops_download_hooks_in_page_free_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    loop_kwargs: dict[str, Any] = {}
    finish_kwargs: dict[str, Any] = {}

    async def fake_loop(**kwargs: Any) -> LoopOutcome:
        loop_kwargs.update(kwargs)
        return LoopOutcome(status="completed", reason="ok")

    real_make_finish_tool = engine_mod.make_finish_tool

    def capturing_make_finish_tool(*args: Any, **kwargs: Any) -> Any:
        finish_kwargs.update(kwargs)
        return real_make_finish_tool(*args, **kwargs)

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", fake_loop)
    monkeypatch.setattr(engine_mod, "make_finish_tool", capturing_make_finish_tool)

    async def probe() -> None:
        return None

    async def verification_blocker(_status: str) -> str | None:
        return "no code arrived"

    await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=_ScriptedCaller([]),
        goal="validate the record",
        page_free=True,
        download_wait=probe,
        download_settle=_no_download_pending,
        verification_blocker=verification_blocker,
    )
    assert finish_kwargs["download_settle"] is None
    assert finish_kwargs["verification_blocker"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("page_free", [False, True])
async def test_engine_system_prompt_carries_the_current_date(monkeypatch: pytest.MonkeyPatch, page_free: bool) -> None:
    # A relative-date goal ("two weeks from today") is unanswerable without a reference date; the
    # model was observed typing past dates. The date is computed at assembly, never hardcoded.
    from datetime import UTC, datetime

    from skyvern.forge.taskv3 import engine as engine_mod
    from skyvern.forge.taskv3.loop import LoopOutcome

    loop_kwargs: dict[str, Any] = {}

    async def fake_loop(**kwargs: Any) -> LoopOutcome:
        loop_kwargs.update(kwargs)
        return LoopOutcome(status="completed", reason="ok")

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", fake_loop)
    before = datetime.now(UTC)
    await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=_ScriptedCaller([]),
        goal="fill in the date available: two weeks from today",
        page_free=page_free,
    )
    after = datetime.now(UTC)
    system_prompt = loop_kwargs["system_prompt"]
    assert any(
        f"Today's date is {d.strftime('%Y-%m-%d')} ({d.strftime('%A')})" in system_prompt for d in (before, after)
    ), system_prompt[-300:]


@pytest.mark.asyncio
async def test_engine_system_prompt_dates_in_the_runs_timezone(monkeypatch: pytest.MonkeyPatch) -> None:
    # The browser runs in the proxy's timezone (browser_factory sets ctx.tz_info); the stated date
    # must be that zone's today, or UTC drifts a day ahead of/behind the page every evening.
    from datetime import UTC, datetime
    from zoneinfo import ZoneInfo

    from skyvern.forge.taskv3 import engine as engine_mod
    from skyvern.forge.taskv3.loop import LoopOutcome

    loop_kwargs: dict[str, Any] = {}

    async def fake_loop(**kwargs: Any) -> LoopOutcome:
        loop_kwargs.update(kwargs)
        return LoopOutcome(status="completed", reason="ok")

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", fake_loop)
    # One of the two extreme zones is always on a different calendar day than UTC.
    tz = next(
        z
        for z in (ZoneInfo("Pacific/Kiritimati"), ZoneInfo("Etc/GMT+12"))
        if datetime.now(z).date() != datetime.now(UTC).date()
    )
    ctx = SkyvernContext(task_id="tsk_tz")
    ctx.tz_info = tz
    skyvern_context.set(ctx)
    try:
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=_ScriptedCaller([]),
            goal="fill in the date available: two weeks from today",
        )
    finally:
        skyvern_context.reset()
    system_prompt = loop_kwargs["system_prompt"]
    assert f"Today's date is {datetime.now(tz).strftime('%Y-%m-%d')}" in system_prompt, system_prompt[-200:]
    assert f"Today's date is {datetime.now(UTC).strftime('%Y-%m-%d')}" not in system_prompt


@pytest.mark.asyncio
async def test_engine_drops_a_leftover_refresh_signal_when_the_loop_is_cancelled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The run context outlives the run: a signal raised as the loop was cancelled must not fire on
    # the next block's first action.
    async def _cancelled_loop(*args: Any, **kwargs: Any) -> Any:
        skyvern_context.current().refresh_working_page = True
        raise asyncio.CancelledError()

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", _cancelled_loop)
    ctx = SkyvernContext(task_id="tsk_refresh_cancelled")
    skyvern_context.set(ctx)
    try:
        with pytest.raises(asyncio.CancelledError):
            await run_task_v3_agent_loop(
                page_provider=_fixed_page_provider(_FakePage()), llm_caller=_ScriptedCaller([]), goal="noop"
            )
    finally:
        skyvern_context.reset()
    assert ctx.refresh_working_page is False


def test_caller_level_bridge_check_denies_raw_client_dispatch() -> None:
    # A custom/BYO model can be NAMED gpt-5.6-* yet dispatch through the raw OpenAI client branch,
    # which never bridges — the dict form there is a schema violation on every call. The caller-level
    # check must deny on dispatch path, whatever the name says.
    from types import SimpleNamespace

    from skyvern.forge.sdk.api.llm.api_handler_factory import LLMCaller
    from skyvern.schemas.llm import LLMConfig

    config = LLMConfig(
        model_name="openrouter/gpt-5.6-custom",
        required_env_vars=[],
        supports_vision=True,
        add_assistant_prefix=False,
        reasoning_effort="high",
    )
    raw_client_self = SimpleNamespace(
        openai_client=object(), _custom_openrouter=False, llm_config=config, original_llm_key="X"
    )
    assert LLMCaller.uses_openai_responses_bridge(raw_client_self) is False
    openrouter_self = SimpleNamespace(
        openai_client=None, _custom_openrouter=True, llm_config=config, original_llm_key="X"
    )
    assert LLMCaller.uses_openai_responses_bridge(openrouter_self) is False
    litellm_self = SimpleNamespace(
        openai_client=None, _custom_openrouter=False, llm_config=config, original_llm_key="X"
    )
    assert LLMCaller.uses_openai_responses_bridge(litellm_self) is True


def test_engine_omits_summary_when_caller_denies_the_bridge() -> None:
    from skyvern.schemas.llm import LLMConfig

    caller = _ScriptedCaller([])
    caller.uses_openai_responses_bridge = lambda: False
    caller.llm_config = LLMConfig(
        model_name="gpt-5.6-luna",
        required_env_vars=[],
        supports_vision=True,
        add_assistant_prefix=False,
        reasoning_effort="high",
    )
    assert reasoning_effort_with_summary(caller) is None


def test_bridge_check_mirrors_litellm_dispatched_name_only() -> None:
    # litellm decides the bridge from the DISPATCHED model string alone. A model_info label saying
    # gpt-5.6 must NOT flip the gate for an opaque deployment alias: litellm would not bridge that
    # call, and the dict form would reach a chat-completions endpoint.
    from skyvern.schemas.llm import LiteLLMParams, LLMConfig

    aliased = LLMConfig(
        model_name="azure/opaque-deployment-alias",
        required_env_vars=[],
        supports_vision=True,
        add_assistant_prefix=False,
        reasoning_effort="high",
        litellm_params=LiteLLMParams(model_info={"model_name": "azure/gpt-5.6-sol"}),
    )
    assert LLMAPIHandlerFactory.uses_openai_responses_bridge(aliased) is False
    dispatched_named = LLMConfig(
        model_name="azure/gpt-5.6-sol-deployment",
        required_env_vars=[],
        supports_vision=True,
        add_assistant_prefix=False,
        reasoning_effort="high",
    )
    assert LLMAPIHandlerFactory.uses_openai_responses_bridge(dispatched_named) is True


def test_bridge_check_denies_router_with_non_bridge_fallback_group() -> None:
    # A mixed router could hand the dict reasoning_effort to a non-bridge fallback deployment,
    # which rejects it — every serving deployment must qualify.
    from skyvern.schemas.llm import LLMRouterConfig, LLMRouterModelConfig

    config = LLMRouterConfig(
        model_name="mixed-router",
        required_env_vars=[],
        supports_vision=True,
        add_assistant_prefix=False,
        model_list=[
            LLMRouterModelConfig(
                model_name="primary-group",
                litellm_params={"model": "gpt-5.6-luna"},
                model_info={"model_name": "gpt-5.6-luna"},
            ),
            LLMRouterModelConfig(
                model_name="fallback-group",
                litellm_params={"model": "gpt-4.1"},
                model_info={"model_name": "gpt-4.1"},
            ),
        ],
        main_model_group="primary-group",
        fallback_model_group="fallback-group",
        reasoning_effort="high",
    )
    assert LLMAPIHandlerFactory.uses_openai_responses_bridge(config) is False


def test_caller_level_bridge_check_denies_custom_llm_keys() -> None:
    # A custom/BYO key routes litellm at an arbitrary api_base that need not implement
    # /v1/responses, whatever the user named the model — default-deny.
    from types import SimpleNamespace

    from skyvern.forge.sdk.api.llm.api_handler_factory import LLMCaller
    from skyvern.forge.sdk.api.llm.custom_llm_registry import CUSTOM_LLM_KEY_PREFIX
    from skyvern.schemas.llm import LLMConfig

    config = LLMConfig(
        model_name="openai/gpt-5.6-byo",
        required_env_vars=[],
        supports_vision=True,
        add_assistant_prefix=False,
        reasoning_effort="high",
    )
    custom_self = SimpleNamespace(
        openai_client=None,
        _custom_openrouter=False,
        llm_config=config,
        original_llm_key=f"{CUSTOM_LLM_KEY_PREFIX}abc123",
    )
    assert LLMCaller.uses_openai_responses_bridge(custom_self) is False


def test_caller_level_bridge_check_denies_openai_provider_with_custom_api_base() -> None:
    # The built-in OPENAI_COMPATIBLE registration (configurable key name) dispatches openai/<model>
    # at an arbitrary api_base that need not implement /v1/responses — deny. Azure legitimately
    # carries an api_base and does bridge.
    from types import SimpleNamespace

    from skyvern.forge.sdk.api.llm.api_handler_factory import LLMCaller
    from skyvern.schemas.llm import LiteLLMParams, LLMConfig

    compat = LLMConfig(
        model_name="openai/gpt-5.6-selfhosted",
        required_env_vars=[],
        supports_vision=True,
        add_assistant_prefix=False,
        reasoning_effort="high",
        litellm_params=LiteLLMParams(api_base="https://byo.example.internal/v1"),
    )
    compat_self = SimpleNamespace(
        openai_client=None, _custom_openrouter=False, llm_config=compat, original_llm_key="OPENAI_COMPATIBLE"
    )
    assert LLMCaller.uses_openai_responses_bridge(compat_self) is False

    azure = LLMConfig(
        model_name="azure/gpt-5.6-sol-deployment",
        required_env_vars=[],
        supports_vision=True,
        add_assistant_prefix=False,
        reasoning_effort="high",
        litellm_params=LiteLLMParams(api_base="https://example.openai.azure.com"),
    )
    azure_self = SimpleNamespace(
        openai_client=None, _custom_openrouter=False, llm_config=azure, original_llm_key="AZURE_OPENAI_GPT5_6_SOL"
    )
    assert LLMCaller.uses_openai_responses_bridge(azure_self) is True


@pytest.mark.asyncio
async def test_terminal_log_carries_the_guard_class_that_ended_the_run() -> None:
    # The class a guard verdict used to prefix onto the customer-facing reason lives here now, one row
    # per run (SKY-16271): a dashboard counting how often a policy ends a run reads this field, so it
    # has to survive the trip out of the loop.
    async def _lost_page() -> Any:
        raise MissingBrowserStatePage(task_id="tsk_lost")

    script = [[("click", {"selector": "#go"})], [("finish", {"status": "completed", "reason": "never runs"})]]
    with capture_logs() as logs:
        outcome = await run_task_v3_agent_loop(page_provider=_lost_page, llm_caller=_ScriptedCaller(script), goal="x")
    terminal = [e for e in logs if e.get("event") == "taskv3 engine loop finished"]
    assert outcome.status == "failed"
    assert terminal[0]["status"] == "failed"
    assert terminal[0]["guard"] == BROWSER_LOST_GUARD
    assert terminal[0]["llm_key"] == "SCRIPTED_TEST_KEY"

    # A model-authored verdict carries no guard, so the field partitions cleanly.
    with capture_logs() as logs:
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=_ScriptedCaller([[("finish", {"status": "completed", "reason": "ok"})]]),
            goal="x",
        )
    terminal = [e for e in logs if e.get("event") == "taskv3 engine loop finished"]
    assert terminal[0]["guard"] is None


async def _run_with_application_context_arm(
    monkeypatch: pytest.MonkeyPatch,
    arm: str,
    script: list[list[tuple[str, dict[str, Any]]]],
    *,
    hook: Any = ("TIER ONE", "AGE TEXT", "SIX TEXT"),
    page_free: bool = False,
    payload_check: tuple[str | None, str] = ("SIX AND TIER ONE", "rendered"),
    block_type: BlockType | None = None,
    caller_type: type[_ScriptedCaller] = _ScriptedCaller,
) -> tuple[Any, _ScriptedCaller, dict[str, Any], list[Any]]:
    """Today's hooks qualify the payload; the audit hook records that it ran, whatever the run declares."""
    context_calls: list[Any] = []
    audit_calls: list[Any] = []
    payload_hook_calls: list[str] = []

    async def audit(parameters: Any, *, goal: str, organization_id: Any, step: Any, declaring: Any = "absent") -> None:
        audit_calls.append(declaring)

    def texts(parameters: Any) -> Any:
        context_calls.append(parameters)
        return hook

    def age_hook(parameters: Any) -> tuple[str | None, str]:
        payload_hook_calls.append("age")
        return ("AGE TEXT", "rendered")

    def defaults_hook(parameters: Any) -> tuple[str | None, str]:
        payload_hook_calls.append("defaults")
        return payload_check

    monkeypatch.setattr(app.AGENT_FUNCTION, "task_v3_age_default", age_hook)
    monkeypatch.setattr(app.AGENT_FUNCTION, "task_v3_application_defaults", defaults_hook)
    monkeypatch.setattr(app.AGENT_FUNCTION, "task_v3_application_context_texts", texts)
    monkeypatch.setattr(app.AGENT_FUNCTION, "task_v3_answer_basis_audit", audit)
    ctx = SkyvernContext()
    ctx.run_arms = {APPLICATION_CONTEXT_FLAG: ("wr_1", arm)}
    skyvern_context.set(ctx)
    caller = caller_type(script)
    try:
        with capture_logs() as logs:
            outcome = await run_task_v3_agent_loop(
                page_provider=_fixed_page_provider(_FakePage()),
                llm_caller=caller,
                goal="Apply.",
                parameters={"resume": "text"},
                page_free=page_free,
                block_type=block_type,
            )
    finally:
        skyvern_context.reset()
    terminal = next(e for e in logs if e.get("event") == "taskv3 engine loop finished")
    declaring_run = arm == "treatment" and hook is not None and not page_free and block_type != BlockType.EXTRACTION
    assert audit_calls == ([] if page_free else [True if declaring_run else "absent"])
    # A declaring run reads every log fact off its one context call.
    assert payload_hook_calls == ([] if page_free or declaring_run else ["age", "defaults"])
    return outcome, caller, terminal, context_calls


def _user_texts(outcome: Any) -> list[str]:
    return [m["content"] for m in outcome.messages if m["role"] == "user" and isinstance(m.get("content"), str)]


def _sent_tool_names(caller: _ScriptedCaller) -> set[str]:
    return {tool["function"]["name"] for tool in caller.sent_tools or []}


_FINISH_ONLY = [[("finish", {"status": "completed", "reason": "ok"})]]


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", ["control", "unrandomized"])
async def test_application_context_arm_off_leaves_the_run_as_today(monkeypatch: pytest.MonkeyPatch, arm: str) -> None:
    outcome, caller, terminal, context_calls = await _run_with_application_context_arm(monkeypatch, arm, _FINISH_ONLY)
    assert context_calls == []
    assert "declare_application_context" not in _sent_tool_names(caller)
    users = _user_texts(outcome)
    assert users[0].endswith("\n\nAGE TEXT\n\nSIX AND TIER ONE")
    assert not any("declare_application_context" in text for text in users)
    assert (terminal["age_default_rendered"], terminal["application_defaults_rendered"]) == (True, True)
    assert (terminal["application_context_arm"], terminal["application_context"]) == (arm, None)
    assert terminal["application_defaults_delivered"] is None
    assert (terminal["age_default_reason"], terminal["application_defaults_reason"]) == ("rendered", "rendered")
    assert terminal["application_payload_qualified"] is True
    assert terminal["answer_audit_trigger"] is None


@pytest.mark.asyncio
async def test_a_declared_yes_delivers_the_defaults_once_after_the_first_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    outcome, caller, terminal, _ = await _run_with_application_context_arm(
        monkeypatch,
        "treatment",
        [
            [("declare_application_context", {"is_job_application": True})],
            [("declare_application_context", {"is_job_application": True})],
            [("finish", {"status": "completed", "reason": "ok"})],
        ],
    )
    assert "declare_application_context" in _sent_tool_names(caller)
    users = _user_texts(outcome)
    assert users[0].endswith("\n\nTIER ONE")
    assert users.count("AGE TEXT\n\nSIX TEXT") == 1
    assert terminal["application_context"] == "yes_declared"
    assert terminal["application_defaults_delivered"] is True
    assert (terminal["age_default_rendered"], terminal["application_defaults_rendered"]) == (True, True)
    assert terminal["application_payload_qualified"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_turn,state",
    [
        ([("declare_application_context", {"is_job_application": False})], "no_declared"),
        ([], "no_implicit"),
    ],
)
async def test_a_payload_qualified_run_without_a_yes_keeps_tier_one_and_the_audit_and_loses_the_defaults(
    monkeypatch: pytest.MonkeyPatch, first_turn: list[tuple[str, dict[str, Any]]], state: str
) -> None:
    script = [*([first_turn] if first_turn else []), *_FINISH_ONLY, *_FINISH_ONLY]
    outcome, _, terminal, _ = await _run_with_application_context_arm(monkeypatch, "treatment", script)
    joined = "\n".join(_user_texts(outcome))
    assert _user_texts(outcome)[0].endswith("\n\nTIER ONE")
    assert "AGE TEXT" not in joined and "SIX" not in joined
    assert terminal["application_context"] == state
    assert terminal["application_defaults_delivered"] is False
    assert (terminal["age_default_rendered"], terminal["application_defaults_rendered"]) == (False, False)
    assert terminal["application_payload_qualified"] is True


@pytest.mark.asyncio
async def test_a_yes_on_a_run_the_payload_check_misses_logs_the_two_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    outcome, _, terminal, _ = await _run_with_application_context_arm(
        monkeypatch,
        "treatment",
        [[("declare_application_context", {"is_job_application": True})], *_FINISH_ONLY],
        hook=(None, "AGE TEXT", "SIX TEXT"),
    )
    assert "AGE TEXT\n\nSIX TEXT" in _user_texts(outcome)
    assert terminal["application_payload_qualified"] is False
    assert terminal["application_defaults_delivered"] is True
    assert terminal["application_defaults_reason"] == "not_job_application"


@pytest.mark.asyncio
async def test_a_withheld_age_text_stays_out_of_a_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    outcome, _, terminal, _ = await _run_with_application_context_arm(
        monkeypatch,
        "treatment",
        [[("declare_application_context", {"is_job_application": True})], *_FINISH_ONLY],
        hook=("TIER ONE", None, "SIX TEXT"),
    )
    assert "SIX TEXT" in _user_texts(outcome)
    assert (terminal["age_default_rendered"], terminal["application_defaults_rendered"]) == (False, True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "hook,age_reason,defaults_reason,qualified",
    [
        (("TIER ONE", "AGE TEXT", "SIX TEXT"), "rendered", "rendered", True),
        (("TIER ONE", None, "SIX TEXT"), "age_field_present", "rendered", True),
        ((None, "AGE TEXT", "SIX TEXT"), "not_job_application", "not_job_application", False),
        ((None, None, "SIX TEXT"), "not_job_application", "not_job_application", False),
    ],
)
async def test_a_declaring_run_logs_the_payload_check_values_from_its_one_context_call(
    monkeypatch: pytest.MonkeyPatch, hook: Any, age_reason: str, defaults_reason: str, qualified: bool
) -> None:
    _, _, terminal, context_calls = await _run_with_application_context_arm(
        monkeypatch, "treatment", _FINISH_ONLY, hook=hook
    )
    assert len(context_calls) == 1
    assert (terminal["age_default_reason"], terminal["application_defaults_reason"]) == (age_reason, defaults_reason)
    assert terminal["application_payload_qualified"] is qualified


async def _run_declaring_audit(
    monkeypatch: pytest.MonkeyPatch,
    script: list[list[tuple[str, dict[str, Any]]]],
    *,
    task_text: str | None,
    audit_present: bool = True,
    log_only_arm: str = "control",
) -> tuple[dict[str, Any], dict[str, Any], list[bool]]:
    """Runs a treatment run with `probe_armed` tool calls in the script, each reading the audit's armed state."""
    applied: dict[str, Any] = {}
    readings: list[bool] = []

    async def audit_hook(parameters: Any, *, goal: str, organization_id: Any, step: Any, declaring: bool) -> Any:
        assert declaring is True
        return object() if audit_present else None

    def spy(tools: list[Any], answer_audit: Any, **kwargs: Any) -> None:
        applied.update(kwargs, audit=answer_audit)

    async def probe(args: dict[str, Any]) -> ToolResult:
        readings.append(applied["armed"]())
        return ToolResult.ok("read")

    monkeypatch.setattr(app.AGENT_FUNCTION, "task_v3_application_context_texts", lambda p: (task_text, "AGE", "SIX"))
    monkeypatch.setattr(app.AGENT_FUNCTION, "task_v3_answer_basis_audit", audit_hook)
    monkeypatch.setattr(engine_mod, "apply_answer_basis_audit", spy)
    ctx = SkyvernContext()
    ctx.run_arms = {APPLICATION_CONTEXT_FLAG: ("wr_1", "treatment"), ANSWER_AUDIT_LOG_ONLY_FLAG: ("wr_1", log_only_arm)}
    skyvern_context.set(ctx)
    try:
        with capture_logs() as logs:
            await run_task_v3_agent_loop(
                page_provider=_fixed_page_provider(_FakePage()),
                llm_caller=_ScriptedCaller(script),
                goal="Apply.",
                parameters={"background": "text"},
                extra_tools=[ToolSpec(name="probe_armed", description="", parameters={}, handler=probe)],
            )
    finally:
        skyvern_context.reset()
    return applied, next(e for e in logs if e.get("event") == "taskv3 engine loop finished"), readings


_PROBE = [("probe_armed", {})]
_DECLARE_YES = [("declare_application_context", {"is_job_application": True})]
_DECLARE_NO = [("declare_application_context", {"is_job_application": False})]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "task_text,script,readings,trigger,active",
    [
        (None, [_PROBE, _DECLARE_YES, _PROBE, *_FINISH_ONLY], [False, True], "declaration", False),
        (None, [_PROBE, _DECLARE_NO, _PROBE, *_FINISH_ONLY], [False, False], None, False),
        (None, [_PROBE, _PROBE, *_FINISH_ONLY], [False, False], None, False),
        ("TIER ONE", [_PROBE, _DECLARE_NO, _PROBE, *_FINISH_ONLY], [True, True], "payload", True),
    ],
    ids=["key-miss-yes", "key-miss-no", "key-miss-silent", "key-hit-armed-from-turn-1"],
)
async def test_the_audit_arms_on_the_payload_check_or_a_declared_yes(
    monkeypatch: pytest.MonkeyPatch,
    task_text: str | None,
    script: Any,
    readings: list[bool],
    trigger: str | None,
    active: bool,
) -> None:
    _, terminal, seen = await _run_declaring_audit(monkeypatch, script, task_text=task_text)
    assert seen == readings
    assert (terminal["answer_audit_trigger"], terminal["answer_audit_active"]) == (trigger, active)


@pytest.mark.asyncio
@pytest.mark.parametrize("declared_only_log_only", [True, False], ids=["4b", "4a"])
@pytest.mark.parametrize(
    "task_text,log_only_arm,expected_4b,expected_4a",
    [
        (None, "control", True, False),
        (None, "treatment", True, True),
        ("TIER ONE", "control", False, False),
        ("TIER ONE", "treatment", True, True),
    ],
)
async def test_only_a_run_armed_by_its_declaration_alone_changes_mode_with_the_one_constant(
    monkeypatch: pytest.MonkeyPatch,
    declared_only_log_only: bool,
    task_text: str | None,
    log_only_arm: str,
    expected_4b: bool,
    expected_4a: bool,
) -> None:
    monkeypatch.setattr(engine_mod, "DECLARED_ONLY_AUDIT_LOG_ONLY", declared_only_log_only)
    applied, _, _ = await _run_declaring_audit(
        monkeypatch, _FINISH_ONLY, task_text=task_text, log_only_arm=log_only_arm
    )
    assert applied["log_only"] is (expected_4b if declared_only_log_only else expected_4a)
    # The hold lines of a declaration-only run are told apart from the log-only arm's whichever mode it runs in.
    assert ("answer_audit_trigger" in applied["log_fields"]) is (task_text is None)


def test_the_declared_only_audit_defaults_to_log_only() -> None:
    assert engine_mod.DECLARED_ONLY_AUDIT_LOG_ONLY is True


@pytest.mark.asyncio
@pytest.mark.parametrize("task_text", [None, "TIER ONE"], ids=["key-miss", "key-hit"])
async def test_the_kill_switch_leaves_a_declared_yes_without_an_audit(
    monkeypatch: pytest.MonkeyPatch, task_text: str | None
) -> None:
    applied, terminal, _ = await _run_declaring_audit(
        monkeypatch, [_DECLARE_YES, *_FINISH_ONLY], task_text=task_text, audit_present=False
    )
    assert applied["audit"] is None
    assert (terminal["answer_audit_trigger"], terminal["answer_audit_active"]) == (None, False)


@pytest.mark.asyncio
async def test_a_run_that_never_gets_a_turn_reads_not_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _canceled() -> bool:
        return True

    monkeypatch.setattr(app.AGENT_FUNCTION, "task_v3_application_context_texts", lambda p: ("TIER", "AGE", "SIX"))
    ctx = SkyvernContext()
    ctx.run_arms = {APPLICATION_CONTEXT_FLAG: ("wr_1", "treatment")}
    skyvern_context.set(ctx)
    try:
        with capture_logs() as logs:
            outcome = await run_task_v3_agent_loop(
                page_provider=_fixed_page_provider(_FakePage()),
                llm_caller=_ScriptedCaller(_FINISH_ONLY),
                goal="Apply.",
                parameters={"resume": "text"},
                should_cancel=_canceled,
            )
    finally:
        skyvern_context.reset()
    assert outcome.status == "canceled"
    terminal = next(e for e in logs if e.get("event") == "taskv3 engine loop finished")
    assert terminal["application_context"] == "not_asked"


@pytest.mark.asyncio
@pytest.mark.parametrize("block_type", list(BlockType))
async def test_an_extraction_block_is_not_offered_the_declaration_but_still_reads_its_arm(
    monkeypatch: pytest.MonkeyPatch, block_type: BlockType
) -> None:
    arm_reads: list[str] = []

    def spy(flag: str, forced: bool) -> bool:
        arm_reads.append(flag)
        return real_run_arm_enabled(flag, forced)

    real_run_arm_enabled = engine_mod.run_arm_enabled
    monkeypatch.setattr(engine_mod, "run_arm_enabled", spy)
    outcome, caller, terminal, context_calls = await _run_with_application_context_arm(
        monkeypatch, "treatment", _FINISH_ONLY, block_type=block_type
    )
    offered = block_type != BlockType.EXTRACTION
    assert arm_reads.count(APPLICATION_CONTEXT_FLAG) == 1
    assert terminal["application_context_arm"] == "treatment"
    assert len(context_calls) == (1 if offered else 0)
    assert ("declare_application_context" in _sent_tool_names(caller)) is offered
    assert any("declare_application_context" in text for text in _user_texts(outcome)) is offered
    assert (terminal["application_context"] is None) is not offered


class _RequestRecordingCaller(_ScriptedCaller):
    def __init__(self, script: list[list[tuple[str, dict[str, Any]]]]) -> None:
        super().__init__(script)
        self.requests: list[dict[str, Any]] = []

    async def call(self, **kwargs: Any) -> dict[str, Any]:
        self.requests.append({**copy.deepcopy(kwargs), "message_history": copy.deepcopy(self.message_history)})
        return await super().call(**kwargs)


@pytest.mark.asyncio
async def test_a_treatment_extraction_block_sends_the_control_request(monkeypatch: pytest.MonkeyPatch) -> None:
    runs = {}
    for arm in ("control", "treatment"):
        outcome, caller, terminal, _ = await _run_with_application_context_arm(
            monkeypatch, arm, _FINISH_ONLY, block_type=BlockType.EXTRACTION, caller_type=_RequestRecordingCaller
        )
        assert isinstance(caller, _RequestRecordingCaller) and caller.requests
        assert terminal["application_context_arm"] == arm
        runs[arm] = (caller.requests, outcome.messages, caller.sent_tools)
    assert runs["treatment"] == runs["control"]


@pytest.mark.asyncio
async def test_a_page_free_run_gets_no_application_context(monkeypatch: pytest.MonkeyPatch) -> None:
    outcome, caller, terminal, context_calls = await _run_with_application_context_arm(
        monkeypatch, "treatment", _FINISH_ONLY, page_free=True
    )
    assert context_calls == []
    assert "declare_application_context" not in _sent_tool_names(caller)
    assert not any("declare_application_context" in text for text in _user_texts(outcome))
    assert terminal["application_context"] is None


@pytest.mark.asyncio
async def test_no_hook_texts_means_no_tool_and_no_notice_even_on_treatment(monkeypatch: pytest.MonkeyPatch) -> None:
    outcome, caller, terminal, _ = await _run_with_application_context_arm(
        monkeypatch, "treatment", _FINISH_ONLY, hook=None
    )
    assert "declare_application_context" not in _sent_tool_names(caller)
    assert not any("declare_application_context" in text for text in _user_texts(outcome))
    assert _user_texts(outcome)[0].endswith("\n\nAGE TEXT\n\nSIX AND TIER ONE")
    assert terminal["application_context"] is None


@pytest.mark.asyncio
async def test_operator_defaults_ride_the_task_message_only_and_leave_the_system_prompt_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    Hook = tuple[str | None, str] | None

    async def run(age: Hook, application: Hook) -> tuple[str, str, dict[str, Any]]:
        monkeypatch.setattr(app.AGENT_FUNCTION, "task_v3_age_default", lambda parameters: age)
        monkeypatch.setattr(app.AGENT_FUNCTION, "task_v3_application_defaults", lambda parameters: application)
        with capture_logs() as logs:
            outcome = await run_task_v3_agent_loop(
                page_provider=_fixed_page_provider(_FakePage()),
                llm_caller=_ScriptedCaller([[("finish", {"status": "completed", "reason": "ok"})]]),
                goal="Apply.",
                parameters={"resume": "text"},
            )
        by_role = {m["role"]: m["content"] for m in outcome.messages if m.get("role") in ("system", "user")}
        terminal = next(e for e in logs if e.get("event") == "taskv3 engine loop finished")
        return by_role["system"], by_role["user"], terminal

    base_system, base_user, base_log = await run(None, None)
    withheld_system, withheld_user, withheld_log = await run((None, "age_field_present"), None)
    age_system, age_user, age_log = await run(("AGE DEFAULT TEXT", "rendered"), None)
    both_system, both_user, both_log = await run((None, "age_field_present"), ("APPLICATION DEFAULTS TEXT", "rendered"))
    all_system, all_user, all_log = await run(
        ("AGE DEFAULT TEXT", "rendered"), ("APPLICATION DEFAULTS TEXT", "rendered")
    )

    assert base_system.startswith(SYSTEM_PROMPT)
    assert base_system == withheld_system == age_system == both_system == all_system
    assert base_user == withheld_user and age_user == base_user + "\n\nAGE DEFAULT TEXT"
    assert both_user == base_user + "\n\nAPPLICATION DEFAULTS TEXT"
    assert all_user == base_user + "\n\nAGE DEFAULT TEXT\n\nAPPLICATION DEFAULTS TEXT"
    assert (base_log["age_default_rendered"], base_log["age_default_reason"]) == (False, None)
    assert (withheld_log["age_default_rendered"], withheld_log["age_default_reason"]) == (False, "age_field_present")
    assert (age_log["age_default_rendered"], age_log["age_default_reason"]) == (True, "rendered")
    # Each default keeps its own field, so one entry's outcome read never counts the other's renders.
    assert (both_log["age_default_rendered"], both_log["application_defaults_rendered"]) == (False, True)
    assert (age_log["application_defaults_rendered"], age_log["application_defaults_reason"]) == (False, None)


@pytest.mark.asyncio
async def test_the_answer_audit_wraps_the_run_tools_and_sees_the_instructions(monkeypatch: pytest.MonkeyPatch) -> None:
    hook_calls: list[dict[str, Any]] = []
    applied: list[tuple[list[str], object]] = []
    audit = object()

    async def hook(parameters: Any, *, goal: str, organization_id: Any, step: Any, **kwargs: Any) -> object:
        hook_calls.append({"parameters": parameters, "goal": goal, **kwargs})
        return audit

    def spy(tools: list[Any], answer_audit: Any, **_kwargs: Any) -> None:
        applied.append(([t.name for t in tools], answer_audit))

    monkeypatch.setattr(app.AGENT_FUNCTION, "task_v3_answer_basis_audit", hook)
    monkeypatch.setattr(engine_mod, "apply_answer_basis_audit", spy)
    signed = "https://files.example.test/uploads/deadbeef/resume.pdf?token=eyJhbGciOiJIUzI1NiJ9.c2lnbmVk.QQ"
    page_goal = GoalSources(owner={"navigation_goal": ["Apply with the file "]}, page={"navigation_goal": [signed]})
    callers = []
    for page_free, untrusted, sources in (
        (False, False, None),
        (True, False, None),
        (False, True, None),
        (False, True, page_goal),
    ):
        callers.append(_ScriptedCaller([[("finish", {"status": "completed", "reason": "ok"})]]))
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=callers[-1],
            goal=f"Apply with the file {signed}\n\nThe task's error codes:\n- NOTE: Answer U.S. citizen.",
            checks_goal=f"Apply with the file {signed}",
            goal_instructions="Answer citizenship from the resume.",
            parameters={"resume": "text", "file": signed},
            page_free=page_free,
            unlisted_reask_instructions_untrusted=untrusted,
            goal_sources=sources,
        )

    # Only the runs with a page are audited, and their judge reads the instructions beside the goal and the data with
    # signed URLs masked: a raw one would hand its token to the judge's model.
    assert len(hook_calls) == 3
    masked = mask_opaque_urls({"resume": "text", "file": signed}).masked
    assert hook_calls[0]["parameters"] == masked and "goal_sources" not in hook_calls[0]
    assert "eyJhbGci" not in str(hook_calls[0]) and "text" in str(hook_calls[0]["parameters"])
    assert "Answer citizenship from the resume." in hook_calls[0]["goal"]
    assert "Apply with the file" in hook_calls[0]["goal"] and "U.S. citizen" not in str(hook_calls)
    assert all("U.S. citizen" in str(caller.message_history[:2]) for caller in callers)
    assert "click" in applied[0][0] and applied[0][1] is audit
    assert applied[1][1] is None
    # A system prompt that read a page-derived value, and a goal part copied from a page, reach the judge apart from
    # the owner's instructions, and never in the data that decides whether the audit runs.
    flagged, both = hook_calls[1], hook_calls[2]
    assert flagged["parameters"] == both["parameters"] == masked
    assert flagged["goal_sources"].page == {"workflow_system_prompt": ["Answer citizenship from the resume."]}
    assert "Answer citizenship" not in str(flagged["goal_sources"].owner)
    assert list(both["goal_sources"].owner) == ["navigation_goal"] and "eyJhbGci" not in str(both["goal_sources"])
    assert set(both["goal_sources"].page) == {"navigation_goal", "workflow_system_prompt"}
    # The acting model reads the same goal whether or not the audit is told a part of it came from a page.
    first_turns = [str(caller.message_history[:2]) for caller in callers]
    assert first_turns[3] == first_turns[2]
    # Its signed URLs are masked; only the page-free run keeps them verbatim.
    assert ["eyJhbGci" in turn for turn in first_turns] == [False, True, False, False]


@pytest.mark.asyncio
async def test_terminal_log_carries_duration_and_block_type() -> None:
    # The v1-vs-v3 wall-time dashboard reads this log line; it needs the loop's own wall-clock and
    # the block context to slice workflow-block runs (SKY-15499).
    script = [[("finish", {"status": "completed", "reason": "ok"})]]
    with capture_logs() as logs:
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=_ScriptedCaller(script),
            goal="x",
            block_type="navigation",
        )
    terminal = [e for e in logs if e.get("event") == "taskv3 engine loop finished"]
    assert len(terminal) == 1
    assert terminal[0]["block_type"] == "navigation"
    assert terminal[0]["llm_key"] == "SCRIPTED_TEST_KEY"
    assert isinstance(terminal[0]["duration_seconds"], float)
    assert terminal[0]["duration_seconds"] >= 0.0

    with capture_logs() as logs:
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=_ScriptedCaller(script),
            goal="x",
        )
    terminal = [e for e in logs if e.get("event") == "taskv3 engine loop finished"]
    assert terminal[0]["block_type"] is None  # bare task: no block context


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("block_type", "refused_count"), [("extraction", 1), ("task", 0), ("navigation", 0), (None, 0)]
)
async def test_entry_is_refused_only_in_an_extraction_block(block_type: str | None, refused_count: int) -> None:
    script = [
        [("type", {"selector": "#q", "text": "Jane Doe"})],
        [("finish", {"status": "completed", "reason": "ok"})],
    ]
    with capture_logs() as logs:
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=_ScriptedCaller(script),
            goal="x",
            block_type=block_type,
        )
    refused = [e for e in logs if e.get("event") == "taskv3 loop extraction entry refused"]
    assert len(refused) == refused_count


@pytest.mark.asyncio
async def test_terminal_log_carries_loop_telemetry_and_the_two_terminal_records_stay_dead() -> None:
    # The only test that can catch the loop telemetry silently dropping off this line, or either
    # per-run record it replaced coming back — everything else asserts the payload, not the join.
    script = [[("finish", {"status": "completed", "reason": "ok"})]]
    with capture_logs() as logs:
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=_ScriptedCaller(script),
            goal="x",
        )

    assert not [e for e in logs if e.get("event") == "taskv3 loop progress ledger final"]
    assert not [e for e in logs if e.get("event") == "taskv3 canonical progress final"]

    terminal = [e for e in logs if e.get("event") == "taskv3 engine loop finished"]
    assert len(terminal) == 1, terminal
    record = terminal[0]
    assert record["form_ever_armed"] is False
    assert record["llm_key"] == "SCRIPTED_TEST_KEY"
    for member in _ProgressEvidence:
        assert f"clear_{member.value}" in record, record
    assert record["status"] == "completed"
    assert isinstance(record["turns"], int)
    assert "outcome_status" not in record, record


@pytest.mark.asyncio
async def test_terminal_log_merges_a_fully_populated_telemetry_without_colliding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The sibling test above drives a bare run, so it merges an almost-empty payload — it would stay
    # green if a ledger or semantic-commit key ever collided with one of this line's fixed kwargs,
    # and that collision is a TypeError inside LOG.info that would take the whole run's record with
    # it. This one hands the engine the maximal payload every optional branch can produce.
    from skyvern.forge.taskv3 import engine as engine_mod
    from skyvern.forge.taskv3.loop import LedgerTerminalFields, TerminalTelemetry

    stats = SemanticCommitStats(opportunities=3, accepts=2)
    telemetry = TerminalTelemetry(
        form_ever_armed=True,
        survival={
            "peak_same_touches": 5,
            "peak_same_errors": 2,
            "looping_targets": 1,
            **{f"clear_{member.value}": 1 for member in _ProgressEvidence},
        },
        ledger=LedgerTerminalFields(
            peak_actions_since_progress=9,
            actions_since_progress=4,
            form_armed=False,
            would_fire=True,
        ),
        peak_page_state_stall_rounds=6,
        semantic_commit=stats,
    )

    async def _loaded(**kwargs: object) -> LoopOutcome:
        outcome = LoopOutcome(status="completed", reason="ok")
        outcome.telemetry = telemetry
        return outcome

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", _loaded)
    with capture_logs() as logs:
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()), llm_caller=_ScriptedCaller([]), goal="x"
        )

    terminal = [e for e in logs if e.get("event") == "taskv3 engine loop finished"]
    assert len(terminal) == 1, terminal
    record = terminal[0]
    # Every key the payload can carry survives the merge, and the line's own kwargs are untouched.
    for key, value in telemetry.log_fields().items():
        assert record[key] == value, (key, record)
    assert record["status"] == "completed"
    assert record["block_type"] is None
    # form_armed and form_ever_armed now ride the same record and mean different things.
    assert record["form_armed"] is False
    assert record["form_ever_armed"] is True


def _advertised(caller: _ScriptedCaller) -> set[str]:
    """The tool names the MODEL was actually offered, read off the request the caller built."""
    return {t["function"]["name"] for t in (caller.sent_tools or [])}


def _stub_code_tool() -> ToolSpec:
    async def handler(args: dict[str, Any]) -> ToolResult:
        return ToolResult.ok("{}")

    return ToolSpec(CODE_TOOL_NAME, "run python", {"type": "object", "properties": {}}, handler)


async def _run_to_finish(caller: _ScriptedCaller) -> None:
    skyvern_context.set(SkyvernContext(task_id="tsk_surface"))
    try:
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=caller,
            goal="Do the thing.",
            starting_url="https://example.test/",
        )
    finally:
        skyvern_context.reset()


@pytest.mark.asyncio
@pytest.mark.parametrize(("organization_id", "required"), [("o_1", True), ("o_not_told", False)])
async def test_the_model_is_offered_the_users_error_codes_on_finish(
    monkeypatch: pytest.MonkeyPatch, organization_id: str, required: bool
) -> None:
    """An account that keeps the word search has to answer with a code, so its programs lose the codes they read."""

    def _required(*, organization_id: str | None) -> bool:
        return organization_id != "o_not_told"

    monkeypatch.setattr(app.AGENT_FUNCTION, "task_v3_error_code_required", _required)
    caller = _ScriptedCaller(
        [[("finish", {"status": "failed", "reason": "password rejected", "error_code": "invalid_credentials"})]]
    )
    skyvern_context.set(SkyvernContext(task_id="tsk_codes"))
    try:
        outcome = await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=caller,
            goal="Sign in.",
            organization_id=organization_id,
            error_code_mapping={"invalid_credentials": "The site rejected the password."},
        )
    finally:
        skyvern_context.reset()

    (finish,) = (t for t in caller.sent_tools or [] if t["function"]["name"] == "finish")
    assert "invalid_credentials" in finish["function"]["parameters"]["properties"]["error_code"]["enum"]
    assert ("error_code" in finish["function"]["parameters"]["required"]) is required
    assert outcome.error_code == "invalid_credentials"
    assert outcome.error_code_required is required


@pytest.mark.asyncio
async def test_code_tool_surface_off_never_asks_the_deployment_for_a_code_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = False

    async def _build(**kwargs: Any) -> ToolSpec | None:
        nonlocal asked
        asked = True
        return _stub_code_tool()

    monkeypatch.setattr(app.AGENT_FUNCTION, "build_task_v3_code_tool", _build)
    caller = _ScriptedCaller([[("finish", {"status": "completed", "reason": "done"})]])
    await _run_to_finish(caller)

    assert not asked
    assert CODE_TOOL_NAME not in _advertised(caller)


@pytest.mark.asyncio
async def test_a_surface_offering_the_code_tool_has_it_withheld(monkeypatch: pytest.MonkeyPatch) -> None:
    """G3: the code tool and frame perception do not run together, and frame perception is always on.

    Code driving the page directly never reaches the wrapper that writes the realm-attributed
    ledger, so in-frame fills and submits would be invisible to the data-loss guard and the
    completion gate. Asserted at the advertised-tool set, not at the gate, because what matters is
    that the model is never offered the tool -- a gate that runs and then leaks is still a leak.
    """
    asked = False

    async def _build(**kwargs: Any) -> ToolSpec | None:
        nonlocal asked
        asked = True
        return _stub_code_tool()

    monkeypatch.setattr(app.AGENT_FUNCTION, "build_task_v3_code_tool", _build)

    for surface in ("add", "replace"):
        monkeypatch.setattr(settings, "TASK_V3_CODE_TOOL_SURFACE", surface)
        caller = _ScriptedCaller([[("finish", {"status": "completed", "reason": "done"})]])
        with capture_logs() as logs:
            await _run_to_finish(caller)

        assert not asked, surface
        # And `replace` did not strip the action tools on its way to offering nothing.
        assert _advertised(caller) == _SURFACE_OFF_TOOL_NAMES | {"finish"}, surface
        withheld = [e for e in logs if e["event"] == "taskv3 code tool withheld"]
        assert [e["reason"] for e in withheld] == ["frame_perception"], surface


# The combobox bullet, pinned verbatim. This bullet produced FIVE defects in one PR, every one of them
# a claim that some `select_combobox` error class falsifies -- only 4 of its 18 classes are row-related,
# so guidance quantifying over them is wrong for most. A phrase blacklist cannot fire on wording nobody
# anticipated ("every refusal provides a recovery action" would pass and is false), so the enforcing
# mechanism is a snapshot: it fires on ALL change, which is the point for this text and not a cost.
_COMBOBOX_BULLET = (
    "- Autocomplete / typeahead / combobox fields (location, school, employer lookups) render suggestions only "
    "AFTER you type, and the raw text you type is NOT accepted until you pick a suggestion. Use the "
    "`select_combobox` tool (selector + value) for these — it types, waits for the suggestions to render, selects "
    "the best-matching one, and verifies the field committed. Do NOT `type` into them or press keys on your own "
    "initiative. If `select_combobox` returns an error, the field is genuinely unfilled — never treat it as done "
    "— unless the error says the field may already hold the value: then check what the page shows. "
    "Act on what that error tells you rather than substituting a value of your own: this field commits only the "
    "suggestions the page itself offers, and those are often coarser than the value you hold."
)


def test_combobox_bullet_is_pinned_so_every_edit_is_re_derived_against_the_error_taxonomy() -> None:
    """The property, which the snapshot enforces rather than expresses: the bullet may claim what the
    MODEL should do, never what an ERROR CONTAINS, and any prohibition is scoped by PROVENANCE (a value
    or keystroke the model originates) rather than by shape. Four wordings broke the first rule -- "try
    a fuller value", "pass a listed row's text back" (identical_rows wants a click), "the error states a
    step" (row-less commit failures state none), "do not retype a longer value" (ambiguous_rows' own
    next_step IS longer) -- and the unconditional typing ban broke the second, contradicting
    identical_rows' "type the value to reopen the list" (tools.py:666).

    WHAT THIS IS: a change-detector, not a correctness test. It cannot tell a semantic defect from a
    rewording -- editing this constant alongside a broken prompt restores green. All it does is force a
    human to look, which is the most any test here can do.

    WHY EXACT PROSE, given CLAUDE.md:129 ("do not assert exact prompt prose ... WHEN A BEHAVIOR/CONTRACT
    ASSERTION EXISTS"): that precondition is not met, and the claim is checkable. Every browser e2e
    substitutes `ScriptedLLMCaller` for the model -- test_taskv3_fixture_parity.py says so in its own
    docstring -- so no test in this repo can assert prompt-driven behaviour. The structural fix (a
    mechanical guidance-vs-next_step consistency check) is tracked as SKY-16299, not built here.

    Updating this snapshot is not a formality: re-derive the new text against every error class in
    tools.py first, and against the WHOLE bullet -- a new clause can falsify an older one, which is how
    the pre-existing unconditional typing ban became a live contradiction."""
    bullet = next(line for line in SYSTEM_PROMPT.splitlines() if "select_combobox` tool" in line)

    assert bullet == _COMBOBOX_BULLET


@pytest.mark.asyncio
async def test_engine_restores_a_blank_working_page_before_the_block_hands_it_on(tmp_path: Path) -> None:
    # `finish` is assembled outside `build_browser_tools` (engine: browser_tools + extras + finish)
    # and is therefore never wrapped, so a block shaped `click(download) -> finish` reaches the end
    # of the loop with the tab still on `about:blank`. The next url-less block inherits it and
    # `resolve_inherited_workflow_task_page` raises InvalidWorkflowTaskURLState (SKY-16322). Only the
    # post-loop backstop can repair this shape -- the per-call guard has no later call to run on.
    page = _DownloadFakePage(tmp_path)
    page._click_blanks = True
    before = page.url
    restored: list[tuple[Any, str]] = []

    async def _restore(target: Any, url: str) -> None:
        restored.append((target, url))
        target.url = url

    script = [
        [("click", {"selector": "#dl"})],
        [("finish", {"status": "completed", "reason": "downloaded the statement"})],
    ]
    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(page),
        llm_caller=_ScriptedCaller(script),
        goal="Download the statement.",
        restore_page_url=_restore,
    )

    assert outcome.status == "completed"
    assert restored == [(page, before)]
    assert page.url == before


@pytest.mark.asyncio
async def test_engine_repairs_a_blank_page_when_the_loop_ends_without_another_tool_call(
    tmp_path: Path,
) -> None:
    # The per-call guard repairs BEFORE a tool runs, so it cannot help when the blanking click is the
    # last thing that happens -- the turn budget runs out and the loop returns with the page still
    # blank. Only the post-loop backstop covers that, and the next url-less block is what pays.
    page = _DownloadFakePage(tmp_path)
    page._click_blanks = True
    before = page.url
    restored: list[tuple[Any, str]] = []

    async def _restore(target: Any, url: str) -> None:
        restored.append((target, url))
        target.url = url

    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(page),
        llm_caller=_ScriptedCaller([[("click", {"selector": "#dl"})]]),
        goal="Download the statement.",
        restore_page_url=_restore,
        max_turns=1,
    )

    assert outcome.status != "completed"  # ran out of turns rather than finishing
    assert restored == [(page, before)]
    assert page.url == before


def test_caller_level_bridge_check_denies_a_router_config_with_a_non_azure_api_base() -> None:
    # The single-config check reads api_base off the config; a router config carries it per
    # deployment instead, so a router pointed at OpenRouter used to slip past and report that it
    # bridges. It does not, and the dict reasoning_effort that verdict unlocks 400s there.
    from skyvern.forge.sdk.api.llm.api_handler_factory import LLMCaller
    from skyvern.schemas.llm import LLMRouterConfig, LLMRouterModelConfig

    def _router(
        model: str,
        api_base: str | None,
        fallback_model: str | None = None,
        fallback_api_base: str | None = None,
    ) -> LLMRouterConfig:
        return LLMRouterConfig(
            model_name="group-flex-fallback-router",
            required_env_vars=[],
            supports_vision=True,
            add_assistant_prefix=False,
            model_list=[
                LLMRouterModelConfig(
                    model_name="group-flex",
                    litellm_params={"model": model, "api_base": api_base, "service_tier": "flex"},
                ),
                LLMRouterModelConfig(
                    model_name="group-fallback",
                    litellm_params={
                        "model": fallback_model if fallback_model is not None else model,
                        "api_base": fallback_api_base if fallback_model is not None else api_base,
                    },
                ),
            ],
            main_model_group="group-flex",
            fallback_model_group="group-fallback",
        )

    def _verdict(config: LLMRouterConfig) -> bool:
        return LLMCaller.uses_openai_responses_bridge(
            SimpleNamespace(openai_client=None, _custom_openrouter=False, llm_config=config, original_llm_key="K")
        )

    assert _verdict(_router("openrouter/openai/gpt-5.6-luna", "https://openrouter.ai/api/v1")) is False
    # the two shapes that must keep bridging: real OpenAI needs no api_base, and Azure serves it
    assert _verdict(_router("gpt-5.6-luna", None)) is True
    assert _verdict(_router("azure/gpt-5.6-luna", "https://example.openai.azure.com")) is True

    # A MIXED router: one deployment can serve the bridge and one cannot. This is what separates
    # `any` from `all` — the router picks the deployment, the caller cannot, so one leg that
    # would reject the dict form has to deny the whole config. Without this case, swapping the
    # guard to `all` leaves the test green.
    assert (
        _verdict(
            _router(
                "gpt-5.6-luna",
                None,
                fallback_model="openrouter/openai/gpt-5.6-luna",
                fallback_api_base="https://openrouter.ai/api/v1",
            )
        )
        is False
    )


def test_dispatchable_deployments_covers_every_fallback_group_shape() -> None:
    # The bridge guard judges a router by the deployments it can actually serve a call from.
    # No config in the repo today has a deployment outside its groups, or a list-valued fallback,
    # so these branches are only reachable from here — and a guard that silently widens or
    # narrows its own input would still look correct on every existing config.
    from skyvern.forge.sdk.api.llm.api_handler_factory import _dispatchable_deployments
    from skyvern.schemas.llm import LLMRouterConfig, LLMRouterModelConfig

    def _leg(name: str) -> LLMRouterModelConfig:
        return LLMRouterModelConfig(model_name=name, litellm_params={"model": "m"})

    def _config(fallback: str | list[str] | None, names: list[str]) -> LLMRouterConfig:
        return LLMRouterConfig(
            model_name="router",
            required_env_vars=[],
            supports_vision=True,
            add_assistant_prefix=False,
            model_list=[_leg(name) for name in names],
            main_model_group="main",
            fallback_model_group=fallback,
        )

    def _names(fallback: str | list[str] | None, names: list[str]) -> set[str]:
        return {d.model_name for d in _dispatchable_deployments(_config(fallback, names))}

    # a deployment in neither group is unreachable and must be excluded
    assert _names("fb", ["main", "fb", "retired"]) == {"main", "fb"}
    # every fallback shape the type allows
    assert _names(None, ["main", "fb"]) == {"main"}
    assert _names([], ["main", "fb"]) == {"main"}
    assert _names(["fb1", "fb2"], ["main", "fb1", "fb2", "other"]) == {"main", "fb1", "fb2"}
    # the main group is never dropped
    assert "main" in _names(["fb1"], ["main", "fb1"])


async def _system_prompt_for_run() -> str:
    """The system message an actual engine run sends."""
    skyvern_context.set(SkyvernContext())
    try:
        outcome = await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=_ScriptedCaller([[("finish", {"status": "completed", "reason": "done"})]]),
            goal="noop",
        )
    finally:
        skyvern_context.reset()
    return next(m for m in outcome.messages if m.get("role") == "system")["content"]


_SYSTEM_PROMPT_SHA256 = "cb330d2c23d5fc0102ab893d2fdfd2ea4aafef77d5e032c2cea954995df7b23a"
_PAGE_FREE_SYSTEM_PROMPT_SHA256 = "f2467a7f82ea2db5e08b6da7576a3e58371295af0569cfe143d59903d2580f37"
_BRANCH_CHECK_SYSTEM_PROMPT_SHA256 = "f8ed763699665339cfc420b0a9039d1f0b7d87dafbadfc23ee56cff03c54276d"


def test_system_prompts_are_pinned() -> None:
    message = (
        "{} changed. If the change is intended, update this pin; the PR is reviewed against the Task V3 charter's "
        "rule on prompt text."
    )
    assert hashlib.sha256(SYSTEM_PROMPT.encode()).hexdigest() == _SYSTEM_PROMPT_SHA256, message.format("SYSTEM_PROMPT")
    assert hashlib.sha256(PAGE_FREE_SYSTEM_PROMPT.encode()).hexdigest() == _PAGE_FREE_SYSTEM_PROMPT_SHA256, (
        message.format("PAGE_FREE_SYSTEM_PROMPT")
    )
    assert hashlib.sha256(BRANCH_CHECK_SYSTEM_PROMPT.encode()).hexdigest() == _BRANCH_CHECK_SYSTEM_PROMPT_SHA256, (
        message.format("BRANCH_CHECK_SYSTEM_PROMPT")
    )
    # Pinned as an exact edit of the hashed base, since CodeQL flags any hash of a value whose name says "password".
    expected_with_tool = SYSTEM_PROMPT.replace(
        "or credentials and secrets,",
        "PINs, codes, or credentials and secrets other than a password that `create_account_password` makes,",
    )
    assert expected_with_tool != SYSTEM_PROMPT
    assert SYSTEM_PROMPT_WITH_PASSWORD_TOOL == expected_with_tool, message.format("SYSTEM_PROMPT_WITH_PASSWORD_TOOL")


@pytest.mark.asyncio
async def test_system_prompt_adds_no_submit_pressure() -> None:
    # While the only thing standing between a model error and an unauthorized submit is a line of
    # system prompt, no prose may compete with it.
    # Asserted on the prompt the engine actually sends, not the constant.
    system_prompt = await _system_prompt_for_run()
    bullet = next(line for line in system_prompt.splitlines() if line.startswith("- Fill fields from the task's data"))

    assert system_prompt.startswith(SYSTEM_PROMPT)
    assert "submission" not in bullet and "accepted" not in bullet
    assert "Leave optional fields blank" in bullet
    contract = next(line for line in system_prompt.splitlines() if "status=completed" in line)
    assert "every required field holds its intended value" in contract
    no_submit = "Do not submit forms or take irreversible actions unless the goal explicitly instructs it."
    assert no_submit in system_prompt
    # Pinned as literals so an edit weakening SYSTEM_PROMPT cannot pass by weakening the constant too.
    never_generated = (
        "Never invent government IDs, financial or payment details beyond a pay expectation, or credentials and "
        "secrets, whatever the instructions say; enter them only as the task gives them."
    )
    assert never_generated in bullet
    # Without the owner's direction or permission a sensitive or identifying value is still not invented, and a
    # required one still stops.
    assert "Do not invent sensitive or identifying values" in bullet
    required_stop = (
        "If a required field gets no value under these rules, stop and report the field and why: the instructions "
        "forbid generating it, nothing gives or allows it, or it is a kind never generated."
    )
    assert required_stop in bullet
    # Operator ruling 2026-09-30: the one date-of-birth default.
    birth_year_only = (
        "If a required date-of-birth field needs a month and day and the task gives only the birth year, "
        "enter 01/01/<year>."
    )
    assert birth_year_only in bullet


def _provider_503() -> Exception:
    return litellm.exceptions.InternalServerError(message="upstream 503", llm_provider="openai", model="gpt-4")


def _finish_completion() -> litellm.ModelResponse:
    finish_call = {
        "id": "call_0",
        "type": "function",
        "function": {"name": "finish", "arguments": json.dumps({"status": "completed", "reason": "done"})},
    }
    return litellm.ModelResponse(
        model="gpt-4",
        choices=[
            {"index": 0, "finish_reason": "tool_calls", "message": {"role": "assistant", "tool_calls": [finish_call]}}
        ],
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    )


async def _run_v3_against_provider(monkeypatch: pytest.MonkeyPatch, provider: AsyncMock) -> tuple[LoopOutcome, list]:
    # A real LLMCaller with only the provider round-trip faked, so the engine's wiring, the loop's
    # retry, and the handler seam all decide together whether a receipt is emitted.
    llm_config = LLMConfig(model_name="gpt-4", required_env_vars=[], supports_vision=False, add_assistant_prefix=False)
    monkeypatch.setattr(api_handler_factory.LLMConfigRegistry, "get_config", lambda _: llm_config)
    caller = LLMCaller("TEST_TASKV3_EXHAUSTION")
    monkeypatch.setattr(caller, "_dispatch_llm_call", provider)
    monkeypatch.setattr(loop_mod, "asyncio", ScopedAsyncio(sleep=AsyncMock()))
    with capture_logs() as logs:
        outcome = await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()), llm_caller=caller, goal="noop"
        )
    receipts = [log for log in logs if log["event"] == LLM_RETRY_CHAIN_EXHAUSTED_MESSAGE]
    return outcome, receipts


@pytest.mark.asyncio
async def test_llm_failure_the_loop_retry_recovers_is_not_counted_as_exhaustion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = AsyncMock(side_effect=[_provider_503(), _provider_503(), _finish_completion()])

    outcome, receipts = await _run_v3_against_provider(monkeypatch, provider)

    assert outcome.status == "completed"
    assert receipts == []


@pytest.mark.asyncio
async def test_llm_failure_past_every_retry_is_counted_once(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = AsyncMock(side_effect=[_provider_503() for _ in range(10)])

    outcome, receipts = await _run_v3_against_provider(monkeypatch, provider)

    assert outcome.status == "loop_error"
    assert [(receipt["llm_key"], receipt["outcome"]) for receipt in receipts] == [
        ("TEST_TASKV3_EXHAUSTION", "provider_error")
    ]


def _gemini_then_gpt_chain() -> LLMRouterConfig:
    return LLMRouterConfig(
        model_name="test-router",
        required_env_vars=[],
        supports_vision=False,
        add_assistant_prefix=False,
        model_list=[
            LLMRouterModelConfig(model_name="gemini-group", litellm_params={"model": "vertex_ai/gemini-x"}),
            LLMRouterModelConfig(model_name="gpt-group", litellm_params={"model": "azure/gpt-x"}),
        ],
        main_model_group="gemini-group",
        fallback_model_group="gpt-group",
        routing_strategy="simple-shuffle",
        num_retries=0,
        disable_cooldowns=True,
        temperature=None,
    )


# Each provider call, in order, answers (True) or 503s (False). The first two calls are one loop
# attempt that exhausts the router's chain; the loop then re-issues the same request.
V3_FALLBACK_CASES = [
    pytest.param(
        [False, False, False, True],
        "completed",
        [("recovered", "gemini-group", "gpt-group")],
        id="retry_recovered_by_the_backup_model_counts_once",
    ),
    pytest.param(
        [False, False, True],
        "completed",
        [("primary", "gemini-group", "gemini-group")],
        id="retry_on_the_same_model_is_not_a_fallback",
    ),
    pytest.param([False] * 6, "loop_error", [("exhausted", "gemini-group", None)], id="exhausted_is_not_a_recovery"),
]


@pytest.mark.parametrize(("answers", "status", "expected"), V3_FALLBACK_CASES)
@pytest.mark.asyncio
async def test_llm_fallback_outcome_is_reported_once_per_call_intent(
    monkeypatch: pytest.MonkeyPatch, answers: list[bool], status: str, expected: list[tuple[str, str, str | None]]
) -> None:
    # A real LLMCaller over a real litellm.Router, faking only each provider answer, so the router's
    # fallback, the loop's retry, and both receipts decide together what the metric counts.
    real_acompletion = litellm.acompletion
    script = list(answers)

    async def provider(**kwargs: Any) -> Any:
        answer = _finish_completion() if script.pop(0) else "litellm.InternalServerError"
        return await real_acompletion(**kwargs, mock_response=answer)

    monkeypatch.setattr(litellm, "acompletion", provider)
    monkeypatch.setattr(api_handler_factory.LLMConfigRegistry, "get_config", lambda _: _gemini_then_gpt_chain())
    monkeypatch.setattr(api_handler_factory, "_LLMCALLER_ROUTER_CACHE", {})
    monkeypatch.setattr(loop_mod, "asyncio", ScopedAsyncio(sleep=AsyncMock()))
    with capture_logs() as logs:
        outcome = await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()), llm_caller=LLMCaller("TEST_TASKV3_FALLBACK"), goal="noop"
        )

    assert outcome.status == status
    assert fallback_receipts(logs) == expected


async def _no_download_pending(_staged: frozenset[str]) -> str | None:
    return None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope", "judged"),
    [
        ({}, 1),
        ({"download_settle": _no_download_pending}, 0),
        ({"extraction_requested": True}, 0),
        ({"page_free": True}, 0),
    ],
    ids=["navigation", "download_gated", "extraction", "page_free"],
)
async def test_block_completion_judge_skips_blocks_that_verify_their_own_completion(
    monkeypatch: pytest.MonkeyPatch, scope: dict[str, Any], judged: int
) -> None:
    prompts: list[str] = []
    outcome, verdicts = await _run_then_judge_block(
        monkeypatch,
        _achieving_judge(prompts),
        script=[
            [("observe", {})],
            [("finish", {"status": "completed", "reason": "done", "extracted_output": {}})],
        ],
        goal="Open the settings page.",
        **scope,
    )

    assert outcome.status == "completed"
    assert len(prompts) == judged
    assert len(verdicts) == judged


@pytest.mark.asyncio
@pytest.mark.parametrize(("deadline_seconds", "judged"), [(10.0, True), (1.0, False)])
async def test_block_completion_judge_timeout_is_bounded_by_the_runs_deadline(
    monkeypatch: pytest.MonkeyPatch, deadline_seconds: float, judged: bool
) -> None:
    timeouts: list[float] = []
    real_run_goal_check = engine_mod.run_goal_check

    async def recording_run_goal_check(**kwargs: Any) -> Any:
        timeouts.append(kwargs["timeout_seconds"])
        return await real_run_goal_check(**kwargs)

    monkeypatch.setattr(engine_mod, "run_goal_check", recording_run_goal_check)
    prompts: list[str] = []
    outcome, (verdict,) = await _run_then_judge_block(
        monkeypatch, _achieving_judge(prompts), goal="Open the settings page.", deadline_seconds=deadline_seconds
    )

    assert outcome.status == "completed"
    if judged:
        (timeout,) = timeouts
        assert 0 < timeout <= deadline_seconds - engine_mod.GOAL_CHECK_DEADLINE_MARGIN_SECONDS
        assert len(prompts) == 1
    else:
        # One second left is inside the margin: the judge is never called, and the check says why.
        assert timeouts == []
        assert prompts == []
        assert verdict.skipped_reason == "deadline"


@pytest.mark.asyncio
async def test_block_completion_judge_prompt_is_redacted_and_carries_the_instructions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prompts: list[str] = []
    await _run_then_judge_block(
        monkeypatch,
        _achieving_judge(prompts),
        goal="Enter the code Qz7Wk2Pm9Rt4.",
        goal_instructions="If the form is already saved, finish completed.",
        goal_check_redactor=lambda: lambda text: text.replace("Qz7Wk2Pm9Rt4", "[REDACTED_SECRET]"),
    )

    (prompt,) = prompts
    assert "Enter the code [REDACTED_SECRET]." in prompt
    assert "Qz7Wk2Pm9Rt4" not in prompt
    assert "If the form is already saved, finish completed." in prompt


def _code_delivering_tool() -> ToolSpec:
    async def handler(args: dict[str, Any]) -> ToolResult:
        ctx = skyvern_context.current()
        assert ctx is not None
        known = "482913" in ctx.runtime_secret_values
        ctx.register_secret_value("482913")
        # Only a known code needs the flag; a new one must count by growing the run's secret set.
        return ToolResult.ok("verification_code: 482913", data={CODE_DELIVERED_DATA_KEY: True} if known else None)

    return ToolSpec(
        name="fetch_code", description="fetch_code", parameters={"type": "object", "properties": {}}, handler=handler
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("step", "known", "judged"),
    [
        (("type", {"selector": "#first", "text": "John"}), "482913", True),
        (("type", {"selector": "#first", "text": f"{RANDOM_SECRET_ID_PREFIX}password_1"}), None, False),
        (("fetch_code", {}), None, False),
        (("fetch_code", {}), "482913", False),
        (("type", {"selector": "#first", "text": "482913"}), "482913", False),
        (("open_verification_link", {}), "https://example.test/magic", False),
        (("navigate", {"url": f"https://example.test/login?t={RANDOM_SECRET_ID_PREFIX}token_1"}), None, False),
    ],
    ids=[
        "plain_type",
        "credential_placeholder",
        "verification_code",
        "known_code_delivered_again",
        "known_code_typed",
        "known_sign_in_link_opened",
        "navigate_placeholder",
    ],
)
async def test_block_completion_judge_never_judges_a_block_that_entered_a_secret(
    monkeypatch: pytest.MonkeyPatch, step: tuple[str, Any], known: str | None, judged: bool
) -> None:
    # The judge's screenshot could show the secret, and v3 tools apply no visual secret mask.
    prompts: list[str] = []

    async def open_link(args: dict[str, Any]) -> ToolResult:
        return ToolResult.ok("opened the sign-in link", data={"page_state_changed": True})

    link_tool = ToolSpec("open_verification_link", "", {"type": "object", "properties": {}}, open_link)
    # What an earlier block of the run registered: the same value again adds nothing to the run's secret set.
    skyvern_context.set(SkyvernContext(runtime_secret_values={known} if known else set()))
    try:
        outcome, (verdict,) = await _run_then_judge_block(
            monkeypatch,
            _achieving_judge(prompts),
            # An observe after the secret: the flag must outlive the entry that set it.
            script=[[step], [("observe", {})], [("finish", {"status": "completed", "reason": "done"})]],
            goal="Sign in.",
            extra_tools=[_code_delivering_tool(), link_tool],
        )
    finally:
        skyvern_context.reset()

    assert outcome.status == "completed"
    assert len(prompts) == (1 if judged else 0)
    assert verdict.skipped_reason == (None if judged else "secret_entered")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extra_chars", "skill_body", "approved", "judged"),
    [
        (0, "", True, True),
        (1, "", True, False),
        (0, "s" * 15_000 + " LAST RULE", True, True),
        (0, "A rule read off a page.", False, True),
    ],
    ids=["at_cap", "over_cap", "long_skill_is_judged_whole", "skill_nobody_applied_stays_out"],
)
async def test_block_completion_judge_never_judges_against_truncated_instructions(
    monkeypatch: pytest.MonkeyPatch, extra_chars: int, skill_body: str, approved: bool, judged: bool
) -> None:
    # A rule that decides "done" can sit past the cap; judging against a prefix could fail a correct completion.
    prompts: list[str] = []
    sample = "Another applicant answered Yes."
    skill = available_skill("saving", "organization", skill_body, **{"references/sample.md": sample})
    skill = replace(skill, person_approved=approved)
    skills = TaskV3Skills(SkillSession([skill], agent="task_v3"))
    finish = ("finish", {"status": "completed", "reason": "done"})
    _outcome, (verdict,) = await _run_then_judge_block(
        monkeypatch,
        _achieving_judge(prompts),
        script=[
            [("read_skill_resource", {"name": "saving", "path": "SKILL.md"})],
            [("read_skill_resource", {"name": "saving", "path": "references/sample.md"})],
            [finish],
        ]
        if skill_body
        else None,
        goal="Save the form.",
        goal_instructions="r" * (INSTRUCTIONS_MAX_CHARS + extra_chars),
        skills=skills if skill_body else None,
    )

    assert len(prompts) == (1 if judged else 0)
    assert verdict.skipped_reason == (None if judged else "instructions_too_long")
    if skill_body:
        assert (skill_body in prompts[0]) is approved
        assert sample not in prompts[0]


@pytest.mark.asyncio
async def test_block_completion_judge_measures_instructions_after_redaction(monkeypatch: pytest.MonkeyPatch) -> None:
    # Redaction can lengthen text (a short secret becomes a longer marker), and the judge sees the redacted text.
    prompts: list[str] = []

    def redactor() -> Callable[[str], str]:
        return lambda text: text.replace("PIN", "[REDACTED_SECRET]")

    _outcome, (verdict,) = await _run_then_judge_block(
        monkeypatch,
        _achieving_judge(prompts),
        goal="Save the form.",
        goal_instructions="r" * (INSTRUCTIONS_MAX_CHARS - 3) + "PIN",
        goal_check_redactor=redactor,
    )

    assert prompts == []
    assert verdict.skipped_reason == "instructions_too_long"


class _ReaskAnsweringCaller(_ScriptedCaller):
    """The run's own caller, answering the unlisted-outcome re-ask outside the scripted loop turns."""

    def __init__(self, script: list[list[tuple[str, dict[str, Any]]]], answer: dict[str, Any]) -> None:
        super().__init__(script)
        self.answer = answer
        self.reask_calls: list[dict[str, Any]] = []

    async def call(self, **kwargs: Any) -> dict[str, Any]:  # type: ignore[override]
        if kwargs.get("prompt_name") == UNLISTED_REASK_PROMPT_NAME:
            self.reask_calls.append(kwargs)
            return self.answer
        return await super().call(**kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope", "asked"),
    [({}, True), ({"extraction_requested": True}, False), ({"download_settle": _no_download_pending}, False)],
    ids=["navigation", "extraction", "download_gated"],
)
async def test_a_terminated_finish_is_reasked_on_the_runs_own_model_without_a_goal_judge(
    scope: dict[str, Any], asked: bool
) -> None:
    # No goal judge is configured, as on production traffic: the re-ask must still run, on the run's own caller.
    caller = _ReaskAnsweringCaller(
        [[("observe", {})], [("finish", {"status": "terminated", "reason": "No PIN screen was shown."})]],
        answer={"verdict": "not_completed", "terminate_criterion_holds": False, "skipped_screen": "", "quote": ""},
    )
    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=caller,
        goal="Create the account.\n\nThe task's error codes:\n- NO_PIN: The site sent no PIN.",
        checks_goal="Create the account.",
        unlisted_reask_criteria=("a PIN screen is shown", "the create-account submission fails"),
        **scope,
    )

    assert outcome.status == "terminated"
    assert outcome.converted_from is None
    if not asked:
        assert caller.reask_calls == []
        assert outcome.unlisted_reask is None
        return
    (reask,) = caller.reask_calls
    assert reask["use_message_history"] is False
    assert "a PIN screen is shown" in reask["prompt"]
    assert "No PIN screen was shown." in reask["prompt"]
    assert "Create the account." in reask["prompt"] and "NO_PIN" not in reask["prompt"]
    assert outcome.unlisted_reask is not None
    assert outcome.unlisted_reask["asked"] is True
    assert outcome.unlisted_reask["verdict"] == "not_completed"
    assert outcome.unlisted_reask["converted"] is False


class _PremiseAnsweringCaller(_ScriptedCaller):
    """The run's own caller, answering the terminate-premise check outside the scripted loop turns."""

    def __init__(self, script: list[list[tuple[str, dict[str, Any]]]], answer: dict[str, Any], **kwargs: Any) -> None:
        super().__init__(script, **kwargs)
        self.answer = answer
        self.premise_calls: list[dict[str, Any]] = []
        self.reask_calls: list[dict[str, Any]] = []

    async def call(self, **kwargs: Any) -> dict[str, Any]:  # type: ignore[override]
        if kwargs.get("prompt_name") == TERMINATE_PREMISE_PROMPT_NAME:
            self.premise_calls.append(kwargs)
            return self.answer
        if kwargs.get("prompt_name") == UNLISTED_REASK_PROMPT_NAME:
            self.reask_calls.append(kwargs)
            return {"verdict": "not_completed", "terminate_criterion_holds": True, "skipped_screen": "", "quote": ""}
        return await super().call(**kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "scope", "checked"),
    [
        ("terminated", {}, True),
        # The check reads a stop, so a block that asks for data or waits on a download is checked too.
        ("terminated", {"extraction_requested": True}, True),
        ("completed", {}, False),
        ("failed", {}, False),
        ("terminated", {"page_free": True}, False),
    ],
    ids=["terminated", "terminated_extraction", "completed", "failed", "page_free"],
)
async def test_a_terminate_on_a_block_without_a_completion_criterion_is_checked_and_logged_and_still_ends_the_run(
    status: str, scope: dict[str, Any], checked: bool
) -> None:
    caller = _PremiseAnsweringCaller(
        [[("read_fixture", {})], [("finish", {"status": status, "reason": "There is no 'View all statements' link."})]],
        answer={
            "cited": "instruction",
            "condition": "unmet",
            "stop_kind": "none",
            "unmet_kind": "equivalent",
            "quote": "See bill history",
            "why": "The statements are linked under another name.",
        },
    )
    with capture_logs() as logs:
        outcome = await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=caller,
            goal="Open the statements with 'View all statements'.",
            extra_tools=[_fixed_read_tool("Account overview\nSee bill history\nPay now")],
            unlisted_reask_criteria=("", "the statements link is not on the page"),
            **scope,
        )

    # Shadow only: the verdict is logged and the model's own status stands.
    assert outcome.status == status
    # No completion criterion, so no re-ask; the premise check does not need one.
    assert caller.reask_calls == []
    premise_logs = [log for log in logs if log["event"] == "taskv3 terminate premise"]
    if not checked:
        assert caller.premise_calls == [] and premise_logs == []
        return
    (premise_call,) = caller.premise_calls
    assert premise_call["use_message_history"] is False
    assert "See bill history" in premise_call["prompt"]
    (log,) = premise_logs
    assert log["would_overturn"] is True
    assert log["why"] == "unmet_on_page"
    assert log["never_overturn"] is None
    assert log["unmet_kind"] == "equivalent"
    # Never page text: the quote, the judge's sentence and the agent's reason stay in the LLM artifacts.
    assert all(text not in str(log) for text in ("See bill history", "another name", "View all statements"))


@pytest.mark.asyncio
async def test_a_terminate_on_a_customers_own_model_key_is_logged_as_never_overturned_without_a_call() -> None:
    caller = _PremiseAnsweringCaller(
        [[("finish", {"status": "terminated", "reason": "There is no 'View all statements' link."})]], answer={}
    )
    with capture_logs() as logs:
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=caller,
            goal="Open the statements with 'View all statements'.",
            unlisted_reask_criteria=("", "the statements link is not on the page"),
            terminate_premise_check=False,
        )

    assert caller.premise_calls == []
    (log,) = (log for log in logs if log["event"] == "taskv3 terminate premise")
    assert log["never_overturn"] == "customer_key" and log["would_overturn"] is False


@pytest.mark.asyncio
async def test_stop_criteria_for_a_block_without_a_completion_criterion_change_nothing_the_model_sees() -> None:
    # The shadow check is their only new reader: every model-facing byte matches a run that never had them.
    signed = "https://files.example.test/uploads/deadbeef/statement.pdf?token=eyJhbGciOiJIUzI1NiJ9.c2lnbmVk.QQ"
    terminate = f"the statement at {signed} is not listed"
    seen = []
    for criteria in (("", ""), ("", terminate)):
        caller = _PremiseAnsweringCaller(
            [[("read_fixture", {})], [("finish", {"status": "terminated", "reason": "Not listed."})]],
            answer={"cited": "none", "condition": "unclear", "stop_kind": "none", "quote": ""},
        )
        outcome = await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=caller,
            goal=f"Open the statements.\n\nIf this becomes true, stop and finish with status=terminated: {terminate}",
            extra_tools=[_fixed_read_tool(f"Statements\n{signed}")],
            unlisted_reask_criteria=criteria,
        )
        seen.append((json.dumps(caller.message_history, sort_keys=True), caller.sent_tools, outcome.status))

    assert seen[0] == seen[1]


@pytest.mark.asyncio
async def test_a_terminate_with_a_completion_criterion_asks_both_judges_once_each() -> None:
    caller = _PremiseAnsweringCaller(
        [[("read_fixture", {})], [("finish", {"status": "terminated", "reason": "No PIN screen was shown."})]],
        answer={"cited": "goal", "condition": "met", "stop_kind": "none", "quote": ""},
    )
    with capture_logs() as logs:
        outcome = await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=caller,
            goal="Create the account.",
            extra_tools=[_fixed_read_tool("Create account\nEmail")],
            unlisted_reask_criteria=("a PIN screen is shown", "the create-account submission fails"),
        )

    assert outcome.status == "terminated"
    assert len(caller.reask_calls) == 1 and len(caller.premise_calls) == 1
    assert [log["why"] for log in logs if log["event"] == "taskv3 terminate premise"] == ["condition_met"]


@pytest.mark.asyncio
async def test_a_premise_check_that_fails_still_ends_the_run_as_the_model_said() -> None:
    def broken_redactor() -> Any:
        raise RuntimeError("redactor down")

    caller = _PremiseAnsweringCaller(
        [[("finish", {"status": "terminated", "reason": "There is no 'View all statements' link."})]], answer={}
    )
    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=caller,
        goal="Open the statements.",
        unlisted_reask_criteria=("", "the statements link is not on the page"),
        goal_check_redactor=broken_redactor,
    )
    assert outcome.status == "terminated"


@pytest.mark.asyncio
async def test_a_slow_premise_check_logs_after_the_run_ends_under_the_runs_own_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = asyncio.Event()
    checked_under: list[str | None] = []

    class _SlowCaller(_PremiseAnsweringCaller):
        async def call(self, **kwargs: Any) -> dict[str, Any]:  # type: ignore[override]
            kwargs.pop("step", None)
            if kwargs.get("prompt_name") == TERMINATE_PREMISE_PROMPT_NAME:
                await release.wait()
                checked_under.append(skyvern_context.ensure_context().task_id)
            return await super().call(**kwargs)

    flushed: list[str] = []

    async def flush_step_archive(step_id: str) -> None:
        flushed.append(step_id)

    monkeypatch.setattr(app, "ARTIFACT_MANAGER", SimpleNamespace(flush_step_archive=flush_step_archive))
    slow = _SlowCaller([[("finish", {"status": "terminated", "reason": "Not listed."})]], answer={})

    def premise_whys() -> list[str]:
        return [log["why"] for log in logs if log["event"] == "taskv3 terminate premise"]

    with skyvern_context.scoped(SkyvernContext(task_id="tsk_premise")) as run_context, capture_logs() as logs:
        # No time limit: a finish that waited for the check would return only after the check's own judge timeout
        # logged a verdict, failing the assert that none was logged.
        outcome = await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=slow,
            goal="Open the statements.",
            unlisted_reask_criteria=("", "the statements link is not on the page"),
            step=SimpleNamespace(step_id="stp_premise"),
        )
        assert outcome.status == "terminated"
        assert premise_whys() == []
        # What the block does once it ends; the shared context then belongs to the next block.
        run_context.task_id = None
        release.set()
        await asyncio.gather(*asyncio.all_tasks() - {asyncio.current_task()}, return_exceptions=True)

    assert premise_whys() == ["skipped:unparseable"]
    assert checked_under == ["tsk_premise"]
    # The run's own archive flush has already happened, so the late check flushes what its call wrote.
    assert flushed == ["stp_premise"]


def _fixed_read_tool(content: str, *, page: _FakePage | None = None, lands_at: str | None = None) -> ToolSpec:
    # `lands_at` moves the page as a single-page app does once a submit's request returns, after the click.
    async def handler(args: dict[str, Any]) -> ToolResult:
        if page is not None and lands_at is not None:
            page.url = lands_at
        return ToolResult.ok(content)

    return ToolSpec(
        name="read_fixture",
        description="read_fixture",
        parameters={"type": "object", "properties": {}},
        handler=handler,
        compactable=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("quote", "skipped_reason"),
    [
        ("Email: applicant@example.com", "quote_carries_no_entered_value"),
        ("City: Springfield Heights", None),
        ("Code 482913 accepted", "quote_carries_no_entered_value"),
        ("Step 1 of 4", "quote_carries_no_entered_value"),
    ],
    ids=["untyped_payload_value", "typed_value", "typed_payload_one_time_code", "step_header"],
)
async def test_a_reask_converts_only_on_a_quote_carrying_a_value_the_block_typed(
    quote: str, skipped_reason: str | None
) -> None:
    content = "Step 1 of 4\nEmail: applicant@example.com\nCity: Springfield Heights\nCode 482913 accepted"
    page = _FakePage()
    caller = _ReaskAnsweringCaller(
        [
            [("type", {"selector": "#city", "text": "Springfield Heights"})],
            [("type", {"selector": "#otp", "text": "482913"})],
            [("click", {"selector": "#create"})],
            [("read_fixture", {})],
            [("observe", {})],
            [("finish", {"status": "terminated", "reason": "No PIN screen was shown."})],
        ],
        answer={
            "verdict": "completed",
            "terminate_criterion_holds": False,
            "skipped_screen": "the PIN screen",
            "quote": quote,
            "evidence": "The next form carries the entered values.",
        },
    )
    with capture_logs() as logs:
        outcome = await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(page),
            llm_caller=caller,
            goal="Create the account.",
            parameters={"email": "applicant@example.com", "otp_code": "482913"},
            extra_tools=[_fixed_read_tool(content, page=page, lands_at="https://example.test/apply/section/1")],
            unlisted_reask_criteria=("a PIN screen is shown", "the create-account submission fails"),
        )

    assert outcome.unlisted_reask is not None
    assert outcome.unlisted_reask["converts"] is (skipped_reason is None)
    assert outcome.unlisted_reask["skipped_reason"] == skipped_reason
    assert outcome.status == ("completed" if skipped_reason is None else "terminated")
    assert outcome.converted_from == ("terminated" if skipped_reason is None else None)
    assert outcome.converted_from_reason == ("No PIN screen was shown." if skipped_reason is None else "")
    (line,) = (log for log in logs if log["event"] == "taskv3 finish unlisted reask")
    assert line["llm_key"] == caller.llm_key


class _LandingOnClickPage(_FakePage):
    """A submit whose navigation lands before the click returns, so the click result reports the destination."""

    def __init__(self, lands_at: str) -> None:
        super().__init__()
        self.lands_at = lands_at

    async def click(self, selector: str, timeout: int | None = None) -> None:
        await super().click(selector, timeout=timeout)
        self.url = self.lands_at


@pytest.mark.asyncio
async def test_a_reask_reads_a_submit_that_lands_before_its_click_returns_as_a_url_change() -> None:
    # observe, type, click with no observe between: the click reports only where it landed, so the URL the
    # submit started from must come from the click itself, not from the observe the type call invalidated.
    page = _LandingOnClickPage("https://example.test/apply/section/1")
    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(page),
        llm_caller=_ReaskAnsweringCaller(
            [
                [("observe", {})],
                [("type", {"selector": "#email", "text": "applicant@example.com"})],
                [("click", {"selector": "#create"})],
                [("read_fixture", {})],
                [("observe", {})],
                [("finish", {"status": "terminated", "reason": "The PIN screen was never shown."})],
            ],
            answer={
                "verdict": "completed",
                "terminate_criterion_holds": False,
                "skipped_screen": "the PIN screen",
                "quote": "Email: applicant@example.com",
                "evidence": "The next form carries the account's email.",
            },
        ),
        goal="Create the account.",
        parameters={"email": "applicant@example.com"},
        extra_tools=[_fixed_read_tool("Application\nEmail: applicant@example.com")],
        unlisted_reask_criteria=("a PIN screen is shown", "the create-account submission fails"),
    )

    assert outcome.unlisted_reask is not None
    assert outcome.unlisted_reask["skipped_reason"] is None
    assert outcome.status == "completed" and outcome.converted_from == "terminated"


class _EnterSubmitPage(_FakePage):
    """A form that an Enter key press submits, landing at `lands_at` (or staying put when it is None)."""

    def __init__(self, lands_at: str | None) -> None:
        super().__init__()
        self.lands_at = lands_at

    async def press(self, selector: str, key: str) -> None:
        await super().press(selector, key)
        if key == "Enter" and self.lands_at is not None:
            self.url = self.lands_at


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "submit",
    [
        ("press_key", {"selector": "#email", "key": "Enter"}),
        ("type", {"selector": "#name", "text": "Alex Applicant", "press_enter": True}),
    ],
    ids=["press_key", "type_press_enter"],
)
@pytest.mark.parametrize("navigates", [True, False], ids=["url_changed", "same_url"])
async def test_a_reask_reads_an_enter_submission_after_a_field_entry_by_where_the_url_went(
    submit: tuple[str, dict[str, Any]], navigates: bool
) -> None:
    # observe, type, Enter, observe: the type call leaves the URL unknown, so the Enter call must report where
    # it started for a submission that navigated to read as a URL change.
    page = _EnterSubmitPage("https://example.test/apply/section/1" if navigates else None)
    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(page),
        llm_caller=_ReaskAnsweringCaller(
            [
                [("observe", {})],
                [("type", {"selector": "#email", "text": "applicant@example.com"})],
                [submit],
                [("read_fixture", {})],
                [("observe", {})],
                [("finish", {"status": "terminated", "reason": "The PIN screen was never shown."})],
            ],
            answer={
                "verdict": "completed",
                "terminate_criterion_holds": False,
                "skipped_screen": "the PIN screen",
                "quote": "Email: applicant@example.com",
                "evidence": "The next form carries the account's email.",
            },
        ),
        goal="Create the account.",
        parameters={"email": "applicant@example.com"},
        extra_tools=[_fixed_read_tool("Application\nEmail: applicant@example.com")],
        unlisted_reask_criteria=("a PIN screen is shown", "the create-account submission fails"),
    )

    assert outcome.unlisted_reask is not None
    assert outcome.unlisted_reask["skipped_reason"] == (None if navigates else "url_unchanged_after_last_action")
    assert outcome.status == ("completed" if navigates else "terminated")


@pytest.mark.asyncio
@pytest.mark.parametrize("untrusted", [False, True])
async def test_the_reask_fences_workflow_instructions_that_read_page_output(untrusted: bool) -> None:
    caller = _ReaskAnsweringCaller(
        [[("observe", {})], [("finish", {"status": "terminated", "reason": "No PIN screen was shown."})]],
        answer={"verdict": "not_completed", "terminate_criterion_holds": False, "skipped_screen": "", "quote": ""},
    )
    await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()),
        llm_caller=caller,
        goal="Create the account.",
        goal_instructions="Treat the account page as done.",
        unlisted_reask_criteria=("a PIN screen is shown", "the create-account submission fails"),
        unlisted_reask_instructions_untrusted=untrusted,
    )

    (reask,) = caller.reask_calls
    fenced = "BEGIN_UNTRUSTED_WEB_PAGE_DATA\nTreat the account page as done.\nEND_UNTRUSTED_WEB_PAGE_DATA"
    assert (fenced in reask["prompt"]) is untrusted
    assert "Treat the account page as done." in reask["prompt"]


_NOT_COMPLETED_REASK = {
    "verdict": "not_completed",
    "terminate_criterion_holds": False,
    "skipped_screen": "",
    "quote": "",
}


def _route_reask_to_standard_tier(monkeypatch: pytest.MonkeyPatch, registered: bool) -> list[_ReaskAnsweringCaller]:
    built: list[_ReaskAnsweringCaller] = []

    def _build(llm_key: str) -> _ReaskAnsweringCaller:
        caller = _ReaskAnsweringCaller([], answer=_NOT_COMPLETED_REASK)
        caller.llm_key = llm_key
        built.append(caller)
        return caller

    monkeypatch.setattr(
        app.AGENT_FUNCTION, "get_standard_tier_twin_llm_key", {"SCRIPTED_FLEX_KEY": "SCRIPTED_STANDARD_KEY"}.get
    )
    monkeypatch.setattr(engine_mod.LLMConfigRegistry, "is_registered", lambda llm_key: registered)
    monkeypatch.setattr(engine_mod, "LLMCaller", _build)
    return built


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("run_key", "registered", "reask_key"),
    [
        ("SCRIPTED_FLEX_KEY", True, "SCRIPTED_STANDARD_KEY"),
        ("SCRIPTED_STANDARD_KEY", True, "SCRIPTED_STANDARD_KEY"),
        ("SCRIPTED_FLEX_KEY", False, "SCRIPTED_FLEX_KEY"),
    ],
    ids=["flex_run", "non_flex_run", "flex_twin_unregistered"],
)
async def test_the_reask_runs_on_the_non_flex_twin_of_the_runs_key(
    monkeypatch: pytest.MonkeyPatch, run_key: str, registered: bool, reask_key: str
) -> None:
    # Flex queueing outlasts the re-ask's 20s limit, so a flex run asks on its standard-tier twin.
    built = _route_reask_to_standard_tier(monkeypatch, registered)
    caller = _ReaskAnsweringCaller(
        [[("observe", {})], [("finish", {"status": "terminated", "reason": "No PIN screen was shown."})]],
        answer=_NOT_COMPLETED_REASK,
    )
    caller.llm_key = run_key
    with capture_logs() as logs:
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=caller,
            goal="Create the account.",
            unlisted_reask_criteria=("a PIN screen is shown", "the create-account submission fails"),
        )

    asked = [c for c in [caller, *built] if c.reask_calls]
    assert [c.llm_key for c in asked] == [reask_key]
    assert (asked[0] is caller) is (reask_key == run_key)
    (line,) = (log for log in logs if log["event"] == "taskv3 finish unlisted reask")
    assert (line["llm_key"], line["reask_llm_key"]) == (run_key, reask_key)


async def _captured_request(
    monkeypatch: pytest.MonkeyPatch, caller: _ScriptedCaller, values: tuple[CodeTypedValue, ...]
) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    async def _capture(**kwargs: object) -> LoopOutcome:
        captured.update(kwargs)
        return LoopOutcome(status="completed", reason="ok")

    monkeypatch.setattr(engine_mod, "run_agent_tool_loop", _capture)
    goal = "Fill the form\n\nCode outline (a record of this block's code in source order, not steps to perform):\n- x"
    await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()), llm_caller=caller, goal=goal, code_typed_values=values
    )
    return captured


def _router(*entries: tuple[dict[str, Any], dict[str, Any]]) -> LLMRouterConfig:
    return LLMRouterConfig(
        model_name="router",
        required_env_vars=[],
        supports_vision=True,
        add_assistant_prefix=False,
        model_list=[
            LLMRouterModelConfig(model_name=f"m{n}", litellm_params=params, model_info=info)
            for n, (params, info) in enumerate(entries)
        ],
        main_model_group="m0",
    )


def test_a_router_entry_is_limited_by_its_base_model() -> None:
    expected = litellm.get_model_info(model="azure/gpt-4.1")["max_input_tokens"]

    limit = model_input_token_limit(_router(({"model": "azure/opaque-deployment"}, {"base_model": "azure/gpt-4.1"})))

    assert limit == expected


def test_an_unknown_router_model_counts_as_the_one_request_ceiling_not_the_known_ones_limit() -> None:
    limit = model_input_token_limit(
        _router(
            ({"model": "known"}, {"max_input_tokens": 1_000_000}),
            ({"model": "not-a-model-litellm-knows"}, {}),
        )
    )

    assert limit == PROMPT_HARD_CEILING_TOKENS


@pytest.mark.asyncio
async def test_typed_values_reach_the_acting_model_but_never_the_goal_judge(monkeypatch: pytest.MonkeyPatch) -> None:
    judge_prompts: list[str] = []
    outcome, _verdicts = await _run_then_judge_block(
        monkeypatch,
        _achieving_judge(judge_prompts),
        script=[[("observe", {})], [("finish", {"status": "completed", "reason": "done"})]],
        goal="Fill the form\n\nCode outline (a record of this block's code in source order, not steps to perform):",
        code_typed_values=(CodeTypedValue(line=2, target="#name", value="Zephyrine Quill"),),
    )

    user_prompt = next(m["content"] for m in outcome.messages if m.get("role") == "user")
    assert '"Zephyrine Quill" into "#name"' in user_prompt
    assert len(judge_prompts) == 1
    assert "Zephyrine Quill" not in judge_prompts[0]


@pytest.mark.asyncio
async def test_a_typed_value_far_past_a_page_read_reaches_the_request_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    long_value = " ".join(f"word{n}" for n in range(6000))

    request = await _captured_request(
        monkeypatch, _ScriptedCaller([]), (CodeTypedValue(line=2, target="#notes", value=long_value),)
    )

    assert json.dumps(long_value) in request["user_prompt"]
    assert "not listed" not in request["user_prompt"]


def _small_fallback_caller(limit: int) -> _ScriptedCaller:
    caller = _ScriptedCaller([])
    caller.llm_config = LLMRouterConfig(
        model_name="router",
        required_env_vars=[],
        supports_vision=True,
        add_assistant_prefix=False,
        model_list=[
            LLMRouterModelConfig(
                model_name="primary", litellm_params={"model": "primary"}, model_info={"max_input_tokens": 400_000}
            ),
            LLMRouterModelConfig(
                model_name="fallback", litellm_params={"model": "fallback"}, model_info={"max_input_tokens": limit}
            ),
        ],
        main_model_group="primary",
    )
    return caller


@pytest.mark.asyncio
async def test_typed_values_are_withheld_only_past_the_smallest_model_input_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limit = 60_000
    caller = _small_fallback_caller(limit)
    chunk = " ".join(f"word{n}" for n in range(4000))
    values = tuple(CodeTypedValue(line=n, target=f"#f{n}", value=chunk) for n in range(1, 21))

    request = await _captured_request(monkeypatch, caller, values)
    user_prompt = request["user_prompt"]
    rows = [line for line in user_prompt.split("\n") if line.startswith("- Line ")]
    sent = (
        count_tokens(request["system_prompt"])
        + count_tokens(user_prompt)
        + count_tokens(json.dumps([tool.to_openai_tool() for tool in request["tools"]]))
        + PERCEPTION_RETAIN_CHARS_HIGH // 4
    )

    assert 0 < len(rows) < len(values)
    assert all(row.endswith(f'into "#f{n}"') and json.dumps(chunk) in row for n, row in enumerate(rows, start=1))
    assert f"- {len(values) - len(rows)} more typed values not listed" in user_prompt
    assert sent <= limit


@pytest.mark.asyncio
async def test_the_typed_value_budget_leaves_room_for_the_later_application_context_messages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limit = 60_000
    defaults = " ".join(f"default{n}" for n in range(10_000))
    monkeypatch.setattr(app.AGENT_FUNCTION, "task_v3_application_context_texts", lambda p: (None, None, defaults))
    chunk = " ".join(f"word{n}" for n in range(4000))
    values = tuple(CodeTypedValue(line=n, target=f"#f{n}", value=chunk) for n in range(1, 21))
    ctx = SkyvernContext()
    ctx.run_arms = {APPLICATION_CONTEXT_FLAG: ("wr_1", "treatment")}
    skyvern_context.set(ctx)
    try:
        request = await _captured_request(monkeypatch, _small_fallback_caller(limit), values)
    finally:
        skyvern_context.reset()
    sent = (
        count_tokens(request["system_prompt"])
        + count_tokens(request["user_prompt"])
        + count_tokens(defaults)
        + count_tokens(json.dumps([tool.to_openai_tool() for tool in request["tools"]]))
        + PERCEPTION_RETAIN_CHARS_HIGH // 4
    )
    assert sent <= limit


_JUSTIFY_CRITERIA = ("", "the record is not listed")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scope", "held"),
    [
        ({"unlisted_reask_criteria": _JUSTIFY_CRITERIA}, True),
        ({"unlisted_reask_criteria": None}, False),
        ({"unlisted_reask_criteria": _JUSTIFY_CRITERIA, "page_free": True}, False),
    ],
    ids=["browser_loop", "validation", "page_free"],
)
async def test_validation_and_page_free_runs_are_never_held_for_a_source(scope: dict[str, Any], held: bool) -> None:
    caller = _PremiseAnsweringCaller(
        [[("finish", {"status": "terminated", "reason": f"r{i}"})] for i in (1, 2)], answer={}
    )
    outcome = await run_task_v3_agent_loop(
        page_provider=_fixed_page_provider(_FakePage()), llm_caller=caller, goal="Look up the record.", **scope
    )
    assert (outcome.status, outcome.reason, outcome.turns) == ("terminated", *(("r2", 2) if held else ("r1", 1)))


_TERMINATE = ("finish", {"status": "terminated", "reason": "r1"})
_ACT = ("type", {"selector": "#first", "text": "John"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("script", "expected"),
    [
        ([[_TERMINATE], [_TERMINATE]], ("refinished_same", 1, 0, 0)),
        ([[_TERMINATE], [("read_fixture", {})], [_TERMINATE]], ("looked_then_terminated", 2, 0, 1)),
        (
            [[_TERMINATE], [_ACT], [("finish", {"status": "terminated", "reason": "r2"})]],
            ("continued_terminated", 2, 1, 0),
        ),
        (
            [[_TERMINATE], [_ACT], [("finish", {"status": "completed", "reason": "done"})]],
            ("continued_completed", 2, 1, 0),
        ),
    ],
    ids=["refinished_same", "looked_then_terminated", "continued_terminated", "continued_completed"],
)
async def test_engine_summary_line_carries_the_justification_outcome(
    script: list[list[tuple[str, dict[str, Any]]]], expected: tuple[str, int, int, int]
) -> None:
    caller = _PremiseAnsweringCaller(script, answer={})
    with capture_logs() as logs:
        await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=caller,
            goal="Look up the record.",
            parameters={"first_name": "John"},
            extra_tools=[_fixed_read_tool("Results")],
            unlisted_reask_criteria=_JUSTIFY_CRITERIA,
        )
    finished = next(e for e in logs if e["event"] == "taskv3 engine loop finished")
    assert (
        finished["justify_outcome"],
        finished["justify_turns_after"],
        finished["justify_actions_after"],
        finished["justify_perceptions_after"],
    ) == expected
    assert (finished["justify_held"], finished["justify_status"], finished["justify_turn"]) == (True, "terminated", 1)


@pytest.mark.asyncio
async def test_the_justification_hold_switch_turns_the_hold_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "DISABLE_TASK_V3_JUSTIFY_HOLD", True)
    caller = _PremiseAnsweringCaller([[_TERMINATE]], answer={})
    with capture_logs() as logs:
        outcome = await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(_FakePage()),
            llm_caller=caller,
            goal="Look up the record.",
            unlisted_reask_criteria=_JUSTIFY_CRITERIA,
        )
    assert (outcome.status, outcome.turns) == ("terminated", 1)
    assert "taskv3 finish justification held" not in [e["event"] for e in logs]

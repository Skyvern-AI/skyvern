"""Unit tests for the Task V3 captcha tool."""

from __future__ import annotations

import asyncio
import functools
from contextlib import AbstractContextManager
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import RunArm, SkyvernContext
from skyvern.forge.taskv3 import captcha_tools, input_dispatch
from skyvern.forge.taskv3.engine import _passive_page_read
from skyvern.forge.taskv3.goal_check import ToolTrail
from skyvern.forge.taskv3.loop import ActivityRecency, ToolResult, ToolSpec, make_finish_tool, run_agent_tool_loop
from skyvern.forge.taskv3.run_arms import CAPTCHA_LIMITS_OFF_FLAG
from skyvern.forge.taskv3.tools import RequestRecord, apply_request_record, reading_passively
from skyvern.webeye.utils import captcha_solver as captcha_solver_module
from skyvern.webeye.utils.captcha_solver import ChallengeOutcome, ChallengeStatus
from skyvern.webeye.utils.challenge_signature import (
    LandedPage,
    SolverExtensionCheck,
    TurnstileState,
    turnstiles_sentence,
)
from tests.unit.conftest import (
    OcrRecordingAgentFunction,
    ScopeRecordingAgentFunction,
)
from tests.unit.test_taskv3_loop import _ScriptedCaller

_SOLVED = ChallengeOutcome(ChallengeStatus.SOLVED, arm="dom_checkbox")
_ABSENT = ChallengeOutcome(ChallengeStatus.ABSENT, page_state="clear")
_UNSOLVED = ChallengeOutcome(ChallengeStatus.UNSOLVED, attempts=("dom_checkbox:not_solved",))
_INCOMPLETE = ChallengeOutcome(ChallengeStatus.ABSENT, page_state="clear", unread=("presence_probe",))


def _task(**overrides: Any) -> SimpleNamespace:
    base: dict[str, Any] = {
        "task_id": "tsk_1",
        "workflow_run_id": "wr_1",
        "browser_session_id": "bs_1",
        "error_code_mapping": None,
        "started_at": None,
        "created_at": None,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _provider(page: Any) -> Any:
    async def _get_page() -> Any:
        return page

    return _get_page


def _limits_arm(arm: RunArm | None) -> AbstractContextManager[SkyvernContext]:
    context = SkyvernContext(task_id="tsk_1")
    if arm is not None:
        context.run_arms = {CAPTCHA_LIMITS_OFF_FLAG: ("wr_1", arm)}
    return skyvern_context.scoped(context)


async def _play_solve_replies(tools: list[ToolSpec], replies: list[list[dict[str, Any]]]) -> list[dict[str, Any]]:
    """Plays one model reply per list of solve_captcha arguments through the real loop and returns its log lines."""
    calls = [[("solve_captcha", args) for args in reply] for reply in replies]
    with capture_logs() as logs:
        await run_agent_tool_loop(
            llm_caller=_ScriptedCaller([*calls, [("finish", {"status": "terminated", "reason": "blocked"})]]),
            system_prompt="sys",
            user_prompt="goal",
            tools=[*tools, make_finish_tool()],
            max_turns=20,
            max_tool_calls=40,
        )
    return logs


def _past_limit_lines(logs: list[dict[str, Any]]) -> list[tuple[str, int, bool]]:
    return [
        (line["captcha_limit"], line["count"], line["refused"])
        for line in logs
        if line["event"] == "taskv3 captcha call past limit"
    ]


def test_build_captcha_tools_always_offered() -> None:
    tools, guidance = captcha_tools.build_captcha_tools(_task(), _provider(object()), organization_id="o_1")
    assert [t.name for t in tools] == ["solve_captcha"]
    tool = tools[0]
    # Persisted with a screenshot for artifact parity, but not billed/budgeted: a solve is anti-bot
    # overhead, not a user-facing navigation step, and a no-op "absent" ok must not meter like an action.
    assert tool.recordable is True
    assert tool.billable is False
    assert "captcha" in guidance.lower()
    # Guidance must steer the model off the visible symptom (submit didn't advance), since it cannot
    # see the cross-origin iframe that carries the gate.
    assert "advance" in guidance.lower() or "verify you are human" in guidance.lower()


@pytest.mark.asyncio
async def test_solve_captcha_page_unavailable_is_error(monkeypatch: pytest.MonkeyPatch) -> None:
    ladder = AsyncMock()
    monkeypatch.setattr(captcha_tools, "solve_challenge", ladder)
    tools, _ = captcha_tools.build_captcha_tools(_task(), _provider(None), organization_id="o_1")
    result = await tools[0].handler({})
    assert result.status == "error"
    ladder.assert_not_awaited()


@pytest.mark.parametrize(
    ("outcome", "told"),
    [
        pytest.param(_SOLVED, ["captcha solved", "retry"], id="checkbox-click"),
        pytest.param(
            ChallengeOutcome(ChallengeStatus.SOLVED, arm="token"), ["unconfirmed"], id="token-written-not-rechecked"
        ),
        pytest.param(
            ChallengeOutcome(
                ChallengeStatus.SOLVED, arm="extension", turnstiles=(TurnstileState("cf-chl-widget-0", passed=True),)
            ),
            ["captcha solved", "retry"],
            id="the-only-widget-has-passed",
        ),
        pytest.param(
            ChallengeOutcome(
                ChallengeStatus.SOLVED,
                arm="extension",
                extension_label="Cloudflare",
                turnstiles=(
                    TurnstileState("cf-chl-widget-0", passed=True),
                    TurnstileState("cf-chl-widget-1", hidden=True),
                ),
            ),
            ["Cloudflare widget has passed"],
            id="another-widget-still-pending",
        ),
        pytest.param(
            ChallengeOutcome(
                ChallengeStatus.SOLVED,
                arm="extension",
                extension_label="Cloudflare",
                other_captchas=("a reCAPTCHA",),
            ),
            ["Cloudflare widget has passed"],
            id="another-captcha-named",
        ),
    ],
)
@pytest.mark.asyncio
async def test_solve_captcha_solved_returns_ok(
    monkeypatch: pytest.MonkeyPatch, outcome: ChallengeOutcome, told: list[str]
) -> None:
    """Catches "captcha solved" for a token that was not rechecked, and "retry submit" beside an open captcha."""
    monkeypatch.setattr(captcha_tools, "solve_challenge", AsyncMock(return_value=outcome))
    tools, _ = captcha_tools.build_captcha_tools(_task(), _provider(object()), organization_id="o_1")
    result = await tools[0].handler({})
    assert (result.status, result.ok_class) == ("ok", "solved")
    claims = ("captcha solved", "retry", "unconfirmed", "Cloudflare widget has passed")
    assert [claim for claim in claims if claim in result.content] == told
    assert turnstiles_sentence(outcome.turnstiles) in result.content
    assert outcome.other_captchas_sentence() in result.content
    assert captcha_tools._RECAPTCHA_RESPONSE_LIFETIME not in result.content


@pytest.mark.asyncio
@pytest.mark.parametrize("stalled_lookup", ["count", "token"])
async def test_solved_captcha_returns_when_response_probe_stalls(
    monkeypatch: pytest.MonkeyPatch, stalled_lookup: str
) -> None:
    async def never_returns(*args: Any) -> bool:
        await asyncio.Event().wait()
        return False

    monkeypatch.setattr(captcha_tools, "_RECAPTCHA_RESPONSE_PROBE_TIMEOUT_SECONDS", 0.01, raising=False)
    monkeypatch.setattr(captcha_tools, "solve_challenge", AsyncMock(return_value=_SOLVED))
    monkeypatch.setattr(
        captcha_tools,
        "_recaptcha_token_populated",
        never_returns if stalled_lookup == "token" else AsyncMock(return_value=True),
    )
    count = never_returns if stalled_lookup == "count" else AsyncMock(return_value=0)
    page = SimpleNamespace(locator=lambda selector: SimpleNamespace(count=count))
    tools, _ = captcha_tools.build_captcha_tools(_task(), _provider(page), organization_id="o_1")
    with capture_logs() as logs:
        async with asyncio.timeout(0.5):
            result = await tools[0].handler({})

    assert (result.status, result.ok_class) == ("ok", "solved")
    assert captcha_tools._RECAPTCHA_RESPONSE_LIFETIME not in result.content
    [outcome] = [line for line in logs if line["event"] == "taskv3 captcha solve outcome"]
    assert outcome["recaptcha_response_present"] is None


@pytest.mark.asyncio
async def test_response_probe_propagates_cancellation() -> None:
    started = asyncio.Event()

    async def count() -> int:
        started.set()
        await asyncio.Event().wait()
        return 0

    page = SimpleNamespace(locator=lambda selector: SimpleNamespace(count=count))
    async with asyncio.timeout(0.5):
        probe = asyncio.create_task(captcha_tools._recaptcha_response_present(page))
        await started.wait()
        probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await probe


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hcaptcha", "response", "expected"), [(False, True, True), (False, False, False), (True, True, None)]
)
async def test_response_probe_preserves_ordinary_results(
    monkeypatch: pytest.MonkeyPatch, hcaptcha: bool, response: bool, expected: bool | None
) -> None:
    monkeypatch.setattr(captcha_tools, "_recaptcha_token_populated", AsyncMock(return_value=response))
    page = SimpleNamespace(locator=lambda selector: SimpleNamespace(count=AsyncMock(return_value=int(hcaptcha))))
    assert await captcha_tools._recaptcha_response_present(page) is expected


@pytest.mark.asyncio
async def test_solve_captcha_absent_is_ok_and_steers_away(monkeypatch: pytest.MonkeyPatch) -> None:
    # No challenge present: this must be an ok the model can retry after a fresh observe — never an
    # error, and never a blanket instruction to stop calling solve_captcha, since a later page state
    # (e.g. a frame-nested challenge that appears after further navigation) may genuinely have one.
    ladder = AsyncMock(return_value=_ABSENT)
    monkeypatch.setattr(captcha_tools, "solve_challenge", ladder)
    tools, _ = captcha_tools.build_captcha_tools(_task(), _provider(object()), organization_id="o_1")
    handler = tools[0].handler

    result = await handler({})

    assert result.status == "ok"
    assert "no" in result.content.lower() and "captcha" in result.content.lower()
    assert "do not retry solve_captcha" not in result.content.lower()

    # The cap is not consumed by an absent result: calling again still reaches the ladder.
    await handler({})
    assert ladder.await_count == 2


@pytest.mark.asyncio
async def test_every_ok_branch_names_a_distinct_outcome_class(monkeypatch: pytest.MonkeyPatch) -> None:
    # The tool returns ok on three different events -- it solved one, there was none to solve, and it
    # declined after the cap -- and `tool_status` cannot tell them apart, so a blind detector and a
    # working one are the same row to every downstream reader. Drives all three through the real
    # handler rather than pinning strings: the branches were previously separable only by
    # `len(content)`, which is exactly the accident this replaces (it has already changed once).
    ladder = AsyncMock(return_value=_SOLVED)
    monkeypatch.setattr(captcha_tools, "solve_challenge", ladder)
    tools, _ = captcha_tools.build_captcha_tools(_task(), _provider(object()), organization_id="o_1")
    handler = tools[0].handler

    solved = await handler({})
    ladder.return_value = _ABSENT
    absent = await handler({})
    ladder.return_value = _INCOMPLETE
    incomplete = await handler({})
    # Exhaust the cap on real failures, then the next call is the short-circuit branch.
    ladder.return_value = _UNSOLVED
    for _ in range(captcha_tools._MAX_SOLVE_ATTEMPTS):
        await handler({})
    declined = await handler({})

    assert (solved.status, solved.ok_class) == ("ok", "solved")
    assert (absent.status, absent.ok_class) == ("ok", "absent")
    assert (incomplete.status, incomplete.ok_class) == ("ok", "check_incomplete")
    assert (declined.status, declined.ok_class) == ("ok", "attempts_exhausted")
    # Distinctness is the property that matters: two branches sharing a value would reintroduce the
    # conflation while every per-branch assertion above still passed.
    assert len({solved.ok_class, absent.ok_class, incomplete.ok_class, declined.ok_class}) == 4


def test_every_ok_construction_in_the_module_names_an_ok_class() -> None:
    """Totality, which the three per-branch assertions above cannot give.

    `tool_ok_class` is emitted only when the site names one, so a fourth `ok` branch added here
    without an `ok_class` is silently absent from the facet: its rows still carry `tool_status=ok`,
    the buckets stop summing to the tool's own ok total, and every test above stays green because
    each pins a branch that exists. Read out of the module's own AST rather than from a list of
    known call sites -- an enumerated list is the same defect one level up and would not see the
    fourth branch either.
    """
    import ast
    import inspect
    import pathlib

    module_path = pathlib.Path(inspect.getfile(captcha_tools))
    source = module_path.read_text()
    tree = ast.parse(source)

    ok_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "ok"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "ToolResult"
    ]
    # Anti-vacuity, both directions. A walk that matched nothing would satisfy the loop below in
    # silence, and a walk that matched fewer sites than the file spells out is reading past some of
    # them -- either way the check would vouch for branches it never saw.
    assert len(ok_calls) == source.count("ToolResult.ok("), "the AST walk missed an ok construction"
    assert len(ok_calls) >= 3, "the scan found no ok constructions to check; it is not looking"

    unnamed = []
    for node in ok_calls:
        named = [k for k in node.keywords if k.arg == "ok_class"]
        # `**mapping` carries keys this scan cannot read, so it cannot vouch for the site either.
        readable = named and not any(isinstance(k.value, ast.Constant) and k.value.value is None for k in named)
        if not readable:
            unnamed.append(node.lineno)
    assert not unnamed, f"ToolResult.ok() with no ok_class at {module_path.name} lines {unnamed}"

    # The other route to an ok: the raw constructor takes the class positionally and can pair an
    # `ok` status with an `error_class`, so it would evade the check above entirely. This module
    # has no reason to use it, and the cheapest way to keep the scan total is to keep it that way.
    raw = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "ToolResult"
    ]
    assert not raw, f"raw ToolResult(...) construction bypasses the ok_class check at lines {raw}"

    classes = {
        k.value.value
        for node in ok_calls
        for k in node.keywords
        if k.arg == "ok_class" and isinstance(k.value, ast.Constant)
    }
    assert {"solved", "absent", "attempts_exhausted"} <= classes, "the scan is not reading the real sites"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "fresh",
        "unavailable",
        "empty",
        "cancel",
        "refresh",
        "pending",
        "error",
        "final",
        "moved",
        "completed",
        "failed",
        "malformed",
    ],
)
async def test_solve_captcha_unsolved_is_error(monkeypatch: pytest.MonkeyPatch, mode: str) -> None:
    """A second unsolved result used to reach finish with only the previous page in view."""
    page = 0
    reads = []
    trail = ToolTrail()
    activity = ActivityRecency()
    ctx = SkyvernContext(task_id="tsk_fixture")
    ctx.register_secret_value("hidden-fixture-value", hide_from_model=True)

    async def solve(*args: Any, **kwargs: Any) -> ChallengeOutcome:
        nonlocal page
        page += 1
        if page == 2 and mode in ("refresh", "pending"):
            ctx.refresh_working_page = True
        return _UNSOLVED

    async def reload_page() -> None:
        nonlocal page
        if mode == "pending":
            raise RuntimeError("reload failed")
        page = 3

    async def should_cancel() -> bool:
        return page == 2 and mode == "cancel"

    async def observe(args: dict[str, Any]) -> ToolResult:
        reads.append((page, reading_passively()))
        if page == 2 and mode == "unavailable":
            raise RuntimeError("private detail")
        if page == 2 and mode == "empty":
            return ToolResult.error("")
        if page == 2 and mode == "error":
            return ToolResult.error("tab unavailable hidden-fixture-value")
        return ToolResult.ok(f"page {page} hidden-fixture-value", screenshots=[bytes([page])])

    requests = []

    class Caller(_ScriptedCaller):
        async def call(self, **kwargs: Any) -> dict[str, Any]:
            requests.append([m.copy() for m in self.message_history if m.get("role") == "tool"])
            return await super().call(**kwargs)

    async def probe() -> str:
        return str(page) if mode == "moved" else "same"

    monkeypatch.setattr(captcha_tools, "solve_challenge", solve)
    tools, _ = captcha_tools.build_captcha_tools(_task(), _provider(object()), organization_id="o_1")
    solve_batch = [("solve_captcha", {}), ("observe", {})]
    status = {"completed": "completed", "failed": "failed", "malformed": None}.get(mode, "terminated")
    finish = ("finish", {"status": status, "reason": "blocked"})
    final = mode in ("final", "moved", "completed", "failed", "malformed")
    caller = Caller(
        [solve_batch, [("observe", {})], [("solve_captcha", {}), finish] if final else solve_batch, [finish]]
    )
    observe_tool = ToolSpec("observe", "observe", {}, observe, compactable=True, issues_handles=True)
    if mode in ("unavailable", "empty"):
        record = RequestRecord(_provider(object()))

        def lines(tool: str, call: int | None, *, waiting: bool) -> tuple[list[str], list[int], bool, frozenset[Any]]:
            if page == 2:
                return ["POST hidden-fixture-value answered 422"], [422], False, frozenset()
            return [], [], False, frozenset()

        monkeypatch.setattr(record, "lines", lines)
        apply_request_record([observe_tool], record)
    skyvern_context.set(ctx)
    try:
        outcome = await run_agent_tool_loop(
            llm_caller=caller,
            system_prompt="sys",
            user_prompt="goal",
            tools=[
                *tools,
                observe_tool,
                make_finish_tool(),
            ],
            max_turns=2 if final else 10,
            max_tool_calls=10,
            page_probe=probe,
            passive_reader=functools.partial(_passive_page_read, observe_tool),
            activity=activity,
            tool_trail=trail,
            should_cancel=should_cancel,
            reload_page=reload_page,
        )
    finally:
        skyvern_context.reset()
    assert "hidden-fixture-value" not in str(requests)
    assert _UNSOLVED.facts("solve_captcha") in requests[1][-3]["content"]
    assert "skipped" in requests[1][-2]["content"]
    assert "page 1" in requests[1][-1]["content"]
    if mode == "cancel" or final:
        assert caller.calls == 3 and len(reads) == 2
        expected = {"cancel": "canceled", "final": "terminated", "failed": "failed"}
        assert outcome.status == expected.get(mode, "budget_exhausted")
        if mode in ("final", "failed"):
            assert outcome.reason == "blocked"
        return
    assert outcome.status == ("budget_exhausted" if mode == "pending" else "terminated")
    assert _UNSOLVED.facts("solve_captcha") in requests[3][-3]["content"]
    assert "skipped" in requests[3][-2]["content"]
    latest = requests[3][-1]["content"]
    if mode in ("unavailable", "pending", "error", "empty"):
        assert "private detail" not in latest
        assert ("tab unavailable" if mode == "error" else "unknown") in latest
        assert caller.screenshots_per_call[3] is None
        if mode in ("unavailable", "empty"):
            assert latest.count("answered 422") == 1
        if mode == "pending":
            assert len(reads) == 2
    else:
        assert f"page {page}" in latest and "page 1" not in str(requests[3])
        assert trail.page_read is not None and trail.page_read.content == latest
        assert activity.read_started_at is not None
        assert caller.screenshots_per_call[-1] == [bytes([page])]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "error_class"),
    [
        (None, "solve_timed_out"),
        (RuntimeError("fixture"), "solve_raised"),
        (ChallengeOutcome(ChallengeStatus.UNSUPPORTED, "arkose", page_state="challenged"), "challenge_unsupported"),
        (_UNSOLVED, "challenge_unsolved"),
        (ChallengeOutcome(ChallengeStatus.UNSOLVED, "captcha", page_state="challenged"), "challenge_not_attempted"),
    ],
    ids=["hang", "raise", "unsupported", "unsolved", "not_attempted"],
)
async def test_a_failed_solve_is_bounded_and_ends_the_rest_of_the_reply(
    monkeypatch: pytest.MonkeyPatch, failure: ChallengeOutcome | Exception | None, error_class: str
) -> None:
    """Catches one model reply running several failing solves in a row, and a hung solve that never returns."""
    solves = 0

    async def solve(*_args: Any, **_kwargs: Any) -> ChallengeOutcome:
        nonlocal solves
        solves += 1
        if failure is None:
            await asyncio.Event().wait()
            raise AssertionError("should be cancelled")
        if isinstance(failure, Exception):
            raise failure
        return failure

    monkeypatch.setattr(captcha_tools, "solve_challenge", solve)
    monkeypatch.setattr(captcha_tools, "_SOLVE_CAPTCHA_CEILING_SECONDS", 0.01 if failure is None else 5)
    tools, _ = captcha_tools.build_captcha_tools(_task(), _provider(object()), organization_id="o_1")
    logs = await asyncio.wait_for(_play_solve_replies(tools, [[{}, {}, {}]]), timeout=5)

    assert solves == 1
    [skipped] = [line for line in logs if line["event"] == "taskv3 batch calls skipped"]
    assert (skipped["skipped"], skipped["after_error_class"]) == (2, error_class)


@pytest.mark.asyncio
async def test_solve_captcha_threads_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    ladder = AsyncMock(return_value=_SOLVED)
    monkeypatch.setattr(captcha_tools, "solve_challenge", ladder)
    page = object()
    tools, _ = captcha_tools.build_captcha_tools(
        _task(workflow_run_id="wr_9", browser_session_id="bs_9"), _provider(page), organization_id="o_9"
    )
    await tools[0].handler({})
    ladder.assert_awaited_once()
    kwargs = dict(ladder.await_args.kwargs)
    # The ladder's widget clicks go through V3's input dispatch, bound to the page being solved.
    click = kwargs.pop("click")
    click_handle = kwargs.pop("click_handle")
    assert (click.func, click.args) == (input_dispatch.click, (page,))
    assert (click_handle.func, click_handle.args) == (input_dispatch.click_handle, (page,))
    assert ladder.await_args.args == (page,)
    assert kwargs == {
        "organization_id": "o_9",
        "workflow_run_id": "wr_9",
        "browser_session_id": "bs_9",
        "probe_child_frames": True,
        "report_no_target": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("arm", [None, "control", "treatment"])
async def test_solve_captcha_attempt_guard_stops_calling_ladder(
    monkeypatch: pytest.MonkeyPatch, arm: RunArm | None
) -> None:
    """Catches the failure cap refusing a solve on the limits-off arm, or running one past the cap on the others."""
    solves = 0

    async def solve(*_args: Any, **_kwargs: Any) -> ChallengeOutcome:
        nonlocal solves
        solves += 1
        return _UNSOLVED

    monkeypatch.setattr(captcha_tools, "solve_challenge", solve)
    monkeypatch.setattr(captcha_tools, "current_tool_call_seq", lambda: 7)
    tools, _ = captcha_tools.build_captcha_tools(_task(), _provider(object()), organization_id="o_1")
    cap = captcha_tools._MAX_SOLVE_ATTEMPTS
    with _limits_arm(arm), capture_logs() as logs:
        results = [await tools[0].handler({}) for _ in range(cap + 1)]

    runs = arm == "treatment"
    assert solves == cap + runs
    assert all(result.error_class == "challenge_unsolved" for result in results[:cap])
    if runs:
        assert results[-1] == results[0]
    else:
        assert (results[-1].status, results[-1].ok_class) == ("ok", "attempts_exhausted")
    before = [line["failed_solves_before"] for line in logs if line["event"] == "taskv3 captcha solve outcome"]
    assert before == list(range(cap + runs))
    assert _past_limit_lines(logs) == [("failed_solves", cap, not runs)]
    assert {line["tool_call_seq"] for line in logs if line["event"] == "taskv3 captcha call past limit"} == {7}


@pytest.mark.asyncio
async def test_solve_captcha_success_resets_failure_streak(monkeypatch: pytest.MonkeyPatch) -> None:
    # A real solve must clear the failure streak, so a task with several genuine captchas is not
    # disabled by earlier failures.
    unsolved = _UNSOLVED
    ladder = AsyncMock(side_effect=[unsolved, unsolved, _SOLVED, unsolved, unsolved, unsolved])
    monkeypatch.setattr(captcha_tools, "solve_challenge", ladder)
    tools, _ = captcha_tools.build_captcha_tools(_task(), _provider(object()), organization_id="o_1")
    handler = tools[0].handler
    # 2 failures, then a solve (streak resets), then 3 more failures = 6 ladder calls before the cap trips.
    for _ in range(6):
        await handler({})
    assert ladder.await_count == 6
    result = await handler({})
    assert ladder.await_count == 6  # cap reached only after 3 CONSECUTIVE post-reset failures
    assert result.status == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        _ABSENT,
        _INCOMPLETE,
        ChallengeOutcome(ChallengeStatus.UNSOLVED, "captcha", page_state="challenged"),
        ChallengeOutcome(ChallengeStatus.UNSOLVED, "captcha", attempts=("extension:found_none",)),
        ChallengeOutcome(ChallengeStatus.UNSOLVED, "captcha", attempts=("extension:raised",)),
        ChallengeOutcome(
            ChallengeStatus.UNSOLVED, "captcha", attempts=("extension:found_none", "recaptcha_service:skipped")
        ),
    ],
    ids=[
        "absent",
        "check_incomplete",
        "no_solver_started",
        "extension_found_none",
        "extension_raised",
        "token_not_requested",
    ],
)
async def test_a_call_in_which_no_solver_acted_does_not_consume_the_cap(
    monkeypatch: pytest.MonkeyPatch, outcome: ChallengeOutcome
) -> None:
    # A call in which no solver acted on a challenge is a no-op; repeated no-ops must never trip the failure cap.
    ladder = AsyncMock(return_value=outcome)
    monkeypatch.setattr(captcha_tools, "solve_challenge", ladder)
    tools, _ = captcha_tools.build_captcha_tools(_task(), _provider(object()), organization_id="o_1")
    handler = tools[0].handler
    for _ in range(captcha_tools._MAX_SOLVE_ATTEMPTS + 3):
        result = await handler({})
        assert result.ok_class != "attempts_exhausted"
        assert "a token for the reCAPTCHA" not in result.content
    assert ladder.await_count == captcha_tools._MAX_SOLVE_ATTEMPTS + 3  # every call reached the ladder


@pytest.mark.asyncio
async def test_solve_captcha_provider_raising_is_error_not_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    ladder = AsyncMock()
    monkeypatch.setattr(captcha_tools, "solve_challenge", ladder)

    async def _raising_provider() -> Any:
        raise RuntimeError("page lost")

    tools, _ = captcha_tools.build_captcha_tools(_task(), _raising_provider, organization_id="o_1")
    result = await tools[0].handler({})
    assert result.status == "error"
    ladder.assert_not_awaited()


class _MarkerOnlyLocator:
    def __init__(self, count: int) -> None:
        self._count = count

    async def count(self) -> int:
        return self._count

    def nth(self, _index: int) -> _MarkerOnlyLocator:
        return self

    async def is_visible(self) -> bool:
        return True

    async def bounding_box(self) -> dict[str, float]:
        return {"x": 10.0, "y": 10.0, "width": 300.0, "height": 80.0}


class _MarkerOnlyPage:
    """Only the generic CAPTCHA marker selector matches, and it is rendered: the real ladder detects a
    challenge, finds no checkbox/anchor/recaptcha arm, and raises CaptchaChallengeUnsolvedError."""

    def __init__(self) -> None:
        self.url = "https://app.example/login"
        self.main_frame = object()
        self.frames: list[Any] = []
        self.markers = 1

    def locator(self, selector: str) -> _MarkerOnlyLocator:
        return _MarkerOnlyLocator(self.markers if selector == captcha_solver_module._CAPTCHA_MARKER_SELECTOR else 0)

    async def wait_for_timeout(self, _milliseconds: int) -> None:
        await asyncio.sleep(0)


def _recaptcha_frame() -> SimpleNamespace:
    element = SimpleNamespace(evaluate=AsyncMock(return_value=[304, 78]))
    return SimpleNamespace(
        url="https://www.google.com/recaptcha/api2/anchor?k=fixture&size=normal",
        parent_frame=SimpleNamespace(parent_frame=None),
        frame_element=AsyncMock(return_value=element),
    )


_CHECK_UNREAD = SolverExtensionCheck(found=False, solved=False, label="Cloudflare", unfinished=True)
_CHECK_REMAINS = replace(_CHECK_UNREAD, found=True)
_CHECK_GONE = replace(_CHECK_UNREAD, landed_on=LandedPage("https://app.example/denied", 403))


class _SwitchableExtensionAgentFunction(ScopeRecordingAgentFunction):
    def __init__(self) -> None:
        super().__init__(record_arms=False)
        self.check: SolverExtensionCheck | None = None
        self.second_look: SolverExtensionCheck | None = _CHECK_GONE
        self.challenge_leaves = False

    async def solver_extension_check(self, page: Any, **_kwargs: object) -> SolverExtensionCheck | None:
        if self.check is not None and self.check.unfinished:
            page.markers = 0 if self.challenge_leaves else 1
            page.frames = [_recaptcha_frame()] if self.check.landed_on else []
        return self.check

    async def page_after_challenge(self, page: Any) -> SolverExtensionCheck | None:
        return self.second_look


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("target_on_screen", "no_target_reports", "arm"),
    [(None, 0, None), (True, 0, None), (False, 2, None), (False, 2, "treatment")],
    ids=["unrecorded", "on_screen", "no_target", "no_target_limits_off"],
)
async def test_capped_solve_never_enters_lifecycle_scope(
    monkeypatch: pytest.MonkeyPatch, target_on_screen: bool | None, no_target_reports: int, arm: RunArm | None
) -> None:
    # Each real solve opens the shared lifecycle scope once; once the failure cap trips, the tool fast-fails BEFORE
    # the ladder, so the vendor lifecycle is never entered again, unless the run's arm switches the cap off.
    agent_function = _SwitchableExtensionAgentFunction()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    monkeypatch.setattr(settings, "TASK_V3_GPT6_MIGRATION", True)
    page = _MarkerOnlyPage()
    tools, _ = captcha_tools.build_captcha_tools(_task(), _provider(page), organization_id="o_1")

    async def handler(args: dict[str, Any]) -> ToolResult:
        with _limits_arm(arm):
            return await tools[0].handler(args)

    # The presence check found the marker but no solver applied: the text claims only that nothing a solver could
    # act on was found, and the no-op call spends no cap.
    for _ in range(captcha_tools._MAX_SOLVE_ATTEMPTS + 1):
        result = await handler({})
        assert result.status == "error"
        assert "its probes found no captcha checkbox or widget to act on." in result.content
        assert "Not finished" not in result.content
    # An extension check that did not finish is reported as unfinished, never as "found none". A full-page check that is
    # still there, and a page that could not be read, are named even when no marker is left. None spends the cap.
    unread = "a check for a checkbox or widget a solver acts on ran out of time or failed"
    for check, second_look, marker_leaves, facts in (
        (_CHECK_UNREAD, None, False, ("nothing was clicked", unread)),
        (_CHECK_REMAINS, _CHECK_GONE, True, ("No checkbox was clicked", "it is still there", "still there: 1, ")),
        (_CHECK_UNREAD, _CHECK_REMAINS, True, ("No checkbox was clicked", "still there: 2, ", unread)),
        (_CHECK_UNREAD, _CHECK_UNREAD, True, ("nothing was clicked", "the page's document could not be read")),
    ):
        page.markers = 1
        agent_function.check, agent_function.second_look = check, second_look
        agent_function.challenge_leaves = marker_leaves
        result = await handler({})
        assert result.status == "error"
        assert [fact for fact in facts if fact not in result.content] == []
        assert ("often passes on its own" in result.content) is not marker_leaves
        assert "found none" not in result.content
    # A Turnstile that passed without a click does not speak for a captcha frame that could not be measured.
    unmeasured = SimpleNamespace(
        url="https://client-api.arkoselabs.com/fc/gc/", parent_frame=page.main_frame, is_detached=lambda: False
    )
    page.markers, page.frames = 1, [unmeasured]
    agent_function.check = SolverExtensionCheck(
        found=True,
        solved=True,
        label="Cloudflare",
        passed_by_itself=True,
        turnstiles=(TurnstileState("cf-chl-widget-0", passed=True),),
    )
    result = await handler({})
    assert result.status == "error"
    for fact in (
        "has passed without a click",
        "cf-chl-widget-0 passed",
        "possibly a captcha frame that could not be measured",
        "1 frame whose address names a captcha vendor",
    ):
        assert fact in result.content
    page.frames = []
    agent_function.second_look, agent_function.challenge_leaves = _CHECK_GONE, False
    # A check with nothing on screen is no failed solve, at most twice per task; after that it spends the cap.
    no_target_content = None
    for call in range(no_target_reports + captcha_tools._MAX_SOLVE_ATTEMPTS):
        agent_function.check = SolverExtensionCheck(
            found=True, solved=False, label="Cloudflare", target_on_screen=target_on_screen
        )
        with capture_logs() as logs:
            result = await handler({})
        assert result.status == "error"
        [line] = [e for e in logs if e["event"] == "taskv3 captcha solve outcome"]
        assert line["failed_solves_before"] == max(0, call - no_target_reports)
        if no_target_reports:
            # Past the allowance the call spends the cap but tells the agent exactly what a free no-target call did.
            assert line["solve_attempts"] == "extension:no_target"
            assert "often passes on its own" not in result.content
            no_target_content = no_target_content or result.content
            assert result.content == no_target_content
        else:
            assert line["solve_attempts"] == "extension:not_solved"
        if call == no_target_reports:
            # A challenge that has left is no solve and no failed try, so the count of failures goes on from here. The
            # page behind it can have a captcha of its own.
            for landed_on, did, seen in (
                (None, "clicked nothing", "HTTP status 403"),
                (
                    LandedPage("https://app.example/denied", None, after_click=True, unread=True),
                    "clicked a checkbox",
                    "could not check the new page",
                ),
                (
                    LandedPage("https://app.example/denied", 403, after_click=True, same_page=True),
                    "clicked a checkbox",
                    "the page did not change: it is still https://app.example/denied, HTTP status 403",
                ),
            ):
                page.markers = 1
                agent_function.challenge_leaves = landed_on is not None
                agent_function.check = replace(_CHECK_UNREAD, landed_on=landed_on)
                result = await handler({})
                assert (result.status, result.ok_class) == ("ok", "check_incomplete")
                for fact in (did, "https://app.example/denied", seen):
                    assert fact in result.content
                assert "the challenge is gone" not in result.content
                assert "often passes on its own" not in result.content
            assert "'captcha' 304x78 px" in result.content
            page.markers, page.frames = 1, []
    assert agent_function.events == ["enter", "exit"] * (3 * captcha_tools._MAX_SOLVE_ATTEMPTS + 6 + no_target_reports)

    events_at_cap = list(agent_function.events)
    result = await handler({})
    if arm == "treatment":
        assert result.content == no_target_content
        assert agent_function.events == [*events_at_cap, "enter", "exit"]
    else:
        assert result.status == "ok"  # steer-away, not another solver run
        assert agent_function.events == events_at_cap  # no further enter/exit


@pytest.mark.asyncio
async def test_page_unavailable_never_enters_lifecycle_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    # A missing page fast-fails before the ladder, so the vendor lifecycle is never armed.
    agent_function = ScopeRecordingAgentFunction(record_arms=False)
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    tools, _ = captcha_tools.build_captcha_tools(_task(), _provider(None), organization_id="o_1")

    result = await tools[0].handler({})
    assert result.status == "error"
    assert agent_function.events == []


@pytest.mark.asyncio
async def test_without_image_selector_the_ocr_seam_is_never_touched(monkeypatch: pytest.MonkeyPatch) -> None:
    ocr = OcrRecordingAgentFunction("unused")
    monkeypatch.setattr(app, "AGENT_FUNCTION", ocr)
    ladder = AsyncMock(return_value=_ABSENT)
    monkeypatch.setattr(captcha_tools, "solve_challenge", ladder)
    tools, _ = captcha_tools.build_captcha_tools(_task(), _provider(object()), organization_id="o_1")

    for args in ({}, {"image_selector": ""}, {"image_selector": "   "}):
        result = await tools[0].handler(args)
        assert (result.status, result.ok_class) == ("ok", "absent")
    assert ladder.await_count == 3
    assert ocr.images == []


@pytest.mark.asyncio
async def test_without_an_ocr_solver_the_argument_is_neither_offered_nor_honoured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # OSS has no solver: advertising the argument would send the model to a read that always fails and spends
    # the failure cap the widget ladder shares.
    monkeypatch.setattr(app, "AGENT_FUNCTION", AgentFunction())
    ladder = AsyncMock(return_value=_ABSENT)
    monkeypatch.setattr(captcha_tools, "solve_challenge", ladder)
    tools, guidance = captcha_tools.build_captcha_tools(_task(), _provider(object()), organization_id="o_1")

    assert tools[0].to_openai_tool()["function"]["parameters"]["properties"] == {}
    assert "image_selector" not in guidance + tools[0].description
    result = await tools[0].handler({"image_selector": "#cap"})
    assert "image_selector" not in result.content
    assert ladder.await_count == 1


class _FramesOnlyPage:
    """A page whose only readable attribute is `frames`: any other access is a page read the tool did not make
    before, and fails the test."""

    def __init__(self, main_url: str, child_urls: list[str]) -> None:
        main = SimpleNamespace(url=main_url, parent_frame=None)
        self.frames = [main, *(SimpleNamespace(url=url, parent_frame=main) for url in child_urls)]

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"solve_captcha read page.{name}")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "error_class"),
    [
        (ChallengeOutcome(ChallengeStatus.UNSOLVED, "hcaptcha", page_state="challenged"), "challenge_not_attempted"),
        (ChallengeOutcome(ChallengeStatus.UNSOLVED, "hcaptcha", "extension", "challenged"), "challenge_unsolved"),
        (ChallengeOutcome(ChallengeStatus.UNSOLVED), "challenge_unsolved"),
        (ChallengeOutcome(ChallengeStatus.UNSUPPORTED, "arkose", page_state="challenged"), "challenge_unsupported"),
    ],
)
async def test_an_unsolved_solve_names_its_class_logs_the_receipt_and_reports_what_it_did(
    monkeypatch: pytest.MonkeyPatch, outcome: ChallengeOutcome, error_class: str
) -> None:
    # The model reads the solve's own facts, and the receipt joins the tool-call record through tool_call_seq.
    monkeypatch.setattr(captcha_tools, "solve_challenge", AsyncMock(return_value=outcome))
    monkeypatch.setattr(captcha_tools, "current_tool_call_seq", lambda: 7)
    page = _FramesOnlyPage("https://app.example/login", ["https://challenge.example/captcha/frame"])
    tools, _ = captcha_tools.build_captcha_tools(_task(), _provider(page), organization_id="o_1")

    with capture_logs() as logs:
        result = await tools[0].handler({})

    assert (result.status, result.error_class) == ("error", error_class)
    assert result.content == outcome.facts("solve_captcha")
    assert "is present" not in result.content and "report the captcha as blocking" not in result.content
    [line] = [e for e in logs if e["event"] == "taskv3 captcha solve outcome"]
    assert {key.removeprefix("solve_"): line[key] for key in line if key.startswith("solve_")} == outcome.receipt()
    assert (line["vendor_frame_present"], line["tool_call_seq"]) == (True, 7)


@pytest.mark.asyncio
async def test_a_solved_outcome_line_carries_classes_only_and_no_vendor_frame() -> None:
    # The line carries the arm and booleans, never a URL it read: frame URLs can hold a solved token. The main
    # frame's own "captcha" path is not a vendor frame, as the solver reads only child frames.
    token = "03AFcWeA_planted_solved_token"
    solved = ChallengeOutcome(ChallengeStatus.SOLVED, arm="token")
    page = _FramesOnlyPage("https://app.example/captcha-verify", [f"https://app.example/embed?state={token}"])
    tools, _ = captcha_tools.build_captcha_tools(_task(), _provider(page), organization_id="o_1")

    with capture_logs() as logs, pytest.MonkeyPatch.context() as mp:
        mp.setattr(captcha_tools, "solve_challenge", AsyncMock(return_value=solved))
        result = await tools[0].handler({})

    assert (result.status, result.ok_class) == ("ok", "solved")
    [line] = [e for e in logs if e["event"] == "taskv3 captcha solve outcome"]
    assert (line["solve_status"], line["solve_arm"], line["vendor_frame_present"]) == ("solved", "token", False)
    assert token not in repr(logs)

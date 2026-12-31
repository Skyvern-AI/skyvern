from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from agents.stream_events import RunItemStreamEvent
from playwright.async_api import Page, async_playwright

from skyvern.forge import app
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.sdk.ember.runtime import (
    AgentContext,
    EmberBrowserSessionUnavailable,
)
from skyvern.forge.sdk.ember.streaming_adapter import stream_to_sse
from skyvern.forge.sdk.ember.tools import _shared, page_challenge
from skyvern.forge.sdk.schemas.ember import EmberStreamMessageType
from skyvern.webeye.utils.captcha_solver import MAX_IMAGE_CAPTCHA_READS, ChallengeOutcome, ChallengeStatus
from tests.unit.conftest import OcrRecordingAgentFunction
from tests.unit.ember_test_helpers import (
    FakeEmberStream,
    make_ember_ctx,
    skip_no_browser,
    tool_called_event,
    tool_output_event,
)
from tests.unit.test_ember_hooks import _ListenerPage
from tests.unit.test_ember_runtime import _FakeBrowserContext, _make_ctx

_SOLVED = ChallengeOutcome(ChallengeStatus.SOLVED, "perimeterx", "vendor_handler", "clear")
_ABSENT = ChallengeOutcome(ChallengeStatus.ABSENT, page_state="clear")
_INCOMPLETE = ChallengeOutcome(ChallengeStatus.ABSENT, page_state="clear", unread=("presence_probe",))
_UNSUPPORTED = ChallengeOutcome(ChallengeStatus.UNSUPPORTED, "arkoselabs", None, "challenged")
_PX_UNSUPPORTED = ChallengeOutcome(ChallengeStatus.UNSUPPORTED, "perimeterx", "vendor_handler", "challenged")
_UNSOLVED = ChallengeOutcome(ChallengeStatus.UNSOLVED, "datadome", "vendor_handler", "challenged")
_OUT_OF_TIME = ChallengeOutcome(ChallengeStatus.UNSOLVED, unread=("ladder",))
_UNTRIED_FRESH_BROWSER = "start_fresh_browser: a new browser session with no cookies, storage or challenge history"


class _Page(_ListenerPage):
    def __init__(self, child_frame_urls: list[str] | None = None) -> None:
        super().__init__(child_frame_urls)
        self.url = "https://records.example.test/search"
        self.context = _FakeBrowserContext()
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed


def _chat(
    monkeypatch: pytest.MonkeyPatch,
    page: _Page | Page,
    ladder: AsyncMock,
    *,
    available: bool = True,
    agent_function: AgentFunction | None = None,
) -> AgentContext:
    @asynccontextmanager
    async def _admitted(_ctx: AgentContext) -> AsyncIterator[None]:
        yield

    if agent_function is None:
        stub = MagicMock()
        stub.captcha_solving_available = AsyncMock(return_value=available)
        monkeypatch.setattr(page_challenge, "app", MagicMock(AGENT_FUNCTION=stub))
    else:
        monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    monkeypatch.setattr(_shared, "mcp_browser_context", _admitted)
    monkeypatch.setattr(_shared, "live_working_page", AsyncMock(return_value=page))
    monkeypatch.setattr(page_challenge, "solve_challenge", ladder)
    ctx = _make_ctx()
    ctx.browser_session_id = "pbs_chat"
    return ctx


async def _events(*events: RunItemStreamEvent) -> AsyncIterator[RunItemStreamEvent]:
    for event in events:
        yield event


async def _hang(*_args: object, **_kwargs: object) -> bool:
    await asyncio.Event().wait()
    return True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ladder", "available", "expected"),
    [
        (AsyncMock(return_value=_SOLVED), True, {"outcome": "solved", "challenge": _SOLVED.receipt()}),
        (AsyncMock(return_value=_ABSENT), True, {"outcome": "none", "challenge": _ABSENT.receipt()}),
        (
            AsyncMock(return_value=_INCOMPLETE),
            True,
            {
                "outcome": "check_incomplete",
                "detail": _INCOMPLETE.facts("The challenge solver"),
                "challenge": _INCOMPLETE.receipt(),
            },
        ),
        (
            AsyncMock(return_value=_UNSUPPORTED),
            True,
            {
                "outcome": "unsupported",
                "challenge": _UNSUPPORTED.receipt(),
                "untried_in_this_request": [_UNTRIED_FRESH_BROWSER],
            },
        ),
        (
            AsyncMock(return_value=_PX_UNSUPPORTED),
            True,
            {
                "outcome": "unsupported",
                "challenge": _PX_UNSUPPORTED.receipt(),
                "untried_in_this_request": [_UNTRIED_FRESH_BROWSER],
            },
        ),
        (
            AsyncMock(return_value=_UNSOLVED),
            True,
            {
                "outcome": "unsolved",
                "challenge": _UNSOLVED.receipt(),
                "unsolved_challenges_in_this_browser_session": 1,
                "untried_in_this_request": [_UNTRIED_FRESH_BROWSER],
            },
        ),
        (AsyncMock(return_value=_OUT_OF_TIME), True, {"outcome": "unsolved", "challenge": _OUT_OF_TIME.receipt()}),
        (AsyncMock(side_effect=_hang), True, {"outcome": "unsolved", "timed_out": True}),
        (AsyncMock(side_effect=RuntimeError("boom")), True, {"outcome": "unsolved", "solver_failed": True}),
        (AsyncMock(return_value=_SOLVED), False, {"outcome": "unavailable"}),
    ],
    ids=[
        "solved",
        "none",
        "check_incomplete",
        "unsupported",
        "px_unsupported",
        "unsolved",
        "ladder_out_of_time",
        "timed_out",
        "solver_failed",
        "unavailable",
    ],
)
async def test_each_ladder_result_is_reported_as_its_own_outcome(
    monkeypatch: pytest.MonkeyPatch,
    ladder: AsyncMock,
    available: bool,
    expected: dict[str, Any],
) -> None:
    monkeypatch.setattr(page_challenge, "SOLVE_CEILING_SECONDS", 0.05)
    ctx = _chat(monkeypatch, _Page(), ladder, available=available)

    result = await page_challenge.solve_page_challenge(ctx)

    assert {key: result.get(key) for key in expected} == expected
    assert result["ok"] is True
    assert ladder.await_count == (1 if available else 0)

    stream = FakeEmberStream()
    stream_ctx = make_ember_ctx()
    events = MagicMock()
    events.stream_events = lambda: _events(
        tool_called_event("solve-1", page_challenge.SOLVE_TOOL_NAME), tool_output_event("solve-1", result)
    )
    await stream_to_sse(events, stream, stream_ctx)
    sent = stream.sent[-1]
    row = stream_ctx.narrator_state.design_activity[-1]
    assert (sent.type, sent.tool_call_id) == (EmberStreamMessageType.TOOL_RESULT, "solve-1")
    assert (row["id"], row["text"], row["success"], row["timestamp"]) == (
        "tr-solve-1",
        sent.summary,
        sent.success,
        sent.timestamp.isoformat(),
    )
    assert sent.success is (result["outcome"] not in ("unsolved", "unsupported"))
    assert sent.detail == (None if sent.success else sent.summary)
    assert ("Timed out" in sent.summary) is (ladder.return_value is _OUT_OF_TIME or "timed_out" in expected)
    assert "boom" not in f"{sent.model_dump_json()}{row}"


@pytest.mark.asyncio
async def test_a_browser_lost_during_the_solve_is_reported_as_session_loss_not_unsolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    page = _Page()
    page.closed = True
    ctx = _chat(monkeypatch, page, AsyncMock(return_value=_UNSOLVED))
    disposition = AsyncMock(return_value="reestablished")
    monkeypatch.setattr(_shared, "_browser_session_error_disposition", disposition)

    result = await page_challenge.solve_page_challenge(ctx)

    lost = disposition.await_args.args[1]
    assert isinstance(lost, EmberBrowserSessionUnavailable) and lost.session_id == "pbs_chat"
    assert result["data"]["browser_session_continuity"]["disposition"] == "reestablished"
    assert "outcome" not in result
    assert ctx.unsolved_page_challenges_by_session_id == {}


@pytest.mark.asyncio
async def test_unsolved_attempts_are_counted_per_browser_and_a_new_browser_starts_over(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ladder = AsyncMock(return_value=_UNSOLVED)
    ctx = _chat(monkeypatch, _Page(), ladder)

    for attempt in (1, 2):
        result = await page_challenge.solve_page_challenge(ctx)
        assert result["unsolved_challenges_in_this_browser_session"] == attempt
        assert result["untried_in_this_request"] == [_UNTRIED_FRESH_BROWSER]
    ctx.browser_session_replacements["pbs_chat"] = "pbs_fresh"
    ctx.browser_session_id = "pbs_fresh"
    after_replacement = await page_challenge.solve_page_challenge(ctx)

    assert after_replacement["outcome"] == "unsolved"
    assert after_replacement["unsolved_challenges_in_this_browser_session"] == 1
    assert after_replacement["fresh_browser_tried_for_this_request"] is True
    assert "untried_in_this_request" not in after_replacement
    assert ladder.await_count == 3


_IMAGE_FORM = '<svg id="captcha" width="120" height="40"><text x="10" y="28">K7QPX</text></svg><input id="answer">'


@skip_no_browser
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ocr_text", "enabled", "reads_before", "expected", "typed", "reads"),
    [
        ("K7QPX", True, 0, {"outcome": "typed"}, "K7QPX", 1),
        (None, True, 0, {"outcome": "unsolved"}, "", 1),
        ("K7QPX", False, 0, {"outcome": "unavailable"}, "", 0),
        ("K7QPX", True, MAX_IMAGE_CAPTCHA_READS, {"outcome": "unsolved", "read_limit_reached": True}, "", 0),
    ],
    ids=["typed", "unreadable", "ocr_off", "read_limit"],
)
async def test_the_image_form_types_what_the_saved_block_ocr_reads_into_the_named_field(
    monkeypatch: pytest.MonkeyPatch,
    ocr_text: str | None,
    enabled: bool,
    reads_before: int,
    expected: dict[str, Any],
    typed: str,
    reads: int,
) -> None:
    agent_function = OcrRecordingAgentFunction(ocr_text, enabled=enabled)
    ladder = AsyncMock()
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            page = await browser.new_page()
            await page.set_content(_IMAGE_FORM)
            ctx = _chat(monkeypatch, page, ladder, agent_function=agent_function)
            ctx.image_captcha_reads = reads_before

            result = await page_challenge.solve_page_challenge(ctx, image="#captcha", input="#answer")

            assert await page.locator("#answer").input_value() == typed
        finally:
            await browser.close()

    assert {key: result.get(key) for key in expected} == expected
    assert len(agent_function.images) == reads
    assert "untried_in_this_request" not in result
    ladder.assert_not_awaited()

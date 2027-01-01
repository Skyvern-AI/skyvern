import base64
import io
import json
import math
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any, Literal

import httpx2
import pytest
from anthropic import AsyncAnthropic
from PIL import Image

from skyvern.forge.computer_use_agent import (
    BEDROCK_LIMITS,
    CLAUDE_API_LIMITS,
    MAX_EDGE,
    MAX_SCROLL_AMOUNT,
    Ending,
    RequestSize,
    RouteLimits,
    ToolCall,
    ToolsetOnSurface,
    run_agent_loop,
    task_text,
    typed_value_for,
)
from skyvern.webeye.computer_surface import MAX_KEY_REPEAT, ComputerSurfaceError, ForegroundWindow
from tests.unit.conftest import CARD_SECRET_RUN_ID

CARD_NUMBER = "4111111111111111"


class RecordingSurface:
    """A screen of one size that keeps every input it was sent, and refuses the members it is told to."""

    def __init__(
        self,
        size: tuple[int, int],
        refusals: dict[str, ComputerSurfaceError],
        window: ForegroundWindow | None = None,
    ) -> None:
        frame = io.BytesIO()
        Image.new("RGB", size, "white").save(frame, format="PNG")
        self.png, self.size, self.refusals, self.window = frame.getvalue(), size, refusals, window
        self.sent: list[tuple[Any, ...]] = []
        self.frames = 0

    async def get_frame(self) -> SimpleNamespace:
        self.frames += 1
        return SimpleNamespace(screenshots=[self.png], window_dimension={"width": self.size[0], "height": self.size[1]})

    async def send(self, member: str, *args: Any) -> None:
        if refusal := self.refusals.get(member):
            raise refusal
        self.sent.append((member, *args))

    async def click(self, x: int, y: int, button: str, repeat: int, held_keys: list[str] | None = None) -> None:
        await self.send("click", x, y, button, repeat, *([held_keys] if held_keys else []))

    async def type_text(self, text: str) -> None:
        await self.send("type_text", text)

    async def key(self, keys: list[str], hold: bool = False, duration: float = 0, repeat: int = 1) -> None:
        await self.send("key", keys, repeat)

    async def operating_system(self) -> str | None:
        return None

    def foreground_window(self) -> ForegroundWindow | None:
        return self.window

    async def scroll(self, x: int | None, y: int | None, scroll_x: int, scroll_y: int) -> None:
        await self.send("scroll", x, y, scroll_x, scroll_y)

    async def drag(self, start_x: int | None, start_y: int | None, path: list[tuple[int, int]]) -> None:
        await self.send("drag", start_x, start_y, path)

    async def wait(self, seconds: float) -> None:
        await self.send("wait", seconds)

    async def move(self, x: int, y: int) -> None:
        await self.send("move", x, y)

    async def left_mouse(self, x: int | None, y: int | None, direction: str) -> None:
        await self.send("left_mouse", x, y, direction)


class TurnRecords:
    def __init__(self) -> None:
        self.turns: list[list[tuple[str, bool]]] = []
        self.requests: list[dict[str, Any]] = []

    async def frame(self, png: bytes) -> str | None:
        return None

    async def reply(self, request: dict[str, Any], message: Any) -> None:
        self.requests.append(request)

    def summarized(self, before: RequestSize, after: RequestSize) -> None:
        return None

    async def close_turn(self, calls: list[ToolCall]) -> None:
        self.turns.append([(call.member, call.succeeded) for call in calls])

    async def open_turn(self) -> None:
        return None


def act(member: str, **input: Any) -> dict[str, Any]:
    return {"type": "tool_use", "name": member, "toolset_name": "computer", "input": input}


def end(member: str, **input: str) -> dict[str, Any]:
    return {"type": "tool_use", "name": member, "input": input}


@dataclass
class Case:
    replies: list[tuple[list[dict[str, Any]], str]]
    ending: Ending
    requests: int
    turns: list[list[tuple[str, bool]]]
    sent: list[tuple[Any, ...]] = field(default_factory=list)
    last_errors: list[bool] | None = None
    last_framed: list[bool] | None = None
    frames: int | None = None
    max_steps: int = 5
    frame: tuple[int, int] = (1280, 720)
    refusals: dict[str, ComputerSurfaceError] = field(default_factory=dict)
    cancel_after_turns: int | None = None
    # The provider's answer to the request after the scripted replies: its status and error type, or (0, "timeout")
    # for no answer; and what the ending's reason must name.
    provider_error: tuple[int, str] | None = None
    names: str | None = None
    # Each refusal the model is sent must name the limit it hit, or how many characters arrived, so it can retry.
    numbers_told: list[int] = field(default_factory=list)
    route: RouteLimits = CLAUDE_API_LIMITS
    effort: Literal["low", "medium", "high", "xhigh", "max"] | None = None
    window: ForegroundWindow | None = None


CASES = [
    pytest.param(
        Case(
            replies=[([act("left_click", coordinate=[10, 20]), end("finish", answer="42")], "tool_use")],
            ending=Ending("completed", answer="42"),
            requests=1,
            turns=[[("left_click", True), ("finish", True)]],
            sent=[("click", 10, 20, "left", 1)],
        ),
        id="finish-completes-with-the-answer",
    ),
    pytest.param(
        Case(
            replies=[([end("fail", reason="no such field")], "tool_use")],
            ending=Ending("terminated", reason="no such field"),
            requests=1,
            turns=[[("fail", True)]],
        ),
        id="fail-terminates-with-the-reason",
    ),
    pytest.param(
        Case(
            replies=[([{"type": "text", "text": "All done."}], "end_turn")],
            ending=Ending("failed"),
            requests=1,
            turns=[[]],
        ),
        id="no-finish-or-fail-is-a-failure",
    ),
    pytest.param(
        Case(
            replies=[([act("screenshot")], "tool_use"), ([act("screenshot")], "tool_use")],
            ending=Ending("failed"),
            requests=2,
            turns=[[("screenshot", True)], [("screenshot", True)]],
            max_steps=2,
            effort="high",
        ),
        id="step-cap-fails-without-another-request",
    ),
    pytest.param(
        Case(
            replies=[
                ([act("left_click", coordinate=[1, 1]), end("finish", answer="done")], "tool_use"),
                ([end("fail", reason="the screen kept changing")], "tool_use"),
            ],
            ending=Ending("terminated", reason="the screen kept changing"),
            requests=2,
            turns=[[("left_click", False), ("finish", False)], [("fail", True)]],
            last_errors=[True, True],
            last_framed=[False, False],
            refusals={"click": ComputerSurfaceError("input_blocked")},
        ),
        id="finish-after-a-refused-action-is-not-recorded",
    ),
    pytest.param(
        Case(
            replies=[([end("finish", answer=""), act("left_click", coordinate=[1, 1])], "tool_use")],
            ending=Ending("completed", answer=""),
            requests=1,
            turns=[[("finish", True)]],
        ),
        id="nothing-reaches-the-screen-after-finish",
    ),
    pytest.param(
        Case(
            replies=[
                ([act("left_click", coordinate=[1, 1])], "tool_use"),
                ([end("fail", reason="never asked")], "tool_use"),
            ],
            ending=Ending("failed", reason="The machine disconnected, so the run stopped."),
            requests=1,
            turns=[[("left_click", False)]],
            refusals={
                "click": ComputerSurfaceError(
                    "fenced", stops_run=True, reason="The machine disconnected, so the run stopped."
                )
            },
        ),
        id="a-stopping-refusal-ends-the-run",
    ),
    pytest.param(
        Case(
            replies=[([act("screenshot")], "tool_use"), ([end("finish", answer="late")], "tool_use")],
            ending=Ending("canceled"),
            requests=1,
            turns=[[("screenshot", True)]],
            cancel_after_turns=1,
        ),
        id="cancel-stops-before-the-next-request",
    ),
    pytest.param(
        Case(
            replies=[
                ([act("type", text="Springfield"), act("type", text="<card_number>")], "tool_use"),
                ([end("finish", answer="")], "tool_use"),
            ],
            ending=Ending("completed", answer=""),
            requests=2,
            turns=[[("type", True), ("type", False)], [("finish", True)]],
            sent=[("type_text", "Springfield")],
            last_errors=[False, True],
            last_framed=[False, False],
        ),
        id="a-secret-is-never-typed-on-an-unmaskable-screen",
    ),
    pytest.param(
        Case(
            replies=[([act("type", text="a passphrase")], "tool_use"), ([end("finish", answer="")], "tool_use")],
            ending=Ending("completed", answer=""),
            requests=2,
            turns=[[("type", False)], [("finish", True)]],
            refusals={"type_text": ComputerSurfaceError("password_incomplete", facts={"arrived": 11, "typed": 12})},
            numbers_told=[11],
        ),
        id="a-password-that-arrived-in-part-is-told-with-the-number",
    ),
    pytest.param(
        Case(
            replies=[([act("left_click", coordinate=[100, 200]), end("finish", answer="")], "tool_use")],
            ending=Ending("completed", answer=""),
            requests=1,
            turns=[[("left_click", True), ("finish", True)]],
            sent=[("click", 201, 401, "left", 1)],
            frame=(5152, 2898),
        ),
        id="a-large-screen-is-shrunk-and-clicks-map-back",
    ),
    pytest.param(
        Case(
            replies=[([act("left_click", coordinate=[100, 200]), end("finish", answer="")], "tool_use")],
            ending=Ending("completed", answer=""),
            requests=1,
            turns=[[("left_click", True), ("finish", True)]],
            sent=[("click", 128, 256, "left", 1)],
            frame=(2560, 1440),
            route=BEDROCK_LIMITS,
        ),
        id="bedrock-frames-fit-the-many-image-limit-from-the-first",
    ),
    pytest.param(
        Case(
            replies=[
                ([act("left_click", coordinate=[10, 20])], "tool_use"),
                ([{"type": "compaction", "content": "The invoice is open.", "signature": "signed"}], "compaction"),
                ([end("finish", answer="paid")], "tool_use"),
            ],
            ending=Ending("completed", answer="paid"),
            requests=3,
            turns=[[("left_click", True)], [("finish", True)]],
            sent=[("click", 10, 20, "left", 1)],
            last_framed=[True],
            route=RouteLimits("the test route", CLAUDE_API_LIMITS.request_bytes, 1, MAX_EDGE),
        ),
        id="a-run-over-the-routes-limit-goes-on-from-a-summary",
    ),
    pytest.param(
        Case(
            replies=[
                ([act("left_click", coordinate=[10, 20])], "tool_use"),
                ([{"type": "compaction", "content": "The invoice is open.", "signature": "signed"}], "compaction"),
                ([end("finish", answer="paid")], "tool_use"),
            ],
            ending=Ending("canceled"),
            requests=2,
            turns=[[("left_click", True)]],
            sent=[("click", 10, 20, "left", 1)],
            cancel_after_turns=2,
            route=RouteLimits("the test route", CLAUDE_API_LIMITS.request_bytes, 1, MAX_EDGE),
        ),
        id="a-run-canceled-during-its-summary-takes-no-further-turn",
    ),
    pytest.param(
        Case(
            replies=[([act("screenshot")], "tool_use"), ([end("finish", answer="no summary")], "tool_use")],
            ending=Ending("failed"),
            requests=2,
            turns=[[("screenshot", True)]],
            route=RouteLimits("the test route", CLAUDE_API_LIMITS.request_bytes, 1, MAX_EDGE),
            names="hold 2 images, over the test route's limit of 1 images",
        ),
        id="a-request-over-the-routes-image-limit-is-not-sent",
    ),
    pytest.param(
        Case(
            replies=[([end("finish", answer="")], "tool_use")],
            ending=Ending("failed"),
            requests=0,
            turns=[],
            route=RouteLimits("the test route", 1000, CLAUDE_API_LIMITS.images, MAX_EDGE),
            names="over the test route's limit of 1000 bytes",
        ),
        id="a-request-over-the-routes-size-limit-is-not-sent",
    ),
    pytest.param(
        Case(
            replies=[([act("screenshot")], "tool_use")],
            ending=Ending("failed"),
            requests=2,
            turns=[[("screenshot", True)]],
            provider_error=(413, "request_too_large"),
        ),
        id="a-refused-request-names-the-status-and-its-size",
    ),
    *[
        pytest.param(
            Case(
                replies=[([act("screenshot")], "tool_use")],
                ending=Ending("failed"),
                requests=2,
                turns=[[("screenshot", True)]],
                provider_error=(status, kind),
                names=names,
            ),
            id=f"a-provider-{kind}-ends-the-run-in-the-providers-terms",
        )
        for status, kind, names in [
            (429, "rate_limit_error", "rate-limited the request (429 rate_limit_error)"),
            (529, "overloaded_error", "was overloaded (529 overloaded_error)"),
            (400, "invalid_request_error", "refused the request (400 invalid_request_error)"),
            (0, "timeout", "did not answer in time"),
        ]
    ],
    pytest.param(
        Case(
            replies=[
                (
                    [
                        act("left_click", coordinate=[10, 20]),
                        act("key", text="Return"),
                        act("wait", duration=2),
                        act("screenshot"),
                    ],
                    "tool_use",
                ),
                ([end("fail", reason="the notice was gone")], "tool_use"),
            ],
            ending=Ending("terminated", reason="the notice was gone"),
            requests=2,
            turns=[[("left_click", True), ("key", True), ("wait", True), ("screenshot", True)], [("fail", True)]],
            sent=[("click", 10, 20, "left", 1), ("key", ["Return"], 1), ("wait", 2)],
            last_framed=[False, True, False, True],
        ),
        id="the-last-input-of-a-turn-comes-back-with-the-screen",
    ),
    pytest.param(
        Case(
            replies=[([act("left_click", coordinate=[10, 20]), end("finish", answer="saved")], "tool_use")],
            ending=Ending("completed", answer="saved"),
            requests=1,
            turns=[[("left_click", True), ("finish", True)]],
            sent=[("click", 10, 20, "left", 1)],
            frames=1,
        ),
        id="no-frame-after-an-input-the-same-turn-finishes-on",
    ),
    pytest.param(
        Case(
            replies=[
                ([act("key", text="Down", repeat=MAX_KEY_REPEAT + 1)], "tool_use"),
                ([act("scroll", scroll_direction="down", scroll_amount=MAX_SCROLL_AMOUNT + 1)], "tool_use"),
                ([act("key", text="Down", repeat=MAX_KEY_REPEAT), end("finish", answer="")], "tool_use"),
            ],
            ending=Ending("completed", answer=""),
            requests=3,
            turns=[[("key", False)], [("scroll", False)], [("key", True), ("finish", True)]],
            sent=[("key", ["Down"], MAX_KEY_REPEAT)],
            numbers_told=[MAX_KEY_REPEAT, MAX_SCROLL_AMOUNT],
        ),
        id="input-over-a-limit-is-refused-with-the-limit",
    ),
    pytest.param(
        Case(
            replies=[
                ([act("screenshot")], "tool_use"),
                ([act("left_click", coordinate=[10, 20])], "tool_use"),
                ([end("finish", answer="done")], "tool_use"),
            ],
            ending=Ending("completed", answer="done"),
            requests=3,
            turns=[[("screenshot", True)], [("left_click", True)], [("finish", True)]],
            sent=[("click", 10, 20, "left", 1)],
            window=ForegroundWindow("chromium", "Records - session expired"),
        ),
        id="every-screenshot-names-the-program-that-has-focus",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("case", CASES)
async def test_computer_use_agent_loop_ends_runs_as_the_model_and_screen_did(
    card_secret_run: dict[str, str], case: Case
) -> None:
    # A wrong ending here is a run that reads completed when the model never finished, or input sent after the run
    # ended or the screen stopped it; the secret case is a card number typed onto a screen that cannot mask it. Only a
    # turn's last input that went through comes back with the screen, so a short-lived notice is not missed. A run over
    # its route's limit goes on without sending an input twice or losing the task's own words.
    script = json.loads(json.dumps(case.replies).replace("<card_number>", card_secret_run["card_number"]))
    requests: list[dict[str, Any]] = []
    sizes: list[int] = []

    def reply(request: httpx2.Request) -> httpx2.Response:
        requests.append(json.loads(request.content))
        sizes.append(len(request.content))
        if case.provider_error and len(requests) > len(script):
            status, kind = case.provider_error
            if not status:
                raise httpx2.ReadTimeout("no answer", request=request)
            error = {"type": kind, "message": "arn:aws:iam::000000000000:role/provider-detail"}
            return httpx2.Response(status, json={"type": "error", "error": error})
        content, stop_reason = script[len(requests) - 1]
        blocks = [{**block, "id": f"toolu_{len(requests)}_{i}"} for i, block in enumerate(content)]
        message = {"id": f"msg_{len(requests)}", "type": "message", "role": "assistant", "model": "claude-test"}
        usage = {"input_tokens": 1, "output_tokens": 1}
        return httpx2.Response(200, json={**message, "content": blocks, "stop_reason": stop_reason, "usage": usage})

    task: Any = SimpleNamespace(
        workflow_run_id=CARD_SECRET_RUN_ID,
        navigation_goal="Pay the open invoice with the card.",
        navigation_payload={"card_number": CARD_NUMBER, "note": f"Card {CARD_NUMBER} is the company card."},
        complete_criterion=None,
        terminate_criterion=None,
    )
    surface, records = RecordingSurface(case.frame, case.refusals, case.window), TurnRecords()
    checks = 0

    async def should_stop() -> Ending | None:
        nonlocal checks
        checks += 1
        canceled = case.cancel_after_turns is not None and checks > case.cancel_after_turns
        return Ending("canceled", "The run was canceled.") if canceled else None

    client = AsyncAnthropic(
        api_key="scripted", max_retries=0, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(reply))
    )
    ending = await run_agent_loop(
        client=client,
        model="claude-test",
        task_text=task_text(task),
        desk=ToolsetOnSurface(surface, records, typed_value_for(task), case.route),
        max_steps=case.max_steps,
        should_stop=should_stop,
        effort=case.effort,
    )

    assert (ending.status, ending.answer) == (case.ending.status, case.ending.answer), ending.reason
    if case.ending.reason is not None:
        assert ending.reason == case.ending.reason
    names = case.names or (" ".join(map(str, case.provider_error)) if case.provider_error else None)
    if names:
        assert ending.reason is not None and names in ending.reason
    if case.provider_error:
        assert ending.reason is not None and "arn:aws" not in ending.reason
        assert ending.request == RequestSize(sizes[-1], len(image_blocks(requests[-1]["messages"])))
    assert len(requests) == case.requests
    assert records.turns == case.turns
    assert surface.sent == case.sent
    if case.last_errors is not None:
        results = [block for block in requests[-1]["messages"][-1]["content"] if block["type"] == "tool_result"]
        assert [bool(block.get("is_error")) for block in results] == case.last_errors
    if case.last_framed is not None:
        results = [block for block in requests[-1]["messages"][-1]["content"] if block["type"] == "tool_result"]
        assert [bool(image_blocks(block.get("content"))) for block in results] == case.last_framed
    if case.frames is not None:
        assert surface.frames == case.frames
    # A web page can call itself any app in its title; only the machine can say which program keyboard input reaches.
    if case.window:
        screens = [requests[0]["messages"][0]["content"]] + [
            block["content"]
            for block in requests[-1]["messages"][-1]["content"] + requests[1]["messages"][-1]["content"]
            if block["type"] == "tool_result"
        ]
        told = [[block["text"] for block in screen if block["type"] == "text"] for screen in screens]
        assert all(image_blocks(screen) for screen in screens)
        assert all(any('"chromium"' in text for text in texts) for texts in told), told
    if case.numbers_told:
        told = [
            json.dumps(block["content"])
            for request in requests
            for block in request["messages"][-1]["content"]
            if block["type"] == "tool_result" and block.get("is_error")
        ]
        assert len(told) == len(case.numbers_told)
        assert all(str(number) in text for number, text in zip(case.numbers_told, told))
    # Effort is sent only when set, and the stored model request says what was sent.
    sent_config = [request.get("output_config") for request in requests]
    assert sent_config == [{"effort": case.effort} if case.effort else None] * len(requests)
    assert [request.get("output_config") for request in records.requests] == sent_config[: len(records.requests)]
    sent_text = json.dumps(requests)
    assert CARD_NUMBER not in sent_text
    for (content, stop_reason), request in zip(script, requests[1:]):
        if stop_reason == "compaction":
            assert content[0].items() <= request["messages"][0]["content"][0].items()
    for request in requests:
        assert card_secret_run["card_number"] in json.dumps(request)
        assert len(image_blocks(request["messages"])) <= case.route.images
        for message in request["messages"]:
            for image in image_blocks(message["content"]):
                width, height = Image.open(io.BytesIO(base64.b64decode(image["source"]["data"]))).size
                assert (
                    max(width, height) <= case.route.max_edge and math.ceil(width / 28) * math.ceil(height / 28) <= 4784
                )


def image_blocks(content: Any) -> list[dict[str, Any]]:
    if not isinstance(content, list):
        return []
    found = []
    for block in content:
        if block.get("type") == "image":
            found.append(block)
        found.extend(image_blocks(block.get("content")))
    return found

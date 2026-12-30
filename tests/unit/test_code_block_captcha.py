from __future__ import annotations

import asyncio
import contextlib
import dataclasses
from collections.abc import Mapping
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, MagicMock
from urllib.parse import parse_qs, urlparse

import pytest
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Route
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from skyvern.forge import app
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.forge_app import ForgeApp
from skyvern.forge.sdk.workflow.context_manager import WorkflowRunContext
from skyvern.forge.sdk.workflow.models import block as block_module
from skyvern.forge.sdk.workflow.models.block import BlockResult, BlockStatus, CodeBlock, CodeBlockCaptchaError
from skyvern.forge.sdk.workflow.models.code_block_recorder import RecordingPage, page_shows_sign_in_form
from skyvern.forge.sdk.workflow.models.parameter import OutputParameter, ParameterType
from skyvern.forge.sdk.workflow.service import WorkflowService
from skyvern.schemas.self_heal import HealClassification, HealSkipReason
from skyvern.webeye.actions.action_types import ActionType
from skyvern.webeye.actions.actions import ActionStatus
from skyvern.webeye.utils import captcha_solver as captcha_solver_module
from skyvern.webeye.utils import challenge_signature
from skyvern.webeye.utils.captcha_solver import (
    MAX_IMAGE_CAPTCHA_READS,
    CaptchaChallengeUnsolvedError,
    ChallengeOutcome,
    ChallengeStatus,
    solve_challenge,
    solve_challenge_ladder,
)
from tests.unit.conftest import OcrRecordingAgentFunction, ScopeRecordingAgentFunction
from tests.unit.ember_test_helpers import (
    AUTO_RENDER_TURNSTILE_HTML,
    CHALLENGE_URL,
    FIXTURE_SITE_ORIGIN,
    challenge_browser_page,
    skip_no_browser,
)
from tests.unit.scoped_asyncio import ScopedAsyncio

CHALLENGE_SUBDOMAIN_URL = "https://edge.challenges.cloudflare.com/cdn-cgi/challenge-platform/fake"
SOLVED = ChallengeOutcome(ChallengeStatus.SOLVED, None, "extension")
ABSENT = ChallengeOutcome(ChallengeStatus.ABSENT, page_state="clear")
UNSOLVED = ChallengeOutcome(ChallengeStatus.UNSOLVED, "datadome", "vendor_handler", "challenged")
LANDED = ChallengeOutcome(
    ChallengeStatus.ABSENT,
    unread=("arm_probe",),
    landed_on=challenge_signature.LandedPage("https://app.example/denied", 403, after_click=True),
)
_EXTENSION_SOLVED = challenge_signature.SolverExtensionCheck(found=True, solved=True)


class FakeLocator:
    def __init__(
        self,
        *,
        count: int = 0,
        checked: bool = False,
        input_values: list[str] | None = None,
        visible: bool = True,
        box: dict[str, float] | None = None,
        raises: bool = False,
        value: str = "",
        tag: str = "img",
        images: list[FakeLocator] | None = None,
    ) -> None:
        self._count = count
        self.value = value
        self.tag = tag
        self._images = images or []
        self.screenshot = AsyncMock(side_effect=self._screenshot)
        self._checked = checked
        self._visible = visible
        self._raises = raises
        self._box = box if box is not None else {"x": 10.0, "y": 10.0, "width": 300.0, "height": 80.0}
        self._input_values = list(input_values or [])
        self._input_value_calls = 0
        self.click = AsyncMock(side_effect=self._click)

    async def _click(self) -> None:
        self._checked = True

    async def _screenshot(self, **_kwargs: object) -> bytes:
        if self._raises:
            raise PlaywrightError("Element is not attached to the DOM")
        return b"captcha-png"

    async def fill(self, value: str, **_kwargs: object) -> None:
        self.value = value

    async def evaluate(self, _expression: str, **_kwargs: object) -> str:
        return self.tag

    def locator(self, _selector: str) -> FakeLocator:
        return self._images[0] if len(self._images) == 1 else FakeLocator(count=len(self._images))

    async def count(self) -> int:
        return self._count

    async def is_visible(self) -> bool:
        if self._raises:
            raise PlaywrightError("Element is not attached to the DOM")
        return self._visible

    async def bounding_box(self) -> dict[str, float]:
        return self._box

    async def is_enabled(self) -> bool:
        return True

    async def is_checked(self) -> bool:
        return self._checked

    async def get_attribute(self, name: str) -> str | None:
        assert name == "aria-checked"
        return "true" if self._checked else "false"

    async def element_handle(self) -> FakeLocator:
        return self

    def nth(self, _index: int) -> FakeLocator:
        return self

    async def input_value(self) -> str:
        if not self._input_values:
            return ""
        index = min(self._input_value_calls, len(self._input_values) - 1)
        self._input_value_calls += 1
        return self._input_values[index]

    @property
    def first(self) -> FakeLocator:
        return self


class FakeFrameElement:
    def __init__(self, *, visible: bool, src: str | None = None, box: dict[str, float] | None = None) -> None:
        self._visible = visible
        self._src = src
        self._box = box if box is not None else {"x": 0.0, "y": 100.0, "width": 300.0, "height": 65.0}
        self.get_attribute_calls: list[str] = []

    async def is_visible(self) -> bool:
        return self._visible

    async def bounding_box(self) -> dict[str, float]:
        return self._box

    async def get_attribute(self, name: str) -> str | None:
        self.get_attribute_calls.append(name)
        return self._src if name == "src" else None


class FakeFrame:
    def __init__(
        self,
        *,
        url: str,
        anchor: FakeLocator | None = None,
        parent_frame: FakePage | None = None,
        detached: bool = False,
        nested_marker: FakeLocator | None = None,
        is_hcaptcha_marker: bool = False,
        visible: bool = True,
        src: str | None = None,
        box: dict[str, float] | None = None,
    ) -> None:
        self.url = url
        self.anchor = anchor or FakeLocator(count=0)
        self.parent_frame = parent_frame
        self.detached = detached
        self.nested_marker = nested_marker or FakeLocator(count=0)
        self.is_hcaptcha_marker = is_hcaptcha_marker
        self.element = FakeFrameElement(visible=visible, src=src, box=box)

    def locator(self, selector: str) -> FakeLocator:
        if selector == "#recaptcha-anchor":
            return self.anchor
        if selector == captcha_solver_module._HCAPTCHA_MARKER_SELECTOR:
            return self.nested_marker if self.is_hcaptcha_marker else FakeLocator(count=0)
        if selector == captcha_solver_module._CAPTCHA_CHECKBOX_SELECTOR:
            return FakeLocator(count=0)
        return self.nested_marker

    def is_detached(self) -> bool:
        return self.detached

    async def frame_element(self) -> FakeFrameElement:
        return self.element


class FakePage:
    def __init__(
        self,
        *,
        checkbox: bool = False,
        recaptcha: bool = False,
        hcaptcha: bool = False,
        turnstile: bool = False,
        token_values: list[str] | None = None,
        frames: list[FakeFrame] | None = None,
        url: str = "https://app.example/login",
        elements: Mapping[str, FakeLocator] | None = None,
    ) -> None:
        self.elements = dict(elements or {})
        self.checkbox = FakeLocator(count=1 if checkbox else 0)
        self.challenge = FakeLocator(count=1 if recaptcha else 0)
        self.recaptcha_token = FakeLocator(count=1 if token_values is not None else 0, input_values=token_values)
        self.continue_button = FakeLocator(count=1 if checkbox else 0)
        self.continue_button.click = AsyncMock(side_effect=self._continue)
        self.hcaptcha_marker = FakeLocator(count=1 if hcaptcha else 0)
        self.marker = FakeLocator(count=1 if (recaptcha or hcaptcha or turnstile) else 0)
        self.frames = list(frames or [])
        self.main_frame = object()
        self.viewport_size = {"width": 1280, "height": 720}
        self.url = url
        self.evaluated: list[str] = []

    async def _continue(self) -> None:
        self.checkbox._count = 0
        self.challenge._count = 0

    def locator(self, selector: str) -> FakeLocator:
        if selector in self.elements:
            return self.elements[selector]
        if "g-recaptcha-response" in selector:
            return self.recaptcha_token
        if "checkbox" in selector:
            return self.checkbox
        if "button" in selector:
            return self.continue_button
        if selector == captcha_solver_module._HCAPTCHA_MARKER_SELECTOR:
            return self.hcaptcha_marker
        if selector == captcha_solver_module._CAPTCHA_MARKER_SELECTOR:
            return self.marker
        return self.challenge

    async def wait_for_timeout(self, _milliseconds: int) -> None:
        await asyncio.sleep(0)

    async def wait_for_load_state(self, *_args: object, **_kwargs: object) -> None:
        return None

    async def evaluate(self, expression: str, *_args: object) -> None:
        self.evaluated.append(expression)


@pytest.mark.asyncio
async def test_real_sandbox_solve_captcha_is_fast_noop_without_challenge(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=None),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)

    block = CodeBlock.model_construct(code="await solve_captcha(page)", label="captcha_noop")
    fn = block.generate_async_user_function(block.code, FakePage())

    await fn()

    assert await solve_challenge_ladder(FakePage()) is False
    agent_function.solver_extension_check.assert_not_awaited()
    agent_function.solve_recaptcha_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_sandbox_solve_captcha_clicks_unique_structural_checkbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=None),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    page = FakePage(checkbox=True)
    block = CodeBlock.model_construct(code="await solve_captcha(page)", label="captcha_checkbox")

    await block.generate_async_user_function(block.code, page)()

    page.checkbox.click.assert_awaited_once_with()
    page.continue_button.click.assert_awaited_once_with()
    assert await page.checkbox.is_checked() is True
    agent_function.solver_extension_check.assert_not_awaited()


@pytest.mark.parametrize(
    "anchor_url",
    (
        "https://www.google.com/recaptcha/api2/anchor",
        "https://www.google.com/recaptcha/enterprise/anchor",
    ),
)
@pytest.mark.asyncio
async def test_real_sandbox_solve_captcha_clicks_recaptcha_anchor_in_frame(
    monkeypatch: pytest.MonkeyPatch,
    anchor_url: str,
) -> None:
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=None),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    anchor = FakeLocator(count=1)
    parent_frame = FakePage(token_values=["", "opaque-token"])
    page = FakePage(
        recaptcha=True,
        frames=[FakeFrame(url=anchor_url, anchor=anchor, parent_frame=parent_frame)],
    )
    block = CodeBlock.model_construct(code="await solve_captcha(page)", label="captcha_anchor")

    await block.generate_async_user_function(block.code, page)()

    anchor.click.assert_awaited_once_with()
    assert await anchor.is_checked() is True
    assert parent_frame.recaptcha_token._input_value_calls == 2
    agent_function.solver_extension_check.assert_not_awaited()
    agent_function.solve_recaptcha_token.assert_not_awaited()


@pytest.mark.parametrize(
    "anchor_url",
    (
        "https://evil.example/recaptcha/api2/anchor",
        "https://attacker.storage.googleapis.com/recaptcha/api2/anchor",
    ),
)
@pytest.mark.asyncio
async def test_real_sandbox_solve_captcha_does_not_click_untrusted_anchor_host(
    monkeypatch: pytest.MonkeyPatch,
    anchor_url: str,
) -> None:
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=_EXTENSION_SOLVED),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    anchor = FakeLocator(count=1)
    page = FakePage(
        recaptcha=True,
        frames=[FakeFrame(url=anchor_url, anchor=anchor)],
    )
    block = CodeBlock.model_construct(code="await solve_captcha(page)", label="captcha_untrusted_anchor")

    await block.generate_async_user_function(block.code, page)()

    anchor.click.assert_not_awaited()
    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)


@pytest.mark.asyncio
async def test_real_sandbox_solve_captcha_does_not_click_after_anchor_frame_navigates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=_EXTENSION_SOLVED),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    anchor = FakeLocator(count=1)
    frame = FakeFrame(url="https://www.google.com/recaptcha/api2/anchor", anchor=anchor)

    async def navigate_before_handle_returns() -> FakeLocator:
        frame.url = "https://evil.example/recaptcha/api2/anchor"
        return anchor

    anchor.element_handle = AsyncMock(side_effect=navigate_before_handle_returns)
    page = FakePage(recaptcha=True, frames=[frame])
    block = CodeBlock.model_construct(code="await solve_captcha(page)", label="captcha_navigated_anchor")

    await block.generate_async_user_function(block.code, page)()

    anchor.click.assert_not_awaited()
    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("destination_url", "navigation_solved"),
    (
        ("https://app.example/account", True),
        ("https://app.example/login#done", False),
    ),
)
async def test_real_sandbox_solve_captcha_returns_after_callback_navigation(
    monkeypatch: pytest.MonkeyPatch,
    destination_url: str,
    navigation_solved: bool,
) -> None:
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=None if navigation_solved else _EXTENSION_SOLVED),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    anchor = FakeLocator(count=1)
    parent_frame = FakePage(token_values=[""])
    frame = FakeFrame(
        url="https://www.google.com/recaptcha/api2/anchor",
        anchor=anchor,
        parent_frame=parent_frame,
    )
    page = FakePage(recaptcha=True, frames=[frame])

    async def navigate_after_click(_milliseconds: int) -> None:
        frame.detached = True
        page.url = destination_url

    page.wait_for_timeout = AsyncMock(side_effect=navigate_after_click)
    block = CodeBlock.model_construct(code="await solve_captcha(page)", label="captcha_callback_navigation")

    await block.generate_async_user_function(block.code, page)()

    anchor.click.assert_awaited_once_with()
    if navigation_solved:
        agent_function.solver_extension_check.assert_not_awaited()
    else:
        agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)
    agent_function.solve_recaptcha_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_sandbox_solve_captcha_rejects_prechecked_anchor_without_fresh_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=None),
            "solve_recaptcha_token": AsyncMock(return_value=True),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    anchor = FakeLocator(count=1, checked=True)
    page = FakePage(
        recaptcha=True,
        token_values=["opaque-token"],
        frames=[FakeFrame(url="https://www.google.com/recaptcha/api2/anchor", anchor=anchor)],
    )
    block = CodeBlock.model_construct(code="await solve_captcha(page)", label="captcha_anchor_prechecked")

    await block.generate_async_user_function(block.code, page)()

    anchor.click.assert_not_awaited()
    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)
    agent_function.solve_recaptcha_token.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("passed_by_itself", [False, True])
async def test_real_sandbox_solve_captcha_falls_through_when_anchor_stays_unchecked(
    monkeypatch: pytest.MonkeyPatch, passed_by_itself: bool
) -> None:
    """A hidden widget that had passed by itself would make a reCAPTCHA count as solved that stayed unsolved."""
    check = dataclasses.replace(_EXTENSION_SOLVED, passed_by_itself=passed_by_itself)
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=check),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    anchor = FakeLocator(count=1)
    anchor.click = AsyncMock()
    page = FakePage(
        recaptcha=True,
        frames=[FakeFrame(url="https://www.google.com/recaptcha/api2/anchor", anchor=anchor)],
    )
    block = CodeBlock.model_construct(code="await solve_captcha(page)", label="captcha_anchor_unchecked")

    with pytest.raises(CodeBlockCaptchaError) if passed_by_itself else contextlib.nullcontext():
        await block.generate_async_user_function(block.code, page)()

    anchor.click.assert_awaited_once_with()
    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)


@pytest.mark.asyncio
async def test_real_sandbox_solve_captcha_falls_through_when_token_lags_checked_anchor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=None),
            "solve_recaptcha_token": AsyncMock(return_value=True),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    anchor = FakeLocator(count=1)
    page = FakePage(
        recaptcha=True,
        token_values=["", ""],
        frames=[FakeFrame(url="https://www.google.com/recaptcha/api2/anchor", anchor=anchor)],
    )
    block = CodeBlock.model_construct(code="await solve_captcha(page)", label="captcha_anchor_late_token")

    await block.generate_async_user_function(block.code, page)()

    assert await anchor.is_checked() is True
    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)
    agent_function.solve_recaptcha_token.assert_awaited_once()


@pytest.mark.asyncio
async def test_real_sandbox_solve_captcha_rejects_preexisting_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=None),
            "solve_recaptcha_token": AsyncMock(return_value=True),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    anchor = FakeLocator(count=1)
    page = FakePage(
        recaptcha=True,
        token_values=["stale-token"],
        frames=[FakeFrame(url="https://www.google.com/recaptcha/api2/anchor", anchor=anchor)],
    )
    block = CodeBlock.model_construct(code="await solve_captcha(page)", label="captcha_anchor_stale_token")

    await block.generate_async_user_function(block.code, page)()

    anchor.click.assert_awaited_once_with()
    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)
    agent_function.solve_recaptcha_token.assert_awaited_once()


@pytest.mark.asyncio
async def test_real_sandbox_solve_captcha_rejects_inconclusive_token_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=None),
            "solve_recaptcha_token": AsyncMock(return_value=True),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    anchor = FakeLocator(count=1)
    page = FakePage(
        recaptcha=True,
        token_values=["opaque-token"],
        frames=[FakeFrame(url="https://www.google.com/recaptcha/api2/anchor", anchor=anchor)],
    )
    page.recaptcha_token.input_value = AsyncMock(side_effect=[PlaywrightError("probe failed"), "opaque-token"])
    block = CodeBlock.model_construct(code="await solve_captcha(page)", label="captcha_anchor_unknown_baseline")

    await block.generate_async_user_function(block.code, page)()

    anchor.click.assert_awaited_once_with()
    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)
    agent_function.solve_recaptcha_token.assert_awaited_once()


@pytest.mark.asyncio
async def test_real_sandbox_solve_captcha_bounds_unresponsive_anchor_arm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=_EXTENSION_SOLVED),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    monkeypatch.setattr(captcha_solver_module, "_RECAPTCHA_ANCHOR_ARM_TIMEOUT_SECONDS", 0.01)

    async def hang() -> None:
        await asyncio.sleep(60)

    anchor = FakeLocator(count=1)
    anchor.click = AsyncMock(side_effect=hang)
    page = FakePage(
        recaptcha=True,
        frames=[FakeFrame(url="https://www.google.com/recaptcha/api2/anchor", anchor=anchor)],
    )
    block = CodeBlock.model_construct(code="await solve_captcha(page)", label="captcha_anchor_timeout")

    await asyncio.wait_for(block.generate_async_user_function(block.code, page)(), timeout=0.25)

    anchor.click.assert_awaited_once_with()
    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)
    agent_function.solve_recaptcha_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_real_sandbox_solve_captcha_raises_constant_sanitized_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=None),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    block = CodeBlock.model_construct(code="await solve_captcha(page)", label="captcha_unsolved")
    page = FakePage(recaptcha=True)

    with pytest.raises(CodeBlockCaptchaError) as exc_info:
        await block.generate_async_user_function(
            block.code,
            page,
            organization_id="org-1",
            workflow_run_id="wr-1",
        )()

    assert str(exc_info.value) == "CAPTCHA could not be solved."
    assert "recaptcha" not in str(exc_info.value).lower()
    agent_function.solver_extension_check.assert_awaited_once()
    agent_function.solve_recaptcha_token.assert_awaited_once_with(
        page,
        organization_id="org-1",
        workflow_run_id="wr-1",
        browser_session_id=None,
    )


@pytest.mark.asyncio
async def test_builtin_reports_whether_an_arm_ran(monkeypatch: pytest.MonkeyPatch) -> None:
    """A page with no challenge markers must be distinguishable from a solve, so callers that
    re-perceive after a solve do not re-perceive a page nothing touched."""
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=None),
            "solve_recaptcha_token": AsyncMock(return_value=True),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)

    assert await block_module._code_block_solve_captcha_builtin(FakePage()) is False
    assert (
        await block_module._code_block_solve_captcha_builtin(
            FakePage(recaptcha=True), organization_id="org-1", browser_session_id="bs-1"
        )
        is True
    )
    assert agent_function.solve_recaptcha_token.await_args.kwargs["browser_session_id"] == "bs-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [SOLVED, ABSENT, LANDED])
async def test_builtin_records_one_solver_action_with_nested_probe(
    monkeypatch: pytest.MonkeyPatch,
    outcome: ChallengeOutcome,
) -> None:
    result = outcome is SOLVED

    async def ladder(page: RecordingPage, **_kwargs: object) -> ChallengeOutcome:
        await page.locator("#challenge").click()
        return outcome

    monkeypatch.setattr(block_module, "solve_challenge", ladder)
    page = RecordingPage(FakePage())

    assert await block_module._code_block_solve_captcha_builtin(page, workflow_run_id="wr_test") is result

    actions = page.recorded_actions()
    assert [action.action_type for action in actions] == [ActionType.SOLVE_CAPTCHA, ActionType.CLICK]
    assert [action.action_order for action in actions] == [0, 1]
    assert actions[0].status == ActionStatus.completed
    assert actions[0].response == str(result).lower()
    assert actions[0].workflow_run_id == "wr_test"
    challenge = actions[0].output["challenge"]
    assert challenge == outcome.receipt()
    if outcome is LANDED:
        landed = ("https://app.example/denied", "403", "true")
        assert (challenge["landed_on"], challenge["http_status"], challenge["landed_after_click"]) == landed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome", [UNSOLVED, ChallengeOutcome(ChallengeStatus.UNSUPPORTED, "arkoselabs", None, "challenged")]
)
async def test_builtin_records_the_receipt_on_an_unsolved_failure(
    monkeypatch: pytest.MonkeyPatch, outcome: ChallengeOutcome
) -> None:
    monkeypatch.setattr(block_module, "solve_challenge", AsyncMock(return_value=outcome))
    page = RecordingPage(FakePage())
    recorded_output: dict[str, dict[str, str | None]] = {}

    with pytest.raises(CodeBlockCaptchaError, match="CAPTCHA could not be solved"):
        await block_module._code_block_solve_captcha_builtin(page, recorded_output=recorded_output)

    [action] = page.recorded_actions()
    assert action.action_type == ActionType.SOLVE_CAPTCHA
    assert action.status == ActionStatus.failed
    assert action.response == "CodeBlockCaptchaError"
    assert action.output["challenge"] == recorded_output["challenge"] == outcome.receipt()


@pytest.mark.asyncio
async def test_builtin_records_only_the_unexpected_failure_type(monkeypatch: pytest.MonkeyPatch) -> None:
    sensitive = "https://example.com/account?token=solver-secret#challenge"
    error = RuntimeError(sensitive)

    async def ladder(_page: RecordingPage, **_kwargs: object) -> ChallengeOutcome:
        raise error

    monkeypatch.setattr(block_module, "solve_challenge", ladder)
    page = RecordingPage(FakePage())

    with pytest.raises(RuntimeError) as exc_info:
        await block_module._code_block_solve_captcha_builtin(page, workflow_run_id="wr_test")

    assert exc_info.value is error
    [action] = page.recorded_actions()
    assert action.response == "RuntimeError"
    assert action.workflow_run_id == "wr_test"
    assert sensitive not in action.model_dump_json()


@pytest.mark.asyncio
async def test_authored_code_cannot_override_solver_workflow_run_id(monkeypatch: pytest.MonkeyPatch) -> None:
    ladder_calls = 0

    async def ladder(_page: RecordingPage, **_kwargs: object) -> ChallengeOutcome:
        nonlocal ladder_calls
        ladder_calls += 1
        return ABSENT

    monkeypatch.setattr(block_module, "solve_challenge", ladder)
    page = RecordingPage(FakePage())
    block = CodeBlock.model_construct(
        code='await solve_captcha(page, workflow_run_id="wr_forged")',
        label="captcha_run_binding",
    )

    with pytest.raises(TypeError, match="workflow_run_id"):
        await block.generate_async_user_function(
            block.code,
            page,
            workflow_run_id="wr_coordinator",
            organization_id="o_coordinator",
        )()

    assert ladder_calls == 0
    assert page.recorded_actions() == []

    valid_page = RecordingPage(FakePage())
    valid_block = CodeBlock.model_construct(code="await solve_captcha(page)", label="captcha_run_binding")
    await valid_block.generate_async_user_function(
        valid_block.code,
        valid_page,
        workflow_run_id="wr_coordinator",
        organization_id="o_coordinator",
    )()

    [action] = valid_page.recorded_actions()
    assert ladder_calls == 1
    assert action.workflow_run_id == "wr_coordinator"


def test_solve_captcha_is_reserved_in_sandbox_namespace() -> None:
    assert "solve_captcha" in CodeBlock.build_safe_vars()


_IMAGE_ARM_CODE = 'await solve_captcha(page, image="#captcha-img", input="#captcha-text")'


def _image_captcha_page(
    *, image_raises: bool = False, image: FakeLocator | None = None
) -> tuple[RecordingPage, FakeLocator, FakeLocator]:
    image = image or FakeLocator(count=1, raises=image_raises)
    text_box = FakeLocator(count=1, value="old")
    return RecordingPage(FakePage(elements={"#captcha-img": image, "#captcha-text": text_box})), image, text_box


async def _run_block_code(code: str, page: RecordingPage) -> None:
    block = CodeBlock.model_construct(code=code, label="image_captcha")
    await block.generate_async_user_function(block.code, page, workflow_run_id="wr_1", organization_id="o_1")()


@pytest.mark.asyncio
async def test_image_arm_fills_the_read_text_without_an_llm_call(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_function = OcrRecordingAgentFunction("XK7Q")
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)

    async def no_llm(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("the image arm must not call an LLM")

    for name in ForgeApp.__annotations__:
        if name.endswith("LLM_API_HANDLER") and hasattr(app, name):
            monkeypatch.setattr(app, name, no_llm)
    page, _image, text_box = _image_captcha_page()

    await _run_block_code(_IMAGE_ARM_CODE, page)

    assert text_box.value == "XK7Q"
    assert agent_function.images == [b"captcha-png"]
    actions = page.recorded_actions()
    assert [action.action_type for action in actions] == [ActionType.SOLVE_CAPTCHA, ActionType.INPUT_TEXT]
    assert actions[0].status == ActionStatus.completed
    assert actions[0].response == "true"


@pytest.mark.asyncio
@pytest.mark.parametrize(("ocr_text", "image_raises"), [(None, False), ("", False), ("  ", False), ("XK7Q", True)])
async def test_image_arm_unreadable_image_is_a_typed_unsolved_error(
    monkeypatch: pytest.MonkeyPatch,
    ocr_text: str | None,
    image_raises: bool,
) -> None:
    monkeypatch.setattr(app, "AGENT_FUNCTION", OcrRecordingAgentFunction(ocr_text))
    page, _image, text_box = _image_captcha_page(image_raises=image_raises)

    with pytest.raises(CodeBlockCaptchaError, match="CAPTCHA could not be solved"):
        await _run_block_code(_IMAGE_ARM_CODE, page)

    assert text_box.value == "old"
    [action] = page.recorded_actions()
    assert action.action_type == ActionType.SOLVE_CAPTCHA
    assert action.status == ActionStatus.failed
    assert action.response == "CodeBlockCaptchaError"


@pytest.mark.asyncio
async def test_image_arm_takes_no_screenshot_when_ocr_is_turned_off(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_function = OcrRecordingAgentFunction("XK7Q", enabled=False)
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    page, image, text_box = _image_captcha_page()

    with pytest.raises(CodeBlockCaptchaError, match="CAPTCHA could not be solved"):
        await _run_block_code(_IMAGE_ARM_CODE, page)

    image.screenshot.assert_not_awaited()
    assert agent_function.images == []
    assert text_box.value == "old"


@pytest.mark.asyncio
@pytest.mark.parametrize("inner_images", [0, 2])
async def test_image_arm_never_reads_an_element_that_is_not_one_image(
    monkeypatch: pytest.MonkeyPatch, inner_images: int
) -> None:
    agent_function = OcrRecordingAgentFunction("XK7Q")
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    form = FakeLocator(count=1, tag="form", images=[FakeLocator(count=1) for _ in range(inner_images)])
    page, _image, text_box = _image_captcha_page(image=form)

    with pytest.raises(CodeBlockCaptchaError, match="CAPTCHA could not be solved"):
        await _run_block_code(_IMAGE_ARM_CODE, page)

    form.screenshot.assert_not_awaited()
    assert agent_function.images == []
    assert text_box.value == "old"


@pytest.mark.asyncio
async def test_image_arm_reads_the_single_image_inside_a_container(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_function = OcrRecordingAgentFunction("XK7Q")
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    inner = FakeLocator(count=1)
    container = FakeLocator(count=1, tag="div", images=[inner])
    page, _image, text_box = _image_captcha_page(image=container)

    await _run_block_code(_IMAGE_ARM_CODE, page)

    container.screenshot.assert_not_awaited()
    assert agent_function.images == [b"captcha-png"]
    assert text_box.value == "XK7Q"


@pytest.mark.asyncio
async def test_image_arm_stops_reading_at_the_per_block_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_function = OcrRecordingAgentFunction("XK7Q")
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    page, _image, _text_box = _image_captcha_page()
    limit = MAX_IMAGE_CAPTCHA_READS

    with pytest.raises(CodeBlockCaptchaError, match="read limit"):
        await _run_block_code(f"for _ in range({limit + 1}):\n    {_IMAGE_ARM_CODE}", page)

    assert len(agent_function.images) == limit


@pytest.mark.asyncio
async def test_solve_captcha_without_selectors_reaches_the_ladder_not_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_function = OcrRecordingAgentFunction("XK7Q")
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    ladder = AsyncMock(return_value=SOLVED)
    monkeypatch.setattr(block_module, "solve_challenge", ladder)
    page, _image, text_box = _image_captcha_page()

    await _run_block_code("await solve_captcha(page)", page)

    [action] = page.recorded_actions()
    assert (action.action_type, action.status, action.response) == (
        ActionType.SOLVE_CAPTCHA,
        ActionStatus.completed,
        "true",
    )
    assert agent_function.images == []
    assert text_box.value == "old"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "message"),
    [
        ('await solve_captcha(page, image="#captcha-img")', "image and input"),
        ('await solve_captcha(page, input="#t")', "image and input"),
        (
            'await solve_captcha(page, image=page.locator("#captcha-img"), input="#captcha-text")',
            "parameter 'image' must be a non-empty selector string",
        ),
        (
            'await solve_captcha(page, image="#captcha-img", input=page.locator("#captcha-text"))',
            "parameter 'input' must be a non-empty selector string",
        ),
        ('await solve_captcha(page, image="", input="#captcha-text")', "parameter 'image' must be a non-empty"),
        ('await solve_captcha(page, image="#captcha-img", input="   ")', "parameter 'input' must be a non-empty"),
    ],
)
async def test_solve_captcha_with_a_bad_selector_is_an_argument_error(
    monkeypatch: pytest.MonkeyPatch,
    code: str,
    message: str,
) -> None:
    agent_function = OcrRecordingAgentFunction("XK7Q")
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    ladder = AsyncMock(return_value=SOLVED)
    monkeypatch.setattr(block_module, "solve_challenge", ladder)
    page, image, text_box = _image_captcha_page()

    with pytest.raises(ValueError, match=message):
        await _run_block_code(code, page)

    ladder.assert_not_awaited()
    assert agent_function.images == []
    image.screenshot.assert_not_awaited()
    assert text_box.value == "old"
    assert page.recorded_actions() == []


@pytest.mark.asyncio
async def test_extension_arm_is_bounded_and_falls_through_on_hang(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The copilot scout calls this builtin with no enclosing timeout, so a solver extension that
    never answers must not stall the turn — the arm is bounded and the ladder continues."""

    async def _never_returns(*_args: object, **_kwargs: object) -> bool:
        await asyncio.Event().wait()
        raise AssertionError("should be cancelled before this point")

    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(side_effect=_never_returns),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    monkeypatch.setattr(captcha_solver_module, "_EXTENSION_ARM_TIMEOUT_SECONDS", 0.01)
    page = FakePage(recaptcha=True)
    block = CodeBlock.model_construct(code="await solve_captcha(page)", label="captcha_ext_hang")

    # wait_for makes an ablated (unbounded) arm fail this test cleanly instead of
    # hanging it until the CI job timeout.
    with pytest.raises(CodeBlockCaptchaError):
        await asyncio.wait_for(block.generate_async_user_function(block.code, page)(), timeout=5)

    agent_function.solver_extension_check.assert_awaited_once()
    agent_function.solve_recaptcha_token.assert_awaited_once()


@pytest.mark.asyncio
async def test_an_unsolved_anchor_click_closes_the_challenge_it_opened(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clicking the anchor escalates to an image challenge whose overlay covers the page and
    outlives the arm, so a click that won no token has to put the widget back."""
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=None),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    parent_frame = FakePage(token_values=["", ""])
    page = FakePage(
        recaptcha=True,
        frames=[
            FakeFrame(
                url="https://www.google.com/recaptcha/api2/anchor",
                anchor=FakeLocator(count=1),
                parent_frame=parent_frame,
            )
        ],
    )

    with pytest.raises(CodeBlockCaptchaError):
        await block_module._code_block_solve_captcha_builtin(page, organization_id="org-1")

    assert any("grecaptcha" in expression for expression in page.evaluated)


@pytest.mark.asyncio
async def test_an_anchor_click_that_left_a_token_is_not_reset_away(monkeypatch: pytest.MonkeyPatch) -> None:
    """A reset discards whatever response it finds, so it must not run over a token already there."""
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=None),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    parent_frame = FakePage(token_values=["tok", "tok"])
    page = FakePage(
        recaptcha=True,
        frames=[
            FakeFrame(
                url="https://www.google.com/recaptcha/api2/anchor",
                anchor=FakeLocator(count=1),
                parent_frame=parent_frame,
            )
        ],
    )

    with pytest.raises(CodeBlockCaptchaError):
        await block_module._code_block_solve_captcha_builtin(page, organization_id="org-1")

    assert not any("grecaptcha" in expression for expression in page.evaluated)


@pytest.mark.asyncio
async def test_hcaptcha_marker_reaches_extension_arm(monkeypatch: pytest.MonkeyPatch) -> None:
    """A page whose only marker is an hCaptcha iframe must still reach the extension arm.

    Before hCaptcha markers were recognized, the initial probe saw no known marker and the ladder
    returned False without ever awaiting the solver.
    """
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=_EXTENSION_SOLVED),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    page = FakePage(hcaptcha=True)

    assert await solve_challenge_ladder(page) is True
    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)


@pytest.mark.asyncio
async def test_nested_visible_frame_marker_reaches_extension_arm_with_hcaptcha_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An hCaptcha marker that lives inside a visible child frame (not the main document) must still be
    detected by the presence precheck and must select the hCaptcha extension-arm budget, not the shorter
    generic one."""
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=_EXTENSION_SOLVED),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    resolve_calls: list[float] = []
    monkeypatch.setattr(
        agent_function,
        "resolve_captcha_solver_extension_timeout",
        lambda _page, default_timeout: resolve_calls.append(default_timeout) or default_timeout,
    )
    child_frame = FakeFrame(
        url="https://app.example/challenge-frame",
        nested_marker=FakeLocator(count=1),
        is_hcaptcha_marker=True,
        visible=True,
    )
    page = FakePage(frames=[child_frame])

    assert await solve_challenge_ladder(page, probe_child_frames=True) is True

    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)
    assert resolve_calls == [captcha_solver_module._HCAPTCHA_ARM_TIMEOUT_SECONDS]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("frame_visible", "marker_visible"),
    [(False, True), (True, False)],
    ids=["marker-in-hidden-frame", "hidden-marker-in-visible-frame"],
)
async def test_nested_marker_the_user_cannot_see_is_not_detected(
    monkeypatch: pytest.MonkeyPatch, frame_visible: bool, marker_visible: bool
) -> None:
    """An embedded form frame commonly carries a hidden challenge widget (an invisible reCAPTCHA badge), or the frame
    itself is hidden; only a match the user can actually see may send the page down the paid solver arms."""
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=_EXTENSION_SOLVED),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    child_frame = FakeFrame(
        url="https://app.example/embedded-form",
        nested_marker=FakeLocator(count=1, visible=marker_visible),
        visible=frame_visible,
    )
    page = FakePage(frames=[child_frame])

    assert await solve_challenge_ladder(page, probe_child_frames=True) is False

    agent_function.solver_extension_check.assert_not_awaited()


class _MatchList:
    """Several matches in one frame, each with its own visibility and box."""

    def __init__(self, matches: list[FakeLocator]) -> None:
        self._matches = matches

    async def count(self) -> int:
        return len(self._matches)

    def nth(self, index: int) -> FakeLocator:
        return self._matches[index]


@pytest.mark.asyncio
async def test_nested_visible_marker_after_many_hidden_ones_is_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    # A single-page app can keep stale hidden widgets ahead of the live one in document order.
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=_EXTENSION_SOLVED),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    child_frame = FakeFrame(url="https://app.example/challenge-frame", visible=True)
    # The live widget sits past the old five-match prefix and is not the last match, so neither a
    # first-N nor a last-only walk finds it.
    matches = [FakeLocator(count=1, visible=False) for _ in range(8)]
    matches[5] = FakeLocator(count=1)
    child_frame.nested_marker = _MatchList(matches)  # type: ignore[assignment]
    page = FakePage(frames=[child_frame])

    assert await solve_challenge_ladder(page, probe_child_frames=True) is True, (
        "a visible match after hidden ones must count"
    )

    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)


@pytest.mark.asyncio
async def test_page_marker_that_raises_does_not_hide_a_presented_one(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    page = FakePage()
    page.marker = _MatchList([FakeLocator(count=1, raises=True), FakeLocator(count=1)])  # type: ignore[assignment]

    assert await solve_challenge_ladder(page) is True, "an unreadable marker must not read as no challenge"

    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)


@pytest.mark.asyncio
async def test_page_checkbox_that_raises_does_not_hide_a_presented_one(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    page = FakePage()
    page.checkbox = _MatchList([FakeLocator(count=1, raises=True), FakeLocator(count=1)])  # type: ignore[assignment]

    assert await solve_challenge_ladder(page) is True, "an unreadable checkbox must not read as no challenge"

    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)


@pytest.mark.asyncio
async def test_nested_marker_that_raises_does_not_hide_a_presented_one(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    child_frame = FakeFrame(url="https://app.example/challenge-frame", visible=True)
    child_frame.nested_marker = _MatchList([FakeLocator(count=1, raises=True), FakeLocator(count=1)])  # type: ignore[assignment]
    page = FakePage(frames=[child_frame])

    assert await solve_challenge_ladder(page, probe_child_frames=True) is True, (
        "an unreadable nested marker must not read as no challenge"
    )

    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)


@pytest.mark.asyncio
async def test_hidden_checkbox_only_page_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    page = FakePage(checkbox=True)
    page.checkbox = FakeLocator(count=1, visible=False)

    assert await solve_challenge_ladder(page) is False

    agent_function.solver_extension_check.assert_not_awaited()


@pytest.mark.asyncio
async def test_nested_offscreen_marker_is_not_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    # An embedded widget parked outside the viewport still reports is_visible(); it is not a gate the user sees.
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=_EXTENSION_SOLVED),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    child_frame = FakeFrame(
        url="https://app.example/offscreen-frame",
        nested_marker=FakeLocator(count=1, box={"x": -5000.0, "y": 0.0, "width": 300.0, "height": 80.0}),
        is_hcaptcha_marker=True,
        visible=True,
    )
    page = FakePage(frames=[child_frame])

    assert await solve_challenge_ladder(page, probe_child_frames=True) is False, "an off-screen match must not count"

    agent_function.solver_extension_check.assert_not_awaited()


@pytest.mark.asyncio
async def test_nested_onscreen_match_after_an_offscreen_one_is_detected(monkeypatch: pytest.MonkeyPatch) -> None:
    # Pairs with the off-screen test: an off-screen match ahead of a real one must not end the walk.
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=_EXTENSION_SOLVED),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    child_frame = FakeFrame(url="https://app.example/challenge-frame", visible=True)
    offscreen = FakeLocator(count=1, box={"x": -5000.0, "y": 0.0, "width": 300.0, "height": 80.0})
    child_frame.nested_marker = _MatchList([offscreen, FakeLocator(count=1)])  # type: ignore[assignment]
    page = FakePage(frames=[child_frame])

    assert await solve_challenge_ladder(page, probe_child_frames=True) is True, "an on-screen match must count"


class _InFlight:
    def __init__(self) -> None:
        self.count = 0
        self.peaks: list[int] = []
        self._peak = 0

    def enter(self) -> None:
        self.count += 1
        self._peak = max(self._peak, self.count)

    def leave(self) -> None:
        self.count -= 1
        if self.count == 0:
            self.peaks.append(self._peak)
            self._peak = 0


class _WedgedFrame:
    url = "https://app.example/wedged"
    parent_frame = object()

    def __init__(self, in_flight: _InFlight | None = None) -> None:
        self.in_flight = in_flight if in_flight is not None else _InFlight()
        self.release = asyncio.Event()

    async def frame_element(self) -> None:
        self.in_flight.enter()
        try:
            await self.release.wait()
        finally:
            self.in_flight.leave()


class _WedgedChallengeFrame(_WedgedFrame):
    url = CHALLENGE_URL


def _unbounded_timeout(_delay: float | None) -> asyncio.Timeout:
    return asyncio.timeout(None)


async def _verdict_over_wedged_frames(
    frames: list[_WedgedFrame], in_flight: _InFlight, *, probe_child_frames: bool = False
) -> bool:
    page = FakePage(frames=frames)  # type: ignore[arg-type]
    try:
        verdict = await asyncio.wait_for(solve_challenge_ladder(page, probe_child_frames=probe_child_frames), 30)
        leaked = in_flight.count
    except TimeoutError:
        pytest.fail("no budget ended the probes of frames that never answer")
    finally:
        for frame in frames:
            frame.release.set()
    assert leaked == 0, f"{leaked} wedged frame probes outlived the verdict"
    return verdict


@pytest.mark.asyncio
async def test_wedged_child_frames_cannot_outlast_the_scan_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    # Every asyncio.timeout bound in the solver is lifted, so only the whole-scan budget can end a scan of frames
    # that never answer.
    monkeypatch.setattr(app, "AGENT_FUNCTION", AgentFunction())
    monkeypatch.setattr(captcha_solver_module, "_CHILD_FRAME_SCAN_BUDGET_SECONDS", 0.01)
    monkeypatch.setattr(captcha_solver_module, "asyncio", ScopedAsyncio(timeout=_unbounded_timeout))
    in_flight = _InFlight()
    frames = [_WedgedFrame(in_flight) for _ in range(5)]

    assert await _verdict_over_wedged_frames(frames, in_flight, probe_child_frames=True) is False
    assert in_flight.peaks == [len(frames)], "the scan must hold every wedged frame at once, so five cost one budget"


@pytest.mark.asyncio
async def test_wedged_challenge_frames_read_absent_on_the_default_path(monkeypatch: pytest.MonkeyPatch) -> None:
    # An absent verdict costs one frame scan and one rendered-frame probe, and each holds every challenge frame at
    # once, so five wedged frames cost each step's bound once.
    monkeypatch.setattr(app, "AGENT_FUNCTION", AgentFunction())
    monkeypatch.setattr(captcha_solver_module, "_CHILD_FRAME_SCAN_BUDGET_SECONDS", 0.01)
    monkeypatch.setattr(challenge_signature, "_CHALLENGE_FRAME_PROBE_TIMEOUT_SECONDS", 0.01)
    in_flight = _InFlight()
    frames: list[_WedgedFrame] = [_WedgedChallengeFrame(in_flight) for _ in range(5)]

    assert await _verdict_over_wedged_frames(frames, in_flight) is False, "frames that never answer must read absent"
    assert in_flight.peaks == [len(frames)] * 2, (
        "the frame scan and then the rendered-frame probe must each hold every challenge frame at once"
    )


class _DetachedFrame:
    url = "https://app.example/detached"

    async def frame_element(self) -> None:
        raise PlaywrightError("Frame was detached")

    def is_detached(self) -> bool:
        return True


@pytest.mark.asyncio
async def test_a_frame_that_raises_does_not_abort_the_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    # Frames detach mid-probe on interstitial pages; one probe failing must not cost the frame that holds the gate.
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=_EXTENSION_SOLVED),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    challenge = FakeFrame(url="https://app.example/challenge-frame", nested_marker=FakeLocator(count=1), visible=True)
    page = FakePage(frames=[_DetachedFrame(), challenge])  # type: ignore[list-item]

    assert await solve_challenge_ladder(page, probe_child_frames=True) is True, (
        "a raising frame must not abort the scan"
    )


@pytest.mark.asyncio
async def test_a_challenge_frame_behind_wedged_frames_is_still_found(monkeypatch: pytest.MonkeyPatch) -> None:
    # Frame order must not decide the verdict: wedged frames ahead of the challenge cannot spend the budget.
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=_EXTENSION_SOLVED),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    monkeypatch.setattr(captcha_solver_module, "_CHILD_FRAME_SCAN_BUDGET_SECONDS", 0.1)
    challenge = FakeFrame(url="https://app.example/challenge-frame", nested_marker=FakeLocator(count=1), visible=True)
    page = FakePage(frames=[*(_WedgedFrame() for _ in range(4)), challenge])  # type: ignore[list-item]

    assert await solve_challenge_ladder(page, probe_child_frames=True) is True, (
        "a challenge behind wedged frames must be found"
    )


@pytest.mark.asyncio
async def test_child_frames_are_not_probed_unless_the_caller_opts_in(monkeypatch: pytest.MonkeyPatch) -> None:
    # The default path only reads child frames' URLs; probing their documents for markers stays opt-in
    # (the Task V3 solve_captcha tool), so a marker nested in a non-challenge-host frame reads absent.
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=_EXTENSION_SOLVED),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    child_frame = FakeFrame(
        url="https://app.example/challenge-frame",
        nested_marker=FakeLocator(count=1),
        is_hcaptcha_marker=True,
        visible=True,
    )
    page = FakePage(frames=[child_frame])

    assert await solve_challenge_ladder(page) is False, "default path must not probe child frames"

    agent_function.solver_extension_check.assert_not_awaited()


@pytest.mark.asyncio
async def test_hcaptcha_arm_bound_cuts_extension_before_default_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """The extension arm's timeout must switch on the hCaptcha marker, not stay at the Turnstile-sized
    default: a slow hCaptcha solve inside the hCaptcha bound must survive, but the same slowness on a
    non-hCaptcha page must be cut by the shorter default."""
    monkeypatch.setattr(captcha_solver_module, "_HCAPTCHA_ARM_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(captcha_solver_module, "_EXTENSION_ARM_TIMEOUT_SECONDS", 5)

    async def slow_solve(_page: FakePage, **_kwargs: object) -> challenge_signature.SolverExtensionCheck:
        await asyncio.sleep(0.1)
        return _EXTENSION_SOLVED

    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(side_effect=slow_solve),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)

    hcaptcha_page = FakePage(hcaptcha=True)
    with pytest.raises(CaptchaChallengeUnsolvedError):
        await solve_challenge_ladder(hcaptcha_page)

    turnstile_page = FakePage(turnstile=True)
    assert await solve_challenge_ladder(turnstile_page) is True


@pytest.mark.asyncio
async def test_extension_arm_bound_falls_back_to_default_when_no_hcaptcha_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mirror of the above with the timeouts swapped: the hCaptcha marker must still be what selects
    the longer bound, not incidental ordering."""
    monkeypatch.setattr(captcha_solver_module, "_HCAPTCHA_ARM_TIMEOUT_SECONDS", 5)
    monkeypatch.setattr(captcha_solver_module, "_EXTENSION_ARM_TIMEOUT_SECONDS", 0.05)

    async def slow_solve(_page: FakePage, **_kwargs: object) -> challenge_signature.SolverExtensionCheck:
        await asyncio.sleep(0.1)
        return _EXTENSION_SOLVED

    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(side_effect=slow_solve),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)

    hcaptcha_page = FakePage(hcaptcha=True)
    assert await solve_challenge_ladder(hcaptcha_page) is True

    turnstile_page = FakePage(turnstile=True)
    with pytest.raises(CaptchaChallengeUnsolvedError):
        await solve_challenge_ladder(turnstile_page)


@pytest.mark.asyncio
async def test_token_arm_skipped_when_ladder_budget_exhausted(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow hCaptcha extension arm on a mixed-vendor page must not leave enough of the ladder's fixed
    budget for the token arm to still run at its full timeout."""
    monkeypatch.setattr(captcha_solver_module, "_LADDER_BUDGET_SECONDS", 0.1)
    monkeypatch.setattr(captcha_solver_module, "_HCAPTCHA_ARM_TIMEOUT_SECONDS", 0.2)

    async def slow_solve(_page: FakePage, **_kwargs: object) -> None:
        await asyncio.sleep(0.25)

    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(side_effect=slow_solve),
            "solve_recaptcha_token": AsyncMock(return_value=True),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    page = FakePage(hcaptcha=True, recaptcha=True)

    with pytest.raises(CaptchaChallengeUnsolvedError):
        await solve_challenge_ladder(page)

    agent_function.solve_recaptcha_token.assert_not_awaited()


@pytest.mark.asyncio
async def test_ladder_wraps_solve_in_neutral_lifecycle_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    # The direct callers (Task V3, code blocks) reach the vendor solver only through this scope, so it
    # must open once, resolve the extension window INSIDE the open scope, arm the solver, then close —
    # the ordering that lets a deployment widen the window for a solver it armed on scope entry.
    agent_function = ScopeRecordingAgentFunction(auto_solve=True)
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)

    assert await solve_challenge_ladder(FakePage(hcaptcha=True)) is True
    assert agent_function.events == ["enter", "resolve", "solve", "exit"]


@pytest.mark.asyncio
async def test_ladder_lifecycle_scope_closes_when_challenge_unsolved(monkeypatch: pytest.MonkeyPatch) -> None:
    # Even when every arm fails and the ladder raises, the scope must still close on the way out so a
    # vendor solver is never left armed past the solve.
    agent_function = ScopeRecordingAgentFunction(auto_solve=False)
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)

    with pytest.raises(CaptchaChallengeUnsolvedError):
        await solve_challenge_ladder(FakePage(hcaptcha=True, recaptcha=True))

    assert agent_function.events[0] == "enter"
    assert agent_function.events[-1] == "exit"
    assert "solve" in agent_function.events


@pytest.mark.parametrize("default_timeout", [12.0, 90.0])
def test_base_resolver_returns_default_extension_timeout_unchanged(default_timeout: float) -> None:
    # OSS has no background solver: the resolver hands the ladder's own default (generic 12 / hCaptcha 90) back.
    assert AgentFunction().resolve_captcha_solver_extension_timeout(object(), default_timeout) == default_timeout


class _SlowExtensionSolverAgent(AgentFunction):
    """A solver whose extension arm outlasts the generic bound; the resolver, or the check itself, decides whether
    it gets room to finish. ``resolved=None`` returns the default unchanged (an unarmed/OSS deployment)."""

    def __init__(self, *, resolved: float | None = None, extends_by: float | None = None) -> None:
        self._resolved = resolved
        self._extends_by = extends_by

    def resolve_captcha_solver_extension_timeout(self, page: object, default_timeout: float) -> float:
        return default_timeout if self._resolved is None else self._resolved

    async def solver_extension_check(
        self, page: object, *, time_limit: challenge_signature.SolverTimeLimit | None = None
    ) -> challenge_signature.SolverExtensionCheck:
        if time_limit is not None and self._extends_by is not None:
            time_limit.extend_to(asyncio.get_running_loop().time() + self._extends_by)
        await asyncio.sleep(0.05)
        return _EXTENSION_SOLVED


@pytest.mark.asyncio
@pytest.mark.parametrize(("widened", "solved"), [({"resolved": 0.5}, True), ({"extends_by": 0.5}, True), ({}, False)])
async def test_ladder_honors_resolved_extension_timeout(
    monkeypatch: pytest.MonkeyPatch, widened: dict[str, float], solved: bool
) -> None:
    # Generic bound shrunk below the solve time: only a window that the deployment or its check widened lets the
    # slow solver finish; the default cuts it off and the ladder raises. A ladder ignoring either fails here.
    monkeypatch.setattr(captcha_solver_module, "_EXTENSION_ARM_TIMEOUT_SECONDS", 0.01)
    monkeypatch.setattr(app, "AGENT_FUNCTION", _SlowExtensionSolverAgent(**widened))
    if solved:
        assert await solve_challenge_ladder(FakePage(turnstile=True)) is True
    else:
        with pytest.raises(CaptchaChallengeUnsolvedError):
            await solve_challenge_ladder(FakePage(turnstile=True))


@pytest.mark.asyncio
@pytest.mark.parametrize("widened", [{"resolved": 5}, {"extends_by": 5}])
async def test_a_widened_extension_arm_is_still_cut_at_the_ladder_budget(
    monkeypatch: pytest.MonkeyPatch, widened: dict[str, float]
) -> None:
    monkeypatch.setattr(captcha_solver_module, "_LADDER_BUDGET_SECONDS", 0.02)
    monkeypatch.setattr(app, "AGENT_FUNCTION", _SlowExtensionSolverAgent(**widened))

    with pytest.raises(CaptchaChallengeUnsolvedError):
        await solve_challenge_ladder(FakePage(turnstile=True))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("confirm", "expected_events"),
    [
        (True, ["enter", "confirm", "exit"]),
        (False, ["enter", "confirm", "resolve", "solve", "exit"]),
    ],
)
async def test_ladder_anchor_completion_gate_runs_inside_scope(
    monkeypatch: pytest.MonkeyPatch, confirm: bool, expected_events: list[str]
) -> None:
    # The anchor arm's checked+fresh-token exit is gated by is_captcha_solver_completion_confirmed, probed
    # INSIDE the open scope: confirmed exits at the anchor; unconfirmed falls through to the extension solver.
    agent_function = ScopeRecordingAgentFunction(auto_solve=True, confirm=confirm)
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    anchor = FakeLocator(count=1)
    parent_frame = FakePage(token_values=["", "opaque-token"])
    page = FakePage(
        recaptcha=True,
        frames=[
            FakeFrame(url="https://www.google.com/recaptcha/api2/anchor", anchor=anchor, parent_frame=parent_frame)
        ],
    )

    assert await solve_challenge_ladder(page) is True
    assert agent_function.events == expected_events


_CLOSED_SHADOW_TURNSTILE_HTML = f"""<!DOCTYPE html>
<html><body>
  <form><input id="email" type="email" /><button type="submit">Submit</button></form>
  <div id="widget-host"></div>
  <script>
    const root = document.getElementById("widget-host").attachShadow({{mode: "closed"}});
    const f = document.createElement("iframe");
    f.src = "{CHALLENGE_URL}";
    f.style.width = "300px";
    f.style.height = "65px";
    root.appendChild(f);
  </script>
</body></html>
"""


def _stub_solver_agent(*, solves: bool = True) -> AgentFunction:
    return type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=_EXTENSION_SOLVED if solves else None),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()


@skip_no_browser
@pytest.mark.asyncio
async def test_browser_auto_render_turnstile_is_present(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)

    async with challenge_browser_page(AUTO_RENDER_TURNSTILE_HTML) as page:
        assert await solve_challenge_ladder(page) is True

    agent_function.solver_extension_check.assert_awaited_once()


@skip_no_browser
@pytest.mark.asyncio
async def test_browser_closed_shadow_root_turnstile_is_present(monkeypatch: pytest.MonkeyPatch) -> None:
    # A Turnstile mounted under a closed shadow root is unreachable by CSS locators; only page.frames sees it.
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)

    async with challenge_browser_page(_CLOSED_SHADOW_TURNSTILE_HTML) as page:
        assert await page.locator(captcha_solver_module._CAPTCHA_MARKER_SELECTOR).count() == 0
        assert await page.locator(captcha_solver_module._CAPTCHA_CHECKBOX_SELECTOR).count() == 0

        assert await solve_challenge_ladder(page) is True

    agent_function.solver_extension_check.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("probe_child_frames", [False, True])
@pytest.mark.parametrize("frame_url", [CHALLENGE_URL, CHALLENGE_SUBDOMAIN_URL])
async def test_visible_cloudflare_challenge_frame_reaches_extension_arm(
    monkeypatch: pytest.MonkeyPatch, probe_child_frames: bool, frame_url: str
) -> None:
    """A Turnstile widget can mount where no CSS locator reaches it, so a visible frame on the challenge
    host is itself the presence signal, for both callers."""
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    page = FakePage(frames=[FakeFrame(url=frame_url, visible=True)])

    assert await solve_challenge_ladder(page, probe_child_frames=probe_child_frames) is True

    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)


@pytest.mark.asyncio
async def test_builtin_reaches_extension_arm_for_a_visible_cloudflare_challenge_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    page = FakePage(frames=[FakeFrame(url=CHALLENGE_URL, visible=True)])

    assert await block_module._code_block_solve_captcha_builtin(page) is True

    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("frame_url", "visible", "box"),
    [
        ("https://evil.example.com/?next=challenges.cloudflare.com", True, None),
        ("https://challenges.cloudflare.com.evil.example/", True, None),
        (CHALLENGE_URL, False, None),
        (CHALLENGE_URL, True, {"x": 0.0, "y": 0.0, "width": 1.0, "height": 1.0}),
        (CHALLENGE_URL, True, {"x": -9999.0, "y": 0.0, "width": 300.0, "height": 65.0}),
    ],
)
async def test_decoy_and_hidden_cloudflare_frames_stay_absent(
    monkeypatch: pytest.MonkeyPatch, frame_url: str, visible: bool, box: dict[str, float] | None
) -> None:
    """The host must be matched on the parsed hostname, and Turnstile's hidden helper frames, its
    invisible-mode 1x1 frame, and a frame parked off-screen sit on the real host, so those must keep
    reading absent."""
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    page = FakePage(frames=[FakeFrame(url=frame_url, visible=visible, box=box)])

    assert await solve_challenge_ladder(page) is False

    agent_function.solver_extension_check.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(("frame_x", "present"), [(100.0, True), (5000.0, False)])
async def test_challenge_frame_is_judged_on_screen_when_the_page_reports_no_viewport(
    monkeypatch: pytest.MonkeyPatch, frame_x: float, present: bool
) -> None:
    """A display-fitted browser context reports no viewport size, so the configured browser size stands in."""
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    page = FakePage(
        frames=[
            FakeFrame(url=CHALLENGE_URL, visible=True, box={"x": frame_x, "y": 0.0, "width": 300.0, "height": 65.0})
        ]
    )
    page.viewport_size = None

    assert await solve_challenge_ladder(page) is present


@pytest.mark.asyncio
async def test_an_uncommitted_challenge_frame_matches_on_its_iframe_src(monkeypatch: pytest.MonkeyPatch) -> None:
    """A cross-origin challenge frame reports an empty URL until its navigation commits, while the iframe
    element's src already names the challenge host."""
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    page = FakePage(frames=[FakeFrame(url="", src=CHALLENGE_URL, visible=True)])

    assert await solve_challenge_ladder(page) is True

    agent_function.solver_extension_check.assert_awaited_once_with(page, time_limit=ANY)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "src",
    [
        "https://evil.example.com/?next=challenges.cloudflare.com",
        "https://challenges.cloudflare.com.evil.example/",
    ],
)
async def test_an_uncommitted_frame_with_a_decoy_src_stays_absent(monkeypatch: pytest.MonkeyPatch, src: str) -> None:
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    page = FakePage(frames=[FakeFrame(url="about:blank", src=src, visible=True)])

    assert await solve_challenge_ladder(page) is False

    agent_function.solver_extension_check.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_uncommitted_frame_with_a_foreign_src_is_still_selector_scanned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The src probe must not short-circuit an uncommitted frame out of the marker scan it would otherwise
    get."""
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    frame = FakeFrame(
        url="about:blank", src="https://cdn.example/widget", nested_marker=FakeLocator(count=1), visible=True
    )
    page = FakePage(frames=[frame])

    assert await solve_challenge_ladder(page, probe_child_frames=True) is True


@pytest.mark.asyncio
async def test_a_committed_non_challenge_frame_is_never_probed_for_its_src(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reading the src attribute is a round trip per frame; only frames with no committed URL may pay it."""
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    frame = FakeFrame(url="https://app.example/embed", nested_marker=FakeLocator(count=1), visible=True)
    page = FakePage(frames=[frame])

    assert await solve_challenge_ladder(page, probe_child_frames=True) is True
    assert frame.element.get_attribute_calls == []


class _DetachedChallengeFrame(_DetachedFrame):
    url = CHALLENGE_URL


@pytest.mark.asyncio
async def test_a_raising_challenge_frame_does_not_hide_a_visible_one(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    page = FakePage(frames=[_DetachedChallengeFrame(), FakeFrame(url=CHALLENGE_URL, visible=True)])  # type: ignore[list-item]

    assert await solve_challenge_ladder(page) is True


@pytest.mark.asyncio
async def test_a_deployment_without_a_vendor_probe_never_reports_the_page_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(app, "AGENT_FUNCTION", AgentFunction())

    outcome = await solve_challenge(FakePage())

    assert (outcome.status, outcome.page_state) == (ChallengeStatus.ABSENT, "not_rechecked")


@pytest.mark.asyncio
async def test_visible_challenge_frame_keeps_the_turnstile_extension_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Turnstile page must not inherit the hCaptcha image-challenge bound: it would hold a failing
    extension arm open for a minute and a half."""
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    resolve_calls: list[float] = []
    monkeypatch.setattr(
        agent_function,
        "resolve_captcha_solver_extension_timeout",
        lambda _page, default_timeout: resolve_calls.append(default_timeout) or default_timeout,
    )
    page = FakePage(frames=[FakeFrame(url=CHALLENGE_URL, visible=True)])

    assert await solve_challenge_ladder(page, probe_child_frames=True) is True
    assert resolve_calls == [captcha_solver_module._EXTENSION_ARM_TIMEOUT_SECONDS]


# Stand-in for js.hcaptcha.com/1/api.js in invisible mode, measured from the real script before execute():
# .h-captcha is 1264x0, the checkbox iframe display:none, the challenge iframe parked at y=-9999.
_INVISIBLE_HCAPTCHA_API_JS = """(function () {
  var widget = document.querySelector(".h-captcha");
  if (!widget) {
    return;
  }
  var siteKey = widget.getAttribute("data-sitekey");
  var callbackName = widget.getAttribute("data-callback");

  var checkboxFrame = document.createElement("iframe");
  checkboxFrame.setAttribute("aria-hidden", "true");
  checkboxFrame.setAttribute("data-hcaptcha-response", "");
  checkboxFrame.src = "hcaptcha_widget.html#frame=checkbox-invisible";
  checkboxFrame.style.display = "none";
  widget.appendChild(checkboxFrame);

  var response = document.createElement("textarea");
  response.name = "h-captcha-response";
  response.id = "h-captcha-response";
  response.style.display = "none";
  widget.appendChild(response);

  var legacyResponse = document.createElement("textarea");
  legacyResponse.name = "g-recaptcha-response";
  legacyResponse.style.display = "none";
  widget.appendChild(legacyResponse);

  var challengeFrame = document.createElement("iframe");
  challengeFrame.src = "hcaptcha_widget.html#frame=challenge";
  challengeFrame.style.cssText =
    "position:absolute;left:9px;top:-9999px;width:300px;height:150px;border:0;visibility:hidden;";
  document.body.appendChild(challengeFrame);

  window.hcaptcha = {
    execute: function () {
      return new Promise(function (resolve) {
        setTimeout(function () {
          var token = "fixture-invisible-token." + siteKey;
          response.value = token;
          legacyResponse.value = token;
          if (callbackName && typeof window[callbackName] === "function") {
            window[callbackName](token);
          }
          resolve({ response: token });
        }, 300);
      });
    },
    getResponse: function () {
      return response.value;
    },
  };
})();
"""

_INVISIBLE_HCAPTCHA_SITE: dict[str, str] = {
    "/apply.html": """<!DOCTYPE html>
<html><body>
  <form id="application" action="results.html" method="get">
    <label for="full-name">Full name</label>
    <input type="text" id="full-name" name="full-name" autocomplete="off">
    <div class="h-captcha" data-sitekey="10000000-ffff-ffff-ffff-000000000001" data-size="invisible"
         data-callback="onCaptchaToken"></div>
    <button type="button" id="apply-submit">Submit application</button>
  </form>
  <script>
    function onCaptchaToken() { document.getElementById("application").submit(); }
    document.getElementById("apply-submit").addEventListener("click", function () {
      window.hcaptcha.execute();
    });
  </script>
  <script src="hcaptcha/api.js" defer></script>
</body></html>
""",
    "/hcaptcha/api.js": _INVISIBLE_HCAPTCHA_API_JS,
    "/hcaptcha_widget.html": "<!DOCTYPE html><html><body>Verify you are human</body></html>",
    "/results.html": """<!DOCTYPE html>
<html><body><p id="confirmation">Application received.</p></body></html>
""",
}

_UNRENDERED_RECAPTCHA_HTML = """<!DOCTYPE html>
<html><body>
  <form>
    <input id="email" type="email" />
    <div class="g-recaptcha" data-sitekey="6LcFixtureKey"></div>
    <button type="submit">Submit</button>
  </form>
</body></html>
"""

_HIDDEN_V3_BADGE_HTML = """<!DOCTYPE html>
<html><body>
  <form>
    <input id="email" type="email" />
    <button type="submit">Submit</button>
  </form>
  <div class="grecaptcha-badge" style="visibility:hidden;position:fixed;right:0;bottom:14px">
    <iframe title="reCAPTCHA" width="256" height="60"></iframe>
  </div>
</body></html>
"""

_BELOW_THE_FOLD_RECAPTCHA_HTML = """<!DOCTYPE html>
<html><body>
  <form>
    <input id="email" type="email" />
    <div style="height:3000px"></div>
    <div class="g-recaptcha" data-sitekey="6LcFixtureKey" style="width:304px;height:78px;background:#eee"></div>
    <button type="submit">Submit</button>
  </form>
</body></html>
"""

_HIDDEN_THEN_RENDERED_RECAPTCHA_HTML = """<!DOCTYPE html>
<html><body>
  <form>
    <div class="g-recaptcha" data-sitekey="6LcStaleKey" style="display:none"></div>
    <div class="g-recaptcha" data-sitekey="6LcLiveKey" style="width:304px;height:78px;background:#eee"></div>
    <button type="submit">Submit</button>
  </form>
</body></html>
"""

_RENDERED_TURNSTILE_WITH_HIDDEN_HCAPTCHA_HTML = """<!DOCTYPE html>
<html><body>
  <form>
    <div class="cf-turnstile" data-sitekey="0xTESTKEY" style="width:300px;height:65px;background:#eee"></div>
    <div class="h-captcha" data-sitekey="10000000-ffff-ffff-ffff-000000000001" style="display:none"></div>
    <button type="submit">Submit</button>
  </form>
</body></html>
"""


_WIDGET_IN_FRAME_HTML = """<!DOCTYPE html>
<html><body>
  <div class="g-recaptcha" data-sitekey="6LeTEST" style="width:304px;height:78px;background:#eee"></div>
</body></html>
"""
_CROSS_ORIGIN_WIDGET_HOST = "https://widget-host.test"


async def _serve_widget_frame(route: Route) -> None:
    await route.fulfill(status=200, content_type="text/html", body=_WIDGET_IN_FRAME_HTML)


@skip_no_browser
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("frame_src", "token_requested"),
    [("/sign-in-frame.html", True), (f"{_CROSS_ORIGIN_WIDGET_HOST}/sign-in-frame.html", False)],
    ids=["same-origin-frame", "cross-origin-frame"],
)
async def test_browser_recaptcha_in_unmarked_frame_reaches_the_token_request(
    monkeypatch: pytest.MonkeyPatch, frame_src: str, token_requested: bool
) -> None:
    """A reCAPTCHA in a same-origin iframe whose src and title do not name reCAPTCHA never gets a token requested."""
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=None),
            "solve_recaptcha_token": AsyncMock(return_value=True),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    site = {
        "/": f'<!DOCTYPE html><html><body><iframe src="{frame_src}" width="400" height="200"></iframe></body></html>',
        "/sign-in-frame.html": _WIDGET_IN_FRAME_HTML,
    }

    async with challenge_browser_page(site=site, path="/blank", expect_challenge_frame=False) as page:
        await page.context.route(f"{_CROSS_ORIGIN_WIDGET_HOST}/**", _serve_widget_frame)
        await page.goto(f"{FIXTURE_SITE_ORIGIN}/", wait_until="load")
        assert len(page.frames) == 2
        assert await page.locator(captcha_solver_module._RECAPTCHA_MARKER_SELECTOR).count() == 0

        outcome = await solve_challenge(page, organization_id="o_1", probe_child_frames=True)

    if token_requested:
        assert (outcome.status, outcome.arm) == (ChallengeStatus.SOLVED, "token")
    else:
        assert outcome.status is ChallengeStatus.UNSOLVED
        assert not any(attempt.startswith("recaptcha_service") for attempt in outcome.attempts)


@skip_no_browser
@pytest.mark.asyncio
async def test_browser_invisible_hcaptcha_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """An hCaptcha the site loaded in invisible mode and has not executed is not a gate the run must clear."""
    agent_function = _stub_solver_agent(solves=False)
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)

    async with challenge_browser_page(
        site=_INVISIBLE_HCAPTCHA_SITE, path="/apply.html", expect_challenge_frame=False
    ) as page:
        assert await page.locator(captcha_solver_module._CAPTCHA_MARKER_SELECTOR).count() > 0

        assert await solve_challenge_ladder(page) is False

    agent_function.solver_extension_check.assert_not_awaited()
    agent_function.solve_recaptcha_token.assert_not_awaited()


@skip_no_browser
@pytest.mark.asyncio
async def test_browser_invisible_hcaptcha_page_submits_after_the_absent_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The point of the absent verdict: the run goes on to Submit, and the site runs its own invisible
    challenge from there."""
    monkeypatch.setattr(app, "AGENT_FUNCTION", _stub_solver_agent(solves=False))

    async with challenge_browser_page(
        site=_INVISIBLE_HCAPTCHA_SITE, path="/apply.html", expect_challenge_frame=False
    ) as page:
        await page.fill("#full-name", "Sample Applicant")
        assert await solve_challenge_ladder(page) is False

        await page.click("#apply-submit")
        await page.wait_for_url("**/results.html*")

        assert "h-captcha-response=fixture-invisible-token" in page.url
        assert "Application received" in await page.locator("#confirmation").inner_text()


@skip_no_browser
@pytest.mark.asyncio
async def test_browser_unrendered_recaptcha_container_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_function = _stub_solver_agent(solves=False)
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)

    async with challenge_browser_page(_UNRENDERED_RECAPTCHA_HTML, expect_challenge_frame=False) as page:
        assert await page.locator(captcha_solver_module._CAPTCHA_MARKER_SELECTOR).count() > 0

        assert await solve_challenge_ladder(page) is False

    agent_function.solver_extension_check.assert_not_awaited()
    agent_function.solve_recaptcha_token.assert_not_awaited()


@skip_no_browser
@pytest.mark.asyncio
async def test_browser_hidden_recaptcha_badge_is_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    """A hidden v3 badge is a marker the site never shows, so it reads absent and the solver arms stay
    unused; the run goes on to Submit and the site scores it itself."""
    agent_function = _stub_solver_agent(solves=False)
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)

    async with challenge_browser_page(_HIDDEN_V3_BADGE_HTML, expect_challenge_frame=False) as page:
        assert await page.locator(captcha_solver_module._CAPTCHA_MARKER_SELECTOR).count() > 0

        assert await solve_challenge_ladder(page, probe_child_frames=True) is False

    agent_function.solver_extension_check.assert_not_awaited()
    agent_function.solve_recaptcha_token.assert_not_awaited()


@skip_no_browser
@pytest.mark.asyncio
async def test_browser_marker_below_the_fold_is_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """A widget a long form scrolls to is a real gate, so page-level presence must not require the viewport."""
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)

    async with challenge_browser_page(_BELOW_THE_FOLD_RECAPTCHA_HTML, expect_challenge_frame=False) as page:
        assert await solve_challenge_ladder(page) is True

    agent_function.solver_extension_check.assert_awaited_once()


@skip_no_browser
@pytest.mark.asyncio
async def test_browser_rendered_marker_after_a_hidden_one_is_present(monkeypatch: pytest.MonkeyPatch) -> None:
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)

    async with challenge_browser_page(_HIDDEN_THEN_RENDERED_RECAPTCHA_HTML, expect_challenge_frame=False) as page:
        assert await solve_challenge_ladder(page) is True

    agent_function.solver_extension_check.assert_awaited_once()


@skip_no_browser
@pytest.mark.asyncio
async def test_browser_hidden_hcaptcha_beside_a_rendered_turnstile_keeps_the_hcaptcha_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Arm selection reads raw marker counts on purpose: once presence is settled, a page carrying any
    hCaptcha still needs the longer image-challenge bound."""
    agent_function = _stub_solver_agent()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    resolve_calls: list[float] = []
    monkeypatch.setattr(
        agent_function,
        "resolve_captcha_solver_extension_timeout",
        lambda _page, default_timeout: resolve_calls.append(default_timeout) or default_timeout,
    )

    async with challenge_browser_page(
        _RENDERED_TURNSTILE_WITH_HIDDEN_HCAPTCHA_HTML, expect_challenge_frame=False
    ) as page:
        assert await solve_challenge_ladder(page) is True

    assert resolve_calls == [captcha_solver_module._HCAPTCHA_ARM_TIMEOUT_SECONDS]


_IMAGE_CAPTCHA_ANSWER = "XK7Q"
_IMAGE_CAPTCHA_SITE = {
    "/form.html": """<!DOCTYPE html>
<html><body>
  <form action="/next" method="get">
    <img id="captcha-img" alt="captcha" width="120" height="40"
      src="data:image/svg+xml;utf8,<svg xmlns='http://www.w3.org/2000/svg' width='120' height='40'><text x='10' y='28'>XK7Q</text></svg>" />
    <input id="captcha-text" name="answer" value="old" />
    <button id="submit" type="submit">Submit</button>
  </form>
</body></html>
""",
}


async def _check_image_captcha_answer(route: Route) -> None:
    answer = parse_qs(urlparse(route.request.url).query).get("answer", [""])[0]
    if answer == _IMAGE_CAPTCHA_ANSWER:
        await route.fulfill(status=200, content_type="text/html", body="<p id='welcome'>Welcome</p>")
        return
    await route.fulfill(status=403, content_type="text/html", body="<p id='rejected'>Wrong code</p>")


@skip_no_browser
@pytest.mark.asyncio
@pytest.mark.parametrize(("ocr_text", "admitted"), [(_IMAGE_CAPTCHA_ANSWER, True), ("WRONG", False)])
async def test_browser_image_arm_reaches_the_next_page_only_with_the_right_text(
    monkeypatch: pytest.MonkeyPatch,
    ocr_text: str,
    admitted: bool,
) -> None:
    agent_function = OcrRecordingAgentFunction(ocr_text)
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)

    async with challenge_browser_page(
        site=_IMAGE_CAPTCHA_SITE, path="/form.html", expect_challenge_frame=False
    ) as page:
        await page.context.route(f"{FIXTURE_SITE_ORIGIN}/next**", _check_image_captcha_answer)
        recording_page = RecordingPage(page)

        await _run_block_code(
            f"{_IMAGE_ARM_CODE}\nawait page.click('#submit')\nawait page.wait_for_url('**/next?**')",
            recording_page,
        )

        assert parse_qs(urlparse(page.url).query)["answer"] == [ocr_text]
        assert await page.locator("#welcome").count() == (1 if admitted else 0)
        assert agent_function.images[0].startswith(b"\x89PNG")
        actions = recording_page.recorded_actions()
        assert [action.action_type for action in actions][:3] == [
            ActionType.SOLVE_CAPTCHA,
            ActionType.INPUT_TEXT,
            ActionType.CLICK,
        ]


_SIGN_IN_FORM = '<form><input name="email"><input type="password"></form>'


@skip_no_browser
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("html", "failure_tab_html", "page_title", "sign_in"),
    [
        (_SIGN_IN_FORM, None, "Orders", True),
        (_SIGN_IN_FORM, None, "Enter your password", True),
        ("<p>Orders</p>", _SIGN_IN_FORM, "Orders", True),
        (_SIGN_IN_FORM, "<p>Orders</p>", "Orders", False),
        ('<form><input autocomplete="one-time-code"></form>', None, "Orders", False),
        (
            '<form><input type="password" autocomplete="new-password"><input type="password"></form>',
            None,
            "Orders",
            False,
        ),
        ('<form><input name="email"><input type="password" style="display:none"></form>', None, "Orders", False),
    ],
)
async def test_failure_on_a_sign_in_form_is_recorded_without_changing_any_other_category(
    monkeypatch: pytest.MonkeyPatch, html: str, failure_tab_html: str | None, page_title: str, sign_in: bool
) -> None:
    now = datetime.now(timezone.utc)
    block = CodeBlock(
        label="code_1",
        code="await page.click('#orders')",
        output_parameter=OutputParameter(
            parameter_type=ParameterType.OUTPUT,
            key="code_1_output",
            output_parameter_id="op_code",
            workflow_id="w_test",
            created_at=now,
            modified_at=now,
        ),
    )
    monkeypatch.setattr(block, "_capture_failure_evidence", AsyncMock())
    context = WorkflowRunContext(
        workflow_title="wf",
        workflow_id="w_test",
        workflow_permanent_id="wpid_test",
        workflow_run_id="wr_test",
        aws_client=MagicMock(),
    )
    reason = (
        "Failed to execute code block. Reason: TimeoutError: Locator.click: Timeout 1500ms exceeded.\n"
        f'Call log:\n  - waiting for locator("#orders")\n\nPage title: {page_title}'
    )

    async def build_failure() -> BlockResult:
        return await block.build_block_result(success=False, failure_reason=reason, status=BlockStatus.failed)

    async with challenge_browser_page(html, expect_challenge_frame=False) as page:
        failure_tab = None
        if failure_tab_html is not None:
            failure_tab = await page.context.new_page()
            await failure_tab.set_content(failure_tab_html)
        result = await block._resolve_failure_with_heal(
            authored_code=None,
            code_failure_reason=None,
            exception=PlaywrightTimeoutError("timeout"),
            failing_line=1,
            build_failure_result=build_failure,
            classification=HealClassification(healable=False, skip_reason=HealSkipReason.unclassifiable),
            recorder=SimpleNamespace(finalize=AsyncMock()),
            workflow_run_context=context,
            workflow_run_id="wr_test",
            workflow_run_block_id="wrb_test",
            organization_id="o_test",
            browser_session_id=None,
            page=page,
            sign_in_form_visible=await page_shows_sign_in_form(failure_tab or page),
        )

    run_status, run_reason, run_category = WorkflowService._resolve_block_terminal_outcome(
        block=block, block_result=result
    )
    assert result.output_parameter_value is None
    if not sign_in:
        assert run_category is None
        return
    assert run_status is not None and run_category is not None
    assert (run_category[-1]["category"], run_category[-1]["reason_code"]) == (
        "WRONG_PAGE_STATE",
        "sign_in_form_visible",
    )
    # Decisions, attribution and run tags read these entries (ADR 0028), so they must be what the run records today.
    assert run_category[:-1] == WorkflowService._classify_workflow_terminal_failure(run_status, run_reason)
    assert ("AUTH_FAILURE" in {entry["category"] for entry in run_category}) is (page_title == "Enter your password")


_API2_ANCHOR = "https://www.google.com/recaptcha/api2/anchor?ar=1&k=key-a&size="
_ENTERPRISE_ANCHOR = "https://www.recaptcha.net/recaptcha/enterprise/anchor?ar=1&k=key-a&size="


@pytest.mark.parametrize(
    ("anchor_url", "expected"),
    (
        (_API2_ANCHOR + "normal", "recaptcha_v2_checkbox"),
        (_ENTERPRISE_ANCHOR + "compact", "recaptcha_enterprise"),
        ("https://www.google.com/recaptcha/api2/anchor?k=key-a", "unknown"),
    ),
)
@pytest.mark.asyncio
async def test_the_anchor_arm_reports_the_variant_of_the_frame_it_clicked(
    monkeypatch: pytest.MonkeyPatch, anchor_url: str, expected: str
) -> None:
    agent_function = type(
        "AgentFunctionStub",
        (AgentFunction,),
        {
            "solver_extension_check": AsyncMock(return_value=None),
            "solve_recaptcha_token": AsyncMock(return_value=False),
        },
    )()
    monkeypatch.setattr(app, "AGENT_FUNCTION", agent_function)
    parent_frame = FakePage(token_values=["", "opaque-token"])
    frame = FakeFrame(url=anchor_url, anchor=FakeLocator(count=1), parent_frame=parent_frame)

    outcome = await solve_challenge(FakePage(recaptcha=True, frames=[frame]))

    assert (outcome.status, outcome.arm, outcome.recaptcha_target) == (
        ChallengeStatus.SOLVED,
        "recaptcha_anchor_frame",
        expected,
    )
    assert set(outcome.receipt()) == {"status", "vendor", "arm", "page_state", "attempts", "unread"}

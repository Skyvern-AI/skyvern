from __future__ import annotations

import asyncio
import base64
import functools
from collections.abc import Callable, Iterator
from io import BytesIO
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from structlog.testing import capture_logs

from skyvern.exceptions import FailedToTakeScreenshot, ScreenshotTargetClosed
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.settings_manager import SettingsManager
from skyvern.webeye.browser_runtime_events import BrowserRuntimeLogContext, browser_runtime_log_context
from skyvern.webeye.real_browser_state import RealBrowserState
from skyvern.webeye.utils import page as page_module
from skyvern.webeye.utils.page import ScreenshotMode, SkyvernFrame
from tests.unit.forge_log_capture import capture_runtime_logs
from tests.unit.scoped_asyncio import ScopedAsyncio


@pytest.fixture(autouse=True)
def capture_context(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(SettingsManager.get_settings(), "BROWSER_CURSOR_VISUALIZATION", False)
    with skyvern_context.scoped(SkyvernContext()):
        yield


@pytest.fixture
def page(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    with BytesIO() as buffer, Image.new("RGB", (80, 60), (20, 70, 180)) as image:
        image.save(buffer, format="PNG")
        png = buffer.getvalue()
    page = MagicMock(spec=Page)
    page.url = "https://example.test/private?token=synthetic-secret"
    page.viewport_size = {"width": 80, "height": 60}
    page.is_closed.return_value = False
    page.context.browser.browser_type.name = "chromium"
    page.wait_for_load_state = AsyncMock()
    page.screenshot = AsyncMock(return_value=png)
    session = AsyncMock()

    async def send(method: str, params: dict[str, Any]) -> dict[str, Any]:
        if method == "Runtime.evaluate":
            return {"result": {"value": {"deviceScaleFactor": 1, "viewportScale": 1}}}
        return {"data": base64.b64encode(png).decode()}

    session.send.side_effect = send
    page.context.new_cdp_session = AsyncMock(return_value=session)
    frame = MagicMock(spec=SkyvernFrame)
    frame.get_scroll_x_y = AsyncMock(return_value=(11, 22))
    frame.is_window_scrollable = AsyncMock(return_value=True)
    frame.get_scroll_width_and_height = AsyncMock(return_value=(80, 120))
    frame.scroll_to_top = AsyncMock(return_value=0)
    frame.scroll_to_next_page = AsyncMock(side_effect=[30, 60])
    monkeypatch.setattr(SkyvernFrame, "create_instance", AsyncMock(return_value=frame))
    return page


def runtime_events(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [entry for entry in logs if "browser_runtime_event" in entry]


@pytest.mark.asyncio
@pytest.mark.parametrize("identity", ["workflow", "task", "session", "missing"])
@pytest.mark.parametrize("organization_id", ["org-owner", None])
async def test_entry_identity_snapshot_survives_ambient_changes_and_log_processor(
    page: MagicMock, identity: str, organization_id: str | None
) -> None:
    owner = SkyvernContext(
        workflow_run_id="workflow-owner" if identity == "workflow" else None,
        task_id="task-owner" if identity == "task" else None,
        browser_session_id="session-owner" if identity != "missing" else None,
        run_id="must-not-promote",
        organization_id=organization_id,
    )
    unrelated = SkyvernContext(
        workflow_run_id="unrelated-workflow", run_id="unrelated-run", organization_id="unrelated-org"
    )
    listener_context, listener = MagicMock(), MagicMock()
    unrelated.download_popup_context_listeners["unrelated-task"] = [(listener_context, listener)]

    async def fail(**kwargs: Any) -> bytes:
        skyvern_context.set(unrelated)
        raise ValueError("private exception data")

    page.screenshot.side_effect = fail
    with skyvern_context.scoped(owner), capture_runtime_logs() as logs:
        with pytest.raises(FailedToTakeScreenshot):
            await SkyvernFrame.take_scrolling_screenshot(page, scrolling_number=0)
        assert skyvern_context.current() is unrelated
        assert unrelated.download_popup_context_listeners["unrelated-task"] == [(listener_context, listener)]
        listener_context.remove_listener.assert_not_called()
    events = runtime_events(logs)
    assert len(events) == 1
    event = events[0]
    assert runtime_events(owner.log) == [{key: value for key, value in event.items() if key != "log_level"}]
    assert runtime_events(unrelated.log) == []
    assert event["workflow_run_id"] == owner.workflow_run_id
    assert event["task_id"] == owner.task_id
    assert event["browser_session_id"] == owner.browser_session_id
    assert event.get("organization_id") == organization_id
    assert set(event) == {
        "msg",
        "log_level",
        "env",
        "version",
        "browser_runtime_event",
        "workflow_run_id",
        "task_id",
        "browser_session_id",
        "outcome",
        "screenshot_phase",
        "timeout_ms",
        "elapsed_ms",
    } | ({"organization_id"} if organization_id is not None else set())
    assert "private" not in str(event) and "unrelated" not in str(event) and "must-not-promote" not in str(event)


@pytest.mark.asyncio
async def test_concurrent_bound_contexts_do_not_share_identity(page: MagicMock) -> None:
    entered = 0
    all_entered = asyncio.Event()
    owners = [
        SkyvernContext(
            workflow_run_id="workflow-first", browser_session_id="session-first", organization_id="org-first"
        ),
        SkyvernContext(task_id="task-second", browser_session_id="session-second", organization_id="org-second"),
    ]
    contexts = []
    for owner in owners:
        with skyvern_context.scoped(owner):
            contexts.append(BrowserRuntimeLogContext.current())
    contexts.append(BrowserRuntimeLogContext())
    ambient = SkyvernContext(workflow_run_id="ambient", organization_id="unrelated-org")

    async def fail(**kwargs: Any) -> bytes:
        nonlocal entered
        entered += 1
        if entered == 3:
            all_entered.set()
        await all_entered.wait()
        raise ValueError("capture failed")

    page.screenshot.side_effect = fail

    async def capture(context: BrowserRuntimeLogContext) -> None:
        with browser_runtime_log_context(context), pytest.raises(FailedToTakeScreenshot):
            await SkyvernFrame.take_scrolling_screenshot(page, scrolling_number=0)

    with (
        skyvern_context.scoped(ambient),
        capture_runtime_logs() as logs,
    ):
        await asyncio.gather(*(capture(context) for context in contexts))
    events = runtime_events(logs)
    assert len(events) == 3
    assert {(e["workflow_run_id"], e["task_id"], e["browser_session_id"]) for e in events} == {
        ("workflow-first", None, "session-first"),
        (None, "task-second", "session-second"),
        (None, None, None),
    }
    assert {(e["browser_session_id"], e.get("organization_id")) for e in events} == {
        ("session-first", "org-first"),
        ("session-second", "org-second"),
        (None, None),
    }
    assert runtime_events(ambient.log) == []
    for owner in owners:
        persisted = runtime_events(owner.log)
        assert len(persisted) == 1
        event = next(event for event in events if event["browser_session_id"] == owner.browser_session_id)
        assert persisted[0] == {key: value for key, value in event.items() if key != "log_level"}


@pytest.mark.asyncio
async def test_final_fallback_error_determines_outcome(page: MagicMock) -> None:
    final_error = PermissionError("private persistence failure")
    page.context.new_cdp_session.side_effect = RuntimeError("rescue unavailable")
    page.screenshot.side_effect = [PlaywrightTimeoutError("initial timeout"), final_error]
    with capture_logs() as logs, pytest.raises(FailedToTakeScreenshot) as raised:
        await SkyvernFrame.take_scrolling_screenshot(page, mode=ScreenshotMode.LITE, scrolling_number=1)
    assert raised.value.__cause__ is final_error
    assert [entry["outcome"] for entry in runtime_events(logs)] == ["other_error"]


@pytest.mark.asyncio
async def test_suppressed_scroll_restore_timeout_is_still_success(page: MagicMock) -> None:
    frame = await SkyvernFrame.create_instance(page)
    frame.safe_scroll_to_x_y.side_effect = TimeoutError("restore deadline")
    with capture_logs() as logs:
        result = await SkyvernFrame.take_scrolling_screenshot(page, mode=ScreenshotMode.LITE, scrolling_number=1)
    assert result.startswith(page_module._PNG_SIGNATURE)
    assert runtime_events(logs) == []


def _viewport_capture(png: bytes, *, frames: int, then: Callable[..., Any]) -> Callable[..., Any]:
    """``page.screenshot`` that answers the first ``frames`` viewport captures, then defers to ``then``."""
    answered = 0

    async def screenshot(**kwargs: Any) -> bytes:
        nonlocal answered
        if not kwargs["full_page"] and answered < frames:
            answered += 1
            return png
        return await then(**kwargs)

    return screenshot


def _controlled_capture_timeout(monkeypatch: pytest.MonkeyPatch) -> asyncio.Timeout:
    # Use the real capture timeout, but leave it disarmed until the scripted viewport reaches the target.
    deadline = asyncio.timeout(None)
    monkeypatch.setattr(page_module, "asyncio", ScopedAsyncio(timeout_at=lambda _: deadline))

    async def capture_viewport(page: Page, full_page: bool, **kwargs: Any) -> bytes:
        if full_page:
            pytest.fail("Unexpected full-page fallback before the scripted viewport")
        return await page.screenshot(full_page=full_page)

    # Keep the outer deadline and viewport result/error mapping. Bypass the driver's separate per-frame clock.
    monkeypatch.setattr(page_module, "_page_screenshot_helper", capture_viewport)
    return deadline


def _stall(entered: asyncio.Event, *, deadline: asyncio.Timeout | None = None) -> Callable[..., Any]:
    async def stall(**kwargs: Any) -> bytes:
        entered.set()
        if deadline is not None:
            deadline.reschedule(asyncio.get_running_loop().time())
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    return stall


@pytest.mark.asyncio
@pytest.mark.parametrize("frames_before_stall", [1, 2])
async def test_post_action_screenshot_keeps_captured_viewports_at_its_own_deadline(
    page: MagicMock, monkeypatch: pytest.MonkeyPatch, frames_before_stall: int
) -> None:
    frame = await SkyvernFrame.create_instance(page)
    frame.scroll_to_next_page.side_effect = [30, 60, 90]
    deadline = _controlled_capture_timeout(monkeypatch)
    entered = asyncio.Event()
    page.screenshot.side_effect = _viewport_capture(
        page.screenshot.return_value, frames=frames_before_stall, then=_stall(entered, deadline=deadline)
    )
    monkeypatch.setattr(
        SkyvernFrame,
        "take_scrolling_screenshot",
        staticmethod(functools.partial(SkyvernFrame.take_scrolling_screenshot, timeout=150)),
    )
    state = RealBrowserState(pw=MagicMock(), browser_context=page.context)
    monkeypatch.setattr(state, "get_working_page", AsyncMock(return_value=page))
    with capture_logs() as logs:
        png = await state.take_post_action_screenshot(scrolling_number=3)
    assert entered.is_set()
    assert deadline.expired()
    with Image.open(BytesIO(png)) as image:
        assert image.size == (80, 60 + 30 * (frames_before_stall - 1))
    [partial] = [entry for entry in logs if entry.get("incomplete_reason") == "capture_timeout"]
    assert partial["frame_count"] == frames_before_stall
    assert partial["scroll_positions"] == [0, 30][:frames_before_stall]
    assert [entry["outcome"] for entry in runtime_events(logs)] == ["timeout"]


def _solid_png(color: tuple[int, int, int], size: tuple[int, int] = (80, 60)) -> bytes:
    with BytesIO() as buffer, Image.new("RGB", size, color) as image:
        image.save(buffer, format="PNG")
        return buffer.getvalue()


_RED, _GREEN, _BLUE = (200, 0, 0), (0, 200, 0), (0, 0, 200)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "third_position,third_frame",
    [
        pytest.param(5, _solid_png(_BLUE), id="scrolls_backward"),
        pytest.param(200, _solid_png(_BLUE), id="leaves_a_gap"),
        pytest.param(80, _solid_png(_BLUE, (80, 50)), id="changes_size"),
    ],
)
async def test_post_action_timeout_keeps_the_prefix_before_an_unsafe_seam(
    page: MagicMock, monkeypatch: pytest.MonkeyPatch, third_position: int, third_frame: bytes
) -> None:
    frame = await SkyvernFrame.create_instance(page)
    frame.scroll_to_next_page.side_effect = [40, third_position, 400]
    frames = iter([_solid_png(_RED), _solid_png(_GREEN), third_frame])
    deadline = _controlled_capture_timeout(monkeypatch)
    entered = asyncio.Event()
    stall = _stall(entered, deadline=deadline)

    async def screenshot(**kwargs: Any) -> bytes:
        return next(frames, None) or await stall(**kwargs)

    page.screenshot.side_effect = screenshot
    monkeypatch.setattr(
        SkyvernFrame,
        "take_scrolling_screenshot",
        staticmethod(functools.partial(SkyvernFrame.take_scrolling_screenshot, timeout=150)),
    )
    state = RealBrowserState(pw=MagicMock(), browser_context=page.context)
    monkeypatch.setattr(state, "get_working_page", AsyncMock(return_value=page))
    with capture_logs() as logs:
        png = await state.take_post_action_screenshot(scrolling_number=4)
    assert entered.is_set()
    assert deadline.expired()
    with Image.open(BytesIO(png)) as image:
        rgb = image.convert("RGB")
    assert rgb.size == (80, 100)
    assert rgb.getpixel((0, 0)) == rgb.getpixel((79, 59)) == _RED
    assert rgb.getpixel((0, 60)) == rgb.getpixel((79, 99)) == _GREEN
    [partial] = [entry for entry in logs if entry.get("incomplete_reason") == "capture_timeout"]
    assert partial["frame_count"] == 3
    assert partial["retained_frame_count"] == 2
    assert partial["scroll_positions"] == [0, 40, third_position]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "corrupt_frame",
    [pytest.param(b"not-a-png", id="unreadable"), pytest.param(_solid_png(_BLUE)[:60], id="truncated")],
)
async def test_post_action_timeout_with_a_corrupt_later_frame_still_raises(
    page: MagicMock, monkeypatch: pytest.MonkeyPatch, corrupt_frame: bytes
) -> None:
    frame = await SkyvernFrame.create_instance(page)
    frame.scroll_to_next_page.side_effect = [40, 5, 400]
    frames = iter([_solid_png(_RED), _solid_png(_GREEN), corrupt_frame])
    deadline = _controlled_capture_timeout(monkeypatch)
    entered = asyncio.Event()
    stall = _stall(entered, deadline=deadline)

    async def screenshot(**kwargs: Any) -> bytes:
        return next(frames, None) or await stall(**kwargs)

    page.screenshot.side_effect = screenshot
    with pytest.raises(TimeoutError):
        await SkyvernFrame.take_scrolling_screenshot(
            page, mode=ScreenshotMode.LITE, scrolling_number=4, timeout=150, keep_partial_on_timeout=True
        )
    assert entered.is_set()
    assert deadline.expired()


@pytest.mark.asyncio
@pytest.mark.parametrize("keep_partial,frames", [(False, 2), (True, 0)])
async def test_default_and_frameless_scrolling_screenshot_timeouts_still_raise(
    page: MagicMock, monkeypatch: pytest.MonkeyPatch, keep_partial: bool, frames: int
) -> None:
    frame = await SkyvernFrame.create_instance(page)
    frame.scroll_to_next_page.side_effect = [30, 60, 90]
    deadline = _controlled_capture_timeout(monkeypatch)
    entered = asyncio.Event()
    page.screenshot.side_effect = _viewport_capture(
        page.screenshot.return_value, frames=frames, then=_stall(entered, deadline=deadline)
    )
    with pytest.raises(TimeoutError):
        await SkyvernFrame.take_scrolling_screenshot(
            page, mode=ScreenshotMode.LITE, scrolling_number=3, timeout=100, keep_partial_on_timeout=keep_partial
        )
    assert entered.is_set()
    assert deadline.expired()


@pytest.mark.asyncio
async def test_complete_capture_is_unchanged_when_keeping_partials(page: MagicMock) -> None:
    frame = await SkyvernFrame.create_instance(page)
    frame.scroll_to_next_page.side_effect = [30, 60, 30, 60]
    default = await SkyvernFrame.take_scrolling_screenshot(page, mode=ScreenshotMode.LITE, scrolling_number=2)
    with capture_logs() as logs:
        kept = await SkyvernFrame.take_scrolling_screenshot(
            page, mode=ScreenshotMode.LITE, scrolling_number=2, keep_partial_on_timeout=True
        )
    assert kept == default
    assert not [entry for entry in logs if "incomplete_reason" in entry]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["external_cancel", "deadline_cancel_collision", "caller_deadline"])
async def test_foreign_cancellation_never_becomes_a_partial_screenshot(
    page: MagicMock, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    frame = await SkyvernFrame.create_instance(page)
    frame.scroll_to_next_page.side_effect = [30, 60, 90]
    deadline = _controlled_capture_timeout(monkeypatch)
    entered = asyncio.Event()
    png = page.screenshot.return_value

    async def collide(**kwargs: Any) -> bytes:
        loop = asyncio.get_running_loop()
        task = asyncio.current_task()
        assert task is not None
        # Queue both cancellations before the capture resumes from the stalled second viewport.
        deadline.reschedule(loop.time())
        loop.call_soon(task.cancel)
        return await _stall(entered)(**kwargs)

    capture = functools.partial(
        SkyvernFrame.take_scrolling_screenshot,
        page,
        mode=ScreenshotMode.LITE,
        scrolling_number=3,
        keep_partial_on_timeout=True,
    )
    if stop == "caller_deadline":
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(None) as caller_deadline:
                page.screenshot.side_effect = _viewport_capture(
                    png, frames=1, then=_stall(entered, deadline=caller_deadline)
                )
                await capture(timeout=5000)
        assert caller_deadline.expired()
    else:
        then = collide if stop == "deadline_cancel_collision" else _stall(entered)
        page.screenshot.side_effect = _viewport_capture(png, frames=1, then=then)
        task = asyncio.create_task(capture(timeout=20 if stop == "deadline_cancel_collision" else 5000))
        await asyncio.wait_for(entered.wait(), timeout=2)
        if stop == "external_cancel":
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
    assert entered.is_set()
    assert deadline.expired() == (stop == "deadline_cancel_collision")


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["target_closed", "malformed_frame"])
async def test_keeping_partials_preserves_target_closed_and_stitch_failures(
    page: MagicMock, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    frame = await SkyvernFrame.create_instance(page)
    frame.scroll_to_next_page.side_effect = [30, 60, 90]
    deadline = _controlled_capture_timeout(monkeypatch)
    entered = asyncio.Event()
    if failure == "target_closed":

        async def closed(**kwargs: Any) -> bytes:
            entered.set()
            raise PlaywrightError("Target page, context or browser has been closed")

        page.screenshot.side_effect = _viewport_capture(page.screenshot.return_value, frames=1, then=closed)
        expected: type[Exception] = ScreenshotTargetClosed
    else:
        page.screenshot.side_effect = _viewport_capture(b"not-a-png", frames=1, then=_stall(entered, deadline=deadline))
        expected = TimeoutError
    with pytest.raises(expected):
        await SkyvernFrame.take_scrolling_screenshot(
            page, mode=ScreenshotMode.LITE, scrolling_number=3, timeout=150, keep_partial_on_timeout=True
        )
    assert entered.is_set()
    assert deadline.expired() == (failure == "malformed_frame")


@pytest.mark.asyncio
async def test_a_timeout_that_is_not_the_capture_deadline_keeps_raising(
    page: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    frame = await SkyvernFrame.create_instance(page)
    frame.scroll_to_next_page.side_effect = [30, 60, 90]
    png = page.screenshot.return_value
    viewports = 0

    # A pinned engine re-raises non-engine errors raw, so the full-page fallback can surface a builtin TimeoutError.
    async def capture(**kwargs: Any) -> bytes:
        nonlocal viewports
        if kwargs.get("full_page"):
            raise TimeoutError("fallback's own timeout")
        viewports += 1
        if viewports == 1:
            return png
        raise PlaywrightError("viewport capture failed")

    monkeypatch.setattr(page_module, "_current_viewpoint_screenshot_helper", capture)
    with pytest.raises(TimeoutError, match="fallback's own timeout"):
        await SkyvernFrame.take_scrolling_screenshot(
            page, mode=ScreenshotMode.LITE, scrolling_number=3, timeout=5000, keep_partial_on_timeout=True
        )

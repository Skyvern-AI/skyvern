"""Tests for the per-action screenshot sink in ``CodeBlockActionRecording``.

The sink is awaited inside the user's own call chain (``_Recorder``'s ``finally``), so its
timeout is charged to ``CODE_BLOCK_EXECUTION_TIMEOUT_SECONDS`` on the failure path — a hung
page must degrade fast, and must never change the block outcome.

OSS-synced: synthetic ids and example.* placeholders only.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import time
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Awaitable, Callable
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image
from playwright.async_api import CDPSession
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page
from playwright.async_api import TimeoutError as PlaywrightTimeoutError
from playwright.async_api import async_playwright
from structlog.testing import capture_logs

from skyvern.config import settings
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now
from skyvern.forge.sdk.db.utils import hydrate_action
from skyvern.forge.sdk.schemas.tasks import TaskStatus
from skyvern.forge.sdk.workflow.models.block import CodeBlock
from skyvern.forge.sdk.workflow.models.code_block_recorder import (
    RECORDED_FAILURE_RESPONSE_MAX_CHARS,
    PendingAction,
    RecordingPage,
)
from skyvern.forge.sdk.workflow.models.code_block_recording import (
    MAX_CONTROL_ENDPOINT_PROBES,
    CodeBlockActionRecording,
)
from skyvern.forge.sdk.workflow.models.parameter import OutputParameter, ParameterType
from skyvern.webeye.actions.actions import (
    Action,
    ActionStatus,
    ActionType,
    ClickAction,
    GotoUrlAction,
    SelectOption,
    SelectOptionAction,
)
from skyvern.webeye.browser_engine import BrowserEngineSelection
from skyvern.webeye.utils import page as page_module
from skyvern.webeye.utils.page import SkyvernFrame
from tests.unit.conftest import (
    MARKER_RGB,
    chromium_context,
    never_answering_origin,
    open_marker_page,
    png_background_colors,
    requires_chromium,
    screenshot_stalls_until_its_own_timeout,
    skycdp_engine_selection,
)
from tests.unit.fake_workflow_run_context import FakeWorkflowRunContext
from tests.unit.helpers import make_action_row

_RECORDING_PATH = "skyvern.forge.sdk.workflow.models.code_block_recording.app"
_RECORDING_MODULE = "skyvern.forge.sdk.workflow.models.code_block_recording"


def _code_block() -> CodeBlock:
    now = datetime.now(timezone.utc)
    output_parameter = OutputParameter(
        parameter_type=ParameterType.OUTPUT,
        key="sink_output",
        description="sink test output",
        output_parameter_id="op_sink",
        workflow_id="w_sink",
        created_at=now,
        modified_at=now,
    )
    return CodeBlock(label="sink_block", code="value = 'ok'", output_parameter=output_parameter)


def _recording(
    page: Page | SimpleNamespace, engine_selection: BrowserEngineSelection | None = None
) -> CodeBlockActionRecording:
    recording = CodeBlockActionRecording(
        code_block=_code_block(),
        page=page,  # type: ignore[arg-type]
        workflow_run_id="wr_1",
        workflow_run_block_id="wrb_1",
        organization_id="o_1",
        workflow_run_context=FakeWorkflowRunContext(values={}, secrets={}),
        engine_selection=engine_selection,
    )
    recording._recording_enabled = True
    recording._task = SimpleNamespace(task_id="tsk_1")
    recording._step = SimpleNamespace(step_id="stp_1", order=0)
    recording._workflow_run_block = SimpleNamespace(workflow_run_block_id="wrb_1")
    return recording


@pytest.mark.asyncio
async def test_drag_to_unwraps_destination_and_records_drag() -> None:
    source = SimpleNamespace(drag_to=AsyncMock())
    destination = SimpleNamespace()
    page = SimpleNamespace(
        url="https://example.com/",
        locator=MagicMock(side_effect=[source, destination]),
        on=MagicMock(),
    )
    actions: list[Action] = []

    async def capture(action: Action) -> None:
        actions.append(action)

    recording_page = RecordingPage(page, on_action=capture)

    await recording_page.locator("#card").drag_to(recording_page.locator("#column"))

    source.drag_to.assert_awaited_once_with(destination)
    assert [action.action_type for action in actions] == [ActionType.DRAG]


@pytest.mark.asyncio
async def test_capture_failure_still_persists_the_action_and_reports_page_state() -> None:
    # The screenshot is the only thing lost: the timeline row must still be written, and the
    # warning must say whether the page was already closed or merely hung (the two are
    # indistinguishable from the Playwright TimeoutError alone).
    page = SimpleNamespace(
        url="https://example.com/",
        screenshot=AsyncMock(side_effect=TimeoutError("Page.screenshot: Timeout exceeded")),
        is_closed=lambda: True,
    )
    upsert = AsyncMock()

    with (
        patch(f"{_RECORDING_PATH}.DATABASE.workflow_params.upsert_recorded_action", upsert),
        capture_logs() as logs,
    ):
        await _recording(page)._recorded_action_sink(Action(action_type=ActionType.CLICK))

    upsert.assert_awaited_once()
    warning = next(log for log in logs if log["event"] == "Code block screenshot capture failed")
    assert warning["page_closed"] is True


@pytest.mark.asyncio
async def test_a_secret_straddling_the_response_bound_is_masked_whole() -> None:
    # The masker matches secret values by exact substring, so the recorded failure text has to be
    # masked before it is bounded or the cut leaves an unmatchable fragment on the persisted row.
    secret = "sk-live-" + "z" * 52
    prefix = "Locator.click: Timeout exceeded. Call log: "
    message = prefix.ljust(RECORDED_FAILURE_RESPONSE_MAX_CHARS - 30, "-") + secret + " intercepts pointer events"
    assert secret not in message[:RECORDED_FAILURE_RESPONSE_MAX_CHARS]
    assert secret[:30] in message[:RECORDED_FAILURE_RESPONSE_MAX_CHARS]

    page = SimpleNamespace(
        url="https://example.com/",
        screenshot=AsyncMock(return_value=b"png"),
        is_closed=lambda: False,
        goto=AsyncMock(side_effect=RuntimeError(message)),
    )
    recording = _recording(page)
    recording._workflow_run_context.secrets = {"api_token": secret}
    recording.recording_page = RecordingPage(page, on_action=recording._recorded_action_sink)
    upsert = AsyncMock()

    with (
        patch(f"{_RECORDING_PATH}.DATABASE.workflow_params.upsert_recorded_action", upsert),
        patch(f"{_RECORDING_PATH}.ARTIFACT_MANAGER.create_workflow_run_block_artifact", AsyncMock()),
        pytest.raises(RuntimeError),
    ):
        await recording.recording_page.goto("https://example.com/next")

    persisted = upsert.await_args.args[0]
    assert len(persisted.response) == RECORDED_FAILURE_RESPONSE_MAX_CHARS
    assert "sk-live" not in persisted.response
    assert "Locator.click: Timeout exceeded." in persisted.response


@pytest.mark.asyncio
async def test_synthetic_failure_row_is_masked_before_it_is_bounded() -> None:
    secret = "sk-live-" + "z" * 52
    action = Action(
        action_type=ActionType.NULL_ACTION,
        status=ActionStatus.failed,
        response="Failed to execute code block. Reason: ".ljust(RECORDED_FAILURE_RESPONSE_MAX_CHARS - 30, "-") + secret,
    )
    page = SimpleNamespace(
        url="https://example.com/", screenshot=AsyncMock(return_value=b"png"), is_closed=lambda: False
    )
    recording = _recording(page)
    recording._workflow_run_context.secrets = {"api_token": secret}
    upsert = AsyncMock()

    with patch(f"{_RECORDING_PATH}.DATABASE.workflow_params.upsert_recorded_action", upsert):
        await recording._persist_action(action, recording._remember_action_metadata(action))

    persisted = upsert.await_args.args[0]
    assert len(persisted.response) <= RECORDED_FAILURE_RESPONSE_MAX_CHARS
    assert "sk-live" not in persisted.response


@pytest.mark.asyncio
async def test_parameter_redaction_preserves_trusted_metadata_and_logs_safely() -> None:
    def redact(value: Any, parameters: dict[str, Any]) -> Any:
        assert parameters == {
            "zero": 0,
            "disabled": False,
            "enabled": True,
            "derived": "sk-derived-secret",
        }
        if isinstance(value, dict):
            return {key: redact(item, parameters) for key, item in value.items()}
        if isinstance(value, list):
            return [redact(item, parameters) for item in value]
        if isinstance(value, bool | int) and value in {0, 1}:
            return "[redacted]"
        if isinstance(value, str):
            return value.replace("sk-derived-secret", "[redacted]").replace("0", "[redacted]")
        return value

    page = SimpleNamespace(
        url="https://example.com/",
        screenshot=AsyncMock(side_effect=TimeoutError("Page.screenshot: Timeout exceeded")),
        is_closed=lambda: False,
    )
    recording = _recording(page)
    recording.set_redaction_parameters({"zero": 0, "disabled": False, "enabled": True, "derived": "sk-derived-secret"})
    action = SelectOptionAction(
        action_id="act_0_trusted",
        source_action_id="source_0_trusted",
        action_type=ActionType.SELECT_OPTION,
        status=ActionStatus.completed,
        action_order=0,
        element_id="select_0",
        option=SelectOption(index=0),
        started_at=datetime(2026, 8, 15, 2, 5, 40, tzinfo=timezone.utc),
        finished_at=datetime(2026, 8, 15, 2, 5, 50, tzinfo=timezone.utc),
    )
    # Simulate a future model_post_init-derived value that never enters model_fields_set.
    object.__setattr__(action, "download", True)
    object.__setattr__(action, "xpath", "sk-derived-secret")
    assert action.download is True
    assert action.xpath == "sk-derived-secret"
    assert "download" not in action.model_fields_set
    assert "xpath" not in action.model_fields_set
    upsert = AsyncMock()

    with (
        patch(f"{_RECORDING_PATH}.DATABASE.workflow_params.upsert_recorded_action", upsert),
        patch(f"{_RECORDING_PATH}.AGENT_FUNCTION.redact_codeblock_parameter_values", side_effect=redact),
    ):
        await recording._recorded_action_sink(action)
        action.action_id = "mutable-parameter-0"
        action.source_action_id = "mutable-parameter-0"
        action.action_order = 99
        await recording.persist([action])

        assert upsert.await_count == 2
        persisted = upsert.await_args.args[0]
        assert isinstance(persisted, SelectOptionAction)
        assert persisted.action_id == "act_0_trusted"
        assert persisted.source_action_id == "source_0_trusted"
        assert persisted.action_order == 0
        assert persisted.started_at == datetime(2026, 8, 15, 2, 5, 40, tzinfo=timezone.utc)
        assert persisted.finished_at == datetime(2026, 8, 15, 2, 5, 50, tzinfo=timezone.utc)
        assert persisted.option.index is None
        assert persisted.download is False
        assert persisted.xpath is None
        assert persisted.element_id == "select_[redacted]"

        failure_secret = "persistence-failure-parameter"
        upsert.side_effect = RuntimeError(failure_secret)
        with capture_logs() as logs:
            await recording.persist([action])

    warning = next(log for log in logs if log["event"] == "Failed to persist recorded code block action")
    assert warning["log_level"] == "warning"
    assert warning["workflow_run_block_id"] == "wrb_1"
    assert warning["action_order"] == 0
    assert "exc_info" not in warning
    assert failure_secret not in repr(warning)


@pytest.mark.asyncio
async def test_parameter_redaction_preserves_declared_string_defaults() -> None:
    def redact(value: Any, parameters: dict[str, Any]) -> Any:
        assert parameters == {"suffix": "ft"}
        if isinstance(value, dict):
            return {key: redact(item, parameters) for key, item in value.items()}
        if isinstance(value, list):
            return [redact(item, parameters) for item in value]
        return value.replace("ft", "[redacted]") if isinstance(value, str) else value

    page = SimpleNamespace(
        url="https://example.com/",
        screenshot=AsyncMock(side_effect=TimeoutError("Page.screenshot: Timeout exceeded")),
        is_closed=lambda: False,
    )
    recording = _recording(page)
    recording.set_redaction_parameters({"suffix": "ft"})
    action = ClickAction(action_id="act_click", action_order=1, element_id="button")
    upsert = AsyncMock()

    with (
        patch(f"{_RECORDING_PATH}.DATABASE.workflow_params.upsert_recorded_action", upsert),
        patch(f"{_RECORDING_PATH}.AGENT_FUNCTION.redact_codeblock_parameter_values", side_effect=redact),
    ):
        await recording._recorded_action_sink(action)

    persisted = upsert.await_args.args[0]
    assert isinstance(persisted, ClickAction)
    assert persisted.button == "left"


async def _finalize_and_capture_final_url(page: SimpleNamespace) -> AsyncMock:
    recording = _recording(page)
    recording._workflow_run_context.mask_secrets_in_data = (  # type: ignore[method-assign]
        lambda data, mask="*****": data.replace("sk-live", mask)
    )
    update_block = AsyncMock()
    with (
        patch(f"{_RECORDING_PATH}.DATABASE.tasks.update_task", AsyncMock()),
        patch(f"{_RECORDING_PATH}.DATABASE.tasks.update_step", AsyncMock()),
        patch(f"{_RECORDING_PATH}.DATABASE.observer.update_workflow_run_block", update_block),
        patch(f"{_RECORDING_PATH}.AGENT_FUNCTION.post_code_block_execution", AsyncMock()),
    ):
        await recording.finalize(success=True)
    return update_block


@pytest.mark.asyncio
async def test_successful_block_records_the_page_it_ended_on() -> None:
    # A resumed frontier reads this column to tell where the next block starts; the copilot's API
    # side cannot read a dispatched run's session over CDP, so an unwritten URL means no anchor.
    update_block = await _finalize_and_capture_final_url(
        SimpleNamespace(url="https://example.com/dashboard", is_closed=lambda: False)
    )

    assert update_block.await_args.kwargs["final_url"] == "https://example.com/dashboard"


@pytest.mark.asyncio
async def test_a_page_whose_url_carried_a_secret_is_not_recorded_as_an_anchor() -> None:
    # The stored URL doubles as a page a later run can be resumed against, and a masked URL is not
    # one — recording it would hand back a target that only looks navigable.
    update_block = await _finalize_and_capture_final_url(
        SimpleNamespace(url="https://example.com/dashboard?token=sk-live", is_closed=lambda: False)
    )

    assert update_block.await_args is None


@pytest.mark.asyncio
async def test_billing_hook_is_told_whether_a_label_already_reached_it_in_the_run() -> None:
    page = SimpleNamespace(url="https://example.com/", is_closed=lambda: False)
    shared_context = FakeWorkflowRunContext(values={}, secrets={})
    other_block = _code_block().model_copy(update={"label": "other_block"})
    billing_hook = AsyncMock()

    async def finalize(code_block: CodeBlock, success: bool) -> None:
        recording = _recording(page)
        recording._code_block = code_block
        recording._workflow_run_context = shared_context  # type: ignore[assignment]
        await recording.finalize(success=success)

    with (
        patch(f"{_RECORDING_PATH}.DATABASE.tasks.update_task", AsyncMock()),
        patch(f"{_RECORDING_PATH}.DATABASE.tasks.update_step", AsyncMock()),
        patch(f"{_RECORDING_PATH}.DATABASE.observer.update_workflow_run_block", AsyncMock()),
        patch(f"{_RECORDING_PATH}.AGENT_FUNCTION.post_code_block_execution", billing_hook),
    ):
        await finalize(_code_block(), success=False)
        await finalize(_code_block(), success=True)
        await finalize(_code_block(), success=True)
        await finalize(other_block, success=True)

    assert [call.kwargs["is_first_successful_execution"] for call in billing_hook.await_args_list] == [
        True,
        False,
        True,
    ]


_PENDING_SECRET = "credential-value-never-log"

_PENDING_EVENT_BASE = {
    "block_label": "sink_block",
    "code_line": None,
    "threshold_seconds": 0.0,
    "event": "codeblock.page_call_still_pending",
    "log_level": "warning",
    "workflow_run_block_id": "wrb_1",
    "workflow_run_id": "wr_1",
}


def _stalled_page(release: asyncio.Event) -> SimpleNamespace:
    async def stall(*args: object, **kwargs: object) -> None:
        await release.wait()

    return SimpleNamespace(
        url="about:blank",
        goto=stall,
        wait_for_url=stall,
        locator=lambda selector, **kwargs: SimpleNamespace(click=stall),
    )


@pytest.mark.parametrize(
    ("invoke", "expected"),
    [
        pytest.param(
            lambda page: page.wait_for_url(f"https://example.com/private?token={_PENDING_SECRET}"),
            {"call_name": "page.wait_for_url", "action_type": None, "action_order": None},
            id="unmapped-page-call",
        ),
        pytest.param(
            lambda page: page.locator(f"#pay-{_PENDING_SECRET}").click(),
            {"call_name": "locator.click", "action_type": ActionType.CLICK.value, "action_order": 0},
            id="mapped-non-goto-call",
        ),
        pytest.param(
            lambda page: page.goto(f"https://example.com/private?token={_PENDING_SECRET}"),
            {"call_name": "page.goto", "action_type": ActionType.GOTO_URL.value, "action_order": 0},
            id="goto-call",
        ),
    ],
)
@pytest.mark.asyncio
async def test_pending_page_call_fact_is_secret_safe(
    invoke: Callable[[RecordingPage], Awaitable[object]],
    expected: dict[str, object],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("skyvern.forge.sdk.workflow.models.code_block_recorder.PENDING_CALL_DELAY_SECONDS", 0.0)
    release = asyncio.Event()

    recording = _recording(_stalled_page(release))
    recording._recording_enabled = False
    recording._code_block.code = f"private_value = {_PENDING_SECRET!r}"

    with capture_logs() as logs:
        call = asyncio.create_task(invoke(recording.recording_page))
        try:
            for _ in range(200):
                pending = [log for log in logs if log["event"] == "codeblock.page_call_still_pending"]
                if pending:
                    break
                await asyncio.sleep(0.001)

            assert len(pending) == 1
            event = pending[0]
            assert event == {**_PENDING_EVENT_BASE, **expected}
            assert _PENDING_SECRET not in repr(event)
        finally:
            call.cancel()
            with pytest.raises(asyncio.CancelledError):
                await call


@pytest.mark.asyncio
@requires_chromium
async def test_real_playwright_stalled_calls_emit_pending_facts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("skyvern.forge.sdk.workflow.models.code_block_recorder.PENDING_CALL_DELAY_SECONDS", 0.05)
    release_connections = asyncio.Event()

    async def accept_without_response(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await release_connections.wait()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(accept_without_response, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        async with asyncio.timeout(30), async_playwright() as playwright:
            browser = await playwright.chromium.launch(headless=True)
            try:
                page = await browser.new_page()
                recording = CodeBlockActionRecording(
                    code_block=_code_block(),
                    page=page,
                    workflow_run_id="wr_1",
                    workflow_run_block_id="wrb_1",
                    organization_id="o_1",
                    workflow_run_context=FakeWorkflowRunContext(values={}, secrets={}),
                )
                with capture_logs() as logs:
                    with pytest.raises(PlaywrightTimeoutError):
                        await recording.recording_page.goto(f"http://127.0.0.1:{port}/", timeout=250)
                    with pytest.raises(PlaywrightTimeoutError):
                        await recording.recording_page.wait_for_url("**/never-reached", timeout=250)
                    with pytest.raises(PlaywrightTimeoutError):
                        await recording.recording_page.locator("#never-rendered").click(timeout=250)
            finally:
                await browser.close()
    finally:
        release_connections.set()
        server.close()
        await server.wait_closed()

    pending = [log for log in logs if log["event"] == "codeblock.page_call_still_pending"]
    assert [log["call_name"] for log in pending] == ["page.goto", "page.wait_for_url", "locator.click"]
    assert {log["workflow_run_block_id"] for log in pending} == {"wrb_1"}


@pytest.mark.asyncio
async def test_repeated_failures_do_not_pile_probes_onto_a_suspect_browser() -> None:
    # During the wedge every subsequent capture also fails; unbounded probing would pile
    # fresh CDP attaches onto the browser already suspected of being unresponsive. The
    # interval, not the cap, is what stops a burst.
    page = SimpleNamespace(
        url="https://example.com/",
        screenshot=AsyncMock(side_effect=TimeoutError("Page.screenshot: Timeout exceeded")),
        is_closed=lambda: False,
    )
    scheduled = MagicMock()
    recording = _recording(page)

    with (
        patch(f"{_RECORDING_PATH}.DATABASE.workflow_params.upsert_recorded_action", AsyncMock()),
        patch(f"{_RECORDING_MODULE}.schedule_control_endpoint_diagnostics", scheduled),
    ):
        for _ in range(4):
            await recording._recorded_action_sink(Action(action_type=ActionType.CLICK))

    assert scheduled.call_count == 1


@pytest.mark.asyncio
async def test_both_failure_paths_share_one_probe_budget() -> None:
    # Either path may fire first; back-to-back they must still spend only one probe.
    page = SimpleNamespace(
        url="https://example.com/",
        screenshot=AsyncMock(side_effect=TimeoutError("Page.screenshot: Timeout exceeded")),
        is_closed=lambda: False,
    )
    scheduled = MagicMock()
    recording = _recording(page)

    with (
        patch(f"{_RECORDING_PATH}.DATABASE.workflow_params.upsert_recorded_action", AsyncMock()),
        patch(f"{_RECORDING_MODULE}.schedule_control_endpoint_diagnostics", scheduled),
    ):
        recording._page_call_still_pending(PendingAction(call_name="goto", threshold_seconds=20.0))
        await recording._recorded_action_sink(Action(action_type=ActionType.CLICK))
        recording._page_call_still_pending(PendingAction(call_name="click", threshold_seconds=20.0))

    assert scheduled.call_count == 1


@pytest.mark.asyncio
async def test_probing_stops_at_the_cap() -> None:
    page = SimpleNamespace(url="https://example.com/", screenshot=AsyncMock(), is_closed=lambda: False)
    scheduled = MagicMock()
    recording = _recording(page)
    pending = PendingAction(call_name="goto", threshold_seconds=20.0)

    with patch(f"{_RECORDING_MODULE}.schedule_control_endpoint_diagnostics", scheduled):
        for _ in range(MAX_CONTROL_ENDPOINT_PROBES + 3):
            recording._last_control_endpoint_probe = None
            recording._page_call_still_pending(pending)

    assert scheduled.call_count == MAX_CONTROL_ENDPOINT_PROBES


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "secrets"),
    [
        pytest.param(Action(action_type=ActionType.CLICK), {}, id="plain_click"),
        pytest.param(
            GotoUrlAction(url="https://example.test/items/url", description="page.goto"),
            {"short": "url"},
            id="secret_equals_field_name",
        ),
    ],
)
async def test_recorded_action_code_line_survives_masking_and_upsert(action: Action, secrets: dict[str, str]) -> None:
    """The durable rows are the generation-side receipt, so ``output.code_line`` and the completed status must survive
    secret masking, upsert and hydration, even when a registered secret equals a schema field name."""
    action.status = ActionStatus.completed
    action.output = {"code_line": 7, "duration_ms": 12}
    page = SimpleNamespace(
        url="https://example.com/", screenshot=AsyncMock(return_value=b"png"), is_closed=lambda: False
    )
    recording = _recording(page)
    recording._workflow_run_context.secrets = secrets
    upsert = AsyncMock()
    with patch(f"{_RECORDING_PATH}.DATABASE.workflow_params.upsert_recorded_action", upsert):
        await recording._persist_action(action, recording._remember_action_metadata(action))

    persisted = upsert.await_args.args[0]
    rehydrated = hydrate_action(
        make_action_row(action_type=persisted.action_type, action_json=persisted.model_dump(mode="json"))
    )
    for row in (persisted, rehydrated):
        assert type(row) is Action
        assert row.status == ActionStatus.completed
        assert isinstance(row.output, dict)
        assert row.output.get("code_line") == 7
        assert "url" not in row.model_dump()
        assert "example.test" not in repr(row.model_dump())


async def _sink_upload(
    page: Page | SimpleNamespace, engine_selection: BrowserEngineSelection | None = None
) -> tuple[bytes | None, float, list[str], str | None]:
    """Run one sink capture and the end-of-block persist; returns the uploaded bytes, the sink's own elapsed ms, any
    browser-health calls and the screenshot artifact id on the final upsert."""
    upload = AsyncMock(return_value="a_1")
    upsert = AsyncMock()
    health = MagicMock()
    recording = _recording(page, engine_selection)
    action = Action(action_type=ActionType.CLICK)
    with (
        patch(f"{_RECORDING_PATH}.ARTIFACT_MANAGER.create_workflow_run_block_artifact", upload),
        patch(f"{_RECORDING_PATH}.DATABASE.workflow_params.upsert_recorded_action", upsert),
        patch.object(skyvern_context, "record_browser_success", health.record_browser_success),
        patch.object(skyvern_context, "record_browser_timeout", health.record_browser_timeout),
        patch.object(skyvern_context, "record_browser_recovery", health.record_browser_recovery),
        patch.object(page_module, "log_screenshot_failure", health.log_screenshot_failure),
    ):
        start = time.monotonic()
        await recording._recorded_action_sink(action)
        elapsed_ms = (time.monotonic() - start) * 1000
        await recording.persist([action])
    data = upload.await_args.kwargs["data"] if upload.await_args else None
    return data, elapsed_ms, [call[0] for call in health.mock_calls], upsert.await_args.args[0].screenshot_artifact_id


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["firefox", "skycdp"])
async def test_ineligible_stalled_sink_capture_gives_up_after_one_timeout(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setattr(settings, "CODE_BLOCK_RECORDING_SCREENSHOT_TIMEOUT_MS", 300)

    screenshot = AsyncMock(side_effect=screenshot_stalls_until_its_own_timeout)
    browser = SimpleNamespace(browser_type=SimpleNamespace(name=kind if kind == "firefox" else "chromium"))
    page = SimpleNamespace(
        url="https://example.com/",
        screenshot=screenshot,
        is_closed=lambda: False,
        viewport_size={"width": 80, "height": 60},
        context=SimpleNamespace(browser=browser, new_cdp_session=AsyncMock()),
    )
    selection = skycdp_engine_selection() if kind == "skycdp" else None

    with capture_logs() as logs:
        data, _, health_calls, _ = await _sink_upload(page, selection)

    assert data is None
    screenshot.assert_awaited_once()
    assert screenshot.await_args.kwargs["timeout"] == 300
    page.context.new_cdp_session.assert_not_awaited()
    assert health_calls == []
    loud = [log["event"] for log in logs if log["log_level"] not in {"debug", "info"} or log.get("exc_info")]
    assert [event for event in loud if "screenshot" in event.lower()] == ["Code block screenshot capture failed"]
    warning = next(log for log in logs if log["event"] == "Code block screenshot capture failed")
    assert warning["outcome"] == "timeout"


@pytest.mark.asyncio
async def test_sink_capture_never_resizes_or_evaluates_on_the_user_page(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "BROWSER_CURSOR_VISUALIZATION", True)
    overlay = AsyncMock()
    monkeypatch.setattr(SkyvernFrame, "hide_cursor_overlay", overlay)
    monkeypatch.setattr(SkyvernFrame, "show_cursor_overlay", overlay)
    browser = SimpleNamespace(browser_type=SimpleNamespace(name="chromium"))
    page = SimpleNamespace(
        url="https://example.com/",
        screenshot=AsyncMock(return_value=b"png"),
        is_closed=lambda: False,
        viewport_size={"width": 800, "height": 0},
        set_viewport_size=AsyncMock(),
        context=SimpleNamespace(browser=browser, new_cdp_session=AsyncMock()),
    )

    data, _, _, _ = await _sink_upload(page)

    assert data == b"png"
    page.set_viewport_size.assert_not_awaited()
    overlay.assert_not_awaited()
    assert page.screenshot.await_args.kwargs["animations"] == "allow"


@pytest.mark.asyncio
@requires_chromium
async def test_real_chromium_sink_uploads_fresh_pixels_when_the_page_screenshot_stalls(
    record_property: Callable[[str, object], None],
) -> None:
    async with chromium_context() as context, never_answering_origin() as origin:
        page = await open_marker_page(context, MARKER_RGB, f"{origin}/", stall_origin=origin)
        data, elapsed_ms, health_calls, artifact_id = await _sink_upload(page)
    record_property("elapsed_ms", round(elapsed_ms))
    assert data is not None
    assert png_background_colors(data) == {MARKER_RGB}
    assert artifact_id == "a_1"
    assert elapsed_ms < settings.CODE_BLOCK_RECORDING_SCREENSHOT_TIMEOUT_MS
    assert health_calls == []


@pytest.mark.asyncio
@requires_chromium
async def test_real_chromium_sink_on_a_busy_renderer_gives_up_inside_its_budget_without_health_strikes(
    record_property: Callable[[str, object], None],
) -> None:
    async with chromium_context() as context:
        page = await open_marker_page(context, MARKER_RGB, "http://capture.test/")
        await page.evaluate("setTimeout(() => { while (true) {} }, 0)")
        data, elapsed_ms, health_calls, artifact_id = await _sink_upload(page)
    record_property("elapsed_ms", round(elapsed_ms))
    assert data is None
    assert artifact_id is None
    assert elapsed_ms < settings.CODE_BLOCK_RECORDING_SCREENSHOT_TIMEOUT_MS
    assert health_calls == []


@pytest.mark.asyncio
@requires_chromium
async def test_real_chromium_sink_capture_does_not_fast_forward_a_running_transition() -> None:
    async with chromium_context() as context:
        page = await open_marker_page(context, MARKER_RGB, "http://capture.test/")
        await page.evaluate(
            """() => {
                const box = document.createElement("div");
                box.style.cssText = "width:10px;height:10px;background:#000;transition:width 30s linear";
                box.addEventListener("transitionend", () => { window.transitionEnded = true; });
                document.body.append(box);
                box.getBoundingClientRect();
                box.style.width = "500px";
            }"""
        )
        await page.wait_for_function("document.getAnimations().length > 0")
        data, _, _, _ = await _sink_upload(page)
        assert data is not None
        assert await page.evaluate("window.transitionEnded === true") is False


_PRE_ACTION_RGB = (30, 60, 220)
_NEXT_ACTION_RGB = (200, 30, 160)
_PAINT = "rgb => { document.documentElement.style.background = document.body.style.background = `rgb(${rgb})`; }"


def _observe_rescue_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[list[float], list[set[asyncio.Task[Any]]]]:
    returned: list[float] = []
    left_running: list[set[asyncio.Task[Any]]] = []
    rescue = page_module._cdp_rescue_screenshot

    async def observed_rescue(*args: Any, **kwargs: Any) -> Any:
        existing = asyncio.all_tasks()
        try:
            return await rescue(*args, **kwargs)
        finally:
            returned.append(time.monotonic())
            left_running.append(asyncio.all_tasks() - existing)

    monkeypatch.setattr(page_module, "_cdp_rescue_screenshot", observed_rescue)
    return returned, left_running


def _post_capture_ms(capture_returned: list[float], rescue_returned: list[float]) -> int | None:
    if not capture_returned or not rescue_returned:
        return None
    return round((rescue_returned[-1] - capture_returned[-1]) * 1000)


_RGB = tuple[int, int, int]
_THIRD_ACTION_RGB = (240, 200, 20)


@dataclasses.dataclass(frozen=True)
class _HeldCase:
    # One authored op per marker (None raises in the page), all at once when ``concurrent``. A capture's hold is ms
    # after its op started, None until the test releases it; captures past ``holds`` answer at once.
    markers: tuple[_RGB | None, ...]
    framed: tuple[_RGB | None, ...]
    captures: int
    holds: tuple[int | None, ...] = ()
    skipped: int = 0
    wedge: bool = False
    repaint: bool = False
    release_after_op: int | None = None
    during_first_capture: str | None = None
    cancel_twice: bool = False
    concurrent: bool = False
    detach_failures: tuple[tuple[str, str], ...] = ()


_STALLED = (None, None, None, None)
_LATE_IFRAME = "document.body.append(document.createElement('iframe'))"


@pytest.mark.asyncio
@requires_chromium
@pytest.mark.parametrize(
    "case",
    [
        _HeldCase(markers=(MARKER_RGB,), framed=(MARKER_RGB,), captures=1, holds=(2600,), repaint=True),
        _HeldCase(markers=(MARKER_RGB,), framed=(None,), captures=1, holds=(2900,), repaint=True),
        _HeldCase(
            markers=(MARKER_RGB,), framed=(None,), captures=1, wedge=True, detach_failures=(("detach", "timeout"),)
        ),
        _HeldCase(
            markers=(MARKER_RGB, _NEXT_ACTION_RGB, _THIRD_ACTION_RGB, MARKER_RGB),
            framed=(None, None, None, None),
            captures=1,
            holds=_STALLED,
            skipped=3,
        ),
        _HeldCase(
            markers=(MARKER_RGB, _NEXT_ACTION_RGB),
            framed=(None, _NEXT_ACTION_RGB),
            captures=2,
            holds=(None,),
            release_after_op=0,
        ),
        _HeldCase(
            markers=(MARKER_RGB, _NEXT_ACTION_RGB, _THIRD_ACTION_RGB),
            framed=(MARKER_RGB, _NEXT_ACTION_RGB, _THIRD_ACTION_RGB),
            captures=3,
        ),
        _HeldCase(
            markers=(MARKER_RGB, None, _NEXT_ACTION_RGB),
            framed=(None, None, None),
            captures=1,
            holds=_STALLED,
            skipped=2,
        ),
        _HeldCase(markers=(MARKER_RGB,), framed=(None,), captures=1, holds=(None,), cancel_twice=True),
        _HeldCase(
            markers=(MARKER_RGB, _NEXT_ACTION_RGB),
            framed=(None, None),
            captures=2,
            holds=(None, None),
            concurrent=True,
        ),
        _HeldCase(
            markers=(MARKER_RGB, _NEXT_ACTION_RGB),
            framed=(None, _NEXT_ACTION_RGB),
            captures=2,
            holds=(None,),
            during_first_capture="location.reload()",
        ),
        _HeldCase(
            markers=(MARKER_RGB, _NEXT_ACTION_RGB),
            framed=(None, None),
            captures=1,
            holds=_STALLED,
            skipped=1,
            during_first_capture=_LATE_IFRAME,
        ),
    ],
    ids=[
        "answers_inside_the_bound",
        "answers_past_the_bound",
        "wedged_after_geometry",
        "stalled_every_op",
        "recovers",
        "healthy_marker",
        "page_op_fails",
        "cancelled_while_held",
        "stalled_concurrent_ops",
        "reloads_while_captured",
        "iframe_loads_while_captured",
    ],
)
async def test_real_chromium_sink_capture_held_after_geometry(
    monkeypatch: pytest.MonkeyPatch, record_property: Callable[[str, object], None], case: _HeldCase
) -> None:
    sent: list[dict[str, str | bool]] = []
    answers: list[bytes] = []
    capture_ms: list[float] = []
    capture_returned: list[float] = []
    rescue_returned, rescue_left_running = _observe_rescue_returns(monkeypatch)
    released = asyncio.Event()
    delivered = asyncio.Event()
    detaching = asyncio.Event()
    capture_sessions: list[CDPSession] = []
    detached_sessions: list[CDPSession] = []
    probes: list[str] = []
    op_started = 0.0
    uploads: list[bytes] = []
    upserted: list[Action] = []
    statuses: list[TaskStatus] = []
    latencies_ms: list[int] = []
    authored_failures: list[str] = []

    async def upload(**kwargs: Any) -> str:
        uploads.append(kwargs["data"])
        return f"a_{len(uploads)}"

    async def upsert(row: Action) -> None:
        upserted.append(row)

    async def update_task(**kwargs: Any) -> SimpleNamespace:
        statuses.append(kwargs["status"])
        return SimpleNamespace(status=kwargs["status"])

    health_calls: list[str] = []

    def health(name: str) -> Callable[..., None]:
        return lambda *args, **kwargs: health_calls.append(name)

    async with chromium_context() as context:
        page = await open_marker_page(context, _PRE_ACTION_RGB, "http://capture.test/")
        pre_action_png = await page.screenshot()
        new_cdp_session = context.new_cdp_session

        async def held_session(target: Page) -> CDPSession:
            session = await new_cdp_session(target)
            send = session.send
            detach = session.detach

            # The browser answers with this action's pixels; the answer is then held back from the caller.
            async def held_send(method: str, params: dict | None = None) -> dict:
                if method != "Page.captureScreenshot":
                    return await send(method, params)
                index = len(sent)
                sent.append(dict(params or {}))
                capture_sessions.append(session)
                if case.wedge:
                    await page.evaluate("setTimeout(() => { while (true) {} }, 0)")
                    return await send(method, params)
                started = time.monotonic()
                result = await send(method, params)
                capture_ms.append((time.monotonic() - started) * 1000)
                answers.append(base64.b64decode(result["data"]))
                if case.repaint:
                    await page.evaluate(_PAINT, list(_NEXT_ACTION_RGB))
                hold = case.holds[index] if index < len(case.holds) else 0
                if hold is None:
                    await released.wait()
                else:
                    await asyncio.sleep(max(0.0, op_started + hold / 1000 - time.monotonic()))
                capture_returned.append(time.monotonic())
                delivered.set()
                return result

            async def observed_detach() -> None:
                detaching.set()
                if case.cancel_twice:
                    await asyncio.sleep(0.2)
                await detach()
                detached_sessions.append(session)

            monkeypatch.setattr(session, "send", held_send)
            monkeypatch.setattr(session, "detach", observed_detach)
            return session

        monkeypatch.setattr(context, "new_cdp_session", held_session)
        recording = _recording(page)
        authored = recording.recording_page

        async def run_op(marker: _RGB | None) -> None:
            try:
                if marker is None:
                    await authored.evaluate("() => { throw new Error('authored failure') }")
                else:
                    await authored.evaluate(_PAINT, list(marker))
            except PlaywrightError as exc:
                authored_failures.append(exc.message)

        def latency_ms(action: Action) -> int:
            assert action.finished_at is not None
            return round((naive_utc_now() - action.finished_at).total_seconds() * 1000)

        async def run_ops() -> None:
            nonlocal op_started
            if case.concurrent:
                op_started = time.monotonic()
                await asyncio.gather(*(run_op(marker) for marker in case.markers))
                latencies_ms.extend(latency_ms(action) for action in recording.recorded_actions())
                return
            for index, marker in enumerate(case.markers):
                if case.during_first_capture and index == 0:
                    await page.evaluate(f"setTimeout(() => {case.during_first_capture}, 500)")
                op_started = time.monotonic()
                await run_op(marker)
                latencies_ms.append(latency_ms(recording.recorded_actions()[-1]))
                if case.release_after_op == index:
                    released.set()
                    await asyncio.wait([asyncio.create_task(delivered.wait())], timeout=1)

        with (
            patch(f"{_RECORDING_PATH}.ARTIFACT_MANAGER.create_workflow_run_block_artifact", upload),
            patch(f"{_RECORDING_PATH}.DATABASE.workflow_params.upsert_recorded_action", upsert),
            patch(f"{_RECORDING_PATH}.DATABASE.tasks.update_task", update_task),
            patch(f"{_RECORDING_PATH}.DATABASE.tasks.update_step", AsyncMock()),
            patch(
                f"{_RECORDING_MODULE}.schedule_control_endpoint_diagnostics",
                lambda _page, message, **_: probes.append(message),
            ),
            patch.object(skyvern_context, "record_browser_success", health("record_browser_success")),
            patch.object(skyvern_context, "record_browser_timeout", health("record_browser_timeout")),
            patch.object(skyvern_context, "record_browser_recovery", health("record_browser_recovery")),
            patch.object(page_module, "log_screenshot_failure", health("log_screenshot_failure")),
            capture_logs() as logs,
        ):
            if case.cancel_twice:
                await run_ops()
                detaching.clear()
                persisting = asyncio.create_task(recording.persist(recording.recorded_actions()))
                await detaching.wait()
                persisting.cancel()
                await asyncio.sleep(0.05)
                persisting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await persisting
                await recording.finalize(success=False)
            else:
                await run_ops()
                await recording.persist(recording.recorded_actions())
        next_action_png = await page.screenshot() if case.repaint else None
        engine = context.browser.browser_type.name if context.browser else None
        viewport = page.viewport_size
    rescue_logs = [log for log in logs if log["event"].startswith("Raw CDP rescue screenshot")]
    skip_logs = [log for log in logs if log["event"] == "Code block screenshot capture skipped"]
    final_rows = {row.action_order: row for row in upserted}
    frames = {f"a_{index + 1}": data for index, data in enumerate(uploads)}
    detached = [
        (log["screenshot.stage"], log["screenshot.outcome"])
        for log in rescue_logs
        if log["event"] == "Raw CDP rescue screenshot detach failed"
    ]
    record_property("engine", engine)
    record_property("viewport", viewport)
    record_property("stage", [(log.get("screenshot.stage"), log.get("screenshot.outcome")) for log in rescue_logs])
    record_property("latencies_ms", latencies_ms)
    record_property("captures_sent", len(sent))
    record_property("capture_ms", [round(ms) for ms in capture_ms])
    record_property("frames", len(uploads))
    record_property("skipped", len(skip_logs))
    record_property("artifact_ids", [final_rows[order].screenshot_artifact_id for order in sorted(final_rows)])
    record_property("detach_failures", detached)
    record_property("leftover_tasks", [len(tasks) for tasks in rescue_left_running])
    record_property("post_capture_ms", _post_capture_ms(capture_returned, rescue_returned))
    assert sent == [{"format": "png", "captureBeyondViewport": False, "optimizeForSpeed": True}] * case.captures
    streamed = list(dict.fromkeys(row.action_order for row in upserted))
    assert (sorted(streamed) if case.concurrent else streamed) == list(range(len(case.markers)))
    assert len(latencies_ms) == len(case.markers)
    assert max(latencies_ms) < settings.CODE_BLOCK_RECORDING_SCREENSHOT_TIMEOUT_MS
    for order, expected in enumerate(case.framed):
        artifact_id = final_rows[order].screenshot_artifact_id
        if expected is None:
            assert artifact_id is None
        else:
            assert artifact_id is not None
            assert png_background_colors(frames[artifact_id]) == {expected}
    assert len(uploads) == sum(expected is not None for expected in case.framed)
    assert len(skip_logs) == case.skipped
    assert all(log["outcome"] == "skipped" for log in skip_logs)
    if case.skipped:
        assert all(latency < settings.CODE_BLOCK_RECORDING_SCREENSHOT_TIMEOUT_MS / 6 for latency in latencies_ms[1:])
    assert detached == list(case.detach_failures)
    assert all(task.done() for tasks in rescue_left_running for task in tasks)
    assert png_background_colors(pre_action_png) == {_PRE_ACTION_RGB}
    if next_action_png is not None:
        assert png_background_colors(next_action_png) == {_NEXT_ACTION_RGB}
    assert health_calls == []
    if case.release_after_op is not None:
        assert png_background_colors(answers[0]) == {case.markers[0]}
        assert answers[0] not in uploads
        assert latencies_ms[case.release_after_op + 1] <= capture_ms[-1] + 1000 * (
            page_module._CDP_RESCUE_RAW_FIRST_DETACH_RESERVE_SECONDS
        )
    failing = [order for order, marker in enumerate(case.markers) if marker is None]
    assert [final_rows[order].status for order in failing] == [ActionStatus.failed] * len(failing)
    assert ["authored failure" in message for message in authored_failures] == [True] * len(failing)
    if case.cancel_twice:
        assert statuses == [TaskStatus.failed]
    if not case.wedge:
        assert [session for session in capture_sessions if session not in detached_sessions] == []
    assert len(probes) == (0 if all(case.framed) else 1)
    if not any(case.framed) and not case.wedge:
        failed = [log for log in rescue_logs if log["event"] == "Raw CDP rescue screenshot failed"]
        assert [(log["screenshot.stage"], log["screenshot.outcome"]) for log in failed] == [
            ("capture", "timeout")
        ] * case.captures


_NOISE_CANVAS = """() => {
    const canvas = document.createElement("canvas");
    canvas.width = window.innerWidth - 20;
    canvas.height = window.innerHeight;
    canvas.style.cssText = "position:absolute;left:0;top:0";
    const context = canvas.getContext("2d");
    const image = context.createImageData(canvas.width, canvas.height);
    let seed = 1;
    for (let i = 0; i < image.data.length; i += 4) {
        seed = (seed * 1103515245 + 12345) & 0x7fffffff;
        const value = ((seed >> 16) & 3) * 64;
        image.data[i] = value;
        image.data[i + 1] = 255 - value;
        image.data[i + 2] = (value * 3) & 255;
        image.data[i + 3] = 255;
    }
    context.putImageData(image, 0, 0);
    document.body.append(canvas);
}"""


_RENDERER_GAP_PROBE = """() => {
    window.rendererMaxGapMs = 0;
    let last = performance.now();
    setInterval(() => {
        const now = performance.now();
        window.rendererMaxGapMs = Math.max(window.rendererMaxGapMs, now - last);
        last = now;
    }, 20);
}"""


async def _timed_capture(session: CDPSession, params: dict[str, bool]) -> tuple[float, bytes]:
    started = time.monotonic()
    result = await session.send("Page.captureScreenshot", {"format": "png", "captureBeyondViewport": False, **params})
    return (time.monotonic() - started) * 1000, base64.b64decode(result["data"])


@pytest.mark.asyncio
@requires_chromium
async def test_real_chromium_sink_lands_a_responsive_page_whose_default_png_encode_outlasts_the_raw_window(
    monkeypatch: pytest.MonkeyPatch, record_property: Callable[[str, object], None], tmp_path: Path
) -> None:
    width, height = 6400, 3600
    sent: list[dict[str, str | bool]] = []
    capture_returned: list[float] = []
    rescue_returned, _ = _observe_rescue_returns(monkeypatch)
    async with chromium_context({"width": width, "height": height}) as context:
        page = await open_marker_page(context, MARKER_RGB, "http://capture.test/")
        await page.evaluate(_NOISE_CANVAS)
        calibration = await context.new_cdp_session(page)
        default_ms, default_png = await _timed_capture(calibration, {})
        fast_ms, fast_png = await _timed_capture(calibration, {"optimizeForSpeed": True})
        await calibration.detach()
        new_cdp_session = context.new_cdp_session

        async def recording_session(target: Page) -> CDPSession:
            session = await new_cdp_session(target)
            send = session.send

            async def recorded_send(method: str, params: dict | None = None) -> dict:
                if method != "Page.captureScreenshot":
                    return await send(method, params)
                sent.append(dict(params or {}))
                result = await send(method, params)
                capture_returned.append(time.monotonic())
                return result

            monkeypatch.setattr(session, "send", recorded_send)
            return session

        monkeypatch.setattr(context, "new_cdp_session", recording_session)

        # An in-page timer measures the renderer main thread; a Python round-trip would also count the event loop
        # decoding the returned capture.
        await page.evaluate(_RENDERER_GAP_PROBE)
        with capture_logs() as logs:
            data, elapsed_ms, health_calls, artifact_id = await _sink_upload(page)
        renderer_gap_ms = await page.evaluate("window.rendererMaxGapMs")
    rescue_logs = [log for log in logs if log["event"].startswith("Raw CDP rescue screenshot")]
    record_property("calibrated_default_ms", round(default_ms))
    record_property("calibrated_fast_ms", round(fast_ms))
    record_property("elapsed_ms", round(elapsed_ms))
    record_property("renderer_max_gap_ms", round(renderer_gap_ms))
    record_property("post_capture_ms", _post_capture_ms(capture_returned, rescue_returned))
    record_property(
        "rescue_logs",
        [
            (log["event"], log.get("screenshot.stage"), log.get("screenshot.outcome"), log.get("screenshot.elapsed_ms"))
            for log in rescue_logs
        ],
    )
    record_property("artifact_id", artifact_id)
    if data is not None:
        (tmp_path / "capture.png").write_bytes(data)
        record_property("png_sha256", hashlib.sha256(data).hexdigest())
        record_property("png_path", str(tmp_path / "capture.png"))
    raw_window_ms = settings.CODE_BLOCK_RECORDING_SCREENSHOT_TIMEOUT_MS - 1000 * (
        page_module._CDP_RESCUE_DEADLINE_MARGIN_SECONDS + page_module._CDP_RESCUE_RAW_FIRST_SUCCESS_RESERVE_SECONDS
    )
    residual_reproduced = default_ms > raw_window_ms
    timing_asserted = residual_reproduced and fast_ms <= 1200
    record_property("raw_window_ms", round(raw_window_ms))
    record_property("residual_reproduced", residual_reproduced)
    record_property("timing_asserted", timing_asserted)
    assert sent == [{"format": "png", "captureBeyondViewport": False, "optimizeForSpeed": True}]
    with Image.open(BytesIO(default_png)) as default_image, Image.open(BytesIO(fast_png)) as fast_image:
        assert default_image.tobytes() == fast_image.tobytes()
    assert health_calls == []
    assert elapsed_ms < settings.CODE_BLOCK_RECORDING_SCREENSHOT_TIMEOUT_MS
    assert (data is None) == (artifact_id is None)
    if data is not None:
        assert png_background_colors(data) == {MARKER_RGB}
        with Image.open(BytesIO(data)) as image:
            assert image.size == (width, height)
        assert artifact_id == "a_1"
    if not timing_asserted:
        return
    assert data is not None
    assert [log["event"] for log in rescue_logs] == ["Raw CDP rescue screenshot captured"]
    assert renderer_gap_ms < 1000

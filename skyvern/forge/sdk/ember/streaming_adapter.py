"""Map OpenAI Agents SDK stream events to Skyvern SSE payloads."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import subprocess
import time
import uuid
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from agents import Agent, FunctionTool
from agents.items import RunItem, ToolCallItem
from agents.stream_events import RawResponsesStreamEvent, RunItemStreamEvent
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputItemDoneEvent

from skyvern.config import settings
from skyvern.forge import app

# Reuse the HTTP-logging redactor so SSE tool inputs and request-body logs
# share one exact-match sensitive-key policy.
from skyvern.forge.log_redaction import redact_sensitive_fields
from skyvern.forge.sdk.agents.skills import (
    LOAD_SKILL_TOOL_NAME,
    SAVE_ORG_SKILL_TOOL_NAME,
    SKILL_TOOL_NAMES,
    SKILL_WRITE_TOOL_NAMES,
)
from skyvern.forge.sdk.artifact.models import ArtifactType, LogEntityType
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.ember.browser_target import (
    BROWSER_TARGET_PARAM_NAME,
    DEBUG_BROWSER_TOOL_NAMES,
    resolve_browser_session_binding,
    tool_accepts_target,
)
from skyvern.forge.sdk.ember.code_write_diff import CODE_WRITE_TOOL_NAMES, CodeWriteDiff
from skyvern.forge.sdk.ember.context import (
    FRESH_BROWSER_TOOL_NAME,
    REPLY_TOOL_NAME,
    USE_BROWSER_SESSION_TOOL_NAME,
    USER_FACING_REASON_PARAM,
    EmberContext,
    EmberTestInput,
    InFlightStreamToolCall,
    NarrativeActivityEntry,
    NarrativeSkillUse,
    normalize_action_reason,
)
from skyvern.forge.sdk.ember.narration import (
    CODE_REPAIR_PROGRESS_SURFACE_KIND,
    NarratorState,
    build_narration_activity,
    build_tool_call_activity,
    build_tool_result_activity,
    tool_activity_display_label,
)
from skyvern.forge.sdk.ember.output_utils import (
    browser_code_steps_for_user,
    format_tool_result_for_user,
    summarize_tool_result_detail,
    user_facing_success,
)
from skyvern.forge.sdk.ember.screenshot_utils import ChatScreenshotFrame, as_png
from skyvern.forge.sdk.ember.secret_scrub import scrub_secrets_from_text
from skyvern.forge.sdk.ember.terminal_predicates import outcome_fully_verified
from skyvern.forge.sdk.ember.turn_halt import (
    EmberTurnHalt,
    raise_if_turn_halt,
    stash_turn_halt_from_blocker_signal,
)
from skyvern.forge.sdk.ember.unrecoverable_tool_error import (
    EmberUnrecoverableToolError,
    _maybe_raise_unrecoverable_tool_error,
)
from skyvern.forge.sdk.schemas.ember import (
    EmberCodegenProgressUpdate,
    EmberDesignEndUpdate,
    EmberDesignStartUpdate,
    EmberNarrationUpdate,
    EmberScreenshotUpdate,
    EmberStreamMessageType,
    EmberTitleUpdate,
    EmberToolCallUpdate,
    EmberToolResultUpdate,
    EmberTurnStartUpdate,
    EmberWorkflowDraftUpdate,
    client_visible_proposed_workflow,
)
from skyvern.forge.sdk.schemas.ember_turn_outcome import EmberRunningBrowserSelection

if TYPE_CHECKING:
    from agents.result import RunResultStreaming

    from skyvern.forge.sdk.core.event_source_stream import EventSourceStream
    from skyvern.forge.sdk.workflow.models.workflow import Workflow

LOG = structlog.get_logger()

# One budget for a whole batch: the save runs inside the stream consumer, so slow storage would
# otherwise hold back every later frame.
_CHAT_SCREENSHOT_SAVE_TIMEOUT_SECONDS = 5.0
# The draft write waits on a chat-row lock that heartbeats also take; past this budget the draft is dropped.
_PENDING_TURN_DRAFT_SAVE_TIMEOUT_SECONDS = 2.0

_OBSERVATION_TOOLS = {
    "evaluate",
    "get_browser_screenshot",
    "click",
    "type_text",
    "run_blocks_and_collect_debug",
    "test_workflow_from_blank_browser",
    "scroll",
    "console_messages",
    "select_option",
    "press_key",
    "drag",
    "hover",
    "wait_for_either_state",
    "skyvern_frame_list",
    "skyvern_frame_switch",
    "skyvern_frame_main",
}

_AUTHORING_TOOL_NAMES = frozenset({"update_and_run_blocks", "edit_block_and_run", "update_workflow"})
# edit_block_and_run's top-level `label` names the existing block it edits, not a drafted one.
_BLOCK_DEFINITION_TOOL_NAMES = frozenset({"update_and_run_blocks", "update_workflow"})


def _drain_code_write_diffs(ctx: EmberContext, tool_name: str, call_id: str) -> list[CodeWriteDiff] | None:
    """Hand a result the diffs its own call stashed, and clear only that entry. Parallel tool calls
    are the provider default, so draining by arrival would show one write's patch on a sibling's
    row — or on a sibling that failed."""
    if tool_name not in CODE_WRITE_TOOL_NAMES:
        return None
    diffs = ctx.pending_code_write_diffs.pop(call_id, None)
    return diffs or None


def _drain_test_inputs(ctx: EmberContext, workflow_run_id: str | None) -> list[EmberTestInput] | None:
    if workflow_run_id is None:
        return None
    return ctx.pending_test_inputs.pop(workflow_run_id, None) or None


async def _store_chat_screenshot(organization_id: str, chat_id: str, frame: ChatScreenshotFrame) -> str | None:
    png = await asyncio.to_thread(as_png, frame.image)
    # The chat's own key is a barrier dictation requests also wait on. A key per upload keeps this
    # save's timeout from cancelling their uploads or surfacing as a cancellation in their wait.
    upload_key = f"chat-screenshot:{uuid.uuid4().hex}"
    # The manager stamps a new row with the ambient context's run ids, which a browser session
    # created this turn sets; a chat-owned row must not inherit them.
    with skyvern_context.scoped(SkyvernContext(organization_id=organization_id, copilot_session_id=chat_id)):
        artifact_id = await app.ARTIFACT_MANAGER.create_log_artifact(
            log_entity_type=LogEntityType.EMBER_CHAT,
            log_entity_id=chat_id,
            artifact_type=ArtifactType.SCREENSHOT_LLM,
            organization_id=organization_id,
            data=png,
            upload_key=upload_key,
        )
    try:
        await app.ARTIFACT_MANAGER.wait_for_upload_aiotasks([upload_key])
    except BaseException:
        LOG.warning("ember_chat_screenshot_upload_incomplete", artifact_id=artifact_id)
        raise
    return artifact_id


async def _drain_chat_screenshots(stream: EventSourceStream, ctx: EmberContext, *, client_gone: bool) -> None:
    frames = list(ctx.pending_chat_screenshots)
    ctx.pending_chat_screenshots.clear()
    if not frames or not (chat_id := ctx.workflow_copilot_chat_id):
        return
    narrator_state = ctx.narrator_state or NarratorState()
    ctx.narrator_state = narrator_state
    try:
        async with asyncio.timeout(_CHAT_SCREENSHOT_SAVE_TIMEOUT_SECONDS):
            for frame in frames:
                try:
                    artifact_id = await _store_chat_screenshot(ctx.organization_id, chat_id, frame)
                    if artifact_id is None:
                        continue
                    narrator_state.screenshots.append(
                        {
                            "artifactId": artifact_id,
                            "capturedAt": frame.captured_at.isoformat(),
                            "toolCallId": frame.tool_call_id,
                        }
                    )
                    if not client_gone:
                        await stream.send(
                            EmberScreenshotUpdate(
                                artifact_id=artifact_id, captured_at=frame.captured_at, tool_call_id=frame.tool_call_id
                            )
                        )
                except Exception as exc:
                    LOG.warning(
                        "ember_chat_screenshot_failed",
                        workflow_copilot_chat_id=chat_id,
                        error_type=type(exc).__name__,
                        error=str(exc),
                    )
    except TimeoutError:
        LOG.warning("ember_chat_screenshot_save_timed_out", workflow_copilot_chat_id=chat_id, frames=len(frames))


# Substring match over the unparsed argument buffer, covering JSON `"label": "x"` keys and YAML `label: x`
# lines; free text containing "label:" also matches, and the worst case is a spurious drafted-block entry.
_CODEGEN_LABEL_RE = re.compile(r"(?<![A-Za-z0-9_])label\"?:\s*\\?\"?(?!null\b)([A-Za-z0-9_][A-Za-z0-9_ \-]{0,79})")
_CODEGEN_MIN_GAP_SECONDS = 2.0
# Keep enough trailing context that a label split across two argument deltas still matches.
_CODEGEN_TAIL_OVERLAP = 96
_CODEGEN_MAX_LABELS = 50


class _CodegenCallState:
    __slots__ = (
        "tool_name",
        "labels",
        "_seen_labels",
        "chars",
        "n_deltas",
        "tail",
        "last_emit_monotonic",
        "started_monotonic",
    )

    def __init__(self, tool_name: str) -> None:
        self.tool_name = tool_name
        self.labels: list[str] = []
        self._seen_labels: set[str] = set()
        self.chars = 0
        self.n_deltas = 0
        self.tail = ""
        self.last_emit_monotonic = 0.0
        self.started_monotonic = time.monotonic()

    def add_labels(self, text: str) -> bool:
        if self.tool_name not in _BLOCK_DEFINITION_TOOL_NAMES:
            return False
        found_new = False
        for match in _CODEGEN_LABEL_RE.finditer(text):
            if match.end() == len(text):
                # Match runs up to the edge of the currently scanned text: the label may still
                # be mid-stream, split across a delta boundary. Wait for a delimiter to confirm
                # it (re-scanned via the tail overlap on the next delta) instead of committing
                # a truncated fragment permanently.
                continue
            if len(self.labels) >= _CODEGEN_MAX_LABELS:
                break
            label = match.group(1)
            if label in self._seen_labels:
                continue
            self._seen_labels.add(label)
            self.labels.append(label)
            found_new = True
        return found_new


class _CodegenProgressTracker:
    """Tracks streamed authoring-tool-call arguments (keyed by output_index, per the
    FAKE_RESPONSES_ID caveat) and emits throttled CODEGEN_PROGRESS frames."""

    def __init__(self) -> None:
        self._calls: dict[int, _CodegenCallState] = {}
        # A uuid, not a counter: each enforcement pass builds a fresh tracker, and a counter would repeat
        # the previous pass's id so the client could not tell the restarted generation apart.
        self._generation_id = uuid.uuid4().hex

    async def on_raw_event(
        self,
        data: Any,
        stream: EventSourceStream,
        ctx: EmberContext,
        iteration: int,
    ) -> None:
        event_type = getattr(data, "type", "")

        if event_type == "response.created":
            self._calls.clear()
            self._generation_id = uuid.uuid4().hex
            return

        if event_type == "response.output_item.added":
            item = getattr(data, "item", None)
            if getattr(item, "type", None) != "function_call":
                return
            name = getattr(item, "name", None)
            if name not in _AUTHORING_TOOL_NAMES:
                return
            output_index = getattr(data, "output_index", None)
            if output_index is None:
                return
            state = _CodegenCallState(name)
            self._calls[output_index] = state
            await self._emit(stream, ctx, iteration, state)
            return

        if event_type == "response.function_call_arguments.delta":
            output_index = getattr(data, "output_index", None)
            tracked_state = self._calls.get(output_index) if output_index is not None else None
            if tracked_state is None:
                return
            delta = getattr(data, "delta", "") or ""
            tracked_state.n_deltas += 1
            tracked_state.chars += len(delta)
            found_new = tracked_state.add_labels(tracked_state.tail + delta)
            tracked_state.tail = (tracked_state.tail + delta)[-_CODEGEN_TAIL_OVERLAP:]
            gap_elapsed = (time.monotonic() - tracked_state.last_emit_monotonic) >= _CODEGEN_MIN_GAP_SECONDS
            if found_new or gap_elapsed:
                await self._emit(stream, ctx, iteration, tracked_state)
            return

        if event_type in ("response.output_item.done", "response.function_call_arguments.done"):
            # Both events fire for one completed call; pop() makes the second a no-op.
            output_index = getattr(data, "output_index", None)
            finished_state = self._calls.pop(output_index, None) if output_index is not None else None
            if finished_state is not None:
                LOG.info(
                    "ember_codegen_progress_summary",
                    tool_name=finished_state.tool_name,
                    n_deltas=finished_state.n_deltas,
                    chars=finished_state.chars,
                    n_labels=len(finished_state.labels),
                    elapsed=time.monotonic() - finished_state.started_monotonic,
                )
            return

    async def _emit(
        self,
        stream: EventSourceStream,
        ctx: EmberContext,
        iteration: int,
        state: _CodegenCallState,
    ) -> None:
        try:
            await maybe_emit_design_start(stream, ctx)
        except Exception as emit_err:
            LOG.warning("ember_narrative_design_start_emit_failed", error=str(emit_err))

        # Advance the throttle gate regardless of connection outcome: otherwise a
        # permanently disconnected client leaves last_emit_monotonic frozen and every
        # subsequent delta re-attempts is_disconnected(), the "never per delta" cost
        # this throttle exists to bound.
        state.last_emit_monotonic = time.monotonic()
        if await stream.is_disconnected():
            return
        try:
            await stream.send(
                EmberCodegenProgressUpdate(
                    tool_name=state.tool_name,
                    blocks_drafted=list(state.labels),
                    chars_streamed=state.chars,
                    iteration=iteration,
                    generation_id=self._generation_id,
                    timestamp=datetime.now(timezone.utc),
                )
            )
        except Exception as emit_err:
            LOG.warning("ember_codegen_progress_emit_failed", error=str(emit_err))


def _code_repair_progress_text(parsed: dict[str, Any]) -> str | None:
    """Return the classified code-repair progress text carried on a reject's ``data``, else None."""
    data = parsed.get("data")
    if not isinstance(data, dict):
        return None
    if data.get("surface_kind") != CODE_REPAIR_PROGRESS_SURFACE_KIND:
        return None
    progress_text = data.get("progress_text")
    return progress_text if isinstance(progress_text, str) and progress_text else None


async def stream_to_sse(
    result: RunResultStreaming,
    stream: EventSourceStream,
    ctx: EmberContext,
) -> None:
    """Consume SDK stream events and emit SSE payloads to the client.

    *ctx* is a CopilotContext object with enforcement state attributes such as
    ``update_workflow_called``, ``test_after_update_done``,
    ``navigate_called`` and ``observation_after_navigate``.

    A client disconnect does NOT cancel the agent run: we continue to iterate
    ``result.stream_events()`` so the agent completes whatever work it is
    in the middle of and the caller can persist the reply to the DB. Events
    sent through ``stream.send`` after disconnect are silently dropped by the
    stream, so the queue cannot grow unbounded.

    Real asyncio cancellation (server shutdown, parent task cancelled for
    reasons unrelated to a dropped client) is re-raised unchanged so
    asyncio's cancellation machinery still runs normally.
    """
    call_id_to_name: dict[str, str] = {}
    # Label authored once at tool_called so the matching result renders the same
    # string; the result event carries no arguments to re-derive it from.
    call_id_to_label: dict[str, str] = {}
    # Counts completed tool round-trips (tool_called + tool_output pair), not
    # raw stream events. Both TOOL_CALL and TOOL_RESULT for the same round
    # carry the same iteration value; it advances after the matching result.
    iteration = 0

    shown_call_ids: set[str] = set()

    codegen_tracker = _CodegenProgressTracker() if settings.EMBER_CODEGEN_PROGRESS_ENABLED else None

    narrator_state = ctx.narrator_state or NarratorState()
    ctx.narrator_state = narrator_state

    try:
        async for event in result.stream_events():
            if isinstance(event, RawResponsesStreamEvent):
                if codegen_tracker is not None:
                    await codegen_tracker.on_raw_event(event.data, stream, ctx, iteration)
                # The SDK's own tool_called comes only once the whole response has arrived and is valid. The chat
                # shows each call as soon as the model has written it.
                written = event.data.item if isinstance(event.data, ResponseOutputItemDoneEvent) else None
                if not isinstance(written, ResponseFunctionToolCall):
                    continue
                shown_call_ids.add(written.call_id)
                event = RunItemStreamEvent(
                    name="tool_called", item=ToolCallItem(agent=result.current_agent, raw_item=written)
                )
            elif not isinstance(event, RunItemStreamEvent) or (
                event.name == "tool_called" and _get_raw_field(event.item.raw_item, "call_id") in shown_call_ids
            ):
                continue

            # Skip emission work (serialization, redaction) once the client
            # is gone, but keep draining the SDK stream so the agent can
            # finish. stream.send below would drop the payload anyway.
            client_gone = await stream.is_disconnected()

            # Edge-trigger DESIGN_START on the first user-visible agent event —
            # message_output_created is the canonical signal, tool_called the
            # fallback when the agent goes straight to a tool. Best-effort: a
            # serialization failure here cannot abort the agent run.
            if event.name in ("message_output_created", "tool_called") and not client_gone:
                try:
                    await maybe_emit_design_start(stream, ctx)
                except Exception as emit_err:
                    LOG.warning("ember_narrative_design_start_emit_failed", error=str(emit_err))

            if event.name == "tool_called":
                ctx.model_call_streamed_tool_call = True
                raw = event.item.raw_item
                call_id = _get_raw_field(raw, "call_id") or _get_raw_field(raw, "id") or ""
                tool_name = _get_raw_field(raw, "name") or "unknown"
                call_id_to_name[call_id] = tool_name
                # The reply is shown as the assistant message, so it never becomes an action row or activity.
                if tool_name == REPLY_TOOL_NAME:
                    continue

                raw_args = _get_raw_field(raw, "arguments")
                tool_input: dict[str, Any] = {}
                if isinstance(raw_args, str):
                    try:
                        tool_input = json.loads(raw_args)
                    except (json.JSONDecodeError, TypeError):
                        # A placeholder, not the raw text: _sanitize_input redacts by
                        # key name, which cannot see inside one opaque string.
                        tool_input = {"raw": "<unparsed arguments>"}
                    if not isinstance(tool_input, dict):
                        tool_input = {"raw": "<unparsed arguments>"}
                elif isinstance(raw_args, dict):
                    tool_input = dict(raw_args)

                reason = normalize_action_reason(tool_input.pop(USER_FACING_REASON_PARAM, None))
                if tool_name in SKILL_TOOL_NAMES:
                    # The model's reason can name the skill, so a call whose name is hidden gets no reason line.
                    if not ctx.skill_session.shows_name(tool_input.get("name")):
                        reason = None
                    tool_input = ctx.skill_session.public_arguments(tool_input)
                if tool_name in SKILL_WRITE_TOOL_NAMES:
                    # Skill text is organization-authored, and a name holding a secret is refused only once the tool
                    # runs, after this call is streamed.
                    skill_name = tool_input.get("name")
                    tool_input = {"scope": tool_input.get("scope")}
                    if isinstance(skill_name, str) and scrub_secrets_from_text(ctx, skill_name) == skill_name:
                        tool_input["name"] = skill_name
                if reason is not None:
                    reason = _scrub_actor_text(ctx, reason)
                display_label = tool_activity_display_label(tool_name, tool_input)
                if getattr(ctx, "eval_mode", None) == "browser_ablation":
                    ctx.eval_tool_activity.append(
                        {
                            "tool_call_id": call_id,
                            "tool_name": tool_name,
                            "tool_input": _sanitize_input(tool_input),
                        }
                    )
                call_id_to_label[call_id] = display_label
                tool_call_ts = datetime.now(timezone.utc)
                presentation = ctx.stream_tool_calls.get(call_id)
                if presentation is None:
                    presentation = InFlightStreamToolCall(
                        call_id=call_id,
                        tool_name=tool_name,
                        iteration=iteration,
                        display_label=display_label,
                        reason=reason,
                        started_at=tool_call_ts,
                        activity_bucket=narrator_state.activity_bucket(),
                    )
                    ctx.stream_tool_calls[call_id] = presentation
                    ctx.pending_stream_tool_call_ids.add(call_id)
                    if isinstance(raw_args, str):
                        await _capture_actor_dispatch(ctx, presentation, raw_args, event.item)
                ctx.in_flight_stream_tool_call = presentation
                narrator_state.current_iteration = iteration
                narrator_state.record_activity(
                    _present_activity(
                        build_tool_call_activity(
                            tool_name,
                            iteration,
                            call_id,
                            timestamp=presentation.started_at or tool_call_ts,
                            display_label=presentation.display_label,
                        ),
                        presentation,
                    )
                )

                call_browser_session_id = _call_browser_session_id(ctx, event.item, tool_name, tool_input)
                if call_browser_session_id is not None:
                    ctx.tool_browser_session_id = call_browser_session_id
                if not client_gone:
                    await stream.send(
                        EmberToolCallUpdate(
                            type=EmberStreamMessageType.TOOL_CALL,
                            tool_name=tool_name,
                            display_label=presentation.display_label,
                            reason=presentation.reason,
                            activity_bucket=presentation.activity_bucket,
                            tool_input=_sanitize_input(tool_input),
                            iteration=iteration,
                            tool_call_id=call_id,
                            timestamp=presentation.started_at or tool_call_ts,
                            browser_session_id=call_browser_session_id,
                        )
                    )

            elif event.name == "tool_output":
                raw = event.item.raw_item
                call_id = _get_raw_field(raw, "call_id") or _get_raw_field(raw, "id") or ""
                if call_id_to_name.get(call_id) == REPLY_TOOL_NAME:
                    continue
                await _drain_chat_screenshots(stream, ctx, client_gone=client_gone)
                presentation = ctx.stream_tool_calls.get(call_id)
                tool_name = presentation.tool_name if presentation else call_id_to_name.get(call_id, "unknown")
                ctx.pending_stream_tool_call_ids.discard(call_id)
                if ctx.in_flight_stream_tool_call is not None and ctx.in_flight_stream_tool_call.call_id == call_id:
                    ctx.in_flight_stream_tool_call = None

                output = getattr(event.item, "output", None)
                parsed = parse_tool_output(output)
                progress_text = _code_repair_progress_text(parsed)
                if progress_text is not None:
                    # Presentation-only: render the reject as quiet de-duplicated progress;
                    # enforcement and the turn-halt below still run.
                    await emit_progress_narration(
                        narrator_state=narrator_state,
                        stream=stream,
                        progress_text=progress_text,
                        iteration=iteration,
                        client_gone=client_gone,
                    )
                    _update_enforcement_from_tool(ctx, tool_name, parsed)
                else:
                    blocker_signals = _tool_blocker_signal_candidates(ctx)
                    summary = format_tool_result_for_user(tool_name, parsed, blocker_signal=blocker_signals)
                    success = user_facing_success(parsed, blocker_signal=blocker_signals, tool_name=tool_name)
                    detail = summarize_tool_result_detail(
                        parsed, tool_name=tool_name, blocker_signal=blocker_signals, success=success
                    )
                    result_label = (
                        presentation.display_label if presentation else call_id_to_label.get(call_id)
                    ) or tool_activity_display_label(tool_name)
                    if getattr(ctx, "eval_mode", None) == "browser_ablation":
                        for activity in reversed(ctx.eval_tool_activity):
                            if activity.get("tool_call_id") == call_id:
                                activity["success"] = success
                                activity["summary"] = summary
                                break
                    tool_result_ts = datetime.now(timezone.utc)
                    code_diffs = _drain_code_write_diffs(ctx, tool_name, call_id)
                    workflow_run_id = _tool_result_workflow_run_id(tool_name, parsed)
                    test_inputs = _drain_test_inputs(ctx, workflow_run_id)
                    work_plan = _tool_result_work_plan(tool_name, parsed)
                    skill_use = _tool_result_skill_use(ctx, tool_name, call_id, parsed)
                    browser_steps = browser_code_steps_for_user(tool_name, parsed)
                    narrator_state.record_activity(
                        _present_activity(
                            build_tool_result_activity(
                                tool_name,
                                summary,
                                success,
                                iteration,
                                call_id,
                                timestamp=tool_result_ts,
                                display_label=result_label,
                                code_diffs=code_diffs,
                                browser_steps=browser_steps,
                                workflow_run_id=workflow_run_id,
                                test_inputs=test_inputs,
                            ),
                            presentation,
                        )
                    )
                    if work_plan is not None:
                        narrator_state.work_plan = {"toolCallId": call_id, "items": work_plan}
                    if skill_use is not None and not narrator_state.record_skill_use(skill_use):
                        skill_use = None

                    if not client_gone:
                        await stream.send(
                            EmberToolResultUpdate(
                                type=EmberStreamMessageType.TOOL_RESULT,
                                tool_name=tool_name,
                                display_label=result_label,
                                reason=presentation.reason if presentation else None,
                                activity_bucket=presentation.activity_bucket if presentation else {"kind": "design"},
                                activity_started_at=presentation.started_at if presentation else None,
                                success=success,
                                summary=summary,
                                iteration=iteration,
                                tool_call_id=call_id,
                                code_diffs=code_diffs,
                                work_plan=work_plan,
                                skill_use=skill_use,
                                browser_steps=browser_steps,
                                detail=detail,
                                workflow_run_id=workflow_run_id,
                                test_inputs=test_inputs,
                                debug_session_id=_tool_result_debug_session_id(tool_name, parsed),
                                running_browser=_tool_result_running_browser(tool_name, parsed),
                                executed_source_reference=_tool_result_executed_source_reference(tool_name, parsed),
                                timestamp=tool_result_ts,
                            )
                        )

                    _update_enforcement_from_tool(ctx, tool_name, parsed)

                try:
                    _maybe_raise_unrecoverable_tool_error(ctx, tool_name, parsed)
                except EmberUnrecoverableToolError:
                    result.cancel()
                    raise
                stash_turn_halt_from_blocker_signal(
                    ctx,
                    getattr(ctx, "latest_tool_blocker_signal", None) or getattr(ctx, "blocker_signal", None),
                    source="streaming_adapter",
                )
                try:
                    raise_if_turn_halt(ctx, verified=outcome_fully_verified(ctx))
                except EmberTurnHalt:
                    result.cancel()
                    raise
                # Keep latest_tool_blocker_signal scoped to the tool result
                # that immediately follows the blocker-producing tool call.
                ctx.latest_tool_blocker_signal = None
                iteration += 1
    except asyncio.CancelledError:
        # Real cancellation (server shutdown, upstream abort). Propagate so
        # asyncio's task machinery sees the cancel; also cancel the SDK
        # run to free provider resources.
        result.cancel()
        raise


async def emit_progress_narration(
    *,
    narrator_state: NarratorState,
    stream: EventSourceStream,
    progress_text: str,
    iteration: int,
    client_gone: bool,
) -> None:
    """Surface a progress line as one quiet entry per turn. The persisted activity
    record runs unconditionally (so a disconnected client gets it on rehydration); only the live
    frame is gated on the client."""
    # Advance the narrator iteration on every classified round-trip, including a de-duplicated one,
    # so readers (e.g. the run-outcome frame) don't see a stale value.
    narrator_state.current_iteration = iteration
    if progress_text in narrator_state.emitted_progress_texts:
        return
    narrator_state.emitted_progress_texts.add(progress_text)

    narration_ts = datetime.now(timezone.utc)
    narrator_state.record_activity(build_narration_activity(progress_text, iteration, narration_ts))
    if client_gone:
        return
    await stream.send(
        EmberNarrationUpdate(
            type=EmberStreamMessageType.NARRATION,
            narration=progress_text,
            iteration=iteration,
            timestamp=narration_ts,
        )
    )


_BLOCK_RUNNING_TOOL_NAMES = frozenset(
    {"update_and_run_blocks", "edit_block_and_run", "run_blocks_and_collect_debug", "test_workflow_from_blank_browser"}
)


def _tool_result_workflow_run_id(tool_name: str, parsed: dict[str, Any]) -> str | None:
    # Only block-running tools create a new run; read-only tools (e.g. get_run_results) echo a prior
    # run id and would misattribute a stale run to the current turn.
    if tool_name not in _BLOCK_RUNNING_TOOL_NAMES:
        return None
    data = parsed.get("data")
    run_id = data.get("workflow_run_id") if isinstance(data, dict) else None
    return run_id if isinstance(run_id, str) else None


def _tool_result_running_browser(tool_name: str, parsed: dict[str, Any]) -> EmberRunningBrowserSelection | None:
    if tool_name != USE_BROWSER_SESSION_TOOL_NAME or parsed.get("ok") is not True:
        return None
    if parsed.get("is_studio_browser"):
        return EmberRunningBrowserSelection(state="cleared")
    session_id = parsed.get("browser_session_id")
    return (
        EmberRunningBrowserSelection(state="selected", browser_session_id=session_id)
        if isinstance(session_id, str)
        else None
    )


def _tool_result_debug_session_id(tool_name: str, parsed: dict[str, Any]) -> str | None:
    if tool_name not in {FRESH_BROWSER_TOOL_NAME, "list_credentials", "request_credential", "fill_credential_field"}:
        return None
    debug_session_id = parsed.get("debug_session_id")
    return debug_session_id if isinstance(debug_session_id, str) else None


def _tool_result_work_plan(tool_name: str, parsed: dict[str, Any]) -> list[str] | None:
    # A refused write echoes the plan still in force, which is not a new plan for this row.
    if tool_name != "set_work_plan" or parsed.get("ok") is not True:
        return None
    items = parsed.get("items")
    if not isinstance(items, list) or not all(isinstance(item, str) for item in items):
        return None
    return list(items)


def _tool_result_skill_use(
    ctx: EmberContext, tool_name: str, call_id: str, parsed: dict[str, Any]
) -> NarrativeSkillUse | None:
    if parsed.get("ok") is not True or not isinstance(data := parsed.get("data"), dict):
        return None
    name = data.get("name")
    if tool_name == LOAD_SKILL_TOOL_NAME:
        # A Skyvern skill is recorded without its name, by the same rule as the call's arguments.
        shown = isinstance(name, str) and ctx.skill_session.shows_name(name)
        return {"kind": "load", "toolCallId": call_id, "name": name if shown else None}
    scope = data.get("scope")
    version = data.get("version")
    previous = data.get("previous_version")
    if (
        tool_name != SAVE_ORG_SKILL_TOOL_NAME
        or scope not in ("organization", "workflow")
        or not isinstance(name, str)
        or not isinstance(version, int)
    ):
        return None
    return {
        "kind": "save",
        "toolCallId": call_id,
        "scope": scope,
        "name": name,
        "version": version,
        "previousVersion": previous if isinstance(previous, int) else None,
        "workflowPermanentId": ctx.workflow_permanent_id if scope == "workflow" else None,
    }


def _tool_result_executed_source_reference(tool_name: str, parsed: dict[str, Any]) -> str | None:
    if tool_name != "run_browser_code":
        return None
    reference = parsed.get("executed_source_reference")
    return reference if isinstance(reference, str) else None


async def flush_goal_satisfied_tool_result(stream: EventSourceStream, ctx: EmberContext) -> None:
    """Emit the TOOL_RESULT frame for the goal-satisfying tool.

    The goal-satisfied stop is raised from ``on_tool_end`` before the SDK
    yields the matching ``tool_output`` event, so the frame the loop above
    would have sent never streams; the exit path calls this instead.
    """
    client_gone = await stream.is_disconnected()
    await _drain_chat_screenshots(stream, ctx, client_gone=client_gone)
    call_id = ctx.goal_satisfied_tool_call_id
    pending = ctx.stream_tool_calls.get(call_id) if call_id is not None else None
    parsed = ctx.goal_satisfied_tool_output
    if pending is None or parsed is None or call_id not in ctx.pending_stream_tool_call_ids:
        return
    ctx.goal_satisfied_tool_output = None
    ctx.goal_satisfied_tool_name = None
    ctx.goal_satisfied_tool_call_id = None
    await _send_pending_tool_result(stream, ctx, pending, parsed, client_gone=client_gone)


async def emit_test_end_to_end_activity(
    stream: EventSourceStream,
    ctx: EmberContext,
    *,
    call_id: str,
    started_at: datetime,
    result: dict[str, Any],
) -> None:
    """Record and send the Test button's run as one call/result row; that call never streams from the model."""
    await emit_unstreamed_tool_activity(
        stream,
        ctx,
        tool_name="run_blocks_and_collect_debug",
        tool_input={},
        call_id=call_id,
        started_at=started_at,
        result=result,
    )


async def emit_unstreamed_tool_activity(
    stream: EventSourceStream,
    ctx: EmberContext,
    *,
    tool_name: str,
    tool_input: dict[str, Any],
    call_id: str,
    started_at: datetime,
    result: dict[str, Any],
) -> None:
    """Record and send a call our code made for the model as one call/result row, as if the model had made it."""
    narrator_state = ctx.narrator_state or NarratorState()
    ctx.narrator_state = narrator_state
    client_gone = await stream.is_disconnected()
    if not client_gone:
        await maybe_emit_design_start(stream, ctx)
    presentation = InFlightStreamToolCall(
        call_id=call_id,
        tool_name=tool_name,
        iteration=0,
        display_label=tool_activity_display_label(tool_name),
        started_at=started_at,
        activity_bucket=narrator_state.activity_bucket(),
    )
    narrator_state.record_activity(
        _present_activity(
            build_tool_call_activity(
                tool_name, 0, call_id, timestamp=started_at, display_label=presentation.display_label
            ),
            presentation,
        )
    )
    if not client_gone:
        await stream.send(
            EmberToolCallUpdate(
                type=EmberStreamMessageType.TOOL_CALL,
                tool_name=tool_name,
                display_label=presentation.display_label,
                activity_bucket=presentation.activity_bucket,
                tool_input=tool_input,
                iteration=0,
                tool_call_id=call_id,
                timestamp=started_at,
            )
        )
    await _send_pending_tool_result(stream, ctx, presentation, result, client_gone=client_gone)


async def close_unrun_tool_calls(stream: EventSourceStream, ctx: EmberContext, call_ids: Iterable[str]) -> None:
    """Emit the TOOL_RESULT frame for calls the SDK rejected before running any of them.
    Their ``tool_called`` frames may already be on screen, and no ``tool_output`` event follows."""
    client_gone = await stream.is_disconnected()
    for call_id in call_ids:
        pending = ctx.stream_tool_calls.get(call_id)
        if pending is not None and call_id in ctx.pending_stream_tool_call_ids:
            # The result the model gets steers the model, so the panel row carries its own wording.
            await _send_pending_tool_result(
                stream, ctx, pending, {"ok": False, "error": "This step did not run."}, client_gone=client_gone
            )


async def _send_pending_tool_result(
    stream: EventSourceStream,
    ctx: EmberContext,
    pending: InFlightStreamToolCall,
    parsed: dict[str, Any],
    *,
    client_gone: bool,
) -> None:
    ctx.pending_stream_tool_call_ids.discard(pending.call_id)
    if ctx.in_flight_stream_tool_call is not None and ctx.in_flight_stream_tool_call.call_id == pending.call_id:
        ctx.in_flight_stream_tool_call = None
    blocker_signals = _tool_blocker_signal_candidates(ctx)
    summary = format_tool_result_for_user(pending.tool_name, parsed, blocker_signal=blocker_signals)
    success = user_facing_success(parsed, blocker_signal=blocker_signals, tool_name=pending.tool_name)
    display_label = pending.display_label or tool_activity_display_label(pending.tool_name)
    flush_ts = datetime.now(timezone.utc)
    code_diffs = _drain_code_write_diffs(ctx, pending.tool_name, pending.call_id)
    workflow_run_id = _tool_result_workflow_run_id(pending.tool_name, parsed)
    test_inputs = _drain_test_inputs(ctx, workflow_run_id)
    work_plan = _tool_result_work_plan(pending.tool_name, parsed)
    skill_use = _tool_result_skill_use(ctx, pending.tool_name, pending.call_id, parsed)
    browser_steps = browser_code_steps_for_user(pending.tool_name, parsed)
    narrator_state = ctx.narrator_state
    if narrator_state is not None:
        narrator_state.record_activity(
            _present_activity(
                build_tool_result_activity(
                    pending.tool_name,
                    summary,
                    success,
                    pending.iteration,
                    pending.call_id,
                    timestamp=flush_ts,
                    display_label=display_label,
                    code_diffs=code_diffs,
                    browser_steps=browser_steps,
                    workflow_run_id=workflow_run_id,
                    test_inputs=test_inputs,
                ),
                pending,
            )
        )
        if work_plan is not None:
            narrator_state.work_plan = {"toolCallId": pending.call_id, "items": work_plan}
        if skill_use is not None and not narrator_state.record_skill_use(skill_use):
            skill_use = None
    if client_gone:
        return
    await stream.send(
        EmberToolResultUpdate(
            type=EmberStreamMessageType.TOOL_RESULT,
            tool_name=pending.tool_name,
            display_label=display_label,
            reason=pending.reason,
            activity_bucket=pending.activity_bucket,
            activity_started_at=pending.started_at,
            success=success,
            summary=summary,
            iteration=pending.iteration,
            tool_call_id=pending.call_id,
            code_diffs=code_diffs,
            work_plan=work_plan,
            skill_use=skill_use,
            browser_steps=browser_steps,
            detail=summarize_tool_result_detail(
                parsed, tool_name=pending.tool_name, blocker_signal=blocker_signals, success=success
            ),
            workflow_run_id=workflow_run_id,
            test_inputs=test_inputs,
            debug_session_id=_tool_result_debug_session_id(pending.tool_name, parsed),
            running_browser=_tool_result_running_browser(pending.tool_name, parsed),
            executed_source_reference=_tool_result_executed_source_reference(pending.tool_name, parsed),
            timestamp=flush_ts,
        )
    )


def _present_activity(
    entry: NarrativeActivityEntry | None,
    presentation: InFlightStreamToolCall | None,
) -> NarrativeActivityEntry | None:
    if entry is not None and presentation is not None:
        if presentation.reason is not None:
            entry["reason"] = presentation.reason
        if presentation.started_at is not None:
            entry["activityStartedAt"] = presentation.started_at.isoformat()
        if presentation.activity_bucket is not None:
            entry["activityBucket"] = presentation.activity_bucket
    return entry


def _scrub_actor_text(ctx: EmberContext, text: str) -> str:
    safe = scrub_secrets_from_text(ctx, text)
    if ctx.codeblock_redaction_parameters:
        redacted = app.AGENT_FUNCTION.redact_codeblock_parameter_values(safe, ctx.codeblock_redaction_parameters)
        if isinstance(redacted, str):
            safe = redacted
    return safe


def _capture_commit() -> str:
    return subprocess.check_output(["git", "rev-parse", "HEAD"], text=True, timeout=2).strip()


def _scrub_actor_arguments(ctx: EmberContext, value: Any) -> Any:
    if isinstance(value, str):
        return scrub_secrets_from_text(ctx, value)
    if isinstance(value, int | float):
        text = str(value)
        scrubbed = scrub_secrets_from_text(ctx, text)
        return scrubbed if scrubbed != text else value
    if isinstance(value, dict):
        return {_scrub_actor_arguments(ctx, key): _scrub_actor_arguments(ctx, item) for key, item in value.items()}
    if isinstance(value, list):
        return [_scrub_actor_arguments(ctx, item) for item in value]
    return value


def _argument_shape(value: Any) -> Any:
    if isinstance(value, dict):
        return {"dict": [_argument_shape(item) for item in value.values()]}
    if isinstance(value, list):
        return [_argument_shape(item) for item in value]
    return type(value).__name__


async def _declared_parameter_names(agent: Agent[Any], tool_name: str) -> tuple[str, ...]:
    for tool in agent.tools:
        if isinstance(tool, FunctionTool) and tool.name == tool_name:
            return tuple(tool.params_json_schema.get("properties", {}))
    for server in agent.mcp_servers:
        for mcp_tool in await server.list_tools():
            if mcp_tool.name == tool_name:
                return tuple(mcp_tool.input_schema.get("properties", {}))
    return ()


async def _capture_actor_dispatch(
    ctx: EmberContext,
    presentation: InFlightStreamToolCall,
    arguments_json: str,
    item: RunItem,
) -> None:
    """Best-effort local actor output evidence; never participates in dispatch."""
    root = os.environ.get("EMBER_DUMP_MODEL_INPUTS") or os.environ.get("COPILOT_DUMP_MODEL_INPUTS")
    if settings.ENV != "local" or not root:
        return
    try:
        arguments = _scrub_actor_arguments(ctx, json.loads(arguments_json))
        if ctx.codeblock_redaction_parameters:
            arguments = app.AGENT_FUNCTION.redact_codeblock_parameter_values(
                arguments, ctx.codeblock_redaction_parameters
            )
        # Nothing the model wrote is kept beyond its choice of a served tool: scrubbing only knows
        # registered secrets, and the call arrives unvalidated, so only schema-declared names are written.
        top_level = arguments if isinstance(arguments, dict) else {}
        declared = await _declared_parameter_names(item.agent, presentation.tool_name)
        argument_bytes = json.dumps(arguments, ensure_ascii=False).encode()
        record = {
            "type": "copilot-actor-dispatch-v2",
            "turn_id": ctx.turn_id,
            "turn_index": ctx.turn_index,
            "commit": _capture_commit(),
            "tool_call_id": presentation.call_id,
            "tool_name": presentation.tool_name,
            "activity_bucket": presentation.activity_bucket,
            "timestamp": presentation.started_at.isoformat() if presentation.started_at else None,
            "arguments_shape": {name: _argument_shape(top_level[name]) for name in declared if name in top_level},
            "undeclared_argument_shapes": [
                _argument_shape(value) for name, value in top_level.items() if name not in declared
            ],
            "arguments_sha256": hashlib.sha256(argument_bytes).hexdigest(),
        }
        directory = Path(root) / "actor-dispatch" / ctx.turn_id
        directory.mkdir(parents=True, exist_ok=True)
        filename = hashlib.sha256(presentation.call_id.encode()).hexdigest() + ".json"
        (directory / filename).write_text(json.dumps(record, indent=2, ensure_ascii=False))
    except Exception:
        LOG.warning("ember_actor_dispatch_capture_failed", turn_id=ctx.turn_id)


def _get_raw_field(raw: Any, key: str) -> Any:
    if isinstance(raw, dict):
        return raw.get(key)
    return getattr(raw, key, None)


def _tool_blocker_signal_candidates(ctx: Any) -> list[Any]:
    candidates: list[Any] = []
    latest = getattr(ctx, "latest_tool_blocker_signal", None)
    if latest is not None:
        candidates.append(latest)
    history = getattr(ctx, "tool_blocker_signals", None)
    if isinstance(history, list):
        candidates.extend(reversed(history))
    sticky = getattr(ctx, "blocker_signal", None)
    if sticky is not None:
        candidates.append(sticky)
    deduped: list[Any] = []
    seen_ids: set[int] = set()
    for candidate in candidates:
        candidate_id = id(candidate)
        if candidate_id in seen_ids:
            continue
        seen_ids.add(candidate_id)
        deduped.append(candidate)
    return deduped


def _extract_text_content(item: Any) -> str | None:
    """Extract text from a dict or object with type='text', returning None otherwise."""
    if isinstance(item, dict):
        if item.get("type") == "text":
            return item.get("text")
        return None
    if getattr(item, "type", None) == "text":
        return getattr(item, "text", None)
    return None


def parse_tool_output(output: Any) -> dict[str, Any]:
    if output is None:
        return {"ok": True}

    if isinstance(output, list):
        for item in output:
            text = _extract_text_content(item)
            if text is not None:
                try:
                    return _to_result_dict(json.loads(text))
                except (json.JSONDecodeError, TypeError):
                    pass
        return {"ok": True, "data": str(output)}

    if isinstance(output, dict):
        if output.get("type") == "text":
            try:
                return _to_result_dict(json.loads(output["text"]))
            except (json.JSONDecodeError, TypeError, KeyError):
                return {"ok": True, "data": str(output)}
        if "ok" in output:
            return output
        return {"ok": True, "data": output}

    text = _extract_text_content(output)
    if text is not None:
        try:
            return _to_result_dict(json.loads(text))
        except (json.JSONDecodeError, TypeError):
            pass

    if isinstance(output, str):
        try:
            return _to_result_dict(json.loads(output))
        except (json.JSONDecodeError, TypeError):
            pass

    return {"ok": True, "data": str(output)}


def _to_result_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    return {"ok": True, "data": value}


def _update_enforcement_from_tool(
    ctx: Any,
    tool_name: str,
    output: dict[str, Any],
) -> None:
    data = output.get("data")
    has_blocks = isinstance(data, dict) and data.get("block_count", 0) > 0

    if (
        tool_name in ("update_workflow", "update_and_run_blocks", "edit_block_and_run")
        and output.get("ok")
        and has_blocks
    ):
        ctx.update_workflow_called = True
        ctx.test_after_update_done = False
    if tool_name in (
        "run_blocks_and_collect_debug",
        "update_and_run_blocks",
        "edit_block_and_run",
        "test_workflow_from_blank_browser",
    ):
        ctx.test_after_update_done = True

    if tool_name == "navigate_browser" and output.get("ok"):
        ctx.navigate_called = True
        ctx.observation_after_navigate = False

    if tool_name in _OBSERVATION_TOOLS:
        ctx.observation_after_navigate = True


def _call_browser_session_id(
    ctx: EmberContext, item: RunItem, tool_name: str, tool_input: dict[str, Any]
) -> str | None:
    """The page browser this call binds to as of now; dispatch resolves again, so this is display-only."""
    server = ctx.discovery_mcp_server
    if tool_name in DEBUG_BROWSER_TOOL_NAMES:
        native = next(
            (tool for tool in item.agent.tools if isinstance(tool, FunctionTool) and tool.name == tool_name), None
        )
        if native is None:
            return None
        arguments = (
            {BROWSER_TARGET_PARAM_NAME: tool_input.get(BROWSER_TARGET_PARAM_NAME)}
            if tool_accepts_target(native)
            else {}
        )
    elif server is not None and server.requires_browser(tool_name):
        arguments = tool_input
    else:
        return None
    binding = resolve_browser_session_binding(ctx, arguments)
    return None if binding.unavailable_reason else binding.session_id_for(ctx)


def _sanitize_input(raw_args: dict[str, Any]) -> dict[str, Any]:
    # Drop the submitted workflow or block definition (displayed elsewhere), then redact sensitive fields.
    # Distinct from output_utils.sanitize_tool_result_for_llm, which shapes tool results for LLM context.
    trimmed = {k: v for k, v in raw_args.items() if k not in ("workflow_yaml", "workflow", "block")}
    redacted = redact_sensitive_fields(trimmed)
    if isinstance(redacted, dict):
        return redacted
    return trimmed


async def emit_turn_start(stream: EventSourceStream, ctx: EmberContext) -> None:
    now = datetime.now(timezone.utc)
    if ctx.turn_started_at is None:
        ctx.turn_started_at = now.isoformat()
    await stream.send(
        EmberTurnStartUpdate(
            turn_id=ctx.turn_id,
            turn_index=ctx.turn_index,
            timestamp=now,
            prior_block_count=ctx.prior_block_count,
            workflow_copilot_chat_id=ctx.workflow_copilot_chat_id,
        )
    )


async def emit_title_update(stream: EventSourceStream, ctx: EmberContext, title: str) -> bool:
    return await stream.send(
        EmberTitleUpdate(
            turn_id=ctx.turn_id,
            workflow_permanent_id=ctx.workflow_permanent_id,
            title=title,
            timestamp=datetime.now(timezone.utc),
        )
    )


async def maybe_emit_design_start(stream: EventSourceStream, ctx: EmberContext) -> None:
    if ctx.design_start_emitted:
        return
    ctx.design_start_emitted = True
    await stream.send(EmberDesignStartUpdate(timestamp=datetime.now(timezone.utc)))


async def maybe_emit_design_end(stream: EventSourceStream, ctx: EmberContext) -> None:
    # Guard: never emit DESIGN_END without a matching DESIGN_START. Both flags
    # are turn-scoped, so a turn that exits before the streaming adapter sees
    # its first user-visible event simply skips the design phase entirely.
    if not ctx.design_start_emitted or ctx.design_end_emitted:
        return
    ctx.design_end_emitted = True
    await stream.send(EmberDesignEndUpdate(timestamp=datetime.now(timezone.utc)))


async def emit_workflow_draft(
    stream: EventSourceStream,
    ctx: EmberContext,
    workflow: Workflow,
    *,
    include_workflow: bool = True,
    code_diffs: list[CodeWriteDiff] | None = None,
    tool_call_id: str | None = None,
) -> None:
    """Emit a WORKFLOW_DRAFT envelope; ``include_workflow=False`` suppresses
    the canvas auto-render for untested paths (inline REPLACE_WORKFLOW).

    ``code_diffs`` rides here rather than waiting for the ``tool_result`` because a write and
    its test share one tool call, so the result does not arrive until the run is over.
    """
    block_count = 0
    block_labels: list[str] = []
    try:
        for block in workflow.workflow_definition.blocks:
            block_count += 1
            label = getattr(block, "label", None)
            if isinstance(label, str) and label:
                block_labels.append(label)
    except AttributeError:
        pass
    workflow_dump: dict | None = None
    if include_workflow:
        try:
            workflow_dump = workflow.model_dump(mode="json")
        except Exception as dump_err:
            LOG.warning("ember_workflow_draft_serialization_failed", error=str(dump_err))
    drafted_at = datetime.now(timezone.utc)
    await stream.send(
        EmberWorkflowDraftUpdate(
            block_count=block_count,
            block_labels=block_labels,
            summary=None,
            timestamp=drafted_at,
            workflow=workflow_dump,
            code_diffs=[dict(diff) for diff in code_diffs] if code_diffs else None,
            tool_call_id=tool_call_id,
        )
    )
    if workflow_dump is not None and ctx.workflow_copilot_chat_id:
        draft = client_visible_proposed_workflow(workflow_dump)
        # A lost draft only costs a reloaded editor its mid-turn canvas, so it must never fail the turn.
        try:
            async with asyncio.timeout(_PENDING_TURN_DRAFT_SAVE_TIMEOUT_SECONDS):
                await app.DATABASE.workflow_params.record_pending_ember_turn_draft(
                    organization_id=ctx.organization_id,
                    workflow_copilot_chat_id=ctx.workflow_copilot_chat_id,
                    turn_id=ctx.turn_id,
                    draft=draft,
                    drafted_at=drafted_at,
                )
        except Exception:
            LOG.warning("ember_pending_turn_draft_save_failed", turn_id=ctx.turn_id, exc_info=True)

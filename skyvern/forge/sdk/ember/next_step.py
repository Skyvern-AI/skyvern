from __future__ import annotations

import asyncio
import json
import unicodedata
from typing import Any, get_args

import structlog
from pydantic import JsonValue, ValidationError

from skyvern.forge import app
from skyvern.forge.prompts import prompt_engine
from skyvern.forge.sdk.api.llm.api_handler_factory import get_org_aware_secondary_llm_api_handler
from skyvern.forge.sdk.ember.ask_user import QuestionInteraction
from skyvern.forge.sdk.ember.context import (
    AgentResult,
    EmberContext,
    NarrativeNextStep,
    NextStepJob,
    NextStepWay,
)
from skyvern.forge.sdk.ember.output_policy import raw_secret_label
from skyvern.forge.sdk.ember.request_policy import persisted_steer_message_texts
from skyvern.forge.sdk.ember.secret_scrub import scrub_secrets_from_text
from skyvern.forge.sdk.schemas.ember import EmberChatSender
from skyvern.forge.sdk.workflow.models.parameter import is_secret_input_parameter
from skyvern.forge.sdk.workflow.schedules import validate_timezone_name
from skyvern.utils.raw_secret_redaction import redact_raw_secrets_for_prompt

LOG = structlog.get_logger()

_TEMPLATE = "ember-next-step"
EMBER_NEXT_STEP_PROMPT_NAME = "workflow-copilot-next-step"
_TIMEOUT_SECONDS = 30.0
_WORDS_MAX_CHARS = 20_000
_HIDDEN_UNICODE_CATEGORIES = frozenset(("Cc", "Cf", "Cs", "Zl", "Zp"))
_READINGS: set[asyncio.Task[dict[str, JsonValue] | None]] = set()


def read_next_step(ctx: EmberContext) -> None:
    """Read from the chat, in the background, how the user wants to start the workflow again. Nothing waits for
    the answer: without it the card offers every way alike."""
    try:
        if not ctx.client_supports_next_step_card or _has_secret_input(ctx):
            return
        messages = _said_by_user(ctx)
        if not messages or (ctx.next_step_reading is not None and ctx.next_step_reading[0] == messages):
            return
        task = asyncio.create_task(_read(ctx, messages))
        ctx.next_step_reading = (messages, task)
        _READINGS.add(task)
        task.add_done_callback(_READINGS.discard)
    except Exception:
        LOG.warning("ember_next_step_start_failed", workflow_permanent_id=ctx.workflow_permanent_id, exc_info=True)


async def _read(ctx: EmberContext, messages: list[str]) -> dict[str, JsonValue] | None:
    try:
        prompt = prompt_engine.load_prompt(
            template=_TEMPLATE, jobs=get_args(NextStepJob), messages=json.dumps(messages, ensure_ascii=False)
        )
        handler = get_org_aware_secondary_llm_api_handler(default=app.SECONDARY_LLM_API_HANDLER)
        async with asyncio.timeout(_TIMEOUT_SECONDS):
            answer = await handler(
                prompt=prompt, prompt_name=EMBER_NEXT_STEP_PROMPT_NAME, organization_id=ctx.organization_id
            )
    except Exception as exc:
        # A provider traceback can quote the prompt, which holds the user's words.
        LOG.warning(
            "ember_next_step_failed",
            workflow_permanent_id=ctx.workflow_permanent_id,
            exception_type=type(exc).__name__,
        )
        return None
    return answer if isinstance(answer, dict) else None


def _answers(raw_question: dict[str, Any] | QuestionInteraction) -> list[str]:
    """What the user clicked and typed in a question of Ember's, each answer with what was asked."""
    try:
        question = QuestionInteraction.model_validate(raw_question)
    except ValidationError:
        return []
    if question.status != "resolved" or (response := question.response) is None or response.skipped:
        return []
    answers = {answer.part_id: answer for answer in response.answers}
    texts: list[str] = []
    for part in question.parts:
        if (answer := answers.get(part.part_id)) is None:
            continue
        # A choice that Ember marked with a connected account stays out.
        words = [item.text for item in part.choices if item.choice_id == answer.choice_id and item.account is None]
        if answer.text and not response.raw_secret_detected:
            words.append(answer.text)
        if words:
            texts.append(f"[Asked: {part.prompt}] {', '.join(words)}")
    if response.text and not response.raw_secret_detected:
        asked = " ".join(part.prompt for part in question.parts)
        texts.append(f"[Asked: {asked}] {response.text}")
    return texts


def _said_by_user(ctx: EmberContext) -> list[str]:
    """The user's side of this chat, turn by turn: what they typed, and how they answered Ember's questions."""
    texts: list[str] = []
    for row in ctx.prior_user_messages:
        if row.sender == EmberChatSender.USER:
            texts.append(row.content)
        elif row.sender == EmberChatSender.AI and row.narrative_payload is not None:
            for raw_question in row.narrative_payload.get("questionInteractions", []):
                texts.extend(_answers(raw_question))
            for steer in row.narrative_payload.get("steerMessages", []):
                texts.extend(item.text for item in persisted_steer_message_texts(steer))
    if ctx.request_policy is not None:
        typed, start = ctx.request_policy.canonical_user_message.strip(), 0
        for before, after, question in ctx.answered_questions:
            texts += [typed[start:before], *_answers(question)]
            start = after
        texts.append(typed[start:])
    return _newest([text for text in texts if text.strip()])


def _newest(texts: list[str]) -> list[str]:
    """The newest texts that fit, without their secrets. One text gets at most half of the room, so that one large
    paste can't push out the request; a text that is cut keeps its start and its end."""
    kept: list[str] = []
    left = _WORDS_MAX_CHARS
    for raw_text in reversed(texts):
        if left <= 0:
            break
        text = redact_raw_secrets_for_prompt(raw_text)
        room = min(left, _WORDS_MAX_CHARS // 2)
        half = room // 2
        kept.append(text if len(text) <= room else f"{text[:half]} … {text[half - room :]}")
        left -= min(len(text), room)
    return kept[::-1]


def _whole_test_worked(ctx: EmberContext) -> bool:
    return (
        ctx.last_test_ok is True
        and ctx.last_full_workflow_test_ok is True
        and not ctx.last_test_suspicious_success
        and ctx.canonical_workflow_unavailable is None
    )


def _has_secret_input(ctx: EmberContext) -> bool:
    workflow = ctx.staged_workflow or ctx.saved_workflow
    return workflow is not None and any(map(is_secret_input_parameter, workflow.workflow_definition.parameters))


def _safe_line(ctx: EmberContext, value: JsonValue, limit: int = 256) -> str | None:
    if not isinstance(value, str) or len(value) > limit or not value.strip():
        return None
    if any(unicodedata.category(char) in _HIDDEN_UNICODE_CATEGORIES for char in value):
        return None
    if raw_secret_label(value) is not None or scrub_secrets_from_text(ctx, value) != value:
        return None
    return value


def _way(answer: dict[str, JsonValue]) -> NextStepWay | None:
    words = answer.get("start_words")
    way = answer.get("way") if isinstance(words, str) and words.strip() else None
    return way if way in get_args(NextStepWay) else None


def _rhythm(ctx: EmberContext, answer: dict[str, JsonValue]) -> tuple[str | None, str | None]:
    named = answer.get("timezone") or None
    timezone = _safe_line(ctx, named, 64)
    if timezone is not None:
        try:
            validate_timezone_name(timezone)
        except ValueError:
            timezone = None
    # In another zone than the one that the user named, the workflow would start at the wrong time.
    cron = _safe_line(ctx, answer.get("cron"), 64) if timezone or not named else None
    # The card, the schedule route and the scheduler each read a sixth field differently.
    return cron if cron is not None and len(cron.split()) == 5 else None, timezone


def _next_step(ctx: EmberContext, *, draft_turn_id: str | None) -> NarrativeNextStep:
    task = ctx.next_step_reading[1] if ctx.next_step_reading is not None else None
    if task is not None and not task.done():
        LOG.info("ember_next_step_late", workflow_permanent_id=ctx.workflow_permanent_id)
    answer = (task.result() if task is not None and task.done() and not task.cancelled() else None) or {}
    job = answer.get("job")
    way = _way(answer)
    cron, timezone = _rhythm(ctx, answer) if way == "schedule" else (None, None)
    return {
        "chatRead": bool(answer),
        "job": job if job in get_args(NextStepJob) else None,
        "brings": _safe_line(ctx, answer.get("brings"), 40),
        "way": way,
        "cron": cron,
        "timezone": timezone,
        "emailFrom": _safe_line(ctx, answer.get("email_from")),
        "emailSubject": _safe_line(ctx, answer.get("email_subject")),
        "draftTurnId": draft_turn_id,
    }


def attach_next_step(ctx: EmberContext, result: AgentResult, *, is_saved_workflow: bool) -> None:
    payload = result.narrative_payload
    if payload is None or not _whole_test_worked(ctx):
        return
    facts = payload.get("turnFacts")
    if not facts or not facts["runId"] or facts["runCompleted"] is not True or facts["terminalCause"] is not None:
        return
    if result.updated_workflow is not None and payload.get("proposalDisposition") == "review_tested":
        payload["nextStep"] = _next_step(ctx, draft_turn_id=ctx.proposal_owner_turn_id or ctx.turn_id)
    elif is_saved_workflow:
        payload["nextStep"] = _next_step(ctx, draft_turn_id=None)

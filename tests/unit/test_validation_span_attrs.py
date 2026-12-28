"""Tests for the ``validation.decision`` / ``validation.reasoning_kind`` span
attributes (SKY-9174, Part D.3).

The two attributes give us a post-merge logfire signal for when a validation
block's LLM reasons literally and/or terminates — the failure mode Part D aims
to reduce. Query shape::

    SELECT COUNT(*) FROM records
    WHERE span_name = 'skyvern.agent.step_body'
      AND attributes->>'validation.decision' = 'terminate'
      AND attributes->>'validation.reasoning_kind' = 'literal'
      AND start_timestamp > now() - INTERVAL '24 hours';

Pre-fix this count should be non-trivial; post-fix it should trend to zero on
the copilot-v2 cohort. These tests cover the attribute-writing logic directly
(the helper is pure, so we don't need to drive the full agent step).
"""

from __future__ import annotations

from datetime import UTC, datetime

import opentelemetry.trace as otel_trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from skyvern.forge.agent import record_validation_span_attrs
from skyvern.forge.sdk.db.enums import TaskType
from skyvern.webeye.actions.actions import (
    Action,
    ActionType,
    CompleteAction,
)
from tests.unit.helpers import make_organization, make_task

STEP_SPAN_NAME = "skyvern.agent.validation_step_body_fixture"


def _validation_task() -> object:
    now = datetime.now(UTC)
    org = make_organization(now)
    return make_task(now, org, task_type=TaskType.validation)


def _run_with_span(task: object, actions: list[Action]) -> dict:
    """Start a span, invoke the helper inside it, end the span. Return the
    span's attribute dict via the in-memory exporter."""
    tracer = otel_trace.get_tracer("sky-9174-test")
    with tracer.start_as_current_span(STEP_SPAN_NAME) as span:
        record_validation_span_attrs(span, task, actions)
    return {}  # attrs read from the exporter by the caller


def _span_attrs(span_exporter: InMemorySpanExporter) -> dict:
    span = next((s for s in span_exporter.get_finished_spans() if s.name == STEP_SPAN_NAME), None)
    assert span is not None, "expected fixture span to be recorded"
    return dict(span.attributes or {})


def _complete_action(reasoning: str) -> CompleteAction:
    return CompleteAction(
        reasoning=reasoning,
        intention=reasoning,
        action_type=ActionType.COMPLETE,
    )


def test_complete_with_literal_reasoning_records_literal(span_exporter: InMemorySpanExporter) -> None:
    """Symmetric — a literal COMPLETE is harmless but we still tag it, because
    the post-merge dashboard cares about the distribution across both axes,
    not just the terminate one."""
    task = _validation_task()
    actions = [_complete_action("The page contains the exact phrase 'Your message has been sent'.")]
    _run_with_span(task, actions)
    attrs = _span_attrs(span_exporter)
    assert attrs.get("validation.decision") == "complete"
    assert attrs.get("validation.reasoning_kind") == "literal"

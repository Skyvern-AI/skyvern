from __future__ import annotations

import asyncio
from dataclasses import fields as dataclass_fields
from typing import Any

import pytest

from skyvern.forge.sdk.api.llm.model_usage import (
    ModelUsageEvent,
    _emit_direct_ember_model_usage,
    _emit_model_usage,
    normalize_gen_ai_provider,
)
from skyvern.forge.sdk.ember.cost_telemetry import (
    current_ember_cost,
    ember_cost_scope,
)


class CapturingLogger:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []

    def info(self, event: str, **fields: Any) -> None:
        self.events.append((event, fields))


def test_direct_event_is_a_closed_content_free_scalar_schema() -> None:
    logger = CapturingLogger()
    event = ModelUsageEvent(
        request_model="vertex_ai/gemini-3-flash-preview",
        response_model="gemini-3-flash-preview",
        provider_name="vertex_ai",
        input_tokens=12,
        output_tokens=3,
        cache_creation_tokens=4,
        prompt_name="workflow-copilot-raw-secret-safety",
    )

    _emit_direct_ember_model_usage(event, logger=logger)

    fields = logger.events[0][1]
    assert set(fields) == {
        "log_code",
        "gen_ai.operation.name",
        "gen_ai.request.model",
        "gen_ai.response.model",
        "gen_ai.provider.name",
        "gen_ai.usage.input_tokens",
        "gen_ai.usage.output_tokens",
        "gen_ai.usage.cache_creation.input_tokens",
        "gen_ai.agent.name",
        "llm.prompt_name",
    }
    assert all(isinstance(value, (str, int, float)) for value in fields.values())
    assert {field.name for field in dataclass_fields(ModelUsageEvent)} == {
        "request_model",
        "response_model",
        "provider_name",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_creation_tokens",
        "cost",
        "cost_source",
        "prompt_name",
        "model_call_index",
        "cache_mode",
        "cache_breakpoint_count",
        "cache_stable_prefix_chars",
        "ref_tool_outputs_escaped",
        "agent_name",
        "api_host",
    }
    assert normalize_gen_ai_provider(event.provider_name, event.response_model) == "gcp.vertex_ai"


@pytest.mark.asyncio
async def test_cost_ledger_isolates_concurrent_turns_and_closes_inherited_background_scope() -> None:
    logger = CapturingLogger()
    background_ready = asyncio.Event()
    background_release = asyncio.Event()

    async def record_later() -> None:
        background_ready.set()
        await background_release.wait()
        _emit_model_usage(
            ModelUsageEvent(request_model="model", cost=10.0, cost_source="litellm_estimate"), logger=logger
        )
        assert current_ember_cost() is None

    async def turn(amount: float) -> dict[str, object] | None:
        with ember_cost_scope():
            _emit_model_usage(
                ModelUsageEvent(request_model="model", cost=amount, cost_source="litellm_estimate"),
                logger=logger,
            )
            await asyncio.sleep(0)
            return current_ember_cost()

    left, right = await asyncio.gather(turn(0.1), turn(0.2))
    assert left is not None and left["known_cost_usd"] == pytest.approx(0.1)
    assert right is not None and right["known_cost_usd"] == pytest.approx(0.2)
    with ember_cost_scope() as ledger:
        task = asyncio.create_task(record_later())
        await background_ready.wait()
    background_release.set()
    await task
    assert ledger.observed_call_count == 0

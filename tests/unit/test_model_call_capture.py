from __future__ import annotations

import dataclasses
import json
from collections.abc import Callable
from typing import Any

import pytest
from agents import AgentOutputSchema, ModelSettings
from agents.extensions.models.litellm_model import LitellmModel
from agents.items import ModelResponse, TResponseInputItem, TResponseStreamEvent
from agents.models.interface import ModelTracing
from agents.tool import Tool
from litellm.types.utils import ModelResponse as LiteLLMModelResponse
from structlog.testing import capture_logs

from skyvern.forge import app
from skyvern.forge.sdk.api.llm.agents_model import (
    SkyvernLitellmModel,
    current_model_call_telemetry,
)
from skyvern.forge.sdk.api.llm.model_input_capture import (
    WITHHELD_IMAGE_URL,
    ModelCallObserver,
    ModelCallRecord,
)
from tests.unit._agents_model_fakes import (
    _completion,
    _ember_model,
    _lookup_number,
    _request_bytes,
)

pytestmark = pytest.mark.usefixtures("gpt56_litellm_models")

_SECRET = "SYNTH-SECRET-41c7"  # gitleaks:allow
_USER_42: list[TResponseInputItem] = [{"role": "user", "content": "Return 42"}]


def _observer(
    max_record_bytes: int = 1 << 20,
    redaction_parameters: Callable[[], dict[str, Any]] | None = None,
    sink: Callable[[ModelCallRecord], None] | None = None,
) -> tuple[ModelCallObserver, list[ModelCallRecord]]:
    records: list[ModelCallRecord] = []
    return ModelCallObserver(sink or records.append, max_record_bytes, redaction_parameters), records


async def _dispatch(
    model: LitellmModel,
    *,
    stream: bool,
    system_instructions: str | None = "You are concise.",
    input: str | list[TResponseInputItem] = _USER_42,
    model_settings: ModelSettings | None = None,
    tools: list[Tool] | None = None,
    output_schema: AgentOutputSchema[Any] | None = None,
    telemetry_seen: list[tuple[int, int | None]] | None = None,
) -> ModelResponse | list[TResponseStreamEvent]:
    settings = model_settings or ModelSettings(temperature=0, include_usage=True)
    sent_tools = [_lookup_number] if tools is None else tools
    if not stream:
        return await model.get_response(
            system_instructions, input, settings, sent_tools, output_schema, [], ModelTracing.DISABLED
        )
    events: list[TResponseStreamEvent] = []
    async for event in model.stream_response(
        system_instructions, input, settings, sent_tools, output_schema, [], ModelTracing.DISABLED
    ):
        events.append(event)
        telemetry = current_model_call_telemetry()
        if telemetry is not None and telemetry_seen is not None:
            telemetry_seen.append((telemetry.model_call_index, telemetry.cache_write_tokens))
    return events


def _capped_scrubber(
    value: Any, parameters: dict[str, Any], *, max_disclosure_chars: int | None = None, **_: Any
) -> Any:
    cap = 64 * 1024 if max_disclosure_chars is None else max_disclosure_chars
    if len(json.dumps(value)) > cap:
        return "[REDACTED]"

    def scrub(item: Any) -> Any:
        if isinstance(item, str):
            for secret in parameters.values():
                item = item.replace(secret, "[redacted]")
            return item
        if isinstance(item, dict):
            return {key: scrub(nested) for key, nested in item.items()}
        if isinstance(item, list):
            return [scrub(nested) for nested in item]
        return item

    return scrub(value)


@pytest.mark.asyncio
@pytest.mark.parametrize("hook", ["test-scrubber", "base-no-op", "no-params"])
async def test_registered_secrets_never_reach_records_or_logs(monkeypatch: pytest.MonkeyPatch, hook: str) -> None:
    sent: list[dict[str, Any]] = []

    async def fake_acompletion(**kwargs: Any) -> LiteLLMModelResponse:
        sent.append(kwargs)
        return _completion()

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)
    if hook == "test-scrubber":
        monkeypatch.setattr(app.AGENT_FUNCTION, "redact_codeblock_parameter_values", _capped_scrubber)
        monkeypatch.setattr(app.AGENT_FUNCTION, "can_redact_codeblock_parameter_values", lambda: True)
    observer, records = _observer(redaction_parameters=None if hook == "no-params" else lambda: {"token": _SECRET})
    model_settings = ModelSettings(
        include_usage=True,
        extra_headers={"Authorization": f"Bearer {_SECRET}"},
        extra_query={"sig": _SECRET},
        metadata={"m": _SECRET},
        extra_args={"fallbacks": [{"model": "gpt-5.6-terra", "api_key": _SECRET}], "vertex_credentials": _SECRET},
    )
    input: list[TResponseInputItem] = [
        {
            "role": "user",
            "content": [
                {"type": "input_text", "text": f"use {_SECRET} " + "y" * 70_000},
                {"type": "input_image", "image_url": f"https://bucket.example.test/a.png?X-Sig={_SECRET}"},
                {"type": "input_image", "image_url": "data:image/png;base64,AAAA"},
            ],
        }
    ]

    def build(with_observer: ModelCallObserver | None) -> SkyvernLitellmModel:
        return _ember_model(
            model="openai/gpt-5.6",
            base_url=f"https://user:{_SECRET}@llm.example.test/v1?sig={_SECRET}",
            api_key=_SECRET,
            next_model_call_index=lambda: 1,
            observer=with_observer,
        )

    baseline = await _dispatch(build(None), stream=False, input=input, model_settings=model_settings)
    with capture_logs() as logs:
        observed = await _dispatch(build(observer), stream=False, input=input, model_settings=model_settings)

    assert observed == baseline
    assert _request_bytes(sent[0]) == _request_bytes(sent[1])
    (record,) = records
    assert _SECRET not in repr(logs)
    assert record.exact_replay is False
    resupplied = {
        "api_key",
        "model_settings.extra_args.fallbacks",
        "model_settings.extra_args.vertex_credentials",
    }
    blockers = {
        "base_url",
        "fallback_request",
        "model_settings.extra_headers",
        "model_settings.extra_query",
        "model_settings.metadata",
        "image_bytes:request/input/0/content/1",
    }
    assert resupplied | blockers <= set(record.missing)
    assert blockers <= set(record.replay_blockers) and resupplied.isdisjoint(record.replay_blockers)
    assert "redaction_not_requested" not in record.replay_blockers
    if hook == "base-no-op":
        assert _SECRET not in repr(record)
        assert record.request_json is record.response_json is None
        assert {"redaction_unavailable", "request_json"} <= set(record.replay_blockers)
        return
    assert record.request_json is not None and WITHHELD_IMAGE_URL in record.request_json
    request = json.loads(record.request_json)
    assert request["base_url"] == "https://llm.example.test/v1"
    assert record.unscrubbed_images == 1
    if hook == "no-params":
        assert {"redaction_not_requested"} == set(record.missing) & {
            "redaction_not_requested",
            "redaction_unavailable",
            "redacted_values",
        }
        unregistered_text = request.pop("input")[0]["content"][0]["text"]
        assert unregistered_text.startswith(f"use {_SECRET} ")
        assert _SECRET not in json.dumps(request)
        assert _SECRET not in repr(dataclasses.replace(record, request_json=None))
        return
    assert _SECRET not in repr(record)
    assert len(record.request_json) > 64 * 1024 and "[redacted]" in record.request_json
    assert "redacted_values" in record.missing and "redaction_not_requested" not in record.missing

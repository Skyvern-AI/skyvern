from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from typing import Any, cast

import litellm
import pytest
from agents import AgentOutputSchema, ModelSettings
from agents.extensions.models.litellm_model import LitellmModel
from agents.items import ModelResponse, TResponseInputItem, TResponseStreamEvent
from agents.models.interface import ModelTracing
from agents.tool import FunctionTool, Tool
from litellm.types.llms.openai import ResponseCompletedEvent as LiteLLMResponseCompletedEvent
from litellm.types.llms.openai import ResponsesAPIResponse
from litellm.types.utils import ModelResponse as LiteLLMModelResponse
from openai import AsyncStream
from openai.types.chat import ChatCompletionChunk
from pydantic import BaseModel, JsonValue, TypeAdapter
from pydantic_core import to_jsonable_python
from structlog.testing import capture_logs

from skyvern.forge import app
from skyvern.forge.sdk.api.llm.agents_model import (
    ModelCallTelemetry,
    SkyvernLitellmModel,
    _model_call_telemetry_scope,
    current_model_call_telemetry,
)
from skyvern.forge.sdk.api.llm.agents_model_resolver import resolve_agents_model
from skyvern.forge.sdk.api.llm.config_registry import LLMConfigRegistry
from skyvern.forge.sdk.api.llm.model_input_capture import (
    MODEL_CALL_FIDELITY,
    MODEL_CALL_RECORD_VERSION,
    WITHHELD_IMAGE_URL,
    ModelCallObserver,
    ModelCallRecord,
    PendingModelCall,
)
from skyvern.schemas.llm import LLMConfig
from tests.unit._agents_model_fakes import (
    _AZURE_BASE,
    _CACHED_PROMPT,
    _GPT_TOOL_HISTORY,
    _RESPONSE_ITERATOR,
    _ChunkStream,
    _completion,
    _drained_then_chunks,
    _ember_model,
    _gpt_route_settings,
    _lookup_number,
    _request_bytes,
    _responses_completion,
    _router_hop,
    _stream_chunks,
)

pytestmark = pytest.mark.usefixtures("gpt56_litellm_models")

_ROW_KEY = "sk-row-key"
_PATH_BASE = "https://llm.example.test/v1"
_SECRET = "SYNTH-SECRET-41c7"  # gitleaks:allow
_USER_42: list[TResponseInputItem] = [{"role": "user", "content": "Return 42"}]


class _Answer(BaseModel):
    value: int


async def _not_invoked(_ctx: object, _args: str) -> str:
    raise AssertionError("a replay never runs a tool")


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


async def _replay_chat(record: ModelCallRecord) -> None:
    assert record.request_json is not None
    request = json.loads(record.request_json)
    tools: list[Tool] = [
        FunctionTool(
            name=tool["name"],
            description=tool["description"],
            params_json_schema=tool["params_json_schema"],
            on_invoke_tool=_not_invoked,
            strict_json_schema=tool["strict_json_schema"],
        )
        for tool in request["tools"]["tools"]
    ]
    await LitellmModel(model=request["model"], base_url=request["base_url"])._fetch_response(
        request["system_instructions"],
        request["input"],
        TypeAdapter(ModelSettings).validate_python(request["model_settings"]),
        tools,
        None,
        [],
        cast(Any, None),
        ModelTracing.DISABLED,
        stream=request["stream"],
    )


def _comparable(result: ModelResponse | list[TResponseStreamEvent]) -> JsonValue:
    # The Responses-to-chat conversion mints a random response id per call.
    data: JsonValue = to_jsonable_python(result, fallback=str)
    output = data.get("output") if isinstance(data, dict) else None
    for item in output if isinstance(output, list) else []:
        provider_data = item.get("provider_data") if isinstance(item, dict) else None
        if isinstance(provider_data, dict):
            provider_data.pop("response_id", None)
    return data


def _without_key(kwargs: dict[str, Any]) -> bytes:
    return _request_bytes({key: value for key, value in kwargs.items() if key != "api_key"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "model_name", "stream"),
    [
        ("chat", "openai/gpt-5.6", False),
        ("chat-stream", "openai/gpt-5.6", True),
        ("resolver", "openai/gpt-5.6", False),
        ("responses", "azure/gpt-5.6-terra", False),
        ("responses-stream", "azure/gpt-5.6-terra", True),
        ("azure-responses-output-schema", "azure/responses/gpt-6.1-sol", False),
    ],
)
async def test_a_record_holds_the_dispatched_request_and_rebuilds_it(
    monkeypatch: pytest.MonkeyPatch, case: str, model_name: str, stream: bool
) -> None:
    sent: list[dict[str, Any]] = []
    streams: list[_ChunkStream] = []

    async def fake_acompletion(**kwargs: Any) -> Any:
        sent.append(kwargs)
        if kwargs.get("stream"):
            streams.append(_ChunkStream(_stream_chunks()))
            return cast(AsyncStream[ChatCompletionChunk], streams[-1])
        return _completion()

    async def raw_stream() -> AsyncIterator[LiteLLMResponseCompletedEvent]:
        yield LiteLLMResponseCompletedEvent(type="response.completed", response=_responses_completion())

    async def fake_aresponses(**kwargs: Any) -> Any:
        sent.append(kwargs)
        return raw_stream() if kwargs["stream"] else _responses_completion()

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)
    monkeypatch.setattr("litellm.aresponses", fake_aresponses)
    monkeypatch.setattr(_RESPONSE_ITERATOR, _drained_then_chunks)
    monkeypatch.setattr("agents.extensions.models.litellm_model.time.time", lambda: 1.0)
    monkeypatch.setitem(
        LLMConfigRegistry._configs,
        "CAPTURE_TEST",
        LLMConfig(model_name, [], supports_vision=False, add_assistant_prefix=False, reasoning_effort="medium"),
    )
    responses_route = model_name.startswith("azure/")
    observer, records = _observer()
    dispatch: dict[str, Any] = {"stream": stream}
    if responses_route:
        dispatch.update(
            system_instructions=_CACHED_PROMPT,
            input=_GPT_TOOL_HISTORY,
            model_settings=_gpt_route_settings(model_name, []),
            output_schema=AgentOutputSchema(_Answer) if case == "azure-responses-output-schema" else None,
        )

    def build(with_observer: ModelCallObserver | None) -> LitellmModel:
        if case == "resolver":
            resolved = resolve_agents_model("CAPTURE_TEST", agent_name="capture-test", observer=with_observer)
            dispatch["model_settings"] = resolved.model_settings
            return resolved.model
        return _ember_model(
            model=model_name,
            base_url=_AZURE_BASE if responses_route else _PATH_BASE,
            api_key=_ROW_KEY,
            next_model_call_index=lambda: 7,
            observer=with_observer,
        )

    telemetry_seen: list[tuple[int, int | None]] = []
    without_observer = await _dispatch(build(None), **dispatch, telemetry_seen=telemetry_seen)
    with_observer = await _dispatch(build(observer), **dispatch)

    assert _request_bytes(sent[0]) == _request_bytes(sent[1])
    assert _comparable(with_observer) == _comparable(without_observer)
    assert current_model_call_telemetry() is None
    (record,) = records
    assert (record.version, record.fidelity) == (MODEL_CALL_RECORD_VERSION, MODEL_CALL_FIDELITY)
    assert (record.route, record.stream) == ("responses" if responses_route else "chat", stream)
    assert record.accepted_attempt_id == record.attempts[-1].attempt_id
    assert record.attempts[-1].attempt_id.startswith(f"{record.call_id}:")
    assert (record.exact_replay, record.replay_blockers) == (True, ())
    assert "redaction_not_requested" in record.missing
    assert record.response_json is not None and "42" in record.response_json
    assert _ROW_KEY not in repr(record)
    assert ("api_key" in record.missing) is (case != "resolver")
    assert record.request_json is not None
    request = json.loads(record.request_json)
    if responses_route:
        assert request.keys().isdisjoint({"system_instructions", "input", "tools"})
        assert sent[1]["api_base"] == request["base_url"] == _AZURE_BASE
        (attempt,) = record.attempts
        assert attempt.envelope_json is not None
        assert {name for name in record.missing if name.startswith("attempts/")} == {"attempts/0.extra_headers"}
        unrecorded = {"api_key", "extra_headers", "api_base"}
        expected = {key: value for key, value in sent[1].items() if key not in unrecorded}
        assert json.loads(attempt.envelope_json) == to_jsonable_python(expected, fallback=str)
        assert ("text" in expected) is (case == "azure-responses-output-schema")
        assert record.request_bytes == len(record.request_json) + len(attempt.envelope_json)
        return
    assert "provider_messages" in record.missing and "fallback_request" not in record.missing
    if case != "resolver":
        assert request["base_url"] == _PATH_BASE
        base_result = await _dispatch(LitellmModel(model=model_name, base_url=_PATH_BASE, api_key=_ROW_KEY), **dispatch)
        assert base_result == without_observer
        assert _request_bytes(sent[2]) == _request_bytes(sent[0])
    await _replay_chat(record)
    assert _without_key(sent[-1]) == _without_key(sent[1])
    if stream:
        assert telemetry_seen[-1] == (7, 47)
        assert all(chunk_stream.closed for chunk_stream in streams[:-1])


@pytest.mark.asyncio
async def test_concurrent_and_nested_calls_each_get_their_own_record(monkeypatch: pytest.MonkeyPatch) -> None:
    release = {11: asyncio.Event(), 22: asyncio.Event()}
    seen_telemetry: list[ModelCallTelemetry | None] = []

    async def fake_acompletion(**kwargs: Any) -> LiteLLMModelResponse:
        prompt = int(kwargs["messages"][-1]["content"])
        seen_telemetry.append(current_model_call_telemetry())
        if prompt in release:
            await release[prompt].wait()
        response = _completion()
        response.choices[0].message.content = f"answer-{prompt}"
        return response

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)
    observer, records = _observer()
    indices = iter([1, 2, 3])
    model = _ember_model(model="openai/gpt-5.6", next_model_call_index=lambda: next(indices), observer=observer)

    async def ask(prompt: int) -> ModelResponse | list[TResponseStreamEvent]:
        return await _dispatch(
            model, stream=False, system_instructions=None, input=[{"role": "user", "content": str(prompt)}], tools=[]
        )

    calls = [asyncio.create_task(ask(11)), asyncio.create_task(ask(22))]
    await asyncio.sleep(0)
    release[22].set()
    await asyncio.sleep(0)
    release[11].set()
    await asyncio.gather(*calls)

    assert len({record.call_id for record in records}) == 2
    for record in records:
        assert record.request_json is not None and record.response_json is not None
        prompt = json.loads(record.request_json)["input"][0]["content"]
        assert f"answer-{prompt}" in record.response_json
        assert record.model_call_index == {"11": 1, "22": 2}[prompt]

    with _model_call_telemetry_scope(5) as outer:
        outer_record = PendingModelCall(observer)
        outer.call_record = outer_record
        await ask(33)
        assert current_model_call_telemetry() is outer
    inner = seen_telemetry[-1]
    assert inner is not None and inner is not outer and inner.model_call_index == 3
    assert outer.call_record is outer_record and outer_record.request_json is None
    assert len(records) == 3 and records[-1].model_call_index == 3
    assert current_model_call_telemetry() is None

    outer_record.emit(output=[], usage=None, response_id=None, model_call_index=5, finish={})
    assert (records[-1].exact_replay, records[-1].replay_blockers) == (False, ("request_json",))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "fallbacks"),
    [("responses-hop", None), ("chat-fallbacks", ["gpt-5.6-terra"]), ("chat-no-fallbacks", None)],
)
async def test_a_fallback_record_names_the_leg_it_could_not_observe(
    monkeypatch: pytest.MonkeyPatch, case: str, fallbacks: list[str] | None
) -> None:
    sent: list[dict[str, Any]] = []

    async def fake_aresponses(**kwargs: Any) -> ResponsesAPIResponse:
        sent.append(kwargs)
        if kwargs["api_base"] == _AZURE_BASE:
            raise litellm.exceptions.InternalServerError(message="boom", llm_provider="azure", model=kwargs["model"])
        return _responses_completion()

    async def fake_acompletion(**kwargs: Any) -> LiteLLMModelResponse:
        return _completion()

    monkeypatch.setattr("litellm.aresponses", fake_aresponses)
    monkeypatch.setattr("litellm.acompletion", fake_acompletion)
    # The first attempt alone fills most of this ceiling, so the fallback fits only as its differences.
    observer, records = _observer(max_record_bytes=30_000)
    if case == "responses-hop":
        model = _ember_model(
            model="azure/gpt-5.6-terra",
            base_url=_AZURE_BASE,
            api_key="azure-key",
            next_model_call_index=lambda: 1,
            observer=observer,
        )
        hop = {
            **_router_hop("azure/gpt-5.6-sol", "https://fallback.openai.azure.com/openai"),
            "api_version": "2099-01-01",
            "service_tier": "flex",
        }
        await _dispatch(
            model,
            stream=False,
            system_instructions=_CACHED_PROMPT,
            input=[*_GPT_TOOL_HISTORY, {"role": "user", "content": "x" * 20_000}],
            model_settings=_gpt_route_settings("azure/gpt-5.6-terra", [hop]),
        )
    else:
        model = _ember_model(model="openai/gpt-5.6", next_model_call_index=lambda: 1, observer=observer)
        await _dispatch(model, stream=False, model_settings=ModelSettings(extra_args={"fallbacks": fallbacks}))

    (record,) = records
    assert "sk-hop" not in repr(record) and "azure-key" not in repr(record)
    assert ("api_key" in record.missing) is (case == "responses-hop")
    if case == "chat-no-fallbacks":
        assert "fallback_request" not in record.missing
        assert (record.exact_replay, record.replay_blockers) == (True, ())
        return
    assert record.exact_replay is False
    assert "model_settings.extra_args.fallbacks" in record.missing
    if case == "chat-fallbacks":
        assert record.replay_blockers == ("fallback_request",) and len(record.attempts) == 1
        return
    assert record.replay_blockers == ("fallback_served",)
    assert "attempts/1.vertex_credentials" not in record.missing
    failed, accepted = record.attempts
    assert (failed.error_type, accepted.error_type) == ("InternalServerError", None)
    assert record.accepted_attempt_id == accepted.attempt_id != failed.attempt_id
    assert record.route == "responses" and accepted.model == "azure/gpt-5.6-sol" == sent[1]["model"]
    assert {"attempts/1.api_base", "attempts/1.api_key"} <= set(record.missing)
    assert accepted.envelope_json is not None
    differences = json.loads(accepted.envelope_json)
    assert {key: differences[key] for key in ("model", "api_version", "service_tier")} == {
        "model": "azure/gpt-5.6-sol",
        "api_version": "2099-01-01",
        "service_tier": "flex",
    }
    assert "input" not in differences


@pytest.mark.asyncio
@pytest.mark.parametrize("observed", [True, False])
@pytest.mark.parametrize("case", ["nonstream-error-then-retry", "stream-error", "stream-cancel", "stream-aclose"])
async def test_only_an_accepted_call_is_recorded(monkeypatch: pytest.MonkeyPatch, case: str, observed: bool) -> None:
    first_chunk = asyncio.Event()
    aclose_stream = _ChunkStream([_stream_chunks()[0], _stream_chunks()[0]])

    async def broken_stream() -> AsyncIterator[ChatCompletionChunk]:
        yield _stream_chunks()[0]
        first_chunk.set()
        if case == "stream-error":
            raise RuntimeError("stream broke")
        await asyncio.Event().wait()

    replies: list[Exception | LiteLLMModelResponse] = [RuntimeError("provider failed"), _completion()]

    async def fake_acompletion(**kwargs: Any) -> Any:
        if case == "stream-aclose":
            return cast(AsyncStream[ChatCompletionChunk], aclose_stream)
        if kwargs.get("stream"):
            return broken_stream()
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)
    observer, records = _observer()
    model = _ember_model(
        model="openai/gpt-5.6", next_model_call_index=lambda: 1, observer=observer if observed else None
    )

    if case == "nonstream-error-then-retry":
        with pytest.raises(RuntimeError, match="provider failed"):
            await _dispatch(model, stream=False)
        assert records == [] and current_model_call_telemetry() is None
        await _dispatch(model, stream=False, input=[{"role": "user", "content": "retry"}])
        assert len(records) == observed
        for record in records:
            assert record.request_json is not None
            assert json.loads(record.request_json)["input"] == [{"role": "user", "content": "retry"}]
            assert len(record.attempts) == 1
    elif case == "stream-error":
        with pytest.raises(RuntimeError, match="stream broke"):
            await _dispatch(model, stream=True)
    elif case == "stream-cancel":
        task = asyncio.create_task(_dispatch(model, stream=True))
        await first_chunk.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        events = cast(
            AsyncGenerator[TResponseStreamEvent, None],
            model.stream_response(
                None, "hello", ModelSettings(include_usage=True), [], None, [], ModelTracing.DISABLED
            ),
        )
        await anext(events)
        await events.aclose()
        assert aclose_stream.closed is True

    if case != "nonstream-error-then-retry":
        assert records == []
    assert current_model_call_telemetry() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["raising-sink", "full-queue", "oversize", "oversize-responses", "usage-none"])
async def test_observer_trouble_leaves_the_call_unchanged(monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    sent: list[dict[str, Any]] = []

    async def fake_acompletion(**kwargs: Any) -> LiteLLMModelResponse:
        sent.append(kwargs)
        response = _completion()
        if case == "usage-none":
            response.usage = None
        return response

    async def fake_aresponses(**kwargs: Any) -> ResponsesAPIResponse:
        sent.append(kwargs)
        return _responses_completion()

    def raising_sink(_record: ModelCallRecord) -> None:
        raise ValueError("sink broke")

    monkeypatch.setattr("litellm.acompletion", fake_acompletion)
    monkeypatch.setattr("litellm.aresponses", fake_aresponses)
    queue: asyncio.Queue[ModelCallRecord | str] = asyncio.Queue(maxsize=1)
    queue.put_nowait("earlier record")
    sinks: dict[str, Callable[[ModelCallRecord], None] | None] = {
        "raising-sink": raising_sink,
        "full-queue": queue.put_nowait,
    }
    oversize = case.startswith("oversize")
    observer, records = _observer(max_record_bytes=4096 if oversize else 1 << 20, sink=sinks.get(case))
    large = "x" * 100_000
    input: list[TResponseInputItem] = [{"role": "user", "content": large if oversize else "Return 42"}]
    dispatch: dict[str, Any] = {"stream": False, "input": input}
    model_name = "openai/gpt-5.6"
    if case == "oversize-responses":
        model_name = "azure/gpt-5.6-terra"
        dispatch.update(system_instructions=_CACHED_PROMPT, model_settings=_gpt_route_settings(model_name, []))

    def build(with_observer: ModelCallObserver | None) -> LitellmModel:
        return _ember_model(
            model=model_name,
            base_url=_AZURE_BASE if case == "oversize-responses" else None,
            next_model_call_index=lambda: 1,
            observer=with_observer,
        )

    baseline = await _dispatch(build(None), **dispatch)
    with capture_logs() as logs:
        observed = await _dispatch(build(observer), **dispatch)

    assert _comparable(observed) == _comparable(baseline)
    assert isinstance(observed, ModelResponse) and observed.output
    assert _request_bytes(sent[0]) == _request_bytes(sent[1])
    assert current_model_call_telemetry() is None
    if case in {"raising-sink", "full-queue"}:
        (failure,) = (entry for entry in logs if entry["event"] == "Model call observer failed")
        assert failure == {
            "event": "Model call observer failed",
            "log_level": "warning",
            "error_type": "ValueError" if case == "raising-sink" else "QueueFull",
        }
        assert queue.qsize() == 1
        return
    (record,) = records
    assert not any(name.endswith("api_key") for name in record.missing)
    if oversize:
        assert large in json.dumps(sent[1].get("messages") or sent[1]["input"])
        assert record.oversize is True and record.exact_replay is False
        assert set(record.replay_blockers) == {"oversize", "request_json"}
        assert record.request_json is record.response_json is None
        assert all(attempt.envelope_json is None for attempt in record.attempts)
        assert len(repr(record)) < observer.max_record_bytes
        assert record.request_bytes > 100_000
    else:
        assert record.response_json is not None
        assert (record.exact_replay, record.replay_blockers) == (True, ())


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

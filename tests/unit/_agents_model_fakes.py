from __future__ import annotations

import json
from collections.abc import AsyncIterator
from functools import partial
from types import SimpleNamespace
from typing import Any, cast

from agents import ModelSettings, function_tool
from agents.items import TResponseInputItem
from litellm.types.llms.openai import ResponsesAPIResponse
from litellm.types.utils import Delta
from litellm.types.utils import ModelResponse as LiteLLMModelResponse
from litellm.types.utils import ModelResponseStream, StreamingChoices, Usage
from openai.types.chat import ChatCompletionChunk

from skyvern.forge.sdk.api.llm.agents_model import SkyvernLitellmModel
from skyvern.forge.sdk.api.llm.prompt_cache_envelope import CacheableSystemInstructions
from skyvern.forge.sdk.ember.enforcement import stable_prefix_anchors

# Most agents-model cases replay Copilot inputs, so they build the model the way Copilot's resolver does.
_ember_model = partial(SkyvernLitellmModel, prefix_anchors=stable_prefix_anchors)


@function_tool
def _lookup_number(name: str) -> int:
    return len(name)


_GPT_REASONING = {"reasoning_effort": "medium"}


class _ChunkStream:
    def __init__(self, chunks: list[ChatCompletionChunk]) -> None:
        self._chunks = iter(chunks)
        self.closed = False

    def __aiter__(self) -> _ChunkStream:
        return self

    async def __anext__(self) -> ChatCompletionChunk:
        try:
            return next(self._chunks)
        except StopIteration as exc:
            raise StopAsyncIteration from exc

    async def close(self) -> None:
        self.closed = True


def _completion() -> LiteLLMModelResponse:
    return LiteLLMModelResponse(
        id="chatcmpl-test",
        created=1,
        model="openai/gpt-5.6",
        choices=[
            {
                "index": 0,
                "message": {"role": "assistant", "content": "42"},
                "finish_reason": "stop",
            }
        ],
        usage=Usage(
            prompt_tokens=100,
            completion_tokens=7,
            total_tokens=107,
            prompt_tokens_details={"cached_tokens": 31, "cache_write_tokens": 47},
        ),
    )


def _responses_completion(*output: dict[str, Any]) -> ResponsesAPIResponse:
    return ResponsesAPIResponse(
        id="resp-test",
        created_at=1,
        model="gpt-5.6-sol",
        object="response",
        output=list(output)
        or [
            {
                "id": "msg-test",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "42", "annotations": []}],
            }
        ],
        usage={
            "input_tokens": 100,
            "output_tokens": 7,
            "total_tokens": 107,
            "input_tokens_details": {"cached_tokens": 31, "cache_write_tokens": 47},
        },
    )


def _stream_chunks() -> list[ChatCompletionChunk]:
    content = ModelResponseStream(
        id="chatcmpl-test",
        created=1,
        model="openai/gpt-5.6",
        choices=[],
    )
    content.choices = [
        StreamingChoices(
            index=0,
            delta=Delta(role="assistant", content="42"),
            finish_reason=None,
            logprobs=None,
        )
    ]
    final = ModelResponseStream(
        id="chatcmpl-test",
        created=1,
        model="openai/gpt-5.6",
        choices=[],
        usage=Usage(
            prompt_tokens=100,
            completion_tokens=7,
            total_tokens=107,
            prompt_tokens_details={"cached_tokens": 31, "cache_write_tokens": 47},
        ),
    )
    return cast(list[ChatCompletionChunk], [content, final])


def _request_bytes(kwargs: dict[str, Any]) -> bytes:
    return json.dumps(kwargs, sort_keys=True, separators=(",", ":"), default=str).encode()


_CACHED_PROMPT = CacheableSystemInstructions("stable instructions", "\ndynamic timestamp", cache_namespace="wcc_test")


def _tool_round(call_id: str) -> list[TResponseInputItem]:
    return [
        {"type": "function_call", "call_id": call_id, "name": "evaluate", "arguments": json.dumps({"code": "x" * 400})},
        {"type": "function_call_output", "call_id": call_id, "output": json.dumps({"ok": True, "text": "y" * 400})},
    ]


_AZURE_BASE = "https://example.openai.azure.com"


def _router_hop(model: str, base_url: str | None = None) -> dict[str, Any]:
    return {
        "api_key": "sk-hop",
        "api_version": None,
        "model_info": {},
        "vertex_credentials": None,
        "vertex_location": None,
        "thinking": None,
        "service_tier": None,
        "model": model,
        "base_url": base_url,
        "timeout": 30,
    }


def _gpt_route_settings(model_name: str, fallbacks: list[str | dict[str, Any]]) -> ModelSettings:
    extra_args: dict[str, Any] = {**_GPT_REASONING, "api_version": "2025-04-01-preview"}
    if "/responses/" in model_name:
        extra_args["allowed_openai_params"] = ["reasoning_effort", "service_tier"]
    if fallbacks:
        extra_args["fallbacks"] = fallbacks
    return ModelSettings(include_usage=True, extra_args=extra_args)


_LIST_OUTPUT_ROUND: list[TResponseInputItem] = [
    {"type": "function_call", "call_id": "call_1", "name": "evaluate", "arguments": "{}"},
    {"type": "function_call_output", "call_id": "call_1", "output": [{"type": "input_text", "text": "listed"}]},
]


_USER_BUILD: TResponseInputItem = {"role": "user", "content": "Build the workflow"}


_GPT_TOOL_HISTORY: list[TResponseInputItem] = [
    _USER_BUILD,
    *_tool_round("call_0"),
    *_tool_round("call_2"),
    *_tool_round("call_3"),
    *_LIST_OUTPUT_ROUND,
    *_tool_round("call_4"),
]


_RESPONSE_ITERATOR = (
    "skyvern.forge.sdk.api.llm.agents_model.responses_api_bridge.transformation_handler.get_model_response_iterator"
)


def _drained_then_chunks(
    streaming_response: AsyncIterator[SimpleNamespace], sync_stream: bool
) -> AsyncIterator[ChatCompletionChunk]:
    async def converted_stream() -> AsyncIterator[ChatCompletionChunk]:
        async for _ in streaming_response:
            pass
        for chunk in _stream_chunks():
            yield chunk

    return converted_stream()

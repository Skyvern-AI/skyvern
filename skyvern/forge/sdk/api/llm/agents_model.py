from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import math
import re
import time
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from itertools import count
from types import SimpleNamespace
from typing import Any, Literal, TypeVar, cast, overload
from urllib.parse import urlparse

import litellm
import structlog
from agents.agent_output import AgentOutputSchemaBase
from agents.extensions.models.litellm_model import LitellmModel
from agents.extensions.models.litellm_provider import LitellmProvider
from agents.handoffs import Handoff
from agents.items import ModelResponse, TResponseInputItem, TResponseOutputItem, TResponseStreamEvent
from agents.model_settings import ModelSettings
from agents.models._retry_runtime import should_disable_provider_managed_retries
from agents.models.chatcmpl_converter import Converter
from agents.models.default_models import get_default_model
from agents.models.fake_id import FAKE_RESPONSES_ID
from agents.models.interface import Model, ModelTracing
from agents.models.openai_responses import Converter as OpenAIResponsesConverter
from agents.tool import FunctionTool, Tool
from agents.tracing.span_data import GenerationSpanData
from agents.tracing.spans import Span
from agents.usage import Usage
from litellm.completion_extras import responses_api_bridge
from litellm.litellm_core_utils.core_helpers import safe_deep_copy
from litellm.types.llms.openai import ResponsesAPIResponse
from litellm.types.utils import ModelResponse as LiteLLMModelResponse
from litellm.types.utils import Usage as LiteLLMUsage
from litellm.utils import CustomStreamWrapper
from openai import AsyncStream, omit
from openai.types.chat import ChatCompletionChunk
from openai.types.completion_usage import CompletionUsage
from openai.types.responses import Response, ResponseCompletedEvent, ResponseReasoningItem, ResponseUsage
from openai.types.responses.response_function_call_output_item_list_param import (
    ResponseFunctionCallOutputItemListParam,
)

from skyvern.forge.sdk.api.llm.litellm_pricing import long_prompt_cost_multiplier
from skyvern.forge.sdk.api.llm.model_input_capture import (
    FinishValue,
    ModelCallObserver,
    PendingModelCall,
    attach_tool_surface_to_pending_capture,
)
from skyvern.forge.sdk.api.llm.model_usage import (
    CostSource,
    ModelUsageEvent,
    _emit_model_usage,
    _observe_model_usage,
    normalize_gen_ai_provider,
)
from skyvern.forge.sdk.api.llm.prompt_cache_envelope import (
    CacheableSystemInstructions,
    ExplicitCacheEnvelope,
    anthropic_cached_system_blocks,
    build_explicit_cache_envelope,
    model_chain,
    responses_route_model,
)
from skyvern.forge.sdk.api.llm.utils import is_anthropic_model
from skyvern.forge.sdk.core.pending_operation import pending_operation

LOG = structlog.get_logger()
_DATED_MODEL_SUFFIX = re.compile(r"-\d{4}-\d{2}-\d{2}$")
# Anthropic sends each tool argument in one piece after a silence as long as its generation, so this must stay
# above the time to write the largest argument (~29k tokens at the slowest observed Sonnet rate).
_STREAM_PROGRESS_TIMEOUT_SECONDS = 300.0

PrefixAnchors = Callable[[Sequence[TResponseInputItem]], list[int]]


@dataclass(frozen=True, slots=True)
class ModelStopMetadata:
    model_call_index: int | None
    finish_reason: str | None = None
    incomplete_details: dict[str, str] | None = None
    refusal: bool | None = None
    content_filter: bool | None = None
    usage_missing: bool = True

    @classmethod
    def unknown(cls) -> ModelStopMetadata:
        return cls(model_call_index=None)

    def log_fields(self) -> dict[str, FinishValue]:
        return {
            "model_call_index": self.model_call_index,
            "finish_reason": self.finish_reason,
            "incomplete_details": self.incomplete_details,
            "refusal": self.refusal,
            "content_filter": self.content_filter,
            "usage_missing": self.usage_missing,
        }


@dataclass(slots=True)
class ModelAttemptTelemetry:
    latest_stop_metadata: ModelStopMetadata = field(default_factory=ModelStopMetadata.unknown)

    def record(self, metadata: ModelStopMetadata) -> None:
        current_index = self.latest_stop_metadata.model_call_index
        next_index = metadata.model_call_index
        if next_index is not None and (current_index is None or next_index >= current_index):
            self.latest_stop_metadata = metadata


def _usage_field(value: Any, *keys: str) -> Any:
    for key in keys:
        if isinstance(value, dict):
            if key in value:
                return value[key]
        else:
            field = getattr(value, key, None)
            if field is not None:
                return field
    return None


@dataclass(slots=True)
class ModelCallTelemetry:
    model_call_index: int
    response_model: str | None = None
    served_provider: str | None = None
    served_model: str | None = None
    cache_mode: Literal["implicit", "explicit"] = "implicit"
    cache_breakpoint_count: int = 0
    cache_stable_prefix_chars: int | None = None
    ref_tool_outputs_escaped: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_write_tokens: int | None = None
    reported_cost: float | None = None
    service_tier: str | None = None
    finish_reason: str | None = None
    incomplete_details: dict[str, str] | None = None
    refusal: bool | None = None
    content_filter: bool | None = None
    # The provider's encrypted reasoning for this call, which the SDK's chat conversion drops from its output.
    returned_reasoning: list[ResponseReasoningItem] = field(default_factory=list)
    call_record: PendingModelCall | None = None
    cost_source: CostSource | None = field(default=None, init=False)

    def _genai_cost(self, provider_id: str, model_id: str) -> float | None:
        """Only accept the provider's own standard price for this exact model."""
        if self.service_tier not in {None, "default", "standard"} or self.cache_write_tokens:
            return None
        try:
            from genai_prices import Usage as GenAIUsage
            from genai_prices import calc_price

            usage = GenAIUsage(
                input_tokens=self.input_tokens,
                output_tokens=self.output_tokens,
                cache_read_tokens=self.cache_read_tokens,
            )
            result = calc_price(usage, model_ref=model_id, provider_id=provider_id)
            # A provider_id alone still allows genai-prices to borrow a model
            # from a different provider. Exclude fuzzy matches and partial bills.
            if (
                result.provider.id != provider_id
                or result.model.id != model_id
                or not any(row is result.model for row in result.provider.models)
                or (self.input_tokens and result.model_price.input_mtok is None)
                or (self.output_tokens and result.model_price.output_mtok is None)
            ):
                return None
            total = float(result.total_price)
        except (ImportError, LookupError, ValueError, TypeError, AttributeError, ArithmeticError):
            return None
        return total if math.isfinite(total) and total >= 0 else None

    def primary_cost(self, model: str) -> tuple[float | None, CostSource | None]:
        """A missing source allows fallback. A known but unpriceable tier must stay unknown."""
        if self.reported_cost is not None:
            return self.reported_cost, "provider_reported"
        if self.input_tokens is None or self.output_tokens is None:
            return None, None

        from llm_prices import Provider
        from llm_prices import Usage as PriceUsage

        cached = self.cache_read_tokens or 0
        writes = self.cache_write_tokens or 0
        if min(cached, writes, self.output_tokens) < 0 or cached + writes > self.input_tokens:
            return None, "llm_prices_estimate"

        prefix, separator, bare = model.partition("/")
        # Never infer the seller from a model family. The same model can be
        # billed by OpenRouter, Bedrock, or the original API at different rates.
        host = self.served_provider or (prefix if separator else "")
        host = {"gcp.gemini": "gemini", "gcp.gen_ai": "google", "aws.bedrock": "bedrock"}.get(host, host)
        provider = Provider.parse(host)
        if provider is None:
            if self.served_provider:
                model_id = bare if separator and prefix == host else model
                return self._genai_cost(host, model_id), "genai_prices_estimate"
            return None, None
        tier = self.service_tier
        if tier is None and provider in {Provider.OPENAI, Provider.GOOGLE, Provider.AZURE, Provider.VERTEX}:
            return None, "llm_prices_estimate"
        model_id = bare if separator and Provider.parse(prefix) == provider else model
        if provider == Provider.GOOGLE:
            model_id = model_id.removeprefix("models/")
        if provider == Provider.BEDROCK and model_id.startswith("claude-") and self.served_model:
            model_id = self.served_model.removeprefix("bedrock/")
        # Provider.lookup can substitute the model maker's list price. Only use
        # the served provider's own listed rows, including documented aliases.
        rate = next(
            (
                p
                for p in provider.rows()
                if p.status == "listed" and (p.model in {model, model_id} or model_id in p.aliases)
            ),
            None,
        )
        # Aggregate cache writes lack the TTL breakdown needed for catalog pricing.
        if rate is not None and not writes:
            usage = PriceUsage(input=self.input_tokens - cached, cache_read=cached, output=self.output_tokens)
            estimate = rate.cost_usage(usage, tier="standard" if tier == "default" else tier)
            if estimate is not None:
                return estimate.total, "llm_prices_estimate"
        if tier not in {None, "default", "standard"} and (provider != Provider.OPENAI or rate is not None):
            return None, "llm_prices_estimate"
        provider_id = {"bedrock": "aws", "xai": "x-ai"}.get(provider.value, provider.value)
        fallback = self._genai_cost(provider_id, model_id)
        if fallback is not None:
            return fallback, "genai_prices_estimate"
        # A bare gateway response cannot safely use a model maker's fallback rate.
        if provider in {
            Provider.OPENROUTER,
            Provider.AZURE,
            Provider.VERTEX,
            Provider.GROQ,
            Provider.TOGETHER,
            Provider.FIREWORKS,
        } and (not separator or Provider.parse(prefix) != provider):
            return None, "llm_prices_estimate"
        return None, None

    def capture(self, usage: Any | None) -> None:
        if usage is None:
            return
        cost = _usage_field(usage, "cost")
        if type(cost) in {int, float} and math.isfinite(cost) and cost >= 0:
            self.reported_cost = float(cost)
        input_tokens = _usage_field(usage, "prompt_tokens", "input_tokens")
        output_tokens = _usage_field(usage, "completion_tokens", "output_tokens")
        if isinstance(input_tokens, int) and not isinstance(input_tokens, bool):
            self.input_tokens = input_tokens
        if isinstance(output_tokens, int) and not isinstance(output_tokens, bool):
            self.output_tokens = output_tokens

        details = _usage_field(usage, "prompt_tokens_details", "input_tokens_details")
        if details is not None:
            cache_read = _usage_field(details, "cached_tokens")
            if isinstance(cache_read, int) and not isinstance(cache_read, bool):
                self.cache_read_tokens = cache_read
            cache_write = _usage_field(details, "cache_write_tokens")
            if cache_write is None:
                cache_write = (getattr(details, "model_extra", None) or {}).get("cache_write_tokens")
            if cache_write is None:
                cache_write = _usage_field(details, "cache_creation_tokens")
            if isinstance(cache_write, int) and not isinstance(cache_write, bool):
                self.cache_write_tokens = cache_write

    def emit_call_record(
        self, *, output: list[TResponseOutputItem], usage: Usage | ResponseUsage | None, response_id: str | None
    ) -> None:
        if self.call_record is None:
            return
        stop_fields = self.stop_metadata().log_fields().items()
        finish = {name: value for name, value in stop_fields if name != "model_call_index"}
        self.call_record.emit(
            output=output,
            usage=usage,
            response_id=response_id,
            model_call_index=self.model_call_index,
            finish={**finish, "response_model": self.response_model},
        )

    def stop_metadata(self) -> ModelStopMetadata:
        return ModelStopMetadata(
            model_call_index=self.model_call_index,
            finish_reason=self.finish_reason,
            incomplete_details=self.incomplete_details,
            refusal=self.refusal,
            content_filter=self.content_filter,
            usage_missing=self.input_tokens is None and self.output_tokens is None,
        )


_current_model_call_telemetry: contextvars.ContextVar[ModelCallTelemetry | None] = contextvars.ContextVar(
    "_current_model_call_telemetry",
    default=None,
)
_current_model_attempt_telemetry: contextvars.ContextVar[ModelAttemptTelemetry | None] = contextvars.ContextVar(
    "_current_model_attempt_telemetry",
    default=None,
)


def current_model_call_telemetry() -> ModelCallTelemetry | None:
    return _current_model_call_telemetry.get()


def current_model_attempt_telemetry() -> ModelAttemptTelemetry | None:
    return _current_model_attempt_telemetry.get()


def _pending_call_record() -> PendingModelCall | None:
    telemetry = _current_model_call_telemetry.get()
    return telemetry.call_record if telemetry is not None else None


@contextlib.contextmanager
def model_attempt_telemetry_scope() -> Iterator[ModelAttemptTelemetry]:
    telemetry = ModelAttemptTelemetry()
    token = _current_model_attempt_telemetry.set(telemetry)
    try:
        yield telemetry
    finally:
        _current_model_attempt_telemetry.reset(token)


def _model_call_cost(telemetry: ModelCallTelemetry, model: str) -> float | None:
    cost, source = telemetry.primary_cost(model)
    telemetry.cost_source = source or "litellm_estimate"
    if source is not None:
        return cost
    if telemetry.input_tokens is None or telemetry.output_tokens is None:
        return None
    pricing_model = _DATED_MODEL_SUFFIX.sub("", model)
    provider = normalize_gen_ai_provider(telemetry.served_provider, pricing_model)
    pricing_provider: dict[str, Any] = {}
    if provider == "aws.bedrock":
        # Bedrock's response can strip the regional inference profile. Price the actual served hop,
        # or leave it unknown rather than selecting a bare Claude name's direct Anthropic rate.
        if pricing_model.startswith("claude-"):
            pricing_model = _DATED_MODEL_SUFFIX.sub("", telemetry.served_model or pricing_model)
        if pricing_model.startswith("claude-"):
            return None
        pricing_provider["custom_llm_provider"] = "bedrock"
    tier = telemetry.service_tier
    if provider in {"openai", "azure.ai.openai", "gcp.vertex_ai", "gcp.gemini"} and tier not in {
        "default",
        "standard",
        "flex",
        "priority",
    }:
        return None
    # The shared handler also treats these as pricing-library gaps; absent billed cost stays unknown here.
    if tier == "flex" and (
        provider in {"gcp.vertex_ai", "gcp.gemini"} or (provider == "openai" and telemetry.input_tokens > 272_000)
    ):
        return None
    try:
        input_cost, output_cost = litellm.cost_per_token(
            model=pricing_model,
            prompt_tokens=telemetry.input_tokens,
            completion_tokens=telemetry.output_tokens,
            cache_read_input_tokens=telemetry.cache_read_tokens,
            cache_creation_input_tokens=telemetry.cache_write_tokens,
            call_type="aresponses",
            service_tier=tier,
            **pricing_provider,
        )
    except Exception:
        return None
    return float(input_cost + output_cost) * long_prompt_cost_multiplier(pricing_model, telemetry.input_tokens)


def _is_azure_openai_host(base_url: str) -> bool:
    # Match on the parsed host, not a substring: "https://evil.test/?x=.openai.azure.com"
    # and "https://openai.azure.com.evil.test" both contain the domain but are not Azure.
    host = (urlparse(base_url).hostname or "").lower()
    return host == "openai.azure.com" or host.endswith(".openai.azure.com")


def _otel_provider_name(model: str, base_url: str | None) -> str | None:
    _, separator, _ = model.partition("/")
    if separator:
        explicit_provider = normalize_gen_ai_provider(None, model)
        if explicit_provider is not None:
            return explicit_provider
    if base_url and _is_azure_openai_host(base_url):
        return "azure.ai.openai"
    return normalize_gen_ai_provider(None, model)


def _log_model_call_usage(
    telemetry: ModelCallTelemetry,
    model: str,
    base_url: str | None,
    agent_name: str | None,
) -> None:
    """Emit one Datadog-searchable usage event after provider usage arrives."""

    if telemetry.input_tokens is None and telemetry.output_tokens is None and telemetry.reported_cost is None:
        _observe_model_usage(ModelUsageEvent(request_model=model, agent_name=agent_name))
        return

    billing_model = telemetry.response_model or model
    # An in-call fallback can be served by another provider than the one base_url points at.
    provider_name = (
        normalize_gen_ai_provider(telemetry.served_provider, billing_model)
        if telemetry.served_provider
        else _otel_provider_name(billing_model, base_url)
    )
    cost = _model_call_cost(telemetry, billing_model)
    _emit_model_usage(
        ModelUsageEvent(
            request_model=model,
            response_model=telemetry.response_model,
            provider_name=provider_name,
            input_tokens=telemetry.input_tokens,
            output_tokens=telemetry.output_tokens,
            cache_read_tokens=telemetry.cache_read_tokens,
            cache_creation_tokens=telemetry.cache_write_tokens,
            cost=cost,
            cost_source=telemetry.cost_source,
            model_call_index=telemetry.model_call_index,
            cache_mode=telemetry.cache_mode,
            cache_breakpoint_count=telemetry.cache_breakpoint_count,
            cache_stable_prefix_chars=telemetry.cache_stable_prefix_chars,
            ref_tool_outputs_escaped=telemetry.ref_tool_outputs_escaped or None,
            agent_name=agent_name,
        ),
        logger=LOG,
    )


@contextlib.contextmanager
def _model_call_telemetry_scope(
    model_call_index: int,
    *,
    model: str | None = None,
    base_url: str | None = None,
    agent_name: str | None = None,
) -> Iterator[ModelCallTelemetry]:
    telemetry = ModelCallTelemetry(model_call_index=model_call_index)
    token = _current_model_call_telemetry.set(telemetry)
    try:
        with pending_operation(f"model.call:{model}" if model else "model.call"):
            yield telemetry
    finally:
        try:
            if model is not None:
                _log_model_call_usage(telemetry, model, base_url, agent_name)
        except Exception:
            pass
        finally:
            attempt_telemetry = current_model_attempt_telemetry()
            if attempt_telemetry is not None:
                attempt_telemetry.record(telemetry.stop_metadata())
            _current_model_call_telemetry.reset(token)


def _capture_served_provider(telemetry: ModelCallTelemetry, response: object) -> None:
    hidden_params = getattr(response, "_hidden_params", None)
    provider = hidden_params.get("custom_llm_provider") if isinstance(hidden_params, dict) else None
    if isinstance(provider, str) and provider:
        telemetry.served_provider = provider
    served_model = hidden_params.get("litellm_model_name") if isinstance(hidden_params, dict) else None
    if isinstance(served_model, str) and served_model:
        telemetry.served_model = served_model
    tier = getattr(response, "service_tier", None)
    if not isinstance(tier, str) and isinstance(hidden_params, dict):
        tier = hidden_params.get("skyvern_served_service_tier")
    if isinstance(tier, str):
        telemetry.service_tier = tier


def _capture_chat_stop_metadata(telemetry: ModelCallTelemetry, response: object) -> None:
    """Capture only typed transport exit facts; no model text reaches logs."""

    choices = _usage_field(response, "choices")
    if not isinstance(choices, list):
        return
    for choice in choices:
        finish_reason = _usage_field(choice, "finish_reason")
        if isinstance(finish_reason, str) and finish_reason:
            telemetry.finish_reason = finish_reason
            telemetry.content_filter = finish_reason == "content_filter"
        message = _usage_field(choice, "message", "delta")
        if message is None:
            continue
        refusal = _usage_field(message, "refusal")
        provider_fields = _usage_field(message, "provider_specific_fields")
        if refusal is None and provider_fields is not None:
            refusal = _usage_field(provider_fields, "refusal")
        if isinstance(refusal, str):
            telemetry.refusal = bool(refusal)
        elif telemetry.refusal is None and finish_reason is not None:
            telemetry.refusal = False


def _capture_responses_stop_metadata(telemetry: ModelCallTelemetry, response: object) -> None:
    status = _usage_field(response, "status")
    incomplete = _usage_field(response, "incomplete_details")
    reason = _usage_field(incomplete, "reason") if incomplete is not None else None
    if isinstance(reason, str) and reason:
        telemetry.incomplete_details = {"reason": reason}
        telemetry.content_filter = reason == "content_filter"

    output = _usage_field(response, "output")
    if isinstance(output, list):
        refused = False
        for item in output:
            content = _usage_field(item, "content")
            if not isinstance(content, list):
                continue
            if any(_usage_field(part, "type") == "refusal" for part in content):
                refused = True
        telemetry.refusal = refused
    if (
        isinstance(status, str)
        and status in {"completed", "failed", "incomplete", "cancelled"}
        and telemetry.content_filter is None
    ):
        telemetry.content_filter = False


def _is_stream_progress(chunk: ChatCompletionChunk) -> bool:
    for choice in chunk.choices:
        delta = choice.delta
        if choice.finish_reason or delta.content or delta.tool_calls:
            return True
        # Keep-alives arrive as empty deltas, and an empty thinking delta is not output. LiteLLM deletes unset
        # reasoning fields from its Delta, so they are read with getattr.
        if getattr(delta, "reasoning_content", None):
            return True
        for block in getattr(delta, "thinking_blocks", None) or ():
            if block.get("thinking") or block.get("signature") or block.get("data"):
                return True
    return False


class _ProgressGuardedStream:
    def __init__(
        self,
        stream: AsyncStream[ChatCompletionChunk],
        model: str,
        telemetry: ModelCallTelemetry | None,
    ) -> None:
        self._stream = stream
        self._iterator = stream.__aiter__()
        self._model = model
        self._telemetry = telemetry
        self._last_progress = asyncio.get_running_loop().time()
        self._made_progress = False
        self._chunks_seen = 0

    def __aiter__(self) -> _ProgressGuardedStream:
        return self

    async def aclose(self) -> None:
        await LitellmModel._maybe_aclose(self._stream)

    async def __anext__(self) -> ChatCompletionChunk:
        timeout = asyncio.timeout_at(self._last_progress + _STREAM_PROGRESS_TIMEOUT_SECONDS)
        try:
            async with timeout:
                chunk = await self._iterator.__anext__()
        except TimeoutError:
            if not timeout.expired():
                raise
            served_provider = self._telemetry.served_provider if self._telemetry is not None else None
            if served_provider is None and isinstance(self._stream, CustomStreamWrapper):
                served_provider = self._stream.custom_llm_provider
            LOG.warning(
                "Model stream made no progress",
                model=self._model,
                served_provider=served_provider,
                made_progress=self._made_progress,
                chunks_seen=self._chunks_seen,
            )
            raise litellm.Timeout(
                f"Model stream made no progress for {_STREAM_PROGRESS_TIMEOUT_SECONDS:g} s",
                model=self._model,
                llm_provider=served_provider or "",
            ) from None
        self._chunks_seen += 1
        if _is_stream_progress(chunk):
            self._made_progress = True
            self._last_progress = asyncio.get_running_loop().time()
        return chunk


class _UsageCapturingStream:
    def __init__(
        self,
        stream: AsyncIterator[ChatCompletionChunk],
        telemetry: ModelCallTelemetry,
    ) -> None:
        self._stream = stream
        self._iterator = stream.__aiter__()
        self._telemetry = telemetry

    def __aiter__(self) -> _UsageCapturingStream:
        return self

    async def aclose(self) -> None:
        await LitellmModel._maybe_aclose(self._stream)

    async def __anext__(self) -> ChatCompletionChunk:
        chunk = await self._iterator.__anext__()
        if isinstance(chunk.model, str):
            self._telemetry.response_model = chunk.model
        _capture_served_provider(self._telemetry, chunk)
        # LiteLLM returns ModelResponseStream at runtime even though its public
        # annotation is ChatCompletionChunk. Content chunks omit ``usage``.
        usage = getattr(chunk, "usage", None)
        if isinstance(usage, (LiteLLMUsage, CompletionUsage)):
            _capture_usage(self._telemetry, usage)
        _capture_chat_stop_metadata(self._telemetry, chunk)
        return chunk


def _encrypted_reasoning(output: list[Any] | None, model: str) -> list[ResponseReasoningItem]:
    return [
        ResponseReasoningItem.model_validate(
            {**(item if isinstance(item, dict) else item.model_dump()), "provider_data": {"model": model}}
        )
        for item in output or []
        if _usage_field(item, "type") == "reasoning" and _usage_field(item, "encrypted_content")
    ]


def _with_returned_reasoning(output: list[Any], reasoning: list[ResponseReasoningItem]) -> list[Any]:
    # The SDK's own reasoning item carries only summary text, so the provider's item takes its place.
    if not reasoning:
        return output
    return [*reasoning, *(item for item in output if not isinstance(item, ResponseReasoningItem))]


class _ResponsesUsageCapturingStream:
    """Capture raw Responses usage before LiteLLM drops cache-write tokens, and the encrypted reasoning it drops."""

    def __init__(
        self, stream: AsyncIterator[Any], telemetry: ModelCallTelemetry, reasoning_model: str | None = None
    ) -> None:
        self._iterator = stream.__aiter__()
        self._telemetry = telemetry
        self._reasoning_model = reasoning_model

    def __aiter__(self) -> _ResponsesUsageCapturingStream:
        return self

    async def __anext__(self) -> Any:
        event = await self._iterator.__anext__()
        response = getattr(event, "response", None)
        response_model = getattr(response, "model", None)
        if isinstance(response_model, str):
            self._telemetry.response_model = response_model
        usage = getattr(response, "usage", None)
        if usage is not None:
            _capture_usage(self._telemetry, usage)
        if response is not None:
            _capture_served_provider(self._telemetry, response)
            _capture_responses_stop_metadata(self._telemetry, response)
            if self._reasoning_model and _usage_field(event, "type") == "response.completed":
                self._telemetry.returned_reasoning = _encrypted_reasoning(
                    _usage_field(response, "output"), self._reasoning_model
                )
        if _usage_field(event, "type") in {"response.refusal.delta", "response.refusal.done"}:
            self._telemetry.refusal = True
        return event


async def _typed_stream_errors(stream: AsyncIterator[Any], model: str, provider: str) -> AsyncIterator[Any]:
    # LiteLLM's Responses stream raises mid-stream errors raw, which the retry check does not recognise.
    # Its chat stream wrapper maps them with exception_type, so do the same here.
    try:
        async for event in stream:
            yield event
    except Exception as exc:
        litellm.exception_type(model=model, original_exception=exc, custom_llm_provider=provider)
        raise


def _capture_usage(
    telemetry: ModelCallTelemetry,
    usage: Any | None,
) -> None:
    try:
        telemetry.capture(usage)
    except Exception as exc:
        LOG.warning("Failed to capture model usage", error=repr(exc))


_GEMINI_PROVIDERS = frozenset({"vertex_ai", "vertex_ai_beta", "gemini"})


def _is_gemini_model(model: str) -> bool:
    try:
        return litellm.get_llm_provider(model)[1] in _GEMINI_PROVIDERS
    except litellm.exceptions.BadRequestError:
        return False


def _gemini_on_model_chain(model: str, model_settings: ModelSettings) -> bool:
    return any(_is_gemini_model(candidate) for candidate in model_chain(model, model_settings))


def _has_ref_key(value: object) -> bool:
    if isinstance(value, dict):
        return "$ref" in value or any(_has_ref_key(child) for child in value.values())
    if isinstance(value, list):
        return any(_has_ref_key(child) for child in value)
    return False


def _escape_ref_text(text: str) -> str | None:
    # LiteLLM's Gemini converter sends a tool result that parses to a JSON object as the literal
    # function_response.response, where Vertex reads a $ref key as a media reference; its plain-text shape is safe.
    if not text.strip().startswith("{"):
        return None
    try:
        parsed = json.loads(text)
        has_ref = isinstance(parsed, dict) and _has_ref_key(parsed)
    except ValueError:
        return None
    except RecursionError:
        # Too deep to walk; wrapping is lossless, and the converter then parses only the shallow envelope.
        has_ref = True
    return json.dumps({"content": text}, ensure_ascii=False) if has_ref else None


def _escape_ref_output(
    output: str | ResponseFunctionCallOutputItemListParam,
) -> str | ResponseFunctionCallOutputItemListParam | None:
    if isinstance(output, str):
        return _escape_ref_text(output)
    texts = [part["text"] for part in output if part["type"] == "input_text"]
    if len(texts) != len(output):
        return None
    escaped = _escape_ref_text("".join(texts))
    return None if escaped is None else [{"type": "input_text", "text": escaped}]


def _escape_ref_tool_outputs_for_gemini(
    input: str | list[TResponseInputItem],
    model: str,
    model_settings: ModelSettings,
) -> str | list[TResponseInputItem]:
    if isinstance(input, str) or not _gemini_on_model_chain(model, model_settings):
        return input
    rewritten: list[TResponseInputItem] | None = None
    escaped_count = 0
    for index, item in enumerate(input):
        tool_output = Converter.maybe_function_tool_call_output(item)
        if tool_output is None:
            continue
        escaped = _escape_ref_output(tool_output["output"])
        if escaped is None:
            continue
        if rewritten is None:
            rewritten = list(input)
        escaped_item = tool_output.copy()
        escaped_item["output"] = escaped
        rewritten[index] = escaped_item
        escaped_count += 1
    if rewritten is None:
        return input
    telemetry = current_model_call_telemetry()
    if telemetry is not None:
        telemetry.ref_tool_outputs_escaped = escaped_count
    return rewritten


_SCHEMA_LITERALS = frozenset({"default", "const", "enum", "examples"})


def _drop_schema_titles(node: Any) -> Any:
    if isinstance(node, list):
        return [_drop_schema_titles(item) for item in node]
    if not isinstance(node, dict):
        return node
    return {
        key: value if key in _SCHEMA_LITERALS else _drop_schema_titles(value)
        for key, value in node.items()
        if not (key == "title" and isinstance(value, str))
    }


_ToolT = TypeVar("_ToolT", bound=Tool)


def drop_tool_schema_titles(tools: list[_ToolT], model: str, model_settings: ModelSettings) -> list[_ToolT]:
    # Pydantic's generated titles carry nothing the property names don't. Offline replay showed no behavior change
    # without them on Claude and terra; gpt-6.1-sol replied less often after a passing test run, so other models keep them.
    if not all(
        is_anthropic_model(candidate) or "gpt-5.6-terra" in candidate
        for candidate in model_chain(model, model_settings)
    ):
        return tools
    return [
        replace(tool, params_json_schema=_drop_schema_titles(tool.params_json_schema))
        if isinstance(tool, FunctionTool)
        else tool
        for tool in tools
    ]


def _every_tool_output_and_user_message(items: Sequence[TResponseInputItem]) -> list[int]:
    return [
        index
        for index, item in enumerate(items)
        if _usage_field(item, "type") == "function_call_output" or _usage_field(item, "role") == "user"
    ]


class SkyvernLitellmModel(LitellmModel):
    def __init__(
        self,
        model: str,
        *,
        next_model_call_index: Callable[[], int],
        base_url: str | None = None,
        api_key: str | None = None,
        agent_name: str | None = None,
        prefix_anchors: PrefixAnchors | None = None,
        observer: ModelCallObserver | None = None,
    ) -> None:
        super().__init__(model=model, base_url=base_url, api_key=api_key)
        self.next_model_call_index = next_model_call_index
        self.agent_name = agent_name
        self.observer = observer
        # The default suits a caller whose input only grows; one that rewrites earlier items must pass its own.
        self.prefix_anchors = prefix_anchors or _every_tool_output_and_user_message

    async def get_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        tracing: ModelTracing,
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
        prompt: Any | None = None,
    ) -> ModelResponse:
        with _model_call_telemetry_scope(
            self.next_model_call_index(),
            model=self.model,
            base_url=self.base_url,
            agent_name=self.agent_name,
        ) as telemetry:
            if self.observer is not None:
                telemetry.call_record = PendingModelCall(self.observer)
            response = await super().get_response(
                system_instructions,
                input,
                model_settings,
                tools,
                output_schema,
                handoffs,
                tracing,
                previous_response_id,
                conversation_id,
                prompt,
            )
            response.output = _with_returned_reasoning(response.output, telemetry.returned_reasoning)
            telemetry.emit_call_record(output=response.output, usage=response.usage, response_id=response.response_id)
            return response

    async def stream_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        tracing: ModelTracing,
        previous_response_id: str | None = None,
        conversation_id: str | None = None,
        prompt: Any | None = None,
    ) -> AsyncIterator[TResponseStreamEvent]:
        with _model_call_telemetry_scope(
            self.next_model_call_index(),
            model=self.model,
            base_url=self.base_url,
            agent_name=self.agent_name,
        ) as telemetry:
            if self.observer is not None:
                telemetry.call_record = PendingModelCall(self.observer)
            completed: Response | None = None
            async with contextlib.aclosing(
                super().stream_response(
                    system_instructions,
                    input,
                    model_settings,
                    tools,
                    output_schema,
                    handoffs,
                    tracing,
                    previous_response_id,
                    conversation_id,
                    prompt,
                )
            ) as events:
                async for event in events:
                    # The runner builds the turn's items from this event's output.
                    if isinstance(event, ResponseCompletedEvent):
                        event.response.output = _with_returned_reasoning(
                            event.response.output, telemetry.returned_reasoning
                        )
                        completed = event.response
                    yield event
            if completed is not None:
                telemetry.emit_call_record(output=completed.output, usage=completed.usage, response_id=completed.id)

    @overload
    async def _fetch_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        span: Span[GenerationSpanData],
        tracing: ModelTracing,
        stream: Literal[True],
        prompt: Any | None = None,
    ) -> tuple[Response, AsyncStream[ChatCompletionChunk]]: ...

    @overload
    async def _fetch_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        span: Span[GenerationSpanData],
        tracing: ModelTracing,
        stream: Literal[False],
        prompt: Any | None = None,
    ) -> LiteLLMModelResponse: ...

    async def _fetch_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        span: Span[GenerationSpanData],
        tracing: ModelTracing,
        stream: bool = False,
        prompt: Any | None = None,
    ) -> LiteLLMModelResponse | tuple[Response, AsyncStream[ChatCompletionChunk]]:
        input = _escape_ref_tool_outputs_for_gemini(input, self.model, model_settings)
        tools = drop_tool_schema_titles(tools, self.model, model_settings)
        attach_tool_surface_to_pending_capture(tools)
        anchors = self.prefix_anchors(input) if isinstance(input, list) else []
        anchor = anchors[-1] if anchors else None
        explicit_cache_envelope = build_explicit_cache_envelope(
            model=self.model,
            base_url=self.base_url,
            system_instructions=system_instructions,
            input=input,
            model_settings=model_settings,
            tools=tools,
            handoffs=handoffs,
            reasoning_effort=self._get_reasoning_effort(model_settings),
            anchors=anchors,
            should_replay_reasoning_content=self.should_replay_reasoning_content,
            api_key=self.api_key,
        )
        if explicit_cache_envelope is not None:
            telemetry = current_model_call_telemetry()
            if telemetry is not None:
                telemetry.cache_mode = "explicit"
                telemetry.cache_breakpoint_count = explicit_cache_envelope.breakpoint_count
                if isinstance(system_instructions, CacheableSystemInstructions):
                    telemetry.cache_stable_prefix_chars = len(system_instructions.stable_prefix)
            self._snapshot_request(
                "responses", system_instructions, input, model_settings, tools, output_schema, handoffs, stream
            )
            result = await self._fetch_explicit_responses(
                explicit_cache_envelope,
                model_settings,
                tools,
                output_schema,
                handoffs,
                span,
                tracing,
                stream,
            )
        else:
            sent_instructions = str(system_instructions) if system_instructions is not None else None
            anthropic_system_blocks = anthropic_cached_system_blocks(
                model=self.model,
                model_settings=model_settings,
                system_instructions=system_instructions,
            )
            if anthropic_system_blocks is not None:
                breakpoint_count = 1
                if anchor is not None and isinstance(input, list):
                    anchor_messages = Converter.items_to_messages(
                        input[: anchor + 1],
                        base_url=self.base_url,
                        preserve_thinking_blocks=model_settings.reasoning is not None
                        and model_settings.reasoning.effort is not None,
                        preserve_tool_output_all_content=True,
                        model=self.model,
                        should_replay_reasoning_content=self.should_replay_reasoning_content,
                    )
                    # The marker sits on the newest anchor, before any content a later call rewrites; the count mirrors
                    # the SDK's tool-call split, with system at 0.
                    rolling_index = len(self._fix_tool_message_ordering(anchor_messages))
                    model_settings = replace(
                        model_settings,
                        extra_args={
                            **(model_settings.extra_args or {}),
                            "cache_control_injection_points": [{"location": "message", "index": rolling_index}],
                        },
                    )
                    breakpoint_count += 1
                # The SDK inserts system content verbatim, so a block list reaches LiteLLM as list-form system content.
                sent_instructions = cast(str, anthropic_system_blocks)
                telemetry = current_model_call_telemetry()
                if telemetry is not None:
                    telemetry.cache_mode = "explicit"
                    telemetry.cache_breakpoint_count = breakpoint_count
                    telemetry.cache_stable_prefix_chars = len(anthropic_system_blocks[0]["text"])
            self._snapshot_request(
                "chat", sent_instructions, input, model_settings, tools, output_schema, handoffs, stream
            )
            result = await super()._fetch_response(
                sent_instructions,
                input,
                model_settings,
                tools,
                output_schema,
                handoffs,
                span,
                tracing,
                stream,
                prompt,
            )
        telemetry = current_model_call_telemetry()
        if isinstance(result, LiteLLMModelResponse):
            if telemetry is not None:
                if isinstance(result.model, str):
                    telemetry.response_model = result.model
                _capture_served_provider(telemetry, result)
                usage = result.get("usage")
                if isinstance(usage, LiteLLMUsage):
                    _capture_usage(telemetry, usage)
                _capture_chat_stop_metadata(telemetry, result)
            return result

        response, response_stream = result
        if telemetry is not None and isinstance(response_stream, CustomStreamWrapper):
            telemetry.served_provider = response_stream.custom_llm_provider
            telemetry.served_model = response_stream.model
        guarded_stream = _ProgressGuardedStream(response_stream, self.model, telemetry)
        if telemetry is None:
            return response, cast(AsyncStream[ChatCompletionChunk], guarded_stream)
        capturing_stream = _UsageCapturingStream(guarded_stream, telemetry)
        return response, cast(AsyncStream[ChatCompletionChunk], capturing_stream)

    def _snapshot_request(
        self,
        route: Literal["chat", "responses"],
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        stream: bool,
    ) -> None:
        call_record = _pending_call_record()
        if call_record is None:
            return
        call_record.snapshot_request(
            route=route,
            model=self.model,
            base_url=self.base_url,
            api_key_set=self.api_key is not None,
            system_instructions=system_instructions,
            input=input,
            model_settings=model_settings,
            tools=tools,
            output_schema=output_schema,
            handoffs=handoffs,
            stream=stream,
            provider_retries_disabled=should_disable_provider_managed_retries(),
        )

    async def _fetch_explicit_responses(
        self,
        envelope: ExplicitCacheEnvelope,
        model_settings: ModelSettings,
        tools: list[Tool],
        output_schema: AgentOutputSchemaBase | None,
        handoffs: list[Handoff],
        span: Span[GenerationSpanData],
        tracing: ModelTracing,
        stream: bool,
    ) -> LiteLLMModelResponse | tuple[Response, AsyncStream[ChatCompletionChunk]]:
        """Issue one cacheable request at the Responses boundary LiteLLM uses for GPT-5.6."""

        if tracing.include_data():
            # Keep the logical trace input identical to the pre-envelope request.
            # The breakpoint and cache key are transport metadata, not agent input.
            span.span_data.input = envelope.logical_messages

        parallel_tool_calls = (
            True
            if model_settings.parallel_tool_calls and tools
            else False
            if model_settings.parallel_tool_calls is False
            else None
        )
        reasoning_effort = self._get_reasoning_effort(model_settings)
        reasoning = (
            responses_api_bridge.transformation_handler._map_reasoning_effort(reasoning_effort)
            if reasoning_effort is not None
            else None
        )

        tool_choice = OpenAIResponsesConverter.convert_tool_choice(
            model_settings.tool_choice,
            tools=tools,
            handoffs=handoffs,
            model=self.model,
        )
        request_tool_choice = None if tool_choice is omit else tool_choice

        response_format = self._remove_not_given(Converter.convert_response_format(output_schema))
        text = (
            responses_api_bridge.transformation_handler._transform_response_format_to_text_format(response_format)
            if response_format is not None
            else None
        )

        request_kwargs: dict[str, Any] = {
            "model": self.model,
            "input": envelope.responses_input,
            "tools": envelope.responses_tools or None,
            "temperature": model_settings.temperature,
            "top_p": model_settings.top_p,
            "max_output_tokens": model_settings.max_tokens,
            "tool_choice": request_tool_choice,
            "parallel_tool_calls": parallel_tool_calls,
            "reasoning": reasoning,
            "stream": stream,
            "extra_headers": self._merge_headers(model_settings),
            "api_key": self.api_key,
            "base_url": self.base_url,
        }
        if model_settings.extra_query:
            request_kwargs["extra_query"] = dict(model_settings.extra_query)
        if model_settings.metadata:
            request_kwargs["metadata"] = dict(model_settings.metadata)
        if text is not None:
            request_kwargs["text"] = text
        if model_settings.extra_args:
            request_kwargs.update(model_settings.extra_args)
        if should_disable_provider_managed_retries():
            request_kwargs["num_retries"] = 0
            request_kwargs["max_retries"] = 0

        # These four fields define the cache envelope and remain authoritative
        # even when callers provide generic LiteLLM escape-hatch arguments.
        request_kwargs["input"] = envelope.responses_input
        request_kwargs["tools"] = envelope.responses_tools or None
        request_kwargs["prompt_cache_key"] = envelope.prompt_cache_key
        request_kwargs["extra_body"] = envelope.extra_body
        request_kwargs.pop("reasoning_effort", None)
        fallbacks: list[str | dict[str, Any]] = request_kwargs.pop("fallbacks", None) or []

        # LiteLLM runs fallbacks only inside acompletion, so the Responses call walks the chain the same way.
        hops: list[str | dict[str, Any]] = [{}, *fallbacks]
        call_record = _pending_call_record()
        for hop_index, hop in enumerate(hops):
            hop_override = {"model": hop} if isinstance(hop, str) else dict(hop)
            # safe_deep_copy returns its argument in LiteLLM's safe_memory_mode, so each hop builds a new dict.
            hop_kwargs = (
                {**safe_deep_copy(request_kwargs), **safe_deep_copy(hop_override)}
                if fallbacks
                else {**request_kwargs, **hop_override}
            )
            # aresponses reads only api_base; a base_url kwarg is silently ignored and the call goes to the default host.
            hop_base_url = hop_kwargs.pop("base_url", None)
            if hop_base_url and not hop_kwargs.get("api_base"):
                hop_kwargs["api_base"] = hop_base_url
            hop_kwargs["model"] = responses_route_model(hop_kwargs["model"])
            if call_record is not None:
                call_record.snapshot_hop(hop_index, hop_kwargs)
            try:
                raw_response = await litellm.aresponses(**hop_kwargs)
                break
            except Exception as exc:
                if call_record is not None:
                    call_record.hop_failed(type(exc).__name__)
                LOG.warning(
                    "Responses hop failed",
                    hop_index=hop_index,
                    model=hop_kwargs["model"],
                    error_type=type(exc).__name__,
                    status_code=getattr(exc, "status_code", None),
                    error=str(exc)[:300],
                )
                if not fallbacks:
                    raise
                if hop_index == len(hops) - 1:
                    # Matches LiteLLM's fallback error: an untyped Exception with no __cause__, so not retriable.
                    raise Exception(
                        f"{exc}. All fallback attempts failed. "
                        "Enable verbose logging with `litellm.set_verbose=True` for details."
                    )
        served_model = hop_kwargs["model"]
        served_provider = litellm.get_llm_provider(served_model)[1]
        telemetry = current_model_call_telemetry()
        if telemetry is not None:
            telemetry.served_provider = served_provider
            telemetry.served_model = served_model

        if stream:
            raw_stream = _typed_stream_errors(cast(AsyncIterator[Any], raw_response), served_model, served_provider)
            if telemetry is not None:
                raw_stream = _ResponsesUsageCapturingStream(
                    raw_stream, telemetry, self.model if envelope.replays_reasoning else None
                )
            response_stream = responses_api_bridge.transformation_handler.get_model_response_iterator(
                raw_stream,
                sync_stream=False,
            )
            response_tool_choice = request_tool_choice or "auto"
            response = Response(
                id=FAKE_RESPONSES_ID,
                created_at=time.time(),
                model=served_model,
                object="response",
                output=[],
                tool_choice=response_tool_choice,  # type: ignore[arg-type]
                top_p=model_settings.top_p,
                temperature=model_settings.temperature,
                tools=[],
                parallel_tool_calls=parallel_tool_calls or False,
                reasoning=model_settings.reasoning,
            )
            return response, cast(AsyncStream[ChatCompletionChunk], response_stream)

        if not isinstance(raw_response, ResponsesAPIResponse):
            raise TypeError(f"Unexpected LiteLLM Responses result: {type(raw_response)!r}")
        if telemetry is not None:
            if isinstance(raw_response.model, str):
                telemetry.response_model = raw_response.model
            _capture_served_provider(telemetry, raw_response)
            _capture_usage(telemetry, raw_response.usage)
            _capture_responses_stop_metadata(telemetry, raw_response)
            if envelope.replays_reasoning:
                telemetry.returned_reasoning = _encrypted_reasoning(raw_response.output, self.model)
        model_response = responses_api_bridge.transformation_handler.transform_response(
            model=served_model,
            raw_response=raw_response,
            model_response=LiteLLMModelResponse(),
            logging_obj=SimpleNamespace(),  # type: ignore[arg-type]
            request_data=request_kwargs,
            messages=envelope.logical_messages,
            optional_params={},
            litellm_params={},
            encoding=None,
            api_key=self.api_key,
        )
        return cast(LiteLLMModelResponse, model_response)


class SkyvernLitellmProvider(LitellmProvider):
    """LitellmProvider that passes per-run base_url/api_key to LitellmModel."""

    def __init__(
        self,
        base_url: str | None = None,
        api_key: str | None = None,
        *,
        agent_name: str | None = None,
        prefix_anchors: PrefixAnchors | None = None,
        observer: ModelCallObserver | None = None,
    ):
        super().__init__()
        self._base_url = base_url
        self._api_key = api_key
        self._agent_name = agent_name
        self._prefix_anchors = prefix_anchors
        self._observer = observer
        self._model_call_indices = count(1)

    @property
    def base_url(self) -> str | None:
        return self._base_url

    @property
    def api_key(self) -> str | None:
        return self._api_key

    def get_model(self, model_name: str | None) -> Model:
        return SkyvernLitellmModel(
            model=model_name or get_default_model(),
            base_url=self._base_url,
            api_key=self._api_key,
            next_model_call_index=self._model_call_indices.__next__,
            agent_name=self._agent_name,
            prefix_anchors=self._prefix_anchors,
            observer=self._observer,
        )

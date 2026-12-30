from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from typing import Literal, Protocol, TypeAlias

from skyvern.forge.sdk.forge_log import _generated_log_value, _model_log_value

UsageScalar: TypeAlias = str | int | float
CacheMode: TypeAlias = Literal["implicit", "explicit"]
CostSource: TypeAlias = Literal["provider_reported", "litellm_estimate"]
PROMPT_NAME_KEY = "llm.prompt_name"
_GENERATED_AGENT_NAMES = frozenset({"ember", "agent_step"})

_PROVIDER_NAMES = {
    "anthropic": "anthropic",
    "aws": "aws.bedrock",
    "bedrock": "aws.bedrock",
    "azure": "azure.ai.openai",
    "azure_ai": "azure.ai.openai",
    "azure_openai": "azure.ai.openai",
    "cohere": "cohere",
    "deepseek": "deepseek",
    "gemini": "gcp.gemini",
    "google": "gcp.gen_ai",
    "groq": "groq",
    "mistral": "mistral_ai",
    "mistral_ai": "mistral_ai",
    "openai": "openai",
    "perplexity": "perplexity",
    "vertex": "gcp.vertex_ai",
    "vertex_ai": "gcp.vertex_ai",
    "watsonx": "ibm.watsonx.ai",
    "xai": "x_ai",
    "x_ai": "x_ai",
}
_CANONICAL_PROVIDER_NAMES = frozenset(_PROVIDER_NAMES.values())


class UsageEventLogger(Protocol):
    def info(self, event: str, **fields: UsageScalar) -> None: ...


def is_ember_prompt_name(prompt_name: str | None) -> bool:
    if prompt_name is None:
        return False
    return prompt_name == "workflow-copilot" or prompt_name.startswith("workflow-copilot-")


def normalize_gen_ai_provider(provider_name: str | None, model: str) -> str | None:
    if provider_name:
        provider_name = provider_name.strip().lower()
        if provider_name in _CANONICAL_PROVIDER_NAMES:
            return provider_name
        normalized_provider = provider_name.replace("-", "_").replace(".", "_")
        provider = _PROVIDER_NAMES.get(normalized_provider)
        if provider is not None:
            return provider

    model_provider, separator, _ = model.strip().lower().partition("/")
    if separator:
        provider = _PROVIDER_NAMES.get(model_provider.replace("-", "_").replace(".", "_"))
        if provider is not None:
            return provider
    if model_provider.startswith(("gpt-", "o1", "o3", "o4")):
        return "openai"
    return None


@dataclass(frozen=True, slots=True)
class ModelUsageEvent:
    request_model: str
    response_model: str | None = None
    provider_name: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_creation_tokens: int | None = None
    cost: float | None = None
    cost_source: CostSource | None = None
    prompt_name: str | None = None
    model_call_index: int | None = None
    cache_mode: CacheMode | None = None
    cache_breakpoint_count: int | None = None
    cache_stable_prefix_chars: int | None = None
    ref_tool_outputs_escaped: int | None = None
    agent_name: str | None = None
    api_host: str | None = None

    def log_fields(self) -> dict[str, UsageScalar]:
        provider_name = None
        if self.provider_name is not None:
            provider_name = normalize_gen_ai_provider(
                self.provider_name,
                self.response_model or self.request_model,
            )
        if provider_name is None and self.response_model is not None and "/" in self.response_model:
            provider_name = normalize_gen_ai_provider(None, self.response_model)
        if provider_name is None:
            provider_name = normalize_gen_ai_provider(None, self.request_model)
        if provider_name is None and self.response_model is not None:
            provider_name = normalize_gen_ai_provider(None, self.response_model)
        fields: dict[str, UsageScalar] = {
            "log_code": "model_usage",
            "gen_ai.operation.name": "chat",
            "gen_ai.request.model": self.request_model,
        }
        optional_fields: tuple[tuple[str, UsageScalar | None], ...] = (
            ("gen_ai.response.model", self.response_model),
            (
                "gen_ai.provider.name",
                provider_name,
            ),
            ("gen_ai.usage.input_tokens", self.input_tokens),
            ("gen_ai.usage.output_tokens", self.output_tokens),
            ("gen_ai.usage.cache_read.input_tokens", self.cache_read_tokens),
            ("gen_ai.usage.cache_creation.input_tokens", self.cache_creation_tokens),
            ("operation.cost", self.cost),
            ("gen_ai.agent.name", self.agent_name),
            (PROMPT_NAME_KEY, self.prompt_name),
            ("llm.model_call_index", self.model_call_index),
            ("llm.cache.mode", self.cache_mode),
            ("llm.cache.breakpoint_count", self.cache_breakpoint_count),
            ("llm.cache.stable_prefix_chars", self.cache_stable_prefix_chars),
            ("llm.ref_tool_outputs_escaped", self.ref_tool_outputs_escaped),
            ("api_host", self.api_host),
        )
        fields.update((key, value) for key, value in optional_fields if value is not None)
        return fields


_usage_observer: ContextVar[Callable[[ModelUsageEvent], None] | None] = ContextVar("model_usage_observer", default=None)


@contextmanager
def model_usage_observer(observer: Callable[[ModelUsageEvent], None] | None) -> Iterator[None]:
    token = _usage_observer.set(observer)
    try:
        yield
    finally:
        _usage_observer.reset(token)


def _observe_model_usage(event: ModelUsageEvent) -> None:
    observer = _usage_observer.get()
    if observer is not None:
        with suppress(Exception):
            observer(event)


def _emit_model_usage(event: ModelUsageEvent, *, logger: UsageEventLogger) -> None:
    _observe_model_usage(event)
    fields = event.log_fields()
    for key, value in fields.items():
        if key in {"gen_ai.request.model", "gen_ai.response.model"} and isinstance(value, str):
            fields[key] = _model_log_value(key, value)
        # Generated values skip secret matching, so a caller-supplied label or address must not get the mark.
        elif key not in {PROMPT_NAME_KEY, "api_host"} and (
            key != "gen_ai.agent.name" or value in _GENERATED_AGENT_NAMES
        ):
            fields[key] = _generated_log_value(key, value)
    logger.info("Model usage", **fields)


def _emit_direct_ember_model_usage(event: ModelUsageEvent, *, logger: UsageEventLogger) -> bool:
    if not is_ember_prompt_name(event.prompt_name):
        return False
    _emit_model_usage(replace(event, agent_name="ember"), logger=logger)
    return True

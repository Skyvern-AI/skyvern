"""Tracing helpers for the workflow copilot OpenAI Agents SDK integration.

Tracing is dev-only and opt-in. The copilot tracing dev guide says how to enable it
without adding logfire to the project lockfile.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import os
import threading
from typing import TYPE_CHECKING, Any, Protocol, cast

import structlog

from skyvern.config import settings

# Reuse the HTTP-logging redactor so trace-side and SSE-side redaction share
# one exact-match sensitive-key policy.
from skyvern.forge.log_redaction import redact_sensitive_fields
from skyvern.forge.sdk.agents.skills import SAVE_ORG_SKILL_TOOL_NAME, SKILL_WRITE_TOOL_NAMES
from skyvern.forge.sdk.core import skyvern_context

if TYPE_CHECKING:
    from skyvern.forge.sdk.api.llm.agents_model import ModelCallTelemetry

LOG = structlog.get_logger()

_TRACING_ENABLED_VALUES = frozenset({"1", "true", "yes"})
_TRACING_INIT_LOCK = threading.Lock()
_TRACING_INITIALIZED = False
# Set the first time the per-span rename patch fails so the warning fires
# once per process. threading.Event.set() / is_set() are race-free without
# a hot-path lock -- just as cheap as a bool read in the happy (already-set)
# case.
_SPAN_RENAME_WARNED = threading.Event()

# Logfire private-internals path the patch reaches into. Kept here so it is
# easy to audit when a logfire upgrade surfaces the rename-warning.
_LOGFIRE_PRIVATE_MODULE = "logfire._internal.integrations.openai_agents"
_LOGFIRE_PATCH_SYMBOLS = ("attributes_from_span_data", "LogfireTraceProviderWrapper")

# Set by agent.py before running the agent so the span patch can read it.
_ember_model_name: contextvars.ContextVar[str | None] = contextvars.ContextVar("_ember_model_name", default=None)


_SKILL_WRITE_TEXT_WITHHELD = "[skill write text withheld]"


class _LogfireOTelSpan(Protocol):
    _span_name: str


class _LogfireSpanHelper(Protocol):
    span: _LogfireOTelSpan


class _LogfireAgentSpan(Protocol):
    span_helper: _LogfireSpanHelper


def is_tracing_enabled() -> bool:
    """Check EMBER_TRACING_ENABLED env var (1/true/yes)."""
    value = os.getenv("EMBER_TRACING_ENABLED") or os.getenv("COPILOT_TRACING_ENABLED") or ""
    return value.strip().lower() in _TRACING_ENABLED_VALUES


def _clear_sdk_trace_processors() -> None:
    """Clear the SDK's built-in trace processors to prevent uploads to OpenAI."""
    try:
        from agents import set_trace_processors

        set_trace_processors([])
    except ImportError:
        pass


def ensure_tracing_initialized() -> None:
    """Initialize Agents SDK tracing processors once.

    When ``EMBER_TRACING_ENABLED`` is set, logfire is configured as the
    trace exporter.  Otherwise the SDK's built-in tracing to OpenAI servers
    is disabled to avoid 403/401 errors.
    """
    global _TRACING_INITIALIZED

    if _TRACING_INITIALIZED:
        return

    with _TRACING_INIT_LOCK:
        if _TRACING_INITIALIZED:
            return

        if not is_tracing_enabled():
            # Disable the SDK's built-in tracing to OpenAI servers.
            # Without this, the SDK attempts to upload traces and fails with
            # 403 for zero-data-retention orgs or 401 without an OpenAI key.
            try:
                from agents import set_tracing_disabled

                set_tracing_disabled(True)
            except ImportError:
                pass
            _TRACING_INITIALIZED = True
            return

        try:
            import logfire
        except ModuleNotFoundError:
            LOG.warning("Ember tracing requested but logfire is not installed")
            _clear_sdk_trace_processors()
            _TRACING_INITIALIZED = True
            return

        logfire.configure(
            send_to_logfire="if-token-present",
            service_name=settings.OTEL_SERVICE_NAME,
            environment=settings.ENV,
        )
        try:
            logfire.instrument_openai_agents()
        except ImportError as exc:
            # `instrument_openai_agents` imports the optional `agents` SDK at call time;
            # self-hosted installs without it still need to boot under EMBER_TRACING_ENABLED.
            LOG.warning("Ember tracing requested but openai-agents SDK not installed", error=repr(exc))
        _patch_agent_span_attributes()
        # Logfire instruments via OpenTelemetry independently of the SDK's
        # built-in trace processors.  Clear the default OpenAI exporter so it
        # doesn't attempt to send traces (fails with 403 for ZDR orgs).
        _clear_sdk_trace_processors()
        _TRACING_INITIALIZED = True
        LOG.info("Initialized ember tracing", exporter="logfire")


def _usage_field(obj: Any, *keys: str) -> Any:
    """Return the first present field by key on a usage object/dict."""
    if obj is None:
        return None
    for key in keys:
        if isinstance(obj, dict):
            if key in obj:
                return obj[key]
        else:
            value = getattr(obj, key, None)
            if value is not None:
                return value
    return None


def _calculate_price(calc_price: Any, usage: Any, model: str) -> Any:
    try:
        return calc_price(usage, model_ref=model)
    except Exception:
        provider, separator, model_ref = model.partition("/")
        if not separator or not provider or not model_ref:
            raise
        return calc_price(usage, model_ref=model_ref, provider_id=provider)


def _model_call_cost(telemetry: ModelCallTelemetry, model: str) -> float | None:
    # ``tracing_setup`` is imported by lightweight CLI/browser modules that do
    # not install the server-only OpenAI Agents SDK. Keep the model adapter
    # behind this lazy import instead of importing it at module load.
    from skyvern.forge.sdk.api.llm.agents_model import _model_call_cost as calculate_model_call_cost

    return calculate_model_call_cost(telemetry, model)


def current_model_call_telemetry() -> ModelCallTelemetry | None:
    from skyvern.forge.sdk.api.llm.agents_model import current_model_call_telemetry as get_model_call_telemetry

    return get_model_call_telemetry()


def _attach_legacy_cost_attr(attrs: dict[str, Any], usage: Any, model: str | None) -> None:
    """Normalize third-party GenerationSpanData through the same pricing path."""
    if usage is None:
        return
    try:
        from skyvern.forge.sdk.api.llm.agents_model import ModelCallTelemetry

        telemetry = ModelCallTelemetry(model_call_index=0)
        telemetry.capture(usage)
        provider = _usage_field(usage, "served_provider", "custom_llm_provider", "provider")
        tier = _usage_field(usage, "service_tier")
        if isinstance(provider, str):
            telemetry.served_provider = provider
        if isinstance(tier, str):
            telemetry.service_tier = tier
        if telemetry.cache_read_tokens is None:
            cached = _usage_field(usage, "cache_read_input_tokens")
            if type(cached) is int:
                telemetry.cache_read_tokens = cached
        if telemetry.cache_write_tokens is None:
            writes = _usage_field(usage, "cache_creation_input_tokens", "cache_write_tokens")
            if type(writes) is int:
                telemetry.cache_write_tokens = writes
        _attach_cost_attr(attrs, telemetry, model)
    except (ImportError, ValueError, TypeError, AttributeError, ArithmeticError):
        return


def _attach_cost_attr(
    attrs: dict[str, Any],
    telemetry: ModelCallTelemetry,
    model: str | None,
) -> None:
    if telemetry.reported_cost is not None:
        attrs["operation.cost"] = telemetry.reported_cost
        return
    if model is None:
        return
    from llm_prices import Provider

    prefix, separator, _ = model.partition("/")
    if (
        telemetry.served_provider
        or telemetry.service_tier not in {None, "standard", "default"}
        or (separator and Provider.parse(prefix) is not None and not telemetry.cache_write_tokens)
    ):
        # The runtime and trace must agree for requests with a known host.
        cost = _model_call_cost(telemetry, model)
        if cost is not None:
            attrs["operation.cost"] = cost
        return
    # Preserve the original model-only lookup for unqualified span data and
    # legacy cache writes without the TTL split required by the catalog.
    if telemetry.input_tokens is None or telemetry.output_tokens is None:
        return
    try:
        from genai_prices import Usage, calc_price

        price_usage = Usage(
            input_tokens=telemetry.input_tokens,
            output_tokens=telemetry.output_tokens,
            cache_read_tokens=telemetry.cache_read_tokens,
            cache_write_tokens=telemetry.cache_write_tokens,
        )
        price = _calculate_price(calc_price, price_usage, model)
    except Exception:
        fallback_cost = _model_call_cost(telemetry, model)
        if fallback_cost is not None:
            attrs["operation.cost"] = fallback_cost
    else:
        attrs["operation.cost"] = float(price.total_price)


def _attach_ember_model_call_attrs(
    attrs: dict[str, Any],
    telemetry: ModelCallTelemetry,
    model: str | None,
) -> None:
    attrs["llm.model_call_index"] = telemetry.model_call_index
    attrs["llm.cache.mode"] = telemetry.cache_mode
    attrs["llm.cache.breakpoint_count"] = telemetry.cache_breakpoint_count
    if telemetry.cache_stable_prefix_chars is not None:
        attrs["llm.cache.stable_prefix_chars"] = telemetry.cache_stable_prefix_chars

    if telemetry.input_tokens is not None:
        attrs["gen_ai.usage.input_tokens"] = telemetry.input_tokens
    if telemetry.output_tokens is not None:
        attrs["gen_ai.usage.output_tokens"] = telemetry.output_tokens
    if telemetry.cache_read_tokens is not None:
        attrs["gen_ai.usage.cache_read_tokens"] = telemetry.cache_read_tokens
        attrs["gen_ai.usage.cached_tokens"] = telemetry.cache_read_tokens
        attrs["gen_ai.usage.cache_read.input_tokens"] = telemetry.cache_read_tokens
    if telemetry.cache_write_tokens is not None:
        attrs["gen_ai.usage.cache_write_tokens"] = telemetry.cache_write_tokens
        attrs["gen_ai.usage.cache_creation.input_tokens"] = telemetry.cache_write_tokens
    if telemetry.response_model is not None:
        attrs["gen_ai.response.model"] = telemetry.response_model

    _attach_cost_attr(attrs, telemetry, telemetry.response_model or model)


def _patch_agent_span_attributes() -> None:
    """Patch logfire to emit OTel GenAI semantic convention attributes on agent spans.

    Logfire's OpenAI agents integration puts the agent name under a plain
    ``name`` attribute but the Agents dashboard requires the OTel semantic
    convention attributes per:

    * https://opentelemetry.io/docs/specs/semconv/gen-ai/gen-ai-agent-spans/
    * https://opentelemetry.io/docs/specs/semconv/gen-ai/openai/

    Required for ``invoke_agent``:
    * ``gen_ai.agent.name``
    * ``gen_ai.operation.name`` = ``invoke_agent``
    * ``gen_ai.provider.name`` = ``openai``
    * ``gen_ai.request.model`` (read from ``_copilot_model_name`` context var)

    Also patches the OTel span name from logfire's default
    ``Agent run: {name!r}`` to the OTel convention
    ``invoke_agent {agent_name}`` so the Logfire Agents dashboard can
    discover the agent.

    TODO: remove once logfire natively emits these on AgentSpanData spans.
    """
    try:
        import logfire._internal.integrations.openai_agents as _oai_mod
        from agents import AgentSpanData, FunctionSpanData, GenerationSpanData

        # Patch 1: Add OTel GenAI semconv attributes that logfire doesn't set.
        # - AgentSpanData: gen_ai.agent.name, gen_ai.operation.name, etc.
        # - GenerationSpanData: gen_ai.operation.name = "chat"
        # - FunctionSpanData: gen_ai.operation.name = "execute_tool"
        _original = _oai_mod.attributes_from_span_data

        def _patched(span_data: Any, msg_template: str) -> dict[str, Any]:
            attrs = _original(span_data, msg_template)
            if isinstance(span_data, AgentSpanData) and "name" in attrs:
                attrs["gen_ai.agent.name"] = attrs["name"]
                attrs["gen_ai.operation.name"] = "invoke_agent"
                attrs["gen_ai.provider.name"] = "openai"
                model = _ember_model_name.get()
                if model:
                    attrs["gen_ai.request.model"] = model
            elif isinstance(span_data, GenerationSpanData):
                attrs.setdefault("gen_ai.operation.name", "chat")
                telemetry = current_model_call_telemetry()
                if telemetry is None:
                    # Third-party tracing adapters can supply a reduced
                    # GenerationSpanData-compatible object without usage.
                    _attach_legacy_cost_attr(
                        attrs,
                        getattr(span_data, "usage", None),
                        getattr(span_data, "model", None),
                    )
                else:
                    _attach_ember_model_call_attrs(attrs, telemetry, span_data.model)
            elif isinstance(span_data, FunctionSpanData):
                attrs.setdefault("gen_ai.operation.name", "execute_tool")
                if "name" in attrs:
                    attrs.setdefault("gen_ai.tool.name", attrs["name"])
                # Redact sensitive values in the tool-call arguments before
                # the span is emitted. The `input` attribute is a JSON string
                # serialized by the agents SDK; parse it, apply the shared
                # exact-match redactor, and re-serialize. Only FunctionSpanData
                # is covered here; GenerationSpanData and session history still
                # carry raw values (see follow-up in the copilot eval plan).
                raw_input = attrs.get("input")
                if isinstance(raw_input, str):
                    try:
                        parsed = json.loads(raw_input)
                    except (json.JSONDecodeError, TypeError, ValueError):
                        parsed = None
                    # The span has no chat to check the skill name against for secrets, so it keeps no argument.
                    if attrs.get("name") in SKILL_WRITE_TOOL_NAMES:
                        attrs["input"] = _SKILL_WRITE_TEXT_WITHHELD
                        parsed = None
                    if parsed is not None:
                        try:
                            attrs["input"] = json.dumps(redact_sensitive_fields(parsed))
                        except (TypeError, ValueError) as exc:
                            # Fail closed: if redaction or re-serialization raises, drop
                            # the raw value rather than emitting unredacted input to the
                            # trace backend.
                            attrs["input"] = "[redacted: serialization error]"
                            LOG.warning("Ember tool-call input redaction failed", error=repr(exc))
                if attrs.get("name") == SAVE_ORG_SKILL_TOOL_NAME and "output" in attrs:
                    attrs["output"] = _SKILL_WRITE_TEXT_WITHHELD
            ctx = skyvern_context.current()
            if ctx is not None and ctx.copilot_session_id is not None:
                if isinstance(span_data, (AgentSpanData, GenerationSpanData, FunctionSpanData)):
                    attrs["ember.session_id"] = ctx.copilot_session_id
            return attrs

        _oai_mod.attributes_from_span_data = _patched

        # Patch 2: Override the OTel span name for AgentSpanData to match the
        # OTel GenAI semantic convention pattern ``invoke_agent {agent_name}``.
        # Logfire uses ``Agent run: {name!r}`` as both the msg_template and the
        # OTel span name; the Agents dashboard looks for the convention name.
        _wrapper_cls = _oai_mod.LogfireTraceProviderWrapper
        _original_create = _wrapper_cls.create_span

        def _patched_create(
            self: Any,
            span_data: Any,
            span_id: str | None = None,
            parent: Any | None = None,
            disabled: bool = False,
        ) -> Any:
            result = _original_create(self, span_data, span_id, parent, disabled)
            if isinstance(span_data, AgentSpanData) and getattr(span_data, "name", None):
                try:
                    logfire_span = cast(_LogfireAgentSpan, result).span_helper.span
                    logfire_span._span_name = f"invoke_agent {span_data.name}"
                except AttributeError as exc:
                    _warn_span_rename_once(exc)
            return result

        _wrapper_cls.create_span = _patched_create
    except (ImportError, AttributeError) as exc:
        # ImportError: logfire's private integration module moved or agents
        # dropped a SpanData subtype. AttributeError: a symbol we reach into
        # was renamed. Either way, degrade gracefully -- the tracing substrate
        # still works, just without the Agents-dashboard semconv attributes.
        LOG.warning(
            "Failed to patch agent span attributes for Logfire Agents dashboard",
            error=repr(exc),
            logfire_private_module=_LOGFIRE_PRIVATE_MODULE,
            expected_symbols=_LOGFIRE_PATCH_SYMBOLS,
        )


def _warn_span_rename_once(exc: BaseException) -> None:
    """Log the span-rename failure at most once per process.

    The failure mode for a logfire private-API rename is systematic, so logging
    per-span would flood the agent runtime with identical warnings.

    ``threading.Event`` provides a race-free once-only gate: ``is_set()`` is a
    cheap read on the hot path, and ``set()`` is internally synchronized.
    """
    if _SPAN_RENAME_WARNED.is_set():
        return
    # A rare double-set under contention is cheaper than serializing every
    # span-rename hit through a lock; Event.set() is idempotent.
    _SPAN_RENAME_WARNED.set()
    LOG.warning(
        "Failed to rename agent span for Logfire Agents dashboard",
        error=repr(exc),
        logfire_private_attribute="span_helper.span._span_name",
    )


def ember_span(name: str, data: dict[str, Any] | None = None) -> Any:
    """Return a tracing span context manager, or nullcontext() when tracing is off.

    When tracing is on, callers must be inside an active ``agents.tracing.trace()``
    scope. ``custom_span`` outside of a live trace returns a NoOpSpan and emits an
    error log from the openai-agents package.
    """
    if not is_tracing_enabled():
        return contextlib.nullcontext()

    ensure_tracing_initialized()

    try:
        from agents.tracing import custom_span
    except ModuleNotFoundError as e:
        if e.name and e.name.startswith("agents"):
            return contextlib.nullcontext()
        raise

    try:
        redacted_data = redact_sensitive_fields(data) if data is not None else None
    except Exception:  # noqa: BLE001 - trace redaction must drop data rather than expose it or disrupt execution
        redacted_data = None
    return custom_span(name, data=redacted_data)

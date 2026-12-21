"""Tests for the copilot tracing_setup module's initialization sequence.

Covers the disabled path, the logfire-available path, and the logfire-missing
path. Stubs logfire's and agents' public surface so no real logfire internals
are mutated. The private-API patches in `_patch_agent_span_attributes` are
covered by an integration test once the copilot runtime wiring lands.
"""

from __future__ import annotations

import contextlib
import json
import sys
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from skyvern.config import settings
from skyvern.forge.sdk.ember import tracing_setup

_SYNTHETIC_PROXY_CREDENTIAL = "synthetic-proxy-secret"
_SYNTHETIC_PROXY_HOST = "internalproxy"
_SYNTHETIC_PROXY_URL = f"http://user:{_SYNTHETIC_PROXY_CREDENTIAL}@{_SYNTHETIC_PROXY_HOST}:8080"


def _nested_mapping(value: object, depth: int = 22) -> object:
    for _ in range(depth):
        value = {"child": value}
    return value


@pytest.fixture(autouse=True)
def _reset_module_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tracing_setup, "_TRACING_INITIALIZED", False)
    monkeypatch.setattr(tracing_setup, "_SPAN_RENAME_WARNED", threading.Event())
    monkeypatch.delenv("EMBER_TRACING_ENABLED", raising=False)
    monkeypatch.delenv("COPILOT_TRACING_ENABLED", raising=False)


@pytest.fixture
def agents_stub(monkeypatch: pytest.MonkeyPatch) -> tuple[list[bool], list[Any]]:
    disabled_calls: list[bool] = []
    processors_calls: list[Any] = []
    monkeypatch.setitem(
        sys.modules,
        "agents",
        SimpleNamespace(
            set_tracing_disabled=lambda flag: disabled_calls.append(flag),
            set_trace_processors=lambda procs: processors_calls.append(procs),
        ),
    )
    return disabled_calls, processors_calls


@pytest.fixture
def stub_logger(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    logged: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        tracing_setup,
        "LOG",
        SimpleNamespace(
            warning=lambda msg, **kwargs: logged.append((msg, kwargs)),
            info=lambda msg, **kwargs: None,
        ),
    )
    return logged


def _install_genai_prices_stub(monkeypatch: pytest.MonkeyPatch, calc_price: Any) -> list[Any]:
    usages: list[Any] = []

    class FakeUsage:
        def __init__(
            self,
            *,
            input_tokens: int,
            output_tokens: int,
            cache_read_tokens: int | None = None,
            cache_write_tokens: int | None = None,
        ) -> None:
            self.input_tokens = input_tokens
            self.output_tokens = output_tokens
            self.cache_read_tokens = cache_read_tokens
            self.cache_write_tokens = cache_write_tokens
            usages.append(self)

    monkeypatch.setitem(
        sys.modules,
        "genai_prices",
        SimpleNamespace(Usage=FakeUsage, calc_price=calc_price),
    )
    return usages


@pytest.mark.parametrize(
    ("tier", "prompt", "cached", "expected"),
    [
        ("flex", 100_000, 0, 0.112),
        ("priority", 100_000, 0, 0.4032),
        # The long-prompt threshold includes cached tokens, billed separately.
        ("flex", 250_000, 100_000, 0.358),
    ],
)
def test_gemini_served_tier_matches_ember_ledger(
    monkeypatch: pytest.MonkeyPatch, tier: str, prompt: int, cached: int, expected: float
) -> None:
    from skyvern.forge.sdk.api.llm.agents_model import _model_call_telemetry_scope
    from skyvern.forge.sdk.ember.cost_telemetry import ember_cost_scope

    _install_genai_prices_stub(monkeypatch, lambda *a, **kw: SimpleNamespace(total_price=0.224))
    model = "gemini-3.1-pro-preview"
    attrs: dict[str, Any] = {}
    with ember_cost_scope() as ledger, _model_call_telemetry_scope(1, model=model) as telemetry:
        telemetry.served_provider = "gemini"
        telemetry.service_tier = tier
        telemetry.input_tokens = prompt
        telemetry.cache_read_tokens = cached
        telemetry.output_tokens = 2_000
        tracing_setup._attach_cost_attr(attrs, telemetry, model)

    assert attrs["operation.cost"] == pytest.approx(expected)
    assert ledger.snapshot()["known_cost_usd"] == pytest.approx(expected)
    assert ledger.snapshot()["pricing_sources"] == ["llm_prices_estimate"]


def test_gemini_unknown_tier_price_is_not_replaced_with_standard(monkeypatch: pytest.MonkeyPatch) -> None:
    from skyvern.forge.sdk.api.llm.agents_model import ModelCallTelemetry

    _install_genai_prices_stub(monkeypatch, lambda *a, **kw: SimpleNamespace(total_price=0.224))
    telemetry = ModelCallTelemetry(
        model_call_index=1, input_tokens=10, output_tokens=1, served_provider="gemini", service_tier="flex"
    )
    attrs: dict[str, Any] = {}
    tracing_setup._attach_cost_attr(attrs, telemetry, "unlisted-model")
    assert "operation.cost" not in attrs

    telemetry.reported_cost = 0.0
    tracing_setup._attach_cost_attr(attrs, telemetry, "gemini-3.1-pro-preview")
    assert attrs["operation.cost"] == 0.0


def test_vertex_does_not_use_direct_gemini_prices() -> None:
    from skyvern.forge.sdk.api.llm.agents_model import ModelCallTelemetry, _model_call_cost

    telemetry = ModelCallTelemetry(
        model_call_index=1, input_tokens=100_000, output_tokens=2_000, served_provider="vertex_ai", service_tier="flex"
    )
    assert _model_call_cost(telemetry, "gemini/gemini-3.1-pro-preview") is None


@pytest.mark.parametrize(
    ("provider", "model", "tier", "expected"),
    [
        ("openai", "gpt-5.4", "default", 0.00265),
        ("anthropic", "claude-sonnet-4-6", None, 0.00315),
        ("bedrock", "us.anthropic.claude-haiku-5-5", None, 0.0001155),
        ("bedrock", "global.anthropic.claude-haiku-5-5", None, 0.000105),
        ("openrouter", "openai/gpt-4o", None, 0.0026),
        ("groq", "openai/gpt-oss-120b", None, 0.000156),
        ("together_ai", "deepseek-ai/DeepSeek-V4-Pro-0813", None, 0.0013596),
        ("mistral", "mistral-large-4", None, 0.000721),
        ("deepseek", "deepseek-flash", None, 0.000312),
        ("cohere", "command-r-plus-08-2024", None, 0.0026),
        ("perplexity", "perplexity/sonar", None, 0.000275),
        ("fireworks_ai", "accounts/fireworks/models/ember-1", None, 0.00315),
        ("xai", "grok-4.7", None, 0.00206),
    ],
)
def test_served_catalog_price_precedes_other_estimators(
    monkeypatch: pytest.MonkeyPatch, provider: str, model: str, tier: str | None, expected: float
) -> None:
    from skyvern.forge.sdk.api.llm.agents_model import _model_call_telemetry_scope
    from skyvern.forge.sdk.ember.cost_telemetry import ember_cost_scope

    usages = _install_genai_prices_stub(monkeypatch, lambda *a, **kw: SimpleNamespace(total_price=42.0))
    attrs: dict[str, Any] = {}
    with ember_cost_scope() as ledger, _model_call_telemetry_scope(1, model=model) as telemetry:
        telemetry.served_provider = provider
        telemetry.service_tier = tier
        telemetry.capture({"input_tokens": 1_000, "output_tokens": 10})
        tracing_setup._attach_cost_attr(attrs, telemetry, model)
    assert not usages
    assert attrs["operation.cost"] == pytest.approx(expected)
    assert ledger.snapshot()["known_cost_usd"] == pytest.approx(expected)
    assert ledger.snapshot()["pricing_sources"] == ["llm_prices_estimate"]


def test_catalog_price_handles_cached_input_and_preserves_explicit_charge() -> None:
    from skyvern.forge.sdk.api.llm.agents_model import ModelCallTelemetry, _model_call_cost

    model = "anthropic/claude-sonnet-4-6"
    telemetry = ModelCallTelemetry(model_call_index=1, input_tokens=1_000, cache_read_tokens=200, output_tokens=10)
    assert _model_call_cost(telemetry, model) == pytest.approx(0.00261)
    telemetry.reported_cost = 0.0
    assert _model_call_cost(telemetry, model) == 0.0
    assert telemetry.cost_source == "provider_reported"


@pytest.mark.parametrize(
    ("provider", "tier", "cached"),
    [
        ("unknown-gateway", "default", 0),
        ("vertex_ai", "default", 0),
        ("azure", "default", 0),
        ("openai", None, 0),
        ("openai", "unlisted", 0),
        ("openai", "default", 101),
    ],
)
def test_catalog_does_not_guess_host_tier_or_invalid_usage(provider: str, tier: str | None, cached: int) -> None:
    from skyvern.forge.sdk.api.llm.agents_model import ModelCallTelemetry, _model_call_cost

    telemetry = ModelCallTelemetry(
        model_call_index=1,
        input_tokens=100,
        output_tokens=1,
        served_provider=provider,
        service_tier=tier,
        cache_read_tokens=cached,
    )
    attrs: dict[str, Any] = {}
    tracing_setup._attach_cost_attr(attrs, telemetry, "openai/gpt-5.4")
    assert "operation.cost" not in attrs
    assert _model_call_cost(telemetry, "openai/gpt-5.4") is None


@pytest.mark.parametrize(
    ("returned_host", "returned_model", "owned", "expected", "source"),
    [
        ("cohere", "command-a", True, 0.0026, "genai_prices_estimate"),
        ("cohere", "command-a", False, 0.75, "litellm_estimate"),
        ("openai", "command-a", True, 0.75, "litellm_estimate"),
        ("cohere", "command-a-latest", True, 0.75, "litellm_estimate"),
    ],
)
def test_catalog_miss_only_accepts_matching_genai_price(
    monkeypatch: pytest.MonkeyPatch, returned_host: str, returned_model: str, owned: bool, expected: float, source: str
) -> None:
    from skyvern.forge.sdk.api.llm import agents_model
    from skyvern.forge.sdk.ember.cost_telemetry import ember_cost_scope

    row = SimpleNamespace(id=returned_model)
    calls: list[tuple[str, str]] = []

    def calc_price(usage: Any, *, model_ref: str, provider_id: str) -> Any:
        calls.append((provider_id, model_ref))
        return SimpleNamespace(
            provider=SimpleNamespace(id=returned_host, models=[row] if owned else []),
            model=row,
            model_price=SimpleNamespace(input_mtok=2.5, output_mtok=10),
            total_price=0.0026,
        )

    _install_genai_prices_stub(monkeypatch, calc_price)
    monkeypatch.setattr(agents_model.litellm, "cost_per_token", lambda **kw: (0.5, 0.25))
    attrs: dict[str, Any] = {}
    with (
        ember_cost_scope() as ledger,
        agents_model._model_call_telemetry_scope(1, model="cohere/command-a") as telemetry,
    ):
        telemetry.served_provider = "cohere"
        telemetry.capture({"input_tokens": 1_000, "output_tokens": 10})
        tracing_setup._attach_cost_attr(attrs, telemetry, "cohere/command-a")
    assert calls == [("cohere", "command-a")] * 2
    assert attrs["operation.cost"] == pytest.approx(expected)
    assert ledger.snapshot()["known_cost_usd"] == pytest.approx(expected)
    assert ledger.snapshot()["pricing_sources"] == [source]


def test_legacy_span_uses_catalog_and_preserves_reported_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    usages = _install_genai_prices_stub(monkeypatch, lambda *a, **kw: SimpleNamespace(total_price=42.0))
    attrs: dict[str, Any] = {}
    usage = {"input_tokens": 1_000, "output_tokens": 10, "cache_read_input_tokens": 200}
    tracing_setup._attach_legacy_cost_attr(attrs, usage, "anthropic/claude-sonnet-4-6")
    assert attrs["operation.cost"] == pytest.approx(0.00261)
    tracing_setup._attach_legacy_cost_attr(attrs, {**usage, "cost": 0.0}, None)
    assert attrs["operation.cost"] == 0.0
    assert not usages


def test_attach_cost_attr_uses_litellm_prefix_as_provider_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from skyvern.forge.sdk.api.llm.agents_model import ModelCallTelemetry

    calls: list[dict[str, Any]] = []

    def fake_calc_price(usage: Any, *, model_ref: str, provider_id: str | None = None) -> Any:
        calls.append({"usage": usage, "model_ref": model_ref, "provider_id": provider_id})
        if provider_id is None:
            raise LookupError(f"unknown {model_ref}")
        return SimpleNamespace(total_price=0.456)

    usages = _install_genai_prices_stub(monkeypatch, fake_calc_price)

    attrs: dict[str, Any] = {}
    usage = ModelCallTelemetry(
        model_call_index=1,
        input_tokens=384702,
        output_tokens=4666,
        cache_read_tokens=123,
        cache_write_tokens=456,
    )
    tracing_setup._attach_cost_attr(attrs, usage, "anthropic/claude-opus-4-7")

    assert attrs["operation.cost"] == 0.456
    assert calls == [
        {"usage": usages[0], "model_ref": "anthropic/claude-opus-4-7", "provider_id": None},
        {"usage": usages[0], "model_ref": "claude-opus-4-7", "provider_id": "anthropic"},
    ]
    assert usages[0].cache_read_tokens == 123
    assert usages[0].cache_write_tokens == 456


def test_attach_cost_attr_silently_skips_unknown_models(monkeypatch: pytest.MonkeyPatch) -> None:
    from skyvern.forge.sdk.api.llm.agents_model import ModelCallTelemetry

    calls: list[dict[str, Any]] = []

    def fake_calc_price(usage: Any, *, model_ref: str, provider_id: str | None = None) -> Any:
        calls.append({"usage": usage, "model_ref": model_ref, "provider_id": provider_id})
        raise LookupError(f"unknown {provider_id}/{model_ref}")

    _install_genai_prices_stub(monkeypatch, fake_calc_price)

    attrs: dict[str, Any] = {}
    usage = ModelCallTelemetry(model_call_index=1, input_tokens=10, output_tokens=20)
    tracing_setup._attach_cost_attr(attrs, usage, "unknown/model")

    assert "operation.cost" not in attrs
    assert len(calls) == 2
    assert calls[0]["model_ref"] == "unknown/model"
    assert calls[0]["provider_id"] is None
    assert calls[1]["model_ref"] == "model"
    assert calls[1]["provider_id"] == "unknown"


def test_attach_cost_attr_uses_runtime_pricing_without_genai_prices(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from skyvern.forge.sdk.api.llm.agents_model import ModelCallTelemetry

    monkeypatch.setitem(sys.modules, "genai_prices", None)
    monkeypatch.setattr(tracing_setup, "_model_call_cost", lambda telemetry, model: 0.789)
    attrs: dict[str, Any] = {}

    tracing_setup._attach_cost_attr(
        attrs,
        ModelCallTelemetry(model_call_index=1, input_tokens=10, output_tokens=20),
        "gpt-5.6-sol",
    )

    assert attrs["operation.cost"] == 0.789


def test_attach_cost_attr_omits_cost_without_raw_usage(monkeypatch: pytest.MonkeyPatch) -> None:
    from skyvern.forge.sdk.api.llm.agents_model import ModelCallTelemetry

    def fail_calc_price(usage: Any, *, model_ref: str, provider_id: str | None = None) -> Any:
        pytest.fail("pricing should not run without raw token usage")

    _install_genai_prices_stub(monkeypatch, fail_calc_price)
    attrs: dict[str, Any] = {}

    tracing_setup._attach_cost_attr(attrs, ModelCallTelemetry(model_call_index=1), "gpt-5.6")

    assert "operation.cost" not in attrs


def test_disabled_path(agents_stub: tuple[list[bool], list[Any]]) -> None:
    disabled_calls, processors_calls = agents_stub

    span = tracing_setup.ember_span("name")

    assert isinstance(span, contextlib.nullcontext)
    assert tracing_setup._TRACING_INITIALIZED is False

    tracing_setup.ensure_tracing_initialized()
    assert disabled_calls == [True]
    assert processors_calls == []
    assert tracing_setup._TRACING_INITIALIZED is True


def test_enabled_with_logfire(
    monkeypatch: pytest.MonkeyPatch,
    agents_stub: tuple[list[bool], list[Any]],
) -> None:
    monkeypatch.setenv("EMBER_TRACING_ENABLED", "1")
    _, processors_calls = agents_stub

    configure_calls: list[dict[str, Any]] = []
    instrument_calls: list[None] = []
    patch_calls: list[None] = []

    monkeypatch.setitem(
        sys.modules,
        "logfire",
        SimpleNamespace(
            configure=lambda **kw: configure_calls.append(kw),
            instrument_openai_agents=lambda: instrument_calls.append(None),
        ),
    )
    monkeypatch.setattr(tracing_setup, "_patch_agent_span_attributes", lambda: patch_calls.append(None))

    tracing_setup.ensure_tracing_initialized()
    tracing_setup.ensure_tracing_initialized()

    assert configure_calls == [
        {
            "send_to_logfire": "if-token-present",
            "service_name": settings.OTEL_SERVICE_NAME,
            "environment": settings.ENV,
        }
    ]
    assert instrument_calls == [None]
    assert patch_calls == [None]
    assert processors_calls == [[]]


def test_enabled_without_logfire(
    monkeypatch: pytest.MonkeyPatch,
    agents_stub: tuple[list[bool], list[Any]],
    stub_logger: list[tuple[str, dict[str, Any]]],
) -> None:
    monkeypatch.setenv("EMBER_TRACING_ENABLED", "1")
    _, processors_calls = agents_stub

    # Setting sys.modules[name] = None makes subsequent `import name` raise ImportError.
    monkeypatch.setitem(sys.modules, "logfire", None)
    patch_calls: list[None] = []
    monkeypatch.setattr(tracing_setup, "_patch_agent_span_attributes", lambda: patch_calls.append(None))

    tracing_setup.ensure_tracing_initialized()

    assert any("logfire is not installed" in msg for msg, _ in stub_logger)
    assert processors_calls == [[]]
    assert patch_calls == []


def test_warn_span_rename_once(stub_logger: list[tuple[str, dict[str, Any]]]) -> None:
    tracing_setup._warn_span_rename_once(RuntimeError("first"))
    tracing_setup._warn_span_rename_once(RuntimeError("second"))

    assert len(stub_logger) == 1
    assert "first" in stub_logger[0][1]["error"]


class TestTracingSetup:
    def test_ember_span_returns_nullcontext_when_disabled(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import skyvern.forge.sdk.ember.tracing_setup as tracing_setup

        monkeypatch.delenv("EMBER_TRACING_ENABLED", raising=False)

        monkeypatch.delenv("COPILOT_TRACING_ENABLED", raising=False)
        monkeypatch.setattr(
            tracing_setup,
            "ensure_tracing_initialized",
            lambda: pytest.fail("ensure_tracing_initialized should not be called"),
        )

        span = tracing_setup.ember_span("test_span", {"value": 1})

        with span:
            pass

    def test_ember_span_redacts_proxy_data_when_enabled(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("EMBER_TRACING_ENABLED", "1")
        monkeypatch.setattr(tracing_setup, "ensure_tracing_initialized", lambda: None)
        captured: dict[str, Any] = {}
        fake_span = object()

        def fake_custom_span(name: str, data: dict[str, Any] | None = None) -> object:
            captured["name"] = name
            captured["data"] = data
            return fake_span

        monkeypatch.setattr("agents.tracing.custom_span", fake_custom_span)

        span = tracing_setup.ember_span(
            "workflow_proxy_location_normalized",
            {
                "input_proxy_location": {
                    "url": "http://user:synthetic-secret@token.proxy.example:8080",
                },
                "effective_proxy_location": "RESIDENTIAL",
                "input_proxy_location_present": True,
            },
        )

        assert span is fake_span
        serialized = json.dumps(captured["data"])
        assert "synthetic-secret" not in serialized
        assert "token.proxy.example" not in serialized
        assert captured["data"]["input_proxy_location"].startswith("custom_url:")
        assert captured["data"]["effective_proxy_location"] == "RESIDENTIAL"
        assert captured["data"]["input_proxy_location_present"] is True

    def test_ember_span_fails_closed_beyond_the_depth_cap(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("EMBER_TRACING_ENABLED", "1")
        monkeypatch.setattr(tracing_setup, "ensure_tracing_initialized", lambda: None)
        captured: dict[str, Any] = {}

        def fake_custom_span(name: str, data: dict[str, Any] | None = None) -> object:
            captured["name"] = name
            captured["data"] = data
            return object()

        monkeypatch.setattr("agents.tracing.custom_span", fake_custom_span)

        tracing_setup.ember_span(
            "deep_proxy_data",
            {"payload": _nested_mapping({"proxy_url": _SYNTHETIC_PROXY_URL})},
        )

        serialized = json.dumps(captured["data"])
        assert _SYNTHETIC_PROXY_CREDENTIAL not in serialized
        assert _SYNTHETIC_PROXY_HOST not in serialized
        assert "****" in serialized

    def test_ember_span_drops_data_when_redaction_fails(
        self,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("EMBER_TRACING_ENABLED", "1")
        monkeypatch.setattr(tracing_setup, "ensure_tracing_initialized", lambda: None)
        captured: dict[str, Any] = {}
        fake_span = object()

        def fail_redaction(value: object) -> object:
            del value
            raise RuntimeError("synthetic redaction failure")

        def fake_custom_span(name: str, data: dict[str, Any] | None = None) -> object:
            captured["name"] = name
            captured["data"] = data
            return fake_span

        monkeypatch.setattr(tracing_setup, "redact_sensitive_fields", fail_redaction)
        monkeypatch.setattr("agents.tracing.custom_span", fake_custom_span)

        span = tracing_setup.ember_span("redaction_failure", {"proxy_url": _SYNTHETIC_PROXY_URL})

        assert span is fake_span
        assert captured == {"name": "redaction_failure", "data": None}


class TestPatchAgentSpanAttributes:
    """Tests that invoke `_patch_agent_span_attributes`. The autouse fixture
    snapshots and restores both mutated logfire callables so tests never leak
    patch state to the rest of the suite — `_patch_agent_span_attributes` is
    not idempotent.

    These tests exercise the real logfire integration and are skipped when
    logfire is not installed (it's an optional runtime dependency).
    """

    @pytest.fixture(autouse=True)
    def _restore_oai_mod(self) -> Any:
        pytest.importorskip("logfire")
        import logfire._internal.integrations.openai_agents as _oai_mod

        orig_attrs = _oai_mod.attributes_from_span_data
        orig_create = _oai_mod.LogfireTraceProviderWrapper.create_span
        try:
            yield
        finally:
            _oai_mod.attributes_from_span_data = orig_attrs
            _oai_mod.LogfireTraceProviderWrapper.create_span = orig_create

    def test_patch_redacts_function_span_input_and_sets_tool_semconv(self) -> None:
        import json

        import logfire._internal.integrations.openai_agents as _oai_mod
        from agents import FunctionSpanData

        from skyvern.forge.sdk.ember.tracing_setup import _patch_agent_span_attributes

        _patch_agent_span_attributes()

        raw_input = json.dumps({"username": "alice", "password": "hunter2"})
        span_data = FunctionSpanData(name="update_workflow", input=raw_input, output=None)
        attrs = _oai_mod.attributes_from_span_data(span_data, "Function: {name!r}")

        assert attrs["gen_ai.operation.name"] == "execute_tool"
        assert attrs["gen_ai.tool.name"] == "update_workflow"
        # Tool-call secrets must not leak to the trace backend.
        assert "hunter2" not in str(attrs.get("input", ""))

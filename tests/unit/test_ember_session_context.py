"""Tests for the bind_copilot_session_id context manager and ember.session_id span stamping."""

from __future__ import annotations

from datetime import datetime, timezone
from types import ModuleType
from typing import Any

import pytest

from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.forge_log import redact_registered_log_payload
from skyvern.forge.sdk.routes.ember import _bind_ember_session_id
from skyvern.forge.sdk.schemas.ember import EmberChat
from skyvern.utils.secret_scrub import REDACTED_SECRET_PLACEHOLDER


class TestBindEmberSessionId:
    def test_only_resolved_chat_rows_establish_log_provenance(self) -> None:
        chat = EmberChat(
            workflow_copilot_chat_id="wcc_580123909436827407502",
            organization_id="o_example",
            workflow_permanent_id="wpid_example",
            created_at=datetime.now(timezone.utc),
            modified_at=datetime.now(timezone.utc),
        )
        context = SkyvernContext(copilot_session_id="outer", runtime_secret_values={"123"})
        with skyvern_context.scoped(context):
            with _bind_ember_session_id(chat):
                _, resolved = redact_registered_log_payload(
                    "diagnostic", {"copilot_session_id": context.copilot_session_id}
                )
                with _bind_ember_session_id(chat.workflow_copilot_chat_id):
                    _, supplied = redact_registered_log_payload(
                        "diagnostic", {"copilot_session_id": context.copilot_session_id}
                    )
                assert context.copilot_session_id == chat.workflow_copilot_chat_id
            assert context.copilot_session_id == "outer"
        assert resolved["copilot_session_id"] == chat.workflow_copilot_chat_id
        assert REDACTED_SECRET_PLACEHOLDER in supplied["copilot_session_id"]


class _FakeAgentSpanData:
    def __init__(self, name: str = "workflow-copilot") -> None:
        self.name = name


class _FakeGenerationSpanData:
    pass


class _FakeFunctionSpanData:
    def __init__(self, name: str = "some_tool") -> None:
        self.name = name


def _install_patch(monkeypatch: Any) -> Any:
    # Wire ModuleType stubs for the full logfire chain — sys.modules entries alone aren't enough.
    import sys

    import agents

    from skyvern.forge.sdk.ember import tracing_setup

    def _fake_original(span_data: Any, msg_template: str) -> dict[str, Any]:
        attrs: dict[str, Any] = {}
        if isinstance(span_data, _FakeAgentSpanData):
            attrs["name"] = span_data.name
        if isinstance(span_data, _FakeFunctionSpanData):
            attrs["name"] = span_data.name
        return attrs

    class _FakeWrapper:
        @staticmethod
        def create_span(*args: Any, **kwargs: Any) -> Any:
            return None

    logfire_mod = ModuleType("logfire")
    internal_mod = ModuleType("logfire._internal")
    integrations_mod = ModuleType("logfire._internal.integrations")
    oai_mod = ModuleType("logfire._internal.integrations.openai_agents")
    oai_mod.attributes_from_span_data = _fake_original  # type: ignore[attr-defined]
    oai_mod.LogfireTraceProviderWrapper = _FakeWrapper  # type: ignore[attr-defined]
    logfire_mod._internal = internal_mod  # type: ignore[attr-defined]
    internal_mod.integrations = integrations_mod  # type: ignore[attr-defined]
    integrations_mod.openai_agents = oai_mod  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "logfire", logfire_mod)
    monkeypatch.setitem(sys.modules, "logfire._internal", internal_mod)
    monkeypatch.setitem(sys.modules, "logfire._internal.integrations", integrations_mod)
    monkeypatch.setitem(sys.modules, "logfire._internal.integrations.openai_agents", oai_mod)
    monkeypatch.setattr(agents, "AgentSpanData", _FakeAgentSpanData)
    monkeypatch.setattr(agents, "GenerationSpanData", _FakeGenerationSpanData)
    monkeypatch.setattr(agents, "FunctionSpanData", _FakeFunctionSpanData)

    tracing_setup._patch_agent_span_attributes()
    return oai_mod.attributes_from_span_data


class TestPatchedSpanAttributes:
    @pytest.mark.parametrize(
        ("span_data_factory", "msg_template"),
        [
            (_FakeAgentSpanData, "Agent run: {name!r}"),
            (_FakeGenerationSpanData, "Generation"),
            (_FakeFunctionSpanData, "Function call"),
        ],
        ids=["agent", "generation", "function"],
    )
    def test_stamps_when_context_has_session_id(
        self, monkeypatch: Any, span_data_factory: Any, msg_template: str
    ) -> None:
        patched = _install_patch(monkeypatch)
        with skyvern_context.scoped(SkyvernContext(copilot_session_id="chat_xyz")):
            attrs = patched(span_data_factory(), msg_template)
        assert attrs["ember.session_id"] == "chat_xyz"

    def test_no_attribute_when_context_has_no_session_id(self, monkeypatch: Any) -> None:
        patched = _install_patch(monkeypatch)
        with skyvern_context.scoped(SkyvernContext(copilot_session_id=None)):
            attrs_agent = patched(_FakeAgentSpanData(), "Agent run: {name!r}")
            attrs_gen = patched(_FakeGenerationSpanData(), "Generation")
            attrs_fn = patched(_FakeFunctionSpanData(), "Function call")
        assert "ember.session_id" not in attrs_agent
        assert "ember.session_id" not in attrs_gen
        assert "ember.session_id" not in attrs_fn

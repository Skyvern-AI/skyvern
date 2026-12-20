"""Tests for resolve_model_config: bridges Skyvern LLM config to OpenAI Agents SDK."""

from __future__ import annotations

from typing import Any
from unittest.mock import MagicMock

import pytest

from skyvern.forge.sdk.ember.model_resolver import resolve_model_config


def _install_config(monkeypatch: pytest.MonkeyPatch, config: Any, llm_key: str) -> MagicMock:
    if config is not None:
        monkeypatch.setattr(
            "skyvern.forge.sdk.ember.model_resolver.LLMConfigRegistry.get_config",
            lambda key: config,
        )
    handler = MagicMock()
    handler.llm_key = llm_key
    return handler


class TestModelResolver:
    def test_llm_key_override_wins_for_fallback_attempt(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from skyvern.schemas.llm import LLMConfig

        seen_keys: list[str] = []

        def fake_get_config(key: str) -> LLMConfig:
            seen_keys.append(key)
            return LLMConfig(
                model_name=f"openai/{key.lower()}",
                required_env_vars=[],
                supports_vision=True,
                add_assistant_prefix=False,
            )

        monkeypatch.setattr(
            "skyvern.forge.sdk.ember.model_resolver.LLMConfigRegistry.get_config",
            fake_get_config,
        )

        handler = _install_config(monkeypatch, None, "PRIMARY_KEY")

        model_name, _, llm_key, _ = resolve_model_config(handler, llm_key_override="FALLBACK_KEY")

        assert model_name == "openai/fallback_key"
        assert llm_key == "FALLBACK_KEY"
        assert set(seen_keys) == {"FALLBACK_KEY"}

import importlib

import pytest

from skyvern.schemas.llm import LLMConfig as CanonicalLLMConfig
from skyvern.schemas.llm import LLMRouterConfig as CanonicalLLMRouterConfig


def test_forge_llm_models_shim_warns_and_preserves_class_identity() -> None:
    models = importlib.import_module("skyvern.forge.sdk.api.llm.models")

    with pytest.warns(DeprecationWarning, match="skyvern.schemas.llm"):
        legacy_llm_config = models.LLMConfig

    with pytest.warns(DeprecationWarning, match="skyvern.schemas.llm"):
        legacy_router_config = models.LLMRouterConfig

    assert legacy_llm_config is CanonicalLLMConfig
    assert legacy_router_config is CanonicalLLMRouterConfig


def test_llm_router_config_preserves_explicit_none_generation_params() -> None:
    config = CanonicalLLMRouterConfig(
        model_name="router-test",
        required_env_vars=[],
        supports_vision=True,
        add_assistant_prefix=False,
        model_list=[],
        main_model_group="router-test",
        max_tokens=None,
        temperature=None,
    )

    assert config.max_tokens is None
    assert config.temperature is None

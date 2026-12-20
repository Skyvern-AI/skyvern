from skyvern.schemas.llm import LLMRouterConfig as CanonicalLLMRouterConfig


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

from unittest.mock import MagicMock

import pytest

from skyvern.forge.sdk.api.llm.api_handler_factory import (
    _enrich_tree_log_fields,
    _llm_screenshots_enabled_metric,
    _llm_screenshots_for_call,
)
from skyvern.forge.sdk.core.skyvern_context import EnrichTreeMode, SkyvernContext
from skyvern.forge.sdk.ember.video_attachment import VIDEO_PERCEPTION_PROMPT_NAME, VIDEO_SECRET_SAFETY_PROMPT_NAME
from skyvern.schemas.llm import LLMConfig


def _config(*, supports_vision: bool = True) -> MagicMock:
    config = MagicMock(spec=LLMConfig)
    config.supports_vision = supports_vision
    return config


@pytest.mark.parametrize(
    "mode",
    [
        EnrichTreeMode.ENRICHED_TREE_NO_IMAGES,
        EnrichTreeMode.ENRICHED_TREE_NO_IMAGES_FALLBACK,
    ],
)
def test_vision_fallback_prompt_keeps_screenshots_in_no_image_modes(mode: EnrichTreeMode) -> None:
    ctx = SkyvernContext(enrich_tree_mode=mode)

    assert _llm_screenshots_for_call([b"png"], _config(), ctx, "extract-text-from-image") == [b"png"]
    assert _llm_screenshots_enabled_metric(_config(), ctx, "extract-text-from-image") is True


@pytest.mark.parametrize(
    "mode",
    [
        EnrichTreeMode.ENRICHED_TREE_NO_IMAGES,
        EnrichTreeMode.ENRICHED_TREE_NO_IMAGES_FALLBACK,
    ],
)
@pytest.mark.parametrize("prompt_name", [VIDEO_SECRET_SAFETY_PROMPT_NAME, VIDEO_PERCEPTION_PROMPT_NAME])
def test_video_prompts_always_receive_frames(mode: EnrichTreeMode, prompt_name: str) -> None:
    ctx = SkyvernContext(enrich_tree_mode=mode)

    assert _llm_screenshots_for_call([b"frame"], _config(), ctx, prompt_name) == [b"frame"]


@pytest.mark.parametrize("prompt_name", [VIDEO_SECRET_SAFETY_PROMPT_NAME, VIDEO_PERCEPTION_PROMPT_NAME])
def test_video_prompts_fail_closed_for_non_vision_model(prompt_name: str) -> None:
    ctx = SkyvernContext(enrich_tree_mode=EnrichTreeMode.CONTROL)

    with pytest.raises(ValueError, match="requires a vision-capable model"):
        _llm_screenshots_for_call(
            [b"frame"],
            _config(supports_vision=False),
            ctx,
            prompt_name,
        )


def test_non_vision_model_never_attaches() -> None:
    ctx = SkyvernContext(enrich_tree_mode=EnrichTreeMode.CONTROL)

    assert _llm_screenshots_for_call([b"png"], _config(supports_vision=False), ctx) is None
    assert _llm_screenshots_enabled_metric(_config(supports_vision=False), ctx) is False


def test_none_context_treated_as_screenshots_enabled_for_vision() -> None:
    assert _llm_screenshots_for_call([b"png"], _config(), None) == [b"png"]
    assert _llm_screenshots_enabled_metric(_config(), None) is True
    assert _enrich_tree_log_fields(None) == {
        "enrich_tree_mode": EnrichTreeMode.CONTROL.value,
        "enrich_tree_fallback_active": False,
        "enriched_tree_enabled": False,
    }

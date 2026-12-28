from types import SimpleNamespace

from skyvern.utils.image_token_estimator import (
    provider_image_tokens,
)


def _response(image_tokens: object) -> SimpleNamespace:
    details = SimpleNamespace(image_tokens=image_tokens)
    return SimpleNamespace(usage=SimpleNamespace(prompt_tokens_details=details))


def test_provider_image_tokens_reads_billed_value() -> None:
    assert provider_image_tokens(_response(1234)) == 1234
    assert provider_image_tokens(_response("1500")) == 1500

from typing import Any

import litellm
from litellm.llms.ollama import common_utils as ollama_common_utils


class _OllamaModelInfo(ollama_common_utils.OllamaModelInfo):
    def get_model_info(
        self, model: str, api_base: str | None = None, api_key: str | None = None
    ) -> dict[str, Any] | None:
        # After an answer, litellm asks the model's own server for details that only its log entry holds, and blocks the
        # event loop while it waits.
        if api_base:
            return None
        return super().get_model_info(model=model, api_base=api_base, api_key=api_key)


def configure_litellm_transport() -> None:
    # litellm's aiohttp transport drops per-request timeout; httpx honors it.
    litellm.disable_aiohttp_transport = True
    ollama_common_utils.OllamaModelInfo = _OllamaModelInfo

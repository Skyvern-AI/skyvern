from collections.abc import Iterable
from contextvars import ContextVar
from typing import Any

from litellm import ModelResponse
from litellm.completion_extras import responses_api_bridge
from litellm.completion_extras.litellm_responses_transformation.transformation import (
    LiteLLMResponsesTransformationHandler,
)
from litellm.litellm_core_utils.litellm_logging import Logging as LiteLLMLoggingObj
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from litellm.types.llms.openai import AllMessageValues, ResponsesAPIResponse
from pydantic import BaseModel

# litellm's async chat-to-Responses bridge ignores an OpenAI client that its caller passes; this one takes its place.
responses_http_client: ContextVar[AsyncHTTPHandler | None] = ContextVar("responses_http_client", default=None)


class _PromptCacheBridge(LiteLLMResponsesTransformationHandler):
    def _convert_content_to_responses_format(
        self, content: str | Iterable[Any] | None, role: str
    ) -> list[dict[str, Any]]:
        parts = super()._convert_content_to_responses_format(content, role)
        if not isinstance(content, list) or len(parts) != len(content):
            return parts
        return [
            {**part, "prompt_cache_breakpoint": block["prompt_cache_breakpoint"]}
            if isinstance(block, dict) and "prompt_cache_breakpoint" in block
            else part
            for block, part in zip(content, parts)
        ]

    def transform_request(
        self,
        model: str,
        messages: list[AllMessageValues],
        optional_params: dict,
        litellm_params: dict,
        *args: Any,
        **kwargs: Any,
    ) -> dict:
        # Read first: the base method takes extra_body out of optional_params.
        cache_options = (optional_params.get("extra_body") or {}).get("prompt_cache_options")
        request = super().transform_request(model, messages, optional_params, litellm_params, *args, **kwargs)
        # These two keep the prompt and the answer for 30 days by default; litellm rejects the field for some others.
        if litellm_params.get("custom_llm_provider") in ("openai", "azure"):
            request.setdefault("store", False)
        if cache_options:
            request["extra_body"] = {"prompt_cache_options": cache_options}
        if http_client := responses_http_client.get():
            request["client"] = http_client
        return request

    def transform_response(
        self,
        model: str,
        raw_response: BaseModel,
        model_response: ModelResponse,
        logging_obj: LiteLLMLoggingObj,
        request_data: dict,
        *args: Any,
        **kwargs: Any,
    ) -> ModelResponse:
        response = super().transform_response(
            model, raw_response, model_response, logging_obj, request_data, *args, **kwargs
        )
        cache_options = (request_data.get("extra_body") or {}).get("prompt_cache_options")
        if cache_options and isinstance(raw_response, ResponsesAPIResponse) and raw_response.usage is not None:
            written = getattr(raw_response.usage.input_tokens_details, "cache_write_tokens", None)
            if written is not None:
                # Only counted, not priced: litellm's price calculation does not read this field, and it has no flex
                # price for written tokens.
                response.usage.cache_creation_input_tokens = written
        return response


def carry_openai_prompt_cache_fields() -> None:
    # litellm < 1.106: its chat-to-Responses bridge drops OpenAI's cache marks, cache options and cache-write count.
    # Once litellm >= 1.106 is pinned, only responses_http_client and store are still needed here.
    responses_api_bridge.transformation_handler = _PromptCacheBridge()
